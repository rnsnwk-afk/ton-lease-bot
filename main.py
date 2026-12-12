"""TON Lease Telegram bot. Rental catalog and optional Stars checkout."""
from __future__ import annotations

import asyncio
import csv
from decimal import Decimal, InvalidOperation
import fcntl
import hashlib
import html
import io
import json
import logging
import os
import re
import sqlite3
import time
from urllib.parse import quote
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from typing import Any

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Message, LinkPreviewOptions

from config import Settings, load_settings
from database import Database, utc_now
from catalog_api import CATEGORIES, GIFT_FILTERS, SORTS, CatalogAPIClient, CatalogAPIError, validate_fragment_connection
from rentals import (
    NFTBusyError,
    QuoteError,
    RentalOrders,
    format_ton,
    parse_transaction,
    same_message_intent,
    stars_price,
    transaction_total_nano,
)
from ton_sender import TonSender, TonSenderError, TonPreparationError
from stars_sales import StarSales, clean_username, sale_price_nano, invoice_amount


SETTINGS: Settings = load_settings()
os.umask(0o077)
for private_dir in (SETTINGS.data_dir, SETTINGS.log_dir, SETTINGS.backup_dir):
    private_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(private_dir, 0o700)
    except OSError:
        pass

logger = logging.getLogger("ton_lease")
logger.setLevel(logging.INFO)
handler = RotatingFileHandler(
    SETTINGS.log_dir / "ton_lease.log", maxBytes=1_000_000, backupCount=4, encoding="utf-8"
)
handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
logger.addHandler(handler)

db = Database(SETTINGS.database_path, SETTINGS.default_markup_percent)
catalog_api = CatalogAPIClient(SETTINGS.catalog_api_base_url, SETTINGS.catalog_api_token)
rental_orders = RentalOrders(db)
star_sales = StarSales(db)
ton_sender = TonSender(
    mnemonic=SETTINGS.ton_wallet_mnemonic,
    expected_address=SETTINGS.ton_wallet_address,
    wallet_version=SETTINGS.ton_wallet_version,
    network=SETTINGS.ton_network,
    api_key=SETTINGS.toncenter_api_key,
)
PREMIUM_ICONS = {
    # Telegram custom emoji from one pack, TgAndroidIcons.
    "gift": "5875180111744995604",
    "username": "5877465816030515018",
    "phone": "5897567714674741148",
    "box": "5924720918826848520",
    "profile": "5771887475421090729",
    "favorite": "5992453811510186287",
    "notifications": "5909201569898827582",
    "support": "5886666250158870040",
    "search": "5874960879434338403",
    "sort": "5839200986022812209",
    "next": "5877468380125990242",
    "back": "5877536313623711363",
    "home": "5967822972931542886",
    "document": "5877301185639091664",
    "check": "5920052658743283381",
    "reset": "5839200986022812209",
    "news": "5886506997066502636",
    "art": "5814690801665446789",
    "star": "5874948844935974490",
}
PREMIUM_EMOJI_ALT = {
    "gift": "🎁", "username": "🔗", "phone": "📞", "box": "📦",
    "profile": "👤", "favorite": "❤️", "notifications": "🔔",
    "support": "💬", "search": "🔎", "sort": "🔄", "next": "➡️",
    "back": "⬅️", "home": "🏠", "document": "📄", "check": "✅",
    "reset": "🔄", "news": "📰", "art": "🎨", "star": "⭐️",
}
CUSTOM_EMOJI_TAG = re.compile(r'<tg-emoji emoji-id="\d+">[^<]+</tg-emoji>\s?')


def premium_emoji(icon: str) -> str:
    return f'<tg-emoji emoji-id="{PREMIUM_ICONS[icon]}">{PREMIUM_EMOJI_ALT[icon]}</tg-emoji>'


def icon_button(text: str, *, icon: str | None = None, **kwargs: Any) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=text,
        icon_custom_emoji_id=PREMIUM_ICONS.get(icon) if icon else None,
        **kwargs,
    )


