from datetime import date, timedelta
from decimal import Decimal
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.common.models import ActivityLog, RecycleBinItem
from apps.common.services import RecycleBinService, search_registry
from apps.habits.services import get_user_today

from .models import (
    DEFAULT_PAYMENT_METHODS,
    Budget,
    DebtRecord,
    DebtRepayment,
    FinancialCategory,
    PaymentMethod,
    SavingsContribution,
    SavingsGoal,
    Transaction,
)
from .services import FinanceService
from .utils import format_indian_number, format_inr, get_month_bounds, get_week_bounds

User = get_user_model()


def _create_user(username, email, first_name='Test', last_name='User', first_day=0, tz='Asia/Kolkata'):
    user = User.objects.create_user(
        username=username,
        email=email,
        password='Password123!',
        first_name=first_name,
        last_name=last_name,
    )
    user.settings.first_day_of_week = first_day
    user.settings.timezone = tz
    user.settings.save()
    return user


class INRFormattingAndDateBoundsTests(TestCase):
    def test_indian_number_and_inr_formatting(self):
        self.assertEqual(format_indian_number(Decimal('0.00')), '0.00')
        self.assertEqual(format_inr(Decimal('0.00')), '₹0.00')
        self.assertEqual(format_inr(Decimal('500')), '₹500.00')
        self.assertEqual(format_inr(Decimal('1250')), '₹1,250.00')
        self.assertEqual(format_inr(Decimal('125000')), '₹1,25,000.00')
        self.assertEqual(format_inr(Decimal('12500000.5')), '₹1,25,00,000.50')
        self.assertEqual(format_inr(Decimal('-12345.60')), '-₹12,345.60')
        self.assertEqual(format_inr(Decimal('125000'), include_symbol=False), '1,25,000.00')

    def test_week_bounds_honors_monday_saturday_sunday_starts(self):
        # 2026-11-26 is Thursday
        thursday = date(2026, 11, 26)
        self.assertEqual(get_week_bounds(thursday, first_day_of_week=0), (date(2026, 11, 23), date(2026, 11, 29)))
        self.assertEqual(get_week_bounds(thursday, first_day_of_week=6), (date(2026, 11, 22), date(2026, 11, 28)))
        self.assertEqual(get_week_bounds(thursday, first_day_of_week=5), (date(2026, 11, 21), date(2026, 11, 27)))

    def test_month_bounds_leap_and_standard(self):
        self.assertEqual(get_month_bounds(date(2024, 2, 15)), (date(2024, 2, 1), date(2024, 2, 29)))
        self.assertEqual(get_month_bounds(date(2026, 11, 26)), (date(2026, 11, 1), date(2026, 11, 30)))


