"""Reusable Textual UI primitives and design tokens for ePlus AI Toolkit.

Pure presentation components with no domain, ADB, Frida, or billing logic.
"""
from __future__ import annotations

from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Static

# Obsidian & Ice Cyan theme tokens (shared by main screens and modals).
THEME = {
    "canvas": "#0a0f17",
    "chrome": "#0e1722",
    "surface": "#101824",
    "inset": "#0c131d",
    "backdrop": "#050910 84%",
    "border_muted": "#1f3348",
    "border_default": "#2c4663",
    "border_primary": "#38bdf8",
    "accent": "#38bdf8",
    "accent_soft": "#7dd3fc",
    "text_primary": "#f1f6fb",
    "text_body": "#dbe9f6",
    "text_muted": "#8fa8c2",
    "text_dim": "#68829b",
    "ok_border": "#34d399",
    "ok_bg": "#0c3b2e",
    "ok_text": "#a7f3d0",
    "warn_border": "#f59e0b",
    "warn_bg": "#4a2a0a",
    "warn_text": "#fde68a",
    "err_border": "#f87171",
    "err_bg": "#45161b",
    "err_text": "#fca5a5",
}

_BUTTON_VARIANTS = {
    "primary": "ep-btn--primary",
    "neutral": "ep-btn--neutral",
    "success": "ep-btn--success",
    "warning": "ep-btn--warning",
    "danger": "ep-btn--danger",
    "tab": "ep-btn--tab",
}

_CALLOUT_TONES = {
    "info": "ep-callout--info",
    "warn": "ep-callout--warn",
    "err": "ep-callout--err",
    "ok": "ep-callout--ok",
}

