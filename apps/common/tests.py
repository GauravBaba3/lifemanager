import logging
import os
import subprocess
import sys
import uuid
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django import forms
from django.conf import settings
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.utils import timezone
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.exceptions import ValidationError

from config.logging_utils import SecretRedactingFormatter, redact_secrets
from config.settings.database import build_postgres_config, inspect_postgres_url

from apps.common.models import (
    ModuleRetentionPolicy,
    RecycleBinItem,
    ActivityLog,
    Tag,
)
from apps.common.services import (
    ActivityLogger,
    RecycleBinService,
    SearchRegistry,
    search_registry,
    RelationshipService,
)

User = get_user_model()


# Sample ModelForm to test form-based write path validation
class TagTestForm(forms.ModelForm):
    class Meta:
        model = Tag
        fields = ['name', 'color', 'parent']


# ==============================================================================
# 1. BASE MODELS & MANAGERS TESTS (Tested via concrete Tag model)
# ==============================================================================

class BaseModelsTestCase(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            email='user_a@example.com',
            username='user_a',
            password='Password123!'
        )
        self.user_b = User.objects.create_user(
            email='user_b@example.com',
            username='user_b',
            password='Password123!'
        )

    def test_timestamped_model_fields(self):
        tag = Tag.objects.create(user=self.user_a, name='Urgent')
        self.assertIsInstance(tag.id, uuid.UUID)
        self.assertIsNotNone(tag.created_at)
        self.assertIsNotNone(tag.updated_at)
        old_updated = tag.updated_at
        tag.color = '#DC2626'
        tag.save()
        tag.refresh_from_db()
        self.assertGreaterEqual(tag.updated_at, old_updated)

    def test_soft_deletable_model_methods_and_recycle_bin_consistency(self):
        tag = Tag.objects.create(user=self.user_a, name='SoftDeleteTest')
        self.assertFalse(tag.is_deleted)
        self.assertIsNone(tag.deleted_at)

        # Calling soft_delete() registers with RecycleBinService
        bin_item = tag.soft_delete()
        tag.refresh_from_db()
        self.assertTrue(tag.is_deleted)
        self.assertIsNotNone(tag.deleted_at)

        # RecycleBinItem created with proper retention
        self.assertIsNotNone(bin_item)
        self.assertEqual(bin_item.record_id, tag.id)
        self.assertGreater(bin_item.purge_due_at, timezone.now())

        # Corresponding ActivityLog DELETE entry created
        log = ActivityLog.objects.filter(user=self.user_a, record_id=tag.id, action='DELETE').first()
        self.assertIsNotNone(log)

        # Restore
        tag.restore()
        tag.refresh_from_db()
        self.assertFalse(tag.is_deleted)
        self.assertIsNone(tag.deleted_at)

        # Calling instance.delete() routes to soft_delete() when user is present
        tag2 = Tag.objects.create(user=self.user_a, name='DeleteRoutingTest')
        tag2.delete()
        tag2.refresh_from_db()
        self.assertTrue(tag2.is_deleted)
        self.assertTrue(RecycleBinItem.objects.filter(record_id=tag2.id).exists())

        # Calling hard_delete() permanently purges record
        tag_id = tag.id
        tag.hard_delete()
        self.assertFalse(Tag.all_objects.filter(id=tag_id).exists())

    def test_soft_delete_manager_and_queryset(self):
        t1 = Tag.objects.create(user=self.user_a, name='Tag 1')
        t2 = Tag.objects.create(user=self.user_a, name='Tag 2')
        t3 = Tag.objects.create(user=self.user_a, name='Tag 3')

        # Soft delete t3
        t3.soft_delete()

        # Default manager excludes soft-deleted items
        active_tags = Tag.objects.all()
        self.assertEqual(active_tags.count(), 2)
        self.assertNotIn(t3, active_tags)

        # all_objects includes soft-deleted items
        all_tags = Tag.all_objects.all()
        self.assertEqual(all_tags.count(), 3)
        self.assertIn(t3, all_tags)

        # all_with_deleted manager method
        self.assertEqual(Tag.objects.all_with_deleted().count(), 3)

        # deleted_only manager method
        deleted_only = Tag.objects.deleted_only()
        self.assertEqual(deleted_only.count(), 1)
        self.assertEqual(deleted_only.first().id, t3.id)

        # Queryset alive() and dead()
        qs = Tag.objects.all_with_deleted()
        self.assertEqual(qs.alive().count(), 2)
        self.assertEqual(qs.dead().count(), 1)

        # Direct QuerySet.delete() is blocked to enforce Recycle Bin consistency
        with self.assertRaises(NotImplementedError):
            Tag.objects.filter(id=t1.id).delete()

        # Direct QuerySet.restore() is blocked to enforce Recycle Bin consistency
        with self.assertRaises(NotImplementedError):
            Tag.objects.filter(id=t3.id).restore()

        # Queryset hard delete works for system purges
        Tag.objects.all_with_deleted().hard_delete()
        self.assertEqual(Tag.all_objects.count(), 0)

    def test_user_scoped_manager_for_user(self):
        Tag.objects.create(user=self.user_a, name='Tag A')
        Tag.objects.create(user=self.user_b, name='Tag B')

        # Query for user_a
        qs_a = Tag.objects.for_user(self.user_a)
        self.assertEqual(qs_a.count(), 1)
        self.assertEqual(qs_a.first().name, 'Tag A')

        # Query for user_b
        qs_b = Tag.objects.for_user(self.user_b)
        self.assertEqual(qs_b.count(), 1)
        self.assertEqual(qs_b.first().name, 'Tag B')

        # Unauthenticated / None user returns empty queryset
        self.assertEqual(Tag.objects.for_user(None).count(), 0)
        self.assertEqual(Tag.objects.for_user(AnonymousUser()).count(), 0)

    def test_cross_user_foreign_key_validation_enforced_in_all_write_paths(self):
        parent_a = Tag.objects.create(user=self.user_a, name='Parent User A')
        parent_b = Tag.objects.create(user=self.user_b, name='Parent User B')

        # 1. Direct model instantiation + save() write path
        child_invalid = Tag(user=self.user_a, parent=parent_b, name='Child Invalid Save')
        with self.assertRaises(ValidationError) as ctx:
            child_invalid.save()
        self.assertIn('parent', ctx.exception.message_dict)

        # 2. Model.objects.create() write path
        with self.assertRaises(ValidationError) as ctx:
            Tag.objects.create(user=self.user_a, parent=parent_b, name='Child Invalid Create')
        self.assertIn('parent', ctx.exception.message_dict)

        # 3. Update existing object save() write path
        child_valid = Tag.objects.create(user=self.user_a, parent=parent_a, name='Child Valid Initially')
        child_valid.parent = parent_b
        with self.assertRaises(ValidationError) as ctx:
            child_valid.save()
        self.assertIn('parent', ctx.exception.message_dict)

        # 4. Form-based creation & update write path
        form = TagTestForm(
            data={'name': 'Child Form Test', 'color': '#10B981', 'parent': str(parent_b.id)},
            instance=Tag(user=self.user_a)
        )
        self.assertFalse(form.is_valid())
        self.assertIn('parent', form.errors)

        # Valid form with same-user parent
        form_valid = TagTestForm(
            data={'name': 'Child Form Valid', 'color': '#10B981', 'parent': str(parent_a.id)},
            instance=Tag(user=self.user_a)
        )
        self.assertTrue(form_valid.is_valid())

        # 5. Bulk create write path
        with self.assertRaises(ValidationError):
            Tag.objects.bulk_create([
                Tag(user=self.user_a, parent=parent_b, name='Bulk Invalid Tag')
            ])

        # 6. Bulk update write path
        child_for_bulk = Tag.objects.create(user=self.user_a, name='For Bulk Update')
        child_for_bulk.parent = parent_b
        with self.assertRaises(ValidationError):
            Tag.objects.bulk_update([child_for_bulk], fields=['parent'])

        # 7. Missing user ownership validation
        tag_no_user = Tag(name='Orphan Tag')
        with self.assertRaises(ValidationError):
            tag_no_user.save()

    def test_queryset_update_ownership_reassignment_rejected(self):
        t = Tag.objects.create(user=self.user_a, name='Tag Ownership Test')
        # Direct update(user_id=...) must be rejected
        with self.assertRaises(ValidationError) as ctx:
            Tag.objects.filter(id=t.id).update(user_id=self.user_b.id)
        self.assertIn('ownership fields', str(ctx.exception).lower())

        # Direct update(user=...) must be rejected
        with self.assertRaises(ValidationError) as ctx:
            Tag.objects.filter(id=t.id).update(user=self.user_b)
        self.assertIn('ownership fields', str(ctx.exception).lower())

    def test_queryset_update_foreign_key_cross_user_rejected(self):
        parent_b = Tag.objects.create(user=self.user_b, name='Parent User B')
        t = Tag.objects.create(user=self.user_a, name='Tag Child Rel Test')

        # Direct update(parent=parent_b) must be rejected
        with self.assertRaises(ValidationError) as ctx:
            Tag.objects.filter(id=t.id).update(parent=parent_b)
        self.assertIn('belonging to a different account', str(ctx.exception))

        # Direct update(parent_id=parent_b.id) must be rejected
        with self.assertRaises(ValidationError) as ctx:
            Tag.objects.filter(id=t.id).update(parent_id=parent_b.id)
        self.assertIn('belonging to a different account', str(ctx.exception))

    def test_queryset_update_lifecycle_fields_rejected(self):
        t = Tag.objects.create(user=self.user_a, name='Tag Lifecycle Update Test')

        # update(is_deleted=True) must be rejected to enforce RecycleBinService
        with self.assertRaises(ValidationError) as ctx:
            Tag.objects.filter(id=t.id).update(is_deleted=True)
        self.assertIn('lifecycle fields', str(ctx.exception).lower())

        # update(is_deleted=False) must be rejected
        with self.assertRaises(ValidationError) as ctx:
            Tag.objects.filter(id=t.id).update(is_deleted=False)
        self.assertIn('lifecycle fields', str(ctx.exception).lower())

        # update(deleted_at=...) must be rejected
        with self.assertRaises(ValidationError) as ctx:
            Tag.objects.filter(id=t.id).update(deleted_at=timezone.now())
        self.assertIn('lifecycle fields', str(ctx.exception).lower())

    def test_bulk_update_protected_lifecycle_and_ownership_fields_rejected(self):
        t = Tag.objects.create(user=self.user_a, name='Tag Bulk Update Field Test')

        with self.assertRaises(ValidationError) as ctx:
            Tag.objects.bulk_update([t], fields=['is_deleted'])
        self.assertIn('protected lifecycle fields', str(ctx.exception).lower())

        with self.assertRaises(ValidationError) as ctx:
            Tag.objects.bulk_update([t], fields=['deleted_at'])
        self.assertIn('protected lifecycle fields', str(ctx.exception).lower())

        with self.assertRaises(ValidationError) as ctx:
            Tag.objects.bulk_update([t], fields=['user'])
        self.assertIn('ownership fields', str(ctx.exception).lower())

        with self.assertRaises(ValidationError) as ctx:
            Tag.objects.bulk_update([t], fields=['user_id'])
        self.assertIn('ownership fields', str(ctx.exception).lower())

    def test_many_to_many_cross_user_assignment_rejected(self):
        from django.db import transaction
        tag_a1 = Tag.objects.create(user=self.user_a, name='Tag A1')
        tag_a2 = Tag.objects.create(user=self.user_a, name='Tag A2')
        tag_b = Tag.objects.create(user=self.user_b, name='Tag B')

        # Direct add() with cross-user tag rejected by m2m_changed signal
        with transaction.atomic():
            with self.assertRaises(ValidationError) as ctx:
                tag_a1.related_tags.add(tag_b)
            self.assertIn('belonging to a different account', str(ctx.exception))

        # Direct set() with cross-user tag rejected
        with transaction.atomic():
            with self.assertRaises(ValidationError) as ctx:
                tag_a1.related_tags.set([tag_a2, tag_b])
            self.assertIn('belonging to a different account', str(ctx.exception))

        # RelationshipService.add_m2m rejected
        with transaction.atomic():
            with self.assertRaises(ValidationError):
                RelationshipService.add_m2m(tag_a1, 'related_tags', tag_b)

        # RelationshipService.set_m2m rejected
        with transaction.atomic():
            with self.assertRaises(ValidationError):
                RelationshipService.set_m2m(tag_a1, 'related_tags', [tag_b])

        # Valid same-user M2M assignment succeeds
        tag_a1.related_tags.add(tag_a2)
        self.assertIn(tag_a2, tag_a1.related_tags.all())

        tag_a1.related_tags.set([tag_a2])
        self.assertEqual(tag_a1.related_tags.count(), 1)

    def test_normal_updates_to_non_protected_fields_work_and_preserve_recycle_bin(self):
        parent_a = Tag.objects.create(user=self.user_a, name='Parent Normal Update')
        t = Tag.objects.create(user=self.user_a, name='Original Tag Name', color='#4F46E5')

        # Normal field update
        rows = Tag.objects.filter(id=t.id).update(name='Updated Tag Name', color='#00FF00')
        self.assertEqual(rows, 1)

        t.refresh_from_db()
        self.assertEqual(t.name, 'Updated Tag Name')
        self.assertEqual(t.color, '#00FF00')

        # Same-user foreign key update
        rows_fk = Tag.objects.filter(id=t.id).update(parent=parent_a)
        self.assertEqual(rows_fk, 1)

        t.refresh_from_db()
        self.assertEqual(t.parent, parent_a)

        # Verify Recycle Bin consistency remains clean (active record, no bin item created)
        self.assertFalse(t.is_deleted)
        self.assertFalse(RecycleBinItem.objects.filter(record_id=t.id).exists())


