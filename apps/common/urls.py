from django.urls import path
from . import views

app_name = 'common'

urlpatterns = [
    path('activity-log/', views.activity_log_view, name='activity_log'),
    path('recycle-bin/', views.recycle_bin_view, name='recycle_bin'),
    path('recycle-bin/<uuid:item_id>/restore/', views.recycle_bin_restore_view, name='recycle_bin_restore'),
    path('recycle-bin/<uuid:item_id>/delete/', views.recycle_bin_delete_view, name='recycle_bin_delete'),
    path('recycle-bin/bulk/', views.recycle_bin_bulk_action_view, name='recycle_bin_bulk'),
    path('retention-settings/', views.retention_settings_view, name='retention_settings'),
    path('search/', views.global_search_view, name='global_search'),
    path('areas/', views.areas_tags_view, name='areas'),
    path('areas/<uuid:pk>/delete/', views.area_tag_delete_view, name='area_delete'),
]
