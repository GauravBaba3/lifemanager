from django.urls import path

from . import views

app_name = 'study'

urlpatterns = [
    path('', views.study_dashboard_view, name='dashboard'),

    # Subjects & Curriculum Tree
    path('subjects/', views.subject_list_view, name='subjects'),
    path('subjects/create/', views.subject_create_view, name='subject_create'),
    path('subjects/<uuid:pk>/', views.subject_detail_view, name='subject_detail'),
    path('subjects/<uuid:pk>/edit/', views.subject_edit_view, name='subject_edit'),
    path('subjects/<uuid:pk>/archive/', views.subject_archive_view, name='subject_archive'),
    path('subjects/<uuid:pk>/delete/', views.subject_delete_view, name='subject_delete'),

    # Topics & Subtopics
    path('subjects/<uuid:subject_pk>/topics/create/', views.topic_create_view, name='topic_create'),
    path('topics/<uuid:pk>/', views.topic_redirect_view, name='topic_redirect'),
    path('topics/<uuid:pk>/edit/', views.topic_edit_view, name='topic_edit'),
    path('topics/<uuid:pk>/toggle/', views.topic_toggle_view, name='topic_toggle'),
    path('topics/<uuid:pk>/delete/', views.topic_delete_view, name='topic_delete'),

    path('topics/<uuid:topic_pk>/subtopics/create/', views.subtopic_create_view, name='subtopic_create'),
    path('subtopics/<uuid:pk>/', views.subtopic_redirect_view, name='subtopic_redirect'),
    path('subtopics/<uuid:pk>/edit/', views.subtopic_edit_view, name='subtopic_edit'),
    path('subtopics/<uuid:pk>/toggle/', views.subtopic_toggle_view, name='subtopic_toggle'),
    path('subtopics/<uuid:pk>/delete/', views.subtopic_delete_view, name='subtopic_delete'),

    # Study Planner (Daily / Weekly Planned vs Actual)
    path('planner/', views.study_planner_view, name='planner'),
    path('planner/create/', views.schedule_create_view, name='schedule_create'),
    path('planner/<uuid:pk>/edit/', views.schedule_edit_view, name='schedule_edit'),
    path('planner/<uuid:pk>/toggle/', views.schedule_toggle_view, name='schedule_toggle'),
    path('planner/<uuid:pk>/delete/', views.schedule_delete_view, name='schedule_delete'),

    # Study Hours Log & Analytics (Reusing TimeTracking TimeEntry & TimerSession)
    path('hours/', views.study_hours_view, name='hours'),
    path('hours/log/', views.study_hours_log_view, name='hours_log'),
    path('hours/<uuid:pk>/edit/', views.study_hours_edit_view, name='hours_edit'),
    path('hours/<uuid:pk>/delete/', views.study_hours_delete_view, name='hours_delete'),

    # Integrations with Tasks, Goals, Habits, and Notes
    path('subjects/<uuid:subject_pk>/tasks/create/', views.study_task_create_view, name='study_task_create'),
    path('subjects/<uuid:subject_pk>/tasks/link/', views.study_task_link_view, name='study_task_link'),
    path('links/tasks/<uuid:pk>/unlink/', views.study_task_unlink_view, name='study_task_unlink'),
    path('subjects/<uuid:subject_pk>/goals/link/', views.study_goal_link_view, name='study_goal_link'),
    path('links/goals/<uuid:pk>/unlink/', views.study_goal_unlink_view, name='study_goal_unlink'),
    path('subjects/<uuid:subject_pk>/habits/link/', views.study_habit_link_view, name='study_habit_link'),
    path('links/habits/<uuid:pk>/unlink/', views.study_habit_unlink_view, name='study_habit_unlink'),
    path('subjects/<uuid:subject_pk>/notes/create/', views.study_note_create_view, name='study_note_create'),
    path('subjects/<uuid:subject_pk>/notes/link/', views.study_note_link_view, name='study_note_link'),
    path('links/notes/<uuid:pk>/unlink/', views.study_note_unlink_view, name='study_note_unlink'),
]
