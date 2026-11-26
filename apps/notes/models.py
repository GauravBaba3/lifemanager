from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.common.models import SoftDeletableModel, Tag, TimeStampedModel, UserScopedModel


class NoteCategory(TimeStampedModel, UserScopedModel):
    """
    User-scoped color-coded categorization for Notes.
    Safe deletion uses SET_NULL on Note while preserving category snapshots.
    """

    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    color = models.CharField(max_length=7, default='#F59E0B')
    icon = models.CharField(max_length=50, default='file-text', blank=True)

    class Meta:
        ordering = ['name']
        unique_together = ('user', 'name')
        verbose_name = _('note category')
        verbose_name_plural = _('note categories')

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


class Note(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Standalone categorized & tagged personal Note supporting pinning, revision history,
    full-text search, and soft deletion via Recycle Bin.
    """

    title = models.CharField(max_length=255, db_index=True)
    content = models.TextField()
    category = models.ForeignKey(
        NoteCategory,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='notes',
    )
    category_name_snapshot = models.CharField(max_length=100, blank=True, default='')
    category_color_snapshot = models.CharField(max_length=7, blank=True, default='')
    tags = models.ManyToManyField(Tag, blank=True, related_name='notes')
    is_pinned = models.BooleanField(default=False, db_index=True)
    pinned_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-is_pinned', '-updated_at']
        indexes = [
            models.Index(fields=['user', 'is_deleted', '-is_pinned', '-updated_at']),
            models.Index(fields=['user', 'category', 'is_deleted']),
        ]

    def __str__(self):
        return self.title

    def clean(self):
        super().clean()
        if self.title:
            self.title = self.title.strip()
        if not self.title:
            raise ValidationError({'title': _("Note title cannot be empty.")})
        if self.content is not None:
            self.content = self.content.strip()
        if not self.content:
            raise ValidationError({'content': _("Note content cannot be empty.")})

    @property
    def effective_category_name(self):
        if self.category_id and self.category:
            return self.category.name
        return self.category_name_snapshot or 'Uncategorized'

    @property
    def effective_category_color(self):
        if self.category_id and self.category:
            return self.category.color
        return self.category_color_snapshot or '#F59E0B'

    @property
    def active_tags(self):
        return self.tags.filter(is_deleted=False)

    @property
    def excerpt(self):
        text = " ".join((self.content or "").split())
        if len(text) <= 180:
            return text
        return text[:177] + "..."


class NoteRevision(TimeStampedModel, UserScopedModel):
    """
    Immutable historical revision snapshot recorded when Note title or content changes.
    """

    note = models.ForeignKey(
        Note,
        on_delete=models.CASCADE,
        related_name='revisions',
    )
    revision_number = models.PositiveIntegerField()
    title_snapshot = models.CharField(max_length=255)
    content_snapshot = models.TextField()
    category_name_snapshot = models.CharField(max_length=100, blank=True, default='')
    change_summary = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        ordering = ['-revision_number']
        unique_together = ('note', 'revision_number')
        indexes = [
            models.Index(fields=['user', 'note', '-revision_number']),
        ]

    def __str__(self):
        return f"v{self.revision_number} - {self.title_snapshot}"

    def clean(self):
        super().clean()
        if self.note_id and self.note.user_id != self.user_id:
            raise ValidationError({'note': _("Revision note must belong to the same user.")})
