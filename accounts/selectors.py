from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser, AnonymousUser, User
from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef, Prefetch, Q, QuerySet
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date

from hospital_units.models import Building, Department, Floor
from maintenance.access import (
    complete_report_access_filter,
    maintenance_access_filter,
    spare_part_access_filter,
)
from maintenance.models import (
    CompleteReportApproval,
    MaintenanceRequest,
    Notification,
    SparePartApproval,
    SparePartRequest,
    SpareParts,
    complete_report as CompleteReport,
)

from .backup_service import BackupFile, get_backup_path, list_backups
from .models import (
    ApprovalDelegation,
    ApprovalLevel,
    ApprovalWorkflow,
    AuditLog,
    JobTitle,
    JobTitlePermission,
    Profile,
    Specialty,
    SystemSettings,
    UserPermissionOverride,
)
from .permissions import (
    AUTH_PERMISSION_FIELD_MAP,
    SYSTEM_SETUP_PERMISSION,
    get_effective_permissions as _perm_get_effective_permissions,
    get_permission_field_metadata as _perm_get_permission_field_metadata,
    get_permission_field_names as _perm_get_permission_field_names,
    get_system_setup_admin_users as _perm_get_system_setup_admin_users,
    get_system_setup_permissions as _perm_get_system_setup_permissions,
    get_user_permission_override_sets as _perm_get_user_permission_override_sets,
    get_user_role_permissions as _perm_get_user_role_permissions,
    user_can_manage_backups as _perm_user_can_manage_backups,
    user_can_manage_system_setup as _perm_user_can_manage_system_setup,
    user_has_any_role_permission as _perm_user_has_any_role_permission,
    user_has_role_permission as _perm_user_has_role_permission,
    user_permission_is_denied as _perm_user_permission_is_denied,
    user_permission_override_matches as _perm_user_permission_override_matches,
)


APPROVAL_HIERARCHY_WORKFLOWS = (
    {
        'workflow_type': ApprovalWorkflow.PURCHASE,
        'title': 'تعميد طلب الشراء',
        'approve_field': 'can_approve_purchase_order',
        'order_field': 'purchase_approval_order',
        'spare_order_kind': 'purchase_requisition',
    },
    {
        'workflow_type': ApprovalWorkflow.STORE_ISSUE,
        'title': 'تعميد طلب الصرف من المخازن',
        'approve_field': 'can_approve_store_requisition',
        'order_field': 'store_approval_order',
        'spare_order_kind': 'store_requisition',
    },
    {
        'workflow_type': ApprovalWorkflow.ACHIEVEMENT_REPORT,
        'title': 'تعميد تقرير الإنجاز',
        'approve_field': 'can_approve_achievement_report',
        'order_field': 'achievement_approval_order',
    },
)

USER_APPROVAL_WORKFLOWS = (
    (ApprovalWorkflow.PURCHASE, 'مستويات تعميد الشراء'),
    (ApprovalWorkflow.STORE_ISSUE, 'مستويات تعميد الصرف من المخازن'),
    (ApprovalWorkflow.ACHIEVEMENT_REPORT, 'مستويات تعميد تقرير الإنجاز'),
)

JOB_TITLE_DETAIL_PERMISSION_GROUPS = (
    ('صلاحيات إدارة النظام', (
        'can_manage_system_setup',
        'can_manage_system_settings',
        'can_manage_user_permissions',
        'can_view_audit_logs',
        'can_view_audit_log',
        'can_manage_backups',
    )),
    ('صلاحيات إدارة الموظفين', (
        'can_view_employees',
        'can_add_employees',
        'can_edit_employees',
        'can_delete_employees',
    )),
    ('صلاحيات المسميات الوظيفية', (
        'can_view_job_titles',
        'can_add_job_titles',
        'can_edit_job_titles_permissions',
        'can_delete_job_titles',
    )),
    ('صلاحيات البنية التنظيمية', (
        'can_view_organization_structure',
        'can_manage_departments',
        'can_manage_buildings',
        'can_manage_floors',
        'can_manage_engineer_specialties',
    )),
    ('صلاحيات الصيانة', (
        'can_add_maintenance',
        'can_approve_maintenance',
        'can_edit_pending_maintenance',
        'can_view_all_departments',
        'can_view_dashboard',
    )),
    ('صلاحيات قطع الغيار', (
        'can_add_spare_parts',
        'can_edit_delete_pending_parts',
        'can_approve_store_requisition',
        'can_approve_purchase_order',
        'can_issue_from_store',
        'can_confirm_issuance',
    )),
    ('صلاحيات تقرير الإنجاز', (
        'can_add_achievement_report',
        'can_edit_delete_pending_report',
        'can_approve_achievement_report',
    )),
)

JOB_TITLE_DETAIL_APPROVAL_WORKFLOWS = (
    (ApprovalWorkflow.PURCHASE, 'مستوى تعميد الشراء'),
    (ApprovalWorkflow.STORE_ISSUE, 'مستوى تعميد الصرف من المخازن'),
    (ApprovalWorkflow.ACHIEVEMENT_REPORT, 'مستوى تعميد تقرير الإنجاز'),
)

GLOBAL_SEARCH_MIN_LENGTH = 2
GLOBAL_SEARCH_TOTAL_LIMIT = 10
GLOBAL_SEARCH_TYPE_LIMIT = 5


# ---------------------------------------------------------------------------
# Permission read wrappers
# ---------------------------------------------------------------------------


def get_permission_field_names() -> tuple[str, ...]:
    """Return tuple of all boolean permission field names on JobTitlePermission."""
    return _perm_get_permission_field_names()


def get_permission_field_metadata() -> list[dict[str, Any]]:
    """Return list of permission field metadata dictionaries ({name, label})."""
    return _perm_get_permission_field_metadata()


def get_user_role_permissions(
    *,
    user: AbstractBaseUser | AnonymousUser,
) -> JobTitlePermission | None:
    """Return the JobTitlePermission attached to the user's job title, or None."""
    return _perm_get_user_role_permissions(user)


def get_user_permission_override_sets(
    *,
    user: AbstractBaseUser | AnonymousUser,
) -> tuple[set[str], set[str]]:
    """Return (granted_permissions, denied_permissions) sets for the user."""
    return _perm_get_user_permission_override_sets(user)


def user_permission_is_denied(
    *,
    user: AbstractBaseUser | AnonymousUser,
    permission_name: str,
) -> bool:
    """Return whether a permission is explicitly denied for the user."""
    return _perm_user_permission_is_denied(user, permission_name)


def user_permission_override_matches(
    *,
    user: AbstractBaseUser | AnonymousUser,
    permission_name: str,
    action: str,
) -> bool:
    """Return whether a matching user permission override record exists."""
    return _perm_user_permission_override_matches(user, permission_name, action)


def get_effective_permissions(
    *,
    user: AbstractBaseUser | AnonymousUser,
) -> JobTitlePermission:
    """Return effective JobTitlePermission instance after applying auth perms and overrides."""
    return _perm_get_effective_permissions(user)


