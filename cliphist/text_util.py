"""Shared text-processing utilities for clipboard content."""
from __future__ import annotations

import html as _html
import re

SHORT_TEXT_LIMIT = 200
_RE_LINE_BREAK = re.compile(r"[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]")


def trim_plain_text(text: str) -> str:
    """Strip short or single-line text for reuse, preserving blank and tabular data."""
    if not text or not (text[0].isspace() or text[-1].isspace()):
        return text
    # Check before strip(): a tab at either edge can mean an empty cell.
    if "\t" in text or "|" in text:
        return text
    trimmed = text.strip()
    if not trimmed:
        return text
    if _RE_LINE_BREAK.search(trimmed):
        if len(trimmed) > SHORT_TEXT_LIMIT:
            return text
        rows = [row for row in trimmed.splitlines() if row.strip()]
        if any(all(sep in row for row in rows) for sep in (",", ";")):
            return text
    elif "," in trimmed or ";" in trimmed:
        # Treat compact pairs like "商品,数量" as columns, but allow "Hello, world".
        if re.search(r"\S[,;]\S", trimmed) or any(trimmed.count(sep) >= 2 for sep in (",", ";")):
            return text
    return trimmed


_RE_HTML_SCRIPT_STYLE = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)
_RE_HTML_TAG = re.compile(r"<[^>]+>")
_RE_RTF_CTRL = re.compile(r"\\[a-zA-Z]+\d* ?|[{}]")
_RE_WS = re.compile(r"\s+")
_RE_RTF_SPACES = re.compile(r"[ \t\f\v]+")
_RE_RTF_NL_SPACES = re.compile(r" *\n *")
_RE_RTF_MULTI_NL = re.compile(r"\n{3,}")
_RE_RTF_TOKEN = re.compile(
    r"([^{}\\\r\n]+)|(\r|\n)|(\{)|(\})|\\(\*)|\\([a-zA-Z]+)([+-]?\d+)? ?|\\'([0-9a-fA-F]{2})|\\(\r\n|\r|\n)|(?:\\(.))"
)
_RTF_DESTINATIONS = {
    "annotation",
    "author",
    "colortbl",
    "comment",
    "creatim",
    "datastore",
    "filetbl",
    "fonttbl",
    "footer",
    "footerf",
    "footerl",
    "footerr",
    "generator",
    "header",
    "headerf",
    "headerl",
    "headerr",
    "info",
    "listoverridetable",
    "listtable",
    "nonshppict",
    "objdata",
    "object",
    "pict",
    "printim",
    "revtim",
    "rsidtbl",
    "shppict",
    "stylesheet",
    "themedata",
    "xmlnstbl",
}
_RTF_DESTINATIONS = {w.lower() for w in _RTF_DESTINATIONS}


def extract_html_fragment(raw: bytes) -> str:
    """Extract the HTML fragment from a CF_HTML (Windows 'HTML Format') blob.

    Returns the decoded fragment string, or ``""`` on failure.
    """
    try:
        header = raw[:4096].decode("ascii", errors="ignore")
        start_key = "StartFragment:"
        end_key = "EndFragment:"
        start_i = header.find(start_key)
        end_i = header.find(end_key)
        if start_i != -1 and end_i != -1:
            start_line = header[start_i : header.find("\n", start_i)].strip()
            end_line = header[end_i : header.find("\n", end_i)].strip()
            start = int(start_line.split(":", 1)[1].strip())
            end = int(end_line.split(":", 1)[1].strip())
            if 0 <= start < end <= len(raw):
                return raw[start:end].decode("utf-8", errors="ignore")
    except Exception:
        pass
    return ""


