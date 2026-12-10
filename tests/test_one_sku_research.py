"""Offline regression checks for isolated One-SKU research helpers."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESEARCH_DIR = ROOT / "research" / "one-sku-study"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, RESEARCH_DIR / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sku_research = _load("sku_research", "sku_research.py")
batch_scanner = _load("batch_scanner", "batch_scanner.py")


class OneSkuResearchTests(unittest.TestCase):
    def test_candidate_generation_is_offline_and_unique(self):
        rows = sku_research.generate_candidates(("2tb.ai",), ("12months",))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows, sorted(set(rows)))
        self.assertIn("g1.2tb.ai.12months_eft", rows)

    def test_rejects_untrusted_candidate_components(self):
        with self.assertRaises(ValueError):
            sku_research.generate_candidates(("2tb.ai;rm -rf",), ("12months",))

    def test_rejects_oversized_combined_candidate(self):
        with self.assertRaises(ValueError):
            sku_research.generate_candidates(("a" * 64,), ("b" * 64,))

    def test_scrubs_tokens_and_account_identifiers(self):
        summary = sku_research.summarize_offer({
            "product": "g1.2tb.ai.12months_eft",
            "id": "example-offer",
            "micros": "0",
            "currency": "USD",
            "token": "SECRET",
            "purchaseToken": "SECRET",
            "account": "private@example.com",
            "card": "SECRET",
        })
        self.assertTrue(summary["first_phase_zero_price"])
        self.assertFalse(summary["eligibility_verified"])
        self.assertFalse(summary["subscription_active_verified"])
        self.assertEqual(
            set(summary),
            {"sku", "offer_id", "first_phase_price_micros", "currency",
             "first_phase_zero_price", "eligibility_verified",
             "subscription_active_verified"},
        )
        self.assertNotIn("SECRET", str(summary))
        self.assertNotIn("private@example.com", str(summary))

    def test_paid_first_phase_is_not_free(self):
        summary = sku_research.summarize_offer({
            "sku": "g1.ai.pro.3months_ip_90p",
            "offerId": "demo",
            "micros": 1990000,
            "currency": "USD",
        })
        self.assertFalse(summary["first_phase_zero_price"])
        self.assertEqual(summary["first_phase_price_micros"], 1990000)

    def test_rejects_non_string_offer_ids(self):
        for value in (None, False, 0, [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                sku_research.summarize_offer({
                    "sku": "g1.example", "micros": 0, "offerId": value
                })

    def test_rejects_invalid_prices_and_skus(self):
        for bad in (-1, True, "NaN", "1.5", None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    sku_research.summarize_offer({
                        "product": "g1.2tb.ai.12months_eft",
                        "micros": bad,
                    })
        with self.assertRaises(ValueError):
            sku_research.summarize_offer({
                "product": "not-a-sku", "micros": "0"
            })

    def test_matrix_generator_covers_catalog_and_extended_families(self):
        compact = sku_research.generate_matrix_candidates("compact", extra_tokens=("krypton", "go"))
        wide = sku_research.generate_matrix_candidates("wide")
        self.assertGreater(len(wide), len(compact))
        self.assertEqual(compact, sorted(set(compact)))
        for expected in (
            "g1.2tb.ai.15months_eft",
            "g1.play.2tb.ai.student",
            "g1.gemini.2tb.12months_eft",
            "g1.play.helium",
            "g1.20tb.3months_ip_75p.acq",
            "g1.2tb.subs_variant",
            "g1.youtube_premium_individual_add_on",
            "g1.krypton",
            "g1.play.krypton",
            "g1.go.annual",
        ):
            self.assertIn(expected, compact)
        self.assertNotIn("g1.ai", compact)
        self.assertNotIn("g1.go", compact)

        diff = sku_research.partition_catalog_diff(compact)
        catalog = sku_research.load_catalog_skus()
        self.assertEqual(set(diff["in_pro_trials"]), catalog["pro_trials"])
        self.assertEqual(set(diff["in_catalog_other"]), catalog["other_catalog"])
        self.assertGreater(len(diff["net_new"]), 400)

    def test_matrix_generator_rejects_invalid_seed_tokens(self):
        for bad in ("bad;token", "g1.x", "bad/slash"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sku_research.generate_matrix_candidates("compact", extra_tokens=(bad,))

    def test_extracts_long_and_nested_skus_from_local_apk_bundles(self):
        raw_dex = b"\x00header\x00g1.youtube_premium_individual_add_on\x00g1.play.helium\x00g1.x\x00"
        self.assertEqual(
            sku_research.extract_skus_from_bytes(raw_dex),
            ["g1.play.helium", "g1.youtube_premium_individual_add_on"],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            base_apk = io.BytesIO()
            with zipfile.ZipFile(base_apk, "w") as inner:
                inner.writestr("classes.dex", raw_dex)
                inner.writestr("assets/offers.js", b'const sku = "g1.krypton.3months_eft";')

            bundle = Path(tmpdir) / "google_one.apks"
            with zipfile.ZipFile(bundle, "w") as outer:
                outer.writestr("splits/base-master.apk", base_apk.getvalue())
                outer.writestr("res/raw/ignored.png", b"g1.should.still.stay.clean.png")

            extracted = sku_research.extract_skus_from_path(bundle)
            self.assertEqual(
                extracted,
                ["g1.krypton.3months_eft", "g1.play.helium", "g1.youtube_premium_individual_add_on"],
            )
            seeds = sku_research.extract_seed_tokens(extracted)
            self.assertEqual(seeds, ["helium", "krypton", "youtube_premium_individual_add_on"])

    def test_normalize_offer_supports_both_schemas_and_scrubs_secrets(self):
        external_row = {
            "product": "g1.2tb.ai.subs_variant",
            "title": "Google AI Pro (5 TB) (Google One)",
            "id": "6months-eft-ss-2026",
            "token": "SECRET-OFFER-TOKEN",
            "tags": "eft,genai,play,promotional",
            "phases": [
                {"micros": "0", "cur": "USD", "period": "P6M", "cycles": 1, "free": True},
                {"micros": "19990000", "cur": "USD", "period": "P1M", "cycles": 0, "free": False},
            ],
        }
        norm_trial = sku_research.normalize_offer(external_row)
        self.assertEqual(norm_trial["kind"], "trial")
        self.assertEqual(norm_trial["offer_id"], "6months-eft-ss-2026")
        self.assertEqual(norm_trial["tags"], ["eft", "genai", "play", "promotional"])
        self.assertEqual(len(norm_trial["phases"]), 2)
        self.assertFalse(norm_trial["eligibility_verified"])
        self.assertFalse(norm_trial["subscription_active_verified"])
        self.assertNotIn("SECRET-OFFER-TOKEN", str(norm_trial))

        runner_intro = {
            "sku": "g1.20tb.3months_ip_75p.acq",
            "base_plan_id": "monthly",
            "offer_id": "introprice",
            "title": "private@example.com",
            "phases": [
                {"price_amount_micros": "19990000", "currency": "GBP", "billing_period": "P1M", "billing_cycle_count": 3},
                {"price_amount_micros": "79990000", "currency": "GBP", "billing_period": "P1M", "billing_cycle_count": 0},
            ],
        }
        norm_intro = sku_research.normalize_offer(runner_intro)
        self.assertEqual(norm_intro["kind"], "intro")
        self.assertEqual(norm_intro["title"], "")
        self.assertEqual(norm_intro["base_plan_id"], "monthly")

        null_oid = sku_research.normalize_offer({
            "product": "g1.5tb",
            "id": "null",
            "phases": [{"micros": "1234000", "cur": "KWD", "period": "P1M", "cycles": 0}],
        })
        self.assertEqual(null_oid["kind"], "base")
        self.assertEqual(null_oid["offer_id"], "")
        self.assertEqual(batch_scanner.format_offer_summary(null_oid), "1.234 KWD/P1M")

    def test_batch_scanner_chunks_at_most_10_and_stops_cleanly_on_error(self):
        candidates = [f"g1.cand{i}.3months_eft" for i in range(15)] + ["g1.cand0.3months_eft"]
        candidates.append("g1.2tb.ai.15months_eft")  # in catalog pro_trials
        calls: list[list[str]] = []
        sleeps: list[float] = []

        def fake_check(serial: str, batch: list[str], timeout: int = 25):
            self.assertEqual(serial, "127.0.0.1:16384")
            self.assertLessEqual(len(batch), 10)
            calls.append(list(batch))
            if len(calls) == 1:
                return {
                    "status": "observed",
                    "items": [{
                        "sku": "g1.cand0.3months_eft",
                        "base_plan_id": "monthly",
                        "offer_id": "freetrial",
                        "token": "LEAKED-TOKEN",
                        "phases": [
                            {"price_amount_micros": "0", "currency": "USD", "billing_period": "P3M", "billing_cycle_count": 1},
                            {"price_amount_micros": "9990000", "currency": "USD", "billing_period": "P1M", "billing_cycle_count": 0},
                        ],
                    }],
                    "no_offer_skus": ["g1.cand1.3months_eft"],
                    "missing_skus": batch[2:],
                }
            return {
                "status": "observed",
                "items": [{
                    "sku": "g1.2tb.ai.15months_eft",
                    "base_plan_id": "monthly",
                    "offer_id": "freetrial",
                    "phases": [
                        {"price_amount_micros": "0", "currency": "USD", "billing_period": "P15M", "billing_cycle_count": 1},
                        {"price_amount_micros": "19990000", "currency": "USD", "billing_period": "P1M", "billing_cycle_count": 0},
                    ],
                }],
                "no_offer_skus": [],
                "missing_skus": [s for s in batch if s != "g1.2tb.ai.15months_eft"],
            }

        report = batch_scanner.scan_candidates_in_batches(
            "127.0.0.1:16384",
            candidates,
            region_tag="us",
            delay_seconds=0.25,
            check_fn=fake_check,
            delay_fn=sleeps.append,
        )
        self.assertEqual([len(c) for c in calls], [10, 6])
        self.assertEqual(sleeps, [0.25])  # sleeps only between batches
        self.assertEqual(report["status"], "observed")
        self.assertTrue(report["completed"])
        self.assertEqual(report["device_hint"], "127.0.0.1:****")
        self.assertEqual(report["region"], "US")
        self.assertNotIn("LEAKED-TOKEN", str(report))
        self.assertNotIn("16384", json.dumps(report))
        self.assertFalse(report["eligibility_verified"])
        self.assertEqual(report["net_new_trial_skus"], ["g1.cand0.3months_eft"])
        self.assertEqual(report["catalog_diff"]["in_pro_trials"], ["g1.2tb.ai.15months_eft"])
        self.assertEqual(report["no_offer_skus"], ["g1.cand1.3months_eft"])

        # Fatal status on batch 2 preserves batch 1 results and stops early.
        def failing_check(serial: str, batch: list[str], timeout: int = 25):
            if "g1.cand0.3months_eft" in batch:
                return fake_check(serial, batch, timeout=timeout)
            return {"status": "device_not_ready", "items": []}

        aborted = batch_scanner.scan_candidates_in_batches(
            "127.0.0.1:16384",
            candidates,
            check_fn=failing_check,
            delay_fn=lambda _: None,
        )
        self.assertFalse(aborted["completed"])
        self.assertEqual(aborted["status"], "device_not_ready")
        self.assertEqual(aborted["batches_completed"], 1)
        self.assertEqual(len(aborted["items"]), 1)

    def test_compare_and_cli_render_clean_markdown(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            us_path = tmp / "scan_us.json"
            gb_path = tmp / "scan_gb.json"
            md_path = tmp / "matrix.md"
            us_path.write_text(json.dumps({
                "region": "US",
                "offers": [
                    {
                        "product": "g1.play.helium",
                        "title": "Google AI Plus (400 GB)",
                        "id": "eft-3mo",
                        "token": "SECRET-US",
                        "phases": [
                            {"micros": "0", "cur": "USD", "period": "P3M", "cycles": 1},
                            {"micros": "4990000", "cur": "USD", "period": "P1M", "cycles": 0},
                        ],
                    },
                    {
                        "product": "g1.20tb.3months_ip_75p.acq",
                        "title": "Google AI Ultra (20 TB)",
                        "id": "introprice",
                        "phases": [
                            {"micros": "24990000", "cur": "USD", "period": "P1M", "cycles": 3},
                            {"micros": "99990000", "cur": "USD", "period": "P1M", "cycles": 0},
                        ],
                    },
                ],
            }), encoding="utf-8")
            gb_path.write_text(json.dumps({
                "region": "GB",
                "items": [{
                    "sku": "g1.20tb.3months_ip_75p.acq",
                    "base_plan_id": "monthly",
                    "offer_id": "introprice",
                    "phases": [
                        {"price_amount_micros": "19990000", "currency": "GBP", "billing_period": "P1M", "billing_cycle_count": 3},
                        {"price_amount_micros": "79990000", "currency": "GBP", "billing_period": "P1M", "billing_cycle_count": 0},
                    ],
                }],
            }), encoding="utf-8")

            with contextlib.redirect_stdout(io.StringIO()):
                rc = batch_scanner.main([
                    "--compare", f"US={us_path}", f"GB={gb_path}",
                    "--markdown", str(md_path),
                ])
            self.assertEqual(rc, 0)
            md = md_path.read_text(encoding="utf-8")
            self.assertNotIn("SECRET-US", md)
            self.assertIn("`g1.play.helium`", md)
            self.assertIn("0 P3M -> 4.99 USD/P1M", md)
            self.assertIn("24.99 USDx3/P1M -> 99.99 USD/P1M", md)
            self.assertIn("19.99 GBPx3/P1M -> 79.99 GBP/P1M", md)
            self.assertIn("`monthly/introprice`", md)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                sku_research.main(["--matrix", "compact", "--diff-catalog"])
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["preset"], "compact")
            self.assertIn("net_new", parsed["catalog_diff"])


if __name__ == "__main__":
    unittest.main()
