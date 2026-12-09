#!/usr/bin/env python3
"""Read-only batch SKU research scanner and multi-region comparator.

Wraps sku_check_runner.check_skus() in bounded batches of at most 10 SKUs,
classifies trial / intro-price / base offers across regions, diffs against
assets/catalog/sku_catalog.json, and emits strictly token-free reports.

Safety contract:
- Uses only the read-only BillingClient query path (no checkout, no billing flow).
- Never accesses private Google Play databases or user account credentials.
- Never prints or writes offer tokens, purchase tokens, emails, or raw serials.
- Treated purely as unverified research metadata (eligibility_verified=False).
"""
from __future__ import annotations

import argparse
import inspect
import json
import re
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import sku_research  # noqa: E402

MAX_BATCH_SIZE = 10
SERIAL_RE = re.compile(r"^[A-Za-z0-9._:-]{1,90}$")
REGION_TAG_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
OBSERVATION_STATUSES = frozenset({"observed", "no_offers", "not_returned", "unusable_metadata"})
FATAL_STATUSES = frozenset({"device_not_ready", "billing_unavailable", "timeout", "query_error", "cancelled"})


def mask_serial(serial: str) -> str:
    """Mask device serial / ADB port before writing any research output."""
    text = str(serial or "").strip()
    if not text:
        return ""
    if ":" in text:
        return text.rpartition(":")[0] + ":****"
    return (text[:4] + "****") if len(text) > 4 else "****"


def chunk_skus(skus: Iterable[str], batch_size: int = MAX_BATCH_SIZE) -> list[list[str]]:
    """Validate, deduplicate, and split SKUs into bounded BillingClient batches."""
    if not 1 <= batch_size <= MAX_BATCH_SIZE:
        raise ValueError(f"batch_size must be between 1 and {MAX_BATCH_SIZE}")
    unique: list[str] = []
    seen: set[str] = set()
    for raw in skus:
        if not isinstance(raw, str):
            raise ValueError("Candidate SKU must be a string")
        sku = raw.strip()
        if not sku_research._SKU_RE.fullmatch(sku):
            raise ValueError(f"Invalid SKU format: {raw!r}")
        if sku not in seen:
            seen.add(sku)
            unique.append(sku)
    if not unique:
        raise ValueError("At least one valid SKU is required")
    return [unique[idx:idx + batch_size] for idx in range(0, len(unique), batch_size)]


def _invoke_check(
    check_fn: Callable[..., dict[str, Any]],
    serial: str,
    batch: list[str],
    per_batch_timeout: int,
) -> dict[str, Any]:
    sig = inspect.signature(check_fn)
    if "timeout" in sig.parameters:
        return check_fn(serial, batch, timeout=per_batch_timeout)
    return check_fn(serial, batch)


