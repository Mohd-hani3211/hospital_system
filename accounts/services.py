from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.models import AbstractBaseUser, User
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import Q
from django.http import HttpRequest
from django.utils import timezone

from hospital_units.models import Department
from maintenance.models import (
    CompleteReportApproval,
    SparePartApproval,
    SparePartRequest,
    complete_report as CompleteReport,
)

from .audit_log_service import (
    create_audit_log,
    get_client_ip,
    now_iso,
    serialize_instance,
    serialize_value,
    status_change_data,
)
from .backup_service import (
    BackupFile,
    apply_staged_backup,
    create_database_backup,
    decrypt_and_stage_backup,
    delete_backup_file,
    format_size,
    get_backup_path,
    get_backup_root,
    is_valid_backup_filename,
    list_backups,
)
from .forms import APPROVAL_FORM_WORKFLOWS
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
    SYSTEM_SETUP_PERMISSION,
    clear_user_permission_cache,
    ensure_at_least_one_system_admin_exists,
    get_user_role_permissions,
    user_can_manage_backups,
    user_can_manage_system_setup,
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

_UNSET = object()

_USER_AUDIT_FIELDS = ['username', 'first_name', 'last_name', 'email', 'is_active']
_PROFILE_AUDIT_FIELDS = ['job_title', 'specialty', 'managing_department', 'employee_id', 'phone_number']

__all__ = [
    'APPROVAL_HIERARCHY_WORKFLOWS',
    'BackupFile',
    'add_approval_level',
    'backup_create',
    'backup_delete',
    'backup_record_download',
    'change_user_password',
    'create_audit_log',
    'create_database_backup',
    'delete_backup_file',
    'employee_create',
    'employee_delete',
    'employee_toggle_active',
    'employee_update',
    'ensure_sequential_approval_levels',
    'format_size',
    'get_backup_path',
    'get_backup_root',
    'get_client_ip',
    'is_valid_backup_filename',
    'job_title_create',
    'job_title_delete',
    'job_title_permissions_update',
    'list_backups',
    'log_user_login',
    'log_user_logout',
    'login_user',
    'logout_user',
    'now_iso',
    'record_audit_log',
    'remove_last_approval_level',
    'save_approval_hierarchy_assignments',
    'serialize_instance',
    'serialize_value',
    'specialty_create',
    'specialty_delete',
    'specialty_update',
    'status_change_data',
    'sync_legacy_approval_fields',
    'system_settings_update',
    'user_permission_overrides_update',
]


def _display_name(user: AbstractBaseUser) -> str:
    full_name = user.get_full_name() if hasattr(user, 'get_full_name') else ''
    return full_name or getattr(user, 'username', str(user))


def _serialize_employee_payload(*, user: User, profile: Profile | None) -> dict[str, dict[str, Any]]:
    return {
        'user': serialize_instance(user, fields=_USER_AUDIT_FIELDS),
        'profile': serialize_instance(profile, fields=_PROFILE_AUDIT_FIELDS),
    }


def _get_approval_workflow_config(*, workflow_type: str) -> dict[str, Any]:
    for config in APPROVAL_HIERARCHY_WORKFLOWS:
        if config['workflow_type'] == workflow_type:
            return config
    raise ValidationError("نوع مسار التعميد غير صحيح.")


def _approval_level_removal_error(*, level: ApprovalLevel, config: dict[str, Any]) -> str | None:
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


def _candidate_admin_user_ids() -> set[int]:
    return set(
        User.objects.filter(is_active=True)
        .filter(
            Q(profile__job_title__permissions__can_manage_system_setup=True)
            | Q(
                permission_overrides__permission_name='can_manage_system_setup',
                permission_overrides__action=UserPermissionOverride.ACTION_GRANT,
            )
            | Q(user_permissions__codename='can_manage_system_setup')
            | Q(groups__permissions__codename='can_manage_system_setup')
            | Q(is_superuser=True)
        )
        .values_list('pk', flat=True)
        .distinct()
    )


def _lock_candidate_admin_users(*, include_user_id: int | None = None) -> dict[int, User]:
    """Lock active system admin candidate User rows in pk order without outer joins."""
    user_ids = _candidate_admin_user_ids()
    if include_user_id is not None:
        user_ids.add(include_user_id)
    if not user_ids:
        return {}
    return {
        user.pk: user
        for user in User.objects.select_for_update().filter(pk__in=user_ids).order_by('pk')
    }


def _lock_user_for_mutation(*, employee: User) -> User:
    locked_users = _lock_candidate_admin_users(include_user_id=employee.pk)
    return locked_users.get(employee.pk) or User.objects.select_for_update().get(pk=employee.pk)


def _save_user_record(user: User) -> None:
    user.full_clean()
    try:
        with transaction.atomic():
            user.save()
    except IntegrityError as exc:
        raise ValidationError({'username': "اسم المستخدم مسجل مسبقاً."}) from exc


def _save_profile_record(profile: Profile) -> None:
    profile.full_clean()
    try:
        with transaction.atomic():
            profile.save()
    except IntegrityError as exc:
        if (
            profile.employee_id
            and Profile.objects.filter(employee_id=profile.employee_id).exclude(pk=profile.pk).exists()
        ):
            raise ValidationError({'employee_id': "الرقم الوظيفي مسجل مسبقاً."}) from exc
        if (
            profile.managing_department_id
            and Profile.objects.filter(managing_department_id=profile.managing_department_id)
            .exclude(pk=profile.pk)
            .exists()
        ):
            raise ValidationError({'managing_department': "هذا القسم لديه بالفعل رئيس قسم معين."}) from exc
        raise ValidationError("حدث تعارض في بيانات الموظف. يرجى المحاولة مرة أخرى.") from exc


