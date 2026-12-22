#Premium (custom) emoji + coloured / icon buttons for Pyrogram & Pyrofork bots.

import contextvars
import copy
import functools
import inspect
import logging
import os
import re
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:                                    # inside a package (TG-to-YT bot)
    from . import emoji_config
except ImportError:                     # top level module (Save Restriction bot)
    import emoji_config

logger = logging.getLogger(__name__)

VS16 = "\ufe0f"        # emoji presentation selector
ZWJ = "\u200d"         # zero width joiner
KEYCAP = "\u20e3"      # 1️⃣ = 1 + VS16 + KEYCAP

MAX_ENTITIES = 90      # Telegram allows 100 entities per message; keep a safety margin
_MAX_FAILURES = 5      # this many Telegram refusals in a row -> Premium emoji switched off
_ERROR_HINTS = ("emoji", "entit", "icon", "document invalid", "custom", "button", "style",
                "premium", "parse")


# ─────────────────────────────────────────────────────────────────────────────
# UTF-16 helper
# ─────────────────────────────────────────────────────────────────────────────

def utf16_length(text: str) -> int:
    """Telegram counts offsets / lengths in UTF-16 code units (an astral emoji = 2 units)."""
    return len(text.encode("utf-16-le")) // 2


# ─────────────────────────────────────────────────────────────────────────────
# Config -> compiled matcher
# ─────────────────────────────────────────────────────────────────────────────

def _valid_id(value: Any) -> str:
    text = str(value).strip() if value is not None else ""
    return text if text.isdigit() else ""


def _strip_vs(text: str) -> str:
    return text.replace(VS16, "")


def _placeholder_regex(placeholder: str) -> str:
    """Regex for one placeholder; the variation selector (FE0F) is optional everywhere."""
    parts = []
    for ch in placeholder:
        if ch == VS16:
            continue
        parts.append(re.escape(ch))
        if ch not in (ZWJ, KEYCAP):
            parts.append(VS16 + "?")
    return "".join(parts)


def compile_emojis(emojis: Sequence[Dict[str, Any]]):
    """
    emojis = [{"placeholder": "🔥", "emoji_id": "123"}, ...]
    Returns (compiled_regex_or_None, {placeholder_without_FE0F: emoji_id}).
    Entries without a numeric emoji_id are ignored. Longest placeholders are tried first,
    and a match never starts / ends inside a ZWJ sequence.
    """
    ids: Dict[str, str] = {}
    for item in emojis:
        placeholder = item.get("placeholder") or ""
        emoji_id = _valid_id(item.get("emoji_id"))
        if placeholder and emoji_id:
            ids[_strip_vs(placeholder)] = emoji_id      # duplicate placeholder: last one wins
    if not ids:
        return None, {}
    ordered = sorted(ids, key=len, reverse=True)
    body = "|".join(_placeholder_regex(p) for p in ordered)
    pattern = re.compile(f"(?<!{ZWJ})(?:{body})(?![{VS16}{ZWJ}])")
    return pattern, ids


_cache: Dict[str, Any] = {}


def configured_emojis() -> List[Dict[str, str]]:
    return [dict(v) for v in emoji_config.PREMIUM_EMOJIS.values()]


def _matcher(emojis: Optional[Sequence[Dict[str, Any]]] = None):
    if emojis is not None:
        return compile_emojis(emojis)
    if "m" not in _cache:
        _cache["m"] = compile_emojis(configured_emojis())
    return _cache["m"]


def reload_config() -> None:
    _cache.clear()


def has_premium_ids() -> bool:
    return _matcher()[0] is not None


# ─────────────────────────────────────────────────────────────────────────────
# HTML texts  ->  <emoji id="..">🔥</emoji>
# ─────────────────────────────────────────────────────────────────────────────

_TAG_SPLIT = re.compile(r"(<[^>]*>)")
_TAG_NAME = re.compile(r"^<\s*(/?)\s*([A-Za-z][\w-]*)")
_NO_EMOJI_INSIDE = {"code", "pre", "a", "emoji", "tg-emoji"}   # no emoji entities in these


