from django.urls import path

from . import views

app_name = 'ideas'

urlpatterns = [
    path('', views.idea_pipeline_view, name='pipeline'),
    path('list/', views.idea_list_view, name='list'),
    path('create/', views.idea_create_view, name='create'),

    # Idea Categories
    path('categories/', views.category_list_view, name='categories'),
    path('categories/create/', views.category_create_view, name='category_create'),
    path('categories/<uuid:pk>/edit/', views.category_edit_view, name='category_edit'),
    path('categories/<uuid:pk>/delete/', views.category_delete_view, name='category_delete'),

    # Individual Idea & Pipeline Workflows
    path('<uuid:pk>/', views.idea_detail_view, name='detail'),
    path('<uuid:pk>/edit/', views.idea_edit_view, name='edit'),
    path('<uuid:pk>/transition/', views.idea_transition_view, name='transition'),
    path('<uuid:pk>/pin/', views.idea_toggle_pin_view, name='toggle_pin'),
    path('<uuid:pk>/delete/', views.idea_delete_view, name='delete'),

    # Non-Duplicating Links to Tasks, Goals & Notes
    path('<uuid:pk>/tasks/create/', views.idea_task_create_view, name='task_create'),
    path('<uuid:pk>/tasks/link/', views.idea_task_link_view, name='task_link'),
    path('links/tasks/<uuid:link_pk>/unlink/', views.idea_task_unlink_view, name='task_unlink'),
    path('<uuid:pk>/goals/link/', views.idea_goal_link_view, name='goal_link'),
    path('links/goals/<uuid:link_pk>/unlink/', views.idea_goal_unlink_view, name='goal_unlink'),
    path('<uuid:pk>/notes/create/', views.idea_note_create_view, name='note_create'),
    path('<uuid:pk>/notes/link/', views.idea_note_link_view, name='note_link'),
    path('links/notes/<uuid:link_pk>/unlink/', views.idea_note_unlink_view, name='note_unlink'),
]
