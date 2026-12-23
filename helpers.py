import re
import hashlib
from urllib.parse import urlparse, parse_qs, unquote


def extract_kuku_url(text: str) -> str:
    if not text:
        return ""
    m = re.search(r'https?://[^\s<>"]*(?:kukufm|kukutv)[^\s<>"]*', text.strip(), flags=re.IGNORECASE)
    if m:
        return m.group(0).rstrip(".,!?)")
    return text.strip()


def is_kuku_link_text(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    return any(tok in low for tok in ("kukufm.com", "links.kukufm", "kukutv.com", "links.kukutv", "kukutv.app"))


def extract_lang_from_url(url: str) -> str:
    if not url or not url.startswith("http"):
        return ""
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        for key in ("lang", "preferred_lang", "language", "content_language"):
            vals = qs.get(key)
            if vals and vals[0]:
                return vals[0].strip().lower()
    except Exception:
        pass
    return ""


def extract_kukufm_slug(url: str) -> str:
    url = extract_kuku_url(url).strip()

    if "links.kukufm.com" in url or "links.kukutv.com" in url or "links.kukutv.app" in url or (
        url.startswith("http")
        and "/show/" not in url
        and "/channels/" not in url
        and "/episode/" not in url
        and "/episodes/" not in url
    ):
        try:
            import requests
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Linux; arm_64; Android 15; RMX3782) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/150.0.7871.114 Mobile Safari/537.36"
                )
            }
            res = requests.get(url, headers=headers, allow_redirects=True, timeout=10)
            if res.url and res.url != url:
                url = res.url
        except Exception:
            pass

    url = url.split("?")[0].split("#")[0]
    url = re.sub(r"://+", "://", url)
    url = re.sub(r"(?<!:)//+", "/", url)

    m = re.search(r"(?:kukufm|kukutv)\.(?:com|app)/(?:show|channels|episode|episodes)/([a-zA-Z0-9\-]+)", url, flags=re.IGNORECASE)
    if m:
        return m.group(1)

    m_clean = re.sub(r"^https?://[^/]+/?", "", url).strip("/").split("/")[-1]
    return m_clean if m_clean else url


def parse_range(text: str, max_ep: int) -> list:
    selected = set()
    text = text.strip().lower()

    if text == "all":
        return list(range(1, max_ep + 1))

    for part in text.split(","):
        part = part.strip()
        if not part:
            continue

        if "-" in part:
            try:
                pieces = part.split("-")
                if len(pieces) == 2:
                    start, end = int(pieces[0]), int(pieces[1])
                    if start > end:
                        start, end = end, start
                    for i in range(start, end + 1):
                        if 1 <= i <= max_ep:
                            selected.add(i)
            except ValueError:
                continue
        else:
            try:
                num = int(part)
                if 1 <= num <= max_ep:
                    selected.add(num)
            except ValueError:
                continue

    return sorted(selected)


def sanitize_filename(name: str, max_len: int = 150, max_bytes: int = 120) -> str:
    """Make a safe file/folder name.

    - Decodes percent-encoded text (URL slugs such as %E0%AE%9A... -> Tamil text)
    - Strips illegal characters
    - Limits BOTH characters and UTF-8 bytes (Linux limit is 255 bytes per name;
      Tamil/Hindi chars are 3 bytes each, so a char limit alone is not enough
      and caused "OSError: [Errno 36] File name too long").
    """
    name = name or ""
    try:
        if "%" in name:
            name = unquote(name)
    except Exception:
        pass
    name = re.sub(r'[\\/*?:"<>|\x00-\x1f]', "", name).strip()
    name = re.sub(r"\s+", " ", name)
    name = name[:max_len]
    if len(name.encode("utf-8")) > max_bytes:
        name = name.encode("utf-8")[:max_bytes].decode("utf-8", "ignore")
    return name.strip(" .") or "untitled"


def safe_show_id(show_id, max_bytes: int = 40) -> str:
    """Short, filesystem-safe version of show_id.

    show_id can be a long URL-encoded slug (non-English stories), so it must be
    shortened too. A small hash keeps it unique when it had to be truncated.
    """
    raw = str(show_id or "")
    if raw.isdigit() and len(raw) <= max_bytes:
        return raw
    clean = sanitize_filename(raw, max_bytes=max_bytes)
    h = hashlib.md5(raw.encode("utf-8")).hexdigest()[:6]
    return f"{clean}_{h}".replace(" ", "_")


def human_size(num_bytes: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num_bytes) < 1024.0:
            return f"{num_bytes:3.1f} {unit}"
        num_bytes /= 1024.0
    return f"{num_bytes:.1f} PB"


def human_time(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def progress_bar(current: int, total: int, width: int = 20) -> str:
    if total <= 0:
        return "░" * width
    ratio = min(max(current / total, 0.0), 1.0)
    filled = int(width * ratio)
    return "█" * filled + "░" * (width - filled)


def generate_video_thumbnail(cover_url: str, ep_idx: int, out_path) -> bool:
    if not cover_url:
        return False
    try:
        from pathlib import Path
        import requests
        from io import BytesIO
        from PIL import Image, ImageDraw, ImageFont

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://kukufm.com/",
        }
        r = requests.get(cover_url, headers=headers, timeout=15)
        if not r.ok:
            return False

        img = Image.open(BytesIO(r.content)).convert("RGB")
        w, h = img.size

        draw = ImageDraw.Draw(img)
        text = f"Ep {ep_idx}"
        font_size = max(24, int(min(w, h) * 0.075))

        font = None
        font_paths = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        ]
        for fp in font_paths:
            try:
                font = ImageFont.truetype(fp, font_size)
                break
            except Exception:
                continue

        if not font:
            font = ImageFont.load_default()

        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]

        pad_x = int(font_size * 0.5)
        pad_y = int(font_size * 0.25)
        badge_w = tw + pad_x * 2
        badge_h = th + pad_y * 2
        margin = int(min(w, h) * 0.035)

        x0 = margin
        y0 = h - margin - badge_h
        x1 = x0 + badge_w
        y1 = y0 + badge_h

        radius = int(font_size * 0.35)
        draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, fill=(15, 15, 20))
        draw.text((x0 + pad_x, y0 + pad_y), text, fill=(255, 255, 255), font=font)

        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(str(out_path), "JPEG", quality=95)

        thumb_small = out_path.with_name(f"{out_path.stem}_small.jpg")
        img_thumb = img.copy()
        img_thumb.thumbnail((320, 320), Image.Resampling.LANCZOS)
        img_thumb.save(str(thumb_small), "JPEG", quality=85)

        return True
    except Exception:
        return False


def download_audio_thumbnail(cover_url: str, out_path) -> bool:
    if not cover_url:
        return False
    try:
        from pathlib import Path
        import requests
        from io import BytesIO
        from PIL import Image

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://kukufm.com/",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }
        urls_to_try = [cover_url]
        if "amazonaws.com" in cover_url and not cover_url.startswith("https://images.cdn.kukufm.com/"):
            urls_to_try.insert(0, f"https://images.cdn.kukufm.com/{cover_url}")

        img_bytes = None
        for u in urls_to_try:
            try:
                r = requests.get(u, headers=headers, timeout=12)
                if r.status_code == 200 and len(r.content) > 500:
                    img_bytes = r.content
                    break
            except Exception:
                continue

        if not img_bytes:
            return False

        img = Image.open(BytesIO(img_bytes)).convert("RGB")
        img.thumbnail((320, 320), Image.Resampling.LANCZOS)
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(str(out_path), "JPEG", quality=88)
        return True
    except Exception:
        return False
