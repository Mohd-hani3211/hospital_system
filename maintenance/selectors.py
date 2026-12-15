from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Any

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser, AnonymousUser
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db.models import Case, IntegerField, Prefetch, Q, QuerySet, Value, When
from django.db.utils import DatabaseError, OperationalError, ProgrammingError
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import url_has_allowed_host_and_scheme

from accounts.models import (
    ApprovalDelegation,
    ApprovalLevel,
    ApprovalWorkflow,
    JobTitle,
    JobTitlePermission,
    Profile,
    UserPermissionOverride,
)
from accounts.permissions import (
    user_can_manage_system_setup,
    user_has_role_permission,
    user_permission_override_matches,
)
from hospital_units.models import Department

from .access import (
    FINAL_MAINTENANCE_STATUSES,
    FINAL_SPARE_PART_STATUSES,
    get_active_maintenance_requests as _access_get_active_maintenance_requests,
    get_active_spare_part_requests as _access_get_active_spare_part_requests,
    get_final_maintenance_requests as _access_get_final_maintenance_requests,
    get_final_spare_part_requests as _access_get_final_spare_part_requests,
    get_permissions as _access_get_permissions,
    get_profile as _access_get_profile,
    get_visible_complete_reports as _access_get_visible_complete_reports,
    get_visible_maintenance_requests as _access_get_visible_maintenance_requests,
    get_visible_spare_part_requests as _access_get_visible_spare_part_requests,
    user_can_modify_complete_report as _access_user_can_modify_complete_report,
    user_can_modify_maintenance_request as _access_user_can_modify_maintenance_request,
    user_can_modify_spare_part_request as _access_user_can_modify_spare_part_request,
    user_can_view_complete_report as _access_user_can_view_complete_report,
    user_can_view_department as _access_user_can_view_department,
    user_can_view_maintenance_request as _access_user_can_view_maintenance_request,
    user_can_view_spare_part_request as _access_user_can_view_spare_part_request,
    user_has_all_departments_access as _access_user_has_all_departments_access,
)
from .dashboard_services import (
    dashboard_has_visible_data as _dashboard_has_visible_data,
    get_approval_analytics as _dashboard_get_approval_analytics,
    get_complete_report_analytics as _dashboard_get_complete_report_analytics,
    get_dashboard_querysets as _dashboard_get_querysets,
    get_engineer_performance_data as _dashboard_get_engineer_performance_data,
    get_executive_analytics as _dashboard_get_executive_analytics,
    get_latest_activity_data as _dashboard_get_latest_activity_data,
    get_maintenance_charts_data as _dashboard_get_maintenance_charts_data,
    get_maintenance_kpis as _dashboard_get_maintenance_kpis,
    get_spare_part_analytics as _dashboard_get_spare_part_analytics,
)
from .models import (
    CompleteReportApproval,
    MaintenanceRequest,
    Notification,
    SparePartApproval,
    SparePartRequest,
    complete_report as CompleteReport,
)


MAINTENANCE_REPORT_WAITING_STATUS = 'awaiting_completed_report_acceptenace'
SPARE_PART_WAITING_STATUS = 'awaiting_for_accepenace'
REPORT_WAITING_STATUS = 'awaiting_acceptenace'

ACTIVE_MAINTENANCE_STATUSES = (
    'pending',
    'assigned',
    'reject_assignment',
    'accept_assignment_start_progress',
    'awaiting_parts',
    'spare_parts_rejected',
    'obtained_parts',
    'awaiting_completed_report_acceptenace',
    'completed_report_rejected',
)

ACTIVE_SPARE_PART_STATUSES = (
    'awaiting_for_accepenace',
    'waiting_purchase_accepted_parts',
    'bought_available_parts',
    'issue_available_parts_issued_waiting_confirmation',
    'avaliable_parts_issued_waiting_confirmation',
)

MAINTENANCE_SORT_OPTIONS = {
    'newest': '-created_at',
    'oldest': 'created_at',
    'updated': '-updated_at',
    'status': 'status',
    'department': 'department__name',
    'engineer': 'assigned_technician__user__first_name',
}

SPARE_PART_SORT_OPTIONS = {
    'newest': '-created_at',
    'oldest': 'created_at',
    'updated': '-updated_at',
    'status': 'status',
    'order_kind': 'order_kind',
    'acceptance_desc': '-acceptance',
    'acceptance_asc': 'acceptance',
}

MAINTENANCE_SORT_LABELS = {
    'newest': 'الأحدث أولاً',
    'oldest': 'الأقدم أولاً',
    'updated': 'آخر تحديث',
    'priority': 'الأعلى أولوية',
    'status': 'حسب الحالة',
    'department': 'حسب القسم',
    'engineer': 'حسب المهندس',
}

SPARE_PART_SORT_LABELS = {
    'newest': 'الأحدث أولاً',
    'oldest': 'الأقدم أولاً',
    'updated': 'آخر تحديث',
    'status': 'حسب الحالة',
    'order_kind': 'حسب نوع الطلب',
    'acceptance_desc': 'الأعلى تعميداً',
    'acceptance_asc': 'الأقل تعميداً',
}

MAINTENANCE_HISTORY_SORT_OPTIONS = {
    'newest': '-created_at',
    'oldest': 'created_at',
    'id_asc': 'pk',
    'id_desc': '-pk',
    'status': 'status',
    'department': 'department__name',
    'engineer': 'assigned_technician__user__first_name',
}

MAINTENANCE_HISTORY_SORT_LABELS = {
    'newest': 'الأحدث أولاً',
    'oldest': 'الأقدم أولاً',
    'id_asc': 'رقم الطلب تصاعدياً',
    'id_desc': 'رقم الطلب تنازلياً',
    'priority': 'حسب الأولوية',
    'status': 'حسب الحالة',
    'department': 'حسب القسم',
    'engineer': 'حسب المهندس',
}

SPARE_PART_HISTORY_SORT_OPTIONS = {
    'newest': '-created_at',
    'oldest': 'created_at',
    'id_asc': 'pk',
    'id_desc': '-pk',
    'status': 'status',
    'order_kind': 'order_kind',
    'department': 'maintenance_request__department__name',
    'engineer': 'engineer__user__first_name',
}

SPARE_PART_HISTORY_SORT_LABELS = {
    'newest': 'الأحدث أولاً',
    'oldest': 'الأقدم أولاً',
    'id_asc': 'رقم الطلب تصاعدياً',
    'id_desc': 'رقم الطلب تنازلياً',
    'status': 'حسب الحالة',
    'order_kind': 'حسب نوع الطلب',
    'department': 'حسب القسم',
    'engineer': 'حسب المهندس',
}

SPARE_PART_APPROVAL_WORKFLOWS = {
    'store_requisition': ApprovalWorkflow.STORE_ISSUE,
    'purchase_requisition': ApprovalWorkflow.PURCHASE,
}

APPROVAL_TRACKING_LABELS = {
    ApprovalWorkflow.PURCHASE: 'تعميدات طلب الشراء',
    ApprovalWorkflow.STORE_ISSUE: 'تعميدات طلب الصرف من المخازن',
    ApprovalWorkflow.ACHIEVEMENT_REPORT: 'تعميدات تقرير الإنجاز',
}

APPROVAL_PROGRESS_LABELS = {
    ApprovalWorkflow.PURCHASE: 'تقدم تعميد الشراء',
    ApprovalWorkflow.STORE_ISSUE: 'تقدم تعميد الصرف',
    ApprovalWorkflow.ACHIEVEMENT_REPORT: 'تقدم تعميد تقرير الإنجاز',
}

APPROVAL_CONFIRMATION_WORKFLOW_LABELS = {
    ApprovalWorkflow.PURCHASE: 'طلب شراء قطع غيار',
    ApprovalWorkflow.STORE_ISSUE: 'طلب صرف من المخازن',
    ApprovalWorkflow.ACHIEVEMENT_REPORT: 'تقرير إنجاز',
}

APPROVAL_MODE_NORMAL = 'normal'
APPROVAL_MODE_DELEGATED = 'delegated'
VALID_APPROVAL_MODES = (APPROVAL_MODE_NORMAL, APPROVAL_MODE_DELEGATED)

SIDEBAR_COUNTS_CACHE_TTL = 45
SIDEBAR_COUNTS_GLOBAL_VERSION_KEY = 'maintenance:sidebar_counts:version'
SIDEBAR_COUNTS_USER_VERSION_KEY_PREFIX = 'maintenance:sidebar_counts:user_version'
DASHBOARD_CONTEXT_CACHE_TTL = 90
DASHBOARD_GLOBAL_VERSION_KEY = 'maintenance:dashboard:version'


def _sidebar_user_version_key(user_id: int) -> str:
    return f'{SIDEBAR_COUNTS_USER_VERSION_KEY_PREFIX}:{user_id}'


def _bump_cache_version(key: str) -> None:
    if cache.add(key, 2, timeout=None):
        return
    try:
        cache.incr(key)
    except ValueError:
        cache.set(key, 2, timeout=None)


def invalidate_sidebar_counts(*, user_id: int | None = None) -> None:
    """Bump sidebar cache version globally or for a single user."""
    if user_id is None:
        _bump_cache_version(SIDEBAR_COUNTS_GLOBAL_VERSION_KEY)
    else:
        _bump_cache_version(_sidebar_user_version_key(user_id))


def invalidate_dashboard_cache() -> None:
    """Bump dashboard context cache version globally."""
    _bump_cache_version(DASHBOARD_GLOBAL_VERSION_KEY)


class _ApprovalLookupContext:
    """Per-call cache for ApprovalLevel, ApprovalDelegation, and approval override lookups."""

    def __init__(
        self,
        *,
        user: AbstractBaseUser | AnonymousUser | None = None,
        permissions: JobTitlePermission | None = None,
    ) -> None:
        self.user = user
        self.permissions = (
            permissions
            if permissions is not None
            else (get_permissions(user=user) if user is not None else None)
        )
        self.profile = get_profile(user=user) if user is not None else None
        self.employee_cache: dict[Any, list[str]] = {}
        self._levels_by_workflow: dict[str, list[ApprovalLevel]] | None = None
        self._max_order_by_workflow: dict[str, int] | None = None
        self._delegated_level_ids: set[int] | None = None
        self._override_pairs: set[tuple[str, str]] | None = None

    def _ensure_levels_loaded(self) -> None:
        if self._levels_by_workflow is not None:
            return
        levels_by_workflow: dict[str, list[ApprovalLevel]] = {}
        for level in ApprovalLevel.objects.select_related('job_title').order_by('workflow_type', 'order_number'):
            levels_by_workflow.setdefault(level.workflow_type, []).append(level)
        self._levels_by_workflow = levels_by_workflow
        self._max_order_by_workflow = {
            workflow_type: levels[-1].order_number
            for workflow_type, levels in levels_by_workflow.items()
            if levels
        }

    def get_max_order(self, workflow_type: str) -> int:
        self._ensure_levels_loaded()
        return self._max_order_by_workflow.get(workflow_type, 0)

    def get_next_level(self, workflow_type: str, current_order: int) -> ApprovalLevel | None:
        self._ensure_levels_loaded()
        for level in self._levels_by_workflow.get(workflow_type, ()):
            if level.order_number > current_order:
                return level
        return None

    def _ensure_delegations_loaded(self) -> None:
        if self._delegated_level_ids is not None:
            return
        job_title = getattr(self.permissions, 'job_title', None)
        if not job_title:
            self._delegated_level_ids = set()
            return
        self._delegated_level_ids = set(
            ApprovalDelegation.objects.filter(source_job_title=job_title)
            .values_list('approval_level_id', flat=True)
        )

    def _ensure_overrides_loaded(self) -> None:
        if self._override_pairs is not None:
            return
        effective_user = getattr(self.permissions, '_effective_user', None) or self.user
        if not effective_user or not effective_user.is_authenticated:
            self._override_pairs = set()
            return
        try:
            self._override_pairs = set(
                UserPermissionOverride.objects.filter(
                    user=effective_user,
                    permission_name__startswith='approval_',
                ).values_list('permission_name', 'action')
            )
        except (DatabaseError, OperationalError, ProgrammingError):
            self._override_pairs = set()

    def is_delegated_for_level(self, approval_level: ApprovalLevel) -> bool:
        self._ensure_delegations_loaded()
        return approval_level.pk in self._delegated_level_ids

    def has_override(self, permission_name: str, action: str) -> bool:
        self._ensure_overrides_loaded()
        return (permission_name, action) in self._override_pairs


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _parse_filter_date(value: str | date | None) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    return parse_date(str(value).strip())


def _parse_int_filter(value: str | int | None) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if value is None:
        return None
    cleaned = str(value).strip()
    if cleaned.isdigit():
        return int(cleaned)
    return None


def _is_truthy_flag(value: bool | str | None) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or '').strip() in ('1', 'true', 'True')


def _aware_day_start(value: date) -> datetime:
    day_start = datetime.combine(value, datetime.min.time())
    if settings.USE_TZ and timezone.is_naive(day_start):
        return timezone.make_aware(day_start, timezone.get_current_timezone())
    return day_start


def _apply_created_date_range_filter(
    queryset: QuerySet[Any],
    created_from: str | date | None,
    created_to: str | date | None,
) -> QuerySet[Any]:
    parsed_from = _parse_filter_date(created_from)
    if parsed_from:
        queryset = queryset.filter(created_at__gte=_aware_day_start(parsed_from))

    parsed_to = _parse_filter_date(created_to)
    if parsed_to:
        queryset = queryset.filter(created_at__lt=_aware_day_start(parsed_to + timedelta(days=1)))

    return queryset


def _choice_label(choices: Iterable[tuple[str, str]], value: str) -> str:
    return dict(choices).get(value, value)


def _apply_common_maintenance_filters(
    *,
    queryset: QuerySet[MaintenanceRequest],
    allowed_statuses: tuple[str, ...],
    q: str = '',
    status: str = '',
    department: str | int = '',
    engineer: str | int = '',
    priority: str = '',
    created_from: str | date | None = None,
    created_to: str | date | None = None,
) -> QuerySet[MaintenanceRequest]:
    cleaned_q = (q or '').strip()
    if cleaned_q:
        search_query = (
            Q(description__icontains=cleaned_q)
            | Q(cause__icontains=cleaned_q)
            | Q(rejected_reason__icontains=cleaned_q)
            | Q(completed_report__complete_report__icontains=cleaned_q)
            | Q(department__name__icontains=cleaned_q)
            | Q(assigned_technician__user__first_name__icontains=cleaned_q)
            | Q(assigned_technician__user__last_name__icontains=cleaned_q)
            | Q(assigned_technician__user__username__icontains=cleaned_q)
        )
        if cleaned_q.isdigit():
            search_query |= Q(pk=int(cleaned_q))
        queryset = queryset.filter(search_query).distinct()

    if status in allowed_statuses:
        queryset = queryset.filter(status=status)

    department_id = _parse_int_filter(department)
    if department_id is not None:
        queryset = queryset.filter(department_id=department_id)

    engineer_id = _parse_int_filter(engineer)
    if engineer_id is not None:
        queryset = queryset.filter(assigned_technician_id=engineer_id)

    if priority in dict(MaintenanceRequest.PRIORITY_CHOICES):
        queryset = queryset.filter(priority=priority)

    return _apply_created_date_range_filter(queryset, created_from, created_to)


def _apply_maintenance_priority_sorting(
    *,
    queryset: QuerySet[MaintenanceRequest],
    sort: str,
    sort_options: dict[str, str],
) -> QuerySet[MaintenanceRequest]:
    normalized_sort = sort or 'newest'
    if normalized_sort == 'priority':
        return queryset.annotate(
            priority_rank=Case(
                When(priority='critical', then=Value(0)),
                When(priority='high', then=Value(1)),
                When(priority='medium', then=Value(2)),
                When(priority='low', then=Value(3)),
                default=Value(4),
                output_field=IntegerField(),
            )
        ).order_by('priority_rank', '-created_at')
    return queryset.order_by(sort_options.get(normalized_sort, '-created_at'))