def html_with_premium(text: str, emojis: Optional[Sequence[Dict[str, Any]]] = None) -> str:
    """Replace configured placeholder emoji of an HTML text by <emoji id=".."> tags."""
    pattern, ids = _matcher(emojis)
    if not pattern or not text:
        return text
    out: List[str] = []
    skip = 0
    count = 0
    for part in _TAG_SPLIT.split(text):
        if part.startswith("<") and part.endswith(">"):
            m = _TAG_NAME.match(part)
            if m and m.group(2).lower() in _NO_EMOJI_INSIDE:
                if part.rstrip().endswith("/>"):
                    pass
                elif m.group(1):
                    skip = max(0, skip - 1)
                else:
                    skip += 1
            out.append(part)
            continue
        if skip or count >= MAX_ENTITIES or not part:
            out.append(part)
            continue

        def repl(match):
            nonlocal count
            if count >= MAX_ENTITIES:
                return match.group(0)
            count += 1
            return f'<emoji id="{ids[_strip_vs(match.group(0))]}">{match.group(0)}</emoji>'

        out.append(pattern.sub(repl, part))
    return "".join(out)


# ─────────────────────────────────────────────────────────────────────────────
# Plain texts -> custom emoji entities (only for send_premium_message)
# ─────────────────────────────────────────────────────────────────────────────

def find_spans(text: str, emojis: Optional[Sequence[Dict[str, Any]]] = None):
    """(utf16_offset, utf16_length, python_index, emoji_id) of every placeholder in `text`."""
    pattern, ids = _matcher(emojis)
    if not pattern or not text:
        return []
    spans = []
    offset = 0
    last = 0
    for match in pattern.finditer(text):
        offset += utf16_length(text[last:match.start()])
        length = utf16_length(match.group(0))
        spans.append((offset, length, match.start(), ids[_strip_vs(match.group(0))]))
        offset += length
        last = match.end()
        if len(spans) >= MAX_ENTITIES:
            break
    return spans


def build_custom_emoji_entities(text: str, emojis: Optional[Sequence[Dict[str, Any]]] = None) -> list:
    """Pyrogram MessageEntity list (type CUSTOM_EMOJI) for a plain text message."""
    from pyrogram import enums, types
    return [
        types.MessageEntity(type=enums.MessageEntityType.CUSTOM_EMOJI, offset=off, length=ln,
                            custom_emoji_id=int(eid))
        for off, ln, _idx, eid in find_spans(text, emojis)
    ]


# ─────────────────────────────────────────────────────────────────────────────
# Buttons: leading emoji -> icon, colour from the label
# ─────────────────────────────────────────────────────────────────────────────

def split_button_emoji(label: str, emojis: Optional[Sequence[Dict[str, Any]]] = None):
    """'🔥 Buy now' -> ('Buy now', '<emoji id>').  No Premium id / no leading emoji -> (label, None)."""
    pattern, ids = _matcher(emojis)
    if not pattern or not label:
        return label, None
    match = pattern.match(label)
    if not match:
        return label, None
    rest = label[match.end():].lstrip()
    if not rest:                       # a button that is only an emoji keeps its text
        return label, None
    return rest, ids[_strip_vs(match.group(0))]


_STYLE_FLAGS = {"primary": "bg_primary", "danger": "bg_danger", "success": "bg_success"}
_STYLE_ALIASES = {"blue": "primary", "red": "danger", "green": "success"}

_DANGER_WORDS = ("back", "close", "cancel", "logout", "log out", "delete", "remove", "stop",
                 "reject", "decline", "exit", "clear", "return", "no", "clear all", "reset",
                 "unset", "disable", "ban", "revoke")
_SUCCESS_WORDS = ("buy", "upgrade", "pay", "paid", "join", "yes", "confirm", "next", "approve",
                  "activate", "premium", "try again", "retry", "login", "connect", "start", "done",
                  "save", "saved", "apply", "select all", "open", "add", "search", "download",
                  "all", "audio", "play", "contact", "plans", "trial", "free", "refresh",
                  "preview", "create", "new", "enable", "top", "left", "right", "below", "down",
                  "set", "update", "continue", "proceed", "go")


def _plain_label(label: str) -> str:
    return re.sub(r"[^\w\s]", " ", label or "", flags=re.UNICODE).lower()


