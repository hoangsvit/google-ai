import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

import pro_bundle_preview as preview
from sku_check_core import sanitize_offers


def phase(price, period="P1M"):
    return dict(currency="JPY", price_amount_micros=str(price * 1000000),
                billing_period=period, billing_cycle_count=0 if price else 1,
                recurrence_mode=1 if price else 2)


class BundlePreviewTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            dict(sku=sku, base_plan_id="monthly", offer_id="", phases=[phase(price)])
            for sku, price in zip(preview.CANDIDATES, [3000, 1000, 640])
        ]
        self.rows[0].update(offer_id="eft-18months", phases=[phase(0, "P1Y6M"), phase(3000)])

    def test_read_only(self):
        runner = Mock()
        runner.check_skus.return_value = dict(status="observed", items=self.rows)
        self.rows[0]["token"] = "secret-example"
        with patch.dict("sys.modules", sku_check_runner=runner), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(preview.main(["--serial", "fake"]), 0)
        runner.check_skus.assert_called_once_with("fake", list(preview.CANDIDATES))
        for value in ("1640 JPY", "29520 JPY", "4640 JPY"):
            self.assertIn(value, out.getvalue())
        self.assertNotIn("secret-example", out.getvalue())

    def test_incomplete_scan_never_estimates_or_exposes_private_fields(self):
        self.rows[0]["token"] = "secret-example"
        available, report = preview.format_preview(dict(status="observed", items=self.rows,
                                                        account="secret-example", truncated=True))
        self.assertNotIn("secret-example", report)
        self.assertFalse(available)
        self.assertIn("Estimate withheld", report)

    def test_failure_reports_safe_reason_only(self):
        runner = Mock()
        for status, reason in (("billing_unavailable", "BillingClient"),
                               ("no_offers", "without available subscription offers"),
                               ("secret-example", "could not complete")):
            runner.check_skus.return_value = dict(status=status, items=self.rows)
            with self.subTest(status=status), patch.dict("sys.modules", sku_check_runner=runner), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(preview.main(["--serial", "fake"]), 1)
                self.assertIn(reason, out.getvalue())
                self.assertNotIn("secret-example", out.getvalue())
                self.assertNotIn("JPY", out.getvalue())

    def test_conflicting_prices_for_same_offer(self):
        duplicate = dict(self.rows[1], phases=[phase(999)])
        for rows in (self.rows + [duplicate], [duplicate] + self.rows):
            result = sanitize_offers(rows, list(preview.CANDIDATES))
            self.assertIn(preview.HOME, result["unusable_skus"])
            self.assertFalse(any(r["sku"] == preview.HOME for r in result["items"]))
            with self.assertRaises(ValueError):
                preview.estimate(result)

    def test_incompatible(self):
        for change in (dict(currency="USD"), dict(billing_period="P1Y"),
                       dict(recurrence_mode=3), dict(price_amount_micros="0"),
                       dict(billing_cycle_count=2), dict(billing_cycle_count=None)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.rows[1]["phases"] = [{**phase(1000), **change}]
                preview.estimate(sanitize_offers(self.rows, list(preview.CANDIDATES)))

    def test_incomplete_or_ambiguous(self):
        extra = dict(self.rows[1], base_plan_id="other")
        for rows in (self.rows[:-1], self.rows + [extra]):
            with self.assertRaises(ValueError):
                preview.estimate(sanitize_offers(rows, list(preview.CANDIDATES)))

    def test_wrong_trial(self):
        self.rows[0]["phases"][0]["billing_period"] = "P1M"
        with self.assertRaises(ValueError):
            preview.estimate(sanitize_offers(self.rows, list(preview.CANDIDATES)))
