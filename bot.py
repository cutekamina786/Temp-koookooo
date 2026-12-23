from typing import Optional

def _sanitize_thumb_file(path_str: Optional[str]) -> Optional[str]:
    if not path_str:
        return None
    from pathlib import Path
    p = Path(path_str)
    if not p.exists() or p.stat().st_size < 64:
        return None
    try:
        from PIL import Image
        with Image.open(p) as im:
            im = im.convert("RGB")
            im.thumbnail((320, 320))
            clean_path = p.with_name(f"thumb_clean_{p.stem}.jpg")
            im.save(clean_path, format="JPEG", quality=85, optimize=True)
            if clean_path.exists() and clean_path.stat().st_size > 0:
                return str(clean_path)
    except Exception:
        pass
    return str(p)


def _resolve_user_thumb_path(uid: int, fallback_path: Optional[str]) -> Optional[str]:
    """Path of the user's custom cover (/set_thumb) as a Telegram-ready JPEG, or the cleaned
    `fallback_path` when the user has no custom cover / it can not be downloaded.
    The local copy is named after the file_id, so a new /set_thumb photo is never served from
    an old cached file."""
    clean_fallback = _sanitize_thumb_file(fallback_path)
    custom_fid = _get_user_thumb(uid)
    if not custom_fid:
        return clean_fallback
    import hashlib
    key = hashlib.sha1(custom_fid.encode("utf-8")).hexdigest()[:12]
    out_file = config.TEMP_DIR / f"custom_meta_thumb_{int(uid)}_{key}.jpg"
    try:
        for old in config.TEMP_DIR.glob(f"*custom_meta_thumb_{int(uid)}*"):
            if key not in old.name:
                old.unlink(missing_ok=True)          # leftovers of an earlier cover
    except Exception:
        pass
    try:
        if out_file.exists() and out_file.stat().st_size > 64:
            cleaned = _sanitize_thumb_file(str(out_file))
            if cleaned:
                return cleaned
    except Exception:
        pass
    try:
        import requests
        info_res = requests.get(
            f"https://api.telegram.org/bot{config.BOT_TOKEN}/getFile",
            params={"file_id": custom_fid},
            timeout=15,
        )
        info_data = info_res.json() if info_res.content else {}
        file_path = ((info_data.get("result") or {}).get("file_path") or "").strip()
        if file_path:
            dl_res = requests.get(
                f"https://api.telegram.org/file/bot{config.BOT_TOKEN}/{file_path}",
                timeout=20,
            )
            if dl_res.status_code == 200 and dl_res.content:
                config.TEMP_DIR.mkdir(parents=True, exist_ok=True)
                out_file.write_bytes(dl_res.content)
                cleaned = _sanitize_thumb_file(str(out_file))
                if cleaned:
                    return cleaned
    except Exception as e:
        log.warning(f"Failed downloading custom user thumb for {uid}: {e}")
    return clean_fallback


def _episode_thumb_path(uid: int, default_path: Optional[str], cover_on: bool) -> Optional[str]:
    """Thumbnail for one uploaded episode (audio AND video use this):
    custom /set_thumb cover only when the Cover button is ON, otherwise the default story image."""
    if cover_on and _get_user_thumb(uid):
        return _resolve_user_thumb_path(uid, default_path)
    return default_path


import asyncio
import email.utils
import json
import logging
import re
import time
import html
import threading
from datetime import timezone
from pathlib import Path
from typing import Optional, Dict, Any, List

from pyrogram import Client, filters, idle
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from pyrogram.errors import FloodWait

from config import config
import ffmpeg_setup
from downloader import (KuKuFMSession, KuKuFM, SUPPORTED_LANGUAGES, extract_show_language, normalize_lang_name,
                        DownloadCancelled, activate_kuku_refresh_token)
from helpers import (
    extract_kuku_url,
    is_kuku_link_text,
    extract_lang_from_url,
    parse_range,
    sanitize_filename,
    safe_show_id,
    human_size,
    human_time,
    progress_bar,
    generate_video_thumbnail,
    download_audio_thumbnail,
)
from emojis import Emojis
import rich_card
import token_expiry
import pause_store
import forcesub
from cache_db import get_cached_file, save_cached_file, delete_cached_file
from keep_alive import keep_alive
import premium_emoji
from admin_db import (
    is_owner as db_is_owner,
    is_admin as db_is_admin,
    add_admin as db_add_admin,
    remove_admin as db_remove_admin,
    list_admins as db_list_admins,
    add_subscription as db_add_subscription,
    remove_subscription as db_remove_subscription,
    get_subscription as db_get_subscription,
    list_subscriptions as db_list_subscriptions,
    check_user_access as db_check_user_access,
    get_trial_config as db_get_trial_config,
    get_trial as db_get_trial,
    activate_trial as db_activate_trial,
    increment_trial_usage as db_increment_trial_usage,
    grant_trial_minutes as db_grant_trial_minutes,
    add_subscription_scope as db_add_subscription_scope,
    get_active_subscriptions as db_get_active_subscriptions,
    has_scope_access as db_has_scope_access,
    get_registered_users_count as db_get_registered_users_count,
    reset_trial as db_reset_trial,
    list_trials as db_list_trials,
    get_setting as db_get_setting,
    set_setting as db_set_setting,
    save_user_story,
    list_user_saved_stories,
    remove_user_saved_story,
)

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("kukufm-bot")
log.info(f"ffmpeg binary: {ffmpeg_setup.ffmpeg_bin()} | ffprobe: {ffmpeg_setup.ffprobe_bin() or 'not installed (using ffmpeg -i fallback)'}")

_ORIG_TIME = time.time
_ORIG_TIME_NS = getattr(time, "time_ns", None)
_CLOCK_OFFSET = 0.0


def _detect_server_time_offset() -> float:
    endpoints = [
        "https://api.telegram.org",
        "https://kukufm.com",
        "https://www.google.com",
    ]
    for url in endpoints:
        try:
            import requests
            r = requests.head(url, timeout=5, allow_redirects=True)
            date_hdr = r.headers.get("Date")
            if date_hdr:
                dt = email.utils.parsedate_to_datetime(date_hdr)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp() - _ORIG_TIME()
        except Exception:
            continue
    return 0.0


def apply_clock_sync():
    global _CLOCK_OFFSET
    mode = (config.TIME_OFFSET_SECONDS or "auto").strip().lower()
    offset = 0.0
    if mode == "auto":
        detected = _detect_server_time_offset()
        if abs(detected) > 15.0:
            offset = detected
    else:
        try:
            offset = float(mode)
        except ValueError:
            offset = 0.0

    if abs(offset) > 0.0:
        _CLOCK_OFFSET = offset

        def _synced_time() -> float:
            return _ORIG_TIME() + _CLOCK_OFFSET

        time.time = _synced_time
        if _ORIG_TIME_NS is not None:
            def _synced_time_ns() -> int:
                return _ORIG_TIME_NS() + int(_CLOCK_OFFSET * 1_000_000_000)

            time.time_ns = _synced_time_ns
        log.warning(f"Clock offset applied: {_CLOCK_OFFSET:+.1f}s to prevent MTProto msg_id future drift.")


apply_clock_sync()

config.ensure_dirs()
app = Client(
    "kukufm_bot",
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    bot_token=config.BOT_TOKEN,
    workdir=str(config.TEMP_DIR),
)

# Premium (custom) emoji + coloured inline buttons.
# Patches Client.send_message/edit_message_text/etc. and
# InlineKeyboardButton so every existing button/message gets this
# automatically — no call site in this file needs to change.
# Disable with env vars PREMIUM_EMOJI=false / COLOR_BUTTONS=false.
premium_emoji.install()
try:
    premium_emoji.install_api_icons()      # Premium icons also on the raw Bot-API (dict) buttons
except Exception as _e:  # pragma: no cover
    logging.getLogger("bot").warning("API button icons not enabled: %s", _e)

USER_STATE: Dict[int, Dict[str, Any]] = {}
ACTIVE_DOWNLOAD_CANCEL: set = set()
ACTIVE_DOWNLOAD_RUNNING: set = set()
ACTIVE_DOWNLOAD_PAUSE: set = set()                 # Pause pressed (a Pause is a Cancel that also saves progress)
ACTIVE_DOWNLOAD_EVENTS: Dict[int, set] = {}        # uid -> threading.Events of the running downloads
_ACTIVE_COUNT: Dict[int, int] = {}                 # uid -> number of running download wizards
USER_LANG: Dict[int, str] = {}
kuku_session = KuKuFMSession()


def get_user_lang(uid: int) -> str:
    return USER_LANG.get(uid, (config.KUKU_LANG or "all").strip().lower() or "all")


def is_owner(uid: int) -> bool:
    return db_is_owner(uid)


def is_admin(uid: int) -> bool:
    return db_is_admin(uid)


def is_authorized(uid: int) -> bool:
    has_access, _ = db_check_user_access(uid)
    return has_access


def owner_only(func):
    async def wrapper(client, msg: Message):
        if not is_owner(msg.from_user.id):
            return await msg.reply_text(f"{Emojis.CROSS} Owner only command.")
        return await func(client, msg)
    return wrapper


def admin_only(func):
    async def wrapper(client, msg: Message):
        if not is_admin(msg.from_user.id):
            return await msg.reply_text(f"{Emojis.CROSS} Admin only command.")
        return await func(client, msg)
    return wrapper


def build_no_access_markup(uid: int) -> InlineKeyboardMarkup:
    trial = db_get_trial(uid)
    t_cfg = db_get_trial_config()
    btns = []
    if not trial and t_cfg["enabled"]:
        btns.append(InlineKeyboardButton(f"🟢 Activate Free Trial ({t_cfg['episodes']} Eps / {t_cfg['hours']}h)", callback_data="trial:activate"))
    elif trial:
        btns.append(InlineKeyboardButton("🟢 Trial Details", callback_data="trial:details"))
    btns.append(InlineKeyboardButton("🔵 View Premium Plans", callback_data="premium:info"))
    # 2-column grid: pair buttons two per row, last odd one gets its own row
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    return InlineKeyboardMarkup(rows)


def auth_required(func):
    async def wrapper(client, msg: Message):
        uid = msg.from_user.id
        if not _has_full_bot_access(uid):
            await send_no_sub_notice(msg.chat.id, reply_to_message_id=msg.id, user_id=msg.from_user.id if msg.from_user else msg.chat.id)
            return
        return await func(client, msg)
    return wrapper


async def safe_edit(msg: Message, text: str, markup=None):
    try:
        return await msg.edit_text(text, reply_markup=markup)
    except FloodWait as e:
        await asyncio.sleep(e.value)
        return await msg.edit_text(text, reply_markup=markup)
    except Exception:
        return msg


NO_SUB_TEXT = (
    "💎 Your subscription is not active for downloading episodes.\n"
    "Please activate your subscription to use the download features.\n"
    "Contact the admin for access.\n"
    "@SilentKingKiller"
)
CONTACT_ADMIN_BTN_TEXT = "📩Ꮯᴏɴᴛᴀᴄᴛ Ꭺᴅᴍɪɴ"
CONTACT_ADMIN_URL = "https://t.me/SilentKingKiller"



def _format_user_mention(user) -> str:
    if not user:
        return "User"
    full_name = " ".join(
        p for p in [getattr(user, "first_name", None), getattr(user, "last_name", None)] if p
    ).strip()
    if not full_name:
        full_name = getattr(user, "username", None) or str(getattr(user, "id", "User"))
    uid = getattr(user, "id", None)
    if uid:
        return f"[{full_name}](tg://user?id={uid})"
    return full_name


def _has_full_bot_access(uid: int) -> bool:
    try:
        u = int(uid)
    except Exception:
        return False
    try:
        if int(u) == int(config.OWNER_ID):
            return True
    except Exception:
        pass
    if is_owner(u) or is_admin(u) or (u in config.AUTH_USERS):
        return True
    try:
        has_db_acc, _ = db_check_user_access(u)
        if has_db_acc:
            return True
    except Exception:
        pass
    try:
        active_subs = db_get_active_subscriptions(u)
        if active_subs and len(active_subs) > 0:
            return True
    except Exception:
        pass
    try:
        sub = db_get_subscription(u)
        if sub and sub.get("is_active"):
            return True
    except Exception:
        pass
    try:
        trial = db_get_trial(u)
        if trial and trial.get("is_active"):
            return True
    except Exception:
        pass
    return False


def _send_no_sub_sync(chat_id: int, reply_to_message_id: Optional[int] = None) -> bool:
    return True

def _claim_no_sub_slot(c_id: int, msg_id: int) -> bool:
    import json
    try:
        import fcntl
    except ImportError:
        fcntl = None

    now_ts = time.time()
    lock_path = config.TEMP_DIR / f"nosub_guard_{c_id}.lock"
    state_path = config.TEMP_DIR / f"nosub_guard_{c_id}.json"
    config.TEMP_DIR.mkdir(parents=True, exist_ok=True)

    lock_f = open(lock_path, "a+")
    try:
        if fcntl:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        data = {"msgs": {}, "last_sent": 0.0, "last_start": 0.0}
        if state_path.exists():
            try:
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data["msgs"] = loaded.get("msgs") or {}
                    data["last_sent"] = float(loaded.get("last_sent") or 0.0)
                    data["last_start"] = float(loaded.get("last_start") or 0.0)
            except Exception:
                pass

        # Prune entries older than 300s
        data["msgs"] = {
            k: float(v) for k, v in data["msgs"].items()
            if now_ts - float(v) <= 300.0
        }
        if (now_ts - float(data.get("last_start") or 0.0)) < 10.0:
            return False

        if msg_id > 0:
            m_key = str(msg_id)
            if m_key in data["msgs"] and (now_ts - float(data["msgs"][m_key])) <= 300.0:
                return False
            if (now_ts - data["last_sent"]) < 5.0:
                return False
            data["msgs"][m_key] = now_ts
        else:
            if (now_ts - data["last_sent"]) < 5.0:
                return False

        data["last_sent"] = now_ts
        state_path.write_text(json.dumps(data), encoding="utf-8")
        return True
    finally:
        try:
            if fcntl:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            lock_f.close()
        except Exception:
            pass



def _mark_start_sent(c_id: int) -> None:
    import json
    try:
        import fcntl
    except ImportError:
        fcntl = None
    now_ts = time.time()
    lock_path = config.TEMP_DIR / f"nosub_guard_{int(c_id)}.lock"
    state_path = config.TEMP_DIR / f"nosub_guard_{int(c_id)}.json"
    config.TEMP_DIR.mkdir(parents=True, exist_ok=True)
    lock_f = open(lock_path, "a+")
    try:
        if fcntl:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        data = {"msgs": {}, "last_sent": 0.0, "last_start": 0.0}
        if state_path.exists():
            try:
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data["msgs"] = loaded.get("msgs") or {}
                    data["last_sent"] = float(loaded.get("last_sent") or 0.0)
                    data["last_start"] = float(loaded.get("last_start") or 0.0)
            except Exception:
                pass
        data["last_start"] = now_ts
        state_path.write_text(json.dumps(data), encoding="utf-8")
    finally:
        try:
            if fcntl:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            lock_f.close()
        except Exception:
            pass


async def send_no_sub_notice(
    chat_id: int,
    reply_to_message_id: Optional[int] = None,
    user_id: Optional[int] = None,
):
    return


def build_progress_text(stage: str, title: str, pct: float, extra: str = "") -> str:
    bar = progress_bar(int(pct), 100, 20)
    return (
        f"**{stage}**\n"
        f"📄 `{title[:60]}`\n"
        f"`[{bar}]` **{pct:.1f}%**\n"
        f"{extra}"
    )


async def load_and_show_target(
    client: Client,
    msg: Message,
    raw_target: str,
    reply_to_msg_id: Optional[int] = None,
    override_lang: Optional[str] = None,
    uid: Optional[int] = None,
):
    uid = uid or (msg.from_user.id if msg.from_user else msg.chat.id)
    target = extract_kuku_url(raw_target)
    url_lang = extract_lang_from_url(target)
    effective_lang = override_lang or url_lang or get_user_lang(uid)

    log.info(f"Loading target from {uid} (lang={effective_lang}): {target}")
    status = await msg.reply_text("🔎 Loading show info...")

    try:
        kuku = await _load_kuku_full(target, effective_lang)
    except Exception as e:
        log.exception("show load failed")
        return await safe_edit(status, f"{Emojis.CROSS} Failed to load show:\n`{str(e) or type(e).__name__}`")

    total = kuku.get_total_episodes()
    if total == 0:
        return await safe_edit(status, f"{Emojis.CROSS} No episodes found. Check slug/URL.")

    mode = "audio"
    USER_STATE[uid] = {"kuku": kuku, "mode": mode}

    await send_show_card(
        client=client,
        chat_id=msg.chat.id,
        kuku=kuku,
        mode=mode,
        reply_to_msg_id=reply_to_msg_id,
        status_msg=status,
        uid=uid,
    )



# ==============================================================================
# CUSTOM /START CONFIGURATIONS (NORMAL vs PREMIUM, PHOTO, GREEN & BLUE BUTTONS)
# ==============================================================================

def _is_premium_start_user(uid: int) -> bool:
    u = int(uid)
    if is_owner(u) or is_admin(u) or (u in config.AUTH_USERS):
        return True
    if db_get_active_subscriptions(u):
        return True
    trial = db_get_trial(u)
    if trial and trial["is_active"]:
        return True
    return False


def _sanitize_btn_item(b: Any) -> Optional[dict]:
    if not isinstance(b, dict) or not b.get("text"):
        return None
    item = {
        "text": str(b["text"]).strip(),
        "color": _normalize_btn_color(b.get("color")),
    }
    if b.get("custom_emoji_id"):
        item["custom_emoji_id"] = str(b["custom_emoji_id"]).strip()
    if b.get("url"):
        item["url"] = str(b["url"]).strip()
        item["type"] = "url"
        return item
    if b.get("command"):
        cmd = str(b["command"]).strip()
        if not cmd.startswith("/"):
            cmd = "/" + cmd
        item["command"] = cmd
        item["type"] = "command"
        return item
    return None


def _load_start_button_rows(mode: str) -> list[list[dict]]:
    import json
    key = f"start_buttons_{mode}"
    raw = db_get_setting(key, "")
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, list) or not parsed:
            return []
        # Detect 2D rows vs legacy 1D list
        if isinstance(parsed[0], list):
            out_rows: list[list[dict]] = []
            for row in parsed:
                if not isinstance(row, list):
                    continue
                clean_row = []
                for b in row:
                    sb = _sanitize_btn_item(b)
                    if sb:
                        clean_row.append(sb)
                if clean_row:
                    out_rows.append(clean_row)
            return out_rows
        else:
            out_rows = []
            for b in parsed:
                sb = _sanitize_btn_item(b)
                if sb:
                    out_rows.append([sb])
            return out_rows
    except Exception:
        pass
    return []


def _load_start_buttons(mode: str) -> list[dict]:
    flat: list[dict] = []
    for r_idx, row in enumerate(_load_start_button_rows(mode)):
        for c_idx, b in enumerate(row):
            copy_b = dict(b)
            copy_b["row"] = r_idx
            copy_b["col"] = c_idx
            flat.append(copy_b)
    return flat


def _save_start_buttons(mode: str, buttons_or_rows: list) -> None:
    import json
    key = f"start_buttons_{mode}"
    if not buttons_or_rows:
        db_set_setting(key, json.dumps([], ensure_ascii=False))
        return
    if isinstance(buttons_or_rows[0], list):
        rows_to_save = []
        for row in buttons_or_rows:
            clean_row = []
            for b in row:
                sb = _sanitize_btn_item(b)
                if sb:
                    clean_row.append(sb)
            if clean_row:
                rows_to_save.append(clean_row)
        db_set_setting(key, json.dumps(rows_to_save, ensure_ascii=False))
    else:
        rows_to_save = []
        for b in buttons_or_rows:
            sb = _sanitize_btn_item(b)
            if sb:
                rows_to_save.append([sb])
        db_set_setting(key, json.dumps(rows_to_save, ensure_ascii=False))


def _normalize_btn_color(color_token: Optional[str]) -> str:
    c = (color_token or "blue").strip().lower()
    if c in ("green", "g", "success", "பச்சை"):
        return "success"
    if c in ("red", "r", "danger", "சிகப்பு", "சிவப்பு"):
        return "danger"
    if c in ("default", "grey", "gray", "normal", "none", "இயல்பு"):
        return "default"
    return "primary"


def _color_label(style_val: str) -> str:
    return {
        "primary": "🔵 Blue",
        "success": "🟢 Green",
        "danger": "🔴 Red",
        "default": "⚪ Default",
    }.get(style_val, "🔵 Blue")



# 6-button /start menu (used for both Normal and Premium start):
#   Row 1: Search | Save Stories
#   Row 2: Language | Help
#   Row 3: Admin Panel (big, shown ONLY to owner/admins - hidden for free & premium users)
#   Row 4: Contact Admin (big, green, opens URL)
DEFAULT_PREMIUM_6_ROWS = [
    [
        {"text": "🔍 Ꮪᴇᴀʀᴄʜ", "command": "/search", "color": "primary", "type": "command"},
        {"text": "💾 Ꮪᴀᴠᴇ Ꮪᴛᴏʀɪᴇs", "command": "/saved_stories", "color": "success", "type": "command"},
    ],
    [
        {"text": "🌐 Ꮮᴀɴɢᴜᴀɢᴇ", "command": "/lang", "color": "success", "type": "command"},
        {"text": "📚 Ꮋᴇʟᴘ", "command": "/help", "color": "primary", "type": "command"},
    ],
    [
        {"text": "⚙️ Ꭺᴅᴍɪɴ Ꮲᴀɴᴇʟ", "command": "/admin", "color": "danger", "type": "command"},
    ],
    [
        {"text": "💌 Ꮯᴏɴᴛᴀᴄᴛ Ꭺᴅᴍɪɴ", "url": "https://t.me/SilentKingKiller", "color": "success", "type": "url"},
    ],
]
# Normal (no plan) users only get the Contact button.
DEFAULT_NORMAL_ROWS = [
    [
        {"text": "💌 Ꮯᴏɴᴛᴀᴄᴛ Ꭺᴅᴍɪɴ", "url": "https://t.me/SilentKingKiller", "color": "success", "type": "url"},
    ],
]
DEFAULT_START_6_ROWS = DEFAULT_PREMIUM_6_ROWS

# Commands that must only be visible/usable for the owner and admins.
_ADMIN_ONLY_START_CMDS = {"admin"}


def _start_btn_cmd_name(sb: dict) -> str:
    cmd = (sb.get("command") or "").strip()
    if not cmd:
        return ""
    return cmd.split()[0].lstrip("/").split("@")[0].lower()


def _start_btn_visible(sb: dict, viewer_uid: Optional[int]) -> bool:
    """Admin Panel button is shown only to owner/admins (re-checked on every render)."""
    if _start_btn_cmd_name(sb) in _ADMIN_ONLY_START_CMDS:
        if not viewer_uid:
            return False
        try:
            return bool(is_owner(int(viewer_uid)) or is_admin(int(viewer_uid)))
        except Exception:
            return False
    return True

DEFAULT_PREMIUM_START_TEXT = (
    "💎 **Ꮇᴀɢɪᴄ ᎰᎷ — VIP Premium Access**\n"
    "✨ **Welcome, {mention}!**\n\n"
    "🎧 **Fast Audio Episodes • High-Speed Downloads**\n"
    "📚 **Ꮪᴇᴀʀᴄʜ • Ꮪᴀᴠᴇ Ꮪᴛᴏʀɪᴇs • Ꮮᴀɴɢᴜᴀɢᴇ Filter**\n"
    "💎 **Active Plan:** `{plan}`\n\n"
    "👇 **Tap a button below to get started:**"
)


def apply_premium_6_preset(overwrite_text: bool = False, force_buttons: bool = False) -> None:
    applied_flag = (db_get_setting("premium_preset_v70_applied", "") or "").strip()
    existing_rows = _load_start_button_rows("premium")
    if force_buttons or not existing_rows or applied_flag != "1":
        _save_start_buttons("premium", DEFAULT_PREMIUM_6_ROWS)
        db_set_setting("premium_preset_v70_applied", "1")
    cur_txt = (db_get_setting("start_text_premium", "") or "").strip()
    if overwrite_text or not cur_txt:
        db_set_setting("start_text_premium", DEFAULT_PREMIUM_START_TEXT)


def apply_start_6_layout_once() -> None:
    """One time: set the new 6-button /start menu for BOTH Normal and Premium start.
    Runs once (flag) so a layout the admin changes later with /cmk is never touched again."""
    if (db_get_setting("start_layout_6btn_v2", "") or "").strip() == "1":
        return
    _save_start_buttons("premium", DEFAULT_START_6_ROWS)
    _save_start_buttons("normal", DEFAULT_NORMAL_ROWS)
    db_set_setting("premium_preset_v70_applied", "1")
    db_set_setting("start_buttons_2col_v1", "1")   # keep the old 2-col migration from re-pairing the new rows
    db_set_setting("start_layout_6btn_v2", "1")


def apply_start_layout_v3_once() -> None:
    """One time (flag):
      * NORMAL /start  -> only the Contact button (Help / Save Stories / Search / Language removed).
      * PREMIUM /start (also owner / admins, + Admin Panel for them) -> same buttons as before, now in
        mixed blue / green / red. Only a layout that is still the untouched all-blue default is
        recoloured; a layout the owner already customised with /cmk keeps its own colours.
    After this the owner/admins can still edit everything with /cmk."""
    if (db_get_setting("start_layout_v3_mixed", "") or "").strip() == "1":
        return
    _save_start_buttons("normal", DEFAULT_NORMAL_ROWS)
    rows = _load_start_button_rows("premium")
    if not rows:
        _save_start_buttons("premium", DEFAULT_PREMIUM_6_ROWS)
    else:
        cmd_buttons = [b for row in rows for b in row if b.get("command")]
        if cmd_buttons and all((b.get("color") or "primary") == "primary" for b in cmd_buttons):
            palette = {"search": "primary", "saved_stories": "success", "saves": "success",
                       "lang": "success", "language": "success", "help": "primary", "admin": "danger"}
            for row in rows:
                for b in row:
                    if b.get("command"):
                        b["color"] = palette.get(_start_btn_cmd_name(b), "success")
            _save_start_buttons("premium", rows)
    db_set_setting("start_layout_v3_mixed", "1")


def migrate_start_buttons_two_per_row() -> None:
    """One time: /start buttons that are stored one-per-row become two-per-row
    (Search | Saved Stories  /  Language | Contact Admin). Text, colour, url and order of every button are kept.
    Runs once (flag), so a layout the admin changes later with /cmk is never touched again."""
    if (db_get_setting("start_buttons_2col_v1", "") or "").strip() == "1":
        return
    for _mode in ("premium", "normal"):
        try:
            rows = _load_start_button_rows(_mode)
            flat = [b for row in rows for b in row]
            if len(flat) < 2:
                continue
            paired = [flat[i:i + 2] for i in range(0, len(flat), 2)]
            if paired != rows:
                _save_start_buttons(_mode, paired)
        except Exception as _e_mig:
            log.warning(f"Start button layout migration skipped for {_mode}: {_e_mig}")
    db_set_setting("start_buttons_2col_v1", "1")


@app.on_message(filters.command(["preset_premium_6", "setprem6"]) & filters.private)
@admin_only
async def cmd_preset_premium_6(_, msg: Message):
    _save_start_buttons("premium", DEFAULT_PREMIUM_6_ROWS)
    db_set_setting("start_text_premium", DEFAULT_PREMIUM_START_TEXT)
    db_set_setting("premium_preset_v70_applied", "1")
    await msg.reply_text(
        f"{Emojis.CHECK} Applied the **Premium Start** layout (Search + Save Stories | Language + Help | Admin Panel (admins only) | Contact Admin, mixed blue / green / red) & customized Premium message!\n"
        "Use `/cmk` -> **💎 Premium Start** -> **🧪 Preview /start** to view it right now."
    )


def _build_start_keyboard_payload(buttons: list, mode: str = "normal", viewer_uid: Optional[int] = None) -> Optional[dict]:
    rows_2d = _load_start_button_rows(mode) if not buttons else (
        buttons if (isinstance(buttons, list) and buttons and isinstance(buttons[0], list))
        else [[b] for b in buttons]
    )
    if not rows_2d:
        return None
    kb_rows = []
    for r_idx, row in enumerate(rows_2d):
        kb_row = []
        for c_idx, b in enumerate(row):
            sb = _sanitize_btn_item(b)
            if not sb or not _start_btn_visible(sb, viewer_uid):
                continue
            style_val = sb.get("color") or "primary"
            entry: dict[str, Any] = {
                "text": str(sb["text"]),
            }
            if style_val in ("primary", "success", "danger"):
                entry["style"] = style_val
            if sb.get("custom_emoji_id"):
                entry["icon_custom_emoji_id"] = str(sb["custom_emoji_id"])
            if sb.get("url"):
                entry["url"] = str(sb["url"])
            elif sb.get("command"):
                entry["callback_data"] = f"start_cmd:{mode}:{r_idx}:{c_idx}"
            kb_row.append(entry)
        if kb_row:
            kb_rows.append(kb_row)
    return {"inline_keyboard": kb_rows} if kb_rows else None


def _build_start_keyboard_fallback(buttons: list, mode: str = "normal", viewer_uid: Optional[int] = None) -> Optional[InlineKeyboardMarkup]:
    rows_2d = _load_start_button_rows(mode) if not buttons else (
        buttons if (isinstance(buttons, list) and buttons and isinstance(buttons[0], list))
        else [[b] for b in buttons]
    )
    if not rows_2d:
        return None
    kb_rows = []
    for r_idx, row in enumerate(rows_2d):
        kb_row = []
        for c_idx, b in enumerate(row):
            sb = _sanitize_btn_item(b)
            if not sb or not _start_btn_visible(sb, viewer_uid):
                continue
            _fb_style = sb.get("color") if sb.get("color") in ("primary", "success", "danger") else None
            if sb.get("url"):
                kb_row.append(premium_emoji.btn(str(sb["text"]), url=str(sb["url"]), style=_fb_style))
            elif sb.get("command"):
                kb_row.append(premium_emoji.btn(str(sb["text"]), callback_data=f"start_cmd:{mode}:{r_idx}:{c_idx}", style=_fb_style))
        if kb_row:
            kb_rows.append(kb_row)
    return InlineKeyboardMarkup(kb_rows) if kb_rows else None


# ─────────────────────────────────────────────────────────────────────────────
# Bot API (HTTP) helpers
# ─────────────────────────────────────────────────────────────────────────────
_EMOJI_TAG_RE = re.compile(r'<emoji\s+id="(\d+)">(.*?)</emoji>', re.DOTALL)


def _bot_api_html(text: str) -> str:
    """Pyrogram's HTML uses <emoji id="..">, the Bot API only knows <tg-emoji emoji-id="..">.
    Sending the Pyrogram form over the Bot API fails with 400 'Unsupported start tag "emoji"'
    (the /start message then lost its Premium emoji + coloured buttons)."""
    if not text or "<emoji" not in text:
        return text
    return _EMOJI_TAG_RE.sub(lambda m: f'<tg-emoji emoji-id="{m.group(1)}">{m.group(2)}</tg-emoji>', text)


# Telegram allows max 64 bytes of callback_data. A long show slug (e.g. a Tamil title) made
# "show_tmeta:artist:<slug>" too long -> BUTTON_DATA_INVALID and the card lost its cover + colours.
# Long slugs are replaced by a short token ("zz" + 10 hex chars) that is resolved back on click.
_CB_SLUG_MAX = 46
_SLUG_TOKENS: Dict[str, str] = {}


def _cb_slug(slug: str) -> str:
    slug = str(slug or "")
    if len(slug.encode("utf-8")) <= _CB_SLUG_MAX:
        return slug
    import hashlib
    tok = "zz" + hashlib.sha1(slug.encode("utf-8")).hexdigest()[:10]
    if _SLUG_TOKENS.get(tok) != slug:
        _SLUG_TOKENS[tok] = slug
        try:
            db_set_setting(f"slugtok_{tok}", slug)        # survives a restart
        except Exception:
            pass
    return tok


def _unslug(token: str) -> str:
    if token and re.fullmatch(r"zz[0-9a-f]{10}", token):
        val = _SLUG_TOKENS.get(token)
        if not val:
            try:
                val = (db_get_setting(f"slugtok_{token}", "") or "").strip()
            except Exception:
                val = ""
            if val:
                _SLUG_TOKENS[token] = val
        if val:
            return val
    return token



