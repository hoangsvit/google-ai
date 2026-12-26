#!/usr/bin/env python3
"""Render real TUI screens with synthetic, non-transactional fixture states."""
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tui import AccountPicker, Approval, GoogleAITUI, ProOfferReview, SetupNotice, ProToUltraReview  # noqa: E402
from ultra_checkout import (ULTRA, LAUNCHED, review_text,  # noqa: E402
                            select_offers, public_rows)
from ultra_upgrade import UPGRADE_LAUNCHED, UPGRADE_SCAN  # noqa: E402
from rich.markup import escape  # noqa: E402
from tui_core import Outcome, account_picker_options  # noqa: E402
from device_diagnostics import ConnectionStatus  # noqa: E402
from textual.widgets import Button, Select, Static  # noqa: E402

SCENARIOS = {"startup", "disconnected", "offer_found", "step_picker", "approval", "review",
             "linux_startup", "linux_step_picker", "sku_offers", "sku_missing",
             "sku_extra_steps",
             "environment_ready", "adb_missing", "account_picker", "account_picker_windows",
             "offer_error", "offer_running", "approval_3", "approval_4", "review_3", "review_4",
             "retry_3", "account_unverified", "approval_2", "direct_step_picker",
             "pro_startup", "pro_prices", "pro_incomplete", "pro_offline",
             "ultra_review", "ultra_opened", "ultra_upgrade_review",
             "ultra_upgrade_ready", "ultra_upgrade_scanning", "ultra_upgrade_legacy_scanning",
             "ultra_upgrade_opening", "ultra_upgrade_opened", "ultra_upgrade_blocked"}


def _fixture_phase(micros, formatted, period):
    return {"micros": micros, "formatted": formatted, "currency": "USD", "period": period}


def _fixture_trial(product, period):
    return {"product": product, "id": "fixture-trial", "token": "fixture-token",
            "phases": [_fixture_phase(0, "$0.00", period), _fixture_phase(19990000, "$19.99", "P1M")]}


# Synthetic Play rows in returned order. They go through the real selector so
# the preview shows the archive rules: the first offer per trial product only
# (6 months is skipped because its first offer is paid), equal durations kept
# in Play order (student before g1.ai.2tb) and the first paid monthly Ultra last.
ULTRA_BUNDLE_FIXTURE = [
    _fixture_trial("g1.play.2tb.ai.student", "P12M"),
    {"product": "g1.2tb.ai.6months_eft", "id": "fixture-base", "token": "fixture-token",
     "phases": [_fixture_phase(19990000, "$19.99", "P1M")]},
    _fixture_trial("g1.2tb.ai.6months_eft", "P6M"),
    _fixture_trial("g1.ai.2tb.12months_eft", "P12M"),
    _fixture_trial("g1.2tb.ai.2months_eft", "P2M"),
    {"product": ULTRA, "id": "fixture-monthly", "token": "fixture-token",
     "phases": [_fixture_phase(199990000, "$199.99", "P1M")]},
    {"product": ULTRA, "id": "fixture-monthly-b", "token": "fixture-token",
     "phases": [_fixture_phase(299990000, "$299.99", "P1M")]},
]
scenario = os.environ.get("PREVIEW_SCENARIO", "")
if scenario not in SCENARIOS:
    raise SystemExit("Invalid preview scenario")


