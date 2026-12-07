"""HTTP layer for the audit workflow.

Views are deliberately thin: parse input with a serializer → call a service/selector →
serialize the result. FastAPI comparison: a ``ViewSet`` groups the routes you would put
on one ``APIRouter``; ``@action`` adds extra routes such as ``/findings/{id}/transition/``.
"""

from __future__ import annotations

import re

from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_datetime
from django_filters import rest_framework as filters
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.audit import selectors, services
from apps.audit.ai.service import suggest_remediation, summarize_for_regulator
from apps.audit.history import verify_chain
from apps.audit.models import CorrectiveAction, Finding, FindingState, Severity
from apps.audit.policies import CAN_MANAGE_ACTIONS, IS_AUDITOR, AnyOf
from apps.audit.serializers import (
    ChainVerificationSerializer,
    CompleteActionSerializer,
    CorrectiveActionCreateSerializer,
    CorrectiveActionSerializer,
    CorrectiveActionUpdateSerializer,
    DashboardSerializer,
    ErrorSerializer,
    FindingCreateSerializer,
    FindingDetailSerializer,
    FindingHistorySerializer,
    FindingListSerializer,
    FindingUpdateSerializer,
    TransitionSerializer,
)
from apps.core.errors import Forbidden, ValidationFailed
from apps.tenancy.models import OrgNode

IF_MATCH = OpenApiParameter(
    "If-Match",
    OpenApiTypes.STR,
    OpenApiParameter.HEADER,
    required=False,
    description='Optional alternative to the body "version": the ETag you received, e.g. "3".',
)

ERRORS = {
    400: OpenApiResponse(ErrorSerializer, description="Invalid input (code: validation_error)"),
    403: OpenApiResponse(ErrorSerializer, description="Not allowed (code: forbidden / transition_forbidden)"),
    404: OpenApiResponse(ErrorSerializer, description="Not found in your organisation"),
    409: OpenApiResponse(
        ErrorSerializer,
        description="Conflict: concurrent_modification (stale version), invalid_transition, resource_busy",
        examples=[
            OpenApiExample(
                "Someone else changed it first",
                value={
                    "error": {
                        "code": "concurrent_modification",
                        "message": "This finding was changed by someone else after you loaded it. Reload and retry.",
                        "details": {
                            "your_version": 7,
                            "current_version": 8,
                            "current_state": "verified",
                            "last_change": {
                                "by": "Tunde Bello",
                                "event": "transition",
                                "to_state": "verified",
                                "at": "2026-12-06T10:15:02+00:00",
                            },
                        },
                    }
                },
                response_only=True,
            )
        ],
    ),
    422: OpenApiResponse(ErrorSerializer, description="Business precondition not met (transition_precondition_failed)"),
    428: OpenApiResponse(ErrorSerializer, description="version / If-Match missing (version_required)"),
}

_ETAG_RE = re.compile(r'^\s*(?:W/)?"?(\d+)"?\s*$')


def resolve_expected_version(request, body_version: int | None) -> int | None:
    """Accept the version from ``If-Match`` (HTTP-native) or the JSON body (Swagger-friendly)."""
    header = request.headers.get("If-Match")
    if not header:
        return body_version
    match = _ETAG_RE.match(header)
    if not match:
        raise ValidationFailed('If-Match must look like "3".')
    header_version = int(match.group(1))
    if body_version is not None and body_version != header_version:
        raise ValidationFailed("If-Match header and body 'version' disagree.")
    return header_version


def _with_etag(response: Response, finding: Finding) -> Response:
    response["ETag"] = f'"{finding.version}"'
    return response


def _parse_as_of(request):
    raw = request.query_params.get("as_of")
    if not raw:
        return None
    value = parse_datetime(raw)
    if value is None or value.tzinfo is None:
        raise ValidationFailed("as_of must be an ISO-8601 datetime with a UTC offset, e.g. 2026-12-06T23:30:00Z")
    return value


