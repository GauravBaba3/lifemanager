import io
import json
import os
import zipfile
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.common.models import ActivityLog, ModuleRetentionPolicy, RecycleBinItem
from apps.common.services import ActivityLogger, RecycleBinService, search_registry

from .cloudinary_client import CloudinaryOperationError
from .models import CloudinaryDeletionQueue, DocumentFile, DocumentFolder, VaultStorageCache
from .services import VaultRestoreConflictError, VaultService
from .validators import validate_uploaded_document

User = get_user_model()


def _make_png_upload(name='receipt.png', width=12, height=12, content_type='image/png'):
    buf = io.BytesIO()
    Image.new('RGB', (width, height), color=(27, 94, 72)).save(buf, format='PNG')
    return SimpleUploadedFile(name, buf.getvalue(), content_type=content_type)


def _make_jpeg_upload(name='photo.jpg'):
    buf = io.BytesIO()
    Image.new('RGB', (10, 10), color=(40, 80, 120)).save(buf, format='JPEG')
    return SimpleUploadedFile(name, buf.getvalue(), content_type='image/jpeg')


def _make_pdf_upload(name='statement.pdf'):
    pdf_bytes = (
        b'%PDF-1.4\n'
        b'1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n'
        b'2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n'
        b'xref\n0 3\n0000000000 65535 f \n'
        b'trailer\n<< /Root 1 0 R /Size 3 >>\nstartxref\n120\n%%EOF\n'
    )
    return SimpleUploadedFile(name, pdf_bytes, content_type='application/pdf')


def _make_docx_upload(name='contract.docx'):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('[Content_Types].xml', '<Types/>')
        zf.writestr('word/document.xml', '<w:document/>')
    return SimpleUploadedFile(
        name,
        buf.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    )