COMPONENT_CSS = """
/* Unified AppButton component: consistent 3-row height and rounded frame everywhere. */
.ep-btn {
    height: 3;
    min-height: 3;
    min-width: 0;
    padding: 0 1;
    text-wrap: nowrap;
}

.ep-btn--neutral {
    border: round #2c4663;
    background: #132030;
    color: #dbe9f6;
    text-style: bold;
}
.ep-btn--neutral:hover, .ep-btn--neutral:focus {
    border: round #5b87b5;
    background: #1a2d44;
    color: #ffffff;
}

.ep-btn--primary {
    border: round #38bdf8;
    background: #0b3454;
    color: #f0f9ff;
    text-style: bold;
}
.ep-btn--primary:hover, .ep-btn--primary:focus {
    border: round #7dd3fc;
    background: #124b78;
    color: #ffffff;
}

.ep-btn--success {
    border: round #34d399;
    background: #0c3b2e;
    color: #ecfdf5;
    text-style: bold;
}
.ep-btn--success:hover, .ep-btn--success:focus {
    border: round #6ee7b7;
    background: #115240;
    color: #ffffff;
}

.ep-btn--warning {
    border: round #f59e0b;
    background: #4a2a0a;
    color: #fef3c7;
    text-style: bold;
}
.ep-btn--warning:hover, .ep-btn--warning:focus {
    border: round #fbbf24;
    background: #6b3d0e;
    color: #ffffff;
}

.ep-btn--danger {
    border: round #f87171;
    background: #45161b;
    color: #fee2e2;
    text-style: bold;
}
.ep-btn--danger:hover, .ep-btn--danger:focus {
    border: round #fca5a5;
    background: #631e26;
    color: #ffffff;
}

.ep-btn:disabled,
.ep-btn--neutral:disabled,
.ep-btn--primary:disabled,
.ep-btn--success:disabled,
.ep-btn--warning:disabled,
.ep-btn--danger:disabled {
    border: round #1c2c3f;
    background: #0e1621;
    color: #546e87;
    text-style: none;
}

/* Segmented navigation tab button (same height and rounded shape as action buttons). */
.ep-btn--tab {
    width: 1fr;
    height: 3;
    min-height: 3;
    padding: 0 1;
    border: round #22354a;
    background: #101824;
    color: #829ab3;
    text-style: none;
}
.ep-btn--tab:hover, .ep-btn--tab:focus {
    border: round #355270;
    background: #152233;
    color: #e2ecf5;
}
.ep-btn--tab.active-tab {
    border: round #38bdf8;
    background: #0b3454;
    color: #ffffff;
    text-style: bold;
}
.ep-btn--tab.active-tab:hover, .ep-btn--tab.active-tab:focus {
    border: round #7dd3fc;
    background: #124b78;
}

.ep-tabs {
    height: 3;
    margin: 1 0;
}
.ep-tabs > .ep-tab-item {
    margin: 0 1 0 0;
}
.ep-tabs > .ep-tab-item.ep-tab-last {
    margin-right: 0;
}

/* Status info cards (#device, #account). */
.ep-info-card {
    width: 1fr;
    height: 3;
    background: #101824;
    border: round #25384f;
    padding: 0 1;
    content-align: left middle;
    text-wrap: nowrap;
    text-overflow: ellipsis;
    color: #cbd9e6;
}
.ep-info-card.tone-ok { border: round #34d399; color: #a7f3d0; }
.ep-info-card.tone-warn { border: round #fbbf24; color: #fde68a; }
.ep-info-card.tone-err { border: round #f87171; color: #fca5a5; }

/* Titled rounded containers (.ep-panel). */
.ep-panel {
    height: auto;
    border: round #25384f;
    border-title-align: left;
    background: #101824;
    padding: 0 2;
}

/* Compact inline status badge aligned beside height-3 controls. */
.ep-badge {
    width: auto;
    height: 1;
    padding: 0 1;
    background: #142233;
    color: #94a3b8;
    text-style: bold;
}
.ep-badge--aligned {
    margin: 1 0;
}
.ep-badge.tone-ok { background: #0f2520; color: #34d399; }
.ep-badge.tone-warn { background: #221a0f; color: #fbbf24; }
.ep-badge.tone-err { background: #261419; color: #f87171; }
.ep-badge.tone-info { background: #112a3d; color: #38bdf8; }

/* Left-accent callouts and modal title banners. */
.ep-callout {
    height: auto;
    background: #0c131d;
    padding: 0 1;
    border-left: thick #2c4663;
    color: #dbe9f6;
}
.ep-callout--info { border-left: thick #38bdf8; color: #f1f6fb; }
.ep-callout--warn { border-left: thick #f59e0b; color: #fbbf24; }
.ep-callout--err { border-left: thick #f87171; color: #fca5a5; }
.ep-callout--ok { border-left: thick #34d399; color: #a7f3d0; }

/* Subtle inset guide cards shown during idle desktop states. */
.ep-guide-card {
    width: 1fr;
    height: auto;
    background: #0c131d;
    border: round #1c2c3e;
    padding: 0 1;
    color: #9cb3c9;
}

/* Single-row footer shortcut buttons. */
.ep-footer-key {
    width: auto;
    min-width: 0;
    height: 1;
    min-height: 1;
    margin-right: 1;
    border: none;
    background: #172333;
    color: #cbd9e6;
    padding: 0;
}
.ep-footer-key:hover, .ep-footer-key:focus {
    background: #1e334a;
    color: #ffffff;
}

/* Modal card shell and inset body well. */
.ep-modal-card {
    background: #101824;
    border: round #38bdf8;
    padding: 1 2;
}
.ep-modal-card--warn {
    border: round #f59e0b;
}
.ep-modal-card--err {
    border: round #f87171;
}
.ep-modal-well {
    color: #dbe9f6;
    background: #0c131d;
    border: round #1f3348;
    padding: 0 1;
}
/* Unified 3-slot action panel structure shared by Settings, Pro, and Ultra tabs. */
.ep-slot-top {
    height: auto;
    min-height: 3;
}
.ep-slot-lead {
    width: 1fr;
    height: 3;
    border: none;
    background: transparent;
    padding: 0;
    color: #f1f6fb;
    content-align: left middle;
}
.ep-slot-cta {
    width: 25;
    min-width: 25;
    margin-left: 1;
}
.ep-slot-banner {
    height: auto;
    margin-top: 0;
}
.ep-slot-footer {
    height: auto;
    min-height: 3;
    margin-top: 1;
}
.ep-slot-actions {
    width: 1fr;
    height: auto;
    align-horizontal: right;
}
.ep-slot-actions > .ep-btn {
    margin-left: 1;
}
.ep-slot-actions > .ep-btn:first-of-type {
    margin-left: 0;
}

.ep-actions {
    height: 3;
    min-height: 3;
}
.ep-meta-text {
    width: 1fr;
    height: auto;
    color: #8fa8c2;
    margin: 1 0 0 1;
}
"""


