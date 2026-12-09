#!/usr/bin/env python3
"""Offline research helpers for candidate Google Play SKU discovery.

Supports offline 4-axis candidate generation, local APK/JS static SKU
string extraction, catalog diffing, and strict token-free offer summary.
No ADB, Frida, network, Play-database reading, account access, or checkout.
Nothing in this file is imported by the production application.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import zipfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

_SKU_RE = re.compile(r"^g1\.[a-z0-9][a-z0-9._-]{2,127}$")
_PART_RE = re.compile(r"^[a-z0-9][a-z0-9._]{0,63}$")
_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_OFFER_ID_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,128}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_PERIOD_RE = re.compile(r"^P(?:\d+[YMWD]){1,4}$")
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
_BINARY_SKU_RE = re.compile(rb"g1\.[a-z0-9][a-z0-9_-]{0,63}(?:\.[a-z0-9_-]{1,64}){0,6}")
_SKIP_BINARY_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg",
    ".ttf", ".otf", ".woff", ".woff2", ".ogg", ".mp3", ".mp4",
})
_GENERIC_SEGMENT_RE = re.compile(
    r"^(?:\d+(?:gb|tb|p)|ai|play|pro|plus|ultra|premium|annual|v\d+|subs_variant|"
    r"acq|student|family|eft|\d+(?:day|days|week|weeks|month|months)_eft|"
    r"\d+(?:month|months)_ip_\d+p|ip_\d+p|trial|promo|workspace_addon)$"
)

MAX_PHASES = 12
MAX_EXTRACT_FILE_BYTES = 64 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 256 * 1024 * 1024
MAX_ZIP_ENTRIES = 5000
MAX_ZIP_DEPTH = 2
_ZIP_EXTENSIONS = {".apk", ".apks", ".xapk", ".zip", ".jar", ".aab"}
_EXTRACT_TEXT_EXTENSIONS = {".dex", ".arsc", ".js", ".mjs", ".json", ".txt", ".xml", ".so"}

DEFAULT_CATALOG_PATH = Path(__file__).resolve().parents[2] / "assets" / "catalog" / "sku_catalog.json"

# Example patterns for offline comparison, NOT a list of verified products.
EXAMPLE_TIERS = ("2tb.ai", "5tb.ai", "ai.pro", "20tb", "30tb", "ai.ultra")
EXAMPLE_PERIODS = ("1month", "3months", "6months", "12months", "18months")

# Expanded 4-axis naming taxonomy combining observed catalog & Play scan results.
BASE_CAPACITIES = (
    "30gb", "100gb", "200gb", "400gb", "500gb",
    "1tb", "2tb", "5tb", "10tb", "20tb", "30tb", "helium",
)
TIER_NAMES = ("plus", "pro", "ultra", "ai", "gemini", "premium")
AI_CAPACITIES = ("2tb", "5tb", "10tb", "20tb", "30tb")
EFT_PERIODS_COMPACT = (
    "1month", "2months", "3months", "4months", "6months",
    "9months", "12months", "15months", "18months", "24months",
)
EFT_PERIODS_WIDE = ("7days", "14days", "1week", "2weeks", *EFT_PERIODS_COMPACT)
PLAY_MONTH_PERIODS = ("1month", "3month", "6month", "12month")
INTRO_PERIODS_COMPACT = ("1month", "3months")
INTRO_PERIODS_WIDE = ("1month", "2months", "3months", "6months", "12months")
INTRO_DISCOUNTS_COMPACT = ("75p", "83p", "85p", "90p", "95p")
INTRO_DISCOUNTS_WIDE = ("25p", "33p", "50p", "60p", "67p", "70p", *INTRO_DISCOUNTS_COMPACT)
CHANNEL_SUFFIXES_COMPACT = ("", ".annual", ".v2", ".subs_variant", ".student")
CHANNEL_SUFFIXES_WIDE = (
    *CHANNEL_SUFFIXES_COMPACT, ".v3", ".family", ".pixel", ".chromebook", ".trial", ".promo",
)
ADDON_SKUS = (
    "g1.workspace_addon",
    "g1.youtube_premium_individual_add_on",
    "g1.youtube_premium_family_add_on",
    "g1.home_premium",
    "g1.health_premium",
)


def _add_candidate(generated: set[str], value: str) -> None:
    if not _SKU_RE.fullmatch(value):
        raise ValueError(f"Combined SKU exceeds supported format or length: {value!r}")
    generated.add(value)


def generate_candidates(
    tiers: tuple[str, ...] = EXAMPLE_TIERS,
    periods: tuple[str, ...] = EXAMPLE_PERIODS,
) -> list[str]:
    """Return baseline SKU candidates only; do not query Google Play."""
    for part in (*tiers, *periods):
        if not _PART_RE.fullmatch(part):
            raise ValueError("Invalid SKU component")
    generated: set[str] = set()
    for tier in tiers:
        for period in periods:
            _add_candidate(generated, f"g1.{tier}.{period}_eft")
            _add_candidate(generated, f"g1.{tier}.{period}_ip_90p")
            _add_candidate(generated, f"g1.{tier}.{period}_ip_95p.acq")
    return sorted(generated)


def generate_matrix_candidates(
    preset: str = "compact",
    extra_tokens: Iterable[str] = (),
) -> list[str]:
    """Generate a deduplicated 4-axis SKU candidate list from known naming rules.

    Presets:
      - ``compact``: high-signal cross-product covering observed Play & catalog families.
      - ``wide``: deep sweep including day/week trials, extra discount percentages, and channels.
    """
    if preset not in ("compact", "wide"):
        raise ValueError(f"Unsupported preset {preset!r}; expected 'compact' or 'wide'")

    validated_extras: list[str] = []
    for raw_token in extra_tokens:
        if not isinstance(raw_token, str):
            raise ValueError("Seed token must be a string")
        token = raw_token.strip().lower()
        if token.startswith("g1."):
            if not _SKU_RE.fullmatch(token):
                raise ValueError(f"Invalid seed SKU {raw_token!r}")
            validated_extras.append(token)
        else:
            if not _SEGMENT_RE.fullmatch(token):
                raise ValueError(f"Invalid seed token {raw_token!r}")
            validated_extras.append(token)

    is_wide = preset == "wide"
    eft_periods = EFT_PERIODS_WIDE if is_wide else EFT_PERIODS_COMPACT
    intro_periods = INTRO_PERIODS_WIDE if is_wide else INTRO_PERIODS_COMPACT
    intro_discounts = INTRO_DISCOUNTS_WIDE if is_wide else INTRO_DISCOUNTS_COMPACT
    channels = CHANNEL_SUFFIXES_WIDE if is_wide else CHANNEL_SUFFIXES_COMPACT
    short_eft = ("1month", "3months", "6months", "12months")

    generated: set[str] = set(ADDON_SKUS)

    # 1. Capacity bases & channels
    base_channels = channels if is_wide else ("", ".annual", ".v2", ".subs_variant")
    for cap in BASE_CAPACITIES:
        for suffix in base_channels:
            _add_candidate(generated, f"g1.{cap}{suffix}")
        for period in (eft_periods if is_wide else short_eft):
            _add_candidate(generated, f"g1.{cap}.{period}_eft")

    # 2. Capacity.ai + AI Pro/Plus/Ultra prefixed families
    ai_caps = BASE_CAPACITIES if is_wide else AI_CAPACITIES
    for cap in ai_caps:
        for suffix in (channels if is_wide else ("", ".annual", ".subs_variant")):
            _add_candidate(generated, f"g1.{cap}.ai{suffix}")
            _add_candidate(generated, f"g1.ai.{cap}{suffix}")
            _add_candidate(generated, f"g1.gemini.{cap}{suffix}")
        for period in eft_periods:
            _add_candidate(generated, f"g1.{cap}.ai.{period}_eft")
        for period in (eft_periods if is_wide else short_eft):
            _add_candidate(generated, f"g1.ai.{cap}.{period}_eft")
            _add_candidate(generated, f"g1.gemini.{cap}.{period}_eft")

    # 3. Tier names (ai, pro, plus, ultra, gemini, premium)
    for tier in TIER_NAMES:
        for suffix in (channels if is_wide else ("", ".annual", ".subs_variant")):
            candidate = f"g1.{tier}{suffix}"
            if _SKU_RE.fullmatch(candidate):
                generated.add(candidate)
    for sub in ("pro", "plus", "ultra"):
        for suffix in ("", ".annual", ".subs_variant"):
            _add_candidate(generated, f"g1.ai.{sub}{suffix}")
    for cap in ("2tb", "5tb", "20tb", "30tb"):
        for suffix in ("", ".annual", ".subs_variant"):
            _add_candidate(generated, f"g1.ultra.{cap}{suffix}")

    # 4. Play promotional family
    _add_candidate(generated, "g1.play")
    for sub in (
        "ai", "pro", "plus", "ultra", "home", "health", "helium",
        "ai.pro", "ai.plus", "ai.ultra", "2tb.ai", "2tb.ai.student",
        *BASE_CAPACITIES,
    ):
        _add_candidate(generated, f"g1.play.{sub}")
        if is_wide and sub not in ("ai.pro", "ai.plus", "ai.ultra", "2tb.ai", "2tb.ai.student"):
            _add_candidate(generated, f"g1.play.{sub}.subs_variant")
            _add_candidate(generated, f"g1.play.{sub}.student")
    for cap in AI_CAPACITIES:
        for pmonth in PLAY_MONTH_PERIODS:
            _add_candidate(generated, f"g1.play.{cap}.{pmonth}")
            if is_wide:
                _add_candidate(generated, f"g1.play.{cap}.ai.{pmonth}")

    # 5. Intro-price discounts (_ip_XXp and _ip_XXp.acq)
    intro_bases = (
        BASE_CAPACITIES if is_wide else ("30gb", "100gb", "200gb", "helium", "2tb", "5tb", "10tb", "20tb", "30tb")
    )
    for base in intro_bases:
        for period in intro_periods:
            for pct in intro_discounts:
                _add_candidate(generated, f"g1.{base}.{period}_ip_{pct}")
                _add_candidate(generated, f"g1.{base}.{period}_ip_{pct}.acq")
    for cap in ("2tb", "5tb", "20tb", "30tb"):
        for period in intro_periods:
            for pct in intro_discounts:
                _add_candidate(generated, f"g1.{cap}.ai.{period}_ip_{pct}")
                _add_candidate(generated, f"g1.{cap}.ai.{period}_ip_{pct}.acq")

    # 6. Dynamic seed tokens discovered from static APK extraction or returned tags
    for token in validated_extras:
        if token.startswith("g1."):
            _add_candidate(generated, token)
            continue
        if len(token) >= 3:
            _add_candidate(generated, f"g1.{token}")
        for suffix in (".annual", ".subs_variant", ".student"):
            _add_candidate(generated, f"g1.{token}{suffix}")
        for period in short_eft:
            _add_candidate(generated, f"g1.{token}.{period}_eft")
        for tier in ("play", "ai", "play.ai"):
            _add_candidate(generated, f"g1.{tier}.{token}")

    return sorted(generated)


def extract_skus_from_bytes(data: bytes) -> list[str]:
    """Extract syntactically valid ``g1.*`` product IDs from raw bytes offline."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("Input must be bytes")
    found: set[str] = set()
    for match in _BINARY_SKU_RE.finditer(data):
        candidate = match.group(0).decode("ascii", "ignore")
        if _SKU_RE.fullmatch(candidate):
            found.add(candidate)
    return sorted(found)


