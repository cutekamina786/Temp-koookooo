#For table formatting in Story Page.

import html as _html
import io
import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import requests

log = logging.getLogger("rich_card")

Pair = Tuple[Any, Any]
_API = "https://api.telegram.org/bot{token}/{method}"
_EMOJI_RE = re.compile(r"<tg-emoji[^>]*>(.*?)</tg-emoji>", re.S)
_COVER_MEDIA_ID = "cover"


class RichMessageError(RuntimeError):
    """Telegram refused a rich message. `description` is Telegram's own text."""

    def __init__(self, description: str, method: str = ""):
        super().__init__(f"{method}: {description}" if method else description)
        self.description = description
        self.method = method

    @property
    def not_modified(self) -> bool:
        return "not modified" in self.description.lower()


# ─────────────────────────────────────────────────────────────────────────────
# HTML builders (Rich HTML style)
# ─────────────────────────────────────────────────────────────────────────────

def esc(value: Any) -> str:
    """Escape dynamic text for Rich HTML (only & < > matter)."""
    return _html.escape(str(value), quote=False)


def _label_html(label: str) -> str:
    """'👤 Author' -> '<tg-emoji emoji-id=ID>👤</tg-emoji> Author' when a Premium emoji is configured."""
    try:
        import premium_emoji
        rest, emoji_id = premium_emoji.split_button_emoji(label)
        if emoji_id:
            emoji_char = label[: len(label) - len(rest)].strip()
            return f'<tg-emoji emoji-id="{emoji_id}">{esc(emoji_char)}</tg-emoji> {esc(rest)}'
    except Exception as exc:                       # never break a card because of an emoji
        log.debug("premium label skipped: %s", exc)
    return esc(label)


def rich_table_html(data: Sequence[Pair], bordered: bool = True, striped: bool = False,
                    compact: bool = False, header: Optional[Tuple[str, str]] = None) -> str:
    """Native Telegram table: label | value rows. Values are escaped here."""
    rows = [(str(k), str(v)) for k, v in (data or [])]
    if not rows:
        return ""
    flags = "".join(f" {name}" for name, on in (("bordered", bordered), ("striped", striped),
                                                ("compact", compact)) if on)
    cell = ' align="left" valign="middle"'
    out = [f"<table{flags}>"]
    if header:
        out.append(f"<tr><th{cell}>{esc(header[0])}</th><th{cell}>{esc(header[1])}</th></tr>")
    for key, value in rows:
        out.append(f"<tr><td{cell}><b>{_label_html(key)}</b></td><td{cell}>{_label_html(value)}</td></tr>")
    out.append("</table>")
    return "".join(out)


def build_card_html(title_html: str, rows: Sequence[Pair], hint_html: str = "") -> str:
    """title paragraph + native table + hint in a quote block (the cover image block is added by
    send_rich_message / edit_rich_message from `cover_url`).
    `title_html` / `hint_html` are already valid Rich HTML (escape dynamic text with esc())."""
    parts = []
    if title_html:
        parts.append(f"<p>{title_html}</p>")
    parts.append(rich_table_html(rows))
    if hint_html:
        parts.append(f"<blockquote>{hint_html}</blockquote>")      # shown as a Telegram quote
    return "".join(parts)


_CUSTOM_EMOJI_FULL = re.compile(r'<tg-emoji[^>]*emoji-id="(\d+)"[^>]*>(.*?)</tg-emoji>', re.S)
# 0 = <tg-emoji emoji-id="ID">😀</tg-emoji>   1 = <img src="tg://emoji?id=ID" alt="😀"/>   2 = plain emoji
_GOOD_EMOJI_MODE = 0


def _emoji_body(html_body: str, mode: int) -> str:
    if mode <= 0:
        return html_body
    if mode == 1:
        return _CUSTOM_EMOJI_FULL.sub(
            lambda m: f'<img src="tg://emoji?id={m.group(1)}" alt="{_html.escape(m.group(2), quote=True)}"/>',
            html_body or "")
    return strip_custom_emoji(html_body)


