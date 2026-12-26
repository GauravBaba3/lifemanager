import datetime
from django.test import TestCase, Client
from django.utils import timezone
from django.urls import reverse
from django.core.exceptions import ValidationError
from django.contrib.auth import get_user_model

from apps.common.models import RecycleBinItem, ActivityLog, Tag
from apps.common.services import RecycleBinService, search_registry
from apps.tasks.models import Task, TaskDependency
from apps.tasks.services import TaskService

User = get_user_model()


class TasksBaseTestCase(TestCase):
    def setUp(self):
        self.user1 = User.objects.create_user(
            email='alice@example.com',
            username='alice',
            password='Password123!',
            first_name='Alice',
            last_name='Smith'
        )
        self.user2 = User.objects.create_user(
            email='bob@example.com',
            username='bob',
            password='Password123!',
            first_name='Bob',
            last_name='Jones'
        )
        self.client1 = Client()
        self.client1.force_login(self.user1)

        self.client2 = Client()
        self.client2.force_login(self.user2)

        self.cat1 = Tag.objects.create(
            user=self.user1,
            name='Engineering',
            color='#3B82F6'
        )


class TaskCRUDAndHierarchyTests(TasksBaseTestCase):
    """
    Tests for basic task CRUD, multi-level nested subtasks, and cycle prevention.
    """

    def test_task_creation_and_attributes(self):
        task = TaskService.create_task(
            user=self.user1,
            title='Build Auth API',
            description='Implement JWT and OAuth',
            priority='HIGH',
            due_date=timezone.localdate() + datetime.timedelta(days=5),
            tags=[self.cat1]
        )
        self.assertEqual(task.title, 'Build Auth API')
        self.assertEqual(task.priority, 'HIGH')
        self.assertEqual(task.status, 'PENDING')
        self.assertEqual(task.progress, 0)
        self.assertTrue(task.is_root)
        self.assertFalse(task.is_overdue)

    def test_multi_level_subtask_hierarchy(self):
        """
        Creates a 4-level deep hierarchy:
        Project Task -> Phase 1 -> Subtask 1.1 -> Subtask 1.1.1
        """
        project = TaskService.create_task(self.user1, 'Project Alpha')
        phase1 = TaskService.create_task(self.user1, 'Phase 1', parent=project)
        sub1_1 = TaskService.create_task(self.user1, 'Subtask 1.1', parent=phase1)
        sub1_1_1 = TaskService.create_task(self.user1, 'Subtask 1.1.1', parent=sub1_1)

        self.assertEqual(project.get_hierarchy_depth(), 0)
        self.assertEqual(phase1.get_hierarchy_depth(), 1)
        self.assertEqual(sub1_1.get_hierarchy_depth(), 2)
        self.assertEqual(sub1_1_1.get_hierarchy_depth(), 3)

        ancestors = sub1_1_1.get_ancestors()
        self.assertEqual(len(ancestors), 3)
        self.assertEqual(ancestors[0], sub1_1)
        self.assertEqual(ancestors[1], phase1)
        self.assertEqual(ancestors[2], project)

        descendants = project.get_descendants()
        self.assertEqual(len(descendants), 3)
        self.assertIn(phase1, descendants)
        self.assertIn(sub1_1, descendants)
        self.assertIn(sub1_1_1, descendants)

    def test_self_parenting_prevention(self):
        task = TaskService.create_task(self.user1, 'Independent Task')
        task.parent = task
        with self.assertRaises(ValidationError):
            task.clean()

    def test_direct_hierarchy_cycle_prevention(self):
        t1 = TaskService.create_task(self.user1, 'Task 1')
        t2 = TaskService.create_task(self.user1, 'Task 2', parent=t1)
        # Attempt to make t1's parent t2 (t1 -> t2 -> t1)
        t1.parent = t2
        with self.assertRaises(ValidationError):
            t1.clean()

    def test_indirect_hierarchy_cycle_prevention(self):
        t1 = TaskService.create_task(self.user1, 'Task 1')
        t2 = TaskService.create_task(self.user1, 'Task 2', parent=t1)
        t3 = TaskService.create_task(self.user1, 'Task 3', parent=t2)
        # Attempt to make t1's parent t3 (t1 -> t2 -> t3 -> t1)
        t1.parent = t3
        with self.assertRaises(ValidationError):
            t1.clean()

    def test_cross_tenant_parent_prevention(self):
        bob_task = TaskService.create_task(self.user2, 'Bob Secret Project')
        with self.assertRaises(ValidationError):
            TaskService.create_task(self.user1, 'Alice Subtask', parent=bob_task)


