#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP API & static asset handler for the Hack Store Telegram Mini App.

Runs inside the existing ThreadingHTTPServer (HealthServer) with synchronous
PyMongo calls so there are zero cross-event-loop issues and zero extra servers.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import html
import json
import logging
import mimetypes
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qsl, parse_qs, quote, unquote

import requests
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

import razorpay_checkout
import panel_api_client
import mini_app_admin_api

logger = logging.getLogger(__name__)

STATIC_DIR = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static"))
EMOJI_DISK_CACHE_DIR = os.path.join(tempfile.gettempdir(), "hack_store_emoji_cache")
MAX_JSON_BODY_BYTES = 64 * 1024
INIT_DATA_MAX_AGE_SECONDS = 86400  # 24 hours
DEFAULT_MIN_TOPUP_PAISE = 1000     # Rs. 10
DEFAULT_MAX_TOPUP_PAISE = 5000000  # Rs. 50,000
MAX_CUSTOM_EMOJI_BYTES = 768 * 1024
MAX_CUSTOM_EMOJI_CACHE = 120
NEGATIVE_EMOJI_CACHE_TTL = 180.0
EMOJI_ALLOWLIST_TTL = 30.0
_EMOJI_ID_RE = re.compile(r"^\d{5,24}$")
_TG_EMOJI_ID_FIND_RE = re.compile(
    r'<tg-emoji\b[^>]*\bemoji-id\s*=\s*["\']?(\d{5,24})["\']?[^>]*>(.*?)</tg-emoji>',
    re.I | re.S,
)
_DIVIDER_LINE_EMOJI_ID = "5370897861103854382"
_REPEATED_RULE_RE = re.compile(r"(?:[〰️━─═\-_]{4,}|(?:\u200b\s*){3,})")
_ANCHOR_RE = re.compile(
    r'<a\b[^>]*\bhref\s*=\s*["\'](https?://[^"\'\s<>]+)["\'][^>]*>(.*?)</a>',
    re.I | re.S,
)
_SPOILER_RE = re.compile(r"<tg-spoiler\b[^>]*>(.*?)</tg-spoiler>", re.I | re.S)
_BLOCKQUOTE_OPEN_RE = re.compile(r"<blockquote\b[^>]*>", re.I)

_EMOJI_CACHE_LOCK = threading.Lock()
_EMOJI_CACHE: Dict[str, Tuple[str, bytes, str]] = {}  # id -> (format, bytes, content_type)
_EMOJI_GZ_CACHE: Dict[str, bytes] = {}                # id -> pre-gzipped payload for .tgs JSON
_EMOJI_THUMB_CACHE: Dict[str, Tuple[str, bytes, str]] = {}  # id -> webp thumb fallback
_EMOJI_NEG_CACHE: Dict[str, float] = {}             # id -> monotonic expiry
_EMOJI_ALLOWLIST_CACHE: Tuple[float, Set[str]] = (0.0, set())
_TG_FILE_PATH_CACHE: Dict[str, Tuple[float, str, str]] = {}  # file_id -> (expires_at, file_path, content_type)
_TG_FILE_PATH_TTL = 2700.0  # 45 minutes (Telegram file_path valid ~1h)
_STATIC_CACHE_LOCK = threading.Lock()
_STATIC_CACHE: Dict[str, Tuple[float, int, bytes, Optional[bytes], str, str]] = {}  # target -> (mtime, size, raw, gz, mime, etag)
_TG_SESSION = requests.Session()
_TG_SESSION.headers.update({"User-Agent": "HackStoreMiniApp/1.0"})


def clear_emoji_caches():
    """Clear in-memory custom emoji, file path, and allowlist caches."""
    global _EMOJI_ALLOWLIST_CACHE
    with _EMOJI_CACHE_LOCK:
        _EMOJI_CACHE.clear()
        _EMOJI_GZ_CACHE.clear()
        _EMOJI_THUMB_CACHE.clear()
        _EMOJI_NEG_CACHE.clear()
        _TG_FILE_PATH_CACHE.clear()
        _EMOJI_ALLOWLIST_CACHE = (0.0, set())


# ── Fast In-Memory Response & Auth Caches (keyed by id(mongo_db)) ────────────
_PERF_LOCK = threading.Lock()
_SETTINGS_SNAP_CACHE: Dict[int, Tuple[float, Dict[str, Any]]] = {}
_BOOTSTRAP_CACHE: Dict[int, Tuple[float, Dict[str, Any]]] = {}
_PRODUCTS_SNAP_CACHE: Dict[int, Tuple[float, List[Dict[str, Any]]]] = {}
_LEADERBOARD_CACHE: Dict[int, Tuple[float, List[Dict[str, Any]]]] = {}
_INIT_DATA_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_USER_TOUCH_CACHE: Dict[Tuple[int, int], float] = {}


def invalidate_store_caches(mongo_db=None):
    """Immediately drop cached public store snapshots after any write."""
    with _PERF_LOCK:
        if mongo_db is None:
            _SETTINGS_SNAP_CACHE.clear()
            _BOOTSTRAP_CACHE.clear()
            _PRODUCTS_SNAP_CACHE.clear()
            _LEADERBOARD_CACHE.clear()
        else:
            key = id(mongo_db)
            _SETTINGS_SNAP_CACHE.pop(key, None)
            _BOOTSTRAP_CACHE.pop(key, None)
            _PRODUCTS_SNAP_CACHE.pop(key, None)
            _LEADERBOARD_CACHE.pop(key, None)


def _get_all_settings_cached(mongo_db, ttl: float = 15.0) -> Dict[str, Any]:
    key = id(mongo_db)
    now = time.monotonic()
    with _PERF_LOCK:
        hit = _SETTINGS_SNAP_CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    snap: Dict[str, Any] = {}
    try:
        for doc in mongo_db.settings.find({}):
            if "_id" in doc:
                snap[str(doc["_id"])] = doc.get("value")
    except Exception:
        return {}
    with _PERF_LOCK:
        _SETTINGS_SNAP_CACHE[key] = (now + ttl, snap)
    return snap

CATEGORY_LABELS = {
    "root": "Root Only",
    "nonroot": "Non-Root Only",
    "ios": "iOS / iPad",
    "pc": "PC / Emulator",
    "both": "All Devices",
}

_TG_EMOJI_RE = re.compile(r"<tg-emoji[^>]*>(.*?)</tg-emoji>", re.I | re.S)
_BR_RE = re.compile(r"<br\s*/?>", re.I)
_ALLOWED_TAG_RE = re.compile(r"</?(b|strong|i|em|u|s|del|code|pre|blockquote)\b[^>]*>", re.I)
_ANY_TAG_RE = re.compile(r"<[^>]+>")


def _normalize_category(raw: Optional[str]) -> str:
    val = str(raw or "").strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    if val == "root":
        return "root"
    if val == "nonroot":
        return "nonroot"
    if val in ("ios", "iphone", "ipad", "apple"):
        return "ios"
    if val in ("pc", "windows", "desktop", "emulator"):
        return "pc"
    if val == "both":
        return "both"
    return "all"


def _is_http_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    low = value.strip().lower()
    return low.startswith("https://") or low.startswith("http://")


def _clean_html_to_text(raw: Any) -> str:
    text = str(raw or "")
    text = _TG_EMOJI_ID_FIND_RE.sub(
        lambda m: "" if m.group(1) == _DIVIDER_LINE_EMOJI_ID else m.group(2),
        text,
    )
    text = _TG_EMOJI_RE.sub(lambda m: m.group(1), text)
    text = _BR_RE.sub("\n", text)
    text = _ANY_TAG_RE.sub("", text)
    text = html.unescape(text)
    text = text.replace("\u200b", "")
    text = _REPEATED_RULE_RE.sub("\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _make_short_preview(raw: Any, prod_name: str = "") -> str:
    """Create a clean 1-2 line card preview without divider lines or redundant titles."""
    plain = _clean_html_to_text(raw)
    name_norm = re.sub(r"[\W_]+", "", (prod_name or "").lower())
    lines = []
    for ln in plain.splitlines():
        clean = re.sub(r"\s+", " ", ln).strip()
        if not clean:
            continue
        # Strip leading decorative emojis/symbols before checking for duplicate titles
        stripped = re.sub(r"^[^\w\d]+", "", clean).strip()
        stripped_norm = re.sub(r"[\W_]+", "", stripped.lower())
        if len(stripped_norm) < 3:
            continue
        if name_norm and (
            stripped_norm == name_norm
            or (stripped_norm.startswith(name_norm) and len(stripped_norm) <= len(name_norm) + 14)
        ):
            continue
        if re.search(r"\[\s*(non[- ]?root|root|ios|pc)\s*\]", clean, flags=re.I) and len(clean) < 60:
            continue
        # Remove scattered emoji characters from compact row subtitle so text reads crisply
        text_only = re.sub(r"[^\x20-\x7E\u0900-\u097F₹•·–—]+", " ", clean)
        text_only = re.sub(r"\s+", " ", text_only).strip(" ·•-")
        if len(re.sub(r"[\W_]+", "", text_only)) < 3:
            continue
        lines.append(text_only)
        if len(" · ".join(lines)) >= 110:
            break
    joined = " · ".join(lines) if lines else plain.replace("\n", " ")
    return joined[:150].strip()


def sanitize_description_html(raw: Any) -> str:
    """Convert Telegram HTML description into crisp, safe Mini App HTML.

    Preserves Telegram custom emojis (``<span class="tg-ce">``), collapses
    repeated divider emojis into clean CSS rules, styles ``<blockquote>`` and
    ``<tg-spoiler>`` natively, and keeps safe links/formatting while escaping
    everything else.
    """
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u200b", "")
    # Collapse 4+ consecutive Telegram divider emojis into a single clean rule marker
    text = re.sub(
        rf'(?:<tg-emoji\b[^>]*emoji-id=["\']?{_DIVIDER_LINE_EMOJI_ID}["\']?[^>]*>.*?</tg-emoji>\s*){{3,}}',
        "\n\x00RULE\x00\n",
        text,
        flags=re.I | re.S,
    )
    text = _REPEATED_RULE_RE.sub("\n\x00RULE\x00\n", text)

    tokens: List[Tuple[str, str]] = []

    def _stash_raw(safe_html: str) -> str:
        idx = len(tokens)
        marker = f"\x00TK{idx}\x00"
        tokens.append((marker, safe_html))
        return marker

    def _stash_tg_emoji(match: re.Match) -> str:
        eid = match.group(1)
        if eid == _DIVIDER_LINE_EMOJI_ID:
            return ""
        fallback_raw = _ANY_TAG_RE.sub("", html.unescape(match.group(2) or "")).strip()[:8] or "✨"
        safe_fb = html.escape(fallback_raw, quote=True)
        # Render empty shimmer placeholder so normal Unicode emoji never flashes before the real Telegram sticker.
        return _stash_raw(
            f'<span class="tg-ce tg-ce-loading" data-emoji-id="{eid}" data-fallback="{safe_fb}" aria-hidden="true"></span>'
        )

    def _stash_anchor(match: re.Match) -> str:
        url = html.escape(match.group(1).strip(), quote=True)
        inner = _ANY_TAG_RE.sub("", html.unescape(match.group(2) or "")).strip()
        label = html.escape(inner or match.group(1).strip(), quote=True)
        return _stash_raw(f'<a class="desc-link" href="{url}" target="_blank" rel="noopener noreferrer">{label}</a>')

    def _stash_spoiler(match: re.Match) -> str:
        inner = html.escape(_ANY_TAG_RE.sub("", html.unescape(match.group(1) or "")), quote=True)
        return _stash_raw(f'<span class="desc-spoiler" data-toggle-spoiler="1">{inner}</span>')

    def _stash_tag(match: re.Match) -> str:
        full = match.group(0)
        tag = match.group(1).lower()
        is_close = full.lstrip().startswith("</")
        if tag == "blockquote":
            return _stash_raw("</blockquote>" if is_close else '<blockquote class="desc-quote">')
        return _stash_raw(f"</{tag}>" if is_close else f"<{tag}>")

    text = _TG_EMOJI_ID_FIND_RE.sub(_stash_tg_emoji, text)
    text = _TG_EMOJI_RE.sub(lambda m: m.group(1), text)
    text = _ANCHOR_RE.sub(_stash_anchor, text)
    text = _SPOILER_RE.sub(_stash_spoiler, text)
    text = _BR_RE.sub("\n", text)
    text = _ALLOWED_TAG_RE.sub(_stash_tag, text)
    text = _ANY_TAG_RE.sub("", text)
    text = html.unescape(text)
    escaped = html.escape(text, quote=True)
    for marker, safe_tag in tokens:
        escaped = escaped.replace(html.escape(marker, quote=True), safe_tag).replace(marker, safe_tag)

    # Restore clean rule markers and remove ugly stacked blank lines around blocks
    escaped = escaped.replace("\x00RULE\x00", '<hr class="desc-rule">')
    escaped = re.sub(r"\n{3,}", "\n\n", escaped)
    out = escaped.replace("\n", "<br>")
    out = re.sub(r"(?:<br>\s*)+(<blockquote\b|<hr\b)", r"\1", out)
    out = re.sub(r"(</blockquote>|<hr class=\"desc-rule\">)(?:\s*<br>)+", r"\1", out)
    out = re.sub(r"^(?:<br>|\s|<hr class=\"desc-rule\">)+", "", out)
    out = re.sub(r"(?:<br>|\s|<hr class=\"desc-rule\">)+$", "", out)
    out = re.sub(r'(?:<hr class="desc-rule">\s*){2,}', '<hr class="desc-rule">', out)
    return out


def _collect_allowed_emoji_ids(
    mongo_db,
    custom_emojis: Optional[Dict[str, Tuple[str, str]]] = None,
) -> Set[str]:
    """Build a short-lived allowlist of Telegram custom emoji IDs used in this store."""
    global _EMOJI_ALLOWLIST_CACHE
    now = time.monotonic()
    with _EMOJI_CACHE_LOCK:
        cached_at, cached_set = _EMOJI_ALLOWLIST_CACHE
        if cached_set and (now - cached_at) < EMOJI_ALLOWLIST_TTL:
            return cached_set

    ids: Set[str] = set()
    if isinstance(custom_emojis, dict):
        for pair in custom_emojis.values():
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                eid = str(pair[1] or "").strip()
                if _EMOJI_ID_RE.match(eid):
                    ids.add(eid)

    try:
        for p in mongo_db.products.find({}, {"emoji_id": 1, "description": 1}):
            eid = str(p.get("emoji_id") or "").strip()
            if _EMOJI_ID_RE.match(eid):
                ids.add(eid)
            desc = str(p.get("description") or "")
            for m in _TG_EMOJI_ID_FIND_RE.finditer(desc):
                ids.add(m.group(1))
    except Exception:
        pass

    try:
        for s in mongo_db.settings.find({}, {"value": 1}):
            val = s.get("value")
            if isinstance(val, str) and "<tg-emoji" in val:
                for m in _TG_EMOJI_ID_FIND_RE.finditer(val):
                    ids.add(m.group(1))
    except Exception:
        pass

    with _EMOJI_CACHE_LOCK:
        _EMOJI_ALLOWLIST_CACHE = (now, ids)
    return ids


def _fetch_tg_json(url: str, timeout: float = 8.0) -> Optional[Dict[str, Any]]:
    resp = _TG_SESSION.get(url, timeout=timeout)
    if resp.status_code != 200:
        return None
    data = resp.json()
    return data if isinstance(data, dict) else None


def _fetch_tg_bytes(url: str, max_bytes: int = MAX_CUSTOM_EMOJI_BYTES, timeout: float = 10.0) -> Optional[bytes]:
    resp = _TG_SESSION.get(url, timeout=timeout)
    if resp.status_code != 200:
        return None
    raw = resp.content
    if not raw or len(raw) > max_bytes:
        return None
    return raw


def _disk_cache_paths(emoji_id: str) -> List[str]:
    if not _EMOJI_ID_RE.match(emoji_id):
        return []
    return [
        os.path.join(EMOJI_DISK_CACHE_DIR, f"{emoji_id}.{ext}")
        for ext in ("tgs.json", "webm", "webp", "png")
    ]


def _load_disk_emoji(emoji_id: str) -> Optional[Tuple[str, bytes, str]]:
    for path in _disk_cache_paths(emoji_id):
        if os.path.isfile(path):
            try:
                with open(path, "rb") as fh:
                    raw = fh.read()
                if not raw:
                    continue
                if path.endswith(".tgs.json"):
                    return "tgs", raw, "application/json; charset=utf-8"
                if path.endswith(".webm"):
                    return "webm", raw, "video/webm"
                if path.endswith(".png"):
                    return "png", raw, "image/png"
                return "webp", raw, "image/webp"
            except Exception:
                continue
    return None


def _store_emoji_cache(emoji_id: str, fmt: str, data: bytes, content_type: str, *, persist: bool = True):
    with _EMOJI_CACHE_LOCK:
        if len(_EMOJI_CACHE) >= MAX_CUSTOM_EMOJI_CACHE and emoji_id not in _EMOJI_CACHE:
            oldest = next(iter(_EMOJI_CACHE))
            _EMOJI_CACHE.pop(oldest, None)
            _EMOJI_GZ_CACHE.pop(oldest, None)
        _EMOJI_CACHE[emoji_id] = (fmt, data, content_type)
        if fmt == "tgs" and len(data) >= 256:
            try:
                _EMOJI_GZ_CACHE[emoji_id] = gzip.compress(data, compresslevel=6)
            except Exception:
                _EMOJI_GZ_CACHE.pop(emoji_id, None)
        else:
            _EMOJI_GZ_CACHE.pop(emoji_id, None)
        _EMOJI_NEG_CACHE.pop(emoji_id, None)
    if persist and _EMOJI_ID_RE.match(emoji_id):
        try:
            os.makedirs(EMOJI_DISK_CACHE_DIR, exist_ok=True)
            ext = {"tgs": "tgs.json", "webm": "webm", "png": "png"}.get(fmt, "webp")
            target = os.path.join(EMOJI_DISK_CACHE_DIR, f"{emoji_id}.{ext}")
            tmp = target + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, target)
        except Exception:
            pass


