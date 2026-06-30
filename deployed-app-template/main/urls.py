"""URL configuration for the deployed workflow app.

Every path that serves user data is gated by login. The only
unauthenticated endpoints are ``/accounts/login/`` (Django built-in)
and ``/healthz`` (for compose / load-balancer probes).
"""

from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

from runs import views as runs_views

urlpatterns = [
    path("admin/", admin.site.urls),
    path(
        "accounts/login/",
        auth_views.LoginView.as_view(template_name="registration/login.html"),
        name="login",
    ),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("healthz", runs_views.healthz, name="healthz"),
    path("", include("runs.urls")),
]
