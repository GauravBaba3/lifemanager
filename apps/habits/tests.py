import datetime
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo
from django.test import TestCase, Client
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.urls import reverse
from django.utils import timezone

from apps.common.models import RecycleBinItem, ActivityLog, Tag
from apps.common.services import RecycleBinService, search_registry
from .models import Habit, HabitScheduleRule, HabitLog, HabitRescheduleLog
from .services import HabitService, get_user_today

User = get_user_model()


class HabitsBaseTestCase(TestCase):
    def setUp(self):
        self.user1 = User.objects.create_user(
            email='alice@habits.test',
            username='alice_h',
            password='Password123!'
        )
        self.user2 = User.objects.create_user(
            email='bob@habits.test',
            username='bob_h',
            password='Password123!'
        )
        self.client1 = Client()
        self.client1.force_login(self.user1)
        self.client2 = Client()
        self.client2.force_login(self.user2)


class HabitScheduleAndFrequencyTests(HabitsBaseTestCase):
    def test_daily_habit_scheduled_every_day(self):
        h = HabitService.create_habit(
            self.user1, 'Drink Water', frequency='DAILY',
            start_date=datetime.date(2026, 11, 1)
        )
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 10, 31)))
        for day in range(1, 10):
            self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, day)))

    def test_weekly_habit_scheduled_only_on_selected_weekdays(self):
        # Mon (0), Wed (2), Fri (4)
        h = HabitService.create_habit(
            self.user1, 'Gym Workout', frequency='WEEKLY',
            weekdays=[0, 2, 4],
            start_date=datetime.date(2026, 11, 2)  # Monday
        )
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 2)))   # Mon
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 3)))  # Tue
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 4)))   # Wed
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 5)))  # Thu
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 6)))   # Fri
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 7)))  # Sat

    def test_custom_frequency_multi_weekdays_and_extensible_interval(self):
        # Custom every 3 days pattern
        h = HabitService.create_habit(
            self.user1, 'Deep Clean', frequency='CUSTOM',
            schedule_config={'interval_days': 3},
            start_date=datetime.date(2026, 11, 1)
        )
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 1)))
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 2)))
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 3)))
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 4)))

    def test_effective_date_schedule_edit_preserves_history(self):
        # Created DAILY starting Nov 1
        h = HabitService.create_habit(
            self.user1, 'Journal', frequency='DAILY',
            start_date=datetime.date(2026, 11, 1)
        )
        # Complete Nov 1, Nov 2, Nov 3 (Sunday, Monday, Tuesday)
        HabitService.complete_habit(self.user1, h, target_date=datetime.date(2026, 11, 1))
        HabitService.complete_habit(self.user1, h, target_date=datetime.date(2026, 11, 2))
        HabitService.complete_habit(self.user1, h, target_date=datetime.date(2026, 11, 3))

        # Edit schedule effective Nov 4 to WEEKLY Mon/Fri only [0, 4]
        HabitService.update_habit(
            self.user1, h,
            {'frequency': 'WEEKLY', 'weekdays': [0, 4]},
            effective_date=datetime.date(2026, 11, 4)
        )

        # Prior Tuesday Nov 3 MUST still count as scheduled under historical rule!
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 3)))
        # After Nov 4: Wednesday Nov 4 is NOT Mon/Fri, so unscheduled!
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 4)))
        # Friday Nov 6 IS scheduled!
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 6)))
        # Verify both rules exist
        self.assertEqual(h.schedule_rules.count(), 2)
        # Historical logs untouched
        self.assertEqual(HabitLog.objects.filter(habit=h, status='COMPLETED').count(), 3)


