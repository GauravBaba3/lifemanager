from django.urls import path

from . import views

app_name = 'time_tracking'

urlpatterns = [
    path('', views.timer_workspace_view, name='workspace'),
    path('api/status/', views.timer_status_api_view, name='api_status'),
    path('timer/start/', views.timer_start_view, name='timer_start'),
    path('timer/<uuid:pk>/pause/', views.timer_pause_view, name='timer_pause'),
    path('timer/<uuid:pk>/resume/', views.timer_resume_view, name='timer_resume'),
    path('timer/<uuid:pk>/stop/', views.timer_stop_view, name='timer_stop'),
    path('timer/<uuid:pk>/reset/', views.timer_reset_view, name='timer_reset'),
    path('history/', views.entry_history_view, name='history'),
    path('analytics/', views.analytics_view, name='analytics'),
    path('entries/manual/create/', views.manual_entry_create_view, name='manual_create'),
    path('entries/<uuid:pk>/', views.entry_detail_view, name='entry_detail'),
    path('entries/<uuid:pk>/edit/', views.manual_entry_edit_view, name='manual_edit'),
    path('entries/<uuid:pk>/delete/', views.manual_entry_delete_view, name='manual_delete'),
]
