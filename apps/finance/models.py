from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils.translation import gettext_lazy as _

from apps.common.models import SoftDeletableModel, TimeStampedModel, UserScopedModel
from apps.habits.services import get_user_today

from .utils import format_inr


DEFAULT_PAYMENT_METHODS = [
    'Cash',
    'UPI',
    'Debit Card',
    'Credit Card',
    'Net Banking',
    'Other',
]


class FinancialCategory(TimeStampedModel, UserScopedModel):
    """
    Custom user-scoped categorization separately typed for Income or Expense transactions.
    Safe deletion clears Transaction/Budget FKs via SET_NULL while preserving snapshots.
    """

    CATEGORY_TYPE_CHOICES = [
        ('INCOME', _('Income')),
        ('EXPENSE', _('Expense')),
    ]

    name = models.CharField(max_length=100)
    category_type = models.CharField(max_length=10, choices=CATEGORY_TYPE_CHOICES, db_index=True)
    description = models.TextField(blank=True)
    color = models.CharField(max_length=7, default='#10B981')
    icon = models.CharField(max_length=50, default='credit-card', blank=True)

    class Meta:
        ordering = ['category_type', 'name']
        unique_together = ('user', 'name', 'category_type')
        verbose_name = _('financial category')
        verbose_name_plural = _('financial categories')

    def __str__(self):
        return f"{self.name} ({self.get_category_type_display()})"

    def clean(self):
        super().clean()
        if self.name:
            self.name = self.name.strip()
        if not self.name:
            raise ValidationError({'name': _("Category name is required.")})
        if self.color and not self.color.startswith('#'):
            self.color = f"#{self.color}"


class PaymentMethod(TimeStampedModel, UserScopedModel):
    """
    User-customizable payment methods (Cash, UPI, Debit Card, Credit Card, Net Banking, Other).
    Safe deletion preserves payment_method_name_snapshot on historical transactions.
    """

    name = models.CharField(max_length=50)
    is_default = models.BooleanField(default=False)

    class Meta:
        ordering = ['-is_default', 'name']
        unique_together = ('user', 'name')
        verbose_name = _('payment method')
        verbose_name_plural = _('payment methods')

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if self.name:
            self.name = self.name.strip()
        if not self.name:
            raise ValidationError({'name': _("Payment method name is required.")})


