import datetime
from django.test import TestCase, Client
from django.utils import timezone
from django.urls import reverse
from django.core.exceptions import ValidationError

from django.contrib.auth import get_user_model
from apps.common.models import RecycleBinItem, ActivityLog

User = get_user_model()
from apps.routines.models import (
    ActivityCategory,
    RoutineTemplate,
    RoutineTemplateItem,
    RecurringSchedule,
    ActivityOccurrence,
    OccurrenceOverride,
    ActivitySkipLog,
    ActivityRescheduleLog,
)
from apps.routines.services import RoutineService


class RoutinesBaseTestCase(TestCase):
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

        self.category1 = ActivityCategory.objects.create(
            user=self.user1,
            name='Health & Fitness',
            color='#10B981'
        )


class RecurrenceEngineTests(RoutinesBaseTestCase):
    """
    Tests for recurrence generation, frequency rules, weekday evaluation,
    idempotency, and historical data preservation.
    """

    def test_daily_recurrence_generation(self):
        start_date = datetime.date(2026, 11, 1)
        end_date = datetime.date(2026, 11, 7)
        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Morning Walk',
            start_time=datetime.time(7, 0),
            end_time=datetime.time(7, 30),
            start_date=start_date,
            frequency='DAILY'
        )

        occurrences = RoutineService.generate_occurrences_for_range(self.user1, start_date, end_date)
        self.assertEqual(len(occurrences), 7)
        for i, occ in enumerate(occurrences):
            self.assertEqual(occ.date, start_date + datetime.timedelta(days=i))
            self.assertEqual(occ.title, 'Morning Walk')
            self.assertEqual(occ.status, 'SCHEDULED')
            self.assertEqual(occ.schedule, schedule)

    def test_weekly_recurrence_generation(self):
        # 2026-11-02 is a Monday (weekday=0)
        start_date = datetime.date(2026, 11, 2)
        end_date = datetime.date(2026, 11, 22)  # 3 full weeks
        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Weekly Team Sync',
            start_time=datetime.time(10, 0),
            end_time=datetime.time(11, 0),
            start_date=start_date,
            frequency='WEEKLY',
            weekdays=[0]  # Mondays only
        )

        occurrences = RoutineService.generate_occurrences_for_range(self.user1, start_date, end_date)
        self.assertEqual(len(occurrences), 3)
        self.assertEqual(occurrences[0].date, datetime.date(2026, 11, 2))
        self.assertEqual(occurrences[1].date, datetime.date(2026, 11, 9))
        self.assertEqual(occurrences[2].date, datetime.date(2026, 11, 16))

    def test_custom_weekdays_recurrence_generation(self):
        # Monday (0), Wednesday (2), Friday (4)
        start_date = datetime.date(2026, 11, 2)  # Monday
        end_date = datetime.date(2026, 11, 8)   # Sunday
        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Gym Workout',
            start_time=datetime.time(18, 0),
            end_time=datetime.time(19, 0),
            start_date=start_date,
            frequency='CUSTOM',
            weekdays=[0, 2, 4]
        )

        occurrences = RoutineService.generate_occurrences_for_range(self.user1, start_date, end_date)
        self.assertEqual(len(occurrences), 3)
        dates = [o.date for o in occurrences]
        self.assertEqual(dates, [
            datetime.date(2026, 11, 2),  # Mon
            datetime.date(2026, 11, 4),  # Wed
            datetime.date(2026, 11, 6),  # Fri
        ])

    def test_recurrence_respects_start_date_and_end_date(self):
        start_date = datetime.date(2026, 11, 5)
        end_date = datetime.date(2026, 11, 7)
        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Limited Workshop',
            start_time=datetime.time(9, 0),
            end_time=datetime.time(10, 0),
            start_date=start_date,
            end_date=end_date,
            frequency='DAILY'
        )

        # Generate for a wider range (Nov 1 to Nov 10)
        occurrences = RoutineService.generate_occurrences_for_range(
            self.user1,
            datetime.date(2026, 11, 1),
            datetime.date(2026, 11, 10)
        )
        self.assertEqual(len(occurrences), 3)
        dates = [o.date for o in occurrences]
        self.assertEqual(dates, [
            datetime.date(2026, 11, 5),
            datetime.date(2026, 11, 6),
            datetime.date(2026, 11, 7)
        ])

    def test_inactive_schedule_does_not_generate_occurrences(self):
        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Paused Habit',
            start_time=datetime.time(8, 0),
            end_time=datetime.time(8, 30),
            start_date=datetime.date(2026, 11, 1),
            frequency='DAILY',
            is_active=False
        )
        occurrences = RoutineService.generate_occurrences_for_range(
            self.user1,
            datetime.date(2026, 11, 1),
            datetime.date(2026, 11, 5)
        )
        self.assertEqual(len(occurrences), 0)

    def test_recurrence_generation_is_idempotent(self):
        start_date = datetime.date(2026, 11, 1)
        end_date = datetime.date(2026, 11, 5)
        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Daily Reading',
            start_time=datetime.time(21, 0),
            end_time=datetime.time(21, 30),
            start_date=start_date,
            frequency='DAILY'
        )

        # First run: 5 occurrences created
        first_run = RoutineService.generate_occurrences_for_range(self.user1, start_date, end_date)
        self.assertEqual(len(first_run), 5)
        self.assertEqual(ActivityOccurrence.objects.filter(user=self.user1, schedule=schedule).count(), 5)

        # Second run: 0 new occurrences created, count remains 5
        second_run = RoutineService.generate_occurrences_for_range(self.user1, start_date, end_date)
        self.assertEqual(len(second_run), 0)
        self.assertEqual(ActivityOccurrence.objects.filter(user=self.user1, schedule=schedule).count(), 5)

    def test_direct_duplicate_schedule_occurrence_rejected_by_db_constraint(self):
        start_date = datetime.date(2026, 11, 1)
        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Pilates',
            start_time=datetime.time(7, 0),
            end_time=datetime.time(7, 30),
            start_date=start_date,
            frequency='DAILY'
        )
        ActivityOccurrence.objects.create(
            user=self.user1,
            schedule=schedule,
            date=start_date,
            start_time=datetime.time(7, 0),
            end_time=datetime.time(7, 30),
            title='Pilates'
        )
        from django.db import IntegrityError, transaction
        with transaction.atomic():
            with self.assertRaises(IntegrityError):
                ActivityOccurrence.objects.create(
                    user=self.user1,
                    schedule=schedule,
                    date=start_date,
                    start_time=datetime.time(7, 0),
                    end_time=datetime.time(7, 30),
                    title='Duplicate Pilates'
                )

    def test_historical_completed_records_preserved(self):
        start_date = datetime.date(2026, 11, 1)
        end_date = datetime.date(2026, 11, 3)
        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Meditation',
            start_time=datetime.time(6, 30),
            end_time=datetime.time(7, 0),
            start_date=start_date,
            frequency='DAILY'
        )
        RoutineService.generate_occurrences_for_range(self.user1, start_date, end_date)

        # Complete the occurrence on Nov 1
        nov1_occ = ActivityOccurrence.objects.get(user=self.user1, schedule=schedule, date=datetime.date(2026, 11, 1))
        RoutineService.complete_occurrence(self.user1, nov1_occ, notes="Deep focus session")

        # Re-run generator
        RoutineService.generate_occurrences_for_range(self.user1, start_date, end_date)

        # Verify completed status, timestamp, and notes were preserved
        nov1_occ.refresh_from_db()
        self.assertEqual(nov1_occ.status, 'COMPLETED')
        self.assertIsNotNone(nov1_occ.completed_at)
        self.assertEqual(nov1_occ.completion_notes, "Deep focus session")

    def test_historical_skipped_records_preserved(self):
        start_date = datetime.date(2026, 11, 1)
        end_date = datetime.date(2026, 11, 2)
        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Evening Run',
            start_time=datetime.time(19, 0),
            end_time=datetime.time(19, 30),
            start_date=start_date,
            frequency='DAILY'
        )
        RoutineService.generate_occurrences_for_range(self.user1, start_date, end_date)

        # Skip Nov 1
        nov1_occ = ActivityOccurrence.objects.get(user=self.user1, schedule=schedule, date=datetime.date(2026, 11, 1))
        RoutineService.skip_occurrence(self.user1, nov1_occ, reason="Heavy rain outside")

        # Re-run generator
        RoutineService.generate_occurrences_for_range(self.user1, start_date, end_date)

        # Verify skipped status and skip log are intact
        nov1_occ.refresh_from_db()
        self.assertEqual(nov1_occ.status, 'SKIPPED')
        self.assertEqual(nov1_occ.skip_logs.count(), 1)
        self.assertEqual(nov1_occ.skip_logs.first().reason, "Heavy rain outside")