def _will_user_manage_system_setup_after_profile_change(
    *,
    employee: User,
    new_job_title: JobTitle | None,
) -> bool:
    can_manage = bool(
        new_job_title is not None
        and JobTitlePermission.objects.filter(
            job_title=new_job_title,
            can_manage_system_setup=True,
        ).exists()
    )
    if employee.has_perm(SYSTEM_SETUP_PERMISSION):
        can_manage = True
    system_setup_overrides = set(
        UserPermissionOverride.objects.filter(
            user=employee,
            permission_name='can_manage_system_setup',
        ).values_list('action', flat=True)
    )
    if UserPermissionOverride.ACTION_GRANT in system_setup_overrides:
        can_manage = True
    if UserPermissionOverride.ACTION_DENY in system_setup_overrides:
        can_manage = False
    return can_manage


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
def employee_create(
    *,
    username: str,
    password: str,
    first_name: str = '',
    last_name: str = '',
    email: str = '',
    is_active: bool = True,
    job_title: JobTitle | None = None,
    specialty: Specialty | None = None,
    managing_department: Department | None = None,
    phone_number: str = '',
    employee_id: str | None = None,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> User:
    """Create a User and linked Profile after validation, recording an audit log."""
    if not password:
        raise ValidationError({'password': "كلمة المرور مطلوبة"})

    user = User(
        username=username,
        first_name=first_name,
        last_name=last_name,
        email=email,
        is_active=is_active,
    )
    user.set_password(password)
    _save_user_record(user)

    profile = Profile(
        user=user,
        job_title=job_title,
        specialty=specialty,
        managing_department=managing_department,
        phone_number=phone_number,
        employee_id=employee_id,
    )
    _save_profile_record(profile)

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_CREATE,
        instance=user,
        new_data=_serialize_employee_payload(user=user, profile=profile),
        description=f"تم إنشاء الموظف {_display_name(user)}",
        request=request,
    )
    return user


@transaction.atomic
def employee_update(
    *,
    employee: User,
    username: str,
    first_name: str = '',
    last_name: str = '',
    email: str = '',
    password: str | None = None,
    is_active: bool | None = None,
    job_title: JobTitle | None = None,
    specialty: Specialty | None = None,
    managing_department: Department | None = None,
    phone_number: str = '',
    employee_id: str | None = None,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> User:
    """Update an employee's User and Profile with system admin guard and audit log."""
    original_employee = employee
    employee = _lock_user_for_mutation(employee=employee)
    profile = Profile.objects.select_for_update().filter(user=employee).first()
    old_payload = _serialize_employee_payload(user=employee, profile=profile)

    old_can_manage = user_can_manage_system_setup(employee)
    new_can_manage = _will_user_manage_system_setup_after_profile_change(
        employee=employee,
        new_job_title=job_title,
    )
    target_is_active = employee.is_active if is_active is None else is_active
    if old_can_manage and (not new_can_manage or not target_is_active):
        ensure_at_least_one_system_admin_exists(exclude_user=employee)

    employee.username = username
    employee.first_name = first_name
    employee.last_name = last_name
    employee.email = email
    if is_active is not None:
        employee.is_active = is_active
    if password:
        employee.set_password(password)
    _save_user_record(employee)

    if profile is None:
        profile = Profile(user=employee)
    profile.user = employee
    profile.job_title = job_title
    profile.specialty = specialty
    profile.managing_department = managing_department
    profile.phone_number = phone_number
    profile.employee_id = employee_id
    _save_profile_record(profile)
    if original_employee is not employee and hasattr(original_employee, '_state'):
        original_employee._state.fields_cache.pop('profile', None)
    clear_user_permission_cache(original_employee)
    clear_user_permission_cache(employee)
    if actor is not None and getattr(actor, 'pk', None) == employee.pk:
        if actor is not employee and hasattr(actor, '_state'):
            actor._state.fields_cache.pop('profile', None)
        clear_user_permission_cache(actor)

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_UPDATE,
        instance=employee,
        old_data=old_payload,
        new_data=_serialize_employee_payload(user=employee, profile=profile),
        description=f"تم تعديل بيانات الموظف {_display_name(employee)}",
        request=request,
    )
    return employee


@transaction.atomic
def employee_delete(
    *,
    employee: User,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> None:
    """Delete an employee after verifying at least one system admin remains."""
    employee = _lock_user_for_mutation(employee=employee)
    old_data = serialize_instance(employee, fields=_USER_AUDIT_FIELDS)
    if user_can_manage_system_setup(employee):
        ensure_at_least_one_system_admin_exists(exclude_user=employee)

    description = f"تم حذف الموظف {_display_name(employee)}"
    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_DELETE,
        instance=employee,
        old_data=old_data,
        description=description,
        request=request,
    )
    employee.delete()


@transaction.atomic
def employee_toggle_active(
    *,
    employee: User,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> User:
    """Toggle an employee's active flag with self/admin guards and audit log."""
    if actor is not None and employee == actor:
        raise ValidationError("لا يمكنك تغيير حالة حسابك من هذه الصفحة.")
    original_employee = employee
    employee = _lock_user_for_mutation(employee=employee)
    if employee.is_active and user_can_manage_system_setup(employee):
        ensure_at_least_one_system_admin_exists(exclude_user=employee)

    old_data = {'is_active': employee.is_active}
    employee.is_active = not employee.is_active
    employee.save(update_fields=['is_active'])
    clear_user_permission_cache(original_employee)
    clear_user_permission_cache(employee)

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_STATUS_CHANGE,
        instance=employee,
        old_data=old_data,
        new_data={'is_active': employee.is_active},
        description=f"تم {'تفعيل' if employee.is_active else 'تعطيل'} حساب {_display_name(employee)}",
        request=request,
    )
    return employee