def _build_maintenance_filter_options(
    *,
    base_queryset: QuerySet[MaintenanceRequest],
    allowed_statuses: tuple[str, ...],
    sort_labels: dict[str, str],
) -> dict[str, Any]:
    department_ids = base_queryset.values_list('department_id', flat=True).distinct()
    engineer_ids = (
        base_queryset.exclude(assigned_technician_id__isnull=True)
        .values_list('assigned_technician_id', flat=True)
        .distinct()
    )
    return {
        'statuses': [
            {'value': value, 'label': _choice_label(MaintenanceRequest.STATUS_CHOICES, value)}
            for value in allowed_statuses
        ],
        'priorities': [
            {'value': value, 'label': label}
            for value, label in MaintenanceRequest.PRIORITY_CHOICES
        ],
        'departments': [
            {'id': row['department_id'], 'name': row['department__name']}
            for row in base_queryset.filter(department_id__in=department_ids)
            .values('department_id', 'department__name')
            .distinct()
            .order_by('department__name')
            if row['department_id']
        ],
        'engineers': (
            Profile.objects.filter(pk__in=engineer_ids)
            .select_related('user', 'specialty')
            .order_by('user__first_name', 'user__last_name', 'user__username')
        ),
        'sorts': [
            {'value': value, 'label': label}
            for value, label in sort_labels.items()
        ],
    }


def _apply_common_spare_part_filters(
    *,
    queryset: QuerySet[SparePartRequest],
    allowed_statuses: tuple[str, ...],
    include_maintenance_description: bool,
    q: str = '',
    status: str = '',
    order_kind: str = '',
    department: str | int = '',
    engineer: str | int = '',
    created_from: str | date | None = None,
    created_to: str | date | None = None,
) -> QuerySet[SparePartRequest]:
    cleaned_q = (q or '').strip()
    if cleaned_q:
        search_query = (
            Q(description__icontains=cleaned_q)
            | Q(maintenance_request__department__name__icontains=cleaned_q)
            | Q(engineer__user__first_name__icontains=cleaned_q)
            | Q(engineer__user__last_name__icontains=cleaned_q)
            | Q(engineer__user__username__icontains=cleaned_q)
            | Q(maintenance_request__assigned_technician__user__first_name__icontains=cleaned_q)
            | Q(maintenance_request__assigned_technician__user__last_name__icontains=cleaned_q)
            | Q(maintenance_request__assigned_technician__user__username__icontains=cleaned_q)
            | Q(spare_parts__part_name__icontains=cleaned_q)
        )
        if include_maintenance_description:
            search_query |= Q(maintenance_request__description__icontains=cleaned_q)
        if cleaned_q.isdigit():
            search_query |= Q(pk=int(cleaned_q)) | Q(maintenance_request_id=int(cleaned_q))
        queryset = queryset.filter(search_query).distinct()

    if status in allowed_statuses:
        queryset = queryset.filter(status=status)

    if order_kind in dict(SparePartRequest.order_kinds_choices):
        queryset = queryset.filter(order_kind=order_kind)

    department_id = _parse_int_filter(department)
    if department_id is not None:
        queryset = queryset.filter(maintenance_request__department_id=department_id)

    engineer_id = _parse_int_filter(engineer)
    if engineer_id is not None:
        queryset = queryset.filter(
            Q(engineer_id=engineer_id)
            | Q(maintenance_request__assigned_technician_id=engineer_id)
        )

    return _apply_created_date_range_filter(queryset, created_from, created_to)


def _build_spare_part_filter_options(
    *,
    base_queryset: QuerySet[SparePartRequest],
    allowed_statuses: tuple[str, ...],
    sort_labels: dict[str, str],
) -> dict[str, Any]:
    requester_engineer_ids = base_queryset.exclude(engineer_id__isnull=True).values_list('engineer_id', flat=True)
    assigned_engineer_ids = base_queryset.exclude(
        maintenance_request__assigned_technician_id__isnull=True,
    ).values_list('maintenance_request__assigned_technician_id', flat=True)
    engineer_ids = set(requester_engineer_ids) | set(assigned_engineer_ids)
    return {
        'statuses': [
            {'value': value, 'label': _choice_label(SparePartRequest.STATUS_CHOICES, value)}
            for value in allowed_statuses
        ],
        'order_kinds': [
            {'value': value, 'label': label}
            for value, label in SparePartRequest.order_kinds_choices
        ],
        'departments': [
            {'id': row['maintenance_request__department_id'], 'name': row['maintenance_request__department__name']}
            for row in base_queryset.values('maintenance_request__department_id', 'maintenance_request__department__name')
            .distinct()
            .order_by('maintenance_request__department__name')
            if row['maintenance_request__department_id']
        ],
        'engineers': (
            Profile.objects.filter(pk__in=engineer_ids)
            .select_related('user', 'specialty')
            .order_by('user__first_name', 'user__last_name', 'user__username')
        ),
        'sorts': [
            {'value': value, 'label': label}
            for value, label in sort_labels.items()
        ],
    }


def _attach_approval_progress(
    *,
    obj: SparePartRequest | CompleteReport,
    workflow_type: str,
    lookup_context: _ApprovalLookupContext | None = None,
) -> None:
    obj.latest_approval = latest_approval(obj=obj)
    total = (
        lookup_context.get_max_order(workflow_type)
        if lookup_context is not None
        else get_workflow_max_order(workflow_type=workflow_type)
    )
    obj.approval_total = total
    obj.approval_percent = approval_progress_percent(
        current_order=obj.acceptance,
        workflow_type=workflow_type,
        max_order=total,
    )


def _is_approval_delegated(
    *,
    approval: SparePartApproval | CompleteReportApproval | None,
    approver_job_title: JobTitle | None = None,
    required_job_title: JobTitle | None = None,
    require_accepted: bool = False,
) -> bool:
    if not approval:
        return False
    if getattr(approval, 'approval_mode', '') == APPROVAL_MODE_DELEGATED:
        return True
    if approval.required_job_title_id or approval.delegated_for_job_title_id:
        return False
    if require_accepted and approval.decision != 'accepted':
        return False
    if approver_job_title is None:
        approver_job_title = getattr(get_approver_profile(approval=approval), 'job_title', None)
    if required_job_title is None:
        required_job_title = getattr(approval.approval_level, 'job_title', None)
    return bool(
        required_job_title
        and approver_job_title
        and approver_job_title.pk != required_job_title.pk
    )


# ---------------------------------------------------------------------------
# Access & permission read wrappers
# ---------------------------------------------------------------------------


def get_profile(*, user: AbstractBaseUser | AnonymousUser) -> Profile | None:
    """Return the authenticated user's Profile, or None."""
    return _access_get_profile(user)


def get_permissions(*, user: AbstractBaseUser | AnonymousUser) -> JobTitlePermission:
    """Return effective JobTitlePermission instance for the user."""
    return _access_get_permissions(user)


def user_has_all_departments_access(*, user: AbstractBaseUser | AnonymousUser) -> bool:
    """Return whether the user can view requests across all departments."""
    return _access_user_has_all_departments_access(user)


def user_can_view_department(
    *,
    user: AbstractBaseUser | AnonymousUser,
    department: Department | None,
) -> bool:
    """Return whether the user can view the given department."""
    return _access_user_can_view_department(user, department)


def user_can_view_maintenance_request(
    *,
    user: AbstractBaseUser | AnonymousUser,
    maintenance_request: MaintenanceRequest | None,
) -> bool:
    """Return whether the user can view the given maintenance request."""
    return _access_user_can_view_maintenance_request(user, maintenance_request)


def user_can_view_spare_part_request(
    *,
    user: AbstractBaseUser | AnonymousUser,
    spare_part_request: SparePartRequest | None,
) -> bool:
    """Return whether the user can view the given spare part request."""
    return _access_user_can_view_spare_part_request(user, spare_part_request)


def user_can_view_complete_report(
    *,
    user: AbstractBaseUser | AnonymousUser,
    complete_report: CompleteReport | None,
) -> bool:
    """Return whether the user can view the given completion report."""
    return _access_user_can_view_complete_report(user, complete_report)


def user_can_modify_maintenance_request(
    *,
    user: AbstractBaseUser | AnonymousUser,
    maintenance_request: MaintenanceRequest | None,
    permission_name: str | None = None,
) -> bool:
    """Return whether the user can modify the given maintenance request."""
    return _access_user_can_modify_maintenance_request(
        user,
        maintenance_request,
        permission_name=permission_name,
    )


def user_can_modify_spare_part_request(
    *,
    user: AbstractBaseUser | AnonymousUser,
    spare_part_request: SparePartRequest | None,
    permission_name: str | None = None,
) -> bool:
    """Return whether the user can modify the given spare part request."""
    return _access_user_can_modify_spare_part_request(
        user,
        spare_part_request,
        permission_name=permission_name,
    )


def user_can_modify_complete_report(
    *,
    user: AbstractBaseUser | AnonymousUser,
    complete_report: CompleteReport | None,
    permission_name: str | None = None,
) -> bool:
    """Return whether the user can modify the given completion report."""
    return _access_user_can_modify_complete_report(
        user,
        complete_report,
        permission_name=permission_name,
    )


def user_can_view_dashboard(*, user: AbstractBaseUser | AnonymousUser) -> bool:
    """Return whether the user is permitted to view the maintenance dashboard."""
    return user_has_role_permission(
        user,
        'can_view_dashboard',
        auth_permission='maintenance.can_view_dashboard',
    )


# ---------------------------------------------------------------------------
# Base querysets & visibility scopes
# ---------------------------------------------------------------------------


def maintenance_queryset() -> QuerySet[MaintenanceRequest]:
    """Return base MaintenanceRequest queryset with standard related/prefetched graphs."""
    return MaintenanceRequest.objects.select_related(
        'requester',
        'department',
        'department__floor',
        'department__floor__building',
        'required_specialty',
        'assigned_technician',
        'assigned_technician__user',
    ).prefetch_related(
        'spare_parts__spare_parts',
        'spare_parts__approvals__approver__profile__job_title',
        'spare_parts__approvals__approval_level__job_title',
        'spare_parts__approvals__required_job_title',
        'spare_parts__approvals__delegated_for_job_title',
        'completed_report__approvals__approver__profile__job_title',
        'completed_report__approvals__approval_level__job_title',
        'completed_report__approvals__required_job_title',
        'completed_report__approvals__delegated_for_job_title',
    )


def spare_part_request_queryset() -> QuerySet[SparePartRequest]:
    """Return base SparePartRequest queryset with standard related/prefetched graphs."""
    return SparePartRequest.objects.select_related(
        'maintenance_request',
        'maintenance_request__department',
        'maintenance_request__department__floor',
        'maintenance_request__department__floor__building',
        'maintenance_request__assigned_technician',
        'maintenance_request__assigned_technician__user',
        'engineer',
        'engineer__user',
        'rejected_by',
    ).prefetch_related(
        'spare_parts',
        'approvals__approver__profile__job_title',
        'approvals__approval_level__job_title',
        'approvals__required_job_title',
        'approvals__delegated_for_job_title',
    )


def complete_report_queryset() -> QuerySet[CompleteReport]:
    """Return base CompleteReport queryset with related maintenance request and approvals."""
    return CompleteReport.objects.select_related(
        'maintenance_request',
        'maintenance_request__department',
        'maintenance_request__department__floor',
        'maintenance_request__department__floor__building',
        'maintenance_request__assigned_technician',
        'maintenance_request__assigned_technician__user',
    ).prefetch_related(
        'approvals__approver__profile__job_title',
        'approvals__approval_level__job_title',
        'approvals__required_job_title',
        'approvals__delegated_for_job_title',
    )


def visible_maintenance_requests(
    *,
    user: AbstractBaseUser | AnonymousUser,
    queryset: QuerySet[MaintenanceRequest] | None = None,
) -> QuerySet[MaintenanceRequest]:
    """Filter maintenance requests to those visible to the given user."""
    return _access_get_visible_maintenance_requests(user, queryset)


def get_visible_maintenance_requests(
    *,
    user: AbstractBaseUser | AnonymousUser,
    queryset: QuerySet[MaintenanceRequest] | None = None,
) -> QuerySet[MaintenanceRequest]:
    """Return maintenance requests visible to the given user."""
    return _access_get_visible_maintenance_requests(user, queryset)


def active_maintenance_queryset(
    *,
    queryset: QuerySet[MaintenanceRequest],
) -> QuerySet[MaintenanceRequest]:
    """Exclude completed and rejected maintenance requests from queryset."""
    return queryset.exclude(status__in=FINAL_MAINTENANCE_STATUSES)


def final_maintenance_queryset(
    *,
    queryset: QuerySet[MaintenanceRequest],
) -> QuerySet[MaintenanceRequest]:
    """Filter queryset to completed and rejected maintenance requests."""
    return queryset.filter(status__in=FINAL_MAINTENANCE_STATUSES)


def get_active_maintenance_requests(
    *,
    user: AbstractBaseUser | AnonymousUser,
    queryset: QuerySet[MaintenanceRequest] | None = None,
) -> QuerySet[MaintenanceRequest]:
    """Return active maintenance requests visible to the user."""
    return _access_get_active_maintenance_requests(user, queryset)


def get_final_maintenance_requests(
    *,
    user: AbstractBaseUser | AnonymousUser,
    queryset: QuerySet[MaintenanceRequest] | None = None,
) -> QuerySet[MaintenanceRequest]:
    """Return completed/rejected maintenance requests visible to the user."""
    return _access_get_final_maintenance_requests(user, queryset)


def visible_spare_part_requests(
    *,
    user: AbstractBaseUser | AnonymousUser,
    queryset: QuerySet[SparePartRequest] | None = None,
) -> QuerySet[SparePartRequest]:
    """Filter spare part requests to those visible to the given user."""
    return _access_get_visible_spare_part_requests(user, queryset)


def get_visible_spare_part_requests(
    *,
    user: AbstractBaseUser | AnonymousUser,
    queryset: QuerySet[SparePartRequest] | None = None,
) -> QuerySet[SparePartRequest]:
    """Return spare part requests visible to the given user."""
    return _access_get_visible_spare_part_requests(user, queryset)


def active_spare_part_queryset(
    *,
    queryset: QuerySet[SparePartRequest],
) -> QuerySet[SparePartRequest]:
    """Exclude final spare part requests from queryset."""
    return queryset.exclude(status__in=FINAL_SPARE_PART_STATUSES)


def final_spare_part_queryset(
    *,
    queryset: QuerySet[SparePartRequest],
) -> QuerySet[SparePartRequest]:
    """Filter queryset to final (issued/rejected) spare part requests."""
    return queryset.filter(status__in=FINAL_SPARE_PART_STATUSES)


def get_active_spare_part_requests(
    *,
    user: AbstractBaseUser | AnonymousUser,
    queryset: QuerySet[SparePartRequest] | None = None,
) -> QuerySet[SparePartRequest]:
    """Return active spare part requests visible to the user."""
    return _access_get_active_spare_part_requests(user, queryset)


def get_final_spare_part_requests(
    *,
    user: AbstractBaseUser | AnonymousUser,
    queryset: QuerySet[SparePartRequest] | None = None,
) -> QuerySet[SparePartRequest]:
    """Return final spare part requests visible to the user."""
    return _access_get_final_spare_part_requests(user, queryset)


def visible_complete_reports(
    *,
    user: AbstractBaseUser | AnonymousUser,
    queryset: QuerySet[CompleteReport] | None = None,
) -> QuerySet[CompleteReport]:
    """Filter completion reports to those visible to the given user."""
    return _access_get_visible_complete_reports(user, queryset)