class PreviewApp(GoogleAITUI):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # Synthetic states; never invoke real Android/Google Play operations.
        # Linux scenarios explicitly activate the native Linux UI path.
        self.linux_mode = scenario.startswith("linux_")
        self.macos_mode = False
        self.native_mode = self.linux_mode
        self.windows_mode = not self.native_mode

    def _poll_connection(self, startup=False):
        pass  # Never probe host devices from a screenshot run.

    def run_stage(self, step):
        raise RuntimeError("Real stages are disabled in terminal previews")

    def _start(self, step, sequence, **kwargs):
        raise RuntimeError("Real operations are disabled in terminal previews")

    def run_pro_stack(self, *args, **kwargs):
        raise RuntimeError("Real Pro operations are disabled in terminal previews")

    def run_ultra_checkout(self, *args, **kwargs):
        raise RuntimeError("Real Ultra checkout is disabled in terminal previews")

    def run_ultra_upgrade(self, *args, **kwargs):
        raise RuntimeError("Real Ultra upgrade is disabled in terminal previews")

    def _legacy_ultra(self):
        self._show_group("ultra")
        if not self.advanced_visible:
            self.advanced_pressed()

    def _save_history(self, account, step, status):
        pass  # Do not persist fixture accounts or history.

    def _account_runtime_value(self, *args, **kwargs):
        raise RuntimeError("Real account lookups are disabled in terminal previews")

    def _preview_ready(self):
        self._legacy_ultra()
        self._checked_device = "emulator-5554"
        self._connection_state = ConnectionStatus("connected", ("emulator-5554",))
        self._selected_account = self._verified_account = "preview.one@example.invalid"
        self._offer_ready_account = self._verified_account
        self._offer_ready_device = self._checked_device
        self._offer_check_ready = True
        self.query_one("#device", Static).update("Device  •  Android connected (ADB)")
        self.query_one("#account", Static).update("Account  •  p***@example.invalid (SIMULATED)")
        self._set_workflow(0, "done")
        self._set_workflow(1, "done")

    def on_mount(self):
        super().on_mount()
        self.set_timer(0.5, self.prepare_scenario)

    def prepare_scenario(self):
        if scenario in {"startup", "linux_startup", "pro_startup"}:
            return
        if scenario in {"ultra_upgrade_ready", "ultra_upgrade_scanning", "ultra_upgrade_legacy_scanning",
                        "ultra_upgrade_opening", "ultra_upgrade_opened", "ultra_upgrade_blocked"}:
            # UI-only fixtures: never run a real scan, account lookup or checkout.
            self._show_group("ultra")
            if scenario == "ultra_upgrade_ready":
                return
            if scenario in {"ultra_upgrade_scanning", "ultra_upgrade_legacy_scanning", "ultra_upgrade_blocked"}:
                if scenario == "ultra_upgrade_legacy_scanning":
                    self._legacy_ultra()
                self._set_ultra_state("Scanning")
                step, locks = self._lock_pro_controls(
                    "Scan Pro -> Ultra upgrade",
                    "Checking active Play account, existing Pro subscriptions and Ultra quotes. No checkout opened.",
                    ultra=True, scanning=True,
                )
                self._begin_scan("Ultra")
                if scenario == "ultra_upgrade_blocked":
                    # Real completion handler with an empty synthetic read-only result.
                    result = UPGRADE_SCAN + json.dumps({"sources": [], "ultra_offers": []})
                    self.ultra_upgrade_finished(
                        True, result, "emulator-5554", "preview@example.invalid",
                        ULTRA, None, None, step, locks,
                    )
                return
            self._set_ultra_state("Review")
            step, locks = self._lock_pro_controls(
                "Open Ultra upgrade",
                "Opening Android upgrade checkout (cannot stop mid-launch; Q Quit waits).",
                ultra=True,
            )
            if scenario == "ultra_upgrade_opened":
                # A synthetic marker exercises the real completion UI, not a transaction.
                self.ultra_upgrade_finished(
                    True, UPGRADE_LAUNCHED, "emulator-5554", "preview@example.invalid",
                    ULTRA, "fixture-source", "0" * 64, step, locks,
                )
            return
        if scenario in {"ultra_review", "ultra_opened", "ultra_upgrade_review"}:
            self._show_group("ultra")
            if scenario == "ultra_review":
                self._set_ultra_state("Review")
                rows = public_rows(select_offers(ULTRA_BUNDLE_FIXTURE, ULTRA))
                self.push_screen(Approval("Review Ultra checkout (paid)",
                                          escape(review_text(rows, "p***@example.invalid"))))
            elif scenario == "ultra_upgrade_review":
                self._set_ultra_state("Review")
                scan_data = {
                    "sources": [{
                        "source_product": "g1.2tb.ai.subs_variant",
                        "products": ["g1.2tb.ai.subs_variant"],
                        "auto_renewing": True,
                        "eligible": True,
                        "reason": "",
                        "purchased_at": "2026-12-08",
                    }],
                    "ultra_offers": [
                        {
                            "product": ULTRA,
                            "offer": "",
                            "label": "30 TB",
                            "phases": [{"formatted": "$199.99", "currency": "USD", "micros": 199990000, "period": "P1M"}],
                        },
                        {
                            "product": "g1.20tb.v2",
                            "offer": "",
                            "label": "20 TB",
                            "phases": [{"formatted": "$149.99", "currency": "USD", "micros": 149990000, "period": "P1M"}],
                        },
                    ],
                }
                self.push_screen(ProToUltraReview(scan_data, "p***@example.invalid", preferred_product=ULTRA))
            else:
                # Real completion handler with a synthetic launch marker; nothing is opened.
                step, locks = self._lock_pro_controls("Open Ultra checkout", "SIMULATED", ultra=True)
                self.ultra_checkout_finished(True, LAUNCHED, "emulator-5554", "preview@example.invalid",
                                             "0" * 64, step, locks, ULTRA)
            return
        if scenario in ("pro_prices", "pro_incomplete", "pro_offline"):
            self._show_group("pro")
            reports = {
                "pro_prices": "SIMULATED prices\nPro trial · 18 months\nYouTube Premium Individual · 6 USD/month\nGoogle Home · 4 USD/month\nMonthly estimate · 10 USD",
                "pro_incomplete": "SIMULATED prices\nIncomplete scan. Estimate withheld.",
                "pro_offline": "SIMULATED scan\nFrida could not attach to Google One.",
            }
            if scenario == "pro_prices":
                self.push_screen(ProOfferReview(reports[scenario], "SIMULATED"))
            else:
                self.push_screen(SetupNotice("Pro · Scan failed", reports[scenario]))

            return
        if scenario == "environment_ready":
            self._connection_polled(ConnectionStatus("connected", ("emulator-5554",)))
            self._finished(0, Outcome("environment_ok", "Environment ready (SIMULATED)",
                                      "Android environment checked. Run Step 1 next."), {})
            return
        if scenario == "adb_missing":
            self._connection_polled(ConnectionStatus("missing_adb"))
            return
        if scenario == "account_picker":
            self._account_candidates_loaded(["preview.one@example.invalid",
                                             "preview.two@example.invalid"], "emulator-5554")
            return
        if scenario == "account_picker_windows":
            accounts = ["preview.one@example.invalid", "preview.two@example.invalid"]
            self.push_screen(AccountPicker(
                account_picker_options(accounts),
                can_remove=True,
                can_switch=True,
                serial="emulator-5554",
                current_account=accounts[0],
            ))
            return
        if scenario == "offer_error":
            self._finished(1, Outcome("tool_error", "Offer check failed (SIMULATED)",
                                      "Check Android connection and retry Step 1."), {})
            return
        if scenario == "account_unverified":
            self._finished(1, Outcome("listed", "Offers loaded", "Review offers."), {
                "offers": [{"product": "g1.2tb.ai.subs_variant", "id": "12months-eft",
                            "micros": "0", "period": "P1Y"}],
            })
            return
        if scenario == "offer_running":
            # UI-only snapshot; do not call _start or launch a worker.
            self.busy = True
            self.current_step = 1
            self._set_workflow(1, "running")
            self._set_status("Checking device and offers (SIMULATED)")
            self.query_one("#quickstart", Button).label = "Checking offers… 4s"
            self.query_one("#quickstart", Button).disabled = True
            self.query_one("#stop", Button).display = True
            self.query_one("#stop", Button).disabled = False
            return
        if scenario.startswith("approval_"):
            step = int(scenario.rsplit("_", 1)[1])
            self._preview_ready()
            self._confirm_stage(step, False)
            return
        if scenario.startswith("review_"):
            step = int(scenario.rsplit("_", 1)[1])
            self._preview_ready()
            self.current_step = step
            self.sequence = step == 3
            self._finished(step, Outcome("checkout_requested", f"Step {step} submitted (SIMULATED)",
                                         "Review the actual subscription in Google Play.", True), {})
            return
        if scenario == "retry_3":
            self._preview_ready()
            self.current_step = 3
            self._last_outcome = Outcome("tool_error", "Synthetic previous failure", "Review Google Play.")
            self._confirm_stage(3, False)
            return
        if scenario == "direct_step_picker":
            # Direct step selection without a prior catalogue scan.
            self._legacy_ultra()
            self.query_one("#step", Select).value = 3
            self._update_run_mode()
            # Display the step hint in the same screenshot as Run.
            self.call_after_refresh(lambda: self._reveal_step_control("#mode_hint"))
            return
        if scenario in ("sku_offers", "sku_missing", "sku_extra_steps"):
            offers = [
                {"product": sku, "id": "", "base_plan": "monthly",
                 "micros": price, "period": "P1M", "currency": "USD"}
                for sku, price in (("g1.30gb", "1000000"), ("g1.workspace_addon", "2000000"),
                                   ("g1.ai.pro", "199990000"))
            ]
            if scenario == "sku_missing":
                offers = []
            self._offer_report = {"status": "listed", "offers": offers}
            self.query_one("#offer_view").styles.height = 24
            self._render_offer_catalog()
            self._set_status("Step 1 complete (SIMULATED)")
            self._set_activity("Review the Plan A monthly plans below.")
            self.query_one("#status_panel").scroll_end(animate=False)
            return
        if scenario == "disconnected":
            self._connection_polled(ConnectionStatus("disconnected"))
        elif scenario == "offer_found":
            # The synthetic successful check needs the same device identity
            # that the real Step 1 status output supplies.
            self._received("Device emulator-5554")
            self._verified_account = "preview@example.invalid"
            self._finished(1, Outcome("listed", "Offers loaded", "Review offers"), {
                "status": "listed", "detected_play_account": "preview@example.invalid",
                "offers": [{"id": "12months-eft", "micros": "0", "period": "P1Y"}],
            })
        elif scenario in {"step_picker", "linux_step_picker"}:
            self._show_group("ultra")
        elif scenario == "approval":
            self._preview_ready()
            self._confirm_stage(2, True)
        elif scenario == "review":
            self._legacy_ultra()
            self._offer_check_ready = True
            self.sequence = True
            self.current_step = 2
            self._finished(2, Outcome("checkout_requested", "Checkout submitted - not yet verified",
                                     "Check Google Play subscriptions and renewal date.", True), {})


if __name__ == "__main__":
    with TemporaryDirectory(prefix="eplus-terminal-preview-") as directory:
        PreviewApp(repo=Path(directory), initial_tab="pro" if scenario == "pro_startup" else "settings").run()