# ==============================================================================
# 2. ACTIVITY LOGGER TESTS (Privacy & Field-Level Policies)
# ==============================================================================

class ActivityLoggerTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='audit@example.com',
            username='audit_user',
            password='Password123!'
        )

    def test_activity_logger_creates_entry(self):
        rec_id = uuid.uuid4()
        log_entry = ActivityLogger.log(
            user=self.user,
            action='CREATE',
            module_name='notes',
            record_id=rec_id,
            record_title='Meeting Notes',
            changes={'title': 'Meeting Notes', 'status': 'draft'}
        )
        self.assertIsNotNone(log_entry)
        self.assertEqual(log_entry.user, self.user)
        self.assertEqual(log_entry.action, 'CREATE')
        self.assertEqual(log_entry.module_name, 'notes')
        self.assertEqual(log_entry.record_id, rec_id)
        self.assertEqual(log_entry.record_title, 'Meeting Notes')
        self.assertEqual(log_entry.changes, {'title': 'Meeting Notes', 'status': 'draft'})

    def test_activity_logger_sanitizes_credentials(self):
        rec_id = uuid.uuid4()
        sensitive_changes = {
            'username': 'john',
            'password': 'RawPassword123!',
            'api_token': 'secret-token-xyz',
            'auth_secret': 'auth-value',
            'private_key': 'private-pem-data',
            'p256dh': 'browser-push-key',
            'pin': '1234',
            'nested': {
                'safe_field': 42,
                'secret_token': 'nested-secret',
            }
        }
        log_entry = ActivityLogger.log(
            user=self.user,
            action='UPDATE',
            module_name='settings',
            record_id=rec_id,
            record_title='Security Settings',
            changes=sensitive_changes
        )
        changes = log_entry.changes
        self.assertEqual(changes['username'], 'john')
        self.assertEqual(changes['password'], '[REDACTED]')
        self.assertEqual(changes['api_token'], '[REDACTED]')
        self.assertEqual(changes['auth_secret'], '[REDACTED]')
        self.assertEqual(changes['private_key'], '[REDACTED]')
        self.assertEqual(changes['p256dh'], '[REDACTED]')
        self.assertEqual(changes['pin'], '[REDACTED]')
        self.assertEqual(changes['nested']['safe_field'], 42)
        self.assertEqual(changes['nested']['secret_token'], '[REDACTED]')

    def test_activity_logger_privacy_omits_private_content_and_truncates(self):
        rec_id = uuid.uuid4()
        privacy_changes = {
            'title': 'Personal Life Journal',
            'note': 'This is confidential personal health information.',
            'journal_text': 'Detailed personal reflection that should never be stored in plaintext in the audit log.',
            'content': 'Large document body text...',
            'long_field': 'X' * 350,
        }
        log_entry = ActivityLogger.log(
            user=self.user,
            action='UPDATE',
            module_name='journal',
            record_id=rec_id,
            record_title='Personal Journal Entry',
            changes=privacy_changes
        )
        changes = log_entry.changes
        self.assertEqual(changes['title'], 'Personal Life Journal')
        self.assertIn('[PRIVATE_CONTENT_OMITTED', changes['note'])
        self.assertIn('[PRIVATE_CONTENT_OMITTED', changes['journal_text'])
        self.assertIn('[PRIVATE_CONTENT_OMITTED', changes['content'])
        self.assertTrue(changes['long_field'].endswith('... [TRUNCATED]'))

    def test_activity_logger_explicit_field_policy(self):
        rec_id = uuid.uuid4()
        changes = {
            'title': 'Task Title',
            'priority': 'HIGH',
            'internal_metadata': 'Confidential',
            'extra_blob': 'Omit me'
        }
        # Whitelist policy: only 'title' and 'priority' allowed
        log1 = ActivityLogger.log(
            user=self.user,
            action='UPDATE',
            module_name='tasks',
            record_id=rec_id,
            record_title='Task 1',
            changes=changes,
            allowed_fields=['title', 'priority']
        )
        self.assertEqual(log1.changes['title'], 'Task Title')
        self.assertEqual(log1.changes['priority'], 'HIGH')
        self.assertEqual(log1.changes['internal_metadata'], '[OMITTED]')
        self.assertEqual(log1.changes['extra_blob'], '[OMITTED]')

        # Blacklist policy: exclude 'internal_metadata'
        log2 = ActivityLogger.log(
            user=self.user,
            action='UPDATE',
            module_name='tasks',
            record_id=rec_id,
            record_title='Task 1',
            changes=changes,
            excluded_fields=['internal_metadata']
        )
        self.assertEqual(log2.changes['title'], 'Task Title')
        self.assertEqual(log2.changes['internal_metadata'], '[OMITTED]')
        self.assertEqual(log2.changes['extra_blob'], 'Omit me')

    def test_activity_logger_unauthenticated_user_ignored(self):
        rec_id = uuid.uuid4()
        entry = ActivityLogger.log(
            user=None,
            action='CREATE',
            module_name='notes',
            record_id=rec_id,
            record_title='Ignored'
        )
        self.assertIsNone(entry)
        self.assertEqual(ActivityLog.objects.count(), 0)

        anon = AnonymousUser()
        entry2 = ActivityLogger.log(
            user=anon,
            action='CREATE',
            module_name='notes',
            record_id=rec_id,
            record_title='Ignored'
        )
        self.assertIsNone(entry2)
        self.assertEqual(ActivityLog.objects.count(), 0)

    def test_activity_log_ordering(self):
        rec_id = uuid.uuid4()
        log1 = ActivityLogger.log(self.user, 'CREATE', 'tasks', rec_id, 'Task 1')
        ActivityLog.objects.filter(id=log1.id).update(timestamp=timezone.now() - timedelta(seconds=10))
        log2 = ActivityLogger.log(self.user, 'UPDATE', 'tasks', rec_id, 'Task 1 Updated')
        logs = list(ActivityLog.objects.filter(user=self.user))
        self.assertEqual(logs[0].action, 'UPDATE')
        self.assertEqual(logs[1].action, 'CREATE')