def auto_style(label: str, callback_data: Any = None) -> str:
    """Colour picked from the button label (used when no colour was chosen explicitly).

    red   = back / close / cancel / remove / clear ...
    green = add / save / search / start / confirm / next ...
    blue  = everything else, but a stable share of the neutral labels is green too, so a
            menu never ends up one single colour (same label = same colour every time)."""
    import zlib
    words = " " + " ".join(_plain_label(label).split()) + " "
    data = callback_data.decode("utf-8", "ignore") if isinstance(callback_data, (bytes, bytearray)) \
        else str(callback_data or "")
    data = data.lower()
    if any(f" {w} " in words for w in _DANGER_WORDS) or data.startswith(("close", "cancel", "admin_close", "srch_close")):
        return "danger"
    lead = (label or "").lstrip()
    if lead.startswith(("🔙", "👈")):
        return "danger"
    if lead.startswith("✅") or any(f" {w} " in words for w in _SUCCESS_WORDS) \
            or data.startswith(("buy", "fs_retry")):
        return "success"
    return "success" if zlib.crc32(words.strip().encode("utf-8")) % 3 == 0 else "primary"


def _norm_style(style: Optional[str]) -> Optional[str]:
    if not style:
        return None
    style = _STYLE_ALIASES.get(str(style).lower(), str(style).lower())
    return style if style in _STYLE_FLAGS else None


def btn(text: str, callback_data: Any = None, url: str = None, style: str = None, **kwargs):
    """
    Inline button with a colour.   style = "success" (green) / "danger" (red) / "primary" (blue)
    (also accepted: "green" / "red" / "blue").  No style = colour picked from the label.
    """
    from pyrogram.types import InlineKeyboardButton
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if url is not None:
        kwargs["url"] = url
    button = InlineKeyboardButton(text, **kwargs)
    set_style(button, style)
    return button


def url_btn(text: str, url: str, style: str = None, **kwargs):
    """Inline URL button (opens a link). Same colours as btn()."""
    return btn(text, url=url, style=style, **kwargs)


def set_style(button, style: Optional[str]):
    """Remember the colour on an existing button (the colour is added when the button is sent)."""
    try:
        button._premium_style = _norm_style(style)
    except Exception:  # pragma: no cover
        pass
    return button


def _raw_has_slot(raw, name: str) -> bool:
    for klass in type(raw).__mro__:
        if name in getattr(klass, "__slots__", ()):
            return True
    return hasattr(raw, name)


def _style_class():
    try:
        from pyrogram.raw import types as raw_types
        return getattr(raw_types, "KeyboardButtonStyle", None)
    except Exception:  # pragma: no cover
        return None


def buttons_enabled() -> bool:
    return os.environ.get("COLOR_BUTTONS", "true").strip().lower() not in ("0", "false", "no", "off")


_warned_style = False


def _decorate_button(button, raw):
    """Adds colour + Premium icon to the RAW button that is about to be sent."""
    global _warned_style
    if raw is None or not buttons_enabled():
        return raw
    klass = _style_class()
    if klass is None or not _raw_has_slot(raw, "style"):
        if not _warned_style:
            _warned_style = True
            logger.info("Coloured buttons / button icons are not supported by the installed Pyrogram "
                        "build (needs Bot API 9.4 styles). Buttons are sent without colours. "
                        "Fix: requirements.txt must install kurigram (not pyrofork) - redeploy with "
                        "'Clear build cache'.")
        return raw
    style = _norm_style(getattr(button, "_premium_style", None))
    if style is None:
        style = auto_style(getattr(raw, "text", "") or "", getattr(raw, "data", None))
    old_text = getattr(raw, "text", None)
    icon_id = None
    if is_active() and isinstance(old_text, str):
        new_text, icon_id = split_button_emoji(old_text)
        if icon_id:
            raw.text = new_text
    for attempt in ((style, icon_id), (style, None)):
        kwargs = {_STYLE_FLAGS[attempt[0]]: True}
        if attempt[1]:
            kwargs["icon"] = int(attempt[1])
        try:
            raw.style = klass(**kwargs)
            return raw
        except Exception as exc:
            logger.debug("Button style skipped (%s)", exc)
            if icon_id and attempt[1]:
                raw.text = old_text          # icon not possible -> keep the emoji inside the text
                icon_id = None
    return raw


def _patch_buttons() -> bool:
    from pyrogram.types import InlineKeyboardButton
    original = InlineKeyboardButton.write
    if getattr(original, "_premium_wrapped", False):
        return True

    if inspect.iscoroutinefunction(original):
        @functools.wraps(original)
        async def write(self, *args, **kwargs):
            return _decorate_button(self, await original(self, *args, **kwargs))
    else:
        @functools.wraps(original)
        def write(self, *args, **kwargs):
            return _decorate_button(self, original(self, *args, **kwargs))

    write._premium_wrapped = True  # type: ignore[attr-defined]
    InlineKeyboardButton.write = write
    return True


