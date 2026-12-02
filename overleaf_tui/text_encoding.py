"""Conversions between Overleaf's text encodings and the editor's display strings.

Overleaf positions are JavaScript string indices, i.e. UTF-16 code units. Three kinds of strings meet here:
- display string: a normal Python str as shown in the editor (one char per code point);
- unit string: a Python str with one char per UTF-16 code unit (a non-BMP character is stored as its two
  surrogate chars), so Python indexing equals JavaScript indexing and json.dumps() emits what JS would send;
- joinDoc line: UTF-8 bytes packed one per char into U+0000..U+00FF by the server's `encodeForWebsockets`
  (services/real-time/app/js/WebsocketController.js L292, overleaf/overleaf@e039ad26).

Used by doc_sync, realtime and the UI; no CLI. Tests: test_text_encoding_conversions in tests/test_doc_sync.py.
"""

import re

REPLACEMENT_CHARACTER = "\ufffd"
FIRST_ASTRAL_CODE_POINT = 0x10000
HIGH_SURROGATE_BASE = 0xD800
LOW_SURROGATE_BASE = 0xDC00
SURROGATE_PAYLOAD_BITS = 10
SURROGATE_PAYLOAD_MASK = 0x3FF

ASTRAL_CHARACTER = re.compile("[\U00010000-\U0010ffff]")
# Seen from the display side, what the server rewrites to U+FFFD in inserted text: it replaces every
# surrogate code unit (services/document-updater/app/js/UpdateManager.js L357-L359).
UNSENDABLE_CHARACTER = re.compile("[\ud800-\udfff\U00010000-\U0010ffff]")


def decode_joindoc_line(packed: str) -> str:
    """Return the display text of a joinDoc line (or of a range text sent with encodeRanges).

    The server sends `unescape(encodeURIComponent(text))`, one char per UTF-8 byte; the web undoes it with
    decodeURIComponent(escape(text)) (services/web/frontend/js/utils/decode-utf8.ts). Malformed input raises
    UnicodeError, as the JS throws URIError.
    """
    return packed.encode("latin-1").decode("utf-8")


def to_units(display: str) -> str:
    """Return `display` as a unit string: every non-BMP character becomes its two surrogate chars.

    Idempotent: a unit string has no non-BMP characters, so it comes back unchanged.
    """
    if display.isascii():
        return display
    return ASTRAL_CHARACTER.sub(_surrogate_pair, display)


def _surrogate_pair(match: re.Match) -> str:
    """Return the UTF-16 high and low surrogate of one non-BMP character as two chars."""
    offset = ord(match.group()) - FIRST_ASTRAL_CODE_POINT
    high = HIGH_SURROGATE_BASE + (offset >> SURROGATE_PAYLOAD_BITS)
    low = LOW_SURROGATE_BASE + (offset & SURROGATE_PAYLOAD_MASK)
    return chr(high) + chr(low)


def from_units(units: str) -> str:
    """Return the display string of a unit string.

    A surrogate pair joins into one character; a lone surrogate becomes U+FFFD, one per code unit, which is
    what a browser renders for it.
    """
    if units.isascii():
        return units
    return units.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def replace_astral(display: str) -> str:
    """Return `display` with every non-BMP character (and any lone surrogate) replaced by U+FFFD.

    The document updater would turn each surrogate code unit of an inserted emoji into U+FFFD, so the server
    text would differ from ours. Replacing before the edit is recorded keeps both sides identical: the server
    never sees a surrogate, and one character becomes one U+FFFD.
    """
    return UNSENDABLE_CHARACTER.sub(REPLACEMENT_CHARACTER, display)
