from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpRequest

from accounts.audit_log_service import create_audit_log, serialize_instance
from accounts.models import AuditLog, Profile

from .models import Building, Department, Floor


def _log_setup_change(
    *,
    user: AbstractBaseUser,
    action_type: str,
    instance: Building | Floor | Department,
    old_data: dict | None = None,
    new_data: dict | None = None,
    request: HttpRequest | None = None,
) -> None:
    verb_map = {
        AuditLog.ACTION_CREATE: 'إنشاء',
        AuditLog.ACTION_UPDATE: 'تعديل',
        AuditLog.ACTION_DELETE: 'حذف',
    }
    verb = verb_map[action_type]
    create_audit_log(
        user,
        action_type,
        instance,
        old_data=old_data,
        new_data=new_data,
        description=f"تم {verb} {instance._meta.verbose_name}: {instance}",
        request=request,
    )


@transaction.atomic
def building_create(
    *,
    name: str,
    description: str | None = None,
    user: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> Building:
    """Create a Building after model validation and record an audit log entry."""
    building = Building(name=name, description=description)
    building.full_clean()
    building.save()
    _log_setup_change(
        user=user,
        action_type=AuditLog.ACTION_CREATE,
        instance=building,
        new_data=serialize_instance(building),
        request=request,
    )
    return building


@transaction.atomic
def building_update(
    *,
    building: Building,
    name: str,
    description: str | None = None,
    user: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> Building:
    """Update a Building after model validation and record an audit log entry."""
    old_data = serialize_instance(building)
    building.name = name
    building.description = description
    building.full_clean()
    building.save()
    _log_setup_change(
        user=user,
        action_type=AuditLog.ACTION_UPDATE,
        instance=building,
        old_data=old_data,
        new_data=serialize_instance(building),
        request=request,
    )
    return building


@transaction.atomic
def building_delete(
    *,
    building: Building,
    user: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> None:
    """Delete a Building if it has no linked floors, recording an audit log entry."""
    if building.floors.exists():
        raise ValidationError("لا يمكن حذف هذا المبنى لأنه مرتبط بأقسام في المستشفى.")
    old_data = serialize_instance(building)
    _log_setup_change(
        user=user,
        action_type=AuditLog.ACTION_DELETE,
        instance=building,
        old_data=old_data,
        request=request,
    )
    building.delete()


@transaction.atomic
def floor_create(
    *,
    building: Building,
    name: str,
    description: str | None = None,
    user: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> Floor:
    """Create a Floor after model validation and record an audit log entry."""
    floor = Floor(building=building, name=name, description=description)
    floor.full_clean()
    floor.save()
    _log_setup_change(
        user=user,
        action_type=AuditLog.ACTION_CREATE,
        instance=floor,
        new_data=serialize_instance(floor),
        request=request,
    )
    return floor


@transaction.atomic
def floor_update(
    *,
    floor: Floor,
    building: Building,
    name: str,
    description: str | None = None,
    user: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> Floor:
    """Update a Floor after model validation and record an audit log entry."""
    old_data = serialize_instance(floor)
    floor.building = building
    floor.name = name
    floor.description = description
    floor.full_clean()
    floor.save()
    _log_setup_change(
        user=user,
        action_type=AuditLog.ACTION_UPDATE,
        instance=floor,
        old_data=old_data,
        new_data=serialize_instance(floor),
        request=request,
    )
    return floor


@transaction.atomic
def floor_delete(
    *,
    floor: Floor,
    user: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> None:
    """Delete a Floor if it has no linked departments, recording an audit log entry."""
    if floor.departments.exists():
        raise ValidationError("لا يمكن حذف هذا الطابق لأنه مرتبط بأقسام في المستشفى.")
    old_data = serialize_instance(floor)
    _log_setup_change(
        user=user,
        action_type=AuditLog.ACTION_DELETE,
        instance=floor,
        old_data=old_data,
        request=request,
    )
    floor.delete()


@transaction.atomic
def department_create(
    *,
    floor: Floor,
    name: str,
    rooms_count: int | None = None,
    beds_count: int | None = None,
    bathrooms_count: int | None = None,
    user: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> Department:
    """Create a Department after model validation and record an audit log entry."""
    department = Department(
        floor=floor,
        name=name,
        rooms_count=rooms_count,
        beds_count=beds_count,
        bathrooms_count=bathrooms_count,
    )
    department.full_clean()
    department.save()
    _log_setup_change(
        user=user,
        action_type=AuditLog.ACTION_CREATE,
        instance=department,
        new_data=serialize_instance(department),
        request=request,
    )
    return department


@transaction.atomic
def department_update(
    *,
    department: Department,
    floor: Floor,
    name: str,
    rooms_count: int | None = None,
    beds_count: int | None = None,
    bathrooms_count: int | None = None,
    user: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> Department:
    """Update a Department after model validation and record an audit log entry."""
    old_data = serialize_instance(department)
    department.floor = floor
    department.name = name
    department.rooms_count = rooms_count
    department.beds_count = beds_count
    department.bathrooms_count = bathrooms_count
    department.full_clean()
    department.save()
    _log_setup_change(
        user=user,
        action_type=AuditLog.ACTION_UPDATE,
        instance=department,
        old_data=old_data,
        new_data=serialize_instance(department),
        request=request,
    )
    return department


@transaction.atomic
def department_delete(
    *,
    department: Department,
    user: AbstractBaseUser,
    request: HttpRequest | None = None,
) -> None:
    """Delete a Department if no profile manages it, recording an audit log entry."""
    if Profile.objects.filter(managing_department=department).exists():
        raise ValidationError("لا يمكن حذف هذا القسم لأنه مرتبط بملفات تعريف المستخدمين.")
    old_data = serialize_instance(department)
    _log_setup_change(
        user=user,
        action_type=AuditLog.ACTION_DELETE,
        instance=department,
        old_data=old_data,
        request=request,
    )
    department.delete()
