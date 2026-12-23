# Show metadata helpers:
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

# ─────────────────────────────────────────────────────────────────────────────
# small helpers
# ─────────────────────────────────────────────────────────────────────────────


def _norm_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def is_latin_text(text: str) -> bool:
    """True when (almost) all letters of the text are Latin (English-like)."""
    letters = [c for c in (text or "") if c.isalpha()]
    if not letters:
        return False
    latin = sum(1 for c in letters if ord(c) < 0x250)
    return latin / len(letters) >= 0.85


def has_non_latin(text: str) -> bool:
    return any(c.isalpha() and ord(c) >= 0x250 for c in (text or ""))


_SUFFIX_MULT = {
    "k": 1_000, "thousand": 1_000,
    "m": 1_000_000, "mn": 1_000_000, "mil": 1_000_000, "million": 1_000_000,
    "b": 1_000_000_000, "bn": 1_000_000_000, "billion": 1_000_000_000,
    "l": 100_000, "lac": 100_000, "lakh": 100_000, "lakhs": 100_000,
    "cr": 10_000_000, "crore": 10_000_000, "crores": 10_000_000,
}


def _to_number(value: Any) -> Optional[float]:
    """int / float / '261M' / '2.6 Cr' / '52,751' -> float (None if not numeric)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip().lower().replace(",", "").replace("+", "")
        if not s:
            return None
        m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([a-z]*)", s)
        if not m:
            return None
        num = float(m.group(1))
        suf = m.group(2)
        if not suf:
            return num
        mult = _SUFFIX_MULT.get(suf)
        return num * mult if mult else None
    return None


# ─────────────────────────────────────────────────────────────────────────────
# plays / rating
# ─────────────────────────────────────────────────────────────────────────────

_PLAYS_EXACT = {
    "nplays", "plays", "playcount", "playscount", "totalplays", "totalplaycount",
    "nlistens", "listens", "listencount", "totallistens", "nlisteners", "listeners",
    "nviews", "views", "viewcount", "totalviews", "nplay", "noofplays", "numplays",
    "playcounts", "listencounts", "streams", "nstreams",
}
_RATING_EXACT = {
    "avgrating", "averagerating", "rating", "overallrating", "ratingavg", "avgratings",
    "starrating", "ratingvalue", "showrating", "channelrating", "ratingaverage",
    "meanrating", "averagerate", "avgrate", "ratingscore", "aggregaterating",
}
_RCOUNT_EXACT = {
    "nratings", "ratingcount", "ratingscount", "totalratings", "numratings", "nreviews",
    "reviewcount", "reviewscount", "ratingusers", "nrating", "noofratings", "ratedby",
    "nratingusers", "ratingcnt", "totalrating", "numrating", "ratingsnum", "ratingtotal",
    "usersrated", "totalreviews", "numreviews", "nratedusers",
}
_BAD_PLAY_WORDS = ("playback", "player", "duration", "url", "episode", "autoplay", "playlist",
                   "playtime", "time", "isplay", "canplay", "hasplay", "image", "cover", "id")
_SKIP_CONTAINERS = {"episodes", "items", "results", "seasons", "recommendations", "similar",
                    "related", "reviews", "comments", "shows", "channels", "sections", "widgets"}


def _iter_dicts(root: Any, max_depth: int = 3):
    """Breadth-first dicts of a JSON tree (nearest first), never walking into big lists."""
    queue: List[Tuple[Any, int]] = [(root, 0)]
    seen = 0
    while queue and seen < 300:
        node, depth = queue.pop(0)
        seen += 1
        if isinstance(node, dict):
            yield node
            if depth < max_depth:
                for k, v in node.items():
                    if _norm_key(k) in _SKIP_CONTAINERS:
                        continue
                    if isinstance(v, dict):
                        queue.append((v, depth + 1))


def extract_stats(*sources: Any) -> Dict[str, Any]:
    """Look for plays / rating / rating-count in the given JSON dicts (show object first, then
    the response root). Returns {'plays': int|0, 'rating': float|0.0, 'rating_count': int|0}."""
    out = {"plays": 0, "rating": 0.0, "rating_count": 0}
    try:
        for src in sources:
            if not isinstance(src, dict):
                continue
            for node in _iter_dicts(src):
                for key, val in node.items():
                    nk = _norm_key(key)

                    # nested rating objects: {"rating": {"avg": 4.7, "count": 52751}}
                    if isinstance(val, dict) and "rating" in nk:
                        for k2, v2 in val.items():
                            n2 = _norm_key(k2)
                            num = _to_number(v2)
                            if num is None:
                                continue
                            if n2 in ("avg", "average", "mean", "value", "score", "rating", "overall") and 0 < num <= 5 \
                                    and not out["rating"]:
                                out["rating"] = float(num)
                            elif n2 in ("count", "total", "n", "num", "users", "ratings", "reviews", "cnt") \
                                    and num > 5 and not out["rating_count"]:
                                out["rating_count"] = int(num)
                        continue

                    num = _to_number(val)
                    if num is None or num < 0:
                        continue

                    # ---- plays ----
                    if not out["plays"]:
                        if nk in _PLAYS_EXACT:
                            out["plays"] = int(num)
                            continue
                        if ("play" in nk or "listen" in nk) and not any(b in nk for b in _BAD_PLAY_WORDS) \
                                and num >= 100 and not nk.startswith(("is", "has", "can")):
                            out["plays"] = int(num)
                            continue

                    # ---- rating count ----
                    if not out["rating_count"]:
                        if nk in _RCOUNT_EXACT and num > 0:
                            out["rating_count"] = int(num)
                            continue
                        if ("rating" in nk or "review" in nk) and num > 5 and float(num).is_integer() \
                                and any(w in nk for w in ("count", "num", "total", "cnt", "users", "nof")):
                            out["rating_count"] = int(num)
                            continue

                    # ---- rating (0..5) ----
                    if not out["rating"]:
                        if nk in _RATING_EXACT and 0 < num <= 5:
                            out["rating"] = float(num)
                            continue
                        if "rating" in nk and 0 < num <= 5 and not any(
                                w in nk for w in ("count", "num", "total", "cnt", "users", "nof", "age", "max", "min")):
                            out["rating"] = float(num)
                            continue
                if out["plays"] and out["rating"] and out["rating_count"]:
                    return out
    except Exception:
        pass
    return out


def format_plays(n: Any) -> str:
    """261_400_000 -> '261M', 2_640_000 -> '2.6M', 45_300 -> '45.3K', 950 -> '950'."""
    try:
        n = int(float(n))
    except Exception:
        return ""
    if n <= 0:
        return ""

    def _fmt(value: float, unit: str) -> str:
        if value >= 100:
            return f"{int(value)}{unit}"
        txt = f"{int(value * 10) / 10:.1f}".rstrip("0").rstrip(".")
        return f"{txt}{unit}"

    if n >= 1_000_000_000:
        return _fmt(n / 1_000_000_000, "B")
    if n >= 1_000_000:
        return _fmt(n / 1_000_000, "M")
    if n >= 1_000:
        return _fmt(n / 1_000, "K")
    return str(n)


def format_rating(rating: Any, count: Any = 0) -> str:
    """4.7, 52751 -> '4.7 (52,751)'; no count -> '4.7'; no rating -> ''."""
    try:
        r = float(rating)
    except Exception:
        return ""
    if r <= 0:
        return ""
    txt = f"{r:.1f}"
    try:
        c = int(float(count))
    except Exception:
        c = 0
    return f"{txt} ({c:,})" if c > 0 else txt


# ─────────────────────────────────────────────────────────────────────────────
# show status (running / completed)
# ─────────────────────────────────────────────────────────────────────────────

_STATUS_WORDS = {
    "ongoing": "running", "running": "running", "incomplete": "running", "notcompleted": "running",
    "completed": "completed", "complete": "completed", "finished": "completed", "ended": "completed",
}
_STATUS_KEYS = {"completionstatus", "showstatus", "seriesstatus", "channelstatus", "contentstatus",
                "publishstatus", "status"}
_DONE_FLAGS = {"iscompleted", "iscomplete", "completed", "isshowcompleted", "isfinished"}
_ONGOING_FLAGS = {"isongoing", "ongoing", "isrunning"}
_LABEL_KEYS = {"labels", "tags", "badges"}


def extract_status(node: Any) -> str:
    """'running' / 'completed' / '' from a SHOW dict (top level only, never from its episodes).
    Nothing is guessed: unknown values such as 'live' or 'published' give ''."""
    if not isinstance(node, dict):
        return ""
    for key in ("channel", "show"):
        if isinstance(node.get(key), dict):
            node = node[key]
            break
    items = {_norm_key(k): v for k, v in node.items()}

    def _word(value: Any) -> str:
        if isinstance(value, dict):
            value = value.get("name") or value.get("title") or value.get("label") or value.get("slug")
        return _STATUS_WORDS.get(_norm_key(value), "") if isinstance(value, str) else ""

    for k in _STATUS_KEYS:
        if _word(items.get(k)):
            return _word(items[k])
    for k, v in items.items():
        if (k in _DONE_FLAGS or k in _ONGOING_FLAGS) and isinstance(v, (bool, int)) and v in (0, 1):
            return "completed" if bool(v) == (k in _DONE_FLAGS) else "running"
    for k in _LABEL_KEYS:
        if isinstance(items.get(k), list):
            for v in items[k]:
                if _word(v):
                    return _word(v)
    return ""


# ─────────────────────────────────────────────────────────────────────────────
# titles
# ─────────────────────────────────────────────────────────────────────────────

_EN_TITLE_KEYS = ("english_title", "title_en", "title_english", "en_title", "titleenglish",
                  "title_in_english", "english_name", "name_en")
_LOCAL_TITLE_KEYS = ("local_title", "title_local", "regional_title", "title_regional",
                     "vernacular_title", "native_title", "original_title", "title_original",
                     "localized_title", "title_localized", "display_title", "hindi_title")
_TITLE_DICT_KEYS = ("titles", "title_translations", "translations", "localized_titles",
                    "title_i18n", "i18n")


def _s(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip() if isinstance(value, (str, int, float)) else ""


def title_candidates(node: Any) -> Dict[str, List[str]]:
    """All title strings found on a show dict -> {'en': [...], 'local': [...], 'plain': [...]}.
    'plain' is the normal `title` field (language unknown, decided by its script)."""
    res: Dict[str, List[str]] = {"en": [], "local": [], "plain": []}
    if not isinstance(node, dict):
        return res
    if isinstance(node.get("channel"), dict):
        node = node["channel"]
    elif isinstance(node.get("show"), dict):
        node = node["show"]
    try:
        lowered = {str(k).lower(): v for k, v in node.items()}
        for k in _EN_TITLE_KEYS:
            v = _s(lowered.get(k))
            if v:
                res["en"].append(v)
        for k in _LOCAL_TITLE_KEYS:
            v = _s(lowered.get(k))
            if v:
                res["local"].append(v)
        for k in _TITLE_DICT_KEYS:
            d = lowered.get(k)
            if isinstance(d, dict):
                for lk, lv in d.items():
                    t = _s(lv)
                    if not t:
                        continue
                    lk_n = str(lk).lower()
                    (res["en"] if lk_n in ("en", "eng", "english", "en-in", "en_in") else res["local"]).append(t)
        # title_<lang> style keys (title_ta, title_hindi ...)
        for k, v in lowered.items():
            if k.startswith("title_") and k not in _EN_TITLE_KEYS and k not in _LOCAL_TITLE_KEYS:
                t = _s(v)
                if t and len(k) <= 14:
                    (res["en"] if k.endswith(("_en", "_english")) else res["local"]).append(t)
        v = _s(lowered.get("title") or lowered.get("name"))
        if v:
            res["plain"].append(v)
    except Exception:
        pass
    return res


def split_titles(cands: Dict[str, List[str]], slug_title: str = "") -> Tuple[str, str]:
    """-> (english_title, local_title); either may be ''."""
    en = ""
    local = ""
    for t in cands.get("en", []):
        if is_latin_text(t):
            en = t
            break
    for t in cands.get("local", []):
        if has_non_latin(t):
            local = t
            break
    for t in cands.get("plain", []):
        if not en and is_latin_text(t):
            en = t
        elif not local and has_non_latin(t):
            local = t
    if not local and slug_title and has_non_latin(slug_title):
        local = slug_title
    return en, local


def combine_title(en: str, local: str, fallback: str = "") -> str:
    """'English | Local' (only the parts that exist and differ)."""
    en = (en or "").strip()
    local = (local or "").strip()
    if en and local and en.casefold() != local.casefold():
        return f"{en} | {local}"
    return en or local or (fallback or "").strip()


# ─────────────────────────────────────────────────────────────────────────────
# genres -> English
# ─────────────────────────────────────────────────────────────────────────────

_GENRE_MAP_RAW = {
    "Romance": ["रोमांस", "प्रेम", "प्रेम कहानी", "लव स्टोरी", "காதல்", "ரொமான்ஸ்", "காதல் கதை", "ప్రేమ", "రొమాన్స్",
                "ప్రేమ కథ", "പ്രണയം", "റൊമാൻസ്", "ಪ್ರೇಮ", "ರೊಮ್ಯಾನ್ಸ್", "ಪ್ರೇಮ ಕಥೆ", "রোমান্স", "প্রেম", "ভালোবাসা",
                "રોમાંસ", "પ્રેમ", "प्रेमकथा", "love story", "रोमॅन्स"],
    "Thriller": ["थ्रिलर", "रोमांच", "रोमांचक", "த்ரில்லர்", "திரில்லர்", "థ్రిల్లర్", "ത്രില്ലർ", "ಥ್ರಿಲ್ಲರ್",
                 "থ্রিলার", "થ્રિલર", "रोमांचकारी", "थरार", "थरारक", "રોમાંચક"],
    "Mystery": ["रहस्य", "रहस्यमय", "मिस्ट्री", "மர்மம்", "மிஸ்டரி", "மர்ம", "మిస్టరీ", "రహస్యం", "നിഗൂഢത", "മിസ്റ്ററി",
                "ರಹಸ್ಯ", "ಮಿಸ್ಟರಿ", "রহস্য", "মিস্ট্রি", "રહસ્ય", "મિસ્ટ્રી", "गूढकथा", "रहस्यकथा"],
    "Horror": ["हॉरर", "डरावनी", "डरावना", "भूतिया", "भूत", "ஹாரர்", "திகில்", "பேய்", "హారర్", "భయానక", "ഹൊറർ",
               "ഭീതി", "ಹಾರರ್", "ಭಯಾನಕ", "হরর", "ভৌতিক", "ভূতের", "હોરર", "ભૂતિયા", "भयकथा", "भयपट", "भीतीदायक"],
    "Fantasy": ["फैंटसी", "फ़ैंटेसी", "फैंटेसी", "कल्पनिक", "काल्पनिक", "பேண்டஸி", "ఫాంటసీ", "ഫാന്റസി", "ಫ್ಯಾಂಟಸಿ",
                "ফ্যান্টাসি", "ફૅન્ટેસી", "ફેન્ટસી", "કાલ્પનિક", "कल्पनारम्य", "फँटसी"],
    "Drama": ["ड्रामा", "नाटक", "நாடகம்", "டிராமா", "డ్రామా", "ഡ്രാമ", "ನಾಟಕ", "ಡ್ರಾಮಾ", "নাটক", "ড্রামা", "ડ્રામા",
              "નાટક", "नाट्य"],
    "Comedy": ["कॉमेडी", "हास्य", "हास्य-व्यंग्य", "நகைச்சுவை", "காமெடி", "కామెడీ", "హాస్యం", "കോമഡി", "ഹാസ്യം",
               "ಹಾಸ್ಯ", "ಕಾಮಿಡಿ", "কমেডি", "হাস্যরস", "કોમેડી", "હાસ્ય", "विनोदी", "विनोद"],
    "Family": ["पारिवारिक", "परिवार", "फैमिली", "குடும்பம்", "குடும்ப", "ஃபேமிலி", "కుటుంబం", "ఫ్యామిలీ", "കുടുംബം",
               "ഫാമിലി", "ಕುಟುಂಬ", "ಫ್ಯಾಮಿಲಿ", "পারিবারিক", "পরিবার", "ફેમિલી", "કૌટુંબિક", "કુટુંબ", "कौटुंबिक", "कुटुंब"],
    "Crime": ["क्राइम", "अपराध", "जुर्म", "குற்றம்", "க்ரைம்", "క్రైమ్", "నేరం", "ക്രൈം", "കുറ്റകൃത്യം", "ಕ್ರೈಂ",
              "ಅಪರಾಧ", "ক্রাইম", "অপরাধ", "ક્રાઈમ", "ગુનો", "ગુનાખોરી", "गुन्हेगारी", "गुन्हा"],
    "Suspense": ["सस्पेंस", "सस्पेन्स", "சஸ்பென்ஸ்", "సస్పెన్స్", "സസ്പെൻസ്", "ಸಸ್ಪೆನ್ಸ್", "সাসপেন্স", "સસ્પેન્સ", "सस्पेन्स"],
    "Action": ["एक्शन", "ஆக்ஷன்", "ஆக்ஷன", "యాక్షన్", "ആക്ഷൻ", "ಆಕ್ಷನ್", "অ্যাকশন", "એક્શન", "ॲक्शन"],
    "Motivation": ["प्रेरणा", "प्रेरक", "मोटिवेशन", "प्रेरणादायक", "உத்வேகம்", "ஊக்கம்", "மோட்டிவேஷன்", "ప్రేరణ",
                   "മോട്ടിവേഷൻ", "പ്രചോദനം", "ಪ್ರೇರಣೆ", "অনুপ্রেরণা", "প্রেরণা", "પ્રેરણા", "प्रेरणादायी"],
    "Self Help": ["आत्म सुधार", "सेल्फ हेल्प", "स्वयं सहायता", "சுய முன்னேற்றம்", "సెల్ఫ్ హెల్ప్", "സെൽഫ് ഹെൽപ്പ്"],
    "Biography": ["जीवनी", "बायोग्राफी", "சுயசரிதை", "జీవిత చరిత్ర", "ജീവചരിത്രം", "ಜೀವನಚರಿತ್ರೆ", "জীবনী", "જીવનચરિત્ર",
                  "चरित्र"],
    "Mythology": ["पौराणिक", "पुराण", "मिथक", "புராணம்", "పురాణం", "പുരാണം", "ಪುರಾಣ", "পুরাণ", "પૌરાણિક", "पौराणिक कथा"],
    "Spiritual": ["आध्यात्मिक", "अध्यात्म", "ஆன்மீகம்", "ఆధ్యాత్మికం", "ആത്മീയം", "ಆಧ್ಯಾತ್ಮಿಕ", "আধ্যাত্মিক",
                  "આધ્યાત્મિક"],
    "Devotional": ["भक्ति", "भक्ति संगीत", "धार्मिक", "பக்தி", "భక్తి", "ഭക്തി", "ಭಕ್ತಿ", "ভক্তি", "ભક્તિ", "धार्मिक कथा"],
    "Sci-Fi": ["विज्ञान कथा", "साइंस फिक्शन", "साई-फाई", "அறிவியல் புனைகதை", "சயின்ஸ் பிக்ஷன்", "సైన్స్ ఫిక్షన్",
               "സയൻസ് ഫിക്ഷൻ", "ವಿಜ್ಞಾನ ಕಾಲ್ಪನಿಕ", "সায়েন্স ফিকশন", "સાયન્સ ફિક્શન", "विज्ञानकथा"],
    "Historical": ["ऐतिहासिक", "इतिहास", "வரலாறு", "வரலாற்று", "చరిత్ర", "చారిత్రక", "ചരിത്രം", "ചരിത്രപരം", "ಐತಿಹಾಸಿಕ",
                   "ইতিহাস", "ঐতিহাসিক", "ઐતિહાસિક", "ઇતિહાસ", "ऐतिहासिक कथा"],
    "Kids": ["बच्चों की कहानियाँ", "बच्चों", "बाल कहानियाँ", "बाल", "குழந்தைகள்", "சிறுவர்", "పిల్లల", "పిల్లలు",
             "കുട്ടികൾ", "ಮಕ್ಕಳ", "শিশু", "বাচ্চাদের", "બાળકો", "બાળ", "मुलांसाठी", "बालकथा"],
    "Social": ["सामाजिक", "சமூகம்", "சமூக", "సామాజిక", "സാമൂഹികം", "ಸಾಮಾಜಿಕ", "সামাজিক", "સામાજિક"],
    "Detective": ["जासूसी", "डिटेक्टिव", "துப்பறியும்", "డిటెక్టివ్", "ഡിറ്റക്ടീവ്", "ಡಿಟೆಕ್ಟಿವ್", "গোয়েন্দা", "જાસૂસી",
                  "गुप्तहेर"],
    "Supernatural": ["अलौकिक", "अतिप्राकृतिक", "அமானுஷ்யம்", "అతీంద్రియ", "അതീന്ദ്രിയ", "ಅತಿಮಾನುಷ", "অলৌকিক", "અલૌકિક"],
    "Story": ["कहानी", "कहानियाँ", "कथा", "கதை", "కథ", "కథలు", "കഥ", "ಕಥೆ", "গল্প", "વાર્તા", "गोष्ट"],
    "Novel": ["उपन्यास", "நாவல்", "నవల", "നോവൽ", "ಕಾದಂಬರಿ", "উপন্যাস", "નવલકથા", "कादंबरी"],
    "Poetry": ["कविता", "शायरी", "கவிதை", "కవిత", "കവിത", "ಕವನ", "কবিতা", "કવિતા"],
    "Health": ["स्वास्थ्य", "सेहत", "ஆரோக்கியம்", "ఆరోగ్యం", "ആരോഗ്യം", "ಆರೋಗ್ಯ", "স্বাস্থ্য", "આરોગ્ય", "आरोग्य"],
    "Business": ["व्यापार", "बिज़नेस", "बिजनेस", "வணிகம்", "వ్యాపారం", "ബിസിനസ്", "ವ್ಯಾಪಾರ", "ব্যবসা", "વ્યવસાય",
                 "व्यवसाय"],
    "Adventure": ["रोमांचकारी यात्रा", "साहसिक", "एडवेंचर", "சாகசம்", "అడ్వెంచర్", "സാഹസികം", "ಸಾಹಸ", "অ্যাডভেঞ্চার",
                  "સાહસ"],
    "Rural": ["ग्रामीण", "गाँव की कहानियाँ", "கிராமம்", "గ్రామీణ", "ഗ്രാമീണ", "ಗ್ರಾಮೀಣ", "গ্রামীণ", "ગ્રામીણ", "ग्रामीण कथा"],
    "Inspirational": ["प्रेरणादायक कहानियाँ", "இன்ஸ்பிரேஷனல்", "ఇన్స్పిరేషనల్"],
    "Women": ["महिला", "नारी", "பெண்கள்", "మహిళలు", "സ്ത്രീ", "ಮಹಿಳೆ", "নারী", "મહિલા"],
    "Sex Education": ["सेक्स एजुकेशन", "यौन शिक्षा"],
    "Podcast": ["पॉडकास्ट", "பாட்காஸ்ட்", "పాడ్‌కాస్ట్", "പോഡ്കാസ്റ്റ്", "ಪಾಡ್ಕಾಸ್ಟ್", "পডকাস্ট", "પોડકાસ્ટ"],
    "Music": ["संगीत", "இசை", "సంగీతం", "സംഗീതം", "ಸಂಗೀತ", "সঙ্গীত", "સંગીત"],
    "Education": ["शिक्षा", "கல்வி", "విద్య", "വിദ്യാഭ്യാസം", "ಶಿಕ್ಷಣ", "শিক্ষা", "શિક્ષણ"],
    "Science": ["विज्ञान", "அறிவியல்", "శాస్త్రం", "ശാസ്ത്രം", "ವಿಜ್ಞಾನ", "বিজ্ঞান", "વિજ્ઞાન"],
    "Entertainment": ["मनोरंजन", "பொழுதுபோக்கு", "వినోదం", "വിനോദം", "ಮನರಂಜನೆ", "বিনোদন", "મનોરંજન"],
}

_GENRE_LOOKUP: Dict[str, str] = {}
for _eng, _locals in _GENRE_MAP_RAW.items():
    for _loc in _locals:
        _GENRE_LOOKUP[_loc.strip().casefold()] = _eng
    _GENRE_LOOKUP[_eng.casefold()] = _eng


def genre_to_english(item: str) -> str:
    """One genre label -> English. Latin labels are kept, known local labels are translated,
    unknown local labels are returned unchanged (caller decides)."""
    t = re.sub(r"\s+", " ", (item or "").strip())
    if not t:
        return ""
    if is_latin_text(t):
        return t
    hit = _GENRE_LOOKUP.get(t.casefold())
    if hit:
        return hit
    # partial match: the longest known local word contained in the label
    best = ""
    for loc, eng in _GENRE_LOOKUP.items():
        if has_non_latin(loc) and len(loc) >= 3 and loc in t.casefold() and len(loc) > len(best):
            best = loc
    return _GENRE_LOOKUP[best] if best else t


def genres_to_english(items: List[str]) -> List[str]:
    """Translate + de-duplicate a genre list (order kept). Labels that stay non-Latin are kept
    (the caller may still replace them with the English API answer)."""
    out: List[str] = []
    seen = set()
    for raw in items or []:
        eng = genre_to_english(raw)
        if eng and eng.casefold() not in seen:
            seen.add(eng.casefold())
            out.append(eng)
    return out


def english_only_genres(text: str) -> str:
    """'Mystery, रहस्य, Drama' -> 'Mystery, Drama' (drops what is still not English)."""
    parts = [p.strip() for p in (text or "").split(",")]
    kept = [p for p in genres_to_english(parts) if p and is_latin_text(p)]
    return ", ".join(kept)


# ─────────────────────────────────────────────────────────────────────────────
# title translation fallback (used only when KukuFM gives just ONE of the two titles)
# ─────────────────────────────────────────────────────────────────────────────
# Several free translators are tried one after another (cloud servers are often blocked or
# rate-limited by a single one), results are cached in memory AND in the bot database, and when
# every online translator fails a built-in offline transliteration still produces an English
# (Latin script) title for Tamil / Hindi / Telugu / ... titles.

import hashlib
import logging
import time
from urllib.parse import quote

_log = logging.getLogger("show_meta")

LANG_CODES = {
    "tamil": "ta", "hindi": "hi", "telugu": "te", "malayalam": "ml", "kannada": "kn",
    "bengali": "bn", "marathi": "mr", "gujarati": "gu", "english": "en",
}
_TR_CACHE: Dict[Tuple[str, str, str], str] = {}
_TR_DOWN_UNTIL = 0.0          # all providers failed recently -> do not make the next card wait again
_UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"}


def _db_cache_key(text: str, source: str, target: str) -> str:
    return "titletr_%s_%s_%s" % (source, target, hashlib.md5(text.encode("utf-8")).hexdigest()[:20])


def _db_cache_get(text: str, source: str, target: str) -> str:
    try:
        from admin_db import get_setting
        return get_setting(_db_cache_key(text, source, target), "") or ""
    except Exception:
        return ""


def _db_cache_set(text: str, source: str, target: str, value: str) -> None:
    try:
        from admin_db import set_setting
        set_setting(_db_cache_key(text, source, target), value)
    except Exception:
        pass


def _prov_google_gtx(requests, text, source, target):
    r = requests.get("https://translate.googleapis.com/translate_a/single",
                     params={"client": "gtx", "sl": source, "tl": target, "dt": "t", "q": text},
                     headers=_UA, timeout=(3, 5))
    if not r.ok:
        raise RuntimeError(f"HTTP {r.status_code}")
    data = r.json()
    return "".join(seg[0] for seg in (data[0] or []) if seg and seg[0])


def _prov_google_dict(requests, text, source, target):
    r = requests.get("https://clients5.google.com/translate_a/t",
                     params={"client": "dict-chrome-ex", "sl": source, "tl": target, "q": text},
                     headers=_UA, timeout=(3, 5))
    if not r.ok:
        raise RuntimeError(f"HTTP {r.status_code}")
    data = r.json()
    if isinstance(data, dict):
        return "".join(x.get("trans", "") for x in data.get("sentences", []) if isinstance(x, dict))
    if isinstance(data, list) and data:
        first = data[0]
        return first if isinstance(first, str) else (first[0] if isinstance(first, list) and first else "")
    return ""


def _prov_mymemory(requests, text, source, target):
    if source == "auto":
        raise RuntimeError("needs a source language")
    r = requests.get("https://api.mymemory.translated.net/get",
                     params={"q": text, "langpair": f"{source}|{target}"}, headers=_UA, timeout=(3, 5))
    if not r.ok:
        raise RuntimeError(f"HTTP {r.status_code}")
    out = str((r.json().get("responseData") or {}).get("translatedText") or "")
    if "MYMEMORY WARNING" in out.upper() or "INVALID" in out.upper()[:20]:
        raise RuntimeError("quota / invalid")
    return out


def _prov_lingva(requests, text, source, target):
    last = None
    for host in ("https://lingva.ml", "https://lingva.thedaviddelta.com"):
        try:
            r = requests.get(f"{host}/api/v1/{source}/{target}/{quote(text, safe='')}",
                             headers=_UA, timeout=(3, 5))
            if r.ok:
                out = str(r.json().get("translation") or "")
                if out:
                    return out
            last = RuntimeError(f"HTTP {r.status_code}")
        except Exception as exc:
            last = exc
    raise last or RuntimeError("no answer")


_PROVIDERS = (("google", _prov_google_gtx), ("google-dict", _prov_google_dict),
              ("mymemory", _prov_mymemory), ("lingva", _prov_lingva))


def translate_text(text: str, target: str, source: str = "auto", accept=None) -> str:
    """Translate a short title. '' when every provider failed. `accept(out)->bool` lets the caller
    reject a useless answer (wrong script / unchanged) so the NEXT provider is tried instead."""
    global _TR_DOWN_UNTIL
    text = (text or "").strip()
    if not text or not target:
        return ""
    key = (text, source, target)
    if key in _TR_CACHE:
        return _TR_CACHE[key]
    cached = _db_cache_get(text, source, target)
    if cached and (accept is None or accept(cached)):
        _TR_CACHE[key] = cached
        return cached
    if time.time() < _TR_DOWN_UNTIL:
        return ""
    try:
        import requests
    except Exception:
        return ""
    started = time.time()
    errors = []
    for name, fn in _PROVIDERS:
        if time.time() - started > 12:
            break
        try:
            out = re.sub(r"\s+", " ", (fn(requests, text, source, target) or "")).strip()
            if out and (accept is None or accept(out)):
                _TR_CACHE[key] = out
                _db_cache_set(text, source, target, out)
                _log.info("[title] translated via %s (%s->%s)", name, source, target)
                return out
            errors.append(f"{name}: unusable answer")
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    _log.warning("[title] translation failed %s->%s for %r -> %s", source, target, text[:40], "; ".join(errors))
    if all("unusable" not in e for e in errors):
        _TR_DOWN_UNTIL = time.time() + 90         # network problem: skip for 90 s
    return ""


# ---- offline transliteration (Indic script -> Latin letters) -------------------------------------
_BLOCKS = (0x0900, 0x0980, 0x0A80, 0x0B80, 0x0C00, 0x0C80, 0x0D00)   # Dev, Beng, Guj, Tamil, Tel, Kan, Mal
_IND_VOWELS = {0x05: "a", 0x06: "a", 0x07: "i", 0x08: "i", 0x09: "u", 0x0A: "u", 0x0B: "ri", 0x0E: "e",
               0x0F: "e", 0x10: "ai", 0x12: "o", 0x13: "o", 0x14: "au"}
_IND_SIGNS = {0x3E: "a", 0x3F: "i", 0x40: "i", 0x41: "u", 0x42: "u", 0x43: "ri", 0x46: "e", 0x47: "e",
              0x48: "ai", 0x4A: "o", 0x4B: "o", 0x4C: "au"}
_IND_CONS = {0x15: "k", 0x16: "kh", 0x17: "g", 0x18: "gh", 0x19: "ng", 0x1A: "ch", 0x1B: "chh", 0x1C: "j",
             0x1D: "jh", 0x1E: "ny", 0x1F: "t", 0x20: "th", 0x21: "d", 0x22: "dh", 0x23: "n", 0x24: "t",
             0x25: "th", 0x26: "d", 0x27: "dh", 0x28: "n", 0x29: "n", 0x2A: "p", 0x2B: "ph", 0x2C: "b",
             0x2D: "bh", 0x2E: "m", 0x2F: "y", 0x30: "r", 0x31: "r", 0x32: "l", 0x33: "l", 0x34: "zh",
             0x35: "v", 0x36: "sh", 0x37: "sh", 0x38: "s", 0x39: "h"}
_MAL_CHILLU = {0x0D7A: "n", 0x0D7B: "n", 0x0D7C: "r", 0x0D7D: "l", 0x0D7E: "l", 0x0D7F: "k"}
_NORTH = (0x0900, 0x0980, 0x0A80)          # schwa at the end of a word is silent in these


def _block_of(cp: int):
    for base in _BLOCKS:
        if base <= cp < base + 0x80:
            return base
    return None


def indic_to_latin(text: str) -> str:
    """'சொர்ணபுரி - ஒரு மர்ம தேசம்' -> 'Sornapuri - Oru Marma Desam' (rough, readable)."""
    out: List[str] = []
    chars = list(text or "")
    n = len(chars)
    i = 0
    while i < n:
        ch = chars[i]
        cp = ord(ch)
        base = _block_of(cp)
        if base is None:
            out.append(ch)
            i += 1
            continue
        if cp in _MAL_CHILLU:
            out.append(_MAL_CHILLU[cp])
            i += 1
            continue
        rel = cp - base
        if rel in _IND_VOWELS:
            out.append(_IND_VOWELS[rel])
            i += 1
        elif rel in _IND_CONS:
            syl = _IND_CONS[rel]
            if base == 0x0B80 and rel == 0x1A:
                syl = "s"                                 # Tamil ச is mostly read as 's'
            elif base == 0x0B80 and rel == 0x24:
                syl = "th"                                # Tamil த
            nxt = chars[i + 1] if i + 1 < n else ""
            nrel = (ord(nxt) - base) if nxt and _block_of(ord(nxt)) == base else -1
            if nrel in _IND_SIGNS:
                out.append(syl + _IND_SIGNS[nrel])
                i += 2
            elif nrel == 0x4D:                            # virama: no vowel
                out.append(syl)
                i += 2
            else:
                after = chars[i + 1] if i + 1 < n else ""
                word_end = (not after) or (not _block_of(ord(after))) or ord(after) - (base or 0) in (0x02, 0x03)
                prev_virama = i > 0 and _block_of(ord(chars[i - 1])) == base and ord(chars[i - 1]) - base == 0x4D
                if word_end and base in _NORTH and not prev_virama:
                    out.append(syl)                       # Hindi / Marathi / Bengali / Gujarati: silent final 'a'
                else:
                    out.append(syl + "a")
                i += 1
        elif rel == 0x02 or rel == 0x01:
            out.append("m" if rel == 0x02 else "n")
            i += 1
        elif rel == 0x03:
            out.append("h")
            i += 1
        elif 0x66 <= rel <= 0x6F:
            out.append(str(rel - 0x66))
            i += 1
        else:
            i += 1                                        # nukta, avagraha, stray signs ...
    res = "".join(out)
    res = re.sub(r"\s+", " ", res).strip()
    return " ".join((w[:1].upper() + w[1:]) if w[:1].isalpha() else w for w in res.split(" "))


def english_title_from_local(local: str, lang_name: str) -> str:
    """Tamil / Hindi / ... title -> English title (translation, else offline transliteration)."""
    code = LANG_CODES.get((lang_name or "").lower(), "auto")

    def _ok(o: str) -> bool:
        return bool(o) and is_latin_text(o) and o.casefold() != (local or "").casefold()

    out = translate_text(local, "en", code, accept=_ok)
    if _ok(out):
        return out
    try:
        out = indic_to_latin(local)
        if _ok(out):
            _log.info("[title] used offline transliteration for %r", (local or "")[:40])
            return out
    except Exception:
        pass
    return ""


def local_title_from_english(en: str, lang_name: str) -> str:
    """English title -> title in the show's own language ('' when not possible)."""
    code = LANG_CODES.get((lang_name or "").lower())
    if not code or code == "en":
        return ""

    def _ok(o: str) -> bool:
        return bool(o) and has_non_latin(o) and o.casefold() != (en or "").casefold()

    out = translate_text(en, code, "en", accept=_ok)
    return out if _ok(out) else ""