@transaction.atomic
def change_user_password(
    *,
    user: User,
    new_password: str,
    old_password: str | None = None,
    request: HttpRequest | None = None,
) -> User:
    """Change a user's password, refresh session auth hash if requested, and log the change."""
    if old_password is not None and not user.check_password(old_password):
        raise ValidationError({'old_password': "كلمة المرور القديمة غير صحيحة."})
    if not new_password or len(new_password) < 4:
        raise ValidationError({'new_password': "كلمة المرور الجديدة يجب أن تكون 4 أحرف على الأقل."})

    user.set_password(new_password)
    user.save(update_fields=['password'])
    if request is not None:
        update_session_auth_hash(request, user)

    record_audit_log(
        user=user,
        action_type=AuditLog.ACTION_PASSWORD_CHANGE,
        instance=user,
        new_data={'changed_at': now_iso()},
        description="قام المستخدم بتغيير كلمة المرور الخاصة به.",
        request=request,
    )
    return user


@transaction.atomic
def user_permission_overrides_update(
    *,
    employee: User,
    grant_permissions: Iterable[str],
    deny_permissions: Iterable[str],
    manageable_permission_names: Iterable[str] | None = None,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> list[UserPermissionOverride]:
    """Sync per-user grant/deny permission overrides with admin retention guard and audit log."""
    if actor is not None and employee == actor:
        raise ValidationError("لا يمكنك تعديل صلاحيات حسابك من هذه الصفحة.")
    original_employee = employee
    employee = _lock_user_for_mutation(employee=employee)
    list(UserPermissionOverride.objects.select_for_update().filter(user=employee).order_by('pk'))

    grant_list = list(dict.fromkeys(grant_permissions))
    deny_list = list(dict.fromkeys(deny_permissions))
    grant_set = set(grant_list)
    deny_set = set(deny_list)

    if grant_set & deny_set:
        raise ValidationError("لا يمكن منح وسحب نفس الصلاحية لنفس المستخدم في نفس الوقت.")

    role_permissions = get_user_role_permissions(employee)
    role_has_system_setup = bool(role_permissions and role_permissions.can_manage_system_setup)
    auth_has_system_setup = employee.has_perm(SYSTEM_SETUP_PERMISSION)
    will_have_system_setup = bool(
        (role_has_system_setup or auth_has_system_setup or 'can_manage_system_setup' in grant_set)
        and 'can_manage_system_setup' not in deny_set
    )
    if user_can_manage_system_setup(employee) and not will_have_system_setup:
        ensure_at_least_one_system_admin_exists(exclude_user=employee)

    old_data = list(
        UserPermissionOverride.objects.filter(user=employee).values('permission_name', 'action')
    )

    overrides_qs = UserPermissionOverride.objects.filter(user=employee)
    if manageable_permission_names is not None:
        overrides_qs = overrides_qs.filter(permission_name__in=set(manageable_permission_names))
    overrides_qs.delete()

    to_create: list[UserPermissionOverride] = []
    for action, permission_names in (
        (UserPermissionOverride.ACTION_GRANT, grant_list),
        (UserPermissionOverride.ACTION_DENY, deny_list),
    ):
        for permission_name in permission_names:
            override = UserPermissionOverride(
                user=employee,
                permission_name=permission_name,
                action=action,
            )
            override.full_clean()
            to_create.append(override)

    try:
        with transaction.atomic():
            created = UserPermissionOverride.objects.bulk_create(to_create)
    except IntegrityError as exc:
        raise ValidationError("حدث تعارض أثناء تحديث الصلاحيات الخاصة. يرجى المحاولة مرة أخرى.") from exc
    clear_user_permission_cache(original_employee)
    clear_user_permission_cache(employee)
    new_data = list(
        UserPermissionOverride.objects.filter(user=employee).values('permission_name', 'action')
    )
    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_UPDATE,
        instance=employee,
        old_data={'permission_overrides': old_data},
        new_data={'permission_overrides': new_data},
        description=f"تم تعديل الصلاحيات الخاصة بالمستخدم {_display_name(employee)}",
        request=request,
    )
    return created


@transaction.atomic
def job_title_create(
    *,
    title_name: str,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> JobTitle:
    """Create a JobTitle after validation and record an audit log entry."""
    job_title = JobTitle(title_name=title_name)
    job_title.full_clean()
    try:
        with transaction.atomic():
            job_title.save()
    except IntegrityError as exc:
        raise ValidationError({'title_name': "يوجد مسمى وظيفي آخر بنفس الاسم."}) from exc

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_CREATE,
        instance=job_title,
        new_data=serialize_instance(job_title),
        description=f"تم إنشاء المسمى الوظيفي {job_title.title_name}",
        request=request,
    )
    return job_title