class Transaction(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Manual Income or Expense transaction in INR.
    Savings contributions and debt repayments are kept strictly separate from P&L cash flow.
    """

    TRANSACTION_TYPE_CHOICES = [
        ('INCOME', _('Income')),
        ('EXPENSE', _('Expense')),
    ]

    transaction_type = models.CharField(max_length=10, choices=TRANSACTION_TYPE_CHOICES, db_index=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    date = models.DateField(db_index=True)
    category = models.ForeignKey(
        FinancialCategory,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='transactions',
    )
    category_name_snapshot = models.CharField(max_length=100, blank=True, default='')
    category_color_snapshot = models.CharField(max_length=7, blank=True, default='')
    payment_method = models.ForeignKey(
        PaymentMethod,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='transactions',
    )
    payment_method_name_snapshot = models.CharField(max_length=50, blank=True, default='')
    description = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-date', '-created_at']
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=Decimal('0.00')),
                name='finance_tx_positive_amount',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'is_deleted', 'transaction_type', '-date']),
            models.Index(fields=['user', 'is_deleted', '-date']),
        ]

    def __str__(self):
        return f"{self.get_transaction_type_display()}: {self.formatted_amount} ({self.date})"

    def clean(self):
        super().clean()
        if self.amount is None or self.amount <= Decimal('0.00'):
            raise ValidationError({'amount': _("Amount must be greater than ₹0.00.")})
        if self.category_id and self.category:
            if self.category.user_id != self.user_id:
                raise ValidationError({'category': _("Selected category belongs to another account.")})
            if self.category.category_type != self.transaction_type:
                raise ValidationError({
                    'category': _("Category type (%(cat_type)s) must match transaction type (%(tx_type)s).") % {
                        'cat_type': self.category.get_category_type_display(),
                        'tx_type': self.get_transaction_type_display(),
                    }
                })
        if self.payment_method_id and self.payment_method and self.payment_method.user_id != self.user_id:
            raise ValidationError({'payment_method': _("Selected payment method belongs to another account.")})

    @property
    def formatted_amount(self):
        return format_inr(self.amount)

    @property
    def effective_category_name(self):
        if self.category_id and self.category:
            return self.category.name
        return self.category_name_snapshot or 'Uncategorized'

    @property
    def effective_category_color(self):
        if self.category_id and self.category:
            return self.category.color
        return self.category_color_snapshot or ('#10B981' if self.transaction_type == 'INCOME' else '#EF4444')

    @property
    def effective_payment_method(self):
        if self.payment_method_id and self.payment_method:
            return self.payment_method.name
        return self.payment_method_name_snapshot or 'Unspecified'

    @property
    def safe_title(self):
        return f"{self.get_transaction_type_display()} · {self.effective_category_name}"


class Budget(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Weekly or Monthly expense budget for either a specific EXPENSE category
    or overall household expenses (category=None).
    """

    PERIOD_CHOICES = [
        ('WEEKLY', _('Weekly')),
        ('MONTHLY', _('Monthly')),
    ]

    category = models.ForeignKey(
        FinancialCategory,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='budgets',
    )
    category_name_snapshot = models.CharField(max_length=100, blank=True, default='')
    category_color_snapshot = models.CharField(max_length=7, blank=True, default='')
    period_type = models.CharField(max_length=10, choices=PERIOD_CHOICES, default='MONTHLY', db_index=True)
    start_date = models.DateField(db_index=True)
    end_date = models.DateField(db_index=True)
    allocated_amount = models.DecimalField(max_digits=12, decimal_places=2)
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-start_date', 'category_name_snapshot']
        constraints = [
            models.CheckConstraint(
                condition=Q(allocated_amount__gt=Decimal('0.00')),
                name='finance_budget_positive_amount',
            ),
            models.CheckConstraint(
                condition=Q(end_date__gte=F('start_date')),
                name='finance_budget_valid_dates',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'is_deleted', 'period_type', '-start_date']),
        ]

    def __str__(self):
        return f"{self.effective_scope_label} ({self.get_period_type_display()}: {self.start_date} – {self.end_date})"

    def clean(self):
        super().clean()
        if self.allocated_amount is None or self.allocated_amount <= Decimal('0.00'):
            raise ValidationError({'allocated_amount': _("Budget amount must be greater than ₹0.00.")})
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValidationError({'end_date': _("Budget end date must be on or after start date.")})
        if self.category_id and self.category:
            if self.category.user_id != self.user_id:
                raise ValidationError({'category': _("Budget category belongs to another account.")})
            if self.category.category_type != 'EXPENSE':
                raise ValidationError({'category': _("Budgets can only target Expense categories.")})

    @property
    def effective_scope_label(self):
        if self.category_id and self.category:
            return self.category.name
        return self.category_name_snapshot or 'Overall Expenses'

    @property
    def effective_category_color(self):
        if self.category_id and self.category:
            return self.category.color
        return self.category_color_snapshot or '#3B82F6'

    @property
    def formatted_allocated(self):
        return format_inr(self.allocated_amount)


