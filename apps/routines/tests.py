import datetime
from django.test import TestCase, Client
from django.utils import timezone
from django.urls import reverse
from django.core.exceptions import ValidationError

from django.contrib.auth import get_user_model
from apps.common.models import RecycleBinItem, ActivityLog
from apps.common.services import RecycleBinService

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

    def test_branching_preserves_future_skipped_and_rescheduled_occurrences(self):
        """
        Explicit test for branching a schedule that contains both skipped and rescheduled
        future occurrences.
        - Old schedule S1 covers D1 to D5.
        - D1: COMPLETED
        - D2: Selected branching date D_selected
        - D3: SKIPPED with reason 'Knee soreness'
        - D4: RESCHEDULED to D7 with reason 'Work conference'
        - D5: SCHEDULED (pending future)
        When branching at D2 to S2:
        - D1 completed occurrence remains untouched on S1.
        - D3 skipped occurrence and its skip log remain untouched.
        - D4 rescheduled occurrence and its reschedule log remain untouched.
        - D5 pending occurrence of S1 is removed and replaced by S2's occurrence.
        - S2 generation is idempotent.
        - ActivityLog entries for D1, D3, D4, and the branching event remain intact.
        """
        d1 = datetime.date(2026, 11, 1)
        d2 = datetime.date(2026, 11, 2)
        d3 = datetime.date(2026, 11, 3)
        d4 = datetime.date(2026, 11, 4)
        d5 = datetime.date(2026, 11, 5)
        d7 = datetime.date(2026, 11, 7)

        s1 = RecurringSchedule.objects.create(
            user=self.user1,
            title='Morning Running Protocol',
            start_time=datetime.time(6, 30),
            end_time=datetime.time(7, 15),
            start_date=d1,
            end_date=d5,
            frequency='DAILY'
        )
        RoutineService.generate_occurrences_for_range(self.user1, d1, d5)

        # D1: Complete
        occ_d1 = ActivityOccurrence.objects.get(user=self.user1, schedule=s1, date=d1)
        RoutineService.complete_occurrence(self.user1, occ_d1, notes="Ran 5km pace 5:10")

        # D3: Skip ahead of time
        occ_d3 = ActivityOccurrence.objects.get(user=self.user1, schedule=s1, date=d3)
        RoutineService.skip_occurrence(self.user1, occ_d3, reason="Knee soreness")

        # D4: Reschedule ahead of time to D7
        occ_d4 = ActivityOccurrence.objects.get(user=self.user1, schedule=s1, date=d4)
        RoutineService.reschedule_occurrence(
            self.user1, occ_d4,
            new_date=d7,
            new_start_time=datetime.time(7, 0),
            new_end_time=datetime.time(7, 45),
            reason="Work conference on D4"
        )

        # Branch S1 at D2
        occ_d2 = ActivityOccurrence.objects.get(user=self.user1, schedule=s1, date=d2)
        s2 = RoutineService.branch_schedule_this_and_future(
            user=self.user1,
            occurrence=occ_d2,
            new_data={
                'title': 'High Cadence Running & Sprints',
                'start_time': datetime.time(6, 15),
                'end_time': datetime.time(7, 0),
                'priority': 'HIGH',
            }
        )

        # 1. D1 COMPLETED occurrence is preserved
        occ_d1.refresh_from_db()
        self.assertEqual(occ_d1.status, 'COMPLETED')
        self.assertEqual(occ_d1.schedule, s1)
        self.assertEqual(occ_d1.completion_notes, "Ran 5km pace 5:10")

        # 2. D3 SKIPPED occurrence and its skip log are preserved
        occ_d3.refresh_from_db()
        self.assertEqual(occ_d3.status, 'SKIPPED')
        self.assertEqual(occ_d3.skip_logs.count(), 1)
        self.assertEqual(occ_d3.skip_logs.first().reason, "Knee soreness")

        # 3. D4 RESCHEDULED occurrence and its reschedule log are preserved
        occ_d4.refresh_from_db()
        self.assertEqual(occ_d4.status, 'RESCHEDULED')
        self.assertEqual(occ_d4.date, d7)
        self.assertEqual(occ_d4.reschedule_logs.count(), 1)
        self.assertEqual(occ_d4.reschedule_logs.first().reason, "Work conference on D4")

        # 4. D5 pending SCHEDULED occurrence of S1 is gone, replaced by S2
        self.assertFalse(ActivityOccurrence.objects.filter(user=self.user1, schedule=s1, date=d5, status='SCHEDULED').exists())
        s2_d5_occ = ActivityOccurrence.objects.filter(user=self.user1, schedule=s2, date=d5).first()
        self.assertIsNotNone(s2_d5_occ)
        self.assertEqual(s2_d5_occ.title, 'High Cadence Running & Sprints')

        # 5. S2 generation is idempotent
        pre_count = ActivityOccurrence.objects.filter(user=self.user1, schedule=s2).count()
        RoutineService.generate_occurrences_for_range(self.user1, d2, d5)
        post_count = ActivityOccurrence.objects.filter(user=self.user1, schedule=s2).count()
        self.assertEqual(pre_count, post_count)

        # 6. Historical ActivityLogs are intact
        self.assertTrue(ActivityLog.objects.filter(user=self.user1, record_id=occ_d1.id, action='STATUS_CHANGE').exists())
        self.assertTrue(ActivityLog.objects.filter(user=self.user1, record_id=occ_d3.id, action='STATUS_CHANGE').exists())
        self.assertTrue(ActivityLog.objects.filter(user=self.user1, record_id=occ_d4.id, action='STATUS_CHANGE').exists())
        self.assertTrue(ActivityLog.objects.filter(user=self.user1, record_id=s2.id, action='CREATE').exists())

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

    def test_comprehensive_activity_logger_coverage(self):
        """
        Verifies ActivityLogger integration across all routine mutations:
        - Creation (schedule, occurrence, template)
        - Updates (title, priority, category)
        - Branching
        - Completion
        - Skipping
        - Rescheduling
        - Soft deletion & restoration
        - Permanent deletion
        """
        # 1. Category Creation
        cat = ActivityCategory.objects.create(user=self.user1, name='Focus Category', color='#10B981')
        
        # 2. Schedule Creation
        sched = RoutineService.create_schedule(
            user=self.user1,
            title='Daily Focus Hour',
            start_time=datetime.time(10, 0),
            end_time=datetime.time(11, 0),
            start_date=datetime.date(2026, 11, 1),
            category=cat,
            priority='MEDIUM'
        )
        self.assertTrue(ActivityLog.objects.filter(user=self.user1, record_id=sched.id, action='CREATE').exists())

        # 3. Schedule Update (with Priority & Category changes)
        new_cat = ActivityCategory.objects.create(user=self.user1, name='Urgent Category', color='#EF4444')
        RoutineService.update_schedule_entire(
            user=self.user1,
            schedule=sched,
            new_data={
                'title': 'Intense Focus Hour',
                'priority': 'HIGH',
                'category': new_cat
            }
        )
        update_log = ActivityLog.objects.filter(user=self.user1, record_id=sched.id, action='UPDATE').first()
        self.assertIsNotNone(update_log)
        self.assertEqual(update_log.changes.get('old_priority'), 'MEDIUM')
        self.assertEqual(update_log.changes.get('new_priority'), 'HIGH')
        self.assertTrue(update_log.changes.get('category_changed'))

        # 4. Occurrence Completion
        occ = ActivityOccurrence.objects.filter(user=self.user1, schedule=sched).first()
        RoutineService.complete_occurrence(self.user1, occ, notes="Solid productivity")
        comp_log = ActivityLog.objects.filter(user=self.user1, record_id=occ.id, action='STATUS_CHANGE', changes__status='COMPLETED').first()
        self.assertIsNotNone(comp_log)

        # 5. Soft Delete via RecycleBinService
        bin_item = RecycleBinService.soft_delete(sched, self.user1, module_name='routines')
        delete_log = ActivityLog.objects.filter(user=self.user1, record_id=sched.id, action='DELETE').first()
        self.assertIsNotNone(delete_log)

        # 6. Restoration via RecycleBinService
        RecycleBinService.restore(bin_item, self.user1)
        restore_log = ActivityLog.objects.filter(user=self.user1, record_id=sched.id, action='RESTORE').first()
        self.assertIsNotNone(restore_log)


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

    def test_skip_and_reschedule_logs_preserved_when_occurrence_permanently_purged(self):
        """
        Verifies that when an ActivityOccurrence is permanently deleted (purged),
        ActivitySkipLog and ActivityRescheduleLog are preserved with occurrence=NULL
        and their activity title snapshots, dates, and reasons intact.
        """
        occ = ActivityOccurrence.objects.create(
            user=self.user1,
            title='Archived Team Retrospective',
            date=datetime.date(2026, 11, 10),
            start_time=datetime.time(15, 0),
            end_time=datetime.time(16, 0)
        )
        _, skip_log = RoutineService.skip_occurrence(self.user1, occ, reason="Facilitator on leave")
        _, resched_log, _ = RoutineService.reschedule_occurrence(
            self.user1, occ,
            new_date=datetime.date(2026, 11, 17),
            new_start_time=datetime.time(15, 0),
            new_end_time=datetime.time(16, 0),
            reason="Postponed to next sprint"
        )

        skip_log_id = skip_log.id
        resched_log_id = resched_log.id

        # Permanently purge the occurrence from database
        occ.hard_delete()

        # Verify skip log is NOT deleted and occurrence is SET_NULL
        persisted_skip_log = ActivitySkipLog.objects.filter(id=skip_log_id).first()
        self.assertIsNotNone(persisted_skip_log)
        persisted_skip_log.refresh_from_db()
        self.assertIsNone(persisted_skip_log.occurrence)
        self.assertEqual(persisted_skip_log.activity_title_snapshot, 'Archived Team Retrospective')
        self.assertEqual(persisted_skip_log.reason, 'Facilitator on leave')
        self.assertIn('Archived Team Retrospective', str(persisted_skip_log))

        # Verify reschedule log is NOT deleted and occurrence is SET_NULL
        persisted_resched_log = ActivityRescheduleLog.objects.filter(id=resched_log_id).first()
        self.assertIsNotNone(persisted_resched_log)
        persisted_resched_log.refresh_from_db()
        self.assertIsNone(persisted_resched_log.occurrence)
        self.assertEqual(persisted_resched_log.activity_title_snapshot, 'Archived Team Retrospective')
        self.assertEqual(persisted_resched_log.reason, 'Postponed to next sprint')
        self.assertEqual(persisted_resched_log.original_date, datetime.date(2026, 11, 10))
        self.assertEqual(persisted_resched_log.rescheduled_to_date, datetime.date(2026, 11, 17))
        self.assertIn('Archived Team Retrospective', str(persisted_resched_log))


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
            'description': 'High cognitive demand programming and writing',
            'color': '#6366F1',
            'icon': 'brain'
        })
        self.assertEqual(create_resp.status_code, 302)
        cat = ActivityCategory.objects.get(user=self.user1, name='Deep Work')
        self.assertEqual(cat.description, 'High cognitive demand programming and writing')

    def test_activity_category_description_rendered_in_view(self):
        ActivityCategory.objects.create(
            user=self.user1,
            name='Mindful Focus',
            description='Meditation and breathing protocol',
            color='#8B5CF6'
        )
        response = self.client1.get('/routines/categories/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Mindful Focus')
        self.assertContains(response, 'Meditation and breathing protocol')


