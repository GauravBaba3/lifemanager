from django.urls import path
from . import views

app_name = 'routines'

urlpatterns = [
    # Daily Planner
    path('', views.planner_view, name='planner'),
    path('planner/', views.planner_view, name='planner_alt'),

    # Occurrences (Activities)
    path('occurrences/new/', views.occurrence_create_view, name='occurrence_create'),
    path('occurrences/<uuid:pk>/edit/', views.occurrence_edit_view, name='occurrence_edit'),
    path('occurrences/<uuid:pk>/complete/', views.occurrence_complete_view, name='occurrence_complete'),
    path('occurrences/<uuid:pk>/skip/', views.occurrence_skip_view, name='occurrence_skip'),
    path('occurrences/<uuid:pk>/reschedule/', views.occurrence_reschedule_view, name='occurrence_reschedule'),
    path('occurrences/<uuid:pk>/delete/', views.occurrence_delete_view, name='occurrence_delete'),

    # Recurring Schedules
    path('schedules/', views.schedule_list_view, name='schedule_list'),
    path('schedules/new/', views.schedule_create_view, name='schedule_create'),
    path('schedules/<uuid:pk>/edit/', views.schedule_edit_view, name='schedule_edit'),
    path('schedules/<uuid:pk>/delete/', views.schedule_delete_view, name='schedule_delete'),

    # Routine Templates
    path('templates/', views.template_list_view, name='template_list'),
    path('templates/new/', views.template_create_view, name='template_create'),
    path('templates/<uuid:pk>/edit/', views.template_edit_view, name='template_edit'),
    path('templates/<uuid:pk>/delete/', views.template_delete_view, name='template_delete'),
    path('templates/<uuid:pk>/apply/', views.template_apply_view, name='template_apply'),

    # Categories
    path('categories/', views.category_list_view, name='category_list'),
    path('categories/<uuid:pk>/delete/', views.category_delete_view, name='category_delete'),
]
