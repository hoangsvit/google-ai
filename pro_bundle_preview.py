"""Experimental price comparison. Run with --serial DEVICE on a prepared device
with Google One open. No checkout, account selection or subscription changes.
"""
import argparse
from decimal import Decimal

from sku_catalog import CATALOG
from sku_check_core import render_result, sanitize_offers

CANDIDATES = CATALOG.pro_bundle
PRO, HOME, YOUTUBE = CANDIDATES
PRO_YOUTUBE = (PRO, YOUTUBE)


def estimate(result, *, products=CANDIDATES):
    """Compare one exact trial with the monthly add-ons in the requested quote."""
    if products not in (CANDIDATES, PRO_YOUTUBE):
        raise ValueError("Unsupported product combination.")
    if (result.get("status") != "observed" or result.get("truncated")
            or result.get("unusable_skus")):
        raise ValueError("Incomplete scan. Check device and offer metadata.")
    rows = result["items"]
    selected = []
    for sku in products:
        matches = [r for r in rows if r["sku"] == sku and
                   (r["offer_id"] == CATALOG.pro_bundle_offer if sku == PRO else not r["offer_id"])]
        if len(matches) != 1:
            raise ValueError(f"Missing or ambiguous trial/base price for {sku}.")
        selected.append(matches[0]["phases"])
    if [len(p) for p in selected] != [2] + [1] * (len(products) - 1):
        raise ValueError("Unsupported pricing phases.")
    trial = selected[0][0]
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
                or phase["recurrence_mode"] != 1 or phase.get("billing_cycle_count") != 0
                or amount <= 0):
            raise ValueError("Expected paid monthly renewals in one currency.")
        monthly.append(Decimal(amount) / 1_000_000)
    return currency, sum(monthly[1:]), sum(monthly)


def preview_metadata(result, products=CANDIDATES):
    """Keep only the queried products and validated phases across the CLI boundary."""
    clean = sanitize_offers(result["items"], list(products),
                            no_offer_skus=tuple(result.get("no_offer_skus", ())),
                            truncated=bool(result.get("truncated")))
    rejected = result.get("unusable_skus") or []
    if rejected:
        clean["unusable_skus"] = [sku for sku in CANDIDATES
                                  if sku in rejected or sku in clean["unusable_skus"]]
        clean["missing_skus"] = [sku for sku in clean["missing_skus"] if sku not in rejected]
    return clean


def format_preview(result, *, checkout_review=False):
    """Build the same token-free, read-only comparison for CLI and dashboard."""
    lines = ["Read only. Account, eligibility and bundle support unverified.",
             "The Home product is not verified as Advanced."]
    if result.get("status") != "observed":
        return False, "\n".join(lines + [render_result({"status": result.get("status")})])
    pair = checkout_review and tuple(row["sku"] for row in result["items"]) == PRO_YOUTUBE
    products = PRO_YOUTUBE if pair else CANDIDATES
    clean = preview_metadata(result, products)
    labels = {PRO: "Pro trial", HOME: "Google Home", YOUTUBE: "YouTube Premium Individual"}
    details = render_result(clean)
    for sku, label in labels.items():
        details = details.replace(f"SKU: {sku} ", f"\n{label}\nSKU: {sku} ")
    if checkout_review:
        lines[0] = "Google Play determines eligibility and whether these items can be combined."
        if pair:
            lines[1] = "Google Home is not included. Only Pro and YouTube Premium Individual will be requested."
        details = details.split("Play account for additional SKU results:")[0].strip()
        details = details.replace("SKU / PRODUCT / OFFER (PLAY ACCOUNT UNVERIFIED)", "Selected products and pricing phases")
    lines.append(details)
    if clean["truncated"] or clean["unusable_skus"]:
        return False, "\n".join(lines + ["Incomplete scan. Estimate withheld."])
    try:
        currency, addons, renewal = estimate(clean, products=products)
    except ValueError as exc:
        return False, "\n".join(lines + [f"Estimate withheld: {exc}"])
    lines[2:2] = [
        "Estimate assumes the listed add-ons start today at the displayed monthly prices.",
        f"Estimated monthly add-ons during trial: {addons:f} {currency}",
        f"Estimated 18-month total: {addons * 18:f} {currency}",
        f"Monthly after trial at observed prices: {renewal:f} {currency}",
    ]
    return True, "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    args = parser.parse_args(argv)
    from sku_check_runner import check_skus

    result = check_skus(args.serial, list(CANDIDATES))
    available, report = format_preview(result)
    print(report)
    return 0 if available else 1


if __name__ == "__main__":
    raise SystemExit(main())
