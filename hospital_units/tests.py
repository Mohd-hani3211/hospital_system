import html
import re
from unittest.mock import patch
from urllib.parse import parse_qs

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db.models.query import QuerySet
from django.http import QueryDict
from django.test import TestCase
from django.urls import reverse

from accounts.models import AuditLog, JobTitle, JobTitlePermission, Profile

from . import selectors, services
from .models import Building, Department, Floor


class HospitalUnitsTestMixin:
    def create_user_with_permissions(self, username: str, **permission_flags) -> User:
        job_title = JobTitle.objects.create(title_name=f'Title-{username}')
        JobTitlePermission.objects.create(job_title=job_title, **permission_flags)
        user = User.objects.create_user(username=username, password='password123')
        Profile.objects.create(
            user=user,
            job_title=job_title,
            phone_number='0500000000',
            employee_id=f'EMP-{username}',
        )
        return user


class HospitalUnitsSelectorsTests(HospitalUnitsTestMixin, TestCase):
    def setUp(self):
        self.b1 = Building.objects.create(name='Alpha Building', description='Main wing')
        self.b2 = Building.objects.create(name='Beta Building', description='Eye center')
        self.f1 = Floor.objects.create(building=self.b1, name='Floor 1', description='Ground')
        self.f2 = Floor.objects.create(building=self.b2, name='Floor 2', description='Upper')
        self.d1 = Department.objects.create(floor=self.f1, name='Cardiology', rooms_count=10)
        self.d2 = Department.objects.create(floor=self.f2, name='Ophthalmology', beds_count=20)

        manager_job = JobTitle.objects.create(title_name='Department Manager')
        JobTitlePermission.objects.create(job_title=manager_job, is_department_manager=True)
        manager_user = User.objects.create_user(username='dept_mgr', first_name='Sara', last_name='Ali')
        self.manager_profile = Profile.objects.create(
            user=manager_user,
            job_title=manager_job,
            managing_department=self.d1,
            phone_number='0500000001',
            employee_id='MGR-1',
        )

    def test_building_list_filtering_and_ordering(self):
        self.assertEqual(list(selectors.building_list(q='Eye')), [self.b2])
        self.assertEqual(list(selectors.building_list(ordering='-name')), [self.b2, self.b1])
        self.assertEqual(list(selectors.building_list(ordering='newest')), [self.b2, self.b1])
        self.assertEqual(list(selectors.building_list(ordering='oldest')), [self.b1, self.b2])

    def test_floor_list_filtering_and_ordering(self):
        self.assertEqual(list(selectors.floor_list(q='Upper')), [self.f2])
        self.assertEqual(list(selectors.floor_list(building_id=str(self.b1.pk))), [self.f1])
        self.assertEqual(list(selectors.floor_list(ordering='-name')), [self.f2, self.f1])

    def test_department_list_filtering_and_options(self):
        self.assertEqual(list(selectors.department_list(q='Beta')), [self.d2])
        self.assertEqual(list(selectors.department_list(q='Cardio')), [self.d1])
        self.assertEqual(list(selectors.department_list(building_id=str(self.b1.pk))), [self.d1])
        self.assertEqual(list(selectors.department_list(floor_id=str(self.f2.pk))), [self.d2])
        self.assertEqual(
            list(selectors.department_list(manager_id=str(self.manager_profile.pk))),
            [self.d1],
        )
        self.assertEqual(list(selectors.building_options_list()), [self.b1, self.b2])
        self.assertEqual(list(selectors.floor_options_list()), [self.f1, self.f2])
        self.assertEqual(list(selectors.department_manager_options_list()), [self.manager_profile])


