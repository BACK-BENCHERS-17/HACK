"""Unit tests for the Hack Store Mini App Admin API & RBAC."""

import io
import json
import unittest
from unittest.mock import patch

import mini_app_admin_api
import mini_app_api
from test_mini_app import FakeCollection, make_init_data

BOT_TOKEN = "123456:TEST_TOKEN_ADMIN_SUITE"
SUPER_ADMIN_ID = 111111
STAFF_ID = 222222
NORMAL_USER_ID = 333333


class FakeMongoDB:
    def __init__(self):
        self.users = FakeCollection([
            {"_id": SUPER_ADMIN_ID, "first_name": "Owner", "username": "owner", "balance": 0, "total_spent": 0, "is_staff": 0, "is_banned": 0},
            {"_id": STAFF_ID, "first_name": "Mod", "username": "mod", "balance": 0, "total_spent": 0, "is_staff": 1, "is_banned": 0},
            {"_id": NORMAL_USER_ID, "first_name": "Buyer", "username": "buyer", "balance": 50000, "total_spent": 10000, "is_staff": 0, "is_banned": 0},
        ])
        self.products = FakeCollection()
        self.plans = FakeCollection()
        self.keys = FakeCollection()
        self.purchases = FakeCollection()
        self.tickets = FakeCollection()
        self.fund_requests = FakeCollection()
        self.settings = FakeCollection([{"_id": "maintenance_mode", "value": "0"}])
        self.promo_codes = FakeCollection()
        self.redeemed_promos = FakeCollection()
        self.counters = FakeCollection()
        self.admin_logs = FakeCollection()
        self.orders = FakeCollection()
        self.verification_logs = FakeCollection()

    def __getitem__(self, name):
        return getattr(self, name)


