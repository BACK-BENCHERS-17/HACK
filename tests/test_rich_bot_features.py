"""Tests for 4-category isolation, custom button emoji, demo video, APK link, setup video, and broadcast."""

import asyncio
import importlib.util
import inspect
from pathlib import Path
import sys
import time
import types
import unittest
from unittest.mock import AsyncMock, patch

from telegram import CopyTextButton, MessageEntity
from telegram.error import BadRequest
from telegram.ext import ConversationHandler

from test_polling_lifecycle import bot


def _load_database_module():
    config = types.ModuleType("config")
    config.MONGO_URI = "mongodb://unused"
    config.MONGO_DB_NAME = "test"
    spec = importlib.util.spec_from_file_location(
        "database_rich_test", Path(__file__).resolve().parents[1] / "database.py"
    )
    module = importlib.util.module_from_spec(spec)
    original = sys.modules.get("config")
    sys.modules["config"] = config
    try:
        spec.loader.exec_module(module)
    finally:
        if original is None:
            sys.modules.pop("config", None)
        else:
            sys.modules["config"] = original
    return module


class _FakeCursor(list):
    def sort(self, field, direction=1):
        return _FakeCursor(sorted(self, key=lambda d: d.get(field) or "", reverse=(direction < 0)))


class _FakeProductsCol:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def insert_one(self, doc):
        self.docs.append(dict(doc))

    def find_one(self, query):
        for d in self.docs:
            if all(d.get(k) == v for k, v in query.items()):
                return dict(d)
        return None

    def find(self, query):
        out = []
        for d in self.docs:
            match = True
            for k, v in query.items():
                if isinstance(v, dict) and "$in" in v:
                    if d.get(k) not in v["$in"]:
                        match = False
                        break
                elif d.get(k) != v:
                    match = False
                    break
            if match:
                out.append(dict(d))
        return _FakeCursor(out)

    def update_one(self, query, update):
        for d in self.docs:
            if all(d.get(k) == v for k, v in query.items()):
                if "$set" in update:
                    d.update(update["$set"])
                return


class ProductCategoryIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db_mod = _load_database_module()
        self.mgr = self.db_mod.DatabaseManager.__new__(self.db_mod.DatabaseManager)
        self.mgr.db = types.SimpleNamespace(products=_FakeProductsCol())
        self._seq = 0

        async def _next_id(name):
            self._seq += 1
            return self._seq

        self.mgr._next_id = _next_id

    async def test_all_four_categories_are_strictly_isolated(self):
        r_id = await self.mgr.add_product("RootTool", "desc", "root")
        n_id = await self.mgr.add_product("NonRootTool", "desc", "non-root")
        i_id = await self.mgr.add_product("iOSTool", "desc", "iphone")
        p_id = await self.mgr.add_product("PCTool", "desc", "windows")
        b_id = await self.mgr.add_product("UniversalTool", "desc", "both")

        self.assertEqual({p["id"] for p in await self.mgr.get_active_products_by_cat("root")}, {r_id, b_id})
        self.assertEqual({p["id"] for p in await self.mgr.get_active_products_by_cat("nonroot")}, {n_id, b_id})
        self.assertEqual({p["id"] for p in await self.mgr.get_active_products_by_cat("ios")}, {i_id, b_id})
        self.assertEqual({p["id"] for p in await self.mgr.get_active_products_by_cat("pc")}, {p_id, b_id})

    async def test_update_product_category_media_demo_emoji_and_apk(self):
        pid = await self.mgr.add_product("Drip", "desc", "nonroot")
        await self.mgr.update_product_category(pid, "ios")
        await self.mgr.update_product_media(pid, "file_123", "video")
        await self.mgr.update_product_demo(pid, "demo_456", "video")
        await self.mgr.update_product_emoji(pid, "5316728625465146646", "🎮")
        await self.mgr.update_product_download_link(pid, "https://t.me/apk_channel/99")

        p = await self.mgr.get_product(pid)
        self.assertEqual(p["type"], "ios")
        self.assertEqual(p["media_url"], "file_123")
        self.assertEqual(p["demo_url"], "demo_456")
        self.assertEqual(p["emoji_id"], "5316728625465146646")
        self.assertEqual(p["emoji_fallback"], "🎮")
        self.assertEqual(p["download_link"], "https://t.me/apk_channel/99")

        await self.mgr.update_product_media(pid, None, None)
        p2 = await self.mgr.get_product(pid)
        self.assertIsNone(p2["media_url"])
        self.assertIsNone(p2["image_url"])

    async def test_add_product_flow_passes_selected_category_to_db(self):
        fake_db = types.SimpleNamespace(
            add_product=AsyncMock(return_value=7),
            log_admin_action=AsyncMock(),
        )
        query = types.SimpleNamespace(data="p_cat_nonroot", answer=AsyncMock(), message=None)
        update = types.SimpleNamespace(callback_query=query, effective_user=types.SimpleNamespace(id=1))
        context = types.SimpleNamespace(user_data={"new_prod_name": "Drip"})
        with patch.object(bot, "safe_edit_text", new_callable=AsyncMock):
            state = await bot.receive_prod_cat(update, context)
        self.assertEqual(state, bot.WAIT_FOR_NEW_PROD_DESC)
        self.assertEqual(context.user_data["new_prod_cat"], "nonroot")

        query2 = types.SimpleNamespace(data="desc_preset_5", answer=AsyncMock(), message=None)
        update2 = types.SimpleNamespace(callback_query=query2, effective_user=types.SimpleNamespace(id=1))
        with patch.object(bot, "db", fake_db), patch.object(bot, "safe_edit_text", new_callable=AsyncMock):
            next_state = await bot.receive_prod_desc(update2, context)
        self.assertEqual(next_state, bot.WAIT_FOR_PROD_MEDIA)
        self.assertEqual(fake_db.add_product.await_args.args[0], "Drip")
        self.assertEqual(fake_db.add_product.await_args.args[2], "nonroot")