def get_visible_complete_reports(
    *,
    user: AbstractBaseUser | AnonymousUser,
    queryset: QuerySet[CompleteReport] | None = None,
) -> QuerySet[CompleteReport]:
    """Return completion reports visible to the given user."""
    return _access_get_visible_complete_reports(user, queryset)


def get_visible_maintenance_request_or_404(
    *,
    user: AbstractBaseUser | AnonymousUser,
    pk: int,
    queryset: QuerySet[MaintenanceRequest] | None = None,
) -> MaintenanceRequest:
    """Return a visible maintenance request by pk or raise Http404."""
    base_qs = queryset if queryset is not None else maintenance_queryset()
    return get_object_or_404(visible_maintenance_requests(user=user, queryset=base_qs), pk=pk)


def get_visible_spare_part_request_or_404(
    *,
    user: AbstractBaseUser | AnonymousUser,
    pk: int,
    queryset: QuerySet[SparePartRequest] | None = None,
) -> SparePartRequest:
    """Return a visible spare part request by pk or raise Http404."""
    base_qs = queryset if queryset is not None else spare_part_request_queryset()
    return get_object_or_404(visible_spare_part_requests(user=user, queryset=base_qs), pk=pk)


def get_visible_complete_report_or_404(
    *,
    user: AbstractBaseUser | AnonymousUser,
    pk: int,
    queryset: QuerySet[CompleteReport] | None = None,
) -> CompleteReport:
    """Return a visible completion report by pk or raise Http404."""
    base_qs = queryset if queryset is not None else CompleteReport.objects.select_related(
        'maintenance_request',
        'maintenance_request__department',
    )
    return get_object_or_404(visible_complete_reports(user=user, queryset=base_qs), pk=pk)


def get_assignable_engineers() -> QuerySet[Profile]:
    """Return engineer profiles that have an assigned specialty."""
    return Profile.objects.filter(specialty__isnull=False).select_related('user', 'specialty')


def get_approval_levels_for_workflow(*, workflow_type: str) -> QuerySet[ApprovalLevel]:
    """Return ordered ApprovalLevel queryset with related job_title for a workflow."""
    return (
        ApprovalLevel.objects.filter(workflow_type=workflow_type)
        .select_related('job_title')
        .order_by('order_number')
    )


# ---------------------------------------------------------------------------
# Approval workflow & summary helpers
# ---------------------------------------------------------------------------


def get_spare_part_workflow_type(*, spare_part_request: SparePartRequest | None) -> str:
    """Return the ApprovalWorkflow type for a spare part request's order_kind."""
    return SPARE_PART_APPROVAL_WORKFLOWS.get(
        getattr(spare_part_request, 'order_kind', None),
        ApprovalWorkflow.PURCHASE,
    )


def get_workflow_max_order(*, workflow_type: str) -> int:
    """Return the highest order_number configured for the workflow, or 0."""
    level = ApprovalLevel.objects.filter(workflow_type=workflow_type).order_by('-order_number').first()
    return level.order_number if level else 0


def get_next_approval_level(*, workflow_type: str, current_order: int) -> ApprovalLevel | None:
    """Return the next ApprovalLevel strictly above current_order, or None."""
    return (
        ApprovalLevel.objects.filter(workflow_type=workflow_type, order_number__gt=current_order)
        .select_related('job_title')
        .order_by('order_number')
        .first()
    )


def is_workflow_complete(*, current_order: int, workflow_type: str) -> bool:
    """Return whether current_order has reached or exceeded the workflow's max order."""
    max_order = get_workflow_max_order(workflow_type=workflow_type)
    return bool(max_order and current_order >= max_order)


def approval_progress_percent(
    *,
    current_order: int,
    workflow_type: str,
    max_order: int | None = None,
) -> int:
    """Return integer approval progress percentage capped at 100."""
    resolved_max_order = (
        max_order if max_order is not None else get_workflow_max_order(workflow_type=workflow_type)
    )
    if not resolved_max_order:
        return 0
    return min(100, int((current_order / resolved_max_order) * 100))


def _format_profile_display_name(profile: Profile) -> str:
    return profile.user.get_full_name() or profile.user.username


def compact_employee_names(
    *,
    names: Iterable[str] | QuerySet[Profile] | None = None,
    job_title: JobTitle | None = None,
    limit: int = 3,
    cache: dict[Any, list[str]] | None = None,
) -> list[str]:
    """Compact employee name list beyond limit with an Arabic remainder count."""
    if job_title is not None:
        cache_dict = cache if cache is not None else {}
        cache_key = job_title.pk if limit == 3 else (job_title.pk, limit)
        if cache_key not in cache_dict:
            queryset = (
                Profile.objects.filter(job_title=job_title, user__is_active=True)
                .select_related('user')
                .only('id', 'user__id', 'user__first_name', 'user__last_name', 'user__username')
                .order_by('user__first_name', 'user__last_name', 'user__username')
            )
            cache_dict[cache_key] = compact_employee_names(names=queryset, limit=limit)
        return cache_dict[cache_key]

    if names is None:
        return []

    if isinstance(names, QuerySet):
        total_count = names.count()
        if total_count == 0:
            return []
        if limit <= 0:
            return [f"و {total_count} آخرون"]
        top_names = [_format_profile_display_name(profile) for profile in names[:limit]]
        if total_count <= limit:
            return top_names
        return [*top_names, f"و {total_count - limit} آخرون"]

    name_list = list(names)
    if limit <= 0:
        return [f"و {len(name_list)} آخرون"] if name_list else []
    if len(name_list) <= limit:
        return name_list
    return [*name_list[:limit], f"و {len(name_list) - limit} آخرون"]


def get_job_title_employee_names(
    *,
    job_title: JobTitle | None,
    cache: dict[int, list[str]] | None = None,
) -> list[str]:
    """Return active employee display names for a job title, using optional cache."""
    if not job_title:
        return []
    cache = cache if cache is not None else {}
    if job_title.pk not in cache:
        profiles = (
            Profile.objects.filter(job_title=job_title, user__is_active=True)
            .select_related('user')
            .order_by('user__first_name', 'user__last_name', 'user__username')
        )
        cache[job_title.pk] = [
            profile.user.get_full_name() or profile.user.username
            for profile in profiles
        ]
    return cache[job_title.pk]


def spare_part_approval_titles(*, order_kind: str) -> dict[int, str]:
    """Return mapping of approval order_number to job title name for an order_kind."""
    return {
        level.order_number: level.job_title.title_name
        for level in ApprovalLevel.objects.filter(
            workflow_type=SPARE_PART_APPROVAL_WORKFLOWS.get(order_kind, ApprovalWorkflow.PURCHASE),
        ).select_related('job_title')
    }


def build_card_approval_summary(
    *,
    workflow_type: str,
    current_order: int,
    is_waiting_for_approval: bool,
    employee_cache: dict[int, list[str]] | None = None,
    lookup_context: _ApprovalLookupContext | None = None,
) -> dict[str, Any]:
    """Build card approval progress and current responsible job title summary."""
    total = (
        lookup_context.get_max_order(workflow_type)
        if lookup_context is not None
        else get_workflow_max_order(workflow_type=workflow_type)
    )
    display_current = min(current_order, total) if total else current_order
    is_complete = bool(total and current_order >= total)
    current_level = None
    if total and is_waiting_for_approval and not is_complete:
        current_level = (
            lookup_context.get_next_level(workflow_type, current_order)
            if lookup_context is not None
            else get_next_approval_level(workflow_type=workflow_type, current_order=current_order)
        )

    required_job_title = current_level.job_title if current_level else None
    employee_names = compact_employee_names(
        job_title=required_job_title,
        cache=employee_cache,
    )
    if not total:
        responsible_state = 'not_configured'
        responsible_message = 'لا توجد مستويات تعميد مضافة لهذا النوع من الإعدادات.'
    elif is_complete:
        responsible_state = 'complete'
        responsible_message = 'اكتمل التعميد'
    elif current_level:
        responsible_state = 'pending'
        responsible_message = 'المسؤول عن التعميد الحالي'
    else:
        responsible_state = 'inactive'
        responsible_message = 'لا يوجد تعميد نشط حالياً'

    return {
        'workflow_type': workflow_type,
        'progress_label': APPROVAL_PROGRESS_LABELS.get(workflow_type, 'تقدم التعميد'),
        'progress_current': display_current,
        'progress_total': total,
        'progress_percent': approval_progress_percent(
            current_order=current_order,
            workflow_type=workflow_type,
            max_order=total,
        ),
        'current_level': current_level,
        'current_level_order': current_level.order_number if current_level else None,
        'current_required_job_title': required_job_title.title_name if required_job_title else '',
        'current_required_employees': employee_names,
        'current_required_employees_text': '، '.join(employee_names),
        'employee_label': 'الموظفون' if len(employee_names) > 1 else 'الموظف',
        'responsible_state': responsible_state,
        'responsible_message': responsible_message,
        'has_configured_levels': bool(total),
        'is_complete': is_complete,
        'is_current_pending': bool(current_level),
    }


def build_spare_part_card_summary(
    *,
    spare_request: SparePartRequest,
    employee_cache: dict[int, list[str]] | None = None,
    lookup_context: _ApprovalLookupContext | None = None,
) -> dict[str, Any]:
    """Build maintenance card summary payload for a spare part request."""
    workflow_type = get_spare_part_workflow_type(spare_part_request=spare_request)
    parts = list(spare_request.spare_parts.all())
    return {
        'request': spare_request,
        'request_id': spare_request.pk,
        'request_type': spare_request.get_order_kind_display(),
        'status': spare_request.get_status_display(),
        'description': spare_request.description,
        'parts_count': len(parts),
        'parts': parts[:3],
        'extra_parts_count': max(len(parts) - 3, 0),
        'approval': build_card_approval_summary(
            workflow_type=workflow_type,
            current_order=spare_request.acceptance,
            is_waiting_for_approval=spare_request.status == SPARE_PART_WAITING_STATUS,
            employee_cache=employee_cache,
            lookup_context=lookup_context,
        ),
        'is_accepted_all_part_or_some_none': spare_request.is_accepted_all_part_or_some_none(),
    }


def build_report_card_summary(
    *,
    report: CompleteReport,
    employee_cache: dict[int, list[str]] | None = None,
    lookup_context: _ApprovalLookupContext | None = None,
) -> dict[str, Any]:
    """Build maintenance card summary payload for a completion report."""
    return {
        'report': report,
        'report_id': report.pk,
        'summary': report.complete_report,
        'status': report.get_status_display(),
        'approval': build_card_approval_summary(
            workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT,
            current_order=report.acceptance,
            is_waiting_for_approval=report.status == REPORT_WAITING_STATUS,
            employee_cache=employee_cache,
            lookup_context=lookup_context,
        ),
    }