def _make_xlsx_upload(name='budget.xlsx'):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('[Content_Types].xml', '<Types/>')
        zf.writestr('xl/workbook.xml', '<workbook/>')
    return SimpleUploadedFile(
        name,
        buf.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


class VaultTestBaseMixin:
    MOCK_CLOUDINARY_URL = 'cloudinary://1122334455:FakeApiSecretForTests99@demo-vault-cloud'

    def create_vault_users(self):
        self.user_a = User.objects.create_user(
            email='vault_owner@example.com',
            username='vault_owner',
            password='Password123!',
            first_name='Vault',
            last_name='Owner',
        )
        self.user_b = User.objects.create_user(
            email='vault_other@example.com',
            username='vault_other',
            password='Password123!',
            first_name='Other',
            last_name='User',
        )


class VaultModelAndHierarchyTests(TestCase, VaultTestBaseMixin):
    def setUp(self):
        self.create_vault_users()

    def test_folder_creation_duplicate_ci_names_and_cross_user_isolation(self):
        personal = VaultService.create_folder(self.user_a, 'Personal')
        docs = VaultService.create_folder(self.user_a, 'Documents', parent=personal)
        self.assertEqual(personal.full_path, '/Personal')
        self.assertEqual(docs.full_path, '/Personal/Documents')

        # Case-insensitive duplicate sibling blocked at root and nested level
        with self.assertRaises(ValidationError):
            VaultService.create_folder(self.user_a, 'personal')
        with self.assertRaises(ValidationError):
            VaultService.create_folder(self.user_a, 'DOCUMENTS', parent=personal)

        # User B can independently have the exact same folder names
        b_personal = VaultService.create_folder(self.user_b, 'Personal')
        self.assertEqual(b_personal.full_path, '/Personal')

        # Cross-user parent assignment rejected at service and model levels
        with self.assertRaises(PermissionError):
            VaultService.create_folder(self.user_a, 'Intrude', parent=b_personal)
        with self.assertRaises(ValidationError):
            DocumentFolder.objects.create(user=self.user_a, name='DirectBad', parent=b_personal, full_path='/DirectBad')

        # Slash and traversal names rejected
        for bad_name in ('', '   ', '.', '..', 'a/b', 'a\\b'):
            with self.assertRaises(ValidationError):
                VaultService.create_folder(self.user_a, bad_name)

    def test_folder_rename_move_cascade_and_cycle_prevention(self):
        root = VaultService.create_folder(self.user_a, 'Personal')
        docs = VaultService.create_folder(self.user_a, 'Documents', parent=root)
        taxes = VaultService.create_folder(self.user_a, '2026 Taxes', parent=docs)
        archive = VaultService.create_folder(self.user_a, 'Archive')

        doc = DocumentFile.objects.create(
            user=self.user_a,
            folder=taxes,
            folder_path_snapshot=taxes.full_path,
            original_filename='w2.pdf',
            display_name='w2.pdf',
            file_extension='pdf',
            mime_type='application/pdf',
            file_size_bytes=1024,
            cloudinary_public_id='vault/u1/test_tax_pdf',
            cloudinary_resource_type='image',
            cloudinary_delivery_type='authenticated',
            cloudinary_format='pdf',
        )

        # Move /Personal/Documents under /Archive -> /Archive/Documents & descendants update atomically
        VaultService.move_folder(self.user_a, docs, new_parent=archive)
        docs.refresh_from_db()
        taxes.refresh_from_db()
        doc.refresh_from_db()
        self.assertEqual(docs.full_path, '/Archive/Documents')
        self.assertEqual(taxes.full_path, '/Archive/Documents/2026 Taxes')
        self.assertEqual(doc.folder_path_snapshot, '/Archive/Documents/2026 Taxes')

        # Rename Archive -> VaultArchive cascades recursively
        VaultService.rename_folder(self.user_a, archive, 'VaultArchive')
        docs.refresh_from_db()
        taxes.refresh_from_db()
        doc.refresh_from_db()
        self.assertEqual(docs.full_path, '/VaultArchive/Documents')
        self.assertEqual(taxes.full_path, '/VaultArchive/Documents/2026 Taxes')
        self.assertEqual(doc.folder_path_snapshot, '/VaultArchive/Documents/2026 Taxes')

        # Circular move guards: self, direct child, grandchild
        with self.assertRaises(ValidationError):
            VaultService.move_folder(self.user_a, archive, new_parent=archive)
        with self.assertRaises(ValidationError):
            VaultService.move_folder(self.user_a, archive, new_parent=docs)
        with self.assertRaises(ValidationError):
            VaultService.move_folder(self.user_a, archive, new_parent=taxes)

        # Cross-user move rejected
        b_folder = VaultService.create_folder(self.user_b, 'OtherRoot')
        with self.assertRaises(PermissionError):
            VaultService.move_folder(self.user_a, docs, new_parent=b_folder)


class VaultValidationTests(TestCase):
    def test_valid_formats_and_filename_sanitization(self):
        png_meta = validate_uploaded_document(_make_png_upload(name='../../secret/Receipt 2026.png'))
        self.assertEqual(png_meta['original_filename'], 'Receipt 2026.png')
        self.assertEqual(png_meta['resource_type'], 'image')
        self.assertTrue(png_meta['previewable'])

        jpg_meta = validate_uploaded_document(_make_jpeg_upload('id.jpg'))
        self.assertEqual(jpg_meta['mime_type'], 'image/jpeg')
        self.assertEqual(jpg_meta['resource_type'], 'image')

        pdf_meta = validate_uploaded_document(_make_pdf_upload('tax.pdf'))
        self.assertEqual(pdf_meta['resource_type'], 'image')
        self.assertEqual(pdf_meta['cloudinary_format'], 'pdf')
        self.assertTrue(pdf_meta['previewable'])

        docx_meta = validate_uploaded_document(_make_docx_upload('agreement.docx'))
        self.assertEqual(docx_meta['resource_type'], 'raw')
        self.assertFalse(docx_meta['previewable'])

        xlsx_meta = validate_uploaded_document(_make_xlsx_upload('sheet.xlsx'))
        self.assertEqual(xlsx_meta['resource_type'], 'raw')
        self.assertFalse(xlsx_meta['previewable'])

        csv_file = SimpleUploadedFile('data.csv', b'col1,col2\n10,20\n', content_type='text/csv')
        csv_meta = validate_uploaded_document(csv_file)
        self.assertEqual(csv_meta['resource_type'], 'raw')
        self.assertFalse(csv_meta['previewable'])

    def test_rejects_dangerous_extensions_spoofed_magic_bytes_and_oversized_files(self):
        # Executable / web script extensions rejected
        for bad_name, content, ctype in (
            ('payload.exe', b'MZ\x90\x00', 'application/octet-stream'),
            ('script.js', b'alert(1)', 'application/javascript'),
            ('page.html', b'<html><script>alert(1)</script></html>', 'text/html'),
            ('vector.svg', b'<svg onload="alert(1)"></svg>', 'image/svg+xml'),
            ('archive.zip', b'PK\x03\x04test', 'application/zip'),
        ):
            f = SimpleUploadedFile(bad_name, content, content_type=ctype)
            with self.assertRaises(ValidationError):
                validate_uploaded_document(f)

        # Spoofed extension vs real signature rejected
        fake_jpg = SimpleUploadedFile('evil.jpg', b'<html><script>alert(1)</script></html>', content_type='image/jpeg')
        with self.assertRaises(ValidationError):
            validate_uploaded_document(fake_jpg)

        # PNG bytes masquerading with .jpg extension rejected
        png_bytes = _make_png_upload().read()
        mismatch_ext = SimpleUploadedFile('real_png_fake.jpg', png_bytes, content_type='image/jpeg')
        with self.assertRaises(ValidationError):
            validate_uploaded_document(mismatch_ext)

        # Fake PDF missing object/EOF structure rejected
        fake_pdf = SimpleUploadedFile('broken.pdf', b'%PDF-1.4\nnot valid pdf', content_type='application/pdf')
        with self.assertRaises(ValidationError):
            validate_uploaded_document(fake_pdf)

        # HTML hidden inside .txt rejected
        html_in_txt = SimpleUploadedFile('tricky.txt', b'<!DOCTYPE html><script>x()</script>', content_type='text/plain')
        with self.assertRaises(ValidationError):
            validate_uploaded_document(html_in_txt)

        # Generic ZIP renamed to .docx without word/document.xml rejected
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('random.txt', 'hello')
        fake_docx = SimpleUploadedFile('not_word.docx', buf.getvalue(), content_type='application/octet-stream')
        with self.assertRaises(ValidationError):
            validate_uploaded_document(fake_docx)

        # Oversized file rejected via configurable VAULT_MAX_FILE_SIZE_BYTES
        with override_settings(VAULT_MAX_FILE_SIZE_BYTES=50):
            with self.assertRaises(ValidationError):
                validate_uploaded_document(_make_png_upload())

        # Empty file rejected
        with self.assertRaises(ValidationError):
            validate_uploaded_document(SimpleUploadedFile('empty.txt', b'', content_type='text/plain'))


class VaultServiceAndCloudinaryMockTests(TestCase, VaultTestBaseMixin):
    def setUp(self):
        self.create_vault_users()

    @patch('cloudinary.uploader.upload')
    def test_upload_document_uses_authenticated_opaque_public_id_and_updates_cache_and_audit(self, mock_upload):
        mock_upload.return_value = {
            'asset_id': 'asset_abc123',
            'public_id': 'vault/opaque/id01',
            'format': 'png',
            'version': '17000001',
            'resource_type': 'image',
            'type': 'authenticated',
        }
        folder = VaultService.create_folder(self.user_a, 'PrivateFolder')

        with override_settings(CLOUDINARY_URL=self.MOCK_CLOUDINARY_URL):
            doc = VaultService.upload_document(self.user_a, _make_png_upload('Passport Scan.png'), folder=folder)

        mock_upload.assert_called_once()
        _, kwargs = mock_upload.call_args
        self.assertEqual(kwargs['resource_type'], 'image')
        self.assertEqual(kwargs['type'], 'authenticated')
        self.assertNotIn('vault_owner', kwargs['public_id'])
        self.assertNotIn('Passport', kwargs['public_id'])

        self.assertEqual(doc.cloudinary_asset_id, 'asset_abc123')
        self.assertEqual(doc.cloudinary_delivery_type, 'authenticated')
        self.assertEqual(doc.folder, folder)

        cache = VaultStorageCache.objects.get(user=self.user_a)
        self.assertEqual(cache.total_active_files, 1)
        self.assertEqual(cache.total_active_folders, 1)
        self.assertEqual(cache.total_bytes_used, doc.file_size_bytes)

        # ActivityLog must never expose secrets, signed URLs, public_id, or private paths
        log_entry = ActivityLog.objects.filter(user=self.user_a, record_id=doc.pk).first()
        self.assertIsNotNone(log_entry)
        serialized_changes = json.dumps(log_entry.changes)
        self.assertNotIn('vault/opaque/id01', serialized_changes)
        self.assertNotIn('/PrivateFolder', serialized_changes)
        self.assertNotIn('FakeApiSecret', serialized_changes)

    @patch('cloudinary.uploader.destroy')
    @patch('cloudinary.uploader.upload')
    def test_db_failure_after_cloudinary_upload_triggers_cleanup_and_durable_queue_fallback(self, mock_upload, mock_destroy):
        mock_upload.return_value = {
            'asset_id': 'asset_fail_db_1',
            'public_id': 'vault/orphan/clean1',
            'format': 'png',
            'version': '1',
        }
        mock_destroy.return_value = {'result': 'ok'}

        # Case 1: Immediate cleanup succeeds
        with override_settings(CLOUDINARY_URL=self.MOCK_CLOUDINARY_URL):
            with patch.object(DocumentFile, 'save', side_effect=RuntimeError('Simulated NeonDB failure')):
                with self.assertRaises(RuntimeError):
                    VaultService.upload_document(self.user_a, _make_png_upload('fail1.png'))

        self.assertEqual(DocumentFile.all_objects.count(), 0)
        mock_destroy.assert_called_once()
        self.assertEqual(CloudinaryDeletionQueue.objects.count(), 0)

        # Case 2: Immediate cleanup fails -> queues CloudinaryDeletionQueue with redacted error
        mock_upload.return_value = {
            'asset_id': 'asset_fail_db_2',
            'public_id': 'vault/orphan/queue2',
            'format': 'png',
            'version': '2',
        }
        mock_destroy.side_effect = RuntimeError(f'Network error against {self.MOCK_CLOUDINARY_URL}')

        with override_settings(CLOUDINARY_URL=self.MOCK_CLOUDINARY_URL):
            with patch.object(DocumentFile, 'save', side_effect=RuntimeError('Simulated NeonDB failure 2')):
                with self.assertRaises(RuntimeError):
                    VaultService.upload_document(self.user_a, _make_png_upload('fail2.png'))

        self.assertEqual(DocumentFile.all_objects.count(), 0)
        q_item = CloudinaryDeletionQueue.objects.get(cloudinary_public_id='vault/orphan/queue2')
        self.assertEqual(q_item.status, 'PENDING')
        self.assertNotIn('FakeApiSecretForTests99', q_item.last_error)

    @patch('cloudinary.utils.private_download_url')
    @patch('cloudinary.uploader.upload')
    def test_signed_urls_expiry_attachment_and_ownership_enforcement(self, mock_upload, mock_signed):
        mock_signed.return_value = 'https://api.cloudinary.com/v1_1/demo/signed?expires_at=1700000300'

        mock_upload.return_value = {'asset_id': 'a_img', 'public_id': 'vault/img1', 'format': 'png', 'version': '1'}
        with override_settings(CLOUDINARY_URL=self.MOCK_CLOUDINARY_URL):
            img_doc = VaultService.upload_document(self.user_a, _make_png_upload('pic.png'))

            mock_upload.return_value = {'asset_id': 'a_doc', 'public_id': 'vault/doc1.docx', 'format': '', 'version': '1'}
            docx_doc = VaultService.upload_document(self.user_a, _make_docx_upload('memo.docx'))

            # Image preview uses attachment=False and <= 300s expires_at
            VaultService.generate_preview_url(self.user_a, img_doc, ttl_seconds=9999)
            args, kwargs = mock_signed.call_args
            self.assertEqual(args[0], 'vault/img1')
            self.assertEqual(args[1], 'png')
            self.assertEqual(kwargs['resource_type'], 'image')
            self.assertEqual(kwargs['type'], 'authenticated')
            self.assertFalse(kwargs['attachment'])
            self.assertLessEqual(kwargs['expires_at'] - int(timezone.now().timestamp()), 305)

            # Office download-only file rejects preview & forces attachment=True + empty format for raw
            with self.assertRaises(ValidationError):
                VaultService.generate_preview_url(self.user_a, docx_doc)
            VaultService.generate_download_url(self.user_a, docx_doc)
            args, kwargs = mock_signed.call_args
            self.assertEqual(args[0], 'vault/doc1.docx')
            self.assertEqual(args[1], '')
            self.assertEqual(kwargs['resource_type'], 'raw')
            self.assertTrue(kwargs['attachment'])

            # Unauthorized user blocked
            with self.assertRaises(PermissionError):
                VaultService.generate_preview_url(self.user_b, img_doc)
            with self.assertRaises(PermissionError):
                VaultService.generate_download_url(self.user_b, img_doc)

            # Soft-deleted document cannot generate signed URLs
            VaultService.soft_delete_document(self.user_a, img_doc)
            with self.assertRaises(ValidationError):
                VaultService.generate_preview_url(self.user_a, img_doc)
            with self.assertRaises(ValidationError):
                VaultService.generate_download_url(self.user_a, img_doc)

    @patch('cloudinary.uploader.destroy')
    def test_deletion_queue_retry_backoff_idempotency_and_storage_reconciliation_commands(self, mock_destroy):
        doc = DocumentFile.objects.create(
            user=self.user_a,
            original_filename='retry.pdf',
            display_name='retry.pdf',
            file_extension='pdf',
            mime_type='application/pdf',
            file_size_bytes=4096,
            cloudinary_asset_id='asset_retry_1',
            cloudinary_public_id='vault/retry_pdf_1',
            cloudinary_resource_type='image',
            cloudinary_delivery_type='authenticated',
            cloudinary_format='pdf',
        )
        bin_item = VaultService.soft_delete_document(self.user_a, doc)

        # Remote failure queues deletion and preserves soft-deleted DocumentFile reference
        mock_destroy.side_effect = RuntimeError('Cloudinary timeout')
        with override_settings(CLOUDINARY_URL=self.MOCK_CLOUDINARY_URL):
            purge_res = RecycleBinService.permanent_delete(bin_item, self.user_a)
            self.assertEqual(purge_res, {'purged': False, 'queued': True})
            self.assertTrue(DocumentFile.all_objects.filter(pk=doc.pk, is_deleted=True).exists())
            self.assertFalse(RecycleBinItem.objects.filter(pk=bin_item.pk).exists())

            q_item = CloudinaryDeletionQueue.objects.get(document_record_id=doc.pk, status='PENDING')

            # Dry run retry command makes zero remote calls
            out_dry = StringIO()
            call_command('retry_cloudinary_deletions', '--dry-run', stdout=out_dry)
            self.assertIn('Due pending deletions: 1', out_dry.getvalue())
            self.assertEqual(q_item.retry_count, 0)

            # First retry fails -> exponential backoff reschedules retry_count=1
            call_command('retry_cloudinary_deletions', '--batch-size', '10', stdout=StringIO())
            q_item.refresh_from_db()
            self.assertEqual(q_item.status, 'PENDING')
            self.assertEqual(q_item.retry_count, 1)
            self.assertGreater(q_item.next_retry_at, timezone.now())

            # Make due again and succeed cleanly on 'not found' (idempotent remote asset absent)
            q_item.next_retry_at = timezone.now() - timedelta(minutes=1)
            q_item.save(update_fields=['next_retry_at'])
            mock_destroy.side_effect = None
            mock_destroy.return_value = {'result': 'not found'}
            call_command('retry_cloudinary_deletions', '--batch-size', '10', stdout=StringIO())

            q_item.refresh_from_db()
            self.assertEqual(q_item.status, 'COMPLETED')
            self.assertFalse(DocumentFile.all_objects.filter(pk=doc.pk).exists())

        # Reconciliation command detects and repairs stale cache accurately
        cache, _ = VaultStorageCache.objects.get_or_create(user=self.user_a)
        cache.total_bytes_used = 999999
        cache.total_active_files = 42
        cache.save()

        out_rec_dry = StringIO()
        call_command('reconcile_vault_storage', '--dry-run', stdout=out_rec_dry)
        self.assertIn('discrepancies=1', out_rec_dry.getvalue())
        cache.refresh_from_db()
        self.assertEqual(cache.total_active_files, 42)

        out_rec = StringIO()
        call_command('reconcile_vault_storage', stdout=out_rec)
        self.assertIn('caches_updated=1', out_rec.getvalue())
        cache.refresh_from_db()
        self.assertEqual(cache.total_bytes_used, 0)
        self.assertEqual(cache.total_active_files, 0)


class VaultFolderRecycleBinConflictTests(TestCase, VaultTestBaseMixin):
    def setUp(self):
        self.create_vault_users()
        self.client = Client()
        self.client.force_login(self.user_a)

    @patch('cloudinary.uploader.destroy')
    def test_subtree_soft_delete_preserves_remote_assets_and_handles_restore_conflicts(self, mock_destroy):
        root = VaultService.create_folder(self.user_a, 'Finance')
        sub = VaultService.create_folder(self.user_a, 'Receipts', parent=root)
        doc = DocumentFile.objects.create(
            user=self.user_a,
            folder=sub,
            folder_path_snapshot=sub.full_path,
            original_filename='bill.png',
            display_name='bill.png',
            file_extension='png',
            mime_type='image/png',
            file_size_bytes=2048,
            cloudinary_asset_id='asset_rec_1',
            cloudinary_public_id='vault/rec_bill_1',
            cloudinary_resource_type='image',
            cloudinary_delivery_type='authenticated',
            cloudinary_format='png',
        )
        VaultService.recalculate_storage_usage(self.user_a)

        # Soft-delete subtree: must NEVER destroy remote Cloudinary asset
        VaultService.soft_delete_folder(self.user_a, root)
        mock_destroy.assert_not_called()

        root.refresh_from_db()
        sub.refresh_from_db()
        doc.refresh_from_db()
        self.assertTrue(root.is_deleted and sub.is_deleted and doc.is_deleted)

        # Recreate conflicting 'Finance' folder at root before restoring
        new_finance = VaultService.create_folder(self.user_a, 'Finance')
        self.assertEqual(new_finance.full_path, '/Finance')

        root_bin = RecycleBinItem.objects.get(user=self.user_a, record_id=root.pk)
        sub_bin = RecycleBinItem.objects.get(user=self.user_a, record_id=sub.pk)

        # Service refuses silent overwrite on name collision unless resolved explicitly
        with self.assertRaises(VaultRestoreConflictError) as ctx:
            VaultService.restore_folder_from_recycle_bin(self.user_a, root_bin)
        self.assertEqual(ctx.exception.reason, 'name_conflict')

        # Attempting child restore while parent is deleted prompts explicitly via Recycle Bin UI
        prompt_resp = self.client.post(reverse('common:recycle_bin_restore', args=[sub_bin.pk]))
        self.assertEqual(prompt_resp.status_code, 200)
        self.assertContains(prompt_resp, 'Vault Restore Confirmation')

        # Choosing 'restore_parent' detects the name conflict on parent 'Finance' instead of silently renaming
        conflict_prompt = self.client.post(
            reverse('common:recycle_bin_restore', args=[sub_bin.pk]),
            {'restore_mode': 'restore_parent'},
            follow=True,
        )
        self.assertEqual(conflict_prompt.status_code, 200)
        self.assertContains(conflict_prompt, 'Restore With Automatic Suffix')

        # Confirming 'restore_parent_rename' restores Finance (Restored), Receipts, and bill.png
        restore_resp = self.client.post(
            reverse('common:recycle_bin_restore', args=[sub_bin.pk]),
            {'restore_mode': 'restore_parent_rename'},
            follow=True,
        )
        self.assertEqual(restore_resp.status_code, 200)
        root.refresh_from_db()
        sub.refresh_from_db()
        doc.refresh_from_db()
        self.assertFalse(root.is_deleted)
        self.assertEqual(root.full_path, '/Finance (Restored)')
        self.assertEqual(sub.full_path, '/Finance (Restored)/Receipts')
        self.assertFalse(doc.is_deleted)
        self.assertEqual(doc.folder_path_snapshot, '/Finance (Restored)/Receipts')


class VaultViewsSecuritySearchAndAuditTests(TestCase, VaultTestBaseMixin):
    def setUp(self):
        self.create_vault_users()

    @patch('cloudinary.utils.private_download_url')
    @patch('cloudinary.uploader.upload')
    def test_cross_user_isolation_csrf_headers_and_search_integration(self, mock_upload, mock_signed):
        mock_upload.return_value = {'asset_id': 'a_sec_1', 'public_id': 'vault/sec1', 'format': 'png', 'version': '1'}
        mock_signed.return_value = 'https://api.cloudinary.com/v1_1/demo/image/download?signature=ok'

        folder_a = VaultService.create_folder(self.user_a, 'ConfidentialDocs')

        client_a = Client(enforce_csrf_checks=True)
        login_get = client_a.get(reverse('accounts:login'))
        csrf_match = login_get.cookies['csrftoken'].value
        client_a.post(
            reverse('accounts:login'),
            {'email': 'vault_owner@example.com', 'password': 'Password123!', 'csrfmiddlewaretoken': csrf_match},
        )
        page = client_a.get(reverse('vault:explorer'))
        self.assertEqual(page.status_code, 200)
        token_a = page.cookies['csrftoken'].value

        # Missing CSRF rejected with 403
        no_csrf = client_a.post(reverse('vault:file_upload'), {'files': _make_png_upload()})
        self.assertEqual(no_csrf.status_code, 403)

        # Authenticated JSON upload succeeds cleanly
        with override_settings(CLOUDINARY_URL=self.MOCK_CLOUDINARY_URL):
            upload_resp = client_a.post(
                reverse('vault:file_upload'),
                {'folder': str(folder_a.pk), 'files': _make_png_upload('IDCard_Front.png')},
                HTTP_X_CSRFTOKEN=token_a,
                HTTP_ACCEPT='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(upload_resp.status_code, 200)
            payload = upload_resp.json()
            self.assertEqual(len(payload['uploaded']), 1)

            doc = DocumentFile.objects.get(user=self.user_a, display_name='IDCard_Front.png')

            # Preview & download return 302 with strict no-store security headers
            prev_resp = client_a.get(reverse('vault:file_preview', args=[doc.pk]))
            self.assertEqual(prev_resp.status_code, 302)
            self.assertEqual(prev_resp['Cache-Control'], 'no-store, no-cache, must-revalidate, private')
            self.assertEqual(prev_resp['Referrer-Policy'], 'no-referrer')
            self.assertEqual(prev_resp['X-Content-Type-Options'], 'nosniff')

            dl_resp = client_a.get(reverse('vault:file_download', args=[doc.pk]))
            self.assertEqual(dl_resp.status_code, 302)
            self.assertEqual(dl_resp['Cache-Control'], 'no-store, no-cache, must-revalidate, private')

        # Cross-user HTTP isolation: User B receives 404 across EVERY Vault route targeting User A's folder/file
        client_b = Client()
        client_b.force_login(self.user_b)
        for url in (
            reverse('vault:folder', args=[folder_a.pk]),
            reverse('vault:folder_edit', args=[folder_a.pk]),
            reverse('vault:folder_delete', args=[folder_a.pk]),
            reverse('vault:file_detail', args=[doc.pk]),
            reverse('vault:file_preview', args=[doc.pk]),
            reverse('vault:file_download', args=[doc.pk]),
        ):
            self.assertEqual(client_b.get(url).status_code, 404, msg=f'Expected 404 for GET {url}')

        for url in (
            reverse('vault:file_rename', args=[doc.pk]),
            reverse('vault:file_move', args=[doc.pk]),
            reverse('vault:file_favorite', args=[doc.pk]),
            reverse('vault:file_delete', args=[doc.pk]),
        ):
            self.assertEqual(client_b.post(url, {}).status_code, 404, msg=f'Expected 404 for POST {url}')

        # SearchRegistry returns active records ONLY for owner and hides deleted records
        owner_hits = search_registry.search(self.user_a, 'IDCard_Front')
        self.assertTrue(any(r['module'] == 'vault' and r['title'] == 'IDCard_Front.png' for r in owner_hits))
        intruder_hits = search_registry.search(self.user_b, 'IDCard_Front')
        self.assertEqual([r for r in intruder_hits if r['module'] == 'vault'], [])

        VaultService.soft_delete_document(self.user_a, doc)
        after_delete_hits = search_registry.search(self.user_a, 'IDCard_Front')
        self.assertEqual([r for r in after_delete_hits if r['module'] == 'vault'], [])

        # Retention policy supports 'vault' cleanly
        policy = ModuleRetentionPolicy.objects.create(user=self.user_a, module_name='vault', retention_days=60)
        self.assertEqual(RecycleBinService.get_retention_days(self.user_a, 'vault'), 60)
        self.assertEqual(policy.module_name, 'vault')

    @override_settings(VAULT_MAX_IMAGE_PIXELS=50)
    def test_decompression_bomb_pixel_limit_rejected(self):
        with self.assertRaises(ValidationError):
            validate_uploaded_document(_make_png_upload('large_dims.png', width=12, height=12))

    @patch('cloudinary.uploader.destroy')
    def test_deletion_queue_marks_failed_after_max_retries(self, mock_destroy):
        mock_destroy.side_effect = RuntimeError('Persistent remote failure')
        q = VaultService.queue_cloudinary_deletion(
            self.user_a,
            public_id='vault/exhausted/asset1',
            resource_type='image',
            error_message='initial error',
        )
        q.retry_count = q.max_retries - 1
        q.next_retry_at = timezone.now() - timedelta(minutes=1)
        q.save()

        with override_settings(CLOUDINARY_URL=self.MOCK_CLOUDINARY_URL):
            res = VaultService.process_cloudinary_deletion_queue(batch_size=10)
        self.assertEqual(res['failed'], 1)
        q.refresh_from_db()
        self.assertEqual(q.status, 'FAILED')
        self.assertEqual(q.retry_count, q.max_retries)

    @override_settings(CSRF_COOKIE_HTTPONLY=True)
    @patch('cloudinary.uploader.destroy')
    @patch('cloudinary.uploader.upload')
    def test_vault_http_views_filter_sort_grid_pagination_and_httponly_csrf(self, mock_upload, mock_destroy):
        mock_destroy.return_value = {'result': 'ok'}
        client = Client(enforce_csrf_checks=True)
        login_get = client.get(reverse('accounts:login'))
        import re
        match = re.search(r'<meta name="csrf-token" content="([^"]*)"', login_get.content.decode('utf-8'))
        self.assertIsNotNone(match)
        client.post(
            reverse('accounts:login'),
            {'email': 'vault_owner@example.com', 'password': 'Password123!', 'csrfmiddlewaretoken': match.group(1)},
        )

        # Extract meta CSRF token from authenticated Vault explorer (HttpOnly cookie active!)
        exp = client.get(reverse('vault:explorer'))
        self.assertEqual(exp.status_code, 200)
        self.assertTrue(exp.cookies['csrftoken']['httponly'])
        meta_token = re.search(r'<meta name="csrf-token" content="([^"]*)"', exp.content.decode('utf-8')).group(1)

        # Create root & child folders via HTTP forms
        client.post(reverse('vault:folder_create'), {'name': 'Work', 'csrfmiddlewaretoken': meta_token})
        work = DocumentFolder.objects.get(user=self.user_a, name='Work')
        client.post(reverse('vault:folder_create'), {'name': 'Contracts', 'parent': str(work.pk), 'csrfmiddlewaretoken': meta_token})
        contracts = DocumentFolder.objects.get(user=self.user_a, name='Contracts')

        # Upload PDF & DOCX via HTTP under CSRF_COOKIE_HTTPONLY=True using meta token
        with override_settings(CLOUDINARY_URL=self.MOCK_CLOUDINARY_URL):
            mock_upload.return_value = {'asset_id': 'a_v_1', 'public_id': 'vault/v1', 'format': 'pdf', 'version': '1'}
            up1 = client.post(
                reverse('vault:file_upload'),
                {'folder': str(contracts.pk), 'files': _make_pdf_upload('Signed_Contract.pdf')},
                HTTP_X_CSRFTOKEN=meta_token,
                HTTP_ACCEPT='application/json',
            )
            self.assertEqual(up1.status_code, 200)

            mock_upload.return_value = {'asset_id': 'a_v_2', 'public_id': 'vault/v2.docx', 'format': '', 'version': '1'}
            up2 = client.post(
                reverse('vault:file_upload'),
                {'folder': str(work.pk), 'files': _make_docx_upload('Scope_Notes.docx')},
                HTTP_X_CSRFTOKEN=meta_token,
                HTTP_ACCEPT='application/json',
            )
            self.assertEqual(up2.status_code, 200)

        pdf_doc = DocumentFile.objects.get(user=self.user_a, display_name='Signed_Contract.pdf')

        # File detail, rename, move, favorite, explorer filters & JSON storage telemetry
        detail_resp = client.get(reverse('vault:file_detail', args=[pdf_doc.pk]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertEqual(detail_resp['Referrer-Policy'], 'same-origin')
        self.assertContains(detail_resp, 'Allow delivery of PDF and ZIP files')

        client.post(
            reverse('vault:file_rename', args=[pdf_doc.pk]),
            {'display_name': 'Signed_Contract_Final.pdf', 'csrfmiddlewaretoken': meta_token},
        )
        pdf_doc.refresh_from_db()
        self.assertEqual(pdf_doc.display_name, 'Signed_Contract_Final.pdf')

        fav_resp = client.post(
            reverse('vault:file_favorite', args=[pdf_doc.pk]),
            HTTP_X_CSRFTOKEN=meta_token,
            HTTP_ACCEPT='application/json',
        )
        self.assertEqual(fav_resp.status_code, 200)
        self.assertTrue(fav_resp.json()['is_favorite'])

        client.post(
            reverse('vault:file_move', args=[pdf_doc.pk]),
            {'folder': str(work.pk), 'csrfmiddlewaretoken': meta_token},
        )
        pdf_doc.refresh_from_db()
        self.assertEqual(pdf_doc.folder, work)

        # Edit folder (rename), filter list/grid, storage API, queue status & recursive folder soft delete
        client.post(
            reverse('vault:folder_edit', args=[contracts.pk]),
            {'name': 'Agreements', 'parent': '', 'csrfmiddlewaretoken': meta_token},
        )
        contracts.refresh_from_db()
        self.assertEqual(contracts.full_path, '/Agreements')

        grid_resp = client.get(reverse('vault:explorer'), {'q': 'Signed', 'type': 'pdf', 'favorite': '1', 'sort': 'size', 'view': 'grid'})
        self.assertEqual(grid_resp.status_code, 200)
        self.assertContains(grid_resp, 'Signed_Contract_Final.pdf')

        storage_resp = client.get(reverse('vault:api_storage'))
        self.assertEqual(storage_resp.status_code, 200)
        self.assertEqual(storage_resp.json()['total_active_files'], 2)

        queue_resp = client.get(reverse('vault:queue_status'))
        self.assertEqual(queue_resp.status_code, 200)

        del_folder_resp = client.post(
            reverse('vault:folder_delete', args=[work.pk]),
            {'confirm_recursive': 'yes', 'csrfmiddlewaretoken': meta_token},
        )
        self.assertEqual(del_folder_resp.status_code, 302)
        work.refresh_from_db()
        pdf_doc.refresh_from_db()
        self.assertTrue(work.is_deleted)
        self.assertTrue(pdf_doc.is_deleted)
        mock_destroy.assert_not_called()
