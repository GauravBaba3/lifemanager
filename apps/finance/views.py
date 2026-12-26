from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from apps.habits.services import get_user_today

from .forms import (
    BudgetForm,
    DebtRecordForm,
    DebtRepaymentForm,
    FinancialCategoryForm,
    PaymentMethodForm,
    SavingsContributionForm,
    SavingsGoalForm,
    TransactionForm,
)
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
from .services import FinanceService
from .utils import format_inr, get_user_first_day_of_week

VALID_FINANCE_TABS = ('transactions', 'savings', 'debts', 'categories')


def _finance_tab_url(tab='transactions'):
    return f"{reverse('finance:dashboard')}?tab={tab}"


def _redirect_with_tab(request, tab):
    params = request.GET.copy()
    params['tab'] = tab
    return redirect(f"{reverse('finance:dashboard')}?{params.urlencode()}")


def _safe_next_url(request, default_url):
    next_url = (request.POST.get('next') or request.GET.get('next') or '').strip()
    if next_url.startswith('/') and not next_url.startswith('//'):
        return next_url
    return default_url


@login_required
def finance_dashboard_view(request):
    """
    Unified Personal Finance tabbed workspace (INR ₹):
    - transactions (default): Income & Expenses ledger + Record Entry modal + compact Budgets section
    - savings: Savings & Emergency Funds goals
    - debts: Debt tracking & repayments
    - categories: Income/Expense categories & payment methods link
    """
    FinanceService.ensure_default_payment_methods(request.user)
    today = get_user_today(request.user)

    active_tab = request.GET.get('tab', 'transactions').strip().lower()
    if active_tab not in VALID_FINANCE_TABS:
        active_tab = 'transactions'

    transactions_count = Transaction.objects.filter(user=request.user, is_deleted=False).count()
    savings_count = SavingsGoal.objects.filter(user=request.user, is_deleted=False).count()
    debts_count = DebtRecord.objects.filter(user=request.user, is_deleted=False).count()
    categories_count = FinancialCategory.objects.filter(user=request.user).count()

    context = {
        'today_date': today,
        'active_tab': active_tab,
        'transactions_count': transactions_count,
        'savings_count': savings_count,
        'debts_count': debts_count,
        'categories_count': categories_count,
        'clear_filter_url': _finance_tab_url(active_tab),
    }

    if active_tab == 'transactions':
        tx_qs = Transaction.objects.select_related('category', 'payment_method').filter(
            user=request.user, is_deleted=False
        )

        q = request.GET.get('q', '').strip()
        tx_type = request.GET.get('type', '').strip()
        cat_filter = request.GET.get('category', '').strip()
        pm_filter = request.GET.get('payment_method', '').strip()
        date_from = request.GET.get('date_from', '').strip()
        date_to = request.GET.get('date_to', '').strip()
        sort_by = request.GET.get('sort', '-date').strip()

        if q:
            tx_qs = tx_qs.filter(
                Q(description__icontains=q)
                | Q(category_name_snapshot__icontains=q)
                | Q(payment_method_name_snapshot__icontains=q)
            )
        if tx_type in ('INCOME', 'EXPENSE'):
            tx_qs = tx_qs.filter(transaction_type=tx_type)
        if cat_filter == 'uncategorized':
            tx_qs = tx_qs.filter(category__isnull=True)
        elif cat_filter:
            tx_qs = tx_qs.filter(category_id=cat_filter)
        if pm_filter:
            tx_qs = tx_qs.filter(payment_method_id=pm_filter)
        if date_from:
            try:
                tx_qs = tx_qs.filter(date__gte=date.fromisoformat(date_from))
            except ValueError:
                pass
        if date_to:
            try:
                tx_qs = tx_qs.filter(date__lte=date.fromisoformat(date_to))
            except ValueError:
                pass

        sort_map = {
            '-date': ('-date', '-created_at'),
            'date': ('date', 'created_at'),
            '-amount': ('-amount', '-date'),
            'amount': ('amount', '-date'),
        }
        tx_qs = tx_qs.order_by(*sort_map.get(sort_by, ('-date', '-created_at')))

        matched = list(tx_qs)
        income_sum = sum((t.amount for t in matched if t.transaction_type == 'INCOME'), start=0)
        expense_sum = sum((t.amount for t in matched if t.transaction_type == 'EXPENSE'), start=0)

        paginator = Paginator(matched, 25)
        page_obj = paginator.get_page(request.GET.get('page'))

        categories = FinancialCategory.objects.filter(user=request.user).order_by('category_type', 'name')
        payment_methods = PaymentMethod.objects.filter(user=request.user).order_by('-is_default', 'name')

        budgets = list(
            Budget.objects.select_related('category')
            .filter(user=request.user, is_deleted=False)
            .order_by('-start_date', 'category_name_snapshot')
        )
        active_budget_evals = []
        history_budget_evals = []
        for b in budgets:
            ev = FinanceService.evaluate_budget(request.user, b)
            if b.start_date <= today <= b.end_date:
                active_budget_evals.append(ev)
            else:
                history_budget_evals.append(ev)

        context.update({
            'page_obj': page_obj,
            'total_count': len(matched),
            'formatted_income_sum': format_inr(income_sum),
            'formatted_expense_sum': format_inr(expense_sum),
            'categories': categories,
            'payment_methods': payment_methods,
            'active_budget_evals': active_budget_evals,
            'history_budget_evals': history_budget_evals,
            'entry_form': TransactionForm(user=request.user, default_type='EXPENSE'),
            'q': q,
            'tx_type': tx_type,
            'cat_filter': cat_filter,
            'pm_filter': pm_filter,
            'date_from': date_from,
            'date_to': date_to,
            'sort_by': sort_by,
        })

    elif active_tab == 'savings':
        goals = list(
            SavingsGoal.objects.filter(user=request.user, is_deleted=False)
            .order_by('is_completed', '-is_emergency_fund', 'target_date', '-created_at')
        )
        total_saved = sum((g.cached_current_amount for g in goals), start=0)
        emergency_total = sum((g.cached_current_amount for g in goals if g.is_emergency_fund), start=0)
        context.update({
            'goals': goals,
            'formatted_total_saved': format_inr(total_saved),
            'formatted_emergency_total': format_inr(emergency_total),
        })

    elif active_tab == 'debts':
        debt_type = request.GET.get('type', '').strip()
        status_filter = request.GET.get('status', '').strip()

        debts_qs = DebtRecord.objects.filter(user=request.user, is_deleted=False)
        if debt_type in ('LENT', 'BORROWED'):
            debts_qs = debts_qs.filter(debt_type=debt_type)
        if status_filter in ('UNPAID', 'PARTIALLY_PAID', 'PAID'):
            debts_qs = debts_qs.filter(status=status_filter)

        debts = list(debts_qs.order_by('status', '-date', '-created_at'))
        all_active = list(DebtRecord.objects.filter(user=request.user, is_deleted=False))
        lent_outstanding = sum((d.cached_outstanding_balance for d in all_active if d.debt_type == 'LENT'), start=0)
        borrowed_outstanding = sum((d.cached_outstanding_balance for d in all_active if d.debt_type == 'BORROWED'), start=0)
        context.update({
            'debts': debts,
            'debt_type': debt_type,
            'status_filter': status_filter,
            'formatted_lent_outstanding': format_inr(lent_outstanding),
            'formatted_borrowed_outstanding': format_inr(borrowed_outstanding),
        })

    else:
        categories = FinancialCategory.objects.filter(user=request.user).annotate(
            tx_count=Count('transactions', filter=Q(transactions__is_deleted=False))
        ).order_by('category_type', 'name')
        context.update({
            'income_categories': [c for c in categories if c.category_type == 'INCOME'],
            'expense_categories': [c for c in categories if c.category_type == 'EXPENSE'],
            'payment_methods_count': PaymentMethod.objects.filter(user=request.user).count(),
        })

    return render(request, 'modules/finance/workspace.html', context)