class AutomaticParentProgressCalculationTests(TasksBaseTestCase):
    """
    Tests for the recursive progress calculation and parent status consistency:
    - No subtasks.
    - One subtask.
    - Multiple subtasks.
    - Nested subtasks.
    - Partially completed hierarchy.
    - Fully completed hierarchy.
    - Adding new incomplete subtask to completed parent.
    - Reopening a completed subtask.
    """

    def test_leaf_task_progress(self):
        task = TaskService.create_task(self.user1, 'Leaf Work')
        self.assertEqual(task.progress, 0)
        self.assertEqual(task.status, 'PENDING')

        TaskService.change_status(self.user1, task, 'IN_PROGRESS')
        task.refresh_from_db()
        self.assertEqual(task.progress, 50)

        TaskService.complete_task(self.user1, task)
        task.refresh_from_db()
        self.assertEqual(task.progress, 100)
        self.assertEqual(task.status, 'COMPLETED')
        self.assertIsNotNone(task.completed_at)

    def test_one_subtask_progress_propagation(self):
        parent = TaskService.create_task(self.user1, 'Parent Task')
        sub = TaskService.create_task(self.user1, 'Only Subtask', parent=parent)

        parent.refresh_from_db()
        self.assertEqual(parent.progress, 0)
        self.assertEqual(parent.status, 'PENDING')

        TaskService.change_status(self.user1, sub, 'IN_PROGRESS')
        parent.refresh_from_db()
        self.assertEqual(parent.progress, 50)
        self.assertEqual(parent.status, 'IN_PROGRESS')

        TaskService.complete_task(self.user1, sub)
        parent.refresh_from_db()
        self.assertEqual(parent.progress, 100)
        self.assertEqual(parent.status, 'COMPLETED')
        self.assertIsNotNone(parent.completed_at)

    def test_multiple_subtasks_progress_average(self):
        parent = TaskService.create_task(self.user1, 'Project Alpha')
        s1 = TaskService.create_task(self.user1, 'Sub 1', parent=parent)
        s2 = TaskService.create_task(self.user1, 'Sub 2', parent=parent)
        s3 = TaskService.create_task(self.user1, 'Sub 3', parent=parent)
        s4 = TaskService.create_task(self.user1, 'Sub 4', parent=parent)

        parent.refresh_from_db()
        self.assertEqual(parent.progress, 0)

        # Complete s1 (100%), s2 in progress (50%), s3 & s4 pending (0%)
        TaskService.complete_task(self.user1, s1)
        TaskService.change_status(self.user1, s2, 'IN_PROGRESS')

        parent.refresh_from_db()
        # round((100 + 50 + 0 + 0) / 4) = 38%
        self.assertEqual(parent.progress, 38)
        self.assertEqual(parent.status, 'IN_PROGRESS')

    def test_nested_subtasks_recursive_progress(self):
        """
        Structure:
        Project
          ├── Phase 1 (N1)
          │     ├── Task 1.1 -> COMPLETED (100%)
          │     └── Task 1.2 -> COMPLETED (100%)
          └── Phase 2 (N2)
                ├── Task 2.1 -> IN_PROGRESS (50%)
                └── Task 2.2 -> PENDING (0%)
        """
        project = TaskService.create_task(self.user1, 'Enterprise Migration')
        phase1 = TaskService.create_task(self.user1, 'Phase 1', parent=project)
        phase2 = TaskService.create_task(self.user1, 'Phase 2', parent=project)

        t1_1 = TaskService.create_task(self.user1, 'Task 1.1', parent=phase1)
        t1_2 = TaskService.create_task(self.user1, 'Task 1.2', parent=phase1)
        t2_1 = TaskService.create_task(self.user1, 'Task 2.1', parent=phase2)
        t2_2 = TaskService.create_task(self.user1, 'Task 2.2', parent=phase2)

        TaskService.complete_task(self.user1, t1_1)
        TaskService.complete_task(self.user1, t1_2)

        phase1.refresh_from_db()
        self.assertEqual(phase1.progress, 100)
        self.assertEqual(phase1.status, 'COMPLETED')

        TaskService.change_status(self.user1, t2_1, 'IN_PROGRESS')
        phase2.refresh_from_db()
        self.assertEqual(phase2.progress, 25)  # (50 + 0) / 2
        self.assertEqual(phase2.status, 'IN_PROGRESS')

        project.refresh_from_db()
        # round((100 + 25) / 2) = 63%
        self.assertEqual(project.progress, 63)
        self.assertEqual(project.status, 'IN_PROGRESS')

    def test_adding_incomplete_subtask_to_completed_parent(self):
        parent = TaskService.create_task(self.user1, 'Website Launch')
        s1 = TaskService.create_task(self.user1, 'Design Home', parent=parent)
        TaskService.complete_task(self.user1, s1)

        parent.refresh_from_db()
        self.assertEqual(parent.status, 'COMPLETED')
        self.assertEqual(parent.progress, 100)

        # Now add new incomplete subtask
        s2 = TaskService.create_task(self.user1, 'Add Analytics', parent=parent, status='PENDING')
        parent.refresh_from_db()
        self.assertEqual(parent.progress, 50)
        self.assertEqual(parent.status, 'IN_PROGRESS')
        self.assertIsNone(parent.completed_at)

    def test_reopening_completed_subtask_updates_parent_status(self):
        parent = TaskService.create_task(self.user1, 'Release V1.0')
        s1 = TaskService.create_task(self.user1, 'Code Review', parent=parent)
        s2 = TaskService.create_task(self.user1, 'Deploy Prod', parent=parent)

        TaskService.complete_task(self.user1, s1)
        TaskService.complete_task(self.user1, s2)

        parent.refresh_from_db()
        self.assertEqual(parent.status, 'COMPLETED')
        self.assertEqual(parent.progress, 100)

        # Reopen s2 back to IN_PROGRESS
        TaskService.change_status(self.user1, s2, 'IN_PROGRESS')
        parent.refresh_from_db()
        self.assertEqual(parent.status, 'IN_PROGRESS')
        self.assertEqual(parent.progress, 75)  # (100 + 50) / 2
        self.assertIsNone(parent.completed_at)


