import json
from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.common.models import ActivityLog, RecycleBinItem
from apps.common.services import search_registry
from apps.routines.models import ActivityCategory, ActivityOccurrence
from apps.tasks.models import Task, TaskCategory
from apps.tasks.services import TaskService

from .models import TimeEntry, TimerInterval, TimerSession
from .services import TimeTrackingService, TimerConflictError

User = get_user_model()
UTC = ZoneInfo('UTC')
IST = ZoneInfo('Asia/Kolkata')


class TimeTrackingBaseMixin:
    def create_test_users_and_targets(self):
        self.user = User.objects.create_user(
            username='timer_user',
            email='timer_user@example.com',
            password='Password123!',
            first_name='Timer',
            last_name='Owner',
        )
        self.user.settings.timezone = 'Asia/Kolkata'
        self.user.settings.enable_browser_notifications = True
        self.user.settings.save()

        self.other_user = User.objects.create_user(
            username='other_timer',
            email='other_timer@example.com',
            password='Password123!',
            first_name='Other',
            last_name='User',
        )

        self.task_cat = TaskCategory.objects.create(
            user=self.user, name='Engineering', color='#2563eb', icon='code'
        )
        self.act_cat = ActivityCategory.objects.create(
            user=self.user, name='Deep Focus', description='Focused sessions', color='#16a34a', icon='zap'
        )

        self.task = TaskService.create_task(
            user=self.user,
            title='Build Phase 6 Timer',
            priority='HIGH',
            status='IN_PROGRESS',
            category=self.task_cat,
            estimated_duration_minutes=90,
        )
        self.subtask = TaskService.create_task(
            user=self.user,
            title='Write Timer Unit Tests',
            priority='MEDIUM',
            status='PENDING',
            category=self.task_cat,
            parent=self.task,
            estimated_duration_minutes=45,
        )
        self.grandchild = TaskService.create_task(
            user=self.user,
            title='Test Midnight Split',
            priority='MEDIUM',
            status='PENDING',
            category=self.task_cat,
            parent=self.subtask,
        )

        self.activity = ActivityOccurrence.objects.create(
            user=self.user,
            title='Morning Study Block',
            category=self.act_cat,
            date=date(2026, 11, 26),
            start_time=time(9, 0),
            end_time=time(10, 0),
            status='SCHEDULED',
        )

        self.other_task = TaskService.create_task(
            user=self.other_user,
            title='Private Other Task',
            priority='LOW',
        )
        self.other_activity = ActivityOccurrence.objects.create(
            user=self.other_user,
            title='Other User Activity',
            date=date(2026, 11, 26),
            start_time=time(8, 0),
            end_time=time(9, 0),
        )


