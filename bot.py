#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Hack Store Telegram Bot — MongoDB + Render edition.
Payment: FamPay SDK (PaymentManager) for UPI QR + Gmail IMAP verification.
"""

import asyncio
import base64
import hashlib
import html
import io
import json
import logging
import math
import os
import re
import signal
import threading
import time
import traceback
import uuid
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import wraps
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

from cryptography.fernet import Fernet, InvalidToken
from pymongo import ReturnDocument, timeout as mongo_timeout
from pymongo.errors import DuplicateKeyError, PyMongoError
import razorpay_checkout
import panel_api_client

from telegram import (
    Update,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputMediaAnimation,
    InputMediaPhoto,
    InputMediaVideo,
    InputTextMessageContent,
    LinkPreviewOptions,
    MenuButtonWebApp,
    WebAppInfo,
)
import mini_app_api
from telegram.constants import ParseMode, ChatAction
from telegram.error import BadRequest, Conflict, Forbidden, NetworkError, RetryAfter, TelegramError
import warnings
try:
    from telegram.warnings import PTBUserWarning
    warnings.filterwarnings("ignore", message=r"If 'per_message=False'", category=PTBUserWarning)
except Exception:
    pass
from telegram.request import HTTPXRequest
from telegram.ext import (
    Application,
    ExtBot,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    filters,
    ConversationHandler,
)

from config import BOT_TOKEN, ADMIN_IDS
from database import DatabaseManager

logger = logging.getLogger(__name__)

# ── FamPay Payment SDK ──────────────────────────────────────────────────────
import sys
_sdk_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "payment_template")
if os.path.isdir(_sdk_dir) and _sdk_dir not in sys.path:
    sys.path.insert(0, os.path.dirname(_sdk_dir))

try:
    from payment_template import PaymentManager
    from payment_template.config import AppConfig
    from payment_template.gmail import GmailService
    from payment_template.exceptions import ConfigurationError, GmailError
    _PM_AVAILABLE = True
except ImportError as _pm_imp_err:
    _PM_AVAILABLE = False
    logger.warning(f"payment_template SDK not available: {_pm_imp_err} — payment features disabled.")

_pm_singleton = None
_pm_config_key = None
_pm_last_error = ""

def _payment_cipher():
    # Reuses the bot's existing deployment secret, so setup needs no new env
    # variable. Reconnect Gmail after rotating BOT_TOKEN.
    key = hashlib.sha256(("hack-store-payment-settings::" + BOT_TOKEN).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


async def _payment_settings():
    """Database settings take precedence; env remains a legacy fallback."""
    upi = await db.get_setting("upi_id", "")
    payee = await db.get_setting("global_brand_name", "")
    mailbox = await db.get_setting("payment_imap_mailbox", "")
    account = await db.get_setting("payment_gmail", None)
    razorpay_account = await db.get_setting("razorpay_credentials", None)
    gateway = await db.get_setting("payment_gateway", "fam")
    error = ""
    if account is None:
        username = os.getenv("IMAP_USERNAME", "").strip()
        password = re.sub(r"\s+", "", os.getenv("IMAP_APP_PASSWORD", ""))
    else:
        username = account.get("username", "") if isinstance(account, dict) else ""
        try:
            password = _payment_cipher().decrypt(account["password_enc"].encode()).decode()
        except (InvalidToken, KeyError, TypeError, AttributeError, ValueError):
            password = ""
            error = "Saved Gmail credentials could not be opened. Use Connect / Change Gmail again."
    razorpay_key_id = ""
    razorpay_key_secret = ""
    razorpay_error = ""
    if isinstance(razorpay_account, dict):
        stored_key_id = razorpay_account.get("key_id")
        if isinstance(stored_key_id, str):
            razorpay_key_id = stored_key_id
        else:
            razorpay_error = "Saved Razorpay credentials are incomplete. Reconnect Razorpay."
        try:
            razorpay_key_secret = _payment_cipher().decrypt(
                razorpay_account["key_secret_enc"].encode()
            ).decode()
        except (InvalidToken, KeyError, TypeError, AttributeError, ValueError):
            razorpay_key_id = ""
            razorpay_error = "Saved Razorpay credentials could not be opened. Reconnect Razorpay."
    if gateway not in ("fam", "razorpay"):
        gateway = "fam"
    return {
        "upi_id": upi or os.getenv("DEFAULT_UPI_ID", "").strip(),
        "payee_name": payee or os.getenv("DEFAULT_PAYEE_NAME", "").strip() or "Hack Store",
        "payment_gateway": gateway,
        "imap_username": username,
        "imap_app_password": password,
        "imap_mailbox": mailbox or os.getenv("IMAP_MAILBOX", "INBOX").strip() or "INBOX",
        "credentials_error": error,
        "razorpay_key_id": razorpay_key_id,
        "razorpay_key_secret": razorpay_key_secret,
        "razorpay_credentials_error": razorpay_error,
    }


async def _active_payment_gateway():
    gateway = await db.get_setting("payment_gateway", "fam")
    return gateway if gateway in ("fam", "razorpay") else "fam"


def _payment_gmail_service(settings):
    # Mailbox testing is independent of QR setup: admins may connect Gmail
    # before configuring a UPI ID. Persistence fields are unused by Gmail.
    return GmailService(AppConfig(
        mongodb_uri="", db_name="", default_upi_id=settings["upi_id"],
        imap_username=settings["imap_username"],
        imap_app_password=settings["imap_app_password"],
        imap_mailbox=settings["imap_mailbox"],
        imap_host=os.getenv("IMAP_HOST", "imap.gmail.com").strip() or "imap.gmail.com",
        imap_port=int(os.getenv("IMAP_PORT", "993") or "993"),
    ))


async def _get_pm(*, settings=None):
    """Load the latest saved Gmail credentials for every payment operation."""
    global _pm_singleton, _pm_config_key, _pm_last_error
    if not _PM_AVAILABLE:
        _pm_last_error = "Payment SDK is unavailable. Check the installation."
        return None
    try:
        settings = settings if settings is not None else await _payment_settings()
        if settings["credentials_error"]:
            _pm_last_error = settings["credentials_error"]
            return None
        cfg = AppConfig.from_env(
            default_upi_id=settings["upi_id"],
            default_payee_name=settings["payee_name"],
            imap_username=settings["imap_username"],
            imap_app_password=settings["imap_app_password"],
            imap_mailbox=settings["imap_mailbox"],
        )
        _pm_last_error = ""
        if _pm_singleton is not None and cfg == _pm_config_key:
            return _pm_singleton
        manager = PaymentManager(config=cfg)
        if _pm_singleton is not None and (
            cfg.mongodb_uri == _pm_config_key.mongodb_uri
            and cfg.db_name == _pm_config_key.db_name
        ):
            # Reuse the same pool/indexes on a credential-only change. Existing
            # verification threads keep their original Gmail configuration.
            manager._repository = _pm_singleton._repository
        _pm_singleton, _pm_config_key = manager, cfg
        logger.info("PaymentManager SDK initialized successfully.")
        return _pm_singleton
    except ConfigurationError as exc:
        _pm_last_error = str(exc)
        return None
    except Exception as exc:
        _pm_last_error = "Unable to initialize payments. Test the connection or reconnect Gmail."
        logger.error("PaymentManager initialization failed (%s).", type(exc).__name__)
        return None

# ==============================================================================
# 0. SYSTEM INITIALIZATION & LOGGING
# ==============================================================================
warnings.filterwarnings("ignore", category=UserWarning, module="telegram.ext.ConversationHandler")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler()],
)


class TokenRedactingFormatter(logging.Formatter):
    def format(self, record):
        return super().format(record).replace(BOT_TOKEN, "[REDACTED]")


for _handler in logging.getLogger().handlers:
    _handler.setFormatter(TokenRedactingFormatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    ))
# HTTPX includes Telegram's token-bearing request URL in its normal INFO logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

RUNTIME_STATE = {"polling": "starting"}


def _webapp_url() -> str:
    """Return the HTTPS URL for the Telegram Mini App, or empty string if unset."""
    raw = (
        os.environ.get("WEBAPP_URL")
        or os.environ.get("MINI_APP_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")
        or ""
    ).strip().rstrip("/")
    if not raw or not raw.lower().startswith("https://"):
        return ""
    low = raw.lower()
    if low.endswith("/app") or low.endswith("/miniapp"):
        return raw
    return f"{raw}/app"


def _payment_settings_sync_for_api() -> dict:
    """Sync equivalent of _payment_settings() for HealthServer worker threads."""
    def _s(key, default=""):
        doc = db.db.settings.find_one({"_id": key})
        return doc["value"] if doc and doc.get("value") is not None else default

    upi = _s("upi_id", "")
    payee = _s("global_brand_name", "")
    mailbox = _s("payment_imap_mailbox", "")
    account = _s("payment_gmail", None)
    razorpay_account = _s("razorpay_credentials", None)
    gateway = _s("payment_gateway", "fam")
    error = ""
    if account is None:
        username = os.getenv("IMAP_USERNAME", "").strip()
        password = re.sub(r"\s+", "", os.getenv("IMAP_APP_PASSWORD", ""))
    else:
        username = account.get("username", "") if isinstance(account, dict) else ""
        try:
            password = _payment_cipher().decrypt(account["password_enc"].encode()).decode()
        except (InvalidToken, KeyError, TypeError, AttributeError, ValueError):
            password = ""
            error = "Saved Gmail credentials could not be opened."
    razorpay_key_id = ""
    razorpay_key_secret = ""
    razorpay_error = ""
    if isinstance(razorpay_account, dict):
        stored_key_id = razorpay_account.get("key_id")
        if isinstance(stored_key_id, str):
            razorpay_key_id = stored_key_id
        else:
            razorpay_error = "Saved Razorpay credentials are incomplete."
        try:
            razorpay_key_secret = _payment_cipher().decrypt(
                razorpay_account["key_secret_enc"].encode()
            ).decode()
        except (InvalidToken, KeyError, TypeError, AttributeError, ValueError):
            razorpay_key_id = ""
            razorpay_error = "Saved Razorpay credentials could not be opened."
    if gateway not in ("fam", "razorpay"):
        gateway = "fam"
    return {
        "upi_id": upi or os.getenv("DEFAULT_UPI_ID", "").strip(),
        "payee_name": payee or os.getenv("DEFAULT_PAYEE_NAME", "").strip() or "Hack Store",
        "payment_gateway": gateway,
        "imap_username": username,
        "imap_app_password": password,
        "imap_mailbox": mailbox or os.getenv("IMAP_MAILBOX", "INBOX").strip() or "INBOX",
        "credentials_error": error,
        "razorpay_key_id": razorpay_key_id,
        "razorpay_key_secret": razorpay_key_secret,
        "razorpay_credentials_error": razorpay_error,
    }


def _get_pm_sync_for_api(settings: dict):
    """Sync PaymentManager factory for Mini App API worker threads."""
    global _pm_singleton, _pm_config_key
    if not _PM_AVAILABLE or settings.get("credentials_error"):
        return None
    try:
        cfg = AppConfig.from_env(
            default_upi_id=settings["upi_id"],
            default_payee_name=settings["payee_name"],
            imap_username=settings["imap_username"],
            imap_app_password=settings["imap_app_password"],
            imap_mailbox=settings["imap_mailbox"],
        )
        if _pm_singleton is not None and cfg == _pm_config_key:
            return _pm_singleton
        manager = PaymentManager(config=cfg)
        if _pm_singleton is not None and (
            cfg.mongodb_uri == _pm_config_key.mongodb_uri
            and cfg.db_name == _pm_config_key.db_name
        ):
            manager._repository = _pm_singleton._repository
        _pm_singleton, _pm_config_key = manager, cfg
        return _pm_singleton
    except Exception as exc:
        logger.warning("Mini App PaymentManager init failed (%s).", type(exc).__name__)
        return None


def _panel_api_settings_sync() -> dict:
    """Sync loader for encrypted Panel API (AnixMods) credentials + env fallback."""
    doc = db.db.settings.find_one({"_id": "panel_api_credentials"})
    stored = doc.get("value") if doc and isinstance(doc.get("value"), dict) else None
    base_url = panel_api_client.normalize_base_url(
        (stored or {}).get("base_url") or os.getenv("PANEL_API_BASE", "")
    )
    api_key = ""
    err = ""
    if stored is None:
        api_key = os.getenv("PANEL_API_KEY", "").strip()
    else:
        try:
            enc = stored.get("api_key_enc")
            if enc:
                api_key = _payment_cipher().decrypt(enc.encode()).decode().strip()
        except (InvalidToken, KeyError, TypeError, AttributeError, ValueError):
            api_key = ""
            err = "Saved Panel API key could not be decrypted. Reconnect it."
    return {"base_url": base_url, "api_key": api_key, "error": err}


async def _panel_api_settings() -> dict:
    stored = await db.get_setting("panel_api_credentials", None)
    base_url = panel_api_client.normalize_base_url(
        (stored.get("base_url") if isinstance(stored, dict) else None)
        or os.getenv("PANEL_API_BASE", "")
    )
    api_key = ""
    err = ""
    if not isinstance(stored, dict):
        api_key = os.getenv("PANEL_API_KEY", "").strip()
    else:
        try:
            enc = stored.get("api_key_enc")
            if enc:
                api_key = _payment_cipher().decrypt(enc.encode()).decode().strip()
        except (InvalidToken, KeyError, TypeError, AttributeError, ValueError):
            api_key = ""
            err = "Saved Panel API key could not be decrypted. Reconnect it."
    return {"base_url": base_url, "api_key": api_key, "error": err}


async def _fulfill_plan_key(user_id: int, plan_id: int, amount_paise: int | None = None):
    """Try local manual stock first; fall back to AnixMods API auto-generation if linked."""
    ok, msg, info = await db.purchase_key_automated(user_id, plan_id)
    if ok:
        return True, msg, info
    plan = await db.get_plan(plan_id)
    if not plan or not plan.get("api_enabled") or not plan.get("api_product_id"):
        return ok, msg, info
    cfg = await _panel_api_settings()
    if cfg["error"] or not cfg["api_key"]:
        return False, "Auto Key API is not configured. Contact admin.", {}
    try:
        keys = await asyncio.to_thread(
            panel_api_client.generate_keys,
            cfg["base_url"],
            cfg["api_key"],
            plan["api_product_id"],
            1,
        )
    except panel_api_client.PanelInsufficientBalanceError:
        return False, "Auto Key API balance is low. Contact admin.", {}
    except panel_api_client.PanelOutOfStockError:
        return False, "Remote API product is out of stock.", {}
    except panel_api_client.PanelAuthError:
        return False, "Auto Key API authentication failed. Contact admin.", {}
    except panel_api_client.PanelAPIError as exc:
        return False, f"Auto Key API error: {exc}", {}
    record = await db.record_api_key_purchase(
        user_id,
        plan_id,
        keys[0],
        amount_paise=amount_paise,
        api_product_id=str(plan["api_product_id"]),
    )
    return True, "Success", record


def _panel_api_menu_kb(has_key: bool) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            "Change API Key" if has_key else "Connect API Key",
            callback_data="adm_set_panel_api_key",
            icon_custom_emoji_id=EMOJIS["key"][1],
            style="success",
        )],
        [InlineKeyboardButton(
            "Change Base URL",
            callback_data="adm_set_panel_api_base",
            icon_custom_emoji_id=EMOJIS["link"][1],
            style="primary",
        )],
    ]
    if has_key:
        rows.append([
            InlineKeyboardButton("Check Balance", callback_data="adm_panel_api_bal", icon_custom_emoji_id=EMOJIS["money"][1], style="primary"),
            InlineKeyboardButton("API Catalog", callback_data="adm_panel_api_cat_0", icon_custom_emoji_id=EMOJIS["bag"][1], style="primary"),
        ])
        rows.append([
            InlineKeyboardButton("Remove API Key", callback_data="adm_clear_panel_api", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger"),
        ])
    rows.append([InlineKeyboardButton("Back", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
    return InlineKeyboardMarkup(rows)


async def _render_panel_api_screen(update: Update, context: ContextTypes.DEFAULT_TYPE, note: str = "", force_balance: bool = False):
    cfg = await _panel_api_settings()
    has_key = bool(cfg["api_key"]) and not cfg["error"]
    bal_line = "<i>Not connected</i>"
    if has_key:
        try:
            bal = await asyncio.to_thread(
                panel_api_client.fetch_balance, cfg["base_url"], cfg["api_key"], use_cache=not force_balance
            )
            bal_line = f"<code>${html.escape(str(bal))}</code>"
        except Exception as exc:
            bal_line = f"<i>Check failed ({html.escape(type(exc).__name__)})</i>"
    elif cfg["error"]:
        bal_line = f"<i>{html.escape(cfg['error'])}</i>"
    note_block = f"\n\n{ce('sparkle')} <i>{html.escape(note)}</i>" if note else ""
    text = (
        f"<blockquote><b>{ce('rocket')} AUTO KEY API (RESELLER)</b></blockquote>\n\n"
        f"<b>Status:</b> {'Connected ' + ce('success') if has_key else 'Not Connected ' + ce('fail')}\n"
        f"<b>Base URL:</b> <code>{html.escape(cfg['base_url'])}</code>\n"
        f"<b>API Balance:</b> {bal_line}\n\n"
        f"<i>Link any plan under Products → Manage Plans → Link API to generate keys automatically when local stock is 0!</i>"
        f"{note_block}"
    )
    await safe_edit_text(update, context, text, _panel_api_menu_kb(has_key))


async def _render_api_catalog_picker(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    page: int = 0,
    link_plan_id: int | None = None,
    force_refresh: bool = False,
):
    cfg = await _panel_api_settings()
    if cfg["error"] or not cfg["api_key"]:
        await safe_edit_text(
            update, context,
            f"<blockquote>{ce('warning')} Connect your Panel API key first under Auto Key API.</blockquote>",
            back_kb("adm_panel_api" if link_plan_id is None else f"adm_link_api_{link_plan_id}"),
        )
        return
    try:
        items = await asyncio.to_thread(
            panel_api_client.fetch_catalog, cfg["base_url"], cfg["api_key"], use_cache=not force_refresh
        )
    except Exception as exc:
        await safe_edit_text(
            update, context,
            f"<blockquote>{ce('fail')} Could not load API catalog: {html.escape(str(exc))}</blockquote>",
            back_kb("adm_panel_api" if link_plan_id is None else f"adm_link_api_{link_plan_id}"),
        )
        return
    if not items:
        await safe_edit_text(
            update, context,
            f"<blockquote>{ce('warning')} API catalog returned no products.</blockquote>",
            back_kb("adm_panel_api" if link_plan_id is None else f"adm_link_api_{link_plan_id}"),
        )
        return

    per_page = 6
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = items[page * per_page:(page + 1) * per_page]

    lines = [
        f"<blockquote><b>{ce('bag')} API CATALOG ({page + 1}/{total_pages}) · {len(items)} items</b></blockquote>\n"
    ]
    buttons = []
    for it in chunk:
        st_icon = ce("success") if it["in_stock"] else ce("fail")
        dur_txt = it.get("duration") or "Duration N/A"
        price_txt = f"${it['price']}" if it.get("price") else "Price N/A"
        stock_txt = it.get("stock") or ("In Stock" if it["in_stock"] else "Out")
        cat_txt = f" · {it['category']}" if it.get("category") else ""
        lines.append(
            f"{st_icon} <b>{html.escape(it['name'][:44])}</b>\n"
            f"   <code>#{html.escape(it['id'])} · {html.escape(dur_txt)} · {html.escape(price_txt)} · Stock: {html.escape(stock_txt)}{html.escape(cat_txt)}</code>"
        )
        if link_plan_id is not None:
            btn_lbl = f"{it['name'][:18]} · {dur_txt[:10]} · {price_txt}"
            buttons.append([InlineKeyboardButton(
                btn_lbl[:60],
                callback_data=f"adm_set_plan_api_{link_plan_id}_{it['id']}",
                style="success" if it["in_stock"] else "danger",
            )])

    prefix = f"adm_pick_api_{link_plan_id}" if link_plan_id is not None else "adm_panel_api_cat"
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("Prev", callback_data=f"{prefix}_{page - 1}", icon_custom_emoji_id=EMOJIS["left"][1]))
        nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data=f"{prefix}_{page}"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("Next", callback_data=f"{prefix}_{page + 1}", icon_custom_emoji_id=EMOJIS["right"][1]))
        buttons.append(nav)

    buttons.append([InlineKeyboardButton("Refresh Catalog", callback_data=f"{prefix}_{page}_r", icon_custom_emoji_id=EMOJIS["refresh"][1], style="primary")])
    back_cb = f"adm_link_api_{link_plan_id}" if link_plan_id is not None else "adm_panel_api"
    buttons.append([InlineKeyboardButton("Back", callback_data=back_cb, icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
    await safe_edit_text(update, context, "\n".join(lines), InlineKeyboardMarkup(buttons))


class HealthServer:
    """Render liveness endpoint + Telegram Mini App server."""

    def __init__(self, port):
        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(45)

            def _handle_mini_app(self) -> bool:
                try:
                    return mini_app_api.handle_http_request(
                        self,
                        mongo_db=db.db,
                        bot_token=BOT_TOKEN,
                        admin_ids=ADMIN_IDS,
                        bot_username_getter=lambda: _CACHED_BOT_USERNAME or "",
                        payment_settings_getter=_payment_settings_sync_for_api,
                        pm_getter=_get_pm_sync_for_api,
                        rzp_module=razorpay_checkout,
                        custom_emojis_getter=lambda: EMOJIS,
                        panel_api_settings_getter=_panel_api_settings_sync,
                    )
                except Exception as exc:
                    logger.warning("Mini App request error: %s", type(exc).__name__)
                    self.send_error(500)
                    return True

            def do_GET(self):
                path = self.path.partition("?")[0]
                if path == "/ping":
                    body = b"ok"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", "2")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(body)
                    return
                if path not in ("/", "/healthz", "/readyz"):
                    if self._handle_mini_app():
                        return
                    self.send_error(404)
                    return
                state = RUNTIME_STATE["polling"]
                # A standby instance must pass Render's liveness check so
                # Render can retire the old instance and release its lease.
                ready = state == "active" if path == "/readyz" else state not in ("failed", "stopping")
                body = json.dumps({"status": "ok" if ready else "unavailable", "polling": state}).encode()
                self.send_response(200 if ready else 503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def do_POST(self):
                if self._handle_mini_app():
                    return
                self.send_error(404)

            do_PATCH = do_POST
            do_DELETE = do_POST
            do_PUT = do_POST
            do_HEAD = do_GET

            def log_message(self, format, *args):
                pass

        self.server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.2}, daemon=True,
        )

    def __enter__(self):
        self.thread.start()
        logger.info("Health endpoint listening on 0.0.0.0:%s", self.server.server_port)
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


@contextmanager
def health_endpoint():
    port = os.environ.get("PORT")
    if not port:
        yield  # Worker/local deployments need no HTTP port.
        return
    port = int(port)
    if not 1 <= port <= 65535:
        raise ValueError("PORT must be between 1 and 65535.")
    with HealthServer(port) as server:
        yield server


class PollingLeaseLost(TelegramError):
    """This instance must stop polling until it owns the database lease."""


class PollingLease:
    """One expiring Mongo document per bot ID coordinates updated instances."""

    def __init__(self, collection, bot_id, ttl_seconds=120):
        self.collection = collection
        self.key = f"telegram-poller:{bot_id}"
        self.owner = uuid.uuid4().hex
        # Longer than the 10-second Telegram long poll and request timeouts.
        self.ttl = timedelta(seconds=ttl_seconds)

    def acquire(self):
        now = datetime.now(timezone.utc)
        try:
            with mongo_timeout(5):
                record = self.collection.find_one_and_update(
                    {"_id": self.key, "$or": [
                        {"owner": self.owner}, {"expires_at": {"$lte": now}},
                    ]},
                    {"$set": {"owner": self.owner, "expires_at": now + self.ttl}},
                    upsert=True, return_document=ReturnDocument.AFTER,
                )
            return record["owner"] == self.owner
        except DuplicateKeyError:
            # The unique _id belongs to a live owner. Wait rather than poll.
            return False

    def renew(self):
        now = datetime.now(timezone.utc)
        last_err = None
        for attempt in range(2):
            try:
                with mongo_timeout(5):
                    result = self.collection.update_one(
                        {"_id": self.key, "owner": self.owner, "expires_at": {"$gt": now}},
                        {"$set": {"expires_at": now + self.ttl}},
                    )
                return result.matched_count == 1
            except PyMongoError as exc:
                last_err = exc
                if attempt == 0:
                    time.sleep(0.6)
        raise last_err

    def release(self):
        with mongo_timeout(5):
            self.collection.delete_one({"_id": self.key, "owner": self.owner})


class SinglePollerBot(ExtBot):
    """Check ownership before every getUpdates call, including shutdown."""

    __slots__ = ("_polling_lease",)

    def __init__(self, token, polling_lease, **kwargs):
        kwargs.setdefault("request", HTTPXRequest(
            connection_pool_size=24,
            read_timeout=12.0,
            write_timeout=12.0,
            connect_timeout=8.0,
            pool_timeout=8.0,
        ))
        kwargs.setdefault("get_updates_request", HTTPXRequest(
            connection_pool_size=4,
            read_timeout=30.0,
            write_timeout=15.0,
            connect_timeout=10.0,
            pool_timeout=10.0,
        ))
        super().__init__(token=token, **kwargs)
        object.__setattr__(self, "_polling_lease", polling_lease)

    async def get_updates(self, *args, **kwargs):
        try:
            owned = await asyncio.to_thread(self._polling_lease.renew)
        except PyMongoError as exc:
            raise PollingLeaseLost("Unable to renew polling ownership.") from exc
        if not owned:
            raise PollingLeaseLost("Polling ownership expired or moved to another instance.")
        updates = await super().get_updates(*args, **kwargs)
        RUNTIME_STATE["polling"] = "active"
        return updates


def wait_for_shutdown(seconds, stop_event):
    """Honor Render SIGTERM while waiting for ownership or retrying."""
    previous = {}
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, lambda *_: stop_event.set())
        return stop_event.wait(seconds)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)

# ==============================================================================
# 1. CUSTOM EMOJI MAP & HELPERS
# ==============================================================================
EMOJIS = {
    "store": ("🏪", "5920332557466997677"),
    "money": ("💰", "6089104607328342288"),
    "key": ("🔓", "5465443379917629504"),
    "stock": ("📦", "5884479287171485878"),
    "contact": ("📞", "6093587384954262033"),
    "admin": ("👑", "6195222374355311655"),
    "success": ("✅", "5316827280863934685"),
    "fail": ("❌", "4958526153955476488"),
    "warning": ("⚠️", "5447644880824181073"),
    "star": ("⭐️", "4994896443824145756"),
    "user": ("👤", "5316992572680320646"),
    "name_icon": ("👤", "5884366771913233289"),
    "link": ("🔗", "5316612764427367709"),
    "line": ("〰️", "5370897861103854382"),
    "cart": ("🛒", "5226656353744862682"),
    "rocket": ("🚀", "5316571734604790521"),
    "globe": ("🌐", "4956560549287560231"),
    "ticket": ("🎫", "5418010521309815154"),
    "sparkle": ("✨", "5325547803936572038"),
    "game": ("🎮", "5316728625465146646"),
    "card": ("💳", "6122745612984127728"),
    "time": ("⌛️", "5454415424319931791"),
    "search": ("🔍", "4958587679361991667"),
    "stats": ("📊", "4958506272551863292"),
    "bag": ("🛍", "5456343263340405032"),
    "settings": ("⚙️", "5316832430529722441"),
    "edit": ("✍️", "5197269100878907942"),
    "broadcast": ("📣", "4981464925743351837"),
    "bell": ("🔔", "6093852083788715042"),
    "gift": ("🎁", "6158727972816687974"),
    "trophy": ("🏆", "6124897773851513665"),
    "books": ("📚", "5373098009640836781"),
    "promo": ("🎟", "5377599075237502153"),
    "mobile": ("📱", "5260377786958227390"),
    "disk": ("📀", "5462956611033117422"),
    "tools": ("🛠", "5462921117423384478"),
    "angry": ("😡", "5240408207666455054"),
    "memo": ("📝", "5346077597287589711"),
    "pencil": ("✏️", "5395444784611480792"),
    "poop": ("💩", "6307831155521494118"),
    "dove": ("🕊️", "5316740183222140641"),
    "gold1": ("🥇", "5440539497383087970"),
    "gold2": ("🥇", "6195196054795721892"),
    "silver": ("🥈", "6192572461138057389"),
    "bronze": ("🥉", "6192885190591780669"),
    "medal": ("🏅", "5334644364280866007"),
    "shield": ("🛡", "5895483165182529286"),
    "fire": ("🔥", "6086954744268460848"),
    "apple": ("🍏", "5775870512127283512"),
    "siren": ("🚨", "5395695537687123235"),
    "loop": ("🔁", "6030657343744644592"),
    "back": ("🔙", "5253997076169115797"),
    "left": ("◀️", "5440509136259267820"),
    "right": ("➡️", "4956282853882069908"),
    "plus": ("➕", "4956507094124594921"),
    "refresh": ("🔄", "5769248574499983619"),
    "chat": ("💬", "6095865895169560113"),
    "outbox": ("📤", "6039573425268201570"),
    "down": ("👇", "6174939726307399019"),
    "1": ("1️⃣", "5316544002000958685"),
    "2": ("2️⃣", "5316673387890751150"),
    "3": ("3️⃣", "5316702039617583319"),
    "4": ("4️⃣", "5316540608976798560"),
    "pay": ("💸", "5433980745782759643"),
    "session": ("🔐", "5465443379917629504"),
    "pending": ("🕐", "5454415424319931791"),
}


def ce(name: str) -> str:
    if name in EMOJIS:
        fallback, em_id = EMOJIS[name]
        return f'<tg-emoji emoji-id="{em_id}">{fallback}</tg-emoji>'
    return "✨"


def ce_button(name: str) -> str:
    if name in EMOJIS:
        return EMOJIS[name][0]
    return "✨"


def get_line(n: int = 10) -> str:
    return ce("line") * min(max(int(n), 6), 14)


# Standard Telegram Bot API message effects (supported in private chats)
EFFECT_PARTY = "5046509860389126442"      # 🎉
EFFECT_FIRE = "5104841245755180586"       # 🔥
EFFECT_HEART = "5044134455711629726"      # ❤️
EFFECT_THUMBS_UP = "5107584321108051014"  # 👍

VALID_FILE_MEDIA_TYPES = ("photo", "video", "animation")
VALID_MEDIA_TYPES = ("photo", "video", "animation", "link")
VALID_PRODUCT_TYPES = ("root", "nonroot", "ios", "pc", "both")
TELEGRAM_CAPTION_LIMIT = 1024
INVISIBLE_LINK_CHAR = "\u200b"  # Zero-width space for invisible preview links
_URL_REGEX = re.compile(r"https?://[^\s<>'\"`]+", re.IGNORECASE)

CATEGORY_META = {
    "root": {"label": "Root Only", "short": "ROOT", "btn": "Root", "emoji": "shield"},
    "nonroot": {"label": "Non-Root Only", "short": "NON-ROOT", "btn": "Non-Root", "emoji": "mobile"},
    "ios": {"label": "iOS Only", "short": "IOS", "btn": "iOS", "emoji": "apple"},
    "pc": {"label": "PC Only", "short": "PC", "btn": "PC", "emoji": "globe"},
    "both": {"label": "All Devices (Universal)", "short": "ALL", "btn": "All Devices", "emoji": "sparkle"},
}


def _normalize_prod_cat(p_type) -> str:
    raw = str(p_type or "").strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    if raw == "root":
        return "root"
    if raw == "nonroot":
        return "nonroot"
    if raw in ("ios", "iphone", "ipad", "apple"):
        return "ios"
    if raw in ("pc", "windows", "desktop", "emulator"):
        return "pc"
    return "both"


def _category_label(p_type) -> str:
    raw = str(p_type or "").strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    if raw in ("ios", "iphone", "ipad", "apple"):
        return CATEGORY_META["ios"]["label"]
    if raw in ("pc", "windows", "desktop", "emulator"):
        return CATEGORY_META["pc"]["label"]
    if raw in CATEGORY_META:
        return CATEGORY_META[raw]["label"]
    return "Not Set (Legacy)"


def _category_badge(p_type) -> str:
    return CATEGORY_META.get(_normalize_prod_cat(p_type), CATEGORY_META["both"])["short"]


def _category_title(p_type) -> str:
    return CATEGORY_META.get(_normalize_prod_cat(p_type), CATEGORY_META["both"])["btn"].upper()


def _category_emoji_key(p_type) -> str:
    return CATEGORY_META.get(_normalize_prod_cat(p_type), CATEGORY_META["both"])["emoji"]


def _is_valid_http_url(url) -> bool:
    if not url:
        return False
    u = str(url).strip()
    return u.startswith(("https://", "http://")) and " " not in u and "YOUR_" not in u.upper() and "Link not set" not in u


def _extract_custom_emoji(msg):
    """Extract (custom_emoji_id, fallback_char) from a Telegram message.

    Admins can simply send a Telegram Premium custom emoji straight into chat,
    paste its numeric ID, or send a normal unicode emoji.
    """
    if not msg:
        return None, None
    text = getattr(msg, "text", None) or ""
    entities = getattr(msg, "entities", None) or []
    for ent in entities:
        if getattr(ent, "type", None) == "custom_emoji" and getattr(ent, "custom_emoji_id", None):
            offset = int(getattr(ent, "offset", 0) or 0)
            length = int(getattr(ent, "length", 0) or 0)
            utf16 = text.encode("utf-16-le")
            try:
                fallback = utf16[offset * 2:(offset + length) * 2].decode("utf-16-le")
            except Exception:
                fallback = "✨"
            return str(ent.custom_emoji_id), (fallback or "✨")
    stripped = text.strip()
    if stripped.isdigit() and 10 <= len(stripped) <= 25:
        return stripped, "✨"
    if stripped and len(stripped) <= 8:
        return None, stripped
    return None, None


def _prod_emoji_preview(p: dict) -> str:
    em_id = p.get("emoji_id")
    fb = p.get("emoji_fallback") or "✨"
    if em_id:
        return f'<tg-emoji emoji-id="{html.escape(str(em_id))}">{html.escape(str(fb))}</tg-emoji> (Custom)'
    if p.get("emoji_fallback"):
        return f"{html.escape(str(fb))} (Standard)"
    return "Default"


def _prod_button(p: dict, callback_data: str, *, label_override: str = None, style: str = "primary") -> InlineKeyboardButton:
    """Build a buy/list button honoring the admin's custom premium emoji."""
    base_name = label_override if label_override is not None else str(p.get("name") or "Panel")
    em_id = p.get("emoji_id")
    em_fb = p.get("emoji_fallback")
    if em_id:
        return InlineKeyboardButton(
            base_name,
            callback_data=callback_data,
            icon_custom_emoji_id=str(em_id),
            style=style,
        )
    if em_fb:
        return InlineKeyboardButton(
            f"{em_fb} {base_name}",
            callback_data=callback_data,
            style=style,
        )
    default_key = _category_emoji_key(p.get("type"))
    return InlineKeyboardButton(
        base_name,
        callback_data=callback_data,
        icon_custom_emoji_id=EMOJIS.get(default_key, EMOJIS["game"])[1],
        style=style,
    )


def _is_valid_media(media_url, media_type) -> bool:
    if not media_url or not media_type:
        return False
    m_url = str(media_url).strip()
    m_type = str(media_type).strip().lower()
    if m_type not in VALID_MEDIA_TYPES:
        return False
    return m_url.lower() not in ("", "0", "none", "null")


def _media_label(media_url, media_type) -> str:
    if not _is_valid_media(media_url, media_type):
        return "Not Set"
    return {
        "photo": "Image (Photo)",
        "video": "Video",
        "animation": "Animation (GIF)",
        "link": "Rich Preview Link",
    }.get(str(media_type).strip().lower(), "Set")


def _visible_html_len(text: str) -> int:
    """Measure visible character count (matching Telegram's caption limit)."""
    if not text:
        return 0
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def _extract_first_url(raw_text: str):
    if not raw_text:
        return None
    match = _URL_REGEX.search(str(raw_text))
    if not match:
        return None
    url = match.group(0).rstrip(".,);]")
    return url if _is_valid_http_url(url) else None


def _classify_url_media_type(url: str) -> str:
    lower_path = url.split("?", 1)[0].split("#", 1)[0].lower()
    if lower_path.endswith(".gif"):
        return "animation"
    if lower_path.endswith((".mp4", ".mov", ".webm", ".m4v")):
        return "video"
    if lower_path.endswith((".png", ".jpg", ".jpeg", ".webp")):
        return "photo"
    # Non-direct URLs (t.me posts, YouTube, Drive, ImgBB pages, etc.) render
    # best as Telegram Bot API invisible large link previews above the quote.
    return "link"


def _extract_media_from_message(msg):
    """Extract (file_id_or_url, media_type) from an admin Telegram message."""
    if not msg:
        return None, None
    if getattr(msg, "photo", None):
        return msg.photo[-1].file_id, "photo"
    if getattr(msg, "animation", None):
        return msg.animation.file_id, "animation"
    if getattr(msg, "video", None):
        return msg.video.file_id, "video"
    doc = getattr(msg, "document", None)
    if doc:
        mime = (getattr(doc, "mime_type", None) or "").lower()
        if mime == "image/gif":
            return doc.file_id, "animation"
        if mime.startswith("video/"):
            return doc.file_id, "video"
        if mime.startswith("image/"):
            return doc.file_id, "photo"
    raw_text = (getattr(msg, "text", None) or getattr(msg, "caption", None) or "").strip()
    url = _extract_first_url(raw_text)
    if url:
        return url, _classify_url_media_type(url)
    return None, None


def _is_effect_error(exc: Exception) -> bool:
    return "effect" in str(exc).lower()


async def _send_invisible_link_preview(
    bot_client, chat_id, url: str, text: str, reply_markup=None,
    *, message_effect_id=None, **kwargs,
):
    """Render an invisible URL whose large preview appears ABOVE the rich quote."""
    safe_url = html.escape(str(url).strip(), quote=True)
    # Zero-width space anchor hides the raw URL while triggering Telegram's preview card.
    invisible_prefix = f'<a href="{safe_url}">{INVISIBLE_LINK_CHAR}</a>'
    body = f"{invisible_prefix}{text}"
    preview_opts = LinkPreviewOptions(
        url=str(url).strip(),
        is_disabled=False,
        prefer_large_media=True,
        show_above_text=True,
    )
    return await _send_text_with_optional_effect(
        bot_client,
        chat_id,
        body,
        reply_markup,
        message_effect_id=message_effect_id,
        link_preview_options=preview_opts,
        **kwargs,
    )


def _strip_custom_emoji_tags(text: str) -> str:
    return re.sub(r"<tg-emoji\b[^>]*>(.*?)</tg-emoji>", r"\1", str(text or ""), flags=re.I | re.S)


def _strip_html_plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", _strip_custom_emoji_tags(text)))


def _strip_button_extras(reply_markup):
    """Return a copy of InlineKeyboardMarkup without icon_custom_emoji_id/style/bad URLs."""
    if not isinstance(reply_markup, InlineKeyboardMarkup):
        return reply_markup
    rows = []
    for row in reply_markup.inline_keyboard:
        new_row = []
        for btn in row:
            kw = {"text": btn.text}
            if getattr(btn, "callback_data", None):
                kw["callback_data"] = btn.callback_data
            elif getattr(btn, "url", None) and _is_valid_http_url(btn.url):
                kw["url"] = btn.url
            elif getattr(btn, "copy_text", None):
                kw["copy_text"] = btn.copy_text
            elif getattr(btn, "web_app", None):
                kw["web_app"] = btn.web_app
            elif getattr(btn, "switch_inline_query", None) is not None:
                kw["switch_inline_query"] = btn.switch_inline_query
            else:
                kw["callback_data"] = "ignore"
            new_row.append(InlineKeyboardButton(**kw))
        if new_row:
            rows.append(new_row)
    return InlineKeyboardMarkup(rows)


async def _send_text_with_optional_effect(
    bot_client, chat_id, text, reply_markup=None,
    *, message_effect_id=None, link_preview_options=None, **kwargs,
):
    send_kwargs = {"parse_mode": ParseMode.HTML, **kwargs}
    if reply_markup is not None:
        send_kwargs["reply_markup"] = reply_markup
    if link_preview_options is not None:
        send_kwargs["link_preview_options"] = link_preview_options
    if message_effect_id:
        try:
            return await bot_client.send_message(
                chat_id=chat_id, text=text,
                message_effect_id=message_effect_id, **send_kwargs,
            )
        except BadRequest as exc:
            if not _is_effect_error(exc):
                # Fall through to progressive safe fallbacks below
                logger.warning("send_message with effect failed (%s); retrying cleanly.", exc)
    try:
        return await bot_client.send_message(chat_id=chat_id, text=text, **send_kwargs)
    except BadRequest as exc:
        low = str(exc).lower()
        logger.warning("send_message HTML/markup rejected (%s); trying safe fallback.", exc)
        # Retry 1: strip custom emoji tags & button icons/styles
        clean_markup = _strip_button_extras(reply_markup) if reply_markup is not None else None
        fallback_kw = {k: v for k, v in send_kwargs.items() if k not in ("reply_markup", "link_preview_options")}
        if clean_markup is not None:
            fallback_kw["reply_markup"] = clean_markup
        if link_preview_options is not None and "url" not in low:
            fallback_kw["link_preview_options"] = link_preview_options
        try:
            return await bot_client.send_message(chat_id=chat_id, text=_strip_custom_emoji_tags(text), **fallback_kw)
        except BadRequest:
            # Retry 2: plain text without HTML parse_mode (guarantees message ALWAYS delivers!)
            plain_kw = {k: v for k, v in fallback_kw.items() if k != "parse_mode"}
            return await bot_client.send_message(chat_id=chat_id, text=_strip_html_plain(text) or "Info", **plain_kw)


async def _send_media_message(
    bot_client, chat_id, text, reply_markup=None,
    *, media_url=None, media_type=None, header_text=None,
    message_effect_id=None, link_preview_options=None, **kwargs,
):
    """Send photo/video/animation or invisible large link preview above the rich quote."""
    if not _is_valid_media(media_url, media_type):
        return await _send_text_with_optional_effect(
            bot_client, chat_id, text, reply_markup,
            message_effect_id=message_effect_id,
            link_preview_options=link_preview_options, **kwargs,
        )

    m_type = str(media_type).strip().lower()
    m_url = str(media_url).strip()

    # Non-direct URLs (t.me, YouTube, Drive, web pages, etc.) use an invisible
    # top preview card right above the formatted quote!
    if m_type == "link":
        try:
            return await _send_invisible_link_preview(
                bot_client, chat_id, m_url, text, reply_markup,
                message_effect_id=message_effect_id, **kwargs,
            )
        except Forbidden:
            raise
        except Exception as exc:
            logger.warning("Failed to send link preview (%s); falling back to text.", type(exc).__name__)
            return await _send_text_with_optional_effect(
                bot_client, chat_id, text, reply_markup,
                message_effect_id=message_effect_id,
                link_preview_options=link_preview_options, **kwargs,
            )

    fits_caption = _visible_html_len(text) <= TELEGRAM_CAPTION_LIMIT

    async def _dispatch(caption, markup, effect_id):
        common = {"chat_id": chat_id, "caption": caption, "parse_mode": ParseMode.HTML}
        if markup is not None:
            common["reply_markup"] = markup
        if effect_id:
            common["message_effect_id"] = effect_id
        if m_type == "photo":
            return await bot_client.send_photo(photo=m_url, **common)
        if m_type == "video":
            return await bot_client.send_video(video=m_url, supports_streaming=True, **common)
        return await bot_client.send_animation(animation=m_url, **common)

    try:
        if fits_caption:
            try:
                return await _dispatch(text, reply_markup, message_effect_id)
            except BadRequest as exc:
                if message_effect_id and _is_effect_error(exc):
                    return await _dispatch(text, reply_markup, None)
                raise
        else:
            # Caption exceeds Telegram's 1024-char limit: send media card first,
            # then the full formatted text + buttons directly below.
            media_caption = header_text if header_text and _visible_html_len(header_text) <= TELEGRAM_CAPTION_LIMIT else None
            await _dispatch(media_caption, None, None)
            return await _send_text_with_optional_effect(
                bot_client, chat_id, text, reply_markup,
                message_effect_id=message_effect_id,
                link_preview_options=link_preview_options, **kwargs,
            )
    except Forbidden:
        # User blocked the bot / deactivated account — NEVER waste fallback API calls!
        raise
    except Exception as exc:
        logger.warning("Failed to send %s media (%s); trying fallback.", m_type, type(exc).__name__)
        # If the failed media was an HTTP URL, render it as an invisible top preview!
        if _is_valid_http_url(m_url):
            try:
                return await _send_invisible_link_preview(
                    bot_client, chat_id, m_url, text, reply_markup,
                    message_effect_id=message_effect_id, **kwargs,
                )
            except Exception as link_exc:
                logger.warning("Link preview fallback also failed (%s).", type(link_exc).__name__)
        return await _send_text_with_optional_effect(
            bot_client, chat_id, text, reply_markup,
            message_effect_id=message_effect_id,
            link_preview_options=link_preview_options, **kwargs,
        )


_TRAILING_DIVIDER_RE = re.compile(
    r"(?:\s*(?:<tg-emoji emoji-id=\"5370897861103854382\">.*?</tg-emoji>|[〰️━─_—–-])+)+\s*$",
    re.DOTALL,
)


def _strip_trailing_dividers(text: str) -> str:
    """Remove trailing decorative divider lines so cards never render double bars."""
    raw = (text or "").strip()
    while True:
        cleaned = _TRAILING_DIVIDER_RE.sub("", raw).strip()
        if cleaned == raw:
            break
        raw = cleaned
    return raw


def _format_product_desc_block(desc: str) -> str:
    """Wrap long product descriptions in an expandable blockquote without double dividers."""
    raw = _strip_trailing_dividers(desc or "No description.") or "No description."
    if "<blockquote" in raw.lower():
        return raw
    if _visible_html_len(raw) > 220 or raw.count("\n") >= 5:
        return f"<blockquote expandable>{raw}</blockquote>"
    return f"<blockquote>{raw}</blockquote>"


def _build_new_member_kb(user_id: int, username=None, include_profile_url: bool = True) -> InlineKeyboardMarkup:
    """Build View Profile + quick admin action buttons for new-member alerts."""
    buttons = []
    if include_profile_url:
        clean_uname = (username or "").lstrip("@").strip()
        profile_url = f"https://t.me/{clean_uname}" if clean_uname else f"tg://user?id={user_id}"
        buttons.append([
            InlineKeyboardButton(
                "View Profile",
                url=profile_url,
                icon_custom_emoji_id=EMOJIS["user"][1],
                style="primary",
            )
        ])
    buttons.append([
        InlineKeyboardButton(
            "User Info",
            callback_data=f"adm_uinfo_{user_id}",
            icon_custom_emoji_id=EMOJIS["search"][1],
        ),
        InlineKeyboardButton(
            "Copy ID",
            copy_text=CopyTextButton(text=str(user_id)),
        ),
    ])
    return InlineKeyboardMarkup(buttons)


def _build_product_card(prod: dict, plans: list, stock_map: dict, global_dl_link: str, back_cb: str, *, is_preview: bool = False):
    """Build the clean, modern panel card shown when a user clicks any panel."""
    p_id = prod.get("id") or prod.get("_id")
    safe_prod_name = html.escape(str(prod.get("name", "Panel")))
    em_id = prod.get("emoji_id")
    em_fb = prod.get("emoji_fallback")
    if em_id and re.fullmatch(r"\d{5,24}", str(em_id).strip()):
        title_icon = f'<tg-emoji emoji-id="{html.escape(str(em_id).strip())}">{html.escape(str(em_fb or "✨"))}</tg-emoji>'
    elif em_fb:
        title_icon = html.escape(str(em_fb))
    else:
        title_icon = ce(_category_emoji_key(prod.get("type")))

    cat_badge = _category_label(prod.get("type"))
    total_stock = sum(int(stock_map.get(pl["id"], 0)) for pl in plans)
    has_api_auto = any(bool(pl.get("api_enabled") and pl.get("api_product_id")) for pl in plans)
    prices = [int(pl["price"]) for pl in plans] if plans else []
    price_part = f"  •  {ce('money')} <b>From:</b> <code>₹{min(prices)/100:.0f}+</code>" if prices else ""
    if total_stock > 0:
        stock_badge = f"{ce('success')} {total_stock} Keys Ready" + (" (Auto + Stock)" if has_api_auto else "")
    elif has_api_auto:
        stock_badge = f"{ce('success')} Auto Key Ready"
    else:
        stock_badge = f"{ce('fail')} Out of Stock"
    preview_banner = f"{ce('warning')} <i>ADMIN PREVIEW MODE</i>\n\n" if is_preview else ""

    text = (
        f"{preview_banner}"
        f"<blockquote><b>{title_icon} {safe_prod_name}</b> {ce('sparkle')}\n"
        f"{ce('shield')} <b>Type:</b> <code>{cat_badge}</code>{price_part}\n"
        f"{stock_badge}</blockquote>\n"
        f"{get_line(10)}\n"
        f"{_format_product_desc_block(prod.get('description', ''))}\n"
        f"{get_line(10)}\n"
    )
    if plans:
        text += f"{ce('down')} <b>Select a plan to buy instantly:</b>"
    else:
        text += f"<i>{ce('warning')} No plans added yet for this panel.</i>"

    buttons = []
    for pl in plans:
        stock = int(stock_map.get(pl["id"], 0))
        is_api = bool(pl.get("api_enabled") and pl.get("api_product_id"))
        if stock > 0:
            btn_text = f"{pl['duration']}  •  ₹{pl['price']/100:.0f}  ({stock} left)"
            btn_cb = "ignore" if is_preview else f"buy_plan_{pl['id']}"
            icon_id = EMOJIS["star"][1]
            btn_style = "success"
        elif is_api:
            btn_text = f"{pl['duration']}  •  ₹{pl['price']/100:.0f}  (Auto Key)"
            btn_cb = "ignore" if is_preview else f"buy_plan_{pl['id']}"
            icon_id = EMOJIS["rocket"][1]
            btn_style = "success"
        else:
            btn_text = f"{pl['duration']}  •  SOLD OUT"
            btn_cb = "ignore"
            icon_id = EMOJIS["fail"][1]
            btn_style = "danger"
        buttons.append([InlineKeyboardButton(btn_text, callback_data=btn_cb, icon_custom_emoji_id=icon_id, style=btn_style)])

    # Extra action row right below plans: Watch Demo Video + Direct APK Download
    demo_url = prod.get("demo_url")
    demo_type = prod.get("demo_type")
    has_demo = _is_valid_media(demo_url, demo_type) or (demo_type == "link" and _is_valid_http_url(demo_url))

    prod_apk = prod.get("download_link")
    apk_url = prod_apk if _is_valid_http_url(prod_apk) else (global_dl_link if _is_valid_http_url(global_dl_link) else None)

    extras = []
    if has_demo:
        if demo_type == "link":
            extras.append(InlineKeyboardButton("Watch Demo", callback_data=f"prod_demo_{p_id}", icon_custom_emoji_id=EMOJIS["rocket"][1], style="primary"))
        else:
            extras.append(InlineKeyboardButton("Watch Demo", callback_data=f"prod_demo_{p_id}", icon_custom_emoji_id=EMOJIS["rocket"][1], style="primary"))
    if apk_url:
        extras.append(InlineKeyboardButton("Download APK", url=str(apk_url).strip(), icon_custom_emoji_id=EMOJIS["disk"][1], style="primary"))
    if extras:
        buttons.append(extras)

    buttons.append([InlineKeyboardButton("Back", callback_data=back_cb, icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
    return text, InlineKeyboardMarkup(buttons)


def _admin_product_view(p: dict):
    """Render the clean Edit Product dashboard card and action keyboard."""
    p_id = p.get("id") or p.get("_id")
    cat_label = _category_label(p.get("type"))
    media_url = p.get("media_url") or p.get("image_url")
    media_type = p.get("media_type") or ("photo" if p.get("image_url") and not p.get("media_url") else None)
    has_media = _is_valid_media(media_url, media_type)
    media_label = _media_label(media_url, media_type)

    demo_url = p.get("demo_url")
    demo_type = p.get("demo_type")
    has_demo = _is_valid_media(demo_url, demo_type) or (demo_type == "link" and _is_valid_http_url(demo_url))
    demo_label = "Link" if (demo_type == "link" and _is_valid_http_url(demo_url)) else _media_label(demo_url, demo_type)

    apk_link = p.get("download_link")
    has_apk = _is_valid_http_url(apk_link)
    apk_label = "Set" if has_apk else "Global Default"

    name_safe = html.escape(str(p.get("name", "Product")))
    status_line = f"{ce('success')} Active" if p.get("is_active", 1) else f"{ce('fail')} Hidden"
    text = (
        f"<blockquote><b>{ce('edit')} PANEL MANAGER {ce('sparkle')}</b></blockquote>\n"
        f"{get_line(10)}\n"
        f"<b>{ce('bag')} Name:</b> <b>{name_safe}</b>\n"
        f"<b>{ce('shield')} Category:</b> <code>{cat_label}</code>\n"
        f"<b>{ce('sparkle')} Button Emoji:</b> {_prod_emoji_preview(p)}\n"
        f"<b>{ce('game')} Panel Media:</b> <code>{media_label}</code>\n"
        f"<b>{ce('rocket')} Demo Video:</b> <code>{demo_label}</code>\n"
        f"<b>{ce('disk')} APK Link:</b> <code>{apk_label}</code>\n"
        f"<b>{ce('stats')} Status:</b> {status_line}\n"
        f"{get_line(10)}\n"
        f"{_format_product_desc_block(p.get('description', ''))}"
    )
    buttons = [
        [
            InlineKeyboardButton("Edit Category", callback_data=f"adm_edit_cat_{p_id}", icon_custom_emoji_id=EMOJIS["cart"][1], style="primary"),
            InlineKeyboardButton("Button Emoji", callback_data=f"adm_edit_emoji_{p_id}", icon_custom_emoji_id=EMOJIS["sparkle"][1], style="primary"),
        ],
        [
            InlineKeyboardButton("Edit Desc", callback_data=f"adm_edit_desc_{p_id}", icon_custom_emoji_id=EMOJIS["pencil"][1], style="primary"),
            InlineKeyboardButton("Manage Plans", callback_data=f"adm_plans_{p_id}", icon_custom_emoji_id=EMOJIS["bag"][1], style="primary"),
        ],
        [
            InlineKeyboardButton("Panel Media" + (" ✓" if has_media else ""), callback_data=f"adm_edit_media_{p_id}", icon_custom_emoji_id=EMOJIS["sparkle"][1], style="primary"),
            InlineKeyboardButton("Demo Video" + (" ✓" if has_demo else ""), callback_data=f"adm_edit_demo_{p_id}", icon_custom_emoji_id=EMOJIS["rocket"][1], style="primary"),
        ],
        [
            InlineKeyboardButton("APK Link" + (" ✓" if has_apk else ""), callback_data=f"adm_edit_apk_{p_id}", icon_custom_emoji_id=EMOJIS["disk"][1], style="primary"),
            InlineKeyboardButton("Toggle Status", callback_data=f"adm_ptog_{p_id}", icon_custom_emoji_id=EMOJIS["loop"][1], style="primary"),
        ],
    ]
    clear_row = []
    if has_media:
        clear_row.append(InlineKeyboardButton("Del Media", callback_data=f"adm_clear_media_{p_id}", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger"))
    if has_demo:
        clear_row.append(InlineKeyboardButton("Del Demo", callback_data=f"adm_clear_demo_{p_id}", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger"))
    if p.get("emoji_id") or p.get("emoji_fallback"):
        clear_row.append(InlineKeyboardButton("Del Emoji", callback_data=f"adm_clear_emoji_{p_id}", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger"))
    if clear_row:
        buttons.append(clear_row)
    buttons.append([
        InlineKeyboardButton("Preview Card", callback_data=f"adm_preview_prod_{p_id}", icon_custom_emoji_id=EMOJIS["search"][1], style="success"),
        InlineKeyboardButton("Delete Panel", callback_data=f"adm_delprod_{p_id}", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger"),
    ])
    buttons.append([InlineKeyboardButton("Back to Panels", callback_data="admin_products", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
    return text, InlineKeyboardMarkup(buttons)


def _setup_video_kb(has_video: bool, enabled: bool) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(
            "Upload Setup Video / GIF",
            callback_data="adm_set_setup_video",
            icon_custom_emoji_id=EMOJIS["outbox"][1],
            style="success",
        )],
        [
            InlineKeyboardButton(
                "Edit Guide / Channel Link",
                callback_data="adm_edit_howto_vid",
                icon_custom_emoji_id=EMOJIS["link"][1],
                style="primary",
            ),
            InlineKeyboardButton(
                "Edit Download Channel",
                callback_data="adm_set_dl_link",
                icon_custom_emoji_id=EMOJIS["disk"][1],
                style="primary",
            ),
        ],
        [
            InlineKeyboardButton(
                "Edit Guide Text",
                callback_data="adm_edit_howto_text",
                icon_custom_emoji_id=EMOJIS["memo"][1],
                style="primary",
            ),
        ],
    ]
    if has_video:
        buttons.append([
            InlineKeyboardButton(
                "Edit Video Caption",
                callback_data="adm_set_setup_caption",
                icon_custom_emoji_id=EMOJIS["pencil"][1],
                style="primary",
            ),
            InlineKeyboardButton(
                f"Auto-Send: {'ON' if enabled else 'OFF'}",
                callback_data="adm_toggle_setup_video",
                icon_custom_emoji_id=EMOJIS["success"][1] if enabled else EMOJIS["fail"][1],
                style="success" if enabled else "danger",
            ),
        ])
        buttons.append([
            InlineKeyboardButton(
                "Preview Video",
                callback_data="adm_preview_setup_video",
                icon_custom_emoji_id=EMOJIS["rocket"][1],
                style="primary",
            ),
            InlineKeyboardButton(
                "Remove Video",
                callback_data="adm_clear_setup_video",
                icon_custom_emoji_id=EMOJIS["fail"][1],
                style="danger",
            ),
        ])
    buttons.append([InlineKeyboardButton("Back", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
    return InlineKeyboardMarkup(buttons)


def _start_media_kb(has_media: bool) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(
            "Upload Photo / Video / GIF",
            callback_data="adm_set_start_media",
            icon_custom_emoji_id=EMOJIS["outbox"][1],
            style="success",
        )]
    ]
    if has_media:
        buttons.append([
            InlineKeyboardButton(
                "Preview Start",
                callback_data="adm_preview_start_media",
                icon_custom_emoji_id=EMOJIS["sparkle"][1],
                style="primary",
            ),
            InlineKeyboardButton(
                "Remove Media",
                callback_data="adm_clear_start_media",
                icon_custom_emoji_id=EMOJIS["fail"][1],
                style="danger",
            ),
        ])
    buttons.append([InlineKeyboardButton("Back", callback_data="admin_settings", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
    return InlineKeyboardMarkup(buttons)


# ==============================================================================
# 2. CONVERSATION STATES
# ==============================================================================
(
    WAIT_FOR_BROADCAST, WAIT_FOR_TICKET, WAIT_FOR_ADMIN_TICKET_REPLY,
    WAIT_FOR_NEW_PROD_NAME, WAIT_FOR_NEW_PROD_DESC, WAIT_FOR_CUSTOM_DESC, WAIT_FOR_PLAN_DUR,
    WAIT_FOR_PLAN_PRICE, WAIT_FOR_ADD_KEYS, WAIT_FOR_SETTING_UPI, WAIT_FOR_SETTING_QR,
    WAIT_FOR_SETTING_SUP, WAIT_FOR_BAN_USER, WAIT_FOR_UNBAN_USER, WAIT_FOR_SETTING_MSG,
    WAIT_FOR_MANUAL_BAL_USER, WAIT_FOR_MANUAL_BAL_AMT, WAIT_FOR_PROMO_CODE, WAIT_FOR_PROMO_REWARD,
    WAIT_FOR_PROMO_USES, WAIT_FOR_USER_PROMO, WAIT_FOR_FAQ, WAIT_FOR_TOS,
    WAIT_FOR_EDIT_PROD_DESC, WAIT_FOR_PROD_LINK, WAIT_FOR_HOW_TO_TEXT, WAIT_FOR_HOW_TO_VIDEO,
    WAIT_FOR_RESELLER_USER, WAIT_FOR_RESELLER_DAYS, WAIT_FOR_RESELLER_DISCOUNT,
    WAIT_FOR_ADD_FUND_AMT,
    WAIT_FOR_ADD_STAFF, WAIT_FOR_REM_STAFF,
    WAIT_FOR_PAYMENT_EMAIL, WAIT_FOR_PAYMENT_PASSWORD,
    WAIT_FOR_PAYMENT_PAYEE, WAIT_FOR_PAYMENT_MAILBOX,
    WAIT_FOR_PROD_CAT, WAIT_FOR_START_MEDIA, WAIT_FOR_PROD_MEDIA,
) = range(40)
WAIT_FOR_RAZORPAY_KEY_ID, WAIT_FOR_RAZORPAY_KEY_SECRET = range(40, 42)
(
    WAIT_FOR_PROD_EMOJI, WAIT_FOR_PROD_DEMO, WAIT_FOR_PROD_APK,
    WAIT_FOR_SETUP_VIDEO, WAIT_FOR_SETUP_CAPTION,
    WAIT_FOR_PANEL_API_KEY, WAIT_FOR_PANEL_API_BASE, WAIT_FOR_PLAN_API_ID,
) = range(42, 50)


# ==============================================================================
# 3. DATABASE INSTANCE + DEFAULT SETTINGS SEED
# ==============================================================================
db = DatabaseManager()

DEFAULT_SETTINGS = {
    "qr_image": None,
    "upi_id": "",
    "payment_gateway": "fam",
    "support_user": "@YourSupportHandle",
    "unauth_msg": (
        f"<blockquote><b>{ce('angry')} Aukaat mein reh! {ce('fail')}</b></blockquote>\n\n"
        f"<i>Ye command sirf admin ke liye hai.</i>\n\n"
        f"<b>Chup chap normal menu use kar.</b> {ce('admin')}"
    ),
    "default_pfp": "https://via.placeholder.com/300x300.png?text=NO+PROFILE+PIC",
    "maintenance_mode": "0",
    "global_channel_link": "https://t.me/YourDownloadChannel",
    "faq_text": "No FAQ set yet. Admin will update this soon.",
    "tos_text": "No Terms of Service set yet. Admin will update this soon.",
    "how_to_text": (
        f"<blockquote><b>{ce('books')} HOW TO USE BOT</b></blockquote>\n\n"
        f"<i>Learn how to purchase, download, and use our premium tools.</i>"
    ),
    "how_to_video": "https://t.me/YOUR_VIDEO_LINK_HERE",
    "start_media_url": None,
    "start_media_type": None, # "photo", "video", or "animation"
    "setup_video_url": None,
    "setup_video_type": None, # "video", "animation", or "photo"
    "setup_video_caption": (
        f"<blockquote><b>{ce('rocket')} QUICK SETUP GUIDE</b></blockquote>\n\n"
        f"<i>Watch this short video to learn how to buy, download APK &amp; activate your key in seconds!</i>"
    ),
    "setup_video_enabled": "1",
}

async def post_init(application: Application):
    await db.seed_default_settings(DEFAULT_SETTINGS)
    try:
        await _get_bot_username(application.bot)
    except Exception:
        pass
    webapp_url = _webapp_url()
    if webapp_url:
        try:
            await application.bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Store", web_app=WebAppInfo(url=webapp_url))
            )
            logger.info("Configured Telegram Mini App menu button: %s", webapp_url)
        except Exception as exc:
            logger.warning("Could not set Mini App menu button: %s", exc)

# ==============================================================================
# 4. PRESET PRODUCT DESCRIPTIONS
# ==============================================================================
def get_preset_desc(preset_id: str) -> str:
    presets = {
        "1": (
            f"<i>An ultimate tool engineered for main accounts with multi-layer encryption.</i>\n\n"
            f"<b>{ce('sparkle')} Premium Features:</b>\n"
            f"<b>{ce('success')} 100% Anti-Ban &amp; Anti-Blacklist Bypass</b>\n"
            f"<b>{ce('success')} ESP Line, Box, Skeleton &amp; Distance</b>\n"
            f"<b>{ce('success')} Legit Smooth Aimbot &amp; Auto-Headshot</b>\n"
            f"<b>{ce('success')} No Recoil &amp; Weapon Modifiers</b>\n\n"
            f"<b>{ce('warning')} Requirements:</b>\n"
            f"<b>{ce('rocket')} Non-Root / Root both supported</b>\n"
            f"<b>{ce('rocket')} Android 9 to 14 Compatible</b>\n"
            f"<b>{ce('rocket')} 3GB+ RAM Recommended</b>\n\n"
            f"<i>Note: Play safe, do not get manual reports!</i>"
        ),
        "2": (
            f"<i>For aggressive players who want to dominate the lobby in seconds.</i>\n\n"
            f"<b>{ce('sparkle')} Brutal Features:</b>\n"
            f"<b>{ce('success')} Deep Memory / Ptrace Injection</b>\n"
            f"<b>{ce('success')} Magic Bullet &amp; 360 Bullet Track</b>\n"
            f"<b>{ce('success')} Flash Speed, High Damage &amp; Fast Run</b>\n"
            f"<b>{ce('success')} Teleport &amp; Car Fly (Risky)</b>\n\n"
            f"<b>{ce('warning')} Requirements &amp; Warnings:</b>\n"
            f"<b>{ce('fail')} NOT safe for Main IDs (Smurf Only)</b>\n"
            f"<b>{ce('success')} Requires Magisk Root &amp; Zygisk Hide</b>\n\n"
            f"<i>Note: Long ban possible if overused!</i>"
        ),
        "3": (
            f"<i>The ultimate iOS experience. Sideload our IPA directly without a computer.</i>\n\n"
            f"<b>{ce('sparkle')} iOS Features:</b>\n"
            f"<b>{ce('success')} Premium Revoke-Free Certificate</b>\n"
            f"<b>{ce('success')} Built-in ESP, Radar &amp; Triggerbot</b>\n"
            f"<b>{ce('success')} Silent Aim &amp; Hardware Spoofer</b>\n"
            f"<b>{ce('success')} No Jailbreak Required at all!</b>\n\n"
            f"<b>{ce('warning')} Requirements:</b>\n"
            f"<b>{ce('success')} Supports iOS 14.0 to Latest 17.x</b>\n"
            f"<b>{ce('success')} DNS Anti-Revoke Profile Setup Needed</b>"
        ),
        "4": (
            f"<i>High quality 8 level accounts ready for immediate use.</i>\n\n"
            f"<b>{ce('sparkle')} Account Details:</b>\n"
            f"<b>{ce('success')} Level 8+ Guaranteed</b>\n"
            f"<b>{ce('success')} Clean History, No Bans</b>\n"
            f"<b>{ce('success')} Full Access Provided</b>\n"
            f"<b>{ce('success')} Usable for Smurf / Main</b>\n\n"
            f"<b>{ce('warning')} Notice:</b>\n"
            f"<b>{ce('rocket')} Change password immediately after purchase</b>\n"
            f"<b>{ce('rocket')} Bind your own email/number</b>"
        ),
        "5": (
            f"<i>Direct APK install &amp; play. No injector, no root needed!</i>\n\n"
            f"<b>{ce('sparkle')} Features:</b>\n"
            f"<b>{ce('success')} Easy Installation (APK format)</b>\n"
            f"<b>{ce('success')} ESP Line, Box, Skeleton &amp; Distance</b>\n"
            f"<b>{ce('success')} Legit Smooth Aimbot &amp; Auto-Headshot</b>\n"
            f"<b>{ce('success')} No Recoil &amp; Weapon Modifiers</b>\n\n"
            f"<b>{ce('warning')} Warning &amp; Notice:</b>\n"
            f"<b>{ce('fail')} NOT 100% Anti-Ban.</b>\n"
            f"<b>{ce('rocket')} Play on secondary/smurf accounts only.</b>\n\n"
            f"<i>Note: Play safe, avoid manual reports!</i>"
        ),
    }
    return presets.get(preset_id, "No description.")


# ==============================================================================
# 5. PAYMENT MICROSERVICE CLIENT
# ==============================================================================
def generate_order_id(plan_id: int, user_id: int) -> str:
    """Generate a unique order ID."""
    unique = uuid.uuid4().hex[:8].upper()
    return f"HACK-{plan_id}-{user_id}-{unique}"


async def _close_razorpay_qr_best_effort(order_id, key_id, key_secret):
    try:
        await asyncio.to_thread(
            razorpay_checkout.close_qr_code, order_id, key_id, key_secret
        )
    except Exception as exc:
        logger.warning("Closing unsent Razorpay QR failed (%s).", type(exc).__name__)


async def _build_qr_caption(
    *,
    order_type: str,
    amount: float,
    order_id: str,
    plan_id: int | None = None,
    expires_text: str = "15 min",
) -> str:
    amt_label = f"₹{int(amount)}" if float(amount).is_integer() else f"₹{amount:.2f}"
    if order_type == "FUND":
        return (
            f"<blockquote><b>SCAN &amp; PAY — {amt_label}</b></blockquote>\n\n"
            f"<b>Purpose:</b> Wallet Balance Top-Up\n"
            f"<b>Credit:</b> Instant after payment\n"
            f"<b>Expires:</b> {html.escape(expires_text)}\n"
            f"<b>Order ID:</b> <code>{html.escape(order_id)}</code>\n\n"
            f"<i>1. Scan the QR above with any UPI app (GPay / PhonePe / Paytm / FamPay).</i>\n"
            f"<i>2. Pay exact amount <b>{amt_label}</b>, then tap <b>I'VE PAID</b> below.</i>"
        )
    prod_label = "Panel License Key"
    if plan_id is not None:
        try:
            pl = await db.get_plan(plan_id)
            if pl:
                pname = str(pl.get("product_name") or "").strip()
                dur = str(pl.get("duration") or "").strip()
                if pname and dur:
                    prod_label = f"{pname} ({dur})"
                elif pname:
                    prod_label = pname
                elif dur:
                    prod_label = f"License Key ({dur})"
        except Exception:
            pass
    return (
        f"<blockquote><b>SCAN &amp; PAY — {amt_label}</b></blockquote>\n\n"
        f"<b>Order:</b> {html.escape(prod_label)}\n"
        f"<b>Purpose:</b> License Key Purchase\n"
        f"<b>Delivery:</b> Instant after payment\n"
        f"<b>Expires:</b> {html.escape(expires_text)}\n"
        f"<b>Order ID:</b> <code>{html.escape(order_id)}</code>\n\n"
        f"<i>1. Scan the QR above with any UPI app (GPay / PhonePe / Paytm / FamPay).</i>\n"
        f"<i>2. Pay exact amount <b>{amt_label}</b>, then tap <b>I'VE PAID</b> below.</i>"
    )


async def _send_razorpay_qr(context, *, user_id, amount_paise, plan_id, order_type):
    settings = await _payment_settings()
    if settings["razorpay_credentials_error"]:
        raise razorpay_checkout.PaymentConfigurationError
    key_id = settings["razorpay_key_id"]
    key_secret = settings["razorpay_key_secret"]
    if not key_id or not key_secret:
        raise razorpay_checkout.PaymentConfigurationError

    description = (
        f"{'Wallet top-up' if order_type == 'FUND' else 'Store purchase'} for user {user_id}"
    )
    qr = await asyncio.to_thread(
        razorpay_checkout.create_qr_code,
        amount_paise,
        key_id,
        key_secret,
        settings["payee_name"],
        description,
    )
    order_id = qr["id"]
    try:
        stored = await db.create_fund_request_with_order(
            user_id,
            order_id,
            plan_id,
            amount_paise,
            order_type,
            payment_gateway="razorpay",
        )
    except Exception:
        await _close_razorpay_qr_best_effort(order_id, key_id, key_secret)
        raise
    if not stored:
        await _close_razorpay_qr_best_effort(order_id, key_id, key_secret)
        raise RuntimeError("The Razorpay payment request could not be saved.")

    amount = amount_paise / 100
    qr_photo = io.BytesIO(qr["image"])
    qr_photo.name = f"{order_id}.png"
    caption = await _build_qr_caption(
        order_type=order_type,
        amount=amount,
        order_id=order_id,
        plan_id=plan_id,
        expires_text="15 min",
    )
    if order_type == "FUND":
        cancel_callback = "user_main"
        buttons = [
            [InlineKeyboardButton("I'VE PAID", callback_data=f"verify_pay_{order_id}", icon_custom_emoji_id=EMOJIS["success"][1], style="success")],
            [InlineKeyboardButton("Copy Order ID", copy_text=CopyTextButton(text=order_id))],
            [InlineKeyboardButton("Cancel", callback_data=cancel_callback, icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
        ]
    else:
        buttons = [
            [InlineKeyboardButton("I'VE PAID", callback_data=f"verify_pay_{order_id}", icon_custom_emoji_id=EMOJIS["success"][1], style="success")],
            [InlineKeyboardButton("Copy Order ID", copy_text=CopyTextButton(text=order_id))],
            [InlineKeyboardButton("Generate New QR", callback_data=f"gen_qr_{plan_id}", icon_custom_emoji_id=EMOJIS["refresh"][1], style="primary")],
            [InlineKeyboardButton("Cancel", callback_data=f"buy_plan_{plan_id}", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
        ]

    try:
        message = await context.bot.send_photo(
            chat_id=user_id,
            photo=qr_photo,
            caption=caption,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        try:
            await db.update_fund_request_by_order(order_id, "CANCELLED")
        except Exception as exc:
            logger.warning("Cancelling unsent Razorpay request failed (%s).", type(exc).__name__)
        await _close_razorpay_qr_best_effort(order_id, key_id, key_secret)
        raise

    context.job_queue.run_once(
        qr_expiration_job,
        when=900,
        data={"chat_id": user_id, "message_id": message.message_id, "order_id": order_id},
    )
    return message


async def qr_expiration_job(context: ContextTypes.DEFAULT_TYPE):
    """Job to delete an expired QR message and notify the user."""
    job = context.job
    chat_id = job.data["chat_id"]
    message_id = job.data["message_id"]
    order_id = job.data["order_id"]

    # Check if order was already PAID to avoid deleting valid success screens
    req = await db.get_fund_request_by_order(order_id)
    if req and req.get("status") in {
        "APPROVED", "PAID", "PAID_NO_STOCK", "PROCESSING",
    }:
        return

    if req and req.get("payment_gateway") == "razorpay":
        settings = await _payment_settings()
        if (
            not settings["razorpay_key_id"]
            or not settings["razorpay_key_secret"]
            or settings["razorpay_credentials_error"]
        ):
            logger.warning("Cannot expire Razorpay QR because credentials are unavailable.")
            return
        try:
            result = await asyncio.to_thread(
                razorpay_checkout.verify_qr_payment,
                order_id,
                int(req.get("amount_requested", 0)),
                settings["razorpay_key_id"],
                settings["razorpay_key_secret"],
            )
            if result.get("verified"):
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="Razorpay received this payment. Tap I'VE PAID on the QR message to complete your order.",
                    parse_mode=ParseMode.HTML,
                )
                return
            await asyncio.to_thread(
                razorpay_checkout.close_qr_code,
                order_id,
                settings["razorpay_key_id"],
                settings["razorpay_key_secret"],
            )
        except Exception as exc:
            logger.warning("Razorpay QR expiry check failed (%s).", type(exc).__name__)
            retries = int(job.data.get("expiry_retries", 0))
            if retries < 5:
                context.job_queue.run_once(
                    qr_expiration_job,
                    when=60,
                    data={**job.data, "expiry_retries": retries + 1},
                )
            return
        await db.update_fund_request_by_order(order_id, "EXPIRED")

    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass

    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            f"<blockquote><b>{ce('warning')} QR CODE EXPIRED</b></blockquote>\n\n"
            f"The payment QR for Order ID <code>{order_id}</code> has expired (15 minute limit).\n"
            f"If you still wish to purchase, please generate a new QR code from the store."
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("Back to Store", callback_data="user_buy_hack", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")
        ]])
    )


# ==============================================================================
# 6. UI HELPERS & USER ACCESS DECORATOR
# ==============================================================================
def user_access_required(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        user_id = update.effective_user.id

        is_maintenance = await db.get_setting("maintenance_mode", "0")
        if is_maintenance == "1" and user_id not in ADMIN_IDS:
            msg = (
                f"<blockquote><b>{ce('warning')} MAINTENANCE MODE ACTIVE</b></blockquote>\n\n"
                f"<i>The bot is currently undergoing server upgrades. Please check back later.</i>"
            )
            if update.callback_query:
                await update.callback_query.answer("Maintenance Mode", show_alert=True)
                await safe_edit_text(update, context, msg, None)
            else:
                await update.effective_message.reply_text(msg, parse_mode=ParseMode.HTML)
            return

        # Super Admins bypass everything
        if user_id in ADMIN_IDS:
            return await func(update, context, *args, **kwargs)

        await db.add_user(
            user_id,
            update.effective_user.username,
            update.effective_user.first_name,
        )
        if callable(getattr(db, "is_user_banned", None)):
            is_banned = await db.is_user_banned(user_id)
        else:
            user = await db.get_user(user_id)
            is_banned = bool(user.get("is_banned", 0))
        if is_banned:
            await update.effective_message.reply_text(
                f"<blockquote>{ce('poop')} <b>ACCOUNT BANNED</b>\nContact Admin to appeal.</blockquote>",
                parse_mode=ParseMode.HTML,
            )
            return
        return await func(update, context, *args, **kwargs)
    return wrapper


def staff_required(func):
    """Decorator to restrict access to Admins or Staff."""
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        user_id = update.effective_user.id
        if user_id in ADMIN_IDS:
            return await func(update, context, *args, **kwargs)
        
        if await db.is_staff(user_id):
            return await func(update, context, *args, **kwargs)
            
        await update.effective_message.reply_text(
            f"<blockquote><b>{ce('angry')} ACCESS DENIED!</b></blockquote>\n\n"
            f"<i>This command is only for Staff or Admins.</i>",
            parse_mode=ParseMode.HTML
        )
        return
    return wrapper


def payment_admin_required(func):
    """Payment configuration is owner-only, including every message step."""
    @wraps(func)
    async def wrapper(update, context, *args, **kwargs):
        if update.effective_user.id not in ADMIN_IDS:
            if update.callback_query:
                await update.callback_query.answer("Super Admin Only!", show_alert=True)
            else:
                await update.effective_message.reply_text("Only the bot owner can configure payments.")
            return ConversationHandler.END
        if update.effective_chat.type != "private":
            if update.callback_query:
                await update.callback_query.answer("Open the bot in private chat to configure payments.", show_alert=True)
            else:
                await update.effective_message.reply_text("Configure payments in a private chat with this bot.")
            return ConversationHandler.END
        return await func(update, context, *args, **kwargs)
    return wrapper


def _welcome_text(bal: float, first_name: str = None, user_id: int = None) -> str:
    safe_name = html.escape(str(first_name or "Member").strip() or "Member")
    bar = get_line(10)
    id_line = f"{ce('user')} <b>User ID:</b> <code>{user_id}</code>\n" if user_id else ""
    return (
        f"{ce('cart')} <b>—— HACK STORE ——</b> {ce('cart')}\n\n"
        f"{ce('sparkle')} <b>Welcome, {safe_name}</b> {ce('dove')}\n\n"
        f"{ce('star')} <b>— STORE HIGHLIGHTS —</b> {ce('star')}\n\n"
        f"<blockquote>"
        f"{ce('fire')} Premium Panel Keys\n"
        f"{ce('rocket')} Instant Delivery 24/7\n"
        f"{ce('shield')} 100% Secure Payment\n"
        f"{ce('money')} Best Prices Guaranteed\n"
        f"{ce('success')} Safe And Trusted\n"
        f"{ce('contact')} Professional Support"
        f"</blockquote>\n"
        f"{bar}\n"
        f"{id_line}"
        f"{ce('money')} <b>Wallet Balance:</b> <code>₹{bal:.2f}</code>\n"
        f"{bar}\n"
        f"{ce('store')} <b>Tap Shop Now to Start!</b> {ce('down')}"
    )


# ==============================================================================
# 7. KEYBOARDS
# ==============================================================================
def _get_keypad_kb(current_val: str):
    """Generate numeric keypad buttons for custom amount entry."""
    kb = [
        [InlineKeyboardButton("1", callback_data="kp_1"),
         InlineKeyboardButton("2", callback_data="kp_2"),
         InlineKeyboardButton("3", callback_data="kp_3")],
        [InlineKeyboardButton("4", callback_data="kp_4"),
         InlineKeyboardButton("5", callback_data="kp_5"),
         InlineKeyboardButton("6", callback_data="kp_6")],
        [InlineKeyboardButton("7", callback_data="kp_7"),
         InlineKeyboardButton("8", callback_data="kp_8"),
         InlineKeyboardButton("9", callback_data="kp_9")],
        [InlineKeyboardButton("Clear", callback_data="kp_clear", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger"),
         InlineKeyboardButton("0", callback_data="kp_0"),
         InlineKeyboardButton("Confirm", callback_data="kp_ok", icon_custom_emoji_id=EMOJIS["success"][1], style="success")],
        [InlineKeyboardButton("Back", callback_data="user_add_funds", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")]
    ]
    return kb


def main_menu_kb() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("Shop Now", callback_data="user_buy_hack", icon_custom_emoji_id=EMOJIS["cart"][1], style="primary")],
        [InlineKeyboardButton("My Profile", callback_data="user_profile", icon_custom_emoji_id=EMOJIS["user"][1], style="primary"),
         InlineKeyboardButton("Add Balance", callback_data="user_add_funds", icon_custom_emoji_id=EMOJIS["money"][1], style="primary")],
        [InlineKeyboardButton("My Keys", callback_data="user_my_keys_0", icon_custom_emoji_id=EMOJIS["key"][1], style="success"),
         InlineKeyboardButton("Setup Guide", callback_data="user_how_to", icon_custom_emoji_id=EMOJIS["rocket"][1], style="success")],
        [InlineKeyboardButton("Live Stock", callback_data="user_stock", icon_custom_emoji_id=EMOJIS["stock"][1], style="success"),
         InlineKeyboardButton("Support", callback_data="user_contact", icon_custom_emoji_id=EMOJIS["contact"][1], style="success")],
        [InlineKeyboardButton("Referral", callback_data="user_referral", icon_custom_emoji_id=EMOJIS["gift"][1], style="danger"),
         InlineKeyboardButton("Downloads", callback_data="user_downloads", icon_custom_emoji_id=EMOJIS["disk"][1], style="danger")],
    ]
    webapp_url = _webapp_url()
    if webapp_url:
        rows.append([
            InlineKeyboardButton(
                "Open Mini App",
                web_app=WebAppInfo(url=webapp_url),
                icon_custom_emoji_id=EMOJIS["rocket"][1],
                style="success",
            )
        ])
    return InlineKeyboardMarkup(rows)


def back_kb(callback_data: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data=callback_data, icon_custom_emoji_id=EMOJIS["back"][1], style="danger")]])


def cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Cancel Process", callback_data="cancel_conv", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")]])


async def _is_maintenance_on() -> bool:
    try:
        if hasattr(db, "get_setting"):
            return str(await db.get_setting("maintenance_mode", "0")) == "1"
    except Exception:
        pass
    return False


async def _admin_header_text() -> str:
    is_maint = await _is_maintenance_on()
    line = get_line(10)
    if is_maint:
        status_line = f"{ce('siren')} <b>Status: MAINTENANCE ON — Users Blocked!</b>"
    else:
        status_line = f"{ce('success')} <b>Status: Store ONLINE</b>"
    return (
        f"<blockquote><b>{ce('admin')} ENTERPRISE ADMIN PANEL {ce('sparkle')}</b>\n"
        f"{status_line}</blockquote>\n"
        f"{line}\n"
        f"<i>{ce('down')} Manage panels, users, media &amp; broadcasts below:</i>"
    )


async def admin_menu_kb(user_id: int) -> InlineKeyboardMarkup:
    is_super = user_id in ADMIN_IDS
    is_maint = await _is_maintenance_on()

    buttons = []

    # Dashboard / Stats
    buttons.append([InlineKeyboardButton("Dashboard", callback_data="admin_stats", icon_custom_emoji_id=EMOJIS["stats"][1], style="primary")])

    if is_super:
        # Full Admin Options
        buttons.append([
            InlineKeyboardButton("Products", callback_data="admin_products", icon_custom_emoji_id=EMOJIS["bag"][1], style="primary"),
            InlineKeyboardButton("Keys", callback_data="admin_keys", icon_custom_emoji_id=EMOJIS["key"][1], style="primary")
        ])
        buttons.append([
            InlineKeyboardButton("Users", callback_data="admin_users", icon_custom_emoji_id=EMOJIS["user"][1], style="primary"),
            InlineKeyboardButton("Pending Payments", callback_data="admin_pending_payments", icon_custom_emoji_id=EMOJIS["pending"][1], style="primary")
        ])

    # Staff/Admin Broadcast
    buttons.append([
        InlineKeyboardButton("Broadcast", callback_data="admin_broadcast", icon_custom_emoji_id=EMOJIS["broadcast"][1], style="primary"),
        InlineKeyboardButton("Resellers", callback_data="admin_resellers", icon_custom_emoji_id=EMOJIS["shield"][1], style="primary") if is_super else InlineKeyboardButton("Tickets", callback_data="admin_tickets", icon_custom_emoji_id=EMOJIS["chat"][1], style="primary")
    ])

    if is_super:
        buttons.append([
            InlineKeyboardButton("Tickets", callback_data="admin_tickets", icon_custom_emoji_id=EMOJIS["chat"][1], style="primary"),
            InlineKeyboardButton("Settings", callback_data="admin_settings", icon_custom_emoji_id=EMOJIS["settings"][1], style="primary")
        ])
        buttons.append([
            InlineKeyboardButton("Start Media", callback_data="adm_start_media", icon_custom_emoji_id=EMOJIS["sparkle"][1], style="success"),
            InlineKeyboardButton("Setup Video", callback_data="adm_setup_video", icon_custom_emoji_id=EMOJIS["rocket"][1], style="success"),
            InlineKeyboardButton("Auto Key API", callback_data="adm_panel_api", icon_custom_emoji_id=EMOJIS["key"][1], style="primary"),
        ])
        buttons.append([
            InlineKeyboardButton("Staff Mgmt", callback_data="admin_staff_list", icon_custom_emoji_id=EMOJIS["admin"][1], style="primary"),
            InlineKeyboardButton("Content / FAQ", callback_data="admin_faq", icon_custom_emoji_id=EMOJIS["memo"][1], style="primary")
        ])
        buttons.append([
            InlineKeyboardButton(
                "Maintenance: ON" if is_maint else "Maintenance: OFF",
                callback_data="adm_maintenance",
                icon_custom_emoji_id=EMOJIS["siren"][1] if is_maint else EMOJIS["tools"][1],
                style="danger" if is_maint else "success",
            ),
            InlineKeyboardButton("Backup DB", callback_data="adm_export_db", icon_custom_emoji_id=EMOJIS["disk"][1], style="primary")
        ])
        buttons.append([
            InlineKeyboardButton("Payment Setup (UPI / Razorpay)", callback_data="admin_svc_session", icon_custom_emoji_id=EMOJIS["card"][1], style="primary")
        ])

    buttons.append([InlineKeyboardButton("Exit Admin", callback_data="user_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])

    return InlineKeyboardMarkup(buttons)


def pagination_kb(current_page: int, total_pages: int, prefix: str, back_cb: str):
    buttons = []
    nav = []
    if current_page > 0:
        nav.append(InlineKeyboardButton("Prev", callback_data=f"{prefix}_{current_page-1}", icon_custom_emoji_id=EMOJIS["left"][1]))
    nav.append(InlineKeyboardButton(f"Page {current_page+1}/{total_pages}", callback_data="ignore", icon_custom_emoji_id=EMOJIS["memo"][1]))
    if current_page < total_pages - 1:
        nav.append(InlineKeyboardButton("Next", callback_data=f"{prefix}_{current_page+1}", icon_custom_emoji_id=EMOJIS["right"][1]))
    if len(nav) > 1:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("Back", callback_data=back_cb, icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
    return buttons


async def _pin_message_safe(bot_client, chat_id: int, message_id: int, *, disable_notification: bool = True) -> bool:
    """Pin an important message without crashing when chat lacks pin permissions."""
    pin_fn = getattr(bot_client, "pin_chat_message", None)
    if not bot_client or not message_id or not callable(pin_fn):
        return False
    try:
        await pin_fn(chat_id=chat_id, message_id=message_id, disable_notification=disable_notification)
        return True
    except Exception as exc:
        logger.debug("Pin skipped for chat %s (%s).", chat_id, type(exc).__name__)
        return False


async def _unpin_message_safe(bot_client, chat_id: int, message_id: int) -> bool:
    unpin_fn = getattr(bot_client, "unpin_chat_message", None)
    if not bot_client or not message_id or not callable(unpin_fn):
        return False
    try:
        await unpin_fn(chat_id=chat_id, message_id=message_id)
        return True
    except Exception:
        return False


def _format_user_identity(user_doc: dict | None, fallback_user=None, user_id: int | None = None) -> tuple:
    """Return (display_name, uname_clean, uid, profile_url) cleanly for ticket/alert cards."""
    uid = int(user_id or (user_doc or {}).get("user_id") or (user_doc or {}).get("_id") or getattr(fallback_user, "id", 0) or 0)
    fname = (getattr(fallback_user, "first_name", None) or (user_doc or {}).get("first_name") or "").strip()
    lname = (getattr(fallback_user, "last_name", None) or "").strip()
    display_name = f"{fname} {lname}".strip() or "User"
    uname = (getattr(fallback_user, "username", None) or (user_doc or {}).get("username") or "").lstrip("@").strip()
    profile_url = f"https://t.me/{uname}" if uname else f"tg://user?id={uid}"
    return display_name, uname, uid, profile_url


def _format_short_ts(iso_str: str | None) -> str:
    if not iso_str:
        return datetime.now().strftime("%d %b %Y, %I:%M %p")
    try:
        return datetime.fromisoformat(str(iso_str)).strftime("%d %b %Y, %I:%M %p")
    except Exception:
        return str(iso_str)[:16].replace("T", " ")


async def _render_admin_ticket_screen(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 0):
    tkts = await db.get_open_tickets()
    if not tkts:
        await safe_edit_text(
            update, context,
            f"<blockquote>{ce('success')} <b>No open support tickets!</b></blockquote>\n\n<i>All user tickets are resolved.</i>",
            back_kb("admin_main"),
        )
        return
    total = len(tkts)
    page = max(0, min(page, total - 1))
    t = tkts[page]
    t_uid = int(t["user_id"])
    u_doc = await db.get_user(t_uid)
    name, uname, uid, profile_url = _format_user_identity(u_doc, user_id=t_uid)
    uname_display = f"@{html.escape(uname)}" if uname else "No username"
    source_label = "Mini App" if t.get("source") == "mini_app" else "Bot Chat"
    when_str = _format_short_ts(t.get("created_at"))
    text = (
        f"<blockquote><b>{ce('ticket')} OPEN TICKET #{t['id']} ({page + 1}/{total})</b>\n"
        f"<b>Source:</b> {source_label} · {when_str}</blockquote>\n\n"
        f"<b>{ce('user')} From:</b> {html.escape(name)} ({uname_display})\n"
        f"<b>ID:</b> <code>{uid}</code>\n\n"
        f"<b>{ce('chat')} Message:</b>\n<blockquote>{html.escape(str(t.get('message') or ''))}</blockquote>"
    )
    buttons = [
        [InlineKeyboardButton("Reply & Close", callback_data=f"adm_tkt_{t['id']}", style="success", icon_custom_emoji_id=EMOJIS["chat"][1])],
        [
            InlineKeyboardButton("View Profile", url=profile_url, style="primary", icon_custom_emoji_id=EMOJIS["user"][1]),
            InlineKeyboardButton("User Info", callback_data=f"adm_uinfo_{uid}", icon_custom_emoji_id=EMOJIS["search"][1]),
        ],
        [InlineKeyboardButton("Copy ID", copy_text=CopyTextButton(text=str(uid)))],
    ]
    if total > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("Prev", callback_data=f"adm_tkts_{page - 1}", icon_custom_emoji_id=EMOJIS["left"][1]))
        nav.append(InlineKeyboardButton(f"{page + 1}/{total}", callback_data=f"adm_tkts_{page}"))
        if page < total - 1:
            nav.append(InlineKeyboardButton("Next", callback_data=f"adm_tkts_{page + 1}", icon_custom_emoji_id=EMOJIS["right"][1]))
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("Back", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
    await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))


async def notify_admins(context: ContextTypes.DEFAULT_TYPE, text: str, reply_markup=None, *, pin: bool = False):
    """Broadcast notifications to all configured ADMIN_IDS; optionally pin important alerts."""
    sent_refs = []
    for admin_id in ADMIN_IDS:
        try:
            kwargs = {"chat_id": admin_id, "text": text, "parse_mode": ParseMode.HTML}
            if reply_markup is not None:
                kwargs["reply_markup"] = reply_markup
            sent = await context.bot.send_message(**kwargs)
            msg_id = getattr(sent, "message_id", None)
            if msg_id:
                sent_refs.append({"chat_id": admin_id, "message_id": msg_id})
                if pin:
                    await _pin_message_safe(context.bot, admin_id, msg_id, disable_notification=True)
        except Exception as e:
            logger.warning(f"Failed to notify admin {admin_id}: {e}")
    return sent_refs


async def safe_edit_text(update: Update, context: ContextTypes.DEFAULT_TYPE,
                         text: str, reply_markup, **kwargs):
    query = update.callback_query
    msg = getattr(query, "message", None)
    has_media = bool(
        msg and (
            getattr(msg, "photo", None)
            or getattr(msg, "video", None)
            or getattr(msg, "animation", None)
            or getattr(msg, "document", None)
        )
    )
    try:
        if has_media:
            # Send new message FIRST so user NEVER loses the screen if Telegram rejects an edit
            await _send_text_with_optional_effect(context.bot, msg.chat_id, text, reply_markup, **kwargs)
            try:
                await msg.delete()
            except Exception:
                pass
        else:
            await query.edit_message_text(
                text=text, reply_markup=reply_markup, parse_mode=ParseMode.HTML, **kwargs,
            )
    except BadRequest as e:
        logger.warning(f"BadRequest in safe_edit_text: {e}")
        if "message is not modified" in str(e).lower():
            return
        try:
            await _send_text_with_optional_effect(context.bot, msg.chat_id, text, reply_markup, **kwargs)
        except Exception as ex:
            logger.error(f"Failed fallback in safe_edit_text: {ex}")


def _build_input_media(media_url: str, media_type: str, caption: str = None):
    m_type = str(media_type).strip().lower()
    m_url = str(media_url).strip()
    if m_type == "photo":
        return InputMediaPhoto(media=m_url, caption=caption, parse_mode=ParseMode.HTML)
    if m_type == "video":
        return InputMediaVideo(media=m_url, caption=caption, parse_mode=ParseMode.HTML, supports_streaming=True)
    return InputMediaAnimation(media=m_url, caption=caption, parse_mode=ParseMode.HTML)


async def safe_edit_screen(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    reply_markup,
    *,
    media_url=None,
    media_type=None,
    header_text: str = None,
    **kwargs,
):
    """Edit the existing message in place whenever Telegram allows it (editing manner).

    - media -> media (caption <= 1024): edit_message_media in place (zero delete/flicker)
    - text  -> link preview: edit_message_text with invisible large top preview in place
    - text  -> text: edit_message_text in place
    - Incompatible transitions (text <-> file media): replace cleanly as Telegram requires.
    """
    query = update.callback_query
    msg = getattr(query, "message", None)
    if not msg:
        return
    msg_has_media = bool(
        getattr(msg, "photo", None)
        or getattr(msg, "video", None)
        or getattr(msg, "animation", None)
        or getattr(msg, "document", None)
    )
    has_valid_media = _is_valid_media(media_url, media_type)
    m_type = str(media_type or "").strip().lower()
    m_url = str(media_url or "").strip()

    # 1. No media requested -> edit text in place (or clean replace if leaving media)
    if not has_valid_media:
        await safe_edit_text(update, context, text, reply_markup, **kwargs)
        return

    # 2. Invisible large top link preview -> edits text message 100% in place!
    if m_type == "link":
        safe_url = html.escape(m_url, quote=True)
        body = f'<a href="{safe_url}">{INVISIBLE_LINK_CHAR}</a>{text}'
        preview_opts = LinkPreviewOptions(
            url=m_url,
            is_disabled=False,
            prefer_large_media=True,
            show_above_text=True,
        )
        if not msg_has_media:
            try:
                await query.edit_message_text(
                    text=body,
                    reply_markup=reply_markup,
                    parse_mode=ParseMode.HTML,
                    link_preview_options=preview_opts,
                    **kwargs,
                )
                return
            except BadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return
                logger.warning("edit_message_text link preview failed (%s); sending fresh.", type(exc).__name__)
        try:
            await msg.delete()
        except Exception:
            pass
        await _send_invisible_link_preview(context.bot, msg.chat_id, m_url, text, reply_markup, **kwargs)
        return

    # 3. File media (photo / video / animation) -> media message: edit_message_media in place!
    fits_caption = _visible_html_len(text) <= TELEGRAM_CAPTION_LIMIT
    if msg_has_media and fits_caption:
        try:
            input_media = _build_input_media(m_url, m_type, caption=text)
            await query.edit_message_media(media=input_media, reply_markup=reply_markup)
            return
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            logger.warning("edit_message_media failed (%s); trying fallback.", type(exc).__name__)
            if _is_valid_http_url(m_url):
                try:
                    await msg.delete()
                except Exception:
                    pass
                await _send_invisible_link_preview(context.bot, msg.chat_id, m_url, text, reply_markup, **kwargs)
                return

    # 4. Incompatible transition (text -> file media) or caption > 1024: send FIRST, delete old AFTER!
    await _send_media_message(
        context.bot,
        msg.chat_id,
        text,
        reply_markup,
        media_url=m_url,
        media_type=m_type,
        header_text=header_text,
        **kwargs,
    )
    try:
        await msg.delete()
    except Exception:
        pass


# ==============================================================================
# 8. USER HANDLERS
# ==============================================================================
async def notify_new_member(context: ContextTypes.DEFAULT_TYPE, user, member_count: int):
    """Send a premium new-member alert with a View Profile button to every admin."""
    user_id = user.id
    first_name = html.escape(user.first_name or "Telegram User")
    username = user.username
    username_text = f"@{html.escape(username)}" if username else "Not set"
    alert_text = (
        f"<blockquote><b>{ce('siren')} NEW MEMBER JOINED {ce('siren')}</b></blockquote>\n\n"
        f"{ce('name_icon')} <b>Name:</b> "
        f"<a href='tg://user?id={user_id}'><b>{first_name}</b></a>\n"
        f"{ce('link')} <b>Username:</b> <code>{username_text}</code>\n"
        f"{ce('memo')} <b>User ID:</b> <code>{user_id}</code>\n"
        f"{ce('user')} <b>Total Members:</b> <b>{member_count}</b>\n"
        f"{get_line(12)}\n"
        f"<i>{ce('success')} Joined successfully and can use the bot without phone verification.</i>"
    )

    reply_markup = _build_new_member_kb(user_id, username, include_profile_url=True)
    fallback_markup = _build_new_member_kb(user_id, username, include_profile_url=False)

    photo_id = None
    try:
        photos = await context.bot.get_user_profile_photos(user_id, limit=1)
        if photos.total_count > 0:
            photo_id = photos.photos[0][-1].file_id
        else:
            photo_id = await db.get_setting("default_pfp", "")
    except Exception:
        pass

    async def _send_alert(chat_id: int, use_photo: bool, markup: InlineKeyboardMarkup):
        if use_photo and photo_id:
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=photo_id,
                caption=alert_text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        else:
            await context.bot.send_message(
                chat_id=chat_id,
                text=alert_text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )

    for admin_id in ADMIN_IDS:
        sent = False
        for use_photo in ((True, False) if photo_id else (False,)):
            for markup in (reply_markup, fallback_markup):
                try:
                    await _send_alert(admin_id, use_photo, markup)
                    sent = True
                    break
                except BadRequest as exc:
                    if markup is reply_markup and "privacy" in str(exc).lower():
                        # User privacy forbids tg://user?id= URL button; retry without it.
                        continue
                    break
                except Exception:
                    break
            if sent:
                break


_CACHED_BOT_USERNAME = None


async def _get_bot_username(bot_client) -> str:
    """Cache bot username so referral/inline responses never wait on get_me()."""
    global _CACHED_BOT_USERNAME
    if _CACHED_BOT_USERNAME:
        return _CACHED_BOT_USERNAME
    uname = getattr(bot_client, "username", None)
    if uname:
        _CACHED_BOT_USERNAME = uname
        return uname
    info = await bot_client.get_me()
    _CACHED_BOT_USERNAME = info.username
    return _CACHED_BOT_USERNAME


async def _play_start_animation(bot_client, chat_id: int, *, is_new: bool = False):
    """Stream a fast native Telegram draft shimmer greeting using sendMessageDraft."""
    draft_fn = getattr(bot_client, "send_message_draft", None)
    if not bot_client or not callable(draft_fn):
        return
    draft_id = (int(time.time() * 1000) ^ int(chat_id)) % 2_000_000_000 or 1
    frames = [
        f"{ce('sparkle')} Hey, Welcome to",
        f"{ce('sparkle')} Hey, Welcome to Hack Store",
    ]
    try:
        for i, frame in enumerate(frames):
            await draft_fn(
                chat_id=chat_id,
                draft_id=draft_id,
                text=frame,
                parse_mode=ParseMode.HTML,
            )
            await asyncio.sleep(0.08 if i < len(frames) - 1 else 0.12)
    except Exception as exc:
        logger.debug("send_message_draft shimmer skipped (%s).", type(exc).__name__)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    referrer_id = None
    if context.args and context.args[0].startswith("ref_"):
        try:
            referrer_id = int(context.args[0].replace("ref_", ""))
            if referrer_id == user.id:
                referrer_id = None
        except Exception:
            pass

    is_new = await db.add_user(user.id, user.username, user.first_name, referrer_id)
    if is_new:
        try:
            member_count = await db.get_all_users_count()
            await notify_new_member(context, user, member_count)
        except Exception as exc:
            logger.warning("New-member admin notification failed (%s).", type(exc).__name__)

    if is_new and referrer_id:
        try:
            safe_fname = html.escape(user.first_name or "User")
            alert_text = (
                f"<blockquote><b>{ce('gift')} NEW REFERRAL ALERT!</b></blockquote>\n\n"
                f"User <a href='tg://user?id={user.id}'><b>{safe_fname}</b></a> joined via your link!\n"
                f"<i>You earn <b>15% Commission</b> on their first purchase.</i>"
            )
            await context.bot.send_message(chat_id=referrer_id, text=alert_text, parse_mode=ParseMode.HTML)
        except Exception:
            pass

    user_data = await db.get_user(user.id)
    if user_data.get("is_banned", 0):
        await update.message.reply_text(
            f"<blockquote>{ce('fail')} <b>ACCOUNT BANNED</b>\nContact Admin.</blockquote>",
            parse_mode=ParseMode.HTML,
        )
        return
    is_maintenance = await db.get_setting("maintenance_mode", "0")
    if is_maintenance == "1" and user.id not in ADMIN_IDS:
        await update.message.reply_text(
            f"<blockquote><b>{ce('warning')} MAINTENANCE MODE ACTIVE</b></blockquote>\n\n"
            f"<i>The bot is currently undergoing server upgrades. Please check back later.</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    # Deep links for zero-bandwidth HD video delivery via Telegram CDN!
    start_arg = (context.args[0] if context.args else "").strip()
    if start_arg == "setup":
        setup_url = await db.get_setting("setup_video_url", None)
        setup_type = await db.get_setting("setup_video_type", None)
        if _is_valid_media(setup_url, setup_type):
            setup_caption = await db.get_setting("setup_video_caption", None) or (
                f"<blockquote><b>{ce('rocket')} QUICK SETUP GUIDE</b></blockquote>\n\n"
                f"<i>Watch this video to learn how to buy, download APK &amp; activate your key!</i>"
            )
            setup_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("Open Store", callback_data="user_buy_hack", icon_custom_emoji_id=EMOJIS["cart"][1], style="success")],
            ])
            await _send_media_message(
                context.bot,
                update.effective_chat.id if update.effective_chat else user.id,
                setup_caption,
                setup_kb,
                media_url=setup_url,
                media_type=setup_type,
                header_text=f"<blockquote><b>{ce('rocket')} QUICK SETUP GUIDE</b></blockquote>",
            )
            return
    elif start_arg.startswith("demo_"):
        try:
            demo_pid = int(start_arg.split("_", 1)[1])
        except (IndexError, ValueError):
            demo_pid = 0
        if demo_pid > 0:
            prod = await db.get_product(demo_pid)
            if prod and _is_valid_media(prod.get("demo_url"), prod.get("demo_type")):
                safe_name = html.escape(str(prod.get("name", "Panel")))
                demo_caption = (
                    f"<blockquote><b>{ce('rocket')} DEMO: {safe_name} {ce('sparkle')}</b>\n"
                    f"<i>Watch the live preview above, then tap Buy Plans below!</i></blockquote>"
                )
                demo_btns = [[InlineKeyboardButton("Buy Plans", callback_data=f"buy_prod_{demo_pid}", icon_custom_emoji_id=EMOJIS["cart"][1], style="success")]]
                apk = prod.get("download_link") or await db.get_setting("global_channel_link", "")
                if _is_valid_http_url(apk):
                    demo_btns[0].append(InlineKeyboardButton("Download APK", url=str(apk).strip(), icon_custom_emoji_id=EMOJIS["disk"][1], style="primary"))
                await _send_media_message(
                    context.bot,
                    update.effective_chat.id if update.effective_chat else user.id,
                    demo_caption,
                    InlineKeyboardMarkup(demo_btns),
                    media_url=prod.get("demo_url"),
                    media_type=prod.get("demo_type"),
                    header_text=f"<blockquote><b>{ce('rocket')} DEMO: {safe_name}</b></blockquote>",
                )
                return
            elif prod and _is_valid_media(prod.get("media_url"), prod.get("media_type")):
                safe_name = html.escape(str(prod.get("name", "Panel")))
                await _send_media_message(
                    context.bot,
                    update.effective_chat.id if update.effective_chat else user.id,
                    f"<blockquote><b>{ce('game')} {safe_name}</b></blockquote>",
                    InlineKeyboardMarkup([[InlineKeyboardButton("Buy Plans", callback_data=f"buy_prod_{demo_pid}", icon_custom_emoji_id=EMOJIS["cart"][1], style="success")]]),
                    media_url=prod.get("media_url"),
                    media_type=prod.get("media_type"),
                    header_text=f"<blockquote><b>{ce('game')} {safe_name}</b></blockquote>",
                )
                return

    bal = user_data.get("balance", 0) / 100
    welcome = _welcome_text(bal, first_name=user.first_name, user_id=user.id)
    kb = main_menu_kb()
    chat = getattr(update, "effective_chat", None)
    is_private = (chat is None) or (getattr(chat, "type", "private") == "private")
    chat_id = chat.id if chat is not None else user.id
    effect_id = (EFFECT_PARTY if is_new else EFFECT_FIRE) if is_private else None

    # Stream Telegram Bot API's native translucent draft shimmer greeting in private chats.
    if is_private and getattr(context, "bot", None) is not None:
        await _play_start_animation(context.bot, chat_id, is_new=is_new)

    # First-time users automatically receive the admin-configured Setup Video first!
    if is_new and getattr(context, "bot", None) is not None:
        setup_enabled = await db.get_setting("setup_video_enabled", "1")
        setup_url = await db.get_setting("setup_video_url", None)
        setup_type = await db.get_setting("setup_video_type", None)
        if str(setup_enabled) != "0" and _is_valid_media(setup_url, setup_type):
            setup_caption = await db.get_setting("setup_video_caption", None) or (
                f"<blockquote><b>{ce('rocket')} QUICK SETUP GUIDE</b></blockquote>\n\n"
                f"<i>Watch this short video to learn how to buy, download APK &amp; activate your key!</i>"
            )
            setup_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("Open Store", callback_data="user_buy_hack", icon_custom_emoji_id=EMOJIS["cart"][1], style="success")],
            ])
            try:
                sent_setup = await _send_media_message(
                    context.bot,
                    chat_id,
                    setup_caption,
                    setup_kb,
                    media_url=setup_url,
                    media_type=setup_type,
                    header_text=f"<blockquote><b>{ce('rocket')} QUICK SETUP GUIDE</b></blockquote>",
                )
                if getattr(sent_setup, "message_id", None):
                    await _pin_message_safe(context.bot, chat_id, sent_setup.message_id, disable_notification=True)
            except Forbidden:
                logger.debug("First-start skipped: user %s blocked the bot.", user.id)
                return
            except Exception as exc:
                logger.warning("First-start setup video send failed (%s).", type(exc).__name__)

    start_media_url = await db.get_setting("start_media_url", None)
    start_media_type = await db.get_setting("start_media_type", None)

    if _is_valid_media(start_media_url, start_media_type) and getattr(context, "bot", None) is not None:
        try:
            await _send_media_message(
                context.bot,
                chat_id,
                welcome,
                kb,
                media_url=start_media_url,
                media_type=start_media_type,
                header_text=f"<blockquote><b>{ce('store')} HACK STORE</b></blockquote>",
                message_effect_id=effect_id,
            )
        except Forbidden:
            logger.debug("Start welcome skipped: user %s blocked the bot.", user.id)
        return

    if effect_id:
        try:
            await update.message.reply_text(
                welcome, reply_markup=kb, parse_mode=ParseMode.HTML,
                message_effect_id=effect_id,
            )
            return
        except BadRequest as exc:
            if not _is_effect_error(exc):
                raise
    await update.message.reply_text(welcome, reply_markup=kb, parse_mode=ParseMode.HTML)


@user_access_required
async def handle_user_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    user_id = query.from_user.id

    try:
        # ── Main menu ──────────────────────────────────────────────────────────
        if data == "user_main":
            await query.answer()
            user_data = await db.get_user(user_id)
            bal = user_data.get("balance", 0) / 100
            welcome = _welcome_text(
                bal,
                first_name=getattr(query.from_user, "first_name", None) or user_data.get("first_name"),
                user_id=user_id,
            )
            kb = main_menu_kb()
            start_media_url = await db.get_setting("start_media_url", None)
            start_media_type = await db.get_setting("start_media_type", None)
            await safe_edit_screen(
                update, context, welcome, kb,
                media_url=start_media_url,
                media_type=start_media_type,
                header_text=f"<blockquote><b>{ce('store')} HACK STORE</b></blockquote>",
            )

        # ── Buy Panel (4 strictly separated categories) ────────────────────────
        elif data == "user_buy_hack":
            await query.answer()
            line = get_line(10)
            text = (
                f"<blockquote><b>{ce('cart')} SELECT YOUR DEVICE {ce('sparkle')}</b></blockquote>\n"
                f"{line}\n"
                f"<i>{ce('shield')} Pick your platform to view compatible panels, live demos &amp; direct APK downloads:</i>\n"
                f"{line}\n"
                f"{ce('down')} <b>Choose a category below:</b>"
            )
            buttons = [
                [InlineKeyboardButton("Root", callback_data="buy_cat_root",
                                      icon_custom_emoji_id=EMOJIS["shield"][1], style="primary"),
                 InlineKeyboardButton("Non-Root", callback_data="buy_cat_nonroot",
                                      icon_custom_emoji_id=EMOJIS["mobile"][1], style="primary")],
                [InlineKeyboardButton("iOS", callback_data="buy_cat_ios",
                                      icon_custom_emoji_id=EMOJIS["apple"][1], style="primary"),
                 InlineKeyboardButton("PC", callback_data="buy_cat_pc",
                                      icon_custom_emoji_id=EMOJIS["globe"][1], style="primary")],
                [InlineKeyboardButton("Back", callback_data="user_main",
                                      icon_custom_emoji_id=EMOJIS["back"][1], style="danger")]
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data.startswith("buy_cat_"):
            await query.answer()
            raw_cat = data.split("_", 2)[2]
            cat_norm = _normalize_prod_cat(raw_cat)
            if cat_norm not in ("root", "nonroot", "ios", "pc"):
                cat_norm = "root"
            context.user_data["last_cat"] = cat_norm
            products = await db.get_active_products_by_cat(cat_norm)
            cat_title = _category_title(cat_norm)
            cat_em = ce(_category_emoji_key(cat_norm))
            line = get_line(10)
            if not products:
                await safe_edit_text(
                    update, context,
                    f"<blockquote>{cat_em} <b>{cat_title} PANELS</b> {ce('sparkle')}</blockquote>\n"
                    f"{line}\n"
                    f"<i>{ce('warning')} No panels added in {cat_title} yet. Check back soon!</i>",
                    back_kb("user_buy_hack"),
                )
                return
            text = (
                f"<blockquote><b>{cat_em} {cat_title} PANELS {ce('fire')}</b></blockquote>\n"
                f"{line}\n"
                f"<i>{ce('rocket')} Tap any panel to view demo, download APK &amp; buy instantly:</i>\n"
                f"{ce('down')} <b>Available Panels ({len(products)}):</b>"
            )
            buttons = [
                [_prod_button(p, f"buy_prod_{p['id']}")]
                for p in products
            ]
            buttons.append([InlineKeyboardButton("Change Device", callback_data="user_buy_hack", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data.startswith("buy_prod_"):
            await query.answer()
            try:
                prod_id = int(data.split("_")[2])
            except (IndexError, ValueError):
                await safe_edit_text(update, context, f"<blockquote>{ce('fail')} Invalid panel.</blockquote>", back_kb("user_buy_hack"))
                return
            prod = await db.get_product(prod_id)
            if not prod:
                await safe_edit_text(
                    update, context,
                    f"<blockquote>{ce('fail')} Panel not found.</blockquote>",
                    back_kb("user_buy_hack"),
                )
                return
            prod_type = _normalize_prod_cat(prod.get("type"))
            last_cat = context.user_data.get("last_cat")
            if last_cat in ("root", "nonroot", "ios", "pc"):
                back_cb = f"buy_cat_{last_cat}"
            elif prod_type in ("root", "nonroot", "ios", "pc"):
                back_cb = f"buy_cat_{prod_type}"
            else:
                back_cb = "user_buy_hack"

            plans = await db.get_plans(prod_id)
            if plans:
                counts = await asyncio.gather(*(db.get_available_key_count(pl["id"]) for pl in plans))
                stock_map = {pl["id"]: cnt for pl, cnt in zip(plans, counts)}
            else:
                stock_map = {}
            global_dl_link = await db.get_setting("global_channel_link", "")
            text, markup = _build_product_card(prod, plans, stock_map, global_dl_link, back_cb)

            media_url = prod.get("media_url") or prod.get("image_url")
            media_type = prod.get("media_type") or ("photo" if prod.get("image_url") and not prod.get("media_url") else None)
            safe_prod_name = html.escape(str(prod.get("name", "Panel")))
            await safe_edit_screen(
                update, context, text, markup,
                media_url=media_url,
                media_type=media_type,
                header_text=f"<blockquote><b>{ce(_category_emoji_key(prod_type))} {safe_prod_name}</b></blockquote>",
            )

        elif data.startswith("prod_demo_"):
            try:
                prod_id = int(data.split("_")[2])
            except (IndexError, ValueError):
                await query.answer("Invalid panel.", show_alert=True)
                return
            prod = await db.get_product(prod_id)
            if not prod:
                await query.answer("Panel not found.", show_alert=True)
                return
            demo_url = prod.get("demo_url")
            demo_type = prod.get("demo_type")
            if not _is_valid_media(demo_url, demo_type):
                await query.answer("Demo video is not available for this panel yet.", show_alert=True)
                return
            await query.answer("Loading demo…")
            safe_name = html.escape(str(prod.get("name", "Panel")))
            global_dl_link = await db.get_setting("global_channel_link", "")
            prod_apk = prod.get("download_link")
            apk_url = prod_apk if _is_valid_http_url(prod_apk) else (global_dl_link if _is_valid_http_url(global_dl_link) else None)
            caption = (
                f"<blockquote><b>{ce('rocket')} DEMO: {safe_name} {ce('sparkle')}</b>\n"
                f"<i>Watch the live preview above, then download the APK or buy your key!</i></blockquote>"
            )
            btns = []
            if demo_type == "link" and _is_valid_http_url(demo_url):
                btns.append([InlineKeyboardButton("Open Demo Video", url=str(demo_url).strip(), icon_custom_emoji_id=EMOJIS["link"][1], style="primary")])
            action_row = [InlineKeyboardButton("Buy Plans", callback_data=f"buy_prod_{prod_id}", icon_custom_emoji_id=EMOJIS["cart"][1], style="success")]
            if apk_url:
                action_row.append(InlineKeyboardButton("Download APK", url=str(apk_url).strip(), icon_custom_emoji_id=EMOJIS["disk"][1], style="primary"))
            btns.append(action_row)
            btns.append([InlineKeyboardButton("Back to Panel", callback_data=f"buy_prod_{prod_id}", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
            await safe_edit_screen(
                update, context, caption, InlineKeyboardMarkup(btns),
                media_url=demo_url,
                media_type=demo_type,
                header_text=f"<blockquote><b>{ce('rocket')} DEMO: {safe_name}</b></blockquote>",
            )

        elif data.startswith("buy_plan_"):
            await query.answer()
            try:
                plan_id = int(data.split("_")[2])
            except (IndexError, ValueError):
                await safe_edit_text(update, context, f"<blockquote>{ce('fail')} Invalid plan.</blockquote>", back_kb("user_buy_hack"))
                return
            plan = await db.get_plan(plan_id)
            if not plan or "price" not in plan:
                await safe_edit_text(update, context, f"<blockquote>{ce('fail')} This plan is no longer available.</blockquote>", back_kb("user_buy_hack"))
                return

            # Check for reseller discount
            original_price = plan['price']
            final_price = original_price
            discount_text = ""
            is_reseller, discount_perc = await db.is_active_reseller(user_id)

            if is_reseller and discount_perc > 0:
                final_price = original_price * (1 - (discount_perc / 100))
                price_line = f"<b>Price:</b> ₹{final_price/100:.2f} <s>₹{original_price/100:.2f}</s>\n"
                discount_text = f"<i>({ce('gift')} Reseller Discount: {discount_perc}% applied)</i>\n"
            else:
                price_line = f"<b>Price:</b> ₹{final_price/100:.2f}\n"

            text = (
                f"<blockquote><b>{ce('cart')} PURCHASE CONFIRMATION</b></blockquote>\n\n"
                f"<b>Product:</b> {html.escape(str(plan['product_name']))}\n"
                f"<b>Duration:</b> {html.escape(str(plan['duration']))}\n"
                f"{price_line}"
                f"{discount_text}"
                f"{get_line(12)}\n"
                f"<i>Click below to generate your unique payment QR code (valid 15 min).</i>"
            )
            buttons = []
            user_data = await db.get_user(user_id)
            user_bal = user_data.get("balance", 0)
            
            if user_bal >= final_price:
                buttons.append([InlineKeyboardButton("PAY VIA WALLET BALANCE", callback_data=f"pay_bal_{plan_id}", icon_custom_emoji_id=EMOJIS["money"][1], style="success")])
            
            buttons.append([InlineKeyboardButton("GENERATE PAYMENT QR", callback_data=f"gen_qr_{plan_id}", icon_custom_emoji_id=EMOJIS["pay"][1], style="primary")])
            buttons.append([InlineKeyboardButton("CANCEL", callback_data=f"buy_prod_{plan['product_id']}", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")])
            
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        # ── Generate QR (PaymentManager SDK preferred, microservice fallback) ──
        elif data.startswith("gen_qr_"):
            await query.answer("Generating QR…")
            try:
                plan_id = int(data.split("_")[2])
            except (IndexError, ValueError):
                await safe_edit_text(update, context, f"<blockquote>{ce('fail')} Invalid plan.</blockquote>", back_kb("user_buy_hack"))
                return
            plan = await db.get_plan(plan_id)
            if not plan or "price" not in plan:
                await safe_edit_text(update, context, f"<blockquote>{ce('fail')} This plan is no longer available.</blockquote>", back_kb("user_buy_hack"))
                return

            # Check for reseller discount. Keep the payable amount in paise as
            # an integer through the order and database layers.
            price_paise = int(plan['price'])
            is_reseller, discount_perc = await db.is_active_reseller(user_id)
            if is_reseller:
                price_paise = int(round(price_paise * (1 - (discount_perc / 100))))

            if await _active_payment_gateway() == "razorpay":
                try:
                    await _send_razorpay_qr(
                        context,
                        user_id=user_id,
                        amount_paise=price_paise,
                        plan_id=plan_id,
                        order_type="PRODUCT",
                    )
                    try:
                        await query.message.delete()
                    except TelegramError:
                        pass
                except razorpay_checkout.PaymentConfigurationError:
                    await safe_edit_text(
                        update, context,
                        f"<blockquote>{ce('fail')} <b>Razorpay is not configured.</b>\n"
                        "Ask the admin to connect Razorpay in /admin → UPI Session.</blockquote>",
                        back_kb("user_buy_hack"),
                    )
                except razorpay_checkout.PaymentAuthenticationError:
                    await safe_edit_text(
                        update, context,
                        f"<blockquote>{ce('fail')} <b>Razorpay credentials were rejected.</b>\n"
                        "Ask the admin to check the Razorpay API keys.</blockquote>",
                        back_kb("user_buy_hack"),
                    )
                except Exception as exc:
                    logger.warning("Razorpay product QR creation failed (%s).", type(exc).__name__)
                    await safe_edit_text(
                        update, context,
                        f"<blockquote>{ce('fail')} <b>Razorpay QR generation failed.</b>\n"
                        "Please try again or contact support.</blockquote>",
                        back_kb("user_buy_hack"),
                    )
                return

            admin_upi = await db.get_setting("upi_id", "") or os.getenv("DEFAULT_UPI_ID", "").strip()
            if not admin_upi or "@" not in admin_upi:
                await safe_edit_text(
                    update, context,
                    f"<blockquote>{ce('fail')} <b>UPI ID is not configured.</b>\n"
                    f"Admin must set a valid UPI ID in the Admin Panel first.</blockquote>",
                    back_kb("user_buy_hack"),
                )
                return

            price_inr = price_paise / 100
            # ── Try PaymentManager SDK first ──────────────────────────────────
            pm = await _get_pm()
            if pm:
                try:
                    order = await asyncio.to_thread(pm.create, user_id=user_id, amount=price_inr)
                    order_id = order.id
                    expires_at = order.expires_at.strftime("%d %b %Y, %I:%M %p IST")

                    # Store fund_request in DB with PENDING status (Paise)
                    stored = await db.create_fund_request_with_order(
                        user_id, order_id, plan_id, price_paise, "PRODUCT",
                        payment_gateway="fam",
                    )
                    if not stored:
                        try:
                            await asyncio.to_thread(pm.cancel, order_id)
                        except Exception:
                            pass
                        raise RuntimeError("The payment order could not be saved.")

                    # Pure QR image (no Razorpay/brand poster) with complete payment description
                    qr_photo = io.BytesIO(order.qr_image)
                    qr_photo.name = f"{order_id}.png"
                    caption = await _build_qr_caption(
                        order_type="PRODUCT",
                        amount=price_inr,
                        order_id=order_id,
                        plan_id=plan_id,
                        expires_text=expires_at,
                    )
                    buttons = [
                        [InlineKeyboardButton("I'VE PAID", callback_data=f"verify_pay_{order_id}", icon_custom_emoji_id=EMOJIS["success"][1], style="success")],
                        [InlineKeyboardButton("Copy Order ID", copy_text=CopyTextButton(text=order_id))],
                        [InlineKeyboardButton("Generate New QR", callback_data=f"gen_qr_{plan_id}", icon_custom_emoji_id=EMOJIS["refresh"][1], style="primary")],
                        [InlineKeyboardButton("Cancel", callback_data=f"buy_plan_{plan_id}", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
                    ]
                    try:
                        await query.message.delete()
                    except Exception:
                        pass
                    msg = await context.bot.send_photo(
                        chat_id=user_id,
                        photo=qr_photo,
                        caption=caption,
                        reply_markup=InlineKeyboardMarkup(buttons),
                        parse_mode=ParseMode.HTML,
                    )

                    # Schedule expiration job (15 minutes = 900 seconds).
                    context.job_queue.run_once(
                        qr_expiration_job,
                        when=900,
                        data={"chat_id": user_id, "message_id": msg.message_id, "order_id": order_id},
                    )
                    return

                except Exception as pm_err:
                    logger.error(f"PaymentManager create failed: {pm_err}")

            await safe_edit_text(
                update,
                context,
                f"<blockquote>{ce('fail')} <b>Payment QR generation failed.</b>\n"
                f"Please try again in a moment or contact support.</blockquote>",
                back_kb("user_buy_hack"),
            )
            return


        # ── Verify payment (user clicks I'VE PAID) ────────────────────────────
        elif data.startswith("verify_pay_"):
            await query.answer("Verifying payment…", show_alert=False)
            order_id  = data[len("verify_pay_"):]

            req = await db.get_fund_request_by_order(order_id)
            if not req:
                await query.answer("Order not found. Contact support.", show_alert=True)
                return

            # Telegram may deliver the same callback more than once. Never
            # consume another key or credit a wallet for a completed request.
            current_status = req.get("status", "PENDING")
            if current_status in {
                "APPROVED", "PAID", "PAID_NO_STOCK", "REJECTED_DUPLICATE_UTR",
            }:
                await query.answer("This payment was already processed.", show_alert=True)
                return
            if current_status in {"EXPIRED", "CANCELLED"}:
                await query.answer("This QR has expired. Generate a new QR to pay.", show_alert=True)
                return
            if current_status == "PROCESSING":
                await query.answer("Payment is already being processed. Please wait.", show_alert=True)
                return

            gateway = req.get("payment_gateway", "fam")
            if gateway not in ("fam", "razorpay"):
                gateway = "fam"
            pm = None
            result = None
            if gateway == "razorpay":
                settings = await _payment_settings()
                if (
                    not settings["razorpay_key_id"]
                    or not settings["razorpay_key_secret"]
                    or settings["razorpay_credentials_error"]
                ):
                    await query.answer(
                        "Razorpay credentials are unavailable. Contact the admin.",
                        show_alert=True,
                    )
                    return
                try:
                    result = await asyncio.to_thread(
                        razorpay_checkout.verify_qr_payment,
                        order_id,
                        int(req.get("amount_requested", 0)),
                        settings["razorpay_key_id"],
                        settings["razorpay_key_secret"],
                    )
                except Exception as exc:
                    logger.warning("Razorpay payment verification failed (%s).", type(exc).__name__)
                    await query.answer(
                        "Razorpay could not be reached. Please try verification again.",
                        show_alert=True,
                    )
                    return
            else:
                pm = await _get_pm()

            if pm or result is not None:
                try:
                    if result is None:
                        result = await asyncio.to_thread(pm.verify, order_id)
                    logger.info(
                        "Payment verify result for gateway=%s order=%s verified=%s status=%s",
                        gateway, order_id, result.get("verified"), result.get("status"),
                    )
                    if result.get("verified") and result.get("status") == "verified":
                        # Payment verified via PM — proceed with key delivery
                        utr = result.get("utr", "N/A")
                        txn_id = result.get("transaction_id", utr)
                        sender_name = result.get("sender_name", "Unknown")
                        payment_time = result.get("payment_time_ist", "")

                        # Anti-replay: reject a UTR or transaction id already
                        # attached to a different order.
                        references = {
                            ref for ref in (utr, txn_id)
                            if ref and ref != "N/A"
                        }
                        used_references = [
                            await db.is_payment_reference_already_used(
                                ref, except_order_id=order_id
                            )
                            for ref in references
                        ]
                        if any(used_references):
                            # Do not write the already-used reference onto
                            # this order: the unique replay index must remain
                            # owned by the original payment.
                            await db.update_fund_request_by_order(
                                order_id,
                                "REJECTED_DUPLICATE_UTR",
                                sender_name=sender_name,
                                payment_time=payment_time,
                            )
                            await safe_edit_text(update, context,
                                f"<blockquote>{ce('fail')} <b>This payment reference (UTR) "
                                f"has already been used to claim a key.</b>\n\n"
                                f"<code>{order_id}</code></blockquote>", back_kb("user_main"))
                            return

                        # Handle balance top-up. SDK-generated fund orders use
                        # ORD-* IDs, so plan_id=None is the reliable marker.
                        if req.get("order_type") == "FUND" or (
                            not req.get("order_type") and req.get("plan_id") is None
                        ):
                            funded, fund_req = await db.approve_fund_request(
                                order_id,
                                utr=utr,
                                transaction_id=txn_id,
                                sender_name=sender_name,
                                payment_time=payment_time,
                            )
                            if not funded:
                                await query.answer(
                                    "This payment is already being processed or was completed.",
                                    show_alert=True,
                                )
                                return
                            fund_amt = float(req.get("amount_requested", 0)) / 100
                            try:
                                await query.message.delete()
                            except Exception:
                                pass
                            await _send_text_with_optional_effect(
                                context.bot, user_id,
                                f"<blockquote>{ce('success')} <b>FUNDS ADDED SUCCESSFULLY!</b></blockquote>\n\n"
                                f"₹{fund_amt:.2f} has been added to your wallet.\n"
                                f"<b>New Balance:</b> ₹{((await db.get_user(user_id)).get('balance', 0)/100):.2f}",
                                main_menu_kb(),
                                message_effect_id=EFFECT_PARTY,
                            )
                            return

                        # Claim the request before consuming stock. This keeps
                        # duplicate callback deliveries from issuing two keys.
                        claimed, _claim = await db.begin_payment_fulfillment(
                            order_id,
                            utr=utr,
                            transaction_id=txn_id,
                            sender_name=sender_name,
                            payment_time=payment_time,
                        )
                        if not claimed:
                            await query.answer(
                                "This payment is already being processed or was completed.",
                                show_alert=True,
                            )
                            return

                        # Check if key was already delivered by an older
                        # payment-service integration
                        if result.get("delivered_key"):
                            info = {
                                "key": result.get("delivered_key"),
                                "product": result.get("product_info", "Premium Hack").split(" - ")[0],
                                "duration": result.get("product_info", "N/A").split(" - ")[-1],
                                "expiry": (datetime.now() + timedelta(days=30)).isoformat()
                            }
                            success = True
                        else:
                            # Deliver key automatically via bot DB
                            success, msg, info = await _fulfill_plan_key(user_id, req["plan_id"], amount_paise=req.get("amount_requested"))

                        if success:
                            await db.update_fund_request_by_order(order_id, "APPROVED",
                                    utr=utr, transaction_id=txn_id, sender_name=sender_name,
                                    payment_time=payment_time, key_value=info.get("key"))
                            key_text = (
                                f"<blockquote><b>{ce('success')} PAYMENT VERIFIED! {ce('star')}</b></blockquote>\n\n"
                                f"<b>Transaction ID:</b> <code>{txn_id}</code>\n"
                                f"<b>UTR:</b> <code>{utr}</code>\n"
                                f"{get_line(12)}\n"
                                f"<b>Product:</b> {info['product']}\n"
                                f"<b>Duration:</b> {info['duration']}\n"
                                f"<b>Expiry:</b> {info['expiry'][:10]}\n\n"
                                f"<blockquote><b>{ce('key')} YOUR PREMIUM KEY:</b></blockquote>\n"
                                f"<code>{info['key']}</code>\n\n"
                                f"<i>Thank you for your purchase! Enjoy! {ce('fire')}</i>"
                            )
                            try: await query.message.delete()
                            except Exception: pass
                            delivered_kb = InlineKeyboardMarkup([
                                [InlineKeyboardButton("Copy Key", copy_text=CopyTextButton(text=str(info['key'])), style="success")],
                                *main_menu_kb().inline_keyboard,
                            ])
                            delivered_msg = await _send_text_with_optional_effect(
                                context.bot, user_id, key_text, delivered_kb,
                                message_effect_id=EFFECT_PARTY,
                            )
                            if getattr(delivered_msg, "message_id", None):
                                await _pin_message_safe(context.bot, user_id, delivered_msg.message_id, disable_notification=True)

                            user_obj = await db.get_user(user_id)
                            uname = (user_obj.get("username") or "").lstrip("@")
                            fname = html.escape(user_obj.get("first_name") or "")
                            expected_amount = req.get("amount_requested", 0)
                            await notify_admins(context, (
                                f"<blockquote><b>{ce('success')} AUTO PAYMENT SUCCESS — KEY DELIVERED</b></blockquote>\n"
                                f"{get_line(12)}\n"
                                f"<b>User:</b> <code>{user_id}</code> ({fname} @{html.escape(uname)})\n"
                                f"<b>Order:</b> <code>{order_id}</code>\n"
                                f"<b>Amount:</b> ₹{expected_amount/100:.2f}\n"
                                f"<b>UTR:</b> <code>{utr}</code>\n"
                                f"<b>Txn ID:</b> <code>{txn_id}</code>\n"
                                f"<b>Sender:</b> {html.escape(str(sender_name))}\n"
                                f"<b>Delivered Key:</b> <code>{html.escape(str(info['key']))}</code>"),
                                reply_markup=_build_new_member_kb(user_id, uname))
                        else:
                            await db.update_fund_request_by_order(order_id, "PAID_NO_STOCK",
                                    utr=utr, transaction_id=txn_id, sender_name=sender_name,
                                    payment_time=payment_time)
                            await safe_edit_text(update, context,
                                f"<blockquote>{ce('warning')} <b>Payment received but key delivery failed: {msg}</b>\n"
                                f"Please contact support with Order ID: <code>{order_id}</code></blockquote>",
                                back_kb("user_main"))
                            await notify_admins(
                                context,
                                f"<blockquote><b>{ce('siren')} URGENT: PAID BUT OUT OF STOCK!</b></blockquote>\n"
                                f"<b>User ID:</b> <code>{user_id}</code>\n"
                                f"<b>Order ID:</b> <code>{order_id}</code>\n"
                                f"<b>UTR:</b> <code>{html.escape(str(utr))}</code>\n"
                                f"<b>Error:</b> {html.escape(str(msg))}",
                                reply_markup=InlineKeyboardMarkup([
                                    [InlineKeyboardButton("User Info", callback_data=f"adm_uinfo_{user_id}", icon_custom_emoji_id=EMOJIS["search"][1], style="primary")],
                                    [InlineKeyboardButton("Copy Order ID", copy_text=CopyTextButton(text=str(order_id)))],
                                ]),
                                pin=True,
                            )
                        return

                    elif result.get("status") in ("expired", "cancelled"):
                        await query.answer(f"Order {result['status']}. Use /pay again.", show_alert=True)
                        return
                    else:
                        # Not verified yet — show popup alert so QR stays visible
                        msg = result.get("message", "UPI payments may take up to 2 minutes.")
                        if "not found" in msg.lower() or "no matching" in msg.lower():
                            msg = "Please wait a moment and try again. UPI payments may take up to 2 minutes."
                        elif "expired" in msg.lower():
                            msg = "This QR/order has expired. Please generate a new QR from the store."
                        alert = f"❌ Payment Not Received Yet\n\n{msg}\n\nOrder ID: {order_id}"[:200]
                        try:
                            await query.answer(alert, show_alert=True)
                        except Exception:
                            pass
                        return

                except Exception as pm_err:
                    logger.error(f"PM verify failed: {pm_err}")

            await query.answer(
                "Payment verification is temporarily unavailable. Please try again.",
                show_alert=True,
            )
            return


        # ── Downloads ─────────────────────────────────────────────────────────
        elif data == "user_downloads":
            await query.answer()
            channel_link = await db.get_setting("global_channel_link", "https://t.me/YourDownloadChannel")
            text = (
                f"<blockquote><b>{ce('disk')} DOWNLOAD PREMIUM APK &amp; FILES {ce('disk')}</b></blockquote>\n\n"
                f"<i>All our highly secured, premium, and updated files are securely hosted on our private channel!</i>\n"
                f"{get_line(12)}\n\n"
                f"<b>{ce('star')} WHAT YOU GET:</b>\n"
                f"<b>{ce('success')} Latest APK Updates</b>\n"
                f"<b>{ce('success')} 100% Virus Free &amp; Secure</b>\n"
                f"<b>{ce('success')} All Configs &amp; Scripts</b>\n"
                f"<b>{ce('success')} Complete Installation Guides</b>\n"
                f"{get_line(12)}\n\n"
                f"👇 <i>Tap the button below to access the Download Channel!</i>"
            )
            buttons = [
                [InlineKeyboardButton("ACCESS DOWNLOAD CHANNEL", url=channel_link, style="primary", icon_custom_emoji_id=EMOJIS["outbox"][1])],
                [InlineKeyboardButton("BUY HACK", callback_data="user_buy_hack", icon_custom_emoji_id=EMOJIS["cart"][1], style="primary")],
                [InlineKeyboardButton("Back", callback_data="user_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons),
                                 link_preview_options=LinkPreviewOptions(is_disabled=True))

        elif data == "user_how_to":
            await query.answer()
            text = await db.get_setting("how_to_text")
            vid = await db.get_setting("how_to_video")
            dl_channel = await db.get_setting("global_channel_link", "")
            setup_url = await db.get_setting("setup_video_url", None)
            setup_type = await db.get_setting("setup_video_type", None)
            buttons = []
            if _is_valid_media(setup_url, setup_type):
                buttons.append([InlineKeyboardButton("Watch Setup Video", callback_data="user_setup_video", style="success", icon_custom_emoji_id=EMOJIS["rocket"][1])])
            if vid and _is_valid_http_url(vid):
                buttons.append([InlineKeyboardButton("Tutorial / Channel Link", url=vid, style="primary", icon_custom_emoji_id=EMOJIS["link"][1])])
            if dl_channel and _is_valid_http_url(dl_channel) and dl_channel != vid:
                buttons.append([InlineKeyboardButton("Download Channel", url=dl_channel, style="primary", icon_custom_emoji_id=EMOJIS["disk"][1])])

            buttons.append([InlineKeyboardButton("BUY PANEL", callback_data="user_buy_hack", icon_custom_emoji_id=EMOJIS["cart"][1], style="primary")])
            buttons.append([InlineKeyboardButton("Back", callback_data="user_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons),
                                 link_preview_options=LinkPreviewOptions(is_disabled=True))

        elif data == "user_setup_video":
            setup_url = await db.get_setting("setup_video_url", None)
            setup_type = await db.get_setting("setup_video_type", None)
            if not _is_valid_media(setup_url, setup_type):
                await query.answer("Setup video is not uploaded yet.", show_alert=True)
                return
            await query.answer("Sending setup video…")
            setup_caption = await db.get_setting("setup_video_caption", None) or (
                f"<blockquote><b>{ce('rocket')} QUICK SETUP GUIDE</b></blockquote>\n\n"
                f"<i>Follow this guide to buy, download APK &amp; activate your key!</i>"
            )
            setup_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("Open Store", callback_data="user_buy_hack", icon_custom_emoji_id=EMOJIS["cart"][1], style="success")],
                [InlineKeyboardButton("Back", callback_data="user_how_to", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ])
            await safe_edit_screen(
                update, context, setup_caption, setup_kb,
                media_url=setup_url,
                media_type=setup_type,
                header_text=f"<blockquote><b>{ce('rocket')} QUICK SETUP GUIDE</b></blockquote>",
            )

        elif data == "user_balance":
            await query.answer()
            user_data = await db.get_user(user_id)
            bal = user_data.get("balance", 0) / 100
            text = (
                f"<blockquote><b>{ce('card')} YOUR WALLET BALANCE</b></blockquote>\n\n"
                f"<b>Available Funds:</b> ₹{bal:.2f}\n"
                f"{get_line(12)}\n"
                f"<i>Ready to get some hacks or need more funds?</i>"
            )
            buttons = [
                [InlineKeyboardButton("BUY HACK", callback_data="user_buy_hack", icon_custom_emoji_id=EMOJIS["cart"][1], style="primary"),
                 InlineKeyboardButton("ADD FUND", callback_data="user_add_funds", icon_custom_emoji_id=EMOJIS["money"][1], style="success")],
                [InlineKeyboardButton("Back", callback_data="user_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data == "user_referral":
            await query.answer()
            user_data = await db.get_user(user_id)
            bot_username = await _get_bot_username(context.bot)
            ref_link = f"https://t.me/{bot_username}?start=ref_{user_id}"
            # Plain-text share message: Telegram share/url does NOT parse HTML
            # and automatically prepends `url`, so never include <tg-emoji> or duplicate the URL.
            share_msg = (
                "\n🔥 Hack Store — Premium Panels & Instant Keys\n"
                "⚡ Instant 24/7 Delivery • Safe & Trusted\n"
                "🛡️ Root • Non-Root • iOS • PC"
            )
            share_url = f"https://t.me/share/url?url={quote(ref_link, safe='')}&text={quote(share_msg)}"
            text = (
                f"{ce('gift')} <b>—— REFERRAL PROGRAM ——</b> {ce('gift')}\n\n"
                f"<blockquote><i>{ce('fire')} Invite your friends and earn <b>15% LIFETIME COMMISSION</b> on every purchase!</i></blockquote>\n"
                f"{get_line(10)}\n"
                f"{ce('stats')} <b>Your Referral Stats:</b>\n"
                f"{ce('user')} <b>Total Referrals:</b> <code>{user_data.get('total_referrals', 0)}</code>\n"
                f"{ce('money')} <b>Total Earnings:</b> <code>₹{user_data.get('referral_earnings', 0)/100:.2f}</code>\n"
                f"{get_line(10)}\n"
                f"{ce('link')} <b>Your Invite Link:</b>\n"
                f"<code>{ref_link}</code>\n\n"
                f"<i>{ce('down')} Share the rich invite card WITH an <b>Open Store</b> button:</i>"
            )
            buttons = [
                [InlineKeyboardButton("Share with Button", switch_inline_query=f"ref_{user_id}", style="success", icon_custom_emoji_id=EMOJIS["rocket"][1])],
                [InlineKeyboardButton("Quick Share Link", url=share_url, style="primary", icon_custom_emoji_id=EMOJIS["outbox"][1])],
                [InlineKeyboardButton("Copy Invite Link", copy_text=CopyTextButton(text=ref_link))],
                [InlineKeyboardButton("Back", callback_data="user_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data == "user_leaderboard":
            await query.answer()
            leaders = await db.get_leaderboard()
            if not leaders:
                await safe_edit_text(
                    update, context,
                    f"<blockquote>{ce('warning')} No leaderboard data yet. Be the first to buy!</blockquote>",
                    back_kb("user_main"),
                )
                return
            text = (
                f"<blockquote><b>{ce('trophy')} TOP VIP HACKERS {ce('trophy')}</b></blockquote>\n\n"
                f"<i>Top 10 users based on purchases!</i>\n{get_line(12)}\n\n"
            )
            medals = [ce('gold1'), ce('silver'), ce('bronze')] + [ce('medal')] * 7
            board_lines = []
            for i, leader in enumerate(leaders):
                board_lines.append(f"{medals[i]} <b>{html.escape(str(leader['first_name']))}</b> ➖ ₹{leader['total_spent']/100:.2f}")
            text += "<blockquote expandable>" + "\n".join(board_lines) + "</blockquote>"
            text += f"\n\n{get_line(12)}\n<i>Buy more to get on the Leaderboard!</i>"
            buttons = [
                [InlineKeyboardButton("BUY HACK", callback_data="user_buy_hack", icon_custom_emoji_id=EMOJIS["cart"][1], style="primary")],
                [InlineKeyboardButton("Back", callback_data="user_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data == "user_faq":
            await query.answer()
            faq = await db.get_setting("faq_text")
            tos = await db.get_setting("tos_text")
            text = (
                f"<blockquote><b>{ce('books')} FAQ &amp; TERMS OF SERVICE</b></blockquote>\n\n"
                f"<b>{ce('sparkle')} FAQ:</b>\n<blockquote expandable><i>{faq}</i></blockquote>\n\n"
                f"{get_line(12)}\n"
                f"<b>{ce('sparkle')} TERMS OF SERVICE:</b>\n<blockquote expandable><i>{tos}</i></blockquote>\n\n"
                f"<i>By using this bot, you agree to these terms.</i>"
            )
            buttons = [
                [InlineKeyboardButton("SUPPORT", callback_data="user_contact", icon_custom_emoji_id=EMOJIS["contact"][1], style="primary")],
                [InlineKeyboardButton("Back", callback_data="user_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data == "user_profile":
            await query.answer()
            await context.bot.send_chat_action(chat_id=query.message.chat_id, action=ChatAction.UPLOAD_PHOTO)
            user_data = await db.get_user(user_id)
            keys_count = await db.get_user_keys_count(user_id)
            total_spent = user_data.get("total_spent", 0) / 100
            safe_name = html.escape(str(user_data.get("first_name") or "User"))
            safe_uname = html.escape(str(user_data.get("username") or "N/A"))
            text = (
                f"{ce('user')} <b>—— USER PROFILE ——</b> {ce('user')}\n\n"
                f"<blockquote>"
                f"{ce('memo')} <b>ID:</b> <code>{user_data.get('user_id')}</code>\n"
                f"{ce('name_icon')} <b>Name:</b> <b>{safe_name}</b>\n"
                f"{ce('link')} <b>Username:</b> @{safe_uname}\n"
                f"{ce('time')} <b>Joined:</b> <b>{(user_data.get('joined_date') or '')[:10]}</b>"
                f"</blockquote>\n"
                f"{get_line(10)}\n"
                f"{ce('money')} <b>Balance:</b> <code>₹{user_data.get('balance', 0)/100:.2f}</code>\n"
                f"{ce('stats')} <b>Spent:</b> <code>₹{total_spent:.2f}</code>\n"
                f"{ce('key')} <b>Keys:</b> <code>{keys_count}</code>\n"
                f"{get_line(10)}\n"
                f"<i>{ce('sparkle')} Profile fetches your current Telegram Photo.</i>"
            )
            buttons = [
                [InlineKeyboardButton("MY KEYS", callback_data="user_my_keys_0", icon_custom_emoji_id=EMOJIS["key"][1], style="primary"),
                 InlineKeyboardButton("ADD FUND", callback_data="user_add_funds", icon_custom_emoji_id=EMOJIS["money"][1], style="success")],
                [InlineKeyboardButton("Copy My ID", copy_text=CopyTextButton(text=str(user_id)))],
                [InlineKeyboardButton("Back", callback_data="user_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            kb = InlineKeyboardMarkup(buttons)
            try:
                photos = await context.bot.get_user_profile_photos(user_id, limit=1)
                photo_id = (
                    photos.photos[0][-1].file_id if photos.total_count > 0
                    else await db.get_setting("default_pfp")
                )
                await safe_edit_screen(
                    update, context, text, kb,
                    media_url=photo_id,
                    media_type="photo",
                )
            except Exception as e:
                logger.error(f"Error fetching profile photo: {e}")
                await safe_edit_text(update, context, text, kb)

        elif data.startswith("user_my_keys_"):
            await query.answer()
            page = int(data.split("_")[3])
            limit = 5
            offset = page * limit
            total_keys = await db.get_user_keys_count(user_id)
            keys = await db.get_user_keys(user_id, offset, limit)
            if total_keys == 0:
                await safe_edit_text(
                    update, context,
                    f"<blockquote>{ce('fail')} You do not have any active keys.</blockquote>",
                    back_kb("user_main"),
                )
                return
            text = f"<blockquote><b>{ce('key')} YOUR PURCHASE HISTORY {ce('star')}</b></blockquote>\n\n"
            key_entries = []
            copy_row = []
            for idx, k in enumerate(keys, start=1):
                key_entries.append(
                    f"{idx}. {ce('game')} <b>{html.escape(str(k['name']))}</b> ({html.escape(str(k['duration']))})\n"
                    f"<code>{html.escape(str(k['key_value']))}</code>\n"
                    f"{ce('time')} <b>Expiry:</b> {str(k['expiry_date'])[:10]}\n"
                    f"{get_line(10)}"
                )
                copy_row.append(
                    InlineKeyboardButton(
                        f"Copy #{idx}",
                        copy_text=CopyTextButton(text=str(k['key_value'])),
                    )
                )
            text += "<blockquote expandable>" + "\n".join(key_entries) + "</blockquote>"
            total_pages = max(1, math.ceil(total_keys / limit))
            buttons = pagination_kb(page, total_pages, "user_my_keys", "user_main")
            if copy_row:
                # Insert copy buttons in compact rows of up to 3
                for i in range(0, len(copy_row), 3):
                    buttons.insert(-1, copy_row[i:i+3])
            # Add Buy Hack to the loop
            buttons.insert(-1, [InlineKeyboardButton("BUY MORE HACKS", callback_data="user_buy_hack", icon_custom_emoji_id=EMOJIS["cart"][1], style="primary")])
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data == "user_stock":
            await query.answer()
            items = await db.get_stock_overview()
            if not items:
                await safe_edit_text(
                    update, context,
                    f"<blockquote>{ce('warning')} No stock available right now.</blockquote>",
                    back_kb("user_main"),
                )
                return
            total_keys = sum(it["total_ready"] for it in items)
            total_auto = sum(1 for it in items for pl in it["plans"] if pl["api_auto"])
            cat_order = [
                ("root", "ROOT", ce("shield")),
                ("nonroot", "NON-ROOT", ce("mobile")),
                ("ios", "iOS / iPAD", ce("apple")),
                ("pc", "PC / EMULATOR", ce("globe")),
                ("both", "ALL DEVICES", ce("sparkle")),
            ]
            grouped = {k: [] for k, _, _ in cat_order}
            for it in items:
                ck = it["type"] if it["type"] in grouped else "both"
                grouped[ck].append(it)

            parts = [
                f"<blockquote><b>{ce('stock')} LIVE STOCK</b>\n"
                f"<i>Panels: <b>{len(items)}</b>  ·  Ready: <b>{total_keys}</b>  ·  Auto API: <b>{total_auto}</b></i></blockquote>"
            ]
            for ck, label, icon_html in cat_order:
                prods = grouped[ck]
                if not prods:
                    continue
                sec_lines = [f"<b>{icon_html} {label}</b>"]
                for p in prods:
                    badge = (
                        f"{ce('success')} <b>{p['total_ready']} ready</b>"
                        if p["total_ready"] > 0
                        else (f"{ce('fire')} <b>Auto Key</b>" if p["has_auto"] else f"{ce('fail')} <i>Out</i>")
                    )
                    sec_lines.append(f"\n<b>{html.escape(p['name'])}</b>  —  {badge}")
                    if not p["plans"]:
                        sec_lines.append("  <code>No plans yet</code>")
                    for pl in p["plans"]:
                        pr = pl["price"] / 100.0
                        pr_txt = f"₹{int(pr)}" if pr.is_integer() else f"₹{pr:.2f}"
                        if pl["count"] > 0:
                            st_txt = f"{pl['count']} left" + (" + Auto" if pl["api_auto"] else "")
                        elif pl["api_auto"]:
                            st_txt = "Auto Key"
                        else:
                            st_txt = "Out"
                        sec_lines.append(f"  <code>{html.escape(pl['duration'])} · {pr_txt}  —  {st_txt}</code>")
                parts.append("<blockquote>" + "\n".join(sec_lines) + "</blockquote>")

            text = "\n".join(parts)
            buttons = [
                [
                    InlineKeyboardButton("Root", callback_data="cat_root", icon_custom_emoji_id=EMOJIS["shield"][1], style="primary"),
                    InlineKeyboardButton("Non-Root", callback_data="cat_nonroot", icon_custom_emoji_id=EMOJIS["mobile"][1], style="primary"),
                ],
                [
                    InlineKeyboardButton("iOS", callback_data="cat_ios", icon_custom_emoji_id=EMOJIS["apple"][1], style="primary"),
                    InlineKeyboardButton("PC", callback_data="cat_pc", icon_custom_emoji_id=EMOJIS["globe"][1], style="primary"),
                ],
                [
                    InlineKeyboardButton("Refresh", callback_data="user_stock", icon_custom_emoji_id=EMOJIS["refresh"][1], style="success"),
                    InlineKeyboardButton("Back", callback_data="user_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger"),
                ],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data == "user_add_funds":
            await prompt_add_funds(update, context)
            return

        elif data.startswith("add_f_"):
            if data == "add_f_manual":
                # Initialize keypad with 0
                text = f"<blockquote><b>{ce('money')} ENTER CUSTOM AMOUNT</b></blockquote>\n\nAmount: <b>₹0</b>\n\n<i>Use the keypad below to enter amount.</i>"
                buttons = _get_keypad_kb("0")
                await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))
                return

            # Predefined amount
            amt = float(data.split("_")[2])
            await query.answer(f"Preparing QR for ₹{amt}…")
            await _process_add_fund(update, context, amt)
            return

        elif data.startswith("kp_"):
            val = data.split("_")[1]
            current = str(context.user_data.get("kp_val", "0"))
            
            if val == "clear":
                new_val = "0"
            elif val == "ok":
                amt = float(current)
                if amt < 1:
                    await query.answer("Minimum amount is ₹1", show_alert=True)
                    return
                await query.answer(f"Confirming ₹{amt}…")
                context.user_data["kp_val"] = "0" # reset for next time
                await _process_add_fund(update, context, amt)
                return
            else:
                if current == "0":
                    new_val = val
                else:
                    if len(current) < 6: # Max 6 digits
                        new_val = current + val
                    else:
                        new_val = current
                        await query.answer("Max limit reached!")

            context.user_data["kp_val"] = new_val
            text = f"<blockquote><b>{ce('money')} ENTER CUSTOM AMOUNT</b></blockquote>\n\nAmount: <b>₹{new_val}</b>\n\n<i>Use the keypad below to enter amount.</i>"
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(_get_keypad_kb(new_val)))
            return

        # ── Pay via Balance ────────────────────────────────────────────────────
        elif data.startswith("pay_bal_"):
            try:
                plan_id = int(data.split("_")[2])
            except (IndexError, ValueError):
                await query.answer("Invalid plan.", show_alert=True)
                return
            plan = await db.get_plan(plan_id)
            if not plan or "price" not in plan:
                await query.answer("This plan is no longer available.", show_alert=True)
                return
            user_data = await db.get_user(user_id)
            
            # Recalculate price for security
            price = float(plan['price'])
            is_reseller, discount_perc = await db.is_active_reseller(user_id)
            if is_reseller:
                price = price * (1 - (discount_perc / 100))
            
            if user_data.get("balance", 0) < price:
                await query.answer("Insufficient balance!", show_alert=True)
                return

            await query.answer("Processing payment…", show_alert=False)

            # Atomic balance deduction prevents double-tap duplicate key generation
            charge_paise = int(round(price))
            debited_user = await asyncio.to_thread(
                db.db.users.find_one_and_update,
                {"_id": user_id, "balance": {"$gte": charge_paise}},
                {"$inc": {"balance": -charge_paise}},
                return_document=ReturnDocument.AFTER,
            )
            if not debited_user:
                await query.answer("Insufficient balance or payment already processing!", show_alert=True)
                return

            # Process automated key delivery (local stock first -> AnixMods API if linked)
            success, msg, delivery_data = await _fulfill_plan_key(user_id, plan_id, amount_paise=charge_paise)
            
            if success:
                # Update total spent
                await asyncio.to_thread(db.db.users.update_one, {"_id": user_id}, {"$inc": {"total_spent": int(price)}})
                
                text = (
                    f"<blockquote>{ce('success')} <b>PAYMENT SUCCESSFUL!</b></blockquote>\n\n"
                    f"₹{price/100:.2f} has been deducted from your wallet.\n\n"
                    f"<b>{ce('game')} Product:</b> {html.escape(str(delivery_data['product']))}\n"
                    f"<b>{ce('time')} Duration:</b> {html.escape(str(delivery_data['duration']))}\n"
                    f"<b>{ce('key')} Your Key:</b> <code>{html.escape(str(delivery_data['key']))}</code>\n"
                    f"<b>{ce('time')} Expiry:</b> {delivery_data['expiry'][:16].replace('T', ' ')}\n\n"
                    f"<i>{ce('rocket')} Thank you for choosing Hack Store!</i>"
                )
                delivered_kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("Copy Key", copy_text=CopyTextButton(text=str(delivery_data['key'])), style="success")],
                    *main_menu_kb().inline_keyboard,
                ])
                try:
                    await query.message.delete()
                except Exception:
                    pass
                delivered_msg = await _send_text_with_optional_effect(
                    context.bot, user_id, text, delivered_kb,
                    message_effect_id=EFFECT_PARTY,
                )
                if getattr(delivered_msg, "message_id", None):
                    await _pin_message_safe(context.bot, user_id, delivered_msg.message_id, disable_notification=True)

                # Notify Admins
                user_obj = await db.get_user(user_id)
                uname = (user_obj.get("username") or "").lstrip("@")
                fname = html.escape(user_obj.get("first_name") or "")
                await notify_admins(context, (
                    f"<blockquote><b>{ce('money')} NEW WALLET PURCHASE</b></blockquote>\n"
                    f"<b>{ce('user')} User:</b> <code>{user_id}</code> ({fname} @{html.escape(uname)})\n"
                    f"<b>{ce('bag')} Product:</b> {html.escape(str(delivery_data['product']))} ({html.escape(str(delivery_data['duration']))})\n"
                    f"<b>{ce('money')} Amount:</b> ₹{price/100:.2f}\n"
                    f"<b>{ce('key')} Key Delivered:</b> <code>{html.escape(str(delivery_data['key']))}</code>"
                ), reply_markup=_build_new_member_kb(user_id, uname))
            else:
                # Refund balance if key delivery fails
                await db.update_balance(user_id, int(price))
                await safe_edit_text(
                    update, context,
                    f"<blockquote>{ce('fail')} <b>PURCHASE FAILED</b></blockquote>\n\n"
                    f"Error: {msg}\nYour balance has been refunded. Please contact support.",
                    main_menu_kb()
                )
            return

        elif data == "user_contact":
            await query.answer()
            sup_user = await db.get_setting("support_user")
            text = (
                f"{ce('contact')} <b>—— SUPPORT DESK ——</b> {ce('contact')}\n\n"
                f"<blockquote><i>{ce('sparkle')} For direct support, questions, or issue resolution, contact our admin or open a ticket below.</i></blockquote>\n"
                f"{get_line(10)}\n"
                f"{ce('admin')} <b>Admin:</b> {html.escape(str(sup_user))}"
            )
            buttons = [
                [InlineKeyboardButton("Open Support Ticket", callback_data="user_ticket", style="primary", icon_custom_emoji_id=EMOJIS["ticket"][1])],
                [InlineKeyboardButton("Back", callback_data="user_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

    except Exception:
        logger.error(f"Error in user callbacks: {traceback.format_exc()}")
        try:
            await query.answer("Temporary issue — please tap again.", show_alert=True)
        except Exception:
            pass


# ==============================================================================
# 9. ADMIN HANDLERS
# ==============================================================================
@staff_required
async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    kb = await admin_menu_kb(user_id)
    header = await _admin_header_text()
    await update.message.reply_text(
        header,
        reply_markup=kb, parse_mode=ParseMode.HTML,
    )


@staff_required
async def handle_admin_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    user_id = query.from_user.id

    # Super Admin Only actions
    super_only = [
        "admin_products", "admin_keys", "admin_users", "admin_pending_payments",
        "admin_resellers", "admin_settings", "adm_maintenance", "adm_maint_",
        "admin_svc_session", "adm_gateway_", "adm_export_db", "admin_staff_list",
        "adm_start_media", "adm_set_start_media", "adm_preview_start_media", "adm_clear_start_media",
        "adm_setup_video", "adm_set_setup_video", "adm_set_setup_caption",
        "adm_toggle_setup_video", "adm_preview_setup_video", "adm_clear_setup_video",
        "adm_panel_api", "adm_set_panel_api_", "adm_clear_panel_api",
        "adm_link_api_", "adm_unlink_api_", "adm_pick_api_", "adm_set_plan_api_",
        "adm_edit_cat_", "adm_set_cat_", "adm_edit_media_", "adm_clear_media_",
        "adm_edit_emoji_", "adm_clear_emoji_", "adm_edit_demo_", "adm_clear_demo_",
        "adm_edit_apk_", "adm_preview_prod_",
        "adm_uinfo_", "adm_utogban_", "admin_faq", "admin_promos",
    ]

    if any(data.startswith(s) for s in super_only) and user_id not in ADMIN_IDS:
        await query.answer("Super Admin Only!", show_alert=True)
        return

    try:
        if data == "admin_main":
            await query.answer()
            kb = await admin_menu_kb(user_id)
            header = await _admin_header_text()
            await safe_edit_text(
                update, context,
                header,
                kb,
            )

        # ── Staff Management ──────────────────────────────────────────────────
        elif data == "admin_staff_list":
            await query.answer()
            staff = await db.get_all_staff()
            text = f"<blockquote><b>{ce('admin')} STAFF MANAGEMENT</b></blockquote>\n\n"
            if not staff:
                text += "<i>No staff members added yet.</i>"
            else:
                for s in staff:
                    uname = f"@{s.get('username')}" if s.get('username') else "N/A"
                    text += f"• <b>{s.get('first_name')}</b> ({uname})\n  └ ID: <code>{s['_id']}</code>\n"
            
            buttons = [
                [InlineKeyboardButton("ADD STAFF", callback_data="adm_add_staff", icon_custom_emoji_id=EMOJIS["plus"][1], style="success")],
                [InlineKeyboardButton("REMOVE STAFF", callback_data="adm_rem_staff", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")],
                [InlineKeyboardButton("Back", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")]
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        # ── Dashboard ─────────────────────────────────────────────────────────
        elif data == "admin_stats":
            await query.answer()
            users, rev, sold, avail = await db.get_global_stats()
            text = (
                f"<blockquote><b>{ce('stats')} ENTERPRISE DASHBOARD &amp; STATS</b></blockquote>\n\n"
                f"<b>{ce('user')} Total Verified Users:</b> {users}\n"
                f"<b>{ce('money')} Total Revenue:</b> ₹{rev/100:.2f}\n"
                f"<b>{ce('key')} Total Keys Sold:</b> {sold}\n"
                f"<b>{ce('stock')} Keys In Stock:</b> {avail}\n"
                f"{get_line(12)}\n"
                f"<i>All activities are securely logged in the database.</i>"
            )
            await safe_edit_text(update, context, text, back_kb("admin_main"))

        # ── Pending Payments Panel ──────────────────────────────────────
        elif data == "admin_pending_payments":
            await query.answer()
            pending = await db.get_pending_fund_requests()
            if not pending:
                await safe_edit_text(
                    update, context,
                    f"<blockquote>{ce('success')} No pending payment requests.</blockquote>",
                    back_kb("admin_main"),
                )
                return

            text = (
                f"<blockquote><b>{ce('pending')} PENDING PAYMENTS ({len(pending)})</b></blockquote>\n\n"
            )
            for r in pending[:10]:  # show up to 10
                text += (
                    f"<code>{r.get('order_id', r.get('id', 'N/A'))}</code>\n"
                    f"  User: <code>{r['user_id']}</code> | ₹{r.get('amount_requested', 0)/100:.2f}\n"
                    f"  Date: {str(r.get('request_date', ''))[:16]}\n\n"
                )
            buttons = [
                [InlineKeyboardButton("Back", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        # ── Resellers ─────────────────────────────────────────────────────────
        elif data == "admin_resellers":
            await query.answer()
            resellers = await db.get_resellers()
            text = (
                f"<blockquote><b>{ce('shield')} RESELLER MANAGEMENT</b></blockquote>\n\n"
                f"Manage your bot resellers and their special discounts here.\n"
                f"{get_line(12)}\n\n"
            )
            
            if not resellers:
                text += "<i>No resellers currently added.</i>"
            else:
                text += f"<b>Current Resellers ({len(resellers)}):</b>\n"
                for r in resellers:
                    expiry = r.get("reseller_expiry", "N/A")[:10]
                    discount = r.get("reseller_discount", 0.0)
                    uname = r.get("username") or r.get("first_name", "User")
                    text += f"• <b>{uname}</b> (<code>{r['_id']}</code>)\n  ├ Discount: {discount}%\n  └ Exp: {expiry}\n"

            buttons = [
                [InlineKeyboardButton("Add/Edit Reseller", callback_data="adm_reseller_add", style="primary", icon_custom_emoji_id=EMOJIS["plus"][1])],
                [InlineKeyboardButton("Back", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))


        # ── Backup DB ──────────────────────────────────────────────────────────
        elif data == "adm_export_db":
            await query.answer("Preparing Database Export…")
            try:
                data_bytes = await db.export_database()
                buf = io.BytesIO(data_bytes)
                buf.name = f"hackstore_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
                await context.bot.send_document(
                    chat_id=user_id, document=buf, filename=buf.name,
                    caption=(
                        f"<blockquote><b>{ce('disk')} DATABASE BACKUP</b></blockquote>\n"
                        f"<i>Keep this file secure!</i>"
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except Exception as e:
                await safe_edit_text(update, context, f"Error exporting DB: {e}", back_kb("admin_main"))

        # ── Maintenance (2-step safe control panel — prevents accidental toggles!) ─
        elif data == "adm_maintenance":
            await query.answer()
            is_maint = str(await db.get_setting("maintenance_mode", "0")) == "1"
            line = get_line(10)
            status = (
                f"{ce('siren')} <b>ACTIVE (Users Blocked)</b>"
                if is_maint
                else f"{ce('success')} <b>OFF (Store is LIVE)</b>"
            )
            action_btn = (
                InlineKeyboardButton("Turn OFF Maintenance (Go LIVE)", callback_data="adm_maint_ask_off", style="success", icon_custom_emoji_id=EMOJIS["success"][1])
                if is_maint
                else InlineKeyboardButton("Turn ON Maintenance", callback_data="adm_maint_ask_on", style="danger", icon_custom_emoji_id=EMOJIS["siren"][1])
            )
            text = (
                f"<blockquote><b>{ce('tools')} MAINTENANCE CONTROL {ce('shield')}</b></blockquote>\n"
                f"{line}\n"
                f"<b>Current Status:</b> {status}\n\n"
                f"<i>• When <b>ON</b>: normal users see a Maintenance alert and cannot browse or buy.\n"
                f"• Admins can always access /admin normally.\n"
                f"• Confirmation is required before switching so it never turns ON by mistake.</i>"
            )
            buttons = [
                [action_btn],
                [InlineKeyboardButton("Back to Admin", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="primary")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data in ("adm_maint_ask_on", "adm_maint_ask_off"):
            await query.answer()
            turning_on = (data == "adm_maint_ask_on")
            line = get_line(10)
            if turning_on:
                text = (
                    f"<blockquote><b>{ce('warning')} CONFIRM: TURN ON MAINTENANCE?</b></blockquote>\n"
                    f"{line}\n"
                    f"<i>All normal users will be <b>blocked</b> from using the bot until you turn Maintenance OFF.</i>"
                )
                confirm_btn = InlineKeyboardButton("YES, Turn ON", callback_data="adm_maint_set_1", style="danger", icon_custom_emoji_id=EMOJIS["siren"][1])
            else:
                text = (
                    f"<blockquote><b>{ce('success')} CONFIRM: TURN OFF MAINTENANCE?</b></blockquote>\n"
                    f"{line}\n"
                    f"<i>The store will immediately go <b>LIVE</b> for all users again.</i>"
                )
                confirm_btn = InlineKeyboardButton("YES, Go LIVE", callback_data="adm_maint_set_0", style="success", icon_custom_emoji_id=EMOJIS["success"][1])
            buttons = [
                [confirm_btn],
                [InlineKeyboardButton("Cancel", callback_data="adm_maintenance", style="primary", icon_custom_emoji_id=EMOJIS["back"][1])],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data in ("adm_maint_set_1", "adm_maint_set_0"):
            new_mode = "1" if data == "adm_maint_set_1" else "0"
            await db.set_setting("maintenance_mode", new_mode)
            actor = query.from_user
            actor_tag = f"@{html.escape(actor.username)}" if getattr(actor, "username", None) else f"ID:{actor.id}"
            await db.log_admin_action(user_id, "Changed Maintenance", f"Status: {new_mode}")
            await query.answer("Maintenance turned ON!" if new_mode == "1" else "Store is now LIVE!")
            status = (
                f"{ce('siren')} <b>ACTIVE (Users Blocked)</b>"
                if new_mode == "1"
                else f"{ce('success')} <b>OFF (Store is LIVE)</b>"
            )
            if new_mode == "0":
                prev_pins = await db.get_setting("maint_admin_pins", None)
                if isinstance(prev_pins, list):
                    for ref in prev_pins:
                        if isinstance(ref, dict) and ref.get("chat_id") and ref.get("message_id"):
                            await _unpin_message_safe(context.bot, int(ref["chat_id"]), int(ref["message_id"]))
                    await db.set_setting("maint_admin_pins", [])
            refs = await notify_admins(
                context,
                f"<blockquote><b>{ce('siren') if new_mode == '1' else ce('success')} MAINTENANCE UPDATED</b></blockquote>\n"
                f"<b>New Status:</b> {status}\n"
                f"<b>Changed By:</b> <code>{actor_tag}</code>",
                pin=(new_mode == "1"),
            )
            if new_mode == "1":
                await db.set_setting("maint_admin_pins", refs)
            kb = await admin_menu_kb(user_id)
            header = await _admin_header_text()
            await safe_edit_text(update, context, header, kb)

        # ── UPI Session Management (PaymentManager SDK) ────────────────────
        elif data == "admin_svc_session":
            await show_payment_session(update, context)

        elif data == "adm_gateway_fam":
            await db.set_setting("payment_gateway", "fam")
            await db.log_admin_action(user_id, "Changed payment gateway", "FamPay selected")
            await show_payment_session(update, context, "FamPay is now the only active payment gateway.")

        elif data == "adm_gateway_razorpay":
            settings = await _payment_settings()
            if not settings["razorpay_key_id"] or not settings["razorpay_key_secret"] \
                    or settings["razorpay_credentials_error"]:
                await query.answer("Connect and validate Razorpay credentials first.", show_alert=True)
                return
            await db.set_setting("payment_gateway", "razorpay")
            await db.log_admin_action(user_id, "Changed payment gateway", "Razorpay selected")
            await show_payment_session(update, context, "Razorpay is now the only active payment gateway.")

        # ── Products ───────────────────────────────────────────────────────────
        elif data == "admin_products":
            await query.answer()
            prods = await db.get_all_products()
            text = (
                f"<blockquote><b>{ce('bag')} MANAGE PANELS ({len(prods)})</b></blockquote>\n"
                f"<i>Tap any panel to set Category, Custom Emoji, Media, Demo Video, APK &amp; Plans:</i>"
            )
            buttons = []
            for p in prods:
                badge = _category_badge(p.get("type"))
                has_d = _is_valid_media(p.get("demo_url"), p.get("demo_type")) or (p.get("demo_type") == "link" and _is_valid_http_url(p.get("demo_url")))
                has_a = _is_valid_http_url(p.get("download_link"))
                tags = [badge]
                if has_d:
                    tags.append("DEMO")
                if has_a:
                    tags.append("APK")
                off_tag = "" if p.get("is_active", 1) else " • OFF"
                btn_label = f"{p['name']} [{' • '.join(tags)}]{off_tag}"
                buttons.append([_prod_button(
                    p,
                    f"adm_prod_{p['id']}",
                    label_override=btn_label,
                    style="primary" if p.get("is_active", 1) else "danger",
                )])
            buttons.append([InlineKeyboardButton("Add New Panel", callback_data="adm_add_prod", icon_custom_emoji_id=EMOJIS["plus"][1], style="success")])
            buttons.append([InlineKeyboardButton("Back", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data.startswith("adm_prod_"):
            await query.answer()
            p_id = int(data.split("_")[2])
            p = await db.get_product(p_id)
            if not p:
                await safe_edit_text(update, context, f"<blockquote>{ce('fail')} Panel not found.</blockquote>", back_kb("admin_products"))
                return
            text, markup = _admin_product_view(p)
            await safe_edit_text(update, context, text, markup)

        elif data.startswith("adm_preview_prod_"):
            await query.answer("Loading panel preview…")
            p_id = int(data.split("_")[3])
            p = await db.get_product(p_id)
            if not p:
                await safe_edit_text(update, context, f"<blockquote>{ce('fail')} Panel not found.</blockquote>", back_kb("admin_products"))
                return
            plans = await db.get_plans(p_id)
            stock_map = {pl["id"]: await db.get_available_key_count(pl["id"]) for pl in plans}
            global_dl_link = await db.get_setting("global_channel_link", "")
            text, markup = _build_product_card(p, plans, stock_map, global_dl_link, f"adm_prod_{p_id}", is_preview=True)
            media_url = p.get("media_url") or p.get("image_url")
            media_type = p.get("media_type") or ("photo" if p.get("image_url") and not p.get("media_url") else None)
            await safe_edit_screen(
                update, context, text, markup,
                media_url=media_url,
                media_type=media_type,
                header_text=f"<blockquote><b>{ce(_category_emoji_key(p.get('type')))} {html.escape(str(p.get('name', 'Panel')))}</b></blockquote>",
            )

        elif data.startswith("adm_edit_cat_"):
            await query.answer()
            p_id = int(data.split("_")[3])
            p = await db.get_product(p_id)
            if not p:
                await safe_edit_text(update, context, f"<blockquote>{ce('fail')} Panel not found.</blockquote>", back_kb("admin_products"))
                return
            text = (
                f"<blockquote><b>{ce('cart')} UPDATE PANEL CATEGORY</b></blockquote>\n\n"
                f"<b>Panel:</b> {html.escape(str(p.get('name', '')))}\n"
                f"<b>Current:</b> <code>{_category_label(p.get('type'))}</code>\n\n"
                f"<i>Choose exactly which section this panel appears in:</i>"
            )
            buttons = [
                [
                    InlineKeyboardButton("Root Only", callback_data=f"adm_set_cat_{p_id}_root", icon_custom_emoji_id=EMOJIS["shield"][1], style="primary"),
                    InlineKeyboardButton("Non-Root Only", callback_data=f"adm_set_cat_{p_id}_nonroot", icon_custom_emoji_id=EMOJIS["mobile"][1], style="primary"),
                ],
                [
                    InlineKeyboardButton("iOS Only", callback_data=f"adm_set_cat_{p_id}_ios", icon_custom_emoji_id=EMOJIS["apple"][1], style="primary"),
                    InlineKeyboardButton("PC Only", callback_data=f"adm_set_cat_{p_id}_pc", icon_custom_emoji_id=EMOJIS["globe"][1], style="primary"),
                ],
                [InlineKeyboardButton("All Devices (Universal)", callback_data=f"adm_set_cat_{p_id}_both", icon_custom_emoji_id=EMOJIS["sparkle"][1], style="success")],
                [InlineKeyboardButton("Back", callback_data=f"adm_prod_{p_id}", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data.startswith("adm_set_cat_"):
            parts = data.split("_")
            p_id = int(parts[3])
            new_cat = _normalize_prod_cat(parts[4])
            await db.update_product_category(p_id, new_cat)
            await db.log_admin_action(user_id, "Updated Product Category", f"PID: {p_id}, Cat: {new_cat}")
            await query.answer(f"Category set to {_category_label(new_cat)}!")
            p = await db.get_product(p_id)
            text, markup = _admin_product_view(p)
            await safe_edit_text(update, context, text, markup)

        elif data.startswith("adm_clear_media_"):
            p_id = int(data.split("_")[3])
            await db.update_product_media(p_id, None, None)
            await db.log_admin_action(user_id, "Removed Product Media", f"PID: {p_id}")
            await query.answer("Panel media removed!")
            p = await db.get_product(p_id)
            text, markup = _admin_product_view(p)
            await safe_edit_text(update, context, text, markup)

        elif data.startswith("adm_clear_demo_"):
            p_id = int(data.split("_")[3])
            await db.update_product_demo(p_id, None, None)
            await db.log_admin_action(user_id, "Removed Product Demo", f"PID: {p_id}")
            await query.answer("Demo video removed!")
            p = await db.get_product(p_id)
            text, markup = _admin_product_view(p)
            await safe_edit_text(update, context, text, markup)

        elif data.startswith("adm_clear_emoji_"):
            p_id = int(data.split("_")[3])
            await db.update_product_emoji(p_id, None, None)
            await db.log_admin_action(user_id, "Cleared Product Emoji", f"PID: {p_id}")
            await query.answer("Button emoji reset to default!")
            p = await db.get_product(p_id)
            text, markup = _admin_product_view(p)
            await safe_edit_text(update, context, text, markup)

        elif data.startswith("adm_ptog_"):
            p_id = int(data.split("_")[2])
            await db.toggle_product(p_id)
            await db.log_admin_action(user_id, "Toggled Product", f"PID: {p_id}")
            await query.answer("Status toggled!")
            p = await db.get_product(p_id)
            text, markup = _admin_product_view(p)
            await safe_edit_text(update, context, text, markup)

        elif data.startswith("adm_delprod_"):
            p_id = int(data.split("_")[2])
            text = (
                f"<blockquote><b>{ce('warning')} Are you sure you want to delete this product?</b>\n\n"
                f"This will also delete all its plans and keys. Cannot be undone.</blockquote>"
            )
            buttons = [
                [InlineKeyboardButton("Yes, Delete", callback_data=f"adm_confirm_delprod_{p_id}", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")],
                [InlineKeyboardButton("Cancel", callback_data=f"adm_prod_{p_id}", icon_custom_emoji_id=EMOJIS["back"][1], style="primary")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data.startswith("adm_confirm_delprod_"):
            p_id = int(data.split("_")[3])
            await db.delete_product(p_id)
            await db.log_admin_action(user_id, "Deleted Product", f"PID: {p_id}")
            await query.answer("Product deleted successfully!")
            await safe_edit_text(
                update, context,
                f"<blockquote>{ce('success')} Product Deleted Successfully.</blockquote>",
                back_kb("admin_products"),
            )

        elif data.startswith("adm_plans_"):
            await query.answer()
            p_id = int(data.split("_")[2])
            plans = await db.get_plans(p_id)
            text = (
                f"<blockquote><b>📋 MANAGE PLANS</b></blockquote>\n"
                f"<i>Tap <b>Link API</b> to enable auto key generation, or tap a plan price to delete it.</i>\n{get_line(12)}"
            )
            buttons = []
            for pl in plans:
                is_api = bool(pl.get("api_enabled") and pl.get("api_product_id"))
                tag = f" [API #{pl['api_product_id']}]" if is_api else ""
                buttons.append([
                    InlineKeyboardButton(
                        f"{pl['duration']} — ₹{pl['price']/100:.0f}{tag}",
                        callback_data=f"adm_plan_del_{pl['id']}",
                        icon_custom_emoji_id=EMOJIS["fail"][1],
                        style="danger",
                    ),
                    InlineKeyboardButton(
                        "API ✓" if is_api else "Link API",
                        callback_data=f"adm_link_api_{pl['id']}",
                        icon_custom_emoji_id=EMOJIS["rocket"][1],
                        style="success" if is_api else "primary",
                    ),
                ])
            buttons.append([InlineKeyboardButton("Add New Plan", callback_data=f"adm_add_plan_{p_id}", icon_custom_emoji_id=EMOJIS["plus"][1], style="success")])
            buttons.append([InlineKeyboardButton("Back", callback_data=f"adm_prod_{p_id}", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data == "adm_panel_api" or data == "adm_panel_api_bal":
            await query.answer("Checking API balance…" if data == "adm_panel_api_bal" else None)
            await _render_panel_api_screen(update, context, force_balance=(data == "adm_panel_api_bal"))

        elif data.startswith("adm_panel_api_cat_"):
            await query.answer("Loading API catalog…")
            parts = data.split("_")
            page = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
            force_r = len(parts) > 5 and parts[5] == "r"
            await _render_api_catalog_picker(update, context, page=page, link_plan_id=None, force_refresh=force_r)

        elif data == "adm_clear_panel_api":
            await db.set_setting("panel_api_credentials", None)
            panel_api_client.clear_caches()
            await db.log_admin_action(user_id, "Removed Panel API Key", "Cleared")
            await query.answer("API key removed!")
            await _render_panel_api_screen(update, context, "API key cleared.")

        elif data.startswith("adm_link_api_"):
            await query.answer()
            pl_id = int(data.split("_")[3])
            plan = await db.get_plan(pl_id)
            if not plan:
                await query.answer("Plan not found.", show_alert=True)
                return
            curr_id = plan.get("api_product_id") or "Not linked"
            curr_name = plan.get("api_product_name") or ""
            status = f"Enabled {ce('success')}" if plan.get("api_enabled") and plan.get("api_product_id") else f"Manual stock only"
            text = (
                f"<blockquote><b>{ce('rocket')} LINK AUTO KEY API</b></blockquote>\n\n"
                f"<b>Panel:</b> {html.escape(str(plan.get('product_name', '')))}\n"
                f"<b>Plan:</b> {html.escape(str(plan.get('duration', '')))}\n"
                f"<b>Status:</b> {status}\n"
                f"<b>API Product ID:</b> <code>{html.escape(str(curr_id))}</code>\n"
                + (f"<b>API Name:</b> <i>{html.escape(str(curr_name))}</i>\n" if curr_name else "")
                + "\n<i>When linked, if local stock hits 0, keys are generated automatically via your reseller API!</i>"
            )
            btns = [
                [InlineKeyboardButton("Pick From API Catalog", callback_data=f"adm_pick_api_{pl_id}_0", icon_custom_emoji_id=EMOJIS["bag"][1], style="success")],
                [InlineKeyboardButton("Enter API Product ID", callback_data=f"adm_enter_api_{pl_id}", icon_custom_emoji_id=EMOJIS["pencil"][1], style="primary")],
            ]
            if plan.get("api_product_id"):
                btns.append([InlineKeyboardButton("Unlink API", callback_data=f"adm_unlink_api_{pl_id}", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")])
            btns.append([InlineKeyboardButton("Back to Plans", callback_data=f"adm_plans_{plan['product_id']}", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(btns))

        elif data.startswith("adm_pick_api_"):
            await query.answer("Loading API catalog…")
            parts = data.split("_")
            pl_id = int(parts[3])
            page = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
            force_r = len(parts) > 5 and parts[5] == "r"
            await _render_api_catalog_picker(update, context, page=page, link_plan_id=pl_id, force_refresh=force_r)

        elif data.startswith("adm_set_plan_api_"):
            parts = data.split("_")
            pl_id = int(parts[4])
            api_pid = "_".join(parts[5:])
            await db.update_plan_api_product(pl_id, api_pid, api_enabled=True)
            await db.log_admin_action(user_id, "Linked API Product", f"Plan {pl_id} -> #{api_pid}")
            await query.answer(f"Linked to API #{api_pid}!")
            plan = await db.get_plan(pl_id)
            p_id = plan.get("product_id", 0)
            await safe_edit_text(
                update, context,
                f"<blockquote>{ce('success')} <b>Auto Key API Linked!</b></blockquote>\n\n"
                f"<b>Plan:</b> {html.escape(str(plan.get('duration', '')))}\n"
                f"<b>API Product ID:</b> <code>{html.escape(api_pid)}</code>\n\n"
                f"<i>Keys will now auto-generate from AnixMods API whenever local stock is 0!</i>",
                back_kb(f"adm_plans_{p_id}"),
            )

        elif data.startswith("adm_unlink_api_"):
            pl_id = int(data.split("_")[3])
            plan = await db.get_plan(pl_id)
            await db.update_plan_api_product(pl_id, None, None, api_enabled=False)
            await db.log_admin_action(user_id, "Unlinked API Product", f"Plan {pl_id}")
            await query.answer("API unlinked!")
            p_id = plan.get("product_id", 0) if plan else 0
            await safe_edit_text(
                update, context,
                f"<blockquote>{ce('success')} <b>Auto Key API unlinked for this plan.</b></blockquote>",
                back_kb(f"adm_plans_{p_id}"),
            )

        elif data.startswith("adm_plan_del_"):
            pl_id = int(data.split("_")[3])
            plan = await db.get_plan(pl_id)
            if plan:
                text = (
                    f"<blockquote><b>{ce('warning')} Delete plan '{plan['duration']}'?</b>\n\n"
                    f"All keys under this plan will also be deleted.</blockquote>"
                )
                buttons = [
                    [InlineKeyboardButton("Yes, Delete", callback_data=f"adm_confirm_plandell_{pl_id}", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")],
                    [InlineKeyboardButton("Cancel", callback_data=f"adm_plans_{plan['product_id']}", icon_custom_emoji_id=EMOJIS["back"][1], style="primary")],
                ]
                await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data.startswith("adm_confirm_plandell_"):
            pl_id = int(data.split("_")[3])
            plan = await db.get_plan(pl_id)
            prod_id = plan.get("product_id") if plan else 0
            await db.delete_plan(pl_id)
            await db.log_admin_action(user_id, "Deleted Plan", f"PlanID: {pl_id}")
            await query.answer("Plan deleted!")
            await safe_edit_text(
                update, context,
                f"<blockquote>{ce('success')} Plan Deleted.</blockquote>",
                back_kb(f"adm_plans_{prod_id}"),
            )

        # ── Keys (Manual + Direct API + View/Delete) ──────────────────────────
        elif data == "admin_keys":
            await query.answer()
            prods = await db.get_active_products()
            text = f"<blockquote><b>{ce('key')} MANAGE KEYS</b></blockquote>\nSelect a panel to add, view, delete, or auto-generate keys."
            buttons = [[InlineKeyboardButton(p["name"], callback_data=f"adm_kprod_{p['id']}", icon_custom_emoji_id=EMOJIS["bag"][1], style="primary")] for p in prods]
            buttons.append([InlineKeyboardButton("Back", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data.startswith("adm_kprod_"):
            await query.answer()
            p_id = int(data.split("_")[2])
            plans = await db.get_plans(p_id)
            text = f"<blockquote><b>{ce('key')} SELECT PLAN</b></blockquote>\n<i>Tap any plan to add manual keys, delete keys, or generate directly via API.</i>"
            buttons = []
            for pl in plans:
                cnt = await db.get_available_key_count(pl["id"])
                api_tag = " · API" if (pl.get("api_enabled") and pl.get("api_product_id")) else ""
                buttons.append([InlineKeyboardButton(
                    f"{pl['duration']} ({cnt} left{api_tag})",
                    callback_data=f"adm_kview_{pl['id']}",
                    icon_custom_emoji_id=EMOJIS["key"][1],
                    style="primary",
                )])
            buttons.append([InlineKeyboardButton("Back", callback_data="admin_keys", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        elif data.startswith("adm_kview_"):
            await query.answer()
            pl_id = int(data.split("_")[2])
            plan = await db.get_plan(pl_id)
            if not plan:
                await query.answer("Plan not found.", show_alert=True)
                return
            cnt = await db.get_available_key_count(pl_id)
            has_api = bool(plan.get("api_enabled") and plan.get("api_product_id"))
            text = (
                f"<blockquote><b>{ce('key')} PLAN KEYS HUB</b></blockquote>\n\n"
                f"<b>Panel:</b> {html.escape(str(plan.get('product_name', '')))}\n"
                f"<b>Plan:</b> {html.escape(str(plan.get('duration', '')))}\n"
                f"<b>Manual Stock:</b> <code>{cnt} ready</code>\n"
                f"<b>Auto API:</b> " + (f"<code>#{html.escape(str(plan.get('api_product_id')))}</code> {ce('success')}" if has_api else "<i>Not linked</i>")
            )
            btns = [
                [InlineKeyboardButton("Add Manual Keys", callback_data=f"adm_kplan_{pl_id}", icon_custom_emoji_id=EMOJIS["plus"][1], style="success")],
                [InlineKeyboardButton(f"View / Delete Keys ({cnt})", callback_data=f"adm_klist_{pl_id}_0", icon_custom_emoji_id=EMOJIS["search"][1], style="primary")],
                [InlineKeyboardButton("Link / Change Auto API", callback_data=f"adm_link_api_{pl_id}", icon_custom_emoji_id=EMOJIS["link"][1], style="primary")],
            ]
            if has_api:
                btns.append([InlineKeyboardButton("Direct Gen 1 Key (API)", callback_data=f"adm_kgen_{pl_id}", icon_custom_emoji_id=EMOJIS["rocket"][1], style="success")])
            if cnt > 0:
                btns.append([InlineKeyboardButton("Clear All Unsold Keys", callback_data=f"adm_kclr_{pl_id}", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")])
            btns.append([InlineKeyboardButton("Back", callback_data=f"adm_kprod_{plan['product_id']}", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(btns))

        elif data.startswith("adm_klist_"):
            await query.answer()
            parts = data.split("_")
            pl_id = int(parts[2])
            page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            keys = await db.get_plan_keys(pl_id, status="unsold", limit=100)
            per_page = 6
            total_pages = max(1, (len(keys) + per_page - 1) // per_page)
            page = max(0, min(page, total_pages - 1))
            chunk = keys[page * per_page:(page + 1) * per_page]
            lines = [f"<blockquote><b>{ce('key')} UNSOLD KEYS ({len(keys)}) · {page + 1}/{total_pages}</b></blockquote>"]
            btns = []
            if not chunk:
                lines.append("\n<i>No unsold keys in stock.</i>")
            for k in chunk:
                kid = k.get("id") or k.get("_id")
                kv = str(k.get("key_value") or "")
                short_kv = kv[:18] + ("…" if len(kv) > 18 else "")
                lines.append(f"• <code>{html.escape(kv)}</code>")
                btns.append([InlineKeyboardButton(f"Delete: {short_kv}", callback_data=f"adm_kdel_{kid}_{pl_id}_{page}", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")])
            if total_pages > 1:
                nav = []
                if page > 0:
                    nav.append(InlineKeyboardButton("Prev", callback_data=f"adm_klist_{pl_id}_{page - 1}"))
                nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data=f"adm_klist_{pl_id}_{page}"))
                if page < total_pages - 1:
                    nav.append(InlineKeyboardButton("Next", callback_data=f"adm_klist_{pl_id}_{page + 1}"))
                btns.append(nav)
            btns.append([InlineKeyboardButton("Back", callback_data=f"adm_kview_{pl_id}", icon_custom_emoji_id=EMOJIS["back"][1], style="primary")])
            await safe_edit_text(update, context, "\n".join(lines), InlineKeyboardMarkup(btns))

        elif data.startswith("adm_kdel_"):
            parts = data.split("_")
            kid, pl_id, page = int(parts[2]), int(parts[3]), int(parts[4]) if len(parts) > 4 else 0
            ok = await db.delete_key(kid)
            await db.log_admin_action(user_id, "Deleted unsold key", f"Key #{kid} plan #{pl_id}")
            await query.answer("Key deleted!" if ok else "Already sold or removed.")
            keys = await db.get_plan_keys(pl_id, status="unsold", limit=100)
            per_page = 6
            total_pages = max(1, (len(keys) + per_page - 1) // per_page)
            page = max(0, min(page, total_pages - 1))
            chunk = keys[page * per_page:(page + 1) * per_page]
            lines = [f"<blockquote><b>{ce('key')} UNSOLD KEYS ({len(keys)}) · {page + 1}/{total_pages}</b></blockquote>"]
            btns = []
            if not chunk:
                lines.append("\n<i>No unsold keys left.</i>")
            for k in chunk:
                k_id = k.get("id") or k.get("_id")
                kv = str(k.get("key_value") or "")
                btns.append([InlineKeyboardButton(f"Delete: {kv[:18]}", callback_data=f"adm_kdel_{k_id}_{pl_id}_{page}", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")])
            btns.append([InlineKeyboardButton("Back", callback_data=f"adm_kview_{pl_id}", icon_custom_emoji_id=EMOJIS["back"][1], style="primary")])
            await safe_edit_text(update, context, "\n".join(lines), InlineKeyboardMarkup(btns))

        elif data.startswith("adm_kclr_"):
            pl_id = int(data.split("_")[2])
            removed = await db.clear_unsold_keys(pl_id)
            await db.log_admin_action(user_id, "Cleared unsold keys", f"Plan #{pl_id}: -{removed}")
            await query.answer(f"Cleared {removed} unsold keys!", show_alert=True)
            await safe_edit_text(
                update, context,
                f"<blockquote>{ce('success')} Cleared <b>{removed}</b> unsold keys from Plan #{pl_id}.</blockquote>",
                back_kb(f"adm_kview_{pl_id}"),
            )

        elif data.startswith("adm_kgen_"):
            pl_id = int(data.split("_")[2])
            plan = await db.get_plan(pl_id)
            cfg = await _panel_api_settings()
            if not plan or not plan.get("api_product_id"):
                await query.answer("Link an API product first.", show_alert=True)
                return
            if cfg["error"] or not cfg["api_key"]:
                await query.answer("Connect Panel API key first.", show_alert=True)
                return
            await query.answer("Generating key from API…")
            try:
                gen = await asyncio.to_thread(panel_api_client.generate_keys, cfg["base_url"], cfg["api_key"], plan["api_product_id"], 1)
                added = await db.add_keys(pl_id, gen)
                await db.log_admin_action(user_id, "Direct API gen key", f"Plan #{pl_id} +{added}")
                kv = gen[0]
                await safe_edit_text(
                    update, context,
                    f"<blockquote>{ce('success')} <b>Generated &amp; Added to Stock!</b></blockquote>\n\n"
                    f"<b>Key:</b> <code>{html.escape(kv)}</code>\n"
                    f"<b>Plan:</b> {html.escape(str(plan.get('duration', '')))}",
                    InlineKeyboardMarkup([
                        [InlineKeyboardButton("Copy Key", copy_text=CopyTextButton(text=kv))],
                        [InlineKeyboardButton("Back to Keys Hub", callback_data=f"adm_kview_{pl_id}", icon_custom_emoji_id=EMOJIS["back"][1], style="primary")],
                    ]),
                )
            except Exception as exc:
                await safe_edit_text(
                    update, context,
                    f"<blockquote>{ce('fail')} API Generate failed: {html.escape(str(exc))}</blockquote>",
                    back_kb(f"adm_kview_{pl_id}"),
                )

        # ── Promos ─────────────────────────────────────────────────────────────
        elif data == "admin_promos":
            await query.answer()
            text = (
                f"<blockquote><b>{ce('promo')} PROMO CODES MANAGEMENT</b></blockquote>\n\n"
                f"Generate limited usage promo codes for your users!"
            )
            buttons = [
                [InlineKeyboardButton("Create Promo Code", callback_data="adm_create_promo", style="success", icon_custom_emoji_id=EMOJIS["plus"][1])],
                [InlineKeyboardButton("Back", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        # ── Users ──────────────────────────────────────────────────────────────
        elif data == "admin_users":
            await query.answer()
            text = (
                f"<blockquote><b>{ce('user')} USER MANAGEMENT</b></blockquote>\n\n"
                f"Choose an action below:"
            )
            buttons = [
                [InlineKeyboardButton("Add Manual Balance", callback_data="adm_add_bal", style="primary", icon_custom_emoji_id=EMOJIS["money"][1])],
                [InlineKeyboardButton("Ban User", callback_data="adm_ban_usr", style="danger", icon_custom_emoji_id=EMOJIS["fail"][1]),
                 InlineKeyboardButton("Unban User", callback_data="adm_unban_usr", style="success", icon_custom_emoji_id=EMOJIS["success"][1])],
                [InlineKeyboardButton("Back", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        # ── Admin User Info Viewer (linked from new-member & payment alerts) ──
        elif data.startswith("adm_uinfo_") or data.startswith("adm_utogban_"):
            if data.startswith("adm_utogban_"):
                target_uid = int(data.split("_")[2])
                target_u = await db.get_user(target_uid)
                if not target_u:
                    await query.answer("User not found.", show_alert=True)
                    return
                new_ban = 0 if target_u.get("is_banned", 0) else 1
                await db.ban_user(target_uid, new_ban)
                await db.log_admin_action(user_id, "Toggled Ban", f"UID: {target_uid}, Banned: {new_ban}")
                await query.answer("User banned!" if new_ban else "User unbanned!")
            else:
                await query.answer()
                target_uid = int(data.split("_")[2])
            u = await db.get_user(target_uid)
            if not u:
                await safe_edit_text(update, context, f"<blockquote>{ce('fail')} User <code>{target_uid}</code> not found in DB.</blockquote>", back_kb("admin_main"))
                return
            keys_count = await db.get_user_keys_count(target_uid)
            uname = (u.get("username") or "").lstrip("@")
            safe_name = html.escape(str(u.get("first_name") or "User"))
            safe_uname = f"@{html.escape(uname)}" if uname else "Not set"
            is_banned = bool(u.get("is_banned", 0))
            status_str = f"{ce('fail')} Banned" if is_banned else f"{ce('success')} Active"
            text = (
                f"<blockquote><b>{ce('user')} ADMIN — USER PROFILE</b></blockquote>\n\n"
                f"<b>Name:</b> <a href='tg://user?id={target_uid}'><b>{safe_name}</b></a>\n"
                f"<b>Username:</b> <code>{safe_uname}</code>\n"
                f"<b>User ID:</b> <code>{target_uid}</code>\n"
                f"<b>Status:</b> {status_str}\n"
                f"{get_line(12)}\n"
                f"<b>{ce('money')} Balance:</b> ₹{u.get('balance', 0)/100:.2f}\n"
                f"<b>{ce('stats')} Total Spent:</b> ₹{u.get('total_spent', 0)/100:.2f}\n"
                f"<b>{ce('key')} Keys Owned:</b> {keys_count}\n"
                f"<b>{ce('gift')} Referrals:</b> {u.get('total_referrals', 0)}\n"
                f"<b>{ce('time')} Joined:</b> <code>{(u.get('joined_date') or '')[:16].replace('T', ' ')}</code>\n"
                f"<b>{ce('sparkle')} Last Active:</b> <code>{(u.get('last_active') or '')[:16].replace('T', ' ')}</code>"
            )
            profile_url = f"https://t.me/{uname}" if uname else f"tg://user?id={target_uid}"
            buttons = [
                [InlineKeyboardButton("View Profile", url=profile_url, icon_custom_emoji_id=EMOJIS["user"][1], style="primary")],
                [
                    InlineKeyboardButton(
                        "Unban User" if is_banned else "Ban User",
                        callback_data=f"adm_utogban_{target_uid}",
                        icon_custom_emoji_id=EMOJIS["success"][1] if is_banned else EMOJIS["fail"][1],
                        style="success" if is_banned else "danger",
                    ),
                    InlineKeyboardButton(
                        "Copy ID",
                        copy_text=CopyTextButton(text=str(target_uid)),
                    ),
                ],
                [InlineKeyboardButton("Admin Panel", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            try:
                await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))
            except Exception:
                # Privacy fallback if tg://user?id= URL button is rejected
                buttons_fb = buttons[1:]
                await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons_fb))

        # ── Start Message Media Management ────────────────────────────────────
        elif data == "adm_start_media":
            await query.answer()
            sm_url = await db.get_setting("start_media_url", None)
            sm_type = await db.get_setting("start_media_type", None)
            has_media = _is_valid_media(sm_url, sm_type)
            text = (
                f"<blockquote><b>{ce('sparkle')} START MESSAGE MEDIA</b></blockquote>\n\n"
                f"<b>Current Media:</b> <code>{_media_label(sm_url, sm_type)}</code>\n\n"
                f"<i>Send any Image (Photo), Video, or Animation (GIF) — or a direct URL — "
                f"to show on the bot's /start welcome screen!</i>"
            )
            await safe_edit_text(update, context, text, _start_media_kb(has_media))

        elif data == "adm_preview_start_media":
            await query.answer("Sending preview…")
            sm_url = await db.get_setting("start_media_url", None)
            sm_type = await db.get_setting("start_media_type", None)
            if not _is_valid_media(sm_url, sm_type):
                await query.answer("No start media configured.", show_alert=True)
                return
            await safe_edit_screen(
                update, context,
                _welcome_text(0.0, first_name=getattr(query.from_user, "first_name", None), user_id=user_id),
                back_kb("adm_start_media"),
                media_url=sm_url,
                media_type=sm_type,
                header_text=f"<blockquote><b>{ce('store')} HACK STORE</b></blockquote>",
            )

        elif data == "adm_clear_start_media":
            await db.set_setting("start_media_url", None)
            await db.set_setting("start_media_type", None)
            await db.log_admin_action(user_id, "Cleared Start Media", "Setting Reset")
            await query.answer("Start media removed!")
            text = (
                f"<blockquote><b>{ce('sparkle')} START MESSAGE MEDIA</b></blockquote>\n\n"
                f"<b>Current Media:</b> <code>Not Set</code>\n\n"
                f"<i>/start will now send the text-only welcome message.</i>"
            )
            await safe_edit_text(update, context, text, _start_media_kb(False))

        # ── First-Start Setup Video Management ────────────────────────────────
        elif data == "adm_setup_video":
            await query.answer()
            sv_url = await db.get_setting("setup_video_url", None)
            sv_type = await db.get_setting("setup_video_type", None)
            sv_enabled = str(await db.get_setting("setup_video_enabled", "1")) != "0"
            has_vid = _is_valid_media(sv_url, sv_type)
            sv_caption = await db.get_setting("setup_video_caption", "Not set")
            cap_preview = html.escape(re.sub(r"<[^>]+>", "", str(sv_caption))[:120])
            guide_link = await db.get_setting("how_to_video", "") or "Not Set"
            dl_channel = await db.get_setting("global_channel_link", "") or "Not Set"
            text = (
                f"<blockquote><b>{ce('rocket')} SETUP VIDEO &amp; GUIDE MANAGER</b></blockquote>\n\n"
                f"<b>Video:</b> <code>{_media_label(sv_url, sv_type)}</code>\n"
                f"<b>Auto-Send to New Users:</b> {'ON ' + ce('success') if sv_enabled else 'OFF ' + ce('fail')}\n"
                f"<b>Guide / Channel Link:</b> <code>{html.escape(str(guide_link))}</code>\n"
                f"<b>Download Channel:</b> <code>{html.escape(str(dl_channel))}</code>\n"
                f"<b>Caption:</b> <i>{cap_preview}</i>\n\n"
                f"<i>New users receive the Setup Video automatically (pinned) before the main menu!</i>"
            )
            await safe_edit_text(update, context, text, _setup_video_kb(has_vid, sv_enabled))

        elif data == "adm_toggle_setup_video":
            current = str(await db.get_setting("setup_video_enabled", "1")) != "0"
            new_val = "0" if current else "1"
            await db.set_setting("setup_video_enabled", new_val)
            await db.log_admin_action(user_id, "Toggled Setup Video", f"Enabled: {new_val}")
            await query.answer(f"Auto-send turned {'ON' if new_val == '1' else 'OFF'}!")
            sv_url = await db.get_setting("setup_video_url", None)
            sv_type = await db.get_setting("setup_video_type", None)
            has_vid = _is_valid_media(sv_url, sv_type)
            sv_caption = await db.get_setting("setup_video_caption", "Not set")
            cap_preview = html.escape(re.sub(r"<[^>]+>", "", str(sv_caption))[:120])
            text = (
                f"<blockquote><b>{ce('rocket')} FIRST-START SETUP VIDEO</b></blockquote>\n\n"
                f"<b>Video:</b> <code>{_media_label(sv_url, sv_type)}</code>\n"
                f"<b>Auto-Send to New Users:</b> {'ON ' + ce('success') if new_val == '1' else 'OFF ' + ce('fail')}\n"
                f"<b>Caption:</b> <i>{cap_preview}</i>"
            )
            await safe_edit_text(update, context, text, _setup_video_kb(has_vid, new_val == "1"))

        elif data == "adm_preview_setup_video":
            sv_url = await db.get_setting("setup_video_url", None)
            sv_type = await db.get_setting("setup_video_type", None)
            if not _is_valid_media(sv_url, sv_type):
                await query.answer("Upload a setup video first.", show_alert=True)
                return
            await query.answer("Sending setup preview…")
            sv_caption = await db.get_setting("setup_video_caption", None) or (
                f"<blockquote><b>{ce('rocket')} QUICK SETUP GUIDE</b></blockquote>"
            )
            await safe_edit_screen(
                update, context,
                sv_caption,
                back_kb("adm_setup_video"),
                media_url=sv_url,
                media_type=sv_type,
                header_text=f"<blockquote><b>{ce('rocket')} QUICK SETUP GUIDE</b></blockquote>",
            )

        elif data == "adm_clear_setup_video":
            await db.set_setting("setup_video_url", None)
            await db.set_setting("setup_video_type", None)
            await db.log_admin_action(user_id, "Cleared Setup Video", "Setting Reset")
            await query.answer("Setup video removed!")
            text = (
                f"<blockquote><b>{ce('rocket')} FIRST-START SETUP VIDEO</b></blockquote>\n\n"
                f"<b>Video:</b> <code>Not Set</code>\n\n"
                f"<i>Upload a video anytime to send it automatically to new users.</i>"
            )
            await safe_edit_text(update, context, text, _setup_video_kb(False, True))

        # ── Settings ───────────────────────────────────────────────────────────
        elif data == "admin_settings":
            await query.answer()
            try:
                qr_url = await db.get_setting("qr_image")
                qr_status = "Set" if qr_url and qr_url != "None" else "Not Set"
                sm_url = await db.get_setting("start_media_url", None)
                sm_type = await db.get_setting("start_media_type", None)
                sm_status = _media_label(sm_url, sm_type)
                upi = await db.get_setting("upi_id")
                support = await db.get_setting("support_user")
                dl_link = await db.get_setting("global_channel_link", "Not Set")
                insult_raw = await db.get_setting("unauth_msg", "")
                insult_clean = re.sub(r"<[^>]+>", "", insult_raw)
                insult_preview = html.escape(insult_clean[:40] + "..." if len(insult_clean) > 40 else insult_clean)
                text = (
                    f"<blockquote><b>{ce('settings')} STORE SETTINGS</b></blockquote>\n\n"
                    f"<code>UPI ID       : {html.escape(str(upi))}\n"
                    f"Support User : {html.escape(str(support))}\n"
                    f"QR Code      : {qr_status}\n"
                    f"Start Media  : {sm_status}\n"
                    f"Download Link: {html.escape(str(dl_link))}</code>\n\n"
                    f"<b>Insult Msg:</b>\n<i>{insult_preview}</i>\n"
                    f"{get_line(12)}\n"
                    f"<i>Choose a setting to modify below:</i>"
                )
                buttons = [
                    [InlineKeyboardButton("Edit UPI ID", callback_data="adm_set_upi", style="primary", icon_custom_emoji_id=EMOJIS["pencil"][1]),
                     InlineKeyboardButton("Edit Support User", callback_data="adm_set_sup", style="primary", icon_custom_emoji_id=EMOJIS["pencil"][1])],
                    [InlineKeyboardButton("Edit QR Image", callback_data="adm_set_qr", style="primary", icon_custom_emoji_id=EMOJIS["pencil"][1]),
                     InlineKeyboardButton("Edit Insult Msg", callback_data="adm_set_msg", style="primary", icon_custom_emoji_id=EMOJIS["pencil"][1])],
                    [InlineKeyboardButton("Start Media (Img/Vid/GIF)", callback_data="adm_start_media", style="success", icon_custom_emoji_id=EMOJIS["sparkle"][1])],
                    [InlineKeyboardButton("Setup Guide & Channel Link", callback_data="adm_setup_video", style="success", icon_custom_emoji_id=EMOJIS["rocket"][1])],
                    [InlineKeyboardButton("Edit Download Channel", callback_data="adm_set_dl_link", style="primary", icon_custom_emoji_id=EMOJIS["link"][1])],
                    [InlineKeyboardButton("Back", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
                ]
                await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))
            except Exception as e:
                logger.error(f"Error loading settings: {e}")
                await safe_edit_text(
                    update, context,
                    f"<blockquote>{ce('fail')} Error loading settings. Check logs.</blockquote>",
                    back_kb("admin_main"),
                )

        elif data == "admin_faq":
            await query.answer()
            text = (
                f"<blockquote><b>{ce('memo')} CONTENT MANAGEMENT</b></blockquote>\n\n"
                f"Update the texts shown to users in the FAQ, TOS, and How To Use sections."
            )
            buttons = [
                [InlineKeyboardButton("Edit FAQ", callback_data="adm_edit_faq", style="primary", icon_custom_emoji_id=EMOJIS["pencil"][1]),
                 InlineKeyboardButton("Edit TOS", callback_data="adm_edit_tos", style="primary", icon_custom_emoji_id=EMOJIS["pencil"][1])],
                [InlineKeyboardButton("Edit How-To Text", callback_data="adm_edit_howto_text", style="primary", icon_custom_emoji_id=EMOJIS["pencil"][1]),
                 InlineKeyboardButton("Edit How-To Video", callback_data="adm_edit_howto_vid", style="primary", icon_custom_emoji_id=EMOJIS["link"][1])],
                [InlineKeyboardButton("Back", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]
            await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))

        # ── Tickets ────────────────────────────────────────────────────────────
        elif data == "admin_tickets":
            await query.answer()
            await _render_admin_ticket_screen(update, context, page=0)

        elif data.startswith("adm_tkts_"):
            await query.answer()
            try:
                page = int(data.split("_")[2])
            except (IndexError, ValueError):
                page = 0
            await _render_admin_ticket_screen(update, context, page=page)

    except Exception:
        logger.error(f"Error in handle_admin_callbacks: {traceback.format_exc()}")
        try:
            await query.answer("An internal error occurred.", show_alert=True)
        except Exception:
            pass


# ==============================================================================
# 10. CONVERSATION HANDLERS
# ==============================================================================
async def cancel_conv_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer("Cancelled.")
    if update.effective_user.id in ADMIN_IDS:
        await safe_edit_text(update, context, "<blockquote>Process Cancelled.</blockquote>", await admin_menu_kb(update.effective_user.id))
    else:
        await safe_edit_text(update, context, "<blockquote>Process Cancelled.</blockquote>", main_menu_kb())
    context.user_data.clear()
    return ConversationHandler.END


async def admin_nav_fallback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Ends a stale/pending admin conversation when the owner taps any admin
    navigation button, then re-dispatches the tap to the admin router so the
    button works on the first press instead of being swallowed."""
    context.user_data.clear()
    await handle_admin_callbacks(update, context)
    return ConversationHandler.END




# ── Reseller Input Handlers ───────────────────────────────────────────────────
async def receive_reseller_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.message.text.strip()
    user_doc = await db.find_user_by_id_or_username(query)
    
    if not user_doc:
        await update.message.reply_text(
            f"<blockquote>{ce('fail')} <b>User not found!</b></blockquote>\n\n"
            f"Please ensure the user has started the bot and check the ID/Username.",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_RESELLER_USER
    
    context.user_data["target_reseller_id"] = user_doc["_id"]
    await update.message.reply_text(
        f"<blockquote><b>{ce('shield')} USER FOUND: {user_doc.get('first_name', 'User')}</b></blockquote>\n\n"
        f"How many <b>DAYS</b> should this user remain a reseller?\n"
        f"<i>Enter 0 to remove reseller status.</i>",
        reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
    )
    return WAIT_FOR_RESELLER_DAYS


async def receive_reseller_days(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        days = int(update.message.text.strip())
        if days < 0: raise ValueError
    except:
        await update.message.reply_text("Please enter a valid number of days.", reply_markup=cancel_kb())
        return WAIT_FOR_RESELLER_DAYS

    if days == 0:
        uid = context.user_data.get("target_reseller_id")
        await db.remove_reseller(uid)
        await db.log_admin_action(update.effective_user.id, "Removed Reseller", f"UID: {uid}")
        await update.message.reply_text(f"<blockquote>{ce('success')} Reseller status removed.</blockquote>", 
                                       reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML)
        context.user_data.clear()
        return ConversationHandler.END

    context.user_data["reseller_days"] = days
    await update.message.reply_text(
        f"<blockquote><b>{ce('money')} DISCOUNT PERCENTAGE</b></blockquote>\n\n"
        f"Enter the discount percentage for this reseller (e.g. <code>10</code> for 10% off).",
        reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
    )
    return WAIT_FOR_RESELLER_DISCOUNT


async def receive_reseller_discount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        discount = float(update.message.text.strip())
        if not (0 <= discount <= 100): raise ValueError
    except:
        await update.message.reply_text("Please enter a valid discount (0-100).", reply_markup=cancel_kb())
        return WAIT_FOR_RESELLER_DISCOUNT

    uid = context.user_data.get("target_reseller_id")
    days = context.user_data.get("reseller_days")
    
    await db.set_reseller(uid, days, discount)
    await db.log_admin_action(update.effective_user.id, "Added/Updated Reseller", f"UID: {uid}, Days: {days}, Disc: {discount}%")
    
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>Reseller Setup Complete!</b></blockquote>\n\n"
        f"User <code>{uid}</code> is now a reseller for {days} days with {discount}% discount.",
        reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
    )
    context.user_data.clear()
    return ConversationHandler.END

    context.user_data.clear()
    return ConversationHandler.END


# ── NEW: Edit microservice URL ─────────────────────────────────────────────────




# ── Staff Input Handlers ───────────────────────────────────────────────────────
@staff_required
async def prompt_add_staff(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('admin')} ADD NEW STAFF MEMBER</b></blockquote>\n\n"
        f"Send the <b>User ID</b> or <b>@Username</b> of the person you want to make a staff member.\n\n"
        f"<i>Staff can only broadcast and manage tickets.</i>",
        cancel_kb(),
    )
    return WAIT_FOR_ADD_STAFF


@staff_required
async def receive_add_staff(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query_str = update.message.text.strip()
    user = await db.find_user_by_id_or_username(query_str)
    
    if not user:
        await update.message.reply_text(
            f"<blockquote>{ce('fail')} <b>User not found in database!</b></blockquote>\n\n"
            f"Please ensure the user has started the bot.",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML
        )
        return WAIT_FOR_ADD_STAFF

    uid = user["_id"]
    name = user.get("first_name", "User")
    
    await db.add_staff(uid)
    await db.log_admin_action(update.effective_user.id, "Add Staff", f"UID: {uid} ({name})")
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>Staff Member Added!</b></blockquote>\n\n"
        f"<b>Name:</b> {name}\n"
        f"<b>ID:</b> <code>{uid}</code>\n\n"
        f"This user can now access restricted admin features.",
        reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


@staff_required
async def prompt_rem_staff(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('admin')} REMOVE STAFF MEMBER</b></blockquote>\n\n"
        f"Send the <b>User ID</b> or <b>@Username</b> of the person you want to remove from staff.",
        cancel_kb(),
    )
    return WAIT_FOR_REM_STAFF


@staff_required
async def receive_rem_staff(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query_str = update.message.text.strip()
    user = await db.find_user_by_id_or_username(query_str)

    if not user:
        # Fallback to direct ID removal if user not in DB anymore
        if query_str.isdigit():
            uid = int(query_str)
            await db.remove_staff(uid)
            await db.log_admin_action(update.effective_user.id, "Remove Staff", f"UID: {uid}")
            await update.message.reply_text(
                f"<blockquote>{ce('success')} <b>Staff ID {uid} removed.</b></blockquote>",
                reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
            )
            return ConversationHandler.END
            
        await update.message.reply_text(
            f"<blockquote>{ce('fail')} <b>User not found!</b></blockquote>",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML
        )
        return WAIT_FOR_REM_STAFF

    uid = user["_id"]
    name = user.get("first_name", "User")
    
    await db.remove_staff(uid)
    await db.log_admin_action(update.effective_user.id, "Remove Staff", f"UID: {uid} ({name})")
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>Staff Member Removed!</b></blockquote>\n\n"
        f"<b>Name:</b> {name}\n"
        f"<b>ID:</b> <code>{uid}</code>",
        reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


# ── User conversations ─────────────────────────────────────────────────────────
@user_access_required
async def prompt_add_funds(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    text = (
        f"<blockquote><b>{ce('money')} ADD FUNDS TO WALLET</b></blockquote>\n\n"
        f"Choose a quick amount to add or type a custom one below.\n\n"
        f"<i>{ce('rocket')} Predefined amounts are faster to process!</i>"
    )
    buttons = [
        [InlineKeyboardButton("₹100", callback_data="add_f_100", style="primary"),
         InlineKeyboardButton("₹200", callback_data="add_f_200", style="primary")],
        [InlineKeyboardButton("₹500", callback_data="add_f_500", style="primary"),
         InlineKeyboardButton("₹1000", callback_data="add_f_1000", style="primary")],
        [InlineKeyboardButton("Type Custom Amount", callback_data="add_f_manual", style="primary", icon_custom_emoji_id=EMOJIS["pencil"][1])],
        [InlineKeyboardButton("Back", callback_data="user_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
    ]
    await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))
    return ConversationHandler.END # We will handle buttons via callback query


@user_access_required
async def prompt_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('ticket')} Type your message/issue below:</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_TICKET


async def receive_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (update.message.text or "").strip()
    u = update.effective_user
    user_id = u.id
    t_id = await db.create_ticket(user_id, msg, source="bot")
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>Ticket #{t_id} Sent!</b></blockquote>\n\n"
        f"<b>Your Message:</b>\n<blockquote>{html.escape(msg)}</blockquote>\n\n"
        f"<i>Admin has been notified and will reply here soon.</i>",
        reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML,
    )
    name, uname, uid, profile_url = _format_user_identity(None, fallback_user=u, user_id=user_id)
    uname_display = f"@{html.escape(uname)}" if uname else "No username"
    when_str = datetime.now().strftime("%d %b %Y, %I:%M %p")
    alert_text = (
        f"<blockquote><b>{ce('ticket')} NEW SUPPORT TICKET #{t_id}</b>\n"
        f"<b>Source:</b> Bot Chat · {when_str}</blockquote>\n\n"
        f"<b>{ce('user')} From:</b> {html.escape(name)} ({uname_display})\n"
        f"<b>ID:</b> <code>{uid}</code>\n\n"
        f"<b>{ce('chat')} Message:</b>\n<blockquote>{html.escape(msg)}</blockquote>"
    )
    alert_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("Reply & Close", callback_data=f"adm_tkt_{t_id}", icon_custom_emoji_id=EMOJIS["chat"][1], style="success")],
        [
            InlineKeyboardButton("View Profile", url=profile_url, icon_custom_emoji_id=EMOJIS["user"][1], style="primary"),
            InlineKeyboardButton("User Info", callback_data=f"adm_uinfo_{uid}", icon_custom_emoji_id=EMOJIS["search"][1]),
        ],
        [InlineKeyboardButton("Copy ID", copy_text=CopyTextButton(text=str(uid)))],
    ])
    pins = await notify_admins(context, alert_text, reply_markup=alert_kb, pin=True)
    if pins and hasattr(db, "save_ticket_admin_pins"):
        try:
            await db.save_ticket_admin_pins(t_id, pins)
        except Exception:
            pass
    return ConversationHandler.END


@user_access_required
async def prompt_user_promo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('promo')} Enter Promo Code:</b></blockquote>\n\n"
        f"<i>Type the promotional code in chat.</i>",
        cancel_kb(),
    )
    return WAIT_FOR_USER_PROMO


async def receive_user_promo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    code = update.message.text.strip().upper()
    user_id = update.effective_user.id
    success, msg, amount = await db.redeem_promo(user_id, code)
    if success:
        await update.message.reply_text(
            f"<blockquote>{ce('success')} <b>PROMO CODE REDEEMED!</b></blockquote>\n\n"
            f"₹{amount/100:.2f} has been added to your wallet.",
            reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML,
            message_effect_id=EFFECT_PARTY,
        )
        # Notify Admins
        user_obj = await db.get_user(user_id)
        uname = (user_obj.get("username") or "").lstrip("@")
        fname = html.escape(user_obj.get("first_name") or "")
        await notify_admins(context, (
            f"<blockquote><b>{ce('gift')} PROMO CODE REDEEMED</b></blockquote>\n"
            f"<b>User:</b> <code>{user_id}</code> ({fname} @{html.escape(uname)})\n"
            f"<b>Code:</b> <code>{html.escape(code)}</code>\n"
            f"<b>Reward:</b> ₹{amount/100:.2f}"
        ), reply_markup=_build_new_member_kb(user_id, uname))
    else:
        await update.message.reply_text(
            f"<blockquote>{ce('fail')} <b>{msg}</b></blockquote>",
            reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML,
        )
    return ConversationHandler.END


async def _process_add_fund(update: Update, context: ContextTypes.DEFAULT_TYPE, amt: float):
    user_id = update.effective_user.id
    gateway = await _active_payment_gateway()
    if gateway == "razorpay":
        try:
            await _send_razorpay_qr(
                context,
                user_id=user_id,
                amount_paise=int(round(amt * 100)),
                plan_id=None,
                order_type="FUND",
            )
            if update.callback_query:
                try:
                    await update.callback_query.message.delete()
                except TelegramError:
                    pass
        except razorpay_checkout.PaymentConfigurationError:
            text = "Razorpay credentials are not configured. Ask the admin to connect Razorpay."
            if update.callback_query:
                await safe_edit_text(update, context, text, main_menu_kb())
            else:
                await update.message.reply_text(text, reply_markup=main_menu_kb())
        except razorpay_checkout.PaymentAuthenticationError:
            text = "Razorpay rejected the saved API keys. Ask the admin to check them."
            if update.callback_query:
                await safe_edit_text(update, context, text, main_menu_kb())
            else:
                await update.message.reply_text(text, reply_markup=main_menu_kb())
        except Exception as exc:
            logger.warning("Razorpay wallet QR creation failed (%s).", type(exc).__name__)
            text = "Razorpay QR generation failed. Please try again or contact support."
            if update.callback_query:
                await safe_edit_text(update, context, text, main_menu_kb())
            else:
                await update.message.reply_text(text, reply_markup=main_menu_kb())
        return

    admin_upi = await db.get_setting("upi_id", "") or os.getenv("DEFAULT_UPI_ID", "").strip()

    if not admin_upi:
        text = (
            f"<blockquote>{ce('fail')} <b>UPI ID not configured by admin.</b>\n"
            f"Please contact support or try again later.</blockquote>"
        )
        if update.callback_query:
            await safe_edit_text(update, context, text, main_menu_kb())
        else:
            await update.message.reply_text(text, reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML)
        return

    chat_id = update.effective_chat.id

    # ── Try PaymentManager SDK first ──────────────────────────────────────
    pm = await _get_pm()
    if pm:
        try:
            order = await asyncio.to_thread(pm.create, user_id=user_id, amount=amt)
            order_id = order.id
            expires_at = order.expires_at.strftime("%d %b %Y, %I:%M %p IST")

            stored = await db.create_fund_request_with_order(
                user_id, order_id, None, int(round(amt * 100)), "FUND",
                payment_gateway="fam",
            )
            if not stored:
                try:
                    await asyncio.to_thread(pm.cancel, order_id)
                except Exception:
                    pass
                raise RuntimeError("The wallet payment order could not be saved.")

            qr_photo = io.BytesIO(order.qr_image)
            qr_photo.name = f"{order_id}.png"
            caption = await _build_qr_caption(
                order_type="FUND",
                amount=amt,
                order_id=order_id,
                plan_id=None,
                expires_text=expires_at,
            )
            buttons = [
                [InlineKeyboardButton("I'VE PAID", callback_data=f"verify_pay_{order_id}", icon_custom_emoji_id=EMOJIS["success"][1], style="success")],
                [InlineKeyboardButton("Copy Order ID", copy_text=CopyTextButton(text=order_id))],
                [InlineKeyboardButton("Cancel", callback_data="user_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
            ]

            if update.callback_query:
                try: await update.callback_query.message.delete()
                except: pass

            msg = await context.bot.send_photo(
                chat_id=chat_id,
                photo=qr_photo,
                caption=caption,
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode=ParseMode.HTML,
            )
            context.job_queue.run_once(
                qr_expiration_job, when=900,
                data={"chat_id": chat_id, "message_id": msg.message_id, "order_id": order_id},
            )
            return

        except Exception as pm_err:
            logger.error(f"PaymentManager create failed for fund: {pm_err}")

    # PM not available or failed — show error to user
    err_text = (
        f"<blockquote>{ce('fail')} <b>QR generation failed.</b>\n"
        f"Please contact support or try again later.</blockquote>"
    )
    if update.callback_query:
        await safe_edit_text(update, context, err_text, main_menu_kb())
    else:
        await update.message.reply_text(err_text, reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML)



async def receive_add_fund_amt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        amt = float(update.message.text.strip())
        if not math.isfinite(amt) or amt < 1: raise ValueError
    except:
        await update.message.reply_text("Please enter a valid amount (minimum ₹1).", reply_markup=cancel_kb())
        return WAIT_FOR_ADD_FUND_AMT

    await _process_add_fund(update, context, amt)
    return ConversationHandler.END


# ── Admin conversations ────────────────────────────────────────────────────────
async def prompt_ticket_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    t_id = int(update.callback_query.data.split("_")[2])
    context.user_data["reply_tkt_id"] = t_id
    tkt = await db.get_ticket(t_id) if hasattr(db, "get_ticket") else {}
    header = f"<blockquote><b>{ce('ticket')} REPLY TO TICKET #{t_id}</b></blockquote>"
    if tkt:
        u_doc = await db.get_user(int(tkt["user_id"]))
        name, uname, uid, _ = _format_user_identity(u_doc, user_id=int(tkt["user_id"]))
        uname_disp = f"@{html.escape(uname)}" if uname else "No username"
        header += (
            f"\n<b>From:</b> {html.escape(name)} ({uname_disp}) · <code>{uid}</code>\n"
            f"<b>Their Message:</b>\n<blockquote>{html.escape(str(tkt.get('message') or ''))}</blockquote>"
        )
    header += "\n\n<i>Type your reply below:</i>"
    await safe_edit_text(update, context, header, cancel_kb())
    return WAIT_FOR_ADMIN_TICKET_REPLY


async def receive_ticket_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reply = (update.message.text or "").strip()
    t_id = context.user_data["reply_tkt_id"]
    admin_user = update.effective_user
    tkt = await db.get_ticket(t_id) if hasattr(db, "get_ticket") else {}
    u_id = await db.reply_ticket(t_id, reply, admin_id=admin_user.id)
    if tkt and isinstance(tkt.get("admin_pins"), list):
        for ref in tkt["admin_pins"]:
            if isinstance(ref, dict) and ref.get("chat_id") and ref.get("message_id"):
                await _unpin_message_safe(context.bot, int(ref["chat_id"]), int(ref["message_id"]))
    u_doc = await db.get_user(u_id) if u_id else {}
    name, uname, uid, _ = _format_user_identity(u_doc, user_id=u_id or 0)
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>Reply Sent &amp; Ticket #{t_id} Closed!</b></blockquote>\n"
        f"<b>Sent To:</b> {html.escape(name)} ({'@' + html.escape(uname) if uname else f'ID {uid}'})",
        reply_markup=await admin_menu_kb(admin_user.id), parse_mode=ParseMode.HTML,
    )
    if u_id:
        orig_msg = html.escape(str((tkt or {}).get("message") or ""))
        orig_block = f"<b>Your Message:</b>\n<blockquote>{orig_msg}</blockquote>\n\n" if orig_msg else ""
        try:
            sent_reply = await context.bot.send_message(
                u_id,
                f"<blockquote><b>{ce('ticket')} SUPPORT REPLY — TICKET #{t_id}</b></blockquote>\n\n"
                f"{orig_block}"
                f"<b>{ce('admin')} Admin Reply:</b>\n<blockquote>{html.escape(reply)}</blockquote>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Open New Ticket", callback_data="user_ticket", icon_custom_emoji_id=EMOJIS["ticket"][1], style="primary")],
                    [InlineKeyboardButton("Main Menu", callback_data="user_main", icon_custom_emoji_id=EMOJIS["store"][1])],
                ]),
            )
            if getattr(sent_reply, "message_id", None):
                await _pin_message_safe(context.bot, u_id, sent_reply.message_id, disable_notification=True)
        except Exception:
            pass
    return ConversationHandler.END


async def prompt_add_prod(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('bag')} Send the New Product NAME:</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_NEW_PROD_NAME


async def receive_prod_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["new_prod_name"] = update.message.text.strip()
    text = (
        f"<blockquote><b>{ce('cart')} SELECT PANEL CATEGORY</b></blockquote>\n\n"
        f"<i>Choose exactly which section this panel belongs to:</i>"
    )
    buttons = [
        [InlineKeyboardButton("Root Only", callback_data="p_cat_root", icon_custom_emoji_id=EMOJIS["shield"][1], style="primary"),
         InlineKeyboardButton("Non-Root Only", callback_data="p_cat_nonroot", icon_custom_emoji_id=EMOJIS["mobile"][1], style="primary")],
        [InlineKeyboardButton("iOS Only", callback_data="p_cat_ios", icon_custom_emoji_id=EMOJIS["apple"][1], style="primary"),
         InlineKeyboardButton("PC Only", callback_data="p_cat_pc", icon_custom_emoji_id=EMOJIS["globe"][1], style="primary")],
        [InlineKeyboardButton("All Devices (Universal)", callback_data="p_cat_both", icon_custom_emoji_id=EMOJIS["sparkle"][1], style="success")],
        [InlineKeyboardButton("Cancel", callback_data="cancel_conv", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")],
    ]
    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)
    return WAIT_FOR_PROD_CAT


async def receive_prod_cat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    raw_cat = query.data.split("_", 2)[2]
    cat = _normalize_prod_cat(raw_cat)
    context.user_data["new_prod_cat"] = cat

    text = (
        f"<blockquote><b>{ce('edit')} Select a Description Preset:</b></blockquote>\n\n"
        f"<b>Category:</b> <code>{_category_label(cat)}</code>\n"
        f"<i>Choose a beautiful preset description or type your own!</i>"
    )
    buttons = [
        [InlineKeyboardButton("Safe / Main ID", callback_data="desc_preset_1", icon_custom_emoji_id=EMOJIS["shield"][1], style="primary")],
        [InlineKeyboardButton("Brutal / Root", callback_data="desc_preset_2", icon_custom_emoji_id=EMOJIS["fire"][1], style="primary")],
        [InlineKeyboardButton("iOS / eSign", callback_data="desc_preset_3", icon_custom_emoji_id=EMOJIS["apple"][1], style="primary")],
        [InlineKeyboardButton("8 Level ID", callback_data="desc_preset_4", icon_custom_emoji_id=EMOJIS["name_icon"][1], style="primary")],
        [InlineKeyboardButton("Drip Client (Non Root)", callback_data="desc_preset_5", icon_custom_emoji_id=EMOJIS["mobile"][1], style="primary")],
        [InlineKeyboardButton("Type Custom Description", callback_data="desc_custom", icon_custom_emoji_id=EMOJIS["pencil"][1], style="primary")],
        [InlineKeyboardButton("Cancel", callback_data="cancel_conv", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")],
    ]
    await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))
    return WAIT_FOR_NEW_PROD_DESC


def _prod_media_prompt_kb(allow_skip: bool = True) -> InlineKeyboardMarkup:
    buttons = []
    if allow_skip:
        buttons.append([InlineKeyboardButton("Skip Media", callback_data="p_media_skip", icon_custom_emoji_id=EMOJIS["right"][1], style="primary")])
    buttons.append([InlineKeyboardButton("Cancel", callback_data="cancel_conv", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")])
    return InlineKeyboardMarkup(buttons)


async def receive_prod_desc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    cb_data = update.callback_query.data
    if cb_data == "desc_custom":
        await safe_edit_text(
            update, context,
            f"<blockquote><b>{ce('edit')} Type your Custom Description (HTML allowed):</b></blockquote>",
            cancel_kb(),
        )
        return WAIT_FOR_CUSTOM_DESC
    elif cb_data.startswith("desc_preset_"):
        preset_id = cb_data.split("_")[2]
        desc = get_preset_desc(preset_id)
        name = context.user_data.get("new_prod_name")
        p_type = _normalize_prod_cat(context.user_data.get("new_prod_cat", "both"))
        prod_id = await db.add_product(name, desc, p_type)
        await db.log_admin_action(update.effective_user.id, "Added Product", f"Name: {name}, Cat: {p_type}")
        context.user_data["editing_media_prod_id"] = prod_id
        context.user_data["media_flow_is_new"] = True
        await safe_edit_text(
            update, context,
            f"<blockquote>{ce('success')} <b>Product '{html.escape(str(name))}' Created!</b>\n"
            f"<b>Category:</b> <code>{_category_label(p_type)}</code></blockquote>\n\n"
            f"<b>{ce('sparkle')} Optional: Add Product Media</b>\n"
            f"<i>Send an Image (Photo), Video, or Animation (GIF) — or a direct URL — for this product, or tap Skip Media.</i>",
            _prod_media_prompt_kb(allow_skip=True),
        )
        return WAIT_FOR_PROD_MEDIA


async def receive_custom_desc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Use text_html to preserve premium emojis and formatting
    desc = (update.message.text_html or update.message.text or "").strip()
    name = context.user_data.get("new_prod_name")
    p_type = _normalize_prod_cat(context.user_data.get("new_prod_cat", "both"))
    prod_id = await db.add_product(name, desc, p_type)
    await db.log_admin_action(update.effective_user.id, "Added Product", f"Name: {name}, Cat: {p_type}")
    context.user_data["editing_media_prod_id"] = prod_id
    context.user_data["media_flow_is_new"] = True
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>Product '{html.escape(str(name))}' Created!</b>\n"
        f"<b>Category:</b> <code>{_category_label(p_type)}</code></blockquote>\n\n"
        f"<b>{ce('sparkle')} Optional: Add Product Media</b>\n"
        f"<i>Send an Image (Photo), Video, or Animation (GIF) — or a direct URL — for this product, or tap Skip Media.</i>",
        reply_markup=_prod_media_prompt_kb(allow_skip=True), parse_mode=ParseMode.HTML,
    )
    return WAIT_FOR_PROD_MEDIA


async def prompt_edit_prod_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        await update.callback_query.answer("Super Admin Only!", show_alert=True)
        return ConversationHandler.END
    await update.callback_query.answer()
    p_id = int(update.callback_query.data.split("_")[3])
    context.user_data["editing_media_prod_id"] = p_id
    context.user_data["media_flow_is_new"] = False
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('sparkle')} SET / UPDATE PRODUCT MEDIA</b></blockquote>\n"
        f"{get_line(10)}\n"
        f"<i>Send an <b>Image (Photo)</b>, <b>Video</b>, <b>GIF</b>, or <b>ANY https:// link</b> (t.me, YouTube, ImgBB, CDN, etc.).\n"
        f"Links display as an <b>invisible large preview right ABOVE</b> the quote card!</i>",
        cancel_kb(),
    )
    return WAIT_FOR_PROD_MEDIA


async def receive_prod_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return ConversationHandler.END
    prod_id = context.user_data.get("editing_media_prod_id")
    if not prod_id:
        await update.effective_message.reply_text(
            f"<blockquote>{ce('fail')} No product selected for media update.</blockquote>",
            reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
        )
        context.user_data.clear()
        return ConversationHandler.END

    media_url, media_type = _extract_media_from_message(update.effective_message)
    if not media_url or not media_type:
        await update.effective_message.reply_text(
            f"<blockquote>{ce('warning')} Please send a <b>Photo</b>, <b>Video</b>, <b>Animation (GIF)</b>, or a valid <b>https:// URL</b>.</blockquote>",
            reply_markup=_prod_media_prompt_kb(allow_skip=bool(context.user_data.get("media_flow_is_new"))),
            parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_PROD_MEDIA

    await db.update_product_media(prod_id, media_url, media_type)
    await db.log_admin_action(update.effective_user.id, "Updated Product Media", f"PID: {prod_id}, Type: {media_type}")
    p = await db.get_product(prod_id)
    text, markup = _admin_product_view(p)
    await _send_media_message(
        context.bot,
        update.effective_chat.id,
        f"<blockquote>{ce('success')} <b>Product Media Saved ({_media_label(media_url, media_type)})!</b></blockquote>\n\n{text}",
        markup,
        media_url=media_url,
        media_type=media_type,
        header_text=f"<blockquote>{ce('success')} <b>Product Media Saved!</b></blockquote>",
    )
    context.user_data.clear()
    return ConversationHandler.END


async def skip_prod_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer("Skipped media.")
    prod_id = context.user_data.get("editing_media_prod_id")
    if prod_id:
        p = await db.get_product(prod_id)
        if p:
            text, markup = _admin_product_view(p)
            await safe_edit_text(
                update, context,
                f"<blockquote>{ce('success')} <b>Product Added Successfully!</b></blockquote>\n\n{text}",
                markup,
            )
            context.user_data.clear()
            return ConversationHandler.END
    await safe_edit_text(
        update, context,
        f"<blockquote>{ce('success')} <b>Product Added Successfully!</b></blockquote>",
        await admin_menu_kb(update.effective_user.id),
    )
    context.user_data.clear()
    return ConversationHandler.END


async def prompt_edit_prod_emoji(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        await update.callback_query.answer("Super Admin Only!", show_alert=True)
        return ConversationHandler.END
    await update.callback_query.answer()
    p_id = int(update.callback_query.data.split("_")[3])
    context.user_data["editing_emoji_prod_id"] = p_id
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('sparkle')} SET PANEL BUTTON EMOJI</b></blockquote>\n\n"
        f"<i>Send the <b>Telegram Premium Custom Emoji</b> you want on this panel's BUY button!</i>\n\n"
        f"• Directly send any Custom Emoji in chat\n"
        f"• Or paste its numeric <code>custom_emoji_id</code>\n"
        f"• Or send any normal emoji",
        cancel_kb(),
    )
    return WAIT_FOR_PROD_EMOJI


async def receive_prod_emoji(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return ConversationHandler.END
    prod_id = context.user_data.get("editing_emoji_prod_id")
    if not prod_id:
        await update.effective_message.reply_text(
            f"<blockquote>{ce('fail')} No panel selected.</blockquote>",
            reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
        )
        return ConversationHandler.END
    em_id, em_fb = _extract_custom_emoji(update.effective_message)
    if not em_id and not em_fb:
        await update.effective_message.reply_text(
            f"<blockquote>{ce('warning')} Please send a Custom Premium Emoji, a standard emoji, or a numeric emoji ID.</blockquote>",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_PROD_EMOJI
    await db.update_product_emoji(prod_id, em_id, em_fb)
    await db.log_admin_action(update.effective_user.id, "Updated Product Emoji", f"PID: {prod_id}, EmojiID: {em_id or em_fb}")
    p = await db.get_product(prod_id)
    text, markup = _admin_product_view(p)
    await update.effective_message.reply_text(
        f"<blockquote>{ce('success')} <b>Button Emoji Updated!</b></blockquote>\n\n{text}",
        reply_markup=markup, parse_mode=ParseMode.HTML,
    )
    context.user_data.clear()
    return ConversationHandler.END


async def prompt_edit_prod_demo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        await update.callback_query.answer("Super Admin Only!", show_alert=True)
        return ConversationHandler.END
    await update.callback_query.answer()
    p_id = int(update.callback_query.data.split("_")[3])
    context.user_data["editing_demo_prod_id"] = p_id
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('rocket')} SET PANEL DEMO VIDEO</b></blockquote>\n\n"
        f"<i>Send the demo <b>Video</b>, <b>GIF / Animation</b>, <b>Photo</b>, or a video link (<code>https://...</code>) "
        f"that users will see when tapping <b>Watch Demo</b> on this panel!</i>",
        cancel_kb(),
    )
    return WAIT_FOR_PROD_DEMO


async def receive_prod_demo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return ConversationHandler.END
    prod_id = context.user_data.get("editing_demo_prod_id")
    if not prod_id:
        await update.effective_message.reply_text(
            f"<blockquote>{ce('fail')} No panel selected.</blockquote>",
            reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
        )
        return ConversationHandler.END
    msg = update.effective_message
    demo_url, demo_type = _extract_media_from_message(msg)
    if not demo_url or not demo_type:
        await msg.reply_text(
            f"<blockquote>{ce('warning')} Please send a <b>Video</b>, <b>GIF</b>, <b>Photo</b>, or any <b>https://</b> link (YouTube, t.me, Drive, CDN, etc.).</blockquote>",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_PROD_DEMO
    await db.update_product_demo(prod_id, demo_url, demo_type)
    await db.log_admin_action(update.effective_user.id, "Updated Product Demo", f"PID: {prod_id}, Type: {demo_type}")
    p = await db.get_product(prod_id)
    text, markup = _admin_product_view(p)
    await _send_media_message(
        context.bot,
        update.effective_chat.id,
        f"<blockquote>{ce('success')} <b>Demo Saved ({_media_label(demo_url, demo_type)})!</b></blockquote>\n\n{text}",
        markup,
        media_url=demo_url,
        media_type=demo_type,
        header_text=f"<blockquote>{ce('success')} <b>Demo Saved!</b></blockquote>",
    )
    context.user_data.clear()
    return ConversationHandler.END


async def prompt_edit_prod_apk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        await update.callback_query.answer("Super Admin Only!", show_alert=True)
        return ConversationHandler.END
    await update.callback_query.answer()
    p_id = int(update.callback_query.data.split("_")[3])
    context.user_data["editing_apk_prod_id"] = p_id
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('disk')} SET PANEL APK DOWNLOAD LINK</b></blockquote>\n\n"
        f"<i>Send the direct APK / Telegram post link (<code>https://...</code>) for this panel, "
        f"or type <code>clear</code> to use the global download channel.</i>",
        cancel_kb(),
    )
    return WAIT_FOR_PROD_APK


async def receive_prod_apk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return ConversationHandler.END
    prod_id = context.user_data.get("editing_apk_prod_id")
    if not prod_id:
        await update.effective_message.reply_text(
            f"<blockquote>{ce('fail')} No panel selected.</blockquote>",
            reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
        )
        return ConversationHandler.END
    raw = (update.effective_message.text or "").strip()
    if raw.lower() in ("clear", "remove", "none", "reset"):
        link = None
    elif _is_valid_http_url(raw):
        link = raw
    else:
        await update.effective_message.reply_text(
            f"<blockquote>{ce('warning')} Send a valid <code>https://...</code> link, or type <code>clear</code>.</blockquote>",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_PROD_APK
    await db.update_product_download_link(prod_id, link)
    await db.log_admin_action(update.effective_user.id, "Updated Product APK Link", f"PID: {prod_id}")
    p = await db.get_product(prod_id)
    text, markup = _admin_product_view(p)
    await update.effective_message.reply_text(
        f"<blockquote>{ce('success')} <b>APK Download Link {'Updated' if link else 'Cleared'}!</b></blockquote>\n\n{text}",
        reply_markup=markup, parse_mode=ParseMode.HTML,
    )
    context.user_data.clear()
    return ConversationHandler.END


async def prompt_panel_api_key(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('key')} CONNECT PANEL API KEY</b></blockquote>\n\n"
        f"Send your bearer API key (e.g. <code>sp_sk_live_...</code>).\n"
        f"<i>Your message will be deleted immediately and stored encrypted.</i>",
        cancel_kb(),
    )
    return WAIT_FOR_PANEL_API_KEY


async def receive_panel_api_key(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw_key = (update.message.text or "").strip()
    try:
        await update.message.delete()
    except Exception:
        pass
    if len(raw_key) < 10:
        await context.bot.send_message(
            update.effective_chat.id,
            f"<blockquote>{ce('warning')} Invalid API key format. Try again.</blockquote>",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_PANEL_API_KEY
    cfg = await _panel_api_settings()
    base_url = cfg["base_url"]
    try:
        bal = await asyncio.to_thread(panel_api_client.fetch_balance, base_url, raw_key)
    except Exception as exc:
        await context.bot.send_message(
            update.effective_chat.id,
            f"<blockquote>{ce('fail')} <b>API Key validation failed:</b> {html.escape(str(exc))}</blockquote>",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_PANEL_API_KEY
    enc = _payment_cipher().encrypt(raw_key.encode()).decode()
    await db.set_setting("panel_api_credentials", {"base_url": base_url, "api_key_enc": enc})
    await db.log_admin_action(update.effective_user.id, "Connected Panel API", base_url)
    await context.bot.send_message(
        update.effective_chat.id,
        f"<blockquote>{ce('success')} <b>Panel API Connected!</b></blockquote>\n\n"
        f"<b>Base URL:</b> <code>{html.escape(base_url)}</code>\n"
        f"<b>Live Balance:</b> <code>${html.escape(str(bal))}</code>",
        reply_markup=_panel_api_menu_kb(True), parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


async def prompt_panel_api_base(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    cfg = await _panel_api_settings()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('link')} PANEL API BASE URL</b></blockquote>\n\n"
        f"<b>Current:</b> <code>{html.escape(cfg['base_url'])}</code>\n\n"
        f"Send new HTTPS base URL (default: <code>https://anixmodspanel.lol</code>).",
        cancel_kb(),
    )
    return WAIT_FOR_PANEL_API_BASE


async def receive_panel_api_base(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = (update.message.text or "").strip().rstrip("/")
    if not raw.lower().startswith("https://"):
        await update.message.reply_text(
            f"<blockquote>{ce('warning')} Base URL must start with <code>https://</code>.</blockquote>",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_PANEL_API_BASE
    stored = await db.get_setting("panel_api_credentials", None)
    new_doc = dict(stored) if isinstance(stored, dict) else {}
    new_doc["base_url"] = raw
    await db.set_setting("panel_api_credentials", new_doc)
    await db.log_admin_action(update.effective_user.id, "Changed Panel API Base URL", raw)
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>Base URL updated:</b> <code>{html.escape(raw)}</code></blockquote>",
        reply_markup=_panel_api_menu_kb(bool(new_doc.get("api_key_enc"))), parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


async def prompt_enter_plan_api_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    pl_id = int(update.callback_query.data.split("_")[3])
    context.user_data["link_api_plan_id"] = pl_id
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('pencil')} ENTER API PRODUCT ID</b></blockquote>\n\n"
        f"Send the Panel API Product ID (for example: <code>1738770227</code>).",
        cancel_kb(),
    )
    return WAIT_FOR_PLAN_API_ID


async def receive_plan_api_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = (update.message.text or "").strip().lstrip("#")
    pl_id = context.user_data.get("link_api_plan_id")
    if not raw or len(raw) > 64 or not pl_id:
        await update.message.reply_text(
            f"<blockquote>{ce('warning')} Send a valid API Product ID (e.g. <code>1738770227</code>).</blockquote>",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_PLAN_API_ID
    await db.update_plan_api_product(int(pl_id), raw, api_enabled=True)
    await db.log_admin_action(update.effective_user.id, "Linked API Product ID", f"Plan {pl_id} -> #{raw}")
    plan = await db.get_plan(int(pl_id))
    p_id = plan.get("product_id", 0) if plan else 0
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>Plan linked to API Product <code>#{html.escape(raw)}</code>!</b></blockquote>",
        reply_markup=back_kb(f"adm_plans_{p_id}"), parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


async def prompt_setup_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        await update.callback_query.answer("Super Admin Only!", show_alert=True)
        return ConversationHandler.END
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('rocket')} UPLOAD FIRST-START SETUP VIDEO</b></blockquote>\n\n"
        f"<i>Send your Setup <b>Video</b>, <b>GIF / Animation</b>, or direct <code>https://...</code> video URL. "
        f"Every new user who starts the bot will automatically receive this video first!</i>",
        cancel_kb(),
    )
    return WAIT_FOR_SETUP_VIDEO


async def receive_setup_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return ConversationHandler.END
    media_url, media_type = _extract_media_from_message(update.effective_message)
    if not media_url or not media_type:
        await update.effective_message.reply_text(
            f"<blockquote>{ce('warning')} Please send a <b>Video</b>, <b>Animation (GIF)</b>, <b>Photo</b>, or a valid <b>https:// URL</b>.</blockquote>",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_SETUP_VIDEO
    await db.set_setting("setup_video_url", media_url)
    await db.set_setting("setup_video_type", media_type)
    await db.set_setting("setup_video_enabled", "1")
    await db.log_admin_action(update.effective_user.id, "Updated Setup Video", f"Type: {media_type}")
    await _send_media_message(
        context.bot,
        update.effective_chat.id,
        f"<blockquote>{ce('success')} <b>Setup Video Saved ({_media_label(media_url, media_type)})!</b></blockquote>\n\n"
        f"<i>Auto-send is now ON for all new users starting the bot.</i>",
        _setup_video_kb(True, True),
        media_url=media_url,
        media_type=media_type,
        header_text=f"<blockquote>{ce('success')} <b>Setup Video Saved!</b></blockquote>",
    )
    context.user_data.clear()
    return ConversationHandler.END


async def prompt_setup_caption(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        await update.callback_query.answer("Super Admin Only!", show_alert=True)
        return ConversationHandler.END
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('pencil')} EDIT SETUP VIDEO CAPTION</b></blockquote>\n\n"
        f"<i>Send the caption text (HTML &amp; Premium Emojis supported) shown below the setup video:</i>",
        cancel_kb(),
    )
    return WAIT_FOR_SETUP_CAPTION


async def receive_setup_caption(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return ConversationHandler.END
    caption = (update.effective_message.text_html or update.effective_message.text or "").strip()
    if not caption:
        await update.effective_message.reply_text("Caption cannot be empty.", reply_markup=cancel_kb())
        return WAIT_FOR_SETUP_CAPTION
    await db.set_setting("setup_video_caption", caption)
    await db.log_admin_action(update.effective_user.id, "Updated Setup Video Caption", "Setting Updated")
    sv_url = await db.get_setting("setup_video_url", None)
    sv_type = await db.get_setting("setup_video_type", None)
    sv_enabled = str(await db.get_setting("setup_video_enabled", "1")) != "0"
    await update.effective_message.reply_text(
        f"<blockquote>{ce('success')} <b>Setup Video Caption Updated!</b></blockquote>",
        reply_markup=_setup_video_kb(_is_valid_media(sv_url, sv_type), sv_enabled),
        parse_mode=ParseMode.HTML,
    )
    context.user_data.clear()
    return ConversationHandler.END


async def prompt_start_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        await update.callback_query.answer("Super Admin Only!", show_alert=True)
        return ConversationHandler.END
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('sparkle')} UPDATE /START MEDIA</b></blockquote>\n"
        f"{get_line(10)}\n"
        f"<i>Send any <b>Image (Photo)</b>, <b>Video</b>, <b>GIF</b>, or <b>ANY https:// link</b> (t.me, YouTube, ImgBB, CDN, etc.).\n"
        f"Links render as an <b>invisible large preview ABOVE</b> your welcome quote!</i>",
        cancel_kb(),
    )
    return WAIT_FOR_START_MEDIA


async def receive_start_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return ConversationHandler.END
    media_url, media_type = _extract_media_from_message(update.effective_message)
    if not media_url or not media_type:
        await update.effective_message.reply_text(
            f"<blockquote>{ce('warning')} Please send a <b>Photo</b>, <b>Video</b>, <b>Animation (GIF)</b>, or a valid <b>https:// URL</b>.</blockquote>",
            reply_markup=cancel_kb(),
            parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_START_MEDIA

    await db.set_setting("start_media_url", media_url)
    await db.set_setting("start_media_type", media_type)
    await db.log_admin_action(update.effective_user.id, "Updated Start Media", f"Type: {media_type}")
    await _send_media_message(
        context.bot,
        update.effective_chat.id,
        f"<blockquote>{ce('success')} <b>/start Media Updated ({_media_label(media_url, media_type)})!</b></blockquote>\n\n"
        f"<i>This is how users will see your /start welcome banner.</i>",
        _start_media_kb(True),
        media_url=media_url,
        media_type=media_type,
        header_text=f"<blockquote>{ce('success')} <b>/start Media Updated!</b></blockquote>",
    )
    context.user_data.clear()
    return ConversationHandler.END


@user_access_required
async def prompt_edit_desc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    p_id = int(update.callback_query.data.split("_")[3])
    context.user_data["editing_prod_id"] = p_id
    text = (
        f"<blockquote><b>{ce('edit')} Update Description:</b></blockquote>\n\n"
        f"<i>Choose a preset or type custom!</i>"
    )
    buttons = [
        [InlineKeyboardButton("Safe / Main ID", callback_data="edit_preset_1", icon_custom_emoji_id=EMOJIS["shield"][1], style="primary")],
        [InlineKeyboardButton("Brutal / Root", callback_data="edit_preset_2", icon_custom_emoji_id=EMOJIS["fire"][1], style="primary")],
        [InlineKeyboardButton("iOS / eSign", callback_data="edit_preset_3", icon_custom_emoji_id=EMOJIS["apple"][1], style="primary")],
        [InlineKeyboardButton("8 Level ID", callback_data="edit_preset_4", icon_custom_emoji_id=EMOJIS["name_icon"][1], style="primary")],
        [InlineKeyboardButton("Drip Client (Non Root)", callback_data="edit_preset_5", icon_custom_emoji_id=EMOJIS["mobile"][1], style="primary")],
        [InlineKeyboardButton("Type Custom", callback_data="edit_custom", icon_custom_emoji_id=EMOJIS["pencil"][1], style="primary")],
        [InlineKeyboardButton("Cancel", callback_data="cancel_conv", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")],
    ]
    await safe_edit_text(update, context, text, InlineKeyboardMarkup(buttons))
    return WAIT_FOR_EDIT_PROD_DESC


async def receive_edit_prod_desc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    prod_id = context.user_data.get("editing_prod_id")
    if not prod_id:
        if update.message:
            await update.message.reply_text("Error: No product in editing state.", reply_markup=await admin_menu_kb(update.effective_user.id))
        return ConversationHandler.END

    if update.callback_query:
        await update.callback_query.answer()
        cb_data = update.callback_query.data
        if cb_data == "edit_custom":
            await safe_edit_text(
                update, context,
                f"<blockquote><b>{ce('pencil')} Type your Custom Description (HTML allowed):</b></blockquote>",
                cancel_kb(),
            )
            return WAIT_FOR_EDIT_PROD_DESC
        elif cb_data.startswith("edit_preset_"):
            preset_id = cb_data.split("_")[2]
            desc = get_preset_desc(preset_id)
            await db.update_product_description(prod_id, desc)
            await db.log_admin_action(update.effective_user.id, "Edited Product Description", f"PID: {prod_id}")
            p = await db.get_product(prod_id)
            text, markup = _admin_product_view(p)
            await safe_edit_text(update, context, f"<blockquote>{ce('success')} <b>Description Updated!</b></blockquote>\n\n{text}", markup)
            context.user_data.clear()
            return ConversationHandler.END
    else:
        # Use text_html to preserve premium emojis and formatting
        new_desc = (update.message.text_html or update.message.text or "").strip()
        await db.update_product_description(prod_id, new_desc)
        await db.log_admin_action(update.effective_user.id, "Edited Product Description", f"PID: {prod_id}")
        p = await db.get_product(prod_id)
        text, markup = _admin_product_view(p)
        await update.message.reply_text(
            f"<blockquote>{ce('success')} <b>Description Updated!</b></blockquote>\n\n{text}",
            reply_markup=markup, parse_mode=ParseMode.HTML,
        )
        context.user_data.clear()
        return ConversationHandler.END


@user_access_required
async def prompt_set_dl_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    curr = await db.get_setting("global_channel_link", "") or "Not Set"
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('link')} EDIT DOWNLOAD CHANNEL LINK</b></blockquote>\n\n"
        f"<b>Current:</b> <code>{html.escape(str(curr))}</code>\n\n"
        f"Send a valid <code>https://</code> channel URL, or send <code>clear</code> to remove.",
        cancel_kb(),
    )
    return WAIT_FOR_PROD_LINK


async def receive_set_dl_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = (update.message.text or "").strip()
    if raw.lower() in ("clear", "remove", "none"):
        await db.set_setting("global_channel_link", "")
        msg = "Download Channel Link removed."
    elif _is_valid_http_url(raw):
        await db.set_setting("global_channel_link", raw)
        msg = f"Download Channel Link updated!\n<code>{html.escape(raw)}</code>"
    else:
        await update.message.reply_text(
            f"<blockquote>{ce('warning')} Send a valid <code>https://</code> URL (or <code>clear</code>).</blockquote>",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_PROD_LINK
    await db.log_admin_action(update.effective_user.id, "Changed Download Link", raw[:100])
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>{msg}</b></blockquote>",
        reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


async def prompt_add_plan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    p_id = int(update.callback_query.data.split("_")[3])
    context.user_data["add_plan_pid"] = p_id
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('time')} Send duration string (e.g. 7 Days or 1 Month):</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_PLAN_DUR


async def receive_plan_dur(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["add_plan_dur"] = update.message.text.strip()
    await update.message.reply_text(
        f"<blockquote><b>{ce('money')} Send price in INR (e.g. 150 for ₹150):</b></blockquote>",
        reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
    )
    return WAIT_FOR_PLAN_PRICE


async def _finish_plan_add(update: Update, context: ContextTypes.DEFAULT_TYPE, mode_note: str):
    """Shared: log action + render the Manage Plans screen after a plan is added."""
    prod_id = context.user_data.get("add_plan_pid")
    await db.log_admin_action(update.effective_user.id, "Added Plan", f"PID: {prod_id} ({mode_note})")
    plans = await db.get_plans(prod_id)
    text = (
        f"<blockquote>{ce('success')} <b>Plan Added Successfully!</b></blockquote>\n\n"
        f"<blockquote><b>📋 MANAGE PLANS</b></blockquote>\n"
        f"<i>Click a plan to delete it. Add another below.</i>\n{get_line(12)}"
    )
    buttons = []
    for pl in plans:
        buttons.append([InlineKeyboardButton(
            f"{pl['duration']} — ₹{pl['price']/100:.2f}",
            callback_data=f"adm_plan_del_{pl['id']}",
            icon_custom_emoji_id=EMOJIS["fail"][1],
            style="danger"
        )])
    buttons.append([InlineKeyboardButton("Add New Plan", callback_data=f"adm_add_plan_{prod_id}", icon_custom_emoji_id=EMOJIS["plus"][1], style="success")])
    buttons.append([InlineKeyboardButton("Back to Product", callback_data=f"adm_prod_{prod_id}", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")])
    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)


async def receive_plan_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        price = int(float(update.message.text.strip()) * 100)
        context.user_data["add_plan_price"] = price
    except Exception:
        await update.message.reply_text("Invalid Price. Send a number (e.g. 150):", reply_markup=cancel_kb())
        return WAIT_FOR_PLAN_PRICE
    # ── Manual mode: plan saved directly, keys delivered from local stock ──
    prod_id = context.user_data.get("add_plan_pid")
    await db.add_plan(prod_id, context.user_data.get("add_plan_dur", ""), context.user_data.pop("add_plan_price", 0))
    await _finish_plan_add(update, context, "Manual")
    context.user_data.clear()
    return ConversationHandler.END


async def prompt_add_keys(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    pl_id = int(update.callback_query.data.split("_")[2])
    context.user_data["add_key_plan"] = pl_id
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('key')} Send keys separated by newline (one key per line):</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_ADD_KEYS


async def receive_add_keys(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keys = [k.strip() for k in update.message.text.split("\n") if k.strip()]
    count = await db.add_keys(context.user_data["add_key_plan"], keys)
    await db.log_admin_action(update.effective_user.id, "Added Keys", f"Count: {count}")
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>Successfully added {count} unique keys!</b></blockquote>",
        reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
    )
    context.user_data.clear()
    return ConversationHandler.END


async def prompt_create_promo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('promo')} Send the new Promo Code (e.g. VIP2026):</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_PROMO_CODE


async def receive_promo_code(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["promo_code"] = update.message.text.strip().upper()
    await update.message.reply_text(
        f"<blockquote><b>{ce('money')} Send reward amount in INR (e.g. 50):</b></blockquote>",
        reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
    )
    return WAIT_FOR_PROMO_REWARD


async def receive_promo_reward(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        context.user_data["promo_reward"] = int(float(update.message.text.strip()) * 100)
        await update.message.reply_text(
            f"<blockquote><b>{ce('user')} Send max uses (e.g. 100 for 100 users):</b></blockquote>",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_PROMO_USES
    except Exception:
        await update.message.reply_text("Invalid amount.", reply_markup=await admin_menu_kb(update.effective_user.id))
        return ConversationHandler.END


async def receive_promo_uses(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        uses = int(update.message.text.strip())
        code = context.user_data["promo_code"]
        reward = context.user_data["promo_reward"]
        if await db.create_promo(code, reward, uses):
            await update.message.reply_text(
                f"<blockquote>{ce('success')} <b>Promo Code <code>{code}</code> Created!</b></blockquote>",
                reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
            )
        else:
            await update.message.reply_text(
                f"<blockquote>{ce('fail')} <b>Code already exists!</b></blockquote>",
                reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
            )
    except Exception:
        await update.message.reply_text("Invalid number.", reply_markup=await admin_menu_kb(update.effective_user.id))
    context.user_data.clear()
    return ConversationHandler.END


async def prompt_edit_faq(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('memo')} Send the new FAQ Text (HTML supported):</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_FAQ


async def receive_edit_faq(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await db.set_setting("faq_text", update.message.text_html or update.message.text)
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>FAQ Updated Successfully!</b></blockquote>",
        reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


async def prompt_edit_tos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('memo')} Send the new Terms of Service (TOS) Text:</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_TOS


async def receive_edit_tos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await db.set_setting("tos_text", update.message.text_html or update.message.text)
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>TOS Updated Successfully!</b></blockquote>",
        reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


async def prompt_edit_howto_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('memo')} Send the new HOW TO USE Text (HTML supported):</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_HOW_TO_TEXT


async def receive_howto_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await db.set_setting("how_to_text", update.message.text_html or update.message.text)
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>How To Use Text Updated Successfully!</b></blockquote>",
        reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


async def prompt_edit_howto_vid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    curr = await db.get_setting("how_to_video", "") or "Not Set"
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('link')} EDIT SETUP GUIDE / CHANNEL LINK</b></blockquote>\n\n"
        f"<b>Current:</b> <code>{html.escape(str(curr))}</code>\n\n"
        f"Send your tutorial video or channel link (<code>https://...</code>), or send <code>clear</code> to remove.",
        cancel_kb(),
    )
    return WAIT_FOR_HOW_TO_VIDEO


async def receive_howto_vid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = (update.message.text or "").strip()
    if raw.lower() in ("clear", "remove", "none"):
        await db.set_setting("how_to_video", "")
        msg = "Setup Guide / Channel Link removed."
    elif _is_valid_http_url(raw):
        await db.set_setting("how_to_video", raw)
        msg = f"Setup Guide / Channel Link updated!\n<code>{html.escape(raw)}</code>"
    else:
        await update.message.reply_text(
            f"<blockquote>{ce('warning')} Send a valid <code>https://</code> URL (or <code>clear</code>).</blockquote>",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_HOW_TO_VIDEO
    await db.log_admin_action(update.effective_user.id, "Updated Setup Guide Link", raw[:100])
    sv_url = await db.get_setting("setup_video_url", None)
    sv_type = await db.get_setting("setup_video_type", None)
    sv_enabled = str(await db.get_setting("setup_video_enabled", "1")) != "0"
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>{msg}</b></blockquote>",
        reply_markup=_setup_video_kb(_is_valid_media(sv_url, sv_type), sv_enabled),
        parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


# Strong references for active background broadcast tasks so GC cannot cancel them.
_ACTIVE_BROADCAST_TASKS = set()
BROADCAST_CONCURRENCY = 28
BROADCAST_DB_BATCH_SIZE = 200


def _broadcast_action_kb() -> InlineKeyboardMarkup:
    """2 clean action buttons attached beneath every broadcasted message."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "BUY PANEL",
            callback_data="user_buy_hack",
            icon_custom_emoji_id=EMOJIS["cart"][1],
            style="success",
        ),
        InlineKeyboardButton(
            "SUPPORT",
            callback_data="user_contact",
            icon_custom_emoji_id=EMOJIS["contact"][1],
            style="primary",
        ),
    ]])


@staff_required
async def prompt_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    cb_data = update.callback_query.data
    user_data_dict = context.user_data
    audience = user_data_dict.get("broadcast_audience", "all")
    mode = user_data_dict.get("broadcast_mode", "copy")

    if cb_data == "adm_bcast_buyers":
        audience = "buyers"
    elif cb_data == "adm_bcast_failed":
        audience = "failed"
    elif cb_data == "adm_bcast_all":
        audience = "all"
    elif cb_data == "adm_bcast_mode_copy":
        mode = "copy"
    elif cb_data == "adm_bcast_mode_fwd":
        mode = "forward"

    user_data_dict["broadcast_audience"] = audience
    user_data_dict["broadcast_mode"] = mode

    aud_label = {
        "all": "All Users",
        "buyers": "Buyers Only (Spent > ₹0)",
        "failed": "Retry Last Failed Users",
    }[audience]
    mode_label = (
        "Copy + 2 Buttons (BUY PANEL & SUPPORT)"
        if mode == "copy"
        else "Forward Tag (keeps original header; Telegram hides buttons on raw forwards)"
    )

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("All Users" + (" ✓" if audience == "all" else ""), callback_data="adm_bcast_all", icon_custom_emoji_id=EMOJIS["user"][1], style="success" if audience == "all" else "primary"),
            InlineKeyboardButton("Buyers" + (" ✓" if audience == "buyers" else ""), callback_data="adm_bcast_buyers", icon_custom_emoji_id=EMOJIS["money"][1], style="success" if audience == "buyers" else "primary"),
        ],
        [InlineKeyboardButton("Retry Failed" + (" ✓" if audience == "failed" else ""), callback_data="adm_bcast_failed", icon_custom_emoji_id=EMOJIS["refresh"][1], style="success" if audience == "failed" else "primary")],
        [
            InlineKeyboardButton("Copy + 2 Buttons" + (" ✓" if mode == "copy" else ""), callback_data="adm_bcast_mode_copy", icon_custom_emoji_id=EMOJIS["sparkle"][1], style="success" if mode == "copy" else "primary"),
            InlineKeyboardButton("Forward Tag" + (" ✓" if mode == "forward" else ""), callback_data="adm_bcast_mode_fwd", icon_custom_emoji_id=EMOJIS["outbox"][1], style="success" if mode == "forward" else "primary"),
        ],
        [InlineKeyboardButton("Cancel", callback_data="cancel_conv", icon_custom_emoji_id=EMOJIS["fail"][1], style="danger")],
    ])
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('broadcast')} FAST BROADCAST STUDIO</b></blockquote>\n\n"
        f"<b>Audience:</b> <code>{aud_label}</code>\n"
        f"<b>Mode:</b> <code>{mode_label}</code>\n"
        f"<b>Speed:</b> <code>{BROADCAST_CONCURRENCY}x parallel (non-blocking background)</code>\n\n"
        f"<i>Send any message now — Text, Photo, Video, GIF, Sticker, Voice, Poll, or Forwarded Post. "
        f"Bot stays 100% responsive while broadcast completes in seconds!</i>",
        kb,
    )
    return WAIT_FOR_BROADCAST


async def _broadcast_operation(context, operation, uid, msg, reply_markup=None):
    """Run one Telegram broadcast operation with RetryAfter backoff & safe fallback."""
    for attempt in range(3):
        try:
            if operation == "forward":
                await context.bot.forward_message(
                    chat_id=uid,
                    from_chat_id=msg.chat_id,
                    message_id=msg.message_id,
                )
            else:
                kwargs = {
                    "chat_id": uid,
                    "from_chat_id": msg.chat_id,
                    "message_id": msg.message_id,
                }
                if reply_markup is not None:
                    kwargs["reply_markup"] = reply_markup
                try:
                    await context.bot.copy_message(**kwargs)
                except BadRequest as exc:
                    err_low = str(exc).lower()
                    # Some message types (polls, dice, etc.) or strict clients
                    # reject inline buttons on copy_message — retry cleanly without markup.
                    if reply_markup is not None and any(
                        tok in err_low for tok in ("reply_markup", "button", "markup", "keyboard", "emoji")
                    ):
                        kwargs.pop("reply_markup", None)
                        await context.bot.copy_message(**kwargs)
                    else:
                        raise
            return True, ""
        except RetryAfter as exc:
            if attempt >= 2:
                return False, f"Telegram rate limit after retry ({exc})"
            await asyncio.sleep(min(float(exc.retry_after), 30.0) + 0.1)
        except Exception as exc:
            return False, str(exc)
    return False, "Telegram delivery failed after retry"


def _broadcast_recipient_blocked(error: str) -> bool:
    lowered = error.lower()
    return any(
        marker in lowered
        for marker in (
            "forbidden",
            "deactivated",
            "blocked",
            "chat not found",
            "user is deactivated",
            "voice_messages_forbidden",
        )
    )


async def _deliver_broadcast_message(context, msg, uid, is_forwarded, reply_markup=None, mode: str = "copy"):
    """Deliver one broadcast safely with Copy+2-Buttons default or Forward mode."""
    if mode == "forward":
        sent, forward_error = await _broadcast_operation(context, "forward", uid, msg)
        if sent:
            return "sent", ""
        if _broadcast_recipient_blocked(forward_error):
            return "blocked", forward_error
        sent, copy_error = await _broadcast_operation(context, "copy", uid, msg, reply_markup=reply_markup)
        if sent:
            return "sent", ""
        error = f"Forward: {forward_error} | Copy: {copy_error}"
    else:
        sent, copy_error = await _broadcast_operation(context, "copy", uid, msg, reply_markup=reply_markup)
        if sent:
            return "sent", ""
        if _broadcast_recipient_blocked(copy_error):
            return "blocked", copy_error
        # If a forwarded/special post cannot be copied, fall back to forward_message cleanly.
        if is_forwarded or hasattr(context.bot, "forward_message"):
            sent, forward_error = await _broadcast_operation(context, "forward", uid, msg)
            if sent:
                return "sent", ""
            error = f"Copy: {copy_error} | Forward: {forward_error}"
        else:
            error = copy_error

    if _broadcast_recipient_blocked(error):
        return "blocked", error
    return "failed", error


async def _run_broadcast_job(
    context,
    msg,
    status_msg,
    admin_id: int,
    user_ids: list,
    *,
    is_forwarded: bool,
    mode: str = "copy",
    reply_markup=None,
    concurrency: int = BROADCAST_CONCURRENCY,
):
    """Execute broadcast concurrently without blocking other bot handlers/jobs."""
    total = len(user_ids)
    sent, failed, blocked, done = 0, 0, 0, 0
    last_error = "None"
    failure_samples = []
    start_time = time.time()
    last_edit_ts = 0.0
    edit_in_flight = False
    progress_task = None
    sem = asyncio.Semaphore(max(1, int(concurrency)))
    use_bulk_db = callable(getattr(db, "bulk_record_broadcast_results", None))
    pending_db_results = []

    async def _flush_db_results(force: bool = False):
        if not use_bulk_db or not pending_db_results:
            return
        if not force and len(pending_db_results) < BROADCAST_DB_BATCH_SIZE:
            return
        batch = list(pending_db_results)
        pending_db_results.clear()
        try:
            await db.bulk_record_broadcast_results(batch)
        except Exception as exc:
            logger.warning("Bulk broadcast result save failed (%s).", type(exc).__name__)

    async def _do_progress_edit(elapsed: int, s: int, f: int, b: int, d: int):
        nonlocal edit_in_flight
        try:
            await status_msg.edit_text(
                f"{ce('broadcast')} <b>Fast Broadcast in progress...</b>\n\n"
                f"{ce('success')} <b>Sent:</b> {s}\n"
                f"{ce('fail')} <b>Failed:</b> {f}\n"
                f"{ce('poop')} <b>Blocked/Deleted:</b> {b}\n"
                f"{ce('stats')} <b>Progress:</b> {d}/{total}\n"
                f"{ce('time')} <b>Elapsed:</b> {elapsed}s",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
        finally:
            edit_in_flight = False

    def _schedule_progress():
        nonlocal last_edit_ts, edit_in_flight, progress_task
        now = time.time()
        if edit_in_flight or (now - last_edit_ts) < 2.0:
            return
        last_edit_ts = now
        edit_in_flight = True
        progress_task = asyncio.create_task(_do_progress_edit(int(now - start_time), sent, failed, blocked, done))
        _ACTIVE_BROADCAST_TASKS.add(progress_task)
        progress_task.add_done_callback(_ACTIVE_BROADCAST_TASKS.discard)

    async def _worker(uid):
        nonlocal sent, failed, blocked, done, last_error
        async with sem:
            try:
                delivery_status, delivery_error = await _deliver_broadcast_message(
                    context, msg, uid, is_forwarded, reply_markup=reply_markup, mode=mode,
                )
            except Exception as exc:
                delivery_status = "failed"
                delivery_error = f"Unexpected broadcast error: {exc}"

        if use_bulk_db:
            pending_db_results.append((uid, delivery_status.upper(), delivery_error))
            if len(pending_db_results) >= BROADCAST_DB_BATCH_SIZE:
                await _flush_db_results(force=False)
        else:
            try:
                await db.record_broadcast_result(uid, delivery_status.upper(), delivery_error)
            except Exception as exc:
                logger.warning("Could not save broadcast result for user %s (%s).", uid, type(exc).__name__)

        done += 1
        if delivery_status == "sent":
            sent += 1
        elif delivery_status == "blocked":
            blocked += 1
        else:
            failed += 1
            last_error = delivery_error or "Unknown Telegram delivery error"
            if len(failure_samples) < 5:
                failure_samples.append(f"{uid}: {last_error}")

        _schedule_progress()

    await asyncio.gather(*(_worker(uid) for uid in user_ids))
    await _flush_db_results(force=True)
    # Prevent any in-flight progress edit from overwriting the final summary.
    if progress_task is not None and not progress_task.done():
        progress_task.cancel()
        try:
            await progress_task
        except (asyncio.CancelledError, Exception):
            pass

    try:
        await db.log_admin_action(admin_id, "Broadcast", f"Sent: {sent}, Failed: {failed}, Blocked: {blocked}, Mode: {mode}")
    except Exception as exc:
        logger.warning("Could not log broadcast action (%s).", type(exc).__name__)

    elapsed_total = max(0.0, time.time() - start_time)
    rate = (sent / total * 100.0) if total else 0.0
    speed = (total / elapsed_total) if elapsed_total > 0 else float(total)
    final_text = (
        f"<blockquote>{ce('success')} <b>Broadcast Finished.</b>\n\n"
        f"{ce('success')} <b>Successfully Sent:</b> {sent} ({rate:.1f}%)\n"
        f"{ce('fail')} <b>Failed (Error):</b> {failed}\n"
        f"{ce('poop')} <b>Blocked/Deleted:</b> {blocked}\n"
        f"{ce('user')} <b>Total Target:</b> {total}\n"
        f"{ce('time')} <b>Time Taken:</b> {elapsed_total:.1f}s ({speed:.0f} users/s)</blockquote>"
    )
    if failed > 0:
        final_text += f"\n\n<b>LAST TECHNICAL ERROR:</b>\n<code>{html.escape(last_error[:200])}</code>"
        if failure_samples:
            final_text += "\n\n<b>FAILED USER SAMPLES:</b>\n<blockquote expandable><code>" + html.escape(
                "\n".join(failure_samples)
            ) + "</code></blockquote>"

    done_kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Send Another", callback_data="admin_broadcast", icon_custom_emoji_id=EMOJIS["broadcast"][1], style="primary"),
            InlineKeyboardButton("Retry Failed", callback_data="adm_bcast_failed", icon_custom_emoji_id=EMOJIS["refresh"][1], style="danger") if failed > 0 else InlineKeyboardButton("Dashboard", callback_data="admin_stats", icon_custom_emoji_id=EMOJIS["stats"][1], style="primary"),
        ],
        [InlineKeyboardButton("Back to Admin", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
    ])
    try:
        await status_msg.edit_text(final_text, reply_markup=done_kb, parse_mode=ParseMode.HTML)
    except Exception as exc:
        logger.warning("Could not edit final broadcast status (%s).", type(exc).__name__)


@staff_required
async def receive_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg:
        return ConversationHandler.END

    user_data_dict = getattr(context, "user_data", None) or {}
    audience = user_data_dict.get("broadcast_audience", "all")
    mode = user_data_dict.get("broadcast_mode", "copy")
    if audience == "buyers" and hasattr(db, "get_buyer_user_ids"):
        user_ids = await db.get_buyer_user_ids()
    elif audience == "failed" and hasattr(db, "get_failed_broadcast_user_ids"):
        user_ids = await db.get_failed_broadcast_user_ids()
    else:
        user_ids = await db.get_all_user_ids()
    if isinstance(user_data_dict, dict):
        user_data_dict.pop("broadcast_audience", None)
        user_data_dict.pop("broadcast_mode", None)
    total = len(user_ids)
    if total == 0:
        await msg.reply_text(f"{ce('fail')} No users to broadcast to.", parse_mode=ParseMode.HTML)
        return ConversationHandler.END

    # Ultra-safe forward detection
    is_forwarded = False
    try:
        if getattr(msg, 'forward_origin', None) or getattr(msg, 'forward_from', None) or \
           getattr(msg, 'forward_from_chat', None) or getattr(msg, 'forward_date', None):
            is_forwarded = True
    except Exception:
        is_forwarded = False

    status_msg = await msg.reply_text(
        f"{ce('broadcast')} <b>Fast Broadcast launched for {total} users...</b>\n"
        f"<i>Running {BROADCAST_CONCURRENCY}x parallel in background — other bot tasks keep running normally.</i>",
        parse_mode=ParseMode.HTML,
    )
    bcast_kb = _broadcast_action_kb()
    admin_id = update.effective_user.id

    coro = _run_broadcast_job(
        context,
        msg,
        status_msg,
        admin_id,
        user_ids,
        is_forwarded=is_forwarded,
        mode=mode,
        reply_markup=bcast_kb,
    )
    app = getattr(context, "application", None)
    if app is not None and getattr(app, "running", False):
        task = asyncio.create_task(coro)
        _ACTIVE_BROADCAST_TASKS.add(task)
        task.add_done_callback(_ACTIVE_BROADCAST_TASKS.discard)
    else:
        await coro
    return ConversationHandler.END


def payment_session_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Use FamPay", callback_data="adm_gateway_fam", icon_custom_emoji_id=EMOJIS["pay"][1], style="primary"),
         InlineKeyboardButton("Use Razorpay", callback_data="adm_gateway_razorpay", icon_custom_emoji_id=EMOJIS["card"][1], style="primary")],
        [InlineKeyboardButton("Connect / Change Razorpay API Keys", callback_data="adm_payment_razorpay", icon_custom_emoji_id=EMOJIS["key"][1], style="primary")],
        [InlineKeyboardButton("Set UPI ID", callback_data="adm_set_upi", icon_custom_emoji_id=EMOJIS["pencil"][1], style="primary"),
         InlineKeyboardButton("Payee Name", callback_data="adm_payment_payee", icon_custom_emoji_id=EMOJIS["user"][1], style="primary")],
        [InlineKeyboardButton("Connect / Change Gmail", callback_data="adm_payment_gmail", icon_custom_emoji_id=EMOJIS["link"][1], style="success")],
        [InlineKeyboardButton("Mailbox", callback_data="adm_payment_mailbox", icon_custom_emoji_id=EMOJIS["memo"][1]),
         InlineKeyboardButton("Test Connection / Refresh", callback_data="admin_svc_session", icon_custom_emoji_id=EMOJIS["refresh"][1], style="primary")],
        [InlineKeyboardButton("Back", callback_data="admin_main", icon_custom_emoji_id=EMOJIS["back"][1], style="danger")],
    ])


async def _payment_reply(update, context, text, keyboard=None):
    keyboard = keyboard if keyboard is not None else payment_session_kb()
    if update.callback_query:
        await safe_edit_text(update, context, text, keyboard)
    else:
        await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)


async def _check_payment_gmail(settings):
    if not _PM_AVAILABLE:
        return False, "Payment SDK is unavailable. Check the installation."
    if settings["credentials_error"]:
        return False, settings["credentials_error"]
    if not settings["imap_username"] or not settings["imap_app_password"]:
        return False, "Use Connect / Change Gmail to save your Gmail address and App Password."
    try:
        await asyncio.to_thread(_payment_gmail_service(settings).check_connection)
        return True, ""
    except GmailError as exc:
        return False, str(exc)
    except Exception as exc:
        logger.warning("Gmail connection check failed (%s).", type(exc).__name__)
        return False, "Gmail connection failed. Check the account, App Password and Mailbox, then retry."


def _ping_payment_database():
    """Check the bot's actual database connection without SDK side effects."""
    with mongo_timeout(5):
        db.db.command("ping")


def _check_payment_storage(pm):
    """Payment collections/indexes can fail while MongoDB stays connected."""
    with mongo_timeout(5):
        pm._repository.check_storage()


@payment_admin_required
async def show_payment_session(update, context, notice=""):
    if update.callback_query:
        await update.callback_query.answer("Checking payment configuration…")
    try:
        settings = await _payment_settings()
        pm = await _get_pm(settings=settings) if settings["payment_gateway"] == "fam" else None
        sdk_error = _pm_last_error
        if settings["payment_gateway"] == "fam":
            gmail_ok, gmail_error = await _check_payment_gmail(settings)
        else:
            gmail_ok, gmail_error = False, ""
        try:
            await asyncio.to_thread(_ping_payment_database)
            database_ok = True
        except Exception as exc:
            logger.warning("Bot MongoDB connection check failed (%s).", type(exc).__name__)
            database_ok = False
        storage_ok = None
        if pm is not None and database_ok:
            try:
                await asyncio.to_thread(_check_payment_storage, pm)
                storage_ok = True
            except Exception as exc:
                logger.warning("Payment storage check failed (%s).", type(exc).__name__)
                storage_ok = False
    except Exception as exc:
        logger.warning("Payment settings could not be loaded (%s).", type(exc).__name__)
        await _payment_reply(update, context, "Payment settings could not be loaded. Please retry in a moment.")
        return ConversationHandler.END

    def status(ok, yes, no):
        return f"{ce('success') if ok else ce('fail')} {yes if ok else no}"

    razorpay_saved = bool(
        settings["razorpay_key_id"]
        and settings["razorpay_key_secret"]
        and not settings["razorpay_credentials_error"]
    )
    text = (
        f"<blockquote><b>{ce('session')} PAYMENT GATEWAYS</b></blockquote>\n\n"
        f"<b>Active gateway:</b> <code>{'FamPay' if settings['payment_gateway'] == 'fam' else 'Razorpay'}</code>\n"
        f"<b>FamPay SDK:</b> {status(pm is not None, 'INITIALIZED', 'NOT INITIALIZED') if settings['payment_gateway'] == 'fam' else 'INACTIVE'}\n"
        f"<b>Razorpay QR:</b> {status(razorpay_saved, 'ACTIVE' if settings['payment_gateway'] == 'razorpay' else 'SAVED', 'NOT CONFIGURED')}\n"
        f"<b>UPI ID:</b> <code>{html.escape(settings['upi_id'] or 'Not set')}</code>\n"
        f"<b>Payee:</b> {html.escape(settings['payee_name'])}\n"
        f"<b>Gmail IMAP:</b> {status(gmail_ok, 'CONNECTED', 'DISCONNECTED') if settings['payment_gateway'] == 'fam' else 'INACTIVE'}\n"
        f"└ User: <code>{html.escape(settings['imap_username'] or 'Not set')}</code>\n"
        f"<b>App Password:</b> {'Saved' if settings['imap_app_password'] else 'Not set / reconnect required'}\n"
        f"<b>Mailbox:</b> {html.escape(settings['imap_mailbox'])}\n"
        f"<b>MongoDB:</b> {status(database_ok, 'CONNECTED', 'DISCONNECTED')}\n"
        f"<b>Payment storage:</b> {status(storage_ok, 'READY', 'CHECK FAILED') if storage_ok is not None else 'NOT CHECKED'}\n\n"
    )
    if notice:
        text += html.escape(notice) + "\n\n"
    if settings["payment_gateway"] == "fam" and not settings["upi_id"]:
        text += "Set your receiving UPI ID below.\n"
    if settings["payment_gateway"] == "fam" and gmail_error:
        text += html.escape(gmail_error) + "\n"
    if pm is None and sdk_error and settings["upi_id"] and gmail_ok:
        text += html.escape(sdk_error) + "\n"
    if not database_ok:
        text += "Bot database connection check failed. Check MongoDB connectivity.\n"
    if storage_ok is False:
        text += "Payment storage check failed. Check orders/verification_logs indexes and database permissions.\n"
    if settings["razorpay_credentials_error"]:
        text += html.escape(settings["razorpay_credentials_error"]) + "\n"
    if settings["payment_gateway"] == "fam" and pm is not None and gmail_ok and database_ok and storage_ok:
        text += "Ready for payment verification. FamPay is active; Razorpay will not be used for new payments.\n"
    elif settings["payment_gateway"] == "razorpay" and razorpay_saved:
        text += "Razorpay is active and ready. FamPay will not be used for new payments.\n"
    text += "\nConfigure payment details using the buttons below. Changes apply without restarting the bot."
    await _payment_reply(update, context, text)
    return ConversationHandler.END


@payment_admin_required
async def prompt_payment_gmail(update, context):
    context.user_data.pop("payment_setup_email", None)
    await update.callback_query.answer()
    await _payment_reply(update, context,
        "<b>Connect Gmail — Step 1/2</b>\n\nSend the Gmail address that receives your FamPay/FamApp credit emails.",
        cancel_kb())
    return WAIT_FOR_PAYMENT_EMAIL


@payment_admin_required
async def prompt_razorpay_key_id(update, context):
    context.user_data.pop("razorpay_setup_key_id", None)
    await update.callback_query.answer()
    await _payment_reply(
        update,
        context,
        "Send the Razorpay Key ID (starts with <code>rzp_test_</code> or <code>rzp_live_</code>).",
        cancel_kb(),
    )
    return WAIT_FOR_RAZORPAY_KEY_ID


@payment_admin_required
async def receive_razorpay_key_id(update, context):
    key_id = update.message.text.strip()
    try:
        await update.message.delete()
    except TelegramError:
        pass
    if not re.fullmatch(r"rzp_(?:test|live)_[A-Za-z0-9]+", key_id):
        await _payment_reply(update, context, "That Key ID format is invalid. Send the Razorpay Key ID again.", cancel_kb())
        return WAIT_FOR_RAZORPAY_KEY_ID
    context.user_data["razorpay_setup_key_id"] = key_id
    await _payment_reply(
        update,
        context,
        "Now send the matching Razorpay Key Secret. The message will be deleted and the secret stored encrypted.",
        cancel_kb(),
    )
    return WAIT_FOR_RAZORPAY_KEY_SECRET


@payment_admin_required
async def receive_razorpay_key_secret(update, context):
    key_secret = update.message.text.strip()
    try:
        await update.message.delete()
    except TelegramError:
        pass
    key_id = context.user_data.get("razorpay_setup_key_id")
    if not key_id:
        await _payment_reply(update, context, "Setup was interrupted. Start Connect / Change Razorpay API Keys again.")
        return ConversationHandler.END
    if not re.fullmatch(r"[A-Za-z0-9]{8,128}", key_secret):
        await _payment_reply(update, context, "That Key Secret format is invalid. Send the matching secret again.", cancel_kb())
        return WAIT_FOR_RAZORPAY_KEY_SECRET

    try:
        await asyncio.to_thread(
            razorpay_checkout.validate_credentials, key_id, key_secret
        )
    except razorpay_checkout.PaymentAuthenticationError:
        await _payment_reply(
            update,
            context,
            "Razorpay rejected these credentials. The previously saved credentials are unchanged.",
            cancel_kb(),
        )
        return WAIT_FOR_RAZORPAY_KEY_SECRET
    except razorpay_checkout.PaymentConfigurationError:
        await _payment_reply(update, context, "Both Razorpay API keys are required.", cancel_kb())
        return WAIT_FOR_RAZORPAY_KEY_SECRET
    except razorpay_checkout.PaymentProviderError:
        await _payment_reply(
            update,
            context,
            "Could not validate Razorpay QR API access. Check network access and QR Code API permissions; existing credentials are unchanged.",
            cancel_kb(),
        )
        return WAIT_FOR_RAZORPAY_KEY_SECRET

    try:
        await db.set_setting("razorpay_credentials", {
            "key_id": key_id,
            "key_secret_enc": _payment_cipher().encrypt(key_secret.encode()).decode(),
        })
    except Exception as exc:
        logger.warning("Saving Razorpay credentials failed (%s).", type(exc).__name__)
        await _payment_reply(update, context, "Razorpay credentials could not be saved. Please try again.", cancel_kb())
        return WAIT_FOR_RAZORPAY_KEY_SECRET

    context.user_data.pop("razorpay_setup_key_id", None)
    await db.log_admin_action(
        update.effective_user.id,
        "Updated Razorpay credentials",
        "Credentials validated and saved encrypted",
    )
    return await show_payment_session(update, context, "Razorpay credentials validated and saved encrypted.")


@payment_admin_required
async def receive_payment_email(update, context):
    email = update.message.text.strip().lower()
    if len(email) > 254 or not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", email):
        await _payment_reply(update, context, "Send a valid email address, for example name@gmail.com.", cancel_kb())
        return WAIT_FOR_PAYMENT_EMAIL
    context.user_data["payment_setup_email"] = email
    await _payment_reply(update, context,
        "<b>Connect Gmail — Step 2/2</b>\n\nSend the 16-letter Google App Password (spaces are OK). "
        "Use an App Password, not your normal Gmail password.\n"
        "Create one at https://myaccount.google.com/apppasswords with 2-Step Verification enabled.\n\n"
        "The bot will test the login, delete your password message when possible, and save it encrypted.",
        cancel_kb())
    return WAIT_FOR_PAYMENT_PASSWORD


@payment_admin_required
async def receive_payment_password(update, context):
    password = re.sub(r"\s+", "", update.message.text)
    try:
        await update.message.delete()
    except TelegramError:
        pass
    email = context.user_data.get("payment_setup_email")
    if not email:
        await _payment_reply(update, context, "Setup was interrupted. Tap Connect / Change Gmail to start again.")
        return ConversationHandler.END
    if not re.fullmatch(r"[A-Za-z]{16}", password):
        await _payment_reply(update, context, "Enter the 16-letter Google App Password. Spaces are allowed.", cancel_kb())
        return WAIT_FOR_PAYMENT_PASSWORD
    try:
        settings = await _payment_settings()
        settings.update(imap_username=email, imap_app_password=password, credentials_error="")
        ok, error = await _check_payment_gmail(settings)
        if not ok:
            await _payment_reply(update, context,
                "<b>Gmail connection failed.</b>\n" + html.escape(error) +
                "\n\nSend another App Password or cancel. Your previous account is unchanged.", cancel_kb())
            return WAIT_FOR_PAYMENT_PASSWORD
        # One settings document makes the username/password change atomic.
        await db.set_setting("payment_gmail", {
            "username": email,
            "password_enc": _payment_cipher().encrypt(password.encode()).decode(),
        })
    except Exception as exc:
        logger.warning("Saving Gmail setup failed (%s).", type(exc).__name__)
        await _payment_reply(update, context, "Gmail settings could not be saved. Please send the App Password again or cancel.", cancel_kb())
        return WAIT_FOR_PAYMENT_PASSWORD
    context.user_data.pop("payment_setup_email", None)
    await db.log_admin_action(update.effective_user.id, "Updated Gmail payment account", "Credentials validated and saved")
    return await show_payment_session(update, context, "Gmail connected and saved. Settings will survive a restart.")


@payment_admin_required
async def prompt_payment_payee(update, context):
    await update.callback_query.answer()
    await _payment_reply(update, context, "Send the payee/store name to display on payment QRs.", cancel_kb())
    return WAIT_FOR_PAYMENT_PAYEE


@payment_admin_required
async def receive_payment_payee(update, context):
    name = update.message.text.strip()
    if not name or len(name) > 60 or not name.isprintable():
        await _payment_reply(update, context, "Use a payee name between 1 and 60 characters on one line.", cancel_kb())
        return WAIT_FOR_PAYMENT_PAYEE
    try:
        await db.set_setting("global_brand_name", name)
    except Exception:
        await _payment_reply(update, context, "Payee name could not be saved. Please try again.", cancel_kb())
        return WAIT_FOR_PAYMENT_PAYEE
    return await show_payment_session(update, context, "Payee name saved.")


@payment_admin_required
async def prompt_payment_mailbox(update, context):
    await update.callback_query.answer()
    await _payment_reply(update, context,
        "Send the mailbox containing payment alerts. Usually <code>INBOX</code>; "
        "for archived Gmail messages use <code>[Gmail]/All Mail</code>.", cancel_kb())
    return WAIT_FOR_PAYMENT_MAILBOX


@payment_admin_required
async def receive_payment_mailbox(update, context):
    mailbox = update.message.text.strip()
    if not mailbox or len(mailbox) > 100 or not mailbox.isprintable():
        await _payment_reply(update, context, "Send a mailbox name between 1 and 100 characters on one line.", cancel_kb())
        return WAIT_FOR_PAYMENT_MAILBOX
    try:
        settings = await _payment_settings()
        settings["imap_mailbox"] = mailbox
        if settings["imap_username"] and settings["imap_app_password"]:
            ok, error = await _check_payment_gmail(settings)
            if not ok:
                await _payment_reply(update, context, html.escape(error), cancel_kb())
                return WAIT_FOR_PAYMENT_MAILBOX
        await db.set_setting("payment_imap_mailbox", mailbox)
    except Exception:
        await _payment_reply(update, context, "Mailbox could not be saved. Please try again.", cancel_kb())
        return WAIT_FOR_PAYMENT_MAILBOX
    return await show_payment_session(update, context, "Mailbox saved.")


@payment_admin_required
async def cancel_payment_setup(update, context):
    context.user_data.pop("payment_setup_email", None)
    context.user_data.pop("razorpay_setup_key_id", None)
    return await show_payment_session(update, context, "Setup cancelled.")


@payment_admin_required
async def prompt_set_upi(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        "<blockquote><b>Send the new UPI ID in chat:</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_SETTING_UPI


@payment_admin_required
async def receive_set_upi(update: Update, context: ContextTypes.DEFAULT_TYPE):
    upi = update.message.text.strip()
    if len(upi) > 100 or not re.fullmatch(r"[A-Za-z0-9._-]+@[A-Za-z0-9.-]+", upi):
        await _payment_reply(update, context, "Send a valid UPI ID, for example yourname@fam.", cancel_kb())
        return WAIT_FOR_SETTING_UPI
    try:
        await db.set_setting("upi_id", upi)
    except Exception:
        await _payment_reply(update, context, "UPI ID could not be saved. Please try again.", cancel_kb())
        return WAIT_FOR_SETTING_UPI
    await db.log_admin_action(update.effective_user.id, "Changed UPI", "Setting Updated")
    return await show_payment_session(update, context, "UPI ID saved.")


@user_access_required
async def prompt_set_qr(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        "<blockquote><b>Please send the QR code as a PHOTO (not a link).</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_SETTING_QR


async def receive_set_qr(update: Update, context: ContextTypes.DEFAULT_TYPE):
    photo = update.message.photo[-1]
    file_id = photo.file_id
    await db.set_setting("qr_image", file_id)
    await db.log_admin_action(update.effective_user.id, "Changed QR Image", "Setting Updated")
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>QR Image Updated!</b></blockquote>",
        reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


@user_access_required
async def prompt_set_sup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        "<blockquote><b>Send the new Support Username (e.g. @YourAdmin):</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_SETTING_SUP


async def receive_set_sup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await db.set_setting("support_user", update.message.text.strip())
    await db.log_admin_action(update.effective_user.id, "Changed Support User", "Setting Updated")
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>Support Username Updated!</b></blockquote>",
        reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


@user_access_required
async def prompt_set_msg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        "<blockquote><b>Send new Unauthorized Action Alert (Insult Message):</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_SETTING_MSG


async def receive_set_msg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await db.set_setting("unauth_msg", update.message.text.strip())
    await db.log_admin_action(update.effective_user.id, "Changed Insult Msg", "Setting Updated")
    await update.message.reply_text(
        f"<blockquote>{ce('success')} <b>Insult Message Updated!</b></blockquote>",
        reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


@user_access_required
async def prompt_manual_bal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        "<blockquote><b>Send the Telegram User ID to add funds to:</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_MANUAL_BAL_USER


@user_access_required
async def prompt_reseller_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        f"<blockquote><b>{ce('shield')} ADD/EDIT RESELLER</b></blockquote>\n\n"
        f"Please send the <b>User ID</b> or <b>@Username</b> of the user you want to make a reseller.",
        cancel_kb()
    )
    return WAIT_FOR_RESELLER_USER


async def receive_manual_bal_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        uid = int(update.message.text.strip())
        if not await db.get_user(uid):
            await update.message.reply_text("User not found in DB.", reply_markup=await admin_menu_kb(update.effective_user.id))
            return ConversationHandler.END
        context.user_data["man_bal_uid"] = uid
        await update.message.reply_text(
            "<blockquote><b>Send amount in INR to add (e.g. 500):</b></blockquote>",
            reply_markup=cancel_kb(), parse_mode=ParseMode.HTML,
        )
        return WAIT_FOR_MANUAL_BAL_AMT
    except Exception:
        await update.message.reply_text("Invalid ID.", reply_markup=await admin_menu_kb(update.effective_user.id))
        return ConversationHandler.END


async def receive_manual_bal_amt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        amt = float(update.message.text.strip())
        paise = int(amt * 100)
        uid = context.user_data["man_bal_uid"]
        await db.update_balance(uid, paise)
        await db.log_admin_action(update.effective_user.id, "Manual Balance Add", f"UID: {uid}, Amt: {amt}")
        await update.message.reply_text(
            f"<blockquote>{ce('success')} <b>Added ₹{amt} to User {uid}.</b></blockquote>",
            reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
        )
        try:
            await context.bot.send_message(
                uid,
                f"<blockquote>{ce('success')} <b>FUNDS ADDED!</b></blockquote>\n\n"
                f"₹{amt:.2f} was added to your wallet by admin.",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
    except Exception:
        await update.message.reply_text("Invalid amount.", reply_markup=await admin_menu_kb(update.effective_user.id))
    return ConversationHandler.END


@user_access_required
async def prompt_ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        "<blockquote><b>Send the Telegram User ID to BAN:</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_BAN_USER


async def receive_ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        uid = int(update.message.text)
        await db.ban_user(uid, 1)
        await db.log_admin_action(update.effective_user.id, "Banned User", f"UID: {uid}")
        await update.message.reply_text(
            f"<blockquote>{ce('success')} <b>User <code>{uid}</code> is now BANNED.</b></blockquote>",
            reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
        )
    except Exception:
        await update.message.reply_text("Invalid ID.", reply_markup=await admin_menu_kb(update.effective_user.id))
    return ConversationHandler.END


@user_access_required
async def prompt_unban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await safe_edit_text(
        update, context,
        "<blockquote><b>Send the Telegram User ID to UNBAN:</b></blockquote>",
        cancel_kb(),
    )
    return WAIT_FOR_UNBAN_USER


async def receive_unban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        uid = int(update.message.text)
        await db.ban_user(uid, 0)
        await db.log_admin_action(update.effective_user.id, "Unbanned User", f"UID: {uid}")
        await update.message.reply_text(
            f"<blockquote>{ce('success')} <b>User <code>{uid}</code> is now UNBANNED.</b></blockquote>",
            reply_markup=await admin_menu_kb(update.effective_user.id), parse_mode=ParseMode.HTML,
        )
    except Exception:
        await update.message.reply_text("Invalid ID.", reply_markup=await admin_menu_kb(update.effective_user.id))
    return ConversationHandler.END


async def handle_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Answer inline referral share queries with a rich card + Open Store button."""
    inline_query = update.inline_query
    if not inline_query:
        return
    raw_query = (inline_query.query or "").strip()
    user_id = inline_query.from_user.id
    if raw_query.startswith("ref_") and raw_query[4:].isdigit():
        ref_id = raw_query[4:]
    else:
        ref_id = str(user_id)

    bot_username = await _get_bot_username(context.bot)
    ref_link = f"https://t.me/{bot_username}?start=ref_{ref_id}"
    card_text = (
        f"{ce('cart')} <b>—— HACK STORE ——</b> {ce('cart')}\n\n"
        f"<blockquote>"
        f"{ce('fire')} <b>Premium Panels &amp; Instant Keys</b>\n"
        f"{ce('rocket')} Instant Delivery 24/7\n"
        f"{ce('shield')} 100% Secure Payment\n"
        f"{ce('contact')} Professional Support"
        f"</blockquote>\n"
        f"{get_line(10)}\n"
        f"{ce('down')} <b>Tap the button below to open the store!</b>"
    )
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "Open Store",
            url=ref_link,
            icon_custom_emoji_id=EMOJIS["cart"][1],
            style="success",
        )
    ]])
    results = [
        InlineQueryResultArticle(
            id=f"ref_card_{ref_id}",
            title="Share Hack Store Invite Card",
            description="Sends a clean invite message with an Open Store button!",
            input_message_content=InputTextMessageContent(
                message_text=card_text,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            ),
            reply_markup=markup,
        )
    ]
    await inline_query.answer(results, cache_time=60, is_personal=True)


# ==============================================================================
# 11. MAIN APPLICATION BUILDER & EXECUTION
# ==============================================================================
def main(polling_lease=None):
    # Dedicated tuned HTTP pools + concurrent updates so broadcasts & slow
    # media calls NEVER block normal button taps, /start, or payments.
    builder = (
        Application.builder()
        .concurrent_updates(16)
        .post_init(post_init)
    )
    if polling_lease is None:
        main_request = HTTPXRequest(
            connection_pool_size=24,
            read_timeout=12.0,
            write_timeout=12.0,
            connect_timeout=8.0,
            pool_timeout=8.0,
        )
        poll_request = HTTPXRequest(
            connection_pool_size=4,
            read_timeout=30.0,
            write_timeout=15.0,
            connect_timeout=10.0,
            pool_timeout=10.0,
        )
        builder = builder.token(BOT_TOKEN).request(main_request).get_updates_request(poll_request)
    else:
        # SinglePollerBot installs the same tuned HTTPXRequest pools in __init__.
        builder = builder.bot(SinglePollerBot(BOT_TOKEN, polling_lease))
    app = builder.build()
    polling_failure = {"error": None}

    def mark_polling_conflict(error):
        """Stop this process when another instance owns Telegram polling."""
        if not isinstance(error, (Conflict, PollingLeaseLost)):
            return
        polling_failure["error"] = error
        RUNTIME_STATE["polling"] = "retrying"
        logger.warning("%s: stopping this poller before retrying.", type(error).__name__)
        # stop_running() lets run_polling finish its normal shutdown before
        # the outer retry loop builds a new application.
        app.stop_running()

    async def application_error_handler(update, context):
        """Handle polling errors forwarded by Application.run_polling."""
        error = context.error
        if isinstance(error, (Conflict, PollingLeaseLost)):
            mark_polling_conflict(error)
            return
        if isinstance(error, Forbidden):
            logger.debug("Ignored Forbidden Telegram update: %s", error)
            return
        if isinstance(error, BadRequest):
            low = str(error).lower()
            if "query is too old" in low or "message is not modified" in low or "chat not found" in low:
                logger.debug("Ignored benign BadRequest: %s", error)
                return
        logger.error("Unhandled Telegram application error: %s", error)

    # PTB forwards polling errors to application error handlers. The
    # error_callback parameter belongs to Updater.start_polling, not here.
    app.add_error_handler(application_error_handler)

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(InlineQueryHandler(handle_inline_query))
    # ── Admin conversation handler ─────────────────────────────────────────────
    admin_conv = ConversationHandler(
        entry_points=[
            # Payment service login
            # Broadcast & Settings
            CallbackQueryHandler(prompt_broadcast, pattern="^(admin_broadcast|adm_bcast_all|adm_bcast_buyers|adm_bcast_failed|adm_bcast_mode_copy|adm_bcast_mode_fwd)$"),
            CallbackQueryHandler(prompt_add_staff, pattern="^adm_add_staff$"),
            CallbackQueryHandler(prompt_rem_staff, pattern="^adm_rem_staff$"),
            CallbackQueryHandler(prompt_set_upi, pattern="^adm_set_upi$"),
            CallbackQueryHandler(prompt_payment_gmail, pattern="^adm_payment_gmail$"),
            CallbackQueryHandler(prompt_razorpay_key_id, pattern="^adm_payment_razorpay$"),
            CallbackQueryHandler(prompt_payment_payee, pattern="^adm_payment_payee$"),
            CallbackQueryHandler(prompt_payment_mailbox, pattern="^adm_payment_mailbox$"),
            CallbackQueryHandler(prompt_set_qr, pattern="^adm_set_qr$"),
            CallbackQueryHandler(prompt_start_media, pattern="^adm_set_start_media$"),
            CallbackQueryHandler(prompt_setup_video, pattern="^adm_set_setup_video$"),
            CallbackQueryHandler(prompt_setup_caption, pattern="^adm_set_setup_caption$"),
            CallbackQueryHandler(prompt_panel_api_key, pattern="^adm_set_panel_api_key$"),
            CallbackQueryHandler(prompt_panel_api_base, pattern="^adm_set_panel_api_base$"),
            CallbackQueryHandler(prompt_enter_plan_api_id, pattern="^adm_enter_api_"),
            CallbackQueryHandler(prompt_set_sup, pattern="^adm_set_sup$"),
            CallbackQueryHandler(prompt_set_msg, pattern="^adm_set_msg$"),
            CallbackQueryHandler(prompt_set_dl_link, pattern="^adm_set_dl_link$"),
            # Users
            CallbackQueryHandler(prompt_ban, pattern="^adm_ban_usr$"),
            CallbackQueryHandler(prompt_unban, pattern="^adm_unban_usr$"),
            CallbackQueryHandler(prompt_manual_bal, pattern="^adm_add_bal$"),
            # Resellers
            CallbackQueryHandler(prompt_reseller_add, pattern="^adm_reseller_add$"),
            # Products
            CallbackQueryHandler(prompt_add_prod, pattern="^adm_add_prod$"),
            CallbackQueryHandler(prompt_add_plan, pattern="^adm_add_plan_"),
            CallbackQueryHandler(prompt_add_keys, pattern="^adm_kplan_"),
            CallbackQueryHandler(prompt_edit_desc, pattern="^adm_edit_desc_"),
            CallbackQueryHandler(prompt_edit_prod_media, pattern="^adm_edit_media_"),
            CallbackQueryHandler(prompt_edit_prod_emoji, pattern="^adm_edit_emoji_"),
            CallbackQueryHandler(prompt_edit_prod_demo, pattern="^adm_edit_demo_"),
            CallbackQueryHandler(prompt_edit_prod_apk, pattern="^adm_edit_apk_"),
            # Tickets
            CallbackQueryHandler(prompt_ticket_reply, pattern="^adm_tkt_"),
            # Promos
            CallbackQueryHandler(prompt_create_promo, pattern="^adm_create_promo$"),
            # Content
            CallbackQueryHandler(prompt_edit_faq, pattern="^adm_edit_faq$"),
            CallbackQueryHandler(prompt_edit_tos, pattern="^adm_edit_tos$"),
            CallbackQueryHandler(prompt_edit_howto_text, pattern="^adm_edit_howto_text$"),
            CallbackQueryHandler(prompt_edit_howto_vid, pattern="^adm_edit_howto_vid$"),
        ],
        states={
            WAIT_FOR_BROADCAST:       [
                CallbackQueryHandler(prompt_broadcast, pattern="^(adm_bcast_all|adm_bcast_buyers|adm_bcast_failed|adm_bcast_mode_copy|adm_bcast_mode_fwd)$"),
                MessageHandler(~filters.COMMAND, receive_broadcast),
            ],
            WAIT_FOR_SETTING_UPI:     [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_set_upi)],
            WAIT_FOR_PAYMENT_EMAIL: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_payment_email)],
            WAIT_FOR_PAYMENT_PASSWORD: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_payment_password)],
            WAIT_FOR_RAZORPAY_KEY_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_razorpay_key_id)],
            WAIT_FOR_RAZORPAY_KEY_SECRET: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_razorpay_key_secret)],
            WAIT_FOR_PAYMENT_PAYEE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_payment_payee)],
            WAIT_FOR_PAYMENT_MAILBOX: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_payment_mailbox)],
            WAIT_FOR_SETTING_QR:      [MessageHandler(filters.PHOTO, receive_set_qr)],
            WAIT_FOR_SETTING_SUP:     [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_set_sup)],
            WAIT_FOR_SETTING_MSG:     [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_set_msg)],
            WAIT_FOR_PROD_LINK:       [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_set_dl_link)],
            WAIT_FOR_ADD_STAFF:       [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_add_staff)],
            WAIT_FOR_REM_STAFF:       [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_rem_staff)],
            WAIT_FOR_BAN_USER:        [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_ban)],
            WAIT_FOR_UNBAN_USER:      [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_unban)],
            WAIT_FOR_MANUAL_BAL_USER: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_manual_bal_user)],
            WAIT_FOR_MANUAL_BAL_AMT:  [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_manual_bal_amt)],
            WAIT_FOR_NEW_PROD_NAME:   [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_prod_name)],
            WAIT_FOR_PROD_CAT:        [CallbackQueryHandler(receive_prod_cat, pattern="^p_cat_")],
            WAIT_FOR_NEW_PROD_DESC:   [CallbackQueryHandler(receive_prod_desc, pattern="^desc_")],
            WAIT_FOR_CUSTOM_DESC:     [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_custom_desc)],
            WAIT_FOR_PROD_MEDIA:      [
                CallbackQueryHandler(skip_prod_media, pattern="^p_media_skip$"),
                MessageHandler((filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.Document.ALL | filters.TEXT) & ~filters.COMMAND, receive_prod_media),
            ],
            WAIT_FOR_START_MEDIA:     [
                MessageHandler((filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.Document.ALL | filters.TEXT) & ~filters.COMMAND, receive_start_media),
            ],
            WAIT_FOR_PROD_EMOJI:      [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_prod_emoji)],
            WAIT_FOR_PROD_DEMO:       [
                MessageHandler((filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.Document.ALL | filters.TEXT) & ~filters.COMMAND, receive_prod_demo),
            ],
            WAIT_FOR_PROD_APK:        [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_prod_apk)],
            WAIT_FOR_SETUP_VIDEO:     [
                MessageHandler((filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.Document.ALL | filters.TEXT) & ~filters.COMMAND, receive_setup_video),
            ],
            WAIT_FOR_SETUP_CAPTION:   [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_setup_caption)],
            WAIT_FOR_PANEL_API_KEY:   [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_panel_api_key)],
            WAIT_FOR_PANEL_API_BASE:  [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_panel_api_base)],
            WAIT_FOR_PLAN_API_ID:     [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_plan_api_id)],
            WAIT_FOR_EDIT_PROD_DESC:  [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_edit_prod_desc),
                CallbackQueryHandler(receive_edit_prod_desc, pattern="^edit_"),
            ],
            WAIT_FOR_PLAN_DUR:        [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_plan_dur)],
            WAIT_FOR_PLAN_PRICE:      [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_plan_price)],
            WAIT_FOR_ADD_KEYS:        [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_add_keys)],
            WAIT_FOR_ADMIN_TICKET_REPLY: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_ticket_reply)],
            WAIT_FOR_PROMO_CODE:      [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_promo_code)],
            WAIT_FOR_PROMO_REWARD:    [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_promo_reward)],
            WAIT_FOR_PROMO_USES:      [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_promo_uses)],
            WAIT_FOR_FAQ:             [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_edit_faq)],
            WAIT_FOR_TOS:             [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_edit_tos)],
            WAIT_FOR_HOW_TO_TEXT:     [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_howto_text)],
            WAIT_FOR_HOW_TO_VIDEO:    [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_howto_vid)],
            # Reseller
            WAIT_FOR_RESELLER_USER:     [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_reseller_user)],
            WAIT_FOR_RESELLER_DAYS:     [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_reseller_days)],
            WAIT_FOR_RESELLER_DISCOUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_reseller_discount)],

        },
        fallbacks=[
            CommandHandler("cancel", cancel_payment_setup),
            CallbackQueryHandler(cancel_conv_callback, pattern="^cancel_conv$"),
            CallbackQueryHandler(admin_nav_fallback, pattern="^(admin_|adm_)"),
        ],
        per_message=False,
        allow_reentry=True,
    )
    app.add_handler(admin_conv)

    # ── User conversation handler ──────────────────────────────────────────────
    user_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(prompt_ticket, pattern="^user_ticket$"),
            CallbackQueryHandler(prompt_user_promo, pattern="^user_promo$"),
            CallbackQueryHandler(prompt_add_funds, pattern="^user_add_funds$"),
        ],
        states={
            WAIT_FOR_TICKET:    [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_ticket)],
            WAIT_FOR_USER_PROMO: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_user_promo)],
            WAIT_FOR_ADD_FUND_AMT: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_add_fund_amt)],
        },
        fallbacks=[CallbackQueryHandler(cancel_conv_callback, pattern="^cancel_conv$")],
        per_message=False,
        allow_reentry=True,
    )
    app.add_handler(user_conv)

    # ── Callback routers ──────────────────────────────────────────────────────
    async def _handle_ignore_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.callback_query:
            try:
                await update.callback_query.answer("Currently unavailable / out of stock.", show_alert=False)
            except Exception:
                pass

    app.add_handler(CallbackQueryHandler(_handle_ignore_cb, pattern="^ignore$"))
    app.add_handler(CallbackQueryHandler(
        handle_user_callbacks,
        pattern="^(user_|buy_|prod_demo_|gen_qr_|verify_pay_|confirm_buy_|add_f_|kp_|pay_bal_)",
    ))

    app.add_handler(CallbackQueryHandler(
        handle_admin_callbacks,
        pattern="^(admin_|adm_)",
    ))

    logger.info("🔥 Bot is starting (MongoDB + in-process FamPay verification) 🔥")
    polling_kwargs = {
        "allowed_updates": Update.ALL_TYPES,
        "drop_pending_updates": False,
        "bootstrap_retries": 6,
        "timeout": 10,
        # run_bot owns the loop and shuts it down after PTB cleans up. PTB's
        # default close_loop=True leaves a closed loop installed on retries.
        "close_loop": False,
    }
    app.run_polling(**polling_kwargs)
    if polling_failure["error"] is not None:
        raise polling_failure["error"]

def run_bot(max_poll_retries: int = 6):
    """Serve health checks while waiting for exclusive polling ownership."""
    stop_event = threading.Event()
    retry_delay = 15
    failures = 0
    RUNTIME_STATE["polling"] = "starting"
    with health_endpoint():
        lease = PollingLease(db.db["bot_runtime"], BOT_TOKEN.split(":", 1)[0])
        try:
            while not stop_event.is_set():
                try:
                    if not lease.acquire():
                        if RUNTIME_STATE["polling"] != "standby":
                            logger.info("Another instance holds the polling lease; waiting in standby.")
                        RUNTIME_STATE["polling"] = "standby"
                        if wait_for_shutdown(5, stop_event):
                            return
                        continue  # Waiting for an owner is not a failed attempt.
                    RUNTIME_STATE["polling"] = "starting"
                    try:
                        # Install a new loop for each application (Python 3.14
                        # does not create a current loop automatically).
                        with asyncio.Runner() as runner:
                            loop = runner.get_loop()
                            # Tuned pool for Render Free (0.1 CPU / 512MB RAM) — avoids thread thrashing.
                            loop.set_default_executor(ThreadPoolExecutor(max_workers=10))
                            main(polling_lease=lease)
                    finally:
                        # Release only after PTB and Runner have stopped all
                        # polling tasks, including the final getUpdates call.
                        try:
                            lease.release()
                        except PyMongoError:
                            logger.warning("Could not release polling lease; it will expire.")
                    return
                except PollingLeaseLost:
                    RUNTIME_STATE["polling"] = "standby"
                    if wait_for_shutdown(5, stop_event):
                        return
                except (Conflict, NetworkError, PyMongoError) as error:
                    failures += 1
                    if failures >= max_poll_retries:
                        RUNTIME_STATE["polling"] = "failed"
                        logger.error("Polling failed after %s attempts. Stop any other deployment using this bot token.", failures)
                        raise
                    RUNTIME_STATE["polling"] = "retrying"
                    logger.warning(
                        "%s while polling (attempt %s/%s). Retrying in %ss...",
                        type(error).__name__, failures, max_poll_retries, retry_delay,
                    )
                    if wait_for_shutdown(retry_delay, stop_event):
                        return
                    retry_delay = min(retry_delay * 2, 60)
        finally:
            RUNTIME_STATE["polling"] = "stopping"


if __name__ == "__main__":
    run_bot()
