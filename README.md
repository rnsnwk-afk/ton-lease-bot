<p align="center">
  <a id="top"></a>
  <picture>
    <source media="(max-width: 576px) and (prefers-color-scheme: light)" srcset="docs/readme/compact-light.svg">
    <source media="(max-width: 576px)" srcset="docs/readme/compact.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/readme/cover-light.svg">
    <img src="docs/readme/cover.svg" alt="TON Lease — Аренда в Telegram" width="100%">
  </picture>
</p>

<p align="center">
  <a href="#start"><img src="docs/readme/start-sky.svg" alt="Запуск" width="112"></a> &nbsp;
  <a href="https://github.com/rnsnwk-afk/ton-lease-bot/archive/refs/heads/main.zip"><img src="docs/readme/zip.svg" alt="Скачать ZIP" width="147"></a> &nbsp;
  <a href="https://rnsnwk-afk.github.io/ton-lease-bot/"><img src="docs/showcase/site.svg" alt="Обзор" width="115"></a>
</p>

<p align="center"><strong>Каталог аренды подарков, юзернеймов и номеров Telegram через внешний API</strong></p>

<p align="center">
  <a href="https://github.com/rnsnwk-afk/ton-lease-bot/actions/workflows/tests.yml"><img src="https://github.com/rnsnwk-afk/ton-lease-bot/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/aiogram-3.x-2CA5E0?logo=telegram&logoColor=white" alt="aiogram 3">
  <img src="https://img.shields.io/badge/aiohttp-2C5BB4?logo=aiohttp&logoColor=white" alt="aiohttp">
  <img src="https://img.shields.io/badge/TON-0098EA?logo=ton&logoColor=white" alt="TON">
  <img src="https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white" alt="SQLite">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-View_and_Reference-lightgrey" alt="View and Reference License"></a>
</p>

<p align="center">
  <a href="#stats">Статистика</a> · <a href="https://github.com/rnsnwk-afk/ton-lease-bot/discussions">Обсуждения</a> · <a href="https://github.com/rnsnwk-afk/ton-lease-bot/releases">Релизы</a>
</p>

<p align="center">
  <a href="https://rnsnwk-afk.github.io/ton-lease-bot/#flow"><picture><source media="(prefers-color-scheme: light)" srcset="docs/showcase/demo-light.svg"><img src="docs/showcase/demo.svg" alt="Каталог → Карточка → Срок аренды" width="100%"></picture></a>
</p>

## <a><img src="docs/readme/clock.svg" width="35" alt="" align="absmiddle"></a>О проекте

Telegram bot for browsing gifts, usernames and numbers listed for rent through an external catalog API. The first Termux version uses Telegram long polling and SQLite.

## <a><img src="docs/readme/wallet.svg" width="35" alt="" align="absmiddle"></a>Current checkout state

The bot requests the final rental amount from the API's unsigned transaction. The provider's support confirmed that `/pay` does not reserve the NFT and that each `messages[].amount` is the amount due for the requested operation. The bot sums those message amounts and shows the quote with the transaction's `validUntil` before it can issue a Stars invoice.

`PAYMENTS_ENABLED=false` by default, so the bot only shows quotes. When explicitly enabled and configured, a Stars payment authorizes a fresh `/pay` quote, the server wallet sends the returned messages, and the bot waits for the NFT to appear in `/v1/rent/my-rented/`. A mismatch beyond `PRICE_TOLERANCE` is refunded before any TON send. If send status is ambiguous or the rental does not appear, the bot marks the order `needs_review`, alerts the owner, and never retries the send automatically.

The configured markup is a reseller margin included in the customer price; it is not sent as a separate commission in the blockchain transaction. The Stars-to-TON rate and gas reserve are operator settings and must be configured before enabling payments. The bot derives the TON wallet from `TON_WALLET_MNEMONIC` and checks it against `TON_WALLET_ADDRESS`; it must be the same wallet used for the catalog API token. Never put a recovery phrase in chat or commit it to source control.