# ─────────────────────────────────────────────────────────────────────────────
# On / off switch, suspend switch and automatic fallback
# ─────────────────────────────────────────────────────────────────────────────

class _State:
    failures = 0
    disabled = False
    bridge_same = 0          # consecutive "message is not modified" answers of the colour bridge
    native_ok = False        # True once the library itself is known to colour the buttons


_suspended: "contextvars.ContextVar[bool]" = contextvars.ContextVar("premium_emoji_suspended", default=False)


def suspend():
    """Turn the emoji conversion off for the current task (returns a token for resume())."""
    return _suspended.set(True)


def resume(token) -> None:
    try:
        _suspended.reset(token)
    except Exception:  # pragma: no cover
        _suspended.set(False)


@contextmanager
def plain():
    """with premium_emoji.plain():  ... messages sent inside keep their texts untouched
    (used for the user's saved content, which must never be changed)."""
    token = suspend()
    try:
        yield
    finally:
        resume(token)


def env_enabled() -> bool:
    return os.environ.get("PREMIUM_EMOJI", "true").strip().lower() not in ("0", "false", "no", "off")


def is_active() -> bool:
    return env_enabled() and not _State.disabled and has_premium_ids()


def reset_state() -> None:
    _State.failures = 0
    _State.disabled = False


def _note_success() -> None:
    _State.failures = 0


def _note_failure(exc: Exception) -> None:
    _State.failures += 1
    logger.warning("Premium emoji refused by Telegram (%s) - sent with normal emoji instead.", exc)
    if _State.failures >= _MAX_FAILURES:
        _State.disabled = True
        logger.error(
            "Premium emoji switched OFF after %d refusals in a row. The owner account of this bot "
            "needs Telegram Premium and every emoji_id must be a valid custom emoji id. "
            "Restart the bot after fixing it.", _MAX_FAILURES)