@transaction.atomic
def job_title_delete(
    *,
    job_title: JobTitle,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> None:
    """Delete a JobTitle after profile, approval level, and admin guards with audit log."""
    job_title = JobTitle.objects.select_for_update().get(pk=job_title.pk)
    permissions = JobTitlePermission.objects.select_for_update().filter(job_title=job_title).first()
    if job_title.job_titles_profiles.exists():
        raise ValidationError("لا يمكن حذف المسمى الوظيفي لأنه مرتبط بملفات تعريف المستخدمين.")
    if job_title.approval_levels.exists():
        raise ValidationError("لا يمكن حذف المسمى الوظيفي لأنه مستخدم في مراحل التعميد.")
    if permissions is not None and permissions.can_manage_system_setup:
        _lock_candidate_admin_users()
        ensure_at_least_one_system_admin_exists(exclude_job_title=job_title)

    old_data = serialize_instance(job_title)
    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_DELETE,
        instance=job_title,
        old_data=old_data,
        description=f"تم حذف المسمى الوظيفي {job_title.title_name}",
        request=request,
    )
    job_title.delete()


@transaction.atomic
def job_title_permissions_update(
    *,
    job_title: JobTitle,
    title_name: str,
    permissions_data: Mapping[str, Any],
    delegations_by_workflow: Mapping[str, Sequence[int | str]] | None = None,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> JobTitlePermission:
    """Update JobTitle name, JobTitlePermission flags, and approval delegations with admin guard."""
    job_title = JobTitle.objects.select_for_update().get(pk=job_title.pk)
    normalized_name = (title_name or '').strip()
    if not normalized_name:
        raise ValidationError({'job_title_name': "اسم المسمى الوظيفي مطلوب."})
    if JobTitle.objects.filter(title_name__iexact=normalized_name).exclude(pk=job_title.pk).exists():
        raise ValidationError({'job_title_name': "يوجد مسمى وظيفي آخر بنفس الاسم."})

    permissions = JobTitlePermission.objects.select_for_update().filter(job_title=job_title).first()
    if permissions is None:
        try:
            with transaction.atomic():
                permissions, _ = JobTitlePermission.objects.get_or_create(job_title=job_title)
        except IntegrityError:
            permissions = JobTitlePermission.objects.get(job_title=job_title)
        permissions = JobTitlePermission.objects.select_for_update().get(pk=permissions.pk)
    old_data = serialize_instance(permissions)
    old_job_title_name = job_title.title_name
    old_can_manage_system_setup = permissions.can_manage_system_setup

    if job_title.title_name != normalized_name:
        job_title.title_name = normalized_name
        job_title.full_clean()
        try:
            with transaction.atomic():
                job_title.save(update_fields=['title_name'])
        except IntegrityError as exc:
            raise ValidationError({'job_title_name': "يوجد مسمى وظيفي آخر بنفس الاسم."}) from exc

    editable_field_names = {
        field.name
        for field in JobTitlePermission._meta.fields
        if field.name not in {'id', 'job_title'}
    }
    for field_name, value in permissions_data.items():
        if field_name in editable_field_names:
            setattr(permissions, field_name, value)

    normalized_delegations_map: dict[str, list[int]] = {}
    for config in APPROVAL_FORM_WORKFLOWS:
        workflow_type = config['workflow_type']
        approve_field = config['approve_field']
        order_field = config['order_field']
        delegation_field = config['delegation_field']

        current_level = ApprovalLevel.objects.filter(
            workflow_type=workflow_type,
            job_title=job_title,
        ).first()
        has_approval_permission = bool(
            getattr(permissions, approve_field) or permissions.is_department_manager
        )
        if permissions.is_department_manager:
            setattr(permissions, approve_field, True)

        if not has_approval_permission:
            if current_level is not None:
                raise ValidationError({
                    approve_field: (
                        "لا يمكن تعطيل صلاحية التعميد لهذا المسمى لأنه مسؤول عن مستوى تعميد. "
                        "يرجى تعديل إعدادات التعميدات أولاً."
                    ),
                })
            setattr(permissions, order_field, None)
            raw_delegations: Sequence[int | str] | None = []
        else:
            order = getattr(permissions, order_field)
            if order in ('', None):
                if current_level is not None:
                    raise ValidationError({
                        order_field: (
                            "لا يمكن إزالة مستوى التعميد من هذه الصفحة. "
                            "يرجى تعديل إعدادات التعميدات أولاً."
                        ),
                    })
                setattr(permissions, order_field, None)
            else:
                order_int = int(order)
                setattr(permissions, order_field, order_int)
                duplicate = (
                    ApprovalLevel.objects.filter(workflow_type=workflow_type, order_number=order_int)
                    .exclude(job_title=job_title)
                    .select_related('job_title')
                    .first()
                )
                if duplicate:
                    raise ValidationError({
                        order_field: f"المستوى {order_int} مخصص مسبقاً للمسمى الوظيفي {duplicate.job_title}.",
                    })

            if delegations_by_workflow is not None:
                raw_delegations = delegations_by_workflow.get(workflow_type)
            elif delegation_field in permissions_data:
                raw_delegations = permissions_data.get(delegation_field) or []
            else:
                raw_delegations = None

        if raw_delegations is not None:
            valid_level_ids = set(
                ApprovalLevel.objects.filter(workflow_type=workflow_type).values_list('pk', flat=True)
            )
            normalized_ids: list[int] = []
            for selected_level_id in raw_delegations:
                level_id = int(selected_level_id)
                if level_id not in valid_level_ids:
                    raise ValidationError({delegation_field: "مرحلة التفويض المحددة غير موجودة."})
                normalized_ids.append(level_id)
            normalized_delegations_map[workflow_type] = normalized_ids
            setattr(permissions, config['legacy_bypass_field'], bool(normalized_ids))
            setattr(permissions, config['legacy_max_field'], None)

    if old_can_manage_system_setup and not permissions.can_manage_system_setup:
        _lock_candidate_admin_users()
        ensure_at_least_one_system_admin_exists(exclude_job_title=job_title)

    permissions.full_clean()
    try:
        with transaction.atomic():
            permissions.save()
    except IntegrityError as exc:
        raise ValidationError("حدث تعارض أثناء حفظ صلاحيات المسمى الوظيفي. يرجى المحاولة مرة أخرى.") from exc

    for config in APPROVAL_FORM_WORKFLOWS:
        workflow_type = config['workflow_type']
        order = getattr(permissions, config['order_field'])
        if order:
            selected_level = ApprovalLevel.objects.filter(
                workflow_type=workflow_type,
                order_number=order,
            ).first()
            if selected_level is not None and selected_level.job_title_id == job_title.id:
                setattr(permissions, config['order_field'], selected_level.order_number)

        if workflow_type in normalized_delegations_map:
            ApprovalDelegation.objects.filter(
                source_job_title=job_title,
                approval_level__workflow_type=workflow_type,
            ).delete()
            delegations_to_create = []
            for level_id in normalized_delegations_map[workflow_type]:
                delegation = ApprovalDelegation(source_job_title=job_title, approval_level_id=level_id)
                delegation.full_clean()
                delegations_to_create.append(delegation)
            try:
                with transaction.atomic():
                    ApprovalDelegation.objects.bulk_create(delegations_to_create)
            except IntegrityError as exc:
                raise ValidationError("حدث تعارض أثناء حفظ تفويضات التعميد. يرجى المحاولة مرة أخرى.") from exc

    new_data = serialize_instance(permissions)
    audit_old_data = old_data
    if old_job_title_name != job_title.title_name:
        audit_old_data = {**old_data, 'job_title_name': old_job_title_name}
        new_data = {**new_data, 'job_title_name': job_title.title_name}

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_UPDATE,
        instance=permissions,
        old_data=audit_old_data,
        new_data=new_data,
        description=f"تم تعديل صلاحيات المسمى الوظيفي {job_title.title_name}",
        request=request,
    )
    clear_user_permission_cache(actor)
    if request is not None and getattr(request, 'user', None) is not None:
        clear_user_permission_cache(request.user)
    return permissions


