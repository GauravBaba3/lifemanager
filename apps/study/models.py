from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.common.models import SoftDeletableModel, TimeStampedModel, UserScopedModel


class StudySubject(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Top-level Study Curriculum unit (e.g., Data Structures, Distributed Systems, Organic Chemistry).
    Supports color coding, optional target study hours, non-destructive archival, and Recycle Bin recovery.
    """

    name = models.CharField(max_length=150)
    color = models.CharField(max_length=7, default='#3B82F6')
    icon = models.CharField(max_length=50, default='book-open', blank=True)
    description = models.TextField(blank=True, default='')
    target_hours = models.DecimalField(max_digits=6, decimal_places=1, null=True, blank=True)
    is_archived = models.BooleanField(default=False, db_index=True)
    archived_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['is_archived', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'name'],
                condition=Q(is_deleted=False),
                name='study_subject_unique_active_name',
            ),
            models.CheckConstraint(
                condition=Q(target_hours__isnull=True) | Q(target_hours__gt=Decimal('0.0')),
                name='study_subject_positive_target_hours',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'is_deleted', 'is_archived']),
        ]
        verbose_name = _('study subject')
        verbose_name_plural = _('study subjects')

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if self.name:
            self.name = self.name.strip()
        if not self.name:
            raise ValidationError({'name': _("Subject name is required.")})
        if self.color and not self.color.startswith('#'):
            self.color = f"#{self.color}"
        if self.target_hours is not None and self.target_hours <= Decimal('0.0'):
            raise ValidationError({'target_hours': _("Target study hours must be greater than zero.")})
        if self.user_id and not self.is_deleted:
            dup = StudySubject.objects.filter(
                user_id=self.user_id, name__iexact=self.name, is_deleted=False
            ).exclude(pk=self.pk)
            if dup.exists():
                raise ValidationError({'name': _("You already have an active subject named '%(name)s'.") % {'name': self.name}})

    def restore(self):
        if StudySubject.objects.filter(
            user_id=self.user_id, name__iexact=self.name, is_deleted=False
        ).exclude(pk=self.pk).exists():
            suffix = ' (Restored)'
            self.name = f"{self.name[:150 - len(suffix)]}{suffix}"
        self.is_deleted = False
        self.deleted_at = None
        self.save()

    def sync_historical_snapshots(self):
        from apps.time_tracking.models import TimeEntry
        StudySchedule.all_objects.filter(subject=self).update(
            subject_name_snapshot=self.name,
            subject_color_snapshot=self.color,
        )
        for entry in TimeEntry.all_objects.select_related('study_topic', 'study_subtopic').filter(study_subject=self):
            parts = [self.name]
            if entry.study_topic:
                parts.append(entry.study_topic.name)
                if entry.study_subtopic:
                    parts.append(entry.study_subtopic.name)
            entry.target_title_snapshot = " · ".join(parts)
            entry.category_name_snapshot = self.name
            entry.category_color_snapshot = self.color
            entry.category_icon_snapshot = self.icon
            entry.save(update_fields=[
                'target_title_snapshot',
                'category_name_snapshot',
                'category_color_snapshot',
                'category_icon_snapshot',
                'updated_at',
            ])

    def hard_delete(self):
        self.sync_historical_snapshots()
        super().hard_delete()


class StudyTopic(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Curriculum chapter / topic belonging to a StudySubject.
    Automatically syncs is_completed from active StudySubtopics when subtopics exist.
    """

    subject = models.ForeignKey(
        StudySubject,
        on_delete=models.CASCADE,
        related_name='topics',
    )
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default='')
    order = models.PositiveIntegerField(default=0)
    is_completed = models.BooleanField(default=False, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['order', 'created_at', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['subject', 'name'],
                condition=Q(is_deleted=False),
                name='study_topic_unique_active_name',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'subject', 'is_deleted']),
        ]
        verbose_name = _('study topic')
        verbose_name_plural = _('study topics')

    def __str__(self):
        return f"{self.subject.name} · {self.name}"

    def clean(self):
        super().clean()
        if self.name:
            self.name = self.name.strip()
        if not self.name:
            raise ValidationError({'name': _("Topic name is required.")})
        if self.subject_id and not self.user_id:
            self.user_id = self.subject.user_id
        if self.subject_id and not self.is_deleted:
            dup = StudyTopic.objects.filter(
                subject_id=self.subject_id, name__iexact=self.name, is_deleted=False
            ).exclude(pk=self.pk)
            if dup.exists():
                raise ValidationError({'name': _("Topic '%(name)s' already exists in this subject.") % {'name': self.name}})

    def restore(self):
        if StudyTopic.objects.filter(
            subject_id=self.subject_id, name__iexact=self.name, is_deleted=False
        ).exclude(pk=self.pk).exists():
            suffix = ' (Restored)'
            self.name = f"{self.name[:200 - len(suffix)]}{suffix}"
        self.is_deleted = False
        self.deleted_at = None
        self.save()

    def sync_historical_snapshots(self):
        from apps.time_tracking.models import TimeEntry
        StudySchedule.all_objects.filter(topic=self).update(topic_name_snapshot=self.name)
        for entry in TimeEntry.all_objects.select_related('study_subject', 'study_subtopic').filter(study_topic=self):
            subj_name = entry.study_subject.name if entry.study_subject else (entry.category_name_snapshot or 'Study')
            parts = [subj_name, self.name]
            if entry.study_subtopic:
                parts.append(entry.study_subtopic.name)
            entry.target_title_snapshot = " · ".join(parts)
            entry.save(update_fields=['target_title_snapshot', 'updated_at'])

    def hard_delete(self):
        self.sync_historical_snapshots()
        super().hard_delete()

    @property
    def active_subtopics(self):
        return self.subtopics.filter(is_deleted=False)

    @property
    def progress_percentage(self):
        subs = list(self.subtopics.filter(is_deleted=False))
        if not subs:
            return 100 if self.is_completed else 0
        done = sum(1 for s in subs if s.is_completed)
        return round((done / len(subs)) * 100)


