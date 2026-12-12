import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from database import Database


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = Database(self.root / "shop.sqlite3", 17)
        self.user = SimpleNamespace(
            id=1001, username="test_user", first_name="Test", last_name="User"
        )
        self.db.upsert_user(self.user)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_defaults_and_user_profile(self):
        self.assertEqual(self.db.get_setting("markup_percent"), "17")
        row = self.db.fetchone("SELECT username FROM users WHERE user_id=?", (1001,))
        self.assertEqual(row["username"], "test_user")
        prefs = self.db.get_notification_preferences(1001)
        self.assertTrue(
            all(
                prefs[key] == 1
                for key in (
                    "offers",
                    "favorites",
                    "rentals",
                    "orders",
                    "gifts",
                    "usernames",
                    "numbers",
                )
            )
        )

    def test_favorites_toggle(self):
        item = {"nft_address": "0:" + "a" * 64, "nft_name": "Gift"}
        self.assertTrue(self.db.toggle_favorite(1001, "gifts", item))
        self.assertEqual(len(self.db.get_favorites(1001)), 1)
        self.assertFalse(self.db.toggle_favorite(1001, "gifts", item))
        self.assertEqual(len(self.db.get_favorites(1001)), 0)

    def test_notification_preference_toggle(self):
        self.assertFalse(self.db.toggle_notification(1001, "offers"))
        self.assertEqual(self.db.get_notification_preferences(1001)["offers"], 0)
        self.assertTrue(self.db.toggle_notification(1001, "offers"))

    def test_promo_is_saved_disabled(self):
        self.db.create_promo("GIFT20", 50, 10, 7, 1001)
        row = self.db.fetchone(
            "SELECT enabled,disabled_reason FROM promo_codes WHERE code=?", ("GIFT20",)
        )
        self.assertEqual(row["enabled"], 0)
        self.assertEqual(row["disabled_reason"], "payments_disabled")

    def test_sqlite_backup_integrity(self):
        backup = self.db.create_backup(self.root / "backups", keep=2)
        copy = sqlite3.connect(f"file:{backup}?mode=ro", uri=True)
        try:
            self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(copy.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)
        finally:
            copy.close()

    def test_transaction_rolls_back(self):
        with self.assertRaises(RuntimeError):
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO settings(key,value,updated_at) VALUES('temporary','1','now')"
                )
                raise RuntimeError("rollback")
        self.assertEqual(self.db.get_setting("temporary"), "")


if __name__ == "__main__":
    unittest.main()
