from contextlib import redirect_stdout
from datetime import date
import io
import json
import subprocess
import unittest
from unittest.mock import MagicMock, patch

from device_diagnostics import (
    GOOGLE_ONE, billing_installer_account_mismatch, open_google_one_app,
    parse_google_one_billing_digest, play_account_digest, play_store_major_version,
)
from multiline_ultra import FridaBridge, StateError
from ultra_checkout import ULTRA, ULTRA_LABELS
from ultra_upgrade import (
    CHARGE_FULL_PRICE, CHARGE_PRORATED_PRICE, DEFERRED, REPLACEMENT_MODES,
    UPGRADE_CHANGED, UPGRADE_LAUNCHED, UPGRADE_SCAN, WITHOUT_PRORATION,
    WITH_TIME_PRORATION, build_upgrade_launch_message, main, parse_upgrade_scan,
    review_dates, run, select_ultra_quotes, select_upgrade_sources,
    upgrade_approval_digest, upgrade_review_text, replacement_mode_label,
)

ULTRA20 = "g1.20tb.v2"


def _purchase(products, *, token="PRIVATE-PRO-TOKEN", state=1, auto_renewing=True, purchase_time=1767225600000):
    return {
        "products": list(products),
        "purchaseToken": token,
        "purchaseState": state,
        "autoRenewing": auto_renewing,
        "purchaseTime": purchase_time,
    }


def _ultra_offer(product=ULTRA, micros=199990000, token="PRIVATE-ULTRA-TOKEN"):
    return {
        "product": product,
        "id": "monthly",
        "token": token,
        "phases": [{
            "micros": micros,
            "formatted": f"${micros / 1000000:.2f}",
            "currency": "USD",
            "period": "P1M",
        }],
    }


class _UpgradeBridge:
    def __init__(self, purchases, offers, launch_code=0):
        self.purchases = purchases
        self.offers = offers
        self.launch_code = launch_code
        self.queried = []
        self.launched = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def query_purchases(self):
        return self.purchases

    def query(self, products):
        self.queried.append(list(products))
        return self.offers

    def launch(self, message):
        self.launched.append(message)
        return {"code": self.launch_code}


def _invoke(bridge, **kwargs):
    with redirect_stdout(io.StringIO()) as out:
        code = run(
            "emulator-5554", "tester@example.com",
            bridge_factory=lambda *_: bridge, **kwargs,
        )
    return code, out.getvalue()


