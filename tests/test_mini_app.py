"""Unit tests for the Hack Store Telegram Mini App backend & bot wiring."""

import hashlib
import hmac
import json
import os
import time
import types
import unittest
from http.client import HTTPConnection
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

import mini_app_api
from test_polling_lifecycle import bot


def make_init_data(bot_token: str, user: dict, *, auth_date: int | None = None, tamper: bool = False) -> str:
    payload = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps(user, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={payload[k]}" for k in sorted(payload.keys()))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret, check.encode("utf-8"), hashlib.sha256).hexdigest()
    if tamper:
        sig = ("0" if sig[0] != "0" else "1") + sig[1:]
    payload["hash"] = sig
    return urlencode(payload)


class FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, field, direction=1):
        self._docs.sort(key=lambda d: (d.get(field) is None, d.get(field) or ""), reverse=(direction < 0))
        return self

    def skip(self, n):
        self._docs = self._docs[n:]
        return self

    def limit(self, n):
        self._docs = self._docs[:n]
        return self

    def __iter__(self):
        return iter(self._docs)


def _match_query(doc, query):
    for k, v in (query or {}).items():
        if k == "$or":
            if not any(_match_query(doc, sub) for sub in v):
                return False
            continue
        actual = doc.get(k)
        if isinstance(v, dict):
            if "$in" in v and actual not in v["$in"]:
                return False
            if "$ne" in v and actual == v["$ne"]:
                return False
            if "$gt" in v and not ((actual or 0) > v["$gt"]):
                return False
            if "$gte" in v and not ((actual or 0) >= v["$gte"]):
                return False
            if "$lt" in v and not ((actual or 0) < v["$lt"]):
                return False
        else:
            if actual != v:
                return False
    return True


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = [dict(d) for d in (docs or [])]

    def find_one(self, query=None, projection=None):
        for d in self.docs:
            if _match_query(d, query):
                return dict(d)
        return None

    def find(self, query=None, projection=None):
        return FakeCursor([dict(d) for d in self.docs if _match_query(d, query)])

    def count_documents(self, query=None):
        return sum(1 for d in self.docs if _match_query(d, query))

    def insert_one(self, doc):
        if any(d.get("_id") == doc.get("_id") for d in self.docs if doc.get("_id") is not None):
            from pymongo.errors import DuplicateKeyError
            raise DuplicateKeyError("dup")
        self.docs.append(dict(doc))

    def delete_one(self, query):
        for i, d in enumerate(self.docs):
            if _match_query(d, query):
                self.docs.pop(i)
                return types.SimpleNamespace(deleted_count=1)
        return types.SimpleNamespace(deleted_count=0)

    def _apply(self, doc, update):
        for k, v in update.get("$set", {}).items():
            doc[k] = v
        for k, v in update.get("$inc", {}).items():
            doc[k] = (doc.get(k) or 0) + v

    def update_one(self, query, update, upsert=False):
        for d in self.docs:
            if _match_query(d, query):
                self._apply(d, update)
                return types.SimpleNamespace(matched_count=1, modified_count=1)
        if upsert:
            new_doc = dict(query)
            new_doc.update(update.get("$setOnInsert", {}))
            self._apply(new_doc, update)
            self.docs.append(new_doc)
            return types.SimpleNamespace(matched_count=0, modified_count=1, upserted_id=new_doc.get("_id"))
        return types.SimpleNamespace(matched_count=0, modified_count=0)

    def find_one_and_update(self, query, update, upsert=False, return_document=None):
        for d in self.docs:
            if _match_query(d, query):
                self._apply(d, update)
                return dict(d)
        if upsert:
            new_doc = dict(query)
            new_doc.update(update.get("$setOnInsert", {}))
            self._apply(new_doc, update)
            self.docs.append(new_doc)
            return dict(new_doc)
        return None

    def aggregate(self, pipeline):
        docs = [d for d in self.docs]
        for stage in pipeline:
            if "$match" in stage:
                docs = [d for d in docs if _match_query(d, stage["$match"])]
            elif "$group" in stage:
                grp = stage["$group"]
                field = grp["_id"].lstrip("$")
                buckets = {}
                for d in docs:
                    key = d.get(field)
                    buckets[key] = buckets.get(key, 0) + 1
                docs = [{"_id": k, "count": v} for k, v in buckets.items()]
        return docs