@transaction.atomic
def specialty_create(
    *,
    name: str,
    description: str | None = None,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> Specialty:
    """Create a Specialty after validation and record an audit log entry."""
    specialty = Specialty(name=name, description=description)
    specialty.full_clean()
    specialty.save()

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_CREATE,
        instance=specialty,
        new_data=serialize_instance(specialty),
        description=f"تم إنشاء التخصص {specialty.name}",
        request=request,
    )
    return specialty


@transaction.atomic
def specialty_update(
    *,
    specialty: Specialty,
    name: str,
    description: str | None = None,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> Specialty:
    """Update a Specialty after validation and record an audit log entry."""
    old_data = serialize_instance(specialty)
    specialty.name = name
    specialty.description = description
    specialty.full_clean()
    specialty.save()

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_UPDATE,
        instance=specialty,
        old_data=old_data,
        new_data=serialize_instance(specialty),
        description=f"تم تعديل التخصص {specialty.name}",
        request=request,
    )
    return specialty


@transaction.atomic
def specialty_delete(
    *,
    specialty: Specialty,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> None:
    """Delete a Specialty if no profile references it, recording an audit log entry."""
    if specialty.profile_set.exists():
        raise ValidationError("لا يمكن حذف هذا التخصص لأنه مرتبط بملفات تعريف المستخدمين.")

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_DELETE,
        instance=specialty,
        old_data=serialize_instance(specialty),
        description=f"تم حذف التخصص {specialty.name}",
        request=request,
    )
    specialty.delete()


def ensure_sequential_approval_levels(
    *,
    workflow_type: str,
    levels: Sequence[ApprovalLevel] | None = None,
) -> None:
    """Verify that ApprovalLevel order_number values start at 1 and are sequential."""
    if levels is None:
        levels = list(ApprovalLevel.objects.filter(workflow_type=workflow_type).order_by('order_number'))
    expected = list(range(1, len(levels) + 1))
    actual = [level.order_number for level in levels]
    if actual != expected:
        raise ValidationError("يجب أن تكون أرقام مستويات التعميد متسلسلة وتبدأ من 1.")


@transaction.atomic
def sync_legacy_approval_fields(*, workflow_type: str) -> None:
    """Synchronize legacy JobTitlePermission approval flags and orders with ApprovalLevel rows."""
    config = _get_approval_workflow_config(workflow_type=workflow_type)
    levels = list(
        ApprovalLevel.objects.select_for_update()
        .filter(workflow_type=workflow_type)
        .order_by('order_number')
    )
    assigned_orders = {
        level.job_title_id: level.order_number
        for level in levels
    }

    list(
        JobTitlePermission.objects.select_for_update()
        .filter(**{f"{config['order_field']}__isnull": False})
        .exclude(job_title_id__in=assigned_orders.keys())
        .order_by('pk')
    )
    JobTitlePermission.objects.filter(
        **{f"{config['order_field']}__isnull": False}
    ).exclude(
        job_title_id__in=assigned_orders.keys()
    ).update(**{config['order_field']: None})

    for job_title_id, order_number in assigned_orders.items():
        permissions, _ = JobTitlePermission.objects.get_or_create(job_title_id=job_title_id)
        JobTitlePermission.objects.filter(pk=permissions.pk).update(
            **{
                config['approve_field']: True,
                config['order_field']: order_number,
            }
        )


