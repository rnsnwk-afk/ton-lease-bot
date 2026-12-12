"""Safe quote parsing and persistence for rental checkout."""
from __future__ import annotations

import json
import re
import time
import uuid
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from typing import Any

from database import Database, utc_now


class QuoteError(ValueError):
    pass


class NFTBusyError(ValueError):
    pass


def parse_transaction(transaction: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
    valid_until = transaction.get("validUntil")
    raw_messages = transaction.get("messages")
    if not isinstance(valid_until, int) or valid_until <= int(time.time()):
        raise QuoteError("Котировка истекла. Запросите новую.")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise QuoteError("API вернул пустой список сообщений транзакции.")

    messages: list[dict[str, Any]] = []
    for message in raw_messages:
        if not isinstance(message, dict):
            raise QuoteError("В транзакции есть сообщение неверного формата.")
        address = message.get("address")
        amount = message.get("amount")
        if not isinstance(address, str) or not address.strip():
            raise QuoteError("В транзакции отсутствует адрес получателя.")
        if not isinstance(amount, str) or not re.fullmatch(r"\d+", amount):
            raise QuoteError("В транзакции указана неверная сумма.")
        if int(amount) <= 0:
            raise QuoteError("В транзакции указана нулевая сумма.")
        if message.get("stateInit"):
            raise QuoteError("Транзакция содержит stateInit; автоматическая отправка заблокирована.")
        payload = message.get("payload")
        if payload is not None and not isinstance(payload, str):
            raise QuoteError("В транзакции указан payload неверного формата.")
        messages.append(message)

    return valid_until, messages


def transaction_total_nano(messages: list[dict[str, Any]]) -> int:
    total = sum(int(message["amount"]) for message in messages)
    if total <= 0 or total > 9_000_000_000_000_000_000:
        raise QuoteError("Сумму транзакции невозможно безопасно обработать.")
    return total


def same_message_intent(
    quoted_messages: list[dict[str, Any]], fresh_messages: list[dict[str, Any]]
) -> bool:
    """Allow a fresh amount only when recipients and contract payloads are unchanged."""
    if len(quoted_messages) != len(fresh_messages):
        return False
    keys = ("address", "payload", "stateInit")
    return all(
        all(old.get(key) == new.get(key) for key in keys)
        for old, new in zip(quoted_messages, fresh_messages)
    )


def stars_price(
    amount_nano: int,
    gas_reserve_nano: int,
    stars_per_ton: str,
    markup_percent: int,
) -> int:
    try:
        rate = Decimal(stars_per_ton)
    except (InvalidOperation, TypeError) as exc:
        raise QuoteError("Не задан корректный курс STARS_PER_TON.") from exc
    if not rate.is_finite() or rate <= 0:
        raise QuoteError("Не задан корректный курс STARS_PER_TON.")
    total_nano = amount_nano + gas_reserve_nano
    if total_nano <= 0:
        raise QuoteError("Итоговая сумма должна быть больше нуля.")
    stars = (Decimal(total_nano) / Decimal(1_000_000_000)) * rate
    stars *= Decimal(100 + markup_percent) / Decimal(100)
    return int(stars.to_integral_value(rounding=ROUND_CEILING))


def format_ton(amount_nano: int) -> str:
    value = Decimal(amount_nano) / Decimal(1_000_000_000)
    return f"{value:.9f}".rstrip("0").rstrip(".") or "0"


class RentalOrders:
    """Order state transitions use the same SQLite lock as the rest of the bot."""

    LOCKING_STATUSES = (
        "quoted", "pending_payment", "ton_pending", "paid", "sending", "needs_review", "active", "refund_pending"
    )

    def __init__(self, db: Database):
        self.db = db

    def _release_stale(self, conn: Any, now: int) -> None:
        conn.execute(
            """UPDATE rental_orders SET status='expired',updated_at=?
               WHERE status IN ('quoted','pending_payment') AND reserve_until < ?""",
            (utc_now(), now),
        )
        conn.execute(
            """UPDATE rental_orders SET status='completed',updated_at=?
               WHERE status='active' AND end_time IS NOT NULL AND end_time <= ?""",
            (utc_now(), now),
        )

    def create_quote(
        self,
        *,
        user_id: int,
        category: str,
        nft_address: str,
        nft_name: str,
        duration_seconds: int,
        price_per_day: str,
        amount_nano: int,
        stars_amount: int,
        markup_percent: int,
        transaction: dict[str, Any],
        valid_until: int,
        reserve_seconds: int = 900,
        parent_order_id: str | None = None,
        previous_end_time: int | None = None,
    ) -> str:
        now = int(time.time())
        order_id = uuid.uuid4().hex
        stamp = utc_now()
        try:
            with self.db.transaction() as conn:
                self._release_stale(conn, now)
                if parent_order_id:
                    parent = conn.execute("SELECT * FROM rental_orders WHERE order_id=?", (parent_order_id,)).fetchone()
                    if (not parent or parent["user_id"] != user_id or parent["nft_address"] != nft_address
                        or parent["status"] != "active" or parent["end_time"] != previous_end_time
                        or parent["parent_order_id"] is not None or previous_end_time <= now):
                        raise NFTBusyError("Аренда изменилась или закончилась. Откройте «Мои аренды».")
                elif conn.execute("SELECT 1 FROM rental_orders WHERE nft_address=? AND status IN "
                                  "('paid','sending','needs_review','refund_pending')", (nft_address,)).fetchone():
                    raise NFTBusyError("Предложение ожидает завершения другого заказа.")
                conn.execute(
                    """INSERT INTO rental_orders(
                       order_id,user_id,category,nft_address,nft_name,duration_seconds,
                       price_per_day,quote_amount_nano,stars_amount,markup_percent,transaction_json,valid_until,
                       status,created_at,updated_at,reserve_until,parent_order_id,previous_end_time)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'quoted',?,?,?,?,?)""",
                    (
                        order_id, user_id, category, nft_address, nft_name,
                        duration_seconds, price_per_day, amount_nano, stars_amount, markup_percent,
                        json.dumps(transaction, separators=(",", ":")), valid_until,
                        stamp, stamp, now + reserve_seconds, parent_order_id, previous_end_time,
                    ),
                )
        except Exception as exc:
            if "UNIQUE constraint failed: rental_orders." in str(exc):
                raise NFTBusyError("Для этого предложения уже готовится заказ.") from exc
            raise
        return order_id

    def get(self, order_id: str) -> Any:
        return self.db.fetchone("SELECT * FROM rental_orders WHERE order_id=?", (order_id,))

    def refresh_quote(
        self, order_id: str, amount_nano: int, stars_amount: int,
        transaction: dict[str, Any], valid_until: int
    ) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute(
                """UPDATE rental_orders SET quote_amount_nano=?,stars_amount=?,transaction_json=?,valid_until=?,
                   reserve_until=?,updated_at=? WHERE order_id=? AND status='quoted'""",
                (
                    amount_nano,
                    stars_amount,
                    json.dumps(transaction, separators=(",", ":")),
                    valid_until,
                    int(time.time()) + 900,
                    utc_now(),
                    order_id,
                ),
            )
        return cur.rowcount == 1

    def mark_pending_payment(self, order_id: str, stars: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute(
                """UPDATE rental_orders SET status='pending_payment',stars_amount=?,
                   reserve_until=?,updated_at=? WHERE order_id=? AND status='quoted'""",
                (stars, int(time.time()) + 900, utc_now(), order_id),
            )
        return cur.rowcount == 1

    def mark_ton_pending(self, order_id: str, price_nano: int, memo: str,
                         url: str, expires_at: int) -> bool:
        if price_nano <= 0 or expires_at <= int(time.time()):
            return False
        with self.db.transaction() as conn:
            cur = conn.execute(
                """UPDATE rental_orders SET status='ton_pending',payment_method='ton',
                   ton_price_nano=?,ton_invoice_memo=?,ton_invoice_url=?,
                   ton_invoice_expires_at=?,ton_payment_status='pending',updated_at=?
                   WHERE order_id=? AND status='quoted' AND reserve_until>=? AND valid_until>?""",
                (price_nano, memo, url, expires_at, utc_now(), order_id,
                 int(time.time()), int(time.time())),
            )
        return cur.rowcount == 1

    def capture_payment(
        self, *, order_id: str, user_id: int, stars: int, charge_id: str
    ) -> str:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM rental_orders WHERE order_id=?", (order_id,)
            ).fetchone()
            if not row or int(row["user_id"]) != user_id:
                return "invalid"
            if row["charge_id"] == charge_id:
                return "duplicate"
            if row["status"] in {"quoted", "pending_payment", "expired"}:
                conn.execute("UPDATE rental_orders SET paid_stars=? WHERE order_id=?", (stars, order_id))
            if int(row["stars_amount"]) != stars:
                cur = conn.execute(
                    """UPDATE rental_orders SET status='refund_pending',charge_id=?,updated_at=?,
                       refund_error='successful payment amount mismatch'
                       WHERE order_id=? AND status IN ('pending_payment','expired','quoted')""",
                    (charge_id, utc_now(), order_id),
                )
                return "mismatch" if cur.rowcount == 1 else "invalid"
            if row["status"] == "pending_payment" and int(row["reserve_until"]) >= int(time.time()):
                conn.execute(
                    """UPDATE rental_orders SET status='paid',charge_id=?,updated_at=?
                       WHERE order_id=? AND status='pending_payment'""",
                    (charge_id, utc_now(), order_id),
                )
                return "paid"
            if row["status"] in {"expired", "pending_payment", "quoted"}:
                conn.execute(
                    """UPDATE rental_orders SET status='refund_pending',charge_id=?,updated_at=?,
                       refund_error='invoice arrived after quote expiration'
                       WHERE order_id=?""",
                    (charge_id, utc_now(), order_id),
                )
                return "expired"
            return "invalid"

    def transition(
        self, order_id: str, expected: str | tuple[str, ...], new_status: str, **fields: Any
    ) -> bool:
        expected_values = (expected,) if isinstance(expected, str) else expected
        if not expected_values:
            return False
        allowed_fields = {"send_message_hash", "end_time", "refund_error", "wallet_confirmed", "checkout_until", "wallet_fee_nano", "wallet_sent_nano", "refund_status",
                          "ton_received_nano", "ton_payment_tx_hash", "ton_payment_status"}
        if any(key not in allowed_fields for key in fields):
            raise ValueError("Unsupported order field")
        assignments = ["status=?", "updated_at=?"]
        values: list[Any] = [new_status, utc_now()]
        for key, value in fields.items():
            assignments.append(f"{key}=?")
            values.append(value)
        placeholders = ",".join("?" for _ in expected_values)
        values.extend([order_id, *expected_values])
        with self.db.transaction() as conn:
            cur = conn.execute(
                f"UPDATE rental_orders SET {','.join(assignments)} WHERE order_id=? AND status IN ({placeholders})",
                tuple(values),
            )
        return cur.rowcount == 1

    def begin_send(
        self, order_id: str, amount_nano: int, transaction: dict[str, Any], valid_until: int
    ) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute(
                """UPDATE rental_orders SET status='sending',quote_amount_nano=?,
                   transaction_json=?,valid_until=?,updated_at=?
                   WHERE order_id=? AND status='paid'""",
                (
                    amount_nano,
                    json.dumps(transaction, separators=(",", ":")),
                    valid_until,
                    utc_now(),
                    order_id,
                ),
            )
        return cur.rowcount == 1

    def expire_orders(self) -> None:
        with self.db.transaction() as conn:
            self._release_stale(conn, int(time.time()))

    def active_user_orders(self, user_id: int) -> list[Any]:
        return self.db.fetchall(
            "SELECT * FROM rental_orders WHERE user_id=? AND status='active' "
            "AND end_time>? ORDER BY end_time",
            (user_id, int(time.time())),
        )

    def user_orders(self, user_id: int) -> list[Any]:
        return self.db.fetchall(
            "SELECT * FROM rental_orders WHERE user_id=? ORDER BY created_at DESC LIMIT 20",
            (user_id,),
        )

    def sending_orders(self) -> list[Any]:
        return self.db.fetchall("SELECT * FROM rental_orders WHERE status='sending'")


    def activate(self, order_id: str, end_time: int, expected: tuple[str, ...] = ("sending", "needs_review")) -> bool:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM rental_orders WHERE order_id=?", (order_id,)).fetchone()
            if not row or row["status"] not in expected or end_time <= int(time.time()):
                return False
            if row["parent_order_id"]:
                if end_time <= int(row["previous_end_time"] or 0):
                    return False
                parent = conn.execute("SELECT * FROM rental_orders WHERE order_id=?", (row["parent_order_id"],)).fetchone()
                if not parent or parent["user_id"] != row["user_id"] or parent["status"] not in ("active", "completed"):
                    return False
                delta = end_time - int(parent["end_time"])
                conn.execute("UPDATE rental_orders SET status='active',end_time=?,duration_seconds=duration_seconds+?,updated_at=? WHERE order_id=?",
                             (end_time, max(0, delta), utc_now(), parent["order_id"]))
            conn.execute("UPDATE rental_orders SET status=?,end_time=?,updated_at=?,refund_error=NULL WHERE order_id=?",
                         ("completed" if row["parent_order_id"] else "active", end_time, utc_now(), order_id))
            conn.execute("INSERT OR IGNORE INTO rental_admin_logs(order_id,created_at) VALUES (?,?)",
                         (order_id, utc_now()))
            return True

    def reserved_ton(self, except_order: str = "", gas_nano: int = 0) -> int:
        return int(self.db.scalar(
            "SELECT COALESCE(SUM(quote_amount_nano+?),0) FROM rental_orders WHERE order_id<>? AND "
            "(status IN ('paid','sending') OR (status='pending_payment' AND checkout_until>?))",
            (gas_nano, except_order, int(time.time())),
        ))

    def wallet_uncertain(self) -> bool:
        return bool(self.db.fetchone("SELECT 1 FROM rental_orders WHERE status='sending' OR "
                                    "(status='needs_review' AND wallet_confirmed=0) LIMIT 1"))