def strip_custom_emoji(html_text: str) -> str:
    """<tg-emoji ...>😀</tg-emoji> -> 😀 (used when the bot may not send custom emoji)."""
    return _EMOJI_RE.sub(lambda m: m.group(1), html_text or "")


# ─────────────────────────────────────────────────────────────────────────────
# Cover download (only used when Telegram can not fetch the cover URL itself)
# ─────────────────────────────────────────────────────────────────────────────

def fetch_cover_bytes(cover_url: str) -> Optional[bytes]:
    """Download the cover and shrink it to a normal Telegram sized JPEG. None if impossible."""
    if not cover_url:
        return None
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://kukufm.com/",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    urls = [cover_url]
    if "amazonaws.com" in cover_url and not cover_url.startswith("https://images.cdn.kukufm.com/"):
        urls.insert(0, f"https://images.cdn.kukufm.com/{cover_url}")
    data = None
    for url in urls:
        try:
            res = requests.get(url, headers=headers, timeout=(4, 10))
            if res.status_code == 200 and len(res.content) > 500:
                data = res.content
                break
        except Exception as exc:
            log.debug("Cover fetch failed (%s): %s", url, exc)
    if not data:
        return None
    try:                                           # Telegram wants JPEG, keep it small
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        img.load()
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.thumbnail((1280, 1280))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85, optimize=True)
        return buf.getvalue()
    except Exception as exc:
        log.debug("Cover re-encode skipped: %s", exc)
        return data


# ─────────────────────────────────────────────────────────────────────────────
# Bot API calls
# ─────────────────────────────────────────────────────────────────────────────

def _strip_styles(rows: Optional[list]) -> Optional[list]:
    if not rows:
        return rows
    return [[{k: v for k, v in b.items() if k not in ("style", "icon_custom_emoji_id")} for b in row]
            for row in rows]


def _call(token: str, method: str, fields: Dict[str, Any], rich: Dict[str, Any],
          rows: Optional[list], cover_bytes: Optional[bytes]) -> Dict[str, Any]:
    """One HTTP call. Raises RichMessageError with Telegram's description when ok is false."""
    url = _API.format(token=token, method=method)
    try:
        if cover_bytes:                                        # multipart: attach://cover
            data = {k: (v if isinstance(v, str) else json.dumps(v)) for k, v in fields.items()}
            data["rich_message"] = json.dumps(rich)
            if rows:
                data["reply_markup"] = json.dumps({"inline_keyboard": rows})
            res = requests.post(url, data=data,
                                files={_COVER_MEDIA_ID: ("cover.jpg", cover_bytes, "image/jpeg")},
                                timeout=(5, 30))
        else:
            payload = dict(fields)
            payload["rich_message"] = rich
            if rows:
                payload["reply_markup"] = {"inline_keyboard": rows}
            res = requests.post(url, json=payload, timeout=(5, 20))
        body = res.json() if res.content else {}
    except requests.RequestException as exc:
        raise RichMessageError(f"network error: {exc}", method) from exc
    except ValueError as exc:
        raise RichMessageError(f"invalid response (HTTP {res.status_code})", method) from exc
    if not body.get("ok"):
        raise RichMessageError(str(body.get("description") or f"HTTP {res.status_code}"), method)
    return body.get("result") or {}


