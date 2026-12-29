#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Admin REST API for the Hack Store Telegram Mini App.

Runs inside the existing ThreadingHTTPServer (via mini_app_api.handle_http_request)
with synchronous PyMongo calls. Reuses the exact same Fernet cipher derivation as
bot.py so credentials saved in the Mini App work seamlessly in the Bot and vice versa.

Security:
- Every route requires verified Telegram initData (``Authorization: tma ...``).
- Operational routes require ``user_id in admin_ids`` OR ``is_staff == 1``.
- Super-admin-only routes (Payment Gateways, Staff Management, Auto Key API key
  changes, DB Backup Export, Broadcast) require ``user_id in admin_ids``.
- Secret credentials (API keys, Gmail app password, Razorpay secret) are write-only
  and NEVER returned in GET responses.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs

import requests
from bson.json_util import dumps as bson_dumps
from cryptography.fernet import Fernet, InvalidToken
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

import panel_api_client
import razorpay_checkout

logger = logging.getLogger(__name__)

MAX_ADMIN_JSON_BYTES = 512 * 1024
_EMOJI_ID_RE = re.compile(r"^\d{5,24}$")
_VALID_CATEGORIES = ("root", "nonroot", "ios", "pc", "both")

# In-memory broadcast job state (survives across polling requests in same process)
_BCAST_LOCK = threading.Lock()
_BCAST_JOBS: Dict[str, Dict[str, Any]] = {}
_LAST_BCAST_JOB_ID: Optional[str] = None

# In-memory TTL cache for external Panel API catalog (makes live autocomplete instant!)
_CATALOG_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_CATALOG_CACHE_TTL = 300.0  # 5 minutes

# Settings keys editable directly from the Admin Console
_EDITABLE_SETTING_KEYS = {
    "global_brand_name",
    "support_user",
    "global_channel_link",
    "maintenance_mode",
    "setup_video_url",
    "setup_video_type",
    "setup_video_caption",
    "setup_video_enabled",
    "start_media_url",
    "start_media_type",
    "faq_text",
    "tos_text",
    "how_to_text",
    "how_to_video",
}


