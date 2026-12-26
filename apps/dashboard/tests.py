import json
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.common.models import ActivityLog
from apps.events.services import EventService
from apps.finance.models import FinancialCategory, PaymentMethod
from apps.finance.services import FinanceService
from apps.goals.services import GoalService
from apps.habits.services import HabitService, get_user_today
from apps.journal.services import JournalService
from apps.notes.services import NoteService
from apps.tasks.services import TaskService

from .models import DashboardLayout
from .services import WIDGET_REGISTRY, DashboardService


User = get_user_model()


class DashboardTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            username='dash_a@example.com',
            email='dash_a@example.com',
            password='StrongPass!123',
        )
        self.user_b = User.objects.create_user(
            username='dash_b@example.com',
            email='dash_b@example.com',
            password='StrongPass!123',
        )
        self.today = get_user_today(self.user_a)

    def test_root_redirect_behavior(self):
        unauth_resp = self.client.get('/')
        self.assertRedirects(unauth_resp, reverse('accounts:login'), fetch_redirect_response=False)

        self.client.force_login(self.user_a)
        auth_resp = self.client.get('/')
        self.assertRedirects(auth_resp, reverse('dashboard:index'), fetch_redirect_response=False)

    def test_default_layout_registry_and_render_with_cross_user_isolation(self):
        # Create User A domain items across modules
        TaskService.create_task(self.user_a, title='User A Urgent Task', due_date=self.today, priority='HIGH')
        HabitService.create_habit(self.user_a, title='User A Morning Walk', frequency='DAILY', start_date=self.today)
        GoalService.create_goal(self.user_a, title='User A Savings Milestone', deadline=self.today + timedelta(days=30), progress_mode='MANUAL', initial_progress=45)
        EventService.create_event(self.user_a, title='User A Dentist Visit', date=self.today + timedelta(days=2))
        NoteService.create_note(self.user_a, title='User A Study Note', content='Algorithms recap')
        JournalService.create_entry(self.user_a, entry_date=self.today, title='User A Check-in', thoughts='Private journal body A')

        pm = PaymentMethod.objects.create(user=self.user_a, name='Cash A')
        cat = FinancialCategory.objects.create(user=self.user_a, name='Groceries A', category_type='EXPENSE')
        FinanceService.create_transaction(
            self.user_a, transaction_type='EXPENSE', amount=Decimal('450.00'), entry_date=self.today,
            category=cat, payment_method=pm, description='Vegetables A',
        )

        # Create User B confidential items across modules
        TaskService.create_task(self.user_b, title='USER_B_SECRET_TASK', due_date=self.today, priority='HIGH')
        NoteService.create_note(self.user_b, title='USER_B_SECRET_NOTE', content='Top secret note')
        EventService.create_event(self.user_b, title='USER_B_SECRET_EVENT', date=self.today)
        JournalService.create_entry(self.user_b, entry_date=self.today, title='USER_B_SECRET_JOURNAL', thoughts='Secret B prose')

        self.client.force_login(self.user_a)
        resp = self.client.get(reverse('dashboard:index'))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'modules/dashboard/index.html')

        html = resp.content.decode('utf-8')
        self.assertIn('User A Urgent Task', html)
        self.assertIn('User A Morning Walk', html)
        self.assertIn('User A Savings Milestone', html)
        self.assertIn('User A Dentist Visit', html)
        self.assertIn('User A Study Note', html)
        self.assertIn('User A Check-in', html)
        # Private journal reflection prose must not appear in summary card
        self.assertNotIn('Private journal body A', html)
        # Retired Steps prototype widget and routes stay removed
        self.assertNotIn('Hardware Validation Pending', html)
        self.assertNotIn('steps_progress', html)
        self.assertEqual(self.client.get('/steps/').status_code, 404)
        self.assertEqual(self.client.get('/steps/prototype/').status_code, 404)

        # Zero cross-user leakage
        self.assertNotIn('USER_B_SECRET_TASK', html)
        self.assertNotIn('USER_B_SECRET_NOTE', html)
        self.assertNotIn('USER_B_SECRET_EVENT', html)
        self.assertNotIn('USER_B_SECRET_JOURNAL', html)
        self.assertNotIn('Secret B prose', html)

    def test_save_reorder_resize_hide_and_reset_layout(self):
        self.client.force_login(self.user_a)
        default_keys = [w['key'] for w in WIDGET_REGISTRY]
        reversed_keys = list(reversed(default_keys))

        payload = {
            'version': 1,
            'widgets': [
                {
                    'key': k,
                    'visible': (k != 'finance_summary'),
                    'width': 12 if k == 'tasks_pending' else 6,
                    'order': idx,
                }
                for idx, k in enumerate(reversed_keys)
            ],
        }
        save_resp = self.client.post(
            reverse('dashboard:api_layout'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        self.assertEqual(save_resp.status_code, 200)
        body = save_resp.json()
        self.assertTrue(body['ok'])
        self.assertEqual([w['key'] for w in body['layout']['widgets']], reversed_keys)

        # User B retains default layout independently
        layout_b, customized_b = DashboardService.get_layout_for_user(self.user_b)
        self.assertFalse(customized_b)
        self.assertEqual([w['key'] for w in layout_b['widgets']], default_keys)

        # Reload renders customized attributes and ActivityLog recorded update
        get_resp = self.client.get(reverse('dashboard:index'))
        self.assertEqual(get_resp.status_code, 200)
        ordered_keys = [w['key'] for w in get_resp.context['widgets']]
        self.assertEqual(ordered_keys, reversed_keys)
        tasks_widget = next(w for w in get_resp.context['widgets'] if w['key'] == 'tasks_pending')
        fin_widget = next(w for w in get_resp.context['widgets'] if w['key'] == 'finance_summary')
        self.assertEqual(tasks_widget['width'], 12)
        self.assertFalse(fin_widget['visible'])
        self.assertTrue(ActivityLog.objects.filter(user=self.user_a, module_name='Dashboard').exists())

        # Reset restores default order, visibility, and default widths
        reset_resp = self.client.post(
            reverse('dashboard:api_reset'),
            data='{}',
            content_type='application/json',
        )
        self.assertEqual(reset_resp.status_code, 200)
        reset_data = reset_resp.json()
        self.assertTrue(reset_data['ok'])
        self.assertEqual([w['key'] for w in reset_data['layout']['widgets']], default_keys)
        fin_reset = next(w for w in reset_data['layout']['widgets'] if w['key'] == 'finance_summary')
        self.assertTrue(fin_reset['visible'])

    def test_invalid_layout_payloads_rejected_without_corrupting_saved_state(self):
        self.client.force_login(self.user_a)
        DashboardService.save_layout(self.user_a, {
            'widgets': [{'key': 'tasks_pending', 'visible': False, 'width': 12, 'order': 0}]
        })

        bad_payloads = [
            '{bad json',
            json.dumps([]),
            json.dumps({'widgets': []}),
            json.dumps({'widgets': [{'key': 'does_not_exist', 'visible': True, 'width': 6}]}),
            json.dumps({'widgets': [
                {'key': 'tasks_pending', 'visible': True, 'width': 6},
                {'key': 'tasks_pending', 'visible': False, 'width': 12},
            ]}),
            json.dumps({'widgets': [{'key': 'tasks_pending', 'visible': True, 'width': 4}]}),
            json.dumps({'widgets': [{'key': 'tasks_pending', 'visible': True, 'width': True}]}),
            json.dumps({'widgets': [{'key': 'tasks_pending', 'visible': 'yes', 'width': 6}]}),
            json.dumps({'widgets': [{'key': 'tasks_pending', 'visible': True, 'width': 6, 'order': -1}]}),
        ]

        for raw in bad_payloads:
            resp = self.client.post(reverse('dashboard:api_layout'), data=raw, content_type='application/json')
            self.assertEqual(resp.status_code, 400, f"Expected 400 for payload: {raw}")

        # Verify previously saved layout stayed intact
        stored = DashboardLayout.objects.get(user=self.user_a)
        tasks_cfg = next(w for w in stored.layout_config['widgets'] if w['key'] == 'tasks_pending')
        self.assertFalse(tasks_cfg['visible'])
        self.assertEqual(tasks_cfg['width'], 12)

    def test_legacy_retired_widget_keys_filtered_on_load_without_breaking_custom_layout(self):
        DashboardLayout.objects.create(
            user=self.user_a,
            layout_config={
                'version': 1,
                'widgets': [
                    {'key': 'routines_today', 'visible': True, 'width': 6, 'order': 0},
                    {'key': 'tasks_pending', 'visible': True, 'width': 12, 'order': 1},
                    {'key': 'time_tracking_summary', 'visible': True, 'width': 6, 'order': 2},
                    {'key': 'steps_progress', 'visible': True, 'width': 6, 'order': 3},
                ],
            },
        )
        self.client.force_login(self.user_a)
        resp = self.client.get(reverse('dashboard:index'))
        self.assertEqual(resp.status_code, 200)
        keys = [w['key'] for w in resp.context['widgets']]
        self.assertNotIn('routines_today', keys)
        self.assertNotIn('time_tracking_summary', keys)
        self.assertNotIn('steps_progress', keys)
        self.assertEqual(keys[0], 'tasks_pending')
        self.assertEqual(resp.context['widgets'][0]['width'], 12)