class FakeMongoDB:
    def __init__(self):
        self.settings = FakeCollection([
            {"_id": "global_brand_name", "value": "Test Hack Store"},
            {"_id": "maintenance_mode", "value": "0"},
            {"_id": "payment_gateway", "value": "fam"},
            {"_id": "support_user", "value": "@TestSupport"},
        ])
        self.users = FakeCollection([
            {"_id": 1001, "user_id": 1001, "first_name": "Ravi", "username": "ravi", "balance": 50000, "total_spent": 12000, "is_banned": 0},
            {"_id": 1002, "user_id": 1002, "first_name": "Amit", "username": "amit", "balance": 0, "total_spent": 35000, "is_banned": 0},
            {"_id": 1003, "user_id": 1003, "first_name": "Banned", "username": "bad", "balance": 10000, "total_spent": 0, "is_banned": 1},
        ])
        self.products = FakeCollection([
            {"_id": 1, "name": "Root Panel", "type": "root", "description": "<b>Fast</b> <script>alert(1)</script> root", "is_active": 1, "download_link": "https://t.me/apk_root"},
            {"_id": 2, "name": "iOS Pro", "type": "ios", "description": "<tg-emoji emoji-id='1'>🍎</tg-emoji> Safe iOS", "is_active": 1},
            {"_id": 3, "name": "Hidden Panel", "type": "pc", "description": "hidden", "is_active": 0},
        ])
        self.plans = FakeCollection([
            {"_id": 11, "product_id": 1, "duration": "7 Days", "price": 15000},
            {"_id": 12, "product_id": 2, "duration": "30 Days", "price": 50000},
        ])
        self.keys = FakeCollection([
            {"_id": 101, "plan_id": 11, "key_value": "KEY-ROOT-AAA", "is_sold": 0},
            {"_id": 102, "plan_id": 11, "key_value": "KEY-ROOT-BBB", "is_sold": 0},
        ])
        self.purchases = FakeCollection([])
        self.fund_requests = FakeCollection([])
        self.promo_codes = FakeCollection([
            {"_id": "WELCOME50", "reward_paise": 5000, "max_uses": 10, "current_uses": 0},
        ])
        self.redeemed_promos = FakeCollection([])
        self.tickets = FakeCollection([])
        self.counters = FakeCollection([
            {"_id": "purchases", "seq": 0},
            {"_id": "tickets", "seq": 0},
            {"_id": "fund_requests", "seq": 0},
        ])