class ScheduleEditingScopeTests(RoutinesBaseTestCase):
    """
    Tests for editing scopes:
    1. "This occurrence only"
    2. "This and future" (Effective-date branching)
    3. "Entire schedule"
    """

    def test_this_occurrence_only_override(self):
        start_date = datetime.date(2026, 11, 1)
        end_date = datetime.date(2026, 11, 3)
        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Daily Planning',
            start_time=datetime.time(8, 0),
            end_time=datetime.time(8, 30),
            start_date=start_date,
            frequency='DAILY',
            priority='MEDIUM'
        )
        RoutineService.generate_occurrences_for_range(self.user1, start_date, end_date)

        nov2_occ = ActivityOccurrence.objects.get(user=self.user1, schedule=schedule, date=datetime.date(2026, 11, 2))
        RoutineService.override_single_occurrence(
            user=self.user1,
            occurrence=nov2_occ,
            custom_title='Extended Strategy Planning',
            custom_start_time=datetime.time(8, 0),
            custom_end_time=datetime.time(9, 0),
            custom_priority='HIGH',
            notes="Quarterly review included"
        )

        nov2_occ.refresh_from_db()
        self.assertTrue(nov2_occ.is_override)
        self.assertEqual(nov2_occ.title, 'Extended Strategy Planning')
        self.assertEqual(nov2_occ.end_time, datetime.time(9, 0))
        self.assertEqual(nov2_occ.priority, 'HIGH')

        # Parent schedule remains unchanged
        schedule.refresh_from_db()
        self.assertEqual(schedule.title, 'Daily Planning')
        self.assertEqual(schedule.end_time, datetime.time(8, 30))

        # Nov 3 occurrence remains unchanged
        nov3_occ = ActivityOccurrence.objects.get(user=self.user1, schedule=schedule, date=datetime.date(2026, 11, 3))
        self.assertFalse(nov3_occ.is_override)
        self.assertEqual(nov3_occ.title, 'Daily Planning')
        self.assertEqual(nov3_occ.end_time, datetime.time(8, 30))

    def test_this_and_future_branching(self):
        """
        Rule: "This and future" must start from selected occurrence date D_selected.
        Original schedule is truncated to D_selected - 1.
        Future uncompleted occurrences of old schedule are cleaned.
        New schedule begins on D_selected with updated attributes.
        Historical occurrences before D_selected remain attached to old schedule untouched.
        """
        d1 = datetime.date(2026, 11, 1)
        d2 = datetime.date(2026, 11, 2)
        d3 = datetime.date(2026, 11, 3)
        d4 = datetime.date(2026, 11, 4)

        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Morning Yoga',
            start_time=datetime.time(7, 0),
            end_time=datetime.time(7, 30),
            start_date=d1,
            frequency='DAILY'
        )
        RoutineService.generate_occurrences_for_range(self.user1, d1, d4)

        # Complete D1 occurrence
        d1_occ = ActivityOccurrence.objects.get(user=self.user1, schedule=schedule, date=d1)
        RoutineService.complete_occurrence(self.user1, d1_occ, notes="Completed on time")

        # Edit D2 with "This and future"
        d2_occ = ActivityOccurrence.objects.get(user=self.user1, schedule=schedule, date=d2)
        branched_schedule = RoutineService.branch_schedule_this_and_future(
            user=self.user1,
            occurrence=d2_occ,
            new_data={
                'title': 'Power Yoga & Pilates',
                'start_time': datetime.time(6, 45),
                'end_time': datetime.time(7, 45),
                'priority': 'HIGH',
            }
        )

        # 1. Old schedule is truncated to D2 - 1 day (i.e. D1)
        schedule.refresh_from_db()
        self.assertEqual(schedule.end_date, datetime.date(2026, 11, 1))

        # 2. Historical completed record on D1 is still attached to old schedule
        d1_occ.refresh_from_db()
        self.assertEqual(d1_occ.schedule, schedule)
        self.assertEqual(d1_occ.status, 'COMPLETED')
        self.assertEqual(d1_occ.title, 'Morning Yoga')

        # 3. New branched schedule starts at D2
        self.assertEqual(branched_schedule.start_date, d2)
        self.assertEqual(branched_schedule.title, 'Power Yoga & Pilates')
        self.assertEqual(branched_schedule.start_time, datetime.time(6, 45))
        self.assertEqual(branched_schedule.end_time, datetime.time(7, 45))

        # 4. Occurrences from D2 onward now belong to branched_schedule
        new_d2_occ = ActivityOccurrence.objects.get(user=self.user1, schedule=branched_schedule, date=d2)
        self.assertEqual(new_d2_occ.title, 'Power Yoga & Pilates')
        self.assertEqual(new_d2_occ.start_time, datetime.time(6, 45))

        # Old schedule has NO occurrences on or after D2
        old_future_occs = ActivityOccurrence.objects.filter(user=self.user1, schedule=schedule, date__gte=d2)
        self.assertEqual(old_future_occs.count(), 0)

    def test_entire_schedule_editing(self):
        d1 = datetime.date(2026, 11, 1)
        d2 = datetime.date(2026, 11, 2)
        d3 = datetime.date(2026, 11, 3)

        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Guitar Practice',
            start_time=datetime.time(17, 0),
            end_time=datetime.time(17, 30),
            start_date=d1,
            frequency='DAILY'
        )
        RoutineService.generate_occurrences_for_range(self.user1, d1, d3)

        # Complete D1 occurrence
        d1_occ = ActivityOccurrence.objects.get(user=self.user1, schedule=schedule, date=d1)
        RoutineService.complete_occurrence(self.user1, d1_occ)

        # Update entire schedule
        RoutineService.update_schedule_entire(
            user=self.user1,
            schedule=schedule,
            new_data={
                'title': 'Acoustic & Electric Guitar Practice',
                'start_time': datetime.time(17, 15),
                'end_time': datetime.time(18, 0),
                'priority': 'HIGH'
            }
        )

        schedule.refresh_from_db()
        self.assertEqual(schedule.title, 'Acoustic & Electric Guitar Practice')
        self.assertEqual(schedule.start_time, datetime.time(17, 15))

        # Future uncompleted occurrences updated
        future_occs = ActivityOccurrence.objects.filter(user=self.user1, schedule=schedule, status='SCHEDULED')
        for occ in future_occs:
            self.assertEqual(occ.title, 'Acoustic & Electric Guitar Practice')
            self.assertEqual(occ.start_time, datetime.time(17, 15))

        # D1 completed occurrence preserves original completion status
        d1_occ.refresh_from_db()
        self.assertEqual(d1_occ.status, 'COMPLETED')