def user_can_manage_system_setup(*, user: AbstractBaseUser | AnonymousUser) -> bool:
    """Return whether the user can manage system setup."""
    return _perm_user_can_manage_system_setup(user)


def user_has_role_permission(
    *,
    user: AbstractBaseUser | AnonymousUser,
    role_field: str,
    auth_permission: str | None = None,
) -> bool:
    """Return whether the user holds the given role permission or fallback auth permission."""
    return _perm_user_has_role_permission(user, role_field, auth_permission=auth_permission)


def user_has_any_role_permission(
    *,
    user: AbstractBaseUser | AnonymousUser,
    role_fields: Iterable[str],
) -> bool:
    """Return whether the user holds any of the provided role permission fields."""
    return _perm_user_has_any_role_permission(user, *role_fields)


def get_system_setup_permissions() -> dict[str, str]:
    """Return system setup permission descriptor dictionary."""
    return _perm_get_system_setup_permissions()


def get_system_setup_admin_users(
    *,
    exclude_user: AbstractBaseUser | None = None,
    exclude_job_title: JobTitle | None = None,
) -> list[User]:
    """Return active users who effectively hold system setup management permission."""
    return _perm_get_system_setup_admin_users(
        exclude_user=exclude_user,
        exclude_job_title=exclude_job_title,
    )


def is_system_admin(*, user: AbstractBaseUser | AnonymousUser) -> bool:
    """Return whether the user is a system setup administrator."""
    return _perm_user_can_manage_system_setup(user)


def user_can_view_audit_log(*, user: AbstractBaseUser | AnonymousUser) -> bool:
    """Return whether the user can access the audit log."""
    return (
        _perm_user_has_role_permission(user, 'can_view_audit_logs', auth_permission='accounts.can_view_audit_log')
        or _perm_user_has_role_permission(user, 'can_view_audit_log', auth_permission='accounts.can_view_audit_log')
    )


def user_can_manage_permission_overrides(*, user: AbstractBaseUser | AnonymousUser) -> bool:
    """Return whether the user can manage per-user permission overrides."""
    return _perm_user_has_any_role_permission(
        user,
        'can_manage_user_permissions',
        'can_edit_employees',
    )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _parse_boolean_filter(value: bool | str | None) -> bool | None:
    if isinstance(value, bool):
        return value
    if value == '1':
        return True
    if value == '0':
        return False
    return None


def _parse_filter_date(value: date | str | None) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        return parse_date(cleaned)
    return None


def _local_day_start(day: date) -> datetime:
    naive = datetime.combine(day, time.min)
    if settings.USE_TZ:
        return timezone.make_aware(naive, timezone.get_current_timezone())
    return naive


def _employee_override_sets(*, employee: User) -> tuple[set[str], set[str]]:
    overrides = UserPermissionOverride.objects.filter(user=employee).values_list('permission_name', 'action')
    grants = {
        permission_name
        for permission_name, action in overrides
        if action == UserPermissionOverride.ACTION_GRANT
    }
    denies = {
        permission_name
        for permission_name, action in overrides
        if action == UserPermissionOverride.ACTION_DENY
    }
    return grants, denies


def _approval_level_permission_name(level: ApprovalLevel) -> str:
    return f"approval_level:{level.pk}"


def _approval_delegation_permission_name(level: ApprovalLevel) -> str:
    return f"approval_delegation:{level.pk}"


def _get_inherited_delegation_ids(*, job_title: JobTitle | None) -> set[int]:
    if not job_title:
        return set()
    return set(
        ApprovalDelegation.objects.filter(source_job_title=job_title)
        .values_list('approval_level_id', flat=True)
    )


def _get_workflow_approval_levels(*, workflow_type: str) -> list[ApprovalLevel]:
    return list(
        ApprovalLevel.objects.filter(workflow_type=workflow_type)
        .select_related('job_title')
        .order_by('order_number')
    )


# ---------------------------------------------------------------------------
# Employee, job title, specialty, and audit log queries
# ---------------------------------------------------------------------------


def get_job_permissions_map() -> dict[str, dict[str, bool]]:
    """Return mapping of job title ID strings to manager/engineer role flags."""
    job_permissions: dict[str, dict[str, bool]] = {}
    for job in JobTitle.objects.select_related('permissions').all():
        try:
            permissions = job.permissions
        except JobTitlePermission.DoesNotExist:
            permissions = None

        job_permissions[str(job.id)] = {
            'is_manager': bool(permissions and permissions.is_department_manager),
            'is_engineer': bool(permissions and permissions.is_engineer),
        }
    return job_permissions


def employee_queryset() -> QuerySet[User]:
    """Return base User queryset with related profile, role, specialty, department, and groups."""
    return User.objects.select_related(
        'profile',
        'profile__job_title',
        'profile__job_title__permissions',
        'profile__specialty',
        'profile__managing_department',
        'profile__managing_department__floor',
        'profile__managing_department__floor__building',
    ).prefetch_related('groups')


def employee_list(
    *,
    q: str = '',
    job_title: str = '',
    department: str = '',
    status: str = '',
    is_engineer: bool | str | None = None,
    is_department_manager: bool | str | None = None,
    ordering: str = '',
) -> QuerySet[User]:
    """Return filtered and ordered employee (User) queryset."""
    queryset = employee_queryset()

    if q:
        queryset = queryset.filter(
            Q(first_name__icontains=q)
            | Q(last_name__icontains=q)
            | Q(username__icontains=q)
            | Q(email__icontains=q)
            | Q(profile__phone_number__icontains=q)
            | Q(profile__employee_id__icontains=q)
        )

    if job_title.isdigit():
        queryset = queryset.filter(profile__job_title_id=int(job_title))

    if department.isdigit():
        queryset = queryset.filter(profile__managing_department_id=int(department))

    if status == 'active':
        queryset = queryset.filter(is_active=True)
    elif status == 'inactive':
        queryset = queryset.filter(is_active=False)

    parsed_engineer = _parse_boolean_filter(is_engineer)
    if parsed_engineer is not None:
        queryset = queryset.filter(profile__job_title__permissions__is_engineer=parsed_engineer)

    parsed_manager = _parse_boolean_filter(is_department_manager)
    if parsed_manager is not None:
        queryset = queryset.filter(profile__job_title__permissions__is_department_manager=parsed_manager)

    ordering_map = {
        'newest': '-date_joined',
        'oldest': 'date_joined',
        'name': 'first_name',
        '-name': '-first_name',
        'username': 'username',
        'status': '-is_active',
        'department': 'profile__managing_department__name',
        'job_title': 'profile__job_title__title_name',
    }
    return queryset.distinct().order_by(ordering_map.get(ordering, 'first_name'), 'last_name', 'username')


def employee_detail(*, pk: int) -> User:
    """Return an employee (User) with related profile data or raise Http404."""
    return get_object_or_404(employee_queryset(), pk=pk)


def job_title_options_list() -> list[JobTitle]:
    """Return all job titles ordered by title name."""
    return list(JobTitle.objects.order_by('title_name'))


