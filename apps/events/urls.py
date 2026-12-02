from django.urls import path

from . import views

app_name = 'events'

urlpatterns = [
    # Events Views
    path('', views.events_dashboard_view, name='dashboard'),
    path('list/', views.event_list_view, name='list'),
    path('create/', views.event_create_view, name='create'),
    path('<uuid:pk>/', views.event_detail_view, name='detail'),
    path('<uuid:pk>/edit/', views.event_edit_view, name='edit'),
    path('<uuid:pk>/reschedule/', views.event_reschedule_view, name='reschedule'),
    path('<uuid:pk>/status/', views.event_status_view, name='status'),
    path('<uuid:pk>/delete/', views.event_delete_view, name='delete'),

    # Reminder Views
    path('notifications/', views.notifications_center_view, name='notifications'),
    path('reminders/create/', views.standalone_reminder_create_view, name='reminder_create'),
    path('<uuid:event_pk>/reminders/add/', views.event_reminder_add_view, name='event_reminder_add'),
    path('reminders/<uuid:pk>/edit/', views.reminder_edit_view, name='reminder_edit'),
    path('reminders/<uuid:pk>/acknowledge/', views.reminder_acknowledge_view, name='reminder_acknowledge'),
    path('reminders/acknowledge-all/', views.reminder_acknowledge_all_view, name='reminder_acknowledge_all'),
    path('reminders/<uuid:pk>/cancel/', views.reminder_cancel_view, name='reminder_cancel'),
    path('reminders/<uuid:pk>/delete/', views.reminder_delete_view, name='reminder_delete'),

    # Notification Delivery & Push Subscription APIs
    path('api/notifications/poll/', views.notifications_poll_api, name='api_poll'),
    path('api/reminders/<uuid:pk>/browser-notified/', views.reminder_browser_notified_api, name='api_browser_notified'),
    path('api/reminders/<uuid:pk>/acknowledge/', views.reminder_acknowledge_api, name='api_acknowledge'),
    path('api/push-subscriptions/subscribe/', views.push_subscribe_api, name='api_push_subscribe'),
    path('api/push-subscriptions/unsubscribe/', views.push_unsubscribe_api, name='api_push_unsubscribe'),
    path('api/push-subscriptions/test/', views.push_test_api, name='api_push_test'),
    path('api/internal/dispatch-reminders/', views.internal_dispatch_reminders_api, name='api_internal_dispatch'),
]
