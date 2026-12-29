"""Unit tests for AnixMods Panel Platform API v1 auto-key generation."""

import asyncio
import json
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import mini_app_api
import panel_api_client
from test_mini_app import FakeMongoDB, make_init_data
from test_polling_lifecycle import bot


def _fake_resp(status: int, payload: dict):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = payload
    return resp


class PanelAPIClientTests(unittest.TestCase):
    def setUp(self):
        panel_api_client.clear_caches()

    def test_generate_keys_never_sends_price_and_uses_bearer_auth(self):
        captured = {}

        def fake_request(method, url, headers=None, json=None, timeout=None):
            captured["method"] = method
            captured["url"] = url
            captured["headers"] = headers
            captured["json"] = json
            return _fake_resp(200, {"data": {"keys": ["ANIX-KEY-12345"]}})

        fake_sess = MagicMock()
        fake_sess.request.side_effect = fake_request
        with patch.object(panel_api_client, "_get_session", return_value=fake_sess):
            keys = panel_api_client.generate_keys(
                "https://anixmodspanel.lol/", "sp_sk_test_secret", "1738770227", 1
            )

        self.assertEqual(keys, ["ANIX-KEY-12345"])
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["url"], "https://anixmodspanel.lol/api/v1/generate")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer sp_sk_test_secret")
        self.assertEqual(captured["json"], {"product_id": 1738770227, "quantity": 1})
        self.assertNotIn("price", captured["json"])

    def test_error_mapping_and_https_requirement(self):
        with self.assertRaises(panel_api_client.PanelAPIError):
            panel_api_client.fetch_balance("http://insecure.local", "key12345678")

        fake_sess = MagicMock()
        fake_sess.request.return_value = _fake_resp(401, {})
        with patch.object(panel_api_client, "_get_session", return_value=fake_sess):
            with self.assertRaises(panel_api_client.PanelAuthError):
                panel_api_client.fetch_balance("https://anixmodspanel.lol", "badkey")

        fake_sess2 = MagicMock()
        fake_sess2.request.return_value = _fake_resp(402, {"error": {"code": "LOW_FUNDS", "message": "Insufficient balance"}})
        with patch.object(panel_api_client, "_get_session", return_value=fake_sess2):
            with self.assertRaises(panel_api_client.PanelInsufficientBalanceError):
                panel_api_client.generate_keys("https://anixmodspanel.lol", "sp_sk_ok", 1001, 1)

    def test_fetch_catalog_normalizes_items(self):
        payload = {
            "data": [
                {"product_id": 1738770227, "name": "ABCD MODAPK", "validity": "12 Hours", "price": "0.40", "in_stock": True, "category": "Non-Root"},
                {"id": 99, "title": "Old Panel", "duration_days": 7, "price": "2.00", "stock": 0},
            ]
        }
        fake_sess = MagicMock()
        fake_sess.request.return_value = _fake_resp(200, payload)
        with patch.object(panel_api_client, "_get_session", return_value=fake_sess):
            items = panel_api_client.fetch_catalog("https://anixmodspanel.lol", "sp_sk_ok", use_cache=True)
            cached_items = panel_api_client.fetch_catalog("https://anixmodspanel.lol", "sp_sk_ok", use_cache=True)
        self.assertEqual(len(items), 2)
        self.assertEqual(len(cached_items), 2)
        self.assertEqual(fake_sess.request.call_count, 1)  # served from TTL cache!
        self.assertEqual(items[0]["id"], "1738770227")
        self.assertEqual(items[0]["duration"], "12 Hours")
        self.assertEqual(items[0]["category"], "Non-Root")
        self.assertTrue(items[0]["in_stock"])
        self.assertEqual(items[1]["duration"], "7 Days")
        self.assertFalse(items[1]["in_stock"])

    def test_buy_prod_invalid_emoji_and_missing_plan_guards(self):
        # Non-numeric emoji_id must NOT emit an invalid <tg-emoji> tag
        text, kb = bot._build_product_card(
            {"id": 1, "name": "TEST PANEL", "type": "nonroot", "description": "Hello", "emoji_id": "BAD_ID", "emoji_fallback": "🔥"},
            [{"id": 10, "duration": "1 Day", "price": 4900}],
            {10: 2},
            "",
            "buy_cat_nonroot",
        )
        self.assertNotIn('emoji-id="BAD_ID"', text)
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "buy_plan_10")

        # _send_text_with_optional_effect falls back cleanly on BadRequest parse error
        calls = []

        async def _fake_send(**kw):
            calls.append(kw)
            if len(calls) == 1:
                from telegram.error import BadRequest
                raise BadRequest("Can't parse entities: unsupported tag")
            return types.SimpleNamespace(message_id=1)

        fake_bot = types.SimpleNamespace(send_message=_fake_send)
        res = asyncio.run(bot._send_text_with_optional_effect(
            fake_bot, 123, "<b>bad <tg-emoji emoji-id='1'>✨</tg-emoji> text</b>", kb
        ))
        self.assertEqual(res.message_id, 1)
        self.assertGreaterEqual(len(calls), 2)


