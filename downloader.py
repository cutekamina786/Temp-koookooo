import re
import json
import logging
import time
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Any, Callable

import requests

from config import config
from helpers import sanitize_filename
import ffmpeg_setup
from urllib.parse import urljoin, urlparse
from show_meta import (
    extract_stats, title_candidates, split_titles, combine_title, genres_to_english,
    english_only_genres, is_latin_text, has_non_latin, format_plays, format_rating,
    english_title_from_local, local_title_from_english, stats_from_html, extract_status,
)

log = logging.getLogger("downloader")


class DownloadCancelled(Exception):
    """Raised inside a download when the user pressed Cancel / Pause (/cancel)."""


# A NEW refresh token set by the owner must be used by every live session INSTANTLY (also by downloads
# that are already running) - the old token is dropped. Sessions compare their version with this one.
_TOKEN_STATE = {"ver": 0, "token": ""}

SUPPORTED_LANGUAGES = [
    "all",
    "tamil",
    "hindi",
    "english",
    "malayalam",
    "telugu",
    "kannada",
    "bengali",
    "marathi",
    "gujarati",
]

ALL_SEARCH_LANGUAGES = [
    "tamil",
    "hindi",
    "english",
    "malayalam",
    "telugu",
    "kannada",
    "bengali",
    "marathi",
    "gujarati",
]

LANG_ALIASES = {
    "tamil": {"tamil", "ta", "ta-in", "tam"},
    "hindi": {"hindi", "hi", "hi-in", "hin"},
    "english": {"english", "en", "en-in", "en-us", "eng"},
    "malayalam": {"malayalam", "ml", "ml-in", "mal"},
    "telugu": {"telugu", "te", "te-in", "tel"},
    "kannada": {"kannada", "kn", "kn-in", "kan"},
    "bengali": {"bengali", "bangla", "bn", "bn-in", "ben"},
    "marathi": {"marathi", "mr", "mr-in", "mar"},
    "gujarati": {"gujarati", "gu", "gu-in", "guj"},
}

LANG_ACCEPT_HEADERS = {
    "tamil": "ta-IN,ta;q=0.9,en;q=0.5",
    "hindi": "hi-IN,hi;q=0.9,en;q=0.5",
    "english": "en-IN,en;q=0.9",
    "malayalam": "ml-IN,ml;q=0.9,en;q=0.5",
    "telugu": "te-IN,te;q=0.9,en;q=0.5",
    "kannada": "kn-IN,kn;q=0.9,en;q=0.5",
    "bengali": "bn-IN,bn;q=0.9,en;q=0.5",
    "marathi": "mr-IN,mr;q=0.9,en;q=0.5",
    "gujarati": "gu-IN,gu;q=0.9,en;q=0.5",
}


def extract_show_language(show: Dict[str, Any]) -> str:
    for key in ("language", "lang", "content_language", "show_language", "audio_language"):
        val = show.get(key)
        if isinstance(val, dict):
            val = (
                val.get("name")
                or val.get("title")
                or val.get("code")
                or val.get("slug")
                or ""
            )
        if val:
            return str(val).strip().lower()

    slug = str(show.get("slug") or "").lower()
    for lang_name in ALL_SEARCH_LANGUAGES:
        if f"-{lang_name}" in slug or slug.endswith(f"_{lang_name}"):
            return lang_name
    return ""


def normalize_lang_name(raw_lang: str) -> str:
    val = (raw_lang or "").strip().lower()
    if not val:
        return ""
    for canonical, aliases in LANG_ALIASES.items():
        if val in aliases or any(a in val for a in aliases):
            return canonical
    return val


def _extract_show_genres(channel: Dict[str, Any], root_data: Optional[Dict[str, Any]] = None) -> str:
    if not isinstance(channel, dict):
        return ""

    ch = channel
    if isinstance(ch.get("channel"), dict):
        ch = ch["channel"]
    elif isinstance(ch.get("show"), dict):
        ch = ch["show"]

    ignore_words = {
        "none", "null", "n/a", "na", "general", "all", "unknown",
        "audio", "show", "series", "completed", "ongoing", "free", "vip",
        "book summary", "summary", "tamil", "hindi", "english", "malayalam",
    }

    extracted: list[str] = []

    def _add_label(raw: Any):
        if not raw:
            return
        if isinstance(raw, str):
            for part in raw.split(","):
                item = part.strip()
                if not item or item.lower() in ignore_words:
                    continue
                if item.lower() not in {x.lower() for x in extracted}:
                    extracted.append(item)
        elif isinstance(raw, dict):
            # prefer an English label when the API ships one (english name / slug)
            for _ek in ("english_name", "name_en", "title_en", "english_title", "en_name"):
                _ev = raw.get(_ek)
                if isinstance(_ev, str) and _ev.strip() and is_latin_text(_ev):
                    _add_label(_ev.strip())
                    return
            _sv = raw.get("slug")
            if isinstance(_sv, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9 _\-]{1,40}", _sv.strip()):
                _add_label(_sv.strip().replace("-", " ").replace("_", " ").title())
                return
            val = (
                raw.get("title")
                or raw.get("name")
                or raw.get("label")
                or raw.get("genre_name")
                or raw.get("category_name")
                or ""
            )
            if isinstance(val, str) and val.strip():
                _add_label(val.strip())
        elif isinstance(raw, list):
            for elem in raw:
                _add_label(elem)

    # Priority 1: explicit genre fields on the show/channel object
    for key in ("genre", "genres", "primary_genre", "genre_name", "genre_title", "genre_list", "show_genres"):
        if key in ch and ch.get(key):
            _add_label(ch.get(key))
            if extracted:
                return ", ".join(genres_to_english(extracted)[:3])

    # Priority 2: category fields on the show/channel object
    for key in ("category", "categories", "primary_category", "category_name", "category_title"):
        if key in ch and ch.get(key):
            _add_label(ch.get(key))
            if extracted:
                return ", ".join(genres_to_english(extracted)[:3])

    return ", ".join(genres_to_english(extracted)[:3])

def _extract_cover_url(channel: Dict[str, Any]) -> str:
    for k in (
        "original_image",
        "image",
        "thumbnail",
        "cover_image",
        "cover",
        "share_image_url",
        "web_banner",
        "landscape_image",
        "show_image",
    ):
        v = channel.get(k)
        if isinstance(v, dict):
            v = v.get("url") or v.get("src") or v.get("image") or ""
        if v and isinstance(v, str) and v.strip():
            u = v.strip()
            if u.startswith("//"):
                return "https:" + u
            if not u.startswith("http"):
                return f"https://images.cdn.kukufm.com/{u.lstrip('/')}"
            return u
    return ""


# ─────────────────────────────────────────────────────────────────────────────
# Author / metadata extraction helpers (force-load of author name + cover)
# ─────────────────────────────────────────────────────────────────────────────
_AUTHOR_KEYS = (
    "author", "author_name", "authors", "writer", "writer_name", "creator", "creator_name",
    "created_by", "narrator", "artist", "publisher",
)
_ROOT_AUTHOR_KEYS = ("author", "author_name", "authors", "writer", "creator")
_NO_NAME_VALUES = {"", "unknown", "none", "null", "n/a", "na", "-", "--", "undefined", "nan"}


def _clean_name(value: Any) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return "" if text.lower() in _NO_NAME_VALUES else text


def _name_from_obj(obj: Any, _depth: int = 0) -> str:
    """Person name out of a string / dict / list as the KuKu API returns it."""
    if obj is None or _depth > 3:
        return ""
    if isinstance(obj, str):
        return _clean_name(obj)
    if isinstance(obj, (int, float, bool)):
        return ""
    if isinstance(obj, list):
        names = []
        for item in obj:
            nm = _name_from_obj(item, _depth + 1)
            if nm and nm not in names:
                names.append(nm)
            if len(names) >= 2:
                break
        return ", ".join(names)
    if isinstance(obj, dict):
        for key in ("name", "title", "full_name", "display_name", "author_name", "username", "nickname"):
            nm = _clean_name(obj.get(key)) if isinstance(obj.get(key), str) else ""
            if nm:
                return nm
        first = _clean_name(obj.get("first_name"))
        last = _clean_name(obj.get("last_name"))
        if first or last:
            return f"{first} {last}".strip()
        for key in ("user", "profile", "author", "creator"):
            if isinstance(obj.get(key), (dict, list)):
                nm = _name_from_obj(obj.get(key), _depth + 1)
                if nm:
                    return nm
    return ""


