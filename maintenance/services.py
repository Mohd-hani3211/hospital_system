from collections.abc import Mapping, Sequence
from typing import Any

from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models, transaction
from django.forms.models import BaseInlineFormSet
from django.http import HttpRequest
from django.utils import timezone

from accounts.audit_log_service import (
    create_audit_log,
    serialize_instance,
    status_change_data,
)
from accounts.models import (
    ApprovalDelegation,
    ApprovalLevel,
    ApprovalWorkflow,
    AuditLog,
    JobTitlePermission,
    Profile,
    Specialty,
    UserPermissionOverride,
)
from accounts.permissions import get_effective_permissions, user_permission_override_matches
from hospital_units.models import Department

from .access import (
    user_can_view_maintenance_request,
    user_can_view_spare_part_request,
)
from .models import (
    CompleteReportApproval,
    MaintenanceRequest,
    Notification,
    SparePartApproval,
    SparePartRequest,
    SpareParts,
    complete_report as CompleteReport,
)
from .notifications import (
    create_notification,
    get_users_with_permission,
    maintenance_detail_url,
    notify_assignment_rejected,
    notify_complete_report_accepted,
    notify_complete_report_needs_approval,
    notify_complete_report_rejected,
    notify_delegated_complete_report_approval,
    notify_delegated_spare_part_approval,
    notify_maintenance_assigned,
    notify_maintenance_completed,
    notify_maintenance_needs_acceptance,
    notify_maintenance_rejected,
    notify_spare_part_issued,
    notify_spare_part_needs_approval,
    notify_spare_part_purchase_ready,
    notify_spare_part_ready_to_issue,
    notify_spare_part_rejected,
    notify_spare_part_waiting_confirmation,
    notify_users,
)
from .selectors import invalidate_dashboard_cache, invalidate_sidebar_counts


MAINTENANCE_REPORT_WAITING_STATUS = 'awaiting_completed_report_acceptenace'
SPARE_PART_WAITING_STATUS = 'awaiting_for_accepenace'
REPORT_WAITING_STATUS = 'awaiting_acceptenace'

SPARE_PART_APPROVAL_WORKFLOWS = {
    'store_requisition': ApprovalWorkflow.STORE_ISSUE,
    'purchase_requisition': ApprovalWorkflow.PURCHASE,
}

APPROVAL_MODE_NORMAL = 'normal'
APPROVAL_MODE_DELEGATED = 'delegated'
VALID_APPROVAL_MODES = (APPROVAL_MODE_NORMAL, APPROVAL_MODE_DELEGATED)

_MAINTENANCE_CREATE_AUDIT_FIELDS = [
    'description',
    'requester',
    'department',
    'required_specialty',
    'status',
    'priority',
]
_MAINTENANCE_UPDATE_AUDIT_FIELDS = [
    'description',
    'department',
    'required_specialty',
    'status',
    'priority',
]
_SPARE_PART_AUDIT_FIELDS = [
    'maintenance_request',
    'engineer',
    'order_kind',
    'description',
    'status',
    'cause',
    'acceptance',
]
_COMPLETE_REPORT_AUDIT_FIELDS = [
    'complete_report',
    'status',
    'acceptance',
    'is_rejected',
    'cause',
]

__all__ = [
    'APPROVAL_MODE_DELEGATED',
    'APPROVAL_MODE_NORMAL',
    'MAINTENANCE_REPORT_WAITING_STATUS',
    'REPORT_WAITING_STATUS',
    'SPARE_PART_APPROVAL_WORKFLOWS',
    'SPARE_PART_WAITING_STATUS',
    'VALID_APPROVAL_MODES',
    'approve_spare_part_request',
    'complete_report_approve',
    'complete_report_reject',
    'complete_report_submit',
    'create_audit_log',
    'create_notification',
    'get_users_with_permission',
    'maintenance_detail_url',
    'maintenance_request_accept_assignment',
    'maintenance_request_approve',
    'maintenance_request_create',
    'maintenance_request_delete',
    'maintenance_request_execute_assignment',
    'maintenance_request_reject',
    'maintenance_request_reject_assignment',
    'maintenance_request_update',
    'mark_all_notifications_as_read',
    'mark_notification_as_read',
    'next_spare_part_status_after_acceptance',
    'notify_assignment_rejected',
    'notify_complete_report_accepted',
    'notify_complete_report_needs_approval',
    'notify_complete_report_rejected',
    'notify_delegated_complete_report_approval',
    'notify_delegated_spare_part_approval',
    'notify_maintenance_assigned',
    'notify_maintenance_completed',
    'notify_maintenance_needs_acceptance',
    'notify_maintenance_rejected',
    'notify_spare_part_issued',
    'notify_spare_part_needs_approval',
    'notify_spare_part_purchase_ready',
    'notify_spare_part_ready_to_issue',
    'notify_spare_part_rejected',
    'notify_spare_part_waiting_confirmation',
    'notify_users',
    'record_audit_log',
    'reject_spare_part_request',
    'reset_complete_report_approval',
    'reset_spare_part_approval',
    'serialize_instance',
    'spare_part_request_confirm_issuance',
    'spare_part_request_create',
    'spare_part_request_issue_from_store',
    'spare_part_request_mark_purchase_available',
    'spare_part_request_resubmit',
    'spare_part_request_update',
    'status_change_data',
    'sync_spare_part_request_status',
    'update_maintenance_status_from_complete_report',
    'update_maintenance_status_from_spare_part_request',
]


def _schedule_sidebar_counts_invalidation(*, user_id: int | None = None) -> None:
    """Bump sidebar counts (and global dashboard) cache versions after the current transaction commits."""
    if user_id is None:
        def _invalidate_global() -> None:
            invalidate_sidebar_counts()
            invalidate_dashboard_cache()

        transaction.on_commit(_invalidate_global)
    else:
        transaction.on_commit(lambda: invalidate_sidebar_counts(user_id=user_id))


def _display_name(user: AbstractBaseUser) -> str:
    full_name = user.get_full_name() if hasattr(user, 'get_full_name') else ''
    return full_name or getattr(user, 'username', str(user))


def _get_profile(user: AbstractBaseUser | None) -> Profile | None:
    return getattr(user, 'profile', None) if user and user.is_authenticated else None


def _get_permissions(user: AbstractBaseUser | None) -> JobTitlePermission:
    if not user or not user.is_authenticated:
        return JobTitlePermission()
    return get_effective_permissions(user)


def _get_user_permissions_or_403(user: AbstractBaseUser | None) -> JobTitlePermission:
    if not user or not user.is_authenticated:
        raise PermissionDenied("يجب تسجيل الدخول لتنفيذ هذا الإجراء.")
    permissions = _get_permissions(user)
    if permissions is None:
        raise PermissionDenied("لا توجد صلاحيات مرتبطة بحسابك. الرجاء التواصل مع مدير النظام.")
    return permissions


def _require_permission(
    user: AbstractBaseUser | None,
    permission_name: str,
    message: str,
) -> JobTitlePermission:
    permissions = _get_user_permissions_or_403(user)
    if not getattr(permissions, permission_name, False):
        raise PermissionDenied(message)
    return permissions


def _require_pending_status(
    obj: MaintenanceRequest,
    message: str = "لا يمكن تعديل أو حذف هذا العنصر لأنه لم يعد في حالة الانتظار.",
) -> None:
    if obj.status != 'pending':
        raise PermissionDenied(message)


def _require_spare_part_pending_status(obj: SparePartRequest) -> None:
    if obj.status not in (SPARE_PART_WAITING_STATUS, 'rejected'):
        raise PermissionDenied("لا يمكن تعديل أو حذف طلب قطع الغيار لأنه لم يعد في حالة الانتظار.")


def _check_assigned_status_and_assigned_engineer(
    maintenance_request: MaintenanceRequest,
    user: AbstractBaseUser,
) -> None:
    if maintenance_request.status != 'assigned':
        raise PermissionDenied("لا يمكن بدء تنفيذ طلب صيانة لم يعد في حالة التعيين.")
    if maintenance_request.assigned_technician != _get_profile(user):
        raise PermissionDenied("لا يمكنك بدء تنفيذ طلب صيانة لم تكن مخصصًا لك.")


def _get_spare_part_workflow_type(spare_part_request: SparePartRequest) -> str:
    return SPARE_PART_APPROVAL_WORKFLOWS.get(
        getattr(spare_part_request, 'order_kind', None),
        ApprovalWorkflow.PURCHASE,
    )


