from django.db.models import Q, QuerySet

from accounts.models import Profile

from .models import Building, Department, Floor


def building_list(*, q: str = '', ordering: str = '') -> QuerySet[Building]:
    """Return filtered and ordered Building queryset."""
    queryset = Building.objects.all()
    if q:
        queryset = queryset.filter(Q(name__icontains=q) | Q(description__icontains=q))
    ordering_map = {
        'name': 'name',
        '-name': '-name',
        'newest': '-id',
        'oldest': 'id',
    }
    return queryset.order_by(ordering_map.get(ordering, 'name'))


def floor_list(*, q: str = '', building_id: str = '', ordering: str = '') -> QuerySet[Floor]:
    """Return filtered and ordered Floor queryset."""
    queryset = Floor.objects.select_related('building')
    if q:
        queryset = queryset.filter(Q(name__icontains=q) | Q(description__icontains=q))
    if building_id.isdigit():
        queryset = queryset.filter(building_id=int(building_id))
    ordering_map = {
        'name': 'name',
        '-name': '-name',
        'building': 'building__name',
        'newest': '-id',
        'oldest': 'id',
    }
    return queryset.order_by(ordering_map.get(ordering, 'building__name'), 'name')


def department_list(
    *,
    q: str = '',
    building_id: str = '',
    floor_id: str = '',
    manager_id: str = '',
    ordering: str = '',
) -> QuerySet[Department]:
    """Return filtered and ordered Department queryset."""
    queryset = Department.objects.select_related(
        'floor',
        'floor__building',
        'managed_by',
        'managed_by__user',
    )
    if q:
        queryset = queryset.filter(
            Q(name__icontains=q)
            | Q(floor__name__icontains=q)
            | Q(floor__building__name__icontains=q)
        )
    if building_id.isdigit():
        queryset = queryset.filter(floor__building_id=int(building_id))
    if floor_id.isdigit():
        queryset = queryset.filter(floor_id=int(floor_id))
    if manager_id.isdigit():
        queryset = queryset.filter(managed_by__id=int(manager_id))
    ordering_map = {
        'name': 'name',
        '-name': '-name',
        'building': 'floor__building__name',
        'floor': 'floor__name',
        'manager': 'managed_by__user__first_name',
        'newest': '-id',
        'oldest': 'id',
    }
    return queryset.distinct().order_by(ordering_map.get(ordering, 'name'), 'name')


def building_options_list() -> list[Building]:
    """Return all buildings ordered by name for filter dropdowns."""
    return list(Building.objects.order_by('name'))


def floor_options_list() -> list[Floor]:
    """Return all floors with related buildings ordered for filter dropdowns."""
    return list(Floor.objects.select_related('building').order_by('building__name', 'name'))


def department_manager_options_list() -> list[Profile]:
    """Return profiles assigned as department managers ordered for filter dropdowns."""
    return list(
        Profile.objects.filter(managing_department__isnull=False)
        .select_related('user', 'managing_department')
        .order_by('user__first_name', 'user__last_name', 'user__username')
    )
