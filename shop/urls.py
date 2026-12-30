from django.urls import path

from .commerce_views import AdminOrdersView, SalesView
from .views import CatalogueView, PhotoView, ProductView, SettingsView

urlpatterns = [
    path("sales/", SalesView.as_view()),
    path("orders/", AdminOrdersView.as_view(http_method_names=["get", "head", "options"])),
    path("orders/<uuid:pk>/", AdminOrdersView.as_view(http_method_names=["post", "options"])),
    path("products/", CatalogueView.as_view(), name="shop_admin_products"),
    path("products/<uuid:product_id>/", ProductView.as_view(), name="shop_admin_product"),
    path("photos/<uuid:photo_id>/<str:size>/", PhotoView.as_view(), name="shop_admin_photo"),
    path("settings/", SettingsView.as_view(), name="shop_admin_settings"),
]