def _get_workflow_max_order(workflow_type: str) -> int:
    level = ApprovalLevel.objects.filter(workflow_type=workflow_type).order_by('-order_number').first()
    return level.order_number if level else 0


def _get_next_approval_level(workflow_type: str, current_order: int) -> ApprovalLevel | None:
    return (
        ApprovalLevel.objects.filter(workflow_type=workflow_type, order_number__gt=current_order)
        .select_related('job_title')
        .order_by('order_number')
        .first()
    )


def _is_workflow_complete(current_order: int, workflow_type: str) -> bool:
    max_order = _get_workflow_max_order(workflow_type)
    return bool(max_order and current_order >= max_order)


def _normalize_requested_approval_mode(value: str | None) -> str | None:
    normalized = (value or '').strip()
    if not normalized:
        return None
    if normalized in VALID_APPROVAL_MODES:
        return normalized
    raise PermissionDenied("وضع التعميد غير صالح.")


def _resolve_approval_level_authorization(
    permissions: JobTitlePermission,
    approval_level: ApprovalLevel | None,
    requested_mode: str | None = None,
) -> dict[str, Any]:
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
    normal_allowed = approval_level.job_title_id == job_title.id and not normal_denied
    delegated_allowed = (
        ApprovalDelegation.objects.filter(
            source_job_title=job_title,
            approval_level=approval_level,
        ).exists()
        or delegated_granted
    )
    delegated_allowed = delegated_allowed and not delegated_denied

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


def _approval_record_metadata(authorization: Mapping[str, Any]) -> dict[str, Any]:
    return {
        'approval_mode': authorization['approval_mode'] or APPROVAL_MODE_NORMAL,
        'required_job_title': authorization['required_job_title'],
        'delegated_for_job_title': authorization['delegated_for_job_title'],
    }


def _get_approval_authorization(
    current_order: int,
    permissions: JobTitlePermission,
    workflow_type: str,
) -> tuple[ApprovalLevel | None, dict[str, Any]]:
    next_level = _get_next_approval_level(workflow_type, current_order)
    return next_level, _resolve_approval_level_authorization(permissions, next_level)


def _get_spare_part_approval_settings(spare_part_request: SparePartRequest) -> dict[str, str]:
    if spare_part_request.order_kind == 'store_requisition':
        return {
            'permission_name': 'can_approve_store_requisition',
            'workflow_type': ApprovalWorkflow.STORE_ISSUE,
        }
    return {
        'permission_name': 'can_approve_purchase_order',
        'workflow_type': ApprovalWorkflow.PURCHASE,
    }


def _can_user_approve_spare_part_request(
    spare_part_request: SparePartRequest,
    permissions: JobTitlePermission,
) -> bool:
    if spare_part_request.status != SPARE_PART_WAITING_STATUS:
        return False
    settings = _get_spare_part_approval_settings(spare_part_request)
    current_level, authorization = _get_approval_authorization(
        spare_part_request.acceptance,
        permissions,
        settings['workflow_type'],
    )
    return bool(
        getattr(permissions, settings['permission_name'], False)
        and current_level is not None
        and authorization['allowed']
    )


def _can_user_approve_complete_report(
    report: CompleteReport | None,
    permissions: JobTitlePermission,
) -> bool:
    if not report or report.status != REPORT_WAITING_STATUS:
        return False
    current_level, authorization = _get_approval_authorization(
        report.acceptance,
        permissions,
        ApprovalWorkflow.ACHIEVEMENT_REPORT,
    )
    return bool(
        permissions.can_approve_achievement_report
        and current_level is not None
        and authorization['allowed']
    )


def _spare_part_clean_exclude(spare_part_request: SparePartRequest) -> list[str] | None:
    if spare_part_request.engineer and not spare_part_request.engineer.specialty_id:
        return ['engineer']
    return None


def _save_spare_parts(
    *,
    spare_part_request: SparePartRequest,
    parts: Sequence[Mapping[str, Any]] | None = None,
    formset: BaseInlineFormSet | None = None,
) -> None:
    if formset is not None:
        if not formset.is_bound:
            raise ValidationError("بيانات قطع الغيار غير صالحة.")
        if not formset.is_valid():
            raise ValidationError(formset.errors or formset.non_form_errors() or "بيانات قطع الغيار غير صالحة.")
        formset.instance = spare_part_request
        formset.save()
        if not spare_part_request.spare_parts.exists():
            raise ValidationError("يجب إضافة قطعة غيار واحدة على الأقل.")
        return

    if parts is None:
        raise ValidationError("يجب إضافة قطعة غيار واحدة على الأقل.")

    existing_parts_by_id = {part.pk: part for part in spare_part_request.spare_parts.all()}
    for item in parts:
        raw_part = item.get('id')
        part_id = raw_part.pk if isinstance(raw_part, SpareParts) else raw_part
        is_deleted = bool(item.get('DELETE', False))
        part_name = (item.get('part_name') or '').strip()
        quantity = item.get('quantity')

        if is_deleted:
            if part_id is not None and str(part_id).isdigit() and int(part_id) in existing_parts_by_id:
                existing_parts_by_id[int(part_id)].delete()
            continue

        if not part_name and quantity in (None, ''):
            continue

        try:
            quantity_int = int(quantity)
        except (TypeError, ValueError) as exc:
            raise ValidationError({'quantity': "يجب أن تكون الكمية أكبر من صفر."}) from exc

        if quantity_int <= 0:
            raise ValidationError({'quantity': "يجب أن تكون الكمية أكبر من صفر."})

        if part_id is not None and str(part_id).isdigit() and int(part_id) in existing_parts_by_id:
            part = existing_parts_by_id[int(part_id)]
            part.part_name = part_name
            part.quantity = quantity_int
        else:
            part = SpareParts(
                order=spare_part_request,
                part_name=part_name,
                quantity=quantity_int,
            )
        part.full_clean()
        part.save()

    if not spare_part_request.spare_parts.exists():
        raise ValidationError("يجب إضافة قطعة غيار واحدة على الأقل.")


def _lock_and_refresh(instance: models.Model) -> Any:
    """Lock the DB row with SELECT ... FOR UPDATE and refresh fields in place."""
    locked = type(instance).objects.select_for_update().get(pk=instance.pk)
    for field in instance._meta.concrete_fields:
        setattr(instance, field.attname, getattr(locked, field.attname))
    instance._state.fields_cache.clear()
    return instance


def _lock_maintenance_request(maintenance_request: MaintenanceRequest) -> MaintenanceRequest:
    return _lock_and_refresh(maintenance_request)


def _lock_spare_part_request(spare_part_request: SparePartRequest) -> SparePartRequest:
    return _lock_and_refresh(spare_part_request)


def _save_with_duplicate_guard(instance: models.Model, duplicate_message: str) -> None:
    """Validate and save inside a savepoint, converting IntegrityError into ValidationError."""
    try:
        with transaction.atomic():
            instance.full_clean()
            instance.save()
    except IntegrityError as exc:
        raise ValidationError(duplicate_message) from exc


def record_audit_log(
    *,
    user: AbstractBaseUser | None,
    action_type: str,
    instance: models.Model | None,
    old_data: dict[str, Any] | None = None,
    new_data: dict[str, Any] | None = None,
    description: str | None = None,
    request: HttpRequest | None = None,
) -> AuditLog | None:
    """Create an AuditLog entry using the underlying audit log service."""
    return create_audit_log(
        user,
        action_type,
        instance,
        old_data=old_data,
        new_data=new_data,
        description=description,
        request=request,
    )