def _download_sticker_asset(sticker: Dict[str, Any], bot_token: str) -> Optional[Tuple[str, bytes, str]]:
    """Download one Telegram Sticker object into (fmt, bytes, content_type)."""
    base_api = f"https://api.telegram.org/bot{bot_token}"
    file_id = sticker.get("file_id")
    if not file_id:
        return None
    is_video = bool(sticker.get("is_video"))
    is_animated = bool(sticker.get("is_animated"))

    file_res = _fetch_tg_json(f"{base_api}/getFile?file_id={quote(str(file_id))}")
    file_path = ((file_res or {}).get("result") or {}).get("file_path") if (file_res or {}).get("ok") else None
    if not file_path:
        return None

    raw = _fetch_tg_bytes(f"https://api.telegram.org/file/bot{bot_token}/{quote(str(file_path))}")
    if not raw:
        return None

    low_path = str(file_path).lower()
    if is_video or low_path.endswith(".webm"):
        return "webm", raw, "video/webm"
    if is_animated or low_path.endswith(".tgs"):
        try:
            payload = gzip.decompress(raw)
            if len(payload) > MAX_CUSTOM_EMOJI_BYTES * 2:
                raise ValueError("Decompressed Lottie too large")
            return "tgs", payload, "application/json; charset=utf-8"
        except Exception:
            thumb_id = ((sticker.get("thumbnail") or sticker.get("thumb") or {}).get("file_id"))
            if not thumb_id:
                return None
            t_res = _fetch_tg_json(f"{base_api}/getFile?file_id={quote(str(thumb_id))}")
            t_path = ((t_res or {}).get("result") or {}).get("file_path") if (t_res or {}).get("ok") else None
            if not t_path:
                return None
            t_bytes = _fetch_tg_bytes(f"https://api.telegram.org/file/bot{bot_token}/{quote(str(t_path))}")
            return ("webp", t_bytes, "image/webp") if t_bytes else None

    fmt = "png" if low_path.endswith(".png") else "webp"
    ct = "image/png" if fmt == "png" else "image/webp"
    return fmt, raw, ct


def _fetch_custom_emoji_asset(
    emoji_id: str,
    bot_token: str,
    *,
    sticker_fetcher: Optional[Callable[[List[str]], Dict[str, Any]]] = None,
) -> Optional[Tuple[str, bytes, str]]:
    """Fetch & cache one Telegram custom emoji sticker without exposing BOT_TOKEN."""
    if not _EMOJI_ID_RE.match(emoji_id) or not bot_token:
        return None
    now = time.monotonic()
    with _EMOJI_CACHE_LOCK:
        hit = _EMOJI_CACHE.get(emoji_id)
        if hit:
            return hit
        neg_exp = _EMOJI_NEG_CACHE.get(emoji_id)
        if neg_exp and neg_exp > now:
            return None

    if sticker_fetcher is None:
        disk_hit = _load_disk_emoji(emoji_id)
        if disk_hit:
            _store_emoji_cache(emoji_id, disk_hit[0], disk_hit[1], disk_hit[2], persist=False)
            return disk_hit

    try:
        if sticker_fetcher is not None:
            result = sticker_fetcher([emoji_id]).get(emoji_id)
            if result:
                fmt, raw, ct = result
                _store_emoji_cache(emoji_id, fmt, raw, ct, persist=False)
                return fmt, raw, ct
            with _EMOJI_CACHE_LOCK:
                _EMOJI_NEG_CACHE[emoji_id] = now + NEGATIVE_EMOJI_CACHE_TTL
            return None

        base_api = f"https://api.telegram.org/bot{bot_token}"
        ids_param = quote(json.dumps([emoji_id]))
        res = _fetch_tg_json(f"{base_api}/getCustomEmojiStickers?custom_emoji_ids={ids_param}")
        stickers = (res or {}).get("result") if (res or {}).get("ok") else None
        if not isinstance(stickers, list) or not stickers:
            raise ValueError("Sticker not found")
        asset = _download_sticker_asset(stickers[0], bot_token)
        if not asset:
            raise ValueError("Download failed")
        _store_emoji_cache(emoji_id, asset[0], asset[1], asset[2])
        return asset
    except Exception as exc:
        logger.debug("Custom emoji fetch skipped (%s).", type(exc).__name__)
        with _EMOJI_CACHE_LOCK:
            _EMOJI_NEG_CACHE[emoji_id] = now + NEGATIVE_EMOJI_CACHE_TTL
        return None


