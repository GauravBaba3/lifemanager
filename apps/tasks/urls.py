from django.urls import path
from . import views

app_name = 'tasks'

urlpatterns = [
    # Task List & Details
    path('', views.task_list_view, name='list'),
    path('new/', views.task_create_view, name='create'),
    path('<uuid:pk>/', views.task_detail_view, name='detail'),
    path('<uuid:pk>/edit/', views.task_edit_view, name='edit'),
    path('<uuid:pk>/delete/', views.task_delete_view, name='delete'),
    path('<uuid:pk>/complete/', views.task_complete_view, name='complete'),
    path('<uuid:pk>/status/', views.task_status_change_view, name='status_change'),

    # Subtasks
    path('<uuid:pk>/subtasks/new/', views.subtask_create_view, name='subtask_create'),

    # Dependencies
    path('<uuid:pk>/dependencies/add/', views.dependency_add_view, name='dependency_add'),
    path('<uuid:pk>/dependencies/remove/<uuid:prereq_pk>/', views.dependency_remove_view, name='dependency_remove'),

    # Categories
    path('categories/', views.category_list_view, name='categories'),
    path('categories/new/', views.category_create_view, name='category_create'),
    path('categories/<uuid:pk>/edit/', views.category_edit_view, name='category_edit'),
    path('categories/<uuid:pk>/delete/', views.category_delete_view, name='category_delete'),
]