class ActivityLifecycleAndAuditTests(RoutinesBaseTestCase):
    """
    Tests for activity completion, skipping, rescheduling, and audit logging.
    """

    def test_complete_occurrence(self):
        occ = ActivityOccurrence.objects.create(
            user=self.user1,
            title='Meditation',
            date=datetime.date(2026, 11, 5),
            start_time=datetime.time(6, 0),
            end_time=datetime.time(6, 30)
        )
        completed_occ = RoutineService.complete_occurrence(
            self.user1,
            occ,
            notes="Focused on breathing technique"
        )
        self.assertEqual(completed_occ.status, 'COMPLETED')
        self.assertIsNotNone(completed_occ.completed_at)
        self.assertEqual(completed_occ.completion_notes, "Focused on breathing technique")

        # Verify ActivityLog entry
        log_entry = ActivityLog.objects.filter(
            user=self.user1,
            action='STATUS_CHANGE',
            record_id=occ.id
        ).first()
        self.assertIsNotNone(log_entry)
        self.assertEqual(log_entry.changes.get('status'), 'COMPLETED')

    def test_skip_occurrence_with_reason(self):
        occ = ActivityOccurrence.objects.create(
            user=self.user1,
            title='Morning Run',
            date=datetime.date(2026, 11, 5),
            start_time=datetime.time(6, 30),
            end_time=datetime.time(7, 15)
        )
        skipped_occ, skip_log = RoutineService.skip_occurrence(
            self.user1,
            occ,
            reason="Recovering from knee strain"
        )
        self.assertEqual(skipped_occ.status, 'SKIPPED')
        self.assertEqual(skip_log.reason, "Recovering from knee strain")
        self.assertEqual(skip_log.activity_title_snapshot, 'Morning Run')

        # Check skip log relations
        self.assertEqual(occ.skip_logs.count(), 1)
        self.assertEqual(occ.skip_logs.first(), skip_log)

    def test_reschedule_occurrence_preserves_history(self):
        original_date = datetime.date(2026, 11, 5)
        new_date = datetime.date(2026, 11, 6)
        occ = ActivityOccurrence.objects.create(
            user=self.user1,
            title='Dentist Appointment',
            date=original_date,
            start_time=datetime.time(14, 0),
            end_time=datetime.time(15, 0)
        )

        rescheduled_occ, resched_log, warnings = RoutineService.reschedule_occurrence(
            user=self.user1,
            occurrence=occ,
            new_date=new_date,
            new_start_time=datetime.time(16, 0),
            new_end_time=datetime.time(17, 0),
            reason="Clinic moved my appointment"
        )

        self.assertEqual(rescheduled_occ.status, 'RESCHEDULED')
        self.assertEqual(rescheduled_occ.date, new_date)
        self.assertEqual(rescheduled_occ.start_time, datetime.time(16, 0))
        self.assertEqual(rescheduled_occ.end_time, datetime.time(17, 0))

        # Check reschedule audit log
        self.assertEqual(resched_log.original_date, original_date)
        self.assertEqual(resched_log.original_start_time, datetime.time(14, 0))
        self.assertEqual(resched_log.rescheduled_to_date, new_date)
        self.assertEqual(resched_log.rescheduled_to_start_time, datetime.time(16, 0))
        self.assertEqual(resched_log.reason, "Clinic moved my appointment")

    def test_activity_log_records_creation_and_skip(self):
        sched = RoutineService.create_schedule(
            user=self.user1,
            title='Meditation Habit',
            start_time=datetime.time(6, 0),
            end_time=datetime.time(6, 30),
            start_date=datetime.date(2026, 11, 1)
        )
        log_create = ActivityLog.objects.filter(
            user=self.user1,
            action='CREATE',
            record_id=sched.id,
            module_name='routines'
        ).first()
        self.assertIsNotNone(log_create)

        occ = ActivityOccurrence.objects.filter(user=self.user1, schedule=sched).first()
        RoutineService.skip_occurrence(self.user1, occ, reason="Rest day")
        log_skip = ActivityLog.objects.filter(
            user=self.user1,
            action='STATUS_CHANGE',
            record_id=occ.id,
            module_name='routines'
        ).first()
        self.assertIsNotNone(log_skip)
        self.assertEqual(log_skip.changes.get('status'), 'SKIPPED')
        self.assertEqual(log_skip.changes.get('reason'), 'Rest day')


