from django.urls import path

from . import views

app_name = 'finance'

urlpatterns = [
    path('', views.finance_dashboard_view, name='dashboard'),

    # Transactions (Income & Expense)
    path('transactions/', views.transaction_list_view, name='transactions'),
    path('transactions/create/', views.transaction_create_view, name='transaction_create'),
    path('transactions/<uuid:pk>/', views.transaction_detail_view, name='transaction_detail'),
    path('transactions/<uuid:pk>/edit/', views.transaction_edit_view, name='transaction_edit'),
    path('transactions/<uuid:pk>/delete/', views.transaction_delete_view, name='transaction_delete'),

    # Categories & Payment Methods
    path('categories/', views.category_list_view, name='categories'),
    path('categories/create/', views.category_create_view, name='category_create'),
    path('categories/<uuid:pk>/edit/', views.category_edit_view, name='category_edit'),
    path('categories/<uuid:pk>/delete/', views.category_delete_view, name='category_delete'),
    path('payment-methods/', views.payment_method_list_view, name='payment_methods'),
    path('payment-methods/<uuid:pk>/delete/', views.payment_method_delete_view, name='payment_method_delete'),

    # Budgets
    path('budgets/', views.budget_list_view, name='budgets'),
    path('budgets/create/', views.budget_create_view, name='budget_create'),
    path('budgets/<uuid:pk>/edit/', views.budget_edit_view, name='budget_edit'),
    path('budgets/<uuid:pk>/delete/', views.budget_delete_view, name='budget_delete'),

    # Savings Goals & Contributions
    path('savings/', views.savings_list_view, name='savings'),
    path('savings/create/', views.savings_create_view, name='savings_create'),
    path('savings/<uuid:pk>/', views.savings_detail_view, name='savings_detail'),
    path('savings/<uuid:pk>/edit/', views.savings_edit_view, name='savings_edit'),
    path('savings/<uuid:pk>/contribute/', views.savings_contribute_view, name='savings_contribute'),
    path('savings/contributions/<uuid:pk>/delete/', views.savings_contribution_delete_view, name='contribution_delete'),
    path('savings/<uuid:pk>/delete/', views.savings_delete_view, name='savings_delete'),

    # Debt Tracking & Repayments
    path('debts/', views.debt_list_view, name='debts'),
    path('debts/create/', views.debt_create_view, name='debt_create'),
    path('debts/<uuid:pk>/', views.debt_detail_view, name='debt_detail'),
    path('debts/<uuid:pk>/edit/', views.debt_edit_view, name='debt_edit'),
    path('debts/<uuid:pk>/repay/', views.debt_repay_view, name='debt_repay'),
    path('debts/repayments/<uuid:pk>/delete/', views.debt_repayment_delete_view, name='repayment_delete'),
    path('debts/<uuid:pk>/delete/', views.debt_delete_view, name='debt_delete'),
]
