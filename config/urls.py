from django.contrib import admin
from django.urls import path, include
from django.shortcuts import redirect
from django.views.generic import RedirectView

from apps.pwa import views as pwa_views

def root_redirect(request):
    if request.user.is_authenticated:
        return redirect('dashboard:index')
    return redirect('accounts:login')

urlpatterns = [
    path('admin/', admin.site.urls),
    path('', root_redirect, name='root'),
    path('today/', RedirectView.as_view(pattern_name='calendarapp:today', permanent=False), name='today_redirect'),
    path('accounts/', include('apps.accounts.urls', namespace='accounts')),
    path('common/', include('apps.common.urls', namespace='common')),
    path('tasks/', include('apps.tasks.urls', namespace='tasks')),
    path('habits/', include('apps.habits.urls', namespace='habits')),
    path('goals/', include('apps.goals.urls', namespace='goals')),
    path('notes/', include('apps.notes.urls', namespace='notes')),
    path('journal/', include('apps.journal.urls', namespace='journal')),
    path('finance/', include('apps.finance.urls', namespace='finance')),
    path('study/', include('apps.study.urls', namespace='study')),
    path('ideas/', include('apps.ideas.urls', namespace='ideas')),
    path('events/', include('apps.events.urls', namespace='events')),
    path('steps/', include('apps.steps.urls', namespace='steps')),
    path('calendar/', include('apps.calendarapp.urls', namespace='calendarapp')),
    path('dashboard/', include('apps.dashboard.urls', namespace='dashboard')),
    path('manifest.webmanifest', pwa_views.manifest_view, name='pwa_manifest'),
    path('sw.js', pwa_views.service_worker_view, name='pwa_sw'),
    path('offline/', pwa_views.offline_page_view, name='pwa_offline'),
]