# ─────────────────────────────────────────────────────────────────────────────
# plays / rating scraped from a public show page (kukufm.com / kukutv.com / kukutv.app ...)
# ─────────────────────────────────────────────────────────────────────────────

def stats_from_html(html: str) -> Dict[str, Any]:
    """Plays / rating / rating-count from a page: JSON-LD (schema.org aggregateRating), the Next.js
    data blob and plain 'ratingValue' / '261M plays' texts."""
    out = {"plays": 0, "rating": 0.0, "rating_count": 0}
    if not html:
        return out
    try:
        import json as _json
        blobs = re.findall(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, flags=re.S | re.I)
        m = re.search(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, flags=re.S)
        if m:
            blobs.append(m.group(1))
        for raw in blobs:
            try:
                data = _json.loads(raw.strip())
            except Exception:
                continue
            nodes = data if isinstance(data, list) else [data]
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                ar = node.get("aggregateRating")
                if isinstance(ar, dict):
                    rv = _to_number(ar.get("ratingValue"))
                    rc = _to_number(ar.get("ratingCount") or ar.get("reviewCount"))
                    if rv and 0 < rv <= 5 and not out["rating"]:
                        out["rating"] = float(rv)
                    if rc and rc > 0 and not out["rating_count"]:
                        out["rating_count"] = int(rc)
                st = extract_stats(node)
                for k in ("plays", "rating", "rating_count"):
                    if not out[k] and st[k]:
                        out[k] = st[k]
        if not out["rating"]:
            mm = re.search(r'"?ratingValue"?\s*[:=]\s*"?([0-5](?:\.\d+)?)', html)
            if mm:
                out["rating"] = float(mm.group(1))
        if not out["rating_count"]:
            mm = re.search(r'"?(?:ratingCount|reviewCount)"?\s*[:=]\s*"?(\d+)', html)
            if mm:
                out["rating_count"] = int(mm.group(1))
        if not out["plays"]:
            mm = re.search(r'(\d[\d.,]*\s*(?:[KkMmBb]|lakh|crore|Cr)?)\+?\s*(?:plays|listens|views)\b', html, flags=re.I)
            if mm:
                num = _to_number(mm.group(1).replace(" ", ""))
                if num and num >= 100:
                    out["plays"] = int(num)
    except Exception:
        pass
    return out