def _send_start_sync(
    chat_id: int,
    reply_to_message_id: Optional[int],
    text: str,
    photo_file_id: str,
    buttons: list,
    mode: str = "normal",
    viewer_uid: Optional[int] = None,
) -> bool:
    import requests

    kb_colored = _build_start_keyboard_payload(buttons, mode=mode, viewer_uid=viewer_uid)
    kb_plain = _build_start_keyboard_fallback(buttons, mode=mode, viewer_uid=viewer_uid)

    import re as _re_fmt
    import html as _html_mod

    def _md_to_tg_html(raw_t: str) -> str:
        slots: dict[str, str] = {}
        def _save_slot(val: str) -> str:
            key = f"@@TGHTMLSLOT{len(slots)}@@"
            slots[key] = val
            return key

        tmp = raw_t or ""
        # Preserve valid Telegram HTML tags like <emoji id="...">...</emoji>, <b>, <i>, <u>, <s>, <code>, <pre>, <a href="...">
        tmp = _re_fmt.sub(
            r'(<emoji\s+id="\d+">.*?</emoji>|<tg-emoji\s+emoji-id="\d+">.*?</tg-emoji>)',
            lambda m: _save_slot(_bot_api_html(m.group(1))),     # Bot API needs <tg-emoji emoji-id="..">
            tmp,
            flags=_re_fmt.DOTALL,
        )
        tmp = _re_fmt.sub(
            r'(<a\s+href="[^"]+">.*?</a>)',
            lambda m: _save_slot(m.group(1)),
            tmp,
            flags=_re_fmt.DOTALL,
        )
        tmp = _re_fmt.sub(
            r'(</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|tg-spoiler)(?:\s[^>]*)?>)',
            lambda m: _save_slot(m.group(1)),
            tmp,
            flags=_re_fmt.IGNORECASE,
        )
        # Protect markdown user mentions [Name](tg://user?id=123)
        tmp = _re_fmt.sub(
            r'\[([^\]]+)\]\((tg://user\?id=\d+)\)',
            lambda m: _save_slot(f'<a href="{_html_mod.escape(m.group(2), quote=True)}">{_html_mod.escape(m.group(1))}</a>'),
            tmp,
        )
        # Protect inline `code`
        tmp = _re_fmt.sub(
            r'`([^`]+)`',
            lambda m: _save_slot(f'<code>{_html_mod.escape(m.group(1))}</code>'),
            tmp,
        )
        tmp = _html_mod.escape(tmp)
        tmp = _re_fmt.sub(r'\*\*([^*]+)\*\*', r'<b>\1</b>', tmp)
        for k, v in slots.items():
            tmp = tmp.replace(k, v)
        return tmp

    if photo_file_id:
        url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendPhoto"
        html_caption = _md_to_tg_html(text)
        payload = {
            "chat_id": int(chat_id),
            "photo": photo_file_id,
            "caption": html_caption,
            "parse_mode": "HTML",
        }
        if reply_to_message_id:
            payload["reply_to_message_id"] = int(reply_to_message_id)
        if kb_colored:
            payload["reply_markup"] = kb_colored
        try:
            res = requests.post(url, json=payload, timeout=15)
            data = res.json() if res.content else {}
            if res.status_code == 200 and data.get("ok"):
                return True
            log.warning(f"sendPhoto colored buttons response: {data}")
        except Exception as e:
            log.warning(f"sendPhoto with colored buttons failed: {e}")

        if kb_plain is not None:
            _fb_rows = []
            for _ri, _row in enumerate(_load_start_button_rows(mode)):
                _r_items = []
                for _ci, _b in enumerate(_row):
                    if not _start_btn_visible(_b, viewer_uid):
                        continue
                    if _b.get("url"):
                        _r_items.append({"text": str(_b["text"]), "url": str(_b["url"])})
                    elif _b.get("command"):
                        _r_items.append({"text": str(_b["text"]), "callback_data": f"start_cmd:{mode}:{_ri}:{_ci}"})
                if _r_items:
                    _fb_rows.append(_r_items)
            if _fb_rows:
                payload["reply_markup"] = {"inline_keyboard": _fb_rows}
        try:
            res2 = requests.post(url, json=payload, timeout=15)
            data2 = res2.json() if res2.content else {}
            if res2.status_code == 200 and data2.get("ok"):
                return True
        except Exception as e2:
            log.warning(f"sendPhoto fallback failed: {e2}")
        return False

    url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendMessage"
    html_text = _md_to_tg_html(text)
    payload = {
        "chat_id": int(chat_id),
        "text": html_text,
        "parse_mode": "HTML",
    }
    if reply_to_message_id:
        payload["reply_to_message_id"] = int(reply_to_message_id)
    if kb_colored:
        payload["reply_markup"] = kb_colored
    try:
        res = requests.post(url, json=payload, timeout=15)
        data = res.json() if res.content else {}
        if res.status_code == 200 and data.get("ok"):
            return True
        log.warning(f"sendMessage colored buttons response: {data}")
    except Exception as e:
        log.warning(f"sendMessage with colored buttons failed: {e}")

    if kb_plain is not None:
        _fb_rows2 = []
        for _ri, _row in enumerate(_load_start_button_rows(mode)):
            _r_items2 = []
            for _ci, _b in enumerate(_row):
                if not _start_btn_visible(_b, viewer_uid):
                    continue
                if _b.get("url"):
                    _r_items2.append({"text": str(_b["text"]), "url": str(_b["url"])})
                elif _b.get("command"):
                    _r_items2.append({"text": str(_b["text"]), "callback_data": f"start_cmd:{mode}:{_ri}:{_ci}"})
            if _r_items2:
                _fb_rows2.append(_r_items2)
        if _fb_rows2:
            payload["reply_markup"] = {"inline_keyboard": _fb_rows2}
    try:
        res2 = requests.post(url, json=payload, timeout=15)
        data2 = res2.json() if res2.content else {}
        if res2.status_code == 200 and data2.get("ok"):
            return True
    except Exception as e2:
        log.warning(f"sendMessage fallback failed: {e2}")
    return False


async def send_custom_start_reply(msg: Message, text: str, mode: str, viewer_uid: Optional[int] = None):
    photo_id = (db_get_setting(f"start_photo_{mode}", "") or "").strip()
    # 2D rows (keeps the real row/column layout + correct callback indexes)
    buttons = _load_start_button_rows(mode)
    ok = await asyncio.to_thread(_send_start_sync, msg.chat.id, msg.id, text, photo_id, buttons, mode, viewer_uid)
    if not ok:
        kb = _build_start_keyboard_fallback(buttons, mode=mode, viewer_uid=viewer_uid)
        if photo_id:
            try:
                return await msg.reply_photo(photo=photo_id, caption=text, reply_markup=kb)
            except Exception:
                pass
        return await msg.reply_text(text, reply_markup=kb)


def _extract_photo_file_id_from_msg(m: Message) -> Optional[str]:
    if m.photo:
        return m.photo.file_id
    if m.document and (m.document.mime_type or "").startswith("image/"):
        return m.document.file_id
    return None

def _meta_key(uid: int, field: str) -> str:
    return f"user_meta_{int(uid)}_{field}"


def _get_user_artist(uid: int) -> Optional[str]:
    val = (db_get_setting(_meta_key(uid, "artist"), "") or "").strip()
    return val if val else None


def _set_user_artist(uid: int, artist: str) -> None:
    db_set_setting(_meta_key(uid, "artist"), artist.strip())
    _set_show_meta_toggle_db(uid, "artist", True)       # a freshly set artist is applied until the user taps Artist off


def _remove_user_artist(uid: int) -> None:
    db_set_setting(_meta_key(uid, "artist"), "")
    _set_show_meta_toggle_db(uid, "artist", False)


def _get_user_thumb(uid: int) -> Optional[str]:
    val = (db_get_setting(_meta_key(uid, "thumb"), "") or "").strip()
    return val if val else None


def _set_user_thumb(uid: int, file_id: str) -> None:
    db_set_setting(_meta_key(uid, "thumb"), file_id.strip())
    _set_show_meta_toggle_db(uid, "cover", True)        # a freshly set cover is applied until the user taps Cover off


def _remove_user_thumb(uid: int) -> None:
    db_set_setting(_meta_key(uid, "thumb"), "")
    _set_show_meta_toggle_db(uid, "cover", False)


def _get_user_caption(uid: int) -> Optional[str]:
    return None


def _set_user_caption(uid: int, caption: str) -> None:
    db_set_setting(_meta_key(uid, "caption"), caption.strip())


def _remove_user_caption(uid: int) -> None:
    db_set_setting(_meta_key(uid, "caption"), "")


def _text_keep_custom_emoji(msg: Message) -> str:
    """msg.text with every Telegram Premium (custom) emoji written as <emoji id="..">x</emoji>.
    msg.text alone drops them, so an owner/admin's premium emoji used to turn into plain emoji."""
    text = msg.text or msg.caption or ""
    entities = msg.entities or msg.caption_entities or []
    custom = []
    for e in entities:
        etype = getattr(getattr(e, "type", None), "name", str(getattr(e, "type", ""))).upper()
        if etype.endswith("CUSTOM_EMOJI") and getattr(e, "custom_emoji_id", None):
            custom.append(e)
    if not custom:
        return text
    raw = text.encode("utf-16-le")            # Telegram offsets / lengths are UTF-16 code units
    out, pos = [], 0
    for e in sorted(custom, key=lambda x: x.offset):
        start, end = e.offset * 2, (e.offset + e.length) * 2
        if start < pos:
            continue
        out.append(raw[pos:start].decode("utf-16-le"))
        out.append(f'<emoji id="{int(e.custom_emoji_id)}">{raw[start:end].decode("utf-16-le")}</emoji>')
        pos = end
    out.append(raw[pos:].decode("utf-16-le"))
    return "".join(out)


def _command_args_keep_emoji(msg: Message) -> str:
    """Text after the /command, premium emoji preserved ('' when there is none)."""
    full = _text_keep_custom_emoji(msg)
    parts = full.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


@app.on_message(filters.command("setstartnormal") & filters.private)
@admin_only
async def cmd_setstartnormal(_, msg: Message):
    custom_text = _command_args_keep_emoji(msg)
    if not custom_text:
        return await msg.reply_text(
            "**Usage:** `/setstartnormal <text>`\n"
            "**Placeholders:** `{mention}`, `{name}`, `{first_name}`, `{last_name}`, `{username}`, `{id}`, `{lang}`, `{plan}`, `{expiry}`, `{days}`"
        )
    db_set_setting("start_text_normal", custom_text)
    await msg.reply_text(f"{Emojis.CHECK} Normal `/start` text updated! (your Premium emoji are kept exactly as you set them)")


@app.on_message(filters.command("setstartpremium") & filters.private)
@admin_only
async def cmd_setstartpremium(_, msg: Message):
    custom_text = _command_args_keep_emoji(msg)
    if not custom_text:
        return await msg.reply_text(
            "**Usage:** `/setstartpremium <text>`\n"
            "**Placeholders:** `{mention}`, `{name}`, `{first_name}`, `{last_name}`, `{username}`, `{id}`, `{lang}`, `{plan}`, `{expiry}`, `{days}`"
        )
    db_set_setting("start_text_premium", custom_text)
    await msg.reply_text(f"{Emojis.CHECK} Premium `/start` text updated! (your Premium emoji are kept exactly as you set them)")


@app.on_message(filters.command("setphotonormal") & filters.private)
@admin_only
async def cmd_setphotonormal(_, msg: Message):
    fid = _extract_photo_file_id_from_msg(msg)
    if not fid and msg.reply_to_message:
        fid = _extract_photo_file_id_from_msg(msg.reply_to_message)
    if fid:
        db_set_setting("start_photo_normal", fid)
        return await msg.reply_text(f"{Emojis.CHECK} Normal `/start` photo updated!")
    USER_STATE[msg.from_user.id] = {"awaiting_start_photo": "normal"}
    await msg.reply_text("📷 Send or forward the photo to set for **Normal** `/start` (or reply to a photo with `/setphotonormal`).")


@app.on_message(filters.command("setphotopremium") & filters.private)
@admin_only
async def cmd_setphotopremium(_, msg: Message):
    fid = _extract_photo_file_id_from_msg(msg)
    if not fid and msg.reply_to_message:
        fid = _extract_photo_file_id_from_msg(msg.reply_to_message)
    if fid:
        db_set_setting("start_photo_premium", fid)
        return await msg.reply_text(f"{Emojis.CHECK} Premium `/start` photo updated!")
    USER_STATE[msg.from_user.id] = {"awaiting_start_photo": "premium"}
    await msg.reply_text("📷 Send or forward the photo to set for **Premium** `/start` (or reply to a photo with `/setphotopremium`).")


def _parse_button_args(raw_args: str, default_mode: str = "normal"):
    tokens = raw_args.strip().split()
    idx = 0
    mode = default_mode
    if idx < len(tokens) and tokens[idx].lower() in ("normal", "premium"):
        mode = tokens[idx].lower()
        idx += 1

    color = "blue"
    if idx < len(tokens) and tokens[idx].lower() in ("green", "blue", "g", "b", "success", "primary", "பச்சை", "நீலம்"):
        color = _normalize_btn_color(tokens[idx])
        idx += 1

    rest = " ".join(tokens[idx:]).strip()
    if "|" in rest:
        left, right = rest.rsplit("|", 1)
        label = left.strip()
        url = right.strip()
    else:
        parts = rest.rsplit(maxsplit=1)
        if len(parts) < 2:
            return None
        label, url = parts[0].strip(), parts[1].strip()

    if not label or not url:
        return None
    if not (url.startswith("http://") or url.startswith("https://") or url.startswith("tg://") or url.startswith("/")):
        return None
    return mode, color, label, url


def _get_start_btn_wizard_markup(mode: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [premium_emoji.btn("🔗 Set URL", callback_data=f"cmk_type:{mode}:url", style="primary")],
        [premium_emoji.btn("⚡ Set Command", callback_data=f"cmk_type:{mode}:command", style="success")],
        [premium_emoji.btn("❌ Cancel", callback_data="cmk_home:cancel", style="danger")],
    ])


def _get_start_btn_mode_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [premium_emoji.btn("👤 Normal Start", callback_data="cmk_mode:normal", style="primary")],
        [premium_emoji.btn("💎 Premium Start", callback_data="cmk_mode:premium", style="success")],
        [premium_emoji.btn("❌ Cancel", callback_data="cmk_home:cancel", style="danger")],
    ])


def _get_cmk_menu_markup(mode: str) -> InlineKeyboardMarkup:
    B = premium_emoji.btn
    rows_2d = _load_start_button_rows(mode)
    kb: list[list[InlineKeyboardButton]] = []
    if not rows_2d:
        kb.append([B("➕ Add First Button", callback_data=f"cmk_add_pos:{mode}:down", style="success")])
    else:
        kb.append([B("⬆️ Top (New Row Above)", callback_data=f"cmk_add_pos:{mode}:top", style="primary")])
        for r_idx, row in enumerate(rows_2d):
            btns_in_row: list[InlineKeyboardButton] = []
            for c_idx, b in enumerate(row):
                b_txt = str(b.get("text") or "Btn")[:18]
                # the button shows the colour it really has on /start
                own = b.get("color") if b.get("color") in ("primary", "success", "danger") else "primary"
                btns_in_row.append(B(b_txt, callback_data=f"cmk_inspect:{mode}:{r_idx}:{c_idx}", style=own))
            kb.append(btns_in_row)
            kb.append([
                B(f"⬅️ Left (Row {r_idx + 1})", callback_data=f"cmk_add_pos:{mode}:left_row:{r_idx}", style="success"),
                B(f"➡️ Right (Row {r_idx + 1})", callback_data=f"cmk_add_pos:{mode}:right_row:{r_idx}", style="primary"),
            ])
            kb.append([
                B(f"⬇️ Below Row {r_idx + 1}", callback_data=f"cmk_add_pos:{mode}:below:{r_idx}", style="success")
            ])
    kb.append([
        B("🧪 Preview /start", callback_data=f"cmk_preview:{mode}", style="success"),
        B("🗑 Clear All", callback_data=f"cmk_clear:{mode}", style="danger"),
    ])
    kb.append([
        B("🔙 Mode", callback_data="cmk_home:open", style="primary"),
    ])
    kb.append([B("✅ Save & Done", callback_data="cmk_home:cancel", style="success")])
    return InlineKeyboardMarkup(kb)


def _get_cmk_icon_markup(mode: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⚡ Keep Name As-it-Is (No Icon)", callback_data=f"cmk_icon:{mode}:skip")],
        [InlineKeyboardButton("❌ Cancel", callback_data="cmk_home:cancel")],
    ])


def _get_cmk_position_markup(mode: str) -> InlineKeyboardMarkup:
    rows_2d = _load_start_button_rows(mode)
    kb = [
        [
            InlineKeyboardButton("⬆️ Top", callback_data=f"cmk_pos:{mode}:top"),
            InlineKeyboardButton("⬇️ Down (New Row)", callback_data=f"cmk_pos:{mode}:down"),
        ],
        [
            InlineKeyboardButton("⬅️ Left (Same Row)", callback_data=f"cmk_pos:{mode}:left"),
            InlineKeyboardButton("➡️ Right (Same Row)", callback_data=f"cmk_pos:{mode}:right"),
        ],
    ]
    for r_idx in range(len(rows_2d)):
        kb.append([
            InlineKeyboardButton(f"📍 Below Row #{r_idx + 1}", callback_data=f"cmk_pos:{mode}:below:{r_idx}")
        ])
    kb.append([InlineKeyboardButton("❌ Cancel", callback_data="cmk_home:cancel")])
    return InlineKeyboardMarkup(kb)


def _get_cmk_color_markup(mode: str) -> InlineKeyboardMarkup:
    B = premium_emoji.btn
    return InlineKeyboardMarkup([
        [
            B("🔵 Blue", callback_data=f"cmk_color:{mode}:primary", style="primary"),
            B("🟢 Green", callback_data=f"cmk_color:{mode}:success", style="success"),
        ],
        [
            B("🔴 Red", callback_data=f"cmk_color:{mode}:danger", style="danger"),
            B("⚪ Default", callback_data=f"cmk_color:{mode}:default", style="primary"),
        ],
        [B("❌ Cancel", callback_data="cmk_home:cancel", style="danger")],
    ])


def _format_layout_preview(mode: str) -> str:
    rows_2d = _load_start_button_rows(mode)
    if not rows_2d:
        return "*(Tap ➕ to place your first button)*"
    lines = []
    for r_idx, row in enumerate(rows_2d):
        cells = []
        for b in row:
            target = b.get("url") or b.get("command") or ""
            col_lbl = _color_label(b.get("color") or "primary")
            cells.append(f"[{b.get('text')} · {col_lbl} -> `{target}`]")
        lines.append(f"**Row {r_idx + 1}:** " + " | ".join(cells))
    return "\n".join(lines)


def _place_button_in_rows(rows_2d: list[list[dict]], item: dict, pos_spec: str) -> list[list[dict]]:
    new_rows = [[dict(b) for b in r] for r in rows_2d if isinstance(r, list) and r]
    if pos_spec == "top":
        new_rows.insert(0, [item])
    elif pos_spec == "down":
        new_rows.append([item])
    elif pos_spec == "left":
        if not new_rows:
            new_rows.append([item])
        else:
            new_rows[-1].insert(0, item)
    elif pos_spec == "right":
        if not new_rows:
            new_rows.append([item])
        else:
            new_rows[-1].append(item)
    elif pos_spec.startswith("left_row:"):
        try:
            tr = int(pos_spec.split(":", 1)[1])
        except Exception:
            tr = len(new_rows) - 1
        if 0 <= tr < len(new_rows):
            new_rows[tr].insert(0, item)
        else:
            new_rows.append([item])
    elif pos_spec.startswith("right_row:"):
        try:
            tr = int(pos_spec.split(":", 1)[1])
        except Exception:
            tr = len(new_rows) - 1
        if 0 <= tr < len(new_rows):
            new_rows[tr].append(item)
        else:
            new_rows.append([item])
    elif pos_spec.startswith("below:"):
        try:
            target_r = int(pos_spec.split(":", 1)[1])
        except Exception:
            target_r = len(new_rows) - 1
        ins_idx = min(max(target_r + 1, 0), len(new_rows))
        new_rows.insert(ins_idx, [item])
    else:
        new_rows.append([item])
    return new_rows


async def _open_cmk_home(msg_or_cb_msg, uid: int, edit: bool = False):
    st = USER_STATE.get(uid)
    if not isinstance(st, dict):
        st = {}
    st["cmk_wizard"] = {"step": "choose_mode"}
    USER_STATE[uid] = st
    txt = (
        "🎛 **Custom Message Keyboard (`/custom_message_keyboard`)**\n\n"
        "Choose **Normal Start** or **Premium Start** to place buttons anywhere using the live **➕** grid "
        "(left/right on the same row, top, or down below), add icon, set URL or Command, and choose per-button color:"
    )
    markup = _get_start_btn_mode_markup()
    if edit:
        try:
            await msg_or_cb_msg.edit_text(txt, reply_markup=markup)
            return
        except Exception:
            pass
    await msg_or_cb_msg.reply_text(txt, reply_markup=markup)


async def _open_cmk_mode_panel(msg_or_cb_msg, uid: int, mode: str, edit: bool = False):
    mode_norm = "premium" if (mode or "").strip().lower() == "premium" else "normal"
    st = USER_STATE.get(uid)
    if not isinstance(st, dict):
        st = {}
    st["cmk_wizard"] = {"step": "mode_panel", "mode": mode_norm}
    USER_STATE[uid] = st
    preview = _format_layout_preview(mode_norm)
    txt = (
        f"🎛 **Custom Keyboard — {mode_norm.title()} Start**\n\n"
        f"**Current Layout:**\n{preview}\n\n"
        "Tap any **➕** button on the grid to place a button in that exact spot (left/right side, above, or below)."
    )
    markup = _get_cmk_menu_markup(mode_norm)
    if edit:
        try:
            await msg_or_cb_msg.edit_text(txt, reply_markup=markup)
            return
        except Exception:
            pass
    await msg_or_cb_msg.reply_text(txt, reply_markup=markup)


async def _start_addbtn_wizard(msg: Message, uid: int, mode: Optional[str] = None):
    if mode and mode.strip().lower() in ("normal", "premium"):
        await _open_cmk_mode_panel(msg, uid, mode.strip().lower(), edit=False)
    else:
        await _open_cmk_home(msg, uid, edit=False)


@app.on_message(filters.command(["custom_message_keyboard", "cmk"]) & filters.private)
@admin_only
async def cmd_custom_message_keyboard(_, msg: Message):
    await _open_cmk_home(msg, msg.from_user.id, edit=False)


