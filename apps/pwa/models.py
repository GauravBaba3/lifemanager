from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.common.models import TimeStampedModel, UserScopedModel


class OfflineSyncReceipt(TimeStampedModel, UserScopedModel):
    """
    Idempotent server-side receipt for processed offline client mutations.
    Stores UUIDv4 correlation ID, action status, target record reference, and 30-day TTL
    without duplicating private prose payloads.
    """

    ACTION_CHOICES = [
        ('NOTE_CREATE', _('Create Note')),
        ('JOURNAL_CREATE', _('Create Journal Entry')),
        ('TASK_COMPLETE', _('Complete Task')),
    ]

    STATUS_CHOICES = [
        ('APPLIED', _('Applied')),
        ('CONFLICT', _('Conflict')),
    ]

    client_mutation_id = models.UUIDField(db_index=True)
    action_type = models.CharField(max_length=32, choices=ACTION_CHOICES)
    target_id = models.UUIDField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='APPLIED')
    detail_message = models.CharField(max_length=255, blank=True, default='')
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'client_mutation_id'],
                name='uniq_pwa_sync_user_mutation_id',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'expires_at']),
        ]
        verbose_name = _('offline sync receipt')
        verbose_name_plural = _('offline sync receipts')

    def __str__(self):
        return f"{self.action_type}:{self.client_mutation_id} ({self.status})"
