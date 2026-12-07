from django.urls import path
from rest_framework.routers import DefaultRouter

from apps.accounts.views import LoginView, MeView, RefreshView, TenantUserViewSet

router = DefaultRouter(trailing_slash=True)
router.register("users", TenantUserViewSet, basename="user")

urlpatterns = [
    path("auth/token/", LoginView.as_view(), name="token-obtain"),
    path("auth/token/refresh/", RefreshView.as_view(), name="token-refresh"),
    path("auth/me/", MeView.as_view(), name="me"),
    *router.urls,
]
