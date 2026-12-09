"""Offline tests for non-purchasing connection diagnostics."""
import subprocess
import tempfile
from pathlib import Path
import unittest
from unittest.mock import call, patch

import device_diagnostics as diag


def result(stdout="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout, "")


class ConnectionGuideTests(unittest.TestCase):
    def test_google_one_listing_only_opens_play_on_the_checked_device(self):
        with patch.object(diag, "locate_adb", return_value="adb"), \
             patch.object(diag, "online_serials", return_value=["emulator-5554", "emulator-5556"]), \
             patch.object(diag, "_run", side_effect=[
                 result("package:com.android.vending\n"), result("Status: ok\n"),
             ]) as run:
            self.assertEqual(diag.open_google_one_listing("emulator-5556"), "opened")
        self.assertEqual(run.call_args_list, [
            call("adb", ["-s", "emulator-5556", "shell", "pm", "list", "packages", "-e", "com.android.vending"]),
            call("adb", ["-s", "emulator-5556", "shell", "am", "start", "-W", "-a", "android.intent.action.VIEW",
                         "-d", "https://play.google.com/store/apps/details?id=com.google.android.apps.subscriptions.red",
                         "-p", "com.android.vending"]),
        ])

    def test_google_one_listing_rejects_disconnected_target_or_ambiguous_devices(self):
        with patch.object(diag, "locate_adb", return_value="adb"), \
             patch.object(diag, "online_serials", return_value=["emulator-5554", "emulator-5556"]), \
             patch.object(diag, "same_boot_transports", return_value=False), \
             patch.object(diag, "_run") as run:
            self.assertEqual(diag.open_google_one_listing("offline"), "device_offline")
            self.assertEqual(diag.open_google_one_listing(), "multiple_devices")
        run.assert_not_called()

    def test_google_one_listing_requires_enabled_play_store(self):
        with patch.object(diag, "locate_adb", return_value="adb"), \
             patch.object(diag, "online_serials", return_value=["emulator-5554"]), \
             patch.object(diag, "_run", return_value=result()) as run:
            self.assertEqual(diag.open_google_one_listing(), "store_unavailable")
        run.assert_called_once()

    def test_poll_only_reads_adb_transports(self):
        with patch.object(diag, "locate_adb", return_value="adb"), \
             patch.object(diag, "_run", return_value=result(
                 "List of devices attached\nemulator-5554 device\nemulator-5556 offline\n")) as run:
            found = diag.poll_connection()
        self.assertEqual(found.state, "connected")
        self.assertEqual(found.devices, ("emulator-5554",))
        run.assert_called_once_with("adb", ["devices"])

    def test_poll_missing_and_unauthorized_are_not_connected(self):
        with patch.object(diag, "locate_adb", return_value=None):
            self.assertEqual(diag.poll_connection().state, "missing_adb")
        with patch.object(diag, "locate_adb", return_value="adb"), \
             patch.object(diag, "_run", return_value=result("List of devices attached\nemulator-5554 unauthorized\n")):
            self.assertEqual(diag.poll_connection().state, "disconnected")

    def test_adb_path_configuration_is_used(self):
        with tempfile.TemporaryDirectory() as folder:
            adb = Path(folder) / "adb.exe"
            adb.touch()
            with patch.dict(diag.os.environ, {"ADB_PATH": str(adb)}), \
                 patch.object(diag.shutil, "which", return_value=None):
                self.assertEqual(diag.locate_adb("win32"), str(adb))

    def test_missing_adb_gives_native_macos_guidance(self):
        with patch.object(diag, "locate_adb", return_value=None), \
             patch.object(diag.metadata, "version", side_effect=diag.metadata.PackageNotFoundError):
            found = diag.inspect_connection("darwin")
        self.assertEqual(found.status, "missing_adb")
        self.assertIn("brew install android-platform-tools", found.guidance)
        self.assertNotIn("PowerShell", " ".join(found.details + (found.guidance,)))

    def test_missing_adb_gives_windows_guidance(self):
        with patch.object(diag, "locate_adb", return_value=None), \
             patch.object(diag.metadata, "version", return_value="16.5.9"):
            found = diag.inspect_connection("win32")
        self.assertIn("MuMu", found.guidance)
        self.assertNotIn("brew", found.guidance)

    def test_unauthorized_device_has_actionable_message(self):
        with patch.object(diag, "locate_adb", return_value="adb"), \
             patch.object(diag.metadata, "version", return_value="16.5.9"), \
             patch.object(diag, "_run", return_value=result("List of devices attached\nemulator-5554 unauthorized\n")):
            found = diag.inspect_connection("win32")
        self.assertEqual(found.status, "no_online_device")
        self.assertIn("approve", found.guidance)

    def test_multiple_devices_fail_closed(self):
        with patch.object(diag, "locate_adb", return_value="adb"), \
             patch.object(diag.metadata, "version", return_value="16.5.9"), \
             patch.object(diag, "_run", return_value=result("List of devices attached\nemulator-5554 device\n127.0.0.1:16384 device\n")) as run:
            found = diag.inspect_connection("win32")
        self.assertEqual(found.status, "ambiguous")
        self.assertEqual(run.call_count, 1)

    def test_connected_device_uses_only_inspection_commands(self):
        calls = []
        def fake_run(adb, args):
            calls.append(args)
            if args == ["devices"]:
                return result("List of devices attached\nemulator-5554 device\n")
            if args[-2:] == ["getprop", "ro.product.cpu.abi"]:
                return result("arm64-v8a\n")
            if args[-3:] == ["pm", "path", diag.GOOGLE_ONE]:
                return result("package:/data/app/google-one/base.apk\n")
            if args[-3:] == ["pm", "path", diag.GOOGLE_PLAY]:
                return result("package:/data/app/play/base.apk\n")
            if args[-1:] == ["id"]:
                return result("uid=2000(shell) gid=2000(shell)\n")
            raise AssertionError(args)
        with patch.object(diag, "locate_adb", return_value="adb"), \
             patch.object(diag.metadata, "version", return_value="16.5.9"), \
             patch.object(diag, "_run", side_effect=fake_run):
            found = diag.inspect_connection("darwin")
        self.assertEqual(found.status, "connected")
        self.assertIn("Basic Android", found.headline)
        self.assertIn("unverified", found.guidance)
        self.assertEqual(len(calls), 5)
        flattened = str(calls).lower()
        for unsafe in ("connect", "install", "push", "root", "force-stop", "billing", "frida-server", "tap"):
            self.assertNotIn(unsafe, flattened)

    def test_missing_google_one_does_not_claim_billing_ready(self):
        def fake_run(adb, args):
            if args == ["devices"]:
                return result("List of devices attached\nemulator-5554 device\n")
            if args[-3:] == ["pm", "path", diag.GOOGLE_PLAY]:
                return result("package:/data/app/play/base.apk\n")
            return result("", 1)
        with patch.object(diag, "locate_adb", return_value="adb"), \
             patch.object(diag.metadata, "version", return_value="16.5.9"), \
             patch.object(diag, "_run", side_effect=fake_run):
            found = diag.inspect_connection("win32")
        self.assertEqual(found.status, "missing_google_one")
        self.assertIn("not detected", " ".join(found.details))

    def test_missing_play_store_is_reported(self):
        def fake_run(adb, args):
            if args == ["devices"]:
                return result("List of devices attached\nemulator-5554 device\n")
            if args[-3:] == ["pm", "path", diag.GOOGLE_ONE]:
                return result("package:/data/app/one/base.apk\n")
            return result("", 1)
        with patch.object(diag, "locate_adb", return_value="adb"), \
             patch.object(diag.metadata, "version", return_value="16.5.9"), \
             patch.object(diag, "_run", side_effect=fake_run):
            found = diag.inspect_connection("win32")
        self.assertEqual(found.status, "missing_google_play")

    def test_safe_text_does_not_echo_unsupported_data(self):
        self.assertEqual(diag._clean("secret\nanother"), "unknown")

    def test_adb_source_and_host_environment_detection(self):
        self.assertEqual(diag.adb_source_label(None), "Missing")
        self.assertEqual(diag.adb_source_label("C:/Program Files/Netease/MuMuPlayer-12.0/shell/adb.exe"), "MuMu ADB")
        self.assertEqual(diag.adb_source_label("D:/Program Files/LDPlayer/LDPlayer9/adb.exe"), "LDPlayer ADB")
        self.assertEqual(diag.adb_source_label("C:/Users/me/AppData/Local/Android/Sdk/platform-tools/adb.exe"),
                         "SDK Platform-Tools")
        self.assertEqual(diag.adb_source_label("/usr/local/bin/adb"), "System ADB")

        with patch.object(diag, "locate_adb", return_value="D:/Program Files/Netease/MuMu/nx_device/12.0/shell/adb.exe"), \
             patch.object(diag.metadata, "version", return_value="16.5.9"), \
             patch.object(diag.platform, "release", return_value="11"):
            host = diag.read_host_environment("win32")
        self.assertEqual(host.os_name, "Windows 11")
        self.assertEqual(host.frida_version, "16.5.9")
        self.assertTrue(host.frida_ok)
        self.assertTrue(host.adb_ready)
        self.assertEqual(host.adb_source, "MuMu ADB")

        with patch.object(diag, "locate_adb", return_value=None), \
             patch.object(diag.metadata, "version", side_effect=diag.metadata.PackageNotFoundError):
            missing = diag.read_host_environment("linux")
        self.assertFalse(missing.frida_ok)
        self.assertFalse(missing.adb_ready)
        self.assertEqual(missing.adb_source, "Missing")

    def test_collect_device_environment_and_snapshot(self):
        calls = []
        getprop_out = "\n".join([
            "[ro.product.model]: [23127PN0CC]",
            "[ro.product.brand]: [Netease]",
            "[ro.hardware]: [nx_main]",
            "[ro.build.version.release]: [12]",
            "[ro.build.version.sdk]: [32]",
            "[ro.product.cpu.abi]: [x86_64]",
        ])

        def fake_run(adb, args):
            calls.append(args)
            if args[-2:] == ["shell", "getprop"]:
                return result(getprop_out)
            if args[-2:] == ["shell", "id"]:
                return result("uid=0(root) gid=0(root)\n")
            if args[-3:] == ["shell", "ps", "-A"]:
                return result("root 1234 1 0 0 0 0 S frida-server\n")
            if args[-3:] == ["dumpsys", "package", diag.GOOGLE_PLAY]:
                return result("versionName=49.2.19-31 [0] [PR]\n")
            if args[-3:] == ["dumpsys", "package", diag.GOOGLE_ONE]:
                return result("versionName=1.245.10\n")
            raise AssertionError(args)

        with patch.object(diag, "_run", side_effect=fake_run), \
             patch.object(diag, "locate_adb", return_value="C:/Program Files/Netease/MuMuPlayer-12.0/shell/adb.exe"), \
             patch.object(diag.metadata, "version", return_value="16.5.9"):
            snap = diag.collect_environment_snapshot(diag.ConnectionStatus("connected", ("127.0.0.1:7555",)), "win32")

        self.assertEqual(snap.status, "connected")
        self.assertIsNotNone(snap.device)
        dev = snap.device
        self.assertEqual(dev.serial, "127.0.0.1:7555")
        self.assertEqual(dev.emulator_hint, "MuMu")
        self.assertEqual(dev.model, "23127PN0CC")
        self.assertEqual(dev.android_version, "12")
        self.assertEqual(dev.sdk_version, "32")
        self.assertEqual(dev.abi, "x86_64")
        self.assertEqual(dev.root_status, "root")
        self.assertIs(dev.frida_running, True)
        self.assertEqual(dev.play_version, "49.2.19-31")
        self.assertEqual(dev.google_one_version, "1.245.10")
        flattened = " ".join(str(c) for c in calls).lower()
        for unsafe in ("install", "push", "tap", "billing", "force-stop"):
            self.assertNotIn(unsafe, flattened)

        with patch.object(diag, "_run", side_effect=fake_run), \
             patch.object(diag, "locate_adb", return_value="/usr/bin/adb"), \
             patch.object(diag.metadata, "version", return_value="16.5.9"):
            linux_snap = diag.collect_environment_snapshot(diag.ConnectionStatus("connected", ("ABC123",)), "linux")
        self.assertEqual(linux_snap.device.serial, "")

        with patch.object(diag, "locate_adb", return_value=None), \
             patch.object(diag.metadata, "version", return_value="16.5.9"):
            ambig = diag.collect_environment_snapshot(diag.ConnectionStatus("connected", ("a", "b")), "win32")
            disc = diag.collect_environment_snapshot(diag.ConnectionStatus("disconnected"), "win32")
        self.assertEqual(ambig.status, "ambiguous")
        self.assertEqual(ambig.device_count, 2)
        self.assertEqual(disc.status, "disconnected")
        self.assertIsNone(disc.device)


if __name__ == "__main__":
    unittest.main()