class TimeOverlapWarningTests(RoutinesBaseTestCase):
    """
    Tests for time overlap detection:
    - Overlapping items produce clear warnings.
    - Overlapping items are allowed.
    - Non-overlapping items produce no warnings.
    """

    def test_overlapping_activities_detected(self):
        target_date = datetime.date(2026, 11, 5)
        occ1 = ActivityOccurrence.objects.create(
            user=self.user1,
            title='Deep Work Block A',
            date=target_date,
            start_time=datetime.time(9, 0),
            end_time=datetime.time(11, 0)
        )
        occ2 = ActivityOccurrence.objects.create(
            user=self.user1,
            title='Team Standup Meeting',
            date=target_date,
            start_time=datetime.time(10, 30),
            end_time=datetime.time(11, 30)
        )

        overlaps = RoutineService.detect_overlaps([occ1, occ2])
        self.assertEqual(len(overlaps), 1)
        self.assertEqual(overlaps[0]['title_a'], 'Deep Work Block A')
        self.assertEqual(overlaps[0]['title_b'], 'Team Standup Meeting')

    def test_non_overlapping_activities_have_no_warnings(self):
        target_date = datetime.date(2026, 11, 5)
        occ1 = ActivityOccurrence.objects.create(
            user=self.user1,
            title='Morning Routine',
            date=target_date,
            start_time=datetime.time(7, 0),
            end_time=datetime.time(8, 0)
        )
        occ2 = ActivityOccurrence.objects.create(
            user=self.user1,
            title='Work Day Start',
            date=target_date,
            start_time=datetime.time(8, 0),
            end_time=datetime.time(9, 0)
        )

        overlaps = RoutineService.detect_overlaps([occ1, occ2])
        self.assertEqual(len(overlaps), 0)