def _html_chunk_to_plain(s: str) -> str:
    s = _RE_HTML_SCRIPT_STYLE.sub(" ", s)
    s = _RE_HTML_TAG.sub(" ", s)
    # Handle truncated HTML like "<ul style=..." where no closing ">" exists.
    lt = s.rfind("<")
    gt = s.rfind(">")
    if lt > gt:
        s = s[:lt]
    s = _html.unescape(s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    return _RE_WS.sub(" ", s).strip()


def html_to_plain_text(s: str, max_len: int = 400) -> str:
    """Convert an HTML string to plain text, stripping tags & scripts."""
    if not s:
        return ""
    if max_len > 0 and len(s) > max(16384, max_len * 16):
        # Progressive prefix conversion avoids regex-scanning multi-MB HTML
        # when only a short preview is needed.
        limit = max(8192, max_len * 12)
        while limit < len(s):
            cut = s.find(">", limit)
            sample = s[: cut + 1] if cut != -1 and cut - limit < 4096 else s[:limit]
            # Avoid truncating inside an unclosed <script> or <style> block.
            lower = sample.lower()
            if lower.rfind("<script") <= lower.rfind("</script") and lower.rfind("<style") <= lower.rfind("</style"):
                plain = _html_chunk_to_plain(sample)
                if len(plain) >= max_len:
                    return plain[:max_len]
            limit *= 4
    return _html_chunk_to_plain(s)[:max_len]


def html_fragment_preview(raw: bytes, max_len: int = 400, *, empty: str = "(HTML)") -> str:
    """Return a plain-text preview extracted from a CF_HTML blob."""
    fragment = extract_html_fragment(raw)
    if fragment:
        return html_to_plain_text(fragment, max_len=max_len)
    try:
        s = raw.decode("utf-8", errors="ignore")
    except Exception:
        return empty
    plain = html_to_plain_text(s, max_len=max_len)
    return plain or empty


_RE_RTF_SPECIAL = re.compile(r"[{}\\]")


def _skip_rtf_group_body(s: str, i: int, n: int) -> int:
    """Fast-forward inside a skipped RTF destination until a '{' or '}' token.

    This avoids Python-level per-character iteration over megabytes of hex
    image data inside ``{\\pict ...}`` or ``{\\objdata ...}``.
    """
    depth = 0
    while i < n:
        match = _RE_RTF_SPECIAL.search(s, i)
        if match is None:
            return n
        pos = match.start()
        ch = s[pos]
        if ch == "\\":
            # Escaped brace or backslash does not affect group nesting.
            i = pos + 2
            continue
        if ch == "{":
            depth += 1
            i = pos + 1
            continue
        # ch == "}"
        if depth == 0:
            return pos
        depth -= 1
        i = pos + 1
    return n


def rtf_to_plain_text(raw: bytes, max_len: int = 400, *, empty: str = "(RTF)") -> str:
    """Convert raw RTF bytes to plain text, skipping formatting destinations."""
    try:
        s = raw.decode("latin-1", errors="ignore")
    except Exception:
        return empty
    out: list[str] = []
    append = out.append
    visible_chars = 0
    stack: list[tuple[bool, int]] = []
    skip_group = False
    uc_skip = 1
    pending_ignorable = False
    skip_after_unicode = 0
    destinations = _RTF_DESTINATIONS
    token_match = _RE_RTF_TOKEN.match

    i = 0
    n = len(s)
    while i < n:
        # Visible characters survive whitespace cleanup, so this is a safe early exit.
        if max_len > 0 and visible_chars >= max_len:
            break
        if skip_group:
            i = _skip_rtf_group_body(s, i, n)
            if i >= n:
                break
            if stack:
                skip_group, uc_skip = stack.pop()
            else:
                skip_group = False
            pending_ignorable = False
            i += 1
            continue

        if skip_after_unicode > 0:
            ch = s[i]
            if ch in "\r\n":
                i += 1
                continue
            if ch == "\\" and i + 1 < n:
                nxt = s[i + 1]
                if nxt == "'" and i + 3 < n:
                    i += 4
                    skip_after_unicode -= 1
                    continue
                if nxt in "{}\\":
                    i += 2
                    skip_after_unicode -= 1
                    continue
            i += 1
            skip_after_unicode -= 1
            continue

        m = token_match(s, i)
        if m is None:
            i += 1
            continue
        i = m.end()
        kind = m.lastindex
        if kind == 1:  # plain text run
            plain = m.group(1)
            pending_ignorable = False
            if not out:
                stripped = plain.lstrip()
                if not stripped:
                    continue
                plain = stripped
            append(plain)
            visible_chars += len(plain) - plain.count(" ") - plain.count("\t")
        elif kind == 2:  # \r or \n
            continue
        elif kind == 3:  # {
            stack.append((skip_group, uc_skip))
            pending_ignorable = False
        elif kind == 4:  # }
            if stack:
                skip_group, uc_skip = stack.pop()
            pending_ignorable = False
        elif kind == 5:  # \*
            pending_ignorable = True
        elif kind == 6 or kind == 7:  # control word (+ optional numeric param)
            w = m.group(6).lower()
            if pending_ignorable or w in destinations:
                skip_group = True
                pending_ignorable = False
                continue
            pending_ignorable = False
            if w in ("par", "line"):
                if out:
                    append("\n")
            elif w == "tab":
                if out:
                    append("\t")
            elif w == "uc":
                num_s = m.group(7)
                if num_s is not None:
                    uc_skip = max(0, int(num_s))
            elif w == "u":
                num_s = m.group(7)
                if num_s is not None:
                    num = int(num_s)
                    code = num if num >= 0 else num + 65536
                    try:
                        c = chr(code)
                        if not c.isspace():
                            append(c)
                            visible_chars += 1
                        elif out:
                            append(c)
                    except Exception:
                        pass
                    skip_after_unicode = max(0, uc_skip)
        elif kind == 8:  # \'xx hex escape
            pending_ignorable = False
            c = bytes((int(m.group(8), 16),)).decode("cp1252", errors="ignore")
            if c:
                if not c.isspace():
                    append(c)
                    visible_chars += 1
                elif out:
                    append(c)
        elif kind == 9:  # escaped newline (\\\r\n, \\\r, \\\n) -> RTF paragraph break
            pending_ignorable = False
            if out:
                append("\n")
        elif kind == 10:  # escaped single char
            esc = m.group(10)
            pending_ignorable = False
            if esc == "~":
                if out:
                    append(" ")
            elif esc in ("-", "_"):
                append("-")
                visible_chars += 1
            elif esc in ("{", "}", "\\"):
                append(esc)
                visible_chars += 1
            else:
                if not esc.isspace():
                    append(esc)
                    visible_chars += 1
                elif out:
                    append(esc)

    text = "".join(out).replace("\r\n", "\n").replace("\r", "\n")
    text = _RE_RTF_SPACES.sub(" ", text)
    text = _RE_RTF_NL_SPACES.sub("\n", text)
    text = _RE_RTF_MULTI_NL.sub("\n\n", text)
    text = text.strip()
    if not text:
        return empty
    return text[:max_len]
