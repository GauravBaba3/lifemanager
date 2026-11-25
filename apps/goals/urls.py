from django.urls import path
from . import views

app_name = 'goals'

urlpatterns = [
    path('', views.goal_list_view, name='list'),
    path('create/', views.goal_create_view, name='create'),

    # Goal Categories
    path('categories/', views.category_list_view, name='categories'),
    path('categories/create/', views.category_create_view, name='category_create'),
    path('categories/<uuid:pk>/', views.category_detail_view, name='category_detail'),
    path('categories/<uuid:pk>/edit/', views.category_edit_view, name='category_edit'),
    path('categories/<uuid:pk>/delete/', views.category_delete_view, name='category_delete'),

    # Goal Detail & Operations
    path('<uuid:pk>/', views.goal_detail_view, name='detail'),
    path('<uuid:pk>/edit/', views.goal_edit_view, name='edit'),
    path('<uuid:pk>/archive/', views.goal_archive_view, name='archive'),
    path('<uuid:pk>/delete/', views.goal_delete_view, name='delete'),
    path('<uuid:pk>/progress/', views.goal_update_progress_view, name='update_progress'),
    path('<uuid:pk>/status/', views.goal_status_change_view, name='change_status'),
    path('<uuid:pk>/switch-mode/', views.goal_switch_mode_view, name='switch_mode'),
    path('<uuid:pk>/link-task/', views.goal_link_task_view, name='link_task'),
    path('<uuid:pk>/unlink-task/<uuid:task_pk>/', views.goal_unlink_task_view, name='unlink_task'),
    path('<uuid:pk>/link-habit/', views.goal_link_habit_view, name='link_habit'),
    path('<uuid:pk>/unlink-habit/<uuid:habit_pk>/', views.goal_unlink_habit_view, name='unlink_habit'),
]
