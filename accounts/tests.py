import json
import tempfile
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Group, Permission, User
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.http import Http404
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts import context_processors as accounts_context_processors, selectors, services
from accounts.audit_log_service import create_audit_log
from accounts.forms import JobTitlePermissionForm
from accounts.permissions import (
    clear_user_permission_cache,
    get_effective_permissions,
    get_system_setup_admin_users,
    get_user_permission_override_sets,
    get_user_role_permissions,
    user_can_manage_backups,
    user_can_manage_system_setup,
    user_has_any_role_permission,
    user_has_role_permission,
    user_permission_is_denied,
    user_permission_override_matches,
)
from accounts.models import (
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
from hospital_units.models import Building, Department, Floor
from maintenance.models import (
    CompleteReportApproval,
    MaintenanceRequest,
    Notification,
    SparePartApproval,
    SparePartRequest,
    complete_report as CompleteReport,
)
from maintenance.views import can_user_approve_spare_part_request


class AccountsTestMixin:
    def create_job_permission(self, title, **permission_flags):
        job_title = JobTitle.objects.create(title_name=title)
        permission = JobTitlePermission.objects.create(job_title=job_title, **permission_flags)
        return job_title, permission

    def create_employee(
        self,
        username,
        *,
        password='password123',
        first_name='',
        last_name='',
        email='',
        is_active=True,
        is_superuser=False,
        job_title=None,
        specialty=None,
        managing_department=None,
        phone_number='700000001',
        employee_id=None,
        **permission_flags,
    ):
        if job_title is None:
            job_title, _ = self.create_job_permission(f'Role-{username}', **permission_flags)
        user = User.objects.create_user(
            username=username,
            password=password,
            first_name=first_name,
            last_name=last_name,
            email=email,
            is_active=is_active,
            is_superuser=is_superuser,
        )
        profile = Profile.objects.create(
            user=user,
            job_title=job_title,
            specialty=specialty,
            managing_department=managing_department,
            phone_number=phone_number,
            employee_id=employee_id,
        )
        return user, profile


class ApprovalHierarchySettingsTests(TestCase):
    def setUp(self):
        cache.set('licensing:system_status:valid', True, timeout=7200)
        self.admin_job = JobTitle.objects.create(title_name='System Manager')
        JobTitlePermission.objects.create(job_title=self.admin_job, can_manage_system_setup=True)
        self.admin_user = User.objects.create_user(username='admin', password='password')
        Profile.objects.create(
            user=self.admin_user,
            job_title=self.admin_job,
            phone_number='700000010',
            employee_id='ADMIN-1',
        )
        self.client.force_login(self.admin_user)

    def tearDown(self):
        cache.delete('licensing:system_status:valid')

    def create_job_permission(self, title, **permission_flags):
        job_title = JobTitle.objects.create(title_name=title)
        permission = JobTitlePermission.objects.create(job_title=job_title, **permission_flags)
        return job_title, permission

    def create_spare_request(self):
        building = Building.objects.create(name='Main')
        floor = Floor.objects.create(building=building, name='Ground')
        department = Department.objects.create(floor=floor, name='Maintenance')
        specialty = Specialty.objects.create(name='Electrical')
        requester = User.objects.create_user(username='requester')
        engineer_user = User.objects.create_user(username='engineer')
        engineer_job = JobTitle.objects.create(title_name='Engineer')
        engineer_profile = Profile.objects.create(
            user=engineer_user,
            job_title=engineer_job,
            specialty=specialty,
            phone_number='700000011',
            employee_id='ENG-11',
        )
        maintenance_request = MaintenanceRequest.objects.create(
            description='Broken pump',
            requester=requester,
            department=department,
            required_specialty=specialty,
            assigned_technician=engineer_profile,
            status='awaiting_parts',
        )
        return SparePartRequest.objects.create(
            maintenance_request=maintenance_request,
            engineer=engineer_profile,
            order_kind='purchase_requisition',
            description='Need parts',
            status='awaiting_for_accepenace',
        )

    def test_spare_part_availability_and_store_issue_permissions_are_separate(self):
        job_title = JobTitle.objects.create(title_name='مسجل توفر القطع')
        permission = JobTitlePermission.objects.create(
            job_title=job_title,
            can_register_spare_part_available=True,
            can_issue_from_store=False,
        )

        self.assertTrue(permission.can_register_spare_part_available)
        self.assertFalse(permission.can_issue_from_store)

    def test_role_permission_order_dropdown_receives_configured_levels(self):
        level_one_job, level_one_permission = self.create_job_permission(
            'رئيس قسم الصيانة',
            can_approve_purchase_order=True,
        )
        level_two_job, _ = self.create_job_permission(
            'مدير إدارة الصيانة',
            can_approve_purchase_order=True,
        )
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=level_one_job,
        )
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=2,
            job_title=level_two_job,
        )

        form = JobTitlePermissionForm(instance=level_one_permission, job_title=level_one_job)
        choices = list(form.fields['purchase_approval_order'].choices)

        self.assertIn((1, 'المستوى 1 - المسمى الحالي'), choices)
        self.assertIn((2, 'المستوى 2 - مدير إدارة الصيانة'), choices)
        self.assertEqual(form.fields['purchase_approval_order'].initial, 1)

    def test_delegation_checkboxes_display_configured_levels(self):
        level_one_job, _ = self.create_job_permission('رئيس القسم', can_approve_purchase_order=True)
        level_two_job, level_two_permission = self.create_job_permission('المدير العام', can_approve_purchase_order=True)
        level_one = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=level_one_job,
        )
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=2,
            job_title=level_two_job,
        )
        ApprovalDelegation.objects.create(source_job_title=level_two_job, approval_level=level_one)

        form = JobTitlePermissionForm(instance=level_two_permission, job_title=level_two_job)
        choices = list(form.fields['purchase_delegation_levels'].choices)

        self.assertIn((str(level_one.pk), 'المستوى 1 - رئيس القسم'), choices)
        self.assertEqual(form.fields['purchase_delegation_levels'].initial, [str(level_one.pk)])

    def test_settings_page_can_add_level(self):
        job_title, _ = self.create_job_permission('مدير الشراء')

        response = self.client.post(reverse('approval_hierarchy_settings'), {
            'workflow_action': f'add_level|{ApprovalWorkflow.PURCHASE}',
            f'new_job_title_{ApprovalWorkflow.PURCHASE}': str(job_title.pk),
        })

        self.assertEqual(response.status_code, 302)
        self.assertTrue(ApprovalLevel.objects.filter(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=job_title,
        ).exists())

    def test_settings_page_can_remove_last_safe_level(self):
        job_title, _ = self.create_job_permission('مدير الشراء')
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=job_title,
        )

        response = self.client.post(reverse('approval_hierarchy_settings'), {
            'workflow_action': f'remove_last_level|{ApprovalWorkflow.PURCHASE}',
        })

        self.assertEqual(response.status_code, 302)
        self.assertFalse(ApprovalLevel.objects.filter(workflow_type=ApprovalWorkflow.PURCHASE).exists())

    def test_settings_page_blocks_removing_used_level(self):
        job_title, _ = self.create_job_permission('مدير الشراء')
        approval_level = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=job_title,
        )
        spare_request = self.create_spare_request()
        SparePartApproval.objects.create(
            request=spare_request,
            approver=self.admin_user,
            approval_level=approval_level,
            decision='accepted',
        )

        response = self.client.post(reverse('approval_hierarchy_settings'), {
            'workflow_action': f'remove_last_level|{ApprovalWorkflow.PURCHASE}',
        })

        self.assertEqual(response.status_code, 302)
        self.assertTrue(ApprovalLevel.objects.filter(pk=approval_level.pk).exists())

    def test_runtime_approval_works_after_adding_level(self):
        first_job, first_permission = self.create_job_permission('رئيس القسم', can_approve_purchase_order=True)
        second_job, second_permission = self.create_job_permission('مدير الشراء', can_approve_purchase_order=True)
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=first_job,
        )
        self.client.post(reverse('approval_hierarchy_settings'), {
            'workflow_action': f'add_level|{ApprovalWorkflow.PURCHASE}',
            f'new_job_title_{ApprovalWorkflow.PURCHASE}': str(second_job.pk),
        })

        spare_request = self.create_spare_request()
        self.assertTrue(can_user_approve_spare_part_request(spare_request, first_permission))

        spare_request.acceptance = 1
        spare_request.save(update_fields=['acceptance'])

        second_permission.refresh_from_db()
        self.assertTrue(can_user_approve_spare_part_request(spare_request, second_permission))


