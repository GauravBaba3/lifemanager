from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

User = get_user_model()


class StepsPrototypeMilestoneTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='walker@example.com',
            username='walker',
            password='StrongPassword123!',
        )
        self.user.profile.stride_length_cm = 78.5
        self.user.profile.body_weight_kg = 70.0
        self.user.profile.save()
        self.user.settings.enable_wake_lock_default = True
        self.user.settings.save()

    def test_prototype_requires_login_and_renders_profile_defaults_cleanly(self):
        unauth = Client()
        resp_unauth = unauth.get(reverse('steps:prototype'))
        self.assertEqual(resp_unauth.status_code, 302)
        self.assertIn('/accounts/login/', resp_unauth.url)

        client = Client()
        client.force_login(self.user)
        resp = client.get(reverse('steps:prototype'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Real-Device Steps &amp; Sensor Prototype')
        self.assertContains(resp, '78.5')
        self.assertContains(resp, '70.0')
        self.assertContains(resp, 'steps-prototype.js')
        self.assertContains(resp, '100-Step Real-Device Test Protocol')
        self.assertContains(resp, 'Manual Fallback')

        # Dashboard root currently serves the Milestone 1 prototype cleanly
        resp_root = client.get(reverse('steps:dashboard'))
        self.assertEqual(resp_root.status_code, 200)