class SavingsGoal(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Personal savings target or emergency fund tracked strictly via SavingsContribution ledger.
    Contributions NEVER inflate earned income totals.
    """

    name = models.CharField(max_length=200)
    target_amount = models.DecimalField(max_digits=12, decimal_places=2)
    cached_current_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    target_date = models.DateField(null=True, blank=True)
    is_emergency_fund = models.BooleanField(default=False, db_index=True)
    is_completed = models.BooleanField(default=False, db_index=True)
    description = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['is_completed', '-is_emergency_fund', 'target_date', '-created_at']
        constraints = [
            models.CheckConstraint(
                condition=Q(target_amount__gt=Decimal('0.00')),
                name='finance_savings_positive_target',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'is_deleted', 'is_completed']),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if self.name:
            self.name = self.name.strip()
        if not self.name:
            raise ValidationError({'name': _("Savings goal name is required.")})
        if self.target_amount is None or self.target_amount <= Decimal('0.00'):
            raise ValidationError({'target_amount': _("Target amount must be greater than ₹0.00.")})

    @property
    def formatted_target(self):
        return format_inr(self.target_amount)

    @property
    def formatted_current(self):
        return format_inr(self.cached_current_amount)

    @property
    def remaining_amount(self):
        return max(Decimal('0.00'), self.target_amount - self.cached_current_amount)

    @property
    def formatted_remaining(self):
        return format_inr(self.remaining_amount)

    @property
    def progress_percentage(self):
        if self.target_amount <= Decimal('0.00'):
            return 0
        pct = float((self.cached_current_amount / self.target_amount) * Decimal('100'))
        return min(100.0, round(pct, 1))


class SavingsContribution(TimeStampedModel, UserScopedModel):
    """
    Appendable manual contribution toward a SavingsGoal.
    Source of truth for SavingsGoal.cached_current_amount.
    """

    goal = models.ForeignKey(
        SavingsGoal,
        on_delete=models.PROTECT,
        related_name='contributions',
    )
    goal_name_snapshot = models.CharField(max_length=200)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    date = models.DateField(db_index=True)
    description = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-date', '-created_at']
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=Decimal('0.00')),
                name='finance_contribution_positive_amount',
            ),
        ]

    def __str__(self):
        return f"{self.goal_name_snapshot}: {format_inr(self.amount)} ({self.date})"

    def clean(self):
        super().clean()
        if self.amount is None or self.amount <= Decimal('0.00'):
            raise ValidationError({'amount': _("Contribution amount must be greater than ₹0.00.")})
        if self.goal_id and self.goal and self.goal.user_id != self.user_id:
            raise ValidationError({'goal': _("Savings goal belongs to another account.")})

    @property
    def formatted_amount(self):
        return format_inr(self.amount)


class DebtRecord(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Tracks money lent to or borrowed from another person with partial repayment ledger.
    """

    DEBT_TYPE_CHOICES = [
        ('LENT', _('Money Lent')),
        ('BORROWED', _('Money Borrowed')),
    ]

    STATUS_CHOICES = [
        ('UNPAID', _('Unpaid')),
        ('PARTIALLY_PAID', _('Partially Paid')),
        ('PAID', _('Paid')),
    ]

    debt_type = models.CharField(max_length=10, choices=DEBT_TYPE_CHOICES, db_index=True)
    person_name = models.CharField(max_length=150)
    original_amount = models.DecimalField(max_digits=12, decimal_places=2)
    cached_outstanding_balance = models.DecimalField(max_digits=12, decimal_places=2)
    date = models.DateField(db_index=True)
    due_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='UNPAID', db_index=True)
    description = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['status', '-date', '-created_at']
        constraints = [
            models.CheckConstraint(
                condition=Q(original_amount__gt=Decimal('0.00')),
                name='finance_debt_positive_original',
            ),
            models.CheckConstraint(
                condition=Q(cached_outstanding_balance__gte=Decimal('0.00')),
                name='finance_debt_non_negative_balance',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'is_deleted', 'debt_type', 'status']),
        ]

    def __str__(self):
        return f"{self.get_debt_type_display()} — {self.person_name} ({self.formatted_outstanding})"

    def clean(self):
        super().clean()
        if self.person_name:
            self.person_name = self.person_name.strip()
        if not self.person_name:
            raise ValidationError({'person_name': _("Person name is required.")})
        if self.original_amount is None or self.original_amount <= Decimal('0.00'):
            raise ValidationError({'original_amount': _("Original amount must be greater than ₹0.00.")})

    @property
    def total_repaid_amount(self):
        return max(Decimal('0.00'), self.original_amount - self.cached_outstanding_balance)

    @property
    def formatted_original(self):
        return format_inr(self.original_amount)

    @property
    def formatted_outstanding(self):
        return format_inr(self.cached_outstanding_balance)

    @property
    def formatted_repaid(self):
        return format_inr(self.total_repaid_amount)

    @property
    def repayment_progress_pct(self):
        if self.original_amount <= Decimal('0.00'):
            return 0
        pct = float((self.total_repaid_amount / self.original_amount) * Decimal('100'))
        return min(100.0, round(pct, 1))

    @property
    def is_overdue(self):
        if self.status == 'PAID' or not self.due_date:
            return False
        return self.due_date < get_user_today(self.user)


class DebtRepayment(TimeStampedModel, UserScopedModel):
    """
    Append-only individual repayment record for a DebtRecord.
    Partial repayments never overwrite previous repayment history.
    """

    debt = models.ForeignKey(
        DebtRecord,
        on_delete=models.PROTECT,
        related_name='repayments',
    )
    person_name_snapshot = models.CharField(max_length=150)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    date = models.DateField(db_index=True)
    description = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-date', '-created_at']
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=Decimal('0.00')),
                name='finance_repayment_positive_amount',
            ),
        ]

    def __str__(self):
        return f"Repayment {format_inr(self.amount)} ({self.date})"

    def clean(self):
        super().clean()
        if self.amount is None or self.amount <= Decimal('0.00'):
            raise ValidationError({'amount': _("Repayment amount must be greater than ₹0.00.")})
        if self.debt_id and self.debt and self.debt.user_id != self.user_id:
            raise ValidationError({'debt': _("Debt record belongs to another account.")})

    @property
    def formatted_amount(self):
        return format_inr(self.amount)