def _warm_custom_emoji_batch(emoji_ids: List[str], bot_token: str) -> Dict[str, str]:
    """Batch-resolve Telegram custom emoji stickers in parallel (1 lookup + 8 workers)."""
    clean = list(dict.fromkeys(e for e in emoji_ids if _EMOJI_ID_RE.match(e)))[:48]
    formats: Dict[str, str] = {}
    missing: List[str] = []
    now = time.monotonic()

    for eid in clean:
        with _EMOJI_CACHE_LOCK:
            hit = _EMOJI_CACHE.get(eid)
            neg_exp = _EMOJI_NEG_CACHE.get(eid) or 0
        if hit:
            formats[eid] = hit[0]
            continue
        disk_hit = _load_disk_emoji(eid)
        if disk_hit:
            _store_emoji_cache(eid, disk_hit[0], disk_hit[1], disk_hit[2], persist=False)
            formats[eid] = disk_hit[0]
            continue
        if neg_exp <= now:
            missing.append(eid)

    if not missing or not bot_token:
        return formats

    try:
        base_api = f"https://api.telegram.org/bot{bot_token}"
        ids_param = quote(json.dumps(missing))
        res = _fetch_tg_json(f"{base_api}/getCustomEmojiStickers?custom_emoji_ids={ids_param}", timeout=8.0)
        stickers = (res or {}).get("result") if (res or {}).get("ok") else None
        if not isinstance(stickers, list):
            return formats

        def _worker(st: Dict[str, Any]) -> Tuple[str, Optional[str]]:
            eid = str(st.get("custom_emoji_id") or "")
            if not _EMOJI_ID_RE.match(eid):
                return eid, None
            asset = _download_sticker_asset(st, bot_token)
            if not asset:
                return eid, None
            _store_emoji_cache(eid, asset[0], asset[1], asset[2])
            return eid, asset[0]

        found: Set[str] = set()
        with ThreadPoolExecutor(max_workers=4) as pool:
            for eid, fmt in pool.map(_worker, stickers):
                if eid:
                    found.add(eid)
                if eid and fmt:
                    formats[eid] = fmt

        with _EMOJI_CACHE_LOCK:
            for eid in missing:
                if eid not in found:
                    _EMOJI_NEG_CACHE[eid] = now + NEGATIVE_EMOJI_CACHE_TTL
    except Exception as exc:
        logger.debug("Custom emoji batch skipped (%s).", type(exc).__name__)
    return formats


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    *,
    max_age_seconds: int = INIT_DATA_MAX_AGE_SECONDS,
    now_ts: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Verify Telegram WebApp initData HMAC-SHA256 signature.

    Returns the parsed user dict (plus ``auth_date``) on success, or ``None``
    if the header is missing, malformed, tampered with, or expired.
    """
    if not init_data or not bot_token or not isinstance(init_data, str):
        return None
    if len(init_data) > 8192:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=False)
    except Exception:
        return None
    if not pairs:
        return None

    data: Dict[str, str] = {}
    received_hash = ""
    for k, v in pairs:
        if k == "hash":
            received_hash = v
        else:
            data[k] = v

    if not received_hash or not re.fullmatch(r"[0-9a-fA-F]{64}", received_hash):
        return None

    data_check_string = "\n".join(f"{k}={data[k]}" for k in sorted(data.keys()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(expected_hash.lower(), received_hash.lower()):
        return None

    auth_date_raw = data.get("auth_date", "")
    try:
        auth_date = int(auth_date_raw)
    except (TypeError, ValueError):
        return None

    current = int(time.time()) if now_ts is None else int(now_ts)
    if auth_date > current + 300:
        return None
    if max_age_seconds > 0 and (current - auth_date) > max_age_seconds:
        return None

    user_raw = data.get("user")
    if not user_raw:
        return None
    try:
        user_obj = json.loads(user_raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(user_obj, dict):
        return None
    try:
        uid = int(user_obj.get("id"))
    except (TypeError, ValueError):
        return None
    if uid <= 0:
        return None

    auth_key = hashlib.sha256(init_data.encode("utf-8")).hexdigest()[:32]
    if now_ts is None:
        now_m = time.monotonic()
        with _PERF_LOCK:
            hit = _INIT_DATA_CACHE.get(auth_key)
            if hit and hit[0] > now_m:
                return dict(hit[1])

    parsed_user = {
        "id": uid,
        "first_name": str(user_obj.get("first_name") or "")[:128],
        "last_name": str(user_obj.get("last_name") or "")[:128],
        "username": str(user_obj.get("username") or "").lstrip("@")[:64],
        "photo_url": str(user_obj.get("photo_url") or "") if _is_http_url(user_obj.get("photo_url")) else "",
        "auth_date": auth_date,
    }
    if now_ts is None:
        with _PERF_LOCK:
            if len(_INIT_DATA_CACHE) > 256:
                _INIT_DATA_CACHE.clear()
            _INIT_DATA_CACHE[auth_key] = (time.monotonic() + 60.0, dict(parsed_user))
    return parsed_user


def _json_response(handler, status: int, payload: Dict[str, Any], cache_control: str = "no-store"):
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    accept_enc = str(handler.headers.get("Accept-Encoding") or "").lower()
    use_gz = "gzip" in accept_enc and len(raw) >= 1024
    body = gzip.compress(raw, compresslevel=5) if use_gz else raw
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    if use_gz:
        handler.send_header("Content-Encoding", "gzip")
        handler.send_header("Vary", "Accept-Encoding")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", cache_control)
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


def _etag_matches(handler, etag: str) -> bool:
    inm = str(handler.headers.get("If-None-Match") or "").strip()
    if not inm:
        return False
    if inm == "*":
        return True
    tags = [t.strip() for t in inm.split(",")]
    return etag in tags or f"W/{etag}" in tags


def _bytes_response(
    handler,
    status: int,
    body: bytes,
    content_type: str,
    cache_control: str = "no-store",
    *,
    etag: Optional[str] = None,
    content_encoding: Optional[str] = None,
    vary: Optional[str] = None,
):
    if etag and status == 200 and _etag_matches(handler, etag):
        handler.send_response(304)
        handler.send_header("ETag", etag)
        handler.send_header("Cache-Control", cache_control)
        if vary:
            handler.send_header("Vary", vary)
        handler.end_headers()
        return
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    if content_encoding:
        handler.send_header("Content-Encoding", content_encoding)
    if vary:
        handler.send_header("Vary", vary)
    if etag:
        handler.send_header("ETag", etag)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", cache_control)
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


def _read_json_body(handler) -> Optional[Dict[str, Any]]:
    raw_len = handler.headers.get("Content-Length")
    if not raw_len:
        return {}
    try:
        length = int(raw_len)
    except ValueError:
        return None
    if length < 0 or length > MAX_JSON_BODY_BYTES:
        return None
    if length == 0:
        return {}
    try:
        raw = handler.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _get_setting_sync(mongo_db, key: str, default: Any = "") -> Any:
    doc = mongo_db.settings.find_one({"_id": key})
    if doc and doc.get("value") is not None:
        return doc["value"]
    return default


def _is_active_reseller_sync(mongo_db, user_id: int) -> Tuple[bool, float]:
    user = mongo_db.users.find_one({"_id": user_id})
    if not user or not user.get("is_reseller"):
        return False, 0.0
    expiry_str = user.get("reseller_expiry")
    if not expiry_str:
        return False, 0.0
    try:
        expiry = datetime.fromisoformat(str(expiry_str))
        if datetime.now() < expiry:
            return True, max(0.0, min(95.0, float(user.get("reseller_discount", 0.0))))
    except Exception:
        return False, 0.0
    return False, 0.0


def _ensure_user_sync(mongo_db, auth_user: Dict[str, Any]) -> Dict[str, Any]:
    uid = auth_user["id"]
    now_m = time.monotonic()
    touch_key = (id(mongo_db), uid)
    with _PERF_LOCK:
        last_touch = _USER_TOUCH_CACHE.get(touch_key, 0.0)
    # Fast read path: skip writing last_active on every single tap (touch once every 60s!)
    if now_m - last_touch < 60.0:
        existing = mongo_db.users.find_one({"_id": uid})
        if existing:
            return existing
    now_iso = datetime.now().isoformat()
    first_name = auth_user.get("first_name") or "User"
    username = auth_user.get("username") or ""
    mongo_db.users.update_one(
        {"_id": uid},
        {
            "$set": {
                "user_id": uid,
                "chat_id": uid,
                "username": username,
                "first_name": first_name,
                "last_active": now_iso,
            },
            "$setOnInsert": {
                "_id": uid,
                "joined_date": now_iso,
                "balance": 0,
                "is_banned": 0,
                "verified": 1,
                "total_spent": 0,
                "referrer_id": None,
                "total_referrals": 0,
                "referral_earnings": 0,
            },
        },
        upsert=True,
    )
    with _PERF_LOCK:
        if len(_USER_TOUCH_CACHE) > 2000:
            _USER_TOUCH_CACHE.clear()
        _USER_TOUCH_CACHE[touch_key] = now_m
    doc = mongo_db.users.find_one({"_id": uid}) or {}
    return doc


def _support_url(support_user: str) -> str:
    raw = str(support_user or "").strip()
    if not raw:
        return ""
    if _is_http_url(raw):
        return raw
    handle = raw.lstrip("@")
    if re.fullmatch(r"[A-Za-z0-9_]{3,64}", handle):
        return f"https://t.me/{handle}"
    return ""


def _mini_app_direct_url(bot_username: str) -> str:
    env_url = os.environ.get("MINI_APP_DIRECT_URL", "").strip()
    if _is_http_url(env_url):
        return env_url
    clean_uname = str(bot_username or "").lstrip("@").strip()
    if re.fullmatch(r"[A-Za-z0-9_]{3,64}", clean_uname):
        return f"https://t.me/{clean_uname}/app"
    return "https://t.me/IRFAN_PANEL_STORE_BOT/app"


def _notify_admins_ticket_sync(
    mongo_db,
    bot_token: str,
    admin_ids: List[int],
    *,
    ticket_id: int,
    auth_user: Dict[str, Any],
    message: str,
):
    """Send & auto-pin a rich Telegram ticket alert to all admins from Mini App."""
    if not bot_token or not admin_ids:
        return
    uid = int(auth_user["id"])
    full_name = " ".join(p for p in (auth_user.get("first_name"), auth_user.get("last_name")) if p).strip() or "User"
    uname = str(auth_user.get("username") or "").lstrip("@")
    uname_display = f"@{html.escape(uname)}" if uname else "No username"
    profile_url = f"https://t.me/{uname}" if uname else f"tg://user?id={uid}"
    when_str = datetime.now().strftime("%d %b %Y, %I:%M %p")
    text = (
        f"<blockquote><b>🎫 NEW SUPPORT TICKET #{ticket_id}</b>\n"
        f"<b>Source:</b> Mini App · {when_str}</blockquote>\n\n"
        f"<b>From:</b> {html.escape(full_name)} ({uname_display})\n"
        f"<b>User ID:</b> <code>{uid}</code>\n\n"
        f"<b>Message:</b>\n<blockquote>{html.escape(message)}</blockquote>"
    )
    markup = {
        "inline_keyboard": [
            [{"text": "Reply & Close", "callback_data": f"adm_tkt_{ticket_id}", "style": "success"}],
            [
                {"text": "View Profile", "url": profile_url, "style": "primary"},
                {"text": "User Info", "callback_data": f"adm_uinfo_{uid}"},
            ],
            [{"text": "Copy ID", "copy_text": {"text": str(uid)}}],
        ]
    }
    base_api = f"https://api.telegram.org/bot{bot_token}"
    pins = []
    for admin_id in admin_ids:
        try:
            resp = _TG_SESSION.post(
                f"{base_api}/sendMessage",
                json={
                    "chat_id": int(admin_id),
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": markup,
                },
                timeout=6.0,
            )
            data = resp.json() if resp.status_code == 200 else {}
            msg_id = ((data.get("result") or {}).get("message_id")) if data.get("ok") else None
            if msg_id:
                try:
                    _TG_SESSION.post(
                        f"{base_api}/pinChatMessage",
                        json={"chat_id": int(admin_id), "message_id": int(msg_id), "disable_notification": True},
                        timeout=4.0,
                    )
                    pins.append({"chat_id": int(admin_id), "message_id": int(msg_id)})
                except Exception:
                    pass
        except Exception as exc:
            logger.debug("Mini App ticket notify skipped (%s).", type(exc).__name__)
    if pins:
        try:
            mongo_db.tickets.update_one({"_id": int(ticket_id)}, {"$set": {"admin_pins": pins}})
        except Exception:
            pass


def _guess_tg_media_mime(file_path: str, media_type: str = "") -> str:
    low = (file_path or "").lower()
    if low.endswith((".mp4", ".m4v", ".mov")) or low.startswith(("videos/", "animations/")):
        return "video/mp4"
    if low.endswith(".webm"):
        return "video/webm"
    if low.endswith(".gif"):
        return "image/gif"
    if low.endswith(".png"):
        return "image/png"
    if low.endswith(".webp"):
        return "image/webp"
    if low.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if media_type in ("video", "animation"):
        return "video/mp4"
    return "image/jpeg"


MEDIA_DISK_CACHE_DIR = os.path.join(tempfile.gettempdir(), "hack_store_media_cache")
MAX_MEDIA_CACHE_BYTES = int(os.environ.get("MAX_PROXY_MEDIA_BYTES", str(4 * 1024 * 1024)))
MAX_PROXY_VIDEO_BYTES = int(os.environ.get("MAX_PROXY_VIDEO_BYTES", str(2 * 1024 * 1024)))
ALLOW_RENDER_VIDEO_PROXY = os.environ.get("ALLOW_RENDER_VIDEO_PROXY", "0").strip().lower() in ("1", "true", "yes")
_MEDIA_CACHE_LOCK = threading.Lock()


def _media_cache_paths(file_id: str) -> Tuple[str, str]:
    digest = hashlib.sha256(str(file_id or "").encode("utf-8")).hexdigest()[:32]
    return (
        os.path.join(MEDIA_DISK_CACHE_DIR, f"{digest}.bin"),
        os.path.join(MEDIA_DISK_CACHE_DIR, f"{digest}.meta"),
    )


def _load_or_cache_tg_media(
    file_id: str,
    file_path: str,
    fallback_ct: str,
    bot_token: str,
    *,
    max_bytes: Optional[int] = None,
) -> Optional[Tuple[str, str]]:
    """Download Telegram media (bounded) to temp disk so we serve cached HTTP 206 Ranges without burning egress."""
    cap = max_bytes if max_bytes is not None else MAX_MEDIA_CACHE_BYTES
    bin_path, meta_path = _media_cache_paths(file_id)
    if os.path.isfile(bin_path) and os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as mf:
                ct = mf.read().strip() or fallback_ct
            sz = os.path.getsize(bin_path)
            if 0 < sz <= cap:
                return bin_path, ct
        except OSError:
            pass

    url = f"https://api.telegram.org/file/bot{bot_token}/{quote(file_path)}"
    try:
        with _TG_SESSION.get(url, stream=True, timeout=(6.0, 20.0)) as resp:
            if resp.status_code != 200:
                with _EMOJI_CACHE_LOCK:
                    _TG_FILE_PATH_CACHE.pop(str(file_id or "").strip(), None)
                return None
            ct_hdr = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if not ct_hdr or ct_hdr in ("application/octet-stream", "binary/octet-stream", "application/binary"):
                ct = fallback_ct
            elif ct_hdr == "video/quicktime":
                ct = "video/mp4"
            else:
                ct = ct_hdr
            cl_hdr = resp.headers.get("Content-Length")
            if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > cap:
                return None
            with _MEDIA_CACHE_LOCK:
                os.makedirs(MEDIA_DISK_CACHE_DIR, exist_ok=True)
                try:
                    bins = [
                        os.path.join(MEDIA_DISK_CACHE_DIR, f)
                        for f in os.listdir(MEDIA_DISK_CACHE_DIR)
                        if f.endswith(".bin")
                    ]
                    if len(bins) >= 12:
                        bins.sort(key=lambda p: os.path.getmtime(p))
                        for old in bins[: len(bins) - 10]:
                            try:
                                os.remove(old)
                                mp = old[:-4] + ".meta"
                                if os.path.exists(mp):
                                    os.remove(mp)
                            except OSError:
                                pass
                except OSError:
                    pass
                tmp_path = bin_path + f".{os.getpid()}.tmp"
                total = 0
                with open(tmp_path, "wb") as out:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > cap:
                            out.close()
                            try:
                                os.remove(tmp_path)
                            except OSError:
                                pass
                            return None
                        out.write(chunk)
                if total == 0:
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                    return None
                os.replace(tmp_path, bin_path)
                with open(meta_path, "w", encoding="utf-8") as mf:
                    mf.write(ct)
                return bin_path, ct
    except Exception as exc:
        logger.debug("Media cache download skipped (%s).", type(exc).__name__)
        return None


# ── Free-Tier Bandwidth & Abuse Guardrails ───────────────────────────────────
_GUARD_LOCK = threading.Lock()
_IP_MEDIA_HITS: Dict[str, List[float]] = {}
_EGRESS_DAY: str = ""
_EGRESS_BYTES_TODAY: int = 0
MAX_DAILY_PROXY_EGRESS_BYTES = int(float(os.environ.get("MAX_DAILY_PROXY_EGRESS_MB", "100")) * 1024 * 1024)
MAX_MEDIA_REQ_PER_MIN = int(os.environ.get("MAX_MEDIA_REQ_PER_MIN", "120"))


def _reset_egress_guard_for_tests():
    global _EGRESS_DAY, _EGRESS_BYTES_TODAY
    with _GUARD_LOCK:
        _IP_MEDIA_HITS.clear()
        _EGRESS_DAY = ""
        _EGRESS_BYTES_TODAY = 0


def _client_ip(handler) -> str:
    xff = str(handler.headers.get("X-Forwarded-For") or "").split(",", 1)[0].strip()
    if xff:
        return xff[:64]
    addr = getattr(handler, "client_address", None)
    return str(addr[0])[:64] if addr else "unknown"


def _allow_media_request(handler) -> Tuple[bool, str]:
    """Per-IP rate limit + hard daily proxy egress cap so Render Free 5GB/mo can never suspend."""
    global _EGRESS_DAY, _EGRESS_BYTES_TODAY
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    now = time.monotonic()
    ip = _client_ip(handler)
    with _GUARD_LOCK:
        if _EGRESS_DAY != today:
            _EGRESS_DAY = today
            _EGRESS_BYTES_TODAY = 0
        if _EGRESS_BYTES_TODAY >= MAX_DAILY_PROXY_EGRESS_BYTES:
            return False, "Daily Free-tier media limit reached. View media directly in Telegram."
        if len(_IP_MEDIA_HITS) > 1000:
            _IP_MEDIA_HITS.clear()
        hits = [t for t in _IP_MEDIA_HITS.get(ip, []) if now - t < 60.0]
        if len(hits) >= MAX_MEDIA_REQ_PER_MIN:
            _IP_MEDIA_HITS[ip] = hits
            return False, "Too many media requests. Please slow down."
        hits.append(now)
        _IP_MEDIA_HITS[ip] = hits
    return True, ""


def _record_proxy_egress(nbytes: int):
    global _EGRESS_DAY, _EGRESS_BYTES_TODAY
    if nbytes <= 0:
        return
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _GUARD_LOCK:
        if _EGRESS_DAY != today:
            _EGRESS_DAY = today
            _EGRESS_BYTES_TODAY = 0
        _EGRESS_BYTES_TODAY += int(nbytes)


def _serve_file_with_range(handler, file_path_on_disk: str, content_type: str, *, etag_seed: str = "") -> bool:
    """Serve a local file with RFC-7233 byte-range (206 Partial Content), ETag & 304 caching."""
    try:
        st = os.stat(file_path_on_disk)
        total_size = st.st_size
    except OSError:
        _json_response(handler, 404, {"ok": False, "error": "Media unavailable."})
        return True

    etag = f'"{hashlib.sha1(f"{etag_seed}:{total_size}".encode("utf-8")).hexdigest()[:16]}"'
    cache_hdr = "public, max-age=86400, stale-while-revalidate=604800"
    range_hdr = (handler.headers.get("Range") or "").strip()

    if not range_hdr and _etag_matches(handler, etag):
        handler.send_response(304)
        handler.send_header("ETag", etag)
        handler.send_header("Cache-Control", cache_hdr)
        handler.end_headers()
        return True

    start = 0
    end = total_size - 1
    status = 200
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_hdr)
    if m and total_size > 0:
        s_str, e_str = m.group(1), m.group(2)
        if s_str and e_str:
            start = int(s_str)
            end = min(int(e_str), total_size - 1)
        elif s_str:
            start = int(s_str)
            end = total_size - 1
        elif e_str:
            suffix = int(e_str)
            start = max(0, total_size - suffix)
            end = total_size - 1
        if start > end or start >= total_size:
            handler.send_response(416)
            handler.send_header("Content-Range", f"bytes */{total_size}")
            handler.send_header("Accept-Ranges", "bytes")
            handler.end_headers()
            return True
        status = 206

    length = max(0, end - start + 1)
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("ETag", etag)
    handler.send_header("Content-Length", str(length))
    if status == 206:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
    handler.send_header("Cache-Control", cache_hdr)
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()

    if handler.command.upper() != "HEAD" and length > 0:
        sent = 0
        try:
            with open(file_path_on_disk, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
                    sent += len(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        _record_proxy_egress(sent)
    return True


def _resolve_tg_file_path(file_id: str, bot_token: str, media_type: str = "") -> Optional[Tuple[str, str]]:
    """Resolve & cache a Telegram file_id -> (file_path, content_type) server-side."""
    fid = str(file_id or "").strip()
    if not fid or not bot_token or _is_http_url(fid) or len(fid) > 256:
        return None
    now = time.monotonic()
    with _EMOJI_CACHE_LOCK:
        hit = _TG_FILE_PATH_CACHE.get(fid)
        if hit and hit[0] > now:
            return hit[1], hit[2]
    try:
        res = _fetch_tg_json(f"https://api.telegram.org/bot{bot_token}/getFile?file_id={quote(fid)}", timeout=8.0)
        file_path = ((res or {}).get("result") or {}).get("file_path") if (res or {}).get("ok") else None
        if not file_path:
            return None
        ct = _guess_tg_media_mime(str(file_path), media_type=media_type)
        with _EMOJI_CACHE_LOCK:
            if len(_TG_FILE_PATH_CACHE) > 200:
                _TG_FILE_PATH_CACHE.pop(next(iter(_TG_FILE_PATH_CACHE)), None)
            _TG_FILE_PATH_CACHE[fid] = (now + _TG_FILE_PATH_TTL, str(file_path), ct)
        return str(file_path), ct
    except Exception as exc:
        logger.debug("Telegram getFile failed (%s).", type(exc).__name__)
        return None


def _stream_tg_media_response(handler, file_id: str, bot_token: str, media_type: str = "") -> bool:
    """Serve bounded cached Telegram media (photos/tiny clips). NEVER re-stream huge videos through Render!"""
    mtype_low = str(media_type or "").strip().lower()
    is_video = mtype_low in ("video", "animation")

    # Render Free egress guard: block unbounded inline video streaming by default.
    if is_video and not ALLOW_RENDER_VIDEO_PROXY:
        _json_response(handler, 413, {
            "ok": False,
            "code": "VIDEO_TOO_LARGE",
            "error": "Watch this video directly in Telegram (HD, zero buffering).",
        }, cache_control="public, max-age=3600")
        return True

    resolved = _resolve_tg_file_path(file_id, bot_token, media_type=media_type)
    if not resolved:
        _json_response(handler, 404, {"ok": False, "error": "Media unavailable."})
        return True
    file_path, fallback_ct = resolved
    is_video = is_video or fallback_ct.startswith("video/")
    cap = MAX_PROXY_VIDEO_BYTES if is_video else MAX_MEDIA_CACHE_BYTES

    if is_video and not ALLOW_RENDER_VIDEO_PROXY:
        _json_response(handler, 413, {
            "ok": False,
            "code": "VIDEO_TOO_LARGE",
            "error": "Watch this video directly in Telegram (HD, zero buffering).",
        }, cache_control="public, max-age=3600")
        return True

    cached = _load_or_cache_tg_media(file_id, file_path, fallback_ct, bot_token, max_bytes=cap)
    if cached:
        disk_path, ct = cached
        return _serve_file_with_range(handler, disk_path, ct, etag_seed=file_id)

    _json_response(handler, 413, {
        "ok": False,
        "code": "VIDEO_TOO_LARGE" if is_video else "MEDIA_TOO_LARGE",
        "error": "Media exceeds Free-tier proxy limit. Open in Telegram to view full quality.",
    }, cache_control="public, max-age=1800")
    return True


def _media_client_url(raw_value: Any, raw_type: Any, proxy_path: str) -> Tuple[str, str]:
    """Return (usable_url, normalized_type) for both HTTPS links and Telegram file_ids."""
    val = str(raw_value or "").strip()
    mtype = str(raw_type or "").strip().lower()
    if not val or val.lower() == "none":
        return "", ""
    if _is_http_url(val):
        if mtype == "link" or ("t.me/" in val.lower() and not re.search(r"\.(mp4|webm|mov|jpg|jpeg|png|webp|gif)(\?|$)", val.lower())):
            return val, mtype or "link"
        return val, mtype or ("video" if re.search(r"\.(mp4|webm|mov)(\?|$)", val.lower()) else "photo")
    # Telegram file_id → serve safely via our own Range-capable proxy!
    if mtype in ("photo", "video", "animation"):
        return proxy_path, mtype
    return proxy_path, "photo"


def _serialize_products_cached(mongo_db, category: str = "all", query: str = "", ttl: float = 10.0) -> List[Dict[str, Any]]:
    key = id(mongo_db)
    now = time.monotonic()
    with _PERF_LOCK:
        hit = _PRODUCTS_SNAP_CACHE.get(key)
        all_items = hit[1] if (hit and hit[0] > now) else None
    if all_items is None:
        all_items = _serialize_products_sync(mongo_db, category="all", query="")
        with _PERF_LOCK:
            _PRODUCTS_SNAP_CACHE[key] = (now + ttl, all_items)
    norm_cat = _normalize_category(category)
    q_low = (query or "").strip().lower()
    if norm_cat not in ("root", "nonroot", "ios", "pc") and not q_low:
        return all_items
    out = []
    for it in all_items:
        if norm_cat in ("root", "nonroot", "ios", "pc") and it["type"] not in (norm_cat, "both"):
            continue
        if q_low and q_low not in it["name"].lower() and q_low not in it["description_text"].lower() and q_low not in it["type"]:
            continue
        out.append(it)
    return out


def _serialize_products_sync(mongo_db, category: str = "all", query: str = "") -> List[Dict[str, Any]]:
    norm_cat = _normalize_category(category)
    find_q: Dict[str, Any] = {"is_active": 1}
    if norm_cat in ("root", "nonroot", "ios", "pc"):
        find_q["type"] = {"$in": [norm_cat, "both"]}

    products = list(mongo_db.products.find(find_q).sort("name", ASCENDING))
    if not products:
        return []

    prod_ids = [p["_id"] for p in products]
    plans_by_prod: Dict[int, List[Dict[str, Any]]] = {}
    all_plan_ids: List[int] = []
    for pl in mongo_db.plans.find({"product_id": {"$in": prod_ids}}).sort("price", ASCENDING):
        pid = int(pl["product_id"])
        plans_by_prod.setdefault(pid, []).append(pl)
        all_plan_ids.append(pl["_id"])

    stock_by_plan: Dict[int, int] = {}
    if all_plan_ids:
        agg = mongo_db.keys.aggregate([
            {"$match": {"plan_id": {"$in": all_plan_ids}, "is_sold": 0}},
            {"$group": {"_id": "$plan_id", "count": {"$sum": 1}}},
        ])
        for row in agg:
            stock_by_plan[int(row["_id"])] = int(row["count"])

    q_low = (query or "").strip().lower()
    out: List[Dict[str, Any]] = []
    for p in products:
        pid = int(p["_id"])
        p_type = _normalize_category(p.get("type") or "both")
        if p_type == "all":
            p_type = "both"
        name = str(p.get("name") or "Panel")
        desc_raw = str(p.get("description") or "")
        desc_text = _clean_html_to_text(desc_raw)

        if q_low and q_low not in name.lower() and q_low not in desc_text.lower() and q_low not in p_type:
            continue

        raw_plans = plans_by_prod.get(pid, [])
        plans_out = []
        total_stock = 0
        min_price = None
        for pl in raw_plans:
            pl_id = int(pl["_id"])
            price_paise = int(pl.get("price") or 0)
            cnt = stock_by_plan.get(pl_id, 0)
            api_auto = bool(pl.get("api_enabled") and pl.get("api_product_id"))
            total_stock += cnt
            if min_price is None or price_paise < min_price:
                min_price = price_paise
            plans_out.append({
                "id": pl_id,
                "duration": str(pl.get("duration") or "Plan"),
                "price_paise": price_paise,
                "stock": cnt,
                "api_auto": api_auto,
                "available": cnt > 0 or api_auto,
            })

        media_val = p.get("media_url") or p.get("image_url")
        demo_val = p.get("demo_url")
        dl_val = p.get("download_link")

        media_client_url, media_client_type = _media_client_url(
            media_val, p.get("media_type"), f"/api/tg-media/product/{pid}/media"
        )
        demo_client_url, demo_client_type = _media_client_url(
            demo_val, p.get("demo_type"), f"/api/tg-media/product/{pid}/demo"
        )
        emoji_id_val = str(p.get("emoji_id") or "").strip()
        out.append({
            "id": pid,
            "name": name,
            "type": p_type,
            "type_label": CATEGORY_LABELS.get(p_type, "All Devices"),
            "description_html": sanitize_description_html(desc_raw),
            "description_text": _make_short_preview(desc_raw, name),
            "media_url": media_client_url,
            "media_type": media_client_type,
            "media_is_proxy": media_client_url.startswith("/api/tg-media/"),
            "has_telegram_media": bool(media_val and not _is_http_url(media_val)),
            "demo_url": demo_client_url,
            "demo_type": demo_client_type,
            "demo_is_proxy": demo_client_url.startswith("/api/tg-media/"),
            "has_telegram_demo": bool(demo_val and not _is_http_url(demo_val)),
            "emoji_id": emoji_id_val if _EMOJI_ID_RE.match(emoji_id_val) else "",
            "emoji_fallback": str(p.get("emoji_fallback") or "").strip(),
            "download_link": dl_val.strip() if _is_http_url(dl_val) else "",
            "total_stock": total_stock,
            "has_api_auto": any(pl.get("api_auto") for pl in plans_out),
            "from_price_paise": min_price,
            "plans": plans_out,
        })
    return out


def _next_seq_sync(mongo_db, name: str) -> int:
    doc = mongo_db.counters.find_one_and_update(
        {"_id": name},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return int(doc["seq"])


def _calc_expiry_iso(duration: str) -> Tuple[str, str]:
    now = datetime.now()
    raw = str(duration or "").strip().lower()
    if any(w in raw for w in ("lifetime", "permanent", "perm", "unlimited")):
        return now.isoformat(), (now + timedelta(days=3650)).isoformat()
    digits = "".join(filter(str.isdigit, raw))
    amount = 1
    if digits:
        try:
            amount = max(1, min(3650, int(digits)))
        except ValueError:
            amount = 1
    if any(w in raw for w in ("hour", "hr")):
        delta = timedelta(hours=amount)
    elif "month" in raw or raw.endswith("mo"):
        delta = timedelta(days=min(3650, amount * 30))
    elif any(w in raw for w in ("week", "wk")):
        delta = timedelta(days=min(3650, amount * 7))
    elif any(w in raw for w in ("year", "yr")):
        delta = timedelta(days=min(3650, amount * 365))
    elif "min" in raw:
        delta = timedelta(minutes=amount)
    else:
        delta = timedelta(days=amount if digits else 30)
    return now.isoformat(), (now + delta).isoformat()


def _claim_and_deliver_key_sync(
    mongo_db,
    user_id: int,
    plan_id: int,
    amount_paise: int,
    *,
    panel_api_settings_getter: Optional[Callable[[], Dict[str, Any]]] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    plan = mongo_db.plans.find_one({"_id": int(plan_id)})
    if not plan:
        return False, "Plan not found.", {}
    product = mongo_db.products.find_one({"_id": plan["product_id"]})
    product_name = str(product.get("name") or "Unknown") if product else "Unknown"
    dl_link = str(product.get("download_link") or "") if product else ""
    if not _is_http_url(dl_link):
        dl_link = ""

    purchase_iso, expiry_iso = _calc_expiry_iso(str(plan.get("duration") or "30 Days"))
    key_doc = mongo_db.keys.find_one_and_update(
        {"plan_id": int(plan_id), "is_sold": 0},
        {
            "$set": {
                "is_sold": 1,
                "sold_to": int(user_id),
                "purchase_date": purchase_iso,
                "expiry_date": expiry_iso,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not key_doc:
        # Fallback: generate via AnixMods Panel API if linked on this plan!
        api_pid = plan.get("api_product_id")
        if not (plan.get("api_enabled") and api_pid):
            return False, "Out of stock.", {}
        cfg = panel_api_settings_getter() if panel_api_settings_getter else {}
        if cfg.get("error") or not cfg.get("api_key"):
            return False, "Auto Key API is not configured.", {}
        try:
            gen_keys = panel_api_client.generate_keys(
                cfg.get("base_url") or panel_api_client.DEFAULT_PANEL_API_BASE,
                cfg["api_key"],
                api_pid,
                1,
            )
        except Exception as exc:
            return False, str(exc) or "Auto Key API error.", {}
        key_id = _next_seq_sync(mongo_db, "keys")
        try:
            mongo_db.keys.insert_one({
                "_id": key_id,
                "plan_id": int(plan_id),
                "key_value": gen_keys[0],
                "is_sold": 1,
                "sold_to": int(user_id),
                "purchase_date": purchase_iso,
                "expiry_date": expiry_iso,
                "source": "panel_api",
                "api_product_id": str(api_pid),
            })
        except DuplicateKeyError:
            existing = mongo_db.keys.find_one({"key_value": gen_keys[0]})
            key_id = existing["_id"] if existing else key_id
        purchase_id = _next_seq_sync(mongo_db, "purchases")
        mongo_db.purchases.insert_one({
            "_id": purchase_id,
            "user_id": int(user_id),
            "plan_id": int(plan_id),
            "key_id": key_id,
            "amount": int(amount_paise),
            "purchase_date": purchase_iso,
            "source": "panel_api",
        })
        return True, "Success", {
            "key": gen_keys[0],
            "expiry": expiry_iso,
            "purchase_date": purchase_iso,
            "product": product_name,
            "duration": str(plan.get("duration") or ""),
            "download_link": dl_link,
        }

    purchase_id = _next_seq_sync(mongo_db, "purchases")
    mongo_db.purchases.insert_one({
        "_id": purchase_id,
        "user_id": int(user_id),
        "plan_id": int(plan_id),
        "key_id": key_doc["_id"],
        "amount": int(amount_paise),
        "purchase_date": purchase_iso,
    })
    return True, "Success", {
        "key": str(key_doc["key_value"]),
        "expiry": expiry_iso,
        "purchase_date": purchase_iso,
        "product": product_name,
        "duration": str(plan.get("duration") or ""),
        "download_link": dl_link,
    }


def _serve_static(handler, rel_path: str) -> bool:
    clean = unquote(rel_path).replace("\\", "/")
    if "\x00" in clean:
        _json_response(handler, 400, {"ok": False, "error": "Invalid path"})
        return True
    target = os.path.realpath(os.path.join(STATIC_DIR, clean.lstrip("/")))
    if target != STATIC_DIR and not target.startswith(STATIC_DIR + os.sep):
        _json_response(handler, 403, {"ok": False, "error": "Forbidden"})
        return True
    if not os.path.isfile(target):
        return False
    ext = os.path.splitext(target)[1].lower()
    st = os.stat(target)
    with _STATIC_CACHE_LOCK:
        hit = _STATIC_CACHE.get(target)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        _, _, content, gz_content, mime, etag = hit
    else:
        mime = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".ico": "image/x-icon",
        }.get(ext) or (mimetypes.guess_type(target)[0] or "application/octet-stream")
        with open(target, "rb") as fh:
            content = fh.read()
        gz_content = None
        if ext in (".html", ".css", ".js", ".json", ".svg") and len(content) >= 512:
            gz_content = gzip.compress(content, compresslevel=6)
        etag = f'"{hashlib.sha1(content).hexdigest()[:16]}"'
        with _STATIC_CACHE_LOCK:
            _STATIC_CACHE[target] = (st.st_mtime, st.st_size, content, gz_content, mime, etag)

    if ext in (".js", ".css"):
        cache = "public, max-age=604800, immutable"
    elif ext == ".html":
        cache = "public, max-age=300, stale-while-revalidate=600"
    else:
        cache = "public, max-age=2592000, immutable"

    accept_enc = str(handler.headers.get("Accept-Encoding") or "").lower()
    use_gz = bool(gz_content is not None and "gzip" in accept_enc)
    _bytes_response(
        handler,
        200,
        gz_content if use_gz else content,
        mime,
        cache_control=cache,
        etag=etag,
        content_encoding="gzip" if use_gz else None,
        vary="Accept-Encoding" if gz_content is not None else None,
    )
    return True


def _is_ref_used_sync(mongo_db, reference: str, except_order_id: str) -> bool:
    if not reference:
        return False
    return mongo_db.fund_requests.find_one({
        "$or": [{"utr": reference}, {"transaction_id": reference}],
        "order_id": {"$ne": except_order_id},
    }) is not None


def _approve_fund_request_sync(
    mongo_db,
    order_id: str,
    *,
    utr: Optional[str],
    transaction_id: Optional[str],
    sender_name: Optional[str],
    payment_time: Optional[str],
) -> Tuple[bool, Dict[str, Any]]:
    sets: Dict[str, Any] = {"status": "PROCESSING"}
    if transaction_id is not None:
        sets["transaction_id"] = transaction_id
    if sender_name is not None:
        sets["sender_name"] = sender_name
    if payment_time is not None:
        sets["payment_time"] = payment_time
    if utr:
        sets["utr"] = utr
    try:
        req = mongo_db.fund_requests.find_one_and_update(
            {"order_id": order_id, "status": "PENDING"},
            {"$set": sets},
            return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError:
        return False, {"status": "REJECTED_DUPLICATE_UTR"}
    if not req:
        return False, mongo_db.fund_requests.find_one({"order_id": order_id}) or {}

    uid = int(req["user_id"])
    amount = int(round(float(req.get("amount_requested", 0))))
    res = mongo_db.users.update_one({"_id": uid}, {"$inc": {"balance": amount}})
    if res.matched_count != 1:
        mongo_db.fund_requests.update_one(
            {"order_id": order_id, "status": "PROCESSING"},
            {"$set": {"status": "PAYMENT_ERROR", "resolved_date": datetime.now().isoformat()}},
        )
        return False, {"status": "PAYMENT_ERROR"}

    mongo_db.fund_requests.update_one(
        {"order_id": order_id, "status": "PROCESSING"},
        {"$set": {"status": "APPROVED", "resolved_date": datetime.now().isoformat()}},
    )
    req["status"] = "APPROVED"
    req["amount_requested"] = amount
    return True, req


def handle_http_request(
    handler,
    *,
    mongo_db,
    bot_token: str,
    admin_ids: List[int],
    bot_username_getter: Optional[Callable[[], str]] = None,
    payment_settings_getter: Optional[Callable[[], Dict[str, Any]]] = None,
    pm_getter: Optional[Callable[[Dict[str, Any]], Any]] = None,
    rzp_module: Any = None,
    custom_emojis_getter: Optional[Callable[[], Dict[str, Tuple[str, str]]]] = None,
    custom_emoji_fetcher: Optional[Callable[[List[str]], Dict[str, Any]]] = None,
    panel_api_settings_getter: Optional[Callable[[], Dict[str, Any]]] = None,
) -> bool:
    """Handle Mini App static and API routes.

    Returns ``True`` if the request was handled, or ``False`` so HealthServer
    can fall back to its own health/404 handling.
    """
    raw_path, _, query_string = handler.path.partition("?")
    method = handler.command.upper()

    # ── Static Mini App UI ──────────────────────────────────────────────
    if method in ("GET", "HEAD"):
        if raw_path in ("/app", "/app/", "/miniapp", "/miniapp/"):
            return _serve_static(handler, "index.html")
        if raw_path.startswith("/static/"):
            return _serve_static(handler, raw_path[len("/static/"):])

    if not raw_path.startswith("/api/"):
        return False

    rzp = rzp_module or razorpay_checkout
    params = parse_qs(query_string, keep_blank_values=False)

    def require_auth() -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        init_data = handler.headers.get("X-Telegram-Init-Data", "")
        if not init_data:
            auth_hdr = handler.headers.get("Authorization", "")
            if auth_hdr.lower().startswith("tma "):
                init_data = auth_hdr[4:].strip()
        auth_user = verify_telegram_init_data(init_data, bot_token)
        if not auth_user:
            _json_response(handler, 401, {
                "ok": False,
                "error": "Open this Mini App inside Telegram to continue.",
                "code": "AUTH_REQUIRED",
            })
            return None
        user_doc = _ensure_user_sync(mongo_db, auth_user)
        if int(user_doc.get("is_banned", 0)) == 1:
            _json_response(handler, 403, {
                "ok": False,
                "error": "Your account has been suspended. Contact support.",
                "code": "BANNED",
            })
            return None
        return auth_user, user_doc

    def check_maintenance(user_id: int) -> bool:
        is_maint = str(_get_setting_sync(mongo_db, "maintenance_mode", "0")) == "1"
        if is_maint and user_id not in admin_ids:
            _json_response(handler, 503, {
                "ok": False,
                "error": "Store is temporarily under maintenance. Please check back shortly.",
                "code": "MAINTENANCE",
            })
            return False
        return True

    try:
        # ── Admin Console API (/api/admin/*) ────────────────────────────
        if raw_path.startswith("/api/admin/"):
            auth = require_auth()
            if not auth:
                return True
            auth_user, user_doc = auth
            handled = mini_app_admin_api.handle_admin_request(
                handler,
                raw_path=raw_path,
                method=method,
                params=params,
                mongo_db=mongo_db,
                bot_token=bot_token,
                admin_ids=admin_ids,
                auth_user=auth_user,
                user_doc=user_doc,
                bot_username_getter=bot_username_getter,
                approve_fund_request_fn=_approve_fund_request_sync,
                claim_and_deliver_fn=_claim_and_deliver_key_sync,
                panel_api_settings_getter=panel_api_settings_getter,
                rzp_module=rzp,
            )
            if method in ("POST", "PATCH", "PUT", "DELETE"):
                invalidate_store_caches(mongo_db)
            return handled

        # ── Public: Bootstrap (cached 15s, single settings fetch!) ──────
        if raw_path == "/api/bootstrap" and method in ("GET", "HEAD"):
            cache_k = id(mongo_db)
            now_m = time.monotonic()
            with _PERF_LOCK:
                hit = _BOOTSTRAP_CACHE.get(cache_k)
                if hit and hit[0] > now_m:
                    _json_response(handler, 200, hit[1], cache_control="public, max-age=30, stale-while-revalidate=120")
                    return True

            s_map = _get_all_settings_cached(mongo_db, ttl=15.0)
            def _sv(k: str, d: Any = "") -> Any:
                v = s_map.get(k)
                return d if v is None else v

            brand = str(_sv("global_brand_name", "") or os.getenv("BRAND_NAME", "Hack Store")).strip()
            support_user = str(_sv("support_user", "@YourSupportHandle") or "").strip()
            gw = str(_sv("payment_gateway", "fam") or "fam")
            if gw not in ("fam", "razorpay"):
                gw = "fam"
            setup_url = str(_sv("setup_video_url", "") or "").strip()
            how_to_vid = str(_sv("how_to_video", "") or "").strip()
            global_dl = str(_sv("global_channel_link", "") or "").strip()
            bot_uname = (bot_username_getter() if bot_username_getter else "").lstrip("@")

            users_cnt = int(mongo_db.users.count_documents({}))
            prods_cnt = int(mongo_db.products.count_documents({"is_active": 1}))
            avail_keys = int(mongo_db.keys.count_documents({"is_sold": 0}))
            sold_keys = int(mongo_db.keys.count_documents({"is_sold": 1}))

            custom_emojis_raw = custom_emojis_getter() if custom_emojis_getter else {}
            custom_emojis_map = {
                str(k): {"fallback": str(v[0]), "id": str(v[1])}
                for k, v in (custom_emojis_raw or {}).items()
                if isinstance(v, (list, tuple)) and len(v) >= 2 and _EMOJI_ID_RE.match(str(v[1]))
            }

            preload_ids: List[str] = []
            for key in ("store", "fire", "sparkle", "shield", "mobile", "apple", "globe",
                        "game", "stock", "rocket", "disk", "contact", "money", "promo",
                        "gift", "trophy", "chat", "key", "admin", "success", "time", "search", "session"):
                info = custom_emojis_map.get(key)
                if info and info.get("id"):
                    preload_ids.append(info["id"])
            try:
                for p in mongo_db.products.find({"is_active": 1}, {"emoji_id": 1}):
                    eid = str(p.get("emoji_id") or "").strip()
                    if _EMOJI_ID_RE.match(eid):
                        preload_ids.append(eid)
            except Exception:
                pass
            preload_ids = list(dict.fromkeys(preload_ids))[:48]

            setup_client_url, setup_client_type = _media_client_url(
                setup_url, _sv("setup_video_type", ""), "/api/tg-media/setting/setup_video"
            )
            start_raw = _sv("start_media_url", "")
            start_client_url, start_client_type = _media_client_url(
                start_raw, _sv("start_media_type", ""), "/api/tg-media/setting/start_media"
            )

            payload_bs = {
                "ok": True,
                "brand_name": brand or "Hack Store",
                "maintenance_mode": str(_sv("maintenance_mode", "0")) == "1",
                "payment_gateway": gw,
                "support_user": support_user,
                "support_url": _support_url(support_user),
                "global_channel_link": global_dl if _is_http_url(global_dl) else "",
                "start_media_url": start_client_url,
                "start_media_type": start_client_type,
                "setup_video_url": setup_client_url,
                "setup_video_type": setup_client_type,
                "setup_video_caption": _clean_html_to_text(_sv("setup_video_caption", "")),
                "how_to_text": _clean_html_to_text(_sv("how_to_text", "")),
                "how_to_video": how_to_vid if _is_http_url(how_to_vid) else "",
                "faq_text": _clean_html_to_text(_sv("faq_text", "")),
                "tos_text": _clean_html_to_text(_sv("tos_text", "")),
                "bot_username": bot_uname,
                "mini_app_url": _mini_app_direct_url(bot_uname),
                "custom_emojis": custom_emojis_map,
                "preload_emoji_ids": preload_ids,
                "stats": {
                    "users": users_cnt,
                    "products": prods_cnt,
                    "available_keys": avail_keys,
                    "sold_keys": sold_keys,
                },
            }
            with _PERF_LOCK:
                _BOOTSTRAP_CACHE[cache_k] = (now_m + 15.0, payload_bs)
            _json_response(handler, 200, payload_bs, cache_control="public, max-age=30, stale-while-revalidate=120")
            return True

        # ── Public: Telegram Media Proxy (photos, videos, GIFs, demos) ──
        if raw_path.startswith("/api/tg-media/") and method in ("GET", "HEAD"):
            ok_guard, guard_msg = _allow_media_request(handler)
            if not ok_guard:
                _json_response(handler, 429, {"ok": False, "code": "EGRESS_GUARD", "error": guard_msg})
                return True
            parts = [p for p in raw_path[len("/api/tg-media/"):].split("/") if p]
            if len(parts) == 3 and parts[0] == "product" and parts[2] in ("media", "demo"):
                try:
                    pid = int(parts[1])
                except ValueError:
                    _json_response(handler, 400, {"ok": False, "error": "Invalid product ID."})
                    return True
                prod = mongo_db.products.find_one({"_id": pid, "is_active": 1})
                if not prod:
                    _json_response(handler, 404, {"ok": False, "error": "Product not found."})
                    return True
                if parts[2] == "demo":
                    fid = str(prod.get("demo_url") or "").strip()
                    mtype = str(prod.get("demo_type") or "video").strip().lower()
                else:
                    fid = str(prod.get("media_url") or prod.get("image_url") or "").strip()
                    mtype = str(prod.get("media_type") or "photo").strip().lower()
                return _stream_tg_media_response(handler, fid, bot_token, media_type=mtype)

            if len(parts) == 2 and parts[0] == "setting" and parts[1] in ("setup_video", "start_media"):
                if parts[1] == "setup_video":
                    fid = str(_get_setting_sync(mongo_db, "setup_video_url", "") or "").strip()
                    mtype = str(_get_setting_sync(mongo_db, "setup_video_type", "video") or "video").strip().lower()
                else:
                    fid = str(_get_setting_sync(mongo_db, "start_media_url", "") or "").strip()
                    mtype = str(_get_setting_sync(mongo_db, "start_media_type", "photo") or "photo").strip().lower()
                return _stream_tg_media_response(handler, fid, bot_token, media_type=mtype)

            _json_response(handler, 404, {"ok": False, "error": "Media route not found."})
            return True

        # ── Public: Telegram Custom Emoji Proxy (allowlisted & cached) ──
        if raw_path.startswith("/api/custom-emoji/") and method in ("GET", "HEAD"):
            ok_guard, guard_msg = _allow_media_request(handler)
            if not ok_guard:
                _json_response(handler, 429, {"ok": False, "code": "EGRESS_GUARD", "error": guard_msg})
                return True
            eid = raw_path[len("/api/custom-emoji/"):].strip("/")
            if not _EMOJI_ID_RE.match(eid):
                _json_response(handler, 400, {"ok": False, "error": "Invalid emoji ID."})
                return True
            allowed = _collect_allowed_emoji_ids(
                mongo_db, custom_emojis_getter() if custom_emojis_getter else None
            )
            if eid not in allowed:
                _json_response(handler, 404, {"ok": False, "error": "Emoji not registered in store."})
                return True
            asset = _fetch_custom_emoji_asset(
                eid, bot_token, sticker_fetcher=custom_emoji_fetcher
            )
            if not asset:
                _json_response(handler, 404, {"ok": False, "error": "Emoji asset unavailable."})
                return True
            fmt, raw_bytes, content_type = asset
            etag = f'"{hashlib.sha1(raw_bytes).hexdigest()[:16]}"'
            cache_hdr = "public, max-age=2592000, immutable"
            if _etag_matches(handler, etag):
                handler.send_response(304)
                handler.send_header("ETag", etag)
                handler.send_header("Cache-Control", cache_hdr)
                handler.end_headers()
                return True
            accept_enc = str(handler.headers.get("Accept-Encoding") or "").lower()
            gz_bytes = None
            if fmt == "tgs" and "gzip" in accept_enc:
                with _EMOJI_CACHE_LOCK:
                    gz_bytes = _EMOJI_GZ_CACHE.get(eid)
                if gz_bytes is None and len(raw_bytes) >= 256:
                    try:
                        gz_bytes = gzip.compress(raw_bytes, compresslevel=6)
                        with _EMOJI_CACHE_LOCK:
                            _EMOJI_GZ_CACHE[eid] = gz_bytes
                    except Exception:
                        gz_bytes = None
            body = gz_bytes if gz_bytes is not None else raw_bytes
            handler.send_response(200)
            handler.send_header("Content-Type", content_type)
            if gz_bytes is not None:
                handler.send_header("Content-Encoding", "gzip")
                handler.send_header("Vary", "Accept-Encoding")
            handler.send_header("ETag", etag)
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("X-Emoji-Format", fmt)
            handler.send_header("Cache-Control", cache_hdr)
            handler.send_header("X-Content-Type-Options", "nosniff")
            handler.end_headers()
            if handler.command != "HEAD":
                handler.wfile.write(body)
                _record_proxy_egress(len(body))
            return True

        # ── Public: Batch Custom Emoji Manifest ─────────────────────────
        if raw_path == "/api/custom-emojis/manifest" and method == "POST":
            body = _read_json_body(handler)
            if body is None:
                _json_response(handler, 400, {"ok": False, "error": "Invalid JSON body."})
                return True
            req_ids = body.get("ids")
            if not isinstance(req_ids, list):
                _json_response(handler, 400, {"ok": False, "error": "ids list required."})
                return True
            allowed = _collect_allowed_emoji_ids(
                mongo_db, custom_emojis_getter() if custom_emojis_getter else None
            )
            filtered = [str(x).strip() for x in req_ids if str(x).strip() in allowed][:40]
            formats = _warm_custom_emoji_batch(filtered, bot_token) if custom_emoji_fetcher is None else {
                eid: res[0]
                for eid in filtered
                for res in [(_fetch_custom_emoji_asset(eid, bot_token, sticker_fetcher=custom_emoji_fetcher))]
                if res
            }
            _json_response(handler, 200, {
                "ok": True,
                "items": {
                    eid: {"url": f"/api/custom-emoji/{eid}", "format": fmt}
                    for eid, fmt in formats.items()
                },
            })
            return True

        # ── Public: Products (cached 10s, instant filter!) ──────────────
        if raw_path == "/api/products" and method in ("GET", "HEAD"):
            category = (params.get("category") or ["all"])[0]
            q = (params.get("q") or [""])[0]
            items = _serialize_products_cached(mongo_db, category=category, query=q)
            _json_response(handler, 200, {
                "ok": True,
                "category": _normalize_category(category),
                "items": items,
            }, cache_control="public, max-age=30, stale-while-revalidate=120")
            return True

        # ── Public: Live Stock (reuses cached catalog!) ─────────────────
        if raw_path == "/api/stock" and method in ("GET", "HEAD"):
            items = _serialize_products_cached(mongo_db, category="all", query="")
            cats: Dict[str, Dict[str, int]] = {
                c: {"products": 0, "keys": 0} for c in ("root", "nonroot", "ios", "pc")
            }
            for item in items:
                p_type = item["type"]
                targets = ("root", "nonroot", "ios", "pc") if p_type == "both" else (p_type,)
                for t in targets:
                    if t in cats:
                        cats[t]["products"] += 1
                        cats[t]["keys"] += item["total_stock"]
            _json_response(handler, 200, {
                "ok": True,
                "categories": cats,
                "total_products": len(items),
                "total_keys": sum(i["total_stock"] for i in items),
                "auto_api_plans": sum(
                    sum(1 for pl in i["plans"] if pl.get("api_auto"))
                    for i in items
                ),
                "items": [
                    {
                        "id": i["id"],
                        "name": i["name"],
                        "type": i["type"],
                        "type_label": i["type_label"],
                        "emoji_id": i.get("emoji_id", ""),
                        "emoji_fallback": i.get("emoji_fallback", ""),
                        "total_stock": i["total_stock"],
                        "has_api_auto": bool(i.get("has_api_auto")),
                        "plans": i["plans"],
                    }
                    for i in items
                ],
            })
            return True

        # ── Public: Leaderboard (cached 60s) ────────────────────────────
        if raw_path == "/api/leaderboard" and method in ("GET", "HEAD"):
            lk = id(mongo_db)
            now_m = time.monotonic()
            with _PERF_LOCK:
                lhit = _LEADERBOARD_CACHE.get(lk)
                leaders = lhit[1] if (lhit and lhit[0] > now_m) else None
            if leaders is None:
                cursor = mongo_db.users.find(
                    {"total_spent": {"$gt": 0}},
                    {"first_name": 1, "total_spent": 1},
                ).sort("total_spent", DESCENDING).limit(10)
                leaders = [
                    {
                        "rank": idx + 1,
                        "first_name": str(d.get("first_name") or "User")[:48],
                        "total_spent_paise": int(d.get("total_spent") or 0),
                    }
                    for idx, d in enumerate(cursor)
                ]
                with _PERF_LOCK:
                    _LEADERBOARD_CACHE[lk] = (now_m + 60.0, leaders)
            _json_response(handler, 200, {"ok": True, "items": leaders}, cache_control="public, max-age=60, stale-while-revalidate=300")
            return True

        # ── Authenticated: Me (zero redundant reseller query!) ──────────
        if raw_path == "/api/me" and method in ("GET", "HEAD"):
            auth = require_auth()
            if not auth:
                return True
            auth_user, user_doc = auth
            uid = auth_user["id"]
            is_reseller = False
            discount = 0.0
            if user_doc.get("is_reseller") and user_doc.get("reseller_expiry"):
                try:
                    if datetime.now() < datetime.fromisoformat(str(user_doc["reseller_expiry"])):
                        is_reseller = True
                        discount = max(0.0, min(95.0, float(user_doc.get("reseller_discount", 0.0))))
                except Exception:
                    pass
            keys_count = int(mongo_db.keys.count_documents({"sold_to": uid}))
            bot_uname = (bot_username_getter() if bot_username_getter else "").lstrip("@")
            ref_link = f"https://t.me/{bot_uname}?start=ref_{uid}" if bot_uname else ""
            is_super_admin = uid in admin_ids
            is_staff_user = int(user_doc.get("is_staff") or 0) == 1
            can_admin = is_super_admin or is_staff_user
            open_tickets_count = int(mongo_db.tickets.count_documents({"status": "OPEN"})) if can_admin else 0
            pending_payments_count = int(mongo_db.fund_requests.count_documents({"status": {"$in": ["PENDING", "PAID_NO_STOCK"]}})) if can_admin else 0
            maint_val = _get_all_settings_cached(mongo_db).get("maintenance_mode", "0")
            _json_response(handler, 200, {
                "ok": True,
                "user_id": uid,
                "first_name": str(user_doc.get("first_name") or auth_user.get("first_name") or "User"),
                "username": str(user_doc.get("username") or auth_user.get("username") or ""),
                "photo_url": auth_user.get("photo_url") or "",
                "balance_paise": int(user_doc.get("balance") or 0),
                "total_spent_paise": int(user_doc.get("total_spent") or 0),
                "keys_count": keys_count,
                "total_referrals": int(user_doc.get("total_referrals") or 0),
                "referral_earnings_paise": int(user_doc.get("referral_earnings") or 0),
                "referral_link": ref_link,
                "is_reseller": is_reseller,
                "reseller_discount": discount,
                "is_admin": is_super_admin,
                "is_super_admin": is_super_admin,
                "is_staff": is_staff_user,
                "can_admin": can_admin,
                "open_tickets_count": open_tickets_count,
                "pending_payments_count": pending_payments_count,
                "maintenance_mode": str(maint_val) == "1",
            })
            return True

        # ── Authenticated: My Keys (batched — ZERO N+1!) ────────────────
        if raw_path == "/api/me/keys" and method in ("GET", "HEAD"):
            auth = require_auth()
            if not auth:
                return True
            auth_user, _ = auth
            uid = auth_user["id"]
            try:
                offset = max(0, int((params.get("offset") or ["0"])[0]))
                limit = min(100, max(1, int((params.get("limit") or ["50"])[0])))
            except ValueError:
                offset, limit = 0, 50
            total = int(mongo_db.keys.count_documents({"sold_to": uid}))
            key_docs = list(
                mongo_db.keys.find({"sold_to": uid})
                .sort("purchase_date", DESCENDING)
                .skip(offset)
                .limit(limit)
            )
            plan_ids = list({k.get("plan_id") for k in key_docs if k.get("plan_id") is not None})
            plan_map = {pl["_id"]: pl for pl in mongo_db.plans.find({"_id": {"$in": plan_ids}})} if plan_ids else {}
            prod_ids = list({pl.get("product_id") for pl in plan_map.values() if pl.get("product_id") is not None})
            prod_map = {pr["_id"]: pr for pr in mongo_db.products.find({"_id": {"$in": prod_ids}})} if prod_ids else {}
            items = []
            for k in key_docs:
                plan = plan_map.get(k.get("plan_id"))
                prod = prod_map.get(plan["product_id"]) if plan else None
                dl_link = str(prod.get("download_link") or "") if prod else ""
                items.append({
                    "name": str(prod.get("name") or "Unknown") if prod else "Unknown",
                    "duration": str(plan.get("duration") or "") if plan else "",
                    "key_value": str(k.get("key_value") or ""),
                    "purchase_date": str(k.get("purchase_date") or ""),
                    "expiry_date": str(k.get("expiry_date") or ""),
                    "download_link": dl_link if _is_http_url(dl_link) else "",
                })
            _json_response(handler, 200, {"ok": True, "items": items, "total": total})
            return True

        # ── Authenticated: Wallet Instant Purchase ──────────────────────
        if raw_path == "/api/purchase/wallet" and method == "POST":
            auth = require_auth()
            if not auth:
                return True
            auth_user, _ = auth
            uid = auth_user["id"]
            if not check_maintenance(uid):
                return True
            body = _read_json_body(handler)
            if body is None:
                _json_response(handler, 400, {"ok": False, "error": "Invalid JSON body."})
                return True
            try:
                plan_id = int(body.get("plan_id"))
            except (TypeError, ValueError):
                _json_response(handler, 400, {"ok": False, "error": "Valid plan_id is required."})
                return True

            plan = mongo_db.plans.find_one({"_id": plan_id})
            if not plan:
                _json_response(handler, 404, {"ok": False, "error": "Plan not found."})
                return True

            avail = int(mongo_db.keys.count_documents({"plan_id": plan_id, "is_sold": 0}))
            api_auto = bool(plan.get("api_enabled") and plan.get("api_product_id"))
            if avail <= 0 and not api_auto:
                _json_response(handler, 409, {"ok": False, "error": "This plan is currently out of stock."})
                return True

            base_price = int(plan.get("price") or 0)
            is_reseller, discount = _is_active_reseller_sync(mongo_db, uid)
            final_price = int(round(base_price * (1.0 - (discount / 100.0)))) if is_reseller else base_price
            final_price = max(0, final_price)

            debited = mongo_db.users.find_one_and_update(
                {"_id": uid, "balance": {"$gte": final_price}},
                {"$inc": {"balance": -final_price}},
                return_document=ReturnDocument.AFTER,
            )
            if not debited:
                _json_response(handler, 400, {"ok": False, "error": "Insufficient wallet balance."})
                return True

            ok, msg, info = _claim_and_deliver_key_sync(
                mongo_db, uid, plan_id, final_price,
                panel_api_settings_getter=panel_api_settings_getter,
            )
            if not ok:
                # Refund atomically if stock vanished between check and claim.
                mongo_db.users.update_one({"_id": uid}, {"$inc": {"balance": final_price}})
                _json_response(handler, 409, {"ok": False, "error": f"{msg} Your wallet was refunded."})
                return True

            updated_user = mongo_db.users.find_one_and_update(
                {"_id": uid},
                {"$inc": {"total_spent": final_price}},
                return_document=ReturnDocument.AFTER,
            )
            invalidate_store_caches(mongo_db) or debited

            _json_response(handler, 200, {
                "ok": True,
                "key": info["key"],
                "product": info["product"],
                "duration": info["duration"],
                "expiry": info["expiry"],
                "download_link": info["download_link"],
                "amount_paise": final_price,
                "balance_paise": int(updated_user.get("balance") or 0),
            })
            return True

        # ── Authenticated: Create Payment QR ────────────────────────────
        if raw_path == "/api/payment/create" and method == "POST":
            auth = require_auth()
            if not auth:
                return True
            auth_user, _ = auth
            uid = auth_user["id"]
            if not check_maintenance(uid):
                return True
            body = _read_json_body(handler)
            if body is None:
                _json_response(handler, 400, {"ok": False, "error": "Invalid JSON body."})
                return True

            order_type = str(body.get("order_type") or "PRODUCT").upper()
            if order_type not in ("PRODUCT", "FUND"):
                _json_response(handler, 400, {"ok": False, "error": "Invalid order_type."})
                return True

            plan_id: Optional[int] = None
            amount_paise = 0
            label = "Wallet top-up"

            if order_type == "PRODUCT":
                try:
                    plan_id = int(body.get("plan_id"))
                except (TypeError, ValueError):
                    _json_response(handler, 400, {"ok": False, "error": "Valid plan_id is required."})
                    return True
                plan = mongo_db.plans.find_one({"_id": plan_id})
                if not plan:
                    _json_response(handler, 404, {"ok": False, "error": "Plan not found."})
                    return True
                if int(mongo_db.keys.count_documents({"plan_id": plan_id, "is_sold": 0})) <= 0 and not (plan.get("api_enabled") and plan.get("api_product_id")):
                    _json_response(handler, 409, {"ok": False, "error": "This plan is currently out of stock."})
                    return True
                base_price = int(plan.get("price") or 0)
                is_reseller, discount = _is_active_reseller_sync(mongo_db, uid)
                amount_paise = int(round(base_price * (1.0 - (discount / 100.0)))) if is_reseller else base_price
                prod = mongo_db.products.find_one({"_id": plan.get("product_id")})
                label = f"{prod.get('name', 'Panel') if prod else 'Panel'} ({plan.get('duration', '')})"
            else:
                try:
                    amount_rupees = float(body.get("amount_rupees"))
                except (TypeError, ValueError):
                    _json_response(handler, 400, {"ok": False, "error": "Enter a valid amount."})
                    return True
                amount_paise = int(round(amount_rupees * 100))
                if amount_paise < DEFAULT_MIN_TOPUP_PAISE or amount_paise > DEFAULT_MAX_TOPUP_PAISE:
                    _json_response(handler, 400, {
                        "ok": False,
                        "error": f"Amount must be between Rs. {DEFAULT_MIN_TOPUP_PAISE // 100} and Rs. {DEFAULT_MAX_TOPUP_PAISE // 100}.",
                    })
                    return True

            if amount_paise < 100:
                _json_response(handler, 400, {"ok": False, "error": "Minimum payable amount is Rs. 1."})
                return True

            settings = payment_settings_getter() if payment_settings_getter else {}
            gateway = settings.get("payment_gateway") or _get_setting_sync(mongo_db, "payment_gateway", "fam")
            if gateway not in ("fam", "razorpay"):
                gateway = "fam"

            if gateway == "razorpay":
                if settings.get("razorpay_credentials_error") or not settings.get("razorpay_key_id") or not settings.get("razorpay_key_secret"):
                    _json_response(handler, 503, {"ok": False, "error": "Razorpay is not configured right now. Contact admin."})
                    return True
                try:
                    qr = rzp.create_qr_code(
                        amount_paise,
                        settings["razorpay_key_id"],
                        settings["razorpay_key_secret"],
                        settings.get("payee_name") or "Hack Store",
                        f"{label} for user {uid}",
                    )
                except Exception as exc:
                    logger.warning("Mini App Razorpay QR creation failed (%s).", type(exc).__name__)
                    _json_response(handler, 502, {"ok": False, "error": "Could not create Razorpay QR. Please try again."})
                    return True

                order_id = qr["id"]
                req_id = _next_seq_sync(mongo_db, "fund_requests")
                mongo_db.fund_requests.insert_one({
                    "_id": req_id,
                    "user_id": uid,
                    "order_id": order_id,
                    "plan_id": plan_id,
                    "order_type": order_type,
                    "payment_gateway": "razorpay",
                    "amount_requested": amount_paise,
                    "sender_name": None,
                    "payment_time": None,
                    "status": "PENDING",
                    "request_date": datetime.now().isoformat(),
                    "resolved_date": None,
                })
                expires_at = datetime.fromtimestamp(int(qr["close_by"]), tz=timezone.utc).isoformat()
                _json_response(handler, 200, {
                    "ok": True,
                    "order_id": order_id,
                    "gateway": "razorpay",
                    "order_type": order_type,
                    "amount_paise": amount_paise,
                    "label": label,
                    "qr_image_b64": base64.b64encode(qr["image"]).decode("ascii"),
                    "upi_uri": "",
                    "payee_name": settings.get("payee_name") or "Hack Store",
                    "expires_at": expires_at,
                })
                return True

            # FamPay / PaymentManager SDK
            pm = pm_getter(settings) if pm_getter else None
            if not pm:
                _json_response(handler, 503, {"ok": False, "error": "UPI payment gateway is not configured. Contact admin."})
                return True
            try:
                order = pm.create(user_id=uid, amount=amount_paise / 100)
            except Exception as exc:
                logger.warning("Mini App FamPay QR creation failed (%s).", type(exc).__name__)
                _json_response(handler, 502, {"ok": False, "error": "Could not create UPI QR. Please try again."})
                return True

            req_id = _next_seq_sync(mongo_db, "fund_requests")
            mongo_db.fund_requests.insert_one({
                "_id": req_id,
                "user_id": uid,
                "order_id": order.id,
                "plan_id": plan_id,
                "order_type": order_type,
                "payment_gateway": "fam",
                "amount_requested": amount_paise,
                "sender_name": None,
                "payment_time": None,
                "status": "PENDING",
                "request_date": datetime.now().isoformat(),
                "resolved_date": None,
            })
            _json_response(handler, 200, {
                "ok": True,
                "order_id": order.id,
                "gateway": "fam",
                "order_type": order_type,
                "amount_paise": amount_paise,
                "label": label,
                "qr_image_b64": base64.b64encode(order.qr_image).decode("ascii"),
                "upi_uri": order.upi_uri,
                "payee_name": order.payee_name,
                "purpose": order.purpose,
                "expires_at": order.expires_at.isoformat(),
            })
            return True

        # ── Authenticated: Verify Payment QR ────────────────────────────
        if raw_path == "/api/payment/verify" and method == "POST":
            auth = require_auth()
            if not auth:
                return True
            auth_user, _ = auth
            uid = auth_user["id"]
            body = _read_json_body(handler)
            if body is None:
                _json_response(handler, 400, {"ok": False, "error": "Invalid JSON body."})
                return True
            order_id = str(body.get("order_id") or "").strip()
            if not order_id:
                _json_response(handler, 400, {"ok": False, "error": "order_id is required."})
                return True

            req = mongo_db.fund_requests.find_one({"order_id": order_id})
            if not req or int(req.get("user_id", -1)) != uid:
                _json_response(handler, 404, {"ok": False, "error": "Order not found."})
                return True

            current_status = str(req.get("status") or "PENDING")
            if current_status in ("APPROVED", "PAID", "PAID_NO_STOCK", "REJECTED_DUPLICATE_UTR"):
                _json_response(handler, 200, {
                    "ok": True,
                    "verified": current_status in ("APPROVED", "PAID", "PAID_NO_STOCK"),
                    "status": current_status,
                    "message": "This payment was already processed.",
                    "delivered_key": str(req.get("delivered_key") or ""),
                })
                return True
            if current_status in ("EXPIRED", "CANCELLED"):
                _json_response(handler, 200, {
                    "ok": True,
                    "verified": False,
                    "status": current_status,
                    "message": "This QR has expired. Generate a new QR to pay.",
                })
                return True
            if current_status == "PROCESSING":
                _json_response(handler, 200, {
                    "ok": True,
                    "verified": False,
                    "status": "PROCESSING",
                    "message": "Payment is currently being verified. Please wait a moment.",
                })
                return True

            gateway = req.get("payment_gateway", "fam")
            settings = payment_settings_getter() if payment_settings_getter else {}
            result: Optional[Dict[str, Any]] = None
            if gateway == "razorpay":
                if settings.get("razorpay_credentials_error") or not settings.get("razorpay_key_id") or not settings.get("razorpay_key_secret"):
                    _json_response(handler, 503, {"ok": False, "error": "Razorpay credentials are unavailable."})
                    return True
                try:
                    result = rzp.verify_qr_payment(
                        order_id,
                        int(req.get("amount_requested", 0)),
                        settings["razorpay_key_id"],
                        settings["razorpay_key_secret"],
                    )
                except Exception as exc:
                    logger.warning("Mini App Razorpay verify failed (%s).", type(exc).__name__)
                    _json_response(handler, 502, {"ok": False, "error": "Could not reach Razorpay. Try again."})
                    return True
            else:
                pm = pm_getter(settings) if pm_getter else None
                if not pm:
                    _json_response(handler, 503, {"ok": False, "error": "Payment verifier unavailable."})
                    return True
                try:
                    result = pm.verify(order_id)
                except Exception as exc:
                    logger.warning("Mini App FamPay verify failed (%s).", type(exc).__name__)
                    _json_response(handler, 502, {"ok": False, "error": "Verification failed temporarily. Try again."})
                    return True

            if not result or not (result.get("verified") and result.get("status") == "verified"):
                _json_response(handler, 200, {
                    "ok": True,
                    "verified": False,
                    "status": str((result or {}).get("status") or "pending"),
                    "message": str((result or {}).get("message") or "Payment not detected yet. Wait 10-20s after paying and tap Verify again."),
                })
                return True

            utr = str(result.get("utr") or "N/A")
            txn_id = str(result.get("transaction_id") or utr)
            sender_name = str(result.get("sender_name") or "Unknown")
            payment_time = str(result.get("payment_time_ist") or "")

            refs = {r for r in (utr, txn_id) if r and r != "N/A"}
            if any(_is_ref_used_sync(mongo_db, r, order_id) for r in refs):
                mongo_db.fund_requests.update_one(
                    {"order_id": order_id},
                    {"$set": {
                        "status": "REJECTED_DUPLICATE_UTR",
                        "sender_name": sender_name,
                        "payment_time": payment_time,
                        "resolved_date": datetime.now().isoformat(),
                    }},
                )
                _json_response(handler, 409, {
                    "ok": False,
                    "verified": False,
                    "status": "REJECTED_DUPLICATE_UTR",
                    "error": "This payment reference (UTR) was already used for another order.",
                })
                return True

            order_type = str(req.get("order_type") or ("FUND" if req.get("plan_id") is None else "PRODUCT"))
            if order_type == "FUND":
                funded, fund_req = _approve_fund_request_sync(
                    mongo_db, order_id,
                    utr=utr if utr != "N/A" else None,
                    transaction_id=txn_id if txn_id != "N/A" else None,
                    sender_name=sender_name,
                    payment_time=payment_time,
                )
                if not funded:
                    _json_response(handler, 200, {
                        "ok": True,
                        "verified": False,
                        "status": str(fund_req.get("status") or "ALREADY_PROCESSED"),
                        "message": "This payment was already processed.",
                    })
                    return True
                updated_user = mongo_db.users.find_one({"_id": uid}) or {}
                _json_response(handler, 200, {
                    "ok": True,
                    "verified": True,
                    "status": "APPROVED",
                    "order_type": "FUND",
                    "amount_paise": int(fund_req.get("amount_requested") or 0),
                    "balance_paise": int(updated_user.get("balance") or 0),
                    "message": "Wallet topped up successfully!",
                })
                return True

            # PRODUCT order fulfillment (atomic PENDING -> PROCESSING claim)
            sets: Dict[str, Any] = {
                "status": "PROCESSING",
                "sender_name": sender_name,
                "payment_time": payment_time,
                "transaction_id": txn_id if txn_id != "N/A" else None,
            }
            if utr != "N/A":
                sets["utr"] = utr
            sets = {k: v for k, v in sets.items() if v is not None}
            try:
                claimed = mongo_db.fund_requests.find_one_and_update(
                    {"order_id": order_id, "status": "PENDING"},
                    {"$set": sets},
                    return_document=ReturnDocument.AFTER,
                )
            except DuplicateKeyError:
                _json_response(handler, 409, {
                    "ok": False,
                    "verified": False,
                    "status": "REJECTED_DUPLICATE_UTR",
                    "error": "Duplicate payment reference detected.",
                })
                return True
            if not claimed:
                _json_response(handler, 200, {
                    "ok": True,
                    "verified": False,
                    "status": "ALREADY_PROCESSING",
                    "message": "This payment is already being fulfilled.",
                })
                return True

            amount_paise = int(claimed.get("amount_requested") or 0)
            ok, msg, info = _claim_and_deliver_key_sync(
                mongo_db, uid, int(claimed["plan_id"]), amount_paise,
                panel_api_settings_getter=panel_api_settings_getter,
            )
            if not ok:
                mongo_db.fund_requests.update_one(
                    {"order_id": order_id},
                    {"$set": {"status": "PAID_NO_STOCK", "resolved_date": datetime.now().isoformat()}},
                )
                _json_response(handler, 200, {
                    "ok": True,
                    "verified": True,
                    "status": "PAID_NO_STOCK",
                    "order_type": "PRODUCT",
                    "message": "Payment verified, but stock ran out! Contact support with your Order ID.",
                    "order_id": order_id,
                })
                return True

            mongo_db.fund_requests.update_one(
                {"order_id": order_id},
                {"$set": {
                    "status": "PAID",
                    "delivered_key": info["key"],
                    "resolved_date": datetime.now().isoformat(),
                }},
            )
            mongo_db.users.update_one({"_id": uid}, {"$inc": {"total_spent": amount_paise}})
            _json_response(handler, 200, {
                "ok": True,
                "verified": True,
                "status": "PAID",
                "order_type": "PRODUCT",
                "key": info["key"],
                "product": info["product"],
                "duration": info["duration"],
                "expiry": info["expiry"],
                "download_link": info["download_link"],
                "amount_paise": amount_paise,
                "message": "Payment verified & key delivered!",
            })
            return True

        # ── Authenticated: Redeem Promo ─────────────────────────────────
        if raw_path == "/api/promo/redeem" and method == "POST":
            auth = require_auth()
            if not auth:
                return True
            auth_user, _ = auth
            uid = auth_user["id"]
            if not check_maintenance(uid):
                return True
            body = _read_json_body(handler)
            if body is None:
                _json_response(handler, 400, {"ok": False, "error": "Invalid JSON body."})
                return True
            code = str(body.get("code") or "").strip().upper()
            if not code or len(code) > 64:
                _json_response(handler, 400, {"ok": False, "error": "Enter a valid promo code."})
                return True

            promo = mongo_db.promo_codes.find_one({"_id": code})
            if not promo:
                _json_response(handler, 404, {"ok": False, "error": "Invalid promo code."})
                return True
            if int(promo.get("current_uses", 0)) >= int(promo.get("max_uses", 0)):
                _json_response(handler, 400, {"ok": False, "error": "Promo code usage limit reached."})
                return True
            if mongo_db.redeemed_promos.find_one({"user_id": uid, "code": code}):
                _json_response(handler, 400, {"ok": False, "error": "You already redeemed this promo code."})
                return True

            try:
                mongo_db.redeemed_promos.insert_one({
                    "user_id": uid, "code": code, "redeemed_at": datetime.now().isoformat(),
                })
            except DuplicateKeyError:
                _json_response(handler, 400, {"ok": False, "error": "You already redeemed this promo code."})
                return True

            inc_res = mongo_db.promo_codes.update_one(
                {"_id": code, "current_uses": {"$lt": int(promo.get("max_uses", 0))}},
                {"$inc": {"current_uses": 1}},
            )
            if inc_res.modified_count != 1:
                mongo_db.redeemed_promos.delete_one({"user_id": uid, "code": code})
                _json_response(handler, 400, {"ok": False, "error": "Promo code usage limit reached."})
                return True

            reward = int(promo.get("reward_paise") or 0)
            updated = mongo_db.users.find_one_and_update(
                {"_id": uid},
                {"$inc": {"balance": reward}},
                return_document=ReturnDocument.AFTER,
            ) or {}
            _json_response(handler, 200, {
                "ok": True,
                "reward_paise": reward,
                "balance_paise": int(updated.get("balance") or 0),
                "message": f"Promo redeemed! Rs. {reward / 100:.2f} added to wallet.",
            })
            return True

        # ── Authenticated: Open Support Ticket ──────────────────────────
        if raw_path == "/api/ticket" and method == "POST":
            auth = require_auth()
            if not auth:
                return True
            auth_user, _ = auth
            uid = auth_user["id"]
            body = _read_json_body(handler)
            if body is None:
                _json_response(handler, 400, {"ok": False, "error": "Invalid JSON body."})
                return True
            message = str(body.get("message") or "").strip()
            if len(message) < 5 or len(message) > 1500:
                _json_response(handler, 400, {"ok": False, "error": "Message must be between 5 and 1500 characters."})
                return True
            tid = _next_seq_sync(mongo_db, "tickets")
            mongo_db.tickets.insert_one({
                "_id": tid,
                "user_id": uid,
                "message": message,
                "reply": None,
                "source": "mini_app",
                "status": "OPEN",
                "admin_pins": [],
                "created_at": datetime.now().isoformat(),
                "resolved_at": None,
            })
            # Notify & pin in admin Telegram chats in background so HTTP responds instantly
            threading.Thread(
                target=_notify_admins_ticket_sync,
                kwargs={
                    "mongo_db": mongo_db,
                    "bot_token": bot_token,
                    "admin_ids": admin_ids,
                    "ticket_id": tid,
                    "auth_user": auth_user,
                    "message": message,
                },
                daemon=True,
            ).start()
            _json_response(handler, 200, {
                "ok": True,
                "ticket_id": tid,
                "message": f"Ticket #{tid} opened! Admin has been notified on Telegram.",
            })
            return True

        _json_response(handler, 404, {"ok": False, "error": "API endpoint not found."})
        return True
    except Exception as exc:
        logger.exception("Mini App API error on %s: %s", raw_path, exc)
        _json_response(handler, 500, {"ok": False, "error": "Internal server error."})
        return True