class TaskDependencyGraphTests(TasksBaseTestCase):
    """
    Tests for task prerequisite management, cycle detection, and completion warnings.
    """

    def test_dependency_creation_and_dependents(self):
        db_setup = TaskService.create_task(self.user1, 'Setup Database')
        api_dev = TaskService.create_task(self.user1, 'Develop REST APIs')

        dep = TaskService.add_dependency(self.user1, task=api_dev, prerequisite=db_setup)
        self.assertEqual(dep.task, api_dev)
        self.assertEqual(dep.prerequisite, db_setup)

        self.assertIn(db_setup, api_dev.prerequisites.all())
        self.assertIn(api_dev, db_setup.dependent_tasks.all())

    def test_self_dependency_prevention(self):
        t1 = TaskService.create_task(self.user1, 'Solo Task')
        with self.assertRaises(ValidationError):
            TaskService.add_dependency(self.user1, task=t1, prerequisite=t1)

    def test_direct_dependency_cycle_prevention(self):
        t1 = TaskService.create_task(self.user1, 'Task A')
        t2 = TaskService.create_task(self.user1, 'Task B')
        TaskService.add_dependency(self.user1, task=t2, prerequisite=t1)  # t1 -> t2

        # Attempt t2 -> t1
        with self.assertRaises(ValidationError):
            TaskService.add_dependency(self.user1, task=t1, prerequisite=t2)

    def test_indirect_dependency_cycle_prevention_via_dfs(self):
        """
        Cycle: A -> B -> C -> D -> A
        """
        tA = TaskService.create_task(self.user1, 'Task A')
        tB = TaskService.create_task(self.user1, 'Task B')
        tC = TaskService.create_task(self.user1, 'Task C')
        tD = TaskService.create_task(self.user1, 'Task D')

        TaskService.add_dependency(self.user1, task=tB, prerequisite=tA)  # A -> B
        TaskService.add_dependency(self.user1, task=tC, prerequisite=tB)  # B -> C
        TaskService.add_dependency(self.user1, task=tD, prerequisite=tC)  # C -> D

        # Attempt to make D a prerequisite for A (D -> A, completing cycle A->B->C->D->A)
        with self.assertRaises(ValidationError):
            TaskService.add_dependency(self.user1, task=tA, prerequisite=tD)

    def test_cross_tenant_dependency_prevention(self):
        bob_task = TaskService.create_task(self.user2, 'Bob Task')
        alice_task = TaskService.create_task(self.user1, 'Alice Task')
        with self.assertRaises(PermissionError):
            TaskService.add_dependency(self.user1, task=alice_task, prerequisite=bob_task)

    def test_completion_warning_with_unfinished_prerequisites(self):
        t1 = TaskService.create_task(self.user1, 'Pre Task 1')
        t2 = TaskService.create_task(self.user1, 'Main Task')
        TaskService.add_dependency(self.user1, task=t2, prerequisite=t1)

        # Attempt to complete t2 without acknowledgment -> raises ValidationError
        with self.assertRaises(ValidationError):
            TaskService.complete_task(self.user1, t2, allow_with_unfinished_prereqs=False)

        # Complete with acknowledgment -> succeeds
        TaskService.complete_task(self.user1, t2, allow_with_unfinished_prereqs=True)
        t2.refresh_from_db()
        self.assertEqual(t2.status, 'COMPLETED')


