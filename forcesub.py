# ─────────────────────────────────────────────────────────────────────────────
# Force Subscribe  (ported from the reference "restriction bot" and adapted to this bot)
#
#   * EVERY user (free AND premium) must have joined ALL required channels to use the bot.
#   * The check runs before every message / button tap, and again right before every download.
#   * Personal single-use invite links are created for each user (24 h).
#   * When a user LEAVES a channel the bot sends him a DM at once (chat-member update + a
#     periodic sweep as backup).
#   * The owner can add / remove as many channels as he wants (/addfsub, /delfsub, /forcesub).
#   * /approval <user_id>  (admin + owner) -> that user does NOT have to join the channels.
# ─────────────────────────────────────────────────────────────────────────────
import asyncio
import html
import json
import logging
import re
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional

from pyrogram import Client, filters, enums
from pyrogram.errors import UserNotParticipant, PeerIdInvalid, ChannelInvalid
from pyrogram.types import (
    InlineKeyboardMarkup,
    ChatMemberUpdated,
    Message,
    CallbackQuery,
)

import premium_emoji
from config import config

logger = logging.getLogger("forcesub")

INVITE_TTL_SEC = 24 * 60 * 60   # personal invite link is valid for 24 hours
ALERT_GAP_SEC = 6 * 60 * 60     # same owner alert at most once per 6 hours
LEFT_DM_GAP_SEC = 10 * 60       # never DM the same user+channel twice within 10 minutes
PROMPT_GAP_SEC = 3              # do not spam the prompt if the user sends many messages
PASS_CACHE_SEC = 15             # a user who just passed the check is not re-checked for 15 s

_IN_STATUSES = (
    enums.ChatMemberStatus.OWNER,
    enums.ChatMemberStatus.ADMINISTRATOR,
    enums.ChatMemberStatus.MEMBER,
)

_K_CHANNELS = "fs_channels"
_K_ENABLED = "fs_enabled"
_K_APPROVED = "fs_approved"


# ─────────────────────────────────────────────────────────────────────────────
# settings storage (bot settings table: mirrored to MongoDB when MONGO_URL is set)
# ─────────────────────────────────────────────────────────────────────────────

def _get(key: str, default: str = "") -> str:
    try:
        from admin_db import get_setting
        return get_setting(key, default) or default
    except Exception:
        return default


def _set(key: str, value: str) -> None:
    try:
        from admin_db import set_setting
        set_setting(key, value)
    except Exception as exc:
        logger.warning("[ForceSub] could not save %s: %s", key, exc)


# ── channels ────────────────────────────────────────────────────────────────
_CH_CACHE: Dict[str, object] = {"t": 0.0, "v": []}


def _clean_channels(raw_list) -> List[dict]:
    out, skipped = [], []
    for i, c in enumerate(raw_list or []):
        if not isinstance(c, dict):
            continue
        raw = str(c.get("chat_id", "")).strip()
        title = str(c.get("title") or f"Channel {i + 1}").strip()
        if not re.fullmatch(r"-100\d{6,}", raw):
            skipped.append(title)
            continue
        out.append({"title": title, "link": str(c.get("link") or "").strip(), "chat_id": int(raw)})
    if skipped:
        logger.warning("[ForceSub] chat_id not valid, channels ignored: %s", ", ".join(skipped))
    return out


def channels() -> List[dict]:
    """The required channels: the owner's list (database) or, until he changes it, config defaults."""
    now = time.time()
    if now - float(_CH_CACHE["t"]) < 5:
        return list(_CH_CACHE["v"])  # type: ignore[arg-type]
    raw = _get(_K_CHANNELS, "")
    data = None
    if raw:
        try:
            data = json.loads(raw)
        except Exception:
            data = None
    if data is None:
        data = getattr(config, "FORCE_SUB_CHANNELS", None) or []
    _CH_CACHE["v"] = _clean_channels(data)
    _CH_CACHE["t"] = now
    return list(_CH_CACHE["v"])  # type: ignore[arg-type]


def _save_channels(lst: List[dict]) -> None:
    _set(_K_CHANNELS, json.dumps(lst, ensure_ascii=False))
    _CH_CACHE["t"] = 0.0


