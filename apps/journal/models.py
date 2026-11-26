from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.common.models import SoftDeletableModel, TimeStampedModel, UserScopedModel


class JournalEntry(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Standalone Daily Journal entry associated with a calendar date.
    Multiple entries per date are intentionally permitted.
    Preserves creation & modification timestamps and structured personal reflection sections.
    """

    SECTION_DEFS = [
        ('thoughts', _('Thoughts')),
        ('experiences', _('Experiences')),
        ('achievements', _('Achievements')),
        ('mistakes', _('Mistakes')),
        ('reflections', _('Personal Reflections')),
    ]

    date = models.DateField(db_index=True)
    title = models.CharField(
        max_length=255,
        blank=True,
        default='',
        help_text=_("Optional entry heading (e.g. Morning Check-in, Evening Reflection)."),
    )
    thoughts = models.TextField(blank=True, default='')
    experiences = models.TextField(blank=True, default='')
    achievements = models.TextField(blank=True, default='')
    mistakes = models.TextField(blank=True, default='')
    reflections = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-date', '-created_at']
        indexes = [
            models.Index(fields=['user', 'is_deleted', '-date', '-created_at']),
        ]
        verbose_name = _('journal entry')
        verbose_name_plural = _('journal entries')

    def __str__(self):
        return self.display_label

    def clean(self):
        super().clean()
        if self.title:
            self.title = self.title.strip()
        for field_name, _label in self.SECTION_DEFS:
            val = getattr(self, field_name, '') or ''
            setattr(self, field_name, val.strip())

        if not any(getattr(self, field_name) for field_name, _label in self.SECTION_DEFS):
            raise ValidationError(
                _("Write content in at least one reflection section (Thoughts, Experiences, Achievements, Mistakes, or Reflections).")
            )

    @property
    def display_label(self):
        if self.title:
            return self.title
        return f"Journal Entry — {self.date.strftime('%b %d, %Y')}"

    @property
    def filled_sections(self):
        sections = []
        for field_name, label in self.SECTION_DEFS:
            val = getattr(self, field_name, '')
            if val:
                sections.append({'key': field_name, 'label': label, 'text': val})
        return sections

    @property
    def filled_section_names(self):
        return [str(label) for field_name, label in self.SECTION_DEFS if getattr(self, field_name, '')]
