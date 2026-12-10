"""Single source of truth for Google Play product (SKU) and offer IDs.

The data lives in ``assets/catalog/sku_catalog.json``. This module only reads
and strictly validates it; it never touches Android, Frida, billing or
accounts. An invalid catalog raises :class:`CatalogError` at import time so
that callers fail closed instead of querying or buying the wrong product.

The catalog defines maintained product lists and read-only diagnostic queries.
Retired checkout stages are not part of the schema.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from types import MappingProxyType
from typing import Mapping

from sku_check_core import SKU_RE

CATALOG_PATH = Path(__file__).resolve().parent / "assets" / "catalog" / "sku_catalog.json"
SCHEMA_VERSION = 1
# tui_core.parse_pro_stack_scan accepts at most 30 rows.
MAX_SCAN_PRODUCTS = 30
MAX_REFERENCE_PRODUCTS = 100
MARKER_RE = re.compile(r"^[a-z0-9._-]{1,16}$")
LEGACY_QUERY_PLANS = ("auto", "20x", "5x")


class CatalogError(ValueError):
    """The SKU catalog is missing or does not match the expected schema."""


@dataclass(frozen=True)
class SkuCatalog:
    pro_trial_products: tuple[str, ...]
    pro_reference_product: str
    plan_a_base: str
    plan_a_gmail_addon: str
    plan_a_ultra: str
    ultra_monthly_products: Mapping[str, str]
    legacy_queries: Mapping[str, tuple[str, ...]]
    ultra_product_markers: tuple[str, ...]
    pro_15_month_product: str
    reference_products: Mapping[str, str] = MappingProxyType({})
    expired_skus: Mapping[str, str] = MappingProxyType({})
    skip_scan_skus: frozenset[str] = frozenset()

    @property
    def new_pro_trial_products(self) -> tuple[str, ...]:
        """Return newly added $0-trial SKUs promoted onto the Pro scan/checkout list."""
        return tuple(p for p in self.pro_trial_products if p in self.reference_products)

    @property
    def active_pro_trial_products(self) -> tuple[str, ...]:
        """Return $0-trial SKUs queried during scanning (excluding skip_scan entries)."""
        return tuple(p for p in self.pro_trial_products if p not in self.skip_scan_skus)

def _section(data: dict, key: str) -> dict:
    value = data.get(key)
    if not isinstance(value, dict):
        raise CatalogError(f"'{key}' must be an object")
    return value


def _sku(value: object, where: str) -> str:
    if not isinstance(value, str) or not SKU_RE.fullmatch(value):
        raise CatalogError(f"{where}: invalid product ID {value!r} (expected g1.<letters/digits/._->)")
    return value


def _sku_list(value: object, where: str, limit: int) -> tuple[str, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= limit:
        raise CatalogError(f"{where}: must be a list of 1 to {limit} product IDs")
    items = tuple(_sku(item, where) for item in value)
    if len(set(items)) != len(items):
        raise CatalogError(f"{where}: duplicate product ID")
    return items


def _label(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise CatalogError(f"{where}: label must be a string")
    text = " ".join(value.split()).strip()
    if not 1 <= len(text) <= 120 or "@" in text or any(ord(c) < 32 for c in text):
        raise CatalogError(f"{where}: invalid label")
    return text


def _reference_products(data: dict) -> Mapping[str, str]:
    section = data.get("reference_catalog")
    if section is None:
        return MappingProxyType({})
    if not isinstance(section, dict):
        raise CatalogError("'reference_catalog' must be an object")
    raw = section.get("products")
    if not isinstance(raw, dict) or len(raw) > MAX_REFERENCE_PRODUCTS:
        raise CatalogError(
            f"reference_catalog.products: must be an object with at most {MAX_REFERENCE_PRODUCTS} entries"
        )
    return MappingProxyType({
        _sku(sku, "reference_catalog.products"): _label(label, f"reference_catalog.products.{sku}")
        for sku, label in raw.items()
    })


def _expired_skus(data: dict) -> tuple[Mapping[str, str], frozenset[str]]:
    section = data.get("expired_skus")
    if section is None:
        return MappingProxyType({}), frozenset()
    if not isinstance(section, dict):
        raise CatalogError("'expired_skus' must be an object")
    raw = section.get("skus")
    if not isinstance(raw, dict) or len(raw) > MAX_SCAN_PRODUCTS + MAX_REFERENCE_PRODUCTS:
        raise CatalogError(
            f"expired_skus.skus: must be an object with at most {MAX_SCAN_PRODUCTS + MAX_REFERENCE_PRODUCTS} entries"
        )
    notes: dict[str, str] = {}
    skipped: set[str] = set()
    for raw_sku, spec in raw.items():
        sku = _sku(raw_sku, "expired_skus.skus")
        if isinstance(spec, str):
            notes[sku] = _label(spec, f"expired_skus.skus.{sku}")
        elif isinstance(spec, dict):
            skip = spec.get("skip_scan", False)
            if type(skip) is not bool:
                raise CatalogError(f"expired_skus.skus.{sku}: skip_scan must be a boolean")
            notes[sku] = _label(spec.get("note", "Expired"), f"expired_skus.skus.{sku}.note")
            if skip:
                skipped.add(sku)
        else:
            raise CatalogError(f"expired_skus.skus.{sku}: entry must be a string or object")
    return MappingProxyType(notes), frozenset(skipped)


def parse_catalog(data: object) -> SkuCatalog:
    """Validate decoded JSON and return an immutable catalog."""
    if not isinstance(data, dict):
        raise CatalogError("Catalog root must be an object")
    version = data.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise CatalogError(f"Unsupported schema_version; expected {SCHEMA_VERSION}")

    scan = _section(data, "pro_trials")
    if "pro_checkout" in data:
        raise CatalogError("Legacy pro_checkout configuration has been retired")
    plan_a = _section(data, "plan_a")
    ultra = _section(data, "ultra_monthly")
    legacy = _section(data, "legacy_queries")
    display = _section(data, "display")
    reference_products = _reference_products(data)
    expired_skus, skip_scan_skus = _expired_skus(data)

    plan_a_skus = tuple(_sku(plan_a.get(key), f"plan_a.{key}") for key in ("base", "gmail_addon", "ultra"))
    if len(set(plan_a_skus)) != 3:
        raise CatalogError("plan_a: base, gmail_addon and ultra must differ")

    monthly = _section(ultra, "products")
    if set(monthly) != {"30 TB", "20 TB"}:
        raise CatalogError("ultra_monthly.products must contain 30 TB and 20 TB")
    monthly = {label: _sku(monthly[label], f"ultra_monthly.products.{label}")
               for label in ("30 TB", "20 TB")}
    if monthly["30 TB"] != plan_a_skus[2] or len(set(monthly.values())) != 2:
        raise CatalogError("Ultra monthly SKUs must be distinct and match Plan A for 30 TB")

    markers = display.get("ultra_product_markers")
    if (not isinstance(markers, list) or not markers
            or not all(isinstance(m, str) and MARKER_RE.fullmatch(m) for m in markers)):
        raise CatalogError("display.ultra_product_markers must be a list of short lowercase strings")

    products = _sku_list(scan.get("products"), "pro_trials.products", MAX_SCAN_PRODUCTS)
    reference = _sku(scan.get("reference_product"), "pro_trials.reference_product")
    warning_product = _sku(display.get("pro_15_month_product"), "display.pro_15_month_product")
    if reference not in products or warning_product not in products:
        raise CatalogError("Pro reference and warning products must belong to pro_trials.products")
    if not any(p not in skip_scan_skus for p in products):
        raise CatalogError("expired_skus cannot mark every Pro trial SKU with skip_scan=true")
    return SkuCatalog(
        pro_trial_products=products,
        pro_reference_product=reference,
        plan_a_base=plan_a_skus[0],
        plan_a_gmail_addon=plan_a_skus[1],
        plan_a_ultra=plan_a_skus[2],
        ultra_monthly_products=MappingProxyType(monthly),
        legacy_queries=MappingProxyType({
            plan: _sku_list(legacy.get(plan), f"legacy_queries.{plan}", 10)
            for plan in LEGACY_QUERY_PLANS
        }),
        ultra_product_markers=tuple(markers),
        pro_15_month_product=warning_product,
        reference_products=reference_products,
        expired_skus=expired_skus,
        skip_scan_skus=skip_scan_skus,
    )


def load_catalog(path: Path | str = CATALOG_PATH) -> SkuCatalog:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as error:
        raise CatalogError(f"Cannot read SKU catalog {path}: {error}") from error
    try:
        data = json.loads(text)
    except ValueError as error:
        raise CatalogError(f"SKU catalog {path} is not valid JSON: {error}") from error
    return parse_catalog(data)


CATALOG = load_catalog()


def display_plan_name(product: str) -> str:
    """Use catalog-backed names only. Preserve unknown SKU identity."""
    for label, sku in CATALOG.ultra_monthly_products.items():
        if product == sku:
            return f"Google AI Ultra · {label}"
    if product in CATALOG.reference_products:
        return CATALOG.reference_products[product]
    if product in CATALOG.pro_trial_products:
        return "Google AI Pro"
    if product == CATALOG.plan_a_base:
        return "Google One · 30 GB"
    if product == CATALOG.plan_a_gmail_addon:
        return "Gmail Add-on"
    if isinstance(product, str) and SKU_RE.fullmatch(product):
        return f"Unknown Google One plan · {product}"
    return "Unknown Google One plan"


def adaptive_plan_labels(entries: list[tuple[str, str, str, str, str]]) -> list[str]:
    """Display-only labels: (name, visible context, SKU, base plan ID, offer ID).

    Context is information already shown separately, e.g. period or price.
    Add identifiers only for collisions; never merge or reorder entries.
    Identical identities intentionally stay identical: a label cannot invent a
    distinct purchasable offer. Callers retain the original selection values.
    """
    from collections import Counter

    def safe_id(value: str) -> str:
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:() ,+\-]{1,160}", value) else ""

    names = Counter((name, context) for name, context, _, _, _ in entries)
    products = Counter((name, context, sku) for name, context, sku, _, _ in entries)
    plans = Counter((name, context, sku, base) for name, context, sku, base, _ in entries)
    result = []
    for name, context, sku, base, offer in entries:
        label = name
        if names[name, context] > 1:
            if safe_id(sku) and not label.endswith(sku):
                label += f" · {sku}"
            if products[name, context, sku] > 1 and safe_id(base):
                label += f" · Plan: {base}"
            if products[name, context, sku] > 1 and plans[name, context, sku, base] > 1 and safe_id(offer):
                label += f" · Offer: {offer}"
        result.append(label)
    return result