def add_channel(chat_id: int, title: str, link: str) -> None:
    lst = [c for c in channels() if c["chat_id"] != int(chat_id)]
    lst.append({"title": title, "link": link, "chat_id": int(chat_id)})
    _save_channels(lst)


def remove_channel(chat_id: int) -> bool:
    lst = channels()
    new = [c for c in lst if c["chat_id"] != int(chat_id)]
    if len(new) == len(lst):
        return False
    _save_channels(new)
    return True


def _by_id() -> Dict[int, dict]:
    return {c["chat_id"]: c for c in channels()}


def enabled() -> bool:
    flag = _get(_K_ENABLED, "")
    on = (flag == "1") if flag in ("0", "1") else bool(getattr(config, "FORCE_SUB_ENABLED", True))
    return on and bool(channels())


def set_enabled(on: bool) -> None:
    _set(_K_ENABLED, "1" if on else "0")


# ── approvals (these users do not have to join) ─────────────────────────────
def _approved_set() -> set:
    try:
        return {int(x) for x in json.loads(_get(_K_APPROVED, "[]"))}
    except Exception:
        return set()


def is_approved(user_id: int) -> bool:
    return int(user_id) in _approved_set()


def approve(user_id: int) -> None:
    s = _approved_set()
    s.add(int(user_id))
    _set(_K_APPROVED, json.dumps(sorted(s)))


def unapprove(user_id: int) -> bool:
    s = _approved_set()
    if int(user_id) not in s:
        return False
    s.discard(int(user_id))
    _set(_K_APPROVED, json.dumps(sorted(s)))
    return True


def is_exempt(user_id: int) -> bool:
    if bool(getattr(config, "FORCE_SUB_EXEMPT_OWNER", True)) and user_id == config.OWNER_ID:
        return True
    return is_approved(user_id)


# ── "this user joined this channel" records (used to catch leavers) ─────────
def _db_path() -> str:
    import admin_db
    return admin_db.DB_PATH


def _init_members_table() -> None:
    try:
        with sqlite3.connect(_db_path()) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS fs_members ("
                "user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, joined_at INTEGER, "
                "PRIMARY KEY (user_id, chat_id))"
            )
    except Exception as exc:
        logger.warning("[ForceSub] members table: %s", exc)


def _mark_joined_sync(user_id: int, chat_id: int) -> None:
    with sqlite3.connect(_db_path()) as conn:
        conn.execute("INSERT OR IGNORE INTO fs_members (user_id, chat_id, joined_at) VALUES (?,?,?)",
                     (user_id, chat_id, int(time.time())))


def _unmark_sync(user_id: int, chat_id: int) -> None:
    with sqlite3.connect(_db_path()) as conn:
        conn.execute("DELETE FROM fs_members WHERE user_id=? AND chat_id=?", (user_id, chat_id))


def _records_sync(chat_ids: List[int]) -> List[tuple]:
    if not chat_ids:
        return []
    with sqlite3.connect(_db_path()) as conn:
        q = ",".join("?" * len(chat_ids))
        return conn.execute(f"SELECT user_id, chat_id FROM fs_members WHERE chat_id IN ({q})", chat_ids).fetchall()


async def mark_joined(user_id: int, chat_id: int):
    try:
        await asyncio.to_thread(_mark_joined_sync, user_id, chat_id)
    except Exception as exc:
        logger.error("[ForceSub] save joined failed: %s", exc)


async def unmark(user_id: int, chat_id: int):
    try:
        await asyncio.to_thread(_unmark_sync, user_id, chat_id)
    except Exception as exc:
        logger.error("[ForceSub] delete record failed: %s", exc)


# ─────────────────────────────────────────────────────────────────────────────
# helpers
# ─────────────────────────────────────────────────────────────────────────────
_LINK_CACHE: Dict[tuple, tuple] = {}    # (chat_id, user_id) -> (url, expires_at)
_ALERTED_AT: Dict[str, float] = {}
_LEFT_DM_AT: Dict[tuple, float] = {}
_PROMPT_AT: Dict[int, float] = {}
_PASSED_AT: Dict[int, float] = {}


def _is_in(member) -> bool:
    if member is None:
        return False
    if member.status in _IN_STATUSES:
        return True
    if member.status == enums.ChatMemberStatus.RESTRICTED:
        return bool(getattr(member, "is_member", True))
    return False


