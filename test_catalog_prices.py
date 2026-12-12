"""Catalog prices use the provider's full quote for the minimum rental term."""
import asyncio
import importlib
import os
import tempfile
import time
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch


class CatalogPriceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        with patch.dict(os.environ, {
            "DATA_DIR": cls.temp.name, "BOT_TOKEN": "123456:offline_test_token",
            "ADMIN_ID": "1001", "PAYMENTS_ENABLED": "false", "STARS_SALES_ENABLED": "false",
            "CATALOG_API_TOKEN": "", "CATALOG_API_BASE_URL": "",
        }):
            cls.app = importlib.import_module("main")

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_card_uses_full_provider_quote_and_reuses_short_cache(self):
        item = {
            "nft_address": "nft-1", "nft_name": "Chill Flame #44035",
            "min_duration": 3 * 86400, "max_duration": 34 * 86400,
            "price_per_day": "10000000", "attributes": [],
        }
        transaction = {"validUntil": int(time.time()) + 300,
                       "messages": [{"address": "contract", "amount": "110000000"}]}
        settings = replace(self.app.SETTINGS, payments_enabled=True,
                           stars_per_ton="90.91", gas_reserve_nano=0)
        self.app.catalog_price_cache.clear()
        with (patch.object(self.app, "SETTINGS", settings),
              patch.object(self.app.db, "get_setting", return_value="20"),
              patch.object(self.app.catalog_api, "rent_quote",
                           new=AsyncMock(return_value=transaction)) as quote):
            price = asyncio.run(self.app.catalog_min_price(item))
            self.assertEqual(price, (3, 13, 132000000))
            self.assertIn("За 3 дн.: 13 Stars или 0.132 TON",
                          self.app.format_item(item, "gifts", price))
            self.assertEqual(asyncio.run(self.app.catalog_min_price(item)), price)
            quote.assert_awaited_once_with("nft-1", 3 * 86400, "10000000")