def select_active_card_workflow(
    *,
    spare_part_summary: dict[str, Any] | None,
    report_summary: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Select the active approval summary to highlight on a maintenance card."""
    summaries = [summary for summary in (spare_part_summary, report_summary) if summary]
    for summary in summaries:
        approval = summary['approval']
        if approval['is_current_pending']:
            return approval
    for summary in summaries:
        approval = summary['approval']
        if approval['has_configured_levels'] and not approval['is_complete']:
            return approval
    return None


def build_card_latest_action(
    *,
    spare_request: SparePartRequest | None,
    report: CompleteReport | None,
) -> dict[str, Any] | None:
    """Build latest approval action summary across spare part and completion report."""
    candidates: list[tuple[str, SparePartApproval | CompleteReportApproval]] = []
    if spare_request and getattr(spare_request, 'latest_approval', None):
        candidates.append(('طلب قطع الغيار', spare_request.latest_approval))
    if report and getattr(report, 'latest_approval', None):
        candidates.append(('تقرير الإنجاز', report.latest_approval))
    if not candidates:
        return None

    label, approval = max(candidates, key=lambda item: item[1].created_at)
    approver_name = approval.approver.get_full_name() or approval.approver.username
    approver_profile = get_approver_profile(approval=approval)
    approver_job_title = getattr(approver_profile, 'job_title', None)
    required_job_title = (
        approval.delegated_for_job_title
        or approval.required_job_title
        or getattr(approval.approval_level, 'job_title', None)
    )
    is_delegated = _is_approval_delegated(
        approval=approval,
        approver_job_title=approver_job_title,
        required_job_title=required_job_title,
    )
    return {
        'label': label,
        'decision': approval.get_decision_display(),
        'approver': approver_name,
        'approver_job_title': approver_job_title.title_name if approver_job_title else '',
        'is_delegated': is_delegated,
        'delegated_for_job_title': required_job_title.title_name if is_delegated and required_job_title else '',
        'approval_mode_label': approval_history_mode_label(
            approval=approval,
            approved_by_delegation=is_delegated,
        ),
        'created_at': approval.created_at,
    }


def normalize_requested_approval_mode(*, value: str | None) -> str | None:
    """Validate and normalize an explicit approval mode string."""
    cleaned = (value or '').strip()
    if not cleaned:
        return None
    if cleaned in VALID_APPROVAL_MODES:
        return cleaned
    raise PermissionDenied("وضع التعميد غير صالح.")


def resolve_approval_level_authorization(
    *,
    permissions: JobTitlePermission | None,
    approval_level: ApprovalLevel | None,
    requested_mode: str | None = None,
    lookup_context: _ApprovalLookupContext | None = None,
) -> dict[str, Any]:
    """Resolve direct and delegated authorization for an approval level."""
    job_title = getattr(permissions, 'job_title', None)
    effective_user = getattr(permissions, '_effective_user', None)
    if not job_title or approval_level is None:
        return {
            'allowed': False,
            'approval_mode': '',
            'approval_level': approval_level,
            'required_job_title': getattr(approval_level, 'job_title', None),
            'delegated_for_job_title': None,
            'approver_job_title': job_title,
            'normal_allowed': False,
            'delegated_allowed': False,
        }

    normal_permission_name = f"approval_level:{approval_level.pk}"
    delegation_permission_name = f"approval_delegation:{approval_level.pk}"
    if lookup_context is not None and lookup_context.permissions is permissions:
        normal_denied = lookup_context.has_override(
            normal_permission_name,
            UserPermissionOverride.ACTION_DENY,
        )
        delegated_denied = lookup_context.has_override(
            delegation_permission_name,
            UserPermissionOverride.ACTION_DENY,
        )
        delegated_granted = lookup_context.has_override(
            delegation_permission_name,
            UserPermissionOverride.ACTION_GRANT,
        )
        has_delegation = lookup_context.is_delegated_for_level(approval_level)
    else:
        normal_denied = user_permission_override_matches(
            effective_user,
            normal_permission_name,
            UserPermissionOverride.ACTION_DENY,
        )
        delegated_denied = user_permission_override_matches(
            effective_user,
            delegation_permission_name,
            UserPermissionOverride.ACTION_DENY,
        )
        delegated_granted = user_permission_override_matches(
            effective_user,
            delegation_permission_name,
            UserPermissionOverride.ACTION_GRANT,
        )
        has_delegation = ApprovalDelegation.objects.filter(
            source_job_title=job_title,
            approval_level=approval_level,
        ).exists()
    normal_allowed = approval_level.job_title_id == job_title.id and not normal_denied
    delegated_allowed = (has_delegation or delegated_granted) and not delegated_denied

    if requested_mode == APPROVAL_MODE_NORMAL:
        selected_mode = APPROVAL_MODE_NORMAL if normal_allowed else ''
    elif requested_mode == APPROVAL_MODE_DELEGATED:
        selected_mode = APPROVAL_MODE_DELEGATED if delegated_allowed else ''
    elif normal_allowed:
        selected_mode = APPROVAL_MODE_NORMAL
    elif delegated_allowed:
        selected_mode = APPROVAL_MODE_DELEGATED
    else:
        selected_mode = ''

    if selected_mode == APPROVAL_MODE_NORMAL:
        return {
            'allowed': True,
            'approval_mode': APPROVAL_MODE_NORMAL,
            'approval_level': approval_level,
            'required_job_title': approval_level.job_title,
            'delegated_for_job_title': None,
            'approver_job_title': job_title,
            'normal_allowed': normal_allowed,
            'delegated_allowed': delegated_allowed,
        }
    if selected_mode == APPROVAL_MODE_DELEGATED:
        return {
            'allowed': True,
            'approval_mode': APPROVAL_MODE_DELEGATED,
            'approval_level': approval_level,
            'required_job_title': approval_level.job_title,
            'delegated_for_job_title': approval_level.job_title,
            'approver_job_title': job_title,
            'normal_allowed': normal_allowed,
            'delegated_allowed': delegated_allowed,
        }
    return {
        'allowed': False,
        'approval_mode': '',
        'approval_level': approval_level,
        'required_job_title': approval_level.job_title,
        'delegated_for_job_title': None,
        'approver_job_title': job_title,
        'normal_allowed': normal_allowed,
        'delegated_allowed': delegated_allowed,
    }


def can_approve_level(
    *,
    permissions: JobTitlePermission | None,
    approval_level: ApprovalLevel | None,
) -> bool:
    """Return whether permissions authorize approving the given approval level."""
    return bool(
        resolve_approval_level_authorization(
            permissions=permissions,
            approval_level=approval_level,
        )['allowed']
    )


def approval_record_metadata(*, authorization: dict[str, Any]) -> dict[str, Any]:
    """Extract approval_mode and job title metadata fields from an authorization dict."""
    return {
        'approval_mode': authorization['approval_mode'] or 'normal',
        'required_job_title': authorization['required_job_title'],
        'delegated_for_job_title': authorization['delegated_for_job_title'],
    }


def approval_action_label(*, authorization: dict[str, Any], normal_label: str) -> str:
    """Format an action button label reflecting delegated approval if active."""
    required_job_title = authorization.get('required_job_title')
    if authorization.get('approval_mode') == APPROVAL_MODE_DELEGATED and required_job_title:
        return f"{normal_label} نيابة عن {required_job_title.title_name}"
    return normal_label


def approval_history_mode_label(
    *,
    approval: SparePartApproval | CompleteReportApproval | None,
    approved_by_delegation: bool | None = None,
) -> str:
    """Return Arabic label describing whether an approval was direct or delegated."""
    if not approval:
        return ''
    if approved_by_delegation is None:
        approved_by_delegation = _is_approval_delegated(approval=approval)
    return 'تعميد نيابة' if approved_by_delegation else 'تعميد بصفته'


def build_approval_action_options(
    *,
    user: AbstractBaseUser | AnonymousUser,
    authorization: dict[str, Any],
    workflow_type: str,
    subject_number: int,
    action_url: str,
    extra_action: str = '',
    employee_cache: dict[int, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """Build UI action option dictionaries for direct and/or delegated approval."""
    if not authorization or not authorization.get('allowed'):
        return []

    current_user_name = (user.get_full_name() or user.username) if user else ''
    approver_job_title = authorization.get('approver_job_title')
    required_job_title = authorization.get('required_job_title')
    approval_level = authorization.get('approval_level')
    required_employee_names = compact_employee_names(
        job_title=required_job_title,
        cache=employee_cache,
    )
    required_employee_names_text = '، '.join(required_employee_names)
    workflow_label = APPROVAL_CONFIRMATION_WORKFLOW_LABELS.get(workflow_type, 'طلب')
    current_job_title_name = approver_job_title.title_name if approver_job_title else 'بدون مسمى وظيفي'
    required_job_title_name = required_job_title.title_name if required_job_title else 'غير محدد'
    level_label = f"المستوى {approval_level.order_number}" if approval_level else 'المستوى الحالي'

    base_data = {
        'action_url': action_url,
        'extra_action': extra_action,
        'workflow_label': workflow_label,
        'subject_number': subject_number,
        'current_user_name': current_user_name,
        'current_user_job_title': current_job_title_name,
        'required_level': level_label,
        'required_job_title': required_job_title_name,
        'required_employee_names': required_employee_names,
        'required_employee_names_text': required_employee_names_text,
        'has_required_employees': bool(required_employee_names),
    }

    actions: list[dict[str, Any]] = []
    if authorization.get('normal_allowed'):
        actions.append({
            **base_data,
            'mode': APPROVAL_MODE_NORMAL,
            'button_label': f"تعميد بصفتي - {current_job_title_name}",
            'button_class': 'btn-success',
            'modal_title': 'تأكيد التعميد',
            'confirm_label': 'تأكيد التعميد',
            'confirmation_text': f"هل تريد تعميد {workflow_label} رقم #{subject_number} بصفتك {current_job_title_name}؟",
        })
    if authorization.get('delegated_allowed'):
        actions.append({
            **base_data,
            'mode': APPROVAL_MODE_DELEGATED,
            'button_label': f"تعميد نيابة عن {required_job_title_name}",
            'button_class': 'btn-warning',
            'modal_title': 'تأكيد التعميد نيابة عن',
            'confirm_label': 'تأكيد التعميد نيابة عن',
            'confirmation_text': (
                f"أنت على وشك تعميد {workflow_label} رقم #{subject_number} نيابة عن {required_job_title_name}. "
                "سيتم تسجيل العملية باسمك مع توضيح أنك اعتمدت نيابة عن هذا المستوى. هل تريد المتابعة؟"
            ),
        })
    return actions


def has_user_approval(
    *,
    obj: SparePartRequest | CompleteReport | None,
    user: AbstractBaseUser | AnonymousUser,
    approval_level: ApprovalLevel | None = None,
) -> bool:
    """Return whether user has already recorded an approval on obj (optionally for a level)."""
    if not obj or not user or not user.is_authenticated:
        return False
    prefetched = getattr(obj, '_prefetched_objects_cache', {})
    if 'approvals' in prefetched:
        approvals = prefetched['approvals']
        if approval_level is not None:
            return any(
                approval.approver_id == user.pk and approval.approval_level_id == approval_level.pk
                for approval in approvals
            )
        return any(approval.approver_id == user.pk for approval in approvals)
    queryset = obj.approvals.filter(approver=user)
    if approval_level is not None:
        queryset = queryset.filter(approval_level=approval_level)
    return queryset.exists()


def latest_related(*, obj: Any, related_name: str) -> Any:
    """Return the latest related object by pk from a reverse manager."""
    related_objects = list(getattr(obj, related_name).all())
    return max(related_objects, key=lambda item: item.pk, default=None)


def latest_approval(
    *,
    obj: SparePartRequest | CompleteReport | None,
) -> SparePartApproval | CompleteReportApproval | None:
    """Return the most recent approval record by created_at on obj, or None."""
    if not obj:
        return None
    approvals = list(obj.approvals.all())
    return max(approvals, key=lambda approval: approval.created_at, default=None)


def get_approver_profile(
    *,
    approval: SparePartApproval | CompleteReportApproval | None,
) -> Profile | None:
    """Return the Profile of an approval's approver user, if present."""
    return getattr(approval.approver, 'profile', None) if approval and approval.approver else None


def approval_tracking_status_for_level(
    *,
    level: ApprovalLevel,
    approval: SparePartApproval | CompleteReportApproval | None,
    current_pending_order: int | None,
) -> dict[str, Any]:
    """Return tracking badge, icon, and status flags for a workflow approval level."""
    if approval and approval.decision == 'accepted':
        return {
            'status_key': 'approved',
            'status_label': 'تم التعميد',
            'status_badge_class': 'badge-success',
            'status_icon': 'check_circle',
            'is_approved': True,
            'is_rejected': False,
            'is_current_pending_level': False,
        }
    if approval and approval.decision == 'rejected':
        return {
            'status_key': 'rejected',
            'status_label': 'تم الرفض',
            'status_badge_class': 'badge-danger',
            'status_icon': 'cancel',
            'is_approved': False,
            'is_rejected': True,
            'is_current_pending_level': False,
        }
    if current_pending_order == level.order_number:
        return {
            'status_key': 'current_pending',
            'status_label': 'بانتظار التعميد',
            'status_badge_class': 'badge-warning',
            'status_icon': 'hourglass_empty',
            'is_approved': False,
            'is_rejected': False,
            'is_current_pending_level': True,
        }
    return {
        'status_key': 'waiting',
        'status_label': 'لم يصل الدور بعد / قيد الانتظار',
        'status_badge_class': 'badge-secondary',
        'status_icon': 'schedule',
        'is_approved': False,
        'is_rejected': False,
        'is_current_pending_level': False,
    }


def build_approval_tracking_section(
    *,
    workflow_type: str,
    subject: SparePartRequest | CompleteReport,
    subject_label: str,
    current_order: int,
    is_waiting_for_approval: bool,
) -> dict[str, Any]:
    """Build per-level approval tracking section dictionary for a spare request or report."""
    levels = list(get_approval_levels_for_workflow(workflow_type=workflow_type))
    approvals = list(
        subject.approvals.filter(
            approval_level__workflow_type=workflow_type,
            approval_level__isnull=False,
        )
        .select_related(
            'approval_level',
            'approval_level__job_title',
            'required_job_title',
            'delegated_for_job_title',
            'approver',
            'approver__profile__job_title',
        )
        .order_by('created_at')
    )
    approvals_by_level = {
        approval.approval_level_id: approval
        for approval in approvals
    }
    current_pending_order: int | None = None
    if is_waiting_for_approval:
        pending_level = next(
            (
                level for level in levels
                if level.order_number > current_order and level.pk not in approvals_by_level
            ),
            None,
        )
        current_pending_order = pending_level.order_number if pending_level else None

    tracking_levels: list[dict[str, Any]] = []
    for level in levels:
        approval = approvals_by_level.get(level.pk)
        approver_profile = get_approver_profile(approval=approval)
        approved_by_job_title = getattr(approver_profile, 'job_title', None)
        status = approval_tracking_status_for_level(
            level=level,
            approval=approval,
            current_pending_order=current_pending_order,
        )
        approved_by_name = ''
        if approval and approval.approver:
            approved_by_name = approval.approver.get_full_name() or approval.approver.username
        approved_by_delegation = _is_approval_delegated(
            approval=approval,
            approver_job_title=approved_by_job_title,
            required_job_title=level.job_title,
            require_accepted=True,
        )
        delegated_for_job_title = ''
        if approved_by_delegation:
            delegated_for_job_title = (
                approval.delegated_for_job_title.title_name
                if approval and approval.delegated_for_job_title
                else level.job_title.title_name
            )
        tracking_levels.append({
            'order_number': level.order_number,
            'required_job_title': level.job_title.title_name,
            'is_approved': status['is_approved'],
            'is_rejected': status['is_rejected'],
            'is_current_pending_level': status['is_current_pending_level'],
            'status_key': status['status_key'],
            'status_label': status['status_label'],
            'status_badge_class': status['status_badge_class'],
            'status_icon': status['status_icon'],
            'approved_by': approved_by_name,
            'approved_by_job_title': approved_by_job_title.title_name if approved_by_job_title else '',
            'approved_at': approval.created_at if approval else None,
            'approved_by_delegation': approved_by_delegation,
            'delegated_for_job_title': delegated_for_job_title,
            'approval_mode_label': (
                approval_history_mode_label(approval=approval, approved_by_delegation=approved_by_delegation)
                if approval
                else ''
            ),
            'decision': approval.decision if approval else '',
            'decision_label': approval.get_decision_display() if approval else '',
        })

    return {
        'workflow_label': APPROVAL_TRACKING_LABELS.get(workflow_type, workflow_type),
        'workflow_type': workflow_type,
        'subject_label': subject_label,
        'levels': tracking_levels,
        'has_configured_levels': bool(levels),
    }


def build_maintenance_approval_tracking_sections(
    *,
    maintenance_request: MaintenanceRequest | None = None,
    spare_part_requests: Iterable[SparePartRequest],
    latest_report: CompleteReport | None,
) -> list[dict[str, Any]]:
    """Build all approval tracking sections for a maintenance request's spare requests and report."""
    del maintenance_request
    sections: list[dict[str, Any]] = []
    for spare_request in spare_part_requests:
        workflow_type = get_spare_part_workflow_type(spare_part_request=spare_request)
        sections.append(
            build_approval_tracking_section(
                workflow_type=workflow_type,
                subject=spare_request,
                subject_label=f"طلب قطع الغيار #{spare_request.pk}",
                current_order=spare_request.acceptance,
                is_waiting_for_approval=spare_request.status == SPARE_PART_WAITING_STATUS,
            )
        )
    if latest_report:
        sections.append(
            build_approval_tracking_section(
                workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT,
                subject=latest_report,
                subject_label=f"تقرير الإنجاز #{latest_report.pk}",
                current_order=latest_report.acceptance,
                is_waiting_for_approval=latest_report.status == REPORT_WAITING_STATUS,
            )
        )
    return sections


def can_approve_order(
    *,
    current_order: int,
    permissions: JobTitlePermission | None,
    workflow_type: str,
) -> bool:
    """Return whether permissions allow approving the next level after current_order."""
    next_level = get_next_approval_level(workflow_type=workflow_type, current_order=current_order)
    return can_approve_level(permissions=permissions, approval_level=next_level)


def get_approval_authorization(
    *,
    current_order: int,
    permissions: JobTitlePermission | None,
    workflow_type: str,
    lookup_context: _ApprovalLookupContext | None = None,
) -> tuple[ApprovalLevel | None, dict[str, Any]]:
    """Return (next_level, authorization_dict) for the given workflow and order."""
    next_level = (
        lookup_context.get_next_level(workflow_type, current_order)
        if lookup_context is not None
        else get_next_approval_level(workflow_type=workflow_type, current_order=current_order)
    )
    return next_level, resolve_approval_level_authorization(
        permissions=permissions,
        approval_level=next_level,
        lookup_context=lookup_context,
    )


def get_spare_part_approval_settings(
    *,
    spare_part_request: SparePartRequest,
    permissions: JobTitlePermission | None = None,
) -> dict[str, str]:
    """Return permission_name and workflow_type for a spare part request's order_kind."""
    del permissions
    if spare_part_request.order_kind == 'store_requisition':
        return {
            'permission_name': 'can_approve_store_requisition',
            'workflow_type': ApprovalWorkflow.STORE_ISSUE,
        }
    return {
        'permission_name': 'can_approve_purchase_order',
        'workflow_type': ApprovalWorkflow.PURCHASE,
    }


def can_user_approve_spare_part_request(
    *,
    spare_part_request: SparePartRequest,
    permissions: JobTitlePermission | None,
    lookup_context: _ApprovalLookupContext | None = None,
) -> bool:
    """Return whether permissions allow approving the spare part request at its current level."""
    if spare_part_request.status != SPARE_PART_WAITING_STATUS:
        return False
    approval_settings = get_spare_part_approval_settings(
        spare_part_request=spare_part_request,
        permissions=permissions,
    )
    if not getattr(permissions, approval_settings['permission_name'], False):
        return False
    current_level, authorization = get_approval_authorization(
        current_order=spare_part_request.acceptance,
        permissions=permissions,
        workflow_type=approval_settings['workflow_type'],
        lookup_context=lookup_context,
    )
    return bool(current_level is not None and authorization['allowed'])


def can_user_approve_complete_report(
    *,
    report: CompleteReport | None,
    permissions: JobTitlePermission | None,
    lookup_context: _ApprovalLookupContext | None = None,
) -> bool:
    """Return whether permissions allow approving the completion report at its current level."""
    if not report or report.status != REPORT_WAITING_STATUS:
        return False
    if not getattr(permissions, 'can_approve_achievement_report', False):
        return False
    current_level, authorization = get_approval_authorization(
        current_order=report.acceptance,
        permissions=permissions,
        workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT,
        lookup_context=lookup_context,
    )
    return bool(current_level is not None and authorization['allowed'])


# ---------------------------------------------------------------------------
# Button visibility & actionable predicates
# ---------------------------------------------------------------------------


def can_show_spare_part_approval_buttons(
    *,
    user: AbstractBaseUser | AnonymousUser,
    spare_request: SparePartRequest | None,
    lookup_context: _ApprovalLookupContext | None = None,
    maintenance_request: MaintenanceRequest | None = None,
) -> bool:
    """Return whether spare part approval buttons should be shown to user."""
    if not spare_request or not user or not user.is_authenticated:
        return False
    if spare_request.status != SPARE_PART_WAITING_STATUS:
        return False
    parent_request = maintenance_request or spare_request.maintenance_request
    if parent_request.status != 'awaiting_parts':
        return False
    workflow_type = get_spare_part_workflow_type(spare_part_request=spare_request)
    next_level = (
        lookup_context.get_next_level(workflow_type, spare_request.acceptance)
        if lookup_context is not None
        else get_next_approval_level(
            workflow_type=workflow_type,
            current_order=spare_request.acceptance,
        )
    )
    if has_user_approval(obj=spare_request, user=user, approval_level=next_level):
        return False
    permissions = (
        lookup_context.permissions
        if lookup_context is not None and lookup_context.permissions is not None
        else get_permissions(user=user)
    )
    return can_user_approve_spare_part_request(
        spare_part_request=spare_request,
        permissions=permissions,
        lookup_context=lookup_context,
    )


def can_show_spare_part_reject_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    spare_request: SparePartRequest | None,
) -> bool:
    """Return whether spare part rejection button should be shown to user."""
    return can_show_spare_part_approval_buttons(user=user, spare_request=spare_request)


