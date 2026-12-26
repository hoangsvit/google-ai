"""Dashboard-only review of Pro with YouTube and, when available, Home."""
import argparse
import json

from pro_bundle_preview import CANDIDATES, HOME, PRO, PRO_YOUTUBE, YOUTUBE, estimate
from pro_trial_stack import (
    CHANGED_MARKER, LAUNCHED_MARKER, NOT_OPENED_MARKER, SCAN_MARKER,
    _ACCOUNT_RE, _SERIAL_RE, _close_blocking_apps, _open_bridge, build_launch_message,
)
from sku_catalog import CATALOG
from sku_check_core import sanitize_offers
from ultra_checkout import approval_digest


class MissingOffer(ValueError):
    """Only fixed display labels may be shown in diagnostic output."""


def validated_items(items):
    """Require one supported combination in base-first order."""
    clean = sanitize_offers(items, list(CANDIDATES))
    products = tuple(row["sku"] for row in clean["items"])
    if products not in (CANDIDATES, PRO_YOUTUBE) or clean["items"] != items:
        raise ValueError("Invalid bundle")
    estimate(clean, products=products)
    return clean["items"]


def parse_review(output):
    lines = [line[len(SCAN_MARKER):] for line in output.splitlines() if line.startswith(SCAN_MARKER)]
    if len(lines) != 1:
        raise ValueError("Missing or duplicate review")
    return validated_items(json.loads(lines[0]))


def approval(items, serial, account):
    return approval_digest([serial, account.casefold(), validated_items(items)])


def select_bundle(rows):
    selected, public = [], []
    for sku in CANDIDATES:
        wanted = CATALOG.pro_bundle_offer if sku == PRO else ""
        matches = [r for r in rows if r["product"] == sku and
                   (r["id"] == wanted if wanted else r.get("is_base_plan") is True and r["id"] in ("", "null", None))]
        if sku == HOME and not matches and not any(r["product"] == HOME for r in rows):
            continue
        if len(matches) != 1:
            label = {PRO: "Pro 18-month trial", HOME: "Google Home", YOUTUBE: "YouTube Premium Individual"}[sku]
            reason = "multiple matching prices" if matches else "no matching offer returned"
            raise MissingOffer(f"{label}: {reason}. Check Google One. Eligibility is unknown.")
        row = matches[0]
        if row.get("base_plan") in (None, "", "null", "undefined"):
            raise ValueError("Missing base plan")
        token = row.get("token")
        if not isinstance(token, str) or not token.strip() or token in ("null", "undefined"):
            raise ValueError("Missing offer reference")
        selected.append(row)
        public.append({
            "sku": sku, "base_plan_id": row["base_plan"], "offer_id": wanted,
            "phases": [{
                "price_amount_micros": phase["micros"], "currency": phase["currency"],
                "billing_period": phase["period"], "billing_cycle_count": phase["cycles"],
                "recurrence_mode": phase["recurrence_mode"],
            } for phase in row["phases"]],
        })
    clean = sanitize_offers(public, list(CANDIDATES))
    if clean["unusable_skus"] or len(clean["items"]) != len(selected):
        raise ValueError("Invalid pricing metadata")
    return validated_items(clean["items"]), selected


def run(serial, account, *, approved=None, bridge_factory=_open_bridge, prepare=None):
    if not _SERIAL_RE.fullmatch(serial) or not _ACCOUNT_RE.fullmatch(account):
        print(NOT_OPENED_MARKER)
        return 1
    requested = False
    try:
        if prepare:
            prepare(serial)
        with bridge_factory(serial, account) as bridge:
            rows = bridge.query(list(CANDIDATES))
            # A missing Home SKU can flag the entire response as incomplete.
            # Only a fresh, complete pair query may supply the two-item quote.
            if bridge.query_incomplete and {r["product"] for r in rows} == set(PRO_YOUTUBE):
                rows = bridge.query(list(PRO_YOUTUBE))
                if {r["product"] for r in rows} != set(PRO_YOUTUBE):
                    raise ValueError("Unexpected pair response")
            public, selected = select_bundle(rows)
            if bridge.query_incomplete:
                raise ValueError("Incomplete scan")
            purchases = bridge.query_purchases()
            if not isinstance(purchases, list) or any(
                not isinstance(p, dict) or not isinstance(p.get("products"), list)
                or not p["products"] or set(p["products"]).intersection(r["sku"] for r in public)
                for p in purchases
            ):
                print(NOT_OPENED_MARKER)
                print("[X] Check existing or pending subscriptions in Google Play before continuing.")
                return 1
            if approved is None:
                print(SCAN_MARKER + json.dumps(public, ensure_ascii=True))
                return 0
            if approved != approval(public, serial, account):
                print(CHANGED_MARKER)
                return 2
            message = build_launch_message(selected)
            requested = True
            result = bridge.launch(message)
            code = result.get("code")
            if type(code) not in (int, str) or code not in (0, "0"):
                print("[X] Google Play did not confirm opening checkout. Check Android before retrying.")
                return 1
            print(LAUNCHED_MARKER)
            return 0
    except MissingOffer as exc:
        print(NOT_OPENED_MARKER)
        print(f"[X] {exc}")
        return 1
    except (Exception, SystemExit):
        if not requested:
            print(NOT_OPENED_MARKER)
            print("[X] Cannot verify the bundle. Check Google One, the Play profile and monthly prices.")
        else:
            print("[X] Checkout outcome unknown. Check Google Play before retrying.")
        return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--account", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--scan", action="store_true")
    mode.add_argument("--launch", action="store_true")
    parser.add_argument("--approved")
    args = parser.parse_args()
    if args.launch != (args.approved is not None) or (args.launch and not args.approved):
        parser.error("A launch requires a separate review approval.")
    return run(args.serial, args.account, approved=args.approved, prepare=_close_blocking_apps)


if __name__ == "__main__":
    raise SystemExit(main())