class TimerLifecycleAndConcurrencyTests(TestCase, TimeTrackingBaseMixin):
    def setUp(self):
        self.create_test_users_and_targets()
        self.client = Client()

    def test_exact_paused_interval_exclusion_90min_worked_case(self):
        """
        Scenario:
        10:00 Start -> 10:30 Pause (30m active)
        10:30 -> 11:00 Paused (30m paused)
        11:00 Resume -> 12:00 Stop (60m active)
        Expected: active=5400s (90m), paused=1800s (30m), duration=5400s (not 7200s!).
        """
        t1000 = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
        t1030 = datetime(2026, 11, 26, 10, 30, tzinfo=UTC)
        t1100 = datetime(2026, 11, 26, 11, 0, tzinfo=UTC)
        t1200 = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)

        session = TimeTrackingService.start_timer(
            self.user, task=self.task, notes='Private focus details', threshold_minutes=60, reference_now=t1000
        )
        self.assertEqual(session.status, 'RUNNING')
        self.assertEqual(TimeTrackingService.calculate_elapsed_seconds(session, reference_now=t1030), 1800)

        session = TimeTrackingService.pause_timer(self.user, session, reference_now=t1030)
        self.assertEqual(session.status, 'PAUSED')
        self.assertEqual(session.accumulated_seconds, 1800)

        # While paused at 10:55, active elapsed must remain frozen at 1800s
        self.assertEqual(
            TimeTrackingService.calculate_elapsed_seconds(session, reference_now=datetime(2026, 11, 26, 10, 55, tzinfo=UTC)),
            1800,
        )

        session = TimeTrackingService.resume_timer(self.user, session, reference_now=t1100)
        self.assertEqual(session.status, 'RUNNING')
        self.assertEqual(session.total_paused_seconds, 1800)

        # Live elapsed at 11:15 = 1800 + 900 = 2700s
        self.assertEqual(
            TimeTrackingService.calculate_elapsed_seconds(session, reference_now=datetime(2026, 11, 26, 11, 15, tzinfo=UTC)),
            2700,
        )

        session, entry = TimeTrackingService.stop_timer(self.user, session, reference_now=t1200)
        self.assertEqual(session.status, 'STOPPED')
        self.assertEqual(entry.source, 'TIMER')
        self.assertEqual(entry.active_duration_seconds, 5400)
        self.assertEqual(entry.paused_duration_seconds, 1800)
        self.assertEqual(entry.duration_seconds, 5400)

        intervals = list(session.intervals.order_by('started_at'))
        self.assertEqual([i.interval_type for i in intervals], ['ACTIVE', 'PAUSED', 'ACTIVE'])
        self.assertEqual([i.duration_seconds for i in intervals], [1800, 1800, 3600])

    def test_activity_timer_multiple_pauses_and_immediate_stop(self):
        t0 = datetime(2026, 11, 26, 4, 0, tzinfo=UTC)
        s = TimeTrackingService.start_timer(self.user, activity=self.activity, reference_now=t0)
        # Immediate stop at t0 (0s delta) succeeds without crashing
        s, entry = TimeTrackingService.stop_timer(self.user, s, reference_now=t0)
        self.assertEqual(entry.duration_seconds, 0)
        self.assertEqual(entry.target_type, 'ACTIVITY')
        self.assertEqual(entry.planned_duration_minutes_snapshot, 60)

        # Second session with 2 pauses
        s2 = TimeTrackingService.start_timer(self.user, activity=self.activity, reference_now=t0)
        s2 = TimeTrackingService.pause_timer(self.user, s2, reference_now=t0 + timedelta(minutes=10))
        s2 = TimeTrackingService.resume_timer(self.user, s2, reference_now=t0 + timedelta(minutes=15))
        s2 = TimeTrackingService.pause_timer(self.user, s2, reference_now=t0 + timedelta(minutes=25))
        # Stop directly from PAUSED state closes open PAUSED interval accurately
        s2, entry2 = TimeTrackingService.stop_timer(self.user, s2, reference_now=t0 + timedelta(minutes=30))
        self.assertEqual(entry2.active_duration_seconds, 1200)   # 20 min active
        self.assertEqual(entry2.paused_duration_seconds, 600)   # 5m + 5m paused
        self.assertEqual(entry2.duration_seconds, 1200)

    def test_stop_while_paused_includes_final_open_pause_interval(self):
        """
        Regression check: stopping a PAUSED timer closes the final open PAUSED interval,
        includes it in paused_duration_seconds, and leaves active duration completely unchanged.
        """
        t0 = datetime(2026, 11, 26, 7, 0, tzinfo=UTC)
        t_pause1 = t0 + timedelta(minutes=15)   # +15m (900s) active
        t_resume = t0 + timedelta(minutes=25)   # +10m (600s) paused
        t_pause2 = t0 + timedelta(minutes=45)   # +20m (1200s) active -> total 2100s active
        t_stop = t0 + timedelta(minutes=65)     # +20m (1200s) final open pause -> total 1800s paused

        s = TimeTrackingService.start_timer(self.user, task=self.task, reference_now=t0)
        s = TimeTrackingService.pause_timer(self.user, s, reference_now=t_pause1)
        s = TimeTrackingService.resume_timer(self.user, s, reference_now=t_resume)
        s = TimeTrackingService.pause_timer(self.user, s, reference_now=t_pause2)

        # Mid-pause check: active elapsed duration must stay frozen at 2100s
        self.assertEqual(
            TimeTrackingService.calculate_elapsed_seconds(s, reference_now=t_pause2 + timedelta(minutes=12)),
            2100,
        )

        s, entry = TimeTrackingService.stop_timer(self.user, s, reference_now=t_stop)
        self.assertEqual(s.status, 'STOPPED')
        self.assertEqual(s.accumulated_seconds, 2100)
        self.assertEqual(s.total_paused_seconds, 1800)
        self.assertEqual(entry.active_duration_seconds, 2100)
        self.assertEqual(entry.paused_duration_seconds, 1800)
        self.assertEqual(entry.duration_seconds, 2100)

        paused_intervals = list(s.intervals.filter(interval_type='PAUSED').order_by('started_at'))
        self.assertEqual(len(paused_intervals), 2)
        self.assertEqual(paused_intervals[1].ended_at, t_stop)
        self.assertEqual(paused_intervals[1].duration_seconds, 1200)

    def test_reset_running_and_paused_timer_discards_without_creating_entry(self):
        t0 = datetime(2026, 11, 26, 5, 0, tzinfo=UTC)
        s1 = TimeTrackingService.start_timer(self.user, task=self.task, reference_now=t0)
        TimeTrackingService.reset_timer(self.user, s1, reference_now=t0 + timedelta(minutes=15))
        s1.refresh_from_db()
        self.assertEqual(s1.status, 'RESET')
        self.assertEqual(TimeEntry.objects.filter(user=self.user).count(), 0)

        s2 = TimeTrackingService.start_timer(self.user, task=self.task, reference_now=t0 + timedelta(minutes=20))
        TimeTrackingService.pause_timer(self.user, s2, reference_now=t0 + timedelta(minutes=25))
        TimeTrackingService.reset_timer(self.user, s2, reference_now=t0 + timedelta(minutes=30))
        s2.refresh_from_db()
        self.assertEqual(s2.status, 'RESET')
        self.assertEqual(TimeEntry.objects.filter(user=self.user).count(), 0)

    def test_single_running_timer_conflict_and_switch_policies(self):
        t0 = datetime(2026, 11, 26, 6, 0, tzinfo=UTC)
        sess_a = TimeTrackingService.start_timer(self.user, task=self.task, reference_now=t0)

        # Starting Timer B while Timer A is running must fail with TimerConflictError
        with self.assertRaises(TimerConflictError) as ctx:
            TimeTrackingService.start_timer(
                self.user, activity=self.activity, reference_now=t0 + timedelta(minutes=5)
            )
        self.assertEqual(ctx.exception.conflicting_session.pk, sess_a.pk)

        # DB constraint also enforces max 1 RUNNING timer per user
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                TimerSession.objects.create(
                    user=self.user,
                    activity=self.activity,
                    target_type='ACTIVITY',
                    target_title_snapshot='Bypass attempt',
                    status='RUNNING',
                    started_at=t0,
                    last_resumed_at=t0,
                )

        # Resolve with PAUSE_EXISTING
        sess_b = TimeTrackingService.start_timer(
            self.user,
            activity=self.activity,
            switch_action='PAUSE_EXISTING',
            reference_now=t0 + timedelta(minutes=10),
        )
        sess_a.refresh_from_db()
        self.assertEqual(sess_a.status, 'PAUSED')
        self.assertEqual(sess_a.accumulated_seconds, 600)
        self.assertEqual(sess_b.status, 'RUNNING')

        # Resuming A without switch_action fails while B runs; STOP_EXISTING stops B & saves entry, resumes A!
        with self.assertRaises(TimerConflictError):
            TimeTrackingService.resume_timer(
                self.user, sess_a, reference_now=t0 + timedelta(minutes=15)
            )
        TimeTrackingService.resume_timer(
            self.user,
            sess_a,
            switch_action='STOP_EXISTING',
            reference_now=t0 + timedelta(minutes=20),
        )
        sess_a.refresh_from_db()
        sess_b.refresh_from_db()
        self.assertEqual(sess_a.status, 'RUNNING')
        self.assertEqual(sess_b.status, 'STOPPED')
        self.assertEqual(TimeEntry.objects.filter(timer_session=sess_b, duration_seconds=600).count(), 1)

    def test_duplicate_stop_prevention(self):
        t0 = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)
        sess = TimeTrackingService.start_timer(self.user, task=self.task, reference_now=t0)
        _, entry = TimeTrackingService.stop_timer(self.user, sess, reference_now=t0 + timedelta(minutes=12))
        self.assertEqual(entry.duration_seconds, 720)

        with self.assertRaises(ValidationError):
            TimeTrackingService.stop_timer(self.user, sess, reference_now=t0 + timedelta(minutes=15))
        self.assertEqual(TimeEntry.objects.filter(timer_session=sess).count(), 1)

    def test_server_persistence_across_relogin_sleep_and_modules(self):
        """
        Timer elapsed must survive logout/re-login, sleep (advanced clock), and module navigation.
        """
        started = timezone.now() - timedelta(hours=3, minutes=20)
        sess = TimeTrackingService.start_timer(
            self.user, task=self.task, threshold_minutes=15, reference_now=started
        )

        self.client.force_login(self.user)
        # Status JSON API matches ~12000s (3h 20m) server elapsed
        resp = self.client.get(reverse('time_tracking:api_status'))
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(resp.content)
        self.assertTrue(payload['has_timer'])
        self.assertEqual(payload['session_id'], str(sess.pk))
        self.assertGreaterEqual(payload['elapsed_seconds'], 11995)
        self.assertTrue(payload['threshold_reached'])

        # Logout and re-login
        self.client.logout()
        self.client.force_login(self.user)
        # Navigate across Habits / Tasks / Routines — header live timer pill must render everywhere!
        for url in [reverse('tasks:detail', args=[self.task.pk]), reverse('routines:planner'), reverse('habits:list')]:
            page = self.client.get(url)
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, 'header-timer-pill')
            self.assertContains(page, self.task.title)


