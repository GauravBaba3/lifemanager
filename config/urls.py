from django.contrib import admin
from django.urls import path, include
from django.shortcuts import redirect

def root_redirect(request):
    if request.user.is_authenticated:
        return redirect('dashboard:index')
    return redirect('accounts:login')

urlpatterns = [
    path('admin/', admin.site.urls),
    path('', root_redirect, name='root'),
    path('accounts/', include('apps.accounts.urls', namespace='accounts')),
    path('common/', include('apps.common.urls', namespace='common')),
    path('routines/', include('apps.routines.urls', namespace='routines')),
    path('tasks/', include('apps.tasks.urls', namespace='tasks')),
    path('habits/', include('apps.habits.urls', namespace='habits')),
    path('goals/', include('apps.goals.urls', namespace='goals')),
    path('time/', include('apps.time_tracking.urls', namespace='time_tracking')),
    path('notes/', include('apps.notes.urls', namespace='notes')),
    path('journal/', include('apps.journal.urls', namespace='journal')),
    path('finance/', include('apps.finance.urls', namespace='finance')),
    path('study/', include('apps.study.urls', namespace='study')),
    path('ideas/', include('apps.ideas.urls', namespace='ideas')),
    path('events/', include('apps.events.urls', namespace='events')),
    path('steps/', include('apps.steps.urls', namespace='steps')),
    path('vault/', include('apps.vault.urls', namespace='vault')),
    path('calendar/', include('apps.calendarapp.urls', namespace='calendarapp')),
    path('dashboard/', include('apps.dashboard.urls', namespace='dashboard')),
]
