"""Paused stories (Pause / Resume system).

Every user has his own list of paused stories, stored in the bot settings table (which is mirrored to
MongoDB when MONGO_URL is set) so it survives restarts and redeploys. There is NO limit on how many
stories a user can pause. One story = one entry: pausing the same story again only updates it.
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Dict, List, Optional

_PREFIX = "paused_stories_"


def _get(key: str) -> str:
    try:
        from admin_db import get_setting
        return get_setting(key, "") or ""
    except Exception:
        return ""


def _set(key: str, value: str) -> None:
    try:
        from admin_db import set_setting
        set_setting(key, value)
    except Exception:
        pass


def key_for(slug: str) -> str:
    """Short id (fits Telegram's 64 byte callback_data limit) for a story slug."""
    return hashlib.md5((slug or "").encode("utf-8")).hexdigest()[:10]


def to_spec(indices: List[int]) -> str:
    """[1,2,3,5,7,8] -> '1-3,5,7-8'"""
    nums = sorted({int(i) for i in indices if int(i) > 0})
    parts: List[str] = []
    i = 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        parts.append(str(nums[i]) if i == j else f"{nums[i]}-{nums[j]}")
        i = j + 1
    return ",".join(parts)


def from_spec(spec: str) -> List[int]:
    out: List[int] = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            if "-" in part:
                a, b = part.split("-", 1)
                out.extend(range(int(a), int(b) + 1))
            else:
                out.append(int(part))
        except ValueError:
            continue
    return sorted(set(out))


def _load(uid: int) -> Dict[str, Dict[str, Any]]:
    raw = _get(f"{_PREFIX}{int(uid)}")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(uid: int, data: Dict[str, Dict[str, Any]]) -> None:
    _set(f"{_PREFIX}{int(uid)}", json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def save_paused(uid: int, slug: str, title: str, lang: str, mode: str, remaining: List[int],
                total: int, replace: bool = False, author: str = "", language: str = "") -> Optional[Dict[str, Any]]:
    """Create or UPDATE the paused entry of `slug`.

    replace=True  : `remaining` is the new full list (the run was started from /resume).
    replace=False : `remaining` is merged with what was already paused for this story."""
    remaining = sorted({int(i) for i in remaining if int(i) > 0})
    data = _load(uid)
    old = data.get(slug) or {}
    if not replace and old:
        remaining = sorted(set(from_spec(old.get("remaining", ""))) | set(remaining))
    if not remaining:
        data.pop(slug, None)
        _save(uid, data)
        return None
    rec = {
        "slug": slug, "key": key_for(slug), "title": title or slug, "lang": lang or "all",
        "mode": mode or "audio", "remaining": to_spec(remaining), "left": len(remaining),
        "total": int(total or 0), "author": author or old.get("author", ""),
        "language": language or old.get("language", ""),
        "created": old.get("created") or int(time.time()), "updated": int(time.time()),
    }
    data[slug] = rec
    _save(uid, data)
    return rec


def list_paused(uid: int) -> List[Dict[str, Any]]:
    recs = list(_load(uid).values())
    recs.sort(key=lambda r: r.get("updated", 0), reverse=True)
    return recs


def get_paused(uid: int, key: str) -> Optional[Dict[str, Any]]:
    for rec in _load(uid).values():
        if rec.get("key") == key:
            return rec
    return None


def get_by_slug(uid: int, slug: str) -> Optional[Dict[str, Any]]:
    return _load(uid).get(slug)


def remove_paused(uid: int, key_or_slug: str) -> bool:
    data = _load(uid)
    for slug, rec in list(data.items()):
        if slug == key_or_slug or rec.get("key") == key_or_slug:
            data.pop(slug, None)
            _save(uid, data)
            return True
    return False


def mark_done(uid: int, slug: str, done: List[int]) -> None:
    """Episodes that were downloaded successfully leave the paused list; a finished story vanishes."""
    data = _load(uid)
    rec = data.get(slug)
    if not rec or not done:
        return
    left = sorted(set(from_spec(rec.get("remaining", ""))) - {int(i) for i in done})
    if left:
        rec["remaining"], rec["left"], rec["updated"] = to_spec(left), len(left), int(time.time())
        data[slug] = rec
    else:
        data.pop(slug, None)
    _save(uid, data)