class ManualTimeEntryAndRecycleBinTests(TestCase, TimeTrackingBaseMixin):
    def setUp(self):
        self.create_test_users_and_targets()
        self.client = Client()

    def test_manual_entry_start_end_and_direct_duration_creation(self):
        # 1. Start/end computes 45 min (2700s)
        e1 = TimeTrackingService.create_manual_entry(
            user=self.user,
            task=self.task,
            entry_date=date(2026, 11, 26),
            start_time=time(14, 0),
            end_time=time(14, 45),
            notes='Manual API integration notes',
        )
        self.assertEqual(e1.source, 'MANUAL')
        self.assertEqual(e1.duration_seconds, 2700)
        self.assertIsNotNone(e1.started_at)
        self.assertIsNotNone(e1.ended_at)

        # 2. Direct duration without start/end
        e2 = TimeTrackingService.create_manual_entry(
            user=self.user,
            activity=self.activity,
            entry_date=date(2026, 11, 26),
            duration_minutes=90,
        )
        self.assertEqual(e2.duration_seconds, 5400)
        self.assertEqual(e2.target_type, 'ACTIVITY')

    def test_manual_entry_validation_failures(self):
        # Zero or negative duration rejected
        with self.assertRaises(ValidationError):
            TimeTrackingService.create_manual_entry(
                user=self.user, task=self.task, entry_date=date(2026, 11, 26), duration_minutes=0
            )
        with self.assertRaises(ValidationError):
            TimeTrackingService.create_manual_entry(
                user=self.user, task=self.task, entry_date=date(2026, 11, 26), duration_minutes=-15
            )
        # end_time <= start_time without crosses_midnight rejected
        with self.assertRaises(ValidationError):
            TimeTrackingService.create_manual_entry(
                user=self.user,
                task=self.task,
                entry_date=date(2026, 11, 26),
                start_time=time(15, 0),
                end_time=time(14, 0),
                crosses_midnight=False,
            )
        # Cannot link both task and activity
        with self.assertRaises(ValidationError):
            TimeTrackingService.create_manual_entry(
                user=self.user,
                task=self.task,
                activity=self.activity,
                entry_date=date(2026, 11, 26),
                duration_minutes=30,
            )

    def test_timer_entry_cannot_be_silently_modified_or_deleted_as_manual(self):
        t0 = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
        sess = TimeTrackingService.start_timer(self.user, task=self.task, reference_now=t0)
        _, timer_entry = TimeTrackingService.stop_timer(self.user, sess, reference_now=t0 + timedelta(minutes=20))

        with self.assertRaises(ValidationError):
            TimeTrackingService.update_manual_entry(
                self.user, timer_entry, entry_date=date(2026, 11, 26), duration_minutes=120
            )
        with self.assertRaises(ValidationError):
            TimeTrackingService.delete_manual_entry(self.user, timer_entry)

        timer_entry.refresh_from_db()
        self.assertFalse(timer_entry.is_deleted)
        self.assertEqual(timer_entry.duration_seconds, 1200)

        self.client.force_login(self.user)
        resp = self.client.get(reverse('time_tracking:manual_edit', args=[timer_entry.pk]))
        self.assertRedirects(resp, reverse('time_tracking:entry_detail', args=[timer_entry.pk]))

    def test_recycle_bin_soft_delete_and_restore_manual_entry(self):
        entry = TimeTrackingService.create_manual_entry(
            user=self.user, task=self.task, entry_date=date(2026, 11, 26), duration_minutes=60
        )
        bin_item = TimeTrackingService.delete_manual_entry(self.user, entry)
        self.assertEqual(bin_item.module_name, 'time_tracking')
        self.assertEqual(TimeEntry.objects.filter(user=self.user).count(), 0)
        self.assertEqual(
            TimeTrackingService.get_daily_analytics(self.user, date(2026, 11, 26))['net_total_seconds'],
            0,
        )

        # Restore via RecycleBinService restores entry and analytics
        TimeTrackingService.restore_entry(self.user, bin_item)
        entry.refresh_from_db()
        self.assertFalse(entry.is_deleted)
        self.assertEqual(
            TimeTrackingService.get_daily_analytics(self.user, date(2026, 11, 26))['net_total_seconds'],
            3600,
        )