def without_custom_emoji_icons(markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    return markup.model_copy(
        update={
            "inline_keyboard": [
                [button.model_copy(update={"icon_custom_emoji_id": None}) for button in row]
                for row in markup.inline_keyboard
            ]
        }
    )


class CustomEmojiBot(Bot):
    """Retry rejected custom emoji without replacing them with ordinary emoji."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._custom_emoji_icons_allowed: bool | None = None
        self._custom_emoji_text_allowed: bool | None = None

    async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
        markup = getattr(method, "reply_markup", None)
        has_icons = isinstance(markup, InlineKeyboardMarkup) and any(
            button.icon_custom_emoji_id
            for row in markup.inline_keyboard
            for button in row
        )
        has_text_emoji = any(
            isinstance(getattr(method, field, None), str)
            and "<tg-emoji " in getattr(method, field)
            for field in ("text", "caption")
        )
        updates = {}
        if has_icons and self._custom_emoji_icons_allowed is False:
            updates["reply_markup"] = without_custom_emoji_icons(markup)
        if has_text_emoji and self._custom_emoji_text_allowed is False:
            updates.update({field: CUSTOM_EMOJI_TAG.sub("", getattr(method, field))
                            for field in ("text", "caption")
                            if isinstance(getattr(method, field, None), str)})
        if updates:
            method = method.model_copy(update=updates)
            has_icons = has_icons and "reply_markup" not in updates
            has_text_emoji = has_text_emoji and not any(field in updates for field in ("text", "caption"))
        try:
            result = await super().__call__(method, request_timeout)
        except TelegramBadRequest as exc:
            error = str(exc).casefold()
            if not (has_icons or has_text_emoji) or not any(term in error for term in ("emoji", "premium")):
                raise
            updates = {}
            if has_icons:
                self._custom_emoji_icons_allowed = False
                updates["reply_markup"] = without_custom_emoji_icons(markup)
            if has_text_emoji:
                self._custom_emoji_text_allowed = False
                updates.update({field: CUSTOM_EMOJI_TAG.sub("", getattr(method, field))
                                for field in ("text", "caption")
                                if isinstance(getattr(method, field, None), str)})
            logger.info("Telegram rejected custom emoji; retrying without emoji")
            method = method.model_copy(update=updates)
            return await super().__call__(method, request_timeout)
        if has_icons:
            self._custom_emoji_icons_allowed = True
        if has_text_emoji:
            self._custom_emoji_text_allowed = True
        return result


bot = CustomEmojiBot(
    SETTINGS.bot_token,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher()
background_task: asyncio.Task | None = None
instance_file = None
api_failure_count = 0
fulfillment_lock = asyncio.Lock()
checkout_lock = asyncio.Lock()
stars_sales_lock = asyncio.Lock()
catalog_price_cache: dict[tuple[str, int, str, int], tuple[int, int, int]] = {}
CATEGORY_KEYS = {"gifts": "gifts_enabled", "usernames": "usernames_enabled", "numbers": "numbers_enabled"}
FILTER_LABELS = {
    "collection_address": "адрес коллекции",
    "model": "модель",
    "symbol": "символ",
    "backdrop": "фон",
}
def esc(value: Any, limit: int = 300) -> str:
    text = str(value or "")
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return html.escape(text, quote=True)


def rental_ton_price_nano(amount_nano: int, markup_percent: int) -> int:
    if amount_nano <= 0 or not 0 <= markup_percent <= 100:
        raise ValueError("Неверная цена аренды.")
    base = amount_nano + SETTINGS.gas_reserve_nano
    return (base * (100 + markup_percent) + 99) // 100


def keeper_payment_url(amount_nano: int, memo: str, expires_at: int) -> str:
    return (f"https://app.keeperwallet.com/transfer/{quote(SETTINGS.ton_wallet_address, safe='')}"
            f"?amount={amount_nano}&text={quote(memo, safe='')}&exp={expires_at}")


def is_admin(user_id: int | None) -> bool:
    return user_id == SETTINGS.admin_id


def category_enabled(category: str) -> bool:
    return category in CATEGORIES and db.get_setting(f"category_enabled_{category}", "1") == "1"


def notification_interval_minutes() -> int:
    try:
        value = int(
            db.get_setting(
                "notification_interval_minutes",
                str(SETTINGS.notification_interval_seconds // 60),
            )
        )
    except ValueError:
        return max(15, SETTINGS.notification_interval_seconds // 60)
    return min(1440, max(15, value))


async def deny_admin(message: Message) -> bool:
    if message.from_user and is_admin(message.from_user.id):
        db.upsert_user(message.from_user)
        return False
    await message.answer("Команда доступна только владельцу бота.")
    return True


def main_keyboard() -> InlineKeyboardMarkup:
    category_icons = {"gifts": "gift", "usernames": "username", "numbers": "phone"}
    categories = [
        icon_button(
            CATEGORIES[key],
            icon=category_icons[key],
            callback_data=f"cat:{key}",
        )
        for key in CATEGORIES
        if category_enabled(key)
    ]
    rows = [categories[index : index + 2] for index in range(0, len(categories), 2)]
    rows.append([
        icon_button("Мои аренды", icon="box", callback_data="my_rents"),
        icon_button("Мои заказы", icon="document", callback_data="my_orders"),
    ])
    rows.append([icon_button("Купить Stars", icon="star", callback_data="buy_stars")])
    rows.append(
        [
            icon_button("Профиль", icon="profile", callback_data="profile"),
            icon_button("Избранное", icon="favorite", callback_data="favorites"),
        ]
    )
    rows.append(
        [
            icon_button("Уведомления", icon="notifications", callback_data="notifications"),
            icon_button("Поддержка", icon="support", url="https://t.me/cunemu"),
        ]
    )
    return InlineKeyboardMarkup(
        inline_keyboard=rows
    )


def admin_categories_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"{'Вкл' if category_enabled(category) else 'Выкл'} · {label}",
                    icon_custom_emoji_id=(PREMIUM_ICONS["check"] if category_enabled(category) else None),
                    callback_data=f"admin_category:{category}",
                )
            ]
            for category, label in CATEGORIES.items()
        ]
        + [[icon_button("Назад", icon="back", callback_data="menu")]]
    )


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[icon_button("В меню", icon="back", callback_data="menu")]]
    )


async def show_screen(message: Message, text: str, markup: InlineKeyboardMarkup,
                      *, photo_caption: bool = False) -> None:
    """Keep button navigation in one bot message when Telegram allows editing it."""
    author = getattr(message, "from_user", None)
    if author and getattr(author, "is_bot", False):
        try:
            if message.text:
                await message.edit_text(text, reply_markup=markup)
                return
            if photo_caption and message.photo and len(re.sub(r"<[^>]+>", "", text)) <= 1024:
                await message.edit_caption(caption=text, reply_markup=markup)
                return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
    await message.answer(text, reply_markup=markup)


def catalog_controls(category: str, state: dict[str, Any]) -> list[list[InlineKeyboardButton]]:
    controls = [
        [
            icon_button("Поиск", icon="search", callback_data=f"search:{category}"),
            icon_button("Сортировка", icon="sort", callback_data="sort_menu"),
        ]
    ]
    if category == "gifts":
        controls.append(
            [
                icon_button("Фильтр модели", icon="document", callback_data="filter:model"),
                icon_button("Фильтр фона", icon="art", callback_data="filter:backdrop"),
            ]
        )
        controls.append(
            [
                icon_button("Фильтр символа", icon="star", callback_data="filter:symbol"),
                icon_button("Коллекция", icon="username", callback_data="filter:collection_address"),
            ]
        )
    if state.get("next_cursor"):
        controls.append([icon_button("Ещё предложения", icon="next", callback_data="catalog_next")])
    controls.append([icon_button("В меню", icon="back", callback_data="menu")])
    return controls


def format_duration(seconds: Any) -> str:
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return "не указано"
    if total <= 0:
        return "не указано"
    days, remainder = divmod(total, 86400)
    if remainder == 0:
        return f"{days} дн."
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    tail = f" {hours} ч." if hours else ""
    if minutes:
        tail += f" {minutes} мин."
    return f"{days} дн.{tail}" if days else (tail.strip() or f"{total} сек.")


def nft_link(item: dict[str, Any], category: str) -> str:
    name = str(item.get("nft_name", "")).strip()
    if category == "gifts":
        match = re.fullmatch(r"([A-Za-z][A-Za-z0-9 ’'\-]*)\s+#(\d+)", name)
        if match:
            slug = re.sub(r"[^A-Za-z0-9]", "", match[1])
            return f"https://t.me/nft/{slug}-{match[2]}"
    if category == "usernames" and re.fullmatch(r"@?[A-Za-z0-9_]+", name):
        return "https://fragment.com/username/" + name.lstrip("@").lower()
    return "https://tonviewer.com/" + quote(str(item.get("nft_address", "")), safe="")


def format_item(item: dict[str, Any], category: str,
                price: tuple[int, int, int] | None = None) -> str:
    name = esc(item.get("nft_name", "Без названия"), 180)
    url = nft_link(item, category)
    lines = [f'{premium_emoji("gift")} <b><a href="{esc(url, 300)}">{name}</a></b>']
    attributes = item.get("attributes")
    labels = {"model": "Модель", "backdrop": "Фон", "symbol": "Символ"}
    if isinstance(attributes, list):
        for attr in attributes[:6]:
            if not isinstance(attr, dict):
                continue
            key = attr.get("trait_type") or attr.get("name") or attr.get("key")
            value = attr.get("value")
            if key is not None and value is not None:
                lines.append(f"{esc(labels.get(str(key).lower(), key), 40)}: {esc(value, 100)}")
    minimum = format_duration(item.get("min_duration"))
    maximum = format_duration(item.get("max_duration"))
    lines.append(f"\n{premium_emoji('document')} Срок аренды: {minimum}" + (f" — {maximum}" if minimum != maximum else ""))
    if price:
        days, stars, ton_nano = price
        lines.append(f"\n{premium_emoji('star')} <b>За {days} дн.: {stars} Stars или {format_ton(ton_nano)} TON</b>")
        lines.append("<i>Цену за выбранный срок покажем перед оплатой.</i>")
    else:
        lines.append("<i>Выберите срок, чтобы увидеть цену.</i>")
    return "\n".join(lines)


async def catalog_min_price(item: dict[str, Any]) -> tuple[int, int, int] | None:
    if not SETTINGS.payments_enabled:
        return None
    try:
        minimum = int(item["min_duration"])
        maximum = int(item["max_duration"])
        days = max(1, (minimum + 86399) // 86400)
        if days * 86400 > maximum:
            return None
        address = str(item["nft_address"])
        rate = str(item["price_per_day"])
        if not re.fullmatch(r"\d+", rate):
            return None
        markup = int(db.get_setting("markup_percent", str(SETTINGS.default_markup_percent)))
        key = (address, days, rate, markup)
        cached = catalog_price_cache.get(key)
        if cached and cached[0] > int(time.time()):
            return days, cached[1], cached[2]
        transaction = await asyncio.wait_for(
            catalog_api.rent_quote(address, days * 86400, rate), timeout=6)
        valid_until, messages = parse_transaction(transaction)
        amount = transaction_total_nano(messages)
        stars = stars_price(amount, SETTINGS.gas_reserve_nano, SETTINGS.stars_per_ton, markup)
        ton_nano = rental_ton_price_nano(amount, markup)
        if len(catalog_price_cache) >= 512:
            catalog_price_cache.clear()
        catalog_price_cache[key] = (min(valid_until, int(time.time()) + 120), stars, ton_nano)
        return days, stars, ton_nano
    except (CatalogAPIError, QuoteError, ValueError, TypeError, KeyError, TimeoutError):
        return None


def item_preview(item: dict[str, Any], category: str) -> LinkPreviewOptions:
    url = nft_link(item, category)
    if category == "gifts" and url.startswith("https://t.me/nft/"):
        return LinkPreviewOptions(url=url, prefer_large_media=True, show_above_text=True)
    return LinkPreviewOptions(is_disabled=True)


async def render_catalog_message(message: Message, user_id: int, text: str,
                                 markup: InlineKeyboardMarkup,
                                 preview: LinkPreviewOptions | None = None) -> None:
    state = db.get_state(user_id)
    kwargs = dict(text=text, reply_markup=markup,
                  link_preview_options=preview or LinkPreviewOptions(is_disabled=True))
    author = getattr(message, "from_user", None)
    source_is_text_bot_message = bool(author and getattr(author, "is_bot", False) and getattr(message, "text", None))
    message_id = message.message_id if source_is_text_bot_message else state.get("catalog_message_id")
    if message_id and state.get("catalog_chat_id") == message.chat.id:
        try:
            await bot.edit_message_text(chat_id=message.chat.id, message_id=message_id, **kwargs)
            if state.get("catalog_message_id") != message_id:
                state["catalog_message_id"] = message_id
                db.set_state(user_id, state)
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
    elif source_is_text_bot_message:
        try:
            await bot.edit_message_text(chat_id=message.chat.id, message_id=message_id, **kwargs)
            state["catalog_message_id"] = message_id
            state["catalog_chat_id"] = message.chat.id
            db.set_state(user_id, state)
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
    sent = await message.answer(**kwargs)
    state["catalog_message_id"] = sent.message_id
    state["catalog_chat_id"] = sent.chat.id
    db.set_state(user_id, state)


async def render_catalog_card(message: Message, user_id: int) -> None:
    state = db.get_state(user_id)
    ids = state.get("catalog_ids", [])
    index = int(state.get("catalog_index", 0))
    if not ids or not 0 <= index < len(ids):
        return
    saved = db.get_catalog_item(ids[index])
    if not saved:
        return
    category, item = saved
    price = await catalog_min_price(item)
    current = db.get_state(user_id)
    if (current.get("catalog_token") != state.get("catalog_token") or
        current.get("catalog_index") != index or current.get("catalog_ids", []) != ids):
        return
    favorite = db.is_favorite(user_id, category, str(item.get("nft_address", "")))
    rows = item_keyboard(ids[index], favorite).inline_keyboard
    rows.append([icon_button("Открыть NFT", icon="search", url=nft_link(item, category))])
    token = state["catalog_token"]
    nav = []
    if index > 0:
        nav.append(icon_button("Назад", icon="back", callback_data=f"cnav:{token}:{index-1}"))
    if index+1 < len(ids) or state.get("next_cursor"):
        nav.append(icon_button("Дальше", icon="next", callback_data=f"cnav:{token}:{index+1}"))
    if nav:
        rows.append(nav)
    rows.append([icon_button("Поиск", icon="search", callback_data=f"search:{category}"),
                 icon_button("Настроить выдачу", icon="sort", callback_data="catalog_options")])
    rows.append([icon_button("В меню", icon="back", callback_data="menu")])
    text = f"{premium_emoji('art')} <b>{esc(CATEGORIES[category])}</b> · {index+1}/{len(ids)}\n\n" + format_item(item, category, price)
    await render_catalog_message(message, user_id, text, InlineKeyboardMarkup(inline_keyboard=rows), item_preview(item, category))


def item_keyboard(item_id: int, favorite: bool) -> InlineKeyboardMarkup:
    label = "Убрать из избранного" if favorite else "В избранное"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [icon_button("Арендовать", icon="box", callback_data=f"rent:{item_id}")],
            [icon_button(label, icon="favorite", callback_data=f"fav:{item_id}")],
        ]
    )


def catalog_is_closed() -> bool:
    return (
        db.get_setting("maintenance_manual", "0") == "1"
        or db.get_setting("catalog_closed", "1") == "1"
        or not SETTINGS.catalog_api_token
    )


async def record_api_failure(exc: Exception) -> None:
    global api_failure_count
    api_failure_count += 1
    safe_message = str(exc)[:300]
    db.add_error("catalog", safe_message)
    logger.warning("Catalog API request failed (%s)", type(exc).__name__)
    if api_failure_count >= SETTINGS.api_failure_threshold:
        db.set_setting("catalog_closed", "1")


def record_api_success() -> None:
    global api_failure_count
    api_failure_count = 0
    db.set_setting("catalog_closed", "0")


async def fetch_catalog(
    category: str,
    cursor: str | None,
    sort_by: str,
    filters: dict[str, str],
    limit: int = 10,
) -> tuple[list[dict[str, Any]], str | None]:
    if not SETTINGS.catalog_api_token:
        raise CatalogAPIError("Catalog API token is not configured.")
    try:
        page = await catalog_api.available(
            category, cursor=cursor, sort_by=sort_by, filters=filters, limit=limit
        )
        record_api_success()
        return page
    except CatalogAPIError as exc:
        await record_api_failure(exc)
        raise


async def start_catalog(message: Message, user_id: int, category: str) -> None:
    if not user_id:
        return
    if not category_enabled(category):
        await message.answer("Эта категория временно отключена.", reply_markup=back_keyboard())
        return
    if db.get_setting("maintenance_manual", "0") == "1":
        await message.answer(
            "TON Lease временно недоступен из-за технических работ.",
            reply_markup=back_keyboard(),
        )
        return
    if catalog_is_closed():
        await message.answer(
            "Каталог временно недоступен. Проверьте настройки подключения и попробуйте позже.",
            reply_markup=back_keyboard(),
        )
        return
    db.set_state(
        user_id,
        {
            "mode": "catalog",
            "category": category,
            "filters": {},
            "sort": "recently_touch",
            "search": "",
            "cursor": None,
            "next_cursor": None,
            "page": 0,
        },
    )
    await show_catalog(message, user_id)


async def show_catalog(message: Message, user_id: int, *, use_next: bool = False) -> None:
    state = db.get_state(user_id)
    category = state.get("category")
    if category not in CATEGORIES:
        await message.answer("Сначала выберите категорию.", reply_markup=main_keyboard())
        return
    if not category_enabled(category):
        await message.answer("Эта категория временно отключена.", reply_markup=back_keyboard())
        return
    if db.get_setting("maintenance_manual", "0") == "1":
        await message.answer(
            "TON Lease временно недоступен из-за технических работ.",
            reply_markup=back_keyboard(),
        )
        return
    if catalog_is_closed():
        await message.answer(
            "Каталог временно закрыт на обслуживание.",
            reply_markup=back_keyboard(),
        )
        return

    cursor = state.get("next_cursor") if use_next else None
    search = str(state.get("search", "")).strip().casefold()
    filters = state.get("filters") if isinstance(state.get("filters"), dict) else {}
    sort_by = state.get("sort", "recently_touch")
    collected: list[dict[str, Any]] = []
    next_cursor = cursor
    try:
        for _ in range(5 if search and not use_next else 1):
            page, next_cursor = await fetch_catalog(
                category,
                next_cursor if (search and not use_next and collected) else cursor,
                sort_by,
                filters,
                10,
            )
            filtered = page
            if search:
                filtered = [
                    item for item in page if search in str(item.get("nft_name", "")).casefold()
                ]
            collected.extend(filtered)
            if collected or not next_cursor or not search or use_next:
                break
            cursor = next_cursor
        if use_next:
            state["page"] = int(state.get("page", 0)) + 1
        state["cursor"] = cursor
        state["next_cursor"] = next_cursor
        state["mode"] = "catalog"
        if not use_next:
            state["catalog_ids"] = []
            state["catalog_index"] = 0
            state.pop("catalog_token", None)
        db.set_state(user_id, state)
        if not collected:
            text = (
                "На проверенных страницах предложений не найдено."
                if search or filters
                else "В этой категории сейчас нет доступных предложений."
            )
            await render_catalog_message(
                message, user_id, text,
                markup=InlineKeyboardMarkup(
                    inline_keyboard=(
                        [[icon_button("Продолжить поиск", icon="next", callback_data="catalog_next")]]
                        if next_cursor else []
                    ) + (
                        [[icon_button("К предыдущей карточке", icon="back", callback_data=f"cnav:{state['catalog_token']}:{state.get('catalog_index', 0)}")]]
                        if state.get("catalog_ids") and state.get("catalog_token") else []
                    ) + [
                        [icon_button("Сбросить поиск и фильтры", icon="reset", callback_data=f"cat:{category}")],
                        [icon_button("В меню", icon="back", callback_data="menu")],
                    ]
                ),
            )
            return
        ids = state.get("catalog_ids", []) if use_next else []
        position = len(ids)
        ids.extend(db.save_catalog_item(category, item) for item in collected[:10])
        state["catalog_ids"] = ids
        state["catalog_index"] = position
        if not use_next or not state.get("catalog_token"):
            state["catalog_token"] = format(time.time_ns(), "x")[-10:]
        db.set_state(user_id, state)
        await render_catalog_card(message, user_id)
    except CatalogAPIError:
        await message.answer(
            "Не удалось получить каталог. Проверьте настройки API или попробуйте позже.",
            reply_markup=back_keyboard(),
        )
    except Exception as exc:
        db.add_error("catalog", type(exc).__name__)
        logger.exception("Catalog rendering failed")
        await message.answer("Не удалось показать каталог. Попробуйте позже.", reply_markup=back_keyboard())


async def show_menu(target: Message | CallbackQuery, user_id: int) -> None:
    welcome = db.get_setting("welcome_text", "Аренда NFT в Telegram.")
    text = (
        f"{premium_emoji('star')} <b>TON Lease</b>\n" + esc(welcome, 1800) + "\n\n"
        f"{premium_emoji('gift')} Аренда NFT · {premium_emoji('star')} покупка Stars\n"
        "Выберите раздел ниже. Стоимость аренды увидите до оплаты."
        + ("" if SETTINGS.payments_enabled else "\nСейчас доступны только котировки; приём оплаты выключен.")
    )
    if isinstance(target, CallbackQuery):
        if target.message:
            await show_screen(target.message, text, main_keyboard(), photo_caption=True)
        await target.answer()
    else:
        banner = db.get_setting("banner_file_id", "")
        if banner:
            try:
                await target.answer_photo(
                    banner,
                    caption=text,
                    reply_markup=main_keyboard(),
                )
                return
            except TelegramBadRequest:
                db.set_setting("banner_file_id", "")
        await target.answer(text, reply_markup=main_keyboard())


@dp.message(CommandStart())
async def command_start(message: Message) -> None:
    if not message.from_user:
        return
    db.upsert_user(message.from_user)
    await show_menu(message, message.from_user.id)


@dp.message(Command("admin"))
async def command_admin(message: Message) -> None:
    if await deny_admin(message):
        return
    await message.answer(
        "<b>Панель владельца</b>\n"
        "/stats [today|7d|30d|all|DATE DATE] [csv] — статистика\n/order ID — заказ\n/user ID — пользователь\n/refund RENTAL_ORDER_ID — возврат Stars после проверки аренды\n/confirmrent ID — подтвердить аренду после ручной проверки\n"
        "/finances — финансы и балансы\n/starsorder ID — продажа Stars\n/starsfinances — продажи Stars\n"
        "/setmarkup 20 — ставка для новых расчётов\n/maintenance — техработы\n"
        "/categories — доступные категории\n/setinterval 15 — интервал сводок\n"
        "/promo CODE DISCOUNT_PERCENT MAX_USES VALID_DAYS — сохранить промокод\n"
        "/promo_stats — статистика промокодов\n/setwelcome — изменить приветствие\n/setbanner — изменить баннер\n/setguide — загрузить 2 скриншота подключения\n/guide — посмотреть скриншоты\n/clearbanner — убрать баннер\n/broadcast — подготовить новость\n"
        "/backup — резервная копия\n/errors — ошибки\n/health — состояние API\n/cancel — отменить сценарий"
    )


@dp.message(Command("paysupport"))
async def command_paysupport(message: Message) -> None:
    await message.answer(
        "По вопросам оплаты и возврата Stars напишите @cunemu. "
        "Укажите номер заказа из раздела «Профиль → История заказов». "
        "Не отправляйте пароли и секретные слова кошелька."
    )


@dp.message(Command("help"))
async def command_help(message: Message) -> None:
    if message.from_user and is_admin(message.from_user.id):
        await command_admin(message)
    else:
        await message.answer(
            "Используйте кнопки меню для каталога, профиля, избранного и уведомлений.",
            reply_markup=main_keyboard(),
        )


@dp.message(Command("categories"))
async def command_categories(message: Message) -> None:
    if await deny_admin(message):
        return
    await message.answer(
        "Включение категорий в пользовательском меню:",
        reply_markup=admin_categories_keyboard(),
    )


@dp.callback_query(F.data.startswith("admin_category:"))
async def callback_admin_category(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    category = callback.data.split(":", 1)[1] if callback.data else ""
    if category not in CATEGORIES:
        await callback.answer("Неизвестная категория.", show_alert=True)
        return
    enabled = not category_enabled(category)
    db.set_setting(f"category_enabled_{category}", "1" if enabled else "0")
    db.add_admin_action(SETTINGS.admin_id, "set_category", f"{category}:{int(enabled)}")
    await callback.answer("Категория включена." if enabled else "Категория отключена.")
    if callback.message:
        await callback.message.edit_reply_markup(reply_markup=admin_categories_keyboard())


@dp.message(Command("setinterval"))
async def command_setinterval(message: Message) -> None:
    if await deny_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    try:
        minutes = int(parts[1]) if len(parts) == 2 else 0
    except ValueError:
        minutes = 0
    if not 15 <= minutes <= 1440:
        await message.answer("Формат: /setinterval 15..1440 (минуты). Минимум — 15 минут.")
        return
    previous = notification_interval_minutes()
    db.set_setting("notification_interval_minutes", str(minutes))
    db.add_admin_action(SETTINGS.admin_id, "set_notification_interval", f"{previous}->{minutes}")
    await message.answer(f"Интервал сохранён: {minutes} мин. Он вступит в силу со следующего цикла.")


@dp.callback_query(F.data == "menu")
async def callback_menu(callback: CallbackQuery) -> None:
    if callback.from_user:
        db.set_state(callback.from_user.id, None)
        await show_menu(callback, callback.from_user.id)


@dp.callback_query(F.data.startswith("cat:"))
async def callback_category(callback: CallbackQuery) -> None:
    category = callback.data.split(":", 1)[1] if callback.data else ""
    if category not in CATEGORIES or not callback.from_user or not callback.message:
        await callback.answer("Неверная категория.", show_alert=True)
        return
    if not category_enabled(category):
        await callback.answer("Эта категория временно отключена.", show_alert=True)
        return
    db.upsert_user(callback.from_user)
    db.set_state(callback.from_user.id, {})
    await callback.answer()
    await start_catalog(callback.message, callback.from_user.id, category)


@dp.callback_query(F.data.startswith("search:"))
async def callback_search(callback: CallbackQuery) -> None:
    category = callback.data.split(":", 1)[1] if callback.data else ""
    if category not in CATEGORIES or not callback.from_user or not callback.message:
        await callback.answer("Неверная категория.", show_alert=True)
        return
    db.upsert_user(callback.from_user)
    db.set_state(
        callback.from_user.id,
        {**db.get_state(callback.from_user.id), "mode": "search", "category": category, "filters": db.get_state(callback.from_user.id).get("filters", {}), "sort": db.get_state(callback.from_user.id).get("sort", "recently_touch")},
    )
    await callback.answer()
    await show_screen(callback.message,
        "<b>Поиск по каталогу</b>\nОтправьте часть названия. Поиск работает по загруженным страницам.",
        InlineKeyboardMarkup(inline_keyboard=[
            [icon_button("К карточке", icon="back", callback_data="catalog_back")],
            [icon_button("В меню", icon="home", callback_data="menu")],
        ]))


@dp.callback_query(F.data == "sort_menu")
async def callback_sort_menu(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    state = db.get_state(callback.from_user.id)
    if state.get("mode") != "catalog":
        await callback.answer("Сначала откройте категорию.", show_alert=True)
        return
    keyboard = [
        [icon_button(label, icon="sort", callback_data=f"sort:{key}")]
        for key, label in SORTS.items()
    ]
    keyboard.append([icon_button("К карточке", icon="back", callback_data="catalog_back")])
    await callback.answer()
    await show_screen(callback.message, "<b>Сортировка</b>\nВыберите порядок предложений:",
                      InlineKeyboardMarkup(inline_keyboard=keyboard))


@dp.callback_query(F.data.startswith("sort:"))
async def callback_sort(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    value = callback.data.split(":", 1)[1] if callback.data else ""
    if value not in SORTS:
        await callback.answer("Неверная сортировка.", show_alert=True)
        return
    state = db.get_state(callback.from_user.id)
    if state.get("mode") != "catalog" or state.get("category") not in CATEGORIES:
        await callback.answer("Сначала откройте каталог.", show_alert=True)
        return
    state["sort"] = value
    state["next_cursor"] = None
    db.set_state(callback.from_user.id, state)
    await callback.answer()
    await show_catalog(callback.message, callback.from_user.id)


@dp.callback_query(F.data.startswith("filter:"))
async def callback_filter(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    key = callback.data.split(":", 1)[1] if callback.data else ""
    state = db.get_state(callback.from_user.id)
    category = state.get("category")
    if category != "gifts" or key not in GIFT_FILTERS:
        await callback.answer("Этот фильтр поддерживается только для подарков.", show_alert=True)
        return
    db.upsert_user(callback.from_user)
    db.set_state(
        callback.from_user.id,
        {**state, "mode": "filter", "category": category, "filter_key": key, "filters": state.get("filters", {}), "sort": state.get("sort", "recently_touch"), "search": state.get("search", "")},
    )
    await callback.answer()
    await show_screen(callback.message, f"<b>Фильтр: {FILTER_LABELS[key]}</b>\nОтправьте значение текстом.",
        InlineKeyboardMarkup(inline_keyboard=[
            [icon_button("К карточке", icon="back", callback_data="catalog_back")],
            [icon_button("В меню", icon="home", callback_data="menu")],
        ]))


@dp.callback_query(F.data == "catalog_options")
async def callback_catalog_options(callback: CallbackQuery) -> None:
    state = db.get_state(callback.from_user.id)
    if state.get("mode") != "catalog" or not callback.message or state.get("category") not in CATEGORIES:
        await callback.answer("Откройте каталог заново.")
        return
    await callback.answer()
    controls = catalog_controls(state["category"], state)
    controls = [row for row in controls if not any(b.callback_data == "catalog_next" for b in row)]
    if state.get("catalog_token"):
        controls.insert(0, [icon_button("К карточке", icon="back", callback_data=f"cnav:{state['catalog_token']}:{state.get('catalog_index', 0)}")])
    await render_catalog_message(callback.message, callback.from_user.id,
        f"<b>Настройки каталога</b>\nСортировка: {esc(SORTS.get(state.get('sort'), 'Сначала новые'))}",
        InlineKeyboardMarkup(inline_keyboard=controls))


@dp.callback_query(F.data == "catalog_back")
async def callback_catalog_back(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    state = db.get_state(callback.from_user.id)
    if not state.get("catalog_ids"):
        await callback.answer("Карточка уже недоступна. Откройте категорию заново.", show_alert=True)
        return
    state["mode"] = "catalog"
    db.set_state(callback.from_user.id, state)
    await callback.answer()
    await render_catalog_card(callback.message, callback.from_user.id)


@dp.callback_query(F.data.startswith("cnav:"))
async def callback_catalog_card(callback: CallbackQuery) -> None:
    if not callback.message or not callback.from_user:
        await callback.answer()
        return
    state = db.get_state(callback.from_user.id)
    try:
        _, token, raw_index = callback.data.split(":")
        index = int(raw_index)
    except (ValueError, AttributeError):
        await callback.answer("Откройте каталог заново.")
        return
    if (state.get("mode") != "catalog" or token != state.get("catalog_token")
        or index < 0 or index > len(state.get("catalog_ids", []))):
        await callback.answer("Карточка устарела. Откройте каталог заново.")
        return
    if catalog_is_closed() or not category_enabled(state.get("category", "")):
        await callback.answer("Каталог временно недоступен.", show_alert=True)
        return
    await callback.answer()
    if index == len(state.get("catalog_ids", [])):
        if state.get("next_cursor"):
            await show_catalog(callback.message, callback.from_user.id, use_next=True)
        return
    state["catalog_index"] = index
    db.set_state(callback.from_user.id, state)
    await render_catalog_card(callback.message, callback.from_user.id)


@dp.callback_query(F.data == "catalog_next")
async def callback_catalog_next(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    state = db.get_state(callback.from_user.id)
    if state.get("mode") != "catalog" or not state.get("next_cursor"):
        await callback.answer("Следующей страницы нет.", show_alert=True)
        return
    await callback.answer()
    await show_catalog(callback.message, callback.from_user.id, use_next=True)


@dp.callback_query(F.data.startswith("fav:"))
async def callback_favorite(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer()
        return
    try:
        item_id = int(callback.data.split(":", 1)[1])
    except (ValueError, AttributeError):
        await callback.answer("Карточка устарела.", show_alert=True)
        return
    row = db.get_catalog_item(item_id)
    if not row:
        await callback.answer("Карточка устарела. Откройте каталог снова.", show_alert=True)
        return
    category, item = row
    db.upsert_user(callback.from_user)
    added = db.toggle_favorite(callback.from_user.id, category, item)
    await callback.answer("Добавлено в избранное." if added else "Удалено из избранного.")
    state = db.get_state(callback.from_user.id)
    if callback.message and state.get("mode") == "catalog" and callback.message.message_id == state.get("catalog_message_id"):
        await render_catalog_card(callback.message, callback.from_user.id)


def duration_keyboard(item_id: int, minimum: int, maximum: int) -> InlineKeyboardMarkup:
    days = sorted({d for d in (minimum, 1, 3, 7, 30) if minimum <= d <= maximum})
    buttons = [icon_button(f"{day} дн.", icon="document", callback_data=f"rentdays:{item_id}:{day}") for day in days]
    return InlineKeyboardMarkup(inline_keyboard=[buttons[i:i+3] for i in range(0, len(buttons), 3)] + back_keyboard().inline_keyboard)


@dp.callback_query(F.data.startswith("rentdays:"))
async def callback_rent_days(callback: CallbackQuery) -> None:
    if not callback.message or callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    try:
        _, item_id, days = callback.data.split(":")
        item_id, days = int(item_id), int(days)
    except (ValueError, AttributeError):
        await callback.answer("Откройте карточку снова.")
        return
    state = db.get_state(callback.from_user.id)
    if state.get("mode") != "rent_duration" or state.get("item_id") != item_id:
        await callback.answer("Выбор срока устарел. Нажмите «Арендовать» снова.")
        return
    await callback.answer()
    await send_rental_quote(callback.message, callback.from_user.id, item_id, days)


@dp.callback_query(F.data.startswith("rent:"))
async def callback_rent(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    if callback.message.chat.type != "private":
        await callback.answer("Откройте личный чат с ботом для котировки.", show_alert=True)
        return
    try:
        item_id = int(callback.data.split(":", 1)[1])
    except (ValueError, AttributeError):
        await callback.answer("Карточка устарела.", show_alert=True)
        return
    saved = db.get_catalog_item(item_id)
    if not saved:
        await callback.answer("Карточка устарела. Откройте каталог снова.", show_alert=True)
        return
    category, item = saved
    if catalog_is_closed() or not category_enabled(category):
        await callback.answer("Оформление временно недоступно.", show_alert=True)
        return
    try:
        minimum = int(item.get("min_duration"))
        maximum = int(item.get("max_duration"))
    except (TypeError, ValueError):
        await callback.answer("Срок аренды не указан.", show_alert=True)
        return
    if minimum <= 0 or maximum < minimum:
        await callback.answer("Для этого предложения указан неверный срок.", show_alert=True)
        return
    min_days = max(1, (minimum + 86399) // 86400)
    max_days = maximum // 86400
    if max_days < min_days:
        await callback.answer("Срок нельзя выбрать целым числом дней.", show_alert=True)
        return
    db.upsert_user(callback.from_user)
    db.set_state(callback.from_user.id, {"mode": "rent_duration", "item_id": item_id})
    await callback.answer()
    await callback.message.answer(
        f"Выберите срок кнопкой или введите число дней: от {min_days} до {max_days}.\n"
        "Перед оплатой покажем полную стоимость.",
        reply_markup=duration_keyboard(item_id, min_days, max_days),
    )


async def send_rental_quote(message: Message, user_id: int, item_id: int, days: int) -> None:
    saved = db.get_catalog_item(item_id)
    if not saved:
        db.set_state(user_id, None)
        await message.answer("Карточка устарела. Откройте каталог снова.", reply_markup=back_keyboard())
        return
    category, item = saved
    if catalog_is_closed() or not category_enabled(category):
        db.set_state(user_id, None)
        await message.answer("Оформление временно недоступно.", reply_markup=back_keyboard())
        return
    try:
        minimum = int(item.get("min_duration"))
        maximum = int(item.get("max_duration"))
        duration_seconds = days * 86400
        if days < 1 or not minimum <= duration_seconds <= maximum:
            raise ValueError
        price_per_day = item.get("price_per_day")
        if not isinstance(price_per_day, str) or not re.fullmatch(r"\d+", price_per_day):
            raise QuoteError("У предложения указана неверная цена за день.")
    except (TypeError, ValueError):
        await message.answer("Выберите число дней внутри указанного диапазона.")
        return
    try:
        transaction = await catalog_api.rent_quote(
            str(item["nft_address"]), duration_seconds, price_per_day
        )
        valid_until, tx_messages = parse_transaction(transaction)
        amount_nano = transaction_total_nano(tx_messages)
    except (CatalogAPIError, QuoteError, KeyError) as exc:
        db.set_state(user_id, None)
        await message.answer(
            f"Не удалось получить котировку: {esc(exc, 240)}", reply_markup=back_keyboard()
        )
        return

    db.set_state(user_id, None)
    order_id: str | None = None
    stars = 0
    markup_percent = int(db.get_setting("markup_percent", str(SETTINGS.default_markup_percent)))
    if SETTINGS.payments_enabled:
        try:
            await ton_sender.validate_wallet()
            ton_sender.validate_transaction(transaction)
            stars = stars_price(
                amount_nano, SETTINGS.gas_reserve_nano, SETTINGS.stars_per_ton, markup_percent
            )
            order_id = rental_orders.create_quote(
                user_id=user_id,
                category=category,
                nft_address=str(item["nft_address"]),
                nft_name=str(item.get("nft_name") or "Без названия"),
                duration_seconds=duration_seconds,
                price_per_day=price_per_day,
                amount_nano=amount_nano,
                stars_amount=stars,
                markup_percent=markup_percent,
                transaction=transaction,
                valid_until=valid_until,
            )
        except (QuoteError, TonSenderError, NFTBusyError) as exc:
            logger.info("Quote created but checkout unavailable (%s)", type(exc).__name__)

    expiry = datetime.fromtimestamp(valid_until, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"{premium_emoji('document')} <b>Стоимость аренды</b>",
        f"{premium_emoji('gift')} {esc(item.get('nft_name', 'Без названия'), 180)}",
        f"{premium_emoji('document')} Срок: {days} дн.",
    ]
    if not SETTINGS.payments_enabled:
        lines.append(f"Ориентир: {format_ton(amount_nano)} TON")
        lines.append("Оплата сейчас недоступна.")
    elif order_id:
        lines.append(f"\n{premium_emoji('star')} <b>Итого: {stars} Stars</b>")
        lines.append(f"<b>Или {format_ton(rental_ton_price_nano(amount_nano, markup_percent))} TON</b>")
        lines.append(f"Цена действует до {esc(expiry, 40)}.")
    else:
        lines.append("Оплата сейчас недоступна. Попробуйте позже.")
    rows: list[list[InlineKeyboardButton]] = []
    if order_id:
        rows.append([icon_button("Оплатить Stars", icon="star", callback_data=f"rent_confirm:{order_id}")])
        rows.append([icon_button("Оплатить TON в Keeper", icon="document", callback_data=f"rent_ton:{order_id}")])
    rows.append([icon_button("В меню", icon="back", callback_data="menu")])
    await show_screen(message, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data.startswith("rent_ton:"))
async def callback_rent_ton(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    if callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    order_id = callback.data.split(":", 1)[1]
    async with checkout_lock:
        row = rental_orders.get(order_id)
        if not row or int(row["user_id"]) != callback.from_user.id:
            await callback.answer("Заказ не найден.", show_alert=True)
            return
        if row["status"] == "ton_pending":
            await callback.answer()
            await show_ton_rental_status(callback.message, row)
            return
        if (not SETTINGS.payments_enabled or catalog_is_closed() or not category_enabled(row["category"])
            or row["status"] != "quoted" or int(row["valid_until"]) <= int(time.time()) + 15):
            await callback.answer("Цена устарела. Откройте предложение и выберите срок заново.", show_alert=True)
            return
        try:
            await ton_sender.validate_wallet()
            ton_sender.validate_transaction(json.loads(row["transaction_json"]))
            if rental_orders.wallet_uncertain():
                raise TonSenderError("Кошелёк ожидает подтверждения другого перевода.")
            price_nano = rental_ton_price_nano(int(row["quote_amount_nano"]), int(row["markup_percent"]))
            memo = f"TLRENT-{order_id}"
            expires = int(time.time()) + 900
            url = keeper_payment_url(price_nano, memo, expires)
            created = rental_orders.mark_ton_pending(order_id, price_nano, memo, url, expires)
        except (TonSenderError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            await callback.answer("Не удалось подготовить счёт TON. Попробуйте позже.", show_alert=True)
            return
        if not created:
            await callback.answer("Этот расчёт уже использован. Откройте предложение заново.", show_alert=True)
            return
    await callback.answer()
    await show_ton_rental_status(callback.message, rental_orders.get(order_id))


async def show_ton_rental_status(message: Message, row: Any) -> None:
    status = {
        "ton_pending": "ожидаем оплату", "expired": "время оплаты истекло",
        "ton_review": "платёж проверяется", "paid": "оплата получена",
        "sending": "оформляем аренду", "needs_review": "аренда проверяется",
        "active": "аренда действует", "completed": "аренда завершена",
    }.get(row["status"], esc(row["status"], 40))
    text = (
        f"{premium_emoji('document')} <b>Аренда · оплата TON</b>\n\n"
        f"{esc(row['nft_name'], 180)}\n"
        f"Срок: {int(row['duration_seconds']) // 86400} дн.\n"
        f"<b>К оплате: {format_ton(int(row['ton_price_nano']))} TON</b>\n"
        f"Статус: {status}\n"
        f"Заказ: <code>{esc(row['order_id'], 48)}</code>"
    )
    if row["status"] == "ton_pending":
        expiry = datetime.fromtimestamp(int(row["ton_invoice_expires_at"]), timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        text += (f"\n\nКошелёк: <code>{esc(SETTINGS.ton_wallet_address, 120)}</code>"
                 f"\nКомментарий: <code>{esc(row['ton_invoice_memo'], 80)}</code>"
                 f"\nОплатите до {esc(expiry, 40)}. Сохраните комментарий без изменений.")
        if int(row["ton_received_nano"] or 0):
            text += f"\nПоступило: {format_ton(int(row['ton_received_nano']))} TON."
    elif row["status"] == "ton_review":
        text += (f"\nПоступило: {format_ton(int(row['ton_received_nano'] or 0))} TON."
                 "\nЗаказ требует проверки. Поддержка поможет с оформлением или возвратом.")
    buttons = []
    if row["status"] == "ton_pending" and row["ton_invoice_url"]:
        buttons.append([icon_button("Оплатить в Keeper", icon="check", url=row["ton_invoice_url"])])
    if row["status"] in {"ton_pending", "expired", "ton_review", "paid", "sending", "needs_review"}:
        buttons.append([icon_button("Проверить оплату", icon="search", callback_data=f"rent_ton_status:{row['order_id']}")])
    if row["status"] in {"expired", "active", "completed"}:
        buttons.append([icon_button("Мои аренды", icon="box", callback_data="my_rents")])
    buttons.append([icon_button("Поддержка", icon="support", url="https://t.me/cunemu")])
    buttons.append([icon_button("В меню", icon="home", callback_data="menu")])
    await show_screen(message, text, InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("rent_ton_status:"))
async def callback_rent_ton_status(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    if callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    order_id = callback.data.split(":", 1)[1]
    row = rental_orders.get(order_id)
    if not row or int(row["user_id"]) != callback.from_user.id or row["payment_method"] != "ton":
        await callback.answer("Заказ не найден.", show_alert=True)
        return
    await callback.answer()
    await reconcile_ton_rentals(order_id)
    await show_ton_rental_status(callback.message, rental_orders.get(order_id))


@dp.callback_query(F.data.startswith("rent_confirm:"))
async def callback_rent_confirm(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        return
    if not SETTINGS.payments_enabled:
        await callback.answer("Платежи выключены.", show_alert=True)
        return
    order_id = callback.data.split(":", 1)[1]
    row = rental_orders.get(order_id)
    if not row or int(row["user_id"]) != callback.from_user.id:
        await callback.answer("Котировка не найдена.", show_alert=True)
        return
    if catalog_is_closed() or not category_enabled(row["category"]):
        await callback.answer("Оформление временно недоступно.", show_alert=True)
        return
    if row["status"] != "quoted":
        await callback.answer("Эта котировка уже использована или истекла.", show_alert=True)
        return
    if int(row["valid_until"]) <= int(time.time()) + 15:
        try:
            transaction = await order_fresh_quote(row)
            valid_until, messages = parse_transaction(transaction)
            amount_nano = transaction_total_nano(messages)
            ton_sender.validate_transaction(transaction)
            updated_stars = stars_price(
                amount_nano, SETTINGS.gas_reserve_nano, SETTINGS.stars_per_ton,
                int(row["markup_percent"]),
            )
        except (CatalogAPIError, QuoteError, TonSenderError) as exc:
            await callback.answer("Не удалось обновить котировку.", show_alert=True)
            await callback.message.answer(f"Котировка не обновилась: {esc(exc, 180)}")
            return
        if not rental_orders.refresh_quote(order_id, amount_nano, updated_stars, transaction, valid_until):
            await callback.answer("Котировка уже изменилась.", show_alert=True)
            return
        await callback.answer("Цена обновлена. Подтвердите её заново.", show_alert=True)
        await show_screen(callback.message,
            f"Цена обновилась: <b>{updated_stars} Stars</b>.\n"
            "Проверьте итог и подтвердите ещё раз.",
            InlineKeyboardMarkup(inline_keyboard=[[
                icon_button("Подтвердить цену", icon="check", callback_data=f"rent_confirm:{order_id}")
            ]]),
        )
        return
    if not rental_orders.mark_pending_payment(order_id, int(row["stars_amount"])):
        await callback.answer("Котировка уже использована.", show_alert=True)
        return
    await callback.answer()
    try:
        await bot.send_invoice(
            chat_id=callback.from_user.id,
            title="Продление аренды" if row["parent_order_id"] else "Аренда цифрового объекта",
            description=f"{str(row['nft_name'])[:160]} — {'новый общий срок' if row['parent_order_id'] else 'срок'} {int(row['duration_seconds']) // 86400} дн.",
            payload=f"rent:{order_id}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="Аренда", amount=int(row["stars_amount"]))],
        )
    except Exception as exc:
        rental_orders.transition(order_id, "pending_payment", "failed", refund_error="invoice_send_failed")
        logger.warning("Could not send rental invoice (%s)", type(exc).__name__)
        await callback.message.answer("Не удалось выставить счёт. Запросите новую котировку.")


def order_help_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [icon_button("Поддержка по заказу", icon="support", url="https://t.me/cunemu")],
        [icon_button("Мои аренды", icon="box", callback_data="my_rents")],
        [icon_button("В меню", icon="home", callback_data="menu")],
    ])


async def alert_admin_review(order_id: str, reason: str) -> None:
    try:
        row = rental_orders.get(order_id)
        action = (
            "Проверьте входящий TON, аренду в API и блокчейн. Если аренда выдана — /confirmrent ID; "
            "иначе организуйте ручной возврат TON покупателю."
            if row and row["payment_method"] == "ton" else
            "Проверьте аренду в API и блокчейн. Если аренда выдана — /confirmrent ID; иначе проверьте возможность /refund ID."
        )
        await bot.send_message(
            SETTINGS.admin_id,
            f"Заказ <code>{esc(order_id, 48)}</code> требует ручной проверки.\n{esc(reason, 500)}\n"
            + action,
        )
    except Exception as exc:
        logger.warning("Could not alert admin about rental order (%s)", type(exc).__name__)


async def refund_rental_order(order_id: str, reason: str, *, owner_override: bool = False) -> bool:
    row = rental_orders.get(order_id)
    if not row or not row["charge_id"]:
        return False
    if row["refund_status"] == "refunded" or row["status"] == "refunded":
        return True
    preserve_rental = owner_override and row["status"] in {"active", "completed"}
    pending_status = row["status"] if preserve_rental else "refund_pending"
    expected = (row["status"],) if owner_override else ("paid", "refund_pending", "needs_review")
    if not rental_orders.transition(
        order_id, expected, pending_status,
        refund_status="pending", refund_error=reason[:300],
    ):
        return False
    try:
        refunded = await bot.refund_star_payment(
            user_id=int(row["user_id"]),
            telegram_payment_charge_id=str(row["charge_id"]),
        )
        if not refunded:
            raise RuntimeError("Telegram did not confirm the Stars refund")
    except Exception as exc:
        rental_orders.transition(
            order_id, ("active", "completed") if preserve_rental else ("refund_pending",),
            rental_orders.get(order_id)["status"],
            refund_error=f"{reason}; refund API failed: {type(exc).__name__}",
        )
        await alert_admin_review(order_id, "Возврат Stars не выполнен автоматически; повторите /refund.")
        return False
    current_status = rental_orders.get(order_id)["status"]
    rental_orders.transition(order_id, current_status, current_status if preserve_rental else "refunded",
                             refund_status="refunded", refund_error=reason[:300])
    try:
        await send_order_notification(
            int(row["user_id"]),
            f"Оплата за заказ <code>{esc(order_id, 48)}</code> возвращена в Stars. Причина: {esc(reason, 250)}",
        )
    except Exception:
        pass
    return True


async def handle_unfulfilled_rental(order_id: str, reason: str) -> None:
    row = rental_orders.get(order_id)
    if not row:
        return
    if row["payment_method"] != "ton":
        await refund_rental_order(order_id, reason)
        return
    if rental_orders.transition(order_id, ("paid", "sending"), "needs_review", refund_error=reason[:300]):
        await alert_admin_review(order_id, reason)
        try:
            await bot.send_message(int(row["user_id"]),
                f"Платёж TON по заказу <code>{esc(order_id, 48)}</code> получен. "
                "Оформление требует проверки; поддержка поможет с арендой или возвратом.",
                reply_markup=order_help_keyboard())
        except Exception:
            logger.warning("Could not notify buyer about TON rental review")


async def order_fresh_quote(row: Any) -> dict[str, Any]:
    if row["parent_order_id"]:
        parent = rental_orders.get(row["parent_order_id"])
        if not parent or parent["user_id"] != row["user_id"] or parent["status"] != "active" or int(parent["end_time"]) <= int(time.time()):
            raise QuoteError("Исходная аренда уже закончилась.")
        active = await catalog_api.my_rented()
        current = next((i for i in active if i.get("nft_address") == row["nft_address"]), None)
        if not current or current.get("end_time") != row["previous_end_time"]:
            raise QuoteError("Срок аренды изменился. Запросите новое продление.")
        return await catalog_api.extend_quote(row["nft_address"], int(row["duration_seconds"]), row["price_per_day"])
    return await catalog_api.rent_quote(row["nft_address"], int(row["duration_seconds"]), row["price_per_day"])


async def process_paid_rental(order_id: str) -> None:
    async with fulfillment_lock:
        if rental_orders.wallet_uncertain():
            return  # Paid orders remain durable in SQLite and are retried after reconciliation.
        try:
            await _process_paid_rental(order_id)
        except Exception as exc:
            row = rental_orders.get(order_id)
            if row and row["status"] == "sending":
                rental_orders.transition(order_id, "sending", "needs_review", refund_error="unexpected_send_error")
            await alert_admin_review(order_id, "Обработка прервана: " + type(exc).__name__)


async def _process_paid_rental(order_id: str) -> None:
    row = rental_orders.get(order_id)
    if not row or row["status"] != "paid":
        return
    try:
        fresh_transaction = await order_fresh_quote(row)
        valid_until, messages = parse_transaction(fresh_transaction)
        fresh_amount = transaction_total_nano(messages)
    except (CatalogAPIError, QuoteError) as exc:
        await handle_unfulfilled_rental(order_id, f"Не удалось подтвердить котировку: {type(exc).__name__}")
        return

    try:
        quoted_transaction = json.loads(row["transaction_json"])
        quoted_messages = quoted_transaction.get("messages")
    except (TypeError, json.JSONDecodeError, AttributeError):
        quoted_messages = None
    if not isinstance(quoted_messages, list) or not same_message_intent(quoted_messages, messages):
        await handle_unfulfilled_rental(order_id, "Получатели или payload транзакции изменились после котировки")
        return

    original_amount = int(row["quote_amount_nano"])
    try:
        from decimal import Decimal, InvalidOperation

        increase = Decimal(max(0, fresh_amount - original_amount)) * 100 / Decimal(original_amount)
        tolerance = Decimal(SETTINGS.price_tolerance_percent)
    except Exception:
        await handle_unfulfilled_rental(order_id, "Не удалось проверить изменение цены")
        return
    if increase > tolerance:
        await handle_unfulfilled_rental(order_id, "Итоговая сумма выросла после оплаты")
        return
    try:
        ton_sender.validate_transaction(fresh_transaction)
    except TonSenderError as exc:
        await handle_unfulfilled_rental(order_id, f"Транзакция не прошла проверку: {type(exc).__name__}")
        return
    try:
        balance = await ton_sender.balance_nano()
        if balance < (fresh_amount + SETTINGS.gas_reserve_nano
                      + rental_orders.reserved_ton(order_id, SETTINGS.gas_reserve_nano)
                      + star_sales.reserved_nano()):
            await handle_unfulfilled_rental(order_id, "Недостаточно TON для оформления")
            return
        if not row["parent_order_id"]:
            already_rented = await catalog_api.my_rented()
            if any(i.get("nft_address") == row["nft_address"] for i in already_rented):
                await handle_unfulfilled_rental(order_id, "Объект уже арендован до отправки оплаты")
                return
    except (TonSenderError, CatalogAPIError):
        await handle_unfulfilled_rental(order_id, "Не удалось проверить возможность оформления")
        return
    if not rental_orders.begin_send(order_id, fresh_amount, fresh_transaction, valid_until):
        return

    try:
        send_hash = await ton_sender.send_transaction(
            fresh_transaction,
            on_prepared=lambda value: rental_orders.transition(order_id, "sending", "sending", send_message_hash=value),
            on_confirmed=lambda receipt: rental_orders.transition(order_id, "sending", "sending", wallet_confirmed=1, **receipt),
        )
    except TonPreparationError as exc:
        if row["payment_method"] == "ton":
            await handle_unfulfilled_rental(order_id, str(exc))
        else:
            rental_orders.transition(order_id, "sending", "needs_review", refund_error=str(exc))
            await refund_rental_order(order_id, str(exc))
        return
    except TonSenderError as exc:
        cause = type(exc.__cause__).__name__ if exc.__cause__ else type(exc).__name__
        rental_orders.transition(
            order_id, "sending", "needs_review", refund_error=cause
        )
        await alert_admin_review(order_id, str(exc))
        try:
            await send_order_notification(
                int(row["user_id"]),
                f"Платёж получен, но отправка TON требует проверки. Номер заказа: <code>{esc(order_id, 48)}</code>.",
                reply_markup=order_help_keyboard(),
            )
        except Exception:
            pass
        return

    rental_orders.transition(order_id, "sending", "sending", send_message_hash=send_hash, wallet_confirmed=1)
    rented: dict[str, Any] | None = None
    try:
        for attempt in range(10):
            active = await catalog_api.my_rented()
            rented = next(
                (item for item in active if item.get("nft_address") == row["nft_address"]),
                None,
            )
            if rented and (not row["parent_order_id"] or int(rented.get("end_time", 0)) > int(row["previous_end_time"])):
                break
            rented = None
            if attempt < 9:
                await asyncio.sleep(3)
    except CatalogAPIError:
        rented = None

    if not rented:
        rental_orders.transition(
            order_id, "sending", "needs_review", send_message_hash=send_hash,
            refund_error="rental not visible in API after send",
        )
        await alert_admin_review(order_id, "TON отправлен, аренда пока не появилась в my-rented.")
        try:
            await send_order_notification(
                int(row["user_id"]),
                f"Платёж получен. Аренда подтверждается вручную; заказ <code>{esc(order_id, 48)}</code>.",
                reply_markup=order_help_keyboard(),
            )
        except Exception:
            pass
        return

    end_time = rented.get("end_time")
    if type(end_time) is not int or end_time <= int(time.time()):
        rental_orders.transition(order_id, "sending", "needs_review", refund_error="invalid rental end_time")
        await alert_admin_review(order_id, "API не подтвердил срок аренды. Используйте /confirmrent после проверки.")
        return
    if not rental_orders.activate(order_id, end_time):
        rental_orders.transition(order_id, "sending", "needs_review", refund_error="activation_conflict")
        await alert_admin_review(order_id, "Не удалось обновить срок аренды в базе.")
        return
    try:
        await send_order_notification(
            int(row["user_id"]),
            f"Аренда подтверждена: <b>{esc(row['nft_name'], 180)}</b> на {int(row['duration_seconds']) // 86400} дн.\n"
            f"Заказ: <code>{esc(order_id, 48)}</code>.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                icon_button("Мои аренды", icon="box", callback_data="my_rents")
            ]]),
        )
    except Exception:
        logger.info("Rental confirmed but user notification failed")


@dp.pre_checkout_query()
async def pre_checkout_rental(query: Any) -> None:
    payload = str(query.invoice_payload or "")
    order_id = payload[5:] if payload.startswith("rent:") else ""
    row = rental_orders.get(order_id) if order_id else None
    valid = bool(
        SETTINGS.payments_enabled
        and query.currency == "XTR"
        and row
        and not catalog_is_closed()
        and category_enabled(row["category"])
        and row["status"] == "pending_payment"
        and int(row["user_id"]) == int(query.from_user.id)
        and int(row["stars_amount"]) == int(query.total_amount)
        and int(row["reserve_until"]) >= int(time.time())
        and int(row["valid_until"]) > int(time.time())
    )
    if valid and row["parent_order_id"]:
        parent = rental_orders.get(row["parent_order_id"])
        valid = bool(parent and parent["status"] == "active" and parent["end_time"] == row["previous_end_time"] and parent["end_time"] > int(time.time()))
    if valid:
        try:
            await asyncio.wait_for(checkout_lock.acquire(), timeout=1)
            try:
                if rental_orders.wallet_uncertain():
                    valid = False
                else:
                    balance = await asyncio.wait_for(ton_sender.balance_nano(), timeout=4)
                    required = int(row["quote_amount_nano"]) + SETTINGS.gas_reserve_nano
                    valid = balance >= required + rental_orders.reserved_ton(order_id, SETTINGS.gas_reserve_nano)
                    if valid:
                        valid = rental_orders.transition(order_id, "pending_payment", "pending_payment", checkout_until=int(time.time())+900)
            finally:
                checkout_lock.release()
        except (TimeoutError, TonSenderError):
            valid = False
    if valid:
        await query.answer(ok=True)
    else:
        await query.answer(
            ok=False,
            error_message="Оплата сейчас недоступна: цена истекла или нет средств для оформления. Stars не списаны. Попробуйте позже.",
        )


@dp.message(F.successful_payment)
async def successful_rental_payment(message: Message) -> None:
    payment = message.successful_payment
    if not payment or not message.from_user:
        return
    payload = str(payment.invoice_payload or "")
    order_id = payload[5:] if payload.startswith("rent:") else ""
    if payment.currency != "XTR" or not order_id:
        logger.error("Received unexpected successful payment payload")
        await alert_admin_review(order_id or "unknown", "Получен платёж с неожиданной валютой или payload.")
        return
    result = rental_orders.capture_payment(
        order_id=order_id,
        user_id=message.from_user.id,
        stars=int(payment.total_amount),
        charge_id=str(payment.telegram_payment_charge_id),
    )
    if result == "paid":
        if SETTINGS.payments_enabled:
            await process_paid_rental(order_id)
        else:
            await refund_rental_order(order_id, "Оплата получена при выключенных платежах")
    elif result in {"expired", "mismatch"}:
        await refund_rental_order(order_id, "Котировка истекла или сумма счёта не совпала")
    elif result != "duplicate":
        await alert_admin_review(order_id or "unknown", "Не удалось связать Stars-платёж с заказом.")


@dp.callback_query(F.data == "favorites")
async def callback_favorites(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    await callback.answer()
    await show_favorites_page(callback.message, callback.from_user.id, 0)


async def show_favorites_page(message: Message, user_id: int, index: int) -> None:
    entries = []
    for row in db.get_favorites(user_id):
        try:
            item = json.loads(row["item_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        entries.append((row["category"], item))
    if not entries:
        await show_screen(message, "<b>Избранное</b>\nПока здесь пусто. Добавляйте понравившиеся NFT из каталога.", back_keyboard())
        return
    index = max(0, min(index, len(entries) - 1))
    category, item = entries[index]
    item_id = db.save_catalog_item(category, item)
    price = await catalog_min_price(item)
    nav = []
    if index:
        nav.append(icon_button("Назад", icon="back", callback_data=f"favpage:{index-1}"))
    if index + 1 < len(entries):
        nav.append(icon_button("Дальше", icon="next", callback_data=f"favpage:{index+1}"))
    keyboard = [
        [icon_button("Проверить в каталоге", icon="search", callback_data=f"checkfav:{item_id}")],
        [icon_button("Убрать из избранного", icon="favorite", callback_data=f"removefav:{item_id}:{index}")],
    ]
    if nav:
        keyboard.append(nav)
    keyboard.append([icon_button("В меню", icon="home", callback_data="menu")])
    text = (f"{premium_emoji('favorite')} <b>Избранное · {index+1}/{len(entries)}</b>\n\n"
            + format_item(item, category, price)
            + "\n\n<i>Перед арендой проверьте актуальность предложения.</i>")
    await show_screen(message, text, InlineKeyboardMarkup(inline_keyboard=keyboard))


@dp.callback_query(F.data.startswith("favpage:"))
async def callback_favorite_page(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    try:
        index = int(callback.data.split(":", 1)[1])
    except (ValueError, AttributeError):
        await callback.answer("Откройте избранное заново.", show_alert=True)
        return
    await callback.answer()
    await show_favorites_page(callback.message, callback.from_user.id, index)


@dp.callback_query(F.data.startswith("removefav:"))
async def callback_remove_favorite(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer()
        return
    try:
        parts = callback.data.split(":")
        row = db.get_catalog_item(int(parts[1]))
        index = int(parts[2]) if len(parts) > 2 else 0
    except (ValueError, AttributeError):
        row = None
    if row:
        category, item = row
        db.remove_favorite(callback.from_user.id, category, str(item.get("nft_address", "")))
        await callback.answer("Удалено.")
        if callback.message:
            await show_favorites_page(callback.message, callback.from_user.id, index)
    else:
        await callback.answer("Карточка устарела.", show_alert=True)


@dp.callback_query(F.data.startswith("checkfav:"))
async def callback_check_favorite(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    try:
        row = db.get_catalog_item(int(callback.data.split(":", 1)[1]))
    except (ValueError, AttributeError):
        row = None
    if not row:
        await callback.answer("Карточка устарела.", show_alert=True)
        return
    category, saved = row
    if catalog_is_closed() or not category_enabled(category):
        await callback.answer("Каталог временно недоступен.", show_alert=True)
        return
    address = str(saved.get("nft_address", ""))
    try:
        items, _ = await fetch_catalog(category, None, "recently_touch", {}, 100)
    except CatalogAPIError:
        await callback.answer("Каталог временно недоступен.", show_alert=True)
        return
    current = next((item for item in items if item.get("nft_address") == address), None)
    if current:
        new_id = db.save_catalog_item(category, current)
        await callback.answer("Предложение найдено в актуальной выдаче.")
        price = await catalog_min_price(current)
        await callback.message.answer(format_item(current, category, price), reply_markup=item_keyboard(new_id, True), link_preview_options=item_preview(current, category))
    else:
        await callback.answer("Предложение не найдено в первой странице выдачи.", show_alert=True)


@dp.callback_query(F.data == "profile")
async def callback_profile(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    user_id = callback.from_user.id
    rental_orders.expire_orders()
    user = db.fetchone("SELECT * FROM users WHERE user_id=?", (user_id,))
    if not user:
        db.upsert_user(callback.from_user)
        user = db.fetchone("SELECT * FROM users WHERE user_id=?", (user_id,))
    total = int(db.scalar("SELECT COUNT(*) FROM orders WHERE user_id=?", (user_id,))) + int(
        db.scalar("SELECT COUNT(*) FROM rental_orders WHERE user_id=?", (user_id,))
    )
    active = int(db.scalar("SELECT COUNT(*) FROM orders WHERE user_id=? AND status='active'", (user_id,))) + int(
        db.scalar("SELECT COUNT(*) FROM rental_orders WHERE user_id=? AND status='active'", (user_id,))
    )
    completed = int(db.scalar("SELECT COUNT(*) FROM orders WHERE user_id=? AND status='completed'", (user_id,))) + int(
        db.scalar("SELECT COUNT(*) FROM rental_orders WHERE user_id=? AND status='completed'", (user_id,))
    )
    favorites = int(db.scalar("SELECT COUNT(*) FROM favorites WHERE user_id=?", (user_id,)))
    name = " ".join(filter(None, [callback.from_user.first_name, callback.from_user.last_name]))
    text = (
        f"{premium_emoji('profile')} <b>Профиль</b>\n\n"
        f"Имя: {esc(name or 'не указано')}\n"
        f"Username: @{esc(callback.from_user.username or 'не указан')}\n"
        f"Telegram ID: <code>{user_id}</code>\n\n"
        f"Заказов: {total}\nАктивных аренд: {active}\nЗавершённых аренд: {completed}\n"
        f"Избранных предложений: {favorites}\n\n"
        "В профиле показываются заказы, оформленные этим ботом."
    )
    await callback.answer()
    await show_screen(callback.message,
        text,
        InlineKeyboardMarkup(
            inline_keyboard=[
                [icon_button("История заказов и промокодов", icon="document", callback_data="my_orders")],
                [icon_button("В меню", icon="back", callback_data="menu")],
            ]
        ),
    )


def order_status_label(status: str) -> str:
    return {"quoted": "расчёт готов", "pending_payment": "ожидает оплаты", "paid": "оплачено, оформляем",
            "ton_pending": "ожидает TON", "ton_review": "TON требует проверки",
            "sending": "подтверждаем оплату сервиса", "needs_review": "проверяем оформление",
            "active": "аренда действует", "completed": "завершено", "refunded": "Stars возвращены",
            "refund_pending": "возвращаем Stars", "expired": "расчёт истёк", "failed": "не оформлено"}.get(status, status)


@dp.callback_query(F.data == "my_orders")
async def callback_my_orders(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    user_id = callback.from_user.id
    orders = db.fetchall(
        "SELECT order_id,category,status,created_at FROM orders "
        "WHERE user_id=? ORDER BY created_at DESC LIMIT 10",
        (user_id,),
    )
    rental_rows = rental_orders.user_orders(user_id)
    promos = db.fetchall(
        "SELECT code,created_at FROM promo_uses WHERE user_id=? ORDER BY created_at DESC LIMIT 10",
        (user_id,),
    )
    await callback.answer()
    if not orders and not rental_rows and not promos:
        await show_screen(callback.message,
            "Заказов и использованных промокодов пока нет.",
            back_keyboard(),
        )
        return
    lines = ["<b>Последние заказы</b>"]
    if orders:
        lines.extend(
            f"• <code>{esc(row['order_id'], 48)}</code> — "
            f"{esc(CATEGORIES.get(row['category'], row['category']))}, "
            f"{esc(order_status_label(row['status']), 64)}, {esc(row['created_at'], 32)}"
            for row in orders
        )
    else:
        lines.append("Пока нет сохранённых заказов.")
    if rental_rows:
        lines.append("<b>Аренда</b>")
        lines.extend(
            f"• <code>{esc(row['order_id'], 48)}</code> — {esc(row['nft_name'], 100)}, "
            f"{esc(order_status_label(row['status']), 64)}, {esc(row['created_at'], 32)}"
            + (" · Stars возвращены" if row["refund_status"] == "refunded" and row["status"] != "refunded" else "")
            + (" · возврат ожидается" if row["refund_status"] == "pending" and row["status"] != "refund_pending" else "")
            for row in rental_rows
        )
    lines.append("<b>Использованные промокоды</b>")
    if promos:
        lines.extend(
            f"• <code>{esc(row['code'], 32)}</code> — {esc(row['created_at'], 32)}"
            for row in promos
        )
    else:
        lines.append("Пока нет использованных промокодов.")
    keyboard = []
    for row in rental_rows:
        if row["payment_method"] == "ton" and row["status"] in {
            "ton_pending", "ton_review", "expired", "paid", "sending", "needs_review"
        }:
            keyboard.append([icon_button(
                f"TON заказ {row['order_id'][:8]}", icon="document",
                callback_data=f"rent_ton_status:{row['order_id']}")])
            if len(keyboard) >= 3:
                break
    keyboard.extend(order_help_keyboard().inline_keyboard)
    await show_screen(callback.message, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=keyboard))


@dp.callback_query(F.data == "my_rents")
async def callback_my_rents(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    await callback.answer()
    await show_rental_page(callback.message, callback.from_user.id, 0)


async def show_rental_page(message: Message, user_id: int, index: int) -> None:
    rows = rental_orders.active_user_orders(user_id)
    if not rows:
        await show_screen(message, "<b>Мои аренды</b>\nАктивных аренд пока нет.", back_keyboard())
        return
    index = max(0, min(index, len(rows) - 1))
    row = rows[index]
    end_time = datetime.fromtimestamp(int(row["end_time"]), timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    text = (
        f"{premium_emoji('box')} <b>Мои аренды · {index+1}/{len(rows)}</b>\n\n"
        f"{premium_emoji('gift')} <b>{esc(row['nft_name'], 180)}</b>\n"
        f"Срок: {int(row['duration_seconds']) // 86400} дн.\n"
        f"Действует до: {esc(end_time, 40)}\n"
        f"Заказ: <code>{esc(row['order_id'], 48)}</code>"
    )
    keyboard = [[icon_button("Продлить аренду", icon="next", callback_data=f"extend:{row['order_id']}")]]
    if row["category"] in {"usernames", "gifts"}:
        keyboard.append([icon_button("Подключить NFT к профилю", icon="check", callback_data=f"fragment:{row['order_id']}")])
    if row["category"] == "numbers":
        keyboard.append([icon_button("Получить код входа", icon="phone", callback_data=f"login_code:{row['order_id']}")])
    nav = []
    if index:
        nav.append(icon_button("Назад", icon="back", callback_data=f"rentspage:{index-1}"))
    if index + 1 < len(rows):
        nav.append(icon_button("Дальше", icon="next", callback_data=f"rentspage:{index+1}"))
    if nav:
        keyboard.append(nav)
    keyboard.append([icon_button("В меню", icon="home", callback_data="menu")])
    await show_screen(message, text, InlineKeyboardMarkup(inline_keyboard=keyboard))


@dp.callback_query(F.data.startswith("rentspage:"))
async def callback_rents_page(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    try:
        index = int(callback.data.split(":", 1)[1])
    except (ValueError, AttributeError):
        await callback.answer("Откройте аренды заново.", show_alert=True)
        return
    await callback.answer()
    await show_rental_page(callback.message, callback.from_user.id, index)


def fragment_assignment_steps(category: str) -> str:
    if category == "gifts":
        return ("На странице площадки откройте My Assets → Gifts → арендованный подарок. "
                "В поле Display in выберите свой Telegram-профиль. "
                "Затем откройте профиль Telegram → Подарки и включите показ подарка.")
    return ("На странице площадки откройте My Assets → Usernames → нужный юзернейм → Assign to Telegram → свой профиль. "
            "В настройках имени пользователя Telegram включите этот юзернейм.")


async def current_owned_rental(order_id: str, user_id: int) -> tuple[Any, dict[str, Any]]:
    parent = rental_orders.get(order_id)
    if (not parent or parent["user_id"] != user_id or parent["parent_order_id"] is not None
        or parent["status"] != "active" or not parent["end_time"] or parent["end_time"] <= int(time.time())):
        raise QuoteError("Действующая аренда не найдена.")
    items = await catalog_api.my_rented()
    current = next((item for item in items if item.get("nft_address") == parent["nft_address"]), None)
    if not current or type(current.get("end_time")) is not int or current["end_time"] <= int(time.time()):
        raise QuoteError("Сервис не подтвердил действующую аренду.")
    return parent, current


@dp.callback_query(F.data.startswith("extend:"))
async def callback_extend(callback: CallbackQuery) -> None:
    if not callback.message or callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    order_id = callback.data.split(":", 1)[1]
    try:
        parent, current = await current_owned_rental(order_id, callback.from_user.id)
        duration = int(current["duration"])
        available = int(current["extend_duration"])
        minimum = duration // 86400 + 1
        maximum = (duration + available) // 86400
        if maximum < minimum or available <= 0:
            raise QuoteError("Для этой аренды продление сейчас недоступно.")
    except (CatalogAPIError, QuoteError, ValueError, KeyError):
        await callback.message.answer("Продление сейчас недоступно. Проверьте срок аренды или обратитесь в поддержку.", reply_markup=order_help_keyboard())
        return
    db.set_state(callback.from_user.id, {"mode": "extend_duration", "parent_order_id": order_id})
    choices = sorted({d for d in (minimum, minimum+2, minimum+6) if d <= maximum})
    await callback.message.answer(
        f"<b>Продление {esc(parent['nft_name'], 180)}</b>\n"
        f"Текущий общий срок: {format_duration(duration)}.\n"
        f"Выберите новый общий срок аренды: от {minimum} до {maximum} дней. "
        "Можно отправить число вручную. Перед оплатой покажем итоговую цену.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [icon_button(f"До {d} дн.", icon="document", callback_data=f"extenddays:{order_id}:{d}") for d in choices],
            [icon_button("В меню", icon="home", callback_data="menu")],
        ]),
    )


@dp.callback_query(F.data.startswith("extenddays:"))
async def callback_extend_days(callback: CallbackQuery) -> None:
    if not callback.message or callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    try:
        _, parent_id, days = callback.data.split(":")
        days = int(days)
    except (ValueError, AttributeError):
        await callback.answer("Откройте «Мои аренды» снова.")
        return
    state = db.get_state(callback.from_user.id)
    if state.get("mode") != "extend_duration" or state.get("parent_order_id") != parent_id:
        await callback.answer("Выбор срока устарел.")
        return
    await callback.answer()
    await send_extension_quote(callback.message, callback.from_user.id, parent_id, days)


async def send_extension_quote(message: Message, user_id: int, parent_id: str, days: int) -> None:
    if not SETTINGS.payments_enabled or catalog_is_closed():
        await message.answer("Оформление временно недоступно.")
        return
    try:
        parent, current = await current_owned_rental(parent_id, user_id)
        if not category_enabled(parent["category"]):
            raise QuoteError("Категория временно отключена.")
        target = days * 86400
        duration = int(current["duration"])
        if not duration < target <= duration + int(current["extend_duration"]):
            raise QuoteError("Выберите срок в указанном диапазоне.")
        if current["end_time"] != parent["end_time"]:
            raise QuoteError("Срок изменился вне бота. Обратитесь в поддержку для сверки аренды.")
        rate = str(current["price_per_day"])
        transaction = await catalog_api.extend_quote(parent["nft_address"], target, rate)
        valid_until, messages = parse_transaction(transaction)
        amount = transaction_total_nano(messages)
        ton_sender.validate_transaction(transaction)
        markup = int(db.get_setting("markup_percent", str(SETTINGS.default_markup_percent)))
        stars = stars_price(amount, SETTINGS.gas_reserve_nano, SETTINGS.stars_per_ton, markup)
        oid = rental_orders.create_quote(
            user_id=user_id, category=parent["category"], nft_address=parent["nft_address"],
            nft_name=parent["nft_name"], duration_seconds=target, price_per_day=rate,
            amount_nano=amount, stars_amount=stars, markup_percent=markup,
            transaction=transaction, valid_until=valid_until, parent_order_id=parent_id,
            previous_end_time=int(current["end_time"]),
        )
    except (CatalogAPIError, QuoteError, NFTBusyError, TonSenderError, KeyError, ValueError) as exc:
        await message.answer(f"Не удалось подготовить продление: {esc(exc, 200)}", reply_markup=order_help_keyboard())
        return
    db.set_state(user_id, None)
    await show_screen(message,
        f"<b>Продление {esc(parent['nft_name'], 180)}</b>\nНовый общий срок: {days} дн.\n"
        f"{premium_emoji('star')} <b>Итого: {stars} Stars</b>\n"
        f"<b>Или {format_ton(rental_ton_price_nano(amount, markup))} TON</b>\n"
        "После оплаты обновим дату окончания в «Мои аренды».",
        InlineKeyboardMarkup(inline_keyboard=[
            [icon_button("Оплатить Stars", icon="star", callback_data=f"rent_confirm:{oid}")],
            [icon_button("Оплатить TON в Keeper", icon="document", callback_data=f"rent_ton:{oid}")],
            [icon_button("В меню", icon="home", callback_data="menu")],
        ]),
    )


async def reconcile_rental_orders() -> None:
    if fulfillment_lock.locked() or not SETTINGS.catalog_api_token:
        return
    async with fulfillment_lock:
        rows = db.fetchall("SELECT * FROM rental_orders WHERE status='needs_review' AND send_message_hash IS NOT NULL")
        if not rows:
            return
        try:
            active = await catalog_api.my_rented()
        except CatalogAPIError:
            return
        for row in rows:
            confirmed = bool(row["wallet_confirmed"])
            if not confirmed:
                try:
                    receipt = await ton_sender.message_receipt(row["send_message_hash"])
                    confirmed = receipt is not None
                except Exception:
                    continue
                if confirmed:
                    rental_orders.transition(row["order_id"], "needs_review", "needs_review", wallet_confirmed=1, **receipt)
            if not confirmed:
                continue
            rented = next((item for item in active if item.get("nft_address") == row["nft_address"]), None)
            end_time = rented.get("end_time") if rented else None
            if type(end_time) is not int or end_time <= int(time.time()):
                continue
            if rental_orders.activate(row["order_id"], end_time, expected=("needs_review",)):
                await send_order_notification(int(row["user_id"]),
                    f"Аренда подтверждена: <b>{esc(row['nft_name'], 180)}</b>. Доступ и срок — в «Мои аренды».",
                    reply_markup=order_help_keyboard())


@dp.callback_query(F.data == "buy_stars")
async def callback_buy_stars(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        return
    if callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    if not SETTINGS.stars_sales_enabled:
        await callback.answer("Продажа Stars пока не настроена.", show_alert=True)
        return
    existing = star_sales.current(callback.from_user.id)
    if existing:
        await callback.answer()
        await show_star_sale_status(callback.message, existing)
        return
    db.upsert_user(callback.from_user)
    db.set_state(callback.from_user.id, {"mode": "stars_username"})
    await callback.answer()
    await show_screen(callback.message,
        f"{premium_emoji('star')} <b>Покупка Stars</b>\n\nКому отправить Stars? Введите @username получателя.",
        back_keyboard())


async def receive_stars_username(message: Message, user_id: int) -> None:
    try:
        username = clean_username(message.text or "")
        recipient = await catalog_api.stars_recipient(username)
    except (ValueError, CatalogAPIError) as exc:
        await message.answer(esc(exc, 200))
        return
    db.set_state(user_id, {"mode": "stars_quantity", "username": username,
                           "recipient_name": recipient["name"]})
    await message.answer(f"{premium_emoji('profile')} Получатель: <b>{esc(recipient['name'], 120)}</b> (@{esc(username, 32)})\n\n"
                         f"{premium_emoji('star')} Выберите количество или введите своё (от 50 до 1 000 000).",
                         reply_markup=stars_quantity_keyboard())


def stars_quantity_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [icon_button(str(quantity), icon="star", callback_data=f"stars_qty:{quantity}")
         for quantity in (50, 100)],
        [icon_button(str(quantity), icon="star", callback_data=f"stars_qty:{quantity}")
         for quantity in (250, 500)],
        [icon_button("Изменить получателя", icon="profile", callback_data="buy_stars")],
        [icon_button("В меню", icon="home", callback_data="menu")],
    ])


async def receive_stars_quantity(message: Message, user_id: int) -> None:
    await prepare_stars_quantity(message, user_id, (message.text or "").strip())


@dp.callback_query(F.data.startswith("stars_qty:"))
async def callback_stars_quantity(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    if callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    if db.get_state(callback.from_user.id).get("mode") != "stars_quantity":
        await callback.answer("Выберите получателя заново.", show_alert=True)
        return
    await callback.answer()
    await prepare_stars_quantity(callback.message, callback.from_user.id,
                                 callback.data.split(":", 1)[1])


@dp.callback_query(F.data == "stars_change_quantity")
async def callback_stars_change_quantity(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    if callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    state = db.get_state(callback.from_user.id)
    if state.get("mode") != "stars_preview":
        await callback.answer("Расчёт устарел. Начните заново.", show_alert=True)
        return
    db.set_state(callback.from_user.id, {"mode": "stars_quantity", "username": state["username"],
                                          "recipient_name": state["recipient_name"]})
    await callback.answer()
    await show_screen(callback.message,
        f"{premium_emoji('star')} <b>Количество Stars</b>\n\nВыберите вариант или введите число от 50 до 1 000 000.",
        stars_quantity_keyboard())


async def prepare_stars_quantity(message: Message, user_id: int, raw: str) -> None:
    state = db.get_state(user_id)
    if not raw.isdigit() or len(raw) > 7 or not 50 <= int(raw) <= 1_000_000:
        await message.answer("Введите целое количество Stars от 50 до 1 000 000.")
        return
    quantity = int(raw)
    try:
        cost = await catalog_api.stars_price(quantity)
        price = sale_price_nano(cost, SETTINGS.stars_sales_markup_percent)
    except (CatalogAPIError, ValueError) as exc:
        await message.answer(f"Не удалось получить цену: {esc(exc, 200)}")
        return
    username = state.get("username", "")
    preview_token = format(time.time_ns(), "x")[-10:]
    db.set_state(user_id, {"mode": "stars_preview", "username": username,
                           "recipient_name": state.get("recipient_name", ""),
                           "quantity": quantity, "cost_nano": cost, "price_nano": price,
                           "preview_token": preview_token})
    await show_screen(message,
        f"{premium_emoji('star')} <b>Ваш заказ Stars</b>\n\n"
        f"{premium_emoji('profile')} Получатель: @{esc(username, 32)}\n"
        f"{premium_emoji('star')} Количество: <b>{quantity} Stars</b>\n"
        f"{premium_emoji('document')} К оплате: <b>{invoice_amount(price)} TON</b>\n\n"
        "Счёт действует 15 минут. "
        "После подтверждения оплаты бот отправит Stars получателю.",
        InlineKeyboardMarkup(inline_keyboard=[
            [icon_button("Получить счёт", icon="document", callback_data=f"stars_invoice:{preview_token}")],
            [icon_button("Изменить количество", icon="star", callback_data="stars_change_quantity")],
            [icon_button("Изменить получателя", icon="profile", callback_data="buy_stars")],
            [icon_button("В меню", icon="home", callback_data="menu")],
        ]),
    )


@dp.callback_query(F.data.startswith("stars_invoice:"))
async def callback_stars_invoice(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        return
    if callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    if not SETTINGS.stars_sales_enabled:
        await callback.answer("Продажа Stars пока не настроена.", show_alert=True)
        return
    async with stars_sales_lock:
        state = db.get_state(callback.from_user.id)
        if (state.get("mode") != "stars_preview" or
            callback.data.split(":", 1)[1] != state.get("preview_token")):
            await callback.answer("Расчёт устарел. Начните заново.", show_alert=True)
            return
        existing = star_sales.current(callback.from_user.id)
        if existing:
            await callback.answer()
            await show_star_sale_status(callback.message, existing)
            return
        username, quantity = state["username"], int(state["quantity"])
        try:
            fresh = await catalog_api.stars_price(quantity)
            price = sale_price_nano(fresh, SETTINGS.stars_sales_markup_percent)
            if fresh != int(state["cost_nano"]) or price != int(state["price_nano"]):
                db.set_state(callback.from_user.id, {**state, "cost_nano": fresh, "price_nano": price})
                await callback.answer("Цена изменилась. Подтвердите новую сумму.", show_alert=True)
                await show_screen(callback.message,
                    f"Новая цена: <b>{invoice_amount(price)} TON</b> за {quantity} Stars. "
                    "Нажмите ещё раз, чтобы получить счёт.",
                    InlineKeyboardMarkup(inline_keyboard=[
                        [icon_button("Получить счёт", icon="document", callback_data=f"stars_invoice:{state['preview_token']}")],
                        [icon_button("Изменить количество", icon="star", callback_data="stars_change_quantity")],
                        [icon_button("В меню", icon="home", callback_data="menu")],
                    ]))
                return
            # Reserve wallet funds before accepting a crypto payment.
            balance = await ton_sender.balance_nano()
            required = (fresh + 50_000_000 + rental_orders.reserved_ton()
                        + star_sales.reserved_nano())
            if balance < required or rental_orders.wallet_uncertain():
                await callback.answer("Покупка временно недоступна. Попробуйте позже.", show_alert=True)
                return
            recipient = await catalog_api.stars_recipient(username)
            if recipient["name"] != state.get("recipient_name"):
                await callback.answer("Получатель изменился. Начните заново.", show_alert=True)
                return
            order_id = star_sales.create(callback.from_user.id, username,
                                         recipient["name"], quantity, fresh, price)
            memo = f"TLSTARS-{order_id}"
            expires = int(time.time()) + 900
            payment_url = keeper_payment_url(price, memo, expires)
            if not star_sales.transition(order_id, "creating", "invoice_pending",
                                         invoice_uuid=memo, invoice_url=payment_url,
                                         invoice_expires_at=expires, payment_status="pending"):
                raise ValueError("Не удалось сохранить заказ.")
            db.set_state(callback.from_user.id, None)
        except (CatalogAPIError, TonSenderError, ValueError, KeyError, TypeError) as exc:
            await callback.answer("Не удалось создать счёт. Проверьте статус заказа.", show_alert=True)
            logger.warning("Stars invoice failed (%s)", type(exc).__name__)
            return
    await callback.answer()
    await show_star_sale_status(callback.message, star_sales.get(order_id))


async def show_star_sale_status(message: Message, row: Any) -> None:
    labels = {"creating": "счёт готовится", "invoice_pending": "ожидаем TON", "paid": "платёж получен",
              "sending": "отправляем Stars", "completed": "Stars отправлены",
              "needs_review": "требует проверки", "expired": "счёт истёк"}
    text = (f"{premium_emoji('star')} <b>Заказ Stars</b>\n<code>{esc(row['order_id'], 40)}</code>\n\n"
            f"{premium_emoji('profile')} Получатель: @{esc(row['username'], 32)}\n"
            f"{premium_emoji('star')} Количество: {row['quantity']} Stars\n"
            f"{premium_emoji('document')} К оплате: <b>{invoice_amount(row['price_nano'])} TON</b>\n"
            f"{premium_emoji('check')} Статус: {labels.get(row['status'], esc(row['status'], 40))}")
    if row["status"] == "invoice_pending":
        text += (f"\nСумма: {invoice_amount(row['price_nano'])} TON\n"
                 f"Кошелёк: <code>{esc(SETTINGS.ton_wallet_address, 120)}</code>\n"
                 f"Комментарий: <code>{esc(row['invoice_uuid'], 80)}</code>")
    elif row["payment_status"] == "partial":
        text += f"\nПоступило: {format_ton(row['payment_amount_nano'])} TON; ожидается {invoice_amount(row['price_nano'])} TON."
    buttons = []
    if row["status"] == "invoice_pending" and row["invoice_url"]:
        buttons.append([icon_button("Оплатить в Keeper", icon="star", url=row["invoice_url"])])
    if row["status"] in {"creating", "invoice_pending", "paid", "sending", "needs_review", "expired"}:
        buttons.append([icon_button("Проверить статус", icon="check", callback_data=f"stars_status:{row['order_id']}")])
    buttons.append([icon_button("Поддержка", icon="support", url="https://t.me/cunemu")])
    buttons.append([icon_button("В меню", icon="home", callback_data="menu")])
    await show_screen(message, text, InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("stars_status:"))
async def callback_stars_status(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        return
    order_id = callback.data.split(":", 1)[1]
    row = star_sales.get(order_id)
    if not row or int(row["user_id"]) != callback.from_user.id:
        await callback.answer("Заказ не найден.", show_alert=True)
        return
    await callback.answer()
    if SETTINGS.stars_sales_enabled:
        await reconcile_star_sales(order_id)
    await show_star_sale_status(callback.message, star_sales.get(order_id))


async def notify_star_sale(user_id: int, message: str) -> None:
    try:
        await bot.send_message(user_id, message)
    except Exception:
        logger.warning("Could not notify buyer about Stars sale")


async def alert_admin_star_sale(order_id: str, reason: str) -> None:
    try:
        await bot.send_message(SETTINGS.admin_id,
            f"Покупка Stars <code>{esc(order_id, 40)}</code> требует проверки: {esc(reason, 180)}")
    except Exception:
        logger.warning("Could not alert admin about Stars sale")


async def reconcile_ton_rentals(order_id: str | None = None) -> None:
    if not SETTINGS.payments_enabled:
        return
    rows = ([rental_orders.get(order_id)] if order_id else db.fetchall(
        """SELECT * FROM rental_orders WHERE payment_method='ton' AND
           (status='ton_pending' OR (status IN ('expired','ton_review') AND ton_invoice_expires_at>=?))
           ORDER BY created_at DESC LIMIT 20""", (int(time.time()) - 86400,)))
    for row in rows:
        if not row or row["payment_method"] != "ton":
            continue
        if row["status"] == "paid":
            await process_paid_rental(row["order_id"])
            continue
        if row["status"] not in {"ton_pending", "expired", "ton_review"}:
            continue
        try:
            created = int(datetime.fromisoformat(row["created_at"]).timestamp())
            receipt = await ton_sender.incoming_payment(str(row["ton_invoice_memo"]), since=created)
            total = int(receipt["amount_nano"])
            previous = int(row["ton_received_nano"] or 0)
            expiry = int(row["ton_invoice_expires_at"] or 0)
            tx_hashes = ",".join(receipt["tx_hashes"])[-512:]
            if (total > 0 and total == int(row["ton_price_nano"] or 0) and
                int(receipt["latest_at"]) <= expiry and row["status"] != "ton_review"):
                try:
                    captured = rental_orders.transition(row["order_id"], ("ton_pending", "expired"), "paid",
                        ton_received_nano=total, ton_payment_tx_hash=tx_hashes, ton_payment_status="paid")
                except sqlite3.IntegrityError:
                    captured = False
                if captured:
                    await send_order_notification(int(row["user_id"]),
                        f"Платёж TON за аренду получен. Заказ <code>{esc(row['order_id'], 48)}</code> оформляется.")
                    await process_paid_rental(row["order_id"])
                    continue
            if total > 0:
                if total == previous and row["status"] == "ton_review":
                    continue
                partial = total < int(row["ton_price_nano"] or 0)
                if partial and int(time.time()) <= expiry and row["status"] == "ton_pending":
                    rental_orders.transition(row["order_id"], "ton_pending", "ton_pending",
                        ton_received_nano=total, ton_payment_tx_hash=tx_hashes, ton_payment_status="partial")
                    continue
                reason = ("Поступила неполная сумма TON" if partial else
                          "Поступила сумма TON больше счёта" if total > int(row["ton_price_nano"] or 0) else
                          "TON поступили после окончания счёта или предложение занято")
                if rental_orders.transition(row["order_id"], ("ton_pending", "expired", "ton_review"), "ton_review",
                                            ton_received_nano=total, ton_payment_tx_hash=tx_hashes,
                                            ton_payment_status="partial" if partial else "review",
                                            refund_error=reason):
                    await alert_admin_review(row["order_id"], reason)
                    await send_order_notification(int(row["user_id"]),
                        f"Платёж TON по заказу <code>{esc(row['order_id'], 48)}</code> требует проверки. "
                        "Обратитесь в поддержку: @cunemu.")
            elif row["status"] == "ton_pending" and int(time.time()) > expiry:
                rental_orders.transition(row["order_id"], "ton_pending", "expired", ton_payment_status="expired")
        except (TonSenderError, ValueError, TypeError, KeyError) as exc:
            logger.warning("Could not reconcile TON rental %s (%s)", row["order_id"], type(exc).__name__)


async def reconcile_star_sales(order_id: str | None = None) -> None:
    if not SETTINGS.stars_sales_enabled:
        return
    rows = [star_sales.get(order_id)] if order_id else star_sales.work()
    for row in rows:
        if not row:
            continue
        if row["status"] == "paid":
            await fulfill_star_sale(row["order_id"])
            continue
        if row["status"] not in {"invoice_pending", "expired"} and not (
            row["status"] == "needs_review" and row["payment_status"] == "partial"
        ):
            continue
        try:
            created = int(datetime.fromisoformat(row["created_at"]).timestamp())
            receipt = await ton_sender.incoming_payment(str(row["invoice_uuid"]), since=created)
            total = int(receipt["amount_nano"])
            if total == int(row["price_nano"]):
                if star_sales.transition(row["order_id"], ("invoice_pending", "expired", "needs_review"), "paid",
                                         payment_status="paid", payment_amount_nano=total,
                                         payment_tx_hash=",".join(receipt["tx_hashes"])[-512:]):
                    await notify_star_sale(int(row["user_id"]),
                        f"Платёж TON получен. Заказ <code>{esc(row['order_id'], 40)}</code> оформляется.")
                    await fulfill_star_sale(row["order_id"])
            elif total > 0:
                overpaid = total > int(row["price_nano"])
                expired = int(row["invoice_expires_at"] or 0) and int(time.time()) > int(row["invoice_expires_at"])
                if overpaid or expired:
                    note = "Поступила сумма больше счёта" if overpaid else "Получена неполная сумма"
                    if star_sales.transition(row["order_id"], ("invoice_pending", "expired", "needs_review"), "needs_review",
                                             payment_status="overpaid" if overpaid else "partial",
                                             payment_amount_nano=total,
                                             payment_tx_hash=",".join(receipt["tx_hashes"])[-512:], error=note):
                        await alert_admin_star_sale(row["order_id"], note)
                        await notify_star_sale(int(row["user_id"]),
                            f"Платёж требует проверки. Обратитесь в поддержку: @cunemu")
                else:
                    star_sales.transition(row["order_id"], ("invoice_pending", "needs_review"), row["status"],
                                          payment_status="partial", payment_amount_nano=total,
                                          payment_tx_hash=",".join(receipt["tx_hashes"])[-512:])
            elif row["status"] == "invoice_pending" and int(time.time()) > int(row["invoice_expires_at"] or 0):
                star_sales.transition(row["order_id"], "invoice_pending", "expired", payment_status="expired")
        except (TonSenderError, ValueError, TypeError, KeyError) as exc:
            logger.warning("Could not reconcile direct TON payment %s (%s)", row["order_id"], type(exc).__name__)


async def fulfill_star_sale(order_id: str) -> None:
    async with fulfillment_lock:
        row = star_sales.get(order_id)
        if not row or row["status"] != "paid":
            return
        try:
            if rental_orders.wallet_uncertain() or any(
                other["status"] in {"sending", "needs_review"} and not other["wallet_confirmed"]
                for other in star_sales.work() if other["order_id"] != order_id
            ):
                return
            fresh_cost = await catalog_api.stars_price(int(row["quantity"]))
            if fresh_cost > int(row["cost_nano"]):
                raise ValueError("Цена Stars выросла после оплаты")
            recipient = await catalog_api.stars_recipient(str(row["username"]))
            if recipient["name"] != row["recipient_name"]:
                raise ValueError("Получатель изменился после оплаты")
            transaction = await catalog_api.buy_stars(row["username"], int(row["quantity"]))
            _, messages = parse_transaction(transaction)
            amount = transaction_total_nano(messages)
            ton_sender.validate_transaction(transaction)
            if amount > int(row["cost_nano"]):
                raise ValueError("Сумма транзакции Stars выше оплаченной котировки")
            balance = await ton_sender.balance_nano()
            if balance < amount + 50_000_000 + rental_orders.reserved_ton() + star_sales.reserved_nano(order_id):
                raise ValueError("Недостаточно TON для отправки Stars")
            if not star_sales.transition(order_id, "paid", "sending"):
                return
            await ton_sender.send_transaction(transaction,
                on_prepared=lambda h: star_sales.transition(order_id, "sending", "sending", send_message_hash=h),
                on_confirmed=lambda receipt: star_sales.transition(order_id, "sending", "sending",
                                                                   wallet_confirmed=1, **receipt))
            star_sales.transition(order_id, "sending", "completed")
            await notify_star_sale(int(row["user_id"]),
                f"Покупка {row['quantity']} Stars для @{esc(row['username'], 32)} отправлена. "
                "Проверьте баланс получателя. Если Stars не пришли, обратитесь в поддержку.")
        except (CatalogAPIError, QuoteError, TonSenderError, ValueError, KeyError, TypeError) as exc:
            star_sales.transition(order_id, ("paid", "sending"), "needs_review", error=type(exc).__name__)
            await alert_admin_star_sale(order_id, str(exc))
            await notify_star_sale(int(row["user_id"]),
                f"Платёж за Stars получен, заказ <code>{esc(order_id, 40)}</code> проверяется. "
                "Поддержка: @cunemu")


@dp.message(Command("starsfinances"))
async def command_stars_finances(message: Message) -> None:
    if await deny_admin(message):
        return
    row = db.fetchone("""SELECT
        COUNT(*) AS orders,
        COALESCE(SUM(CASE WHEN payment_status='paid' THEN payment_amount_nano ELSE 0 END),0) AS paid_nano,
        COALESCE(SUM(CASE WHEN status='completed' THEN cost_nano ELSE 0 END),0) AS completed_cost,
        COALESCE(SUM(wallet_sent_nano),0) AS sent_nano,
        COALESCE(SUM(wallet_fee_nano),0) AS fees_nano,
        SUM(CASE WHEN status='needs_review' THEN 1 ELSE 0 END) AS review_count
        FROM star_sales""")
    await message.answer(
        f"<b>Продажи Stars</b>\nЗаказов: {row['orders']}\n"
        f"Получено на TON-кошелёк: {format_ton(row['paid_nano'])} TON\n"
        f"Котировки завершённых покупок: {format_ton(row['completed_cost'])} TON\n"
        f"Кошелёк отправил: {format_ton(row['sent_nano'])} TON · комиссии: {format_ton(row['fees_nano'])} TON\n"
        f"На проверке: {row['review_count'] or 0}\n"
        "Сумма не включает курс вывода Stars и возможные возвраты TON.")


@dp.message(Command("starsorder"))
async def command_stars_order(message: Message) -> None:
    if await deny_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Формат: /starsorder ID")
        return
    row = star_sales.get(parts[1].strip())
    if not row:
        await message.answer("Заказ Stars не найден.")
        return
    await message.answer(
        f"<b>Продажа Stars</b> <code>{esc(row['order_id'], 40)}</code>\n"
        f"Покупатель: <code>{row['user_id']}</code> · получатель @{esc(row['username'], 32)}\n"
        f"Количество: {row['quantity']} · цена: {invoice_amount(row['price_nano'])} TON\n"
        f"Статус: {esc(row['status'], 40)} · платёж: {esc(row['payment_status'] or 'нет', 40)}\n"
        f"Платёж TX: <code>{esc(row['payment_tx_hash'] or 'нет', 160)}</code>\n"
        f"Поступило: {format_ton(row['payment_amount_nano'])} TON\n"
        f"Хеш отправки: <code>{esc(row['send_message_hash'] or 'нет', 80)}</code>\n"
        f"Подтверждение кошелька: {'да' if row['wallet_confirmed'] else 'нет'}\n"
        f"Ошибка: {esc(row['error'] or 'нет', 160)}")


@dp.message(Command("finances"))
async def command_finances(message: Message) -> None:
    if await deny_admin(message):
        return
    row = db.fetchone("""SELECT
        COALESCE(SUM(CASE WHEN charge_id IS NOT NULL THEN paid_stars ELSE 0 END),0) AS received,
        COALESCE(SUM(CASE WHEN payment_method='ton' THEN ton_received_nano ELSE 0 END),0) AS ton_received,
        COALESCE(SUM(CASE WHEN refund_status='refunded' OR status='refunded' THEN paid_stars ELSE 0 END),0) AS refunded,
        COALESCE(SUM(CASE WHEN refund_status='pending' OR status='refund_pending' THEN paid_stars ELSE 0 END),0) AS refunds_pending,
        COALESCE(SUM(CASE WHEN wallet_confirmed=1 OR status IN ('active','completed') AND send_message_hash IS NOT NULL
                         THEN quote_amount_nano ELSE 0 END),0) AS ton_messages,
        COALESCE(SUM(wallet_fee_nano),0) AS wallet_fees,
        COALESCE(SUM(wallet_sent_nano),0) AS wallet_sent,
        SUM(CASE WHEN send_message_hash IS NOT NULL AND wallet_fee_nano IS NULL THEN 1 ELSE 0 END) AS missing_receipts,
        SUM(CASE WHEN status IN ('ton_pending','ton_review','paid','sending','needs_review') THEN 1 ELSE 0 END) AS pending
        FROM rental_orders""")
    try:
        balance = format_ton(await ton_sender.balance_nano()) + " TON"
    except TonSenderError:
        balance = "временно недоступен"
    try:
        stars_balance = await bot.get_my_star_balance()
        stars_text = str(stars_balance.amount) + " Stars"
    except Exception:
        stars_text = "временно недоступен"
    await message.answer(
        "<b>Финансы · всё время</b>\n\n"
        f"Получено по заказам: {row['received']} Stars\n"
        f"Возвращено: {row['refunded']} Stars\n"
        f"Ожидают возврата: {row['refunds_pending']} Stars\n"
        f"Баланс Stars бота: {stars_text}\n\n"
        f"Поступило за аренду в TON: {format_ton(row['ton_received'])} TON\n"
        f"TON в подтверждённых исходящих сообщениях: {format_ton(row['ton_messages'])}\n"
        f"По квитанциям кошелька: {format_ton(row['wallet_sent'])} TON отправлено + {format_ton(row['wallet_fees'])} TON комиссий\n"
        f"Операций без квитанции: {row['missing_receipts'] or 0}\n"
        f"Баланс кошелька: {balance}\n"
        f"Заказов в обработке/на проверке: {row['pending'] or 0}\n\n"
        "Квитанции показывают отправленные суммы и комиссии самого кошелька; возвраты и расходы внутри контрактов пока не сверены. "
        "Чистая прибыль пока не рассчитана: для неё нужны сверка блокчейна и фактический курс вывода Stars."
    )


def usable_fragment_order(order_id: str, user_id: int) -> Any:
    row = rental_orders.get(order_id)
    if (row and int(row["user_id"]) == user_id and row["category"] in {"usernames", "gifts"}
        and row["status"] == "active" and row["end_time"] and int(row["end_time"]) > int(time.time())):
        return row
    return None


@dp.callback_query(F.data.startswith("fragment:"))
async def callback_fragment(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    if callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    order_id = callback.data.split(":", 1)[1]
    rental = usable_fragment_order(order_id, callback.from_user.id)
    if not rental:
        await callback.answer("Активная аренда не найдена.", show_alert=True)
        return
    db.set_state(callback.from_user.id, {"mode": "fragment_connect", "order_id": order_id})
    await callback.answer()
    await callback.message.answer(
        f"{premium_emoji('gift')} <b>Подключение NFT к профилю</b>\n\n"
        "1. <a href=\"https://fragment.com\">Откройте площадку</a> и войдите через Connect Telegram.\n"
        "2. Нажмите Connect TON. Если кошелёк уже подключён, сначала отключите его на площадке.\n"
        "3. В окне подключения нажмите QR слева вверху, затем Copy link («Копировать ссылку»).\n"
        "4. Пришлите ссылку сюда и оставьте страницу открытой.\n\n"
        + fragment_assignment_steps(rental["category"]) + "\n\n"
        f"{premium_emoji('check')} Нужна только ссылка подключения. Секретные слова и коды входа не присылайте.",
        reply_markup=back_keyboard(), disable_web_page_preview=True,
    )

    await send_fragment_guide_images(callback.message)


async def connect_user_fragment(message: Message, user_id: int, order_id: str) -> None:
    if message.chat.type != "private" or message.chat.id != user_id:
        await message.answer("Подключение доступно только в личном чате с ботом.")
        return
    row = usable_fragment_order(order_id, user_id)
    if not row:
        db.set_state(user_id, None)
        await message.answer("Активная аренда не найдена. Откройте «Мои аренды».")
        return
    try:
        url = validate_fragment_connection(message.text or "")
    except ValueError as exc:
        await message.answer(str(exc))
        return
    # Consume the state before network I/O; never persist the connection URL.
    db.set_state(user_id, None)
    try:
        rented = await catalog_api.my_rented()
        if not any(item.get("nft_address") == row["nft_address"] for item in rented):
            await message.answer("Сервис не подтвердил действующую аренду. Обратитесь в поддержку.")
            return
        if not usable_fragment_order(order_id, user_id):
            await message.answer("Срок аренды истёк.")
            return
        result = await catalog_api.connect_fragment(row["nft_address"], url)
    except (CatalogAPIError, ValueError):
        await message.answer(
            "Не удалось подтвердить подключение. Проверьте открытую страницу площадки. "
            "Если подключения нет, откройте «Мои аренды» и повторите с новой ссылкой.", reply_markup=back_keyboard(),
        )
        return
    if result.get("success") is False or result.get("ok") is False or result.get("error"):
        await message.answer("Сервис не подтвердил подключение. Получите новую ссылку на площадке и повторите из «Мои аренды».")
        return
    await message.answer(
        f"{premium_emoji('check')} Запрос подключения передан сервису аренды. Вернитесь на открытую страницу площадки.\n\n"
        + fragment_assignment_steps(row["category"]) + "\n\n"
        "Если подключение не появилось, обратитесь в поддержку — повторно оплачивать аренду не нужно.",
        reply_markup=back_keyboard(),
    )


@dp.callback_query(F.data.startswith("login_code:"))
async def callback_login_code(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    if callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Код можно запросить только в личном чате с ботом.", show_alert=True)
        return
    order_id = callback.data.split(":", 1)[1]
    row = rental_orders.get(order_id)
    if (
        not row
        or int(row["user_id"]) != callback.from_user.id
        or row["category"] != "numbers"
        or row["status"] != "active"
        or not row["end_time"]
        or int(row["end_time"]) <= int(time.time())
    ):
        await callback.answer("Активная аренда не найдена.", show_alert=True)
        return
    await callback.answer("Запрашиваю код…")
    try:
        active = await catalog_api.my_rented()
        if not any(item.get("nft_address") == row["nft_address"] for item in active):
            rental_orders.transition(order_id, "active", "completed")
            await callback.message.answer("Аренда больше не активна.")
            return
        result = await catalog_api.get_login_code(row["nft_address"])
    except CatalogAPIError as exc:
        await callback.message.answer(f"Не удалось получить код: {esc(exc, 180)}")
        return
    safe_result = esc(json.dumps(result, ensure_ascii=False), 3000)
    await callback.message.answer(f"<b>Ответ сервиса с кодом входа</b>\n<code>{safe_result}</code>")


@dp.callback_query(F.data == "notifications")
async def callback_notifications(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    db.upsert_user(callback.from_user)
    await callback.answer()
    await show_notification_settings(callback.message, callback.from_user.id)


async def show_notification_settings(message: Message, user_id: int) -> None:
    prefs = db.get_notification_preferences(user_id)
    labels = [
        ("offers", "Новые предложения"),
        ("favorites", "Избранное"),
        ("rentals", "Окончание аренды"),
        ("orders", "Состояние заказа"),
    ]
    keyboard = [
        [
            icon_button(
                text=f"{'Вкл' if prefs.get(key, 1) else 'Выкл'} · {label}",
                icon="check" if prefs.get(key, 1) else None,
                callback_data=f"notify:{key}",
            )
        ]
        for key, label in labels
    ]
    keyboard.extend(
        [
            [
                icon_button(
                    text=f"{'Вкл' if prefs.get(category, 1) else 'Выкл'} · {CATEGORIES[category]}",
                    icon="check" if prefs.get(category, 1) else None,
                    callback_data=f"notify:{category}",
                )
            ]
            for category in CATEGORIES
        ]
    )
    keyboard.append([icon_button("В меню", icon="back", callback_data="menu")])
    await show_screen(message,
        "Сводки новых предложений и изменения избранного можно настраивать отдельно. "
        "Состояние арендованных через бота объектов видно в разделе «Мои аренды».\n"
        f"Сводки новых предложений проверяются общим заданием примерно раз в {notification_interval_minutes()} минут.",
        InlineKeyboardMarkup(inline_keyboard=keyboard),
    )


@dp.callback_query(F.data.startswith("notify:"))
async def callback_notification_toggle(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    key = callback.data.split(":", 1)[1] if callback.data else ""
    db.upsert_user(callback.from_user)
    try:
        value = db.toggle_notification(callback.from_user.id, key)
    except ValueError:
        await callback.answer("Неверная настройка.", show_alert=True)
        return
    await callback.answer("Уведомление включено." if value else "Уведомление отключено.")
    await show_notification_settings(callback.message, callback.from_user.id)


@dp.callback_query(F.data.startswith("maintenance:set:"))
async def callback_maintenance_confirm(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    value = callback.data.rsplit(":", 1)[-1] if callback.data else ""
    if value not in {"0", "1"}:
        await callback.answer("Неверное действие.", show_alert=True)
        return
    db.set_setting("maintenance_manual", value)
    db.add_admin_action(SETTINGS.admin_id, "maintenance", f"enabled={value}")
    await callback.answer("Настройка сохранена.")
    if callback.message:
        await callback.message.answer(
            "Режим обслуживания включён." if value == "1" else "Режим обслуживания выключен.",
            reply_markup=back_keyboard(),
        )


@dp.callback_query(F.data == "news:publish")
async def callback_publish_news(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    state = db.get_state(SETTINGS.admin_id)
    if state.get("mode") != "broadcast_preview":
        await callback.answer("Предпросмотр устарел.", show_alert=True)
        return
    if not SETTINGS.channel_id:
        await callback.answer("NEWS_CHANNEL_ID не настроен.", show_alert=True)
        return
    body = str(state.get("body", ""))[:3500]
    photo_id = state.get("photo_file_id")
    try:
        if photo_id:
            await bot.send_photo(SETTINGS.channel_id, photo_id)
        if body:
            await bot.send_message(SETTINGS.channel_id, esc(body, 3500), disable_web_page_preview=True)
        announcement_id = state.get("announcement_id")
        if announcement_id:
            db.execute(
                "UPDATE announcements SET status='published',published_at=? WHERE id=?",
                (utc_now(), announcement_id),
            )
        db.add_admin_action(SETTINGS.admin_id, "publish_news", f"announcement_id={announcement_id}")
        db.set_state(SETTINGS.admin_id, None)
        await callback.answer("Опубликовано.")
        if callback.message:
            await callback.message.answer("Новость опубликована.", reply_markup=back_keyboard())
    except Exception as exc:
        if state.get("announcement_id"):
            db.execute(
                "UPDATE announcements SET status='failed',error=? WHERE id=?",
                (type(exc).__name__, state["announcement_id"]),
            )
        db.add_error("news", type(exc).__name__)
        logger.warning("News publication failed (%s)", type(exc).__name__)
        await callback.answer("Не удалось опубликовать. Проверьте права бота в канале.", show_alert=True)


@dp.callback_query(F.data == "news:cancel")
async def callback_cancel_news(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    db.set_state(SETTINGS.admin_id, None)
    await callback.answer("Черновик отменён.")
    if callback.message:
        await callback.message.answer("Публикация отменена.", reply_markup=back_keyboard())


@dp.message(Command("stats"))
async def command_stats(message: Message) -> None:
    if await deny_admin(message):
        return
    args = [value.casefold() for value in (message.text or "").split()[1:]]
    export_csv = any(arg.casefold() == "csv" for arg in args)
    args = [arg for arg in args if arg.casefold() != "csv"]
    now = datetime.now(timezone.utc)
    start_at: str | None = None
    end_at: str | None = None
    if not args or args == ["30d"]:
        start_at, end_at, period = (now - timedelta(days=30)).isoformat(), now.isoformat(), "последние 30 дней"
    elif args == ["today"]:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start_at, end_at, period = start.isoformat(), (start + timedelta(days=1)).isoformat(), "сегодня (UTC)"
    elif args == ["7d"]:
        start_at, end_at, period = (now - timedelta(days=7)).isoformat(), now.isoformat(), "последние 7 дней"
    elif args == ["all"]:
        period = "всё время"
    elif len(args) == 2:
        try:
            first = datetime.combine(datetime.fromisoformat(args[0]).date(), datetime.min.time(), timezone.utc)
            last_date = datetime.fromisoformat(args[1]).date()
            if last_date < first.date():
                raise ValueError
            start_at, end_at = first.isoformat(), (datetime.combine(last_date, datetime.min.time(), timezone.utc) + timedelta(days=1)).isoformat()
            period = f"{first.date().isoformat()} — {last_date.isoformat()} (UTC)"
        except ValueError:
            await message.answer("Формат: /stats [today|7d|30d|all|YYYY-MM-DD YYYY-MM-DD] [csv]")
            return
    else:
        await message.answer("Формат: /stats [today|7d|30d|all|YYYY-MM-DD YYYY-MM-DD] [csv]")
        return

    report = db.period_stats(start_at, end_at)
    rentals_report = db.rental_stats(start_at, end_at)
    status_labels = {
        "quoted": "котировки",
        "created": "создано",
        "pending_payment": "ожидают оплаты",
        "ton_pending": "ожидают TON",
        "ton_review": "TON требуют проверки",
        "paid": "оплачены",
        "sending": "отправляются",
        "needs_review": "требуют проверки",
        "checking_payment": "проверяются",
        "pending_rental": "ожидают подтверждения аренды",
        "active": "активны",
        "completed": "завершены",
        "cancelled": "отменены",
        "failed": "ошибка",
        "refund_pending": "ожидают возврата",
        "refunded": "возвращены",
        "expired": "истекли",
    }
    status_lines = [
        f"{label}: {report['orders_by_status'].get(status, 0)}"
        for status, label in status_labels.items()
    ]
    category_lines = [
        f"{esc(CATEGORIES.get(category, category))}: {report['orders_by_category'].get(category, 0)}"
        for category in CATEGORIES
    ]
    statuses = report["orders_by_status"]
    active = statuses.get("active", 0)
    completed = statuses.get("completed", 0)
    review = statuses.get("needs_review", 0) + statuses.get("ton_review", 0) + statuses.get("refund_pending", 0)
    processing = sum(statuses.get(k, 0) for k in ("paid", "sending", "pending_rental", "checking_payment"))
    categories_text = "\n".join(
        f"{esc(CATEGORIES.get(key, key))}: {count}"
        for key, count in rentals_report["categories"].items()
    ) or "Пока нет подтверждённых аренд"
    text = (
        f"{premium_emoji('document')} <b>Статистика · {esc(period)}</b>\n"
        "<i>Заказы, созданные за выбранный период</i>\n\n"
        f"{premium_emoji('profile')} <b>Аудитория</b>\nВсего: {report['users_total']} · новых: {report['users_new']}\n"
        f"Покупателей: {rentals_report['buyers']} · повторных: {rentals_report['repeat_buyers']}\n\n"
        f"{premium_emoji('gift')} <b>Подтверждённые аренды</b>\nВсего: {rentals_report['successful']}"
        f" · продлений: {rentals_report['extensions']}\n{categories_text}\n\n"
        f"{premium_emoji('star')} <b>Поступления по заказам</b>\n"
        f"TON: {format_ton(rentals_report['ton_received'])}\n"
        f"Stars: {rentals_report['stars_received']} · возвращено: {rentals_report['stars_refunded']}\n"
        "<i>Поступления — до расходов; TON включает частичные платежи.</i>\n\n"
        f"{premium_emoji('box')} <b>Состояние заказов периода</b>\nАктивны: {active} · завершены: {completed}\n"
        f"В обработке: {processing} · требуют внимания: {review}\n"
        f"Возвращены: {statuses.get('refunded', 0)}\n"
        f"Ожидают оплаты: {statuses.get('pending_payment', 0) + statuses.get('ton_pending', 0)}"
        f" · котировки: {statuses.get('quoted', 0)}\n\n"
        "/stats today · /stats 7d · /stats 30d · /stats all\n"
        "CSV: /stats 30d csv"
    )
    if not export_csv:
        await message.answer(text)
        return

    rows: list[tuple[str, str | int]] = [
        ("Период", period),
        ("Пользователей всего", report["users_total"]),
        ("Новых пользователей", report["users_new"]),
        ("Избранных предложений", report["favorites"]),
        ("Заказов", report["orders_total"]),
        ("Повторных клиентов по сохранённым заказам", report["repeat_users"]),
        ("Создано промокодов", report["promos_created"]),
        ("Применений промокодов", report["promo_uses"]),
        ("Отправлено уведомлений", report["notifications_sent"]),
        ("Ошибок в журнале", report["delivery_errors"]),
        ("Админских действий", report["admin_actions"]),
        ("Подтверждённых аренд", rentals_report["successful"]),
        ("Продлений", rentals_report["extensions"]),
        ("Покупателей", rentals_report["buyers"]),
        ("Повторных покупателей", rentals_report["repeat_buyers"]),
        ("Поступило TON (включая частичные платежи)", format_ton(rentals_report["ton_received"])),
        ("Поступило Stars", rentals_report["stars_received"]),
        ("Возвращено Stars", rentals_report["stars_refunded"]),
    ]
    rows.extend((f"Заказов: {status_labels.get(status, status)}", count) for status, count in report["orders_by_status"].items())
    rows.extend((f"Заказов: {CATEGORIES.get(category, category)}", count) for category, count in report["orders_by_category"].items())
    rows.extend((f"Подтверждено: {CATEGORIES.get(category, category)}", count) for category, count in rentals_report["categories"].items())
    csv_file = io.StringIO(newline="")
    writer = csv.writer(csv_file)
    writer.writerow(("Показатель", "Значение"))
    writer.writerows(rows)
    filename = "ton-lease-stats-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + ".csv"
    await message.answer_document(
        BufferedInputFile(csv_file.getvalue().encode("utf-8-sig"), filename=filename),
        caption=f"Отчёт за период: {esc(period)}",
    )


@dp.message(Command("order"))
async def command_order(message: Message) -> None:
    if await deny_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Формат: /order ID")
        return
    order_id = parts[1].strip()
    row = db.fetchone("SELECT * FROM orders WHERE order_id=?", (order_id,))
    if not row:
        row = rental_orders.get(order_id)
    if not row:
        await message.answer("Заказ с таким ID не найден.")
        return
    await message.answer(
        f"<b>Заказ</b> <code>{esc(row['order_id'])}</code>\n"
        f"Telegram ID: <code>{row['user_id']}</code>\n"
        f"Категория: {esc(row['category'])}\nСтатус: {esc(row['status'])}\n"
        f"Создан: {esc(row['created_at'])}\nОбновлён: {esc(row['updated_at'])}"
        + (
            f"\nNFT: <code>{esc(row['nft_address'], 120)}</code>\n"
            f"Сумма API: {format_ton(int(row['quote_amount_nano']))} TON\n"
            + (f"Оплата TON: {format_ton(int(row['ton_received_nano'] or 0))} / "
               f"{format_ton(int(row['ton_price_nano'] or 0))} TON\n"
               f"Комментарий: <code>{esc(row['ton_invoice_memo'] or 'нет', 80)}</code>\n"
               f"Входящий TX: <code>{esc(row['ton_payment_tx_hash'] or 'нет', 160)}</code>\n"
               if row["payment_method"] == "ton" else f"Оплата: {int(row['stars_amount'])} Stars\n")
            + f"Hash исходящего сообщения: <code>{esc(row['send_message_hash'] or 'нет', 100)}</code>\n"
            + ("" if row["payment_method"] == "ton" else
               f"Возврат Stars: {esc(row['refund_status'] or 'не запрошен', 30)}\n")
            + f"Ошибка/примечание: {esc(row['refund_error'] or 'нет', 200)}"
            if "quote_amount_nano" in row.keys()
            else ""
        )
    )


@dp.message(Command("confirmrent"))
async def command_confirm_rental(message: Message) -> None:
    async with fulfillment_lock:
        await _command_confirm_rental(message)


async def _command_confirm_rental(message: Message) -> None:
    if await deny_admin(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.answer("После проверки платежа и аренды используйте /confirmrent ID.")
        return
    order_id = parts[1]
    row = rental_orders.get(order_id)
    paid = bool(row and (row["charge_id"] or (row["payment_method"] == "ton" and
        int(row["ton_received_nano"] or 0) == int(row["ton_price_nano"] or 0) and
        row["ton_payment_status"] == "paid")))
    if not row or row["status"] != "needs_review" or not paid:
        await message.answer("Нужен оплаченный заказ в статусе needs_review.")
        return
    try:
        active = await catalog_api.my_rented()
    except CatalogAPIError:
        await message.answer("Не удалось проверить аренду в API. Повторите позже.")
        return
    rented = next((item for item in active if item.get("nft_address") == row["nft_address"]), None)
    end_time = rented.get("end_time") if rented else None
    if type(end_time) is not int or end_time <= int(time.time()):
        await message.answer("API не подтвердил действующую аренду и её срок.")
        return
    if not rental_orders.activate(order_id, end_time, expected=("needs_review",)):
        await message.answer("Статус заказа уже изменился. Проверьте /order.")
        return
    db.add_admin_action(SETTINGS.admin_id, "confirm_rental", order_id)
    await message.answer("Аренда подтверждена и доступна пользователю в «Мои аренды».")
    await send_order_notification(
        int(row["user_id"]),
        f"Аренда подтверждена: <b>{esc(row['nft_name'], 180)}</b>. Откройте «Мои аренды».",
    )


async def send_order_notification(user_id: int, text: str, **kwargs: Any) -> None:
    if not db.get_notification_preferences(user_id).get("orders", 1):
        return
    try:
        await bot.send_message(user_id, text, **kwargs)
    except Exception as exc:
        logger.warning("Order notification failed (%s)", type(exc).__name__)


@dp.message(Command("refund"))
async def command_refund(message: Message) -> None:
    async with fulfillment_lock:
        await _command_refund(message)


async def _command_refund(message: Message) -> None:
    if await deny_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Формат: /refund RENTAL_ORDER_ID")
        return
    order_id = parts[1].strip()
    row = rental_orders.get(order_id)
    if not row:
        await message.answer("Заказ не найден.")
        return
    if row["refund_status"] == "refunded" or row["status"] == "refunded":
        await message.answer("Оплата по этому заказу уже возвращена. Повторного списания не будет.")
        return
    if row["payment_method"] == "ton":
        await message.answer("Заказ оплачен TON. Возврат нужно провести вручную после проверки "
                             "поступления и адреса отправителя. Команда /refund работает только для Stars.")
        return
    if not row["charge_id"]:
        await message.answer("По этому заказу нет полученного платежа Stars — возвращать нечего.")
        return
    if message.chat.type != "private":
        await message.answer("Для возврата откройте личный чат с ботом.")
        return
    await message.answer(
        f"<b>Возврат оплаты</b>\nЗаказ: <code>{esc(order_id, 48)}</code>\n"
        f"{esc(row['nft_name'], 180)} · {row['paid_stars'] or row['stars_amount']} Stars\n\n"
        "Вернуть Stars покупателю? Уже выданная аренда останется доступна до окончания срока. "
        "Потраченные TON эта операция не возвращает; отправленный перевод не отменяет.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [icon_button("Вернуть Stars", icon="star", callback_data=f"refund_confirm:{order_id}")],
            [icon_button("Отмена", icon="back", callback_data="menu")],
        ]),
    )


@dp.callback_query(F.data.startswith("refund_confirm:"))
async def callback_refund_confirm(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    if not callback.message or callback.message.chat.type != "private" or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer("Проверяю возврат…")
    order_id = callback.data.split(":", 1)[1]
    async with fulfillment_lock:
        row = rental_orders.get(order_id)
        if not row or not row["charge_id"]:
            await callback.message.answer("Заказ не найден или платёж не получен.")
            return
        if row["refund_status"] == "refunded" or row["status"] == "refunded":
            await callback.message.answer("Оплата уже возвращена. Повторного списания не будет.")
            return
        if await refund_rental_order(order_id, "Возврат подтверждён владельцем", owner_override=True):
            db.add_admin_action(SETTINGS.admin_id, "refund_rental_order", order_id)
            await callback.message.answer(f"Stars возвращены по заказу <code>{esc(order_id, 48)}</code>.")
        else:
            await callback.message.answer("Telegram не подтвердил возврат. Попытка сохранена; повторите /refund с номером заказа.")


@dp.message(Command("user"))
async def command_user(message: Message) -> None:
    if await deny_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip().isdigit():
        await message.answer("Формат: /user TELEGRAM_ID")
        return
    user_id = int(parts[1].strip())
    row = db.fetchone("SELECT * FROM users WHERE user_id=?", (user_id,))
    if not row:
        await message.answer("Пользователь не найден в базе.")
        return
    orders = int(db.scalar("SELECT COUNT(*) FROM orders WHERE user_id=?", (user_id,))) + int(
        db.scalar("SELECT COUNT(*) FROM rental_orders WHERE user_id=?", (user_id,))
    )
    favorites = int(db.scalar("SELECT COUNT(*) FROM favorites WHERE user_id=?", (user_id,)))
    await message.answer(
        f"<b>Пользователь</b> <code>{user_id}</code>\n"
        f"Username: @{esc(row['username'] or 'не указан')}\n"
        f"Имя: {esc(row['first_name'])} {esc(row['last_name'])}\n"
        f"Заказов: {orders}\nИзбранное: {favorites}\n"
        f"В базе с: {esc(row['joined_at'])}"
    )


@dp.message(Command("setmarkup"))
async def command_setmarkup(message: Message) -> None:
    if await deny_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    try:
        percent = int(parts[1]) if len(parts) == 2 else -1
    except ValueError:
        percent = -1
    if not 0 <= percent <= 100:
        await message.answer("Формат: /setmarkup 0..100")
        return
    old = db.get_setting("markup_percent", str(SETTINGS.default_markup_percent))
    db.set_setting("markup_percent", str(percent))
    db.add_admin_action(SETTINGS.admin_id, "set_markup", f"{old}->{percent}")
    await message.answer(
        f"Ставка сохранена: {percent}%. Она учитывается в новых расчётах цены для Stars и TON."
    )


@dp.message(Command("maintenance"))
async def command_maintenance(message: Message) -> None:
    if await deny_admin(message):
        return
    current = db.get_setting("maintenance_manual", "0") == "1"
    action = "выключить" if current else "включить"
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [icon_button(f"Подтвердить: {action} техработы", icon="check", callback_data=f"maintenance:set:{'0' if current else '1'}")],
            [icon_button("Отмена", icon="back", callback_data="menu")],
        ]
    )
    await message.answer(f"Подтвердите действие: {action} режим обслуживания.", reply_markup=keyboard)


@dp.message(Command("backup"))
async def command_backup(message: Message) -> None:
    if await deny_admin(message):
        return
    try:
        path = db.create_backup(SETTINGS.backup_dir, SETTINGS.backups_to_keep)
        db.add_admin_action(SETTINGS.admin_id, "backup", path.name)
        await message.answer(f"Резервная копия создана:\n<code>{esc(path)}</code>")
    except Exception as exc:
        db.add_error("backup", type(exc).__name__)
        logger.exception("Backup failed")
        await message.answer("Не удалось создать резервную копию. Подробности сохранены в журнале.")


@dp.message(Command("errors"))
async def command_errors(message: Message) -> None:
    if await deny_admin(message):
        return
    rows = db.fetchall(
        "SELECT component,message,created_at FROM error_log ORDER BY id DESC LIMIT 12"
    )
    if not rows:
        await message.answer("Ошибок в журнале нет.")
        return
    lines = [
        f"• {esc(row['created_at'], 32)} [{esc(row['component'], 30)}] {esc(row['message'], 180)}"
        for row in rows
    ]
    await message.answer("<b>Последние ошибки</b>\n" + "\n".join(lines))


@dp.message(Command("health"))
async def command_health(message: Message) -> None:
    if await deny_admin(message):
        return
    task_status = "работает" if background_task and not background_task.done() else "не работает"
    last_sync = esc(db.get_setting("last_catalog_sync", "ещё не выполнялась"), 40)
    await message.answer(
        f"API каталога: {'настроен' if SETTINGS.catalog_api_token else 'токен отсутствует'}\n"
        f"Каталог: {'закрыт' if db.get_setting('catalog_closed','1') == '1' else 'открыт'}\n"
        f"Техработы: {'включены' if db.get_setting('maintenance_manual','0') == '1' else 'выключены'}\n"
        f"Фоновое задание: {task_status}\n"
        f"Интервал сводок: {notification_interval_minutes()} мин.\n"
        f"Последняя синхронизация: {last_sync}\n"
        f"Платежи: {'включены' if SETTINGS.payments_enabled else 'выключены (только котировки)'}\n"
    )


@dp.message(Command("promo"))
async def command_promo(message: Message) -> None:
    if await deny_admin(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 5:
        await message.answer("Формат: /promo CODE DISCOUNT_PERCENT MAX_USES VALID_DAYS")
        return
    code = parts[1].upper()
    try:
        discount, max_uses, valid_days = map(int, parts[2:])
    except ValueError:
        await message.answer("Процент, лимит и срок должны быть целыми числами.")
        return
    if not re.fullmatch(r"[A-Z0-9_-]{3,32}", code):
        await message.answer("Код: 3–32 латинских букв, цифр, дефисов или подчёркиваний.")
        return
    if not 1 <= discount <= 100 or max_uses < 1 or not 1 <= valid_days <= 3650:
        await message.answer("Процент: 1–100, лимит: не меньше 1, срок: 1–3650 дней.")
        return
    try:
        db.create_promo(code, discount, max_uses, valid_days, SETTINGS.admin_id)
    except Exception:
        await message.answer("Такой код уже существует или не прошёл проверку.")
        return
    db.add_admin_action(SETTINGS.admin_id, "create_promo", f"{code}; {discount}; {max_uses}; {valid_days}")
    await message.answer(
        f"Промокод <code>{esc(code)}</code> сохранён как неактивный. "
        "Он не опубликован и не применяется, пока оплата и расчёт скидки отключены."
    )


@dp.message(Command("promo_stats"))
async def command_promo_stats(message: Message) -> None:
    if await deny_admin(message):
        return
    rows = db.fetchall(
        """SELECT p.code,p.discount_percent,p.max_uses,p.expires_at,p.enabled,
                  COUNT(u.user_id) AS uses
           FROM promo_codes p LEFT JOIN promo_uses u ON u.code=p.code
           GROUP BY p.code ORDER BY p.created_at DESC LIMIT 30"""
    )
    if not rows:
        await message.answer("Промокодов пока нет.")
        return
    lines = [
        f"• <code>{esc(row['code'])}</code>: {row['uses']}/{row['max_uses']}, "
        f"{row['discount_percent']}%, до {esc(row['expires_at'], 25)}, "
        f"{'активен' if row['enabled'] else 'выключен'}"
        for row in rows
    ]
    await message.answer("<b>Промокоды</b>\n" + "\n".join(lines))


@dp.message(Command("broadcast"))
async def command_broadcast(message: Message) -> None:
    if await deny_admin(message):
        return
    db.set_state(SETTINGS.admin_id, {"mode": "broadcast"})
    await message.answer(
        "Отправьте текст новости или изображение с подписью. Бот покажет предпросмотр; "
        "публикация произойдёт только после подтверждения."
    )


@dp.message(Command("setwelcome"))
async def command_setwelcome(message: Message) -> None:
    if await deny_admin(message):
        return
    db.set_state(SETTINGS.admin_id, {"mode": "set_welcome"})
    await message.answer("Отправьте новый текст приветствия. Он будет показан на экране /start.")


async def send_fragment_guide_images(message: Message) -> None:
    try:
        photos = json.loads(db.get_setting("fragment_guide_photos", "[]"))
    except (ValueError, TypeError):
        return
    if not isinstance(photos, list) or len(photos) != 2 or not all(isinstance(p, str) and p for p in photos):
        return
    captions = (
        "Шаг 1. Нажмите значок QR в левом верхнем углу окна подключения.",
        "Шаг 2. Нажмите Copy link и отправьте скопированную ссылку в этот чат.",
    )
    for photo, caption in zip(photos, captions):
        try:
            await message.answer_photo(photo, caption=caption)
        except TelegramBadRequest:
            logger.warning("Fragment guide image unavailable")


@dp.message(Command("setguide", "setfragmentguide"))
async def command_set_fragment_guide(message: Message) -> None:
    if await deny_admin(message):
        return
    if message.chat.type != "private":
        await message.answer("Загружайте инструкцию в личном чате с ботом.")
        return
    db.set_state(SETTINGS.admin_id, {"mode": "fragment_guide_upload", "photos": []})
    await message.answer(
        "Отправьте первый скриншот как фото: где нажать значок QR в левом верхнем углу.\n"
        "Затем я попрошу второй — с кнопкой Copy link. Отправляйте по одному, без альбома.\n"
        "Оба скриншота появятся у покупателей после загрузки второго. Отмена: /cancel."
    )


@dp.message(Command("guide", "fragmentguide"))
async def command_preview_fragment_guide(message: Message) -> None:
    if await deny_admin(message):
        return
    if not db.get_setting("fragment_guide_photos", ""):
        await message.answer("Скриншоты ещё не загружены. Используйте /setguide.")
        return
    await message.answer("Скриншоты, которые увидит покупатель:")
    await send_fragment_guide_images(message)


@dp.message(Command("setbanner"))
async def command_setbanner(message: Message) -> None:
    if await deny_admin(message):
        return
    db.set_state(SETTINGS.admin_id, {"mode": "set_banner"})
    await message.answer("Отправьте изображение для баннера /start.")


@dp.message(Command("clearbanner"))
async def command_clearbanner(message: Message) -> None:
    if await deny_admin(message):
        return
    db.set_setting("banner_file_id", "")
    db.set_state(SETTINGS.admin_id, None)
    db.add_admin_action(SETTINGS.admin_id, "clear_banner")
    await message.answer("Баннер сброшен.")


@dp.message(Command("cancel"))
async def command_cancel(message: Message) -> None:
    if not message.from_user:
        return
    db.set_state(message.from_user.id, None)
    await message.answer("Текущий сценарий отменён.", reply_markup=main_keyboard())


@dp.message(F.text)
async def handle_text_state(message: Message) -> None:
    if not message.from_user or not message.text or message.text.startswith("/"):
        return
    user_id = message.from_user.id
    state = db.get_state(user_id)
    mode = state.get("mode")
    if mode == "fragment_guide_upload" and is_admin(user_id):
        await message.answer("Пришлите скриншот как фото, по одному. Отмена: /cancel.")
        return
    if mode == "stars_username":
        await receive_stars_username(message, user_id)
        return
    if mode == "stars_quantity":
        await receive_stars_quantity(message, user_id)
        return
    if mode == "fragment_connect":
        await connect_user_fragment(message, user_id, str(state.get("order_id", "")))
        return
    if mode == "extend_duration":
        raw = message.text.strip()
        if not raw.isdigit() or len(raw) > 4:
            await message.answer("Введите новый общий срок целым числом дней.")
            return
        await send_extension_quote(message, user_id, str(state.get("parent_order_id", "")), int(raw))
        return
    if mode == "rent_duration":
        raw_days = message.text.strip()
        if not raw_days.isdigit() or len(raw_days) > 4:
            await message.answer("Введите срок целым числом дней.")
            return
        await send_rental_quote(message, user_id, int(state.get("item_id", 0)), int(raw_days))
        return
    if mode == "search":
        term = message.text.strip()[:120]
        if not term:
            await message.answer("Введите часть названия.")
            return
        state.update({"mode": "catalog", "search": term, "cursor": None, "next_cursor": None, "page": 0})
        db.set_state(user_id, state)
        await show_catalog(message, user_id)
        return
    if mode == "filter":
        category = state.get("category")
        key = state.get("filter_key")
        if category != "gifts" or key not in GIFT_FILTERS:
            db.set_state(user_id, None)
            await message.answer("Этот фильтр недоступен.")
            return
        filters = state.get("filters") if isinstance(state.get("filters"), dict) else {}
        filters[key] = message.text.strip()[:160]
        state.update({"mode": "catalog", "filters": filters, "cursor": None, "next_cursor": None})
        db.set_state(user_id, state)
        await show_catalog(message, user_id)
        return
    if mode == "set_welcome":
        if not is_admin(user_id):
            db.set_state(user_id, None)
            return
        welcome = message.text.strip()[:1800]
        if not welcome:
            await message.answer("Текст приветствия пуст.")
            return
        db.set_setting("welcome_text", welcome)
        db.add_admin_action(SETTINGS.admin_id, "set_welcome")
        db.set_state(user_id, None)
        await message.answer("Приветствие сохранено.")
        return
    if mode == "broadcast":
        if not is_admin(user_id):
            db.set_state(user_id, None)
            return
        body = message.text.strip()[:3500]
        if not body:
            await message.answer("Текст новости пуст.")
            return
        await prepare_news_preview(message, user_id, body, None)
        return


@dp.message(F.photo)
async def handle_photo_state(message: Message) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    state = db.get_state(message.from_user.id)
    if state.get("mode") == "fragment_guide_upload":
        if message.chat.type != "private":
            return
        if message.media_group_id:
            await message.answer("Отправьте скриншот отдельным фото, без альбома, чтобы сохранить порядок шагов.")
            return
        photo_id = message.photo[-1].file_id if message.photo else None
        if not photo_id:
            await message.answer("Не удалось прочитать фото. Отправьте его ещё раз.")
            return
        photos = state.get("photos", []) + [photo_id]
        if len(photos) == 1:
            db.set_state(message.from_user.id, {"mode": "fragment_guide_upload", "photos": photos})
            await message.answer("Первый скриншот принят. Теперь отправьте второй — с кнопкой Copy link.")
            return
        db.set_setting("fragment_guide_photos", json.dumps(photos[:2]))
        db.set_state(message.from_user.id, None)
        db.add_admin_action(SETTINGS.admin_id, "set_fragment_guide", "2 photos")
        await message.answer("Оба скриншота сохранены. Покупатели увидят их по кнопке «Подключить NFT к профилю». Предпросмотр: /guide.")
        return
    if state.get("mode") == "set_banner":
        photo_id = message.photo[-1].file_id if message.photo else None
        if not photo_id:
            await message.answer("Не удалось прочитать изображение.")
            return
        db.set_setting("banner_file_id", photo_id)
        db.add_admin_action(SETTINGS.admin_id, "set_banner")
        db.set_state(message.from_user.id, None)
        await message.answer("Баннер сохранён.")
        return
    if state.get("mode") != "broadcast":
        return
    photo_id = message.photo[-1].file_id if message.photo else None
    body = (message.caption or "").strip()[:3500]
    if not photo_id:
        await message.answer("Не удалось прочитать изображение.")
        return
    await prepare_news_preview(message, message.from_user.id, body, photo_id)


async def prepare_news_preview(
    message: Message, admin_id: int, body: str, photo_file_id: str | None
) -> None:
    cur = db.execute(
        """INSERT INTO announcements(admin_id,body,photo_file_id,status,created_at)
           VALUES(?,?,?,'draft',?)""",
        (admin_id, body, photo_file_id, utc_now()),
    )
    announcement_id = int(cur.lastrowid)
    db.set_state(
        admin_id,
        {
            "mode": "broadcast_preview",
            "announcement_id": announcement_id,
            "body": body,
            "photo_file_id": photo_file_id,
        },
    )
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [icon_button("Опубликовать", icon="news", callback_data="news:publish")],
            [icon_button("Отмена", icon="back", callback_data="news:cancel")],
        ]
    )
    preview = esc(body, 3500) if body else "Изображение без текста"
    await message.answer("<b>Предпросмотр новости</b>\n\n" + preview, reply_markup=markup)
    if photo_file_id:
        try:
            await bot.send_photo(admin_id, photo_file_id)
        except TelegramBadRequest:
            pass


async def sync_new_offers() -> None:
    if not SETTINGS.catalog_api_token:
        return
    enabled_categories = [category for category in CATEGORIES if category_enabled(category)]
    if not enabled_categories:
        return
    pages: dict[str, list[dict[str, Any]]] = {}
    try:
        for category in enabled_categories:
            items, _ = await catalog_api.available(category, sort_by="recently_touch", limit=100)
            pages[category] = items
            record_api_success()
    except CatalogAPIError as exc:
        await record_api_failure(exc)
        return
    now = datetime.now(timezone.utc)
    last = db.get_setting("last_catalog_sync", "")
    initialized = db.get_setting("catalog_initialized", "0") == "1"
    stale = False
    if last:
        try:
            stale = (now - datetime.fromisoformat(last)).total_seconds() > max(1800, notification_interval_minutes() * 120)
        except ValueError:
            stale = True
    seed_only = not initialized or stale
    new_offers: dict[str, list[dict[str, Any]]] = {key: [] for key in CATEGORIES}
    changed_offers: dict[str, list[dict[str, Any]]] = {key: [] for key in CATEGORIES}
    for category, items in pages.items():
        with db.transaction() as conn:
            for item in items:
                address = str(item.get("nft_address", ""))
                if not address:
                    continue
                old = conn.execute(
                    "SELECT price_per_day FROM offer_snapshot WHERE category=? AND nft_address=?",
                    (category, address),
                ).fetchone()
                if old is None and not seed_only:
                    new_offers[category].append(item)
                elif old is not None and not seed_only and str(old["price_per_day"]) != str(item.get("price_per_day", "")):
                    changed_offers[category].append(item)
                conn.execute(
                    """INSERT INTO offer_snapshot(category,nft_address,price_per_day,first_seen_at,last_seen_at)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(category,nft_address) DO UPDATE SET
                         price_per_day=excluded.price_per_day,last_seen_at=excluded.last_seen_at""",
                    (category, address, str(item.get("price_per_day", "")), utc_now(), utc_now()),
                )
    db.set_setting("catalog_initialized", "1")
    db.set_setting("last_catalog_sync", now.isoformat(timespec="seconds"))
    if not seed_only and any(new_offers.values()):
        await deliver_offer_digest(new_offers)
    if not seed_only and any(changed_offers.values()):
        await deliver_favorite_updates(changed_offers)


async def deliver_favorite_updates(items_by_category: dict[str, list[dict[str, Any]]]) -> None:
    for category, items in items_by_category.items():
        for item in items:
            address = str(item.get("nft_address", ""))
            rate_hash = hashlib.sha256(str(item.get("price_per_day", "")).encode()).hexdigest()[:12]
            event_key = f"rate:{category}:{address}:{rate_hash}"
            users = db.fetchall(
                """SELECT u.user_id,p.favorites_enabled,p.gifts_enabled,p.usernames_enabled,p.numbers_enabled
                   FROM favorites f JOIN users u ON u.user_id=f.user_id
                   JOIN notification_preferences p ON p.user_id=u.user_id
                   WHERE f.category=? AND f.nft_address=? AND u.active=1""",
                (category, address),
            )
            for user in users:
                user_id = int(user["user_id"])
                if not user["favorites_enabled"] or not user[CATEGORY_KEYS[category]]:
                    continue
                if db.fetchone(
                    "SELECT 1 FROM notification_deliveries WHERE user_id=? AND event_key=?",
                    (user_id, event_key),
                ):
                    continue
                try:
                    await bot.send_message(
                        user_id,
                        f"В избранном обновились данные предложения «{esc(item.get('nft_name', 'Без названия'), 120)}». "
                        "Откройте каталог и запросите актуальную стоимость аренды.",
                    )
                    db.execute(
                        """INSERT OR IGNORE INTO notification_deliveries(user_id,event_key,kind,sent_at)
                           VALUES(?,?,?,?)""",
                        (user_id, event_key, "favorites", utc_now()),
                    )
                except TelegramForbiddenError:
                    db.execute("UPDATE users SET active=0 WHERE user_id=?", (user_id,))
                except Exception as exc:
                    db.add_error("notification_delivery", type(exc).__name__)
                    logger.warning("Favorite update failed for user %s (%s)", user_id, type(exc).__name__)


async def deliver_offer_digest(items_by_category: dict[str, list[dict[str, Any]]]) -> None:
    users = db.fetchall(
        """SELECT u.user_id,p.offers_enabled,p.gifts_enabled,p.usernames_enabled,p.numbers_enabled
           FROM users u JOIN notification_preferences p ON p.user_id=u.user_id
           WHERE u.active=1"""
    )
    for row in users:
        user_id = int(row["user_id"])
        selected: list[tuple[str, dict[str, Any], str]] = []
        if not row["offers_enabled"]:
            continue
        for category, items in items_by_category.items():
            if not row[CATEGORY_KEYS[category]]:
                continue
            for item in items:
                address = str(item.get("nft_address", ""))
                event_key = f"new:{category}:{address}"
                if db.fetchone(
                    "SELECT 1 FROM notification_deliveries WHERE user_id=? AND event_key=?",
                    (user_id, event_key),
                ):
                    continue
                selected.append((category, item, event_key))
        if not selected:
            continue
        selected = selected[:24]
        chunks = [selected[i : i + 8] for i in range(0, len(selected), 8)]
        try:
            for chunk in chunks:
                lines = [
                    f"• {esc(item.get('nft_name', 'Без названия'), 100)} — "
                    f"{esc(CATEGORIES.get(category, category))}"
                    for category, item, _ in chunk
                ]
                await bot.send_message(
                    user_id,
                    "<b>Новые предложения</b>\n" + "\n".join(lines)
                    + "\nОткройте каталог, чтобы проверить актуальную карточку.",
                )
                with db.transaction() as conn:
                    for _, _, key in chunk:
                        conn.execute(
                            """INSERT OR IGNORE INTO notification_deliveries(user_id,event_key,kind,sent_at)
                               VALUES(?,?,?,?)""",
                            (user_id, key, "offers", utc_now()),
                        )
        except TelegramForbiddenError:
            db.execute("UPDATE users SET active=0 WHERE user_id=?", (user_id,))
        except Exception as exc:
            db.add_error("notification_delivery", type(exc).__name__)
            logger.warning("Notification delivery failed for user %s (%s)", user_id, type(exc).__name__)


async def notify_rental_expirations() -> None:
    now = int(time.time())
    rows = db.fetchall(
        "SELECT r.* FROM rental_orders r JOIN users u ON u.user_id=r.user_id "
        "JOIN notification_preferences p ON p.user_id=r.user_id "
        "WHERE r.parent_order_id IS NULL AND r.status IN ('active','completed') AND r.end_time>? AND r.end_time<=? "
        "AND u.active=1 AND p.rentals_enabled=1",
        (now - 86400, now + 86400),
    )
    for row in rows:
        ended = int(row["end_time"]) <= now
        kind = "ended" if ended else "ending"
        key = f"rental:{row['order_id']}:{row['end_time']}:{kind}"
        if db.fetchone("SELECT 1 FROM notification_deliveries WHERE user_id=? AND event_key=?", (row["user_id"], key)):
            continue
        deadline = datetime.fromtimestamp(int(row["end_time"]), timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        text = ("Аренда завершилась" if ended else "Аренда заканчивается в течение суток")
        try:
            await bot.send_message(int(row["user_id"]), f"{text}: <b>{esc(row['nft_name'], 180)}</b>.\nСрок: {deadline}.",
                reply_markup=order_help_keyboard() if ended else InlineKeyboardMarkup(inline_keyboard=[[icon_button("Продлить аренду", icon="next", callback_data=f"extend:{row['order_id']}")]]))
            db.execute(
                "INSERT OR IGNORE INTO notification_deliveries(user_id,event_key,kind,sent_at) VALUES(?,?,?,?)",
                (row["user_id"], key, "rentals", utc_now()),
            )
        except TelegramForbiddenError:
            db.execute("UPDATE users SET active=0 WHERE user_id=?", (row["user_id"],))
        except Exception as exc:
            db.add_error("rental_notification", type(exc).__name__)
    rental_orders.expire_orders()


async def send_rental_admin_logs() -> None:
    # A single consumer drains durable events created in the activation transaction.
    # No historical backfill and no alerts for quotes or unfinished payments.
    pending = db.fetchall(
        "SELECT r.*, l.attempts, u.username, u.first_name FROM rental_admin_logs l "
        "JOIN rental_orders r ON r.order_id=l.order_id "
        "LEFT JOIN users u ON u.user_id=r.user_id "
        "WHERE l.sent_at IS NULL AND l.next_attempt<=? ORDER BY l.created_at LIMIT 5",
        (int(time.time()),),
    )
    for row in pending:
        user_id = int(row["user_id"])
        name = esc(row["first_name"] or "Покупатель", 80)
        username = f" · @{esc(row['username'], 40)}" if row["username"] else ""
        payment = (f"{format_ton(row['ton_received_nano'])} TON" if row["payment_method"] == "ton"
                   else f"{int(row['paid_stars'] or 0)} Stars")
        end = datetime.fromtimestamp(int(row["end_time"]), timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
        title = "Аренда продлена" if row["parent_order_id"] else "Новая аренда"
        text = (
            f"{premium_emoji('check')} <b>{title}</b>\n\n"
            f'{premium_emoji("profile")} <a href="tg://user?id={user_id}">{name}</a>{username}\n'
            f"ID: <code>{user_id}</code>\n\n"
            f"{premium_emoji('gift')} <b>{esc(row['nft_name'], 180)}</b>\n"
            f"{esc(CATEGORIES.get(row['category'], row['category']))} · {int(row['duration_seconds']) // 86400} дн.\n"
            f"{premium_emoji('document')} До: {end}\n"
            f"{premium_emoji('star')} Оплачено: <b>{payment}</b>\n\n"
            f"Заказ: <code>{esc(row['order_id'], 48)}</code>\n"
            f"/order {esc(row['order_id'], 48)}"
        )
        try:
            await bot.send_message(SETTINGS.admin_id, text, disable_notification=True,
                                   link_preview_options=LinkPreviewOptions(is_disabled=True))
        except Exception as exc:
            attempts = int(row["attempts"]) + 1
            delay = max(min(3600, 60 * 2 ** min(attempts, 6)), int(getattr(exc, "retry_after", 0)))
            db.execute("UPDATE rental_admin_logs SET attempts=?,next_attempt=? WHERE order_id=?",
                       (attempts, int(time.time()) + delay, row["order_id"]))
            logger.warning("Rental admin log deferred (%s)", type(exc).__name__)
            break
        db.execute("UPDATE rental_admin_logs SET sent_at=? WHERE order_id=?", (utc_now(), row["order_id"]))


async def notifications_loop() -> None:
    last_catalog_check = time.monotonic()
    while True:
        try:
            await reconcile_rental_orders()
            if SETTINGS.payments_enabled:
                await reconcile_ton_rentals()
            if SETTINGS.stars_sales_enabled:
                await reconcile_star_sales()
            for pending in db.fetchall("SELECT order_id FROM rental_orders WHERE status='paid' ORDER BY created_at LIMIT 5"):
                if SETTINGS.payments_enabled:
                    await process_paid_rental(pending["order_id"])
            await send_rental_admin_logs()
            await notify_rental_expirations()
            if time.monotonic() - last_catalog_check >= notification_interval_minutes() * 60:
                await sync_new_offers()
                last_catalog_check = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            db.add_error("notifications", type(exc).__name__)
            logger.exception("Notification job failed")
        await asyncio.sleep(60)


async def startup(_: Bot | None = None) -> None:
    global background_task, instance_file
    lock_path = SETTINGS.data_dir / "bot.lock"
    instance_file = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(instance_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise RuntimeError("Another TON Lease bot instance is already running.") from exc
    try:
        os.chmod(lock_path, 0o600)
    except OSError:
        pass
    if SETTINGS.catalog_api_token:
        await catalog_api.start()
        try:
            await catalog_api.health_check()
            record_api_success()
        except CatalogAPIError as exc:
            await record_api_failure(exc)
    for pending in rental_orders.sending_orders():
        order_id = str(pending["order_id"])
        rental_orders.transition(
            order_id,
            "sending",
            "needs_review",
            refund_error="bot restarted during TON send; automatic retry blocked",
        )
        await alert_admin_review(
            order_id,
            "Бот перезапустился во время отправки. Повторная отправка автоматически запрещена.",
        )
    paid_orders = db.fetchall("SELECT order_id FROM rental_orders WHERE status='paid'")
    for pending in paid_orders:
        order_id = str(pending["order_id"])
        if SETTINGS.payments_enabled and SETTINGS.catalog_api_token:
            await process_paid_rental(order_id)
        else:
            await handle_unfulfilled_rental(order_id, "Оплата получена при выключенных платежах")
    if SETTINGS.payments_enabled:
        await reconcile_ton_rentals()
    if SETTINGS.stars_sales_enabled:
        for row in star_sales.work():
            if row["status"] == "sending":
                star_sales.transition(row["order_id"], "sending", "needs_review",
                                      error="Перезапуск во время отправки; повторная отправка запрещена")
                await alert_admin_star_sale(row["order_id"], "Перезапуск во время отправки")
    background_task = asyncio.create_task(notifications_loop(), name="ton-lease-notifications")


async def shutdown(_: Bot | None = None) -> None:
    global background_task, instance_file
    if background_task:
        background_task.cancel()
        try:
            await background_task
        except asyncio.CancelledError:
            pass
    await catalog_api.close()
    db.close()
    if instance_file:
        try:
            fcntl.flock(instance_file.fileno(), fcntl.LOCK_UN)
            instance_file.close()
        except OSError:
            pass


dp.startup.register(startup)
dp.shutdown.register(shutdown)


async def main() -> None:
    await dp.start_polling(
        bot,
        allowed_updates=dp.resolve_used_update_types(),
        close_bot_session=True,
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        logger.exception("Bot stopped")
        raise
