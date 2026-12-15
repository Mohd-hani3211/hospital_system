from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DeleteView, DetailView, ListView, UpdateView

from . import selectors, services
from .forms import (
    APPROVAL_FORM_WORKFLOWS,
    JobTitleForm,
    JobTitlePermissionForm,
    ProfileForm,
    SimplePasswordChangeForm,
    SpecialtyForm,
    SystemSettingsForm,
    UserForm,
    UserPermissionOverrideForm,
)
from .models import AuditLog, JobTitle, Specialty
from .permissions import require_backup_permission, require_role_permission, require_system_setup_permission


YES_NO_FILTER_LABELS = {
    '1': 'نعم',
    '0': 'لا',
}

EMPLOYEE_STATUS_FILTER_LABELS = {
    'active': 'نشط',
    'inactive': 'غير نشط',
}

EMPLOYEE_ORDERING_FILTER_LABELS = {
    'name': 'الاسم تصاعدياً',
    '-name': 'الاسم تنازلياً',
    'newest': 'الأحدث أولاً',
    'oldest': 'الأقدم أولاً',
    'status': 'حسب الحالة',
    'department': 'حسب القسم',
    'job_title': 'حسب المسمى الوظيفي',
}

NAME_ORDERING_FILTER_LABELS = {
    'name': 'الاسم تصاعدياً',
    '-name': 'الاسم تنازلياً',
    'newest': 'الأحدث أولاً',
    'oldest': 'الأقدم أولاً',
}


def account_navigation_context(
    current_label,
    section_label=None,
    section_url_name=None,
    show_back_button=False,
    back_url_name=None,
    back_url_kwargs=None,
):
    breadcrumbs = [{'label': 'لوحة التحكم', 'url': reverse('home_redirect')}]
    if section_label:
        breadcrumbs.append({
            'label': section_label,
            'url': reverse(section_url_name) if section_url_name else None,
        })
    breadcrumbs.append({'label': current_label})
    context = {'breadcrumbs': breadcrumbs}
    if show_back_button:
        context['show_back_button'] = True
        if back_url_name:
            context['back_url'] = reverse(back_url_name, kwargs=back_url_kwargs or {})
    return context


def require_system_admin(request):
    require_system_setup_permission(request)


def require_audit_log_permission(request):
    if not selectors.user_can_view_audit_log(user=request.user):
        raise PermissionDenied("ليس لديك صلاحية الوصول إلى سجل العمليات.")


def validation_error_text(error):
    if hasattr(error, 'error_dict'):
        for field_messages in error.message_dict.values():
            if field_messages:
                return field_messages[0]
    if hasattr(error, 'messages') and error.messages:
        return error.messages[0]
    return str(error)


def _attach_validation_error(error, *forms, skip_fields=()):
    if not forms:
        return
    if hasattr(error, 'error_dict'):
        for field, field_messages in error.message_dict.items():
            if field in skip_fields:
                continue
            target_form = None
            if field != '__all__':
                target_form = next((form for form in forms if field in form.fields), None)
            for message in field_messages:
                if target_form is not None:
                    target_form.add_error(field, message)
                else:
                    forms[0].add_error(None, message)
        return
    if hasattr(error, 'messages') and error.messages:
        for message in error.messages:
            forms[0].add_error(None, message)
        return
    forms[0].add_error(None, str(error))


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


@login_required(login_url='login')
def global_search(request):
    query = (request.GET.get('q') or '').strip()
    results = selectors.global_search_results(user=request.user, query=query)
    return JsonResponse({'results': results})


class SystemAdminRequiredMixin(LoginRequiredMixin, UserPassesTestMixin):
    login_url = 'login'
    required_role_permission = None
    required_role_permissions = ()

    def test_func(self):
        if self.required_role_permission:
            return selectors.user_has_role_permission(
                user=self.request.user,
                role_field=self.required_role_permission,
            )
        if self.required_role_permissions:
            return selectors.user_has_any_role_permission(
                user=self.request.user,
                role_fields=self.required_role_permissions,
            )
        return selectors.is_system_admin(user=self.request.user)

    def handle_no_permission(self):
        if not self.request.user.is_authenticated:
            return super().handle_no_permission()
        raise PermissionDenied("عذراً، لا تمتلك صلاحية إدارة هذه البيانات.")


class AuditLogRequiredMixin(LoginRequiredMixin, UserPassesTestMixin):
    login_url = 'login'

    def test_func(self):
        return selectors.user_can_view_audit_log(user=self.request.user)

    def handle_no_permission(self):
        if not self.request.user.is_authenticated:
            return super().handle_no_permission()
        raise PermissionDenied("ليس لديك صلاحية الوصول إلى سجل العمليات.")