`/v1/rent/my-rented/` is account-wide, so the bot uses its own order records to show each Telegram user only rentals purchased through that account. The API's login-code and toggle-login-code endpoints are used only for a user's active rented number. Promocodes remain disabled.

## <a><img src="docs/readme/star.svg" width="35" alt="" align="absmiddle"></a>Features in this version

- /start menu with three live catalog categories.
- Inline buttons use a consistent set of Telegram custom emoji icons. Telegram requires the bot owner to have Premium for these icons; if Telegram rejects them, the bot retries with clean text-only buttons.
- A single editable catalog card with previous/next navigation, NFT links, native Telegram gift previews, and rental details.
- API pagination, documented sort orders, supported gift filters and title search over catalog pages.
- SQLite users, favorites, notification preferences, settings, promo drafts, admin audit and error history.
- Favorites can be reopened against the latest first page returned by the API.
- Rental quote flow with API-issued unsigned messages, duration selection, quote expiry and fresh quote before payment.
- Optional Telegram Stars invoice and TON wallet fulfillment. Both remain disabled unless `PAYMENTS_ENABLED=true` and all required wallet and price settings are supplied.
- Active rental history tied to the local Telegram order, with login-code retrieval for active numbers.
- A shared poll checks up to 100 listings per enabled category, creates deduplicated summaries, and skips old offers after a long outage. Its interval is configurable from 15 minutes to 24 hours.
- Admin statistics with period filters and CSV export, category toggles, user/order lookup, markup configuration, maintenance mode, manual news preview and confirmation, promo drafts, and local SQLite backups.
- Rotating logs, one-instance lock, SQLite schema versioning and an offline restore command.

SQLite stores quote, payment, send, refund and review states. A button click is never treated as payment; only Telegram's `successful_payment` update advances a Stars order.

<a id="start"></a>

## <a><img src="docs/readme/terminal.svg" width="35" alt="" align="absmiddle"></a>Install in Termux

    pkg update
    pkg install python
    python -m pip install --upgrade pip
    python -m pip install -r requirements.txt
    cp .env.example .env
    nano .env
    python main.py

Set BOT_TOKEN and the numeric ADMIN_ID. Add a catalog API token to enable the catalog. The API expects the raw Authorization token value without a Bearer prefix. API access may depend on the token's plan and permissions.

Keep the process running in Termux as long as the bot is needed. Android may stop background processes or suspend networking, so Termux is not a 24/7 hosting guarantee.

## <a><img src="docs/readme/gear.svg" width="35" alt="" align="absmiddle"></a>Configuration

- BOT_TOKEN: Telegram token from BotFather.
- ADMIN_ID: numeric Telegram ID of the owner.
- CATALOG_API_TOKEN: API token; leave empty to keep the catalog closed.
- CATALOG_API_BASE_URL: catalog service URL.
- NEWS_CHANNEL_ID: channel ID or username. Add the bot with permission to publish.
- DATA_DIR: SQLite database, rotating logs and backups. Defaults to ./data.
- DEFAULT_MARKUP_PERCENT: default 20; adjustable by /setmarkup. This is included in the Stars price as a reseller margin.
- PAYMENTS_ENABLED: `false` by default. Set `true` only after configuring and reviewing all payment settings.
- STARS_PER_TON: manual Stars-per-TON conversion rate, including the operator's Telegram payout costs.
- GAS_RESERVE_NANO: extra amount in nanoTON included in the customer price for wallet network fees.
- PRICE_TOLERANCE: maximum percentage increase allowed between the quote and the post-payment fresh quote; defaults to `0`.
- TON_WALLET_MNEMONIC and TON_WALLET_ADDRESS: credentials for the same wallet used to create the catalog API token.
- TON_WALLET_VERSION: `v4r2` or `v5r1`; must match that wallet.
- TON_NETWORK and TONCENTER_API_KEY: network access for sending the wallet transaction.

