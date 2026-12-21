from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

LICENSE_STATUS_CACHE_KEY = "licensing:system_status:valid"


class NetworkResilienceAssetsAndTemplatesTests(TestCase):
    def test_phase2_htmx_is_local_and_loaded_in_base(self):
        htmx_path = Path(settings.BASE_DIR) / "static" / "vendor" / "htmx" / "htmx.min.js"
        self.assertTrue(htmx_path.exists())
        self.assertGreater(htmx_path.stat().st_size, 1000)

        base_template = (Path(settings.BASE_DIR) / "templates" / "base.html").read_text(encoding="utf-8")
        self.assertIn("vendor/htmx/htmx.min.js", base_template)
        self.assertIn("STATIC_ASSET_VERSION", base_template)
        self.assertIn("htmx:configRequest", base_template)
        self.assertIn("X-CSRFToken", base_template)
        self.assertNotIn("hx-boost", base_template)
    def setUp(self):
        cache.delete(LICENSE_STATUS_CACHE_KEY)

    def tearDown(self):
        cache.delete(LICENSE_STATUS_CACHE_KEY)

    def test_network_resilience_js_exists_and_contains_required_guards(self):
        script_path = Path(settings.BASE_DIR) / "static" / "js" / "network-resilience.js"
        self.assertTrue(script_path.exists())
        content = script_path.read_text(encoding="utf-8")

        # Internal navigation feedback
        self.assertIn("4000", content)
        self.assertIn("global-loading-bar", content)
        self.assertIn("network-status-toast", content)
        self.assertIn("الشبكة بطيئة، جاري تحميل الصفحة...", content)
        self.assertIn("pageshow", content)
        self.assertIn("beforeunload", content)
        self.assertIn("visibilitychange", content)

        # Form offline guard & slow/timeout handling with unlock
        self.assertIn("navigator.onLine", content)
        self.assertIn("preventDefault", content)
        self.assertIn("stopImmediatePropagation", content)
        self.assertIn("6000", content)
        self.assertIn("25000", content)
        self.assertIn("window.ServicingFormLock.unlock", content)

        # Online/offline banner & connection quality check
        self.assertIn("connection-status-banner", content)
        self.assertIn("online", content)
        self.assertIn("offline", content)
        self.assertIn("navigator.connection", content)
        self.assertIn("slow-2g", content)
        self.assertIn("2g", content)
        self.assertIn("saveData", content)

        # Resilient fetch wrapper
        self.assertIn("window.servicingFetch", content)
        self.assertIn("AbortController", content)
        self.assertIn("15000", content)
        self.assertIn("isTimeout", content)
        self.assertIn("TimeoutError", content)

    def test_global_search_js_uses_servicing_fetch_and_slow_network_message(self):
        script_path = Path(settings.BASE_DIR) / "static" / "js" / "global-search.js"
        self.assertTrue(script_path.exists())
        content = script_path.read_text(encoding="utf-8")
        self.assertIn("servicingFetch", content)
        self.assertIn("الشبكة بطيئة، تعذّر إكمال البحث", content)

    def test_login_page_includes_network_resilience_script(self):
        response = self.client.get(reverse("login"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "js/network-resilience.js")

    def test_authenticated_base_page_includes_network_resilience_script(self):
        user_model = get_user_model()
        user = user_model.objects.create_superuser(
            username="netresilienceadmin",
            email="netresilience@example.com",
            password="StrongPassword123!",
        )
        self.client.force_login(user)
        cache.set(LICENSE_STATUS_CACHE_KEY, True, timeout=300)

        response = self.client.get(reverse("roles"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "base.html")
        self.assertContains(response, "js/network-resilience.js")

    def test_hospital_theme_css_defines_network_status_styles(self):
        css_path = Path(settings.BASE_DIR) / "static" / "css" / "hospital-theme.css"
        self.assertTrue(css_path.exists())
        content = css_path.read_text(encoding="utf-8")
        self.assertIn("#network-status-toast", content)
        self.assertIn("#connection-status-banner", content)
        for state_class in (
            ".is-visible",
            ".is-warning",
            ".is-error",
            ".is-info",
            ".is-offline",
            ".is-online",
            ".is-slow",
        ):
            self.assertIn(state_class, content)

    def test_service_worker_navigation_timeout_and_security_exclusions(self):
        sw_path = Path(settings.BASE_DIR) / "templates" / "pwa" / "sw.js"
        self.assertTrue(sw_path.exists())
        content = sw_path.read_text(encoding="utf-8")

        self.assertIn("servicing-static-v8", content)
        self.assertIn("AbortController", content)
        self.assertIn("18000", content)
        self.assertIn("/offline/", content)
        self.assertIn("CLEAR_CACHES", content)

        for sensitive_path in (
            "/accounts/login/",
            "/accounts/logout/",
            "/licensing/",
            "/accounts/backups/",
            "/admin/",
            "/manifest.webmanifest",
            "/sw.js",
        ):
            self.assertIn(sensitive_path, content)
        self.assertIn("application/json", content)
        self.assertIn("xmlhttprequest", content)

    def test_nginx_gzip_configuration(self):
        nginx_path = Path(settings.BASE_DIR) / "nginx" / "default.conf"
        self.assertTrue(nginx_path.exists())
        content = nginx_path.read_text(encoding="utf-8")

        self.assertIn("gzip on;", content)
        self.assertIn("gzip_comp_level 5;", content)
        self.assertIn("gzip_min_length 1024;", content)
        self.assertIn("gzip_vary on;", content)
        self.assertIn("gzip_types", content)
        for mime_type in (
            "text/plain",
            "text/css",
            "application/json",
            "application/javascript",
            "application/manifest+json",
            "text/xml",
            "application/xml",
            "text/javascript",
            "image/svg+xml",
            "font/woff2",
        ):
            self.assertIn(mime_type, content)
        self.assertIn('add_header Cache-Control "private, no-cache" always;', content)

    def test_phase1_retry_guard_and_shared_unlock_boundaries_exist(self):
        network_path = Path(settings.BASE_DIR) / "static" / "js" / "network-resilience.js"
        network_content = network_path.read_text(encoding="utf-8")
        self.assertIn("X-Idempotency-Key", network_content)
        self.assertIn("Math.pow(2, attemptIndex)", network_content)
        self.assertIn("Math.random()", network_content)
        self.assertIn("attemptIndex < 3", network_content)
        self.assertIn("response.status >= 500", network_content)
        self.assertIn("response.status !== 409", network_content)
        self.assertIn("window.ServicingFormLock.unlock", network_content)

        form_loading_path = Path(settings.BASE_DIR) / "static" / "js" / "form-loading.js"
        form_loading_content = form_loading_path.read_text(encoding="utf-8")
        self.assertIn("window.ServicingFormLock", form_loading_content)
        self.assertIn("unlock: unlockForm", form_loading_content)

    def test_phase1_pwa_cache_name_and_logout_draft_cleanup_exist(self):
        sw_path = Path(settings.BASE_DIR) / "templates" / "pwa" / "sw.js"
        sw_content = sw_path.read_text(encoding="utf-8")
        self.assertIn("servicing-static-v8", sw_content)

        pwa_path = Path(settings.BASE_DIR) / "static" / "js" / "pwa.js"
        pwa_content = pwa_path.read_text(encoding="utf-8")
        self.assertIn("hmms:draft:", pwa_content)
        self.assertIn("clearSavedFormDrafts", pwa_content)

    def test_phase3_circuit_dedup_and_abort_helpers_exist(self):
        network_path = Path(settings.BASE_DIR) / "static" / "js" / "network-resilience.js"
        content = network_path.read_text(encoding="utf-8")
        self.assertIn("CIRCUIT_FAILURE_THRESHOLD = 3", content)
        self.assertIn('state: "CLOSED"', content)
        self.assertIn('"OPEN"', content)
        self.assertIn('"HALF_OPEN"', content)
        self.assertIn("status === 403", content)
        self.assertIn("status === 409", content)
        self.assertIn("isProtectedNetworkRoute", content)
        self.assertIn("inFlightGets", content)
        self.assertIn("abortByKey", content)
        self.assertIn("debounce", content)
        self.assertIn("انقطع الاتصال بشبكة المستشفى", content)
        self.assertIn("تم استعادة الاتصال بالشبكة", content)

    def test_phase3_sw_hx_and_sensitive_route_exclusions_exist(self):
        sw_path = Path(settings.BASE_DIR) / "templates" / "pwa" / "sw.js"
        content = sw_path.read_text(encoding="utf-8")
        self.assertIn("HX-Request", content)
        self.assertIn("hxRequest === 'true'", content)
        self.assertIn("/system/backups/", content)
        for sensitive_path in (
            "/accounts/login/",
            "/accounts/logout/",
            "/licensing/",
            "/accounts/backups/",
            "/system/backups/",
            "/admin/",
            "/manifest.webmanifest",
            "/sw.js",
        ):
            self.assertIn(sensitive_path, content)
