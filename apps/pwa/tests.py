from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

User = get_user_model()


class PWARemainingShellTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            username='pwa_a@example.com',
            email='pwa_a@example.com',
            password='Password123!',
        )
        self.client = Client()

    def test_manifest_service_worker_scope_and_retired_sync_routes(self):
        m_resp = self.client.get(reverse('pwa_manifest'))
        self.assertEqual(m_resp.status_code, 200)
        self.assertEqual(m_resp['Content-Type'], 'application/manifest+json')
        manifest = m_resp.json()
        self.assertEqual(manifest['start_url'], '/dashboard/')
        self.assertEqual(manifest['scope'], '/')
        self.assertGreaterEqual(len(manifest['icons']), 2)

        sw_resp = self.client.get(reverse('pwa_sw'))
        self.assertEqual(sw_resp.status_code, 200)
        self.assertIn('application/javascript', sw_resp['Content-Type'])
        sw_body = sw_resp.content.decode('utf-8')
        self.assertEqual(sw_resp['Service-Worker-Allowed'], '/')
        self.assertIn("self.addEventListener('push'", sw_body)
        self.assertIn("self.addEventListener('notificationclick'", sw_body)
        self.assertNotIn('offline-sync.js', sw_body)
        self.assertNotIn('/vault/', sw_body)
        self.assertNotIn('/routines/', sw_body)
        for protected_prefix in ('/finance/', '/notes/', '/journal/', '/accounts/', '/events/', '/dashboard/', '/calendar/', '/common/'):
            self.assertIn(f"'{protected_prefix}'", sw_body)

        # Offline queue sync endpoints and Vault/Routines offline UI are retired
        self.client.force_login(self.user_a)
        self.assertEqual(self.client.post('/pwa/api/sync/', data='{}', content_type='application/json').status_code, 404)

    def test_offline_shell_is_tenant_neutral_even_when_authenticated(self):
        self.client.force_login(self.user_a)
        resp = self.client.get(reverse('pwa_offline'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('You are currently offline', html)
        self.assertNotIn('pwa_a@example.com', html)