class CustomEmojiDemoApkAndSetupVideoTests(unittest.IsolatedAsyncioTestCase):
    def test_extract_custom_emoji_entity_numeric_and_unicode(self):
        ent = MessageEntity(type="custom_emoji", offset=0, length=2, custom_emoji_id="5316728625465146646")
        msg_custom = types.SimpleNamespace(text="🔥", entities=[ent])
        self.assertEqual(bot._extract_custom_emoji(msg_custom), ("5316728625465146646", "🔥"))

        msg_id = types.SimpleNamespace(text="5920332557466997677", entities=[])
        self.assertEqual(bot._extract_custom_emoji(msg_id), ("5920332557466997677", "✨"))

        msg_uni = types.SimpleNamespace(text="⚡", entities=[])
        self.assertEqual(bot._extract_custom_emoji(msg_uni), (None, "⚡"))

    def test_prod_button_uses_custom_premium_emoji_when_set(self):
        p = {"name": "Drip Client", "type": "nonroot", "emoji_id": "5316728625465146646", "emoji_fallback": "🎮"}
        btn = bot._prod_button(p, "buy_prod_5")
        self.assertEqual(btn.text, "Drip Client")
        self.assertEqual(btn.icon_custom_emoji_id, "5316728625465146646")
        self.assertEqual(btn.callback_data, "buy_prod_5")

    def test_product_card_includes_watch_demo_and_apk_download_buttons(self):
        prod = {
            "id": 9, "name": "Drip 12", "type": "nonroot",
            "description": "Direct APK panel",
            "demo_url": "vid_demo_9", "demo_type": "video",
            "download_link": "https://t.me/my_apks/12",
            "emoji_id": "5316728625465146646", "emoji_fallback": "🎮",
        }
        plans = [{"id": 1, "duration": "7 Days", "price": 19900}]
        text, markup = bot._build_product_card(prod, plans, {1: 4}, "https://t.me/fallback", "buy_cat_nonroot")
        self.assertIn("Drip 12", text)
        self.assertIn("4 Keys Ready", text)
        extras_row = markup.inline_keyboard[1]
        self.assertEqual(extras_row[0].text, "Watch Demo")
        self.assertEqual(extras_row[0].callback_data, "prod_demo_9")
        self.assertEqual(extras_row[1].text, "Download APK")
        self.assertEqual(extras_row[1].url, "https://t.me/my_apks/12")

    def test_product_card_strips_trailing_duplicate_divider_and_hides_tba(self):
        legacy_desc = f"<i>Awesome panel!</i>\n{bot.get_line(14)}"
        prod = {"id": 11, "name": "Drip Client", "type": "nonroot", "description": legacy_desc}
        text, _ = bot._build_product_card(prod, [], {}, "", "buy_cat_nonroot")
        # Exactly 2 uniform dividers (top and bottom of description), NEVER double stacked
        self.assertEqual(text.count(bot.get_line(10)), 2)
        self.assertNotIn("From:</b> <code>TBA</code>", text)
        self.assertNotIn(bot.get_line(14), bot.get_preset_desc("5"))
        self.assertNotIn("DRIP CLIENT [ NON ROOT ]", bot.get_preset_desc("5"))

    async def test_first_start_sends_setup_video_before_welcome(self):
        call_order = []
        settings = {
            "maintenance_mode": "0",
            "setup_video_enabled": "1",
            "setup_video_url": "setup_vid_1",
            "setup_video_type": "video",
            "setup_video_caption": "<b>Setup Guide</b>",
            "start_media_url": None,
            "start_media_type": None,
        }
        fake_db = types.SimpleNamespace(
            add_user=AsyncMock(return_value=True),
            get_all_users_count=AsyncMock(return_value=1),
            get_user=AsyncMock(return_value={"is_banned": 0, "balance": 0}),
            get_setting=AsyncMock(side_effect=lambda k, d=None: settings.get(k, d)),
        )

        async def _send_video(**kwargs):
            call_order.append(("video", kwargs["video"], kwargs["supports_streaming"]))

        async def _reply_text(*args, **kwargs):
            call_order.append(("welcome",))

        fake_bot = types.SimpleNamespace(send_video=AsyncMock(side_effect=_send_video), send_message=AsyncMock())
        update = types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=55, username="newbie", first_name="Newbie"),
            effective_chat=types.SimpleNamespace(id=55, type="private"),
            message=types.SimpleNamespace(reply_text=AsyncMock(side_effect=_reply_text)),
        )
        ctx = types.SimpleNamespace(args=[], bot=fake_bot)
        with patch.object(bot, "db", fake_db), \
                patch.object(bot, "ADMIN_IDS", []), \
                patch.object(bot, "notify_new_member", new_callable=AsyncMock):
            await bot.cmd_start(update, ctx)

        self.assertEqual(call_order[0], ("video", "setup_vid_1", True))
        self.assertEqual(call_order[1], ("welcome",))

    async def test_returning_user_does_not_receive_setup_video_again(self):
        settings = {
            "maintenance_mode": "0",
            "setup_video_enabled": "1",
            "setup_video_url": "setup_vid_1",
            "setup_video_type": "video",
            "start_media_url": None,
            "start_media_type": None,
        }
        fake_db = types.SimpleNamespace(
            add_user=AsyncMock(return_value=False),
            get_user=AsyncMock(return_value={"is_banned": 0, "balance": 0}),
            get_setting=AsyncMock(side_effect=lambda k, d=None: settings.get(k, d)),
        )
        fake_bot = types.SimpleNamespace(send_video=AsyncMock(), send_message=AsyncMock())
        update = types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=55, username="old", first_name="Old"),
            effective_chat=types.SimpleNamespace(id=55, type="private"),
            message=types.SimpleNamespace(reply_text=AsyncMock()),
        )
        ctx = types.SimpleNamespace(args=[], bot=fake_bot)
        with patch.object(bot, "db", fake_db), patch.object(bot, "ADMIN_IDS", []):
            await bot.cmd_start(update, ctx)
        fake_bot.send_video.assert_not_awaited()
        update.message.reply_text.assert_awaited_once()

    async def test_prod_demo_callback_sends_demo_video(self):
        prod = {
            "id": 9, "name": "Drip 12", "demo_url": "demo_vid_9",
            "demo_type": "video", "download_link": "https://t.me/apk/12",
        }
        fake_db = types.SimpleNamespace(
            get_setting=AsyncMock(return_value="0"),
            add_user=AsyncMock(),
            get_user=AsyncMock(return_value={"is_banned": 0}),
            get_product=AsyncMock(return_value=prod),
        )
        fake_bot = types.SimpleNamespace(send_video=AsyncMock(), send_message=AsyncMock())
        msg = types.SimpleNamespace(chat_id=42, photo=None, video=None, animation=None, document=None, delete=AsyncMock())
        query = types.SimpleNamespace(
            data="prod_demo_9", answer=AsyncMock(), from_user=types.SimpleNamespace(id=42), message=msg,
        )
        update = types.SimpleNamespace(
            callback_query=query, effective_user=types.SimpleNamespace(id=42, username="u", first_name="U"),
            effective_message=msg,
        )
        ctx = types.SimpleNamespace(bot=fake_bot, user_data={})
        with patch.object(bot, "db", fake_db), patch.object(bot, "ADMIN_IDS", []):
            await bot.handle_user_callbacks(update, ctx)
        fake_bot.send_video.assert_awaited_once()
        self.assertEqual(fake_bot.send_video.await_args.kwargs["video"], "demo_vid_9")


class MediaExtractionAndDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def test_extract_media_supports_photo_video_animation_document_and_url(self):
        photo_msg = types.SimpleNamespace(photo=[types.SimpleNamespace(file_id="p1"), types.SimpleNamespace(file_id="p2")], video=None, animation=None, document=None, text=None)
        self.assertEqual(bot._extract_media_from_message(photo_msg), ("p2", "photo"))
        vid_msg = types.SimpleNamespace(photo=None, video=types.SimpleNamespace(file_id="v1"), animation=None, document=None, text=None)
        self.assertEqual(bot._extract_media_from_message(vid_msg), ("v1", "video"))
        anim_msg = types.SimpleNamespace(photo=None, video=None, animation=types.SimpleNamespace(file_id="a1"), document=None, text=None)
        self.assertEqual(bot._extract_media_from_message(anim_msg), ("a1", "animation"))
        doc_gif = types.SimpleNamespace(photo=None, video=None, animation=None, document=types.SimpleNamespace(file_id="g1", mime_type="image/gif"), text=None)
        self.assertEqual(bot._extract_media_from_message(doc_gif), ("g1", "animation"))
        url_vid = types.SimpleNamespace(photo=None, video=None, animation=None, document=None, text="https://cdn.example.com/demo.mp4?x=1")
        self.assertEqual(bot._extract_media_from_message(url_vid), ("https://cdn.example.com/demo.mp4?x=1", "video"))
        url_gif = types.SimpleNamespace(photo=None, video=None, animation=None, document=None, text="https://cdn.example.com/loop.gif")
        self.assertEqual(bot._extract_media_from_message(url_gif), ("https://cdn.example.com/loop.gif", "animation"))
        url_img = types.SimpleNamespace(photo=None, video=None, animation=None, document=None, text="https://cdn.example.com/banner.png")
        self.assertEqual(bot._extract_media_from_message(url_img), ("https://cdn.example.com/banner.png", "photo"))
        tme_link = types.SimpleNamespace(photo=None, video=None, animation=None, document=None, text="Check https://t.me/mychannel/123")
        self.assertEqual(bot._extract_media_from_message(tme_link), ("https://t.me/mychannel/123", "link"))
        yt_link = types.SimpleNamespace(photo=None, video=None, animation=None, document=None, text="https://youtu.be/abc123")
        self.assertEqual(bot._extract_media_from_message(yt_link), ("https://youtu.be/abc123", "link"))

    async def test_link_media_uses_invisible_large_preview_above_quote(self):
        fake_bot = types.SimpleNamespace(send_message=AsyncMock())
        await bot._send_media_message(
            fake_bot, 42, "<blockquote><b>HACK STORE</b></blockquote>", None,
            media_url="https://t.me/demo_channel/7", media_type="link",
        )
        fake_bot.send_message.assert_awaited_once()
        kw = fake_bot.send_message.await_args.kwargs
        self.assertTrue(kw["text"].startswith('<a href="https://t.me/demo_channel/7">\u200b</a>'))
        self.assertTrue(kw["link_preview_options"].prefer_large_media)
        self.assertTrue(kw["link_preview_options"].show_above_text)
        self.assertFalse(kw["link_preview_options"].is_disabled)

    async def test_failed_http_photo_falls_back_to_invisible_link_preview(self):
        fake_bot = types.SimpleNamespace(
            send_photo=AsyncMock(side_effect=BadRequest("wrong type of the web page content")),
            send_message=AsyncMock(),
        )
        await bot._send_media_message(
            fake_bot, 42, "<b>Panel</b>", None,
            media_url="https://example.com/page.png", media_type="photo",
        )
        fake_bot.send_photo.assert_awaited_once()
        fake_bot.send_message.assert_awaited_once()
        kw = fake_bot.send_message.await_args.kwargs
        self.assertTrue(kw["link_preview_options"].show_above_text)
        self.assertTrue(kw["link_preview_options"].prefer_large_media)

    async def test_maintenance_requires_confirmation_and_shows_live_status(self):
        state = {"maintenance_mode": "0"}
        fake_db = types.SimpleNamespace(
            get_setting=AsyncMock(side_effect=lambda k, d="0": state.get(k, d)),
            set_setting=AsyncMock(side_effect=lambda k, v: state.__setitem__(k, v)),
            log_admin_action=AsyncMock(),
        )
        # Button shows OFF when off, ON (danger) when on
        with patch.object(bot, "db", fake_db), patch.object(bot, "ADMIN_IDS", [1]):
            kb_off = await bot.admin_menu_kb(1)
            maint_btn_off = [b for row in kb_off.inline_keyboard for b in row if b.callback_data == "adm_maintenance"][0]
            self.assertEqual(maint_btn_off.text, "Maintenance: OFF")
            self.assertEqual(maint_btn_off.style, "success")

            # Opening Maintenance panel must NOT toggle immediately
            q1 = types.SimpleNamespace(data="adm_maintenance", answer=AsyncMock(), from_user=types.SimpleNamespace(id=1, username="owner"))
            u1 = types.SimpleNamespace(callback_query=q1, effective_user=types.SimpleNamespace(id=1), effective_message=types.SimpleNamespace(reply_text=AsyncMock()))
            with patch.object(bot, "safe_edit_text", new_callable=AsyncMock) as edit:
                await bot.handle_admin_callbacks(u1, types.SimpleNamespace())
            self.assertEqual(state["maintenance_mode"], "0")
            self.assertIn("Turn ON Maintenance", str(edit.await_args.args[3].inline_keyboard))

            # Explicit confirm turns ON maintenance and notifies admins
            q2 = types.SimpleNamespace(data="adm_maint_set_1", answer=AsyncMock(), from_user=types.SimpleNamespace(id=1, username="owner"))
            u2 = types.SimpleNamespace(callback_query=q2, effective_user=types.SimpleNamespace(id=1), effective_message=types.SimpleNamespace(reply_text=AsyncMock()))
            with patch.object(bot, "safe_edit_text", new_callable=AsyncMock), \
                    patch.object(bot, "notify_admins", new_callable=AsyncMock) as notify:
                await bot.handle_admin_callbacks(u2, types.SimpleNamespace())
            self.assertEqual(state["maintenance_mode"], "1")
            notify.assert_awaited_once()

            kb_on = await bot.admin_menu_kb(1)
            maint_btn_on = [b for row in kb_on.inline_keyboard for b in row if b.callback_data == "adm_maintenance"][0]
            self.assertEqual(maint_btn_on.text, "Maintenance: ON")
            self.assertEqual(maint_btn_on.style, "danger")
            self.assertIn("MAINTENANCE ON", await bot._admin_header_text())
            self.assertIn("tg-emoji", bot.get_line(10))

    async def test_admin_can_update_start_media_video_and_non_admin_blocked(self):
        fake_db = types.SimpleNamespace(set_setting=AsyncMock(), log_admin_action=AsyncMock())
        fake_bot = types.SimpleNamespace(send_video=AsyncMock(), send_message=AsyncMock())
        msg = types.SimpleNamespace(
            photo=None, video=types.SimpleNamespace(file_id="vid_start_1"),
            animation=None, document=None, text=None, reply_text=AsyncMock(),
        )
        update = types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=1),
            effective_chat=types.SimpleNamespace(id=1),
            effective_message=msg,
        )
        ctx = types.SimpleNamespace(bot=fake_bot, user_data={})
        with patch.object(bot, "ADMIN_IDS", [1]), patch.object(bot, "db", fake_db):
            state = await bot.receive_start_media(update, ctx)
        self.assertEqual(state, ConversationHandler.END)
        fake_db.set_setting.assert_any_await("start_media_url", "vid_start_1")
        fake_db.set_setting.assert_any_await("start_media_type", "video")
        self.assertTrue(fake_bot.send_video.await_args.kwargs["supports_streaming"])

        fake_db.set_setting.reset_mock()
        update_user = types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=999),
            effective_chat=types.SimpleNamespace(id=999),
            effective_message=msg,
        )
        with patch.object(bot, "ADMIN_IDS", [1]), patch.object(bot, "db", fake_db):
            state2 = await bot.receive_start_media(update_user, ctx)
        self.assertEqual(state2, ConversationHandler.END)
        fake_db.set_setting.assert_not_awaited()

    async def test_send_media_splits_long_caption_over_1024_chars(self):
        fake_bot = types.SimpleNamespace(send_photo=AsyncMock(), send_message=AsyncMock())
        long_text = "A" * 1200
        await bot._send_media_message(
            fake_bot, 42, long_text, None,
            media_url="img_1", media_type="photo", header_text="<b>Header</b>",
        )
        self.assertEqual(fake_bot.send_photo.await_args.kwargs["caption"], "<b>Header</b>")
        self.assertEqual(fake_bot.send_message.await_args.kwargs["text"], long_text)

    async def test_broadcast_supports_buyers_audience_filter(self):
        status_msg = types.SimpleNamespace(edit_text=AsyncMock())
        src_msg = types.SimpleNamespace(chat_id=1, message_id=9, reply_text=AsyncMock(return_value=status_msg))
        fake_db = types.SimpleNamespace(
            is_staff=AsyncMock(return_value=True),
            get_buyer_user_ids=AsyncMock(return_value=[77]),
            get_all_user_ids=AsyncMock(return_value=[77, 88, 99]),
            record_broadcast_result=AsyncMock(),
            log_admin_action=AsyncMock(),
        )
        fake_bot = types.SimpleNamespace(copy_message=AsyncMock())
        update = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=1), effective_message=src_msg)
        ctx = types.SimpleNamespace(bot=fake_bot, user_data={"broadcast_audience": "buyers"})
        with patch.object(bot, "db", fake_db), patch.object(bot, "ADMIN_IDS", [1]):
            await bot.receive_broadcast(update, ctx)
        self.assertEqual(fake_bot.copy_message.await_count, 1)
        fake_db.get_buyer_user_ids.assert_awaited_once()
        fake_db.get_all_user_ids.assert_not_awaited()
        markup = fake_bot.copy_message.await_args.kwargs["reply_markup"]
        self.assertEqual(len(markup.inline_keyboard[0]), 2)
        self.assertEqual(markup.inline_keyboard[0][0].text, "BUY PANEL")
        self.assertEqual(markup.inline_keyboard[0][1].text, "SUPPORT")

    async def test_broadcast_runs_concurrently_and_finishes_in_under_a_second(self):
        status_msg = types.SimpleNamespace(edit_text=AsyncMock())
        src_msg = types.SimpleNamespace(chat_id=1, message_id=9, reply_text=AsyncMock(return_value=status_msg))
        user_ids = list(range(1, 51))
        fake_db = types.SimpleNamespace(
            record_broadcast_result=AsyncMock(),
            log_admin_action=AsyncMock(),
        )

        async def _slow_copy(**kwargs):
            await asyncio.sleep(0.05)

        fake_bot = types.SimpleNamespace(copy_message=AsyncMock(side_effect=_slow_copy))
        ctx = types.SimpleNamespace(bot=fake_bot)
        t0 = time.monotonic()
        with patch.object(bot, "db", fake_db):
            await bot._run_broadcast_job(
                ctx, src_msg, status_msg, 1, user_ids,
                is_forwarded=False, mode="copy", reply_markup=bot._broadcast_action_kb(),
            )
        elapsed = time.monotonic() - t0
        self.assertEqual(fake_bot.copy_message.await_count, 50)
        # 50 * 0.05s sequentially would take >=2.5s; at 28x concurrency it takes ~0.1s.
        self.assertLess(elapsed, 0.8)

    async def test_broadcast_uses_bulk_db_write_instead_of_per_user_writes(self):
        status_msg = types.SimpleNamespace(edit_text=AsyncMock())
        src_msg = types.SimpleNamespace(chat_id=1, message_id=9, reply_text=AsyncMock(return_value=status_msg))
        user_ids = list(range(1, 21))
        fake_db = types.SimpleNamespace(
            bulk_record_broadcast_results=AsyncMock(),
            record_broadcast_result=AsyncMock(),
            log_admin_action=AsyncMock(),
        )
        fake_bot = types.SimpleNamespace(copy_message=AsyncMock())
        ctx = types.SimpleNamespace(bot=fake_bot)
        with patch.object(bot, "db", fake_db):
            await bot._run_broadcast_job(
                ctx, src_msg, status_msg, 1, user_ids,
                is_forwarded=False, mode="copy", reply_markup=bot._broadcast_action_kb(),
            )
        fake_db.bulk_record_broadcast_results.assert_awaited_once()
        self.assertEqual(len(fake_db.bulk_record_broadcast_results.await_args.args[0]), 20)
        fake_db.record_broadcast_result.assert_not_awaited()

    async def test_settings_and_active_user_caches_eliminate_redundant_db_calls(self):
        db_mod = _load_database_module()
        mgr = db_mod.DatabaseManager.__new__(db_mod.DatabaseManager)
        store = {"maintenance_mode": {"_id": "maintenance_mode", "value": "0"}}
        find_calls = {"count": 0}
        update_calls = {"count": 0}

        class _SettingsCol:
            def find_one(self, q):
                find_calls["count"] += 1
                return store.get(q["_id"])

            def update_one(self, q, u, upsert=False):
                update_calls["count"] += 1
                store[q["_id"]] = {"_id": q["_id"], "value": u["$set"]["value"]}

        class _UsersCol:
            def update_one(self, q, u, upsert=False):
                update_calls["count"] += 1
                return types.SimpleNamespace(upserted_id=None)

        mgr.db = types.SimpleNamespace(settings=_SettingsCol(), users=_UsersCol())
        self.assertEqual(await mgr.get_setting("maintenance_mode", "0"), "0")
        self.assertEqual(await mgr.get_setting("maintenance_mode", "0"), "0")
        self.assertEqual(find_calls["count"], 1)  # Cached!
        await mgr.set_setting("maintenance_mode", "1")
        self.assertEqual(await mgr.get_setting("maintenance_mode", "0"), "1")
        self.assertEqual(find_calls["count"], 1)  # Updated in cache immediately!

        # Active user seen cache skips redundant last_active write within 60s
        before = update_calls["count"]
        await mgr.add_user(42, "u", "User")
        await mgr.add_user(42, "u", "User")
        self.assertEqual(update_calls["count"] - before, 1)

        # Ban cache skips redundant find_one calls and updates immediately on ban_user
        class _BanUsersCol:
            def __init__(self):
                self.reads = 0
                self.doc = {"_id": 42, "is_banned": 0}

            def find_one(self, q, proj=None):
                self.reads += 1
                return self.doc

            def update_one(self, q, u, upsert=False):
                self.doc.update(u.get("$set", {}))

        ban_col = _BanUsersCol()
        mgr.db.users = ban_col
        self.assertFalse(await mgr.is_user_banned(42))
        self.assertFalse(await mgr.is_user_banned(42))
        self.assertEqual(ban_col.reads, 1)
        await mgr.ban_user(42, 1)
        self.assertTrue(await mgr.is_user_banned(42))
        self.assertEqual(ban_col.reads, 1)

    async def test_broadcast_runs_in_background_when_application_is_running(self):
        started = asyncio.Event()
        release = asyncio.Event()
        status_msg = types.SimpleNamespace(edit_text=AsyncMock())
        src_msg = types.SimpleNamespace(chat_id=1, message_id=9, reply_text=AsyncMock(return_value=status_msg))

        async def _controlled_copy(**kwargs):
            started.set()
            await release.wait()

        fake_bot = types.SimpleNamespace(copy_message=AsyncMock(side_effect=_controlled_copy))
        fake_db = types.SimpleNamespace(
            get_all_user_ids=AsyncMock(return_value=[101]),
            record_broadcast_result=AsyncMock(),
            log_admin_action=AsyncMock(),
        )
        fake_app = types.SimpleNamespace(running=True)
        update = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=1), effective_message=src_msg)
        ctx = types.SimpleNamespace(bot=fake_bot, user_data={}, application=fake_app)

        with patch.object(bot, "db", fake_db), patch.object(bot, "ADMIN_IDS", [1]):
            state = await bot.receive_broadcast(update, ctx)
            self.assertEqual(state, ConversationHandler.END)
            await asyncio.wait_for(started.wait(), timeout=1.0)
            self.assertEqual(len(bot._ACTIVE_BROADCAST_TASKS), 1)
            release.set()
            await asyncio.gather(*list(bot._ACTIVE_BROADCAST_TASKS))
        self.assertEqual(len(bot._ACTIVE_BROADCAST_TASKS), 0)
        fake_bot.copy_message.assert_awaited_once()

    async def test_broadcast_forward_mode_and_markup_error_fallback(self):
        src_msg = types.SimpleNamespace(chat_id=1, message_id=5)
        fake_bot = types.SimpleNamespace(
            forward_message=AsyncMock(),
            copy_message=AsyncMock(side_effect=[BadRequest("REPLY_MARKUP_INVALID"), None]),
        )
        ctx = types.SimpleNamespace(bot=fake_bot)
        st, err = await bot._deliver_broadcast_message(ctx, src_msg, 10, True, reply_markup=None, mode="forward")
        self.assertEqual((st, err), ("sent", ""))
        fake_bot.forward_message.assert_awaited_once()

        # Copy mode auto-retries without reply_markup when Telegram rejects buttons
        st2, err2 = await bot._deliver_broadcast_message(
            ctx, src_msg, 11, False, reply_markup=bot._broadcast_action_kb(), mode="copy",
        )
        self.assertEqual((st2, err2), ("sent", ""))
        self.assertEqual(fake_bot.copy_message.await_count, 2)
        self.assertNotIn("reply_markup", fake_bot.copy_message.await_args_list[1].kwargs)


class NewUserViewProfileAndBotApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_member_alert_has_view_profile_and_copy_id_buttons(self):
        photos = types.SimpleNamespace(total_count=0, photos=[])
        fake_bot = types.SimpleNamespace(
            get_user_profile_photos=AsyncMock(return_value=photos),
            send_photo=AsyncMock(),
            send_message=AsyncMock(),
        )
        ctx = types.SimpleNamespace(bot=fake_bot)
        user_with_uname = types.SimpleNamespace(id=77, first_name="Ravi", username="ravi_dev")
        fake_db = types.SimpleNamespace(get_setting=AsyncMock(return_value=""))
        with patch.object(bot, "ADMIN_IDS", [1]), patch.object(bot, "db", fake_db):
            await bot.notify_new_member(ctx, user_with_uname, 10)
        markup = fake_bot.send_message.await_args.kwargs["reply_markup"]
        self.assertEqual(markup.inline_keyboard[0][0].url, "https://t.me/ravi_dev")
        self.assertEqual(markup.inline_keyboard[1][0].callback_data, "adm_uinfo_77")
        copy_btn = markup.inline_keyboard[1][1]
        self.assertIsInstance(copy_btn.copy_text, CopyTextButton)
        # Copy buttons must NOT carry a premium custom emoji icon
        self.assertIsNone(copy_btn.icon_custom_emoji_id)

    async def test_start_animation_streams_frames_and_has_no_ai_wording(self):
        fake_bot = types.SimpleNamespace(send_message_draft=AsyncMock(return_value=True))
        with patch.object(bot.asyncio, "sleep", new=AsyncMock()):
            await bot._play_start_animation(fake_bot, 42, is_new=True)
        self.assertEqual(fake_bot.send_message_draft.await_count, 2)
        final_text = fake_bot.send_message_draft.await_args_list[-1].kwargs["text"]
        self.assertIn("Hey, Welcome to Hack Store", final_text)
        self.assertNotIn("AI", final_text)
        self.assertNotIn("▰", final_text)
        # All frames reuse the same non-zero draft_id so Telegram morphs smoothly in place
        ids = {call.kwargs["draft_id"] for call in fake_bot.send_message_draft.await_args_list}
        self.assertEqual(len(ids), 1)
        self.assertGreater(next(iter(ids)), 0)
        welcome = bot._welcome_text(150.0, first_name="Ravi", user_id=8063392786)
        self.assertIn("Welcome, Ravi", welcome)
        self.assertIn("User ID:</b> <code>8063392786</code>", welcome)
        self.assertIn("STORE HIGHLIGHTS", welcome)
        self.assertIn("Tap Shop Now to Start!", welcome)
        self.assertNotIn("AI", welcome)
        kb = bot.main_menu_kb().inline_keyboard
        self.assertEqual(kb[0][0].text, "Shop Now")
        self.assertEqual(kb[0][0].style, "primary")
        self.assertEqual(kb[2][0].style, "success")
        self.assertEqual(kb[4][0].style, "danger")

    def test_no_copy_button_uses_premium_custom_emoji(self):
        import re
        src = inspect.getsource(bot)
        for m in re.finditer(r"InlineKeyboardButton\([^)]*copy_text=[^)]*\)", src, flags=re.DOTALL):
            self.assertNotIn("icon_custom_emoji_id", m.group(0), f"Found custom emoji on copy button: {m.group(0)}")

    async def test_referral_share_has_no_raw_html_no_duplicate_url_and_inline_button(self):
        from urllib.parse import unquote
        fake_bot = types.SimpleNamespace(get_me=AsyncMock(return_value=types.SimpleNamespace(username="TEST_SHOP_BOT")))
        fake_db = types.SimpleNamespace(
            get_setting=AsyncMock(return_value="0"),
            add_user=AsyncMock(),
            get_user=AsyncMock(return_value={"is_banned": 0, "total_referrals": 3, "referral_earnings": 5000}),
        )
        msg = types.SimpleNamespace(chat_id=42)
        query = types.SimpleNamespace(data="user_referral", answer=AsyncMock(), from_user=types.SimpleNamespace(id=42), message=msg)
        update = types.SimpleNamespace(callback_query=query, effective_user=types.SimpleNamespace(id=42, username="u", first_name="U"), effective_message=msg)
        ctx = types.SimpleNamespace(bot=fake_bot, user_data={})
        with patch.object(bot, "db", fake_db), patch.object(bot, "ADMIN_IDS", []), \
                patch.object(bot, "_CACHED_BOT_USERNAME", None), \
                patch.object(bot, "safe_edit_text", new_callable=AsyncMock) as edit:
            await bot.handle_user_callbacks(update, ctx)
        markup = edit.await_args.args[3]
        inline_btn = markup.inline_keyboard[0][0]
        share_btn = markup.inline_keyboard[1][0]
        self.assertEqual(inline_btn.switch_inline_query, "ref_42")
        decoded_share = unquote(share_btn.url)
        self.assertNotIn("<tg-emoji", decoded_share)
        self.assertEqual(decoded_share.count("https://t.me/TEST_SHOP_BOT?start=ref_42"), 1)

        # Inline query handler replies with clean card + Open Store button
        iq = types.SimpleNamespace(query="ref_42", from_user=types.SimpleNamespace(id=42), answer=AsyncMock())
        with patch.object(bot, "_CACHED_BOT_USERNAME", "TEST_SHOP_BOT"):
            await bot.handle_inline_query(types.SimpleNamespace(inline_query=iq), ctx)
        results = iq.answer.await_args.args[0]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].reply_markup.inline_keyboard[0][0].text, "Open Store")
        self.assertEqual(results[0].reply_markup.inline_keyboard[0][0].url, "https://t.me/TEST_SHOP_BOT?start=ref_42")

    async def test_new_member_alert_falls_back_on_privacy_restricted_url(self):
        photos = types.SimpleNamespace(total_count=0, photos=[])
        fake_bot = types.SimpleNamespace(
            get_user_profile_photos=AsyncMock(return_value=photos),
            send_photo=AsyncMock(),
            send_message=AsyncMock(side_effect=[BadRequest("Button_user_privacy_restricted"), None]),
        )
        ctx = types.SimpleNamespace(bot=fake_bot)
        user_no_uname = types.SimpleNamespace(id=88, first_name="Private", username=None)
        fake_db = types.SimpleNamespace(get_setting=AsyncMock(return_value=""))
        with patch.object(bot, "ADMIN_IDS", [1]), patch.object(bot, "db", fake_db):
            await bot.notify_new_member(ctx, user_no_uname, 11)
        second_markup = fake_bot.send_message.await_args_list[1].kwargs["reply_markup"]
        self.assertIsNone(second_markup.inline_keyboard[0][0].url)
        self.assertEqual(second_markup.inline_keyboard[0][0].callback_data, "adm_uinfo_88")

    async def test_safe_edit_screen_edits_media_and_link_preview_in_place(self):
        # 1. Media -> Media uses edit_message_media in place (NO delete!)
        media_msg = types.SimpleNamespace(chat_id=42, photo=[object()], video=None, animation=None, document=None, delete=AsyncMock())
        q_media = types.SimpleNamespace(message=media_msg, edit_message_media=AsyncMock(), edit_message_text=AsyncMock())
        upd_media = types.SimpleNamespace(callback_query=q_media)
        ctx = types.SimpleNamespace(bot=types.SimpleNamespace(send_message=AsyncMock(), send_video=AsyncMock()))
        await bot.safe_edit_screen(upd_media, ctx, "<b>Demo</b>", None, media_url="vid_9", media_type="video")
        q_media.edit_message_media.assert_awaited_once()
        media_msg.delete.assert_not_awaited()
        ctx.bot.send_video.assert_not_awaited()

        # 2. Text -> Link Preview uses edit_message_text in place (NO delete!)
        text_msg = types.SimpleNamespace(chat_id=42, photo=None, video=None, animation=None, document=None, delete=AsyncMock())
        q_text = types.SimpleNamespace(message=text_msg, edit_message_media=AsyncMock(), edit_message_text=AsyncMock())
        upd_text = types.SimpleNamespace(callback_query=q_text)
        await bot.safe_edit_screen(upd_text, ctx, "<b>Welcome</b>", None, media_url="https://t.me/ch/1", media_type="link")
        q_text.edit_message_text.assert_awaited_once()
        text_msg.delete.assert_not_awaited()
        kw = q_text.edit_message_text.await_args.kwargs
        self.assertTrue(kw["text"].startswith('<a href="https://t.me/ch/1">\u200b</a>'))
        self.assertTrue(kw["link_preview_options"].show_above_text)
        self.assertTrue(kw["link_preview_options"].prefer_large_media)

    def test_all_new_states_and_handlers_registered_and_no_invalid_style(self):
        src = inspect.getsource(bot)
        self.assertNotIn('style="default"', src)
        self.assertNotIn("ce('calendar')", src)
        for token in (
            "WAIT_FOR_PROD_CAT:",
            "WAIT_FOR_PROD_MEDIA:",
            "WAIT_FOR_START_MEDIA:",
            "WAIT_FOR_PROD_EMOJI:",
            "WAIT_FOR_PROD_DEMO:",
            "WAIT_FOR_PROD_APK:",
            "WAIT_FOR_SETUP_VIDEO:",
            "WAIT_FOR_SETUP_CAPTION:",
            "prod_demo_|",
            "buy_cat_ios",
            "buy_cat_pc",
            ".concurrent_updates(64)",
        ):
            self.assertIn(token, src)
        self.assertEqual(src.count('elif data == "admin_resellers":'), 1)


if __name__ == "__main__":
    unittest.main()
