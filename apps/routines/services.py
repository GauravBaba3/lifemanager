import logging
from datetime import timedelta
from django.utils import timezone
from django.db import models, transaction
from django.db.models import Q
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from apps.common.services import ActivityLogger, RecycleBinService
from .models import (
    ActivityCategory,
    RoutineTemplate,
    RoutineTemplateItem,
    RecurringSchedule,
    ActivityOccurrence,
    OccurrenceOverride,
    ActivitySkipLog,
    ActivityRescheduleLog,
)

logger = logging.getLogger(__name__)


class RoutineService:
    """
    Core domain service managing Routines, Recurring Schedules, Occurrences,
    Recurrence Branching ("This and future"), Overlap Detection, Completion, and History.
    """

    # =========================================================================
    # 1. OVERLAP DETECTION UTILITIES
    # =========================================================================

    @staticmethod
    def detect_overlaps(occurrences):
        """
        Detects overlapping time slots among a collection of occurrences.
        Returns a list of warning dicts: [{'occurrence_a': ..., 'occurrence_b': ..., 'message': ...}]
        Rule: Allows overlapping activities but highlights clear warnings.
        Ignores superseded historical records so they do not conflict with active occurrences.
        """
        sorted_items = sorted(
            [o for o in occurrences if o.start_time and o.end_time and not getattr(o, 'is_superseded', False)],
            key=lambda x: (x.date, x.start_time)
        )
        overlaps = []
        for i in range(len(sorted_items)):
            for j in range(i + 1, len(sorted_items)):
                a = sorted_items[i]
                b = sorted_items[j]
                if a.date != b.date:
                    break  # Different dates, no overlap possible

                # Two activities overlap if A starts before B ends AND B starts before A ends
                if a.start_time < b.end_time and b.start_time < a.end_time:
                    overlaps.append({
                        'occurrence_a_id': str(a.id),
                        'occurrence_b_id': str(b.id),
                        'title_a': a.title,
                        'title_b': b.title,
                        'date': a.date,
                        'time_a': f"{a.start_time.strftime('%H:%M')} - {a.end_time.strftime('%H:%M')}",
                        'time_b': f"{b.start_time.strftime('%H:%M')} - {b.end_time.strftime('%H:%M')}",
                        'message': _("Time overlap between '%(title_a)s' and '%(title_b)s' on %(date)s.") % {
                            'title_a': a.title,
                            'title_b': b.title,
                            'date': a.date.strftime('%Y-%m-%d'),
                        }
                    })
        return overlaps

    @classmethod
    def check_occurrence_overlap(cls, user, date, start_time, end_time, exclude_occurrence_id=None):
        """
        Checks if a given time slot on a date overlaps with existing user occurrences.
        Returns a list of overlap warning messages.
        Excludes superseded historical records.
        """
        qs = ActivityOccurrence.objects.filter(
            user=user,
            date=date,
            is_deleted=False,
            is_superseded=False
        )
        if exclude_occurrence_id:
            qs = qs.exclude(id=exclude_occurrence_id)

        overlapping = []
        for occ in qs:
            if start_time < occ.end_time and occ.start_time < end_time:
                overlapping.append({
                    'id': str(occ.id),
                    'title': occ.title,
                    'time': f"{occ.start_time.strftime('%H:%M')} - {occ.end_time.strftime('%H:%M')}",
                    'message': _("Overlaps with '%(title)s' (%(start)s - %(end)s)") % {
                        'title': occ.title,
                        'start': occ.start_time.strftime('%H:%M'),
                        'end': occ.end_time.strftime('%H:%M'),
                    }
                })
        return overlapping

    # =========================================================================
    # 2. RECURRENCE ENGINE & OCCURRENCE GENERATION
    # =========================================================================

    @classmethod
    def is_schedule_due_on_date(cls, schedule, check_date):
        """
        Evaluates whether a schedule should produce an occurrence on a given date.
        Respects start_date, end_date, frequency, and weekday selection.
        """
        if not schedule.is_active:
            return False
        if check_date < schedule.start_date:
            return False
        if schedule.end_date and check_date > schedule.end_date:
            return False

        if schedule.frequency == 'DAILY':
            return True
        elif schedule.frequency == 'WEEKLY':
            # Default to start_date weekday or configured weekdays
            expected_days = schedule.weekdays if schedule.weekdays else [schedule.start_date.weekday()]
            return check_date.weekday() in expected_days
        elif schedule.frequency == 'CUSTOM':
            return check_date.weekday() in (schedule.weekdays or [])
        return False

    @classmethod
    @transaction.atomic
    def generate_occurrences_for_range(cls, user, start_date, end_date):
        """
        Idempotent recurrence generation engine.
        Generates occurrences for all active schedules within [start_date, end_date].
        Preserves historical completed and skipped records untouched.
        Never creates duplicates due to database unique constraint ('user', 'schedule', 'date').
        """
        schedules = RecurringSchedule.objects.filter(
            user=user,
            is_active=True,
            start_date__lte=end_date
        ).filter(
            models.Q(end_date__isnull=True) | models.Q(end_date__gte=start_date)
        )

        created_occurrences = []
        curr_date = start_date
        one_day = timedelta(days=1)

        while curr_date <= end_date:
            for sched in schedules:
                if cls.is_schedule_due_on_date(sched, curr_date):
                    # Idempotent get_or_create
                    occ, created = ActivityOccurrence.all_objects.get_or_create(
                        user=user,
                        schedule=sched,
                        date=curr_date,
                        defaults={
                            'title': sched.title,
                            'description': sched.description,
                            'category': sched.category,
                            'priority': sched.priority,
                            'start_time': sched.start_time,
                            'end_time': sched.end_time,
                            'status': 'SCHEDULED',
                            'original_schedule_title': sched.title,
                            'original_date': curr_date,
                            'original_start_time': sched.start_time,
                            'original_end_time': sched.end_time,
                        }
                    )
                    if created:
                        created_occurrences.append(occ)
            curr_date += one_day

        return created_occurrences

    # =========================================================================
    # 3. SCHEDULE MANAGEMENT & BRANCHING ("This and future")
    # =========================================================================

    @classmethod
    @transaction.atomic
    def create_schedule(cls, user, title, start_time, end_time, start_date,
                        end_date=None, frequency='DAILY', weekdays=None,
                        category=None, priority='MEDIUM', description="", template=None):
        """
        Creates a new RecurringSchedule, generates initial occurrences, and logs audit trail.
        """
        schedule = RecurringSchedule(
            user=user,
            title=title.strip(),
            description=description.strip(),
            category=category,
            priority=priority,
            start_time=start_time,
            end_time=end_time,
            start_date=start_date,
            end_date=end_date,
            frequency=frequency,
            weekdays=weekdays or [],
            template=template,
            is_active=True
        )
        schedule.save()

        # Generate occurrences for the next 30 days
        horizon_end = min(end_date, start_date + timedelta(days=30)) if end_date else start_date + timedelta(days=30)
        cls.generate_occurrences_for_range(user, start_date, horizon_end)

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='routines',
            record_id=schedule.id,
            record_title=schedule.title,
            changes={
                'frequency': frequency,
                'start_time': start_time.strftime('%H:%M'),
                'end_time': end_time.strftime('%H:%M'),
                'start_date': start_date.isoformat(),
            }
        )
        return schedule

    @classmethod
    @transaction.atomic
    def update_schedule_entire(cls, user, schedule, new_data):
        """
        Edits an entire recurring schedule.
        Updates future uncompleted occurrences to match new attributes.
        Preserves historical completed/skipped occurrences intact.
        """
        old_title = schedule.title
        old_priority = schedule.priority
        old_category_id = schedule.category_id
        old_start_time = schedule.start_time
        old_end_time = schedule.end_time

        for field, val in new_data.items():
            if hasattr(schedule, field):
                setattr(schedule, field, val)
        schedule.save()

        # Update SCHEDULED occurrences that have not been customized
        future_occs = ActivityOccurrence.objects.filter(
            user=user,
            schedule=schedule,
            status='SCHEDULED',
            is_override=False
        )
        for occ in future_occs:
            if 'title' in new_data:
                occ.title = new_data['title']
            if 'category' in new_data:
                occ.category = new_data['category']
            if 'priority' in new_data:
                occ.priority = new_data['priority']
            if 'start_time' in new_data:
                occ.start_time = new_data['start_time']
            if 'end_time' in new_data:
                occ.end_time = new_data['end_time']
            occ.save()

        changes = {'scope': 'entire_schedule'}
        if old_title != schedule.title:
            changes['old_title'] = old_title
            changes['new_title'] = schedule.title
        if old_priority != schedule.priority:
            changes['old_priority'] = old_priority
            changes['new_priority'] = schedule.priority
        if old_category_id != schedule.category_id:
            changes['category_changed'] = True
            changes['new_category'] = schedule.category.name if schedule.category else None
        if old_start_time != schedule.start_time:
            changes['old_start_time'] = old_start_time.strftime('%H:%M')
            changes['new_start_time'] = schedule.start_time.strftime('%H:%M')
        if old_end_time != schedule.end_time:
            changes['old_end_time'] = old_end_time.strftime('%H:%M')
            changes['new_end_time'] = schedule.end_time.strftime('%H:%M')

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='routines',
            record_id=schedule.id,
            record_title=schedule.title,
            changes=changes
        )
        return schedule

    @classmethod
    @transaction.atomic
    def branch_schedule_this_and_future(cls, user, occurrence, new_data):
        """
        Branching edit: "This and future" occurrences starting from occurrence.date ($D_selected$).
        1. Truncates original schedule to end_date = D_selected - 1 day.
        2. Deletes future SCHEDULED occurrences of old schedule on or after D_selected.
        3. Creates a new branched RecurringSchedule starting at D_selected with new_data.
        4. Historical completed/skipped occurrences remain attached to old schedule untouched.
        """
        old_schedule = occurrence.schedule
        if not old_schedule:
            raise ValidationError(_("Occurrence is not part of a recurring schedule."))

        d_selected = occurrence.date

        # 1. Truncate old schedule
        old_schedule.end_date = d_selected - timedelta(days=1)
        old_schedule.save()

        # 2. Delete uncompleted future occurrences of old schedule on or after d_selected
        future_uncompleted = ActivityOccurrence.objects.filter(
            user=user,
            schedule=old_schedule,
            date__gte=d_selected,
            status='SCHEDULED'
        )
        future_uncompleted.hard_delete()

        # 3. Mark remaining historical occurrences of old_schedule on or after d_selected as superseded
        # Preserves skip logs, reschedule logs, completion notes, and audit history.
        superseded_occs = ActivityOccurrence.objects.filter(
            user=user,
            schedule=old_schedule
        ).filter(
            models.Q(date__gte=d_selected) | models.Q(original_date__gte=d_selected)
        )
        for occ in superseded_occs:
            occ.is_superseded = True
            occ.save(update_fields=['is_superseded', 'updated_at'])

        # 4. Create new branched schedule starting from d_selected
        new_title = new_data.get('title', old_schedule.title)
        new_start_time = new_data.get('start_time', old_schedule.start_time)
        new_end_time = new_data.get('end_time', old_schedule.end_time)
        new_category = new_data.get('category', old_schedule.category)
        new_priority = new_data.get('priority', old_schedule.priority)
        new_frequency = new_data.get('frequency', old_schedule.frequency)
        new_weekdays = new_data.get('weekdays', old_schedule.weekdays)
        new_end_date = new_data.get('end_date', None)

        branched_schedule = RecurringSchedule(
            user=user,
            title=new_title,
            description=new_data.get('description', old_schedule.description),
            category=new_category,
            priority=new_priority,
            start_time=new_start_time,
            end_time=new_end_time,
            start_date=d_selected,
            end_date=new_end_date,
            frequency=new_frequency,
            weekdays=new_weekdays,
            is_active=True
        )
        branched_schedule.save()

        # 4. Generate occurrences for new schedule from d_selected to d_selected + 30 days
        horizon_end = min(new_end_date, d_selected + timedelta(days=30)) if new_end_date else d_selected + timedelta(days=30)
        cls.generate_occurrences_for_range(user, d_selected, horizon_end)

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='routines',
            record_id=old_schedule.id,
            record_title=old_schedule.title,
            changes={
                'branch_event': 'truncated_at_branch',
                'branched_at': d_selected.isoformat(),
                'new_end_date': old_schedule.end_date.isoformat(),
                'branched_into_schedule_id': str(branched_schedule.id)
            }
        )

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='routines',
            record_id=branched_schedule.id,
            record_title=branched_schedule.title,
            changes={
                'branch_event': 'created_from_branch',
                'start_date': d_selected.isoformat(),
                'priority': branched_schedule.priority,
                'frequency': branched_schedule.frequency,
                'start_time': branched_schedule.start_time.strftime('%H:%M'),
                'end_time': branched_schedule.end_time.strftime('%H:%M'),
                'branched_from_schedule_id': str(old_schedule.id)
            }
        )
        return branched_schedule

    @classmethod
    @transaction.atomic
    def override_single_occurrence(cls, user, occurrence, custom_title=None,
                                   custom_start_time=None, custom_end_time=None,
                                   custom_priority=None, notes=""):
        """
        Modifies "This occurrence only".
        Creates/updates OccurrenceOverride and marks occurrence.is_override = True.
        """
        old_title = occurrence.title
        old_priority = occurrence.priority
        old_start = occurrence.start_time
        old_end = occurrence.end_time

        override, _ = OccurrenceOverride.objects.get_or_create(
            occurrence=occurrence,
            user=user,
            defaults={
                'custom_title': custom_title or occurrence.title,
                'custom_start_time': custom_start_time or occurrence.start_time,
                'custom_end_time': custom_end_time or occurrence.end_time,
                'custom_priority': custom_priority or occurrence.priority,
                'notes': notes,
            }
        )
        if custom_title:
            override.custom_title = custom_title
            occurrence.title = custom_title
        if custom_start_time:
            override.custom_start_time = custom_start_time
            occurrence.start_time = custom_start_time
        if custom_end_time:
            override.custom_end_time = custom_end_time
            occurrence.end_time = custom_end_time
        if custom_priority:
            override.custom_priority = custom_priority
            occurrence.priority = custom_priority
        if notes:
            override.notes = notes

        override.save()
        occurrence.is_override = True
        occurrence.save()

        changes = {'scope': 'this_occurrence_only', 'override': True}
        if custom_title and custom_title != old_title:
            changes['old_title'] = old_title
            changes['new_title'] = custom_title
        if custom_priority and custom_priority != old_priority:
            changes['old_priority'] = old_priority
            changes['new_priority'] = custom_priority
        if custom_start_time and custom_start_time != old_start:
            changes['old_start_time'] = old_start.strftime('%H:%M')
            changes['new_start_time'] = custom_start_time.strftime('%H:%M')
        if custom_end_time and custom_end_time != old_end:
            changes['old_end_time'] = old_end.strftime('%H:%M')
            changes['new_end_time'] = custom_end_time.strftime('%H:%M')

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='routines',
            record_id=occurrence.id,
            record_title=occurrence.title,
            changes=changes
        )
        return occurrence

    # =========================================================================
    # 4. OCCURRENCE LIFECYCLE: COMPLETION, SKIPPING, RESCHEDULING
    # =========================================================================

    @classmethod
    @transaction.atomic
    def complete_occurrence(cls, user, occurrence, notes=""):
        """
        Marks an activity occurrence as COMPLETED with timestamp and completion notes.
        Rule: Completion and skipping remain completely separate statuses.
        """
        if occurrence.user_id != user.pk:
            raise PermissionError(_("Cannot modify activities belonging to another account."))

        occurrence.status = 'COMPLETED'
        occurrence.completed_at = timezone.now()
        if notes:
            occurrence.completion_notes = notes.strip()
        occurrence.save()

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='routines',
            record_id=occurrence.id,
            record_title=occurrence.title,
            changes={'status': 'COMPLETED', 'completed_at': occurrence.completed_at.isoformat()}
        )
        return occurrence

    @classmethod
    @transaction.atomic
    def skip_occurrence(cls, user, occurrence, reason=""):
        """
        Marks an activity occurrence as SKIPPED and records an ActivitySkipLog.
        Rule: Never automatically moves unfinished activities to the next day.
        """
        if occurrence.user_id != user.pk:
            raise PermissionError(_("Cannot modify activities belonging to another account."))

        occurrence.status = 'SKIPPED'
        occurrence.save()

        skip_log = ActivitySkipLog.objects.create(
            occurrence=occurrence,
            user=user,
            date=occurrence.date,
            reason=reason.strip(),
            activity_title_snapshot=occurrence.title
        )

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='routines',
            record_id=occurrence.id,
            record_title=occurrence.title,
            changes={'status': 'SKIPPED', 'reason': reason.strip()}
        )
        return occurrence, skip_log

    @classmethod
    @transaction.atomic
    def reschedule_occurrence(cls, user, occurrence, new_date, new_start_time, new_end_time, reason=""):
        """
        Reschedules an activity to a new date and time.
        Preserves original scheduled date and time in ActivityRescheduleLog.
        Returns (occurrence, reschedule_log, overlap_warnings).
        """
        if occurrence.user_id != user.pk:
            raise PermissionError(_("Cannot modify activities belonging to another account."))

        if new_start_time >= new_end_time:
            raise ValidationError({'new_end_time': _("End time must be after start time.")})

        if occurrence.schedule and new_date != occurrence.date:
            if ActivityOccurrence.objects.filter(user=user, schedule=occurrence.schedule, date=new_date).exclude(id=occurrence.id).exists():
                raise ValidationError({'new_date': _("An occurrence for this recurring schedule already exists on the selected date.")})

        # Check for potential time overlaps on target date
        warnings = cls.check_occurrence_overlap(
            user=user,
            date=new_date,
            start_time=new_start_time,
            end_time=new_end_time,
            exclude_occurrence_id=occurrence.id
        )

        reschedule_log = ActivityRescheduleLog.objects.create(
            occurrence=occurrence,
            user=user,
            original_date=occurrence.date,
            original_start_time=occurrence.start_time,
            original_end_time=occurrence.end_time,
            rescheduled_to_date=new_date,
            rescheduled_to_start_time=new_start_time,
            rescheduled_to_end_time=new_end_time,
            reason=reason.strip(),
            activity_title_snapshot=occurrence.title
        )

        occurrence.date = new_date
        occurrence.start_time = new_start_time
        occurrence.end_time = new_end_time
        occurrence.status = 'RESCHEDULED'
        occurrence.save()

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='routines',
            record_id=occurrence.id,
            record_title=occurrence.title,
            changes={
                'status': 'RESCHEDULED',
                'new_date': new_date.isoformat(),
                'new_time': f"{new_start_time.strftime('%H:%M')} - {new_end_time.strftime('%H:%M')}",
                'reason': reason.strip()
            }
        )
        return occurrence, reschedule_log, warnings

    # =========================================================================
    # 5. ROUTINE TEMPLATES & BATCH APPLICATION
    # =========================================================================

    @classmethod
    @transaction.atomic
    def apply_template_to_date(cls, user, template, target_date):
        """
        Applies a RoutineTemplate to a specific target date.
        Generates individual occurrences for each item in the template.
        Identifies and returns all time overlap warnings among generated and existing items.
        """
        if template.user_id != user.pk:
            raise PermissionError(_("Cannot access routine template belonging to another account."))

        items = template.items.all().order_by('start_time')
        generated = []
        for item in items:
            occ = ActivityOccurrence.objects.create(
                user=user,
                title=item.title,
                category=item.category,
                priority=item.priority,
                date=target_date,
                start_time=item.start_time,
                end_time=item.end_time,
                status='SCHEDULED',
                original_schedule_title=f"[Template: {template.title}] {item.title}",
                original_date=target_date,
                original_start_time=item.start_time,
                original_end_time=item.end_time
            )
            generated.append(occ)

            ActivityLogger.log(
                user=user,
                action='CREATE',
                module_name='routines',
                record_id=occ.id,
                record_title=occ.title,
                changes={'applied_from_template': template.title, 'date': target_date.isoformat()}
            )

        # Check overlaps on target date
        day_occurrences = ActivityOccurrence.objects.filter(user=user, date=target_date, is_deleted=False)
        overlap_warnings = cls.detect_overlaps(day_occurrences)

        return generated, overlap_warnings