class HabitExecutionStatusAndTimezoneTests(HabitsBaseTestCase):
    def test_manual_completion_and_unscheduled_rejection(self):
        # Weekly Monday (0) only
        h = HabitService.create_habit(
            self.user1, 'Weekly Review', frequency='WEEKLY',
            weekdays=[0], start_date=datetime.date(2026, 11, 2)
        )
        # Tuesday Nov 3 is unscheduled -> must reject
        with self.assertRaises(ValidationError):
            HabitService.complete_habit(self.user1, h, target_date=datetime.date(2026, 11, 3))

        # Monday Nov 2 succeeds
        log = HabitService.complete_habit(
            self.user1, h, target_date=datetime.date(2026, 11, 2), notes='Done cleanly'
        )
        self.assertEqual(log.status, 'COMPLETED')
        self.assertIsNotNone(log.completed_at)
        self.assertEqual(log.completion_notes, 'Done cleanly')

    def test_duplicate_completion_prevention(self):
        h = HabitService.create_habit(
            self.user1, 'Read Books', frequency='DAILY',
            start_date=datetime.date(2026, 11, 1)
        )
        d = datetime.date(2026, 11, 5)
        HabitService.complete_habit(self.user1, h, target_date=d)

        # Second call rejected with ValidationError
        with self.assertRaises(ValidationError):
            HabitService.complete_habit(self.user1, h, target_date=d)
        self.assertEqual(HabitLog.objects.filter(habit=h, date=d).count(), 1)

        # DB UniqueConstraint also enforces uniqueness directly
        with self.assertRaises(IntegrityError):
            HabitLog.objects.create(user=self.user1, habit=h, date=d, status='COMPLETED')

    def test_undo_completion_pending_vs_missed_by_timezone_day(self):
        self.user1.settings.timezone = 'UTC'
        self.user1.settings.save()
        ref_now = timezone.make_aware(datetime.datetime(2026, 11, 10, 12, 0), ZoneInfo('UTC'))
        today_utc = get_user_today(self.user1, reference_now=ref_now)
        yesterday_utc = today_utc - datetime.timedelta(days=1)

        h = HabitService.create_habit(
            self.user1, 'Meditate', frequency='DAILY',
            start_date=yesterday_utc
        )
        HabitService.complete_habit(self.user1, h, target_date=today_utc, reference_now=ref_now)
        HabitService.complete_habit(self.user1, h, target_date=yesterday_utc, reference_now=ref_now)

        # Undo today -> reverts to PENDING (day is still active)
        log_today = HabitService.undo_completion(self.user1, h, target_date=today_utc, reference_now=ref_now)
        self.assertEqual(log_today.status, 'PENDING')

        # Undo past day -> reverts to MISSED (applicable day has ended)
        log_past = HabitService.undo_completion(self.user1, h, target_date=yesterday_utc, reference_now=ref_now)
        self.assertEqual(log_past.status, 'MISSED')

    def test_skip_reason_and_restore_from_skip(self):
        ref_now = timezone.make_aware(datetime.datetime(2026, 11, 10, 10, 0), ZoneInfo('Asia/Kolkata'))
        today = get_user_today(self.user1, reference_now=ref_now)
        h = HabitService.create_habit(self.user1, 'Running', frequency='DAILY', start_date=today)

        skip_log = HabitService.skip_habit(
            self.user1, h, target_date=today, reason='Heavy rain outside', reference_now=ref_now
        )
        self.assertEqual(skip_log.status, 'SKIPPED')
        self.assertEqual(skip_log.skip_reason, 'Heavy rain outside')
        self.assertIsNotNone(skip_log.skipped_at)

        restored_log = HabitService.restore_from_skip(self.user1, h, target_date=today, reference_now=ref_now)
        self.assertEqual(restored_log.status, 'PENDING')
        self.assertIsNone(restored_log.skipped_at)
        self.assertEqual(restored_log.skip_reason, '')

    def test_user_timezone_boundaries_and_no_premature_missed(self):
        # 2026-11-10 20:00 UTC:
        # In Asia/Kolkata (UTC+5:30): 2026-11-11 01:30 (Nov 11 has started!)
        # In America/Los_Angeles (UTC-8): 2026-11-10 12:00 (Still Nov 10!)
        now_utc = timezone.make_aware(datetime.datetime(2026, 11, 10, 20, 0), ZoneInfo('UTC'))

        self.user1.settings.timezone = 'Asia/Kolkata'
        self.user1.settings.save()
        self.user2.settings.timezone = 'America/Los_Angeles'
        self.user2.settings.save()

        self.assertEqual(get_user_today(self.user1, now_utc), datetime.date(2026, 11, 11))
        self.assertEqual(get_user_today(self.user2, now_utc), datetime.date(2026, 11, 10))

        h2 = HabitService.create_habit(
            self.user2, 'Evening Stretch', frequency='DAILY',
            start_date=datetime.date(2026, 11, 10)
        )
        # In Los Angeles, Nov 10 is still active -> cannot mark Nov 10 missed prematurely!
        with self.assertRaises(ValidationError):
            HabitService.mark_missed(self.user2, h2, datetime.date(2026, 11, 10), reference_now=now_utc)

        # sync_missed_occurrences must NOT mark Nov 10 missed for user2
        HabitService.sync_missed_occurrences(self.user2, habit=h2, reference_now=now_utc)
        self.assertFalse(HabitLog.objects.filter(habit=h2, date=datetime.date(2026, 11, 10), status='MISSED').exists())

        # Same timestamp in Kolkata: Nov 10 has ended -> Nov 10 IS past for user1
        h1 = HabitService.create_habit(
            self.user1, 'Night Reading', frequency='DAILY',
            start_date=datetime.date(2026, 11, 10)
        )
        HabitService.sync_missed_occurrences(self.user1, habit=h1, reference_now=now_utc)
        self.assertTrue(HabitLog.objects.filter(habit=h1, date=datetime.date(2026, 11, 10), status='MISSED').exists())


