import json
from pathlib import Path
import tempfile
import unittest

from stage_history import (
    clear_pro_history, history_path, pro_history_key, pro_history_path,
    read_history, read_pro_history, record_history, record_pro_history,
    tried_entry_for,
)


class HistoryTests(unittest.TestCase):
    def test_history_persists_and_keeps_accounts_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            record_history(repo, "one@example.com", 2, "started")
            record_history(repo, "one@example.com", 2, "checkout_requested")
            entries = read_history(repo, "ONE@example.com")
            self.assertEqual([entry["status"] for entry in entries],
                             ["started", "checkout_requested"])
            self.assertEqual(read_history(repo, "two@example.com"), [])
            self.assertNotIn("one@example.com", str(history_path(repo, "one@example.com")))
            self.assertNotIn("one@example.com", json.dumps(entries))

    def test_pro_history_tracks_specific_offer_per_account_and_resets_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            record_pro_history(repo, "one@example.com", [
                {"product": "g1.play.helium", "offer": "eft-12mo", "label": "12 months (1 year)"},
                {"product": "g1.2tb.ai.subs_variant", "offer": "12months-eft", "label": "12 months (1 year)"},
            ])
            record_pro_history(repo, "ONE@example.com", [
                {"product": "g1.play.helium", "offer": "eft-12mo", "label": "12 months (1 year)"},
            ])
            loaded = read_pro_history(repo, "ONE@example.com")
            helium = tried_entry_for(loaded, "g1.play.helium", "eft-12mo")
            self.assertIsNotNone(helium)
            self.assertEqual(2, helium["runs"])
            self.assertEqual("checkout_opened", helium["status"])
            self.assertIsNone(tried_entry_for(loaded, "g1.play.helium", "eft-6mo"))
            self.assertIsNotNone(tried_entry_for(loaded, "g1.2tb.ai.subs_variant", "12months-eft"))
            self.assertEqual({}, read_pro_history(repo, "two@example.com"))
            self.assertNotIn("one@example.com", str(pro_history_path(repo, "one@example.com")))
            self.assertNotIn("one@example.com", json.dumps(loaded))

            clear_pro_history(repo, "one@example.com")
            self.assertEqual({}, read_pro_history(repo, "one@example.com"))

            bad_path = pro_history_path(repo, "corrupt@example.com")
            bad_path.parent.mkdir(parents=True, exist_ok=True)
            bad_path.write_text('{"bad": 1, "not-a-dict": []}', encoding="utf-8")
            self.assertEqual({}, read_pro_history(repo, "corrupt@example.com"))
            self.assertEqual("g1.play.helium:eft-12mo", pro_history_key("g1.play.helium", "eft-12mo"))