class AnalyticsMidnightOverlapAndHierarchyTests(TestCase, TimeTrackingBaseMixin):
    def setUp(self):
        self.create_test_users_and_targets()

    def test_task_parent_and_subtasks_never_double_count(self):
        TimeTrackingService.create_manual_entry(
            self.user, task=self.task, entry_date=date(2026, 11, 26), duration_minutes=30
        )
        TimeTrackingService.create_manual_entry(
            self.user, task=self.subtask, entry_date=date(2026, 11, 26), duration_minutes=45
        )
        TimeTrackingService.create_manual_entry(
            self.user, task=self.grandchild, entry_date=date(2026, 11, 26), duration_minutes=15
        )

        parent_summary = TimeTrackingService.get_task_time_summary(self.user, self.task)
        subtask_summary = TimeTrackingService.get_task_time_summary(self.user, self.subtask)

        # Direct counts ONLY entries linked directly to that task; Subtree counts distinct descendants once
        self.assertEqual(parent_summary['direct_seconds'], 1800)      # 30m
        self.assertEqual(parent_summary['subtasks_seconds'], 3600)    # 45m + 15m
        self.assertEqual(parent_summary['subtree_seconds'], 5400)     # 90m exact total

        self.assertEqual(subtask_summary['direct_seconds'], 2700)     # 45m
        self.assertEqual(subtask_summary['subtasks_seconds'], 900)    # 15m
        self.assertEqual(subtask_summary['subtree_seconds'], 3600)    # 60m

        # Analytics daily total across the day is also 90m (5400s), never doubled!
        day = TimeTrackingService.get_daily_analytics(self.user, date(2026, 11, 26))
        self.assertEqual(day['net_total_seconds'], 5400)

    def test_midnight_crossing_timer_with_pause_splits_exact_active_dates(self):
        """
        In Asia/Kolkata (+05:30):
        Start 2026-11-26 23:30 IST (= 18:00 UTC)
        Pause 2026-11-26 23:50 IST (= 18:20 UTC) -> 20m active on Nov 26
        Resume 2026-11-27 00:10 IST (= 18:40 UTC) -> 20m paused spanning midnight!
        Stop 2026-11-27 00:40 IST (= 19:10 UTC) -> 30m active on Nov 27
        """
        t_start = datetime(2026, 11, 26, 23, 30, tzinfo=IST).astimezone(UTC)
        t_pause = datetime(2026, 11, 26, 23, 50, tzinfo=IST).astimezone(UTC)
        t_resume = datetime(2026, 11, 27, 0, 10, tzinfo=IST).astimezone(UTC)
        t_stop = datetime(2026, 11, 27, 0, 40, tzinfo=IST).astimezone(UTC)

        s = TimeTrackingService.start_timer(self.user, task=self.task, reference_now=t_start)
        s = TimeTrackingService.pause_timer(self.user, s, reference_now=t_pause)
        s = TimeTrackingService.resume_timer(self.user, s, reference_now=t_resume)
        s, entry = TimeTrackingService.stop_timer(self.user, s, reference_now=t_stop)

        self.assertEqual(TimeEntry.objects.filter(user=self.user).count(), 1)
        self.assertTrue(entry.crosses_midnight)
        self.assertEqual(entry.date, date(2026, 11, 26))
        self.assertEqual(entry.duration_seconds, 3000)       # 50 min active
        self.assertEqual(entry.paused_duration_seconds, 1200)

        nov26 = TimeTrackingService.get_daily_analytics(self.user, date(2026, 11, 26))
        nov27 = TimeTrackingService.get_daily_analytics(self.user, date(2026, 11, 27))
        self.assertEqual(nov26['net_total_seconds'], 1200)   # 20 min only
        self.assertEqual(nov27['net_total_seconds'], 1800)   # 30 min only (paused time excluded!)

    def test_midnight_crossing_manual_entry_allocation(self):
        # 2026-11-26 23:15 to 2026-11-27 01:15 (45m on Nov 26, 75m on Nov 27)
        entry = TimeTrackingService.create_manual_entry(
            user=self.user,
            activity=self.activity,
            entry_date=date(2026, 11, 26),
            start_time=time(23, 15),
            end_time=time(1, 15),
            crosses_midnight=True,
        )
        self.assertEqual(entry.duration_seconds, 7200)
        self.assertTrue(entry.crosses_midnight)

        nov26 = TimeTrackingService.get_daily_analytics(self.user, date(2026, 11, 26))
        nov27 = TimeTrackingService.get_daily_analytics(self.user, date(2026, 11, 27))
        self.assertEqual(nov26['net_total_seconds'], 2700)  # 45m
        self.assertEqual(nov27['net_total_seconds'], 4500)  # 75m

    def test_overlapping_manual_entries_never_double_count_daily_total(self):
        # Entry A: 10:00 - 11:00 (60m), Entry B: 10:30 - 11:30 (60m)
        # Merged union wall-clock time = 10:00 - 11:30 = 90m (5400s), Overlap excluded = 30m (1800s)
        TimeTrackingService.create_manual_entry(
            user=self.user,
            task=self.task,
            entry_date=date(2026, 11, 26),
            start_time=time(10, 0),
            end_time=time(11, 0),
        )
        TimeTrackingService.create_manual_entry(
            user=self.user,
            activity=self.activity,
            entry_date=date(2026, 11, 26),
            start_time=time(10, 30),
            end_time=time(11, 30),
        )

        day = TimeTrackingService.get_daily_analytics(self.user, date(2026, 11, 26))
        self.assertEqual(day['net_total_seconds'], 5400)
        self.assertEqual(day['raw_total_seconds'], 7200)
        self.assertEqual(day['overlap_excluded_seconds'], 1800)
        self.assertTrue(day['has_overlaps'])
        self.assertEqual(len(day['category_breakdown']), 2)