def can_show_maintenance_accept_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    maintenance_request: MaintenanceRequest,
    permissions: JobTitlePermission | None = None,
) -> bool:
    """Return whether maintenance request assignment/acceptance button is visible to user."""
    resolved_permissions = permissions if permissions is not None else get_permissions(user=user)
    return bool(
        resolved_permissions.can_approve_maintenance
        and maintenance_request.status in ('pending', 'reject_assignment')
    )


def can_show_maintenance_reject_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    maintenance_request: MaintenanceRequest,
    permissions: JobTitlePermission | None = None,
) -> bool:
    """Return whether maintenance request rejection button is visible to user."""
    resolved_permissions = permissions if permissions is not None else get_permissions(user=user)
    return bool(
        resolved_permissions.can_approve_maintenance
        and maintenance_request.status == 'pending'
    )


def can_show_assignment_accept_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    maintenance_request: MaintenanceRequest,
    permissions: JobTitlePermission | None = None,
    profile: Profile | None = None,
) -> bool:
    """Return whether assigned engineer can accept assignment."""
    if maintenance_request.status != 'assigned':
        return False
    resolved_profile = profile if profile is not None else get_profile(user=user)
    if not resolved_profile or maintenance_request.assigned_technician_id != resolved_profile.pk:
        return False
    resolved_permissions = permissions if permissions is not None else get_permissions(user=user)
    return bool(resolved_permissions.is_engineer)


def can_show_assignment_reject_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    maintenance_request: MaintenanceRequest,
    permissions: JobTitlePermission | None = None,
    profile: Profile | None = None,
) -> bool:
    """Return whether assigned engineer can reject assignment."""
    return can_show_assignment_accept_button(
        user=user,
        maintenance_request=maintenance_request,
        permissions=permissions,
        profile=profile,
    )


def can_show_reassign_engineer_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    maintenance_request: MaintenanceRequest,
    permissions: JobTitlePermission | None = None,
) -> bool:
    """Return whether reassign engineer button is visible to user."""
    resolved_permissions = permissions if permissions is not None else get_permissions(user=user)
    return bool(
        resolved_permissions.can_approve_maintenance
        and maintenance_request.status == 'reject_assignment'
    )


def can_show_create_spare_part_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    maintenance_request: MaintenanceRequest,
    permissions: JobTitlePermission | None = None,
    profile: Profile | None = None,
) -> bool:
    """Return whether create spare part request button is visible to user."""
    if maintenance_request.status != 'accept_assignment_start_progress':
        return False
    resolved_profile = profile if profile is not None else get_profile(user=user)
    if not resolved_profile or maintenance_request.assigned_technician_id != resolved_profile.pk:
        return False
    resolved_permissions = permissions if permissions is not None else get_permissions(user=user)
    return bool(resolved_permissions.can_add_spare_parts)


def can_show_create_complete_report_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    maintenance_request: MaintenanceRequest,
    permissions: JobTitlePermission | None = None,
    profile: Profile | None = None,
) -> bool:
    """Return whether create completion report button is visible to user."""
    if maintenance_request.status not in (
        'accept_assignment_start_progress',
        'obtained_parts',
        'completed_report_rejected',
    ):
        return False
    resolved_profile = profile if profile is not None else get_profile(user=user)
    if not resolved_profile or maintenance_request.assigned_technician_id != resolved_profile.pk:
        return False
    resolved_permissions = permissions if permissions is not None else get_permissions(user=user)
    return bool(resolved_permissions.can_add_achievement_report)


def can_show_spare_part_resubmit_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    spare_request: SparePartRequest | None,
    permissions: JobTitlePermission | None = None,
    profile: Profile | None = None,
) -> bool:
    """Return whether resubmit spare part button is visible to user."""
    if not spare_request or spare_request.status != 'rejected':
        return False
    resolved_profile = profile if profile is not None else get_profile(user=user)
    if not resolved_profile or spare_request.engineer_id != resolved_profile.pk:
        return False
    resolved_permissions = permissions if permissions is not None else get_permissions(user=user)
    return bool(resolved_permissions.can_edit_delete_pending_parts)


def can_show_purchase_available_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    spare_request: SparePartRequest | None,
    permissions: JobTitlePermission | None = None,
) -> bool:
    """Return whether mark-purchase-available button is visible to user."""
    if not spare_request or spare_request.status != 'waiting_purchase_accepted_parts':
        return False
    resolved_permissions = permissions if permissions is not None else get_permissions(user=user)
    return bool(resolved_permissions.can_register_spare_part_available)


def can_show_issue_from_store_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    spare_request: SparePartRequest | None,
    permissions: JobTitlePermission | None = None,
) -> bool:
    """Return whether issue-from-store button is visible to user."""
    if not spare_request or spare_request.status not in (
        'bought_available_parts',
        'issue_available_parts_issued_waiting_confirmation',
    ):
        return False
    resolved_permissions = permissions if permissions is not None else get_permissions(user=user)
    return bool(resolved_permissions.can_issue_from_store)


def can_show_confirm_issuance_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    spare_request: SparePartRequest | None,
    permissions: JobTitlePermission | None = None,
    profile: Profile | None = None,
) -> bool:
    """Return whether confirm-issuance button is visible to user."""
    if not spare_request or spare_request.status != 'avaliable_parts_issued_waiting_confirmation':
        return False
    resolved_profile = profile if profile is not None else get_profile(user=user)
    if not resolved_profile or spare_request.engineer_id != resolved_profile.pk:
        return False
    resolved_permissions = permissions if permissions is not None else get_permissions(user=user)
    return bool(resolved_permissions.can_confirm_issuance)


def can_show_complete_report_approval_buttons(
    *,
    user: AbstractBaseUser | AnonymousUser,
    report: CompleteReport | None,
    lookup_context: _ApprovalLookupContext | None = None,
    maintenance_request: MaintenanceRequest | None = None,
) -> bool:
    """Return whether completion report approval buttons are visible to user."""
    if not report or not user or not user.is_authenticated:
        return False
    if report.status != REPORT_WAITING_STATUS:
        return False
    parent_request = maintenance_request or report.maintenance_request
    if parent_request.status != MAINTENANCE_REPORT_WAITING_STATUS:
        return False
    next_level = (
        lookup_context.get_next_level(ApprovalWorkflow.ACHIEVEMENT_REPORT, report.acceptance)
        if lookup_context is not None
        else get_next_approval_level(
            workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT,
            current_order=report.acceptance,
        )
    )
    if has_user_approval(obj=report, user=user, approval_level=next_level):
        return False
    permissions = (
        lookup_context.permissions
        if lookup_context is not None and lookup_context.permissions is not None
        else get_permissions(user=user)
    )
    return can_user_approve_complete_report(
        report=report,
        permissions=permissions,
        lookup_context=lookup_context,
    )


def can_show_complete_report_reject_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    report: CompleteReport | None,
) -> bool:
    """Return whether completion report rejection button is visible to user."""
    return can_show_complete_report_approval_buttons(user=user, report=report)


def can_show_complete_report_resubmit_button(
    *,
    user: AbstractBaseUser | AnonymousUser,
    report: CompleteReport | None,
    permissions: JobTitlePermission | None = None,
    profile: Profile | None = None,
    maintenance_request: MaintenanceRequest | None = None,
) -> bool:
    """Return whether completion report resubmit button is visible to user."""
    if not report or report.status != 'rejected':
        return False
    resolved_profile = profile if profile is not None else get_profile(user=user)
    parent_request = maintenance_request or report.maintenance_request
    if not resolved_profile or parent_request.assigned_technician_id != resolved_profile.pk:
        return False
    resolved_permissions = permissions if permissions is not None else get_permissions(user=user)
    return bool(resolved_permissions.can_edit_delete_pending_report)


def _actionable_maintenance_candidate_filter(
    *,
    permissions: JobTitlePermission,
    profile: Profile,
) -> Q | None:
    clauses: list[Q] = []
    if permissions.can_approve_maintenance:
        clauses.append(Q(status__in=('pending', 'reject_assignment')))
    if permissions.is_engineer:
        clauses.append(Q(status='assigned', assigned_technician_id=profile.pk))
    if permissions.can_add_spare_parts:
        clauses.append(Q(status='accept_assignment_start_progress', assigned_technician_id=profile.pk))
    if permissions.can_add_achievement_report:
        clauses.append(
            Q(
                status__in=(
                    'accept_assignment_start_progress',
                    'obtained_parts',
                    'completed_report_rejected',
                ),
                assigned_technician_id=profile.pk,
            )
        )
    if permissions.can_approve_purchase_order and permissions.can_approve_store_requisition:
        clauses.append(Q(status='awaiting_parts', spare_parts__status=SPARE_PART_WAITING_STATUS))
    elif permissions.can_approve_purchase_order:
        clauses.append(
            Q(
                status='awaiting_parts',
                spare_parts__status=SPARE_PART_WAITING_STATUS,
                spare_parts__order_kind='purchase_requisition',
            )
        )
    elif permissions.can_approve_store_requisition:
        clauses.append(
            Q(
                status='awaiting_parts',
                spare_parts__status=SPARE_PART_WAITING_STATUS,
                spare_parts__order_kind='store_requisition',
            )
        )
    if permissions.can_edit_delete_pending_parts:
        clauses.append(Q(spare_parts__status='rejected', spare_parts__engineer_id=profile.pk))
    if permissions.can_register_spare_part_available:
        clauses.append(Q(spare_parts__status='waiting_purchase_accepted_parts'))
    if permissions.can_issue_from_store:
        clauses.append(
            Q(
                spare_parts__status__in=(
                    'bought_available_parts',
                    'issue_available_parts_issued_waiting_confirmation',
                )
            )
        )
    if permissions.can_confirm_issuance:
        clauses.append(
            Q(
                spare_parts__status='avaliable_parts_issued_waiting_confirmation',
                spare_parts__engineer_id=profile.pk,
            )
        )
    if permissions.can_approve_achievement_report:
        clauses.append(
            Q(
                status=MAINTENANCE_REPORT_WAITING_STATUS,
                completed_report__status=REPORT_WAITING_STATUS,
            )
        )
    if permissions.can_edit_delete_pending_report:
        clauses.append(Q(completed_report__status='rejected', assigned_technician_id=profile.pk))

    if not clauses:
        return None
    combined = clauses[0]
    for clause in clauses[1:]:
        combined |= clause
    return combined


def _actionable_spare_part_candidate_filter(
    *,
    permissions: JobTitlePermission,
    profile: Profile,
) -> Q | None:
    clauses: list[Q] = []
    if permissions.can_approve_purchase_order and permissions.can_approve_store_requisition:
        clauses.append(Q(status=SPARE_PART_WAITING_STATUS, maintenance_request__status='awaiting_parts'))
    elif permissions.can_approve_purchase_order:
        clauses.append(
            Q(
                status=SPARE_PART_WAITING_STATUS,
                order_kind='purchase_requisition',
                maintenance_request__status='awaiting_parts',
            )
        )
    elif permissions.can_approve_store_requisition:
        clauses.append(
            Q(
                status=SPARE_PART_WAITING_STATUS,
                order_kind='store_requisition',
                maintenance_request__status='awaiting_parts',
            )
        )
    if permissions.can_register_spare_part_available:
        clauses.append(Q(status='waiting_purchase_accepted_parts'))
    if permissions.can_issue_from_store:
        clauses.append(
            Q(
                status__in=(
                    'bought_available_parts',
                    'issue_available_parts_issued_waiting_confirmation',
                )
            )
        )
    if permissions.can_confirm_issuance:
        clauses.append(
            Q(
                status='avaliable_parts_issued_waiting_confirmation',
                engineer_id=profile.pk,
            )
        )

    if not clauses:
        return None
    combined = clauses[0]
    for clause in clauses[1:]:
        combined |= clause
    return combined


def user_can_take_maintenance_action(
    *,
    user: AbstractBaseUser | AnonymousUser,
    maintenance_request: MaintenanceRequest,
    lookup_context: _ApprovalLookupContext | None = None,
) -> bool:
    """Return whether user has at least one pending action on maintenance_request."""
    if maintenance_request.status in FINAL_MAINTENANCE_STATUSES:
        return False

    context = lookup_context if lookup_context is not None else _ApprovalLookupContext(user=user)
    permissions = context.permissions
    profile = context.profile

    direct_action = any((
        can_show_maintenance_accept_button(user=user, maintenance_request=maintenance_request, permissions=permissions),
        can_show_maintenance_reject_button(user=user, maintenance_request=maintenance_request, permissions=permissions),
        can_show_assignment_accept_button(user=user, maintenance_request=maintenance_request, permissions=permissions, profile=profile),
        can_show_assignment_reject_button(user=user, maintenance_request=maintenance_request, permissions=permissions, profile=profile),
        can_show_reassign_engineer_button(user=user, maintenance_request=maintenance_request, permissions=permissions),
        can_show_create_spare_part_button(user=user, maintenance_request=maintenance_request, permissions=permissions, profile=profile),
        can_show_create_complete_report_button(user=user, maintenance_request=maintenance_request, permissions=permissions, profile=profile),
    ))
    if direct_action:
        return True

    for spare_request in maintenance_request.spare_parts.all():
        if any((
            can_show_spare_part_approval_buttons(
                user=user,
                spare_request=spare_request,
                lookup_context=context,
                maintenance_request=maintenance_request,
            ),
            can_show_spare_part_resubmit_button(
                user=user,
                spare_request=spare_request,
                permissions=permissions,
                profile=profile,
            ),
            can_show_purchase_available_button(
                user=user,
                spare_request=spare_request,
                permissions=permissions,
            ),
            can_show_issue_from_store_button(
                user=user,
                spare_request=spare_request,
                permissions=permissions,
            ),
            can_show_confirm_issuance_button(
                user=user,
                spare_request=spare_request,
                permissions=permissions,
                profile=profile,
            ),
        )):
            return True

    for report in maintenance_request.completed_report.all():
        if any((
            can_show_complete_report_approval_buttons(
                user=user,
                report=report,
                lookup_context=context,
                maintenance_request=maintenance_request,
            ),
            can_show_complete_report_resubmit_button(
                user=user,
                report=report,
                permissions=permissions,
                profile=profile,
                maintenance_request=maintenance_request,
            ),
        )):
            return True

    return False