# --------------------------------------------------------------------------- #
# Filters
# --------------------------------------------------------------------------- #
class FindingFilter(filters.FilterSet):
    state = filters.MultipleChoiceFilter(choices=FindingState.choices)
    severity = filters.MultipleChoiceFilter(choices=Severity.choices)
    department = filters.UUIDFilter(field_name="department_id")
    org_node = filters.UUIDFilter(method="filter_org_node", label="Org node id – includes all descendants")
    has_overdue_actions = filters.BooleanFilter(method="filter_overdue")
    created_by = filters.UUIDFilter(field_name="created_by_id")

    class Meta:
        model = Finding
        fields = ["state", "severity", "department", "created_by"]

    def filter_org_node(self, queryset, name, value):
        node = OrgNode.objects.for_user(self.request.user).filter(pk=value).first()
        return queryset.within(node) if node else queryset.none()

    def filter_overdue(self, queryset, name, value):
        return queryset.filter(actions_overdue__gt=0) if value else queryset.filter(actions_overdue=0)


class CorrectiveActionFilter(filters.FilterSet):
    overdue = filters.BooleanFilter(field_name="is_overdue")
    mine = filters.BooleanFilter(method="filter_mine", label="Only actions I own")
    finding = filters.UUIDFilter(field_name="finding_id")
    owner = filters.UUIDFilter(field_name="owner_id")

    class Meta:
        model = CorrectiveAction
        fields = ["status", "owner", "finding"]

    def filter_mine(self, queryset, name, value):
        return queryset.filter(owner=self.request.user) if value else queryset