@app.on_callback_query(filters.regex(r"^cmk_home:(open|cancel)$"))
async def cb_cmk_home(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Admin only.", show_alert=True)
    act = query.matches[0].group(1)
    st = USER_STATE.get(uid)
    if not isinstance(st, dict):
        st = {}
    if act == "cancel":
        st.pop("cmk_wizard", None)
        st.pop("start_btn_wizard", None)
        USER_STATE[uid] = st
        await query.answer("Saved & closed.", show_alert=False)
        try:
            await query.message.edit_text("✅ Custom keyboard saved and closed.")
        except Exception:
            pass
        return
    await query.answer()
    await _open_cmk_home(query.message, uid, edit=True)


@app.on_callback_query(filters.regex(r"^cmk_mode:(normal|premium)$"))
async def cb_cmk_mode(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Admin only.", show_alert=True)
    mode = query.matches[0].group(1)
    await query.answer()
    await _open_cmk_mode_panel(query.message, uid, mode, edit=True)


@app.on_callback_query(filters.regex(r"^cmk_preview:(normal|premium)$"))
async def cb_cmk_preview(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Admin only.", show_alert=True)
    mode = query.matches[0].group(1)
    await query.answer("Sending live preview...", show_alert=False)
    cur_lang = get_user_lang(uid).upper()
    if mode == "premium":
        apply_premium_6_preset(overwrite_text=False)
    custom_tpl = (db_get_setting(f"start_text_{mode}", "") or "").strip()
    if custom_tpl:
        text = format_user_placeholders(custom_tpl, uid, query.from_user, cur_lang)
    else:
        text = (
            f"**{Emojis.MUSIC} KuKuFM Downloader Bot ({mode.title()} Preview)**\n"
            f"Language Filter: **{cur_lang}**\n\n"
            "`/search` — Search KuKuFM stories\n"
            "`/lang` — Select language\n"
            "`/mysub` — Check subscription"
        )
    await send_custom_start_reply(query.message, text, mode=mode, viewer_uid=uid)


@app.on_callback_query(filters.regex(r"^cmk_clear:(normal|premium)$"))
async def cb_cmk_clear(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Admin only.", show_alert=True)
    mode = query.matches[0].group(1)
    _save_start_buttons(mode, [])
    await query.answer(f"Cleared {mode} buttons.", show_alert=False)
    await _open_cmk_mode_panel(query.message, uid, mode, edit=True)


@app.on_callback_query(filters.regex(r"^cmk_add:(normal|premium)$"))
async def cb_cmk_add(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Admin only.", show_alert=True)
    mode = query.matches[0].group(1)
    st = USER_STATE.get(uid)
    if not isinstance(st, dict):
        st = {}
    st["cmk_wizard"] = {"step": "ask_name", "mode": mode}
    USER_STATE[uid] = st
    await query.answer()
    try:
        await query.message.edit_text(
            f"1️⃣ **Button Name ({mode.title()} Start)**\n\n"
            "Send the **button name** now (e.g. `Search`, `My Plan`, `Save Stories`):\n"
            "Send `/cancel` to stop."
        )
    except Exception:
        await query.message.reply_text("1️⃣ Send the **button name** now (or `/cancel`):")


@app.on_callback_query(filters.regex(r"^cmk_add_pos:(normal|premium):(.+)$"))
async def cb_cmk_add_pos(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Admin only.", show_alert=True)
    mode = query.matches[0].group(1)
    pos_spec = query.matches[0].group(2)
    st = USER_STATE.get(uid)
    if not isinstance(st, dict):
        st = {}
    st["cmk_wizard"] = {"step": "ask_name", "mode": mode, "position": pos_spec}
    USER_STATE[uid] = st
    await query.answer()
    try:
        await query.message.edit_text(
            f"1️⃣ **Button Name ({mode.title()} Start)**\n\n"
            "Send the **button name** now (e.g. `Search`, `My Plan`, `Save Stories`):\n"
            "Send `/cancel` to stop."
        )
    except Exception:
        await query.message.reply_text("1️⃣ Send the **button name** now (or `/cancel`):")


@app.on_callback_query(filters.regex(r"^cmk_inspect:(normal|premium):(\d+):(\d+)$"))
async def cb_cmk_inspect(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Admin only.", show_alert=True)
    mode = query.matches[0].group(1)
    r_idx = int(query.matches[0].group(2))
    c_idx = int(query.matches[0].group(3))
    rows_2d = _load_start_button_rows(mode)
    if not (0 <= r_idx < len(rows_2d) and 0 <= c_idx < len(rows_2d[r_idx])):
        return await query.answer("Button not found.", show_alert=True)
    btn = rows_2d[r_idx][c_idx]
    target = btn.get("url") or btn.get("command") or "N/A"
    await query.answer()
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔵 Blue", callback_data=f"cmk_edit_col:{mode}:{r_idx}:{c_idx}:primary"),
            InlineKeyboardButton("🟢 Green", callback_data=f"cmk_edit_col:{mode}:{r_idx}:{c_idx}:success"),
        ],
        [
            InlineKeyboardButton("🔴 Red", callback_data=f"cmk_edit_col:{mode}:{r_idx}:{c_idx}:danger"),
            InlineKeyboardButton("⚪ Default", callback_data=f"cmk_edit_col:{mode}:{r_idx}:{c_idx}:default"),
        ],
        [InlineKeyboardButton("🗑 Remove This Button", callback_data=f"cmk_del:{mode}:{r_idx}:{c_idx}")],
        [InlineKeyboardButton("🔙 Back to Layout", callback_data=f"cmk_mode:{mode}")],
    ])
    try:
        await query.message.edit_text(
            f"🔘 **Button Details ({mode.title()} Start)**\n"
            f"• **Label:** {btn.get('text')}\n"
            f"• **Color:** {_color_label(btn.get('color') or 'primary')}\n"
            f"• **Target:** `{target}`\n\n"
            "Change color, remove this button, or go back to the layout grid:",
            reply_markup=kb,
        )
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^cmk_edit_col:(normal|premium):(\d+):(\d+):(primary|success|danger|default)$"))
async def cb_cmk_edit_col(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Admin only.", show_alert=True)
    mode = query.matches[0].group(1)
    r_idx = int(query.matches[0].group(2))
    c_idx = int(query.matches[0].group(3))
    col_val = query.matches[0].group(4)
    rows_2d = _load_start_button_rows(mode)
    if not (0 <= r_idx < len(rows_2d) and 0 <= c_idx < len(rows_2d[r_idx])):
        return await query.answer("Button not found.", show_alert=True)
    rows_2d[r_idx][c_idx]["color"] = col_val
    _save_start_buttons(mode, rows_2d)
    await query.answer("Color updated!", show_alert=False)
    await _open_cmk_mode_panel(query.message, uid, mode, edit=True)


@app.on_callback_query(filters.regex(r"^cmk_del:(normal|premium):(\d+):(\d+)$"))
async def cb_cmk_del(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Admin only.", show_alert=True)
    mode = query.matches[0].group(1)
    r_idx = int(query.matches[0].group(2))
    c_idx = int(query.matches[0].group(3))
    rows_2d = _load_start_button_rows(mode)
    if not (0 <= r_idx < len(rows_2d) and 0 <= c_idx < len(rows_2d[r_idx])):
        return await query.answer("Button not found.", show_alert=True)
    rows_2d[r_idx].pop(c_idx)
    cleaned_rows = [r for r in rows_2d if r]
    _save_start_buttons(mode, cleaned_rows)
    await query.answer("Button removed!", show_alert=False)
    await _open_cmk_mode_panel(query.message, uid, mode, edit=True)


@app.on_callback_query(filters.regex(r"^cmk_icon:(normal|premium):skip$"))
async def cb_cmk_icon_skip(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Admin only.", show_alert=True)
    mode = query.matches[0].group(1)
    st = USER_STATE.get(uid)
    if not isinstance(st, dict):
        st = {}
    wiz = st.get("cmk_wizard") or {"mode": mode}
    wiz["step"] = "choose_action"
    wiz["mode"] = mode
    st["cmk_wizard"] = wiz
    USER_STATE[uid] = st
    await query.answer()
    btn_name = wiz.get("final_name") or wiz.get("name") or "Button"
    try:
        await query.message.edit_text(
            f"3️⃣ **URL or Command for `{btn_name}` ({mode.title()} Start)**\n\n"
            "Do you want a **URL** or a **Command** (like `Search` -> `/search`, `My Plan` -> `/mysub`, `Save Stories` -> `/saved_stories`)?",
            reply_markup=_get_start_btn_wizard_markup(mode),
        )
    except Exception:
        await query.message.reply_text("Choose **Set URL** or **Set Command**:", reply_markup=_get_start_btn_wizard_markup(mode))


@app.on_callback_query(filters.regex(r"^cmk_type:(normal|premium):(url|command)$"))
async def cb_cmk_type(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Admin only.", show_alert=True)
    mode = query.matches[0].group(1)
    choice = query.matches[0].group(2)
    st = USER_STATE.get(uid)
    if not isinstance(st, dict):
        st = {}
    wiz = st.get("cmk_wizard") or {"mode": mode}
    wiz["mode"] = mode
    wiz["action_type"] = choice
    wiz["step"] = "ask_url" if choice == "url" else "ask_command"
    st["cmk_wizard"] = wiz
    USER_STATE[uid] = st
    await query.answer()
    label = wiz.get("final_name") or wiz.get("name") or "Button"
    if choice == "url":
        prompt_txt = (
            f"🔗 **Set URL for `{label}` ({mode.title()})**\n\n"
            "Send the **URL** (e.g. `https://t.me/SilentKingKiller` or `https://kukufm.com`):\n"
            "Send `/cancel` to stop."
        )
    else:
        prompt_txt = (
            f"⚡ **Set Command for `{label}` ({mode.title()})**\n\n"
            "Send the **command** to run when tapped (e.g. `/search`, `/mysub`, `/saved_stories`, `/metadata`, `/trial`, `/lang`):\n"
            "Send `/cancel` to stop."
        )
    try:
        await query.message.edit_text(prompt_txt)
    except Exception:
        await query.message.reply_text(prompt_txt)


@app.on_callback_query(filters.regex(r"^cmk_pos:(normal|premium):(top|down|left|right|below:\d+)$"))
async def cb_cmk_pos(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Admin only.", show_alert=True)
    mode = query.matches[0].group(1)
    pos_spec = query.matches[0].group(2)
    st = USER_STATE.get(uid)
    if not isinstance(st, dict):
        st = {}
    wiz = st.get("cmk_wizard") or {"mode": mode}
    wiz["mode"] = mode
    wiz["position"] = pos_spec
    wiz["step"] = "choose_color"
    st["cmk_wizard"] = wiz
    USER_STATE[uid] = st
    await query.answer()
    label = wiz.get("final_name") or wiz.get("name") or "Button"
    try:
        await query.message.edit_text(
            f"5️⃣ **Choose Color for `{label}` ({mode.title()})**\n\n"
            "Pick the color for this button:",
            reply_markup=_get_cmk_color_markup(mode),
        )
    except Exception:
        await query.message.reply_text("Choose color:", reply_markup=_get_cmk_color_markup(mode))


@app.on_callback_query(filters.regex(r"^cmk_color:(normal|premium):(primary|success|danger|default)$"))
async def cb_cmk_color(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Admin only.", show_alert=True)
    mode = query.matches[0].group(1)
    color_val = query.matches[0].group(2)
    st = USER_STATE.get(uid)
    if not isinstance(st, dict):
        st = {}
    wiz = st.get("cmk_wizard") or {}
    label = (wiz.get("final_name") or wiz.get("name") or "Button").strip()
    action_type = wiz.get("action_type") or "command"
    target_val = (wiz.get("target_val") or "").strip()
    pos_spec = wiz.get("position") or "down"

    if not target_val:
        target_val = "/search" if action_type == "command" else "https://t.me/SilentKingKiller"

    new_item: dict[str, Any] = {
        "text": label,
        "color": color_val,
    }
    if wiz.get("custom_emoji_id"):
        new_item["custom_emoji_id"] = wiz["custom_emoji_id"]
    if action_type == "url":
        new_item["url"] = target_val
        new_item["type"] = "url"
    else:
        if not target_val.startswith("/"):
            target_val = "/" + target_val
        new_item["command"] = target_val
        new_item["type"] = "command"

    current_rows = _load_start_button_rows(mode)
    updated_rows = _place_button_in_rows(current_rows, new_item, pos_spec)
    _save_start_buttons(mode, updated_rows)

    st.pop("cmk_wizard", None)
    st.pop("start_btn_wizard", None)
    USER_STATE[uid] = st

    await query.answer("Button added!", show_alert=False)
    await _open_cmk_mode_panel(query.message, uid, mode, edit=True)


@app.on_callback_query(filters.regex(r"^start_cmd:(normal|premium):(\d+)(?::(\d+))?$"))
async def cb_start_cmd_button(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    mode = query.matches[0].group(1)
    try:
        idx1 = int(query.matches[0].group(2))
        idx2 = int(query.matches[0].group(3)) if query.matches[0].group(3) is not None else None
    except Exception:
        return await query.answer()

    rows_2d = _load_start_button_rows(mode)
    btn = None
    if idx2 is not None:
        if 0 <= idx1 < len(rows_2d) and 0 <= idx2 < len(rows_2d[idx1]):
            btn = rows_2d[idx1][idx2]
    else:
        flat = _load_start_buttons(mode)
        if 0 <= idx1 < len(flat):
            btn = flat[idx1]

    if not btn:
        return await query.answer("Button not found.", show_alert=True)
    cmd_raw = (btn.get("command") or "").strip()
    if not cmd_raw:
        return await query.answer("No command configured.", show_alert=True)
    if not cmd_raw.startswith("/"):
        cmd_raw = "/" + cmd_raw

    if cmd_raw.split()[0].lstrip("/").split("@")[0].lower() in _ADMIN_ONLY_START_CMDS:
        if not (is_owner(uid) or is_admin(uid)):
            return await query.answer("Admin only.", show_alert=True)

    await query.answer("Running " + cmd_raw.split()[0] + "...", show_alert=False)

    class _CmdMsgProxy:
        def __init__(self, base_msg, real_user, cmd_text):
            self._base_msg = base_msg
            self.from_user = real_user
            self.text = cmd_text

        def __getattr__(self, name):
            return getattr(self._base_msg, name)

    proxy_msg = _CmdMsgProxy(query.message, query.from_user, cmd_raw)
    cmd_name = cmd_raw.split()[0].lstrip("/").split("@")[0].lower()

    handler_map = {
        "search": globals().get("cmd_search"),
        "s": globals().get("cmd_search"),
        "lang": globals().get("cmd_lang"),
        "language": globals().get("cmd_lang"),
        "mysub": globals().get("cmd_mysub"),
        "subinfo": globals().get("cmd_mysub"),
        "trial": globals().get("cmd_trial"),
        "trialinfo": globals().get("cmd_trial"),
        "metadata": globals().get("cmd_metadata"),
        "saved_stories": globals().get("cmd_saved_stories"),
        "savedstories": globals().get("cmd_saved_stories"),
        "start": globals().get("cmd_start"),
        "help": globals().get("cmd_help"),
        "admin": globals().get("cmd_admin"),
    }
    fn = handler_map.get(cmd_name)
    if callable(fn):
        try:
            await fn(client, proxy_msg)
            return
        except TypeError:
            try:
                await fn(proxy_msg)
                return
            except Exception as e:
                log.warning(f"Start command button error ({cmd_raw}): {e}")
        except Exception as e:
            log.warning(f"Start command button error ({cmd_raw}): {e}")

    try:
        await query.message.reply_text("👉 Run `" + cmd_raw + "`")
    except Exception:
        pass


@app.on_message(filters.command(["addbtn", "addstartbtn"]) & filters.private)
@admin_only
async def cmd_addstartbtn(_, msg: Message):
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) < 2:
        return await _start_addbtn_wizard(msg, msg.from_user.id, mode=None)

    arg_str = parts[1].strip()
    if arg_str.lower() in ("normal", "premium"):
        return await _start_addbtn_wizard(msg, msg.from_user.id, mode=arg_str.lower())

    parsed = _parse_button_args(arg_str, default_mode="normal")
    if not parsed:
        return await msg.reply_text(
            f"{Emojis.CROSS} Invalid format.\n"
            "Use `/custom_message_keyboard` or `/addbtn` to arrange buttons step-by-step,\n"
            "or `/addbtn [normal|premium] <green|blue|red> <Button Text> | <URL or /command>`"
        )
    mode, color, label, target_val = parsed
    rows_2d = _load_start_button_rows(mode)
    item = {"text": label, "color": color}
    if target_val.startswith("/"):
        item["command"] = target_val
        item["type"] = "command"
    else:
        item["url"] = target_val
        item["type"] = "url"
    rows_2d.append([item])
    _save_start_buttons(mode, rows_2d)
    await msg.reply_text(f"{Emojis.CHECK} Added {_color_label(color)} button to **{mode}** `/start`: **{label}**")


@app.on_message(filters.command(["clearbtn", "clearstartbtn"]) & filters.private)
@admin_only
async def cmd_clearstartbtn(_, msg: Message):
    parts = (msg.text or "").split()
    mode = "all"
    if len(parts) >= 2 and parts[1].strip().lower() in ("normal", "premium", "all"):
        mode = parts[1].strip().lower()

    if mode in ("normal", "all"):
        _save_start_buttons("normal", [])
        db_set_setting("start_photo_normal", "")
    if mode in ("premium", "all"):
        _save_start_buttons("premium", [])
        db_set_setting("start_photo_premium", "")
    await msg.reply_text(f"{Emojis.CHECK} Cleared custom `/start` buttons & photos for: **{mode}**")


def format_user_placeholders(tpl: str, uid: int, u_obj, cur_lang: str) -> str:
    first_name = (u_obj.first_name or "User").strip() if u_obj else "User"
    last_name = (u_obj.last_name or "").strip() if u_obj else ""
    full_name = (f"{first_name} {last_name}".strip() or "User")
    uname = f"@{u_obj.username}" if (u_obj and u_obj.username) else "N/A"
    u_id_int = int(uid)

    mention_md = f"[{full_name}](tg://user?id={u_id_int})"
    mention_first_md = f"[{first_name}](tg://user?id={u_id_int})"
    mention_html = f'<a href="tg://user?id={u_id_int}">{full_name}</a>'
    mention_user = f"@{u_obj.username}" if (u_obj and u_obj.username) else mention_md
    mention_id = f"[`{u_id_int}`](tg://user?id={u_id_int})"

    active_subs_for_start = db_get_active_subscriptions(u_id_int)
    trial_for_start = db_get_trial(u_id_int)
    if is_owner(u_id_int):
        plan_str = "Owner (Unlimited)"
        expiry_str = "Lifetime"
        days_str = "Unlimited"
    elif is_admin(u_id_int):
        plan_str = "Admin (Unlimited)"
        expiry_str = "Lifetime"
        days_str = "Unlimited"
    elif active_subs_for_start:
        top_sub = active_subs_for_start[0]
        plan_str = ", ".join(s["scope"].upper() for s in active_subs_for_start)
        expiry_str = top_sub["expiry_date"]
        days_str = str(top_sub["remaining_days"])
    elif trial_for_start and trial_for_start["is_active"]:
        plan_str = "Free Trial"
        expiry_str = trial_for_start["expiry_date"]
        days_str = f"{trial_for_start['remaining_hours']}h"
    else:
        plan_str = "Free / No Active Plan"
        expiry_str = "N/A"
        days_str = "0"

    return (
        tpl
        .replace("{mention_md}", mention_md)
        .replace("{mention_html}", mention_html)
        .replace("{mention_first}", mention_first_md)
        .replace("{mention_user}", mention_user)
        .replace("{mention_id}", mention_id)
        .replace("{mention}", mention_md)
        .replace("{name}", full_name)
        .replace("{first_name}", first_name)
        .replace("{last_name}", last_name)
        .replace("{username}", uname)
        .replace("{id}", str(u_id_int))
        .replace("{lang}", cur_lang)
        .replace("{plan}", plan_str)
        .replace("{expiry}", expiry_str)
        .replace("{days}", days_str)
    )


def _load_custom_shortcuts() -> dict:
    import json
    raw = db_get_setting("custom_shortcuts_map", "")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return {str(k).lower(): str(v) for k, v in data.items() if k and v}
    except Exception:
        pass
    return {}


def _save_custom_shortcuts(mapping: dict) -> None:
    import json
    db_set_setting("custom_shortcuts_map", json.dumps(mapping, ensure_ascii=False))


@app.on_message(filters.command(["shortcut", "shortcuts"]) & filters.private)
@admin_only
async def cmd_shortcut(_, msg: Message):
    uid = msg.from_user.id
    parts = (msg.text or "").split(maxsplit=1)
    cur_lang = get_user_lang(uid).upper()

    if len(parts) > 1 and parts[1].strip():
        arg = parts[1].strip()
        sc_map = _load_custom_shortcuts()
        key = arg.lstrip("/").lower()
        if key in sc_map:
            rendered = format_user_placeholders(sc_map[key], uid, msg.from_user, cur_lang)
            return await msg.reply_text(rendered)
        rendered_inline = format_user_placeholders(arg, uid, msg.from_user, cur_lang)
        return await msg.reply_text(rendered_inline)

    sc_map = _load_custom_shortcuts()
    custom_lines = []
    if sc_map:
        custom_lines.append("**📌 Saved Custom Shortcuts:**")
        for k in sorted(sc_map.keys()):
            custom_lines.append(f"• `/shortcut {k}`")
        custom_lines.append("")

    help_text = (
        "**⚡ Available Shortcuts & Placeholders (Admin Only)**\n\n"
        "• `{mention}` — Clickable user mention (`[Full Name](tg://user?id=...)`)\n"
        "• `{mention_md}` — Markdown user mention (`[Full Name](tg://user?id=...)`)\n"
        "• `{mention_first}` — Clickable first name mention (`[First Name](tg://user?id=...)`)\n"
        "• `{mention_user}` — `@username` if set, else clickable user mention\n"
        "• `{mention_id}` — Clickable user ID mention (`[ID](tg://user?id=...)`)\n"
        "• `{mention_html}` — HTML user mention (`<a href=\"tg://user?id=...\">Full Name</a>`)\n"
        "• `{name}` — User's full name (first_name + last_name)\n"
        "• `{first_name}` — User's first name\n"
        "• `{last_name}` — User's last name\n"
        "• `{username}` — User's @username or N/A\n"
        "• `{id}` — User's Telegram numeric ID\n"
        "• `{lang}` — Current language filter (ALL, TAMIL, HINDI, etc.)\n"
        "• `{plan}` — Active plan/scope (TAMIL, HINDI, ALL, Free Trial, Free / No Active Plan, etc.)\n"
        "• `{expiry}` — Subscription/trial expiry date or N/A\n"
        "• `{days}` — Remaining days/hours or 0\n\n"
        + ("\n".join(custom_lines) if custom_lines else "")
        + "**Admin Shortcut Commands:**\n"
        "• `/shortcut` — Show all shortcuts & placeholders\n"
        "• `/shortcut <text or name>` — Preview formatted shortcut message\n"
        "• `/setshortcut <name> <template>` — Save a reusable shortcut\n"
        "• `/delshortcut <name>` — Delete a saved shortcut"
    )
    await msg.reply_text(help_text)


@app.on_message(filters.command("setshortcut") & filters.private)
@admin_only
async def cmd_setshortcut(_, msg: Message):
    parts = (msg.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].strip() or not parts[2].strip():
        return await msg.reply_text(
            "**Usage:** `/setshortcut <name> <template>`\n"
            "**Example:** `/setshortcut vip Hello {mention} ({mention_first})! Plan: {plan} ({days}d)`"
        )
    sc_name = parts[1].strip().lstrip("/").lower()
    sc_tpl = parts[2].strip()
    sc_map = _load_custom_shortcuts()
    sc_map[sc_name] = sc_tpl
    _save_custom_shortcuts(sc_map)
    await msg.reply_text(f"{Emojis.CHECK} Saved shortcut **`{sc_name}`**!")


@app.on_message(filters.command("delshortcut") & filters.private)
@admin_only
async def cmd_delshortcut(_, msg: Message):
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        return await msg.reply_text("**Usage:** `/delshortcut <name>`")
    sc_name = parts[1].strip().lstrip("/").lower()
    sc_map = _load_custom_shortcuts()
    if sc_name not in sc_map:
        return await msg.reply_text(f"{Emojis.CROSS} Shortcut `{sc_name}` not found.")
    sc_map.pop(sc_name, None)
    _save_custom_shortcuts(sc_map)
    await msg.reply_text(f"{Emojis.CHECK} Deleted shortcut **`{sc_name}`**.")


def _build_metadata_panel_text(uid: int) -> str:
    cur_artist = _get_user_artist(uid) or "Default (Story Name)"
    cur_thumb = "Custom Photo Set" if _get_user_thumb(uid) else "Default (Story Cover)"
    cur_caption = _get_user_caption(uid) or "Default (Episode Title)"
    return (
        f"✨ Ꮇᴇᴛᴀᴅᴀᴛᴀ Ꮇᴇɴᴜ\n\n"
        f"🎤 Artist: {cur_artist}\n"
        f"🖼 Thumbnail: {cur_thumb}\n"
        f"📝 Caption: {cur_caption}\n\n"
        f"⚙️ Ꭺᴠᴀɪʟᴀʙʟᴇ Ꮯᴏᴍᴍᴀɴᴅs:\n\n"
        f'• "/set_artist" — Set a custom audio artist name.\n'
        f'• "/remove_artist" — Reset artist to the default story name.\n'
        f'• "/set_thumb" — Set a custom thumbnail (send or reply to a photo).\n'
        f'• "/remove_thumb" — Reset thumbnail to the default story cover.\n'
        f'• "/set_caption" — Set a custom episode caption.\n'
        f'• "/remove_caption" — Reset caption to the default episode title.\n\n'
        f"💡 Ꭲɪᴘ: Customize your audio metadata to give every downloaded episode a personalized touch!"
    )


def _build_metadata_colored_rows() -> list:
    return [
        [
            {"text": "🎤 Ꮪᴇᴛ Ꭺʀᴛɪsᴛ", "callback_data": "meta_act:set_artist", "style": "success"},
            {"text": "🗑 Ꭱᴇᴍᴏᴠᴇ Ꭺʀᴛɪsᴛ", "callback_data": "meta_act:remove_artist", "style": "primary"},
        ],
        [
            {"text": "🖼 Ꮪᴇᴛ Ꭲʜᴜᴍʙ", "callback_data": "meta_act:set_thumb", "style": "success"},
            {"text": "🗑 Ꭱᴇᴍᴏᴠᴇ Ꭲʜᴜᴍʙ", "callback_data": "meta_act:remove_thumb", "style": "primary"},
        ],
        [
            {"text": "📝 Ꮪᴇᴛ Ꮯᴀᴘᴛɪᴏɴ", "callback_data": "meta_act:set_caption", "style": "success"},
            {"text": "🗑 Ꭱᴇᴍᴏᴠᴇ Ꮯᴀᴘᴛɪᴏɴ", "callback_data": "meta_act:remove_caption", "style": "primary"},
        ],
    ]


def _build_metadata_panel_markup() -> InlineKeyboardMarkup:
    rows = _build_metadata_colored_rows()
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(b["text"], callback_data=b["callback_data"]) for b in row]
        for row in rows
    ])


def _send_or_edit_metadata_panel(
    chat_id: int,
    text: str,
    reply_to_message_id: Optional[int] = None,
    edit_message_id: Optional[int] = None,
) -> bool:
    import requests
    rows = _build_metadata_colored_rows()
    if edit_message_id:
        url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/editMessageText"
        payload = {
            "chat_id": int(chat_id),
            "message_id": int(edit_message_id),
            "text": text,
            "parse_mode": "Markdown",
            "reply_markup": {"inline_keyboard": rows},
        }
    else:
        url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": int(chat_id),
            "text": text,
            "parse_mode": "Markdown",
            "reply_markup": {"inline_keyboard": rows},
        }
        if reply_to_message_id:
            payload["reply_to_message_id"] = int(reply_to_message_id)
    try:
        res = requests.post(url, json=payload, timeout=15)
        data = res.json() if res.content else {}
        if res.status_code == 200 and data.get("ok"):
            return True
    except Exception as e:
        log.warning(f"Metadata colored panel API request failed: {e}")

    stripped_rows = [
        [{"text": b["text"], "callback_data": b["callback_data"]} for b in row]
        for row in rows
    ]
    payload["reply_markup"] = {"inline_keyboard": stripped_rows}
    try:
        res2 = requests.post(url, json=payload, timeout=15)
        data2 = res2.json() if res2.content else {}
        if res2.status_code == 200 and data2.get("ok"):
            return True
    except Exception as e2:
        log.warning(f"Metadata plain panel API request failed: {e2}")
    return False


@app.on_message(filters.command("metadata") & filters.private)
async def cmd_metadata(_, msg: Message):
    uid = msg.from_user.id
    ok = await asyncio.to_thread(
        _send_or_edit_metadata_panel,
        msg.chat.id,
        _build_metadata_panel_text(uid),
        msg.id,
        None,
    )
    if not ok:
        await msg.reply_text(
            _build_metadata_panel_text(uid),
            reply_markup=_build_metadata_panel_markup(),
        )


@app.on_callback_query(filters.regex(r"^meta_act:(set_artist|remove_artist|set_thumb|remove_thumb|set_caption|remove_caption)$"))
async def cb_metadata_action(_, query: CallbackQuery):
    uid = query.from_user.id
    action = query.matches[0].group(1)
    if action == "set_artist":
        USER_STATE[uid] = {"awaiting_meta": "artist"}
        await query.answer()
        return await query.message.reply_text(
            f"🎤 **Set Custom Artist**\n\n"
            f"Send the artist name now (e.g. `Magic FM`), or `/cancel`."
        )
    if action == "remove_artist":
        _remove_user_artist(uid)
        await query.answer("Artist removed. Reset to default story name.", show_alert=False)
        edited = await asyncio.to_thread(
            _send_or_edit_metadata_panel,
            query.message.chat.id,
            _build_metadata_panel_text(uid),
            None,
            query.message.id,
        )
        if not edited:
            return await safe_edit(query.message, _build_metadata_panel_text(uid), markup=_build_metadata_panel_markup())
        return
    if action == "set_thumb":
        USER_STATE[uid] = {"awaiting_meta": "thumb"}
        await query.answer()
        return await query.message.reply_text(
            f"🖼 **Set Custom Thumbnail**\n\n"
            f"Send or forward a photo now, or `/cancel`."
        )
    if action == "remove_thumb":
        _remove_user_thumb(uid)
        try:
            (config.TEMP_DIR / f"custom_meta_thumb_{int(uid)}.jpg").unlink(missing_ok=True)
        except Exception:
            pass
        await query.answer("Thumbnail removed. Reset to default story image.", show_alert=False)
        edited = await asyncio.to_thread(
            _send_or_edit_metadata_panel,
            query.message.chat.id,
            _build_metadata_panel_text(uid),
            None,
            query.message.id,
        )
        if not edited:
            return await safe_edit(query.message, _build_metadata_panel_text(uid), markup=_build_metadata_panel_markup())
        return
    if action == "set_caption":
        USER_STATE[uid] = {"awaiting_meta": "caption"}
        await query.answer()
        return await query.message.reply_text(
            f"📝 **Set Custom Caption**\n\n"
            f"Send the caption text now (e.g. `Ep {{ep}} - {{title}}`), or `/cancel`."
        )
    if action == "remove_caption":
        _remove_user_caption(uid)
        await query.answer("Caption removed. Reset to default episode title.", show_alert=False)
        edited = await asyncio.to_thread(
            _send_or_edit_metadata_panel,
            query.message.chat.id,
            _build_metadata_panel_text(uid),
            None,
            query.message.id,
        )
        if not edited:
            return await safe_edit(query.message, _build_metadata_panel_text(uid), markup=_build_metadata_panel_markup())
        return


def _save_all_metadata_profile(uid: int, artist: Optional[str] = None, thumb_fid: Optional[str] = None, caption: Optional[str] = None) -> None:
    if artist is not None and artist.strip():
        _set_user_artist(uid, artist.strip())
    if thumb_fid is not None and thumb_fid.strip():
        _set_user_thumb(uid, thumb_fid.strip())
        try:
            (config.TEMP_DIR / f"custom_meta_thumb_{int(uid)}.jpg").unlink(missing_ok=True)
        except Exception:
            pass
    if caption is not None and caption.strip():
        _set_user_caption(uid, caption.strip())
    st = USER_STATE.get(uid)
    if isinstance(st, dict):
        if _get_user_thumb(uid):
            st["meta_cover_on"] = True
        if _get_user_artist(uid):
            st["meta_artist_on"] = True
        if _get_user_caption(uid):
            st["meta_caption_on"] = True


@app.on_message(filters.command("set_save") & filters.private)
async def cmd_set_save(_, msg: Message):
    uid = msg.from_user.id
    fid = _extract_photo_file_id_from_msg(msg)
    if not fid and msg.reply_to_message:
        fid = _extract_photo_file_id_from_msg(msg.reply_to_message)

    raw_text = (msg.text or "").strip()
    parts = raw_text.split(maxsplit=1)
    arg_str = parts[1].strip() if len(parts) >= 2 else ""

    if not arg_str and not fid:
        USER_STATE[uid] = {"awaiting_meta": "save_all"}
        cur_art = _get_user_artist(uid) or "Default (Story Name)"
        cur_cap = _get_user_caption(uid) or "Default (Episode Title)"
        cur_th = "Set" if _get_user_thumb(uid) else "Default (Story Cover)"
        return await msg.reply_text(
            f"💾 **Set & Save All Metadata (`/set_save`)**\n\n"
            f"**Current Saved Values:**\n"
            f"• 🎤 Artist: `{cur_art}`\n"
            f"• 🖼 Thumbnail: `{cur_th}`\n"
            f"• 📝 Caption: `{cur_cap}`\n\n"
            f"**How to set & save now:**\n"
            f"1. Send a **photo** (with optional caption) to save thumbnail/caption, OR\n"
            f"2. Send text as `Artist Name | Caption Template` (e.g. `Magic FM | Ep {{ep}} - {{title}}`), OR\n"
            f"3. Send `/set_save Artist Name | Caption Template` directly.\n"
            f"Send `/cancel` to stop."
        )

    artist_val = None
    caption_val = None
    if arg_str:
        if "|" in arg_str:
            a_part, c_part = arg_str.split("|", 1)
            artist_val = a_part.strip() or None
            caption_val = c_part.strip() or None
        else:
            artist_val = arg_str

    _save_all_metadata_profile(uid, artist=artist_val, thumb_fid=fid, caption=caption_val)
    await msg.reply_text(
        f"{Emojis.CHECK} **Metadata Saved!**\n\n"
        f"• 🎤 Artist: `{_get_user_artist(uid) or 'Default'}`\n"
        f"• 🖼 Thumbnail: `{'Custom Saved' if _get_user_thumb(uid) else 'Default'}`\n"
        f"• 📝 Caption: `{_get_user_caption(uid) or 'Default'}`"
    )


@app.on_message(filters.command(["set_artist", "setartist"]) & filters.private)
async def cmd_set_artist(_, msg: Message):
    uid = msg.from_user.id
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        cur_st = USER_STATE.get(uid) if isinstance(USER_STATE.get(uid), dict) else {}
        cur_st["awaiting_meta"] = "artist"
        USER_STATE[uid] = cur_st
        return await msg.reply_text(
            f"🎤 **Set Custom Artist**\n\n"
            f"Send the artist name now (e.g. `/set_artist Magic FM` or reply with text), or `/cancel`."
        )
    artist_val = parts[1].strip()
    _set_user_artist(uid, artist_val)
    _set_show_meta_toggle_db(uid, "artist", True)
    cur_st = USER_STATE.get(uid) if isinstance(USER_STATE.get(uid), dict) else {}
    cur_st.pop("awaiting_meta", None)
    cur_st["meta_artist_on"] = True
    USER_STATE[uid] = cur_st
    await msg.reply_text(f"{Emojis.CHECK} Audio artist set to: **{artist_val}** (Artist: ON)")


@app.on_message(filters.command("remove_artist") & filters.private)
async def cmd_remove_artist(_, msg: Message):
    uid = msg.from_user.id
    _remove_user_artist(uid)
    await msg.reply_text(f"{Emojis.CHECK} Custom artist removed. Audio artist reset to **Default (Story Name)**.")


@app.on_message(filters.command("set_thumb") & filters.private)
async def cmd_set_thumb(_, msg: Message):
    uid = msg.from_user.id
    fid = _extract_photo_file_id_from_msg(msg)
    if not fid and msg.reply_to_message:
        fid = _extract_photo_file_id_from_msg(msg.reply_to_message)
    if fid:
        _set_user_thumb(uid, fid)
        # Clear any cached local custom thumb so the new image is fetched fresh
        try:
            (config.TEMP_DIR / f"custom_meta_thumb_{int(uid)}.jpg").unlink(missing_ok=True)
        except Exception:
            pass
        return await msg.reply_text(f"{Emojis.CHECK} Custom thumbnail updated!")
    USER_STATE[uid] = {"awaiting_meta": "thumb"}
    await msg.reply_text(
        f"🖼 **Set Custom Thumbnail**\n\n"
        f"Send or forward a photo now (or reply to a photo with `/set_thumb`)."
    )


@app.on_message(filters.command("remove_thumb") & filters.private)
async def cmd_remove_thumb(_, msg: Message):
    uid = msg.from_user.id
    _remove_user_thumb(uid)
    try:
        (config.TEMP_DIR / f"custom_meta_thumb_{int(uid)}.jpg").unlink(missing_ok=True)
    except Exception:
        pass
    await msg.reply_text(f"{Emojis.CHECK} Custom thumbnail removed. Reset to **Default (Story Image)**.")


@app.on_message(filters.command("set_caption") & filters.private)
async def cmd_set_caption(_, msg: Message):
    uid = msg.from_user.id
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        USER_STATE[uid] = {"awaiting_meta": "caption"}
        return await msg.reply_text(
            f"📝 **Set Custom Caption**\n\n"
            f"Send the caption text now (e.g. `/set_caption Ep {{ep}} - {{title}}` or custom text), or `/cancel`."
        )
    cap_val = parts[1].strip()
    _set_user_caption(uid, cap_val)
    await msg.reply_text(f"{Emojis.CHECK} Custom caption set to:\n`{cap_val}`")


@app.on_message(filters.command("remove_caption") & filters.private)
async def cmd_remove_caption(_, msg: Message):
    uid = msg.from_user.id
    _remove_user_caption(uid)
    await msg.reply_text(f"{Emojis.CHECK} Custom caption removed. Reset to **Default (Episode Title)**.")


def _saved_stories_view(stories: list):
    """Text + buttons of the saved stories list.
    * no raw slug in the text (Tamil / Hindi slugs are percent-encoded gibberish: %E0%AE%9A...)
    * the button carries _cb_slug(slug): a long slug is never cut any more, so every story loads."""
    from urllib.parse import unquote
    lines_out = [f"💾 **Your Saved Stories ({len(stories)})**\n"]
    btn_rows = []
    for i, s in enumerate(stories[:25], 1):
        st_slug = str(s.get("slug") or "")
        st_title = str(s.get("title") or "").strip()
        if not st_title or st_title == st_slug:
            st_title = unquote(st_slug).replace("-", " ").strip() or st_slug      # readable fallback
        st_eps = s.get("total_episodes") or 0
        st_lang = (s.get("language") or "").strip()
        lang_part = f" • `{st_lang}`" if st_lang else ""
        lines_out.append(f"{i}. **{st_title}** (`{st_eps}` eps{lang_part})")
        btn_rows.append([
            InlineKeyboardButton(f"📥 {st_title[:28]}", callback_data=f"saved_load:{_cb_slug(st_slug)}"),
            InlineKeyboardButton("🗑", callback_data=f"saved_del:{_cb_slug(st_slug)}"),
        ])
    return "\n".join(lines_out), (InlineKeyboardMarkup(btn_rows) if btn_rows else None)


@app.on_message(filters.command(["saved_stories", "saves"]) & filters.private)
async def cmd_saved_stories(_, msg: Message):
    uid = msg.from_user.id
    stories = list_user_saved_stories(uid)
    if not stories:
        return await msg.reply_text("📂 You have no saved stories yet. Tap **💾 Save Story** on any story card to save it.")

    text, markup = _saved_stories_view(stories)
    await msg.reply_text(text, reply_markup=markup)


@app.on_callback_query(filters.regex(r"^saved_load:(.+)$"))
async def cb_saved_load(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    slug = _unslug(query.matches[0].group(1).strip())
    await query.answer("Loading saved story...")
    await load_and_show_target(client, query.message, slug, reply_to_msg_id=query.message.id, uid=uid)


@app.on_callback_query(filters.regex(r"^saved_del:(.+)$"))
async def cb_saved_del(_, query: CallbackQuery):
    uid = query.from_user.id
    slug = _unslug(query.matches[0].group(1).strip())
    remove_user_saved_story(uid, slug)
    await query.answer("Removed from saved stories!", show_alert=False)
    stories = list_user_saved_stories(uid)
    if not stories:
        return await safe_edit(query.message, "📂 No saved stories remaining.")
    text, markup = _saved_stories_view(stories)
    await safe_edit(query.message, text, markup=markup)


@app.on_message(filters.command("start") & filters.private)
async def cmd_start(_, msg: Message):
    log.info(f"Received /start from {msg.from_user.id} (@{msg.from_user.username or 'unknown'})")
    _mark_start_sent(msg.chat.id)
    uid = msg.from_user.id
    u_obj = msg.from_user
    cur_lang = get_user_lang(uid).upper()
    is_prem = _is_premium_start_user(uid)
    mode = "premium" if is_prem else "normal"
    custom_tpl = (db_get_setting(f"start_text_{mode}", "") or "").strip()

    if custom_tpl:
        text = format_user_placeholders(custom_tpl, uid, u_obj, cur_lang)
    else:
        if is_owner(uid):
            role = f"{Emojis.CROWN} Owner"
        elif is_admin(uid):
            role = f"{Emojis.STAR} Admin"
        else:
            active_subs = db_get_active_subscriptions(uid)
            trial = db_get_trial(uid)
            if active_subs:
                sc_list = ", ".join(f"{s['scope'].upper()} ({s['remaining_days']}d)" for s in active_subs)
                role = f"{Emojis.DIAMOND} Premium Subscriber ({sc_list})"
            elif trial and trial["is_active"]:
                role = f"🎁 Free Trial ({trial['episodes_remaining']} eps / {trial['remaining_hours']}h left)"
            elif uid in config.AUTH_USERS:
                role = f"{Emojis.USER} Authorized User"
            else:
                role = f"{Emojis.CROSS} Free / No Active Plan"

        text = (
            f"**{Emojis.MUSIC} KuKuFM Downloader Bot**\n"
            f"Your Role: **{role}**\n"
            f"Language Filter: **{cur_lang}**\n\n"
            f"**{Emojis.SPARKLES} Commands:**\n"
            "`/dl <kukufm_url_or_slug>` or paste any KuKuFM link directly\n"
            "`/search` — Search KuKuFM stories (Go / Next / Back)\n"
            "`/lang` — Select story language (All / Tamil / Hindi / Others)\n"
            "`/fix <range>` — Force re-download episodes & replace cache\n"
            "`/trial` — Activate Free Trial or view Trial details\n"
            "`/mysub` — Check your subscription & trial status\n"
            "`/cancel` — Cancel current operation\n"
            "`/help` — Show help\n"
            "`/whoami` — Show your Telegram ID + role\n"
        )
        if is_admin(uid):
            text += (
                f"\n**{Emojis.KEY} Admin Controls:**\n"
                "`/admin` — Open Admin Dashboard\n"
            )

    # Default (not owner-written) text: configured placeholder emoji -> Premium emoji.
    # A text the owner/admin wrote is sent exactly as they wrote it (their own Premium emoji).
    if (not custom_tpl) or custom_tpl == DEFAULT_PREMIUM_START_TEXT:
        try:
            text = premium_emoji.html_with_premium(text)
        except Exception:
            pass

    await send_custom_start_reply(msg, text, mode=mode, viewer_uid=uid)


def _lang_button_label(lang_code: str, selected_lang: str) -> str:
    base = "🌐 All Languages" if lang_code == "all" else lang_code.title()
    if lang_code == selected_lang:
        return f"✅ {base}"
    return base


def build_lang_keyboard(selected_lang: str) -> InlineKeyboardMarkup:
    rows = []
    row = []
    for lang_code in SUPPORTED_LANGUAGES:
        label = _lang_button_label(lang_code, selected_lang)
        row.append(InlineKeyboardButton(label, callback_data=f"set_lang:{lang_code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def _build_lang_keyboard_payload(selected_lang: str) -> dict:
    rows = []
    row = []
    for lang_code in SUPPORTED_LANGUAGES:
        label = _lang_button_label(lang_code, selected_lang)
        row.append({
            "text": label,
            "callback_data": f"set_lang:{lang_code}",
            "style": "primary",
        })
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return {"inline_keyboard": rows}


def _send_lang_sync(chat_id: int, reply_to_message_id: Optional[int], html_text: str, selected_lang: str) -> bool:
    import requests
    url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": int(chat_id),
        "text": _bot_api_html(html_text),
        "parse_mode": "HTML",
        "reply_markup": _build_lang_keyboard_payload(selected_lang),
    }
    if reply_to_message_id:
        payload["reply_to_message_id"] = int(reply_to_message_id)
    try:
        res = requests.post(url, json=payload, timeout=15)
        data = res.json() if res.content else {}
        if res.status_code == 200 and data.get("ok"):
            return True
        log.warning(f"sendMessage lang colored buttons response: {data}")
    except Exception as e:
        log.warning(f"sendMessage lang colored buttons failed: {e}")
    return False


def _edit_lang_sync(chat_id: int, message_id: int, html_text: str, selected_lang: str) -> bool:
    import requests
    url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/editMessageText"
    payload = {
        "chat_id": int(chat_id),
        "message_id": int(message_id),
        "text": _bot_api_html(html_text),
        "parse_mode": "HTML",
        "reply_markup": _build_lang_keyboard_payload(selected_lang),
    }
    try:
        res = requests.post(url, json=payload, timeout=15)
        data = res.json() if res.content else {}
        if res.status_code == 200 and data.get("ok"):
            return True
        log.warning(f"editMessageText lang colored buttons response: {data}")
    except Exception as e:
        log.warning(f"editMessageText lang colored buttons failed: {e}")
    return False


@app.on_message(filters.command(["lang", "language"]) & filters.private)
@auth_required
async def cmd_lang(_, msg: Message):
    uid = msg.from_user.id
    parts = msg.text.split(maxsplit=1)
    if len(parts) > 1:
        chosen = parts[1].strip().lower()
        if chosen in SUPPORTED_LANGUAGES:
            USER_LANG[uid] = chosen
            return await msg.reply_text(
                f"{Emojis.CHECK} Story language set to **{chosen.upper()}**."
            )

    cur = get_user_lang(uid)
    html_text = (
        "<b>🌐 Select Story Language</b>\n\n"
        f"Current setting: <b>{cur.upper()}</b>\n"
        f"• All Languages: Shows every language version of matching series (Tamil, Hindi, Malayalam, English, Telugu, Kannada, etc.).\n"
        f"• Or pick a specific language below:"
    )
    ok = await asyncio.to_thread(_send_lang_sync, msg.chat.id, msg.id, html_text, cur)
    if not ok:
        await msg.reply_text(
            f"**{Emojis.GLOBE} Select Story Language**\n\n"
            f"Current setting: **{cur.upper()}**\n"
            f"• All Languages: Shows every language version of matching series (Tamil, Hindi, Malayalam, English, Telugu, Kannada, etc.).\n"
            f"• Or pick a specific language below:",
            reply_markup=build_lang_keyboard(cur),
        )


@app.on_callback_query(filters.regex(r"^set_lang:([a-zA-Z]+)$"))
async def cb_set_lang(_, query: CallbackQuery):
    uid = query.from_user.id
    if not is_authorized(uid):
        return await query.answer("Access denied.", show_alert=True)

    chosen = query.matches[0].group(1).lower()
    if chosen not in SUPPORTED_LANGUAGES:
        return await query.answer("Unsupported language.", show_alert=True)

    USER_LANG[uid] = chosen
    await query.answer(f"Language set to {chosen.upper()}!")
    html_text = (
        "<b>🌐 Select Story Language</b>\n\n"
        f"Current setting: <b>{chosen.upper()}</b>\n"
        f"• All Languages: Shows every language version of matching series (Tamil, Hindi, Malayalam, English, Telugu, Kannada, etc.).\n"
        f"• Or pick a specific language below:"
    )
    ok = await asyncio.to_thread(_edit_lang_sync, query.message.chat.id, query.message.id, html_text, chosen)
    if not ok:
        try:
            await query.message.edit_text(
                f"**{Emojis.GLOBE} Select Story Language**\n\n"
                f"Current setting: **{chosen.upper()}**\n"
                f"• All Languages: Shows every language version of matching series (Tamil, Hindi, Malayalam, English, Telugu, Kannada, etc.).\n"
                f"• Or pick a specific language below:",
                reply_markup=build_lang_keyboard(chosen),
            )
        except Exception:
            pass


def build_premium_text(uid: int) -> str:
    info = db_get_setting(
        "premium_info",
        "💎 **Premium Plans**\n\n"
        "• **7 Days Plan** — Unlimited Downloads\n"
        "• **30 Days Plan** — Unlimited Downloads\n"
        "• **90 Days Plan** — Unlimited Downloads\n\n"
        "Contact Owner/Admin with your User ID to activate Premium!",
    )
    sub = db_get_subscription(uid)
    if is_owner(uid):
        cur_status = f"{Emojis.CROWN} Owner (Lifetime Unlimited)"
    elif is_admin(uid):
        cur_status = f"{Emojis.STAR} Admin (Unlimited)"
    elif sub and sub["is_active"]:
        cur_status = f"{Emojis.CHECK} Active ({sub['remaining_days']} days left — Expires `{sub['expiry_date']}`)"
    else:
        cur_status = f"{Emojis.CROSS} Not Active"

    return (
        f"{info}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 **Your Telegram ID:** `{uid}`\n"
        f"📊 **Current Premium Status:** {cur_status}"
    )


def build_trial_details_text(uid: int) -> str:
    cfg = db_get_trial_config()
    trial = db_get_trial(uid)
    if not trial:
        avail = f"{Emojis.CHECK} Eligible (Not used yet)" if cfg["enabled"] else f"{Emojis.CROSS} Currently Disabled"
        return (
            f"🎁 **Free Trial Details**\n\n"
            f"📊 **Trial Status:** {avail}\n"
            f"⏳ **Trial Duration:** `{cfg['hours']} hours`\n"
            f"🎬 **Episode Limit:** `{cfg['episodes']} episodes`\n"
            f"👤 **Your Telegram ID:** `{uid}`\n\n"
            f"Tap **Activate Free Trial** below to start your trial now!"
        )

    status_label = f"Active {Emojis.CHECK}" if trial["is_active"] else f"Expired / Used {Emojis.CROSS}"
    return (
        f"🎁 **Your Free Trial Details**\n\n"
        f"📊 **Status:** {status_label}\n"
        f"🎬 **Episodes Used:** `{trial['episodes_used']} / {trial['episodes_limit']}`\n"
        f"📥 **Episodes Remaining:** `{trial['episodes_remaining']}`\n"
        f"⏳ **Time Remaining:** `{trial['remaining_hours']} hours`\n"
        f"📅 **Started On:** `{trial['started_date']}`\n"
        f"📅 **Expires On:** `{trial['expiry_date']}`\n"
        f"👤 **Your Telegram ID:** `{uid}`"
    )


def _grid_rows(buttons: list, per_row: int = 2) -> list:
    """Arrange a flat list of InlineKeyboardButton into rows of `per_row` columns."""
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]


def build_trial_markup(uid: int) -> InlineKeyboardMarkup:
    trial = db_get_trial(uid)
    cfg = db_get_trial_config()
    btns = []
    if not trial and cfg["enabled"]:
        btns.append(InlineKeyboardButton(f"🟢 Activate Free Trial ({cfg['episodes']} Eps / {cfg['hours']}h)", callback_data="trial:activate"))
    btns.append(InlineKeyboardButton("🔵 Refresh Trial Details", callback_data="trial:details"))
    btns.append(InlineKeyboardButton("🔴 Upgrade to Premium", callback_data="premium:info"))
    return InlineKeyboardMarkup(_grid_rows(btns, 2))


@app.on_message(filters.command(["trial", "trialinfo"]) & filters.private)
async def cmd_trial(_, msg: Message):
    uid = msg.from_user.id
    if not is_admin(uid) and not is_owner(uid):
        return await send_no_sub_notice(msg.chat.id, reply_to_message_id=msg.id, user_id=msg.from_user.id if msg.from_user else msg.chat.id)

    parts = (msg.text or "").split()
    if len(parts) >= 2 and parts[1].strip().isdigit():
        target_uid = int(parts[1].strip())
        minutes = 10
        if len(parts) >= 3:
            if not parts[2].strip().isdigit() or int(parts[2].strip()) <= 0:
                return await msg.reply_text(
                    f"**Usage:** `/trial` (step-by-step) or `/trial <user_id> <minutes>`\n"
                    f"**Example:** `/trial 123456789 10`"
                )
            minutes = int(parts[2].strip())
        res = db_grant_trial_minutes(target_uid, minutes=minutes, added_by=uid)
        await msg.reply_text(
            f"**{Emojis.CHECK} Temporary Trial Granted!**\n\n"
            f"👤 **User ID:** `{target_uid}`\n"
            f"⏱ **Duration:** `{res['minutes']}` minutes\n"
            f"📅 **Expires at:** `{res['expiry_date']}`"
        )
        try:
            await app.send_message(
                target_uid,
                f"**{Emojis.SPARKLES} Trial Access Activated!**\n"
                f"You have been granted temporary trial access for **{res['minutes']} minutes** (expires at `{res['expiry_date']}`).",
            )
        except Exception:
            pass
        return

    USER_STATE[uid] = {"admin_step": "trial_ask_user_id", "action": "trial"}
    await msg.reply_text(
        f"🎁 **Grant Temporary Trial (Admin)**\n\n"
        f"👉 **Step 1:** Send the **User ID** (or forward a message from the user):\n"
        f"Send `/cancel` anytime to stop."
    )


@app.on_callback_query(filters.regex(r"^premium:info$"))
async def cb_premium_info(_, query: CallbackQuery):
    uid = query.from_user.id
    has_access, _ = db_check_user_access(uid)
    if not is_admin(uid) and not is_owner(uid) and not has_access:
        await query.answer("Subscription required", show_alert=False)
        try:
            return
        except Exception:
            pass
        return
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("🟢 Free Trial Option", callback_data="trial:menu"),
        InlineKeyboardButton("🔵 Trial Details", callback_data="trial:details"),
    ]])
    await query.answer()
    await safe_edit(query.message, build_premium_text(uid), markup=markup)


@app.on_callback_query(filters.regex(r"^trial:(menu|details|activate)$"))
async def cb_trial_actions(_, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid) and not is_owner(uid):
        await query.answer("Subscription required", show_alert=False)
        try:
            return
        except Exception:
            pass
        return
    action = query.matches[0].group(1)

    if action in ("menu", "details"):
        await query.answer()
        return await safe_edit(query.message, build_trial_details_text(uid), markup=build_trial_markup(uid))

    if action == "activate":
        ok, note, trial_data = db_activate_trial(uid)
        await query.answer(note, show_alert=True)
        return await safe_edit(query.message, build_trial_details_text(uid), markup=build_trial_markup(uid))


@app.on_message(filters.command("settrial") & filters.private)
@admin_only
async def cmd_settrial(_, msg: Message):
    parts = msg.text.split()
    if len(parts) < 3 or not parts[1].isdigit() or not parts[2].isdigit():
        cfg = db_get_trial_config()
        return await msg.reply_text(
            f"**⚙️ Free Trial Settings**\n\n"
            f"• Enabled: `{cfg['enabled']}`\n"
            f"• Duration: `{cfg['hours']} hours`\n"
            f"• Episode Limit: `{cfg['episodes']} episodes`\n\n"
            f"**Usage:** `/settrial <hours> <episodes>`\n"
            f"**Example:** `/settrial 24 5`"
        )
    hours = int(parts[1])
    eps = int(parts[2])
    db_set_setting("trial_enabled", "1" if (hours > 0 and eps > 0) else "0")
    db_set_setting("trial_hours", str(max(1, hours)))
    db_set_setting("trial_episodes", str(max(1, eps)))
    await msg.reply_text(
        f"{Emojis.CHECK} **Trial Settings Updated!**\n"
        f"• Duration: `{hours} hours`\n"
        f"• Episode Limit: `{eps} episodes`"
    )


@app.on_message(filters.command("resettrial") & filters.private)
@admin_only
async def cmd_resettrial(_, msg: Message):
    parts = msg.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        return await msg.reply_text("Usage: `/resettrial <user_id>`")
    target_uid = int(parts[1])
    ok = db_reset_trial(target_uid)
    if ok:
        await msg.reply_text(f"{Emojis.CHECK} Free trial reset for `{target_uid}`.")
    else:
        await msg.reply_text(f"{Emojis.CROSS} No trial record found for `{target_uid}`.")


@app.on_message(filters.command("setpremium") & filters.private)
@admin_only
async def cmd_setpremium(_, msg: Message):
    parts = msg.text.split(maxsplit=1)
    if len(parts) < 2:
        return await msg.reply_text("Usage: `/setpremium <your premium plan details text>`")
    db_set_setting("premium_info", parts[1].strip())
    await msg.reply_text(f"{Emojis.CHECK} Premium section text updated!")


@app.on_message(filters.command("mysub") & filters.private)
async def cmd_mysub(_, msg: Message):
    uid = msg.from_user.id
    mention = _format_user_mention(msg.from_user)
    if is_owner(uid):
        plan_str = "Owner (Lifetime Unlimited)"
        start_date_str = "Lifetime"
        expiry_str = "Never"
        days_str = "Unlimited"
    elif is_admin(uid):
        plan_str = "Admin (Unlimited)"
        start_date_str = "Active"
        expiry_str = "Never"
        days_str = "Unlimited"
    else:
        active_subs = db_get_active_subscriptions(uid)
        if active_subs:
            first_sub = active_subs[0]
            scopes = ", ".join(
                "ALL" if s["scope"] == "all" else s["scope"].upper()
                for s in active_subs
            )
            plan_str = f"Premium ({scopes})"
            _raw_sd = first_sub.get("start_date") or first_sub.get("created_at")
            if isinstance(_raw_sd, (int, float)) and _raw_sd > 0:
                from datetime import datetime as _dt_sd
                start_date_str = _dt_sd.fromtimestamp(_raw_sd).strftime("%Y-%m-%d %H:%M:%S")
            elif _raw_sd:
                start_date_str = str(_raw_sd)
            else:
                start_date_str = "Active"
            expiry_str = str(first_sub.get("expiry_date") or "N/A")
            days_str = str(first_sub.get("remaining_days", "N/A"))
        else:
            trial = db_get_trial(uid)
            if trial:
                plan_str = "Free Trial"
                _raw_tsd = trial.get("started_at")
                if isinstance(_raw_tsd, (int, float)) and _raw_tsd > 0:
                    from datetime import datetime as _dt_tsd
                    start_date_str = _dt_tsd.fromtimestamp(_raw_tsd).strftime("%Y-%m-%d %H:%M:%S")
                elif _raw_tsd:
                    start_date_str = str(_raw_tsd)
                else:
                    start_date_str = "Active"
                expiry_str = str(trial.get("expiry_date") or trial.get("expires_at") or "N/A")
                days_str = str(trial.get("remaining_days", "0"))
            else:
                plan_str = "No Active Plan"
                start_date_str = "—"
                expiry_str = "—"
                days_str = "0"

    text = (
        "💎 𝚈𝙾𝚄𝚁 𝚂𝚄𝙱𝚂𝙲𝚁𝙸𝙿𝚃𝙸𝙾𝙽\n\n"
        f"👤 𝙼𝙴𝙼𝙱𝙴𝚁: {mention}\n\n"
        "╭━━━『 ✨ 𝙿𝙻𝙰𝙽 𝙳𝙴𝚃𝙰𝙸𝙻𝚂 』━━━╮\n\n"
        f"💠 𝙿𝙻𝙰𝙽: {plan_str}\n"
        f"📅 𝚂𝚃𝙰𝚁𝚃 𝙳𝙰𝚃𝙴: {start_date_str}\n"
        f"⏳ 𝙴𝚇𝙿𝙸𝚁𝚈: {expiry_str}\n"
        f"🗓 𝙳𝙰𝚈𝚂 𝚁𝙴𝙼𝙰𝙸𝙽𝙸𝙽𝙶: {days_str}\n\n"
        "╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        "✨ 𝙴𝙽𝙹𝙾𝚈 𝚈𝙾𝚄𝚁 𝙿𝚁𝙴𝙼𝙸𝚄𝙼 𝙰𝙲𝙲𝙴𝚂𝚂!\n\n"
        "⚡ 𝙷𝙰𝙿𝙿𝚈 𝙻𝙸𝚂𝚃𝙴𝙽𝙸𝙽𝙶! 🎧"
    )
    await msg.reply_text(text)


@app.on_message(filters.command("help") & filters.private)
@auth_required
async def cmd_help(_, msg: Message):
    mention = _format_user_mention(msg.from_user)
    text = (
        f"👋 𝙷𝙴𝚈 {mention}!\n\n"
        "📚 𝙷𝙾𝚆 𝚃𝙾 𝚄𝚂𝙴\n\n"
        "╭━━━『 🎬 𝙳𝙾𝚆𝙽𝙻𝙾𝙰𝙳 𝙶𝚄𝙸𝙳𝙴 』━━━╮\n\n"
        "1️⃣ 𝚂𝙴𝙽𝙳 𝙰 𝙺𝚄𝙺𝚄𝙵𝙼 𝙻𝙸𝙽𝙺 𝙳𝙸𝚁𝙴𝙲𝚃𝙻𝚈, 𝙾𝚁 𝚄𝚂𝙴 /dl 𝙾𝚁 /search\n\n"
        "2️⃣ 𝚂𝙴𝙰𝚁𝙲𝙷 𝚁𝙴𝚂𝚄𝙻𝚃𝚂 𝚂𝙷𝙾𝚆 𝙰𝙻𝙻 𝙻𝙰𝙽𝙶𝚄𝙰𝙶𝙴 𝚅𝙴𝚁𝚂𝙸𝙾𝙽𝚂 𝚆𝙸𝚃𝙷 [𝙻𝙰𝙽𝙶𝚄𝙰𝙶𝙴] 𝚃𝙰𝙶𝚂.\n\n"
        "3️⃣ 𝚄𝚂𝙴 /lang 𝚃𝙾 𝚂𝚆𝙸𝚃𝙲𝙷 𝙱𝙴𝚃𝚆𝙴𝙴𝙽 𝙰𝙻𝙻 𝙻𝙰𝙽𝙶𝚄𝙰𝙶𝙴𝚂 𝙾𝚁 𝙰 𝚂𝙸𝙽𝙶𝙻𝙴 𝙻𝙰𝙽𝙶𝚄𝙰𝙶𝙴.\n\n"
        "4️⃣ 𝚁𝙴𝙿𝙻𝚈 𝚆𝙸𝚃𝙷 𝚈𝙾𝚄𝚁 𝙴𝙿𝙸𝚂𝙾𝙳𝙴 𝚁𝙰𝙽𝙶𝙴:\n\n"
        "• \"1-10\" → 𝙴𝙿𝙸𝚂𝙾𝙳𝙴𝚂 1 𝚃𝙾 10\n"
        "• \"5\" → 𝙴𝙿𝙸𝚂𝙾𝙳𝙴 5 𝙾𝙽𝙻𝚈\n"
        "• \"1,3,7\" → 𝚂𝙿𝙴𝙲𝙸𝙵𝙸𝙲 𝙴𝙿𝙸𝚂𝙾𝙳𝙴𝚂\n"
        "• \"all\" → 𝙰𝙻𝙻 𝙴𝙿𝙸𝚂𝙾𝙳𝙴𝚂\n\n"
        "╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        "🎵 𝙾𝚄𝚃𝙿𝚄𝚃 𝙵𝙾𝚁𝙼𝙰𝚃\n"
        "📁 𝙰𝚄𝙳𝙸𝙾: \".m4a\"\n\n"
        "⚡ 𝚂𝙴𝙰𝚁𝙲𝙷 • 𝚂𝙴𝙻𝙴𝙲𝚃 • 𝙳𝙾𝚆𝙽𝙻𝙾𝙰𝙳\n\n"
        "💫 𝙷𝙰𝙿𝙿𝚈 𝙻𝙸𝚂𝚃𝙴𝙽𝙸𝙽𝙶! 🎧"
    )
    await msg.reply_text(text)


@app.on_message(filters.command("whoami") & filters.private)
async def cmd_whoami(_, msg: Message):
    user = msg.from_user
    uid = user.id
    full_name = " ".join(p for p in [getattr(user, "first_name", None), getattr(user, "last_name", None)] if p) or "Unknown"
    username_str = f"@{user.username}" if getattr(user, "username", None) else "None"

    if is_owner(uid):
        access_str = "Owner"
        plan_name_str = "Lifetime Owner"
        start_date_str = "Lifetime"
        expiry_str = "Never"
        days_str = "Unlimited"
        status_str = "Active (Owner)"
    elif is_admin(uid):
        access_str = "Admin"
        plan_name_str = "Unlimited Admin"
        start_date_str = "Active"
        expiry_str = "Never"
        days_str = "Unlimited"
        status_str = "Active (Admin)"
    else:
        sub = db_get_subscription(uid)
        if sub and sub.get("is_active"):
            access_str = "Premium"
            sc = sub.get("scope", "all")
            plan_name_str = f"Premium ({'ALL' if sc == 'all' else str(sc).upper()})"
            _raw_wsd = sub.get("start_date") or sub.get("created_at")
            if isinstance(_raw_wsd, (int, float)) and _raw_wsd > 0:
                from datetime import datetime as _dt_wsd
                start_date_str = _dt_wsd.fromtimestamp(_raw_wsd).strftime("%Y-%m-%d %H:%M:%S")
            elif _raw_wsd:
                start_date_str = str(_raw_wsd)
            else:
                start_date_str = "Active"
            expiry_str = str(sub.get("expiry_date") or "N/A")
            days_str = str(sub.get("remaining_days", "N/A"))
            status_str = "Active"
        else:
            trial = db_get_trial(uid)
            if trial:
                access_str = "Trial"
                plan_name_str = "Free Trial"
                _raw_tsd = trial.get("started_at")
                if isinstance(_raw_tsd, (int, float)) and _raw_tsd > 0:
                    from datetime import datetime as _dt_tsd
                    start_date_str = _dt_tsd.fromtimestamp(_raw_tsd).strftime("%Y-%m-%d %H:%M:%S")
                elif _raw_tsd:
                    start_date_str = str(_raw_tsd)
                else:
                    start_date_str = "Active"
                expiry_str = str(trial.get("expiry_date") or trial.get("expires_at") or "N/A")
                days_str = str(trial.get("remaining_days", "0"))
                status_str = "Trial Active"
            elif uid in config.AUTH_USERS:
                access_str = "Authorized"
                plan_name_str = "Standard Access"
                start_date_str = "Active"
                expiry_str = "Never"
                days_str = "Unlimited"
                status_str = "Authorized"
            else:
                access_str = "Free User"
                plan_name_str = "Free Plan (no premium)"
                start_date_str = "—"
                expiry_str = "—"
                days_str = "0"
                status_str = "Free - no active premium plan"

    text = (
        "👤 𝚄𝚂𝙴𝚁 𝙸𝙽𝙵𝙾𝚁𝙼𝙰𝚃𝙸𝙾𝙽\n\n"
        "╭━━━『 🪪 𝙰𝙲𝙲𝙾𝚄𝙽𝚃 𝙳𝙴𝚃𝙰𝙸𝙻𝚂 』━━━╮\n\n"
        f"👤 𝙽𝙰𝙼𝙴: {full_name}\n"
        f"🆔 𝚄𝚂𝙴𝚁 𝙸𝙳: \"{uid}\"\n"
        f"🔗 𝚄𝚂𝙴𝚁𝙽𝙰𝙼𝙴: {username_str}\n\n"
        "╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        "╭━━━『 💎 𝙿𝚁𝙴𝙼𝙸𝚄𝙼 𝙳𝙴𝚃𝙰𝙸𝙻𝚂 』━━━╮\n\n"
        f"📌 𝙰𝙲𝙲𝙴𝚂𝚂: {access_str}\n"
        f"💠 𝙿𝙻𝙰𝙽: {plan_name_str}\n"
        f"📅 𝚂𝚃𝙰𝚁𝚃 𝙳𝙰𝚃𝙴: {start_date_str}\n"
        f"⏳ 𝙴𝚇𝙿𝙸𝚁𝚈 𝙳𝙰𝚃𝙴: {expiry_str}\n"
        f"🗓 𝙳𝙰𝚈𝚂 𝚁𝙴𝙼𝙰𝙸𝙽𝙸𝙽𝙶: {days_str}\n\n"
        "╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        f"⚡ 𝙰𝙲𝙲𝙾𝚄𝙽𝚃 𝚂𝚃𝙰𝚃𝚄𝚂: {status_str}"
    )
    await msg.reply_text(text)


def _request_stop(uid: int, pause: bool = False) -> bool:
    """Cancel (or Pause) the running download(s) of this user RIGHT NOW: the flags stop the loop / the
    upload, the events kill ffmpeg inside the download thread. True when something was running."""
    running = uid in ACTIVE_DOWNLOAD_RUNNING
    if pause and running:
        ACTIVE_DOWNLOAD_PAUSE.add(uid)
    ACTIVE_DOWNLOAD_CANCEL.add(uid)
    for ev in list(ACTIVE_DOWNLOAD_EVENTS.get(uid, ())):
        try:
            ev.set()
        except Exception:
            pass
    return running


@app.on_message(filters.command("cancel") & filters.private)
async def cmd_cancel(_, msg: Message):
    uid = msg.from_user.id
    had_state = USER_STATE.pop(uid, None) is not None
    SEARCH_RESULTS_CACHE.pop(uid, None)
    _forget_last_show(uid)
    was_downloading = _request_stop(uid)
    if was_downloading:
        await msg.reply_text(f"{Emojis.CROSS} Cancelling current download... Stopping episodes now.")
    elif had_state:
        await msg.reply_text(f"{Emojis.CROSS} Current operation cancelled.")
    else:
        await msg.reply_text(f"{Emojis.CROSS} Nothing active to cancel.")


def _get_show_meta_toggle_db(uid: int, field: str, default_val: bool) -> bool:
    raw = (db_get_setting(f"meta_toggle:{int(uid)}:{field}", "") or "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    return bool(default_val)


def _set_show_meta_toggle_db(uid: int, field: str, val: bool) -> None:
    db_set_setting(f"meta_toggle:{int(uid)}:{field}", "1" if val else "0")


def _get_show_meta_flags(uid: int, state: Optional[dict] = None) -> dict:
    st = state if isinstance(state, dict) else (USER_STATE.get(uid) or {})
    cov_default = bool(_get_user_thumb(uid))
    art_default = bool(_get_user_artist(uid))
    cov_on = _get_show_meta_toggle_db(uid, "cover", cov_default)
    art_on = _get_show_meta_toggle_db(uid, "artist", art_default)
    if isinstance(st, dict):
        st["meta_cover_on"] = cov_on
        st["meta_artist_on"] = art_on
    return {
        "cover_on": cov_on,
        "artist_on": art_on,
        "caption_on": False,
    }


def _resolve_active_cover_url(uid: int, kuku: KuKuFM, state: Optional[dict] = None) -> Optional[str]:
    # Story card profile should ALWAYS show the story's own cover image,
    # while custom /set_thumb is applied to downloaded audio/video thumbnails.
    return kuku.get_cover_url()


def _is_story_saved_db(uid: int, slug: str) -> bool:
    if not uid or not slug:
        return False
    try:
        saved_list = list_user_saved_stories(uid)
        return any((item.get("slug") or "") == slug for item in saved_list)
    except Exception:
        return False


def _build_show_card_colored_rows(slug: str, mode: str, uid: int = 0, state: Optional[dict] = None) -> list:
    saved_now = _is_story_saved_db(uid, slug)      # check with the real slug ...
    slug = _cb_slug(slug)          # ... callback_data max 64 bytes (long slug -> short token)
    flags = _get_show_meta_flags(uid, state)
    is_audio = (mode != "video")
    is_video = (mode == "video")

    audio_text = "✅ Audio Mode" if is_audio else "🎵 Audio Mode"
    audio_style = "success" if is_audio else "primary"

    video_text = "✅ Video Mode" if is_video else "🎬 Video Mode"
    video_style = "success" if is_video else "primary"

    cov_text = "✅ Cover" if flags["cover_on"] else "🖼 Cover"
    cov_style = "success" if flags["cover_on"] else "primary"

    art_text = "✅ Artist" if flags["artist_on"] else "🎤 Artist"
    art_style = "success" if flags["artist_on"] else "primary"

    save_text = "✅ Save Story" if saved_now else "💾 Save this Story"
    save_style = "success" if saved_now else "primary"
    _st = state if isinstance(state, dict) else (USER_STATE.get(uid) or {})
    resume_key = _st.get("resume_key") if isinstance(_st, dict) else None
    if resume_key:        # story opened from /resume: "Save" is replaced by "Remove from the resume list"
        save_row = [{"text": "🗑 Remove from Resume List", "callback_data": f"rsm_rm:{resume_key}", "style": "danger"}]
    else:
        save_row = [{"text": save_text, "callback_data": f"show_act:save:{slug}", "style": save_style}]

    return [
        [
            {"text": "📥 All Episodes", "callback_data": f"show_act:all:{slug}", "style": "primary"},
            {"text": "🔢 Select Episodes", "callback_data": f"show_act:select:{slug}", "style": "primary"},
        ],
        [
            {"text": audio_text, "callback_data": f"toggle_mode:{slug}:audio", "style": audio_style},
            {"text": video_text, "callback_data": f"toggle_mode:{slug}:video", "style": video_style},
        ],
        [
            {"text": cov_text, "callback_data": f"show_tmeta:cover:{slug}", "style": cov_style},
            {"text": art_text, "callback_data": f"show_tmeta:artist:{slug}", "style": art_style},
        ],
        save_row,
        [
            {"text": "👈 Back", "callback_data": f"show_act:cancel:{slug}", "style": "danger"},
        ],
    ]


def get_mode_keyboard(slug: str, mode: str, uid: int = 0, state: Optional[dict] = None) -> InlineKeyboardMarkup:
    rows = _build_show_card_colored_rows(slug, mode, uid=uid, state=state)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(b["text"], callback_data=b["callback_data"]) for b in row]
        for row in rows
    ])


def _build_download_cancel_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⏸ Pause", callback_data="dl_pause_active"),
         InlineKeyboardButton("❌ Cancel", callback_data="dl_cancel_active")]
    ])


