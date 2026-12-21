import sqlite3
from pathlib import Path
from typing import Optional, Dict

from config import get_writable_dir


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


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS file_cache (
                show_id TEXT,
                ep_index INTEGER,
                mode TEXT,
                file_id TEXT,
                file_unique_id TEXT,
                file_path TEXT,
                duration INTEGER,
                title TEXT,
                PRIMARY KEY (show_id, ep_index, mode)
            )
            """
        )
        conn.commit()


def get_cached_file(show_id: str, ep_index: int, mode: str) -> Optional[Dict]:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM file_cache WHERE show_id = ? AND ep_index = ? AND mode = ?",
            (str(show_id), int(ep_index), str(mode)),
        )
        row = cur.fetchone()
        if row:
            return dict(row)
    return None


def save_cached_file(
    show_id: str,
    ep_index: int,
    mode: str,
    file_id: str,
    file_unique_id: str = "",
    file_path: str = "",
    duration: int = 0,
    title: str = "",
):
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO file_cache 
            (show_id, ep_index, mode, file_id, file_unique_id, file_path, duration, title)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(show_id),
                int(ep_index),
                str(mode),
                str(file_id),
                str(file_unique_id),
                str(file_path),
                int(duration),
                str(title),
            ),
        )
        conn.commit()


def delete_cached_file(show_id: str, ep_index: int, mode: Optional[str] = None):
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        if mode:
            # also removes the per-profile variants ("audio:v2", "audio:v2:<hash>") of that mode
            conn.execute(
                "DELETE FROM file_cache WHERE show_id = ? AND ep_index = ? AND (mode = ? OR mode LIKE ?)",
                (str(show_id), int(ep_index), str(mode), str(mode) + ":%"),
            )
        else:
            conn.execute(
                "DELETE FROM file_cache WHERE show_id = ? AND ep_index = ?",
                (str(show_id), int(ep_index)),
            )
        conn.commit()