.env, the database, logs and backups are excluded from Git. Do not send wallet recovery phrases, private keys or API tokens to the bot.

## <a><img src="docs/readme/chat.svg" width="35" alt="" align="absmiddle"></a>User menu

- Gifts, Usernames, Numbers: API catalog.
- Search uses local name matching across pages; gift filters and sort values are limited to the catalog API schema.
- Favorites and notification preferences.
- Profile with locally recorded order and promo-use history.
- My rentals lists active orders purchased through this bot; active number rentals can request their login code.
- Support opens @cunemu.
- Gift previews use Telegram NFT links derived from collectible names. Cards show the provider daily rate; the final Stars price is shown after requesting an API quote.

## <a><img src="docs/readme/chat.svg" width="35" alt="" align="absmiddle"></a>Owner commands

- /admin, /help
- /stats [today|7d|30d|all] [csv] (custom range: `/stats YYYY-MM-DD YYYY-MM-DD [csv]`)
- /finances: received and refunded Stars, pending refunds, live balances, and recorded wallet receipts. Net profit is not inferred from the markup.
- /order ID, /user TELEGRAM_ID, /refund RENTAL_ORDER_ID
- /confirmrent ID: after manual payment review, restore a needs_review order only when the API confirms an active rental and its expiry.
- /setmarkup 20
- /categories
- /setinterval 15
- /maintenance (requires a confirmation button)
- /promo CODE DISCOUNT_PERCENT MAX_USES VALID_DAYS (saves a disabled draft; no publication)
- /promo_stats
- /setwelcome, /setbanner, /clearbanner
- /broadcast (preview and explicit publish confirmation)
- /backup
- /errors, /health
- /cancel

Admin access is checked by numeric Telegram ID in each command and publishing callback. Ordinary users do not see admin controls.

## <a><img src="docs/readme/folder.svg" width="35" alt="" align="absmiddle"></a>Backups and restore

/backup uses SQLite's online backup API and retains the latest ten copies under DATA_DIR/backups/. It excludes .env. To restore, first stop the bot and run:

    python backup.py --restore ./data/backups/ton_lease-YYYYMMDD-HHMMSS.sqlite3

The restore utility checks the SQLite database, makes a safety copy of the current database, then replaces the live database. Copy the generated .sqlite3 backup to another location manually if you want an off-device copy.

## <a><img src="docs/readme/wallet.svg" width="35" alt="" align="absmiddle"></a>Payment handling

Stars invoices use Telegram's `XTR` currency, and successful payment updates are stored with their Telegram charge IDs so the bot can refund before a TON send. The owner can use `/refund ID` for any recorded Stars payment, including active and completed rentals, and confirm the refund in the private chat. This operation does not require the catalog API and does not cancel on-chain rental or recover spent TON. Active rentals keep their expiry and access. Refund state is recorded separately and included in `/finances`; already-refunded and unpaid orders never initiate another refund. Automatic refunds retain their restricted eligibility.

Rental expiry reminders run once per minute, independently of the catalog digest interval. Users can disable expiry reminders and order status messages separately.

Use /setguide in the owner’s private chat to upload two separate photos showing the QR icon and Copy link. Both photos are published together after the second upload. /guide previews the saved pair; /cancel discards an unfinished upload.


## <a><img src="docs/readme/wallet.svg" width="35" alt="" align="absmiddle"></a>Renewals and payment recovery

Active rentals offer a renewal button. The selected duration is the new **total** rental duration, as required by the provider's `/extend/` endpoint. Renewal invoices have separate payment records; the original rental expiry changes only after the API confirms a later end time. Gift rentals include the NFT profile connection flow and gift-specific profile instructions. Duration shortcuts coexist with manual day entry.

