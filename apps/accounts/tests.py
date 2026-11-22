from django.test import TestCase, Client
from django.urls import reverse
from django.contrib.auth import get_user_model
import json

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