class AuditLogListView(AuditLogRequiredMixin, ListView):
    model = AuditLog
    template_name = 'audit_logs.html'
    context_object_name = 'audit_logs'
    paginate_by = 25

    def get_queryset(self):
        return selectors.audit_log_list(
            user_query=(self.request.GET.get('user') or '').strip(),
            action_type=(self.request.GET.get('action_type') or '').strip(),
            model_name=(self.request.GET.get('model_name') or '').strip(),
            date_from=(self.request.GET.get('date_from') or '').strip(),
            date_to=(self.request.GET.get('date_to') or '').strip(),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'سجل العمليات'
        context['filters'] = self.request.GET
        context['action_choices'] = AuditLog.ACTION_CHOICES
        context.update(account_navigation_context(
            'سجل العمليات',
            section_label='الإدارة',
        ))
        return context


class AuditLogDetailView(AuditLogRequiredMixin, DetailView):
    model = AuditLog
    template_name = 'audit_log_detail.html'
    context_object_name = 'audit_log'

    def get_queryset(self):
        return selectors.audit_log_queryset()

    def get_object(self, queryset=None):
        return selectors.audit_log_detail(pk=self.kwargs[self.pk_url_kwarg])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(account_navigation_context(
            f'تفاصيل عملية #{self.object.pk}',
            section_label='سجل العمليات',
            section_url_name='audit_logs',
            show_back_button=True,
            back_url_name='audit_logs',
        ))
        return context


@login_required(login_url='login')
def backup_list(request):
    require_backup_permission(request)
    return render(request, 'backup_list.html', {
        'title': 'النسخ الاحتياطي',
        'backups': selectors.get_backups_list(),
        'can_restore_backups': selectors.user_can_manage_backups(user=request.user),
        **account_navigation_context(
            'النسخ الاحتياطي',
            section_label='الإدارة',
            section_url_name='system_settings',
            show_back_button=True,
            back_url_name='system_settings',
        ),
    })


@login_required(login_url='login')
@require_POST
def create_backup(request):
    require_backup_permission(request)
    try:
        services.backup_create(actor=request.user, request=request)
    except ValidationError as error:
        messages.error(request, validation_error_text(error))
    else:
        messages.success(request, "تم إنشاء النسخة الاحتياطية المشفرة بنجاح.")
    return redirect('backup_list')


@login_required(login_url='login')
def download_backup(request, filename):
    require_backup_permission(request)
    backup_path = services.backup_record_download(
        filename=filename,
        actor=request.user,
        request=request,
    )
    if backup_path is None:
        raise Http404("النسخة الاحتياطية غير موجودة.")
    content_type = 'application/octet-stream' if backup_path.name.endswith('.enc') else 'application/json'
    if getattr(settings, 'USE_NGINX_X_ACCEL_REDIRECT', False):
        response = HttpResponse(content_type=content_type)
        response['X-Accel-Redirect'] = f'/protected_backups/{backup_path.name}'
        response['Content-Disposition'] = f'attachment; filename="{backup_path.name}"'
        return response
    return FileResponse(
        backup_path.open('rb'),
        as_attachment=True,
        filename=backup_path.name,
        content_type=content_type,
    )


@login_required(login_url='login')
@require_POST
def restore_backup(request, filename):
    require_backup_permission(request)
    try:
        services.backup_restore(filename=filename, actor=request.user, request=request)
    except ValidationError as error:
        messages.error(request, validation_error_text(error))
    else:
        messages.success(request, "تمت استعادة النسخة الاحتياطية بنجاح.")
    return redirect('backup_list')


@login_required(login_url='login')
@require_POST
def delete_backup(request, filename):
    require_backup_permission(request)
    try:
        services.backup_delete(filename=filename, actor=request.user, request=request)
    except ValidationError as error:
        messages.error(request, validation_error_text(error))
    else:
        messages.success(request, "تم حذف النسخة الاحتياطية بنجاح.")
    return redirect('backup_list')


@login_required(login_url='login')
def system_settings_view(request):
    require_role_permission(request, 'can_manage_system_settings')
    settings_obj = selectors.get_system_settings()
    return render(request, 'system_settings.html', {
        'title': 'إعدادات النظام',
        'settings_obj': settings_obj,
        **account_navigation_context(
            'إعدادات النظام',
            section_label='الإدارة',
            show_back_button=True,
            back_url_name='home_redirect',
        ),
    })


@login_required(login_url='login')
def system_settings_customize_view(request):
    require_role_permission(request, 'can_manage_system_settings')
    settings_obj = selectors.get_system_settings()

    if request.method == 'POST':
        form = SystemSettingsForm(request.POST, request.FILES, instance=settings_obj)
        if form.is_valid():
            logo_kwargs = {'logo': form.cleaned_data.get('logo')} if 'logo' in form.changed_data else {}
            try:
                settings_obj = services.system_settings_update(
                    settings_obj=selectors.get_system_settings(),
                    system_name=form.cleaned_data['system_name'],
                    organization_name=form.cleaned_data.get('organization_name', ''),
                    phone=form.cleaned_data.get('phone', ''),
                    email=form.cleaned_data.get('email', ''),
                    address=form.cleaned_data.get('address', ''),
                    footer_text=form.cleaned_data.get('footer_text', ''),
                    maintenance_policy_notes=form.cleaned_data.get('maintenance_policy_notes', ''),
                    actor=request.user,
                    request=request,
                    **logo_kwargs,
                )
            except ValidationError as error:
                _attach_validation_error(error, form)
                messages.error(request, "تعذر حفظ إعدادات النظام. يرجى مراجعة الحقول.")
            else:
                messages.success(request, "تم حفظ تخصيص إعدادات النظام بنجاح.")
                return redirect('system_settings')
        else:
            messages.error(request, "تعذر حفظ إعدادات النظام. يرجى مراجعة الحقول.")
    else:
        form = SystemSettingsForm(instance=settings_obj)

    return render(request, 'system_settings_customize.html', {
        'title': 'تخصيص إعدادات النظام',
        'form': form,
        'settings_obj': settings_obj,
        **account_navigation_context(
            'تخصيص إعدادات النظام',
            section_label='إعدادات النظام',
            section_url_name='system_settings',
            show_back_button=True,
            back_url_name='system_settings',
        ),
    })


@login_required(login_url='login')
def approval_hierarchy_settings_view(request):
    require_role_permission(request, 'can_manage_system_settings')
    if request.method == 'POST':
        workflow_action = request.POST.get('workflow_action')
        if workflow_action and '|' in workflow_action:
            action, workflow_type = workflow_action.split('|', 1)
        else:
            action = request.POST.get('action')
            workflow_type = request.POST.get('workflow_type')
        try:
            if action == 'save':
                services.save_approval_hierarchy_assignments(assignments=request.POST)
                messages.success(request, "تم حفظ إعدادات التعميدات بنجاح.")
            elif action == 'add_level':
                config = selectors.get_approval_workflow_config(workflow_type=workflow_type)
                job_title_id = request.POST.get(f"new_job_title_{workflow_type}")
                new_order = services.add_approval_level(
                    workflow_type=workflow_type,
                    job_title_id=job_title_id,
                )
                messages.success(request, f"تمت إضافة المستوى {new_order} إلى {config['title']}.")
            elif action == 'remove_last_level':
                config = selectors.get_approval_workflow_config(workflow_type=workflow_type)
                removed_order = services.remove_last_approval_level(workflow_type=workflow_type)
                messages.success(request, f"تم حذف المستوى {removed_order} من {config['title']}.")
            else:
                messages.error(request, "الإجراء المطلوب غير صحيح.")
        except (ValidationError, Http404) as error:
            messages.error(request, validation_error_text(error))
        return redirect('approval_hierarchy_settings')

    return render(request, 'approval_hierarchy_settings.html', {
        'title': 'إعدادات التعميدات',
        'sections': selectors.approval_hierarchy_sections(),
        'job_titles': selectors.job_title_options_list(),
        **account_navigation_context(
            'إعدادات التعميدات',
            section_label='إعدادات النظام',
            section_url_name='system_settings',
            show_back_button=True,
            back_url_name='system_settings',
        ),
    })


@login_required(login_url='login')
def home_redirect(request):
    permissions = selectors.get_effective_permissions(user=request.user)

    if permissions and permissions.can_view_dashboard:
        return redirect('maintenance_dashboard')

    if selectors.user_has_role_permission(user=request.user, role_field='can_view_employees'):
        return redirect('employees')
    if selectors.user_has_role_permission(user=request.user, role_field='can_view_job_titles'):
        return redirect('roles')
    if selectors.user_has_role_permission(user=request.user, role_field='can_manage_engineer_specialties'):
        return redirect('specialties')
    if selectors.user_has_any_role_permission(
        user=request.user,
        role_fields=(
            'can_view_organization_structure',
            'can_manage_departments',
            'can_manage_buildings',
            'can_manage_floors',
        ),
    ):
        return redirect('departments')
    if selectors.user_has_role_permission(user=request.user, role_field='can_manage_system_settings'):
        return redirect('system_settings')
    if selectors.user_has_role_permission(user=request.user, role_field='can_manage_backups'):
        return redirect('backup_list')
    if selectors.user_can_view_audit_log(user=request.user):
        return redirect('audit_logs')

    from maintenance.views import get_pending_maintenance_actions_count, get_pending_spare_part_actions_count

    if get_pending_maintenance_actions_count(request.user) > 0:
        return redirect('request_list')

    if get_pending_spare_part_actions_count(request.user) > 0:
        return redirect('spare_part_list')

    if selectors.user_has_assigned_tasks(user=request.user):
        return redirect('request_list')

    return redirect('profile')


home = home_redirect


class EmployeesList(SystemAdminRequiredMixin, ListView):
    required_role_permission = 'can_view_employees'
    model = User
    template_name = 'employees.html'
    context_object_name = 'employees'
    paginate_by = 25

    def get_queryset(self):
        params = self.request.GET
        return selectors.employee_list(
            q=_get_filter_value(params, 'q'),
            job_title=_get_filter_value(params, 'job_title'),
            department=_get_filter_value(params, 'department'),
            status=_get_filter_value(params, 'status'),
            is_engineer=_get_filter_value(params, 'is_engineer'),
            is_department_manager=_get_filter_value(params, 'is_department_manager'),
            ordering=_get_filter_value(params, 'ordering'),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        job_title_options = selectors.job_title_options_list()
        department_options = selectors.department_options_list()
        filters = {
            'q': _get_filter_value(self.request.GET, 'q'),
            'job_title': _get_filter_value(self.request.GET, 'job_title'),
            'department': _get_filter_value(self.request.GET, 'department'),
            'status': _get_filter_value(self.request.GET, 'status'),
            'is_engineer': _get_filter_value(self.request.GET, 'is_engineer'),
            'is_department_manager': _get_filter_value(self.request.GET, 'is_department_manager'),
            'ordering': _get_filter_value(self.request.GET, 'ordering'),
        }
        applied_filters = []
        _append_applied_filter(applied_filters, self.request, 'q', 'بحث', filters['q'])
        _append_applied_filter(
            applied_filters,
            self.request,
            'job_title',
            'المسمى الوظيفي',
            _label_from_queryset(job_title_options, filters['job_title'], attr_name='title_name'),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'department',
            'القسم',
            _label_from_queryset(department_options, filters['department'], attr_name='name'),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'status',
            'الحالة',
            EMPLOYEE_STATUS_FILTER_LABELS.get(filters['status'], filters['status']),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'is_engineer',
            'مهندس',
            YES_NO_FILTER_LABELS.get(filters['is_engineer'], filters['is_engineer']),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'is_department_manager',
            'رئيس قسم',
            YES_NO_FILTER_LABELS.get(filters['is_department_manager'], filters['is_department_manager']),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'ordering',
            'الترتيب',
            EMPLOYEE_ORDERING_FILTER_LABELS.get(filters['ordering'], filters['ordering']),
        )
        context['can_add_employees'] = selectors.user_has_role_permission(
            user=self.request.user,
            role_field='can_add_employees',
        )
        context['filters'] = filters
        context['has_active_filters'] = _has_admin_filters(self.request.GET)
        context['filter_query_string'] = _query_string_without_page(self.request.GET)
        context['applied_filters'] = applied_filters
        context['applied_filters_count'] = len(applied_filters)
        context['job_title_options'] = job_title_options
        context['department_options'] = department_options
        context.update(account_navigation_context(
            'الموظفون',
            section_label='إدارة الموظفين',
        ))
        return context


@login_required(login_url='login')
def AddEmployee(request):
    require_role_permission(request, 'can_add_employees')
    job_permissions = selectors.get_job_permissions_map()

    if request.method == 'POST':
        user_form = UserForm(request.POST)
        profile_form = ProfileForm(request.POST)
        if user_form.is_valid() and profile_form.is_valid():
            try:
                services.employee_create(
                    username=user_form.cleaned_data['username'],
                    password=user_form.cleaned_data['password'],
                    first_name=user_form.cleaned_data.get('first_name', ''),
                    last_name=user_form.cleaned_data.get('last_name', ''),
                    email=user_form.cleaned_data.get('email', ''),
                    job_title=profile_form.cleaned_data.get('job_title'),
                    specialty=profile_form.cleaned_data.get('specialty'),
                    managing_department=profile_form.cleaned_data.get('managing_department'),
                    phone_number=profile_form.cleaned_data.get('phone_number') or '',
                    employee_id=profile_form.cleaned_data.get('employee_id'),
                    actor=request.user,
                    request=request,
                )
            except ValidationError as error:
                _attach_validation_error(error, user_form, profile_form)
            else:
                return redirect('employees')
    else:
        user_form = UserForm()
        profile_form = ProfileForm()

    return render(request, 'add_employee.html', {
        'user_form': user_form,
        'profile_form': profile_form,
        'job_permissions': job_permissions,
        'title': 'إضافة موظف',
        'submit_label': 'حفظ الموظف',
        **account_navigation_context(
            'إضافة موظف',
            section_label='الموظفون',
            section_url_name='employees',
            show_back_button=True,
            back_url_name='employees',
        ),
    })


@login_required(login_url='login')
def EmployeeDetail(request, pk):
    if pk == request.user.pk:
        return redirect('profile')
    require_role_permission(request, 'can_view_employees')
    employee = selectors.employee_detail(pk=pk)
    can_edit_employee = selectors.user_has_role_permission(user=request.user, role_field='can_edit_employees')
    can_delete_employee = selectors.user_has_role_permission(user=request.user, role_field='can_delete_employees')
    can_edit_job_title_permissions = selectors.user_has_role_permission(
        user=request.user,
        role_field='can_edit_job_titles_permissions',
    )
    can_manage_user_permissions = selectors.user_can_manage_permission_overrides(user=request.user)

    context = selectors.get_employee_context(employee=employee)
    context.update({
        'title': 'Employee Details',
        'can_manage_employee': (
            can_edit_employee
            or can_delete_employee
            or can_edit_job_title_permissions
            or can_manage_user_permissions
        ),
        'can_edit_employee': can_edit_employee,
        'can_delete_employee': can_delete_employee,
        'can_edit_job_title_permissions': can_edit_job_title_permissions,
        'can_manage_user_permissions': can_manage_user_permissions,
        **account_navigation_context(
            f'تفاصيل الموظف #{employee.pk}',
            section_label='الموظفون',
            section_url_name='employees',
            show_back_button=True,
            back_url_name='employees',
        ),
    })
    return render(request, 'employee_detail.html', context)


@login_required(login_url='login')
def EmployeePermissions(request, pk):
    if not selectors.user_can_manage_permission_overrides(user=request.user):
        raise PermissionDenied("ليس لديك صلاحية إدارة صلاحيات المستخدمين.")
    employee = selectors.employee_detail(pk=pk)
    if employee == request.user:
        messages.error(request, "لا يمكنك تعديل صلاحيات حسابك من هذه الصفحة.")
        return redirect('profile')

    permission_data = selectors.build_user_permission_management_data(employee=employee)
    form_kwargs = {
        'user': employee,
        'grant_choices': permission_data['grant_choices'],
        'deny_choices': permission_data['deny_choices'],
        'manageable_permission_names': permission_data['manageable_permission_names'],
    }
    form = UserPermissionOverrideForm(**form_kwargs)

    if request.method == 'POST':
        form = UserPermissionOverrideForm(request.POST, **form_kwargs)
        if form.is_valid():
            try:
                services.user_permission_overrides_update(
                    employee=employee,
                    grant_permissions=form.cleaned_data.get('grant_permissions') or [],
                    deny_permissions=form.cleaned_data.get('deny_permissions') or [],
                    manageable_permission_names=permission_data['manageable_permission_names'],
                    actor=request.user,
                    request=request,
                )
            except (ValidationError, PermissionDenied) as error:
                _attach_validation_error(error, form)
            else:
                messages.success(request, "تم حفظ صلاحيات الموظف الخاصة بنجاح.")
                return redirect('employee_permissions', pk=employee.pk)

    context = selectors.get_employee_context(employee=employee)
    context.update({
        'title': f"إدارة صلاحيات الموظف: {employee.get_full_name() or employee.username}",
        'form': form,
        'permission_data': permission_data,
        'selected_grants': set(form['grant_permissions'].value() or []),
        'selected_denies': set(form['deny_permissions'].value() or []),
        'can_edit_job_title_permissions': selectors.user_has_role_permission(
            user=request.user,
            role_field='can_edit_job_titles_permissions',
        ),
        **account_navigation_context(
            f'صلاحيات الموظف #{employee.pk}',
            section_label='الموظفون',
            section_url_name='employees',
            show_back_button=True,
            back_url_name='employee_detail',
            back_url_kwargs={'pk': employee.pk},
        ),
    })
    return render(request, 'employee_permissions.html', context)


@login_required(login_url='login')
def Profile(request):
    employee = selectors.employee_detail(pk=request.user.id)
    context = selectors.get_employee_context(employee=employee)
    context.update({
        'title': 'My Profile',
        'can_manage_employee': False,
        'can_edit_own_profile': request.user.is_superuser,
        **account_navigation_context(
            'الملف الشخصي',
            show_back_button=True,
            back_url_name='home_redirect',
        ),
    })
    return render(request, 'profile.html', context)


@login_required(login_url='login')
def change_my_password(request):
    if request.method == 'POST':
        form = SimplePasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            try:
                services.change_user_password(
                    user=request.user,
                    new_password=form.cleaned_data['new_password'],
                    old_password=form.cleaned_data['old_password'],
                    request=request,
                )
            except ValidationError as error:
                _attach_validation_error(error, form)
                messages.error(request, "تعذر تغيير كلمة المرور. تحقق من الحقول المطلوبة.")
            else:
                messages.success(request, "تم تغيير كلمة المرور بنجاح.")
                return redirect('profile')
        else:
            messages.error(request, "تعذر تغيير كلمة المرور. تحقق من الحقول المطلوبة.")
    else:
        form = SimplePasswordChangeForm(request.user)

    return render(request, 'change_password.html', {
        'form': form,
        'title': 'تغيير كلمة المرور',
        **account_navigation_context(
            'تغيير كلمة المرور',
            section_label='الملف الشخصي',
            section_url_name='profile',
            show_back_button=True,
            back_url_name='profile',
        ),
    })


@login_required(login_url='login')
def EditEmployee(request, pk):
    is_editing_own_superuser_profile = request.user.is_superuser and pk == request.user.pk
    if not is_editing_own_superuser_profile:
        require_role_permission(request, 'can_edit_employees')
    employee = selectors.employee_detail(pk=pk)
    profile = getattr(employee, 'profile', None)
    job_permissions = selectors.get_job_permissions_map()
    edit_title = 'تعديل بياناتي الشخصية' if is_editing_own_superuser_profile else 'تعديل بيانات الموظف'
    navigation_context = account_navigation_context(
        edit_title if is_editing_own_superuser_profile else f'تعديل الموظف #{employee.pk}',
        section_label='الملف الشخصي' if is_editing_own_superuser_profile else 'الموظفون',
        section_url_name='profile' if is_editing_own_superuser_profile else 'employees',
        show_back_button=True,
        back_url_name='profile' if is_editing_own_superuser_profile else 'employee_detail',
        back_url_kwargs=None if is_editing_own_superuser_profile else {'pk': employee.pk},
    )
    cancel_url = (
        reverse('profile')
        if is_editing_own_superuser_profile
        else reverse('employee_detail', kwargs={'pk': employee.pk})
    )

    if request.method == 'POST':
        user_form = UserForm(request.POST, instance=employee, require_password=False)
        profile_form = ProfileForm(request.POST, instance=profile)
        if user_form.is_valid() and profile_form.is_valid():
            try:
                services.employee_update(
                    employee=selectors.employee_detail(pk=employee.pk),
                    username=user_form.cleaned_data['username'],
                    first_name=user_form.cleaned_data.get('first_name', ''),
                    last_name=user_form.cleaned_data.get('last_name', ''),
                    email=user_form.cleaned_data.get('email', ''),
                    password=user_form.cleaned_data.get('password') or None,
                    job_title=profile_form.cleaned_data.get('job_title'),
                    specialty=profile_form.cleaned_data.get('specialty'),
                    managing_department=profile_form.cleaned_data.get('managing_department'),
                    phone_number=profile_form.cleaned_data.get('phone_number') or '',
                    employee_id=profile_form.cleaned_data.get('employee_id'),
                    actor=request.user,
                    request=request,
                )
            except PermissionDenied as error:
                messages.error(request, str(error))
            except ValidationError as error:
                _attach_validation_error(error, user_form, profile_form)
            else:
                messages.success(request, "تم حفظ التعديلات بنجاح.")
                if is_editing_own_superuser_profile:
                    return redirect('profile')
                return redirect('employees')
    else:
        user_form = UserForm(instance=employee, require_password=False)
        profile_form = ProfileForm(instance=profile)

    return render(request, 'add_employee.html', {
        'user_form': user_form,
        'profile_form': profile_form,
        'job_permissions': job_permissions,
        'submit_label': 'حفظ التعديلات',
        'title': edit_title,
        'cancel_url': cancel_url,
        **navigation_context,
    })


@login_required(login_url='login')
def DeleteEmployee(request, pk):
    require_role_permission(request, 'can_delete_employees')
    employee = selectors.employee_detail(pk=pk)
    if request.method == 'POST':
        try:
            services.employee_delete(
                employee=employee,
                actor=request.user,
                request=request,
            )
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, validation_error_text(error))
            return redirect('employee_detail', pk=pk)
        return redirect('employees')
    return redirect('employee_detail', pk=pk)


@login_required(login_url='login')
def ToggleEmployeeActive(request, pk):
    require_role_permission(request, 'can_edit_employees')
    employee = selectors.employee_detail(pk=pk)
    if request.method != 'POST':
        return redirect('employee_detail', pk=pk)
    if employee == request.user:
        messages.error(request, "لا يمكنك تغيير حالة حسابك من هذه الصفحة.")
        return redirect('profile')
    try:
        services.employee_toggle_active(
            employee=employee,
            actor=request.user,
            request=request,
        )
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, validation_error_text(error))
        return redirect('employee_detail', pk=pk)
    messages.success(request, "تم تحديث حالة الحساب بنجاح.")
    return redirect('employee_detail', pk=pk)