class RoutineTemplateTests(RoutinesBaseTestCase):
    """
    Tests for Routine Templates and batch application to dates.
    """

    def test_apply_template_to_date(self):
        template = RoutineTemplate.objects.create(
            user=self.user1,
            title='Weekend Morning Flow',
            is_active=True
        )
        RoutineTemplateItem.objects.create(
            user=self.user1,
            template=template,
            title='Pancake Breakfast',
            start_time=datetime.time(8, 30),
            end_time=datetime.time(9, 30)
        )
        RoutineTemplateItem.objects.create(
            user=self.user1,
            template=template,
            title='Family Walk',
            start_time=datetime.time(9, 30),
            end_time=datetime.time(10, 30)
        )

        target_date = datetime.date(2026, 11, 7)
        generated, warnings = RoutineService.apply_template_to_date(self.user1, template, target_date)

        self.assertEqual(len(generated), 2)
        self.assertEqual(warnings, [])
        self.assertEqual(ActivityOccurrence.objects.filter(user=self.user1, date=target_date).count(), 2)

    def test_apply_template_reports_overlap_with_existing(self):
        target_date = datetime.date(2026, 11, 7)
        # Pre-existing activity
        ActivityOccurrence.objects.create(
            user=self.user1,
            title='Doctor Visit',
            date=target_date,
            start_time=datetime.time(9, 0),
            end_time=datetime.time(10, 0)
        )

        template = RoutineTemplate.objects.create(
            user=self.user1,
            title='Morning Study',
            is_active=True
        )
        RoutineTemplateItem.objects.create(
            user=self.user1,
            template=template,
            title='Math Study',
            start_time=datetime.time(9, 30),
            end_time=datetime.time(10, 30)
        )

        generated, warnings = RoutineService.apply_template_to_date(self.user1, template, target_date)
        self.assertEqual(len(generated), 1)
        self.assertEqual(len(warnings), 1)
        self.assertIn('Doctor Visit', warnings[0]['message'])


