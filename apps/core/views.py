from django.db import connection
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView


class HealthView(APIView):
    """Liveness + database readiness probe (used by Docker / load balancers)."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(
        tags=["ops"],
        responses=inline_serializer("Health", {"status": serializers.CharField(), "database": serializers.CharField()}),
    )
    def get(self, request):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            db = "ok"
        except Exception:  # pragma: no cover - only when the DB is down
            db = "unavailable"
        code = 200 if db == "ok" else 503
        return Response({"status": "ok" if db == "ok" else "degraded", "database": db}, status=code)
