"""SQLite persistence, migrations and small atomic operations."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


SCHEMA_VERSION = 8
NOTIFICATION_COLUMNS = {
    "offers": "offers_enabled",
    "favorites": "favorites_enabled",
    "rentals": "rentals_enabled",
    "orders": "orders_enabled",
    "gifts": "gifts_enabled",
    "usernames": "usernames_enabled",
    "numbers": "numbers_enabled",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path, default_markup_percent: int = 20):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(
            str(path), timeout=20, isolation_level=None, check_same_thread=False
        )
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA busy_timeout=20000")
            version = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database version {version} is newer than supported version {SCHEMA_VERSION}."
                )
            if version == 0:
                self._migrate_v1(default_markup_percent)
                self.conn.execute("PRAGMA user_version=1")
                version = 1
            if version == 1:
                self._migrate_v2()
                self.conn.execute("PRAGMA user_version=2")
                version = 2
            if version == 2:
                self._migrate_v3()
                version = 3
            if version == 3:
                self._migrate_v4()
                version = 4
            if version == 4:
                self._migrate_v5()
                version = 5
            if version == 5:
                self._migrate_v6()
                version = 6
            if version == 6:
                self._migrate_v7()
                version = 7
            if version == 7:
                self._migrate_v8()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _migrate_v1(self, default_markup_percent: int = 20) -> None:
        self.conn.executescript(
            """
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT NOT NULL DEFAULT '',
                last_name TEXT NOT NULL DEFAULT '',
                joined_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_state (
                user_id INTEGER PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
                state_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS notification_preferences (
                user_id INTEGER PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
                offers_enabled INTEGER NOT NULL DEFAULT 1,
                favorites_enabled INTEGER NOT NULL DEFAULT 1,
                rentals_enabled INTEGER NOT NULL DEFAULT 1,
                orders_enabled INTEGER NOT NULL DEFAULT 1,
                gifts_enabled INTEGER NOT NULL DEFAULT 1,
                usernames_enabled INTEGER NOT NULL DEFAULT 1,
                numbers_enabled INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS catalog_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                nft_address TEXT NOT NULL,
                item_json TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                UNIQUE(category, nft_address)
            );
            CREATE TABLE IF NOT EXISTS favorites (
                user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                category TEXT NOT NULL,
                nft_address TEXT NOT NULL,
                item_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY(user_id, category, nft_address)
            );
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(user_id),
                category TEXT NOT NULL,
                nft_address TEXT NOT NULL,
                duration_seconds INTEGER NOT NULL,
                status TEXT NOT NULL CHECK(status IN (
                    'created','pending_payment','checking_payment','pending_rental',
                    'active','completed','cancelled','failed','refund_pending','refunded'
                )),
                amount_nano INTEGER,
                markup_percent INTEGER,
                promo_code TEXT,
                transaction_json TEXT,
                transaction_hash TEXT UNIQUE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS order_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT NOT NULL REFERENCES orders(order_id),
                old_status TEXT,
                new_status TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS promo_codes (
                code TEXT PRIMARY KEY COLLATE NOCASE,
                discount_percent INTEGER NOT NULL CHECK(discount_percent BETWEEN 1 AND 100),
                max_uses INTEGER NOT NULL CHECK(max_uses > 0),
                expires_at TEXT NOT NULL,
                created_by INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                published_at TEXT,
                publication_error TEXT,
                enabled INTEGER NOT NULL DEFAULT 0,
                disabled_reason TEXT NOT NULL DEFAULT 'payments_disabled'
            );
            CREATE TABLE IF NOT EXISTS promo_uses (
                code TEXT NOT NULL REFERENCES promo_codes(code),
                user_id INTEGER NOT NULL REFERENCES users(user_id),
                order_id TEXT REFERENCES orders(order_id),
                discount_nano INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                PRIMARY KEY(code, user_id)
            );
            CREATE TABLE IF NOT EXISTS offer_snapshot (
                category TEXT NOT NULL,
                nft_address TEXT NOT NULL,
                price_per_day TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY(category, nft_address)
            );
            CREATE TABLE IF NOT EXISTS notification_deliveries (
                user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                event_key TEXT NOT NULL,
                kind TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                PRIMARY KEY(user_id, event_key)
            );
            CREATE TABLE IF NOT EXISTS announcements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                body TEXT NOT NULL,
                photo_file_id TEXT,
                status TEXT NOT NULL CHECK(status IN ('draft','published','failed')),
                created_at TEXT NOT NULL,
                published_at TEXT,
                error TEXT
            );
            CREATE TABLE IF NOT EXISTS admin_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS error_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                component TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_orders_user_created
                ON orders(user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_catalog_category
                ON catalog_items(category, fetched_at DESC);
            CREATE INDEX IF NOT EXISTS idx_errors_created
                ON error_log(created_at DESC);
            COMMIT;
            """
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO settings(key,value,updated_at) VALUES(?,?,?)",
            ("markup_percent", str(default_markup_percent), utc_now()),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO settings(key,value,updated_at) VALUES(?,?,?)",
            ("maintenance_manual", "0", utc_now()),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO settings(key,value,updated_at) VALUES(?,?,?)",
            ("catalog_closed", "1", utc_now()),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO settings(key,value,updated_at) VALUES(?,?,?)",
            ("catalog_initialized", "0", utc_now()),
        )

    def _migrate_v2(self) -> None:
        self.conn.executescript(
            """
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS rental_orders (
                order_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(user_id),
                category TEXT NOT NULL,
                nft_address TEXT NOT NULL,
                nft_name TEXT NOT NULL,
                duration_seconds INTEGER NOT NULL,
                price_per_day TEXT NOT NULL,
                quote_amount_nano INTEGER NOT NULL,
                stars_amount INTEGER NOT NULL DEFAULT 0,
                markup_percent INTEGER NOT NULL DEFAULT 20,
                transaction_json TEXT NOT NULL,
                valid_until INTEGER NOT NULL,
                status TEXT NOT NULL,
                charge_id TEXT UNIQUE,
                end_time INTEGER,
                send_message_hash TEXT,
                refund_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                reserve_until INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_rental_orders_user_created
                ON rental_orders(user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_rental_orders_status_updated
                ON rental_orders(status, updated_at);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_rental_orders_active_nft
                ON rental_orders(nft_address)
                WHERE status IN ('quoted','pending_payment','paid','sending','needs_review','active','refund_pending');
            COMMIT;
            """
        )

    def _migrate_v3(self) -> None:
        self.conn.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE rental_orders ADD COLUMN parent_order_id TEXT REFERENCES rental_orders(order_id);
            ALTER TABLE rental_orders ADD COLUMN previous_end_time INTEGER;
            ALTER TABLE rental_orders ADD COLUMN paid_stars INTEGER;
            ALTER TABLE rental_orders ADD COLUMN wallet_confirmed INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE rental_orders ADD COLUMN checkout_until INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE rental_orders ADD COLUMN wallet_fee_nano INTEGER;
            ALTER TABLE rental_orders ADD COLUMN wallet_sent_nano INTEGER;
            UPDATE rental_orders SET paid_stars=stars_amount WHERE charge_id IS NOT NULL;
            DROP INDEX idx_rental_orders_active_nft;
            CREATE UNIQUE INDEX idx_rental_orders_active_nft ON rental_orders(nft_address)
                WHERE parent_order_id IS NULL AND status IN
                ('quoted','pending_payment','paid','sending','needs_review','active');
            CREATE UNIQUE INDEX idx_pending_extension ON rental_orders(parent_order_id)
                WHERE parent_order_id IS NOT NULL AND status IN
                ('quoted','pending_payment','paid','sending','needs_review');
            PRAGMA user_version=3;
            COMMIT;
        """)

    def _migrate_v4(self) -> None:
        self.conn.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE rental_orders ADD COLUMN refund_status TEXT;
            UPDATE rental_orders SET refund_status='refunded' WHERE status='refunded';
            UPDATE rental_orders SET refund_status='pending' WHERE status='refund_pending';
            PRAGMA user_version=4;
            COMMIT;
        """)

    def _migrate_v5(self) -> None:
        self.conn.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS star_sales (
                order_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(user_id),
                username TEXT NOT NULL,
                recipient_name TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                cost_nano INTEGER NOT NULL,
                price_nano INTEGER NOT NULL,
                invoice_uuid TEXT UNIQUE,
                invoice_url TEXT,
                invoice_expires_at INTEGER,
                payment_status TEXT,
                status TEXT NOT NULL,
                send_message_hash TEXT,
                wallet_confirmed INTEGER NOT NULL DEFAULT 0,
                wallet_fee_nano INTEGER,
                wallet_sent_nano INTEGER,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_star_sales_user ON star_sales(user_id,created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_star_sales_work ON star_sales(status,updated_at);
            PRAGMA user_version=5;
            COMMIT;
        """)

    def _migrate_v6(self) -> None:
        self.conn.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE star_sales ADD COLUMN payment_tx_hash TEXT;
            ALTER TABLE star_sales ADD COLUMN payment_amount_nano INTEGER NOT NULL DEFAULT 0;
            PRAGMA user_version=6;
            COMMIT;
        """)

    def _migrate_v7(self) -> None:
        self.conn.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE rental_orders ADD COLUMN payment_method TEXT NOT NULL DEFAULT 'stars';
            ALTER TABLE rental_orders ADD COLUMN ton_price_nano INTEGER;
            ALTER TABLE rental_orders ADD COLUMN ton_invoice_memo TEXT;
            ALTER TABLE rental_orders ADD COLUMN ton_invoice_url TEXT;
            ALTER TABLE rental_orders ADD COLUMN ton_invoice_expires_at INTEGER;
            ALTER TABLE rental_orders ADD COLUMN ton_received_nano INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE rental_orders ADD COLUMN ton_payment_tx_hash TEXT;
            ALTER TABLE rental_orders ADD COLUMN ton_payment_status TEXT;
            CREATE UNIQUE INDEX idx_rental_ton_memo ON rental_orders(ton_invoice_memo)
                WHERE ton_invoice_memo IS NOT NULL;
            DROP INDEX idx_rental_orders_active_nft;
            CREATE UNIQUE INDEX idx_rental_orders_active_nft ON rental_orders(nft_address)
                WHERE parent_order_id IS NULL AND status IN
                ('quoted','pending_payment','ton_pending','paid','sending','needs_review','active');
            DROP INDEX idx_pending_extension;
            CREATE UNIQUE INDEX idx_pending_extension ON rental_orders(parent_order_id)
                WHERE parent_order_id IS NOT NULL AND status IN
                ('quoted','pending_payment','ton_pending','paid','sending','needs_review');
            PRAGMA user_version=7;
            COMMIT;
        """)

    def _migrate_v8(self) -> None:
        self.conn.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE rental_admin_logs (
                order_id TEXT PRIMARY KEY REFERENCES rental_orders(order_id),
                created_at TEXT NOT NULL,
                sent_at TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt INTEGER NOT NULL DEFAULT 0
            );
            PRAGMA user_version=8;
            COMMIT;
        """)

    def rental_stats(self, start_at: str | None, end_at: str | None) -> dict[str, Any]:
        clauses, params = [], []
        for op, value in ((">=", start_at), ("<", end_at)):
            if value:
                clauses.append(f"created_at {op} ?")
                params.append(value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self.fetchall("SELECT * FROM rental_orders" + where, tuple(params))
        successful = [r for r in rows if r["end_time"] is not None]
        buyers: dict[int, int] = {}
        categories: dict[str, int] = {}
        for r in successful:
            buyers[r["user_id"]] = buyers.get(r["user_id"], 0) + 1
            categories[r["category"]] = categories.get(r["category"], 0) + 1
        stars = [r for r in rows if r["charge_id"] and r["payment_method"] != "ton"]
        ton = [r for r in rows if r["payment_method"] == "ton"]
        return {
            "successful": len(successful), "buyers": len(buyers),
            "repeat_buyers": sum(n > 1 for n in buyers.values()),
            "extensions": sum(bool(r["parent_order_id"]) for r in successful),
            "categories": categories,
            "stars_received": sum(int(r["paid_stars"] or 0) for r in stars),
            "stars_refunded": sum(int(r["paid_stars"] or 0) for r in stars
                                  if r["refund_status"] == "refunded" or r["status"] == "refunded"),
            "ton_received": sum(int(r["ton_received_nano"] or 0) for r in ton),
        }

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, params)

    def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def scalar(self, sql: str, params: tuple[Any, ...] = (), default: Any = 0) -> Any:
        row = self.fetchone(sql, params)
        return row[0] if row else default

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def upsert_user(self, user: Any) -> None:
        now = utc_now()
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO users(user_id,username,first_name,last_name,joined_at,updated_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,
                     first_name=excluded.first_name,last_name=excluded.last_name,
                     updated_at=excluded.updated_at,active=1""",
                (
                    user.id,
                    user.username,
                    user.first_name or "",
                    user.last_name or "",
                    now,
                    now,
                ),
            )
            conn.execute(
                """INSERT OR IGNORE INTO notification_preferences(user_id)
                   VALUES(?)""",
                (user.id,),
            )

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.fetchone("SELECT value FROM settings WHERE key=?", (key,))
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            """INSERT INTO settings(key,value,updated_at) VALUES(?,?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
            (key, value, utc_now()),
        )

    def set_state(self, user_id: int, data: dict[str, Any] | None) -> None:
        if data is None:
            self.execute("DELETE FROM user_state WHERE user_id=?", (user_id,))
            return
        self.execute(
            """INSERT INTO user_state(user_id,state_json,updated_at) VALUES(?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET state_json=excluded.state_json,
                 updated_at=excluded.updated_at""",
            (user_id, json.dumps(data, ensure_ascii=False), utc_now()),
        )

    def get_state(self, user_id: int) -> dict[str, Any]:
        row = self.fetchone(
            "SELECT state_json,updated_at FROM user_state WHERE user_id=?", (user_id,)
        )
        if not row:
            return {}
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(row["updated_at"])
            if age.total_seconds() > 3600:
                self.set_state(user_id, None)
                return {}
            value = json.loads(row["state_json"])
            return value if isinstance(value, dict) else {}
        except (ValueError, TypeError, json.JSONDecodeError):
            self.set_state(user_id, None)
            return {}

    def add_admin_action(self, admin_id: int, action: str, details: str = "") -> None:
        self.execute(
            "INSERT INTO admin_actions(admin_id,action,details,created_at) VALUES(?,?,?,?)",
            (admin_id, action, details[:500], utc_now()),
        )

    def add_error(self, component: str, message: str) -> None:
        self.execute(
            "INSERT INTO error_log(component,message,created_at) VALUES(?,?,?)",
            (component[:64], message[:500], utc_now()),
        )
        self.execute(
            "DELETE FROM error_log WHERE id NOT IN (SELECT id FROM error_log ORDER BY id DESC LIMIT 200)"
        )

    def save_catalog_item(self, category: str, item: dict[str, Any]) -> int:
        now = utc_now()
        address = str(item.get("nft_address", ""))
        if not address:
            raise ValueError("Catalog API item does not contain nft_address")
        encoded = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
        self.execute(
            """INSERT INTO catalog_items(category,nft_address,item_json,fetched_at)
               VALUES(?,?,?,?)
               ON CONFLICT(category,nft_address) DO UPDATE SET
                 item_json=excluded.item_json,fetched_at=excluded.fetched_at""",
            (category, address, encoded, now),
        )
        row = self.fetchone(
            "SELECT id FROM catalog_items WHERE category=? AND nft_address=?",
            (category, address),
        )
        return int(row["id"])

    def get_catalog_item(self, item_id: int) -> tuple[str, dict[str, Any]] | None:
        row = self.fetchone(
            "SELECT category,item_json FROM catalog_items WHERE id=?", (item_id,)
        )
        if not row:
            return None
        try:
            return str(row["category"]), json.loads(row["item_json"])
        except (TypeError, json.JSONDecodeError):
            return None

    def toggle_favorite(
        self, user_id: int, category: str, item: dict[str, Any]
    ) -> bool:
        address = str(item.get("nft_address", ""))
        if not address:
            return False
        with self.transaction() as conn:
            row = conn.execute(
                """SELECT 1 FROM favorites WHERE user_id=? AND category=? AND nft_address=?""",
                (user_id, category, address),
            ).fetchone()
            if row:
                conn.execute(
                    "DELETE FROM favorites WHERE user_id=? AND category=? AND nft_address=?",
                    (user_id, category, address),
                )
                return False
            conn.execute(
                """INSERT INTO favorites(user_id,category,nft_address,item_json,created_at)
                   VALUES(?,?,?,?,?)""",
                (
                    user_id,
                    category,
                    address,
                    json.dumps(item, ensure_ascii=False, separators=(",", ":")),
                    utc_now(),
                ),
            )
            return True

    def is_favorite(self, user_id: int, category: str, address: str) -> bool:
        return bool(
            self.fetchone(
                "SELECT 1 FROM favorites WHERE user_id=? AND category=? AND nft_address=?",
                (user_id, category, address),
            )
        )

    def get_favorites(self, user_id: int) -> list[sqlite3.Row]:
        return self.fetchall(
            "SELECT category,nft_address,item_json,created_at FROM favorites "
            "WHERE user_id=? ORDER BY created_at DESC",
            (user_id,),
        )

    def remove_favorite(self, user_id: int, category: str, address: str) -> None:
        self.execute(
            "DELETE FROM favorites WHERE user_id=? AND category=? AND nft_address=?",
            (user_id, category, address),
        )

    def toggle_notification(self, user_id: int, key: str) -> bool:
        column = NOTIFICATION_COLUMNS.get(key)
        if not column:
            raise ValueError("Unsupported notification category")
        with self.transaction() as conn:
            row = conn.execute(
                f"SELECT {column} FROM notification_preferences WHERE user_id=?",
                (user_id,),
            ).fetchone()
            if not row:
                conn.execute(
                    "INSERT OR IGNORE INTO notification_preferences(user_id) VALUES(?)",
                    (user_id,),
                )
                current = 1
            else:
                current = int(row[0])
            value = 0 if current else 1
            conn.execute(
                f"UPDATE notification_preferences SET {column}=? WHERE user_id=?",
                (value, user_id),
            )
            return bool(value)

    def get_notification_preferences(self, user_id: int) -> dict[str, int]:
        row = self.fetchone(
            "SELECT * FROM notification_preferences WHERE user_id=?", (user_id,)
        )
        if not row:
            return {key: 1 for key in NOTIFICATION_COLUMNS}
        return {key: int(row[NOTIFICATION_COLUMNS[key]]) for key in NOTIFICATION_COLUMNS}

    def create_promo(
        self,
        code: str,
        discount_percent: int,
        max_uses: int,
        valid_days: int,
        admin_id: int,
    ) -> None:
        now = datetime.now(timezone.utc)
        expires = now.timestamp() + valid_days * 86400
        expires_at = datetime.fromtimestamp(expires, timezone.utc).isoformat(timespec="seconds")
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO promo_codes(code,discount_percent,max_uses,expires_at,
                   created_by,created_at,enabled,disabled_reason)
                   VALUES(?,?,?,?,?,?,0,'payments_disabled')""",
                (code.upper(), discount_percent, max_uses, expires_at, admin_id, utc_now()),
            )

    def create_backup(self, backup_dir: Path, keep: int = 10) -> Path:
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(backup_dir, 0o700)
        except OSError:
            pass
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        destination = backup_dir / f"ton_lease-{stamp}.sqlite3"
        with self._lock:
            target = sqlite3.connect(str(destination))
            try:
                self.conn.backup(target)
                result = target.execute("PRAGMA integrity_check").fetchone()
                if not result or result[0] != "ok":
                    raise RuntimeError("Backup failed SQLite integrity check.")
            finally:
                target.close()
        try:
            os.chmod(destination, 0o600)
        except OSError:
            pass
        copies = sorted(backup_dir.glob("ton_lease-*.sqlite3"), reverse=True)
        for old in copies[keep:]:
            try:
                old.unlink()
            except OSError:
                pass
        return destination

    def period_stats(self, start_at: str | None, end_at: str | None) -> dict[str, Any]:
        def where(column: str) -> tuple[str, tuple[str, ...]]:
            clauses: list[str] = []
            params: list[str] = []
            if start_at:
                clauses.append(f"{column} >= ?")
                params.append(start_at)
            if end_at:
                clauses.append(f"{column} < ?")
                params.append(end_at)
            return (" WHERE " + " AND ".join(clauses) if clauses else "", tuple(params))

        users_where, users_params = where("joined_at")
        orders_where, orders_params = where("created_at")
        promos_where, promos_params = where("created_at")
        uses_where, uses_params = where("created_at")
        deliveries_where, deliveries_params = where("sent_at")
        errors_where, errors_params = where("created_at")
        actions_where, actions_params = where("created_at")
        all_orders = (
            "(SELECT user_id,category,status,created_at FROM orders "
            "UNION ALL SELECT user_id,category,status,created_at FROM rental_orders)"
        )

        orders_by_status = {
            str(row["status"]): int(row["count"])
            for row in self.fetchall(
                "SELECT status,COUNT(*) AS count FROM " + all_orders + orders_where + " GROUP BY status",
                orders_params,
            )
        }
        orders_by_category = {
            str(row["category"]): int(row["count"])
            for row in self.fetchall(
                "SELECT category,COUNT(*) AS count FROM " + all_orders + orders_where + " GROUP BY category",
                orders_params,
            )
        }
        repeat_users = int(
            self.scalar(
                "SELECT COUNT(*) FROM (SELECT user_id FROM " + all_orders
                + orders_where
                + " GROUP BY user_id HAVING COUNT(*) > 1)",
                orders_params,
            )
        )
        return {
            "users_total": int(self.scalar("SELECT COUNT(*) FROM users")),
            "users_new": int(self.scalar("SELECT COUNT(*) FROM users" + users_where, users_params)),
            "favorites": int(self.scalar("SELECT COUNT(*) FROM favorites")),
            "orders_total": sum(orders_by_status.values()),
            "orders_by_status": orders_by_status,
            "orders_by_category": orders_by_category,
            "repeat_users": repeat_users,
            "promos_created": int(self.scalar("SELECT COUNT(*) FROM promo_codes" + promos_where, promos_params)),
            "promo_uses": int(self.scalar("SELECT COUNT(*) FROM promo_uses" + uses_where, uses_params)),
            "notifications_sent": int(self.scalar("SELECT COUNT(*) FROM notification_deliveries" + deliveries_where, deliveries_params)),
            "delivery_errors": int(self.scalar("SELECT COUNT(*) FROM error_log" + errors_where, errors_params)),
            "admin_actions": int(self.scalar("SELECT COUNT(*) FROM admin_actions" + actions_where, actions_params)),
        }

    def counts(self) -> dict[str, int]:
        return {
            "users": int(self.scalar("SELECT COUNT(*) FROM users")),
            "favorites": int(self.scalar("SELECT COUNT(*) FROM favorites")),
            "orders": int(self.scalar("SELECT COUNT(*) FROM orders"))
            + int(self.scalar("SELECT COUNT(*) FROM rental_orders")),
            "active_orders": int(
                self.scalar("SELECT COUNT(*) FROM orders WHERE status='active'")
            ) + int(self.scalar("SELECT COUNT(*) FROM rental_orders WHERE status='active'")),
            "completed_orders": int(
                self.scalar("SELECT COUNT(*) FROM orders WHERE status='completed'")
            ) + int(self.scalar("SELECT COUNT(*) FROM rental_orders WHERE status='completed'")),
            "pending_orders": int(
                self.scalar(
                    "SELECT COUNT(*) FROM orders WHERE status IN "
                    "('created','pending_payment','checking_payment','pending_rental')"
                )
            ) + int(self.scalar("SELECT COUNT(*) FROM rental_orders WHERE status IN ('quoted','pending_payment','ton_pending','ton_review','paid','sending','needs_review')")),
            "promos": int(self.scalar("SELECT COUNT(*) FROM promo_codes")),
            "errors": int(self.scalar("SELECT COUNT(*) FROM error_log")),
        }