def get_user_actionable_maintenance_requests(
    *,
    user: AbstractBaseUser | AnonymousUser,
    lookup_context: _ApprovalLookupContext | None = None,
) -> list[MaintenanceRequest]:
    """Return active visible maintenance requests where user can currently take an action."""
    if not user or not user.is_authenticated:
        return []
    context = lookup_context if lookup_context is not None else _ApprovalLookupContext(user=user)
    if not context.permissions or not context.profile:
        return []
    candidate_filter = _actionable_maintenance_candidate_filter(
        permissions=context.permissions,
        profile=context.profile,
    )
    if candidate_filter is None:
        return []

    queryset = (
        active_maintenance_queryset(
            queryset=visible_maintenance_requests(user=user, queryset=MaintenanceRequest.objects.all()),
        )
        .filter(candidate_filter)
        .prefetch_related(
            Prefetch(
                'spare_parts',
                queryset=SparePartRequest.objects.only(
                    'id',
                    'maintenance_request_id',
                    'engineer_id',
                    'order_kind',
                    'status',
                    'acceptance',
                ).prefetch_related(
                    Prefetch(
                        'approvals',
                        queryset=SparePartApproval.objects.only('id', 'request_id', 'approver_id', 'approval_level_id'),
                    )
                ),
            ),
            Prefetch(
                'completed_report',
                queryset=CompleteReport.objects.only(
                    'id',
                    'maintenance_request_id',
                    'status',
                    'acceptance',
                ).prefetch_related(
                    Prefetch(
                        'approvals',
                        queryset=CompleteReportApproval.objects.only('id', 'report_id', 'approver_id', 'approval_level_id'),
                    )
                ),
            ),
        )
    )
    return [
        maintenance_request
        for maintenance_request in queryset
        if user_can_take_maintenance_action(
            user=user,
            maintenance_request=maintenance_request,
            lookup_context=context,
        )
    ]


def get_pending_maintenance_actions_count(
    *,
    user: AbstractBaseUser | AnonymousUser,
    lookup_context: _ApprovalLookupContext | None = None,
) -> int:
    """Return count of active maintenance requests requiring user's action."""
    return len(get_user_actionable_maintenance_requests(user=user, lookup_context=lookup_context))


def user_can_take_spare_part_action(
    *,
    user: AbstractBaseUser | AnonymousUser,
    spare_request: SparePartRequest,
    lookup_context: _ApprovalLookupContext | None = None,
) -> bool:
    """Return whether user can currently take an action on spare_request."""
    context = lookup_context if lookup_context is not None else _ApprovalLookupContext(user=user)
    permissions = context.permissions
    profile = context.profile
    return any((
        can_show_spare_part_approval_buttons(
            user=user,
            spare_request=spare_request,
            lookup_context=context,
        ),
        can_show_spare_part_resubmit_button(
            user=user,
            spare_request=spare_request,
            permissions=permissions,
            profile=profile,
        ),
        can_show_purchase_available_button(
            user=user,
            spare_request=spare_request,
            permissions=permissions,
        ),
        can_show_issue_from_store_button(
            user=user,
            spare_request=spare_request,
            permissions=permissions,
        ),
        can_show_confirm_issuance_button(
            user=user,
            spare_request=spare_request,
            permissions=permissions,
            profile=profile,
        ),
    ))


def get_user_actionable_spare_part_requests(
    *,
    user: AbstractBaseUser | AnonymousUser,
    lookup_context: _ApprovalLookupContext | None = None,
) -> list[SparePartRequest]:
    """Return visible active spare part requests (excluding issued and rejected) requiring user's action."""
    if not user or not user.is_authenticated:
        return []
    context = lookup_context if lookup_context is not None else _ApprovalLookupContext(user=user)
    if not context.permissions or not context.profile:
        return []
    candidate_filter = _actionable_spare_part_candidate_filter(
        permissions=context.permissions,
        profile=context.profile,
    )
    if candidate_filter is None:
        return []

    queryset = (
        visible_spare_part_requests(
            user=user,
            queryset=SparePartRequest.objects.select_related('maintenance_request'),
        )
        .exclude(status__in=FINAL_SPARE_PART_STATUSES)
        .filter(candidate_filter)
        .prefetch_related(
            Prefetch(
                'approvals',
                queryset=SparePartApproval.objects.only('id', 'request_id', 'approver_id', 'approval_level_id'),
            )
        )
    )
    return [
        spare_request
        for spare_request in queryset
        if user_can_take_spare_part_action(
            user=user,
            spare_request=spare_request,
            lookup_context=context,
        )
    ]


def get_pending_spare_part_actions_count(
    *,
    user: AbstractBaseUser | AnonymousUser,
    lookup_context: _ApprovalLookupContext | None = None,
) -> int:
    """Return count of spare part requests requiring user's action."""
    return len(get_user_actionable_spare_part_requests(user=user, lookup_context=lookup_context))


# ---------------------------------------------------------------------------
# Filtering, sorting, and filter options
# ---------------------------------------------------------------------------


def apply_maintenance_filters(
    *,
    queryset: QuerySet[MaintenanceRequest],
    user: AbstractBaseUser | AnonymousUser,
    q: str = '',
    status: str = '',
    department: str | int = '',
    engineer: str | int = '',
    priority: str = '',
    created_from: str | date | None = None,
    created_to: str | date | None = None,
    only_my_actions: bool | str = False,
) -> QuerySet[MaintenanceRequest]:
    """Filter active maintenance requests by explicit query parameters."""
    filtered = _apply_common_maintenance_filters(
        queryset=queryset,
        allowed_statuses=ACTIVE_MAINTENANCE_STATUSES,
        q=q,
        status=status,
        department=department,
        engineer=engineer,
        priority=priority,
        created_from=created_from,
        created_to=created_to,
    )
    if _is_truthy_flag(only_my_actions):
        actionable_ids = [
            maintenance_request.pk
            for maintenance_request in get_user_actionable_maintenance_requests(user=user)
        ]
        filtered = filtered.filter(pk__in=actionable_ids)
    return filtered


def apply_maintenance_sorting(
    *,
    queryset: QuerySet[MaintenanceRequest],
    sort: str = 'newest',
) -> QuerySet[MaintenanceRequest]:
    """Sort active maintenance requests according to the given sort key."""
    return _apply_maintenance_priority_sorting(
        queryset=queryset,
        sort=sort,
        sort_options=MAINTENANCE_SORT_OPTIONS,
    )


def get_maintenance_filter_options(
    *,
    base_queryset: QuerySet[MaintenanceRequest],
    user: AbstractBaseUser | AnonymousUser | None = None,
) -> dict[str, Any]:
    """Build filter dropdown options for active maintenance requests."""
    del user
    return _build_maintenance_filter_options(
        base_queryset=base_queryset,
        allowed_statuses=ACTIVE_MAINTENANCE_STATUSES,
        sort_labels=MAINTENANCE_SORT_LABELS,
    )


def apply_spare_part_filters(
    *,
    queryset: QuerySet[SparePartRequest],
    user: AbstractBaseUser | AnonymousUser,
    q: str = '',
    status: str = '',
    order_kind: str = '',
    department: str | int = '',
    engineer: str | int = '',
    created_from: str | date | None = None,
    created_to: str | date | None = None,
    only_my_actions: bool | str = False,
) -> QuerySet[SparePartRequest]:
    """Filter active spare part requests by explicit query parameters."""
    filtered = _apply_common_spare_part_filters(
        queryset=queryset,
        allowed_statuses=ACTIVE_SPARE_PART_STATUSES,
        include_maintenance_description=False,
        q=q,
        status=status,
        order_kind=order_kind,
        department=department,
        engineer=engineer,
        created_from=created_from,
        created_to=created_to,
    )
    if _is_truthy_flag(only_my_actions):
        actionable_ids = [
            spare_request.pk
            for spare_request in get_user_actionable_spare_part_requests(user=user)
        ]
        filtered = filtered.filter(pk__in=actionable_ids)
    return filtered


def apply_spare_part_sorting(
    *,
    queryset: QuerySet[SparePartRequest],
    sort: str = 'newest',
) -> QuerySet[SparePartRequest]:
    """Sort active spare part requests according to the given sort key."""
    return queryset.order_by(SPARE_PART_SORT_OPTIONS.get(sort or 'newest', '-created_at'))


def get_spare_part_filter_options(
    *,
    base_queryset: QuerySet[SparePartRequest],
    user: AbstractBaseUser | AnonymousUser | None = None,
) -> dict[str, Any]:
    """Build filter dropdown options for active spare part requests."""
    del user
    return _build_spare_part_filter_options(
        base_queryset=base_queryset,
        allowed_statuses=ACTIVE_SPARE_PART_STATUSES,
        sort_labels=SPARE_PART_SORT_LABELS,
    )


def apply_maintenance_history_filters(
    *,
    queryset: QuerySet[MaintenanceRequest],
    q: str = '',
    status: str = '',
    department: str | int = '',
    engineer: str | int = '',
    priority: str = '',
    created_from: str | date | None = None,
    created_to: str | date | None = None,
) -> QuerySet[MaintenanceRequest]:
    """Filter maintenance history requests by explicit query parameters."""
    return _apply_common_maintenance_filters(
        queryset=queryset,
        allowed_statuses=FINAL_MAINTENANCE_STATUSES,
        q=q,
        status=status,
        department=department,
        engineer=engineer,
        priority=priority,
        created_from=created_from,
        created_to=created_to,
    )


def apply_maintenance_history_sorting(
    *,
    queryset: QuerySet[MaintenanceRequest],
    sort: str = 'newest',
) -> QuerySet[MaintenanceRequest]:
    """Sort maintenance history requests according to the given sort key."""
    return _apply_maintenance_priority_sorting(
        queryset=queryset,
        sort=sort,
        sort_options=MAINTENANCE_HISTORY_SORT_OPTIONS,
    )


def get_maintenance_history_filter_options(
    *,
    base_queryset: QuerySet[MaintenanceRequest],
) -> dict[str, Any]:
    """Build filter dropdown options for maintenance request history."""
    return _build_maintenance_filter_options(
        base_queryset=base_queryset,
        allowed_statuses=FINAL_MAINTENANCE_STATUSES,
        sort_labels=MAINTENANCE_HISTORY_SORT_LABELS,
    )


def apply_spare_part_history_filters(
    *,
    queryset: QuerySet[SparePartRequest],
    q: str = '',
    status: str = '',
    order_kind: str = '',
    department: str | int = '',
    engineer: str | int = '',
    created_from: str | date | None = None,
    created_to: str | date | None = None,
) -> QuerySet[SparePartRequest]:
    """Filter spare part history requests by explicit query parameters."""
    return _apply_common_spare_part_filters(
        queryset=queryset,
        allowed_statuses=FINAL_SPARE_PART_STATUSES,
        include_maintenance_description=True,
        q=q,
        status=status,
        order_kind=order_kind,
        department=department,
        engineer=engineer,
        created_from=created_from,
        created_to=created_to,
    )


def apply_spare_part_history_sorting(
    *,
    queryset: QuerySet[SparePartRequest],
    sort: str = 'newest',
) -> QuerySet[SparePartRequest]:
    """Sort spare part history requests according to the given sort key."""
    return queryset.order_by(SPARE_PART_HISTORY_SORT_OPTIONS.get(sort or 'newest', '-created_at'))


def get_spare_part_history_filter_options(
    *,
    base_queryset: QuerySet[SparePartRequest],
) -> dict[str, Any]:
    """Build filter dropdown options for spare part request history."""
    return _build_spare_part_filter_options(
        base_queryset=base_queryset,
        allowed_statuses=FINAL_SPARE_PART_STATUSES,
        sort_labels=SPARE_PART_HISTORY_SORT_LABELS,
    )


# ---------------------------------------------------------------------------
# Notification read queries & redirect resolution
# ---------------------------------------------------------------------------


def user_notifications_queryset(
    *,
    user: AbstractBaseUser | AnonymousUser,
    status: str = 'all',
) -> tuple[QuerySet[Notification], str]:
    """Return (notifications_queryset, normalized_status_filter) for a user."""
    if not user or not user.is_authenticated:
        return Notification.objects.none(), 'all'
    queryset = Notification.objects.filter(recipient=user).select_related(
        'related_maintenance_request',
        'related_spare_part_request',
        'related_complete_report',
    )
    if status == 'unread':
        return queryset.filter(is_read=False), 'unread'
    if status == 'read':
        return queryset.filter(is_read=True), 'read'
    return queryset, 'all'


def unread_notifications_queryset(
    *,
    user: AbstractBaseUser | AnonymousUser,
) -> QuerySet[Notification]:
    """Return unread Notification queryset ordered newest-first for the user."""
    if not user or not user.is_authenticated:
        return Notification.objects.none()
    return (
        Notification.objects.filter(recipient=user, is_read=False)
        .select_related(
            'related_maintenance_request',
            'related_spare_part_request',
            'related_complete_report',
        )
        .order_by('-created_at')
    )


def unread_notifications_count(*, user: AbstractBaseUser | AnonymousUser) -> int:
    """Return total unread notifications count for the user."""
    return unread_notifications_queryset(user=user).count()


def latest_unread_notifications(
    *,
    user: AbstractBaseUser | AnonymousUser,
    limit: int = 5,
) -> QuerySet[Notification]:
    """Return the latest unread notifications slice for the user."""
    return unread_notifications_queryset(user=user)[:limit]


def get_user_notification_or_404(
    *,
    user: AbstractBaseUser | AnonymousUser,
    pk: int,
) -> Notification:
    """Return a notification owned by user or raise Http404."""
    return get_object_or_404(Notification, pk=pk, recipient=user)


def resolve_notification_redirect_url(
    *,
    user: AbstractBaseUser | AnonymousUser,
    notification: Notification,
    allowed_hosts: set[str] | frozenset[str] | None = None,
) -> str:
    """Validate notification target permissions and return a safe redirect URL."""
    if (
        notification.related_maintenance_request
        and not user_can_view_maintenance_request(
            user=user,
            maintenance_request=notification.related_maintenance_request,
        )
    ):
        raise PermissionDenied("ليس لديك صلاحية الوصول إلى طلب الصيانة المرتبط بهذا الإشعار.")
    if (
        notification.related_spare_part_request
        and not user_can_view_spare_part_request(
            user=user,
            spare_part_request=notification.related_spare_part_request,
        )
    ):
        raise PermissionDenied("ليس لديك صلاحية الوصول إلى طلب قطع الغيار المرتبط بهذا الإشعار.")
    if (
        notification.related_complete_report
        and not user_can_view_complete_report(
            user=user,
            complete_report=notification.related_complete_report,
        )
    ):
        raise PermissionDenied("ليس لديك صلاحية الوصول إلى تقرير الإنجاز المرتبط بهذا الإشعار.")
    if notification.url and url_has_allowed_host_and_scheme(
        notification.url,
        allowed_hosts=allowed_hosts or set(),
    ):
        return notification.url
    return reverse('notifications_list')


