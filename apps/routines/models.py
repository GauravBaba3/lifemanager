import uuid
from django.db import models
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from apps.common.models import TimeStampedModel, UserScopedModel, SoftDeletableModel

PRIORITY_CHOICES = [
    ('HIGH', _('High')),
    ('MEDIUM', _('Medium')),
    ('LOW', _('Low')),
]

STATUS_CHOICES = [
    ('SCHEDULED', _('Scheduled')),
    ('COMPLETED', _('Completed')),
    ('SKIPPED', _('Skipped')),
    ('RESCHEDULED', _('Rescheduled')),
]

FREQUENCY_CHOICES = [
    ('DAILY', _('Daily')),
    ('WEEKLY', _('Weekly')),
    ('CUSTOM', _('Custom Weekdays')),
]


class ActivityCategory(TimeStampedModel, UserScopedModel):
    """
    User-scoped color-coded categorization for activities and routines.
    """
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    color = models.CharField(max_length=7, default='#3B82F6')
    icon = models.CharField(max_length=50, default='activity')

    class Meta:
        unique_together = ('user', 'name')
        ordering = ['name']
        verbose_name = _('activity category')
        verbose_name_plural = _('activity categories')

    def __str__(self):
        return self.name


class RoutineTemplate(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Reusable routine template representing a collection of planned routine items.
    Can be applied to any day or week.
    """
    title = models.CharField(max_length=150)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ['title']
        verbose_name = _('routine template')
        verbose_name_plural = _('routine templates')

    def __str__(self):
        return self.title


class RoutineTemplateItem(TimeStampedModel, UserScopedModel):
    """
    Individual activity slot within a RoutineTemplate.
    """
    template = models.ForeignKey(
        RoutineTemplate,
        on_delete=models.CASCADE,
        related_name='items'
    )
    title = models.CharField(max_length=200)
    category = models.ForeignKey(
        ActivityCategory,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='template_items'
    )
    priority = models.CharField(
        max_length=10,
        choices=PRIORITY_CHOICES,
        default='MEDIUM'
    )
    start_time = models.TimeField()
    end_time = models.TimeField()

    class Meta:
        ordering = ['start_time', 'title']
        verbose_name = _('routine template item')
        verbose_name_plural = _('routine template items')

    def __str__(self):
        return f"{self.template.title}: {self.title} ({self.start_time.strftime('%H:%M')} - {self.end_time.strftime('%H:%M')})"

    def clean(self):
        super().clean()
        if self.start_time and self.end_time and self.start_time >= self.end_time:
            raise ValidationError({
                'end_time': _("End time must be after start time.")
            })


class RecurringSchedule(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Recurring activity schedule definition with effective dates and frequency rules.
    Supports branching ("This and future" splits) and recurrence generation.
    """
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    template = models.ForeignKey(
        RoutineTemplate,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='schedules'
    )
    category = models.ForeignKey(
        ActivityCategory,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='schedules'
    )
    priority = models.CharField(
        max_length=10,
        choices=PRIORITY_CHOICES,
        default='MEDIUM'
    )
    start_time = models.TimeField()
    end_time = models.TimeField()
    start_date = models.DateField(db_index=True)
    end_date = models.DateField(null=True, blank=True, db_index=True)
    frequency = models.CharField(
        max_length=10,
        choices=FREQUENCY_CHOICES,
        default='DAILY'
    )
    # Weekdays: list of integers [0=Monday, ..., 6=Sunday]
    weekdays = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ['start_time', 'title']
        indexes = [
            models.Index(fields=['user', 'is_active']),
            models.Index(fields=['user', 'start_date', 'end_date']),
        ]
        verbose_name = _('recurring schedule')
        verbose_name_plural = _('recurring schedules')

    def __str__(self):
        freq = self.get_frequency_display()
        return f"{self.title} ({freq} {self.start_time.strftime('%H:%M')} - {self.end_time.strftime('%H:%M')})"

    def clean(self):
        super().clean()
        if self.start_time and self.end_time and self.start_time >= self.end_time:
            raise ValidationError({
                'end_time': _("End time must be after start time.")
            })
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValidationError({
                'end_date': _("End date must be on or after start date.")
            })
        if self.frequency == 'CUSTOM' and not self.weekdays:
            raise ValidationError({
                'weekdays': _("Select at least one weekday for custom frequency.")
            })
        if self.frequency == 'WEEKLY' and not self.weekdays and self.start_date:
            self.weekdays = [self.start_date.weekday()]


class ActivityOccurrence(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Concrete instance of a scheduled or standalone activity for a specific date.
    Preserves historical execution (completion, skips, reschedules) even if parent schedule is purged.
    """
    schedule = models.ForeignKey(
        RecurringSchedule,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='occurrences'
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    category = models.ForeignKey(
        ActivityCategory,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='occurrences'
    )
    priority = models.CharField(
        max_length=10,
        choices=PRIORITY_CHOICES,
        default='MEDIUM'
    )
    date = models.DateField(db_index=True)
    start_time = models.TimeField()
    end_time = models.TimeField()
    status = models.CharField(
        max_length=15,
        choices=STATUS_CHOICES,
        default='SCHEDULED',
        db_index=True
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    completion_notes = models.TextField(blank=True)
    is_override = models.BooleanField(default=False)
    is_superseded = models.BooleanField(default=False, db_index=True)

    # Historical data preservation snapshots
    original_schedule_title = models.CharField(max_length=200, blank=True)
    original_date = models.DateField(null=True, blank=True)
    original_start_time = models.TimeField(null=True, blank=True)
    original_end_time = models.TimeField(null=True, blank=True)

    class Meta:
        # Prevent duplicate occurrences for a given schedule on any date
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'schedule', 'date'],
                condition=models.Q(schedule__isnull=False),
                name='unique_user_schedule_date'
            )
        ]
        ordering = ['date', 'start_time']
        indexes = [
            models.Index(fields=['user', 'date']),
            models.Index(fields=['user', 'status']),
            models.Index(fields=['user', 'date', 'status']),
            models.Index(fields=['user', 'date', 'is_superseded']),
        ]
        verbose_name = _('activity occurrence')
        verbose_name_plural = _('activity occurrences')

    def __str__(self):
        return f"{self.date.strftime('%Y-%m-%d')} {self.start_time.strftime('%H:%M')} - {self.title} [{self.get_status_display()}]"

    def clean(self):
        super().clean()
        if self.start_time and self.end_time and self.start_time >= self.end_time:
            raise ValidationError({
                'end_time': _("End time must be after start time.")
            })
        if self.schedule and not self.original_schedule_title:
            self.original_schedule_title = self.schedule.title
        if not self.original_date and self.date:
            self.original_date = self.date
        if not self.original_start_time and self.start_time:
            self.original_start_time = self.start_time
        if not self.original_end_time and self.end_time:
            self.original_end_time = self.end_time


class OccurrenceOverride(TimeStampedModel, UserScopedModel):
    """
    Stores custom single-occurrence overrides ("This occurrence only").
    Preserves custom title, times, priority, and notes without modifying parent schedule.
    """
    occurrence = models.OneToOneField(
        ActivityOccurrence,
        on_delete=models.CASCADE,
        related_name='override'
    )
    custom_title = models.CharField(max_length=200, blank=True)
    custom_start_time = models.TimeField(null=True, blank=True)
    custom_end_time = models.TimeField(null=True, blank=True)
    custom_priority = models.CharField(max_length=10, blank=True, choices=PRIORITY_CHOICES)
    notes = models.TextField(blank=True)

    class Meta:
        verbose_name = _('occurrence override')
        verbose_name_plural = _('occurrence overrides')

    def __str__(self):
        return f"Override for {self.occurrence}"

    def clean(self):
        super().clean()
        if self.custom_start_time and self.custom_end_time and self.custom_start_time >= self.custom_end_time:
            raise ValidationError({
                'custom_end_time': _("Custom end time must be after start time.")
            })


class ActivitySkipLog(TimeStampedModel, UserScopedModel):
    """
    Immutable audit log recording activity skip events with optional reasons.
    Preserves audit history with SET_NULL even if parent occurrence is permanently purged.
    """
    occurrence = models.ForeignKey(
        ActivityOccurrence,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='skip_logs'
    )
    date = models.DateField(db_index=True)
    reason = models.TextField(blank=True)
    skipped_at = models.DateTimeField(auto_now_add=True)
    activity_title_snapshot = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ['-skipped_at']
        indexes = [
            models.Index(fields=['user', 'date']),
        ]
        verbose_name = _('activity skip log')
        verbose_name_plural = _('activity skip logs')

    def __str__(self):
        title = self.activity_title_snapshot or (self.occurrence.title if self.occurrence else _('Deleted Activity'))
        return f"Skipped: {title} on {self.date}"


class ActivityRescheduleLog(TimeStampedModel, UserScopedModel):
    """
    Audit log preserving full history when an activity is rescheduled to another date or time.
    Preserves audit history with SET_NULL even if parent occurrence is permanently purged.
    """
    occurrence = models.ForeignKey(
        ActivityOccurrence,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='reschedule_logs'
    )
    original_date = models.DateField()
    original_start_time = models.TimeField()
    original_end_time = models.TimeField()
    rescheduled_to_date = models.DateField()
    rescheduled_to_start_time = models.TimeField()
    rescheduled_to_end_time = models.TimeField()
    reason = models.TextField(blank=True)
    rescheduled_at = models.DateTimeField(auto_now_add=True)
    activity_title_snapshot = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ['-rescheduled_at']
        indexes = [
            models.Index(fields=['user', 'rescheduled_to_date']),
        ]
        verbose_name = _('activity reschedule log')
        verbose_name_plural = _('activity reschedule logs')

    def __str__(self):
        title = self.activity_title_snapshot or (self.occurrence.title if self.occurrence else _('Deleted Activity'))
        return f"Rescheduled: {title} ({self.original_date} -> {self.rescheduled_to_date})"