class TaskRecycleBinAndPreservationTests(TasksBaseTestCase):
    """
    Tests for Recycle Bin soft deletion, nested hierarchy deletion, restoration,
    and orphan prevention.
    """

    def test_delete_and_restore_nested_hierarchy(self):
        parent = TaskService.create_task(self.user1, 'Grandparent')
        child = TaskService.create_task(self.user1, 'Child', parent=parent)
        grandchild = TaskService.create_task(self.user1, 'Grandchild', parent=child)

        # Soft delete parent hierarchy
        bin_item = TaskService.delete_task_hierarchy(self.user1, parent)

        parent.refresh_from_db()
        child.refresh_from_db()
        grandchild.refresh_from_db()

        self.assertTrue(parent.is_deleted)
        self.assertTrue(child.is_deleted)
        self.assertTrue(grandchild.is_deleted)

        # Restore entire hierarchy from Recycle Bin
        restored_parent = TaskService.restore_task_hierarchy(self.user1, bin_item)
        parent.refresh_from_db()
        child.refresh_from_db()
        grandchild.refresh_from_db()

        self.assertFalse(parent.is_deleted)
        self.assertFalse(child.is_deleted)
        self.assertFalse(grandchild.is_deleted)
        self.assertEqual(grandchild.parent_id, child.id)
        self.assertEqual(child.parent_id, parent.id)

    def test_case_b_child_restored_when_parent_permanently_purged(self):
        parent = TaskService.create_task(self.user1, 'Doomed Parent')
        child = TaskService.create_task(self.user1, 'Orphaned Child', parent=parent)

        bin_parent = RecycleBinService.soft_delete(parent, self.user1, module_name='tasks', record_title=parent.title)
        bin_child = RecycleBinService.soft_delete(
            child, self.user1, module_name='tasks', record_title=child.title,
            parent_id=parent.id, original_path="Doomed Parent"
        )

        # Purge parent permanently
        RecycleBinService.permanent_delete(bin_parent, self.user1)

        # Restore child individually
        restored_child = TaskService.restore_task_hierarchy(self.user1, bin_child)
        restored_child.refresh_from_db()

        self.assertFalse(restored_child.is_deleted)
        # Parent was permanently purged, child should safely promote to root level
        self.assertIsNone(restored_child.parent)
        # Verify user is informed via restoration notice
        self.assertIsNotNone(restored_child.restoration_notice)
        self.assertIn("permanently deleted", restored_child.restoration_notice)
        self.assertIn("Doomed Parent", restored_child.restoration_notice)

        # Verify ActivityLog preserved original parent ID and path
        restore_log = ActivityLog.objects.filter(
            user=self.user1,
            record_id=child.id,
            action='RESTORE',
            changes__promoted_to_root=True
        ).first()
        self.assertIsNotNone(restore_log)
        self.assertEqual(restore_log.changes.get('original_parent_id'), str(parent.id))
        self.assertEqual(restore_log.changes.get('original_path'), "Doomed Parent")

    def test_case_a_child_restore_requires_choice_when_parent_in_recycle_bin(self):
        parent = TaskService.create_task(self.user1, 'Parent In Bin')
        child = TaskService.create_task(self.user1, 'Child In Bin', parent=parent)

        bin_parent = RecycleBinService.soft_delete(parent, self.user1, module_name='tasks', record_title=parent.title)
        bin_child = RecycleBinService.soft_delete(
            child, self.user1, module_name='tasks', record_title=child.title,
            parent_id=parent.id, original_path="Parent In Bin"
        )

        # Attempting restore without explicit choice raises ValidationError (does not silently discard parent)
        with self.assertRaises(ValidationError):
            TaskService.restore_task_hierarchy(self.user1, bin_child)

    def test_case_a_child_restore_parent_and_complete_hierarchy(self):
        parent = TaskService.create_task(self.user1, 'Parent In Bin')
        child = TaskService.create_task(self.user1, 'Child In Bin', parent=parent)

        bin_parent = RecycleBinService.soft_delete(parent, self.user1, module_name='tasks', record_title=parent.title)
        bin_child = RecycleBinService.soft_delete(
            child, self.user1, module_name='tasks', record_title=child.title,
            parent_id=parent.id, original_path="Parent In Bin"
        )

        # Restore using Option 1: restore parent & complete hierarchy
        restored = TaskService.restore_task_hierarchy(self.user1, bin_child, restore_parent=True)
        parent.refresh_from_db()
        child.refresh_from_db()

        self.assertFalse(parent.is_deleted)
        self.assertFalse(child.is_deleted)
        self.assertEqual(child.parent_id, parent.id)

    def test_case_a_child_restore_as_root_level_with_confirmation(self):
        parent = TaskService.create_task(self.user1, 'Parent In Bin')
        child = TaskService.create_task(self.user1, 'Child In Bin', parent=parent)

        bin_parent = RecycleBinService.soft_delete(parent, self.user1, module_name='tasks', record_title=parent.title)
        bin_child = RecycleBinService.soft_delete(
            child, self.user1, module_name='tasks', record_title=child.title,
            parent_id=parent.id, original_path="Parent In Bin"
        )

        # Restore using Option 2: restore only this child at root level
        restored_child = TaskService.restore_task_hierarchy(self.user1, bin_child, promote_to_root=True)
        restored_child.refresh_from_db()
        parent.refresh_from_db()

        self.assertFalse(restored_child.is_deleted)
        self.assertIsNone(restored_child.parent)
        self.assertTrue(parent.is_deleted)
        self.assertIn("root level as confirmed", restored_child.restoration_notice)

        # Verify ActivityLog records user-confirmed promotion
        log = ActivityLog.objects.filter(
            user=self.user1,
            record_id=child.id,
            action='RESTORE',
            changes__confirmed_by_user=True
        ).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.changes.get('original_parent_id'), str(parent.id))
        self.assertEqual(log.changes.get('original_path'), "Parent In Bin")

    def test_subsequent_restoration_of_original_parent_does_not_create_inconsistency(self):
        parent = TaskService.create_task(self.user1, 'Project Milestone')
        c1 = TaskService.create_task(self.user1, 'Subtask 1', parent=parent)
        c2 = TaskService.create_task(self.user1, 'Subtask 2', parent=parent)

        bin_parent = TaskService.delete_task_hierarchy(self.user1, parent)
        bin_c1 = RecycleBinItem.objects.get(user=self.user1, record_id=c1.id)
        bin_c2 = RecycleBinItem.objects.get(user=self.user1, record_id=c2.id)

        # 1. User restores C1 as root level task
        restored_c1 = TaskService.restore_task_hierarchy(self.user1, bin_c1, promote_to_root=True)
        restored_c1.refresh_from_db()
        self.assertFalse(restored_c1.is_deleted)
        self.assertIsNone(restored_c1.parent)

        # 2. Later, user restores parent P
        restored_parent = TaskService.restore_task_hierarchy(self.user1, bin_parent)
        restored_parent.refresh_from_db()
        c2.refresh_from_db()
        restored_c1.refresh_from_db()

        # Parent is restored
        self.assertFalse(restored_parent.is_deleted)
        # C2 was restored under parent
        self.assertFalse(c2.is_deleted)
        self.assertEqual(c2.parent_id, restored_parent.id)
        # C1 remains at root level: NOT re-attached to parent, NOT duplicated
        self.assertIsNone(restored_c1.parent)
        self.assertEqual(Task.objects.filter(user=self.user1, title='Subtask 1').count(), 1)
        # Parent progress is computed strictly from C2
        self.assertEqual(list(restored_parent.subtasks.all()), [c2])