def _send_or_edit_download_progress_sync(
    chat_id: int,
    text: str,
    reply_to_message_id: Optional[int] = None,
    edit_message_id: Optional[int] = None,
) -> Optional[int]:
    import requests
    cancel_rows = [
        [{"text": "⏸ Pause", "callback_data": "dl_pause_active", "style": "primary"}, {"text": "❌ Cancel", "callback_data": "dl_cancel_active", "style": "danger"}]
    ]
    if edit_message_id:
        url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/editMessageText"
        payload = {
            "chat_id": int(chat_id),
            "message_id": int(edit_message_id),
            "text": text,
            "reply_markup": {"inline_keyboard": cancel_rows},
        }
        try:
            r = requests.post(url, json=payload, timeout=12)
            if r.status_code == 200 and r.json().get("ok"):
                return int(edit_message_id)
        except Exception:
            pass
        return None
    url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": int(chat_id),
        "text": text,
        "reply_markup": {"inline_keyboard": cancel_rows},
    }
    if reply_to_message_id:
        payload["reply_to_message_id"] = int(reply_to_message_id)
    try:
        r = requests.post(url, json=payload, timeout=12)
        data = r.json() if r.content else {}
        if r.status_code == 200 and data.get("ok"):
            mid = ((data.get("result") or {}).get("message_id"))
            return int(mid) if mid else None
    except Exception:
        pass
    return None


def _html_esc(value: Any) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _show_card_table_rows(kuku: KuKuFM, mode: str) -> list:
    """(label, value) pairs of the story card. Author = the name that used to be on line 2."""
    author = (kuku.get_author() or "").strip() or "Unknown"
    rows = [("👤 Author", author)]
    lang_str = (kuku.get_language() or "").strip()
    if lang_str:
        rows.append(("🗣 Language", lang_str))
    genres_str = kuku.get_genres() if hasattr(kuku, "get_genres") else ""
    rows.append(("🎭 Genres", str(genres_str or "General")))
    rows.append(("🎬 Episodes", str(kuku.get_total_episodes())))
    plays_txt = kuku.get_plays_text() if hasattr(kuku, "get_plays_text") else ""
    rows.append(("▶️ Plays", plays_txt or "N/A"))
    rating_txt = kuku.get_rating_text() if hasattr(kuku, "get_rating_text") else ""
    rows.append(("⭐ Rating", rating_txt or "N/A"))
    status_txt = kuku.get_status_text() if hasattr(kuku, "get_status_text") else ""
    rows.append(("ℹ️ Status", status_txt or "N/A"))
    rows.append(("✨ Mode", mode.upper()))
    return rows


_CARD_HINT_HTML = (
    "Tap <b>All Episodes</b>, <b>Select Episodes</b>, or reply with range: "
    "<code>1-10</code>, <code>5</code>, <code>1,3,7</code>, or <code>all</code>"
)


def _card_title(kuku: KuKuFM) -> str:
    """'English title | local-language title' (falls back to the normal title)."""
    try:
        return kuku.get_display_title() or kuku.get_title()
    except Exception:
        return kuku.get_title()


def format_show_card_rich(kuku: KuKuFM, mode: str) -> str:
    """Story card as Rich HTML for sendRichMessage: title + NATIVE Telegram table + hint.
    (The cover image block is added by rich_card from the cover URL.)"""
    title_html = f"{Emojis.HTML_BOOK} <b>{rich_card.esc(_card_title(kuku))}</b>"
    return rich_card.build_card_html(title_html, _show_card_table_rows(kuku, mode), _CARD_HINT_HTML)


def format_show_card_html(kuku: KuKuFM, mode: str, uid: int = 0, state: Optional[dict] = None) -> str:
    """Plain classic-HTML card (label: value lines, NO ascii table). Only used when a native
    Rich Message can not be used: old cards that are still on screen, or Bot API < 10.1."""
    lines = [f"{Emojis.HTML_BOOK} <b>{_html_esc(str(_card_title(kuku))[:160])}</b>", ""]
    for label, value in _show_card_table_rows(kuku, mode):
        lines.append(f"{label}: <b>{_html_esc(str(value)[:70])}</b>")
    lines.append("")
    lines.append(f"<blockquote>{_CARD_HINT_HTML}</blockquote>")
    return "\n".join(lines)


async def _load_kuku_full(slug: str, lang: str) -> KuKuFM:
    """KuKuFM(...) + forced load of the author / cover / genres when the first API call left holes."""
    kuku = await asyncio.to_thread(KuKuFM, slug, kuku_session, None, lang)
    try:
        await asyncio.to_thread(kuku.ensure_metadata)
    except Exception as e:  # never block a card because of optional metadata
        log.debug(f"ensure_metadata skipped for {slug}: {e}")
    try:                    # plays / rating / English title + genres / local title
        await asyncio.to_thread(kuku.ensure_extra_meta)
    except Exception as e:
        log.debug(f"ensure_extra_meta skipped for {slug}: {e}")
    return kuku


def _edit_card_sync(chat_id: int, message_id: int, is_photo: bool, rich_html: Optional[str],
                    plain_html: Optional[str], cover_url: Optional[str], rows: list) -> bool:
    """Edit a story card IN PLACE through the Bot API (coloured buttons).
    rich_html=None  -> only the buttons change (Cover / Artist / Save toggles).
    otherwise       -> the card text is rewritten: native Rich Message first (cards sent by
                       sendRichMessage), classic caption / text edit for older cards."""
    import requests
    base = f"https://api.telegram.org/bot{config.BOT_TOKEN}/"
    plain_rows = [[{k: v for k, v in b.items() if k != "style"} for b in row] for row in rows]

    def _classic(method: str, payload: dict) -> bool:
        payload = dict(payload, chat_id=int(chat_id), message_id=int(message_id))
        for attempt_rows in (rows, plain_rows):
            payload["reply_markup"] = {"inline_keyboard": attempt_rows}
            try:
                res = requests.post(base + method, json=payload, timeout=10)
                data = res.json() if res.content else {}
                if data.get("ok") or "not modified" in str(data.get("description", "")).lower():
                    return True
                log.info(f"{method} failed: {data.get('description')}")
            except Exception as e:
                log.warning(f"{method} error: {e}")
        return False

    if rich_html is None:
        return _classic("editMessageReplyMarkup", {})

    order = ["caption", "rich", "text"] if is_photo else ["rich", "text", "caption"]
    last_rich_error = None
    for step in order:
        if step == "rich":
            try:
                rich_card.edit_rich_message(config.BOT_TOKEN, chat_id, message_id, rich_html, rows, cover_url)
                return True
            except rich_card.RichMessageError as e:
                last_rich_error = e
                log.info(f"Rich edit not possible: {e}")
        elif step == "caption":
            if _classic("editMessageCaption", {"caption": _bot_api_html(plain_html), "parse_mode": "HTML"}):
                return True
        else:
            if _classic("editMessageText", {"text": _bot_api_html(plain_html), "parse_mode": "HTML"}):
                return True
    if last_rich_error:
        log.warning(f"Card edit failed (rich: {last_rich_error})")
    return False


async def _edit_card_inplace(query: CallbackQuery, slug: str, mode: str, uid: int, st: dict, with_text: bool) -> None:
    """Refresh the card the user just tapped on - same message, no delete / resend."""
    kuku: KuKuFM = st["kuku"]
    rows = _build_show_card_colored_rows(slug, mode, uid=uid, state=st)
    rich_html = plain_html = cover_url = None
    if with_text:
        rich_html = format_show_card_rich(kuku, mode)
        plain_html = format_show_card_html(kuku, mode, uid=uid, state=st)
        cover_url = _resolve_active_cover_url(uid, kuku, state=st)
    is_photo = bool(getattr(query.message, "photo", None))
    ok = await asyncio.to_thread(
        _edit_card_sync, query.message.chat.id, query.message.id, is_photo, rich_html, plain_html, cover_url, rows
    )
    if ok:
        return
    try:                                         # last resort: Pyrogram client (no colours / no table)
        markup = get_mode_keyboard(slug, mode, uid=uid, state=st)
        if plain_html is None:
            await query.message.edit_reply_markup(markup)
        elif is_photo:
            await query.message.edit_caption(plain_html, reply_markup=markup)
        else:
            await query.message.edit_text(plain_html, reply_markup=markup)
    except Exception as e:
        log.warning(f"Card edit fallback failed: {e}")


@app.on_callback_query(filters.regex(r"^toggle_mode:([a-zA-Z0-9_\-]+):(audio|video)$"))
async def cb_toggle_mode(_, query: CallbackQuery):
    match = re.match(r"^toggle_mode:([a-zA-Z0-9_\-]+):(audio|video)$", query.data)
    if not match:
        return await query.answer()

    uid = query.from_user.id
    slug = _unslug(match.group(1))
    mode = match.group(2)

    state = USER_STATE.get(uid)
    if not state or "kuku" not in state or state["kuku"].slug != slug:
        try:
            kuku = await _load_kuku_full(slug, get_user_lang(uid))
            state = {"kuku": kuku, "mode": mode}
            USER_STATE[uid] = state
        except Exception as e:
            return await query.answer(f"Failed to load show: {str(e) or type(e).__name__}", show_alert=True)
    else:
        state["mode"] = mode

    await query.answer(f"Switched to {mode.upper()} mode!")
    _remember_last_show(uid, slug, mode)
    await _edit_card_inplace(query, slug, mode, uid, state, with_text=True)