class AutoKeyFulfillmentTests(unittest.TestCase):
    def test_bot_fulfill_uses_api_when_local_stock_empty(self):
        fake_db = types.SimpleNamespace(
            purchase_key_automated=AsyncMock(return_value=(False, "Out of stock.", {})),
            get_plan=AsyncMock(return_value={"id": 5, "api_enabled": True, "api_product_id": "1738770227"}),
            record_api_key_purchase=AsyncMock(return_value={
                "key": "AUTO-KEY-999", "expiry": "2026-12-29T12:00:00", "product": "ABCD", "duration": "12 Hours",
            }),
        )
        fake_cfg = {"base_url": "https://anixmodspanel.lol", "api_key": "sp_sk_live_test", "error": ""}
        with patch.object(bot, "db", fake_db), \
                patch.object(bot, "_panel_api_settings", new=AsyncMock(return_value=fake_cfg)), \
                patch.object(panel_api_client, "generate_keys", return_value=["AUTO-KEY-999"]) as gen:
            ok, msg, info = asyncio.run(bot._fulfill_plan_key(42, 5, amount_paise=9900))
        self.assertTrue(ok)
        self.assertEqual(info["key"], "AUTO-KEY-999")
        gen.assert_called_once_with("https://anixmodspanel.lol", "sp_sk_live_test", "1738770227", 1)
        fake_db.record_api_key_purchase.assert_awaited_once()

    def test_mini_app_claim_generates_api_key_when_local_empty(self):
        mongo = FakeMongoDB()
        mongo.plans.update_one(
            {"_id": 12},
            {"$set": {"api_enabled": True, "api_product_id": "1738770227"}},
        )
        # Ensure plan 12 has zero manual keys
        self.assertEqual(mongo.keys.count_documents({"plan_id": 12, "is_sold": 0}), 0)

        with patch.object(panel_api_client, "generate_keys", return_value=["MINI-AUTO-777"]):
            ok, msg, info = mini_app_api._claim_and_deliver_key_sync(
                mongo, 1001, 12, 50000,
                panel_api_settings_getter=lambda: {
                    "base_url": "https://anixmodspanel.lol",
                    "api_key": "sp_sk_live_test",
                    "error": "",
                },
            )
        self.assertTrue(ok)
        self.assertEqual(info["key"], "MINI-AUTO-777")
        self.assertEqual(mongo.keys.count_documents({"sold_to": 1001, "source": "panel_api"}), 1)

        # Product serializer marks plan 12 available via Auto Key
        items = mini_app_api._serialize_products_sync(mongo, category="ios")
        ios_prod = next(p for p in items if p["name"] == "iOS Pro")
        self.assertTrue(ios_prod["has_api_auto"])
        self.assertTrue(ios_prod["plans"][0]["api_auto"])
        self.assertTrue(ios_prod["plans"][0]["available"])

    def test_duration_expiry_parsing_handles_hours_months_and_lifetime(self):
        from datetime import datetime
        import importlib
        import os

        with patch.dict(os.environ, {"BOT_TOKEN": "1:t", "ADMIN_IDS": "1", "MONGO_URI": "mongodb://localhost"}):
            db_mod = importlib.import_module("database")

        for fn in (db_mod.DatabaseManager._calc_expiry_iso, mini_app_api._calc_expiry_iso):
            start_h, exp_h = fn("12 Hours")
            hrs = (datetime.fromisoformat(exp_h) - datetime.fromisoformat(start_h)).total_seconds() / 3600
            self.assertAlmostEqual(hrs, 12.0, places=1)

            start_m, exp_m = fn("1 Month")
            days_m = (datetime.fromisoformat(exp_m) - datetime.fromisoformat(start_m)).days
            self.assertEqual(days_m, 30)

            start_w, exp_w = fn("2 Weeks")
            days_w = (datetime.fromisoformat(exp_w) - datetime.fromisoformat(start_w)).days
            self.assertEqual(days_w, 14)

            start_l, exp_l = fn("Lifetime")
            days_l = (datetime.fromisoformat(exp_l) - datetime.fromisoformat(start_l)).days
            self.assertEqual(days_l, 3650)


if __name__ == "__main__":
    unittest.main()