# =============================================================================
# TRANSACTIONS (INCOME & EXPENSE)
# =============================================================================


@login_required
def transaction_list_view(request):
    return _redirect_with_tab(request, 'transactions')


@login_required
def transaction_create_view(request):
    FinanceService.ensure_default_payment_methods(request.user)
    default_type = request.GET.get('type', 'EXPENSE').upper()
    if default_type not in ('INCOME', 'EXPENSE'):
        default_type = 'EXPENSE'

    if request.method == 'POST':
        form = TransactionForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                tx = FinanceService.create_transaction(
                    user=request.user,
                    transaction_type=cleaned['transaction_type'],
                    amount=cleaned['amount'],
                    entry_date=cleaned['date'],
                    category=cleaned.get('category'),
                    payment_method=cleaned.get('payment_method'),
                    description=cleaned.get('description', ''),
                )
                messages.success(
                    request,
                    _("%(type)s transaction recorded (%(amt)s).") % {
                        'type': tx.get_transaction_type_display(),
                        'amt': tx.formatted_amount,
                    },
                )
                return redirect(_safe_next_url(request, _finance_tab_url('transactions')))
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = TransactionForm(user=request.user, default_type=default_type)

    return render(request, 'modules/finance/transaction_form.html', {
        'form': form,
        'is_create': True,
    })


