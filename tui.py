"""Interactive Textual frontend for ePlus AI Toolkit (Windows, macOS and Linux).

UI-only orchestration: the original run-all.ps1 and ultra0.py still own all
Android, Frida, Google Play, payment and account validation. The TUI never
declares an activated subscription from launchBillingFlow or a Subscribe tap.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
from collections import Counter
import io
import json
import os
import signal
from collections import deque
from datetime import datetime
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Link, RichLog, Select, SelectionList, Static

from offer_discovery import parse_step1, offer_details
from sku_catalog import CATALOG, adaptive_plan_labels, display_plan_name
from tui_core import STAGES, Outcome, RemoteNotice, RemoteNoticesFeed, UpdateStatus, check_toolkit_update, toolkit_build, \
    command_for_step, mask_email, account_picker_options, redact_diagnostic, \
    needs_setup, outcome_for_stage, read_fresh_report, cli_issue_outcome, \
    readable_issue_line, report_summary, safe_launch_diagnostic, validate_step, \
    offer_list_state, pro_scan_is_partial, parse_pro_stack_scan, filter_pro_offer_review, PRO_15_MONTH_PRODUCT, \
    PRO_STACK_SCAN_MARKER, PRO_STACK_LAUNCHED_MARKER, PRO_STACK_CHANGED_MARKER, PRO_STACK_NOT_OPENED_MARKER, \
    enrich_pro_trials_with_history, fetch_remote_notices, load_local_notices, \
    pro_default_selection_indices, pro_duplicate_skus, \
    pro_offer_approval_specs, pro_select_all_indices
from device_diagnostics import (
    ANDROID_16_SDK, FRIDA_REQUIRED, ConnectionDiagnosis, ConnectionStatus,
    EnvironmentSnapshot, HostEnvironment, collect_environment_snapshot,
    inspect_connection, locate_adb, open_google_one_listing, poll_connection,
    read_host_environment,
)
from ultra_upgrade import (
    CHARGE_FULL_PRICE, REPLACEMENT_MODES, UPGRADE_AFTER_LAUNCH, UPGRADE_CHANGED,
    UPGRADE_LAUNCHED, UPGRADE_SCAN, parse_upgrade_scan, replacement_mode_label,
    upgrade_approval_digest, upgrade_review_text,
)
from stage_history import (
    clear_pro_history, dismiss_notice_id, latest_history, read_dismissed_notices,
    read_history, read_pro_history, record_history, record_pro_history,
)
from ui_components import (
    COMPONENT_CSS, AlertBanner, AppButton, FooterKeyButton, GuideCard,
    PanelCard, SegmentedTabs, StatusBadge, StatusCard, TabButton,
)
from ultra_checkout import ULTRA

STEP_TITLES = ("Environment", "Available offers", "30 GB + Gmail Add-on", "Add Ultra", "Remove 30 GB")

_SELECT_BADGES = {
    "all": (" ALL ", "bold #e2e8f0 on #1e334a"),
    "new": (" NEW ", "bold #04131c on #38bdf8"),
    "new_dim": (" NEW ", "#64748b on #121c27"),
    "pro": (" PRO ", "bold #34d399 on #0f2520"),
    "pro_dim": (" PRO ", "#64748b on #121c27"),
    "exp": (" EXP ", "bold #f87171 on #261419"),
    "15m": (" 15M ", "bold #fbbf24 on #221a0f"),
    "cus": (" CUS ", "bold #7dd3fc on #162638"),
}


def _badged_option(kind: str, text: str, suffix: tuple[str, str] | None = None,
                   *, text_style: str = "") -> Text:
    badge, style = _SELECT_BADGES[kind]
    body: object = (f"  {text}", text_style) if text_style else f"  {text}"
    parts: list[object] = [(badge, style), body]
    if suffix is not None:
        parts.append(suffix)
    return Text.assemble(*parts)


def _format_host_env_text(host: HostEnvironment) -> Text:
    frida_part = (
        (f"Frida {host.frida_version} ✓", "#34d399") if host.frida_ok
        else (f"Frida {host.frida_version} (need {FRIDA_REQUIRED})", "#fbbf24") if host.frida_version
        else ("Frida missing ✗", "#f87171")
    )
    adb_part = (
        (f"{host.adb_source} ✓", "#34d399") if host.adb_ready
        else ("ADB missing ✗", "#f87171")
    )
    return Text.assemble(
        ("Host     ", "bold #7dd3fc"),
        f"{host.os_name} · Python {host.python_version} · ",
        frida_part,
        " · ",
        adb_part,
    )


def _format_device_env_text(snapshot: EnvironmentSnapshot | None,
                            poll_result: ConnectionStatus | None = None) -> Text:
    if snapshot is not None and snapshot.status == "connected" and snapshot.device is not None:
        dev = snapshot.device
        parts: list[object] = [("Device   ", "bold #7dd3fc")]
        name = dev.emulator_hint or dev.model or dev.serial or "Android"
        if dev.model and dev.emulator_hint and dev.model.casefold() != dev.emulator_hint.casefold():
            name = f"{dev.emulator_hint} ({dev.model})"
        parts.append(name)
        if dev.serial and f"({dev.serial})" not in name:
            parts.extend([" · ", (dev.serial, "#8fa8c2")])
        if dev.android_version:
            sdk = f" (SDK {dev.sdk_version})" if dev.sdk_version else ""
            android_style = "#f87171" if dev.sdk_version.isdigit() and int(dev.sdk_version) >= ANDROID_16_SDK else ""
            parts.append(" · ")
            parts.append((f"Android {dev.android_version}{sdk}", android_style))
        if dev.abi:
            parts.append(f" · {dev.abi}")
        root_label, root_style = {
            "root": ("Root ✓", "#34d399"),
            "su": ("su ✓", "#34d399"),
            "non-root": ("No root ✗", "#fbbf24"),
        }.get(dev.root_status, ("Root ?", "#8fa8c2"))
        parts.extend([" · ", (root_label, root_style)])
        if dev.frida_running is True:
            parts.extend([" · ", ("frida-server ✓", "#34d399")])
        elif dev.frida_running is False:
            parts.extend([" · ", ("frida-server stopped", "#fbbf24")])
        play_part = (f"Play v{dev.play_version.split('.')[0]} ✓", "#34d399") if dev.play_version else ("Play ✗", "#f87171")
        one_part = ("Google One ✓", "#34d399") if dev.google_one_version else ("Google One ✗", "#fbbf24")
        parts.extend([" · ", play_part, " · ", one_part])
        return Text.assemble(*parts)
    state = poll_result.state if poll_result is not None else (snapshot.status if snapshot is not None else "")
    devices = poll_result.devices if poll_result is not None else ()
    if state == "connected" and len(devices) > 1 or state == "ambiguous":
        count = len(devices) if len(devices) > 1 else (snapshot.device_count if snapshot else 2)
        return Text.assemble(
            ("Device   ", "bold #7dd3fc"),
            (f"Multiple ADB devices ({count} online) · Disconnect extra or select one explicitly", "#fbbf24"),
        )
    if state == "connected" and len(devices) == 1:
        return Text.assemble(
            ("Device   ", "bold #7dd3fc"),
            (f"Connected ({devices[0]})", "#34d399"),
            (" · Press Diagnose Android for full specs", "#8fa8c2"),
        )
    if state == "missing_adb":
        return Text.assemble(
            ("Device   ", "bold #7dd3fc"),
            ("ADB missing · Enable MuMu ADB or install Platform-Tools", "#f87171"),
        )
    return Text.assemble(
        ("Device   ", "bold #7dd3fc"),
        ("Not connected · Start MuMu or enable ADB debugging (auto-checks every 5s)", "#8fa8c2"),
    )


def kill_process_tree(child) -> None:
    """Terminate a read-only child process and its descendants.

    Falls back to killing the direct child if the tree kill fails or hangs.
    """
    if child.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"],
                           capture_output=True, text=True, timeout=8, check=False)
        else:
            os.killpg(child.pid, signal.SIGTERM)
    finally:
        if child.poll() is None:
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()


def run_child(command, *, timeout, cancellable=False, on_start=None, **kwargs):
    """Run like ``subprocess.run(capture_output=True)`` and return a CompletedProcess.

    A ``cancellable`` (read-only) child gets its own process group, and
    ``on_start`` receives the process so Stop can end its tree; it receives
    None when the child has finished. Checkout children are never cancellable.
    """
    group = {}
    if cancellable:
        group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                 else {"start_new_session": True})
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace",
                             **group, **kwargs)
    try:
        if on_start:
            on_start(child)
        try:
            stdout, stderr = child.communicate(timeout=timeout if cancellable else None)
        except subprocess.TimeoutExpired:
            if cancellable:
                try:
                    kill_process_tree(child)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if child.poll() is None:
                child.kill()
            child.communicate()
            raise
    finally:
        if on_start:
            on_start(None)
    return subprocess.CompletedProcess(command, child.returncode, stdout, stderr)


class LocalClock(Static):
    """Display the host's local date, time and current UTC offset."""

    def on_mount(self) -> None:
        self.update_time()
        self.set_interval(1, self.update_time)

    def update_time(self) -> None:
        local_time = datetime.now().astimezone()
        offset = local_time.strftime("%z")
        self.update(f"{local_time:%d/%m/%Y %H:%M:%S} UTC{offset[:3]}:{offset[3:]}")


class DashboardHeader(Horizontal):
    def __init__(self, title: str) -> None:
        super().__init__()
        self.display_title = title

    def compose(self) -> ComposeResult:
        with Horizontal(id="dashboard_info"):
            with Horizontal(id="brand_group"):
                yield Static("◈", id="brand_mark")
                yield Static(self.display_title, id="dashboard_title")
            yield LocalClock(id="local_clock")
        yield Link("Play subscriptions", url="https://play.google.com/store/account/subscriptions",
                   tooltip="Open Google Play subscriptions in your browser", id="play_subscriptions")


class TechnicalLog(RichLog):
    """Keep the latest technical output visible when a hidden log is revealed."""

    def on_resize(self, event) -> None:
        # RichLog may defer writes while display:none; its first visible resize
        # flushes those writes and finally gives the log a real scroll range.
        super().on_resize(event)
        if self.display:
            self.scroll_end(animate=False, immediate=True, x_axis=False)


class Approval(ModalScreen[bool]):
    """Clickable approval without long typed phrases."""

    CSS = COMPONENT_CSS + """
    Approval { align: center middle; background: #050910 84%; }
    #approval_card {
        width: 72; max-width: 94%; height: auto; max-height: 94%;
        padding: 1 2; background: #101824; border: round #f59e0b;
    }
    #approval_title { text-style: bold; margin-bottom: 1; }
    #approval_scroll { height: auto; max-height: 50vh; min-height: 0; overflow-y: auto; }
    #approval_message { margin-bottom: 1; }
    #approval_actions { height: 3; min-height: 3; align-horizontal: right; }
    #approval_actions .ep-btn { margin-left: 1; }
    Approval.compact #approval_card { padding: 0 2; }
    Approval.compact #approval_title { margin-bottom: 0; }
    """

    def __init__(self, title: str, message: str) -> None:
        super().__init__()
        self.title_text, self.message_text = title, message

    def compose(self) -> ComposeResult:
        with Vertical(id="approval_card", classes="ep-modal-card ep-modal-card--warn"):
            yield AlertBanner(self.title_text, tone="warn", id="approval_title")
            with VerticalScroll(id="approval_scroll", can_focus=True):
                yield Static(self.message_text, id="approval_message", classes="ep-modal-well")
            with Horizontal(id="approval_actions"):
                yield AppButton("Cancel", tone="neutral", id="cancel")
                yield AppButton("Continue", tone="warning", id="approve")

    def on_mount(self) -> None:
        self.set_class(self.app.size.height <= 22, "compact")

    def on_resize(self, event) -> None:
        self.set_class(event.size.height <= 22, "compact")

    @on(Button.Pressed, "#approval_actions Button")
    def approve(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "approve")


class ProOfferReview(ModalScreen[list[str] | None]):
    """Review observed offers and handle Continue or Cancel."""

    BINDINGS = [("escape", "cancel_review", "Cancel")]

    CSS = COMPONENT_CSS + """
    ProOfferReview { align: center middle; background: #050910 84%; }
    #pro_review_card { width: 96; max-width: 98%; height: 100%; max-height: 31;
                       padding: 0 1; border: round #38bdf8; background: #101824; }
    #pro_review_card .section { text-style: bold; margin-bottom: 0; }
    #pro_review_mode > SelectCurrent { background: #0c131d; border: round #25384f; padding: 0 1; }
    #pro_review_mode:focus > SelectCurrent { border: round #38bdf8; }
    #pro_review_scroll { height: 1fr; min-height: 5; }
    #pro_review_bulk { height: auto; margin-bottom: 0; align-horizontal: right; }
    #pro_review_bulk .ep-btn {
        width: auto; min-width: 12; height: 1; min-height: 1; margin-left: 1;
        border: none; padding: 0 1; background: #162638; color: #7dd3fc; text-style: none;
    }
    #pro_review_bulk .ep-btn:hover, #pro_review_bulk .ep-btn:focus {
        background: #1e354d; color: #ffffff; text-style: bold;
    }
    #pro_review_bulk .ep-btn:disabled {
        border: none; background: #0e1621; color: #546e87; text-style: none;
    }
    #pro_review_custom {
        height: 8; min-height: 4; border: round #25384f; background: #0c131d; margin-bottom: 1;
    }
    #pro_review_custom > .selection-list--button,
    #pro_review_custom > .selection-list--button-highlighted {
        color: #0c131d; background: #0c131d;
    }
    #pro_review_custom > .selection-list--button-selected {
        color: #34d399; background: #0f2520; text-style: bold;
    }
    #pro_review_custom > .selection-list--button-selected-highlighted {
        color: #6ee7b7; background: #13352c; text-style: bold;
    }
    #pro_review_warning { margin: 0; }
    #pro_review_rows { height: auto; color: #cbd9e6; }
    #pro_review_count { height: 1; color: #38bdf8; text-style: bold; margin-bottom: 0; }
    #pro_review_footer { height: auto; color: #8fa8c2; margin-top: 0; }
    #pro_review_actions { height: 3; }
    #pro_review_actions .ep-btn { width: 1fr; }
    #pro_review_cancel { margin-right: 1; }
    """

    def __init__(self, trials: list[dict], *, partial: bool = False,
                 repo: Path | None = None, account: str = "") -> None:
        super().__init__()
        self.trials = trials
        self.partial = partial
        self._repo = repo
        self._account = account
        self._new_skus = frozenset(CATALOG.new_pro_trial_products)
        self._multi_offer_skus = frozenset(
            sku for sku, count in Counter(item["product"] for item in trials).items() if count > 1
        )
        labels = adaptive_plan_labels([
            (display_plan_name(item["product"]), item["label"], item["product"],
             item.get("base_plan_id", ""), item.get("offer", ""))
            for item in trials
        ])
        # Filtering returns the original rows, so labels remain stable across modes.
        self._plan_labels = dict(zip(map(id, trials), labels))

    @staticmethod
    def _offer_tag(item: dict) -> str:
        offer = str(item.get("offer") or "").strip()
        if not offer or offer in {"(base)", "null"}:
            return ""
        return offer

    @staticmethod
    def _is_dimmed(item: dict) -> bool:
        return bool(item.get("active") or item.get("tried_at") or item.get("expired"))

    def _display_plan_label(self, item: dict) -> str:
        label = self._plan_labels[id(item)]
        sku = item["product"]
        if sku in self._new_skus and sku not in label:
            label = f"{label} · {sku}"
        offer = self._offer_tag(item)
        if sku in self._multi_offer_skus and offer:
            return f"{label} · [{offer}]"
        return label

    def _choice_label(self, item: dict) -> Text:
        dimmed = self._is_dimmed(item)
        is_new = item["product"] in self._new_skus
        if item.get("expired"):
            kind = "exp"
        else:
            kind = ("new_dim" if dimmed else "new") if is_new else ("pro_dim" if dimmed else "pro")
        text = self._display_plan_label(item)
        offer = self._offer_tag(item)
        if offer and offer not in {"trial", "freetrial", "o"} and f"[{offer}]" not in text:
            text = f"{text} · [{offer}]"
        suffix: tuple[str, str] | None = None
        if item.get("active"):
            suffix = (" · Active in Play", "#fbbf24")
        elif item.get("expired"):
            expired_note = str(item.get("expired_note") or "").strip()
            exp_text = f" · Expired ({expired_note})" if expired_note and expired_note != "Expired" else " · Expired"
            suffix = (exp_text, "#f87171")
        elif item.get("tried_at"):
            tried_at = str(item["tried_at"])
            short_date = tried_at[5:10] if len(tried_at) >= 10 else tried_at
            suffix = (f" · Tried {short_date}", "#94a3b8")
        return _badged_option(
            kind, f"{text} · {item['label']}", suffix,
            text_style="#64748b" if dimmed else "",
        )

    def _offer_table(self, rows: list[dict]) -> Text:
        if not rows:
            return Text("Select at least 1 offer to continue. No offers selected.", style="bold #f87171")
        app_width = self.app.size.width if self.is_mounted and self.app.size.width else 96
        card_width = min(96, max(54, int(app_width * 0.98)))
        avail = max(48, card_width - 6)
        table = Table(
            box=box.ROUNDED, expand=True, padding=(0, 1),
            border_style="#23384f", header_style="bold #38bdf8",
        )
        table.add_column("#", justify="right", style="#68829b", no_wrap=True)
        table.add_column("Period", style="#e6f1fa", no_wrap=True)
        table.add_column("Plan", style="#f1f6fb", overflow="fold")
        table.add_column("Note", no_wrap=True)
        for idx, item in enumerate(rows, 1):
            dimmed = self._is_dimmed(item)
            if item.get("active"):
                note = Text("Active", style="bold #fbbf24")
            elif item.get("expired"):
                note = Text("Expired", style="bold #f87171")
            elif item.get("tried_at"):
                note = Text("15m · Tried" if item["product"] == PRO_15_MONTH_PRODUCT else "Tried", style="#94a3b8")
            elif item["product"] == PRO_15_MONTH_PRODUCT:
                note = Text("15m warn", style="bold #fbbf24")
            elif item["product"] in self._new_skus:
                note = Text("New · $0", style="bold #38bdf8")
            else:
                note = Text("$0 trial", style="bold #34d399")
            period_text: object = Text(str(item.get("label") or "unknown"), style="#64748b" if dimmed else "#e6f1fa")
            plan_text: object = Text(self._display_plan_label(item), style="#64748b" if dimmed else "#f1f6fb")
            cells: list[object] = [str(idx), period_text, plan_text, note]
            table.add_row(*cells)
        buf = io.StringIO()
        console = Console(
            file=buf, width=avail, height=25, legacy_windows=False,
            force_terminal=True, color_system="truecolor",
        )
        console.print(table)
        return Text.from_ansi(buf.getvalue().rstrip("\r\n"))

    def compose(self) -> ComposeResult:
        all_rows = filter_pro_offer_review(self.trials, "all")
        new_rows = filter_pro_offer_review(self.trials, "new")
        tried_any = any(item.get("tried_at") for item in self.trials)
        default_selected = set(pro_default_selection_indices(self.trials))
        default_label = "Untried Offers (Default)" if tried_any else "All Offers (Default)"
        mode_options: list[tuple[object, str]] = [
            (_badged_option("all", default_label), "all"),
            (_badged_option("15m", "Exclude 15-Month Offer"), "exclude15"),
        ]
        if 0 < len(new_rows) <= len(all_rows):
            mode_options.append((_badged_option("new", f"Only New SKUs ({len(new_rows)})"), "new"))
        mode_options.append((_badged_option("cus", "Custom Selection"), "custom"))
        initial_mode = "all" if all_rows else "custom"
        with Vertical(id="pro_review_card", classes="ep-modal-card"):
            yield AlertBanner("Offer Selection", tone="info", classes="section", markup=False)
            yield Select(mode_options, value=initial_mode, allow_blank=False, id="pro_review_mode")
            yield AlertBanner("", tone="warn", id="pro_review_warning")
            yield Static("", id="pro_review_count", markup=False)
            with VerticalScroll(id="pro_review_scroll"):
                with Horizontal(id="pro_review_bulk"):
                    yield AppButton("Reset tried", tone="neutral", compact_inline=True, id="pro_review_reset_history")
                    yield AppButton("Select all", tone="neutral", compact_inline=True, id="pro_review_select_all")
                    yield AppButton("Clear all", tone="neutral", compact_inline=True, id="pro_review_clear")
                yield SelectionList(*[(self._choice_label(item), i, i in default_selected)
                                      for i, item in enumerate(self.trials)],
                                    id="pro_review_custom")
                yield Static("", id="pro_review_rows", markup=False)
            yield Static("Continue requests an Android checkout; eligibility and launch are not guaranteed.", id="pro_review_footer")
            with Horizontal(id="pro_review_actions"):
                yield AppButton("Cancel", tone="neutral", id="pro_review_cancel")
                yield AppButton("Continue", tone="primary", id="pro_review_continue")

    def on_mount(self) -> None:
        self._refresh_review()

    def on_resize(self) -> None:
        if self.is_mounted:
            self._refresh_review()

    @on(Select.Changed, "#pro_review_mode")
    def review_mode_changed(self) -> None:
        self._refresh_review()

    @on(SelectionList.SelectedChanged, "#pro_review_custom")
    def review_selection_changed(self) -> None:
        self._refresh_review()

    @on(Button.Pressed, "#pro_review_select_all")
    def select_all_pressed(self) -> None:
        choices = self.query_one("#pro_review_custom", SelectionList)
        target = pro_select_all_indices(self.trials, choices.selected)
        if len(target) == len(self.trials):
            choices.select_all()
        else:
            choices.deselect_all()
            for idx in target:
                choices.select(idx)
        self._refresh_review()

    @on(Button.Pressed, "#pro_review_clear")
    def clear_all_pressed(self) -> None:
        self.query_one("#pro_review_custom", SelectionList).deselect_all()
        self._refresh_review()

    @on(Button.Pressed, "#pro_review_reset_history")
    def reset_history_pressed(self) -> None:
        if self._repo is not None and self._account:
            clear_pro_history(self._repo, self._account)
        for item in self.trials:
            item.pop("tried_at", None)
            item.pop("tried_runs", None)
        choices = self.query_one("#pro_review_custom", SelectionList)
        if hasattr(choices, "replace_option_prompt_at_index"):
            for i, item in enumerate(self.trials):
                choices.replace_option_prompt_at_index(i, self._choice_label(item))
        self._refresh_review()

    def _refresh_review(self) -> None:
        mode = self.query_one("#pro_review_mode", Select).value
        choices = self.query_one("#pro_review_custom", SelectionList)
        is_custom = mode == "custom"
        choices.display = is_custom
        self.query_one("#pro_review_bulk").display = is_custom
        selected_indices = list(choices.selected)
        selected_count = len(selected_indices)
        rows = filter_pro_offer_review(self.trials, mode, selected_indices)
        duplicates = pro_duplicate_skus(rows) if is_custom else []
        distinct_skus = len({item["product"] for item in self.trials})
        distinct_selected = len({item["product"] for item in rows})
        self.query_one("#pro_review_select_all", Button).disabled = (
            not is_custom or (not duplicates and distinct_selected >= distinct_skus)
        )
        self.query_one("#pro_review_clear", Button).disabled = not is_custom or selected_count == 0
        tried_any = any(item.get("tried_at") for item in self.trials)
        try:
            reset_btn = self.query_one("#pro_review_reset_history", Button)
        except Exception:
            reset_btn = None
        if reset_btn is not None:
            reset_btn.display = is_custom and tried_any
            reset_btn.disabled = not (is_custom and tried_any)
        active_skipped = sum(1 for item in self.trials if item.get("active"))
        expired_skipped = sum(
            1 for item in self.trials if not item.get("active") and not item.get("tried_at") and item.get("expired")
        )
        tried_skipped = sum(
            1 for item in self.trials if not item.get("active") and not item.get("expired") and item.get("tried_at")
        )
        if duplicates:
            count_text: object = Text(
                f"Pick only 1 Offer ID per SKU ({', '.join(duplicates)}).",
                style="bold #f87171",
            )
        elif is_custom and not rows:
            count_text = Text(
                f"Select at least 1 offer to continue. (0 of {len(self.trials)} selected)",
                style="bold #f87171",
            )
        elif is_custom:
            count_text = f"{len(rows)} observed offer(s) shown. ({len(rows)} of {len(self.trials)} selected)"
        else:
            count_text = f"{len(rows)} observed offer(s) shown."
            skips = []
            if active_skipped:
                skips.append(f"{active_skipped} active in Play")
            if expired_skipped:
                skips.append(f"{expired_skipped} expired")
            if tried_skipped:
                skips.append(f"{tried_skipped} previously tried")
            if skips:
                count_text += f" ({', '.join(skips)} skipped)"
        self.query_one("#pro_review_count", Static).update(count_text)
        self.query_one("#pro_review_continue", Button).disabled = (not rows) or bool(duplicates)
        self.query_one("#pro_review_rows", Static).update(self._offer_table(rows))
        warning = ("Community reports possible Antigravity limits for the 15-month trial; "
                   "not confirmed by Google. " if any(item["product"] == PRO_15_MONTH_PRODUCT for item in rows) else "")
        expired_warn = (
            "Includes expired-marked SKU(s); verify availability in Google Play before subscribing. "
            if any(item.get("expired") for item in rows) else ""
        )
        skip_notes = ""
        if not is_custom:
            if active_skipped:
                skip_notes += "Active in Play offer(s) skipped by default; use Custom Selection to review. "
            if expired_skipped:
                skip_notes += "Expired SKU(s) skipped by default; use Custom Selection to review. "
            if tried_skipped:
                skip_notes += "Previously tried offer(s) skipped by default; use Custom Selection or Reset tried. "
        multi_note = (
            f"Multiple Offer IDs found for {', '.join(sorted(self._multi_offer_skus))}; "
            "use Custom Selection to pick a specific Offer ID. "
            if (self._multi_offer_skus and not is_custom) else ""
        )
        self.query_one("#pro_review_warning", Static).update(
            ("Partial scan. All Offers includes only offers observed in this scan. " if self.partial else "")
            + skip_notes + multi_note + expired_warn + warning + "Antigravity compatibility is not guaranteed.")

    @on(Button.Pressed, "#pro_review_continue")
    def continue_review(self) -> None:
        if self.query_one("#pro_review_continue", Button).disabled:
            return
        mode = self.query_one("#pro_review_mode", Select).value
        choices = self.query_one("#pro_review_custom", SelectionList)
        rows = filter_pro_offer_review(self.trials, mode, choices.selected)
        if not rows or pro_duplicate_skus(rows):
            self._refresh_review()
            return
        self.dismiss(pro_offer_approval_specs(rows, self._multi_offer_skus))

    @on(Button.Pressed, "#pro_review_cancel")
    def cancel_pressed(self) -> None:
        self.action_cancel_review()

    def action_cancel_review(self) -> None:
        self.dismiss(None)