# --------------------------------------------------------------------------- #
# Findings
# --------------------------------------------------------------------------- #
@extend_schema_view(
    list=extend_schema(tags=["findings"], summary="List findings (filters, search, constant query count)"),
)
class FindingViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    filterset_class = FindingFilter
    search_fields = ["title"]
    ordering_fields = ["created_at", "updated_at", "title", "actions_overdue"]
    ordering = ["-created_at"]
    serializer_class = FindingListSerializer

    def get_queryset(self):
        return selectors.findings_with_counts(self.request.user)

    # -- helpers -----------------------------------------------------------------
    def _detail(self, finding_id) -> Finding:
        qs = selectors.findings_with_counts(self.request.user).prefetch_related(
            Prefetch(
                "corrective_actions",
                queryset=selectors.annotate_overdue(
                    CorrectiveAction.objects.select_related("owner", "completed_by", "finding")
                ),
            )
        )
        return get_object_or_404(qs, pk=finding_id)

    def _detail_response(self, finding_id, http_status=status.HTTP_200_OK) -> Response:
        finding = self._detail(finding_id)
        data = FindingDetailSerializer(finding, context=self.get_serializer_context()).data
        return _with_etag(Response(data, status=http_status), finding)

    # -- CRUD --------------------------------------------------------------------
    @extend_schema(
        tags=["findings"],
        summary="Raise a finding (starts in draft)",
        request=FindingCreateSerializer,
        responses={201: FindingDetailSerializer, **ERRORS},
    )
    def create(self, request):
        serializer = FindingCreateSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        finding = services.create_finding(actor=request.user, **serializer.validated_data)
        return self._detail_response(finding.pk, status.HTTP_201_CREATED)

    @extend_schema(
        tags=["findings"],
        summary="Get a finding with its actions and the transitions you may perform",
        responses={200: FindingDetailSerializer, 404: ERRORS[404]},
    )
    def retrieve(self, request, pk=None):
        return self._detail_response(pk)

    @extend_schema(
        tags=["findings"],
        summary="Edit a draft/open finding (optimistic locking)",
        parameters=[IF_MATCH],
        request=FindingUpdateSerializer,
        responses={200: FindingDetailSerializer, **ERRORS},
    )
    def partial_update(self, request, pk=None):
        serializer = FindingUpdateSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        expected = resolve_expected_version(request, data.pop("version", None))
        finding = services.update_finding(finding_id=pk, actor=request.user, expected_version=expected, changes=data)
        return self._detail_response(finding.pk)

    # -- workflow ----------------------------------------------------------------
    @extend_schema(
        tags=["findings"],
        summary="Move the finding through the workflow",
        description=(
            "| action | from → to | who |\n|---|---|---|\n"
            "| `open` | draft → open | Auditor (`audit.create_finding`) |\n"
            "| `request_response` | open → management_response | Audit admin |\n"
            "| `start_actions` | management_response → action_in_progress | Finding owner (department head) |\n"
            "| `verify` | action_in_progress → verified | Auditor, all actions complete, not the owner |\n"
            "| `close` | verified → closed | Audit admin |\n"
            "| `reopen` | verified → open | Auditor, `reason` required |\n\n"
            "Send the `version` you last saw. If another user changed the finding in the meantime, "
            "you receive **409 concurrent_modification** and nothing is changed."
        ),
        parameters=[IF_MATCH],
        request=TransitionSerializer,
        responses={200: FindingDetailSerializer, **ERRORS},
        examples=[
            OpenApiExample("Verify", value={"action": "verify", "version": 7}, request_only=True),
            OpenApiExample(
                "Reopen",
                value={
                    "action": "reopen",
                    "version": 8,
                    "reason": "Evidence for action 2 is a draft, not the signed policy.",
                },
                request_only=True,
            ),
        ],
    )
    @action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        serializer = TransitionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        finding = services.transition_finding(
            finding_id=pk,
            actor=request.user,
            action=data["action"],
            expected_version=resolve_expected_version(request, data.get("version")),
            reason=data.get("reason", ""),
        )
        return self._detail_response(finding.pk)

    # -- history -----------------------------------------------------------------
    @extend_schema(
        tags=["findings"],
        summary="Append-only audit trail: who changed what, when and why",
        responses={200: FindingHistorySerializer(many=True), 404: ERRORS[404]},
    )
    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        finding = get_object_or_404(Finding.objects.for_user(request.user).select_related("tenant"), pk=pk)
        entries = finding.history.select_related("actor").order_by("sequence")
        context = {**self.get_serializer_context(), "tenant_timezone": finding.tenant.timezone}
        return Response(FindingHistorySerializer(entries, many=True, context=context).data)

    @extend_schema(
        tags=["findings"],
        summary="Verify the history hash chain (tamper evidence)",
        responses={200: ChainVerificationSerializer, 404: ERRORS[404]},
    )
    @action(detail=True, methods=["get"], url_path="history/verify")
    def verify_history(self, request, pk=None):
        finding = get_object_or_404(Finding.objects.for_user(request.user), pk=pk)
        return Response(ChainVerificationSerializer(verify_chain(finding)).data)

    # -- corrective actions (nested) ---------------------------------------------
    @extend_schema(
        methods=["GET"],
        tags=["corrective-actions"],
        summary="List a finding's corrective actions",
        responses={200: CorrectiveActionSerializer(many=True)},
    )
    @extend_schema(
        methods=["POST"],
        tags=["corrective-actions"],
        summary="Add a corrective action (finding owner or audit admin)",
        request=CorrectiveActionCreateSerializer,
        responses={201: CorrectiveActionSerializer, **ERRORS},
    )
    @action(detail=True, methods=["get", "post"], url_path="actions")
    def corrective_actions(self, request, pk=None):
        if request.method == "GET":
            finding = get_object_or_404(Finding.objects.for_user(request.user), pk=pk)
            qs = selectors.corrective_actions_for_list(request.user).filter(finding=finding)
            return Response(CorrectiveActionSerializer(qs, many=True).data)

        serializer = CorrectiveActionCreateSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        created = services.add_corrective_action(finding_id=pk, actor=request.user, **serializer.validated_data)
        fresh = selectors.corrective_actions_for_list(request.user).get(pk=created.pk)
        return Response(CorrectiveActionSerializer(fresh).data, status=status.HTTP_201_CREATED)