class HabitStreakAndAnalyticsTests(HabitsBaseTestCase):
    def test_streaks_respect_scheduled_days_and_skipped_freeze(self):
        # Mon (0), Wed (2), Fri (4) habit starting Mon Nov 2
        # Ref today: Mon Nov 16 12:00 UTC
        self.user1.settings.timezone = 'UTC'
        self.user1.settings.save()
        ref_now = timezone.make_aware(datetime.datetime(2026, 11, 16, 12, 0), ZoneInfo('UTC'))

        h = HabitService.create_habit(
            self.user1, 'Strength Training', frequency='WEEKLY',
            weekdays=[0, 2, 4], start_date=datetime.date(2026, 11, 2)
        )
        # Week 1: Mon Nov 2 (Done=1), Wed Nov 4 (Done=2), Fri Nov 6 (Done=3)
        HabitService.complete_habit(self.user1, h, datetime.date(2026, 11, 2), reference_now=ref_now)
        HabitService.complete_habit(self.user1, h, datetime.date(2026, 11, 4), reference_now=ref_now)
        HabitService.complete_habit(self.user1, h, datetime.date(2026, 11, 6), reference_now=ref_now)
        # Note: Tue Nov 3 & Thu Nov 5 & Weekend are unscheduled -> DO NOT break streak!

        # Week 2: Mon Nov 9 (Missed -> resets to 0!)
        # Wed Nov 11 (Done -> 1), Fri Nov 13 (Skipped -> preserved at 1, not inflated to 2!)
        HabitService.complete_habit(self.user1, h, datetime.date(2026, 11, 11), reference_now=ref_now)
        HabitService.skip_habit(self.user1, h, datetime.date(2026, 11, 13), reason='Rest', reference_now=ref_now)
        # Today Mon Nov 16 is still PENDING (active day, does not reset streak)

        streaks = HabitService.calculate_streaks(h, self.user1, reference_now=ref_now)
        self.assertEqual(streaks['longest_streak'], 3)
        self.assertEqual(streaks['current_streak'], 1)

        # Now complete Today Mon Nov 16 -> current_streak increments from 1 to 2!
        HabitService.complete_habit(self.user1, h, datetime.date(2026, 11, 16), reference_now=ref_now)
        streaks_after = HabitService.calculate_streaks(h, self.user1, reference_now=ref_now)
        self.assertEqual(streaks_after['current_streak'], 2)

    def test_analytics_formulas_do_not_inflate_skipped_as_completed(self):
        self.user1.settings.timezone = 'UTC'
        self.user1.settings.save()
        ref_now = timezone.make_aware(datetime.datetime(2026, 11, 10, 14, 0), ZoneInfo('UTC'))

        # Daily habit from Nov 1..Nov 10 (10 days elapsed by end of Nov 10 if today acted or Nov 1..Nov 9 = 9 days)
        h = HabitService.create_habit(
            self.user1, 'Spanish Practice', frequency='DAILY',
            start_date=datetime.date(2026, 11, 1)
        )
        # 5 Completed (Nov 1-5), 3 Skipped (Nov 6-8), 1 Missed (Nov 9), Today Nov 10 Done (6 Completed)
        for day in [1, 2, 3, 4, 5, 10]:
            HabitService.complete_habit(self.user1, h, datetime.date(2026, 11, day), reference_now=ref_now)
        for day in [6, 7, 8]:
            HabitService.skip_habit(self.user1, h, datetime.date(2026, 11, day), reason='Trip', reference_now=ref_now)

        monthly = HabitService.get_monthly_summary(h, self.user1, year=2026, month=11, reference_now=ref_now)
        self.assertEqual(monthly['completed_count'], 6)
        self.assertEqual(monthly['skipped_count'], 3)
        self.assertEqual(monthly['missed_count'], 1)
        self.assertEqual(monthly['evaluated_count'], 10)
        # Strict 6/10 = 60.0% (NOT 9/10 = 90.0%)
        self.assertEqual(monthly['completion_percentage'], 60.0)