def department_options_list() -> list[Department]:
    """Return all departments with related floor and building ordered by name."""
    return list(
        Department.objects.select_related(
            'floor',
            'floor__building',
        ).order_by('name')
    )


def user_has_assigned_tasks(*, user: AbstractBaseUser | AnonymousUser) -> bool:
    """Return whether the user has a profile with any assigned maintenance tasks."""
    profile = getattr(user, 'profile', None)
    return bool(profile and profile.assigned_tasks.exists())


def job_title_queryset() -> QuerySet[JobTitle]:
    """Return base JobTitle queryset with related permissions."""
    return JobTitle.objects.select_related('permissions')


def job_title_list(
    *,
    q: str = '',
    is_engineer: bool | str | None = None,
    is_department_manager: bool | str | None = None,
    can_manage_system_setup: bool | str | None = None,
    employee_permissions: bool | str | None = None,
    job_title_permissions: bool | str | None = None,
    organization_permissions: bool | str | None = None,
    ordering: str = '',
) -> QuerySet[JobTitle]:
    """Return filtered and ordered JobTitle queryset."""
    queryset = job_title_queryset()

    if q:
        queryset = queryset.filter(title_name__icontains=q)

    parsed_engineer = _parse_boolean_filter(is_engineer)
    if parsed_engineer is not None:
        queryset = queryset.filter(permissions__is_engineer=parsed_engineer)

    parsed_manager = _parse_boolean_filter(is_department_manager)
    if parsed_manager is not None:
        queryset = queryset.filter(permissions__is_department_manager=parsed_manager)

    parsed_system_setup = _parse_boolean_filter(can_manage_system_setup)
    if parsed_system_setup is not None:
        queryset = queryset.filter(permissions__can_manage_system_setup=parsed_system_setup)

    parsed_employee_perms = _parse_boolean_filter(employee_permissions)
    if parsed_employee_perms is not None:
        employee_permissions_query = (
            Q(permissions__can_view_employees=True)
            | Q(permissions__can_add_employees=True)
            | Q(permissions__can_edit_employees=True)
            | Q(permissions__can_delete_employees=True)
        )
        queryset = queryset.filter(
            employee_permissions_query if parsed_employee_perms else ~employee_permissions_query
        )

    parsed_job_title_perms = _parse_boolean_filter(job_title_permissions)
    if parsed_job_title_perms is not None:
        job_title_permissions_query = (
            Q(permissions__can_view_job_titles=True)
            | Q(permissions__can_add_job_titles=True)
            | Q(permissions__can_edit_job_titles_permissions=True)
            | Q(permissions__can_delete_job_titles=True)
        )
        queryset = queryset.filter(
            job_title_permissions_query if parsed_job_title_perms else ~job_title_permissions_query
        )

    parsed_org_perms = _parse_boolean_filter(organization_permissions)
    if parsed_org_perms is not None:
        organization_permissions_query = (
            Q(permissions__can_view_organization_structure=True)
            | Q(permissions__can_manage_departments=True)
            | Q(permissions__can_manage_buildings=True)
            | Q(permissions__can_manage_floors=True)
            | Q(permissions__can_manage_engineer_specialties=True)
        )
        queryset = queryset.filter(
            organization_permissions_query if parsed_org_perms else ~organization_permissions_query
        )

    ordering_map = {
        'newest': '-created_at',
        'oldest': 'created_at',
        'name': 'title_name',
        '-name': '-title_name',
    }
    return queryset.distinct().order_by(ordering_map.get(ordering, 'title_name'))


def job_title_detail(*, pk: int) -> JobTitle:
    """Return a JobTitle with related permissions or raise Http404."""
    return get_object_or_404(job_title_queryset(), pk=pk)


def job_title_employees(*, job_title: JobTitle) -> QuerySet[Profile]:
    """Return ordered Profile queryset for employees holding the given job title."""
    return (
        job_title.job_titles_profiles
        .select_related('user', 'managing_department')
        .order_by('user__first_name', 'user__last_name', 'user__username')
    )


def get_job_title_permissions_or_none(*, job_title: JobTitle) -> JobTitlePermission | None:
    """Return JobTitlePermission for the job title, or None if missing."""
    try:
        return job_title.permissions
    except JobTitlePermission.DoesNotExist:
        return None


def job_title_name_exists(*, title_name: str, exclude_pk: int | None = None) -> bool:
    """Return whether another JobTitle already exists with the same case-insensitive name."""
    queryset = JobTitle.objects.filter(title_name__iexact=title_name)
    if exclude_pk is not None:
        queryset = queryset.exclude(pk=exclude_pk)
    return queryset.exists()


def specialty_list(*, q: str = '', ordering: str = '') -> QuerySet[Specialty]:
    """Return filtered and ordered Specialty queryset."""
    queryset = Specialty.objects.all()
    if q:
        queryset = queryset.filter(Q(name__icontains=q) | Q(description__icontains=q))
    ordering_map = {
        'name': 'name',
        '-name': '-name',
        'newest': '-id',
        'oldest': 'id',
    }
    return queryset.order_by(ordering_map.get(ordering, 'name'))


def specialty_detail(*, pk: int) -> Specialty:
    """Return a Specialty by primary key or raise Http404."""
    return get_object_or_404(Specialty, pk=pk)


def audit_log_queryset() -> QuerySet[AuditLog]:
    """Return base AuditLog queryset with related user."""
    return AuditLog.objects.select_related('user')


def audit_log_list(
    *,
    user_query: str = '',
    action_type: str = '',
    model_name: str = '',
    date_from: date | str = '',
    date_to: date | str = '',
) -> QuerySet[AuditLog]:
    """Return filtered AuditLog queryset ordered by newest first."""
    queryset = audit_log_queryset().defer('old_data', 'new_data').order_by('-created_at')
    if user_query:
        queryset = queryset.filter(
            Q(user__username__icontains=user_query)
            | Q(user__first_name__icontains=user_query)
            | Q(user__last_name__icontains=user_query)
        )
    if action_type:
        queryset = queryset.filter(action_type=action_type)
    if model_name:
        queryset = queryset.filter(model_name__icontains=model_name)
    parsed_from = _parse_filter_date(date_from)
    if parsed_from:
        queryset = queryset.filter(created_at__gte=_local_day_start(parsed_from))
    parsed_to = _parse_filter_date(date_to)
    if parsed_to:
        queryset = queryset.filter(created_at__lt=_local_day_start(parsed_to + timedelta(days=1)))
    return queryset


def audit_log_detail(*, pk: int) -> AuditLog:
    """Return an AuditLog entry with related user or raise Http404."""
    return get_object_or_404(audit_log_queryset(), pk=pk)


def audit_log_model_names() -> QuerySet[AuditLog, str]:
    """Return distinct AuditLog model names ordered alphabetically."""
    return AuditLog.objects.order_by('model_name').values_list('model_name', flat=True).distinct()


# ---------------------------------------------------------------------------
# Employee & job title read-side data builders
# ---------------------------------------------------------------------------


