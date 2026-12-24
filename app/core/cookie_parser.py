"""Pure 5-format Bilibili cookie parser, validator, fingerprint, and redaction helpers.

Supports automatic detection across header strings, raw HTTP request headers, cURL
commands, Netscape ``cookies.txt`` (including ``#HttpOnly_``), and JSON / Playwright
``storage_state`` exports, with domain filtering for ``.bilibili.com`` and auth field
checks for ``SESSDATA``, ``bili_jct``, ``buvid3``, and ``DedeUserID``.

Contracts (pure, no IO, no raw secret logging):
- Pre-condition: raw bytes <= ``MAX_COOKIE_FILE_BYTES`` (2 MB) with no NUL bytes.
- Post-condition:
  - Every parsed cookie name satisfies ``^[!#$%&'*+\\-.^_`|~0-9A-Za-z]+$`` (RFC token).
  - Deduplicated cookie list has unique names (later occurrence wins, preserving first-seen order).
  - ``mask_cookie_preview`` never emits any cookie value substring.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

MAX_COOKIE_FILE_BYTES: int = 2 * 1024 * 1024  # 2 MB
COOKIE_PARSE_EMPTY_ERROR: str = "未能从内容中解析出有效 Cookie，请检查格式"

BILIBILI_COOKIE_DOMAINS: Tuple[str, ...] = ("bilibili.com",)

AUTH_COOKIE_KEYS: Tuple[str, ...] = (
    "SESSDATA",
    "bili_jct",
    "buvid3",
    "DedeUserID",
)

SESSION_COOKIE_KEYS: Tuple[str, ...] = ("SESSDATA",)

_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_HTTP_REQUEST_LINE_RE = re.compile(
    r"^(?:GET|POST|PUT|DELETE|HEAD|OPTIONS|PATCH)\s+\S+\s+HTTP/\d(?:\.\d)?\s*$",
    re.IGNORECASE,
)
_HTTP_HEADER_LINE_RE = re.compile(r"^:?[A-Za-z0-9-]+:\s*(.*)$")
_CURL_CMD_RE = re.compile(r"^\s*curl(?:\.exe)?(?:\s+|$)", re.IGNORECASE)
_HTML_PREFIX_RE = re.compile(
    r"^\s*(?:<!doctype\s+html|<html\b|<head\b|<body\b|<\?xml\b)",
    re.IGNORECASE,
)


def _decode_cookie_bytes(raw_bytes: bytes) -> str:
    """Decode uploaded cookie file bytes trying UTF-8-SIG, UTF-8, GB18030, and Latin-1."""
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("latin-1", errors="replace")


def is_bilibili_cookie_domain(domain: str) -> bool:
    """Return True iff domain belongs to ``bilibili.com`` or one of its subdomains."""
    cleaned = (domain or "").strip().lower().lstrip(".")
    if not cleaned:
        return False
    return any(cleaned == base or cleaned.endswith("." + base) for base in BILIBILI_COOKIE_DOMAINS)


def _clean_cookie_value(value: Any) -> str:
    """Strip CR/LF/tabs and outer whitespace from a cookie value."""
    text = str(value if value is not None else "")
    text = re.sub(r"[\r\n\t]+", "", text)
    return text.strip()


def _filter_domain_entries(entries: List[Tuple[str, str, str]]) -> List[Tuple[str, str]]:
    """Keep Bilibili domain cookies if any match; otherwise keep all valid entries."""
    bili_entries = [
        (name, value)
        for name, value, domain in entries
        if domain and is_bilibili_cookie_domain(domain)
    ]
    if bili_entries:
        return bili_entries
    return [(name, value) for name, value, _ in entries]


def parse_cookie_header_pairs(header_text: str) -> Tuple[List[Tuple[str, str]], int]:
    """Parse ``k1=v1; k2=v2`` header text into ``(valid_pairs, invalid_chunk_count)``.

    This pure lexical helper is intentionally minimal and self-contained.
    """
    raw = (header_text or "").strip()
    if not raw:
        return [], 0
    if raw.lower().startswith("cookie:"):
        raw = raw[len("cookie:") :].strip()

    normalized = raw.replace("\r\n", "; ").replace("\n", "; ").replace("\r", "; ")
    pairs: List[Tuple[str, str]] = []
    invalid_chunks = 0

    for part in normalized.split(";"):
        chunk = part.strip()
        if not chunk:
            continue
        if "=" not in chunk:
            invalid_chunks += 1
            continue
        name_raw, val_raw = chunk.split("=", 1)
        name = name_raw.strip()
        if not name or not _COOKIE_NAME_RE.match(name):
            invalid_chunks += 1
            continue
        value = _clean_cookie_value(val_raw)
        if "\x00" in value:
            invalid_chunks += 1
            continue
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        pairs.append((name, value))

    return pairs, invalid_chunks


def _tokenize_curl_command(text: str) -> List[str]:
    """Tokenize a bash/POSIX or Windows cmd cURL command preserving quoted cookie strings."""
    is_cmd_style = bool(re.search(r'\^\r?\n|\^"', text))
    joined = re.sub(r"\\\r?\n", " ", text)
    if is_cmd_style:
        joined = re.sub(r"\^\r?\n", " ", joined)

    tokens: List[str] = []
    buf: List[str] = []
    in_quote: Optional[str] = None
    in_cmd_quote = False
    i = 0
    n = len(joined)

    while i < n:
        ch = joined[i]

        if in_cmd_quote:
            if ch == "^" and i + 1 < n:
                nxt = joined[i + 1]
                if nxt == '"':
                    in_cmd_quote = False
                    i += 2
                    continue
                buf.append(nxt)
                i += 2
                continue
            buf.append(ch)
            i += 1
            continue

        if in_quote == "'":
            if ch == "'":
                in_quote = None
            else:
                buf.append(ch)
            i += 1
            continue

        if in_quote == '"':
            if ch == "\\" and i + 1 < n and joined[i + 1] in ('"', "\\", "$", "`"):
                buf.append(joined[i + 1])
                i += 2
                continue
            if ch == '"':
                in_quote = None
            else:
                buf.append(ch)
            i += 1
            continue

        if ch.isspace():
            if buf:
                tokens.append("".join(buf))
                buf = []
            i += 1
            continue

        if is_cmd_style and ch == "^" and i + 1 < n:
            nxt = joined[i + 1]
            if nxt == '"':
                in_cmd_quote = True
                i += 2
                continue
            buf.append(nxt)
            i += 2
            continue

        if ch == "$" and i + 1 < n and joined[i + 1] == "'":
            in_quote = "'"
            i += 2
            continue

        if ch in ("'", '"'):
            in_quote = ch
            i += 1
            continue

        if ch == "\\" and i + 1 < n:
            buf.append(joined[i + 1])
            i += 2
            continue

        buf.append(ch)
        i += 1

    if buf:
        tokens.append("".join(buf))
    return tokens


def _extract_cookies_from_curl(text: str) -> List[Tuple[str, str]]:
    """Extract Cookie header(s) or ``-b``/``--cookie`` flag(s) from a cURL command."""
    tokens = _tokenize_curl_command(text)
    cookie_chunks: List[str] = []

    idx = 0
    total = len(tokens)
    while idx < total:
        tok = tokens[idx]
        low = tok.lower()

        if tok in ("-H", "--header") and idx + 1 < total:
            hdr = tokens[idx + 1].strip()
            if hdr.lower().startswith("cookie:"):
                cookie_chunks.append(hdr[len("cookie:") :].strip())
            idx += 2
            continue

        if low.startswith("--header="):
            hdr = tok[len("--header=") :].strip()
            if hdr.lower().startswith("cookie:"):
                cookie_chunks.append(hdr[len("cookie:") :].strip())
            idx += 1
            continue

        if tok in ("-b", "--cookie") and idx + 1 < total:
            val = tokens[idx + 1].strip()
            if "=" in val:
                cookie_chunks.append(val)
            idx += 2
            continue

        if low.startswith("--cookie="):
            val = tok[len("--cookie=") :].strip()
            if "=" in val:
                cookie_chunks.append(val)
            idx += 1
            continue

        idx += 1

    pairs: List[Tuple[str, str]] = []
    for chunk in cookie_chunks:
        chunk_pairs, _ = parse_cookie_header_pairs(chunk)
        pairs.extend(chunk_pairs)
    return pairs


def _try_parse_netscape_cookies(text: str) -> Optional[List[Tuple[str, str]]]:
    """Detect and parse Netscape cookies.txt (7 tab-separated columns, supports ``#HttpOnly_``)."""
    entries: List[Tuple[str, str, str]] = []
    saw_netscape_header = False

    for raw_line in text.splitlines():
        line = raw_line.strip("\r\n")
        stripped = line.strip()
        if not stripped:
            continue

        if stripped.startswith("#"):
            low = stripped.lower()
            if "netscape http cookie file" in low or "http cookie file" in low:
                saw_netscape_header = True
            if low.startswith("#httponly_"):
                line = stripped[len("#httponly_") :]
            else:
                continue

        if "\t" not in line:
            continue
        parts = line.split("\t", 6)
        if len(parts) != 7:
            continue

        domain = parts[0].strip()
        flag = parts[1].strip().upper()
        secure = parts[3].strip().upper()
        name = parts[5].strip()
        value = _clean_cookie_value(parts[6])

        if flag not in ("TRUE", "FALSE") or secure not in ("TRUE", "FALSE"):
            continue
        if not domain or any(ch.isspace() for ch in domain):
            continue
        if not name or not _COOKIE_NAME_RE.match(name):
            continue

        entries.append((name, value, domain))

    if entries:
        return _filter_domain_entries(entries)
    if saw_netscape_header:
        return []
    return None


def _try_parse_http_headers(text: str) -> Optional[List[Tuple[str, str]]]:
    """Detect multi-line raw HTTP request headers and extract Cookie header values."""
    lines = [ln.rstrip("\r") for ln in text.splitlines()]
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    if len(non_empty) < 2:
        return None

    has_request_line = bool(_HTTP_REQUEST_LINE_RE.match(non_empty[0]))
    header_like_count = 0
    non_cookie_headers = 0
    cookie_values: List[str] = []

    idx = 0
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped:
            idx += 1
            continue
        if _HTTP_REQUEST_LINE_RE.match(stripped):
            idx += 1
            continue

        match = _HTTP_HEADER_LINE_RE.match(stripped)
        if match:
            colon_pos = stripped.find(":", 1 if stripped.startswith(":") else 0)
            hdr_name = stripped[:colon_pos].strip().lower()
            hdr_val = stripped[colon_pos + 1 :].strip()
            header_like_count += 1
            if hdr_name == "cookie":
                if hdr_val:
                    cookie_values.append(hdr_val)
                elif idx + 1 < len(lines):
                    nxt = lines[idx + 1].strip()
                    if nxt and "=" in nxt and not _HTTP_HEADER_LINE_RE.match(nxt):
                        cookie_values.append(nxt)
                        idx += 2
                        continue
            else:
                non_cookie_headers += 1
        idx += 1

    is_http_headers = has_request_line or (
        header_like_count >= 2 and (non_cookie_headers >= 1 or len(cookie_values) >= 2)
    )
    if not is_http_headers:
        return None

    pairs: List[Tuple[str, str]] = []
    for val in cookie_values:
        chunk_pairs, _ = parse_cookie_header_pairs(val)
        pairs.extend(chunk_pairs)
    return pairs


def _parse_json_cookie_text(text: str) -> Tuple[str, List[Tuple[str, str]]]:
    """Parse JSON cookie array or Playwright ``storage_state`` object."""
    try:
        loaded = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise ValueError(COOKIE_PARSE_EMPTY_ERROR) from exc

    is_storage_state = False
    raw_items: Any = None
    if isinstance(loaded, dict) and isinstance(loaded.get("cookies"), list):
        is_storage_state = True
        raw_items = loaded.get("cookies")
    elif isinstance(loaded, list):
        raw_items = loaded
    else:
        raise ValueError(COOKIE_PARSE_EMPTY_ERROR)

    entries: List[Tuple[str, str, str]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or not _COOKIE_NAME_RE.match(name):
            continue
        value = _clean_cookie_value(item.get("value"))
        if "\x00" in value:
            continue
        domain = str(item.get("domain") or "").strip()
        entries.append((name, value, domain))

    if not entries:
        raise ValueError(COOKIE_PARSE_EMPTY_ERROR)

    detected_format = "storage_state" if is_storage_state else "json"
    return detected_format, _filter_domain_entries(entries)


def parse_cookie_file_bytes(raw_bytes: bytes, filename: str = "") -> Dict[str, Any]:
    """Parse uploaded/pasted cookie bytes across 5 supported formats.

    Formats:
    1. JSON cookie array / Playwright ``storage_state``
    2. cURL command (``-H 'cookie: ...'`` / ``-b '...'``)
    3. Netscape ``cookies.txt`` (7 tab-separated columns, supporting ``#HttpOnly_``)
    4. Multi-line raw HTTP request headers
    5. Single-line or wrapped Cookie header string

    Raises ``ValueError`` if size exceeds 2 MB, NUL bytes appear, or no valid cookies exist.
    Never includes raw secret values in warning messages.
    """
    _ = filename
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise ValueError(COOKIE_PARSE_EMPTY_ERROR)

    if len(raw_bytes) > MAX_COOKIE_FILE_BYTES:
        raise ValueError("Cookie 文件过大（超过 2 MB 上限），请确认上传的是有效的 Cookie 导出文件")

    if not raw_bytes or not raw_bytes.strip():
        raise ValueError(COOKIE_PARSE_EMPTY_ERROR)

    if b"\x00" in raw_bytes:
        raise ValueError(COOKIE_PARSE_EMPTY_ERROR)

    text = _decode_cookie_bytes(bytes(raw_bytes)).strip()
    if not text:
        raise ValueError(COOKIE_PARSE_EMPTY_ERROR)

    detected_format: str
    raw_pairs: List[Tuple[str, str]] = []

    if text.startswith("[") or text.startswith("{"):
        detected_format, raw_pairs = _parse_json_cookie_text(text)
    elif _CURL_CMD_RE.match(text):
        detected_format = "curl"
        raw_pairs = _extract_cookies_from_curl(text)
    else:
        netscape_pairs = _try_parse_netscape_cookies(text)
        if netscape_pairs is not None:
            detected_format = "netscape"
            raw_pairs = netscape_pairs
        else:
            http_header_pairs = _try_parse_http_headers(text)
            if http_header_pairs is not None:
                detected_format = "http_headers"
                raw_pairs = http_header_pairs
            else:
                if _HTML_PREFIX_RE.match(text):
                    raise ValueError(COOKIE_PARSE_EMPTY_ERROR)
                header_pairs, invalid_chunks = parse_cookie_header_pairs(text)
                if not header_pairs or invalid_chunks > len(header_pairs):
                    raise ValueError(COOKIE_PARSE_EMPTY_ERROR)
                detected_format = "header_string"
                raw_pairs = header_pairs

    deduped: Dict[str, str] = {}
    for name, value in raw_pairs:
        clean_name = name.strip()
        if not clean_name or not _COOKIE_NAME_RE.match(clean_name):
            continue
        deduped[clean_name] = _clean_cookie_value(value)

    if not deduped:
        raise ValueError(COOKIE_PARSE_EMPTY_ERROR)

    key_names = list(deduped.keys())
    cookie_string = "; ".join(f"{k}={v}" for k, v in deduped.items())

    auth_status = {k: bool(deduped.get(k)) for k in AUTH_COOKIE_KEYS}
    present_auth_keys = [k for k in AUTH_COOKIE_KEYS if auth_status[k]]
    missing_auth_keys = [k for k in AUTH_COOKIE_KEYS if not auth_status[k]]
    has_sessdata = bool(auth_status.get("SESSDATA"))

    warnings: List[str] = []
    if not has_sessdata:
        warnings.append(
            "未检测到 SESSDATA 字段；未登录状态下 B 站通常会隐藏大部分视频字幕（含 AI 字幕）"
        )
    if not auth_status.get("bili_jct"):
        warnings.append("未检测到 bili_jct 字段，建议导出完整的 bilibili.com Cookie")
    if not auth_status.get("buvid3"):
        warnings.append("未检测到 buvid3 字段，部分接口可能更容易触发风控")

    return {
        "cookie_string": cookie_string,
        "detected_format": detected_format,
        "cookie_count": len(deduped),
        "key_names": key_names,
        "has_sessdata": has_sessdata,
        "auth_status": auth_status,
        "present_auth_keys": present_auth_keys,
        "missing_auth_keys": missing_auth_keys,
        "warnings": warnings,
    }


def parse_cookie_text(raw_text: str) -> Dict[str, Any]:
    """Convenience wrapper around ``parse_cookie_file_bytes`` for pasted text."""
    if not isinstance(raw_text, str):
        raise ValueError(COOKIE_PARSE_EMPTY_ERROR)
    return parse_cookie_file_bytes(raw_text.encode("utf-8"))


def compute_cookie_fingerprint(cookie: Optional[str]) -> str:
    """Compute a non-reversible 16-char SHA-256 fingerprint for a cookie string."""
    if not cookie:
        return ""
    cleaned = str(cookie).strip()
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]


def inspect_cookie_metadata(cookie: Optional[str]) -> Dict[str, Any]:
    """Inspect cookie keys and auth completeness without returning any raw values."""
    if not cookie or not str(cookie).strip():
        return {
            "cookie_count": 0,
            "key_names": [],
            "has_sessdata": False,
            "auth_status": {k: False for k in AUTH_COOKIE_KEYS},
            "present_auth_keys": [],
            "missing_auth_keys": list(AUTH_COOKIE_KEYS),
            "fingerprint": "",
            "preview": "",
        }
    text = str(cookie).strip()
    pairs, _ = parse_cookie_header_pairs(text)
    deduped: Dict[str, str] = {}
    for k, v in pairs:
        deduped[k] = v
    key_names = list(deduped.keys())
    auth_status = {k: bool(deduped.get(k)) for k in AUTH_COOKIE_KEYS}
    return {
        "cookie_count": len(deduped),
        "key_names": key_names,
        "has_sessdata": bool(auth_status.get("SESSDATA")),
        "auth_status": auth_status,
        "present_auth_keys": [k for k in AUTH_COOKIE_KEYS if auth_status[k]],
        "missing_auth_keys": [k for k in AUTH_COOKIE_KEYS if not auth_status[k]],
        "fingerprint": compute_cookie_fingerprint(text),
        "preview": mask_cookie_preview(text),
    }


def mask_cookie_preview(cookie: Optional[str]) -> str:
    """Return a safe preview of cookie field names and length without revealing any value."""
    if not cookie:
        return ""
    text = str(cookie).strip()
    if not text:
        return ""
    pairs, _ = parse_cookie_header_pairs(text)
    names: List[str] = []
    for k, _ in pairs:
        if k not in names:
            names.append(k)
    if names:
        sample = ", ".join(names[:5])
        extra = f" 等 {len(names)} 项" if len(names) > 5 else f" ({len(names)} 项)"
        return f"已配置: {sample}{extra} (长度 {len(text)})"
    return f"已配置 (长度 {len(text)})"


def mask_nickname(uname: Optional[str]) -> str:
    """Mask a Bilibili display nickname for safe verification responses."""
    text = (uname or "").strip()
    if not text:
        return ""
    if len(text) == 1:
        return "*"
    if len(text) == 2:
        return text[0] + "*"
    if len(text) <= 4:
        return text[0] + ("*" * (len(text) - 2)) + text[-1]
    return text[:2] + "***" + text[-1]


def redact_secrets(text: str, secret_values: Sequence[str] = ()) -> str:
    """Replace any provided secret substrings (len >= 6) or obvious cookie values with ``***``."""
    out = str(text or "")
    for secret in secret_values:
        if secret and len(secret) >= 6 and secret in out:
            out = out.replace(secret, "[REDACTED]")
    out = re.sub(
        r"(?i)(SESSDATA|bili_jct|DedeUserID__ckMd5|sid)\s*=\s*[^;\s&\"']+",
        r"\1=[REDACTED]",
        out,
    )
    return out