class TaskCategoriesAndAuditLogTests(TasksBaseTestCase):
    """
    Tests for task categories, task retention when category is deleted, and complete ActivityLog coverage.
    """

    def test_tag_deletion_preserves_assigned_tasks(self):
        tag = Tag.objects.create(user=self.user1, name='Urgent Work', color='#EF4444')
        task = TaskService.create_task(self.user1, 'Mission Critical Task', tags=[tag])

        self.assertIn(tag, task.active_tags)

        # Soft-delete tag -> task remains intact cleanly without displaying deleted tag
        RecycleBinService.soft_delete(tag, self.user1, module_name='tasks', record_title=tag.name)
        task.refresh_from_db()

        self.assertEqual(task.active_tags, [])
        self.assertFalse(task.is_deleted)

    def test_activity_log_coverage_on_all_task_mutations(self):
        # 1. Create task with unified tag, description, and parent
        parent = TaskService.create_task(self.user1, 'Epic Parent')
        tag1 = Tag.objects.create(user=self.user1, name='Design', color='#8B5CF6')
        tag2 = Tag.objects.create(user=self.user1, name='Backend', color='#10B981')

        subtask = TaskService.create_task(
            self.user1,
            'Subtask Feature',
            description='Initial scope',
            tags=[tag1],
            parent=parent,
            priority='LOW'
        )
        create_log = ActivityLog.objects.filter(user=self.user1, record_id=subtask.id, action='CREATE').first()
        self.assertIsNotNone(create_log)
        self.assertEqual(create_log.changes.get('description'), 'Initial scope')
        self.assertEqual(create_log.changes.get('tags'), ['Design'])
        self.assertEqual(create_log.changes.get('parent_title'), 'Epic Parent')
        self.assertTrue(create_log.changes.get('is_subtask'))

        # 2. Task / Subtask description change
        TaskService.update_task(self.user1, subtask, {'description': 'Expanded scope with security rules'})
        desc_logs = [l for l in ActivityLog.objects.filter(user=self.user1, record_id=subtask.id, action='UPDATE')
                     if 'description' in l.changes and l.changes['description'].get('new') == 'Expanded scope with security rules']
        self.assertTrue(len(desc_logs) > 0)
        desc_log = desc_logs[0]
        self.assertEqual(desc_log.changes['description']['old'], 'Initial scope')
        self.assertEqual(desc_log.changes['description']['new'], 'Expanded scope with security rules')

        # 3. Unified tag reassignment
        TaskService.update_task(self.user1, subtask, {'tags': [tag2]})
        tag_logs = [l for l in ActivityLog.objects.filter(user=self.user1, record_id=subtask.id, action='UPDATE')
                    if 'tags' in l.changes and l.changes['tags'].get('new') == ['Backend']]
        self.assertTrue(len(tag_logs) > 0)
        tag_log = tag_logs[0]
        self.assertEqual(tag_log.changes['tags']['old'], ['Design'])
        self.assertEqual(tag_log.changes['tags']['new'], ['Backend'])

        # 4. Parent-child hierarchy change (promote subtask to root)
        TaskService.update_task(self.user1, subtask, {'parent': None})
        hier_logs = [l for l in ActivityLog.objects.filter(user=self.user1, record_id=subtask.id, action='UPDATE')
                     if 'hierarchy_change' in l.changes and l.changes['hierarchy_change'].get('old_parent') == 'Epic Parent']
        self.assertTrue(len(hier_logs) > 0)
        hier_log = hier_logs[0]
        self.assertEqual(hier_log.changes['hierarchy_change']['old_parent'], 'Epic Parent')
        self.assertIsNone(hier_log.changes['hierarchy_change']['new_parent'])
        self.assertTrue(hier_log.changes['hierarchy_change']['was_subtask'])
        self.assertFalse(hier_log.changes['hierarchy_change']['is_subtask'])

        # 5. Move task under another parent
        parent2 = TaskService.create_task(self.user1, 'Second Epic')
        TaskService.update_task(self.user1, subtask, {'parent': parent2})
        hier_logs2 = [l for l in ActivityLog.objects.filter(user=self.user1, record_id=subtask.id, action='UPDATE')
                      if 'hierarchy_change' in l.changes and l.changes['hierarchy_change'].get('new_parent') == 'Second Epic']
        self.assertTrue(len(hier_logs2) > 0)
        hier_log2 = hier_logs2[0]
        self.assertIsNone(hier_log2.changes['hierarchy_change']['old_parent'])
        self.assertEqual(hier_log2.changes['hierarchy_change']['new_parent'], 'Second Epic')
        self.assertFalse(hier_log2.changes['hierarchy_change']['was_subtask'])
        self.assertTrue(hier_log2.changes['hierarchy_change']['is_subtask'])

        # 6. Privacy policy adherence: long description truncated to 200 chars
        long_desc = "X" * 350
        TaskService.update_task(self.user1, subtask, {'description': long_desc})
        long_logs = [l for l in ActivityLog.objects.filter(user=self.user1, record_id=subtask.id, action='UPDATE')
                     if 'description' in l.changes and '[TRUNCATED]' in str(l.changes['description'].get('new', ''))]
        self.assertTrue(len(long_logs) > 0)
        long_log = long_logs[0]
        self.assertTrue(long_log.changes['description']['new'].endswith('... [TRUNCATED]'))
        self.assertLessEqual(len(long_log.changes['description']['new']), 225)