def get_employee_stats(*, employee: User) -> dict[str, int]:
    """Build activity and approval summary counts for an employee."""
    profile = getattr(employee, 'profile', None)
    assigned_requests = MaintenanceRequest.objects.none()
    spare_requests = SparePartRequest.objects.none()
    reports = CompleteReport.objects.none()

    if profile:
        assigned_requests = MaintenanceRequest.objects.filter(assigned_technician=profile)
        spare_requests = SparePartRequest.objects.filter(engineer=profile)
        reports = CompleteReport.objects.filter(maintenance_request__assigned_technician=profile)

    active_statuses = ('completed', 'rejected')
    spare_part_approvals_count = SparePartApproval.objects.filter(approver=employee).count()
    complete_report_approvals_count = CompleteReportApproval.objects.filter(approver=employee).count()
    return {
        'submitted_requests': MaintenanceRequest.objects.filter(requester=employee).count(),
        'assigned_requests': assigned_requests.count(),
        'completed_requests': assigned_requests.filter(status='completed').count(),
        'active_requests': assigned_requests.exclude(status__in=active_statuses).count(),
        'spare_part_requests': spare_requests.count(),
        'complete_reports': reports.count(),
        'spare_part_approvals': spare_part_approvals_count,
        'complete_report_approvals': complete_report_approvals_count,
        'total_approvals': spare_part_approvals_count + complete_report_approvals_count,
        'unread_notifications': Notification.objects.filter(recipient=employee, is_read=False).count(),
    }


def get_employee_role_data(*, employee: User) -> dict[str, Any]:
    """Build role labels, group names, and key permission flags for an employee."""
    profile = getattr(employee, 'profile', None)
    job_title = profile.job_title if profile else None
    role_permissions = _perm_get_user_role_permissions(employee)
    permissions = _perm_get_effective_permissions(employee)
    important_fields = (
        'can_manage_system_setup',
        'can_view_dashboard',
        'can_view_audit_log',
        'can_approve_maintenance',
        'can_add_maintenance',
        'can_add_spare_parts',
        'can_register_spare_part_available',
        'can_approve_store_requisition',
        'can_approve_purchase_order',
        'can_issue_from_store',
        'can_confirm_issuance',
        'can_add_achievement_report',
        'can_approve_achievement_report',
    )
    important_permissions = []
    if permissions:
        for field_name in important_fields:
            field = permissions._meta.get_field(field_name)
            important_permissions.append({
                'name': field_name,
                'label': field.verbose_name,
                'enabled': bool(getattr(permissions, field_name)),
                'role_enabled': bool(role_permissions and getattr(role_permissions, field_name, False)),
            })

    role_labels = []
    if permissions and permissions.can_manage_system_setup:
        role_labels.append("مسؤول تهيئة النظام")
    if permissions and permissions.is_department_manager:
        role_labels.append("رئيس قسم")
    if permissions and permissions.is_engineer:
        role_labels.append("مهندس")
    if employee.is_superuser:
        role_labels.append("Superuser")
    if not role_labels:
        role_labels.append(job_title.title_name if job_title else "موظف")

    return {
        'role_permissions': role_permissions,
        'permissions': permissions,
        'important_permissions': important_permissions,
        'role_labels': role_labels,
        'group_names': [group.name for group in employee.groups.all()],
        'can_manage_system_setup': _perm_user_can_manage_system_setup(employee),
    }


def get_employee_permission_override_data(*, employee: User) -> dict[str, Any]:
    """Build detailed effective permissions, overrides, and approval hierarchy breakdown for an employee."""
    profile = getattr(employee, 'profile', None)
    job_title = profile.job_title if profile else None
    role_permissions = _perm_get_user_role_permissions(employee)
    effective_permissions = _perm_get_effective_permissions(employee)
    granted_names, denied_names = _employee_override_sets(employee=employee)

    auth_permission_names = {
        field_name
        for field_name, auth_permission in AUTH_PERMISSION_FIELD_MAP.items()
        if employee.has_perm(auth_permission)
    }

    granted_permissions = []
    denied_permissions = []
    role_permission_rows = []
    permission_matrix = []
    permission_rows_by_name = {}
    system_setup_enabled = bool(getattr(effective_permissions, 'can_manage_system_setup', False))
    grouped_permission_names = {
        field_name
        for _, field_names in JOB_TITLE_DETAIL_PERMISSION_GROUPS
        for field_name in field_names
    }
    for permission in _perm_get_permission_field_metadata():
        name = permission['name']
        label = permission['label']
        role_enabled = bool(role_permissions and getattr(role_permissions, name, False))
        direct_effective_enabled = bool(getattr(effective_permissions, name, False))
        via_system_setup = bool(
            system_setup_enabled
            and name in grouped_permission_names
            and name != 'can_manage_system_setup'
            and not direct_effective_enabled
        )
        effective_enabled = bool(direct_effective_enabled or via_system_setup)
        auth_enabled = name in auth_permission_names
        row = {
            'name': name,
            'label': label,
            'role_enabled': role_enabled,
            'auth_enabled': auth_enabled,
            'via_system_setup': via_system_setup,
            'effective_enabled': effective_enabled,
            'is_granted': name in granted_names,
            'is_denied': name in denied_names,
            'is_visible': bool(effective_enabled or role_enabled or name in granted_names or name in denied_names),
        }
        permission_matrix.append(row)
        permission_rows_by_name[name] = row
        if row['is_granted']:
            granted_permissions.append(row)
        if row['is_denied']:
            denied_permissions.append(row)
        if role_enabled:
            role_permission_rows.append(row)

    grouped_permissions = []
    grouped_names = set()
    for group_label, field_names in JOB_TITLE_DETAIL_PERMISSION_GROUPS:
        group_permissions = []
        for field_name in field_names:
            row = permission_rows_by_name.get(field_name)
            if not row or not row['is_visible']:
                continue
            group_permissions.append(row)
            grouped_names.add(field_name)
        if group_permissions:
            grouped_permissions.append({
                'label': group_label,
                'permissions': group_permissions,
            })

    ungrouped_permissions = [
        row for row in permission_matrix
        if row['name'] not in grouped_names and row['is_visible']
    ]
    if ungrouped_permissions:
        grouped_permissions.append({
            'label': 'صلاحيات أخرى',
            'permissions': ungrouped_permissions,
        })

    inherited_delegation_ids = _get_inherited_delegation_ids(job_title=job_title)

    approval_sections = []
    approval_effective_count = 0
    approval_denied_count = 0
    approval_granted_count = 0
    for workflow_type, workflow_label in USER_APPROVAL_WORKFLOWS:
        levels = _get_workflow_approval_levels(workflow_type=workflow_type)
        approval_rows = []
        for level in levels:
            normal_permission = _approval_level_permission_name(level)
            delegation_permission = _approval_delegation_permission_name(level)

            normal_inherited = bool(job_title and level.job_title_id == job_title.pk)
            normal_denied = normal_permission in denied_names
            normal_effective = normal_inherited and not normal_denied
            if normal_inherited or normal_denied:
                approval_effective_count += 1 if normal_effective else 0
                approval_denied_count += 1 if normal_denied else 0
                approval_rows.append({
                    'level': level,
                    'mode': 'normal',
                    'mode_label': 'تعميد مباشر',
                    'role_enabled': normal_inherited,
                    'effective_enabled': normal_effective,
                    'is_granted': False,
                    'is_denied': normal_denied,
                })

            delegation_inherited = level.pk in inherited_delegation_ids
            delegation_granted = delegation_permission in granted_names
            delegation_denied = delegation_permission in denied_names
            delegation_effective = (delegation_inherited or delegation_granted) and not delegation_denied
            if delegation_inherited or delegation_granted or delegation_denied:
                approval_effective_count += 1 if delegation_effective else 0
                approval_denied_count += 1 if delegation_denied else 0
                approval_granted_count += 1 if delegation_granted else 0
                approval_rows.append({
                    'level': level,
                    'mode': 'delegation',
                    'mode_label': 'تعميد نيابة عن',
                    'role_enabled': delegation_inherited,
                    'effective_enabled': delegation_effective,
                    'is_granted': delegation_granted,
                    'is_denied': delegation_denied,
                })

        if approval_rows:
            approval_sections.append({
                'workflow_type': workflow_type,
                'label': workflow_label,
                'permissions': approval_rows,
            })

    return {
        'grant_permissions': granted_permissions,
        'deny_permissions': denied_permissions,
        'role_permissions': role_permission_rows,
        'permission_matrix': permission_matrix,
        'grouped_permissions': grouped_permissions,
        'approval_sections': approval_sections,
        'summary': {
            'effective_count': sum(1 for row in permission_matrix if row['effective_enabled']),
            'role_count': len(role_permission_rows),
            'grant_count': len(granted_permissions) + approval_granted_count,
            'deny_count': len(denied_permissions) + approval_denied_count,
            'approval_effective_count': approval_effective_count,
            'approval_grant_count': approval_granted_count,
            'approval_deny_count': approval_denied_count,
        },
    }