def _extract_from_zip_stream(
    stream: io.BytesIO | Path,
    *,
    depth: int = 0,
    total_budget: list[int] | None = None,
) -> set[str]:
    if depth > MAX_ZIP_DEPTH:
        return set()
    if total_budget is None:
        total_budget = [MAX_ZIP_TOTAL_BYTES]
    found: set[str] = set()
    with zipfile.ZipFile(stream) as archive:
        infos = archive.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError("Archive exceeds maximum supported entry count")
        for info in infos:
            if info.is_dir():
                continue
            name_lower = info.filename.lower()
            suffix = Path(name_lower).suffix
            if suffix in _SKIP_BINARY_EXTENSIONS:
                continue
            is_nested_zip = suffix in _ZIP_EXTENSIONS
            should_scan = (
                is_nested_zip
                or suffix in _EXTRACT_TEXT_EXTENSIONS
                or name_lower.endswith("classes.dex")
                or "/res/" in name_lower
                or "/assets/" in name_lower
                or name_lower.startswith(("res/", "assets/", "classes"))
            )
            if not should_scan or info.file_size <= 0 or info.file_size > MAX_EXTRACT_FILE_BYTES:
                continue
            if total_budget[0] < info.file_size:
                break
            payload = archive.read(info)
            total_budget[0] -= len(payload)
            if is_nested_zip and depth < MAX_ZIP_DEPTH:
                try:
                    found.update(
                        _extract_from_zip_stream(
                            io.BytesIO(payload),
                            depth=depth + 1,
                            total_budget=total_budget,
                        )
                    )
                except zipfile.BadZipFile:
                    pass
            else:
                found.update(extract_skus_from_bytes(payload))
    return found


