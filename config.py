import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()



def get_writable_dir(subname: str = "") -> Path:
    import tempfile
    candidates = []
    tmp_base = Path(tempfile.gettempdir()) / "kukufm_bot_data"
    candidates.append(tmp_base)
    candidates.append(Path("/tmp/kukufm_bot_data"))
    candidates.append(Path.home() / ".kukufm_bot_data")
    candidates.append(Path(__file__).resolve().parent)

    for base in candidates:
        target = (base / subname) if subname else base
        try:
            target.mkdir(parents=True, exist_ok=True)
            test_file = target / ".write_test"
            test_file.write_text("ok", encoding="utf-8")
            test_file.unlink(missing_ok=True)
            return target
        except Exception:
            continue
    return Path(tempfile.gettempdir())


class Config:
    BOT_TOKEN: str = os.getenv("BOT_TOKEN", "")
    API_ID: int = int(os.getenv("API_ID", "0"))
    API_HASH: str = os.getenv("API_HASH", "")

    OWNER_ID: int = int(os.getenv("OWNER_ID", "0"))
    
    AUTH_USERS: list = [
        int(x) for x in os.getenv("AUTH_USERS", "").split(",") if x.strip().isdigit()
    ]

    KUKU_REFRESH_TOKEN: str = os.getenv("KUKU_REFRESH_TOKEN", "")
    KUKU_LANG: str = os.getenv("KUKU_LANG", "all").strip() or "all"
    TIME_OFFSET_SECONDS: str = os.getenv("TIME_OFFSET_SECONDS", "auto").strip().lower()

    DOWNLOAD_DIR: Path = Path(os.getenv("DOWNLOAD_DIR") or str(get_writable_dir("downloads")))
    TEMP_DIR: Path = Path(os.getenv("TEMP_DIR") or str(get_writable_dir("temp")))

    AUDIO_FORMAT: str = os.getenv("AUDIO_FORMAT", "m4a").lower()
    AUDIO_BITRATE: str = os.getenv("AUDIO_BITRATE", "192k")

    # MongoDB — persists subscriptions/admins/trials across bot restarts.
    MONGO_URL: str = os.getenv("MONGO_URL", "").strip()
    MONGO_DB_NAME: str = os.getenv("MONGO_DB_NAME", "kukufm_bot").strip() or "kukufm_bot"

    # Port for the Flask keep-alive server (prevents host sleep on Render etc.)
    PORT: int = int(os.getenv("PORT", "8080") or 8080)

    MAX_CONCURRENT_DOWNLOADS: int = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "5"))
    UPLOAD_CHUNK_SIZE: int = int(os.getenv("UPLOAD_CHUNK_SIZE", str(1024 * 1024)))

    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")

    # ── Force Subscribe ─────────────────────────────────────────────────────
    # True  = every user (free AND premium) must join ALL required channels to use the bot.
    FORCE_SUB_ENABLED: bool = os.getenv("FORCE_SUB_ENABLED", "True").strip().lower() == "true"
    # True = the owner never has to join.
    FORCE_SUB_EXEMPT_OWNER: bool = os.getenv("FORCE_SUB_EXEMPT_OWNER", "True").strip().lower() == "true"
    # Backup "who left?" check every N seconds (0 = off). Instant leave detection works anyway.
    FORCE_SUB_SWEEP_SECONDS: int = int(os.getenv("FORCE_SUB_SWEEP_SECONDS", "60") or 0)
    # Default channels (the owner can change the list any time with /addfsub, /delfsub).
    # Env override: FORCE_SUB_CHANNELS='[{"title":"My Channel","link":"https://t.me/x","chat_id":"-100123..."}]'
    # The bot must be ADMIN in every channel.
    FORCE_SUB_CHANNELS = [
        {"title": "📢 Team Nawaab", "link": "https://t.me/TeamNawaab", "chat_id": "-1003330631655"},
        {"title": "✌️Team Cinderella", "link": "https://t.me/TeamCinderella", "chat_id": "-1003855447385"},
    ]
    try:
        import json as _json
        _fs_env = os.getenv("FORCE_SUB_CHANNELS", "").strip()
        if _fs_env:
            FORCE_SUB_CHANNELS = _json.loads(_fs_env)
    except Exception:
        pass

    @classmethod
    def ensure_dirs(cls):
        for attr, sub in (("DOWNLOAD_DIR", "downloads"), ("TEMP_DIR", "temp")):
            p = getattr(cls, attr)
            try:
                p.mkdir(parents=True, exist_ok=True)
                tf = p / ".write_test"
                tf.write_text("ok", encoding="utf-8")
                tf.unlink(missing_ok=True)
            except Exception:
                setattr(cls, attr, get_writable_dir(sub))
                getattr(cls, attr).mkdir(parents=True, exist_ok=True)

    @classmethod
    def validate(cls):
        if not cls.BOT_TOKEN:
            raise ValueError("BOT_TOKEN is required")
        if not cls.API_ID or not cls.API_HASH:
            raise ValueError("API_ID and API_HASH are required")
        if not cls.OWNER_ID:
            raise ValueError("OWNER_ID is required")
        if not cls.KUKU_REFRESH_TOKEN:
            raise ValueError("KUKU_REFRESH_TOKEN is required")

    @classmethod
    def is_owner(cls, user_id: int) -> bool:
        return user_id == cls.OWNER_ID

    @classmethod
    def is_authorized(cls, user_id: int) -> bool:
        if cls.is_owner(user_id):
            return True
        if not cls.AUTH_USERS:
            return False
        return user_id in cls.AUTH_USERS

    @classmethod
    def is_public(cls) -> bool:
        return not cls.AUTH_USERS and not cls.OWNER_ID


config = Config()