def build_user_permission_management_data(*, employee: User) -> dict[str, Any]:
    """Build grouped permission rows and grant/deny form choices for managing user overrides."""
    profile = getattr(employee, 'profile', None)
    job_title = profile.job_title if profile else None
    role_permissions = _perm_get_user_role_permissions(employee)
    effective_permissions = _perm_get_effective_permissions(employee)
    grant_overrides, deny_overrides = _employee_override_sets(employee=employee)

    grant_choices: list[tuple[str, str]] = []
    deny_choices: list[tuple[str, str]] = []
    manageable_permission_names: set[str] = set()
    permission_groups = []

    for group_label, field_names in JOB_TITLE_DETAIL_PERMISSION_GROUPS:
        rows = []
        for field_name in field_names:
            field = JobTitlePermission._meta.get_field(field_name)
            label = field.verbose_name
            role_enabled = bool(role_permissions and getattr(role_permissions, field_name, False))
            effective_enabled = bool(getattr(effective_permissions, field_name, False))
            is_granted = field_name in grant_overrides
            is_denied = field_name in deny_overrides
            grant_selectable = not role_enabled or is_granted
            deny_visible = effective_enabled or is_denied

            manageable_permission_names.add(field_name)
            if grant_selectable:
                grant_choices.append((field_name, str(label)))
            if deny_visible:
                deny_choices.append((field_name, str(label)))

            rows.append({
                'name': field_name,
                'label': label,
                'role_enabled': role_enabled,
                'effective_enabled': effective_enabled,
                'is_granted': is_granted,
                'is_denied': is_denied,
                'grant_selectable': grant_selectable,
                'deny_visible': deny_visible,
            })
        permission_groups.append({
            'label': group_label,
            'rows': rows,
        })

    approval_sections = []
    inherited_delegation_ids = _get_inherited_delegation_ids(job_title=job_title)

    for workflow_type, workflow_label in USER_APPROVAL_WORKFLOWS:
        levels = _get_workflow_approval_levels(workflow_type=workflow_type)
        level_rows = []
        for level in levels:
            level_permission = _approval_level_permission_name(level)
            delegation_permission = _approval_delegation_permission_name(level)
            normal_inherited = bool(job_title and level.job_title_id == job_title.pk)
            delegation_inherited = level.pk in inherited_delegation_ids
            normal_denied = level_permission in deny_overrides
            delegation_granted = delegation_permission in grant_overrides
            delegation_denied = delegation_permission in deny_overrides
            normal_effective = normal_inherited and not normal_denied
            delegation_effective = (delegation_inherited or delegation_granted) and not delegation_denied
            can_grant_delegation = not delegation_inherited or delegation_granted
            normal_deny_visible = normal_effective or normal_denied
            delegation_deny_visible = delegation_effective or delegation_denied
            delegation_label = f"{workflow_label} - المستوى {level.order_number} - {level.job_title.title_name}"

            manageable_permission_names.update({level_permission, delegation_permission})
            if can_grant_delegation:
                grant_choices.append((delegation_permission, f"تعميد نيابة عن: {delegation_label}"))
            if normal_deny_visible:
                deny_choices.append((level_permission, f"سحب تعميد المستوى: {delegation_label}"))
            if delegation_deny_visible:
                deny_choices.append((delegation_permission, f"سحب التعميد نيابة عن: {delegation_label}"))

            level_rows.append({
                'level': level,
                'normal_permission': level_permission,
                'delegation_permission': delegation_permission,
                'normal_inherited': normal_inherited,
                'delegation_inherited': delegation_inherited,
                'normal_denied': normal_denied,
                'delegation_granted': delegation_granted,
                'delegation_denied': delegation_denied,
                'normal_effective': normal_effective,
                'delegation_effective': delegation_effective,
                'can_grant_delegation': can_grant_delegation,
                'normal_deny_visible': normal_deny_visible,
                'delegation_deny_visible': delegation_deny_visible,
            })

        approval_sections.append({
            'workflow_type': workflow_type,
            'label': workflow_label,
            'levels': level_rows,
        })

    return {
        'permission_groups': permission_groups,
        'approval_sections': approval_sections,
        'grant_choices': grant_choices,
        'deny_choices': deny_choices,
        'manageable_permission_names': manageable_permission_names,
        'grant_overrides': grant_overrides,
        'deny_overrides': deny_overrides,
        'role_permissions': role_permissions,
        'effective_permissions': effective_permissions,
    }


def get_employee_context(*, employee: User) -> dict[str, Any]:
    """Build full employee detail/profile context including stats, role data, overrides, and notifications."""
    notifications = Notification.objects.filter(recipient=employee).select_related(
        'related_maintenance_request',
        'related_spare_part_request',
        'related_complete_report',
    ).order_by('-created_at')[:5]
    return {
        'employee': employee,
        'profile_obj': getattr(employee, 'profile', None),
        'stats': get_employee_stats(employee=employee),
        'role_data': get_employee_role_data(employee=employee),
        'user_permission_override_data': get_employee_permission_override_data(employee=employee),
        'latest_notifications': notifications,
    }