@app.on_callback_query(filters.regex(r"^show_tmeta:(cover|artist|caption):([a-zA-Z0-9_\-]+)$"))
async def cb_show_toggle_meta(client: Client, query: CallbackQuery):
    """Cover / Artist button: ONE tap = ON (green + ✅), next tap = OFF (blue) - on the SAME message."""
    uid = query.from_user.id
    m = query.matches[0]
    field = m.group(1)
    slug = _unslug(m.group(2))
    if field == "caption":
        return await query.answer("Caption is managed in /metadata.", show_alert=False)

    st = USER_STATE.get(uid)
    if not isinstance(st, dict):
        st = {}
    if "kuku" not in st or st["kuku"].slug != slug:
        try:
            st["kuku"] = await _load_kuku_full(slug, get_user_lang(uid))
            st.setdefault("mode", "audio")
            USER_STATE[uid] = st
        except Exception as e:
            return await query.answer(f"Show load failed: {e}", show_alert=True)

    flags = _get_show_meta_flags(uid, st)                  # what the button currently shows
    cur_on = flags["cover_on"] if field == "cover" else flags["artist_on"]
    if not cur_on:
        has_meta = bool(_get_user_thumb(uid)) if field == "cover" else bool(_get_user_artist(uid))
        if not has_meta:
            _set_show_meta_toggle_db(uid, field, False)
            st[f"meta_{field}_on"] = False
            USER_STATE[uid] = st
            not_set_msg = "You are not set the metadata. Use /metadata and set the metadata"
            await query.answer(not_set_msg, show_alert=True)
            try:
                await query.message.reply_text(not_set_msg)
            except Exception:
                pass
            return
        new_val = True
    else:
        new_val = False

    _set_show_meta_toggle_db(uid, field, new_val)
    st[f"meta_{field}_on"] = new_val
    USER_STATE[uid] = st

    await query.answer(f"{field.title()}: {'ON ✅' if new_val else 'OFF'}", show_alert=False)
    await _edit_card_inplace(query, slug, st.get("mode", "audio"), uid, st, with_text=False)


@app.on_callback_query(filters.regex(r"^show_act:(all|select|save|cancel):([a-zA-Z0-9_\-]+)$"))
async def cb_show_action(client: Client, query: CallbackQuery):
    uid = query.from_user.id
    m = query.matches[0]
    act = m.group(1)
    slug = _unslug(m.group(2))

    if act == "cancel":
        USER_STATE.pop(uid, None)
        SEARCH_RESULTS_CACHE.pop(uid, None)
        _request_stop(uid)
        await query.answer("Cancelled!", show_alert=False)
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    _has_sub_or_trial = bool(db_get_active_subscriptions(uid))
    if not _has_sub_or_trial:
        _tr = db_get_trial(uid)
        _has_sub_or_trial = bool(_tr and _tr.get("is_active"))
    if not (_has_full_bot_access(uid) or _has_sub_or_trial):
        await query.answer("Subscription required.", show_alert=True)
        await send_no_sub_notice(query.message.chat.id, user_id=uid)
        return

    st = USER_STATE.get(uid) or {}
    if "kuku" not in st or st["kuku"].slug != slug:
        try:
            kuku = await _load_kuku_full(slug, get_user_lang(uid))
            st = {"kuku": kuku, "mode": "audio"}
            USER_STATE[uid] = st
        except Exception as e:
            return await query.answer(f"Show load failed: {e}", show_alert=True)

    kuku: KuKuFM = st["kuku"]
    total = kuku.get_total_episodes()

    if act == "save":
        # Save Story is a toggle too: tap = saved (✅ green), tap again = removed (blue) - same message.
        if _is_story_saved_db(uid, kuku.slug):
            remove_user_saved_story(uid, kuku.slug)
            await query.answer("🗑 Removed from saved stories", show_alert=False)
        else:
            save_user_story(
                user_id=uid,
                slug=kuku.slug,
                title=kuku.get_title() or kuku.slug,
                author=kuku.get_author() or "",
                language=kuku.get_language() or "",
                total_episodes=total,
                cover_url=kuku.get_cover_url() or "",
                mode=st.get("mode", "audio"),
            )
            await query.answer("💾 Story saved!", show_alert=False)
        return await _edit_card_inplace(query, kuku.slug, st.get("mode", "audio"), uid, st, with_text=False)

    if act == "select":
        st["awaiting_ep_range"] = True
        USER_STATE[uid] = st
        await query.answer()
        return await query.message.reply_text(
            f"🔢 **Select Episodes ({kuku.get_title()})**\n"
            f"Total Episodes: **{total}**\n\n"
            f"Send episode range now: `1-10`, `5`, `1,3,7`, or `all` (or `/cancel`)."
        )

    if act == "all":
        await query.answer(f"Downloading all {total} episodes...")
        indices = list(range(1, total + 1))
        mode = st.get("mode", "audio")

        class _UserMsgProxy:
            def __init__(self, base_msg, real_user):
                self._base_msg = base_msg
                self.from_user = real_user
                self.text = "all"

            def __getattr__(self, name):
                return getattr(self._base_msg, name)

        proxy_msg = _UserMsgProxy(query.message, query.from_user)
        await run_download_wizard(proxy_msg, kuku, indices, mode=mode, force_fresh=False)


@app.on_callback_query(filters.regex(r"^dl_cancel_active$"))
async def cb_dl_cancel_active(_, query: CallbackQuery):
    uid = query.from_user.id
    _request_stop(uid)
    USER_STATE.pop(uid, None)
    await query.answer("❌ Download cancelled! Stopping now...", show_alert=False)


class _CbMsgProxy:
    """A button-tap 'message': the chat of the tapped message, but the real user as sender."""

    def __init__(self, base_msg, real_user, text: str = ""):
        self._base_msg = base_msg
        self.from_user = real_user
        self.text = text

    def __getattr__(self, name):
        return getattr(self._base_msg, name)


def _resume_list_view(uid: int):
    recs = pause_store.list_paused(uid)
    if not recs:
        return None, None
    text = (
        f"⏸ **Your Paused Stories ({len(recs)})**\n\n"
        "Tap a story to continue downloading from where you stopped."
    )
    rows = []
    for r in recs:
        label = f"📚 {str(r.get('title') or r.get('slug'))[:34]} • {r.get('left', '?')} left"
        rows.append([premium_emoji.btn(label, callback_data=f"rsm:{r['key']}", style="primary")])
    return text, InlineKeyboardMarkup(rows)


@app.on_message(filters.command("resume") & filters.private)
async def cmd_resume(_, msg: Message):
    text, markup = _resume_list_view(msg.from_user.id)
    if not text:
        return await msg.reply_text(
            "📭 **No paused stories yet.**\n\n"
            "While a story is downloading, tap **⏸ Pause** - it is saved here and you can continue it later."
        )
    await msg.reply_text(text, reply_markup=markup)


@app.on_callback_query(filters.regex(r"^rsm:([0-9a-f]{10})$"))
async def cb_resume_pick(_, query: CallbackQuery):
    uid = query.from_user.id
    key = query.matches[0].group(1)
    rec = pause_store.get_paused(uid, key)
    if not rec:
        return await query.answer("This story is no longer in your resume list.", show_alert=True)
    if uid in ACTIVE_DOWNLOAD_RUNNING:
        return await query.answer("A download is already running - pause or cancel it first.", show_alert=True)
    _has_sub_or_trial = bool(db_get_active_subscriptions(uid))
    if not _has_sub_or_trial:
        _tr = db_get_trial(uid)
        _has_sub_or_trial = bool(_tr and _tr.get("is_active"))
    if not (_has_full_bot_access(uid) or _has_sub_or_trial):
        await query.answer("Subscription required.", show_alert=True)
        return await send_no_sub_notice(query.message.chat.id, user_id=uid)

    await query.answer("▶️ Resuming...", show_alert=False)
    try:
        kuku = await _load_kuku_full(rec["slug"], rec.get("lang") or get_user_lang(uid))
    except Exception as e:
        return await query.message.reply_text(f"{Emojis.CROSS} Could not open the story: `{e}`")
    mode = rec.get("mode") or "audio"
    total = kuku.get_total_episodes()
    indices = [i for i in pause_store.from_spec(rec.get("remaining", "")) if (not total or i <= total)]
    if not indices:
        pause_store.remove_paused(uid, key)
        return await query.message.reply_text(f"{Emojis.CHECK} Nothing is left to download for this story.")

    USER_STATE[uid] = {"kuku": kuku, "mode": mode, "resume_key": key}
    try:                                   # the normal story card: Audio / Video / Cover / Artist / Pause / Cancel...
        await send_show_card(app, query.message.chat.id, kuku, mode, uid=uid)
    except Exception as e:
        log.warning(f"resume: card could not be sent: {e}")
    await run_download_wizard(_CbMsgProxy(query.message, query.from_user, "resume"), kuku, indices,
                              mode=mode, resume_run=True)


@app.on_callback_query(filters.regex(r"^rsm_rm:([0-9a-f]{10})$"))
async def cb_resume_remove(_, query: CallbackQuery):
    uid = query.from_user.id
    key = query.matches[0].group(1)
    removed = pause_store.remove_paused(uid, key)
    st = USER_STATE.get(uid) or {}
    if st.get("resume_key") == key:
        st.pop("resume_key", None)
        USER_STATE[uid] = st
    await query.answer("🗑 Removed from your resume list" if removed else "Already removed.", show_alert=False)
    if st.get("kuku"):                      # same card: the Remove button turns back into Save this Story
        await _edit_card_inplace(query, st["kuku"].slug, st.get("mode", "audio"), uid, st, with_text=False)


@app.on_callback_query(filters.regex(r"^dl_pause_active$"))
async def cb_dl_pause_active(_, query: CallbackQuery):
    uid = query.from_user.id
    if uid not in ACTIVE_DOWNLOAD_RUNNING:
        return await query.answer("⏸ Nothing is downloading right now, so there is nothing to pause.", show_alert=True)
    _request_stop(uid, pause=True)
    await query.answer("⏸ Pausing... your progress is being saved. Use /resume later.", show_alert=False)


async def send_show_card(client: Client, chat_id: int, kuku: KuKuFM, mode: str, reply_to_msg_id: Optional[int] = None, status_msg: Optional[Message] = None, uid: int = 0):
    owner_uid = uid or (reply_to_msg_id and chat_id) or chat_id
    st = USER_STATE.get(owner_uid) or {}
    _remember_last_show(owner_uid, kuku.slug, mode)
    info_html = format_show_card_html(kuku, mode, uid=owner_uid, state=st)
    markup = get_mode_keyboard(kuku.slug, mode, uid=owner_uid, state=st)
    cover_url = _resolve_active_cover_url(owner_uid, kuku, state=st)
    colored_rows = _build_show_card_colored_rows(kuku.slug, mode, uid=owner_uid, state=st)

    # ── 1) NATIVE Telegram table: sendRichMessage (cover + title + real table + coloured buttons) ──
    rich_error: Optional[Exception] = None
    try:
        await asyncio.to_thread(
            rich_card.send_rich_message, config.BOT_TOKEN, chat_id, format_show_card_rich(kuku, mode),
            colored_rows, reply_to_msg_id, cover_url or None,
        )
        log.info("Show card sent as native Rich Message")
        if status_msg:
            try:
                await status_msg.delete()
            except Exception:
                pass
        return
    except Exception as e_rich:
        rich_error = e_rich
        log.error(f"sendRichMessage failed - falling back to the classic card: {e_rich}")

    # ── 2) classic card (plain label: value lines, no ascii table) - keeps the bot usable ──
    if rich_error is not None and (is_owner(owner_uid) or is_admin(owner_uid)):
        err_txt = getattr(rich_error, "description", None) or str(rich_error)
        info_html += f"\n\n⚠️ <i>Native table unavailable: {_html_esc(err_txt[:120])}</i>"

    if cover_url:
        try:
            import requests, json
            def _http_upload_cover():
                req_headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Referer": "https://kukufm.com/",
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                }
                urls_to_try = [cover_url]
                if "amazonaws.com" in cover_url and not cover_url.startswith("https://images.cdn.kukufm.com/"):
                    urls_to_try.insert(0, f"https://images.cdn.kukufm.com/{cover_url}")

                _t0 = time.time()
                # FAST PATH: let Telegram fetch the cover from its URL itself. Nothing has to be downloaded and
                # re-uploaded by this (slow) server - the upload used to time out ("write operation timed out")
                # and made "Loading show info..." hang for 20-40 seconds.
                tg_url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendPhoto"
                try:
                    _pl = {
                        "chat_id": chat_id,
                        "photo": urls_to_try[0],
                        "caption": _bot_api_html(info_html),
                        "parse_mode": "HTML",
                    }
                    if reply_to_msg_id:
                        _pl["reply_to_message_id"] = reply_to_msg_id
                    if colored_rows:
                        _pl["reply_markup"] = {"inline_keyboard": colored_rows}
                    _r0 = requests.post(tg_url, json=_pl, timeout=(5, 15))
                    if _r0.status_code == 200 and _r0.json().get("ok"):
                        log.info(f"Show card sent with cover by URL in {time.time() - _t0:.1f}s")
                        return True
                    log.info(f"Telegram could not fetch the cover URL ({_r0.text[:120]}), uploading it instead")
                except Exception as e_url:
                    log.info(f"Cover by URL failed ({e_url}), uploading it instead")

                img_bytes = None
                for u in urls_to_try:
                    try:
                        r_img = requests.get(u, headers=req_headers, timeout=(4, 8))
                        if r_img.status_code == 200 and len(r_img.content) > 500:
                            img_bytes = r_img.content
                            break
                    except Exception as e_img:
                        log.debug(f"Cover URL fetch failed ({u}): {e_img}")

                if img_bytes:
                    if len(img_bytes) > 250_000:
                        # big covers made the upload time out: shrink to a normal Telegram-sized JPEG
                        try:
                            import io
                            from PIL import Image
                            _im = Image.open(io.BytesIO(img_bytes))
                            _im.load()
                            if _im.mode != "RGB":
                                _im = _im.convert("RGB")
                            _im.thumbnail((1280, 1280))
                            _out = io.BytesIO()
                            _im.save(_out, "JPEG", quality=85, optimize=True)
                            if len(_out.getvalue()) < len(img_bytes):
                                img_bytes = _out.getvalue()
                        except Exception as e_shr:
                            log.debug(f"Cover shrink skipped: {e_shr}")
                    tg_data = {
                        "chat_id": chat_id,
                        "caption": _bot_api_html(info_html),
                        "parse_mode": "HTML",
                    }
                    if reply_to_msg_id:
                        tg_data["reply_to_message_id"] = reply_to_msg_id
                    if colored_rows:
                        tg_data["reply_markup"] = json.dumps({"inline_keyboard": colored_rows})
                    res = requests.post(
                        tg_url,
                        data=tg_data,
                        files={"photo": ("cover.jpg", img_bytes, "image/jpeg")},
                        timeout=(5, 25),
                    )
                    if res.status_code == 200 and res.json().get("ok"):
                        log.info(f"Show card sent with uploaded cover in {time.time() - _t0:.1f}s")
                        return True
                    log.warning(f"Telegram sendPhoto rejected cover: {res.text[:200]}")
                else:
                    log.warning(f"No cover image bytes downloaded from {cover_url}")
                return False

            ok = await asyncio.to_thread(_http_upload_cover)
            if ok:
                if status_msg:
                    try:
                        await status_msg.delete()
                    except Exception:
                        pass
                return
        except Exception as e:
            log.warning(f"HTTP upload of cover failed: {e}")

    # No cover (or Telegram refused it): the SAME card as text - coloured buttons through the Bot API
    # (a Pyrogram edit/send would drop the colours on builds without button styles).
    def _text_card_sync() -> bool:
        import requests
        plain_rows = [[{k: v for k, v in b.items() if k != "style"} for b in row] for row in colored_rows]
        base = f"https://api.telegram.org/bot{config.BOT_TOKEN}/"
        for rows_try in (colored_rows, plain_rows):
            if status_msg:
                method = "editMessageText"
                payload = {"chat_id": chat_id, "message_id": status_msg.id}
            else:
                method = "sendMessage"
                payload = {"chat_id": chat_id}
                if reply_to_msg_id:
                    payload["reply_to_message_id"] = reply_to_msg_id
            payload.update({
                "text": _bot_api_html(info_html),
                "parse_mode": "HTML",
                "reply_markup": {"inline_keyboard": rows_try},
            })
            try:
                res = requests.post(base + method, json=payload, timeout=10)
                data = res.json() if res.content else {}
                if data.get("ok"):
                    return True
                log.warning(f"Text card {method} failed: {data.get('description')}")
            except Exception as e_txt:
                log.warning(f"Text card {method} error: {e_txt}")
        return False

    if await asyncio.to_thread(_text_card_sync):
        return
    if status_msg:
        return await safe_edit(status_msg, info_html, markup=markup)
    return await client.send_message(
        chat_id=chat_id,
        text=info_html,
        reply_markup=markup,
        reply_to_message_id=reply_to_msg_id,
        parse_mode=None,
    )


@app.on_message(filters.command(["search", "s"]) & filters.private)
@auth_required
async def cmd_search(_, msg: Message):
    log.info(f"Received /search from {msg.from_user.id}: {msg.text}")
    parts = msg.text.split(maxsplit=1)
    if len(parts) > 1:
        query = parts[1].strip()
        return await execute_search(msg, query)

    USER_STATE[msg.from_user.id] = {"awaiting_search_query": True}
    cur_lang = get_user_lang(msg.from_user.id).upper()
    await msg.reply_text(
        f"📚 Ꮪᴇᴀʀᴄʜ ᏦᴜᏦᴜᎰᎷ Ꮪᴛᴏʀɪᴇs 🌐\n\n"
        f"✨ Ꮪᴇɴᴅ ᴛʜᴇ sᴛᴏʀʏ ɴᴀᴍᴇ ᴏʀ ᴀɴʏ ᴋᴇʏᴡᴏʀᴅ ʏᴏᴜ ᴡᴀɴᴛ ᴛᴏ sᴇᴀʀᴄʜ 🔍\n\n"
        f"🗣️ Ꮮᴀɴɢᴜᴀɢᴇ : {cur_lang}\n\n"
        f"💡 Ꭼxᴀᴍᴘʟᴇs: Alpha Devathai, King, Rich Dad, Love Story",
        reply_markup=InlineKeyboardMarkup([[
            premium_emoji.btn("🏠 Home", callback_data="search_home", style="primary")
        ]]),
    )


@app.on_callback_query(filters.regex(r"^search_home$"))
async def cb_search_home(_, query: CallbackQuery):
    """🏠 Home under the search prompt -> back to the /start screen."""
    uid = query.from_user.id
    USER_STATE.pop(uid, None)
    SEARCH_RESULTS_CACHE.pop(uid, None)
    await query.answer()

    class _HomeMsg:
        def __init__(self, base, user):
            self._base = base
            self.from_user = user
            self.text = "/start"

        def __getattr__(self, name):
            return getattr(self._base, name)

    try:
        await cmd_start(_, _HomeMsg(query.message, query.from_user))
    except Exception as e:
        log.warning(f"search_home -> /start failed: {e}")


SEARCH_RESULTS_CACHE: Dict[int, Dict[str, Any]] = {}
SEARCH_PAGE_SIZE = 10

_SMALL_CAPS_MAP = {
    "a": "ᴀ", "b": "ʙ", "c": "ᴄ", "d": "ᴅ", "e": "ᴇ", "f": "ꜰ", "g": "ɢ",
    "h": "ʜ", "i": "ɪ", "j": "ᴊ", "k": "ᴋ", "l": "ʟ", "m": "ᴍ", "n": "ɴ",
    "o": "ᴏ", "p": "ᴘ", "q": "ǫ", "r": "ʀ", "s": "ꜱ", "t": "ᴛ", "u": "ᴜ",
    "v": "ᴠ", "w": "ᴡ", "x": "x", "y": "ʏ", "z": "ᴢ",
}


def _to_small_caps(text: str) -> str:
    return "".join(_SMALL_CAPS_MAP.get(ch, ch) for ch in text)


_SCRIPT_TABLES = {
    "tamil": {
        "ind_v": {"a": "அ", "aa": "ஆ", "i": "இ", "ee": "ஈ", "u": "உ", "oo": "ஊ", "e": "எ", "ae": "ஏ", "ai": "ஐ", "o": "ஒ", "oa": "ஓ", "au": "ஔ"},
        "dep_v": {"a": "", "aa": "ா", "i": "ி", "ee": "ீ", "u": "ு", "oo": "ூ", "e": "ெ", "ae": "ே", "ai": "ை", "o": "ொ", "oa": "ோ", "au": "ௌ"},
        "virama": "்",
        "cons": {
            "k": "க", "kh": "க", "g": "க", "gh": "க", "ng": "ங",
            "ch": "ச", "c": "ச", "j": "ஜ", "jh": "ஜ", "ny": "ஞ",
            "t": "ட", "th": "த", "d": "ட", "dh": "த", "n": "ன", "nh": "ந", "nn": "ண",
            "p": "ப", "ph": "ப", "f": "ஃப", "b": "ப", "bh": "ப", "m": "ம",
            "y": "ய", "r": "ர", "l": "ல", "ll": "ள", "zh": "ழ", "v": "வ", "w": "வ",
            "sh": "ஷ", "s": "ஸ", "h": "ஹ", "x": "க்ஸ", "z": "ஸ", "q": "க",
        },
    },
    "hindi": {
        "ind_v": {"a": "अ", "aa": "आ", "i": "इ", "ee": "ई", "u": "उ", "oo": "ऊ", "e": "ए", "ae": "ए", "ai": "ऐ", "o": "ओ", "oa": "ओ", "au": "औ"},
        "dep_v": {"a": "", "aa": "ा", "i": "ि", "ee": "ी", "u": "ु", "oo": "ू", "e": "े", "ae": "े", "ai": "ै", "o": "ो", "oa": "ो", "au": "ौ"},
        "virama": "्",
        "cons": {
            "k": "क", "kh": "ख", "g": "ग", "gh": "घ", "ng": "ङ",
            "ch": "च", "c": "क", "j": "ज", "jh": "झ", "ny": "ञ",
            "t": "ट", "th": "थ", "d": "ड", "dh": "ध", "n": "न", "nh": "न", "nn": "ण",
            "p": "प", "ph": "फ", "f": "फ", "b": "ब", "bh": "भ", "m": "म",
            "y": "य", "r": "र", "l": "ल", "ll": "ळ", "zh": "झ", "v": "व", "w": "व",
            "sh": "श", "s": "स", "h": "ह", "x": "क्स", "z": "ज़", "q": "क",
        },
    },
    "malayalam": {
        "ind_v": {"a": "അ", "aa": "ആ", "i": "ഇ", "ee": "ഈ", "u": "ഉ", "oo": "ഊ", "e": "എ", "ae": "ഏ", "ai": "ഐ", "o": "ഒ", "oa": "ഓ", "au": "ഔ"},
        "dep_v": {"a": "", "aa": "ാ", "i": "ി", "ee": "ീ", "u": "ു", "oo": "ൂ", "e": "െ", "ae": "േ", "ai": "ൈ", "o": "ൊ", "oa": "ോ", "au": "ൗ"},
        "virama": "്",
        "cons": {
            "k": "ക", "kh": "ഖ", "g": "ഗ", "gh": "ഘ", "ng": "ങ",
            "ch": "ച", "c": "ക", "j": "ജ", "jh": "ഝ", "ny": "ഞ",
            "t": "ട", "th": "ഥ", "d": "ഡ", "dh": "ധ", "n": "ന", "nh": "ന", "nn": "ണ",
            "p": "പ", "ph": "ഫ", "f": "ഫ", "b": "ബ", "bh": "ഭ", "m": "മ",
            "y": "യ", "r": "ര", "l": "ല", "ll": "ള", "zh": "ഴ", "v": "വ", "w": "വ",
            "sh": "ശ", "s": "സ", "h": "ഹ", "x": "ക്സ", "z": "സ", "q": "ക",
        },
    },
    "telugu": {
        "ind_v": {"a": "అ", "aa": "ఆ", "i": "ఇ", "ee": "ఈ", "u": "ఉ", "oo": "ఊ", "e": "ఎ", "ae": "ఏ", "ai": "ఐ", "o": "ఒ", "oa": "ఓ", "au": "ఔ"},
        "dep_v": {"a": "", "aa": "ా", "i": "ి", "ee": "ీ", "u": "ు", "oo": "ూ", "e": "ె", "ae": "ే", "ai": "ై", "o": "ొ", "oa": "ో", "au": "ౌ"},
        "virama": "్",
        "cons": {
            "k": "క", "kh": "ఖ", "g": "గ", "gh": "ఘ", "ng": "ఙ",
            "ch": "చ", "c": "క", "j": "జ", "jh": "ఝ", "ny": "ఞ",
            "t": "ట", "th": "థ", "d": "డ", "dh": "ధ", "n": "న", "nh": "న", "nn": "ణ",
            "p": "ప", "ph": "ఫ", "f": "ఫ", "b": "బ", "bh": "భ", "m": "మ",
            "y": "య", "r": "ర", "l": "ల", "ll": "ళ", "zh": "ళ", "v": "వ", "w": "వ",
            "sh": "శ", "s": "స", "h": "హ", "x": "క్స", "z": "జ", "q": "క",
        },
    },
    "kannada": {
        "ind_v": {"a": "ಅ", "aa": "ಆ", "i": "ಇ", "ee": "ಈ", "u": "ಉ", "oo": "ಊ", "e": "ಎ", "ae": "ಏ", "ai": "ಐ", "o": "ಒ", "oa": "ಓ", "au": "ಔ"},
        "dep_v": {"a": "", "aa": "ಾ", "i": "ಿ", "ee": "ೀ", "u": "ು", "oo": "ೂ", "e": "ೆ", "ae": "ೇ", "ai": "ೈ", "o": "ೊ", "oa": "ೋ", "au": "ೌ"},
        "virama": "್",
        "cons": {
            "k": "ಕ", "kh": "ಖ", "g": "ಗ", "gh": "ಘ", "ng": "ಙ",
            "ch": "ಚ", "c": "ಕ", "j": "ಜ", "jh": "ಝ", "ny": "ಞ",
            "t": "ಟ", "th": "ಥ", "d": "ಡ", "dh": "ಧ", "n": "ನ", "nh": "ನ", "nn": "ಣ",
            "p": "ಪ", "ph": "ಫ", "f": "ಫ", "b": "ಬ", "bh": "ಭ", "m": "ಮ",
            "y": "ಯ", "r": "ರ", "l": "ಲ", "ll": "ಳ", "zh": "ಳ", "v": "ವ", "w": "ವ",
            "sh": "ಶ", "s": "ಸ", "h": "ಹ", "x": "ಕ್ಸ", "z": "ಜ", "q": "ಕ",
        },
    },
    "bengali": {
        "ind_v": {"a": "অ", "aa": "আ", "i": "ই", "ee": "ঈ", "u": "উ", "oo": "ঊ", "e": "এ", "ae": "এ", "ai": "ঐ", "o": "ও", "oa": "ও", "au": "ঔ"},
        "dep_v": {"a": "", "aa": "া", "i": "ি", "ee": "ী", "u": "ু", "oo": "ূ", "e": "ে", "ae": "ে", "ai": "ৈ", "o": "ো", "oa": "ো", "au": "ৌ"},
        "virama": "্",
        "cons": {
            "k": "ক", "kh": "খ", "g": "গ", "gh": "ঘ", "ng": "ঙ",
            "ch": "চ", "c": "ক", "j": "জ", "jh": "ঝ", "ny": "ঞ",
            "t": "ট", "th": "থ", "d": "ড", "dh": "ধ", "n": "ন", "nh": "ন", "nn": "ণ",
            "p": "প", "ph": "ফ", "f": "ফ", "b": "ব", "bh": "ভ", "m": "ম",
            "y": "য", "r": "র", "l": "ল", "ll": "ল", "zh": "ঝ", "v": "ভ", "w": "ও",
            "sh": "শ", "s": "স", "h": "হ", "x": "ক্স", "z": "জ", "q": "ক",
        },
    },
    "gujarati": {
        "ind_v": {"a": "અ", "aa": "આ", "i": "ઇ", "ee": "ઈ", "u": "ઉ", "oo": "ઊ", "e": "એ", "ae": "એ", "ai": "ઐ", "o": "ઓ", "oa": "ઓ", "au": "ઔ"},
        "dep_v": {"a": "", "aa": "ા", "i": "િ", "ee": "ી", "u": "ુ", "oo": "ૂ", "e": "ે", "ae": "ે", "ai": "ૈ", "o": "ો", "oa": "ો", "au": "ૌ"},
        "virama": "્",
        "cons": {
            "k": "ક", "kh": "ખ", "g": "ગ", "gh": "ઘ", "ng": "ઙ",
            "ch": "ચ", "c": "ક", "j": "જ", "jh": "ઝ", "ny": "ઞ",
            "t": "ટ", "th": "થ", "d": "ડ", "dh": "ધ", "n": "ન", "nh": "ન", "nn": "ણ",
            "p": "પ", "ph": "ફ", "f": "ફ", "b": "બ", "bh": "ભ", "m": "મ",
            "y": "ય", "r": "ર", "l": "લ", "ll": "ળ", "zh": "ઝ", "v": "વ", "w": "વ",
            "sh": "શ", "s": "સ", "h": "હ", "x": "ક્સ", "z": "ઝ", "q": "ક",
        },
    },
}
_SCRIPT_TABLES["marathi"] = _SCRIPT_TABLES["hindi"]

_COMMON_WORD_PRON = {
    "the": "di", "king": "king", "kings": "kings", "alpha": "aalfaa", "moon": "moon",
    "dark": "daark", "blood": "blad", "blooded": "bladed", "cold": "koald",
    "love": "lav", "loving": "laving", "affair": "afeyar", "playboy": "pleboay",
    "night": "nait", "with": "vid", "one": "van", "return": "ritarn", "of": "aaf",
    "she": "shee", "wasnt": "vaasant", "wasn't": "vaasant", "how": "hav", "i": "ai",
    "became": "bikem", "my": "mai", "star": "staar", "romance": "romaans",
    "story": "stori", "queen": "kveen", "prince": "prins", "princess": "prinses",
    "devil": "devil", "angel": "enjal", "secret": "seekret", "heart": "haart",
    "devil's": "devils", "redemption": "ridempshan", "redem": "ridem",
}


def _transliterate_word_to_indic(word: str, lang_key: str) -> str:
    tbl = _SCRIPT_TABLES.get(lang_key)
    if not tbl:
        return word
    w_low = word.lower()
    phon = _COMMON_WORD_PRON.get(w_low, w_low)
    phon = re.sub(r"[^a-z]", "", phon)
    if not phon:
        return word

    ind_v = tbl["ind_v"]
    dep_v = tbl["dep_v"]
    cons = tbl["cons"]
    virama = tbl["virama"]

    vowel_tokens = ["aa", "ee", "oo", "ae", "ai", "oa", "au", "a", "i", "u", "e", "o"]
    cons_tokens = sorted(cons.keys(), key=len, reverse=True)

    out = []
    i = 0
    n = len(phon)
    while i < n:
        matched_c = None
        for ct in cons_tokens:
            if phon.startswith(ct, i):
                matched_c = ct
                break
        if matched_c:
            c_char = cons[matched_c]
            i += len(matched_c)
            matched_v = None
            for vt in vowel_tokens:
                if phon.startswith(vt, i):
                    matched_v = vt
                    break
            if matched_v:
                out.append(c_char + dep_v[matched_v])
                i += len(matched_v)
            else:
                out.append(c_char + virama)
        else:
            matched_v = None
            for vt in vowel_tokens:
                if phon.startswith(vt, i):
                    matched_v = vt
                    break
            if matched_v:
                out.append(ind_v[matched_v])
                i += len(matched_v)
            else:
                i += 1
    return "".join(out) if out else word


def _english_to_script(en_title: str, lang_key: str) -> str:
    if lang_key == "english" or lang_key not in _SCRIPT_TABLES:
        return en_title
    tokens = re.split(r"(\s+)", en_title)
    converted = []
    for tok in tokens:
        if not tok.strip():
            converted.append(tok)
        else:
            converted.append(_transliterate_word_to_indic(tok, lang_key))
    return "".join(converted).strip()


def _format_bilingual_button_text(raw_title: str, lang_label: str) -> str:
    t = (raw_title or "Unknown").strip()
    norm_l = (lang_label or "").strip().lower()
    display_lang = lang_label.title() if norm_l and norm_l != "all" else "Tamil"
    lang_key = norm_l if norm_l and norm_l != "all" else "tamil"
    lang_tag = f" ({display_lang})"

    if " | " in t:
        left_p, right_p = [p.strip() for p in t.split(" | ", 1)]
        right_clean = re.sub(r"\s*\([A-Za-z]+\)\s*$", "", right_p).strip()
        return f"{left_p} | {right_clean}{lang_tag}"

    en_part = re.sub(r"[^A-Za-z0-9:!'’\-–—&().,/ ]+", " ", t).strip()
    en_part = re.sub(r"\s+", " ", en_part).strip(" -–—:/|")

    loc_part = re.sub(r"[A-Za-z0-9:!'’\-–—&().,/]+", " ", t).strip()
    loc_part = re.sub(r"\s+", " ", loc_part).strip(" -–—:/|")

    if en_part and loc_part:
        return f"{en_part} | {loc_part}{lang_tag}"
    if en_part:
        local_script_title = _english_to_script(en_part, lang_key)
        return f"{en_part} | {local_script_title}{lang_tag}"
    if loc_part:
        return f"{loc_part} | {loc_part}{lang_tag}"
    return f"{t} | {t}{lang_tag}"


def _safe_show_callback(slug: str, cb_lang: str) -> str:
    clean_slug = re.sub(r"[^a-zA-Z0-9_\-]", "", slug or "")
    clean_lang = re.sub(r"[^a-zA-Z]", "", cb_lang or "") or "all"
    full_cb = f"sel_show:{clean_slug}:{clean_lang}"
    if len(full_cb.encode("utf-8")) <= 64:
        return full_cb
    short_cb = f"sel_show:{clean_slug}"
    if len(short_cb.encode("utf-8")) <= 64:
        return short_cb
    max_slug_len = max(1, 64 - len("sel_show:"))
    return f"sel_show:{clean_slug[:max_slug_len]}"


