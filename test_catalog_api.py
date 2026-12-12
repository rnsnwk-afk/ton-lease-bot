import asyncio
import json
import unittest
from pathlib import Path

from catalog_api import GIFT_FILTERS, SORTS, CatalogAPIClient, CatalogAPIError


class FakeCatalogAPI(CatalogAPIClient):
    def __init__(self):
        super().__init__("https://example.invalid", "test-token")
        self.request = None

    async def _get_json(self, path, params):
        self.request = (path, params)
        return {"items": [], "cursor": "next"}


class CatalogAPIContractTests(unittest.TestCase):
    def test_catalog_route_filters_sort_and_cursor(self):
        client = FakeCatalogAPI()
        items, cursor = asyncio.run(
            client.available(
                "gifts",
                cursor="page-token",
                sort_by="duration_desc",
                filters={
                    "model": "Model",
                    "backdrop": "Backdrop",
                    "not_supported": "ignored",
                },
                limit=500,
            )
        )
        self.assertEqual(items, [])
        self.assertEqual(cursor, "next")
        path, params = client.request
        self.assertEqual(path, "/v1/rent/gifts/")
        self.assertEqual(params["cursor"], "page-token")
        self.assertEqual(params["sort_by"], "duration_desc")
        self.assertEqual(params["limit"], 100)
        self.assertEqual(params["model"], "Model")
        self.assertEqual(params["backdrop"], "Backdrop")
        self.assertNotIn("not_supported", params)
        self.assertIn("model", GIFT_FILTERS)
        self.assertIn("duration_desc", SORTS)

    def test_invalid_category_is_rejected(self):
        client = FakeCatalogAPI()
        with self.assertRaises(CatalogAPIError):
            asyncio.run(client.available("unknown"))

    def test_local_openapi_confirms_read_only_safe_contract(self):
        spec = json.loads(Path("openapi.json").read_text(encoding="utf-8"))
        paths = spec["paths"]
        for category in ("gifts", "usernames", "numbers"):
            self.assertIn(f"/v1/rent/{category}/", paths)
            self.assertIn("get", paths[f"/v1/rent/{category}/"])
        pay = paths["/v1/rent/{nft_address}/pay/"]["post"]
        self.assertEqual(
            pay["responses"]["200"]["content"]["application/json"]["schema"]["$ref"],
            "#/components/schemas/SendTxSchema",
        )
        rent_body = spec["components"]["schemas"]["RentNFTBody"]
        self.assertEqual(
            set(rent_body["properties"]),
            {"duration", "price_per_day"},
        )
        transaction = spec["components"]["schemas"]["TonTransactionSchema"]
        self.assertEqual(set(transaction["required"]), {"validUntil", "messages"})
        item_fields = spec["components"]["schemas"]["RentItem"]["properties"]
        self.assertIn("discount_per_day", item_fields)
        self.assertNotIn("image_url", item_fields)
        self.assertNotIn("image", item_fields)
        my_rented_params = {parameter["name"] for parameter in paths["/v1/rent/my-rented/"]["get"]["parameters"]}
        self.assertEqual(my_rented_params, {"cursor", "limit"})


if __name__ == "__main__":
    unittest.main()