class FakeHandler:
    def __init__(self, method: str, path: str, *, headers=None, body=None):
        self.command = method
        self.path = path
        self.headers = dict(headers or {})
        raw = json.dumps(body).encode("utf-8") if isinstance(body, (dict, list)) else (body or b"")
        if raw and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(raw))
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.status = None
        self.resp_headers = {}

    def send_response(self, status):
        self.status = status

    def send_header(self, k, v):
        self.resp_headers[k] = v

    def end_headers(self):
        pass

    def json(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def _call(db, method, path, user_id, *, body=None):
    user = {"id": user_id, "first_name": f"U{user_id}"}
    init_data = make_init_data(BOT_TOKEN, user)
    h = FakeHandler(method, path, headers={"Authorization": f"tma {init_data}"}, body=body)
    handled = mini_app_api.handle_http_request(
        h,
        mongo_db=db,
        bot_token=BOT_TOKEN,
        admin_ids=[SUPER_ADMIN_ID],
        bot_username_getter=lambda: "TestStoreBot",
    )
    assert handled is True
    return h.status, h.json()


class MiniAppAdminAPITests(unittest.TestCase):
    def setUp(self):
        self.db = FakeMongoDB()
        # FakeCollection.find_one_and_update for counters/keys/fund_requests
        self._patch_fake_collections()

    def _patch_fake_collections(self):
        from test_mini_app import _match_query
        for col_name in ("counters", "keys", "plans", "fund_requests"):
            col = getattr(self.db, col_name)
            if not hasattr(col, "find_one_and_update"):
                def _make_foau(c):
                    def _foau(query, update, upsert=False, return_document=None):
                        for d in c.docs:
                            if _match_query(d, query):
                                c._apply(d, update)
                                return dict(d)
                        if upsert:
                            new_doc = dict(query)
                            c._apply(new_doc, update)
                            c.docs.append(new_doc)
                            return dict(new_doc)
                        return None
                    return _foau
                col.find_one_and_update = _make_foau(col)
            if not hasattr(col, "delete_many"):
                def _make_dm(c):
                    def _dm(query):
                        import types
                        before = len(c.docs)
                        c.docs = [d for d in c.docs if not _match_query(d, query)]
                        return types.SimpleNamespace(deleted_count=before - len(c.docs))
                    return _dm
                col.delete_many = _make_dm(col)

        def _agg(pipeline):
            grp = pipeline[0]["$group"]
            if grp.get("_id") is None:
                total = sum(int(d.get("amount") or 0) for d in self.db.purchases.docs)
                return [{"_id": None, "total": total}] if self.db.purchases.docs else []
            return []
        self.db.purchases.aggregate = _agg

    def test_rbac_blocks_regular_user_and_limits_staff(self):
        st, data = _call(self.db, "GET", "/api/admin/overview", NORMAL_USER_ID)
        self.assertEqual(st, 403)
        self.assertEqual(data["code"], "FORBIDDEN")

        st, data = _call(self.db, "GET", "/api/admin/overview", STAFF_ID)
        self.assertEqual(st, 200)
        self.assertFalse(data["is_super_admin"])
        self.assertTrue(data["is_staff"])

        # Staff cannot change staff role or payment settings or send broadcast
        st, data = _call(self.db, "POST", f"/api/admin/users/{NORMAL_USER_ID}/staff", STAFF_ID, body={"enabled": True})
        self.assertEqual(st, 403)
        self.assertEqual(data["code"], "SUPER_ADMIN_ONLY")

        st, data = _call(self.db, "POST", "/api/admin/broadcast", STAFF_ID, body={"text": "hi"})
        self.assertEqual(st, 403)

    def test_me_exposes_can_admin_and_badge_counts(self):
        self.db.tickets.insert_one({"_id": 1, "user_id": NORMAL_USER_ID, "message": "help", "status": "OPEN"})
        self.db.fund_requests.insert_one({"_id": 1, "user_id": NORMAL_USER_ID, "status": "PENDING", "amount": 1000})

        st, me_user = _call(self.db, "GET", "/api/me", NORMAL_USER_ID)
        self.assertEqual(st, 200)
        self.assertFalse(me_user["can_admin"])
        self.assertEqual(me_user["open_tickets_count"], 0)

        st, me_staff = _call(self.db, "GET", "/api/me", STAFF_ID)
        self.assertEqual(st, 200)
        self.assertTrue(me_staff["can_admin"])
        self.assertFalse(me_staff["is_super_admin"])
        self.assertEqual(me_staff["open_tickets_count"], 1)
        self.assertEqual(me_staff["pending_payments_count"], 1)

    def test_product_plan_stock_lifecycle(self):
        st, res = _call(self.db, "POST", "/api/admin/products", SUPER_ADMIN_ID, body={
            "name": "DRIP CLIENT",
            "type": "non-root",
            "description": "Fast APK",
            "download_link": "https://t.me/apk_channel",
        })
        self.assertEqual(st, 201)
        prod_id = res["product"]["id"]
        self.assertEqual(res["product"]["type"], "nonroot")

        st, res = _call(self.db, "POST", f"/api/admin/products/{prod_id}/plans", SUPER_ADMIN_ID, body={
            "duration": "12 Hours",
            "price_rupees": 49,
            "api_product_id": "1738770227",
        })
        self.assertEqual(st, 201)
        plan_id = res["plan_id"]
        self.assertTrue(res["product"]["plans"][0]["api_enabled"])

        st, res = _call(self.db, "POST", "/api/admin/keys/bulk", SUPER_ADMIN_ID, body={
            "plan_id": plan_id,
            "keys": "KEY-A\nKEY-B\nKEY-C",
        })
        self.assertEqual(st, 200)
        self.assertEqual(res["added"], 3)
        self.assertEqual(res["available"], 3)

        st, res = _call(self.db, "PATCH", f"/api/admin/products/{prod_id}", SUPER_ADMIN_ID, body={"is_active": False})
        self.assertEqual(st, 200)
        self.assertFalse(res["product"]["is_active"])

        st, res = _call(self.db, "DELETE", f"/api/admin/products/{prod_id}", SUPER_ADMIN_ID)
        self.assertEqual(st, 200)
        self.assertEqual(self.db.products.count_documents({}), 0)
        self.assertEqual(self.db.plans.count_documents({}), 0)

    def test_user_balance_reseller_ban_staff_and_promos(self):
        st, res = _call(self.db, "POST", f"/api/admin/users/{NORMAL_USER_ID}/balance", STAFF_ID, body={"amount_rupees": 100})
        self.assertEqual(st, 200)
        self.assertEqual(res["user"]["balance_paise"], 60000)

        st, res = _call(self.db, "POST", f"/api/admin/users/{NORMAL_USER_ID}/reseller", SUPER_ADMIN_ID, body={"days": 30, "discount": 20})
        self.assertEqual(st, 200)
        self.assertTrue(res["user"]["is_reseller"])
        self.assertEqual(res["user"]["reseller_discount"], 20.0)

        st, res = _call(self.db, "POST", f"/api/admin/users/{NORMAL_USER_ID}/ban", SUPER_ADMIN_ID, body={"banned": True})
        self.assertEqual(st, 200)
        self.assertTrue(res["user"]["is_banned"])

        st, res = _call(self.db, "POST", "/api/admin/promos", SUPER_ADMIN_ID, body={"code": "SAVE50", "reward_rupees": 50, "max_uses": 10})
        self.assertEqual(st, 201)
        st, res = _call(self.db, "GET", "/api/admin/promos", STAFF_ID)
        self.assertEqual(st, 200)
        self.assertEqual(len(res["items"]), 1)
        st, res = _call(self.db, "DELETE", "/api/admin/promos/SAVE50", SUPER_ADMIN_ID)
        self.assertEqual(st, 200)
        self.assertEqual(self.db.promo_codes.count_documents({}), 0)

    def test_ticket_reply_and_payment_settings_encryption(self):
        self.db.tickets.insert_one({"_id": 7, "user_id": NORMAL_USER_ID, "message": "Need help", "status": "OPEN", "admin_pins": []})
        with patch.object(mini_app_admin_api, "_send_tg_message", return_value=(True, 99, "")), \
             patch.object(mini_app_admin_api, "_tg_api_post", return_value=(True, {})):
            st, res = _call(self.db, "POST", "/api/admin/tickets/7/reply", STAFF_ID, body={"reply": "Fixed now!"})
            self.assertEqual(st, 200)
            self.assertTrue(res["delivered"])
        tkt = self.db.tickets.find_one({"_id": 7})
        self.assertEqual(tkt["status"], "CLOSED")
        self.assertEqual(tkt["reply"], "Fixed now!")

        st, res = _call(self.db, "POST", "/api/admin/payment-settings", SUPER_ADMIN_ID, body={
            "payment_gateway": "fam",
            "upi_id": "shop@fam",
            "gmail_username": "shop@gmail.com",
            "gmail_app_password": "abcd efgh ijkl mnop",
        })
        self.assertEqual(st, 200)
        self.assertTrue(res["payment"]["gmail_connected"])
        self.assertNotIn("password_enc", json.dumps(res))
        self.assertNotIn("abcd", json.dumps(res))

        # Verify encrypted secret can be opened with exact same Fernet cipher derivation
        raw_doc = self.db.settings.find_one({"_id": "payment_gmail"})["value"]
        dec = mini_app_admin_api._payment_cipher(BOT_TOKEN).decrypt(raw_doc["password_enc"].encode()).decode()
        self.assertEqual(dec, "abcdefghijklmnop")

    def test_panel_api_settings_and_maintenance_toggle(self):
        with patch("panel_api_client.fetch_balance", return_value="12.50"):
            st, res = _call(self.db, "POST", "/api/admin/panel-api", SUPER_ADMIN_ID, body={
                "base_url": "https://anixmodspanel.lol",
                "api_key": "sp_sk_live_secret123456789",
            })
            self.assertEqual(st, 200)
            self.assertTrue(res["configured"])
            self.assertEqual(res["balance"], "12.50")

        st, res = _call(self.db, "GET", "/api/admin/panel-api", SUPER_ADMIN_ID)
        self.assertEqual(st, 200)
        self.assertTrue(res["configured"])
        self.assertNotIn("secret123456789", json.dumps(res))

        st, res = _call(self.db, "PATCH", "/api/admin/settings", STAFF_ID, body={"maintenance_mode": True})
        self.assertEqual(st, 200)
        self.assertEqual(self.db.settings.find_one({"_id": "maintenance_mode"})["value"], "1")

    def test_tg_media_range_206_serving(self):
        import os, tempfile
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tf.write(b"0123456789ABCDEF")
            tmp_path = tf.name
        try:
            h = FakeHandler("GET", "/api/tg-media/product/1/media", headers={"Range": "bytes=0-3"})
            mini_app_api._serve_file_with_range(h, tmp_path, "video/mp4")
            self.assertEqual(h.status, 206)
            self.assertEqual(h.resp_headers["Content-Type"], "video/mp4")
            self.assertEqual(h.resp_headers["Accept-Ranges"], "bytes")
            self.assertEqual(h.resp_headers["Content-Range"], "bytes 0-3/16")
            self.assertEqual(h.wfile.getvalue(), b"0123")
        finally:
            os.remove(tmp_path)

    def test_mime_detection_handles_telegram_video_paths(self):
        self.assertEqual(mini_app_api._guess_tg_media_mime("videos/file_12"), "video/mp4")
        self.assertEqual(mini_app_api._guess_tg_media_mime("animations/file_9"), "video/mp4")
        self.assertEqual(mini_app_api._guess_tg_media_mime("file_3.mov"), "video/mp4")
        self.assertEqual(mini_app_api._guess_tg_media_mime("photos/file_1.jpg"), "image/jpeg")

    def test_catalog_cache_and_live_query_filter(self):
        mini_app_admin_api._CATALOG_CACHE.clear()
        fake_items = [
            {"id": "1738770227", "name": "ABCD MODAPK", "duration": "12 Hours", "price": "0.40", "in_stock": True},
            {"id": "9999999999", "name": "DRIP CLIENT", "duration": "1 Day", "price": "0.80", "in_stock": True},
        ]
        with patch("panel_api_client.fetch_balance", return_value="10.00"), \
             patch("panel_api_client.fetch_catalog", return_value=fake_items) as mock_cat:
            _call(self.db, "POST", "/api/admin/panel-api", SUPER_ADMIN_ID, body={
                "base_url": "https://anixmodspanel.lol",
                "api_key": "sp_sk_live_cache_test_key",
            })
            st, r1 = _call(self.db, "GET", "/api/admin/panel-api/catalog?q=drip", SUPER_ADMIN_ID)
            self.assertEqual(st, 200)
            self.assertEqual(len(r1["items"]), 1)
            self.assertEqual(r1["items"][0]["id"], "9999999999")
            self.assertFalse(r1["cached"])

            st, r2 = _call(self.db, "GET", "/api/admin/panel-api/catalog?q=1738", SUPER_ADMIN_ID)
            self.assertEqual(st, 200)
            self.assertTrue(r2["cached"])
            self.assertEqual(r2["items"][0]["name"], "ABCD MODAPK")
            self.assertEqual(mock_cat.call_count, 1)

    def test_key_list_delete_clear_and_direct_api_generate(self):
        st, p_res = _call(self.db, "POST", "/api/admin/products", SUPER_ADMIN_ID, body={"name": "PANEL X", "type": "root"})
        self.assertEqual(st, 201)
        pid = p_res["product"]["id"]
        st, pl_res = _call(self.db, "POST", f"/api/admin/products/{pid}/plans", SUPER_ADMIN_ID, body={
            "duration": "12 Hours", "price_rupees": 39, "api_product_id": "1738770227",
        })
        self.assertEqual(st, 201)
        pl_id = pl_res["plan_id"]

        # Add manual keys
        st, _ = _call(self.db, "POST", "/api/admin/keys/bulk", SUPER_ADMIN_ID, body={"plan_id": pl_id, "keys": "M-1\nM-2\nM-3"})
        self.assertEqual(st, 200)

        # List keys & delete single key
        st, listed = _call(self.db, "GET", f"/api/admin/plans/{pl_id}/keys?status=unsold", SUPER_ADMIN_ID)
        self.assertEqual(st, 200)
        self.assertEqual(listed["unsold_count"], 3)
        del_id = listed["items"][0]["id"]
        st, _ = _call(self.db, "DELETE", f"/api/admin/keys/{del_id}", SUPER_ADMIN_ID)
        self.assertEqual(st, 200)
        st, listed2 = _call(self.db, "GET", f"/api/admin/plans/{pl_id}/keys?status=unsold", SUPER_ADMIN_ID)
        self.assertEqual(listed2["unsold_count"], 2)

        # Clear remaining unsold keys
        st, clr = _call(self.db, "POST", f"/api/admin/plans/{pl_id}/keys/clear", SUPER_ADMIN_ID, body={})
        self.assertEqual(st, 200)
        self.assertEqual(clr["removed"], 2)

        # Direct API generate saves into stock
        with patch("panel_api_client.fetch_balance", return_value="10.00"), \
             patch("panel_api_client.generate_keys", return_value=["API-KEY-9001", "API-KEY-9002"]):
            _call(self.db, "POST", "/api/admin/panel-api", SUPER_ADMIN_ID, body={
                "base_url": "https://anixmodspanel.lol", "api_key": "sp_sk_live_gen_test",
            })
            st, gen = _call(self.db, "POST", f"/api/admin/plans/{pl_id}/keys/generate", SUPER_ADMIN_ID, body={
                "quantity": 2, "save_to_stock": True,
            })
        self.assertEqual(st, 200)
        self.assertEqual(gen["added"], 2)
        self.assertEqual(gen["available"], 2)


if __name__ == "__main__":
    unittest.main()