class AccountsSelectorsTests(AccountsTestMixin, TestCase):
    def setUp(self):
        self.building = Building.objects.create(name='North Wing', description='Medical building')
        self.floor = Floor.objects.create(building=self.building, name='Second Floor', description='Surgical')
        self.department = Department.objects.create(floor=self.floor, name='ICU')
        self.specialty = Specialty.objects.create(name='Biomedical', description='Medical devices')
        self.other_specialty = Specialty.objects.create(name='HVAC', description='Air conditioning')

        self.admin_user, self.admin_profile = self.create_employee(
            'sysadmin',
            first_name='Ahmad',
            last_name='Nasser',
            email='admin@example.com',
            employee_id='EMP-001',
            phone_number='711111111',
            can_manage_system_setup=True,
        )
        self.manager_job, _ = self.create_job_permission(
            'Department Head',
            is_department_manager=True,
            can_view_employees=True,
            can_approve_purchase_order=True,
        )
        self.manager_user, self.manager_profile = self.create_employee(
            'mgr_user',
            first_name='Badr',
            last_name='Salim',
            email='mgr@example.com',
            job_title=self.manager_job,
            managing_department=self.department,
            employee_id='EMP-002',
            phone_number='722222222',
        )
        self.engineer_job, _ = self.create_job_permission(
            'Field Engineer',
            is_engineer=True,
            can_view_audit_log=True,
        )
        self.engineer_user, self.engineer_profile = self.create_employee(
            'eng_user',
            first_name='Zaid',
            last_name='Omar',
            email='eng@example.com',
            is_active=False,
            job_title=self.engineer_job,
            specialty=self.specialty,
            employee_id='EMP-003',
            phone_number='733333333',
        )

    def test_permission_wrappers_and_overrides(self):
        field_names = selectors.get_permission_field_names()
        self.assertIn('can_manage_system_setup', field_names)
        self.assertIn('can_view_employees', field_names)

        metadata = selectors.get_permission_field_metadata()
        self.assertTrue(any(item['name'] == 'can_view_employees' for item in metadata))
        self.assertEqual(
            selectors.get_system_setup_permissions()['role_field'],
            'can_manage_system_setup',
        )

        self.assertTrue(selectors.is_system_admin(user=self.admin_user))
        self.assertTrue(selectors.user_can_manage_system_setup(user=self.admin_user))
        self.assertFalse(selectors.is_system_admin(user=self.engineer_user))
        self.assertTrue(selectors.user_can_view_audit_log(user=self.engineer_user))
        self.assertFalse(selectors.user_can_manage_permission_overrides(user=self.engineer_user))
        self.assertTrue(selectors.user_has_any_role_permission(
            user=self.manager_user,
            role_fields=('can_view_employees', 'can_delete_employees'),
        ))

        UserPermissionOverride.objects.create(
            user=self.engineer_user,
            permission_name='can_manage_user_permissions',
            action=UserPermissionOverride.ACTION_GRANT,
        )
        UserPermissionOverride.objects.create(
            user=self.manager_user,
            permission_name='can_view_employees',
            action=UserPermissionOverride.ACTION_DENY,
        )
        clear_user_permission_cache(self.engineer_user)
        clear_user_permission_cache(self.manager_user)

        self.assertTrue(selectors.user_can_manage_permission_overrides(user=self.engineer_user))
        self.assertTrue(selectors.user_permission_is_denied(user=self.manager_user, permission_name='can_view_employees'))
        self.assertTrue(selectors.user_permission_override_matches(
            user=self.engineer_user,
            permission_name='can_manage_user_permissions',
            action=UserPermissionOverride.ACTION_GRANT,
        ))
        grants, denies = selectors.get_user_permission_override_sets(user=self.engineer_user)
        self.assertIn('can_manage_user_permissions', grants)
        self.assertEqual(denies, set())

        effective_mgr = selectors.get_effective_permissions(user=self.manager_user)
        self.assertFalse(effective_mgr.can_view_employees)
        self.assertIsNotNone(selectors.get_user_role_permissions(user=self.manager_user))

        admins = selectors.get_system_setup_admin_users()
        self.assertEqual(admins, [self.admin_user])
        self.assertEqual(selectors.get_system_setup_admin_users(exclude_user=self.admin_user), [])

    def test_employee_queries_and_options(self):
        self.assertEqual(list(selectors.employee_list(q='EMP-002')), [self.manager_user])
        self.assertEqual(list(selectors.employee_list(job_title=str(self.engineer_job.pk))), [self.engineer_user])
        self.assertEqual(list(selectors.employee_list(department=str(self.department.pk))), [self.manager_user])
        self.assertEqual(list(selectors.employee_list(status='inactive')), [self.engineer_user])
        self.assertEqual(list(selectors.employee_list(is_engineer='1')), [self.engineer_user])
        self.assertEqual(list(selectors.employee_list(is_department_manager='1')), [self.manager_user])
        self.assertEqual(
            list(selectors.employee_list(ordering='-name')),
            [self.engineer_user, self.manager_user, self.admin_user],
        )

        self.assertEqual(selectors.employee_detail(pk=self.manager_user.pk), self.manager_user)
        with self.assertRaises(Http404):
            selectors.employee_detail(pk=999999)

        job_map = selectors.get_job_permissions_map()
        self.assertTrue(job_map[str(self.manager_job.pk)]['is_manager'])
        self.assertTrue(job_map[str(self.engineer_job.pk)]['is_engineer'])
        self.assertIn(self.manager_job, selectors.job_title_options_list())
        self.assertIn(self.department, selectors.department_options_list())
        self.assertFalse(selectors.user_has_assigned_tasks(user=self.engineer_user))

    def test_job_title_specialty_and_audit_log_queries(self):
        self.assertEqual(list(selectors.job_title_list(q='Field')), [self.engineer_job])
        self.assertEqual(list(selectors.job_title_list(is_engineer='1')), [self.engineer_job])
        self.assertEqual(list(selectors.job_title_list(is_department_manager='1')), [self.manager_job])
        self.assertEqual(list(selectors.job_title_list(employee_permissions='1')), [self.manager_job])
        self.assertEqual(selectors.job_title_detail(pk=self.manager_job.pk), self.manager_job)
        self.assertEqual(list(selectors.job_title_employees(job_title=self.manager_job)), [self.manager_profile])
        self.assertIsNotNone(selectors.get_job_title_permissions_or_none(job_title=self.manager_job))

        bare_job = JobTitle.objects.create(title_name='Bare Role')
        self.assertIsNone(selectors.get_job_title_permissions_or_none(job_title=bare_job))
        self.assertTrue(selectors.job_title_name_exists(title_name='field engineer'))
        self.assertFalse(selectors.job_title_name_exists(title_name='field engineer', exclude_pk=self.engineer_job.pk))

        self.assertEqual(list(selectors.specialty_list(q='Medical')), [self.specialty])
        self.assertEqual(list(selectors.specialty_list(ordering='-name')), [self.other_specialty, self.specialty])
        self.assertEqual(selectors.specialty_detail(pk=self.specialty.pk), self.specialty)

        log1 = AuditLog.objects.create(
            user=self.admin_user,
            action_type=AuditLog.ACTION_CREATE,
            model_name='JobTitle',
            object_id='1',
            description='Created role',
        )
        log2 = AuditLog.objects.create(
            user=self.manager_user,
            action_type=AuditLog.ACTION_UPDATE,
            model_name='Specialty',
            object_id='2',
            description='Updated specialty',
        )
        today = timezone.localdate().isoformat()
        self.assertEqual(list(selectors.audit_log_list(user_query='sysadmin')), [log1])
        self.assertEqual(list(selectors.audit_log_list(action_type=AuditLog.ACTION_UPDATE)), [log2])
        self.assertEqual(list(selectors.audit_log_list(model_name='JobTitle')), [log1])
        self.assertEqual(set(selectors.audit_log_list(date_from=today, date_to=today)), {log1, log2})
        self.assertEqual(selectors.audit_log_detail(pk=log1.pk), log1)
        self.assertEqual(set(selectors.audit_log_model_names()), {'JobTitle', 'Specialty'})

    def test_employee_context_permission_builders_and_approval_helpers(self):
        level1 = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=self.manager_job,
        )
        level2 = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=2,
            job_title=self.engineer_job,
        )
        ApprovalDelegation.objects.create(source_job_title=self.manager_job, approval_level=level2)
        UserPermissionOverride.objects.create(
            user=self.manager_user,
            permission_name=f'approval_level:{level1.pk}',
            action=UserPermissionOverride.ACTION_DENY,
        )

        maint_req = MaintenanceRequest.objects.create(
            description='Monitor calibration',
            requester=self.manager_user,
            department=self.department,
            required_specialty=self.specialty,
            assigned_technician=self.engineer_profile,
            status='awaiting_parts',
        )
        spare_req = SparePartRequest.objects.create(
            maintenance_request=maint_req,
            engineer=self.engineer_profile,
            order_kind='purchase_requisition',
            description='Sensor cable',
            status='awaiting_for_accepenace',
            acceptance=0,
        )
        Notification.objects.create(recipient=self.engineer_user, message='Assigned task')

        context = selectors.get_employee_context(employee=self.engineer_user)
        self.assertEqual(context['employee'], self.engineer_user)
        self.assertEqual(context['stats']['assigned_requests'], 1)
        self.assertEqual(context['stats']['spare_part_requests'], 1)
        self.assertEqual(context['stats']['unread_notifications'], 1)
        self.assertIn('مهندس', context['role_data']['role_labels'])

        override_data = selectors.get_employee_permission_override_data(employee=self.manager_user)
        self.assertEqual(override_data['summary']['approval_deny_count'], 1)
        self.assertTrue(override_data['approval_sections'])

        mgmt_data = selectors.build_user_permission_management_data(employee=self.manager_user)
        self.assertIn('can_view_employees', mgmt_data['manageable_permission_names'])
        self.assertIn(f'approval_level:{level1.pk}', mgmt_data['manageable_permission_names'])

        groups = selectors.enabled_job_title_permission_groups(permissions=self.manager_job.permissions)
        self.assertTrue(groups)
        self.assertEqual(selectors.enabled_job_title_permission_groups(permissions=None), [])

        approval_summary = selectors.job_title_approval_summary(job_title=self.manager_job)
        self.assertEqual(len(approval_summary['delegated_levels']), 1)

        config = selectors.get_approval_workflow_config(workflow_type=ApprovalWorkflow.PURCHASE)
        self.assertEqual(config['spare_order_kind'], 'purchase_requisition')
        with self.assertRaises(ValidationError):
            selectors.get_approval_workflow_config(workflow_type='unknown')

        sections = selectors.approval_hierarchy_sections()
        self.assertEqual(sections[0]['next_order_number'], 3)
        self.assertIsNotNone(selectors.approval_level_removal_error(level=level1, config=config))

        SparePartApproval.objects.create(
            request=spare_req,
            approver=self.admin_user,
            approval_level=level2,
            decision='accepted',
        )
        self.assertIn('سجلات تعميد طلبات قطع غيار', selectors.approval_level_removal_error(level=level2, config=config))

    def test_global_search_results_and_system_wrappers(self):
        self.assertEqual(selectors.global_search_results(user=self.admin_user, query='a'), [])

        maint_req = MaintenanceRequest.objects.create(
            description='Defibrillator battery failure',
            requester=self.manager_user,
            department=self.department,
            required_specialty=self.specialty,
            assigned_technician=self.engineer_profile,
        )
        results = selectors.global_search_results(user=self.admin_user, query='Defibrillator')
        self.assertTrue(any(item['type'] == 'طلب صيانة' and f'#{maint_req.pk}' in item['title'] for item in results))

        emp_results = selectors.global_search_results(user=self.admin_user, query='EMP-002')
        self.assertTrue(any(item['type'] == 'موظف' for item in emp_results))

        limited_results = selectors.global_search_results(user=self.engineer_user, query='EMP-002')
        self.assertFalse(any(item['type'] == 'موظف' for item in limited_results))

        self.assertEqual(selectors.get_system_settings().system_name, 'نظام إدارة الصيانة الطبية')
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(BACKUP_ROOT=tmpdir):
            backup_path = Path(tmpdir) / 'backup_2026_12_13_120000.json'
            backup_path.write_text('[]', encoding='utf-8')
            self.assertEqual(len(selectors.get_backups_list()), 1)
            self.assertEqual(selectors.get_backup_file_path(filename=backup_path.name), backup_path.resolve())
            self.assertIsNone(selectors.get_backup_file_path(filename='../evil.json'))

    def test_global_search_results_caps_schema_and_permissions(self):
        for index in range(1, 8):
            MaintenanceRequest.objects.create(
                description=f'VentilatorCapTest {index}',
                requester=self.manager_user,
                department=self.department,
                required_specialty=self.specialty,
                assigned_technician=self.engineer_profile,
            )
            self.create_employee(
                f'vent_emp_{index}',
                first_name=f'VentilatorCapTest{index}',
                job_title=self.engineer_job,
                specialty=self.specialty,
                phone_number=f'78800000{index}',
                employee_id=f'VENT-{index}',
            )
            self.create_job_permission(f'VentilatorCapRole {index}')

        self.assertEqual(selectors.global_search_results(user=self.admin_user, query=' '), [])
        self.assertEqual(selectors.global_search_results(user=self.admin_user, query='V'), [])

        results = selectors.global_search_results(user=self.admin_user, query='VentilatorCap')
        self.assertEqual(len(results), selectors.GLOBAL_SEARCH_TOTAL_LIMIT)
        maint_count = sum(1 for item in results if item['type'] == 'طلب صيانة')
        emp_count = sum(1 for item in results if item['type'] == 'موظف')
        self.assertLessEqual(maint_count, selectors.GLOBAL_SEARCH_TYPE_LIMIT)
        self.assertLessEqual(emp_count, selectors.GLOBAL_SEARCH_TYPE_LIMIT)
        for item in results:
            self.assertEqual(set(item.keys()), {'type', 'title', 'description', 'url'})
            self.assertTrue(item['type'])
            self.assertTrue(item['title'])
            self.assertTrue(item['url'].startswith('/'))

        restricted_results = selectors.global_search_results(user=self.engineer_user, query='VentilatorCap')
        self.assertTrue(all(item['type'] == 'طلب صيانة' for item in restricted_results))
        self.assertFalse(any(item['type'] in {'موظف', 'مسمى وظيفي', 'قسم', 'مبنى', 'طابق'} for item in restricted_results))

    def test_permission_memoization_and_cache_invalidation(self):
        fresh_user = User.objects.select_related(
            'profile',
            'profile__job_title',
            'profile__job_title__permissions',
        ).get(pk=self.manager_user.pk)

        with self.assertNumQueries(3):
            perms = get_effective_permissions(fresh_user)
            self.assertTrue(perms.can_view_employees)
            for field_name in (
                'can_view_employees',
                'can_add_employees',
                'can_edit_employees',
                'can_delete_employees',
                'can_view_job_titles',
                'can_approve_purchase_order',
                'can_view_dashboard',
                'can_manage_backups',
                'can_manage_system_settings',
                'can_view_audit_log',
            ):
                user_has_role_permission(fresh_user, field_name)
            user_can_manage_system_setup(fresh_user)
            user_can_manage_backups(fresh_user)
            user_has_any_role_permission(fresh_user, 'can_view_employees', 'can_add_employees')
            user_permission_is_denied(fresh_user, 'can_view_employees')
            user_permission_override_matches(fresh_user, 'can_view_employees', UserPermissionOverride.ACTION_GRANT)
            get_user_role_permissions(fresh_user)
            get_user_permission_override_sets(fresh_user)

        with self.assertNumQueries(0):
            self.assertTrue(user_has_role_permission(fresh_user, 'can_view_employees'))
            self.assertTrue(user_has_role_permission(fresh_user, 'can_approve_purchase_order'))
            self.assertFalse(user_has_role_permission(fresh_user, 'can_view_audit_log', auth_permission='accounts.can_view_audit_log'))
            self.assertFalse(user_can_manage_system_setup(fresh_user))
            self.assertFalse(user_can_manage_backups(fresh_user))
            self.assertFalse(user_permission_is_denied(fresh_user, 'can_view_employees'))
            self.assertIsNotNone(get_user_role_permissions(fresh_user))
            self.assertEqual(get_user_permission_override_sets(fresh_user), (set(), set()))

        self.assertTrue(hasattr(fresh_user, '_role_permissions_cache'))
        self.assertTrue(hasattr(fresh_user, '_override_sets_cache'))
        self.assertTrue(hasattr(fresh_user, '_effective_permissions_cache'))

        UserPermissionOverride.objects.create(
            user=fresh_user,
            permission_name='can_view_audit_log',
            action=UserPermissionOverride.ACTION_GRANT,
        )
        self.assertFalse(user_has_role_permission(fresh_user, 'can_view_audit_log'))

        clear_user_permission_cache(fresh_user)
        self.assertFalse(hasattr(fresh_user, '_role_permissions_cache'))
        self.assertFalse(hasattr(fresh_user, '_override_sets_cache'))
        self.assertFalse(hasattr(fresh_user, '_effective_permissions_cache'))
        self.assertTrue(user_has_role_permission(fresh_user, 'can_view_audit_log'))

    def test_get_system_setup_admin_users_avoids_n_plus_one(self):
        plain_job, _ = self.create_job_permission('Plain Admin Candidate')
        override_admin, _ = self.create_employee('ovr_admin', job_title=plain_job, phone_number='744000001')
        UserPermissionOverride.objects.create(
            user=override_admin,
            permission_name='can_manage_system_setup',
            action=UserPermissionOverride.ACTION_GRANT,
        )

        with self.assertNumQueries(4):
            admins = get_system_setup_admin_users()
        self.assertEqual({user.pk for user in admins}, {self.admin_user.pk, override_admin.pk})

        perm = Permission.objects.get(content_type__app_label='accounts', codename='can_manage_system_setup')
        group = Group.objects.create(name='Setup Admins')
        group.permissions.add(perm)
        group_admin, _ = self.create_employee('grp_admin', job_title=plain_job, phone_number='744000002')
        group_admin.groups.add(group)

        direct_perm_admin, _ = self.create_employee('dir_admin', job_title=plain_job, phone_number='744000003')
        direct_perm_admin.user_permissions.add(perm)

        super_admin, _ = self.create_employee('sup_admin', job_title=plain_job, is_superuser=True, phone_number='744000004')

        denied_admin, _ = self.create_employee(
            'denied_admin',
            phone_number='744000005',
            can_manage_system_setup=True,
        )
        UserPermissionOverride.objects.create(
            user=denied_admin,
            permission_name='can_manage_system_setup',
            action=UserPermissionOverride.ACTION_DENY,
        )

        with self.assertNumQueries(5):
            admins_after = get_system_setup_admin_users()
        self.assertEqual(
            {user.pk for user in admins_after},
            {self.admin_user.pk, override_admin.pk, group_admin.pk, direct_perm_admin.pk, super_admin.pk},
        )

    def test_audit_log_list_timezone_date_range_boundaries_and_defer(self):
        tz = timezone.get_current_timezone()
        before_day = AuditLog.objects.create(
            user=self.admin_user,
            action_type=AuditLog.ACTION_CREATE,
            model_name='RangeTest',
            object_id='1',
            old_data={'a': 1},
            new_data={'b': 2},
            description='before day',
        )
        start_of_day = AuditLog.objects.create(
            user=self.admin_user,
            action_type=AuditLog.ACTION_CREATE,
            model_name='RangeTest',
            object_id='2',
            old_data={'a': 1},
            new_data={'b': 2},
            description='start of day',
        )
        end_of_day = AuditLog.objects.create(
            user=self.admin_user,
            action_type=AuditLog.ACTION_CREATE,
            model_name='RangeTest',
            object_id='3',
            old_data={'a': 1},
            new_data={'b': 2},
            description='end of day',
        )
        next_day_start = AuditLog.objects.create(
            user=self.admin_user,
            action_type=AuditLog.ACTION_CREATE,
            model_name='RangeTest',
            object_id='4',
            old_data={'a': 1},
            new_data={'b': 2},
            description='next day start',
        )

        AuditLog.objects.filter(pk=before_day.pk).update(
            created_at=timezone.make_aware(datetime(2026, 12, 13, 23, 59, 59, 999999), tz)
        )
        # 2026-12-14 00:00:00 Asia/Riyadh == 2026-12-13 21:00:00 UTC (crosses UTC date boundary)
        AuditLog.objects.filter(pk=start_of_day.pk).update(
            created_at=timezone.make_aware(datetime(2026, 12, 14, 0, 0, 0), tz)
        )
        AuditLog.objects.filter(pk=end_of_day.pk).update(
            created_at=timezone.make_aware(datetime(2026, 12, 14, 23, 59, 59, 999999), tz)
        )
        AuditLog.objects.filter(pk=next_day_start.pk).update(
            created_at=timezone.make_aware(datetime(2026, 12, 15, 0, 0, 0), tz)
        )

        same_day = list(selectors.audit_log_list(model_name='RangeTest', date_from='2026-12-14', date_to='2026-12-14'))
        self.assertEqual([item.pk for item in same_day], [end_of_day.pk, start_of_day.pk])
        self.assertTrue({'old_data', 'new_data'}.issubset(same_day[0].get_deferred_fields()))

        from_only = list(selectors.audit_log_list(model_name='RangeTest', date_from='2026-12-14'))
        self.assertEqual([item.pk for item in from_only], [next_day_start.pk, end_of_day.pk, start_of_day.pk])

        to_only = list(selectors.audit_log_list(model_name='RangeTest', date_to='2026-12-14'))
        self.assertEqual([item.pk for item in to_only], [end_of_day.pk, start_of_day.pk, before_day.pk])


