import datetime
from django.db import models
from django.utils import timezone
from django.core.validators import MinValueValidator, MaxValueValidator
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from apps.common.models import TimeStampedModel, SoftDeletableModel, UserScopedModel


class GoalCategory(TimeStampedModel, UserScopedModel):
    """
    Custom user-defined category for Goals.
    Safe deletion clears Goal.category via SET_NULL while preserving category snapshots.
    """
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    color = models.CharField(max_length=7, default='#8B5CF6')
    icon = models.CharField(max_length=50, default='target', blank=True)

    class Meta:
        ordering = ['name']
        unique_together = ('user', 'name')
        verbose_name = _('goal category')
        verbose_name_plural = _('goal categories')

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


class Goal(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    User-scoped Goal supporting Manual and Linked (Task/Habit) progress tracking,
    progress history retention, completion/reopening lifecycle, archival, and Recycle Bin recovery.
    """
    PRIORITY_CHOICES = [
        ('HIGH', _('High')),
        ('MEDIUM', _('Medium')),
        ('LOW', _('Low')),
    ]

    STATUS_CHOICES = [
        ('NOT_STARTED', _('Not Started')),
        ('IN_PROGRESS', _('In Progress')),
        ('COMPLETED', _('Completed')),
        ('ON_HOLD', _('On Hold')),
    ]

    PROGRESS_MODE_CHOICES = [
        ('MANUAL', _('Manual')),
        ('LINKED', _('Linked (Tasks & Habits)')),
    ]

    category = models.ForeignKey(
        GoalCategory,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='goals'
    )
    category_name_snapshot = models.CharField(max_length=100, blank=True)
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    start_date = models.DateField(default=timezone.localdate, db_index=True)
    deadline = models.DateField(null=True, blank=True, db_index=True)
    priority = models.CharField(
        max_length=10,
        choices=PRIORITY_CHOICES,
        default='MEDIUM',
        db_index=True
    )
    status = models.CharField(
        max_length=15,
        choices=STATUS_CHOICES,
        default='NOT_STARTED',
        db_index=True
    )
    progress_mode = models.CharField(
        max_length=10,
        choices=PROGRESS_MODE_CHOICES,
        default='MANUAL',
        db_index=True
    )
    progress = models.PositiveSmallIntegerField(
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)]
    )
    # Preserves manual progress even while user switches temporarily to LINKED mode
    manual_progress = models.PositiveSmallIntegerField(
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)]
    )
    is_archived = models.BooleanField(default=False, db_index=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    linked_tasks = models.ManyToManyField(
        'tasks.Task',
        through='GoalTaskLink',
        related_name='linked_goals',
        blank=True
    )
    linked_habits = models.ManyToManyField(
        'habits.Habit',
        through='GoalHabitLink',
        related_name='linked_goals',
        blank=True
    )

    class Meta:
        ordering = ['deadline', 'priority', 'title']
        indexes = [
            models.Index(fields=['user', 'status', 'is_deleted']),
            models.Index(fields=['user', 'priority', 'is_deleted']),
            models.Index(fields=['user', 'deadline', 'is_deleted']),
            models.Index(fields=['user', 'is_archived', 'is_deleted']),
            models.Index(fields=['user', 'category']),
        ]
        verbose_name = _('goal')
        verbose_name_plural = _('goals')

    def __str__(self):
        return f"{self.title} ({self.progress}%)"

    @property
    def effective_category_name(self):
        if self.category:
            return self.category.name
        return self.category_name_snapshot

    @property
    def is_overdue(self):
        if self.deadline and self.status != 'COMPLETED' and not self.is_archived:
            return self.deadline < timezone.localdate()
        return False

    @property
    def is_due_soon(self):
        if self.deadline and self.status != 'COMPLETED' and not self.is_archived:
            today = timezone.localdate()
            return today <= self.deadline <= today + datetime.timedelta(days=7)
        return False

    def clean(self):
        super().clean()
        if self.title:
            self.title = self.title.strip()
        if not self.title:
            raise ValidationError({'title': _("Goal title is required.")})

        if self.progress is not None and (self.progress < 0 or self.progress > 100):
            raise ValidationError({'progress': _("Progress percentage must be between 0 and 100.")})

        if self.manual_progress is not None and (self.manual_progress < 0 or self.manual_progress > 100):
            raise ValidationError({'manual_progress': _("Manual progress percentage must be between 0 and 100.")})

        if self.start_date and self.deadline and self.deadline < self.start_date:
            raise ValidationError({'deadline': _("Deadline must be on or after the goal start date.")})

        if self.category and self.user_id and self.category.user_id != self.user_id:
            raise ValidationError({'category': _("Goal category must belong to the same account.")})

    def save(self, *args, **kwargs):
        if self.category:
            self.category_name_snapshot = self.category.name
        if self.is_archived and not self.archived_at:
            self.archived_at = timezone.now()
        elif not self.is_archived and self.archived_at:
            self.archived_at = None
        if self.status == 'COMPLETED' and not self.completed_at:
            self.completed_at = timezone.now()
        elif self.status != 'COMPLETED' and self.completed_at:
            self.completed_at = None
        super().save(*args, **kwargs)

    def sync_historical_snapshots(self):
        """
        Ensures progress history records preserve original_goal_id and title snapshot
        before soft deletion or permanent purge.
        """
        GoalProgressHistory.objects.filter(
            goal=self,
            user_id=self.user_id,
            original_goal_id__isnull=True
        ).update(original_goal_id=self.pk, goal_title_snapshot=self.title)

        GoalProgressHistory.objects.filter(
            goal=self,
            user_id=self.user_id,
            goal_title_snapshot=''
        ).update(goal_title_snapshot=self.title)

    def hard_delete(self):
        self.sync_historical_snapshots()
        super().hard_delete()

    def restore(self):
        super().restore()
        if self.progress_mode == 'LINKED':
            from .services import GoalService
            GoalService.recalculate_linked_goal(self)


class GoalProgressHistory(TimeStampedModel, UserScopedModel):
    """
    Immutable append-only audit timeline tracking goal progress updates, completions,
    reopenings, and progress mode switches. Preserved via SET_NULL even after permanent purge.
    """
    EVENT_TYPE_CHOICES = [
        ('PROGRESS_UPDATE', _('Progress Update')),
        ('COMPLETED', _('Completed')),
        ('REOPENED', _('Reopened')),
        ('MODE_SWITCH', _('Mode Switch')),
        ('STATUS_CHANGE', _('Status Change')),
    ]

    goal = models.ForeignKey(
        Goal,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='progress_history'
    )
    original_goal_id = models.UUIDField(null=True, blank=True, db_index=True)
    goal_title_snapshot = models.CharField(max_length=255, blank=True)
    previous_progress = models.PositiveSmallIntegerField()
    new_progress = models.PositiveSmallIntegerField()
    previous_status = models.CharField(max_length=15)
    new_status = models.CharField(max_length=15)
    progress_mode = models.CharField(max_length=10, default='MANUAL')
    event_type = models.CharField(
        max_length=20,
        choices=EVENT_TYPE_CHOICES,
        default='PROGRESS_UPDATE'
    )
    notes = models.TextField(blank=True)
    recorded_at = models.DateTimeField(default=timezone.now, db_index=True)
    completed_at_snapshot = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-recorded_at', '-id']
        indexes = [
            models.Index(fields=['goal', 'recorded_at']),
            models.Index(fields=['user', 'original_goal_id', 'recorded_at']),
        ]
        verbose_name = _('goal progress history')
        verbose_name_plural = _('goal progress history records')

    def __str__(self):
        title = self.goal.title if self.goal else (self.goal_title_snapshot or _('Deleted Goal'))
        return f"{title}: {self.previous_progress}% -> {self.new_progress}% ({self.get_event_type_display()})"


class GoalTaskLink(TimeStampedModel, UserScopedModel):
    """
    Explicit relationship linking a Goal to a Task (one goal <-> many tasks).
    Enforces strict user ownership isolation and uniqueness.
    """
    goal = models.ForeignKey(
        Goal,
        on_delete=models.CASCADE,
        related_name='task_links'
    )
    task = models.ForeignKey(
        'tasks.Task',
        on_delete=models.CASCADE,
        related_name='goal_links'
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['goal', 'task'], name='unique_goal_task_link')
        ]
        indexes = [
            models.Index(fields=['user', 'goal']),
            models.Index(fields=['user', 'task']),
        ]
        verbose_name = _('goal task link')
        verbose_name_plural = _('goal task links')

    def __str__(self):
        return f"Goal({self.goal.title}) <-> Task({self.task.title})"

    def clean(self):
        super().clean()
        if self.goal_id and self.goal.user_id != self.user_id:
            raise ValidationError({'goal': _("Goal must belong to the same account.")})
        if self.task_id and self.task.user_id != self.user_id:
            raise ValidationError({'task': _("Linked task must belong to the same account.")})


class GoalHabitLink(TimeStampedModel, UserScopedModel):
    """
    Explicit relationship linking a Goal to a Habit (one goal <-> many habits).
    Enforces strict user ownership isolation and uniqueness.
    """
    goal = models.ForeignKey(
        Goal,
        on_delete=models.CASCADE,
        related_name='habit_links'
    )
    habit = models.ForeignKey(
        'habits.Habit',
        on_delete=models.CASCADE,
        related_name='goal_links'
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['goal', 'habit'], name='unique_goal_habit_link')
        ]
        indexes = [
            models.Index(fields=['user', 'goal']),
            models.Index(fields=['user', 'habit']),
        ]
        verbose_name = _('goal habit link')
        verbose_name_plural = _('goal habit links')

    def __str__(self):
        return f"Goal({self.goal.title}) <-> Habit({self.habit.title})"

    def clean(self):
        super().clean()
        if self.goal_id and self.goal.user_id != self.user_id:
            raise ValidationError({'goal': _("Goal must belong to the same account.")})
        if self.habit_id and self.habit.user_id != self.user_id:
            raise ValidationError({'habit': _("Linked habit must belong to the same account.")})
