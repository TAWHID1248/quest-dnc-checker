from django.urls import path

from . import views

app_name = 'verifier'

urlpatterns = [
    path('jobs/<str:job_id>/', views.status, name='status'),
    path('jobs/<str:job_id>/cancel/', views.cancel, name='cancel'),
    path('jobs/<str:job_id>/download/', views.download, name='download'),
    path('<slug:service>/', views.home, name='home'),
]
