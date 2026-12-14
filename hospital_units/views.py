from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import redirect
from django.views.generic import CreateView, DeleteView, ListView, UpdateView

from accounts.permissions import user_has_any_role_permission, user_has_role_permission

from . import selectors, services
from .forms import BuildingForm, DepartmentForm, FloorForm
from .models import Building, Department, Floor


def _get_filter_value(params, key):
    return (params.get(key) or '').strip()


def _has_admin_filters(params):
    return any(value for key, value in params.items() if key != 'page' and value)


def _query_string_without_page(params):
    query = params.copy()
    query.pop('page', None)
    return query.urlencode()


def _remove_filter_url(request, *keys):
    query = request.GET.copy()
    query.pop('page', None)
    for key in keys:
        query.pop(key, None)
    query_string = query.urlencode()
    return f"{request.path}?{query_string}" if query_string else request.path


def _append_applied_filter(filters, request, key, label, value_label):
    if _get_filter_value(request.GET, key):
        filters.append({
            'label': label,
            'value': value_label,
            'remove_url': _remove_filter_url(request, key),
        })


def _label_from_queryset(queryset, value, fallback='', attr_name=None):
    if not value:
        return fallback
    for obj in queryset:
        if str(obj.pk) == str(value):
            return str(getattr(obj, attr_name, obj)) if attr_name else str(obj)
    return fallback or value


def _attach_validation_error_to_form(form, exc: ValidationError) -> None:
    if hasattr(exc, 'message_dict'):
        for field, messages_list in exc.message_dict.items():
            target_field = field if field in form.fields else None
            for msg in messages_list:
                form.add_error(target_field, msg)
        return
    for msg in exc.messages:
        form.add_error(None, msg)


NAME_ORDERING_FILTER_LABELS = {
    'name': 'الاسم تصاعدياً',
    '-name': 'الاسم تنازلياً',
    'newest': 'الأحدث أولاً',
    'oldest': 'الأقدم أولاً',
}

FLOOR_ORDERING_FILTER_LABELS = {
    **NAME_ORDERING_FILTER_LABELS,
    'building': 'حسب المبنى',
}

DEPARTMENT_ORDERING_FILTER_LABELS = {
    **NAME_ORDERING_FILTER_LABELS,
    'building': 'حسب المبنى',
    'floor': 'حسب الطابق',
    'manager': 'حسب رئيس القسم',
}


class SystemSetupRequiredMixin(LoginRequiredMixin, UserPassesTestMixin):
    login_url = 'login'
    required_role_permissions = ('can_view_organization_structure',)

    def test_func(self):
        return user_has_any_role_permission(self.request.user, *self.required_role_permissions)

    def handle_no_permission(self):
        if not self.request.user.is_authenticated:
            return super().handle_no_permission()
        raise PermissionDenied("ليس لديك صلاحية إدارة تهيئة النظام.")


