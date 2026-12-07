from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from apps.accounts.models import User
from apps.accounts.serializers import MeSerializer, TenantUserSerializer


@extend_schema(tags=["auth"], summary="Log in – returns a JWT access + refresh token")
class LoginView(TokenObtainPairView):
    throttle_scope = "auth"


@extend_schema(tags=["auth"], summary="Exchange a refresh token for a new access token")
class RefreshView(TokenRefreshView):
    throttle_scope = "auth"


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(tags=["auth"], summary="Who am I? Roles, permissions and tenant", responses=MeSerializer)
    def get(self, request):
        return Response(MeSerializer(request.user).data)


@extend_schema_view(
    list=extend_schema(tags=["organisation"], summary="List users in my organisation"),
    retrieve=extend_schema(tags=["organisation"], summary="Get a user in my organisation"),
)
class TenantUserViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = TenantUserSerializer
    search_fields = ["username", "first_name", "last_name", "email"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):  # schema generation has no real user
            return User.objects.none()
        return (
            User.objects.filter(tenant_id=self.request.user.tenant_id, is_active=True)
            .prefetch_related("groups")
            .order_by("username")
        )
