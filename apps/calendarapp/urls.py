from django.urls import path

from . import views

app_name = 'calendarapp'

urlpatterns = [
    path('', views.calendar_view, name='view'),
    path('today/', views.today_view, name='today'),
    path('reschedule/', views.calendar_reschedule_view, name='reschedule'),
]