class JobTitlesList(SystemAdminRequiredMixin, ListView):
    required_role_permission = 'can_view_job_titles'
    model = JobTitle
    template_name = 'roles.html'
    context_object_name = 'job_titles'
    paginate_by = 25

    def get_queryset(self):
        params = self.request.GET
        return selectors.job_title_list(
            q=_get_filter_value(params, 'q'),
            is_engineer=_get_filter_value(params, 'is_engineer'),
            is_department_manager=_get_filter_value(params, 'is_department_manager'),
            can_manage_system_setup=_get_filter_value(params, 'can_manage_system_setup'),
            employee_permissions=_get_filter_value(params, 'employee_permissions'),
            job_title_permissions=_get_filter_value(params, 'job_title_permissions'),
            organization_permissions=_get_filter_value(params, 'organization_permissions'),
            ordering=_get_filter_value(params, 'ordering'),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['can_add_job_titles'] = selectors.user_has_role_permission(
            user=self.request.user,
            role_field='can_add_job_titles',
        )
        context['can_edit_job_titles_permissions'] = selectors.user_has_role_permission(
            user=self.request.user,
            role_field='can_edit_job_titles_permissions',
        )
        context['can_delete_job_titles'] = selectors.user_has_role_permission(
            user=self.request.user,
            role_field='can_delete_job_titles',
        )
        filters = {
            'q': _get_filter_value(self.request.GET, 'q'),
            'is_engineer': _get_filter_value(self.request.GET, 'is_engineer'),
            'is_department_manager': _get_filter_value(self.request.GET, 'is_department_manager'),
            'can_manage_system_setup': _get_filter_value(self.request.GET, 'can_manage_system_setup'),
            'employee_permissions': _get_filter_value(self.request.GET, 'employee_permissions'),
            'job_title_permissions': _get_filter_value(self.request.GET, 'job_title_permissions'),
            'organization_permissions': _get_filter_value(self.request.GET, 'organization_permissions'),
            'ordering': _get_filter_value(self.request.GET, 'ordering'),
        }
        context['filters'] = filters
        context['has_active_filters'] = _has_admin_filters(self.request.GET)
        context['filter_query_string'] = _query_string_without_page(self.request.GET)
        applied_filters = []
        _append_applied_filter(applied_filters, self.request, 'q', 'بحث', filters['q'])
        _append_applied_filter(
            applied_filters,
            self.request,
            'is_engineer',
            'مهندس',
            YES_NO_FILTER_LABELS.get(filters['is_engineer'], filters['is_engineer']),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'is_department_manager',
            'رئيس قسم',
            YES_NO_FILTER_LABELS.get(filters['is_department_manager'], filters['is_department_manager']),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'can_manage_system_setup',
            'تهيئة النظام',
            YES_NO_FILTER_LABELS.get(filters['can_manage_system_setup'], filters['can_manage_system_setup']),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'employee_permissions',
            'صلاحيات الموظفين',
            YES_NO_FILTER_LABELS.get(filters['employee_permissions'], filters['employee_permissions']),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'job_title_permissions',
            'صلاحيات المسميات',
            YES_NO_FILTER_LABELS.get(filters['job_title_permissions'], filters['job_title_permissions']),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'organization_permissions',
            'صلاحيات البنية التنظيمية',
            YES_NO_FILTER_LABELS.get(filters['organization_permissions'], filters['organization_permissions']),
        )
        _append_applied_filter(
            applied_filters,
            self.request,
            'ordering',
            'الترتيب',
            NAME_ORDERING_FILTER_LABELS.get(filters['ordering'], filters['ordering']),
        )
        context['applied_filters'] = applied_filters
        context['applied_filters_count'] = len(applied_filters)
        context.update(account_navigation_context(
            'المسميات الوظيفية',
            section_label='إدارة الموظفين',
        ))
        return context


class JobTitleDetail(SystemAdminRequiredMixin, DetailView):
    required_role_permission = 'can_view_job_titles'
    model = JobTitle
    template_name = 'job_title_detail.html'
    context_object_name = 'job_title'

    def get_queryset(self):
        return selectors.job_title_queryset()

    def get_object(self, queryset=None):
        return selectors.job_title_detail(pk=self.kwargs[self.pk_url_kwarg])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        permissions = selectors.get_job_title_permissions_or_none(job_title=self.object)
        context.update({
            'permissions': permissions,
            'employees': selectors.job_title_employees(job_title=self.object),
            'permission_groups': selectors.enabled_job_title_permission_groups(permissions=permissions),
            'approval_summary': selectors.job_title_approval_summary(job_title=self.object),
            'can_edit_job_title_permissions': selectors.user_has_role_permission(
                user=self.request.user,
                role_field='can_edit_job_titles_permissions',
            ),
            **account_navigation_context(
                f'تفاصيل المسمى الوظيفي #{self.object.pk}',
                section_label='المسميات الوظيفية',
                section_url_name='roles',
                show_back_button=True,
                back_url_name='roles',
            ),
        })
        return context


class AddJobTitle(SystemAdminRequiredMixin, CreateView):
    required_role_permission = 'can_add_job_titles'
    model = JobTitle
    form_class = JobTitleForm
    template_name = 'add.html'
    success_url = '/accounts/roles/'

    def form_valid(self, form):
        try:
            self.object = services.job_title_create(
                title_name=form.cleaned_data['title_name'],
                actor=self.request.user,
                request=self.request,
            )
        except ValidationError as error:
            _attach_validation_error(error, form)
            return self.form_invalid(form)
        messages.success(self.request, "تم إنشاء المسمى الوظيفي بنجاح، يمكنك الآن ضبط الصلاحيات.")
        return redirect('job_title_permissions', pk=self.object.pk)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'إضافة مسمى وظيفي'
        context.update(account_navigation_context(
            'إضافة مسمى وظيفي',
            section_label='المسميات الوظيفية',
            section_url_name='roles',
            show_back_button=True,
            back_url_name='roles',
        ))
        return context


class DeleteJobTitle(SystemAdminRequiredMixin, DeleteView):
    required_role_permission = 'can_delete_job_titles'
    model = JobTitle
    success_url = '/accounts/roles/'

    def get_queryset(self):
        return selectors.job_title_queryset()

    def get_object(self, queryset=None):
        return selectors.job_title_detail(pk=self.kwargs[self.pk_url_kwarg])

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        try:
            services.job_title_delete(
                job_title=self.object,
                actor=request.user,
                request=request,
            )
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, validation_error_text(error))
            return redirect('roles')
        return redirect(self.get_success_url())


