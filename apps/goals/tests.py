import datetime
from zoneinfo import ZoneInfo
from django.test import TestCase, Client
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.common.models import RecycleBinItem, ActivityLog
from apps.common.services import RecycleBinService, search_registry
from apps.habits.services import HabitService, get_user_today
from apps.tasks.services import TaskService
from .models import GoalCategory, Goal, GoalProgressHistory, GoalTaskLink, GoalHabitLink
from .services import GoalService

User = get_user_model()


class GoalsBaseTestCase(TestCase):
    def setUp(self):
        self.user1 = User.objects.create_user(
            email='alice@goals.test',
            username='alice_g',
            password='Password123!'
        )
        self.user2 = User.objects.create_user(
            email='bob@goals.test',
            username='bob_g',
            password='Password123!'
        )
        self.client1 = Client()
        self.client1.force_login(self.user1)
        self.client2 = Client()
        self.client2.force_login(self.user2)


class GoalLifecycleAndProgressHistoryTests(GoalsBaseTestCase):
    def test_create_edit_statuses_priorities_and_deadline_validation(self):
        cat = GoalService.create_category(self.user1, 'Career', color='#8B5CF6')
        g = GoalService.create_goal(
            self.user1,
            title='Get AWS Certification',
            description='Pass Solutions Architect Associate',
            start_date=datetime.date(2026, 11, 1),
            deadline=datetime.date(2026, 12, 31),
            priority='HIGH',
            status='IN_PROGRESS',
            category=cat
        )
        self.assertEqual(g.priority, 'HIGH')
        self.assertEqual(g.status, 'IN_PROGRESS')

        # Deadline before start_date -> rejected
        with self.assertRaises(ValidationError):
            GoalService.update_goal(self.user1, g, {'deadline': datetime.date(2026, 10, 15)})

        # Transition to ON_HOLD
        GoalService.change_status(self.user1, g, 'ON_HOLD', notes='Paused during sprint')
        g.refresh_from_db()
        self.assertEqual(g.status, 'ON_HOLD')

    def test_manual_progress_boundaries_completion_and_reopen_preserves_history(self):
        g = GoalService.create_goal(self.user1, 'Write Technical Book', start_date=datetime.date(2026, 11, 1))

        # Invalid boundary < 0 or > 100
        with self.assertRaises(ValidationError):
            GoalService.update_progress(self.user1, g, -5)
        with self.assertRaises(ValidationError):
            GoalService.update_progress(self.user1, g, 105)

        # Boundary 0% -> NOT_STARTED, 45% -> IN_PROGRESS, 100% -> COMPLETED
        GoalService.update_progress(self.user1, g, 0)
        self.assertEqual(g.status, 'NOT_STARTED')

        GoalService.update_progress(self.user1, g, 45, notes='Drafted 4 chapters')
        self.assertEqual(g.status, 'IN_PROGRESS')
        self.assertEqual(g.manual_progress, 45)

        GoalService.update_progress(self.user1, g, 100, notes='Published first edition!')
        self.assertEqual(g.status, 'COMPLETED')
        self.assertIsNotNone(g.completed_at)
        first_completed_at = g.completed_at

        # Now reopen goal to 80% for 2nd edition errata
        GoalService.reopen_goal(self.user1, g, new_progress=80, notes='Updating for 2nd edition')
        g.refresh_from_db()
        self.assertEqual(g.status, 'IN_PROGRESS')
        self.assertEqual(g.progress, 80)
        self.assertIsNone(g.completed_at)

        # Historical COMPLETED event in GoalProgressHistory MUST be preserved untouched!
        comp_event = GoalProgressHistory.objects.filter(goal=g, event_type='COMPLETED').first()
        reopen_event = GoalProgressHistory.objects.filter(goal=g, event_type='REOPENED').first()
        self.assertIsNotNone(comp_event)
        self.assertIsNotNone(reopen_event)
        self.assertEqual(comp_event.completed_at_snapshot, first_completed_at)
        self.assertEqual(reopen_event.previous_progress, 100)
        self.assertEqual(reopen_event.new_progress, 80)

    def test_category_deletion_preserves_goals(self):
        cat = GoalService.create_category(self.user1, 'Health', color='#10B981')
        g = GoalService.create_goal(self.user1, 'Lose 5kg', category=cat)
        GoalService.delete_category(self.user1, cat)
        g.refresh_from_db()
        self.assertIsNone(g.category)
        self.assertEqual(g.category_name_snapshot, 'Health')
        self.assertFalse(g.is_deleted)