class HospitalUnitsServicesTests(HospitalUnitsTestMixin, TestCase):
    def setUp(self):
        self.admin = self.create_user_with_permissions(
            'units_admin',
            can_manage_buildings=True,
            can_manage_floors=True,
            can_manage_departments=True,
        )

    def test_building_create_update_delete_and_audit(self):
        building = services.building_create(name='East Wing', description='New', user=self.admin)
        self.assertEqual(Building.objects.count(), 1)
        create_log = AuditLog.objects.filter(action_type=AuditLog.ACTION_CREATE, model_name='Building').first()
        self.assertIsNotNone(create_log)
        self.assertEqual(create_log.new_data['name'], 'East Wing')

        updated = services.building_update(
            building=building,
            name='East Wing Updated',
            description='Updated',
            user=self.admin,
        )
        self.assertEqual(updated.name, 'East Wing Updated')
        update_log = AuditLog.objects.filter(action_type=AuditLog.ACTION_UPDATE, model_name='Building').first()
        self.assertIsNotNone(update_log)
        self.assertEqual(update_log.old_data['name'], 'East Wing')
        self.assertEqual(update_log.new_data['name'], 'East Wing Updated')

        services.building_delete(building=updated, user=self.admin)
        self.assertEqual(Building.objects.count(), 0)
        self.assertTrue(AuditLog.objects.filter(action_type=AuditLog.ACTION_DELETE, model_name='Building').exists())

    def test_service_full_clean_raises_validation_error(self):
        with self.assertRaises(ValidationError):
            services.building_create(name='', description='Invalid', user=self.admin)

    def test_delete_guards_block_when_dependencies_exist(self):
        building = services.building_create(name='Main', user=self.admin)
        floor = services.floor_create(building=building, name='First', user=self.admin)
        department = services.department_create(floor=floor, name='ICU', user=self.admin)

        with self.assertRaises(ValidationError):
            services.building_delete(building=building, user=self.admin)
        with self.assertRaises(ValidationError):
            services.floor_delete(floor=floor, user=self.admin)

        manager_job = JobTitle.objects.create(title_name='Dept Mgr')
        JobTitlePermission.objects.create(job_title=manager_job, is_department_manager=True)
        mgr_user = User.objects.create_user(username='mgr_guard')
        Profile.objects.create(
            user=mgr_user,
            job_title=manager_job,
            managing_department=department,
            phone_number='0500000099',
            employee_id='MGR-GUARD',
        )
        with self.assertRaises(ValidationError):
            services.department_delete(department=department, user=self.admin)

    def test_name_fields_have_db_index_enabled(self):
        self.assertTrue(Building._meta.get_field('name').db_index)
        self.assertTrue(Floor._meta.get_field('name').db_index)
        self.assertTrue(Department._meta.get_field('name').db_index)

    def test_lock_safe_delete_guards_and_missing_target_validation(self):
        building = services.building_create(name='Locked Building', user=self.admin)
        floor = services.floor_create(building=building, name='Locked Floor', user=self.admin)
        department = services.department_create(floor=floor, name='Locked Dept', user=self.admin)

        with patch.object(
            QuerySet,
            'select_for_update',
            autospec=True,
            side_effect=QuerySet.select_for_update,
        ) as lock_spy:
            with self.assertRaises(ValidationError):
                services.building_delete(building=building, user=self.admin)
            with self.assertRaises(ValidationError):
                services.floor_delete(floor=floor, user=self.admin)
            self.assertEqual(lock_spy.call_count, 2)
            for call in lock_spy.call_args_list:
                self.assertEqual(call.kwargs, {})

        self.assertTrue(Building.objects.filter(pk=building.pk).exists())
        self.assertTrue(Floor.objects.filter(pk=floor.pk).exists())
        self.assertFalse(AuditLog.objects.filter(action_type=AuditLog.ACTION_DELETE).exists())

        services.department_delete(department=department, user=self.admin)
        with self.assertRaises(ValidationError):
            services.department_delete(department=department, user=self.admin)

        services.floor_delete(floor=floor, user=self.admin)
        with self.assertRaises(ValidationError):
            services.floor_delete(floor=floor, user=self.admin)

        services.building_delete(building=building, user=self.admin)
        with self.assertRaises(ValidationError):
            services.building_delete(building=building, user=self.admin)


