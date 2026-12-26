from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from apps.common.models import SoftDeletableModel, TimeStampedModel, UserScopedModel


def format_duration_seconds(seconds, include_seconds=True):
    """Formats non-negative integer seconds as compact human-readable duration."""
    total = max(0, int(seconds or 0))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if include_seconds:
        if hours > 0:
            return f"{hours}h {minutes:02d}m {secs:02d}s"
        if minutes > 0:
            return f"{minutes}m {secs:02d}s"
        return f"{secs}s"
    if hours > 0 and minutes > 0:
        return f"{hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h"
    if minutes > 0:
        return f"{minutes}m"
    return f"{secs}s" if total > 0 else "0m"


TARGET_TYPE_CHOICES = [
    ('TASK', _('Task')),
    ('ACTIVITY', _('Activity')),
    ('STUDY', _('Study')),
]


class TimeEntry(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Manual study/task time log with preserved subject/target snapshots and midnight-crossing support.
    """

    SOURCE_CHOICES = [
        ('TIMER', _('Timer Session')),
        ('MANUAL', _('Manual Entry')),
    ]

    source = models.CharField(max_length=16, choices=SOURCE_CHOICES, default='MANUAL', db_index=True)

    task = models.ForeignKey(
        'tasks.Task',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='time_entries',
    )
    study_subject = models.ForeignKey(
        'study.StudySubject',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='time_entries',
    )
    study_topic = models.ForeignKey(
        'study.StudyTopic',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='time_entries',
    )
    study_subtopic = models.ForeignKey(
        'study.StudySubtopic',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='time_entries',
    )

    target_type = models.CharField(max_length=16, choices=TARGET_TYPE_CHOICES, db_index=True)
    original_target_id = models.UUIDField(null=True, blank=True, db_index=True)
    target_title_snapshot = models.CharField(max_length=255)
    original_category_id = models.UUIDField(null=True, blank=True)
    category_name_snapshot = models.CharField(max_length=100, blank=True, default='')
    category_color_snapshot = models.CharField(max_length=20, blank=True, default='')
    category_icon_snapshot = models.CharField(max_length=50, blank=True, default='')
    planned_duration_minutes_snapshot = models.PositiveIntegerField(null=True, blank=True)

    date = models.DateField(db_index=True)
    started_at = models.DateTimeField(null=True, blank=True, db_index=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    crosses_midnight = models.BooleanField(default=False)

    active_duration_seconds = models.PositiveIntegerField(default=0)
    paused_duration_seconds = models.PositiveIntegerField(default=0)
    duration_seconds = models.PositiveIntegerField(default=0)
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-date', '-started_at', '-created_at']
        constraints = [
            models.CheckConstraint(
                condition=(
                    (Q(task__isnull=False) & Q(study_subject__isnull=True))
                    | (Q(task__isnull=True) & Q(study_subject__isnull=False))
                    | (Q(task__isnull=True) & Q(study_subject__isnull=True))
                ),
                name='time_entry_exclusive_target',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'date', 'is_deleted']),
            models.Index(fields=['user', 'source', 'is_deleted']),
            models.Index(fields=['user', 'target_type', 'is_deleted']),
        ]

    def __str__(self):
        return f"{self.target_title_snapshot} ({self.formatted_duration})"

    def clean(self):
        super().clean()
        targets_count = sum(bool(x) for x in (self.task_id, self.study_subject_id))
        if targets_count > 1:
            raise ValidationError(_("A time entry can belong to only one target (task or study subject)."))
        if self._state.adding and targets_count == 0:
            raise ValidationError(_("A time entry must be linked to an existing task or study subject."))
        if self.task_id and self.target_type != 'TASK':
            raise ValidationError({'target_type': _("Target type must be TASK when linking a task.")})
        if self.study_subject_id and self.target_type != 'STUDY':
            raise ValidationError({'target_type': _("Target type must be STUDY when linking a study subject.")})
        if self.study_topic_id and self.study_subject_id and self.study_topic.subject_id != self.study_subject_id:
            raise ValidationError({'study_topic': _("Study topic must belong to the selected subject.")})
        if self.study_subtopic_id and (not self.study_topic_id or self.study_subtopic.topic_id != self.study_topic_id):
            raise ValidationError({'study_subtopic': _("Study subtopic must belong to the selected topic.")})

        if self.source == 'MANUAL' and self.duration_seconds < 1:
            raise ValidationError({'duration_seconds': _("Manual time entries must have a positive duration.")})

        if self.source == 'MANUAL' and self.start_time and self.end_time and not self.crosses_midnight:
            if self.end_time <= self.start_time:
                raise ValidationError({
                    'end_time': _("End time must be after start time (or mark 'Crosses midnight' if ending next day).")
                })

        if self.started_at and self.ended_at and self.ended_at < self.started_at:
            raise ValidationError({'ended_at': _("End timestamp cannot be earlier than start timestamp.")})

    @property
    def formatted_duration(self):
        return format_duration_seconds(self.duration_seconds, include_seconds=False)

    @property
    def formatted_duration_compact(self):
        return format_duration_seconds(self.duration_seconds, include_seconds=False)

    @property
    def effective_target_title(self):
        if self.task_id and self.task and not self.task.is_deleted:
            return self.task.title
        if self.study_subject_id and self.study_subject and not self.study_subject.is_deleted:
            parts = [self.study_subject.name]
            if self.study_topic_id and self.study_topic and not self.study_topic.is_deleted:
                parts.append(self.study_topic.name)
                if self.study_subtopic_id and self.study_subtopic and not self.study_subtopic.is_deleted:
                    parts.append(self.study_subtopic.name)
            return " · ".join(parts)
        return self.target_title_snapshot

    @property
    def is_target_available(self):
        if self.task_id and self.task and not self.task.is_deleted:
            return True
        if self.study_subject_id and self.study_subject and not self.study_subject.is_deleted:
            return True
        return False

    @property
    def effective_category_name(self):
        if self.study_subject_id and self.study_subject and not getattr(self.study_subject, 'is_deleted', False):
            return self.study_subject.name
        return self.category_name_snapshot or 'Uncategorized'

    @property
    def effective_category_color(self):
        if self.study_subject_id and self.study_subject and not getattr(self.study_subject, 'is_deleted', False):
            return self.study_subject.color
        return self.category_color_snapshot or '#64748b'
