# don't needed this now but still kept for backup 
# Made by Pro Developer

import html as _html
import unicodedata
from typing import Iterable, List, Sequence, Tuple, Union

Pair = Tuple[object, object]

_VS16 = "\ufe0f"
_ZWJ = "\u200d"

# BMP code points that render as 2-cell emoji (the astral ones are caught by >= 0x1F000)
_WIDE_BMP = {
    0x231A, 0x231B, 0x23E9, 0x23EA, 0x23EB, 0x23EC, 0x23F0, 0x23F3, 0x25FD, 0x25FE,
    0x2614, 0x2615, 0x2648, 0x2649, 0x264A, 0x264B, 0x264C, 0x264D, 0x264E, 0x264F,
    0x2650, 0x2651, 0x2652, 0x2653, 0x267F, 0x2693, 0x26A1, 0x26AA, 0x26AB, 0x26BD,
    0x26BE, 0x26C4, 0x26C5, 0x26CE, 0x26D4, 0x26EA, 0x26F2, 0x26F3, 0x26F5, 0x26FA,
    0x26FD, 0x2705, 0x270A, 0x270B, 0x2728, 0x274C, 0x274E, 0x2753, 0x2754, 0x2755,
    0x2757, 0x2795, 0x2796, 0x2797, 0x27B0, 0x27BF, 0x2B1B, 0x2B1C, 0x2B50, 0x2B55,
}


def display_width(text: str) -> int:
    """Number of monospace cells `text` occupies (emoji = 2, combining marks = 0)."""
    width = 0
    last = 0          # width of the previous visible character
    join_next = False
    for ch in str(text):
        if ch == _VS16:                      # emoji presentation: previous char becomes 2 wide
            if last == 1:
                width += 1
                last = 2
            continue
        if ch == _ZWJ:
            join_next = True
            continue
        cat = unicodedata.category(ch)
        if cat in ("Mn", "Me", "Mc", "Cf", "Cc"):
            continue
        if join_next:                        # part of a ZWJ emoji sequence: no extra width
            join_next = False
            continue
        cp = ord(ch)
        if cp >= 0x1F000 or cp in _WIDE_BMP or unicodedata.east_asian_width(ch) in ("W", "F"):
            cw = 2
        else:
            cw = 1
        width += cw
        last = cw
    return width


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def _cut(text: str, width: int, ellipsis: str = "…") -> str:
    """Cut `text` to at most `width` cells (adds an ellipsis when something was removed)."""
    if display_width(text) <= width:
        return text
    out = ""
    for ch in text:
        if display_width(out + ch + ellipsis) > width:
            break
        out += ch
    return out.rstrip() + ellipsis


def _wrap(text: str, width: int, max_lines: int) -> List[str]:
    """Word-wrap `text` into lines of at most `width` cells (max `max_lines`, last one gets '…')."""
    text = " ".join(str(text).split())
    if not text:
        return [""]
    lines: List[str] = []
    current = ""
    for word in text.split(" "):
        candidate = word if not current else f"{current} {word}"
        if display_width(candidate) <= width:
            current = candidate
            continue
        if current:
            lines.append(current)
            current = ""
        while display_width(word) > width:          # one very long word: hard break
            piece = ""
            for ch in word:
                if display_width(piece + ch) > width:
                    break
                piece += ch
            if not piece:                           # a single char wider than the column
                piece = word[0]
            lines.append(piece)
            word = word[len(piece):]
        current = word
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        lines[-1] = last + "…" if display_width(last) < width else _cut(last + "…", width)
    return lines or [""]


def create_box_table(
    data: Union[Sequence[Pair], Iterable[Pair]],
    max_value_width: int = 18,
    max_label_width: int = 14,
    max_lines: int = 3,
    row_separators: bool = True,
) -> str:
    """
    Build a two column box table.

    data             list of (label, value) pairs.
    max_value_width  widest the value column may become (longer values wrap).
    max_label_width  widest the label column may become (longer labels are cut).
    max_lines        maximum lines one value may use (the rest is cut with "…").
    row_separators   False = compact table (no line between rows).
    """
    rows = [(str(k), str(v)) for k, v in (data or [])]
    if not rows:
        return ""

    labels = [_cut(" ".join(k.split()), max_label_width) for k, _ in rows]
    value_lines = [_wrap(v, max_value_width, max_lines) for _, v in rows]

    col1 = max(display_width(k) for k in labels)
    col2 = max(display_width(line) for lines in value_lines for line in lines)

    top = f"┌{'─' * (col1 + 2)}┬{'─' * (col2 + 2)}┐"
    middle = f"├{'─' * (col1 + 2)}┼{'─' * (col2 + 2)}┤"
    bottom = f"└{'─' * (col1 + 2)}┴{'─' * (col2 + 2)}┘"

    out = [top]
    for i, (label, lines) in enumerate(zip(labels, value_lines)):
        for j, line in enumerate(lines):
            left = label if j == 0 else ""
            out.append(f"│ {_pad(left, col1)} │ {_pad(line, col2)} │")
        if row_separators and i != len(rows) - 1:
            out.append(middle)
    out.append(bottom)
    return "\n".join(out)


def html_pre_table(data: Sequence[Pair], **kwargs) -> str:
    """create_box_table() wrapped in an HTML-escaped <pre> block (parse_mode=HTML)."""
    table = create_box_table(data, **kwargs)
    if not table:
        return ""
    return f"<pre>{_html.escape(table, quote=False)}</pre>"


def visible_length(html_text: str) -> int:
    """Length of an HTML message after Telegram strips the tags (for the 1024 / 4096 limits)."""
    import re
    return len(_html.unescape(re.sub(r"<[^>]+>", "", html_text or "")))
