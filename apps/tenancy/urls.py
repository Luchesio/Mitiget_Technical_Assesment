from rest_framework.routers import DefaultRouter

from apps.tenancy.views import OrgNodeViewSet

router = DefaultRouter(trailing_slash=True)
router.register("org-nodes", OrgNodeViewSet, basename="org-node")

urlpatterns = router.urls