# ==============================================================================
# 3. RECYCLE BIN SERVICE TESTS (Single & Bulk Consistency)
# ==============================================================================

class RecycleBinServiceTestCase(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            email='bin_a@example.com',
            username='bin_a',
            password='Password123!'
        )
        self.user_b = User.objects.create_user(
            email='bin_b@example.com',
            username='bin_b',
            password='Password123!'
        )

    def test_retention_days_resolution_hierarchy(self):
        # 1. Global default fallback (30 days)
        days = RecycleBinService.get_retention_days(self.user_a, 'tasks')
        self.assertEqual(days, 30)

        # 2. User settings override (45 days)
        self.user_a.settings.recycle_bin_retention_days = 45
        self.user_a.settings.save()
        days = RecycleBinService.get_retention_days(self.user_a, 'tasks')
        self.assertEqual(days, 45)

        # 3. Module-specific policy override (60 days)
        ModuleRetentionPolicy.objects.create(
            user=self.user_a,
            module_name='tasks',
            retention_days=60
        )
        days = RecycleBinService.get_retention_days(self.user_a, 'tasks')
        self.assertEqual(days, 60)

        # Other module still uses user settings
        days_notes = RecycleBinService.get_retention_days(self.user_a, 'notes')
        self.assertEqual(days_notes, 45)

    def test_soft_delete_creates_bin_item_and_audit_log(self):
        tag = Tag.objects.create(user=self.user_a, name='Tag to Delete')
        bin_item = RecycleBinService.soft_delete(
            instance=tag,
            user=self.user_a,
            module_name='tasks',
            record_title='Tag to Delete'
        )

        tag.refresh_from_db()
        self.assertTrue(tag.is_deleted)
        self.assertIsNotNone(tag.deleted_at)

        self.assertIsNotNone(bin_item)
        self.assertEqual(bin_item.user, self.user_a)
        self.assertEqual(bin_item.module_name, 'tasks')
        self.assertEqual(bin_item.record_id, tag.id)
        self.assertEqual(bin_item.record_title, 'Tag to Delete')
        self.assertGreater(bin_item.purge_due_at, timezone.now())

        # Audit log entry created
        log = ActivityLog.objects.filter(user=self.user_a, action='DELETE').first()
        self.assertIsNotNone(log)
        self.assertEqual(log.record_id, tag.id)

    def test_bulk_soft_delete_service_consistency(self):
        t1 = Tag.objects.create(user=self.user_a, name='Batch Tag 1')
        t2 = Tag.objects.create(user=self.user_a, name='Batch Tag 2')

        count = RecycleBinService.bulk_soft_delete(
            queryset=Tag.objects.filter(id__in=[t1.id, t2.id]),
            user=self.user_a,
            module_name='tags',
            record_title_attr='name'
        )
        self.assertEqual(count, 2)

        t1.refresh_from_db()
        t2.refresh_from_db()
        self.assertTrue(t1.is_deleted)
        self.assertTrue(t2.is_deleted)

        # Both records have RecycleBinItem entries
        bin_items = RecycleBinItem.objects.filter(user=self.user_a, record_id__in=[t1.id, t2.id])
        self.assertEqual(bin_items.count(), 2)

        # Both records have DELETE ActivityLog entries
        logs = ActivityLog.objects.filter(user=self.user_a, record_id__in=[t1.id, t2.id], action='DELETE')
        self.assertEqual(logs.count(), 2)

    def test_restore_recovers_record_and_removes_bin_item(self):
        tag = Tag.objects.create(user=self.user_a, name='Tag To Restore')
        bin_item = RecycleBinService.soft_delete(tag, self.user_a, 'tasks')

        restored_instance = RecycleBinService.restore(bin_item, self.user_a)
        self.assertIsNotNone(restored_instance)
        restored_instance.refresh_from_db()
        self.assertFalse(restored_instance.is_deleted)
        self.assertIsNone(restored_instance.deleted_at)

        # Bin item was deleted
        self.assertFalse(RecycleBinItem.objects.filter(id=bin_item.id).exists())

        # Audit log RESTORE entry created
        restore_log = ActivityLog.objects.filter(user=self.user_a, action='RESTORE').first()
        self.assertIsNotNone(restore_log)
        self.assertEqual(restore_log.record_id, tag.id)

    def test_restore_wrong_user_raises_permission_error(self):
        tag = Tag.objects.create(user=self.user_a, name='User A Tag')
        bin_item = RecycleBinService.soft_delete(tag, self.user_a, 'tasks')

        with self.assertRaises(PermissionError):
            RecycleBinService.restore(bin_item, self.user_b)

    def test_permanent_delete_purges_record_and_bin_item(self):
        tag = Tag.objects.create(user=self.user_a, name='Permanent Delete Me')
        tag_id = tag.id
        bin_item = RecycleBinService.soft_delete(tag, self.user_a, 'tasks')

        RecycleBinService.permanent_delete(bin_item, self.user_a)

        # Permanently deleted from underlying table
        self.assertFalse(Tag.all_objects.filter(id=tag_id).exists())
        # Removed from bin
        self.assertFalse(RecycleBinItem.objects.filter(id=bin_item.id).exists())

        # Permanent deletion logged
        perm_log = ActivityLog.objects.filter(
            user=self.user_a,
            action='DELETE',
            changes__permanently_purged=True
        ).first()
        self.assertIsNotNone(perm_log)

    def test_permanent_delete_wrong_user_raises_permission_error(self):
        tag = Tag.objects.create(user=self.user_a, name='User A Tag')
        bin_item = RecycleBinService.soft_delete(tag, self.user_a, 'tasks')

        with self.assertRaises(PermissionError):
            RecycleBinService.permanent_delete(bin_item, self.user_b)

    def test_bulk_restore(self):
        t1 = Tag.objects.create(user=self.user_a, name='Bulk 1')
        t2 = Tag.objects.create(user=self.user_a, name='Bulk 2')
        b1 = RecycleBinService.soft_delete(t1, self.user_a, 'tasks')
        b2 = RecycleBinService.soft_delete(t2, self.user_a, 'tasks')

        count = RecycleBinService.bulk_restore(self.user_a, [b1.id, b2.id])
        self.assertEqual(count, 2)
        self.assertFalse(Tag.objects.filter(id__in=[t1.id, t2.id], is_deleted=True).exists())
        self.assertEqual(RecycleBinItem.objects.filter(user=self.user_a).count(), 0)

    def test_bulk_permanent_delete(self):
        t1 = Tag.objects.create(user=self.user_a, name='Bulk Purge 1')
        t2 = Tag.objects.create(user=self.user_a, name='Bulk Purge 2')
        b1 = RecycleBinService.soft_delete(t1, self.user_a, 'tasks')
        b2 = RecycleBinService.soft_delete(t2, self.user_a, 'tasks')

        count = RecycleBinService.bulk_permanent_delete(self.user_a, [b1.id, b2.id])
        self.assertEqual(count, 2)
        self.assertFalse(Tag.all_objects.filter(id__in=[t1.id, t2.id]).exists())
        self.assertEqual(RecycleBinItem.objects.filter(user=self.user_a).count(), 0)