def enabled_job_title_permission_groups(
    *,
    permissions: JobTitlePermission | None,
) -> list[dict[str, Any]]:
    """Return grouped list of enabled permissions for a JobTitlePermission instance."""
    if not permissions:
        return []

    groups = []
    for group_label, field_names in JOB_TITLE_DETAIL_PERMISSION_GROUPS:
        enabled_permissions = []
        for field_name in field_names:
            if not getattr(permissions, field_name, False):
                continue
            field = permissions._meta.get_field(field_name)
            enabled_permissions.append({
                'name': field_name,
                'label': field.verbose_name,
            })
        if enabled_permissions:
            groups.append({
                'label': group_label,
                'permissions': enabled_permissions,
            })
    return groups


def job_title_approval_summary(*, job_title: JobTitle) -> dict[str, Any]:
    """Return direct and delegated approval level summary for a job title."""
    normal_levels = []
    for workflow_type, label in JOB_TITLE_DETAIL_APPROVAL_WORKFLOWS:
        levels = list(
            ApprovalLevel.objects.filter(
                workflow_type=workflow_type,
                job_title=job_title,
            ).order_by('order_number')
        )
        normal_levels.append({
            'workflow_type': workflow_type,
            'label': label,
            'levels': levels,
        })

    workflow_labels = dict(JOB_TITLE_DETAIL_APPROVAL_WORKFLOWS)
    delegated_levels = []
    for delegation in (
        ApprovalDelegation.objects.filter(source_job_title=job_title)
        .select_related('approval_level', 'approval_level__job_title')
        .order_by('approval_level__workflow_type', 'approval_level__order_number')
    ):
        delegated_levels.append({
            'workflow_label': workflow_labels.get(
                delegation.approval_level.workflow_type,
                delegation.approval_level.workflow_type,
            ),
            'order_number': delegation.approval_level.order_number,
            'required_job_title': delegation.approval_level.job_title,
        })

    return {
        'normal_levels': normal_levels,
        'delegated_levels': delegated_levels,
    }


# ---------------------------------------------------------------------------
# Approval hierarchy read helpers
# ---------------------------------------------------------------------------


def get_approval_workflow_config(*, workflow_type: str) -> dict[str, str]:
    """Return workflow configuration dictionary for the given workflow_type or raise ValidationError."""
    for config in APPROVAL_HIERARCHY_WORKFLOWS:
        if config['workflow_type'] == workflow_type:
            return config
    raise ValidationError("نوع مسار التعميد غير صحيح.")


def approval_hierarchy_sections() -> list[dict[str, Any]]:
    """Return approval workflow sections populated with ordered ApprovalLevel lists."""
    sections = []
    for config in APPROVAL_HIERARCHY_WORKFLOWS:
        levels = _get_workflow_approval_levels(workflow_type=config['workflow_type'])
        sections.append({
            **config,
            'levels': levels,
            'next_order_number': levels[-1].order_number + 1 if levels else 1,
        })
    return sections


def approval_level_removal_error(
    *,
    level: ApprovalLevel,
    config: dict[str, str],
) -> str | None:
    """Return an Arabic error message if removing the approval level is blocked, else None."""
    if config['workflow_type'] == ApprovalWorkflow.ACHIEVEMENT_REPORT:
        if CompleteReportApproval.objects.filter(approval_level=level).exists():
            return "لا يمكن حذف هذا المستوى لأنه مستخدم في سجلات تعميد تقارير إنجاز سابقة."
        if CompleteReport.objects.filter(status='awaiting_acceptenace', acceptance__lt=level.order_number).exists():
            return "لا يمكن حذف هذا المستوى لوجود تقارير إنجاز قيد التعميد تعتمد عليه."
        return None

    if SparePartApproval.objects.filter(approval_level=level).exists():
        return "لا يمكن حذف هذا المستوى لأنه مستخدم في سجلات تعميد طلبات قطع غيار سابقة."
    if SparePartRequest.objects.filter(
        order_kind=config['spare_order_kind'],
        acceptance__lt=level.order_number,
    ).exclude(status__in=('avaliable_parts_issued', 'rejected')).exists():
        return "لا يمكن حذف هذا المستوى لوجود طلبات قطع غيار قيد المعالجة تعتمد عليه."
    return None


# ---------------------------------------------------------------------------
# Global search queries
# ---------------------------------------------------------------------------


def _short_text(value: str | None, max_length: int = 90) -> str:
    value = (value or '').strip()
    if len(value) <= max_length:
        return value
    return f"{value[:max_length].rstrip()}..."


def _display_name(user: User) -> str:
    return user.get_full_name() or user.username


def _department_location(department: Department | None) -> str:
    if not department:
        return ''
    parts = [department.name]
    floor = getattr(department, 'floor', None)
    building = getattr(floor, 'building', None) if floor else None
    if floor:
        parts.append(floor.name)
    if building:
        parts.append(building.name)
    return ' | '.join(part for part in parts if part)


def _matching_choice_values(choices: Iterable[tuple[Any, Any]], query: str) -> list[Any]:
    lowered_query = query.casefold()
    return [
        value
        for value, label in choices
        if lowered_query in str(value).casefold() or lowered_query in str(label).casefold()
    ]


def _append_global_result(
    results: list[dict[str, str]],
    result_type: str,
    title: str,
    description: str,
    url: str,
) -> bool:
    if len(results) >= GLOBAL_SEARCH_TOTAL_LIMIT:
        return False
    results.append({
        'type': result_type,
        'title': title,
        'description': description or '',
        'url': url,
    })
    return True


def _resolve_search_permissions(
    *,
    user: AbstractBaseUser | AnonymousUser,
    permissions: JobTitlePermission | None = None,
) -> JobTitlePermission | None:
    if not user or not user.is_authenticated:
        return None
    if permissions is not None:
        return permissions
    return _perm_get_effective_permissions(user)


def _has_search_role_permission(
    *,
    user: AbstractBaseUser | AnonymousUser,
    role_field: str,
    permissions: JobTitlePermission | None = None,
) -> bool:
    effective = _resolve_search_permissions(user=user, permissions=permissions)
    if effective is None:
        return False
    return bool(effective.can_manage_system_setup or getattr(effective, role_field, False))


def _search_result_limit(results: list[dict[str, str]]) -> int:
    remaining = GLOBAL_SEARCH_TOTAL_LIMIT - len(results)
    if remaining <= 0:
        return 0
    return min(GLOBAL_SEARCH_TYPE_LIMIT, remaining)


def _global_search_maintenance_queryset(
    *,
    user: AbstractBaseUser | AnonymousUser,
    permissions: JobTitlePermission | None = None,
) -> QuerySet[MaintenanceRequest]:
    queryset = MaintenanceRequest.objects.select_related(
        'department',
        'department__floor',
        'department__floor__building',
        'required_specialty',
    ).only(
        'id',
        'status',
        'updated_at',
        'department__id',
        'department__name',
        'department__floor__id',
        'department__floor__name',
        'department__floor__building__id',
        'department__floor__building__name',
        'required_specialty__id',
        'required_specialty__name',
    )
    if _has_search_role_permission(user=user, role_field='can_view_all_departments', permissions=permissions):
        return queryset
    return queryset.filter(maintenance_access_filter(user))


