from django.urls import path

from . import views

app_name = 'notes'

urlpatterns = [
    path('', views.note_list_view, name='list'),
    path('create/', views.note_create_view, name='create'),

    # Note Categories
    path('categories/', views.category_list_view, name='categories'),
    path('categories/create/', views.category_create_view, name='category_create'),
    path('categories/<uuid:pk>/', views.category_detail_view, name='category_detail'),
    path('categories/<uuid:pk>/edit/', views.category_edit_view, name='category_edit'),
    path('categories/<uuid:pk>/delete/', views.category_delete_view, name='category_delete'),

    # Shared Tags
    path('tags/', views.tag_list_view, name='tags'),
    path('tags/<uuid:pk>/delete/', views.tag_delete_view, name='tag_delete'),

    # Single Note & Revisions
    path('<uuid:pk>/', views.note_detail_view, name='detail'),
    path('<uuid:pk>/edit/', views.note_edit_view, name='edit'),
    path('<uuid:pk>/pin/', views.note_toggle_pin_view, name='toggle_pin'),
    path('<uuid:pk>/delete/', views.note_delete_view, name='delete'),
    path('<uuid:pk>/revisions/<uuid:rev_id>/restore/', views.note_restore_revision_view, name='restore_revision'),
]
