from django.urls import path

from . import commerce_views as views

urlpatterns = [
    path("", views.StoreView.as_view()),
    path("photos/<uuid:photo_id>/<str:size>/", views.PhotoView.as_view()),
    path("cart/", views.CartView.as_view()),
    path("checkout/", views.CheckoutView.as_view()),
    path("orders/", views.OrdersView.as_view()),
    path("orders/<uuid:pk>/<str:action>/", views.ResumeView.as_view()),
    path("stripe/webhook/", views.WebhookView.as_view()),
]
