from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from accounts import context_processors as accounts_context_processors
from accounts.models import JobTitle, JobTitlePermission, Profile, SystemSettings
from licensing.middleware import EXEMPT_PATH_PREFIXES, LICENSE_STATUS_CACHE_KEY


class PWATestMixin:
    def _create_authenticated_user(self, username='pwa_user'):
        job_title = JobTitle.objects.create(title_name=f'PWA Role {username}')
        JobTitlePermission.objects.create(job_title=job_title)
        user = User.objects.create_user(username=username, password='password123')
        Profile.objects.create(
            user=user,
            job_title=job_title,
            phone_number='0500000001',
            employee_id=f'EMP-{username}',
        )
        return user


class PWAManifestTests(PWATestMixin, TestCase):
    def setUp(self):
        cache.delete(accounts_context_processors.SYSTEM_SETTINGS_CACHE_KEY)
        cache.delete(LICENSE_STATUS_CACHE_KEY)

    def tearDown(self):
        cache.delete(accounts_context_processors.SYSTEM_SETTINGS_CACHE_KEY)
        cache.delete(LICENSE_STATUS_CACHE_KEY)

    def test_manifest_anonymous_and_default_fields(self):
        response = self.client.get('/manifest.webmanifest')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/manifest+json; charset=utf-8')
        self.assertEqual(response['Cache-Control'], 'no-cache')

        payload = response.json()
        self.assertEqual(payload['name'], 'نظام إدارة الصيانة الطبية')
        self.assertEqual(payload['short_name'], 'الصيانة الطبية')
        self.assertEqual(payload['lang'], 'ar')
        self.assertEqual(payload['dir'], 'rtl')
        self.assertEqual(payload['start_url'], '/')
        self.assertEqual(payload['scope'], '/')
        self.assertEqual(payload['display'], 'standalone')
        self.assertEqual(payload['background_color'], '#F8FAFC')
        self.assertEqual(payload['theme_color'], '#0F766E')

        icon_entries = {
            (icon['src'], icon['sizes'], icon['type'], icon['purpose'])
            for icon in payload['icons']
        }
        expected_entries = {
            ('/static/pwa/icons/icon-192x192.png', '192x192', 'image/png', 'any'),
            ('/static/pwa/icons/icon-192x192.png', '192x192', 'image/png', 'maskable'),
            ('/static/pwa/icons/icon-512x512.png', '512x512', 'image/png', 'any'),
            ('/static/pwa/icons/icon-512x512.png', '512x512', 'image/png', 'maskable'),
        }
        self.assertTrue(expected_entries.issubset(icon_entries))

    def test_manifest_uses_dynamic_system_settings_and_cache_invalidation(self):
        settings_obj = SystemSettings.objects.create(
            system_name='نظام صيانة الأجهزة الطبية',
            organization_name='',
        )
        cache.delete(accounts_context_processors.SYSTEM_SETTINGS_CACHE_KEY)

        response = self.client.get('/manifest.webmanifest')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['name'], 'نظام صيانة الأجهزة الطبية')

        settings_obj.organization_name = 'مستشفى الملك فهد التخصصي'
        settings_obj.save()

        updated_response = self.client.get('/manifest.webmanifest')
        self.assertEqual(updated_response.status_code, 200)
        self.assertEqual(updated_response.json()['name'], 'مستشفى الملك فهد التخصصي')

    def test_manifest_accessible_for_authenticated_and_unlicensed_users(self):
        user = self._create_authenticated_user('pwa_manifest_user')
        self.client.force_login(user)

        cache.set(LICENSE_STATUS_CACHE_KEY, False, timeout=300)
        protected_resp = self.client.get(reverse('profile'))
        self.assertEqual(protected_resp.status_code, 302)

        unlicensed_resp = self.client.get('/manifest.webmanifest')
        self.assertEqual(unlicensed_resp.status_code, 200)

        cache.set(LICENSE_STATUS_CACHE_KEY, True, timeout=300)
        licensed_resp = self.client.get('/manifest.webmanifest')
        self.assertEqual(licensed_resp.status_code, 200)