@transaction.atomic
def save_approval_hierarchy_assignments(
    *,
    assignments: Mapping[str | int, int | str | None],
) -> None:
    """Validate and update job title assignments across all configured approval levels."""
    for config in APPROVAL_HIERARCHY_WORKFLOWS:
        workflow_type = config['workflow_type']
        levels = list(
            ApprovalLevel.objects.select_for_update()
            .filter(workflow_type=workflow_type)
            .order_by('order_number')
        )
        ensure_sequential_approval_levels(workflow_type=workflow_type, levels=levels)
        selected_job_title_ids: list[int] = []
        for level in levels:
            if level.pk in assignments:
                job_title_id = assignments.get(level.pk)
            elif str(level.pk) in assignments:
                job_title_id = assignments.get(str(level.pk))
            else:
                job_title_id = assignments.get(f"level_{level.pk}_job_title")
            if not job_title_id:
                raise ValidationError(
                    f"يجب تحديد المسمى الوظيفي للمستوى {level.order_number} في {config['title']}."
                )
            if not str(job_title_id).isdigit():
                raise ValidationError("المسمى الوظيفي المحدد غير موجود.")
            selected_job_title_ids.append(int(job_title_id))

        if len(selected_job_title_ids) != len(set(selected_job_title_ids)):
            raise ValidationError(
                f"لا يمكن تكرار نفس المسمى الوظيفي في أكثر من مستوى داخل {config['title']}."
            )

        existing_job_title_ids = set(
            JobTitle.objects.select_for_update()
            .filter(pk__in=selected_job_title_ids)
            .order_by('pk')
            .values_list('pk', flat=True)
        )
        if len(existing_job_title_ids) != len(set(selected_job_title_ids)):
            raise ValidationError("المسمى الوظيفي المحدد غير موجود.")

        changed_levels = [
            (level, job_title_id)
            for level, job_title_id in zip(levels, selected_job_title_ids)
            if level.job_title_id != job_title_id
        ]
        if changed_levels:
            try:
                with transaction.atomic():
                    if len(changed_levels) > 1:
                        for level, _ in changed_levels:
                            ApprovalLevel.objects.filter(pk=level.pk).update(
                                workflow_type=f'__swap_{level.pk}'
                            )
                    now = timezone.now()
                    for level, job_title_id in changed_levels:
                        ApprovalLevel.objects.filter(pk=level.pk).update(
                            workflow_type=workflow_type,
                            job_title_id=job_title_id,
                            updated_at=now,
                        )
                        level.workflow_type = workflow_type
                        level.job_title_id = job_title_id
                        level.updated_at = now
                    for level, _ in changed_levels:
                        level.full_clean()
            except IntegrityError as exc:
                raise ValidationError(
                    f"لا يمكن تكرار نفس المسمى الوظيفي في أكثر من مستوى داخل {config['title']}."
                ) from exc
        sync_legacy_approval_fields(workflow_type=workflow_type)


@transaction.atomic
def add_approval_level(*, workflow_type: str, job_title_id: int | str | None) -> int:
    """Append a new sequential ApprovalLevel to a workflow and sync legacy fields."""
    config = _get_approval_workflow_config(workflow_type=workflow_type)
    if not job_title_id:
        raise ValidationError("يجب اختيار المسمى الوظيفي للمستوى الجديد.")
    if not str(job_title_id).isdigit():
        raise ValidationError("المسمى الوظيفي المحدد غير موجود.")

    job_title = JobTitle.objects.select_for_update().filter(pk=int(job_title_id)).first()
    if job_title is None:
        raise ValidationError("المسمى الوظيفي المحدد غير موجود.")

    existing_levels = list(
        ApprovalLevel.objects.select_for_update()
        .filter(workflow_type=workflow_type)
        .order_by('order_number')
    )
    ensure_sequential_approval_levels(workflow_type=workflow_type, levels=existing_levels)
    if any(level.job_title_id == job_title.pk for level in existing_levels):
        raise ValidationError(f"المسمى الوظيفي {job_title.title_name} مستخدم مسبقاً في {config['title']}.")

    last_level = existing_levels[-1] if existing_levels else None
    new_order = last_level.order_number + 1 if last_level else 1
    level = ApprovalLevel(
        workflow_type=workflow_type,
        order_number=new_order,
        job_title=job_title,
    )
    level.full_clean()
    try:
        with transaction.atomic():
            level.save()
    except IntegrityError as exc:
        if ApprovalLevel.objects.filter(workflow_type=workflow_type, job_title=job_title).exists():
            raise ValidationError(
                f"المسمى الوظيفي {job_title.title_name} مستخدم مسبقاً في {config['title']}."
            ) from exc
        raise ValidationError(
            f"حدث تعارض أثناء إضافة مستوى التعميد في {config['title']}. يرجى المحاولة مرة أخرى."
        ) from exc
    sync_legacy_approval_fields(workflow_type=workflow_type)
    return new_order


@transaction.atomic
def remove_last_approval_level(*, workflow_type: str) -> int:
    """Remove the last ApprovalLevel in a workflow if safe and sync legacy fields."""
    config = _get_approval_workflow_config(workflow_type=workflow_type)
    levels = list(
        ApprovalLevel.objects.select_for_update()
        .filter(workflow_type=workflow_type)
        .order_by('-order_number')
    )
    last_level = levels[0] if levels else None
    if last_level is None:
        raise ValidationError("لا توجد مستويات تعميد يمكن حذفها.")

    error_message = _approval_level_removal_error(level=last_level, config=config)
    if error_message:
        raise ValidationError(error_message)

    removed_order = last_level.order_number
    ApprovalDelegation.objects.filter(approval_level=last_level).delete()
    last_level.delete()
    sync_legacy_approval_fields(workflow_type=workflow_type)
    return removed_order


