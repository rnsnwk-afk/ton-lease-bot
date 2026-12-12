"""Durable Stars resale orders and precise TON quotes."""
from __future__ import annotations

import re
import uuid
from decimal import Decimal, ROUND_CEILING
from typing import Any

from database import Database, utc_now


USERNAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")


def clean_username(raw: str) -> str:
    value = raw.strip().lstrip("@")
    if not USERNAME.fullmatch(value):
        raise ValueError("Введите Telegram @username длиной от 5 до 32 символов.")
    return value


def sale_price_nano(cost_nano: int, markup_percent: int) -> int:
    if cost_nano <= 0 or not 0 <= markup_percent <= 100:
        raise ValueError("Неверная цена или наценка.")
    price = Decimal(cost_nano) * Decimal(100 + markup_percent) / Decimal(100)
    return int(price.to_integral_value(rounding=ROUND_CEILING))


def invoice_amount(price_nano: int) -> str:
    return f"{Decimal(price_nano) / Decimal(1_000_000_000):.9f}"


class StarSales:
    PENDING = ("creating", "invoice_pending", "paid", "sending", "needs_review")

    def __init__(self, db: Database):
        self.db = db

    def get(self, order_id: str) -> Any:
        return self.db.fetchone("SELECT * FROM star_sales WHERE order_id=?", (order_id,))

    def current(self, user_id: int) -> Any:
        return self.db.fetchone("""SELECT * FROM star_sales WHERE user_id=? AND status IN
            ('creating','invoice_pending','paid','sending','needs_review')
            ORDER BY created_at DESC LIMIT 1""", (user_id,))

    def create(self, user_id: int, username: str, recipient_name: str, quantity: int, cost_nano: int, price_nano: int) -> str:
        order_id = uuid.uuid4().hex
        now = utc_now()
        with self.db.transaction() as conn:
            if conn.execute("""SELECT 1 FROM star_sales WHERE user_id=? AND status IN
                ('creating','invoice_pending','paid','sending','needs_review') LIMIT 1""", (user_id,)).fetchone():
                raise ValueError("У вас уже есть незавершённый заказ Stars. Откройте его статус.")
            conn.execute("""INSERT INTO star_sales(order_id,user_id,username,recipient_name,quantity,cost_nano,price_nano,
                status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'creating',?,?)""",
                (order_id,user_id,username,recipient_name,quantity,cost_nano,price_nano,now,now))
        return order_id

    def transition(self, order_id: str, expected: str | tuple[str,...], status: str, **fields: Any) -> bool:
        expected_values = (expected,) if isinstance(expected,str) else expected
        allowed = {"invoice_uuid","invoice_url","invoice_expires_at","payment_status",
                   "payment_tx_hash","payment_amount_nano","send_message_hash","wallet_confirmed",
                   "wallet_fee_nano","wallet_sent_nano","error"}
        if not expected_values or any(key not in allowed for key in fields):
            raise ValueError("Invalid sale state update")
        assignments = ["status=?","updated_at=?",*(f"{key}=?" for key in fields)]
        args = [status,utc_now(),*fields.values(),order_id,*expected_values]
        slots = ",".join("?" for _ in expected_values)
        with self.db.transaction() as conn:
            cursor = conn.execute(
                f"UPDATE star_sales SET {','.join(assignments)} WHERE order_id=? AND status IN ({slots})",
                args)
        return cursor.rowcount == 1

    def reserved_nano(self, except_order: str = "") -> int:
        row = self.db.fetchone("""SELECT COALESCE(SUM(cost_nano),0) FROM star_sales
            WHERE order_id<>? AND status IN ('creating','invoice_pending','paid','sending','needs_review')""",
            (except_order,))
        return int(row[0]) if row else 0

    def work(self) -> list[Any]:
        import time
        return self.db.fetchall("""SELECT * FROM star_sales WHERE status IN ('invoice_pending','paid','sending')
            OR (status='needs_review' AND payment_status='partial')
            OR (status='expired' AND invoice_expires_at >= ?)
            ORDER BY created_at DESC LIMIT 20""", (int(time.time())-86400,))
