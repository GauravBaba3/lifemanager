from collections import OrderedDict
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils.translation import gettext_lazy as _

from apps.common.services import ActivityLogger, RecycleBinService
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
from .utils import format_inr, get_month_bounds, get_user_first_day_of_week, get_week_bounds


class FinanceService:
    """
    Central domain service for Personal Finance Management (INR ₹):
    - Custom Income/Expense Categories with non-destructive deletion
    - Payment Methods (6 seeded defaults + custom methods)
    - Manual Income & Expense Transactions
    - Weekly/Monthly Budgets respecting user.settings.first_day_of_week & timezone
    - Savings Goals & Ledger Contributions (strictly isolated from Income totals)
    - Debt Records & Append-Only Partial Repayments (with overpayment protection)
    - Privacy-Safe ActivityLogger & RecycleBin integration
    """

    # =========================================================================
    # 1. PAYMENT METHODS & FINANCIAL CATEGORIES
    # =========================================================================

    @classmethod
    @transaction.atomic
    def ensure_default_payment_methods(cls, user):
        existing_names = {
            name.lower()
            for name in PaymentMethod.objects.filter(user=user).values_list('name', flat=True)
        }
        created = []
        for method_name in DEFAULT_PAYMENT_METHODS:
            if method_name.lower() not in existing_names:
                pm = PaymentMethod.objects.create(
                    user=user,
                    name=method_name,
                    is_default=True,
                )
                created.append(pm)
        return created

    @classmethod
    @transaction.atomic
    def create_payment_method(cls, user, name):
        clean_name = (name or '').strip()
        if not clean_name:
            raise ValidationError({'name': _("Payment method name is required.")})
        if PaymentMethod.objects.filter(user=user, name__iexact=clean_name).exists():
            raise ValidationError({'name': _("You already have a payment method named '%(name)s'.") % {'name': clean_name}})
        pm = PaymentMethod.objects.create(user=user, name=clean_name, is_default=False)
        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='finance',
            record_id=pm.pk,
            record_title=f"Payment Method: {pm.name}",
            changes={'entity': 'PaymentMethod'},
        )
        return pm

    @classmethod
    @transaction.atomic
    def delete_payment_method(cls, user, payment_method):
        if payment_method.user_id != user.pk:
            raise PermissionError(_("Cannot delete payment method belonging to another account."))
        Transaction.all_objects.filter(user=user, payment_method=payment_method).update(
            payment_method=None,
            payment_method_name_snapshot=payment_method.name,
        )
        pm_id = payment_method.pk
        pm_name = payment_method.name
        payment_method.delete()
        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='finance',
            record_id=pm_id,
            record_title=f"Payment Method: {pm_name}",
            changes={'entity': 'PaymentMethod'},
        )

    @classmethod
    @transaction.atomic
    def create_category(cls, user, name, category_type, description='', color='#10B981', icon='credit-card'):
        clean_name = (name or '').strip()
        if not clean_name:
            raise ValidationError({'name': _("Category name is required.")})
        if FinancialCategory.objects.filter(user=user, name__iexact=clean_name, category_type=category_type).exists():
            raise ValidationError({
                'name': _("You already have an %(type)s category named '%(name)s'.") % {
                    'type': category_type.lower(),
                    'name': clean_name,
                }
            })
        cat = FinancialCategory(
            user=user,
            name=clean_name,
            category_type=category_type,
            description=(description or '').strip(),
            color=(color or '#10B981').strip(),
            icon=(icon or 'credit-card').strip(),
        )
        cat.full_clean()
        cat.save()
        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='finance',
            record_id=cat.pk,
            record_title=f"{cat.get_category_type_display()} Category: {cat.name}",
            changes={'entity': 'FinancialCategory', 'category_type': cat.category_type, 'color': cat.color},
        )
        return cat

    @classmethod
    @transaction.atomic
    def update_category(cls, user, category, name=None, category_type=None, description=None, color=None, icon=None):
        if category.user_id != user.pk:
            raise PermissionError(_("Cannot edit financial category belonging to another account."))
        persisted = FinancialCategory.objects.filter(pk=category.pk, user=user).first()
        if not persisted:
            raise ValidationError(_("Category not found."))

        old_name = persisted.name
        old_color = persisted.color

        if name is not None:
            clean_name = name.strip()
            if not clean_name:
                raise ValidationError({'name': _("Category name is required.")})
            target_type = category_type or persisted.category_type
            if FinancialCategory.objects.filter(
                user=user, name__iexact=clean_name, category_type=target_type
            ).exclude(pk=category.pk).exists():
                raise ValidationError({'name': _("Another category with this name and type already exists.")})
            category.name = clean_name
        if category_type is not None and category_type != persisted.category_type:
            if Transaction.all_objects.filter(user=user, category=category).exists():
                raise ValidationError(_("Cannot change category type while transactions remain linked to it."))
            category.category_type = category_type
        if description is not None:
            category.description = description.strip()
        if color is not None:
            category.color = color.strip() or '#10B981'
        if icon is not None:
            category.icon = icon.strip()

        category.full_clean()
        category.save()

        if category.name != old_name or category.color != old_color:
            Transaction.all_objects.filter(user=user, category=category).update(
                category_name_snapshot=category.name,
                category_color_snapshot=category.color,
            )
            Budget.all_objects.filter(user=user, category=category).update(
                category_name_snapshot=category.name,
                category_color_snapshot=category.color,
            )

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='finance',
            record_id=category.pk,
            record_title=f"{category.get_category_type_display()} Category: {category.name}",
            changes={'entity': 'FinancialCategory', 'name': {'old': old_name, 'new': category.name}},
        )
        return category

    @classmethod
    @transaction.atomic
    def delete_category(cls, user, category, reassign_to=None):
        if category.user_id != user.pk:
            raise PermissionError(_("Cannot delete financial category belonging to another account."))

        tx_qs = Transaction.all_objects.filter(user=user, category=category)
        budget_qs = Budget.all_objects.filter(user=user, category=category)
        affected_tx = tx_qs.count()

        if reassign_to is not None:
            if reassign_to.user_id != user.pk:
                raise PermissionError(_("Replacement category belongs to another account."))
            if reassign_to.pk == category.pk:
                raise ValidationError(_("Cannot reassign to the category being deleted."))
            if reassign_to.category_type != category.category_type:
                raise ValidationError(_("Replacement category must have the same Income/Expense type."))
            tx_qs.update(
                category=reassign_to,
                category_name_snapshot=reassign_to.name,
                category_color_snapshot=reassign_to.color,
            )
            if category.category_type == 'EXPENSE':
                budget_qs.update(
                    category=reassign_to,
                    category_name_snapshot=reassign_to.name,
                    category_color_snapshot=reassign_to.color,
                )
        else:
            tx_qs.update(
                category=None,
                category_name_snapshot=category.name,
                category_color_snapshot=category.color,
            )
            budget_qs.update(
                category=None,
                category_name_snapshot=category.name,
                category_color_snapshot=category.color,
            )

        cat_id = category.pk
        cat_label = f"{category.get_category_type_display()} Category: {category.name}"
        category.delete()

        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='finance',
            record_id=cat_id,
            record_title=cat_label,
            changes={
                'entity': 'FinancialCategory',
                'affected_transactions': affected_tx,
                'reassigned': bool(reassign_to),
            },
        )

    # =========================================================================
    # 2. TRANSACTIONS (MANUAL INCOME & EXPENSE)
    # =========================================================================

    @classmethod
    @transaction.atomic
    def create_transaction(
        cls,
        user,
        transaction_type,
        amount,
        entry_date=None,
        category=None,
        payment_method=None,
        description='',
    ):
        if category is not None:
            if category.user_id != user.pk:
                raise PermissionError(_("Cannot assign category belonging to another account."))
            if category.category_type != transaction_type:
                raise ValidationError(_("Category type does not match transaction type."))
        if payment_method is not None and payment_method.user_id != user.pk:
            raise PermissionError(_("Cannot assign payment method belonging to another account."))

        dec_amount = Decimal(str(amount)) if amount is not None else Decimal('0.00')
        if dec_amount <= Decimal('0.00'):
            raise ValidationError({'amount': _("Amount must be greater than ₹0.00.")})

        target_date = entry_date or get_user_today(user)
        tx = Transaction(
            user=user,
            transaction_type=transaction_type,
            amount=dec_amount,
            date=target_date,
            category=category,
            category_name_snapshot=category.name if category else '',
            category_color_snapshot=category.color if category else '',
            payment_method=payment_method,
            payment_method_name_snapshot=payment_method.name if payment_method else '',
            description=(description or '').strip(),
        )
        tx.full_clean()
        tx.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='finance',
            record_id=tx.pk,
            record_title=f"{tx.get_transaction_type_display()} Record ({tx.date.isoformat()})",
            changes={
                'entity': 'Transaction',
                'transaction_type': tx.transaction_type,
                'date': tx.date.isoformat(),
                'category': tx.effective_category_name,
                'payment_method': tx.effective_payment_method,
                'financial_amount': str(tx.amount),
                'financial_description': tx.description,
            },
        )
        return tx

    @classmethod
    @transaction.atomic
    def update_transaction(
        cls,
        user,
        tx,
        transaction_type=None,
        amount=None,
        entry_date=None,
        category=None,
        payment_method=None,
        description=None,
        update_category_field=False,
        update_payment_field=False,
    ):
        if tx.user_id != user.pk:
            raise PermissionError(_("Cannot modify transaction belonging to another account."))
        if tx.is_deleted:
            raise ValidationError(_("Restore this transaction before editing it."))

        persisted = Transaction.objects.filter(pk=tx.pk, user=user, is_deleted=False).first()
        if not persisted:
            raise ValidationError(_("Transaction not found."))

        if transaction_type is not None:
            tx.transaction_type = transaction_type
        if amount is not None:
            tx.amount = Decimal(str(amount))
        if entry_date is not None:
            tx.date = entry_date
        if update_category_field or category is not None:
            if category is not None and category.user_id != user.pk:
                raise PermissionError(_("Cannot assign category belonging to another account."))
            tx.category = category
            tx.category_name_snapshot = category.name if category else ''
            tx.category_color_snapshot = category.color if category else ''
        if update_payment_field or payment_method is not None:
            if payment_method is not None and payment_method.user_id != user.pk:
                raise PermissionError(_("Cannot assign payment method belonging to another account."))
            tx.payment_method = payment_method
            tx.payment_method_name_snapshot = payment_method.name if payment_method else ''
        if description is not None:
            tx.description = description.strip()

        tx.full_clean()
        tx.save()

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='finance',
            record_id=tx.pk,
            record_title=f"{tx.get_transaction_type_display()} Record ({tx.date.isoformat()})",
            changes={
                'entity': 'Transaction',
                'transaction_type': tx.transaction_type,
                'date': tx.date.isoformat(),
                'category': tx.effective_category_name,
                'financial_amount': str(tx.amount),
                'financial_description': tx.description,
            },
        )
        return tx

    @classmethod
    @transaction.atomic
    def delete_transaction(cls, user, tx):
        if tx.user_id != user.pk:
            raise PermissionError(_("Cannot delete transaction belonging to another account."))
        if tx.is_deleted:
            raise ValidationError(_("Transaction is already in the Recycle Bin."))
        return RecycleBinService.soft_delete(
            instance=tx,
            user=user,
            module_name='finance',
            record_title=f"{tx.get_transaction_type_display()} Record ({tx.date.isoformat()})",
            original_path='/finance/transactions/',
        )

    # =========================================================================
    # 3. BUDGET MANAGEMENT (WEEKLY CUSTOM START DAY & MONTHLY)
    # =========================================================================

    @classmethod
    def resolve_budget_dates(cls, user, period_type, anchor_date=None, start_date=None, end_date=None):
        if start_date and end_date:
            if end_date < start_date:
                raise ValidationError({'end_date': _("Budget end date must be on or after start date.")})
            return start_date, end_date
        ref = anchor_date or get_user_today(user)
        if period_type == 'WEEKLY':
            return get_week_bounds(ref, first_day_of_week=get_user_first_day_of_week(user))
        return get_month_bounds(ref)

    @classmethod
    @transaction.atomic
    def create_budget(
        cls,
        user,
        allocated_amount,
        period_type='MONTHLY',
        category=None,
        anchor_date=None,
        start_date=None,
        end_date=None,
        notes='',
    ):
        if category is not None:
            if category.user_id != user.pk:
                raise PermissionError(_("Cannot create budget for another account's category."))
            if category.category_type != 'EXPENSE':
                raise ValidationError({'category': _("Budgets can only track Expense categories.")})

        b_start, b_end = cls.resolve_budget_dates(
            user=user, period_type=period_type, anchor_date=anchor_date, start_date=start_date, end_date=end_date
        )

        dup_qs = Budget.objects.filter(
            user=user,
            is_deleted=False,
            category=category,
            period_type=period_type,
            start_date=b_start,
            end_date=b_end,
        )
        if dup_qs.exists():
            raise ValidationError(
                _("An active %(period)s budget already exists for this scope and period (%(start)s to %(end)s).") % {
                    'period': period_type.lower(),
                    'start': b_start.isoformat(),
                    'end': b_end.isoformat(),
                }
            )

        dec_alloc = Decimal(str(allocated_amount)) if allocated_amount is not None else Decimal('0.00')
        budget = Budget(
            user=user,
            category=category,
            category_name_snapshot=category.name if category else 'Overall Expenses',
            category_color_snapshot=category.color if category else '#3B82F6',
            period_type=period_type,
            start_date=b_start,
            end_date=b_end,
            allocated_amount=dec_alloc,
            notes=(notes or '').strip(),
        )
        budget.full_clean()
        budget.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='finance',
            record_id=budget.pk,
            record_title=f"{budget.get_period_type_display()} Budget ({b_start.isoformat()})",
            changes={
                'entity': 'Budget',
                'period_type': budget.period_type,
                'start_date': b_start.isoformat(),
                'end_date': b_end.isoformat(),
                'allocated_amount': str(budget.allocated_amount),
                'notes': budget.notes,
            },
        )
        return budget

    @classmethod
    @transaction.atomic
    def update_budget(cls, user, budget, allocated_amount=None, period_type=None, category=None, start_date=None, end_date=None, notes=None, update_category=False):
        if budget.user_id != user.pk:
            raise PermissionError(_("Cannot modify budget belonging to another account."))
        if budget.is_deleted:
            raise ValidationError(_("Restore budget from Recycle Bin before editing."))

        if allocated_amount is not None:
            budget.allocated_amount = Decimal(str(allocated_amount))
        if period_type is not None:
            budget.period_type = period_type
        if update_category or category is not None:
            if category is not None:
                if category.user_id != user.pk:
                    raise PermissionError(_("Category belongs to another account."))
                if category.category_type != 'EXPENSE':
                    raise ValidationError({'category': _("Budgets can only track Expense categories.")})
                budget.category = category
                budget.category_name_snapshot = category.name
                budget.category_color_snapshot = category.color
            else:
                budget.category = None
                budget.category_name_snapshot = 'Overall Expenses'
                budget.category_color_snapshot = '#3B82F6'
        if start_date is not None:
            budget.start_date = start_date
        if end_date is not None:
            budget.end_date = end_date
        if notes is not None:
            budget.notes = notes.strip()

        budget.full_clean()
        budget.save()

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='finance',
            record_id=budget.pk,
            record_title=f"{budget.get_period_type_display()} Budget ({budget.start_date.isoformat()})",
            changes={
                'entity': 'Budget',
                'period_type': budget.period_type,
                'start_date': budget.start_date.isoformat(),
                'end_date': budget.end_date.isoformat(),
                'allocated_amount': str(budget.allocated_amount),
                'notes': budget.notes,
            },
        )
        return budget

    @classmethod
    @transaction.atomic
    def delete_budget(cls, user, budget):
        if budget.user_id != user.pk:
            raise PermissionError(_("Cannot delete budget belonging to another account."))
        return RecycleBinService.soft_delete(
            instance=budget,
            user=user,
            module_name='finance',
            record_title=f"{budget.get_period_type_display()} Budget ({budget.start_date.isoformat()})",
            original_path='/finance/budgets/',
        )

    @classmethod
    def evaluate_budget(cls, user, budget):
        if budget.user_id != user.pk:
            raise PermissionError(_("Cannot view budget belonging to another account."))
        qs = Transaction.objects.filter(
            user=user,
            is_deleted=False,
            transaction_type='EXPENSE',
            date__gte=budget.start_date,
            date__lte=budget.end_date,
        )
        if budget.category_id:
            qs = qs.filter(category_id=budget.category_id)
        actual_spent = qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        remaining = budget.allocated_amount - actual_spent
        pct = float((actual_spent / budget.allocated_amount) * Decimal('100')) if budget.allocated_amount > 0 else 0.0

        # Previous period comparison for trend
        period_days = (budget.end_date - budget.start_date).days + 1
        prev_end = budget.start_date - timedelta(days=1)
        prev_start = prev_end - timedelta(days=period_days - 1)
        prev_qs = Transaction.objects.filter(
            user=user,
            is_deleted=False,
            transaction_type='EXPENSE',
            date__gte=prev_start,
            date__lte=prev_end,
        )
        if budget.category_id:
            prev_qs = prev_qs.filter(category_id=budget.category_id)
        prev_spent = prev_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

        return {
            'budget': budget,
            'actual_spent': actual_spent,
            'formatted_actual': format_inr(actual_spent),
            'remaining': remaining,
            'formatted_remaining': format_inr(remaining),
            'formatted_allocated': format_inr(budget.allocated_amount),
            'utilization_pct': round(pct, 1),
            'bar_pct': min(100, round(pct)),
            'is_over_budget': actual_spent > budget.allocated_amount,
            'tx_count': qs.count(),
            'prev_spent': prev_spent,
            'formatted_prev_spent': format_inr(prev_spent),
            'trend_delta': actual_spent - prev_spent,
            'formatted_trend_delta': format_inr(abs(actual_spent - prev_spent)),
            'trend_up': actual_spent > prev_spent,
        }

    # =========================================================================
    # 4. SAVINGS MANAGEMENT (LEDGER-BASED, NEVER DOUBLE-COUNTED AS INCOME)
    # =========================================================================

    @classmethod
    @transaction.atomic
    def recalculate_savings_goal(cls, goal):
        goal = SavingsGoal.all_objects.select_for_update().get(pk=goal.pk)
        total = goal.contributions.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        goal.cached_current_amount = total
        goal.is_completed = (total >= goal.target_amount)
        goal.save(update_fields=['cached_current_amount', 'is_completed', 'updated_at'])
        return goal

    @classmethod
    @transaction.atomic
    def create_savings_goal(
        cls,
        user,
        name,
        target_amount,
        target_date=None,
        is_emergency_fund=False,
        description='',
    ):
        dec_target = Decimal(str(target_amount)) if target_amount is not None else Decimal('0.00')
        goal = SavingsGoal(
            user=user,
            name=(name or '').strip(),
            target_amount=dec_target,
            cached_current_amount=Decimal('0.00'),
            target_date=target_date,
            is_emergency_fund=bool(is_emergency_fund),
            is_completed=False,
            description=(description or '').strip(),
        )
        goal.full_clean()
        goal.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='finance',
            record_id=goal.pk,
            record_title="Savings Goal Record",
            changes={
                'entity': 'SavingsGoal',
                'is_emergency_fund': goal.is_emergency_fund,
                'savings_goal_name': goal.name,
                'original_amount': str(goal.target_amount),
                'financial_description': goal.description,
            },
        )
        return goal

    @classmethod
    @transaction.atomic
    def update_savings_goal(cls, user, goal, name=None, target_amount=None, target_date=None, is_emergency_fund=None, description=None, update_target_date=False):
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot modify savings goal belonging to another account."))
        if goal.is_deleted:
            raise ValidationError(_("Restore savings goal before editing."))

        if name is not None:
            goal.name = name.strip()
        if target_amount is not None:
            goal.target_amount = Decimal(str(target_amount))
        if update_target_date or target_date is not None:
            goal.target_date = target_date
        if is_emergency_fund is not None:
            goal.is_emergency_fund = bool(is_emergency_fund)
        if description is not None:
            goal.description = description.strip()

        goal.full_clean()
        goal.save()
        goal = cls.recalculate_savings_goal(goal)

        if goal.contributions.exists():
            goal.contributions.update(goal_name_snapshot=goal.name)

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='finance',
            record_id=goal.pk,
            record_title="Savings Goal Record",
            changes={
                'entity': 'SavingsGoal',
                'is_emergency_fund': goal.is_emergency_fund,
                'is_completed': goal.is_completed,
                'savings_goal_name': goal.name,
                'original_amount': str(goal.target_amount),
                'financial_description': goal.description,
            },
        )
        return goal

    @classmethod
    @transaction.atomic
    def delete_savings_goal(cls, user, goal):
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot delete savings goal belonging to another account."))
        return RecycleBinService.soft_delete(
            instance=goal,
            user=user,
            module_name='finance',
            record_title="Savings Goal Record",
            original_path='/finance/savings/',
        )

    @classmethod
    @transaction.atomic
    def add_savings_contribution(cls, user, goal, amount, entry_date=None, description=''):
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot add contribution to another account's savings goal."))
        if goal.is_deleted:
            raise ValidationError(_("Cannot contribute to a deleted savings goal."))

        goal = SavingsGoal.objects.select_for_update().get(pk=goal.pk)
        dec_amount = Decimal(str(amount)) if amount is not None else Decimal('0.00')
        if dec_amount <= Decimal('0.00'):
            raise ValidationError({'amount': _("Contribution amount must be greater than ₹0.00.")})

        contrib = SavingsContribution(
            user=user,
            goal=goal,
            goal_name_snapshot=goal.name,
            amount=dec_amount,
            date=entry_date or get_user_today(user),
            description=(description or '').strip(),
        )
        contrib.full_clean()
        contrib.save()

        cls.recalculate_savings_goal(goal)

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='finance',
            record_id=contrib.pk,
            record_title=f"Savings Contribution ({contrib.date.isoformat()})",
            changes={
                'entity': 'SavingsContribution',
                'date': contrib.date.isoformat(),
                'goal_id': str(goal.pk),
                'contribution_amount': str(contrib.amount),
                'financial_description': contrib.description,
            },
        )
        return contrib

    @classmethod
    @transaction.atomic
    def delete_savings_contribution(cls, user, contrib):
        if contrib.user_id != user.pk:
            raise PermissionError(_("Cannot delete savings contribution belonging to another account."))
        goal = contrib.goal
        c_id = contrib.pk
        c_date = contrib.date
        contrib.delete()
        cls.recalculate_savings_goal(goal)
        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='finance',
            record_id=c_id,
            record_title=f"Savings Contribution ({c_date.isoformat()})",
            changes={'entity': 'SavingsContribution', 'goal_id': str(goal.pk)},
        )

    # =========================================================================
    # 5. DEBT MANAGEMENT & APPEND-ONLY PARTIAL REPAYMENTS
    # =========================================================================

    @classmethod
    @transaction.atomic
    def recalculate_debt_balance(cls, debt):
        debt = DebtRecord.all_objects.select_for_update().get(pk=debt.pk)
        repaid = debt.repayments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        outstanding = max(Decimal('0.00'), debt.original_amount - repaid)
        debt.cached_outstanding_balance = outstanding
        if repaid <= Decimal('0.00'):
            debt.status = 'UNPAID'
        elif outstanding == Decimal('0.00'):
            debt.status = 'PAID'
        else:
            debt.status = 'PARTIALLY_PAID'
        debt.save(update_fields=['cached_outstanding_balance', 'status', 'updated_at'])
        return debt

    @classmethod
    @transaction.atomic
    def create_debt(
        cls,
        user,
        debt_type,
        person_name,
        original_amount,
        entry_date=None,
        due_date=None,
        description='',
    ):
        dec_orig = Decimal(str(original_amount)) if original_amount is not None else Decimal('0.00')
        debt = DebtRecord(
            user=user,
            debt_type=debt_type,
            person_name=(person_name or '').strip(),
            original_amount=dec_orig,
            cached_outstanding_balance=dec_orig,
            date=entry_date or get_user_today(user),
            due_date=due_date,
            status='UNPAID',
            description=(description or '').strip(),
        )
        debt.full_clean()
        debt.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='finance',
            record_id=debt.pk,
            record_title=f"Debt Record ({debt.get_debt_type_display()} - {debt.date.isoformat()})",
            changes={
                'entity': 'DebtRecord',
                'debt_type': debt.debt_type,
                'status': debt.status,
                'date': debt.date.isoformat(),
                'person_name': debt.person_name,
                'original_amount': str(debt.original_amount),
                'financial_description': debt.description,
            },
        )
        return debt

    @classmethod
    @transaction.atomic
    def update_debt(
        cls,
        user,
        debt,
        debt_type=None,
        person_name=None,
        original_amount=None,
        entry_date=None,
        due_date=None,
        description=None,
        update_due_date=False,
    ):
        if debt.user_id != user.pk:
            raise PermissionError(_("Cannot modify debt record belonging to another account."))
        if debt.is_deleted:
            raise ValidationError(_("Restore debt record before editing."))

        debt = DebtRecord.objects.select_for_update().get(pk=debt.pk)
        repaid_so_far = debt.repayments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

        if debt_type is not None:
            debt.debt_type = debt_type
        if person_name is not None:
            debt.person_name = person_name.strip()
        if original_amount is not None:
            dec_orig = Decimal(str(original_amount))
            if dec_orig < repaid_so_far:
                raise ValidationError({
                    'original_amount': _(
                        "Original amount cannot be lower than already repaid amount (%(repaid)s)."
                    ) % {'repaid': format_inr(repaid_so_far)}
                })
            debt.original_amount = dec_orig
        if entry_date is not None:
            debt.date = entry_date
        if update_due_date or due_date is not None:
            debt.due_date = due_date
        if description is not None:
            debt.description = description.strip()

        debt.full_clean()
        debt.save()
        debt = cls.recalculate_debt_balance(debt)

        if debt.repayments.exists():
            debt.repayments.update(person_name_snapshot=debt.person_name)

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='finance',
            record_id=debt.pk,
            record_title=f"Debt Record ({debt.get_debt_type_display()} - {debt.date.isoformat()})",
            changes={
                'entity': 'DebtRecord',
                'debt_type': debt.debt_type,
                'status': debt.status,
                'person_name': debt.person_name,
                'original_amount': str(debt.original_amount),
                'financial_description': debt.description,
            },
        )
        return debt

    @classmethod
    @transaction.atomic
    def delete_debt(cls, user, debt):
        if debt.user_id != user.pk:
            raise PermissionError(_("Cannot delete debt record belonging to another account."))
        return RecycleBinService.soft_delete(
            instance=debt,
            user=user,
            module_name='finance',
            record_title=f"Debt Record ({debt.get_debt_type_display()} - {debt.date.isoformat()})",
            original_path='/finance/debts/',
        )

    @classmethod
    @transaction.atomic
    def add_debt_repayment(cls, user, debt, amount, entry_date=None, description=''):
        if debt.user_id != user.pk:
            raise PermissionError(_("Cannot record repayment for another account's debt."))
        if debt.is_deleted:
            raise ValidationError(_("Cannot record repayment for a deleted debt record."))

        debt = DebtRecord.objects.select_for_update().get(pk=debt.pk)
        dec_amount = Decimal(str(amount)) if amount is not None else Decimal('0.00')
        if dec_amount <= Decimal('0.00'):
            raise ValidationError({'amount': _("Repayment amount must be greater than ₹0.00.")})

        existing_repaid = debt.repayments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        if existing_repaid + dec_amount > debt.original_amount:
            remaining = max(Decimal('0.00'), debt.original_amount - existing_repaid)
            raise ValidationError({
                'amount': _("Repayment exceeds remaining outstanding balance of %(rem)s.") % {
                    'rem': format_inr(remaining)
                }
            })

        repayment = DebtRepayment(
            user=user,
            debt=debt,
            person_name_snapshot=debt.person_name,
            amount=dec_amount,
            date=entry_date or get_user_today(user),
            description=(description or '').strip(),
        )
        repayment.full_clean()
        repayment.save()

        cls.recalculate_debt_balance(debt)

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='finance',
            record_id=repayment.pk,
            record_title=f"Debt Repayment Record ({repayment.date.isoformat()})",
            changes={
                'entity': 'DebtRepayment',
                'debt_id': str(debt.pk),
                'date': repayment.date.isoformat(),
                'repayment_amount': str(repayment.amount),
                'financial_description': repayment.description,
            },
        )
        return repayment

    @classmethod
    @transaction.atomic
    def delete_debt_repayment(cls, user, repayment):
        if repayment.user_id != user.pk:
            raise PermissionError(_("Cannot delete repayment belonging to another account."))
        debt = repayment.debt
        rep_id = repayment.pk
        rep_date = repayment.date
        repayment.delete()
        cls.recalculate_debt_balance(debt)
        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='finance',
            record_id=rep_id,
            record_title=f"Debt Repayment Record ({rep_date.isoformat()})",
            changes={'entity': 'DebtRepayment', 'debt_id': str(debt.pk)},
        )

    # =========================================================================
    # 6. FINANCIAL ANALYTICS ENGINE
    # =========================================================================

    @classmethod
    def get_financial_analytics(cls, user, start_date, end_date):
        txs = list(
            Transaction.objects.select_related('category', 'payment_method')
            .filter(user=user, is_deleted=False, date__gte=start_date, date__lte=end_date)
            .order_by('date', '-created_at')
        )

        total_income = Decimal('0.00')
        total_expenses = Decimal('0.00')
        exp_cat_map = {}
        inc_cat_map = {}
        pm_expense_map = {}
        daily_map = OrderedDict()

        cursor = start_date
        day_count = (end_date - start_date).days + 1
        if day_count <= 31:
            while cursor <= end_date:
                daily_map[cursor] = {'date': cursor, 'income': Decimal('0.00'), 'expense': Decimal('0.00')}
                cursor += timedelta(days=1)

        for tx in txs:
            if tx.transaction_type == 'INCOME':
                total_income += tx.amount
                cname = tx.effective_category_name
                ccolor = tx.effective_category_color
                rec = inc_cat_map.setdefault((cname, ccolor), {'name': cname, 'color': ccolor, 'amount': Decimal('0.00'), 'count': 0})
                rec['amount'] += tx.amount
                rec['count'] += 1
                if tx.date in daily_map:
                    daily_map[tx.date]['income'] += tx.amount
            else:
                total_expenses += tx.amount
                cname = tx.effective_category_name
                ccolor = tx.effective_category_color
                rec = exp_cat_map.setdefault((cname, ccolor), {'name': cname, 'color': ccolor, 'amount': Decimal('0.00'), 'count': 0})
                rec['amount'] += tx.amount
                rec['count'] += 1

                pm_name = tx.effective_payment_method
                pm_rec = pm_expense_map.setdefault(pm_name, {'name': pm_name, 'amount': Decimal('0.00'), 'count': 0})
                pm_rec['amount'] += tx.amount
                pm_rec['count'] += 1
                if tx.date in daily_map:
                    daily_map[tx.date]['expense'] += tx.amount

        net_cash_flow = total_income - total_expenses

        expense_by_category = sorted(exp_cat_map.values(), key=lambda x: x['amount'], reverse=True)
        for item in expense_by_category:
            item['formatted'] = format_inr(item['amount'])
            item['pct'] = round(float((item['amount'] / total_expenses) * 100), 1) if total_expenses > 0 else 0

        income_by_category = sorted(inc_cat_map.values(), key=lambda x: x['amount'], reverse=True)
        for item in income_by_category:
            item['formatted'] = format_inr(item['amount'])
            item['pct'] = round(float((item['amount'] / total_income) * 100), 1) if total_income > 0 else 0

        payment_method_breakdown = sorted(pm_expense_map.values(), key=lambda x: x['amount'], reverse=True)
        for item in payment_method_breakdown:
            item['formatted'] = format_inr(item['amount'])
            item['pct'] = round(float((item['amount'] / total_expenses) * 100), 1) if total_expenses > 0 else 0

        # Savings (strictly separate from Income)
        period_contribs = SavingsContribution.objects.filter(
            user=user, goal__is_deleted=False, date__gte=start_date, date__lte=end_date
        )
        period_savings_total = period_contribs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        all_goals = list(SavingsGoal.objects.filter(user=user, is_deleted=False))
        total_saved_all = sum((g.cached_current_amount for g in all_goals), Decimal('0.00'))
        emergency_saved = sum((g.cached_current_amount for g in all_goals if g.is_emergency_fund), Decimal('0.00'))

        # Debt (strictly separate from P&L)
        active_debts = list(DebtRecord.objects.filter(user=user, is_deleted=False))
        lent_outstanding = sum((d.cached_outstanding_balance for d in active_debts if d.debt_type == 'LENT'), Decimal('0.00'))
        borrowed_outstanding = sum((d.cached_outstanding_balance for d in active_debts if d.debt_type == 'BORROWED'), Decimal('0.00'))
        period_repaid = (
            DebtRepayment.objects.filter(user=user, debt__is_deleted=False, date__gte=start_date, date__lte=end_date)
            .aggregate(total=Sum('amount'))['total']
            or Decimal('0.00')
        )

        # Active budgets overlapping selected window
        overlapping_budgets = list(
            Budget.objects.select_related('category')
            .filter(user=user, is_deleted=False, start_date__lte=end_date, end_date__gte=start_date)
            .order_by('-start_date')
        )
        budget_evals = [cls.evaluate_budget(user, b) for b in overlapping_budgets]

        daily_trend = list(daily_map.values())
        max_daily_val = max(
            [max(d['income'], d['expense']) for d in daily_trend] + [Decimal('0.00')]
        )
        for d in daily_trend:
            d['formatted_income'] = format_inr(d['income'])
            d['formatted_expense'] = format_inr(d['expense'])
            d['income_pct'] = round(float((d['income'] / max_daily_val) * 100)) if max_daily_val > 0 else 0
            d['expense_pct'] = round(float((d['expense'] / max_daily_val) * 100)) if max_daily_val > 0 else 0

        return {
            'start_date': start_date,
            'end_date': end_date,
            'tx_count': len(txs),
            'total_income': total_income,
            'formatted_income': format_inr(total_income),
            'total_expenses': total_expenses,
            'formatted_expenses': format_inr(total_expenses),
            'net_cash_flow': net_cash_flow,
            'formatted_net': format_inr(net_cash_flow),
            'expense_by_category': expense_by_category,
            'highest_expense_category': expense_by_category[0] if expense_by_category else None,
            'income_by_category': income_by_category,
            'payment_method_breakdown': payment_method_breakdown,
            'period_savings_total': period_savings_total,
            'formatted_period_savings': format_inr(period_savings_total),
            'total_saved_all': total_saved_all,
            'formatted_total_saved_all': format_inr(total_saved_all),
            'emergency_saved': emergency_saved,
            'formatted_emergency_saved': format_inr(emergency_saved),
            'lent_outstanding': lent_outstanding,
            'formatted_lent_outstanding': format_inr(lent_outstanding),
            'borrowed_outstanding': borrowed_outstanding,
            'formatted_borrowed_outstanding': format_inr(borrowed_outstanding),
            'period_repaid': period_repaid,
            'formatted_period_repaid': format_inr(period_repaid),
            'budget_evaluations': budget_evals,
            'daily_trend': daily_trend,
        }
