from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse


class FormLoadingAssetsAndTemplatesTests(TestCase):
    def test_form_loading_js_exists_and_contains_required_guards(self):
        script_path = Path(settings.BASE_DIR) / "static" / "js" / "form-loading.js"
        self.assertTrue(script_path.exists())
        content = script_path.read_text(encoding="utf-8")
        self.assertIn("data-no-loading", content)
        self.assertIn("data-submitter-clone", content)
        self.assertIn("data-loading-link", content)
        self.assertIn("global-loading-bar", content)
        self.assertIn("btn-loading-spinner", content)
        self.assertIn("pageshow", content)
        self.assertIn("stopImmediatePropagation", content)

    def test_login_page_includes_form_loading_script_and_text(self):
        response = self.client.get(reverse("login"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "js/form-loading.js")
        self.assertContains(response, 'data-loading-text="جاري تسجيل الدخول..."')

    def test_authenticated_base_page_includes_form_loading_script(self):
        from django.core.cache import cache

        user_model = get_user_model()
        user = user_model.objects.create_superuser(
            username="formloadingadmin",
            email="formloading@example.com",
            password="StrongPassword123!",
        )
        self.client.force_login(user)
        cache.set("licensing:system_status:valid", True, timeout=300)
        response = self.client.get(reverse("roles"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "base.html")
        self.assertContains(response, "js/form-loading.js")

    def test_licensing_request_download_form_opts_out_of_loading_lock(self):
        template_path = Path(settings.BASE_DIR) / "templates" / "licensing" / "request.html"
        content = template_path.read_text(encoding="utf-8")
        self.assertIn('data-no-loading="true"', content)
