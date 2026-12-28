import shutil
import tempfile

from django.core.management import call_command
from django.test import Client, SimpleTestCase, override_settings


class StaticServingTests(SimpleTestCase):
    def test_whitenoise_middleware_serves_collected_admin_static_when_debug_false(self):
        static_root = tempfile.mkdtemp()
        try:
            with override_settings(DEBUG=False, STATIC_ROOT=static_root):
                call_command("collectstatic", interactive=False, verbosity=0)
                response = Client().get("/static/admin_panel/js/common.js")
                body = b"".join(response.streaming_content)
                self.assertEqual(response.status_code, 200)
                self.assertGreater(len(body), 0)
                self.assertTrue(response["Content-Type"].startswith("text/javascript"))
        finally:
            shutil.rmtree(static_root, ignore_errors=True)

    def test_whitenoise_middleware_serves_admin_static_without_collectstatic(self):
        static_root = tempfile.mkdtemp()
        try:
            with override_settings(DEBUG=False, STATIC_ROOT=static_root):
                response = Client().get("/static/admin_panel/js/common.js")
                body = b"".join(response.streaming_content)
                self.assertEqual(response.status_code, 200)
                self.assertGreater(len(body), 0)
        finally:
            shutil.rmtree(static_root, ignore_errors=True)
