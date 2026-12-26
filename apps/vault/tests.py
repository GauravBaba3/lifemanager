from django.contrib.auth import get_user_model
from django.test import Client, TestCase

User = get_user_model()


class RetiredVaultRoutesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='retired_vault@example.com',
            username='retired_vault',
            password='Password123!',
        )
        self.client = Client()
        self.client.force_login(self.user)

    def test_vault_routes_return_404_after_retirement(self):
        for url in (
            '/vault/',
            '/vault/files/upload/',
            '/vault/api/storage/',
        ):
            self.assertEqual(self.client.get(url).status_code, 404)
