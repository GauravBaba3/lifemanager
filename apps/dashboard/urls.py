from django.urls import path

from . import views

app_name = 'dashboard'

urlpatterns = [
    path('', views.dashboard_view, name='index'),
    path('api/layout/', views.save_layout_api, name='api_layout'),
    path('api/layout/reset/', views.reset_layout_api, name='api_reset'),
]
