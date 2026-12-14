from django.urls import path
from . import company_context_auth as views

urlpatterns = [
    path('authorize/', views.authorize),
    path('token/', views.token),
    path('userinfo/', views.userinfo),
]