class PWAServiceWorkerAndOfflineTests(PWATestMixin, TestCase):
    def setUp(self):
        cache.delete(LICENSE_STATUS_CACHE_KEY)

    def tearDown(self):
        cache.delete(LICENSE_STATUS_CACHE_KEY)

    def test_service_worker_anonymous_headers_and_security_rules(self):
        response = self.client.get('/sw.js')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/javascript; charset=utf-8')
        self.assertEqual(response['Service-Worker-Allowed'], '/')
        self.assertEqual(response['Cache-Control'], 'no-cache, no-store, must-revalidate')

        content = response.content.decode('utf-8')
        self.assertIn('servicing-static-v8', content)
        self.assertIn('CLEAR_CACHES', content)
        for sensitive_path in (
            '/accounts/login/',
            '/accounts/logout/',
            '/licensing/',
            '/accounts/backups/',
            '/system/backups/',
            '/admin/',
            '/manifest.webmanifest',
            '/sw.js',
        ):
            self.assertIn(sensitive_path, content)

    def test_offline_page_anonymous_headers_and_arabic_rtl_markup(self):
        response = self.client.get('/offline/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('text/html', response['Content-Type'])
        content = response.content.decode('utf-8')
        self.assertIn('lang="ar"', content)
        self.assertIn('dir="rtl"', content)
        self.assertIn('#0F766E', content)
        self.assertIn('إعادة المحاولة', content)

    def test_sw_and_offline_accessible_for_authenticated_and_unlicensed_users(self):
        user = self._create_authenticated_user('pwa_sw_user')
        self.client.force_login(user)

        for license_state in (False, True):
            cache.set(LICENSE_STATUS_CACHE_KEY, license_state, timeout=300)
            self.assertEqual(self.client.get('/sw.js').status_code, 200)
            self.assertEqual(self.client.get('/offline/').status_code, 200)

    def test_licensing_middleware_explicit_pwa_exemptions(self):
        for prefix in ('/manifest.webmanifest', '/sw.js', '/offline/', '/static/pwa/'):
            self.assertIn(prefix, EXEMPT_PATH_PREFIXES)

    def test_nginx_pwa_locations_present(self):
        nginx_conf = (Path(settings.BASE_DIR) / 'nginx' / 'default.conf').read_text(encoding='utf-8')
        self.assertIn('location = /sw.js', nginx_conf)
        self.assertIn('location = /manifest.webmanifest', nginx_conf)
        self.assertIn('add_header Service-Worker-Allowed "/" always;', nginx_conf)
        self.assertIn('add_header Cache-Control "no-cache, no-store, must-revalidate" always;', nginx_conf)


class PWAAssetsAndTemplatesTests(PWATestMixin, TestCase):
    def setUp(self):
        cache.delete(LICENSE_STATUS_CACHE_KEY)

    def tearDown(self):
        cache.delete(LICENSE_STATUS_CACHE_KEY)

    def test_pwa_icons_exist_and_have_valid_png_dimensions(self):
        expected_icons = {
            'icon-192x192.png': (192, 192),
            'icon-512x512.png': (512, 512),
            'apple-touch-icon.png': (180, 180),
        }
        icons_dir = Path(settings.BASE_DIR) / 'static' / 'pwa' / 'icons'
        for filename, expected_size in expected_icons.items():
            icon_path = icons_dir / filename
            self.assertTrue(icon_path.is_file(), f'Missing PWA icon: {icon_path}')
            with Image.open(icon_path) as img:
                self.assertEqual(img.format, 'PNG')
                self.assertEqual(img.size, expected_size)

    def _assert_pwa_head_and_script(self, response):
        content = response.content.decode('utf-8')
        self.assertIn('<link rel="manifest" href="/manifest.webmanifest">', content)
        self.assertIn('<meta name="theme-color" content="#0F766E">', content)
        self.assertIn('<meta name="mobile-web-app-capable" content="yes">', content)
        self.assertIn('<meta name="apple-mobile-web-app-capable" content="yes">', content)
        self.assertIn('<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">', content)
        self.assertIn('<meta name="apple-mobile-web-app-title" content="الصيانة الطبية">', content)
        self.assertIn('pwa/icons/apple-touch-icon.png', content)
        self.assertIn('js/pwa.js', content)

    def test_login_page_contains_pwa_tags_and_script(self):
        response = self.client.get(reverse('login'))
        self.assertEqual(response.status_code, 200)
        self._assert_pwa_head_and_script(response)

    def test_authenticated_base_page_contains_pwa_tags_and_script(self):
        user = self._create_authenticated_user('pwa_tpl_user')
        self.client.force_login(user)
        cache.set(LICENSE_STATUS_CACHE_KEY, True, timeout=300)

        response = self.client.get(reverse('profile'))
        self.assertEqual(response.status_code, 200)
        self._assert_pwa_head_and_script(response)

    def test_sidebar_install_item_and_mobile_pwa_wiring_exist(self):
        user = self._create_authenticated_user('pwa_sidebar_user')
        self.client.force_login(user)
        cache.set(LICENSE_STATUS_CACHE_KEY, True, timeout=300)

        response = self.client.get(reverse('profile'))
        content = response.content.decode('utf-8')
        self.assertIn('id="sidebar-pwa-install-item"', content)
        self.assertIn('id="sidebar-pwa-install-button"', content)
        self.assertIn('تثبيت التطبيق', content)

        pwa_script = (
            Path(settings.BASE_DIR) / "static" / "js" / "pwa.js"
        ).read_text(encoding="utf-8")
        self.assertIn("sidebar-pwa-install-item", pwa_script)
        self.assertIn("beforeinstallprompt", pwa_script)
        self.assertIn("appinstalled", pwa_script)
        self.assertIn("android-app://", pwa_script)
        self.assertIn("إضافة إلى الشاشة الرئيسية", pwa_script)

    def test_mobile_sidebar_and_chart_touch_css_is_present(self):
        css = (
            Path(settings.BASE_DIR) / "static" / "css" / "hospital-theme.css"
        ).read_text(encoding="utf-8")
        self.assertIn("touch-action: pan-y !important;", css)
        self.assertIn(".dashboard-chart .ct-chart", css)
        self.assertIn(".sidebar-mobile-overlay", css)
        self.assertIn("touch-action: none;", css)

        charts = (
            Path(settings.BASE_DIR) / "maintenance" / "templates" /
            "partials" / "dashboard_charts.html"
        ).read_text(encoding="utf-8")
        self.assertIn("onlyInteger:true", charts)
        self.assertIn("axisY:", charts)
        self.assertIn("#maintenanceTimelineChart", css)
        self.assertIn("#maintenanceStatusChart", css)
        self.assertIn("#departmentChart", css)
        self.assertIn("#topEngineersChart", css)
        self.assertIn("pointer-events: none !important;", css)
        self.assertIn("svg {\n  touch-action: pan-y;\n}", css)
        self.assertIn("allowVerticalScroll", charts)
        self.assertIn("bindScrollFix", charts)

    def test_mobile_sidebar_uses_click_and_not_pointerdown(self):
        base_template = (
            Path(settings.BASE_DIR) / "templates" / "base.html"
        ).read_text(encoding="utf-8")
        self.assertNotIn('addEventListener("pointerdown"', base_template)
        self.assertIn('addEventListener("click"', base_template)
        self.assertIn('window.jQuery(document).off("click", ".navbar-toggler")', base_template)
        self.assertIn('if (window.innerWidth >= 992)', base_template)