def _safe_show_callback(slug: str, cb_lang: str) -> str:
    clean_slug = re.sub(r"[^a-zA-Z0-9_\-]", "", slug or "")
    clean_lang = re.sub(r"[^a-zA-Z]", "", cb_lang or "") or "all"
    full_cb = f"sel_show:{clean_slug}:{clean_lang}"
    if len(full_cb.encode("utf-8")) <= 64:
        return full_cb
    short_cb = f"sel_show:{clean_slug}"
    if len(short_cb.encode("utf-8")) <= 64:
        return short_cb
    max_slug_len = max(1, 64 - len("sel_show:"))
    return f"sel_show:{clean_slug[:max_slug_len]}"


def build_search_page_payload(uid: int, page: int = 0):
    data = SEARCH_RESULTS_CACHE.get(uid)
    if not data or not data.get("shows"):
        return None, None

    shows = data["shows"]
    query = data["query"]
    total_shows = len(shows)
    total_pages = max(1, (total_shows + SEARCH_PAGE_SIZE - 1) // SEARCH_PAGE_SIZE)

    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 0

    page = max(0, min(page, total_pages - 1))

    start_i = page * SEARCH_PAGE_SIZE
    end_i = min(start_i + SEARCH_PAGE_SIZE, total_shows)
    page_shows = shows[start_i:end_i]

    keyboard_rows = []
    for show in page_shows:
        raw_title = show.get("title") or "Unknown"
        slug = str(show.get("slug") or show.get("id") or "").strip()
        if not slug:
            continue
        raw_lang = extract_show_language(show) or show.get("_detected_lang", "")
        norm_lang = normalize_lang_name(raw_lang)
        lang_label = norm_lang.title() if norm_lang else "All"
        cb_lang = norm_lang if norm_lang else "all"

        btn_label = _format_bilingual_button_text(raw_title, lang_label)[:62]
        cb_data = _safe_show_callback(slug, cb_lang)
        keyboard_rows.append([
            {"text": btn_label, "callback_data": cb_data, "style": "primary"}
        ])

    nav_row = []
    if page > 0:
        nav_row.append({
            "text": "👈 ʙᴀᴄᴋ",
            "callback_data": f"srch_page:{page - 1}",
            "style": "danger",
        })
    if page < total_pages - 1:
        nav_row.append({
            "text": "ɢᴏ ɴᴇxᴛ ᴘᴀɢᴇ ➡️",
            "callback_data": f"srch_page:{page + 1}",
            "style": "success",
        })
    if nav_row:
        keyboard_rows.append(nav_row)

    q_esc = str(query).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    header_html = f"• <b>{q_esc} ({total_shows})</b> • <code>{_to_small_caps('page')} {page + 1}/{total_pages}</code>"
    return header_html, keyboard_rows


def _send_or_edit_colored_search(chat_id: int, message_id: int, html_text: str, keyboard_rows: list) -> bool:
    import requests

    url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/editMessageText"
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": _bot_api_html(html_text),
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": keyboard_rows},
    }
    try:
        res = requests.post(url, json=payload, timeout=10)
        data = res.json() if res.content else {}
        if res.status_code == 200 and data.get("ok"):
            return True
        if "message is not modified" in str(data.get("description", "")).lower():
            return True
    except Exception as e:
        log.warning(f"editMessageText with style failed: {e}")

    stripped_rows = [
        [{"text": b["text"], "callback_data": b["callback_data"]} for b in row]
        for row in keyboard_rows
    ]
    payload["reply_markup"] = {"inline_keyboard": stripped_rows}
    try:
        res2 = requests.post(url, json=payload, timeout=10)
        data2 = res2.json() if res2.content else {}
        if res2.status_code == 200 and data2.get("ok"):
            return True
        if "message is not modified" in str(data2.get("description", "")).lower():
            return True
        log.warning(f"editMessageText fallback failed: {data2}")
    except Exception as e2:
        log.warning(f"editMessageText fallback error: {e2}")
    return False



def _get_purchased_lang_scopes(uid: int) -> Optional[set]:
    """Return set of allowed language scopes for `uid`, or None if unrestricted (owner/admin/auth/all-plan)."""
    u = int(uid)
    if is_owner(u) or is_admin(u) or (u in config.AUTH_USERS):
        return None
    active_subs = db_get_active_subscriptions(u)
    if not active_subs:
        # Check legacy single subscription if any
        sub = db_get_subscription(u)
        if sub and sub.get("is_active"):
            sc = (sub.get("language") or "all").strip().lower()
            if sc in ("", "all", "any", "*"):
                return None
            return {sc}
        return None
    scopes = {(s.get("scope") or "all").strip().lower() for s in active_subs}
    if not scopes or "all" in scopes:
        return None
    return scopes


def _filter_shows_by_purchased_scopes(shows: list, purchased_scopes: Optional[set]) -> list:
    if not purchased_scopes:
        return shows
    filtered = []
    for sh in shows:
        raw_l = extract_show_language(sh) or sh.get("_detected_lang", "")
        norm_l = (normalize_lang_name(raw_l) or "").strip().lower()
        if norm_l and norm_l in purchased_scopes:
            filtered.append(sh)
    return filtered


async def execute_search(msg: Message, query: str):
    uid = msg.from_user.id
    purchased_scopes = _get_purchased_lang_scopes(uid)
    user_lang = get_user_lang(uid)
    if purchased_scopes is not None and len(purchased_scopes) == 1:
        effective_search_lang = next(iter(purchased_scopes))
    else:
        effective_search_lang = user_lang

    status = await msg.reply_text(f"🔍 Searching for **{query}**...")
    shows = []
    try:
        shows = await asyncio.wait_for(
            asyncio.to_thread(kuku_session.search_shows, query, effective_search_lang),
            timeout=35.0,
        )
        # If user has multiple purchased languages (e.g. tamil + hindi) and search was narrow, also fetch across purchased scopes
        if purchased_scopes is not None and len(purchased_scopes) > 1:
            extra_all = await asyncio.wait_for(
                asyncio.to_thread(kuku_session.search_shows, query, "all"),
                timeout=35.0,
            )
            seen_slugs = {str(s.get("slug") or "") for s in shows if str(s.get("slug") or "").strip()}
            for es in (extra_all or []):
                sl = str(es.get("slug") or "").strip()
                if sl and sl not in seen_slugs:
                    seen_slugs.add(sl)
                    shows.append(es)
    except asyncio.TimeoutError:
        log.warning(f"Search timed out for query '{query}'")
        try:
            shows = await asyncio.to_thread(kuku_session._query_search_endpoint, query, None)
        except Exception:
            shows = []
    except Exception as e:
        log.exception(f"Search failed for query '{query}'")
        try:
            await safe_edit(status, f"{Emojis.CROSS} Search error: `{e}`")
        except Exception:
            pass
        return

    valid_shows = [s for s in shows if str(s.get("slug") or "").strip()]
    if purchased_scopes is not None:
        valid_shows = _filter_shows_by_purchased_scopes(valid_shows, purchased_scopes)

    scope_label = (
        ", ".join(sorted(sc.upper() for sc in purchased_scopes))
        if purchased_scopes is not None
        else user_lang.upper()
    )

    if not valid_shows:
        try:
            return await safe_edit(
                status,
                f"{Emojis.CROSS} No stories found for `{query}` ({scope_label}).\n\n"
                f"💡 **Tip:** Paste the direct story link here if it is an unlisted title."
            )
        except Exception:
            return await msg.reply_text(
                f"{Emojis.CROSS} No stories found for `{query}` ({scope_label})."
            )

    SEARCH_RESULTS_CACHE[uid] = {"query": query, "shows": valid_shows}
    header_html, keyboard_rows = build_search_page_payload(uid, 0)
    await asyncio.to_thread(_send_or_edit_colored_search, msg.chat.id, status.id, header_html, keyboard_rows)


@app.on_callback_query(filters.regex(r"^srch_page:(\d+)$"))
async def cb_search_page(_, query: CallbackQuery):
    if not query.from_user:
        return await query.answer("User info unavailable.", show_alert=True)

    uid = query.from_user.id
    if not is_authorized(uid):
        return await query.answer("Access denied.", show_alert=True)

    page_idx = int(query.matches[0].group(1))
    header_html, keyboard_rows = build_search_page_payload(uid, page_idx)
    if not header_html:
        return await query.answer("Search session expired. Please /search again.", show_alert=True)

    ok = await asyncio.to_thread(
        _send_or_edit_colored_search,
        query.message.chat.id,
        query.message.id,
        header_html,
        keyboard_rows,
    )
    if ok:
        await query.answer(f"Page {page_idx + 1}")
    else:
        await query.answer("Failed to load next page. Check bot logs.", show_alert=True)


@app.on_callback_query(filters.regex(r"^srch_close$"))
async def cb_search_close(_, query: CallbackQuery):
    SEARCH_RESULTS_CACHE.pop(query.from_user.id, None)
    try:
        await query.message.delete()
    except Exception:
        pass
    await query.answer("Search closed.")


@app.on_callback_query(filters.regex(r"^sel_show:([a-zA-Z0-9_\-]+)(?::([a-zA-Z]+))?$"))
@auth_required
async def cb_select_show(client: Client, query: CallbackQuery):
    slug = query.matches[0].group(1)
    selected_lang = (query.matches[0].group(2) or "").lower()
    user_lang = selected_lang if selected_lang and selected_lang != "all" else get_user_lang(query.from_user.id)
    await query.answer("Loading story details...")
    
    try:
        await query.message.delete()
    except Exception:
        pass

    status = await client.send_message(query.message.chat.id, "🔎 Loading show info...")

    try:
        kuku = await _load_kuku_full(slug, user_lang)
    except Exception as e:
        log.exception("show load failed")
        return await safe_edit(status, f"{Emojis.CROSS} Failed to load show:\n`{str(e) or type(e).__name__}`")

    total = kuku.get_total_episodes()
    if total == 0:
        return await safe_edit(status, f"{Emojis.CROSS} No episodes found.")

    mode = "audio"
    USER_STATE[query.from_user.id] = {"kuku": kuku, "mode": mode}

    await send_show_card(
        client=client,
        chat_id=query.message.chat.id,
        kuku=kuku,
        mode=mode,
        status_msg=status,
    )


@app.on_message(filters.command("dl") & filters.private)
@auth_required
async def cmd_dl(client: Client, msg: Message):
    parts = msg.text.split(maxsplit=1)
    if len(parts) < 2:
        return await msg.reply_text("Usage: `/dl <kukufm_url_or_slug>`")

    target = parts[1].strip()
    await load_and_show_target(client, msg, target, reply_to_msg_id=msg.id)


@app.on_message(filters.command("fix") & filters.private)
@auth_required
async def cmd_fix(_, msg: Message):
    parts = msg.text.split(maxsplit=1)
    state = USER_STATE.get(msg.from_user.id)
    if not state or "kuku" not in state:
        return await msg.reply_text(
            f"{Emojis.CROSS} No active show found.\n"
            "First load a show with `/dl <url>` (or paste a link) then use `/fix`."
        )

    kuku: KuKuFM = state["kuku"]
    total = kuku.get_total_episodes()

    if len(parts) < 2:
        state["awaiting_fix_range"] = True
        return await msg.reply_text(
            f"{Emojis.REFRESH} **Fix / Redownload Cache**\n\n"
            f"📚 **{kuku.get_title()}** (Total: {total} eps)\n"
            f"Reply with episode number or range to re-download fresh:\n"
            f"e.g. `1`, `1-10`, `5`, or `all`"
        )

    picked = parse_range(parts[1], total)
    if not picked:
        return await msg.reply_text(f"{Emojis.CROSS} Invalid range. Use e.g. `/fix 1`, `/fix 1-5`.")

    mode = state.get("mode", "audio")
    for p_idx in picked:
        delete_cached_file(kuku.show_id, p_idx, mode)
    await msg.reply_text(f"{Emojis.REFRESH} Replacing cached episodes **{picked}** with fresh downloads...")
    await run_download_wizard(msg, kuku, picked, mode=mode, force_fresh=True)



@app.on_message(filters.private & (filters.photo | filters.document))
async def handle_photo_and_doc_messages(client: Client, msg: Message):
    if not msg.from_user:
        return
    uid = msg.from_user.id
    state = USER_STATE.get(uid)
    if not state:
        return

    if state.get("awaiting_start_photo"):
        fid = _extract_photo_file_id_from_msg(msg)
        if fid:
            photo_mode = state.pop("awaiting_start_photo")
            db_set_setting(f"start_photo_{photo_mode}", fid)
            return await msg.reply_text(f"{Emojis.CHECK} Updated **{photo_mode}** `/start` photo!")

    if state.get("awaiting_meta") == "thumb":
        fid = _extract_photo_file_id_from_msg(msg)
        if fid:
            state.pop("awaiting_meta", None)
            _set_user_thumb(uid, fid)
            try:
                (config.TEMP_DIR / f"custom_meta_thumb_{int(uid)}.jpg").unlink(missing_ok=True)
            except Exception:
                pass
            return await msg.reply_text(f"{Emojis.CHECK} Custom thumbnail updated!")
        return await msg.reply_text(f"{Emojis.CROSS} Please send a valid photo image.")



@app.on_message(filters.private & filters.text, group=-2)
async def _cmk_command_capture_interceptor(_, msg: Message):
    uid = msg.from_user.id if msg.from_user else 0
    if not uid or not is_admin(uid):
        msg.continue_propagation()
        return
    st = USER_STATE.get(uid)
    if not isinstance(st, dict):
        msg.continue_propagation()
        return

    text = (msg.text or "").strip()

    # Intercept /search, /mysub, /lang, etc. when in cmk_wizard ask_command step
    if "cmk_wizard" in st:
        wiz = st.get("cmk_wizard") or {}
        if wiz.get("step") == "ask_command":
            wmode = wiz.get("mode", "normal")
            if text.lower() == "/cancel":
                st.pop("cmk_wizard", None)
                USER_STATE[uid] = st
                await msg.reply_text("❌ Custom keyboard setup cancelled.")
                msg.stop_propagation()
                return
            cmd_val = text if text.startswith("/") else "/" + text
            wiz["target_val"] = cmd_val
            wiz["action_type"] = "command"
            wiz["step"] = "choose_position"
            st["cmk_wizard"] = wiz
            USER_STATE[uid] = st
            label = wiz.get("final_name") or wiz.get("name") or "Button"
            if wiz.get("position"):
                wiz["step"] = "choose_color"
                st["cmk_wizard"] = wiz
                USER_STATE[uid] = st
                await msg.reply_text(
                    f"🎨 **Choose Color for `{label}` ({wmode.title()})**\n\n"
                    "Pick the color for this button:",
                    reply_markup=_get_cmk_color_markup(wmode),
                )
            else:
                await msg.reply_text(
                    f"4️⃣ **Where to Place `{label}` ({wmode.title()})**\n\n"
                    "Choose position (**Top**, **Left**, **Right**, **Down**, or **Below Row**):",
                    reply_markup=_get_cmk_position_markup(wmode),
                )
            msg.stop_propagation()
            return

    # Intercept /search, /mysub, /lang, etc. when in legacy start_btn_wizard ask_command step
    if "start_btn_wizard" in st:
        wiz = st.get("start_btn_wizard") or {}
        if wiz.get("step") == "ask_command":
            wmode = wiz.get("mode", "normal")
            if text.lower() == "/cancel":
                st.pop("start_btn_wizard", None)
                USER_STATE[uid] = st
                await msg.reply_text("❌ Button setup cancelled.")
                msg.stop_propagation()
                return
            cmd_val = text if text.startswith("/") else "/" + text
            btns = _load_start_buttons(wmode)
            btn_label = wiz.get("name", "Button")
            btn_color = wiz.get("color", "blue")
            btns.append({"text": btn_label, "command": cmd_val, "color": btn_color, "type": "command"})
            _save_start_buttons(wmode, btns)
            st.pop("start_btn_wizard", None)
            USER_STATE[uid] = st
            await msg.reply_text(
                f"{Emojis.CHECK} Saved command button to **{wmode}** `/start`:\n"
                f"• Button: **{btn_label}**\n"
                f"• Command: `{cmd_val}`"
            )
            msg.stop_propagation()
            return

    msg.continue_propagation()


def _remember_last_show(uid: int, slug: str, mode: str) -> None:
    """Persist the story the user is looking at, so an episode range typed after a bot restart
    (Heroku restarts dynos at least once a day and the in-memory state is lost) still works."""
    try:
        db_set_setting(f"last_show_{int(uid)}", json.dumps({"slug": slug, "mode": mode}))
    except Exception as e:
        log.debug(f"remember_last_show failed: {e}")


def _looks_like_range(text: str) -> bool:
    t = (text or "").strip()
    return bool(t) and (t.lower() == "all" or bool(re.fullmatch(r"[\d\s,\-–—]+", t) and re.search(r"\d", t)))


_PENDING_INPUT_KEYS = (
    "admin_step", "awaiting_kuku_token", "awaiting_start_photo", "awaiting_meta",
    "awaiting_search_query", "awaiting_fix_range", "cmk_wizard", "start_btn_wizard",
)


def _forget_last_show(uid: int) -> None:
    """Drop the remembered story so later numbers are not read as an episode range of it."""
    try:
        db_set_setting(f"last_show_{int(uid)}", "")
    except Exception as e:
        log.debug(f"forget_last_show failed: {e}")


# /cancel has its own handler; /fix needs the story that is open right now.
_NO_AUTOCANCEL_CMDS = {"cancel", "fix"}


@app.on_message(filters.private & filters.text & filters.regex(r"^/"), group=-4)
async def _auto_cancel_on_new_command(_, msg: Message):
    """Any other command = the user moved on: the open story / pending question is cancelled
    automatically (same as /cancel), so the next numbers / IDs are not mixed up with it."""
    try:
        uid = msg.from_user.id if msg.from_user else 0
        text = (msg.text or "").strip()
        if uid and text:
            cmd = text.split()[0][1:].split("@")[0].lower()
            st = USER_STATE.get(uid)
            if cmd and cmd not in _NO_AUTOCANCEL_CMDS and st:
                # the custom-keyboard / start-button wizards take a /command as their answer
                if not (isinstance(st, dict) and ("cmk_wizard" in st or "start_btn_wizard" in st)):
                    had_pending = isinstance(st, dict) and any(k in st for k in _PENDING_INPUT_KEYS)
                    USER_STATE.pop(uid, None)
                    SEARCH_RESULTS_CACHE.pop(uid, None)
                    _forget_last_show(uid)
                    if had_pending:
                        await msg.reply_text(f"{Emojis.CROSS} Previous pending input was cancelled.")
    except Exception as e:
        log.debug(f"auto-cancel skipped: {e}")
    msg.continue_propagation()


async def _recover_last_show(uid: int) -> Optional[dict]:
    """Rebuild the lost session state from the last story card of this user (None if impossible)."""
    try:
        raw = db_get_setting(f"last_show_{int(uid)}", "") or ""
        data = json.loads(raw) if raw else {}
        slug = str(data.get("slug") or "").strip()
        if not slug:
            return None
        kuku = await _load_kuku_full(slug, get_user_lang(uid))
        state = {"kuku": kuku, "mode": data.get("mode") or "audio"}
        USER_STATE[uid] = state
        return state
    except Exception as e:
        log.warning(f"Could not restore last show for {uid}: {e}")
        return None


@app.on_message(filters.private & filters.text & ~filters.command([
    "start", "help", "cancel", "dl", "fix", "whoami", "stats", "adduser",
    "removeuser", "users", "broadcast", "admin", "addadmin", "removeadmin",
    "admins", "addsub", "removesub", "subinfo", "subs", "mysub", "search", "s", "lang",
    "premium", "trial", "trialinfo", "settrial", "resettrial", "setpremium", "addpremium", "setstartnormal", "setstartpremium", "setphotonormal", "setphotopremium", "custom_message_keyboard", "cmk", "preset_premium_6", "setprem6", "addbtn", "addstartbtn", "clearbtn", "clearstartbtn", "shortcut", "shortcuts", "setshortcut", "delshortcut", "metadata", "set_save", "set_artist", "setartist", "remove_artist", "set_thumb", "remove_thumb", "set_caption", "remove_caption", "set_kuku_referral_token", "view_kuku_fm_referral_token", "remindexpiry", "id", "resume", "whoami",
    "approval", "unapproval", "forcesub", "addfsub", "delfsub"
]))
async def handle_text_messages(client: Client, msg: Message):
    text = (msg.text or "").strip()
    uid = msg.from_user.id
    state = USER_STATE.get(uid)

    if isinstance(state, dict) and "cmk_wizard" in state and is_admin(uid):
        wiz = state.get("cmk_wizard") or {}
        wstep = wiz.get("step")
        wmode = wiz.get("mode", "normal")
        if text.lower() == "/cancel":
            state.pop("cmk_wizard", None)
            USER_STATE[uid] = state
            return await msg.reply_text("❌ Custom keyboard setup cancelled.")

        if wstep == "ask_name":
            if text.startswith("/"):
                return await msg.reply_text("Send a **button name** (not a command), e.g. `Search` or `My Plan`:")
            btn_name = text.strip()
            if not btn_name:
                return await msg.reply_text("Send the **button name** now:")
            wiz["name"] = btn_name
            wiz["final_name"] = btn_name
            wiz["step"] = "ask_icon"
            state["cmk_wizard"] = wiz
            USER_STATE[uid] = state
            return await msg.reply_text(
                f"2️⃣ **Icon for `{btn_name}` ({wmode.title()})**\n\n"
                "Send an **icon / emoji** (or custom emoji / icon character) to place before the name, "
                "or tap **⚡ Keep Name As-Is (No Icon)**:",
                reply_markup=_get_cmk_icon_markup(wmode),
            )

        if wstep == "ask_icon":
            icon_txt = text.strip()
            custom_eid = None
            try:
                for ent in (getattr(msg, "entities", None) or []):
                    if getattr(ent, "custom_emoji_id", None):
                        custom_eid = str(ent.custom_emoji_id)
                        break
            except Exception:
                custom_eid = None
            base_name = (wiz.get("name") or "Button").strip()
            if icon_txt and icon_txt.lower() != "skip":
                if icon_txt.startswith(base_name):
                    final_label = icon_txt
                elif icon_txt.endswith(base_name):
                    final_label = icon_txt
                else:
                    final_label = f"{icon_txt} {base_name}".strip()
            else:
                final_label = base_name
            wiz["final_name"] = final_label
            if custom_eid:
                wiz["custom_emoji_id"] = custom_eid
            wiz["step"] = "choose_action"
            state["cmk_wizard"] = wiz
            USER_STATE[uid] = state
            return await msg.reply_text(
                f"3️⃣ **Action for `{final_label}` ({wmode.title()})**\n\n"
                "Choose whether this button opens a **URL** or runs a **Command**:",
                reply_markup=_get_start_btn_wizard_markup(wmode),
            )

        if wstep == "ask_url":
            url_val = text.strip()
            if not (url_val.startswith("http://") or url_val.startswith("https://") or url_val.startswith("tg://")):
                return await msg.reply_text("Send a valid URL starting with `https://`, `http://`, or `tg://` (or `/cancel`):")
            wiz["target_val"] = url_val
            wiz["action_type"] = "url"
            label = wiz.get("final_name") or wiz.get("name") or "Button"
            if wiz.get("position"):
                wiz["step"] = "choose_color"
                state["cmk_wizard"] = wiz
                USER_STATE[uid] = state
                return await msg.reply_text(
                    f"🎨 **Choose Color for `{label}` ({wmode.title()})**\n\n"
                    "Pick the color for this button:",
                    reply_markup=_get_cmk_color_markup(wmode),
                )
            wiz["step"] = "choose_position"
            state["cmk_wizard"] = wiz
            USER_STATE[uid] = state
            return await msg.reply_text(
                f"4️⃣ **Where to Place `{label}` ({wmode.title()})**\n\n"
                "Choose position (**Top**, **Left**, **Right**, **Down**, or **Below Row**):",
                reply_markup=_get_cmk_position_markup(wmode),
            )

        if wstep == "ask_command":
            cmd_val = text.strip()
            if not cmd_val.startswith("/"):
                cmd_val = "/" + cmd_val
            wiz["target_val"] = cmd_val
            wiz["action_type"] = "command"
            wiz["step"] = "choose_position"
            state["cmk_wizard"] = wiz
            USER_STATE[uid] = state
            label = wiz.get("final_name") or wiz.get("name") or "Button"
            return await msg.reply_text(
                f"4️⃣ **Where to Place `{label}` ({wmode.title()})**\n\n"
                "Choose position (**Top**, **Left**, **Right**, **Down**, or **Below Row**):",
                reply_markup=_get_cmk_position_markup(wmode),
            )

    if isinstance(state, dict) and "start_btn_wizard" in state and is_admin(uid):
        wiz = state.get("start_btn_wizard") or {}
        wstep = wiz.get("step")
        wmode = wiz.get("mode", "normal")
        if text.lower() == "/cancel":
            state.pop("start_btn_wizard", None)
            USER_STATE[uid] = state
            return await msg.reply_text("❌ Button setup cancelled.")

        if wstep == "ask_name":
            if text.startswith("/"):
                return await msg.reply_text("Send a **button name** (not a command), e.g. `🔍 Search` or `💎 My Plan`:")
            tokens = text.split()
            btn_color = "blue"
            if len(tokens) >= 2 and tokens[0].lower() in ("green", "blue", "g", "b", "success", "primary", "பச்சை", "நீலம்"):
                btn_color = "green" if tokens[0].lower() in ("green", "g", "success", "பச்சை") else "blue"
                btn_label = " ".join(tokens[1:]).strip()
            else:
                btn_label = text.strip()
            if not btn_label:
                return await msg.reply_text("Send the **button name** now:")
            wiz["name"] = btn_label
            wiz["color"] = btn_color
            wiz["step"] = "choose_action"
            state["start_btn_wizard"] = wiz
            USER_STATE[uid] = state
            return await msg.reply_text(
                "Choose what this button should do for **" + btn_label + "** (" + wmode.title() + "):",
                reply_markup=_get_start_btn_wizard_markup(wmode),
            )

        if wstep == "ask_url":
            url_val = text.strip()
            if not (url_val.startswith("http://") or url_val.startswith("https://") or url_val.startswith("tg://")):
                return await msg.reply_text("Send a valid URL starting with `https://`, `http://`, or `tg://` (or `/cancel`):")
            btns = _load_start_buttons(wmode)
            btn_label = wiz.get("name", "Button")
            btn_color = wiz.get("color", "blue")
            btns.append({"text": btn_label, "url": url_val, "color": btn_color, "type": "url"})
            _save_start_buttons(wmode, btns)
            state.pop("start_btn_wizard", None)
            USER_STATE[uid] = state
            return await msg.reply_text(
                f"{Emojis.CHECK} Saved URL button to **{wmode}** `/start`:\n"
                "• Button: **" + btn_label + "**\n"
                "• URL: `" + url_val + "`"
            )

        if wstep == "ask_command":
            cmd_val = text.strip()
            if not cmd_val.startswith("/"):
                cmd_val = "/" + cmd_val
            btns = _load_start_buttons(wmode)
            btn_label = wiz.get("name", "Button")
            btn_color = wiz.get("color", "blue")
            btns.append({"text": btn_label, "command": cmd_val, "color": btn_color, "type": "command"})
            _save_start_buttons(wmode, btns)
            state.pop("start_btn_wizard", None)
            USER_STATE[uid] = state
            return await msg.reply_text(
                f"{Emojis.CHECK} Saved command button to **{wmode}** `/start`:\n"
                "• Button: **" + btn_label + "**\n"
                "• Command: `" + cmd_val + "`"
            )

    if state and "admin_step" in state and is_admin(uid):
        step = state["admin_step"]

        if step.endswith("_ask_user_id"):
            action = state["action"]
            target_uid_val = None
            if msg.forward_from:
                target_uid_val = msg.forward_from.id
            elif text.isdigit():
                target_uid_val = int(text)

            if not target_uid_val:
                return await msg.reply_text(
                    f"{Emojis.CROSS} Invalid Telegram ID. Please send a numeric ID (e.g. `123456789`).\n"
                    f"Or send `/cancel` to abort."
                )

            if action == "addsub":
                state["target_user_id"] = target_uid_val
                state["admin_step"] = "addsub_ask_days"
                return await msg.reply_text(
                    f"{Emojis.CHECK} User ID selected: `{target_uid_val}`\n\n"
                    f"👉 **Now send the number of days for the subscription:**\n"
                    f"(e.g. `30` for 1 month, `7` for 1 week, `365` for 1 year)"
                )

            elif action == "removesub":
                state["target_user_id"] = target_uid_val
                state["admin_step"] = "removesub_ask_days"
                sub = db_get_subscription(target_uid_val)
                curr_info = f"Current expiry: `{sub['expiry_date']}` ({sub['remaining_days']}d left)" if sub else "No active subscription"
                return await msg.reply_text(
                    f"{Emojis.CHECK} User ID selected: `{target_uid_val}` ({curr_info})\n\n"
                    f"👉 **How many days to deduct?**\n"
                    f"• Send `all` or `0` to completely remove subscription\n"
                    f"• Or send number of days to deduct (e.g. `7`)"
                )
            elif action == "trial":
                state["target_user_id"] = target_uid_val
                state["admin_step"] = "trial_ask_minutes"
                return await msg.reply_text(
                    f"{Emojis.CHECK} User ID selected: `{target_uid_val}`\n\n"
                    f"👉 **Step 2:** Now send how many **minutes** for the trial (e.g. `10`, `30`, `60`):"
                )

            elif action == "subinfo":
                USER_STATE.pop(uid, None)
                sub = db_get_subscription(target_uid_val)
                if not sub:
                    return await msg.reply_text(f"{Emojis.CROSS} No subscription record found for `{target_uid_val}`.")
                status_str = f"Active {Emojis.CHECK}" if sub["is_active"] else f"Expired {Emojis.CROSS}"
                return await msg.reply_text(
                    f"**{Emojis.DIAMOND} Subscription Details**\n\n"
                    f"👤 **User ID:** `{target_uid_val}`\n"
                    f"📊 **Status:** {status_str}\n"
                    f"⏳ **Remaining Days:** `{sub['remaining_days']}` days\n"
                    f"📅 **Expiry Date:** `{sub['expiry_date']}`\n"
                    f"👑 **Added By:** `{sub['added_by']}`"
                )

            elif action == "addadmin":
                USER_STATE.pop(uid, None)
                if not is_owner(uid):
                    return await msg.reply_text(f"{Emojis.CROSS} Owner only action.")
                if target_uid_val == config.OWNER_ID:
                    return await msg.reply_text(f"{Emojis.STAR} That is the Owner ID.")
                if is_admin(target_uid_val):
                    return await msg.reply_text(f"{Emojis.STAR} `{target_uid_val}` is already an Admin.")

                db_add_admin(target_uid_val, added_by=uid)
                await msg.reply_text(f"{Emojis.CHECK} Successfully promoted `{target_uid_val}` to **Admin**!")
                try:
                    await app.send_message(
                        target_uid_val,
                        f"**{Emojis.STAR} Congratulations!**\n"
                        f"You have been promoted to **Admin** on KUKU STORY Bot!\n"
                        f"Use `/admin` to access the admin dashboard.",
                    )
                except Exception:
                    pass
                return

            elif action == "removeadmin":
                USER_STATE.pop(uid, None)
                if not is_owner(uid):
                    return await msg.reply_text(f"{Emojis.CROSS} Owner only action.")
                if target_uid_val == config.OWNER_ID:
                    return await msg.reply_text(f"{Emojis.CROSS} Cannot remove Owner.")

                deleted = db_remove_admin(target_uid_val)
                if not deleted:
                    return await msg.reply_text(f"{Emojis.CROSS} `{target_uid_val}` is not an admin.")

                await msg.reply_text(f"{Emojis.CHECK} Successfully demoted `{target_uid_val}` from Admin.")
                try:
                    await app.send_message(
                        target_uid_val,
                        f"{Emojis.CROSS} You are no longer an Admin on KUKU STORY Bot.",
                    )
                except Exception:
                    pass
                return

        elif step == "addsub_ask_days":
            if not text.isdigit() or int(text) <= 0:
                return await msg.reply_text(f"{Emojis.CROSS} Please send a valid positive number of days (e.g. `30`).")

            days = int(text)
            target_uid_val = state.get("target_user_id")
            USER_STATE.pop(uid, None)

            res = db_add_subscription(target_uid_val, days, added_by=uid)
            await msg.reply_text(
                f"**{Emojis.CHECK} Subscription Added Successfully!**\n\n"
                f"👤 **User ID:** `{target_uid_val}`\n"
                f"⏳ **Days Added:** `{days}` days\n"
                f"📅 **New Expiry Date:** `{res['expiry_date']}`"
            )
            try:
                await app.send_message(
                    target_uid_val,
                    f"**{Emojis.SPARKLES} Congratulations!**\n"
                    f"Your KuKuFM subscription has been activated for **{days} days**!\n"
                    f"📅 **Expires on:** `{res['expiry_date']}`\n\n"
                    f"Send `/dl <url>` to start downloading!",
                )
            except Exception:
                pass
            return

        elif step == "removesub_ask_days":
            target_uid_val = state.get("target_user_id")
            USER_STATE.pop(uid, None)

            if text.lower() in ("all", "0"):
                days_to_deduct = None
            elif text.isdigit():
                days_to_deduct = int(text)
            else:
                return await msg.reply_text(f"{Emojis.CROSS} Invalid input. Send a number of days (e.g. `7`) or `all`.")

            success, note = db_remove_subscription(target_uid_val, days_to_deduct)
            if not success:
                return await msg.reply_text(f"{Emojis.CROSS} {note}")

            await msg.reply_text(
                f"**{Emojis.CHECK} Subscription Updated!**\n\n"
                f"👤 **User ID:** `{target_uid_val}`\n"
                f"📄 **Result:** {note}"
            )
            try:
                await app.send_message(
                    target_uid_val,
                    f"**{Emojis.CROSS} Subscription Notice**\n"
                    f"Your subscription was updated by an Admin: {note}",
                )
            except Exception:
                pass
            return

        elif step == "trial_ask_minutes":
            target_uid_val = state.get("target_user_id")
            if not text.isdigit() or int(text) <= 0:
                return await msg.reply_text(f"{Emojis.CROSS} Invalid minutes. Send a positive number (e.g. `10`, `30`, `60`).")
            mins_val = int(text)
            USER_STATE.pop(uid, None)
            res = db_grant_trial_minutes(target_uid_val, minutes=mins_val, added_by=uid)
            await msg.reply_text(
                f"**{Emojis.CHECK} Temporary Trial Granted!**\n\n"
                f"👤 **User ID:** `{target_uid_val}`\n"
                f"⏱ **Duration:** `{res['minutes']}` minutes\n"
                f"📅 **Expires at:** `{res['expiry_date']}`"
            )
            try:
                await app.send_message(
                    target_uid_val,
                    f"**{Emojis.SPARKLES} Trial Access Activated!**\n"
                    f"You have been granted temporary trial access for **{res['minutes']} minutes** (expires at `{res['expiry_date']}`).",
                )
            except Exception:
                pass
            return


    if msg.from_user and getattr(msg.from_user, "is_bot", False):
        return
    is_kuku_link = is_kuku_link_text(text)
    if is_kuku_link and not _has_full_bot_access(uid):
        await send_no_sub_notice(msg.chat.id, reply_to_message_id=msg.id, user_id=uid)
        return

    if is_kuku_link:
        USER_STATE.pop(uid, None)
        return await load_and_show_target(client, msg, text, reply_to_msg_id=msg.id)

    if state and state.get("awaiting_kuku_token") and text:
        state.pop("awaiting_kuku_token", None)
        saved = _save_kuku_token_value(text.lstrip(">").strip())
        return await msg.reply_text(_token_set_reply_text(saved))

    if state and state.get("awaiting_start_photo"):
        photo_mode = state.pop("awaiting_start_photo")
        fid = _extract_photo_file_id_from_msg(msg)
        if fid:
            db_set_setting(f"start_photo_{photo_mode}", fid)
            return await msg.reply_text(f"{Emojis.CHECK} Updated **{photo_mode}** `/start` photo!")

    if state and state.get("awaiting_meta"):
        m_mode = state.get("awaiting_meta")
        if m_mode == "save_all":
            fid = _extract_photo_file_id_from_msg(msg)
            cap_from_photo = (msg.caption or "").strip() if fid else ""
            txt_input = (msg.text or "").strip()
            artist_val = None
            caption_val = cap_from_photo or None
            if txt_input:
                if "|" in txt_input:
                    a_p, c_p = txt_input.split("|", 1)
                    artist_val = a_p.strip() or None
                    caption_val = c_p.strip() or caption_val
                else:
                    artist_val = txt_input
            if fid or artist_val or caption_val:
                state.pop("awaiting_meta", None)
                _save_all_metadata_profile(uid, artist=artist_val, thumb_fid=fid, caption=caption_val)
                return await msg.reply_text(
                    f"{Emojis.CHECK} **Metadata Saved!**\n\n"
                    f"• 🎤 Artist: `{_get_user_artist(uid) or 'Default'}`\n"
                    f"• 🖼 Thumbnail: `{'Custom Saved' if _get_user_thumb(uid) else 'Default'}`\n"
                    f"• 📝 Caption: `{_get_user_caption(uid) or 'Default'}`"
                )
            return await msg.reply_text("Send a photo or text (`Artist | Caption`), or `/cancel`.")

        if m_mode == "thumb":
            fid = _extract_photo_file_id_from_msg(msg)
            if fid:
                state.pop("awaiting_meta", None)
                _set_user_thumb(uid, fid)
                try:
                    (config.TEMP_DIR / f"custom_meta_thumb_{int(uid)}.jpg").unlink(missing_ok=True)
                except Exception:
                    pass
                return await msg.reply_text(f"{Emojis.CHECK} Custom thumbnail updated!")
        elif m_mode == "artist" and text:
            state.pop("awaiting_meta", None)
            _set_user_artist(uid, text)
            _set_show_meta_toggle_db(uid, "artist", True)
            state["meta_artist_on"] = True
            return await msg.reply_text(f"{Emojis.CHECK} Audio artist set to: **{text}** (Artist: ON)")
        elif m_mode == "caption" and text:
            state.pop("awaiting_meta", None)
            _set_user_caption(uid, text)
            return await msg.reply_text(f"{Emojis.CHECK} Custom caption set to:\n`{text}`")
        return await msg.reply_text(f"{Emojis.CROSS} Please send a valid photo image.")

    if state and state.get("awaiting_search_query"):
        USER_STATE.pop(uid, None)
        return await execute_search(msg, text)

    # A plain name / keyword = search it, exactly like a pasted story link opens the story
    # (no /start and no /search needed).
    _busy_prompt = bool(state) and (any(k in state for k in _PENDING_INPUT_KEYS) or state.get("awaiting_ep_range"))
    if (text and not _busy_prompt and not _looks_like_range(text) and len(text) <= 100
            and "://" not in text and not text.startswith("/")):
        USER_STATE.pop(uid, None)
        return await execute_search(msg, text)

    if not state or "kuku" not in state:
        if not _looks_like_range(text):
            return                                   # normal chat text: nothing to do
        if state and any(k in state for k in _PENDING_INPUT_KEYS):
            return                                   # another prompt is open: a number is NOT an episode range
        state = await _recover_last_show(uid)        # bot restarted / session lost -> restore the story
        if not state:
            return await msg.reply_text(
                f"{Emojis.CROSS} Your session expired (the bot was restarted).\n"
                "Open the story again - send its name or link, or use /saved_stories - "
                "then send the episode numbers."
            )

    log.info(f"Received range '{msg.text}' from {uid}")
    kuku: KuKuFM = state["kuku"]
    total = kuku.get_total_episodes()
    picked = parse_range(msg.text, total)

    if not picked:
        return await msg.reply_text(f"{Emojis.CROSS} Invalid range. Use e.g. `1-10`, `all`.")

    mode = state.get("mode", "audio")
    is_fix = state.pop("awaiting_fix_range", False)

    if is_fix:
        for p_idx in picked:
            delete_cached_file(kuku.show_id, p_idx, mode)
        await msg.reply_text(f"{Emojis.REFRESH} Replacing cached episodes **{picked}** with fresh downloads...")
        await run_download_wizard(msg, kuku, picked, mode=mode, force_fresh=True)
    else:
        await run_download_wizard(msg, kuku, picked, mode=mode)



