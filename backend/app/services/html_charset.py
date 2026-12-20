"""Decode HTML bytes to text the way BeautifulSoup would, in linear time.

`BeautifulSoup(raw_bytes, "html.parser")` picks an encoding in this order: a byte-order mark,
then a charset declared in the document (an XML declaration, else a <meta> tag), then UTF-8,
then windows-1252, each tried strictly and then with replacement characters. That is what lets
a page that declares its charset only in a <meta> tag decode correctly, and callers that used
to hand bytes to BeautifulSoup rely on it.

BeautifulSoup finds the declared charset with two regular expressions. The <meta> one,
`<\\s*meta[^>]+charset\\s*=\\s*["']?([^>]*?)[ /;'">]`, backtracks in cubic time on input such
as `<metacharset=` repeated, over a window of 5% of the document: about 6 s of CPU for a 200 KB
page, with the GIL held throughout. So `decode_html_bytes` follows the same steps but finds the
declared charset with a scanner that returns what those expressions return, in one pass, and
the caller parses the resulting str. Character-set detection libraries (chardet and friends)
are not installed, so BeautifulSoup's optional step for them does not apply.
"""

from __future__ import annotations

import codecs
import re

from bs4.dammit import EncodingDetector

_WS = b" \t\n\r\f\v"  # what \s matches in a bytes pattern
_QUOTE = re.compile(rb"['\"]")
_META_VALUE_END = re.compile(rb"[ /;'\">]")
_XML_WINDOW = 1024
_SLOW_CODECS = frozenset({"punycode", "idna"})  # quadratic decoders; never tried
# BeautifulSoup's aliases for <meta> charset values Python does not know under that name.
_CHARSET_ALIASES = {"macintosh": "mac-roman", "x-sjis": "shift-jis"}


def _skip_ws(data: bytes, i: int, end: int) -> int:
    while i < end and data[i] in _WS:
        i += 1
    return i


def _xml_declared(head: bytes) -> bytes | None:
    """What `^\\s*<\\?.*encoding=['"](.*?)['"].*\\?>` (re.I) captures in head, or None.

    The pattern is anchored at the start and `.` stops at a newline, so only the first line
    after `<?` matters. Greedy `.*` tries the rightmost `encoding=` first; the lazy value ends
    at the first quote that still has a `?>` somewhere after it.
    """
    i = _skip_ws(head, 0, len(head))
    if head[i : i + 2] != b"<?":
        return None
    line_end = head.find(b"\n", i + 2)
    line = head[i + 2 : line_end if line_end != -1 else len(head)].lower()
    close = line.rfind(b"?>")
    if close == -1:
        return None
    # Positions >= no_quote_from are known to hold no quote before `close`.
    no_quote_from = close
    end = len(line)
    while True:
        k = line.rfind(b"encoding=", 0, end)
        if k == -1:
            return None
        end = k + len(b"encoding=") - 1  # next search: occurrences starting before k
        opening = k + len(b"encoding=")
        if opening >= len(line) or line[opening] not in b"'\"":
            continue
        start = opening + 1
        if start < no_quote_from:
            m = _QUOTE.search(line, start, no_quote_from)
            if m:
                return line[start : m.start()]
            no_quote_from = start


def _meta_declared(window: bytes) -> bytes | None:
    """What `<\\s*meta[^>]+charset\\s*=\\s*["']?([^>]*?)[ /;'">]` (re.I) captures, or None.

    For each `<meta` start, greedy `[^>]+` tries the rightmost `charset` inside the tag first.
    The value then runs to the first of ` /;'">`. A tag with no `>` inside the window can fail
    that, and the pattern backtracks: it may still match an empty value, which ends the search,
    or move on to the previous `charset`. Every later `<meta` start inside the same tag sees a
    subset of the same candidates, so once a tag fails the scan resumes after it.
    """
    low = window.lower()
    n = len(low)
    i = 0
    while True:
        lt = low.find(b"<", i)
        if lt == -1:
            return None
        j = _skip_ws(low, lt + 1, n)
        if low[j : j + 4] != b"meta":
            i = lt + 1
            continue
        body_start = j + 4  # [^>]+ needs at least one byte here
        gt = low.find(b">", body_start)
        tag_end = gt if gt != -1 else n
        value = _meta_tag_charset(low, body_start, tag_end, closed=gt != -1)
        if value is not None:
            return value
        i = tag_end if gt != -1 else n


def _meta_tag_charset(low: bytes, body_start: int, tag_end: int, closed: bool) -> bytes | None:
    no_end_from = tag_end  # positions >= this hold no value terminator before tag_end
    search_end = tag_end
    while True:
        c = low.rfind(b"charset", body_start + 1, search_end)
        if c == -1:
            return None
        search_end = c + len(b"charset") - 1
        p = _skip_ws(low, c + len(b"charset"), tag_end)
        if p >= tag_end or low[p] != ord("="):
            continue
        ws_start = p + 1
        ws_end = _skip_ws(low, ws_start, tag_end)
        quoted = ws_end < tag_end and low[ws_end] in b"'\""
        start = ws_end + 1 if quoted else ws_end
        if closed:
            # The `>` closing the tag always ends the value.
            m = _META_VALUE_END.search(low, start, tag_end)
            return low[start : m.start() if m else tag_end]
        if start < no_end_from:
            m = _META_VALUE_END.search(low, start, no_end_from)
            if m:
                return low[start : m.start()]
            no_end_from = start
        # No terminator before the window ends. Backtracking gives an empty value if it can
        # stop on the opening quote or on a space before the value; otherwise try further left.
        if quoted or b" " in low[ws_start:ws_end]:
            return b""


def find_declared_encoding(data: bytes) -> str | None:
    """Same result as `EncodingDetector.find_declared_encoding(data, is_html=True)`."""
    declared = _xml_declared(data[:_XML_WINDOW])
    if declared is None:
        declared = _meta_declared(data[: max(2048, int(len(data) * 0.05))])
    if not declared:
        return None
    return declared.decode("ascii", "replace").lower()


def _find_codec(charset: str) -> str | None:
    """BeautifulSoup's `UnicodeDammit.find_codec`."""

    def known(name: str) -> str | None:
        if not name:
            return None
        try:
            codecs.lookup(name)
        except (LookupError, ValueError):
            return None
        return name

    value = (
        known(_CHARSET_ALIASES.get(charset, charset))
        or known(charset.replace("-", ""))
        or known(charset.replace("-", "_"))
        or charset.lower()
    )
    return value.lower() if value else None


def _is_slow(codec: str) -> bool:
    try:
        return codecs.lookup(codec).name in _SLOW_CODECS
    except (LookupError, ValueError):
        return False


def decode_html_bytes(data: bytes) -> str:
    """Decode a page the way `BeautifulSoup(data, "html.parser")` would, without its regexes."""
    data, bom_encoding = EncodingDetector.strip_byte_order_mark(data)
    candidates: list[str] = []
    for name in (bom_encoding, find_declared_encoding(data), "utf-8", "windows-1252"):
        if name and name.lower() not in candidates:
            candidates.append(name.lower())
    tried: set[tuple[str, str]] = set()
    for errors in ("strict", "replace"):
        for name in candidates:
            if errors == "replace" and name == "ascii":
                continue
            codec = _find_codec(name)
            if codec is None or (codec, errors) in tried or _is_slow(codec):
                continue
            tried.add((codec, errors))
            try:
                return str(data, codec, errors)
            except Exception:
                continue
    return data.decode("utf-8", "replace")
