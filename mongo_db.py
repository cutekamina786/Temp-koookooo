import os
import logging
from typing import Optional

log = logging.getLogger("mongo_db")

MONGO_URL: str = os.getenv("MONGO_URL", "").strip()
MONGO_DB_NAME: str = os.getenv("MONGO_DB_NAME", "kukufm_bot").strip() or "kukufm_bot"

_client = None
_db = None
MONGO_ENABLED = False

if MONGO_URL:
    try:
        from pymongo import MongoClient
        _client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=8000)
        # Trigger a server selection to fail fast if the URL is bad
        _client.admin.command("ping")
        _db = _client[MONGO_DB_NAME]
        MONGO_ENABLED = True
        log.info(f"✅ MongoDB connected — database '{MONGO_DB_NAME}'")
    except Exception as e:
        log.warning(f"⚠️ MongoDB connection failed, falling back to SQLite only: {e}")
        _client = None
        _db = None
        MONGO_ENABLED = False
else:
    log.info("ℹ️ MONGO_URL not set — using SQLite only (data will not persist across restarts).")


def get_db():
    """Returns the Mongo database handle, or None if Mongo isn't configured/available."""
    return _db


def is_enabled() -> bool:
    return MONGO_ENABLED


def get_collection(name: str) -> Optional["Collection"]:  # noqa: F821 (pymongo type, optional import)
    if _db is None:
        return None
    return _db[name]
