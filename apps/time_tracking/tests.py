from datetime import date, datetime, time
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase

from apps.common.models import ActivityLog, RecycleBinItem
from apps.common.services import RecycleBinService
from apps.study.models import StudySubject
from apps.tasks.models import Task

from .models import TimeEntry
from .services import TimeTrackingService

User = get_user_model()
UTC = ZoneInfo('UTC')


class TimeTrackingLeanStudySupportTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='tt_owner',
            email='tt_owner@example.com',
            password='Password123!',
        )
        self.other = User.objects.create_user(
            username='tt_other',
            email='tt_other@example.com',
            password='Password123!',
        )
        self.task = Task.objects.create(user=self.user, title='Architecture Review')
        self.subj = StudySubject.objects.create(user=self.user, name='Algorithms')

    def test_manual_entry_crud_validation_midnight_split_and_snapshots(self):
        # 1. Start/end crossing midnight splits accurately across local IST dates
        e_cross = TimeTrackingService.create_manual_entry(
            user=self.user,
            study_subject=self.subj,
            entry_date=date(2026, 11, 25),
            start_time=time(23, 0),
            end_time=time(1, 0),
            crosses_midnight=True,
            notes='SensitivePrivateStudyNote99',
        )
        self.assertEqual(e_cross.duration_seconds, 7200)
        self.assertTrue(e_cross.crosses_midnight)

        nov25 = TimeTrackingService.get_range_analytics(self.user, date(2026, 11, 25), date(2026, 11, 25))
        nov26 = TimeTrackingService.get_range_analytics(self.user, date(2026, 11, 26), date(2026, 11, 26))
        self.assertEqual(nov25['net_total_seconds'], 3600)
        self.assertEqual(nov26['net_total_seconds'], 3600)

        # Privacy: notes never leak into ActivityLog changes
        log = ActivityLog.objects.filter(user=self.user, module_name='time_tracking', record_id=e_cross.pk).first()
        self.assertIsNotNone(log)
        self.assertNotIn('SensitivePrivateStudyNote99', str(log.changes))

        # 2. Invalid inputs rejected
        with self.assertRaises(ValidationError):
            TimeTrackingService.create_manual_entry(
                user=self.user, task=self.task, entry_date=date(2026, 11, 26), duration_minutes=0
            )
        with self.assertRaises(ValidationError):
            TimeTrackingService.create_manual_entry(
                user=self.user, task=self.task, study_subject=self.subj,
                entry_date=date(2026, 11, 26), duration_minutes=30,
            )

        # 3. Update & Soft Delete & Purge snapshot preservation
        TimeTrackingService.update_manual_entry(
            self.user, e_cross, entry_date=date(2026, 11, 26), duration_minutes=45
        )
        e_cross.refresh_from_db()
        self.assertEqual(e_cross.duration_seconds, 2700)

        bin_item = TimeTrackingService.delete_manual_entry(self.user, e_cross)
        self.assertTrue(RecycleBinItem.objects.filter(pk=bin_item.pk, module_name='time_tracking').exists())

        t_entry = TimeTrackingService.create_manual_entry(
            user=self.user, task=self.task, entry_date=date(2026, 11, 26), duration_minutes=30
        )
        self.task.hard_delete()
        t_entry.refresh_from_db()
        self.assertIsNone(t_entry.task)
        self.assertEqual(t_entry.effective_target_title, 'Architecture Review')

    def test_cross_user_isolation_and_weekly_analytics_boundaries(self):
        entry = TimeTrackingService.create_manual_entry(
            user=self.user, study_subject=self.subj, entry_date=date(2026, 12, 2), duration_minutes=60
        )
        with self.assertRaises(PermissionError):
            TimeTrackingService.create_manual_entry(
                user=self.other, study_subject=self.subj, entry_date=date(2026, 12, 2), duration_minutes=30
            )
        with self.assertRaises(PermissionError):
            TimeTrackingService.update_manual_entry(
                self.other, entry, entry_date=date(2026, 12, 2), duration_minutes=90
            )
        with self.assertRaises(PermissionError):
            TimeTrackingService.delete_manual_entry(self.other, entry)

        # Overlap deduplication on same-day timestamps
        TimeTrackingService.create_manual_entry(
            user=self.user, study_subject=self.subj, entry_date=date(2026, 12, 3),
            start_time=time(10, 0), end_time=time(11, 0),
        )
        TimeTrackingService.create_manual_entry(
            user=self.user, study_subject=self.subj, entry_date=date(2026, 12, 3),
            start_time=time(10, 30), end_time=time(11, 30),
        )
        day = TimeTrackingService.get_range_analytics(self.user, date(2026, 12, 3), date(2026, 12, 3))
        self.assertEqual(day['raw_total_seconds'], 7200)
        self.assertEqual(day['net_total_seconds'], 5400)

        # Weekly timezone boundary (2026-11-29 19:00 UTC -> 2026-11-30 00:30 IST)
        self.user.settings.first_day_of_week = 0
        self.user.settings.timezone = 'Asia/Kolkata'
        self.user.settings.save()
        with patch('django.utils.timezone.now', return_value=datetime(2026, 11, 29, 19, 0, tzinfo=UTC)):
            res = TimeTrackingService.get_weekly_analytics(self.user)
        self.assertEqual(res['week_start'], date(2026, 11, 30))
        self.assertEqual(res['week_end'], date(2026, 12, 6))
        self.assertEqual(res['net_total_seconds'], (60 + 90) * 60)
