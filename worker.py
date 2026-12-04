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
        rows = await self.request(
            "GET", "/telegram_user_state",
            params={"select": "user_id,data", "limit": "10000"},
        ) or []
        return {int(row["user_id"]): unpack(row.get("data") or {}) for row in rows}

    async def save_user_data(self, user_id, data):
        await self.request(
            "POST", "/telegram_user_state",
            params={"on_conflict": "user_id"},
            headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
            json={"user_id": user_id, "data": pack(dict(data))},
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
            params={"updated_at": f"lt.{cutoff}"},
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
        app = build_application(SupabasePersistence(database))
        app.add_error_handler(capture_error)
        await app.initialize()
        await app.start()

        await database.recover_stale()
        rows = await database.pending()
        log.info("Pending updates: %s", len(rows))

        for row in rows:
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
                await database.retry(update_id, int(claimed.get("attempts") or 0), f"{type(exc).__name__}: {exc}")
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