class StudySubtopic(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Fine-grained Study Subtopic / unit under a StudyTopic.
    """

    topic = models.ForeignKey(
        StudyTopic,
        on_delete=models.CASCADE,
        related_name='subtopics',
    )
    name = models.CharField(max_length=200)
    notes = models.TextField(blank=True, default='')
    order = models.PositiveIntegerField(default=0)
    is_completed = models.BooleanField(default=False, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['order', 'created_at', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['topic', 'name'],
                condition=Q(is_deleted=False),
                name='study_subtopic_unique_active_name',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'topic', 'is_deleted']),
        ]
        verbose_name = _('study subtopic')
        verbose_name_plural = _('study subtopics')

    def __str__(self):
        return f"{self.topic.name} · {self.name}"

    def clean(self):
        super().clean()
        if self.name:
            self.name = self.name.strip()
        if not self.name:
            raise ValidationError({'name': _("Subtopic name is required.")})
        if self.topic_id and not self.user_id:
            self.user_id = self.topic.user_id
        if self.topic_id and not self.is_deleted:
            dup = StudySubtopic.objects.filter(
                topic_id=self.topic_id, name__iexact=self.name, is_deleted=False
            ).exclude(pk=self.pk)
            if dup.exists():
                raise ValidationError({'name': _("Subtopic '%(name)s' already exists under this topic.") % {'name': self.name}})

    def restore(self):
        if StudySubtopic.objects.filter(
            topic_id=self.topic_id, name__iexact=self.name, is_deleted=False
        ).exclude(pk=self.pk).exists():
            suffix = ' (Restored)'
            self.name = f"{self.name[:200 - len(suffix)]}{suffix}"
        self.is_deleted = False
        self.deleted_at = None
        self.save()

    def sync_historical_snapshots(self):
        from apps.time_tracking.models import TimeEntry
        StudySchedule.all_objects.filter(subtopic=self).update(subtopic_name_snapshot=self.name)
        for entry in TimeEntry.all_objects.select_related('study_subject', 'study_topic').filter(study_subtopic=self):
            subj_name = entry.study_subject.name if entry.study_subject else (entry.category_name_snapshot or 'Study')
            parts = [subj_name]
            if entry.study_topic:
                parts.append(entry.study_topic.name)
            parts.append(self.name)
            entry.target_title_snapshot = " · ".join(parts)
            entry.save(update_fields=['target_title_snapshot', 'updated_at'])

    def hard_delete(self):
        self.sync_historical_snapshots()
        super().hard_delete()


class StudySchedule(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Planned study session on a specific calendar date with allocated study duration.
    Preserves subject/topic/subtopic name snapshots cleanly even if curriculum nodes are purged.
    """

    subject = models.ForeignKey(
        StudySubject,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='schedules',
    )
    subject_name_snapshot = models.CharField(max_length=150, blank=True, default='')
    subject_color_snapshot = models.CharField(max_length=7, blank=True, default='#3B82F6')

    topic = models.ForeignKey(
        StudyTopic,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='schedules',
    )
    topic_name_snapshot = models.CharField(max_length=200, blank=True, default='')

    subtopic = models.ForeignKey(
        StudySubtopic,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='schedules',
    )
    subtopic_name_snapshot = models.CharField(max_length=200, blank=True, default='')

    scheduled_date = models.DateField(db_index=True)
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    allocated_minutes = models.PositiveIntegerField(default=60)
    is_completed = models.BooleanField(default=False, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['scheduled_date', 'start_time', '-created_at']
        constraints = [
            models.CheckConstraint(
                condition=Q(allocated_minutes__gt=0),
                name='study_schedule_positive_minutes',
            ),
            models.CheckConstraint(
                condition=Q(start_time__isnull=True) | Q(end_time__isnull=True) | Q(end_time__gt=F('start_time')),
                name='study_schedule_valid_time_range',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'is_deleted', 'scheduled_date']),
        ]
        verbose_name = _('study schedule')
        verbose_name_plural = _('study schedules')

    def __str__(self):
        return f"{self.effective_subject_name} ({self.scheduled_date})"

    def clean(self):
        super().clean()
        if self._state.adding and not self.subject_id:
            raise ValidationError({'subject': _("Select a study subject for this planned session.")})
        if self.allocated_minutes is None or self.allocated_minutes < 1:
            raise ValidationError({'allocated_minutes': _("Allocated duration must be at least 1 minute.")})
        if (self.start_time and not self.end_time) or (self.end_time and not self.start_time):
            raise ValidationError(_("Provide both start and end times, or leave both blank."))
        if self.start_time and self.end_time and self.end_time <= self.start_time:
            raise ValidationError({'end_time': _("End time must be after start time.")})
        if self.topic_id and self.subject_id and self.topic.subject_id != self.subject_id:
            raise ValidationError({'topic': _("Selected topic does not belong to the selected subject.")})
        if self.subtopic_id:
            if not self.topic_id:
                raise ValidationError({'subtopic': _("Select a topic before selecting a subtopic.")})
            if self.subtopic.topic_id != self.topic_id:
                raise ValidationError({'subtopic': _("Selected subtopic does not belong to the selected topic.")})

    @property
    def effective_subject_name(self):
        if self.subject_id and self.subject and not self.subject.is_deleted:
            return self.subject.name
        return self.subject_name_snapshot or 'Deleted Subject'

    @property
    def effective_subject_color(self):
        if self.subject_id and self.subject and not self.subject.is_deleted:
            return self.subject.color
        return self.subject_color_snapshot or '#3B82F6'

    @property
    def effective_topic_name(self):
        if self.topic_id and self.topic and not self.topic.is_deleted:
            return self.topic.name
        return self.topic_name_snapshot

    @property
    def effective_subtopic_name(self):
        if self.subtopic_id and self.subtopic and not self.subtopic.is_deleted:
            return self.subtopic.name
        return self.subtopic_name_snapshot

    @property
    def formatted_allocated(self):
        hrs, mins = divmod(self.allocated_minutes or 0, 60)
        if hrs and mins:
            return f"{hrs}h {mins}m"
        if hrs:
            return f"{hrs}h"
        return f"{mins}m"


class StudyTaskLink(TimeStampedModel, UserScopedModel):
    """Links an existing universal Task (from apps.tasks) to a StudySubject and optional Topic/Subtopic."""

    subject = models.ForeignKey(StudySubject, on_delete=models.CASCADE, related_name='task_links')
    topic = models.ForeignKey(StudyTopic, null=True, blank=True, on_delete=models.SET_NULL, related_name='task_links')
    subtopic = models.ForeignKey(StudySubtopic, null=True, blank=True, on_delete=models.SET_NULL, related_name='task_links')
    task = models.ForeignKey('tasks.Task', on_delete=models.CASCADE, related_name='study_links')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['subject', 'task'], name='study_unique_subject_task_link'),
        ]
        indexes = [
            models.Index(fields=['user', 'subject']),
        ]
        verbose_name = _('study task link')
        verbose_name_plural = _('study task links')

    def clean(self):
        super().clean()
        if self.topic_id and self.subject_id and self.topic.subject_id != self.subject_id:
            raise ValidationError({'topic': _("Linked topic must belong to the same study subject.")})
        if self.subtopic_id and self.topic_id and self.subtopic.topic_id != self.topic_id:
            raise ValidationError({'subtopic': _("Linked subtopic must belong to the selected topic.")})