class SnapshotsAuditSearchAndIsolationTests(TestCase, TimeTrackingBaseMixin):
    def setUp(self):
        self.create_test_users_and_targets()
        self.client = Client()

    def test_snapshots_preserved_after_purging_task_activity_and_categories(self):
        t0 = datetime(2026, 11, 26, 9, 0, tzinfo=UTC)
        sess = TimeTrackingService.start_timer(self.user, task=self.task, reference_now=t0)
        _, task_entry = TimeTrackingService.stop_timer(self.user, sess, reference_now=t0 + timedelta(minutes=30))
        act_entry = TimeTrackingService.create_manual_entry(
            self.user, activity=self.activity, entry_date=date(2026, 11, 26), duration_minutes=45
        )

        # First soft-delete task & activity, verify snapshots already protect titles
        self.task.soft_delete()
        self.activity.soft_delete()
        task_entry.refresh_from_db()
        act_entry.refresh_from_db()
        self.assertEqual(task_entry.effective_target_title, 'Build Phase 6 Timer')
        self.assertFalse(task_entry.is_target_available)

        # Then permanently purge tasks, activities, and categories -> FK becomes SET_NULL cleanly
        self.task.hard_delete()
        self.activity.hard_delete()
        self.task_cat.delete()
        self.act_cat.delete()

        task_entry.refresh_from_db()
        act_entry.refresh_from_db()

        self.assertIsNone(task_entry.task)
        self.assertIsNone(task_entry.task_category)
        self.assertEqual(task_entry.effective_target_title, 'Build Phase 6 Timer')
        self.assertEqual(task_entry.effective_category_name, 'Engineering')
        self.assertEqual(task_entry.planned_duration_minutes_snapshot, 90)
        self.assertFalse(task_entry.is_target_available)

        self.assertIsNone(act_entry.activity)
        self.assertIsNone(act_entry.activity_category)
        self.assertEqual(act_entry.effective_target_title, 'Morning Study Block')
        self.assertEqual(act_entry.effective_category_name, 'Deep Focus')
        self.assertEqual(act_entry.planned_duration_minutes_snapshot, 60)

        day = TimeTrackingService.get_daily_analytics(self.user, date(2026, 11, 26))
        cat_names = {c['name'] for c in day['category_breakdown']}
        self.assertEqual(cat_names, {'Engineering', 'Deep Focus'})

    def test_activity_log_coverage_and_private_note_redaction(self):
        secret_note = 'CONFIDENTIAL_WORK_JOURNAL_TEXT_9981'
        t0 = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
        sess = TimeTrackingService.start_timer(self.user, task=self.task, notes=secret_note, reference_now=t0)
        TimeTrackingService.pause_timer(self.user, sess, reference_now=t0 + timedelta(minutes=5))
        TimeTrackingService.resume_timer(self.user, sess, reference_now=t0 + timedelta(minutes=6))
        TimeTrackingService.stop_timer(self.user, sess, notes=secret_note, reference_now=t0 + timedelta(minutes=16))

        logs = ActivityLog.objects.filter(user=self.user, module_name='time_tracking')
        self.assertGreaterEqual(logs.count(), 4)
        for log in logs:
            self.assertNotIn(secret_note, json.dumps(log.changes))
            if 'notes' in log.changes:
                self.assertIn('[PRIVATE_CONTENT_OMITTED', log.changes['notes'])

    def test_global_search_registry_user_isolation(self):
        e1 = TimeTrackingService.create_manual_entry(
            self.user, task=self.task, entry_date=date(2026, 11, 26), duration_minutes=40
        )
        e2 = TimeTrackingService.create_manual_entry(
            self.other_user, task=self.other_task, entry_date=date(2026, 11, 26), duration_minutes=20
        )
        res_user = search_registry.search(self.user, 'Build Phase 6')
        res_other = search_registry.search(self.other_user, 'Build Phase 6')
        self.assertTrue(any(str(e1.pk) in r['url'] for r in res_user))
        self.assertFalse(any(str(e1.pk) in r['url'] for r in res_other))
        # Also verify soft-delete hides from SearchRegistry
        TimeTrackingService.delete_manual_entry(self.user, e1)
        res_after = search_registry.search(self.user, 'Build Phase 6')
        self.assertFalse(any(str(e1.pk) in r['url'] for r in res_after))

    def test_strict_cross_user_service_and_view_isolation(self):
        t0 = datetime(2026, 11, 26, 9, 0, tzinfo=UTC)
        sess = TimeTrackingService.start_timer(self.user, task=self.task, reference_now=t0)
        entry = TimeTrackingService.create_manual_entry(
            self.user, task=self.task, entry_date=date(2026, 11, 26), duration_minutes=30
        )

        # Service layer PermissionErrors
        with self.assertRaises(PermissionError):
            TimeTrackingService.start_timer(self.other_user, task=self.task)
        with self.assertRaises(PermissionError):
            TimeTrackingService.start_timer(self.other_user, activity=self.activity)
        with self.assertRaises(PermissionError):
            TimeTrackingService.pause_timer(self.other_user, sess)
        with self.assertRaises(PermissionError):
            TimeTrackingService.stop_timer(self.other_user, sess)
        with self.assertRaises(PermissionError):
            TimeTrackingService.reset_timer(self.other_user, sess)
        with self.assertRaises(PermissionError):
            TimeTrackingService.create_manual_entry(
                self.other_user, task=self.task, entry_date=date(2026, 11, 26), duration_minutes=15
            )
        with self.assertRaises(PermissionError):
            TimeTrackingService.update_manual_entry(
                self.other_user, entry, entry_date=date(2026, 11, 26), duration_minutes=15
            )
        with self.assertRaises(PermissionError):
            TimeTrackingService.delete_manual_entry(self.other_user, entry)

        # HTTP 404 isolation
        self.client.force_login(self.other_user)
        for route in [
            reverse('time_tracking:timer_pause', args=[sess.pk]),
            reverse('time_tracking:timer_stop', args=[sess.pk]),
            reverse('time_tracking:timer_reset', args=[sess.pk]),
            reverse('time_tracking:manual_delete', args=[entry.pk]),
        ]:
            self.assertEqual(self.client.post(route).status_code, 404)
        for get_route in [
            reverse('time_tracking:entry_detail', args=[entry.pk]),
            reverse('time_tracking:manual_edit', args=[entry.pk]),
        ]:
            self.assertEqual(self.client.get(get_route).status_code, 404)


