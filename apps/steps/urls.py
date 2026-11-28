from django.urls import path

from . import views

app_name = 'steps'

urlpatterns = [
    path('', views.steps_prototype_view, name='dashboard'),
    path('prototype/', views.steps_prototype_view, name='prototype'),
]
