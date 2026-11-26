from django.urls import path
from . import views

app_name = 'habits'

urlpatterns = [
    path('', views.habit_list_view, name='list'),
    path('analytics/', views.habit_analytics_view, name='analytics'),
    path('create/', views.habit_create_view, name='create'),

    # Habit Categories
    path('categories/', views.category_list_view, name='categories'),
    path('categories/create/', views.category_create_view, name='category_create'),
    path('categories/<uuid:pk>/', views.category_detail_view, name='category_detail'),
    path('categories/<uuid:pk>/edit/', views.category_edit_view, name='category_edit'),
    path('categories/<uuid:pk>/delete/', views.category_delete_view, name='category_delete'),

    # Single Habit Views & Actions
    path('<uuid:pk>/', views.habit_detail_view, name='detail'),
    path('<uuid:pk>/edit/', views.habit_edit_view, name='edit'),
    path('<uuid:pk>/archive/', views.habit_archive_view, name='archive'),
    path('<uuid:pk>/delete/', views.habit_delete_view, name='delete'),
    path('<uuid:pk>/complete/', views.habit_complete_view, name='complete'),
    path('<uuid:pk>/undo-complete/', views.habit_undo_complete_view, name='undo_complete'),
    path('<uuid:pk>/skip/', views.habit_skip_view, name='skip'),
    path('<uuid:pk>/restore-skip/', views.habit_restore_skip_view, name='restore_skip'),
    path('<uuid:pk>/reschedule/', views.habit_reschedule_view, name='reschedule'),
]
