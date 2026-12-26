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
MARKER_RE = re.compile(r"^[a-z0-9._-]{1,16}$")
LEGACY_QUERY_PLANS = ("auto", "20x", "5x")


class CatalogError(ValueError):
    """The SKU catalog is missing or does not match the expected schema."""


@dataclass(frozen=True)
class SkuCatalog:
    pro_bundle: tuple[str, str, str]
    pro_bundle_offer: str
    pro_trial_products: tuple[str, ...]
    pro_reference_product: str
    plan_a_base: str
    plan_a_gmail_addon: str
    plan_a_ultra: str
    ultra_monthly_products: Mapping[str, str]
    legacy_queries: Mapping[str, tuple[str, ...]]
    ultra_product_markers: tuple[str, ...]
    pro_15_month_product: str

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
    bundle = _section(data, "pro_bundle")
    pro, home, youtube = (_sku(bundle.get(k), f"pro_bundle.{k}") for k in ("pro", "home", "youtube"))
    offer = bundle.get("offer")
    if (pro not in products or home == youtube or {home, youtube}.intersection(products)
            or {home, youtube}.intersection(plan_a_skus + tuple(monthly.values()))
            or not isinstance(offer, str) or not re.fullmatch(r"[a-z0-9-]{1,63}", offer)):
        raise CatalogError("Invalid Pro trial, add-on products or offer ID")
    return SkuCatalog(
        pro_bundle=(pro, home, youtube),
        pro_bundle_offer=offer,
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