# ==============================================================================
# 4. PURGE RECYCLE BIN MANAGEMENT COMMAND TESTS
# ==============================================================================

class PurgeRecycleBinCommandTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='purge@example.com',
            username='purge_user',
            password='Password123!'
        )
        # Create an expired item (purge_due_at in the past)
        self.expired_tag = Tag.objects.create(user=self.user, name='Expired Tag')
        self.expired_bin = RecycleBinService.soft_delete(self.expired_tag, self.user, 'notes')
        self.expired_bin.purge_due_at = timezone.now() - timedelta(days=2)
        self.expired_bin.save()

        # Create a fresh item (purge_due_at in the future)
        self.fresh_tag = Tag.objects.create(user=self.user, name='Fresh Tag')
        self.fresh_bin = RecycleBinService.soft_delete(self.fresh_tag, self.user, 'notes')
        self.fresh_bin.purge_due_at = timezone.now() + timedelta(days=20)
        self.fresh_bin.save()

    def test_purge_command_dry_run_does_not_delete(self):
        out = StringIO()
        call_command('purge_recycle_bin', '--dry-run', stdout=out)
        output = out.getvalue()

        self.assertIn('[DRY RUN] Found 1 items eligible for permanent purging', output)
        self.assertIn('Expired Tag', output)

        # Both records still exist
        self.assertTrue(RecycleBinItem.objects.filter(id=self.expired_bin.id).exists())
        self.assertTrue(RecycleBinItem.objects.filter(id=self.fresh_bin.id).exists())
        self.assertTrue(Tag.all_objects.filter(id=self.expired_tag.id).exists())

    def test_purge_command_execution_purges_only_expired(self):
        out = StringIO()
        call_command('purge_recycle_bin', stdout=out)
        output = out.getvalue()

        self.assertIn('Successfully purged 1 expired Recycle Bin records', output)

        # Expired item is completely gone
        self.assertFalse(RecycleBinItem.objects.filter(id=self.expired_bin.id).exists())
        self.assertFalse(Tag.all_objects.filter(id=self.expired_tag.id).exists())

        # Fresh item remains intact
        self.assertTrue(RecycleBinItem.objects.filter(id=self.fresh_bin.id).exists())
        self.assertTrue(Tag.all_objects.filter(id=self.fresh_tag.id).exists())


# ==============================================================================
# 5. SEARCH REGISTRY TESTS (Direct & Inherited Ownership Resolution)
# ==============================================================================

class SearchRegistryTestCase(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            email='search_a@example.com',
            username='search_a',
            password='Password123!'
        )
        self.user_b = User.objects.create_user(
            email='search_b@example.com',
            username='search_b',
            password='Password123!'
        )

    def test_search_finds_matching_records_direct_user(self):
        registry = SearchRegistry()
        registry.register(
            model_class=Tag,
            search_fields=['name'],
            title_field='name',
            url_name='common:recycle_bin',
            module_name='tags',
            badge_text='Tag'
        )

        Tag.objects.create(user=self.user_a, name='Architecture Blueprint')
        Tag.objects.create(user=self.user_a, name='Grocery Shopping List')

        results = registry.search(self.user_a, 'Architecture')
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['title'], 'Architecture Blueprint')
        self.assertEqual(results[0]['module'], 'tags')
        self.assertEqual(results[0]['badge'], 'Tag')

    def test_search_user_isolation_direct(self):
        registry = SearchRegistry()
        registry.register(
            model_class=Tag,
            search_fields=['name'],
            title_field='name',
            url_name='common:recycle_bin',
            module_name='tags',
            badge_text='Tag'
        )

        Tag.objects.create(user=self.user_a, name='Confidential Project')
        Tag.objects.create(user=self.user_b, name='Confidential Project')

        results_a = registry.search(self.user_a, 'Confidential')
        self.assertEqual(len(results_a), 1)

        results_b = registry.search(self.user_b, 'Confidential')
        self.assertEqual(len(results_b), 1)

    def test_search_nested_inherited_parent_ownership_resolution(self):
        # Test models whose ownership is inherited through a parent relation (user_field_path='parent__user')
        parent_a = Tag.objects.create(user=self.user_a, name='Parent User A')
        parent_b = Tag.objects.create(user=self.user_b, name='Parent User B')

        child_a = Tag.objects.create(user=self.user_a, parent=parent_a, name='Nested Child Phoenix')
        child_b = Tag.objects.create(user=self.user_b, parent=parent_b, name='Nested Child Phoenix')

        registry = SearchRegistry()
        registry.register(
            model_class=Tag,
            search_fields=['name'],
            title_field='name',
            url_name='common:recycle_bin',
            module_name='tags',
            user_field_path='parent__user',
            badge_text='NestedTag'
        )

        # User A only finds their child, even though both children share identical names
        results_a = registry.search(self.user_a, 'Phoenix')
        self.assertEqual(len(results_a), 1)
        self.assertEqual(results_a[0]['title'], 'Nested Child Phoenix')

        results_b = registry.search(self.user_b, 'Phoenix')
        self.assertEqual(len(results_b), 1)

    def test_search_ownership_resolver_callable(self):
        parent_a = Tag.objects.create(user=self.user_a, name='Parent Resolver A')
        parent_b = Tag.objects.create(user=self.user_b, name='Parent Resolver B')

        Tag.objects.create(user=self.user_a, parent=parent_a, name='Resolver Child Item')
        Tag.objects.create(user=self.user_b, parent=parent_b, name='Resolver Child Item')

        registry = SearchRegistry()
        registry.register(
            model_class=Tag,
            search_fields=['name'],
            title_field='name',
            url_name='common:recycle_bin',
            module_name='tags',
            ownership_resolver=lambda qs, user: qs.filter(parent__user=user),
            badge_text='CallableTag'
        )

        results = registry.search(self.user_a, 'Resolver')
        self.assertEqual(len(results), 1)

    def test_search_excludes_soft_deleted_records(self):
        registry = SearchRegistry()
        registry.register(
            model_class=Tag,
            search_fields=['name'],
            title_field='name',
            url_name='common:recycle_bin',
            module_name='tags',
            badge_text='Tag'
        )

        tag = Tag.objects.create(user=self.user_a, name='Active Searchable Tag')
        self.assertEqual(len(registry.search(self.user_a, 'Searchable')), 1)

        # Soft delete the tag -> must disappear from search
        tag.soft_delete()
        self.assertEqual(len(registry.search(self.user_a, 'Searchable')), 0)

    def test_search_query_too_short_or_empty(self):
        registry = SearchRegistry()
        registry.register(
            model_class=Tag,
            search_fields=['name'],
            title_field='name',
            url_name='common:recycle_bin',
            module_name='tags'
        )
        Tag.objects.create(user=self.user_a, name='Single Char Test')
        self.assertEqual(registry.search(self.user_a, 'S'), [])
        self.assertEqual(registry.search(self.user_a, '  '), [])
        self.assertEqual(registry.search(None, 'Valid Query'), [])


# ==============================================================================
# 6. TAG MODEL TESTS
# ==============================================================================

