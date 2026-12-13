from django.urls import path

from . import views

urlpatterns = [
    path('status/', views.license_status_view, name='licensing_status'),
    path('request/', views.license_request_view, name='licensing_request'),
    path('activate/', views.license_activation_view, name='licensing_activate'),
]
