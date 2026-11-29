from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.common.models import TimeStampedModel, UserScopedModel


class DashboardLayout(TimeStampedModel, UserScopedModel):
    """
    Stores per-user dashboard widget visibility, ordering, and grid span widths (6 or 12).
    Never caches or duplicates domain metrics.
    """

    layout_config = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user'],
                name='uniq_dashboard_layout_per_user',
            ),
        ]
        verbose_name = _('dashboard layout')
        verbose_name_plural = _('dashboard layouts')

    def __str__(self):
        return f"DashboardLayout({self.user_id})"

    def clean(self):
        super().clean()
        if not isinstance(self.layout_config, dict):
            raise ValidationError({'layout_config': _("Layout configuration must be a JSON object.")})