def _rich_request(token: str, method: str, fields: Dict[str, Any], html_body: str,
                  rows: Optional[list], cover_url: Optional[str],
                  cover_loader: Callable[[str], Optional[bytes]] = fetch_cover_bytes) -> Dict[str, Any]:
    """Run sendRichMessage / editMessageText(rich_message) and repair the three usual rejections:
      * custom emoji not allowed for this bot       -> same message with plain emoji
      * Telegram can not fetch the cover URL        -> cover uploaded with the request (attach://)
      * button colours rejected                     -> same buttons without colour
    Anything else (or a second failure of the same kind) is raised as RichMessageError."""
    global _GOOD_EMOJI_MODE
    emoji_mode = _GOOD_EMOJI_MODE if "tg-emoji" in html_body else 2
    upload_cover = False
    plain_buttons = False
    last: Optional[RichMessageError] = None
    cover_words = ("photo", "image", "wrong file", "http url", "failed to get", "wrong type", "media",
                   "web page content")
    for _ in range(8):
        body = _emoji_body(html_body, emoji_mode)
        rich: Dict[str, Any] = {"html": body}
        cover_bytes = None
        if cover_url:
            src = cover_url
            if upload_cover:
                cover_bytes = cover_loader(cover_url)
                if not cover_bytes:
                    raise last or RichMessageError("cover image could not be downloaded", method)
                src = f"tg://photo?id={_COVER_MEDIA_ID}"
                rich["media"] = [{"id": _COVER_MEDIA_ID,
                                  "media": {"type": "photo", "media": f"attach://{_COVER_MEDIA_ID}"}}]
            # the photo block is always the first block of the message
            rich["html"] = f'<img src="{_html.escape(src, quote=True)}"/>' + body
        try:
            result = _call(token, method, fields, rich,
                           _strip_styles(rows) if plain_buttons else rows, cover_bytes)
            if "tg-emoji" in html_body and emoji_mode < 2:
                _GOOD_EMOJI_MODE = emoji_mode          # remember a Premium syntax only, never "plain"
                if result.get("rich_message") and "custom_emoji" not in json.dumps(result["rich_message"]):
                    log.warning("Rich message sent, but Telegram removed the Premium emoji (chat %s, type %s). "
                                "The bot owner needs Telegram Premium; channels/groups may also be restricted.",
                                fields.get("chat_id"), (result.get("chat") or {}).get("type"))
            return result
        except RichMessageError as exc:
            last = exc
            desc = exc.description.lower()
            if exc.not_modified:
                raise
            can_downgrade = emoji_mode < 2 and "tg-emoji" in html_body
            emoji_error = any(w in desc for w in ("emoji", "document_invalid", "document invalid"))
            cover_error = bool(cover_url) and not emoji_error and any(w in desc for w in cover_words)
            # a cover problem is checked first, so that it can never switch the Premium emoji off
            if cover_error and not upload_cover:
                upload_cover = True
            elif can_downgrade and not cover_error and (emoji_error or any(
                    w in desc for w in ("entit", "unsupported", "unknown tag", "can't parse"))):
                log.warning("Rich message: Premium emoji syntax %d refused (%s) - trying the next one",
                            emoji_mode, exc.description)
                emoji_mode += 1
            elif cover_url and upload_cover and any(
                    w in desc for w in ("photo", "image", "media", "file")):
                raise                                           # upload refused too: report it
            elif not plain_buttons and rows and any(w in desc for w in ("style", "button", "icon")):
                plain_buttons = True
            else:
                raise
    raise last or RichMessageError("unknown error", method)


def send_rich_message(token: str, chat_id: int, html_body: str, rows: Optional[list] = None,
                      reply_to: Optional[int] = None, cover_url: Optional[str] = None,
                      cover_loader: Callable[[str], Optional[bytes]] = fetch_cover_bytes) -> Dict[str, Any]:
    """sendRichMessage. Returns the sent Message dict, raises RichMessageError."""
    fields: Dict[str, Any] = {"chat_id": int(chat_id)}
    if reply_to:
        fields["reply_parameters"] = {"message_id": int(reply_to), "allow_sending_without_reply": True}
    return _rich_request(token, "sendRichMessage", fields, html_body, rows, cover_url, cover_loader)


def edit_rich_message(token: str, chat_id: int, message_id: int, html_body: str,
                      rows: Optional[list] = None, cover_url: Optional[str] = None,
                      cover_loader: Callable[[str], Optional[bytes]] = fetch_cover_bytes) -> Dict[str, Any]:
    """editMessageText with rich_message (there is no editRichMessage method).
    "message is not modified" counts as success and returns {}."""
    fields = {"chat_id": int(chat_id), "message_id": int(message_id)}
    try:
        return _rich_request(token, "editMessageText", fields, html_body, rows, cover_url, cover_loader)
    except RichMessageError as exc:
        if exc.not_modified:
            return {}
        raise
