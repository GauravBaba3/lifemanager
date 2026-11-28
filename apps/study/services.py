from collections import OrderedDict
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.common.services import ActivityLogger, RecycleBinService
from apps.finance.utils import get_user_first_day_of_week, get_week_bounds
from apps.goals.models import Goal
from apps.habits.models import Habit
from apps.habits.services import get_user_today
from apps.notes.models import Note
from apps.notes.services import NoteService
from apps.tasks.models import Task
from apps.tasks.services import TaskService
from apps.time_tracking.models import TimeEntry, format_duration_seconds
from apps.time_tracking.services import TimeTrackingService

from .models import (
    StudyGoalLink,
    StudyHabitLink,
    StudyNoteLink,
    StudySchedule,
    StudySubject,
    StudySubtopic,
    StudyTaskLink,
    StudyTopic,
)


class StudyService:
    """
    Domain service orchestrating Study Curriculum (Subject -> Topic -> Subtopic),
    Planned Study Schedules (daily/weekly respecting user.settings.first_day_of_week),
    Integrations (reusing Tasks, Goals, Habits, Notes, and TimeTracking with zero duplication),
    and Strict Privacy-Safe Audit/RecycleBin workflows.
    """

    # =========================================================================
    # 1. STUDY SUBJECTS
    # =========================================================================

    @classmethod
    @transaction.atomic
    def create_subject(cls, user, name, color='#3B82F6', icon='book-open', description='', target_hours=None):
        clean_name = (name or '').strip()
        if not clean_name:
            raise ValidationError({'name': _("Subject name is required.")})

        dec_hours = Decimal(str(target_hours)) if target_hours not in (None, '') else None
        subject = StudySubject(
            user=user,
            name=clean_name,
            color=(color or '#3B82F6').strip(),
            icon=(icon or 'book-open').strip(),
            description=(description or '').strip(),
            target_hours=dec_hours,
        )
        subject.full_clean()
        subject.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='study',
            record_id=subject.pk,
            record_title="Study Subject Record",
            changes={
                'entity': 'StudySubject',
                'color': subject.color,
                'target_hours': str(subject.target_hours) if subject.target_hours is not None else None,
                'study_name': subject.name,
                'study_description': subject.description,
            },
        )
        return subject

    @classmethod
    @transaction.atomic
    def update_subject(cls, user, subject, name=None, color=None, icon=None, description=None, target_hours=None, update_target_hours=False):
        if subject.user_id != user.pk:
            raise PermissionError(_("Cannot modify study subject belonging to another account."))
        if subject.is_deleted:
            raise ValidationError(_("Restore this study subject from Recycle Bin before editing."))

        persisted = StudySubject.objects.select_for_update().get(pk=subject.pk)
        old_name = persisted.name
        old_color = persisted.color

        if name is not None:
            subject.name = name.strip()
        if color is not None:
            subject.color = color.strip() or '#3B82F6'
        if icon is not None:
            subject.icon = icon.strip() or 'book-open'
        if description is not None:
            subject.description = description.strip()
        if update_target_hours or target_hours is not None:
            subject.target_hours = Decimal(str(target_hours)) if target_hours not in (None, '') else None

        subject.full_clean()
        subject.save()

        # Sync snapshots on linked StudySchedules and TimeEntries when renamed/recolored
        if subject.name != old_name or subject.color != old_color:
            StudySchedule.all_objects.filter(subject=subject, user=user).update(
                subject_name_snapshot=subject.name,
                subject_color_snapshot=subject.color,
            )
            subject.sync_historical_snapshots()

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='study',
            record_id=subject.pk,
            record_title="Study Subject Record",
            changes={
                'entity': 'StudySubject',
                'color': subject.color,
                'target_hours': str(subject.target_hours) if subject.target_hours is not None else None,
                'study_name': subject.name,
                'study_description': subject.description,
            },
        )
        return subject

    @classmethod
    @transaction.atomic
    def toggle_archive_subject(cls, user, subject):
        if subject.user_id != user.pk:
            raise PermissionError(_("Cannot archive study subject belonging to another account."))
        if subject.is_deleted:
            raise ValidationError(_("Restore study subject before archiving."))
        subject.is_archived = not subject.is_archived
        subject.archived_at = timezone.now() if subject.is_archived else None
        subject.save(update_fields=['is_archived', 'archived_at', 'updated_at'])

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='study',
            record_id=subject.pk,
            record_title="Study Subject Record",
            changes={'entity': 'StudySubject', 'is_archived': subject.is_archived},
        )
        return subject

    @classmethod
    @transaction.atomic
    def delete_subject(cls, user, subject):
        if subject.user_id != user.pk:
            raise PermissionError(_("Cannot delete study subject belonging to another account."))
        subject.sync_historical_snapshots()
        return RecycleBinService.soft_delete(
            instance=subject,
            user=user,
            module_name='study',
            record_title="Study Subject Record",
            original_path='/study/subjects/',
        )

    # =========================================================================
    # 2. STUDY TOPICS & SUBTOPICS (RECURSIVE COMPLETION SYNC)
    # =========================================================================

    @classmethod
    @transaction.atomic
    def recalculate_topic(cls, topic):
        topic = StudyTopic.all_objects.select_for_update().get(pk=topic.pk)
        subs = list(topic.subtopics.filter(is_deleted=False))
        if subs:
            all_done = all(s.is_completed for s in subs)
            if topic.is_completed != all_done:
                topic.is_completed = all_done
                topic.completed_at = timezone.now() if all_done else None
                topic.save(update_fields=['is_completed', 'completed_at', 'updated_at'])
        return topic

    @classmethod
    @transaction.atomic
    def create_topic(cls, user, subject, name, description='', order=0):
        if subject.user_id != user.pk:
            raise PermissionError(_("Cannot add topic to another account's subject."))
        if subject.is_deleted:
            raise ValidationError(_("Restore subject before adding topics."))

        topic = StudyTopic(
            user=user,
            subject=subject,
            name=(name or '').strip(),
            description=(description or '').strip(),
            order=int(order or 0),
        )
        topic.full_clean()
        topic.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='study',
            record_id=topic.pk,
            record_title="Study Topic Record",
            changes={
                'entity': 'StudyTopic',
                'subject_id': str(subject.pk),
                'topic_name': topic.name,
                'study_description': topic.description,
            },
        )
        return topic

    @classmethod
    @transaction.atomic
    def update_topic(cls, user, topic, name=None, description=None, order=None):
        if topic.user_id != user.pk:
            raise PermissionError(_("Cannot modify topic belonging to another account."))
        if topic.is_deleted or topic.subject.is_deleted:
            raise ValidationError(_("Cannot edit a deleted topic."))

        persisted = StudyTopic.objects.select_for_update().get(pk=topic.pk)
        old_name = persisted.name

        if name is not None:
            topic.name = name.strip()
        if description is not None:
            topic.description = description.strip()
        if order is not None:
            topic.order = int(order)

        topic.full_clean()
        topic.save()

        if topic.name != old_name:
            StudySchedule.all_objects.filter(topic=topic, user=user).update(topic_name_snapshot=topic.name)
            topic.sync_historical_snapshots()

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='study',
            record_id=topic.pk,
            record_title="Study Topic Record",
            changes={
                'entity': 'StudyTopic',
                'topic_name': topic.name,
                'study_description': topic.description,
            },
        )
        return topic

    @classmethod
    @transaction.atomic
    def toggle_topic_completion(cls, user, topic):
        if topic.user_id != user.pk:
            raise PermissionError(_("Cannot toggle topic belonging to another account."))
        if topic.is_deleted or topic.subject.is_deleted:
            raise ValidationError(_("Cannot toggle completion on a deleted topic."))

        topic = StudyTopic.objects.select_for_update().get(pk=topic.pk)
        target_state = not topic.is_completed
        topic.is_completed = target_state
        topic.completed_at = timezone.now() if target_state else None
        topic.save(update_fields=['is_completed', 'completed_at', 'updated_at'])

        # If topic has subtopics, propagate completion consistently down to active subtopics
        active_subs = topic.subtopics.filter(is_deleted=False)
        if active_subs.exists():
            active_subs.update(
                is_completed=target_state,
                completed_at=timezone.now() if target_state else None,
            )

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='study',
            record_id=topic.pk,
            record_title="Study Topic Record",
            changes={'entity': 'StudyTopic', 'is_completed': topic.is_completed},
        )
        return topic

    @classmethod
    @transaction.atomic
    def delete_topic(cls, user, topic):
        if topic.user_id != user.pk:
            raise PermissionError(_("Cannot delete topic belonging to another account."))
        topic.sync_historical_snapshots()
        return RecycleBinService.soft_delete(
            instance=topic,
            user=user,
            module_name='study',
            record_title="Study Topic Record",
            parent_id=topic.subject_id,
            original_path=f"/study/subjects/{topic.subject_id}/",
        )

    @classmethod
    @transaction.atomic
    def create_subtopic(cls, user, topic, name, notes='', order=0):
        if topic.user_id != user.pk:
            raise PermissionError(_("Cannot add subtopic to another account's topic."))
        if topic.is_deleted or topic.subject.is_deleted:
            raise ValidationError(_("Restore topic before adding subtopics."))

        subtopic = StudySubtopic(
            user=user,
            topic=topic,
            name=(name or '').strip(),
            notes=(notes or '').strip(),
            order=int(order or 0),
        )
        subtopic.full_clean()
        subtopic.save()
        # Adding an incomplete subtopic automatically updates parent topic completion status
        cls.recalculate_topic(topic)

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='study',
            record_id=subtopic.pk,
            record_title="Study Subtopic Record",
            changes={
                'entity': 'StudySubtopic',
                'topic_id': str(topic.pk),
                'subtopic_name': subtopic.name,
                'study_notes': subtopic.notes,
            },
        )
        return subtopic

    @classmethod
    @transaction.atomic
    def update_subtopic(cls, user, subtopic, name=None, notes=None, order=None):
        if subtopic.user_id != user.pk:
            raise PermissionError(_("Cannot modify subtopic belonging to another account."))
        if subtopic.is_deleted or subtopic.topic.is_deleted or subtopic.topic.subject.is_deleted:
            raise ValidationError(_("Cannot edit a deleted subtopic."))

        persisted = StudySubtopic.objects.select_for_update().get(pk=subtopic.pk)
        old_name = persisted.name

        if name is not None:
            subtopic.name = name.strip()
        if notes is not None:
            subtopic.notes = notes.strip()
        if order is not None:
            subtopic.order = int(order)

        subtopic.full_clean()
        subtopic.save()

        if subtopic.name != old_name:
            StudySchedule.all_objects.filter(subtopic=subtopic, user=user).update(subtopic_name_snapshot=subtopic.name)
            subtopic.sync_historical_snapshots()

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='study',
            record_id=subtopic.pk,
            record_title="Study Subtopic Record",
            changes={
                'entity': 'StudySubtopic',
                'subtopic_name': subtopic.name,
                'study_notes': subtopic.notes,
            },
        )
        return subtopic

    @classmethod
    @transaction.atomic
    def toggle_subtopic_completion(cls, user, subtopic):
        if subtopic.user_id != user.pk:
            raise PermissionError(_("Cannot toggle subtopic belonging to another account."))
        if subtopic.is_deleted or subtopic.topic.is_deleted or subtopic.topic.subject.is_deleted:
            raise ValidationError(_("Cannot toggle completion on a deleted subtopic."))

        subtopic = StudySubtopic.objects.select_for_update().get(pk=subtopic.pk)
        subtopic.is_completed = not subtopic.is_completed
        subtopic.completed_at = timezone.now() if subtopic.is_completed else None
        subtopic.save(update_fields=['is_completed', 'completed_at', 'updated_at'])

        cls.recalculate_topic(subtopic.topic)

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='study',
            record_id=subtopic.pk,
            record_title="Study Subtopic Record",
            changes={'entity': 'StudySubtopic', 'is_completed': subtopic.is_completed},
        )
        return subtopic

    @classmethod
    @transaction.atomic
    def delete_subtopic(cls, user, subtopic):
        if subtopic.user_id != user.pk:
            raise PermissionError(_("Cannot delete subtopic belonging to another account."))
        subtopic.sync_historical_snapshots()
        topic = subtopic.topic
        item = RecycleBinService.soft_delete(
            instance=subtopic,
            user=user,
            module_name='study',
            record_title="Study Subtopic Record",
            parent_id=topic.pk,
            original_path=f"/study/subjects/{topic.subject_id}/",
        )
        cls.recalculate_topic(topic)
        return item

    @classmethod
    def get_subject_progress(cls, subject):
        topics = list(subject.topics.filter(is_deleted=False).prefetch_related('subtopics'))
        total_topics = len(topics)
        completed_topics = 0
        total_subtopics = 0
        completed_subtopics = 0
        pct_sum = 0

        for topic in topics:
            subs = [s for s in topic.subtopics.all() if not s.is_deleted]
            if subs:
                t_done = sum(1 for s in subs if s.is_completed)
                total_subtopics += len(subs)
                completed_subtopics += t_done
                t_pct = round((t_done / len(subs)) * 100)
                if t_done == len(subs):
                    completed_topics += 1
            else:
                t_pct = 100 if topic.is_completed else 0
                if topic.is_completed:
                    completed_topics += 1
            pct_sum += t_pct

        overall_pct = round(pct_sum / total_topics) if total_topics > 0 else 0
        return {
            'total_topics': total_topics,
            'completed_topics': completed_topics,
            'total_subtopics': total_subtopics,
            'completed_subtopics': completed_subtopics,
            'progress_pct': overall_pct,
        }

    # =========================================================================
    # 3. PLANNED STUDY SCHEDULES
    # =========================================================================

    @classmethod
    @transaction.atomic
    def create_schedule(
        cls,
        user,
        subject,
        scheduled_date,
        allocated_minutes=60,
        topic=None,
        subtopic=None,
        start_time=None,
        end_time=None,
        notes='',
    ):
        if subject.user_id != user.pk:
            raise PermissionError(_("Cannot create study schedule for another account's subject."))
        if subject.is_deleted:
            raise ValidationError(_("Cannot schedule study for a deleted subject."))
        if topic is not None:
            if topic.user_id != user.pk:
                raise PermissionError(_("Topic belongs to another account."))
            if topic.is_deleted or topic.subject_id != subject.pk:
                raise ValidationError(_("Selected topic does not belong to the chosen subject."))
        if subtopic is not None:
            if subtopic.user_id != user.pk:
                raise PermissionError(_("Subtopic belongs to another account."))
            if not topic or subtopic.is_deleted or subtopic.topic_id != topic.pk:
                raise ValidationError(_("Selected subtopic does not belong to the chosen topic."))

        computed_mins = int(allocated_minutes or 0)
        if start_time and end_time and not allocated_minutes:
            # Auto-derive minutes if omitted while start/end are given
            computed_mins = (end_time.hour * 60 + end_time.minute) - (start_time.hour * 60 + start_time.minute)

        schedule = StudySchedule(
            user=user,
            subject=subject,
            subject_name_snapshot=subject.name,
            subject_color_snapshot=subject.color,
            topic=topic,
            topic_name_snapshot=topic.name if topic else '',
            subtopic=subtopic,
            subtopic_name_snapshot=subtopic.name if subtopic else '',
            scheduled_date=scheduled_date,
            start_time=start_time,
            end_time=end_time,
            allocated_minutes=computed_mins,
            notes=(notes or '').strip(),
        )
        schedule.full_clean()
        schedule.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='study',
            record_id=schedule.pk,
            record_title=f"Study Schedule ({schedule.scheduled_date.isoformat()})",
            changes={
                'entity': 'StudySchedule',
                'scheduled_date': schedule.scheduled_date.isoformat(),
                'allocated_minutes': schedule.allocated_minutes,
                'subject_name': subject.name,
                'topic_name': topic.name if topic else '',
                'schedule_notes': schedule.notes,
            },
        )
        return schedule

    @classmethod
    @transaction.atomic
    def update_schedule(
        cls,
        user,
        schedule,
        subject=None,
        scheduled_date=None,
        allocated_minutes=None,
        topic=None,
        subtopic=None,
        start_time=None,
        end_time=None,
        notes=None,
        update_hierarchy=False,
        update_times=False,
    ):
        if schedule.user_id != user.pk:
            raise PermissionError(_("Cannot modify study schedule belonging to another account."))
        if schedule.is_deleted:
            raise ValidationError(_("Restore study schedule from Recycle Bin before editing."))

        if subject is not None:
            if subject.user_id != user.pk:
                raise PermissionError(_("Subject belongs to another account."))
            if subject.is_deleted:
                raise ValidationError(_("Cannot assign a deleted subject."))
            schedule.subject = subject
            schedule.subject_name_snapshot = subject.name
            schedule.subject_color_snapshot = subject.color
        if update_hierarchy or topic is not None:
            schedule.topic = topic
            schedule.topic_name_snapshot = topic.name if topic else ''
        if update_hierarchy or subtopic is not None:
            schedule.subtopic = subtopic
            schedule.subtopic_name_snapshot = subtopic.name if subtopic else ''
        if scheduled_date is not None:
            schedule.scheduled_date = scheduled_date
        if allocated_minutes is not None:
            schedule.allocated_minutes = int(allocated_minutes)
        if update_times or start_time is not None:
            schedule.start_time = start_time
        if update_times or end_time is not None:
            schedule.end_time = end_time
        if notes is not None:
            schedule.notes = notes.strip()

        schedule.full_clean()
        schedule.save()

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='study',
            record_id=schedule.pk,
            record_title=f"Study Schedule ({schedule.scheduled_date.isoformat()})",
            changes={
                'entity': 'StudySchedule',
                'scheduled_date': schedule.scheduled_date.isoformat(),
                'allocated_minutes': schedule.allocated_minutes,
                'schedule_notes': schedule.notes,
            },
        )
        return schedule

    @classmethod
    @transaction.atomic
    def toggle_schedule_completion(cls, user, schedule):
        if schedule.user_id != user.pk:
            raise PermissionError(_("Cannot update study schedule belonging to another account."))
        if schedule.is_deleted:
            raise ValidationError(_("Cannot update a deleted study schedule."))
        schedule.is_completed = not schedule.is_completed
        schedule.completed_at = timezone.now() if schedule.is_completed else None
        schedule.save(update_fields=['is_completed', 'completed_at', 'updated_at'])

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='study',
            record_id=schedule.pk,
            record_title=f"Study Schedule ({schedule.scheduled_date.isoformat()})",
            changes={'entity': 'StudySchedule', 'is_completed': schedule.is_completed},
        )
        return schedule

    @classmethod
    @transaction.atomic
    def delete_schedule(cls, user, schedule):
        if schedule.user_id != user.pk:
            raise PermissionError(_("Cannot delete study schedule belonging to another account."))
        return RecycleBinService.soft_delete(
            instance=schedule,
            user=user,
            module_name='study',
            record_title=f"Study Schedule ({schedule.scheduled_date.isoformat()})",
            original_path='/study/planner/',
        )

    @classmethod
    def get_planner_window(cls, user, mode='weekly', anchor_date=None):
        ref = anchor_date or get_user_today(user)
        if mode == 'daily':
            start_date, end_date = ref, ref
        else:
            first_day = get_user_first_day_of_week(user)
            start_date, end_date = get_week_bounds(ref, first_day_of_week=first_day)

        schedules = list(
            StudySchedule.objects.select_related('subject', 'topic', 'subtopic')
            .filter(user=user, is_deleted=False, scheduled_date__gte=start_date, scheduled_date__lte=end_date)
            .filter(Q(subject__isnull=True) | Q(subject__is_deleted=False))
            .order_by('scheduled_date', 'start_time', '-created_at')
        )

        # Actual STUDY time entries in window
        study_entries = list(
            TimeEntry.objects.filter(
                user=user, is_deleted=False, target_type='STUDY',
                date__gte=start_date, date__lte=end_date,
            )
        )
        # Also include linked task TimeEntries so linked study task work reflects in actual study time
        linked_task_ids = list(
            StudyTaskLink.objects.filter(user=user, subject__is_deleted=False, task__is_deleted=False)
            .values_list('task_id', flat=True).distinct()
        )
        if linked_task_ids:
            study_entries += list(
                TimeEntry.objects.filter(
                    user=user, is_deleted=False, target_type='TASK', task_id__in=linked_task_ids,
                    date__gte=start_date, date__lte=end_date,
                )
            )

        day_map = OrderedDict()
        cursor = start_date
        while cursor <= end_date:
            day_map[cursor] = {
                'date': cursor,
                'schedules': [],
                'planned_minutes': 0,
                'actual_seconds': 0,
            }
            cursor += timedelta(days=1)

        for sc in schedules:
            if sc.scheduled_date in day_map:
                day_map[sc.scheduled_date]['schedules'].append(sc)
                day_map[sc.scheduled_date]['planned_minutes'] += sc.allocated_minutes

        for entry in study_entries:
            if entry.date in day_map:
                day_map[entry.date]['actual_seconds'] += entry.duration_seconds

        total_planned_minutes = 0
        total_actual_seconds = 0
        completed_schedules = sum(1 for sc in schedules if sc.is_completed)
        for day_rec in day_map.values():
            total_planned_minutes += day_rec['planned_minutes']
            total_actual_seconds += day_rec['actual_seconds']
            day_rec['formatted_planned'] = format_duration_seconds(day_rec['planned_minutes'] * 60, include_seconds=False)
            day_rec['formatted_actual'] = format_duration_seconds(day_rec['actual_seconds'], include_seconds=False)

        return {
            'mode': mode,
            'anchor_date': ref,
            'start_date': start_date,
            'end_date': end_date,
            'days': list(day_map.values()),
            'total_schedules': len(schedules),
            'completed_schedules': completed_schedules,
            'total_planned_minutes': total_planned_minutes,
            'formatted_planned_total': format_duration_seconds(total_planned_minutes * 60, include_seconds=False),
            'total_actual_seconds': total_actual_seconds,
            'formatted_actual_total': format_duration_seconds(total_actual_seconds, include_seconds=False),
        }

    # =========================================================================
    # 4. INTEGRATIONS: REUSING TASKS, GOALS, HABITS, NOTES & TIME TRACKING
    # =========================================================================

    @classmethod
    def _validate_link_scope(cls, user, subject, topic=None, subtopic=None):
        if subject.user_id != user.pk:
            raise PermissionError(_("Cannot modify links on another account's subject."))
        if subject.is_deleted:
            raise ValidationError(_("Restore study subject before managing links."))
        if topic is not None:
            if topic.user_id != user.pk:
                raise PermissionError(_("Topic belongs to another account."))
            if topic.is_deleted or topic.subject_id != subject.pk:
                raise ValidationError(_("Topic does not belong to this subject."))
        if subtopic is not None:
            if subtopic.user_id != user.pk:
                raise PermissionError(_("Subtopic belongs to another account."))
            if not topic or subtopic.is_deleted or subtopic.topic_id != topic.pk:
                raise ValidationError(_("Subtopic does not belong to the chosen topic."))

    @classmethod
    @transaction.atomic
    def create_and_link_study_task(
        cls,
        user,
        subject,
        title,
        priority='MEDIUM',
        due_date=None,
        estimated_duration_minutes=None,
        description='',
        topic=None,
        subtopic=None,
    ):
        cls._validate_link_scope(user, subject, topic=topic, subtopic=subtopic)
        task = TaskService.create_task(
            user=user,
            title=title,
            description=description,
            priority=priority,
            due_date=due_date,
            estimated_duration_minutes=estimated_duration_minutes,
        )
        link = StudyTaskLink.objects.create(
            user=user, subject=subject, topic=topic, subtopic=subtopic, task=task
        )
        return task, link

    @classmethod
    @transaction.atomic
    def link_existing_task(cls, user, subject, task, topic=None, subtopic=None):
        cls._validate_link_scope(user, subject, topic=topic, subtopic=subtopic)
        if task.user_id != user.pk:
            raise PermissionError(_("Cannot link task belonging to another account."))
        if task.is_deleted:
            raise ValidationError(_("Cannot link a soft-deleted task."))
        link, created = StudyTaskLink.objects.update_or_create(
            subject=subject,
            task=task,
            defaults={'user': user, 'topic': topic, 'subtopic': subtopic},
        )
        if created:
            ActivityLogger.log(
                user=user,
                action='CREATE',
                module_name='study',
                record_id=link.pk,
                record_title="Study Task Link",
                changes={'entity': 'StudyTaskLink', 'subject_id': str(subject.pk), 'task_id': str(task.pk)},
            )
        return link

    @classmethod
    @transaction.atomic
    def unlink_study_task(cls, user, link):
        if link.user_id != user.pk:
            raise PermissionError(_("Cannot remove link belonging to another account."))
        link_id = link.pk
        link.delete()
        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='study',
            record_id=link_id,
            record_title="Study Task Link",
            changes={'entity': 'StudyTaskLink'},
        )

    @classmethod
    @transaction.atomic
    def link_goal(cls, user, subject, goal, topic=None):
        cls._validate_link_scope(user, subject, topic=topic)
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot link goal belonging to another account."))
        if goal.is_deleted:
            raise ValidationError(_("Cannot link a soft-deleted goal."))
        link, created = StudyGoalLink.objects.update_or_create(
            subject=subject,
            goal=goal,
            defaults={'user': user, 'topic': topic},
        )
        if created:
            ActivityLogger.log(
                user=user,
                action='CREATE',
                module_name='study',
                record_id=link.pk,
                record_title="Study Goal Link",
                changes={'entity': 'StudyGoalLink', 'subject_id': str(subject.pk), 'goal_id': str(goal.pk)},
            )
        return link

    @classmethod
    @transaction.atomic
    def unlink_study_goal(cls, user, link):
        if link.user_id != user.pk:
            raise PermissionError(_("Cannot remove link belonging to another account."))
        link_id = link.pk
        link.delete()
        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='study',
            record_id=link_id,
            record_title="Study Goal Link",
            changes={'entity': 'StudyGoalLink'},
        )

    @classmethod
    @transaction.atomic
    def link_habit(cls, user, subject, habit):
        cls._validate_link_scope(user, subject)
        if habit.user_id != user.pk:
            raise PermissionError(_("Cannot link habit belonging to another account."))
        if habit.is_deleted:
            raise ValidationError(_("Cannot link a soft-deleted habit."))
        link, created = StudyHabitLink.objects.update_or_create(
            subject=subject,
            habit=habit,
            defaults={'user': user},
        )
        if created:
            ActivityLogger.log(
                user=user,
                action='CREATE',
                module_name='study',
                record_id=link.pk,
                record_title="Study Habit Link",
                changes={'entity': 'StudyHabitLink', 'subject_id': str(subject.pk), 'habit_id': str(habit.pk)},
            )
        return link

    @classmethod
    @transaction.atomic
    def unlink_study_habit(cls, user, link):
        if link.user_id != user.pk:
            raise PermissionError(_("Cannot remove link belonging to another account."))
        link_id = link.pk
        link.delete()
        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='study',
            record_id=link_id,
            record_title="Study Habit Link",
            changes={'entity': 'StudyHabitLink'},
        )

    @classmethod
    @transaction.atomic
    def link_note(cls, user, subject, note, topic=None, subtopic=None):
        cls._validate_link_scope(user, subject, topic=topic, subtopic=subtopic)
        if note.user_id != user.pk:
            raise PermissionError(_("Cannot link note belonging to another account."))
        if note.is_deleted:
            raise ValidationError(_("Cannot link a soft-deleted note."))
        link, created = StudyNoteLink.objects.update_or_create(
            subject=subject,
            note=note,
            defaults={'user': user, 'topic': topic, 'subtopic': subtopic},
        )
        if created:
            ActivityLogger.log(
                user=user,
                action='CREATE',
                module_name='study',
                record_id=link.pk,
                record_title="Study Note Link",
                changes={'entity': 'StudyNoteLink', 'subject_id': str(subject.pk), 'note_id': str(note.pk)},
            )
        return link

    @classmethod
    @transaction.atomic
    def create_and_link_study_note(cls, user, subject, title, content, topic=None, subtopic=None):
        cls._validate_link_scope(user, subject, topic=topic, subtopic=subtopic)
        note = NoteService.create_note(user=user, title=title, content=content)
        link = StudyNoteLink.objects.create(
            user=user, subject=subject, topic=topic, subtopic=subtopic, note=note
        )
        return note, link

    @classmethod
    @transaction.atomic
    def unlink_study_note(cls, user, link):
        if link.user_id != user.pk:
            raise PermissionError(_("Cannot remove link belonging to another account."))
        link_id = link.pk
        link.delete()
        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='study',
            record_id=link_id,
            record_title="Study Note Link",
            changes={'entity': 'StudyNoteLink'},
        )

    # =========================================================================
    # 5. TIME TRACKING INTEGRATION & STUDY HOURS ANALYTICS
    # =========================================================================

    @classmethod
    def get_subject_time_entries(cls, user, subject):
        """
        Returns unified TimeEntry rows for a subject:
        direct STUDY entries (study_subject=subject) PLUS Task entries on linked study tasks,
        strictly without duplicating any row.
        """
        if subject.user_id != user.pk:
            raise PermissionError(_("Cannot access study hours belonging to another account."))

        linked_task_ids = list(
            StudyTaskLink.objects.filter(user=user, subject=subject, task__is_deleted=False)
            .values_list('task_id', flat=True)
        )
        q = Q(target_type='STUDY', study_subject=subject)
        if linked_task_ids:
            q |= Q(target_type='TASK', task_id__in=linked_task_ids)

        return list(
            TimeEntry.objects.select_related('study_subject', 'study_topic', 'study_subtopic', 'task')
            .filter(user=user, is_deleted=False)
            .filter(q)
            .distinct()
            .order_by('-date', '-started_at', '-created_at')
        )

    @classmethod
    def get_subject_time_summary(cls, user, subject):
        entries = cls.get_subject_time_entries(user, subject)
        total_seconds = sum(e.duration_seconds for e in entries)
        hours_decimal = round(Decimal(total_seconds) / Decimal(3600), 1)
        target_pct = None
        if subject.target_hours and subject.target_hours > Decimal('0.0'):
            target_pct = min(100, round(float((hours_decimal / subject.target_hours) * Decimal(100))))

        return {
            'entries': entries,
            'entry_count': len(entries),
            'total_seconds': total_seconds,
            'formatted_total': format_duration_seconds(total_seconds, include_seconds=False),
            'total_hours': hours_decimal,
            'target_pct': target_pct,
        }

    @classmethod
    def get_study_hours_analytics(cls, user, start_date, end_date, subject_filter=None):
        """
        Aggregates study hours across both direct STUDY TimeEntry logs (including snapshot rows
        whose StudySubject was deleted/purged!) and Study-linked Task TimeEntries.
        """
        linked_task_links = list(
            StudyTaskLink.objects.select_related('subject')
            .filter(user=user, subject__is_deleted=False, task__is_deleted=False)
        )
        task_to_subject = {lnk.task_id: lnk.subject for lnk in linked_task_links}
        linked_task_ids = list(task_to_subject.keys())

        q = Q(target_type='STUDY')
        if linked_task_ids and subject_filter is None:
            q |= Q(target_type='TASK', task_id__in=linked_task_ids)
        elif linked_task_ids and subject_filter is not None:
            subj_tasks = [lnk.task_id for lnk in linked_task_links if lnk.subject_id == subject_filter.pk]
            if subj_tasks:
                q |= Q(target_type='TASK', task_id__in=subj_tasks)

        entries_qs = (
            TimeEntry.objects.select_related('study_subject', 'study_topic', 'study_subtopic', 'task')
            .filter(user=user, is_deleted=False, date__gte=start_date, date__lte=end_date)
            .filter(q)
        )
        if subject_filter is not None:
            entries_qs = entries_qs.filter(
                Q(study_subject=subject_filter) | Q(target_type='TASK', task__study_links__subject=subject_filter)
            )
        entries = list(entries_qs.distinct().order_by('-date', '-started_at', '-created_at'))

        total_seconds = 0
        by_subject = {}
        daily_map = OrderedDict()
        day_count = (end_date - start_date).days + 1
        if day_count <= 31:
            c = start_date
            while c <= end_date:
                daily_map[c] = {'date': c, 'seconds': 0}
                c += timedelta(days=1)

        for entry in entries:
            total_seconds += entry.duration_seconds
            if entry.date in daily_map:
                daily_map[entry.date]['seconds'] += entry.duration_seconds

            if entry.target_type == 'STUDY':
                s_name = (
                    entry.study_subject.name
                    if (entry.study_subject and not entry.study_subject.is_deleted)
                    else (entry.category_name_snapshot or 'Deleted Subject')
                )
                s_color = (
                    entry.study_subject.color
                    if (entry.study_subject and not entry.study_subject.is_deleted)
                    else (entry.category_color_snapshot or '#3B82F6')
                )
            else:
                subj = task_to_subject.get(entry.task_id)
                s_name = subj.name if subj else (entry.category_name_snapshot or 'Linked Task')
                s_color = subj.color if subj else '#6366F1'

            rec = by_subject.setdefault(s_name, {'name': s_name, 'color': s_color, 'seconds': 0, 'count': 0})
            rec['seconds'] += entry.duration_seconds
            rec['count'] += 1

        subject_breakdown = sorted(by_subject.values(), key=lambda x: x['seconds'], reverse=True)
        for item in subject_breakdown:
            item['formatted'] = format_duration_seconds(item['seconds'], include_seconds=False)
            item['pct'] = round((item['seconds'] / total_seconds) * 100) if total_seconds > 0 else 0

        daily_trend = list(daily_map.values())
        max_sec = max((d['seconds'] for d in daily_trend), default=0)
        for d in daily_trend:
            d['formatted'] = format_duration_seconds(d['seconds'], include_seconds=False)
            d['bar_pct'] = round((d['seconds'] / max_sec) * 100) if max_sec > 0 else 0

        return {
            'entries': entries,
            'entry_count': len(entries),
            'total_seconds': total_seconds,
            'formatted_total': format_duration_seconds(total_seconds, include_seconds=False),
            'total_hours': round(Decimal(total_seconds) / Decimal(3600), 1),
            'subject_breakdown': subject_breakdown,
            'daily_trend': daily_trend,
        }
