from django.urls import path

from . import views

app_name = 'journal'

urlpatterns = [
    path('', views.journal_list_view, name='list'),
    path('by-date/', views.journal_by_date_view, name='by_date'),
    path('create/', views.journal_create_view, name='create'),
    path('<uuid:pk>/', views.journal_detail_view, name='detail'),
    path('<uuid:pk>/edit/', views.journal_edit_view, name='edit'),
    path('<uuid:pk>/delete/', views.journal_delete_view, name='delete'),
]