class TaskViewsAndSecurityTests(TasksBaseTestCase):
    """
    Tests for view endpoints, filtering, search, and tenant isolation (IDOR protection).
    """

    def test_task_list_view_and_filtering(self):
        today = timezone.localdate()
        TaskService.create_task(self.user1, 'Overdue Task', due_date=today - datetime.timedelta(days=2))
        TaskService.create_task(self.user1, 'Today Task', due_date=today)
        TaskService.create_task(self.user1, 'Future Task', due_date=today + datetime.timedelta(days=10))

        # All view
        resp = self.client1.get('/tasks/?view=all')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Overdue Task')
        self.assertContains(resp, 'Today Task')
        self.assertContains(resp, 'Future Task')

        # Overdue view
        resp_overdue = self.client1.get('/tasks/?view=overdue')
        self.assertContains(resp_overdue, 'Overdue Task')
        self.assertNotContains(resp_overdue, 'Future Task')

    def test_search_registry_indexes_tasks(self):
        TaskService.create_task(self.user1, 'Machine Learning Architecture Paper')
        results = search_registry.search(self.user1, 'Machine Learning')
        self.assertTrue(any('Machine Learning' in r['title'] for r in results))

        # User 2 cannot see Alice's task via search
        bob_results = search_registry.search(self.user2, 'Machine Learning')
        self.assertFalse(any('Machine Learning' in r['title'] for r in bob_results))

    def test_tenant_isolation_idor_prevention(self):
        alice_task = TaskService.create_task(self.user1, 'Alice Confidential')

        # Bob attempts to view Alice's task
        detail_resp = self.client2.get(f'/tasks/{alice_task.id}/')
        self.assertEqual(detail_resp.status_code, 404)

        # Bob attempts to edit Alice's task
        edit_resp = self.client2.post(f'/tasks/{alice_task.id}/edit/', {'title': 'Hacked Title'})
        self.assertEqual(edit_resp.status_code, 404)
        alice_task.refresh_from_db()
        self.assertEqual(alice_task.title, 'Alice Confidential')

        # Bob attempts to complete Alice's task
        complete_resp = self.client2.post(f'/tasks/{alice_task.id}/complete/')
        self.assertEqual(complete_resp.status_code, 404)
        alice_task.refresh_from_db()
        self.assertEqual(alice_task.status, 'PENDING')

        # Bob attempts to delete Alice's task
        delete_resp = self.client2.post(f'/tasks/{alice_task.id}/delete/')
        self.assertEqual(delete_resp.status_code, 404)
        alice_task.refresh_from_db()
        self.assertFalse(alice_task.is_deleted)

    def test_priority_filtering_and_sorting_views(self):
        t1 = TaskService.create_task(self.user1, 'Apple Task', priority='LOW', due_date=datetime.date(2026, 12, 1))
        t2 = TaskService.create_task(self.user1, 'Zebra Task', priority='HIGH', due_date=datetime.date(2026, 11, 25))

        # Filter by priority
        high_resp = self.client1.get('/tasks/?priority=HIGH')
        self.assertEqual(high_resp.status_code, 200)
        self.assertContains(high_resp, 'Zebra Task')
        self.assertNotContains(high_resp, 'Apple Task')

        # Sort by title
        title_sort_resp = self.client1.get('/tasks/?sort=title')
        self.assertEqual(title_sort_resp.status_code, 200)
        tasks_in_context = list(title_sort_resp.context['tasks'])
        self.assertEqual(tasks_in_context[0].title, 'Apple Task')

    def test_area_tags_repeating_tasks_and_retired_category_routes(self):
        # 1. Retired task category routes return 404
        self.assertEqual(self.client1.get('/tasks/categories/').status_code, 404)

        # 2. Create Task with new inline Area/Tags & repeat cadence via view
        create_resp = self.client1.post('/tasks/new/', {
            'title': 'Weekly Sync Prep',
            'priority': 'HIGH',
            'status': 'PENDING',
            'due_date': '2026-11-27',
            'repeat_frequency': 'WEEKDAYS',
            'repeat_until': '2026-12-04',
            'new_tags': 'Growth, Ops',
        })
        self.assertEqual(create_resp.status_code, 302)
        t_week = Task.objects.get(user=self.user1, title='Weekly Sync Prep')
        tag_growth = Tag.objects.get(user=self.user1, name='Growth')
        self.assertIn(tag_growth, t_week.active_tags)

        # 3. Filter via ?tag= and ?view=repeating
        tag_resp = self.client1.get(f'/tasks/?tag={tag_growth.id}')
        self.assertContains(tag_resp, 'Weekly Sync Prep')
        rep_resp = self.client1.get('/tasks/?view=repeating')
        self.assertContains(rep_resp, 'Weekly Sync Prep')

        # 4. WEEKDAYS spawn from Friday 2026-11-27 skips Sat/Sun -> Monday 2026-11-30 with tags copied
        TaskService.complete_task(self.user1, t_week)
        self.assertIsNotNone(t_week.next_occurrence)
        self.assertEqual(t_week.next_occurrence.due_date, datetime.date(2026, 11, 30))
        self.assertIn(tag_growth, t_week.next_occurrence.active_tags)

        # Idempotent double-completion does NOT spawn another duplicate occurrence
        before_count = Task.objects.filter(user=self.user1, title='Weekly Sync Prep').count()
        TaskService.complete_task(self.user1, t_week)
        self.assertEqual(Task.objects.filter(user=self.user1, title='Weekly Sync Prep').count(), before_count)

        # 5. MONTHLY clamp (Jan 31 -> Feb 28 in 2027) and repeat_until stop boundary
        m_task = TaskService.create_task(
            self.user1, 'Month End Invoice', due_date=datetime.date(2027, 1, 31),
            repeat_frequency='MONTHLY', repeat_until=datetime.date(2027, 2, 28),
        )
        TaskService.complete_task(self.user1, m_task)
        self.assertIsNotNone(m_task.next_occurrence)
        self.assertEqual(m_task.next_occurrence.due_date, datetime.date(2027, 2, 28))
        # Completing the final occurrence on repeat_until stops further spawns
        TaskService.complete_task(self.user1, m_task.next_occurrence)
        self.assertIsNone(m_task.next_occurrence.next_occurrence)

    def test_dependency_views_and_cycle_error(self):
        t1 = TaskService.create_task(self.user1, 'Schema Design')
        t2 = TaskService.create_task(self.user1, 'Migration Script')

        # Add dependency via view: t1 is prerequisite for t2
        add_resp = self.client1.post(f'/tasks/{t2.id}/dependencies/add/', {
            'prerequisite': str(t1.id)
        })
        self.assertEqual(add_resp.status_code, 302)
        self.assertTrue(TaskDependency.objects.filter(task=t2, prerequisite=t1).exists())

        # Attempt to create cycle: add t2 as prerequisite for t1 -> error message flashed
        cycle_resp = self.client1.post(f'/tasks/{t1.id}/dependencies/add/', {
            'prerequisite': str(t2.id)
        })
        self.assertEqual(cycle_resp.status_code, 302)
        self.assertFalse(TaskDependency.objects.filter(task=t1, prerequisite=t2).exists())

        # Remove dependency via view
        rem_resp = self.client1.post(f'/tasks/{t2.id}/dependencies/remove/{t1.id}/')
        self.assertEqual(rem_resp.status_code, 302)
        self.assertFalse(TaskDependency.objects.filter(task=t2, prerequisite=t1).exists())

    def test_recycle_bin_restore_view_displays_orphaned_task_warning(self):
        parent = TaskService.create_task(self.user1, 'Base Architecture')
        child = TaskService.create_task(self.user1, 'Feature Branch', parent=parent)

        bin_parent = RecycleBinService.soft_delete(parent, self.user1, module_name='tasks', record_title=parent.title)
        bin_child = RecycleBinService.soft_delete(
            child, self.user1, module_name='tasks', record_title=child.title,
            parent_id=parent.id, original_path="Base Architecture"
        )
        RecycleBinService.permanent_delete(bin_parent, self.user1)

        resp = self.client1.post(f'/common/recycle-bin/{bin_child.id}/restore/', follow=True)
        self.assertEqual(resp.status_code, 200)
        child.refresh_from_db()
        self.assertFalse(child.is_deleted)
        self.assertIsNone(child.parent)
        self.assertContains(resp, "Original parent task was permanently deleted")
        self.assertContains(resp, "Restored &#x27;Feature Branch&#x27; at the root level")

    def test_recycle_bin_restore_view_case_a_prompts_and_handles_choices(self):
        parent = TaskService.create_task(self.user1, 'Parent Case A')
        child = TaskService.create_task(self.user1, 'Child Case A', parent=parent)

        bin_parent = RecycleBinService.soft_delete(parent, self.user1, module_name='tasks', record_title=parent.title)
        bin_child = RecycleBinService.soft_delete(
            child, self.user1, module_name='tasks', record_title=child.title,
            parent_id=parent.id, original_path="Parent Case A"
        )

        # 1. POST without restore_mode returns prompt template (HTTP 200)
        prompt_resp = self.client1.post(f'/common/recycle-bin/{bin_child.id}/restore/')
        self.assertEqual(prompt_resp.status_code, 200)
        self.assertContains(prompt_resp, "Parent Task in Recycle Bin")
        self.assertContains(prompt_resp, "Restore Parent &amp; Complete Hierarchy")
        self.assertContains(prompt_resp, "Restore Only This Task at Root Level")
        self.assertContains(prompt_resp, "Parent Case A")

        # 2. POST with restore_mode='promote_root' restores as root level
        promote_resp = self.client1.post(f'/common/recycle-bin/{bin_child.id}/restore/', {
            'restore_mode': 'promote_root'
        }, follow=True)
        self.assertEqual(promote_resp.status_code, 200)
        child.refresh_from_db()
        parent.refresh_from_db()
        self.assertFalse(child.is_deleted)
        self.assertIsNone(child.parent)
        self.assertTrue(parent.is_deleted)

    def test_recycle_bin_restore_view_case_a_restore_parent_mode(self):
        parent = TaskService.create_task(self.user1, 'Master Architecture')
        child = TaskService.create_task(self.user1, 'Sub Component', parent=parent)

        bin_parent = RecycleBinService.soft_delete(parent, self.user1, module_name='tasks', record_title=parent.title)
        bin_child = RecycleBinService.soft_delete(
            child, self.user1, module_name='tasks', record_title=child.title,
            parent_id=parent.id, original_path="Master Architecture"
        )

        # POST with restore_mode='restore_parent' restores both parent and child
        resp = self.client1.post(f'/common/recycle-bin/{bin_child.id}/restore/', {
            'restore_mode': 'restore_parent'
        }, follow=True)
        self.assertEqual(resp.status_code, 200)
        parent.refresh_from_db()
        child.refresh_from_db()
        self.assertFalse(parent.is_deleted)
        self.assertFalse(child.is_deleted)
        self.assertEqual(child.parent_id, parent.id)
        self.assertContains(resp, "Successfully restored parent &#x27;Master Architecture&#x27;")

    def test_subtask_inline_create_view(self):
        parent = TaskService.create_task(self.user1, 'Parent Feature')
        resp = self.client1.post(f'/tasks/{parent.id}/subtasks/new/', {
            'title': 'Feature Subtask 1',
            'priority': 'HIGH',
            'status': 'PENDING'
        })
        self.assertEqual(resp.status_code, 302)
        subtask = Task.objects.get(user=self.user1, title='Feature Subtask 1')
        self.assertEqual(subtask.parent, parent)
        parent.refresh_from_db()
        self.assertEqual(parent.subtasks.count(), 1)

    def test_bulk_soft_delete_and_restore_tasks(self):
        t1 = TaskService.create_task(self.user1, 'Batch Task 1')
        t2 = TaskService.create_task(self.user1, 'Batch Task 2')

        qs = Task.objects.filter(user=self.user1, pk__in=[t1.pk, t2.pk])
        count = RecycleBinService.bulk_soft_delete(qs, self.user1, module_name='tasks')
        self.assertEqual(count, 2)

        t1.refresh_from_db()
        t2.refresh_from_db()
        self.assertTrue(t1.is_deleted)
        self.assertTrue(t2.is_deleted)

        # Restore from recycle bin
        items = list(RecycleBinItem.objects.filter(user=self.user1, record_id__in=[t1.pk, t2.pk]))
        self.assertEqual(len(items), 2)
        for item in items:
            RecycleBinService.restore(item, self.user1)

        t1.refresh_from_db()
        t2.refresh_from_db()
        self.assertFalse(t1.is_deleted)
        self.assertFalse(t2.is_deleted)

    def test_task_estimated_duration_minutes_optional_and_validation(self):
        t_none = TaskService.create_task(self.user1, 'Unestimated Task')
        self.assertIsNone(t_none.estimated_duration_minutes)

        t_est = TaskService.create_task(
            self.user1, 'Estimated Task', estimated_duration_minutes=75
        )
        self.assertEqual(t_est.estimated_duration_minutes, 75)

        TaskService.update_task(self.user1, t_est, {'estimated_duration_minutes': 120})
        t_est.refresh_from_db()
        self.assertEqual(t_est.estimated_duration_minutes, 120)

        with self.assertRaises(ValidationError):
            TaskService.create_task(
                self.user1, 'Zero Duration Task', estimated_duration_minutes=0
            )
