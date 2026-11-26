import uuid
from django.db import models
from django.conf import settings
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from .managers import SoftDeleteManager, SoftDeleteQuerySet, UserScopedManager, UserScopedQuerySet

class TimeStampedModel(models.Model):
    """
    Abstract base model providing UUID primary key and automatic timestamps.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class UserScopedModel(models.Model):
    """
    Abstract base model enforcing explicit ownership to a specific User.
    Includes model-level and save-level cross-user foreign key validation.
    """
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        db_index=True,
        related_name="%(app_label)s_%(class)s_set"
    )

    objects = UserScopedManager()

    class Meta:
        abstract = True

    def clean(self):
        super().clean()
        if not self.user_id:
            raise ValidationError({'user': _("User ownership is required.")})

        # Enforce that referenced relations inheriting UserScopedModel belong to the same user
        for field in self._meta.fields:
            if field.is_relation and field.related_model and issubclass(field.related_model, UserScopedModel):
                val_id = getattr(self, field.attname, None)
                if val_id is not None:
                    related_obj = getattr(self, field.name, None)
                    if related_obj and hasattr(related_obj, 'user_id') and related_obj.user_id != self.user_id:
                        raise ValidationError({
                            field.name: _("Referenced %(model_name)s belongs to a different account.") % {
                                'model_name': field.related_model._meta.verbose_name
                            }
                        })

    def save(self, *args, **kwargs):
        """
        Enforce tenant isolation and cross-user relational integrity on ALL write paths.
        """
        self.clean()
        super().save(*args, **kwargs)


class SoftDeletableModel(models.Model):
    """
    Abstract base model providing soft delete functionality with custom managers.
    Guarantees consistency with RecycleBinItem registration and audit logging.
    """
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    objects = SoftDeleteManager()
    all_objects = models.Manager()

    class Meta:
        abstract = True

    def _raw_soft_delete(self):
        """Low-level database flag update for soft delete."""
        self.is_deleted = True
        self.deleted_at = timezone.now()
        self.save(update_fields=['is_deleted', 'deleted_at'])

    def soft_delete(self, user=None, module_name=None, record_title=None):
        """
        Public soft delete method: routes through RecycleBinService to guarantee
        RecycleBinItem registration, retention calculation, and audit trail logging.
        """
        from .services import RecycleBinService
        target_user = user or getattr(self, 'user', None)
        target_module = module_name or self._meta.app_label
        return RecycleBinService.soft_delete(
            instance=self,
            user=target_user,
            module_name=target_module,
            record_title=record_title
        )

    def delete(self, using=None, keep_parents=False):
        """
        Override default delete() to prevent accidental hard deletion.
        Routes through RecycleBinService soft_delete() if user is present.
        """
        if hasattr(self, 'user') and self.user_id:
            return self.soft_delete()
        return super().delete(using=using, keep_parents=keep_parents)

    def restore(self):
        """Restore this soft-deleted instance."""
        self.is_deleted = False
        self.deleted_at = None
        self.save(update_fields=['is_deleted', 'deleted_at'])

    def hard_delete(self):
        """Permanently delete this instance from the database."""
        super().delete()


class ModuleRetentionPolicy(TimeStampedModel, UserScopedModel):
    """
    User-configurable retention policy overriding global default for a specific module.
    """
    MODULE_CHOICES = [
        ('routines', _('Daily Routines & Activities')),
        ('tasks', _('Tasks & Subtasks')),
        ('habits', _('Habits')),
        ('goals', _('Goals')),
        ('time_tracking', _('Time Tracking & Entries')),
        ('notes', _('Notes')),
        ('journal', _('Daily Journal')),
        ('finance', _('Personal Finance')),
        ('study', _('Study Management')),
        ('ideas', _('Ideas Management')),
        ('events', _('Events & Reminders')),
        ('vault', _('Private Document Vault')),
    ]

    module_name = models.CharField(max_length=50, choices=MODULE_CHOICES, db_index=True)
    retention_days = models.PositiveIntegerField(
        help_text=_("Number of days before soft-deleted items in this module are permanently purged.")
    )

    class Meta:
        unique_together = ('user', 'module_name')
        verbose_name = _('module retention policy')
        verbose_name_plural = _('module retention policies')

    def __str__(self):
        return f"{self.user.email} - {self.get_module_name_display()}: {self.retention_days} days"


class RecycleBinItem(models.Model):
    """
    Tracks deleted records for the Recycle Bin with expiration date.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, db_index=True)
    module_name = models.CharField(max_length=50, db_index=True)
    model_name = models.CharField(max_length=100) # e.g., 'apps.notes.models.Note'
    record_id = models.UUIDField(db_index=True)
    record_title = models.CharField(max_length=255)
    parent_id = models.UUIDField(null=True, blank=True)
    original_path = models.TextField(blank=True)
    deleted_at = models.DateTimeField(auto_now_add=True, db_index=True)
    purge_due_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ['-deleted_at']
        indexes = [
            models.Index(fields=['user', 'module_name']),
            models.Index(fields=['purge_due_at']),
        ]

    def __str__(self):
        return f"[{self.module_name.upper()}] {self.record_title} (Deleted: {self.deleted_at.strftime('%Y-%m-%d')})"

    @property
    def is_purge_due(self):
        return timezone.now() >= self.purge_due_at

    @property
    def days_remaining(self):
        delta = self.purge_due_at - timezone.now()
        return max(0, delta.days)


class ActivityLog(models.Model):
    """
    Immutable application activity log tracking record lifecycle changes.
    Append-only for normal users.
    """
    ACTION_CHOICES = [
        ('CREATE', _('Created')),
        ('UPDATE', _('Updated')),
        ('DELETE', _('Deleted')),
        ('RESTORE', _('Restored')),
        ('STATUS_CHANGE', _('Status Changed')),
        ('PRIORITY_CHANGE', _('Priority Changed')),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, db_index=True)
    action = models.CharField(max_length=25, choices=ACTION_CHOICES, db_index=True)
    module_name = models.CharField(max_length=50, db_index=True)
    record_id = models.UUIDField(db_index=True)
    record_title = models.CharField(max_length=255)
    changes = models.JSONField(default=dict, blank=True)
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-timestamp', '-id']
        indexes = [
            models.Index(fields=['user', 'module_name']),
            models.Index(fields=['user', 'action']),
            models.Index(fields=['timestamp']),
        ]

    def __str__(self):
        return f"{self.user.email} - {self.action} on {self.module_name}: {self.record_title} at {self.timestamp}"


class Tag(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Reusable user-scoped color-coded tag for categorization.
    Supports hierarchical parent tags, Many-to-Many tag associations, and soft deletion.
    """
    name = models.CharField(max_length=50)
    color = models.CharField(max_length=7, default='#4F46E5')
    parent = models.ForeignKey(
        'self',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='subtags'
    )
    related_tags = models.ManyToManyField(
        'self',
        blank=True,
        symmetrical=False,
        related_name='linked_tags'
    )

    class Meta:
        unique_together = ('user', 'name')
        ordering = ['name']

    def __str__(self):
        return self.name
