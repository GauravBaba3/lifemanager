import logging
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from apps.common.services import ActivityLogger, RecycleBinService
from apps.habits.models import Habit
from apps.habits.services import HabitService, get_user_today
from apps.tasks.models import Task
from .models import (
    GoalCategory,
    Goal,
    GoalProgressHistory,
    GoalTaskLink,
    GoalHabitLink,
)

logger = logging.getLogger(__name__)


class GoalService:
    """
    Domain service managing Goals, Goal Categories, Manual & Linked Progress Modes,
    Progress History retention, Anti-Double-Counting Task/Habit Linking, and Recycle Bin recovery.
    """

    # =========================================================================
    # 1. GOAL CATEGORY MANAGEMENT
    # =========================================================================

    @classmethod
    @transaction.atomic
    def create_category(cls, user, name, description="", color="#8B5CF6", icon="target"):
        cat = GoalCategory(
            user=user,
            name=name.strip(),
            description=description.strip(),
            color=color.strip(),
            icon=icon.strip() or "target"
        )
        cat.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='goals',
            record_id=cat.id,
            record_title=cat.name,
            changes={
                'name': cat.name,
                'description': cat.description,
                'color': cat.color,
                'icon': cat.icon
            }
        )
        return cat

    @classmethod
    @transaction.atomic
    def update_category(cls, user, category, name, description="", color="#8B5CF6", icon="target"):
        if category.user_id != user.pk:
            raise PermissionError(_("Cannot modify goal categories belonging to another account."))

        old_name = category.name
        old_desc = category.description or ""
        old_color = category.color
        old_icon = category.icon

        category.name = name.strip()
        category.description = description.strip()
        category.color = color.strip()
        category.icon = icon.strip() or "target"
        category.save()

        if category.name != old_name:
            Goal.all_objects.filter(category=category, user=user).update(category_name_snapshot=category.name)

        changes = {}
        if category.name != old_name:
            changes['name'] = {'old': old_name, 'new': category.name}
        if category.description != old_desc:
            changes['description'] = {'old': old_desc, 'new': category.description}
        if category.color != old_color:
            changes['color'] = {'old': old_color, 'new': category.color}
        if category.icon != old_icon:
            changes['icon'] = {'old': old_icon, 'new': category.icon}

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='goals',
            record_id=category.id,
            record_title=category.name,
            changes=changes
        )
        return category

    @classmethod
    @transaction.atomic
    def delete_category(cls, user, category):
        """
        Safely deletes a GoalCategory without deleting associated Goals.
        Preserves category name snapshot before SET_NULL executes.
        """
        if category.user_id != user.pk:
            raise PermissionError(_("Cannot delete goal categories belonging to another account."))

        cat_id = category.id
        cat_name = category.name

        goals_qs = Goal.all_objects.filter(user=user, category=category)
        unlinked_count = goals_qs.count()
        goal_ids = list(goals_qs.values_list('pk', flat=True))
        if goal_ids:
            Goal.all_objects.filter(pk__in=goal_ids, user=user).update(category_name_snapshot=cat_name)

        category.delete()

        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='goals',
            record_id=cat_id,
            record_title=cat_name,
            changes={'deleted': True, 'unlinked_goals_count': unlinked_count}
        )
        return True

    # =========================================================================
    # 2. GOAL CREATION, EDITING, ARCHIVAL, SOFT DELETE & RESTORE
    # =========================================================================

    @classmethod
    @transaction.atomic
    def create_goal(
        cls,
        user,
        title,
        description="",
        start_date=None,
        deadline=None,
        priority='MEDIUM',
        status='NOT_STARTED',
        category=None,
        progress_mode='MANUAL',
        initial_progress=0,
    ):
        eff_start = start_date or get_user_today(user)
        prog_int = int(initial_progress or 0)
        if prog_int < 0 or prog_int > 100:
            raise ValidationError({'progress': _("Progress percentage must be between 0 and 100.")})

        eff_status = status
        if eff_status == 'COMPLETED':
            prog_int = 100
        elif prog_int == 100 and eff_status != 'ON_HOLD':
            eff_status = 'COMPLETED'
        elif prog_int > 0 and eff_status == 'NOT_STARTED':
            eff_status = 'IN_PROGRESS'

        goal = Goal(
            user=user,
            title=title.strip(),
            description=description.strip(),
            start_date=eff_start,
            deadline=deadline,
            priority=priority,
            status=eff_status,
            category=category,
            category_name_snapshot=category.name if category else "",
            progress_mode=progress_mode,
            progress=prog_int if progress_mode == 'MANUAL' else 0,
            manual_progress=prog_int,
        )
        goal.save()

        if prog_int > 0 or eff_status == 'COMPLETED':
            GoalProgressHistory.objects.create(
                user=user,
                goal=goal,
                original_goal_id=goal.pk,
                goal_title_snapshot=goal.title,
                previous_progress=0,
                new_progress=goal.progress,
                previous_status='NOT_STARTED',
                new_status=goal.status,
                progress_mode=goal.progress_mode,
                event_type='COMPLETED' if goal.status == 'COMPLETED' else 'PROGRESS_UPDATE',
                completed_at_snapshot=goal.completed_at,
            )

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='goals',
            record_id=goal.id,
            record_title=goal.title,
            changes={
                'priority': goal.priority,
                'status': goal.status,
                'progress_mode': goal.progress_mode,
                'progress': goal.progress,
                'category': category.name if category else None,
                'category_id': str(category.id) if category else None,
                'start_date': goal.start_date.isoformat(),
                'deadline': goal.deadline.isoformat() if goal.deadline else None,
            }
        )
        return goal

    @classmethod
    @transaction.atomic
    def update_goal(cls, user, goal, new_data):
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot modify goals belonging to another account."))

        old_title = goal.title
        old_desc = goal.description or ""
        old_cat_id = goal.category_id
        old_cat_name = goal.effective_category_name
        old_priority = goal.priority
        old_status = goal.status
        old_start = goal.start_date
        old_deadline = goal.deadline

        for field, val in new_data.items():
            if hasattr(goal, field) and field not in ('user', 'is_deleted', 'deleted_at', 'progress', 'manual_progress', 'progress_mode'):
                setattr(goal, field, val)

        try:
            goal.save()
        except ValidationError:
            goal.refresh_from_db()
            raise

        changes = {}
        if goal.title != old_title:
            changes['title'] = {'old': old_title, 'new': goal.title}
        if (goal.description or "") != old_desc:
            changes['description'] = {'old': old_desc, 'new': goal.description or ""}
        if goal.category_id != old_cat_id:
            changes['category'] = {
                'old': old_cat_name,
                'new': goal.category.name if goal.category else None,
                'old_id': str(old_cat_id) if old_cat_id else None,
                'new_id': str(goal.category_id) if goal.category_id else None,
            }
        if goal.priority != old_priority:
            changes['priority'] = {'old': old_priority, 'new': goal.priority}
        if goal.status != old_status:
            changes['status'] = {'old': old_status, 'new': goal.status}
        if goal.start_date != old_start:
            changes['start_date'] = {
                'old': old_start.isoformat() if old_start else None,
                'new': goal.start_date.isoformat() if goal.start_date else None,
            }
        if goal.deadline != old_deadline:
            changes['deadline'] = {
                'old': old_deadline.isoformat() if old_deadline else None,
                'new': goal.deadline.isoformat() if goal.deadline else None,
            }

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='goals',
            record_id=goal.id,
            record_title=goal.title,
            changes=changes
        )
        return goal

    @classmethod
    @transaction.atomic
    def archive_goal(cls, user, goal):
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot archive goals belonging to another account."))
        old_val = goal.is_archived
        goal.is_archived = True
        try:
            goal.save()
        except ValidationError:
            goal.refresh_from_db()
            raise

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='goals',
            record_id=goal.id,
            record_title=goal.title,
            changes={'is_archived': {'old': old_val, 'new': True}}
        )
        return goal

    @classmethod
    @transaction.atomic
    def unarchive_goal(cls, user, goal):
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot unarchive goals belonging to another account."))
        old_val = goal.is_archived
        goal.is_archived = False
        try:
            goal.save()
        except ValidationError:
            goal.refresh_from_db()
            raise

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='goals',
            record_id=goal.id,
            record_title=goal.title,
            changes={'is_archived': {'old': old_val, 'new': False}}
        )
        return goal

    @classmethod
    @transaction.atomic
    def delete_goal(cls, user, goal):
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot delete goals belonging to another account."))
        goal.sync_historical_snapshots()
        return RecycleBinService.soft_delete(
            instance=goal,
            user=user,
            module_name='goals',
            record_title=goal.title,
            original_path=goal.effective_category_name or ""
        )

    @classmethod
    @transaction.atomic
    def restore_goal(cls, user, bin_item):
        if bin_item.user_id != user.pk:
            raise PermissionError(_("Cannot restore goals belonging to another account."))
        goal = RecycleBinService.restore(bin_item, user)
        if goal and isinstance(goal, Goal) and goal.progress_mode == 'LINKED':
            cls.recalculate_linked_goal(goal)
        return goal

    # =========================================================================
    # 3. PROGRESS MANAGEMENT, COMPLETION, REOPENING & MODE SWITCHING
    # =========================================================================

    @classmethod
    @transaction.atomic
    def update_progress(cls, user, goal, new_progress, notes=""):
        """
        Manually updates goal progress from 0% to 100%.
        Enforces strict separation: rejects accidental overwrite if goal is in LINKED mode.
        Records immutable GoalProgressHistory preserving any prior completion events.
        """
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot modify goals belonging to another account."))

        if goal.progress_mode == 'LINKED':
            raise ValidationError(
                _("This goal is currently in Linked Progress mode. Switch to Manual mode before setting progress manually.")
            )

        try:
            target_prog = int(new_progress)
        except (TypeError, ValueError):
            raise ValidationError({'progress': _("Progress must be a whole number between 0 and 100.")})

        if target_prog < 0 or target_prog > 100:
            raise ValidationError({'progress': _("Progress percentage must be between 0 and 100.")})

        old_progress = goal.progress
        old_status = goal.status

        goal.manual_progress = target_prog
        goal.progress = target_prog

        event_type = 'PROGRESS_UPDATE'
        if target_prog == 100:
            goal.status = 'COMPLETED'
            event_type = 'COMPLETED'
        else:
            if old_status == 'COMPLETED':
                goal.status = 'IN_PROGRESS' if target_prog > 0 else 'NOT_STARTED'
                event_type = 'REOPENED'
            elif goal.status != 'ON_HOLD':
                goal.status = 'IN_PROGRESS' if target_prog > 0 else 'NOT_STARTED'

        try:
            goal.save()
        except ValidationError:
            goal.refresh_from_db()
            raise

        clean_notes = notes.strip()
        history_entry = GoalProgressHistory.objects.create(
            user=user,
            goal=goal,
            original_goal_id=goal.pk,
            goal_title_snapshot=goal.title,
            previous_progress=old_progress,
            new_progress=goal.progress,
            previous_status=old_status,
            new_status=goal.status,
            progress_mode=goal.progress_mode,
            event_type=event_type,
            notes=clean_notes,
            completed_at_snapshot=goal.completed_at if goal.status == 'COMPLETED' else None,
        )

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE' if goal.status != old_status else 'UPDATE',
            module_name='goals',
            record_id=goal.id,
            record_title=goal.title,
            changes={
                'history_id': str(history_entry.id),
                'progress': {'old': old_progress, 'new': goal.progress},
                'status': {'old': old_status, 'new': goal.status},
                'event_type': event_type,
                'has_notes': bool(clean_notes),
            }
        )
        return goal

    @classmethod
    @transaction.atomic
    def change_status(cls, user, goal, new_status, notes=""):
        """
        Transitions goal status cleanly, recording COMPLETED and REOPENED events
        without erasing historical completion logs.
        """
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot modify goals belonging to another account."))

        valid = {choice[0] for choice in Goal.STATUS_CHOICES}
        if new_status not in valid:
            raise ValidationError({'status': _("Invalid goal status.")})

        old_status = goal.status
        old_progress = goal.progress

        if new_status == old_status:
            return goal

        goal.status = new_status
        event_type = 'STATUS_CHANGE'

        if new_status == 'COMPLETED':
            event_type = 'COMPLETED'
            goal.progress = 100
            if goal.progress_mode == 'MANUAL':
                goal.manual_progress = 100
        elif old_status == 'COMPLETED':
            event_type = 'REOPENED'
            if goal.progress_mode == 'MANUAL' and goal.progress == 100 and new_status == 'NOT_STARTED':
                goal.progress = 0
                goal.manual_progress = 0

        try:
            goal.save()
        except ValidationError:
            goal.refresh_from_db()
            raise

        clean_notes = notes.strip()
        GoalProgressHistory.objects.create(
            user=user,
            goal=goal,
            original_goal_id=goal.pk,
            goal_title_snapshot=goal.title,
            previous_progress=old_progress,
            new_progress=goal.progress,
            previous_status=old_status,
            new_status=goal.status,
            progress_mode=goal.progress_mode,
            event_type=event_type,
            notes=clean_notes,
            completed_at_snapshot=goal.completed_at if goal.status == 'COMPLETED' else None,
        )

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='goals',
            record_id=goal.id,
            record_title=goal.title,
            changes={
                'status': {'old': old_status, 'new': goal.status},
                'progress': {'old': old_progress, 'new': goal.progress},
                'event_type': event_type,
                'has_notes': bool(clean_notes),
            }
        )
        return goal

    @classmethod
    @transaction.atomic
    def reopen_goal(cls, user, goal, new_progress=None, notes=""):
        """
        Explicitly reopens a COMPLETED goal while preserving earlier completion history.
        """
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot modify goals belonging to another account."))
        if goal.status != 'COMPLETED':
            raise ValidationError(_("Only completed goals can be reopened."))

        old_progress = goal.progress
        old_status = goal.status

        if goal.progress_mode == 'MANUAL' and new_progress is not None:
            target_prog = int(new_progress)
            if target_prog < 0 or target_prog > 99:
                raise ValidationError({'progress': _("Reopened manual progress must be between 0 and 99.")})
            goal.manual_progress = target_prog
            goal.progress = target_prog
            goal.status = 'IN_PROGRESS' if target_prog > 0 else 'NOT_STARTED'
        else:
            goal.status = 'IN_PROGRESS' if goal.progress > 0 else 'NOT_STARTED'

        try:
            goal.save()
        except ValidationError:
            goal.refresh_from_db()
            raise

        clean_notes = notes.strip()
        GoalProgressHistory.objects.create(
            user=user,
            goal=goal,
            original_goal_id=goal.pk,
            goal_title_snapshot=goal.title,
            previous_progress=old_progress,
            new_progress=goal.progress,
            previous_status=old_status,
            new_status=goal.status,
            progress_mode=goal.progress_mode,
            event_type='REOPENED',
            notes=clean_notes,
        )

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='goals',
            record_id=goal.id,
            record_title=goal.title,
            changes={
                'status': {'old': old_status, 'new': goal.status},
                'progress': {'old': old_progress, 'new': goal.progress},
                'event_type': 'REOPENED',
                'has_notes': bool(clean_notes),
            }
        )
        return goal

    @classmethod
    @transaction.atomic
    def switch_progress_mode(cls, user, goal, new_mode, notes=""):
        """
        Switches goal between MANUAL and LINKED progress modes while preserving
        manual_progress and full GoalProgressHistory timeline.
        """
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot modify goals belonging to another account."))
        if new_mode not in ('MANUAL', 'LINKED'):
            raise ValidationError({'progress_mode': _("Invalid progress mode.")})
        if goal.progress_mode == new_mode:
            return goal

        old_mode = goal.progress_mode
        old_progress = goal.progress
        old_status = goal.status

        goal.progress_mode = new_mode
        if new_mode == 'LINKED':
            breakdown = cls.calculate_linked_progress(goal)
            goal.progress = breakdown['progress']
            if goal.status != 'ON_HOLD':
                if breakdown['item_count'] > 0 and goal.progress == 100:
                    goal.status = 'COMPLETED'
                elif goal.progress > 0:
                    goal.status = 'IN_PROGRESS'
                else:
                    goal.status = 'NOT_STARTED'
        else:
            # Switching back to MANUAL restores preserved manual_progress
            goal.progress = goal.manual_progress
            if goal.status != 'ON_HOLD':
                if goal.progress == 100:
                    goal.status = 'COMPLETED'
                elif goal.progress > 0:
                    goal.status = 'IN_PROGRESS'
                else:
                    goal.status = 'NOT_STARTED'

        try:
            goal.save()
        except ValidationError:
            goal.refresh_from_db()
            raise

        clean_notes = notes.strip()
        GoalProgressHistory.objects.create(
            user=user,
            goal=goal,
            original_goal_id=goal.pk,
            goal_title_snapshot=goal.title,
            previous_progress=old_progress,
            new_progress=goal.progress,
            previous_status=old_status,
            new_status=goal.status,
            progress_mode=new_mode,
            event_type='MODE_SWITCH',
            notes=clean_notes,
            completed_at_snapshot=goal.completed_at if goal.status == 'COMPLETED' else None,
        )

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='goals',
            record_id=goal.id,
            record_title=goal.title,
            changes={
                'progress_mode': {'old': old_mode, 'new': new_mode},
                'progress': {'old': old_progress, 'new': goal.progress},
                'status': {'old': old_status, 'new': goal.status},
                'has_notes': bool(clean_notes),
            }
        )
        return goal

    # =========================================================================
    # 4. TASK & HABIT LINKING AND LINKED PROGRESS CALCULATION
    # =========================================================================

    @classmethod
    @transaction.atomic
    def link_task(cls, user, goal, task):
        if goal.user_id != user.pk or task.user_id != user.pk:
            raise PermissionError(_("Cannot link tasks and goals belonging to different accounts."))
        if goal.is_deleted or task.is_deleted:
            raise ValidationError(_("Cannot create links involving deleted records."))

        link, created = GoalTaskLink.objects.get_or_create(
            goal=goal,
            task=task,
            defaults={'user': user}
        )
        if created:
            ActivityLogger.log(
                user=user,
                action='UPDATE',
                module_name='goals',
                record_id=goal.id,
                record_title=goal.title,
                changes={
                    'linked_task_added': {'task_id': str(task.id), 'task_title': task.title}
                }
            )
            if goal.progress_mode == 'LINKED':
                cls.recalculate_linked_goal(goal)
        return link

    @classmethod
    @transaction.atomic
    def unlink_task(cls, user, goal, task):
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot modify goals belonging to another account."))
        deleted, _counts = GoalTaskLink.objects.filter(goal=goal, task=task, user=user).delete()
        if deleted:
            ActivityLogger.log(
                user=user,
                action='UPDATE',
                module_name='goals',
                record_id=goal.id,
                record_title=goal.title,
                changes={
                    'linked_task_removed': {'task_id': str(task.id), 'task_title': task.title}
                }
            )
            if goal.progress_mode == 'LINKED':
                cls.recalculate_linked_goal(goal)
        return bool(deleted)

    @classmethod
    @transaction.atomic
    def link_habit(cls, user, goal, habit):
        if goal.user_id != user.pk or habit.user_id != user.pk:
            raise PermissionError(_("Cannot link habits and goals belonging to different accounts."))
        if goal.is_deleted or habit.is_deleted:
            raise ValidationError(_("Cannot create links involving deleted records."))

        link, created = GoalHabitLink.objects.get_or_create(
            goal=goal,
            habit=habit,
            defaults={'user': user}
        )
        if created:
            ActivityLogger.log(
                user=user,
                action='UPDATE',
                module_name='goals',
                record_id=goal.id,
                record_title=goal.title,
                changes={
                    'linked_habit_added': {'habit_id': str(habit.id), 'habit_title': habit.title}
                }
            )
            if goal.progress_mode == 'LINKED':
                cls.recalculate_linked_goal(goal)
        return link

    @classmethod
    @transaction.atomic
    def unlink_habit(cls, user, goal, habit):
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot modify goals belonging to another account."))
        deleted, _counts = GoalHabitLink.objects.filter(goal=goal, habit=habit, user=user).delete()
        if deleted:
            ActivityLogger.log(
                user=user,
                action='UPDATE',
                module_name='goals',
                record_id=goal.id,
                record_title=goal.title,
                changes={
                    'linked_habit_removed': {'habit_id': str(habit.id), 'habit_title': habit.title}
                }
            )
            if goal.progress_mode == 'LINKED':
                cls.recalculate_linked_goal(goal)
        return bool(deleted)

    @classmethod
    def get_effective_linked_tasks(cls, goal):
        """
        Anti-Double-Counting: Returns (effective_tasks, excluded_descendants).
        If both an ancestor Task and one of its descendant Subtasks are linked to the same Goal,
        the descendant is excluded from direct averaging because the ancestor Task's progress
        already recursively incorporates all descendants.
        """
        links = GoalTaskLink.objects.filter(
            goal=goal,
            user=goal.user,
            task__is_deleted=False
        ).select_related('task', 'task__category', 'task__parent')

        all_tasks = [lnk.task for lnk in links]
        linked_ids = {t.pk for t in all_tasks}

        effective = []
        excluded = []
        for t in all_tasks:
            ancestors = t.get_ancestors()
            covered_by = next((anc for anc in ancestors if anc.pk in linked_ids), None)
            if covered_by is not None:
                excluded.append({'task': t, 'covered_by': covered_by})
            else:
                effective.append(t)

        return effective, excluded

    @classmethod
    def calculate_linked_progress(cls, goal):
        """
        Computes combined Goal progress derived from linked Tasks and Habits:
        - Each effective deduplicated Task contributes its current recursive task.progress (0-100).
        - Each active Habit contributes its scheduled completion_percentage (0.0-100.0)
          over actual scheduled dates up to min(user_today, goal.deadline or user_today),
          never counting unscheduled days and never inflating completion via skipped occurrences.
        """
        user = goal.user
        user_today = get_user_today(user)
        effective_tasks, excluded_descendants = cls.get_effective_linked_tasks(goal)

        habit_links = GoalHabitLink.objects.filter(
            goal=goal,
            user=user,
            habit__is_deleted=False
        ).select_related('habit', 'habit__category')

        contributions = []
        task_details = []
        for t in effective_tasks:
            contributions.append(float(t.progress))
            task_details.append({
                'task': t,
                'contribution': t.progress,
            })

        habit_details = []
        end_bound = min(user_today, goal.deadline) if goal.deadline else user_today
        for h_link in habit_links:
            h = h_link.habit
            h_start = max(h.start_date, goal.start_date)
            h_end = min(end_bound, h.end_date) if h.end_date else end_bound
            stats = HabitService.get_habit_analytics(
                h, user, start_date=h_start, end_date=h_end
            )
            contrib = stats['completion_percentage']
            contributions.append(float(contrib))
            habit_details.append({
                'habit': h,
                'contribution': contrib,
                'stats': stats,
                'window_start': h_start,
                'window_end': h_end,
            })

        count = len(contributions)
        progress_val = int((sum(contributions) / count) + 0.5) if count > 0 else 0
        progress_val = max(0, min(100, progress_val))

        return {
            'progress': progress_val,
            'item_count': count,
            'effective_tasks': task_details,
            'deduplicated_descendants': excluded_descendants,
            'habit_contributions': habit_details,
        }

    @classmethod
    @transaction.atomic
    def recalculate_linked_goal(cls, goal):
        """
        Recalculates and persists progress ONLY if goal.progress_mode == 'LINKED'.
        Never overwrites manual_progress or goals operating in MANUAL mode.
        """
        if goal.is_deleted or goal.progress_mode != 'LINKED':
            return goal

        old_progress = goal.progress
        old_status = goal.status

        breakdown = cls.calculate_linked_progress(goal)
        new_prog = breakdown['progress']

        goal.progress = new_prog
        if goal.status != 'ON_HOLD':
            if breakdown['item_count'] > 0 and new_prog == 100:
                goal.status = 'COMPLETED'
            elif old_status == 'COMPLETED' and new_prog < 100:
                goal.status = 'IN_PROGRESS' if new_prog > 0 else 'NOT_STARTED'
            elif new_prog > 0:
                goal.status = 'IN_PROGRESS'
            else:
                goal.status = 'NOT_STARTED'

        if goal.progress != old_progress or goal.status != old_status:
            goal.save()

            event_type = 'PROGRESS_UPDATE'
            if goal.status == 'COMPLETED' and old_status != 'COMPLETED':
                event_type = 'COMPLETED'
            elif old_status == 'COMPLETED' and goal.status != 'COMPLETED':
                event_type = 'REOPENED'

            GoalProgressHistory.objects.create(
                user=goal.user,
                goal=goal,
                original_goal_id=goal.pk,
                goal_title_snapshot=goal.title,
                previous_progress=old_progress,
                new_progress=goal.progress,
                previous_status=old_status,
                new_status=goal.status,
                progress_mode='LINKED',
                event_type=event_type,
                notes="Automatically synchronized from linked tasks and habits.",
                completed_at_snapshot=goal.completed_at if goal.status == 'COMPLETED' else None,
            )

        return goal

    @classmethod
    def sync_linked_goals_for_task(cls, task):
        """
        Syncs all LINKED-mode goals connected directly to task OR to any ancestor of task.
        Strictly leaves MANUAL-mode goals untouched.
        """
        if not task or not task.pk:
            return
        task_ids = [task.pk] + [anc.pk for anc in task.get_ancestors()]
        goal_ids = list(
            GoalTaskLink.objects.filter(
                task_id__in=task_ids,
                goal__is_deleted=False,
                goal__progress_mode='LINKED'
            ).values_list('goal_id', flat=True).distinct()
        )
        for goal in Goal.objects.filter(pk__in=goal_ids, is_deleted=False, progress_mode='LINKED'):
            cls.recalculate_linked_goal(goal)

    @classmethod
    def sync_linked_goals_for_habit(cls, habit_id):
        """
        Syncs all LINKED-mode goals connected to habit_id.
        Strictly leaves MANUAL-mode goals untouched.
        """
        if not habit_id:
            return
        goal_ids = list(
            GoalHabitLink.objects.filter(
                habit_id=habit_id,
                goal__is_deleted=False,
                goal__progress_mode='LINKED'
            ).values_list('goal_id', flat=True).distinct()
        )
        for goal in Goal.objects.filter(pk__in=goal_ids, is_deleted=False, progress_mode='LINKED'):
            cls.recalculate_linked_goal(goal)

    # =========================================================================
    # 5. DASHBOARD FOUNDATIONS
    # =========================================================================

    @classmethod
    def get_dashboard_widget_data(cls, user):
        """
        Prepares structured summary metrics for future Goal dashboard widgets:
        active goals, overall progress, upcoming deadlines, overdue goals, and completed goals.
        """
        user_today = get_user_today(user)
        goals = list(Goal.objects.filter(user=user, is_deleted=False, is_archived=False).select_related('category'))

        active_goals = [g for g in goals if g.status != 'COMPLETED']
        completed_goals = [g for g in goals if g.status == 'COMPLETED']
        upcoming_deadlines = sorted(
            [g for g in active_goals if g.deadline and g.deadline >= user_today],
            key=lambda g: g.deadline
        )
        overdue_goals = [g for g in active_goals if g.deadline and g.deadline < user_today]

        avg_progress = int((sum(g.progress for g in goals) / len(goals)) + 0.5) if goals else 0

        return {
            'total_goals_count': len(goals),
            'active_goals_count': len(active_goals),
            'completed_goals_count': len(completed_goals),
            'overdue_goals_count': len(overdue_goals),
            'average_progress': avg_progress,
            'active_goals': active_goals[:5],
            'completed_goals': completed_goals[:5],
            'upcoming_deadlines': upcoming_deadlines[:5],
            'overdue_goals': overdue_goals,
        }