class HabitRecycleBinHistoryAndCategoryTests(HabitsBaseTestCase):
    def test_soft_delete_and_restore_preserves_logs_without_duplicates(self):
        h = HabitService.create_habit(
            self.user1, 'Cold Shower', frequency='DAILY',
            start_date=datetime.date(2026, 11, 1)
        )
        HabitService.complete_habit(self.user1, h, datetime.date(2026, 11, 1))
        HabitService.skip_habit(self.user1, h, datetime.date(2026, 11, 2), reason='Cold')

        bin_item = HabitService.delete_habit(self.user1, h)
        self.assertIsNotNone(RecycleBinItem.objects.filter(pk=bin_item.pk, module_name='habits').first())

        # Habit is hidden from default manager, logs still exist safely
        self.assertFalse(Habit.objects.filter(pk=h.pk).exists())
        self.assertEqual(HabitLog.objects.filter(original_habit_id=h.pk).count(), 2)

        # Restore habit
        restored = HabitService.restore_habit(self.user1, bin_item)
        self.assertEqual(restored.pk, h.pk)
        self.assertFalse(restored.is_deleted)
        self.assertEqual(HabitLog.objects.filter(habit=restored).count(), 2)

    def test_permanent_deletion_preserves_historical_logs_and_snapshots(self):
        tag = Tag.objects.create(user=self.user1, name='Fitness', color='#EF4444')
        h = HabitService.create_habit(
            self.user1, '10k Steps', tags=[tag], frequency='WEEKLY',
            weekdays=[0, 2, 4], start_date=datetime.date(2026, 11, 2)
        )
        HabitService.complete_habit(self.user1, h, datetime.date(2026, 11, 2))
        HabitService.skip_habit(self.user1, h, datetime.date(2026, 11, 4), reason='Rest')
        HabitService.mark_missed(
            self.user1, h, datetime.date(2026, 11, 6),
            reference_now=timezone.make_aware(datetime.datetime(2026, 11, 10, 12, 0), ZoneInfo('UTC'))
        )

        bin_item = HabitService.delete_habit(self.user1, h)
        # Permanently purge the habit
        RecycleBinService.permanent_delete(bin_item, self.user1)

        self.assertFalse(Habit.all_objects.filter(pk=h.pk).exists())
        # Historical logs MUST survive with snapshots!
        logs = HabitLog.objects.filter(user=self.user1, original_habit_id=h.pk).order_by('date')
        self.assertEqual(logs.count(), 3)
        self.assertEqual([l.status for l in logs], ['COMPLETED', 'SKIPPED', 'MISSED'])
        for l in logs:
            self.assertIsNone(l.habit)
            self.assertEqual(l.habit_title_snapshot, '10k Steps')
            self.assertEqual(l.category_name_snapshot, 'Fitness')
            self.assertEqual(l.frequency_snapshot, 'WEEKLY')
            self.assertEqual(l.weekdays_snapshot, [0, 2, 4])

    def test_tag_deletion_preserves_habit_and_log_snapshots(self):
        tag = Tag.objects.create(user=self.user1, name='Mindfulness', color='#10B981')
        h = HabitService.create_habit(self.user1, 'Breathing', tags=[tag], start_date=datetime.date(2026, 11, 1))
        log = HabitService.complete_habit(self.user1, h, datetime.date(2026, 11, 1))

        RecycleBinService.soft_delete(tag, self.user1, module_name='habits', record_title=tag.name)
        h.refresh_from_db()
        log.refresh_from_db()

        self.assertEqual(h.active_tags, [])
        self.assertEqual(h.category_name_snapshot, 'Mindfulness')
        self.assertEqual(log.category_name_snapshot, 'Mindfulness')
        self.assertFalse(h.is_deleted)

    def test_activity_log_coverage_and_privacy_policy(self):
        tag = Tag.objects.create(user=self.user1, name='Wellness')
        h = HabitService.create_habit(self.user1, 'Yoga', tags=[tag], start_date=datetime.date(2026, 11, 1))
        self.assertTrue(ActivityLog.objects.filter(user=self.user1, record_id=h.id, action='CREATE').exists())

        HabitService.update_habit(self.user1, h, {'title': 'Morning Yoga', 'frequency': 'WEEKLY', 'weekdays': [0, 4]}, effective_date=datetime.date(2026, 11, 2))
        upd_log = ActivityLog.objects.filter(user=self.user1, record_id=h.id, action='UPDATE').first()
        self.assertIsNotNone(upd_log)
        self.assertEqual(upd_log.changes['frequency']['old'], 'DAILY')
        self.assertEqual(upd_log.changes['frequency']['new'], 'WEEKLY')

        # Complete with private notes -> private note text must NOT appear in ActivityLog
        HabitService.complete_habit(self.user1, h, datetime.date(2026, 11, 1), notes='Private therapy diary note')
        comp_log = ActivityLog.objects.filter(user=self.user1, record_id=h.id, action='STATUS_CHANGE', changes__status__new='COMPLETED').first()
        self.assertIsNotNone(comp_log)
        self.assertNotIn('Private therapy diary note', str(comp_log.changes))
        self.assertTrue(comp_log.changes.get('has_notes'))

        HabitService.archive_habit(self.user1, h)
        self.assertTrue(ActivityLog.objects.filter(user=self.user1, record_id=h.id, action='STATUS_CHANGE', changes__is_archived__new=True).exists())


