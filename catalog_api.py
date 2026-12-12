"""Narrow async client for the rental catalog API."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from urllib.parse import quote, urlsplit, parse_qs

import aiohttp


CATEGORIES = {
    "gifts": "Подарки",
    "usernames": "Юзернеймы",
    "numbers": "Номера",
}
SORTS = {
    "recently_touch": "Сначала новые",
    "price_per_day": "Цена за день ↑",
    "min_price": "Минимальная цена ↑",
    "duration_asc": "Сначала короткий срок",
    "duration_desc": "Сначала длинный срок",
    "item_num_asc": "По номеру ↑",
    "item_num_desc": "По номеру ↓",
}
GIFT_FILTERS = {"collection_address", "model", "symbol", "backdrop"}


class CatalogAPIError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def validate_fragment_connection(url: str) -> str:
    """Accept only a TON Connect v2 connection request for Fragment."""
    url = url.strip()
    if len(url) > 16000:
        raise ValueError("Ссылка слишком длинная.")
    try:
        parsed = urlsplit(url)
        if not (parsed.scheme == "tc" or (
            parsed.scheme == "https" and parsed.hostname in {"app.tonkeeper.com", "connect.tonhub.com"}
        )):
            raise ValueError
        query = parse_qs(parsed.query, strict_parsing=True)
        if any(len(query.get(key, [])) != 1 for key in ("v", "id", "r")):
            raise ValueError
        if query["v"][0] != "2" or not re.fullmatch(r"[0-9a-fA-F]{64}", query["id"][0]):
            raise ValueError
        request = json.loads(query["r"][0])
        manifest = urlsplit(request["manifestUrl"])
        if manifest.scheme != "https" or manifest.hostname != "fragment.com" or manifest.username or manifest.password or manifest.port not in (None, 443):
            raise ValueError
        items = request["items"]
        if not isinstance(items, list) or not items or any(
            not isinstance(item, dict) or item.get("name") not in {"ton_addr", "ton_proof"} for item in items
        ):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise ValueError("Нужна ссылка TON Connect из окна подключения NFT. Скопируйте новую ссылку через QR → Copy link.") from None
    return url


class CatalogAPIClient:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.session: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        timeout = aiohttp.ClientTimeout(total=15, connect=5, sock_read=10)
        self.session = aiohttp.ClientSession(
            timeout=timeout,
            headers={
                "Authorization": self.token,
                "Accept": "application/json",
                "User-Agent": "TON-Lease/1.0",
            },
        )

    async def close(self) -> None:
        if self.session and not self.session.closed:
            await self.session.close()

    async def _get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        if not self.token:
            raise CatalogAPIError("Catalog API token is not configured.")
        if not self.session or self.session.closed:
            raise CatalogAPIError("Catalog API client is not started.")
        url = self.base_url + path
        last_status: int | None = None
        for attempt in range(3):
            try:
                async with self.session.get(url, params=params) as response:
                    if response.status >= 500 and attempt < 2:
                        last_status = response.status
                        await asyncio.sleep(0.4 * (2 ** attempt))
                        continue
                    if response.status >= 400:
                        raise CatalogAPIError(
                            f"Catalog API returned HTTP {response.status}.",
                            response.status,
                        )
                    try:
                        payload = await response.json(content_type=None)
                    except (aiohttp.ContentTypeError, ValueError) as exc:
                        raise CatalogAPIError("Catalog API returned invalid JSON.") from exc
                    if not isinstance(payload, dict):
                        raise CatalogAPIError("Catalog API response has an unexpected shape.")
                    return payload
            except asyncio.TimeoutError as exc:
                if attempt < 2:
                    await asyncio.sleep(0.4 * (2 ** attempt))
                    continue
                raise CatalogAPIError("Catalog API request timed out.") from exc
            except aiohttp.ClientError as exc:
                if attempt < 2:
                    await asyncio.sleep(0.4 * (2 ** attempt))
                    continue
                raise CatalogAPIError("Catalog API could not be reached.") from exc
        raise CatalogAPIError("Catalog API is temporarily unavailable.", last_status)

    async def _post_json(self, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        """Send one POST request without retrying an operation with unknown side effects."""
        if not self.token:
            raise CatalogAPIError("Catalog API token is not configured.")
        if not self.session or self.session.closed:
            raise CatalogAPIError("Catalog API client is not started.")
        try:
            kwargs = {"json": body} if body is not None else {}
            async with self.session.post(self.base_url + path, **kwargs) as response:
                if response.status >= 400:
                    raise CatalogAPIError(
                        f"Catalog API returned HTTP {response.status}.", response.status
                    )
                try:
                    payload = await response.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError) as exc:
                    raise CatalogAPIError("Catalog API returned invalid JSON.") from exc
                if not isinstance(payload, dict):
                    raise CatalogAPIError("Catalog API response has an unexpected shape.")
                return payload
        except asyncio.TimeoutError as exc:
            raise CatalogAPIError("Catalog API request timed out.") from exc
        except aiohttp.ClientError as exc:
            raise CatalogAPIError("Catalog API could not be reached.") from exc

    async def available(
        self,
        category: str,
        *,
        cursor: str | None = None,
        sort_by: str = "recently_touch",
        filters: dict[str, str] | None = None,
        limit: int = 10,
    ) -> tuple[list[dict[str, Any]], str | None]:
        if category not in CATEGORIES:
            raise CatalogAPIError("Unknown catalog category.")
        if sort_by not in SORTS:
            sort_by = "recently_touch"
        params: dict[str, Any] = {"limit": max(1, min(100, limit)), "sort_by": sort_by}
        if cursor:
            params["cursor"] = cursor
        filters = filters or {}
        if category == "gifts":
            for key in GIFT_FILTERS:
                value = filters.get(key)
                if value:
                    params[key] = value[:160]
        path = f"/v1/rent/{category}/"
        payload = await self._get_json(path, params)
        items = payload.get("items")
        if not isinstance(items, list):
            raise CatalogAPIError("Catalog API response is missing its items list.")
        valid_items = [
            item
            for item in items
            if isinstance(item, dict)
            and isinstance(item.get("nft_address"), str)
            and isinstance(item.get("nft_name"), str)
        ]
        next_cursor = payload.get("cursor")
        if next_cursor is not None and not isinstance(next_cursor, str):
            raise CatalogAPIError("Catalog API returned an invalid pagination cursor.")
        return valid_items, next_cursor

    async def health_check(self) -> None:
        await self.available("gifts", limit=1)

    async def rent_quote(
        self, nft_address: str, duration_seconds: int, price_per_day: str
    ) -> dict[str, Any]:
        encoded_address = quote(nft_address, safe="")
        payload = await self._post_json(
            f"/v1/rent/{encoded_address}/pay/",
            {"duration": duration_seconds, "price_per_day": price_per_day},
        )
        transaction = payload.get("transaction")
        if not isinstance(transaction, dict):
            raise CatalogAPIError("Catalog API returned no transaction quote.")
        valid_until = transaction.get("validUntil")
        messages = transaction.get("messages")
        if not isinstance(valid_until, int) or not isinstance(messages, list) or not messages:
            raise CatalogAPIError("Catalog API returned an invalid transaction quote.")
        return transaction

    async def my_rented(self) -> list[dict[str, Any]]:
        """Read all active rentals belonging to the API-token wallet."""
        cursor: str | None = None
        seen_cursors: set[str] = set()
        items: list[dict[str, Any]] = []
        for _ in range(100):
            params: dict[str, Any] = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            payload = await self._get_json("/v1/rent/my-rented/", params)
            page = payload.get("items")
            if not isinstance(page, list):
                raise CatalogAPIError("Catalog API response is missing its rented items list.")
            items.extend(item for item in page if isinstance(item, dict))
            next_cursor = payload.get("cursor")
            if next_cursor is None:
                return items
            if not isinstance(next_cursor, str) or next_cursor in seen_cursors:
                raise CatalogAPIError("Catalog API returned an invalid pagination cursor.")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise CatalogAPIError("Catalog API rental pagination exceeded its safety limit.")

    async def get_login_code(self, nft_address: str) -> dict[str, Any]:
        encoded_address = quote(nft_address, safe="")
        await self._post_json(
            f"/v1/rent/{encoded_address}/toggle-login-code/", {"can_receive": 1}
        )
        return await self._post_json(f"/v1/rent/{encoded_address}/login-code/", None)

    async def connect_fragment(self, nft_address: str, tonconnect_url: str) -> dict[str, Any]:
        url = validate_fragment_connection(tonconnect_url)
        return await self._post_json(
            f"/v1/rent/{quote(nft_address, safe='')}/tonconnect/",
            {"tonconnect_url": url},
        )

    async def stars_price(self, quantity: int) -> int:
        if not 50 <= quantity <= 1_000_000:
            raise CatalogAPIError("Количество Stars должно быть от 50 до 1 000 000.")
        from decimal import Decimal, InvalidOperation, ROUND_CEILING
        result = await self._post_json("/v1/fragment/stars/price/", {"quantity": quantity})
        try:
            value = Decimal(str(result.get("gram", result.get("ton"))))
            if not value.is_finite() or value <= 0:
                raise ValueError
            return int((value * Decimal(1_000_000_000)).to_integral_value(rounding=ROUND_CEILING))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise CatalogAPIError("API вернул неверную цену Stars.") from exc

    async def stars_recipient(self, username: str) -> dict[str, Any]:
        result = await self._post_json("/v1/fragment/stars/recipient/", {"username": username})
        if not isinstance(result.get("name"), str):
            raise CatalogAPIError("Получатель Stars не найден.")
        return result

    async def buy_stars(self, username: str, quantity: int) -> dict[str, Any]:
        result = await self._post_json("/v1/fragment/stars/buy/", {
            "username": username, "quantity": quantity, "currency": "GRAM"
        })
        transaction = result.get("transaction")
        if not isinstance(transaction, dict):
            raise CatalogAPIError("API не вернул транзакцию для Stars.")
        return transaction

    async def extend_quote(self, nft_address: str, duration_seconds: int, price_per_day: str) -> dict[str, Any]:
        response = await self._post_json(
            f"/v1/rent/{quote(nft_address, safe='')}/extend/",
            {"duration": duration_seconds, "price_per_day": price_per_day},
        )
        transaction = response.get("transaction")
        if not isinstance(transaction, dict):
            raise CatalogAPIError("API returned no extension transaction.")
        return transaction
