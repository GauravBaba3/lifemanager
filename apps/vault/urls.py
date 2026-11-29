from django.urls import path

from . import views

app_name = 'vault'

urlpatterns = [
    path('', views.vault_explorer_view, name='explorer'),
    path('folder/<uuid:pk>/', views.vault_explorer_view, name='folder'),
    path('folders/create/', views.folder_create_view, name='folder_create'),
    path('folders/<uuid:pk>/edit/', views.folder_edit_view, name='folder_edit'),
    path('folders/<uuid:pk>/delete/', views.folder_delete_view, name='folder_delete'),
    path('files/upload/', views.file_upload_view, name='file_upload'),
    path('files/<uuid:pk>/', views.file_detail_view, name='file_detail'),
    path('files/<uuid:pk>/preview/', views.file_preview_view, name='file_preview'),
    path('files/<uuid:pk>/download/', views.file_download_view, name='file_download'),
    path('files/<uuid:pk>/rename/', views.file_rename_view, name='file_rename'),
    path('files/<uuid:pk>/move/', views.file_move_view, name='file_move'),
    path('files/<uuid:pk>/favorite/', views.file_favorite_toggle_view, name='file_favorite'),
    path('files/<uuid:pk>/delete/', views.file_delete_view, name='file_delete'),
    path('queue/', views.deletion_queue_view, name='queue_status'),
    path('api/storage/', views.storage_summary_api, name='api_storage'),
]