def _get_current_kuku_token_value() -> str:
    try:
        db_tok = (db_get_setting("kuku_refresh_token", "") or "").strip()
        if db_tok:
            return db_tok
    except Exception:
        pass
    return (config.KUKU_REFRESH_TOKEN or "").strip()


def _save_kuku_token_value(tok: str) -> str:
    """Save the NEW token everywhere (database / MongoDB / env / config) and make every running download
    session use it at once. The old token is replaced - it is not kept anywhere."""
    clean = token_expiry.clean_token(tok)
    try:
        token_expiry.record_token_set(clean)      # remember WHEN it was set (before it is overwritten)
    except Exception as e:
        log.debug(f"record_token_set failed: {e}")
    activate_kuku_refresh_token(clean)
    return clean


def _token_set_reply_text(token: str) -> str:
    """Reply after the owner sets a token: expiry / time left are READ from the token itself (its `exp`).
    A token without `exp` (a fake / test word) gets the joke line instead of made-up numbers."""
    head = (
        f"{Emojis.CHECK} **KuKuFM Referral / Refresh Token Updated!**\n\n"
        f"🔑 **Active Token:** `{token}`"
    )
    exp = token_expiry.token_exp_from_jwt(token)
    if not exp:
        return head + "\n\n⏳ He He He Just your Kidding 😂 With Premium users or you want chek Bugs."
    remaining = exp - int(time.time())
    payload = token_expiry.decode_jwt_payload(token) or {}
    lines = [head, ""]
    if payload.get("user_id"):
        lines.append(f"👤 **Token User ID:** `{payload['user_id']}`")
    lines.append(f"⏳ **Expires:** `{token_expiry.fmt_ist(exp)}`")
    if remaining > 0:
        lines.append(f"⌛ **Remaining:** `{token_expiry.fmt_remaining(remaining)}` _(read from the token)_")
        lines.append("🔔 I will remind you here 24 hours before it expires.")
    else:
        lines.append("🔴 **This token is already EXPIRED.** Please set a fresh one.")
    lines.append("✅ Saved and used instantly for all downloads (old token removed).")
    return "\n".join(lines)


def _token_expiry_footer(token: str) -> str:
    """Two extra lines (expiry in IST + time left) for the 'token updated' replies."""
    try:
        info = token_expiry.get_expiry_info(token)
        if not info:
            return ""
        src = "token `exp`" if info["source"] == "token" else "set time + 15 days"
        return (
            f"\n\n⏳ **Expires:** `{token_expiry.fmt_ist(info['exp'])}`\n"
            f"⌛ **Remaining:** `{token_expiry.fmt_remaining(info['remaining'])}` _(from {src})_\n"
            f"🔔 I will remind you here 24 hours before it expires."
        )
    except Exception:
        return ""


def _build_token_status_text(info: dict) -> str:
    src = ("Read from the token itself (`exp` field)" if info["source"] == "token"
           else "Calculated: time the token was set + 15 days (token has no `exp`)")
    remind_at = info["exp"] - token_expiry.REMIND_BEFORE_SECONDS
    if info["expired"]:
        state_line = "🔴 **Status:** EXPIRED — please set a new token with `/set_kuku_referral_token`."
    elif info["remaining"] <= token_expiry.REMIND_BEFORE_SECONDS:
        state_line = "🟠 **Status:** Expiring within 24 hours!"
    else:
        state_line = "🟢 **Status:** Active"
    set_line = (f"🕒 **Token set at:** `{token_expiry.fmt_ist(info['set_at'])}`\n" if info.get("set_at") else "")
    if info["expired"] or info["remaining"] <= token_expiry.REMIND_BEFORE_SECONDS:
        remind_line = ("🔔 **24h reminder:** already sent / due now"
                       if token_expiry.reminder_already_sent(info["exp"]) or info["remaining"] <= token_expiry.REMIND_BEFORE_SECONDS
                       else "")
    else:
        remind_line = f"🔔 **Auto reminder at:** `{token_expiry.fmt_ist(remind_at)}` (24 hours before expiry)"
    return (
        "🔑 **KuKuFM Token — Expiry Status**\n\n"
        f"🔐 **Current token:**\n`{info['token']}`\n\n"
        f"{state_line}\n"
        f"📅 **Now (IST):** `{token_expiry.now_ist_str()}`\n"
        f"{set_line}"
        f"⏳ **Expires on:** `{token_expiry.fmt_ist(info['exp'])}`\n"
        f"⌛ **Time left:** `{token_expiry.fmt_remaining(info['remaining'])}`\n"
        f"🧮 **Source:** {src}\n"
        f"{remind_line}\n\n"
        "ℹ️ I will also message you here automatically when only 24 hours are left. "
        "Update the token with `/set_kuku_referral_token`."
    )


@app.on_message(filters.command("remindexpiry") & filters.private)
@owner_only
async def cmd_remindexpiry(_, msg: Message):
    info = await asyncio.to_thread(token_expiry.get_expiry_info)
    if not info:
        return await msg.reply_text(
            f"{Emojis.CROSS} No KuKuFM token is set yet.\n"
            "Set one with `/set_kuku_referral_token <token>` and I will track its expiry."
        )
    await msg.reply_text(_build_token_status_text(info))


async def _check_kuku_token_expiry_once() -> None:
    owner_id = int(config.OWNER_ID or 0)
    if not owner_id:
        return
    info = await asyncio.to_thread(token_expiry.get_expiry_info)
    if not info:
        return
    exp, remaining = info["exp"], info["remaining"]

    if remaining <= 0:
        if token_expiry.expired_notice_already_sent(exp):
            return
        await app.send_message(
            owner_id,
            "🔴 **KuKuFM token has EXPIRED!**\n\n"
            f"🔐 **Expired token:**\n`{info['token']}`\n\n"
            f"📅 **It expired on:** `{token_expiry.fmt_ist(exp)}`\n\n"
            "Please set a fresh one using `/set_kuku_referral_token`. Thanks, Owner 😘",
        )
        token_expiry.mark_expired_notice_sent(exp)
        return

    if remaining <= token_expiry.REMIND_BEFORE_SECONDS and not token_expiry.reminder_already_sent(exp):
        await app.send_message(
            owner_id,
            "⏰ **KuKuFM Token Expiry Reminder**\n\n"
            "Here is the old token and it will expire in the next 24 hours.\n\n"
            f"🔐 **Token:**\n`{info['token']}`\n\n"
            f"⏳ **Expires on:** `{token_expiry.fmt_ist(exp)}`\n"
            f"⌛ **Remaining:** `{token_expiry.fmt_remaining(remaining)}`\n"
            f"📅 **Now (IST):** `{token_expiry.now_ist_str()}`\n\n"
            "You can update it using `/set_kuku_referral_token`. Thanks, Owner 😘",
        )
        token_expiry.mark_reminder_sent(exp)


async def _kuku_token_expiry_watcher() -> None:
    """Background loop: checks the token expiry every minute, DMs the owner 24h before."""
    await asyncio.sleep(15)
    while True:
        try:
            await _check_kuku_token_expiry_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"Token expiry check failed: {e}")
        await asyncio.sleep(60)


_BG_TASKS: list = []


@app.on_message(filters.command("id") & filters.private)
async def cmd_id(_, msg: Message):
    """Everybody (normal + premium users) can see their own Telegram user ID."""
    user = msg.from_user
    if not user:
        return
    await msg.reply_text(
        "🆔 **Your Telegram User ID**\n\n"
        f"`{user.id}`\n\n"
        "👆 Tap the number to copy it."
    )


@app.on_message(filters.command("set_kuku_referral_token") & filters.private)
@admin_only
async def cmd_set_kuku_referral_token(_, msg: Message):
    uid = msg.from_user.id
    raw = (msg.text or "").strip()
    parts = raw.split(maxsplit=1)
    token_arg = parts[1].strip().lstrip(">").strip() if len(parts) >= 2 else ""
    if not token_arg:
        USER_STATE[uid] = {"awaiting_kuku_token": True}
        return await msg.reply_text(
            "**Usage:** `/set_kuku_referral_token <token>`\n"
            "Send the new KuKuFM refresh/referral token now, or `/cancel`."
        )
    saved = _save_kuku_token_value(token_arg)
    await msg.reply_text(_token_set_reply_text(saved))


@app.on_message(filters.command("view_kuku_fm_referral_token") & filters.private)
@admin_only
async def cmd_view_kuku_fm_referral_token(_, msg: Message):
    cur_tok = _get_current_kuku_token_value()
    if not cur_tok:
        return await msg.reply_text(f"{Emojis.CROSS} No KuKuFM referral/refresh token is currently set.")
    await msg.reply_text(
        f"🔑 **Current KuKuFM Referral / Refresh Token**\n\n"
        f"`{cur_tok}`"
    )


@app.on_message(filters.command("stats") & filters.private)
@owner_only
async def cmd_stats(_, msg: Message):
    await msg.reply_text(
        f"**{Emojis.STATS} Bot Stats**\n\n"
        f"{Emojis.CROWN} Owner ID: `{config.OWNER_ID}`\n"
        f"{Emojis.USERS} Authorized users: `{len(config.AUTH_USERS)}`\n"
        f"{Emojis.FOLDER} Download dir: `{config.DOWNLOAD_DIR}`\n"
        f"{Emojis.MUSIC} Format: `{config.AUDIO_FORMAT}` @ `{config.AUDIO_BITRATE}`\n"
        f"{Emojis.GLOBE} Default Language: `{config.KUKU_LANG}`\n"
        f"{Emojis.REFRESH} Active sessions: `{len(USER_STATE)}`\n"
        f"{Emojis.KEY} Refresh token: `{_get_current_kuku_token_value()[:20]}...`"
    )


@app.on_message(filters.command("users") & filters.private)
@owner_only
async def cmd_users(_, msg: Message):
    if not config.AUTH_USERS:
        return await msg.reply_text("No authorized users.")
    lines = "\n".join(f"• `{uid}`" for uid in config.AUTH_USERS)
    await msg.reply_text(f"**{Emojis.USERS} Authorized Users ({len(config.AUTH_USERS)})**\n\n{lines}")


@app.on_message(filters.command("adduser") & filters.private)
@owner_only
async def cmd_adduser(_, msg: Message):
    parts = msg.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        return await msg.reply_text("Usage: `/adduser <telegram_user_id>`")

    uid = int(parts[1].strip())
    if uid == config.OWNER_ID:
        return await msg.reply_text(f"{Emojis.STAR} This is the owner ID.")
    if uid in config.AUTH_USERS:
        return await msg.reply_text(f"{Emojis.STAR} `{uid}` is already authorized.")

    config.AUTH_USERS.append(uid)
    await msg.reply_text(f"{Emojis.CHECK} Added `{uid}` to authorized users.")


@app.on_message(filters.command("removeuser") & filters.private)
@owner_only
async def cmd_removeuser(_, msg: Message):
    parts = msg.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        return await msg.reply_text("Usage: `/removeuser <telegram_user_id>`")

    uid = int(parts[1].strip())
    if uid not in config.AUTH_USERS:
        return await msg.reply_text(f"{Emojis.CROSS} `{uid}` is not in the list.")

    config.AUTH_USERS.remove(uid)
    await msg.reply_text(f"{Emojis.CHECK} Removed `{uid}` from authorized users.")


def _broadcast_recipients() -> list:
    """Everybody the bot knows: owner, admins, subscribers, trial users and /adduser users."""
    ids = {int(config.OWNER_ID)}
    for getter, key in ((db_list_admins, "user_id"), (db_list_subscriptions, "user_id"), (db_list_trials, "user_id")):
        try:
            for row in getter() or []:
                if row.get(key):
                    ids.add(int(row[key]))
        except Exception as e:
            log.warning(f"broadcast: could not read {getter.__name__}: {e}")
    ids.update(int(u) for u in config.AUTH_USERS)
    return sorted(ids)


_BROADCAST_BLOCKED = ("UserIsBlocked", "InputUserDeactivated", "UserDeactivated", "UserDeactivatedBan",
                      "PeerIdInvalid", "ChatWriteForbidden", "BotMethodInvalid")


async def _broadcast_one(client: Client, uid: int, text: str, source: Optional[Message]) -> str:
    """'sent' | 'blocked' | 'failed' for one recipient (FloodWait is waited out, then retried)."""
    for attempt in range(3):
        try:
            if source is not None:
                await client.copy_message(uid, source.chat.id, source.id)      # any media, caption, premium emoji
            else:
                try:
                    await client.send_message(uid, text)
                except FloodWait:
                    raise
                except Exception as e_fmt:
                    if type(e_fmt).__name__ in _BROADCAST_BLOCKED:
                        raise
                    await client.send_message(uid, text, parse_mode=None)       # markup was not valid: send as typed
            return "sent"
        except FloodWait as e:
            await asyncio.sleep(int(getattr(e, "value", 5)) + 1)
        except Exception as e:
            if type(e).__name__ in _BROADCAST_BLOCKED:
                return "blocked"
            log.warning(f"broadcast to {uid} failed: {type(e).__name__}: {e}")
            return "failed"
    return "failed"


async def _run_broadcast(client: Client, msg: Message) -> None:
    text = _command_args_keep_emoji(msg)               # premium emoji kept exactly
    source = msg.reply_to_message if (not text and msg.reply_to_message) else None
    if not text and source is None:
        return await msg.reply_text(
            "Usage:\n/broadcast your message here\n\n"
            "or reply to any message (text, photo, video, file ...) with /broadcast to send exactly that message.",
            parse_mode=None,
        )

    recipients = _broadcast_recipients()
    status = await msg.reply_text(f"{Emojis.SPARKLES} Broadcasting to {len(recipients)} users...")
    counts = {"sent": 0, "blocked": 0, "failed": 0}
    for i, uid in enumerate(recipients, 1):
        counts[await _broadcast_one(client, uid, text, source)] += 1
        await asyncio.sleep(0.05)                      # stay far below Telegram's flood limits
        if i % 25 == 0 and i < len(recipients):
            await safe_edit(status, f"{Emojis.SPARKLES} Broadcasting... {i}/{len(recipients)}")

    await safe_edit(
        status,
        f"{Emojis.SPARKLES} **Broadcast complete**\n\n"
        f"{Emojis.CHECK} Sent: `{counts['sent']}`\n"
        f"🚫 Blocked / deleted: `{counts['blocked']}`\n"
        f"{Emojis.CROSS} Failed: `{counts['failed']}`",
    )


@app.on_message(filters.command("broadcast") & filters.private)
@owner_only
async def cmd_broadcast(client: Client, msg: Message):
    log.info(f"/broadcast from {msg.from_user.id}")
    try:
        await _run_broadcast(client, msg)
    except Exception as e:                              # never fail silently
        log.exception("broadcast failed")
        try:
            await msg.reply_text(f"{Emojis.CROSS} Broadcast failed: {type(e).__name__}: {e}", parse_mode=None)
        except Exception:
            pass


def get_admin_panel_markup(is_owner_user: bool) -> InlineKeyboardMarkup:
    B = premium_emoji.btn            # B(text, callback_data=..., style="success"|"danger"|"primary")
    buttons = [
        [
            B("➕ Add Sub", callback_data="admin_prompt:addsub", style="success"),
            B("➖ Remove Sub", callback_data="admin_prompt:removesub", style="danger"),
        ],
        [
            B("📜 Active Subs", callback_data="admin_view:subs", style="primary"),
            B("🔍 Check Sub", callback_data="admin_prompt:subinfo", style="primary"),
        ],
    ]
    if is_owner_user:
        buttons.append([
            B("👑 Add Admin", callback_data="admin_prompt:addadmin", style="success"),
            B("❌ Remove Admin", callback_data="admin_prompt:removeadmin", style="danger"),
        ])
        buttons.append([
            B("👥 Admins List", callback_data="admin_view:admins", style="primary"),
            B("📊 System Stats", callback_data="admin_view:stats", style="primary"),
        ])
    buttons.append([
        B("🔄 Refresh", callback_data="admin_view:panel", style="success"),
        B("❌ Close", callback_data="admin_close", style="danger"),
    ])
    return InlineKeyboardMarkup(buttons)


def build_admin_panel_text(user_id: int) -> str:
    subs = db_list_subscriptions()
    active_subs = [s for s in subs if s["is_active"]]
    admins = db_list_admins()
    total_users = db_get_registered_users_count()
    role_str = f"{Emojis.CROWN} Owner" if is_owner(user_id) else f"{Emojis.STAR} Admin"

    owner_section = ""
    if is_owner(user_id):
        owner_section = (
            "\n**👑 Owner Commands (With Usage):**\n"
            "• `/stats` — View bot statistics & configuration\n"
            "• `/users` — List authorized users\n"
            "• `/adduser <user_id>` — Authorize a user ID\n"
            "• `/removeuser <user_id>` — Remove an authorized user ID\n"
            "• `/broadcast <message>` — Broadcast a message to users\n"
            "• `/addadmin <user_id>` — Promote a user ID to Admin\n"
            "• `/removeadmin <user_id>` — Remove Admin role from a user ID\n"
            "• `/admins` — List Owner and all Admins\n"
        )

    return (
        f"**{Emojis.KEY} KUKU STORY — Admin Panel**\n\n"
        f"**Your Role:** {role_str}\n"
        f"**Total Registered Users:** `{total_users}`\n"
        f"**Owner ID:** `{config.OWNER_ID}`\n"
        f"**Total Admins:** `{len(admins)}`\n"
        f"**Active Subscribers:** `{len(active_subs)}`\n\n"
        "**👤 User & General Commands (Line by Line with Usage):**\n"
        "• `/start` — Start bot & show menu/buttons\n"
        "• `/search <query>` (or `/s <query>`) — Search KuKuFM stories\n"
        "• `/dl <kukufm_url_or_slug>` — Download episodes (or paste a KuKuFM link directly)\n"
        "• `/lang` (or `/language` or `/lang <code|all>`) — Select or set story language filter\n"
        "• `/fix <range>` — Re-download & replace cached episodes (e.g., `/fix 1-5` or `/fix all`)\n"
        "• `/mysub` — Check your active subscription, trial & plan details\n"
        "• `/trial` (or `/trialinfo`) — View free trial status/details\n"
        "• `/saved_stories` (or `/saves`) — View your saved stories list\n"
        "• `/set_save` *(reply to photo or send photo)* — Save custom cover/save image\n"
        "• `/metadata` — Open audio metadata settings panel\n"
        "• `/set_artist <name>` (or `/setartist <name>`) — Set custom audio artist tag\n"
        "• `/remove_artist` — Reset audio artist tag to default (Story Name)\n"
        "• `/set_thumb` *(reply to photo or send photo)* — Set custom audio thumbnail\n"
        "• `/remove_thumb` — Remove custom audio thumbnail\n"
        "• `/set_caption <text>` — Set custom audio caption template\n"
        "• `/remove_caption` — Reset audio caption to default (Episode Title)\n"
        "• `/cancel` — Cancel current action or stop active download\n"
        "• `/help` — Show download guide & usage help\n"
        "• `/id` — Show your Telegram user ID (tap to copy)\n"
        "• `/resume` — Continue your paused stories (pause with the ⏸ button)\n"
        "• `/whoami` — Show your account, ID, role & subscription status\n\n"
        "🛠️ **Admin Commands (Line by Line with Usage):**\n"
        "• `/admin` — Open this Admin Dashboard panel\n"
        "• `/cmk` (or `/custom_message_keyboard`) — Customize Normal & Premium Start buttons, colors & layout\n"
        "• `/preset_premium_6` (or `/setprem6`) — Apply the 6-button / Premium Start preset & text\n"
        "• `/setstartnormal <text>` — Set custom `/start` message text for Normal users\n"
        "• `/setstartpremium <text>` — Set custom `/start` message text for Premium users\n"
        "• `/setphotonormal` *(reply to photo or send photo)* — Set `/start` photo for Normal users\n"
        "• `/setphotopremium` *(reply to photo or send photo)* — Set `/start` photo for Premium users\n"
        "• `/addbtn [normal|premium] <green|blue|red> <Text> | <URL or /command>` — Add a custom `/start` button\n"
        "• `/clearbtn [normal|premium|all]` — Clear custom `/start` buttons & photos\n"
        "• `/addpremium <user_id> <days> [scope]` (or `/addsub`) — Grant premium subscription (`all` or language)\n"
        "• `/removesub <user_id> [days]` — Remove or reduce a user's subscription\n"
        "• `/subinfo <user_id>` — Check a user's subscription details\n"
        "• `/subs` — List all active subscriptions\n"
        "• `/setpremium <info_text>` — Set custom premium plan info text\n"
        "• `/trial <user_id> <minutes>` — Grant temporary trial access to a user\n"
        "• `/settrial <episodes> <hours>` — Configure free trial episode & duration limits\n"
        "• `/resettrial <user_id>` — Reset a user's free trial\n"
        "• `/shortcut` (or `/shortcuts`) — View saved text shortcuts\n"
        "• `/setshortcut <name> <target>` — Create or update a shortcut\n"
        "• `/delshortcut <name>` — Delete a shortcut\n"
        "• `/set_kuku_referral_token <token>` — Update KuKuFM refresh token\n"
        "• `/view_kuku_fm_referral_token` — View current KuKuFM refresh token\n"
        "• `/remindexpiry` — **(Owner only)** Token expiry status + auto reminder 24h before\n"
        "• `/approval <user_id>` — Exempt a user from joining the required channels (`/unapproval <user_id>` removes it)\n"
        "• `/forcesub` — **(Owner only)** Force-subscribe status & on/off  •  `/addfsub <chat_id> <title> [link]`  •  `/delfsub <chat_id>`\n"
        + owner_section
    )


@app.on_message(filters.command("admin") & filters.private)
@admin_only
async def cmd_admin(_, msg: Message):
    is_owner_user = is_owner(msg.from_user.id)
    text = build_admin_panel_text(msg.from_user.id)
    markup = get_admin_panel_markup(is_owner_user)
    await msg.reply_text(text, reply_markup=markup)



@app.on_message(filters.private, group=-3)
async def _guard_normal_user_messages(_, msg: Message):
    uid = msg.from_user.id if msg.from_user else 0
    if not uid or _has_full_bot_access(uid):
        msg.continue_propagation()
        return

    text = (msg.text or "").strip()
    if text:
        first_token = text.split()[0].lower()
        cmd = first_token.split("@")[0] if first_token.startswith("/") else ""
        if cmd in ("/start", "/id", "/whoami"):
            msg.continue_propagation()
            return

    # Block all other commands, text, photos, documents, etc. for normal users
    await send_no_sub_notice(
        msg.chat.id,
        reply_to_message_id=msg.id,
        user_id=uid,
    )
    msg.stop_propagation()


@app.on_callback_query(group=-1)
async def _guard_normal_user_callbacks(_, query: CallbackQuery):
    uid = query.from_user.id
    data_str = query.data or ""
    if data_str.startswith(("meta_act:", "admin_", "set_lang:", "start_cmd:", "start_btn_type:", "start_btn_mode:", "cmk_")):
        query.continue_propagation()
        return
    if _has_full_bot_access(uid):
        query.continue_propagation()
        return
    try:
        await query.answer()
    except Exception:
        pass
    await send_no_sub_notice(query.message.chat.id if query.message else uid, user_id=uid)
    query.stop_propagation()


@app.on_callback_query(filters.regex(r"^admin_view:(panel|subs|admins|stats)$"))
async def cb_admin_view(_, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Access denied.", show_alert=True)

    action = query.matches[0].group(1)
    is_owner_user = is_owner(uid)

    if action == "panel":
        text = build_admin_panel_text(uid)
        markup = get_admin_panel_markup(is_owner_user)
        try:
            await query.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass
        return await query.answer()

    elif action == "subs":
        subs = db_list_subscriptions()
        active = [s for s in subs if s["is_active"]]
        if not active:
            msg_text = f"**{Emojis.DIAMOND} Active Subscriptions (0)**\n\nNo active subscribers found."
        else:
            lines = []
            seen_uids = set()
            for s in active:
                u_id = s["user_id"]
                if u_id in seen_uids:
                    continue
                seen_uids.add(u_id)
                u_scopes = db_get_active_subscriptions(u_id)
                if u_scopes:
                    sc_parts = ", ".join(f"{x['scope'].upper()} ({x['remaining_days']}d)" for x in u_scopes)
                    lines.append(f"• `{u_id}` — **{sc_parts}**")
                else:
                    lines.append(f"• `{u_id}` — **{s['remaining_days']} days left** (Expires: {s['expiry_date']})")
                if len(lines) >= 30:
                    break
            msg_text = f"**{Emojis.DIAMOND} Active Subscriptions ({len(active)})**\n\n" + "\n".join(lines)
            if len(active) > 30:
                msg_text += f"\n\n...and {len(active)-30} more."

        markup = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Panel", callback_data="admin_view:panel")]])
        try:
            await query.message.edit_text(msg_text, reply_markup=markup)
        except Exception:
            pass
        return await query.answer()

    elif action == "admins":
        if not is_owner_user:
            return await query.answer("Owner only action.", show_alert=True)
        admins = db_list_admins()
        lines = [f"• `{config.OWNER_ID}` — {Emojis.CROWN} Owner"]
        for a in admins:
            added_date = time.strftime("%Y-%m-%d", time.localtime(a["added_at"]))
            lines.append(f"• `{a['user_id']}` — {Emojis.STAR} Admin (Added: {added_date})")
        msg_text = f"**{Emojis.USERS} Bot Administrators ({len(admins)+1})**\n\n" + "\n".join(lines)
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Panel", callback_data="admin_view:panel")]])
        try:
            await query.message.edit_text(msg_text, reply_markup=markup)
        except Exception:
            pass
        return await query.answer()

    elif action == "stats":
        if not is_owner_user:
            return await query.answer("Owner only action.", show_alert=True)
        subs = db_list_subscriptions()
        active_subs = [s for s in subs if s["is_active"]]
        admins = db_list_admins()
        msg_text = (
            f"**{Emojis.STATS} Bot Statistics**\n\n"
            f"{Emojis.CROWN} Owner: `{config.OWNER_ID}`\n"
            f"{Emojis.STAR} Admins: `{len(admins)}`\n"
            f"{Emojis.DIAMOND} Active Subscribers: `{len(active_subs)}`\n"
            f"{Emojis.FOLDER} Download Directory: `{config.DOWNLOAD_DIR}`\n"
            f"{Emojis.MUSIC} Audio Format: `{config.AUDIO_FORMAT}` @ `{config.AUDIO_BITRATE}`\n"
            f"{Emojis.GLOBE} Language Mode: `{config.KUKU_LANG}`\n"
            f"{Emojis.REFRESH} Active In-Memory Sessions: `{len(USER_STATE)}`\n"
            f"{Emojis.KEY} KuKu Session Token: `{_get_current_kuku_token_value()[:20]}...`"
        )
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Panel", callback_data="admin_view:panel")]])
        try:
            await query.message.edit_text(msg_text, reply_markup=markup)
        except Exception:
            pass
        return await query.answer()


@app.on_callback_query(filters.regex(r"^admin_prompt:(addsub|removesub|subinfo|addadmin|removeadmin)$"))
async def cb_admin_prompt(_, query: CallbackQuery):
    uid = query.from_user.id
    if not is_admin(uid):
        return await query.answer("Access denied.", show_alert=True)

    action = query.matches[0].group(1)
    if action in ("addadmin", "removeadmin") and not is_owner(uid):
        return await query.answer("Owner only action.", show_alert=True)

    USER_STATE[uid] = {
        "admin_step": f"{action}_ask_user_id",
        "action": action,
    }

    titles = {
        "addsub": f"{Emojis.DIAMOND} **Add Subscription**",
        "removesub": f"{Emojis.CROSS} **Remove / Deduct Subscription**",
        "subinfo": f"{Emojis.STAR} **Check Subscription Info**",
        "addadmin": f"{Emojis.CROWN} **Promote Admin**",
        "removeadmin": f"{Emojis.CROSS} **Demote Admin**",
    }

    cancel_markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ Cancel / Back", callback_data="admin_view:panel")]
    ])

    prompt_text = (
        f"{titles[action]}\n\n"
        f"👉 **Please send the User's Telegram ID:**\n"
        f"(You can forward a message from the user or type their numeric ID)"
    )

    try:
        await query.message.edit_text(prompt_text, reply_markup=cancel_markup)
    except Exception:
        pass
    return await query.answer()


@app.on_callback_query(filters.regex(r"^admin_close$"))
async def cb_admin_close(_, query: CallbackQuery):
    try:
        await query.message.delete()
    except Exception:
        pass
    return await query.answer("Panel closed.")