@transaction.atomic
def maintenance_request_create(
    *,
    actor: AbstractBaseUser,
    description: str,
    required_specialty: Specialty,
    department: Department | None = None,
    priority: str = 'medium',
    request: HttpRequest | None = None,
) -> MaintenanceRequest:
    """Create a pending MaintenanceRequest, enforce department manager rules, log, and notify."""
    permissions = _require_permission(
        actor,
        'can_add_maintenance',
        "عذراً، لا تمتلك صلاحية إضافة طلب صيانة.",
    )
    profile = _get_profile(actor)
    resolved_department = department
    if permissions.can_add_maintenance and permissions.is_department_manager:
        if profile and profile.managing_department:
            resolved_department = profile.managing_department
        else:
            raise ValidationError({
                'department': "يرجى تحديد قسم في ملفك الشخصي أو الاتصال بالدعم الفني.",
                '__all__': "عذراً، لا يمكن تقديم طلب صيانة بدون تحديد قسم. يرجى التأكد من أن لديك قسمًا مرتبطًا في ملفك الشخصي.",
            })

    if resolved_department is None:
        raise ValidationError({'department': "هذا الحقل مطلوب."})

    maintenance_request = MaintenanceRequest(
        description=description,
        requester=actor,
        department=resolved_department,
        required_specialty=required_specialty,
        priority=priority,
        status='pending',
    )
    maintenance_request.full_clean()
    maintenance_request.save()

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_CREATE,
        instance=maintenance_request,
        new_data=serialize_instance(maintenance_request, fields=_MAINTENANCE_CREATE_AUDIT_FIELDS),
        description=f"تم إنشاء طلب الصيانة رقم {maintenance_request.pk}",
        request=request,
    )
    notify_maintenance_needs_acceptance(maintenance_request)
    _schedule_sidebar_counts_invalidation()
    return maintenance_request


@transaction.atomic
def maintenance_request_update(
    *,
    maintenance_request: MaintenanceRequest,
    actor: AbstractBaseUser,
    description: str,
    department: Department,
    required_specialty: Specialty,
    priority: str,
    request: HttpRequest | None = None,
) -> MaintenanceRequest:
    """Update a pending MaintenanceRequest after visibility/permission checks and log changes."""
    maintenance_request = _lock_maintenance_request(maintenance_request)
    if not user_can_view_maintenance_request(actor, maintenance_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب الصيانة هذا.")
    _require_permission(
        actor,
        'can_edit_pending_maintenance',
        "عذراً، لا تمتلك صلاحية تعديل أو حذف طلبات الصيانة المعلقة.",
    )
    _require_pending_status(
        maintenance_request,
        "لا يمكن تعديل أو حذف طلب الصيانة لأنه لم يعد في حالة الانتظار.",
    )

    old_data = serialize_instance(maintenance_request, fields=_MAINTENANCE_UPDATE_AUDIT_FIELDS)
    maintenance_request.description = description
    maintenance_request.department = department
    maintenance_request.required_specialty = required_specialty
    maintenance_request.priority = priority
    maintenance_request.full_clean()
    maintenance_request.save()

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_UPDATE,
        instance=maintenance_request,
        old_data=old_data,
        new_data=serialize_instance(maintenance_request, fields=_MAINTENANCE_UPDATE_AUDIT_FIELDS),
        description=f"تم تعديل طلب الصيانة رقم {maintenance_request.pk}",
        request=request,
    )
    _schedule_sidebar_counts_invalidation()
    return maintenance_request


