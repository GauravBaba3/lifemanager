import uuid
from datetime import timedelta
from io import StringIO

from django.test import TestCase, Client
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.utils import timezone
from django.core.management import call_command
from django.core.exceptions import ValidationError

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
)

User = get_user_model()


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

    def test_soft_deletable_model_methods(self):
        tag = Tag.objects.create(user=self.user_a, name='SoftDeleteTest')
        self.assertFalse(tag.is_deleted)
        self.assertIsNone(tag.deleted_at)

        # Soft delete
        tag.soft_delete()
        tag.refresh_from_db()
        self.assertTrue(tag.is_deleted)
        self.assertIsNotNone(tag.deleted_at)

        # Restore
        tag.restore()
        tag.refresh_from_db()
        self.assertFalse(tag.is_deleted)
        self.assertIsNone(tag.deleted_at)

        # Hard delete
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

        # Queryset soft delete
        qs.alive().delete()
        self.assertEqual(Tag.objects.all().count(), 0)
        self.assertEqual(Tag.objects.all_with_deleted().filter(is_deleted=True).count(), 3)

        # Queryset restore
        Tag.objects.all_with_deleted().restore()
        self.assertEqual(Tag.objects.all().count(), 3)

        # Queryset hard delete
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

    def test_user_scoped_clean_cross_user_validation(self):
        parent_a = Tag.objects.create(user=self.user_a, name='Parent A')
        parent_b = Tag.objects.create(user=self.user_b, name='Parent B')

        # Valid child pointing to same user's parent tag
        child_valid = Tag(user=self.user_a, parent=parent_a, name='Child Valid')
        try:
            child_valid.clean()
        except ValidationError:
            self.fail("clean() raised ValidationError unexpectedly for same-user parent tag.")

        # Invalid child pointing to another user's parent tag
        child_invalid = Tag(user=self.user_a, parent=parent_b, name='Child Invalid')
        with self.assertRaises(ValidationError) as ctx:
            child_invalid.clean()
        self.assertIn('parent', ctx.exception.message_dict)


# ==============================================================================
# 2. ACTIVITY LOGGER TESTS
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
        self.assertEqual(changes['nested']['safe_field'], 42)
        self.assertEqual(changes['nested']['secret_token'], '[REDACTED]')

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
# 3. RECYCLE BIN SERVICE TESTS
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
# 5. SEARCH REGISTRY TESTS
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
        self.custom_registry = SearchRegistry()
        self.custom_registry.register(
            model_class=Tag,
            search_fields=['name'],
            title_field='name',
            url_name='common:recycle_bin',
            module_name='tags',
            badge_text='Tag'
        )

    def test_search_finds_matching_records(self):
        Tag.objects.create(user=self.user_a, name='Architecture')
        Tag.objects.create(user=self.user_a, name='Grocery')

        results = self.custom_registry.search(self.user_a, 'Architecture')
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['title'], 'Architecture')
        self.assertEqual(results[0]['module'], 'tags')
        self.assertEqual(results[0]['badge'], 'Tag')

    def test_search_user_isolation(self):
        # Both users have items with identical name
        Tag.objects.create(user=self.user_a, name='Confidential')
        Tag.objects.create(user=self.user_b, name='Confidential')

        results_a = self.custom_registry.search(self.user_a, 'Confidential')
        self.assertEqual(len(results_a), 1)

        results_b = self.custom_registry.search(self.user_b, 'Confidential')
        self.assertEqual(len(results_b), 1)

    def test_search_query_too_short_or_empty(self):
        Tag.objects.create(user=self.user_a, name='Single Char Test')
        self.assertEqual(self.custom_registry.search(self.user_a, 'S'), [])
        self.assertEqual(self.custom_registry.search(self.user_a, '  '), [])
        self.assertEqual(self.custom_registry.search(None, 'Valid Query'), [])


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

    def test_quick_actions_component_in_base(self):
        self.client.force_login(self.user_a)
        res = self.client.get(reverse('accounts:profile'))
        self.assertEqual(res.status_code, 200)
        # Verify quick actions modal exists in the rendered base template
        self.assertContains(res, 'id="quick-actions-modal"')
        self.assertContains(res, 'Quick Actions')
