import datetime
from django.db import transaction
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from apps.common.services import ActivityLogger, RecycleBinService
from apps.common.models import RecycleBinItem
from .models import Task, TaskCategory, TaskDependency


class TaskService:
    """
    Core business logic engine for Task Management, Nested Subtask Hierarchies,
    Automatic Parent Progress Calculation, and Dependency Graph Integrity.
    """

    # =========================================================================
    # 1. PROGRESS CALCULATION & HIERARCHY PROPAGATION
    # =========================================================================

    @classmethod
    def calculate_single_task_progress(cls, task):
        """
        Calculates progress for a single task without writing to database.
        - Leaf task (no active subtasks):
            COMPLETED: 100%
            IN_PROGRESS: 50%
            PENDING: 0%
        - Parent task (with active subtasks):
            Equi-weighted average of direct children progress: round(sum(child_progress) / N).
        """
        active_children = list(task.subtasks.filter(is_deleted=False))
        if not active_children:
            if task.status == 'COMPLETED':
                return 100
            elif task.status == 'IN_PROGRESS':
                return 50
            return 0

        total_children_progress = sum(cls.calculate_single_task_progress(child) for child in active_children)
        return int((total_children_progress / len(active_children)) + 0.5)

    @classmethod
    @transaction.atomic
    def recalculate_and_propagate(cls, task):
        """
        Recursively calculates task progress and propagates updates upward to all ancestors.
        Guarantees parent status and progress remain strictly consistent.
        """
        if not task or task.is_deleted:
            return

        active_children = list(task.subtasks.filter(is_deleted=False))

        if not active_children:
            # Leaf node: progress matches status
            if task.status == 'COMPLETED':
                new_progress = 100
            elif task.status == 'IN_PROGRESS':
                new_progress = 50
            else:
                new_progress = 0
        else:
            # Parent node: composite of children
            children_progresses = []
            all_completed = True
            any_active = False

            for child in active_children:
                prog = child.progress
                children_progresses.append(prog)
                if child.status != 'COMPLETED':
                    all_completed = False
                if child.status in ('IN_PROGRESS', 'COMPLETED') or prog > 0:
                    any_active = True

            new_progress = int((sum(children_progresses) / len(active_children)) + 0.5)

            # Maintain parent status consistency
            if all_completed and len(active_children) > 0:
                task.status = 'COMPLETED'
                if not task.completed_at:
                    task.completed_at = timezone.now()
            elif any_active or new_progress > 0:
                task.status = 'IN_PROGRESS'
                task.completed_at = None
            else:
                # All children are PENDING (0% progress)
                if task.status == 'COMPLETED':
                    task.status = 'PENDING'
                    task.completed_at = None

        if task.progress != new_progress:
            task.progress = new_progress

        task.save(update_fields=['progress', 'status', 'completed_at', 'updated_at'])

        # Propagate upward to parent
        if task.parent_id:
            parent = Task.objects.filter(pk=task.parent_id, is_deleted=False).first()
            if parent:
                cls.recalculate_and_propagate(parent)

    # =========================================================================
    # 2. TASK & SUBTASK CRUD
    # =========================================================================

    @classmethod
    @transaction.atomic
    def create_task(cls, user, title, description="", priority='MEDIUM',
                    due_date=None, category=None, parent=None, status='PENDING',
                    estimated_duration_minutes=None):
        """
        Creates a new task or subtask and synchronizes hierarchy progress.
        """
        if parent and parent.user_id != user.pk:
            raise ValidationError({'parent': _("Parent task belongs to a different account.")})

        if category and category.user_id != user.pk:
            raise ValidationError({'category': _("Category belongs to a different account.")})

        if estimated_duration_minutes is not None and estimated_duration_minutes < 1:
            raise ValidationError({'estimated_duration_minutes': _("Estimated duration must be at least 1 minute.")})

        task = Task(
            user=user,
            title=title.strip(),
            description=description.strip(),
            priority=priority,
            due_date=due_date,
            category=category,
            parent=parent,
            status=status,
            estimated_duration_minutes=estimated_duration_minutes,
        )
        task.save()

        # Recalculate leaf progress and propagate upward to any parent hierarchy
        cls.recalculate_and_propagate(task)

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='tasks',
            record_id=task.id,
            record_title=task.title,
            changes={
                'priority': priority,
                'status': status,
                'due_date': due_date.isoformat() if due_date else None,
                'estimated_duration_minutes': estimated_duration_minutes,
                'description': description or "",
                'category': category.name if category else None,
                'category_id': str(category.id) if category else None,
                'parent_id': str(parent.id) if parent else None,
                'parent_title': parent.title if parent else None,
                'is_subtask': bool(parent)
            }
        )
        return task

    @classmethod
    @transaction.atomic
    def update_task(cls, user, task, new_data):
        """
        Updates task attributes, handles potential parent changes, and propagates progress.
        Records granular audit log diffs for title, description, priority, status, due_date,
        category assignment/reassignment, and parent-child hierarchy changes.
        """
        if task.user_id != user.pk:
            raise PermissionError(_("Cannot modify tasks belonging to another account."))

        old_parent_id = task.parent_id
        old_parent_title = task.parent.title if task.parent else None
        old_status = task.status
        old_priority = task.priority
        old_due = task.due_date
        old_est = task.estimated_duration_minutes
        old_title = task.title
        old_description = task.description or ""
        old_category_id = task.category_id
        old_category_name = task.category.name if task.category else None

        for field, val in new_data.items():
            if hasattr(task, field):
                setattr(task, field, val)

        task.save()

        # Handle parent hierarchy change
        if task.parent_id != old_parent_id:
            if old_parent_id:
                old_parent = Task.objects.filter(pk=old_parent_id, is_deleted=False).first()
                if old_parent:
                    cls.recalculate_and_propagate(old_parent)
            if task.parent_id:
                cls.recalculate_and_propagate(task.parent)

        # Recalculate this task's progress
        cls.recalculate_and_propagate(task)

        changes = {}
        if task.title != old_title:
            changes['title'] = {'old': old_title, 'new': task.title}
        if task.description != old_description:
            changes['description'] = {'old': old_description, 'new': task.description}
        if task.status != old_status:
            changes['status'] = {'old': old_status, 'new': task.status}
        if task.priority != old_priority:
            changes['priority'] = {'old': old_priority, 'new': task.priority}
        if task.due_date != old_due:
            changes['due_date'] = {
                'old': old_due.isoformat() if old_due else None,
                'new': task.due_date.isoformat() if task.due_date else None
            }
        if task.estimated_duration_minutes != old_est:
            changes['estimated_duration_minutes'] = {
                'old': old_est,
                'new': task.estimated_duration_minutes
            }
        if task.category_id != old_category_id:
            new_cat_name = task.category.name if task.category else None
            changes['category'] = {
                'old': old_category_name,
                'new': new_cat_name,
                'old_id': str(old_category_id) if old_category_id else None,
                'new_id': str(task.category_id) if task.category_id else None
            }
        if task.parent_id != old_parent_id:
            new_parent_title = task.parent.title if task.parent else None
            changes['parent'] = {
                'old': old_parent_title,
                'new': new_parent_title,
                'old_id': str(old_parent_id) if old_parent_id else None,
                'new_id': str(task.parent_id) if task.parent_id else None
            }
            changes['parent_id'] = {
                'old': str(old_parent_id) if old_parent_id else None,
                'new': str(task.parent_id) if task.parent_id else None
            }
            changes['hierarchy_change'] = {
                'old_parent': old_parent_title,
                'new_parent': new_parent_title,
                'was_subtask': bool(old_parent_id),
                'is_subtask': bool(task.parent_id)
            }

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='tasks',
            record_id=task.id,
            record_title=task.title,
            changes=changes
        )
        return task

    @classmethod
    @transaction.atomic
    def complete_task(cls, user, task, allow_with_unfinished_prereqs=False):
        """
        Marks task as COMPLETED. If task has unfinished prerequisites and
        allow_with_unfinished_prereqs is False, raises ValidationError.
        When a parent task is marked COMPLETED, marks all descendant subtasks as COMPLETED.
        """
        if task.user_id != user.pk:
            raise PermissionError(_("Cannot modify tasks belonging to another account."))

        unfinished_prereqs = cls.get_unfinished_prerequisites(task)
        if unfinished_prereqs and not allow_with_unfinished_prereqs:
            prereq_titles = ", ".join(f"'{p.title}'" for p in unfinished_prereqs)
            raise ValidationError({
                'prerequisites': _(
                    "Warning: This task has unfinished prerequisites: %(titles)s. "
                    "Confirm acknowledgment to proceed with completion."
                ) % {'titles': prereq_titles}
            })

        # Complete all active descendant subtasks
        descendants = task.get_descendants(include_self=False)
        for desc in descendants:
            if desc.status != 'COMPLETED':
                desc.status = 'COMPLETED'
                desc.progress = 100
                desc.completed_at = timezone.now()
                desc.save(update_fields=['status', 'progress', 'completed_at', 'updated_at'])

        task.status = 'COMPLETED'
        task.progress = 100
        task.completed_at = timezone.now()
        task.save(update_fields=['status', 'progress', 'completed_at', 'updated_at'])

        # Propagate upward to parent
        if task.parent_id:
            cls.recalculate_and_propagate(task.parent)

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='tasks',
            record_id=task.id,
            record_title=task.title,
            changes={'status': 'COMPLETED', 'completed_at': task.completed_at.isoformat()}
        )
        return task

    @classmethod
    @transaction.atomic
    def change_status(cls, user, task, new_status):
        """
        Changes task status (PENDING, IN_PROGRESS, COMPLETED) and updates ancestors.
        """
        if task.user_id != user.pk:
            raise PermissionError(_("Cannot modify tasks belonging to another account."))

        if new_status == 'COMPLETED':
            return cls.complete_task(user, task, allow_with_unfinished_prereqs=True)

        old_status = task.status
        task.status = new_status
        task.completed_at = None

        if not task.subtasks.filter(is_deleted=False).exists():
            task.progress = 50 if new_status == 'IN_PROGRESS' else 0
        task.save(update_fields=['status', 'progress', 'completed_at', 'updated_at'])

        cls.recalculate_and_propagate(task)

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='tasks',
            record_id=task.id,
            record_title=task.title,
            changes={'old_status': old_status, 'new_status': new_status}
        )
        return task

    # =========================================================================
    # 3. RECYCLE BIN & HIERARCHY SOFT DELETION / RESTORATION
    # =========================================================================

    @classmethod
    @transaction.atomic
    def delete_task_hierarchy(cls, user, task):
        """
        Safely soft-deletes a task and its entire descendant hierarchy using RecycleBinService.
        Preserves original parent_id metadata so the exact hierarchy can be restored.
        """
        if task.user_id != user.pk:
            raise PermissionError(_("Cannot delete tasks belonging to another account."))

        descendants = task.get_descendants(include_self=False)
        parent_to_recalc = task.parent

        # 1. Soft-delete all descendants bottom-up or in order
        for desc in descendants:
            if not desc.is_deleted:
                ancestor_titles = [a.title for a in reversed(desc.get_ancestors())]
                original_path = " > ".join(ancestor_titles) if ancestor_titles else ""
                RecycleBinService.soft_delete(
                    instance=desc,
                    user=user,
                    module_name='tasks',
                    record_title=desc.title,
                    parent_id=desc.parent_id,
                    original_path=original_path
                )

        # 2. Soft-delete the task itself
        ancestor_titles = [a.title for a in reversed(task.get_ancestors())]
        original_path = " > ".join(ancestor_titles) if ancestor_titles else ""
        bin_item = RecycleBinService.soft_delete(
            instance=task,
            user=user,
            module_name='tasks',
            record_title=task.title,
            parent_id=task.parent_id,
            original_path=original_path
        )

        # 3. Recalculate surviving parent progress
        if parent_to_recalc:
            cls.recalculate_and_propagate(parent_to_recalc)

        return bin_item

    @classmethod
    def _restore_descendants(cls, user, task):
        """
        Restores soft-deleted descendants that were part of this task's subtree.
        """
        descendant_bin_items = RecycleBinItem.objects.filter(
            user=user,
            module_name='tasks'
        )
        queue = [task.pk]
        while queue:
            curr_parent_id = queue.pop(0)
            child_items = list(descendant_bin_items.filter(parent_id=curr_parent_id))
            for c_item in child_items:
                restored_child = RecycleBinService.restore(c_item, user)
                if restored_child:
                    queue.append(restored_child.pk)

    @classmethod
    @transaction.atomic
    def restore_task_hierarchy(cls, user, bin_item, restore_parent=False, promote_to_root=False):
        """
        Restores a task and its soft-deleted descendant hierarchy from the Recycle Bin.
        Handles two distinct scenarios when original parent is not active:
          Case A: Parent is still in Recycle Bin:
            - If restore_parent=True: restores parent and its complete hierarchy.
            - If promote_to_root=True: confirms promotion to root, preserving original hierarchy in ActivityLog.
            - If neither: raises ValidationError with choices.
          Case B: Parent was permanently purged:
            - Safely restores child at root level with explicit notice and ActivityLog audit trail.
        """
        if bin_item.user_id != user.pk:
            raise PermissionError(_("Cannot restore tasks belonging to another account."))

        orig_parent_id = bin_item.parent_id
        orig_path = bin_item.original_path

        # Case 1: Root task (no parent)
        if not orig_parent_id:
            task = RecycleBinService.restore(bin_item, user)
            if not task or not hasattr(task, 'subtasks'):
                return task
            task.restoration_notice = None
            cls._restore_descendants(user, task)
            cls.recalculate_and_propagate(task)
            return task

        # Check if parent is active in database
        active_parent = Task.objects.filter(pk=orig_parent_id, is_deleted=False).first()

        # Case 2: Parent is already active in database
        if active_parent:
            task = RecycleBinService.restore(bin_item, user)
            if not task or not hasattr(task, 'subtasks'):
                return task
            task.restoration_notice = None
            if task.parent_id != orig_parent_id:
                task.parent = active_parent
                task.save(update_fields=['parent', 'updated_at'])
            cls._restore_descendants(user, task)
            cls.recalculate_and_propagate(task)
            cls.recalculate_and_propagate(active_parent)
            return task

        # Parent is not active. Check if parent still exists in Recycle Bin or DB (Case A vs Case B)
        parent_bin = RecycleBinItem.objects.filter(user=user, record_id=orig_parent_id).first()
        parent_is_soft_deleted = parent_bin is not None or Task.all_objects.filter(pk=orig_parent_id, is_deleted=True).exists()

        if parent_is_soft_deleted:
            # =================================================================
            # CASE A: Parent is still in the Recycle Bin
            # =================================================================
            if restore_parent:
                # Option 1: Restore parent and complete hierarchy
                if parent_bin:
                    return cls.restore_task_hierarchy(user, parent_bin)
                else:
                    p_inst = Task.all_objects.filter(pk=orig_parent_id).first()
                    if p_inst:
                        p_inst.restore()
                        return cls.restore_task_hierarchy(user, bin_item)

            elif promote_to_root:
                # Option 2: Restore child only at root level (user confirmed)
                task = RecycleBinService.restore(bin_item, user)
                if not task or not hasattr(task, 'subtasks'):
                    return task
                task.parent = None
                task.save(update_fields=['parent', 'updated_at'])
                path_info = f" (Original hierarchy: {orig_path})" if orig_path else ""
                task.restoration_notice = _(
                    "Notice: Restored '%(title)s' at root level as confirmed.%(path)s"
                ) % {'title': task.title, 'path': path_info}

                ActivityLogger.log(
                    user=user,
                    action='RESTORE',
                    module_name='tasks',
                    record_id=task.id,
                    record_title=task.title,
                    changes={
                        'promoted_to_root': True,
                        'confirmed_by_user': True,
                        'original_parent_id': str(orig_parent_id),
                        'original_path': orig_path,
                        'reason': 'User confirmed promotion to root level while parent remains in Recycle Bin.'
                    }
                )
                cls._restore_descendants(user, task)
                cls.recalculate_and_propagate(task)
                return task

            else:
                # Do NOT automatically discard original parent relationship!
                parent_title = parent_bin.record_title if parent_bin else ""
                raise ValidationError({
                    'parent_in_recycle_bin': _(
                        "The original parent task is still in the Recycle Bin. "
                        "Choose to restore parent hierarchy or confirm promotion to root level."
                    ),
                    'parent_id': orig_parent_id,
                    'original_path': orig_path,
                    'parent_title': parent_title
                })

        else:
            # =================================================================
            # CASE B: Parent has been permanently purged
            # =================================================================
            task = RecycleBinService.restore(bin_item, user)
            if not task or not hasattr(task, 'subtasks'):
                return task
            task.parent = None
            task.save(update_fields=['parent', 'updated_at'])
            path_info = f" (Original hierarchy: {orig_path})" if orig_path else ""
            task.restoration_notice = _(
                "Notice: Original parent task was permanently deleted. Restored '%(title)s' at the root level to prevent data loss.%(path)s"
            ) % {'title': task.title, 'path': path_info}

            ActivityLogger.log(
                user=user,
                action='RESTORE',
                module_name='tasks',
                record_id=task.id,
                record_title=task.title,
                changes={
                    'promoted_to_root': True,
                    'original_parent_id': str(orig_parent_id),
                    'original_path': orig_path,
                    'reason': 'Original parent was permanently deleted.'
                }
            )
            cls._restore_descendants(user, task)
            cls.recalculate_and_propagate(task)
            return task

    # =========================================================================
    # 4. DEPENDENCY GRAPH MANAGEMENT
    # =========================================================================

    @classmethod
    def get_unfinished_prerequisites(cls, task):
        """
        Returns a list of prerequisite tasks that are not yet COMPLETED.
        """
        return list(task.prerequisites.filter(is_deleted=False).exclude(status='COMPLETED'))

    @classmethod
    @transaction.atomic
    def add_dependency(cls, user, task, prerequisite):
        """
        Adds prerequisite to task (edge: prerequisite -> task).
        Validates ownership, prevents self-dependency, and detects cycles via DFS.
        """
        if task.user_id != user.pk or prerequisite.user_id != user.pk:
            raise PermissionError(_("Both tasks must belong to your account."))

        if task.pk == prerequisite.pk:
            raise ValidationError(_("A task cannot depend on itself."))

        if TaskDependency.objects.filter(task=task, prerequisite=prerequisite).exists():
            raise ValidationError(_("This dependency relationship already exists."))

        # Check for circular dependency
        if TaskDependency._creates_dependency_cycle(task, prerequisite):
            raise ValidationError(_(
                "Cannot add prerequisite: this would create a circular dependency between tasks."
            ))

        dep = TaskDependency(
            user=user,
            task=task,
            prerequisite=prerequisite
        )
        dep.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='tasks',
            record_id=dep.id,
            record_title=f"{prerequisite.title} -> {task.title}",
            changes={
                'task_id': str(task.id),
                'task_title': task.title,
                'prerequisite_id': str(prerequisite.id),
                'prerequisite_title': prerequisite.title
            }
        )
        return dep

    @classmethod
    @transaction.atomic
    def remove_dependency(cls, user, dependency_id):
        """
        Removes a dependency relationship.
        """
        dep = TaskDependency.objects.filter(pk=dependency_id, user=user).first()
        if not dep:
            raise ValidationError(_("Dependency record not found."))

        title = str(dep)
        dep_id = dep.id
        dep.delete()

        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='tasks',
            record_id=dep_id,
            record_title=title,
            changes={'deleted': True}
        )
        return True

    # =========================================================================
    # 5. CATEGORY MANAGEMENT
    # =========================================================================

    @classmethod
    @transaction.atomic
    def create_category(cls, user, name, description="", color="#6366F1", icon="tag"):
        cat = TaskCategory(
            user=user,
            name=name.strip(),
            description=description.strip(),
            color=color.strip(),
            icon=icon.strip()
        )
        cat.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='tasks',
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
    def update_category(cls, user, category, name, description="", color="#6366F1", icon="tag"):
        if category.user_id != user.pk:
            raise PermissionError(_("Cannot modify categories belonging to another account."))

        old_name = category.name
        old_desc = category.description or ""
        old_color = category.color
        old_icon = category.icon

        category.name = name.strip()
        category.description = description.strip()
        category.color = color.strip()
        category.icon = icon.strip()
        category.save()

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
            module_name='tasks',
            record_id=category.id,
            record_title=category.name,
            changes=changes
        )
        return category

    @classmethod
    @transaction.atomic
    def delete_category(cls, user, category):
        """
        Deletes a category. All associated tasks have category set to NULL.
        Tasks are never deleted when their category is deleted.
        """
        if category.user_id != user.pk:
            raise PermissionError(_("Cannot delete categories belonging to another account."))

        cat_title = category.name
        cat_id = category.id
        unlinked_tasks_count = Task.objects.filter(user=user, category=category).count()
        category.delete()

        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='tasks',
            record_id=cat_id,
            record_title=cat_title,
            changes={
                'deleted': True,
                'unlinked_tasks_count': unlinked_tasks_count
            }
        )
        return True