MAX_LOGO_FILE_SIZE_BYTES = 2 * 1024 * 1024
MAX_LOGO_DIMENSION_PX = 4096
MAX_LOGO_PIXELS = 16_777_216
ALLOWED_LOGO_FORMATS = {'PNG', 'JPEG', 'WEBP'}


def _validate_system_logo(logo_file: Any) -> None:
    """Validate uploaded system logo size, format, dimensions, and image integrity."""
    from PIL import Image, UnidentifiedImageError

    file_size = getattr(logo_file, 'size', None)
    if file_size is not None and file_size > MAX_LOGO_FILE_SIZE_BYTES:
        raise ValidationError({'logo': "حجم ملف الشعار يجب ألا يتجاوز 2 ميجابايت."})

    try:
        if hasattr(logo_file, 'seek'):
            logo_file.seek(0)
        if file_size is None and hasattr(logo_file, 'read'):
            data = logo_file.read()
            if len(data) > MAX_LOGO_FILE_SIZE_BYTES:
                raise ValidationError({'logo': "حجم ملف الشعار يجب ألا يتجاوز 2 ميجابايت."})
            if hasattr(logo_file, 'seek'):
                logo_file.seek(0)

        with Image.open(logo_file) as img:
            image_format = (img.format or '').upper()
            width, height = img.size
            img.verify()
    except ValidationError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise ValidationError({'logo': "ملف الشعار غير صالح. يرجى رفع صورة سليمة بصيغة PNG أو JPEG أو WEBP."}) from exc
    finally:
        if hasattr(logo_file, 'seek'):
            try:
                logo_file.seek(0)
            except Exception:
                pass

    if image_format not in ALLOWED_LOGO_FORMATS:
        raise ValidationError({'logo': "صيغة الشعار غير مدعومة. الصيغ المسموح بها: PNG، JPEG، WEBP."})
    if width <= 0 or height <= 0 or width > MAX_LOGO_DIMENSION_PX or height > MAX_LOGO_DIMENSION_PX or (width * height) > MAX_LOGO_PIXELS:
        raise ValidationError({'logo': "أبعاد صورة الشعار تتجاوز الحد المسموح (4096×4096 بكسل)."})


def _schedule_logo_deletion(*, storage: Any, file_name: str) -> None:
    if not storage or not file_name:
        return

    def _delete_orphaned_logo() -> None:
        if storage.exists(file_name):
            storage.delete(file_name)

    transaction.on_commit(_delete_orphaned_logo)


@transaction.atomic
def system_settings_update(
    *,
    settings_obj: SystemSettings | None = None,
    system_name: str,
    organization_name: str = '',
    logo: Any = _UNSET,
    phone: str = '',
    email: str = '',
    address: str = '',
    footer_text: str = '',
    maintenance_policy_notes: str = '',
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> SystemSettings:
    """Update the singleton SystemSettings record after validation and record an audit log."""
    target = settings_obj or SystemSettings.get_solo()
    old_data = serialize_instance(target)
    old_logo_name = target.logo.name if target.logo else ''
    old_logo_storage = target.logo.storage if target.logo else None

    target.system_name = system_name
    target.organization_name = organization_name
    if logo is not _UNSET:
        if logo in (None, False, ''):
            target.logo = None
        else:
            is_unchanged_committed = bool(
                getattr(logo, '_committed', False)
                and getattr(logo, 'name', '')
                and getattr(logo, 'name', '') == old_logo_name
            )
            if not is_unchanged_committed:
                _validate_system_logo(logo)
            target.logo = logo
    target.phone = phone
    target.email = email
    target.address = address
    target.footer_text = footer_text
    target.maintenance_policy_notes = maintenance_policy_notes
    target.full_clean()
    target.save()

    new_logo_name = target.logo.name if target.logo else ''
    if old_logo_name and old_logo_name != new_logo_name:
        _schedule_logo_deletion(storage=old_logo_storage, file_name=old_logo_name)

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_UPDATE,
        instance=target,
        old_data=old_data,
        new_data=serialize_instance(target),
        description="تم تخصيص إعدادات النظام العامة.",
        request=request,
    )
    return target