class SetupNotice(ModalScreen[None]):
    CSS = COMPONENT_CSS + """
    SetupNotice { align: center middle; background: #050910 84%; }
    #notice_card { width: 72; max-width: 94%; height: auto; max-height: 90%;
                   padding: 1 2; background: #101824; border: round #f59e0b; }
    #notice_scroll { height: auto; max-height: 1fr; }
    #notice_card .section { text-style: bold; margin-bottom: 1; }
    #notice_card #notice_body,
    #notice_card #app_notice_instruction,
    #notice_card #connection_instruction {
        margin-bottom: 1;
    }
    #notice_close { width: 100%; }
    """

    def __init__(self, title: str, instruction: str, *, close_label: str = "Got it") -> None:
        super().__init__()
        self.notice_title, self.instruction = title, instruction
        self.close_label = close_label

    def compose(self) -> ComposeResult:
        with Vertical(id="notice_card", classes="ep-modal-card ep-modal-card--warn"):
            with VerticalScroll(id="notice_scroll"):
                yield AlertBanner(self.notice_title, tone="warn", classes="section")
                yield Static(self.instruction, id="notice_body", classes="ep-modal-well")
            yield AppButton(self.close_label, tone="primary", id="notice_close")

    @on(Button.Pressed, "#notice_close")
    def close_notice(self) -> None:
        self.dismiss(None)


class ProToUltraReview(ModalScreen[tuple[str, str, str, int] | None]):
    """Review an active Pro subscription, target Ultra tier and replacement mode."""

    BINDINGS = [("escape", "cancel_upgrade", "Cancel")]
    CSS = COMPONENT_CSS + """
    ProToUltraReview { align: center middle; background: #050910 84%; }
    #pro_ultra_card {
        width: 84; max-width: 96%; height: 94%; max-height: 33;
        padding: 0 2; background: #101824; border: round #f59e0b;
    }
    #pro_ultra_title { text-style: bold; margin: 1 0; }
    #pro_ultra_scroll { height: 1fr; min-height: 2; overflow-y: auto; }
    #pro_ultra_scroll Static { height: auto; margin-bottom: 0; color: #7dd3fc; text-style: bold; }
    #pro_ultra_scroll Select { margin-bottom: 1; }
    #pro_ultra_scroll Select > SelectCurrent { background: #0c131d; border: round #25384f; padding: 0 1; }
    #pro_ultra_scroll Select:focus > SelectCurrent { border: round #38bdf8; }
    #pro_ultra_scroll #pro_ultra_summary {
        color: #dbe9f6; text-style: none; padding: 0 1;
        background: #0c131d; border: round #1f3348;
    }
    #pro_ultra_actions { height: 3; min-height: 3; dock: bottom; align-horizontal: right; }
    #pro_ultra_actions .ep-btn { margin-left: 1; }
    ProToUltraReview.compact #pro_ultra_card { height: 100%; }
    ProToUltraReview.compact #pro_ultra_title { margin: 0; }
    ProToUltraReview.compact #pro_ultra_scroll Select { margin-bottom: 0; }
    """

    def __init__(self, scan_data: dict, account: str, *, preferred_product: str = "") -> None:
        super().__init__()
        self.scan_data = scan_data
        self.account = account
        self.eligible_sources = [s for s in scan_data["sources"] if s["eligible"]]
        self.ineligible_sources = [s for s in scan_data["sources"] if not s["eligible"]]
        self.ultra_offers = list(scan_data["ultra_offers"])
        self.play_store_warning = scan_data.get("play_store_warning", "")
        offer_products = [u["product"] for u in self.ultra_offers]
        self.default_target = preferred_product if preferred_product in offer_products else offer_products[0]
        sources = self.eligible_sources + self.ineligible_sources
        source_labels = adaptive_plan_labels([
            (", ".join(display_plan_name(p) for p in row["products"]),
             row.get("purchased_at", ""), ", ".join(row["products"]), "", "")
            for row in sources
        ])
        self._source_labels = dict(zip(map(id, sources), source_labels))
        target_labels = adaptive_plan_labels([
            (display_plan_name(row["product"]), row["phases"][0]["formatted"],
             row["product"], row.get("base_plan_id", ""), row.get("offer", ""))
            for row in self.ultra_offers
        ])
        self._target_labels = dict(zip(map(id, self.ultra_offers), target_labels))

    def compose(self) -> ComposeResult:
        new_skus = frozenset(CATALOG.new_pro_trial_products)
        source_options = [
            (
                _badged_option(
                    "new" if row["source_product"] in new_skus else "pro",
                    self._source_labels[id(row)] + (f" ({row['purchased_at']})" if row.get("purchased_at") else ""),
                ),
                row["source_product"],
            )
            for row in self.eligible_sources
        ]
        target_options = [
            (
                f"{self._target_labels[id(row)]} · {row['phases'][0]['formatted']} / mo",
                row["product"],
            )
            for row in self.ultra_offers
        ]
        mode_options = [(replacement_mode_label(mode), mode) for mode in REPLACEMENT_MODES]
        with Vertical(id="pro_ultra_card", classes="ep-modal-card ep-modal-card--warn"):
            yield AlertBanner("Review Pro → Ultra upgrade (paid)", tone="warn", id="pro_ultra_title", markup=False)
            with VerticalScroll(id="pro_ultra_scroll", can_focus=True):
                yield Static("Active Pro subscription to replace", markup=False)
                yield Select(source_options, value=self.eligible_sources[0]["source_product"],
                             allow_blank=False, id="pro_ultra_source")
                yield Static("Target Ultra plan", markup=False)
                yield Select(target_options, value=self.default_target,
                             allow_blank=False, id="pro_ultra_target")
                yield Static("Upgrade method", markup=False)
                yield Select(mode_options, value=CHARGE_FULL_PRICE,
                             allow_blank=False, id="pro_ultra_mode")
                yield Static("", id="pro_ultra_summary", markup=False)
            with Horizontal(id="pro_ultra_actions"):
                yield AppButton("Cancel", tone="neutral", id="pro_ultra_cancel")
                yield AppButton("Continue", tone="warning", id="pro_ultra_continue")

    def on_mount(self) -> None:
        self.set_class(self.app.size.height <= 22, "compact")
        self._refresh_summary()

    def on_resize(self, event) -> None:
        self.set_class(event.size.height <= 22, "compact")

    @on(Select.Changed, "#pro_ultra_source")
    @on(Select.Changed, "#pro_ultra_target")
    @on(Select.Changed, "#pro_ultra_mode")
    def selection_changed(self) -> None:
        self._refresh_summary()

    def _selected_choice(self) -> tuple[dict, dict, int] | None:
        source_id = self.query_one("#pro_ultra_source", Select).value
        target_id = self.query_one("#pro_ultra_target", Select).value
        mode = self.query_one("#pro_ultra_mode", Select).value
        source = next((row for row in self.eligible_sources if row["source_product"] == source_id), None)
        ultra = next((row for row in self.ultra_offers if row["product"] == target_id), None)
        if source is None or ultra is None or type(mode) is not int or mode not in REPLACEMENT_MODES:
            return None
        return (source, ultra, mode)

    def _refresh_summary(self) -> None:
        choice = self._selected_choice()
        continue_button = self.query_one("#pro_ultra_continue", Button)
        summary = self.query_one("#pro_ultra_summary", Static)
        if choice is None:
            continue_button.disabled = True
            summary.update("Select an eligible Pro subscription, target Ultra plan and upgrade method.")
            return
        source, ultra, mode = choice
        continue_button.disabled = False
        text = upgrade_review_text(
            source, ultra, self.account, play_store_warning=self.play_store_warning,
            replacement_mode=mode, source_label=self._source_labels[id(source)],
            target_label=self._target_labels[id(ultra)],
        )
        if self.ineligible_sources:
            skipped = ", ".join(self._source_labels[id(s)] + (f" ({s['purchased_at']})" if s.get("purchased_at") else "")
                                for s in self.ineligible_sources)
            text += f"\nSkipped non-upgradable subscription(s): {skipped}"
        summary.update(text)

    @on(Button.Pressed, "#pro_ultra_continue")
    def continue_pressed(self) -> None:
        choice = self._selected_choice()
        if choice is None or self.query_one("#pro_ultra_continue", Button).disabled:
            return
        source, ultra, mode = choice
        self.dismiss((
            source["source_product"],
            ultra["product"],
            upgrade_approval_digest(source["products"], ultra, mode),
            mode,
        ))

    @on(Button.Pressed, "#pro_ultra_cancel")
    def cancel_pressed(self) -> None:
        self.action_cancel_upgrade()

    def action_cancel_upgrade(self) -> None:
        self.dismiss(None)


class MissingAppNotice(SetupNotice):
    CSS = SetupNotice.CSS + """
    MissingAppNotice { align: center middle; }
    #app_notice_actions { height: 3; }
    #app_notice_actions .ep-btn { width: 1fr; }
    #app_notice_actions #notice_close { margin-right: 1; }
    """

    def __init__(self, title: str, instruction: str, serial: str) -> None:
        super().__init__(title, instruction)
        self.serial = serial

    def compose(self) -> ComposeResult:
        with Vertical(id="notice_card", classes="ep-modal-card ep-modal-card--warn"):
            with VerticalScroll(id="notice_scroll"):
                yield AlertBanner(self.notice_title, tone="warn", classes="section")
                yield Static(self.instruction, id="app_notice_instruction", classes="ep-modal-well")
            with Horizontal(id="app_notice_actions"):
                yield AppButton("Got it", tone="neutral", id="notice_close")
                yield AppButton("Open Google Play", tone="primary", id="open_google_play")

    @on(Button.Pressed, "#open_google_play")
    def open_play_pressed(self) -> None:
        button = self.query_one("#open_google_play", Button)
        if button.disabled:
            return
        button.disabled = True
        self.query_one("#notice_close", Button).disabled = True
        self.query_one("#app_notice_instruction", Static).update("Opening the Google One page on Android…")
        self.open_listing()

    @work(thread=True, exclusive=True, group="google-play-listing")
    def open_listing(self) -> None:
        outcome = open_google_one_listing(self.serial)
        try:
            self.app.call_from_thread(self.show_listing_result, outcome)
        except RuntimeError:
            pass  # The dashboard was closed while ADB was running.

    def show_listing_result(self, outcome: str) -> None:
        if not self.is_mounted:
            return
        guidance = {
            "opened": "Switch to Android and install or enable Google One in Google Play. "
                      "Open Google One once, then return here and run Check Device & Offers.",
            "missing_adb": "ADB was not found. Reconnect Android or set ADB_PATH to an existing adb executable.",
            "device_offline": "Reconnect the Android device, then try Open Google Play again.",
            "multiple_devices": "Leave only the intended Android device connected over ADB, then try again.",
            "store_unavailable": "Google Play is missing or disabled. Enable it in Android Settings, "
                                 "or use an Android image that includes Google Play.",
        }.get(outcome, "Could not open the listing. Open Google Play on Android and search for Google One.")
        self.query_one("#app_notice_instruction", Static).update(guidance)
        self.query_one("#open_google_play", Button).disabled = outcome == "opened"
        self.query_one("#notice_close", Button).disabled = False


class AccountPicker(ModalScreen[object]):
    """Choose a target account or switch Android Play and Google One profiles."""
    CSS = COMPONENT_CSS + """
    AccountPicker { align: center middle; background: #050910 84%; }
    #account_picker { width: 82; max-width: 96%; height: 94%; max-height: 24; padding: 1 2;
                      background: #101824; border: round #38bdf8; }
    #account_picker .section { text-style: bold; margin-bottom: 1; }
    AccountPicker.empty #account_picker { max-height: 19; }
    #account_picker_scroll { width: 100%; height: 1fr; min-height: 2; overflow-y: auto; }
    #account_picker_current { margin-bottom: 1; }
    #account_picker_hint { color: #9cb3c9; margin-bottom: 1; }
    #account_choice { width: 100%; }
    #account_choice > SelectCurrent { background: #0c131d; border: round #25384f; padding: 0 1; }
    #account_choice:focus > SelectCurrent { border: round #38bdf8; }
    #account_switch_status { margin-top: 1; display: none; }
    #account_switch_status.error { border-left: thick #f87171; background: #141219; color: #fca5a5; }
    #account_remove { width: 100%; margin-top: 1; }
    #account_picker_actions { width: 100%; height: auto; dock: bottom; margin-top: 1; }
    #account_picker_actions .ep-btn { width: 1fr; margin-right: 1; padding: 0; }
    #account_picker_actions .ep-btn.last { margin-right: 0; }
    AccountPicker.compact #account_picker { padding: 0 2; }
    AccountPicker.compact #account_picker .section,
    AccountPicker.compact #account_picker_current,
    AccountPicker.compact #account_picker_hint { margin-bottom: 0; }
    AccountPicker.compact #account_remove { height: 1; min-height: 1; border: none; background: #1b161d; }
    AccountPicker.narrow #account_picker_actions { layout: vertical; margin-top: 1; }
    AccountPicker.narrow #account_picker_actions .ep-btn {
        width: 100%; height: 1; min-height: 1; border: none; margin: 1 0 0 0;
    }
    AccountPicker.narrow #account_picker_actions Button.first { margin-top: 0; }
    """
    REMOVE = "remove"
    SWITCHED = "switched"

    def __init__(self, options: list[tuple[str, str]], *, has_hidden_accounts: bool = False,
                 can_remove: bool = False, can_switch: bool = False,
                 serial: str = "", current_account: str | None = None,
                 verified_account: str | None = None) -> None:
        super().__init__()
        self.options = options
        self.has_hidden_accounts = has_hidden_accounts
        self.can_remove = can_remove
        self.can_switch = can_switch
        self.serial = serial
        self.current_account = (current_account or "").strip().lower() or None
        self.verified_account = (verified_account or "").strip().lower() or None
        self._switching = False
        self._switch_started: float | None = None

    def _default_option_value(self) -> str:
        preferred = self.verified_account or self.current_account
        if preferred and any(preferred == account for _, account in self.options):
            return preferred
        return self.options[0][1]

    def _current_summary_text(self) -> str:
        if self.verified_account:
            return f"Toolkit active account: {mask_email(self.verified_account)} (Play verified)"
        if self.current_account:
            return f"Toolkit target account: {mask_email(self.current_account)} (Play unverified)"
        return "Toolkit target account: not selected yet"

    def compose(self) -> ComposeResult:
        with Vertical(id="account_picker", classes="ep-modal-card"):
            with VerticalScroll(id="account_picker_scroll"):
                yield AlertBanner("Google accounts on this device", tone="info", classes="section")
                yield AlertBanner(self._current_summary_text(), tone="ok", id="account_picker_current")
                if self.options:
                    if self.can_switch:
                        hint = (
                            "Switch Play & One changes Play Store and Google One on Android. "
                            "Use selected sets toolkit filter only."
                        )
                        if len(self.options) > 1:
                            hint += (
                                " Multi-account tip: Play Billing may stay bound to the installer account; "
                                "keep one account or reinstall Google One under target."
                            )
                    else:
                        hint = "Select the matching profile in Google Play and run Check Device & Offers to verify."
                    if self.has_hidden_accounts:
                        hint += " (Some account hints are indistinguishable.)"
                    yield Static(hint, id="account_picker_hint")
                    yield Select(self.options, value=self._default_option_value(),
                                 allow_blank=False, id="account_choice")
                else:
                    yield Static(
                        "No accounts are available to select. You can remove an account in Android settings.",
                        id="account_picker_hint",
                    )
                yield AlertBanner("", tone="info", id="account_switch_status")
                if self.can_remove:
                    yield AppButton("Remove account in Android", tone="danger", compact_inline=True, id="account_remove")
            with Horizontal(id="account_picker_actions"):
                yield AppButton("Close", tone="neutral", id="account_cancel",
                                classes=("first" if self.options else "first last"))
                if self.options:
                    yield AppButton(
                        "Use selected account", id="account_accept",
                        tone="neutral" if self.can_switch else "primary",
                        classes=("" if self.can_switch else "last"),
                    )
                    if self.can_switch:
                        yield AppButton("Switch Play & One", tone="primary",
                                        id="account_switch", classes="last")

    def on_mount(self) -> None:
        self.set_class(not self.options, "empty")
        self.set_interval(1, self._update_switch_time)

    def on_resize(self, event) -> None:
        self.set_class(event.size.width < 74, "narrow")
        self.set_class(event.size.height <= 22, "compact")

    def _update_switch_time(self) -> None:
        if self._switching and self._switch_started is not None:
            elapsed = int(time.monotonic() - self._switch_started)
            self.query_one("#account_switch", Button).label = f"Switching… {elapsed}s"

    def _set_switch_controls_disabled(self, disabled: bool) -> None:
        for selector in ("#account_choice", "#account_remove", "#account_cancel", "#account_accept", "#account_switch"):
            for widget in self.query(selector):
                widget.disabled = disabled

    def _show_switch_status(self, message: str, *, error: bool = False) -> None:
        status_widget = self.query_one("#account_switch_status", Static)
        status_widget.update(escape(message))
        status_widget.set_class(error, "error")
        status_widget.display = bool(message)

    @on(Button.Pressed, "#account_remove")
    def remove_pressed(self) -> None:
        if self.can_remove and not self._switching:
            self.dismiss(self.REMOVE)

    @on(Button.Pressed, "#account_switch")
    def switch_pressed(self) -> None:
        if not self.can_switch or not self.options or self._switching or self.app.busy or self.app._diagnosing:
            return
        value = self.query_one("#account_choice", Select).value
        if not any(value == account for _, account in self.options):
            return
        self._switching = True
        self._switch_started = time.monotonic()
        self._set_switch_controls_disabled(True)
        self.query_one("#account_switch", Button).label = "Switching… 0s"
        self._show_switch_status(
            f"Switching Google Play and Google One to {mask_email(value)} on Android…"
        )
        self._run_android_switch(value)

    @work(thread=True, exclusive=True, group="account-switch")
    def _run_android_switch(self, account: str) -> None:
        payload: dict = {}
        error_status = "runtime_lookup_failed"
        try:
            raw = self.app._account_runtime_value(
                "switch-play-accounts", self.serial, account=account, timeout=150,
            )
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                payload = parsed
                error_status = str(parsed.get("status") or "switch_failed")
        except subprocess.TimeoutExpired:
            error_status = "lookup_timeout"
        except (OSError, ValueError, RuntimeError):
            error_status = "runtime_lookup_failed"
        try:
            self.app.call_from_thread(self._android_switch_done, account, payload, error_status)
        except RuntimeError:
            pass

    @staticmethod
    def _switch_failure_message(status: str, target_account: str) -> str:
        masked = mask_email(target_account)
        return {
            "adb_missing": "ADB is unavailable. Run setup/diagnostics first.",
            "adb_error": "Could not query ADB devices. Reconnect MuMu and retry.",
            "device_missing": "No Android device is connected over ADB.",
            "device_mismatch": "The selected Android device is no longer online.",
            "device_ambiguous": "Multiple Android devices are connected. Leave only one device connected.",
            "adb_shell_unresponsive": "Android did not respond over ADB. Wait for boot or restart MuMu.",
            "ui_capture_failed": "Android UI capture failed while reading Google Play or Google One. Retry or restart MuMu.",
            "lookup_timeout": "Switching timed out on Android. Check MuMu and retry.",
            "play_app_missing": "Google Play Store is not installed or enabled on this device.",
            "play_launch_failed": "Could not open Google Play Store on Android. Open it manually and retry.",
            "play_avatar_not_found": "Could not locate the Play Store profile button. Open Play Store home and retry.",
            "play_target_not_found": f"{masked} was not visible in Play Store's account list. Select it manually in Google Play.",
            "play_switch_unverified": f"Could not verify {masked} as the active Play Store profile after switching.",
            "google_one_missing": f"Google Play switched to {masked}, but Google One is not installed on this device.",
            "google_one_launch_failed": f"Google Play switched to {masked}, but Google One failed to open.",
            "google_one_avatar_not_found": f"Google Play switched to {masked}, but Google One's profile button was not found.",
            "google_one_target_not_found": f"Google Play switched to {masked}, but {masked} was not visible in Google One.",
            "google_one_switch_unverified": f"Google Play switched to {masked}, but Google One did not confirm the switch.",
        }.get(status, f"Could not switch Play Store and Google One to {masked} ({status}). Switch manually on Android.")

    def _android_switch_done(self, account: str, payload: dict, status: str) -> None:
        if not self.is_mounted:
            return
        self._switching = False
        self._switch_started = None
        if status == "ready" and payload.get("account") == account:
            self.dismiss((self.SWITCHED, account, payload))
            return
        self._set_switch_controls_disabled(False)
        for btn in self.query("#account_switch"):
            btn.label = "Switch Play & One"
        self._show_switch_status(self._switch_failure_message(status, account), error=True)

    @on(Button.Pressed, "#account_picker_actions Button")
    def choose(self, event: Button.Pressed) -> None:
        if event.button.id == "account_switch":
            return
        if self._switching:
            return
        if event.button.id != "account_accept":
            self.dismiss(None)
            return
        value = self.query_one("#account_choice", Select).value
        self.dismiss(value if any(value == account for _, account in self.options) else None)