class TagModelTestCase(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            email='tag_a@example.com',
            username='tag_a',
            password='Password123!'
        )
        self.user_b = User.objects.create_user(
            email='tag_b@example.com',
            username='tag_b',
            password='Password123!'
        )

    def test_tag_creation_and_user_uniqueness(self):
        tag_a = Tag.objects.create(user=self.user_a, name='Urgent', color='#EF4444')
        self.assertEqual(str(tag_a), 'Urgent')
        self.assertEqual(tag_a.color, '#EF4444')

        # Different user can have a tag with the same name
        tag_b = Tag.objects.create(user=self.user_b, name='Urgent', color='#10B981')
        self.assertEqual(tag_b.name, 'Urgent')

        # Same user cannot create duplicate tag name
        with self.assertRaises(Exception):
            Tag.objects.create(user=self.user_a, name='Urgent', color='#000000')


# ==============================================================================
# 7. VIEWS & SECURITY TESTS
# ==============================================================================

class CommonViewsTestCase(TestCase):
    def setUp(self):
        self.client = Client()
        self.user_a = User.objects.create_user(
            email='view_a@example.com',
            username='view_a',
            password='Password123!'
        )
        self.user_b = User.objects.create_user(
            email='view_b@example.com',
            username='view_b',
            password='Password123!'
        )

    def test_login_required_redirects_unauthenticated(self):
        routes = [
            reverse('common:activity_log'),
            reverse('common:recycle_bin'),
            reverse('common:retention_settings'),
            reverse('common:global_search'),
        ]
        for url in routes:
            res = self.client.get(url)
            self.assertEqual(res.status_code, 302)
            self.assertIn(reverse('accounts:login'), res.url)

    def test_activity_log_view_filters_and_user_isolation(self):
        self.client.force_login(self.user_a)

        # Create logs for user A
        ActivityLogger.log(self.user_a, 'CREATE', 'tasks', uuid.uuid4(), 'User A Task')
        ActivityLogger.log(self.user_a, 'UPDATE', 'notes', uuid.uuid4(), 'User A Note')
        # Create log for user B
        ActivityLogger.log(self.user_b, 'CREATE', 'tasks', uuid.uuid4(), 'User B Task')

        # Default GET: user A only sees their 2 items
        res = self.client.get(reverse('common:activity_log'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'User A Task')
        self.assertContains(res, 'User A Note')
        self.assertNotContains(res, 'User B Task')

        # Filter by action
        res_action = self.client.get(reverse('common:activity_log') + '?action=CREATE')
        self.assertContains(res_action, 'User A Task')
        self.assertNotContains(res_action, 'User A Note')

        # Filter by module
        res_mod = self.client.get(reverse('common:activity_log') + '?module=notes')
        self.assertContains(res_mod, 'User A Note')
        self.assertNotContains(res_mod, 'User A Task')

        # Search query filter
        res_q = self.client.get(reverse('common:activity_log') + '?q=Task')
        self.assertContains(res_q, 'User A Task')
        self.assertNotContains(res_q, 'User A Note')

    def test_recycle_bin_view_and_user_isolation(self):
        tag_a = Tag.objects.create(user=self.user_a, name='Recycle Tag A')
        bin_a = RecycleBinService.soft_delete(tag_a, self.user_a, 'tasks')

        tag_b = Tag.objects.create(user=self.user_b, name='Recycle Tag B')
        bin_b = RecycleBinService.soft_delete(tag_b, self.user_b, 'tasks')

        self.client.force_login(self.user_a)
        res = self.client.get(reverse('common:recycle_bin'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Recycle Tag A')
        self.assertNotContains(res, 'Recycle Tag B')

    def test_recycle_bin_restore_view_post_only_and_idor_protection(self):
        tag_a = Tag.objects.create(user=self.user_a, name='Restore Me A')
        bin_a = RecycleBinService.soft_delete(tag_a, self.user_a, 'tasks')

        tag_b = Tag.objects.create(user=self.user_b, name='Restore Me B')
        bin_b = RecycleBinService.soft_delete(tag_b, self.user_b, 'tasks')

        self.client.force_login(self.user_a)

        # GET request rejected (require_POST)
        res_get = self.client.get(reverse('common:recycle_bin_restore', args=[bin_a.id]))
        self.assertEqual(res_get.status_code, 405)

        # IDOR attempt: User A tries to restore User B's bin item -> 404
        res_idor = self.client.post(reverse('common:recycle_bin_restore', args=[bin_b.id]))
        self.assertEqual(res_idor.status_code, 404)
        tag_b.refresh_from_db()
        self.assertTrue(tag_b.is_deleted)

        # Legitimate restore
        res_post = self.client.post(reverse('common:recycle_bin_restore', args=[bin_a.id]), follow=True)
        self.assertEqual(res_post.status_code, 200)
        tag_a.refresh_from_db()
        self.assertFalse(tag_a.is_deleted)

    def test_recycle_bin_delete_view_post_only_and_idor_protection(self):
        tag_a = Tag.objects.create(user=self.user_a, name='Delete Me A')
        bin_a = RecycleBinService.soft_delete(tag_a, self.user_a, 'tasks')

        tag_b = Tag.objects.create(user=self.user_b, name='Delete Me B')
        bin_b = RecycleBinService.soft_delete(tag_b, self.user_b, 'tasks')

        self.client.force_login(self.user_a)

        # GET request rejected (require_POST)
        res_get = self.client.get(reverse('common:recycle_bin_delete', args=[bin_a.id]))
        self.assertEqual(res_get.status_code, 405)

        # IDOR attempt: User A tries to delete User B's bin item -> 404
        res_idor = self.client.post(reverse('common:recycle_bin_delete', args=[bin_b.id]))
        self.assertEqual(res_idor.status_code, 404)
        self.assertTrue(Tag.all_objects.filter(id=tag_b.id).exists())

        # Legitimate permanent delete
        res_post = self.client.post(reverse('common:recycle_bin_delete', args=[bin_a.id]), follow=True)
        self.assertEqual(res_post.status_code, 200)
        self.assertFalse(Tag.all_objects.filter(id=tag_a.id).exists())

    def test_recycle_bin_bulk_actions(self):
        t1 = Tag.objects.create(user=self.user_a, name='Bulk Tag 1')
        t2 = Tag.objects.create(user=self.user_a, name='Bulk Tag 2')
        b1 = RecycleBinService.soft_delete(t1, self.user_a, 'tasks')
        b2 = RecycleBinService.soft_delete(t2, self.user_a, 'tasks')

        self.client.force_login(self.user_a)

        # Bulk restore
        res_restore = self.client.post(reverse('common:recycle_bin_bulk'), {
            'bulk_action': 'restore',
            'selected_items': [str(b1.id), str(b2.id)]
        }, follow=True)
        self.assertEqual(res_restore.status_code, 200)
        self.assertContains(res_restore, 'Successfully restored 2 items')
        t1.refresh_from_db()
        t2.refresh_from_db()
        self.assertFalse(t1.is_deleted)
        self.assertFalse(t2.is_deleted)

        # Soft delete again to test bulk permanent delete
        b1_new = RecycleBinService.soft_delete(t1, self.user_a, 'tasks')
        b2_new = RecycleBinService.soft_delete(t2, self.user_a, 'tasks')

        res_delete = self.client.post(reverse('common:recycle_bin_bulk'), {
            'bulk_action': 'delete',
            'selected_items': [str(b1_new.id), str(b2_new.id)]
        }, follow=True)
        self.assertEqual(res_delete.status_code, 200)
        self.assertContains(res_delete, 'Permanently deleted 2 items')
        self.assertFalse(Tag.all_objects.filter(id__in=[t1.id, t2.id]).exists())

    def test_retention_settings_view_get_and_post(self):
        self.client.force_login(self.user_a)

        # GET retention settings
        res_get = self.client.get(reverse('common:retention_settings'))
        self.assertEqual(res_get.status_code, 200)
        self.assertContains(res_get, 'Recycle Bin Retention Policies')

        # POST to set module retention
        res_post = self.client.post(reverse('common:retention_settings'), {
            'retention_tasks': '60',
            'retention_notes': '90',
            'retention_habits': '',  # clear / default
        }, follow=True)
        self.assertEqual(res_post.status_code, 200)
        self.assertContains(res_post, 'Module retention policies saved successfully')

        policy_tasks = ModuleRetentionPolicy.objects.get(user=self.user_a, module_name='tasks')
        self.assertEqual(policy_tasks.retention_days, 60)

        policy_notes = ModuleRetentionPolicy.objects.get(user=self.user_a, module_name='notes')
        self.assertEqual(policy_notes.retention_days, 90)

        self.assertFalse(ModuleRetentionPolicy.objects.filter(user=self.user_a, module_name='habits').exists())

    def test_quick_actions_component_in_base_without_keyboard_shortcuts(self):
        self.client.force_login(self.user_a)
        res = self.client.get(reverse('accounts:profile'))
        self.assertEqual(res.status_code, 200)
        # Verify quick actions modal exists in the rendered base template
        self.assertContains(res, 'id="quick-actions-modal"')
        self.assertContains(res, 'id="quick-actions-trigger"')
        self.assertContains(res, 'Quick Actions')

        # Verify no keyboard shortcuts are rendered in the template
        self.assertNotContains(res, 'Ctrl+K')
        self.assertNotContains(res, 'Cmd+K')


class RuntimeEnvAndHardeningTests(TestCase):
    def _run_settings_probe(self, script, extra_env=None):
        env = os.environ.copy()
        for key in ('DATABASE_URL', 'DIRECT_DATABASE_URL', 'TEST_DATABASE_URL', 'SECRET_KEY', 'DEBUG'):
            env[key] = ''
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, '-c', script],
            cwd=str(settings.BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
        )

    def test_check_runtime_env_local_sqlite_fallback_without_secrets(self):
        out = StringIO()
        err = StringIO()
        env_patch = {
            'DATABASE_URL': '',
            'DIRECT_DATABASE_URL': '',
            'TEST_DATABASE_URL': '',
        }
        with patch.dict(os.environ, env_patch, clear=False):
            call_command('check_runtime_env', stdout=out, stderr=err)

        output = out.getvalue()
        self.assertIn('DATABASE_URL: NOT CONFIGURED', output)
        self.assertIn('Local SQLite fallback is ACTIVE', output)
        self.assertIn('Production SQLite fallback: DISABLED', output)
        self.assertIn('Result: CONFIGURATION CHECK COMPLETED', output)
        self.assertNotIn(settings.SECRET_KEY, output)
        self.assertEqual(err.getvalue(), '')

    def test_check_runtime_env_mocked_neondb_masks_credentials(self):
        secret_db_pw = 'Sup3rS3cretNeonPw99'
        secret_direct_pw = 'D1r3ctNeonSecret88'
        secret_test_pw = 'T3stNeonSecret77'
        secret_app_key = 'mock-production-app-secret-value-123456'

        pooled_url = f'postgresql://neon_owner:{secret_db_pw}@ep-cool-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require'
        direct_url = f'postgresql://neon_owner:{secret_direct_pw}@ep-cool.us-east-2.aws.neon.tech/neondb?sslmode=require'
        test_url = f'postgresql://test_owner:{secret_test_pw}@ep-test.us-east-2.aws.neon.tech/testdb?sslmode=require'

        out = StringIO()
        err = StringIO()
        with override_settings(
            SECRET_KEY=secret_app_key,
            DEBUG=False,
            ALLOWED_HOSTS=['app.example.com'],
            CSRF_COOKIE_HTTPONLY=True,
        ):
            with patch.dict(
                settings.DATABASES,
                {'default': build_postgres_config(pooled_url)},
            ):
                with patch.dict(
                    os.environ,
                    {
                        'DATABASE_URL': pooled_url,
                        'DIRECT_DATABASE_URL': direct_url,
                        'TEST_DATABASE_URL': test_url,
                    },
                    clear=False,
                ):
                    call_command('check_runtime_env', stdout=out, stderr=err)

        output = out.getvalue() + err.getvalue()
        self.assertIn('DATABASE_URL: CONFIGURED', output)
        self.assertIn('Database provider: NeonDB', output)
        self.assertIn('Pooled (-pooler)', output)
        self.assertIn('SSL configuration: ENABLED (require)', output)
        self.assertIn('CONN_MAX_AGE=0, CONN_HEALTH_CHECKS=True', output)
        self.assertIn('DIRECT_DATABASE_URL: CONFIGURED', output)
        self.assertIn('ISOLATED POSTGRES (TEST_DATABASE_URL)', output)
        self.assertIn('Production CSRF HttpOnly cookie: ENABLED', output)
        self.assertIn('Result: CONFIGURATION CHECK COMPLETED', output)

        for secret_val in (
            secret_db_pw,
            secret_direct_pw,
            secret_test_pw,
            secret_app_key,
            'neon_owner',
            'test_owner',
            'ep-cool-pooler',
            pooled_url,
            direct_url,
            test_url,
        ):
            self.assertNotIn(secret_val, output)

    def test_check_runtime_env_rejects_invalid_urls_and_shared_test_db(self):
        fake_url = 'postgresql://u:NeverPrintMe@ep-x.neon.tech/db?sslmode=require'
        for bad_env in (
            {'DATABASE_URL': 'sqlite:///db.sqlite3'},
            {'DATABASE_URL': fake_url, 'TEST_DATABASE_URL': fake_url},
        ):
            out = StringIO()
            err = StringIO()
            with patch.dict(os.environ, bad_env, clear=False):
                with self.assertRaises(CommandError):
                    call_command('check_runtime_env', stdout=out, stderr=err)
            self.assertNotIn('NeverPrintMe', out.getvalue() + err.getvalue())

    def test_build_postgres_config_and_url_inspector(self):
        cfg = build_postgres_config('postgresql://dbuser:dbpass@ep-green-pooler.us-east-2.aws.neon.tech/appdb')
        self.assertEqual(cfg['ENGINE'], 'django.db.backends.postgresql')
        self.assertEqual(cfg['NAME'], 'appdb')
        self.assertEqual(cfg['HOST'], 'ep-green-pooler.us-east-2.aws.neon.tech')
        self.assertEqual(cfg['CONN_MAX_AGE'], 0)
        self.assertTrue(cfg['CONN_HEALTH_CHECKS'])
        self.assertEqual(cfg['OPTIONS'].get('sslmode'), 'require')

        meta = inspect_postgres_url('postgresql://dbuser:dbpass@ep-green.us-east-2.aws.neon.tech/appdb?sslmode=require')
        self.assertTrue(meta['is_neon'])
        self.assertFalse(meta['is_pooled'])
        self.assertTrue(meta['has_explicit_ssl_require'])

        with self.assertRaises(ValueError):
            inspect_postgres_url('sqlite:///db.sqlite3')

    def test_secret_redacting_log_formatter_masks_sensitive_data(self):
        formatter = SecretRedactingFormatter('%(levelname)s %(message)s')
        record = logging.LogRecord(
            name='apps',
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg='Failed connect postgresql://u:SecretPass42@ep-a.neon.tech/db?sslmode=require cloudinary://111:CloudSec@cld Bearer TokenSecret123456 password=InlineSecret99',
            args=(),
            exc_info=None,
        )
        formatted = formatter.format(record)
        self.assertNotIn('SecretPass42', formatted)
        self.assertNotIn('CloudSec', formatted)
        self.assertNotIn('TokenSecret123456', formatted)
        self.assertNotIn('InlineSecret99', formatted)
        self.assertIn('postgresql://***:***@ep-a.neon.tech/db', formatted)
        self.assertIn('cloudinary://***:***@cld', formatted)
        self.assertEqual(redact_secrets('clean text'), 'clean text')

    def test_production_and_local_settings_db_guards(self):
        # 1. Production refuses missing DATABASE_URL
        res_missing = self._run_settings_probe(
            "import importlib; importlib.import_module('config.settings.production')",
            extra_env={'SECRET_KEY': 'strong-prod-key-abc'},
        )
        self.assertNotEqual(res_missing.returncode, 0)
        self.assertIn('DATABASE_URL', res_missing.stderr)

        # 2. Production refuses SQLite URL
        res_sqlite = self._run_settings_probe(
            "import importlib; importlib.import_module('config.settings.production')",
            extra_env={'SECRET_KEY': 'strong-prod-key-abc', 'DATABASE_URL': 'sqlite:///db.sqlite3'},
        )
        self.assertNotEqual(res_sqlite.returncode, 0)

        # 3. Production refuses insecure SECRET_KEY outside collectstatic
        res_weak_key = self._run_settings_probe(
            "import importlib; importlib.import_module('config.settings.production')",
            extra_env={
                'SECRET_KEY': 'insecure-test-key',
                'DATABASE_URL': 'postgresql://u:p@ep-a-pooler.neon.tech/db?sslmode=require',
            },
        )
        self.assertNotEqual(res_weak_key.returncode, 0)

        # 4. Production refuses test runner without isolated TEST_DATABASE_URL
        res_unisolated_test = self._run_settings_probe(
            "import sys, importlib; sys.argv=['manage.py','test']; importlib.import_module('config.settings.production')",
            extra_env={
                'SECRET_KEY': 'strong-prod-key-abc',
                'DATABASE_URL': 'postgresql://u:p@ep-a-pooler.neon.tech/db?sslmode=require',
            },
        )
        self.assertNotEqual(res_unisolated_test.returncode, 0)

        # 5. Production valid runtime + migrate DIRECT_DATABASE_URL + CSRF_COOKIE_HTTPONLY=True
        res_valid = self._run_settings_probe(
            "import sys, json; sys.argv=['manage.py','migrate']; "
            "from config.settings import production as p; "
            "print(json.dumps({'debug': p.DEBUG, 'httpOnly': p.CSRF_COOKIE_HTTPONLY, "
            "'host': p.DATABASES['default']['HOST'], 'max_age': p.DATABASES['default']['CONN_MAX_AGE'], "
            "'health': p.DATABASES['default']['CONN_HEALTH_CHECKS'], "
            "'ssl': p.DATABASES['default']['OPTIONS'].get('sslmode')}))",
            extra_env={
                'SECRET_KEY': 'strong-prod-key-abc',
                'DATABASE_URL': 'postgresql://u:p@ep-a-pooler.neon.tech/db?sslmode=require',
                'DIRECT_DATABASE_URL': 'postgresql://u:p@ep-a.neon.tech/db?sslmode=require',
            },
        )
        self.assertEqual(res_valid.returncode, 0, msg=res_valid.stderr)
        self.assertIn('"debug": false', res_valid.stdout)
        self.assertIn('"httpOnly": true', res_valid.stdout)
        self.assertIn('"host": "ep-a.neon.tech"', res_valid.stdout)
        self.assertIn('"max_age": 0', res_valid.stdout)
        self.assertIn('"health": true', res_valid.stdout)
        self.assertIn('"ssl": "require"', res_valid.stdout)

        # 6. Local test mode isolates away from DATABASE_URL to local SQLite
        res_local_test = self._run_settings_probe(
            "import sys; sys.argv=['manage.py','test']; "
            "from config.settings import local as l; "
            "print(l.DATABASES['default']['ENGINE'])",
            extra_env={
                'SECRET_KEY': 'local-key',
                'DATABASE_URL': 'postgresql://u:p@ep-a-pooler.neon.tech/db?sslmode=require',
            },
        )
        self.assertEqual(res_local_test.returncode, 0, msg=res_local_test.stderr)
        self.assertIn('django.db.backends.sqlite3', res_local_test.stdout)

        # 7. Production parses ALLOWED_HOSTS / CSRF_TRUSTED_ORIGINS, allows blank VAPID_SUBJECT,
        #    keeps SECURE_PROXY_SSL_HEADER, and supports build-stage collectstatic without DB
        res_coolify = self._run_settings_probe(
            "import sys, json; sys.argv=['manage.py','collectstatic']; "
            "from config.settings import production as p; "
            "print(json.dumps({'hosts': p.ALLOWED_HOSTS, 'origins': p.CSRF_TRUSTED_ORIGINS, "
            "'proxy': list(p.SECURE_PROXY_SSL_HEADER), 'vapid_sub': p.VAPID_SUBJECT, "
            "'db_engine': p.DATABASES['default']['ENGINE']}))",
            extra_env={
                'SECRET_KEY': 'insecure-build-only-key',
                'ALLOWED_HOSTS': ' app.example.com , , api.example.com ',
                'CSRF_TRUSTED_ORIGINS': ' https://app.example.com/ , https://api.example.com ',
                'VAPID_SUBJECT': '',
            },
        )
        self.assertEqual(res_coolify.returncode, 0, msg=res_coolify.stderr)
        self.assertIn('"hosts": ["app.example.com", "api.example.com"]', res_coolify.stdout)
        self.assertIn('"origins": ["https://app.example.com", "https://api.example.com"]', res_coolify.stdout)
        self.assertIn('"proxy": ["HTTP_X_FORWARDED_PROTO", "https"]', res_coolify.stdout)
        self.assertIn('"vapid_sub": ""', res_coolify.stdout)
        self.assertIn('"db_engine": "django.db.backends.dummy"', res_coolify.stdout)

    def test_check_runtime_env_warns_cleanly_on_blank_vapid_subject_without_leaking_keys(self):
        out = StringIO()
        err = StringIO()
        secret_vapid_priv = 'FakePrivateKeyShouldNeverAppearInStdout'
        secret_cron = 'FakeCronTokenShouldNeverAppearInStdout'
        with override_settings(
            VAPID_PUBLIC_KEY='PublicVapidKey123',
            VAPID_PRIVATE_KEY=secret_vapid_priv,
            VAPID_SUBJECT='',
            INTERNAL_CRON_TOKEN=secret_cron,
        ):
            with patch.dict(os.environ, {'DATABASE_URL': ''}, clear=False):
                call_command('check_runtime_env', stdout=out, stderr=err)

        output = out.getvalue() + err.getvalue()
        self.assertIn('VAPID_SUBJECT: WARNING (NOT CONFIGURED)', output)
        self.assertIn('VAPID_SUBJECT is blank', output)
        self.assertIn('STATIC_URL: /static/', output)
        self.assertIn('STATIC_ROOT:', output)
        self.assertNotIn(secret_vapid_priv, output)
        self.assertNotIn(secret_cron, output)

    def test_production_staticfiles_entrypoint_and_runtime_env_checks(self):
        from pathlib import Path

        base_dir = Path(settings.BASE_DIR)
        start_sh = base_dir / 'start.sh'
        procfile = base_dir / 'Procfile'
        self.assertTrue(start_sh.is_file())
        start_bytes = start_sh.read_bytes()
        self.assertNotIn(b'\r', start_bytes)
        start_text = start_bytes.decode('utf-8')
        self.assertIn('config.settings.production', start_text)
        self.assertIn('collectstatic --noinput', start_text)
        self.assertIn('migrate --noinput', start_text)
        self.assertIn('exec gunicorn config.wsgi:application', start_text)
        self.assertIn('sh start.sh', procfile.read_text(encoding='utf-8'))

        # Production settings enforce WhiteNoise manifest storage, static root override, and Traefik host/origin defaults
        res_static = self._run_settings_probe(
            "import json; from config.settings import production as p; "
            "print(json.dumps({'url': p.STATIC_URL, 'root': str(p.STATIC_ROOT), "
            "'backend': p.STORAGES['staticfiles']['BACKEND'], "
            "'keep_unhashed': not p.WHITENOISE_KEEP_ONLY_HASHED_FILES, "
            "'hosts': p.ALLOWED_HOSTS, 'origins': p.CSRF_TRUSTED_ORIGINS}))",
            extra_env={
                'SECRET_KEY': 'strong-prod-key-abc',
                'DATABASE_URL': 'postgresql://u:p@ep-a-pooler.neon.tech/db?sslmode=require',
                'STATIC_ROOT': '/app/staticfiles',
            },
        )
        self.assertEqual(res_static.returncode, 0, msg=res_static.stderr)
        self.assertIn('"url": "/static/"', res_static.stdout)
        self.assertIn('staticfiles', res_static.stdout)
        self.assertIn('CompressedManifestStaticFilesStorage', res_static.stdout)
        self.assertIn('"keep_unhashed": true', res_static.stdout)
        self.assertIn('life.applytrackai.in', res_static.stdout)
        self.assertIn('https://life.applytrackai.in', res_static.stdout)

        # Missing collected STATIC_ROOT in production mode raises explicit check_runtime_env warning
        out = StringIO()
        err = StringIO()
        missing_root = base_dir / 'nonexistent_staticfiles_probe_dir'
        with override_settings(
            SECRET_KEY='strong-prod-key-abc',
            DEBUG=False,
            ALLOWED_HOSTS=['life.applytrackai.in'],
            STATIC_ROOT=missing_root,
            STATIC_URL='/static/',
            STORAGES={'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage'}},
            SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
            CSRF_TRUSTED_ORIGINS=['https://life.applytrackai.in'],
        ), patch.dict(
            os.environ,
            {
                'DJANGO_SETTINGS_MODULE': 'config.settings.production',
                'DATABASE_URL': 'postgresql://u:p@ep-a-pooler.neon.tech/db?sslmode=require',
            },
            clear=False,
        ):
            call_command('check_runtime_env', stdout=out, stderr=err)

        diag_out = out.getvalue()
        self.assertIn('Staticfiles directory: NOT COLLECTED YET', diag_out)
        self.assertIn('Reverse proxy SSL header: CONFIGURED', diag_out)
        self.assertIn('CSRF_TRUSTED_ORIGINS: 1 entries', diag_out)
        self.assertIn('does not exist yet', diag_out)
        self.assertIn('CONFIGURATION CHECK COMPLETED', diag_out)


class UnifiedAreasTagsViewTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(email='areas_a@example.com', username='areas_a', password='Password123!')
        self.user_b = User.objects.create_user(email='areas_b@example.com', username='areas_b', password='Password123!')
        self.client_a = Client()
        self.client_a.force_login(self.user_a)
        self.client_b = Client()
        self.client_b.force_login(self.user_b)

    def test_areas_crud_search_restore_and_cross_user_isolation(self):
        resp_create = self.client_a.post(reverse('common:areas'), {'name': 'Deep Focus', 'color': '#2E6F5E'})
        self.assertEqual(resp_create.status_code, 302)
        tag = Tag.objects.get(user=self.user_a, name='Deep Focus')

        resp_list = self.client_a.get(reverse('common:areas'), {'q': 'Deep'})
        self.assertEqual(resp_list.status_code, 200)
        self.assertContains(resp_list, 'Deep Focus')
        self.assertNotContains(self.client_b.get(reverse('common:areas')), 'Deep Focus')

        # Bob cannot delete Alice's Area/Tag
        self.assertEqual(self.client_b.post(reverse('common:area_delete', args=[tag.pk])).status_code, 404)
        self.assertTrue(Tag.objects.filter(pk=tag.pk, is_deleted=False).exists())

        # Alice deletes -> soft-deleted -> re-creating same name restores it cleanly
        self.assertEqual(self.client_a.post(reverse('common:area_delete', args=[tag.pk])).status_code, 302)
        tag.refresh_from_db()
        self.assertTrue(tag.is_deleted)

        self.client_a.post(reverse('common:areas'), {'name': 'Deep Focus', 'color': '#10B981'})
        tag.refresh_from_db()
        self.assertFalse(tag.is_deleted)
        self.assertEqual(tag.color, '#10B981')


class MobileFilterToggleMarkupTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='mobile_filter_u@example.com',
            username='mobile_filter_u',
            password='Password123!',
        )
        self.client.force_login(self.user)

    def test_sidebar_renders_single_unified_ideas_navigation_link(self):
        resp = self.client.get(reverse('tasks:list'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        sidebar_start = html.index('id="app-sidebar"')
        sidebar_end = html.index('id="mobile-drawer-backdrop"')
        sidebar_html = html[sidebar_start:sidebar_end]

        self.assertIn('<span>Ideas</span>', sidebar_html)
        self.assertNotIn('<span>Ideas Pipeline</span>', sidebar_html)
        self.assertNotIn('<span>All Ideas</span>', sidebar_html)
        self.assertNotIn('<span>Idea Categories</span>', sidebar_html)
        self.assertIn('<span>Finance</span>', sidebar_html)
        self.assertNotIn('<span>Finance Overview</span>', sidebar_html)
        self.assertNotIn('<span>Income &amp; Expenses</span>', sidebar_html)
        self.assertNotIn('<span>Budgets</span>', sidebar_html)
        self.assertNotIn('<span>Finance Categories</span>', sidebar_html)
        self.assertIn('<span>Study</span>', sidebar_html)
        self.assertNotIn('<span>Study Hub</span>', sidebar_html)
        self.assertNotIn('<span>Subjects &amp; Syllabus</span>', sidebar_html)
        self.assertNotIn('<span>Study Planner</span>', sidebar_html)
        self.assertNotIn('<span>Study Hours Log</span>', sidebar_html)
        self.assertIn('<span>Habits</span>', sidebar_html)
        self.assertNotIn('<span>Habit Analytics</span>', sidebar_html)
        self.assertIn('<span>Events</span>', sidebar_html)
        self.assertIn('<span>Reminders &amp; Alerts</span>', sidebar_html)
        self.assertNotIn('<span>Events Hub</span>', sidebar_html)
        self.assertNotIn('<span>All Events</span>', sidebar_html)
        self.assertIn('<span>Notes</span>', sidebar_html)
        self.assertNotIn('<span>Tags</span>', sidebar_html)
        self.assertNotIn(reverse('notes:tags'), sidebar_html)
        self.assertIn('<span>Areas &amp; Tags</span>', sidebar_html)
        self.assertNotIn('<span>Note Categories</span>', sidebar_html)
        self.assertIn('<span>Journal</span>', sidebar_html)
        self.assertNotIn('<span>Daily Journal</span>', sidebar_html)
        self.assertNotIn('<span>Journal By Date</span>', sidebar_html)

        # Group section headings replaced by subtle horizontal dividers
        self.assertNotIn('nav-group-label', sidebar_html)
        for group_label in (
            'Daily Flow',
            'Execution &amp; Goals',
            'Events &amp; Reminders',
            'Knowledge &amp; Study',
            'Personal Finance',
            'Workspace &amp; Tools',
        ):
            self.assertNotIn(group_label, sidebar_html)
        self.assertEqual(sidebar_html.count('class="nav-divider"'), 5)

        # Global Search sits directly after Today in the top group
        today_idx = sidebar_html.index('<span>Today</span>')
        search_idx = sidebar_html.index('<span>Global Search</span>')
        tasks_idx = sidebar_html.index('<span>Tasks &amp; Subtasks</span>')
        self.assertLess(today_idx, search_idx)
        self.assertLess(search_idx, tasks_idx)
        self.assertNotIn('nav-divider', sidebar_html[today_idx:search_idx])
        self.assertEqual(sidebar_html.count('<span>Global Search</span>'), 1)

    def test_mobile_filter_panels_collapsed_markup_and_active_counts_across_modules(self):
        unfiltered_urls = [
            reverse('tasks:list'),
            reverse('habits:list'),
            reverse('goals:list'),
            f"{reverse('events:dashboard')}?tab=all",
            f"{reverse('finance:dashboard')}?tab=transactions",
            f"{reverse('finance:dashboard')}?tab=debts",
            reverse('notes:list'),
            reverse('journal:list'),
            f"{reverse('study:dashboard')}?tab=subjects",
            f"{reverse('study:dashboard')}?tab=hours",
            reverse('calendarapp:view'),
            reverse('common:activity_log'),
        ]
        for url in unfiltered_urls:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, msg=f'Expected 200 for {url}')
            html = resp.content.decode('utf-8')
            self.assertIn('data-filter-collapsible', html, msg=f'Missing collapsible wrapper on {url}')
            self.assertIn('data-filter-toggle', html, msg=f'Missing mobile filter toggle on {url}')
            self.assertIn('aria-expanded="false"', html, msg=f'Expected collapsed default on {url}')
            self.assertIn('data-filter-panel', html, msg=f'Missing filter panel container on {url}')
            self.assertNotIn('data-filter-count=', html, msg=f'Unexpected active badge on unfiltered {url}')

        filtered_cases = [
            (reverse('tasks:list'), {'q': 'alpha', 'priority': 'HIGH'}, '2'),
            (reverse('habits:list'), {'q': 'run'}, '1'),
            (reverse('goals:list'), {'state': 'archived', 'sort': '-progress'}, '2'),
            (reverse('events:dashboard'), {'tab': 'all', 'timeframe': 'today', 'priority': 'HIGH'}, '2'),
            (reverse('notes:list'), {'q': 'arch', 'pinned': 'pinned'}, '2'),
            (reverse('journal:list'), {'q': 'focus', 'section': 'thoughts'}, '2'),
            (reverse('finance:dashboard'), {'tab': 'transactions', 'q': 'coffee', 'type': 'EXPENSE'}, '2'),
            (reverse('finance:dashboard'), {'tab': 'debts', 'type': 'LENT', 'status': 'UNPAID'}, '2'),
            (reverse('common:activity_log'), {'action': 'CREATE', 'q': 'Record'}, '2'),
            (reverse('calendarapp:view'), {'type': 'task'}, '1'),
            (reverse('study:dashboard'), {'tab': 'subjects', 'q': 'math'}, '1'),
            (reverse('study:dashboard'), {'tab': 'hours', 'period': 'weekly'}, '1'),
        ]
        for url, params, expected_count in filtered_cases:
            resp = self.client.get(url, params)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, f'data-filter-count="{expected_count}"', msg_prefix=f'{url} {params}')