async def alert_owner(client: Client, key: str, text: str):
    now = time.time()
    if now - _ALERTED_AT.get(key, 0) < ALERT_GAP_SEC:
        return
    _ALERTED_AT[key] = now
    logger.warning("[ForceSub] %s", re.sub(r"<[^>]+>", "", text))
    try:
        await client.send_message(
            config.OWNER_ID, f"⚠️ <b>Force Subscribe Alert</b>\n\n{text}", parse_mode=enums.ParseMode.HTML
        )
    except Exception:
        pass  # the owner has not started the bot - ignore


async def _get_member(client: Client, chat_id: int, user_id: int):
    try:
        return await client.get_chat_member(chat_id, user_id)
    except (PeerIdInvalid, ChannelInvalid):
        # the bot has not "seen" this channel yet: resolve it once, then retry
        await client.get_chat(chat_id)
        return await client.get_chat_member(chat_id, user_id)


async def get_join_link(client: Client, ch: dict, user_id: int, fresh: bool = False) -> str:
    key = (ch["chat_id"], user_id)
    cached = _LINK_CACHE.get(key)
    if not fresh and cached and cached[1] > time.time() + 60:
        return cached[0]
    try:
        link = await client.create_chat_invite_link(
            ch["chat_id"],
            name=f"u{user_id}"[:32],
            expire_date=datetime.now() + timedelta(seconds=INVITE_TTL_SEC),
            member_limit=1,
        )
        if len(_LINK_CACHE) > 5000:
            now = time.time()
            for k in [k for k, v in _LINK_CACHE.items() if v[1] < now]:
                _LINK_CACHE.pop(k, None)
        _LINK_CACHE[key] = (link.invite_link, time.time() + INVITE_TTL_SEC)
        return link.invite_link
    except Exception as exc:
        await alert_owner(
            client,
            f"invite:{ch['chat_id']}",
            f"Could not create an invite link for <b>{html.escape(ch['title'])}</b> "
            f"(<code>{ch['chat_id']}</code>): {html.escape(str(exc))}\n"
            "Make the bot an admin there with the \"Invite Users\" permission. "
            "Until then the saved channel link is used.",
        )
        return ch["link"]


async def get_missing(client: Client, user_id: int) -> List[dict]:
    """Channels this user has NOT joined (also saves / removes the joined records)."""
    chans = channels()

    async def check(ch):
        try:
            member = await _get_member(client, ch["chat_id"], user_id)
            return ch, _is_in(member), False
        except UserNotParticipant:
            return ch, False, False
        except Exception as exc:
            # Config problem (bot not admin / wrong chat_id): skip that channel instead of
            # locking every user out of the bot.
            await alert_owner(
                client,
                f"check:{ch['chat_id']}",
                f"Could not check membership in <b>{html.escape(ch['title'])}</b> "
                f"(<code>{ch['chat_id']}</code>): {html.escape(str(exc))}\n"
                "Make the bot an admin in that channel and verify the chat_id. "
                "This channel is skipped until it is fixed.",
            )
            return ch, True, True

    results = await asyncio.gather(*(check(ch) for ch in chans))
    missing = []
    for ch, joined, failed in results:
        if failed:
            continue
        if joined:
            _LINK_CACHE.pop((ch["chat_id"], user_id), None)
            await mark_joined(user_id, ch["chat_id"])
        else:
            await unmark(user_id, ch["chat_id"])
            missing.append(ch)
    if not missing:
        _PASSED_AT[user_id] = time.time()
    return missing


async def build_prompt(client: Client, user, missing: List[dict]):
    name = html.escape(user.first_name or "User")
    text = (
        f"<blockquote><b>HEY {name}</b></blockquote>\n\n"
        "<b>JOIN OUR CHANNELS FIRST ‼️ THEN USE THE BOT</b>\n\n"
        "<i>Join all the channels below ✌️ then press 🔄 TRY AGAIN.</i>"
    )
    links = await asyncio.gather(*(get_join_link(client, ch, user.id) for ch in missing))
    buttons = [
        premium_emoji.url_btn(f"⭐ {ch['title']}", url, "primary")
        for ch, url in zip(missing, links)
        if url
    ]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([premium_emoji.btn("🔄 TRY AGAIN", "fs_retry", style="success")])
    return text, InlineKeyboardMarkup(rows)


