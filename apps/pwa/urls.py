from django.urls import path

from . import views

app_name = 'pwa'

urlpatterns = [
    path('api/sync/', views.sync_batch_api, name='api_sync'),
    path('api/status/', views.sync_status_api, name='api_status'),
]
