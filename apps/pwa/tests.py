import json
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.common.models import ActivityLog
from apps.habits.services import get_user_today
from apps.journal.models import JournalEntry
from apps.notes.models import Note
from apps.tasks.services import TaskService

from .models import OfflineSyncReceipt
from .services import MAX_BATCH_SIZE, OFFLINE_RECEIPT_TTL_DAYS, PWAService


User = get_user_model()


class PWAManifestServiceWorkerAndOfflineTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            username='pwa_a@example.com',
            email='pwa_a@example.com',
            password='StrongPass!123',
        )
        self.user_b = User.objects.create_user(
            username='pwa_b@example.com',
            email='pwa_b@example.com',
            password='StrongPass!123',
        )

    def test_manifest_and_service_worker_security_headers_and_exclusions(self):
        m_resp = self.client.get(reverse('pwa_manifest'))
        self.assertEqual(m_resp.status_code, 200)
        self.assertIn('application/manifest+json', m_resp['Content-Type'])
        manifest = json.loads(m_resp.content.decode('utf-8'))
        self.assertEqual(manifest['theme_color'], '#1F4D3A')
        self.assertEqual(manifest['background_color'], '#F7F5F0')
        self.assertEqual(manifest['start_url'], '/dashboard/')
        self.assertTrue(len(manifest['icons']) >= 3)

        sw_resp = self.client.get(reverse('pwa_sw'))
        self.assertEqual(sw_resp.status_code, 200)
        self.assertEqual(sw_resp['Service-Worker-Allowed'], '/')
        self.assertIn('no-cache', sw_resp['Cache-Control'])
        sw_code = sw_resp.content.decode('utf-8')
        for protected_prefix in ('/vault/', '/finance/', '/notes/', '/journal/', '/accounts/', '/events/', '/dashboard/', '/calendar/', '/common/'):
            self.assertIn(protected_prefix, sw_code)
        self.assertIn("request.mode === 'navigate'", sw_code)

    def test_offline_shell_is_tenant_neutral_even_when_authenticated(self):
        self.client.force_login(self.user_a)
        resp = self.client.get(reverse('pwa_offline'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('You are currently offline', html)
        self.assertNotIn('pwa_a@example.com', html)

    def test_offline_sync_idempotent_replay_conflict_ttl_and_cross_user_isolation(self):
        self.client.force_login(self.user_a)
        today = get_user_today(self.user_a)
        task_a = TaskService.create_task(self.user_a, title='Offline Completable Task', due_date=today)
        task_b = TaskService.create_task(self.user_b, title='User B Private Task', due_date=today)

        mut_note = str(uuid.uuid4())
        mut_journal = str(uuid.uuid4())
        mut_task = str(uuid.uuid4())
        mut_cross_user = str(uuid.uuid4())
        mut_expired = str(uuid.uuid4())
        mut_uuid1 = str(uuid.uuid1())

        stale_ts = (timezone.now() - timedelta(days=OFFLINE_RECEIPT_TTL_DAYS + 2)).isoformat()
        payload = {
            'items': [
                {
                    'client_mutation_id': mut_note,
                    'action_type': 'NOTE_CREATE',
                    'payload': {'title': 'Offline Captured Note', 'content': 'Saved during outage.'},
                },
                {
                    'client_mutation_id': mut_journal,
                    'action_type': 'JOURNAL_CREATE',
                    'payload': {'entry_date': today.isoformat(), 'title': 'Offline Entry', 'thoughts': 'Clear mind.'},
                },
                {
                    'client_mutation_id': mut_task,
                    'action_type': 'TASK_COMPLETE',
                    'payload': {'target_id': str(task_a.pk), 'expected_updated_at': task_a.updated_at.isoformat()},
                },
                {
                    'client_mutation_id': mut_cross_user,
                    'action_type': 'TASK_COMPLETE',
                    'payload': {'target_id': str(task_b.pk)},
                },
                {
                    'client_mutation_id': mut_expired,
                    'action_type': 'NOTE_CREATE',
                    'queued_at': stale_ts,
                    'payload': {'title': 'Expired Draft', 'content': 'Too old.'},
                },
                {
                    'client_mutation_id': mut_uuid1,
                    'action_type': 'NOTE_CREATE',
                    'payload': {'title': 'Bad UUID', 'content': 'Should fail'},
                },
            ]
        }

        resp = self.client.post(reverse('pwa:api_sync'), data=json.dumps(payload), content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body['ok'])
        self.assertEqual(body['applied_count'], 3)

        by_id = {r['client_mutation_id']: r for r in body['results']}
        self.assertEqual(by_id[mut_note]['status'], 'applied')
        self.assertEqual(by_id[mut_journal]['status'], 'applied')
        self.assertEqual(by_id[mut_task]['status'], 'applied')
        self.assertEqual(by_id[mut_cross_user]['status'], 'conflict')
        self.assertEqual(by_id[mut_expired]['status'], 'expired')
        self.assertEqual(by_id[mut_uuid1]['status'], 'error')

        task_a.refresh_from_db()
        task_b.refresh_from_db()
        self.assertEqual(task_a.status, 'COMPLETED')
        self.assertEqual(task_b.status, 'PENDING')
        self.assertEqual(Note.objects.filter(user=self.user_a, title='Offline Captured Note').count(), 1)
        self.assertEqual(JournalEntry.objects.filter(user=self.user_a, title='Offline Entry').count(), 1)
        self.assertTrue(ActivityLog.objects.filter(user=self.user_a, module_name='PWA').exists())

        # Replaying the exact same UUIDv4 returns duplicate_ignored without creating duplicates
        replay_resp = self.client.post(
            reverse('pwa:api_sync'),
            data=json.dumps({'items': [payload['items'][0]]}),
            content_type='application/json',
        )
        self.assertEqual(replay_resp.status_code, 200)
        self.assertEqual(replay_resp.json()['applied_count'], 0)
        self.assertEqual(replay_resp.json()['results'][0]['status'], 'duplicate_ignored')
        self.assertEqual(Note.objects.filter(user=self.user_a, title='Offline Captured Note').count(), 1)

        # User B can safely use the same UUIDv4 namespace without colliding with User A
        self.client.force_login(self.user_b)
        b_resp = self.client.post(
            reverse('pwa:api_sync'),
            data=json.dumps({'items': [{
                'client_mutation_id': mut_note,
                'action_type': 'NOTE_CREATE',
                'payload': {'title': 'User B Note', 'content': 'Isolated tenant receipt'},
            }]}),
            content_type='application/json',
        )
        self.assertEqual(b_resp.status_code, 200)
        self.assertEqual(b_resp.json()['applied_count'], 1)
        self.assertEqual(Note.objects.filter(user=self.user_b, title='User B Note').count(), 1)

    def test_optimistic_conflict_when_server_task_updated_and_batch_limit_and_receipt_purge(self):
        self.client.force_login(self.user_a)
        today = get_user_today(self.user_a)
        task_a = TaskService.create_task(self.user_a, title='Modified Task', due_date=today)
        old_stamp = (task_a.updated_at - timedelta(seconds=10)).isoformat()

        resp = self.client.post(
            reverse('pwa:api_sync'),
            data=json.dumps({
                'items': [{
                    'client_mutation_id': str(uuid.uuid4()),
                    'action_type': 'TASK_COMPLETE',
                    'payload': {'target_id': str(task_a.pk), 'expected_updated_at': old_stamp},
                }]
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['results'][0]['status'], 'conflict')
        task_a.refresh_from_db()
        self.assertEqual(task_a.status, 'PENDING')

        # Over-sized batch (> MAX_BATCH_SIZE) rejected
        oversize = [{'client_mutation_id': str(uuid.uuid4()), 'action_type': 'NOTE_CREATE'} for _ in range(MAX_BATCH_SIZE + 1)]
        over_resp = self.client.post(
            reverse('pwa:api_sync'),
            data=json.dumps({'items': oversize}),
            content_type='application/json',
        )
        self.assertEqual(over_resp.status_code, 400)

        # Old expired receipt gets purged automatically
        expired_mut = uuid.uuid4()
        OfflineSyncReceipt.objects.create(
            user=self.user_a,
            client_mutation_id=expired_mut,
            action_type='NOTE_CREATE',
            status='APPLIED',
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        PWAService.purge_expired_receipts(user=self.user_a)
        self.assertFalse(OfflineSyncReceipt.objects.filter(client_mutation_id=expired_mut).exists())
