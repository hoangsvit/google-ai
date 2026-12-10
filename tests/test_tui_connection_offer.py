"""Mock-only regression tests for the TUI's new safe inspection actions."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import PropertyMock, patch

from device_diagnostics import (
    ConnectionDiagnosis, ConnectionStatus, DeviceEnvironment,
    EnvironmentSnapshot, HostEnvironment,
)
from tui_core import Outcome


class EnvPanelFormattingTests(unittest.TestCase):
    def test_host_and_device_env_formatting_covers_connected_missing_and_sdk36(self):
        from tui import GoogleAITUI, _format_device_env_text, _format_host_env_text

        host_ok = HostEnvironment("Windows 11", "3.13.2", "16.5.9", True, "MuMu ADB", True)
        host_txt = _format_host_env_text(host_ok).plain
        self.assertIn("Windows 11", host_txt)
        self.assertIn("Frida 16.5.9 ✓", host_txt)
        self.assertIn("MuMu ADB ✓", host_txt)

        host_bad = HostEnvironment("Linux", "3.13.2", "", False, "Missing", False)
        bad_txt = _format_host_env_text(host_bad).plain
        self.assertIn("Frida missing ✗", bad_txt)
        self.assertIn("ADB missing ✗", bad_txt)

        dev_ok = DeviceEnvironment(
            serial="127.0.0.1:7555",
            model="23127PN0CC",
            android_version="12",
            sdk_version="32",
            abi="x86_64",
            emulator_hint="MuMu",
            root_status="root",
            frida_running=True,
            play_version="49.2.19",
            google_one_version="1.245.1",
        )
        snap = EnvironmentSnapshot("connected", host_ok, dev_ok, 1)
        dev_txt = _format_device_env_text(snap).plain
        for fragment in (
            "MuMu (23127PN0CC)", "Android 12 (SDK 32)", "x86_64",
            "Root ✓", "frida-server ✓", "Play v49 ✓", "Google One ✓",
        ):
            self.assertIn(fragment, dev_txt)

        ambig_txt = _format_device_env_text(None, ConnectionStatus("connected", ("a", "b"))).plain
        self.assertIn("Multiple ADB devices (2 online)", ambig_txt)

        missing_txt = _format_device_env_text(None, ConnectionStatus("missing_adb")).plain
        self.assertIn("ADB missing", missing_txt)

        app = GoogleAITUI(repo=Path("."))
        widgets = {
            "#env_host_info": SimpleNamespace(value=None, update=lambda v: widgets["#env_host_info"].__setattr__("value", v)),
            "#env_device_info": SimpleNamespace(value=None, update=lambda v: widgets["#env_device_info"].__setattr__("value", v)),
            "#device": SimpleNamespace(value=None, update=lambda v: widgets["#device"].__setattr__("value", v)),
            "#account": SimpleNamespace(value=None, update=lambda v: widgets["#account"].__setattr__("value", v)),
            "#offer_view": SimpleNamespace(display=False, clear=lambda: None),
            "#offers_title": SimpleNamespace(display=False),
            "#next": SimpleNamespace(display=False, disabled=True),
            "#quickstart": SimpleNamespace(display=True, label=""),
            "#settings_env_panel": SimpleNamespace(display=False),
            "#settings_group": SimpleNamespace(display=True),
        }
        with (
            patch.object(GoogleAITUI, "screen", new_callable=PropertyMock,
                         return_value=SimpleNamespace(has_class=lambda _cls: False)),
            patch.object(GoogleAITUI, "is_mounted", new_callable=PropertyMock, return_value=True),
            patch.object(app, "query", side_effect=lambda sel: [widgets[sel]] if sel in widgets else []),
            patch.object(app, "query_one", side_effect=lambda sel, *_args: widgets[sel]),
            patch.object(app, "_set_tone"),
            patch.object(app, "_sync_status_chrome"),
            patch.object(app, "_update_run_mode"),
            patch.object(app, "notify"),
            patch.object(app, "push_screen"),
            patch.object(app, "_poll_connection"),
        ):
            app._connection_polled(ConnectionStatus("connected", ("127.0.0.1:7555",)), env_snapshot=snap)
            self.assertIn("Connected · MuMu · Android 12 (ADB)", str(widgets["#device"].value))
            self.assertIn("frida-server ✓", widgets["#env_device_info"].value.plain)

            app._connection_polled(ConnectionStatus("disconnected"))
            self.assertIn("Not connected", widgets["#env_device_info"].value.plain)

        with (
            patch.object(GoogleAITUI, "is_mounted", new_callable=PropertyMock, return_value=True),
            patch.object(app, "query", side_effect=lambda sel: [widgets[sel]] if sel in widgets else []),
            patch.object(app, "query_one", side_effect=lambda sel, *_args: widgets[sel]),
        ):
            with patch.object(GoogleAITUI, "screen", new_callable=PropertyMock,
                              return_value=SimpleNamespace(has_class=lambda cls: cls == "compact")):
                app._sync_env_panel_visibility()
                self.assertFalse(widgets["#settings_env_panel"].display)
            with patch.object(GoogleAITUI, "screen", new_callable=PropertyMock,
                              return_value=SimpleNamespace(has_class=lambda _cls: False)):
                app._sync_env_panel_visibility()
                self.assertTrue(widgets["#settings_env_panel"].display)


class ConnectionAndOfferUITests(unittest.IsolatedAsyncioTestCase):
    async def test_diagnose_button_shows_guidance_without_checkout(self):
        from tui import GoogleAITUI
        from textual.widgets import Button, Static
        fake = ConnectionDiagnosis(
            "missing_adb", "ADB not found",
            ("Host: macOS Terminal", "Frida host: not installed"),
            "Install Android SDK Platform-Tools, then retry.",
        )
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch("tui.inspect_connection", return_value=fake), \
                 patch("tui.subprocess.Popen") as checkout:
                async with app.run_test(size=(110, 35)) as pilot:
                    self.assertTrue(app.query_one("#diagnose", Button).display)
                    await pilot.click("#diagnose")
                    for _ in range(30):
                        await pilot.pause(0.05)
                        if not app._diagnosing:
                            break
                    self.assertFalse(app._diagnosing)
                    self.assertIn("ADB not found", str(app.query_one("#state", Static).render()))
                    self.assertIn("macOS Terminal", str(app.query_one("#step_result", Static).render()))
                    self.assertFalse(app.busy)
                checkout.assert_not_called()

    async def test_offer_explorer_is_only_shown_after_fresh_listing(self):
        from tui import GoogleAITUI
        from textual.widgets import RichLog, Static
        report = {"status": "listed", "offers": [
            {"product": "g1.2tb.ai.subs_variant", "id": "12months-eft",
             "micros": "0", "period": "P1Y", "token": "MUST_NOT_SHOW"}
        ]}
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch("tui.subprocess.Popen") as checkout:
                async with app.run_test(size=(110, 35)) as pilot:
                    viewer = app.query_one("#offer_view", RichLog)
                    self.assertFalse(viewer.display)
                    app._finished(1, Outcome("listed", "Offers loaded", "Inspect manually."), report)
                    await pilot.pause()
                    self.assertTrue(viewer.display)
                    self.assertTrue(app.query_one("#offers_title", Static).display)
                    self.assertGreater(len(viewer.lines), 0)
                    self.assertFalse(app.query_one("#next").display)
                checkout.assert_not_called()

    async def test_new_run_hides_old_offer_details(self):
        from tui import GoogleAITUI
        from textual.widgets import RichLog
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(GoogleAITUI, "run_stage"):
                async with app.run_test(size=(110, 35)):
                    viewer = app.query_one("#offer_view", RichLog)
                    app._finished(1, Outcome("listed", "Offers loaded", "Check"), {
                        "offers": [{"id": "eft-3mo", "micros": "0"}]})
                    self.assertTrue(viewer.display)
                    app._start(1, False)
                    self.assertFalse(viewer.display)
                    self.assertEqual(len(viewer.lines), 0)

    async def test_diagnosis_blocks_concurrent_paid_stage(self):
        from tui import GoogleAITUI
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(GoogleAITUI, "run_stage") as paid:
                async with app.run_test(size=(110, 35)):
                    app._offer_check_ready = True
                    app._diagnosing = True
                    app._start(2, False)
                    self.assertFalse(app.busy)
                    paid.assert_not_called()


if __name__ == "__main__":
    unittest.main()