def extract_skus_from_path(path: Path) -> list[str]:
    """Scan local APK/ZIP/DEX/JS files or directories for ``g1.*`` strings offline.

    This reads only explicit local files on disk (for example an exported APK or
    web bundle) and never accesses Android device databases.
    """
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(f"Path not found: {target}")
    found: set[str] = set()
    files = [target] if target.is_file() else [p for p in target.rglob("*") if p.is_file()]
    for file_path in files:
        if file_path.suffix.lower() in _ZIP_EXTENSIONS:
            found.update(_extract_from_zip_stream(file_path))
            continue
        size = file_path.stat().st_size
        if size <= 0 or size > MAX_EXTRACT_FILE_BYTES:
            continue
        found.update(extract_skus_from_bytes(file_path.read_bytes()))
    return sorted(found)


def extract_seed_tokens(skus: Iterable[str]) -> list[str]:
    """Derive unfamiliar naming segments from observed SKUs for closed-loop expansion."""
    tokens: set[str] = set()
    for sku in skus:
        if not isinstance(sku, str) or not _SKU_RE.fullmatch(sku):
            continue
        for seg in sku[3:].split("."):
            if not _SEGMENT_RE.fullmatch(seg) or _GENERIC_SEGMENT_RE.fullmatch(seg):
                continue
            tokens.add(seg)
    return sorted(tokens)