class BuildingsList(SystemSetupRequiredMixin, ListView):
    required_role_permissions = ('can_view_organization_structure', 'can_manage_buildings')
    model = Building
    template_name = 'buildings.html'
    context_object_name = 'buildings'
    paginate_by = 25

    def get_queryset(self):
        return selectors.building_list(
            q=_get_filter_value(self.request.GET, 'q'),
            ordering=_get_filter_value(self.request.GET, 'ordering'),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['can_manage_buildings'] = user_has_role_permission(self.request.user, 'can_manage_buildings')
        context['filters'] = {
            'q': _get_filter_value(self.request.GET, 'q'),
            'ordering': _get_filter_value(self.request.GET, 'ordering'),
        }
        context['has_active_filters'] = _has_admin_filters(self.request.GET)
        context['filter_query_string'] = _query_string_without_page(self.request.GET)
        applied_filters = []
        _append_applied_filter(applied_filters, self.request, 'q', 'بحث', context['filters']['q'])
        _append_applied_filter(
            applied_filters,
            self.request,
            'ordering',
            'الترتيب',
            NAME_ORDERING_FILTER_LABELS.get(context['filters']['ordering'], context['filters']['ordering']),
        )
        context['applied_filters'] = applied_filters
        context['applied_filters_count'] = len(applied_filters)
        return context


class AddBuilding(SystemSetupRequiredMixin, CreateView):
    required_role_permissions = ('can_manage_buildings',)
    model = Building
    form_class = BuildingForm
    template_name = 'hospital_units/add.html'
    success_url = '/hospital_units/buildings'

    def form_valid(self, form):
        try:
            self.object = services.building_create(
                name=form.cleaned_data['name'],
                description=form.cleaned_data.get('description'),
                user=self.request.user,
                request=self.request,
            )
        except ValidationError as exc:
            _attach_validation_error_to_form(form, exc)
            return self.form_invalid(form)
        return redirect(self.get_success_url())


class EditBuilding(SystemSetupRequiredMixin, UpdateView):
    required_role_permissions = ('can_manage_buildings',)
    model = Building
    form_class = BuildingForm
    template_name = 'hospital_units/edit.html'
    success_url = '/hospital_units/buildings'

    def form_valid(self, form):
        try:
            self.object = services.building_update(
                building=self.get_object(),
                name=form.cleaned_data['name'],
                description=form.cleaned_data.get('description'),
                user=self.request.user,
                request=self.request,
            )
        except ValidationError as exc:
            _attach_validation_error_to_form(form, exc)
            return self.form_invalid(form)
        return redirect(self.get_success_url())


class DeleteBuilding(SystemSetupRequiredMixin, DeleteView):
    required_role_permissions = ('can_manage_buildings',)
    model = Building
    success_url = '/hospital_units/buildings'

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        try:
            services.building_delete(
                building=self.object,
                user=request.user,
                request=request,
            )
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
            return redirect('buildings')
        return redirect(self.get_success_url())


class FloorsList(SystemSetupRequiredMixin, ListView):
    required_role_permissions = ('can_view_organization_structure', 'can_manage_floors')
    model = Floor
    template_name = 'floors.html'
    context_object_name = 'floors'
    paginate_by = 25

    def get_queryset(self):
        return selectors.floor_list(
            q=_get_filter_value(self.request.GET, 'q'),
            building_id=_get_filter_value(self.request.GET, 'building'),
            ordering=_get_filter_value(self.request.GET, 'ordering'),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        building_options = selectors.building_options_list()
        context['can_manage_floors'] = user_has_role_permission(self.request.user, 'can_manage_floors')
        context['filters'] = {
            'q': _get_filter_value(self.request.GET, 'q'),
            'building': _get_filter_value(self.request.GET, 'building'),
            'ordering': _get_filter_value(self.request.GET, 'ordering'),
        }
        context['has_active_filters'] = _has_admin_filters(self.request.GET)
        context['filter_query_string'] = _query_string_without_page(self.request.GET)
        applied_filters = []
        _append_applied_filter(applied_filters, self.request, 'q', 'بحث', context['filters']['q'])
        _append_applied_filter(
            applied_filters,
            self.request,
            'building',
            'المبنى',
            _label_from_queryset(building_options, context['filters']['building'], attr_name='name'),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'ordering',
            'الترتيب',
            FLOOR_ORDERING_FILTER_LABELS.get(context['filters']['ordering'], context['filters']['ordering']),
        )
        context['applied_filters'] = applied_filters
        context['applied_filters_count'] = len(applied_filters)
        context['building_options'] = building_options
        return context


class AddFloor(SystemSetupRequiredMixin, CreateView):
    required_role_permissions = ('can_manage_floors',)
    model = Floor
    form_class = FloorForm
    template_name = 'hospital_units/add.html'
    success_url = '/hospital_units/floors'

    def form_valid(self, form):
        try:
            self.object = services.floor_create(
                building=form.cleaned_data['building'],
                name=form.cleaned_data['name'],
                description=form.cleaned_data.get('description'),
                user=self.request.user,
                request=self.request,
            )
        except ValidationError as exc:
            _attach_validation_error_to_form(form, exc)
            return self.form_invalid(form)
        return redirect(self.get_success_url())


class EditFloor(SystemSetupRequiredMixin, UpdateView):
    required_role_permissions = ('can_manage_floors',)
    model = Floor
    form_class = FloorForm
    template_name = 'hospital_units/edit.html'
    success_url = '/hospital_units/floors'

    def form_valid(self, form):
        try:
            self.object = services.floor_update(
                floor=self.get_object(),
                building=form.cleaned_data['building'],
                name=form.cleaned_data['name'],
                description=form.cleaned_data.get('description'),
                user=self.request.user,
                request=self.request,
            )
        except ValidationError as exc:
            _attach_validation_error_to_form(form, exc)
            return self.form_invalid(form)
        return redirect(self.get_success_url())


class DeleteFloor(SystemSetupRequiredMixin, DeleteView):
    required_role_permissions = ('can_manage_floors',)
    model = Floor
    success_url = '/hospital_units/floors/'

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        try:
            services.floor_delete(
                floor=self.object,
                user=request.user,
                request=request,
            )
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
            return redirect('floors')
        return redirect(self.get_success_url())


class DepartmentsList(SystemSetupRequiredMixin, ListView):
    required_role_permissions = ('can_view_organization_structure', 'can_manage_departments')
    model = Department
    template_name = 'departments.html'
    context_object_name = 'departments'
    paginate_by = 25

    def get_queryset(self):
        return selectors.department_list(
            q=_get_filter_value(self.request.GET, 'q'),
            building_id=_get_filter_value(self.request.GET, 'building'),
            floor_id=_get_filter_value(self.request.GET, 'floor'),
            manager_id=_get_filter_value(self.request.GET, 'manager'),
            ordering=_get_filter_value(self.request.GET, 'ordering'),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        building_options = selectors.building_options_list()
        floor_options = selectors.floor_options_list()
        manager_options = selectors.department_manager_options_list()
        context['can_manage_departments'] = user_has_role_permission(self.request.user, 'can_manage_departments')
        context['filters'] = {
            'q': _get_filter_value(self.request.GET, 'q'),
            'building': _get_filter_value(self.request.GET, 'building'),
            'floor': _get_filter_value(self.request.GET, 'floor'),
            'manager': _get_filter_value(self.request.GET, 'manager'),
            'ordering': _get_filter_value(self.request.GET, 'ordering'),
        }
        context['has_active_filters'] = _has_admin_filters(self.request.GET)
        context['filter_query_string'] = _query_string_without_page(self.request.GET)
        applied_filters = []
        _append_applied_filter(applied_filters, self.request, 'q', 'بحث', context['filters']['q'])
        _append_applied_filter(
            applied_filters,
            self.request,
            'building',
            'المبنى',
            _label_from_queryset(building_options, context['filters']['building'], attr_name='name'),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'floor',
            'الطابق',
            _label_from_queryset(floor_options, context['filters']['floor']),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'manager',
            'رئيس القسم',
            _label_from_queryset(manager_options, context['filters']['manager']),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'ordering',
            'الترتيب',
            DEPARTMENT_ORDERING_FILTER_LABELS.get(context['filters']['ordering'], context['filters']['ordering']),
        )
        context['applied_filters'] = applied_filters
        context['applied_filters_count'] = len(applied_filters)
        context['building_options'] = building_options
        context['floor_options'] = floor_options
        context['manager_options'] = manager_options
        return context


class AddDepartment(SystemSetupRequiredMixin, CreateView):
    required_role_permissions = ('can_manage_departments',)
    model = Department
    form_class = DepartmentForm
    template_name = 'hospital_units/add.html'
    success_url = '/hospital_units/departments/'

    def form_valid(self, form):
        try:
            self.object = services.department_create(
                floor=form.cleaned_data['floor'],
                name=form.cleaned_data['name'],
                rooms_count=form.cleaned_data.get('rooms_count'),
                beds_count=form.cleaned_data.get('beds_count'),
                bathrooms_count=form.cleaned_data.get('bathrooms_count'),
                user=self.request.user,
                request=self.request,
            )
        except ValidationError as exc:
            _attach_validation_error_to_form(form, exc)
            return self.form_invalid(form)
        return redirect(self.get_success_url())


class EditDepartment(SystemSetupRequiredMixin, UpdateView):
    required_role_permissions = ('can_manage_departments',)
    model = Department
    form_class = DepartmentForm
    template_name = 'hospital_units/edit.html'
    success_url = '/hospital_units/departments/'

    def form_valid(self, form):
        try:
            self.object = services.department_update(
                department=self.get_object(),
                floor=form.cleaned_data['floor'],
                name=form.cleaned_data['name'],
                rooms_count=form.cleaned_data.get('rooms_count'),
                beds_count=form.cleaned_data.get('beds_count'),
                bathrooms_count=form.cleaned_data.get('bathrooms_count'),
                user=self.request.user,
                request=self.request,
            )
        except ValidationError as exc:
            _attach_validation_error_to_form(form, exc)
            return self.form_invalid(form)
        return redirect(self.get_success_url())


class DeleteDepartment(SystemSetupRequiredMixin, DeleteView):
    required_role_permissions = ('can_manage_departments',)
    model = Department
    success_url = '/hospital_units/departments/'

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        try:
            services.department_delete(
                department=self.object,
                user=request.user,
                request=request,
            )
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
            return redirect('departments')
        return redirect(self.get_success_url())
