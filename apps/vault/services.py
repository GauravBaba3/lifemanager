"""Business logic for Vault folders, authenticated Cloudinary uploads, signed URLs, and deletion retries."""

import logging
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.common.models import RecycleBinItem
from apps.common.services import ActivityLogger, RecycleBinService
from config.logging_utils import redact_secrets

from .cloudinary_client import (
    CloudinaryConfigError,
    CloudinaryOperationError,
    configure_cloudinary,
    destroy_authenticated_asset,
    generate_opaque_public_id,
    generate_signed_delivery_url,
    upload_authenticated_asset,
)
from .models import CloudinaryDeletionQueue, DocumentFile, DocumentFolder, VaultStorageCache
from .validators import validate_uploaded_document

logger = logging.getLogger(__name__)


class VaultRestoreConflictError(Exception):
    """Raised when restoring a folder or file requires explicit conflict resolution."""

    def __init__(
        self,
        reason,
        message,
        record_title='',
        original_path='',
        parent_bin=None,
        conflicting_folder=None,
        via_parent=False,
    ):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.record_title = record_title
        self.original_path = original_path
        self.parent_bin = parent_bin
        self.conflicting_folder = conflicting_folder
        self.via_parent = via_parent


class VaultService:
    """Coordinated service layer for user-scoped folders, documents, quota cache, and remote cleanup."""

    @staticmethod
    def _assert_user_owner(obj, user, message="Access denied for another user's vault record."):
        if not user or not user.is_authenticated or obj.user_id != user.pk:
            raise PermissionError(message)

    @classmethod
    def get_storage_cache(cls, user):
        cache, created = VaultStorageCache.objects.get_or_create(user=user)
        if created:
            return cls.recalculate_storage_usage(user)
        return cache

    @classmethod
    def compute_authoritative_usage(cls, user):
        file_active = DocumentFile.all_objects.filter(user=user, is_deleted=False).aggregate(
            total_bytes=Sum('file_size_bytes'),
            total_count=Count('id'),
        )
        file_trashed = DocumentFile.all_objects.filter(user=user, is_deleted=True).aggregate(
            total_bytes=Sum('file_size_bytes'),
            total_count=Count('id'),
        )
        active_folders = DocumentFolder.all_objects.filter(user=user, is_deleted=False).count()
        return {
            'total_bytes_used': int(file_active['total_bytes'] or 0),
            'total_active_files': int(file_active['total_count'] or 0),
            'total_active_folders': int(active_folders or 0),
            'trashed_bytes_used': int(file_trashed['total_bytes'] or 0),
            'trashed_files_count': int(file_trashed['total_count'] or 0),
        }

    @classmethod
    @transaction.atomic
    def recalculate_storage_usage(cls, user):
        stats = cls.compute_authoritative_usage(user)
        cache, _ = VaultStorageCache.objects.select_for_update().get_or_create(user=user)
        cache.total_bytes_used = stats['total_bytes_used']
        cache.total_active_files = stats['total_active_files']
        cache.total_active_folders = stats['total_active_folders']
        cache.trashed_bytes_used = stats['trashed_bytes_used']
        cache.trashed_files_count = stats['trashed_files_count']
        cache.last_calculated_at = timezone.now()
        cache.save()
        return cache

    # --------------------------------------------------------------------------
    # Folder Operations
    # --------------------------------------------------------------------------

    @classmethod
    def _collect_descendant_ids(cls, folder, include_deleted=False):
        mgr = DocumentFolder.all_objects if include_deleted else DocumentFolder.objects
        filters = {'user_id': folder.user_id}
        if not include_deleted:
            filters['is_deleted'] = False
        all_folders = list(mgr.filter(**filters).values('id', 'parent_id'))
        children_map = {}
        for row in all_folders:
            children_map.setdefault(row['parent_id'], []).append(row['id'])

        descendants = []
        queue = list(children_map.get(folder.pk, []))
        seen = {folder.pk}
        while queue:
            cid = queue.pop(0)
            if cid in seen:
                continue
            seen.add(cid)
            descendants.append(cid)
            queue.extend(children_map.get(cid, []))
        return descendants

    @classmethod
    def _max_subtree_depth_offset(cls, folder):
        all_folders = list(
            DocumentFolder.objects.filter(user_id=folder.user_id, is_deleted=False).values('id', 'parent_id')
        )
        children_map = {}
        for row in all_folders:
            children_map.setdefault(row['parent_id'], []).append(row['id'])

        max_offset = 0
        stack = [(folder.pk, 0)]
        seen = set()
        while stack:
            nid, offset = stack.pop()
            if nid in seen:
                continue
            seen.add(nid)
            max_offset = max(max_offset, offset)
            for child_id in children_map.get(nid, []):
                stack.append((child_id, offset + 1))
        return max_offset

    @classmethod
    def _cascade_folder_paths(cls, root_folder):
        """Recompute full_path across active descendants and update child file folder snapshots."""
        folders_by_parent = {}
        user_folders = list(DocumentFolder.all_objects.filter(user_id=root_folder.user_id))
        for f in user_folders:
            folders_by_parent.setdefault(f.parent_id, []).append(f)

        queue = [root_folder]
        seen = {root_folder.pk}
        while queue:
            curr = queue.pop(0)
            if not curr.is_deleted:
                DocumentFile.all_objects.filter(user_id=curr.user_id, folder=curr).update(
                    folder_path_snapshot=curr.full_path
                )
            for child in folders_by_parent.get(curr.pk, []):
                if child.pk in seen:
                    continue
                seen.add(child.pk)
                if not child.is_deleted:
                    new_path = DocumentFolder.build_full_path(child.name, curr)
                    if child.full_path != new_path:
                        child.full_path = new_path
                        DocumentFolder.all_objects.filter(pk=child.pk).update(
                            full_path=new_path,
                            parent_path_snapshot=curr.full_path,
                            updated_at=timezone.now(),
                        )
                    queue.append(child)

    @classmethod
    @transaction.atomic
    def create_folder(cls, user, name, parent=None):
        list(DocumentFolder.all_objects.select_for_update().filter(user=user))
        if parent is not None:
            cls._assert_user_owner(parent, user, "Cannot create folder inside another user's folder.")
            if parent.is_deleted:
                raise ValidationError({'parent': _("Cannot create a subfolder inside a deleted folder.")})

        folder = DocumentFolder(
            user=user,
            parent=parent,
            name=(name or '').strip(),
            parent_path_snapshot=parent.full_path if parent else '/',
        )
        folder.save()
        cls.recalculate_storage_usage(user)
        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='vault',
            record_id=folder.pk,
            record_title=folder.name,
            changes={'entity': 'folder'},
        )
        return folder

    @classmethod
    @transaction.atomic
    def rename_folder(cls, user, folder, new_name):
        cls._assert_user_owner(folder, user, "Cannot rename another user's folder.")
        list(DocumentFolder.all_objects.select_for_update().filter(user=user))
        folder.refresh_from_db()
        if folder.is_deleted:
            raise ValidationError(_("Cannot rename a folder that is in the Recycle Bin."))

        folder.name = (new_name or '').strip()
        folder.save()
        cls._cascade_folder_paths(folder)
        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='vault',
            record_id=folder.pk,
            record_title=folder.name,
            changes={'entity': 'folder', 'renamed': True},
        )
        return folder

    @classmethod
    @transaction.atomic
    def move_folder(cls, user, folder, new_parent=None):
        cls._assert_user_owner(folder, user, "Cannot move another user's folder.")
        list(DocumentFolder.all_objects.select_for_update().filter(user=user))
        folder.refresh_from_db()
        if folder.is_deleted:
            raise ValidationError(_("Cannot move a folder that is in the Recycle Bin."))

        if new_parent is not None:
            cls._assert_user_owner(new_parent, user, "Cannot move folder into another user's folder.")
            new_parent.refresh_from_db()
            if new_parent.is_deleted:
                raise ValidationError({'parent': _("Cannot move a folder into a deleted folder.")})
            if new_parent.pk == folder.pk:
                raise ValidationError({'parent': _("A folder cannot be moved inside itself.")})
            descendant_ids = set(cls._collect_descendant_ids(folder, include_deleted=True))
            if new_parent.pk in descendant_ids:
                raise ValidationError({'parent': _("A folder cannot be moved inside one of its descendants.")})

            max_depth = int(getattr(settings, 'VAULT_MAX_FOLDER_DEPTH', 25))
            subtree_total_depth = new_parent.compute_depth() + 1 + cls._max_subtree_depth_offset(folder)
            if subtree_total_depth > max_depth:
                raise ValidationError({'parent': _("Move exceeds maximum allowed folder nesting depth.")})

        if folder.parent_id == (new_parent.pk if new_parent else None):
            return folder

        folder.parent = new_parent
        folder.parent_path_snapshot = new_parent.full_path if new_parent else '/'
        folder.save()
        cls._cascade_folder_paths(folder)
        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='vault',
            record_id=folder.pk,
            record_title=folder.name,
            changes={'entity': 'folder', 'moved': True},
        )
        return folder

    @classmethod
    @transaction.atomic
    def soft_delete_folder(cls, user, folder):
        cls._assert_user_owner(folder, user, "Cannot delete another user's folder.")
        list(DocumentFolder.all_objects.select_for_update().filter(user=user))
        folder.refresh_from_db()
        if folder.is_deleted:
            return

        descendant_ids = cls._collect_descendant_ids(folder, include_deleted=False)
        target_folder_ids = [folder.pk] + descendant_ids

        # Soft-delete files inside this subtree first (preserving remote Cloudinary assets & snapshots)
        child_files = list(
            DocumentFile.objects.filter(user=user, folder_id__in=target_folder_ids, is_deleted=False).select_related('folder')
        )
        for doc in child_files:
            snap = doc.folder.full_path if doc.folder else '/'
            doc.folder_path_snapshot = snap
            doc.save(update_fields=['folder_path_snapshot', 'updated_at'])
            RecycleBinService.soft_delete(
                doc,
                user=user,
                module_name='vault',
                record_title=doc.display_name,
                parent_id=doc.folder_id,
                original_path=snap,
            )

        # Soft-delete subfolders bottom-up, then root of subtree
        subfolders_map = {
            f.pk: f for f in DocumentFolder.objects.filter(user=user, pk__in=target_folder_ids).select_related('parent')
        }
        ordered = sorted(subfolders_map.values(), key=lambda f: f.full_path.count('/'), reverse=True)
        for sub in ordered:
            sub.parent_path_snapshot = sub.parent.full_path if sub.parent else '/'
            sub.save(update_fields=['parent_path_snapshot', 'updated_at'])
            RecycleBinService.soft_delete(
                sub,
                user=user,
                module_name='vault',
                record_title=sub.name,
                parent_id=sub.parent_id,
                original_path=sub.full_path,
            )

        cls.recalculate_storage_usage(user)

    @classmethod
    def _resolve_unique_folder_name(cls, user, parent_id, base_name):
        if not DocumentFolder.objects.filter(
            user=user, parent_id=parent_id, name__iexact=base_name, is_deleted=False
        ).exists():
            return base_name
        candidate = f"{base_name} (Restored)"
        idx = 2
        while DocumentFolder.objects.filter(
            user=user, parent_id=parent_id, name__iexact=candidate, is_deleted=False
        ).exists():
            candidate = f"{base_name} (Restored {idx})"
            idx += 1
        return candidate[:150]

    @classmethod
    @transaction.atomic
    def restore_folder(
        cls,
        user,
        folder,
        bin_item=None,
        conflict_resolution='error',
        promote_to_root=False,
        restore_parent=False,
    ):
        cls._assert_user_owner(folder, user, "Cannot restore another user's folder.")
        list(DocumentFolder.all_objects.select_for_update().filter(user=user))
        folder.refresh_from_db()

        if not folder.is_deleted:
            if bin_item:
                bin_item.delete()
            return folder

        target_parent = folder.parent
        if folder.parent_id:
            active_parent = DocumentFolder.objects.filter(user=user, pk=folder.parent_id, is_deleted=False).first()
            if active_parent:
                target_parent = active_parent
            else:
                parent_bin = RecycleBinItem.objects.filter(user=user, record_id=folder.parent_id).first()
                deleted_parent = DocumentFolder.all_objects.filter(user=user, pk=folder.parent_id, is_deleted=True).first()
                if restore_parent and deleted_parent:
                    try:
                        target_parent = cls.restore_folder(
                            user,
                            deleted_parent,
                            bin_item=parent_bin,
                            conflict_resolution=conflict_resolution or 'error',
                            promote_to_root=promote_to_root,
                            restore_parent=True,
                        )
                    except VaultRestoreConflictError as nested_exc:
                        nested_exc.via_parent = True
                        raise nested_exc
                elif promote_to_root:
                    target_parent = None
                elif deleted_parent or parent_bin:
                    raise VaultRestoreConflictError(
                        reason='parent_in_recycle_bin',
                        message=_("Parent folder '%(name)s' is also in the Recycle Bin.") % {
                            'name': deleted_parent.name if deleted_parent else parent_bin.record_title
                        },
                        record_title=folder.name,
                        original_path=bin_item.original_path if bin_item else folder.full_path,
                        parent_bin=parent_bin,
                    )
                else:
                    raise VaultRestoreConflictError(
                        reason='parent_purged',
                        message=_("Original parent folder was permanently deleted."),
                        record_title=folder.name,
                        original_path=bin_item.original_path if bin_item else folder.full_path,
                    )

        target_parent_id = target_parent.pk if target_parent else None
        collision = (
            DocumentFolder.objects.filter(
                user=user,
                parent_id=target_parent_id,
                name__iexact=folder.name,
                is_deleted=False,
            )
            .exclude(pk=folder.pk)
            .first()
        )
        if collision:
            if conflict_resolution == 'rename':
                folder.name = cls._resolve_unique_folder_name(user, target_parent_id, folder.name)
            else:
                raise VaultRestoreConflictError(
                    reason='name_conflict',
                    message=_("An active folder named '%(name)s' already exists at this location.") % {'name': folder.name},
                    record_title=folder.name,
                    original_path=bin_item.original_path if bin_item else folder.full_path,
                    conflicting_folder=collision,
                )

        folder.parent = target_parent
        folder.is_deleted = False
        folder.deleted_at = None
        folder.full_path = DocumentFolder.build_full_path(folder.name, target_parent)
        folder.parent_path_snapshot = target_parent.full_path if target_parent else '/'
        folder.save()
        if bin_item:
            bin_item.delete()
        else:
            RecycleBinItem.objects.filter(user=user, record_id=folder.pk).delete()

        ActivityLogger.log(
            user=user,
            action='RESTORE',
            module_name='vault',
            record_id=folder.pk,
            record_title=folder.name,
            changes={'entity': 'folder'},
        )

        # Restore soft-deleted child folders and non-purge-queued files in subtree
        cls._restore_folder_descendants(user, folder)
        cls._cascade_folder_paths(folder)
        cls.recalculate_storage_usage(user)
        return folder

    @classmethod
    def _restore_folder_descendants(cls, user, parent_folder):
        pending_delete_doc_ids = set(
            CloudinaryDeletionQueue.objects.filter(
                user=user, status__in=['PENDING', 'FAILED'], document_record_id__isnull=False
            ).values_list('document_record_id', flat=True)
        )

        # Restore child files directly attached to parent_folder
        deleted_files = list(
            DocumentFile.all_objects.filter(user=user, folder=parent_folder, is_deleted=True)
        )
        for doc in deleted_files:
            if doc.pk in pending_delete_doc_ids:
                continue
            doc.is_deleted = False
            doc.deleted_at = None
            doc.folder_path_snapshot = parent_folder.full_path
            doc.save(update_fields=['is_deleted', 'deleted_at', 'folder_path_snapshot', 'updated_at'])
            RecycleBinItem.objects.filter(user=user, record_id=doc.pk).delete()
            ActivityLogger.log(
                user=user,
                action='RESTORE',
                module_name='vault',
                record_id=doc.pk,
                record_title=doc.display_name,
                changes={'entity': 'file', 'restored_with_parent': True},
            )

        deleted_children = list(
            DocumentFolder.all_objects.filter(user=user, parent=parent_folder, is_deleted=True)
        )
        for child in deleted_children:
            child.name = cls._resolve_unique_folder_name(user, parent_folder.pk, child.name)
            child.is_deleted = False
            child.deleted_at = None
            child.full_path = DocumentFolder.build_full_path(child.name, parent_folder)
            child.parent_path_snapshot = parent_folder.full_path
            child.save()
            RecycleBinItem.objects.filter(user=user, record_id=child.pk).delete()
            ActivityLogger.log(
                user=user,
                action='RESTORE',
                module_name='vault',
                record_id=child.pk,
                record_title=child.name,
                changes={'entity': 'folder', 'restored_with_parent': True},
            )
            cls._restore_folder_descendants(user, child)

    @classmethod
    def restore_folder_from_recycle_bin(cls, user, bin_item, **opts):
        folder = DocumentFolder.all_objects.filter(pk=bin_item.record_id, user=user).first()
        if not folder:
            bin_item.delete()
            return None
        return cls.restore_folder(user, folder, bin_item=bin_item, **opts)

    @classmethod
    @transaction.atomic
    def permanently_delete_folder(cls, user, folder, bin_item=None):
        cls._assert_user_owner(folder, user, "Cannot purge another user's folder.")
        descendant_ids = cls._collect_descendant_ids(folder, include_deleted=True)
        subtree_ids = [folder.pk] + descendant_ids

        # Purge any files under the subtree (preserving failed remote deletes in queue)
        files = list(DocumentFile.all_objects.filter(user=user, folder_id__in=subtree_ids))
        for doc in files:
            doc_bin = RecycleBinItem.objects.filter(user=user, record_id=doc.pk).first()
            res = cls.permanently_delete_document(user, doc, bin_item=doc_bin)
            if res.get('queued'):
                # Detach folder cleanly so folder record can purge without losing queued file record
                doc.folder = None
                doc.save(update_fields=['folder', 'updated_at'])

        # Hard-delete subtree folders bottom-up
        sub_objs = list(DocumentFolder.all_objects.filter(user=user, pk__in=subtree_ids))
        ordered = sorted(sub_objs, key=lambda f: (f.full_path or '').count('/'), reverse=True)
        folder_title = folder.name
        folder_pk = folder.pk
        for sub in ordered:
            RecycleBinItem.objects.filter(user=user, record_id=sub.pk).delete()
            sub.hard_delete()

        if bin_item and RecycleBinItem.objects.filter(pk=bin_item.pk).exists():
            bin_item.delete()

        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='vault',
            record_id=folder_pk,
            record_title=folder_title,
            changes={'entity': 'folder', 'permanently_purged': True},
        )
        cls.recalculate_storage_usage(user)

    # --------------------------------------------------------------------------
    # Document Operations & Cloudinary Atomicity
    # --------------------------------------------------------------------------

    @classmethod
    def upload_document(cls, user, uploaded_file, folder=None, display_name=None):
        if not user or not user.is_authenticated:
            raise PermissionError("Authentication is required to upload documents.")

        if folder is not None:
            cls._assert_user_owner(folder, user, "Cannot upload into another user's folder.")
            if folder.is_deleted:
                raise ValidationError({'folder': _("Cannot upload into a deleted folder.")})

        meta = validate_uploaded_document(uploaded_file)
        chosen_display = meta['display_name'] if not display_name else str(display_name).strip()
        if display_name:
            from .validators import sanitize_filename
            chosen_display = sanitize_filename(chosen_display)

        configure_cloudinary()
        public_id = generate_opaque_public_id(meta['file_extension'], meta['resource_type'])
        remote_resp = upload_authenticated_asset(uploaded_file, public_id, meta['resource_type'])
        if hasattr(uploaded_file, 'seek'):
            uploaded_file.seek(0)

        resolved_public_id = (remote_resp or {}).get('public_id') or public_id
        resolved_asset_id = (remote_resp or {}).get('asset_id') or None
        resolved_format = (
            ''
            if meta['resource_type'] == 'raw'
            else ((remote_resp or {}).get('format') or meta['cloudinary_format'])
        )
        resolved_version = str((remote_resp or {}).get('version') or '')

        try:
            with transaction.atomic():
                doc = DocumentFile(
                    user=user,
                    folder=folder,
                    folder_path_snapshot=folder.full_path if folder else '/',
                    original_filename=meta['original_filename'],
                    display_name=chosen_display,
                    file_extension=meta['file_extension'],
                    mime_type=meta['mime_type'],
                    file_size_bytes=meta['file_size_bytes'],
                    cloudinary_asset_id=resolved_asset_id,
                    cloudinary_public_id=resolved_public_id,
                    cloudinary_resource_type=meta['resource_type'],
                    cloudinary_delivery_type='authenticated',
                    cloudinary_format=resolved_format,
                    cloudinary_version=resolved_version,
                )
                doc.save()
                cls.recalculate_storage_usage(user)
                ActivityLogger.log(
                    user=user,
                    action='CREATE',
                    module_name='vault',
                    record_id=doc.pk,
                    record_title=doc.display_name,
                    changes={
                        'entity': 'file',
                        'extension': doc.file_extension,
                        'resource_type': doc.cloudinary_resource_type,
                        'size_bytes': doc.file_size_bytes,
                    },
                )
                return doc
        except Exception as db_exc:
            # DB persistence failed after Cloudinary upload succeeded: clean up or durably queue
            try:
                destroy_authenticated_asset(resolved_public_id, meta['resource_type'], 'authenticated')
            except (CloudinaryOperationError, CloudinaryConfigError) as cleanup_exc:
                logger.error("Vault rollback Cloudinary cleanup failed: %s", redact_secrets(str(cleanup_exc)))
                cls.queue_cloudinary_deletion(
                    user=user,
                    public_id=resolved_public_id,
                    resource_type=meta['resource_type'],
                    delivery_type='authenticated',
                    asset_id=resolved_asset_id or '',
                    document_record_id=None,
                    error_message=str(cleanup_exc),
                )
            raise db_exc

    @classmethod
    def generate_preview_url(cls, user, doc, ttl_seconds=300):
        cls._assert_user_owner(doc, user, "Cannot preview another user's document.")
        if doc.is_deleted:
            raise ValidationError(_("Deleted documents cannot be previewed."))
        if not doc.is_previewable:
            raise ValidationError(_("This file type does not support inline preview and must be downloaded."))
        url = generate_signed_delivery_url(doc, attachment=False, ttl_seconds=ttl_seconds)
        DocumentFile.all_objects.filter(pk=doc.pk).update(last_opened_at=timezone.now())
        return url

    @classmethod
    def generate_download_url(cls, user, doc, ttl_seconds=300):
        cls._assert_user_owner(doc, user, "Cannot download another user's document.")
        if doc.is_deleted:
            raise ValidationError(_("Deleted documents cannot be downloaded."))
        url = generate_signed_delivery_url(doc, attachment=True, ttl_seconds=ttl_seconds)
        DocumentFile.all_objects.filter(pk=doc.pk).update(last_opened_at=timezone.now())
        return url

    @classmethod
    @transaction.atomic
    def rename_document(cls, user, doc, new_display_name):
        cls._assert_user_owner(doc, user, "Cannot rename another user's document.")
        if doc.is_deleted:
            raise ValidationError(_("Cannot rename a deleted document."))
        doc.display_name = new_display_name
        doc.save()
        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='vault',
            record_id=doc.pk,
            record_title=doc.display_name,
            changes={'entity': 'file', 'renamed': True},
        )
        return doc

    @classmethod
    @transaction.atomic
    def move_document(cls, user, doc, target_folder=None):
        cls._assert_user_owner(doc, user, "Cannot move another user's document.")
        if doc.is_deleted:
            raise ValidationError(_("Cannot move a deleted document."))
        if target_folder is not None:
            cls._assert_user_owner(target_folder, user, "Cannot move document into another user's folder.")
            if target_folder.is_deleted:
                raise ValidationError({'folder': _("Target folder is in the Recycle Bin.")})

        doc.folder = target_folder
        doc.folder_path_snapshot = target_folder.full_path if target_folder else '/'
        doc.save()
        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='vault',
            record_id=doc.pk,
            record_title=doc.display_name,
            changes={'entity': 'file', 'moved': True},
        )
        return doc

    @classmethod
    @transaction.atomic
    def soft_delete_document(cls, user, doc):
        cls._assert_user_owner(doc, user, "Cannot delete another user's document.")
        if doc.is_deleted:
            return None
        snap = doc.folder.full_path if doc.folder else (doc.folder_path_snapshot or '/')
        doc.folder_path_snapshot = snap
        doc.save(update_fields=['folder_path_snapshot', 'updated_at'])
        bin_item = RecycleBinService.soft_delete(
            doc,
            user=user,
            module_name='vault',
            record_title=doc.display_name,
            parent_id=doc.folder_id,
            original_path=snap,
        )
        cls.recalculate_storage_usage(user)
        return bin_item

    @classmethod
    @transaction.atomic
    def restore_document(cls, user, doc, bin_item=None, promote_to_root=False, restore_parent=False):
        cls._assert_user_owner(doc, user, "Cannot restore another user's document.")
        doc.refresh_from_db()

        if CloudinaryDeletionQueue.objects.filter(
            user=user, document_record_id=doc.pk, status__in=['PENDING', 'FAILED']
        ).exists():
            raise ValidationError(_("This file has already been queued for permanent cloud deletion."))

        if not doc.is_deleted:
            if bin_item:
                bin_item.delete()
            return doc

        orig_folder_id = doc.folder_id or (bin_item.parent_id if bin_item else None)
        target_folder = None
        if orig_folder_id:
            active_folder = DocumentFolder.objects.filter(user=user, pk=orig_folder_id, is_deleted=False).first()
            if active_folder:
                target_folder = active_folder
            else:
                parent_bin = RecycleBinItem.objects.filter(user=user, record_id=orig_folder_id).first()
                deleted_folder = DocumentFolder.all_objects.filter(user=user, pk=orig_folder_id, is_deleted=True).first()
                if restore_parent and deleted_folder:
                    try:
                        target_folder = cls.restore_folder(
                            user,
                            deleted_folder,
                            bin_item=parent_bin,
                            conflict_resolution='rename' if promote_to_root else 'error',
                            promote_to_root=promote_to_root,
                            restore_parent=True,
                        )
                    except VaultRestoreConflictError as nested_exc:
                        nested_exc.via_parent = True
                        raise nested_exc
                elif promote_to_root:
                    target_folder = None
                elif deleted_folder or parent_bin:
                    raise VaultRestoreConflictError(
                        reason='parent_in_recycle_bin',
                        message=_("Parent folder '%(name)s' is also in the Recycle Bin.") % {
                            'name': deleted_folder.name if deleted_folder else parent_bin.record_title
                        },
                        record_title=doc.display_name,
                        original_path=bin_item.original_path if bin_item else doc.folder_path_snapshot,
                        parent_bin=parent_bin,
                    )
                else:
                    raise VaultRestoreConflictError(
                        reason='parent_purged',
                        message=_("Original parent folder was permanently deleted."),
                        record_title=doc.display_name,
                        original_path=bin_item.original_path if bin_item else doc.folder_path_snapshot,
                    )

        doc.folder = target_folder
        doc.folder_path_snapshot = target_folder.full_path if target_folder else '/'
        doc.is_deleted = False
        doc.deleted_at = None
        doc.save()
        if bin_item:
            bin_item.delete()
        else:
            RecycleBinItem.objects.filter(user=user, record_id=doc.pk).delete()

        ActivityLogger.log(
            user=user,
            action='RESTORE',
            module_name='vault',
            record_id=doc.pk,
            record_title=doc.display_name,
            changes={'entity': 'file'},
        )
        cls.recalculate_storage_usage(user)
        return doc

    @classmethod
    def restore_document_from_recycle_bin(cls, user, bin_item, **opts):
        doc = DocumentFile.all_objects.filter(pk=bin_item.record_id, user=user).first()
        if not doc:
            bin_item.delete()
            return None
        return cls.restore_document(user, doc, bin_item=bin_item, **opts)

    @classmethod
    @transaction.atomic
    def queue_cloudinary_deletion(
        cls,
        user,
        public_id,
        resource_type,
        delivery_type='authenticated',
        asset_id='',
        document_record_id=None,
        error_message='',
    ):
        existing = CloudinaryDeletionQueue.objects.filter(
            cloudinary_public_id=public_id, status='PENDING'
        ).first()
        sanitized_err = redact_secrets(str(error_message or ''))[:500]
        if existing:
            if not existing.last_error and sanitized_err:
                existing.last_error = sanitized_err
                existing.save(update_fields=['last_error', 'updated_at'])
            return existing
        return CloudinaryDeletionQueue.objects.create(
            user=user,
            document_record_id=document_record_id,
            cloudinary_asset_id=asset_id or '',
            cloudinary_public_id=public_id,
            cloudinary_resource_type=resource_type,
            cloudinary_delivery_type=delivery_type,
            status='PENDING',
            retry_count=0,
            next_retry_at=timezone.now(),
            last_error=sanitized_err,
        )

    @classmethod
    @transaction.atomic
    def permanently_delete_document(cls, user, doc, bin_item=None):
        cls._assert_user_owner(doc, user, "Cannot permanently delete another user's document.")
        doc_pk = doc.pk
        doc_title = doc.display_name
        public_id = doc.cloudinary_public_id
        res_type = doc.cloudinary_resource_type
        deliv_type = doc.cloudinary_delivery_type
        asset_id = doc.cloudinary_asset_id or ''

        try:
            destroy_authenticated_asset(public_id, res_type, deliv_type)
        except (CloudinaryOperationError, CloudinaryConfigError) as exc:
            # Never lose remote asset reference or hard-delete DB row while cloud delete is pending
            if not doc.is_deleted:
                doc._raw_soft_delete()
            cls.queue_cloudinary_deletion(
                user=user,
                public_id=public_id,
                resource_type=res_type,
                delivery_type=deliv_type,
                asset_id=asset_id,
                document_record_id=doc_pk,
                error_message=str(exc),
            )
            if bin_item and RecycleBinItem.objects.filter(pk=bin_item.pk).exists():
                bin_item.delete()
            else:
                RecycleBinItem.objects.filter(user=user, record_id=doc_pk).delete()
            cls.recalculate_storage_usage(user)
            ActivityLogger.log(
                user=user,
                action='DELETE',
                module_name='vault',
                record_id=doc_pk,
                record_title=doc_title,
                changes={'entity': 'file', 'purge_queued': True},
            )
            return {'purged': False, 'queued': True}

        CloudinaryDeletionQueue.objects.filter(
            cloudinary_public_id=public_id, status='PENDING'
        ).update(status='COMPLETED', last_attempted_at=timezone.now(), last_error='')

        if bin_item and RecycleBinItem.objects.filter(pk=bin_item.pk).exists():
            bin_item.delete()
        else:
            RecycleBinItem.objects.filter(user=user, record_id=doc_pk).delete()

        doc.hard_delete()
        cls.recalculate_storage_usage(user)
        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='vault',
            record_id=doc_pk,
            record_title=doc_title,
            changes={'entity': 'file', 'permanently_purged': True},
        )
        return {'purged': True, 'queued': False}

    @classmethod
    def process_cloudinary_deletion_queue(cls, batch_size=25, dry_run=False, now=None):
        """Process bounded due CloudinaryDeletionQueue entries with exponential backoff."""
        current_now = now or timezone.now()
        limit = max(1, min(200, int(batch_size or 25)))
        due_items = list(
            CloudinaryDeletionQueue.objects.filter(
                status='PENDING',
                next_retry_at__lte=current_now,
            )
            .select_related('user')
            .order_by('next_retry_at', 'created_at')[:limit]
        )

        if dry_run:
            return {'due_count': len(due_items), 'processed': 0, 'completed': 0, 'rescheduled': 0, 'failed': 0}

        completed = 0
        rescheduled = 0
        failed = 0
        for item in due_items:
            try:
                destroy_authenticated_asset(
                    item.cloudinary_public_id,
                    item.cloudinary_resource_type,
                    item.cloudinary_delivery_type,
                )
                with transaction.atomic():
                    locked = CloudinaryDeletionQueue.objects.select_for_update().get(pk=item.pk)
                    if locked.status != 'PENDING':
                        continue
                    locked.status = 'COMPLETED'
                    locked.last_attempted_at = current_now
                    locked.last_error = ''
                    locked.save(update_fields=['status', 'last_attempted_at', 'last_error', 'updated_at'])

                    # Finish deferred hard-delete of tracked soft-deleted DocumentFile row
                    orphan_qs = DocumentFile.all_objects.filter(user=locked.user, is_deleted=True)
                    if locked.document_record_id:
                        doc = orphan_qs.filter(pk=locked.document_record_id).first()
                    else:
                        doc = orphan_qs.filter(cloudinary_public_id=locked.cloudinary_public_id).first()
                    if doc:
                        RecycleBinItem.objects.filter(user=locked.user, record_id=doc.pk).delete()
                        doc.hard_delete()
                        cls.recalculate_storage_usage(locked.user)
                completed += 1
            except (CloudinaryOperationError, CloudinaryConfigError) as exc:
                sanitized_err = redact_secrets(str(exc))[:500]
                with transaction.atomic():
                    locked = CloudinaryDeletionQueue.objects.select_for_update().get(pk=item.pk)
                    locked.retry_count += 1
                    locked.last_attempted_at = current_now
                    locked.last_error = sanitized_err
                    if locked.retry_count >= locked.max_retries:
                        locked.status = 'FAILED'
                        failed += 1
                    else:
                        backoff_minutes = min(60, 2 ** locked.retry_count)
                        locked.next_retry_at = current_now + timedelta(minutes=backoff_minutes)
                        rescheduled += 1
                    locked.save()

        return {
            'due_count': len(due_items),
            'processed': len(due_items),
            'completed': completed,
            'rescheduled': rescheduled,
            'failed': failed,
        }