class StudyGoalLink(TimeStampedModel, UserScopedModel):
    """Links an existing Goal (from apps.goals) to a StudySubject and optional Topic."""

    subject = models.ForeignKey(StudySubject, on_delete=models.CASCADE, related_name='goal_links')
    topic = models.ForeignKey(StudyTopic, null=True, blank=True, on_delete=models.SET_NULL, related_name='goal_links')
    goal = models.ForeignKey('goals.Goal', on_delete=models.CASCADE, related_name='study_links')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['subject', 'goal'], name='study_unique_subject_goal_link'),
        ]
        indexes = [
            models.Index(fields=['user', 'subject']),
        ]
        verbose_name = _('study goal link')
        verbose_name_plural = _('study goal links')

    def clean(self):
        super().clean()
        if self.topic_id and self.subject_id and self.topic.subject_id != self.subject_id:
            raise ValidationError({'topic': _("Linked topic must belong to the same study subject.")})


class StudyHabitLink(TimeStampedModel, UserScopedModel):
    """Links an existing Habit (from apps.habits) to a StudySubject."""

    subject = models.ForeignKey(StudySubject, on_delete=models.CASCADE, related_name='habit_links')
    habit = models.ForeignKey('habits.Habit', on_delete=models.CASCADE, related_name='study_links')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['subject', 'habit'], name='study_unique_subject_habit_link'),
        ]
        indexes = [
            models.Index(fields=['user', 'subject']),
        ]
        verbose_name = _('study habit link')
        verbose_name_plural = _('study habit links')


class StudyNoteLink(TimeStampedModel, UserScopedModel):
    """Links an existing Note (from apps.notes) to a StudySubject and optional Topic/Subtopic."""

    subject = models.ForeignKey(StudySubject, on_delete=models.CASCADE, related_name='note_links')
    topic = models.ForeignKey(StudyTopic, null=True, blank=True, on_delete=models.SET_NULL, related_name='note_links')
    subtopic = models.ForeignKey(StudySubtopic, null=True, blank=True, on_delete=models.SET_NULL, related_name='note_links')
    note = models.ForeignKey('notes.Note', on_delete=models.CASCADE, related_name='study_links')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['subject', 'note'], name='study_unique_subject_note_link'),
        ]
        indexes = [
            models.Index(fields=['user', 'subject']),
        ]
        verbose_name = _('study note link')
        verbose_name_plural = _('study note links')

    def clean(self):
        super().clean()
        if self.topic_id and self.subject_id and self.topic.subject_id != self.subject_id:
            raise ValidationError({'topic': _("Linked topic must belong to the same study subject.")})
        if self.subtopic_id and self.topic_id and self.subtopic.topic_id != self.topic_id:
            raise ValidationError({'subtopic': _("Linked subtopic must belong to the selected topic.")})
