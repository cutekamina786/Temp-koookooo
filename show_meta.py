"""Show metadata helpers: plays / rating extraction + formatting, English title / local title
detection and local-language genre -> English genre conversion.

Everything here is pure (no network) and never raises.
"""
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

LANG_CODES = {
    "tamil": "ta", "hindi": "hi", "telugu": "te", "malayalam": "ml", "kannada": "kn",
    "bengali": "bn", "marathi": "mr", "gujarati": "gu", "english": "en",
}
_TR_CACHE: Dict[Tuple[str, str, str], str] = {}


def translate_text(text: str, target: str, source: str = "auto") -> str:
    """Translate a short title with the public Google endpoint. '' on any problem
    (no network, blocked, bad answer) - the caller then simply shows what it has."""
    text = (text or "").strip()
    if not text or not target:
        return ""
    key = (text, source, target)
    if key in _TR_CACHE:
        return _TR_CACHE[key]
    out = ""
    try:
        import requests
        r = requests.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": source, "tl": target, "dt": "t", "q": text},
            headers={"User-Agent": "Mozilla/5.0"}, timeout=(3, 5),
        )
        if r.ok:
            data = r.json()
            out = "".join(seg[0] for seg in (data[0] or []) if seg and seg[0]).strip()
    except Exception:
        out = ""
    if out:
        _TR_CACHE[key] = out
    return out


def english_title_from_local(local: str, lang_name: str) -> str:
    """Tamil / Hindi / ... title -> English title ('' when not possible)."""
    code = LANG_CODES.get((lang_name or "").lower(), "auto")
    out = translate_text(local, "en", code)
    out = re.sub(r"\s+", " ", out).strip()
    if out and is_latin_text(out) and out.casefold() != (local or "").casefold():
        return out
    return ""


def local_title_from_english(en: str, lang_name: str) -> str:
    """English title -> title in the show's own language ('' when not possible)."""
    code = LANG_CODES.get((lang_name or "").lower())
    if not code or code == "en":
        return ""
    out = translate_text(en, code, "en")
    out = re.sub(r"\s+", " ", out).strip()
    if out and has_non_latin(out) and out.casefold() != (en or "").casefold():
        return out
    return ""