async def _send_prompt(client: Client, user, chat_id: int, missing: List[dict]):
    now = time.time()
    if now - _PROMPT_AT.get(user.id, 0) < PROMPT_GAP_SEC:
        return
    _PROMPT_AT[user.id] = now
    text, markup = await build_prompt(client, user, missing)
    await client.send_message(
        chat_id,
        text,
        reply_markup=markup,
        parse_mode=enums.ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def ensure_joined(client: Client, user_id: int, chat_id: int, user=None) -> bool:
    """Fresh check (no 15 s pass-cache) used right BEFORE every download.
    True = the user may continue. False = the join prompt was sent."""
    try:
        if not enabled() or is_exempt(user_id):
            return True
        _PASSED_AT.pop(user_id, None)
        missing = await get_missing(client, user_id)
        if not missing:
            return True
        if user is None:
            user = await client.get_users(user_id)
        _PROMPT_AT.pop(user_id, None)
        await _send_prompt(client, user, chat_id, missing)
        return False
    except Exception as exc:                      # never take the bot down because of this check
        logger.error("[ForceSub] ensure_joined error: %s", exc)
        return True


# ─────────────────────────────────────────────────────────────────────────────
# leave notification
# ─────────────────────────────────────────────────────────────────────────────
async def notify_left(client: Client, ch: dict, user_id: int):
    key = (user_id, ch["chat_id"])
    now = time.time()
    if now - _LEFT_DM_AT.get(key, 0) < LEFT_DM_GAP_SEC:
        return
    _LEFT_DM_AT[key] = now
    _PASSED_AT.pop(user_id, None)
    try:
        _LINK_CACHE.pop((ch["chat_id"], user_id), None)
        link = await get_join_link(client, ch, user_id, fresh=True)
        text = (
            f"😡 <b>Dude, why you left from this Channel {html.escape(ch['title'])}?</b>\n\n"
            "Please join it again, otherwise you can't use me 🥺"
        )
        markup = (
            InlineKeyboardMarkup([[premium_emoji.url_btn(f"✅ Join Now - {ch['title']}", link, "success")]])
            if link else None
        )
        await client.send_message(
            user_id, text, reply_markup=markup,
            parse_mode=enums.ParseMode.HTML, disable_web_page_preview=True,
        )
        logger.info("[ForceSub] left-DM sent: user %s left %s", user_id, ch["title"])
    except Exception as exc:
        # the user never started the bot or has blocked it - the DM cannot be delivered
        logger.info("[ForceSub] left-DM skipped: %s", exc)


_sweeping = False


async def sweep(client: Client):
    """Backup leave detection: re-check every saved joined user."""
    global _sweeping
    if _sweeping or not enabled():
        return
    _sweeping = True
    try:
        by_id = _by_id()
        records = await asyncio.to_thread(_records_sync, list(by_id.keys()))
        n = 0
        for uid, chat_id in records:
            ch = by_id.get(chat_id)
            if not ch or is_exempt(uid):
                continue
            try:
                member = await _get_member(client, ch["chat_id"], uid)
                joined = _is_in(member)
                banned = member.status == enums.ChatMemberStatus.BANNED
            except UserNotParticipant:
                joined, banned = False, False
            except Exception:
                continue  # temporary API error - try again in the next sweep
            if not joined:
                await unmark(uid, ch["chat_id"])
                if not banned:
                    await notify_left(client, ch, uid)
            n += 1
            if n % 20 == 0:
                await asyncio.sleep(1)  # stay under Telegram rate limits
    except Exception as exc:
        logger.error("[ForceSub] sweep error: %s", exc)
    finally:
        _sweeping = False


async def _sweep_loop(client: Client, seconds: int):
    while True:
        await asyncio.sleep(seconds)
        try:
            await sweep(client)
        except Exception as exc:
            logger.error("[ForceSub] sweep loop error: %s", exc)


async def _startup_check(client: Client):
    """Is the bot an admin in every force-sub channel?"""
    try:
        me = await client.get_me()
        for ch in channels():
            try:
                m = await _get_member(client, ch["chat_id"], me.id)
                if m.status not in (enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER):
                    await alert_owner(
                        client, f"admin:{ch['chat_id']}",
                        f"The bot is not an admin in <b>{html.escape(ch['title'])}</b> "
                        f"(<code>{ch['chat_id']}</code>). Make it an admin, otherwise membership "
                        "checks and invite links will not work.",
                    )
                else:
                    logger.info("[ForceSub] OK: %s (%s)", ch["title"], ch["chat_id"])
            except Exception as exc:
                await alert_owner(
                    client, f"admin:{ch['chat_id']}",
                    f"Cannot access <b>{html.escape(ch['title'])}</b> (<code>{ch['chat_id']}</code>): "
                    f"{html.escape(str(exc))}\nIs the chat_id correct? Is the bot an admin of the channel?",
                )
    except Exception as exc:
        logger.error("[ForceSub] startup check failed: %s", exc)


_started = False


def start_background(client: Client):
    """Call once after the bot has logged in (inside the running event loop)."""
    global _started
    if _started:
        return
    _started = True
    _init_members_table()
    if not enabled():
        logger.info("[ForceSub] off (disabled or no valid channel)")
        return
    asyncio.create_task(_startup_check(client))
    seconds = int(getattr(config, "FORCE_SUB_SWEEP_SECONDS", 60) or 0)
    if seconds > 0:
        asyncio.create_task(_sweep_loop(client, seconds))
        logger.info("[ForceSub] leave-sweep every %ss", seconds)
    logger.info("[ForceSub] enabled with %d channel(s)", len(channels()))


# ─────────────────────────────────────────────────────────────────────────────
# handlers
# ─────────────────────────────────────────────────────────────────────────────
def _user_id_from(message: Message) -> Optional[int]:
    """/approval <id>  or  (reply to / forward of a user's message)."""
    parts = (message.text or "").split()
    if len(parts) > 1 and parts[1].lstrip("-").isdigit():
        return int(parts[1])
    rep = message.reply_to_message
    if rep is not None:
        fwd = getattr(rep, "forward_from", None)
        if fwd:
            return fwd.id
        if rep.from_user and not rep.from_user.is_bot:
            return rep.from_user.id
    return None


def setup(app: Client, is_owner: Callable[[int], bool], is_admin: Callable[[int], bool]) -> None:
    """Register every force-subscribe handler on the bot client."""
    _init_members_table()

    # ── GATE: runs before everything else (lowest group number) ──
    @app.on_message(filters.private & filters.incoming, group=-6)
    async def fs_gate_message(client: Client, message: Message):
        user = message.from_user
        if not user or not enabled() or is_exempt(user.id):
            return
        if time.time() - _PASSED_AT.get(user.id, 0) < PASS_CACHE_SEC:
            return
        try:
            missing = await get_missing(client, user.id)
            if not missing:
                return
            await _send_prompt(client, user, message.chat.id, missing)
        except Exception as exc:
            logger.error("[ForceSub] gate error: %s", exc)
            return  # on an unexpected error never take the whole bot down
        message.stop_propagation()

    @app.on_callback_query(~filters.regex(r"^fs_retry$"), group=-6)
    async def fs_gate_callback(client: Client, callback_query: CallbackQuery):
        user = callback_query.from_user
        if not user or not enabled() or is_exempt(user.id):
            return
        if time.time() - _PASSED_AT.get(user.id, 0) < PASS_CACHE_SEC:
            return
        try:
            missing = await get_missing(client, user.id)
            if not missing:
                return
            await callback_query.answer("❗ Join all the required channels first.", show_alert=True)
            await _send_prompt(client, user, user.id, missing)
        except Exception as exc:
            logger.error("[ForceSub] callback gate error: %s", exc)
            return
        callback_query.stop_propagation()

    # ── TRY AGAIN button ──
    @app.on_callback_query(filters.regex(r"^fs_retry$"), group=-6)
    async def fs_retry(client: Client, callback_query: CallbackQuery):
        user = callback_query.from_user
        missing: List[dict] = []
        if enabled() and not is_exempt(user.id):
            _PASSED_AT.pop(user.id, None)
            missing = await get_missing(client, user.id)

        if missing:
            try:
                await callback_query.answer(
                    "❗ Join all the channels first, then press TRY AGAIN.", show_alert=True)
                text, markup = await build_prompt(client, user, missing)
                await callback_query.message.edit_text(
                    text, reply_markup=markup,
                    parse_mode=enums.ParseMode.HTML, disable_web_page_preview=True,
                )
            except Exception:
                pass  # e.g. MESSAGE_NOT_MODIFIED
        else:
            try:
                await callback_query.answer("✅ Thanks for joining!")
            except Exception:
                pass
            try:
                await callback_query.message.delete()
            except Exception:
                pass
            try:
                await client.send_message(
                    user.id,
                    "✅ <b>Thanks for joining!</b>\n\nYou can use the bot now. "
                    "Send /start or paste your link.",
                    parse_mode=enums.ParseMode.HTML,
                )
            except Exception:
                pass
        callback_query.stop_propagation()

    # ── instant leave / join detection ──
    @app.on_chat_member_updated()
    async def fs_member_updated(client: Client, update: ChatMemberUpdated):
        try:
            ch = _by_id().get(update.chat.id) if update.chat else None
            if not ch or not enabled():
                return
            old, new = update.old_chat_member, update.new_chat_member
            member = new or old
            user = getattr(member, "user", None)
            if not user or user.is_bot:
                return
            if _is_in(new):                            # joined: remember it
                _LINK_CACHE.pop((ch["chat_id"], user.id), None)
                if not is_exempt(user.id):
                    await mark_joined(user.id, ch["chat_id"])
                return
            await unmark(user.id, ch["chat_id"])       # no longer inside: forget it
            banned = new is not None and new.status == enums.ChatMemberStatus.BANNED
            if banned or not _is_in(old) or is_exempt(user.id):
                return
            await notify_left(client, ch, user.id)     # a real "left": DM the user right away
        except Exception as exc:
            logger.error("[ForceSub] chat_member error: %s", exc)

    # ── /approval  (admin + owner): this user does not have to join the channels ──
    @app.on_message(filters.command("approval") & filters.private)
    async def cmd_approval(client: Client, message: Message):
        if not message.from_user or not is_admin(message.from_user.id):
            return await message.reply_text("⛔ Only admins and the owner can use /approval.")
        uid = _user_id_from(message)
        if uid is None:
            n = len(_approved_set())
            return await message.reply_text(
                "✅ <b>Approval</b>\n\n"
                "Use <code>/approval &lt;user_id&gt;</code> (or reply to a user's message) and that user "
                "can use the bot <b>without joining</b> the required channels.\n"
                f"Currently approved users: <b>{n}</b>\n\n"
                "Remove an approval with <code>/unapproval &lt;user_id&gt;</code>.",
                parse_mode=enums.ParseMode.HTML,
            )
        approve(uid)
        _PASSED_AT[uid] = time.time()
        await message.reply_text(
            f"✅ User <code>{uid}</code> is approved - no need to join the required channels.",
            parse_mode=enums.ParseMode.HTML,
        )
        try:
            await client.send_message(
                uid,
                "✅ <b>You are approved!</b>\n\nYou can use the bot without joining the required channels.",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass  # the user never started the bot

    @app.on_message(filters.command("unapproval") & filters.private)
    async def cmd_unapproval(client: Client, message: Message):
        if not message.from_user or not is_admin(message.from_user.id):
            return await message.reply_text("⛔ Only admins and the owner can use /unapproval.")
        uid = _user_id_from(message)
        if uid is None:
            return await message.reply_text(
                "Use <code>/unapproval &lt;user_id&gt;</code>.", parse_mode=enums.ParseMode.HTML)
        if unapprove(uid):
            _PASSED_AT.pop(uid, None)
            await message.reply_text(
                f"✅ Approval removed for <code>{uid}</code>. The user must join the channels again.",
                parse_mode=enums.ParseMode.HTML)
        else:
            await message.reply_text(f"ℹ️ User <code>{uid}</code> was not approved.",
                                     parse_mode=enums.ParseMode.HTML)

    # ── owner: manage the channels ──
    @app.on_message(filters.command("forcesub") & filters.private)
    async def cmd_forcesub(client: Client, message: Message):
        if not message.from_user or not is_owner(message.from_user.id):
            return await message.reply_text("⛔ Owner only command.")
        parts = (message.text or "").split()
        if len(parts) > 1 and parts[1].lower() in ("on", "off"):
            set_enabled(parts[1].lower() == "on")
        chans = channels()
        lines = [
            "📢 <b>Force Subscribe</b>",
            "",
            f"Status: <b>{'ON ✅' if enabled() else 'OFF ❌'}</b>   •   Approved users: <b>{len(_approved_set())}</b>",
            "",
        ]
        if chans:
            lines.append("<b>Required channels:</b>")
            for i, c in enumerate(chans, 1):
                lines.append(f"{i}. {html.escape(c['title'])} — <code>{c['chat_id']}</code>")
        else:
            lines.append("<i>No channel added yet.</i>")
        lines += [
            "",
            "➕ <code>/addfsub &lt;chat_id&gt; &lt;title&gt; [link]</code>",
            "➖ <code>/delfsub &lt;chat_id&gt;</code>",
            "🔛 <code>/forcesub on</code> / <code>/forcesub off</code>",
            "✅ <code>/approval &lt;user_id&gt;</code> — exempt a user",
            "",
            "<i>The bot must be an admin in every channel (with \"Invite Users\").</i>",
        ]
        await message.reply_text("\n".join(lines), parse_mode=enums.ParseMode.HTML,
                                 disable_web_page_preview=True)

    @app.on_message(filters.command("addfsub") & filters.private)
    async def cmd_addfsub(client: Client, message: Message):
        if not message.from_user or not is_owner(message.from_user.id):
            return await message.reply_text("⛔ Owner only command.")
        parts = (message.text or "").split(maxsplit=1)
        usage = ("Use: <code>/addfsub -1001234567890 Channel Title https://t.me/yourchannel</code>\n"
                 "(the link is optional - the bot makes personal invite links itself)")
        if len(parts) < 2:
            return await message.reply_text(usage, parse_mode=enums.ParseMode.HTML)
        tokens = parts[1].split()
        if not re.fullmatch(r"-100\d{6,}", tokens[0]):
            return await message.reply_text(
                "❌ The first value must be the channel id (like <code>-1001234567890</code>).\n" + usage,
                parse_mode=enums.ParseMode.HTML)
        chat_id = int(tokens[0])
        rest = tokens[1:]
        link = ""
        if rest and re.match(r"(https?://|t\.me/)", rest[-1]):
            link = rest.pop()
            if link.startswith("t.me/"):
                link = "https://" + link
        title = " ".join(rest).strip()
        try:                                          # also proves that the bot can see the channel
            chat = await client.get_chat(chat_id)
            title = title or (chat.title or f"Channel {chat_id}")
            if not link:
                link = (f"https://t.me/{chat.username}" if getattr(chat, "username", None)
                        else (getattr(chat, "invite_link", None) or ""))
        except Exception as exc:
            return await message.reply_text(
                f"❌ The bot cannot open <code>{chat_id}</code>: {html.escape(str(exc))}\n"
                "Add the bot to that channel as <b>admin</b> first, then try again.",
                parse_mode=enums.ParseMode.HTML)
        add_channel(chat_id, title, link)
        await message.reply_text(
            f"✅ Added <b>{html.escape(title)}</b> (<code>{chat_id}</code>).\n"
            f"Required channels now: <b>{len(channels())}</b>",
            parse_mode=enums.ParseMode.HTML)

    @app.on_message(filters.command("delfsub") & filters.private)
    async def cmd_delfsub(client: Client, message: Message):
        if not message.from_user or not is_owner(message.from_user.id):
            return await message.reply_text("⛔ Owner only command.")
        parts = (message.text or "").split()
        if len(parts) < 2 or not re.fullmatch(r"-100\d{6,}", parts[1]):
            return await message.reply_text(
                "Use: <code>/delfsub -1001234567890</code>", parse_mode=enums.ParseMode.HTML)
        if remove_channel(int(parts[1])):
            await message.reply_text(f"✅ Removed. Required channels now: <b>{len(channels())}</b>",
                                     parse_mode=enums.ParseMode.HTML)
        else:
            await message.reply_text("ℹ️ That channel is not in the list.")

    logger.info("[ForceSub] handlers registered")
