"""Small shared helpers for hosted-bot command handlers."""
import re

_DELAY_SUFFIX_RE = re.compile(r"(?i)\bdelay\s*[:=]?\s*([0-9]*\.?[0-9]+)\s*$")


def parse_delay_suffix(text):
    """Per-run delay override: any loop command may end with `delay 0.2`
    (or `delay=0.2`). Returns (clean_text, delay_seconds_or_None) with the
    suffix stripped from text. The stored default delay is untouched."""
    if not text:
        return text or "", None
    m = _DELAY_SUFFIX_RE.search(text)
    if not m:
        return text, None
    try:
        delay = max(0.0, float(m.group(1)))
    except (TypeError, ValueError):
        return text, None
    return text[:m.start()].rstrip(), delay