def scan_candidates_in_batches(
    serial: str,
    candidates: Iterable[str],
    *,
    region_tag: str = "",
    delay_seconds: float = 0.4,
    per_batch_timeout: int = 25,
    check_fn: Callable[..., dict[str, Any]] | None = None,
    delay_fn: Callable[[float], Any] = time.sleep,
    catalog_path: Path = sku_research.DEFAULT_CATALOG_PATH,
) -> dict[str, Any]:
    """Query candidate SKUs via bounded read-only batches of <= 10 SKUs.

    Aborts cleanly on device/billing/timeout errors without dropping completed
    batches, and reports exact catalog diffs and normalized phase metadata.
    """
    if not isinstance(serial, str) or not SERIAL_RE.fullmatch(serial):
        raise ValueError("Invalid device serial")
    clean_tag = region_tag.strip().upper()
    if clean_tag and not REGION_TAG_RE.fullmatch(clean_tag):
        raise ValueError(f"Invalid region tag: {region_tag!r}")
    if delay_seconds < 0:
        raise ValueError("delay_seconds must be non-negative")

    batches = chunk_skus(candidates, MAX_BATCH_SIZE)
    total_candidates = sum(len(batch) for batch in batches)

    if check_fn is None:
        import sku_check_runner
        check_fn = sku_check_runner.check_skus

    items: list[dict[str, Any]] = []
    seen_offer_keys: set[tuple[str, str, str]] = set()
    observed_skus: set[str] = set()
    no_offer_skus: set[str] = set()
    missing_skus: set[str] = set()
    unusable_skus: set[str] = set()
    batches_completed = 0
    aborted_status: str | None = None
    truncated = False

    for index, batch in enumerate(batches):
        result = _invoke_check(check_fn, serial, batch, per_batch_timeout)
        status = result.get("status") if isinstance(result, Mapping) else None
        if status not in OBSERVATION_STATUSES:
            aborted_status = status if status in FATAL_STATUSES else "query_error"
            break

        batches_completed += 1
        truncated |= result.get("truncated") is True

        for raw_item in result.get("items") or ():
            if not isinstance(raw_item, Mapping):
                continue
            normalized = sku_research.normalize_offer(raw_item)
            observed_skus.add(normalized["sku"])
            key = (normalized["sku"], normalized["base_plan_id"], normalized["offer_id"])
            if key not in seen_offer_keys:
                seen_offer_keys.add(key)
                items.append(normalized)

        no_offer_skus.update(
            s for s in (result.get("no_offer_skus") or ())
            if isinstance(s, str) and s in batch
        )
        missing_skus.update(
            s for s in (result.get("missing_skus") or ())
            if isinstance(s, str) and s in batch
        )
        unusable_skus.update(
            s for s in (result.get("unusable_skus") or ())
            if isinstance(s, str) and s in batch
        )

        if delay_seconds > 0 and index + 1 < len(batches):
            delay_fn(delay_seconds)

    # An SKU that yielded valid offers in one item is considered observed even if
    # another item was marked unusable; missing/no-offer sets remain explicit.
    no_offer_skus -= observed_skus
    missing_skus -= (observed_skus | no_offer_skus)

    trial_skus = sorted({item["sku"] for item in items if item["kind"] == "trial"})
    intro_skus = sorted({item["sku"] for item in items if item["kind"] == "intro"})
    base_skus = sorted({item["sku"] for item in items if item["kind"] == "base"})
    catalog_diff = sku_research.partition_catalog_diff(observed_skus, catalog_path=catalog_path)
    net_new_set = set(catalog_diff["net_new"])

    if aborted_status is None:
        if items:
            overall_status = "observed"
        elif unusable_skus:
            overall_status = "unusable_metadata"
        elif no_offer_skus:
            overall_status = "no_offers"
        else:
            overall_status = "not_returned"
    else:
        overall_status = aborted_status

    return {
        "status": overall_status,
        "completed": aborted_status is None,
        "aborted_status": aborted_status,
        "region": clean_tag or "UNSET",
        "device_hint": mask_serial(serial),
        "scanned_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "candidates_total": total_candidates,
        "batches_total": len(batches),
        "batches_completed": batches_completed,
        "truncated": truncated,
        "account_binding_verified": False,
        "eligibility_verified": False,
        "subscription_active_verified": False,
        "summary": {
            "observed_sku_count": len(observed_skus),
            "offer_count": len(items),
            "trial_sku_count": len(trial_skus),
            "intro_sku_count": len(intro_skus),
            "base_sku_count": len(base_skus),
            "no_offer_sku_count": len(no_offer_skus),
            "missing_sku_count": len(missing_skus),
            "unusable_sku_count": len(unusable_skus),
        },
        "catalog_diff": catalog_diff,
        "net_new_trial_skus": [s for s in trial_skus if s in net_new_set],
        "net_new_intro_skus": [s for s in intro_skus if s in net_new_set],
        "net_new_base_skus": [s for s in base_skus if s in net_new_set],
        "seed_tokens_discovered": sku_research.extract_seed_tokens(observed_skus | no_offer_skus),
        "no_offer_skus": sorted(no_offer_skus),
        "missing_skus": sorted(missing_skus),
        "unusable_skus": sorted(unusable_skus),
        "items": items,
    }