class HabitViewsSearchAndIsolationTests(HabitsBaseTestCase):
    def test_views_search_filter_and_cross_user_isolation(self):
        tag = Tag.objects.create(user=self.user1, name='Coding')
        h = HabitService.create_habit(self.user1, 'Algorithm Practice', tags=[tag], start_date=datetime.date(2026, 11, 1))

        # Alice can view list, analytics tab, legacy analytics redirect, detail; retired category URLs return 404
        self.assertEqual(self.client1.get('/habits/').status_code, 200)
        self.assertEqual(self.client1.get('/habits/?tab=analytics').status_code, 200)
        self.assertEqual(self.client1.get('/habits/analytics/', follow=True).status_code, 200)
        self.assertEqual(self.client1.get(f'/habits/{h.id}/').status_code, 200)
        self.assertEqual(self.client1.get('/habits/categories/').status_code, 404)

        # SearchRegistry returns habit for Alice with correct links, isolated from Bob
        res_alice = search_registry.search(self.user1, 'Algorithm')
        self.assertTrue(any(r['title'] == 'Algorithm Practice' and str(h.id) in r['url'] for r in res_alice))

        res_bob = search_registry.search(self.user2, 'Algorithm')
        self.assertEqual(len(res_bob), 0)

        # Bob IDOR attempts -> 404
        self.assertEqual(self.client2.get(f'/habits/{h.id}/').status_code, 404)
        self.assertEqual(self.client2.post(f'/habits/{h.id}/complete/').status_code, 404)
        self.assertEqual(self.client2.post(f'/habits/{h.id}/delete/').status_code, 404)

    def test_habit_crud_complete_skip_archive_and_area_tag_filtering(self):
        # 1. Create Habit with inline new Area/Tag via view
        today = get_user_today(self.user1)
        create_resp = self.client1.post('/habits/create/', {
            'title': 'Daily Writing',
            'description': 'Write 500 words',
            'new_tags': 'Peak Productivity',
            'frequency': 'DAILY',
            'start_date': today.isoformat(),
        })
        self.assertEqual(create_resp.status_code, 302)
        h = Habit.objects.get(user=self.user1, title='Daily Writing')
        tag = Tag.objects.get(user=self.user1, name='Peak Productivity')
        self.assertIn(tag, h.active_tags)

        # 2. Filter & search & sort on Habit list view by ?tag=
        list_resp = self.client1.get(f'/habits/?q=Writing&frequency=DAILY&tag={tag.id}&sort=-streak')
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, 'Daily Writing')

        # 3. Complete -> Undo -> Skip -> Restore Skip -> Archive via views
        self.client1.post(f'/habits/{h.id}/complete/', {'date': today.isoformat(), 'notes': 'Great flow'})
        self.assertEqual(HabitLog.objects.get(habit=h, date=today).status, 'COMPLETED')

        self.client1.post(f'/habits/{h.id}/undo-complete/', {'date': today.isoformat()})
        self.assertEqual(HabitLog.objects.get(habit=h, date=today).status, 'PENDING')

        self.client1.post(f'/habits/{h.id}/skip/', {'date': today.isoformat(), 'reason': 'Break'})
        self.assertEqual(HabitLog.objects.get(habit=h, date=today).status, 'SKIPPED')

        self.client1.post(f'/habits/{h.id}/restore-skip/', {'date': today.isoformat()})
        self.assertEqual(HabitLog.objects.get(habit=h, date=today).status, 'PENDING')

        self.client1.post(f'/habits/{h.id}/archive/')
        h.refresh_from_db()
        self.assertTrue(h.is_archived)

        # 4. Delete habit -> Recycle Bin UI Restore -> Clean recovery
        self.client1.post(f'/habits/{h.id}/delete/')
        bin_item = RecycleBinItem.objects.get(user=self.user1, record_id=h.id)
        self.client1.post(f'/common/recycle-bin/{bin_item.id}/restore/')
        h.refresh_from_db()
        self.assertFalse(h.is_deleted)