@login_required
def EditJobTitlePermissions(request, pk):
    require_role_permission(request, 'can_edit_job_titles_permissions')
    job_title = selectors.job_title_detail(pk=pk)
    permissions = selectors.get_job_title_permissions_or_none(job_title=job_title)
    job_title_name = job_title.title_name
    job_title_name_error = None

    if request.method == 'POST':
        job_title_name = (request.POST.get('job_title_name') or '').strip()
        if not job_title_name:
            job_title_name_error = "اسم المسمى الوظيفي مطلوب."
        elif selectors.job_title_name_exists(title_name=job_title_name, exclude_pk=job_title.pk):
            job_title_name_error = "يوجد مسمى وظيفي آخر بنفس الاسم."

        form = JobTitlePermissionForm(request.POST, instance=permissions, job_title=job_title)
        if job_title_name_error:
            form.is_valid()
        elif form.is_valid():
            delegation_fields = {config['delegation_field'] for config in APPROVAL_FORM_WORKFLOWS}
            delegations_by_workflow = {
                config['workflow_type']: form.cleaned_data.get(config['delegation_field']) or []
                for config in APPROVAL_FORM_WORKFLOWS
            }
            permissions_data = {
                field_name: value
                for field_name, value in form.cleaned_data.items()
                if field_name not in delegation_fields
            }
            try:
                services.job_title_permissions_update(
                    job_title=job_title,
                    title_name=job_title_name,
                    permissions_data=permissions_data,
                    delegations_by_workflow=delegations_by_workflow,
                    actor=request.user,
                    request=request,
                )
            except (ValidationError, PermissionDenied) as error:
                if hasattr(error, 'error_dict') and 'job_title_name' in error.message_dict:
                    job_title_name_error = error.message_dict['job_title_name'][0]
                _attach_validation_error(error, form, skip_fields=('job_title_name',))
            else:
                messages.success(request, "تم حفظ اسم المسمى الوظيفي والصلاحيات بنجاح.")
                return redirect('roles')
    else:
        form = JobTitlePermissionForm(instance=permissions, job_title=job_title)

    return render(request, 'job_title_permissions.html', {
        'form': form,
        'job_title': job_title,
        'job_title_name': job_title_name,
        'job_title_name_error': job_title_name_error,
        **account_navigation_context(
            f'صلاحيات {job_title.title_name}',
            section_label='المسميات الوظيفية',
            section_url_name='roles',
            show_back_button=True,
            back_url_name='roles',
        ),
    })


