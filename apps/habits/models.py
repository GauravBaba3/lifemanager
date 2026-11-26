import datetime
from django.db import models
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from apps.common.models import TimeStampedModel, SoftDeletableModel, UserScopedModel


class HabitCategory(TimeStampedModel, UserScopedModel):
    """
    Custom user-defined category for habits.
    Safe deletion clears Habit.category via SET_NULL while preserving category snapshots.
    """
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    color = models.CharField(max_length=7, default='#10B981')
    icon = models.CharField(max_length=50, default='repeat', blank=True)

    class Meta:
        ordering = ['name']
        unique_together = ('user', 'name')
        verbose_name = _('habit category')
        verbose_name_plural = _('habit categories')

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if self.name:
            self.name = self.name.strip()
        if not self.name:
            raise ValidationError({'name': _("Category name is required.")})
        if self.color and not self.color.startswith('#'):
            self.color = f"#{self.color}"


class Habit(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    User-scoped recurring habit supporting Daily, Weekly, and extensible Custom schedules,
    effective-date schedule versioning, archival, and Recycle Bin historical integrity.
    """
    FREQUENCY_CHOICES = [
        ('DAILY', _('Daily')),
        ('WEEKLY', _('Weekly')),
        ('CUSTOM', _('Custom Schedule')),
    ]

    WEEKDAY_NAMES = [
        (0, _('Mon')),
        (1, _('Tue')),
        (2, _('Wed')),
        (3, _('Thu')),
        (4, _('Fri')),
        (5, _('Sat')),
        (6, _('Sun')),
    ]

    category = models.ForeignKey(
        HabitCategory,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='habits'
    )
    category_name_snapshot = models.CharField(max_length=100, blank=True)
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    frequency = models.CharField(
        max_length=15,
        choices=FREQUENCY_CHOICES,
        default='DAILY',
        db_index=True
    )
    # Integers [0=Monday ... 6=Sunday]
    weekdays = models.JSONField(default=list, blank=True)
    # Extensible schedule configuration (e.g., {'interval_days': N})
    schedule_config = models.JSONField(default=dict, blank=True)
    start_date = models.DateField(default=timezone.localdate, db_index=True)
    end_date = models.DateField(null=True, blank=True, db_index=True)
    is_archived = models.BooleanField(default=False, db_index=True)
    archived_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['title', '-created_at']
        indexes = [
            models.Index(fields=['user', 'is_archived', 'is_deleted']),
            models.Index(fields=['user', 'frequency', 'is_deleted']),
            models.Index(fields=['user', 'start_date', 'end_date']),
            models.Index(fields=['user', 'category']),
        ]
        verbose_name = _('habit')
        verbose_name_plural = _('habits')

    def __str__(self):
        return f"{self.title} ({self.get_frequency_display()})"

    @property
    def is_active_habit(self):
        return not self.is_deleted and not self.is_archived

    @property
    def weekday_labels(self):
        if self.frequency == 'DAILY':
            return [_('Every day')]
        mapping = dict(self.WEEKDAY_NAMES)
        labels = [str(mapping[d]) for d in sorted(self.weekdays or []) if d in mapping]
        interval = (self.schedule_config or {}).get('interval_days')
        if interval:
            labels.insert(0, str(_('Every %(days)s days') % {'days': interval}))
        return labels

    @property
    def effective_category_name(self):
        if self.category:
            return self.category.name
        return self.category_name_snapshot

    @staticmethod
    def _normalize_weekdays(raw_weekdays):
        if raw_weekdays is None:
            return []
        if not isinstance(raw_weekdays, (list, tuple, set)):
            raise ValidationError({'weekdays': _("Weekdays must be a list of weekday indices (0-6).")})
        normalized = set()
        for item in raw_weekdays:
            try:
                val = int(item)
            except (TypeError, ValueError):
                raise ValidationError({'weekdays': _("Invalid weekday value '%(val)s'.") % {'val': item}})
            if val < 0 or val > 6:
                raise ValidationError({'weekdays': _("Weekday index must be between 0 (Mon) and 6 (Sun).")})
            normalized.add(val)
        return sorted(normalized)

    def clean(self):
        super().clean()
        if self.title:
            self.title = self.title.strip()
        if not self.title:
            raise ValidationError({'title': _("Habit title is required.")})

        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValidationError({'end_date': _("End date must be on or after start date.")})

        self.weekdays = self._normalize_weekdays(self.weekdays)

        if self.frequency == 'DAILY':
            self.weekdays = []
        elif self.frequency in ('WEEKLY', 'CUSTOM'):
            interval_days = None
            if isinstance(self.schedule_config, dict):
                interval_days = self.schedule_config.get('interval_days')
            if interval_days is not None:
                try:
                    interval_int = int(interval_days)
                    if interval_int < 1:
                        raise ValidationError({'schedule_config': _("Custom interval days must be at least 1.")})
                except (TypeError, ValueError):
                    raise ValidationError({'schedule_config': _("Custom interval days must be an integer.")})
            if not self.weekdays and not interval_days:
                raise ValidationError({
                    'weekdays': _("Select at least one weekday for %(freq)s frequency.") % {
                        'freq': self.get_frequency_display()
                    }
                })

        if self.category and self.user_id and self.category.user_id != self.user_id:
            raise ValidationError({'category': _("Habit category must belong to the same account.")})

    def save(self, *args, **kwargs):
        if self.category:
            self.category_name_snapshot = self.category.name
        if self.is_archived and not self.archived_at:
            self.archived_at = timezone.now()
        elif not self.is_archived and self.archived_at:
            self.archived_at = None
        super().save(*args, **kwargs)

    def sync_historical_snapshots(self):
        """
        Ensures related logs and schedule rules carry immutable snapshot metadata
        prior to soft deletion or permanent deletion.
        Preserves each log's original historical schedule snapshot if already captured.
        """
        cat_name = self.effective_category_name or ""
        logs = HabitLog.objects.filter(habit=self, user_id=self.user_id)
        for log in logs:
            updates = {}
            if not log.original_habit_id:
                updates['original_habit_id'] = self.pk
            if not log.habit_title_snapshot:
                updates['habit_title_snapshot'] = self.title
            if not log.category_name_snapshot and cat_name:
                updates['category_name_snapshot'] = cat_name
            if not log.frequency_snapshot:
                updates['frequency_snapshot'] = self.frequency
            if not log.weekdays_snapshot and self.weekdays:
                updates['weekdays_snapshot'] = list(self.weekdays)
            if not log.schedule_snapshot:
                updates['schedule_snapshot'] = {
                    'frequency': self.frequency,
                    'weekdays': list(self.weekdays or []),
                    'start_date': self.start_date.isoformat() if self.start_date else None,
                    'end_date': self.end_date.isoformat() if self.end_date else None,
                    'schedule_config': self.schedule_config or {},
                }
            if updates:
                HabitLog.objects.filter(pk=log.pk, user_id=self.user_id).update(**updates)

        rules = HabitScheduleRule.objects.filter(habit=self, user_id=self.user_id)
        for rule in rules:
            rule_updates = {}
            if not rule.original_habit_id:
                rule_updates['original_habit_id'] = self.pk
            if not rule.habit_title_snapshot:
                rule_updates['habit_title_snapshot'] = self.title
            if rule_updates:
                HabitScheduleRule.objects.filter(pk=rule.pk, user_id=self.user_id).update(**rule_updates)

        reschedule_logs = HabitRescheduleLog.objects.filter(habit=self, user_id=self.user_id)
        for rlog in reschedule_logs:
            rlog_updates = {}
            if not rlog.original_habit_id:
                rlog_updates['original_habit_id'] = self.pk
            if not rlog.habit_title_snapshot:
                rlog_updates['habit_title_snapshot'] = self.title
            if rlog_updates:
                HabitRescheduleLog.objects.filter(pk=rlog.pk, user_id=self.user_id).update(**rlog_updates)

    def hard_delete(self):
        """
        Preserves historical logs, schedule rules, and snapshots before permanently purging Habit.
        """
        self.sync_historical_snapshots()
        super().hard_delete()


class HabitScheduleRule(TimeStampedModel, UserScopedModel):
    """
    Effective-date versioned schedule rule for a Habit.
    Allows editing a habit schedule from an effective date onward without rewriting
    historical schedule expectations, streaks, or past occurrence status.
    """
    habit = models.ForeignKey(
        Habit,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='schedule_rules'
    )
    original_habit_id = models.UUIDField(null=True, blank=True, db_index=True)
    habit_title_snapshot = models.CharField(max_length=255, blank=True)
    frequency = models.CharField(
        max_length=15,
        choices=Habit.FREQUENCY_CHOICES,
        default='DAILY'
    )
    weekdays = models.JSONField(default=list, blank=True)
    custom_pattern = models.JSONField(default=dict, blank=True)
    effective_from = models.DateField(db_index=True)
    effective_to = models.DateField(null=True, blank=True, db_index=True)
    anchor_date = models.DateField(db_index=True)

    class Meta:
        ordering = ['effective_from', 'created_at']
        indexes = [
            models.Index(fields=['habit', 'effective_from', 'effective_to']),
            models.Index(fields=['user', 'original_habit_id', 'effective_from']),
        ]
        verbose_name = _('habit schedule rule')
        verbose_name_plural = _('habit schedule rules')

    def __str__(self):
        title = self.habit.title if self.habit else (self.habit_title_snapshot or _('Deleted Habit'))
        return f"{title}: {self.get_frequency_display()} ({self.effective_from} -> {self.effective_to or 'Ongoing'})"

    def clean(self):
        super().clean()
        if not self.anchor_date and self.effective_from:
            self.anchor_date = self.effective_from
        if self.effective_from and self.effective_to and self.effective_to < self.effective_from:
            raise ValidationError({'effective_to': _("Effective end date must be on or after effective start date.")})
        if self.habit and self.user_id and self.habit.user_id != self.user_id:
            raise ValidationError({'habit': _("Referenced habit belongs to another account.")})

    def save(self, *args, **kwargs):
        if not self.anchor_date and self.effective_from:
            self.anchor_date = self.effective_from
        super().save(*args, **kwargs)

    def is_date_scheduled(self, check_date):
        """
        Determines whether check_date matches this rule's frequency pattern,
        anchoring interval rules to this specific rule's anchor_date.
        """
        if check_date < self.effective_from:
            return False
        if self.effective_to and check_date > self.effective_to:
            return False

        if self.frequency == 'DAILY':
            return True
        if self.frequency == 'WEEKLY':
            return check_date.weekday() in (self.weekdays or [])
        if self.frequency == 'CUSTOM':
            pattern = self.custom_pattern or {}
            interval_days = pattern.get('interval_days')
            if interval_days:
                anchor = self.anchor_date or self.effective_from
                delta_days = (check_date - anchor).days
                if delta_days < 0 or delta_days % int(interval_days) != 0:
                    return False
                if self.weekdays:
                    return check_date.weekday() in self.weekdays
                return True
            return check_date.weekday() in (self.weekdays or [])
        return False


class HabitLog(TimeStampedModel, UserScopedModel):
    """
    Execution & history record for a scheduled habit occurrence on a specific date.
    Preserves historical records and schedule snapshots via on_delete=SET_NULL even if
    the parent habit or category is permanently purged.
    """
    STATUS_CHOICES = [
        ('PENDING', _('Pending')),
        ('COMPLETED', _('Completed')),
        ('SKIPPED', _('Skipped')),
        ('MISSED', _('Missed')),
        ('RESCHEDULED', _('Rescheduled')),
    ]

    habit = models.ForeignKey(
        Habit,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='logs'
    )
    original_habit_id = models.UUIDField(null=True, blank=True, db_index=True)
    date = models.DateField(db_index=True)
    status = models.CharField(
        max_length=15,
        choices=STATUS_CHOICES,
        default='PENDING',
        db_index=True
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    completion_notes = models.TextField(blank=True)
    skipped_at = models.DateTimeField(null=True, blank=True)
    skip_reason = models.TextField(blank=True)
    missed_marked_at = models.DateTimeField(null=True, blank=True)
    rescheduled_from_date = models.DateField(null=True, blank=True, db_index=True)
    rescheduled_to_date = models.DateField(null=True, blank=True, db_index=True)
    rescheduled_at = models.DateTimeField(null=True, blank=True)
    reschedule_reason = models.TextField(blank=True)

    # Historical snapshots preserved even after permanent habit/category purge
    habit_title_snapshot = models.CharField(max_length=255, blank=True)
    category_name_snapshot = models.CharField(max_length=100, blank=True)
    frequency_snapshot = models.CharField(max_length=15, blank=True)
    weekdays_snapshot = models.JSONField(default=list, blank=True)
    schedule_snapshot = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['habit', 'date'],
                condition=models.Q(habit__isnull=False),
                name='unique_habit_log_per_date'
            )
        ]
        ordering = ['-date', '-created_at']
        indexes = [
            models.Index(fields=['user', 'date', 'status']),
            models.Index(fields=['user', 'habit', 'date']),
            models.Index(fields=['user', 'original_habit_id', 'date']),
        ]
        verbose_name = _('habit log')
        verbose_name_plural = _('habit logs')

    def __str__(self):
        title = self.habit.title if self.habit else (self.habit_title_snapshot or _('Deleted Habit'))
        return f"{title} ({self.date.isoformat()}) [{self.get_status_display()}]"

    @property
    def display_title(self):
        return self.habit.title if self.habit else (self.habit_title_snapshot or _('Deleted Habit'))

    @property
    def display_category(self):
        if self.habit and self.habit.effective_category_name:
            return self.habit.effective_category_name
        return self.category_name_snapshot

    def clean(self):
        super().clean()
        if self.habit and self.user_id and self.habit.user_id != self.user_id:
            raise ValidationError({'habit': _("Habit log must reference a habit belonging to your account.")})
        if self.habit and not self.original_habit_id:
            self.original_habit_id = self.habit.pk
        if self.habit and not self.habit_title_snapshot:
            self.habit_title_snapshot = self.habit.title
        if self.habit and not self.category_name_snapshot:
            self.category_name_snapshot = self.habit.effective_category_name or ""


class HabitRescheduleLog(TimeStampedModel, UserScopedModel):
    """
    Immutable audit log recording individual habit occurrence rescheduling events.
    Preserves original scheduled date, new target date, reason, timestamp, and schedule
    snapshots via on_delete=SET_NULL even if the parent habit or log is permanently purged.
    """
    habit = models.ForeignKey(
        Habit,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='reschedule_logs'
    )
    habit_log = models.ForeignKey(
        HabitLog,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='reschedule_logs'
    )
    original_habit_id = models.UUIDField(null=True, blank=True, db_index=True)
    habit_title_snapshot = models.CharField(max_length=255, blank=True)
    original_date = models.DateField(db_index=True)
    rescheduled_to_date = models.DateField(db_index=True)
    reason = models.TextField(blank=True)
    rescheduled_at = models.DateTimeField(default=timezone.now, db_index=True)
    original_frequency = models.CharField(max_length=15, blank=True)
    original_weekdays = models.JSONField(default=list, blank=True)
    original_schedule_snapshot = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ['-rescheduled_at', '-created_at']
        indexes = [
            models.Index(fields=['user', 'habit', 'rescheduled_to_date', 'is_active']),
            models.Index(fields=['user', 'original_habit_id', 'original_date']),
        ]
        verbose_name = _('habit reschedule log')
        verbose_name_plural = _('habit reschedule logs')

    def __str__(self):
        title = self.habit.title if self.habit else (self.habit_title_snapshot or _('Deleted Habit'))
        return f"Rescheduled: {title} ({self.original_date.isoformat()} -> {self.rescheduled_to_date.isoformat()})"

    @property
    def display_title(self):
        return self.habit.title if self.habit else (self.habit_title_snapshot or _('Deleted Habit'))

    def clean(self):
        super().clean()
        if self.original_date and self.rescheduled_to_date and self.original_date == self.rescheduled_to_date:
            raise ValidationError({'rescheduled_to_date': _("New date must differ from the original scheduled date.")})
        if self.habit and self.user_id and self.habit.user_id != self.user_id:
            raise ValidationError({'habit': _("Habit reschedule log must reference a habit belonging to your account.")})
        if self.habit and not self.original_habit_id:
            self.original_habit_id = self.habit.pk
        if self.habit and not self.habit_title_snapshot:
            self.habit_title_snapshot = self.habit.title
