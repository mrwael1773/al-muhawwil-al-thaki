import asyncio
import base64
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from telegram import Update
from telegram.ext import DictPersistence

from bot import build_application

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("muhawwil-worker")

SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
BATCH_SIZE = int(os.getenv("WORKER_BATCH_SIZE", "20"))
STALE_MINUTES = int(os.getenv("WORKER_STALE_MINUTES", "20"))
RUN_ID = os.getenv("GITHUB_RUN_ID", "manual-worker")


def pack(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return {"__bytes_b64__": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, dict):
        return {str(k): pack(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [pack(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"Unsupported persisted value: {type(value).__name__}")


def unpack(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"__bytes_b64__"}:
            return base64.b64decode(value["__bytes_b64__"])
        return {k: unpack(v) for k, v in value.items()}
    if isinstance(value, list):
        return [unpack(v) for v in value]
    return value


class SupabaseREST:
    def __init__(self):
        if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
            raise RuntimeError("Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY.")
        self.http = httpx.AsyncClient(
            base_url=f"{SUPABASE_URL}/rest/v1",
            timeout=httpx.Timeout(45),
            headers={
                "apikey": SUPABASE_SERVICE_ROLE_KEY,
                "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
                "Content-Type": "application/json",
            },
        )

    async def request(self, method, path, **kwargs):
        response = await self.http.request(method, path, **kwargs)
        if response.is_error:
            raise RuntimeError(f"Supabase REST {response.status_code}: {response.text[:500]}")
        return response.json() if response.content else None

    async def close(self):
        await self.http.aclose()

    async def load_user_data(self):
        rows = []
        page_size = 1000
        offset = 0
        while True:
            batch = await self.request(
                "GET", "/telegram_user_state",
                params={
                    "select": "user_id,data",
                    "limit": str(page_size),
                    "offset": str(offset),
                    "order": "user_id.asc",
                },
            ) or []
            rows.extend(batch)
            if len(batch) < page_size:
                break
            offset += page_size
        return {int(row["user_id"]): unpack(row.get("data") or {}) for row in rows}

    async def save_user_data(self, user_id, data):
        await self.request(
            "POST", "/telegram_user_state",
            params={"on_conflict": "user_id"},
            headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
            json={"user_id": user_id, "data": pack(dict(data)), "updated_at": datetime.now(timezone.utc).isoformat()},
        )

    async def recover_stale(self):
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=STALE_MINUTES)).isoformat()
        await self.request(
            "PATCH", "/telegram_updates",
            params={"status": "eq.processing", "claimed_at": f"lt.{cutoff}"},
            json={"status": "pending", "claimed_at": None, "claimed_by": None},
        )

    async def cleanup_expired_user_state(self):
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        await self.request(
            "DELETE", "/telegram_user_state",
            params={"updated_at": f"lt.{cutoff}", "user_id": "neq.0"},
        )

    async def cleanup_old_updates(self):
        cutoff = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
        await self.request(
            "DELETE", "/telegram_updates",
            params={
                "status": "in.(completed,failed)",
                "processed_at": f"lt.{cutoff}",
            },
        )

    async def pending(self):
        return await self.request(
            "GET", "/telegram_updates",
            params={
                "select": "update_id,payload,attempts",
                "status": "eq.pending",
                "order": "received_at.asc",
                "limit": str(BATCH_SIZE),
            },
        ) or []

    async def claim(self, update_id):
        rows = await self.request(
            "PATCH", "/telegram_updates",
            params={"update_id": f"eq.{update_id}", "status": "eq.pending"},
            headers={"Prefer": "return=representation"},
            json={
                "status": "processing",
                "claimed_at": datetime.now(timezone.utc).isoformat(),
                "claimed_by": RUN_ID,
            },
        )
        return rows[0] if rows else None

    async def complete(self, update_id):
        await self.request(
            "PATCH", "/telegram_updates",
            params={"update_id": f"eq.{update_id}"},
            json={
                "status": "completed",
                "payload": {},
                "processed_at": datetime.now(timezone.utc).isoformat(),
                "claimed_at": None,
                "claimed_by": None,
                "last_error": None,
            },
        )

    async def retry(self, update_id, attempts, error):
        await self.request(
            "PATCH", "/telegram_updates",
            params={"update_id": f"eq.{update_id}"},
            json={
                "status": "pending",
                "attempts": attempts + 1,
                "claimed_at": None,
                "claimed_by": None,
                "last_error": error[:1000],
            },
        )

    async def fail(self, update_id, attempts, error):
        await self.request(
            "PATCH", "/telegram_updates",
            params={"update_id": f"eq.{update_id}"},
            json={"status": "failed", "payload": {}, "attempts": attempts, "processed_at": datetime.now(timezone.utc).isoformat(), "claimed_at": None, "claimed_by": None, "last_error": error[:1000]},
        )

    async def monthly_update_count(self):
        now = datetime.now(timezone.utc)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        response = await self.http.get(
            "/telegram_updates",
            params={"select": "update_id", "received_at": f"gte.{month_start}", "limit": "1"},
            headers={"Prefer": "count=exact"},
        )
        if response.is_error:
            raise RuntimeError(f"Supabase usage count failed: {response.status_code}")
        total = response.headers.get("content-range", "").rsplit("/", 1)[-1]
        return int(total) if total.isdigit() else 0

    async def get_system_settings(self):
        rows = await self.request("GET", "/telegram_user_state", params={"select": "data", "user_id": "eq.0", "limit": "1"}) or []
        return unpack(rows[0].get("data") or {}) if rows else {}

    async def save_system_settings(self, data):
        await self.request(
            "POST", "/telegram_user_state",
            params={"on_conflict": "user_id"},
            headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
            json={"user_id": 0, "data": pack(data), "updated_at": datetime.now(timezone.utc).isoformat()},
        )


class SupabasePersistence(DictPersistence):
    def __init__(self, database):
        super().__init__(update_interval=60)
        self.database = database

    async def get_user_data(self):
        return await self.database.load_user_data()

    async def update_user_data(self, user_id, data):
        await self.database.save_user_data(user_id, data)


async def capture_error(update, context):
    update_id = getattr(update, "update_id", None)
    if update_id is not None:
        context.application.bot_data.setdefault("worker_errors", {})[update_id] = str(context.error)
    log.error("Update %s handler error: %s", update_id, context.error)


async def run_worker():
    database = SupabaseREST()
    app = None
    try:
        await database.cleanup_expired_user_state()
        await database.cleanup_old_updates()
        app = build_application(SupabasePersistence(database))
        app.add_error_handler(capture_error)
        await app.initialize()
        await app.start()

        await database.recover_stale()
        processed_count = 0
        max_updates_per_run = 200
        while processed_count < max_updates_per_run:
            rows = await database.pending()
            if not rows:
                break
            log.info("Pending updates in batch: %s", len(rows))

            for row in rows:
                if processed_count >= max_updates_per_run:
                    break
                processed_count += 1
                update_id = int(row["update_id"])
                claimed = await database.claim(update_id)
                if not claimed:
                    continue
                try:
                    update = Update.de_json(claimed["payload"], app.bot)
                    if update is None:
                        raise ValueError("Invalid Telegram update payload.")
                    app.bot_data.setdefault("worker_errors", {}).pop(update_id, None)
                    await app.process_update(update)
                    await app.update_persistence()
                    error = app.bot_data.setdefault("worker_errors", {}).pop(update_id, None)
                    if error:
                        raise RuntimeError(error)
                    await database.complete(update_id)
                except Exception as exc:
                    log.exception("Update %s failed", update_id)
                    previous_attempts = int(claimed.get("attempts") or 0)
                    next_attempt = previous_attempts + 1
                    error_text = f"{type(exc).__name__}: {exc}"
                    if next_attempt >= 3:
                        payload = claimed.get("payload") or {}
                        message = payload.get("message") or {}
                        callback_message = (payload.get("callback_query") or {}).get("message") or {}
                        chat_id = (message.get("chat") or {}).get("id") or (callback_message.get("chat") or {}).get("id")
                        if chat_id:
                            try:
                                await app.bot.send_message(chat_id=chat_id, text="تعذر إكمال طلبك بعد عدة محاولات. لم يكتمل التحويل؛ حاول إرسال الملف مرة أخرى بعد قليل.")
                            except Exception:
                                log.exception("Could not send final failure notice for update %s", update_id)
                        await database.fail(update_id, next_attempt, error_text)
                    else:
                        await database.retry(update_id, previous_attempts, error_text)

        try:
            count = await database.monthly_update_count()
            settings = await database.get_system_settings()
            month_key = datetime.now(timezone.utc).strftime("%Y-%m")
            if count >= 400000 and settings.get("usage_alert_month") != month_key:
                admin_chat_id = settings.get("admin_chat_id")
                if admin_chat_id:
                    await app.bot.send_message(
                        chat_id=int(admin_chat_id),
                        text=f"تنبيه استهلاك Supabase: وصل عدد طلبات البوت هذا الشهر إلى {count:,}، أي 80% أو أكثر من الحصة الشهرية المقدّرة (500,000). راجع لوحة الاستخدام قبل استمرار الارتفاع."
                    )
                    settings["usage_alert_month"] = month_key
                    await database.save_system_settings(settings)
        except Exception:
            log.exception("Monthly Supabase usage alert check failed")
    finally:
        if app is not None:
            try:
                if app.running:
                    await app.stop()
            finally:
                await app.shutdown()
        await database.close()


if __name__ == "__main__":
    asyncio.run(run_worker())