def _looks_like_emoji_error(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    if "floodwait" in name or "flood" in name:
        return False
    message = (str(exc) + " " + name).lower().replace("_", " ")
    if "not modified" in message:
        return False
    return any(hint in message for hint in _ERROR_HINTS)


def is_supported() -> bool:
    """True when the installed Pyrogram can send custom emoji (Pyrogram 2.x / Pyrofork)."""
    try:
        from pyrogram.raw import types as raw_types
        return hasattr(raw_types, "MessageEntityCustomEmoji")
    except Exception:
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Wrapping the Client's send / edit methods (done once, from install())
# ─────────────────────────────────────────────────────────────────────────────

# method name -> text argument
_METHODS = {
    "send_message": "text",
    "edit_message_text": "text",
    "send_photo": "caption",
    "send_video": "caption",
    "send_animation": "caption",
    "send_document": "caption",
    "send_audio": "caption",
    "send_voice": "caption",
    "edit_message_caption": "caption",
}


def _mode_name(mode, client) -> Optional[str]:
    if mode is None:
        mode = getattr(client, "parse_mode", None)
    if mode is None:
        return None
    name = getattr(mode, "name", None) or str(mode)
    return str(name).upper().split(".")[-1]


def _html_capable(mode, client) -> bool:
    return _mode_name(mode, client) in ("HTML", "DEFAULT")


def _premiumize(self, bound, text_arg: str) -> bool:
    """Rewrite the text / caption (and a media caption) inside `bound`. True if anything changed."""
    args = bound.arguments
    changed = False

    text = args.get(text_arg)
    if isinstance(text, str) and text and _html_capable(args.get("parse_mode"), self):
        new_text = html_with_premium(text)
        if new_text != text:
            args[text_arg] = new_text
            changed = True

    media = args.get("media")                       # edit_message_media(InputMedia...)
    if media is not None and not isinstance(media, (list, tuple)):
        caption = getattr(media, "caption", None)
        if isinstance(caption, str) and caption and _html_capable(getattr(media, "parse_mode", None), self):
            new_caption = html_with_premium(caption)
            if new_caption != caption:
                new_media = copy.copy(media)
                new_media.caption = new_caption
                args["media"] = new_media
                changed = True
    return changed


def _markup_arg(sig, self, args, kwargs):
    """The InlineKeyboardMarkup passed to a wrapped send / edit call (or None)."""
    from pyrogram.types import InlineKeyboardMarkup
    bound = sig.bind(self, *args, **kwargs)
    markup = bound.arguments.get("reply_markup")
    return markup if isinstance(markup, InlineKeyboardMarkup) else None


# ─────────────────────────────────────────────────────────────────────────────
# Colour bridge: colours a message that the library sent without button styles
# ─────────────────────────────────────────────────────────────────────────────

def bridge_mode() -> str:
    mode = os.environ.get("COLOR_BRIDGE", "auto").strip().lower()
    if mode in ("0", "false", "no", "off", "never"):
        return "off"
    if mode in ("always", "on", "true", "1", "yes"):
        return "always"
    return "auto"


def bridge_enabled() -> bool:
    if not buttons_enabled():
        return False
    mode = bridge_mode()
    if mode == "off":
        return False
    if mode == "auto" and _State.native_ok:
        return False
    return True


def _button_to_api(button) -> Optional[dict]:
    """Pyrogram InlineKeyboardButton -> Bot API dict (None = a button kind the bridge can't copy)."""
    text = str(getattr(button, "text", "") or "")
    if not text:
        return None
    for attr in ("login_url", "user_id", "pay", "callback_game", "copy_text",
                 "switch_inline_query_chosen_chat"):
        if getattr(button, attr, None):
            return None
    entry: Dict[str, Any] = {}
    data = getattr(button, "callback_data", None)
    url = getattr(button, "url", None)
    web_app = getattr(button, "web_app", None)
    sw = getattr(button, "switch_inline_query", None)
    sw_cur = getattr(button, "switch_inline_query_current_chat", None)
    if data is not None:
        if isinstance(data, (bytes, bytearray)):
            data = bytes(data).decode("utf-8", "ignore")
        entry["callback_data"] = str(data)
    elif url:
        entry["url"] = str(url)
    elif web_app is not None and getattr(web_app, "url", None):
        entry["web_app"] = {"url": str(web_app.url)}
    elif sw is not None:
        entry["switch_inline_query"] = str(sw)
    elif sw_cur is not None:
        entry["switch_inline_query_current_chat"] = str(sw_cur)
    else:
        return None
    style = _norm_style(getattr(button, "_premium_style", None)) or auto_style(text, data)
    icon_id = None
    if is_active():
        new_text, icon_id = split_button_emoji(text)
        if icon_id:
            text = new_text
    entry["text"] = text
    entry["style"] = style
    if icon_id:
        entry["icon_custom_emoji_id"] = str(icon_id)
    return entry


def markup_to_api_rows(markup) -> Optional[list]:
    rows = []
    for row in getattr(markup, "inline_keyboard", None) or []:
        out = []
        for button in row:
            item = _button_to_api(button)
            if item is None:
                return None
            out.append(item)
        if out:
            rows.append(out)
    return rows or None


def _bridge_post(token: str, chat_id: int, message_id: int, rows: list) -> str:
    import requests
    url = f"https://api.telegram.org/bot{token}/editMessageReplyMarkup"
    attempts = [rows]
    if any("icon_custom_emoji_id" in b for row in rows for b in row):
        attempts.append([[{k: v for k, v in b.items() if k != "icon_custom_emoji_id"} for b in row]
                         for row in rows])
    verdict = "error"
    for attempt in attempts:
        try:
            res = requests.post(url, json={"chat_id": chat_id, "message_id": message_id,
                                           "reply_markup": {"inline_keyboard": attempt}}, timeout=10)
            data = res.json() if res.content else {}
        except Exception as exc:                      # network problem: never break the bot
            logger.debug("Colour bridge request failed (%s)", exc)
            return "error"
        if data.get("ok"):
            return "ok"
        desc = str(data.get("description", "")).lower()
        if "not modified" in desc:
            return "same"
        logger.debug("Colour bridge refused: %s", desc)
        verdict = desc
    return verdict


_bridge_tasks: set = set()


async def _bridge_task(token: str, chat_id: int, message_id: int, rows: list) -> None:
    import asyncio
    verdict = await asyncio.to_thread(_bridge_post, token, chat_id, message_id, rows)
    if verdict == "same":
        _State.bridge_same += 1
        if _State.bridge_same >= 3:
            if not _State.native_ok:
                logger.info("Button colours: the Pyrogram build colours buttons itself - "
                            "colour bridge switched off (COLOR_BRIDGE=always keeps it on).")
            _State.native_ok = True
    elif verdict == "ok":
        _State.bridge_same = 0
        _State.native_ok = False


def schedule_bridge(client, result, markup) -> None:
    """Colour the buttons of the message `result` (fire and forget, never raises)."""
    try:
        if markup is None or not bridge_enabled():
            return
        chat = getattr(result, "chat", None)
        message_id = getattr(result, "id", None)
        token = getattr(client, "bot_token", None)
        if not (chat and message_id and token):
            return
        rows = markup_to_api_rows(markup)
        if not rows:
            return
        import asyncio
        task = asyncio.get_running_loop().create_task(
            _bridge_task(token, int(chat.id), int(message_id), rows))
        _bridge_tasks.add(task)
        task.add_done_callback(_bridge_tasks.discard)
    except Exception as exc:  # pragma: no cover
        logger.debug("Colour bridge skipped (%s)", exc)


async def _call_with_premium(original, sig, self, args, kwargs, text_arg: str):
    """The original send / edit call, with Premium emoji when they are active (+ fallback)."""
    if not is_active() or _suspended.get():
        return await original(self, *args, **kwargs)
    try:
        bound = sig.bind(self, *args, **kwargs)
        changed = _premiumize(self, bound, text_arg)
    except Exception as exc:  # never let the emoji layer break a message
        logger.debug("Premium emoji skipped (%s)", exc)
        changed = False
    if not changed:
        return await original(self, *args, **kwargs)
    try:
        result = await original(*bound.args, **bound.kwargs)
    except Exception as exc:
        if not _looks_like_emoji_error(exc):
            raise
        _note_failure(exc)
        return await original(self, *args, **kwargs)      # same message, normal emoji
    _note_success()
    return result


def _make_wrapper(original, text_arg: str):
    sig = inspect.signature(original)

    @functools.wraps(original)
    async def wrapper(self, *args, **kwargs):
        if not getattr(self, "bot_token", None):
            return await original(self, *args, **kwargs)     # user sessions: untouched
        try:
            markup = _markup_arg(sig, self, args, kwargs)
        except Exception:
            markup = None
        result = await _call_with_premium(original, sig, self, args, kwargs, text_arg)
        if markup is not None:
            schedule_bridge(self, result, markup)
        return result

    wrapper._premium_wrapped = True  # type: ignore[attr-defined]
    return wrapper


def install() -> None:
    """Wrap the Client's send / edit methods + buttons (idempotent). Call once at start-up."""
    if not is_supported():
        logger.warning("Premium emoji: the installed Pyrogram has no custom emoji support "
                       "(install pyrofork). Normal emoji everywhere.")
        return
    from pyrogram import Client
    patched = []
    for name, text_arg in _METHODS.items():
        original = getattr(Client, name, None)
        if original is None or getattr(original, "_premium_wrapped", False):
            continue
        setattr(Client, name, _make_wrapper(original, text_arg))
        patched.append(name)
    for extra in ("edit_message_media", "edit_message_reply_markup"):
        original = getattr(Client, extra, None)
        if original is not None and not getattr(original, "_premium_wrapped", False):
            setattr(Client, extra, _make_wrapper(original, "__none__"))
            patched.append(extra)
    try:
        _patch_buttons()
    except Exception as exc:  # pragma: no cover
        logger.warning("Button colours could not be enabled (%s).", exc)

    ids = len(compile_emojis(configured_emojis())[1])
    if not env_enabled():
        logger.info("Premium emoji: OFF (PREMIUM_EMOJI=false) - normal emoji everywhere.")
    elif not ids:
        logger.info("Premium emoji: no emoji_id set in emoji_config.py yet - normal emoji everywhere.")
    else:
        logger.info("Premium emoji: ON (%d emoji ids configured, %d client methods wrapped).",
                    ids, len(patched))


# ─────────────────────────────────────────────────────────────────────────────
# Optional: send one plain-text message with explicit emoji entities
# ─────────────────────────────────────────────────────────────────────────────

async def send_premium_message(client, chat_id, text: str, **kwargs):
    """send_message() of a PLAIN text (parse_mode disabled) with custom emoji entities."""
    from pyrogram import enums
    entities = build_custom_emoji_entities(text) if (env_enabled() and is_supported()) else []
    if entities:
        try:
            return await client.send_message(chat_id, text, entities=entities,
                                             parse_mode=enums.ParseMode.DISABLED, **kwargs)
        except Exception as exc:
            if not _looks_like_emoji_error(exc):
                raise
            _note_failure(exc)
    return await client.send_message(chat_id, text, parse_mode=enums.ParseMode.DISABLED, **kwargs)


# ─────────────────────────────────────────────────────────────────────────────
# Raw Bot-API buttons (dict rows)  ->  Premium icon on every coloured button
# ─────────────────────────────────────────────────────────────────────────────
# Many cards / panels / search lists are sent straight to api.telegram.org with plain dict
# buttons ({"text": "📥 All Episodes", "callback_data": ..., "style": "primary"}); those never
# went through the Pyrogram button patch, so they had colours but NO Premium emoji icon.
# install_api_icons() fixes all of them in one place: for every api.telegram.org request it turns
# the leading configured emoji of a coloured button into icon_custom_emoji_id. If Telegram refuses
# the icons, the very same request is repeated untouched, so nothing can break.

def decorate_api_rows(rows):
    """Copy of dict-button rows where a leading Premium emoji became an icon. (rows, changed)"""
    if not isinstance(rows, list) or not is_active():
        return rows, False
    changed = False
    out_rows = []
    for row in rows:
        if not isinstance(row, list):
            return rows, False
        new_row = []
        for b in row:
            if (isinstance(b, dict) and isinstance(b.get("text"), str) and "style" in b
                    and not b.get("icon_custom_emoji_id")):
                new_text, icon_id = split_button_emoji(b["text"])
                if icon_id:
                    b = dict(b, text=new_text, icon_custom_emoji_id=str(icon_id))
                    changed = True
            new_row.append(b)
        out_rows.append(new_row)
    return (out_rows if changed else rows), changed


def _decorate_reply_markup(rm):
    if isinstance(rm, dict) and isinstance(rm.get("inline_keyboard"), list):
        rows, changed = decorate_api_rows(rm["inline_keyboard"])
        if changed:
            return dict(rm, inline_keyboard=rows), True
    return rm, False


def _files_retryable(files) -> bool:
    if not files:
        return True
    try:
        for v in (files.values() if isinstance(files, dict) else files):
            item = v[1] if isinstance(v, tuple) and len(v) > 1 else v
            if isinstance(v, tuple) and len(v) == 2 and isinstance(v[1], tuple):
                item = v[1][1] if len(v[1]) > 1 else None
            if not isinstance(item, (bytes, bytearray)):
                return False
        return True
    except Exception:
        return False


def _api_answer(resp):
    """(ok, description) of a Bot API response."""
    try:
        body = resp.json() if resp.content else {}
        return bool(body.get("ok")), str(body.get("description") or "").lower()
    except Exception:
        return resp.status_code == 200, ""


def install_api_icons() -> None:
    """Patch requests.post once so every Bot-API call with coloured dict buttons gets icons."""
    import json as _json
    try:
        import requests
    except Exception:  # pragma: no cover
        return
    original = requests.post
    if getattr(original, "_premium_icons", False):
        return

    def post(url, data=None, json=None, **kwargs):
        try:
            eligible = (isinstance(url, str) and "api.telegram.org/bot" in url
                        and is_active() and buttons_enabled() and _files_retryable(kwargs.get("files")))
            if eligible:
                new_json, new_data, changed = json, data, False
                if isinstance(json, dict) and "reply_markup" in json:
                    rm, ch = _decorate_reply_markup(json["reply_markup"])
                    if ch:
                        new_json, changed = dict(json, reply_markup=rm), True
                elif isinstance(data, dict) and isinstance(data.get("reply_markup"), str):
                    try:
                        rm, ch = _decorate_reply_markup(_json.loads(data["reply_markup"]))
                    except Exception:
                        rm, ch = None, False
                    if ch:
                        new_data, changed = dict(data, reply_markup=_json.dumps(rm)), True
                if changed:
                    resp = original(url, data=new_data, json=new_json, **kwargs)
                    ok, desc = _api_answer(resp)
                    if ok or "not modified" in desc or not any(h in desc for h in _ERROR_HINTS):
                        return resp
                    logger.warning("Premium icons refused by Telegram (%s) - resent without icons.", desc)
        except Exception as exc:  # never let the helper break a request
            logger.debug("api icon helper skipped: %s", exc)
        return original(url, data=data, json=json, **kwargs)

    post._premium_icons = True  # type: ignore[attr-defined]
    requests.post = post
    logger.info("Premium icons for raw Bot-API buttons: enabled")