class UltraUpgradeTests(unittest.TestCase):
    def test_observed_dates_only(self):
        today = date(2026, 12, 8)
        self.assertEqual(review_dates("2027-12-08", today=today), (365, None))
        self.assertEqual(review_dates("2027-12-08", "2027-01-08", today=today), (365, 31))
        self.assertEqual(review_dates("2027-12-08", "2026-12-08", today=today), (365, 0))

    def test_invalid_or_expired_dates_fail_closed(self):
        for value in ("", "20261208", "2027-02-30", "2026-12-08", "2026-12-07"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                review_dates(value, today=date(2026, 12, 8))
        with self.assertRaises(ValueError):
            review_dates("2027-12-08", "2026-12-07", today=date(2026, 12, 8))

    @patch("device_diagnostics._run")
    @patch("device_diagnostics.online_serials", return_value=["device-a", "device-b"])
    @patch("device_diagnostics.locate_adb", return_value="adb")
    def test_offline_selected_device_never_launches(self, adb, online, run_mock):
        self.assertEqual(open_google_one_app("device-c"), "device_offline")
        run_mock.assert_not_called()

    @patch("device_diagnostics._run")
    @patch("device_diagnostics.same_boot_transports", return_value=False)
    @patch("device_diagnostics.prefer_alias", return_value="device-a")
    @patch("device_diagnostics.online_serials", return_value=["device-a", "device-b"])
    @patch("device_diagnostics.locate_adb", return_value="adb")
    def test_ambiguous_device_never_launches(self, adb, online, prefer, same, run_mock):
        self.assertEqual(open_google_one_app(), "multiple_devices")
        run_mock.assert_not_called()

    @patch("device_diagnostics._run")
    @patch("device_diagnostics.online_serials", return_value=["device-a"])
    @patch("device_diagnostics.locate_adb", return_value="adb")
    def test_explicit_device_launches_main_activity_only(self, adb, online, run_mock):
        run_mock.side_effect = [
            subprocess.CompletedProcess([], 0, stdout=f"package:{GOOGLE_ONE}\n"),
            subprocess.CompletedProcess([], 0, stdout="Status: ok\n"),
        ]
        self.assertEqual(open_google_one_app("device-a"), "opened")
        self.assertEqual(run_mock.call_args.args[1],
                         ["-s", "device-a", "shell", "am", "start", "-W", "-a",
                          "android.intent.action.MAIN", "-c",
                          "android.intent.category.LAUNCHER", "-p", GOOGLE_ONE])

    def test_play_store_major_version_parses_dumpsys(self):
        with patch("device_diagnostics._run", return_value=subprocess.CompletedProcess(
                [], 0, stdout="  versionCode=84411234 minSdk=23\n  versionName=44.1.12-31 [0] [PR]\n")):
            self.assertEqual(play_store_major_version("adb", "emulator-5554"), (44, "44.1.12-31"))
        with patch("device_diagnostics._run", return_value=None):
            self.assertEqual(play_store_major_version("adb", "emulator-5554"), (None, ""))

    def test_select_upgrade_sources_filters_non_pro_and_auto_renew_off(self):
        rows = [
            _purchase(["g1.2tb.ai.12months_eft"], auto_renewing=True),
            _purchase(["g1.2tb.ai.6months_eft"], auto_renewing=False, token="OFF"),
            _purchase(["g1.2tb.ai.3months_eft"], auto_renewing=None, token="UNK"),
            _purchase(["g1.30gb", "g1.workspace_addon"], auto_renewing=True, token="PLANA"),
            _purchase([ULTRA], auto_renewing=True, token="ALREADY"),
            _purchase(["g1.2tb.ai.2months_eft"], state=2, token="PENDING"),
            "invalid",
        ]
        sources = select_upgrade_sources(rows)
        self.assertEqual([row["source_product"] for row in sources], [
            "g1.2tb.ai.12months_eft", "g1.2tb.ai.6months_eft",
            "g1.2tb.ai.3months_eft", ULTRA,
        ])
        self.assertTrue(sources[0]["eligible"])
        self.assertEqual(sources[1]["reason"], "auto_renew_off")
        self.assertFalse(sources[1]["eligible"])
        self.assertEqual(sources[2]["reason"], "auto_renew_unknown")
        self.assertEqual(sources[3]["reason"], "already_ultra")

    def test_scan_never_launches_and_hides_tokens(self):
        bridge = _UpgradeBridge(
            [_purchase(["g1.2tb.ai.12months_eft"])],
            [_ultra_offer(ULTRA, 199990000), _ultra_offer(ULTRA20, 99990000)],
        )
        code, output = _invoke(bridge, play_version_reader=lambda _: "Google Play Store 43.0 is older than 45.x.")
        self.assertEqual(code, 0)
        self.assertEqual(bridge.launched, [])
        self.assertNotIn("PRIVATE-PRO-TOKEN", output)
        self.assertNotIn("PRIVATE-ULTRA-TOKEN", output)
        parsed = parse_upgrade_scan(output)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["sources"][0]["source_product"], "g1.2tb.ai.12months_eft")
        self.assertEqual({o["product"] for o in parsed["ultra_offers"]}, set(ULTRA_LABELS))
        self.assertIn("43.0", parsed["play_store_warning"])

    def test_approved_upgrade_launches_charge_full_price_mode_5(self):
        purchases = [_purchase(["g1.2tb.ai.12months_eft"], token="SECRET-PRO-TOKEN")]
        offers = [_ultra_offer(ULTRA, 199990000), _ultra_offer(ULTRA20, 99990000, token="SECRET-20TB")]
        _, scan_out = _invoke(_UpgradeBridge(purchases, offers), play_version_reader=lambda _: "")
        parsed = parse_upgrade_scan(scan_out)
        source = parsed["sources"][0]
        ultra_20 = next(row for row in parsed["ultra_offers"] if row["product"] == ULTRA20)
        digest = upgrade_approval_digest(source["products"], ultra_20)

        launch_bridge = _UpgradeBridge(purchases, offers)
        code, launch_out = _invoke(
            launch_bridge, product=ULTRA20, source_product="g1.2tb.ai.12months_eft", approved=digest,
        )
        self.assertEqual(code, 0)
        self.assertIn(UPGRADE_LAUNCHED, launch_out)
        self.assertNotIn("SECRET-PRO-TOKEN", launch_out)
        self.assertNotIn("SECRET-20TB", launch_out)
        self.assertEqual(len(launch_bridge.launched), 1)
        message = launch_bridge.launched[0]
        self.assertEqual(message["stage"], "pro-to-ultra-upgrade")
        self.assertEqual(message["oldToken"], "SECRET-PRO-TOKEN")
        self.assertEqual(message["replacementMode"], CHARGE_FULL_PRICE)
        self.assertEqual(message["items"], [{"product": ULTRA20, "offerToken": "SECRET-20TB", "keep": False}])
        self.assertEqual(message["expectedProducts"], [ULTRA20])

    def test_changed_subscription_or_price_refuses_launch(self):
        purchases = [_purchase(["g1.2tb.ai.12months_eft"])]
        offers = [_ultra_offer(ULTRA20, 99990000)]
        _, scan_out = _invoke(_UpgradeBridge(purchases, offers), play_version_reader=lambda _: "")
        parsed = parse_upgrade_scan(scan_out)
        digest = upgrade_approval_digest(parsed["sources"][0]["products"], parsed["ultra_offers"][0])

        # Case 1: autoRenewing turned off before launch
        changed_off = _UpgradeBridge([_purchase(["g1.2tb.ai.12months_eft"], auto_renewing=False)], offers)
        code, out = _invoke(changed_off, product=ULTRA20, source_product="g1.2tb.ai.12months_eft", approved=digest)
        self.assertEqual(code, 2)
        self.assertIn(UPGRADE_CHANGED, out)
        self.assertEqual(changed_off.launched, [])

        # Case 2: Ultra price changed before launch
        changed_price = _UpgradeBridge(purchases, [_ultra_offer(ULTRA20, 129990000)])
        code, out = _invoke(changed_price, product=ULTRA20, source_product="g1.2tb.ai.12months_eft", approved=digest)
        self.assertEqual(code, 2)
        self.assertIn(UPGRADE_CHANGED, out)
        self.assertEqual(changed_price.launched, [])

        # Case 3: Duplicate ambiguous source purchases
        dup_bridge = _UpgradeBridge(purchases * 2, offers)
        code, out = _invoke(dup_bridge, product=ULTRA20, source_product="g1.2tb.ai.12months_eft", approved=digest)
        self.assertEqual(code, 2)
        self.assertEqual(dup_bridge.launched, [])

    def test_billing_flow_error_reports_safe_code_and_blocks_tokens(self):
        purchases = [_purchase(["g1.2tb.ai.12months_eft"], token="RAW-TOKEN")]
        offers = [_ultra_offer(ULTRA20, 99990000, token="RAW-OFFER")]
        _, scan_out = _invoke(_UpgradeBridge(purchases, offers), play_version_reader=lambda _: "")
        parsed = parse_upgrade_scan(scan_out)
        digest = upgrade_approval_digest(parsed["sources"][0]["products"], parsed["ultra_offers"][0])

        failed = _UpgradeBridge(purchases, offers, launch_code=6)
        code, out = _invoke(failed, product=ULTRA20, source_product="g1.2tb.ai.12months_eft", approved=digest)
        self.assertEqual(code, 1)
        self.assertIn("EPLUS_ISSUE:billing_flow_error", out)
        self.assertIn("code=6", out)
        self.assertNotIn("RAW-TOKEN", out)
        self.assertNotIn("RAW-OFFER", out)
        self.assertNotIn(UPGRADE_LAUNCHED, out)

    def test_parse_upgrade_scan_rejects_untrusted_payloads(self):
        self.assertIsNone(parse_upgrade_scan("no marker"))
        self.assertIsNone(parse_upgrade_scan(UPGRADE_SCAN + "{bad json"))
        self.assertIsNone(parse_upgrade_scan(UPGRADE_SCAN + json.dumps({"sources": "bad", "ultra_offers": []})))
        self.assertIsNone(parse_upgrade_scan(UPGRADE_SCAN + json.dumps({
            "sources": [{"source_product": "bad", "products": ["bad"], "auto_renewing": True, "eligible": True, "reason": ""}],
            "ultra_offers": [],
        })))

    def test_frida_bridge_query_purchases_uses_verify_and_fails_closed(self):
        bridge = FridaBridge(timeout=1)
        bridge.script = MagicMock()

        def post_ok(msg):
            self.assertEqual(msg, {"type": "command", "action": "verify"})
            bridge._on_message({"type": "send", "payload": {
                "ev": "purchases", "code": 0,
                "rows": [{"products": ["g1.2tb.ai.12months_eft"], "autoRenewing": True}],
            }}, None)

        bridge.script.post.side_effect = post_ok
        rows = bridge.query_purchases()
        self.assertEqual(rows[0]["autoRenewing"], True)

        def post_err(msg):
            bridge._on_message({"type": "send", "payload": {"ev": "purchases", "code": 3, "rows": []}}, None)

        bridge.script.post.side_effect = post_err
        with self.assertRaisesRegex(StateError, "code=3"):
            bridge.query_purchases()

    def test_billing_installer_digest_parsing_and_mismatch_guard(self):
        expected = play_account_digest("Selected@example.com")
        other = play_account_digest("other@example.com")
        self.assertEqual(len(expected), 43)
        self.assertNotEqual(expected, other)

        log_text = "\n".join([
            f"12-08 16:00:00.000  100  100 I Finsky  : [1] Billing preferred account via installer for {GOOGLE_ONE}: [{other}]",
            "12-08 16:10:00.000  200  200 I EPLUS_BILLING_CHECK: marker1234",
            f"12-08 16:10:01.000  100  100 I Finsky  : [2] {GOOGLE_ONE}: Account determined from installer data - [{expected}]",
            f"12-08 16:10:02.000  100  100 I Finsky  : [2] Billing preferred account via installer for com.other.app: [{other}]",
        ])
        self.assertEqual(parse_google_one_billing_digest(log_text, "marker1234"), expected)
        self.assertEqual(parse_google_one_billing_digest(log_text, "missing-marker"), "")

        with patch(
            "device_diagnostics._run",
            return_value=subprocess.CompletedProcess([], 0, stdout=log_text),
        ):
            self.assertFalse(billing_installer_account_mismatch("adb", "dev", "selected@example.com", "marker1234"))
            self.assertTrue(billing_installer_account_mismatch("adb", "dev", "different@example.com", "marker1234"))
            self.assertFalse(billing_installer_account_mismatch("adb", "dev", "different@example.com", "missing-marker"))

    def test_frida_bridge_blocks_installer_account_mismatch_on_connect_and_query(self):
        import ultra0

        other = play_account_digest("other@example.com")
        with (
            patch("device_diagnostics.locate_adb", return_value="adb"),
            patch("device_selector.online_serials", return_value=["dev-1"]),
            patch.object(ultra0, "ADB"),
            patch.object(ultra0, "SERIAL"),
            patch.object(ultra0, "ensure_root"),
            patch.object(ultra0, "current_play_account", return_value="selected@example.com"),
            patch.object(ultra0, "ensure_frida_server"),
            patch.object(ultra0, "ensure_module_apk"),
            patch.object(ultra0, "launch_app", return_value=321),
            patch.object(ultra0, "get_target_frida_device") as target,
            patch("device_diagnostics.mark_billing_check", return_value="m1"),
            patch("device_diagnostics.read_google_one_billing_digest", return_value=other),
        ):
            bridge = FridaBridge(expected_account="selected@example.com", expected_device="dev-1")
            bridge.device = MagicMock()
            with redirect_stdout(io.StringIO()) as out, patch.object(bridge, "_load_script"):
                with self.assertRaisesRegex(StateError, "bound to a different Google account"):
                    bridge._open_verified_device()
            self.assertIn("EPLUS_ISSUE:billing_installer_mismatch", out.getvalue())
            target.return_value.attach.return_value.detach.assert_called_once()

        # Late mismatch detected right after query_purchases also fails closed before returning rows.
        bridge = FridaBridge(timeout=1, expected_account="selected@example.com", expected_device="dev-1")
        bridge._adb = "adb"
        bridge._billing_marker = "m2"
        bridge.script = MagicMock()

        def post_ok(msg):
            bridge._on_message({"type": "send", "payload": {"ev": "purchases", "code": 0, "rows": []}}, None)

        bridge.script.post.side_effect = post_ok
        with (
            patch("device_diagnostics.read_google_one_billing_digest", return_value=other),
            redirect_stdout(io.StringIO()) as out,
        ):
            with self.assertRaisesRegex(StateError, "bound to a different Google account"):
                bridge.query_purchases()
        self.assertIn("EPLUS_ISSUE:billing_installer_mismatch", out.getvalue())

    def test_upgrade_run_preserves_installer_mismatch_message(self):
        bridge = MagicMock()
        bridge.__enter__.side_effect = StateError(
            "Play Store Billing for Google One is bound to a different Google account than the one selected."
        )
        code, out = _invoke(bridge)
        self.assertEqual(code, 1)
        self.assertIn("bound to a different Google account than the one selected.", out)

    def test_frida_js_isolates_billing_dex_from_app_classloader(self):
        from multiline_ultra import FRIDA_JS

        self.assertIn("baseLoader.getParent()", FRIDA_JS)
        self.assertNotIn("null, ctxRef.getClassLoader())", FRIDA_JS)
        body = FRIDA_JS.split("onQueryPurchasesResponse: function(result, list) {", 1)[1].split("onQueryPurchasesResponse:", 1)[0]
        self.assertIn("L(dexLoader);", body.split("Purchase", 1)[0])

    def test_frida_js_shutdown_ends_billing_connection(self):
        from multiline_ultra import FRIDA_JS

        self.assertIn("clientRef.endConnection()", FRIDA_JS)
        self.assertIn('message.action === "shutdown"', FRIDA_JS)
        self.assertIn('S({ev: "shutdown", ok: ok, message: error})', FRIDA_JS)
        self.assertIn('if (message.action === "shutdown") handle(message);', FRIDA_JS)

    def test_bridge_exit_ends_connection_before_unload_after_launch(self):
        # After a billing flow is launched, __exit__ must post "shutdown"
        # (which unregisters the BillingClient receiver in JS) before
        # unloading the script; otherwise Play's late result broadcast
        # invokes the dead Frida listener and crashes Google One.
        from multiline_ultra import FridaBridge

        order = []
        bridge = FridaBridge.__new__(FridaBridge)
        bridge.script = MagicMock()
        bridge.session = MagicMock()
        bridge.device = None
        bridge.expected_device = "emulator-5554"
        bridge.events = {}
        bridge.payloads = {}
        bridge._flow_launched = True

        def post(message):
            order.append(("post", message))
            bridge._on_message({"type": "send", "payload": {"ev": "shutdown"}}, None)

        bridge.script.post.side_effect = post
        bridge.script.unload.side_effect = lambda: order.append(("unload", None))
        bridge.__exit__(None, None, None)
        self.assertEqual(2, len(order))
        self.assertEqual({"type": "command", "action": "shutdown"}, order[0][1])
        self.assertEqual(("unload", None), order[1])

    def test_wait_for_purchase_callback_returns_payload_or_empty_on_timeout(self):
        from multiline_ultra import FridaBridge

        bridge = FridaBridge.__new__(FridaBridge)
        bridge.events = {}
        bridge.payloads = {"purchase_cb": {"code": 0, "message": ""}}
        bridge.timeout = 5
        self.assertEqual({"code": 0, "message": ""},
                         bridge.wait_for_purchase_callback(timeout=1))

        bridge.payloads = {}
        self.assertEqual({}, bridge.wait_for_purchase_callback(timeout=0.05))

    def test_upgrade_method_labels(self):
        expected = {
            CHARGE_FULL_PRICE: "Pay full price today (Default)",
            WITH_TIME_PRORATION: "Convert remaining subscription time",
            CHARGE_PRORATED_PRICE: "Pay the prorated difference",
            WITHOUT_PRORATION: "Switch now, keep renewal date",
            DEFERRED: "Switch at next renewal",
        }
        self.assertEqual(set(expected), set(REPLACEMENT_MODES))
        for mode, label in expected.items():
            with self.subTest(mode=mode):
                self.assertEqual(replacement_mode_label(mode), label)
                self.assertNotIn(REPLACEMENT_MODES[mode][0], label)

    def test_replacement_modes_bind_approval_digest_and_reject_invalid_or_cross_mode(self):
        purchases = [_purchase(["g1.2tb.ai.12months_eft"], token="SECRET-PRO-TOKEN")]
        offers = [_ultra_offer(ULTRA20, 99990000, token="SECRET-20TB")]
        _, scan_out = _invoke(_UpgradeBridge(purchases, offers), play_version_reader=lambda _: "")
        parsed = parse_upgrade_scan(scan_out)
        source = parsed["sources"][0]
        ultra_20 = parsed["ultra_offers"][0]

        for mode in (WITH_TIME_PRORATION, CHARGE_PRORATED_PRICE, WITHOUT_PRORATION, CHARGE_FULL_PRICE, DEFERRED):
            with self.subTest(mode=mode):
                digest = upgrade_approval_digest(source["products"], ultra_20, mode)
                summary = upgrade_review_text(source, ultra_20, "te***@example.com", replacement_mode=mode)
                self.assertIn(replacement_mode_label(mode), summary)
                self.assertNotIn(REPLACEMENT_MODES[mode][0], summary)
                self.assertIn("Google Play", summary)
                if mode != CHARGE_FULL_PRICE:
                    self.assertNotIn("$0", summary)
                    self.assertNotEqual(digest, upgrade_approval_digest(source["products"], ultra_20, CHARGE_FULL_PRICE))

                launch_bridge = _UpgradeBridge(purchases, offers)
                code, launch_out = _invoke(
                    launch_bridge,
                    product=ULTRA20,
                    source_product="g1.2tb.ai.12months_eft",
                    approved=digest,
                    replacement_mode=mode,
                )
                self.assertEqual(code, 0)
                self.assertIn(UPGRADE_LAUNCHED, launch_out)
                self.assertEqual(launch_bridge.launched[0]["replacementMode"], mode)

                wrong_mode = CHARGE_FULL_PRICE if mode != CHARGE_FULL_PRICE else WITH_TIME_PRORATION
                blocked_bridge = _UpgradeBridge(purchases, offers)
                blocked_code, blocked_out = _invoke(
                    blocked_bridge,
                    product=ULTRA20,
                    source_product="g1.2tb.ai.12months_eft",
                    approved=digest,
                    replacement_mode=wrong_mode,
                )
                self.assertEqual(blocked_code, 2)
                self.assertIn(UPGRADE_CHANGED, blocked_out)
                self.assertEqual(blocked_bridge.launched, [])

        for bad in (0, 4, 99, True, "5"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    build_upgrade_launch_message(purchases[0], _ultra_offer(ULTRA20), bad)
                bad_code, bad_out = _invoke(_UpgradeBridge(purchases, offers), replacement_mode=bad)
                self.assertEqual(bad_code, 1)
                self.assertIn("invalid", bad_out.lower())

        cli_digest = upgrade_approval_digest(source["products"], ultra_20, WITH_TIME_PRORATION)
        cli_bridge = _UpgradeBridge(purchases, offers)
        with patch("ultra_upgrade.run", return_value=0) as run_mock:
            rc = main([
                "--serial", "emulator-5554",
                "--account", "tester@example.com",
                "--product", ULTRA20,
                "--source-product", "g1.2tb.ai.12months_eft",
                "--replacement-mode", "1",
                "--approve", cli_digest,
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(run_mock.call_args.kwargs["replacement_mode"], 1)
        self.assertEqual(cli_bridge.launched, [])


if __name__ == "__main__":
    unittest.main()
