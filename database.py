import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import List, Tuple, Dict, Any, Optional

from pymongo import MongoClient, ASCENDING, DESCENDING, ReturnDocument, UpdateOne
from pymongo.errors import DuplicateKeyError
from bson.json_util import dumps as bson_dumps

import dns.resolver
dns.resolver.default_resolver = dns.resolver.Resolver(configure=False)
dns.resolver.default_resolver.nameservers = ['8.8.8.8']

from config import MONGO_URI, MONGO_DB_NAME

logger = logging.getLogger(__name__)


class DatabaseManager:
    """Async wrapper for MongoDB-backed data layer."""

    AUTO_ID_COLLECTIONS = (
        "products", "plans", "keys", "purchases",
        "fund_requests", "tickets", "admin_logs",
    )

    SETTINGS_CACHE_TTL = 30.0
    USER_SEEN_TTL = 60.0
    BAN_CACHE_TTL = 30.0

    def __init__(self):
        self.client = MongoClient(
            MONGO_URI,
            minPoolSize=1,
            maxPoolSize=12,
            maxIdleTimeMS=45000,
            serverSelectionTimeoutMS=5000,
            connectTimeoutMS=5000,
            socketTimeoutMS=10000,
            retryWrites=True,
        )
        self.db = self.client[MONGO_DB_NAME]
        self._settings_cache: Dict[str, Tuple[float, Any]] = {}
        self._user_seen_at: Dict[int, float] = {}
        self._ban_cache: Dict[int, Tuple[float, bool]] = {}
        self._init_indexes()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _init_indexes(self):
        # A single stale/duplicate index must not prevent unrelated indexes
        # from being created. This is especially important during migration
        # from the old payment service.
        try:
            self.db.fund_requests.update_many(
                {"utr": None}, {"$unset": {"utr": ""}}
            )
            self.db.fund_requests.update_many(
                {"transaction_id": None}, {"$unset": {"transaction_id": ""}}
            )
        except Exception as exc:
            logger.warning(f"Payment reference cleanup warning: {exc}")

        index_operations = [
            ("products.name", lambda: self.db.products.create_index("name", unique=True)),
            ("keys.key_value", lambda: self.db.keys.create_index("key_value", unique=True)),
            ("fund_requests.utr", lambda: self.db.fund_requests.create_index("utr", unique=True, sparse=True)),
            ("fund_requests.order_id", lambda: self.db.fund_requests.create_index("order_id", unique=True, sparse=True)),
            ("fund_requests.transaction_id", lambda: self.db.fund_requests.create_index("transaction_id", unique=True, sparse=True)),
            ("users.verified", lambda: self.db.users.create_index("verified")),
            ("users.total_spent", lambda: self.db.users.create_index("total_spent")),
            ("users.user_id", lambda: self.db.users.create_index("user_id")),
            ("users.last_broadcast_status", lambda: self.db.users.create_index("last_broadcast_status")),
            ("products.type/is_active", lambda: self.db.products.create_index([("is_active", ASCENDING), ("type", ASCENDING)])),
            ("plans.product_id", lambda: self.db.plans.create_index("product_id")),
            ("keys.plan_id/is_sold", lambda: self.db.keys.create_index([("plan_id", ASCENDING), ("is_sold", ASCENDING)])),
            ("purchases.user_id", lambda: self.db.purchases.create_index("user_id")),
            ("fund_requests.status", lambda: self.db.fund_requests.create_index("status")),
            ("tickets.status", lambda: self.db.tickets.create_index("status")),
            ("redeemed_promos.user_id/code", lambda: self.db.redeemed_promos.create_index([("user_id", ASCENDING), ("code", ASCENDING)], unique=True)),
        ]
        for name, operation in index_operations:
            try:
                operation()
            except Exception as exc:
                logger.warning(f"Index init warning for {name}: {exc}")

    async def _next_id(self, name: str) -> int:
        def _op():
            doc = self.db.counters.find_one_and_update(
                {"_id": name},
                {"$inc": {"seq": 1}},
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
            return doc["seq"]
        return await asyncio.to_thread(_op)

    @staticmethod
    def _wrap(doc: Optional[dict]) -> dict:
        if not doc:
            return {}
        if "_id" in doc and "id" not in doc and isinstance(doc["_id"], int):
            doc["id"] = doc["_id"]
        return doc

    def _wrap_many(self, cursor) -> List[dict]:
        return [self._wrap(d) for d in cursor]

    # ------------------------------------------------------------------
    # Settings (key/value with short TTL in-memory cache)
    # ------------------------------------------------------------------
    def _ensure_caches(self):
        if not hasattr(self, "_settings_cache"):
            self._settings_cache = {}
        if not hasattr(self, "_user_seen_at"):
            self._user_seen_at = {}
        if not hasattr(self, "_ban_cache"):
            self._ban_cache = {}

    async def seed_default_settings(self, defaults: Dict[str, Any]):
        self._ensure_caches()
        def _op():
            for k, v in defaults.items():
                if not self.db.settings.find_one({"_id": k}):
                    self.db.settings.insert_one({"_id": k, "value": v})
        await asyncio.to_thread(_op)
        self._settings_cache.clear()

    async def get_setting(self, key: str, default: str = "") -> str:
        self._ensure_caches()
        now = time.monotonic()
        cached = self._settings_cache.get(key)
        if cached is not None and (now - cached[0]) < self.SETTINGS_CACHE_TTL:
            return cached[1] if cached[1] is not None else default
        def _op():
            doc = self.db.settings.find_one({"_id": key})
            return doc["value"] if doc and doc.get("value") is not None else None
        val = await asyncio.to_thread(_op)
        # Only cache values that exist (so missing keys return each caller's default accurately).
        if val is not None:
            self._settings_cache[key] = (now, val)
            return val
        self._settings_cache.pop(key, None)
        return default

    async def set_setting(self, key: str, value: Any):
        self._ensure_caches()
        await asyncio.to_thread(self.db.settings.update_one,
                                {"_id": key}, {"$set": {"value": value}}, True)
        if value is None:
            self._settings_cache.pop(key, None)
        else:
            self._settings_cache[key] = (time.monotonic(), value)

    # ------------------------------------------------------------------
    # Admin logs
    # ------------------------------------------------------------------
    async def log_admin_action(self, admin_id: int, action: str, target: str):
        try:
            _id = await self._next_id("admin_logs")
            await asyncio.to_thread(self.db.admin_logs.insert_one, {
                "_id": _id,
                "admin_id": admin_id,
                "action": action,
                "target": target,
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error logging admin action: {e}")

    # ------------------------------------------------------------------
    # Users
    # ------------------------------------------------------------------
    async def add_user(self, user_id: int, username: str, first_name: str,
                  referrer_id: Optional[int] = None) -> bool:
        self._ensure_caches()
        now = time.monotonic()
        # Avoid a blocking MongoDB write on every single button tap from active users.
        if referrer_id is None:
            last_seen = self._user_seen_at.get(user_id)
            if last_seen is not None and (now - last_seen) < self.USER_SEEN_TTL:
                return False
        def _op():
            now_iso = datetime.now().isoformat()
            result = self.db.users.update_one(
                {"_id": user_id},
                {
                    "$set": {
                        "user_id": user_id,
                        "chat_id": user_id,
                        "username": username,
                        "first_name": first_name,
                        "last_active": now_iso,
                    },
                    "$setOnInsert": {
                        "_id": user_id,
                        "joined_date": now_iso,
                        "balance": 0,
                        "is_banned": 0,
                        # Kept for compatibility with existing records; phone
                        # verification is no longer required for bot access.
                        "verified": 1,
                        "total_spent": 0,
                        "referrer_id": referrer_id,
                        "total_referrals": 0,
                        "referral_earnings": 0,
                    },
                },
                upsert=True,
            )
            is_new = result.upserted_id is not None
            if is_new and referrer_id:
                self.db.users.update_one(
                    {"_id": referrer_id},
                    {"$inc": {"total_referrals": 1}},
                )
            return is_new
        is_new = await asyncio.to_thread(_op)
        if len(self._user_seen_at) > 50000:
            self._user_seen_at.clear()
        self._user_seen_at[user_id] = time.monotonic()
        return is_new

    async def get_user(self, user_id: int) -> dict:
        def _op():
            doc = self.db.users.find_one({"_id": user_id})
            if not doc: return {}
            doc.setdefault("user_id", doc["_id"])
            return doc
        return await asyncio.to_thread(_op)

    async def update_balance(self, user_id: int, amount: int):
        await asyncio.to_thread(self.db.users.update_one,
                                {"_id": user_id}, {"$inc": {"balance": amount}})

    async def is_user_banned(self, user_id: int) -> bool:
        """Fast cached ban check for the per-click access guard."""
        self._ensure_caches()
        now = time.monotonic()
        cached = self._ban_cache.get(user_id)
        if cached is not None and (now - cached[0]) < self.BAN_CACHE_TTL:
            return cached[1]
        def _op():
            doc = self.db.users.find_one({"_id": user_id}, {"is_banned": 1})
            return bool(doc and doc.get("is_banned", 0))
        banned = await asyncio.to_thread(_op)
        if len(self._ban_cache) > 50000:
            self._ban_cache.clear()
        self._ban_cache[user_id] = (now, banned)
        return banned

    async def ban_user(self, user_id: int, state: int):
        self._ensure_caches()
        await asyncio.to_thread(self.db.users.update_one,
                                {"_id": user_id}, {"$set": {"is_banned": int(state)}})
        self._ban_cache[user_id] = (time.monotonic(), bool(int(state)))

    async def verify_user(self, user_id: int):
        await asyncio.to_thread(self.db.users.update_one,
                                {"_id": user_id}, {"$set": {"verified": 1}})

    async def get_all_users_count(self) -> int:
        return await asyncio.to_thread(self.db.users.count_documents, {})

    async def get_all_user_ids(self) -> List[int]:
        def _op():
            users = self.db.users.find({}, {"_id": 1, "user_id": 1})
            return list(dict.fromkeys(u.get("user_id") or u["_id"] for u in users))
        return await asyncio.to_thread(_op)

    async def record_broadcast_result(self, user_id: int, status: str, error: str = ""):
        """Persist the latest broadcast result using the indexed primary key."""
        now_iso = datetime.now().isoformat()
        await asyncio.to_thread(
            self.db.users.update_one,
            {"_id": user_id},
            {"$set": {
                "last_broadcast_status": status,
                "last_broadcast_error": error[:500],
                "last_broadcast_at": now_iso,
            }},
        )

    async def bulk_record_broadcast_results(self, results: List[Tuple[int, str, str]]):
        """Batch-persist broadcast diagnostics in one fast unordered bulk_write."""
        if not results:
            return
        now_iso = datetime.now().isoformat()
        ops = [
            UpdateOne(
                {"_id": uid},
                {"$set": {
                    "last_broadcast_status": status,
                    "last_broadcast_error": (err or "")[:500],
                    "last_broadcast_at": now_iso,
                }},
            )
            for uid, status, err in results
        ]
        def _op():
            self.db.users.bulk_write(ops, ordered=False)
        await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Staff / Sub-Admins
    # ------------------------------------------------------------------
    async def add_staff(self, user_id: int):
        await asyncio.to_thread(self.db.users.update_one,
                                {"_id": user_id}, {"$set": {"is_staff": 1}})

    async def remove_staff(self, user_id: int):
        await asyncio.to_thread(self.db.users.update_one,
                                {"_id": user_id}, {"$set": {"is_staff": 0}})

    async def is_staff(self, user_id: int) -> bool:
        def _op():
            user = self.db.users.find_one({"_id": user_id}, {"is_staff": 1})
            return bool(user and user.get("is_staff", 0))
        return await asyncio.to_thread(_op)

    async def get_all_staff(self) -> List[dict]:
        return await asyncio.to_thread(lambda: list(self.db.users.find({"is_staff": 1})))

    # ------------------------------------------------------------------
    # Resellers
    # ------------------------------------------------------------------
    async def set_reseller(self, user_id: int, days: int, discount: float):
        def _op():
            expiry = (datetime.now() + timedelta(days=days)).isoformat()
            self.db.users.update_one(
                {"_id": user_id},
                {"$set": {
                    "is_reseller": True,
                    "reseller_expiry": expiry,
                    "reseller_discount": float(discount)
                }}
            )
        await asyncio.to_thread(_op)

    async def remove_reseller(self, user_id: int):
        await asyncio.to_thread(self.db.users.update_one,
                                {"_id": user_id}, {"$set": {"is_reseller": False}})

    async def get_resellers(self) -> List[dict]:
        return await asyncio.to_thread(lambda: list(self.db.users.find({"is_reseller": True})))

    async def is_active_reseller(self, user_id: int) -> Tuple[bool, float]:
        def _op():
            user = self.db.users.find_one({"_id": user_id})
            if not user or not user.get("is_reseller"):
                return False, 0.0
            expiry_str = user.get("reseller_expiry")
            if not expiry_str: return False, 0.0
            try:
                expiry = datetime.fromisoformat(expiry_str)
                if datetime.now() < expiry:
                    return True, float(user.get("reseller_discount", 0.0))
            except Exception: pass
            return False, 0.0
        return await asyncio.to_thread(_op)

    async def find_user_by_id_or_username(self, query: str) -> Optional[dict]:
        def _op():
            if not query: return None
            if query.isdigit():
                user = self.db.users.find_one({"_id": int(query)})
                if user: return user
            clean_uname = query.replace("@", "").strip()
            return self.db.users.find_one({"username": {"$regex": f"^{clean_uname}$", "$options": "i"}})
        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Promo codes
    # ------------------------------------------------------------------
    async def create_promo(self, code: str, reward_paise: int, max_uses: int) -> bool:
        def _op():
            if self.db.promo_codes.find_one({"_id": code}):
                return False
            self.db.promo_codes.insert_one({
                "_id": code,
                "reward_paise": reward_paise,
                "max_uses": max_uses,
                "current_uses": 0,
                "created_at": datetime.now().isoformat(),
            })
            return True
        return await asyncio.to_thread(_op)

    async def redeem_promo(self, user_id: int, code: str) -> Tuple[bool, str, int]:
        def _op():
            promo = self.db.promo_codes.find_one({"_id": code})
            if not promo: return False, "Invalid Promo Code.", 0
            if promo["current_uses"] >= promo["max_uses"]:
                return False, "Promo Code has reached its maximum uses.", 0
            already = self.db.redeemed_promos.find_one({"user_id": user_id, "code": code})
            if already: return False, "You have already redeemed this code.", 0
            reward = int(promo["reward_paise"])
            self.db.users.update_one({"_id": user_id}, {"$inc": {"balance": reward}})
            self.db.promo_codes.update_one({"_id": code}, {"$inc": {"current_uses": 1}})
            self.db.redeemed_promos.insert_one({
                "user_id": user_id, "code": code,
                "redeemed_at": datetime.now().isoformat(),
            })
            return True, "Success", reward
        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Leaderboard
    # ------------------------------------------------------------------
    async def get_leaderboard(self) -> List[dict]:
        def _op():
            cursor = self.db.users.find(
                {"total_spent": {"$gt": 0}},
                {"first_name": 1, "total_spent": 1},
            ).sort("total_spent", DESCENDING).limit(10)
            return [{"first_name": d.get("first_name") or "User", "total_spent": d.get("total_spent", 0)} for d in cursor]
        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Products
    # ------------------------------------------------------------------
    @staticmethod
    def _normalize_product_type(p_type: Optional[str]) -> str:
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

    async def get_active_products_by_cat(self, cat: str) -> List[dict]:
        def _op():
            # Strictly isolate products per category: 'root', 'nonroot', 'ios', 'pc'.
            # Only products explicitly set to 'both' appear in all categories.
            query: Dict[str, Any] = {"is_active": 1}
            norm_cat = self._normalize_product_type(cat)
            if norm_cat in ("root", "nonroot", "ios", "pc"):
                query["type"] = {"$in": [norm_cat, "both"]}
            return self._wrap_many(self.db.products.find(query).sort("name", ASCENDING))
        return await asyncio.to_thread(_op)

    async def get_active_products(self) -> List[dict]:
        return await asyncio.to_thread(lambda: self._wrap_many(self.db.products.find({"is_active": 1}).sort("name", ASCENDING)))

    async def get_all_products(self) -> List[dict]:
        return await asyncio.to_thread(lambda: self._wrap_many(self.db.products.find({}).sort("name", ASCENDING)))

    async def get_product(self, prod_id: int) -> dict:
        return await asyncio.to_thread(lambda: self._wrap(self.db.products.find_one({"_id": int(prod_id)})))

    async def add_product(self, name: str, desc: str, p_type: str = "root") -> int:
        _id = await self._next_id("products")
        norm_type = self._normalize_product_type(p_type)
        def _op():
            try:
                self.db.products.insert_one({
                    "_id": _id, "name": name, "description": desc,
                    "type": norm_type,
                    "is_active": 1, "image_url": None, "media_url": None, "media_type": None,
                    "demo_url": None, "demo_type": None,
                    "emoji_id": None, "emoji_fallback": None,
                    "download_link": None,
                })
            except DuplicateKeyError: pass
            return _id
        return await asyncio.to_thread(_op)

    async def update_product_category(self, prod_id: int, p_type: str):
        norm_type = self._normalize_product_type(p_type)
        await asyncio.to_thread(self.db.products.update_one, {"_id": int(prod_id)}, {"$set": {"type": norm_type}})

    async def update_product_media(self, prod_id: int, media_url: Optional[str], media_type: Optional[str]):
        update_doc: Dict[str, Any] = {"media_url": media_url, "media_type": media_type}
        if not media_url:
            update_doc["image_url"] = None
        await asyncio.to_thread(self.db.products.update_one, {"_id": int(prod_id)}, {"$set": update_doc})

    async def update_product_demo(self, prod_id: int, demo_url: Optional[str], demo_type: Optional[str]):
        await asyncio.to_thread(
            self.db.products.update_one,
            {"_id": int(prod_id)},
            {"$set": {"demo_url": demo_url, "demo_type": demo_type}},
        )

    async def update_product_emoji(self, prod_id: int, emoji_id: Optional[str], emoji_fallback: Optional[str] = None):
        await asyncio.to_thread(
            self.db.products.update_one,
            {"_id": int(prod_id)},
            {"$set": {"emoji_id": emoji_id, "emoji_fallback": emoji_fallback}},
        )

    async def update_product_download_link(self, prod_id: int, download_link: Optional[str]):
        await asyncio.to_thread(
            self.db.products.update_one,
            {"_id": int(prod_id)},
            {"$set": {"download_link": download_link}},
        )

    async def get_buyer_user_ids(self) -> List[int]:
        def _op():
            users = self.db.users.find({"total_spent": {"$gt": 0}}, {"_id": 1, "user_id": 1})
            return list(dict.fromkeys(u.get("user_id") or u["_id"] for u in users))
        return await asyncio.to_thread(_op)

    async def get_failed_broadcast_user_ids(self) -> List[int]:
        def _op():
            users = self.db.users.find({"last_broadcast_status": "FAILED"}, {"_id": 1, "user_id": 1})
            return list(dict.fromkeys(u.get("user_id") or u["_id"] for u in users))
        return await asyncio.to_thread(_op)

    async def toggle_product(self, prod_id: int):
        def _op():
            doc = self.db.products.find_one({"_id": int(prod_id)})
            if not doc: return
            new_state = 0 if doc.get("is_active", 1) == 1 else 1
            self.db.products.update_one({"_id": int(prod_id)}, {"$set": {"is_active": new_state}})
        await asyncio.to_thread(_op)

    async def delete_product(self, prod_id: int):
        def _op():
            p_id = int(prod_id)
            plan_ids = [p["_id"] for p in self.db.plans.find({"product_id": p_id}, {"_id": 1})]
            if plan_ids:
                self.db.keys.delete_many({"plan_id": {"$in": plan_ids}})
                self.db.plans.delete_many({"_id": {"$in": plan_ids}})
            self.db.products.delete_one({"_id": p_id})
        await asyncio.to_thread(_op)

    async def update_product_description(self, prod_id: int, new_desc: str):
        await asyncio.to_thread(self.db.products.update_one, {"_id": int(prod_id)}, {"$set": {"description": new_desc}})

    # ------------------------------------------------------------------
    # Plans
    # ------------------------------------------------------------------
    async def get_plans(self, prod_id: int) -> List[dict]:
        return await asyncio.to_thread(lambda: self._wrap_many(self.db.plans.find({"product_id": int(prod_id)}).sort("price", ASCENDING)))

    async def get_plan(self, plan_id: int) -> dict:
        def _op():
            plan = self.db.plans.find_one({"_id": int(plan_id)})
            if not plan: return {}
            plan = self._wrap(plan)
            prod = self.db.products.find_one({"_id": plan.get("product_id")})
            plan["product_name"] = prod["name"] if prod else "Unknown"
            return plan
        return await asyncio.to_thread(_op)

    async def add_plan(self, prod_id: int, duration: str, price: int):
        """Create a plan (manual mode only — keys delivered from local stock)."""
        _id = await self._next_id("plans")
        doc = {
            "_id": _id, "product_id": int(prod_id), "duration": duration, "price": int(price),
        }
        await asyncio.to_thread(self.db.plans.insert_one, doc)

    async def delete_plan(self, plan_id: int):
        def _op():
            p_id = int(plan_id)
            self.db.keys.delete_many({"plan_id": p_id})
            self.db.plans.delete_one({"_id": p_id})
        await asyncio.to_thread(_op)

    async def update_plan_api_product(
        self,
        plan_id: int,
        api_product_id: Optional[str],
        api_product_name: Optional[str] = None,
        api_enabled: bool = True,
    ):
        """Link or unlink an external Panel API product_id for automatic key generation."""
        sets: Dict[str, Any] = {
            "api_product_id": str(api_product_id).strip() if api_product_id else None,
            "api_enabled": bool(api_enabled and api_product_id),
        }
        if api_product_name is not None:
            sets["api_product_name"] = str(api_product_name).strip()[:120]
        elif not api_product_id:
            sets["api_product_name"] = None
        await asyncio.to_thread(
            self.db.plans.update_one,
            {"_id": int(plan_id)},
            {"$set": sets},
        )

    @staticmethod
    def _calc_expiry_iso(duration: str) -> Tuple[str, str]:
        """Parse human duration strings ('12 Hours', '1 Week', '1 Month', 'Lifetime') accurately."""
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

    async def record_api_key_purchase(
        self,
        user_id: int,
        plan_id: int,
        key_value: str,
        amount_paise: Optional[int] = None,
        api_product_id: Optional[str] = None,
    ) -> dict:
        """Persist a freshly generated Panel API key into keys + purchases."""
        def _op():
            plan = self.db.plans.find_one({"_id": int(plan_id)}) or {}
            product = self.db.products.find_one({"_id": plan.get("product_id")}) if plan else None
            product_name = product["name"] if product else "Unknown"
            duration = str(plan.get("duration") or "30 Days")
            purchase_date, expiry_date = self._calc_expiry_iso(duration)
            next_k = self.db.counters.find_one_and_update(
                {"_id": "keys"}, {"$inc": {"seq": 1}},
                upsert=True, return_document=ReturnDocument.AFTER,
            )
            key_id = next_k["seq"]
            try:
                self.db.keys.insert_one({
                    "_id": key_id,
                    "plan_id": int(plan_id),
                    "key_value": str(key_value),
                    "is_sold": 1,
                    "sold_to": int(user_id),
                    "purchase_date": purchase_date,
                    "expiry_date": expiry_date,
                    "source": "panel_api",
                    "api_product_id": str(api_product_id or ""),
                })
            except DuplicateKeyError:
                existing = self.db.keys.find_one({"key_value": str(key_value)})
                key_id = existing["_id"] if existing else key_id
            next_p = self.db.counters.find_one_and_update(
                {"_id": "purchases"}, {"$inc": {"seq": 1}},
                upsert=True, return_document=ReturnDocument.AFTER,
            )
            self.db.purchases.insert_one({
                "_id": next_p["seq"],
                "user_id": int(user_id),
                "plan_id": int(plan_id),
                "key_id": key_id,
                "amount": int(amount_paise if amount_paise is not None else plan.get("price", 0)),
                "purchase_date": purchase_date,
                "source": "panel_api",
            })
            return {
                "key": str(key_value),
                "expiry": expiry_date,
                "product": product_name,
                "duration": duration,
            }
        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Keys
    # ------------------------------------------------------------------
    async def add_keys(self, plan_id: int, keys: List[str]) -> int:
        def _op():
            count = 0
            for k in keys:
                if not k: continue
                try:
                    # Need unique IDs for each key. Calling _next_id in a loop is slow,
                    # but we are in a thread here.
                    # Actually, we can't call await inside a synchronous _op thread.
                    # We should get the next sequence and increment it ourselves or call counters multiple times.
                    # For simplicity, we'll just use a loop with synchronous find_one_and_update.
                    next_id_doc = self.db.counters.find_one_and_update(
                        {"_id": "keys"}, {"$inc": {"seq": 1}},
                        upsert=True, return_document=ReturnDocument.AFTER
                    )
                    _id = next_id_doc["seq"]
                    self.db.keys.insert_one({
                        "_id": _id, "plan_id": int(plan_id), "key_value": k,
                        "is_sold": 0, "sold_to": None, "purchase_date": None, "expiry_date": None,
                    })
                    count += 1
                except DuplicateKeyError: pass
            return count
        return await asyncio.to_thread(_op)

    async def get_stock_summary(self) -> Dict[str, List[Dict[str, Any]]]:
        def _op():
            products = list(self.db.products.find({"is_active": 1}).sort("name", ASCENDING))
            if not products:
                return {}
            prod_ids = [p["_id"] for p in products]
            plans_by_prod: Dict[Any, List[dict]] = {}
            plan_ids = []
            for pl in self.db.plans.find({"product_id": {"$in": prod_ids}}).sort("price", ASCENDING):
                plans_by_prod.setdefault(pl["product_id"], []).append(pl)
                plan_ids.append(pl["_id"])
            counts: Dict[Any, int] = {}
            if plan_ids:
                for row in self.db.keys.aggregate([
                    {"$match": {"plan_id": {"$in": plan_ids}, "is_sold": 0}},
                    {"$group": {"_id": "$plan_id", "count": {"$sum": 1}}},
                ]):
                    counts[row["_id"]] = int(row["count"])
            return {
                prod["name"]: [
                    {"duration": pl["duration"], "count": counts.get(pl["_id"], 0)}
                    for pl in plans_by_prod.get(prod["_id"], [])
                ]
                for prod in products
            }
        return await asyncio.to_thread(_op)

    async def get_stock_overview(self) -> List[Dict[str, Any]]:
        """Structured live stock in 3 batched MongoDB queries (zero N+1 latency)."""
        def _op():
            products = list(self.db.products.find({"is_active": 1}).sort("name", ASCENDING))
            if not products:
                return []
            prod_ids = [p["_id"] for p in products]
            plans_by_prod: Dict[Any, List[dict]] = {}
            plan_ids = []
            for pl in self.db.plans.find({"product_id": {"$in": prod_ids}}).sort("price", ASCENDING):
                plans_by_prod.setdefault(pl["product_id"], []).append(pl)
                plan_ids.append(pl["_id"])
            counts: Dict[Any, int] = {}
            if plan_ids:
                for row in self.db.keys.aggregate([
                    {"$match": {"plan_id": {"$in": plan_ids}, "is_sold": 0}},
                    {"$group": {"_id": "$plan_id", "count": {"$sum": 1}}},
                ]):
                    counts[row["_id"]] = int(row["count"])
            items = []
            for prod in products:
                plans_out = []
                total_ready = 0
                has_auto = False
                for plan in plans_by_prod.get(prod["_id"], []):
                    cnt = counts.get(plan["_id"], 0)
                    api_auto = bool(plan.get("api_enabled") and plan.get("api_product_id"))
                    total_ready += cnt
                    if api_auto:
                        has_auto = True
                    plans_out.append({
                        "id": int(plan["_id"]),
                        "duration": str(plan.get("duration") or "Plan"),
                        "price": int(plan.get("price") or 0),
                        "count": cnt,
                        "api_auto": api_auto,
                    })
                items.append({
                    "id": int(prod["_id"]),
                    "name": str(prod.get("name") or "Panel"),
                    "type": self._normalize_product_type(prod.get("type")),
                    "emoji_id": str(prod.get("emoji_id") or "").strip(),
                    "emoji_fallback": str(prod.get("emoji_fallback") or "").strip(),
                    "total_ready": total_ready,
                    "has_auto": has_auto,
                    "plans": plans_out,
                })
            return items
        return await asyncio.to_thread(_op)

    async def get_available_key_count(self, plan_id: int) -> int:
        return await asyncio.to_thread(self.db.keys.count_documents, {"plan_id": int(plan_id), "is_sold": 0})

    async def get_plan_keys(self, plan_id: int, status: str = "unsold", limit: int = 40) -> List[dict]:
        def _op():
            q: Dict[str, Any] = {"plan_id": int(plan_id)}
            st = str(status or "unsold").lower()
            if st == "unsold":
                q["is_sold"] = 0
            elif st == "sold":
                q["is_sold"] = 1
            return self._wrap_many(self.db.keys.find(q).sort("_id", DESCENDING).limit(max(1, min(200, int(limit)))))
        return await asyncio.to_thread(_op)

    async def delete_key(self, key_id: int) -> bool:
        def _op():
            res = self.db.keys.delete_one({"_id": int(key_id), "is_sold": 0})
            return bool(getattr(res, "deleted_count", 0) == 1)
        return await asyncio.to_thread(_op)

    async def clear_unsold_keys(self, plan_id: int) -> int:
        def _op():
            res = self.db.keys.delete_many({"plan_id": int(plan_id), "is_sold": 0})
            return int(getattr(res, "deleted_count", 0))
        return await asyncio.to_thread(_op)

    async def purchase_key_automated(self, user_id: int, plan_id: int) -> Tuple[bool, str, dict]:
        if plan_id is None:
            return False, "Plan ID missing in order details.", {}
        def _op():
            plan = self.db.plans.find_one({"_id": int(plan_id)})
            if not plan: return False, "Plan not found.", {}
            product = self.db.products.find_one({"_id": plan["product_id"]})
            product_name = product["name"] if product else "Unknown"
            key_doc = self.db.keys.find_one({"plan_id": int(plan_id), "is_sold": 0})
            if not key_doc: return False, "Out of stock.", {}
            purchase_date, expiry_date = self._calc_expiry_iso(str(plan.get("duration") or "30 Days"))
            claimed_key = self.db.keys.find_one_and_update(
                {"_id": key_doc["_id"], "is_sold": 0},
                {"$set": {
                    "is_sold": 1, "sold_to": user_id, "purchase_date": purchase_date, "expiry_date": expiry_date,
                }},
                return_document=ReturnDocument.AFTER,
            )
            if not claimed_key:
                return False, "Out of stock.", {}
            key_doc = claimed_key
            # Get next purchase ID synchronously in this thread
            next_p_doc = self.db.counters.find_one_and_update(
                {"_id": "purchases"}, {"$inc": {"seq": 1}},
                upsert=True, return_document=ReturnDocument.AFTER
            )
            self.db.purchases.insert_one({
                "_id": next_p_doc["seq"], "user_id": user_id, "plan_id": int(plan_id),
                "key_id": key_doc["_id"], "amount": int(plan["price"]), "purchase_date": purchase_date,
            })
            return True, "Success", {
                "key": key_doc["key_value"], "expiry": expiry_date,
                "product": product_name, "duration": plan["duration"]
            }

        ok, msg, info = await asyncio.to_thread(_op)
        return ok, msg, info

    async def get_user_keys(self, user_id: int, offset: int = 0, limit: int = 5) -> List[dict]:
        def _op():
            cursor = (self.db.keys.find({"sold_to": user_id}).sort("purchase_date", DESCENDING).skip(offset).limit(limit))
            out = []
            for k in cursor:
                plan = self.db.plans.find_one({"_id": k.get("plan_id")})
                prod = self.db.products.find_one({"_id": plan["product_id"]}) if plan else None
                out.append({
                    "name": prod["name"] if prod else "Unknown",
                    "duration": plan["duration"] if plan else "",
                    "key_value": k["key_value"], "expiry_date": k.get("expiry_date") or "",
                })
            return out
        return await asyncio.to_thread(_op)

    async def get_user_keys_count(self, user_id: int) -> int:
        return await asyncio.to_thread(self.db.keys.count_documents, {"sold_to": user_id})

    # ------------------------------------------------------------------
    # Fund requests
    # ------------------------------------------------------------------
    async def create_fund_request(self, user_id: int, utr: str, plan_id: Optional[int] = None) -> bool:
        def _op():
            if self.db.fund_requests.find_one({"utr": utr}): return False
            try:
                next_f_doc = self.db.counters.find_one_and_update(
                    {"_id": "fund_requests"}, {"$inc": {"seq": 1}},
                    upsert=True, return_document=ReturnDocument.AFTER
                )
                self.db.fund_requests.insert_one({
                    "_id": next_f_doc["seq"], "user_id": user_id, "plan_id": plan_id,
                    "amount_requested": 0, "utr": utr, "status": "PENDING",
                    "request_date": datetime.now().isoformat(), "resolved_date": None,
                })
                return True
            except DuplicateKeyError: return False
        return await asyncio.to_thread(_op)

    async def get_pending_fund_requests(self) -> List[dict]:
        def _op():
            out = []
            for r in self.db.fund_requests.find({"status": "PENDING"}).sort("request_date", ASCENDING):
                r = self._wrap(r)
                u = self.db.users.find_one({"_id": r["user_id"]}) if r.get("user_id") else None
                r["username"] = u.get("username") if u else None
                r["first_name"] = u.get("first_name") if u else None
                out.append(r)
            return out
        return await asyncio.to_thread(_op)

    async def update_fund_request(self, req_id: int, status: str, amount: int = 0):
        await asyncio.to_thread(self.db.fund_requests.update_one, {"_id": int(req_id)},
                                {"$set": {"status": status, "amount_requested": int(amount), "resolved_date": datetime.now().isoformat()}})

    async def get_fund_request(self, req_id: int) -> dict:
        return await asyncio.to_thread(lambda: self._wrap(self.db.fund_requests.find_one({"_id": int(req_id)})))

    # ------------------------------------------------------------------
    # Order-id based fund requests (used by the auto-UPI flow)
    # ------------------------------------------------------------------
    async def create_fund_request_with_order(self, user_id: int, order_id: str,
                                       plan_id: int, amount: float,
                                       order_type: Optional[str] = None,
                                       payment_gateway: str = "fam") -> bool:
        def _op():
            if self.db.fund_requests.find_one({"order_id": order_id}): return False
            try:
                next_f_doc = self.db.counters.find_one_and_update(
                    {"_id": "fund_requests"}, {"$inc": {"seq": 1}},
                    upsert=True, return_document=ReturnDocument.AFTER
                )
                amount_paise = int(round(float(amount)))
                self.db.fund_requests.insert_one({
                    "_id": next_f_doc["seq"], "user_id": user_id, "order_id": order_id,
                    "plan_id": int(plan_id) if plan_id is not None else None,
                    "order_type": order_type or ("FUND" if plan_id is None else "PRODUCT"),
                    "payment_gateway": payment_gateway,
                    "amount_requested": amount_paise,
                    "sender_name": None, "payment_time": None, "status": "PENDING",
                    "request_date": datetime.now().isoformat(), "resolved_date": None,
                })
                return True
            except DuplicateKeyError: return False
        return await asyncio.to_thread(_op)

    async def get_fund_request_by_order(self, order_id: str) -> dict:
        return await asyncio.to_thread(lambda: self._wrap(self.db.fund_requests.find_one({"order_id": order_id})))

    async def update_fund_request_by_order(self, order_id: str, status: str,
                                     utr: Optional[str] = None,
                                     transaction_id: Optional[str] = None,
                                     sender_name: Optional[str] = None,
                                     payment_time: Optional[str] = None,
                                     key_value: Optional[str] = None) -> bool:
        def _op():
            sets = {"status": status, "resolved_date": datetime.now().isoformat()}
            if transaction_id is not None: sets["transaction_id"] = transaction_id
            if sender_name is not None: sets["sender_name"] = sender_name
            if payment_time is not None: sets["payment_time"] = payment_time
            if key_value is not None: sets["delivered_key"] = key_value
            if utr:
                sets["utr"] = utr
                clash = self.db.fund_requests.find_one({"utr": utr, "order_id": {"$ne": order_id}})
                if clash: return False
            try:
                self.db.fund_requests.update_one({"order_id": order_id}, {"$set": sets})
                return True
            except DuplicateKeyError: return False
        return await asyncio.to_thread(_op)

    async def is_utr_already_used(self, utr: str,
                            except_order_id: Optional[str] = None) -> bool:
        def _op():
            if not utr: return False
            q = {"utr": utr}
            if except_order_id: q["order_id"] = {"$ne": except_order_id}
            return self.db.fund_requests.find_one(q) is not None
        return await asyncio.to_thread(_op)

    async def is_payment_reference_already_used(
        self, reference: str, except_order_id: Optional[str] = None
    ) -> bool:
        """Check both UTR and transaction-id fields for replayed payments."""

        def _op():
            if not reference:
                return False
            query: Dict[str, Any] = {
                "$or": [{"utr": reference}, {"transaction_id": reference}]
            }
            if except_order_id:
                query["order_id"] = {"$ne": except_order_id}
            return self.db.fund_requests.find_one(query) is not None

        return await asyncio.to_thread(_op)

    async def begin_payment_fulfillment(
        self,
        order_id: str,
        *,
        utr: Optional[str] = None,
        transaction_id: Optional[str] = None,
        sender_name: Optional[str] = None,
        payment_time: Optional[str] = None,
    ) -> Tuple[bool, dict]:
        """Atomically claim a pending payment for one fulfillment attempt.

        Telegram can deliver the same callback more than once.  Moving the
        request from PENDING to PROCESSING in a conditional update makes only
        the first callback eligible to add funds or consume a key.
        """

        def _op():
            sets = {"status": "PROCESSING"}
            if transaction_id is not None:
                sets["transaction_id"] = transaction_id
            if sender_name is not None:
                sets["sender_name"] = sender_name
            if payment_time is not None:
                sets["payment_time"] = payment_time
            if utr:
                sets["utr"] = utr
            try:
                claimed = self.db.fund_requests.find_one_and_update(
                    {"order_id": order_id, "status": "PENDING"},
                    {"$set": sets},
                    return_document=ReturnDocument.AFTER,
                )
            except DuplicateKeyError:
                return False, {"status": "REJECTED_DUPLICATE_UTR"}
            if claimed:
                return True, self._wrap(claimed)
            current = self.db.fund_requests.find_one({"order_id": order_id})
            return False, self._wrap(current)

        return await asyncio.to_thread(_op)

    async def approve_fund_request(
        self,
        order_id: str,
        *,
        utr: Optional[str] = None,
        transaction_id: Optional[str] = None,
        sender_name: Optional[str] = None,
        payment_time: Optional[str] = None,
    ) -> Tuple[bool, dict]:
        """Credit a wallet top-up once and mark its request approved."""

        def _op():
            sets = {"status": "PROCESSING"}
            if transaction_id is not None:
                sets["transaction_id"] = transaction_id
            if sender_name is not None:
                sets["sender_name"] = sender_name
            if payment_time is not None:
                sets["payment_time"] = payment_time
            if utr:
                sets["utr"] = utr

            def current_request():
                return self._wrap(self.db.fund_requests.find_one({"order_id": order_id}))

            # MongoDB deployments used by Render are replica sets, so use a
            # transaction when available. This keeps the wallet increment and
            # request status change together.
            try:
                with self.client.start_session() as session:
                    with session.start_transaction():
                        request = self.db.fund_requests.find_one_and_update(
                            {"order_id": order_id, "status": "PENDING"},
                            {"$set": sets},
                            return_document=ReturnDocument.AFTER,
                            session=session,
                        )
                        if not request:
                            return False, current_request()
                        user_id = request.get("user_id")
                        amount = int(round(float(request.get("amount_requested", 0))))
                        user_result = self.db.users.update_one(
                            {"_id": user_id}, {"$inc": {"balance": amount}},
                            session=session,
                        )
                        if user_result.matched_count != 1:
                            raise RuntimeError("User for payment request was not found.")
                        self.db.fund_requests.update_one(
                            {"order_id": order_id, "status": "PROCESSING"},
                            {"$set": {
                                "status": "APPROVED",
                                "resolved_date": datetime.now().isoformat(),
                            }},
                            session=session,
                        )
                        request["status"] = "APPROVED"
                        request["amount_requested"] = amount
                        return True, request
            except DuplicateKeyError:
                return False, {"status": "REJECTED_DUPLICATE_UTR"}
            except Exception as transaction_error:
                # Standalone MongoDB and mongomock do not support sessions.
                # Retain a safe conditional fallback for those deployments.
                logger.warning(f"Wallet transaction unavailable; using guarded fallback: {transaction_error}")

            request = self.db.fund_requests.find_one_and_update(
                {"order_id": order_id, "status": "PENDING"},
                {"$set": sets},
                return_document=ReturnDocument.AFTER,
            )
            if not request:
                return False, current_request()

            user_id = request.get("user_id")
            amount = int(round(float(request.get("amount_requested", 0))))
            user_result = self.db.users.update_one(
                {"_id": user_id}, {"$inc": {"balance": amount}}
            )
            if user_result.matched_count != 1:
                self.db.fund_requests.update_one(
                    {"order_id": order_id, "status": "PROCESSING"},
                    {"$set": {
                        "status": "PAYMENT_ERROR",
                        "resolved_date": datetime.now().isoformat(),
                    }},
                )
                return False, {"status": "PAYMENT_ERROR"}
            self.db.fund_requests.update_one(
                {"order_id": order_id, "status": "PROCESSING"},
                {"$set": {
                    "status": "APPROVED",
                    "resolved_date": datetime.now().isoformat(),
                }},
            )
            request["status"] = "APPROVED"
            request["amount_requested"] = amount
            return True, request

        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Tickets
    # ------------------------------------------------------------------
    async def create_ticket(self, user_id: int, message: str, source: str = "bot") -> int:
        _id = await self._next_id("tickets")
        await asyncio.to_thread(self.db.tickets.insert_one, {
            "_id": _id, "user_id": user_id, "message": message, "reply": None,
            "source": source, "status": "OPEN", "admin_pins": [],
            "created_at": datetime.now().isoformat(), "resolved_at": None,
        })
        return _id

    async def get_ticket(self, ticket_id: int) -> dict:
        return await asyncio.to_thread(
            lambda: self._wrap(self.db.tickets.find_one({"_id": int(ticket_id)}))
        )

    async def save_ticket_admin_pins(self, ticket_id: int, pins: List[dict]):
        await asyncio.to_thread(
            self.db.tickets.update_one,
            {"_id": int(ticket_id)},
            {"$set": {"admin_pins": list(pins)}},
        )

    async def get_open_tickets(self) -> List[dict]:
        return await asyncio.to_thread(lambda: self._wrap_many(self.db.tickets.find({"status": "OPEN"}).sort("created_at", ASCENDING)))

    async def reply_ticket(self, ticket_id: int, reply: str, admin_id: Optional[int] = None) -> int:
        def _op():
            ticket = self.db.tickets.find_one({"_id": int(ticket_id)})
            if not ticket: return 0
            sets = {
                "reply": reply, "status": "CLOSED", "resolved_at": datetime.now().isoformat(),
            }
            if admin_id is not None:
                sets["replied_by"] = int(admin_id)
            self.db.tickets.update_one({"_id": int(ticket_id)}, {"$set": sets})
            return ticket["user_id"]
        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------
    async def get_global_stats(self) -> Tuple[int, int, int, int]:
        def _op():
            users = self.db.users.count_documents({})
            agg = list(self.db.purchases.aggregate([{"$group": {"_id": None, "total": {"$sum": "$amount"}}}]))
            revenue = int(agg[0]["total"]) if agg else 0
            sold_keys = self.db.keys.count_documents({"is_sold": 1})
            avail_keys = self.db.keys.count_documents({"is_sold": 0})
            return users, revenue, sold_keys, avail_keys
        return await asyncio.to_thread(_op)

    # ------------------------------------------------------------------
    # Backup / Export
    # ------------------------------------------------------------------
    async def export_database(self) -> bytes:
        def _op():
            snapshot = {}
            collections = [
                "users", "products", "plans", "keys", "purchases",
                "fund_requests", "tickets", "admin_logs", "settings",
                "promo_codes", "redeemed_promos", "counters",
                "orders", "verification_logs",
            ]
            for col in collections: snapshot[col] = list(self.db[col].find({}))
            return bson_dumps(snapshot, indent=2).encode("utf-8")
        return await asyncio.to_thread(_op)
