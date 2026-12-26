from django.contrib.auth import get_user_model
from django.test import Client, TestCase

User = get_user_model()


class RetiredRoutinesRoutesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='retired_routines@example.com',
            username='retired_routines',
            password='Password123!',
        )
        self.client = Client()
        self.client.force_login(self.user)

    def test_routines_routes_return_404_after_retirement(self):
        for url in (
            '/routines/',
            '/routines/planner/',
            '/routines/schedules/',
            '/routines/templates/',
            '/routines/categories/',
        ):
            self.assertEqual(self.client.get(url).status_code, 404)
