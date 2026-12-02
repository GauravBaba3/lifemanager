import hashlib
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.common.models import SoftDeletableModel, TimeStampedModel, UserScopedModel


class Event(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Personal Event record supporting birthdays, anniversaries, exams, appointments,
    meetings, important dates, custom types, optional time/location, priority,
    lifecycle status, and simple recurring rules (weekly, monthly, yearly).
    """

    CATEGORY_CHOICES = [
        ('BIRTHDAY', _('Birthday')),
        ('ANNIVERSARY', _('Anniversary')),
        ('EXAM', _('Exam')),
        ('APPOINTMENT', _('Appointment')),
        ('MEETING', _('Meeting')),
        ('IMPORTANT_DATE', _('Important Date')),
        ('CUSTOM', _('Custom')),
    ]

    CATEGORY_COLORS = {
        'BIRTHDAY': '#EC4899',
        'ANNIVERSARY': '#F43F5E',
        'EXAM': '#EF4444',
        'APPOINTMENT': '#3B82F6',
        'MEETING': '#6366F1',
        'IMPORTANT_DATE': '#F59E0B',
        'CUSTOM': '#10B981',
    }

    PRIORITY_CHOICES = [
        ('HIGH', _('High')),
        ('MEDIUM', _('Medium')),
        ('LOW', _('Low')),
    ]

    RECURRENCE_CHOICES = [
        ('NONE', _('One-Time (None)')),
        ('WEEKLY', _('Weekly')),
        ('MONTHLY', _('Monthly')),
        ('YEARLY', _('Yearly')),
    ]

    STATUS_CHOICES = [
        ('UPCOMING', _('Scheduled / Active')),
        ('COMPLETED', _('Completed')),
        ('CANCELLED', _('Cancelled')),
    ]

    title = models.CharField(max_length=255, db_index=True)
    description = models.TextField(blank=True, default='')
    date = models.DateField(db_index=True)
    time = models.TimeField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    location = models.CharField(max_length=255, blank=True, default='')
    category = models.CharField(
        max_length=20,
        choices=CATEGORY_CHOICES,
        default='CUSTOM',
        db_index=True,
    )
    priority = models.CharField(
        max_length=10,
        choices=PRIORITY_CHOICES,
        default='MEDIUM',
        db_index=True,
    )
    is_recurring = models.BooleanField(default=False, db_index=True)
    recurrence_type = models.CharField(
        max_length=10,
        choices=RECURRENCE_CHOICES,
        default='NONE',
        db_index=True,
    )
    recurrence_end_date = models.DateField(null=True, blank=True)
    status = models.CharField(
        max_length=15,
        choices=STATUS_CHOICES,
        default='UPCOMING',
        db_index=True,
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['date', 'time', 'title']
        indexes = [
            models.Index(fields=['user', 'is_deleted', 'date']),
            models.Index(fields=['user', 'is_deleted', 'status', 'date']),
            models.Index(fields=['user', 'category', 'is_deleted']),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__isnull=True) | Q(end_date__gte=models.F('date')),
                name='events_event_valid_end_date',
            ),
            models.CheckConstraint(
                condition=Q(recurrence_end_date__isnull=True) | Q(recurrence_end_date__gte=models.F('date')),
                name='events_event_valid_recurrence_end_date',
            ),
        ]
        verbose_name = _('event')
        verbose_name_plural = _('events')

    def __str__(self):
        return self.title

    def clean(self):
        super().clean()
        if self.title is not None:
            self.title = self.title.strip()
        if not self.title:
            raise ValidationError({'title': _("Event title is required.")})

        if self.location is not None:
            self.location = self.location.strip()
        if self.description is not None:
            self.description = self.description.strip()

        if self.recurrence_type == 'NONE':
            if self.is_recurring:
                raise ValidationError({'recurrence_type': _("Select Weekly, Monthly, or Yearly for recurring events.")})
            self.recurrence_end_date = None
        else:
            self.is_recurring = True

        if self.end_date and self.date and self.end_date < self.date:
            raise ValidationError({'end_date': _("End date must be on or after start date.")})

        if self.end_time and not self.time:
            raise ValidationError({'end_time': _("Start time is required when specifying an end time.")})

        effective_end_date = self.end_date or self.date
        if self.time and self.end_time and effective_end_date == self.date and self.end_time <= self.time:
            raise ValidationError({'end_time': _("End time must be after start time on the same day.")})

        if self.recurrence_end_date and self.date and self.recurrence_end_date < self.date:
            raise ValidationError({'recurrence_end_date': _("Recurrence end date cannot be earlier than event date.")})

    @property
    def is_all_day(self):
        return self.time is None

    @property
    def category_color(self):
        return self.CATEGORY_COLORS.get(self.category, '#6366F1')

    def sync_historical_snapshots(self):
        """
        Preserves immutable title/date/time/category snapshots on EventReminder and EventHistory
        prior to soft deletion recovery issues or permanent purge (SET_NULL).
        """
        EventReminder.all_objects.filter(
            event=self,
            user_id=self.user_id,
        ).update(
            original_event_id=self.pk,
            event_title_snapshot=self.title[:255],
            event_date_snapshot=self.date,
            event_time_snapshot=self.time,
            event_category_snapshot=self.category,
        )
        EventHistory.objects.filter(
            event=self,
            user_id=self.user_id,
            original_event_id__isnull=True,
        ).update(original_event_id=self.pk, event_title_snapshot=self.title[:255])
        EventHistory.objects.filter(
            event=self,
            user_id=self.user_id,
            event_title_snapshot='',
        ).update(event_title_snapshot=self.title[:255])

    def soft_delete(self, user=None, module_name=None, record_title=None):
        self.sync_historical_snapshots()
        return super().soft_delete(
            user=user,
            module_name=module_name or 'events',
            record_title=record_title or "Event Record",
        )

    def restore(self):
        was_deleted = self.is_deleted
        super().restore()
        if was_deleted and self.user_id:
            EventHistory.objects.create(
                user=self.user,
                event=self,
                original_event_id=self.pk,
                event_title_snapshot=self.title[:255],
                action_type='RESTORED',
                previous_date=self.date,
                new_date=self.date,
                previous_time=self.time,
                new_time=self.time,
            )

    def hard_delete(self):
        self.sync_historical_snapshots()
        super().hard_delete()


class EventReminder(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Independent reminder scheduler record attached either to an Event (via offset_minutes
    and occurrence_date) or configured as a standalone timed reminder (event=None).
    Enforces timezone-aware scheduling, duplicate prevention, and idempotent delivery state.
    """

    STATUS_CHOICES = [
        ('PENDING', _('Pending')),
        ('DISPATCHED', _('Dispatched / Unread')),
        ('ACKNOWLEDGED', _('Acknowledged')),
        ('EXPIRED', _('Missed / Expired')),
        ('FAILED', _('Failed')),
        ('CANCELLED', _('Cancelled')),
    ]

    PRESET_OFFSETS = [
        (0, _('At event time (or 09:00 AM all-day)')),
        (15, _('15 minutes before')),
        (30, _('30 minutes before')),
        (60, _('1 hour before')),
        (1440, _('1 day before')),
        (2880, _('2 days before')),
        (10080, _('1 week before')),
    ]

    event = models.ForeignKey(
        Event,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='reminders',
    )
    original_event_id = models.UUIDField(null=True, blank=True, db_index=True)
    event_title_snapshot = models.CharField(max_length=255, blank=True, default='')
    event_date_snapshot = models.DateField(null=True, blank=True)
    event_time_snapshot = models.TimeField(null=True, blank=True)
    event_category_snapshot = models.CharField(max_length=20, blank=True, default='')

    title = models.CharField(max_length=255, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    occurrence_date = models.DateField(null=True, blank=True, db_index=True)
    offset_minutes = models.IntegerField(null=True, blank=True)
    scheduled_for = models.DateTimeField(db_index=True)
    timezone_snapshot = models.CharField(max_length=50, default='Asia/Kolkata')

    status = models.CharField(
        max_length=15,
        choices=STATUS_CHOICES,
        default='PENDING',
        db_index=True,
    )
    retry_count = models.PositiveSmallIntegerField(default=0)
    last_error = models.TextField(blank=True, default='')
    dispatched_at = models.DateTimeField(null=True, blank=True, db_index=True)
    in_app_delivered_at = models.DateTimeField(null=True, blank=True)
    browser_notified_at = models.DateTimeField(null=True, blank=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    missed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['scheduled_for', '-created_at']
        indexes = [
            models.Index(fields=['user', 'is_deleted', 'status', 'scheduled_for']),
            models.Index(fields=['status', 'scheduled_for']),
            models.Index(fields=['user', 'event', 'occurrence_date']),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(offset_minutes__isnull=True) | (Q(offset_minutes__gte=0) & Q(offset_minutes__lte=525600)),
                name='events_reminder_valid_offset_minutes',
            ),
            models.UniqueConstraint(
                fields=['user', 'event', 'occurrence_date', 'offset_minutes'],
                condition=Q(event__isnull=False, offset_minutes__isnull=False, is_deleted=False),
                name='events_unique_active_event_offset_reminder',
            ),
            models.UniqueConstraint(
                fields=['user', 'title', 'scheduled_for'],
                condition=Q(event__isnull=True, is_deleted=False),
                name='events_unique_active_standalone_reminder',
            ),
        ]
        verbose_name = _('event reminder')
        verbose_name_plural = _('event reminders')

    def __str__(self):
        return f"{self.display_title} ({self.scheduled_for:%Y-%m-%d %H:%M} UTC)"

    @property
    def is_standalone(self):
        return self.event_id is None and self.original_event_id is None

    @property
    def display_title(self):
        if self.title:
            return self.title
        if self.event_id and self.event:
            return self.event.title
        if self.event_title_snapshot:
            return self.event_title_snapshot
        return _("Reminder")

    @property
    def effective_event_title(self):
        if self.event_id and self.event:
            return self.event.title
        return self.event_title_snapshot or ''

    @property
    def offset_label(self):
        if self.offset_minutes is None:
            return _("Custom Time")
        if self.offset_minutes == 0:
            return _("At event time")
        if self.offset_minutes % 10080 == 0:
            weeks = self.offset_minutes // 10080
            return f"{weeks} week{'s' if weeks != 1 else ''} before"
        if self.offset_minutes % 1440 == 0:
            days = self.offset_minutes // 1440
            return f"{days} day{'s' if days != 1 else ''} before"
        if self.offset_minutes % 60 == 0:
            hrs = self.offset_minutes // 60
            return f"{hrs} hour{'s' if hrs != 1 else ''} before"
        return f"{self.offset_minutes} min before"

    def clean(self):
        super().clean()
        if self.title is not None:
            self.title = self.title.strip()
        if self.notes is not None:
            self.notes = self.notes.strip()

        if self.event_id and self.event and self.user_id and self.event.user_id != self.user_id:
            raise ValidationError({'event': _("Reminder event must belong to the same account.")})

        if self.event_id is None and not self.original_event_id and not self.title:
            raise ValidationError({'title': _("Reminder title is required for standalone reminders.")})

        if self.event_id is None and self.offset_minutes is not None:
            self.offset_minutes = None

        if self.offset_minutes is not None and (self.offset_minutes < 0 or self.offset_minutes > 525600):
            raise ValidationError({'offset_minutes': _("Reminder lead time must be between 0 minutes and 1 year.")})

        if not self.scheduled_for:
            raise ValidationError({'scheduled_for': _("Scheduled reminder timestamp is required.")})

    def soft_delete(self, user=None, module_name=None, record_title=None):
        return super().soft_delete(
            user=user,
            module_name=module_name or 'events',
            record_title=record_title or "Reminder Record",
        )


class EventHistory(TimeStampedModel, UserScopedModel):
    """
    Immutable append-only history tracking Event lifecycle mutations
    (created, rescheduled, completed, reopened, cancelled, recurrence advanced, soft deleted/restored).
    Preserved cleanly via SET_NULL even after permanent Event purge.
    """

    EVENT_ACTION_CHOICES = [
        ('CREATED', _('Created')),
        ('RESCHEDULED', _('Rescheduled')),
        ('UPDATED', _('Updated')),
        ('COMPLETED', _('Completed')),
        ('REOPENED', _('Reopened')),
        ('CANCELLED', _('Cancelled')),
        ('RECURRENCE_ADVANCED', _('Next Recurrence Scheduled')),
        ('DELETED', _('Moved to Recycle Bin')),
        ('RESTORED', _('Restored from Recycle Bin')),
    ]

    event = models.ForeignKey(
        Event,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='history_entries',
    )
    original_event_id = models.UUIDField(null=True, blank=True, db_index=True)
    event_title_snapshot = models.CharField(max_length=255, blank=True, default='')
    action_type = models.CharField(max_length=25, choices=EVENT_ACTION_CHOICES, db_index=True)
    previous_date = models.DateField(null=True, blank=True)
    new_date = models.DateField(null=True, blank=True)
    previous_time = models.TimeField(null=True, blank=True)
    new_time = models.TimeField(null=True, blank=True)
    notes = models.TextField(blank=True, default='')
    recorded_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['-recorded_at', '-id']
        indexes = [
            models.Index(fields=['event', '-recorded_at']),
            models.Index(fields=['user', 'original_event_id', '-recorded_at']),
        ]
        verbose_name = _('event history')
        verbose_name_plural = _('event history records')

    def __str__(self):
        label = self.event.title if self.event else (self.event_title_snapshot or 'Deleted Event')
        return f"{label}: {self.get_action_type_display()}"


class PushSubscription(TimeStampedModel, UserScopedModel):
    """
    Browser Web Push subscription metadata table aligned with the architecture spec.
    Closed-browser push dispatch activates only when VAPID keys, Service Worker push
    transport, and an external scheduler/cron trigger are configured.
    """

    endpoint = models.TextField()
    endpoint_hash = models.CharField(max_length=64, db_index=True, editable=False)
    p256dh_key = models.CharField(max_length=255)
    auth_key = models.CharField(max_length=255)
    user_agent = models.CharField(max_length=255, blank=True, default='')
    is_active = models.BooleanField(default=True, db_index=True)
    last_error = models.TextField(blank=True, default='')
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'endpoint_hash'],
                name='events_unique_user_push_endpoint_hash',
            ),
        ]
        verbose_name = _('push subscription')
        verbose_name_plural = _('push subscriptions')

    def __str__(self):
        state = 'Active' if self.is_active else 'Inactive'
        return f"PushSubscription ({state}) for {self.user.email}"

    def clean(self):
        super().clean()
        if self.endpoint:
            self.endpoint = self.endpoint.strip()
        if not self.endpoint:
            raise ValidationError({'endpoint': _("Push subscription endpoint is required.")})
        if not self.endpoint.lower().startswith('https://'):
            raise ValidationError({'endpoint': _("Push subscription endpoint must use HTTPS.")})
        if not self.p256dh_key or not self.auth_key:
            raise ValidationError({'p256dh_key': _("Valid p256dh and auth keys are required.")})
        self.endpoint_hash = hashlib.sha256(self.endpoint.encode('utf-8')).hexdigest()
