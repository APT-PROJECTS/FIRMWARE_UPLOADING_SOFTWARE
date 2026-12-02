import os
import tempfile

_TMP = tempfile.TemporaryDirectory()
os.environ["FIRMWARE_UPLOADER_DATA_DIR"] = _TMP.name   # must be set before importing app

import hashlib  # noqa: E402
import json  # noqa: E402
import time  # noqa: E402

import app as app_module  # noqa: E402
from tests.test_updater import INSTALLER, UpdaterTestCase  # noqa: E402


class UpdateApiTests(UpdaterTestCase):
    def setUp(self):
        super().setUp()
        self.publish("1.2.0", notes="Faster flashing")
        mgr = app_module.update_manager
        self._saved = (mgr.manifest_url, mgr.platform_key, mgr._launcher, mgr._exit_hook, mgr._state, mgr._pending)
        mgr.manifest_url = f"{self.base}/latest.json"
        mgr.platform_key = "windows-x64"
        mgr._launcher = self.launched.append
        mgr.set_hooks(exit_app=lambda: None)
        mgr._state = {**mgr._state, "state": "idle", "latest": None, "check_error": None}
        mgr._pending = None
        mgr.set_auto_check(True)
        app_module.service.status["busy"] = False
        self.client = app_module.app.test_client()

    def tearDown(self):
        mgr = app_module.update_manager
        (mgr.manifest_url, mgr.platform_key, mgr._launcher, mgr._exit_hook, mgr._state, mgr._pending) = self._saved
        app_module.service.status["busy"] = False
        super().tearDown()

    def wait_ready(self):
        end = time.time() + 5
        while time.time() < end:
            state = self.client.get("/api/update/state").get_json()
            if state["state"] in ("ready", "error"):
                return state
            time.sleep(0.02)
        self.fail("download did not finish")

    def test_full_flow(self):
        state = self.client.post("/api/update/check").get_json()
        self.assertEqual((state["state"], state["latest"]["version"]), ("available", "1.2.0"))
        self.assertEqual(self.client.post("/api/update/download").status_code, 202)
        self.assertEqual(self.wait_ready()["state"], "ready")
        response = self.client.post("/api/update/install")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.launched[0].read_bytes(), INSTALLER)

    def test_install_conflicts_while_flashing(self):
        self.client.post("/api/update/check")
        self.client.post("/api/update/download")
        self.wait_ready()
        app_module.service.status["busy"] = True
        response = self.client.post("/api/update/install")
        self.assertEqual(response.status_code, 409)
        self.assertIn("controller operation", response.get_json()["error"])
        self.assertEqual(self.launched, [])

    def test_install_without_download_is_rejected(self):
        self.assertEqual(self.client.post("/api/update/install").status_code, 400)
        self.assertEqual(self.client.post("/api/update/download").status_code, 409)

    def test_settings(self):
        self.assertFalse(self.client.post("/api/update/settings", json={"auto_check": False}).get_json()["auto_check"])
        self.assertEqual(self.client.post("/api/update/settings", json={"auto_check": "no"}).status_code, 400)
        self.assertEqual(self.client.post("/api/update/settings", data="x").status_code, 400)

    def test_guard_blocks_foreign_origin_and_rebinding(self):
        for path, method in (("/api/update/install", "post"), ("/api/update/state", "get")):
            call = getattr(self.client, method)
            self.assertEqual(call(path, headers={"Origin": "https://evil.example"}).status_code, 403)
            self.assertEqual(call(path, headers={"Host": "evil.example"}).status_code, 403)
            self.assertNotEqual(call(path, headers={"Origin": "http://127.0.0.1:5000"}).status_code, 403)
            self.assertNotEqual(call(path).status_code, 403)

    def test_pages_load_the_update_script_and_show_version(self):
        for page in ("/", "/mcu-id"):
            html = self.client.get(page).get_data(as_text=True)
            self.assertIn("update.js", html)
        self.assertIn("v1.01.01", self.client.get("/").get_data(as_text=True))
        self.assertEqual(self.client.get("/static/update.js").status_code, 200)


if __name__ == "__main__":
    import unittest
    unittest.main()
