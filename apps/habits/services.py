import logging
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from apps.common.services import ActivityLogger, RecycleBinService
from apps.common.models import RecycleBinItem
from .models import (
    HabitCategory,
    Habit,
    HabitScheduleRule,
    HabitLog,
    HabitRescheduleLog,
)

logger = logging.getLogger(__name__)


def get_user_timezone(user):
    """
    Returns the ZoneInfo object configured on user.settings.timezone,
    falling back gracefully to Asia/Kolkata.
    """
    tz_name = 'Asia/Kolkata'
    if user is not None:
        settings_obj = getattr(user, 'settings', None)
        if settings_obj and settings_obj.timezone:
            tz_name = settings_obj.timezone
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return ZoneInfo('Asia/Kolkata')


def get_user_today(user, reference_now=None):
    """
    Determines the user's current calendar date according to their configured timezone.
    Prevents premature missed markings across UTC/local midnight boundaries.
    """
    now_utc = reference_now or timezone.now()
    if timezone.is_naive(now_utc):
        now_utc = timezone.make_aware(now_utc, ZoneInfo('UTC'))
    user_tz = get_user_timezone(user)
    return now_utc.astimezone(user_tz).date()


class HabitService:
    """
    Domain service orchestrating Habit CRUD, Effective-Date Recurrence Schedules,
    Manual Completion, Flexible Skip Tracking, Timezone-Aware Missed Handling,
    Scheduled-Only Streak Calculations, Analytics, and Historical Integrity.
    """

    # =========================================================================
    # 1. HABIT CATEGORY MANAGEMENT
    # =========================================================================

    @classmethod
    @transaction.atomic
    def create_category(cls, user, name, description="", color="#10B981", icon="repeat"):
        cat = HabitCategory(
            user=user,
            name=name.strip(),
            description=description.strip(),
            color=color.strip(),
            icon=icon.strip() or "repeat"
        )
        cat.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='habits',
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
    def update_category(cls, user, category, name, description="", color="#10B981", icon="repeat"):
        if category.user_id != user.pk:
            raise PermissionError(_("Cannot modify habit categories belonging to another account."))

        old_name = category.name
        old_desc = category.description or ""
        old_color = category.color
        old_icon = category.icon

        category.name = name.strip()
        category.description = description.strip()
        category.color = color.strip()
        category.icon = icon.strip() or "repeat"
        category.save()

        # Keep active snapshot aligned if category renamed
        if category.name != old_name:
            Habit.all_objects.filter(category=category, user=user).update(category_name_snapshot=category.name)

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
            module_name='habits',
            record_id=category.id,
            record_title=category.name,
            changes=changes
        )
        return category

    @classmethod
    @transaction.atomic
    def delete_category(cls, user, category):
        """
        Safely deletes a HabitCategory while preserving historical category name snapshots
        on both habits (active & soft-deleted) and existing HabitLogs.
        """
        if category.user_id != user.pk:
            raise PermissionError(_("Cannot delete habit categories belonging to another account."))

        cat_id = category.id
        cat_name = category.name

        # Preserve snapshot before SET_NULL clears category foreign keys
        habits_qs = Habit.all_objects.filter(user=user, category=category)
        unlinked_count = habits_qs.count()
        habit_ids = list(habits_qs.values_list('pk', flat=True))
        if habit_ids:
            Habit.all_objects.filter(pk__in=habit_ids, user=user).update(category_name_snapshot=cat_name)
            HabitLog.objects.filter(
                user=user,
                habit_id__in=habit_ids,
                category_name_snapshot=''
            ).update(category_name_snapshot=cat_name)

        category.delete()

        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='habits',
            record_id=cat_id,
            record_title=cat_name,
            changes={'deleted': True, 'unlinked_habits_count': unlinked_count}
        )
        return True

    # =========================================================================
    # 2. SCHEDULE EVALUATION & EFFECTIVE-DATE RULE ENGINE
    # =========================================================================

    @staticmethod
    def _rule_for_date_from_list(habit, target_date, rules):
        matching = [
            r for r in rules
            if r.effective_from <= target_date and (r.effective_to is None or r.effective_to >= target_date)
        ]
        if not matching:
            return None
        matching.sort(key=lambda r: (r.effective_from, r.created_at), reverse=True)
        return matching[0]

    @classmethod
    def get_active_rule_for_date(cls, habit, target_date):
        return habit.schedule_rules.filter(
            effective_from__lte=target_date
        ).filter(
            Q(effective_to__isnull=True) | Q(effective_to__gte=target_date)
        ).order_by('-effective_from', '-created_at').first()

    @classmethod
    def _is_rule_scheduled_on_date(cls, habit, target_date, rules_list=None):
        """
        Determines whether target_date matches the habit's recurring schedule rules
        only (ignoring one-time occurrence reschedules), bounded by start_date/end_date.
        """
        if not habit or habit.start_date is None:
            return False
        if target_date < habit.start_date:
            return False
        if habit.end_date and target_date > habit.end_date:
            return False

        if rules_list is not None:
            rule = cls._rule_for_date_from_list(habit, target_date, rules_list)
        else:
            rule = cls.get_active_rule_for_date(habit, target_date)

        if rule is not None:
            return rule.is_date_scheduled(target_date)

        # Fallback if no explicit rule rows exist
        if habit.frequency == 'DAILY':
            return True
        if habit.frequency == 'WEEKLY':
            return target_date.weekday() in (habit.weekdays or [])
        if habit.frequency == 'CUSTOM':
            cfg = habit.schedule_config or {}
            interval_days = cfg.get('interval_days')
            if interval_days:
                if (target_date - habit.start_date).days % int(interval_days) != 0:
                    return False
                if habit.weekdays:
                    return target_date.weekday() in habit.weekdays
                return True
            return target_date.weekday() in (habit.weekdays or [])
        return False

    @classmethod
    def is_scheduled_on_date(cls, habit, target_date, rules_list=None, log=None, rescheduled_in_dates=None):
        """
        Determines whether a habit has an active scheduled obligation on target_date.
        Accounts for both versioned recurring HabitScheduleRules and one-time occurrence
        reschedules (vacating original_date and activating rescheduled_to_date).
        """
        if not habit or habit.start_date is None:
            return False
        if target_date < habit.start_date:
            return False
        if habit.end_date and target_date > habit.end_date:
            return False

        day_log = log if log is not None else HabitLog.objects.filter(habit=habit, date=target_date).first()
        if day_log is not None and day_log.status == 'RESCHEDULED':
            return False

        if rescheduled_in_dates is not None:
            if target_date in rescheduled_in_dates:
                return True
        elif HabitRescheduleLog.objects.filter(
            habit=habit,
            rescheduled_to_date=target_date,
            is_active=True
        ).exists():
            return True

        return cls._is_rule_scheduled_on_date(habit, target_date, rules_list=rules_list)

    @classmethod
    def get_schedule_snapshot_for_date(cls, habit, target_date):
        rule = cls.get_active_rule_for_date(habit, target_date)
        if rule:
            return {
                'frequency': rule.frequency,
                'weekdays': list(rule.weekdays or []),
                'schedule_config': rule.custom_pattern or {},
                'effective_from': rule.effective_from.isoformat(),
            }
        return {
            'frequency': habit.frequency,
            'weekdays': list(habit.weekdays or []),
            'schedule_config': habit.schedule_config or {},
            'effective_from': habit.start_date.isoformat() if habit.start_date else None,
        }

    # =========================================================================
    # 3. HABIT CREATION, EFFECTIVE-DATE EDITING, ARCHIVE & DELETE/RESTORE
    # =========================================================================

    @classmethod
    @transaction.atomic
    def create_habit(
        cls,
        user,
        title,
        description="",
        category=None,
        frequency='DAILY',
        weekdays=None,
        schedule_config=None,
        start_date=None,
        end_date=None,
    ):
        eff_start = start_date or get_user_today(user)
        normalized_days = Habit._normalize_weekdays(weekdays) if weekdays else []
        if frequency == 'DAILY':
            normalized_days = []

        habit = Habit(
            user=user,
            title=title.strip(),
            description=description.strip(),
            category=category,
            category_name_snapshot=category.name if category else "",
            frequency=frequency,
            weekdays=normalized_days,
            schedule_config=schedule_config or {},
            start_date=eff_start,
            end_date=end_date,
        )
        habit.save()

        HabitScheduleRule.objects.create(
            user=user,
            habit=habit,
            original_habit_id=habit.pk,
            habit_title_snapshot=habit.title,
            frequency=habit.frequency,
            weekdays=list(habit.weekdays),
            custom_pattern=habit.schedule_config or {},
            effective_from=habit.start_date,
            effective_to=None,
            anchor_date=habit.start_date,
        )

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='habits',
            record_id=habit.id,
            record_title=habit.title,
            changes={
                'frequency': habit.frequency,
                'weekdays': habit.weekdays,
                'category': category.name if category else None,
                'category_id': str(category.id) if category else None,
                'start_date': habit.start_date.isoformat(),
                'end_date': habit.end_date.isoformat() if habit.end_date else None,
            }
        )
        return habit

    @classmethod
    @transaction.atomic
    def update_habit(cls, user, habit, new_data, effective_date=None):
        """
        Updates habit properties. When frequency/weekdays/schedule_config change,
        applies an effective-date schedule rule branch so historical schedule expectations
        and completion/skip/missed logs remain historically accurate.
        """
        if habit.user_id != user.pk:
            raise PermissionError(_("Cannot modify habits belonging to another account."))

        db_habit = Habit.all_objects.select_related('category').get(pk=habit.pk)
        old_title = db_habit.title
        old_desc = db_habit.description or ""
        old_cat_id = db_habit.category_id
        old_cat_name = db_habit.effective_category_name
        old_freq = db_habit.frequency
        old_weekdays = list(db_habit.weekdays or [])
        old_config = dict(db_habit.schedule_config or {})
        old_start = db_habit.start_date
        old_end = db_habit.end_date

        for field, val in new_data.items():
            if hasattr(habit, field) and field not in ('user', 'is_deleted', 'deleted_at'):
                setattr(habit, field, val)

        habit.save()

        schedule_changed = (
            habit.frequency != old_freq
            or list(habit.weekdays or []) != old_weekdays
            or dict(habit.schedule_config or {}) != old_config
            or habit.start_date != old_start
        )

        applied_eff_date = None
        if schedule_changed:
            user_today = get_user_today(user)
            applied_eff_date = effective_date or max(user_today, habit.start_date)
            if applied_eff_date < habit.start_date:
                raise ValidationError({
                    'effective_date': _("Effective date cannot precede the habit's start date.")
                })

            # Close or trim overlapping rules safely without rewriting earlier history
            existing_rules = list(HabitScheduleRule.objects.filter(habit=habit, user=user).order_by('effective_from'))
            for rule in existing_rules:
                if rule.effective_from >= applied_eff_date:
                    rule.delete()
                elif rule.effective_to is None or rule.effective_to >= applied_eff_date:
                    rule.effective_to = applied_eff_date - timedelta(days=1)
                    rule.save(update_fields=['effective_to', 'updated_at'])

            HabitScheduleRule.objects.create(
                user=user,
                habit=habit,
                original_habit_id=habit.pk,
                habit_title_snapshot=habit.title,
                frequency=habit.frequency,
                weekdays=list(habit.weekdays or []),
                custom_pattern=habit.schedule_config or {},
                effective_from=applied_eff_date,
                effective_to=None,
                anchor_date=applied_eff_date,
            )

        changes = {}
        if habit.title != old_title:
            changes['title'] = {'old': old_title, 'new': habit.title}
        if (habit.description or "") != old_desc:
            changes['description'] = {'old': old_desc, 'new': habit.description or ""}
        if habit.category_id != old_cat_id:
            changes['category'] = {
                'old': old_cat_name,
                'new': habit.category.name if habit.category else None,
                'old_id': str(old_cat_id) if old_cat_id else None,
                'new_id': str(habit.category_id) if habit.category_id else None,
            }
        if habit.frequency != old_freq:
            changes['frequency'] = {'old': old_freq, 'new': habit.frequency}
        if list(habit.weekdays or []) != old_weekdays:
            changes['weekdays'] = {'old': old_weekdays, 'new': list(habit.weekdays or [])}
        if dict(habit.schedule_config or {}) != old_config:
            changes['schedule_config'] = {'old': old_config, 'new': dict(habit.schedule_config or {})}
        if habit.start_date != old_start:
            changes['start_date'] = {
                'old': old_start.isoformat() if old_start else None,
                'new': habit.start_date.isoformat() if habit.start_date else None,
            }
        if habit.end_date != old_end:
            changes['end_date'] = {
                'old': old_end.isoformat() if old_end else None,
                'new': habit.end_date.isoformat() if habit.end_date else None,
            }
        if applied_eff_date:
            changes['effective_date'] = applied_eff_date.isoformat()
            changes['anchor_date'] = applied_eff_date.isoformat()

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='habits',
            record_id=habit.id,
            record_title=habit.title,
            changes=changes
        )
        return habit

    @classmethod
    @transaction.atomic
    def archive_habit(cls, user, habit):
        if habit.user_id != user.pk:
            raise PermissionError(_("Cannot archive habits belonging to another account."))
        old_val = habit.is_archived
        habit.is_archived = True
        habit.save()

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='habits',
            record_id=habit.id,
            record_title=habit.title,
            changes={'is_archived': {'old': old_val, 'new': True}}
        )
        return habit

    @classmethod
    @transaction.atomic
    def unarchive_habit(cls, user, habit):
        if habit.user_id != user.pk:
            raise PermissionError(_("Cannot unarchive habits belonging to another account."))
        old_val = habit.is_archived
        habit.is_archived = False
        habit.save()

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='habits',
            record_id=habit.id,
            record_title=habit.title,
            changes={'is_archived': {'old': old_val, 'new': False}}
        )
        return habit

    @classmethod
    @transaction.atomic
    def delete_habit(cls, user, habit):
        """
        Soft-deletes a habit via RecycleBinService while syncing historical snapshots
        on all existing HabitLogs and HabitScheduleRules.
        """
        if habit.user_id != user.pk:
            raise PermissionError(_("Cannot delete habits belonging to another account."))

        habit.sync_historical_snapshots()
        return RecycleBinService.soft_delete(
            instance=habit,
            user=user,
            module_name='habits',
            record_title=habit.title,
            original_path=habit.effective_category_name or ""
        )

    @classmethod
    @transaction.atomic
    def restore_habit(cls, user, bin_item):
        """
        Restores a soft-deleted habit via RecycleBinService without creating duplicate logs.
        """
        if bin_item.user_id != user.pk:
            raise PermissionError(_("Cannot restore habits belonging to another account."))
        return RecycleBinService.restore(bin_item, user)

    # =========================================================================
    # 4. MANUAL COMPLETION, SKIP, UNDO & MISSED HANDLING
    # =========================================================================

    @classmethod
    @transaction.atomic
    def complete_habit(cls, user, habit, target_date=None, notes="", reference_now=None):
        """
        Manually marks a scheduled habit occurrence as COMPLETED.
        Prevents completion on unscheduled dates and prevents duplicate records per (habit, date).
        """
        if habit.user_id != user.pk:
            raise PermissionError(_("Cannot modify habits belonging to another account."))
        if habit.is_deleted:
            raise ValidationError(_("Cannot record completion for a deleted habit."))

        eff_date = target_date or get_user_today(user, reference_now=reference_now)
        existing = HabitLog.objects.filter(habit=habit, date=eff_date).first()
        if existing and existing.status == 'RESCHEDULED':
            raise ValidationError(
                _("Occurrence on %(date)s was rescheduled to %(new_date)s.") % {
                    'date': eff_date.isoformat(),
                    'new_date': existing.rescheduled_to_date.isoformat() if existing.rescheduled_to_date else _('another date'),
                }
            )
        if not cls.is_scheduled_on_date(habit, eff_date, log=existing):
            raise ValidationError(
                _("Habit '%(title)s' is not scheduled on %(date)s.") % {
                    'title': habit.title,
                    'date': eff_date.isoformat(),
                }
            )

        if existing and existing.status == 'COMPLETED':
            raise ValidationError(
                _("Habit '%(title)s' is already marked completed for %(date)s.") % {
                    'title': habit.title,
                    'date': eff_date.isoformat(),
                }
            )

        old_status = existing.status if existing else 'PENDING'
        snap = cls.get_schedule_snapshot_for_date(habit, eff_date)
        now_ts = reference_now or timezone.now()
        clean_notes = notes.strip()

        log, created = HabitLog.objects.update_or_create(
            habit=habit,
            date=eff_date,
            defaults={
                'user': user,
                'original_habit_id': habit.pk,
                'status': 'COMPLETED',
                'completed_at': now_ts,
                'completion_notes': clean_notes,
                'skipped_at': None,
                'skip_reason': '',
                'missed_marked_at': None,
                'habit_title_snapshot': habit.title,
                'category_name_snapshot': habit.effective_category_name or "",
                'frequency_snapshot': snap['frequency'],
                'weekdays_snapshot': snap['weekdays'],
                'schedule_snapshot': snap,
            }
        )

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='habits',
            record_id=habit.id,
            record_title=habit.title,
            changes={
                'log_id': str(log.id),
                'date': eff_date.isoformat(),
                'status': {'old': old_status, 'new': 'COMPLETED'},
                'completed_at': now_ts.isoformat(),
                'has_notes': bool(clean_notes),
            }
        )
        return log

    @classmethod
    @transaction.atomic
    def undo_completion(cls, user, habit, target_date=None, reference_now=None):
        """
        Reverts a COMPLETED habit occurrence back to PENDING (today/future)
        or MISSED (if the applicable day has already ended in the user's timezone).
        """
        if habit.user_id != user.pk:
            raise PermissionError(_("Cannot modify habits belonging to another account."))

        user_today = get_user_today(user, reference_now=reference_now)
        eff_date = target_date or user_today
        log = HabitLog.objects.filter(habit=habit, date=eff_date, user=user).first()
        if not log or log.status != 'COMPLETED':
            raise ValidationError(_("No completed occurrence found to undo for %(date)s.") % {'date': eff_date.isoformat()})

        new_status = 'PENDING' if eff_date >= user_today else 'MISSED'
        now_ts = reference_now or timezone.now()

        log.status = new_status
        log.completed_at = None
        log.completion_notes = ''
        log.missed_marked_at = now_ts if new_status == 'MISSED' else None
        log.save()

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='habits',
            record_id=habit.id,
            record_title=habit.title,
            changes={
                'log_id': str(log.id),
                'date': eff_date.isoformat(),
                'status': {'old': 'COMPLETED', 'new': new_status},
                'action_detail': 'undo_completion',
            }
        )
        return log

    @classmethod
    @transaction.atomic
    def skip_habit(cls, user, habit, target_date=None, reason="", reference_now=None):
        """
        Intentionally marks a scheduled habit occurrence as SKIPPED with optional reason.
        Skipped occurrences are tracked separately and never counted as completed.
        """
        if habit.user_id != user.pk:
            raise PermissionError(_("Cannot modify habits belonging to another account."))
        if habit.is_deleted:
            raise ValidationError(_("Cannot skip a deleted habit."))

        eff_date = target_date or get_user_today(user, reference_now=reference_now)
        existing = HabitLog.objects.filter(habit=habit, date=eff_date).first()
        if existing and existing.status == 'RESCHEDULED':
            raise ValidationError(
                _("Occurrence on %(date)s was rescheduled to %(new_date)s.") % {
                    'date': eff_date.isoformat(),
                    'new_date': existing.rescheduled_to_date.isoformat() if existing.rescheduled_to_date else _('another date'),
                }
            )
        if not cls.is_scheduled_on_date(habit, eff_date, log=existing):
            raise ValidationError(
                _("Habit '%(title)s' is not scheduled on %(date)s.") % {
                    'title': habit.title,
                    'date': eff_date.isoformat(),
                }
            )

        old_status = existing.status if existing else 'PENDING'
        snap = cls.get_schedule_snapshot_for_date(habit, eff_date)
        now_ts = reference_now or timezone.now()
        clean_reason = reason.strip()

        log, _created = HabitLog.objects.update_or_create(
            habit=habit,
            date=eff_date,
            defaults={
                'user': user,
                'original_habit_id': habit.pk,
                'status': 'SKIPPED',
                'skipped_at': now_ts,
                'skip_reason': clean_reason,
                'completed_at': None,
                'completion_notes': '',
                'missed_marked_at': None,
                'habit_title_snapshot': habit.title,
                'category_name_snapshot': habit.effective_category_name or "",
                'frequency_snapshot': snap['frequency'],
                'weekdays_snapshot': snap['weekdays'],
                'schedule_snapshot': snap,
            }
        )

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='habits',
            record_id=habit.id,
            record_title=habit.title,
            changes={
                'log_id': str(log.id),
                'date': eff_date.isoformat(),
                'status': {'old': old_status, 'new': 'SKIPPED'},
                'skipped_at': now_ts.isoformat(),
                'has_reason': bool(clean_reason),
            }
        )
        return log

    @classmethod
    @transaction.atomic
    def restore_from_skip(cls, user, habit, target_date=None, reference_now=None):
        """
        Restores a SKIPPED habit occurrence back to PENDING (if active day/future)
        or MISSED (if past day).
        """
        if habit.user_id != user.pk:
            raise PermissionError(_("Cannot modify habits belonging to another account."))

        user_today = get_user_today(user, reference_now=reference_now)
        eff_date = target_date or user_today
        log = HabitLog.objects.filter(habit=habit, date=eff_date, user=user).first()
        if not log or log.status != 'SKIPPED':
            raise ValidationError(_("No skipped occurrence found to restore for %(date)s.") % {'date': eff_date.isoformat()})

        new_status = 'PENDING' if eff_date >= user_today else 'MISSED'
        now_ts = reference_now or timezone.now()

        log.status = new_status
        log.skipped_at = None
        log.skip_reason = ''
        log.missed_marked_at = now_ts if new_status == 'MISSED' else None
        log.save()

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='habits',
            record_id=habit.id,
            record_title=habit.title,
            changes={
                'log_id': str(log.id),
                'date': eff_date.isoformat(),
                'status': {'old': 'SKIPPED', 'new': new_status},
                'action_detail': 'restore_from_skip',
            }
        )
        return log

    @classmethod
    @transaction.atomic
    def reschedule_occurrence(cls, user, habit, original_date, new_date, reason="", reference_now=None):
        """
        Reschedules an individual scheduled habit occurrence from original_date to new_date
        without altering the underlying HabitScheduleRule or future recurring occurrences.
        Vacates original_date (status='RESCHEDULED') and activates new_date ('PENDING') so
        analytics and streaks treat both dates strictly as ONE obligation total.
        """
        if habit.user_id != user.pk:
            raise PermissionError(_("Cannot modify habits belonging to another account."))
        if habit.is_deleted:
            raise ValidationError(_("Cannot reschedule occurrences of a deleted habit."))
        if new_date == original_date:
            raise ValidationError({'new_date': _("New rescheduled date must differ from the original scheduled date.")})
        if new_date < habit.start_date:
            raise ValidationError({'new_date': _("Cannot reschedule an occurrence before the habit's start date.")})
        if habit.end_date and new_date > habit.end_date:
            raise ValidationError({'new_date': _("Cannot reschedule an occurrence after the habit's end date.")})

        orig_log = HabitLog.objects.filter(habit=habit, date=original_date).first()
        if orig_log and orig_log.status == 'COMPLETED':
            raise ValidationError(_("Cannot reschedule a completed occurrence. Undo completion first."))
        if orig_log and orig_log.status == 'SKIPPED':
            raise ValidationError(_("Cannot reschedule a skipped occurrence. Restore from skip first."))
        if orig_log and orig_log.status == 'RESCHEDULED':
            raise ValidationError(
                _("Occurrence on %(date)s has already been rescheduled to %(dest)s.") % {
                    'date': original_date.isoformat(),
                    'dest': orig_log.rescheduled_to_date.isoformat() if orig_log.rescheduled_to_date else _('another date'),
                }
            )
        if not cls.is_scheduled_on_date(habit, original_date, log=orig_log):
            raise ValidationError(
                _("Habit '%(title)s' is not scheduled on %(date)s.") % {
                    'title': habit.title,
                    'date': original_date.isoformat(),
                }
            )

        dest_log = HabitLog.objects.filter(habit=habit, date=new_date).first()
        if cls.is_scheduled_on_date(habit, new_date, log=dest_log) or (dest_log and dest_log.status != 'PENDING'):
            raise ValidationError({
                'new_date': _("%(date)s already has an active scheduled or recorded occurrence for this habit.") % {
                    'date': new_date.isoformat()
                }
            })

        old_status = orig_log.status if orig_log else 'PENDING'
        prior_inbound = HabitRescheduleLog.objects.filter(
            habit=habit,
            rescheduled_to_date=original_date,
            is_active=True
        ).first()
        if prior_inbound:
            snap = prior_inbound.original_schedule_snapshot or cls.get_schedule_snapshot_for_date(habit, original_date)
            prior_inbound.is_active = False
            prior_inbound.save(update_fields=['is_active', 'updated_at'])
        else:
            snap = cls.get_schedule_snapshot_for_date(habit, original_date)

        now_ts = reference_now or timezone.now()
        clean_reason = reason.strip()

        vacated_log, _c1 = HabitLog.objects.update_or_create(
            habit=habit,
            date=original_date,
            defaults={
                'user': user,
                'original_habit_id': habit.pk,
                'status': 'RESCHEDULED',
                'rescheduled_to_date': new_date,
                'rescheduled_at': now_ts,
                'reschedule_reason': clean_reason,
                'completed_at': None,
                'completion_notes': '',
                'skipped_at': None,
                'skip_reason': '',
                'missed_marked_at': None,
                'habit_title_snapshot': habit.title,
                'category_name_snapshot': habit.effective_category_name or "",
                'frequency_snapshot': snap.get('frequency', habit.frequency),
                'weekdays_snapshot': list(snap.get('weekdays') or []),
                'schedule_snapshot': snap,
            }
        )

        target_log, _c2 = HabitLog.objects.update_or_create(
            habit=habit,
            date=new_date,
            defaults={
                'user': user,
                'original_habit_id': habit.pk,
                'status': 'PENDING',
                'rescheduled_from_date': original_date,
                'rescheduled_to_date': None,
                'rescheduled_at': now_ts,
                'reschedule_reason': clean_reason,
                'completed_at': None,
                'completion_notes': '',
                'skipped_at': None,
                'skip_reason': '',
                'missed_marked_at': None,
                'habit_title_snapshot': habit.title,
                'category_name_snapshot': habit.effective_category_name or "",
                'frequency_snapshot': snap.get('frequency', habit.frequency),
                'weekdays_snapshot': list(snap.get('weekdays') or []),
                'schedule_snapshot': snap,
            }
        )

        reschedule_log = HabitRescheduleLog.objects.create(
            user=user,
            habit=habit,
            habit_log=vacated_log,
            original_habit_id=habit.pk,
            habit_title_snapshot=habit.title,
            original_date=original_date,
            rescheduled_to_date=new_date,
            reason=clean_reason,
            rescheduled_at=now_ts,
            original_frequency=snap.get('frequency', habit.frequency),
            original_weekdays=list(snap.get('weekdays') or []),
            original_schedule_snapshot=snap,
            is_active=True,
        )

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='habits',
            record_id=habit.id,
            record_title=habit.title,
            changes={
                'reschedule_log_id': str(reschedule_log.id),
                'original_date': original_date.isoformat(),
                'new_date': new_date.isoformat(),
                'status': {'old': old_status, 'new': 'RESCHEDULED'},
                'rescheduled_at': now_ts.isoformat(),
                'has_reason': bool(clean_reason),
            }
        )
        return target_log, reschedule_log

    @classmethod
    @transaction.atomic
    def mark_missed(cls, user, habit, target_date, reference_now=None):
        """
        Marks an elapsed scheduled habit occurrence as MISSED.
        Strictly prohibits prematurely marking today or future dates as missed.
        """
        if habit.user_id != user.pk:
            raise PermissionError(_("Cannot modify habits belonging to another account."))

        user_today = get_user_today(user, reference_now=reference_now)
        if target_date >= user_today:
            raise ValidationError(
                _("Cannot mark %(date)s as missed while the user's configured day (%(today)s) is still active.") % {
                    'date': target_date.isoformat(),
                    'today': user_today.isoformat(),
                }
            )

        if not cls.is_scheduled_on_date(habit, target_date):
            raise ValidationError(
                _("Habit '%(title)s' was not scheduled on %(date)s.") % {
                    'title': habit.title,
                    'date': target_date.isoformat(),
                }
            )

        existing = HabitLog.objects.filter(habit=habit, date=target_date, user=user).first()
        if existing and existing.status in ('COMPLETED', 'SKIPPED', 'MISSED'):
            return existing

        snap = cls.get_schedule_snapshot_for_date(habit, target_date)
        now_ts = reference_now or timezone.now()
        log, _created = HabitLog.objects.update_or_create(
            habit=habit,
            date=target_date,
            defaults={
                'user': user,
                'original_habit_id': habit.pk,
                'status': 'MISSED',
                'missed_marked_at': now_ts,
                'habit_title_snapshot': habit.title,
                'category_name_snapshot': habit.effective_category_name or "",
                'frequency_snapshot': snap['frequency'],
                'weekdays_snapshot': snap['weekdays'],
                'schedule_snapshot': snap,
            }
        )
        return log

    @classmethod
    @transaction.atomic
    def sync_missed_occurrences(cls, user, habit=None, lookback_days=90, reference_now=None):
        """
        Idempotently records MISSED HabitLogs for elapsed scheduled days strictly before
        the user's configured current date (never touching today or future dates, and
        never overwriting COMPLETED or SKIPPED records).
        """
        user_today = get_user_today(user, reference_now=reference_now)
        yesterday = user_today - timedelta(days=1)

        if habit is not None:
            if habit.user_id != user.pk:
                raise PermissionError(_("Cannot access habits belonging to another account."))
            habits = [habit] if not habit.is_deleted else []
        else:
            habits = list(Habit.objects.filter(user=user, is_deleted=False, is_archived=False))

        created_logs = []
        now_ts = reference_now or timezone.now()

        for h in habits:
            if h.start_date > yesterday:
                continue
            win_start = max(h.start_date, yesterday - timedelta(days=lookback_days))
            win_end = min(h.end_date, yesterday) if h.end_date else yesterday
            if win_start > win_end:
                continue

            rules = list(h.schedule_rules.all())
            existing_logs = {
                l.date: l for l in HabitLog.objects.filter(
                    habit=h,
                    date__gte=win_start,
                    date__lte=win_end
                )
            }
            rescheduled_in_dates = cls._active_reschedule_dates_in_window(h, win_start, win_end)

            curr = win_start
            while curr <= win_end:
                existing = existing_logs.get(curr)
                if existing and existing.status == 'RESCHEDULED':
                    curr += timedelta(days=1)
                    continue
                if cls.is_scheduled_on_date(h, curr, rules_list=rules, log=existing, rescheduled_in_dates=rescheduled_in_dates):
                    if existing is None or existing.status == 'PENDING':
                        snap = cls.get_schedule_snapshot_for_date(h, curr)
                        if existing is None:
                            log = HabitLog.objects.create(
                                user=user,
                                habit=h,
                                original_habit_id=h.pk,
                                date=curr,
                                status='MISSED',
                                missed_marked_at=now_ts,
                                habit_title_snapshot=h.title,
                                category_name_snapshot=h.effective_category_name or "",
                                frequency_snapshot=snap['frequency'],
                                weekdays_snapshot=snap['weekdays'],
                                schedule_snapshot=snap,
                            )
                        else:
                            existing.status = 'MISSED'
                            existing.missed_marked_at = now_ts
                            existing.save(update_fields=['status', 'missed_marked_at', 'updated_at'])
                            log = existing
                        created_logs.append(log)
                curr += timedelta(days=1)

        return created_logs

    # =========================================================================
    # 5. STREAKS & ANALYTICS ENGINE
    # =========================================================================

    @staticmethod
    def _active_reschedule_dates_in_window(habit, win_start, win_end):
        if win_start > win_end:
            return set()
        return set(
            HabitRescheduleLog.objects.filter(
                habit=habit,
                is_active=True,
                rescheduled_to_date__gte=win_start,
                rescheduled_to_date__lte=win_end,
            ).values_list('rescheduled_to_date', flat=True)
        )

    @classmethod
    def get_occurrence_status_for_date(cls, habit, target_date, log=None, user_today=None, rules_list=None, rescheduled_in_dates=None):
        """
        Returns the effective status for a habit on target_date:
        'RESCHEDULED' (vacated), None (if unscheduled), 'COMPLETED', 'SKIPPED', 'MISSED', or 'PENDING'.
        """
        if log is not None and log.status == 'RESCHEDULED':
            return 'RESCHEDULED'
        if not cls.is_scheduled_on_date(habit, target_date, rules_list=rules_list, log=log, rescheduled_in_dates=rescheduled_in_dates):
            return None
        today = user_today or get_user_today(habit.user)
        if log is not None:
            if log.status in ('COMPLETED', 'SKIPPED'):
                return log.status
            if log.status == 'MISSED':
                return 'MISSED' if target_date < today else 'PENDING'
        # Unlogged or PENDING
        return 'MISSED' if target_date < today else 'PENDING'

    @classmethod
    def calculate_streaks(cls, habit, user, reference_now=None):
        """
        Calculates exact Current Streak and Longest Streak using scheduled dates only.

        Streak Policy:
        - Scheduled & COMPLETED: +1 to running streak.
        - Scheduled & SKIPPED: Streak preserved/frozen (neither increments +1 nor breaks to 0).
        - Rescheduled away (status='RESCHEDULED'): Vacated obligation ignored cleanly.
        - Rescheduled target date: Evaluated identically to a normal scheduled obligation.
        - Scheduled & MISSED (past date < user_today without completion or skip): resets to 0.
        - Scheduled & PENDING on today (or future): preserves current streak (day still active).
        - Unscheduled days (e.g. Tue/Thu for a Mon/Wed/Fri habit): ignored completely.
        """
        user_today = get_user_today(user, reference_now=reference_now)
        if habit.start_date > user_today:
            return {'current_streak': 0, 'longest_streak': 0}

        end_bound = min(habit.end_date, user_today) if habit.end_date else user_today
        rules = list(habit.schedule_rules.all())
        logs_by_date = {
            l.date: l for l in HabitLog.objects.filter(
                habit=habit,
                date__gte=habit.start_date,
                date__lte=end_bound
            )
        }
        rescheduled_in_dates = cls._active_reschedule_dates_in_window(habit, habit.start_date, end_bound)

        running_streak = 0
        longest_streak = 0

        curr = habit.start_date
        while curr <= end_bound:
            log = logs_by_date.get(curr)
            if log and log.status == 'RESCHEDULED':
                curr += timedelta(days=1)
                continue
            if cls.is_scheduled_on_date(habit, curr, rules_list=rules, log=log, rescheduled_in_dates=rescheduled_in_dates):
                eff_status = cls.get_occurrence_status_for_date(
                    habit, curr, log=log, user_today=user_today, rules_list=rules, rescheduled_in_dates=rescheduled_in_dates
                )
                if eff_status == 'COMPLETED':
                    running_streak += 1
                    if running_streak > longest_streak:
                        longest_streak = running_streak
                elif eff_status == 'SKIPPED':
                    # Preserve streak without incrementing
                    pass
                elif eff_status == 'MISSED':
                    running_streak = 0
                elif eff_status == 'PENDING':
                    # Active today; do not break streak yet
                    pass
            curr += timedelta(days=1)

        return {
            'current_streak': running_streak,
            'longest_streak': longest_streak,
        }

    @classmethod
    def get_habit_analytics(cls, habit, user, start_date=None, end_date=None, reference_now=None):
        """
        Computes comprehensive analytics for a habit over [start_date, end_date].
        Formulas:
        - evaluated_count = completed_count + skipped_count + missed_count
        - completion_percentage = round((completed_count / evaluated_count) * 100, 1) if evaluated_count > 0 else 0.0
          (Skipped occurrences stay in denominator as non-completed scheduled occurrences; never counted as completed.
           Vacated rescheduled occurrences are excluded so original + rescheduled date count strictly once).
        """
        user_today = get_user_today(user, reference_now=reference_now)
        win_start = max(start_date or habit.start_date, habit.start_date)
        max_end = min(habit.end_date, user_today) if habit.end_date else user_today
        win_end = min(end_date, max_end) if end_date else max_end

        rules = list(habit.schedule_rules.all())
        logs_by_date = {
            l.date: l for l in HabitLog.objects.filter(
                habit=habit,
                date__gte=win_start,
                date__lte=win_end
            )
        } if win_start <= win_end else {}
        rescheduled_in_dates = cls._active_reschedule_dates_in_window(habit, win_start, win_end)

        completed = 0
        skipped = 0
        missed = 0
        pending = 0
        rescheduled_count = 0
        scheduled_total = 0
        daily_timeline = []

        if win_start <= win_end:
            curr = win_start
            while curr <= win_end:
                log = logs_by_date.get(curr)
                if log and log.status == 'RESCHEDULED':
                    rescheduled_count += 1
                    daily_timeline.append({
                        'date': curr,
                        'status': 'RESCHEDULED',
                        'log': log,
                    })
                elif cls.is_scheduled_on_date(habit, curr, rules_list=rules, log=log, rescheduled_in_dates=rescheduled_in_dates):
                    scheduled_total += 1
                    eff_status = cls.get_occurrence_status_for_date(
                        habit, curr, log=log, user_today=user_today, rules_list=rules, rescheduled_in_dates=rescheduled_in_dates
                    )
                    if eff_status == 'COMPLETED':
                        completed += 1
                    elif eff_status == 'SKIPPED':
                        skipped += 1
                    elif eff_status == 'MISSED':
                        missed += 1
                    else:
                        pending += 1
                    daily_timeline.append({
                        'date': curr,
                        'status': eff_status,
                        'log': log,
                    })
                curr += timedelta(days=1)

        evaluated = completed + skipped + missed
        completion_pct = round((completed / evaluated) * 100, 1) if evaluated > 0 else 0.0
        skip_rate = round((skipped / evaluated) * 100, 1) if evaluated > 0 else 0.0
        miss_rate = round((missed / evaluated) * 100, 1) if evaluated > 0 else 0.0

        streaks = cls.calculate_streaks(habit, user, reference_now=reference_now)

        return {
            'start_date': win_start,
            'end_date': win_end,
            'scheduled_count': scheduled_total,
            'evaluated_count': evaluated,
            'completed_count': completed,
            'skipped_count': skipped,
            'missed_count': missed,
            'pending_count': pending,
            'rescheduled_count': rescheduled_count,
            'completion_percentage': completion_pct,
            'habit_consistency': completion_pct,
            'skip_rate': skip_rate,
            'miss_rate': miss_rate,
            'current_streak': streaks['current_streak'],
            'longest_streak': streaks['longest_streak'],
            'daily_timeline': daily_timeline,
        }

    @classmethod
    def get_weekly_summary(cls, habit, user, target_date=None, reference_now=None):
        user_today = get_user_today(user, reference_now=reference_now)
        ref = target_date or user_today
        week_start = ref - timedelta(days=ref.weekday())
        week_end = min(week_start + timedelta(days=6), user_today)
        return cls.get_habit_analytics(habit, user, start_date=week_start, end_date=week_end, reference_now=reference_now)

    @classmethod
    def get_monthly_summary(cls, habit, user, year=None, month=None, reference_now=None):
        user_today = get_user_today(user, reference_now=reference_now)
        y = year or user_today.year
        m = month or user_today.month
        import calendar
        last_day = calendar.monthrange(y, m)[1]
        from datetime import date as dt_date
        month_start = dt_date(y, m, 1)
        month_end = min(dt_date(y, m, last_day), user_today)
        return cls.get_habit_analytics(habit, user, start_date=month_start, end_date=month_end, reference_now=reference_now)

    @classmethod
    def get_global_analytics(cls, user, reference_now=None):
        """
        Aggregates daily, weekly, and monthly analytics across all active habits,
        consistency trends over the last 4 weeks, and preserved historical archive logs
        for deleted/purged habits.
        """
        user_today = get_user_today(user, reference_now=reference_now)
        habits = list(Habit.objects.filter(user=user, is_deleted=False, is_archived=False).select_related('category'))

        habit_rows = []
        for h in habits:
            overall = cls.get_habit_analytics(h, user, reference_now=reference_now)
            weekly = cls.get_weekly_summary(h, user, reference_now=reference_now)
            monthly = cls.get_monthly_summary(h, user, reference_now=reference_now)
            habit_rows.append({
                'habit': h,
                'overall': overall,
                'weekly': weekly,
                'monthly': monthly,
                'current_streak': overall['current_streak'],
                'longest_streak': overall['longest_streak'],
            })

        # 4-week consistency trend
        trends = []
        current_week_start = user_today - timedelta(days=user_today.weekday())
        for w_offset in range(3, -1, -1):
            w_start = current_week_start - timedelta(days=7 * w_offset)
            w_end = min(w_start + timedelta(days=6), user_today)
            w_completed = 0
            w_evaluated = 0
            for h in habits:
                stats = cls.get_habit_analytics(h, user, start_date=w_start, end_date=w_end, reference_now=reference_now)
                w_completed += stats['completed_count']
                w_evaluated += stats['evaluated_count']
            rate = round((w_completed / w_evaluated) * 100, 1) if w_evaluated > 0 else 0.0
            trends.append({
                'label': f"{w_start.strftime('%b %d')} - {w_end.strftime('%b %d')}",
                'completed': w_completed,
                'evaluated': w_evaluated,
                'rate': rate,
            })

        # Preserved historical records from permanently purged habits
        purged_logs = list(HabitLog.objects.filter(user=user, habit__isnull=True).order_by('-date')[:50])

        return {
            'user_today': user_today,
            'habit_rows': habit_rows,
            'trends': trends,
            'purged_logs': purged_logs,
        }

    @classmethod
    def get_dashboard_widget_data(cls, user, reference_now=None):
        """
        Prepares structured data for future dashboard widgets:
        today's scheduled habits, completed, pending, skipped, and active streaks.
        """
        user_today = get_user_today(user, reference_now=reference_now)
        habits = list(Habit.objects.filter(user=user, is_deleted=False, is_archived=False).select_related('category'))

        today_logs = {
            l.habit_id: l for l in HabitLog.objects.filter(user=user, date=user_today, habit__isnull=False)
        }

        scheduled_items = []
        completed_items = []
        pending_items = []
        skipped_items = []
        streaks = []

        for h in habits:
            rules = list(h.schedule_rules.all())
            streak_info = cls.calculate_streaks(h, user, reference_now=reference_now)
            streaks.append({
                'habit': h,
                'current_streak': streak_info['current_streak'],
                'longest_streak': streak_info['longest_streak'],
            })

            log = today_logs.get(h.pk)
            if cls.is_scheduled_on_date(h, user_today, rules_list=rules, log=log):
                status = cls.get_occurrence_status_for_date(h, user_today, log=log, user_today=user_today, rules_list=rules)
                entry = {
                    'habit': h,
                    'status': status,
                    'log': log,
                    'current_streak': streak_info['current_streak'],
                }
                scheduled_items.append(entry)
                if status == 'COMPLETED':
                    completed_items.append(entry)
                elif status == 'SKIPPED':
                    skipped_items.append(entry)
                else:
                    pending_items.append(entry)

        streaks.sort(key=lambda s: (s['current_streak'], s['longest_streak']), reverse=True)

        return {
            'date': user_today,
            'scheduled_today_count': len(scheduled_items),
            'completed_today_count': len(completed_items),
            'pending_today_count': len(pending_items),
            'skipped_today_count': len(skipped_items),
            'scheduled_habits': scheduled_items,
            'completed_habits': completed_items,
            'pending_habits': pending_items,
            'skipped_habits': skipped_items,
            'top_streaks': streaks[:5],
        }