class TimeTrackingViewsAndNotificationFoundationTests(TestCase, TimeTrackingBaseMixin):
    def setUp(self):
        self.create_test_users_and_targets()
        self.client = Client()
        self.client.force_login(self.user)

    def test_workspace_start_pause_resume_stop_and_history_filters(self):
        # Start via Task detail / workspace POST
        resp = self.client.post(reverse('time_tracking:timer_start'), {
            'task': str(self.task.pk),
            'threshold_minutes': '25',
            'notes': 'UI workflow check',
        })
        self.assertRedirects(resp, reverse('time_tracking:workspace'))
        sess = TimerSession.objects.get(user=self.user, status='RUNNING')

        # Conflict page triggered on starting second timer via HTML form
        resp_conflict = self.client.post(reverse('time_tracking:timer_start'), {
            'activity': str(self.activity.pk),
        })
        self.assertEqual(resp_conflict.status_code, 200)
        self.assertContains(resp_conflict, 'Another Timer Is Already Running')

        # Pause, Resume, Stop
        self.client.post(reverse('time_tracking:timer_pause', args=[sess.pk]))
        sess.refresh_from_db()
        self.assertEqual(sess.status, 'PAUSED')

        self.client.post(reverse('time_tracking:timer_resume', args=[sess.pk]))
        sess.refresh_from_db()
        self.assertEqual(sess.status, 'RUNNING')

        self.client.post(reverse('time_tracking:timer_stop', args=[sess.pk]), {'notes': 'Finished stop'})
        sess.refresh_from_db()
        self.assertEqual(sess.status, 'STOPPED')

        # Create manual entry via form POST & filter in history + view analytics
        resp_m = self.client.post(reverse('time_tracking:manual_create'), {
            'activity': str(self.activity.pk),
            'date': '2026-11-26',
            'start_time': '15:00',
            'end_time': '16:15',
            'duration_minutes': '75',
            'notes': 'Manual UI log',
        })
        self.assertRedirects(resp_m, reverse('time_tracking:history'))

        hist = self.client.get(reverse('time_tracking:history'), {'source': 'MANUAL', 'q': 'Morning Study'})
        self.assertEqual(hist.status_code, 200)
        self.assertContains(hist, 'Morning Study Block')

        analytics = self.client.get(reverse('time_tracking:analytics'), {'date': '2026-11-26'})
        self.assertEqual(analytics.status_code, 200)
        self.assertContains(analytics, '1h 15m')
        self.assertContains(analytics, 'Deep Focus')

    def test_notification_preference_context_respected(self):
        # Enabled in setUp
        r1 = self.client.get(reverse('time_tracking:workspace'))
        self.assertContains(r1, 'window.TIMER_BROWSER_NOTIFICATIONS = true;')

        self.user.settings.enable_browser_notifications = False
        self.user.settings.save()
        r2 = self.client.get(reverse('time_tracking:workspace'))
        self.assertContains(r2, 'window.TIMER_BROWSER_NOTIFICATIONS = false;')

    def test_task_detail_planner_and_manual_edit_delete_views(self):
        # Log time to parent & subtask and verify Task detail separates direct vs subtree
        parent_entry = TimeTrackingService.create_manual_entry(
            self.user, task=self.task, entry_date=date(2026, 11, 26), duration_minutes=30
        )
        TimeTrackingService.create_manual_entry(
            self.user, task=self.subtask, entry_date=date(2026, 11, 26), duration_minutes=45
        )
        TimeTrackingService.create_manual_entry(
            self.user, activity=self.activity, entry_date=date(2026, 11, 26), duration_minutes=60
        )

        td = self.client.get(reverse('tasks:detail', args=[self.task.pk]))
        self.assertEqual(td.status_code, 200)
        self.assertContains(td, 'Direct Task Time')
        self.assertContains(td, '30m')
        self.assertContains(td, 'Subtasks Time')
        self.assertContains(td, '45m')
        self.assertContains(td, 'Combined subtree: 1h 15m')

        planner = self.client.get(reverse('routines:planner'), {'date': '2026-11-26'})
        self.assertEqual(planner.status_code, 200)
        self.assertContains(planner, '▶ Timer')
        self.assertContains(planner, '1h/60m')

        # Edit manual entry via POST
        edit_resp = self.client.post(reverse('time_tracking:manual_edit', args=[parent_entry.pk]), {
            'task': str(self.task.pk),
            'date': '2026-11-26',
            'duration_minutes': '50',
            'notes': 'Updated notes',
        })
        self.assertRedirects(edit_resp, reverse('time_tracking:entry_detail', args=[parent_entry.pk]))
        parent_entry.refresh_from_db()
        self.assertEqual(parent_entry.duration_seconds, 3000)

        # Delete manual entry via POST -> moves to RecycleBin
        del_resp = self.client.post(reverse('time_tracking:manual_delete', args=[parent_entry.pk]))
        self.assertRedirects(del_resp, reverse('time_tracking:history'))
        parent_entry.refresh_from_db()
        self.assertTrue(parent_entry.is_deleted)
        self.assertTrue(
            RecycleBinItem.objects.filter(user=self.user, record_id=parent_entry.pk, module_name='time_tracking').exists()
        )