def _global_search_spare_part_queryset(
    *,
    user: AbstractBaseUser | AnonymousUser,
    permissions: JobTitlePermission | None = None,
) -> QuerySet[SparePartRequest]:
    queryset = SparePartRequest.objects.only(
        'id',
        'maintenance_request_id',
        'status',
        'order_kind',
        'updated_at',
    ).prefetch_related(
        Prefetch(
            'spare_parts',
            queryset=SpareParts.objects.only('id', 'order_id', 'part_name'),
        )
    )
    if _has_search_role_permission(user=user, role_field='can_view_all_departments', permissions=permissions):
        return queryset
    return queryset.filter(spare_part_access_filter(user))


def _global_search_complete_report_queryset(
    *,
    user: AbstractBaseUser | AnonymousUser,
    permissions: JobTitlePermission | None = None,
) -> QuerySet[CompleteReport]:
    queryset = CompleteReport.objects.only(
        'id',
        'maintenance_request_id',
        'status',
        'complete_report',
        'updated_at',
    )
    if _has_search_role_permission(user=user, role_field='can_view_all_departments', permissions=permissions):
        return queryset
    return queryset.filter(complete_report_access_filter(user))


def _search_maintenance_requests(
    *,
    user: AbstractBaseUser | AnonymousUser,
    query: str,
    results: list[dict[str, str]],
    permissions: JobTitlePermission | None = None,
) -> None:
    limit = _search_result_limit(results)
    if limit <= 0:
        return
    if (
        not _has_search_role_permission(user=user, role_field='can_view_all_departments', permissions=permissions)
        and getattr(user, 'profile', None) is None
    ):
        return

    search_query = (
        Q(description__icontains=query)
        | Q(department__name__icontains=query)
        | Q(department__floor__name__icontains=query)
        | Q(department__floor__building__name__icontains=query)
        | Q(required_specialty__name__icontains=query)
        | Q(assigned_technician__user__first_name__icontains=query)
        | Q(assigned_technician__user__last_name__icontains=query)
        | Q(assigned_technician__user__username__icontains=query)
    )
    matching_statuses = _matching_choice_values(MaintenanceRequest.STATUS_CHOICES, query)
    if matching_statuses:
        search_query |= Q(status__in=matching_statuses)
    matching_priorities = _matching_choice_values(MaintenanceRequest.PRIORITY_CHOICES, query)
    if matching_priorities:
        search_query |= Q(priority__in=matching_priorities)
    if query.isdigit():
        search_query |= Q(pk=int(query))

    for maintenance_request in (
        _global_search_maintenance_queryset(user=user, permissions=permissions)
        .filter(search_query)
        .order_by('-updated_at')[:limit]
    ):
        specialty = maintenance_request.required_specialty.name if maintenance_request.required_specialty_id else ''
        title = f"طلب صيانة #{maintenance_request.pk}"
        if specialty:
            title = f"{title} - {specialty}"
        description = ' - '.join(filter(None, [
            _department_location(maintenance_request.department),
            maintenance_request.get_status_display(),
        ]))
        if not _append_global_result(
            results,
            'طلب صيانة',
            title,
            description,
            reverse('request_maintenance_details', kwargs={'pk': maintenance_request.pk}),
        ):
            break


def _search_spare_part_requests(
    *,
    user: AbstractBaseUser | AnonymousUser,
    query: str,
    results: list[dict[str, str]],
    permissions: JobTitlePermission | None = None,
) -> None:
    limit = _search_result_limit(results)
    if limit <= 0:
        return
    if (
        not _has_search_role_permission(user=user, role_field='can_view_all_departments', permissions=permissions)
        and getattr(user, 'profile', None) is None
    ):
        return

    part_name_exists = Exists(
        SpareParts.objects.filter(
            order_id=OuterRef('pk'),
            part_name__icontains=query,
        )
    )
    search_query = (
        Q(description__icontains=query)
        | Q(maintenance_request__department__name__icontains=query)
        | Q(maintenance_request__department__floor__name__icontains=query)
        | Q(maintenance_request__department__floor__building__name__icontains=query)
        | Q(engineer__user__first_name__icontains=query)
        | Q(engineer__user__last_name__icontains=query)
        | Q(engineer__user__username__icontains=query)
        | part_name_exists
    )
    matching_statuses = _matching_choice_values(SparePartRequest.STATUS_CHOICES, query)
    if matching_statuses:
        search_query |= Q(status__in=matching_statuses)
    matching_order_kinds = _matching_choice_values(SparePartRequest.order_kinds_choices, query)
    if matching_order_kinds:
        search_query |= Q(order_kind__in=matching_order_kinds)
    if query.isdigit():
        search_query |= Q(pk=int(query)) | Q(maintenance_request_id=int(query))

    for spare_request in (
        _global_search_spare_part_queryset(user=user, permissions=permissions)
        .filter(search_query)
        .order_by('-updated_at')[:limit]
    ):
        part_names = [part.part_name for part in list(spare_request.spare_parts.all())[:2]]
        description = ' - '.join(filter(None, [
            f"طلب صيانة #{spare_request.maintenance_request_id}",
            spare_request.get_status_display(),
            '، '.join(part_names),
        ]))
        if not _append_global_result(
            results,
            'طلب قطع غيار',
            f"طلب قطع غيار #{spare_request.pk} - {spare_request.get_order_kind_display()}",
            description,
            reverse('spare_part_details', kwargs={'pk': spare_request.pk}),
        ):
            break


def _search_complete_reports(
    *,
    user: AbstractBaseUser | AnonymousUser,
    query: str,
    results: list[dict[str, str]],
    permissions: JobTitlePermission | None = None,
) -> None:
    limit = _search_result_limit(results)
    if limit <= 0:
        return
    if (
        not _has_search_role_permission(user=user, role_field='can_view_all_departments', permissions=permissions)
        and getattr(user, 'profile', None) is None
    ):
        return

    search_query = (
        Q(complete_report__icontains=query)
        | Q(maintenance_request__description__icontains=query)
        | Q(maintenance_request__department__name__icontains=query)
        | Q(maintenance_request__department__floor__name__icontains=query)
        | Q(maintenance_request__department__floor__building__name__icontains=query)
    )
    matching_statuses = _matching_choice_values(CompleteReport.report_statuses, query)
    if matching_statuses:
        search_query |= Q(status__in=matching_statuses)
    if query.isdigit():
        search_query |= Q(pk=int(query)) | Q(maintenance_request_id=int(query))

    for report in (
        _global_search_complete_report_queryset(user=user, permissions=permissions)
        .filter(search_query)
        .order_by('-updated_at')[:limit]
    ):
        description = ' - '.join(filter(None, [
            report.get_status_display(),
            _short_text(report.complete_report),
        ]))
        if not _append_global_result(
            results,
            'تقرير إنجاز',
            f"تقرير إنجاز #{report.pk} - طلب صيانة #{report.maintenance_request_id}",
            description,
            reverse('request_maintenance_details', kwargs={'pk': report.maintenance_request_id}),
        ):
            break


