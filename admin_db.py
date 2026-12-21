import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Dict, Tuple
from config import config

from config import get_writable_dir
from mongo_db import get_collection, is_enabled as mongo_is_enabled


def _mongo_upsert(coll_name: str, query: dict, doc: dict):
    if not mongo_is_enabled():
        return
    try:
        coll = get_collection(coll_name)
        if coll is not None:
            coll.update_one(query, {"$set": doc}, upsert=True)
    except Exception as e:
        import logging
        logging.getLogger("admin_db").warning(f"Mongo upsert failed on {coll_name}: {e}")


def _mongo_delete(coll_name: str, query: dict):
    if not mongo_is_enabled():
        return
    try:
        coll = get_collection(coll_name)
        if coll is not None:
            coll.delete_many(query)
    except Exception as e:
        import logging
        logging.getLogger("admin_db").warning(f"Mongo delete failed on {coll_name}: {e}")


def _mongo_find_all(coll_name: str) -> list:
    if not mongo_is_enabled():
        return []
    try:
        coll = get_collection(coll_name)
        if coll is not None:
            return list(coll.find({}))
    except Exception as e:
        import logging
        logging.getLogger("admin_db").warning(f"Mongo find failed on {coll_name}: {e}")
    return []


def restore_sqlite_from_mongo():
    """
    On startup, pull everything Mongo has for admins / subscriptions /
    user_subscriptions / trials / bot_settings back into the local SQLite
    file (which may be freshly empty after a redeploy). No-op if Mongo
    isn't configured.
    """
    if not mongo_is_enabled():
        return
    try:
        with sqlite3.connect(DB_PATH) as conn:
            for row in _mongo_find_all("admins"):
                conn.execute(
                    "INSERT OR REPLACE INTO admins (user_id, added_by, added_at) VALUES (?, ?, ?)",
                    (row.get("user_id"), row.get("added_by", 0), row.get("added_at", 0)),
                )
            for row in _mongo_find_all("subscriptions"):
                conn.execute(
                    """INSERT OR REPLACE INTO subscriptions
                       (user_id, expiry_timestamp, days, language, added_by, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        row.get("user_id"), row.get("expiry_timestamp"), row.get("days"),
                        row.get("language"), row.get("added_by", 0), row.get("created_at", 0),
                    ),
                )
            for row in _mongo_find_all("user_subscriptions"):
                conn.execute(
                    """INSERT OR REPLACE INTO user_subscriptions
                       (user_id, scope, expiry_timestamp, days, added_by, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        row.get("user_id"), row.get("scope"), row.get("expiry_timestamp"),
                        row.get("days"), row.get("added_by", 0), row.get("created_at", 0),
                    ),
                )
            for row in _mongo_find_all("trials"):
                conn.execute(
                    """INSERT OR REPLACE INTO trials
                       (user_id, started_at, expiry_timestamp, hours, episodes_used, episodes_limit, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        row.get("user_id"), row.get("started_at"), row.get("expiry_timestamp"),
                        row.get("hours", 24), row.get("episodes_used", 0),
                        row.get("episodes_limit", 5), row.get("status", "active"),
                    ),
                )
            for row in _mongo_find_all("bot_settings"):
                conn.execute(
                    "INSERT OR REPLACE INTO bot_settings (key, value) VALUES (?, ?)",
                    (row.get("key"), row.get("value")),
                )
            conn.commit()
        import logging
        logging.getLogger("admin_db").info("✅ Restored subscriptions/admins/trials from MongoDB into local cache.")
    except Exception as e:
        import logging
        logging.getLogger("admin_db").warning(f"Mongo → SQLite restore failed: {e}")


def _resolve_db_path() -> Path:
    preferred = Path(__file__).resolve().parent / "cache.db"
    try:
        preferred.parent.mkdir(parents=True, exist_ok=True)
        with open(preferred, "a", encoding="utf-8"):
            pass
        return preferred
    except Exception:
        fallback_dir = get_writable_dir("db")
        return fallback_dir / "cache.db"


DB_PATH = _resolve_db_path()


def init_saved_stories_db():
    with sqlite3.connect(_resolve_db_path()) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS saved_stories (
                user_id INTEGER NOT NULL,
                slug TEXT NOT NULL,
                title TEXT NOT NULL,
                author TEXT DEFAULT '',
                language TEXT DEFAULT '',
                total_episodes INTEGER DEFAULT 0,
                cover_url TEXT DEFAULT '',
                mode TEXT DEFAULT 'audio',
                saved_at INTEGER DEFAULT 0,
                PRIMARY KEY (user_id, slug)
            )
            """
        )
        conn.commit()