class ConnectionNotice(SetupNotice):
    """Dismissible warning for a missing Android connection."""
    CSS = SetupNotice.CSS + """
    ConnectionNotice { align: center middle; background: #050910 84%; }
    ConnectionNotice #notice_card { width: 74; max-width: 98%; padding: 1 1; border: round #f87171; }
    ConnectionNotice #connection_instruction { border: round #3a2329; background: #0c131d; }
    #connection_actions { height: auto; margin-top: 1; }
    #connection_actions .ep-btn { width: 1fr; padding: 0; }
    #connection_start_mumu, #connection_retry { margin-right: 1; }
    ConnectionNotice.compact #notice_card { padding: 0 1; max-height: 98%; }
    ConnectionNotice.compact #notice_card .section,
    ConnectionNotice.compact #notice_card #connection_instruction {
        border: none; border-left: thick #f87171; margin-bottom: 0;
    }
    ConnectionNotice.narrow #connection_actions { layout: vertical; margin-top: 0; }
    ConnectionNotice.narrow #connection_actions .ep-btn {
        width: 100%; height: 1; min-height: 1; margin: 1 0 0 0; border: none;
    }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="notice_card", classes="ep-modal-card ep-modal-card--err"):
            with VerticalScroll(id="notice_scroll"):
                yield AlertBanner(self.notice_title, tone="err", classes="section")
                yield Static(self.instruction, id="connection_instruction", classes="ep-modal-well")
            with Horizontal(id="connection_actions"):
                if sys.platform == "win32":
                    yield AppButton("Start MuMu", tone="success", id="connection_start_mumu")
                yield AppButton("Retry connection", tone="primary", id="connection_retry")
                yield AppButton("Got it", tone="neutral", id="notice_close")

    def on_mount(self) -> None:
        self._retry_started: float | None = None
        self.set_class(self.app.size.height <= 22, "compact")
        self.set_interval(1, self._update_retry_time)

    def on_resize(self, event) -> None:
        # Allow room for the longest label and equal-width buttons inside the card.
        self.set_class(event.size.width < 68, "narrow")
        self.set_class(event.size.height <= 22, "compact")

    def _update_retry_time(self) -> None:
        if self._retry_started is not None:
            elapsed = int(time.monotonic() - self._retry_started)
            self.query_one("#connection_retry", Button).label = f"Retrying… {elapsed}s"

    @on(Button.Pressed, "#connection_start_mumu")
    def start_mumu(self) -> None:
        if self._retry_started is not None or self.app.busy:
            return
        self._retry_started = time.monotonic()
        self.app._invalidate_connection_polls()
        self.query_one("#connection_start_mumu", Button).disabled = True
        self.query_one("#connection_retry", Button).disabled = True
        self.query_one("#notice_close", Button).disabled = True
        self.query_one("#connection_instruction", Static).update("Starting an existing MuMu instance…")
        self._start_mumu_worker()

    @work(thread=True, exclusive=True, group="connection-retry")
    def _start_mumu_worker(self) -> None:
        result = ConnectionStatus("adb_error")
        message = "MuMu startup could not complete. Open MuMu manually and check ADB."
        try:
            from device_diagnostics import locate_adb
            from mumu_remote import MuMuError, connect_existing_instance
            try:
                adb = locate_adb()
                if not adb:
                    raise MuMuError("ADB not found. Run the environment setup first.")
                result, message = connect_existing_instance(adb, poll_connection), ""
            except MuMuError as error:
                message = str(error)
        except Exception:
            # Even missing imports or unexpected worker errors must restore controls.
            pass
        finally:
            try:
                self.app.call_from_thread(self._retry_finished, result, message)
            except RuntimeError:
                pass  # The app has exited.

    @on(Button.Pressed, "#connection_retry")
    def retry_connection(self) -> None:
        if self._retry_started is not None or self.app.busy:
            return
        self._retry_started = time.monotonic()
        self.app._invalidate_connection_polls()
        if self.query("#connection_start_mumu"):
            self.query_one("#connection_start_mumu", Button).disabled = True
        self.query_one("#connection_retry", Button).disabled = True
        self.query_one("#notice_close", Button).disabled = True
        self._update_retry_time()
        self._retry_connection_worker()

    @work(thread=True, exclusive=True, group="connection-retry")
    def _retry_connection_worker(self) -> None:
        try:
            if sys.platform == "win32":
                from device_diagnostics import locate_adb
                from setup_env import connect_emulator
                adb = locate_adb()
                if adb:
                    connect_emulator(adb, quiet=True)
            result = poll_connection()
        except Exception:
            result = ConnectionStatus("adb_error")
        self.app.call_from_thread(self._retry_finished, result)

    def _retry_finished(self, result: ConnectionStatus, message: str = "") -> None:
        if not self.is_mounted:
            return
        self._retry_started = None
        if self.query("#connection_start_mumu"):
            self.query_one("#connection_start_mumu", Button).disabled = False
        self.query_one("#connection_retry", Button).disabled = False
        self.query_one("#connection_retry", Button).label = "Retry connection"
        self.query_one("#notice_close", Button).disabled = False
        if result.state == "connected":
            self.app._connection_polled(result)
        else:
            if getattr(self.app, "linux_mode", False):
                guidance = ("Still unable to connect. Unlock the Android phone, check USB "
                            "debugging and Linux USB permissions, then press Retry connection.")
            elif getattr(self.app, "macos_mode", False):
                guidance = ("Still unable to connect. Check the Android device or emulator, "
                            "approve ADB debugging and press Retry connection.")
            else:
                guidance = ("Still unable to connect. Close and reopen MuMu, wait for Android "
                            "to boot, enable ADB debugging, then press Retry connection.")
            self.query_one("#connection_instruction", Static).update(message or guidance)


def is_macos_platform() -> bool:
    return sys.platform == "darwin"


class GoogleAITUI(App[None]):
    TITLE = "ePlus AI Toolkit"
    SUB_TITLE = "ePlus.DEV"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        ("d", "toggle_debug", "Debug"),
        ("r", "run_selected", "Run"),
        ("q", "quit_safely", "Quit"),
    ]
    CSS = COMPONENT_CSS + """
    Screen { background: #0a0f17; color: #edf4fb; }
    DashboardHeader, #dashboard_footer { background: #0e1722; height: 1; padding: 0 1; }
    #dashboard_info { width: 1fr; height: 1; }
    #brand_group { width: 1fr; height: 1; }
    #brand_mark { width: auto; color: #38bdf8; text-style: bold; margin-right: 1; }
    #dashboard_title { width: 1fr; color: #f1f6fb; text-style: bold; text-wrap: nowrap; }
    #local_clock { width: auto; color: #8fa8c2; margin-right: 2; text-wrap: nowrap; }
    #play_subscriptions, #footer_support Link { width: auto; color: #38bdf8; text-style: underline; }
    #dashboard_footer { dock: bottom; }
    #footer_actions { width: 1fr; height: 1; }
    #footer_support { width: auto; height: 1; align-horizontal: right; color: #8fa8c2; }
    #support_label { width: auto; color: #68829b; }
    #support_label, #announcements_link { margin-right: 1; }
    #dashboard_footer #exit { margin-right: 0; background: #231922; color: #fca5a5; }
    #dashboard_footer #debug.active { background: #0d364d; color: #38bdf8; text-style: bold; }
    #dashboard_footer #footer_run { background: #112a3d; color: #7dd3fc; text-style: bold; }
    #dashboard_footer #exit:focus, #dashboard_footer #exit:hover { background: #3a1f28; color: #ffffff; }
    #screen { height: 1fr; min-height: 0; padding: 0 1; }
    #details { height: 3; margin: 1 0 0 0; }
    #account { margin-left: 1; }
    #choose_account { width: 18; min-width: 18; margin: 0 0 0 1; }
    #content { height: 1fr; min-height: 0; }
    #results { width: 100%; height: 1fr; min-height: 0; overflow-y: auto; scrollbar-size: 1 1; }
    .group_panel { margin-bottom: 1; }
    #settings_group { border: round #244b41; border-title-color: #34d399; }
    #settings_env_panel { display: none; border: round #1f3348; border-title-color: #34d399; padding: 0 2; }
    #env_host_info, #env_device_info { height: auto; color: #cbd9e6; }
    #pro_group { border: round #244a6b; border-title-color: #38bdf8; }
    #welcome_panel { border: round #4d3b1e; border-title-color: #fbbf24; }
    #welcome_panel, #pro_group { display: none; }
    .workflow-step { display: none; }
    #progress { margin-bottom: 1; border: none; background: #0c131d; height: 1; }
    #progress Static { width: 1fr; height: 1; content-align: center middle; color: #68829b; }
    #progress .running { background: #123347; color: #38bdf8; text-style: bold; }
    #progress .verified { background: #0f2520; color: #34d399; text-style: bold; }
    #settings_banner_prefix { width: auto; color: #7dd3fc; text-wrap: nowrap; }
    #update_status { width: 1fr; height: auto; color: #cbd9e6; }
    #remote_notice_bar {
        display: none; height: auto; min-height: 1; margin-bottom: 1; padding: 0 1;
    }
    #remote_notice_bar.tone-warn { border-left: thick #f59e0b; background: #221a0f; color: #fef3c7; }
    #remote_notice_bar.tone-err { border-left: thick #f87171; background: #261419; color: #fee2e2; }
    #remote_notice_bar.tone-info { border-left: thick #38bdf8; background: #0c131d; color: #f1f6fb; }
    #remote_notice_text { width: 1fr; height: auto; padding: 0 1 0 0; }
    #remote_notice_dismiss { width: auto; min-width: 9; height: 1; min-height: 1; border: none; padding: 0 1; }
    #pro_new_badge { margin: 1 0 1 1; }
    #pro_meta_hint, #ultra_meta_hint { text-align: right; color: #68829b; }
    #history { display: none; background: #0c131d; border: round #1f3348; padding: 0 1; margin-top: 1; color: #9cb3c9; }
    #history_toggle { width: auto; }
    #status_header { margin-top: 0; height: auto; }
    #status_spacer { width: 1fr; height: 1; }
    #active_step { width: 1fr; }
    #live_step { display: none; width: 100%; height: auto; text-style: bold; margin-top: 1; }
    #elapsed { width: auto; color: #7dd3fc; }
    #activity { color: #7dd3fc; display: none; margin-top: 1; }
    #state, #message, #activity { height: auto; }
    #reload, #settings_start_mumu { width: auto; padding: 0 1; }
    #review_step2 { display: none; }
    #nav_home, #nav_quick, #advanced, #sequence, #run_all { display: none; }
    #quickstart.checking:disabled, #run.checking:disabled {
        border: round #34d399; background: #0c3b2e; color: #a7f3d0; text-style: bold;
        text-opacity: 1; opacity: 1;
    }
    #welcome_panel #ultra_scan_stop, #pro_group #pro_scan_stop {
        display: none; width: 18; margin-left: 1;
    }
    #progress { display: none; }
    #refresh_offers { display: none; width: 100%; }
    #workflow_actions { display: none; height: auto; margin-top: 1; }

    #welcome { display: none; color: #38bdf8; text-style: bold; height: 1; }
    #quick_hint { display: none; }
    #read_only { display: none; }
    #form_row { width: 1fr; height: auto; }
    .field { width: 1fr; min-width: 12; height: auto; }
    #advanced_label { display: none; color: #7dd3fc; text-style: bold; height: 1; margin: 0 0 1 0; }
    #step { width: 100%; margin: 0; }
    #step > SelectCurrent { border: round #25384f; background: #0c131d; padding: 0 1; }
    #step:focus > SelectCurrent { border: round #38bdf8; }
    #step_controls { height: auto; }
    #run_row { width: 25; height: auto; margin-left: 1; }
    #run, #ultra_stop { width: 100%; margin: 0; }
    #ultra_stop { display: none; }
    #run_row.stopping { width: 25; }
    Screen.ultra-running #mode_hint { display: none; }
    #mode_hint { width: 1fr; height: auto; color: #8fa8c2; padding: 0; }
    #next, #stop { display: none; width: 100%; margin-top: 1; }
    #status_panel {
        height: 1fr; min-height: 5; border: round #25384f;
        border-title-color: #7dd3fc; padding: 0 2;
        overflow-y: auto; scrollbar-size: 1 1;
    }
    #state { color: #f1f6fb; text-style: bold; margin-top: 0; }
    #state.tone-ok { color: #34d399; }
    #state.tone-warn { color: #fbbf24; }
    #state.tone-err { color: #f87171; }
    #message { display: none; color: #cbd9e6; }
    #step_result { display: none; color: #6ee7b7; height: auto; margin-top: 1; }
    #idle_guide { height: auto; margin-top: 1; }
    #idle_summary { display: none; margin-top: 1; color: #9cb3c9; }
    #guide_safety { margin-left: 1; }
    #offers_title { display: none; color: #38bdf8; text-style: bold; margin-top: 1; }
    #offer_view {
        display: none; height: 8; min-height: 4; margin-top: 1;
        border: round #1f3348; background: #0c131d;
    }
    #activity { display: none; margin-top: 1; }
    #debug_log {
        display: none; height: 7; margin-bottom: 1;
        border: round #1f3348; background: #0c131d;
    }
    #manual { display: none; width: 100%; }
    #hint { display: none; }
    Screen.compact #hint { display: none; }
    Screen.compact #idle_guide, Screen.compact #idle_summary { display: none; }
    Screen.compact #details { height: 1; margin: 0; }
    Screen.compact .ep-info-card { height: 1; border: none; border-left: thick #25384f; }
    Screen.compact .ep-info-card.tone-ok { border-left: thick #34d399; }
    Screen.compact .ep-info-card.tone-warn { border-left: thick #fbbf24; }
    Screen.compact .ep-info-card.tone-err { border-left: thick #f87171; }
    Screen.compact .ep-btn--compact-inline {
        height: 1; min-height: 1; border: none; padding: 0 1;
    }
    Screen.compact .ep-badge--aligned { margin: 0; }
    Screen.compact .ep-meta-text { margin: 0 0 0 1; }
    Screen.compact .ep-slot-footer { min-height: 1; margin-top: 0; }
    Screen.compact #quick_hint, Screen.compact #read_only, Screen.compact #settings_env_panel { display: none; }
    Screen.compact #remote_notice_bar { margin-bottom: 0; }
    Screen.compact #debug_log { height: 5; margin-bottom: 0; }
    Screen.compact #settings_group .workflow-step,
    Screen.compact #welcome_panel .workflow-step,
    Screen.compact #welcome, Screen.compact #review_step2,
    Screen.compact #mode_hint { display: none; }
    Screen.compact .group_panel { max-height: 9; overflow-y: auto; padding: 0 1; margin-bottom: 0; }
    Screen.compact .ep-tabs { margin: 1 0 0 0; }
    Screen.tiny .ep-slot-cta { width: 17; min-width: 17; }
    Screen.tiny #upgrade_existing { width: 24; min-width: 24; }
    Screen.tiny #settings_banner_prefix, Screen.tiny #stage_settings, Screen.tiny #pro_meta_hint, Screen.tiny #ultra_meta_hint { display: none; }
    Screen.tiny #settings_actions {
        width: 100%; height: auto; layout: grid; grid-size: 2; grid-gutter: 0 1;
    }
    Screen.tiny #settings_actions .ep-btn { width: 100%; margin-left: 0; }
    Screen.compact #status_panel { height: 1fr; min-height: 5; padding: 0 1; }
    Screen.compact #status_header { height: 1; margin-bottom: 0; }
    Screen.compact #status_panel .section, Screen.compact #state, Screen.compact #step_result, Screen.compact #activity, Screen.compact #live_step { margin: 0; }
    Screen.compact #progress { border: none; margin: 0; }
    Screen.compact #workflow_actions { margin-top: 0; padding-top: 0; border-top: none; }
    Screen.compact #advanced_label { margin-bottom: 0; }
    Screen.compact #pro_new_badge { margin: 0 0 0 1; }
    Screen.compact #mode_hint { padding: 0; }
    Screen.tiny #ultra_scan_stop, Screen.tiny #pro_scan_stop { width: 17; }
    Screen.tiny #run_row { width: 17; }
    Screen.narrow #form_row { layout: vertical; }
    Screen.stacked-header DashboardHeader { layout: vertical; height: 2; align: right top; }
    Screen.stacked-header #dashboard_info { width: 100%; }
    Screen.stacked-header #local_clock { margin-right: 0; }
    Screen.stacked-title DashboardHeader { height: 3; }
    Screen.stacked-title #dashboard_info { layout: vertical; height: 2; }
    Screen.stacked-title #brand_group { width: 100%; }
    Screen.stacked-title #dashboard_title { width: 100%; }
    Screen.stacked-footer #dashboard_footer { layout: vertical; height: 2; }
    Screen.stacked-footer #footer_actions, Screen.stacked-footer #footer_support { width: 100%; }
    Screen.narrow #mode_hint { padding: 1 0 0 0; }
    """

    def __init__(self, *, repo: Path, selected_step: int = 1,
                 start_sequence: bool = False, initial_debug: bool = False,
                 show_advanced: bool = False, startup_probe: bool = False,
                 initial_tab: str = "settings") -> None:
        super().__init__()
        self.initial_tab = initial_tab if initial_tab in ("settings", "ultra", "pro") else "settings"
        self.repo = repo.resolve()
        self.build = toolkit_build(self.repo)
        self.title = f"{self.TITLE} · {self.build.version}"
        self.update_status = Static(
            "Checking for updates…" if startup_probe and self.build.commit else "",
            id="update_status", markup=False,
        )
        self.initial_step = validate_step(selected_step)
        self.macos_mode = is_macos_platform()
        self.linux_mode = sys.platform == "linux" and not self.macos_mode
        self.native_mode = self.macos_mode or self.linux_mode
        self.windows_mode = sys.platform == "win32" and not self.native_mode
        self.start_sequence = start_sequence
        self.show_advanced = show_advanced
        self.startup_probe = startup_probe
        self._detected_account_device: str | None = None
        self._detected_account_hint: str | None = None
        self.debug_visible = initial_debug
        self.busy = False
        self._diagnosing = False
        self.sequence = False
        self.current_step: int | None = None
        self._child: subprocess.Popen[str] | None = None
        # Read-only scans (Ultra and Pro) can be stopped; opening checkout cannot.
        self._scan_child: subprocess.Popen[str] | None = None
        self._scan_kind: str | None = None
        self._scan_cancel = False
        self._opening_checkout: str | None = None
        self._last_output: deque[str] = deque(maxlen=350)
        self._run_output: deque[str] = deque(maxlen=35)
        self._stop_after_step = False
        self._cancel_requested = False
        self._exit_after_step = False
        self._last_outcome: Outcome | None = None
        self._verified_sequence_steps: set[int] = set()
        self._verified_account: str | None = None
        self._selected_account: str | None = None
        self._history_account: str | None = None
        self._run_checkout_device: str | None = None
        self._environment_checked = False
        self._offer_ready_account: str | None = None
        self._accounts_loading = False
        self._offer_check_ready = False
        self._checked_device: str | None = None
        self._offer_ready_device: str | None = None
        self._selected_account_device: str | None = None
        self._manual_reply: str | None = None
        self._connection_state: ConnectionStatus | None = None
        self._connection_polling = False
        self._connection_generation = 0
        self._started_at: float | None = None
        self._last_activity_at: float | None = None
        self.advanced_visible = False
        self._last_mode = "single"
        self._offer_report: dict | None = None
        self._pending_pro_launch_items: list[dict] = []
        self._env_snapshot: EnvironmentSnapshot | None = None
        self._probed_env_devices: tuple[str, ...] = ()
        self._active_tab: str = self.initial_tab
        self._remote_feed: RemoteNoticesFeed = load_local_notices(self.repo)
        self._dismissed_notices: set[str] = set(read_dismissed_notices(self.repo))
        self._notified_remote_ids: set[str] = set()
        self._visible_remote_notice_id: str | None = None

    def compose(self) -> ComposeResult:
        yield DashboardHeader(self.title)
        with Vertical(id="screen"):
            with Horizontal(id="details"):
                yield StatusCard("Device  •  Auto-detect", id="device")
                yield StatusCard("Account  •  Not checked", id="account")
                yield AppButton("Choose account", tone="neutral", compact_inline=True, id="choose_account")
            with SegmentedTabs(id="group_tabs"):
                yield TabButton("Settings", active=True, id="tab_settings")
                yield TabButton("Pro", id="tab_pro")
                yield TabButton("Ultra", last=True, id="tab_ultra")
            with Vertical(id="content"):
                with Vertical(id="results"):
                    yield TechnicalLog(id="debug_log", wrap=True, highlight=False, markup=False)
                    with PanelCard(panel_title="Settings", id="settings_group", classes="group_panel"):
                        with Horizontal(id="settings_top", classes="ep-slot-top"):
                            yield Static(
                                "[b]Device check & diagnostics[/b]\n"
                                "[#8fa8c2]Inspect ADB connection, MuMu & list read-only Pro offers[/]",
                                id="settings_lead", classes="ep-slot-lead",
                            )
                            yield AppButton("Check Device & Offers", tone="primary", id="quickstart", classes="ep-slot-cta")
                        with Horizontal(id="settings_banner", classes="ep-callout ep-callout--info ep-slot-banner"):
                            yield Static(
                                "ℹ Read-only check · " if (self.startup_probe and self.build.commit) else "ℹ Read-only setup & Pro offer check",
                                id="settings_banner_prefix", markup=False,
                            )
                            yield self.update_status
                        with Horizontal(id="settings_footer", classes="ep-slot-footer"):
                            yield StatusBadge("Setup · Ready", aligned=True, id="stage_settings")
                            with Horizontal(id="settings_actions", classes="ep-slot-actions"):
                                yield AppButton("Environment", tone="neutral", compact_inline=True, id="settings_environment")
                                yield AppButton("Diagnose Android", tone="neutral", compact_inline=True, id="diagnose")
                                if self.windows_mode:
                                    yield AppButton("Start MuMu", tone="success", compact_inline=True, id="settings_start_mumu")
                                yield AppButton("Reload", tone="neutral", compact_inline=True, id="reload")
                        for stage in STAGES[:2]:
                            yield Static(f"○  {stage.number}. {stage.label}",
                                         id=f"stage_{stage.number}", classes="workflow-step")
                    with PanelCard(panel_title="Environment & Device", id="settings_env_panel", classes="group_panel"):
                        yield Static("", id="env_host_info", markup=False)
                        yield Static("", id="env_device_info", markup=False)
                    with PanelCard(panel_title="Pro", id="pro_group", classes="group_panel"):
                        pro_total = len(CATALOG.pro_trial_products)
                        pro_new = CATALOG.new_pro_trial_products
                        pro_base = pro_total - len(pro_new)
                        with Horizontal(id="pro_controls", classes="ep-slot-top"):
                            yield Static(
                                "[b]Scan and review Pro offers[/b]\n"
                                f"[#8fa8c2]Scans {pro_total} SKUs ({pro_base} Pro + {len(pro_new)} NEW, $0 first phase) · Opens review before checkout[/]",
                                id="stack_pro_label", classes="ep-slot-lead",
                            )
                            yield AppButton("Run this step", tone="primary", id="stack_pro_step", classes="ep-slot-cta")
                            yield AppButton("Stop scan", tone="warning", id="pro_scan_stop")
                        yield AlertBanner(
                            "✓ Safe preview first · Review $0 trial SKUs before opening Google Play checkout.",
                            tone="ok", id="pro_notice", classes="ep-slot-banner", markup=False,
                        )
                        with Horizontal(id="pro_meta_row", classes="ep-slot-footer"):
                            yield StatusBadge("Pro · Ready", aligned=True, id="stage_pro")
                            if pro_new:
                                yield StatusBadge(f"{len(pro_new)} NEW", aligned=True, id="pro_new_badge", classes="tone-info")
                            yield Static("No checkout runs until Continue", id="pro_meta_hint", classes="ep-meta-text")
                    with PanelCard(panel_title="Ultra", id="welcome_panel", classes="group_panel"):
                        yield Static("ULTRA", id="welcome")
                        yield Static("Choose a step to manage Ultra on the selected Play account.", id="quick_hint")
                        with Horizontal(id="ultra_direct_row", classes="ep-slot-top"):
                            yield Static(
                                "[b]Upgrade Pro to Ultra[/b]\n"
                                "[#8fa8c2]Scans active Pro & Ultra 20/30 TB · Review before checkout[/]",
                                id="ultra_lead", classes="ep-slot-lead",
                            )
                            yield AppButton("Upgrade existing Pro", tone="primary", id="upgrade_existing", classes="ep-slot-cta")
                            yield AppButton("Stop scan", tone="warning", id="ultra_scan_stop")
                        yield AlertBanner(
                            "▲ Paid checkout · Requires active auto-renewing Pro plan. Refunds are not guaranteed.",
                            tone="warn", id="ultra_warning", classes="ep-slot-banner", markup=False,
                        )
                        with Horizontal(id="ultra_meta_row", classes="ep-slot-footer"):
                            yield StatusBadge("Ultra · Ready", aligned=True, id="stage_ultra_direct")
                            yield Static("Pick 20 TB or 30 TB in review", id="ultra_meta_hint", classes="ep-meta-text")
                        with Horizontal(id="progress"):
                            for stage in STAGES[2:]:
                                yield Static(f"○  {stage.number - 1} · Pending", id=f"stage_{stage.number}")
                        yield AppButton("Run Ultra Step 1", tone="primary", id="review_step2")
                        with Vertical(id="workflow_actions"):
                            yield AppButton("Check Device & Offers — Step 1", tone="success", id="refresh_offers")
                            with Horizontal(id="step_controls"):
                                with Horizontal(id="form_row"):
                                    with Vertical(classes="field", id="step_field"):
                                        yield Static("Choose a step", id="advanced_label")
                                        yield Select(
                                            [(f"Step {stage.number - 1} · {STEP_TITLES[stage.number]}", stage.number)
                                             for stage in STAGES[2:]],
                                            value=max(2, self.initial_step), id="step", allow_blank=False)
                                with Horizontal(id="run_row"):
                                    yield AppButton("Run this step", tone="primary", id="run")
                                    yield AppButton("Stop after this step", tone="primary", id="ultra_stop")
                            yield Static("Confirm each paid step before checkout.", id="mode_hint")
                            yield AppButton("Run sequence from step", tone="neutral", id="sequence")
                            yield AppButton("Run all", tone="neutral", id="run_all")
                            yield Static("Ultra Steps 1–3 can open checkout and require confirmation.", id="read_only")
                    with Horizontal(id="remote_notice_bar", classes="ep-callout ep-callout--info"):
                        yield Static("", id="remote_notice_text", markup=False)
                        yield AppButton("Dismiss", tone="neutral", compact_inline=True, id="remote_notice_dismiss")
                    with PanelCard(panel_title="Live Status", id="status_panel"):
                        with Horizontal(id="status_header"):
                            yield StatusBadge("○ STANDBY", aligned=True, id="status_badge")
                            yield Static("", id="status_spacer")
                            yield AppButton("Activity history", tone="neutral", compact_inline=True, id="history_toggle")
                        with Horizontal(id="live_step", classes="ep-callout ep-callout--info"):
                            yield Static("", id="active_step")
                            yield Static("00:00", id="elapsed")
                        yield AppButton("Stop after current step", tone="danger", id="stop", disabled=True)
                        yield AppButton("Verified in Google Play → Next", tone="success", id="next", disabled=True)
                        yield Static("", id="activity")
                        yield Static("Ready", id="state")
                        yield Static("", id="message")
                        yield Static("", id="step_result")
                        with Horizontal(id="idle_guide"):
                            yield GuideCard(
                                "[b #38bdf8]SAFE WORKFLOW[/]\n"
                                "1. Check Device & Offers · 2. Choose account\n"
                                "3. Review Pro or Ultra offers before checkout",
                                id="guide_workflow",
                            )
                            yield GuideCard(
                                "[b #fbbf24]BILLING SAFETY & KEYS[/]\n"
                                "Never auto-taps Subscribe · Confirm charges in Play\n"
                                "[b]D[/] Debug  ·  [b]R[/] Run active tab  ·  [b]Q[/] Quit",
                                id="guide_safety",
                            )
                        yield Static("", id="idle_summary", classes="ep-callout ep-callout--info", markup=False)
                        yield Static("", id="history", markup=False)
                        yield Static("SUPPORTED OFFERS · FIRST PHASE ONLY", id="offers_title")
                        yield RichLog(id="offer_view", wrap=True, highlight=False, markup=False, auto_scroll=False)
                        yield AppButton("Completed action on Android", tone="neutral", id="manual", disabled=True)
                        yield Static("Review Google Play pricing and renewal terms "
                                     "before each checkout.", id="hint")
        with Horizontal(id="dashboard_footer"):
            with Horizontal(id="footer_actions"):
                yield FooterKeyButton("D Debug", id="debug", tooltip="Show or hide the execution log")
                yield FooterKeyButton("R Run", id="footer_run")
                yield FooterKeyButton("Q Quit", id="exit")
            with Horizontal(id="footer_support"):
                yield Static("Support:", id="support_label")
                yield Link("Announcements", url="https://t.me/eplus_news",
                           tooltip="ePlus announcements on Telegram", id="announcements_link")
                yield Link("Group Chat", url="https://t.me/+Qhyc6jQvh0xlYjI1",
                           tooltip="ePlus community chat on Telegram", id="chat_link")

    def on_resize(self, event) -> None:
        extra_version_width = max(0, len(self.build.version) - 7)
        self.screen.set_class(event.size.height < 27, "compact")
        self.screen.set_class(event.size.width < 90, "narrow")
        self.screen.set_class(event.size.width < 62, "tiny")
        self.screen.set_class(event.size.width < 78 + extra_version_width, "stacked-header")
        self.screen.set_class(event.size.width < 57 + extra_version_width, "stacked-title")
        self.screen.set_class(event.size.width < 67, "stacked-footer")
        self._sync_env_panel_visibility()
        self._sync_status_chrome()

    def _sync_env_panel_visibility(self) -> None:
        if not len(self.query("#settings_env_panel")):
            return
        on_settings = self.query_one("#settings_group").display
        compact = self.is_mounted and self.screen.has_class("compact")
        self.query_one("#settings_env_panel").display = on_settings and not compact

    @on(Button.Pressed, "#group_tabs Button")
    def group_pressed(self, event: Button.Pressed) -> None:
        self._show_group(event.button.id.removeprefix("tab_"))

    def _show_group(self, group: str) -> None:
        self._active_tab = group
        titles = {"settings": "Settings", "ultra": "Ultra", "pro": "Pro"}
        for name, panel in (("settings", "settings_group"), ("ultra", "welcome_panel"), ("pro", "pro_group")):
            active = group == name
            self.query_one(f"#{panel}").display = active
            tab = self.query_one(f"#tab_{name}", Button)
            tab.set_class(active, "active-tab")
            tab.label = f"▸ {titles[name]}" if active else titles[name]
        self._sync_env_panel_visibility()
        if group == "ultra" and (self.show_advanced or self.start_sequence) and not self.advanced_visible:
            self.advanced_pressed()
        self._sync_remote_notice_banner()
        self._sync_stop_button()
        self._sync_status_chrome()
        self.query_one("#results").scroll_home(animate=False)

    @on(Button.Pressed, "#settings_environment")
    def environment_pressed(self) -> None:
        self._confirm_stage(0, False)

    @on(Button.Pressed, "#stack_pro_step")
    def pro_stack_pressed(self) -> None:
        if self.busy or self._diagnosing or self._accounts_loading:
            return
        self._start_pro_stack_scan()

    @on(Button.Pressed, "#nav_home")
    def home_pressed(self) -> None:
        if not self.busy:
            self._set_message("Select Check Device & Offers to begin.")

    @on(Button.Pressed, "#nav_quick")
    def quick_pressed(self) -> None:
        self.quickstart_pressed()

    @on(Button.Pressed, "#reload")
    def reload_pressed(self) -> None:
        if self.busy or self._diagnosing or self._accounts_loading:
            return
        try:
            os.execv(sys.executable, [sys.executable, str(self.repo / "tui.py")])
        except OSError:
            self.notify("Could not reload toolkit. Close and reopen it.", severity="error")

    @on(Button.Pressed, "#settings_start_mumu")
    def settings_start_mumu_pressed(self) -> None:
        if self.busy or self._diagnosing or self._accounts_loading or not self.windows_mode:
            return
        self.push_screen(ConnectionNotice(
            "Android connection",
            "Choose Start MuMu to launch your existing MuMu instance, or Retry connection to re-check ADB.",
        ))

    @on(Button.Pressed, "#history_toggle")
    def toggle_activity_history(self) -> None:
        history = self.query_one("#history", Static)
        history.display = not history.display
        self.query_one("#history_toggle", Button).label = "Hide history" if history.display else "Activity history"
        self._sync_status_chrome()
        if history.display:
            self.call_after_refresh(history.scroll_visible)

    @on(Button.Pressed, "#choose_account")
    def choose_account_pressed(self) -> None:
        if self.busy or self._diagnosing or self._accounts_loading:
            return
        self._accounts_loading = True
        self.query_one("#review_step2", Button).disabled = True
        self.query_one("#choose_account", Button).disabled = True
        if len(self.query("#settings_start_mumu")):
            self.query_one("#settings_start_mumu", Button).disabled = True
        self._set_status("Reading Android accounts...")
        self._set_message("Looking for accounts on the connected device. "
                          "This does not open checkout or change the active Play Store account.")
        self.discover_account_candidates()

    def _account_runtime_value(self, command: str, serial: str = "", *, timeout: int = 60,
                               close_apps: bool = False, scan_owner: bool = False,
                               account: str = "") -> str:
        lookup = self.repo / "scripts" / "runtime-lookup.py"
        args = [sys.executable, str(lookup), command]
        if serial:
            args.extend(["--serial", serial])
        if account:
            args.extend(["--account", account])
        if close_apps:
            args.append("--close-apps")
        if scan_owner:
            options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                       if os.name == "nt" else {"start_new_session": True})
            proc = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", **options,
            )
            self._register_scan_child(proc)
            try:
                stdout, _ = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                self._kill_process_tree(proc)
                proc.communicate()
                raise
            finally:
                if self._scan_child is proc:
                    self._register_scan_child(None)
            returncode = proc.returncode
        else:
            result = subprocess.run(args, capture_output=True, text=True, errors="replace",
                                    timeout=timeout, check=False)
            returncode, stdout = result.returncode, result.stdout
        match = re.fullmatch(r"RUNTIME_RESULT:([A-Za-z0-9+/=]*)", (stdout or "").strip())
        if returncode or not match:
            raise RuntimeError("Android account lookup failed")
        return base64.b64decode(match.group(1), validate=True).decode("utf-8")

    @work(thread=True, exclusive=True, group="account-candidates")
    def discover_account_candidates(self, serial: str = "", generation: int | None = None) -> None:
        accounts = None
        try:
            if not serial:
                if generation is not None:
                    raise RuntimeError("Startup account lookup needs a unique existing transport")
                if self.windows_mode:
                    connection = self._connection_state
                    if connection and connection.state == "connected" and len(connection.devices) == 1:
                        serial = connection.devices[0]
                    else:
                        serial = self._account_runtime_value("device")
                else:
                    serial = self._checked_device or self._account_runtime_value("device")
            if not serial or not re.fullmatch(r"[A-Za-z0-9._:/-]{1,90}", serial):
                raise RuntimeError("No unambiguous Android device was found")
            existing = generation is not None or self.windows_mode
            raw = json.loads(self._account_runtime_value(
                "play-accounts-existing" if existing else "play-accounts", serial))
            if not isinstance(raw, list):
                raise ValueError("Android account list was invalid")
            accounts = sorted({x.lower() for x in raw if isinstance(x, str) and
                               re.fullmatch(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", x)})
        except (OSError, UnicodeError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            pass
        if generation is None:
            self.call_from_thread(self._account_candidates_loaded, accounts, serial)
        else:
            self.call_from_thread(self._show_detected_accounts, serial, generation, accounts)

    def _show_detected_accounts(self, serial: str, generation: int, accounts: list[str] | None) -> None:
        if (generation != self._connection_generation or self.busy or self._diagnosing
                or self._accounts_loading or self._selected_account or self._verified_account
                or not self._connection_state or self._connection_state.state != "connected"):
            return
        if not serial:
            self.query_one("#account", Static).update("Account  •  Android device not resolved")
            return
        if serial not in self._connection_state.devices:
            return
        if accounts is None:
            self.query_one("#account", Static).update("Account  •  Lookup unavailable; use Choose account")
        elif accounts:
            self._display_account_candidates(accounts, serial)
        else:
            self.query_one("#account", Static).update("Account  •  No Android account detected")

    def _display_account_candidates(self, accounts: list[str], serial: str) -> None:
        identity = mask_email(accounts[0]) if len(accounts) == 1 else f"{len(accounts)} Android accounts"
        card = self.query_one("#account", Static)
        card.update(f"Account  •  {escape(identity)} · Play unverified")
        self._set_tone(card, "warn")
        self._detected_account_device = serial or None
        self._detected_account_hint = identity if serial else None

    def _display_step_one_account(self, *, checking: bool) -> None:
        # Account hints are display-only. Only a fresh Play Store lookup can
        # fill _verified_account and participate in the checkout gate.
        device = self._detected_account_device
        connection = self._connection_state
        if self._checked_device:
            same_device = device == self._checked_device
        else:
            same_device = bool(connection and connection.state == "connected"
                               and device in connection.devices)
        identity = self._detected_account_hint if same_device else None
        if self._selected_account:
            identity = mask_email(self._selected_account)
        status = "Checking…" if checking else "Play unverified"
        label = f"{escape(identity)} · {status}" if identity else status
        self.query_one("#account", Static).update("Account  •  " + label)

    def _account_candidates_loaded(self, accounts: list[str] | None, serial: str = "") -> None:
        self._accounts_loading = False
        self.query_one("#choose_account", Button).disabled = self.busy or self._diagnosing
        self.query_one("#review_step2", Button).disabled = self.busy or self._diagnosing
        if self.busy or self._diagnosing:
            return
        lookup_failed = accounts is None
        accounts = accounts if accounts is not None else []
        options = account_picker_options(accounts)
        can_remove = sys.platform == "win32"
        if lookup_failed:
            self._set_status("Account list unavailable")
            self._set_message("Could not read Android accounts. Check the connection and retry Choose account.")
        elif not accounts:
            self._set_status("No Android accounts detected")
            self._set_message("Open Google Play and select the intended profile, then retry Choose account.")
        elif not options:
            self._set_status("No distinguishable account hints")
            self._set_message("Select the intended profile in Google Play, then retry Choose account.")
        else:
            self._set_status("Account lookup complete")
            self._set_message("Choose an account or close the picker without changing the selection.")
        if not options and not can_remove:
            return
        if accounts and not (self._selected_account or self._verified_account):
            self._display_account_candidates(accounts, serial)
        self.push_screen(
            AccountPicker(
                options,
                has_hidden_accounts=len(options) != len(accounts),
                can_remove=can_remove,
                can_switch=can_remove,
                serial=serial,
                current_account=self._selected_account,
                verified_account=self._verified_account,
            ),
            lambda choice: self._account_picker_closed(choice, serial),
        )

    def _account_picker_closed(self, choice: object, serial: str) -> None:
        if choice == AccountPicker.REMOVE:
            self._manage_android_accounts(serial)
        elif isinstance(choice, tuple) and len(choice) == 3 and choice[0] == AccountPicker.SWITCHED:
            _, account, result = choice
            self._account_switched_on_device(account, result if isinstance(result, dict) else {}, serial)
        elif isinstance(choice, str):
            self._account_chosen(choice, serial)

    def _account_switched_on_device(self, account: str, result: dict, serial: str = "") -> None:
        resolved_serial = str(result.get("serial") or serial or "")
        self._account_chosen(account, resolved_serial)
        card = self.query_one("#account", Static)
        card.update("Account  •  " + escape(mask_email(account)) + " (Play & One switched)")
        self._set_tone(card, "ok")
        self._set_status("Play Store & Google One switched")
        masked = mask_email(account)
        if result.get("multi_account"):
            self._set_message(
                f"Switched Google Play and Google One to {masked}. Run Check Device & Offers or an Ultra step next. "
                f"If Play Billing stays bound to another installer account, keep one account or reinstall Google One under {masked}."
            )
        else:
            self._set_message(
                f"Switched Google Play and Google One to {masked}. Run Check Device & Offers or an Ultra step next."
            )

    def _account_chosen(self, account: str | None, serial: str = "") -> None:
        if not account or self.busy or self._diagnosing:
            return
        self._selected_account = account
        self._selected_account_device = serial or None
        self._reset_account_verification()
        self._show_history(account)
        card = self.query_one("#account", Static)
        card.update("Account  •  " + escape(mask_email(account)) + " (selected)")
        self._set_tone(card, "ok")
        self._update_run_mode()
        self._set_status("Account selected — not yet verified")
        if self.windows_mode:
            self._set_message("Select the same profile in Google Play, then choose an Ultra step.")
        else:
            self._set_message("In Google Play, switch to the selected account. "
                              "Run Check Device & Offers. Selecting a candidate alone "
                              "never authorizes a checkout.")

    def _reset_account_verification(self) -> None:
        self._offer_report = None
        self.query_one("#offer_view", RichLog).clear()
        self.query_one("#offer_view", RichLog).display = False
        self.query_one("#offers_title", Static).display = False
        self._verified_account = None
        self._offer_ready_account = None
        self._offer_check_ready = False
        self._offer_ready_device = None
        self.sequence = False
        self.query_one("#next", Button).display = False
        self.query_one("#next", Button).disabled = True
        self.query_one("#quickstart", Button).display = True
        self.query_one("#quickstart", Button).label = "Check Device & Offers"

    def _manage_android_accounts(self, serial: str) -> None:
        if sys.platform != "win32" or isinstance(self.screen, ModalScreen):
            return
        if self.busy or self._diagnosing or self._accounts_loading:
            return
        self._invalidate_connection_polls()
        self._diagnosing = True
        self._selected_account = None
        self._selected_account_device = None
        self._detected_account_device = None
        self._detected_account_hint = None
        self._reset_account_verification()
        self._render_history(latest_history(self.repo), "Previous run · choose the intended Play account")
        self.query_one("#account", Static).update("Account  •  Not checked")
        for control in ("#choose_account", "#quickstart", "#diagnose", "#refresh_offers"):
            self.query_one(control, Button).disabled = True
        self._update_run_mode()
        self._set_status("Opening Android account settings…")
        self._set_message("Waiting for Android settings to open on the connected device.")
        self.open_android_account_settings(serial)

    @work(thread=True, exclusive=True, group="account-settings")
    def open_android_account_settings(self, serial: str) -> None:
        try:
            result = self._account_runtime_value("android-account-settings-connected", serial, timeout=35)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            result = "settings_unavailable"
        self.call_from_thread(self._android_account_settings_done, result)

    def _android_account_settings_done(self, result: str) -> None:
        if result == "opened":
            self._set_status("Android account settings opened")
            self.push_screen(SetupNotice(
                "Continue in MuMu",
                "Switch to the MuMu window. In Android settings, select the account and confirm Remove account. "
                "Synced account data will be removed from this device. Then return here.",
                close_label="Done managing",
            ), lambda _: self._finish_account_settings("Run Check Device & Offers to verify the Play account."))
            return
        title = "Could not open Android account settings"
        guidance = {
            "missing_adb": "Set ADB_PATH to an existing adb executable and reopen the toolkit.",
            "device_offline": "Reconnect the intended Android device and retry.",
            "adb_error": "Could not query ADB devices. Run Diagnose Android connection and retry.",
            "multiple_devices": "Leave only the intended MuMu device connected over ADB and try again.",
        }.get(result, "Open Settings in the MuMu window and select Accounts to remove an account.")
        self._set_status(title)
        self.push_screen(SetupNotice(title, guidance),
                         lambda _: self._finish_account_settings(guidance))

    def _finish_account_settings(self, guidance: str) -> None:
        self._diagnosing = False
        for control in ("#choose_account", "#quickstart", "#diagnose", "#refresh_offers"):
            self.query_one(control, Button).disabled = False
        self._update_run_mode()
        self._set_message(guidance)

    @on(Button.Pressed, "#diagnose")
    def diagnose_pressed(self) -> None:
        if self.busy or self._diagnosing:
            return
        self._invalidate_connection_polls()
        self._offer_report = None
        self.query_one("#offer_view", RichLog).clear()
        self.query_one("#offer_view", RichLog).display = False
        self.query_one("#offers_title", Static).display = False
        self._offer_check_ready = False
        self._offer_ready_device = None
        self.query_one("#quickstart", Button).label = "Check Device & Offers"
        self._diagnosing = True
        self._set_settings_state("Checking")
        self.query_one("#diagnose", Button).disabled = True
        self.query_one("#review_step2", Button).disabled = True
        self.query_one("#quickstart", Button).disabled = True
        if len(self.query("#settings_start_mumu")):
            self.query_one("#settings_start_mumu", Button).disabled = True
        self.query_one("#quickstart", Button).display = True
        self.query_one("#next", Button).display = False
        self.query_one("#next", Button).disabled = True
        self.sequence = False
        self.query_one("#run", Button).disabled = True
        self._set_status("Inspecting Android connection...")
        self._set_message(
            "Checking local ADB, Android transport and Google One. No checkout, "
            "installation or emulator reset; adb devices may start the local ADB server."
        )
        self.inspect_android_connection()

    @work(thread=True, exclusive=True, group="android-connection")
    def inspect_android_connection(self) -> None:
        env_snapshot: EnvironmentSnapshot | None = None
        try:
            diagnosis = inspect_connection()
            if diagnosis.status in ("missing_adb", "adb_error", "no_online_device", "ambiguous", "error"):
                mapped = {
                    "no_online_device": "disconnected",
                    "error": "adb_error",
                }.get(diagnosis.status, diagnosis.status)
                env_snapshot = EnvironmentSnapshot(
                    status=mapped,
                    host=read_host_environment(),
                    device=None,
                    device_count=2 if diagnosis.status == "ambiguous" else 0,
                )
            else:
                env_snapshot = collect_environment_snapshot()
        except Exception:
            diagnosis = ConnectionDiagnosis(
                "error", "Connection check could not complete", (),
                "Check the ADB installation and try again. No checkout was started.",
            )
            env_snapshot = EnvironmentSnapshot("adb_error", read_host_environment())
        self.call_from_thread(self._diagnosis_done, diagnosis, env_snapshot)

    def _diagnosis_done(self, diagnosis: ConnectionDiagnosis,
                        env_snapshot: EnvironmentSnapshot | None = None) -> None:
        self._diagnosing = False
        if env_snapshot is not None:
            self._env_snapshot = env_snapshot
            if env_snapshot.status == "connected" and env_snapshot.device and env_snapshot.device.serial:
                self._probed_env_devices = (env_snapshot.device.serial,)
            elif env_snapshot.status != "connected":
                self._probed_env_devices = ()
        self._refresh_env_panel()
        self.query_one("#diagnose", Button).disabled = False
        self.query_one("#quickstart", Button).disabled = False
        self.query_one("#run", Button).disabled = False
        self.query_one("#sequence", Button).disabled = False
        self._set_status(diagnosis.headline)
        self._set_message(diagnosis.guidance)
        self._set_settings_state("Failed" if diagnosis.status == "error" else "Completed")
        self.query_one("#step_result", Static).update("\n".join(diagnosis.details))
        self.query_one("#offers_title", Static).display = False
        self.query_one("#offer_view", RichLog).display = False
        self._update_run_mode()
        self._sync_status_chrome()

    def _refresh_env_panel(self) -> None:
        if not len(self.query("#env_host_info")):
            return
        host = self._env_snapshot.host if self._env_snapshot is not None else read_host_environment()
        self.query_one("#env_host_info", Static).update(_format_host_env_text(host))
        self.query_one("#env_device_info", Static).update(
            _format_device_env_text(self._env_snapshot, self._connection_state)
        )

    def on_mount(self) -> None:
        self.query_one("#settings_group").border_title = "Settings"
        self.query_one("#settings_env_panel").border_title = "Environment & Device"
        self.query_one("#welcome_panel").border_title = "Ultra"
        self.query_one("#pro_group").border_title = "Pro"
        self.query_one("#status_panel").border_title = "Live Status"
        self._refresh_env_panel()
        self._render_history(latest_history(self.repo),
                             "Previous run · choose the intended Play account" if self.windows_mode
                             else "Previous run · select an account and run Step 1 to verify")
        self.set_interval(1, self._refresh_elapsed)
        self.set_interval(5, self._poll_connection)
        if self.native_mode:
            self.query_one("#device", Static).update("Device  •  Auto-detect")
            self.query_one("#quick_hint", Static).update(
                "Check Android and Google AI offers before any subscription step."
            )
            self.query_one("#read_only", Static).update(
                "Ultra Steps 1–3 can charge money. Confirm account, future price and renewal date."
            )
        if self.linux_mode:
            self._set_message(
                "Offer checks can change Android settings. Use Diagnose Android connection to inspect USB first."
            )
        self.query_one("#debug_log", RichLog).display = self.debug_visible
        self._sync_debug_title()
        if self.start_sequence or self.show_advanced:
            self._show_group("ultra")
        else:
            self._show_group(self.initial_tab)
        self._update_run_mode()
        self._sync_status_chrome()
        if self.startup_probe:
            self._poll_connection(startup=True)
            if self.build.commit:
                self._check_update()
            else:
                self._set_update_text("Update status unavailable for this build")

    def _set_update_text(self, message: str) -> None:
        self.update_status.update(message)
        prefix = self.query("#settings_banner_prefix")
        if len(prefix):
            prefix.first().update(
                "ℹ Read-only check · " if message else "ℹ Read-only setup & Pro offer check"
            )

    @work(thread=True, exclusive=True, group="toolkit-update")
    def _check_update(self) -> None:
        result = check_toolkit_update(self.repo, self.build)
        feed = fetch_remote_notices(self.repo, self.build)
        try:
            self.call_from_thread(self._show_update, result)
            self.call_from_thread(self._apply_remote_notices, feed)
        except RuntimeError:
            pass  # The dashboard closed while the check was running.

    def _show_update(self, result: UpdateStatus) -> None:
        self._set_update_text(result.message)
        if result.notice:
            self.notify(result.message, title="Toolkit update")

    def _active_remote_notices(self, tab: str | None = None) -> list[RemoteNotice]:
        current_tab = tab if tab is not None else self._active_tab
        order = {"err": 0, "warn": 1, "info": 2}
        visible = [
            notice for notice in self._remote_feed.notices
            if notice.notice_id not in self._dismissed_notices and notice.tab in {"all", current_tab}
        ]
        return sorted(visible, key=lambda item: order.get(item.severity, 3))

    def _sync_remote_notice_banner(self) -> None:
        if not self.is_mounted:
            return
        bar = self.query_one("#remote_notice_bar", Horizontal)
        notices = self._active_remote_notices()
        if not notices:
            self._visible_remote_notice_id = None
            bar.display = False
            return
        current = notices[0]
        self._visible_remote_notice_id = current.notice_id
        icon = {"err": "✖", "warn": "▲", "info": "ℹ"}.get(current.severity, "ℹ")
        counter = f" ({len(notices)})" if len(notices) > 1 else ""
        self.query_one("#remote_notice_text", Static).update(
            f"{icon} [{current.title}]{counter} {current.message}"
        )
        self._set_tone(bar, current.severity)
        bar.display = True

    def _apply_remote_notices(self, feed: RemoteNoticesFeed) -> None:
        self._remote_feed = feed
        self._sync_remote_notice_banner()
        for notice in self._active_remote_notices():
            if notice.severity in {"warn", "err"} and notice.notice_id not in self._notified_remote_ids:
                self._notified_remote_ids.add(notice.notice_id)
                self.notify(notice.message, title=notice.title)
                break

    @on(Button.Pressed, "#remote_notice_dismiss")
    def remote_notice_dismissed(self) -> None:
        notice_id = self._visible_remote_notice_id
        if not notice_id:
            return
        self._dismissed_notices.add(notice_id)
        try:
            dismiss_notice_id(self.repo, notice_id)
        except OSError:
            pass
        self._sync_remote_notice_banner()

    def _invalidate_connection_polls(self) -> None:
        """A pre-operation poll must never overwrite a newer stage or diagnosis."""
        self._connection_generation += 1
        self._connection_polling = False

    def _poll_connection(self, startup: bool = False) -> None:
        if (self.busy or self._diagnosing or self._connection_polling or
                (isinstance(self.screen, ModalScreen) and not isinstance(self.screen, ConnectionNotice)) or
                (isinstance(self.screen, ConnectionNotice) and self.screen._retry_started is not None)):
            return
        self._connection_polling = True
        self._inspect_connection_periodically(
            self._connection_generation, startup, self._probed_env_devices,
        )

    @work(thread=True, exclusive=True, group="connection-monitor")
    def _inspect_connection_periodically(self, generation: int, startup: bool = False,
                                         known_devices: tuple[str, ...] = ()) -> None:
        env_snapshot: EnvironmentSnapshot | None = None
        try:
            result = poll_connection()
            if result.state == "connected" and len(result.devices) == 1 and result.devices != known_devices:
                env_snapshot = collect_environment_snapshot(result)
            elif startup and result.state != "connected":
                env_snapshot = EnvironmentSnapshot(status=result.state, host=read_host_environment())
        except Exception:
            result = ConnectionStatus("adb_error")
        try:
            self.call_from_thread(self._connection_polled, result, generation, startup, env_snapshot)
        except RuntimeError:
            pass  # The app was closed while the ADB command was in flight.

    def _connection_polled(self, result: ConnectionStatus, generation: int | None = None,
                           startup: bool = False,
                           env_snapshot: EnvironmentSnapshot | None = None) -> None:
        if generation is not None and generation != self._connection_generation:
            return
        self._connection_polling = False
        if (self.busy or self._diagnosing or
                (isinstance(self.screen, ModalScreen) and not isinstance(self.screen, ConnectionNotice))):
            return
        previous = self._connection_state
        self._connection_state = result
        changed = previous != result
        if env_snapshot is not None:
            self._env_snapshot = env_snapshot
            self._probed_env_devices = result.devices if result.state == "connected" else ()
        elif result.state != "connected" or result.devices != self._probed_env_devices:
            self._env_snapshot = None
            self._probed_env_devices = ()
        if changed:
            # Invalidate results from the prior connection observation, even
            # when the same serial disconnects and later reconnects.
            self._connection_generation += 1
        if result.state == "connected":
            label = "Android connected (ADB)" if len(result.devices) == 1 else "Multiple ADB devices"
            if len(result.devices) == 1 and self._env_snapshot and self._env_snapshot.device:
                dev = self._env_snapshot.device
                who = dev.emulator_hint or dev.model or "Android"
                android = f" · Android {dev.android_version}" if dev.android_version else ""
                label = f"Connected · {who}{android} (ADB)"
            card = self.query_one("#device", Static)
            card.update("Device  •  " + label)
            self._set_tone(card, "ok" if len(result.devices) == 1 else "warn")
            if changed and previous and previous.state != "connected":
                self.notify("Android connected. Run Check Device & Offers.")
            if isinstance(self.screen, ConnectionNotice):
                self.screen.dismiss(None)
        else:
            card = self.query_one("#device", Static)
            card.update("Device  •  Not connected")
            self._set_tone(card, "err")
        self._refresh_env_panel()
        self._sync_status_chrome()
        # Compare against the device Step 1 actually checked, not the older
        # idle observation. ADB polling alone never enables paid steps.
        checked_device_missing = self._offer_check_ready and (
            not self._offer_ready_device or self._offer_ready_device not in result.devices
        )
        if (result.state != "connected" or checked_device_missing or
                (not self._offer_check_ready and previous and previous.state == "connected" and changed)):
            self._offer_check_ready = False
            self._offer_ready_device = None
            self._offer_report = None
            self.query_one("#offer_view", RichLog).clear()
            self.query_one("#offer_view", RichLog).display = False
            self.query_one("#offers_title", Static).display = False
            self.sequence = False
            self.query_one("#next", Button).display = False
            self.query_one("#next", Button).disabled = True
            self.query_one("#quickstart", Button).display = True
            self.query_one("#quickstart", Button).label = "Check Device & Offers"
            self._update_run_mode()
        if self._detected_account_device and self._detected_account_device not in result.devices:
            card = self.query_one("#account", Static)
            card.update("Account  •  Not checked")
            self._set_tone(card, "")
            self._detected_account_device = None
            self._detected_account_hint = None
        if self.startup_probe and changed and not (self._selected_account or self._verified_account):
            if result.state == "connected" and not self._accounts_loading:
                if len(result.devices) == 1:
                    self.discover_account_candidates(result.devices[0], self._connection_generation)
                else:
                    self.query_one("#account", Static).update(
                        "Account  •  Android device not resolved; choose account manually")
        if result.state in ("missing_adb", "disconnected", "adb_error") and changed:
            if isinstance(self.screen, ConnectionNotice):
                return
            if result.state == "missing_adb":
                title = "ADB not found"
                guidance = ("Install Android SDK Platform-Tools and reconnect Android." if self.native_mode
                            else "Run Check Device & Offers to prepare ADB or install Android SDK Platform-Tools.")
            elif result.state == "adb_error":
                title = "ADB is not responding"
                guidance = "Check the ADB installation, then run Check Device & Offers."
            else:
                title = "Android is not connected"
                target = "Connect your Android device" if self.native_mode else "Start MuMu"
                guidance = (f"{target}, enable ADB debugging and approve any Android authorization prompt. "
                            "The connection will be checked again automatically.")
            if startup:
                self._set_message(guidance)
            self.push_screen(ConnectionNotice(title, guidance))

    @on(Button.Pressed, "#upgrade_existing")
    def upgrade_existing_pressed(self) -> None:
        self._start_pro_to_ultra_scan()

    @on(Button.Pressed, "#advanced_toggle")
    def advanced_pressed(self) -> None:
        if self.busy or self._diagnosing or self._accounts_loading:
            return
        self.advanced_visible = not self.advanced_visible
        self.query_one("#ultra_direct_row").display = not self.advanced_visible
        self.query_one("#ultra_warning").display = not self.advanced_visible
        stage_badge = self.query_one("#stage_ultra_direct", Static)
        if self.advanced_visible:
            stage_badge.update("Legacy · Plan A")
            self._set_tone(stage_badge, "warn")
        else:
            self._set_ultra_state("Ready")
        panel = self.query_one("#workflow_actions", Vertical)
        panel.display = self.advanced_visible
        self.query_one("#progress").display = self.advanced_visible
        if len(self.query("#advanced_toggle")):
            self.query_one("#advanced_toggle", Button).label = (
                "Hide legacy steps  −" if self.advanced_visible
                else "Legacy steps  +"
            )
        target = "#run" if self.advanced_visible else "#upgrade_existing"
        self.call_after_refresh(
            lambda: self._reveal_step_control(target)
        )

    def _reveal_step_control(self, selector: str) -> None:
        self.query_one(selector).scroll_visible(animate=False, immediate=True)
        if selector == "#run":
            # Keep the bottom border inside the viewport on compact terminals.
            self.query_one("#results").scroll_relative(y=1, animate=False, immediate=True)

    @on(Select.Changed, "#step")
    def step_changed(self) -> None:
        self._update_run_mode()

    def _update_run_mode(self) -> None:
        if len(self.query("#upgrade_existing")):
            disabled = self.busy or self._diagnosing or self._accounts_loading
            if len(self.query("#advanced_toggle")):
                self.query_one("#advanced_toggle", Button).disabled = disabled
            self.query_one("#upgrade_existing", Button).disabled = disabled
        if len(self.query("#review_step2")):
            self.query_one("#review_step2", Button).disabled = (
                self.busy or self._diagnosing or self._accounts_loading
            )
        if len(self.query("#settings_start_mumu")):
            self.query_one("#settings_start_mumu", Button).disabled = (
                self.busy or self._diagnosing or self._accounts_loading
            )
        if self.busy or self._diagnosing:
            for control in ("#step", "#run", "#sequence"):
                if len(self.query(control)):
                    self.query_one(control).disabled = True
            return
        # Textual can deliver a queued Select.Changed while its screen is
        # being unmounted (especially on Windows). Ignore stale UI events.
        if not len(self.query("#step")):
            return
        picker = self.query_one("#step", Select)
        picker.disabled = False
        self.query_one("#refresh_offers", Button).display = False
        run = self.query_one("#run", Button)
        run.disabled = False
        run.label = "Start sequence" if self.start_sequence else "Run this step"
        hint = "Each paid run checks the device, Play account and offer before checkout."
        if picker.value == 3:
            hint = "Ultra Step 2 checks the existing 30 GB + Gmail Add-on bundle. " + hint
        self.query_one("#mode_hint", Static).update(hint)

    def action_toggle_advanced(self) -> None:
        self.advanced_pressed()

    def _refresh_elapsed(self) -> None:
        # Textual may fire a queued interval while the screen is unmounting.
        # Avoid selecting widgets after shutdown (especially on Windows).
        if not self.is_mounted or not len(self.query("#elapsed")):
            return
        if not self.busy or self._started_at is None:
            return
        elapsed = int(time.monotonic() - self._started_at)
        self.query_one("#elapsed", Static).update(f"{elapsed // 60:02d}:{elapsed % 60:02d}")
        if self.current_step == 1:
            self.query_one("#quickstart", Button).label = f"Checking offers… {elapsed}s"
        elif self.current_step is not None:
            self.query_one("#quickstart", Button).label = f"Running Ultra Step {self.current_step - 1}… {elapsed}s"
        if self.current_step is not None:
            self.query_one("#run", Button).label = f"Running {self._step_label(self.current_step)}… {elapsed}s"
        if self._last_activity_at is not None:
            idle = int(time.monotonic() - self._last_activity_at)
            if idle >= 30:
                waiting = ""
                if self._stop_after_step and self.current_step not in (0, 1):
                    waiting = "Exit queued. " if self._exit_after_step else "Stop queued. "
                self._set_activity(
                    f"{waiting}No new output for {idle}s. Check "
                    f"{'Android' if self.native_mode else 'MuMu'} or technical details."
                )

    @staticmethod
    def _step_label(step: int) -> str:
        return f"Ultra Step {step - 1}" if step >= 2 else f"Step {step}"

    def _set_workflow(self, step: int, state: str) -> None:
        marker = {"running": "●", "done": "✓", "review": "!"}.get(state, "○")
        if step not in range(len(STAGES)):
            return
        label = f"{step}. {STEP_TITLES[step]}"
        nodes = self.query(f"#stage_{step}")
        if len(nodes):
            node = nodes.first()
            if step >= 2:
                icon, text = {
                    "pending": ("○", "Pending"), "attempted": ("↺", "Attempted"),
                    "running": ("●", "Running"), "verified": ("✓", "Verified"),
                    "review": ("!", "Review"), "done": ("✓", "Done"),
                }[state]
                node.update(f"{icon} {step - 1} · {text}")
                node.set_class(state == "running", "running")
                node.set_class(state == "verified", "verified")
            else:
                node.update(f"{marker}  {label}")

    def _set_message(self, value: str) -> None:
        msg = self.query_one("#message", Static)
        msg.update(value)
        msg.display = bool(value)
        self._sync_status_chrome()

    def _set_activity(self, value: str) -> None:
        activity = self.query_one("#activity", Static)
        activity.update(value)
        activity.display = bool(value)
        self._sync_status_chrome()

    @staticmethod
    def _set_tone(widget, tone: str) -> None:
        for name in ("ok", "warn", "err", "info"):
            widget.set_class(tone == name, f"tone-{name}")

    @staticmethod
    def _status_tone(value: str) -> str:
        text = value.casefold()
        if not text:
            return ""
        if any(word in text for word in ("failed", "unavailable", "mismatch", "error",
                                         "not opened", "unknown", "stopped", "missing",
                                         "different account", "changed", "blocked", "disconnected")):
            return "err"
        if any(word in text for word in ("review", "scanning", "reading", "queued",
                                         "deferred", "cancelled", "cancel", "waiting",
                                         "not yet verified", "already active", "auto-renew")):
            return "warn"
        if any(word in text for word in ("ready", "complete", "opened", "verified",
                                         "loaded", "connected", "identified")):
            return "ok"
        return ""

    def _set_settings_state(self, state: str) -> None:
        nodes = self.query("#stage_settings")
        if not len(nodes):
            return
        badge = nodes.first()
        badge.update(f"Setup · {state}")
        tone = {
            "Ready": "ok", "Completed": "ok", "Running": "info",
            "Checking": "warn", "Review": "warn", "Failed": "err",
        }.get(state, "")
        self._set_tone(badge, tone)

    def _sync_status_chrome(self) -> None:
        """Keep the Live Status badge and idle guidance synchronized with state."""
        if not self.is_mounted or not len(self.query("#status_badge")):
            return
        badge = self.query_one("#status_badge", Static)
        state_text = str(self.query_one("#state", Static).render()).strip()
        if self.busy:
            if self._scan_kind:
                label, tone = "● SCANNING", "warn"
            elif self._opening_checkout:
                label, tone = "● OPENING", "warn"
            else:
                label, tone = "● RUNNING", "info"
        elif self._diagnosing:
            label, tone = "● CHECKING", "info"
        else:
            tone = self._status_tone(state_text) or "ok"
            lower = state_text.casefold()
            if tone == "err":
                label = "✕ ISSUE"
            elif tone == "warn":
                label = "▲ REVIEW" if "review" in lower else "● NOTICE"
            elif any(w in lower for w in ("complete", "opened", "verified", "loaded", "switched", "identified")):
                label = "✓ DONE"
            elif self._connection_state and self._connection_state.state == "connected":
                label, tone = "● CONNECTED", "ok"
            else:
                label, tone = "○ STANDBY", ""
        badge.update(label)
        self._set_tone(badge, tone)
        guides = self.query("#idle_guide")
        summaries = self.query("#idle_summary")
        if len(guides):
            guide = guides.first()
            step_res = self.query_one("#step_result", Static)
            has_result = bool(str(step_res.render()).strip())
            step_res.display = has_result
            msg_text = str(self.query_one("#message", Static).render()).strip()
            idle_clean = (
                not self.busy and not self._diagnosing
                and not self.screen.has_class("compact")
                and not self.query_one("#offer_view").display
                and not self.query_one("#history").display
                and not self.query_one("#next").display
                and not self.query_one("#stop").display
                and not has_result
                and self._status_tone(state_text) != "err"
            )
            show_guide = (
                idle_clean
                and not self.screen.has_class("narrow")
                and self.size.height >= 32
                and len(msg_text) <= 160
            )
            guide.display = show_guide
            if len(summaries):
                summary = summaries.first()
                show_summary = (
                    idle_clean and not show_guide
                    and self.size.height >= 29
                    and (self.size.height >= 30 or not msg_text)
                )
                if show_summary:
                    hist_lines = [
                        line.strip() for line in str(self.query_one("#history", Static).render()).splitlines()
                        if line.strip()
                    ]
                    first_line = hist_lines[0] if hist_lines else ""
                    if first_line and not first_line.startswith("Previous run"):
                        text = f"{first_line}  ·  D Debug · R Run active tab · Q Quit"
                    else:
                        text = "Workflow: Settings → Pro → Ultra  ·  Keys: D Debug · R Run · Q Quit"
                    summary.update(text)
                summary.display = show_summary

    def _set_status(self, value: str) -> None:
        status = self.query_one("#state", Static)
        status.update(value)
        status.display = bool(value)
        self._set_tone(status, self._status_tone(value))
        self._sync_status_chrome()

    def _selected(self) -> int:
        step = int(self.query_one("#step", Select).value)
        return validate_step(step)

    def _checkout_device(self) -> str | None:
        if self.windows_mode and self._selected_account_device:
            return self._selected_account_device
        return self._offer_ready_device if self._offer_check_ready else None

    @work(thread=True, exclusive=True, group="checkout-profile")
    def _read_checkout_profile(self, step: int, sequence: bool, previous_verified: bool) -> None:
        try:
            data = json.loads(self._account_runtime_value("active-play-profile"))
        except subprocess.TimeoutExpired:
            data = {"status": "lookup_timeout"}
        except (OSError, RuntimeError, ValueError):
            data = None
        self.call_from_thread(self._checkout_profile_ready, step, sequence, previous_verified, data)

    def _checkout_profile_ready(self, step: int, sequence: bool, previous_verified: bool, data) -> None:
        self._diagnosing = False
        for control in ("#choose_account", "#quickstart", "#diagnose"):
            self.query_one(control, Button).disabled = False
        next_button = self.query_one("#next", Button)
        next_button.disabled = not next_button.display
        self._update_run_mode()
        data = data if isinstance(data, dict) else {}
        status = data.get("status")
        account = data.get("account")
        serial = data.get("serial")
        if (status == "ready"
                and isinstance(account, str) and isinstance(serial, str)
                and re.fullmatch(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", account)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,89}", serial)):
            account = account.lower()
            if self._selected_account_device and serial != self._selected_account_device:
                self._set_status("Android device changed")
                self._set_message("Reconnect the selected device before retrying this step.")
                return
            if self._selected_account and account != self._selected_account:
                self._set_status("Google Play is using a different account")
                self._set_message("Switch to the selected profile in Google Play, then retry this step.")
                return
            self._set_status("Active Play account identified")
            self._set_message("Review the account and terms before starting this step.")
            self._confirm_stage(step, sequence, previous_verified, active_profile=(account, serial))
            return
        title, guidance = self._profile_failure(status)
        self._set_status(title)
        self._set_message(guidance)
        self.push_screen(self._notice_for_status(status, title, guidance))

    @staticmethod
    def _notice_for_status(issue_code: object, title: str, instruction: str) -> SetupNotice:
        if issue_code == "device_missing":
            return ConnectionNotice(title, instruction)
        return SetupNotice(title, instruction)

    @staticmethod
    def _profile_failure(status) -> tuple[str, str]:
        return {
            "device_missing": ("Android is not connected", "Start MuMu and connect the intended device over ADB."),
            "device_ambiguous": ("Multiple Android devices are connected", "Leave the intended device connected and retry."),
            "adb_missing": ("ADB is unavailable", "Run Diagnose Android connection and check the ADB installation."),
            "adb_error": ("Could not query ADB", "Run Diagnose Android connection, then retry the selected step."),
            "adb_shell_unresponsive": (
                "Android is not responding over ADB",
                "ADB lists the device, but Android is not responding to shell commands. "
                "Restart the Android instance, wait for the home screen to load, then retry the selected step.",
            ),
            "ui_capture_failed": (
                "Could not read the Android screen",
                "Unlock Android, open Google Play and dismiss any system dialogs. Retry the selected step "
                "once Google Play is visible. If the error persists, restart the Android instance.",
            ),
            "lookup_timeout": (
                "Google Play account lookup timed out",
                "Open Google Play and wait for the home screen to load. Then retry the selected step.",
            ),
        }.get(status if isinstance(status, str) else "", (
            "Could not identify the active Play account",
            "On Android, select the intended account in Google Play, close the profile menu, then retry this step.",
        ))

    def _confirm_stage(self, step: int, sequence: bool,
                       previous_verified: bool = False, *,
                       active_profile: tuple[str, str] | None = None) -> None:
        if self.busy or self._diagnosing or self._accounts_loading:
            return
        if step not in range(len(STAGES)):
            return
        paid = step >= 2
        account = self._selected_account or self._offer_ready_account
        device = self._checkout_device()
        if paid:
            if active_profile is not None:
                account, device = active_profile
            elif not account or not device:
                self._invalidate_connection_polls()
                self._diagnosing = True
                for control in ("#choose_account", "#quickstart", "#diagnose", "#next"):
                    self.query_one(control, Button).disabled = True
                self._update_run_mode()
                self._set_status("Reading the active Google Play account...")
                self._set_message("Open the intended Play profile on Android.")
                self._read_checkout_profile(step, sequence, previous_verified)
                return
            if previous_verified and (account, device) != (self._history_account, self._run_checkout_device):
                self._set_status("Play account or device changed")
                self._set_message("Return to the account and device used in the previous step before continuing the sequence.")
                return
        # A cached identity must still match the connected device. The read-only
        # offer catalogue itself is not a checkout prerequisite.
        if paid and active_profile is None and device and self._connection_state and (
                self._connection_state.state != "connected"
                or device not in self._connection_state.devices):
            self._offer_check_ready = False
            self._set_status("Android device changed")
            self._set_message("Reconnect the intended device and retry the selected step. No checkout started.")
            return
        if step == 2:
            title = "Review the 30 GB plan and Gmail add-on?"
            message = "Check that Google Play lists both items."
        elif step == 3:
            title = "Replace the Gmail add-on with Ultra?"
            message = ("Check that Google Play keeps the 30 GB plan and replaces the Gmail add-on with Ultra. "
                       "If Google Play shows an unexpected charge due today, cancel and review the change.")
        elif step == 4:
            title = "Remove the 30 GB plan?"
            message = "Check that Google Play removes the 30 GB plan and keeps Ultra."
        else:
            self._start(step, sequence)
            return
        message += (" Confirming in Google Play can charge your payment method. Check the amount "
                    "due today, renewal price and renewal date before confirming.")
        if step >= 2 and account:
            message += f" Expected account: {mask_email(account)}. Check the checkout account."
        if previous_verified:
            message = ("Confirm the previous stage ACTUALLY changed the Google Play "
                       "subscription/renewal date. " + message)
        if step >= 2 and step == self.current_step and self._last_outcome and self._last_outcome.code not in (
                "listed", "environment_ok", "checkout_requested"):
            message = ("RETRY SAFETY: Check Google Play subscriptions, pending transactions "
                       "and payment history first. Do not repeat if a transaction is "
                       "pending or the plan already changed. This retries only the "
                       "selected step, with a fresh environment, account and offer check.\n\n"
                       + message)
        def approved(result: bool) -> None:
            if not result:
                return
            if active_profile is None and (account != (self._selected_account or self._offer_ready_account)
                                           or device != self._checkout_device()):
                self._set_message("The selected account or device changed. Choose the step again.")
                return
            if active_profile is None:
                self._start(step, sequence)
            else:
                self._start(step, sequence, active_profile=active_profile)

        self.push_screen(Approval(title, message), approved)

    def _render_offer_catalog(self) -> None:
        """Separate supported checkout rows from read-only SKU observations."""
        view = self.query_one("#offer_view", RichLog)
        view.clear()
        state = offer_list_state(self._offer_report)
        observed = parse_step1(self._offer_report, include_fixed=True) if state in ("partial", "observed") else []
        if observed:
            view.write(Text("OBSERVED OFFERS (READ-ONLY)", style="bold #38bdf8"))
        elif state == "empty":
            view.write(Text("No matching offers returned in this scan.", style="#fbbf24"))
        else:
            view.write(Text("No verified offer results are available.", style="#f87171"))
        for idx, item in enumerate(observed, 1):
            if idx > 1:
                view.write(Text("────────────────────────────────────────", style="#264059"), scroll_end=False)
            for line in offer_details(item).splitlines():
                if line.startswith("Product:"):
                    style = "bold #f1f6fb"
                elif line.startswith("Eligibility:"):
                    style = "bold #fbbf24" if "NOT VERIFIED" in line else "bold #34d399"
                elif ":" in line:
                    style = "#dbe9f6"
                else:
                    style = "#8fa8c2"
                view.write(Text(line, style=style), scroll_end=False)
        view.display = True
        self.query_one("#offers_title", Static).display = True
        self._sync_status_chrome()
        view.call_after_refresh(lambda: view.scroll_home(animate=False))

    def _pro_device(self) -> str | None:
        serial = self._checkout_device()
        connection = self._connection_state
        if not serial and connection and connection.state == "connected" and len(connection.devices) == 1:
            serial = connection.devices[0]
        return serial

    def _lock_pro_controls(self, title: str, activity: str, *, ultra: bool = False,
                           scanning: bool = False) -> tuple[int | None, tuple]:
        """Mark a Pro action busy and disable every way to start another step."""
        self.busy = True
        previous_step = self.current_step
        self.current_step = None
        self._opening_checkout = None if scanning else ("Ultra" if ultra else "Pro")
        self._invalidate_connection_polls()
        self._exit_after_step = False
        self._started_at = time.monotonic()
        self._last_activity_at = None
        controls = [self.query_one(selector) for selector in (
            "#stack_pro_step", "#stack_pro_label", "#settings_environment", "#ultra_lead", "#upgrade_existing",
            "#review_step2", "#quickstart", "#choose_account", "#diagnose",
            "#run", "#refresh_offers", "#step", "#next",
        )]
        previous = [control.disabled for control in controls]
        for control in controls:
            control.disabled = True
        self.query_one("#offers_title", Static).display = False
        self.query_one("#offer_view", RichLog).display = False
        self.query_one("#step_result", Static).update("")
        self._set_activity(activity)
        self.query_one("#active_step", Static).update(title)
        self.query_one("#live_step").display = True
        self._set_status("")
        self._sync_stop_button()
        if not ultra:
            self._set_pro_state("Scanning")
        self._set_message("")
        self._refresh_elapsed()
        self.query_one("#status_panel").scroll_home(animate=False)
        return previous_step, tuple(zip(controls, previous))

    # -- Pro offer review ---------------------------------------------------
    # The dashboard only scans and displays metadata; subscriptions use Google One.

    def _set_pro_state(self, state: str) -> None:
        badge = self.query_one("#stage_pro", Static)
        badge.update(f"Pro · {state}")
        tone = {"Ready": "ok", "Completed": "ok", "Scanning": "warn", "Review": "warn", "Failed": "err"}.get(state, "")
        self._set_tone(badge, tone)

    def _start_pro_stack_scan(self, active_profile: tuple[str, str] | None = None) -> None:
        if self.busy or self._diagnosing or self._accounts_loading:
            if active_profile is not None:
                self._set_pro_state("Ready")
                if not self.busy:
                    self._set_status("Pro · Scan deferred")
                    self._set_message("Another account or device check is running. Retry when it finishes.")
            return
        self._set_pro_state("Scanning")
        if active_profile is not None:
            account, serial = active_profile
        else:
            serial = self._pro_device()
            account = self._selected_account or self._offer_ready_account
            if not serial or not account:
                # Same as the Ultra steps: read the account currently active in
                # Google Play instead of requiring a separate offer check first.
                self._invalidate_connection_polls()
                self._diagnosing = True
                for control in self._PRO_PROFILE_LOCKS:
                    self.query_one(control).disabled = True
                self._set_status("Pro · Reading the active Google Play account...")
                self._set_message("Closing Google One / Google Pay if open. Keep the intended Play profile ready.")
                self._read_pro_stack_profile()
                return
        previous_step, controls = self._lock_pro_controls(
            "Scan Pro trials", "Reading zero-price Pro offers. No checkout is opened…", scanning=True)
        self._begin_scan("Pro")
        self.run_pro_stack(serial, account, None, previous_step, controls)

    _PRO_PROFILE_LOCKS = ("#choose_account", "#quickstart", "#diagnose", "#next",
                          "#stack_pro_step", "#stack_pro_label")

    @work(thread=True, exclusive=True, group="pro-stack-profile")
    def _read_pro_stack_profile(self) -> None:
        try:
            # Google One / Google Pay are closed first if they are open.
            data = json.loads(self._account_runtime_value("active-play-profile", close_apps=True))
        except subprocess.TimeoutExpired:
            data = {"status": "lookup_timeout"}
        except (OSError, RuntimeError, ValueError):
            data = None
        self.call_from_thread(self._pro_stack_profile_ready, data)

    def _pro_stack_profile_ready(self, data) -> None:
        self._diagnosing = False
        for control in self._PRO_PROFILE_LOCKS:
            self.query_one(control).disabled = False
        next_button = self.query_one("#next", Button)
        next_button.disabled = not next_button.display
        self._update_run_mode()
        data = data if isinstance(data, dict) else {}
        status, account, serial = data.get("status"), data.get("account"), data.get("serial")
        if (status == "ready" and isinstance(account, str) and isinstance(serial, str)
                and re.fullmatch(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", account)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,89}", serial)):
            account = account.lower()
            if self._selected_account_device and serial != self._selected_account_device:
                self._set_pro_state("Failed")
                self._set_status("Android device changed")
                self._set_message("Reconnect the selected device before scanning. No checkout started.")
                return
            if self._selected_account and account != self._selected_account:
                self._set_pro_state("Failed")
                self._set_status("Google Play is using a different account")
                self._set_message("Switch to the selected profile in Google Play, then retry. No checkout started.")
                return
            self._start_pro_stack_scan(active_profile=(account, serial))
            return
        issue = status if isinstance(status, str) else ""
        title, guidance = self._profile_failure(issue)
        self._set_pro_state("Failed")
        self._set_status(title)
        self._set_message(guidance)
        self.push_screen(self._notice_for_status(issue, title, guidance))

    _PRO_PRELAUNCH_ISSUES = frozenset({
        "adb_missing", "checkout_device_mismatch", "device_missing",
        "device_mismatch", "device_ambiguous", "app_missing",
        "account_unavailable", "account_mismatch", "account_unverified",
        "billing_installer_mismatch", "wrong_account", "ui_capture_failed",
        "app_not_started", "play_store_not_started",
    })

    @classmethod
    def _pro_checkout_not_opened(cls, output: str) -> bool:
        lines = output.splitlines()
        if (output == "START_FAILED" or PRO_STACK_CHANGED_MARKER in lines
                or PRO_STACK_NOT_OPENED_MARKER in lines):
            return True
        issue = cli_issue_outcome(lines, 1)
        return issue is not None and issue.code in cls._PRO_PRELAUNCH_ISSUES

    def _run_pro_stack_process(self, serial: str, account: str, approved: list[str] | None = None) -> tuple[bool, str]:
        command = [sys.executable, str(self.repo.resolve() / "pro_trial_stack.py"),
                   "--serial", serial, "--account", account]
        command += ["--launch", "--approved", ",".join(approved)] if approved else ["--scan"]
        scanning = not approved
        try:
            result = run_child(
                command, timeout=240, cancellable=scanning,
                on_start=self._register_scan_child if scanning else None,
                cwd=self.repo, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
        except subprocess.TimeoutExpired:
            return False, "TIMEOUT"
        except OSError as error:
            try:
                self.call_from_thread(self._record_internal_diagnostic, safe_launch_diagnostic(error))
            except RuntimeError:
                pass
            return False, "START_FAILED"
        stdout = result.stdout or ""
        stderr = getattr(result, "stderr", "") or ""
        if stdout or stderr:
            try:
                self.call_from_thread(self._record_ultra_output, stdout, stderr, serial)
            except RuntimeError:
                pass
        output = stdout.strip()
        if result.returncode != 0 and not output and stderr.strip():
            output = "\n".join(
                line for line in stderr.splitlines()
                if line.strip().startswith(("EPLUS_ISSUE:", "[X] "))
            )
        return result.returncode == 0, output

    @work(thread=True, exclusive=True, group="pro-trial-stack")
    def run_pro_stack(self, serial: str, account: str, approved: list[str] | None,
                      previous_step: int | None, controls: tuple) -> None:
        ok, output = self._run_pro_stack_process(serial, account, approved)
        handler = self.pro_stack_launched if approved else self.pro_stack_scanned
        self.app.call_from_thread(handler, ok, output, serial, account, previous_step, controls)

    def _pro_stack_failure(self, output: str, *, launching: bool = False) -> str:
        if output == "TIMEOUT":
            return ("Pro trial stacking timed out. "
                    + ("The checkout result is UNKNOWN: check Android and Google Play before retrying."
                       if launching else "Check Google One and retry. No checkout was started."))
        if output == "START_FAILED":
            return "Could not start Pro trial stacking. Check the toolkit environment. No checkout started."
        lines = output.splitlines()
        if PRO_STACK_CHANGED_MARKER in lines:
            return ("The observed offers changed since you reviewed them. No checkout was opened. "
                    "Scan again and review the new list.")
        issue = cli_issue_outcome(lines, 1)
        if issue:
            return f"{issue.title}. {issue.instruction}"
        detail = next((line for line in reversed(lines) if line.startswith("[X] ")), "")
        text = detail[4:] if detail else "Check Google One, ADB and Frida."
        return (f"Pro trial stacking stopped: {text} "
                + ("Check Google Play before retrying." if launching else "No checkout started."))

    def _end_pro_action(self, previous_step: int | None, controls: tuple) -> bool:
        """Release the Pro lock. Returns False when the toolkit is exiting."""
        self._refresh_elapsed()
        self.current_step = previous_step
        self._opening_checkout = None
        if self._exit_after_step:
            self.busy = False
            self._sync_stop_button()
            self.exit()
            return False
        for control, disabled in controls:
            control.disabled = disabled
        self.busy = False
        self._sync_stop_button()
        self._set_activity("")
        self.query_one("#live_step").display = False
        self._sync_status_chrome()
        return True

    def pro_stack_scanned(self, ok: bool, output: str, serial: str, account: str,
                          previous_step: int | None, controls: tuple) -> None:
        trials = parse_pro_stack_scan(output) if ok else None
        stopped = self._finish_scan()
        if not self._end_pro_action(previous_step, controls):
            return
        if stopped:
            self._scan_stopped("Pro")
            return
        if trials is None:
            self._set_pro_state("Failed")
            self._set_status("Pro · Scan failed")
            self._set_message(escape(self._pro_stack_failure(output)))
            issue = cli_issue_outcome(output.splitlines(), 1)
            if issue and issue.code in ("billing_installer_mismatch", "device_missing"):
                self.push_screen(self._notice_for_status(issue.code, issue.title, issue.instruction))
            return
        if not trials:
            self._set_pro_state("Completed")
            self._set_status("Pro · No offers observed")
            self._set_message("No zero-price first phases were observed. Eligibility remains unknown.")
            return
        self._set_pro_state("Review")
        summary = f"Pro · {len(trials)} offer(s) observed"
        partial = pro_scan_is_partial(output)
        if partial:
            summary += " · Some products could not be fetched"
        self._set_status(summary)
        self._set_message("Review the offers. Continue requests an Android checkout; the result is not guaranteed.")
        expired_map = {**CATALOG.expired_skus, **self._remote_feed.expired_skus}
        enriched_trials = enrich_pro_trials_with_history(
            trials, read_pro_history(self.repo, account), expired_skus=expired_map,
        )

        def finished(products: list[str] | None) -> None:
            self._pro_review_finished(products, serial, account, enriched_trials)

        self.push_screen(
            ProOfferReview(enriched_trials, partial=partial, repo=self.repo, account=account),
            finished,
        )

    @staticmethod
    def _selected_trial_items(trials: list[dict], approved: list[str]) -> list[dict]:
        selected: list[dict] = []
        for spec in approved:
            if ":" in spec:
                req_product, req_offer = spec.split(":", 1)
            else:
                req_product, req_offer = spec, None
            match = next(
                (item for item in trials
                 if item["product"] == req_product and (req_offer is None or item.get("offer") == req_offer)),
                None,
            )
            if match is not None:
                selected.append(match)
        return selected

    def _pro_review_finished(self, products: list[str] | None, serial: str, account: str,
                             reviewed_trials: list[dict] | None = None) -> None:
        if not products or self._exit_after_step:
            self._pending_pro_launch_items = []
            if not self.busy:
                self._set_pro_state("Ready")
                self._set_status("Pro · Review cancelled")
                self._set_message("No checkout opened. Confirm eligibility in Google One.")
            return
        self._pending_pro_launch_items = self._selected_trial_items(reviewed_trials or [], products)
        previous_step, controls = self._lock_pro_controls(
            "Launch Pro checkout", "Opening Google Play checkout (cannot stop mid-launch; Q Quit waits).")
        self.run_pro_stack(serial, account, products, previous_step, controls)

    def pro_stack_launched(self, ok: bool, output: str, serial: str, account: str,
                           previous_step: int | None, controls: tuple) -> None:
        launched = ok and PRO_STACK_LAUNCHED_MARKER in output.splitlines()
        pending_items = list(self._pending_pro_launch_items)
        self._pending_pro_launch_items = []
        if not self._end_pro_action(previous_step, controls):
            return
        if launched:
            if pending_items:
                record_pro_history(self.repo, account, pending_items)
            self._set_pro_state("Completed")
            self._set_status("Pro · Checkout opened on Android")
            self._set_message("A Google Play checkout is open on Android. Nothing is confirmed yet. "
                              "Review the items, amount due today and renewal dates, then tap Subscribe "
                              "yourself. Verify the result in Google Play subscriptions.")
        else:
            self._set_pro_state("Failed")
            refused = self._pro_checkout_not_opened(output)
            self._set_status("Pro · Checkout was not opened" if refused else "Pro · Checkout outcome unknown")
            self._set_message(escape(self._pro_stack_failure(output, launching=not refused)))

    def _set_ultra_state(self, state: str) -> None:
        badge = self.query_one("#stage_ultra_direct", Static)
        badge.update(f"Ultra · {state}")
        tone = {"Ready": "ok", "Completed": "ok", "Scanning": "warn", "Review": "warn", "Failed": "err"}.get(state, "")
        self._set_tone(badge, tone)

    # -- Stoppable read-only scans (Ultra and Pro) ---------------------------
    # Only scans that cannot open checkout get a Stop button. Opening checkout
    # is never interrupted because its remote outcome would be unknown.

    @staticmethod
    def _kill_process_tree(child) -> None:
        """Terminate a read-only child and its descendants (never a checkout)."""
        kill_process_tree(child)

    def _begin_scan(self, kind: str) -> None:
        self._scan_kind, self._scan_cancel = kind, False
        stop = self.query_one("#stop", Button)
        stop.label, stop.disabled = "Stop scan", False
        self._sync_stop_button()

    def _finish_scan(self) -> bool:
        """Clear the scan state; True when the user stopped the scan."""
        stopped = self._scan_kind is not None and self._scan_cancel
        self._scan_kind, self._scan_cancel = None, False
        return stopped

    def _register_scan_child(self, child) -> None:
        """Called from the worker thread when the scan process starts or ends."""
        self._scan_child = child
        if child is not None and self._scan_cancel:
            self._kill_process_tree(child)

    def _cancel_scan(self) -> None:
        if not self.busy or self._scan_kind is None or self._scan_cancel:
            return
        self._scan_cancel = True
        stop = self.query_one("#stop", Button)
        stop.label, stop.disabled = "Stopping scan...", True
        self._sync_stop_button()
        self._set_status(f"Stopping {self._scan_kind} scan...")
        self._set_message("Stopping the read-only scan. No checkout was opened.")
        self.terminate_scan(self._scan_child)

    @work(thread=True, exclusive=True, group="scan-cancel")
    def terminate_scan(self, child) -> None:
        if child is None:
            return  # Not started yet; the worker stops it as soon as it starts.
        try:
            self._kill_process_tree(child)
        except (OSError, subprocess.TimeoutExpired) as error:
            self.call_from_thread(self._set_message, f"Cannot stop the scan: {error}. Open Debug.")

    def _scan_stopped(self, kind: str) -> None:
        (self._set_ultra_state if kind == "Ultra" else self._set_pro_state)("Ready")
        self._set_status(f"{kind} · Scan stopped")
        self._set_message("Scan stopped. No checkout was opened.")

    def _record_ultra_output(self, stdout: str, stderr: str, serial: str | None) -> None:
        """Record sanitized Ultra runner lines in the technical Debug log."""
        for raw in (stdout or "").splitlines() + (stderr or "").splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith(("EPLUS_ULTRA_SCAN:", UPGRADE_SCAN)):
                visible = "Ultra scan completed."
            elif line.startswith(PRO_STACK_SCAN_MARKER):
                visible = "Pro scan completed."
            elif line in ("EPLUS_ULTRA_LAUNCHED", UPGRADE_LAUNCHED):
                visible = "Ultra checkout launch requested on Android."
            elif line == PRO_STACK_LAUNCHED_MARKER:
                visible = "Pro checkout launch requested on Android."
            elif line in ("EPLUS_ULTRA_CHANGED", UPGRADE_CHANGED):
                visible = "Ultra offers or subscription changed since review."
            elif line == PRO_STACK_CHANGED_MARKER:
                visible = "Pro offers changed since review."
            elif line == PRO_STACK_NOT_OPENED_MARKER:
                visible = "Pro checkout was not opened."
            else:
                visible = redact_diagnostic(readable_issue_line(line), serial, source=raw)
            self._record_internal_diagnostic(visible)

    def _resolve_active_play_profile(self, *, scan_owner: bool = True) -> tuple[str | None, str | None, str | None]:
        """Look up and validate the active Google Play account and Android serial."""
        try:
            raw_profile = self._account_runtime_value(
                "active-play-profile", self._selected_account_device or "",
                close_apps=True, scan_owner=scan_owner,
            )
        except subprocess.TimeoutExpired:
            if not self._scan_cancel:
                self.call_from_thread(self._record_internal_diagnostic,
                                      "Active Google Play account lookup timed out.")
                return None, None, "lookup_timeout"
            raise RuntimeError("profile lookup timeout")
        except (OSError, RuntimeError, ValueError):
            if not self._scan_cancel:
                self.call_from_thread(self._record_internal_diagnostic,
                                      "Active Google Play account lookup failed.")
                return None, None, "runtime_lookup_failed"
            raise RuntimeError("profile lookup failed")
        if self._scan_cancel:
            raise RuntimeError("scan stopped")
        try:
            profile = json.loads(raw_profile)
        except ValueError:
            profile = {}
        if not isinstance(profile, dict):
            profile = {}
        status = profile.get("status")
        if status != "ready":
            issue = status if isinstance(status, str) and status else "account_unverified"
            self.call_from_thread(self._record_internal_diagnostic,
                                  f"Active Play profile check returned: {issue}")
            return None, None, issue
        serial, account = profile.get("serial"), profile.get("account")
        if (not isinstance(serial, str) or not isinstance(account, str)
                or not re.fullmatch(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", account)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,89}", serial)):
            return None, None, "account_unverified"
        account = account.lower()
        if self._selected_account_device and serial != self._selected_account_device:
            return None, None, "device_mismatch"
        if self._selected_account and account != self._selected_account.lower():
            return None, None, "account_mismatch"
        return serial, account, None

    def _handle_ultra_profile_issue(self, profile_issue: str) -> None:
        self._set_ultra_state("Failed")
        if profile_issue == "device_mismatch":
            title = "Android device changed"
            guidance = "Reconnect the selected device before retrying this step. No checkout started."
        elif profile_issue == "account_mismatch":
            title = "Google Play is using a different account"
            guidance = "Switch to the selected profile in Google Play, then retry this step. No checkout started."
        elif profile_issue == "runtime_lookup_failed":
            title = "Android device inspection failed"
            guidance = "Check ADB, the selected emulator and the local Debug log. No checkout started."
        else:
            title, guidance = self._profile_failure(profile_issue)
        self._set_status(title)
        self._set_message(guidance)
        self.push_screen(self._notice_for_status(profile_issue, title, guidance))

    @staticmethod
    def _ultra_failure(output: str, *, launching: bool = False) -> tuple[str, str, tuple[str, str] | None]:
        """Map Ultra runner failures to safe status, message and optional SetupNotice."""
        if output == "TIMEOUT":
            if launching:
                return ("Ultra · Checkout outcome unknown",
                        "Timed out; check Google Play before retrying.", None)
            return ("Ultra · Scan timed out", "Scan timed out. No checkout opened.", None)
        if output == "START_FAILED":
            msg = ("Could not start Ultra checkout. Check the toolkit environment."
                   + (" Check Google Play before retrying." if launching else " No checkout opened."))
            return ("Ultra · Could not start", msg, None)
        lines = output.splitlines()
        issue = cli_issue_outcome(lines, 2 if launching else 1)
        if issue:
            if launching:
                return ("Ultra · Checkout not confirmed", f"{issue.title}. {issue.instruction}", None)
            message = issue.instruction if "No checkout" in issue.instruction else f"{issue.instruction} No checkout opened."
            return (f"Ultra · {issue.title}", message, (issue.title, issue.instruction))
        detail = next((line[4:].strip() for line in reversed(lines) if line.startswith("[X] ")), "")
        if detail:
            safe_detail = escape(redact_diagnostic(detail, source=detail))
            if launching:
                return ("Ultra · Checkout not confirmed",
                        f"{safe_detail} Check Google Play before retrying; checkout outcome is unknown.", None)
            return ("Ultra · Could not verify offers",
                    f"{safe_detail} No checkout opened. Open Debug for details.", None)
        if launching:
            return ("Ultra · Checkout not confirmed",
                    "Check Google Play before retrying; checkout outcome is unknown.", None)
        return ("Ultra · No verified offer",
                "No checkout opened. Check account, device and availability in Google One.", None)

    def _execute_ultra_command(self, script_name: str, extra_args: list[str], *,
                               scanning: bool, timeout_label: str,
                               serial: str | None = None, account: str | None = None) -> tuple[bool, str, str | None, str | None, str | None]:
        """Resolve active Play profile (when scanning) and run an Ultra subprocess."""
        ok, output, profile_issue = False, "", None
        try:
            if scanning:
                serial, account, profile_issue = self._resolve_active_play_profile(scan_owner=True)
                if profile_issue is not None:
                    return False, "", serial, account, profile_issue
            self._last_activity_at = time.monotonic()
            command = [sys.executable, str(self.repo / script_name), "--serial", serial, "--account", account, *extra_args]
            try:
                result = run_child(command, timeout=240, cancellable=scanning,
                                   on_start=self._register_scan_child if scanning else None,
                                   cwd=self.repo, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
            except OSError as error:
                output = "START_FAILED"
                self.call_from_thread(self._record_internal_diagnostic, safe_launch_diagnostic(error))
            else:
                stdout = result.stdout or ""
                stderr = result.stderr or ""
                if stdout or stderr:
                    self.call_from_thread(self._record_ultra_output, stdout, stderr, serial)
                ok, output = result.returncode == 0, stdout
                if not ok and not output.strip() and stderr.strip():
                    output = "\n".join(
                        line for line in stderr.splitlines()
                        if line.strip().startswith(("EPLUS_ISSUE:", "[X] "))
                    )
        except subprocess.TimeoutExpired:
            output = "TIMEOUT"
            self.call_from_thread(self._record_internal_diagnostic, f"{timeout_label} timed out.")
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
            pass
        return ok, output, serial, account, profile_issue

    def _start_pro_to_ultra_scan(self) -> None:
        if self.busy or self._diagnosing or self._accounts_loading:
            return
        self._set_ultra_state("Scanning")
        previous, controls = self._lock_pro_controls(
            "Scan Pro -> Ultra upgrade",
            "Checking active Play account, existing Pro subscriptions and Ultra quotes. No checkout opened.",
            ultra=True, scanning=True,
        )
        self._begin_scan("Ultra")
        self.run_ultra_upgrade(None, None, ULTRA, None, None, previous, controls)

    @work(thread=True, exclusive=True, group="ultra-pro-upgrade")
    def run_ultra_upgrade(self, serial, account, product, source_product, approved, previous, controls,
                          replacement_mode: int = CHARGE_FULL_PRICE) -> None:
        scanning = approved is None
        args = (
            [
                "--product", product,
                "--source-product", source_product,
                "--replacement-mode", str(replacement_mode),
                "--approve", approved,
            ]
            if not scanning else ["--scan"]
        )
        ok, output, serial, account, profile_issue = self._execute_ultra_command(
            "ultra_upgrade.py", args, scanning=scanning, timeout_label="Ultra upgrade process",
            serial=serial, account=account,
        )
        self.call_from_thread(
            self.ultra_upgrade_finished, ok, output, serial, account, product,
            source_product, approved, previous, controls, profile_issue=profile_issue,
        )

    def ultra_upgrade_finished(self, ok, output, serial, account, preferred_product,
                               source_product, approved, previous, controls,
                               *, profile_issue: str | None = None) -> None:
        stopped = self._finish_scan() if approved is None else False
        if not self._end_pro_action(previous, controls):
            return
        if stopped:
            self._scan_stopped("Ultra")
            return
        if approved:
            if ok and UPGRADE_LAUNCHED in output.splitlines():
                self._set_ultra_state("Completed")
                self._set_status("Ultra · Upgrade checkout opened")
                self._set_message(escape(UPGRADE_AFTER_LAUNCH))
            elif UPGRADE_CHANGED in output.splitlines():
                self._set_ultra_state("Failed")
                self._set_status("Ultra · Subscription or price changed")
                self._set_message("No checkout opened. Scan again and review the updated subscription and Ultra price.")
            else:
                self._set_ultra_state("Failed")
                status, message, _ = self._ultra_failure(output, launching=True)
                self._set_status(status)
                self._set_message(message)
            return
        if profile_issue is not None:
            self._handle_ultra_profile_issue(profile_issue)
            return
        scan_data = parse_upgrade_scan(output) if ok else None
        if scan_data is None:
            self._set_ultra_state("Failed")
            status, message, notice = self._ultra_failure(output, launching=False)
            self._set_status(status)
            self._set_message(message)
            if notice is not None:
                issue = cli_issue_outcome(output.splitlines(), 1)
                self.push_screen(self._notice_for_status(issue.code if issue else "", *notice))
            return

        sources = scan_data["sources"]
        eligible = [row for row in sources if row["eligible"]]
        ultra_offers = scan_data["ultra_offers"]
        quotes_note = ""
        if ultra_offers:
            formatted = ", ".join(
                f"Ultra {row['label']}: {row['phases'][0]['formatted']}/mo"
                for row in ultra_offers
            )
            quotes_note = f"\n\nObserved Ultra quotes: {formatted}."
        if not eligible:
            self._set_ultra_state("Failed")
            if any(row["reason"] == "already_ultra" for row in sources):
                title = "Ultra subscription is already active"
                guidance = "This Google Play account already has an active Ultra subscription." + quotes_note
            elif any(row["reason"] == "auto_renew_off" for row in sources):
                title = "Auto-renew is turned off"
                guidance = ("Google Play cannot prorate-upgrade a Pro subscription when auto-renew is off. "
                            "Check Google Play subscriptions before retrying.") + quotes_note
            else:
                title = "No active Pro subscription found"
                guidance = ("No active auto-renewing Google One Pro subscription was returned by Google Play "
                            "for this account.") + quotes_note
            self._set_status(f"Ultra · {title}")
            self._set_message(guidance.replace("\n\n", " "))
            self.push_screen(SetupNotice(title, guidance))
            return
        if not ultra_offers:
            self._set_ultra_state("Failed")
            title = "No paid monthly Ultra offer"
            guidance = "Google Play did not return a paid monthly Ultra 20 TB or 30 TB offer on this account."
            self._set_status(f"Ultra · {title}")
            self._set_message(guidance)
            self.push_screen(SetupNotice(title, guidance))
            return

        self._set_ultra_state("Review")
        self._set_status("Ultra · Review Pro -> Ultra upgrade")
        self._set_message("Review your active Pro subscription and Ultra price. Continue opens checkout without tapping Subscribe.")

        def confirmed(selection: tuple[str, str, str, int] | None) -> None:
            if not selection or self.busy or self._exit_after_step:
                self._set_ultra_state("Ready")
                self._set_status("Ultra · Upgrade cancelled")
                self._set_message("Review cancelled. No checkout opened.")
                return
            chosen_source, chosen_target, digest, mode = selection
            step, locks = self._lock_pro_controls(
                "Open Ultra upgrade",
                "Opening Android upgrade checkout (cannot stop mid-launch; Q Quit waits).",
                ultra=True,
            )
            self.run_ultra_upgrade(
                serial, account, chosen_target, chosen_source, digest, step, locks,
                replacement_mode=mode,
            )

        self.push_screen(
            ProToUltraReview(scan_data, mask_email(account), preferred_product=preferred_product),
            confirmed,
        )

    @on(Button.Pressed, "#quickstart")
    def quickstart_pressed(self) -> None:
        self._confirm_stage(1, False)

    @on(Button.Pressed, "#review_step2")
    def review_step_two_pressed(self) -> None:
        if self.windows_mode:
            self._confirm_stage(2, False)

    @on(Button.Pressed, "#refresh_offers")
    def refresh_offers_pressed(self) -> None:
        self._confirm_stage(1, False)

    @on(Button.Pressed, "#run")
    def selected_pressed(self) -> None:
        if self.busy or self._diagnosing or self._accounts_loading:
            return
        if self.query_one("#pro_group").display:
            self._start_pro_stack_scan()
        else:
            self._confirm_stage(self._selected(), self.start_sequence)

    @on(Button.Pressed, "#sequence")
    def sequence_pressed(self) -> None:
        step = self._selected()
        if step < 2:
            self._set_message("Choose an Ultra step to start the subscription sequence.")
            return
        self._confirm_stage(step, True)

    @on(Button.Pressed, "#next")
    def next_pressed(self) -> None:
        if self.busy or self._diagnosing or not self.sequence or self.current_step is None:
            return
        if self._last_outcome is None or not self._last_outcome.can_review:
            return
        next_step = self.current_step + 1
        # Unknown observed offers can never be launched automatically.
        if next_step > 4:
            return
        self._save_history(self._history_account, self.current_step, "user_verified")
        self._verified_sequence_steps.add(self.current_step)
        self._set_workflow(self.current_step, "verified")
        self._confirm_stage(next_step, True, previous_verified=True)

    def _show_history(self, account: str, *, preserve_sequence: bool = False) -> None:
        if not preserve_sequence:
            self._verified_sequence_steps.clear()
        self._render_history(read_history(self.repo, account),
                             f"Recent history · {mask_email(account)}")

    def _render_history(self, entries: list, title: str) -> None:
        labels = {
            "started": "Started; outcome unverified",
            "checkout_requested": "Checkout submitted; verify in Google Play",
            "user_verified": "User verified in Google Play",
            "listed": "Offers loaded",
            "account_unverified": "Account could not be verified",
            "wrong_account": "Account mismatch",
        }
        lines = [title, "↺ = previously attempted; verify current device and account."]
        if not self.busy:
            for stage in STAGES:
                self._set_workflow(stage.number, "pending")
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                step = entry.get("step")
                if type(step) is int and 0 <= step < len(STAGES):
                    if step >= 2:
                        self._set_workflow(step, "verified" if step in self._verified_sequence_steps else "attempted")
                    else:
                        self.query_one(f"#stage_{step}", Static).update(f"↺  {step}. {STEP_TITLES[step]}")
        completed_steps = set()
        for entry in reversed(entries):
            if isinstance(entry, dict) and isinstance(entry.get("step"), int):
                step = entry["step"]
                if entry.get("status") == "started":
                    if step in completed_steps:
                        completed_steps.discard(step)
                        continue
                else:
                    completed_steps.add(step)
                fallback = "Stopped" if step <= 1 else "Stopped; review Google Play before retrying"
                status = labels.get(entry.get("status"), fallback)
                lines.append(f"Step {step} · {status} · {entry.get('at', '')}")
                if len(lines) >= 8:
                    break
        if not entries:
            lines.append("No saved runs.")
        self.query_one("#history", Static).update("\n".join(lines))

    def _save_history(self, account: str | None, step: int, status: str) -> None:
        try:
            record_history(self.repo, account or "", step, status)
            if account:
                self._show_history(account, preserve_sequence=account == self._history_account)
            else:
                self._render_history(read_history(self.repo, ""),
                                     "Recent history · account not verified")
        except OSError:
            self.notify("Could not save local step history.", severity="warning")

    @on(Button.Pressed, "#stop")
    @on(Button.Pressed, "#ultra_stop")
    @on(Button.Pressed, "#ultra_scan_stop")
    @on(Button.Pressed, "#pro_scan_stop")
    def stop_pressed(self) -> None:
        if not self.busy:
            return
        if self._scan_kind is not None:
            self._cancel_scan()
        elif self.current_step in (0, 1):
            self._cancel_readonly()
        else:
            self._queue_checkout_stop()

    def _sync_stop_button(self) -> None:
        stop = self.query_one("#stop", Button)
        ultra = self.query_one("#ultra_stop", Button)
        ultra_scan = self.query_one("#ultra_scan_stop", Button)
        ultra_upgrade = self.query_one("#upgrade_existing", Button)
        pro_scan = self.query_one("#pro_scan_stop", Button)
        pro_step = self.query_one("#stack_pro_step", Button)
        active = self.busy and self.current_step is not None and self.current_step >= 2
        ultra_scan_active = self.busy and self._scan_kind == "Ultra"
        pro_scan_active = self.busy and self._scan_kind == "Pro"
        opening = self.busy and self.current_step is None and self._scan_kind is None
        opening_ultra = opening and self._opening_checkout == "Ultra"
        opening_pro = opening and self._opening_checkout == "Pro"
        ultra.display = active
        ultra.disabled = stop.disabled
        ultra.label = stop.label
        stop_label = "Stopping..." if self._scan_cancel else "Stop scan"
        for scan_button, start_button, scan_active, is_opening, idle_label in (
            (ultra_scan, ultra_upgrade, ultra_scan_active, opening_ultra, "Upgrade existing Pro"),
            (pro_scan, pro_step, pro_scan_active, opening_pro, "Run this step"),
        ):
            scan_button.display = scan_active
            scan_button.disabled = stop.disabled
            scan_button.label = stop_label
            start_button.display = not scan_active
            start_button.label = "Opening..." if is_opening else idle_label
        self.query_one("#footer_run", Button).display = not self.busy
        self.query_one("#run", Button).display = not active
        self.query_one("#run_row").set_class(active, "stopping")
        self.screen.set_class(active, "ultra-running")
        welcome_open = self.query_one("#welcome_panel").display
        pro_open = self.query_one("#pro_group").display
        ultra_visible = active and welcome_open and self.advanced_visible
        ultra_scan_visible = ultra_scan_active and welcome_open and not self.advanced_visible
        pro_scan_visible = pro_scan_active and pro_open
        stop.display = self.busy and (
            (self.current_step is not None and not ultra_visible)
            or (self._scan_kind is not None and not ultra_scan_visible and not pro_scan_visible)
        )
        if self.is_mounted:
            focused = self.focused
            for scan_button, start_button, scan_active, scan_visible, tab_ready in (
                (ultra_scan, ultra_upgrade, ultra_scan_active, ultra_scan_visible, welcome_open and not self.advanced_visible),
                (pro_scan, pro_step, pro_scan_active, pro_scan_visible, pro_open),
            ):
                if scan_visible and focused is start_button:
                    scan_button.focus()
                    break
                if not scan_active and focused is scan_button and tab_ready and not start_button.disabled:
                    start_button.focus()
                    break

    def _queue_checkout_stop(self) -> None:
        self._stop_after_step = True
        action = "Exit" if self._exit_after_step else "Stop"
        button = self.query_one("#stop", Button)
        button.label = f"{action} queued · waiting for checkout"
        button.disabled = True
        self._sync_stop_button()
        self._set_activity(f"{action} queued. Review the current checkout in Google Play.")
        self._set_message("Finish or review the current checkout on Android. No later step will run.")
        if self._manual_reply == "y\n":
            self._reply_to_child("n\n")

    def _cancel_readonly(self) -> None:
        if not self.busy or self.current_step not in (0, 1) or self._cancel_requested:
            return
        self._cancel_requested = True
        self._stop_after_step = True
        self._set_status("Stopping read-only check...")
        self._set_message("Stopping the local check; no checkout was started.")
        self.query_one("#stop", Button).disabled = True
        self.terminate_readonly_child()

    @work(thread=True, exclusive=True, group="read-only-cancel")
    def terminate_readonly_child(self) -> None:
        child = self._child
        if child is None or child.poll() is not None:
            return
        try:
            if os.name == "nt":
                result = subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"],
                                        capture_output=True, text=True, timeout=8, check=False)
                if result.returncode != 0 and child.poll() is None:
                    raise OSError("taskkill failed")
            else:
                os.killpg(child.pid, signal.SIGTERM)
        except (OSError, subprocess.TimeoutExpired) as error:
            self.call_from_thread(self._set_message,
                                  f"Cannot stop the check: {error}. Open Debug.")

    @on(Button.Pressed, "#exit")
    def exit_pressed(self) -> None:
        self.action_quit_safely()

    @on(Button.Pressed, "#manual")
    def manual_pressed(self) -> None:
        if self.busy and self._manual_reply is not None:
            self._reply_to_child(self._manual_reply)

    def _reply_to_child(self, reply: str) -> None:
        child = self._child
        if child and child.stdin:
            try:
                child.stdin.write(reply)
                child.stdin.flush()
                self._manual_reply = None
                self.query_one("#manual", Button).disabled = True
                self.query_one("#manual", Button).display = False
            except (OSError, ValueError):
                self._set_message("Could not continue the Android prompt. See Debug.")

    def _sync_debug_title(self) -> None:
        if not self.is_running or not self.screen_stack:
            return
        logs = self.query("#debug_log")
        buttons = self.query("#debug")
        if logs:
            logs.first().border_title = "Technical log" if self._last_output else "Technical log (no output yet)"
        if buttons:
            buttons.first().set_class(self.debug_visible, "active")

    @on(Button.Pressed, "#debug")
    def debug_pressed(self) -> None:
        self.action_toggle_debug()

    def action_toggle_debug(self) -> None:
        self.debug_visible = not self.debug_visible
        log = self.query_one("#debug_log", RichLog)
        log.display = self.debug_visible
        self._sync_debug_title()
        if self.debug_visible:
            # Rebuild from the bounded current-run buffer: lines received while
            # details were hidden must not disappear or be duplicated.
            log.clear()
            last_index = len(self._last_output) - 1
            for index, line in enumerate(self._last_output):
                log.write(line, scroll_end=index == last_index)
            self.query_one("#results").scroll_home(animate=False)
            # Follow on the log's own refresh, not the parent screen's:
            # its first visible resize can render previously deferred lines.
            log.refresh(layout=True)
            log.call_after_refresh(
                lambda: log.scroll_end(animate=False, immediate=True, x_axis=False)
                if self.debug_visible else None
            )

    @on(Button.Pressed, "#footer_run")
    def action_run_selected(self) -> None:
        if self.query_one("#settings_group").display:
            self.quickstart_pressed()
        elif self.query_one("#welcome_panel").display and not self.advanced_visible:
            self._start_pro_to_ultra_scan()
        else:
            self.selected_pressed()

    def action_quit_safely(self) -> None:
        if not self.busy:
            self.exit()
            return
        self._exit_after_step = True
        if self._scan_kind is not None:
            self._cancel_scan()
            self._set_message("Stopping the scan; toolkit will exit when it stops.")
            return
        if self.current_step is None:
            self._set_message("Waiting for the current offer check to finish before exiting.")
            return
        if self.current_step in (0, 1):
            self._cancel_readonly()
            self._set_message("Stopping read-only check; toolkit will exit when it stops.")
        else:
            self._queue_checkout_stop()
            self.query_one("#exit", Button).disabled = True

    def _start(self, step: int, sequence: bool, *, active_profile: tuple[str, str] | None = None) -> None:
        if step not in range(len(STAGES)) or self.busy or self._diagnosing:
            return
        paid = step >= 2
        account = self._selected_account or self._offer_ready_account
        target_device = self._checkout_device()
        if paid and active_profile is not None:
            account, target_device = active_profile
        if paid and (not account or not target_device):
            self._set_status("Choose the Play account")
            self._set_message("Use Choose account to select the intended account on the connected device.")
            return
        if paid and active_profile is None and not self.windows_mode and (
                not self._connection_state
                or self._connection_state.state != "connected"
                or target_device not in self._connection_state.devices):
            self._offer_check_ready = False
            self._set_status("Android device changed")
            self._set_message("Reconnect the intended device and retry the selected step. No checkout started.")
            return
        self._invalidate_connection_polls()
        if (not sequence or self.current_step != step - 1
                or self.current_step not in self._verified_sequence_steps
                or (account, target_device) != (self._history_account, self._run_checkout_device)):
            self._verified_sequence_steps.clear()
        self._history_account = account
        self._run_checkout_device = target_device if step >= 2 else None
        self._save_history(self._history_account, step, "started")
        self._checked_device = None
        if step <= 1:
            self._offer_report = None
            self._environment_checked = False
            self._set_workflow(0, "pending")
            self._offer_check_ready = False
            self._offer_ready_device = None
            self._offer_ready_account = None
        self.query_one("#quickstart", Button).label = "Check Device & Offers"
        self.busy = True
        for selector in ("#stack_pro_step", "#stack_pro_label", "#settings_environment"):
            self.query_one(selector).disabled = True
        self.query_one("#review_step2", Button).disabled = True
        self.query_one("#reload", Button).disabled = True
        self.query_one("#refresh_offers", Button).disabled = True
        self._update_run_mode()
        self.sequence = sequence
        self.current_step = step
        if step >= 2:
            self.query_one("#step", Select).value = step
        self._stop_after_step = False
        self._cancel_requested = False
        self._exit_after_step = False
        self._last_outcome = None
        self._manual_reply = None
        self._verified_account = None
        self._last_output.clear()
        self._run_output.clear()
        self.query_one("#debug_log", RichLog).clear()
        self._sync_debug_title()
        self.query_one("#offer_view", RichLog).clear()
        self.query_one("#offer_view", RichLog).display = False
        self.query_one("#offers_title", Static).display = False
        self.query_one("#device", Static).tooltip = None
        self.query_one("#device", Static).update("Device  •  Auto-detect")
        if step == 1:
            self._display_step_one_account(checking=True)
        else:
            self.query_one("#account", Static).update("Account  •  Not checked")
        self.query_one("#manual", Button).display = False
        self.query_one("#manual", Button).disabled = True
        self._started_at = time.monotonic()
        self._last_activity_at = self._started_at
        self.query_one("#elapsed", Static).update("00:00")
        step_label = self._step_label(step)
        self.query_one("#active_step", Static).update(f"{step_label} · {STEP_TITLES[step]}")
        self.query_one("#live_step").display = True
        self.query_one("#status_panel").scroll_home(animate=False)
        self._set_activity(
            "Connecting to Android diagnostics..." if self.native_mode
            else "Connecting to MuMu and preparing tools..."
        )
        quick_check = self.query_one("#quickstart", Button)
        quick_check.disabled = True
        quick_check.add_class("checking")
        run_button = self.query_one("#run", Button)
        run_button.add_class("checking")
        run_button.label = f"Running {step_label}… 0s"
        if step == 1:
            quick_check.label = "Checking offers… 0s"
        else:
            quick_check.label = f"Running {step_label}… 0s"
        self.query_one("#diagnose", Button).disabled = True
        self.query_one("#quickstart", Button).display = True
        self.query_one("#choose_account", Button).disabled = True
        self.query_one("#run", Button).disabled = True
        self.query_one("#sequence", Button).disabled = True
        self.query_one("#step", Select).disabled = True
        self.query_one("#next", Button).disabled = True
        self.query_one("#stop", Button).disabled = False
        self.query_one("#stop", Button).label = "Stop check" if step <= 1 else "Stop after this step"
        self.query_one("#stop", Button).display = True
        self._sync_stop_button()
        self.query_one("#next", Button).display = False
        self.query_one("#step_result", Static).update("")
        self._set_workflow(step, "running")
        if step <= 1:
            self._set_settings_state("Running")
        self._set_status("")
        self._set_message(
            "Checking Android over ADB. Setup may alter Frida or device settings." if self.linux_mode
            else ""
        )
        self.run_stage(step)

    def _execute(self, command: list[str]) -> int:
        """Run the existing engine and send output to the TUI without blocking it."""
        # Windows Python defaults to a locale code page when stdout is piped.
        # Force UTF-8 for nested setup/CLI Python processes without changing billing logic.
        child_env = os.environ.copy()
        child_env["PYTHONIOENCODING"] = "utf-8"
        child_env["PYTHONUTF8"] = "1"
        # Internal marker from PowerShell is only enabled for this TUI consumer.
        child_env["EPLUS_TUI"] = "1"
        if self._cancel_requested:
            return -1
        if os.name == "nt" and (self.current_step == 1 or "--expected-device" in command):
            adb = locate_adb()
            if adb:
                child_env["ADB_PATH"] = adb
        options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                   if os.name == "nt" else {"start_new_session": True})
        with subprocess.Popen(
            command, cwd=self.repo, env=child_env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, stdin=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1, **options
        ) as child:
            self._child = child
            if self._cancel_requested and child.poll() is None:
                try:
                    if os.name == "nt":
                        child.terminate()
                    else:
                        os.killpg(child.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            if child.stdout:
                for line in child.stdout:
                    try:
                        self.call_from_thread(self._received, line.rstrip("\r\n"))
                    except RuntimeError:
                        return -1
            return child.wait()

    @work(thread=True, exclusive=True)
    def run_stage(self, step: int) -> None:
        try:
            if not self.native_mode and needs_setup():
                self.call_from_thread(self._set_status, "Setting up...")
                self.call_from_thread(self._set_message,
                                      "Preparing Frida and ADB. You do not need a separate setup command.")
                setup = self.repo / "setup_env.py"
                if not setup.is_file():
                    raise FileNotFoundError("setup_env.py is missing from the project directory")
                setup_code = self._execute([sys.executable, str(setup)])
                if self._cancel_requested:
                    self.call_from_thread(self._finished, step, Outcome("cancelled", "Check stopped", "Cancelled read-only check."), None)
                    return
                if setup_code != 0:
                    self.call_from_thread(
                        self._finished, step,
                        Outcome("setup_failed", "Setup did not finish",
                                "Open Debug, check the setup issue, then retry. No checkout was started."),
                        None)
                    return

            # Never treat a report from setup or a previous invocation as the
            # outcome of the selected step.
            if self._cancel_requested:
                self.call_from_thread(self._finished, step, Outcome("cancelled", "Check stopped", "Cancelled read-only check."), None)
                return
            started = time.time()
            command = command_for_step(
                step, self.repo,
                account=self._history_account if step >= 2 else self._selected_account or self._offer_ready_account,
                device=self._run_checkout_device if step >= 2 else None)
            paid = step >= 2
            if paid and ("--expected-device" not in command or "--expected-account" not in command):
                self.call_from_thread(
                    self._finished, step,
                    Outcome("account_unverified", "Choose a Play account and device",
                            "Select the intended account and check the Android device before checkout."), None)
                return
            if self.linux_mode or "--catalog-only" in command or paid:
                # The bridge and Windows catalog publish an invocation-local result.
                with TemporaryDirectory(prefix="eplus-dashboard-") as directory:
                    result_file = Path(directory) / "result.json"
                    return_code = self._execute([*command, "--result-file", str(result_file)])
                    report = None
                    if return_code == 0 and step > 0 and not self._cancel_requested:
                        try:
                            data = json.loads(result_file.read_text(encoding="utf-8"))
                            if (isinstance(data, dict) and isinstance(data.get("status"), str)
                                    and (not paid or data.get("stage") == STAGES[step].offer)):
                                report = data
                        except (OSError, ValueError):
                            pass
            else:
                return_code = self._execute(command)
                report = read_fresh_report(self.repo / "ultra0-report", step, started,
                                           expected_account=self._verified_account)
            if self.linux_mode:
                try:
                    connection = poll_connection()
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    connection = ConnectionStatus("adb_error")
                # Match only the transport that actually produced this
                # invocation's report; a later poll is not proof of origin.
                binding = report.pop("device_binding", "") if report else ""
                if step >= 2 and self._offer_ready_device:
                    binding = hashlib.sha256(self._offer_ready_device.encode("utf-8")).hexdigest()
                self.call_from_thread(self._remember_linux_transport, connection, binding)
            if self._cancel_requested:
                self.call_from_thread(self._finished, step, Outcome("cancelled", "Check stopped", "Cancelled read-only check."), None)
                return
            result = outcome_for_stage(step, return_code, report)
            if return_code != 0 or result.code in ("missing_report", "tool_error"):
                result = cli_issue_outcome(list(self._run_output), step) or result
            self.call_from_thread(self._finished, step, result, report)
        except Exception as error:
            # Keep a safe, concrete failure category in the debug log,
            # even when a subprocess could not start and produced no output.
            diagnostic = safe_launch_diagnostic(error)
            self.call_from_thread(self._record_internal_diagnostic, diagnostic)
            result = Outcome("exception", "Could not start the selected step",
                             "Check Python, ADB and the Android connection. Open technical "
                             "details if needed; verify Google Play before retrying payments.")
            self.call_from_thread(self._finished, step, result, None)
        finally:
            self._child = None

    def _remember_linux_transport(self, result: ConnectionStatus, binding: str = "") -> None:
        # Only accept the uniquely connected transport if the private
        # invocation report binds it to the actual Step 1 device.
        self._connection_state = result
        self._checked_device = None
        if result.state == "connected" and len(result.devices) == 1 and binding:
            serial = result.devices[0]
            if hashlib.sha256(serial.encode("utf-8")).hexdigest() == binding:
                self._checked_device = serial

    def _record_internal_diagnostic(self, diagnostic: str) -> None:
        # Do not add to _run_output: protocol parsing only accepts child output.
        self._last_output.append(diagnostic)
        self._sync_debug_title()
        if self.debug_visible:
            self.query_one("#debug_log", RichLog).write(diagnostic, scroll_end=True)

    def _received(self, line: str) -> None:
        if not line:
            return
        if line.strip() == "EPLUS_PLAN_A_REVIEW":
            if self.busy and self.current_step in (2, 3, 4):
                self._manual_reply = "y\n"
                if self._stop_after_step:
                    self._reply_to_child("n\n")
                else:
                    button = self.query_one("#manual", Button)
                    button.label = "Check subscription"
                    button.display = True
                    button.disabled = False
                    self._set_status("Review the Google Play checkout")
                    self._set_message("Review the account, charges and renewal in Google Play. "
                                      "After completing the change, click Check subscription.")
            return
        if line.strip() == "EPLUS_STAGE_DONE:0":
            if self.busy:
                self._environment_checked = True
                self._set_workflow(0, "done")
            return
        checkout_review = {
            "EPLUS_CHECKOUT_REVIEW:submitted": "Checkout submitted. Verify the subscription in Google Play.",
            "EPLUS_CHECKOUT_REVIEW:unconfirmed": "Toolkit could not confirm the checkout. Review it in Google Play.",
        }.get(line.strip())
        if checkout_review is not None:
            if self.busy and self.current_step is not None and self.current_step >= 2:
                self._last_activity_at = time.monotonic()
                self._set_status(checkout_review)
                self._set_message("Waiting for the tool to finish. If Google Play already shows payment, do not run this step again.")
                if not self._stop_after_step:
                    self._set_activity(checkout_review)
            return
        # Keep the original marker for the parser, but never print raw
        # EPLUS_ISSUE codes in the visible RichLog, even when Debug is open.
        visible_line = redact_diagnostic(readable_issue_line(line), self._checked_device, source=line)
        self._last_output.append(visible_line)
        self._sync_debug_title()
        self._run_output.append(line)
        self._last_activity_at = time.monotonic()
        lower = line.lower()
        if "restarting google one before querying offers" in lower:
            phase = "Restarting Google One before querying offers..."
        elif "frida" in lower or "setup" in lower:
            phase = "Preparing Android tools..."
        elif "adb" in lower or "device" in lower:
            phase = "Checking Android device..."
        elif "offer" in lower or "billing" in lower or "google one" in lower:
            phase = "Checking available offers..."
        elif "account" in lower or "play store" in lower:
            phase = "Checking Google Play account..."
        else:
            phase = "Process responding. Details available in technical log."
        if not (self._stop_after_step and self.current_step not in (0, 1)):
            self._set_activity(phase)
        if self.debug_visible:
            self.query_one("#debug_log", RichLog).write(visible_line, scroll_end=True)
        if re.search(r"Action required:|Press Enter to continue", line, re.I):
            self._manual_reply = "\n"
            btn = self.query_one("#manual", Button)
            btn.label = "Completed"
            btn.display = True
            btn.disabled = False
            self._set_message("Complete the requested action on Android, then click Completed.")
        if self.linux_mode:
            if line == "Android device connected.":
                card = self.query_one("#device", Static)
                card.update("Device  •  ADB Connected")
                self._set_tone(card, "ok")
            elif line == "Google Play account verified.":
                card = self.query_one("#account", Static)
                card.update("Account  •  Verified by offer check")
                self._set_tone(card, "ok")
            elif line == "Google Play account could not be verified.":
                card = self.query_one("#account", Static)
                card.update("Account  •  Unverified")
                self._set_tone(card, "warn")
            # The Linux stage adapter emits only categorized progress, not
            # raw device/account identities or untrusted Android output.
            return
        selected_device = re.search(
            r"\b(?:Connected ADB device:|Device)\s+([A-Za-z0-9._:/-]{1,90})\s*$", line
        )
        if selected_device:
            self._checked_device = selected_device.group(1)
            if self._detected_account_device and self._detected_account_device != self._checked_device:
                self._detected_account_device = None
                self._detected_account_hint = None
                if self.busy and self.current_step == 1 and not self._verified_account:
                    self._display_step_one_account(checking=True)
            card = self.query_one("#device", Static)
            card.update("Device  •  Android connected (ADB)")
            card.tooltip = "Android connected (ADB)"
            self._set_tone(card, "ok")
        android = re.fullmatch(
            r"\s*Android\s+([A-Za-z0-9._-]{1,16}) \(SDK ([0-9]{1,4})\), ABI ([A-Za-z0-9_-]{1,24})\s*",
            line,
        )
        if android and self._checked_device:
            release, sdk, abi = android.groups()
            details = f"Android {release} · SDK {sdk} · {abi}"
            card = self.query_one("#device", Static)
            card.update(details)
            card.tooltip = details
            self._set_tone(card, "ok")
        # Trust only the structured PowerShell "Account <email>" status line,
        # not arbitrary log messages containing an email address.
        account = re.match(
            r"^\s*Account\s+([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})\s*$",
            line,
        )
        if account:
            self._verified_account = account.group(1).lower()
            if self._checked_device:
                self._detected_account_device = self._checked_device
                self._detected_account_hint = mask_email(self._verified_account)
            card = self.query_one("#account", Static)
            card.update("Account  •  " + escape(mask_email(self._verified_account)))
            self._set_tone(card, "ok")

    def _finished(self, step: int, outcome: Outcome, report: dict | None) -> None:
        catalog_only = step == 1 and (report or {}).get("account_binding_verified") is False
        self.busy = False
        self._manual_reply = None
        self.query_one("#reload", Button).disabled = False
        self.query_one("#run", Button).remove_class("checking")
        self.query_one("#refresh_offers", Button).disabled = False
        history_account = self._history_account
        if step == 1:
            history_account = str((report or {}).get("detected_play_account") or "") or history_account
            if self._environment_checked:
                self._save_history(history_account, 0, "environment_ok")
        self._save_history(history_account, step, outcome.code)
        if self._environment_checked:
            self._set_workflow(0, "done")
        if step == 1:
            self._offer_report = report
            # Step 1's fresh report is the only initial discovery source.
            # Never infer eligibility from any listed offer or price.
            detected = str((report or {}).get("detected_play_account") or "").strip().lower()
            verified = (self._verified_account or "").strip().lower()
            offers = (report or {}).get("offers")
            if self.linux_mode:
                # Linux publishes no raw email or device serial in its result.
                # The private report binding is checked against the later poll.
                # The bridge validates an explicitly selected account against
                # the Step 1 Play listing; it repeats live lookup before billing.
                selected = (self._selected_account or "").strip().lower()
                self._offer_check_ready = bool(
                    not catalog_only and outcome.code == "listed" and isinstance(offers, list) and offers
                    and selected and self._checked_device and self._connection_state
                    and self._connection_state.state == "connected"
                    and len(self._connection_state.devices) == 1
                )
                self._verified_account = selected if self._offer_check_ready else None
            else:
                self._offer_check_ready = bool(
                    not catalog_only and outcome.code == "listed" and isinstance(offers, list) and offers
                    and verified and (not detected or detected == verified)
                    and (not self._selected_account or self._selected_account == verified)
                    and self._checked_device
                )
            self._offer_ready_device = self._checked_device if self._offer_check_ready else None
            self._offer_ready_account = (
                (self._selected_account or "").strip().lower() if self.linux_mode else verified
            ) if self._offer_check_ready else None
            if self._offer_ready_device:
                # The Stage 1 transport is authoritative; the previous idle
                # poll may describe a different device from before the check.
                self._connection_state = ConnectionStatus("connected", (self._offer_ready_device,))
        elif step == 0:
            self._offer_check_ready = False
            self._offer_ready_device = None
            self._offer_ready_account = None
        elif step >= 2:
            # The catalogue's cached identity is informational. Paid runs
            # still require a verified account/device and a separate approval.
            account_changed = bool(
                self._verified_account and self._offer_ready_account
                and self._verified_account != self._offer_ready_account
            )
            device_changed = bool(
                self._checked_device and self._offer_ready_device
                and self._checked_device != self._offer_ready_device
            )
            identity_invalid = outcome.code in (
                "account_mismatch", "account_unavailable", "account_unverified",
                "wrong_account", "play_account_switch_failed",
                "device_missing", "device_mismatch", "device_ambiguous", "adb_missing",
            )
            if account_changed or device_changed or identity_invalid:
                # Only a known account/device problem revokes the read-only
                # selection gate. Idle ADB monitoring also revokes it if the
                # previously checked device disconnects.
                self._offer_check_ready = False
                self._offer_ready_device = None
                self._offer_ready_account = None
        self._last_outcome = outcome
        self.query_one("#manual", Button).display = False
        self.query_one("#manual", Button).disabled = True
        for selector in ("#stack_pro_step", "#stack_pro_label", "#settings_environment"):
            self.query_one(selector).disabled = False
        self.query_one("#quickstart", Button).remove_class("checking")
        self.query_one("#choose_account", Button).disabled = self._accounts_loading
        self.query_one("#quickstart", Button).disabled = False
        self.query_one("#quickstart", Button).label = "Check Device & Offers"
        self.query_one("#diagnose", Button).disabled = False
        self.query_one("#run", Button).disabled = False
        self.query_one("#sequence", Button).disabled = False
        self.query_one("#step", Select).disabled = False
        self._update_run_mode()
        self.query_one("#stop", Button).disabled = True
        self.query_one("#stop", Button).display = False
        self._sync_stop_button()
        self.query_one("#exit", Button).disabled = False
        self._started_at = None
        self._set_activity("")
        self.query_one("#status_panel").scroll_home(animate=False)
        self._set_workflow(step, "done" if outcome.code in ("listed", "environment_ok") else "review")
        if step <= 1:
            self._set_settings_state(
                "Completed" if outcome.code in ("listed", "environment_ok")
                else ("Ready" if outcome.code == "cancelled" else "Review")
            )
        self._set_status(outcome.title)
        instruction = outcome.instruction
        if catalog_only and outcome.code == "listed":
            instruction += " You can choose an Ultra step. The Play account is checked before checkout."
        elif step == 1 and outcome.code == "listed" and not self._offer_check_ready:
            instruction += (" Offer browsing does not verify eligibility. The active "
                            "Play account and device will be checked before checkout.")
        elif step == 1 and self._offer_check_ready:
            instruction += " Review the observed offers before selecting an Ultra step."
        if outcome.code in ("tool_error", "exception", "missing_report", "setup_failed"):
            # Never echo arbitrary child-process lines on the main status screen:
            # they can contain internal codes, local paths or private account data.
            instruction += " Open Debug for troubleshooting."
        self._set_message(instruction)
        if step == 1:
            self.query_one("#step_result", Static).update(report_summary(report))
            if not self.linux_mode and not self._verified_account:
                self._display_step_one_account(checking=False)
            if isinstance(report, dict):
                self._render_offer_catalog()
            if self.macos_mode and isinstance(report, dict):
                detected = report.get("detected_play_account")
                if isinstance(detected, str) and detected:
                    self.query_one("#account", Static).update(
                        "Account  •  " + escape(mask_email(detected))
                    )
            self._sync_status_chrome()
        if outcome.can_review and self.sequence and step < 4 and not self._stop_after_step:
            self.query_one("#next", Button).disabled = False
            self.query_one("#next", Button).display = True
            self.query_one("#quickstart", Button).display = False
        else:
            self.query_one("#next", Button).disabled = True
            self.query_one("#next", Button).display = False
            self.query_one("#quickstart", Button).display = True
            self.sequence = False
        if self._exit_after_step:
            self.exit()
            return
        if step == 1 and outcome.code == "listed":
            self.push_screen(SetupNotice(outcome.title if catalog_only else "Review the offer check", instruction))
            return
        if outcome.code in ("plan_a_initial_required", "plan_a_add_ultra_required"):
            self.push_screen(SetupNotice(outcome.title, instruction))
            return
        if step <= 1 and outcome.code not in ("listed", "environment_ok", "cancelled"):
            # Step 0/1 errors are always actionable for non-technical users,
            # including unknown setup failures and newly added engine codes.
            if outcome.code == "app_missing":
                self.push_screen(MissingAppNotice(outcome.title, outcome.instruction, self._checked_device or ""))
            else:
                self.push_screen(self._notice_for_status(outcome.code, outcome.title, outcome.instruction))
            return
        if outcome.code in ("checkout_requested", "plan_a_review"):
            self.notify("Review the actual subscription in Google Play.", severity="warning")
        elif outcome.code not in ("listed", "environment_ok", "cancelled"):
            self.notify("Step stopped; check Google Play charges and subscription status "
                        "before a manual retry.", severity="warning")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ePlus AI Toolkit Textual frontend")
    parser.add_argument("--step", type=int)
    parser.add_argument("--sequence", action="store_true")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)
    linux = sys.platform == "linux"
    default_step = 2 if linux and args.sequence else 1
    try:
        selected = validate_step(default_step if args.step is None else args.step)
    except ValueError as exc:
        parser.error(str(exc))
    GoogleAITUI(repo=Path(__file__).resolve().parent, selected_step=selected,
                start_sequence=args.sequence, initial_debug=args.debug,
                show_advanced=linux and (args.step is not None or args.sequence),
                startup_probe=True,
                # Open on Pro by default; an explicit --step/--sequence keeps its own tab.
                initial_tab="settings" if args.step is not None or args.sequence else "pro").run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
