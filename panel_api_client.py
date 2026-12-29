#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Client for the AnixMods / Panel Platform API v1 (catalog -> balance -> generate).

Optimizations:
- Persistent thread-safe ``requests.Session`` with keep-alive connection pooling
  (eliminates repeated TCP/TLS handshakes on every button tap).
- Built-in TTL caches for catalog (5 min) and balance (20 sec), with automatic
  balance invalidation after ``generate_keys()``.

Rules:
- Never send ``price`` in POST /api/v1/generate (server calculates price).
- Never log or expose the bearer API key in exceptions or messages.
"""

from __future__ import annotations

import hashlib
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import requests
from requests.adapters import HTTPAdapter

DEFAULT_PANEL_API_BASE = "https://anixmodspanel.lol"
_TIMEOUT = (4.0, 12.0)
_CATALOG_TTL = 300.0  # 5 minutes
_BALANCE_TTL = 20.0   # 20 seconds

_SESSION_LOCK = threading.Lock()
_SESSION: Optional[requests.Session] = None

_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_BALANCE_CACHE: Dict[str, Tuple[float, str]] = {}


def _get_session() -> requests.Session:
    global _SESSION
    if _SESSION is None:
        with _SESSION_LOCK:
            if _SESSION is None:
                s = requests.Session()
                adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=1)
                s.mount("https://", adapter)
                s.mount("http://", adapter)
                s.headers.update({"Accept": "application/json", "Connection": "keep-alive"})
                _SESSION = s
    return _SESSION


def _cache_key(base_url: str, api_key: str) -> str:
    raw = f"{normalize_base_url(base_url)}::{str(api_key or '').strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def clear_caches(base_url: Optional[str] = None, api_key: Optional[str] = None):
    """Clear cached catalog & balance entries (all, or for one credential)."""
    with _CACHE_LOCK:
        if base_url and api_key:
            ck = _cache_key(base_url, api_key)
            _CATALOG_CACHE.pop(ck, None)
            _BALANCE_CACHE.pop(ck, None)
        else:
            _CATALOG_CACHE.clear()
            _BALANCE_CACHE.clear()


class PanelAPIError(Exception):
    """Generic Panel API failure."""


class PanelAuthError(PanelAPIError):
    """Invalid or revoked bearer API key (401/403)."""


class PanelInsufficientBalanceError(PanelAPIError):
    """Reseller API wallet balance is too low to generate the key."""


class PanelOutOfStockError(PanelAPIError):
    """Remote API product is currently out of stock."""


def normalize_base_url(raw: Optional[str]) -> str:
    val = str(raw or "").strip().rstrip("/")
    if not val:
        return DEFAULT_PANEL_API_BASE
    return val


def _extract_error_message(resp: requests.Response) -> str:
    try:
        payload = resp.json()
        err = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(err, dict):
            code = str(err.get("code") or "")
            msg = str(err.get("message") or "")
            return f"{code}: {msg}".strip(": ") or f"HTTP {resp.status_code}"
        if isinstance(err, str) and err:
            return err
        if isinstance(payload, dict) and payload.get("message"):
            return str(payload["message"])
    except Exception:
        pass
    return f"HTTP {resp.status_code}"


def _request_json(
    method: str,
    base_url: str,
    api_key: str,
    path: str,
    *,
    json_body: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    key = str(api_key or "").strip()
    if not key:
        raise PanelAuthError("Panel API key is not configured.")
    base = normalize_base_url(base_url)
    if not base.lower().startswith("https://"):
        raise PanelAPIError("Panel API base URL must use HTTPS.")

    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {key}",
    }
    try:
        resp = _get_session().request(
            method.upper(),
            f"{base}{path}",
            headers=headers,
            json=json_body,
            timeout=_TIMEOUT,
        )
    except requests.Timeout as exc:
        raise PanelAPIError("Panel API request timed out.") from exc
    except requests.RequestException as exc:
        raise PanelAPIError("Could not reach Panel API server.") from exc

    if resp.status_code in (401, 403):
        raise PanelAuthError("Invalid or unauthorized Panel API key.")

    if resp.status_code >= 400:
        msg = _extract_error_message(resp)
        low = msg.lower()
        if "balance" in low or "insufficient" in low or "fund" in low:
            raise PanelInsufficientBalanceError(msg)
        if "stock" in low or "sold out" in low or "unavailable" in low:
            raise PanelOutOfStockError(msg)
        raise PanelAPIError(msg)

    try:
        payload = resp.json()
    except ValueError as exc:
        raise PanelAPIError("Panel API returned invalid JSON.") from exc
    if not isinstance(payload, dict):
        raise PanelAPIError("Unexpected Panel API response format.")
    return payload


def fetch_balance(
    base_url: str,
    api_key: str,
    *,
    use_cache: bool = False,
    ttl: float = _BALANCE_TTL,
) -> str:
    """Return decimal USD balance string from GET /api/v1/balance."""
    ck = _cache_key(base_url, api_key)
    now = time.monotonic()
    if use_cache:
        with _CACHE_LOCK:
            hit = _BALANCE_CACHE.get(ck)
            if hit and hit[0] > now:
                return hit[1]
    payload = _request_json("GET", base_url, api_key, "/api/v1/balance")
    data = payload.get("data")
    if isinstance(data, dict) and data.get("balance") is not None:
        bal = str(data["balance"])
    elif payload.get("balance") is not None:
        bal = str(payload["balance"])
    else:
        bal = "0.00"
    with _CACHE_LOCK:
        _BALANCE_CACHE[ck] = (now + max(1.0, ttl), bal)
    return bal


def _extract_duration(row: Dict[str, Any]) -> str:
    for k in ("duration", "validity", "validity_text", "duration_label", "period", "time"):
        v = row.get(k)
        if v not in (None, ""):
            return str(v).strip()
    if row.get("duration_hours"):
        h = row["duration_hours"]
        return f"{h} Hour" + ("" if str(h) == "1" else "s")
    if row.get("hours"):
        h = row["hours"]
        return f"{h} Hour" + ("" if str(h) == "1" else "s")
    if row.get("duration_days"):
        d = row["duration_days"]
        return f"{d} Day" + ("" if str(d) == "1" else "s")
    if row.get("days"):
        d = row["days"]
        return f"{d} Day" + ("" if str(d) == "1" else "s")
    return ""


def fetch_catalog(
    base_url: str,
    api_key: str,
    *,
    use_cache: bool = False,
    ttl: float = _CATALOG_TTL,
) -> List[Dict[str, Any]]:
    """Return normalized reseller API products with full metadata from GET /api/v1/catalog."""
    ck = _cache_key(base_url, api_key)
    now = time.monotonic()
    if use_cache:
        with _CACHE_LOCK:
            hit = _CATALOG_CACHE.get(ck)
            if hit and hit[0] > now:
                return list(hit[1])

    payload = _request_json("GET", base_url, api_key, "/api/v1/catalog")
    raw_items = payload.get("data")
    if raw_items is None:
        raw_items = payload.get("products") or payload.get("items") or []
    if not isinstance(raw_items, list):
        return []

    items: List[Dict[str, Any]] = []
    for row in raw_items:
        if not isinstance(row, dict):
            continue
        raw_id = row.get("product_id") if row.get("product_id") is not None else row.get("id")
        if raw_id is None:
            continue
        stock_val = row.get("stock") if row.get("stock") is not None else row.get("available_stock")
        if stock_val is None:
            stock_val = row.get("quantity")
        in_stock_flag = row.get("in_stock")
        if isinstance(in_stock_flag, bool):
            in_stock = in_stock_flag
        elif isinstance(stock_val, (int, float)):
            in_stock = stock_val > 0
        elif isinstance(stock_val, str):
            in_stock = stock_val.strip().lower() not in ("0", "out", "out of stock", "false", "no")
        else:
            in_stock = True
        price_raw = row.get("price") if row.get("price") is not None else (row.get("cost") or row.get("rate") or "")
        items.append({
            "id": str(raw_id).strip(),
            "name": str(row.get("name") or row.get("product_name") or row.get("title") or f"Product #{raw_id}").strip(),
            "duration": _extract_duration(row),
            "price": str(price_raw).strip(),
            "currency": str(row.get("currency") or "USD").strip().upper(),
            "stock": str(stock_val).strip() if stock_val not in (None, "") else ("In Stock" if in_stock else "Out"),
            "in_stock": in_stock,
            "category": str(row.get("category") or row.get("game") or row.get("platform") or "").strip(),
            "description": str(row.get("description") or "").strip()[:200],
        })
    with _CACHE_LOCK:
        _CATALOG_CACHE[ck] = (now + max(1.0, ttl), list(items))
    return items


def generate_keys(
    base_url: str,
    api_key: str,
    product_id: str | int,
    quantity: int = 1,
) -> List[str]:
    """Generate license keys via POST /api/v1/generate (never sends price)."""
    pid_raw = str(product_id).strip()
    if not pid_raw:
        raise PanelAPIError("API product_id is missing.")
    # Preserve numeric IDs as ints to match the Panel API docs example
    pid_payload: Any = int(pid_raw) if pid_raw.isdigit() else pid_raw
    qty = max(1, min(10, int(quantity)))

    payload = _request_json(
        "POST",
        base_url,
        api_key,
        "/api/v1/generate",
        json_body={"product_id": pid_payload, "quantity": qty},
    )
    # Balance changed after generating keys — invalidate balance cache
    with _CACHE_LOCK:
        _BALANCE_CACHE.pop(_cache_key(base_url, api_key), None)

    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    raw_keys = data.get("keys") if isinstance(data, dict) else None
    if not isinstance(raw_keys, list) or not raw_keys:
        single = data.get("key") if isinstance(data, dict) else None
        raw_keys = [single] if single else []

    out: List[str] = []
    for item in raw_keys:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, dict):
            k = item.get("key") or item.get("value") or item.get("code")
            if k and str(k).strip():
                out.append(str(k).strip())

    if not out:
        raise PanelAPIError("Panel API did not return any keys.")
    return out
