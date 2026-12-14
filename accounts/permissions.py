import copy

from django.contrib.auth.models import Group, Permission, User
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db.models import Prefetch, Q
from django.db.utils import DatabaseError, OperationalError, ProgrammingError

from .models import JobTitlePermission, UserPermissionOverride


SYSTEM_SETUP_PERMISSION = 'accounts.can_manage_system_setup'
AUTH_PERMISSION_FIELD_MAP = {
    'can_manage_system_setup': SYSTEM_SETUP_PERMISSION,
    'can_view_dashboard': 'maintenance.can_view_dashboard',
    'can_view_audit_log': 'accounts.can_view_audit_log',
}

_CACHE_UNSET = object()
_PERMISSION_CACHE_ATTRS = (
    '_role_permissions_cache',
    '_override_sets_cache',
    '_effective_permissions_cache',
    '_all_override_pairs_cache',
)


def clear_user_permission_cache(user):
    if user is None:
        return
    for attr in _PERMISSION_CACHE_ATTRS:
        if hasattr(user, attr):
            try:
                delattr(user, attr)
            except AttributeError:
                pass


def _user_has_auth_perm(user, auth_permission):
    if not user or not user.is_authenticated or not getattr(user, 'is_active', True):
        return False
    if user.is_superuser:
        return True
    prefetched = getattr(user, '_prefetched_objects_cache', {})
    if 'user_permissions' in prefetched and 'groups' in prefetched:
        groups = list(user.groups.all())
        if all('permissions' in getattr(group, '_prefetched_objects_cache', {}) for group in groups):
            app_label, _, codename = auth_permission.partition('.')
            for perm in user.user_permissions.all():
                if perm.content_type.app_label == app_label and perm.codename == codename:
                    return True
            for group in groups:
                for perm in group.permissions.all():
                    if perm.content_type.app_label == app_label and perm.codename == codename:
                        return True
            return False
    return user.has_perm(auth_permission)


def get_permission_field_names():
    return tuple(
        field.name
        for field in JobTitlePermission._meta.fields
        if field.get_internal_type() == 'BooleanField'
    )


def get_permission_field_metadata():
    return [
        {
            'name': field.name,
            'label': field.verbose_name,
        }
        for field in JobTitlePermission._meta.fields
        if field.get_internal_type() == 'BooleanField'
    ]


def get_user_role_permissions(user):
    if not user or not user.is_authenticated:
        return None
    cached = getattr(user, '_role_permissions_cache', _CACHE_UNSET)
    if cached is not _CACHE_UNSET:
        return cached
    try:
        role_permissions = user.profile.job_title.permissions
    except (AttributeError, ObjectDoesNotExist):
        role_permissions = None
    setattr(user, '_role_permissions_cache', role_permissions)
    return role_permissions


def _get_user_override_pairs(user):
    if not user or not user.is_authenticated:
        return frozenset()
    cached = getattr(user, '_all_override_pairs_cache', _CACHE_UNSET)
    if cached is not _CACHE_UNSET:
        return cached
    prefetched = getattr(user, '_prefetched_objects_cache', {})
    if 'permission_overrides' in prefetched:
        pairs = frozenset(
            (override.permission_name, override.action)
            for override in user.permission_overrides.all()
        )
    else:
        pairs = frozenset(
            UserPermissionOverride.objects.filter(user=user).values_list('permission_name', 'action')
        )
    setattr(user, '_all_override_pairs_cache', pairs)
    return pairs


def get_user_permission_override_sets(user):
    if not user or not user.is_authenticated:
        return set(), set()
    cached = getattr(user, '_override_sets_cache', _CACHE_UNSET)
    if cached is not _CACHE_UNSET:
        return set(cached[0]), set(cached[1])
    allowed_permissions = set(get_permission_field_names())
    grants = set()
    denies = set()
    try:
        overrides = _get_user_override_pairs(user)
    except (DatabaseError, OperationalError, ProgrammingError):
        return grants, denies
    for permission_name, action in overrides:
        if permission_name not in allowed_permissions:
            continue
        if action == UserPermissionOverride.ACTION_GRANT:
            grants.add(permission_name)
        elif action == UserPermissionOverride.ACTION_DENY:
            denies.add(permission_name)
    setattr(user, '_override_sets_cache', (frozenset(grants), frozenset(denies)))
    return grants, denies


def user_permission_is_denied(user, permission_name):
    _, denied_permissions = get_user_permission_override_sets(user)
    return permission_name in denied_permissions