class WeeklyAnalyticsFirstDayAndTimezoneTests(TestCase, TimeTrackingBaseMixin):
    def setUp(self):
        self.create_test_users_and_targets()
        self.client = Client()

    def test_weekly_analytics_respects_first_day_of_week_monday_saturday_sunday_and_boundaries(self):
        # Entries bracketing week of Wed 2026-12-02 across Nov -> Dec transition
        TimeTrackingService.create_manual_entry(self.user, task=self.task, entry_date=date(2026, 11, 27), duration_minutes=10)
        TimeTrackingService.create_manual_entry(self.user, task=self.task, entry_date=date(2026, 11, 28), duration_minutes=15)  # Sat
        TimeTrackingService.create_manual_entry(self.user, task=self.task, entry_date=date(2026, 11, 29), duration_minutes=20)  # Sun
        TimeTrackingService.create_manual_entry(self.user, task=self.task, entry_date=date(2026, 11, 30), duration_minutes=30)  # Mon
        TimeTrackingService.create_manual_entry(self.user, task=self.task, entry_date=date(2026, 12, 4), duration_minutes=25)   # Fri
        TimeTrackingService.create_manual_entry(self.user, task=self.task, entry_date=date(2026, 12, 5), duration_minutes=35)   # Sat
        TimeTrackingService.create_manual_entry(self.user, task=self.task, entry_date=date(2026, 12, 6), duration_minutes=40)   # Sun
        TimeTrackingService.create_manual_entry(self.user, task=self.task, entry_date=date(2026, 12, 7), duration_minutes=50)   # Mon next

        ref = date(2026, 12, 2)  # Wednesday

        # first_day_of_week = 0 (Monday): 2026-11-30 .. 2026-12-06 -> 30+25+35+40 = 130m = 7800s
        self.user.settings.first_day_of_week = 0
        self.user.settings.save()
        mon_res = TimeTrackingService.get_weekly_analytics(self.user, reference_date=ref)
        self.assertEqual(mon_res['start_date'], date(2026, 11, 30))
        self.assertEqual(mon_res['end_date'], date(2026, 12, 6))
        self.assertEqual(mon_res['net_total_seconds'], 130 * 60)
        self.assertEqual(len(mon_res['daily_breakdown']), 7)
        self.assertEqual(mon_res['daily_breakdown'][0]['date'], date(2026, 11, 30))
        self.assertEqual(mon_res['daily_breakdown'][-1]['date'], date(2026, 12, 6))

        # first_day_of_week = 5 (Saturday): 2026-11-28 .. 2026-12-04 -> 15+20+30+25 = 90m = 5400s
        self.user.settings.first_day_of_week = 5
        self.user.settings.save()
        sat_res = TimeTrackingService.get_weekly_analytics(self.user, reference_date=ref)
        self.assertEqual(sat_res['start_date'], date(2026, 11, 28))
        self.assertEqual(sat_res['end_date'], date(2026, 12, 4))
        self.assertEqual(sat_res['net_total_seconds'], 90 * 60)
        self.assertEqual(sat_res['daily_breakdown'][0]['date'], date(2026, 11, 28))
        self.assertEqual(sat_res['daily_breakdown'][-1]['date'], date(2026, 12, 4))

        # first_day_of_week = 6 (Sunday): 2026-11-29 .. 2026-12-05 -> 20+30+25+35 = 110m = 6600s
        self.user.settings.first_day_of_week = 6
        self.user.settings.save()
        sun_res = TimeTrackingService.get_weekly_analytics(self.user, reference_date=ref)
        self.assertEqual(sun_res['start_date'], date(2026, 11, 29))
        self.assertEqual(sun_res['end_date'], date(2026, 12, 5))
        self.assertEqual(sun_res['net_total_seconds'], 110 * 60)
        self.assertEqual(sun_res['daily_breakdown'][0]['date'], date(2026, 11, 29))
        self.assertEqual(sun_res['daily_breakdown'][-1]['date'], date(2026, 12, 5))

    def test_weekly_analytics_year_transition_boundaries(self):
        TimeTrackingService.create_manual_entry(self.user, task=self.task, entry_date=date(2026, 12, 27), duration_minutes=15)  # Sun
        TimeTrackingService.create_manual_entry(self.user, task=self.task, entry_date=date(2026, 12, 28), duration_minutes=20)  # Mon
        TimeTrackingService.create_manual_entry(self.user, task=self.task, entry_date=date(2027, 1, 2), duration_minutes=25)    # Sat
        TimeTrackingService.create_manual_entry(self.user, task=self.task, entry_date=date(2027, 1, 3), duration_minutes=30)    # Sun

        ref = date(2026, 12, 31)  # Thursday
        self.user.settings.first_day_of_week = 0
        self.user.settings.save()
        res_mon = TimeTrackingService.get_weekly_analytics(self.user, reference_date=ref)
        self.assertEqual(res_mon['start_date'], date(2026, 12, 28))
        self.assertEqual(res_mon['end_date'], date(2027, 1, 3))
        self.assertEqual(res_mon['net_total_seconds'], (20 + 25 + 30) * 60)

        self.user.settings.first_day_of_week = 6
        self.user.settings.save()
        res_sun = TimeTrackingService.get_weekly_analytics(self.user, reference_date=ref)
        self.assertEqual(res_sun['start_date'], date(2026, 12, 27))
        self.assertEqual(res_sun['end_date'], date(2027, 1, 2))
        self.assertEqual(res_sun['net_total_seconds'], (15 + 20 + 25) * 60)

    def test_weekly_analytics_uses_user_timezone_when_reference_date_omitted(self):
        # 2026-11-29 19:00 UTC is 2026-11-30 00:30 IST (Monday, not Sunday!)
        ist_monday_in_utc = datetime(2026, 11, 29, 19, 0, tzinfo=UTC)
        self.user.settings.first_day_of_week = 0
        self.user.settings.timezone = 'Asia/Kolkata'
        self.user.settings.save()

        with patch('django.utils.timezone.now', return_value=ist_monday_in_utc):
            res = TimeTrackingService.get_weekly_analytics(self.user)

        self.assertEqual(res['start_date'], date(2026, 11, 30))
        self.assertEqual(res['end_date'], date(2026, 12, 6))

    def test_weekly_analytics_empty_period_and_timer_plus_manual_regression(self):
        empty = TimeTrackingService.get_weekly_analytics(self.user, reference_date=date(2026, 8, 12))
        self.assertEqual(empty['net_total_seconds'], 0)
        self.assertEqual(empty['entry_count'], 0)
        self.assertEqual(len(empty['daily_breakdown']), 7)

        # Combine stopped timer (45m on 2026-11-30 IST) + manual entry (30m on 2026-12-03)
        self.user.settings.first_day_of_week = 0
        self.user.settings.save()
        t_start = datetime(2026, 11, 30, 4, 30, tzinfo=UTC)  # 10:00 IST
        t_stop = datetime(2026, 11, 30, 5, 15, tzinfo=UTC)   # 10:45 IST (45m)
        session = TimeTrackingService.start_timer(self.user, task=self.task, reference_now=t_start)
        TimeTrackingService.stop_timer(self.user, session, reference_now=t_stop)
        TimeTrackingService.create_manual_entry(self.user, task=self.subtask, entry_date=date(2026, 12, 3), duration_minutes=30)

        weekly = TimeTrackingService.get_weekly_analytics(self.user, reference_date=date(2026, 12, 2))
        self.assertEqual(weekly['start_date'], date(2026, 11, 30))
        self.assertEqual(weekly['end_date'], date(2026, 12, 6))
        self.assertEqual(weekly['net_total_seconds'], (45 + 30) * 60)
        self.assertEqual(weekly['entry_count'], 2)

        self.client.force_login(self.user)
        resp = self.client.get(reverse('time_tracking:analytics'), {'period': 'week', 'date': '2026-12-02'})
        self.assertEqual(resp.status_code, 200)
