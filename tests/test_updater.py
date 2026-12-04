import hashlib
import json
import tempfile
import threading
import time
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import updater
from updater import UpdateBusy, UpdateError, UpdateManager, is_newer, parse_version, validate_url

INSTALLER = b"MZ" + b"installer-bytes" * 4000


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class UpdaterTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.web, self.data = root / "web", root / "data"
        self.web.mkdir()
        self.data.mkdir()
        handler = partial(QuietHandler, directory=str(self.web))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.launched, self.busy = [], False

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def publish(self, version="1.2.0", sha=None, size=None, url=None, installer=INSTALLER, **extra):
        name = f"FirmwareUploader-Setup-{version}.exe"
        (self.web / name).write_bytes(installer)
        manifest = {
            "version": version, "notes": "Fixes", "released": "2026-12-02",
            "platforms": {"windows-x64": {
                "url": url or name,
                "sha256": sha or hashlib.sha256(installer).hexdigest(),
                "size": size if size is not None else len(installer)}},
            **extra,
        }
        (self.web / "latest.json").write_text(json.dumps(manifest))

    def manager(self, current="1.01.01", manifest_url=None, **kw):
        mgr = UpdateManager(
            current, self.data, is_busy=lambda: self.busy,
            manifest_url=manifest_url if manifest_url is not None else f"{self.base}/latest.json",
            platform_key="windows-x64", launcher=self.launched.append, **kw)
        mgr.set_hooks(exit_app=lambda: None)   # never let a failing test kill the runner
        return mgr

    def wait_for(self, mgr, *states, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            if mgr.state()["state"] in states:
                return mgr.state()
            time.sleep(0.02)
        self.fail(f"state stayed {mgr.state()['state']}, wanted {states}")


class VersionTests(unittest.TestCase):
    def test_ordering(self):
        self.assertTrue(is_newer("1.2.0", "1.01.01"))
        self.assertTrue(is_newer("1.01.02", "1.01.01"))
        self.assertTrue(is_newer("1.10.0", "1.9.0"))      # numeric, not text, comparison
        self.assertFalse(is_newer("1.2.0", "1.02.00"))     # equal
        self.assertFalse(is_newer("1.0.9", "1.1.0"))
        self.assertFalse(is_newer("v1.2", "1.2.0"))

    def test_garbage_is_never_newer(self):
        for bad in (None, "", "latest", "1.2.x", "1..2", 5, "1.2.0-beta"):
            self.assertFalse(is_newer(bad, "1.0.0"), bad)
        self.assertIsNone(parse_version("../1"))


class UrlTests(unittest.TestCase):
    M = "https://updates.example.com/releases/latest.json"

    def test_accepts_same_host_https(self):
        ok = "https://updates.example.com/releases/FirmwareUploader-Setup-1.2.0.exe"
        self.assertEqual(validate_url(ok, self.M), ok)

    def test_rejections(self):
        for bad in (
            "http://updates.example.com/releases/FirmwareUploader-Setup-1.2.0.exe",   # not HTTPS
            "https://evil.example.net/releases/FirmwareUploader-Setup-1.2.0.exe",     # other host
            "https://updates.example.com:8443/FirmwareUploader-Setup-1.2.0.exe",      # other port
            "https://updates.example.com/releases/setup.exe",                         # name
            "https://updates.example.com/releases/FirmwareUploader-Setup-1.2.0.exe.bat",
            "file:///C:/Windows/System32/calc.exe",
        ):
            with self.assertRaises(UpdateError, msg=bad):
                validate_url(bad, self.M)

    def test_plain_http_only_for_localhost(self):
        local = "http://127.0.0.1:8000/latest.json"
        validate_url("http://127.0.0.1:8000/FirmwareUploader-Setup-1.2.0.exe", local)
        with self.assertRaises(UpdateError):
            validate_url("http://10.0.0.5:8000/FirmwareUploader-Setup-1.2.0.exe", "http://10.0.0.5:8000/latest.json")


class CheckTests(UpdaterTestCase):
    def test_finds_newer_version(self):
        self.publish("1.2.0", mandatory=True)
        state = self.manager().check(manual=True)
        self.assertEqual(state["state"], "available")
        self.assertEqual(state["latest"]["version"], "1.2.0")
        self.assertTrue(state["latest"]["mandatory"])

    def test_up_to_date(self):
        self.publish("1.01.01")
        self.assertEqual(self.manager().check(manual=True)["state"], "up_to_date")

    def test_offline_is_quiet_and_fast(self):
        mgr = self.manager(manifest_url="http://127.0.0.1:1/latest.json")  # nothing listens
        started = time.time()
        state = mgr.check(manual=True)
        self.assertLess(time.time() - started, 5)
        self.assertEqual(state["state"], "check_failed")
        self.assertIn("reach", state["check_error"])

    def test_missing_manifest_and_bad_json(self):
        self.assertEqual(self.manager().check(manual=True)["state"], "check_failed")  # 404
        (self.web / "latest.json").write_text("not json")
        self.assertEqual(self.manager().check(manual=True)["state"], "check_failed")

    def test_no_build_for_this_platform_is_not_an_update(self):
        self.publish("1.2.0")
        mgr = self.manager()
        mgr.platform_key = "windows-arm64"
        self.assertEqual(mgr.check(manual=True)["state"], "up_to_date")

    def test_rejects_bad_checksum_and_foreign_installer(self):
        self.publish("1.2.0", sha="zz")
        self.assertEqual(self.manager().check(manual=True)["state"], "check_failed")
        self.publish("1.2.0", url="https://evil.example.net/FirmwareUploader-Setup-1.2.0.exe")
        self.assertEqual(self.manager().check(manual=True)["state"], "check_failed")

    def test_unconfigured_does_nothing(self):
        mgr = UpdateManager("1.0.0", self.data, manifest_url="", platform_key="windows-x64")
        self.assertFalse(mgr.configured)
        self.assertEqual(mgr.check(manual=True)["state"], "idle")

    def test_auto_check_setting_only_blocks_automatic_checks(self):
        self.publish("1.2.0")
        mgr = self.manager()
        mgr.set_auto_check(False)
        self.assertEqual(mgr.check(manual=False)["state"], "idle")
        self.assertEqual(mgr.check(manual=True)["state"], "available")
        self.assertFalse(self.manager().auto_check_enabled)       # persisted

    def test_slow_check_cannot_undo_a_download_that_started_meanwhile(self):
        self.publish("1.2.0")
        mgr = self.manager()
        mgr.check(manual=True)                                   # state: available
        gate, real_fetch = threading.Event(), mgr._fetch_manifest
        mgr._fetch_manifest = lambda: (gate.wait(5), real_fetch())[1]
        slow_check = threading.Thread(target=lambda: mgr.check(manual=True))
        slow_check.start()
        time.sleep(0.2)                                          # the second check is now waiting on the network
        mgr._download = lambda: None                             # keep the state at "downloading"
        mgr.start_download()
        gate.set()
        slow_check.join(5)
        self.assertEqual(mgr.state()["state"], "downloading")    # not reset to "available"
        with self.assertRaises(UpdateError):
            mgr.start_download()                                 # so no second download can start

    def test_failed_recheck_keeps_pending_update(self):
        self.publish("1.2.0")
        mgr = self.manager()
        mgr.check(manual=True)
        (self.web / "latest.json").unlink()
        state = mgr.check(manual=True)
        self.assertEqual(state["state"], "available")
        self.assertTrue(state["check_error"])


class DownloadInstallTests(UpdaterTestCase):
    def test_download_verifies_then_installs(self):
        self.publish("1.2.0")
        mgr = self.manager()
        mgr.check(manual=True)
        mgr.start_download()
        state = self.wait_for(mgr, "ready", "error")
        self.assertEqual(state["state"], "ready")
        self.assertEqual(state["progress"], 100)
        exits = []
        mgr.set_hooks(release=lambda: exits.append("released"), exit_app=lambda: exits.append("exit"))
        mgr.install()
        self.assertEqual(len(self.launched), 1)
        self.assertEqual(self.launched[0].read_bytes(), INSTALLER)
        time.sleep(1.3)
        self.assertEqual(exits, ["released", "exit"])

    def test_wrong_checksum_never_reaches_disk_or_installer(self):
        self.publish("1.2.0", sha="0" * 64)
        mgr = self.manager()
        mgr.check(manual=True)
        mgr.start_download()
        state = self.wait_for(mgr, "ready", "error")
        self.assertEqual(state["state"], "error")
        self.assertIn("integrity", state["message"])
        self.assertEqual(list((self.data / "updates").iterdir()), [])
        with self.assertRaises(UpdateError):
            mgr.install()
        self.assertEqual(self.launched, [])

    def test_wrong_size_is_rejected(self):
        self.publish("1.2.0", size=len(INSTALLER) - 1)
        mgr = self.manager()
        mgr.check(manual=True)
        mgr.start_download()
        self.assertEqual(self.wait_for(mgr, "ready", "error")["state"], "error")

    def test_install_refused_while_controller_busy(self):
        self.publish("1.2.0")
        mgr = self.manager()
        mgr.check(manual=True)
        mgr.start_download()
        self.wait_for(mgr, "ready")
        self.busy = True
        with self.assertRaises(UpdateBusy):
            mgr.install()
        self.assertEqual(self.launched, [])
        self.assertEqual(mgr.state()["state"], "ready")           # still installable later
        self.busy = False
        mgr.install()
        self.assertEqual(len(self.launched), 1)

    def test_tampered_file_is_caught_at_install_time(self):
        self.publish("1.2.0")
        mgr = self.manager()
        mgr.check(manual=True)
        mgr.start_download()
        self.wait_for(mgr, "ready")
        next((self.data / "updates").glob("*.exe")).write_bytes(b"malware")
        with self.assertRaises(UpdateError):
            mgr.install()
        self.assertEqual(self.launched, [])

    def _ready_manager(self):
        self.publish("1.2.0")
        mgr = self.manager()
        mgr.check(manual=True)
        mgr.start_download()
        self.wait_for(mgr, "ready")
        return mgr

    def test_blocked_installer_keeps_file_reports_real_error_and_allows_retry(self):
        mgr = self._ready_manager()
        attempts = []

        def blocked(path):
            attempts.append(path)
            error = OSError(22, "contains a virus")
            error.winerror = 225            # what Windows reports; Python only sets it natively on Windows
            raise error

        mgr._launcher = blocked
        with self.assertRaises(UpdateError) as caught:
            mgr.install()
        self.assertIn("225", str(caught.exception))
        self.assertIn("Security software", str(caught.exception))
        state = mgr.state()
        self.assertEqual(state["state"], "ready")                 # still installable, no re-download needed
        self.assertIn("225", state["message"])
        self.assertTrue(attempts[0].is_file())                    # file kept for a manual run
        mgr._launcher = self.launched.append                      # e.g. after the user allows it
        mgr.install()
        self.assertEqual(len(self.launched), 1)

    def test_interrupted_download_does_not_leave_ui_stuck(self):
        import http.client
        from unittest import mock
        self.publish("1.2.0")
        mgr = self.manager()
        mgr.check(manual=True)
        with mock.patch("updater.urllib.request.urlopen", side_effect=http.client.IncompleteRead(b"abc")):
            mgr.start_download()
            state = self.wait_for(mgr, "ready", "error")
        self.assertEqual(state["state"], "error")
        self.assertIn("IncompleteRead", state["message"])
        mgr.start_download()                                      # retry works once the network is back
        self.assertEqual(self.wait_for(mgr, "ready", "error")["state"], "ready")

    def test_installer_removed_by_antivirus_is_reported(self):
        mgr = self._ready_manager()
        next((self.data / "updates").glob("*.exe")).unlink()   # quarantined
        with self.assertRaises(UpdateError) as caught:
            mgr.install()
        self.assertIn("Antivirus", str(caught.exception))
        self.assertEqual(self.launched, [])
        self.assertEqual(mgr.state()["state"], "error")

    def test_existing_download_is_reused(self):
        self.publish("1.2.0")
        first = self.manager()
        first.check(manual=True)
        first.start_download()
        self.wait_for(first, "ready")
        self.assertEqual(self.manager().check(manual=True)["state"], "ready")   # e.g. after a restart

    def test_cannot_download_without_update(self):
        with self.assertRaises(UpdateError):
            self.manager().start_download()

    def test_old_installers_are_cleaned_up(self):
        updates = self.data / "updates"
        updates.mkdir()
        old, new, part = (updates / "FirmwareUploader-Setup-1.00.00.exe",
                          updates / "FirmwareUploader-Setup-9.0.0.exe",
                          updates / "FirmwareUploader-Setup-9.0.0.exe.part")
        for f in (old, new, part):
            f.write_bytes(b"x")
        self.manager()
        self.assertFalse(old.exists())
        self.assertFalse(part.exists())
        self.assertTrue(new.exists())


if __name__ == "__main__":
    unittest.main()