def user_permission_override_matches(user, permission_name, action):
    if not user or not user.is_authenticated:
        return False
    try:
        return (permission_name, action) in _get_user_override_pairs(user)
    except (DatabaseError, OperationalError, ProgrammingError):
        return False


def get_effective_permissions(user):
    is_authenticated = bool(user and user.is_authenticated)
    if is_authenticated:
        cached = getattr(user, '_effective_permissions_cache', _CACHE_UNSET)
        if cached is not _CACHE_UNSET:
            return cached
    role_permissions = get_user_role_permissions(user)
    permissions = copy.copy(role_permissions) if role_permissions else JobTitlePermission()
    permissions._effective_user = user
    allowed_permissions = set(get_permission_field_names())

    granted_permissions, denied_permissions = get_user_permission_override_sets(user)
    if is_authenticated:
        for field_name, auth_permission in AUTH_PERMISSION_FIELD_MAP.items():
            if field_name not in denied_permissions and _user_has_auth_perm(user, auth_permission):
                setattr(permissions, field_name, True)

    for permission_name in granted_permissions:
        if permission_name in allowed_permissions:
            setattr(permissions, permission_name, True)
    for permission_name in denied_permissions:
        if permission_name in allowed_permissions:
            setattr(permissions, permission_name, False)
    if is_authenticated:
        setattr(user, '_effective_permissions_cache', permissions)
    return permissions


def user_can_manage_system_setup(user):
    if not user or not user.is_authenticated:
        return False
    return bool(get_effective_permissions(user).can_manage_system_setup)


def user_has_role_permission(user, role_field, auth_permission=None):
    if not user or not user.is_authenticated:
        return False
    permissions = get_effective_permissions(user)
    if permissions.can_manage_system_setup:
        return True
    if permissions and getattr(permissions, role_field, False):
        return True
    return bool(
        auth_permission
        and not user_permission_is_denied(user, role_field)
        and _user_has_auth_perm(user, auth_permission)
    )


def user_has_any_role_permission(user, *role_fields):
    return any(user_has_role_permission(user, role_field) for role_field in role_fields)


def get_system_setup_permissions():
    return {
        'permission': SYSTEM_SETUP_PERMISSION,
        'role_field': 'can_manage_system_setup',
        'display_name': 'Superuser / مسؤول تهيئة النظام',
    }


def get_system_setup_admin_users(exclude_user=None, exclude_job_title=None):
    queryset = (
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
        .select_related('profile', 'profile__job_title', 'profile__job_title__permissions')
        .prefetch_related(
            'permission_overrides',
            Prefetch('user_permissions', queryset=Permission.objects.select_related('content_type')),
            Prefetch(
                'groups',
                queryset=Group.objects.prefetch_related(
                    Prefetch('permissions', queryset=Permission.objects.select_related('content_type'))
                ),
            ),
        )
    )
    if exclude_user is not None:
        queryset = queryset.exclude(pk=exclude_user.pk)
    if exclude_job_title is not None:
        queryset = queryset.exclude(profile__job_title=exclude_job_title)
    return [
        candidate
        for candidate in queryset.distinct()
        if user_can_manage_system_setup(candidate)
    ]


def ensure_at_least_one_system_admin_exists(exclude_user=None, exclude_job_title=None):
    if not get_system_setup_admin_users(exclude_user=exclude_user, exclude_job_title=exclude_job_title):
        raise PermissionDenied("لا يمكن إزالة آخر مسؤول تهيئة للنظام.")


def require_system_setup_permission(request):
    if not user_can_manage_system_setup(request.user):
        raise PermissionDenied("ليس لديك صلاحية إدارة تهيئة النظام.")


def user_can_manage_backups(user):
    if not user or not user.is_authenticated:
        return False
    if user_has_role_permission(user, 'can_manage_backups'):
        return True
    return bool(user.is_superuser and not user_permission_is_denied(user, 'can_manage_backups'))


def require_backup_permission(request, message=None):
    if not user_can_manage_backups(request.user):
        raise PermissionDenied(message or "ليس لديك صلاحية إدارة النسخ الاحتياطية.")


def require_role_permission(request, role_field, message=None, auth_permission=None):
    if not user_has_role_permission(request.user, role_field, auth_permission=auth_permission):
        raise PermissionDenied(message or "ليس لديك صلاحية الوصول إلى هذه الصفحة.")


def require_any_role_permission(request, *role_fields, message=None):
    if not user_has_any_role_permission(request.user, *role_fields):
        raise PermissionDenied(message or "ليس لديك صلاحية الوصول إلى هذه الصفحة.")