def _search_employees(
    *,
    user: AbstractBaseUser | AnonymousUser,
    query: str,
    results: list[dict[str, str]],
    permissions: JobTitlePermission | None = None,
) -> None:
    if not _has_search_role_permission(user=user, role_field='can_view_employees', permissions=permissions):
        return
    limit = _search_result_limit(results)
    if limit <= 0:
        return

    search_query = (
        Q(first_name__icontains=query)
        | Q(last_name__icontains=query)
        | Q(username__icontains=query)
        | Q(email__icontains=query)
        | Q(profile__employee_id__icontains=query)
        | Q(profile__phone_number__icontains=query)
        | Q(profile__job_title__title_name__icontains=query)
        | Q(profile__managing_department__name__icontains=query)
    )
    if query.isdigit():
        search_query |= Q(pk=int(query))

    queryset = User.objects.select_related(
        'profile',
        'profile__job_title',
        'profile__managing_department',
        'profile__managing_department__floor',
        'profile__managing_department__floor__building',
    ).only(
        'id',
        'first_name',
        'last_name',
        'username',
        'is_active',
        'profile__id',
        'profile__job_title__id',
        'profile__job_title__title_name',
        'profile__managing_department__id',
        'profile__managing_department__name',
        'profile__managing_department__floor__id',
        'profile__managing_department__floor__name',
        'profile__managing_department__floor__building__id',
        'profile__managing_department__floor__building__name',
    )

    for employee in (
        queryset
        .filter(search_query)
        .order_by('first_name', 'last_name', 'username')[:limit]
    ):
        profile = getattr(employee, 'profile', None)
        job_title = profile.job_title.title_name if profile and profile.job_title else ''
        department = _department_location(profile.managing_department) if profile and profile.managing_department else ''
        status = 'نشط' if employee.is_active else 'غير نشط'
        description = ' - '.join(filter(None, [job_title, department, status]))
        if not _append_global_result(
            results,
            'موظف',
            f"الموظف: {_display_name(employee)}",
            description,
            reverse('employee_detail', kwargs={'pk': employee.pk}),
        ):
            break


def _search_job_titles(
    *,
    user: AbstractBaseUser | AnonymousUser,
    query: str,
    results: list[dict[str, str]],
    permissions: JobTitlePermission | None = None,
) -> None:
    if not _has_search_role_permission(user=user, role_field='can_view_job_titles', permissions=permissions):
        return
    limit = _search_result_limit(results)
    if limit <= 0:
        return

    for job_title in (
        JobTitle.objects
        .filter(title_name__icontains=query)
        .only('id', 'title_name')
        .order_by('title_name')[:limit]
    ):
        if not _append_global_result(
            results,
            'مسمى وظيفي',
            f"المسمى الوظيفي: {job_title.title_name}",
            '',
            reverse('job_title_detail', kwargs={'pk': job_title.pk}),
        ):
            break


def _search_organization(
    *,
    user: AbstractBaseUser | AnonymousUser,
    query: str,
    results: list[dict[str, str]],
    permissions: JobTitlePermission | None = None,
) -> None:
    if not _has_search_role_permission(user=user, role_field='can_view_organization_structure', permissions=permissions):
        return

    dept_limit = _search_result_limit(results)
    if dept_limit <= 0:
        return

    department_query = (
        Q(name__icontains=query)
        | Q(floor__name__icontains=query)
        | Q(floor__building__name__icontains=query)
    )
    for department in (
        Department.objects.select_related('floor', 'floor__building')
        .only(
            'id',
            'name',
            'floor__id',
            'floor__name',
            'floor__building__id',
            'floor__building__name',
        )
        .filter(department_query)
        .order_by('name')[:dept_limit]
    ):
        if not _append_global_result(
            results,
            'قسم',
            f"القسم: {department.name}",
            _department_location(department),
            reverse('departments'),
        ):
            return

    bldg_limit = _search_result_limit(results)
    if bldg_limit <= 0:
        return

    for building in (
        Building.objects
        .filter(Q(name__icontains=query) | Q(description__icontains=query))
        .only('id', 'name', 'description')
        .order_by('name')[:bldg_limit]
    ):
        if not _append_global_result(
            results,
            'مبنى',
            f"المبنى: {building.name}",
            _short_text(building.description),
            reverse('buildings'),
        ):
            return

    floor_limit = _search_result_limit(results)
    if floor_limit <= 0:
        return

    floor_query = Q(name__icontains=query) | Q(description__icontains=query) | Q(building__name__icontains=query)
    for floor in (
        Floor.objects.select_related('building')
        .only('id', 'name', 'building__id', 'building__name')
        .filter(floor_query)
        .order_by('building__name', 'name')[:floor_limit]
    ):
        if not _append_global_result(
            results,
            'طابق',
            f"الطابق: {floor.name}",
            floor.building.name if floor.building_id else '',
            reverse('floors'),
        ):
            return


def global_search_results(
    *,
    user: AbstractBaseUser | AnonymousUser,
    query: str,
) -> list[dict[str, str]]:
    """Return permission-filtered global search result dictionaries for the query string."""
    cleaned_query = (query or '').strip()
    if len(cleaned_query) < GLOBAL_SEARCH_MIN_LENGTH:
        return []

    permissions = _resolve_search_permissions(user=user)
    if permissions is None:
        return []

    results: list[dict[str, str]] = []
    _search_maintenance_requests(user=user, query=cleaned_query, results=results, permissions=permissions)
    if len(results) < GLOBAL_SEARCH_TOTAL_LIMIT:
        _search_spare_part_requests(user=user, query=cleaned_query, results=results, permissions=permissions)
    if len(results) < GLOBAL_SEARCH_TOTAL_LIMIT:
        _search_complete_reports(user=user, query=cleaned_query, results=results, permissions=permissions)
    if len(results) < GLOBAL_SEARCH_TOTAL_LIMIT:
        _search_employees(user=user, query=cleaned_query, results=results, permissions=permissions)
    if len(results) < GLOBAL_SEARCH_TOTAL_LIMIT:
        _search_job_titles(user=user, query=cleaned_query, results=results, permissions=permissions)
    if len(results) < GLOBAL_SEARCH_TOTAL_LIMIT:
        _search_organization(user=user, query=cleaned_query, results=results, permissions=permissions)
    return results


# ---------------------------------------------------------------------------
# System settings & backup read wrappers
# ---------------------------------------------------------------------------


def get_system_settings() -> SystemSettings:
    """Return the singleton SystemSettings record (or unsaved default instance)."""
    return SystemSettings.get_solo()


def user_can_manage_backups(*, user: AbstractBaseUser | AnonymousUser) -> bool:
    """Return whether user is authorized to manage and restore database backups."""
    return _perm_user_can_manage_backups(user)


def get_backups_list() -> list[BackupFile]:
    """Return available database backup descriptors ordered newest first."""
    return list_backups()


def get_backup_file_path(*, filename: str) -> Path | None:
    """Return validated backup file Path if it exists, or None."""
    return get_backup_path(filename)