def _extract_author(channel: Any, root: Any = None) -> str:
    """Author of a show: the show object first, then the response root, then a deep search of
    the show object (breadth first, so the nearest 'author' wins)."""
    for obj, keys in ((channel, _AUTHOR_KEYS), (root, _ROOT_AUTHOR_KEYS)):
        if isinstance(obj, dict):
            for key in keys:
                if key in obj:
                    nm = _name_from_obj(obj.get(key))
                    if nm:
                        return nm
    if isinstance(channel, dict):
        queue = [channel]
        seen = 0
        while queue and seen < 400:
            node = queue.pop(0)
            seen += 1
            if isinstance(node, dict):
                for key in ("author", "author_name", "writer", "creator", "creator_name"):
                    if key in node:
                        nm = _name_from_obj(node.get(key))
                        if nm:
                            return nm
                queue.extend(v for v in node.values() if isinstance(v, (dict, list)))
            elif isinstance(node, list):
                queue.extend(v for v in node[:20] if isinstance(v, (dict, list)))
    return ""


def _find_node_by_slug(obj: Any, slug: str, show_id: str = "") -> Optional[Dict[str, Any]]:
    """Breadth first search of a JSON tree for the dict that describes the show `slug`."""
    slug = (slug or "").strip().lower()
    show_id = str(show_id or "").strip()
    queue = [obj]
    seen = 0
    while queue and seen < 3000:
        node = queue.pop(0)
        seen += 1
        if isinstance(node, dict):
            node_slug = str(node.get("slug") or "").strip().lower()
            node_id = str(node.get("id") or "").strip()
            if (slug and node_slug == slug) or (show_id and node_id == show_id and node.get("title")):
                return node
            queue.extend(v for v in node.values() if isinstance(v, (dict, list)))
        elif isinstance(node, list):
            queue.extend(v for v in node if isinstance(v, (dict, list)))
    return None


