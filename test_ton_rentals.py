"""Focused checks for direct TON rental payments."""
import asyncio
import importlib
import os
import sqlite3
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from database import Database, SCHEMA_VERSION
from rentals import RentalOrders


class TonRentalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_dir = tempfile.TemporaryDirectory()
        with patch.dict(os.environ, {
            "DATA_DIR": cls.app_dir.name, "BOT_TOKEN": "123456:offline_test_token",
            "ADMIN_ID": "1001", "PAYMENTS_ENABLED": "false", "STARS_SALES_ENABLED": "false",
            "CATALOG_API_TOKEN": "", "CATALOG_API_BASE_URL": "",
        }):
            cls.app = importlib.import_module("main")

    @classmethod
    def tearDownClass(cls):
        cls.app_dir.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "orders.sqlite3")
        self.db.upsert_user(SimpleNamespace(id=1001, username="tester", first_name="Test", last_name=""))
        self.orders = RentalOrders(self.db)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def order(self):
        transaction = {"validUntil": int(time.time()) + 600,
                       "messages": [{"address": "receiver", "amount": "100000000", "payload": None}]}
        order_id = self.orders.create_quote(
            user_id=1001, category="gifts", nft_address="gift-1", nft_name="Gift #1",
            duration_seconds=86400, price_per_day="100000000", amount_nano=100000000,
            stars_amount=10, markup_percent=20, transaction=transaction,
            valid_until=transaction["validUntil"])
        expires = int(time.time()) + 900
        self.assertTrue(self.orders.mark_ton_pending(order_id, 120000000,
            "TLRENT-" + order_id, "https://app.keeperwallet.com/transfer/wallet", expires))
        return order_id

    def test_v6_database_upgrades_and_direct_invoice_is_one_time(self):
        old = Path(self.temp.name) / "old.sqlite3"
        conn = sqlite3.connect(old)
        conn.executescript("""
            CREATE TABLE rental_orders(order_id TEXT PRIMARY KEY, nft_address TEXT,
                parent_order_id TEXT, status TEXT);
            CREATE UNIQUE INDEX idx_rental_orders_active_nft ON rental_orders(nft_address)
                WHERE parent_order_id IS NULL AND status IN ('quoted','pending_payment','paid','sending','needs_review','active');
            CREATE UNIQUE INDEX idx_pending_extension ON rental_orders(parent_order_id)
                WHERE parent_order_id IS NOT NULL AND status IN ('quoted','pending_payment','paid','sending','needs_review');
            PRAGMA user_version=6;
        """)
        conn.close()
        upgraded = Database(old)
        try:
            self.assertEqual(upgraded.scalar("PRAGMA user_version"), SCHEMA_VERSION)
            self.assertIn("ton_invoice_memo", {row[1] for row in upgraded.fetchall("PRAGMA table_info(rental_orders)")})
        finally:
            upgraded.close()
        order_id = self.order()
        self.assertFalse(self.orders.mark_ton_pending(order_id, 120000000,
            "TLRENT-" + order_id, "https://app.keeperwallet.com/transfer/wallet", int(time.time()) + 900))
        self.assertEqual(self.orders.capture_payment(order_id=order_id, user_id=1001,
                                                     stars=10, charge_id="wrong-method"), "invalid")

    def test_exact_payment_fulfills_and_partial_late_payment_waits_for_review(self):
        order_id = self.order()
        receipt = {"amount_nano": 120000000, "tx_hashes": ["confirmed-hash"],
                   "latest_at": int(time.time())}
        settings = replace(self.app.SETTINGS, payments_enabled=True)
        with (patch.object(self.app, "db", self.db), patch.object(self.app, "rental_orders", self.orders),
              patch.object(self.app, "SETTINGS", settings),
              patch.object(self.app.ton_sender, "incoming_payment", new=AsyncMock(return_value=receipt)),
              patch.object(self.app, "send_order_notification", new=AsyncMock()),
              patch.object(self.app, "process_paid_rental", new=AsyncMock()) as fulfill):
            asyncio.run(self.app.reconcile_ton_rentals(order_id))
            self.assertEqual(self.orders.get(order_id)["status"], "paid")
            fulfill.assert_awaited_once_with(order_id)

        second = self.orders.create_quote(
            user_id=1001, category="gifts", nft_address="gift-2", nft_name="Gift #2",
            duration_seconds=86400, price_per_day="100000000", amount_nano=100000000,
            stars_amount=10, markup_percent=20,
            transaction={"validUntil": int(time.time()) + 600,
                         "messages": [{"address": "receiver", "amount": "100000000"}]},
            valid_until=int(time.time()) + 600)
        self.assertTrue(self.orders.mark_ton_pending(second, 120000000,
            "TLRENT-" + second, "https://app.keeperwallet.com/transfer/wallet", int(time.time()) + 900))
        self.db.execute("UPDATE rental_orders SET ton_invoice_expires_at=? WHERE order_id=?",
                        (int(time.time()) - 1, second))
        partial = {"amount_nano": 60000000, "tx_hashes": ["partial-hash"],
                   "latest_at": int(time.time())}
        with (patch.object(self.app, "db", self.db), patch.object(self.app, "rental_orders", self.orders),
              patch.object(self.app, "SETTINGS", settings),
              patch.object(self.app.ton_sender, "incoming_payment", new=AsyncMock(return_value=partial)),
              patch.object(self.app, "send_order_notification", new=AsyncMock()),
              patch.object(self.app, "alert_admin_review", new=AsyncMock()),
              patch.object(self.app, "process_paid_rental", new=AsyncMock()) as fulfill):
            asyncio.run(self.app.reconcile_ton_rentals(second))
            self.assertEqual(self.orders.get(second)["status"], "ton_review")
            fulfill.assert_not_awaited()

    def test_failed_ton_fulfillment_requests_review_without_stars_refund(self):
        order_id = self.order()
        self.assertTrue(self.orders.transition(order_id, "ton_pending", "paid",
            ton_received_nano=120000000, ton_payment_status="paid"))
        with (patch.object(self.app, "rental_orders", self.orders),
              patch.object(self.app, "refund_rental_order", new=AsyncMock()) as refund,
              patch.object(self.app, "alert_admin_review", new=AsyncMock()) as alert,
              patch.object(self.app.bot, "send_message", new=AsyncMock())):
            asyncio.run(self.app.handle_unfulfilled_rental(order_id, "API unavailable"))
            self.assertEqual(self.orders.get(order_id)["status"], "needs_review")
            refund.assert_not_awaited()
            alert.assert_awaited_once()

    def test_checkout_creates_keeper_link_with_exact_amount_and_memo(self):
        transaction = {"validUntil": int(time.time()) + 600,
                       "messages": [{"address": "receiver", "amount": "100000000", "payload": None}]}
        order_id = self.orders.create_quote(
            user_id=1001, category="gifts", nft_address="gift-3", nft_name="Gift #3",
            duration_seconds=86400, price_per_day="100000000", amount_nano=100000000,
            stars_amount=10, markup_percent=20, transaction=transaction,
            valid_until=transaction["validUntil"])
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=1001),
            message=SimpleNamespace(chat=SimpleNamespace(type="private", id=1001)),
            data="rent_ton:" + order_id, answer=AsyncMock())
        settings = replace(self.app.SETTINGS, payments_enabled=True,
                           ton_wallet_address="UQtest-wallet")
        with (patch.object(self.app, "db", self.db), patch.object(self.app, "rental_orders", self.orders),
              patch.object(self.app, "SETTINGS", settings),
              patch.object(self.app, "catalog_is_closed", return_value=False),
              patch.object(self.app, "category_enabled", return_value=True),
              patch.object(self.app.ton_sender, "validate_wallet", new=AsyncMock()),
              patch.object(self.app.ton_sender, "validate_transaction"),
              patch.object(self.app, "show_ton_rental_status", new=AsyncMock())):
            asyncio.run(self.app.callback_rent_ton(callback))
        row = self.orders.get(order_id)
        self.assertEqual(row["status"], "ton_pending")
        self.assertEqual(row["ton_price_nano"], 120000000)
        self.assertIn("amount=120000000", row["ton_invoice_url"])
        self.assertIn("text=TLRENT-" + order_id, row["ton_invoice_url"])
