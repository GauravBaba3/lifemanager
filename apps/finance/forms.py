from decimal import Decimal

from django import forms
from django.utils.translation import gettext_lazy as _

from apps.habits.services import get_user_today

from .models import (
    Budget,
    DebtRecord,
    DebtRepayment,
    FinancialCategory,
    PaymentMethod,
    SavingsContribution,
    SavingsGoal,
    Transaction,
)


class FinancialCategoryForm(forms.ModelForm):
    class Meta:
        model = FinancialCategory
        fields = ['name', 'category_type', 'description', 'color', 'icon']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. Groceries, Salary, Utilities...'), 'required': 'required'}),
            'category_type': forms.Select(attrs={'class': 'form-input'}),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': _('Category description...')}),
            'color': forms.TextInput(attrs={'class': 'form-input', 'type': 'color', 'style': 'height: 42px; padding: 0.25rem 0.5rem; cursor: pointer;'}),
            'icon': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. wallet, shopping-bag, credit-card...')}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None and not getattr(self.instance, 'user_id', None):
            self.instance.user = user


class PaymentMethodForm(forms.ModelForm):
    class Meta:
        model = PaymentMethod
        fields = ['name']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. HDFC UPI, Cash Wallet...'), 'required': 'required'}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None and not getattr(self.instance, 'user_id', None):
            self.instance.user = user


class TransactionForm(forms.ModelForm):
    class Meta:
        model = Transaction
        fields = ['transaction_type', 'amount', 'date', 'category', 'payment_method', 'description']
        widgets = {
            'transaction_type': forms.Select(attrs={'class': 'form-input'}),
            'amount': forms.NumberInput(attrs={'class': 'form-input', 'step': '0.01', 'min': '0.01', 'placeholder': _('0.00 (INR)'), 'required': 'required'}),
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date', 'required': 'required'}),
            'category': forms.Select(attrs={'class': 'form-input'}),
            'payment_method': forms.Select(attrs={'class': 'form-input'}),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': _('Optional notes or merchant description...')}),
        }

    def __init__(self, *args, user=None, default_type=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None:
            if not getattr(self.instance, 'user_id', None):
                self.instance.user = user
            cat_qs = FinancialCategory.objects.filter(user=user).order_by('category_type', 'name')
            if default_type in ('INCOME', 'EXPENSE') and not self.is_bound and not getattr(self.instance, 'pk', None):
                self.fields['transaction_type'].initial = default_type
            self.fields['category'].queryset = cat_qs
            self.fields['category'].empty_label = _("Uncategorized")
            self.fields['payment_method'].queryset = PaymentMethod.objects.filter(user=user).order_by('-is_default', 'name')
            self.fields['payment_method'].empty_label = _("Unspecified Payment Method")
            if not self.is_bound and not getattr(self.instance, 'pk', None):
                self.fields['date'].initial = get_user_today(user)


class BudgetForm(forms.ModelForm):
    class Meta:
        model = Budget
        fields = ['category', 'period_type', 'allocated_amount', 'start_date', 'end_date', 'notes']
        widgets = {
            'category': forms.Select(attrs={'class': 'form-input'}),
            'period_type': forms.Select(attrs={'class': 'form-input'}),
            'allocated_amount': forms.NumberInput(attrs={'class': 'form-input', 'step': '0.01', 'min': '0.01', 'placeholder': _('e.g. 15000.00'), 'required': 'required'}),
            'start_date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'end_date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'notes': forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': _('Optional budget notes...')}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        self.fields['start_date'].required = False
        self.fields['end_date'].required = False
        if user is not None:
            if not getattr(self.instance, 'user_id', None):
                self.instance.user = user
            self.fields['category'].queryset = FinancialCategory.objects.filter(
                user=user, category_type='EXPENSE'
            ).order_by('name')
            self.fields['category'].empty_label = _("Overall Expenses (All Categories)")


class SavingsGoalForm(forms.ModelForm):
    class Meta:
        model = SavingsGoal
        fields = ['name', 'target_amount', 'target_date', 'is_emergency_fund', 'description']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. Emergency Reserve, Laptop Upgrade...'), 'required': 'required'}),
            'target_amount': forms.NumberInput(attrs={'class': 'form-input', 'step': '0.01', 'min': '0.01', 'placeholder': _('100000.00 (INR)'), 'required': 'required'}),
            'target_date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'is_emergency_fund': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': _('Purpose of this savings fund...')}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None and not getattr(self.instance, 'user_id', None):
            self.instance.user = user


class SavingsContributionForm(forms.ModelForm):
    class Meta:
        model = SavingsContribution
        fields = ['amount', 'date', 'description']
        widgets = {
            'amount': forms.NumberInput(attrs={'class': 'form-input', 'step': '0.01', 'min': '0.01', 'placeholder': _('5000.00 (INR)'), 'required': 'required'}),
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date', 'required': 'required'}),
            'description': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Optional contribution note...')}),
        }

    def __init__(self, *args, user=None, goal=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None:
            if not getattr(self.instance, 'user_id', None):
                self.instance.user = user
            if not self.is_bound and not getattr(self.instance, 'pk', None):
                self.fields['date'].initial = get_user_today(user)
        if goal is not None:
            self.instance.goal = goal
            self.instance.goal_name_snapshot = goal.name


class DebtRecordForm(forms.ModelForm):
    class Meta:
        model = DebtRecord
        fields = ['debt_type', 'person_name', 'original_amount', 'date', 'due_date', 'description']
        widgets = {
            'debt_type': forms.Select(attrs={'class': 'form-input'}),
            'person_name': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Person name...'), 'required': 'required'}),
            'original_amount': forms.NumberInput(attrs={'class': 'form-input', 'step': '0.01', 'min': '0.01', 'placeholder': _('10000.00 (INR)'), 'required': 'required'}),
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date', 'required': 'required'}),
            'due_date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': _('Context or terms...')}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None:
            if not getattr(self.instance, 'user_id', None):
                self.instance.user = user
            if not self.is_bound and not getattr(self.instance, 'pk', None):
                self.fields['date'].initial = get_user_today(user)
                self.instance.cached_outstanding_balance = Decimal('0.00')


class DebtRepaymentForm(forms.ModelForm):
    class Meta:
        model = DebtRepayment
        fields = ['amount', 'date', 'description']
        widgets = {
            'amount': forms.NumberInput(attrs={'class': 'form-input', 'step': '0.01', 'min': '0.01', 'placeholder': _('Repayment amount in ₹...'), 'required': 'required'}),
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date', 'required': 'required'}),
            'description': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Optional repayment note (UPI ref, cash, etc.)...')}),
        }

    def __init__(self, *args, user=None, debt=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None:
            if not getattr(self.instance, 'user_id', None):
                self.instance.user = user
            if not self.is_bound and not getattr(self.instance, 'pk', None):
                self.fields['date'].initial = get_user_today(user)
        if debt is not None:
            self.instance.debt = debt
            self.instance.person_name_snapshot = debt.person_name