class HospitalUnitsViewsTests(HospitalUnitsTestMixin, TestCase):
    def setUp(self):
        cache.set('licensing:system_status:valid', True, timeout=7200)
        self.viewer = self.create_user_with_permissions(
            'viewer',
            can_view_organization_structure=True,
        )
        self.manager = self.create_user_with_permissions(
            'manager',
            can_manage_buildings=True,
            can_manage_floors=True,
            can_manage_departments=True,
        )
        self.unauthorized = self.create_user_with_permissions('unauthorized')

    def tearDown(self):
        cache.delete('licensing:system_status:valid')

    def test_permissions_enforced_on_views(self):
        response = self.client.get(reverse('buildings'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

        self.client.force_login(self.unauthorized)
        self.assertEqual(self.client.get(reverse('buildings')).status_code, 403)

        self.client.force_login(self.viewer)
        response = self.client.get(reverse('buildings'))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['can_manage_buildings'])
        self.assertEqual(self.client.get(reverse('add_building')).status_code, 403)

    def test_buildings_list_context_and_filters(self):
        b1 = Building.objects.create(name='Central', description='Core')
        Building.objects.create(name='Annex', description='Side')
        self.client.force_login(self.manager)

        response = self.client.get(reverse('buildings'), {'q': 'Central', 'ordering': '-name'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context['buildings']), [b1])
        self.assertTrue(response.context['can_manage_buildings'])
        self.assertTrue(response.context['has_active_filters'])
        self.assertEqual(response.context['applied_filters_count'], 2)
        self.assertEqual(response.context['filters'], {'q': 'Central', 'ordering': '-name'})

    def test_building_crud_views_and_delete_guard(self):
        self.client.force_login(self.manager)

        create_resp = self.client.post(
            reverse('add_building'),
            {'name': 'Surgery Building', 'description': 'Block A'},
        )
        self.assertRedirects(create_resp, '/hospital_units/buildings', fetch_redirect_response=False)
        building = Building.objects.get(name='Surgery Building')

        edit_resp = self.client.post(
            reverse('edit_building', args=[building.pk]),
            {'name': 'Surgery Building 2', 'description': 'Block B'},
        )
        self.assertRedirects(edit_resp, '/hospital_units/buildings', fetch_redirect_response=False)
        building.refresh_from_db()
        self.assertEqual(building.name, 'Surgery Building 2')

        Floor.objects.create(building=building, name='Ground')
        blocked_resp = self.client.post(reverse('delete_building', args=[building.pk]))
        self.assertRedirects(blocked_resp, reverse('buildings'), fetch_redirect_response=False)
        self.assertTrue(Building.objects.filter(pk=building.pk).exists())

        building.floors.all().delete()
        delete_resp = self.client.post(reverse('delete_building', args=[building.pk]))
        self.assertRedirects(delete_resp, '/hospital_units/buildings', fetch_redirect_response=False)
        self.assertFalse(Building.objects.filter(pk=building.pk).exists())

    def test_floor_and_department_crud_views(self):
        self.client.force_login(self.manager)
        building = Building.objects.create(name='Tower')

        floor_create_resp = self.client.post(
            reverse('add_floor'),
            {'building': building.pk, 'name': 'Level 1', 'description': 'Desc'},
        )
        self.assertRedirects(floor_create_resp, '/hospital_units/floors', fetch_redirect_response=False)
        floor = Floor.objects.get(name='Level 1')

        dept_create_resp = self.client.post(
            reverse('add_department'),
            {
                'floor': floor.pk,
                'name': 'Lab',
                'rooms_count': 4,
                'beds_count': 0,
                'bathrooms_count': 2,
            },
        )
        self.assertRedirects(dept_create_resp, '/hospital_units/departments/', fetch_redirect_response=False)
        department = Department.objects.get(name='Lab')

        floors_list_resp = self.client.get(reverse('floors'), {'building': str(building.pk)})
        self.assertEqual(floors_list_resp.status_code, 200)
        self.assertEqual(list(floors_list_resp.context['floors']), [floor])
        self.assertIn('building_options', floors_list_resp.context)

        depts_list_resp = self.client.get(reverse('departments'), {'floor': str(floor.pk)})
        self.assertEqual(depts_list_resp.status_code, 200)
        self.assertEqual(list(depts_list_resp.context['departments']), [department])
        self.assertIn('floor_options', depts_list_resp.context)
        self.assertIn('manager_options', depts_list_resp.context)

        dept_delete_resp = self.client.post(reverse('delete_department', args=[department.pk]))
        self.assertRedirects(dept_delete_resp, '/hospital_units/departments/', fetch_redirect_response=False)
        self.assertFalse(Department.objects.filter(pk=department.pk).exists())

        floor_delete_resp = self.client.post(reverse('delete_floor', args=[floor.pk]))
        self.assertRedirects(floor_delete_resp, '/hospital_units/floors/', fetch_redirect_response=False)
        self.assertFalse(Floor.objects.filter(pk=floor.pk).exists())

    def test_add_and_edit_views_handle_service_validation_error_cleanly(self):
        self.client.force_login(self.manager)
        building = Building.objects.create(name='Existing')

        with patch(
            'hospital_units.views.services.building_create',
            side_effect=ValidationError({'name': ['خطأ تحقق من الخدمة']}),
        ):
            response = self.client.post(reverse('add_building'), {'name': 'Valid', 'description': ''})
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'hospital_units/add.html')
        self.assertFormError(response.context['form'], 'name', 'خطأ تحقق من الخدمة')

        with patch(
            'hospital_units.views.services.building_update',
            side_effect=ValidationError('خطأ عام من الخدمة'),
        ):
            response = self.client.post(
                reverse('edit_building', args=[building.pk]),
                {'name': 'Updated', 'description': ''},
            )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'hospital_units/edit.html')
        self.assertFormError(response.context['form'], None, 'خطأ عام من الخدمة')

    def test_phase2_templates_rtl_accessibility_and_delete_confirm(self):
        self.client.force_login(self.manager)
        building = Building.objects.create(name='Main Building')
        floor = Floor.objects.create(building=building, name='First Floor')
        department = Department.objects.create(floor=floor, name='ICU')

        for url_name, kwargs, template_name in [
            ('add_building', {}, 'hospital_units/add.html'),
            ('edit_building', {'pk': building.pk}, 'hospital_units/edit.html'),
            ('add_floor', {}, 'hospital_units/add.html'),
            ('edit_floor', {'pk': floor.pk}, 'hospital_units/edit.html'),
            ('add_department', {}, 'hospital_units/add.html'),
            ('edit_department', {'pk': department.pk}, 'hospital_units/edit.html'),
        ]:
            response = self.client.get(reverse(url_name, kwargs=kwargs))
            self.assertEqual(response.status_code, 200)
            self.assertTemplateUsed(response, 'base.html')
            self.assertTemplateUsed(response, template_name)
            self.assertContains(response, 'for="id_')

        for url_name in ('buildings', 'floors', 'departments'):
            response = self.client.get(reverse(url_name))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, 'id="delete-form"')
            self.assertContains(response, 'confirmDelete(this,')
            self.assertContains(response, 'aria-label=')

    def _extract_pagination_queries(self, html_content: str) -> list[dict[str, list[str]]]:
        hrefs = re.findall(r'<a\s+class="page-link"\s+href="([^"]+)"', html_content)
        return [parse_qs(html.unescape(href).lstrip('?')) for href in hrefs]

    def test_buildings_list_pagination_and_preserved_filters(self):
        self.client.force_login(self.viewer)
        Building.objects.bulk_create([
            Building(name=f'Match Building {i:02d}', description='Wing')
            for i in range(1, 29)
        ] + [
            Building(name='Other Building 01', description='Side'),
            Building(name='Other Building 02', description='Side'),
        ])

        page1 = self.client.get(reverse('buildings'))
        self.assertEqual(page1.status_code, 200)
        self.assertTrue(page1.context['is_paginated'])
        self.assertEqual(page1.context['page_obj'].number, 1)
        self.assertEqual(page1.context['page_obj'].paginator.num_pages, 2)
        self.assertEqual(page1.context['page_obj'].paginator.count, 30)
        self.assertEqual(len(page1.context['buildings']), 25)
        self.assertFalse(page1.context['has_active_filters'])
        self.assertEqual(page1.context['filter_query_string'], '')
        self.assertEqual(self._extract_pagination_queries(page1.content.decode()), [{'page': ['2']}])

        page2 = self.client.get(reverse('buildings'), {'page': 2})
        self.assertEqual(page2.status_code, 200)
        self.assertTrue(page2.context['is_paginated'])
        self.assertEqual(page2.context['page_obj'].number, 2)
        self.assertEqual(len(page2.context['buildings']), 5)
        self.assertFalse(page2.context['has_active_filters'])
        self.assertEqual(self._extract_pagination_queries(page2.content.decode()), [{'page': ['1']}])

        filtered_p1 = self.client.get(reverse('buildings'), {'q': 'Match', 'ordering': '-name'})
        self.assertEqual(filtered_p1.status_code, 200)
        self.assertTrue(filtered_p1.context['is_paginated'])
        self.assertEqual(filtered_p1.context['page_obj'].paginator.count, 28)
        self.assertEqual(len(filtered_p1.context['buildings']), 25)
        self.assertEqual(
            [b.name for b in filtered_p1.context['buildings'][:2]],
            ['Match Building 28', 'Match Building 27'],
        )
        self.assertEqual(
            dict(QueryDict(filtered_p1.context['filter_query_string'])),
            {'q': ['Match'], 'ordering': ['-name']},
        )
        self.assertEqual(
            self._extract_pagination_queries(filtered_p1.content.decode()),
            [{'q': ['Match'], 'ordering': ['-name'], 'page': ['2']}],
        )

        filtered_p2 = self.client.get(
            reverse('buildings'),
            {'q': 'Match', 'ordering': '-name', 'page': 2},
        )
        self.assertEqual(filtered_p2.status_code, 200)
        self.assertTrue(filtered_p2.context['is_paginated'])
        self.assertEqual(filtered_p2.context['page_obj'].number, 2)
        self.assertTrue(filtered_p2.context['has_active_filters'])
        self.assertEqual(
            [b.name for b in filtered_p2.context['buildings']],
            ['Match Building 03', 'Match Building 02', 'Match Building 01'],
        )
        self.assertEqual(
            self._extract_pagination_queries(filtered_p2.content.decode()),
            [{'q': ['Match'], 'ordering': ['-name'], 'page': ['1']}],
        )

        small_filtered = self.client.get(reverse('buildings'), {'q': 'Other'})
        self.assertEqual(small_filtered.status_code, 200)
        self.assertFalse(small_filtered.context['is_paginated'])
        self.assertEqual(len(small_filtered.context['buildings']), 2)

    def test_floors_list_pagination_and_preserved_filters(self):
        self.client.force_login(self.viewer)
        b1 = Building.objects.create(name='Alpha Tower')
        b2 = Building.objects.create(name='Beta Tower')
        Floor.objects.bulk_create([
            Floor(building=b1, name=f'Match Floor {i:02d}', description='Clinical')
            for i in range(1, 28)
        ] + [
            Floor(building=b2, name='Other Floor 01', description='Admin'),
            Floor(building=b2, name='Other Floor 02', description='Admin'),
        ])

        page1 = self.client.get(reverse('floors'))
        self.assertEqual(page1.status_code, 200)
        self.assertTrue(page1.context['is_paginated'])
        self.assertEqual(page1.context['page_obj'].number, 1)
        self.assertEqual(page1.context['page_obj'].paginator.count, 29)
        self.assertEqual(len(page1.context['floors']), 25)
        self.assertFalse(page1.context['has_active_filters'])

        page2 = self.client.get(reverse('floors'), {'page': 2})
        self.assertEqual(page2.status_code, 200)
        self.assertTrue(page2.context['is_paginated'])
        self.assertEqual(page2.context['page_obj'].number, 2)
        self.assertEqual(len(page2.context['floors']), 4)

        filter_params = {'q': 'Match', 'building': str(b1.pk), 'ordering': '-name'}
        filtered_p1 = self.client.get(reverse('floors'), filter_params)
        self.assertEqual(filtered_p1.status_code, 200)
        self.assertTrue(filtered_p1.context['is_paginated'])
        self.assertEqual(filtered_p1.context['page_obj'].paginator.count, 27)
        self.assertEqual(len(filtered_p1.context['floors']), 25)
        self.assertEqual(
            [f.name for f in filtered_p1.context['floors'][:2]],
            ['Match Floor 27', 'Match Floor 26'],
        )
        self.assertEqual(
            self._extract_pagination_queries(filtered_p1.content.decode()),
            [{**{k: [v] for k, v in filter_params.items()}, 'page': ['2']}],
        )

        filtered_p2 = self.client.get(reverse('floors'), {**filter_params, 'page': 2})
        self.assertEqual(filtered_p2.status_code, 200)
        self.assertTrue(filtered_p2.context['is_paginated'])
        self.assertEqual(filtered_p2.context['page_obj'].number, 2)
        self.assertTrue(filtered_p2.context['has_active_filters'])
        self.assertEqual(
            [f.name for f in filtered_p2.context['floors']],
            ['Match Floor 02', 'Match Floor 01'],
        )
        self.assertEqual(
            self._extract_pagination_queries(filtered_p2.content.decode()),
            [{**{k: [v] for k, v in filter_params.items()}, 'page': ['1']}],
        )

        small_filtered = self.client.get(reverse('floors'), {'building': str(b2.pk)})
        self.assertEqual(small_filtered.status_code, 200)
        self.assertFalse(small_filtered.context['is_paginated'])
        self.assertEqual(len(small_filtered.context['floors']), 2)

    def test_departments_list_pagination_and_preserved_filters(self):
        self.client.force_login(self.viewer)
        building = Building.objects.create(name='Main Wing')
        f1 = Floor.objects.create(building=building, name='Level 1')
        f2 = Floor.objects.create(building=building, name='Level 2')
        depts_f1 = Department.objects.bulk_create([
            Department(floor=f1, name=f'Match Dept {i:02d}')
            for i in range(1, 28)
        ])
        Department.objects.bulk_create([
            Department(floor=f2, name='Other Dept 01'),
            Department(floor=f2, name='Other Dept 02'),
        ])

        mgr_job = JobTitle.objects.create(title_name='Dept Head')
        JobTitlePermission.objects.create(job_title=mgr_job, is_department_manager=True)
        mgr_user = User.objects.create_user(username='dept_head', first_name='Nora', last_name='Zaid')
        mgr_profile = Profile.objects.create(
            user=mgr_user,
            job_title=mgr_job,
            managing_department=depts_f1[0],
            phone_number='0500000123',
            employee_id='HEAD-1',
        )

        page1 = self.client.get(reverse('departments'))
        self.assertEqual(page1.status_code, 200)
        self.assertTrue(page1.context['is_paginated'])
        self.assertEqual(page1.context['page_obj'].number, 1)
        self.assertEqual(page1.context['page_obj'].paginator.count, 29)
        self.assertEqual(len(page1.context['departments']), 25)
        self.assertFalse(page1.context['has_active_filters'])

        page2 = self.client.get(reverse('departments'), {'page': 2})
        self.assertEqual(page2.status_code, 200)
        self.assertTrue(page2.context['is_paginated'])
        self.assertEqual(page2.context['page_obj'].number, 2)
        self.assertEqual(len(page2.context['departments']), 4)

        filter_params = {
            'q': 'Match',
            'building': str(building.pk),
            'floor': str(f1.pk),
            'ordering': '-name',
        }
        filtered_p1 = self.client.get(reverse('departments'), filter_params)
        self.assertEqual(filtered_p1.status_code, 200)
        self.assertTrue(filtered_p1.context['is_paginated'])
        self.assertEqual(filtered_p1.context['page_obj'].paginator.count, 27)
        self.assertEqual(len(filtered_p1.context['departments']), 25)
        self.assertEqual(
            [d.name for d in filtered_p1.context['departments'][:2]],
            ['Match Dept 27', 'Match Dept 26'],
        )
        self.assertEqual(
            self._extract_pagination_queries(filtered_p1.content.decode()),
            [{**{k: [v] for k, v in filter_params.items()}, 'page': ['2']}],
        )

        filtered_p2 = self.client.get(reverse('departments'), {**filter_params, 'page': 2})
        self.assertEqual(filtered_p2.status_code, 200)
        self.assertTrue(filtered_p2.context['is_paginated'])
        self.assertEqual(filtered_p2.context['page_obj'].number, 2)
        self.assertTrue(filtered_p2.context['has_active_filters'])
        self.assertEqual(
            [d.name for d in filtered_p2.context['departments']],
            ['Match Dept 02', 'Match Dept 01'],
        )
        self.assertEqual(
            self._extract_pagination_queries(filtered_p2.content.decode()),
            [{**{k: [v] for k, v in filter_params.items()}, 'page': ['1']}],
        )

        manager_filtered = self.client.get(reverse('departments'), {'manager': str(mgr_profile.pk)})
        self.assertEqual(manager_filtered.status_code, 200)
        self.assertFalse(manager_filtered.context['is_paginated'])
        self.assertEqual(list(manager_filtered.context['departments']), [depts_f1[0]])