def get_sidebar_counts(*, user: AbstractBaseUser | AnonymousUser | None) -> dict[str, Any]:
    """Return cached sidebar badge counts and latest unread notifications for context processors."""
    if not user or not user.is_authenticated:
        return {
            'maintenance_action_required_count': 0,
            'spare_part_action_required_count': 0,
            'unread_notifications_count': 0,
            'latest_unread_notifications': [],
            'can_manage_system_setup': False,
        }

    user_version_key = _sidebar_user_version_key(user.pk)
    versions = cache.get_many([SIDEBAR_COUNTS_GLOBAL_VERSION_KEY, user_version_key])
    global_version = versions.get(SIDEBAR_COUNTS_GLOBAL_VERSION_KEY)
    if global_version is None:
        cache.add(SIDEBAR_COUNTS_GLOBAL_VERSION_KEY, 1, timeout=None)
        global_version = cache.get(SIDEBAR_COUNTS_GLOBAL_VERSION_KEY) or 1
    user_version = versions.get(user_version_key)
    if user_version is None:
        cache.add(user_version_key, 1, timeout=None)
        user_version = cache.get(user_version_key) or 1

    cache_key = f'maintenance:sidebar_counts:u{user.pk}:g{global_version}:uv{user_version}'
    cached_payload = cache.get(cache_key)
    if cached_payload is not None:
        return cached_payload

    notifications = (
        Notification.objects.filter(recipient=user, is_read=False)
        .only('id', 'title', 'created_at')
        .order_by('-created_at')
    )
    latest_batch = list(notifications[:6])
    if len(latest_batch) > 5:
        unread_count = notifications.count()
        latest_notifications = latest_batch[:5]
    else:
        unread_count = len(latest_batch)
        latest_notifications = latest_batch

    lookup_context = _ApprovalLookupContext(user=user)
    payload = {
        'maintenance_action_required_count': get_pending_maintenance_actions_count(
            user=user,
            lookup_context=lookup_context,
        ),
        'spare_part_action_required_count': get_pending_spare_part_actions_count(
            user=user,
            lookup_context=lookup_context,
        ),
        'unread_notifications_count': unread_count,
        'latest_unread_notifications': latest_notifications,
        'can_manage_system_setup': bool(getattr(lookup_context.permissions, 'can_manage_system_setup', False)),
    }
    cache.set(cache_key, payload, SIDEBAR_COUNTS_CACHE_TTL)
    return payload


# ---------------------------------------------------------------------------
# List & detail read context builders
# ---------------------------------------------------------------------------


def build_maintenance_list_items(
    *,
    objects: Iterable[MaintenanceRequest],
    user: AbstractBaseUser | AnonymousUser,
) -> tuple[list[MaintenanceRequest], bool]:
    """Attach card summary, approval options, and action flags to maintenance list items."""
    items = list(objects)
    if not items:
        return [], False

    lookup_context = _ApprovalLookupContext(user=user)
    permissions = lookup_context.permissions
    profile = lookup_context.profile
    employee_cache = lookup_context.employee_cache
    show_spare_part_reject_modals = False

    for maintenance_request in items:
        latest_report = latest_related(obj=maintenance_request, related_name='completed_report')
        latest_spare_part = latest_related(obj=maintenance_request, related_name='spare_parts')
        maintenance_request.latest_report = latest_report
        maintenance_request.latest_spare_part = latest_spare_part
        if latest_spare_part:
            _attach_approval_progress(
                obj=latest_spare_part,
                workflow_type=get_spare_part_workflow_type(spare_part_request=latest_spare_part),
                lookup_context=lookup_context,
            )
        if latest_report:
            _attach_approval_progress(
                obj=latest_report,
                workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT,
                lookup_context=lookup_context,
            )
        spare_part_summary = (
            build_spare_part_card_summary(
                spare_request=latest_spare_part,
                employee_cache=employee_cache,
                lookup_context=lookup_context,
            )
            if latest_spare_part
            else None
        )
        report_summary = (
            build_report_card_summary(
                report=latest_report,
                employee_cache=employee_cache,
                lookup_context=lookup_context,
            )
            if latest_report
            else None
        )
        active_workflow_summary = select_active_card_workflow(
            spare_part_summary=spare_part_summary,
            report_summary=report_summary,
        )
        maintenance_request.spare_part_summary = spare_part_summary
        maintenance_request.achievement_report_summary = report_summary
        maintenance_request.active_workflow_type = active_workflow_summary['workflow_type'] if active_workflow_summary else ''
        maintenance_request.current_approval_level = active_workflow_summary['current_level'] if active_workflow_summary else None
        maintenance_request.current_required_job_title = active_workflow_summary['current_required_job_title'] if active_workflow_summary else ''
        maintenance_request.current_required_employees = active_workflow_summary['current_required_employees'] if active_workflow_summary else []
        maintenance_request.approval_progress_current = active_workflow_summary['progress_current'] if active_workflow_summary else 0
        maintenance_request.approval_progress_total = active_workflow_summary['progress_total'] if active_workflow_summary else 0
        maintenance_request.latest_action_summary = build_card_latest_action(
            spare_request=latest_spare_part,
            report=latest_report,
        )
        maintenance_request.can_approve_spare_part_from_card = can_show_spare_part_approval_buttons(
            user=user,
            spare_request=latest_spare_part,
            lookup_context=lookup_context,
            maintenance_request=maintenance_request,
        )
        if latest_spare_part:
            spare_workflow_type = get_spare_part_workflow_type(spare_part_request=latest_spare_part)
            _spare_level, spare_authorization = get_approval_authorization(
                current_order=latest_spare_part.acceptance,
                permissions=permissions,
                workflow_type=spare_workflow_type,
                lookup_context=lookup_context,
            )
            maintenance_request.spare_part_approval_action_label = approval_action_label(
                authorization=spare_authorization,
                normal_label='اعتماد طلب القطع',
            )
            maintenance_request.spare_part_partial_reject_action_label = approval_action_label(
                authorization=spare_authorization,
                normal_label='قبول الطلب ورفض بعض القطع',
            )
            maintenance_request.spare_part_reject_action_label = approval_action_label(
                authorization=spare_authorization,
                normal_label='رفض كل القطع',
            )
            maintenance_request.spare_part_approval_actions = (
                build_approval_action_options(
                    user=user,
                    authorization=spare_authorization,
                    workflow_type=spare_workflow_type,
                    subject_number=latest_spare_part.pk,
                    action_url=reverse('spare_part_approve_from_card', kwargs={'pk': latest_spare_part.pk}),
                    employee_cache=employee_cache,
                )
                if maintenance_request.can_approve_spare_part_from_card
                else []
            )
        else:
            maintenance_request.spare_part_approval_action_label = 'اعتماد طلب القطع'
            maintenance_request.spare_part_partial_reject_action_label = 'قبول الطلب ورفض بعض القطع'
            maintenance_request.spare_part_reject_action_label = 'رفض كل القطع'
            maintenance_request.spare_part_approval_actions = []

        if maintenance_request.can_approve_spare_part_from_card:
            show_spare_part_reject_modals = True

        maintenance_request.is_assigned_to_current_user = bool(
            profile and maintenance_request.assigned_technician_id == profile.pk
        )
        maintenance_request.can_create_spare_part = (
            maintenance_request.is_assigned_to_current_user
            and permissions.can_add_spare_parts
            and maintenance_request.status == 'accept_assignment_start_progress'
        )
        maintenance_request.can_create_complete_report = (
            maintenance_request.is_assigned_to_current_user
            and permissions.can_add_achievement_report
            and maintenance_request.status in (
                'accept_assignment_start_progress',
                'obtained_parts',
                'completed_report_rejected',
            )
        )
        maintenance_request.can_edit_rejected_spare_part = bool(
            maintenance_request.is_assigned_to_current_user
            and permissions.can_edit_delete_pending_parts
            and maintenance_request.status == 'spare_parts_rejected'
            and latest_spare_part
            and latest_spare_part.status == 'rejected'
        )
        maintenance_request.can_approve_report = bool(
            latest_report
            and can_show_complete_report_approval_buttons(
                user=user,
                report=latest_report,
                lookup_context=lookup_context,
                maintenance_request=maintenance_request,
            )
        )
        if latest_report:
            _report_level, report_authorization = get_approval_authorization(
                current_order=latest_report.acceptance,
                permissions=permissions,
                workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT,
                lookup_context=lookup_context,
            )
            maintenance_request.report_approval_action_label = approval_action_label(
                authorization=report_authorization,
                normal_label='تعميد التقرير',
            )
            maintenance_request.report_approval_actions = (
                build_approval_action_options(
                    user=user,
                    authorization=report_authorization,
                    workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT,
                    subject_number=latest_report.pk,
                    action_url=reverse(
                        'maintenance_complete_report_acceptance',
                        kwargs={'pk': maintenance_request.pk},
                    ),
                    extra_action='approve_report',
                    employee_cache=employee_cache,
                )
                if maintenance_request.can_approve_report
                else []
            )
        else:
            maintenance_request.report_approval_action_label = 'تعميد التقرير'
            maintenance_request.report_approval_actions = []

    return items, show_spare_part_reject_modals


def build_maintenance_detail_context(
    *,
    maintenance_request: MaintenanceRequest,
    user: AbstractBaseUser | AnonymousUser,
) -> dict[str, Any]:
    """Build read-only context dictionary for maintenance request detail view."""
    permissions = get_permissions(user=user)
    latest_report = latest_related(obj=maintenance_request, related_name='completed_report')
    spare_part_requests = list(maintenance_request.spare_parts.all())
    employee_cache: dict[int, list[str]] = {}

    for spare_request in spare_part_requests:
        workflow_type = get_spare_part_workflow_type(spare_part_request=spare_request)
        _attach_approval_progress(obj=spare_request, workflow_type=workflow_type)
        spare_request.can_approve = can_show_spare_part_approval_buttons(user=user, spare_request=spare_request)
        spare_request.can_reject = can_show_spare_part_reject_button(user=user, spare_request=spare_request)
        spare_request.can_resubmit = can_show_spare_part_resubmit_button(user=user, spare_request=spare_request)
        spare_request.can_mark_available = can_show_purchase_available_button(user=user, spare_request=spare_request)
        spare_request.can_issue = can_show_issue_from_store_button(user=user, spare_request=spare_request)
        spare_request.can_confirm = can_show_confirm_issuance_button(user=user, spare_request=spare_request)
        _spare_level, spare_authorization = get_approval_authorization(
            current_order=spare_request.acceptance,
            permissions=permissions,
            workflow_type=workflow_type,
        )
        spare_request.approval_action_label = approval_action_label(
            authorization=spare_authorization,
            normal_label='اعتماد',
        )
        spare_request.reject_action_label = approval_action_label(
            authorization=spare_authorization,
            normal_label='رفض',
        )
        spare_request.partial_reject_action_label = approval_action_label(
            authorization=spare_authorization,
            normal_label='قبول الطلب ورفض بعض القطع',
        )
        spare_request.approval_actions = (
            build_approval_action_options(
                user=user,
                authorization=spare_authorization,
                workflow_type=workflow_type,
                subject_number=spare_request.pk,
                action_url=reverse('spare_part_approve_from_detail', kwargs={'pk': spare_request.pk}),
                employee_cache=employee_cache,
            )
            if spare_request.can_approve
            else []
        )

    if latest_report:
        _attach_approval_progress(obj=latest_report, workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT)
        latest_report.can_approve = can_show_complete_report_approval_buttons(user=user, report=latest_report)
        latest_report.can_reject = can_show_complete_report_reject_button(user=user, report=latest_report)
        latest_report.can_resubmit = can_show_complete_report_resubmit_button(user=user, report=latest_report)
        _report_level, report_authorization = get_approval_authorization(
            current_order=latest_report.acceptance,
            permissions=permissions,
            workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT,
        )
        latest_report.approval_action_label = approval_action_label(
            authorization=report_authorization,
            normal_label='اعتماد التقرير',
        )
        latest_report.reject_action_label = approval_action_label(
            authorization=report_authorization,
            normal_label='رفض التقرير',
        )
        latest_report.approval_actions = (
            build_approval_action_options(
                user=user,
                authorization=report_authorization,
                workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT,
                subject_number=latest_report.pk,
                action_url=reverse('complete_report_approve_from_detail', kwargs={'pk': latest_report.pk}),
                employee_cache=employee_cache,
            )
            if latest_report.can_approve
            else []
        )

    context: dict[str, Any] = {
        'latest_report': latest_report,
        'complete_report': latest_report,
        'spare_part_requests': spare_part_requests,
        'approval_tracking_sections': build_maintenance_approval_tracking_sections(
            maintenance_request=maintenance_request,
            spare_part_requests=spare_part_requests,
            latest_report=latest_report,
        ),
        'permissions': permissions,
        'actions': {
            'can_accept_maintenance': can_show_maintenance_accept_button(user=user, maintenance_request=maintenance_request),
            'can_reject_maintenance': can_show_maintenance_reject_button(user=user, maintenance_request=maintenance_request),
            'can_accept_assignment': can_show_assignment_accept_button(user=user, maintenance_request=maintenance_request),
            'can_reject_assignment': can_show_assignment_reject_button(user=user, maintenance_request=maintenance_request),
            'can_reassign_engineer': can_show_reassign_engineer_button(user=user, maintenance_request=maintenance_request),
            'can_create_spare_part': can_show_create_spare_part_button(user=user, maintenance_request=maintenance_request),
            'can_create_report': can_show_create_complete_report_button(user=user, maintenance_request=maintenance_request),
        },
    }
    if permissions.can_approve_maintenance:
        context['engineers'] = get_assignable_engineers()
    return context


def build_spare_part_list_items(
    *,
    objects: Iterable[SparePartRequest],
    user: AbstractBaseUser | AnonymousUser,
) -> list[SparePartRequest]:
    """Attach approval progress, action labels, and flags to spare part list items."""
    items = list(objects)
    if not items:
        return []

    lookup_context = _ApprovalLookupContext(user=user)
    permissions = lookup_context.permissions
    profile = lookup_context.profile
    employee_cache = lookup_context.employee_cache

    for part_request in items:
        workflow_type = get_spare_part_workflow_type(spare_part_request=part_request)
        next_level = lookup_context.get_next_level(workflow_type, part_request.acceptance)
        approval_authorization = resolve_approval_level_authorization(
            permissions=permissions,
            approval_level=next_level,
            lookup_context=lookup_context,
        )
        total_orders = lookup_context.get_max_order(workflow_type)
        part_request.approval_total = total_orders
        part_request.approval_percent = approval_progress_percent(
            current_order=part_request.acceptance,
            workflow_type=workflow_type,
            max_order=total_orders,
        )
        part_request.next_approval_title = (
            "مكتمل التعميد"
            if next_level is None
            else next_level.job_title.title_name
        )
        part_request.accept_all_action_label = approval_action_label(
            authorization=approval_authorization,
            normal_label='قبول الطلب بجميع القطع',
        )
        part_request.partial_reject_action_label = approval_action_label(
            authorization=approval_authorization,
            normal_label='قبول الطلب ورفض بعض القطع',
        )
        part_request.reject_action_label = approval_action_label(
            authorization=approval_authorization,
            normal_label='رفض كل القطع',
        )
        approval_settings = get_spare_part_approval_settings(
            spare_part_request=part_request,
            permissions=permissions,
        )
        can_approve_by_role = (
            part_request.status == SPARE_PART_WAITING_STATUS
            and getattr(permissions, approval_settings['permission_name'], False)
            and next_level is not None
            and approval_authorization['allowed']
        )
        already_approved = (
            has_user_approval(obj=part_request, user=user, approval_level=next_level)
            if can_approve_by_role
            else False
        )
        part_request.can_take_approval_action = bool(can_approve_by_role and not already_approved)
        part_request.approval_actions = (
            build_approval_action_options(
                user=user,
                authorization=approval_authorization,
                workflow_type=workflow_type,
                subject_number=part_request.pk,
                action_url=reverse('spare_part_acceptance', kwargs={'pk': part_request.pk}),
                employee_cache=employee_cache,
            )
            if part_request.can_take_approval_action
            else []
        )
        part_request.can_mark_parts_available = bool(
            permissions.can_register_spare_part_available
            and part_request.status == 'waiting_purchase_accepted_parts'
        )
        part_request.can_issue_from_store_action = bool(
            permissions.can_issue_from_store
            and part_request.status in (
                'bought_available_parts',
                'issue_available_parts_issued_waiting_confirmation',
            )
        )
        part_request.can_confirm_issuance_action = bool(
            permissions.can_confirm_issuance
            and profile
            and part_request.engineer_id == profile.pk
            and part_request.status == 'avaliable_parts_issued_waiting_confirmation'
        )
    return items