class TenantIsolationAndRecycleBinTests(RoutinesBaseTestCase):
    """
    Tests ensuring User A cannot see or manipulate User B's routine data,
    and soft deletions route through RecycleBinService.
    """

    def test_tenant_isolation_on_occurrences(self):
        occ_user1 = ActivityOccurrence.objects.create(
            user=self.user1,
            title='Alice Secret Meeting',
            date=datetime.date(2026, 11, 5),
            start_time=datetime.time(10, 0),
            end_time=datetime.time(11, 0)
        )

        # Bob attempts to view or edit Alice's occurrence
        response = self.client2.get(f'/routines/occurrences/{occ_user1.id}/edit/')
        self.assertEqual(response.status_code, 404)

        # Bob attempts to complete Alice's occurrence
        post_response = self.client2.post(f'/routines/occurrences/{occ_user1.id}/complete/')
        self.assertEqual(post_response.status_code, 404)
        occ_user1.refresh_from_db()
        self.assertEqual(occ_user1.status, 'SCHEDULED')

    def test_tenant_isolation_on_templates(self):
        tpl_user1 = RoutineTemplate.objects.create(
            user=self.user1,
            title='Alice Secret Blueprint',
            is_active=True
        )

        response = self.client2.get(f'/routines/templates/{tpl_user1.id}/edit/')
        self.assertEqual(response.status_code, 404)

        # Bob attempts to apply Alice's template
        post_response = self.client2.post(f'/routines/templates/{tpl_user1.id}/apply/', {
            'target_date': '2026-11-05'
        })
        self.assertEqual(post_response.status_code, 404)

    def test_soft_delete_schedule_routes_to_recycle_bin(self):
        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Morning Jog',
            start_time=datetime.time(6, 0),
            end_time=datetime.time(6, 30),
            start_date=datetime.date(2026, 11, 1),
            frequency='DAILY'
        )

        response = self.client1.post(f'/routines/schedules/{schedule.id}/delete/')
        self.assertEqual(response.status_code, 302)

        # Verify soft deletion
        schedule.refresh_from_db()
        self.assertTrue(schedule.is_deleted)
        self.assertIsNotNone(schedule.deleted_at)

        # Verify registered in RecycleBinItem
        bin_item = RecycleBinItem.objects.filter(
            user=self.user1,
            record_id=schedule.id
        ).first()
        self.assertIsNotNone(bin_item)
        self.assertEqual(bin_item.record_title, 'Morning Jog')

    def test_soft_delete_occurrence_routes_to_recycle_bin(self):
        occ = ActivityOccurrence.objects.create(
            user=self.user1,
            title='One-off Workshop',
            date=datetime.date(2026, 11, 5),
            start_time=datetime.time(13, 0),
            end_time=datetime.time(14, 0)
        )

        response = self.client1.post(f'/routines/occurrences/{occ.id}/delete/')
        self.assertEqual(response.status_code, 302)

        occ.refresh_from_db()
        self.assertTrue(occ.is_deleted)

        bin_item = RecycleBinItem.objects.filter(
            user=self.user1,
            record_id=occ.id
        ).first()
        self.assertIsNotNone(bin_item)
        self.assertEqual(bin_item.record_title, 'One-off Workshop')

    def test_restore_schedule_from_recycle_bin(self):
        schedule = RecurringSchedule.objects.create(
            user=self.user1,
            title='Morning Flow',
            start_time=datetime.time(6, 0),
            end_time=datetime.time(6, 30),
            start_date=datetime.date(2026, 11, 1),
            frequency='DAILY'
        )
        self.client1.post(f'/routines/schedules/{schedule.id}/delete/')
        schedule.refresh_from_db()
        self.assertTrue(schedule.is_deleted)

        bin_item = RecycleBinItem.objects.get(user=self.user1, record_id=schedule.id)
        
        # Restore via client endpoint
        resp = self.client1.post(f'/common/recycle-bin/{bin_item.id}/restore/')
        self.assertEqual(resp.status_code, 302)

        schedule.refresh_from_db()
        self.assertFalse(schedule.is_deleted)
        self.assertIsNone(schedule.deleted_at)
        self.assertFalse(RecycleBinItem.objects.filter(id=bin_item.id).exists())