def load_catalog_skus(catalog_path: Path = DEFAULT_CATALOG_PATH) -> dict[str, set[str]]:
    """Return grouped SKU sets loaded from assets/catalog/sku_catalog.json."""
    data = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    pro_trials = set(data.get("pro_trials", {}).get("products", []))
    other: set[str] = set()
    plan_a = data.get("plan_a", {})
    for key in ("base", "gmail_addon", "ultra"):
        val = plan_a.get(key)
        if isinstance(val, str):
            other.add(val)
    ultra = data.get("ultra_monthly", {}).get("products", {})
    if isinstance(ultra, Mapping):
        for val in ultra.values():
            if isinstance(val, str):
                other.add(val)
    legacy = data.get("legacy_queries", {})
    if isinstance(legacy, Mapping):
        for val in legacy.values():
            if isinstance(val, list):
                other.update(item for item in val if isinstance(item, str))
    ref_products = data.get("reference_catalog", {}).get("products", {})
    if isinstance(ref_products, Mapping):
        other.update(key for key in ref_products if isinstance(key, str))
    return {"pro_trials": pro_trials, "other_catalog": other - pro_trials, "all": pro_trials | other}


def partition_catalog_diff(
    skus: Iterable[str],
    catalog_path: Path = DEFAULT_CATALOG_PATH,
) -> dict[str, list[str]]:
    """Classify candidate/discovered SKUs against the shared catalog."""
    catalog = load_catalog_skus(catalog_path)
    unique = sorted({s for s in skus if isinstance(s, str) and _SKU_RE.fullmatch(s)})
    return {
        "in_pro_trials": [s for s in unique if s in catalog["pro_trials"]],
        "in_catalog_other": [s for s in unique if s in catalog["other_catalog"]],
        "net_new": [s for s in unique if s not in catalog["all"]],
    }


