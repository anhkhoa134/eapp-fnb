from django.urls import path

from . import views

app_name = "app_control"

# Gắn vào Project/urls.py: path("internal/control/v1/", include("App_Control.urls")),
urlpatterns = [
    path("health", views.health, name="health"),
    path("stats", views.stats, name="stats"),
    path("tenants", views.tenants, name="tenants"),
    path("tenants/<str:tenant_id>", views.tenant_detail, name="tenant_detail"),
    path("users", views.users, name="users"),
    path("plans", views.plans, name="plans"),
    path("payments", views.payments, name="payments"),
    path("contacts", views.contacts, name="contacts"),
    path("selfcheck", views.selfcheck, name="selfcheck"),
]
