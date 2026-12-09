# One-SKU / Play Billing research (isolated)

Status: **research branch**. Helpers in this directory are not imported by the production TUI or checkout flows. For the production bounded read-only explorer integrated into Step 1, see [usage](../../docs/SKU-EXPLORER.md). Live Play Billing behavior on real Android devices is separate from offline CI validation.

## Source and provenance

- Initial input: user-provided `one-sku-study.zip` (reviewed 2026-11-24). No explicit redistribution license was found, so no third-party binaries or code were copied into the repository.
- Extended taxonomy & multi-region findings (reviewed 2026-12-09): incorporates cross-region product-ID naming patterns (`g1.<cap>.<tier|period>_eft`, `g1.<cap>.<period>_ip_<pct>.acq`, `g1.play.<tier>`, `g1.play.helium`, `subs_variant`, add-ons) reimplemented cleanly in standard-library Python.

## Existing production architecture

- `ultra0.py`: shared ADB / Frida / Play Billing engine.
- `sku_check_core.py` & `sku_check_runner.py`: isolated, token-free `queryProductDetailsAsync` reader capped at 10 SKUs per call, backed by `assets/frida/sku_query_readonly.js` (zero `launchBillingFlow`, zero purchase-token access, zero private Play database access).
- `assets/catalog/sku_catalog.json`: shared catalog (`pro_trials.products` capped at 30 entries).
- `tui_core.py` / `tui.py`: presentation and per-stage checkout confirmation gates.

## Tools in this directory

### 1. Offline discovery & normalization (`sku_research.py`)

`sku_research.py` runs completely **offline** (no ADB, Frida, network, or private Android Play database reads):

1. `generate_candidates()` / `generate_matrix_candidates(preset="compact"|"wide", extra_tokens=...)`: generates deduplicated 4-axis SKU candidates covering standard capacities, `.ai`, `g1.ai.*`, `g1.gemini.*`, `g1.play.*`, `.annual`, `.subs_variant`, `.student`, `_eft` trials, and `_ip_<pct>[.acq]` intro offers.
2. `extract_skus_from_path(...)`: scans local exported APK / APKS / XAPK / DEX / JS bundles on disk for `g1.*` identifiers (handling long add-on IDs > 30 characters and deriving unfamiliar seed segments for feedback loops).
3. `normalize_offer(...)` & `summarize_offer(...)`: parses single-phase or multi-phase offer metadata, drops tokens/emails/account identifiers, classifies offers (`trial`, `intro`, or `base`), and preserves `eligibility_verified: false` and `subscription_active_verified: false`.
4. `partition_catalog_diff(...)`: separates candidates into `in_pro_trials`, `in_catalog_other`, and `net_new` against `assets/catalog/sku_catalog.json`.

### 2. Read-only batch scanner & cross-region comparator (`batch_scanner.py`)

`batch_scanner.py` wraps `sku_check_runner.check_skus()` sequentially in bounded batches of at most 10 SKUs per call (no `launchBillingFlow`, no `/data/data/com.android.vending/databases` grep, and device serials masked on output):

- **Batch read-only scan** on a connected emulator/device prepared by Step 1 (`--serial <adb-serial>`): combines `--preset`, `--apk`, `--seed`, or custom lists, tracks `observed`, `no_offer_skus`, `missing_skus`, and diffs net-new findings against `assets/catalog/sku_catalog.json`.
- **Cross-region comparison** (`--compare REGION=JSON ...`): merges sanitized JSON dumps (from `batch_scanner.py` or redacted offline snapshots) into a region-by-region Markdown matrix distinguishing **free trials** (`$0` first phase), **intro-price offers** (discounted **paid** first phase — never add these to `pro_trials.products`), and **base recurring plans**.

## Usage examples

Offline checks (Python 3.10+):

```sh
python research/one-sku-study/sku_research.py --candidates
python research/one-sku-study/sku_research.py --matrix compact --diff-catalog
python research/one-sku-study/sku_research.py --extract-apk path/to/GoogleOne.apk --diff-catalog
python research/one-sku-study/sku_research.py --normalize research/one-sku-study/sample-offers.json
python research/one-sku-study/batch_scanner.py --compare US=us_scan.json GB=gb_scan.json --markdown matrix.md
python -m unittest discover -s tests -p "test_one_sku_research.py" -v
```

Authorized read-only batch scan (device already verified via Step 1; still requires manual Google Play verification before any purchase):

```sh
python research/one-sku-study/batch_scanner.py --serial 127.0.0.1:16384 --preset compact --tag US --out us_scan.json
```

## Safety rules

1. **Never import or restore private Play DB readers** (`/data/data/com.android.vending/databases`) into runtime or production paths. Use local exported APKs for static string discovery instead.
2. **Never auto-add discovered SKUs to `assets/catalog/sku_catalog.json`** without auditing offer kind and regional terms. Intro-price SKUs (`*_ip_*`) charge real money on phase 1; `$0`-first-phase metadata still does not prove account eligibility or free renewal.
3. Preserve strict allowlisting: never commit unredacted reports, tokens, or account emails.

## Historical design archive

See [CHECK-SKU-DESIGN.md](CHECK-SKU-DESIGN.md) for the historical Step 1 UI architecture proposal and threat model. No real account, purchase, emulator, or live Play Store offer was executed for this offline research update.