class ViewEndpointTests(RoutinesBaseTestCase):
    """
    Tests for HTTP GET and POST endpoints across all routine views.
    """

    def test_planner_view_renders_successfully(self):
        response = self.client1.get('/routines/?date=2026-11-05')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Daily Routine & Planner')
        self.assertContains(response, 'Schedule Timeline')

    def test_create_standalone_occurrence_view(self):
        response = self.client1.post('/routines/occurrences/new/', {
            'title': 'Dentist Checkup',
            'date': '2026-11-05',
            'start_time': '10:00',
            'end_time': '11:00',
            'priority': 'HIGH',
            'description': 'Annual checkup'
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ActivityOccurrence.objects.filter(user=self.user1, title='Dentist Checkup').count(), 1)

    def test_create_recurring_schedule_view(self):
        response = self.client1.post('/routines/schedules/new/', {
            'title': 'Read Books',
            'start_time': '20:00',
            'end_time': '20:45',
            'start_date': '2026-11-01',
            'frequency': 'DAILY',
            'priority': 'MEDIUM',
            'is_active': 'on'
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(RecurringSchedule.objects.filter(user=self.user1, title='Read Books').count(), 1)

    def test_template_crud_views(self):
        # 1. Create
        create_resp = self.client1.post('/routines/templates/new/', {
            'title': 'Night Routine',
            'description': 'Wind down blueprint',
            'is_active': 'on'
        })
        self.assertEqual(create_resp.status_code, 302)
        tpl = RoutineTemplate.objects.get(user=self.user1, title='Night Routine')

        # 2. Add item
        add_item_resp = self.client1.post(f'/routines/templates/{tpl.id}/edit/', {
            'action': 'add_item',
            'title': 'Journaling',
            'start_time': '22:00',
            'end_time': '22:15',
            'priority': 'LOW'
        })
        self.assertEqual(add_item_resp.status_code, 302)
        self.assertEqual(tpl.items.count(), 1)

        # 3. List
        list_resp = self.client1.get('/routines/templates/')
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, 'Night Routine')

    def test_category_crud_views(self):
        create_resp = self.client1.post('/routines/categories/', {
            'name': 'Deep Work',
            'color': '#6366F1',
            'icon': 'brain'
        })
        self.assertEqual(create_resp.status_code, 302)
        self.assertEqual(ActivityCategory.objects.filter(user=self.user1, name='Deep Work').count(), 1)