def _price_micros(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("Invalid price")
    if isinstance(value, int):
        amount = value
    elif isinstance(value, str) and value.isascii() and value.isdecimal():
        amount = int(value)
    else:
        raise ValueError("Price must be an integer in micros")
    if amount < 0:
        raise ValueError("Price cannot be negative")
    return amount


def _optional_int(value: Any, *, default: int | None = None) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError("Invalid integer metadata")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    raise ValueError("Invalid numeric metadata")


def _clean_tags(raw_tags: Any) -> list[str]:
    if raw_tags is None:
        return []
    if isinstance(raw_tags, str):
        parts = [part.strip().lower() for part in raw_tags.split(",") if part.strip()]
    elif isinstance(raw_tags, (list, tuple)):
        parts = [str(part).strip().lower() for part in raw_tags if isinstance(part, str) and part.strip()]
    else:
        return []
    return sorted({part for part in parts if _TAG_RE.fullmatch(part)})


def _clean_title(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.split()).strip()
    # Defensive guard: never echo anything resembling an email or token field.
    if not cleaned or "@" in cleaned or len(cleaned) > 120:
        return ""
    return cleaned


def _normalize_phase(raw_phase: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw_phase, Mapping):
        raise ValueError("Phase must be a mapping")
    micros_raw = raw_phase.get("price_amount_micros", raw_phase.get("micros"))
    micros = _price_micros(micros_raw)
    currency = raw_phase.get("currency", raw_phase.get("cur"))
    if not isinstance(currency, str) or not _CURRENCY_RE.fullmatch(currency):
        raise ValueError("Invalid currency")
    period = raw_phase.get("billing_period", raw_phase.get("period"))
    if not isinstance(period, str) or not _PERIOD_RE.fullmatch(period):
        raise ValueError("Invalid billing period")
    cycles = _optional_int(raw_phase.get("billing_cycle_count", raw_phase.get("cycles")))
    recurrence = _optional_int(raw_phase.get("recurrence_mode"))
    return {
        "price_amount_micros": str(micros),
        "currency": currency,
        "billing_period": period,
        "billing_cycle_count": cycles,
        "recurrence_mode": recurrence,
    }


def classify_offer(phases: list[Mapping[str, Any]], offer_id: str) -> str:
    """Classify normalized offer phases into trial, intro, or base."""
    if not phases:
        raise ValueError("At least one pricing phase is required")
    first_free = str(phases[0].get("price_amount_micros")) == "0"
    if len(phases) > 1 and first_free:
        return "trial"
    if first_free and len(phases) == 1:
        return "trial"
    if offer_id and len(phases) > 1:
        return "intro"
    return "base"


def normalize_offer(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a single-phase or multi-phase offer while stripping secrets/tokens.

    Supports both ``sku_check_core`` JSON payloads and raw BillingClient offer
    dicts (containing ``product``, ``id``, ``phases``). Never returns tokens or
    account identifiers, and never claims eligibility or subscription activation.
    """
    if not isinstance(raw, Mapping):
        raise ValueError("Offer must be a mapping")
    sku = raw.get("product", raw.get("sku"))
    if not isinstance(sku, str) or not _SKU_RE.fullmatch(sku):
        raise ValueError("Invalid SKU")

    raw_offer_id = raw.get("offer_id", raw.get("id", ""))
    if raw_offer_id is None or raw_offer_id == "null" or raw_offer_id == "None":
        offer_id = ""
    elif not isinstance(raw_offer_id, str):
        raise ValueError("Invalid offer ID")
    elif raw_offer_id == "":
        offer_id = ""
    elif not _OFFER_ID_RE.fullmatch(raw_offer_id):
        raise ValueError("Invalid offer ID")
    else:
        offer_id = raw_offer_id

    raw_base_plan = raw.get("base_plan_id", "")
    if raw_base_plan in (None, ""):
        base_plan_id = ""
    elif isinstance(raw_base_plan, str) and _OFFER_ID_RE.fullmatch(raw_base_plan):
        base_plan_id = raw_base_plan
    else:
        raise ValueError("Invalid base plan ID")

    supplied_phases = raw.get("phases")
    if supplied_phases is not None:
        if not isinstance(supplied_phases, list) or not 1 <= len(supplied_phases) <= MAX_PHASES:
            raise ValueError("Invalid phases list")
        phases = [_normalize_phase(ph) for ph in supplied_phases]
    else:
        phases = [_normalize_phase({
            "price_amount_micros": raw.get("micros"),
            "currency": raw.get("currency", raw.get("cur")),
            "billing_period": raw.get("billing_period", raw.get("period", "P1M")),
            "billing_cycle_count": raw.get("billing_cycle_count", raw.get("cycles")),
            "recurrence_mode": raw.get("recurrence_mode"),
        })]

    return {
        "sku": sku,
        "base_plan_id": base_plan_id,
        "offer_id": offer_id,
        "title": _clean_title(raw.get("title")),
        "tags": _clean_tags(raw.get("tags")),
        "kind": classify_offer(phases, offer_id),
        "phases": phases,
        "eligibility_verified": False,
        "subscription_active_verified": False,
    }


def summarize_offer(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Keep a narrow metadata allowlist: never return tokens or account data.

    The summarized first-phase amount is not a claim about total subscription
    cost, eligibility, free-trial duration, or activation.
    """
    if not isinstance(raw, Mapping):
        raise ValueError("Offer must be a mapping")
    sku = raw.get("product", raw.get("sku"))
    if not isinstance(sku, str) or not _SKU_RE.fullmatch(sku):
        raise ValueError("Invalid SKU")
    price = _price_micros(raw.get("micros"))
    currency = raw.get("currency", "UNKNOWN")
    if currency != "UNKNOWN" and (
        not isinstance(currency, str) or not _CURRENCY_RE.fullmatch(currency)
    ):
        raise ValueError("Invalid currency")
    offer_id = raw.get("offerId", raw.get("id", ""))
    if not isinstance(offer_id, str) or (offer_id and not _OFFER_ID_RE.fullmatch(offer_id)):
        raise ValueError("Invalid offer ID")
    return {
        "sku": sku,
        "offer_id": offer_id,
        "first_phase_price_micros": price,
        "currency": currency,
        "first_phase_zero_price": price == 0,
        "eligibility_verified": False,
        "subscription_active_verified": False,
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--candidates", action="store_true", help="Generate baseline offline SKU candidates")
    modes.add_argument(
        "--matrix",
        choices=("compact", "wide"),
        help="Generate expanded 4-axis offline SKU candidates",
    )
    modes.add_argument(
        "--extract-apk",
        type=Path,
        help="Extract g1.* SKU strings from local APK/ZIP/DEX/JS file or folder",
    )
    modes.add_argument("--input", type=Path, help="JSON list of offer metadata to sanitize")
    modes.add_argument("--normalize", type=Path, help="JSON file or list of offers to full-phase normalize")
    parser.add_argument(
        "--seed",
        action="append",
        default=[],
        help="Additional SKU or segment token to expand when used with --matrix",
    )
    parser.add_argument(
        "--diff-catalog",
        action="store_true",
        help="Show breakdown against assets/catalog/sku_catalog.json",
    )
    args = parser.parse_args(argv)

    if args.candidates:
        output: Any = generate_candidates()
        if args.diff_catalog:
            output = {"candidates": output, "catalog_diff": partition_catalog_diff(output)}
    elif args.matrix:
        seeds = list(args.seed)
        output = generate_matrix_candidates(preset=args.matrix, extra_tokens=seeds)
        if args.diff_catalog:
            output = {"preset": args.matrix, "count": len(output),
                      "catalog_diff": partition_catalog_diff(output), "candidates": output}
    elif args.extract_apk is not None:
        skus = extract_skus_from_path(args.extract_apk)
        tokens = extract_seed_tokens(skus)
        output = {
            "source": args.extract_apk.name,
            "extracted_skus": skus,
            "seed_tokens": tokens,
        }
        if args.diff_catalog:
            output["catalog_diff"] = partition_catalog_diff(skus)
    elif args.normalize is not None:
        source = json.loads(args.normalize.read_text(encoding="utf-8"))
        rows = source.get("offers", source.get("items")) if isinstance(source, Mapping) else source
        if not isinstance(rows, list):
            parser.error("Normalize input must be a JSON list or contain 'offers'/'items'")
        output = [normalize_offer(row) for row in rows if isinstance(row, Mapping)]
    else:
        with args.input.open(encoding="utf-8") as stream:
            source = json.load(stream)
        if not isinstance(source, list):
            parser.error("Input must be a JSON list")
        output = [summarize_offer(row) for row in source]
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