class MiniAppVerificationTests(unittest.TestCase):
    def test_verify_init_data_valid_tampered_and_expired(self):
        token = "123456:ABCDEF_TEST_TOKEN"
        user = {"id": 1001, "first_name": "Ravi", "username": "ravi"}

        valid = make_init_data(token, user)
        parsed = mini_app_api.verify_telegram_init_data(valid, token)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["id"], 1001)
        self.assertEqual(parsed["username"], "ravi")

        tampered = make_init_data(token, user, tamper=True)
        self.assertIsNone(mini_app_api.verify_telegram_init_data(tampered, token))

        expired = make_init_data(token, user, auth_date=int(time.time()) - 90000)
        self.assertIsNone(mini_app_api.verify_telegram_init_data(expired, token))

        self.assertIsNone(mini_app_api.verify_telegram_init_data("", token))

    def test_description_sanitizer_strips_scripts_and_keeps_safe_tags(self):
        raw = '<b>Safe</b> <script>alert(1)</script><tg-emoji emoji-id="6086954744268460848">🔥</tg-emoji><i>Note</i>'
        out = mini_app_api.sanitize_description_html(raw)
        self.assertIn("<b>Safe</b>", out)
        self.assertIn("<i>Note</i>", out)
        self.assertIn('class="tg-ce tg-ce-loading"', out)
        self.assertIn('data-emoji-id="6086954744268460848"', out)
        self.assertIn('data-fallback="🔥"', out)
        # Ensure normal Unicode emoji is NOT placed inside the span body before loading
        self.assertIn('aria-hidden="true"></span>', out)
        self.assertNotIn("<script", out.lower())
        self.assertNotIn("<tg-emoji", out.lower())

        # Invalid short emoji ID falls back to plain Unicode emoji safely
        short = mini_app_api.sanitize_description_html('<tg-emoji emoji-id="9">🔥</tg-emoji>')
        self.assertEqual(short, "🔥")

        # Divider emoji wall collapses to clean hairline <hr>, blockquote styled, spoiler & safe link kept
        div_line = '<tg-emoji emoji-id="5370897861103854382">〰️</tg-emoji>' * 10
        rich = (
            f'<blockquote expandable><b>DRIP CLIENT</b></blockquote>\n\n'
            f'{div_line}\n\n'
            f'Visit <a href="https://example.com/apk">Download</a> · '
            f'<tg-spoiler>Secret</tg-spoiler> · '
            f'<a href="javascript:alert(1)">Bad</a>'
        )
        formatted = mini_app_api.sanitize_description_html(rich)
        self.assertIn('<blockquote class="desc-quote"><b>DRIP CLIENT</b></blockquote>', formatted)
        self.assertIn('<hr class="desc-rule">', formatted)
        self.assertNotIn("5370897861103854382", formatted)
        self.assertIn('href="https://example.com/apk"', formatted)
        self.assertIn('class="desc-spoiler"', formatted)
        self.assertNotIn("javascript:", formatted.lower())
        preview = mini_app_api._make_short_preview(rich, "Drip Client")
        self.assertNotIn("〰", preview)

    def test_webapp_url_and_menu_button_wiring(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bot._webapp_url(), "")
            kb = bot.main_menu_kb().inline_keyboard
            self.assertEqual(len(kb), 5)

        with patch.dict(os.environ, {"WEBAPP_URL": "https://example.onrender.com"}, clear=True):
            self.assertEqual(bot._webapp_url(), "https://example.onrender.com/app")
            kb = bot.main_menu_kb().inline_keyboard
            self.assertEqual(len(kb), 6)
            self.assertEqual(kb[0][0].text, "Shop Now")
            self.assertEqual(kb[5][0].text, "Open Mini App")
            self.assertEqual(kb[5][0].web_app.url, "https://example.onrender.com/app")

        with patch.dict(os.environ, {"WEBAPP_URL": "http://insecure.local"}, clear=True):
            self.assertEqual(bot._webapp_url(), "")