@app.on_message(filters.command(["addpremium", "addsub"]) & filters.private)
@admin_only
async def cmd_addsub(_, msg: Message):
    parts = (msg.text or "").split()
    cmd_name = parts[0].lstrip("/").lower() if parts else "addpremium"
    if len(parts) < 3 or not parts[1].strip().isdigit() or not parts[2].strip().isdigit():
        return await msg.reply_text(
            f"**Usage:** `/{cmd_name} <user_id> <days> [language]`\n"
            f"**Example:** `/{cmd_name} 123456789 30 tamil`"
        )

    target_uid = int(parts[1].strip())
    days = int(parts[2].strip())
    lang_scope = parts[3].strip().lower() if len(parts) >= 4 and parts[3].strip() else None
    if days <= 0:
        return await msg.reply_text(f"{Emojis.CROSS} Days must be greater than 0.")

    res = db_add_subscription_scope(target_uid, days, added_by=msg.from_user.id, language=lang_scope)
    all_scopes = [s["scope"].upper() for s in db_get_active_subscriptions(target_uid)]
    scopes_str = ", ".join(all_scopes) if all_scopes else (lang_scope or "ALL").upper()
    lang_line = f"🌐 **Active Scopes:** `{scopes_str}`\n"
    await msg.reply_text(
        f"**{Emojis.CHECK} Premium Subscription Added Successfully!**\n\n"
        f"👤 **User ID:** `{target_uid}`\n"
        f"⏳ **Days Added:** `{days}` days\n"
        f"{lang_line}"
        f"📅 **New Expiry Date:** `{res['expiry_date']}`"
    )
    try:
        await app.send_message(
            target_uid,
            f"**{Emojis.SPARKLES} Congratulations!**\n"
            f"Your KuKuFM Premium access has been activated for **{days} days**!\n"
            f"{lang_line}"
            f"📅 **Expires on:** `{res['expiry_date']}`\n\n"
            f"Send `/dl <url>` to start downloading!",
        )
    except Exception:
        pass


@app.on_message(filters.command("removesub") & filters.private)
@admin_only
async def cmd_removesub(_, msg: Message):
    parts = msg.text.split()
    if len(parts) < 2 or not parts[1].strip().isdigit():
        return await msg.reply_text(
            f"**Usage:** `/removesub <user_id> [days]`\n\n"
            f"• `/removesub 123456789` — Remove entire subscription\n"
            f"• `/removesub 123456789 5` — Deduct 5 days from subscription"
        )

    target_uid = int(parts[1].strip())
    days_to_remove = int(parts[2].strip()) if len(parts) >= 3 and parts[2].strip().isdigit() else None

    success, note = db_remove_subscription(target_uid, days_to_remove)
    if not success:
        return await msg.reply_text(f"{Emojis.CROSS} {note}")

    await msg.reply_text(
        f"**{Emojis.CHECK} Subscription Updated!**\n\n"
        f"👤 **User ID:** `{target_uid}`\n"
        f"📄 **Result:** {note}"
    )
    try:
        await app.send_message(
            target_uid,
            f"**{Emojis.CROSS} Subscription Notice**\n"
            f"Your subscription was updated by an Admin: {note}",
        )
    except Exception:
        pass


@app.on_message(filters.command("subinfo") & filters.private)
@admin_only
async def cmd_subinfo(_, msg: Message):
    parts = msg.text.split()
    if len(parts) < 2 or not parts[1].strip().isdigit():
        return await msg.reply_text("Usage: `/subinfo <user_id>`")

    target_uid = int(parts[1].strip())
    sub = db_get_subscription(target_uid)

    if not sub:
        return await msg.reply_text(f"{Emojis.CROSS} No subscription record found for `{target_uid}`.")

    status_str = f"Active {Emojis.CHECK}" if sub["is_active"] else f"Expired {Emojis.CROSS}"
    await msg.reply_text(
        f"**{Emojis.DIAMOND} Subscription Details**\n\n"
        f"👤 **User ID:** `{target_uid}`\n"
        f"📊 **Status:** {status_str}\n"
        f"⏳ **Remaining Days:** `{sub['remaining_days']}` days\n"
        f"📅 **Expiry Date:** `{sub['expiry_date']}`\n"
        f"👑 **Added By:** `{sub['added_by']}`"
    )


@app.on_message(filters.command("subs") & filters.private)
@admin_only
async def cmd_subs(_, msg: Message):
    subs = db_list_subscriptions()
    active = [s for s in subs if s["is_active"]]
    if not active:
        return await msg.reply_text(f"{Emojis.CROSS} No active subscribers.")

    lines = [f"**{Emojis.DIAMOND} Active Subscriptions ({len(active)})**\n"]
    for s in active[:30]:
        lines.append(f"• `{s['user_id']}` — **{s['remaining_days']}d left** (`{s['expiry_date']}`)")
    if len(active) > 30:
        lines.append(f"\n...and {len(active)-30} more.")

    await msg.reply_text("\n".join(lines))


@app.on_message(filters.command("addadmin") & filters.private)
@owner_only
async def cmd_addadmin(_, msg: Message):
    parts = msg.text.split()
    if len(parts) < 2 or not parts[1].strip().isdigit():
        return await msg.reply_text("Usage: `/addadmin <telegram_user_id>`")

    target_uid = int(parts[1].strip())
    if target_uid == config.OWNER_ID:
        return await msg.reply_text(f"{Emojis.STAR} That is the Owner ID.")
    if is_admin(target_uid):
        return await msg.reply_text(f"{Emojis.STAR} `{target_uid}` is already an Admin.")

    db_add_admin(target_uid, added_by=msg.from_user.id)
    await msg.reply_text(f"{Emojis.CHECK} Successfully promoted `{target_uid}` to **Admin**!")
    try:
        await app.send_message(
            target_uid,
            f"**{Emojis.STAR} Congratulations!**\n"
            f"You have been promoted to **Admin** on KUKU STORY Bot!\n"
            f"Use `/admin` to access the admin dashboard.",
        )
    except Exception:
        pass


@app.on_message(filters.command("removeadmin") & filters.private)
@owner_only
async def cmd_removeadmin(_, msg: Message):
    parts = msg.text.split()
    if len(parts) < 2 or not parts[1].strip().isdigit():
        return await msg.reply_text("Usage: `/removeadmin <telegram_user_id>`")

    target_uid = int(parts[1].strip())
    if target_uid == config.OWNER_ID:
        return await msg.reply_text(f"{Emojis.CROSS} Cannot remove Owner.")

    deleted = db_remove_admin(target_uid)
    if not deleted:
        return await msg.reply_text(f"{Emojis.CROSS} `{target_uid}` is not an admin.")

    await msg.reply_text(f"{Emojis.CHECK} Successfully demoted `{target_uid}` from Admin.")
    try:
        await app.send_message(
            target_uid,
            f"{Emojis.CROSS} You are no longer an Admin on KUKU STORY Bot.",
        )
    except Exception:
        pass


@app.on_message(filters.command("admins") & filters.private)
@owner_only
async def cmd_admins(_, msg: Message):
    admins = db_list_admins()
    lines = [f"• `{config.OWNER_ID}` — {Emojis.CROWN} Owner"]
    for a in admins:
        added_date = time.strftime("%Y-%m-%d %H:%M", time.localtime(a["added_at"]))
        lines.append(f"• `{a['user_id']}` — {Emojis.STAR} Admin (Added: {added_date})")

    await msg.reply_text(f"**{Emojis.USERS} Bot Administrators ({len(admins)+1})**\n\n" + "\n".join(lines))


async def run_download_wizard(msg: Message, kuku: KuKuFM, indices: list, mode: str = "audio",
                              force_fresh: bool = False, resume_run: bool = False):
    """Runs one download batch. Registers the run so /cancel, the Cancel button and the Pause button
    can stop it immediately (ffmpeg is killed, a running upload is aborted)."""
    uid = msg.from_user.id
    # Force subscribe: re-check the required channels right before EVERY download (no cache)
    if not await forcesub.ensure_joined(app, uid, msg.chat.id, msg.from_user):
        return
    ev = threading.Event()
    kuku.cancel_event = ev
    ACTIVE_DOWNLOAD_EVENTS.setdefault(uid, set()).add(ev)
    _ACTIVE_COUNT[uid] = _ACTIVE_COUNT.get(uid, 0) + 1
    ACTIVE_DOWNLOAD_RUNNING.add(uid)
    try:
        return await _run_download_wizard_impl(msg, kuku, indices, mode=mode, force_fresh=force_fresh,
                                               resume_run=resume_run)
    finally:
        evs = ACTIVE_DOWNLOAD_EVENTS.get(uid)
        if evs is not None:
            evs.discard(ev)
            if not evs:
                ACTIVE_DOWNLOAD_EVENTS.pop(uid, None)
        _ACTIVE_COUNT[uid] = max(0, _ACTIVE_COUNT.get(uid, 1) - 1)
        if not _ACTIVE_COUNT[uid]:
            _ACTIVE_COUNT.pop(uid, None)
            ACTIVE_DOWNLOAD_RUNNING.discard(uid)
            ACTIVE_DOWNLOAD_PAUSE.discard(uid)


async def _run_download_wizard_impl(msg: Message, kuku: KuKuFM, indices: list, mode: str = "audio",
                                    force_fresh: bool = False, resume_run: bool = False):
    uid = msg.from_user.id
    is_trial_only = False
    if not is_owner(uid) and not is_admin(uid) and uid not in config.AUTH_USERS:
        _is_priv_user = False
        try:
            _has_acc_u, _ = db_check_user_access(uid)
            _is_priv_user = bool(
                is_owner(uid)
                or is_admin(uid)
                or (uid in config.AUTH_USERS)
                or _has_acc_u
                or str(uid) == str(config.OWNER_ID).strip()
            )
        except Exception:
            _is_priv_user = bool(is_owner(uid) or is_admin(uid) or (uid in config.AUTH_USERS))

        active_subs = db_get_active_subscriptions(uid)
        show_lang = (kuku.get_language() or "").strip().lower()
        allowed_by_sub = bool(_is_priv_user)
        if not allowed_by_sub and active_subs:
            scopes = [s["scope"] for s in active_subs]
            if "all" in scopes:
                allowed_by_sub = True
            elif show_lang and show_lang in scopes:
                allowed_by_sub = True
            elif not show_lang:
                allowed_by_sub = True
            else:
                await send_no_sub_notice(msg.chat.id, reply_to_message_id=msg.id, user_id=msg.from_user.id if msg.from_user else msg.chat.id)
                return
        if not allowed_by_sub:
            trial = db_get_trial(uid)
            if not (trial and trial["is_active"]):
                await send_no_sub_notice(msg.chat.id, reply_to_message_id=msg.id, user_id=msg.from_user.id if msg.from_user else msg.chat.id)
                return
            is_trial_only = True
            ep_rem = trial["episodes_remaining"]
            if len(indices) > ep_rem:
                indices = indices[:ep_rem]
                await msg.reply_text(
                    f"🎁 **Free Trial Limit:** You have **{ep_rem}** trial episode(s) remaining. "
                    f"Downloading `{indices}` now."
                )

    total = kuku.get_total_episodes()
    show_dir = config.DOWNLOAD_DIR / f"{safe_show_id(kuku.show_id)} - {sanitize_filename(kuku.title, max_bytes=100)}"
    show_dir.mkdir(parents=True, exist_ok=True)

    fmt = "mp4 (video)" if mode == "video" else kuku.audio_format
    action_type = "Re-downloading (Fresh)" if force_fresh else "Starting download"
    overall_txt = (
        f"{Emojis.ROCKET} {action_type} of **{len(indices)}** episodes...\n"
        f"Format: `{fmt}`"
    )
    def _send_red_cancel_overall_sync():
        import requests
        html_txt = overall_txt.replace("**", "").replace("`", "")
        html_txt = re.sub(r'<emoji\s+id="([^"]+)">([^<]*)</emoji>', r'\2', html_txt)
        cancel_rows = [[{"text": "⏸ Pause", "callback_data": "dl_pause_active", "style": "primary"}, {"text": "❌ Cancel", "callback_data": "dl_cancel_active", "style": "danger"}]]
        r = requests.post(
            f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendMessage",
            json={
                "chat_id": int(msg.chat.id),
                "text": html_txt,
                "reply_to_message_id": int(getattr(msg, "id", 0) or 0) or None,
                "reply_markup": {"inline_keyboard": cancel_rows},
            },
            timeout=12,
        )
        if r.status_code == 200 and r.json().get("ok"):
            return (r.json().get("result") or {}).get("message_id")
        return None

    _red_overall_mid = await asyncio.to_thread(_send_red_cancel_overall_sync)
    if _red_overall_mid:
        class _RedOverallMsg:
            def __init__(self, chat_id: int, message_id: int):
                self.chat = type("C", (), {"id": chat_id})()
                self.id = message_id
                self.message_id = message_id

            async def edit_text(self, text: str, reply_markup=None):
                def _ed():
                    import requests, json
                    clean_t = re.sub(r'<emoji\s+id="([^"]+)">([^<]*)</emoji>', r'\2', (text or "").replace("**", "").replace("`", ""))
                    rm = None
                    if reply_markup is not None:
                        rm = {"inline_keyboard": [[{"text": "⏸ Pause", "callback_data": "dl_pause_active", "style": "primary"}, {"text": "❌ Cancel", "callback_data": "dl_cancel_active", "style": "danger"}]]}
                    payload = {
                        "chat_id": int(self.chat.id),
                        "message_id": int(self.id),
                        "text": clean_t,
                    }
                    if rm is not None:
                        payload["reply_markup"] = rm
                    requests.post(
                        f"https://api.telegram.org/bot{config.BOT_TOKEN}/editMessageText",
                        json=payload,
                        timeout=10,
                    )
                await asyncio.to_thread(_ed)

            async def delete(self):
                def _dl():
                    import requests
                    requests.post(
                        f"https://api.telegram.org/bot{config.BOT_TOKEN}/deleteMessage",
                        json={"chat_id": int(self.chat.id), "message_id": int(self.id)},
                        timeout=10,
                    )
                await asyncio.to_thread(_dl)

        overall = _RedOverallMsg(msg.chat.id, int(_red_overall_mid))
    else:
        overall = await msg.reply_text(overall_txt, reply_markup=_build_download_cancel_markup())

    try:
        await asyncio.to_thread(kuku.pre_fetch_episodes, indices)
    except Exception as e:
        log.warning(f"pre_fetch_episodes notice: {e}")

    start_time = time.time()
    success, failed = 0, 0
    cancelled = False
    stop_pos = None                 # position (1-based) of the episode that was running when stopped
    done_list: list = []            # episodes sent successfully in THIS run
    dl_time = 0.0                   # seconds spent downloading (for the final summary)
    ul_time = 0.0                   # seconds spent uploading / sending
    ACTIVE_DOWNLOAD_CANCEL.discard(uid)
    ACTIVE_DOWNLOAD_PAUSE.discard(uid)
    ACTIVE_DOWNLOAD_RUNNING.add(uid)

    for pos, idx in enumerate(indices, 1):
        if uid in ACTIVE_DOWNLOAD_CANCEL:
            cancelled = True
            stop_pos = pos
            break
        def _format_sentence_case_body(s: str) -> str:
            txt = (s or "").strip()
            if not txt:
                return ""
            # Lowercase ASCII letters first, then capitalize the very first alphabetic character
            lowered = re.sub(r"[A-Za-z]+", lambda m: m.group(0).lower(), txt)
            return re.sub(r"[A-Za-z஀-௿]", lambda m: m.group(0).upper(), lowered, count=1)

        def _build_ep_display_label(ep_idx: int, ep_obj: dict, fallback_title: str = "") -> str:
            ep_obj = ep_obj or {}
            raw_t = (
                ep_obj.get("title")
                or ep_obj.get("name")
                or ep_obj.get("headline")
                or ep_obj.get("episode_title")
                or ep_obj.get("subtitle")
                or ep_obj.get("description")
                or fallback_title
                or ""
            ).strip()
            body = re.sub(
                r'^(?:ep(?:isode)?\.?\s*\d+\s*(?:[-–—:|/.,]+)?\s*|#?\d+\s*(?:[-–—:|/.,]+)\s*)',
                '',
                raw_t,
                flags=re.IGNORECASE,
            ).strip()
            if not body:
                body = f"Episode {ep_idx}"
            formatted_body = _format_sentence_case_body(body)
            return f"Ep {ep_idx} - {formatted_body}".strip()

        ep = kuku.get_episode(idx) or {}
        ep_title = (
            ep.get("title")
            or ep.get("name")
            or ep.get("headline")
            or ep.get("episode_title")
            or f"Episode {idx}"
        )
        ep_display_label = _build_ep_display_label(idx, ep, ep_title)
        audio_title_label = ep_display_label
        ep_caption_label = ep_display_label

        story_name = (kuku.get_title() or "").strip()
        default_story_artist = (story_name or kuku.get_author() or "KukuFM").strip()
        cur_dl_flags = _get_show_meta_flags(uid, USER_STATE.get(uid))
        custom_artist = _get_user_artist(uid) if cur_dl_flags["artist_on"] else None
        story_artist = custom_artist if custom_artist else default_story_artist
        log.info(f"Processing [{pos}/{len(indices)}] ep {idx}: '{ep_title}' ({mode}, fresh={force_fresh})")

        audio_thumb_path = config.TEMP_DIR / f"audio_thumb_{safe_show_id(kuku.show_id)}.jpg"
        if not audio_thumb_path.exists() and kuku.get_cover_url():
            try:
                await asyncio.to_thread(download_audio_thumbnail, kuku.get_cover_url(), audio_thumb_path)
            except Exception as ate:
                log.warning(f"Failed downloading audio thumbnail: {ate}")
        default_audio_thumb = str(audio_thumb_path) if audio_thumb_path.exists() else None
        # Cover button ON  -> the user's /set_thumb cover (audio AND video).
        # Cover button OFF -> always the default story image.
        use_audio_thumb = await asyncio.to_thread(
            _episode_thumb_path, uid, default_audio_thumb, bool(cur_dl_flags["cover_on"])
        )

        custom_cap_tpl = _get_user_caption(uid) if cur_dl_flags["caption_on"] else None
        def _build_final_ep_caption(ep_num: int, ep_lbl: str, raw_ep_title: str) -> str:
            if not custom_cap_tpl:
                return f"**{ep_lbl}**"
            rendered = (
                custom_cap_tpl
                .replace("{ep}", str(ep_num))
                .replace("{episode}", str(ep_num))
                .replace("{title}", ep_lbl)
                .replace("{ep_title}", raw_ep_title)
                .replace("{show}", story_name)
                .replace("{story}", story_name)
                .replace("{artist}", story_artist)
            )
            return rendered

        # A cached Telegram file_id carries the artist + cover it was FIRST uploaded with (Telegram ignores a new
        # performer / thumb when a file_id is re-sent). The cache key therefore includes the user's custom artist /
        # cover: users with the default metadata share one entry, a user with a custom artist / cover only gets
        # files uploaded with his own settings. ("v2": entries saved before this fix may hold somebody's custom
        # artist, so they are never reused.)
        _meta_parts = []
        if cur_dl_flags["artist_on"] and custom_artist:
            _meta_parts.append("a=" + custom_artist)
        if cur_dl_flags["cover_on"] and _get_user_thumb(uid):
            _meta_parts.append("t=" + str(_get_user_thumb(uid)))
        # video: v3 - earlier video uploads always carried the user's custom cover even with Cover OFF,
        # so those cached file_ids must never be re-used.
        _cache_ver = "v3" if mode == "video" else "v2"
        if _meta_parts:
            import hashlib as _hl
            cache_mode = f"{mode}:{_cache_ver}:" + _hl.sha1("|".join(_meta_parts).encode("utf-8")).hexdigest()[:10]
        else:
            cache_mode = f"{mode}:{_cache_ver}"
        cached_entry = None if force_fresh else get_cached_file(kuku.show_id, idx, cache_mode)

        if cached_entry and cached_entry.get("file_id"):
            if uid in ACTIVE_DOWNLOAD_CANCEL:
                cancelled = True
                stop_pos = pos
                break
            _ul_t0 = time.time()
            try:
                log.info(f"Sending ep {idx} directly from Telegram file_id cache...")
                file_id = cached_entry["file_id"]
                if mode == "video":
                    vid_cap = _build_final_ep_caption(idx, ep_caption_label, ep_title)
                    if cur_dl_flags["artist_on"] and custom_artist:
                        vid_cap = f"{vid_cap}\n🎤 {custom_artist}"
                    await app.send_video(
                        chat_id=msg.chat.id,
                        video=file_id,
                        caption=vid_cap,
                        thumb=use_audio_thumb,
                        supports_streaming=True,
                    )
                else:
                    await app.send_audio(
                        chat_id=msg.chat.id,
                        audio=file_id,
                        title=audio_title_label,
                        performer=story_artist,
                        thumb=use_audio_thumb,
                        caption=_build_final_ep_caption(idx, ep_caption_label, ep_title),
                    )
                ul_time += time.time() - _ul_t0
                success += 1
                done_list.append(idx)
                if is_trial_only:
                    db_increment_trial_usage(uid, 1)
                await asyncio.sleep(0.3)
                continue
            except Exception as fe:
                log.warning(f"Failed sending from file_id cache ({fe}), falling back to disk/download")

        ext = "mp4" if mode == "video" else ("mp3" if kuku.audio_format == "mp3" else "m4a")
        expected_file = show_dir / f"{idx:03d} - {sanitize_filename(ep_title)}.{ext}"
        is_cached = not force_fresh and expected_file.exists() and expected_file.stat().st_size > 10000

        stage_text = f"{Emojis.FOLDER} Cached {pos}/{len(indices)}" if is_cached else f"{Emojis.DOWNLOAD} Download {pos}/{len(indices)}"
        status_info = "⚡ using local cache..." if is_cached else f"{Emojis.HOURGLASS} preparing..."

        progress_msg = await msg.reply_text(
            build_progress_text(
                stage_text,
                ep_title,
                100.0 if is_cached else 0.0,
                status_info,
            ),
            reply_markup=_build_download_cancel_markup(),
        )

        last_update = [0.0]
        loop = asyncio.get_event_loop()

        def cb(pct: float, extra: str = ""):
            now = time.time()
            if now - last_update[0] < 2.5 and pct < 100:
                return
            last_update[0] = now
            text = build_progress_text(
                f"{Emojis.DOWNLOAD} Download {pos}/{len(indices)}",
                ep_title,
                pct,
                f"_{extra}_" if extra else "",
            )
            try:
                asyncio.run_coroutine_threadsafe(
                    progress_msg.edit_text(text), loop
                )
            except Exception:
                pass

        _dl_t0 = time.time()
        try:
            title, path = await asyncio.to_thread(
                kuku.download_episode, idx, show_dir, cb, mode=mode, force_fresh=force_fresh
            )
        except DownloadCancelled:
            cancelled = True
            stop_pos = pos
            try:
                await progress_msg.delete()
            except Exception:
                pass
            break
        except Exception as e:
            if uid in ACTIVE_DOWNLOAD_CANCEL:          # failed only because the user stopped it
                cancelled = True
                stop_pos = pos
                try:
                    await progress_msg.delete()
                except Exception:
                    pass
                break
            log.exception(f"download ep {idx} failed")
            await safe_edit(progress_msg, f"{Emojis.CROSS} Episode {idx} failed:\n`{e}`")
            failed += 1
            continue
        finally:
            dl_time += time.time() - _dl_t0

        if uid in ACTIVE_DOWNLOAD_CANCEL:              # finished just as the user pressed Cancel / Pause
            cancelled = True
            stop_pos = pos
            try:
                if path and path.exists():
                    path.unlink(missing_ok=True)
            except Exception:
                pass
            try:
                await progress_msg.delete()
            except Exception:
                pass
            break

        if not path or not path.exists():
            log.error(f"Episode {idx} download failed: path does not exist")
            await safe_edit(progress_msg, f"{Emojis.CROSS} Episode {idx}: download failed")
            failed += 1
            continue

        ep = kuku.get_episode(idx) or ep
        ep_display_label = _build_ep_display_label(idx, ep, title)
        audio_title_label = ep_display_label
        ep_caption_label = ep_display_label

        size = path.stat().st_size
        log.info(f"Successfully processed ep {idx}: '{title}' -> '{ep_display_label}' ({human_size(size)})")

        await safe_edit(
            progress_msg,
            build_progress_text(
                f"{Emojis.UPLOAD} Upload {pos}/{len(indices)}",
                title,
                0.0,
                f"{Emojis.FOLDER} {human_size(size)}",
            ),
        )

        upload_start = time.time()
        last_upload = [0.0]

        async def upload_progress(current, total_):
            if uid in ACTIVE_DOWNLOAD_CANCEL:           # Cancel / Pause: abort the upload on the spot
                _stop = getattr(app, "stop_transmission", None)
                if _stop:
                    _stop()                              # raises StopTransmission -> pyrogram aborts the upload
                raise DownloadCancelled()
            now = time.time()
            if now - last_upload[0] < 2.5 and current < total_:
                return
            last_upload[0] = now
            pct = (current / total_) * 100 if total_ else 0
            elapsed = now - upload_start
            speed = current / elapsed if elapsed > 0 else 0
            eta = (total_ - current) / speed if speed > 0 else 0
            text = build_progress_text(
                f"{Emojis.UPLOAD} Upload {pos}/{len(indices)}",
                title,
                pct,
                f"{Emojis.FOLDER} {human_size(current)}/{human_size(total_)}\n"
                f"{Emojis.LIGHTNING} {human_size(speed)}/s • ETA {human_time(eta)}",
            )
            try:
                await progress_msg.edit_text(text)
            except FloodWait as e:
                await asyncio.sleep(e.value)
            except Exception:
                pass

        _ul_t0 = time.time()
        try:
            duration_s = int(kuku._probe_duration(path) or (ep.get("duration_s") or 0))
            uploaded_msg = None
            log.info(f"Uploading ep {idx}: '{title}' to chat {msg.chat.id} (duration: {duration_s}s, mode: {mode})")
            if mode == "video":
                thumb_path = config.TEMP_DIR / f"thumb_{safe_show_id(kuku.show_id)}_{idx}.jpg"
                thumb_small = config.TEMP_DIR / f"thumb_{safe_show_id(kuku.show_id)}_{idx}_small.jpg"
                has_thumb = False
                try:
                    cover_url = kuku.get_cover_url()
                    has_thumb = await asyncio.to_thread(
                        generate_video_thumbnail, cover_url, idx, thumb_path
                    )
                except Exception as te:
                    log.warning(f"Failed to generate video thumbnail: {te}")

                vid_w, vid_h = 720, 720
                try:
                    _size = await asyncio.to_thread(ffmpeg_setup.probe_video_size, path)
                    if _size:
                        vid_w, vid_h = _size
                except Exception:
                    pass

                default_vid_thumb = str(thumb_small) if thumb_small.exists() else (str(thumb_path) if thumb_path.exists() else None)
                use_thumb = await asyncio.to_thread(
                    _episode_thumb_path, uid, default_vid_thumb, bool(cur_dl_flags["cover_on"])
                )

                ep_label = ep_caption_label if re.match(r'^episode\s*\d+$', ep_caption_label, flags=re.IGNORECASE) else f"Ep {idx} - {ep_caption_label}"
                uploaded_msg = await app.send_video(
                    chat_id=msg.chat.id,
                    video=str(path),
                    width=vid_w,
                    height=vid_h,
                    duration=duration_s,
                    thumb=use_thumb,
                    caption=_build_final_ep_caption(idx, ep_caption_label, ep_title),
                    supports_streaming=True,
                    progress=upload_progress,
                )
                try:
                    thumb_path.unlink(missing_ok=True)
                    thumb_small.unlink(missing_ok=True)
                except Exception:
                    pass
            else:
                ep_label = ep_caption_label if re.match(r'^episode\s*\d+$', ep_caption_label, flags=re.IGNORECASE) else f"Ep {idx} - {ep_caption_label}"
                uploaded_msg = await app.send_audio(
                    chat_id=msg.chat.id,
                    audio=str(path),
                    title=audio_title_label,
                    performer=story_artist,
                    duration=duration_s,
                    thumb=use_audio_thumb,
                    caption=_build_final_ep_caption(idx, ep_caption_label, ep_title),
                    progress=upload_progress,
                )

            ul_time += time.time() - _ul_t0
            if uploaded_msg is None and uid in ACTIVE_DOWNLOAD_CANCEL:
                raise DownloadCancelled()

            if uploaded_msg:
                media_obj = uploaded_msg.video if mode == "video" else uploaded_msg.audio
                if media_obj:
                    # NOTE: file_path is kept in the cache DB for reference only
                    # (e.g. for /fix re-uploads) — the actual file on disk is
                    # removed right below, right after a successful Telegram
                    # upload, so server storage never fills up.
                    save_cached_file(
                        show_id=kuku.show_id,
                        ep_index=idx,
                        mode=cache_mode,
                        file_id=media_obj.file_id,
                        file_unique_id=getattr(media_obj, "file_unique_id", ""),
                        file_path=str(path.resolve()),
                        duration=duration_s,
                        title=ep_caption_label,
                    )

            success += 1
            done_list.append(idx)
            if is_trial_only:
                db_increment_trial_usage(uid, 1)
            log.info(f"Successfully processed and uploaded ep {idx}: '{title}'")

            # ── Remove downloaded file from SERVER storage only ──
            # Telegram already has the file (file_id cached above), so the
            # local copy on this server's disk is no longer needed.
            try:
                if path.exists():
                    path.unlink(missing_ok=True)
                    log.info(f"🗑 Removed local file from server storage: {path}")
            except Exception as cleanup_err:
                log.warning(f"Could not remove local file {path}: {cleanup_err}")

            try:
                await progress_msg.delete()
            except Exception:
                pass
        except DownloadCancelled:
            cancelled = True
            stop_pos = pos
            try:
                if path.exists():
                    path.unlink(missing_ok=True)
            except Exception:
                pass
            try:
                await progress_msg.delete()
            except Exception:
                pass
            break
        except Exception as e:
            if uid in ACTIVE_DOWNLOAD_CANCEL:           # the upload died because the user stopped it
                cancelled = True
                stop_pos = pos
                try:
                    if path.exists():
                        path.unlink(missing_ok=True)
                except Exception:
                    pass
                try:
                    await progress_msg.delete()
                except Exception:
                    pass
                break
            log.exception(f"upload ep {idx} failed")
            await safe_edit(progress_msg, f"{Emojis.CROSS} Upload failed: `{e}`")
            failed += 1
            # ── Remove the local file even on failure — never leave it on
            # the server's disk (it will simply be re-downloaded if retried).
            try:
                if path.exists():
                    path.unlink(missing_ok=True)
                    log.info(f"🗑 Removed local file from server storage (after failed upload): {path}")
            except Exception as cleanup_err:
                log.warning(f"Could not remove local file {path} after failure: {cleanup_err}")

    elapsed = time.time() - start_time
    try:                                    # delivered episodes leave the paused list of this story
        pause_store.mark_done(uid, kuku.slug, done_list)
    except Exception as e:
        log.debug(f"pause mark_done failed: {e}")

    if cancelled:
        was_pause = uid in ACTIVE_DOWNLOAD_PAUSE
        remaining = list(indices[(stop_pos or 1) - 1:])
        if was_pause and remaining:
            try:
                pause_store.save_paused(
                    uid, kuku.slug, kuku.get_title() or kuku.slug, kuku.preferred_lang, mode, remaining,
                    kuku.get_total_episodes(), replace=resume_run, author=kuku.get_author() or "",
                    language=kuku.get_language() or "",
                )
                text = (
                    f"⏸ **Download Paused & Saved**\n\n"
                    f"📚 {kuku.get_title()}\n"
                    f"✅ Sent: **{success}**   ⏳ Left: **{len(remaining)}**\n\n"
                    f"Send /resume any time to continue from where you stopped."
                )
            except Exception as e:
                log.warning(f"Could not save the paused story: {e}")
                text = f"{Emojis.CROSS} Paused, but saving the progress failed: `{e}`"
        elif was_pause:
            text = f"{Emojis.CHECK} Nothing left to pause - everything was already sent."
        else:
            text = (
                f"{Emojis.CROSS} **Download Cancelled**\n"
                f"Stopped after **{success}** sent, **{failed}** failed."
            )
        ACTIVE_DOWNLOAD_PAUSE.discard(uid)
        return await safe_edit(overall, text)

    # The summary goes out as the LAST message (after every episode); the progress message at the
    # top of the chat is removed.
    _u = msg.from_user
    _full = " ".join(p for p in [getattr(_u, "first_name", None), getattr(_u, "last_name", None)] if p).strip()
    who = f"@{_u.username}" if getattr(_u, "username", None) else (_full or "User")
    who = html.escape(who).replace("`", "'").replace("[", "(").replace("]", ")")
    summary = (
        "✅ Ꭰᴏᴡɴʟᴏᴀᴅ Ꮯᴏᴍᴘʟᴇᴛᴇᴅ!\n\n"
        f"📥 Ꭱᴇǫᴜᴇsᴛᴇᴅ : {len(indices)}\n"
        f"✅ Ꮯᴏᴍᴘʟᴇᴛᴇᴅ : {success}\n"
        f"❌ Ꮀᴀɪʟᴇᴅ : {failed}\n\n"
        f"⏬ Ꭰᴏᴡɴʟᴏᴀᴅ Ꭲɪᴍᴇ : {human_time(dl_time)}\n"
        f"⬆️ Ꮜᴘʟᴏᴀᴅ Ꭲɪᴍᴇ : {human_time(ul_time)}\n"
        f"🕒 Ꭲᴏᴛᴀʟ Ꭲɪᴍᴇ : {human_time(elapsed)}\n\n"
        f"👤 Ꮯᴏᴍᴘʟᴇᴛᴇᴅ Ꮀᴏʀ : {who}"
    )
    try:
        await app.send_message(msg.chat.id, summary)
    except Exception as e:
        log.warning(f"Could not send the summary message: {e}")
        return await safe_edit(overall, summary)
    try:
        await overall.delete()
    except Exception:
        pass


# Force subscribe (all users must join the required channels) + /approval
forcesub.setup(app, is_owner, is_admin)


async def main():
    try:
        apply_premium_6_preset(overwrite_text=False, force_buttons=False)
        apply_start_6_layout_once()
        migrate_start_buttons_two_per_row()
        apply_start_layout_v3_once()
    except Exception as _e_prem:
        log.warning(f'Premium preset init skipped: {_e_prem}')
    config.ensure_dirs()
    config.validate()

    # Keep-alive web server — gives hosts like Render an HTTP port to ping
    # so the service isn't put to sleep for inactivity.
    try:
        keep_alive(config.PORT)
    except Exception as e:
        log.warning(f"Could not start keep-alive server: {e}")

    try:
        import importlib.metadata as _md
        for _lib in ("kurigram", "pyrofork", "pyrogram"):
            try:
                log.info(f"Telegram library: {_lib} {_md.version(_lib)}")
                break
            except Exception:
                continue
    except Exception:
        pass

    async with app:
        me = await app.get_me()
        log.info(f"Bot started: @{me.username}")
        log.info(f"Owner: {config.OWNER_ID}")
        log.info(f"Authorized users: {len(config.AUTH_USERS)}")
        log.info(f"Default Language: {config.KUKU_LANG}")
        _BG_TASKS.append(asyncio.create_task(_kuku_token_expiry_watcher()))
        forcesub.start_background(app)
        await idle()


def _run_main():
    """Runs main() on the event loop the Pyrogram Client was created on.

    The installed Pyrogram build (kurigram) no longer accepts a coroutine in
    `app.run(...)` ("Run.run() takes 1 positional argument but 2 were given"),
    which crashed the deploy on start. main() already does start/idle/stop via
    `async with app`, so it is simply run on the loop directly.
    """
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    _run_main()
