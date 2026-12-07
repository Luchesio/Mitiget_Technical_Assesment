from django.urls import path
from rest_framework.routers import DefaultRouter

from apps.audit.views import (
    CorrectiveActionViewSet,
    DashboardView,
    FindingAISuggestionView,
    FindingAISummaryView,
    FindingViewSet,
)

router = DefaultRouter(trailing_slash=True)
router.register("findings", FindingViewSet, basename="finding")
router.register("corrective-actions", CorrectiveActionViewSet, basename="corrective-action")

urlpatterns = [
    path("dashboard/", DashboardView.as_view(), name="dashboard"),
    path("findings/<uuid:pk>/ai/suggestions/", FindingAISuggestionView.as_view(), name="finding-ai-suggestions"),
    path("findings/<uuid:pk>/ai/summary/", FindingAISummaryView.as_view(), name="finding-ai-summary"),
    *router.urls,
]