class AccountsServicesTests(AccountsTestMixin, TestCase):
    def setUp(self):
        self.building = Building.objects.create(name='Main')
        self.floor = Floor.objects.create(building=self.building, name='First')
        self.department = Department.objects.create(floor=self.floor, name='Radiology')
        self.specialty = Specialty.objects.create(name='Imaging', description='X-Ray & MRI')

        self.admin_user, _ = self.create_employee(
            'root_admin',
            first_name='Root',
            last_name='Admin',
            phone_number='711111111',
            employee_id='ROOT-1',
            can_manage_system_setup=True,
        )
        self.staff_job, _ = self.create_job_permission('Technician', can_add_maintenance=True)

    def test_employee_crud_toggle_and_password_services(self):
        with self.assertRaises(ValidationError):
            services.employee_create(
                username='bad_emp',
                password='',
                job_title=self.staff_job,
                phone_number='712345678',
            )

        employee = services.employee_create(
            username='new_emp',
            password='secret123',
            first_name='Ali',
            last_name='Hassan',
            email='ali@example.com',
            job_title=self.staff_job,
            phone_number='712345678',
            employee_id='EMP-NEW',
            actor=self.admin_user,
        )
        self.assertTrue(employee.check_password('secret123'))
        self.assertEqual(employee.profile.employee_id, 'EMP-NEW')
        self.assertTrue(AuditLog.objects.filter(action_type=AuditLog.ACTION_CREATE, object_id=str(employee.pk)).exists())

        updated = services.employee_update(
            employee=employee,
            username='new_emp',
            first_name='Ali Updated',
            last_name='Hassan',
            email='ali2@example.com',
            password=None,
            job_title=self.staff_job,
            phone_number='712345679',
            employee_id='EMP-NEW',
            actor=self.admin_user,
        )
        self.assertEqual(updated.first_name, 'Ali Updated')
        self.assertTrue(updated.check_password('secret123'))

        # Last system admin guard on demotion / deletion / deactivation
        with self.assertRaises(PermissionDenied):
            services.employee_update(
                employee=self.admin_user,
                username='root_admin',
                job_title=self.staff_job,
                phone_number='711111111',
                employee_id='ROOT-1',
                actor=self.admin_user,
            )
        with self.assertRaises(PermissionDenied):
            services.employee_delete(employee=self.admin_user, actor=self.admin_user)

        with self.assertRaises(ValidationError):
            services.employee_toggle_active(employee=self.admin_user, actor=self.admin_user)

        toggled = services.employee_toggle_active(employee=employee, actor=self.admin_user)
        self.assertFalse(toggled.is_active)

        with self.assertRaises(ValidationError):
            services.change_user_password(user=employee, new_password='newpass123', old_password='wrong')
        with self.assertRaises(ValidationError):
            services.change_user_password(user=employee, new_password='12')
        services.change_user_password(user=employee, new_password='newpass123', old_password='secret123')
        employee.refresh_from_db()
        self.assertTrue(employee.check_password('newpass123'))
        self.assertTrue(AuditLog.objects.filter(action_type=AuditLog.ACTION_PASSWORD_CHANGE, object_id=str(employee.pk)).exists())

        services.employee_delete(employee=employee, actor=self.admin_user)
        self.assertFalse(User.objects.filter(pk=employee.pk).exists())

    def test_user_permission_overrides_update_service(self):
        employee, _ = self.create_employee('override_emp', job_title=self.staff_job, phone_number='744444444')

        with self.assertRaises(ValidationError):
            services.user_permission_overrides_update(
                employee=self.admin_user,
                grant_permissions=['can_view_employees'],
                deny_permissions=[],
                actor=self.admin_user,
            )
        with self.assertRaises(ValidationError):
            services.user_permission_overrides_update(
                employee=employee,
                grant_permissions=['can_view_employees'],
                deny_permissions=['can_view_employees'],
                actor=self.admin_user,
            )
        with self.assertRaises(PermissionDenied):
            services.user_permission_overrides_update(
                employee=self.admin_user,
                grant_permissions=[],
                deny_permissions=['can_manage_system_setup'],
                actor=employee,
            )

        UserPermissionOverride.objects.create(
            user=employee,
            permission_name='can_view_audit_log',
            action=UserPermissionOverride.ACTION_GRANT,
        )
        created = services.user_permission_overrides_update(
            employee=employee,
            grant_permissions=['can_view_employees'],
            deny_permissions=['can_add_maintenance'],
            manageable_permission_names={'can_view_employees', 'can_add_maintenance'},
            actor=self.admin_user,
        )
        self.assertEqual(len(created), 2)
        self.assertTrue(UserPermissionOverride.objects.filter(user=employee, permission_name='can_view_audit_log').exists())

    def test_job_title_and_specialty_services(self):
        role = services.job_title_create(title_name='Procurement Officer', actor=self.admin_user)
        other_role, _ = self.create_job_permission('Purchase Reviewer', can_approve_purchase_order=True)
        level = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=other_role,
        )

        perms = services.job_title_permissions_update(
            job_title=role,
            title_name='Senior Procurement Officer',
            permissions_data={
                'can_approve_purchase_order': True,
                'purchase_approval_order': None,
            },
            delegations_by_workflow={ApprovalWorkflow.PURCHASE: [level.pk]},
            actor=self.admin_user,
        )
        role.refresh_from_db()
        self.assertEqual(role.title_name, 'Senior Procurement Officer')
        self.assertTrue(perms.can_bypass_purchase_approval)
        self.assertTrue(ApprovalDelegation.objects.filter(source_job_title=role, approval_level=level).exists())

        with self.assertRaises(ValidationError):
            services.job_title_permissions_update(
                job_title=other_role,
                title_name='Purchase Reviewer',
                permissions_data={'can_approve_purchase_order': False},
                actor=self.admin_user,
            )

        with self.assertRaises(ValidationError):
            services.job_title_delete(job_title=other_role, actor=self.admin_user)

        services.job_title_delete(job_title=role, actor=self.admin_user)
        self.assertFalse(JobTitle.objects.filter(pk=role.pk).exists())

        spec = services.specialty_create(name='Plumbing', description='Pipes', actor=self.admin_user)
        updated_spec = services.specialty_update(
            specialty=spec,
            name='Medical Gases',
            description='O2 lines',
            actor=self.admin_user,
        )
        self.assertEqual(updated_spec.name, 'Medical Gases')

        eng_job, _ = self.create_job_permission('Gas Eng', is_engineer=True)
        self.create_employee('gas_eng', job_title=eng_job, specialty=updated_spec, phone_number='755555555')
        with self.assertRaises(ValidationError):
            services.specialty_delete(specialty=updated_spec, actor=self.admin_user)

        services.specialty_delete(specialty=self.specialty, actor=self.admin_user)
        self.assertFalse(Specialty.objects.filter(pk=self.specialty.pk).exists())

    def test_approval_hierarchy_settings_auth_and_backup_services(self):
        role_a, _ = self.create_job_permission('Approver A')
        role_b, _ = self.create_job_permission('Approver B')

        order_1 = services.add_approval_level(workflow_type=ApprovalWorkflow.STORE_ISSUE, job_title_id=role_a.pk)
        self.assertEqual(order_1, 1)
        with self.assertRaises(ValidationError):
            services.add_approval_level(workflow_type=ApprovalWorkflow.STORE_ISSUE, job_title_id=role_a.pk)

        order_2 = services.add_approval_level(workflow_type=ApprovalWorkflow.STORE_ISSUE, job_title_id=role_b.pk)
        self.assertEqual(order_2, 2)

        level_1 = ApprovalLevel.objects.get(workflow_type=ApprovalWorkflow.STORE_ISSUE, order_number=1)
        level_2 = ApprovalLevel.objects.get(workflow_type=ApprovalWorkflow.STORE_ISSUE, order_number=2)
        services.save_approval_hierarchy_assignments(assignments={
            f'level_{level_1.pk}_job_title': str(role_b.pk),
            f'level_{level_2.pk}_job_title': str(role_a.pk),
        })
        level_1.refresh_from_db()
        self.assertEqual(level_1.job_title, role_b)
        role_b.permissions.refresh_from_db()
        self.assertEqual(role_b.permissions.store_approval_order, 1)

        removed = services.remove_last_approval_level(workflow_type=ApprovalWorkflow.STORE_ISSUE)
        self.assertEqual(removed, 2)

        updated_settings = services.system_settings_update(
            system_name='HMMS Hospital',
            organization_name='General Hospital',
            phone='011223344',
            email='ops@hospital.org',
            actor=self.admin_user,
        )
        self.assertEqual(updated_settings.system_name, 'HMMS Hospital')

        with self.assertRaises(ValidationError):
            services.login_user(username='root_admin', password='wrong')

        factory = RequestFactory()
        request = factory.post('/accounts/login/')
        request.session = self.client.session
        logged_user = services.login_user(username='root_admin', password='password123', request=request)
        self.assertEqual(logged_user, self.admin_user)
        services.logout_user(user=logged_user, request=request)
        self.assertTrue(AuditLog.objects.filter(action_type=AuditLog.ACTION_LOGIN).exists())
        self.assertTrue(AuditLog.objects.filter(action_type=AuditLog.ACTION_LOGOUT).exists())

        import base64, os
        test_key = base64.urlsafe_b64encode(os.urandom(32)).decode('ascii')
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(BACKUP_ROOT=tmpdir, BACKUP_ENCRYPTION_KEY=test_key):
            backup_path = services.backup_create(actor=self.admin_user)
            self.assertTrue(backup_path.exists())
            self.assertTrue(backup_path.name.endswith('.json.enc'))
            downloaded = services.backup_record_download(filename=backup_path.name, actor=self.admin_user)
            self.assertEqual(downloaded, backup_path.resolve())
            self.assertIsNone(services.backup_record_download(filename='missing.json', actor=self.admin_user))
            self.assertTrue(services.backup_delete(filename=backup_path.name, actor=self.admin_user))
            self.assertFalse(backup_path.exists())
            with self.assertRaises(ValidationError):
                services.backup_delete(filename=backup_path.name, actor=self.admin_user)

    def test_audit_log_failure_inside_atomic_does_not_abort_outer_transaction(self):
        with transaction.atomic():
            kept_before = Specialty.objects.create(name='BeforeAuditFailure', description='keep')
            # Real DB NOT NULL constraint failure on action_type=None inside create_audit_log savepoint
            result_db_error = create_audit_log(
                self.admin_user,
                None,
                kept_before,
                description='Real DB IntegrityError should be isolated to savepoint',
            )
            self.assertIsNone(result_db_error)
            self.assertFalse(connection.needs_rollback)

            with patch.object(AuditLog.objects, 'create', side_effect=DatabaseError('Simulated DB failure')):
                result_mock_error = create_audit_log(
                    self.admin_user,
                    AuditLog.ACTION_CREATE,
                    kept_before,
                    description='Simulated DB error should be isolated to savepoint',
                )
            self.assertIsNone(result_mock_error)
            self.assertFalse(connection.needs_rollback)

            kept_after = Specialty.objects.create(name='AfterAuditFailure', description='keep')

        self.assertTrue(Specialty.objects.filter(pk=kept_before.pk).exists())
        self.assertTrue(Specialty.objects.filter(pk=kept_after.pk).exists())

    def test_duplicate_approval_level_constraint_and_service_integrity_conversion(self):
        role_a, _ = self.create_job_permission('Unique Approver A')
        role_b, _ = self.create_job_permission('Unique Approver B')

        services.add_approval_level(workflow_type=ApprovalWorkflow.PURCHASE, job_title_id=role_a.pk)

        with self.assertRaises(ValidationError):
            services.add_approval_level(workflow_type=ApprovalWorkflow.PURCHASE, job_title_id=role_a.pk)

        duplicate_level = ApprovalLevel(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=2,
            job_title=role_a,
        )
        with self.assertRaises(ValidationError):
            duplicate_level.full_clean()

        self.assertTrue(
            any(
                constraint.name == 'unique_approval_level_job_title_per_workflow'
                for constraint in ApprovalLevel._meta.constraints
            )
        )

        # Simulated concurrent IntegrityError during ApprovalLevel.save() converts cleanly to ValidationError
        with patch.object(ApprovalLevel, 'save', side_effect=IntegrityError('duplicate key value')):
            with self.assertRaises(ValidationError):
                services.add_approval_level(workflow_type=ApprovalWorkflow.PURCHASE, job_title_id=role_b.pk)
        self.assertFalse(connection.needs_rollback)

    def test_services_clear_user_permission_cache_on_role_and_override_changes(self):
        emp, _ = self.create_employee('cache_emp', job_title=self.staff_job, phone_number='744444445')
        self.assertFalse(user_has_role_permission(emp, 'can_view_employees'))

        services.user_permission_overrides_update(
            employee=emp,
            grant_permissions=['can_view_employees'],
            deny_permissions=[],
            actor=self.admin_user,
        )
        self.assertTrue(user_has_role_permission(emp, 'can_view_employees'))

        admin_job, _ = self.create_job_permission('Promoted Admin', can_manage_system_setup=True)
        services.employee_update(
            employee=emp,
            username='cache_emp',
            job_title=admin_job,
            phone_number='744444445',
            actor=self.admin_user,
        )
        self.assertTrue(user_can_manage_system_setup(emp))

        services.employee_toggle_active(employee=emp, actor=self.admin_user)
        self.assertFalse(hasattr(emp, '_effective_permissions_cache'))

    def test_system_settings_logo_validation_and_orphan_cleanup(self):
        import io
        from PIL import Image

        def make_image_upload(filename: str, fmt: str, size=(64, 64), color='navy') -> SimpleUploadedFile:
            buf = io.BytesIO()
            Image.new('RGB', size, color=color).save(buf, format=fmt)
            content_type = f'image/{fmt.lower()}'
            return SimpleUploadedFile(filename, buf.getvalue(), content_type=content_type)

        with tempfile.TemporaryDirectory() as media_dir, override_settings(MEDIA_ROOT=media_dir):
            # 1. Invalid image content rejected
            bad_file = SimpleUploadedFile('evil.png', b'not-a-valid-png', content_type='image/png')
            with self.assertRaises(ValidationError) as exc_ctx:
                services.system_settings_update(
                    system_name='HMMS',
                    logo=bad_file,
                    actor=self.admin_user,
                )
            self.assertIn('logo', exc_ctx.exception.message_dict)

            # 2. Unsupported format (GIF) rejected
            gif_file = make_image_upload('logo.gif', 'GIF')
            with self.assertRaises(ValidationError) as exc_ctx:
                services.system_settings_update(
                    system_name='HMMS',
                    logo=gif_file,
                    actor=self.admin_user,
                )
            self.assertIn('logo', exc_ctx.exception.message_dict)

            # 3. Oversized (> 2 MB) rejected
            oversized = SimpleUploadedFile('big.png', b'\x89PNG\r\n\x1a\n' + (b'0' * (2 * 1024 * 1024 + 10)), content_type='image/png')
            with self.assertRaises(ValidationError) as exc_ctx:
                services.system_settings_update(
                    system_name='HMMS',
                    logo=oversized,
                    actor=self.admin_user,
                )
            self.assertIn('logo', exc_ctx.exception.message_dict)

            # 4. Excessive pixel dimensions (> 4096) rejected
            huge_dim = make_image_upload('huge.png', 'PNG', size=(4100, 100))
            with self.assertRaises(ValidationError) as exc_ctx:
                services.system_settings_update(
                    system_name='HMMS',
                    logo=huge_dim,
                    actor=self.admin_user,
                )
            self.assertIn('logo', exc_ctx.exception.message_dict)

            # 5. Valid upload saved cleanly
            with self.captureOnCommitCallbacks(execute=True):
                settings_obj = services.system_settings_update(
                    system_name='HMMS',
                    logo=make_image_upload('logo_v1.png', 'PNG', color='blue'),
                    actor=self.admin_user,
                )
            logo_v1_name = settings_obj.logo.name
            logo_v1_path = Path(media_dir) / logo_v1_name
            self.assertTrue(logo_v1_path.exists())

            # 6. Replacement deletes previous file on commit
            with self.captureOnCommitCallbacks(execute=True):
                settings_obj = services.system_settings_update(
                    settings_obj=settings_obj,
                    system_name='HMMS',
                    logo=make_image_upload('logo_v2.webp', 'WEBP', color='green'),
                    actor=self.admin_user,
                )
            logo_v2_name = settings_obj.logo.name
            logo_v2_path = Path(media_dir) / logo_v2_name
            self.assertNotEqual(logo_v1_name, logo_v2_name)
            self.assertFalse(logo_v1_path.exists())
            self.assertTrue(logo_v2_path.exists())

            # 7. Clearing logo deletes old file on commit
            with self.captureOnCommitCallbacks(execute=True):
                settings_obj = services.system_settings_update(
                    settings_obj=settings_obj,
                    system_name='HMMS',
                    logo=False,
                    actor=self.admin_user,
                )
            self.assertFalse(bool(settings_obj.logo))
            self.assertFalse(logo_v2_path.exists())