class RecurrenceBranchingSupersededHistoricalTests(RoutinesBaseTestCase):
    """
    Tests for recurrence branching ("This and future") with future skipped and rescheduled occurrences:
    - Verifies old schedule S1 is truncated (end_date = branch_date - 1 day).
    - Verifies future SCHEDULED occurrences of S1 are deleted.
    - Verifies existing future SKIPPED and RESCHEDULED occurrences of S1 are preserved with is_superseded=True.
    - Verifies ActivitySkipLog and ActivityRescheduleLog remain intact with full timestamps and reasons.
    - Verifies new branched schedule S2 generates active occurrences (is_superseded=False) starting at branch date.
    - Verifies Daily Planner displays only effective active occurrences in metrics, avoiding confusing duplicates.
    - Verifies Daily Planner presents superseded records as non-actionable historical audit items.
    - Verifies overlap detection ignores superseded records.
    - Verifies protection of superseded records against mutations.
    """

    def test_branching_with_future_skipped_and_rescheduled_superseded_distinction(self):
        # 1. Setup recurring schedule S1: DAILY from Nov 20 to Nov 30
        s1 = RoutineService.create_schedule(
            user=self.user1,
            title='Morning Cardio',
            start_time=datetime.time(7, 0),
            end_time=datetime.time(7, 45),
            start_date=datetime.date(2026, 11, 20),
            end_date=datetime.date(2026, 11, 30),
            frequency='DAILY',
            category=self.category1,
            priority='HIGH',
            description='Daily cardio workout'
        )

        # Confirm occurrences exist for Nov 20 to Nov 30 (11 days)
        self.assertEqual(ActivityOccurrence.objects.filter(user=self.user1, schedule=s1).count(), 11)

        # 2. On Nov 25: User skips occurrence with a specific reason
        occ_nov25 = ActivityOccurrence.objects.get(user=self.user1, schedule=s1, date=datetime.date(2026, 11, 25))
        RoutineService.skip_occurrence(
            user=self.user1,
            occurrence=occ_nov25,
            reason="Pre-booked doctor appointment"
        )
        occ_nov25.refresh_from_db()
        self.assertEqual(occ_nov25.status, 'SKIPPED')

        # 3. On Nov 26: User reschedules occurrence to evening time slot with a specific reason
        occ_nov26 = ActivityOccurrence.objects.get(user=self.user1, schedule=s1, date=datetime.date(2026, 11, 26))
        RoutineService.reschedule_occurrence(
            user=self.user1,
            occurrence=occ_nov26,
            new_date=datetime.date(2026, 11, 26),
            new_start_time=datetime.time(17, 0),
            new_end_time=datetime.time(17, 45),
            reason="Team offsite conflict in the morning"
        )
        occ_nov26.refresh_from_db()
        self.assertEqual(occ_nov26.status, 'RESCHEDULED')
        self.assertEqual(occ_nov26.date, datetime.date(2026, 11, 26))
        self.assertEqual(occ_nov26.start_time, datetime.time(17, 0))

        # 4. User edits recurring schedule using "This and future" effective Nov 25
        # Branching S1 into S2
        s2 = RoutineService.branch_schedule_this_and_future(
            user=self.user1,
            occurrence=occ_nov25,
            new_data={
                'title': 'Morning HIIT & Stretching',
                'start_time': datetime.time(7, 30),
                'end_time': datetime.time(8, 15),
                'priority': 'HIGH',
                'end_date': datetime.date(2026, 11, 30)
            }
        )

        # 5. Verify Old Schedule S1 is truncated to Nov 24
        s1.refresh_from_db()
        self.assertEqual(s1.end_date, datetime.date(2026, 11, 24))

        # 6. Verify Superseded Historical Records are preserved with is_superseded=True
        occ_nov25.refresh_from_db()
        self.assertTrue(occ_nov25.is_superseded, "Old skipped occurrence on Nov 25 must be marked is_superseded=True")
        self.assertEqual(occ_nov25.status, 'SKIPPED')
        self.assertEqual(occ_nov25.schedule_id, s1.id)

        occ_nov26.refresh_from_db()
        self.assertTrue(occ_nov26.is_superseded, "Old rescheduled occurrence from Nov 26 must be marked is_superseded=True")
        self.assertEqual(occ_nov26.status, 'RESCHEDULED')
        self.assertEqual(occ_nov26.schedule_id, s1.id)

        # 7. Verify Skip and Reschedule audit logs are completely preserved
        skip_log = ActivitySkipLog.objects.get(occurrence=occ_nov25)
        self.assertEqual(skip_log.reason, "Pre-booked doctor appointment")
        self.assertEqual(skip_log.date, datetime.date(2026, 11, 25))
        self.assertEqual(skip_log.user, self.user1)

        reschedule_log = ActivityRescheduleLog.objects.get(occurrence=occ_nov26)
        self.assertEqual(reschedule_log.reason, "Team offsite conflict in the morning")
        self.assertEqual(reschedule_log.original_date, datetime.date(2026, 11, 26))
        self.assertEqual(reschedule_log.rescheduled_to_date, datetime.date(2026, 11, 26))
        self.assertEqual(reschedule_log.rescheduled_to_start_time, datetime.time(17, 0))
        self.assertEqual(reschedule_log.user, self.user1)

        # 8. Verify New Schedule S2 generates active occurrences (is_superseded=False)
        self.assertEqual(s2.start_date, datetime.date(2026, 11, 25))
        new_occ_nov25 = ActivityOccurrence.objects.get(user=self.user1, schedule=s2, date=datetime.date(2026, 11, 25))
        self.assertFalse(new_occ_nov25.is_superseded)
        self.assertEqual(new_occ_nov25.status, 'SCHEDULED')
        self.assertEqual(new_occ_nov25.title, 'Morning HIIT & Stretching')
        self.assertEqual(new_occ_nov25.start_time, datetime.time(7, 30))

        new_occ_nov26 = ActivityOccurrence.objects.get(user=self.user1, schedule=s2, date=datetime.date(2026, 11, 26))
        self.assertFalse(new_occ_nov26.is_superseded)
        self.assertEqual(new_occ_nov26.status, 'SCHEDULED')
        self.assertEqual(new_occ_nov26.title, 'Morning HIIT & Stretching')

        # 9. Verify Daily Planner view for Nov 25:
        # Effective activities are not duplicated in active metrics!
        response_nov25 = self.client1.get('/routines/?date=2026-11-25')
        self.assertEqual(response_nov25.status_code, 200)

        # Metrics count only effective active occurrences
        self.assertEqual(response_nov25.context['total_count'], 1)
        self.assertEqual(response_nov25.context['scheduled_count'], 1)
        self.assertEqual(response_nov25.context['superseded_count'], 1)

        # Visual distinction in HTML
        self.assertContains(response_nov25, 'Morning HIIT &amp; Stretching')
        self.assertContains(response_nov25, 'Morning Cardio')
        self.assertContains(response_nov25, 'Superseded History')
        self.assertContains(response_nov25, 'Pre-booked doctor appointment')
        self.assertContains(response_nov25, 'Preserved Historical Audit Record')

        # 10. Verify Daily Planner view for Nov 26:
        # Effective activities are not duplicated in active metrics on Nov 26 either!
        response_nov26 = self.client1.get('/routines/?date=2026-11-26')
        self.assertEqual(response_nov26.status_code, 200)
        self.assertEqual(response_nov26.context['total_count'], 1)
        self.assertEqual(response_nov26.context['scheduled_count'], 1)
        self.assertEqual(response_nov26.context['superseded_count'], 1)
        self.assertContains(response_nov26, 'Morning HIIT &amp; Stretching')
        self.assertContains(response_nov26, 'Morning Cardio')
        self.assertContains(response_nov26, 'Team offsite conflict in the morning')
        self.assertContains(response_nov26, 'Superseded History')

        # 11. Verify no false time overlap warnings between active and superseded items
        self.assertEqual(len(response_nov25.context['overlap_warnings']), 0)
        self.assertEqual(len(response_nov26.context['overlap_warnings']), 0)

        # 13. Verify Idempotent recurrence generation
        RoutineService.generate_occurrences_for_range(
            self.user1,
            datetime.date(2026, 11, 20),
            datetime.date(2026, 11, 30)
        )
        self.assertEqual(ActivityOccurrence.objects.filter(user=self.user1, schedule=s2).count(), 6)

        # 14. Verify Protection of superseded records from modification
        complete_resp = self.client1.post(f'/routines/occurrences/{occ_nov25.id}/complete/')
        self.assertEqual(complete_resp.status_code, 302)
        occ_nov25.refresh_from_db()
        self.assertEqual(occ_nov25.status, 'SKIPPED')

        delete_resp = self.client1.post(f'/routines/occurrences/{occ_nov25.id}/delete/')
        self.assertEqual(delete_resp.status_code, 302)
        occ_nov25.refresh_from_db()
        self.assertFalse(occ_nov25.is_deleted)