def save_user_story(
    user_id: int,
    slug: str,
    title: str,
    author: str = "",
    language: str = "",
    total_episodes: int = 0,
    cover_url: str = "",
    mode: str = "audio",
) -> bool:
    init_saved_stories_db()
    uid = int(user_id)
    s_slug = (slug or "").strip()
    if not s_slug:
        return False
    with sqlite3.connect(_resolve_db_path()) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO saved_stories
            (user_id, slug, title, author, language, total_episodes, cover_url, mode, saved_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
                s_slug,
                (title or s_slug).strip(),
                (author or "").strip(),
                (language or "").strip(),
                int(total_episodes or 0),
                (cover_url or "").strip(),
                (mode or "audio").strip(),
                int(time.time()),
            ),
        )
        conn.commit()
    return True


def list_user_saved_stories(user_id: int) -> List[Dict]:
    init_saved_stories_db()
    uid = int(user_id)
    with sqlite3.connect(_resolve_db_path()) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM saved_stories WHERE user_id = ? ORDER BY saved_at DESC",
            (uid,),
        )
        return [dict(r) for r in cur.fetchall()]


def remove_user_saved_story(user_id: int, slug: str) -> bool:
    init_saved_stories_db()
    with sqlite3.connect(_resolve_db_path()) as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM saved_stories WHERE user_id = ? AND slug = ?",
            (int(user_id), (slug or "").strip()),
        )
        conn.commit()
        return cur.rowcount > 0


def init_admin_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                added_by INTEGER,
                added_at INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS subscriptions (
                user_id INTEGER PRIMARY KEY,
                expiry_timestamp INTEGER,
                days INTEGER,
                language TEXT,
                added_by INTEGER,
                created_at INTEGER
            )
            """
        )
        try:
            conn.execute("ALTER TABLE subscriptions ADD COLUMN language TEXT")
        except Exception:
            pass
        conn.commit()


init_admin_db()


def is_owner(user_id: int) -> bool:
    return int(user_id) == int(config.OWNER_ID)


def is_admin(user_id: int) -> bool:
    uid = int(user_id)
    if is_owner(uid):
        return True
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM admins WHERE user_id = ?", (uid,))
        return cur.fetchone() is not None


def add_admin(user_id: int, added_by: int = 0) -> bool:
    uid = int(user_id)
    added_at = int(time.time())
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT OR REPLACE INTO admins (user_id, added_by, added_at) VALUES (?, ?, ?)",
            (uid, int(added_by), added_at),
        )
        conn.commit()
    _mongo_upsert("admins", {"user_id": uid}, {
        "user_id": uid, "added_by": int(added_by), "added_at": added_at,
    })
    return True


def remove_admin(user_id: int) -> bool:
    uid = int(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM admins WHERE user_id = ?", (uid,))
        deleted = cur.rowcount > 0
        conn.commit()
    _mongo_delete("admins", {"user_id": uid})
    return deleted


def list_admins() -> List[Dict]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT * FROM admins ORDER BY added_at DESC")
        return [dict(r) for r in cur.fetchall()]


def add_subscription(user_id: int, days: int, added_by: int = 0, language: Optional[str] = None) -> Dict:
    uid = int(user_id)
    days = int(days)
    now = int(time.time())
    lang_clean = language.strip().lower() if language and language.strip() else None

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT * FROM subscriptions WHERE user_id = ?", (uid,))
        existing = cur.fetchone()

        if existing and existing["expiry_timestamp"] > now:
            base_time = existing["expiry_timestamp"]
            new_expiry = base_time + (days * 86400)
            total_days = existing["days"] + days
            existing_lang = existing["language"] if "language" in existing.keys() else None
            final_lang = lang_clean if lang_clean is not None else existing_lang
        else:
            base_time = now
            new_expiry = now + (days * 86400)
            total_days = days
            final_lang = lang_clean

        cur.execute(
            """
            INSERT OR REPLACE INTO subscriptions 
            (user_id, expiry_timestamp, days, language, added_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (uid, new_expiry, total_days, final_lang, int(added_by), now),
        )
        conn.commit()

    _mongo_upsert("subscriptions", {"user_id": uid}, {
        "user_id": uid, "expiry_timestamp": new_expiry, "days": total_days,
        "language": final_lang, "added_by": int(added_by), "created_at": now,
    })

    return {
        "user_id": uid,
        "expiry_timestamp": new_expiry,
        "expiry_date": datetime.fromtimestamp(new_expiry).strftime("%Y-%m-%d %H:%M:%S"),
        "days_added": days,
        "language": final_lang,
    }