Before accepting checkout, the bot checks the wallet balance and reserves capacity locally for accepted checkouts and paid orders. Fulfillment is serialized. The signed message hash is persisted before broadcast, and wallet receipt amounts and fees are stored when available. Uncertain sends block further fulfillment until reconciled or reviewed; automatic reconciliation reads wallet history and provider rental status without resending. Expiry reminders use the updated expiry after renewal.

`/finances` separates customer payments, refunds, quoted outgoing amounts and measured wallet receipts. Contract-internal costs, returned funds and the Stars withdrawal conversion are not yet reconciled, so the report does not claim net profit. The owner relayed provider support's clarification: newer contracts include a fixed 0.1 TON in the API amount, with 0.045 TON returned immediately. Most, but not all, NFTs use those contracts. The extra bot reserve is now zero; customer quotes use the full API amount plus markup, without assuming every contract returns 0.045 TON.

## <a><img src="docs/readme/terminal.svg" width="35" alt="" align="absmiddle"></a>Managed process on this installation

With dependencies installed in `.venv`, use:

    ./botctl.sh status
    ./botctl.sh restart
    ./botctl.sh stop
    ./botctl.sh start

The supervisor restarts a crashed bot with a bounded backoff and preserves the single-instance lock. Restart is deferred when a payment is being fulfilled. A stop waits for graceful shutdown and never forces a kill. Logs are under the configured data log directory.

For the current Ubuntu proot installation, a boot hook is prepared at `~/.termux/boot/start-ton-lease` in the **Termux host** home. It requires Termux:Boot to be installed and opened once. Actual reboot startup has not been verified. Android background restrictions still apply; the supervisor cannot recover if Android kills the entire Termux environment.

Validation uses temporary databases and mocked payments. Live read-only checks cover wallet balance and receipt decoding; paid renewal and gift profile assignment still need an end-to-end user operation.

TON preparation uses a shared keyless Toncenter request limiter across balance, receipt and signing clients. Only preparation is retried for HTTP 429/500/502/503/504 (up to three attempts, rechecking quote expiry). Broadcast is never retried by this path. Provider response codes are logged without URLs, tokens or signed messages. A confirmed pre-broadcast failure triggers the Stars refund flow.

Rental and renewal checkout uses Telegram Stars (XTR). The main menu has a separate Stars purchase flow paid directly to the configured TON wallet.


## <a><img src="docs/readme/wallet.svg" width="35" alt="" align="absmiddle"></a>Stars resale with direct TON payments

The main menu includes Stars sales. A customer selects a Telegram recipient and quantity from 50 to 1,000,000. The bot checks the recipient and live price through Marketapp, adds `STARS_SALES_MARKUP_PERCENT`, then creates a 15-minute payment request for the configured TON wallet. Each request uses an order-specific on-chain comment; the bot checks incoming TON transfers and waits for the quoted amount before delivery. The buyer pays the network fee for the incoming transfer. The operator wallet must also retain TON for the outgoing purchase and network fee.

Only a confirmed on-chain payment with the exact comment and at least the quoted amount triggers the Stars purchase. Incoming payment transaction hashes and amounts are stored. Partial payments remain under review so the customer can send the remainder with the same comment. Expired orders are checked for late transfers for 24 hours and manually via the order status button. Outgoing transaction hashes are stored before broadcast; uncertain sends never run twice automatically. Owner commands: `/starsorder ID` and `/starsfinances`.

## <a><img src="docs/readme/wallet.svg" width="35" alt="" align="absmiddle"></a>Rental checkout via Keeper

Rental and renewal quotes offer Stars and direct TON payment. TON checkout creates a 15-minute Keeper link with the configured wallet, exact amount, and a unique `TLRENT-...` comment. The bot checks confirmed incoming transfers for that comment and starts rental fulfillment only after an exact payment. Partial, excess, late, or unfulfillable TON payments require manual review; TON refunds are handled manually after verifying the payment and return address. Customers can reopen payment status from **My orders**. Existing Stars refunds continue through Telegram.