class SpecialtiesList(SystemAdminRequiredMixin, ListView):
    required_role_permission = 'can_manage_engineer_specialties'
    model = Specialty
    template_name = 'specialties.html'
    context_object_name = 'specialties'
    paginate_by = 25

    def get_queryset(self):
        params = self.request.GET
        return selectors.specialty_list(
            q=_get_filter_value(params, 'q'),
            ordering=_get_filter_value(params, 'ordering'),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['can_manage_engineer_specialties'] = selectors.user_has_role_permission(
            user=self.request.user,
            role_field='can_manage_engineer_specialties',
        )
        filters = {
            'q': _get_filter_value(self.request.GET, 'q'),
            'ordering': _get_filter_value(self.request.GET, 'ordering'),
        }
        context['filters'] = filters
        context['has_active_filters'] = _has_admin_filters(self.request.GET)
        context['filter_query_string'] = _query_string_without_page(self.request.GET)
        applied_filters = []
        _append_applied_filter(applied_filters, self.request, 'q', 'بحث', filters['q'])
        _append_applied_filter(
            applied_filters,
            self.request,
            'ordering',
            'الترتيب',
            NAME_ORDERING_FILTER_LABELS.get(filters['ordering'], filters['ordering']),
        )
        context['applied_filters'] = applied_filters
        context['applied_filters_count'] = len(applied_filters)
        context.update(account_navigation_context(
            'التخصصات',
            section_label='إدارة الموظفين',
        ))
        return context


class AddSpecialty(SystemAdminRequiredMixin, CreateView):
    required_role_permission = 'can_manage_engineer_specialties'
    model = Specialty
    form_class = SpecialtyForm
    template_name = 'add.html'
    success_url = '/accounts/specialties/'

    def form_valid(self, form):
        try:
            self.object = services.specialty_create(
                name=form.cleaned_data['name'],
                description=form.cleaned_data.get('description'),
                actor=self.request.user,
                request=self.request,
            )
        except ValidationError as error:
            _attach_validation_error(error, form)
            return self.form_invalid(form)
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'إضافة تخصص هندسي'
        context.update(account_navigation_context(
            'إضافة تخصص هندسي',
            section_label='التخصصات',
            section_url_name='specialties',
            show_back_button=True,
            back_url_name='specialties',
        ))
        return context


class EditSpecialty(SystemAdminRequiredMixin, UpdateView):
    required_role_permission = 'can_manage_engineer_specialties'
    model = Specialty
    form_class = SpecialtyForm
    template_name = 'edit.html'
    success_url = '/accounts/specialties/'

    def get_object(self, queryset=None):
        return selectors.specialty_detail(pk=self.kwargs[self.pk_url_kwarg])

    def form_valid(self, form):
        try:
            self.object = services.specialty_update(
                specialty=selectors.specialty_detail(pk=self.object.pk),
                name=form.cleaned_data['name'],
                description=form.cleaned_data.get('description'),
                actor=self.request.user,
                request=self.request,
            )
        except ValidationError as error:
            _attach_validation_error(error, form)
            return self.form_invalid(form)
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'تعديل التخصص ({self.object.name})'
        context.update(account_navigation_context(
            f'تعديل تخصص #{self.object.pk}',
            section_label='التخصصات',
            section_url_name='specialties',
            show_back_button=True,
            back_url_name='specialties',
        ))
        return context


class DeleteSpecialty(SystemAdminRequiredMixin, DeleteView):
    required_role_permission = 'can_manage_engineer_specialties'
    model = Specialty
    success_url = '/accounts/specialties/'

    def get_object(self, queryset=None):
        return selectors.specialty_detail(pk=self.kwargs[self.pk_url_kwarg])

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        try:
            services.specialty_delete(
                specialty=self.object,
                actor=request.user,
                request=request,
            )
        except ValidationError as error:
            messages.error(request, validation_error_text(error))
            return redirect('specialties')
        return redirect(self.get_success_url())


@login_required(login_url='login')
def dashboard(request):
    if selectors.user_has_role_permission(
        user=request.user,
        role_field='can_view_dashboard',
        auth_permission='maintenance.can_view_dashboard',
    ):
        return redirect('maintenance_dashboard')
    messages.warning(request, "لا تمتلك صلاحية عرض لوحة التحكم. تم توجيهك للصفحة المناسبة.")
    return redirect('home_redirect')


def LoginView(request):
    if request.user.is_authenticated:
        return redirect('home_redirect')

    if request.method == 'POST':
        try:
            services.login_user(
                username=request.POST.get('username', ''),
                password=request.POST.get('password', ''),
                request=request,
            )
        except ValidationError as error:
            messages.error(request, validation_error_text(error))
        else:
            next_url = request.POST.get('next') or request.GET.get('next')
            if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
                return redirect(next_url)
            return redirect('home_redirect')
    return render(request, 'login.html', {
        'username': request.POST.get('username', ''),
        'next': request.POST.get('next') or request.GET.get('next', ''),
    })


@login_required(login_url='login')
@require_POST
def logout_view(request):
    services.logout_user(user=request.user, request=request)
    return redirect('login')