def _format_micros(micros: str, currency: str) -> str:
    amount = (Decimal(micros) / Decimal("1000000")).normalize()
    text = format(amount, "f")
    if "." in text:
        whole, frac = text.split(".", 1)
        if len(frac) == 1:
            frac += "0"
        text = f"{whole}.{frac}"
    else:
        text = f"{text}.00"
    return f"{text} {currency}"


def format_offer_summary(item: Mapping[str, Any]) -> str:
    """Render concise phase summary (never exposes tokens or eligibility claims)."""
    phases = item.get("phases") or ()
    if not phases:
        return "-"
    first = phases[0]
    first_price = _format_micros(first["price_amount_micros"], first["currency"])
    first_period = first["billing_period"]
    if len(phases) == 1:
        return f"{first_price}/{first_period}"
    second = phases[1]
    next_price = _format_micros(second["price_amount_micros"], second["currency"])
    next_period = second["billing_period"]
    if first["price_amount_micros"] == "0":
        return f"0 {first_period} -> {next_price}/{next_period}"
    cycles = first.get("billing_cycle_count") or 1
    return f"{first_price}x{cycles}/{first_period} -> {next_price}/{next_period}"


def load_sanitized_scan(path: Path, *, region: str | None = None) -> dict[str, Any]:
    """Load a scan JSON (batch_scanner or external redacted dump) cleanly."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(payload, list):
        raw_items = payload
        tag = region or path.stem.upper()
        scanned_at = ""
    elif isinstance(payload, Mapping):
        raw_items = payload.get("items")
        if raw_items is None:
            raw_items = payload.get("offers", [])
        tag = region or str(payload.get("region") or payload.get("tag") or path.stem).upper()
        scanned_at = str(payload.get("scanned_at_utc") or payload.get("at") or "")
    else:
        raise ValueError(f"Unsupported scan file format: {path}")
    if not isinstance(raw_items, list):
        raise ValueError(f"Scan items must be a JSON list: {path}")

    items = [sku_research.normalize_offer(row) for row in raw_items if isinstance(row, Mapping)]
    return {
        "region": tag,
        "scanned_at_utc": scanned_at,
        "items": items,
    }


def merge_region_scans(
    region_reports: Mapping[str, Mapping[str, Any]],
    *,
    catalog_path: Path = sku_research.DEFAULT_CATALOG_PATH,
) -> dict[str, Any]:
    """Cross-tabulate sanitized offer rows across multiple region reports."""
    if not region_reports:
        raise ValueError("At least one region report is required")

    catalog = sku_research.load_catalog_skus(catalog_path)
    regions = list(region_reports.keys())
    trials: dict[tuple[str, str, str], dict[str, Any]] = {}
    intros: dict[tuple[str, str, str], dict[str, Any]] = {}
    bases: dict[tuple[str, str, str], dict[str, Any]] = {}
    region_stats: dict[str, dict[str, Any]] = {}

    all_observed: set[str] = set()
    for reg in regions:
        rep = region_reports[reg]
        items = rep.get("items") or ()
        reg_skus: set[str] = set()
        reg_trials = 0
        reg_intros = 0
        for item in items:
            sku = item["sku"]
            reg_skus.add(sku)
            all_observed.add(sku)
            key = (sku, item.get("base_plan_id", ""), item.get("offer_id", ""))
            bucket = trials if item["kind"] == "trial" else (intros if item["kind"] == "intro" else bases)
            if item["kind"] == "trial":
                reg_trials += 1
            elif item["kind"] == "intro":
                reg_intros += 1
            entry = bucket.setdefault(key, {
                "sku": sku,
                "base_plan_id": item.get("base_plan_id", ""),
                "offer_id": item.get("offer_id", ""),
                "title": item.get("title", ""),
                "tags": set(),
                "catalog_status": (
                    "in_pro_trials" if sku in catalog["pro_trials"]
                    else ("in_catalog_other" if sku in catalog["other_catalog"] else "NEW")
                ),
                "by_region": {},
            })
            if not entry["title"] and item.get("title"):
                entry["title"] = item["title"]
            entry["tags"].update(item.get("tags") or ())
            entry["by_region"][reg] = format_offer_summary(item)
        region_stats[reg] = {
            "sku_count": len(reg_skus),
            "trial_offer_count": reg_trials,
            "intro_offer_count": reg_intros,
            "new_sku_count": len(reg_skus - catalog["all"]),
            "scanned_at_utc": rep.get("scanned_at_utc", ""),
        }

    def _finalize(bucket: dict[tuple[str, str, str], dict[str, Any]]) -> list[dict[str, Any]]:
        rows = []
        for key in sorted(bucket):
            row = dict(bucket[key])
            row["tags"] = sorted(row["tags"])
            rows.append(row)
        return rows

    diff = sku_research.partition_catalog_diff(all_observed, catalog_path=catalog_path)
    return {
        "regions": regions,
        "region_stats": region_stats,
        "catalog_diff": diff,
        "trials": _finalize(trials),
        "intros": _finalize(intros),
        "bases": _finalize(bases),
        "seed_tokens_discovered": sku_research.extract_seed_tokens(all_observed),
        "account_binding_verified": False,
        "eligibility_verified": False,
        "subscription_active_verified": False,
    }


def render_comparison_markdown(merged: Mapping[str, Any]) -> str:
    """Render English-only Markdown matrix from merge_region_scans()."""
    regions: list[str] = list(merged["regions"])
    head_cols = " | ".join(regions)
    sep_cols = " | ".join("---" for _ in regions)

    lines = [
        "# Google One / AI SKU Research Matrix",
        "",
        "> Read-only metadata snapshot (`eligibility_verified=false`, `subscription_active_verified=false`).",
        "> A zero-price first phase does not establish account eligibility or free renewal terms.",
        "",
        "## Region Summary",
        "",
        "| Region | Observed SKUs | Free-Trial Offers | Intro-Price Offers | Net-New vs Catalog |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for reg in regions:
        st = merged["region_stats"][reg]
        lines.append(
            f"| {reg} | {st['sku_count']} | {st['trial_offer_count']} | "
            f"{st['intro_offer_count']} | {st['new_sku_count']} |"
        )

    def _append_section(title: str, note: str, rows: list[Mapping[str, Any]]) -> None:
        lines.extend(["", f"## {title}", "", f"> {note}", ""])
        if not rows:
            lines.append("_No offers observed in this category._")
            return
        lines.extend([
            f"| SKU | Catalog | Title | Offer ID | {head_cols} |",
            f"| --- | --- | --- | --- | {sep_cols} |",
        ])
        for row in rows:
            cells = " | ".join(row["by_region"].get(reg, "-") for reg in regions)
            title_cell = (row.get("title") or "-").replace("|", "/")
            bpid = row.get("base_plan_id") or ""
            oid = row.get("offer_id") or ""
            if bpid and oid:
                offer_cell = f"`{bpid}/{oid}`"
            elif oid:
                offer_cell = f"`{oid}`"
            elif bpid:
                offer_cell = f"`{bpid}`"
            else:
                offer_cell = "`-`"
            lines.append(
                f"| `{row['sku']}` | {row['catalog_status']} | {title_cell} | {offer_cell} | {cells} |"
            )

    _append_section(
        "1. Free-Trial Offers (Zero First Phase)",
        "Cell shows first free period followed by recurring renewal rate; `-` means absent in that region.",
        merged["trials"],
    )
    _append_section(
        "2. Intro-Price Offers (Paid First Phase)",
        "Warning: intro-price SKUs charge immediately at discounted first-phase pricing; do not add to Pro trial list.",
        merged["intros"],
    )
    _append_section(
        "3. Base / Paid Offers",
        "Standard non-promotional recurring phases returned by Google Play.",
        merged["bases"],
    )

    lines.extend([
        "",
        "## 4. Net-New SKUs vs assets/catalog/sku_catalog.json",
        "",
        f"Total net-new SKUs observed: **{len(merged['catalog_diff']['net_new'])}**",
        "",
    ])
    for sku in merged["catalog_diff"]["net_new"]:
        lines.append(f"- `{sku}`")
    if merged.get("seed_tokens_discovered"):
        lines.extend([
            "",
            "Unfamiliar naming segments extracted for next discovery sweep: "
            + ", ".join(f"`{tok}`" for tok in merged["seed_tokens_discovered"]),
        ])
    lines.append("")
    return "\n".join(lines)


def _load_candidates_from_args(args: argparse.Namespace) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def _add_many(items: Iterable[str]) -> None:
        for item in items:
            if item not in seen:
                seen.add(item)
                candidates.append(item)

    seeds = list(args.seed or [])
    if args.apk is not None:
        extracted = sku_research.extract_skus_from_path(args.apk)
        _add_many(extracted)
        seeds.extend(sku_research.extract_seed_tokens(extracted))
    if args.preset:
        _add_many(sku_research.generate_matrix_candidates(preset=args.preset, extra_tokens=seeds))
    if args.candidates_file is not None:
        text = args.candidates_file.read_text(encoding="utf-8")
        if args.candidates_file.suffix.lower() == ".json":
            raw = json.loads(text)
            if isinstance(raw, Mapping):
                raw = raw.get("candidates", [])
            if not isinstance(raw, list):
                raise ValueError("Candidates JSON must be a list or contain 'candidates'")
            _add_many(str(item).strip() for item in raw)
        else:
            _add_many(
                line.strip() for line in text.splitlines()
                if line.strip() and not line.strip().startswith("#")
            )
    if args.candidate:
        _add_many(args.candidate)
    if not candidates:
        raise ValueError("Provide at least one of --preset, --apk, --candidates-file, or --candidate")
    return candidates


def _parse_region_spec(spec: str) -> tuple[str | None, Path]:
    if "=" in spec:
        region, _, raw_path = spec.partition("=")
        if REGION_TAG_RE.fullmatch(region.strip()):
            return region.strip().upper(), Path(raw_path.strip())
    return None, Path(spec.strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--serial", help="Connected ADB device serial for read-only batch scanning")
    modes.add_argument(
        "--compare",
        nargs="+",
        metavar="REGION=JSON_PATH",
        help="Merge multiple sanitized scan JSON reports into a cross-region summary",
    )

    parser.add_argument("--preset", choices=("compact", "wide"), help="Candidate generator preset")
    parser.add_argument("--apk", type=Path, help="Local APK/ZIP/DEX/JS file or folder to extract SKUs from")
    parser.add_argument("--candidates-file", type=Path, help="JSON list or line-delimited SKU file")
    parser.add_argument("--candidate", action="append", default=[], help="Explicit candidate SKU")
    parser.add_argument("--seed", action="append", default=[], help="Extra naming token for --preset")
    parser.add_argument("--tag", default="", help="Region label stored in report (e.g., US, GB, TR)")
    parser.add_argument("--delay", type=float, default=0.4, help="Seconds to pause between 10-SKU batches")
    parser.add_argument("--timeout", type=int, default=25, help="Per-batch Frida query timeout in seconds")
    parser.add_argument("--out", type=Path, help="Optional output path for sanitized JSON report")
    parser.add_argument("--markdown", type=Path, help="Optional output path for Markdown summary")
    args = parser.parse_args(argv)

    if args.compare:
        loaded: dict[str, dict[str, Any]] = {}
        for spec in args.compare:
            reg, path = _parse_region_spec(spec)
            rep = load_sanitized_scan(path, region=reg)
            loaded[rep["region"]] = rep
        merged = merge_region_scans(loaded)
        md_text = render_comparison_markdown(merged)
        if args.out is not None:
            args.out.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        if args.markdown is not None:
            args.markdown.write_text(md_text, encoding="utf-8")
        else:
            print(md_text)
        return 0

    candidates = _load_candidates_from_args(args)
    report = scan_candidates_in_batches(
        args.serial,
        candidates,
        region_tag=args.tag,
        delay_seconds=args.delay,
        per_batch_timeout=args.timeout,
    )
    if args.out is not None:
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.markdown is not None:
        merged = merge_region_scans({report["region"]: report})
        args.markdown.write_text(render_comparison_markdown(merged), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["completed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