class GoalTaskAndHabitLinkingTests(GoalsBaseTestCase):
    def test_multiple_tasks_and_habits_and_anti_double_counting_subtasks(self):
        goal = GoalService.create_goal(
            self.user1, 'Launch Product',
            start_date=datetime.date(2026, 11, 1),
            progress_mode='LINKED'
        )
        # Task hierarchy: Parent Task (2 children: Child1 Completed 100%, Child2 Pending 0% => Parent = 50%)
        parent_task = TaskService.create_task(self.user1, 'Backend API')
        child1 = TaskService.create_task(self.user1, 'Auth Service', parent=parent_task, status='COMPLETED')
        child2 = TaskService.create_task(self.user1, 'Payments', parent=parent_task, status='PENDING')
        parent_task.refresh_from_db()
        self.assertEqual(parent_task.progress, 50)

        # Independent second task: 100%
        standalone_task = TaskService.create_task(self.user1, 'Domain Setup', status='COMPLETED')

        # Link parent_task, child1 (descendant of parent_task!), AND standalone_task
        GoalService.link_task(self.user1, goal, parent_task)
        GoalService.link_task(self.user1, goal, child1)
        GoalService.link_task(self.user1, goal, standalone_task)

        # Anti-double-counting: child1 MUST be deduplicated so average is (50 + 100) / 2 = 75% (NOT (50+100+100)/3 = 83%)
        goal.refresh_from_db()
        breakdown = GoalService.calculate_linked_progress(goal)
        self.assertEqual(breakdown['item_count'], 2)
        self.assertEqual(len(breakdown['deduplicated_descendants']), 1)
        self.assertEqual(goal.progress, 75)

        # One task can also be linked to multiple goals
        goal2 = GoalService.create_goal(self.user1, 'Security Milestone', progress_mode='LINKED')
        GoalService.link_task(self.user1, goal2, child1)
        goal2.refresh_from_db()
        self.assertEqual(goal2.progress, 100)
        self.assertEqual(goal2.status, 'COMPLETED')

    def test_linked_habit_scheduled_progress_and_signal_sync(self):
        self.user1.settings.timezone = 'UTC'
        self.user1.settings.save()
        # Use user's actual today as start_date to keep signal queries consistent with timezone.now()
        today = timezone.localdate()
        # Ensure weekday is included in habit schedule
        habit = HabitService.create_habit(
            self.user1, 'Daily Outreach', frequency='WEEKLY',
            weekdays=[today.weekday()], start_date=today
        )
        goal = GoalService.create_goal(
            self.user1, 'Sales Pipeline', start_date=today, progress_mode='LINKED'
        )
        GoalService.link_habit(self.user1, goal, habit)
        goal.refresh_from_db()
        self.assertEqual(goal.progress, 0)

        # Complete habit today -> signal automatically updates LINKED goal to 100% COMPLETED!
        HabitService.complete_habit(self.user1, habit, target_date=today)
        goal.refresh_from_db()
        self.assertEqual(goal.progress, 100)
        self.assertEqual(goal.status, 'COMPLETED')

    def test_manual_progress_not_overwritten_and_mode_switch_preserves_history(self):
        goal = GoalService.create_goal(
            self.user1, 'Hybrid Goal', progress_mode='MANUAL', initial_progress=40
        )
        t = TaskService.create_task(self.user1, 'Milestone Task', status='PENDING')
        GoalService.link_task(self.user1, goal, t)

        # Completing linked task while Goal is in MANUAL mode MUST NOT overwrite manual progress (40%)!
        TaskService.complete_task(self.user1, t)
        goal.refresh_from_db()
        self.assertEqual(goal.progress, 40)
        self.assertEqual(goal.manual_progress, 40)

        # Switch to LINKED mode -> adopts task's 100%
        GoalService.switch_progress_mode(self.user1, goal, 'LINKED', notes='Using task tracking')
        goal.refresh_from_db()
        self.assertEqual(goal.progress, 100)
        self.assertEqual(goal.manual_progress, 40)

        # Switch back to MANUAL mode -> restores preserved 40% manual progress + retains history!
        GoalService.switch_progress_mode(self.user1, goal, 'MANUAL')
        goal.refresh_from_db()
        self.assertEqual(goal.progress, 40)
        self.assertEqual(goal.status, 'IN_PROGRESS')
        self.assertEqual(GoalProgressHistory.objects.filter(goal=goal, event_type='MODE_SWITCH').count(), 2)

    def test_cross_user_linking_rejected(self):
        g1 = GoalService.create_goal(self.user1, 'Alice Goal')
        t2 = TaskService.create_task(self.user2, 'Bob Task')
        h2 = HabitService.create_habit(self.user2, 'Bob Habit')

        with self.assertRaises(PermissionError):
            GoalService.link_task(self.user1, g1, t2)
        with self.assertRaises(PermissionError):
            GoalService.link_habit(self.user1, g1, h2)

        # Model-level cross-user validation also blocks direct creation
        with self.assertRaises(ValidationError):
            GoalTaskLink.objects.create(user=self.user1, goal=g1, task=t2)
        with self.assertRaises(ValidationError):
            GoalHabitLink.objects.create(user=self.user1, goal=g1, habit=h2)