def log_user_login(
    *,
    user: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> AuditLog | None:
    """Record a login AuditLog entry for the authenticated user."""
    return record_audit_log(
        user=user,
        action_type=AuditLog.ACTION_LOGIN,
        instance=user,
        new_data={'username': getattr(user, 'username', ''), 'login_at': now_iso()},
        description="تم تسجيل الدخول إلى النظام.",
        request=request,
    )


def log_user_logout(
    *,
    user: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> AuditLog | None:
    """Record a logout AuditLog entry for the user."""
    return record_audit_log(
        user=user,
        action_type=AuditLog.ACTION_LOGOUT,
        instance=user,
        new_data={'username': getattr(user, 'username', ''), 'logout_at': now_iso()},
        description="تم تسجيل الخروج من النظام.",
        request=request,
    )


def login_user(
    *,
    username: str,
    password: str,
    request: HttpRequest | None = None,
) -> AbstractBaseUser:
    """Authenticate a user, attach the session if request is provided, and log login."""
    user = authenticate(request, username=username, password=password)
    if user is None:
        raise ValidationError("اسم المستخدم أو كلمة المرور غير صحيحة.")
    if request is not None:
        login(request, user)
    log_user_login(user=user, request=request)
    return user


def logout_user(
    *,
    user: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> None:
    """Log user logout and clear the session if request is provided."""
    log_user_logout(user=user, request=request)
    if request is not None:
        logout(request)


def _require_backup_actor(actor: AbstractBaseUser | None) -> AbstractBaseUser:
    if actor is None or not user_can_manage_backups(actor):
        raise PermissionDenied("ليس لديك صلاحية إدارة أو استعادة النسخ الاحتياطية.")
    return actor


def _log_backup_restore_attempt(
    *,
    actor: AbstractBaseUser | None,
    filename: str,
    status: str,
    description: str,
    safety_backup: str | None = None,
    error: str | None = None,
    request: HttpRequest | None = None,
) -> None:
    log_user = None
    if actor is not None and getattr(actor, 'pk', None):
        log_user = User.objects.filter(pk=actor.pk).first()
    payload: dict[str, Any] = {
        'operation': 'backup_restore',
        'status': status,
        'filename': filename,
    }
    if safety_backup:
        payload['safety_backup'] = safety_backup
    if error:
        payload['error'] = error
    record_audit_log(
        user=log_user,
        action_type=AuditLog.ACTION_STATUS_CHANGE,
        instance=None,
        new_data=payload,
        description=description,
        request=request,
    )


def backup_create(
    *,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> Path:
    """Create an encrypted database backup file and record an AuditLog entry."""
    _require_backup_actor(actor)
    backup_path = create_database_backup()
    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_BACKUP_CREATE,
        instance=None,
        new_data={'filename': backup_path.name, 'size_bytes': backup_path.stat().st_size, 'encrypted': True},
        description=f"تم إنشاء نسخة احتياطية مشفرة: {backup_path.name}",
        request=request,
    )
    return backup_path


def backup_record_download(
    *,
    filename: str,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> Path | None:
    """Resolve an existing backup path and record a download AuditLog entry if found."""
    _require_backup_actor(actor)
    backup_path = get_backup_path(filename)
    if backup_path is None:
        return None
    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_BACKUP_DOWNLOAD,
        instance=None,
        new_data={'filename': backup_path.name, 'size_bytes': backup_path.stat().st_size},
        description=f"تم تحميل نسخة احتياطية: {backup_path.name}",
        request=request,
    )
    return backup_path


def backup_delete(
    *,
    filename: str,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> bool:
    """Validate, delete a database backup file, and record an AuditLog entry."""
    _require_backup_actor(actor)
    backup_path = get_backup_path(filename)
    if backup_path is None:
        raise ValidationError("النسخة الاحتياطية غير موجودة أو غير صالحة.")

    size_bytes = backup_path.stat().st_size
    backup_name = backup_path.name
    if not delete_backup_file(backup_name):
        raise ValidationError("تعذر حذف النسخة الاحتياطية.")

    record_audit_log(
        user=actor,
        action_type=AuditLog.ACTION_BACKUP_DELETE,
        instance=None,
        old_data={'filename': backup_name, 'size_bytes': size_bytes},
        description=f"تم حذف نسخة احتياطية: {backup_name}",
        request=request,
    )
    return True


def backup_restore(
    *,
    filename: str,
    actor: AbstractBaseUser | None = None,
    request: HttpRequest | None = None,
) -> Path:
    """Verify AEAD signature, validate backup in staging, snapshot current DB, and restore atomically."""
    _require_backup_actor(actor)

    backup_path = get_backup_path(filename)
    if backup_path is None:
        reason = "النسخة الاحتياطية غير موجودة أو اسم الملف غير صالح."
        _log_backup_restore_attempt(
            actor=actor,
            filename=filename,
            status='failed',
            description=f"فشلت استعادة النسخة الاحتياطية ({filename}): {reason}",
            error=reason,
            request=request,
        )
        raise ValidationError(reason)

    staged_path: Path | None = None
    safety_backup_name: str | None = None
    try:
        payload_kind, staged_path = decrypt_and_stage_backup(backup_path=backup_path)

        safety_path = create_database_backup(protected_paths=(backup_path,))
        safety_backup_name = safety_path.name

        apply_staged_backup(payload_kind=payload_kind, staged_path=staged_path)
    except ValidationError as exc:
        reason = '; '.join(exc.messages)
        _log_backup_restore_attempt(
            actor=actor,
            filename=backup_path.name,
            status='failed',
            description=f"فشلت استعادة النسخة الاحتياطية ({backup_path.name}): {reason}",
            safety_backup=safety_backup_name,
            error=reason,
            request=request,
        )
        raise
    except Exception as exc:
        reason = f"فشلت عملية الاستعادة وتم التراجع تلقائياً: {exc}"
        _log_backup_restore_attempt(
            actor=actor,
            filename=backup_path.name,
            status='failed',
            description=f"فشلت استعادة النسخة الاحتياطية ({backup_path.name}): {reason}",
            safety_backup=safety_backup_name,
            error=str(exc),
            request=request,
        )
        raise ValidationError(reason) from exc
    finally:
        if staged_path is not None:
            staged_path.unlink(missing_ok=True)

    cache.delete('hmms_system_settings')
    _log_backup_restore_attempt(
        actor=actor,
        filename=backup_path.name,
        status='success',
        description=f"تمت استعادة النسخة الاحتياطية بنجاح: {backup_path.name}",
        safety_backup=safety_backup_name,
        request=request,
    )
    return backup_path
