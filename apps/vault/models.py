import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.common.models import SoftDeletableModel, TimeStampedModel, UserScopedModel

from .validators import (
    BLOCKED_EXTENSIONS,
    FILE_FORMAT_SPECS,
    PREVIEWABLE_EXTENSIONS,
    get_max_file_size_bytes,
    sanitize_filename,
)


class DocumentFolder(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """Hierarchical user-owned folder storing normalized paths without duplicating file bytes."""

    parent = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='subfolders',
    )
    name = models.CharField(max_length=150)
    full_path = models.TextField(db_index=True)
    parent_path_snapshot = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['name']
        indexes = [
            models.Index(fields=['user', 'parent', 'is_deleted']),
            models.Index(fields=['user', 'is_deleted', 'full_path']),
        ]
        constraints = [
            models.UniqueConstraint(
                Lower('name'),
                'user',
                'parent',
                condition=Q(is_deleted=False, parent__isnull=False),
                name='vault_uniq_active_subfolder_ci',
            ),
            models.UniqueConstraint(
                Lower('name'),
                'user',
                condition=Q(is_deleted=False, parent__isnull=True),
                name='vault_uniq_active_rootfolder_ci',
            ),
        ]

    def __str__(self):
        return self.full_path or f"/{self.name}"

    @staticmethod
    def build_full_path(name, parent=None):
        clean_name = (name or '').strip()
        if parent and parent.full_path:
            return f"{parent.full_path.rstrip('/')}/{clean_name}"
        return f"/{clean_name}"

    def compute_depth(self):
        depth = 1
        seen = {self.pk} if self.pk else set()
        curr = self.parent
        while curr is not None:
            if curr.pk in seen:
                raise ValidationError({'parent': _("Circular folder hierarchy is not allowed.")})
            seen.add(curr.pk)
            depth += 1
            curr = curr.parent
        return depth

    def clean(self):
        super().clean()
        clean_name = (self.name or '').strip()
        if not clean_name or clean_name in ('.', '..') or any(ch in clean_name for ch in ('/', '\\', '\x00')):
            raise ValidationError({'name': _("Folder name cannot be empty or contain slashes.")})
        self.name = clean_name

        if self.parent_id:
            if self.pk and self.parent_id == self.pk:
                raise ValidationError({'parent': _("A folder cannot be moved inside itself.")})
            if self.parent.is_deleted and not self.is_deleted:
                raise ValidationError({'parent': _("Target parent folder is in the Recycle Bin.")})

        max_depth = int(getattr(settings, 'VAULT_MAX_FOLDER_DEPTH', 25))
        if self.compute_depth() > max_depth:
            raise ValidationError({'parent': _("Maximum folder nesting depth reached.")})

        self.full_path = self.build_full_path(self.name, self.parent)

        if not self.is_deleted and self.user_id:
            dup_qs = DocumentFolder.all_objects.filter(
                user_id=self.user_id,
                is_deleted=False,
                parent_id=self.parent_id,
                name__iexact=self.name,
            )
            if self.pk:
                dup_qs = dup_qs.exclude(pk=self.pk)
            if dup_qs.exists():
                raise ValidationError({'name': _("A folder with this name already exists at this location.")})

    def get_ancestors(self):
        """Return active ancestor chain ordered from root down to self."""
        chain = []
        seen = set()
        curr = self
        while curr is not None and curr.pk not in seen:
            seen.add(curr.pk)
            chain.append(curr)
            curr = curr.parent
        chain.reverse()
        return chain

    def restore_from_recycle_bin(self, bin_item, user):
        from .services import VaultService
        return VaultService.restore_folder_from_recycle_bin(user, bin_item)

    def purge_from_recycle_bin(self, bin_item, user):
        from .services import VaultService
        return VaultService.permanently_delete_folder(user, self, bin_item=bin_item)