class GoalRecycleBinSearchAuditAndViewsTests(GoalsBaseTestCase):
    def test_soft_delete_and_restore_preserves_links_and_history(self):
        g = GoalService.create_goal(self.user1, 'Archive Test Goal', initial_progress=55)
        t = TaskService.create_task(self.user1, 'Linked Subtask')
        GoalService.link_task(self.user1, g, t)

        bin_item = GoalService.delete_goal(self.user1, g)
        self.assertIsNotNone(RecycleBinItem.objects.filter(pk=bin_item.pk, module_name='goals').first())
        self.assertFalse(Goal.objects.filter(pk=g.pk).exists())

        restored = GoalService.restore_goal(self.user1, bin_item)
        self.assertFalse(restored.is_deleted)
        self.assertEqual(restored.progress, 55)
        self.assertEqual(GoalTaskLink.objects.filter(goal=restored).count(), 1)
        self.assertTrue(GoalProgressHistory.objects.filter(goal=restored).exists())

        # Permanent delete preserves immutable GoalProgressHistory
        bin2 = GoalService.delete_goal(self.user1, restored)
        RecycleBinService.permanent_delete(bin2, self.user1)
        self.assertFalse(Goal.all_objects.filter(pk=g.pk).exists())
        hist = GoalProgressHistory.objects.filter(user=self.user1, original_goal_id=g.pk).first()
        self.assertIsNotNone(hist)
        self.assertEqual(hist.goal_title_snapshot, 'Archive Test Goal')

    def test_activity_log_privacy_and_coverage(self):
        g = GoalService.create_goal(self.user1, 'Audited Goal')
        GoalService.update_progress(self.user1, g, 60, notes='Secret personal motivation note')
        prog_log = ActivityLog.objects.filter(user=self.user1, record_id=g.id, action='STATUS_CHANGE').first()
        self.assertIsNotNone(prog_log)
        self.assertNotIn('Secret personal motivation note', str(prog_log.changes))
        self.assertTrue(prog_log.changes.get('has_notes'))

    def test_search_registry_views_and_related_goals_on_task_detail(self):
        cat = GoalService.create_category(self.user1, 'Innovation')
        g = GoalService.create_goal(self.user1, 'Quantum Prototype Goal', category=cat)
        t = TaskService.create_task(self.user1, 'Quantum Research Task')
        h = HabitService.create_habit(self.user1, 'Daily Paper Reading')
        GoalService.link_task(self.user1, g, t)
        GoalService.link_habit(self.user1, g, h)

        # Global Search finds Goal and GoalCategory for Alice only
        res_goal = search_registry.search(self.user1, 'Quantum Prototype')
        self.assertTrue(any(r['title'] == 'Quantum Prototype Goal' and str(g.id) in r['url'] for r in res_goal))
        res_cat = search_registry.search(self.user1, 'Innovation')
        self.assertTrue(any(r['title'] == 'Innovation' and str(cat.id) in r['url'] for r in res_cat))
        self.assertEqual(len(search_registry.search(self.user2, 'Quantum Prototype')), 0)

        # Goal list, detail, category detail render HTTP 200
        self.assertEqual(self.client1.get('/goals/').status_code, 200)
        self.assertEqual(self.client1.get(f'/goals/{g.id}/').status_code, 200)
        self.assertEqual(self.client1.get(f'/goals/categories/{cat.id}/').status_code, 200)

        # Task Detail and Habit Detail show Related Goal!
        task_detail = self.client1.get(f'/tasks/{t.id}/')
        self.assertContains(task_detail, 'Quantum Prototype Goal')
        habit_detail = self.client1.get(f'/habits/{h.id}/')
        self.assertContains(habit_detail, 'Quantum Prototype Goal')

        # Cross-user IDOR returns 404
        self.assertEqual(self.client2.get(f'/goals/{g.id}/').status_code, 404)
        self.assertEqual(self.client2.post(f'/goals/{g.id}/progress/', {'progress': 90}).status_code, 404)
        self.assertEqual(self.client2.post(f'/goals/{g.id}/delete/').status_code, 404)

    def test_goal_crud_progress_linking_and_category_views(self):
        # 1. Create & edit Goal Category via views
        self.client1.post('/goals/categories/create/', {
            'name': 'Finance',
            'description': 'Savings and investments',
            'color': '#10B981',
            'icon': 'award',
        })
        cat = GoalCategory.objects.get(user=self.user1, name='Finance')
        self.client1.post(f'/goals/categories/{cat.id}/edit/', {
            'name': 'Wealth Building',
            'description': 'Investments',
            'color': '#059669',
            'icon': 'award',
        })
        cat.refresh_from_db()
        self.assertEqual(cat.name, 'Wealth Building')

        # 2. Create Goal via view
        today = timezone.localdate()
        self.client1.post('/goals/create/', {
            'title': 'Emergency Fund',
            'description': '6 months runway',
            'category': str(cat.id),
            'priority': 'HIGH',
            'status': 'NOT_STARTED',
            'start_date': today.isoformat(),
            'deadline': (today + datetime.timedelta(days=180)).isoformat(),
            'progress_mode': 'MANUAL',
        })
        g = Goal.objects.get(user=self.user1, title='Emergency Fund')

        # 3. Search, filter, sort on list view
        list_resp = self.client1.get(f'/goals/?q=Emergency&priority=HIGH&category={cat.id}&sort=-progress')
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, 'Emergency Fund')

        # 4. Update progress & reopen via views
        self.client1.post(f'/goals/{g.id}/progress/', {'progress': 100, 'notes': 'Reached 6 months!'})
        g.refresh_from_db()
        self.assertEqual(g.status, 'COMPLETED')

        self.client1.post(f'/goals/{g.id}/status/', {'status': 'IN_PROGRESS', 'new_progress': 75, 'notes': 'Expanding to 9 months'})
        g.refresh_from_db()
        self.assertEqual(g.status, 'IN_PROGRESS')
        self.assertEqual(g.progress, 75)

        # 5. Link/unlink Task and Habit + Mode switch via views
        t = TaskService.create_task(self.user1, 'Automate Savings Transfer', status='COMPLETED')
        h = HabitService.create_habit(self.user1, 'Track Daily Expenses')
        self.client1.post(f'/goals/{g.id}/link-task/', {'task': str(t.id)})
        self.client1.post(f'/goals/{g.id}/link-habit/', {'habit': str(h.id)})
        self.assertEqual(GoalTaskLink.objects.filter(goal=g).count(), 1)
        self.assertEqual(GoalHabitLink.objects.filter(goal=g).count(), 1)

        self.client1.post(f'/goals/{g.id}/switch-mode/', {'progress_mode': 'LINKED'})
        g.refresh_from_db()
        self.assertEqual(g.progress_mode, 'LINKED')

        self.client1.post(f'/goals/{g.id}/unlink-habit/{h.id}/')
        g.refresh_from_db()
        self.assertEqual(g.progress, 100)  # Only completed task remains in LINKED mode!

        # 6. Delete -> Recycle Bin Restore -> Category Delete
        self.client1.post(f'/goals/{g.id}/delete/')
        bin_item = RecycleBinItem.objects.get(user=self.user1, record_id=g.id)
        self.client1.post(f'/common/recycle-bin/{bin_item.id}/restore/')
        g.refresh_from_db()
        self.assertFalse(g.is_deleted)

        self.client1.post(f'/goals/categories/{cat.id}/delete/')
        self.assertFalse(GoalCategory.objects.filter(pk=cat.id).exists())

    def test_linked_habit_excludes_unscheduled_days_and_skip_inflation(self):
        self.user1.settings.timezone = 'UTC'
        self.user1.settings.save()
        # Habit scheduled Mon (0) & Wed (2) starting Mon Nov 2, 2026
        # Reference: evaluate explicitly via GoalService.calculate_linked_progress
        habit = HabitService.create_habit(
            self.user1, 'Mon Wed Habit', frequency='WEEKLY',
            weekdays=[0, 2], start_date=datetime.date(2026, 11, 2)
        )
        # Complete Mon Nov 2, Skip Wed Nov 4 -> up to Wed Nov 4: 1 Completed, 1 Skipped => 50% (rounded from 50.0)
        HabitService.complete_habit(self.user1, habit, datetime.date(2026, 11, 2))
        HabitService.skip_habit(self.user1, habit, datetime.date(2026, 11, 4), reason='Travel')

        goal = GoalService.create_goal(
            self.user1, 'Consistency Goal',
            start_date=datetime.date(2026, 11, 2),
            deadline=datetime.date(2026, 11, 4),
            progress_mode='LINKED'
        )
        GoalService.link_habit(self.user1, goal, habit)
        goal.refresh_from_db()

        # Tue Nov 3 (unscheduled) excluded; Skip on Wed Nov 4 NOT counted as completed -> 1 / 2 = 50%
        self.assertEqual(goal.progress, 50)

    def test_linked_habit_excludes_pre_goal_completions_and_respects_goal_window(self):
        today = get_user_today(self.user1)
        habit_start = today - datetime.timedelta(days=12)
        goal_start = today - datetime.timedelta(days=4)

        habit = HabitService.create_habit(
            self.user1, 'Early Morning Study', frequency='DAILY',
            start_date=habit_start
        )
        # Complete all 8 days strictly BEFORE goal.start_date -> 100% pre-goal consistency
        for offset in range(12, 4, -1):
            HabitService.complete_habit(self.user1, habit, target_date=today - datetime.timedelta(days=offset))

        # During goal evaluation period [today - 4 .. today]:
        # Complete today-4 and today-3 (2 Completed), leave today-2 and today-1 unfinished (2 Missed),
        # and keep today untouched (Pending active day) -> exactly 2 / 4 = 50% inside goal window!
        HabitService.complete_habit(self.user1, habit, target_date=goal_start)
        HabitService.complete_habit(self.user1, habit, target_date=today - datetime.timedelta(days=3))

        goal = GoalService.create_goal(
            self.user1, 'Focused Sprint',
            start_date=goal_start,
            deadline=today + datetime.timedelta(days=10),
            progress_mode='LINKED'
        )
        GoalService.link_habit(self.user1, goal, habit)
        goal.refresh_from_db()

        # Pre-goal completions (days -12..-5) MUST NOT inflate goal progress (would be 10/12 = 83%)
        self.assertEqual(goal.progress, 50)
        breakdown = GoalService.calculate_linked_progress(goal)
        hc = breakdown['habit_contributions'][0]
        self.assertEqual(hc['window_start'], goal_start)
        self.assertEqual(hc['window_end'], today)
        self.assertEqual(hc['stats']['completed_count'], 2)
        self.assertEqual(hc['stats']['evaluated_count'], 4)

        # Future Goal starting after user_today -> prior habit completions contribute 0%
        future_goal = GoalService.create_goal(
            self.user1, 'Next Month Target',
            start_date=today + datetime.timedelta(days=3),
            deadline=today + datetime.timedelta(days=30),
            progress_mode='LINKED'
        )
        GoalService.link_habit(self.user1, future_goal, habit)
        future_goal.refresh_from_db()
        self.assertEqual(future_goal.progress, 0)
        self.assertEqual(future_goal.status, 'NOT_STARTED')


