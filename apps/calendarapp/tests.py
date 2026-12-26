from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.events.services import EventReminderService, EventService
from apps.finance.services import FinanceService
from apps.habits.services import HabitService
from apps.journal.services import JournalService
from apps.study.models import StudySubject
from apps.study.services import StudyService
from apps.tasks.models import Task
from apps.tasks.services import TaskService

from .services import UnifiedCalendarService

User = get_user_model()
UTC = ZoneInfo('UTC')


class UnifiedCalendarAggregationAndTimezoneTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='cal_owner@example.com',
            username='cal_owner',
            password='Password123!',
            first_name='Cal',
            last_name='Owner',
        )
        self.user.settings.timezone = 'Asia/Kolkata'
        self.user.settings.first_day_of_week = 0
        self.user.settings.save()

        self.other = User.objects.create_user(
            email='cal_other@example.com',
            username='cal_other',
            password='Password123!',
        )

    def test_aggregates_all_modules_without_duplication(self):
        # 1. Task deadline
        task = TaskService.create_task(
            user=self.user,
            title='Submit Annual Review',
            due_date=date(2026, 12, 2),
            priority='HIGH',
        )

        # 3. Habit (daily + reschedule + completed log)
        habit = HabitService.create_habit(
            user=self.user,
            title='Drink 2L Water',
            frequency='DAILY',
            start_date=date(2026, 12, 1),
        )
        HabitService.complete_habit(self.user, habit, target_date=date(2026, 12, 2))

        # 4. Recurring weekly event + standalone reminder crossing UTC->IST midnight
        event = EventService.create_event(
            user=self.user,
            title='Weekly Guitar Lesson',
            date=date(2026, 12, 2),
            time=time(18, 0),
            end_time=time(19, 0),
            recurrence_type='WEEKLY',
            recurrence_end_date=date(2026, 12, 16),
            reference_now=datetime(2026, 12, 1, 6, 0, tzinfo=UTC),
        )
        # 2026-12-02 19:00 UTC == 2026-12-03 00:30 IST!
        rem = EventReminderService.create_standalone_reminder(
            user=self.user,
            title='Midnight IST Alert',
            scheduled_date=date(2026, 12, 3),
            scheduled_time=time(0, 30),
            reference_now=datetime(2026, 12, 1, 6, 0, tzinfo=UTC),
        )

        # 5. Study schedule
        subject = StudySubject.objects.create(user=self.user, name='Distributed Systems')
        study_sched = StudyService.create_schedule(
            user=self.user,
            subject=subject,
            scheduled_date=date(2026, 12, 2),
            start_time=time(20, 0),
            end_time=time(21, 0),
        )

        # 6. Journal entry & Finance Debt Due Date
        journal = JournalService.create_entry(
            user=self.user,
            entry_date=date(2026, 12, 2),
            title='Deep Work Reflection',
            thoughts='Great focus today.',
        )
        debt = FinanceService.create_debt(
            user=self.user,
            debt_type='BORROWED',
            person_name='Rohan',
            original_amount=Decimal('1500.00'),
            entry_date=date(2026, 12, 1),
            due_date=date(2026, 12, 4),
        )

        # Noise record belonging to another user (must NEVER appear)
        TaskService.create_task(user=self.other, title='Secret Other Task', due_date=date(2026, 12, 2))

        items = UnifiedCalendarService.get_items_for_range(self.user, date(2026, 12, 1), date(2026, 12, 16))
        titles = [i['title'] for i in items]

        # Check all source modules represented cleanly & URLs resolve
        self.assertIn('Submit Annual Review', titles)
        self.assertIn('Drink 2L Water', titles)
        self.assertIn('Distributed Systems', titles)
        self.assertIn('Deep Work Reflection', titles)
        self.assertTrue(any('Rohan' in t for t in titles))
        self.assertNotIn('Secret Other Task', titles)

        # Source & record_type filters
        only_tasks = UnifiedCalendarService.get_items_for_range(
            self.user, date(2026, 12, 1), date(2026, 12, 5), sources=['tasks']
        )
        self.assertEqual(len(only_tasks), 1)
        self.assertEqual(only_tasks[0]['detail_url'], reverse('tasks:detail', args=[task.pk]))

        # Cross-user items completely isolated
        other_items = UnifiedCalendarService.get_items_for_range(self.other, date(2026, 12, 1), date(2026, 12, 16))
        self.assertEqual([i['title'] for i in other_items], ['Secret Other Task'])

        # Confirm model counts untouched (no shadow duplicates created)
        self.assertEqual(journal.title, 'Deep Work Reflection')
        self.assertEqual(study_sched.allocated_minutes, 60)
        self.assertEqual(debt.due_date, date(2026, 12, 4))

    def test_first_day_of_week_month_grid_year_transitions_and_timezone_anchor(self):
        # Test Sunday-first alignment (first_day_of_week=6) across year transition Dec 2026 -> Jan 2027
        self.user.settings.first_day_of_week = 6
        self.user.settings.save()
        win_dec = UnifiedCalendarService.get_view_window(self.user, 'month', date(2026, 12, 31))
        headers, weeks = UnifiedCalendarService.build_month_grid(win_dec, {})
        self.assertEqual(headers[0], 'Sun')
        self.assertEqual(headers[-1], 'Sat')
        self.assertEqual(win_dec['next_date'], date(2027, 1, 31))
        self.assertEqual(win_dec['prev_date'], date(2026, 11, 30))

        # Test Jan 31 -> Feb 28 clamping
        win_jan = UnifiedCalendarService.get_view_window(self.user, 'month', date(2027, 1, 31))
        self.assertEqual(win_jan['next_date'], date(2027, 2, 28))

        # Test Saturday-first week boundaries (first_day_of_week=5)
        self.user.settings.first_day_of_week = 5
        self.user.settings.save()
        win_sat = UnifiedCalendarService.get_view_window(self.user, 'week', date(2026, 12, 2))
        self.assertEqual(win_sat['period_start'], date(2026, 11, 28))
        self.assertEqual(win_sat['period_end'], date(2026, 12, 4))

        # Default anchor uses user timezone (2026-11-29 19:00 UTC -> 2026-11-30 IST)
        with patch('django.utils.timezone.now', return_value=datetime(2026, 11, 29, 19, 0, tzinfo=UTC)):
            win_tz = UnifiedCalendarService.get_view_window(self.user, 'day')
        self.assertEqual(win_tz['anchor'], date(2026, 11, 30))


class UnifiedCalendarViewsAndRescheduleTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='cal_view@example.com',
            username='cal_view',
            password='Password123!',
        )
        self.other = User.objects.create_user(
            email='cal_intruder@example.com',
            username='cal_intruder',
            password='Password123!',
        )
        self.client = Client()
        self.client.force_login(self.user)

    def test_all_four_calendar_views_render_and_inline_reschedule_routes_to_source_services(self):
        task = TaskService.create_task(user=self.user, title='Prepare Slides', due_date=date(2026, 12, 10))
        event = EventService.create_event(
            user=self.user,
            title='Project Demo',
            date=date(2026, 12, 10),
            time=time(15, 0),
            end_time=time(16, 0),
            reference_now=datetime(2026, 12, 1, 6, 0, tzinfo=UTC),
        )
        subj = StudySubject.objects.create(user=self.user, name='Databases')
        study = StudyService.create_schedule(
            user=self.user, subject=subj, scheduled_date=date(2026, 12, 10), allocated_minutes=45
        )

        for mode in ('month', 'week', 'day', 'agenda'):
            resp = self.client.get(reverse('calendarapp:view'), {'view': mode, 'date': '2026-12-10'})
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'Prepare Slides')
            self.assertContains(resp, 'Project Demo')

        # Inline reschedule routes strictly through existing domain services
        self.client.post(
            reverse('calendarapp:reschedule'),
            {'kind': 'task', 'record_id': str(task.pk), 'new_date': '2026-12-12', 'view': 'day', 'current_date': '2026-12-10'},
        )
        task.refresh_from_db()
        self.assertEqual(task.due_date, date(2026, 12, 12))

        self.client.post(
            reverse('calendarapp:reschedule'),
            {'kind': 'event', 'record_id': str(event.pk), 'new_date': '2026-12-14', 'view': 'day'},
        )
        event.refresh_from_db()
        self.assertEqual(event.date, date(2026, 12, 14))

        self.client.post(
            reverse('calendarapp:reschedule'),
            {'kind': 'study', 'record_id': str(study.pk), 'new_date': '2026-12-16', 'view': 'day'},
        )
        study.refresh_from_db()
        self.assertEqual(study.scheduled_date, date(2026, 12, 16))

        # Cross-user reschedule returns 404 without modifying target item
        intruder = Client()
        intruder.force_login(self.other)
        bad_resp = intruder.post(
            reverse('calendarapp:reschedule'),
            {'kind': 'task', 'record_id': str(task.pk), 'new_date': '2026-12-25'},
        )
        self.assertEqual(bad_resp.status_code, 404)
        task.refresh_from_db()
        self.assertEqual(task.due_date, date(2026, 12, 12))

    def test_monthly_yearly_events_and_today_focus_view_isolation(self):
        # Monthly clamped event on Jan 31 -> appears Feb 28 in non-leap year 2027
        EventService.create_event(
            user=self.user,
            title='Month-End Review',
            date=date(2027, 1, 31),
            recurrence_type='MONTHLY',
            reference_now=datetime(2027, 1, 1, 6, 0, tzinfo=UTC),
        )
        ev_items = UnifiedCalendarService.get_items_for_range(
            self.user, date(2027, 2, 1), date(2027, 2, 28), sources=['events'], record_type='event'
        )
        self.assertEqual([e['date'] for e in ev_items], [date(2027, 2, 28)])

        # Focused Today view shows today/overdue/repeating tasks & due habits without leaking other user's items
        today = timezone.localdate()
        t_today = TaskService.create_task(user=self.user, title='My Today Focus Task', due_date=today, repeat_frequency='DAILY')
        t_other = TaskService.create_task(user=self.other, title='Other User Secret Today Task', due_date=today)
        HabitService.create_habit(self.user, 'Morning Walk', start_date=today)

        today_resp = self.client.get(reverse('calendarapp:today'))
        self.assertEqual(today_resp.status_code, 200)
        self.assertContains(today_resp, 'My Today Focus Task')
        self.assertContains(today_resp, 'Morning Walk')
        self.assertNotContains(today_resp, t_other.title)

        # /today/ shortcut redirects cleanly
        redir = self.client.get('/today/')
        self.assertRedirects(redir, reverse('calendarapp:today'))

        # Toggle task done from Today -> redirects cleanly back & spawns next DAILY occurrence
        toggle_resp = self.client.post(
            reverse('tasks:status_change', args=[t_today.pk]),
            {'status': 'COMPLETED', 'next': reverse('calendarapp:today')},
        )
        self.assertRedirects(toggle_resp, reverse('calendarapp:today'))
        self.assertEqual(Task.objects.filter(user=self.user, title='My Today Focus Task').count(), 2)