def grant_trial_minutes(user_id: int, minutes: int = 10, added_by: int = 0) -> Dict:
    uid = int(user_id)
    mins = max(1, int(minutes))
    now = int(time.time())
    expiry = now + (mins * 60)
    hours_val = max(1, (mins + 59) // 60)
    cfg = get_trial_config()
    ep_limit = int(cfg.get("episodes") or 5)

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO trials
            (user_id, started_at, expiry_timestamp, hours, episodes_used, episodes_limit, status)
            VALUES (?, ?, ?, ?, 0, ?, 'active')
            """,
            (uid, now, expiry, hours_val, ep_limit),
        )
        conn.commit()

    _mongo_upsert("trials", {"user_id": uid}, {
        "user_id": uid, "started_at": now, "expiry_timestamp": expiry,
        "hours": hours_val, "episodes_used": 0, "episodes_limit": ep_limit, "status": "active",
    })

    return {
        "user_id": uid,
        "minutes": mins,
        "expiry_timestamp": expiry,
        "expiry_date": datetime.fromtimestamp(expiry).strftime("%Y-%m-%d %H:%M:%S"),
        "episodes_limit": ep_limit,
    }


def get_registered_users_count() -> int:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        user_ids = set()
        for tbl in ("subscriptions", "trials", "admins"):
            try:
                cur.execute(f"SELECT user_id FROM {tbl}")
                for r in cur.fetchall():
                    if r[0] is not None:
                        user_ids.add(int(r[0]))
            except Exception:
                pass
        return len(user_ids)


def remove_subscription(user_id: int, days: Optional[int] = None) -> Tuple[bool, str]:
    uid = int(user_id)
    now = int(time.time())

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT * FROM subscriptions WHERE user_id = ?", (uid,))
        existing = cur.fetchone()

        if not existing:
            return False, "User has no active subscription."

        if days is None or days <= 0:
            cur.execute("DELETE FROM subscriptions WHERE user_id = ?", (uid,))
            conn.commit()
            _mongo_delete("subscriptions", {"user_id": uid})
            return True, "Subscription completely removed."

        current_expiry = existing["expiry_timestamp"]
        seconds_to_deduct = days * 86400
        new_expiry = current_expiry - seconds_to_deduct

        if new_expiry <= now:
            cur.execute("DELETE FROM subscriptions WHERE user_id = ?", (uid,))
            conn.commit()
            _mongo_delete("subscriptions", {"user_id": uid})
            return True, f"Deducted {days} days. Subscription has now expired and was removed."
        else:
            cur.execute(
                "UPDATE subscriptions SET expiry_timestamp = ? WHERE user_id = ?",
                (new_expiry, uid),
            )
            _mongo_upsert("subscriptions", {"user_id": uid}, {"expiry_timestamp": new_expiry})
            conn.commit()
            exp_str = datetime.fromtimestamp(new_expiry).strftime("%Y-%m-%d %H:%M:%S")
            return True, f"Deducted {days} days. New expiry: {exp_str}."


def get_subscription(user_id: int) -> Optional[Dict]:
    uid = int(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT * FROM subscriptions WHERE user_id = ?", (uid,))
        row = cur.fetchone()
        if not row:
            return None
        data = dict(row)
        now = int(time.time())
        exp = data["expiry_timestamp"]
        data["is_active"] = exp > now
        data["remaining_seconds"] = max(0, exp - now)
        data["remaining_days"] = round(data["remaining_seconds"] / 86400, 1)
        data["expiry_date"] = datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M:%S")
        return data


def list_subscriptions() -> List[Dict]:
    now = int(time.time())
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT * FROM subscriptions ORDER BY expiry_timestamp DESC")
        results = []
        for r in cur.fetchall():
            d = dict(r)
            exp = d["expiry_timestamp"]
            d["is_active"] = exp > now
            d["remaining_seconds"] = max(0, exp - now)
            d["remaining_days"] = round(d["remaining_seconds"] / 86400, 1)
            d["expiry_date"] = datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M:%S")
            results.append(d)
        return results


def check_user_access(user_id: int) -> Tuple[bool, str]:
    uid = int(user_id)
    if is_owner(uid):
        return True, "Owner"
    if is_admin(uid):
        return True, "Admin"
    
    sub = get_subscription(uid)
    if sub and sub["is_active"]:
        return True, f"Subscribed ({sub['remaining_days']} days left)"

    trial = get_trial(uid)
    if trial and trial["is_active"]:
        return True, f"Trial ({trial['episodes_remaining']} eps / {trial['remaining_hours']}h left)"

    if uid in config.AUTH_USERS:
        return True, "Authorized User"

    return False, "No active subscription"


def init_trial_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trials (
                user_id INTEGER PRIMARY KEY,
                started_at INTEGER,
                expiry_timestamp INTEGER,
                hours INTEGER DEFAULT 24,
                episodes_used INTEGER DEFAULT 0,
                episodes_limit INTEGER DEFAULT 5,
                status TEXT DEFAULT 'active'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )
        conn.execute(
            "INSERT OR IGNORE INTO bot_settings (key, value) VALUES ('trial_enabled', '1')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO bot_settings (key, value) VALUES ('trial_hours', '24')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO bot_settings (key, value) VALUES ('trial_episodes', '5')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO bot_settings (key, value) VALUES ('premium_info', '💎 **Premium Plans**\n\n• **7 Days Plan** — Unlimited Downloads\n• **30 Days Plan** — Unlimited Downloads\n• **90 Days Plan** — Unlimited Downloads\n\nContact Owner/Admin with your User ID to activate Premium!')"
        )
        conn.commit()


init_trial_db()


def get_setting(key: str, default: str = "") -> str:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute("SELECT value FROM bot_settings WHERE key = ?", (key,))
        row = cur.fetchone()
        return row[0] if row else default


def set_setting(key: str, value: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO bot_settings (key, value) VALUES (?, ?)",
            (key, str(value)),
        )
        conn.commit()
    _mongo_upsert("bot_settings", {"key": key}, {"key": key, "value": str(value)})


def get_trial_config() -> Dict:
    return {
        "enabled": get_setting("trial_enabled", "1") == "1",
        "hours": int(get_setting("trial_hours", "24") or 24),
        "episodes": int(get_setting("trial_episodes", "5") or 5),
    }


def get_trial(user_id: int) -> Optional[Dict]:
    uid = int(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT * FROM trials WHERE user_id = ?", (uid,))
        row = cur.fetchone()
        if not row:
            return None
        data = dict(row)
        now = int(time.time())
        exp = data["expiry_timestamp"]
        rem_sec = max(0, exp - now)
        ep_rem = max(0, int(data["episodes_limit"]) - int(data["episodes_used"]))
        is_active = (exp > now) and (ep_rem > 0) and (data.get("status", "active") == "active")
        data["is_active"] = is_active
        data["remaining_seconds"] = rem_sec
        data["remaining_hours"] = round(rem_sec / 3600, 1)
        data["episodes_remaining"] = ep_rem
        data["started_date"] = datetime.fromtimestamp(data["started_at"]).strftime("%Y-%m-%d %H:%M:%S")
        data["expiry_date"] = datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M:%S")
        return data


def activate_trial(user_id: int) -> Tuple[bool, str, Optional[Dict]]:
    uid = int(user_id)
    cfg = get_trial_config()
    if not cfg["enabled"]:
        return False, "Free trial is currently disabled by Admin.", None

    existing = get_trial(uid)
    if existing:
        if existing["is_active"]:
            return False, "You already have an active Free Trial!", existing
        return False, "You have already used your Free Trial. Upgrade to Premium to continue!", existing

    now = int(time.time())
    hours = cfg["hours"]
    ep_limit = cfg["episodes"]
    exp = now + (hours * 3600)

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO trials
            (user_id, started_at, expiry_timestamp, hours, episodes_used, episodes_limit, status)
            VALUES (?, ?, ?, ?, 0, ?, 'active')
            """,
            (uid, now, exp, hours, ep_limit),
        )
        conn.commit()

    _mongo_upsert("trials", {"user_id": uid}, {
        "user_id": uid, "started_at": now, "expiry_timestamp": exp,
        "hours": hours, "episodes_used": 0, "episodes_limit": ep_limit, "status": "active",
    })

    trial_data = get_trial(uid)
    return True, "Free Trial activated!", trial_data