class HabitRescheduleAnchorAndSyncRegressionTests(HabitsBaseTestCase):
    def test_individual_habit_rescheduling_single_obligation_and_history(self):
        self.user1.settings.timezone = 'UTC'
        self.user1.settings.save()
        ref_now = timezone.make_aware(datetime.datetime(2026, 11, 15, 14, 0), ZoneInfo('UTC'))

        # Mon (0), Wed (2), Fri (4) weekly habit starting Mon Nov 2, 2026
        h = HabitService.create_habit(
            self.user1, 'Gym Session', frequency='WEEKLY',
            weekdays=[0, 2, 4], start_date=datetime.date(2026, 11, 2)
        )
        # Week 1: Mon Nov 2, Wed Nov 4, Fri Nov 6 completed
        for d in (datetime.date(2026, 11, 2), datetime.date(2026, 11, 4), datetime.date(2026, 11, 6)):
            HabitService.complete_habit(self.user1, h, target_date=d, reference_now=ref_now)

        # Week 2: Complete Mon Nov 9, Reschedule Wed Nov 11 -> Thu Nov 12, Complete Thu Nov 12 & Fri Nov 13
        HabitService.complete_habit(self.user1, h, target_date=datetime.date(2026, 11, 9), reference_now=ref_now)
        dest_log, rlog = HabitService.reschedule_occurrence(
            self.user1, h,
            original_date=datetime.date(2026, 11, 11),
            new_date=datetime.date(2026, 11, 12),
            reason='Evening client workshop',
            reference_now=ref_now,
        )

        self.assertEqual(dest_log.status, 'PENDING')
        self.assertEqual(dest_log.rescheduled_from_date, datetime.date(2026, 11, 11))
        self.assertEqual(rlog.original_date, datetime.date(2026, 11, 11))
        self.assertEqual(rlog.rescheduled_to_date, datetime.date(2026, 11, 12))
        self.assertEqual(rlog.reason, 'Evening client workshop')
        self.assertIsNotNone(rlog.rescheduled_at)
        self.assertEqual(rlog.original_frequency, 'WEEKLY')
        self.assertEqual(rlog.original_weekdays, [0, 2, 4])
        self.assertEqual(rlog.original_schedule_snapshot['frequency'], 'WEEKLY')

        # Original date Nov 11 is vacated (RESCHEDULED -> cannot be completed or skipped)
        orig_log = HabitLog.objects.get(habit=h, date=datetime.date(2026, 11, 11))
        self.assertEqual(orig_log.status, 'RESCHEDULED')
        self.assertEqual(orig_log.rescheduled_to_date, datetime.date(2026, 11, 12))
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 11)))
        with self.assertRaises(ValidationError):
            HabitService.complete_habit(self.user1, h, target_date=datetime.date(2026, 11, 11), reference_now=ref_now)
        with self.assertRaises(ValidationError):
            HabitService.skip_habit(self.user1, h, target_date=datetime.date(2026, 11, 11), reference_now=ref_now)

        # Target date Nov 12 IS scheduled & can be completed; recurring MWF rule stays intact for next week
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 12)))
        HabitService.complete_habit(self.user1, h, target_date=datetime.date(2026, 11, 12), reference_now=ref_now)
        HabitService.complete_habit(self.user1, h, target_date=datetime.date(2026, 11, 13), reference_now=ref_now)
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 18)))   # Next Wed
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 19)))  # Next Thu stays unscheduled

        # Original + Rescheduled count strictly as ONE obligation (6 total, 6 completed -> 100%, streak=6)
        stats = HabitService.get_habit_analytics(h, self.user1, reference_now=ref_now)
        self.assertEqual(stats['scheduled_count'], 6)
        self.assertEqual(stats['evaluated_count'], 6)
        self.assertEqual(stats['completed_count'], 6)
        self.assertEqual(stats['missed_count'], 0)
        self.assertEqual(stats['rescheduled_count'], 1)
        self.assertEqual(stats['completion_percentage'], 100.0)
        self.assertEqual(stats['current_streak'], 6)
        self.assertEqual(stats['longest_streak'], 6)

        # ActivityLogger recorded event cleanly without leaking private reason plaintext
        act_log = ActivityLog.objects.filter(
            user=self.user1, module_name='habits', record_id=h.id, action='STATUS_CHANGE'
        ).order_by('-timestamp').first()
        self.assertIsNotNone(act_log)
        self.assertIn('Evening client workshop', HabitRescheduleLog.objects.first().reason)
        self.assertNotIn('Evening client workshop', str(act_log.changes))

        # Permanent habit deletion preserves HabitRescheduleLog snapshots cleanly
        habit_id = h.id
        h.hard_delete()
        persisted_rlog = HabitRescheduleLog.objects.get(pk=rlog.pk)
        self.assertIsNone(persisted_rlog.habit)
        self.assertEqual(persisted_rlog.original_habit_id, habit_id)
        self.assertEqual(persisted_rlog.habit_title_snapshot, 'Gym Session')
        self.assertEqual(persisted_rlog.reason, 'Evening client workshop')

    def test_habit_reschedule_validation_chaining_and_view_endpoint(self):
        today = get_user_today(self.user1)
        # Pick start on a known Monday (2026-11-02) with future dates allowed by keeping end_date=None
        start = datetime.date(2026, 11, 2)
        h = HabitService.create_habit(
            self.user1, 'Therapy Walk', frequency='WEEKLY',
            weekdays=[0, 4], start_date=start  # Mon & Fri
        )

        # Cannot reschedule to same date or existing scheduled date (Fri Nov 6) or before start_date
        with self.assertRaises(ValidationError):
            HabitService.reschedule_occurrence(self.user1, h, datetime.date(2026, 11, 2), datetime.date(2026, 11, 2))
        with self.assertRaises(ValidationError):
            HabitService.reschedule_occurrence(self.user1, h, datetime.date(2026, 11, 2), datetime.date(2026, 11, 6))
        with self.assertRaises(ValidationError):
            HabitService.reschedule_occurrence(self.user1, h, datetime.date(2026, 11, 2), datetime.date(2026, 11, 1))

        # Chain reschedule: Mon Nov 2 -> Tue Nov 3 -> Wed Nov 4
        HabitService.reschedule_occurrence(self.user1, h, datetime.date(2026, 11, 2), datetime.date(2026, 11, 3), reason='Hop 1')
        HabitService.reschedule_occurrence(self.user1, h, datetime.date(2026, 11, 3), datetime.date(2026, 11, 4), reason='Hop 2')

        self.assertEqual(HabitRescheduleLog.objects.filter(habit=h).count(), 2)
        self.assertEqual(HabitRescheduleLog.objects.filter(habit=h, is_active=True).count(), 1)
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 2)))
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 3)))
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 4)))

        # Test HTTP POST view endpoint & cross-user isolation
        self.assertEqual(
            self.client2.post(f'/habits/{h.id}/reschedule/', {'date': '2026-11-06', 'new_date': '2026-11-07'}).status_code,
            404
        )
        resp = self.client1.post(f'/habits/{h.id}/reschedule/', {
            'date': '2026-11-06',
            'new_date': '2026-11-07',
            'reason': 'Weekend hike'
        })
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 7)))
        detail_resp = self.client1.get(f'/habits/{h.id}/?date=2026-11-07')
        self.assertContains(detail_resp, 'Rescheduling History')
        self.assertContains(detail_resp, 'Weekend hike')

    def test_custom_interval_effective_date_anchoring_mid_cycle(self):
        # Habit starts Nov 1 every 2 days: Nov 1, 3, 5, 7, 9, 11...
        h = HabitService.create_habit(
            self.user1, 'Interval Cardio', frequency='CUSTOM',
            schedule_config={'interval_days': 2},
            start_date=datetime.date(2026, 11, 1)
        )
        for d in (1, 3, 5, 7):
            HabitService.complete_habit(self.user1, h, datetime.date(2026, 11, d))

        # Mid-cycle edit effective Nov 8 (between Nov 7 and Nov 9): change interval 2 -> 3 days
        HabitService.update_habit(
            self.user1, h,
            {'frequency': 'CUSTOM', 'weekdays': [], 'schedule_config': {'interval_days': 3}},
            effective_date=datetime.date(2026, 11, 8)
        )

        rules = list(h.schedule_rules.order_by('effective_from'))
        self.assertEqual(len(rules), 2)
        r1, r2 = rules[0], rules[1]
        self.assertEqual((r1.effective_from, r1.effective_to, r1.anchor_date), (datetime.date(2026, 11, 1), datetime.date(2026, 11, 7), datetime.date(2026, 11, 1)))
        self.assertEqual((r2.effective_from, r2.effective_to, r2.anchor_date), (datetime.date(2026, 11, 8), None, datetime.date(2026, 11, 8)))

        # Historical rule preserved intact (< Nov 8)
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 1)))
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 2)))
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 7)))

        # New rule anchored strictly at Nov 8 every 3 days -> Nov 8, Nov 11, Nov 14 (NOT Nov 9/10)
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 8)))
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 9)))
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 10)))
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 11)))
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 14)))

        # Verify web form edit also properly branches custom interval rules (catching ModelForm in-memory mutation)
        self.client1.post(f'/habits/{h.id}/edit/', {
            'title': 'Interval Cardio',
            'frequency': 'CUSTOM',
            'interval_days': 4,
            'start_date': '2026-11-01',
            'effective_date': '2026-11-15',
        })
        r3 = h.schedule_rules.order_by('-effective_from').first()
        self.assertEqual(r3.effective_from, datetime.date(2026, 11, 15))
        self.assertEqual(r3.anchor_date, datetime.date(2026, 11, 15))
        self.assertEqual(r3.custom_pattern.get('interval_days'), 4)
        self.assertTrue(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 19)))
        self.assertFalse(HabitService.is_scheduled_on_date(h, datetime.date(2026, 11, 17)))

    def test_multi_day_inactivity_missed_sync_on_view_load_and_idempotency(self):
        today = get_user_today(self.user1)
        start_5_ago = today - datetime.timedelta(days=5)

        h_daily = HabitService.create_habit(
            self.user1, 'Hydration', frequency='DAILY',
            start_date=start_5_ago
        )
        # Single-weekday weekly habit so at least 4 of the past 5 days are strictly unscheduled!
        target_wd = (today - datetime.timedelta(days=3)).weekday()
        h_weekly = HabitService.create_habit(
            self.user1, 'Weekly Audit', frequency='WEEKLY',
            weekdays=[target_wd], start_date=start_5_ago
        )

        # Complete day -5, skip day -4 on Daily; leave -3, -2, -1 & today untouched
        HabitService.complete_habit(self.user1, h_daily, target_date=start_5_ago)
        HabitService.skip_habit(self.user1, h_daily, target_date=today - datetime.timedelta(days=4), reason='Away')

        # Simulate user returning after inactivity and visiting /habits/
        resp = self.client1.get('/habits/')
        self.assertEqual(resp.status_code, 200)

        # Previous elapsed scheduled unfinished days (-3, -2, -1) materialized as MISSED
        for d_off in (3, 2, 1):
            d = today - datetime.timedelta(days=d_off)
            self.assertEqual(HabitLog.objects.get(habit=h_daily, date=d).status, 'MISSED')

        # Completed and skipped preserved unchanged; today NOT prematurely missed
        self.assertEqual(HabitLog.objects.get(habit=h_daily, date=start_5_ago).status, 'COMPLETED')
        self.assertEqual(HabitLog.objects.get(habit=h_daily, date=today - datetime.timedelta(days=4)).status, 'SKIPPED')
        self.assertFalse(HabitLog.objects.filter(habit=h_daily, date=today, status='MISSED').exists())
        self.assertEqual(HabitService.get_occurrence_status_for_date(h_daily, today), 'PENDING')

        # Weekly habit: only target_wd (day -3) became MISSED; unscheduled days have NO logs!
        self.assertEqual(HabitLog.objects.get(habit=h_weekly, date=today - datetime.timedelta(days=3)).status, 'MISSED')
        self.assertEqual(HabitLog.objects.filter(habit=h_weekly).count(), 1)

        # Repeated view/service sync creates zero duplicates
        before_count = HabitLog.objects.filter(user=self.user1).count()
        self.client1.get('/habits/')
        self.client1.get(f'/habits/{h_daily.id}/')
        HabitService.sync_missed_occurrences(self.user1)
        self.assertEqual(HabitLog.objects.filter(user=self.user1).count(), before_count)

    def test_unified_habits_workspace_tabs_redirects_and_isolation(self):
        h1 = HabitService.create_habit(self.user1, 'Morning Mobility', frequency='DAILY')
        HabitService.complete_habit(self.user1, h1, target_date=get_user_today(self.user1))
        HabitService.create_habit(self.user2, 'Private User2 Habit', frequency='DAILY')

        for tab in ('list', 'analytics', 'invalid_tab'):
            resp = self.client1.get(reverse('habits:list'), {'tab': tab})
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'class="workspace-tabs"')
            self.assertContains(resp, h1.title)
            self.assertNotContains(resp, 'Private User2 Habit')

        redir = self.client1.get(reverse('habits:analytics'), {'period': '30d'})
        self.assertEqual(redir.status_code, 302)
        parsed = urlparse(redir['Location'])
        self.assertEqual(parsed.path, reverse('habits:list'))
        qs = parse_qs(parsed.query)
        self.assertEqual(qs.get('tab'), ['analytics'])
        self.assertEqual(qs.get('period'), ['30d'])
        self.assertEqual(self.client1.get(reverse('habits:analytics'), {'period': '30d'}, follow=True).status_code, 200)

        for tab in ('list', 'analytics'):
            other_resp = self.client2.get(reverse('habits:list'), {'tab': tab})
            self.assertEqual(other_resp.status_code, 200)
            self.assertNotContains(other_resp, h1.title)