Configuration in `.env`:

    STARS_SALES_ENABLED=false
    STARS_SALES_MARKUP_PERCENT=20

Set `STARS_SALES_ENABLED=true` after confirming `CATALOG_API_TOKEN`, `TON_WALLET_MNEMONIC` and `TON_WALLET_ADDRESS` are configured. The wallet receives payments directly and must have TON available to fulfil orders; incoming TON is not automatically exchanged or swept. There is no automatic refund for an incoming blockchain transfer. A paid order that cannot be fulfilled requires owner support and a manual TON refund. The direct-wallet flow has not been tested with a paid customer order.

Telegram's terms require Stars for digital goods sold inside Telegram bots. Direct crypto payment for Stars may violate those terms even though it is technically possible; review platform requirements before enabling the sale.

### Лог аренд и статистика

После подтверждения новой аренды или продления администратор получает одно тихое сообщение с покупателем, объектом, сроком, оплатой и командой `/order ID`. Доставка идёт из сохранённой очереди в фоновом цикле (обычно в течение минуты); ошибки повторяются с увеличивающейся паузой. Старые аренды при обновлении не рассылаются. В редком случае сбоя между приёмом сообщения Telegram и сохранением результата возможен повтор.

`/stats today|7d|30d|all` показывает аудиторию, подтверждённые аренды и продления, покупателей, категории, поступления TON и Stars и возвраты Stars. Период отбирает заказы по дате создания; календарные даты — UTC. Повторные покупатели имеют более одной подтверждённой аренды/продления в выборке. TON включает полученные частичные платежи, поступления не являются прибылью. `csv` выгружает расширенный отчёт одним файлом.

---

<p align="center">
  <a href="https://t.me/cunemu"><img src="docs/readme/dm-sky.svg" alt="Написать в Telegram" width="222"></a>
</p>

<p align="center">
  <img src="docs/showcase/line.svg" alt="" width="100%">
</p>

<a id="stats"></a>

<details>
<summary><strong>Статистика проекта · языки, коммиты и календарь</strong></summary>

<p align="center">
  <a href="https://github.com/rnsnwk-afk/ton-lease-bot/stargazers"><img src="https://img.shields.io/github/stars/rnsnwk-afk/ton-lease-bot?style=flat&amp;label=%D0%B7%D0%B2%D1%91%D0%B7%D0%B4%D1%8B&amp;labelColor=202E3D&amp;color=68dbfa" alt="Звёзды GitHub"></a>
  <a href="https://github.com/rnsnwk-afk/ton-lease-bot/forks"><img src="https://img.shields.io/github/forks/rnsnwk-afk/ton-lease-bot?style=flat&amp;label=%D1%84%D0%BE%D1%80%D0%BA%D0%B8&amp;labelColor=202E3D&amp;color=68dbfa" alt="Форки GitHub"></a>
  <a href="https://github.com/rnsnwk-afk/ton-lease-bot/commits/main/"><img src="https://img.shields.io/github/last-commit/rnsnwk-afk/ton-lease-bot/main?style=flat&amp;label=%D0%BA%D0%BE%D0%BC%D0%BC%D0%B8%D1%82&amp;labelColor=202E3D&amp;color=68dbfa" alt="Последнее изменение в main"></a>
  <a href="https://github.com/rnsnwk-afk/ton-lease-bot/tree/main"><img src="https://img.shields.io/github/repo-size/rnsnwk-afk/ton-lease-bot?style=flat&amp;label=%D1%80%D0%B0%D0%B7%D0%BC%D0%B5%D1%80&amp;labelColor=202E3D&amp;color=68dbfa" alt="Размер репозитория"></a>
  <a href="https://github.com/rnsnwk-afk/ton-lease-bot/releases"><img src="https://img.shields.io/github/downloads/rnsnwk-afk/ton-lease-bot/total?style=flat&amp;label=%D0%B7%D0%B0%D0%B3%D1%80%D1%83%D0%B7%D0%BA%D0%B8&amp;labelColor=202E3D&amp;color=68dbfa" alt="Загрузки вложений релизов"></a>
  <a href="https://github.com/rnsnwk-afk/ton-lease-bot/actions"><img src="https://github.com/rnsnwk-afk/ton-lease-bot/actions/workflows/pages/pages-build-deployment/badge.svg" alt="Публикация сайта"></a>
