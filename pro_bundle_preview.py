"""Experimental price comparison. Run with --serial DEVICE on a prepared device
with Google One open. No checkout, account selection or subscription changes.
"""
import argparse
from decimal import Decimal

from sku_check_core import render_result, sanitize_offers

# Research candidates only. Never feed this list into Pro trial checkout.
PRO = "g1.2tb.ai.18months_eft"
HOME = "g1.home_premium"
YOUTUBE = "g1.youtube_premium_individual_add_on"
CANDIDATES = (PRO, HOME, YOUTUBE)


def estimate(result):
    """Compare one exact trial with two unambiguous monthly base prices."""
    if (result.get("status") != "observed" or result.get("truncated")
            or result.get("unusable_skus")):
        raise ValueError("Incomplete scan. Check device and offer metadata.")
    rows = result["items"]
    selected = []
    for sku in CANDIDATES:
        matches = [r for r in rows if r["sku"] == sku and
                   (r["offer_id"] == "eft-18months" if sku == PRO else not r["offer_id"])]
        if len(matches) != 1:
            raise ValueError(f"Missing or ambiguous trial/base price for {sku}.")
        selected.append(matches[0]["phases"])
    pro, home, youtube = selected
    if [len(p) for p in selected] != [2, 1, 1]:
        raise ValueError("Unsupported pricing phases.")
    trial = pro[0]
    if (trial["price_amount_micros"] != "0" or trial["recurrence_mode"] != 2
            or trial["billing_cycle_count"] != 1
            or trial["billing_period"] not in ("P18M", "P1Y6M")):
        raise ValueError("Expected one free 18-month phase.")
    currency = trial["currency"]
    monthly = []
    for phases in selected:
        phase = phases[-1]
        amount = int(phase["price_amount_micros"])
        if (phase["currency"] != currency or phase["billing_period"] != "P1M"
                or phase["recurrence_mode"] != 1 or amount <= 0):
            raise ValueError("Expected paid monthly renewals in one currency.")
        monthly.append(Decimal(amount) / 1_000_000)
    return currency, sum(monthly[1:]), sum(monthly)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    args = parser.parse_args(argv)
    from sku_check_runner import check_skus

    print("READ ONLY | Home Advanced identity, account, eligibility and bundle support unverified.")
    result = check_skus(args.serial, list(CANDIDATES))
    if result.get("status") != "observed":
        print("No usable observation. Check that Google One is open on the selected device.")
        return 1
    clean = sanitize_offers(result["items"], list(CANDIDATES))
    print(render_result(clean))
    if result.get("truncated") or result.get("unusable_skus"):
        print("Incomplete scan. Estimate withheld.")
        return 1
    try:
        currency, addons, renewal = estimate(clean)
    except ValueError as exc:
        print(f"Estimate withheld: {exc}")
        return 1
    print("Estimate assuming both add-ons start immediately at base price and stay active.")
    print(f"Today and each month during trial: {addons:f} {currency}")
    print(f"18 months total: {addons * 18:f} {currency}")
    print(f"Monthly after trial at observed prices: {renewal:f} {currency}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