def _parse_shows_from_payload(data: Any) -> List[Dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    found: List[Dict[str, Any]] = []
    for key in ("shows", "channels", "results", "items", "data", "suggestions"):
        val = data.get(key)
        if isinstance(val, list):
            for entry in val:
                if isinstance(entry, dict):
                    if "show" in entry and isinstance(entry["show"], dict):
                        found.append(entry["show"])
                    elif "channel" in entry and isinstance(entry["channel"], dict):
                        found.append(entry["channel"])
                    elif entry.get("slug") or entry.get("title"):
                        found.append(entry)
        elif isinstance(val, dict):
            found.extend(_parse_shows_from_payload(val))

    for sec_key in ("sections", "widgets", "cards"):
        secs = data.get(sec_key)
        if isinstance(secs, list):
            for sec in secs:
                if isinstance(sec, dict):
                    found.extend(_parse_shows_from_payload(sec))
    return found



def get_effective_kuku_refresh_token() -> str:
    try:
        from admin_db import get_setting
        db_tok = (get_setting("kuku_refresh_token", "") or "").strip()
        if db_tok:
            return db_tok
    except Exception:
        pass
    return (config.KUKU_REFRESH_TOKEN or "").strip()


def activate_kuku_refresh_token(new_token: str) -> str:
    """Owner set a NEW token: save it everywhere (db / mongo / env / config) and make every running
    session switch to it at once. The old token is not kept anywhere."""
    tok = set_effective_kuku_refresh_token(new_token)
    try:
        import os
        os.environ["KUKU_REFRESH_TOKEN"] = tok
    except Exception:
        pass
    return tok


def set_effective_kuku_refresh_token(new_token: str) -> str:
    tok = (new_token or "").strip()
    config.KUKU_REFRESH_TOKEN = tok
    _TOKEN_STATE["token"] = tok
    _TOKEN_STATE["ver"] += 1
    try:
        from token_expiry import record_token_set
        record_token_set(tok)          # remember when this token was set (expiry reminder)
    except Exception:
        pass
    try:
        from admin_db import set_setting
        set_setting("kuku_refresh_token", tok)
    except Exception:
        pass
    return tok


class KuKuFMSession:
    BASE_URL = "https://kukufm.com"
    REFRESH_URL = f"{BASE_URL}/api/v1.1/users/get-session-token/"

    def __init__(self, refresh_token: Optional[str] = None):
        self.refresh_token = (refresh_token or get_effective_kuku_refresh_token() or "").strip()
        self.access_token: Optional[str] = None
        self.cloudfront_cookies: Dict[str, str] = {}
        self._lock = threading.Lock()
        self._tok_ver = _TOKEN_STATE["ver"]

        default_lang = (config.KUKU_LANG or "all").strip().lower()
        self.s = requests.Session()
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Linux; arm_64; Android 15; RMX3782) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/150.0.7871.114 YaBrowser/26.8.4.114.00 Mobile Safari/537.36"
            ),
            "x-source-service": "nodejs-web",
            "package-name": "com.vlv.web",
            "accept": "application/json, text/plain, */*",
            "content-type": "application/json",
            "origin": self.BASE_URL,
            "referer": f"{self.BASE_URL}/my-profile",
            "sec-fetch-site": "same-origin",
            "sec-fetch-mode": "cors",
            "sec-fetch-dest": "empty",
        }
        if default_lang and default_lang not in ("all", "any"):
            headers["preferred-lang"] = default_lang
            if default_lang in LANG_ACCEPT_HEADERS:
                headers["accept-language"] = LANG_ACCEPT_HEADERS[default_lang]
        self.s.headers.update(headers)

    @property
    def has_credentials(self) -> bool:
        return bool(self.refresh_token)

    def _sync_token(self) -> None:
        """Switch to the newest owner-set token (drops the old refresh + access token)."""
        if self._tok_ver == _TOKEN_STATE["ver"]:
            return
        self._tok_ver = _TOKEN_STATE["ver"]
        new = (_TOKEN_STATE["token"] or "").strip()
        if new and new != self.refresh_token:
            with self._lock:
                self.refresh_token = new
                self.access_token = None
                self.s.headers.pop("authorization", None)
                try:
                    self.s.cookies.clear(domain=".kukufm.com", path="/", name="jwtToken")
                except Exception:
                    pass
            log.info("KuKuFM session switched to the newly set refresh token")

    def refresh_access_token(self) -> str:
        self._sync_token()
        with self._lock:
            if not self.refresh_token:
                raise ValueError("KukuFM refresh token not configured")

            r = self.s.post(
                self.REFRESH_URL,
                json={"refresh_token": self.refresh_token},
                timeout=15,
            )
            if r.status_code != 200:
                raise RuntimeError(f"Token refresh failed ({r.status_code}): {r.text[:200]}")

            data = r.json()
            new_access = (
                self.s.cookies.get("jwtToken")
                or data.get("access_token")
                or data.get("jwtToken")
                or data.get("token")
            )
            if not new_access:
                raise RuntimeError("No access token in refresh response")

            self.access_token = new_access
            if data.get("refresh_token"):
                self.refresh_token = str(data["refresh_token"]).strip()
                set_effective_kuku_refresh_token(self.refresh_token)

            self.s.headers["authorization"] = f"jwt {self.access_token}"
            self.s.cookies.set("jwtToken", self.access_token, domain=".kukufm.com")
            return self.access_token

    def refresh_cloudfront_cookies(self, sample_url: Optional[str] = None, reset: bool = False) -> bool:
        if reset:
            # CloudFront cookies are valid for ONE story / path only. Cookies kept from a previous
            # episode or story make the CDN answer 403 for the next one, so start clean.
            self.cloudfront_cookies = {}
            try:
                for c in list(self.s.cookies):
                    if c.name.startswith("CloudFront-"):
                        self.s.cookies.clear(c.domain, c.path, c.name)
            except Exception:
                pass
        if sample_url:
            try:
                self.s.head(sample_url, allow_redirects=True, timeout=10)
            except Exception:
                pass

        cf = {c.name: c.value for c in self.s.cookies if c.name.startswith("CloudFront-")}
        if cf:
            self.cloudfront_cookies = cf
            return True
        return False

    def request(self, method: str, url: str, **kwargs) -> requests.Response:
        self._sync_token()
        if self.has_credentials and not self.access_token:
            self.refresh_access_token()

        kwargs.setdefault("timeout", 15)
        r = self.s.request(method, url, **kwargs)

        if r.status_code == 401 and self.has_credentials:
            self.refresh_access_token()
            r = self.s.request(method, url, **kwargs)

        return r

    def get(self, url: str, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self.request("POST", url, **kwargs)

    def _matches_lang(self, show: Dict[str, Any], target_lang: str) -> bool:
        target = (target_lang or "all").strip().lower()
        if not target or target in ("all", "any"):
            return True

        raw_lang = extract_show_language(show) or show.get("_detected_lang", "")
        if not raw_lang:
            return True

        norm = normalize_lang_name(raw_lang)
        return norm == target

    def _query_search_endpoint(self, q: str, pass_lang: Optional[str]) -> List[Dict[str, Any]]:
        encoded_q = requests.utils.quote(q)
        if pass_lang:
            lang_q = requests.utils.quote(pass_lang)
            urls = [
                f"{self.BASE_URL}/api/v2.1/search/?q={encoded_q}&lang={lang_q}&preferred_lang={lang_q}",
                f"{self.BASE_URL}/api/v2.3/search/?q={encoded_q}&lang={lang_q}&preferred_lang={lang_q}",
            ]
        else:
            urls = [
                f"{self.BASE_URL}/api/v2.1/search/?q={encoded_q}",
                f"{self.BASE_URL}/api/v2.3/search/?q={encoded_q}",
            ]

        req_headers: Dict[str, str] = {}
        req_cookies: Dict[str, str] = {}
        if pass_lang:
            req_headers["preferred-lang"] = pass_lang
            if pass_lang in LANG_ACCEPT_HEADERS:
                req_headers["accept-language"] = LANG_ACCEPT_HEADERS[pass_lang]
            req_cookies["preferred_lang"] = pass_lang
            req_cookies["lang"] = pass_lang

        collected: List[Dict[str, Any]] = []
        seen_local = set()

        for u in urls:
            try:
                r = self.get(u, headers=req_headers, cookies=req_cookies, timeout=6)
                if r.status_code == 200:
                    data = r.json()
                    shows = _parse_shows_from_payload(data)
                    if shows:
                        for s in shows:
                            sl = str(s.get("slug") or s.get("id") or "").strip()
                            if sl and sl not in seen_local:
                                seen_local.add(sl)
                                collected.append(s)
                        break
            except Exception:
                continue

        return collected

    def _probe_direct_slugs(self, q: str) -> List[Dict[str, Any]]:
        slug_guess = re.sub(r"[^a-zA-Z0-9]+", "-", q.lower()).strip("-")
        found: List[Dict[str, Any]] = []
        seen_slugs = set()

        def _check_slug(sc: str) -> Optional[Dict[str, Any]]:
            try:
                r_ch = self.get(f"{self.BASE_URL}/api/v2.3/channels/{sc}/", timeout=3)
                if r_ch.status_code == 200:
                    d_ch = r_ch.json()
                    ch_obj = d_ch.get("channel") or d_ch.get("show") or d_ch.get("data") or {}
                    if isinstance(ch_obj, dict) and (ch_obj.get("title") or ch_obj.get("id")):
                        ch_copy = dict(ch_obj)
                        ch_copy.setdefault("slug", sc)
                        return ch_copy
            except Exception:
                pass
            return None

        if slug_guess and len(slug_guess) >= 2:
            candidates = [
                slug_guess,
                f"{slug_guess}-tamil",
                f"{slug_guess}-hindi",
                f"{slug_guess}-malayalam",
                f"{slug_guess}-telugu",
                f"{slug_guess}-kannada",
                f"{slug_guess}-english",
            ]
            with ThreadPoolExecutor(max_workers=4) as ex:
                for res in ex.map(_check_slug, candidates, timeout=4):
                    if res:
                        sl = str(res.get("slug") or "").strip()
                        if sl and sl not in seen_slugs:
                            seen_slugs.add(sl)
                            found.append(res)

        if not found:
            encoded_q = requests.utils.quote(q)
            alt_endpoints = [
                f"{self.BASE_URL}/api/v1/search/autocomplete/?q={encoded_q}",
                f"{self.BASE_URL}/api/v2.0/search/shows/?q={encoded_q}",
                f"{self.BASE_URL}/api/v2.1/search/shows/?q={encoded_q}",
                f"{self.BASE_URL}/api/v2.2/search/?q={encoded_q}",
            ]
            for ep_url in alt_endpoints:
                try:
                    r_alt = self.get(ep_url, timeout=3)
                    if r_alt.status_code == 200:
                        shows_alt = _parse_shows_from_payload(r_alt.json())
                        for s in shows_alt:
                            sl = str(s.get("slug") or s.get("id") or "").strip()
                            if sl and sl not in seen_slugs:
                                seen_slugs.add(sl)
                                found.append(s)
                        if found:
                            break
                except Exception:
                    continue

        if not found:
            try:
                encoded_q = requests.utils.quote(q)
                web_hdrs = {
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    ),
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                }
                r_web = requests.get(f"{self.BASE_URL}/search?q={encoded_q}", headers=web_hdrs, timeout=3)
                if r_web.status_code == 200 and r_web.text:
                    m_next = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r_web.text, flags=re.DOTALL)
                    if m_next:
                        nd = json.loads(m_next.group(1))
                        props = nd.get("props", {}).get("pageProps", {})
                        web_shows = _parse_shows_from_payload(props)
                        for s in web_shows:
                            sl = str(s.get("slug") or s.get("id") or "").strip()
                            if sl and sl not in seen_slugs:
                                seen_slugs.add(sl)
                                found.append(s)
                    if not found:
                        slugs_in_html = re.findall(r'/show/([a-zA-Z0-9\-]+)', r_web.text)
                        unique_slugs = list(dict.fromkeys(slugs_in_html))[:5]
                        if unique_slugs:
                            with ThreadPoolExecutor(max_workers=4) as ex:
                                for res in ex.map(_check_slug, unique_slugs, timeout=4):
                                    if res:
                                        sl = str(res.get("slug") or "").strip()
                                        if sl and sl not in seen_slugs:
                                            seen_slugs.add(sl)
                                            found.append(res)
            except Exception:
                pass

        return found

    def search_shows(self, query: str, lang: Optional[str] = None) -> List[Dict[str, Any]]:
        q = query.strip()
        if not q:
            return []

        target_lang = (lang or config.KUKU_LANG or "all").strip().lower()

        if self.has_credentials and not self.access_token:
            try:
                self.refresh_access_token()
            except Exception:
                pass

        if target_lang in ("all", "any", ""):
            lang_passes: List[Optional[str]] = list(ALL_SEARCH_LANGUAGES) + [None]

            def _fetch_pass(p_lang: Optional[str]) -> Tuple[Optional[str], List[Dict[str, Any]]]:
                return p_lang, self._query_search_endpoint(q, p_lang)

            seen_keys = set()
            collected: List[Dict[str, Any]] = []

            with ThreadPoolExecutor(max_workers=10) as ex:
                future_to_lang = {ex.submit(_fetch_pass, pl): pl for pl in lang_passes}
                slug_future = ex.submit(self._probe_direct_slugs, q)

                deadline = time.time() + 10.0
                for fut in as_completed(future_to_lang, timeout=11):
                    remaining = max(0.1, deadline - time.time())
                    try:
                        pass_lang, raw_shows = fut.result(timeout=remaining)
                    except Exception:
                        continue
                    for show in raw_shows:
                        slug = str(show.get("slug") or show.get("id") or "").strip()
                        if not slug:
                            continue
                        extracted = normalize_lang_name(extract_show_language(show))
                        detected = extracted or normalize_lang_name(pass_lang or "")
                        dedup_key = (slug, detected)
                        if dedup_key in seen_keys:
                            continue
                        if detected and (slug, "") in seen_keys:
                            for existing in collected:
                                if str(existing.get("slug") or existing.get("id") or "").strip() == slug and not existing.get("_detected_lang"):
                                    existing["_detected_lang"] = detected
                            seen_keys.add(dedup_key)
                            continue
                        if not detected and any(k[0] == slug for k in seen_keys):
                            continue

                        item = dict(show)
                        if detected:
                            item["_detected_lang"] = detected
                        seen_keys.add(dedup_key)
                        collected.append(item)

                try:
                    slug_hits = slug_future.result(timeout=4)
                    for show in slug_hits:
                        slug = str(show.get("slug") or show.get("id") or "").strip()
                        detected = normalize_lang_name(extract_show_language(show))
                        if slug and not any(k[0] == slug for k in seen_keys):
                            seen_keys.add((slug, detected))
                            item = dict(show)
                            if detected:
                                item["_detected_lang"] = detected
                            collected.append(item)
                except Exception:
                    pass

            if not collected and " " in q:
                words = [w for w in re.split(r"\s+", q) if len(w) >= 3]
                words.sort(key=len, reverse=True)
                for kw in words[:2]:
                    sub_res = self._query_search_endpoint(kw, None)
                    q_tokens = [t.lower() for t in re.split(r"\s+", q) if len(t) >= 2]
                    for show in sub_res:
                        title_low = str(show.get("title") or "").lower()
                        slug_low = str(show.get("slug") or "").lower()
                        if any(tok in title_low or tok in slug_low for tok in q_tokens):
                            slug = str(show.get("slug") or show.get("id") or "").strip()
                            detected = normalize_lang_name(extract_show_language(show))
                            if slug and (slug, detected) not in seen_keys:
                                seen_keys.add((slug, detected))
                                collected.append(dict(show))
                    if collected:
                        break

            lang_priority = {name: idx for idx, name in enumerate(ALL_SEARCH_LANGUAGES)}

            def _sort_key(s: Dict[str, Any]) -> Tuple[int, str]:
                raw = extract_show_language(s) or s.get("_detected_lang", "")
                norm = normalize_lang_name(raw)
                return (lang_priority.get(norm, 99), str(s.get("title") or "").lower())

            collected.sort(key=_sort_key)
            return collected

        raw_shows = self._query_search_endpoint(q, target_lang)
        if not raw_shows:
            raw_shows = self._probe_direct_slugs(q)
        filtered = []
        seen_slugs = set()
        for show in raw_shows:
            slug = str(show.get("slug") or show.get("id") or "").strip()
            if not slug or slug in seen_slugs:
                continue
            item = dict(show)
            if not extract_show_language(item):
                item["_detected_lang"] = target_lang
            if self._matches_lang(item, target_lang):
                seen_slugs.add(slug)
                filtered.append(item)
        return filtered


