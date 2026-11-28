from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.common.models import SoftDeletableModel, Tag, TimeStampedModel, UserScopedModel


class IdeaCategory(TimeStampedModel, UserScopedModel):
    """
    User-scoped color-coded categorization for Ideas.
    Safe deletion clears Idea.category via SET_NULL while preserving category snapshots.
    """

    name = models.CharField(max_length=100)
    description = models.TextField(blank=True, default='')
    color = models.CharField(max_length=7, default='#F97316')
    icon = models.CharField(max_length=50, default='lightbulb', blank=True)

    class Meta:
        ordering = ['name']
        unique_together = ('user', 'name')
        verbose_name = _('idea category')
        verbose_name_plural = _('idea categories')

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


class Idea(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Personal Idea record managed through a structured pipeline workflow
    (New -> Exploring -> In Progress -> Implemented / Rejected), with shared Tags,
    pinning, transition history, and non-duplicating links to Tasks, Goals & Notes.
    """

    PRIORITY_CHOICES = [
        ('HIGH', _('High')),
        ('MEDIUM', _('Medium')),
        ('LOW', _('Low')),
    ]

    STATUS_CHOICES = [
        ('NEW', _('New')),
        ('EXPLORING', _('Exploring')),
        ('IN_PROGRESS', _('In Progress')),
        ('IMPLEMENTED', _('Implemented')),
        ('REJECTED', _('Rejected')),
    ]

    ALLOWED_TRANSITIONS = {
        'NEW': {'EXPLORING', 'IN_PROGRESS', 'REJECTED'},
        'EXPLORING': {'NEW', 'IN_PROGRESS', 'IMPLEMENTED', 'REJECTED'},
        'IN_PROGRESS': {'EXPLORING', 'IMPLEMENTED', 'REJECTED'},
        'IMPLEMENTED': {'EXPLORING', 'IN_PROGRESS'},
        'REJECTED': {'NEW', 'EXPLORING'},
    }

    title = models.CharField(max_length=255, db_index=True)
    description = models.TextField()
    category = models.ForeignKey(
        IdeaCategory,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='ideas',
    )
    category_name_snapshot = models.CharField(max_length=100, blank=True, default='')
    category_color_snapshot = models.CharField(max_length=7, blank=True, default='')
    tags = models.ManyToManyField(Tag, blank=True, related_name='ideas')
    priority = models.CharField(max_length=10, choices=PRIORITY_CHOICES, default='MEDIUM', db_index=True)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='NEW', db_index=True)
    is_pinned = models.BooleanField(default=False, db_index=True)
    pinned_at = models.DateTimeField(null=True, blank=True)
    implemented_at = models.DateTimeField(null=True, blank=True)
    rejected_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-is_pinned', '-updated_at']
        indexes = [
            models.Index(fields=['user', 'is_deleted', '-is_pinned', '-updated_at']),
            models.Index(fields=['user', 'is_deleted', 'status', '-updated_at']),
            models.Index(fields=['user', 'category', 'is_deleted']),
        ]
        verbose_name = _('idea')
        verbose_name_plural = _('ideas')

    def __str__(self):
        return self.title

    def clean(self):
        super().clean()
        if self.title:
            self.title = self.title.strip()
        if not self.title:
            raise ValidationError({'title': _("Idea title cannot be empty.")})
        if self.description is not None:
            self.description = self.description.strip()
        if not self.description:
            raise ValidationError({'description': _("Idea description cannot be empty.")})
        if self.category_id and self.category and self.user_id and self.category.user_id != self.user_id:
            raise ValidationError({'category': _("Idea category must belong to the same account.")})

    def can_transition_to(self, target_status):
        if target_status == self.status:
            return True
        return target_status in self.ALLOWED_TRANSITIONS.get(self.status, set())

    @property
    def allowed_next_statuses(self):
        allowed = self.ALLOWED_TRANSITIONS.get(self.status, set())
        return [(code, label) for code, label in self.STATUS_CHOICES if code in allowed]

    @property
    def effective_category_name(self):
        if self.category_id and self.category:
            return self.category.name
        return self.category_name_snapshot or 'Uncategorized'

    @property
    def effective_category_color(self):
        if self.category_id and self.category:
            return self.category.color
        return self.category_color_snapshot or '#F97316'

    @property
    def active_tags(self):
        return self.tags.filter(is_deleted=False)

    @property
    def excerpt(self):
        text = " ".join((self.description or "").split())
        if len(text) <= 150:
            return text
        return text[:147] + "..."

    def sync_historical_snapshots(self):
        IdeaStatusHistory.objects.filter(
            idea=self,
            user_id=self.user_id,
            original_idea_id__isnull=True,
        ).update(original_idea_id=self.pk, idea_title_snapshot=self.title)
        IdeaStatusHistory.objects.filter(
            idea=self,
            user_id=self.user_id,
            idea_title_snapshot='',
        ).update(idea_title_snapshot=self.title)

    def hard_delete(self):
        self.sync_historical_snapshots()
        super().hard_delete()


class IdeaStatusHistory(TimeStampedModel, UserScopedModel):
    """
    Append-only historical timeline recording Idea pipeline stage transitions.
    Preserved via SET_NULL even if the parent Idea is soft-deleted or purged.
    """

    idea = models.ForeignKey(
        Idea,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='status_history',
    )
    original_idea_id = models.UUIDField(null=True, blank=True, db_index=True)
    idea_title_snapshot = models.CharField(max_length=255, blank=True, default='')
    previous_status = models.CharField(max_length=15, blank=True, default='')
    new_status = models.CharField(max_length=15)
    rationale = models.TextField(blank=True, default='')
    changed_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['-changed_at', '-id']
        indexes = [
            models.Index(fields=['idea', '-changed_at']),
            models.Index(fields=['user', 'original_idea_id', '-changed_at']),
        ]
        verbose_name = _('idea status history')
        verbose_name_plural = _('idea status history records')

    def __str__(self):
        label = self.idea.title if self.idea else (self.idea_title_snapshot or 'Deleted Idea')
        return f"{label}: {self.previous_status or 'INIT'} -> {self.new_status}"


class IdeaTaskLink(TimeStampedModel, UserScopedModel):
    """Connects an Idea to an implementation Task (apps.tasks) without duplicating Task tables."""

    idea = models.ForeignKey(Idea, on_delete=models.CASCADE, related_name='task_links')
    task = models.ForeignKey('tasks.Task', on_delete=models.CASCADE, related_name='idea_links')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['idea', 'task'], name='ideas_unique_idea_task_link'),
        ]
        indexes = [
            models.Index(fields=['user', 'idea']),
        ]
        verbose_name = _('idea task link')
        verbose_name_plural = _('idea task links')


class IdeaGoalLink(TimeStampedModel, UserScopedModel):
    """Connects an Idea to an execution Goal (apps.goals) without duplicating Goal tables."""

    idea = models.ForeignKey(Idea, on_delete=models.CASCADE, related_name='goal_links')
    goal = models.ForeignKey('goals.Goal', on_delete=models.CASCADE, related_name='idea_links')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['idea', 'goal'], name='ideas_unique_idea_goal_link'),
        ]
        indexes = [
            models.Index(fields=['user', 'idea']),
        ]
        verbose_name = _('idea goal link')
        verbose_name_plural = _('idea goal links')


class IdeaNoteLink(TimeStampedModel, UserScopedModel):
    """Connects an Idea to research/design Notes (apps.notes) without duplicating Note tables."""

    idea = models.ForeignKey(Idea, on_delete=models.CASCADE, related_name='note_links')
    note = models.ForeignKey('notes.Note', on_delete=models.CASCADE, related_name='idea_links')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['idea', 'note'], name='ideas_unique_idea_note_link'),
        ]
        indexes = [
            models.Index(fields=['user', 'idea']),
        ]
        verbose_name = _('idea note link')
        verbose_name_plural = _('idea note links')