class DocumentFile(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """Metadata-only document record backed by authenticated Cloudinary assets."""

    RESOURCE_TYPE_CHOICES = [
        ('image', _('Image')),
        ('video', _('Video / Audio')),
        ('raw', _('Raw Document')),
    ]

    folder = models.ForeignKey(
        DocumentFolder,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='files',
    )
    folder_path_snapshot = models.TextField(blank=True, default='')
    original_filename = models.CharField(max_length=255)
    display_name = models.CharField(max_length=255, db_index=True)
    file_extension = models.CharField(max_length=20, db_index=True)
    mime_type = models.CharField(max_length=120, db_index=True)
    file_size_bytes = models.BigIntegerField()

    cloudinary_asset_id = models.CharField(max_length=128, unique=True, null=True, blank=True)
    cloudinary_public_id = models.CharField(max_length=255, unique=True)
    cloudinary_resource_type = models.CharField(max_length=16, choices=RESOURCE_TYPE_CHOICES, db_index=True)
    cloudinary_delivery_type = models.CharField(max_length=20, default='authenticated')
    cloudinary_format = models.CharField(max_length=20, blank=True, default='')
    cloudinary_version = models.CharField(max_length=32, blank=True, default='')

    is_favorite = models.BooleanField(default=False, db_index=True)
    last_opened_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'folder', 'is_deleted']),
            models.Index(fields=['user', 'is_deleted', 'file_extension']),
            models.Index(fields=['user', 'is_deleted', 'is_favorite']),
        ]

    def __str__(self):
        return self.display_name or self.original_filename

    @property
    def is_image(self):
        return self.file_extension.lower() in {'jpg', 'jpeg', 'png', 'webp', 'gif'}

    @property
    def is_pdf(self):
        return self.file_extension.lower() == 'pdf'

    @property
    def is_previewable(self):
        return self.file_extension.lower() in PREVIEWABLE_EXTENSIONS

    @property
    def is_download_only(self):
        return not self.is_previewable

    @property
    def type_category(self):
        spec = FILE_FORMAT_SPECS.get(self.file_extension.lower())
        return spec.category if spec else 'document'

    @property
    def human_size(self):
        size = float(self.file_size_bytes or 0)
        for unit in ('B', 'KB', 'MB', 'GB'):
            if size < 1024.0 or unit == 'GB':
                if unit == 'B':
                    return f"{int(size)} B"
                return f"{size:.1f} {unit}"
            size /= 1024.0
        return f"{int(self.file_size_bytes or 0)} B"

    @property
    def folder_display_path(self):
        if self.folder and not self.folder.is_deleted:
            return self.folder.full_path
        return self.folder_path_snapshot or '/'

    def clean(self):
        super().clean()
        if not self.display_name or not str(self.display_name).strip():
            raise ValidationError({'display_name': _("Display name is required.")})
        self.display_name = sanitize_filename(self.display_name)
        self.original_filename = sanitize_filename(self.original_filename or self.display_name)
        ext = (self.file_extension or '').lower().lstrip('.')
        if ext in BLOCKED_EXTENSIONS or ext not in FILE_FORMAT_SPECS:
            raise ValidationError({'file_extension': _("Unsupported file extension.")})
        self.file_extension = ext

        max_bytes = get_max_file_size_bytes()
        if not self.file_size_bytes or self.file_size_bytes < 1 or self.file_size_bytes > max_bytes:
            raise ValidationError({'file_size_bytes': _("Invalid document size.")})

        if self.cloudinary_delivery_type != 'authenticated':
            raise ValidationError({'cloudinary_delivery_type': _("All vault files must use authenticated delivery.")})
        if not self.cloudinary_public_id or not str(self.cloudinary_public_id).strip():
            raise ValidationError({'cloudinary_public_id': _("Cloudinary public ID is required.")})

        if self.folder_id and self.folder.is_deleted and not self.is_deleted:
            raise ValidationError({'folder': _("Target folder is in the Recycle Bin.")})

    def restore_from_recycle_bin(self, bin_item, user):
        from .services import VaultService
        return VaultService.restore_document_from_recycle_bin(user, bin_item)

    def purge_from_recycle_bin(self, bin_item, user):
        from .services import VaultService
        return VaultService.permanently_delete_document(user, self, bin_item=bin_item)


class VaultStorageCache(models.Model):
    """Per-user cached storage telemetry updated atomically on vault mutations."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='vault_storage_cache',
    )
    total_bytes_used = models.BigIntegerField(default=0)
    total_active_files = models.PositiveIntegerField(default=0)
    total_active_folders = models.PositiveIntegerField(default=0)
    trashed_bytes_used = models.BigIntegerField(default=0)
    trashed_files_count = models.PositiveIntegerField(default=0)
    last_calculated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = _('vault storage cache')
        verbose_name_plural = _('vault storage caches')

    def __str__(self):
        return f"VaultStorageCache({self.user_id}: {self.total_bytes_used}B / {self.total_active_files} files)"

    @property
    def human_bytes_used(self):
        size = float(self.total_bytes_used or 0)
        for unit in ('B', 'KB', 'MB', 'GB'):
            if size < 1024.0 or unit == 'GB':
                return f"{int(size)} B" if unit == 'B' else f"{size:.1f} {unit}"
            size /= 1024.0
        return "0 B"

    @property
    def human_trashed_bytes(self):
        size = float(self.trashed_bytes_used or 0)
        for unit in ('B', 'KB', 'MB', 'GB'):
            if size < 1024.0 or unit == 'GB':
                return f"{int(size)} B" if unit == 'B' else f"{size:.1f} {unit}"
            size /= 1024.0
        return "0 B"


class CloudinaryDeletionQueue(TimeStampedModel, UserScopedModel):
    """Durable operational queue ensuring failed remote Cloudinary deletes are never lost."""

    STATUS_CHOICES = [
        ('PENDING', _('Pending Retry')),
        ('COMPLETED', _('Completed')),
        ('FAILED', _('Failed (Max Retries)')),
    ]

    document_record_id = models.UUIDField(null=True, blank=True, db_index=True)
    cloudinary_asset_id = models.CharField(max_length=128, blank=True, default='')
    cloudinary_public_id = models.CharField(max_length=255, db_index=True)
    cloudinary_resource_type = models.CharField(max_length=16, choices=DocumentFile.RESOURCE_TYPE_CHOICES)
    cloudinary_delivery_type = models.CharField(max_length=20, default='authenticated')
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='PENDING', db_index=True)
    retry_count = models.PositiveSmallIntegerField(default=0)
    max_retries = models.PositiveSmallIntegerField(default=5)
    next_retry_at = models.DateTimeField(default=timezone.now, db_index=True)
    last_attempted_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['next_retry_at', '-created_at']
        indexes = [
            models.Index(fields=['status', 'next_retry_at']),
            models.Index(fields=['user', 'status']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['cloudinary_public_id'],
                condition=Q(status='PENDING'),
                name='vault_uniq_pending_cloudinary_delete',
            ),
        ]

    def __str__(self):
        return f"CloudDelete[{self.status}] {self.cloudinary_resource_type} ({self.retry_count}/{self.max_retries})"