def build_spare_part_history_items(
    *,
    objects: Iterable[SparePartRequest],
) -> list[SparePartRequest]:
    """Attach workflow approval_total to spare part history items."""
    items = list(objects)
    if not items:
        return []
    lookup_context = _ApprovalLookupContext()
    for part_request in items:
        part_request.approval_total = lookup_context.get_max_order(
            get_spare_part_workflow_type(spare_part_request=part_request),
        )
    return items


def build_spare_part_detail_context(
    *,
    part_request: SparePartRequest,
    user: AbstractBaseUser | AnonymousUser,
) -> dict[str, Any]:
    """Build read-only context dictionary for spare part request detail view."""
    permissions = get_permissions(user=user)
    workflow_type = get_spare_part_workflow_type(spare_part_request=part_request)
    next_level = get_next_approval_level(
        workflow_type=workflow_type,
        current_order=part_request.acceptance,
    )
    _approval_level, approval_authorization = get_approval_authorization(
        current_order=part_request.acceptance,
        permissions=permissions,
        workflow_type=workflow_type,
    )
    part_request.approval_total = get_workflow_max_order(workflow_type=workflow_type)
    part_request.approval_percent = approval_progress_percent(
        current_order=part_request.acceptance,
        workflow_type=workflow_type,
    )
    part_request.can_take_approval_action = (
        can_user_approve_spare_part_request(spare_part_request=part_request, permissions=permissions)
        and not has_user_approval(obj=part_request, user=user, approval_level=next_level)
    )
    part_request.approval_actions = (
        build_approval_action_options(
            user=user,
            authorization=approval_authorization,
            workflow_type=workflow_type,
            subject_number=part_request.pk,
            action_url=reverse('spare_part_acceptance', kwargs={'pk': part_request.pk}),
        )
        if part_request.can_take_approval_action
        else []
    )
    return {
        'approval_levels': get_approval_levels_for_workflow(workflow_type=workflow_type),
        'approval_tracking_section': build_approval_tracking_section(
            workflow_type=workflow_type,
            subject=part_request,
            subject_label=f"طلب قطع الغيار #{part_request.pk}",
            current_order=part_request.acceptance,
            is_waiting_for_approval=part_request.status == SPARE_PART_WAITING_STATUS,
        ),
        'next_approval_level': next_level,
        'permissions': permissions,
    }


# ---------------------------------------------------------------------------
# Dashboard read aggregations & dashboard_services wrappers
# ---------------------------------------------------------------------------


def _parse_dashboard_date(value: str | date | None) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return datetime.strptime(str(value).strip(), '%Y-%m-%d').date()
    except ValueError:
        return None


def get_dashboard_date_range(
    *,
    period: str = 'last_30_days',
    from_date: str | date | None = None,
    to_date: str | date | None = None,
) -> dict[str, Any]:
    """Compute normalized dashboard date range boundaries and grouping granularity."""
    now = timezone.localtime(timezone.now())
    today = now.date()
    selected_period = period or 'last_30_days'

    if selected_period == 'today':
        start_date = today
        end_date = today
    elif selected_period == 'last_7_days':
        start_date = today - timedelta(days=6)
        end_date = today
    elif selected_period == 'last_90_days':
        start_date = today - timedelta(days=89)
        end_date = today
    elif selected_period == 'this_year':
        start_date = today.replace(month=1, day=1)
        end_date = today
    elif selected_period == 'custom':
        start_date = _parse_dashboard_date(from_date) or today - timedelta(days=29)
        end_date = _parse_dashboard_date(to_date) or today
        if start_date > end_date:
            start_date, end_date = end_date, start_date
    else:
        selected_period = 'last_30_days'
        start_date = today - timedelta(days=29)
        end_date = today

    start_dt = timezone.make_aware(datetime.combine(start_date, datetime.min.time()))
    end_dt = timezone.make_aware(datetime.combine(end_date, datetime.max.time()))
    days_count = (end_date - start_date).days + 1
    if days_count <= 31:
        group_by = 'day'
    elif days_count <= 120:
        group_by = 'week'
    else:
        group_by = 'month'

    return {
        'period': selected_period,
        'start_date': start_date,
        'end_date': end_date,
        'start_dt': start_dt,
        'end_dt': end_dt,
        'group_by': group_by,
    }


def get_dashboard_querysets(*, user: AbstractBaseUser | AnonymousUser) -> dict[str, QuerySet[Any]]:
    """Return user-scoped maintenance, spare part, and report querysets for the dashboard."""
    return _dashboard_get_querysets(user)


def dashboard_has_visible_data(*, querysets: dict[str, QuerySet[Any]]) -> bool:
    """Return whether any dashboard queryset contains visible records."""
    return _dashboard_has_visible_data(querysets)


def get_maintenance_kpis(
    *,
    start_dt: datetime,
    end_dt: datetime,
    querysets: dict[str, QuerySet[Any]],
) -> dict[str, Any]:
    """Return maintenance KPI aggregates for the specified period."""
    return _dashboard_get_maintenance_kpis(start_dt, end_dt, querysets)


def get_maintenance_charts_data(
    *,
    start_dt: datetime,
    end_dt: datetime,
    group_by: str,
    querysets: dict[str, QuerySet[Any]],
) -> dict[str, Any]:
    """Return timeline, status, department, and latest active maintenance chart data."""
    return _dashboard_get_maintenance_charts_data(start_dt, end_dt, group_by, querysets)


def get_engineer_performance_data(
    *,
    start_dt: datetime,
    end_dt: datetime,
    querysets: dict[str, QuerySet[Any]],
) -> dict[str, Any]:
    """Return engineer workload and completion metrics for the specified period."""
    return _dashboard_get_engineer_performance_data(start_dt, end_dt, querysets)


def get_spare_part_analytics(
    *,
    start_dt: datetime,
    end_dt: datetime,
    querysets: dict[str, QuerySet[Any]],
) -> dict[str, Any]:
    """Return spare part status, kind, top parts, and active items analytics."""
    return _dashboard_get_spare_part_analytics(start_dt, end_dt, querysets)


def get_complete_report_analytics(
    *,
    start_dt: datetime,
    end_dt: datetime,
    querysets: dict[str, QuerySet[Any]],
) -> dict[str, Any]:
    """Return completion report status, average acceptance duration, and awaiting list."""
    return _dashboard_get_complete_report_analytics(start_dt, end_dt, querysets)


def get_approval_analytics(
    *,
    start_dt: datetime,
    end_dt: datetime,
    querysets: dict[str, QuerySet[Any]],
) -> dict[str, Any]:
    """Return approval decision metrics and top approvers data."""
    return _dashboard_get_approval_analytics(start_dt, end_dt, querysets)


def get_executive_analytics(
    *,
    start_dt: datetime,
    end_dt: datetime,
    querysets: dict[str, QuerySet[Any]],
) -> dict[str, Any]:
    """Return executive summary rate, average lifecycle, and delayed aging table."""
    return _dashboard_get_executive_analytics(start_dt, end_dt, querysets)


def get_latest_activity_data(
    *,
    start_dt: datetime,
    end_dt: datetime,
    querysets: dict[str, QuerySet[Any]],
) -> list[dict[str, Any]]:
    """Return latest 10 combined activity entries across maintenance, spare parts, and approvals."""
    return _dashboard_get_latest_activity_data(start_dt, end_dt, querysets)


def build_maintenance_dashboard_context(
    *,
    user: AbstractBaseUser | AnonymousUser,
    period: str = 'last_30_days',
    from_date: str | date | None = None,
    to_date: str | date | None = None,
) -> dict[str, Any]:
    """Build complete dashboard analytics context dictionary for the given user and period."""
    date_range = get_dashboard_date_range(
        period=period,
        from_date=from_date,
        to_date=to_date,
    )
    global_version = cache.get(DASHBOARD_GLOBAL_VERSION_KEY)
    if global_version is None:
        cache.add(DASHBOARD_GLOBAL_VERSION_KEY, 1, timeout=None)
        global_version = cache.get(DASHBOARD_GLOBAL_VERSION_KEY) or 1
    user_scope = f'u{user.pk}' if user and user.is_authenticated else 'anon'
    cache_key = (
        f'maintenance:dashboard:{user_scope}:'
        f'{date_range["period"]}:{date_range["start_date"].isoformat()}:'
        f'{date_range["end_date"].isoformat()}:v{global_version}'
    )
    cached_context = cache.get(cache_key)
    if cached_context is not None:
        return cached_context

    start_dt = date_range['start_dt']
    end_dt = date_range['end_dt']
    dashboard_querysets = get_dashboard_querysets(user=user)
    context = {
        'date_range': date_range,
        'dashboard_has_data': dashboard_has_visible_data(querysets=dashboard_querysets),
        'kpis': get_maintenance_kpis(
            start_dt=start_dt,
            end_dt=end_dt,
            querysets=dashboard_querysets,
        ),
        'maintenance_analytics': get_maintenance_charts_data(
            start_dt=start_dt,
            end_dt=end_dt,
            group_by=date_range['group_by'],
            querysets=dashboard_querysets,
        ),
        'engineer_performance': get_engineer_performance_data(
            start_dt=start_dt,
            end_dt=end_dt,
            querysets=dashboard_querysets,
        ),
        'spare_part_analytics': get_spare_part_analytics(
            start_dt=start_dt,
            end_dt=end_dt,
            querysets=dashboard_querysets,
        ),
        'report_analytics': get_complete_report_analytics(
            start_dt=start_dt,
            end_dt=end_dt,
            querysets=dashboard_querysets,
        ),
        'approval_analytics': get_approval_analytics(
            start_dt=start_dt,
            end_dt=end_dt,
            querysets=dashboard_querysets,
        ),
        'executive_analytics': get_executive_analytics(
            start_dt=start_dt,
            end_dt=end_dt,
            querysets=dashboard_querysets,
        ),
        'latest_activities': get_latest_activity_data(
            start_dt=start_dt,
            end_dt=end_dt,
            querysets=dashboard_querysets,
        ),
    }
    cache.set(cache_key, context, DASHBOARD_CONTEXT_CACHE_TTL)
    return context


__all__ = [
    'ACTIVE_MAINTENANCE_STATUSES',
    'ACTIVE_SPARE_PART_STATUSES',
    'APPROVAL_CONFIRMATION_WORKFLOW_LABELS',
    'APPROVAL_MODE_DELEGATED',
    'APPROVAL_MODE_NORMAL',
    'APPROVAL_PROGRESS_LABELS',
    'APPROVAL_TRACKING_LABELS',
    'FINAL_MAINTENANCE_STATUSES',
    'FINAL_SPARE_PART_STATUSES',
    'MAINTENANCE_HISTORY_SORT_LABELS',
    'MAINTENANCE_HISTORY_SORT_OPTIONS',
    'MAINTENANCE_REPORT_WAITING_STATUS',
    'MAINTENANCE_SORT_LABELS',
    'MAINTENANCE_SORT_OPTIONS',
    'REPORT_WAITING_STATUS',
    'SPARE_PART_APPROVAL_WORKFLOWS',
    'SPARE_PART_HISTORY_SORT_LABELS',
    'SPARE_PART_HISTORY_SORT_OPTIONS',
    'SPARE_PART_SORT_LABELS',
    'SPARE_PART_SORT_OPTIONS',
    'SPARE_PART_WAITING_STATUS',
    'VALID_APPROVAL_MODES',
    'active_maintenance_queryset',
    'active_spare_part_queryset',
    'apply_maintenance_filters',
    'apply_maintenance_history_filters',
    'apply_maintenance_history_sorting',
    'apply_maintenance_sorting',
    'apply_spare_part_filters',
    'apply_spare_part_history_filters',
    'apply_spare_part_history_sorting',
    'apply_spare_part_sorting',
    'approval_action_label',
    'approval_history_mode_label',
    'approval_progress_percent',
    'approval_record_metadata',
    'approval_tracking_status_for_level',
    'build_approval_action_options',
    'build_approval_tracking_section',
    'build_card_approval_summary',
    'build_card_latest_action',
    'build_maintenance_approval_tracking_sections',
    'build_maintenance_dashboard_context',
    'build_maintenance_detail_context',
    'build_maintenance_list_items',
    'build_report_card_summary',
    'build_spare_part_card_summary',
    'build_spare_part_detail_context',
    'build_spare_part_history_items',
    'build_spare_part_list_items',
    'can_approve_level',
    'can_approve_order',
    'can_show_assignment_accept_button',
    'can_show_assignment_reject_button',
    'can_show_complete_report_approval_buttons',
    'can_show_complete_report_reject_button',
    'can_show_complete_report_resubmit_button',
    'can_show_confirm_issuance_button',
    'can_show_create_complete_report_button',
    'can_show_create_spare_part_button',
    'can_show_issue_from_store_button',
    'can_show_maintenance_accept_button',
    'can_show_maintenance_reject_button',
    'can_show_purchase_available_button',
    'can_show_reassign_engineer_button',
    'can_show_spare_part_approval_buttons',
    'can_show_spare_part_reject_button',
    'can_show_spare_part_resubmit_button',
    'can_user_approve_complete_report',
    'can_user_approve_spare_part_request',
    'compact_employee_names',
    'complete_report_queryset',
    'dashboard_has_visible_data',
    'final_maintenance_queryset',
    'final_spare_part_queryset',
    'get_active_maintenance_requests',
    'get_active_spare_part_requests',
    'get_approval_analytics',
    'get_approval_authorization',
    'get_approval_levels_for_workflow',
    'get_approver_profile',
    'get_assignable_engineers',
    'get_complete_report_analytics',
    'get_dashboard_date_range',
    'get_dashboard_querysets',
    'get_engineer_performance_data',
    'get_executive_analytics',
    'get_final_maintenance_requests',
    'get_final_spare_part_requests',
    'get_job_title_employee_names',
    'get_latest_activity_data',
    'get_maintenance_charts_data',
    'get_maintenance_filter_options',
    'get_maintenance_history_filter_options',
    'get_maintenance_kpis',
    'get_next_approval_level',
    'get_pending_maintenance_actions_count',
    'get_pending_spare_part_actions_count',
    'get_permissions',
    'get_profile',
    'get_sidebar_counts',
    'get_spare_part_analytics',
    'get_spare_part_approval_settings',
    'get_spare_part_filter_options',
    'get_spare_part_history_filter_options',
    'get_spare_part_workflow_type',
    'get_user_actionable_maintenance_requests',
    'get_user_actionable_spare_part_requests',
    'get_user_notification_or_404',
    'get_visible_complete_report_or_404',
    'get_visible_complete_reports',
    'get_visible_maintenance_request_or_404',
    'get_visible_maintenance_requests',
    'get_visible_spare_part_request_or_404',
    'get_visible_spare_part_requests',
    'get_workflow_max_order',
    'has_user_approval',
    'invalidate_dashboard_cache',
    'invalidate_sidebar_counts',
    'is_workflow_complete',
    'latest_approval',
    'latest_related',
    'latest_unread_notifications',
    'maintenance_queryset',
    'normalize_requested_approval_mode',
    'resolve_approval_level_authorization',
    'resolve_notification_redirect_url',
    'select_active_card_workflow',
    'spare_part_approval_titles',
    'spare_part_request_queryset',
    'unread_notifications_count',
    'unread_notifications_queryset',
    'user_can_modify_complete_report',
    'user_can_modify_maintenance_request',
    'user_can_modify_spare_part_request',
    'user_can_take_maintenance_action',
    'user_can_take_spare_part_action',
    'user_can_view_complete_report',
    'user_can_view_dashboard',
    'user_can_view_department',
    'user_can_view_maintenance_request',
    'user_can_view_spare_part_request',
    'user_has_all_departments_access',
    'user_notifications_queryset',
    'visible_complete_reports',
    'visible_maintenance_requests',
    'visible_spare_part_requests',
]