@login_required
def transaction_detail_view(request, pk):
    tx = get_object_or_404(
        Transaction.objects.select_related('category', 'payment_method'),
        pk=pk,
        user=request.user,
        is_deleted=False,
    )
    return render(request, 'modules/finance/transaction_detail.html', {'tx': tx})


@login_required
def transaction_edit_view(request, pk):
    FinanceService.ensure_default_payment_methods(request.user)
    tx = get_object_or_404(Transaction, pk=pk, user=request.user, is_deleted=False)
    if request.method == 'POST':
        form = TransactionForm(request.POST, instance=tx, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                FinanceService.update_transaction(
                    user=request.user,
                    tx=tx,
                    transaction_type=cleaned['transaction_type'],
                    amount=cleaned['amount'],
                    entry_date=cleaned['date'],
                    category=cleaned.get('category'),
                    payment_method=cleaned.get('payment_method'),
                    description=cleaned.get('description', ''),
                    update_category_field=True,
                    update_payment_field=True,
                )
                messages.success(request, _("Transaction updated."))
                return redirect('finance:transaction_detail', pk=tx.pk)
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = TransactionForm(instance=tx, user=request.user)

    return render(request, 'modules/finance/transaction_form.html', {
        'form': form,
        'tx': tx,
        'is_create': False,
    })


@login_required
@require_POST
def transaction_delete_view(request, pk):
    tx = get_object_or_404(Transaction, pk=pk, user=request.user, is_deleted=False)
    FinanceService.delete_transaction(request.user, tx)
    messages.success(request, _("Transaction moved to Recycle Bin."))
    return redirect(_finance_tab_url('transactions'))


# =============================================================================
# CATEGORIES & PAYMENT METHODS
# =============================================================================


@login_required
def category_list_view(request):
    return _redirect_with_tab(request, 'categories')


@login_required
def category_create_view(request):
    if request.method == 'POST':
        form = FinancialCategoryForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                FinanceService.create_category(
                    user=request.user,
                    name=cleaned['name'],
                    category_type=cleaned['category_type'],
                    description=cleaned.get('description', ''),
                    color=cleaned.get('color', '#10B981'),
                    icon=cleaned.get('icon', 'credit-card'),
                )
                messages.success(request, _("Financial category created."))
                return redirect(_finance_tab_url('categories'))
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = FinancialCategoryForm(user=request.user)
    return render(request, 'modules/finance/category_form.html', {'form': form, 'is_create': True})


@login_required
def category_edit_view(request, pk):
    cat = get_object_or_404(FinancialCategory, pk=pk, user=request.user)
    if request.method == 'POST':
        form = FinancialCategoryForm(request.POST, instance=cat, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                FinanceService.update_category(
                    user=request.user,
                    category=cat,
                    name=cleaned['name'],
                    category_type=cleaned['category_type'],
                    description=cleaned.get('description', ''),
                    color=cleaned.get('color', '#10B981'),
                    icon=cleaned.get('icon', 'credit-card'),
                )
                messages.success(request, _("Financial category updated."))
                return redirect(_finance_tab_url('categories'))
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = FinancialCategoryForm(instance=cat, user=request.user)
    return render(request, 'modules/finance/category_form.html', {'form': form, 'category': cat, 'is_create': False})


@login_required
def category_delete_view(request, pk):
    cat = get_object_or_404(FinancialCategory, pk=pk, user=request.user)
    other_categories = FinancialCategory.objects.filter(
        user=request.user, category_type=cat.category_type
    ).exclude(pk=cat.pk).order_by('name')
    attached_count = Transaction.objects.filter(user=request.user, category=cat, is_deleted=False).count()

    if request.method == 'POST':
        reassign_id = request.POST.get('reassign_to') or None
        reassign_to = get_object_or_404(FinancialCategory, pk=reassign_id, user=request.user) if reassign_id else None
        FinanceService.delete_category(request.user, cat, reassign_to=reassign_to)
        messages.success(request, _("Category deleted cleanly while preserving transactions."))
        return redirect(_finance_tab_url('categories'))

    return render(request, 'modules/finance/category_confirm_delete.html', {
        'category': cat,
        'other_categories': other_categories,
        'attached_count': attached_count,
    })


@login_required
def payment_method_list_view(request):
    FinanceService.ensure_default_payment_methods(request.user)
    if request.method == 'POST':
        form = PaymentMethodForm(request.POST, user=request.user)
        if form.is_valid():
            try:
                FinanceService.create_payment_method(request.user, form.cleaned_data['name'])
                messages.success(request, _("Custom payment method added."))
                return redirect('finance:payment_methods')
            except ValidationError as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = PaymentMethodForm(user=request.user)

    methods = PaymentMethod.objects.filter(user=request.user).annotate(
        tx_count=Count('transactions', filter=Q(transactions__is_deleted=False))
    ).order_by('-is_default', 'name')
    return render(request, 'modules/finance/payment_method_list.html', {'methods': methods, 'form': form})


@login_required
@require_POST
def payment_method_delete_view(request, pk):
    pm = get_object_or_404(PaymentMethod, pk=pk, user=request.user)
    FinanceService.delete_payment_method(request.user, pm)
    messages.success(request, _("Payment method deleted; existing transaction snapshots preserved."))
    return redirect('finance:payment_methods')


# =============================================================================
# BUDGETS
# =============================================================================


@login_required
def budget_list_view(request):
    return _redirect_with_tab(request, 'transactions')


@login_required
def budget_create_view(request):
    if request.method == 'POST':
        form = BudgetForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                FinanceService.create_budget(
                    user=request.user,
                    allocated_amount=cleaned['allocated_amount'],
                    period_type=cleaned['period_type'],
                    category=cleaned.get('category'),
                    start_date=cleaned.get('start_date'),
                    end_date=cleaned.get('end_date'),
                    notes=cleaned.get('notes', ''),
                )
                messages.success(request, _("Budget saved successfully."))
                return redirect(_finance_tab_url('transactions'))
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = BudgetForm(user=request.user)

    return render(request, 'modules/finance/budget_form.html', {
        'form': form,
        'is_create': True,
        'first_day_label': dict(request.user.settings.FIRST_DAY_CHOICES).get(
            get_user_first_day_of_week(request.user), 'Monday'
        ) if hasattr(request.user, 'settings') else 'Monday',
    })


@login_required
def budget_edit_view(request, pk):
    budget = get_object_or_404(Budget, pk=pk, user=request.user, is_deleted=False)
    if request.method == 'POST':
        form = BudgetForm(request.POST, instance=budget, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                FinanceService.update_budget(
                    user=request.user,
                    budget=budget,
                    allocated_amount=cleaned['allocated_amount'],
                    period_type=cleaned['period_type'],
                    category=cleaned.get('category'),
                    start_date=cleaned.get('start_date') or budget.start_date,
                    end_date=cleaned.get('end_date') or budget.end_date,
                    notes=cleaned.get('notes', ''),
                    update_category=True,
                )
                messages.success(request, _("Budget updated."))
                return redirect(_finance_tab_url('transactions'))
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = BudgetForm(instance=budget, user=request.user)

    return render(request, 'modules/finance/budget_form.html', {
        'form': form,
        'budget': budget,
        'is_create': False,
    })


@login_required
@require_POST
def budget_delete_view(request, pk):
    budget = get_object_or_404(Budget, pk=pk, user=request.user, is_deleted=False)
    FinanceService.delete_budget(request.user, budget)
    messages.success(request, _("Budget moved to Recycle Bin."))
    return redirect(_finance_tab_url('transactions'))


# =============================================================================
# SAVINGS GOALS & LEDGER CONTRIBUTIONS
# =============================================================================


@login_required
def savings_list_view(request):
    return _redirect_with_tab(request, 'savings')


@login_required
def savings_create_view(request):
    if request.method == 'POST':
        form = SavingsGoalForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                goal = FinanceService.create_savings_goal(
                    user=request.user,
                    name=cleaned['name'],
                    target_amount=cleaned['target_amount'],
                    target_date=cleaned.get('target_date'),
                    is_emergency_fund=bool(cleaned.get('is_emergency_fund')),
                    description=cleaned.get('description', ''),
                )
                messages.success(request, _("Savings goal created."))
                return redirect('finance:savings_detail', pk=goal.pk)
            except ValidationError as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = SavingsGoalForm(user=request.user)
    return render(request, 'modules/finance/savings_form.html', {'form': form, 'is_create': True})


@login_required
def savings_detail_view(request, pk):
    goal = get_object_or_404(SavingsGoal, pk=pk, user=request.user, is_deleted=False)
    contributions = list(goal.contributions.order_by('-date', '-created_at'))
    contrib_form = SavingsContributionForm(user=request.user, goal=goal)
    return render(request, 'modules/finance/savings_detail.html', {
        'goal': goal,
        'contributions': contributions,
        'contrib_form': contrib_form,
    })


@login_required
def savings_edit_view(request, pk):
    goal = get_object_or_404(SavingsGoal, pk=pk, user=request.user, is_deleted=False)
    if request.method == 'POST':
        form = SavingsGoalForm(request.POST, instance=goal, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                FinanceService.update_savings_goal(
                    user=request.user,
                    goal=goal,
                    name=cleaned['name'],
                    target_amount=cleaned['target_amount'],
                    target_date=cleaned.get('target_date'),
                    is_emergency_fund=bool(cleaned.get('is_emergency_fund')),
                    description=cleaned.get('description', ''),
                    update_target_date=True,
                )
                messages.success(request, _("Savings goal updated."))
                return redirect('finance:savings_detail', pk=goal.pk)
            except ValidationError as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = SavingsGoalForm(instance=goal, user=request.user)
    return render(request, 'modules/finance/savings_form.html', {'form': form, 'goal': goal, 'is_create': False})


@login_required
@require_POST
def savings_contribute_view(request, pk):
    goal = get_object_or_404(SavingsGoal, pk=pk, user=request.user, is_deleted=False)
    form = SavingsContributionForm(request.POST, user=request.user, goal=goal)
    if form.is_valid():
        cleaned = form.cleaned_data
        try:
            c = FinanceService.add_savings_contribution(
                user=request.user,
                goal=goal,
                amount=cleaned['amount'],
                entry_date=cleaned['date'],
                description=cleaned.get('description', ''),
            )
            messages.success(
                request,
                _("Savings contribution recorded (%(amt)s). Note: contributions do not count as earned income.") % {
                    'amt': c.formatted_amount
                },
            )
        except ValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            messages.error(request, msg)
    else:
        messages.error(request, _("Please enter a valid positive contribution amount and date."))
    return redirect('finance:savings_detail', pk=goal.pk)


@login_required
@require_POST
def savings_contribution_delete_view(request, pk):
    contrib = get_object_or_404(SavingsContribution, pk=pk, user=request.user)
    goal_id = contrib.goal_id
    FinanceService.delete_savings_contribution(request.user, contrib)
    messages.success(request, _("Savings contribution removed and balance recalculated."))
    return redirect('finance:savings_detail', pk=goal_id)


@login_required
@require_POST
def savings_delete_view(request, pk):
    goal = get_object_or_404(SavingsGoal, pk=pk, user=request.user, is_deleted=False)
    FinanceService.delete_savings_goal(request.user, goal)
    messages.success(request, _("Savings goal moved to Recycle Bin."))
    return redirect(_finance_tab_url('savings'))


# =============================================================================
# DEBT RECORDS & PARTIAL REPAYMENTS
# =============================================================================


@login_required
def debt_list_view(request):
    return _redirect_with_tab(request, 'debts')


@login_required
def debt_create_view(request):
    if request.method == 'POST':
        form = DebtRecordForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                debt = FinanceService.create_debt(
                    user=request.user,
                    debt_type=cleaned['debt_type'],
                    person_name=cleaned['person_name'],
                    original_amount=cleaned['original_amount'],
                    entry_date=cleaned['date'],
                    due_date=cleaned.get('due_date'),
                    description=cleaned.get('description', ''),
                )
                messages.success(request, _("Debt record created."))
                return redirect('finance:debt_detail', pk=debt.pk)
            except ValidationError as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = DebtRecordForm(user=request.user)
    return render(request, 'modules/finance/debt_form.html', {'form': form, 'is_create': True})


@login_required
def debt_detail_view(request, pk):
    debt = get_object_or_404(DebtRecord, pk=pk, user=request.user, is_deleted=False)
    repayments = list(debt.repayments.order_by('-date', '-created_at'))
    repay_form = DebtRepaymentForm(user=request.user, debt=debt)
    return render(request, 'modules/finance/debt_detail.html', {
        'debt': debt,
        'repayments': repayments,
        'repay_form': repay_form,
    })


@login_required
def debt_edit_view(request, pk):
    debt = get_object_or_404(DebtRecord, pk=pk, user=request.user, is_deleted=False)
    if request.method == 'POST':
        form = DebtRecordForm(request.POST, instance=debt, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                FinanceService.update_debt(
                    user=request.user,
                    debt=debt,
                    debt_type=cleaned['debt_type'],
                    person_name=cleaned['person_name'],
                    original_amount=cleaned['original_amount'],
                    entry_date=cleaned['date'],
                    due_date=cleaned.get('due_date'),
                    description=cleaned.get('description', ''),
                    update_due_date=True,
                )
                messages.success(request, _("Debt record updated."))
                return redirect('finance:debt_detail', pk=debt.pk)
            except ValidationError as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = DebtRecordForm(instance=debt, user=request.user)
    return render(request, 'modules/finance/debt_form.html', {'form': form, 'debt': debt, 'is_create': False})


@login_required
@require_POST
def debt_repay_view(request, pk):
    debt = get_object_or_404(DebtRecord, pk=pk, user=request.user, is_deleted=False)
    form = DebtRepaymentForm(request.POST, user=request.user, debt=debt)
    if form.is_valid():
        cleaned = form.cleaned_data
        try:
            rep = FinanceService.add_debt_repayment(
                user=request.user,
                debt=debt,
                amount=cleaned['amount'],
                entry_date=cleaned['date'],
                description=cleaned.get('description', ''),
            )
            messages.success(
                request,
                _("Partial/full repayment recorded (%(amt)s). Outstanding updated.") % {'amt': rep.formatted_amount},
            )
        except ValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            messages.error(request, msg)
    else:
        messages.error(request, _("Please enter a valid positive repayment amount and date."))
    return redirect('finance:debt_detail', pk=debt.pk)


@login_required
@require_POST
def debt_repayment_delete_view(request, pk):
    repayment = get_object_or_404(DebtRepayment, pk=pk, user=request.user)
    debt_id = repayment.debt_id
    FinanceService.delete_debt_repayment(request.user, repayment)
    messages.success(request, _("Repayment removed and outstanding balance recalculated."))
    return redirect('finance:debt_detail', pk=debt_id)


@login_required
@require_POST
def debt_delete_view(request, pk):
    debt = get_object_or_404(DebtRecord, pk=pk, user=request.user, is_deleted=False)
    FinanceService.delete_debt(request.user, debt)
    messages.success(request, _("Debt record moved to Recycle Bin."))
    return redirect(_finance_tab_url('debts'))
