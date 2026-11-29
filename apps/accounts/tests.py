import os
import re
from datetime import date, time
from pathlib import Path
from zoneinfo import ZoneInfo

from django.conf import settings as django_settings
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.contrib.auth import get_user_model
import json

from apps.events.services import EventReminderService

User = get_user_model()

class CustomUserModelTests(TestCase):
    def test_create_user_success(self):
        user = User.objects.create_user(
            email='test@example.com',
            username='testuser',
            password='StrongPassword123!',
            first_name='Gaurav',
            last_name='Kumar'
        )
        self.assertEqual(user.email, 'test@example.com')
        self.assertEqual(user.username, 'testuser')
        self.assertTrue(user.check_password('StrongPassword123!'))
        self.assertTrue(user.is_active)
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertEqual(user.full_name, 'Gaurav Kumar')

    def test_create_user_email_normalized(self):
        user = User.objects.create_user(
            email='USER@EXAMPLE.COM',
            username='user2',
            password='Password123!'
        )
        self.assertEqual(user.email, 'user@example.com')

    def test_create_user_missing_email(self):
        with self.assertRaises(ValueError):
            User.objects.create_user(email='', username='user', password='Password123!')

    def test_create_user_missing_username(self):
        with self.assertRaises(ValueError):
            User.objects.create_user(email='test@example.com', username='', password='Password123!')

    def test_create_superuser(self):
        admin = User.objects.create_superuser(
            email='admin@example.com',
            username='admin',
            password='AdminPassword123!'
        )
        self.assertTrue(admin.is_staff)
        self.assertTrue(admin.is_superuser)
        self.assertTrue(admin.is_active)

    def test_signals_create_profile_and_settings(self):
        user = User.objects.create_user(
            email='signal@example.com',
            username='signaluser',
            password='Password123!'
        )
        self.assertTrue(hasattr(user, 'profile'))
        self.assertTrue(hasattr(user, 'settings'))
        self.assertEqual(user.settings.theme, 'system')
        self.assertEqual(user.settings.timezone, 'Asia/Kolkata')
        self.assertEqual(user.settings.currency_symbol, '₹')
        self.assertIsNone(user.profile.body_weight_kg) # Optional body weight verified


class AuthenticationViewsTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(
            email='login@example.com',
            username='loginuser',
            password='SecretPassword123!',
            first_name='Test',
            last_name='User'
        )

    def test_login_page_renders_cleanly(self):
        response = self.client.get(reverse('accounts:login'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'modules/accounts/login.html')
        self.assertContains(response, 'Sign In to Your Account')

    def test_login_successful_with_email(self):
        response = self.client.post(reverse('accounts:login'), {
            'email': 'login@example.com',
            'password': 'SecretPassword123!'
        }, follow=True)
        self.assertTrue(response.context['user'].is_authenticated)
        self.assertRedirects(response, reverse('accounts:profile'))

    def test_login_case_insensitive_email(self):
        response = self.client.post(reverse('accounts:login'), {
            'email': 'LOGIN@EXAMPLE.COM',
            'password': 'SecretPassword123!'
        }, follow=True)
        self.assertTrue(response.context['user'].is_authenticated)

    def test_login_invalid_credentials(self):
        response = self.client.post(reverse('accounts:login'), {
            'email': 'login@example.com',
            'password': 'WrongPassword!'
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['user'].is_authenticated)
        self.assertContains(response, 'Invalid email address or password')

    def test_logout_view(self):
        self.client.login(username='login@example.com', password='SecretPassword123!')
        response = self.client.get(reverse('accounts:logout'), follow=True)
        self.assertFalse(response.context['user'].is_authenticated)
        self.assertRedirects(response, reverse('accounts:login'))

    def test_unauthenticated_user_redirected_to_login(self):
        response = self.client.get(reverse('accounts:profile'))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse('accounts:login')))


class ProfileAndSettingsViewsTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(
            email='owner@example.com',
            username='owner',
            password='Password123!',
            first_name='Owner',
            last_name='User'
        )
        self.client.login(username='owner@example.com', password='Password123!')

    def test_profile_view_render(self):
        response = self.client.get(reverse('accounts:profile'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'modules/accounts/profile.html')
        self.assertContains(response, 'owner@example.com')

    def test_profile_update(self):
        response = self.client.post(reverse('accounts:profile'), {
            'first_name': 'NewFirst',
            'last_name': 'NewLast',
            'stride_length_cm': '78.5',
            'body_weight_kg': '68.0',
            'bio': 'Updated bio notes.',
            'profile_picture_url': 'https://example.com/pic.png',
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.first_name, 'NewFirst')
        self.assertEqual(self.user.last_name, 'NewLast')
        self.assertEqual(float(self.user.profile.stride_length_cm), 78.5)
        self.assertEqual(float(self.user.profile.body_weight_kg), 68.0)
        self.assertEqual(self.user.profile.bio, 'Updated bio notes.')

    def test_settings_update(self):
        response = self.client.post(reverse('accounts:settings'), {
            'theme': 'dark',
            'timezone': 'Asia/Kolkata',
            'date_format': 'DD-MM-YYYY',
            'time_format': '24h',
            'first_day_of_week': 0, # Monday
            'currency_code': 'INR',
            'currency_symbol': '₹',
            'number_format': 'indian',
            'recycle_bin_retention_days': 45,
            'enable_wake_lock_default': True,
            'enable_browser_notifications': True,
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        self.user.settings.refresh_from_db()
        self.assertEqual(self.user.settings.theme, 'dark')
        self.assertEqual(self.user.settings.time_format, '24h')
        self.assertEqual(self.user.settings.recycle_bin_retention_days, 45)
        self.assertTrue(self.user.settings.enable_wake_lock_default)
        self.assertTrue(self.user.settings.enable_browser_notifications)

    def test_theme_toggle_api(self):
        response = self.client.post(
            reverse('accounts:theme_toggle'),
            data=json.dumps({'theme': 'dark'}),
            content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data.get('status'), 'ok')
        self.assertEqual(data.get('theme'), 'dark')
        self.user.settings.refresh_from_db()
        self.assertEqual(self.user.settings.theme, 'dark')

    def test_password_change(self):
        response = self.client.post(reverse('accounts:password_change'), {
            'old_password': 'Password123!',
            'new_password1': 'NewSuperPass456!',
            'new_password2': 'NewSuperPass456!',
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('NewSuperPass456!'))

    def test_user_isolation_between_accounts(self):
        """
        Verify that profile and settings views are strictly scoped to the authenticated
        session user, and one account cannot view or mutate another account's data.
        """
        other_user = User.objects.create_user(
            email='other@example.com',
            username='otheruser',
            password='OtherPassword123!',
            first_name='Other',
            last_name='Person'
        )
        other_user.profile.bio = "Confidential Other User Bio"
        other_user.profile.save()

        # When logged in as self.user, other user's info must never leak
        response = self.client.get(reverse('accounts:profile'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'other@example.com')
        self.assertNotContains(response, 'Confidential Other User Bio')

        # Submitting updates as self.user never alters other_user
        self.client.post(reverse('accounts:profile'), {
            'first_name': 'MyOwnerFirst',
            'last_name': 'MyOwnerLast',
            'stride_length_cm': '76.2',
            'bio': 'My own bio',
        })
        other_user.refresh_from_db()
        other_user.profile.refresh_from_db()
        self.assertEqual(other_user.profile.bio, "Confidential Other User Bio")
        self.assertEqual(other_user.first_name, "Other")
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "MyOwnerFirst")


class ProductionCSRFAJAXCompatibilityTests(TestCase):
    def _extract_meta_csrf(self, response):
        match = re.search(r'<meta name="csrf-token" content="([^"]*)"', response.content.decode('utf-8'))
        self.assertIsNotNone(match, 'Expected <meta name="csrf-token"> tag in rendered HTML response.')
        return match.group(1)

    def test_app_js_uses_meta_csrf_token_helper_instead_of_cookie(self):
        app_js = (Path(django_settings.BASE_DIR) / 'static' / 'js' / 'app.js').read_text(encoding='utf-8')
        self.assertIn('function getCsrfToken()', app_js)
        self.assertIn('meta[name="csrf-token"]', app_js)
        self.assertNotIn("getCookie('csrftoken')", app_js)
        self.assertIn("credentials: 'same-origin'", app_js)

    @override_settings(CSRF_COOKIE_HTTPONLY=True)
    def test_httponly_csrf_meta_token_login_theme_toggle_and_event_ack_with_enforced_checks(self):
        user = User.objects.create_user(
            email='csrfowner@example.com',
            username='csrfowner',
            password='Password123!',
            first_name='Csrf',
            last_name='Owner',
        )
        client = Client(enforce_csrf_checks=True)

        # Login page exposes valid meta CSRF token and HttpOnly CSRF cookie
        login_get = client.get(reverse('accounts:login'))
        self.assertEqual(login_get.status_code, 200)
        self.assertIn('csrftoken', login_get.cookies)
        self.assertTrue(login_get.cookies['csrftoken']['httponly'])

        login_token = self._extract_meta_csrf(login_get)
        self.assertNotIn(login_token, ('', 'NOTPROVIDED', 'undefined', 'null', django_settings.SECRET_KEY))

        # Standard form login succeeds with CSRF enforcement enabled
        login_post = client.post(
            reverse('accounts:login'),
            {
                'email': 'csrfowner@example.com',
                'password': 'Password123!',
                'csrfmiddlewaretoken': login_token,
            },
            follow=True,
        )
        self.assertEqual(login_post.status_code, 200)
        self.assertTrue(login_post.wsgi_request.user.is_authenticated)

        # Authenticated base page exposes meta token + HttpOnly cookie and works for AJAX POSTs
        profile_get = client.get(reverse('accounts:profile'))
        self.assertEqual(profile_get.status_code, 200)
        meta_token = self._extract_meta_csrf(profile_get)
        self.assertNotIn(meta_token, ('', 'NOTPROVIDED', 'undefined', 'null', django_settings.SECRET_KEY))

        # Missing or corrupted X-CSRFToken must still fail with 403
        bad_toggle_missing = client.post(
            reverse('accounts:theme_toggle'),
            data=json.dumps({'theme': 'dark'}),
            content_type='application/json',
        )
        self.assertEqual(bad_toggle_missing.status_code, 403)
        bad_toggle_undefined = client.post(
            reverse('accounts:theme_toggle'),
            data=json.dumps({'theme': 'dark'}),
            content_type='application/json',
            HTTP_X_CSRFTOKEN='undefined',
        )
        self.assertEqual(bad_toggle_undefined.status_code, 403)
        bad_toggle_notprovided = client.post(
            reverse('accounts:theme_toggle'),
            data=json.dumps({'theme': 'dark'}),
            content_type='application/json',
            HTTP_X_CSRFTOKEN='NOTPROVIDED',
        )
        self.assertEqual(bad_toggle_notprovided.status_code, 403)

        # Valid X-CSRFToken from <meta name="csrf-token"> succeeds cleanly
        ok_toggle = client.post(
            reverse('accounts:theme_toggle'),
            data=json.dumps({'theme': 'dark'}),
            content_type='application/json',
            HTTP_X_CSRFTOKEN=meta_token,
        )
        self.assertEqual(ok_toggle.status_code, 200)
        self.assertEqual(ok_toggle.json()['theme'], 'dark')
        user.settings.refresh_from_db()
        self.assertEqual(user.settings.theme, 'dark')

        # Event reminder acknowledge AJAX POST under CSRF_COOKIE_HTTPONLY=True also works with meta token
        from datetime import datetime
        utc = ZoneInfo('UTC')
        rem = EventReminderService.create_standalone_reminder(
            user=user,
            title='CSRF Acknowledge Smoke Test',
            scheduled_date=date(2026, 11, 29),
            scheduled_time=time(10, 0),
            reference_now=datetime(2026, 11, 29, 4, 0, tzinfo=utc),
        )
        EventReminderService.process_due_reminders(user=user, reference_now=datetime(2026, 11, 29, 4, 35, tzinfo=utc))

        bad_ack = client.post(reverse('events:api_acknowledge', args=[rem.pk]))
        self.assertEqual(bad_ack.status_code, 403)

        ok_ack = client.post(reverse('events:api_acknowledge', args=[rem.pk]), HTTP_X_CSRFTOKEN=meta_token)
        self.assertEqual(ok_ack.status_code, 200)
        self.assertEqual(ok_ack.json()['status'], 'ok')
        rem.refresh_from_db()
        self.assertEqual(rem.status, 'ACKNOWLEDGED')