class FinanceDomainAndLifecycleTests(TestCase):
    def setUp(self):
        self.user = _create_user('fin_user', 'fin_user@example.com')
        self.other = _create_user('fin_other', 'fin_other@example.com')
        FinanceService.ensure_default_payment_methods(self.user)
        FinanceService.ensure_default_payment_methods(self.other)

    def test_default_payment_methods_and_custom_method_deletion_preserves_snapshot(self):
        methods = list(PaymentMethod.objects.filter(user=self.user).values_list('name', flat=True))
        for default_name in DEFAULT_PAYMENT_METHODS:
            self.assertIn(default_name, methods)

        # Idempotent seeding
        created_again = FinanceService.ensure_default_payment_methods(self.user)
        self.assertEqual(created_again, [])

        custom = FinanceService.create_payment_method(self.user, 'ICICI RuPay')
        with self.assertRaises(ValidationError):
            FinanceService.create_payment_method(self.user, 'icici rupay')

        food = FinanceService.create_category(self.user, 'Groceries', 'EXPENSE', color='#F97316')
        tx = FinanceService.create_transaction(
            self.user, 'EXPENSE', Decimal('1450.00'), entry_date=date(2026, 11, 26),
            category=food, payment_method=custom, description='Vegetables & dairy',
        )

        # Cross-user deletion blocked
        with self.assertRaises(PermissionError):
            FinanceService.delete_payment_method(self.other, custom)

        # Delete payment method cleanly preserves snapshot on historical transaction
        FinanceService.delete_payment_method(self.user, custom)
        tx.refresh_from_db()
        self.assertIsNone(tx.payment_method)
        self.assertEqual(tx.payment_method_name_snapshot, 'ICICI RuPay')
        self.assertEqual(tx.effective_payment_method, 'ICICI RuPay')

    def test_category_creation_mismatch_rejection_and_safe_deletion_with_reassignment(self):
        salary = FinanceService.create_category(self.user, 'Salary', 'INCOME', description='Monthly payroll', color='#10B981')
        dining = FinanceService.create_category(self.user, 'Dining Out', 'EXPENSE', color='#EF4444')
        food = FinanceService.create_category(self.user, 'Food & Groceries', 'EXPENSE', color='#F59E0B')

        # Duplicate category same name & type rejected (case-insensitive)
        with self.assertRaises(ValidationError):
            FinanceService.create_category(self.user, 'salary', 'INCOME')

        # Same name allowed across INCOME vs EXPENSE
        misc_inc = FinanceService.create_category(self.user, 'Bonus', 'INCOME')
        misc_exp = FinanceService.create_category(self.user, 'Bonus', 'EXPENSE')
        self.assertEqual(misc_inc.category_type, 'INCOME')
        self.assertEqual(misc_exp.category_type, 'EXPENSE')

        # Category type mismatch rejected for Transaction
        with self.assertRaises(ValidationError):
            FinanceService.create_transaction(self.user, 'INCOME', Decimal('5000.00'), category=dining)
        with self.assertRaises(ValidationError):
            FinanceService.create_transaction(self.user, 'EXPENSE', Decimal('500.00'), category=salary)

        upi = PaymentMethod.objects.get(user=self.user, name='UPI')
        tx1 = FinanceService.create_transaction(self.user, 'EXPENSE', Decimal('850.00'), date(2026, 11, 20), category=dining, payment_method=upi)
        tx2 = FinanceService.create_transaction(self.user, 'EXPENSE', Decimal('1200.00'), date(2026, 11, 21), category=misc_exp, payment_method=upi)
        b1 = FinanceService.create_budget(self.user, Decimal('5000.00'), period_type='MONTHLY', category=dining, anchor_date=date(2026, 11, 1))

        # Reassignment target of wrong type rejected
        with self.assertRaises(ValidationError):
            FinanceService.delete_category(self.user, dining, reassign_to=salary)

        # Reassign dining -> food
        FinanceService.delete_category(self.user, dining, reassign_to=food)
        tx1.refresh_from_db()
        b1.refresh_from_db()
        self.assertEqual(tx1.category, food)
        self.assertEqual(tx1.effective_category_name, 'Food & Groceries')
        self.assertEqual(b1.category, food)

        # Delete without reassignment sets category=None & retains snapshots
        FinanceService.delete_category(self.user, misc_exp)
        tx2.refresh_from_db()
        self.assertIsNone(tx2.category)
        self.assertEqual(tx2.category_name_snapshot, 'Bonus')
        self.assertEqual(tx2.effective_category_name, 'Bonus')

    def test_transaction_validation_update_soft_delete_and_analytics_windows(self):
        salary = FinanceService.create_category(self.user, 'Salary', 'INCOME', color='#10B981')
        rent = FinanceService.create_category(self.user, 'Housing & Rent', 'EXPENSE', color='#EF4444')
        food = FinanceService.create_category(self.user, 'Groceries', 'EXPENSE', color='#F97316')
        upi = PaymentMethod.objects.get(user=self.user, name='UPI')
        bank = PaymentMethod.objects.get(user=self.user, name='Net Banking')

        for invalid in [Decimal('0.00'), Decimal('-100.00')]:
            with self.assertRaises(ValidationError):
                FinanceService.create_transaction(self.user, 'EXPENSE', invalid)

        tx_inc = FinanceService.create_transaction(
            self.user, 'INCOME', Decimal('125000.00'), date(2026, 11, 1), category=salary, payment_method=bank, description='November Payroll'
        )
        tx_rent = FinanceService.create_transaction(
            self.user, 'EXPENSE', Decimal('24000.00'), date(2026, 11, 5), category=rent, payment_method=upi, description='Apartment Rent'
        )
        tx_food = FinanceService.create_transaction(
            self.user, 'EXPENSE', Decimal('6500.00'), date(2026, 11, 20), category=food, payment_method=upi, description='Monthly Ration'
        )

        # Update tx_food amount
        FinanceService.update_transaction(self.user, tx_food, amount=Decimal('7500.00'))

        analytics = FinanceService.get_financial_analytics(self.user, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(analytics['total_income'], Decimal('125000.00'))
        self.assertEqual(analytics['formatted_income'], '₹1,25,000.00')
        self.assertEqual(analytics['total_expenses'], Decimal('31500.00'))
        self.assertEqual(analytics['formatted_expenses'], '₹31,500.00')
        self.assertEqual(analytics['net_cash_flow'], Decimal('93500.00'))
        self.assertEqual(analytics['formatted_net'], '₹93,500.00')
        self.assertEqual(analytics['highest_expense_category']['name'], 'Housing & Rent')
        self.assertEqual(analytics['payment_method_breakdown'][0]['name'], 'UPI')

        # Daily subset (Nov 20 only)
        daily = FinanceService.get_financial_analytics(self.user, date(2026, 11, 20), date(2026, 11, 20))
        self.assertEqual(daily['total_income'], Decimal('0.00'))
        self.assertEqual(daily['total_expenses'], Decimal('7500.00'))

        # Soft delete & restore
        FinanceService.delete_transaction(self.user, tx_rent)
        after_del = FinanceService.get_financial_analytics(self.user, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(after_del['total_expenses'], Decimal('7500.00'))

        rb_item = RecycleBinItem.objects.get(user=self.user, module_name='finance', record_id=tx_rent.pk)
        RecycleBinService.restore(rb_item, self.user)
        after_restore = FinanceService.get_financial_analytics(self.user, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(after_restore['total_expenses'], Decimal('31500.00'))

        # Cross-user transaction access rejected
        with self.assertRaises(PermissionError):
            FinanceService.update_transaction(self.other, tx_inc, amount=Decimal('1.00'))
        with self.assertRaises(PermissionError):
            FinanceService.delete_transaction(self.other, tx_inc)

    def test_weekly_and_monthly_budgets_honor_user_first_day_and_trends(self):
        sunday_user = _create_user('sun_user', 'sun@example.com', first_day=6)
        sat_user = _create_user('sat_user', 'sat@example.com', first_day=5)
        groceries = FinanceService.create_category(sunday_user, 'Groceries', 'EXPENSE')

        # Anchor 2026-11-26 (Thursday); for Sunday start: Nov 22 -> Nov 28
        b_sun = FinanceService.create_budget(
            sunday_user, Decimal('3000.00'), period_type='WEEKLY', category=groceries, anchor_date=date(2026, 11, 26)
        )
        self.assertEqual((b_sun.start_date, b_sun.end_date), (date(2026, 11, 22), date(2026, 11, 28)))

        # Saturday start: Nov 21 -> Nov 27
        b_sat = FinanceService.create_budget(
            sat_user, Decimal('5000.00'), period_type='WEEKLY', anchor_date=date(2026, 11, 26)
        )
        self.assertEqual((b_sat.start_date, b_sat.end_date), (date(2026, 11, 21), date(2026, 11, 27)))

        # Duplicate budget for same scope & period rejected
        with self.assertRaises(ValidationError):
            FinanceService.create_budget(
                sunday_user, Decimal('4000.00'), period_type='WEEKLY', category=groceries, anchor_date=date(2026, 11, 25)
            )

        # Income category cannot have budget
        inc_cat = FinanceService.create_category(sunday_user, 'Dividends', 'INCOME')
        with self.assertRaises(ValidationError):
            FinanceService.create_budget(sunday_user, Decimal('1000.00'), category=inc_cat)

        # Previous week expense (Nov 15 - Nov 21) = 1200; current week (Nov 22 - Nov 28) = 3500 -> OVER BUDGET
        FinanceService.create_transaction(sunday_user, 'EXPENSE', Decimal('1200.00'), date(2026, 11, 18), category=groceries)
        FinanceService.create_transaction(sunday_user, 'EXPENSE', Decimal('2100.00'), date(2026, 11, 23), category=groceries)
        FinanceService.create_transaction(sunday_user, 'EXPENSE', Decimal('1400.00'), date(2026, 11, 26), category=groceries)

        ev = FinanceService.evaluate_budget(sunday_user, b_sun)
        self.assertEqual(ev['actual_spent'], Decimal('3500.00'))
        self.assertEqual(ev['remaining'], Decimal('-500.00'))
        self.assertTrue(ev['is_over_budget'])
        self.assertEqual(ev['prev_spent'], Decimal('1200.00'))
        self.assertEqual(ev['trend_delta'], Decimal('2300.00'))
        self.assertTrue(ev['trend_up'])

        # Budget notes privacy redaction in ActivityLogger
        log = ActivityLog.objects.filter(user=sunday_user, module_name='finance', record_id=b_sun.pk).first()
        self.assertIsNotNone(log)
        self.assertIn('[PRIVATE_CONTENT_OMITTED', str(log.changes.get('allocated_amount', '')))

    def test_savings_goals_and_contributions_never_count_as_income(self):
        salary = FinanceService.create_category(self.user, 'Salary', 'INCOME')
        FinanceService.create_transaction(self.user, 'INCOME', Decimal('80000.00'), date(2026, 11, 1), category=salary)

        emergency = FinanceService.create_savings_goal(
            self.user, 'Emergency Reserve Fund', Decimal('150000.00'), is_emergency_fund=True, description='6 months runway'
        )
        laptop = FinanceService.create_savings_goal(
            self.user, 'MacBook Pro Fund', Decimal('120000.00'), target_date=date(2027, 6, 1)
        )

        c1 = FinanceService.add_savings_contribution(self.user, emergency, Decimal('50000.00'), date(2026, 11, 5), 'Bonus allocation')
        c2 = FinanceService.add_savings_contribution(self.user, emergency, Decimal('100000.00'), date(2026, 11, 15), 'FD maturity')
        c3 = FinanceService.add_savings_contribution(self.user, laptop, Decimal('35000.00'), date(2026, 11, 20), 'Monthly transfer')

        emergency.refresh_from_db()
        laptop.refresh_from_db()
        self.assertEqual(emergency.cached_current_amount, Decimal('150000.00'))
        self.assertTrue(emergency.is_completed)
        self.assertEqual(laptop.cached_current_amount, Decimal('35000.00'))
        self.assertFalse(laptop.is_completed)

        # Must NOT create Transaction rows and must NOT inflate Income P&L
        self.assertEqual(Transaction.objects.filter(user=self.user, transaction_type='INCOME').count(), 1)
        analytics = FinanceService.get_financial_analytics(self.user, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(analytics['total_income'], Decimal('80000.00'))
        self.assertEqual(analytics['total_expenses'], Decimal('0.00'))
        self.assertEqual(analytics['period_savings_total'], Decimal('185000.00'))
        self.assertEqual(analytics['emergency_saved'], Decimal('150000.00'))

        # Deleting a contribution recalculates goal balance & unmarks completed
        FinanceService.delete_savings_contribution(self.user, c2)
        emergency.refresh_from_db()
        self.assertEqual(emergency.cached_current_amount, Decimal('50000.00'))
        self.assertFalse(emergency.is_completed)

        # PROTECT blocks hard purge while contributions exist; deletion requires soft-delete first
        with self.assertRaises(PermissionError):
            FinanceService.add_savings_contribution(self.other, laptop, Decimal('100.00'))
        with self.assertRaises(PermissionError):
            FinanceService.delete_savings_contribution(self.other, c1)

    def test_debt_records_append_only_partial_repayments_and_overpayment_guard(self):
        lent = FinanceService.create_debt(
            self.user, 'LENT', 'Rohan Sharma', Decimal('25000.00'),
            entry_date=date(2026, 10, 10), due_date=date(2026, 12, 15), description='Medical emergency help'
        )
        borrowed = FinanceService.create_debt(
            self.user, 'BORROWED', 'Vikram Mehta', Decimal('10000.00'),
            entry_date=date(2026, 11, 1), due_date=date(2026, 11, 20), description='Short term travel advance'
        )
        self.assertEqual(lent.status, 'UNPAID')
        self.assertEqual(lent.cached_outstanding_balance, Decimal('25000.00'))

        # Append partial repayments without overwriting earlier rows
        r1 = FinanceService.add_debt_repayment(self.user, lent, Decimal('10000.00'), date(2026, 11, 1), 'First UPI tranche')
        lent.refresh_from_db()
        self.assertEqual(lent.status, 'PARTIALLY_PAID')
        self.assertEqual(lent.cached_outstanding_balance, Decimal('15000.00'))

        r2 = FinanceService.add_debt_repayment(self.user, lent, Decimal('7500.00'), date(2026, 11, 15), 'Second UPI tranche')
        lent.refresh_from_db()
        self.assertEqual(lent.status, 'PARTIALLY_PAID')
        self.assertEqual(lent.cached_outstanding_balance, Decimal('7500.00'))
        self.assertEqual(lent.repayments.count(), 2)
        self.assertEqual(set(lent.repayments.values_list('pk', flat=True)), {r1.pk, r2.pk})

        # Overpayment strictly rejected
        with self.assertRaises(ValidationError):
            FinanceService.add_debt_repayment(self.user, lent, Decimal('7500.01'), date(2026, 11, 20))

        # Editing original_amount below total repaid rejected
        with self.assertRaises(ValidationError):
            FinanceService.update_debt(self.user, lent, original_amount=Decimal('17000.00'))

        # Final repayment closes debt to PAID
        FinanceService.add_debt_repayment(self.user, lent, Decimal('7500.00'), date(2026, 11, 25), 'Final settlement')
        lent.refresh_from_db()
        self.assertEqual(lent.status, 'PAID')
        self.assertEqual(lent.cached_outstanding_balance, Decimal('0.00'))

        # Debt repayments MUST NOT create P&L Income/Expense transactions
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 0)
        analytics = FinanceService.get_financial_analytics(self.user, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(analytics['total_income'], Decimal('0.00'))
        self.assertEqual(analytics['total_expenses'], Decimal('0.00'))
        self.assertEqual(analytics['lent_outstanding'], Decimal('0.00'))
        self.assertEqual(analytics['borrowed_outstanding'], Decimal('10000.00'))
        self.assertEqual(analytics['period_repaid'], Decimal('25000.00'))

        # Deleting a repayment reverts PAID -> PARTIALLY_PAID cleanly
        FinanceService.delete_debt_repayment(self.user, r2)
        lent.refresh_from_db()
        self.assertEqual(lent.status, 'PARTIALLY_PAID')
        self.assertEqual(lent.cached_outstanding_balance, Decimal('7500.00'))

        # Overdue check on unpaid past due borrowed debt
        with patch('apps.finance.models.get_user_today', return_value=date(2026, 11, 26)):
            self.assertTrue(borrowed.is_overdue)
            self.assertFalse(lent.is_overdue)

        # Cross-user debt repayment / deletion blocked
        with self.assertRaises(PermissionError):
            FinanceService.add_debt_repayment(self.other, borrowed, Decimal('500.00'))
        with self.assertRaises(PermissionError):
            FinanceService.delete_debt(self.other, borrowed)


class FinancePrivacySearchAndViewsTests(TestCase):
    def setUp(self):
        self.user = _create_user('priv_user', 'priv_user@example.com')
        self.other = _create_user('priv_other', 'priv_other@example.com')
        FinanceService.ensure_default_payment_methods(self.user)
        FinanceService.ensure_default_payment_methods(self.other)
        self.client.force_login(self.user)

    def test_activity_logger_and_recycle_bin_privacy_isolation(self):
        salary = FinanceService.create_category(self.user, 'Salary', 'INCOME')
        tx = FinanceService.create_transaction(
            self.user, 'INCOME', Decimal('98765.43'), date(2026, 11, 26),
            category=salary, description='SecretExecutiveBonus99',
        )
        goal = FinanceService.create_savings_goal(
            self.user, 'SecretHousePurchase99', Decimal('4500000.00'), description='Private Downpayment Vault'
        )
        FinanceService.add_savings_contribution(self.user, goal, Decimal('77777.00'), date(2026, 11, 26), 'PrivateTranche99')
        debt = FinanceService.create_debt(
            self.user, 'LENT', 'SecretDebtorAmit99', Decimal('33333.00'),
            entry_date=date(2026, 11, 26), description='ConfidentialLoanTerms99',
        )
        FinanceService.add_debt_repayment(self.user, debt, Decimal('11111.00'), date(2026, 11, 26), 'PrivateUpiRef99')

        # Soft delete everything to verify RecycleBinItem record_title also omits private details
        FinanceService.delete_transaction(self.user, tx)
        FinanceService.delete_savings_goal(self.user, goal)
        FinanceService.delete_debt(self.user, debt)

        forbidden_secrets = [
            '98765.43',
            'SecretExecutiveBonus99',
            'SecretHousePurchase99',
            '4500000.00',
            '77777.00',
            'PrivateTranche99',
            'SecretDebtorAmit99',
            '33333.00',
            'ConfidentialLoanTerms99',
            '11111.00',
            'PrivateUpiRef99',
        ]
        logs = list(ActivityLog.objects.filter(user=self.user, module_name='finance'))
        self.assertGreaterEqual(len(logs), 6)
        for log in logs:
            serialized = json.dumps(log.changes) + ' ' + log.record_title
            for secret in forbidden_secrets:
                self.assertNotIn(secret, serialized, msg=f"Sensitive token '{secret}' leaked in ActivityLog: {serialized}")

        rb_items = list(RecycleBinItem.objects.filter(user=self.user, module_name='finance'))
        self.assertEqual(len(rb_items), 3)
        for item in rb_items:
            for secret in forbidden_secrets:
                self.assertNotIn(secret, item.record_title, msg=f"Sensitive token '{secret}' leaked in RecycleBinItem: {item.record_title}")

    def test_search_registry_user_isolation_and_soft_delete_hiding(self):
        cat_u1 = FinanceService.create_category(self.user, 'Consulting', 'INCOME')
        cat_u2 = FinanceService.create_category(self.other, 'Consulting', 'INCOME')

        FinanceService.create_transaction(self.user, 'INCOME', Decimal('15000.00'), date(2026, 11, 26), category=cat_u1, description='AlphaSearchToken')
        tx_other = FinanceService.create_transaction(self.other, 'INCOME', Decimal('25000.00'), date(2026, 11, 26), category=cat_u2, description='AlphaSearchToken')
        goal_u1 = FinanceService.create_savings_goal(self.user, 'AlphaDreamCar', Decimal('800000.00'))
        debt_u1 = FinanceService.create_debt(self.user, 'BORROWED', 'AlphaLender', Decimal('5000.00'))

        results_u1 = search_registry.search(self.user, 'Alpha')
        titles_u1 = [r['title'] for r in results_u1]
        self.assertTrue(any('Consulting' in t for t in titles_u1))
        self.assertIn('AlphaDreamCar', titles_u1)
        self.assertTrue(any('AlphaLender' in t for t in titles_u1))

        # User 2 must only see User 2's record, never User 1's AlphaDreamCar or AlphaLender
        results_u2 = search_registry.search(self.other, 'Alpha')
        titles_u2 = [r['title'] for r in results_u2]
        self.assertNotIn('AlphaDreamCar', titles_u2)
        self.assertFalse(any('AlphaLender' in t for t in titles_u2))

        # Soft-deleting debt_u1 removes it from search results
        FinanceService.delete_debt(self.user, debt_u1)
        after_del_u1 = search_registry.search(self.user, 'Alpha')
        self.assertFalse(any('AlphaLender' in r['title'] for r in after_del_u1))
        self.assertIsNotNone(tx_other.pk)

    def test_http_crud_workflows_and_cross_user_404_isolation(self):
        # 1. Unified Finance workspace tabs render cleanly with INR currency
        resp = self.client.get(reverse('finance:dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '₹')
        self.assertContains(resp, 'finance-record-entry-modal')
        self.assertContains(resp, 'id="finance-budgets"')

        for tab in ['transactions', 'savings', 'debts', 'categories', 'unknown_fallback']:
            r = self.client.get(reverse('finance:dashboard'), {'tab': tab})
            self.assertEqual(r.status_code, 200)

        # 2. Create Category via HTTP POST
        cat_resp = self.client.post(
            reverse('finance:category_create'),
            {'name': 'Freelance Web', 'category_type': 'INCOME', 'description': 'Client retainers', 'color': '#10B981', 'icon': 'briefcase'},
            follow=True,
        )
        self.assertEqual(cat_resp.status_code, 200)
        inc_cat = FinancialCategory.objects.get(user=self.user, name='Freelance Web')

        # 3. Create Expense category & Payment method via HTTP POST
        exp_cat = FinanceService.create_category(self.user, 'Utilities', 'EXPENSE', color='#F59E0B')
        pm_resp = self.client.post(reverse('finance:payment_methods'), {'name': 'Kotak UPI'}, follow=True)
        self.assertEqual(pm_resp.status_code, 200)
        kotak = PaymentMethod.objects.get(user=self.user, name='Kotak UPI')

        # 4. Create Transaction via HTTP POST
        tx_resp = self.client.post(
            reverse('finance:transaction_create'),
            {
                'transaction_type': 'EXPENSE',
                'amount': '4250.50',
                'date': '2026-11-26',
                'category': str(exp_cat.pk),
                'payment_method': str(kotak.pk),
                'description': 'Electricity and Fiber Bill',
            },
            follow=True,
        )
        self.assertEqual(tx_resp.status_code, 200)
        tx = Transaction.objects.get(user=self.user, description='Electricity and Fiber Bill')
        self.assertEqual(tx.amount, Decimal('4250.50'))
        self.assertContains(self.client.get(reverse('finance:transaction_detail', kwargs={'pk': tx.pk})), '₹4,250.50')

        # 5. Create Budget via HTTP POST (blank dates resolved automatically)
        bud_resp = self.client.post(
            reverse('finance:budget_create'),
            {'category': str(exp_cat.pk), 'period_type': 'MONTHLY', 'allocated_amount': '10000.00', 'notes': 'Monthly bills cap'},
            follow=True,
        )
        self.assertEqual(bud_resp.status_code, 200)
        budget = Budget.objects.get(user=self.user, category=exp_cat)
        self.assertContains(self.client.get(reverse('finance:budgets'), follow=True), '₹4,250.50')

        # 6. Create Savings Goal + Contribute via HTTP POST
        sav_resp = self.client.post(
            reverse('finance:savings_create'),
            {'name': 'Home Downpayment', 'target_amount': '500000.00', 'is_emergency_fund': False, 'description': 'Long term'},
            follow=True,
        )
        self.assertEqual(sav_resp.status_code, 200)
        goal = SavingsGoal.objects.get(user=self.user, name='Home Downpayment')

        contrib_resp = self.client.post(
            reverse('finance:savings_contribute', kwargs={'pk': goal.pk}),
            {'amount': '25000.00', 'date': '2026-11-26', 'description': 'Initial deposit'},
            follow=True,
        )
        self.assertEqual(contrib_resp.status_code, 200)
        goal.refresh_from_db()
        self.assertEqual(goal.cached_current_amount, Decimal('25000.00'))

        # 7. Create Debt + Repay via HTTP POST
        debt_resp = self.client.post(
            reverse('finance:debt_create'),
            {'debt_type': 'LENT', 'person_name': 'Neha Kapoor', 'original_amount': '15000.00', 'date': '2026-11-20', 'due_date': '2026-12-20', 'description': 'Conference flight'},
            follow=True,
        )
        self.assertEqual(debt_resp.status_code, 200)
        debt = DebtRecord.objects.get(user=self.user, person_name='Neha Kapoor')

        rep_resp = self.client.post(
            reverse('finance:debt_repay', kwargs={'pk': debt.pk}),
            {'amount': '5000.00', 'date': '2026-11-26', 'description': 'Part 1'},
            follow=True,
        )
        self.assertEqual(rep_resp.status_code, 200)
        debt.refresh_from_db()
        self.assertEqual(debt.status, 'PARTIALLY_PAID')
        self.assertEqual(debt.cached_outstanding_balance, Decimal('10000.00'))

        # Overpayment HTTP POST redirects with error flash & keeps balance unchanged
        over_resp = self.client.post(
            reverse('finance:debt_repay', kwargs={'pk': debt.pk}),
            {'amount': '12000.00', 'date': '2026-11-26', 'description': 'Too much'},
            follow=True,
        )
        self.assertEqual(over_resp.status_code, 200)
        self.assertContains(over_resp, 'exceeds remaining outstanding balance')
        debt.refresh_from_db()
        self.assertEqual(debt.cached_outstanding_balance, Decimal('10000.00'))

        # 8. Cross-user 404 isolation
        self.client.force_login(self.other)
        protected_urls = [
            reverse('finance:transaction_detail', kwargs={'pk': tx.pk}),
            reverse('finance:transaction_edit', kwargs={'pk': tx.pk}),
            reverse('finance:category_edit', kwargs={'pk': inc_cat.pk}),
            reverse('finance:budget_edit', kwargs={'pk': budget.pk}),
            reverse('finance:savings_detail', kwargs={'pk': goal.pk}),
            reverse('finance:savings_edit', kwargs={'pk': goal.pk}),
            reverse('finance:debt_detail', kwargs={'pk': debt.pk}),
            reverse('finance:debt_edit', kwargs={'pk': debt.pk}),
        ]
        for url in protected_urls:
            self.assertEqual(self.client.get(url).status_code, 404, msg=f"Expected 404 for {url}")

    def test_unified_finance_workspace_record_entry_budgets_redirects_and_isolation(self):
        today = get_user_today(self.user)
        cat_exp = FinanceService.create_category(self.user, 'Private Dining', 'EXPENSE', color='#B42318')
        cat_inc = FinanceService.create_category(self.user, 'Private Bonus', 'INCOME', color='#1E6F4E')
        FinanceService.create_budget(
            self.user,
            allocated_amount=Decimal('5000.00'),
            period_type='MONTHLY',
            category=cat_exp,
            notes='Dining limit',
        )
        goal = FinanceService.create_savings_goal(self.user, 'Private Reserve Vault', Decimal('20000.00'))
        debt = FinanceService.create_debt(self.user, 'LENT', 'Private Borrower', Decimal('3000.00'), entry_date=today)

        # Default workspace loads Income & Expenses tab with Record Entry modal & compact Budget controls
        ws = self.client.get(reverse('finance:dashboard'))
        self.assertEqual(ws.status_code, 200)
        self.assertContains(ws, 'role="tablist"')
        self.assertContains(ws, '+ Record Entry')
        self.assertContains(ws, 'finance-record-entry-modal')
        self.assertContains(ws, 'Private Dining')
        self.assertContains(ws, '₹5,000.00')
        # Overview-only analytics widgets were removed cleanly
        self.assertNotContains(ws, 'Category-Wise Expenses')
        self.assertNotContains(ws, 'Payment Method Breakdown')

        # Record Entry modal form POSTs to transaction_create and redirects back cleanly to ?tab=transactions
        modal_post = self.client.post(
            reverse('finance:transaction_create'),
            {
                'next': f"{reverse('finance:dashboard')}?tab=transactions",
                'transaction_type': 'EXPENSE',
                'amount': '1250.00',
                'date': today.isoformat(),
                'category': str(cat_exp.pk),
                'description': 'Private Team Dinner',
            },
        )
        self.assertRedirects(modal_post, f"{reverse('finance:dashboard')}?tab=transactions", fetch_redirect_response=True)
        ws_after = self.client.get(reverse('finance:dashboard'), {'tab': 'transactions'})
        self.assertContains(ws_after, 'Private Team Dinner')
        self.assertContains(ws_after, '₹1,250.00')
        self.assertContains(ws_after, '₹3,750.00')

        # Savings, Debts, and Categories tabs render their scoped records
        self.assertContains(self.client.get(reverse('finance:dashboard'), {'tab': 'savings'}), goal.name)
        self.assertContains(self.client.get(reverse('finance:dashboard'), {'tab': 'debts'}), debt.person_name)
        cat_tab = self.client.get(reverse('finance:dashboard'), {'tab': 'categories'})
        self.assertContains(cat_tab, cat_exp.name)
        self.assertContains(cat_tab, cat_inc.name)

        # Legacy routes preserve query params while redirecting cleanly into tabs
        legacy_cases = [
            (reverse('finance:transactions'), {'q': 'Dinner', 'type': 'EXPENSE'}, 'tab=transactions'),
            (reverse('finance:budgets'), {}, 'tab=transactions'),
            (reverse('finance:savings'), {}, 'tab=savings'),
            (reverse('finance:debts'), {'type': 'LENT', 'status': 'UNPAID'}, 'tab=debts'),
            (reverse('finance:categories'), {}, 'tab=categories'),
        ]
        for url, params, expected_tab in legacy_cases:
            redir = self.client.get(url, params)
            self.assertEqual(redir.status_code, 302, msg=f"Expected redirect for {url}")
            self.assertIn(expected_tab, redir['Location'])
            for k, v in params.items():
                self.assertIn(f"{k}={v}", redir['Location'])
            followed = self.client.get(url, params, follow=True)
            self.assertEqual(followed.status_code, 200)

        # Cross-user isolation: User B sees zero records across all tabs and cannot link User A's category
        self.client.force_login(self.other)
        for tab in ('transactions', 'savings', 'debts', 'categories'):
            other_ws = self.client.get(reverse('finance:dashboard'), {'tab': tab})
            self.assertEqual(other_ws.status_code, 200)
            self.assertNotContains(other_ws, 'Private Team Dinner')
            self.assertNotContains(other_ws, 'Private Reserve Vault')
            self.assertNotContains(other_ws, 'Private Borrower')
            self.assertNotContains(other_ws, 'Private Dining')
            self.assertNotContains(other_ws, 'Private Bonus')

        bad_tx = self.client.post(
            reverse('finance:transaction_create'),
            {
                'next': f"{reverse('finance:dashboard')}?tab=transactions",
                'transaction_type': 'EXPENSE',
                'amount': '500.00',
                'date': today.isoformat(),
                'category': str(cat_exp.pk),
                'description': 'Hijacked Category Attempt',
            },
        )
        self.assertEqual(bad_tx.status_code, 200)
        self.assertFalse(Transaction.objects.filter(user=self.other, description='Hijacked Category Attempt').exists())
