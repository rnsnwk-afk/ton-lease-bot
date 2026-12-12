"""Send the exact messages returned by the rental API from its token wallet."""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import time
from typing import Any


class TonSenderError(RuntimeError):
    pass


class TonPreparationError(TonSenderError):
    """Failure before any broadcast attempt; safe to refund."""


class TonSender:
    def __init__(
        self,
        *,
        mnemonic: str,
        expected_address: str,
        wallet_version: str = "v4r2",
        network: str = "mainnet",
        api_key: str = "",
    ):
        self.mnemonic = mnemonic
        self.expected_address = expected_address
        self.wallet_version = wallet_version
        self.network_name = network
        self.api_key = api_key
        self._wallet_verified = False
        self._request_limiter = None

    def _sdk(self) -> tuple[Any, Any, Any, Any]:
        try:
            from ton_core import Address, Cell
            from tonutils.contracts import TONTransferBuilder, WalletV4R2, WalletV5R1
        except ImportError as exc:
            raise TonSenderError(
                "Установите зависимости TON из requirements.txt перед включением платежей."
            ) from exc
        wallet_classes = {"v4r2": WalletV4R2, "v5r1": WalletV5R1}
        wallet_class = wallet_classes.get(self.wallet_version)
        if wallet_class is None:
            raise TonSenderError("Неподдерживаемая версия кошелька.")
        return Address, Cell, wallet_class, TONTransferBuilder

    def _client(self) -> Any:
        from ton_core import NetworkGlobalID
        from tonutils.clients import ToncenterClient

        network = NetworkGlobalID.TESTNET if self.network_name == "testnet" else NetworkGlobalID.MAINNET
        client_options: dict[str, Any] = {"network": network}
        if self.api_key:
            client_options["api_key"] = self.api_key
        client = ToncenterClient(**client_options)
        if not self.api_key:
            # tonutils 2.5.1 creates a limiter per transport. Share its limiter
            # across short-lived clients so balance checks cannot burst into builds.
            if self._request_limiter is None:
                self._request_limiter = client.provider.limiter
            client.provider._limiter = self._request_limiter
        return client

    async def validate_wallet(self) -> None:
        if self._wallet_verified:
            return
        Address, _, wallet_class, _ = self._sdk()
        client = self._client()
        try:
            await client.connect()
            wallet, _, _, _ = wallet_class.from_mnemonic(client, self.mnemonic)
            expected = Address(self.expected_address).to_str(is_bounceable=False)
            actual = wallet.address.to_str(is_bounceable=False)
            if actual != expected:
                raise TonSenderError(
                    "Кошелёк из мнемонической фразы не совпадает с TON_WALLET_ADDRESS."
                )
            self._wallet_verified = True
        except TonSenderError:
            raise
        except Exception as exc:
            raise TonSenderError("Не удалось проверить TON-кошелёк.") from exc
        finally:
            try:
                await client.close()
            except Exception:
                pass

    def validate_transaction(self, transaction: dict[str, Any]) -> None:
        Address, Cell, wallet_class, _ = self._sdk()
        valid_until = transaction.get("validUntil")
        messages = transaction.get("messages")
        if not isinstance(valid_until, int) or valid_until <= int(time.time()) + 5:
            raise TonSenderError("Срок действия TON-котировки истёк.")
        if not isinstance(messages, list) or not messages:
            raise TonSenderError("TON-котировка не содержит сообщений.")
        maximum = getattr(wallet_class, "MAX_MESSAGES", 4)
        if len(messages) > maximum:
            raise TonSenderError("В транзакции слишком много сообщений для выбранной версии кошелька.")
        for message in messages:
            if not isinstance(message, dict) or message.get("stateInit"):
                raise TonSenderError("Транзакция содержит неподдерживаемое сообщение.")
            try:
                Address(message["address"])
                amount = message["amount"]
                if not isinstance(amount, str) or not amount.isdigit() or int(amount) <= 0:
                    raise ValueError
            except (KeyError, TypeError, ValueError) as exc:
                raise TonSenderError("В транзакции неверный адрес или сумма.") from exc
            payload = message.get("payload")
            if payload is not None:
                if not isinstance(payload, str):
                    raise TonSenderError("В транзакции неверный payload.")
                try:
                    raw = base64.b64decode(payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True)
                    Cell.one_from_boc(raw)
                except (binascii.Error, ValueError, TypeError) as exc:
                    raise TonSenderError("Не удалось разобрать payload транзакции.") from exc

    async def _prepare_message(self, wallet: Any, messages: list[Any], params: Any, transaction: dict[str, Any]) -> Any:
        from tonutils.exceptions import ProviderResponseError
        for attempt in range(3):
            self.validate_transaction(transaction)
            try:
                return await asyncio.wait_for(wallet.build_external_message(messages, params), timeout=15)
            except ProviderResponseError as exc:
                # No signed message has been broadcast at this stage.
                logging.getLogger(__name__).warning(
                    "TON preparation rejected: code=%s attempt=%s", exc.code, attempt + 1
                )
                if exc.code not in {429, 500, 502, 503, 504} or attempt == 2:
                    raise
                await asyncio.sleep(2 * (attempt + 1))

    async def send_transaction(self, transaction: dict[str, Any], on_prepared: Any = None, on_confirmed: Any = None) -> str:
        self.validate_transaction(transaction)
        await self.validate_wallet()
        Address, Cell, wallet_class, builder_class = self._sdk()
        client = self._client()
        broadcast_started = False
        try:
            await client.connect()
            wallet, _, _, _ = wallet_class.from_mnemonic(client, self.mnemonic)
            expected = Address(self.expected_address).to_str(is_bounceable=False)
            actual = wallet.address.to_str(is_bounceable=False)
            if actual != expected:
                raise TonSenderError(
                    "Кошелёк из мнемонической фразы не совпадает с TON_WALLET_ADDRESS."
                )
            messages = []
            for item in transaction["messages"]:
                payload = item.get("payload")
                body = None
                if payload:
                    raw = base64.b64decode(
                        payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True
                    )
                    body = Cell.one_from_boc(raw)
                messages.append(
                    builder_class(
                        destination=Address(item["address"]),
                        amount=int(item["amount"]),
                        body=body,
                    )
                )
            from ton_core import WalletV4Params, WalletV5Params
            params_class = WalletV4Params if self.wallet_version == "v4r2" else WalletV5Params
            external_message = await self._prepare_message(
                wallet, messages, params_class(valid_until=transaction["validUntil"]), transaction
            )
            self.validate_transaction(transaction)
            if on_prepared and on_prepared(external_message.normalized_hash) is False:
                raise TonSenderError("Заказ изменился до отправки. Отправка отменена.")
            serialized = external_message.as_hex
            broadcast_started = True
            await asyncio.wait_for(client.send_message(serialized), timeout=20)
            # Return only once this exact message has reached the wallet's transaction history.
            for _ in range(15):
                receipt = await self.message_receipt(external_message.normalized_hash, client=client)
                if receipt is not None:
                    if on_confirmed:
                        on_confirmed(receipt)
                    return external_message.normalized_hash
                await asyncio.sleep(2)
            raise TonSenderError("Сеть ещё не подтвердила отправленное сообщение. Заказ будет проверен повторно.")
        except TonSenderError:
            raise
        except Exception as exc:
            if not broadcast_started:
                raise TonPreparationError(
                    f"Не удалось подготовить перевод TON ({type(exc).__name__}, код {getattr(exc, 'code', 'не указан')}). Отправка не начиналась."
                ) from exc
            # A send timeout can be ambiguous: the network may already have accepted it.
            raise TonSenderError(
                "Отправка TON завершилась неопределённо; заказ требует ручной проверки."
            ) from exc
        finally:
            try:
                await client.close()
            except Exception:
                pass

    async def balance_nano(self) -> int:
        client = self._client()
        try:
            await asyncio.wait_for(client.connect(), timeout=3)
            info = await asyncio.wait_for(client.get_info(self.expected_address), timeout=4)
            return int(info.balance)
        except Exception as exc:
            raise TonSenderError("Не удалось проверить баланс TON.") from exc
        finally:
            await client.close()

    async def incoming_payment(self, memo: str, *, since: int) -> dict[str, Any]:
        """Sum confirmed incoming TON transfers carrying the exact order comment."""
        from ton_core import Address, normalize_hash
        client = self._client()
        try:
            await asyncio.wait_for(client.connect(), timeout=5)
            transactions = await asyncio.wait_for(
                client.get_transactions(self.expected_address, limit=100), timeout=10
            )
            expected = Address(self.expected_address).to_str(is_bounceable=False)
            total = 0
            hashes: list[str] = []
            latest = 0
            for tx in transactions:
                if tx.now < since - 120 or tx.in_msg is None:
                    continue
                info = tx.in_msg.info
                if not hasattr(info, "value") or info.dest is None:
                    continue
                if Address(info.dest).to_str(is_bounceable=False) != expected:
                    continue
                try:
                    body = tx.in_msg.body.begin_parse()
                    if body.remaining_bits < 32 or body.load_uint(32) != 0:
                        continue
                    comment = body.load_snake_string()
                except (ValueError, UnicodeDecodeError, IndexError, AssertionError):
                    continue
                if comment != memo:
                    continue
                amount = int(info.value.grams)
                if amount <= 0:
                    continue
                total += amount
                latest = max(latest, int(tx.now))
                hashes.append(tx.cell.hash.hex() if tx.cell is not None else normalize_hash(tx.in_msg))
            return {"amount_nano": total, "tx_hashes": hashes, "latest_at": latest}
        except TonSenderError:
            raise
        except Exception as exc:
            raise TonSenderError("Не удалось проверить входящие TON-платежи.") from exc
        finally:
            try:
                await client.close()
            except Exception:
                pass

    async def message_confirmed(self, message_hash: str, *, client: Any = None) -> bool:
        return await self.message_receipt(message_hash, client=client) is not None

    async def message_receipt(self, message_hash: str, *, client: Any = None) -> dict[str, int] | None:
        from ton_core import normalize_hash
        own_client = client is None
        if own_client:
            client = self._client()
        try:
            if own_client:
                await asyncio.wait_for(client.connect(), timeout=5)
            transactions = await asyncio.wait_for(client.get_transactions(self.expected_address, limit=30), timeout=8)
            for tx in transactions:
                if tx.in_msg is not None and normalize_hash(tx.in_msg).lower() == message_hash.lower():
                    return {"wallet_fee_nano": int(tx.total_fees.grams),
                            "wallet_sent_nano": sum(int(m.info.value.grams) for m in tx.out_msgs if hasattr(m.info, "value"))}
            return None
        finally:
            if own_client:
                await client.close()