def _payment_cipher(bot_token: str) -> Fernet:
    key = hashlib.sha256(("hack-store-payment-settings::" + str(bot_token or "")).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _is_http_url(value: Any) -> bool:
    s = str(value or "").strip()
    return s.lower().startswith(("http://", "https://"))


def _infer_media_type(url: str, explicit: str = "") -> Optional[str]:
    ex = str(explicit or "").strip().lower()
    if ex in ("photo", "video", "animation", "link"):
        return ex
    raw = str(url or "").strip()
    if not raw:
        return None
    low = raw.lower()
    if re.search(r"\.(mp4|webm|mov|m4v)(\?|$)", low):
        return "video"
    if re.search(r"\.(gif)(\?|$)", low):
        return "animation"
    if re.search(r"\.(jpe?g|png|webp)(\?|$)", low):
        return "photo"
    return "photo"


def _normalize_category(raw: Any) -> str:
    val = str(raw or "").strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    if val in ("root", "nonroot", "ios", "pc", "both"):
        return val
    if val in ("ipad", "iphone", "apple"):
        return "ios"
    if val in ("emulator", "windows", "desktop"):
        return "pc"
    if val in ("all", "universal"):
        return "both"
    return "root"


def _json_response(handler, status: int, payload: Dict[str, Any]):
    body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    if handler.command.upper() != "HEAD":
        handler.wfile.write(body)


def _read_admin_json(handler) -> Optional[Dict[str, Any]]:
    try:
        length = int(handler.headers.get("Content-Length") or "0")
    except ValueError:
        return None
    if length <= 0:
        return {}
    if length > MAX_ADMIN_JSON_BYTES:
        return None
    raw = handler.rfile.read(length)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _next_seq(mongo_db, name: str) -> int:
    doc = mongo_db.counters.find_one_and_update(
        {"_id": name},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return int(doc["seq"])


def _get_setting(mongo_db, key: str, default: Any = "") -> Any:
    doc = mongo_db.settings.find_one({"_id": key})
    if not doc or "value" not in doc:
        return default
    return doc["value"]


def _set_setting(mongo_db, key: str, value: Any):
    mongo_db.settings.update_one(
        {"_id": key},
        {"$set": {"value": value}},
        upsert=True,
    )


def _log_admin(mongo_db, admin_id: int, action: str, target: str):
    try:
        mongo_db.admin_logs.insert_one({
            "_id": _next_seq(mongo_db, "admin_logs"),
            "admin_id": int(admin_id),
            "action": str(action)[:160],
            "target": str(target)[:300],
            "timestamp": datetime.now().isoformat(),
        })
    except Exception:
        pass


def _tg_api_post(bot_token: str, method: str, payload: Dict[str, Any], timeout: float = 10.0) -> Tuple[bool, Dict[str, Any]]:
    token = str(bot_token or "").strip()
    if not token:
        return False, {"description": "BOT_TOKEN missing"}
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/{method}",
            json=payload,
            timeout=timeout,
        )
        data = resp.json() if resp.content else {}
        if resp.status_code == 200 and data.get("ok"):
            return True, data
        return False, data if isinstance(data, dict) else {"description": f"HTTP {resp.status_code}"}
    except Exception as exc:
        return False, {"description": type(exc).__name__}


def _send_tg_message(bot_token: str, chat_id: int, text: str, reply_markup: Optional[Dict[str, Any]] = None) -> Tuple[bool, Optional[int], str]:
    payload: Dict[str, Any] = {
        "chat_id": int(chat_id),
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    ok, data = _tg_api_post(bot_token, "sendMessage", payload)
    if ok:
        msg = data.get("result") or {}
        return True, msg.get("message_id"), ""
    return False, None, str(data.get("description") or "send failed")


def _send_tg_photo(bot_token: str, chat_id: int, photo_url: str, caption: str, reply_markup: Optional[Dict[str, Any]] = None) -> Tuple[bool, Optional[int], str]:
    payload: Dict[str, Any] = {
        "chat_id": int(chat_id),
        "photo": photo_url,
        "caption": caption[:1024],
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    ok, data = _tg_api_post(bot_token, "sendPhoto", payload)
    if ok:
        msg = data.get("result") or {}
        return True, msg.get("message_id"), ""
    return False, None, str(data.get("description") or "sendPhoto failed")


def _unpin_ticket_alerts(bot_token: str, pins: List[Dict[str, Any]]):
    for pin in pins or []:
        cid = pin.get("chat_id")
        mid = pin.get("message_id")
        if cid and mid:
            _tg_api_post(bot_token, "unpinChatMessage", {"chat_id": cid, "message_id": mid}, timeout=5.0)


def _panel_api_creds(mongo_db, bot_token: str) -> Tuple[str, str, str]:
    stored = _get_setting(mongo_db, "panel_api_credentials", None)
    base_url = panel_api_client.normalize_base_url(
        (stored.get("base_url") if isinstance(stored, dict) else None)
        or os.getenv("PANEL_API_BASE", "")
    )
    api_key = ""
    err = ""
    if not isinstance(stored, dict):
        api_key = os.getenv("PANEL_API_KEY", "").strip()
    else:
        enc = stored.get("api_key_enc")
        if enc:
            try:
                api_key = _payment_cipher(bot_token).decrypt(enc.encode()).decode().strip()
            except (InvalidToken, KeyError, TypeError, ValueError):
                err = "Saved Panel API key could not be decrypted. Reconnect it."
    return base_url, api_key, err


def _payment_creds_summary(mongo_db, bot_token: str) -> Dict[str, Any]:
    gateway = str(_get_setting(mongo_db, "payment_gateway", "fam") or "fam")
    if gateway not in ("fam", "razorpay"):
        gateway = "fam"
    upi_id = str(_get_setting(mongo_db, "upi_id", "") or os.getenv("DEFAULT_UPI_ID", "")).strip()
    payee_name = str(_get_setting(mongo_db, "global_brand_name", "") or os.getenv("DEFAULT_PAYEE_NAME", "") or "Hack Store").strip()
    mailbox = str(_get_setting(mongo_db, "payment_imap_mailbox", "") or os.getenv("IMAP_MAILBOX", "INBOX")).strip()
    gmail_doc = _get_setting(mongo_db, "payment_gmail", None)
    gmail_user = ""
    gmail_connected = False
    gmail_error = ""
    if isinstance(gmail_doc, dict):
        gmail_user = str(gmail_doc.get("username") or "")
        try:
            pw = _payment_cipher(bot_token).decrypt(gmail_doc["password_enc"].encode()).decode()
            gmail_connected = bool(gmail_user and pw)
        except Exception:
            gmail_error = "Saved Gmail credentials could not be decrypted."
    elif os.getenv("IMAP_USERNAME") and os.getenv("IMAP_APP_PASSWORD"):
        gmail_user = os.getenv("IMAP_USERNAME", "").strip()
        gmail_connected = True

    rzp_doc = _get_setting(mongo_db, "razorpay_credentials", None)
    rzp_key_id = ""
    rzp_connected = False
    rzp_error = ""
    if isinstance(rzp_doc, dict):
        rzp_key_id = str(rzp_doc.get("key_id") or "")
        try:
            sec = _payment_cipher(bot_token).decrypt(rzp_doc["key_secret_enc"].encode()).decode()
            rzp_connected = bool(rzp_key_id and sec)
        except Exception:
            rzp_error = "Saved Razorpay credentials could not be decrypted."

    return {
        "payment_gateway": gateway,
        "upi_id": upi_id,
        "payee_name": payee_name,
        "imap_mailbox": mailbox,
        "gmail_username": gmail_user,
        "gmail_connected": gmail_connected,
        "gmail_error": gmail_error,
        "razorpay_key_id": rzp_key_id,
        "razorpay_connected": rzp_connected,
        "razorpay_error": rzp_error,
    }


def _serialize_all_admin_products(mongo_db) -> List[Dict[str, Any]]:
    """Batch-fetch ALL products, plans, and key counts in 3 queries (zero N+1!)."""
    products = list(mongo_db.products.find({}).sort("_id", ASCENDING))
    if not products:
        return []
    plans_by_prod: Dict[int, List[Dict[str, Any]]] = {}
    all_plan_ids: List[int] = []
    for pl in mongo_db.plans.find({}).sort("price", ASCENDING):
        pid = int(pl.get("product_id") or 0)
        plans_by_prod.setdefault(pid, []).append(pl)
        all_plan_ids.append(pl["_id"])

    stock_map: Dict[int, int] = {}
    sold_map: Dict[int, int] = {}
    if all_plan_ids:
        try:
            for row in mongo_db.keys.aggregate([
                {"$match": {"plan_id": {"$in": all_plan_ids}}},
                {"$group": {"_id": {"plan_id": "$plan_id", "is_sold": "$is_sold"}, "count": {"$sum": 1}}},
            ]):
                gid = row.get("_id") or {}
                pl_id = int(gid.get("plan_id") or 0)
                if int(gid.get("is_sold") or 0) == 1:
                    sold_map[pl_id] = int(row["count"])
                else:
                    stock_map[pl_id] = int(row["count"])
        except Exception:
            # Fallback for minimal test fakes without compound $group
            for k in mongo_db.keys.find({"plan_id": {"$in": all_plan_ids}}, {"plan_id": 1, "is_sold": 1}):
                pl_id = int(k.get("plan_id") or 0)
                if int(k.get("is_sold") or 0) == 1:
                    sold_map[pl_id] = sold_map.get(pl_id, 0) + 1
                else:
                    stock_map[pl_id] = stock_map.get(pl_id, 0) + 1

    out = []
    for p in products:
        pid = int(p.get("_id") or 0)
        plans_out = []
        total_stock = 0
        for pl in plans_by_prod.get(pid, []):
            pl_id = int(pl.get("_id") or 0)
            st = stock_map.get(pl_id, 0)
            sd = sold_map.get(pl_id, 0)
            total_stock += st
            plans_out.append({
                "id": pl_id,
                "product_id": pid,
                "duration": str(pl.get("duration") or ""),
                "price_paise": int(pl.get("price") or 0),
                "stock": st,
                "sold": sd,
                "api_product_id": str(pl.get("api_product_id") or ""),
                "api_product_name": str(pl.get("api_product_name") or ""),
                "api_enabled": bool(pl.get("api_enabled") and pl.get("api_product_id")),
            })
        out.append({
            "id": pid,
            "name": str(p.get("name") or ""),
            "description": str(p.get("description") or ""),
            "type": _normalize_category(p.get("type")),
            "is_active": int(p.get("is_active", 1)) == 1,
            "media_url": str(p.get("media_url") or p.get("image_url") or ""),
            "media_type": str(p.get("media_type") or ""),
            "demo_url": str(p.get("demo_url") or ""),
            "demo_type": str(p.get("demo_type") or ""),
            "emoji_id": str(p.get("emoji_id") or ""),
            "emoji_fallback": str(p.get("emoji_fallback") or ""),
            "download_link": str(p.get("download_link") or ""),
            "total_stock": total_stock,
            "plans": plans_out,
        })
    return out


def _serialize_admin_users_batch(mongo_db, users: List[Dict[str, Any]], admin_ids: List[int]) -> List[Dict[str, Any]]:
    """Batch-fetch user key counts in 1 query (zero N+1!)."""
    if not users:
        return []
    uids = [int(u.get("_id") or u.get("user_id") or 0) for u in users]
    counts: Dict[int, int] = {}
    try:
        for row in mongo_db.keys.aggregate([
            {"$match": {"sold_to": {"$in": uids}}},
            {"$group": {"_id": "$sold_to", "count": {"$sum": 1}}},
        ]):
            if row.get("_id") is not None:
                counts[int(row["_id"])] = int(row["count"])
    except Exception:
        for k in mongo_db.keys.find({"sold_to": {"$in": uids}}, {"sold_to": 1}):
            if k.get("sold_to") is not None:
                su = int(k["sold_to"])
                counts[su] = counts.get(su, 0) + 1
    out = []
    now = datetime.now()
    for u in users:
        uid = int(u.get("_id") or u.get("user_id") or 0)
        is_reseller = bool(u.get("is_reseller"))
        expiry = str(u.get("reseller_expiry") or "")
        reseller_active = False
        if is_reseller and expiry:
            try:
                reseller_active = now < datetime.fromisoformat(expiry)
            except Exception:
                reseller_active = False
        out.append({
            "id": uid,
            "first_name": str(u.get("first_name") or "User"),
            "username": str(u.get("username") or ""),
            "balance_paise": int(u.get("balance") or 0),
            "total_spent_paise": int(u.get("total_spent") or 0),
            "keys_count": counts.get(uid, 0),
            "total_referrals": int(u.get("total_referrals") or 0),
            "referral_earnings_paise": int(u.get("referral_earnings") or 0),
            "is_banned": int(u.get("is_banned") or 0) == 1,
            "is_staff": int(u.get("is_staff") or 0) == 1,
            "is_super_admin": uid in admin_ids,
            "is_reseller": reseller_active,
            "reseller_discount": float(u.get("reseller_discount") or 0.0),
            "reseller_expiry": expiry,
            "joined_at": str(u.get("joined_at") or u.get("created_at") or ""),
            "last_broadcast_status": str(u.get("last_broadcast_status") or ""),
        })
    return out


def _serialize_admin_product(mongo_db, p: Dict[str, Any]) -> Dict[str, Any]:
    pid = int(p.get("_id") or 0)
    plans_out = []
    total_stock = 0
    for pl in mongo_db.plans.find({"product_id": pid}).sort("price", ASCENDING):
        pl_id = int(pl.get("_id") or 0)
        stock = int(mongo_db.keys.count_documents({"plan_id": pl_id, "is_sold": 0}))
        sold = int(mongo_db.keys.count_documents({"plan_id": pl_id, "is_sold": 1}))
        total_stock += stock
        plans_out.append({
            "id": pl_id,
            "product_id": pid,
            "duration": str(pl.get("duration") or ""),
            "price_paise": int(pl.get("price") or 0),
            "stock": stock,
            "sold": sold,
            "api_product_id": str(pl.get("api_product_id") or ""),
            "api_product_name": str(pl.get("api_product_name") or ""),
            "api_enabled": bool(pl.get("api_enabled") and pl.get("api_product_id")),
        })
    return {
        "id": pid,
        "name": str(p.get("name") or ""),
        "description": str(p.get("description") or ""),
        "type": _normalize_category(p.get("type")),
        "is_active": int(p.get("is_active", 1)) == 1,
        "media_url": str(p.get("media_url") or p.get("image_url") or ""),
        "media_type": str(p.get("media_type") or ""),
        "demo_url": str(p.get("demo_url") or ""),
        "demo_type": str(p.get("demo_type") or ""),
        "emoji_id": str(p.get("emoji_id") or ""),
        "emoji_fallback": str(p.get("emoji_fallback") or ""),
        "download_link": str(p.get("download_link") or ""),
        "total_stock": total_stock,
        "plans": plans_out,
    }


def _serialize_admin_user(mongo_db, u: Dict[str, Any], admin_ids: List[int]) -> Dict[str, Any]:
    uid = int(u.get("_id") or u.get("user_id") or 0)
    keys_count = int(mongo_db.keys.count_documents({"sold_to": uid}))
    is_reseller = bool(u.get("is_reseller"))
    expiry = str(u.get("reseller_expiry") or "")
    reseller_active = False
    if is_reseller and expiry:
        try:
            reseller_active = datetime.now() < datetime.fromisoformat(expiry)
        except Exception:
            reseller_active = False
    return {
        "id": uid,
        "first_name": str(u.get("first_name") or "User"),
        "username": str(u.get("username") or ""),
        "balance_paise": int(u.get("balance") or 0),
        "total_spent_paise": int(u.get("total_spent") or 0),
        "keys_count": keys_count,
        "total_referrals": int(u.get("total_referrals") or 0),
        "referral_earnings_paise": int(u.get("referral_earnings") or 0),
        "is_banned": int(u.get("is_banned") or 0) == 1,
        "is_staff": int(u.get("is_staff") or 0) == 1,
        "is_super_admin": uid in admin_ids,
        "is_reseller": reseller_active,
        "reseller_discount": float(u.get("reseller_discount") or 0.0),
        "reseller_expiry": expiry,
        "joined_at": str(u.get("joined_at") or u.get("created_at") or ""),
        "last_broadcast_status": str(u.get("last_broadcast_status") or ""),
    }


def _start_broadcast_job(
    mongo_db,
    bot_token: str,
    admin_id: int,
    *,
    audience: str,
    text: str,
    photo_url: str = "",
    buttons: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    global _LAST_BCAST_JOB_ID
    if audience == "buyers":
        cursor = mongo_db.users.find({"total_spent": {"$gt": 0}}, {"_id": 1, "user_id": 1})
    elif audience == "failed":
        cursor = mongo_db.users.find({"last_broadcast_status": "FAILED"}, {"_id": 1, "user_id": 1})
    else:
        cursor = mongo_db.users.find({}, {"_id": 1, "user_id": 1})
    user_ids = list(dict.fromkeys(int(u.get("user_id") or u["_id"]) for u in cursor if u.get("user_id") or u.get("_id")))

    job_id = uuid.uuid4().hex[:10]
    job: Dict[str, Any] = {
        "job_id": job_id,
        "audience": audience,
        "status": "running" if user_ids else "done",
        "total": len(user_ids),
        "sent": 0,
        "failed": 0,
        "started_at": datetime.now().isoformat(),
        "finished_at": datetime.now().isoformat() if not user_ids else "",
        "started_by": int(admin_id),
    }
    with _BCAST_LOCK:
        _BCAST_JOBS[job_id] = job
        _LAST_BCAST_JOB_ID = job_id

    if not user_ids:
        return dict(job)

    reply_markup = None
    valid_btns = []
    for btn in (buttons or [])[:2]:
        lbl = str(btn.get("text") or "").strip()[:40]
        url = str(btn.get("url") or "").strip()
        if lbl and _is_http_url(url):
            valid_btns.append({"text": lbl, "url": url})
    if valid_btns:
        reply_markup = {"inline_keyboard": [valid_btns]}

    def _run():
        from pymongo import UpdateOne
        sent = 0
        failed = 0
        results: List[Tuple[int, str, str]] = []

        def _send_one(uid: int) -> Tuple[int, bool, str]:
            if photo_url and _is_http_url(photo_url):
                ok, _, err = _send_tg_photo(bot_token, uid, photo_url, text, reply_markup=reply_markup)
            else:
                ok, _, err = _send_tg_message(bot_token, uid, text, reply_markup=reply_markup)
            return uid, ok, err

        with ThreadPoolExecutor(max_workers=12) as pool:
            futs = [pool.submit(_send_one, uid) for uid in user_ids]
            for fut in as_completed(futs):
                try:
                    uid, ok, err = fut.result()
                except Exception as exc:
                    uid, ok, err = 0, False, type(exc).__name__
                if ok:
                    sent += 1
                    if uid:
                        results.append((uid, "SENT", ""))
                else:
                    failed += 1
                    if uid:
                        results.append((uid, "FAILED", err[:120]))
                with _BCAST_LOCK:
                    job["sent"] = sent
                    job["failed"] = failed

        if results:
            try:
                now_iso = datetime.now().isoformat()
                ops = [
                    UpdateOne(
                        {"_id": uid},
                        {"$set": {
                            "last_broadcast_status": st,
                            "last_broadcast_error": err,
                            "last_broadcast_at": now_iso,
                        }},
                    )
                    for uid, st, err in results
                ]
                mongo_db.users.bulk_write(ops, ordered=False)
            except Exception:
                pass
        with _BCAST_LOCK:
            job["status"] = "done"
            job["sent"] = sent
            job["failed"] = failed
            job["finished_at"] = datetime.now().isoformat()

    threading.Thread(target=_run, daemon=True, name=f"miniapp-bcast-{job_id}").start()
    _log_admin(mongo_db, admin_id, "Mini App Broadcast", f"{audience} ({len(user_ids)} users)")
    return dict(job)


def handle_admin_request(
    handler,
    *,
    raw_path: str,
    method: str,
    params: Dict[str, List[str]],
    mongo_db,
    bot_token: str,
    admin_ids: List[int],
    auth_user: Dict[str, Any],
    user_doc: Dict[str, Any],
    bot_username_getter: Optional[Callable[[], str]] = None,
    approve_fund_request_fn: Optional[Callable[..., Any]] = None,
    claim_and_deliver_fn: Optional[Callable[..., Any]] = None,
    panel_api_settings_getter: Optional[Callable[[], Dict[str, Any]]] = None,
    rzp_module: Any = None,
) -> bool:
    """Handle all ``/api/admin/*`` routes. Caller already verified Telegram initData."""
    if not raw_path.startswith("/api/admin/"):
        return False

    uid = int(auth_user["id"])
    is_super = uid in admin_ids
    is_staff = bool(int(user_doc.get("is_staff") or 0) == 1)
    if not (is_super or is_staff):
        _json_response(handler, 403, {
            "ok": False,
            "error": "Admin access required.",
            "code": "FORBIDDEN",
        })
        return True

    def require_super() -> bool:
        if not is_super:
            _json_response(handler, 403, {
                "ok": False,
                "error": "Super Admin permission required.",
                "code": "SUPER_ADMIN_ONLY",
            })
            return False
        return True

    try:
        # ── 1. Overview / Stats ─────────────────────────────────────────
        if raw_path == "/api/admin/overview" and method in ("GET", "HEAD"):
            users_count = int(mongo_db.users.count_documents({}))
            agg = list(mongo_db.purchases.aggregate([{"$group": {"_id": None, "total": {"$sum": "$amount"}}}]))
            revenue_paise = int(agg[0]["total"]) if agg else 0
            sold_keys = int(mongo_db.keys.count_documents({"is_sold": 1}))
            avail_keys = int(mongo_db.keys.count_documents({"is_sold": 0}))
            open_tickets = int(mongo_db.tickets.count_documents({"status": "OPEN"}))
            pending_payments = int(mongo_db.fund_requests.count_documents({"status": {"$in": ["PENDING", "PAID_NO_STOCK"]}}))
            active_products = int(mongo_db.products.count_documents({"is_active": 1}))
            total_products = int(mongo_db.products.count_documents({}))
            resellers_count = int(mongo_db.users.count_documents({"is_reseller": True}))
            maint = str(_get_setting(mongo_db, "maintenance_mode", "0")) == "1"
            api_base, api_key, api_err = _panel_api_creds(mongo_db, bot_token)
            recent_logs = []
            for lg in mongo_db.admin_logs.find({}).sort("timestamp", DESCENDING).limit(12):
                recent_logs.append({
                    "id": lg.get("_id"),
                    "admin_id": lg.get("admin_id"),
                    "action": str(lg.get("action") or ""),
                    "target": str(lg.get("target") or ""),
                    "timestamp": str(lg.get("timestamp") or ""),
                })
            _json_response(handler, 200, {
                "ok": True,
                "is_super_admin": is_super,
                "is_staff": is_staff,
                "maintenance_mode": maint,
                "stats": {
                    "users": users_count,
                    "revenue_paise": revenue_paise,
                    "sold_keys": sold_keys,
                    "available_keys": avail_keys,
                    "open_tickets": open_tickets,
                    "pending_payments": pending_payments,
                    "active_products": active_products,
                    "total_products": total_products,
                    "resellers": resellers_count,
                },
                "panel_api_configured": bool(api_key),
                "panel_api_base": api_base,
                "panel_api_error": api_err,
                "recent_logs": recent_logs,
            })
            return True

        # ── 2. Products CRUD (batched — 3 queries total!) ───────────────
        if raw_path == "/api/admin/products" and method in ("GET", "HEAD"):
            items = _serialize_all_admin_products(mongo_db)
            _json_response(handler, 200, {"ok": True, "items": items})
            return True

        if raw_path == "/api/admin/products" and method == "POST":
            body = _read_admin_json(handler)
            if not body:
                _json_response(handler, 400, {"ok": False, "error": "Invalid JSON body."})
                return True
            name = str(body.get("name") or "").strip()[:120]
            if not name:
                _json_response(handler, 400, {"ok": False, "error": "Product name is required."})
                return True
            pid = _next_seq(mongo_db, "products")
            cat = _normalize_category(body.get("type"))
            desc = str(body.get("description") or "").strip()[:4000]
            emoji_id = str(body.get("emoji_id") or "").strip()
            emoji_fb = str(body.get("emoji_fallback") or "").strip()[:16]
            dl_link = str(body.get("download_link") or "").strip()
            media_url = str(body.get("media_url") or "").strip()
            media_type = str(body.get("media_type") or "").strip()
            demo_url = str(body.get("demo_url") or "").strip()
            demo_type = str(body.get("demo_type") or "").strip()
            doc = {
                "_id": pid,
                "name": name,
                "description": desc,
                "type": cat,
                "is_active": 1 if body.get("is_active", True) else 0,
                "image_url": None,
                "media_url": media_url or None,
                "media_type": _infer_media_type(media_url, media_type) if media_url else None,
                "demo_url": demo_url or None,
                "demo_type": _infer_media_type(demo_url, demo_type or "video") if demo_url else None,
                "emoji_id": emoji_id if _EMOJI_ID_RE.match(emoji_id) else None,
                "emoji_fallback": emoji_fb or None,
                "download_link": dl_link if _is_http_url(dl_link) else None,
            }
            mongo_db.products.insert_one(doc)
            _log_admin(mongo_db, uid, "Created product", f"#{pid} {name}")
            _json_response(handler, 201, {"ok": True, "product": _serialize_admin_product(mongo_db, doc)})
            return True

        m_prod = re.match(r"^/api/admin/products/(\d+)$", raw_path)
        if m_prod:
            pid = int(m_prod.group(1))
            prod = mongo_db.products.find_one({"_id": pid})
            if not prod:
                _json_response(handler, 404, {"ok": False, "error": "Product not found."})
                return True
            if method == "PATCH":
                body = _read_admin_json(handler)
                if body is None:
                    _json_response(handler, 400, {"ok": False, "error": "Invalid JSON body."})
                    return True
                sets: Dict[str, Any] = {}
                if "name" in body:
                    nm = str(body.get("name") or "").strip()[:120]
                    if not nm:
                        _json_response(handler, 400, {"ok": False, "error": "Product name cannot be empty."})
                        return True
                    sets["name"] = nm
                if "description" in body:
                    sets["description"] = str(body.get("description") or "").strip()[:4000]
                if "type" in body:
                    sets["type"] = _normalize_category(body.get("type"))
                if "is_active" in body:
                    sets["is_active"] = 1 if body.get("is_active") else 0
                if "emoji_id" in body:
                    eid = str(body.get("emoji_id") or "").strip()
                    sets["emoji_id"] = eid if _EMOJI_ID_RE.match(eid) else None
                if "emoji_fallback" in body:
                    sets["emoji_fallback"] = str(body.get("emoji_fallback") or "").strip()[:16] or None
                if "download_link" in body:
                    dl = str(body.get("download_link") or "").strip()
                    if dl and not _is_http_url(dl):
                        _json_response(handler, 400, {"ok": False, "error": "Download link must start with http:// or https://"})
                        return True
                    sets["download_link"] = dl or None
                if "media_url" in body:
                    mu = str(body.get("media_url") or "").strip()
                    sets["media_url"] = mu or None
                    if not mu:
                        sets["image_url"] = None
                        sets["media_type"] = None
                    elif "media_type" in body:
                        sets["media_type"] = _infer_media_type(mu, str(body.get("media_type") or ""))
                    else:
                        prev_mt = str(prod.get("media_type") or "") if mu == str(prod.get("media_url") or "") else ""
                        sets["media_type"] = _infer_media_type(mu, prev_mt)
                elif "media_type" in body:
                    sets["media_type"] = str(body.get("media_type") or "").strip() or None
                if "demo_url" in body:
                    du = str(body.get("demo_url") or "").strip()
                    sets["demo_url"] = du or None
                    if not du:
                        sets["demo_type"] = None
                    elif "demo_type" in body:
                        sets["demo_type"] = _infer_media_type(du, str(body.get("demo_type") or ""))
                    else:
                        sets["demo_type"] = _infer_media_type(du, "video")
                elif "demo_type" in body:
                    sets["demo_type"] = str(body.get("demo_type") or "").strip() or None
                if sets:
                    mongo_db.products.update_one({"_id": pid}, {"$set": sets})
                    _log_admin(mongo_db, uid, "Updated product", f"#{pid} ({', '.join(sorted(sets.keys()))})")
                updated = mongo_db.products.find_one({"_id": pid})
                _json_response(handler, 200, {"ok": True, "product": _serialize_admin_product(mongo_db, updated)})
                return True
            if method == "DELETE":
                plan_ids = [pl["_id"] for pl in mongo_db.plans.find({"product_id": pid}, {"_id": 1})]
                if plan_ids:
                    mongo_db.keys.delete_many({"plan_id": {"$in": plan_ids}})
                    mongo_db.plans.delete_many({"_id": {"$in": plan_ids}})
                mongo_db.products.delete_one({"_id": pid})
                _log_admin(mongo_db, uid, "Deleted product", f"#{pid} {prod.get('name', '')}")
                _json_response(handler, 200, {"ok": True, "deleted_id": pid})
                return True

        # ── 3. Plans CRUD + API Link ────────────────────────────────────
        m_add_plan = re.match(r"^/api/admin/products/(\d+)/plans$", raw_path)
        if m_add_plan and method == "POST":
            pid = int(m_add_plan.group(1))
            if not mongo_db.products.find_one({"_id": pid}):
                _json_response(handler, 404, {"ok": False, "error": "Product not found."})
                return True
            body = _read_admin_json(handler)
            if not body:
                _json_response(handler, 400, {"ok": False, "error": "Invalid JSON body."})
                return True
            duration = str(body.get("duration") or "").strip()[:60]
            try:
                price_rupees = float(body.get("price_rupees"))
            except (TypeError, ValueError):
                price_rupees = -1
            if not duration or price_rupees < 0 or price_rupees > 100000:
                _json_response(handler, 400, {"ok": False, "error": "Valid duration and price (₹) are required."})
                return True
            price_paise = int(round(price_rupees * 100))
            pl_id = _next_seq(mongo_db, "plans")
            doc = {
                "_id": pl_id,
                "product_id": pid,
                "duration": duration,
                "price": price_paise,
            }
            api_pid = str(body.get("api_product_id") or "").strip()
            if api_pid:
                doc["api_product_id"] = api_pid
                doc["api_enabled"] = True
                doc["api_product_name"] = str(body.get("api_product_name") or "").strip()[:120]
            mongo_db.plans.insert_one(doc)
            _log_admin(mongo_db, uid, "Added plan", f"Product #{pid}: {duration} ₹{price_rupees:.0f}")
            _json_response(handler, 201, {"ok": True, "plan_id": pl_id, "product": _serialize_admin_product(mongo_db, mongo_db.products.find_one({"_id": pid}))})
            return True

        m_plan = re.match(r"^/api/admin/plans/(\d+)$", raw_path)
        if m_plan:
            pl_id = int(m_plan.group(1))
            plan = mongo_db.plans.find_one({"_id": pl_id})
            if not plan:
                _json_response(handler, 404, {"ok": False, "error": "Plan not found."})
                return True
            if method == "PATCH":
                body = _read_admin_json(handler)
                if body is None:
                    _json_response(handler, 400, {"ok": False, "error": "Invalid JSON body."})
                    return True
                sets = {}
                if "duration" in body:
                    dur = str(body.get("duration") or "").strip()[:60]
                    if not dur:
                        _json_response(handler, 400, {"ok": False, "error": "Duration cannot be empty."})
                        return True
                    sets["duration"] = dur
                if "price_rupees" in body:
                    try:
                        pr = float(body.get("price_rupees"))
                    except (TypeError, ValueError):
                        pr = -1
                    if pr < 0 or pr > 100000:
                        _json_response(handler, 400, {"ok": False, "error": "Invalid price."})
                        return True
                    sets["price"] = int(round(pr * 100))
                if "api_product_id" in body:
                    api_pid = str(body.get("api_product_id") or "").strip()
                    sets["api_product_id"] = api_pid or None
                    sets["api_enabled"] = bool(body.get("api_enabled", True) and api_pid)
                    if not api_pid:
                        sets["api_product_name"] = None
                    elif "api_product_name" in body:
                        sets["api_product_name"] = str(body.get("api_product_name") or "").strip()[:120]
                elif "api_enabled" in body:
                    sets["api_enabled"] = bool(body.get("api_enabled") and plan.get("api_product_id"))
                if sets:
                    mongo_db.plans.update_one({"_id": pl_id}, {"$set": sets})
                    _log_admin(mongo_db, uid, "Updated plan", f"Plan #{pl_id} ({', '.join(sorted(sets.keys()))})")
                prod = mongo_db.products.find_one({"_id": plan["product_id"]})
                _json_response(handler, 200, {"ok": True, "product": _serialize_admin_product(mongo_db, prod) if prod else None})
                return True
            if method == "DELETE":
                mongo_db.keys.delete_many({"plan_id": pl_id})
                mongo_db.plans.delete_one({"_id": pl_id})
                _log_admin(mongo_db, uid, "Deleted plan", f"Plan #{pl_id} ({plan.get('duration', '')})")
                _json_response(handler, 200, {"ok": True, "deleted_id": pl_id})
                return True

        # ── 4. Bulk Add Keys / Stock ────────────────────────────────────
        if raw_path == "/api/admin/keys/bulk" and method == "POST":
            body = _read_admin_json(handler)
            if not body:
                _json_response(handler, 400, {"ok": False, "error": "Invalid JSON body."})
                return True
            try:
                pl_id = int(body.get("plan_id") or 0)
            except (TypeError, ValueError):
                pl_id = 0
            plan = mongo_db.plans.find_one({"_id": pl_id})
            if not plan:
                _json_response(handler, 404, {"ok": False, "error": "Plan not found."})
                return True
            raw_keys = body.get("keys")
            if isinstance(raw_keys, str):
                lines = [ln.strip() for ln in raw_keys.replace("\r", "\n").split("\n") if ln.strip()]
            elif isinstance(raw_keys, list):
                lines = [str(k).strip() for k in raw_keys if str(k).strip()]
            else:
                lines = []
            if not lines:
                _json_response(handler, 400, {"ok": False, "error": "Paste at least one key (one per line)."})
                return True
            added = 0
            duplicates = 0
            for k in lines:
                try:
                    kid = _next_seq(mongo_db, "keys")
                    mongo_db.keys.insert_one({
                        "_id": kid,
                        "plan_id": pl_id,
                        "key_value": k,
                        "is_sold": 0,
                        "sold_to": None,
                        "purchase_date": None,
                        "expiry_date": None,
                    })
                    added += 1
                except DuplicateKeyError:
                    duplicates += 1
            avail = int(mongo_db.keys.count_documents({"plan_id": pl_id, "is_sold": 0}))
            _log_admin(mongo_db, uid, "Bulk added keys", f"Plan #{pl_id}: +{added} (dup {duplicates})")
            _json_response(handler, 200, {
                "ok": True,
                "added": added,
                "duplicates": duplicates,
                "available": avail,
            })
            return True

        # ── 4b. List / Delete / Clear / Direct API Generate Keys ────────
        m_plan_keys = re.match(r"^/api/admin/plans/(\d+)/keys$", raw_path)
        if m_plan_keys and method in ("GET", "HEAD"):
            pl_id = int(m_plan_keys.group(1))
            st = str((params.get("status") or ["unsold"])[0]).lower()
            q: Dict[str, Any] = {"plan_id": pl_id}
            if st == "unsold":
                q["is_sold"] = 0
            elif st == "sold":
                q["is_sold"] = 1
            items = []
            for k in mongo_db.keys.find(q).sort("_id", DESCENDING).limit(150):
                items.append({
                    "id": int(k.get("_id") or 0),
                    "key_value": str(k.get("key_value") or ""),
                    "is_sold": int(k.get("is_sold") or 0) == 1,
                    "sold_to": k.get("sold_to"),
                    "source": str(k.get("source") or "manual"),
                    "purchase_date": str(k.get("purchase_date") or ""),
                    "expiry_date": str(k.get("expiry_date") or ""),
                })
            unsold_cnt = int(mongo_db.keys.count_documents({"plan_id": pl_id, "is_sold": 0}))
            sold_cnt = int(mongo_db.keys.count_documents({"plan_id": pl_id, "is_sold": 1}))
            _json_response(handler, 200, {
                "ok": True,
                "plan_id": pl_id,
                "unsold_count": unsold_cnt,
                "sold_count": sold_cnt,
                "items": items,
            })
            return True

        m_del_key = re.match(r"^/api/admin/keys/(\d+)$", raw_path)
        if m_del_key and method == "DELETE":
            kid = int(m_del_key.group(1))
            doc = mongo_db.keys.find_one({"_id": kid})
            if not doc:
                _json_response(handler, 404, {"ok": False, "error": "Key not found."})
                return True
            if int(doc.get("is_sold") or 0) == 1 and not is_super:
                _json_response(handler, 403, {"ok": False, "error": "Only Super Admin can delete sold keys."})
                return True
            mongo_db.keys.delete_one({"_id": kid})
            _log_admin(mongo_db, uid, "Deleted key", f"Key #{kid} (plan #{doc.get('plan_id')})")
            _json_response(handler, 200, {"ok": True, "deleted_id": kid})
            return True

        m_clear_keys = re.match(r"^/api/admin/plans/(\d+)/keys/clear$", raw_path)
        if m_clear_keys and method == "POST":
            pl_id = int(m_clear_keys.group(1))
            res = mongo_db.keys.delete_many({"plan_id": pl_id, "is_sold": 0})
            removed = int(getattr(res, "deleted_count", 0))
            _log_admin(mongo_db, uid, "Cleared unsold keys", f"Plan #{pl_id}: -{removed}")
            _json_response(handler, 200, {"ok": True, "removed": removed})
            return True

        m_gen_keys = re.match(r"^/api/admin/plans/(\d+)/keys/generate$", raw_path)
        if m_gen_keys and method == "POST":
            pl_id = int(m_gen_keys.group(1))
            plan = mongo_db.plans.find_one({"_id": pl_id})
            if not plan:
                _json_response(handler, 404, {"ok": False, "error": "Plan not found."})
                return True
            body = _read_admin_json(handler) or {}
            api_pid = str(body.get("api_product_id") or plan.get("api_product_id") or "").strip()
            if not api_pid:
                _json_response(handler, 400, {"ok": False, "error": "Link an API Product ID to this plan first."})
                return True
            try:
                qty = max(1, min(10, int(body.get("quantity") or 1)))
            except (TypeError, ValueError):
                qty = 1
            save_to_stock = bool(body.get("save_to_stock", True))
            base_url, api_key, err = _panel_api_creds(mongo_db, bot_token)
            if not api_key:
                _json_response(handler, 400, {"ok": False, "error": err or "Panel API key not configured."})
                return True
            try:
                keys = panel_api_client.generate_keys(base_url, api_key, api_pid, quantity=qty)
            except panel_api_client.PanelAPIError as exc:
                _json_response(handler, 502, {"ok": False, "error": str(exc)})
                return True
            added = 0
            if save_to_stock:
                for k in keys:
                    try:
                        kid = _next_seq(mongo_db, "keys")
                        mongo_db.keys.insert_one({
                            "_id": kid,
                            "plan_id": pl_id,
                            "key_value": k,
                            "is_sold": 0,
                            "sold_to": None,
                            "purchase_date": None,
                            "expiry_date": None,
                            "source": "panel_api_stock",
                            "api_product_id": api_pid,
                        })
                        added += 1
                    except DuplicateKeyError:
                        pass
            avail = int(mongo_db.keys.count_documents({"plan_id": pl_id, "is_sold": 0}))
            _log_admin(mongo_db, uid, "Direct API generated keys", f"Plan #{pl_id} API #{api_pid}: {len(keys)} gen ({added} saved)")
            _json_response(handler, 200, {
                "ok": True,
                "keys": keys,
                "added": added,
                "available": avail,
            })
            return True

        # ── 5. Auto Key API (AnixMods) ──────────────────────────────────
        if raw_path == "/api/admin/panel-api" and method in ("GET", "HEAD"):
            base_url, api_key, err = _panel_api_creds(mongo_db, bot_token)
            _json_response(handler, 200, {
                "ok": True,
                "configured": bool(api_key),
                "base_url": base_url,
                "error": err,
                "key_hint": (api_key[:6] + "…" + api_key[-4:]) if len(api_key) >= 12 else ("Set" if api_key else ""),
            })
            return True

        if raw_path == "/api/admin/panel-api" and method == "POST":
            if not require_super():
                return True
            body = _read_admin_json(handler)
            if not body:
                _json_response(handler, 400, {"ok": False, "error": "Invalid JSON body."})
                return True
            base_url = panel_api_client.normalize_base_url(body.get("base_url") or "")
            new_key = str(body.get("api_key") or "").strip()
            if new_key:
                try:
                    bal = panel_api_client.fetch_balance(base_url, new_key)
                except panel_api_client.PanelAPIError as exc:
                    _json_response(handler, 400, {"ok": False, "error": f"API validation failed: {exc}"})
                    return True
                enc = _payment_cipher(bot_token).encrypt(new_key.encode()).decode()
                _set_setting(mongo_db, "panel_api_credentials", {"base_url": base_url, "api_key_enc": enc})
                with _CATALOG_CACHE_LOCK:
                    _CATALOG_CACHE.clear()
                _log_admin(mongo_db, uid, "Connected Panel API", base_url)
                _json_response(handler, 200, {"ok": True, "configured": True, "base_url": base_url, "balance": bal})
                return True
            stored = _get_setting(mongo_db, "panel_api_credentials", None)
            if isinstance(stored, dict):
                stored = dict(stored)
                stored["base_url"] = base_url
                _set_setting(mongo_db, "panel_api_credentials", stored)
            else:
                _set_setting(mongo_db, "panel_api_credentials", {"base_url": base_url})
            _log_admin(mongo_db, uid, "Updated Panel API base URL", base_url)
            _json_response(handler, 200, {"ok": True, "base_url": base_url})
            return True

        if raw_path == "/api/admin/panel-api" and method == "DELETE":
            if not require_super():
                return True
            _set_setting(mongo_db, "panel_api_credentials", None)
            with _CATALOG_CACHE_LOCK:
                _CATALOG_CACHE.clear()
            _log_admin(mongo_db, uid, "Removed Panel API key", "Cleared encrypted credentials")
            _json_response(handler, 200, {"ok": True, "configured": False})
            return True

        if raw_path == "/api/admin/panel-api/balance" and method in ("GET", "HEAD"):
            base_url, api_key, err = _panel_api_creds(mongo_db, bot_token)
            if not api_key:
                _json_response(handler, 400, {"ok": False, "error": err or "Panel API key not configured."})
                return True
            try:
                bal = panel_api_client.fetch_balance(base_url, api_key, use_cache=False)
                _json_response(handler, 200, {"ok": True, "balance": bal, "base_url": base_url})
            except panel_api_client.PanelAPIError as exc:
                _json_response(handler, 502, {"ok": False, "error": str(exc)})
            return True

        if raw_path == "/api/admin/panel-api/catalog" and method in ("GET", "HEAD"):
            base_url, api_key, err = _panel_api_creds(mongo_db, bot_token)
            if not api_key:
                _json_response(handler, 400, {"ok": False, "error": err or "Panel API key not configured."})
                return True
            force_refresh = str((params.get("refresh") or [""])[0]).lower() in ("1", "true", "yes")
            q_filter = str((params.get("q") or [""])[0]).strip().lower()
            cache_key = hashlib.sha256(f"{base_url}::{api_key}".encode("utf-8")).hexdigest()[:24]
            now = time.monotonic()
            items: Optional[List[Dict[str, Any]]] = None
            cached = False
            if not force_refresh:
                with _CATALOG_CACHE_LOCK:
                    hit = _CATALOG_CACHE.get(cache_key)
                    if hit and hit[0] > now:
                        items = hit[1]
                        cached = True
            if items is None:
                try:
                    items = panel_api_client.fetch_catalog(base_url, api_key)
                    with _CATALOG_CACHE_LOCK:
                        _CATALOG_CACHE[cache_key] = (now + _CATALOG_CACHE_TTL, items)
                except panel_api_client.PanelAPIError as exc:
                    _json_response(handler, 502, {"ok": False, "error": str(exc)})
                    return True
            if q_filter:
                out_items = [
                    it for it in items
                    if q_filter in str(it.get("id") or "").lower()
                    or q_filter in str(it.get("name") or "").lower()
                    or q_filter in str(it.get("duration") or "").lower()
                ]
            else:
                out_items = items
            _json_response(handler, 200, {"ok": True, "items": out_items, "total": len(items), "cached": cached})
            return True

        # ── 6. Tickets (batched user lookup — zero N+1!) ────────────────
        if raw_path == "/api/admin/tickets" and method in ("GET", "HEAD"):
            status_filter = str((params.get("status") or ["OPEN"])[0]).upper()
            q = {} if status_filter == "ALL" else {"status": status_filter}
            tkt_docs = list(mongo_db.tickets.find(q).sort("created_at", DESCENDING).limit(100))
            t_uids = list({int(t.get("user_id") or 0) for t in tkt_docs if t.get("user_id")})
            user_map = {
                int(u["_id"]): u
                for u in mongo_db.users.find({"_id": {"$in": t_uids}}, {"first_name": 1, "username": 1})
            } if t_uids else {}
            out = []
            for t in tkt_docs:
                t_uid = int(t.get("user_id") or 0)
                u = user_map.get(t_uid) or {}
                out.append({
                    "id": int(t.get("_id") or 0),
                    "user_id": t_uid,
                    "first_name": str(u.get("first_name") or "User"),
                    "username": str(u.get("username") or ""),
                    "message": str(t.get("message") or ""),
                    "reply": str(t.get("reply") or ""),
                    "source": str(t.get("source") or "bot"),
                    "status": str(t.get("status") or "OPEN"),
                    "created_at": str(t.get("created_at") or ""),
                    "resolved_at": str(t.get("resolved_at") or ""),
                })
            _json_response(handler, 200, {"ok": True, "items": out})
            return True

        m_tkt_reply = re.match(r"^/api/admin/tickets/(\d+)/reply$", raw_path)
        if m_tkt_reply and method == "POST":
            tid = int(m_tkt_reply.group(1))
            body = _read_admin_json(handler)
            if not body:
                _json_response(handler, 400, {"ok": False, "error": "Invalid JSON body."})
                return True
            reply_text = str(body.get("reply") or "").strip()[:3000]
            if not reply_text:
                _json_response(handler, 400, {"ok": False, "error": "Reply text cannot be empty."})
                return True
            tkt = mongo_db.tickets.find_one({"_id": tid})
            if not tkt:
                _json_response(handler, 404, {"ok": False, "error": "Ticket not found."})
                return True
            t_uid = int(tkt.get("user_id") or 0)
            mongo_db.tickets.update_one(
                {"_id": tid},
                {"$set": {
                    "reply": reply_text,
                    "status": "CLOSED",
                    "resolved_at": datetime.now().isoformat(),
                    "replied_by": uid,
                }},
            )
            msg_html = (
                f"<blockquote><b>Support Reply · Ticket #{tid}</b></blockquote>\n\n"
                f"<i>Your message:</i>\n<blockquote>{html.escape(str(tkt.get('message') or '')[:400])}</blockquote>\n\n"
                f"<b>Admin Reply:</b>\n{html.escape(reply_text)}"
            )
            sent_ok, mid, _ = _send_tg_message(bot_token, t_uid, msg_html)
            pins = list(tkt.get("admin_pins") or [])

            def _post_reply_pins():
                if pins:
                    _unpin_ticket_alerts(bot_token, pins)
                if sent_ok and mid:
                    _tg_api_post(bot_token, "pinChatMessage", {"chat_id": t_uid, "message_id": mid, "disable_notification": False}, timeout=5.0)

            threading.Thread(target=_post_reply_pins, daemon=True).start()
            _log_admin(mongo_db, uid, "Replied ticket", f"#{tid} -> user {t_uid}")
            _json_response(handler, 200, {"ok": True, "delivered": sent_ok, "ticket_id": tid})
            return True

        # ── 7. Pending / Recent Payments (batched user lookup!) ─────────
        if raw_path == "/api/admin/payments" and method in ("GET", "HEAD"):
            status_filter = str((params.get("status") or ["PENDING"])[0]).upper()
            if status_filter == "OPEN":
                q = {"status": {"$in": ["PENDING", "PAID_NO_STOCK"]}}
            elif status_filter == "ALL":
                q = {}
            else:
                q = {"status": status_filter}
            pay_docs = list(mongo_db.fund_requests.find(q).sort("_id", DESCENDING).limit(80))
            p_uids = list({int(r.get("user_id") or 0) for r in pay_docs if r.get("user_id")})
            user_map = {
                int(u["_id"]): u
                for u in mongo_db.users.find({"_id": {"$in": p_uids}}, {"first_name": 1, "username": 1})
            } if p_uids else {}
            items = []
            for req in pay_docs:
                r_uid = int(req.get("user_id") or 0)
                u = user_map.get(r_uid) or {}
                items.append({
                    "id": int(req.get("_id") or 0),
                    "user_id": r_uid,
                    "first_name": str(u.get("first_name") or "User"),
                    "username": str(u.get("username") or ""),
                    "order_id": str(req.get("order_id") or ""),
                    "utr": str(req.get("utr") or ""),
                    "amount_paise": int(req.get("amount") or req.get("amount_requested") or 0),
                    "plan_id": req.get("plan_id"),
                    "order_type": str(req.get("order_type") or ("PRODUCT" if req.get("plan_id") else "FUND")),
                    "gateway": str(req.get("gateway") or "fam"),
                    "status": str(req.get("status") or "PENDING"),
                    "created_at": str(req.get("created_at") or ""),
                })
            _json_response(handler, 200, {"ok": True, "items": items})
            return True

        m_pay_action = re.match(r"^/api/admin/payments/(\d+)/(approve|reject)$", raw_path)
        if m_pay_action and method == "POST":
            req_id = int(m_pay_action.group(1))
            action = m_pay_action.group(2)
            req = mongo_db.fund_requests.find_one({"_id": req_id})
            if not req:
                _json_response(handler, 404, {"ok": False, "error": "Payment request not found."})
                return True
            r_uid = int(req.get("user_id") or 0)
            if action == "reject":
                mongo_db.fund_requests.update_one({"_id": req_id}, {"$set": {"status": "REJECTED"}})
                _send_tg_message(
                    bot_token, r_uid,
                    f"<b>Payment Request Rejected</b>\nOrder: <code>{html.escape(str(req.get('order_id') or req_id))}</code>\n"
                    f"If you already paid, send a support ticket with screenshot &amp; UTR.",
                )
                _log_admin(mongo_db, uid, "Rejected payment", f"req #{req_id} user {r_uid}")
                _json_response(handler, 200, {"ok": True, "status": "REJECTED"})
                return True

            body = _read_admin_json(handler) or {}
            default_paise = int(req.get("amount") or req.get("amount_requested") or 0)
            try:
                amt_rupees = float(body.get("amount_rupees")) if body.get("amount_rupees") is not None else (default_paise / 100.0)
            except (TypeError, ValueError):
                amt_rupees = 0
            amt_paise = int(round(amt_rupees * 100))
            if amt_paise <= 0:
                _json_response(handler, 400, {"ok": False, "error": "Enter a valid positive amount (₹)."})
                return True
            plan_id = req.get("plan_id")
            if plan_id and claim_and_deliver_fn:
                def _local_panel_getter():
                    if panel_api_settings_getter:
                        return panel_api_settings_getter()
                    b, k, e = _panel_api_creds(mongo_db, bot_token)
                    return {"base_url": b, "api_key": k, "error": e}

                ok_k, msg_k, info = claim_and_deliver_fn(
                    mongo_db,
                    r_uid,
                    int(plan_id),
                    amt_paise,
                    panel_api_settings_getter=_local_panel_getter,
                )
                if ok_k:
                    mongo_db.fund_requests.update_one(
                        {"_id": req_id},
                        {"$set": {"status": "APPROVED", "amount": amt_paise, "amount_requested": amt_paise, "resolved_date": datetime.now().isoformat()}},
                    )
                    key_txt = (
                        f"<blockquote><b>Payment Approved &amp; Key Delivered!</b></blockquote>\n\n"
                        f"<b>Panel:</b> {html.escape(str(info.get('product') or ''))}\n"
                        f"<b>Plan:</b> {html.escape(str(info.get('duration') or ''))}\n"
                        f"<b>Key:</b> <code>{html.escape(str(info.get('key') or ''))}</code>"
                    )
                    sent_ok, mid, _ = _send_tg_message(bot_token, r_uid, key_txt)
                    if sent_ok and mid:
                        _tg_api_post(bot_token, "pinChatMessage", {"chat_id": r_uid, "message_id": mid, "disable_notification": False}, timeout=5.0)
                    _log_admin(mongo_db, uid, "Approved & delivered key", f"req #{req_id} user {r_uid}")
                    _json_response(handler, 200, {"ok": True, "status": "APPROVED", "delivered_key": True})
                    return True
                # Fallback: credit wallet so user doesn't lose money
                mongo_db.users.update_one({"_id": r_uid}, {"$inc": {"balance": amt_paise}})
                mongo_db.fund_requests.update_one(
                    {"_id": req_id},
                    {"$set": {"status": "APPROVED", "amount": amt_paise, "amount_requested": amt_paise, "resolved_date": datetime.now().isoformat()}},
                )
                _send_tg_message(
                    bot_token, r_uid,
                    f"<b>Payment Approved — Added to Wallet</b>\n"
                    f"₹{amt_paise/100:.2f} credited to your wallet (reason: {html.escape(msg_k)}).",
                )
                _log_admin(mongo_db, uid, "Approved payment to wallet", f"req #{req_id} ₹{amt_paise/100:.2f}")
                _json_response(handler, 200, {"ok": True, "status": "APPROVED", "delivered_key": False, "note": f"Credited to wallet: {msg_k}"})
                return True

            if approve_fund_request_fn and req.get("order_id") and req.get("status") == "PENDING":
                mongo_db.fund_requests.update_one(
                    {"_id": req_id, "status": "PENDING"},
                    {"$set": {"amount_requested": amt_paise, "amount": amt_paise}},
                )
                ok_a, res_doc = approve_fund_request_fn(
                    mongo_db,
                    str(req["order_id"]),
                    utr=str(req.get("utr") or f"MANUAL-{req_id}"),
                    transaction_id=str(req.get("transaction_id") or f"MINIAPP-{req_id}"),
                    sender_name="Admin Manual Approval",
                    payment_time=datetime.now().isoformat(),
                )
                if not ok_a:
                    st = res_doc.get("status") if isinstance(res_doc, dict) else "CONFLICT"
                    _json_response(handler, 409, {"ok": False, "error": f"Could not approve: {st}"})
                    return True
            else:
                res = mongo_db.fund_requests.find_one_and_update(
                    {"_id": req_id, "status": {"$in": ["PENDING", "PAID_NO_STOCK"]}},
                    {"$set": {"status": "APPROVED", "amount": amt_paise, "amount_requested": amt_paise, "resolved_date": datetime.now().isoformat()}},
                )
                if not res:
                    _json_response(handler, 409, {"ok": False, "error": "Payment request already processed."})
                    return True
                mongo_db.users.update_one({"_id": r_uid}, {"$inc": {"balance": amt_paise}})
            _send_tg_message(bot_token, r_uid, f"<b>Wallet Credited!</b>\n₹{amt_paise/100:.2f} has been added to your wallet.")
            _log_admin(mongo_db, uid, "Approved fund request", f"req #{req_id} user {r_uid} ₹{amt_paise/100:.2f}")
            _json_response(handler, 200, {"ok": True, "status": "APPROVED"})
            return True

        # ── 8. Users / Resellers / Staff ────────────────────────────────
        if raw_path == "/api/admin/users" and method in ("GET", "HEAD"):
            q_str = str((params.get("q") or [""])[0]).strip()
            flt = str((params.get("filter") or ["all"])[0]).lower()
            query: Dict[str, Any] = {}
            if flt == "resellers":
                query["is_reseller"] = True
            elif flt == "banned":
                query["is_banned"] = 1
            elif flt == "staff":
                query["is_staff"] = 1
            if q_str:
                clean = q_str.lstrip("@")
                if clean.isdigit():
                    query = {"$or": [{"_id": int(clean)}, {"username": {"$regex": re.escape(clean), "$options": "i"}}]}
                else:
                    esc_q = re.escape(clean)
                    query = {"$or": [
                        {"username": {"$regex": esc_q, "$options": "i"}},
                        {"first_name": {"$regex": esc_q, "$options": "i"}},
                    ]}
            raw_users = list(mongo_db.users.find(query).sort("total_spent", DESCENDING).limit(60))
            users_out = _serialize_admin_users_batch(mongo_db, raw_users, admin_ids)
            _json_response(handler, 200, {"ok": True, "items": users_out})
            return True

        m_user = re.match(r"^/api/admin/users/(\d+)$", raw_path)
        if m_user and method in ("GET", "HEAD"):
            target_uid = int(m_user.group(1))
            u = mongo_db.users.find_one({"_id": target_uid})
            if not u:
                _json_response(handler, 404, {"ok": False, "error": "User not found."})
                return True
            recent_keys = []
            for k in mongo_db.keys.find({"sold_to": target_uid}).sort("purchase_date", DESCENDING).limit(10):
                pl = mongo_db.plans.find_one({"_id": k.get("plan_id")}) or {}
                pr = mongo_db.products.find_one({"_id": pl.get("product_id")}) if pl else None
                recent_keys.append({
                    "product": str(pr.get("name") or "Unknown") if pr else "Unknown",
                    "duration": str(pl.get("duration") or ""),
                    "key_value": str(k.get("key_value") or ""),
                    "purchase_date": str(k.get("purchase_date") or ""),
                    "expiry_date": str(k.get("expiry_date") or ""),
                })
            _json_response(handler, 200, {
                "ok": True,
                "user": _serialize_admin_user(mongo_db, u, admin_ids),
                "recent_keys": recent_keys,
            })
            return True

        m_user_bal = re.match(r"^/api/admin/users/(\d+)/balance$", raw_path)
        if m_user_bal and method == "POST":
            target_uid = int(m_user_bal.group(1))
            if not mongo_db.users.find_one({"_id": target_uid}):
                _json_response(handler, 404, {"ok": False, "error": "User not found."})
                return True
            body = _read_admin_json(handler) or {}
            try:
                delta_rupees = float(body.get("amount_rupees"))
            except (TypeError, ValueError):
                _json_response(handler, 400, {"ok": False, "error": "Invalid amount (₹)."})
                return True
            delta_paise = int(round(delta_rupees * 100))
            if delta_paise == 0:
                _json_response(handler, 400, {"ok": False, "error": "Amount cannot be 0."})
                return True
            mongo_db.users.update_one({"_id": target_uid}, {"$inc": {"balance": delta_paise}})
            updated = mongo_db.users.find_one({"_id": target_uid})
            _log_admin(mongo_db, uid, "Adjusted balance", f"User {target_uid}: {'+' if delta_paise > 0 else ''}₹{delta_paise/100:.2f}")
            _json_response(handler, 200, {"ok": True, "user": _serialize_admin_user(mongo_db, updated, admin_ids)})
            return True

        m_user_ban = re.match(r"^/api/admin/users/(\d+)/ban$", raw_path)
        if m_user_ban and method == "POST":
            target_uid = int(m_user_ban.group(1))
            if target_uid in admin_ids:
                _json_response(handler, 400, {"ok": False, "error": "Cannot ban a Super Admin."})
                return True
            body = _read_admin_json(handler) or {}
            banned = 1 if body.get("banned") else 0
            mongo_db.users.update_one({"_id": target_uid}, {"$set": {"is_banned": banned}})
            updated = mongo_db.users.find_one({"_id": target_uid})
            _log_admin(mongo_db, uid, "Banned user" if banned else "Unbanned user", f"User {target_uid}")
            _json_response(handler, 200, {"ok": True, "user": _serialize_admin_user(mongo_db, updated, admin_ids) if updated else None})
            return True

        m_user_reseller = re.match(r"^/api/admin/users/(\d+)/reseller$", raw_path)
        if m_user_reseller and method == "POST":
            target_uid = int(m_user_reseller.group(1))
            if not mongo_db.users.find_one({"_id": target_uid}):
                _json_response(handler, 404, {"ok": False, "error": "User not found."})
                return True
            body = _read_admin_json(handler) or {}
            if body.get("enabled") is False:
                mongo_db.users.update_one({"_id": target_uid}, {"$set": {"is_reseller": False}})
                _log_admin(mongo_db, uid, "Removed reseller", f"User {target_uid}")
            else:
                try:
                    days = max(1, min(3650, int(body.get("days") or 30)))
                    discount = max(0.0, min(90.0, float(body.get("discount") or 10.0)))
                except (TypeError, ValueError):
                    _json_response(handler, 400, {"ok": False, "error": "Invalid days or discount."})
                    return True
                expiry = (datetime.now() + timedelta(days=days)).isoformat()
                mongo_db.users.update_one(
                    {"_id": target_uid},
                    {"$set": {"is_reseller": True, "reseller_expiry": expiry, "reseller_discount": discount}},
                )
                _log_admin(mongo_db, uid, "Set reseller", f"User {target_uid}: {days}d @ {discount}%")
            updated = mongo_db.users.find_one({"_id": target_uid})
            _json_response(handler, 200, {"ok": True, "user": _serialize_admin_user(mongo_db, updated, admin_ids)})
            return True

        m_user_staff = re.match(r"^/api/admin/users/(\d+)/staff$", raw_path)
        if m_user_staff and method == "POST":
            if not require_super():
                return True
            target_uid = int(m_user_staff.group(1))
            if not mongo_db.users.find_one({"_id": target_uid}):
                _json_response(handler, 404, {"ok": False, "error": "User not found."})
                return True
            body = _read_admin_json(handler) or {}
            enabled = 1 if body.get("enabled") else 0
            mongo_db.users.update_one({"_id": target_uid}, {"$set": {"is_staff": enabled}})
            _log_admin(mongo_db, uid, "Added staff" if enabled else "Removed staff", f"User {target_uid}")
            updated = mongo_db.users.find_one({"_id": target_uid})
            _json_response(handler, 200, {"ok": True, "user": _serialize_admin_user(mongo_db, updated, admin_ids)})
            return True

        # ── 9. Promo Codes ──────────────────────────────────────────────
        if raw_path == "/api/admin/promos" and method in ("GET", "HEAD"):
            items = []
            for pr in mongo_db.promo_codes.find({}).sort("created_at", DESCENDING).limit(100):
                items.append({
                    "code": str(pr.get("_id") or ""),
                    "reward_paise": int(pr.get("reward_paise") or 0),
                    "max_uses": int(pr.get("max_uses") or 0),
                    "current_uses": int(pr.get("current_uses") or 0),
                    "created_at": str(pr.get("created_at") or ""),
                })
            _json_response(handler, 200, {"ok": True, "items": items})
            return True

        if raw_path == "/api/admin/promos" and method == "POST":
            body = _read_admin_json(handler) or {}
            code = str(body.get("code") or "").strip().upper()
            if not re.match(r"^[A-Z0-9_-]{3,32}$", code):
                _json_response(handler, 400, {"ok": False, "error": "Code must be 3–32 chars (A-Z, 0-9, _ or -)."})
                return True
            try:
                reward_rupees = float(body.get("reward_rupees"))
                max_uses = int(body.get("max_uses"))
            except (TypeError, ValueError):
                _json_response(handler, 400, {"ok": False, "error": "Enter valid reward (₹) and max uses."})
                return True
            if reward_rupees <= 0 or reward_rupees > 10000 or max_uses <= 0 or max_uses > 100000:
                _json_response(handler, 400, {"ok": False, "error": "Reward ₹1–10000 and max uses 1–100000."})
                return True
            if mongo_db.promo_codes.find_one({"_id": code}):
                _json_response(handler, 409, {"ok": False, "error": "Promo code already exists."})
                return True
            doc = {
                "_id": code,
                "reward_paise": int(round(reward_rupees * 100)),
                "max_uses": max_uses,
                "current_uses": 0,
                "created_at": datetime.now().isoformat(),
            }
            mongo_db.promo_codes.insert_one(doc)
            _log_admin(mongo_db, uid, "Created promo", f"{code} ₹{reward_rupees:.0f} x{max_uses}")
            _json_response(handler, 201, {"ok": True, "code": code})
            return True

        m_promo_del = re.match(r"^/api/admin/promos/([A-Za-z0-9_-]{1,40})$", raw_path)
        if m_promo_del and method == "DELETE":
            code = m_promo_del.group(1).upper()
            mongo_db.promo_codes.delete_one({"_id": code})
            _log_admin(mongo_db, uid, "Deleted promo", code)
            _json_response(handler, 200, {"ok": True, "deleted": code})
            return True

        # ── 10. Broadcast ───────────────────────────────────────────────
        if raw_path == "/api/admin/broadcast" and method == "POST":
            if not require_super():
                return True
            body = _read_admin_json(handler) or {}
            text = str(body.get("text") or "").strip()[:3800]
            if not text:
                _json_response(handler, 400, {"ok": False, "error": "Broadcast message cannot be empty."})
                return True
            audience = str(body.get("audience") or "all").lower()
            if audience not in ("all", "buyers", "failed"):
                audience = "all"
            photo_url = str(body.get("photo_url") or "").strip()
            if photo_url and not _is_http_url(photo_url):
                _json_response(handler, 400, {"ok": False, "error": "Photo URL must start with http:// or https://"})
                return True
            buttons = body.get("buttons") if isinstance(body.get("buttons"), list) else []
            job = _start_broadcast_job(
                mongo_db, bot_token, uid,
                audience=audience, text=text, photo_url=photo_url, buttons=buttons,
            )
            _json_response(handler, 202, {"ok": True, "job": job})
            return True

        if raw_path == "/api/admin/broadcast/status" and method in ("GET", "HEAD"):
            job_id = str((params.get("job_id") or [""])[0]).strip()
            with _BCAST_LOCK:
                target_id = job_id or _LAST_BCAST_JOB_ID
                job = dict(_BCAST_JOBS[target_id]) if target_id and target_id in _BCAST_JOBS else None
            _json_response(handler, 200, {"ok": True, "job": job})
            return True

        # ── 11. Settings & Store Config (single DB read!) ───────────────
        if raw_path == "/api/admin/settings" and method in ("GET", "HEAD"):
            all_s = {str(d["_id"]): d.get("value") for d in mongo_db.settings.find({}) if "_id" in d}
            out = {k: (all_s.get(k) if all_s.get(k) is not None else "") for k in sorted(_EDITABLE_SETTING_KEYS)}
            out["maintenance_mode"] = str(out.get("maintenance_mode") or "0") == "1"
            out["setup_video_enabled"] = str(out.get("setup_video_enabled") if out.get("setup_video_enabled") != "" else "1") != "0"
            if is_super:
                out["payment"] = _payment_creds_summary(mongo_db, bot_token)
            _json_response(handler, 200, {"ok": True, "settings": out, "is_super_admin": is_super})
            return True

        if raw_path == "/api/admin/settings" and method == "PATCH":
            body = _read_admin_json(handler) or {}
            updated_keys = []
            for k in _EDITABLE_SETTING_KEYS:
                if k not in body:
                    continue
                val = body[k]
                if k in ("maintenance_mode", "setup_video_enabled"):
                    val = "1" if val in (True, 1, "1", "true", "on") else "0"
                else:
                    val = str(val or "").strip()[:4000]
                _set_setting(mongo_db, k, val)
                updated_keys.append(k)
            if updated_keys:
                _log_admin(mongo_db, uid, "Updated settings", ", ".join(sorted(updated_keys)))
            _json_response(handler, 200, {"ok": True, "updated": updated_keys})
            return True

        # ── 12. Payment Gateway Settings (Super Admin only) ─────────────
        if raw_path == "/api/admin/payment-settings" and method == "POST":
            if not require_super():
                return True
            body = _read_admin_json(handler) or {}
            updated = []
            if "payment_gateway" in body:
                gw = str(body.get("payment_gateway") or "").strip().lower()
                if gw not in ("fam", "razorpay"):
                    _json_response(handler, 400, {"ok": False, "error": "Gateway must be fam or razorpay."})
                    return True
                _set_setting(mongo_db, "payment_gateway", gw)
                updated.append("payment_gateway")
            if "upi_id" in body:
                _set_setting(mongo_db, "upi_id", str(body.get("upi_id") or "").strip()[:120])
                updated.append("upi_id")
            if "payee_name" in body:
                _set_setting(mongo_db, "global_brand_name", str(body.get("payee_name") or "").strip()[:120])
                updated.append("payee_name")
            if "imap_mailbox" in body:
                _set_setting(mongo_db, "payment_imap_mailbox", str(body.get("imap_mailbox") or "INBOX").strip()[:60] or "INBOX")
                updated.append("imap_mailbox")
            if body.get("gmail_username") and body.get("gmail_app_password"):
                g_user = str(body["gmail_username"]).strip()
                g_pw = re.sub(r"\s+", "", str(body["gmail_app_password"]))
                _set_setting(mongo_db, "payment_gmail", {
                    "username": g_user,
                    "password_enc": _payment_cipher(bot_token).encrypt(g_pw.encode()).decode(),
                })
                updated.append("payment_gmail")
            if body.get("razorpay_key_id") and body.get("razorpay_key_secret"):
                rk_id = str(body["razorpay_key_id"]).strip()
                rk_sec = str(body["razorpay_key_secret"]).strip()
                if body.get("validate_razorpay", True):
                    try:
                        rzp = rzp_module or razorpay_checkout
                        rzp.validate_credentials(rk_id, rk_sec)
                    except Exception as exc:
                        _json_response(handler, 400, {"ok": False, "error": f"Razorpay validation failed: {exc}"})
                        return True
                _set_setting(mongo_db, "razorpay_credentials", {
                    "key_id": rk_id,
                    "key_secret_enc": _payment_cipher(bot_token).encrypt(rk_sec.encode()).decode(),
                })
                updated.append("razorpay_credentials")
            _log_admin(mongo_db, uid, "Updated payment settings", ", ".join(updated) or "none")
            _json_response(handler, 200, {"ok": True, "updated": updated, "payment": _payment_creds_summary(mongo_db, bot_token)})
            return True

        # ── 13. Export Database Backup (Super Admin only) ───────────────
        if raw_path == "/api/admin/export" and method in ("GET", "HEAD"):
            if not require_super():
                return True
            snapshot = {}
            cols = [
                "users", "products", "plans", "keys", "purchases",
                "fund_requests", "tickets", "admin_logs", "settings",
                "promo_codes", "redeemed_promos", "counters",
                "orders", "verification_logs",
            ]
            for col in cols:
                snapshot[col] = list(mongo_db[col].find({}))
            raw_bytes = bson_dumps(snapshot, indent=2).encode("utf-8")
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            handler.send_header("Content-Disposition", f'attachment; filename="hackstore_backup_{ts}.json"')
            handler.send_header("Content-Length", str(len(raw_bytes)))
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            if method != "HEAD":
                handler.wfile.write(raw_bytes)
            _log_admin(mongo_db, uid, "Exported DB backup", f"{len(raw_bytes)} bytes")
            return True

        _json_response(handler, 404, {"ok": False, "error": "Unknown admin endpoint."})
        return True
    except Exception as exc:
        logger.exception("Admin API error on %s %s: %s", method, raw_path, type(exc).__name__)
        _json_response(handler, 500, {"ok": False, "error": "Internal server error."})
        return True