# --------------------------------------------------------------------------- #
# Corrective actions (top level)
# --------------------------------------------------------------------------- #
@extend_schema_view(
    list=extend_schema(tags=["corrective-actions"], summary="List corrective actions (filter overdue=true, mine=true)"),
    retrieve=extend_schema(tags=["corrective-actions"], summary="Get a corrective action"),
)
class CorrectiveActionViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = CorrectiveActionSerializer
    filterset_class = CorrectiveActionFilter
    search_fields = ["title"]
    ordering_fields = ["due_date", "created_at", "days_overdue"]
    ordering = ["due_date"]

    def get_queryset(self):
        return selectors.corrective_actions_for_list(self.request.user)

    @extend_schema(
        tags=["corrective-actions"],
        summary="Edit an open action (due-date changes need a reason)",
        request=CorrectiveActionUpdateSerializer,
        responses={200: CorrectiveActionSerializer, **ERRORS},
    )
    def partial_update(self, request, pk=None):
        serializer = CorrectiveActionUpdateSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        reason = data.pop("reason", "")
        services.update_corrective_action(action_id=pk, actor=request.user, changes=data, reason=reason)
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data)

    @extend_schema(
        tags=["corrective-actions"],
        summary="Mark an action complete with evidence (action owner or finding owner)",
        request=CompleteActionSerializer,
        responses={200: CorrectiveActionSerializer, **ERRORS},
    )
    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        serializer = CompleteActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.complete_corrective_action(action_id=pk, actor=request.user, **serializer.validated_data)
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data)


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #
class DashboardView(APIView):
    @extend_schema(
        tags=["dashboard"],
        summary="Workflow metrics and overdue corrective actions",
        description=(
            "An action is **overdue** when it is open and its due date is before *today in the tenant's "
            "time zone* (Apex Holdings: Africa/Lagos, UTC+1), even though the server runs in UTC.\n\n"
            "`as_of` lets you replay the dashboard at another instant – try `2026-12-06T23:30:00Z`, which is "
            "already 7 December in Lagos."
        ),
        parameters=[
            OpenApiParameter("org_node", OpenApiTypes.UUID, description="Limit to this node and its descendants"),
            OpenApiParameter("as_of", OpenApiTypes.DATETIME, description="Evaluate at this instant (default: now)"),
        ],
        responses={200: DashboardSerializer},
    )
    def get(self, request):
        node = None
        if node_id := request.query_params.get("org_node"):
            node = get_object_or_404(OrgNode.objects.for_user(request.user), pk=node_id)
        data = selectors.dashboard(request.user, node=node, as_of=_parse_as_of(request))
        return Response(DashboardSerializer(data).data)


# --------------------------------------------------------------------------- #
# AI assistant
# --------------------------------------------------------------------------- #
class _FindingAIView(APIView):
    throttle_scope = "ai"
    allowed = AnyOf((IS_AUDITOR, CAN_MANAGE_ACTIONS))

    def _finding(self, request, pk) -> Finding:
        finding = get_object_or_404(
            Finding.objects.for_user(request.user).select_related("tenant", "department"), pk=pk
        )
        if not self.allowed.allows(request.user, finding):
            raise Forbidden("Only auditors, audit admins or the finding owner can use the assistant.")
        return finding


class FindingAISuggestionView(_FindingAIView):
    @extend_schema(
        tags=["ai"],
        summary="AI: suggest severity, root causes and corrective actions (advisory)",
        description="Nothing is saved except an audit log of the AI call. Works offline with a rule-based fallback.",
        request=None,
        responses={200: OpenApiTypes.OBJECT, 403: ERRORS[403], 404: ERRORS[404]},
    )
    def post(self, request, pk):
        return Response(suggest_remediation(finding=self._finding(request, pk), user=request.user))


class FindingAISummaryView(_FindingAIView):
    @extend_schema(
        tags=["ai"],
        summary="AI: regulator-ready summary grounded in the history ledger",
        request=None,
        responses={200: OpenApiTypes.OBJECT, 403: ERRORS[403], 404: ERRORS[404]},
    )
    def post(self, request, pk):
        return Response(summarize_for_regulator(finding=self._finding(request, pk), user=request.user))