@transaction.atomic
def maintenance_request_delete(
    *,
    maintenance_request: MaintenanceRequest,
    actor: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> None:
    """Delete a pending MaintenanceRequest after visibility/permission checks and log deletion."""
    maintenance_request = _lock_maintenance_request(maintenance_request)
    if not user_can_view_maintenance_request(actor, maintenance_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب الصيانة هذا.")
    _require_permission(
        actor,
        'can_edit_pending_maintenance',
        "عذراً، لا تمتلك صلاحية تعديل أو حذف طلبات الصيانة المعلقة.",
    )
    _require_pending_status(
        maintenance_request,
        "لا يمكن تعديل أو حذف طلب الصيانة لأنه لم يعد في حالة الانتظار.",
    )

    old_data = serialize_instance(maintenance_request, fields=_MAINTENANCE_UPDATE_AUDIT_FIELDS)
    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_DELETE,
        instance=maintenance_request,
        old_data=old_data,
        description=f"تم حذف طلب الصيانة رقم {maintenance_request.pk}",
        request=request,
    )
    maintenance_request.delete()
    _schedule_sidebar_counts_invalidation()


@transaction.atomic
def maintenance_request_approve(
    *,
    maintenance_request: MaintenanceRequest,
    actor: AbstractBaseUser,
    engineer: Profile | None = None,
    engineer_id: int | str | None = None,
    request: HttpRequest | None = None,
) -> MaintenanceRequest:
    """Approve or reassign a MaintenanceRequest by assigning a technician, logging, and notifying."""
    _require_permission(
        actor,
        'can_approve_maintenance',
        "عذراً، لا تمتلك صلاحية قبول طلبات الصيانة أو تكليف مهندس.",
    )
    maintenance_request = _lock_maintenance_request(maintenance_request)
    if not user_can_view_maintenance_request(actor, maintenance_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب الصيانة هذا.")
    if maintenance_request.status not in ('pending', 'reject_assignment'):
        raise PermissionDenied("لا يمكن قبول أو تكليف طلب صيانة في حالته الحالية.")

    resolved_engineer = engineer
    if resolved_engineer is None:
        if not engineer_id or not str(engineer_id).isdigit():
            raise ValidationError({'assigned_to': "يجب اختيار مهندس لتكليفه بطلب الصيانة."})
        resolved_engineer = (
            Profile.objects.filter(id=int(engineer_id), specialty__isnull=False)
            .select_related('user')
            .first()
        )
        if resolved_engineer is None:
            raise ValidationError({'assigned_to': "المهندس المحدد غير موجود أو لا يملك تخصصاً فنياً."})
    elif resolved_engineer.specialty_id is None:
        raise ValidationError({'assigned_to': "المهندس المحدد لا يملك تخصصاً فنياً."})

    old_data = {
        'status': maintenance_request.status,
        'assigned_technician': maintenance_request.assigned_technician_id,
    }
    maintenance_request.status = 'assigned'
    maintenance_request.assigned_technician = resolved_engineer
    maintenance_request.full_clean()
    maintenance_request.save(update_fields=['status', 'assigned_technician', 'updated_at'])

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_ASSIGN,
        instance=maintenance_request,
        old_data=old_data,
        new_data={'status': maintenance_request.status, 'assigned_technician': resolved_engineer.pk},
        description=f"تم تكليف المهندس {_display_name(resolved_engineer.user)}",
        request=request,
    )
    notify_maintenance_assigned(maintenance_request)
    _schedule_sidebar_counts_invalidation()
    return maintenance_request


@transaction.atomic
def maintenance_request_reject(
    *,
    maintenance_request: MaintenanceRequest,
    actor: AbstractBaseUser,
    cause: str,
    request: HttpRequest | None = None,
) -> MaintenanceRequest:
    """Reject a pending MaintenanceRequest with a required cause, record audit log, and notify."""
    _require_permission(
        actor,
        'can_approve_maintenance',
        "عذراً، لا تمتلك صلاحية رفض طلبات الصيانة.",
    )
    normalized_cause = (cause or '').strip()
    if not normalized_cause:
        raise ValidationError({'cause': "سبب الرفض مطلوب"})
    maintenance_request = _lock_maintenance_request(maintenance_request)
    if not user_can_view_maintenance_request(actor, maintenance_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب الصيانة هذا.")
    _require_pending_status(
        maintenance_request,
        "لا يمكن رفض طلب صيانة لم يعد في حالة الانتظار.",
    )

    old_status = maintenance_request.status
    maintenance_request.status = 'rejected'
    maintenance_request.is_rejected = True
    maintenance_request.cause = normalized_cause
    maintenance_request.rejected_by = actor
    maintenance_request.rejected_reason = normalized_cause
    maintenance_request.rejected_at = timezone.now()
    maintenance_request.full_clean()
    maintenance_request.save(update_fields=[
        'status',
        'is_rejected',
        'cause',
        'rejected_by',
        'rejected_reason',
        'rejected_at',
        'updated_at',
    ])

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_REJECT,
        instance=maintenance_request,
        old_data={'status': old_status},
        new_data={'status': maintenance_request.status, 'cause': normalized_cause, 'rejected_by': actor.pk},
        description=f"تم رفض طلب الصيانة رقم {maintenance_request.pk}. السبب: {normalized_cause}",
        request=request,
    )
    notify_maintenance_rejected(maintenance_request)
    _schedule_sidebar_counts_invalidation()
    return maintenance_request


@transaction.atomic
def maintenance_request_reject_assignment(
    *,
    maintenance_request: MaintenanceRequest,
    actor: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> MaintenanceRequest:
    """Reject an assigned MaintenanceRequest on behalf of the assigned engineer."""
    _require_permission(
        actor,
        'is_engineer',
        "عذراً، لا تمتلك صلاحية بدء تنفيذ طلبات الصيانة.",
    )
    maintenance_request = _lock_maintenance_request(maintenance_request)
    if not user_can_view_maintenance_request(actor, maintenance_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب الصيانة هذا.")
    _check_assigned_status_and_assigned_engineer(maintenance_request, actor)

    old_status = maintenance_request.status
    old_technician = maintenance_request.assigned_technician_id
    maintenance_request.status = 'reject_assignment'
    maintenance_request.assigned_technician = None
    maintenance_request.full_clean()
    maintenance_request.save(update_fields=['status', 'assigned_technician', 'updated_at'])

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_REJECT,
        instance=maintenance_request,
        old_data={'status': old_status, 'assigned_technician': old_technician},
        new_data={'status': maintenance_request.status, 'assigned_technician': None},
        description=f"رفض المهندس {_display_name(actor)} التكليف",
        request=request,
    )
    notify_assignment_rejected(maintenance_request, actor)
    _schedule_sidebar_counts_invalidation()
    return maintenance_request


@transaction.atomic
def maintenance_request_accept_assignment(
    *,
    maintenance_request: MaintenanceRequest,
    actor: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> MaintenanceRequest:
    """Accept an assigned MaintenanceRequest and transition it into active execution."""
    _require_permission(
        actor,
        'is_engineer',
        "عذراً، لا تمتلك صلاحية بدء تنفيذ طلبات الصيانة.",
    )
    maintenance_request = _lock_maintenance_request(maintenance_request)
    if not user_can_view_maintenance_request(actor, maintenance_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب الصيانة هذا.")
    _check_assigned_status_and_assigned_engineer(maintenance_request, actor)

    old_status = maintenance_request.status
    maintenance_request.status = 'accept_assignment_start_progress'
    maintenance_request.full_clean()
    maintenance_request.save(update_fields=['status', 'updated_at'])

    old_data, new_data = status_change_data(old_status, maintenance_request.status)
    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_STATUS_CHANGE,
        instance=maintenance_request,
        old_data=old_data,
        new_data=new_data,
        description=f"قبل المهندس {_display_name(actor)} التكليف وبدأ التنفيذ",
        request=request,
    )
    _schedule_sidebar_counts_invalidation()
    return maintenance_request


@transaction.atomic
def maintenance_request_execute_assignment(
    *,
    maintenance_request: MaintenanceRequest,
    actor: AbstractBaseUser,
    action: str = 'accept_assignment',
    request: HttpRequest | None = None,
) -> MaintenanceRequest:
    """Execute the assigned engineer's accept or reject assignment decision."""
    if action == 'reject_assignment':
        return maintenance_request_reject_assignment(
            maintenance_request=maintenance_request,
            actor=actor,
            request=request,
        )
    return maintenance_request_accept_assignment(
        maintenance_request=maintenance_request,
        actor=actor,
        request=request,
    )


@transaction.atomic
def reset_complete_report_approval(*, report: CompleteReport) -> CompleteReport:
    """Clear prior approval records and rejection state on a CompleteReport."""
    report.approvals.all().delete()
    report.acceptance = 0
    report.status = REPORT_WAITING_STATUS
    report.is_rejected = False
    report.cause = ''
    report.rejected_by = None
    report.rejected_reason = ''
    report.rejected_at = None
    _schedule_sidebar_counts_invalidation()
    return report


@transaction.atomic
def update_maintenance_status_from_complete_report(*, report: CompleteReport) -> MaintenanceRequest:
    """Synchronize the parent MaintenanceRequest status from a CompleteReport's current status."""
    maintenance_request = report.maintenance_request
    if report.status == 'accepted':
        maintenance_request.status = 'completed'
        maintenance_request.completed_at = maintenance_request.completed_at or timezone.now()
        maintenance_request.save(update_fields=['status', 'completed_at', 'updated_at'])
    elif report.status == 'rejected':
        maintenance_request.status = 'completed_report_rejected'
        maintenance_request.save(update_fields=['status', 'updated_at'])
    else:
        maintenance_request.status = MAINTENANCE_REPORT_WAITING_STATUS
        maintenance_request.save(update_fields=['status', 'updated_at'])
    _schedule_sidebar_counts_invalidation()
    return maintenance_request


@transaction.atomic
def complete_report_submit(
    *,
    maintenance_request: MaintenanceRequest,
    actor: AbstractBaseUser,
    complete_report_text: str,
    request: HttpRequest | None = None,
) -> CompleteReport:
    """Create or resubmit a CompleteReport for a MaintenanceRequest and notify approvers."""
    maintenance_request = _lock_maintenance_request(maintenance_request)
    if not user_can_view_maintenance_request(actor, maintenance_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب الصيانة هذا.")
    permissions = _get_user_permissions_or_403(actor)
    profile = _get_profile(actor)
    if not permissions.can_add_achievement_report:
        raise PermissionDenied("عذراً، لا تمتلك صلاحية إضافة تقرير إنجاز.")
    if maintenance_request.assigned_technician != profile:
        raise PermissionDenied("لا يمكن إضافة تقرير إنجاز لطلب غير مسند إليك.")

    report = (
        CompleteReport.objects.select_for_update()
        .filter(maintenance_request=maintenance_request)
        .order_by('-id')
        .first()
    )
    if maintenance_request.status == MAINTENANCE_REPORT_WAITING_STATUS or (
        report is not None and maintenance_request.status != 'completed_report_rejected'
    ):
        raise ValidationError("تم تقديم تقرير إنجاز لهذا الطلب مسبقاً.")
    if maintenance_request.status not in (
        'accept_assignment_start_progress',
        'obtained_parts',
        'completed_report_rejected',
    ):
        raise PermissionDenied("لا يمكن إضافة تقرير إنجاز لهذا الطلب في حالته الحالية.")

    normalized_text = (complete_report_text or '').strip()
    if not normalized_text:
        raise ValidationError({'complete_report': "نص تقرير الإنجاز مطلوب."})

    old_maintenance_status = maintenance_request.status
    if report is None:
        report = CompleteReport(
            maintenance_request=maintenance_request,
            complete_report=normalized_text,
            is_rejected=False,
            cause='',
            acceptance=0,
            status=REPORT_WAITING_STATUS,
        )
        _save_with_duplicate_guard(report, "تم تقديم تقرير إنجاز لهذا الطلب مسبقاً.")
        audit_action = AuditLog.ACTION_CREATE
        old_report_data = None
    else:
        audit_action = AuditLog.ACTION_UPDATE
        old_report_data = serialize_instance(report, fields=_COMPLETE_REPORT_AUDIT_FIELDS)
        report.complete_report = normalized_text
        reset_complete_report_approval(report=report)
        report.full_clean()
        report.save(update_fields=[
            'complete_report',
            'status',
            'is_rejected',
            'cause',
            'rejected_by',
            'rejected_reason',
            'rejected_at',
            'acceptance',
            'updated_at',
        ])

    maintenance_request.status = MAINTENANCE_REPORT_WAITING_STATUS
    maintenance_request.save(update_fields=['status', 'updated_at'])

    record_audit_log(
        user=actor,
        action_type=audit_action,
        instance=report,
        old_data=old_report_data,
        new_data=serialize_instance(report, fields=_COMPLETE_REPORT_AUDIT_FIELDS),
        description=f"تم إرسال تقرير الإنجاز لطلب الصيانة رقم {maintenance_request.pk}",
        request=request,
    )
    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_STATUS_CHANGE,
        instance=maintenance_request,
        old_data={'status': old_maintenance_status},
        new_data={'status': maintenance_request.status},
        description=f"تم تحويل طلب الصيانة رقم {maintenance_request.pk} إلى انتظار تعميد تقرير الإنجاز",
        request=request,
    )
    notify_complete_report_needs_approval(report)
    _schedule_sidebar_counts_invalidation()
    return report


def _resolve_report_target(
    *,
    maintenance_request: MaintenanceRequest | None,
    report: CompleteReport | None,
) -> tuple[MaintenanceRequest, CompleteReport | None]:
    if report is not None:
        if maintenance_request is not None:
            target_maintenance = _lock_maintenance_request(maintenance_request)
        else:
            target_maintenance = MaintenanceRequest.objects.select_for_update().get(
                pk=report.maintenance_request_id,
            )
        locked_report = _lock_and_refresh(report)
        locked_report.maintenance_request = target_maintenance
        return target_maintenance, locked_report
    if maintenance_request is None:
        raise ValidationError("يجب تحديد طلب الصيانة أو تقرير الإنجاز.")
    target_maintenance = _lock_maintenance_request(maintenance_request)
    latest_report = (
        CompleteReport.objects.select_for_update()
        .filter(maintenance_request=target_maintenance)
        .order_by('-id')
        .first()
    )
    if latest_report is not None:
        latest_report.maintenance_request = target_maintenance
    return target_maintenance, latest_report


@transaction.atomic
def complete_report_approve(
    *,
    actor: AbstractBaseUser,
    maintenance_request: MaintenanceRequest | None = None,
    report: CompleteReport | None = None,
    approval_mode: str | None = None,
    request: HttpRequest | None = None,
) -> CompleteReport:
    """Approve the current CompleteReport approval level (normal or delegated) and sync statuses."""
    target_maintenance, target_report = _resolve_report_target(
        maintenance_request=maintenance_request,
        report=report,
    )
    if not user_can_view_maintenance_request(actor, target_maintenance):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب الصيانة هذا.")
    permissions = _get_user_permissions_or_403(actor)
    if target_maintenance.status != MAINTENANCE_REPORT_WAITING_STATUS:
        raise PermissionDenied("عذراً، لا تمتلك الصلاحية للقيام بهذا الإجراء.")
    if target_report is None:
        raise PermissionDenied("لا يوجد تقرير إنجاز مرتبط بهذا الطلب.")

    current_report_level = _get_next_approval_level(
        ApprovalWorkflow.ACHIEVEMENT_REPORT,
        target_report.acceptance,
    )
    requested_approval_mode = _normalize_requested_approval_mode(approval_mode)
    report_authorization = _resolve_approval_level_authorization(
        permissions,
        current_report_level,
        requested_approval_mode,
    )
    if (
        not _can_user_approve_complete_report(target_report, permissions)
        or current_report_level is None
        or not report_authorization['allowed']
    ):
        raise PermissionDenied("لا يمكن تعميد التقرير قبل اكتمال التعميدات السابقة أو بعد تعميدك له.")
    if current_report_level and target_report.approvals.filter(
        approval_level=current_report_level,
    ).exists():
        raise ValidationError("تم تعميد تقرير الإنجاز في هذه المرحلة مسبقاً.")

    old_report_data = {'status': target_report.status, 'acceptance': target_report.acceptance}
    old_maintenance_status = target_maintenance.status
    approval = CompleteReportApproval(
        report=target_report,
        approver=actor,
        approval_level=current_report_level,
        **_approval_record_metadata(report_authorization),
        decision='accepted',
    )
    _save_with_duplicate_guard(approval, "تم تعميد تقرير الإنجاز في هذه المرحلة مسبقاً.")

    target_report.acceptance = max(target_report.acceptance, current_report_level.order_number)
    if _is_workflow_complete(target_report.acceptance, ApprovalWorkflow.ACHIEVEMENT_REPORT):
        target_report.status = 'accepted'
    target_report.full_clean()
    target_report.save(update_fields=['acceptance', 'status', 'updated_at'])
    update_maintenance_status_from_complete_report(report=target_report)

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_APPROVE,
        instance=target_report,
        old_data={**old_report_data, 'maintenance_status': old_maintenance_status},
        new_data={
            'status': target_report.status,
            'acceptance': target_report.acceptance,
            'maintenance_status': target_report.maintenance_request.status,
            'approver': actor.pk,
            'approval_level': current_report_level.pk,
            'approval_mode': report_authorization['approval_mode'],
            'required_job_title': (
                report_authorization['required_job_title'].pk
                if report_authorization['required_job_title']
                else None
            ),
            'delegated_for_job_title': (
                report_authorization['delegated_for_job_title'].pk
                if report_authorization['delegated_for_job_title']
                else None
            ),
        },
        description=f"تم اعتماد تقرير الإنجاز رقم {target_report.pk}",
        request=request,
    )
    notify_delegated_complete_report_approval(target_report, approval)
    if target_report.status == 'accepted':
        target_report.refresh_from_db()
        notify_complete_report_accepted(target_report)
    _schedule_sidebar_counts_invalidation()
    return target_report


@transaction.atomic
def complete_report_reject(
    *,
    actor: AbstractBaseUser,
    cause: str,
    maintenance_request: MaintenanceRequest | None = None,
    report: CompleteReport | None = None,
    approval_mode: str | None = None,
    request: HttpRequest | None = None,
) -> CompleteReport:
    """Reject a CompleteReport at the current approval level with a required cause and notify."""
    target_maintenance, target_report = _resolve_report_target(
        maintenance_request=maintenance_request,
        report=report,
    )
    if not user_can_view_maintenance_request(actor, target_maintenance):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب الصيانة هذا.")
    permissions = _get_user_permissions_or_403(actor)
    if target_maintenance.status != MAINTENANCE_REPORT_WAITING_STATUS:
        raise PermissionDenied("عذراً، لا تمتلك الصلاحية للقيام بهذا الإجراء.")
    if target_report is None:
        raise PermissionDenied("لا يوجد تقرير إنجاز مرتبط بهذا الطلب.")

    current_report_level = _get_next_approval_level(
        ApprovalWorkflow.ACHIEVEMENT_REPORT,
        target_report.acceptance,
    )
    requested_approval_mode = _normalize_requested_approval_mode(approval_mode)
    report_authorization = _resolve_approval_level_authorization(
        permissions,
        current_report_level,
        requested_approval_mode,
    )
    if (
        not _can_user_approve_complete_report(target_report, permissions)
        or current_report_level is None
        or not report_authorization['allowed']
    ):
        raise PermissionDenied("لا يمكنك رفض التقرير في مرحلة التعميد الحالية.")
    if current_report_level and target_report.approvals.filter(
        approval_level=current_report_level,
    ).exists():
        raise ValidationError("تم اتخاذ قرار على تقرير الإنجاز في هذه المرحلة مسبقاً.")

    normalized_cause = (cause or '').strip()
    if not normalized_cause:
        raise ValidationError({'cause': "سبب رفض التقرير مطلوب"})

    old_report_status = target_report.status
    old_maintenance_status = target_maintenance.status
    approval = CompleteReportApproval(
        report=target_report,
        approver=actor,
        approval_level=current_report_level,
        **_approval_record_metadata(report_authorization),
        decision='rejected',
        reason=normalized_cause,
    )
    _save_with_duplicate_guard(approval, "تم اتخاذ قرار على تقرير الإنجاز في هذه المرحلة مسبقاً.")

    target_report.status = 'rejected'
    target_report.is_rejected = True
    target_report.cause = normalized_cause
    target_report.rejected_by = actor
    target_report.rejected_reason = normalized_cause
    target_report.rejected_at = timezone.now()
    target_report.full_clean()
    target_report.save(update_fields=[
        'status',
        'is_rejected',
        'cause',
        'rejected_by',
        'rejected_reason',
        'rejected_at',
        'updated_at',
    ])
    update_maintenance_status_from_complete_report(report=target_report)

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_REJECT,
        instance=target_report,
        old_data={'status': old_report_status, 'maintenance_status': old_maintenance_status},
        new_data={
            'status': target_report.status,
            'maintenance_status': target_report.maintenance_request.status,
            'cause': normalized_cause,
            'rejected_by': actor.pk,
            'approval_level': current_report_level.pk,
            'approval_mode': report_authorization['approval_mode'],
            'required_job_title': (
                report_authorization['required_job_title'].pk
                if report_authorization['required_job_title']
                else None
            ),
            'delegated_for_job_title': (
                report_authorization['delegated_for_job_title'].pk
                if report_authorization['delegated_for_job_title']
                else None
            ),
        },
        description=f"تم رفض تقرير الإنجاز رقم {target_report.pk}. السبب: {normalized_cause}",
        request=request,
    )
    notify_complete_report_rejected(target_report)
    _schedule_sidebar_counts_invalidation()
    return target_report


def update_maintenance_status_from_spare_part_request(
    *,
    spare_part_request: SparePartRequest,
) -> None:
    """Synchronize the parent MaintenanceRequest status from a SparePartRequest status."""
    status_map = {
        'rejected': 'spare_parts_rejected',
        'avaliable_parts_issued': 'obtained_parts',
    }
    maintenance_status = status_map.get(spare_part_request.status, 'awaiting_parts')
    MaintenanceRequest.objects.filter(pk=spare_part_request.maintenance_request_id).update(
        status=maintenance_status,
    )
    _schedule_sidebar_counts_invalidation()


def next_spare_part_status_after_acceptance(*, spare_part_request: SparePartRequest) -> str:
    """Return the next SparePartRequest status after all approval levels complete."""
    if spare_part_request.order_kind == 'purchase_requisition':
        return 'waiting_purchase_accepted_parts'
    return 'issue_available_parts_issued_waiting_confirmation'


@transaction.atomic
def sync_spare_part_request_status(*, spare_part_request: SparePartRequest) -> SparePartRequest:
    """Recompute SparePartRequest status from item acceptance and workflow completion."""
    if hasattr(spare_part_request, '_prefetched_objects_cache'):
        spare_part_request._prefetched_objects_cache.pop('spare_parts', None)

    part_acceptance_state = spare_part_request.is_accepted_all_part_or_some_none()

    if spare_part_request.status == 'rejected':
        pass
    elif part_acceptance_state == -1:
        spare_part_request.status = 'rejected'
    elif _is_workflow_complete(
        spare_part_request.acceptance,
        _get_spare_part_workflow_type(spare_part_request),
    ):
        spare_part_request.status = next_spare_part_status_after_acceptance(
            spare_part_request=spare_part_request,
        )
    else:
        spare_part_request.status = SPARE_PART_WAITING_STATUS

    spare_part_request.save(update_fields=['status', 'acceptance', 'updated_at'])
    update_maintenance_status_from_spare_part_request(spare_part_request=spare_part_request)
    _schedule_sidebar_counts_invalidation()
    return spare_part_request


@transaction.atomic
def reset_spare_part_approval(*, spare_part_request: SparePartRequest) -> SparePartRequest:
    """Clear prior approvals, rejection state, and item acceptance on a SparePartRequest."""
    spare_part_request.approvals.all().delete()
    spare_part_request.acceptance = 0
    spare_part_request.status = SPARE_PART_WAITING_STATUS
    spare_part_request.cause = ''
    spare_part_request.rejected_by = None
    spare_part_request.rejected_reason = ''
    spare_part_request.rejected_at = None
    spare_part_request.spare_parts.update(acceptance=0, is_rejected=False)
    _schedule_sidebar_counts_invalidation()
    return spare_part_request


@transaction.atomic
def spare_part_request_create(
    *,
    maintenance_request: MaintenanceRequest,
    actor: AbstractBaseUser,
    order_kind: str,
    description: str,
    parts: Sequence[Mapping[str, Any]] | None = None,
    formset: BaseInlineFormSet | None = None,
    request: HttpRequest | None = None,
) -> SparePartRequest:
    """Create a SparePartRequest and its SpareParts items, sync status, notify, and log."""
    maintenance_request = _lock_maintenance_request(maintenance_request)
    if not user_can_view_maintenance_request(actor, maintenance_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب الصيانة هذا.")
    _require_permission(
        actor,
        'can_add_spare_parts',
        "عذراً، لا تمتلك صلاحية إضافة طلب قطع غيار.",
    )
    profile = _get_profile(actor)
    if not profile or maintenance_request.assigned_technician != profile:
        raise PermissionDenied("لا يمكن إضافة طلب قطع غيار لطلب صيانة غير مسند إليك.")
    if maintenance_request.status != 'accept_assignment_start_progress':
        raise PermissionDenied("لا يمكن إضافة طلب قطع غيار لهذا الطلب في حالته الحالية.")

    spare_part_request = SparePartRequest(
        maintenance_request=maintenance_request,
        engineer=profile,
        order_kind=order_kind,
        description=description,
        status=SPARE_PART_WAITING_STATUS,
    )
    spare_part_request.full_clean(exclude=_spare_part_clean_exclude(spare_part_request))
    spare_part_request.save()

    _save_spare_parts(
        spare_part_request=spare_part_request,
        parts=parts,
        formset=formset,
    )
    sync_spare_part_request_status(spare_part_request=spare_part_request)
    if spare_part_request.status == SPARE_PART_WAITING_STATUS:
        notify_spare_part_needs_approval(spare_part_request)

    parts_data = [
        {
            'id': part.pk,
            'part_name': part.part_name,
            'quantity': part.quantity,
            'acceptance': part.acceptance,
            'is_rejected': part.is_rejected,
        }
        for part in spare_part_request.spare_parts.all()
    ]
    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_CREATE,
        instance=spare_part_request,
        old_data=None,
        new_data={
            **serialize_instance(spare_part_request, fields=_SPARE_PART_AUDIT_FIELDS),
            'parts': parts_data,
        },
        description=f"تم إنشاء طلب قطع الغيار رقم {spare_part_request.pk}",
        request=request,
    )
    _schedule_sidebar_counts_invalidation()
    return spare_part_request


@transaction.atomic
def spare_part_request_update(
    *,
    spare_part_request: SparePartRequest,
    actor: AbstractBaseUser,
    order_kind: str,
    description: str,
    parts: Sequence[Mapping[str, Any]] | None = None,
    formset: BaseInlineFormSet | None = None,
    request: HttpRequest | None = None,
) -> SparePartRequest:
    """Update or resubmit a pending/rejected SparePartRequest and its items, sync status, notify, and log."""
    spare_part_request = _lock_spare_part_request(spare_part_request)
    if not user_can_view_spare_part_request(actor, spare_part_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب قطع الغيار هذا.")
    _require_permission(
        actor,
        'can_edit_delete_pending_parts',
        "عذراً، لا تمتلك صلاحية تعديل طلبات قطع الغيار المعلقة.",
    )
    _require_spare_part_pending_status(spare_part_request)
    if spare_part_request.engineer != _get_profile(actor):
        raise PermissionDenied("لا يمكن تعديل طلب قطع غيار لم تقم بإنشائه.")
    if (
        spare_part_request.status != 'rejected'
        and spare_part_request.maintenance_request.status != 'awaiting_parts'
    ):
        raise PermissionDenied("لا يمكن تعديل طلب قطع الغيار في حالة طلب الصيانة الحالية.")

    old_data = serialize_instance(spare_part_request, fields=_SPARE_PART_AUDIT_FIELDS)
    old_status = old_data.get('status')
    was_rejected = old_status == 'rejected'

    spare_part_request.order_kind = order_kind
    spare_part_request.description = description
    if was_rejected:
        reset_spare_part_approval(spare_part_request=spare_part_request)

    spare_part_request.full_clean(exclude=_spare_part_clean_exclude(spare_part_request))
    spare_part_request.save()

    _save_spare_parts(
        spare_part_request=spare_part_request,
        parts=parts,
        formset=formset,
    )
    if was_rejected:
        reset_spare_part_approval(spare_part_request=spare_part_request)
        spare_part_request.save(update_fields=[
            'status',
            'acceptance',
            'cause',
            'rejected_by',
            'rejected_reason',
            'rejected_at',
            'updated_at',
        ])

    sync_spare_part_request_status(spare_part_request=spare_part_request)
    if spare_part_request.status == SPARE_PART_WAITING_STATUS:
        notify_spare_part_needs_approval(spare_part_request)

    parts_data = [
        {
            'id': part.pk,
            'part_name': part.part_name,
            'quantity': part.quantity,
            'acceptance': part.acceptance,
            'is_rejected': part.is_rejected,
        }
        for part in spare_part_request.spare_parts.all()
    ]
    description_text = (
        f"تم إعادة إرسال طلب قطع الغيار رقم {spare_part_request.pk}"
        if was_rejected
        else f"تم تعديل طلب قطع الغيار رقم {spare_part_request.pk}"
    )
    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_UPDATE,
        instance=spare_part_request,
        old_data=old_data,
        new_data={
            **serialize_instance(spare_part_request, fields=_SPARE_PART_AUDIT_FIELDS),
            'parts': parts_data,
        },
        description=description_text,
        request=request,
    )
    _schedule_sidebar_counts_invalidation()
    return spare_part_request


@transaction.atomic
def spare_part_request_resubmit(
    *,
    spare_part_request: SparePartRequest,
    actor: AbstractBaseUser,
    order_kind: str,
    description: str,
    parts: Sequence[Mapping[str, Any]] | None = None,
    formset: BaseInlineFormSet | None = None,
    request: HttpRequest | None = None,
) -> SparePartRequest:
    """Resubmit a rejected SparePartRequest after updating its details and items."""
    if spare_part_request.status != 'rejected':
        raise PermissionDenied("يمكن إعادة إرسال طلبات قطع الغيار المرفوضة فقط.")
    return spare_part_request_update(
        spare_part_request=spare_part_request,
        actor=actor,
        order_kind=order_kind,
        description=description,
        parts=parts,
        formset=formset,
        request=request,
    )


@transaction.atomic
def spare_part_request_mark_purchase_available(
    *,
    spare_part_request: SparePartRequest,
    actor: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> SparePartRequest:
    """Mark an approved purchase requisition's spare parts as bought/available."""
    spare_part_request = _lock_spare_part_request(spare_part_request)
    if not user_can_view_spare_part_request(actor, spare_part_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب قطع الغيار هذا.")
    permissions = _get_user_permissions_or_403(actor)
    if spare_part_request.status in ('avaliable_parts_issued', 'rejected'):
        raise PermissionDenied("لا يمكن تنفيذ هذا الإجراء على طلب قطع غيار مكتمل أو مرفوض.")
    if (
        spare_part_request.order_kind != 'purchase_requisition'
        or spare_part_request.status != 'waiting_purchase_accepted_parts'
        or not permissions.can_register_spare_part_available
    ):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية تسجيل توفير القطعة أو الطلب ليس في الحالة المناسبة.")

    old_status = spare_part_request.status
    spare_part_request.status = 'bought_available_parts'
    spare_part_request.full_clean(exclude=_spare_part_clean_exclude(spare_part_request))
    spare_part_request.save(update_fields=['status', 'updated_at'])
    MaintenanceRequest.objects.filter(pk=spare_part_request.maintenance_request_id).update(
        status='awaiting_parts',
    )

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_STATUS_CHANGE,
        instance=spare_part_request,
        old_data={'status': old_status},
        new_data={'status': spare_part_request.status},
        description=f"تم تسجيل توفر قطع الغيار لطلب رقم {spare_part_request.pk}",
        request=request,
    )
    notify_spare_part_ready_to_issue(spare_part_request)
    _schedule_sidebar_counts_invalidation()
    return spare_part_request


@transaction.atomic
def spare_part_request_issue_from_store(
    *,
    spare_part_request: SparePartRequest,
    actor: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> SparePartRequest:
    """Issue approved spare parts from store and move the request to awaiting engineer confirmation."""
    spare_part_request = _lock_spare_part_request(spare_part_request)
    if not user_can_view_spare_part_request(actor, spare_part_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب قطع الغيار هذا.")
    permissions = _get_user_permissions_or_403(actor)
    if spare_part_request.status in ('avaliable_parts_issued', 'rejected'):
        raise PermissionDenied("لا يمكن تنفيذ هذا الإجراء على طلب قطع غيار مكتمل أو مرفوض.")

    workflow_type = _get_spare_part_workflow_type(spare_part_request)
    if (
        spare_part_request.status
        not in ('bought_available_parts', 'issue_available_parts_issued_waiting_confirmation')
        or not _is_workflow_complete(spare_part_request.acceptance, workflow_type)
        or not permissions.can_issue_from_store
    ):
        raise PermissionDenied("لا يمكن صرف القطع قبل اكتمال التعميد أو بدون صلاحية الصرف.")

    old_status = spare_part_request.status
    max_order = _get_workflow_max_order(workflow_type)
    spare_part_request.spare_parts.exclude(is_rejected=True).update(
        acceptance=max_order,
        is_rejected=False,
    )
    spare_part_request.status = 'avaliable_parts_issued_waiting_confirmation'
    spare_part_request.full_clean(exclude=_spare_part_clean_exclude(spare_part_request))
    spare_part_request.save(update_fields=['status', 'updated_at'])
    MaintenanceRequest.objects.filter(pk=spare_part_request.maintenance_request_id).update(
        status='awaiting_parts',
    )

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_STATUS_CHANGE,
        instance=spare_part_request,
        old_data={'status': old_status},
        new_data={'status': spare_part_request.status},
        description=f"تم صرف قطع الغيار لطلب رقم {spare_part_request.pk} بانتظار تأكيد المهندس",
        request=request,
    )
    notify_spare_part_waiting_confirmation(spare_part_request)
    _schedule_sidebar_counts_invalidation()
    return spare_part_request


@transaction.atomic
def spare_part_request_confirm_issuance(
    *,
    spare_part_request: SparePartRequest,
    actor: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> SparePartRequest:
    """Confirm spare part receipt/issuance by the requesting engineer and update maintenance status."""
    spare_part_request = _lock_spare_part_request(spare_part_request)
    if not user_can_view_spare_part_request(actor, spare_part_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب قطع الغيار هذا.")
    permissions = _get_user_permissions_or_403(actor)
    if spare_part_request.status in ('avaliable_parts_issued', 'rejected'):
        raise PermissionDenied("لا يمكن تنفيذ هذا الإجراء على طلب قطع غيار مكتمل أو مرفوض.")

    profile = _get_profile(actor)
    if (
        spare_part_request.status != 'avaliable_parts_issued_waiting_confirmation'
        or spare_part_request.engineer != profile
        or not permissions.can_confirm_issuance
    ):
        raise PermissionDenied("تأكيد الصرف متاح فقط للمهندس طالب القطع وفي الحالة المناسبة.")

    old_status = spare_part_request.status
    spare_part_request.status = 'avaliable_parts_issued'
    spare_part_request.completed_at = timezone.now()
    spare_part_request.full_clean(exclude=_spare_part_clean_exclude(spare_part_request))
    spare_part_request.save(update_fields=['status', 'completed_at', 'updated_at'])
    update_maintenance_status_from_spare_part_request(spare_part_request=spare_part_request)

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_STATUS_CHANGE,
        instance=spare_part_request,
        old_data={'status': old_status},
        new_data={'status': spare_part_request.status, 'completed_at': spare_part_request.completed_at.isoformat()},
        description=f"تم تأكيد استلام قطع الغيار لطلب رقم {spare_part_request.pk}",
        request=request,
    )
    notify_spare_part_issued(spare_part_request)
    _schedule_sidebar_counts_invalidation()
    return spare_part_request


@transaction.atomic
def approve_spare_part_request(
    *,
    spare_part_request: SparePartRequest,
    actor: AbstractBaseUser,
    action: str = 'approve',
    approval_mode: str | None = None,
    request: HttpRequest | None = None,
) -> SparePartRequest:
    """Execute spare part workflow approval or post-approval transition (mark_available, issue, confirm_issuance)."""
    spare_part_request = _lock_spare_part_request(spare_part_request)
    if not user_can_view_spare_part_request(actor, spare_part_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب قطع الغيار هذا.")
    permissions = _get_user_permissions_or_403(actor)
    if spare_part_request.status in ('avaliable_parts_issued', 'rejected'):
        raise PermissionDenied("لا يمكن تنفيذ هذا الإجراء على طلب قطع غيار مكتمل أو مرفوض.")

    if action == 'mark_available':
        return spare_part_request_mark_purchase_available(
            spare_part_request=spare_part_request,
            actor=actor,
            request=request,
        )
    if action == 'issue':
        return spare_part_request_issue_from_store(
            spare_part_request=spare_part_request,
            actor=actor,
            request=request,
        )
    if action == 'confirm_issuance':
        return spare_part_request_confirm_issuance(
            spare_part_request=spare_part_request,
            actor=actor,
            request=request,
        )

    if spare_part_request.status != SPARE_PART_WAITING_STATUS:
        raise PermissionDenied("تعميد طلب قطع الغيار متاح فقط أثناء انتظار التعميد.")

    workflow_type = _get_spare_part_workflow_type(spare_part_request)
    current_level = _get_next_approval_level(workflow_type, spare_part_request.acceptance)
    requested_approval_mode = _normalize_requested_approval_mode(approval_mode)
    authorization = _resolve_approval_level_authorization(
        permissions,
        current_level,
        requested_approval_mode,
    )

    settings = _get_spare_part_approval_settings(spare_part_request)
    permission_name = settings['permission_name']
    if not getattr(permissions, permission_name, False):
        raise PermissionDenied("عذراً، لا تمتلك الصلاحية للقيام بهذا الإجراء.")
    if current_level is None or not authorization['allowed']:
        raise PermissionDenied("لا يمكن تعميد الطلب قبل اكتمال التعميدات السابقة.")
    if current_level and spare_part_request.approvals.filter(
        approval_level=current_level,
    ).exists():
        raise ValidationError("تم تعميد طلب قطع الغيار في هذه المرحلة مسبقاً.")

    old_status = spare_part_request.status
    old_acceptance = spare_part_request.acceptance
    approval = SparePartApproval(
        request=spare_part_request,
        approver=actor,
        approval_level=current_level,
        **_approval_record_metadata(authorization),
        decision='accepted',
    )
    _save_with_duplicate_guard(approval, "تم تعميد طلب قطع الغيار في هذه المرحلة مسبقاً.")

    spare_part_request.acceptance = max(spare_part_request.acceptance, current_level.order_number)
    spare_part_request.spare_parts.exclude(is_rejected=True).update(
        acceptance=spare_part_request.acceptance,
        is_rejected=False,
    )
    sync_spare_part_request_status(spare_part_request=spare_part_request)

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_APPROVE,
        instance=spare_part_request,
        old_data={'status': old_status, 'acceptance': old_acceptance},
        new_data={
            'status': spare_part_request.status,
            'acceptance': spare_part_request.acceptance,
            'approver': actor.pk,
            'approval_level': current_level.pk,
            'approval_mode': authorization['approval_mode'],
            'required_job_title': (
                authorization['required_job_title'].pk
                if authorization['required_job_title']
                else None
            ),
            'delegated_for_job_title': (
                authorization['delegated_for_job_title'].pk
                if authorization['delegated_for_job_title']
                else None
            ),
        },
        description=f"تم تعميد طلب قطع الغيار رقم {spare_part_request.pk}",
        request=request,
    )
    notify_delegated_spare_part_approval(spare_part_request, approval)
    if old_status != spare_part_request.status and spare_part_request.status == 'waiting_purchase_accepted_parts':
        notify_spare_part_purchase_ready(spare_part_request)
    elif (
        old_status != spare_part_request.status
        and spare_part_request.status == 'issue_available_parts_issued_waiting_confirmation'
    ):
        notify_spare_part_ready_to_issue(spare_part_request)
    _schedule_sidebar_counts_invalidation()
    return spare_part_request


@transaction.atomic
def reject_spare_part_request(
    *,
    spare_part_request: SparePartRequest,
    actor: AbstractBaseUser,
    cause: str,
    rejected_part_ids: Sequence[int | str] | None = None,
    approval_mode: str | None = None,
    request: HttpRequest | None = None,
) -> SparePartRequest:
    """Reject an entire SparePartRequest or reject selected items while advancing remaining items."""
    spare_part_request = _lock_spare_part_request(spare_part_request)
    if not user_can_view_spare_part_request(actor, spare_part_request):
        raise PermissionDenied("عذراً، لا تمتلك صلاحية الوصول إلى طلب قطع الغيار هذا.")
    permissions = _get_user_permissions_or_403(actor)
    workflow_type = _get_spare_part_workflow_type(spare_part_request)
    current_level = _get_next_approval_level(workflow_type, spare_part_request.acceptance)
    requested_approval_mode = _normalize_requested_approval_mode(approval_mode)
    authorization = _resolve_approval_level_authorization(
        permissions,
        current_level,
        requested_approval_mode,
    )

    if spare_part_request.status in ('avaliable_parts_issued', 'rejected'):
        raise PermissionDenied("لا يمكن رفض طلب قطع غيار مكتمل أو مرفوض.")
    if spare_part_request.status != SPARE_PART_WAITING_STATUS:
        raise PermissionDenied("رفض طلب قطع الغيار متاح فقط أثناء انتظار التعميد.")

    can_reject = _can_user_approve_spare_part_request(spare_part_request, permissions)
    if not can_reject or current_level is None or not authorization['allowed']:
        raise PermissionDenied("عذراً، لا تمتلك الصلاحية للقيام بهذا الإجراء.")
    if current_level and spare_part_request.approvals.filter(
        approval_level=current_level,
    ).exists():
        raise ValidationError("تم اتخاذ قرار على طلب قطع الغيار في هذه المرحلة مسبقاً.")

    normalized_cause = (cause or '').strip()
    if not normalized_cause:
        raise ValidationError({'cause': "سبب الرفض مطلوب"})

    raw_rejected_ids = [str(part_id).strip() for part_id in (rejected_part_ids or []) if str(part_id).strip()]
    rejected_pks = [int(part_id) for part_id in raw_rejected_ids if part_id.isdigit()]

    old_status = spare_part_request.status
    old_acceptance = spare_part_request.acceptance

    spare_part_request.cause = normalized_cause
    approval = SparePartApproval(
        request=spare_part_request,
        approver=actor,
        approval_level=current_level,
        **_approval_record_metadata(authorization),
        decision='rejected',
        reason=normalized_cause,
    )
    _save_with_duplicate_guard(approval, "تم اتخاذ قرار على طلب قطع الغيار في هذه المرحلة مسبقاً.")

    if raw_rejected_ids:
        order = current_level.order_number if current_level else spare_part_request.acceptance
        spare_part_request.spare_parts.filter(pk__in=rejected_pks).update(is_rejected=True)
        spare_part_request.spare_parts.exclude(pk__in=rejected_pks).update(
            acceptance=max(spare_part_request.acceptance, order),
            is_rejected=False,
        )
        spare_part_request.acceptance = max(spare_part_request.acceptance, order)
        spare_part_request.save(update_fields=['acceptance', 'cause', 'updated_at'])
    else:
        spare_part_request.status = 'rejected'
        spare_part_request.spare_parts.update(is_rejected=True)

    if (
        spare_part_request.spare_parts.exists()
        and not spare_part_request.spare_parts.exclude(is_rejected=True).exists()
    ) or spare_part_request.status == 'rejected':
        spare_part_request.status = 'rejected'
        spare_part_request.rejected_by = actor
        spare_part_request.rejected_reason = normalized_cause
        spare_part_request.rejected_at = timezone.now()
        spare_part_request.save(update_fields=[
            'status',
            'cause',
            'rejected_by',
            'rejected_reason',
            'rejected_at',
            'updated_at',
        ])

    sync_spare_part_request_status(spare_part_request=spare_part_request)
    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_REJECT,
        instance=spare_part_request,
        old_data={'status': old_status, 'acceptance': old_acceptance},
        new_data={
            'status': spare_part_request.status,
            'acceptance': spare_part_request.acceptance,
            'cause': normalized_cause,
            'rejected_part_ids': raw_rejected_ids,
            'rejected_by': actor.pk,
            'approval_level': current_level.pk,
            'approval_mode': authorization['approval_mode'],
            'required_job_title': (
                authorization['required_job_title'].pk
                if authorization['required_job_title']
                else None
            ),
            'delegated_for_job_title': (
                authorization['delegated_for_job_title'].pk
                if authorization['delegated_for_job_title']
                else None
            ),
        },
        description=f"تم رفض {'بعض قطع' if raw_rejected_ids else 'كل قطع'} طلب قطع الغيار رقم {spare_part_request.pk}. السبب: {normalized_cause}",
        request=request,
    )
    if old_status != spare_part_request.status and spare_part_request.status == 'rejected':
        notify_spare_part_rejected(spare_part_request)
    _schedule_sidebar_counts_invalidation()
    return spare_part_request


@transaction.atomic
def mark_notification_as_read(
    *,
    notification: Notification,
    actor: AbstractBaseUser,
) -> Notification:
    """Mark a single notification belonging to actor as read."""
    if notification.recipient_id != getattr(actor, 'pk', None):
        raise PermissionDenied("ليس لديك صلاحية تعديل هذا الإشعار.")
    if not notification.is_read:
        notification.is_read = True
        notification.save(update_fields=['is_read'])
        _schedule_sidebar_counts_invalidation(user_id=actor.pk)
    return notification


@transaction.atomic
def mark_all_notifications_as_read(*, user: AbstractBaseUser) -> int:
    """Mark all unread notifications for user as read and return the updated count."""
    if not user or not user.is_authenticated:
        return 0
    updated_count = Notification.objects.filter(recipient=user, is_read=False).update(is_read=True)
    if updated_count:
        _schedule_sidebar_counts_invalidation(user_id=user.pk)
    return updated_count