class AppButton(Button):
    """Consistent 3-row rounded button used across panels and modals."""

    def __init__(
        self,
        label: str,
        *,
        tone: str = "neutral",
        compact_inline: bool = False,
        id: str | None = None,
        classes: str | None = None,
        disabled: bool = False,
        tooltip: str | None = None,
    ) -> None:
        variant_cls = _BUTTON_VARIANTS.get(tone, "ep-btn--neutral")
        combined = ["ep-btn", variant_cls]
        if compact_inline:
            combined.append("ep-btn--compact-inline")
        if classes:
            combined.append(classes)
        # Keep Textual's internal variant="default" so COMPONENT_CSS controls all colors uniformly.
        super().__init__(
            label,
            variant="default",
            id=id,
            classes=" ".join(combined),
            disabled=disabled,
            tooltip=tooltip,
        )


class TabButton(AppButton):
    """3-row rounded tab selector matching AppButton chrome."""

    def __init__(self, label: str, *, active: bool = False, last: bool = False, id: str | None = None) -> None:
        extra = ["ep-tab-item"]
        if active:
            extra.append("active-tab")
        if last:
            extra.append("ep-tab-last")
        super().__init__(label, tone="tab", id=id, classes=" ".join(extra))


class SegmentedTabs(Horizontal):
    """Unified tab strip containing equal-width TabButton controls."""

    def __init__(self, *, id: str = "group_tabs", classes: str | None = None) -> None:
        combined = "ep-tabs" + (f" {classes}" if classes else "")
        super().__init__(id=id, classes=combined)


class StatusCard(Static):
    """Rounded single-line identity/connection card."""

    def __init__(self, text: str = "", *, id: str | None = None, classes: str | None = None) -> None:
        combined = "ep-info-card" + (f" {classes}" if classes else "")
        super().__init__(text, id=id, classes=combined)


class PanelCard(Vertical):
    """Titled rounded surface container."""

    def __init__(
        self,
        *,
        panel_title: str | None = None,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        combined = "ep-panel" + (f" {classes}" if classes else "")
        super().__init__(id=id, classes=combined)
        if panel_title:
            self.border_title = panel_title


class StatusBadge(Static):
    """High-contrast semantic pill badge."""

    def __init__(
        self,
        label: str = "",
        *,
        aligned: bool = False,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        extra = ["ep-badge"]
        if aligned:
            extra.append("ep-badge--aligned")
        if classes:
            extra.append(classes)
        super().__init__(label, id=id, classes=" ".join(extra))


class AlertBanner(Static):
    """Left-accent semantic banner or modal title strip."""

    def __init__(
        self,
        text: str = "",
        *,
        tone: str = "info",
        id: str | None = None,
        classes: str | None = None,
        markup: bool = True,
    ) -> None:
        tone_cls = _CALLOUT_TONES.get(tone, "ep-callout--info")
        combined = f"ep-callout {tone_cls}" + (f" {classes}" if classes else "")
        super().__init__(text, id=id, classes=combined, markup=markup)


class GuideCard(Static):
    """Recessed informational card rendered inside idle Live Status."""

    def __init__(self, text: str = "", *, id: str | None = None, classes: str | None = None) -> None:
        combined = "ep-guide-card" + (f" {classes}" if classes else "")
        super().__init__(text, id=id, classes=combined)


class FooterKeyButton(Button):
    """Single-row keyboard hint pill anchored in the bottom footer bar."""

    def __init__(self, label: str, *, id: str | None = None, classes: str | None = None, tooltip: str | None = None) -> None:
        combined = "ep-footer-key" + (f" {classes}" if classes else "")
        super().__init__(label, variant="default", id=id, classes=combined, tooltip=tooltip)
