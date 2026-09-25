"""User-selectable Unicode font system.

10 fonts, chosen by index (1..10). ``convert_text(text, font_id)`` renders a
string in the requested font. Font 0 (or any invalid id) leaves text untouched
(default / "no font").
"""
import logging

logger = logging.getLogger("supreme.fonts")

_DEFAULT_SAMPLE = "Team Supreme"

_UPPER_SET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_LOWER_SET = "abcdefghijklmnopqrstuvwxyz"
_DIGIT_SET = "0123456789"

# ---------------- per-char maps ----------------

_SMALLCAPS_LOWER = "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ"

_GREEKCYR_UPPER = "ΛΒСДΕƑΓΗΙЈΚLМΝΟРQRSТUVWХΥΖ"
_GREEKCYR_LOWER = "αвс∂ҽƒɢнιʝкℓɱɴσρզɾѕтυνωχуz"

# Mathematical Alphanumeric Symbols bases (uppercase A / lowercase a).
_ITALIC_UPPER_BASE, _ITALIC_LOWER_BASE = 0x1D434, 0x1D44E
_SBITALIC_UPPER_BASE, _SBITALIC_LOWER_BASE = 0x1D63C, 0x1D656
_BOLD_UPPER_BASE, _BOLD_LOWER_BASE = 0x1D400, 0x1D41A
_SCRIPT_UPPER_BASE, _SCRIPT_LOWER_BASE = 0x1D49C, 0x1D4B6
_BOLD_SCRIPT_UPPER_BASE, _BOLD_SCRIPT_LOWER_BASE = 0x1D4D0, 0x1D4EA
_FRAKTUR_UPPER_BASE, _FRAKTUR_LOWER_BASE = 0x1D56C, 0x1D586
_MONO_UPPER_BASE, _MONO_LOWER_BASE = 0x1D670, 0x1D68A


def _build_map(upper: str, lower: str, digits: str = None):
    m = {}
    for src, dst in ((_UPPER_SET, upper), (_LOWER_SET, lower)):
        if len(src) == len(dst):
            m.update(dict(zip(src, dst)))
        else:
            logger.warning("font map size mismatch: %s chars", len(dst))
    if digits:
        if len(digits) == 10:
            m.update(dict(zip(_DIGIT_SET, digits)))
        elif digits != "":
            logger.warning("font digit map size mismatch")
    return m


def _math_map(upper_base: int, lower_base: int):
    """Build A-Z/a-z map from a contiguous Mathematical Alphanumeric block."""
    m = {}
    m.update(dict(zip(_UPPER_SET, (chr(upper_base + i) for i in range(26)))))
    m.update(dict(zip(_LOWER_SET, (chr(lower_base + i) for i in range(26)))))
    return m


def _build_script():
    """Mathematical Script (𝒜-𝓏) but with lowercase e kept as italic e."""
    m = _math_map(_SCRIPT_UPPER_BASE, _SCRIPT_LOWER_BASE)
    m["e"] = "\U0001D452"  # MATHEMATICAL ITALIC SMALL E
    return m


def _build_title():
    """First letter of each word keeps plain Latin caps, rest -> small caps."""
    m = {}
    m.update(dict(zip(_UPPER_SET, _SMALLCAPS_LOWER)))
    m.update(dict(zip(_LOWER_SET, _SMALLCAPS_LOWER)))
    return m


# id -> (name, char map).  id 0 = disabled (no conversion).
_FONTS = {
    1: ("Italic", _math_map(_ITALIC_UPPER_BASE, _ITALIC_LOWER_BASE)),
    2: ("Sans Bold Italic", _math_map(_SBITALIC_UPPER_BASE, _SBITALIC_LOWER_BASE)),
    3: ("Bold", _math_map(_BOLD_UPPER_BASE, _BOLD_LOWER_BASE)),
    4: ("Greekcyr", _build_map(_GREEKCYR_UPPER, _GREEKCYR_LOWER)),
    5: ("Script", _build_script()),
    6: ("Bold Script", _math_map(_BOLD_SCRIPT_UPPER_BASE, _BOLD_SCRIPT_LOWER_BASE)),
    7: ("Fraktur", _math_map(_FRAKTUR_UPPER_BASE, _FRAKTUR_LOWER_BASE)),
    8: ("Small Caps", _build_map(_SMALLCAPS_LOWER, _SMALLCAPS_LOWER, "")),
    9: ("Title", _build_title()),
    10: ("Monospace", _math_map(_MONO_UPPER_BASE, _MONO_LOWER_BASE)),
}

# post-processing: case handling for fonts that need extra coverage.
for _fid, (_name, _mp) in _FONTS.items():
    if _fid == 8:
        # small caps: keep uppercase letters identical too
        _mp.update(dict(zip(_UPPER_SET, _SMALLCAPS_LOWER)))
    elif _fid == 4:
        # Greekcyr keeps these letters plain Latin (matches Tҽαɱ Sυρɾҽɱҽ)
        _mp.update(dict(zip("TSUVWYZ", "TSUVWYZ")))


def is_valid_font(font_id) -> bool:
    try:
        return int(font_id) in _FONTS
    except (TypeError, ValueError):
        return False


def convert_text(text: str, font_id) -> str:
    """Render ``text`` in font ``font_id``. Invalid/None/0 => unchanged."""
    try:
        fid = int(font_id)
    except (TypeError, ValueError):
        return text
    if fid == 0 or fid not in _FONTS:
        return text
    mp = _FONTS[fid][1]
    if fid == 9:
        # Title: first letter of each word stays plain caps, rest small caps.
        out = []
        new_word = True
        for ch in text:
            if ch.isspace():
                new_word = True
                out.append(ch)
            elif new_word:
                out.append(ch.upper())
                new_word = False
            else:
                out.append(mp.get(ch, ch))
        return "".join(out)
    return "".join(mp.get(ch, ch) for ch in text)


def get_font_list():
    """[(id, name, converted sample), ...] for the given ids (1..10)."""
    rows = []
    for fid in range(1, 11):
        name = _FONTS[fid][0]
        rows.append((fid, name, convert_text(_DEFAULT_SAMPLE, fid)))
    return rows


def get_font_name(font_id):
    try:
        fid = int(font_id)
    except (TypeError, ValueError):
        return "Default"
    if fid == 0 or fid not in _FONTS:
        return "Default"
    return _FONTS[fid][0]