from django.contrib import admin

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


@admin.register(FinancialCategory)
class FinancialCategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'category_type', 'user', 'color')
    list_filter = ('category_type',)


@admin.register(PaymentMethod)
class PaymentMethodAdmin(admin.ModelAdmin):
    list_display = ('name', 'user', 'is_default')


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    list_display = ('transaction_type', 'amount', 'date', 'category_name_snapshot', 'user', 'is_deleted')
    list_filter = ('transaction_type', 'is_deleted')


@admin.register(Budget)
class BudgetAdmin(admin.ModelAdmin):
    list_display = ('category_name_snapshot', 'period_type', 'start_date', 'end_date', 'allocated_amount', 'user')
    list_filter = ('period_type', 'is_deleted')


@admin.register(SavingsGoal)
class SavingsGoalAdmin(admin.ModelAdmin):
    list_display = ('name', 'target_amount', 'cached_current_amount', 'is_emergency_fund', 'is_completed', 'user')
    list_filter = ('is_emergency_fund', 'is_completed', 'is_deleted')


@admin.register(SavingsContribution)
class SavingsContributionAdmin(admin.ModelAdmin):
    list_display = ('goal_name_snapshot', 'amount', 'date', 'user')


@admin.register(DebtRecord)
class DebtRecordAdmin(admin.ModelAdmin):
    list_display = ('debt_type', 'person_name', 'original_amount', 'cached_outstanding_balance', 'status', 'user')
    list_filter = ('debt_type', 'status', 'is_deleted')


@admin.register(DebtRepayment)
class DebtRepaymentAdmin(admin.ModelAdmin):
    list_display = ('person_name_snapshot', 'amount', 'date', 'user')