def increment_trial_usage(user_id: int, count: int = 1):
    uid = int(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE trials SET episodes_used = episodes_used + ? WHERE user_id = ?",
            (int(count), uid),
        )
        conn.commit()
        cur = conn.execute("SELECT episodes_used FROM trials WHERE user_id = ?", (uid,))
        row = cur.fetchone()
    if row is not None and mongo_is_enabled():
        _mongo_upsert("trials", {"user_id": uid}, {"episodes_used": row[0]})


def reset_trial(user_id: int) -> bool:
    uid = int(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM trials WHERE user_id = ?", (uid,))
        deleted = cur.rowcount > 0
        conn.commit()
    _mongo_delete("trials", {"user_id": uid})
    return deleted


def list_trials() -> List[Dict]:
    now = int(time.time())
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT * FROM trials ORDER BY started_at DESC")
        out = []
        for r in cur.fetchall():
            d = dict(r)
            exp = d["expiry_timestamp"]
            ep_rem = max(0, int(d["episodes_limit"]) - int(d["episodes_used"]))
            d["is_active"] = (exp > now) and (ep_rem > 0) and (d.get("status", "active") == "active")
            d["remaining_hours"] = round(max(0, exp - now) / 3600, 1)
            d["episodes_remaining"] = ep_rem
            d["expiry_date"] = datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M:%S")
            out.append(d)
        return out


def _normalize_scope(lang: Optional[str]) -> str:
    if not lang:
        return "all"
    s = lang.strip().lower()
    if s in ("all", "any", "*", "ஆல்", "எல்லாம்"):
        return "all"
    return s


def init_multi_sub_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_subscriptions (
                user_id INTEGER,
                scope TEXT,
                expiry_timestamp INTEGER,
                days INTEGER,
                added_by INTEGER,
                created_at INTEGER,
                PRIMARY KEY (user_id, scope)
            )
            """
        )
        # Migrate any existing subscriptions rows into user_subscriptions
        try:
            cur = conn.cursor()
            cur.execute("SELECT user_id, expiry_timestamp, days, language, added_by, created_at FROM subscriptions")
            for r in cur.fetchall():
                sc = _normalize_scope(r[3])
                conn.execute(
                    """
                    INSERT OR IGNORE INTO user_subscriptions
                    (user_id, scope, expiry_timestamp, days, added_by, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (r[0], sc, r[1], r[2], r[4], r[5]),
                )
        except Exception:
            pass
        conn.commit()


init_multi_sub_db()
init_saved_stories_db()

# Pull back subscriptions/admins/trials/settings from MongoDB (if configured)
# into the local SQLite cache — this is what makes data survive a restart
# on hosts that wipe local disk (e.g. Render) between deployments.
restore_sqlite_from_mongo()


def add_subscription_scope(user_id: int, days: int, added_by: int = 0, language: Optional[str] = None) -> Dict:
    uid = int(user_id)
    days = int(days)
    now = int(time.time())
    scope = _normalize_scope(language)

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM user_subscriptions WHERE user_id = ? AND scope = ?",
            (uid, scope),
        )
        existing = cur.fetchone()

        if existing and existing["expiry_timestamp"] > now:
            base_time = existing["expiry_timestamp"]
            new_expiry = base_time + (days * 86400)
            total_days = existing["days"] + days
        else:
            base_time = now
            new_expiry = now + (days * 86400)
            total_days = days

        cur.execute(
            """
            INSERT OR REPLACE INTO user_subscriptions
            (user_id, scope, expiry_timestamp, days, added_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (uid, scope, new_expiry, total_days, int(added_by), now),
        )
        conn.commit()

        _mongo_upsert("user_subscriptions", {"user_id": uid, "scope": scope}, {
            "user_id": uid, "scope": scope, "expiry_timestamp": new_expiry,
            "days": total_days, "added_by": int(added_by), "created_at": now,
        })

        # Also keep `subscriptions` updated with latest/max expiry for backward compatibility
        cur.execute("SELECT MAX(expiry_timestamp) AS max_exp FROM user_subscriptions WHERE user_id = ?", (uid,))
        max_row = cur.fetchone()
        max_exp = int(max_row["max_exp"] or new_expiry)
        conn.execute(
            """
            INSERT OR REPLACE INTO subscriptions
            (user_id, expiry_timestamp, days, language, added_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (uid, max_exp, days, scope, int(added_by), now),
        )
        conn.commit()

        _mongo_upsert("subscriptions", {"user_id": uid}, {
            "user_id": uid, "expiry_timestamp": max_exp, "days": days,
            "language": scope, "added_by": int(added_by), "created_at": now,
        })

        return {
            "user_id": uid,
            "scope": scope,
            "expiry_timestamp": new_expiry,
            "expiry_date": datetime.fromtimestamp(new_expiry).strftime("%Y-%m-%d %H:%M:%S"),
            "days_added": days,
            "language": scope,
        }


def get_active_subscriptions(user_id: int) -> List[Dict]:
    uid = int(user_id)
    now = int(time.time())
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM user_subscriptions WHERE user_id = ? AND expiry_timestamp > ? ORDER BY expiry_timestamp DESC",
            (uid, now),
        )
        rows = []
        for r in cur.fetchall():
            d = dict(r)
            exp = d["expiry_timestamp"]
            d["is_active"] = True
            d["remaining_seconds"] = max(0, exp - now)
            d["remaining_days"] = round(d["remaining_seconds"] / 86400, 1)
            d["expiry_date"] = datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M:%S")
            d["scope"] = _normalize_scope(d.get("scope"))
            rows.append(d)
        return rows