class MiniAppHttpTests(unittest.TestCase):
    def setUp(self):
        mini_app_api.invalidate_store_caches()
        self.mongo = FakeMongoDB()
        self.token = bot.BOT_TOKEN
        self.fake_db = types.SimpleNamespace(db=self.mongo)

    def _req(self, method, path, body=None, init_data=None, use_tma_auth=False):
        with patch.object(bot, "db", self.fake_db):
            with bot.HealthServer(0) as server:
                conn = HTTPConnection("127.0.0.1", server.server.server_port, timeout=5)
                try:
                    headers = {}
                    raw = None
                    if init_data:
                        if use_tma_auth:
                            headers["Authorization"] = f"tma {init_data}"
                        else:
                            headers["X-Telegram-Init-Data"] = init_data
                    if body is not None:
                        raw = json.dumps(body).encode("utf-8")
                        headers["Content-Type"] = "application/json"
                    conn.request(method, path, body=raw, headers=headers)
                    resp = conn.getresponse()
                    data = resp.read()
                    return resp.status, resp.getheader("Content-Type", ""), data
                finally:
                    conn.close()

    def test_health_static_and_traversal_guard(self):
        bot.RUNTIME_STATE["polling"] = "active"
        code, ct, body = self._req("GET", "/healthz")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["status"], "ok")

        code, ct, body = self._req("GET", "/app")
        self.assertEqual(code, 200)
        self.assertIn("text/html", ct)
        self.assertIn(b"telegram-web-app.js", body)
        self.assertNotIn(b"request_otp", body.lower())

        code, ct, body = self._req("GET", "/static/script.js")
        self.assertEqual(code, 200)
        self.assertIn("javascript", ct)

        code, _, _ = self._req("GET", "/static/../config.py")
        self.assertIn(code, (403, 404))

        code, _, _ = self._req("GET", "/unknown-route-xyz")
        self.assertEqual(code, 404)

    def test_public_endpoints_and_category_isolation(self):
        code, _, body = self._req("GET", "/api/bootstrap")
        self.assertEqual(code, 200)
        boot = json.loads(body)
        self.assertEqual(boot["brand_name"], "Test Hack Store")
        self.assertEqual(boot["stats"]["products"], 2)
        self.assertEqual(boot["stats"]["available_keys"], 2)
        self.assertEqual(boot["mini_app_url"], "https://t.me/IRFAN_PANEL_STORE_BOT/app")

        code, _, body = self._req("GET", "/api/products?category=root")
        self.assertEqual(code, 200)
        items = json.loads(body)["items"]
        self.assertEqual([i["name"] for i in items], ["Root Panel"])
        self.assertEqual(items[0]["total_stock"], 2)
        self.assertNotIn("<script", items[0]["description_html"].lower())

        code, _, body = self._req("GET", "/api/products?category=ios")
        items = json.loads(body)["items"]
        self.assertEqual([i["name"] for i in items], ["iOS Pro"])

        code, _, body = self._req("GET", "/api/leaderboard")
        leaders = json.loads(body)["items"]
        self.assertEqual(leaders[0]["first_name"], "Amit")

    def test_protected_routes_require_valid_auth_and_wallet_buy_is_atomic(self):
        code, _, _ = self._req("GET", "/api/me")
        self.assertEqual(code, 401)

        banned_auth = make_init_data(self.token, {"id": 1003, "first_name": "Bad"})
        code, _, _ = self._req("GET", "/api/me", init_data=banned_auth)
        self.assertEqual(code, 403)

        ravi_auth = make_init_data(self.token, {"id": 1001, "first_name": "Ravi", "username": "ravi"})
        code, _, body = self._req("GET", "/api/me", init_data=ravi_auth)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["balance_paise"], 50000)

        code, _, body = self._req("GET", "/api/me", init_data=ravi_auth, use_tma_auth=True)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["user_id"], 1001)

        code, _, body = self._req("POST", "/api/purchase/wallet", body={"plan_id": 11}, init_data=ravi_auth)
        self.assertEqual(code, 200)
        res = json.loads(body)
        self.assertTrue(res["ok"])
        self.assertTrue(res["key"].startswith("KEY-ROOT-"))
        self.assertEqual(res["balance_paise"], 35000)

        code, _, body = self._req("GET", "/api/me/keys", init_data=ravi_auth)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["total"], 1)

        code, _, body = self._req("POST", "/api/promo/redeem", body={"code": "WELCOME50"}, init_data=ravi_auth)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["balance_paise"], 40000)

        code, _, _ = self._req("POST", "/api/promo/redeem", body={"code": "WELCOME50"}, init_data=ravi_auth)
        self.assertEqual(code, 400)

        with patch.object(mini_app_api, "_notify_admins_ticket_sync") as mock_alert:
            code, _, body = self._req("POST", "/api/ticket", body={"message": "Need help with setup"}, init_data=ravi_auth)
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["ticket_id"], 1)
            # Give daemon thread a tiny moment to invoke alert helper
            time.sleep(0.05)
            mock_alert.assert_called_once()

    def test_payment_verify_razorpay_mock_prevents_replay(self):
        ravi_auth = make_init_data(self.token, {"id": 1001, "first_name": "Ravi"})
        self.mongo.settings.update_one({"_id": "payment_gateway"}, {"$set": {"value": "razorpay"}})
        self.mongo.fund_requests.insert_one({
            "_id": 1,
            "user_id": 1001,
            "order_id": "qr_TEST123",
            "plan_id": None,
            "order_type": "FUND",
            "payment_gateway": "razorpay",
            "amount_requested": 10000,
            "status": "PENDING",
        })
        fake_settings = {
            "payment_gateway": "razorpay",
            "razorpay_key_id": "rzp_test_1",
            "razorpay_key_secret": "secret",
            "razorpay_credentials_error": "",
            "payee_name": "Test Store",
        }
        fake_rzp = MagicMock()
        fake_rzp.verify_qr_payment.return_value = {
            "verified": True,
            "status": "verified",
            "utr": "UTR999888777",
            "transaction_id": "pay_TEST1",
            "sender_name": "Ravi",
            "payment_time_ist": "28 Dec 2026, 11:00 AM IST",
        }
        with patch.object(bot, "_payment_settings_sync_for_api", return_value=fake_settings), \
                patch.object(bot, "razorpay_checkout", fake_rzp):
            code, _, body = self._req("POST", "/api/payment/verify", body={"order_id": "qr_TEST123"}, init_data=ravi_auth)
            self.assertEqual(code, 200)
            self.assertTrue(json.loads(body)["verified"])
            self.assertEqual(json.loads(body)["balance_paise"], 60000)

            # Second call is idempotent and does NOT double-credit.
            code, _, body = self._req("POST", "/api/payment/verify", body={"order_id": "qr_TEST123"}, init_data=ravi_auth)
            self.assertEqual(code, 200)
            self.assertEqual(self.mongo.users.find_one({"_id": 1001})["balance"], 60000)

    def test_custom_emoji_proxy_allowlist_and_manifest(self):
        mini_app_api.clear_emoji_caches()
        prime_eid = "6099988877766655544"
        self.mongo.products.insert_one({
            "_id": 9,
            "name": "Prime Hook",
            "type": "nonroot",
            "description": '<tg-emoji emoji-id="6086954744268460848">🔥</tg-emoji> Best hook',
            "is_active": 1,
            "emoji_id": prime_eid,
            "emoji_fallback": "🪝",
        })

        # Bootstrap exposes bot.EMOJIS map
        code, _, body = self._req("GET", "/api/bootstrap")
        self.assertEqual(code, 200)
        ce_map = json.loads(body)["custom_emojis"]
        self.assertIn("fire", ce_map)
        self.assertEqual(ce_map["fire"]["id"], bot.EMOJIS["fire"][1])

        # Products expose Prime Hook's exact emoji_id and inline tg-ce span
        code, _, body = self._req("GET", "/api/products?category=nonroot")
        self.assertEqual(code, 200)
        items = json.loads(body)["items"]
        prime = next(p for p in items if p["name"] == "Prime Hook")
        self.assertEqual(prime["emoji_id"], prime_eid)
        self.assertIn('data-emoji-id="6086954744268460848"', prime["description_html"])

        # Invalid & unregistered emoji IDs rejected
        code, _, _ = self._req("GET", "/api/custom-emoji/not-a-number")
        self.assertEqual(code, 400)
        code, _, _ = self._req("GET", "/api/custom-emoji/9999999999999999999")
        self.assertEqual(code, 404)

        # Allowlisted emoji fetched cleanly via mock fetcher (no live Telegram call)
        fake_json = b'{"v":"5.5.7","layers":[]}'
        def fake_fetcher(ids):
            return {prime_eid: ("tgs", fake_json, "application/json; charset=utf-8")}

        orig_handle = mini_app_api.handle_http_request
        def wrapped_handle(handler, **kwargs):
            kwargs["custom_emoji_fetcher"] = fake_fetcher
            return orig_handle(handler, **kwargs)

        with patch.object(mini_app_api, "handle_http_request", side_effect=wrapped_handle):
            code, ct, body = self._req("GET", f"/api/custom-emoji/{prime_eid}")
            self.assertEqual(code, 200)
            self.assertIn("application/json", ct)
            self.assertEqual(body, fake_json)

            code, _, mbody = self._req(
                "POST",
                "/api/custom-emojis/manifest",
                body={"ids": [prime_eid, "9999999999999999999"]},
            )
            self.assertEqual(code, 200)
            manifest = json.loads(mbody)["items"]
            self.assertIn(prime_eid, manifest)
            self.assertEqual(manifest[prime_eid]["format"], "tgs")
            self.assertNotIn("9999999999999999999", manifest)

    def test_setup_video_kb_includes_guide_channel_editors(self):
        kb = bot._setup_video_kb(True, True).inline_keyboard
        callbacks = [btn.callback_data for row in kb for btn in row if btn.callback_data]
        self.assertIn("adm_edit_howto_vid", callbacks)
        self.assertIn("adm_set_dl_link", callbacks)
        self.assertIn("adm_edit_howto_text", callbacks)

    def test_admin_ticket_screen_and_pin_helpers(self):
        import asyncio
        from unittest.mock import AsyncMock

        fake_db = types.SimpleNamespace(
            get_open_tickets=AsyncMock(return_value=[
                {"id": 10, "user_id": 1001, "message": "Key issue", "source": "mini_app", "created_at": "2026-12-28T11:00:00"},
                {"id": 11, "user_id": 1002, "message": "Payment help", "source": "bot", "created_at": "2026-12-28T11:05:00"},
            ]),
            get_user=AsyncMock(return_value={"user_id": 1001, "first_name": "Ravi", "username": "ravi_dev"}),
        )
        upd = types.SimpleNamespace(callback_query=types.SimpleNamespace(message=types.SimpleNamespace(chat_id=1)))
        ctx = types.SimpleNamespace(bot=types.SimpleNamespace(pin_chat_message=AsyncMock()))
        with patch.object(bot, "db", fake_db), patch.object(bot, "safe_edit_text", new_callable=AsyncMock) as edit:
            asyncio.run(bot._render_admin_ticket_screen(upd, ctx, page=0))
        text = edit.await_args.args[2]
        markup = edit.await_args.args[3]
        self.assertIn("Ravi", text)
        self.assertIn("@ravi_dev", text)
        self.assertIn("1001", text)
        self.assertIn("Mini App", text)
        self.assertIn("(1/2)", text)
        cbs = [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]
        self.assertIn("adm_tkt_10", cbs)
        self.assertIn("adm_tkts_1", cbs)
        # Copy ID button must stay plain (no custom emoji icon)
        copy_btns = [b for row in markup.inline_keyboard for b in row if getattr(b, "copy_text", None)]
        self.assertEqual(len(copy_btns), 1)
        self.assertIsNone(copy_btns[0].icon_custom_emoji_id)

        ok = asyncio.run(bot._pin_message_safe(ctx.bot, 1001, 555))
        self.assertTrue(ok)
        ctx.bot.pin_chat_message.assert_awaited_once_with(chat_id=1001, message_id=555, disable_notification=True)

    def test_telegram_file_id_media_exposed_as_proxy_urls(self):
        self.mongo.settings.update_one(
            {"_id": "setup_video_url"}, {"$set": {"value": "BAACAgUAAxkBAA_SETUP_FID"}}, upsert=True
        )
        self.mongo.settings.update_one(
            {"_id": "setup_video_type"}, {"$set": {"value": "video"}}, upsert=True
        )
        self.mongo.products.insert_one({
            "_id": 25,
            "name": "Video Panel",
            "type": "root",
            "description": "Demo ready",
            "is_active": 1,
            "media_url": "AgACAgUAAxkBAA_IMG_FID",
            "media_type": "photo",
            "demo_url": "BAACAgUAAxkBAA_DEMO_FID",
            "demo_type": "video",
        })
        code, _, body = self._req("GET", "/api/bootstrap")
        self.assertEqual(code, 200)
        boot = json.loads(body)
        self.assertEqual(boot["setup_video_url"], "/api/tg-media/setting/setup_video")
        self.assertEqual(boot["setup_video_type"], "video")

        code, _, body = self._req("GET", "/api/products?category=root")
        self.assertEqual(code, 200)
        items = json.loads(body)["items"]
        vp = next(p for p in items if p["name"] == "Video Panel")
        self.assertEqual(vp["media_url"], "/api/tg-media/product/25/media")
        self.assertEqual(vp["demo_url"], "/api/tg-media/product/25/demo")
        self.assertTrue(vp["demo_is_proxy"])

        # Confirm streaming route returns 404 safely when product missing
        code, _, _ = self._req("GET", "/api/tg-media/product/999/demo")
        self.assertEqual(code, 404)

    def test_bandwidth_saver_gzip_etag_and_video_proxy_guard(self):
        import gzip as _gzip

        def _req_full(method, path, extra_headers=None):
            with patch.object(bot, "db", self.fake_db):
                with bot.HealthServer(0) as server:
                    conn = HTTPConnection("127.0.0.1", server.server.server_port, timeout=5)
                    try:
                        conn.request(method, path, headers=extra_headers or {})
                        resp = conn.getresponse()
                        data = resp.read()
                        return resp.status, dict(resp.getheaders()), data
                    finally:
                        conn.close()

        # 1. Static JS served gzipped with immutable cache + ETag + 304 Not Modified
        code, hdrs, body = _req_full("GET", "/static/script.js", {"Accept-Encoding": "gzip"})
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("Content-Encoding"), "gzip")
        self.assertIn("immutable", hdrs.get("Cache-Control", ""))
        etag = hdrs.get("ETag")
        self.assertTrue(etag)
        decompressed = _gzip.decompress(body).decode("utf-8")
        self.assertNotIn('preload="auto"', decompressed)
        self.assertNotIn("preloadCustomEmojis(preloadIds)", decompressed)

        code304, _, body304 = _req_full("GET", "/static/script.js", {"If-None-Match": etag})
        self.assertEqual(code304, 304)
        self.assertEqual(body304, b"")

        # 2. Custom emoji .tgs JSON served gzipped with 30-day immutable cache + 304
        mini_app_api.clear_emoji_caches()
        eid = bot.EMOJIS["fire"][1]
        big_json = (b'{"v":"5.5.7","layers":[' + b'{"ty":1,"nm":"layer"},' * 30 + b'{}]}')

        orig_handle = mini_app_api.handle_http_request
        def wrapped_handle(handler, **kwargs):
            kwargs["custom_emoji_fetcher"] = lambda ids: {eid: ("tgs", big_json, "application/json; charset=utf-8")}
            return orig_handle(handler, **kwargs)

        with patch.object(mini_app_api, "handle_http_request", side_effect=wrapped_handle):
            code, hdrs, body = _req_full("GET", f"/api/custom-emoji/{eid}", {"Accept-Encoding": "gzip"})
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("Content-Encoding"), "gzip")
            self.assertLess(len(body), len(big_json))
            self.assertIn("max-age=2592000", hdrs.get("Cache-Control", ""))
            self.assertEqual(_gzip.decompress(body), big_json)
            code_e304, _, _ = _req_full("GET", f"/api/custom-emoji/{eid}", {"If-None-Match": hdrs["ETag"]})
            self.assertEqual(code_e304, 304)

        # 3. Video proxy guard blocks unbounded video streaming with 413 VIDEO_TOO_LARGE
        self.mongo.products.insert_one({
            "_id": 44,
            "name": "Big Video Panel",
            "type": "root",
            "description": "demo",
            "is_active": 1,
            "demo_url": "BAACAgUAAxkBAA_BIG_VID",
            "demo_type": "video",
        })
        with patch.object(mini_app_api, "ALLOW_RENDER_VIDEO_PROXY", False):
            code, _, body = _req_full("GET", "/api/tg-media/product/44/demo")
            self.assertEqual(code, 413)
            self.assertEqual(json.loads(body)["code"], "VIDEO_TOO_LARGE")

        # 4. Daily egress circuit breaker returns 429 before Free 5GB/mo can ever be exceeded
        mini_app_api._reset_egress_guard_for_tests()
        with patch.object(mini_app_api, "MAX_DAILY_PROXY_EGRESS_BYTES", 10):
            mini_app_api._record_proxy_egress(20)
            code, _, body = _req_full("GET", "/api/tg-media/product/44/demo")
            self.assertEqual(code, 429)
            self.assertEqual(json.loads(body)["code"], "EGRESS_GUARD")
        mini_app_api._reset_egress_guard_for_tests()

    def test_forbidden_does_not_retry_fallbacks_and_requirements_clean(self):
        import asyncio
        from unittest.mock import AsyncMock
        from telegram.error import Forbidden

        fake_bot = types.SimpleNamespace(
            send_video=AsyncMock(side_effect=Forbidden("bot was blocked by the user")),
            send_message=AsyncMock(),
        )
        with self.assertRaises(Forbidden):
            asyncio.run(
                bot._send_media_message(
                    fake_bot, 999, "Hello", None,
                    media_url="https://example.com/v.mp4",
                    media_type="video",
                )
            )
        fake_bot.send_video.assert_awaited_once()
        fake_bot.send_message.assert_not_awaited()

        with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "requirements.txt"), encoding="utf-8") as fh:
            req_txt = fh.read()
        self.assertNotIn("pymongo[srv]", req_txt)
        self.assertIn("pymongo", req_txt)


if __name__ == "__main__":
    unittest.main()