class KuKuFM:
    def __init__(
        self,
        slug_or_url: str,
        session: Optional[KuKuFMSession] = None,
        audio_format: Optional[str] = None,
        preferred_lang: Optional[str] = None,
    ):
        from helpers import extract_kukufm_slug, extract_lang_from_url

        url_lang = extract_lang_from_url(slug_or_url)
        self.slug = extract_kukufm_slug(slug_or_url)
        self.audio_format = (audio_format or config.AUDIO_FORMAT).lower()
        self.session = session or KuKuFMSession()
        raw_pref = url_lang or preferred_lang or config.KUKU_LANG or "all"
        self.preferred_lang = normalize_lang_name(raw_pref) if raw_pref.lower() not in ("all", "any") else "all"

        self.show_id: Optional[str] = None
        self.title: str = "Unknown Show"
        self.author: str = ""
        self.genres: str = ""
        self.language: str = ""
        self.description: str = ""
        self.cover_url: str = ""
        self.total_episodes: int = 0
        self.cancel_event = threading.Event()      # set by the bot on Cancel / Pause
        self.plays: int = 0
        self.rating: float = 0.0
        self.rating_count: int = 0
        self.status: str = ""                      # "running" / "completed" / "" (API did not say)
        self.title_en: str = ""
        self.title_local: str = ""
        self._extra_checked: bool = False
        self._episode_cache: Dict[int, Dict[str, Any]] = {}
        self._fetched_pages: set = set()
        self._lock = threading.Lock()

        self._load_show()

    def _lang_headers(self) -> Dict[str, str]:
        if self.preferred_lang and self.preferred_lang not in ("all", "any"):
            hdrs = {"preferred-lang": self.preferred_lang}
            if self.preferred_lang in LANG_ACCEPT_HEADERS:
                hdrs["accept-language"] = LANG_ACCEPT_HEADERS[self.preferred_lang]
            return hdrs
        return {}

    def _lang_cookies(self) -> Dict[str, str]:
        if self.preferred_lang and self.preferred_lang not in ("all", "any"):
            return {"preferred_lang": self.preferred_lang, "lang": self.preferred_lang}
        return {}

    @property
    def episodes(self) -> List[Dict[str, Any]]:
        return [self._episode_cache[k] for k in sorted(self._episode_cache.keys())]

    @staticmethod
    def sanitize(name: str) -> str:
        return sanitize_filename(name)

    def _title_is_placeholder(self) -> bool:
        """True when title is just the slug (raw or decoded) i.e. real title not found yet."""
        t = (self.title or "").strip()
        if not t or t == self.slug:
            return True
        try:
            from urllib.parse import unquote as _unq
            return t == _unq(self.slug).replace("-", " ").strip()
        except Exception:
            return False

    def _slug_title(self) -> str:
        try:
            from urllib.parse import unquote as _unq
            if "%" in self.slug or has_non_latin(self.slug):
                return _unq(self.slug).replace("-", " ").strip()
        except Exception:
            pass
        return ""

    def _apply_extra_meta(self, node: Any, root: Any = None) -> None:
        """Fill plays / rating / English + local title from a show dict (only empty fields)."""
        try:
            if isinstance(node, dict):
                if not self.status:
                    self.status = extract_status(node)
                if not (self.plays and self.rating):
                    st = extract_stats(node, root if isinstance(root, dict) else None)
                    if not self.plays and st["plays"]:
                        self.plays = int(st["plays"])
                    if not self.rating and st["rating"]:
                        self.rating = float(st["rating"])
                    if not self.rating_count and st["rating_count"]:
                        self.rating_count = int(st["rating_count"])
                en, local = split_titles(title_candidates(node), self._slug_title())
                if en and not self.title_en:
                    self.title_en = en
                if local and not self.title_local:
                    self.title_local = local
        except Exception as e:
            log.debug(f"_apply_extra_meta skipped: {e}")

    def _fetch_channel_variant(self, lang: str) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        """Channel API answer for ONE language (headers + query) -> (channel, root) or None."""
        hdrs = {"preferred-lang": lang}
        if lang in LANG_ACCEPT_HEADERS:
            hdrs["accept-language"] = LANG_ACCEPT_HEADERS[lang]
        cks = {"preferred_lang": lang, "lang": lang}
        for ident in [x for x in (self.show_id, self.slug) if x]:
            for ver in ("v2.3", "v2.4"):
                try:
                    r = self.session.get(
                        f"https://kukufm.com/api/{ver}/channels/{ident}/?lang={lang}&preferred_lang={lang}",
                        headers=hdrs, cookies=cks, timeout=8)
                    if not r.ok:
                        continue
                    data = r.json()
                    if not isinstance(data, dict):
                        continue
                    ch = data.get("channel") or data.get("show") or data.get("data") or data
                    if isinstance(ch, dict) and isinstance(ch.get("channel"), dict):
                        ch = ch["channel"]
                    if isinstance(ch, dict) and ch:
                        return ch, data
                except Exception:
                    continue
        return None

    def ensure_extra_meta(self) -> None:
        """Plays / rating, English title + genres, local-language title. Safe to call many times,
        never raises; costs extra requests ONLY for the fields that are still missing."""
        if self._extra_checked:
            return
        self._extra_checked = True
        try:
            lang_now = self.preferred_lang if self.preferred_lang not in ("all", "any", "") else ""
            show_lang = normalize_lang_name(self.language or "") or lang_now
            genres_bad = bool((self.genres or "").strip()) and any(
                has_non_latin(g) for g in (self.genres or "").split(","))
            need_en = (not self.title_en) or genres_bad or not self.get_genres()
            need_local = (not self.title_local) and bool(show_lang) and show_lang != "english"

            jobs = []
            if need_en and lang_now != "english":
                jobs.append("english")
            if need_local and show_lang and show_lang not in jobs and show_lang != lang_now:
                jobs.append(show_lang)
            if jobs:
                with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
                    results = list(ex.map(self._fetch_channel_variant, jobs))
                for lang_job, res in zip(jobs, results):
                    if not res:
                        continue
                    ch, root = res
                    en, local = split_titles(title_candidates(ch), "")
                    if lang_job == "english":
                        if en and not self.title_en:
                            self.title_en = en
                        g = _extract_show_genres(ch, root)
                        if g and is_latin_text(g.replace(",", " ")) and (genres_bad or not self.get_genres()):
                            self.genres = g
                    else:
                        if local and not self.title_local:
                            self.title_local = local
                    self._apply_extra_meta(ch, root)

            # plays / rating still missing -> search result of this show, then the public page
            if not (self.plays and self.rating):
                try:
                    q = self.title_en or (self.title if not self._title_is_placeholder() else self.slug.replace("-", " "))
                    for pass_lang in ([lang_now] if lang_now else []) + [None]:
                        for show in self.session._query_search_endpoint(q, pass_lang):
                            if str(show.get("slug") or "").lower() == self.slug.lower() \
                                    or (self.show_id and str(show.get("id") or "") == str(self.show_id)):
                                self._apply_extra_meta(show)
                                break
                        if self.plays and self.rating:
                            break
                except Exception:
                    pass
            if not (self.plays and self.rating) or (need_local and not self.title_local):
                try:
                    r = self.session.get(f"https://kukufm.com/show/{self.slug}",
                                         headers={"accept": "text/html,application/xhtml+xml",
                                                  "content-type": "text/html"}, timeout=10)
                    if r.ok and r.text:
                        m = re.search(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, flags=re.S)
                        if m:
                            page_json = json.loads(m.group(1))
                            node = _find_node_by_slug(page_json, self.slug, self.show_id or "")
                            if node:
                                self._apply_extra_meta(node, page_json)
                        if need_local and not self.title_local:
                            mt = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', r.text) \
                                or re.search(r'<title[^>]*>([^<]+)</title>', r.text)
                            if mt:
                                import html as _h
                                for piece in re.split(r"\s*[|\u2013\u2014\u2022]\s*|\s+-\s+", _h.unescape(mt.group(1))):
                                    piece = piece.strip()
                                    if piece and has_non_latin(piece) and not is_latin_text(piece) and len(piece) <= 80:
                                        self.title_local = piece
                                        break
                except Exception:
                    pass
            # plays / rating still missing -> public pages of the Kuku TV / Kuku FM domains
            if not (self.plays and self.rating):
                try:
                    import requests as _rq
                    ua = {"User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36",
                          "Accept": "text/html,application/xhtml+xml"}
                    ids = [x for x in (self.slug, self.show_id) if x]
                    urls = []
                    for host in ("kukutv.com", "www.kukutv.com", "kukutv.app", "kukufm.com"):
                        for ident in ids:
                            urls.append(f"https://{host}/show/{ident}")
                    seen_urls = set()
                    for url in urls:
                        if url in seen_urls or (self.plays and self.rating):
                            continue
                        seen_urls.add(url)
                        try:
                            r = _rq.get(url, headers=ua, timeout=(3, 6), allow_redirects=True)
                        except Exception:
                            continue
                        if not r.ok or not r.text:
                            continue
                        st = stats_from_html(r.text)
                        if not self.plays and st["plays"]:
                            self.plays = int(st["plays"])
                        if not self.rating and st["rating"]:
                            self.rating = float(st["rating"])
                        if not self.rating_count and st["rating_count"]:
                            self.rating_count = int(st["rating_count"])
                except Exception as e:
                    log.debug(f"kukutv stats skipped: {e}")
            # ONE of the two titles is still missing -> translate the one we have
            try:
                if show_lang and show_lang != "english":
                    if self.title_local and not self.title_en:
                        self.title_en = english_title_from_local(self.title_local, show_lang)
                    elif self.title_en and not self.title_local:
                        self.title_local = local_title_from_english(self.title_en, show_lang)
                    elif not self.title_en and not self.title_local and self.title:
                        if has_non_latin(self.title):
                            self.title_local = self.title
                            self.title_en = english_title_from_local(self.title, show_lang)
                        else:
                            self.title_en = self.title
                            self.title_local = local_title_from_english(self.title, show_lang)
            except Exception as e:
                log.warning(f"[title] translation step failed: {e}")
            if not self.status:
                log.info(f"[meta] running/completed status not found for '{self.slug}'")
            log.info(f"[title] '{self.slug[:40]}' lang={show_lang or '-'} "
                     f"en={self.title_en!r} local={self.title_local!r}")
            if not (self.plays and self.rating):
                log.info(f"[meta] plays/rating not found for '{self.slug}' "
                         f"(plays={self.plays}, rating={self.rating}, count={self.rating_count})")
        except Exception as e:
            log.debug(f"ensure_extra_meta skipped: {e}")

    def _load_show(self):
        if self.session.has_credentials and not self.session.access_token:
            self.session.refresh_access_token()

        hdrs = self._lang_headers()
        cks = self._lang_cookies()
        lang_qs = f"?lang={self.preferred_lang}&preferred_lang={self.preferred_lang}" if self.preferred_lang not in ("all", "any", "") else ""
        api_url = f"https://kukufm.com/api/v2.3/channels/{self.slug}/{lang_qs}"
        r = self.session.get(api_url, headers=hdrs, cookies=cks)

        if not r.ok and self.slug.isdigit():
            api_url = f"https://kukufm.com/api/v2.4/channels/{self.slug}/{lang_qs}"
            r = self.session.get(api_url, headers=hdrs, cookies=cks)

        if r.ok:
            data = r.json()
            channel = data.get("channel") or data.get("show") or data.get("data") or {}
            if isinstance(channel, dict) and "channel" in channel and isinstance(channel["channel"], dict):
                channel = channel["channel"]
            self.show_id = str(channel.get("id") or self.slug)
            self.title = channel.get("title") or self.slug
            self.author = _extract_author(channel, data)
            raw_lang = extract_show_language(channel) or (self.preferred_lang if self.preferred_lang not in ("all", "any") else "")
            self.language = normalize_lang_name(raw_lang).title() if raw_lang else ""
            self.genres = _extract_show_genres(channel, data)
            self.description = channel.get("description") or ""
            self._apply_extra_meta(channel, data)
            self.cover_url = _extract_cover_url(channel)
            self.total_episodes = int(
                channel.get("n_episodes")
                or channel.get("episodes_count")
                or channel.get("total_episodes")
                or 0
            )
        else:
            self.show_id = self.slug
            try:
                from urllib.parse import unquote as _unq
                self.title = _unq(self.slug).replace("-", " ").strip() or self.slug
            except Exception:
                self.title = self.slug
            self.genres = ""
            if self.preferred_lang not in ("all", "any", ""):
                self.language = self.preferred_lang.title()

        if not self.total_episodes or not self.cover_url or not self._episode_cache:
            self._fetch_page(1)

    def _fetch_page(self, page: int):
        with self._lock:
            if page in self._fetched_pages:
                return
            self._fetched_pages.add(page)

        hdrs = self._lang_headers()
        cks = self._lang_cookies()
        lang_extra = f"&lang={self.preferred_lang}&preferred_lang={self.preferred_lang}" if self.preferred_lang not in ("all", "any", "") else ""
        identifiers = []
        for cand in (self.slug, self.show_id):
            if cand and str(cand).strip() and str(cand).strip() not in identifiers:
                identifiers.append(str(cand).strip())

        data = None
        for ident in identifiers:
            endpoints = [
                f"https://kukufm.com/api/v2.3/channels/{ident}/episodes/?page={page}{lang_extra}",
                f"https://kukufm.com/api/v2.4/channels/{ident}/episodes/?page={page}{lang_extra}",
                f"https://kukufm.com/api/v2.0/channels/{ident}/episodes/?page={page}{lang_extra}",
            ]
            for url in endpoints:
                try:
                    r = self.session.get(url, headers=hdrs, cookies=cks)
                    if r.ok:
                        parsed = r.json()
                        if isinstance(parsed, dict):
                            batch_cand = (
                                parsed.get("episodes")
                                or parsed.get("items")
                                or parsed.get("results")
                                or (parsed.get("data", {}).get("episodes") if isinstance(parsed.get("data"), dict) else None)
                                or []
                            )
                            if batch_cand or parsed.get("channel") or parsed.get("show") or parsed.get("n_episodes"):
                                data = parsed
                                break
                except Exception:
                    continue
            if data is not None:
                break

        if isinstance(data, dict):
            ch_obj = data.get("channel") or data.get("show") or {}
            if not getattr(self, "genres", "") and isinstance(ch_obj, dict):
                self.genres = _extract_show_genres(ch_obj, data)
            if isinstance(ch_obj, dict) and ch_obj:
                if not self.show_id and ch_obj.get("id"):
                    self.show_id = str(ch_obj.get("id"))
                if self._title_is_placeholder() and ch_obj.get("title"):
                    self.title = str(ch_obj.get("title"))
                if not self.cover_url:
                    self.cover_url = _extract_cover_url(ch_obj)
                self._apply_extra_meta(ch_obj, data)
                if not self.author:
                    self.author = _extract_author(ch_obj, data)
                if not self.language:
                    _l = extract_show_language(ch_obj)
                    if _l:
                        self.language = normalize_lang_name(_l).title()

            batch = (
                data.get("episodes")
                or data.get("items")
                or data.get("results")
                or (data.get("data", {}).get("episodes") if isinstance(data.get("data"), dict) else None)
                or []
            )
            ep_count = (
                data.get("n_episodes")
                or data.get("episodes_count")
                or data.get("total_episodes")
                or (data.get("data", {}).get("n_episodes") if isinstance(data.get("data"), dict) else 0)
                or 0
            )
            if not self.total_episodes and int(ep_count or 0) > 0:
                self.total_episodes = int(ep_count)

            with self._lock:
                for pos, ep in enumerate(batch, start=1):
                    if not isinstance(ep, dict):
                        continue
                    raw_idx = ep.get("index")
                    try:
                        idx = int(raw_idx) if raw_idx is not None else ((page - 1) * 10 + pos)
                    except (TypeError, ValueError):
                        idx = (page - 1) * 10 + pos
                    self._episode_cache[idx] = ep
                if self._episode_cache:
                    max_cached = max(self._episode_cache.keys())
                    if max_cached > self.total_episodes:
                        self.total_episodes = max_cached

    # ------------------------------------------------------------------
    # Force-load of the metadata (author, cover, genres, language)
    # ------------------------------------------------------------------
    def _meta_missing(self) -> bool:
        return (not self.cover_url) or (not self.author) or (not self.get_genres()) or (not self.language)

    def _merge_show_dict(self, node: Any, root: Any = None) -> None:
        """Fill ONLY the fields that are still empty from a show dict (search hit, channel API, page data)."""
        if not isinstance(node, dict):
            return
        if isinstance(node.get("channel"), dict):
            node = node["channel"]
        elif isinstance(node.get("show"), dict):
            node = node["show"]
        if not self.author:
            self.author = _extract_author(node, root)
        if not self.cover_url:
            self.cover_url = _extract_cover_url(node)
        self._apply_extra_meta(node, root)
        if not self.get_genres():
            self.genres = _extract_show_genres(node, root if isinstance(root, dict) else None)
        if not self.language:
            raw_l = extract_show_language(node)
            if raw_l:
                self.language = normalize_lang_name(raw_l).title()
        if (not self.title or self._title_is_placeholder()) and node.get("title"):
            self.title = str(node.get("title")).strip()
        if not self.total_episodes:
            try:
                self.total_episodes = int(node.get("n_episodes") or node.get("episodes_count")
                                          or node.get("total_episodes") or 0)
            except (TypeError, ValueError):
                pass

    def ensure_metadata(self) -> None:
        """Make sure author + cover (+ genres / language) are loaded. Safe to call many times,
        never raises. Tries the channel API variants, then the search API, then the web page."""
        if getattr(self, "_meta_checked", False) or not self._meta_missing():
            return
        self._meta_checked = True
        lang = self.preferred_lang if self.preferred_lang not in ("all", "any", "") else ""
        hdrs = self._lang_headers()
        cks = self._lang_cookies()

        # A) channel API: other versions / with and without language / slug and numeric id
        try:
            idents = []
            for cand in (self.show_id, self.slug):
                if cand and str(cand).strip() and str(cand).strip() not in idents:
                    idents.append(str(cand).strip())
            qs_variants = ([f"?lang={lang}&preferred_lang={lang}"] if lang else []) + [""]
            for ident in idents:
                for ver in ("v2.3", "v2.4"):
                    for qs in qs_variants:
                        try:
                            r = self.session.get(f"https://kukufm.com/api/{ver}/channels/{ident}/{qs}",
                                                 headers=hdrs, cookies=cks, timeout=8)
                            if r.ok:
                                data = r.json()
                                if isinstance(data, dict):
                                    self._merge_show_dict(data.get("channel") or data.get("show")
                                                          or data.get("data") or data, data)
                        except Exception:
                            continue
                        if not self._meta_missing():
                            return
        except Exception:
            pass

        # B) search API: the search result of this very show carries author + image
        try:
            query = self.title if (self.title and self.title != self.slug) else self.slug.replace("-", " ")
            for pass_lang in ([lang] if lang else []) + [None]:
                for show in self.session._query_search_endpoint(query, pass_lang):
                    if str(show.get("slug") or "").lower() == self.slug.lower() \
                            or (self.show_id and str(show.get("id") or "") == str(self.show_id)):
                        self._merge_show_dict(show)
                        break
                if not self._meta_missing():
                    return
        except Exception:
            pass

        # C) the public web page of the show (embedded page data + meta tags)
        try:
            page_headers = {"accept": "text/html,application/xhtml+xml", "content-type": "text/html"}
            html_text = ""
            for page_url in (f"https://kukufm.com/show/{self.slug}", f"https://kukufm.com/show/{self.slug}/"):
                r = self.session.get(page_url, headers=page_headers, timeout=10)
                if r.ok and r.text:
                    html_text = r.text
                    break
            if html_text:
                m = re.search(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', html_text, flags=re.S)
                if m:
                    try:
                        page_json = json.loads(m.group(1))
                        node = _find_node_by_slug(page_json, self.slug, self.show_id or "")
                        if node:
                            self._merge_show_dict(node, page_json)
                    except Exception:
                        pass
                if not self.author:
                    for pat in (
                        r'<meta[^>]+name=["\']author["\'][^>]+content=["\']([^"\']+)["\']',
                        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']author["\']',
                        r'"author"\s*:\s*\{[^{}]*?"name"\s*:\s*"([^"]+)"',
                        r'"author"\s*:\s*"([^"]+)"',
                    ):
                        mm = re.search(pat, html_text)
                        nm = _clean_name(mm.group(1)) if mm else ""
                        if nm:
                            self.author = nm
                            break
                if not self.cover_url:
                    for pat in (
                        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
                        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
                    ):
                        mm = re.search(pat, html_text)
                        if mm and mm.group(1).strip():
                            u = mm.group(1).strip().replace("&amp;", "&")
                            self.cover_url = ("https:" + u) if u.startswith("//") else u
                            break
        except Exception:
            pass

    def pre_fetch_episodes(self, indices: List[int]):
        needed = {
            max(1, ((idx - 1) // 10) + 1)
            for idx in indices
            if idx not in self._episode_cache
        }
        if not needed:
            return
        with ThreadPoolExecutor(max_workers=min(10, len(needed))) as ex:
            list(ex.map(self._fetch_page, needed))

    def get_total_episodes(self) -> int:
        return self.total_episodes

    def get_title(self) -> str:
        return self.title

    def get_author(self) -> str:
        return self.author

    def get_language(self) -> str:
        return self.language

    def get_genres(self) -> str:
        """Genres in ENGLISH only (local-language words are translated or dropped)."""
        return english_only_genres(getattr(self, "genres", "") or "")

    def get_display_title(self) -> str:
        """'English title | local-language title' for the story card."""
        en = self.title_en
        local = self.title_local
        if not en and is_latin_text(self.title or "") and not self._title_is_placeholder():
            en = self.title
        if not local and has_non_latin(self.title or ""):
            local = self.title
        return combine_title(en, local, self.title)

    def get_plays_text(self) -> str:
        return format_plays(self.plays)

    def get_rating_text(self) -> str:
        return format_rating(self.rating, self.rating_count)

    def get_status_text(self) -> str:
        return {"running": "🟢 Running", "completed": "✅ Completed"}.get(self.status, "")

    def get_cover_url(self) -> str:
        return self.cover_url

    def get_episode(self, index: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            if index in self._episode_cache:
                return self._episode_cache[index]

        page = max(1, ((index - 1) // 10) + 1)
        self._fetch_page(page)

        with self._lock:
            if index in self._episode_cache:
                return self._episode_cache[index]

        for p in (page - 1, page + 1):
            if p > 0:
                self._fetch_page(p)
                with self._lock:
                    if index in self._episode_cache:
                        return self._episode_cache[index]

        return None

    def _resolve_hls(self, hls_url: str) -> str:
        """Best variant of a master playlist. A signed master url (?Policy=...&Signature=...) keeps
        its signature on the variant url - without it the CDN answers 403."""
        try:
            r = self.session.get(hls_url, timeout=10)
            if not r.ok:
                log.warning("HLS master playlist answered HTTP %s", r.status_code)
            elif "#EXT-X-STREAM-INF" in r.text:
                variants = re.findall(
                    r'#EXT-X-STREAM-INF:[^\n]*BANDWIDTH=(\d+)[^\n]*\n([^\n]+)',
                    r.text,
                )
                if variants:
                    variants.sort(key=lambda x: int(x[0]), reverse=True)
                    full = urljoin(hls_url, variants[0][1].strip())
                    query = urlparse(hls_url).query
                    if query and "?" not in full:
                        full = f"{full}?{query}"
                    return full
        except Exception as e:
            log.warning("HLS master playlist could not be read: %s", e)
        return hls_url

    # ------------------------------------------------------------------
    # CDN access helpers (used when a plain ffmpeg call gets 403 Forbidden)
    # ------------------------------------------------------------------
    def _cdn_headers(self) -> Dict[str, str]:
        hdrs = {
            "Referer": "https://kukufm.com/",
            "Origin": "https://kukufm.com",
            "Accept": "*/*",
        }
        tok = getattr(self.session, "access_token", None)
        if tok:
            hdrs["Authorization"] = f"jwt {tok}"
        return hdrs

    def _ffmpeg_input_args(self, cookie_only: bool = False) -> List[str]:
        """ffmpeg input options: CloudFront cookies only (old behaviour) or the full browser-like
        request (user agent, referer, jwt, every session cookie)."""
        cf = "; ".join(f"{k}={v}" for k, v in self.session.cloudfront_cookies.items())
        if cookie_only:
            return ["-headers", f"Cookie: {cf}\r\n"] if cf else []
        jar = {}
        try:
            for c in self.session.s.cookies:
                jar[c.name] = c.value
        except Exception:
            pass
        jar.update(self.session.cloudfront_cookies)
        parts = [f"{k}: {v}\r\n" for k, v in self._cdn_headers().items()]
        if jar:
            parts.append("Cookie: " + "; ".join(f"{k}={v}" for k, v in jar.items()) + "\r\n")
        ua = self.session.s.headers.get("User-Agent") or "Mozilla/5.0"
        return ["-user_agent", str(ua), "-headers", "".join(parts)]

    def _build_local_playlist(self, url: str, out_dir: Path, tag: str, _depth: int = 0) -> Optional[Path]:
        """Download the playlist ourselves (with the logged-in session) and save a copy whose
        every playlist / segment / key url is absolute AND carries the signature of the original
        url. ffmpeg then reads the local file. Returns None when the playlist can not be fetched."""
        try:
            r = self.session.get(url, headers=self._cdn_headers(), timeout=15)
        except Exception as e:
            log.warning("HLS playlist fetch error: %s", e)
            return None
        if not r.ok or "#EXTM3U" not in r.text:
            log.warning("HLS playlist fetch answered HTTP %s", r.status_code)
            return None

        query = urlparse(url).query

        def absolutize(u: str) -> str:
            full = urljoin(url, u.strip())
            if query and "?" not in full:
                full = f"{full}?{query}"
            return full

        text = r.text
        if "#EXT-X-STREAM-INF" in text and _depth < 2:
            best_uri, best_bw = None, -1
            lines = text.splitlines()
            for i, line in enumerate(lines):
                if line.startswith("#EXT-X-STREAM-INF"):
                    m = re.search(r"BANDWIDTH=(\d+)", line)
                    bw = int(m.group(1)) if m else 0
                    nxt = next((l.strip() for l in lines[i + 1:] if l.strip() and not l.startswith("#")), None)
                    if nxt and bw > best_bw:
                        best_uri, best_bw = nxt, bw
            if best_uri:
                return self._build_local_playlist(absolutize(best_uri), out_dir, tag, _depth + 1)

        out_lines = []
        for line in text.splitlines():
            st = line.strip()
            if not st:
                continue
            if st.startswith("#"):
                if 'URI="' in st:
                    st = re.sub(r'URI="([^"]+)"', lambda m: f'URI="{absolutize(m.group(1))}"', st)
                out_lines.append(st)
            else:
                out_lines.append(absolutize(st))
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            path = out_dir / f".hls_{tag}_{_depth}.m3u8"
            path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
            return path
        except Exception as e:
            log.warning("HLS local playlist could not be written: %s", e)
            return None

    def _raise_if_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise DownloadCancelled()

    def _run_ffmpeg(self, cmd: List[str], out_file: Path, expected_duration: float,
                    progress_cb: Optional[Callable[[float, str], None]]) -> Tuple[int, str]:
        """Run one ffmpeg command. Returns (exit code, cleaned error text); out_file is only
        valid when the code is 0."""
        started = time.time()
        self._raise_if_cancelled()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        except FileNotFoundError:
            raise RuntimeError(
                "ffmpeg is not installed on this server. Heroku: add the heroku-buildpack-apt buildpack "
                "above heroku/python (Aptfile: ffmpeg) and redeploy, or keep imageio-ffmpeg in requirements.txt."
            )

        err_lines: List[str] = []

        def _drain_err(pipe=proc.stderr, sink=err_lines):
            try:
                for ln in pipe:
                    ln = ln.strip()
                    if ln:
                        sink.append(ln)
                        del sink[:-40]
            except Exception:
                pass

        err_thread = threading.Thread(target=_drain_err, daemon=True)
        err_thread.start()

        # Cancel / Pause: kill ffmpeg the moment the user asks (no waiting for the episode to end)
        stop_watch = threading.Event()

        def _watch_cancel(p=proc):
            while not stop_watch.is_set() and p.poll() is None:
                if self.cancel_event.is_set():
                    try:
                        p.kill()
                    except Exception:
                        pass
                    return
                time.sleep(0.2)

        threading.Thread(target=_watch_cancel, daemon=True).start()

        last_pct = 0.0
        for line in proc.stdout:
            line = line.strip()
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key == "out_time_ms" and expected_duration > 0:
                try:
                    secs = int(value) / 1_000_000
                    pct = min((secs / expected_duration) * 100.0, 99.9)
                    if progress_cb and pct - last_pct >= 1.0:
                        elapsed = time.time() - started
                        speed = f"{secs / elapsed:.1f}x" if elapsed > 0 else "?"
                        progress_cb(pct, f"ETA ~{int((expected_duration - secs) / max(secs / elapsed, 0.01))}s, speed {speed}")
                        last_pct = pct
                except (ValueError, ZeroDivisionError):
                    continue

        proc.wait()
        stop_watch.set()
        err_thread.join(timeout=2)
        if self.cancel_event.is_set():
            try:
                out_file.unlink(missing_ok=True)
            except Exception:
                pass
            raise DownloadCancelled()
        rc = proc.returncode
        if rc == 0 and (not out_file.exists() or out_file.stat().st_size == 0):
            rc = 1
        return rc, self._clean_ffmpeg_error(err_lines)

    @staticmethod
    def _clean_ffmpeg_error(lines) -> str:
        """Last ffmpeg error lines, links removed (signed CDN urls must never reach a chat)."""
        text = " | ".join(str(l).strip() for l in list(lines)[-4:] if str(l).strip())
        text = re.sub(r"https?://\S+", "<url>", text)
        return text[-350:]

    def _probe_duration(self, path: Path) -> float:
        try:
            return float(ffmpeg_setup.probe_duration(path))
        except Exception:
            return 0.0

    def get_stream_info(self, ep: Dict[str, Any], mode: str = "audio") -> Tuple[str, int]:
        ep_id = ep.get("id")
        title = ep.get("title", f"Episode {ep_id}")
        expected_duration = int(ep.get("duration_s") or ep.get("duration") or 0)

        if ep_id:
            try:
                detail_url = f"https://kukufm.com/api/v2.0/episodes/{ep_id}/"
                r = self.session.get(detail_url, headers=self._lang_headers(), cookies=self._lang_cookies())
                if r.ok:
                    detail = r.json().get("episode") or r.json().get("data") or {}
                    if detail and isinstance(detail, dict):
                        ep.update(detail)
                        expected_duration = int(detail.get("duration_s") or detail.get("duration") or expected_duration)
            except Exception:
                pass

        if ep.get("is_play_locked") and not ep.get("is_free"):
            raise PermissionError(f"Episode '{title}' is locked (VIP/subscription required on KukuFM account)")

        content = ep.get("content") or {}
        if mode == "video":
            candidates = [
                content.get("video_hls_url"),
                content.get("hls_url"),
                content.get("stream_url"),
                content.get("url"),
                ep.get("audio_url"),
            ]
        else:
            candidates = [
                content.get("hls_url"),
                content.get("stream_url"),
                content.get("premium_audio_url"),
                content.get("url"),
                ep.get("audio_url"),
                content.get("video_hls_url"),
            ]

        promo = content.get("promo_url") or content.get("preview_url") or ""
        valid_urls = []
        for c in candidates:
            if c and isinstance(c, str) and c.strip():
                c_clean = c.strip()
                if promo and c_clean == promo:
                    continue
                if "promo" in c_clean.lower() or "preview" in c_clean.lower():
                    continue
                if c_clean not in valid_urls:
                    valid_urls.append(c_clean)

        if not valid_urls:
            if promo:
                raise PermissionError(
                    f"Episode '{title}' only returned a short preview stream — check if your KUKU_REFRESH_TOKEN account has VIP/subscription access for this show."
                )
            raise ValueError(f"No full audio/video stream URL available for '{title}'")

        chosen = valid_urls[0]
        if ".m3u8" in chosen:
            return self._resolve_hls(chosen), expected_duration
        return chosen, expected_duration

    def download_episode(
        self,
        index: int,
        out_dir: Path,
        progress_cb: Optional[Callable[[float, str], None]] = None,
        mode: str = "audio",
        force_fresh: bool = False,
    ) -> Tuple[str, Optional[Path]]:
        self._raise_if_cancelled()
        ep = self.get_episode(index)
        if not ep:
            return f"Episode {index}", None

        title = self.sanitize(ep.get("title") or f"Episode {index}")
        out_dir.mkdir(parents=True, exist_ok=True)

        if mode == "video":
            ext = "mp4"
        elif self.audio_format == "mp3":
            ext = "mp3"
        else:
            ext = "m4a"

        out_file = out_dir / f"{index:03d} - {title}.{ext}"

        if force_fresh and out_file.exists():
            try:
                out_file.unlink(missing_ok=True)
            except Exception:
                pass

        if out_file.exists() and out_file.stat().st_size > 10000:
            if progress_cb:
                progress_cb(100.0, "using cached file")
            return title, out_file

        stream_candidates = []
        try:
            primary_url, expected_duration = self.get_stream_info(ep, mode=mode)
            refreshed_raw_title = (
                ep.get("title")
                or ep.get("name")
                or ep.get("headline")
                or ep.get("episode_title")
                or ""
            ).strip()
            if refreshed_raw_title:
                title = self.sanitize(refreshed_raw_title)
            stream_candidates.append(primary_url)
        except Exception as e:
            primary_err = e
            expected_duration = int(ep.get("duration_s") or ep.get("duration") or 0)
            if mode == "audio":
                try:
                    vid_url, vid_dur = self.get_stream_info(ep, mode="video")
                    if vid_url and vid_url not in stream_candidates:
                        stream_candidates.append(vid_url)
                    if vid_dur and not expected_duration:
                        expected_duration = vid_dur
                except Exception:
                    pass
            if not stream_candidates:
                raise RuntimeError(f"Stream error for '{title}': {primary_err}")

        if mode == "audio":
            c_obj = ep.get("content") or {}
            for fb_key in ("hls_url", "stream_url", "video_hls_url", "url", "premium_audio_url"):
                fb_u = c_obj.get(fb_key)
                if fb_u and isinstance(fb_u, str) and fb_u.strip():
                    fb_clean = fb_u.strip()
                    if "promo" not in fb_clean.lower() and "preview" not in fb_clean.lower():
                        if ".m3u8" in fb_clean:
                            fb_clean = self._resolve_hls(fb_clean)
                        if fb_clean not in stream_candidates:
                            stream_candidates.append(fb_clean)

        actual = 0.0
        for s_idx, stream_url in enumerate(stream_candidates):
            self._raise_if_cancelled()
            # fresh CloudFront cookies for THIS stream (cookies of another story would give 403)
            self.session.refresh_cloudfront_cookies(sample_url=stream_url, reset=True)

            if progress_cb:
                progress_cb(1.0, "starting ffmpeg..." if s_idx == 0 else "trying alternate stream...")

            story_title = (self.title or "").strip()
            story_artist = (story_title or self.author or "KukuFM").strip()
            ep_raw_title = (ep.get("title") or title or f"Episode {index}").strip()
            ep_body = re.sub(
                r'^(?:ep(?:isode)?\.?\s*\d+\s*(?:[-–—:|/]+)?\s*|#?\d+\s*(?:[-–—:|/]+)\s*)',
                '',
                ep_raw_title,
                flags=re.IGNORECASE,
            ).strip()
            if not ep_body or re.fullmatch(rf'(?:ep(?:isode)?\.?\s*{index}|{index})', ep_body, flags=re.IGNORECASE) or (story_title and ep_body.lower() == story_title.lower()):
                ep_track_title = f"Ep {index}"
            else:
                ep_track_title = f"Ep {index} - {ep_body}"
            tail = [
                "-metadata", f"title={ep_track_title}",
                "-metadata", f"artist={story_artist}",
                "-metadata", f"album_artist={story_artist}",
                "-metadata", f"album={story_title}",
                "-metadata", f"track={index}/{self.get_total_episodes()}",
            ]
            if mode == "video":
                tail += ["-c:v", "copy", "-c:a", "copy", "-bsf:a", "aac_adtstoasc", str(out_file)]
            elif self.audio_format == "mp3":
                tail += ["-vn", "-c:a", "libmp3lame", "-b:a", config.AUDIO_BITRATE, str(out_file)]
            else:
                tail += ["-vn", "-c:a", "copy", str(out_file)]
            head = [ffmpeg_setup.ffmpeg_bin(), "-y", "-loglevel", "error", "-progress", "pipe:1", "-nostats"]

            # Three ways to open the stream, tried in this order until one works:
            #   cookies  - CloudFront cookies only (the original behaviour)
            #   headers  - full browser-like request: user agent, referer, jwt token, all cookies
            #   playlist - we download the playlist ourselves and give ffmpeg a local copy
            #              with absolute, signed urls (fixes streams that only 403 inside ffmpeg)
            ok = False
            failures: List[str] = []
            local_pl: Optional[Path] = None
            for label in ("cookies", "headers", "playlist"):
                if label == "cookies":
                    in_args, src = self._ffmpeg_input_args(cookie_only=True), stream_url
                elif label == "headers":
                    in_args, src = self._ffmpeg_input_args(), stream_url
                else:
                    if ".m3u8" not in stream_url.lower():
                        break
                    if progress_cb:
                        progress_cb(0.0, "retrying with a direct playlist...")
                    local_pl = self._build_local_playlist(stream_url, out_dir, f"{index}")
                    if not local_pl:
                        failures.append("playlist: could not be downloaded (CDN refused the request)")
                        break
                    in_args = [
                        "-protocol_whitelist", "file,http,https,tcp,tls,crypto,data",
                        "-allowed_extensions", "ALL",
                    ] + self._ffmpeg_input_args()
                    src = str(local_pl)

                rc, last_err = self._run_ffmpeg(head + in_args + ["-i", src] + tail, out_file, expected_duration, progress_cb)
                if rc == 0:
                    ok = True
                    break
                out_file.unlink(missing_ok=True)
                failures.append(f"{label}: {(last_err or f'exit {rc}')[:160]}")
                log.warning("ffmpeg '%s' attempt failed for '%s' (stream %s/%s, exit %s): %s",
                            label, title, s_idx + 1, len(stream_candidates), rc, last_err or "no error output")
                self.session.refresh_cloudfront_cookies(sample_url=stream_url, reset=True)

            if local_pl:
                try:
                    local_pl.unlink(missing_ok=True)
                except Exception:
                    pass

            if not ok:
                if s_idx < len(stream_candidates) - 1:
                    continue
                raise RuntimeError(f"ffmpeg could not download '{title}': " + " || ".join(failures[-3:]))

            actual = self._probe_duration(out_file)
            is_preview = (
                expected_duration > 60
                and actual > 0
                and actual < 45
                and (actual / expected_duration) < 0.4
            )
            if is_preview:
                out_file.unlink(missing_ok=True)
                if s_idx < len(stream_candidates) - 1:
                    continue
                raise RuntimeError(
                    f"'{title}' returned preview ({actual:.1f}s) not full ({expected_duration}s) — check if this episode/show requires VIP on your KUKU_REFRESH_TOKEN account"
                )
            break

        if progress_cb:
            progress_cb(100.0, "done")
        return title, out_file