class AccountsViewsTests(AccountsTestMixin, TestCase):
    def setUp(self):
        cache.set('licensing:system_status:valid', True, timeout=7200)
        self.building = Building.objects.create(name='East Building')
        self.floor = Floor.objects.create(building=self.building, name='Ground Floor')
        self.department = Department.objects.create(floor=self.floor, name='Emergency')
        self.specialty = Specialty.objects.create(name='Electronics', description='Medical electronics')

        self.admin_user, self.admin_profile = self.create_employee(
            'admin_view',
            first_name='Admin',
            last_name='User',
            email='admin_view@example.com',
            phone_number='711111111',
            employee_id='ADM-100',
            can_manage_system_setup=True,
        )
        self.plain_user, self.plain_profile = self.create_employee(
            'plain_view',
            first_name='Plain',
            last_name='User',
            phone_number='722222222',
            employee_id='PLN-100',
        )
        self.staff_job, _ = self.create_job_permission('Staff', can_add_maintenance=True)

    def tearDown(self):
        cache.delete('licensing:system_status:valid')

    def test_permissions_and_home_dashboard_redirects(self):
        self.assertRedirects(
            self.client.get(reverse('employees')),
            f"{reverse('login')}?next={reverse('employees')}",
            fetch_redirect_response=False,
        )

        self.client.force_login(self.plain_user)
        for route in (
            'employees',
            'add_employee',
            'roles',
            'specialties',
            'audit_logs',
            'system_settings',
            'backup_list',
            'approval_hierarchy_settings',
        ):
            self.assertEqual(self.client.get(reverse(route)).status_code, 403, msg=route)

        self.assertRedirects(self.client.get(reverse('home_redirect')), reverse('profile'), fetch_redirect_response=False)
        self.assertRedirects(self.client.get(reverse('dashboard')), reverse('home_redirect'), fetch_redirect_response=False)

        self.client.force_login(self.admin_user)
        self.assertRedirects(
            self.client.get(reverse('home_redirect')),
            reverse('employees'),
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.get(reverse('dashboard')),
            reverse('maintenance_dashboard'),
            fetch_redirect_response=False,
        )

        dashboard_user, _ = self.create_employee(
            'dash_view',
            phone_number='799999999',
            employee_id='DSH-100',
            can_view_dashboard=True,
        )
        self.client.force_login(dashboard_user)
        self.assertRedirects(
            self.client.get(reverse('home_redirect')),
            reverse('maintenance_dashboard'),
            fetch_redirect_response=False,
        )

    def test_global_search_json_schema_and_permissions(self):
        self.client.force_login(self.admin_user)
        short_resp = self.client.get(reverse('global_search'), {'q': 'a'})
        self.assertEqual(short_resp.status_code, 200)
        self.assertEqual(short_resp.json(), {'results': []})

        resp = self.client.get(reverse('global_search'), {'q': 'PLN-100'})
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertIn('results', payload)
        self.assertTrue(payload['results'])
        self.assertEqual(set(payload['results'][0].keys()), {'type', 'title', 'description', 'url'})

        self.client.force_login(self.plain_user)
        plain_resp = self.client.get(reverse('global_search'), {'q': 'PLN-100'})
        self.assertEqual(plain_resp.json(), {'results': []})

    def test_employee_views_crud_permissions_and_profile(self):
        self.client.force_login(self.admin_user)

        list_resp = self.client.get(reverse('employees'), {'q': 'Plain', 'status': 'active', 'ordering': 'name'})
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(list(list_resp.context['employees']), [self.plain_user])
        self.assertTrue(list_resp.context['can_add_employees'])
        self.assertTrue(list_resp.context['has_active_filters'])
        self.assertEqual(list_resp.context['applied_filters_count'], 3)
        self.assertIn('job_title_options', list_resp.context)
        self.assertIn('department_options', list_resp.context)

        create_resp = self.client.post(reverse('add_employee'), {
            'username': 'created_emp',
            'first_name': 'Noor',
            'last_name': 'Saeed',
            'email': 'noor@example.com',
            'password': 'password123',
            'confirm_password': 'password123',
            'job_title': self.staff_job.pk,
            'phone_number': '733333333',
            'employee_id': 'CRT-300',
        })
        self.assertRedirects(create_resp, reverse('employees'), fetch_redirect_response=False)
        created = User.objects.get(username='created_emp')

        self.assertRedirects(
            self.client.get(reverse('employee_detail', args=[self.admin_user.pk])),
            reverse('profile'),
            fetch_redirect_response=False,
        )
        detail_resp = self.client.get(reverse('employee_detail', args=[created.pk]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertEqual(detail_resp.context['employee'], created)
        self.assertIn('stats', detail_resp.context)
        self.assertIn('role_data', detail_resp.context)

        edit_resp = self.client.post(reverse('edit_employee', args=[created.pk]), {
            'username': 'created_emp',
            'first_name': 'Noor Edited',
            'last_name': 'Saeed',
            'email': 'noor@example.com',
            'password': '',
            'confirm_password': '',
            'job_title': self.staff_job.pk,
            'phone_number': '733333334',
            'employee_id': 'CRT-300',
        })
        self.assertRedirects(edit_resp, reverse('employees'), fetch_redirect_response=False)
        created.refresh_from_db()
        self.assertEqual(created.first_name, 'Noor Edited')
        self.assertTrue(created.check_password('password123'))

        perm_resp = self.client.post(reverse('employee_permissions', args=[created.pk]), {
            'grant_permissions': ['can_view_employees'],
            'deny_permissions': [],
        })
        self.assertRedirects(perm_resp, reverse('employee_permissions', args=[created.pk]), fetch_redirect_response=False)
        self.assertTrue(selectors.user_has_role_permission(user=created, role_field='can_view_employees'))

        toggle_resp = self.client.post(reverse('toggle_employee_active', args=[created.pk]))
        self.assertRedirects(toggle_resp, reverse('employee_detail', args=[created.pk]), fetch_redirect_response=False)
        created.refresh_from_db()
        self.assertFalse(created.is_active)

        self_toggle_resp = self.client.post(reverse('toggle_employee_active', args=[self.admin_user.pk]))
        self.assertRedirects(self_toggle_resp, reverse('profile'), fetch_redirect_response=False)

        delete_resp = self.client.post(reverse('delete_employee', args=[created.pk]))
        self.assertRedirects(delete_resp, reverse('employees'), fetch_redirect_response=False)
        self.assertFalse(User.objects.filter(pk=created.pk).exists())

        profile_resp = self.client.get(reverse('profile'))
        self.assertEqual(profile_resp.status_code, 200)
        pwd_resp = self.client.post(reverse('change_my_password'), {
            'old_password': 'password123',
            'new_password': 'newpassword99',
            'confirm_password': 'newpassword99',
        })
        self.assertRedirects(pwd_resp, reverse('profile'), fetch_redirect_response=False)
        self.admin_user.refresh_from_db()
        self.assertTrue(self.admin_user.check_password('newpassword99'))

    def test_job_title_specialty_and_audit_log_views(self):
        self.client.force_login(self.admin_user)

        roles_resp = self.client.get(reverse('roles'), {'q': 'Staff'})
        self.assertEqual(roles_resp.status_code, 200)
        self.assertEqual(list(roles_resp.context['job_titles']), [self.staff_job])

        add_role_resp = self.client.post(reverse('add_role'), {'title_name': 'Warehouse Lead'})
        created_role = JobTitle.objects.get(title_name='Warehouse Lead')
        self.assertRedirects(
            add_role_resp,
            reverse('job_title_permissions', args=[created_role.pk]),
            fetch_redirect_response=False,
        )

        role_detail_resp = self.client.get(reverse('job_title_detail', args=[created_role.pk]))
        self.assertEqual(role_detail_resp.status_code, 200)
        self.assertIn('approval_summary', role_detail_resp.context)

        edit_perm_resp = self.client.post(reverse('job_title_permissions', args=[created_role.pk]), {
            'job_title_name': 'Warehouse Supervisor',
            'can_issue_from_store': 'on',
        })
        self.assertRedirects(edit_perm_resp, reverse('roles'), fetch_redirect_response=False)
        created_role.refresh_from_db()
        self.assertEqual(created_role.title_name, 'Warehouse Supervisor')
        self.assertTrue(created_role.permissions.can_issue_from_store)

        del_role_resp = self.client.post(reverse('delete_role', args=[created_role.pk]))
        self.assertRedirects(del_role_resp, reverse('roles'), fetch_redirect_response=False)
        self.assertFalse(JobTitle.objects.filter(pk=created_role.pk).exists())

        add_spec_resp = self.client.post(reverse('add_specialty'), {'name': 'Optics', 'description': 'Scopes'})
        self.assertRedirects(add_spec_resp, reverse('specialties'), fetch_redirect_response=False)
        spec = Specialty.objects.get(name='Optics')

        edit_spec_resp = self.client.post(reverse('edit_specialty', args=[spec.pk]), {'name': 'Optics Pro', 'description': 'Updated'})
        self.assertRedirects(edit_spec_resp, reverse('specialties'), fetch_redirect_response=False)
        spec.refresh_from_db()
        self.assertEqual(spec.name, 'Optics Pro')

        spec_list_resp = self.client.get(reverse('specialties'), {'q': 'Optics Pro'})
        self.assertEqual(spec_list_resp.status_code, 200)
        self.assertEqual(list(spec_list_resp.context['specialties']), [spec])

        del_spec_resp = self.client.post(reverse('delete_specialty', args=[spec.pk]))
        self.assertRedirects(del_spec_resp, reverse('specialties'), fetch_redirect_response=False)
        self.assertFalse(Specialty.objects.filter(pk=spec.pk).exists())

        log = AuditLog.objects.order_by('-created_at').first()
        audit_list_resp = self.client.get(reverse('audit_logs'))
        self.assertEqual(audit_list_resp.status_code, 200)
        self.assertNotIn('model_names', audit_list_resp.context)
        audit_detail_resp = self.client.get(reverse('audit_log_detail', args=[log.pk]))
        self.assertEqual(audit_detail_resp.status_code, 200)
        self.assertEqual(audit_detail_resp.context['audit_log'], log)

    def test_system_settings_backup_and_auth_views(self):
        self.client.force_login(self.admin_user)

        settings_resp = self.client.get(reverse('system_settings'))
        self.assertEqual(settings_resp.status_code, 200)
        self.assertIn('settings_obj', settings_resp.context)

        customize_resp = self.client.post(reverse('system_settings_customize'), {
            'system_name': 'Refactored HMMS',
            'organization_name': 'City Hospital',
            'phone': '0123456',
            'email': 'info@cityhospital.org',
            'address': 'Main St',
            'footer_text': 'Footer',
            'maintenance_policy_notes': 'Notes',
        })
        self.assertRedirects(customize_resp, reverse('system_settings'), fetch_redirect_response=False)
        self.assertEqual(SystemSettings.get_solo().system_name, 'Refactored HMMS')

        import base64, os
        test_key = base64.urlsafe_b64encode(os.urandom(32)).decode('ascii')
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(BACKUP_ROOT=tmpdir, BACKUP_ENCRYPTION_KEY=test_key):
            list_resp = self.client.get(reverse('backup_list'))
            self.assertEqual(list_resp.status_code, 200)

            create_resp = self.client.post(reverse('create_backup'))
            self.assertRedirects(create_resp, reverse('backup_list'), fetch_redirect_response=False)
            backups = selectors.get_backups_list()
            self.assertEqual(len(backups), 1)
            filename = backups[0].filename

            dl_resp = self.client.get(reverse('download_backup', args=[filename]))
            self.assertEqual(dl_resp.status_code, 200)
            dl_resp.close()

            with override_settings(USE_NGINX_X_ACCEL_REDIRECT=True):
                accel_resp = self.client.get(reverse('download_backup', args=[filename]))
                self.assertEqual(accel_resp.status_code, 200)
                self.assertEqual(accel_resp.content, b'')
                self.assertEqual(accel_resp['X-Accel-Redirect'], f'/protected_backups/{filename}')
                self.assertEqual(accel_resp['Content-Disposition'], f'attachment; filename="{filename}"')
                self.assertEqual(accel_resp['Content-Type'], 'application/octet-stream')

            self.assertEqual(self.client.get(reverse('download_backup', args=['nonexistent.json'])).status_code, 404)

            del_resp = self.client.post(reverse('delete_backup', args=[filename]))
            self.assertRedirects(del_resp, reverse('backup_list'), fetch_redirect_response=False)
            self.assertEqual(selectors.get_backups_list(), [])

        logout_resp = self.client.post(reverse('logout'))
        self.assertRedirects(logout_resp, reverse('login'), fetch_redirect_response=False)

        bad_login = self.client.post(reverse('login'), {'username': 'plain_view', 'password': 'wrong'})
        self.assertEqual(bad_login.status_code, 200)

        good_login = self.client.post(reverse('login'), {
            'username': 'plain_view',
            'password': 'password123',
            'next': reverse('profile'),
        })
        self.assertRedirects(good_login, reverse('profile'), fetch_redirect_response=False)

    def test_employees_job_titles_and_specialties_pagination_preserves_filters(self):
        self.client.force_login(self.admin_user)

        for index in range(1, 28):
            self.create_employee(
                f'pag_emp_{index:02d}',
                first_name=f'PagEmp{index:02d}',
                job_title=self.staff_job,
                phone_number=f'755000{index:03d}',
                employee_id=f'PG-EMP-{index:02d}',
            )
            self.create_job_permission(f'PagRole{index:02d}')
            Specialty.objects.create(name=f'PagSpec{index:02d}', description='Filtered specialty')
        Specialty.objects.create(name='OtherUnmatchedSpec', description='Excluded')

        for route_name, context_key, prefix in (
            ('employees', 'employees', 'PagEmp'),
            ('roles', 'job_titles', 'PagRole'),
            ('specialties', 'specialties', 'PagSpec'),
        ):
            page1 = self.client.get(reverse(route_name), {'q': prefix, 'ordering': 'name'})
            self.assertEqual(page1.status_code, 200, msg=route_name)
            self.assertTrue(page1.context['is_paginated'], msg=route_name)
            self.assertEqual(len(page1.context[context_key]), 25, msg=route_name)
            self.assertEqual(page1.context['page_obj'].paginator.num_pages, 2, msg=route_name)
            self.assertIn(f'q={prefix}', page1.context['filter_query_string'], msg=route_name)
            self.assertIn('ordering=name', page1.context['filter_query_string'], msg=route_name)
            self.assertContains(page1, f'?q={prefix}&amp;ordering=name&page=2')

            page2 = self.client.get(reverse(route_name), {'q': prefix, 'ordering': 'name', 'page': 2})
            self.assertEqual(page2.status_code, 200, msg=route_name)
            self.assertEqual(page2.context['page_obj'].number, 2, msg=route_name)
            self.assertEqual(len(page2.context[context_key]), 2, msg=route_name)

    def test_sidebar_engineer_avatar_and_system_settings_cache_ttl(self):
        engineer_user, _ = self.create_employee(
            'sidebar_eng',
            phone_number='766666661',
            employee_id='SB-ENG-1',
            is_engineer=True,
        )
        self.client.force_login(engineer_user)
        eng_resp = self.client.get(reverse('profile'))
        self.assertEqual(eng_resp.status_code, 200)
        self.assertContains(eng_resp, 'img/faces/engineer.jpg')
        self.assertNotContains(eng_resp, 'img/faces/manager.jpg')

        self.client.force_login(self.plain_user)
        plain_resp = self.client.get(reverse('profile'))
        self.assertEqual(plain_resp.status_code, 200)
        self.assertContains(plain_resp, 'img/faces/manager.jpg')
        self.assertNotContains(plain_resp, 'img/faces/engineer.jpg')

        cache.delete(accounts_context_processors.SYSTEM_SETTINGS_CACHE_KEY)
        factory = RequestFactory()
        req = factory.get('/')
        req.user = self.plain_user
        with patch.object(cache, 'set', wraps=cache.set) as mock_cache_set:
            accounts_context_processors.system_settings(req)
        mock_cache_set.assert_called_once()
        _, _, timeout = mock_cache_set.call_args[0]
        self.assertEqual(timeout, accounts_context_processors.SYSTEM_SETTINGS_CACHE_TIMEOUT)
        self.assertGreater(timeout, 0)

        settings_obj = SystemSettings.get_solo()
        settings_obj.system_name = 'Updated Cached Name'
        settings_obj.save()
        self.assertIsNone(cache.get(accounts_context_processors.SYSTEM_SETTINGS_CACHE_KEY))


class EncryptedBackupAndRestoreTests(AccountsTestMixin, TestCase):
    def setUp(self):
        import base64
        import os

        cache.set('licensing:system_status:valid', True, timeout=7200)
        self.backup_key = base64.urlsafe_b64encode(os.urandom(32)).decode('ascii')
        self.wrong_key = base64.urlsafe_b64encode(os.urandom(32)).decode('ascii')
        self.admin_user, _ = self.create_employee('backup_admin', employee_id='ADM-BK-1', can_manage_system_setup=True)
        self.backup_operator, _ = self.create_employee('backup_op', employee_id='BK-OP-1', can_manage_backups=True)
        self.plain_user, _ = self.create_employee('backup_plain', employee_id='BK-PL-1')
        self.specialty_before = Specialty.objects.create(name='BeforeBackupSpecialty', description='Keep')

    def tearDown(self):
        cache.delete('licensing:system_status:valid')

    def test_backup_creation_requires_valid_key_and_encrypts_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(BACKUP_ROOT=tmpdir, BACKUP_ENCRYPTION_KEY=''):
                with self.assertRaises(ValidationError):
                    services.backup_create(actor=self.admin_user)
                self.assertEqual(list(Path(tmpdir).iterdir()), [])

            with override_settings(BACKUP_ROOT=tmpdir, BACKUP_ENCRYPTION_KEY='too-short'):
                with self.assertRaises(ValidationError):
                    services.backup_create(actor=self.admin_user)

            with override_settings(BACKUP_ROOT=tmpdir, BACKUP_ENCRYPTION_KEY=self.backup_key):
                backup_path = services.backup_create(actor=self.backup_operator)
                raw = backup_path.read_bytes()
                self.assertTrue(backup_path.name.endswith('.json.enc'))
                self.assertTrue(raw.startswith(b'HMMSBK02'))
                self.assertNotIn(b'BeforeBackupSpecialty', raw)
                self.assertNotIn(b'"model":', raw)

                from accounts.backup_service import decrypt_backup_bytes
                decrypted = decrypt_backup_bytes(encrypted_bytes=raw)
                self.assertIn(b'BeforeBackupSpecialty', decrypted)

    def test_unauthorized_users_blocked_from_backup_and_restore(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(
            BACKUP_ROOT=tmpdir,
            BACKUP_ENCRYPTION_KEY=self.backup_key,
        ):
            backup_path = services.backup_create(actor=self.admin_user)

            with self.assertRaises(PermissionDenied):
                services.backup_create(actor=self.plain_user)
            with self.assertRaises(PermissionDenied):
                services.backup_restore(filename=backup_path.name, actor=self.plain_user)
            with self.assertRaises(PermissionDenied):
                services.backup_restore(filename=backup_path.name, actor=None)

            self.client.force_login(self.plain_user)
            self.assertEqual(self.client.get(reverse('backup_list')).status_code, 403)
            self.assertEqual(self.client.post(reverse('create_backup')).status_code, 403)
            self.assertEqual(self.client.post(reverse('restore_backup', args=[backup_path.name])).status_code, 403)

            # GET on restore_backup is disallowed (POST-only)
            self.client.force_login(self.admin_user)
            self.assertEqual(self.client.get(reverse('restore_backup', args=[backup_path.name])).status_code, 405)

    def test_tampered_wrong_key_invalid_payload_and_traversal_rejected_safely(self):
        from accounts.backup_service import encrypt_backup_bytes

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(
            BACKUP_ROOT=tmpdir,
            BACKUP_ENCRYPTION_KEY=self.backup_key,
        ):
            backup_path = services.backup_create(actor=self.admin_user)
            Specialty.objects.create(name='LiveMarker', description='MustStay')

            # 1. Path traversal attempt
            with self.assertRaises(ValidationError):
                services.backup_restore(filename='../evil.json.enc', actor=self.admin_user)

            # 2. Tampered ciphertext (flip last byte in AEAD tag)
            tampered_path = Path(tmpdir) / 'backup_2026_12_14_010000.json.enc'
            raw = bytearray(backup_path.read_bytes())
            raw[-1] ^= 0xFF
            tampered_path.write_bytes(bytes(raw))
            with self.assertRaises(ValidationError):
                services.backup_restore(filename=tampered_path.name, actor=self.admin_user)

            # 3. Wrong decryption key
            with override_settings(BACKUP_ENCRYPTION_KEY=self.wrong_key):
                with self.assertRaises(ValidationError):
                    services.backup_restore(filename=backup_path.name, actor=self.admin_user)

            # 4. Unencrypted plaintext file rejected
            plain_path = Path(tmpdir) / 'backup_2026_12_14_010001.json'
            plain_path.write_text('[{"model": "auth.user", "pk": 1, "fields": {}}]', encoding='utf-8')
            with self.assertRaises(ValidationError):
                services.backup_restore(filename=plain_path.name, actor=self.admin_user)

            # 5. Encrypted empty/missing-models JSON rejected during staging validation
            bad_json_path = Path(tmpdir) / 'backup_2026_12_14_010002.json.enc'
            bad_json_path.write_bytes(encrypt_backup_bytes(plaintext=b'[]'))
            with self.assertRaises(ValidationError):
                services.backup_restore(filename=bad_json_path.name, actor=self.admin_user)

            # 6. Encrypted corrupt SQLite header rejected during staging validation
            bad_sqlite_path = Path(tmpdir) / 'backup_2026_12_14_010003.enc'
            bad_sqlite_path.write_bytes(encrypt_backup_bytes(plaintext=b'SQLite format 3\x00corrupt'))
            with self.assertRaises(ValidationError):
                services.backup_restore(filename=bad_sqlite_path.name, actor=self.admin_user)

            # Live DB untouched and failures logged
            self.assertTrue(Specialty.objects.filter(name='LiveMarker').exists())
            self.assertGreaterEqual(
                AuditLog.objects.filter(
                    action_type=AuditLog.ACTION_STATUS_CHANGE,
                    new_data__operation='backup_restore',
                    new_data__status='failed',
                ).count(),
                5,
            )

    def test_mid_restore_failure_rolls_back_cleanly(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(
            BACKUP_ROOT=tmpdir,
            BACKUP_ENCRYPTION_KEY=self.backup_key,
        ):
            backup_path = services.backup_create(actor=self.admin_user)
            Specialty.objects.create(name='RollbackSentinel', description='MustSurvive')

            real_call_command = __import__('django.core.management', fromlist=['call_command']).call_command

            def fail_on_loaddata(name, *args, **kwargs):
                if name == 'loaddata':
                    raise RuntimeError('Simulated loaddata crash')
                return real_call_command(name, *args, **kwargs)

            with patch('accounts.backup_service.call_command', side_effect=fail_on_loaddata):
                with self.assertRaises(ValidationError):
                    services.backup_restore(filename=backup_path.name, actor=self.admin_user)

            self.assertTrue(Specialty.objects.filter(name='RollbackSentinel').exists())
            self.assertTrue(
                AuditLog.objects.filter(
                    action_type=AuditLog.ACTION_STATUS_CHANGE,
                    new_data__operation='backup_restore',
                    new_data__status='failed',
                ).exists()
            )

    def test_valid_encrypted_backup_restore_end_to_end_via_view(self):
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(
            BACKUP_ROOT=tmpdir,
            BACKUP_ENCRYPTION_KEY=self.backup_key,
        ):
            self.client.force_login(self.backup_operator)
            create_resp = self.client.post(reverse('create_backup'))
            self.assertRedirects(create_resp, reverse('backup_list'), fetch_redirect_response=False)

            backups = selectors.get_backups_list()
            self.assertEqual(len(backups), 1)
            backup_filename = backups[0].filename
            self.assertTrue(backups[0].is_encrypted)

            list_resp = self.client.get(reverse('backup_list'))
            self.assertEqual(list_resp.status_code, 200)
            self.assertTrue(list_resp.context['can_restore_backups'])
            self.assertContains(list_resp, reverse('restore_backup', args=[backup_filename]))

            # Mutate DB after backup
            Specialty.objects.create(name='AfterBackupOnly', description='ShouldBeRemoved')
            self.assertTrue(Specialty.objects.filter(name='AfterBackupOnly').exists())

            # Restore via POST view
            restore_resp = self.client.post(reverse('restore_backup', args=[backup_filename]), follow=True)
            self.assertEqual(restore_resp.status_code, 200)
            self.assertContains(restore_resp, 'تمت استعادة النسخة الاحتياطية بنجاح.')

            # Pre-restore safety snapshot created + DB state restored
            self.assertEqual(len(selectors.get_backups_list()), 2)
            self.assertTrue(Specialty.objects.filter(name='BeforeBackupSpecialty').exists())
            self.assertFalse(Specialty.objects.filter(name='AfterBackupOnly').exists())

            success_log = AuditLog.objects.filter(
                action_type=AuditLog.ACTION_STATUS_CHANGE,
                new_data__operation='backup_restore',
                new_data__status='success',
            ).first()
            self.assertIsNotNone(success_log)
            self.assertEqual(success_log.new_data['filename'], backup_filename)
            self.assertTrue(success_log.new_data.get('safety_backup', '').endswith('.json.enc'))

    def test_chunked_v2_aead_reordering_truncation_and_legacy_v1_restore(self):
        import io
        import os
        import struct
        from django.core.management import call_command
        from accounts.backup_service import (
            BACKUP_MAGIC_HEADER_V2,
            NONCE_SIZE,
            decrypt_backup_file,
            encrypt_backup_bytes,
            encrypt_backup_file,
        )

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(
            BACKUP_ROOT=tmpdir,
            BACKUP_ENCRYPTION_KEY=self.backup_key,
        ):
            src_path = Path(tmpdir) / 'multi_chunk.bin'
            enc_path = Path(tmpdir) / 'multi_chunk.enc'
            dec_path = Path(tmpdir) / 'multi_chunk_out.bin'
            payload = os.urandom(3500)
            src_path.write_bytes(payload)

            encrypt_backup_file(source_path=src_path, dest_path=enc_path, chunk_size=1024)
            decrypt_backup_file(source_path=enc_path, dest_path=dec_path)
            self.assertEqual(dec_path.read_bytes(), payload)

            # Parse chunks to verify unique nonces and test reordering / truncation / trailing bytes
            raw = enc_path.read_bytes()
            self.assertTrue(raw.startswith(BACKUP_MAGIC_HEADER_V2))
            offset = len(BACKUP_MAGIC_HEADER_V2) + 4
            chunks = []
            nonces = []
            while offset < len(raw):
                nonce = raw[offset + 1:offset + 1 + NONCE_SIZE]
                (ct_len,) = struct.unpack('>I', raw[offset + 1 + NONCE_SIZE:offset + 1 + NONCE_SIZE + 4])
                end = offset + 1 + NONCE_SIZE + 4 + ct_len
                chunks.append(raw[offset:end])
                nonces.append(nonce)
                offset = end
            self.assertEqual(len(chunks), 4)
            self.assertEqual(len(set(nonces)), 4)

            # Reordering chunk 0 and chunk 1 must fail AEAD check
            reordered_path = Path(tmpdir) / 'reordered.enc'
            reordered_path.write_bytes(raw[:12] + chunks[1] + chunks[0] + chunks[2] + chunks[3])
            with self.assertRaises(ValidationError):
                decrypt_backup_file(source_path=reordered_path, dest_path=dec_path)

            # Truncating final chunk must fail
            truncated_path = Path(tmpdir) / 'truncated.enc'
            truncated_path.write_bytes(raw[:12] + chunks[0] + chunks[1] + chunks[2])
            with self.assertRaises(ValidationError):
                decrypt_backup_file(source_path=truncated_path, dest_path=dec_path)

            # Trailing unauthenticated byte after final chunk must fail
            trailing_path = Path(tmpdir) / 'trailing.enc'
            trailing_path.write_bytes(raw + b'\x00')
            with self.assertRaises(ValidationError):
                decrypt_backup_file(source_path=trailing_path, dest_path=dec_path)

            # Legacy HMMSBK01 encrypted backup can still be restored cleanly
            dump_buf = io.StringIO()
            call_command('dumpdata', '--natural-foreign', '--natural-primary', stdout=dump_buf)
            legacy_v1_bytes = encrypt_backup_bytes(plaintext=dump_buf.getvalue().encode('utf-8'))
            self.assertTrue(legacy_v1_bytes.startswith(b'HMMSBK01'))
            legacy_path = Path(tmpdir) / 'backup_2026_12_10_010000.json.enc'
            legacy_path.write_bytes(legacy_v1_bytes)

            Specialty.objects.create(name='AfterLegacyV1', description='RemovedByV1Restore')
            services.backup_restore(filename=legacy_path.name, actor=self.admin_user)
            self.assertTrue(Specialty.objects.filter(name='BeforeBackupSpecialty').exists())
            self.assertFalse(Specialty.objects.filter(name='AfterLegacyV1').exists())

    def test_backup_retention_pruning_and_postgres_cli_streaming(self):
        import os
        import subprocess
        from accounts import backup_service

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(
            BACKUP_ROOT=tmpdir,
            BACKUP_ENCRYPTION_KEY=self.backup_key,
            BACKUP_RETENTION_COUNT=3,
        ):
            created_paths = []
            for idx in range(5):
                p = services.backup_create(actor=self.admin_user)
                os.utime(p, (1_700_000_000 + idx * 10, 1_700_000_000 + idx * 10))
                created_paths.append(p)

            # Trigger one more creation to enforce retention on mtime-ordered files
            newest = services.backup_create(actor=self.admin_user)
            os.utime(newest, (1_700_000_100, 1_700_000_100))
            backup_service.prune_old_backups()
            remaining = {b.filename for b in selectors.get_backups_list()}
            self.assertEqual(len(remaining), 3)
            self.assertIn(newest.name, remaining)

            # Restoring oldest remaining backup must NOT delete it even with retention=2
            oldest_remaining = sorted(selectors.get_backups_list(), key=lambda b: b.created_at)[0].filename
            with override_settings(BACKUP_RETENTION_COUNT=2):
                services.backup_restore(filename=oldest_remaining, actor=self.admin_user)
                after_restore_names = {b.filename for b in selectors.get_backups_list()}
                self.assertIn(oldest_remaining, after_restore_names)

        # PostgreSQL pg_dump / pg_restore streaming path (mocked binaries & DB config)
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(
            BACKUP_ROOT=tmpdir,
            BACKUP_ENCRYPTION_KEY=self.backup_key,
            DATABASES={
                'default': {
                    'ENGINE': 'django.db.backends.postgresql',
                    'NAME': 'servicing_db',
                    'USER': 'postgres',
                    'PASSWORD': 'secret',
                    'HOST': 'db',
                    'PORT': '5432',
                }
            },
        ):
            def fake_which(name: str):
                return f'/usr/bin/{name}' if name in ('pg_dump', 'pg_restore') else None

            def fake_run(cmd, env=None, capture_output=False, text=False, check=False):
                if cmd[0] == 'pg_dump':
                    out_file = Path(cmd[cmd.index('-f') + 1])
                    out_file.write_bytes(b'PGDMP\x01\x0e\x00mock-custom-dump')
                    return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
                if cmd[0] == 'pg_restore' and '--list' in cmd:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout='1; 0 0 TABLE public django_migrations postgres\n2; 0 0 TABLE public auth_user postgres\n3; 0 0 TABLE public accounts_profile postgres\n',
                        stderr='',
                    )
                if cmd[0] == 'pg_restore':
                    return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
                raise AssertionError(f'Unexpected command: {cmd}')

            with patch('accounts.backup_service.shutil.which', side_effect=fake_which), patch(
                'accounts.backup_service.subprocess.run', side_effect=fake_run
            ) as mock_run:
                pg_backup = backup_service.create_database_backup(prune=False)
                self.assertTrue(pg_backup.name.endswith('.enc'))
                self.assertFalse(pg_backup.name.endswith('.json.enc'))
                self.assertTrue(pg_backup.read_bytes().startswith(b'HMMSBK02'))

                kind, staged = backup_service.decrypt_and_stage_backup(backup_path=pg_backup)
                try:
                    self.assertEqual(kind, 'pgdump')
                    backup_service.apply_staged_backup(payload_kind=kind, staged_path=staged)
                finally:
                    staged.unlink(missing_ok=True)
                self.assertTrue(any(call.args[0][0] == 'pg_restore' and '-d' in call.args[0] for call in mock_run.call_args_list))

            # Fallback to JSON when pg_dump binary is absent
            with patch('accounts.backup_service.shutil.which', return_value=None):
                fallback_backup = backup_service.create_database_backup(prune=False)
                self.assertTrue(fallback_backup.name.endswith('.json.enc'))
