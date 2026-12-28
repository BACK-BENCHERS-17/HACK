#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Client for the AnixMods / Panel Platform API v1 (catalog -> balance -> generate).

Rules:
- Never send ``price`` in POST /api/v1/generate (server calculates price).
- Never log or expose the bearer API key in exceptions or messages.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
import requests

DEFAULT_PANEL_API_BASE = "https://anixmodspanel.lol"
_TIMEOUT = (5.0, 15.0)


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
        resp = requests.request(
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


def fetch_balance(base_url: str, api_key: str) -> str:
    """Return decimal USD balance string from GET /api/v1/balance."""
    payload = _request_json("GET", base_url, api_key, "/api/v1/balance")
    data = payload.get("data")
    if isinstance(data, dict) and data.get("balance") is not None:
        return str(data["balance"])
    if payload.get("balance") is not None:
        return str(payload["balance"])
    return "0.00"


def fetch_catalog(base_url: str, api_key: str) -> List[Dict[str, Any]]:
    """Return normalized list of reseller API products from GET /api/v1/catalog."""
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
        stock_val = row.get("stock")
        in_stock_flag = row.get("in_stock")
        if isinstance(in_stock_flag, bool):
            in_stock = in_stock_flag
        elif isinstance(stock_val, (int, float)):
            in_stock = stock_val > 0
        elif isinstance(stock_val, str):
            in_stock = stock_val.strip().lower() not in ("0", "out", "out of stock", "false", "no")
        else:
            in_stock = True
        items.append({
            "id": str(raw_id).strip(),
            "name": str(row.get("name") or row.get("title") or f"Product #{raw_id}").strip(),
            "duration": str(row.get("duration") or row.get("validity") or "").strip(),
            "price": str(row.get("price") or "").strip(),
            "in_stock": in_stock,
        })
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