def has_scope_access(user_id: int, content_lang: Optional[str] = None) -> Tuple[bool, str]:
    uid = int(user_id)
    if is_owner(uid):
        return True, "Owner (All)"
    if is_admin(uid):
        return True, "Admin (All)"

    active_subs = get_active_subscriptions(uid)
    if active_subs:
        scopes = [s["scope"] for s in active_subs]
        if "all" in scopes:
            all_sub = next(s for s in active_subs if s["scope"] == "all")
            return True, f"Premium ALL ({all_sub['remaining_days']}d left)"

        target = _normalize_scope(content_lang)
        if target == "all":
            # User has specific language subscriptions (e.g. tamil, hindi), allow search/browse and filter/check per show
            return True, f"Premium ({', '.join(scopes)})"

        if target in scopes:
            matched = next(s for s in active_subs if s["scope"] == target)
            return True, f"Premium {target.upper()} ({matched['remaining_days']}d left)"

        return False, f"Requires Premium for '{target.upper()}' (Active: {', '.join(s.upper() for s in scopes)})"

    trial = get_trial(uid)
    if trial and trial["is_active"]:
        return True, f"Trial ({trial['episodes_remaining']} eps / {trial['remaining_hours']}h left)"

    if uid in config.AUTH_USERS:
        return True, "Authorized User"

    return False, "No active subscription"
