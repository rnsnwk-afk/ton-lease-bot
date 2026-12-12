"""Environment-based configuration for TON Lease."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _load_dotenv(path: Path = Path(".env")) -> None:
    """Load simple KEY=value lines without overriding the process environment."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if value[:1] in {"'", '"'} and value[-1:] == value[:1]:
            value = value[1:-1]
        os.environ.setdefault(key, value)


_load_dotenv()


@dataclass(frozen=True)
class Settings:
    bot_token: str
    admin_id: int
    catalog_api_token: str
    catalog_api_base_url: str
    channel_id: str
    data_dir: Path
    default_markup_percent: int
    payments_enabled: bool = False
    stars_per_ton: str = ""
    gas_reserve_nano: int = 0
    price_tolerance_percent: str = "0"
    ton_wallet_mnemonic: str = ""
    ton_wallet_address: str = ""
    ton_wallet_version: str = "v4r2"
    ton_network: str = "mainnet"
    toncenter_api_key: str = ""
    notification_interval_seconds: int = 900
    api_failure_threshold: int = 3
    backups_to_keep: int = 10
    stars_sales_enabled: bool = False
    stars_sales_markup_percent: int = 20

    @property
    def database_path(self) -> Path:
        return self.data_dir / "ton_lease.sqlite3"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"


def load_settings() -> Settings:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    admin_raw = os.getenv("ADMIN_ID", "").strip()
    if not bot_token:
        raise RuntimeError("BOT_TOKEN is required; copy .env.example to .env and configure it.")
    try:
        admin_id = int(admin_raw)
        if admin_id <= 0:
            raise ValueError
    except ValueError as exc:
        raise RuntimeError("ADMIN_ID must be the numeric Telegram ID of the owner.") from exc

    try:
        markup = int(os.getenv("DEFAULT_MARKUP_PERCENT", "20"))
    except ValueError as exc:
        raise RuntimeError("DEFAULT_MARKUP_PERCENT must be an integer.") from exc
    if not 0 <= markup <= 100:
        raise RuntimeError("DEFAULT_MARKUP_PERCENT must be between 0 and 100.")

    try:
        gas_reserve_nano = int(os.getenv("GAS_RESERVE_NANO", "0"))
    except ValueError as exc:
        raise RuntimeError("GAS_RESERVE_NANO must be a non-negative integer.") from exc
    if gas_reserve_nano < 0:
        raise RuntimeError("GAS_RESERVE_NANO must be a non-negative integer.")

    payments_raw = os.getenv("PAYMENTS_ENABLED", "false").strip().lower()
    if payments_raw not in {"0", "1", "false", "true", "no", "yes", "off", "on"}:
        raise RuntimeError("PAYMENTS_ENABLED must be true or false.")
    payments_enabled = payments_raw in {"1", "true", "yes", "on"}
    wallet_version = os.getenv("TON_WALLET_VERSION", "v4r2").strip().lower()
    if wallet_version not in {"v4r2", "v5r1"}:
        raise RuntimeError("TON_WALLET_VERSION must be v4r2 or v5r1.")
    ton_network = os.getenv("TON_NETWORK", "mainnet").strip().lower()
    if ton_network not in {"mainnet", "testnet"}:
        raise RuntimeError("TON_NETWORK must be mainnet or testnet.")
    stars_per_ton = os.getenv("STARS_PER_TON", "").strip()
    price_tolerance = os.getenv("PRICE_TOLERANCE", "0").strip()
    try:
        from decimal import Decimal

        tolerance_value = Decimal(price_tolerance)
        stars_rate_value = (
            Decimal(stars_per_ton) if payments_enabled and stars_per_ton else Decimal(0)
        )
    except Exception as exc:
        raise RuntimeError("STARS_PER_TON and PRICE_TOLERANCE must be decimal numbers.") from exc
    if not tolerance_value.is_finite() or not 0 <= tolerance_value <= 100:
        raise RuntimeError("PRICE_TOLERANCE must be between 0 and 100 percent.")
    if payments_enabled:
        missing = [
            name for name, value in (
                ("CATALOG_API_TOKEN", os.getenv("CATALOG_API_TOKEN", "").strip()),
                ("STARS_PER_TON", stars_per_ton),
                ("TON_WALLET_MNEMONIC", os.getenv("TON_WALLET_MNEMONIC", "").strip()),
                ("TON_WALLET_ADDRESS", os.getenv("TON_WALLET_ADDRESS", "").strip()),
            ) if not value
        ]
        if missing:
            raise RuntimeError("Payments are enabled but these settings are missing: " + ", ".join(missing))
        if not stars_rate_value.is_finite() or stars_rate_value <= 0:
            raise RuntimeError("STARS_PER_TON must be greater than zero when payments are enabled.")

    sales_raw = os.getenv("STARS_SALES_ENABLED", "false").strip().lower()
    if sales_raw not in {"0", "1", "false", "true", "no", "yes", "off", "on"}:
        raise RuntimeError("STARS_SALES_ENABLED must be true or false.")
    stars_sales_enabled = sales_raw in {"1", "true", "yes", "on"}
    try:
        sales_markup = int(os.getenv("STARS_SALES_MARKUP_PERCENT", "20"))
    except ValueError as exc:
        raise RuntimeError("Stars sales markup must be an integer.") from exc
    if not 0 <= sales_markup <= 100:
        raise RuntimeError("Stars sales markup must be between 0 and 100.")
    if stars_sales_enabled and not all((
        os.getenv("CATALOG_API_TOKEN", "").strip(),
        os.getenv("TON_WALLET_MNEMONIC", "").strip(),
        os.getenv("TON_WALLET_ADDRESS", "").strip(),
    )):
        raise RuntimeError("Stars sales need the catalog API and TON wallet configured.")

    data_dir = Path(os.getenv("DATA_DIR", "./data")).expanduser().resolve()
    catalog_api_token = os.getenv("CATALOG_API_TOKEN", "").strip()
    catalog_api_base_url = os.getenv("CATALOG_API_BASE_URL", "").strip().rstrip("/")
    if catalog_api_token and not catalog_api_base_url:
        raise RuntimeError("Set CATALOG_API_BASE_URL when CATALOG_API_TOKEN is configured.")
    if catalog_api_token and not catalog_api_base_url.startswith("https://"):
        raise RuntimeError("CATALOG_API_BASE_URL must use HTTPS when an API token is configured.")
    return Settings(
        bot_token=bot_token,
        admin_id=admin_id,
        catalog_api_token=catalog_api_token,
        catalog_api_base_url=catalog_api_base_url,
        channel_id=os.getenv("NEWS_CHANNEL_ID", "").strip(),
        data_dir=data_dir,
        default_markup_percent=markup,
        payments_enabled=payments_enabled,
        stars_per_ton=stars_per_ton,
        gas_reserve_nano=gas_reserve_nano,
        price_tolerance_percent=price_tolerance,
        ton_wallet_mnemonic=os.getenv("TON_WALLET_MNEMONIC", "").strip(),
        ton_wallet_address=os.getenv("TON_WALLET_ADDRESS", "").strip(),
        ton_wallet_version=wallet_version,
        ton_network=ton_network,
        toncenter_api_key=os.getenv("TONCENTER_API_KEY", "").strip(),
        stars_sales_enabled=stars_sales_enabled,
        stars_sales_markup_percent=sales_markup,
    )