</p>

<p align="center">
  <a href="https://rnsnwk-afk.github.io/ton-lease-bot/#stats"><picture><source media="(prefers-color-scheme: light)" srcset="docs/showcase/chart-light.svg"><img src="docs/showcase/chart.svg" alt="8 коммитов в main. Языки проекта — Python, Shell" width="100%"></picture></a>
</p>

<p align="center">
  <a href="https://rnsnwk-afk.github.io/ton-lease-bot/#stats"><picture><source media="(prefers-color-scheme: light)" srcset="docs/showcase/grid-light.svg"><img src="docs/showcase/grid.svg" alt="Календарь активности. Активных дней — 2, рекорд подряд — 1" width="100%"></picture></a>
</p>

<p align="center">
  <a href="https://rnsnwk-afk.github.io/ton-lease-bot/#stats"><picture><source media="(prefers-color-scheme: light)" srcset="docs/showcase/events-light.svg"><img src="docs/showcase/events.svg" alt="Коммиты за последние 30 дней — 8" width="100%"></picture></a>
</p>

<p align="center">
  <a href="https://github.com/rnsnwk-afk/ton-lease-bot/tree/main"><picture><source media="(prefers-color-scheme: light)" srcset="docs/showcase/terminal-light.svg"><img src="docs/showcase/terminal.svg" alt="Клонировать ton-lease-bot через Git" width="100%"></picture></a>
</p>

Данные на 19 декабря 2026 г. Учтены коммиты в [основной ветке](https://github.com/rnsnwk-afk/ton-lease-bot/commits/main/). Доли языков рассчитаны по объёму кода в GitHub Linguist.

<p align="center">
  <a href="https://rnsnwk-afk.github.io/ton-lease-bot/#stats">Статистика на сайте</a> · <a href="https://github.com/rnsnwk-afk/ton-lease-bot/activity">Активность</a> · <a href="https://github.com/rnsnwk-afk/ton-lease-bot/actions">Сборки</a> · <a href="https://github.com/rnsnwk-afk/ton-lease-bot/releases">Релизы</a>
</p>

</details>

<p align="center">
  <a href="https://rnsnwk-afk.github.io/rnsnwk-afk/"><picture><source media="(prefers-color-scheme: light)" srcset="docs/showcase/chase-light.svg"><img src="docs/showcase/chase.svg" alt="Все проекты severom" width="100%"></picture></a>
</p>

<p align="center">
  <a href="https://github.com/rnsnwk-afk/ton-lease-bot/discussions"><img src="docs/showcase/discuss.svg" alt="Обсудить" width="133"></a> &nbsp; <a href="https://github.com/rnsnwk-afk/ton-lease-bot/releases/tag/showcase-2026.12"><img src="docs/showcase/assets.svg" alt="Оформление" width="161"></a>
</p>

<p align="center">
  <a href="https://rnsnwk-afk.github.io/rnsnwk-afk/">Портфолио</a> · <a href="https://github.com/rnsnwk-afk/ton-lease-bot/releases">Релизы</a> · <a href="LICENSE">Лицензия</a> · <a href="docs/showcase/README.md">Об оформлении</a>
</p>

<p align="center">
  <a href="#top"><picture><source media="(prefers-color-scheme: light)" srcset="docs/showcase/footer-light.svg"><img src="docs/showcase/footer.svg" alt="Наверх" width="100%"></picture></a>
</p>
