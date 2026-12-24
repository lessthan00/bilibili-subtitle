"""Pure Bilibili URL classification, ID extraction, and SSRF allowlist helpers.

Contracts (total, pure, no IO, no third-party dependencies):
- Pre-condition: input is an arbitrary ``str`` (possibly empty, malformed, or share text).
- Post-condition:
  - ``parse_bilibili_input`` always terminates and returns a ``ParsedBiliUrl`` whose
    ``kind`` is one of ``UrlKind`` members.
  - When ``kind == UrlKind.VIDEO``, either ``bvid`` matches ``^BV[0-9A-Za-z]{10}$`` or
    ``aid`` is a positive integer string within ``[1, 10**19 - 1]``.
  - When ``kind == UrlKind.SEASON``, ``season_id`` is a positive digit string (and ``mid``
    is either ``None`` or a positive digit string).
  - When ``kind == UrlKind.SERIES``, ``series_id`` is a positive digit string (and ``mid``
    is either ``None`` or a positive digit string).
  - When ``kind == UrlKind.SHORT_LINK``, ``normalized_url`` uses ``https://b23.tv/``
    with a validated code segment.
  - Host allowlist predicates reject lookalike hosts such as ``evilbilibili.com`` or
    ``bilibili.com.evil.com``, as well as non-http(s) schemes and URL userinfo.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional
from urllib.parse import parse_qs, urlsplit

MAX_INPUT_LENGTH = 4096
MAX_ID_DIGITS = 19

_BVID_EXACT_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")
_BVID_CI_RE = re.compile(r"^[Bb][Vv]([0-9A-Za-z]{10})$")
_AVID_EXACT_RE = re.compile(r"^[Aa][Vv]([1-9][0-9]{0,18})$")
_DIGITS_RE = re.compile(r"^[1-9][0-9]{0,18}$")
_SHORT_CODE_RE = re.compile(r"^[0-9A-Za-z_-]{1,32}$")
_URL_CANDIDATE_RE = re.compile(r"https?://[^\s<>\"'\]）)】]+", re.IGNORECASE)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

_SPACE_LISTS_RE = re.compile(r"^/([1-9][0-9]{0,18})/lists/([1-9][0-9]{0,18})/?$")
_SPACE_COLLECTION_RE = re.compile(r"^/([1-9][0-9]{0,18})/channel/collectiondetail/?$")
_SPACE_SERIES_RE = re.compile(r"^/([1-9][0-9]{0,18})/channel/seriesdetail/?$")
_SPACE_FAVLIST_RE = re.compile(r"^/([1-9][0-9]{0,18})/favlist/?$")
_SPACE_ROOT_RE = re.compile(r"^/([1-9][0-9]{0,18})(?:/video|/dynamic|/album)?/?$")
_WEB_LIST_RE = re.compile(r"^/list/([1-9][0-9]{0,18})/?$")
_WEB_FAV_LIST_RE = re.compile(r"^/list/ml[0-9]+/?$", re.IGNORECASE)
_VIDEO_BV_RE = re.compile(r"^/video/([Bb][Vv][0-9A-Za-z]{10})/?$")
_VIDEO_AV_RE = re.compile(r"^/video/([Aa][Vv][1-9][0-9]{0,18})/?$")


class UrlKind(str, Enum):
    SEASON = "season"
    SERIES = "series"
    VIDEO = "video"
    SHORT_LINK = "short_link"
    INVALID = "invalid"


@dataclass(frozen=True)
class ParsedBiliUrl:
    kind: UrlKind
    normalized_url: str = ""
    bvid: Optional[str] = None
    aid: Optional[int] = None
    mid: Optional[int] = None
    season_id: Optional[int] = None
    series_id: Optional[int] = None
    page_num: Optional[int] = None
    raw_input: str = ""
    error: str = ""


def _invalid(raw: str, error: str) -> ParsedBiliUrl:
    return ParsedBiliUrl(kind=UrlKind.INVALID, raw_input=raw, error=error)


def _canonical_bvid(token: str) -> Optional[str]:
    match = _BVID_CI_RE.match(token.strip())
    if not match:
        return None
    canonical = "BV" + match.group(1)
    return canonical if _BVID_EXACT_RE.match(canonical) else None


def _parse_positive_int(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    text = value.strip()
    if not _DIGITS_RE.match(text):
        return None
    num = int(text)
    return num if num > 0 else None


def _clean_host(host: Optional[str]) -> str:
    if not host:
        return ""
    cleaned = host.strip().lower().rstrip(".")
    # Reject IPv6 brackets, whitespace, or embedded slashes/backslashes
    if not cleaned or any(ch in cleaned for ch in (" ", "\t", "\r", "\n", "/", "\\", "@", ":")):
        return ""
    return cleaned


def _host_matches_suffix(host: str, base_domain: str) -> bool:
    cleaned = _clean_host(host)
    if not cleaned:
        return False
    return cleaned == base_domain or cleaned.endswith("." + base_domain)


def is_allowed_bili_host(host: Optional[str]) -> bool:
    """Return True iff host is ``bilibili.com``, a subdomain of it, or ``b23.tv``."""
    cleaned = _clean_host(host)
    if not cleaned:
        return False
    return cleaned == "b23.tv" or _host_matches_suffix(cleaned, "bilibili.com")


def is_allowed_subtitle_host(host: Optional[str]) -> bool:
    """Return True iff host is ``hdslb.com`` / ``*.hdslb.com`` or ``bilibili.com`` / ``*.bilibili.com``."""
    cleaned = _clean_host(host)
    if not cleaned:
        return False
    return _host_matches_suffix(cleaned, "hdslb.com") or _host_matches_suffix(
        cleaned, "bilibili.com"
    )


def _has_unsafe_url_parts(url: str) -> bool:
    if not url or len(url) > MAX_INPUT_LENGTH:
        return True
    if _CONTROL_CHAR_RE.search(url) or "\\" in url:
        return True
    return False


def _validate_split_http_url(url: str) -> Optional[tuple[str, str, str, str]]:
    """Return ``(scheme, host, path, query)`` for a safe http(s) URL without userinfo, else None."""
    if _has_unsafe_url_parts(url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return None
    # Restrict to default ports only (prevent hitting arbitrary internal ports)
    try:
        port = parts.port
    except ValueError:
        return None
    if port is not None and port not in (80, 443):
        return None
    host = _clean_host(parts.hostname)
    if not host:
        return None
    return scheme, host, parts.path or "/", parts.query or ""


def is_allowed_bili_page_url(url: str) -> bool:
    """Validate that ``url`` is a safe http(s) URL targeting Bilibili or ``b23.tv``."""
    parsed = _validate_split_http_url(url)
    if parsed is None:
        return False
    _, host, _, _ = parsed
    return is_allowed_bili_host(host)


def is_allowed_short_link_url(url: str) -> bool:
    """Validate that ``url`` is a safe ``b23.tv`` short link URL."""
    parsed = _validate_split_http_url(url)
    if parsed is None:
        return False
    _, host, path, _ = parsed
    if host != "b23.tv":
        return False
    code = path.strip("/")
    return bool(code and _SHORT_CODE_RE.match(code))


def normalize_subtitle_url(raw_url: str) -> Optional[str]:
    """Normalize and validate a Bilibili subtitle download URL (supports ``//...``).

    Returns ``https://...`` URL if it passes host/scheme/SSRF checks, otherwise ``None``.
    """
    text = (raw_url or "").strip()
    if not text:
        return None
    if text.startswith("//"):
        text = "https:" + text
    parsed = _validate_split_http_url(text)
    if parsed is None:
        return None
    scheme, host, path, query = parsed
    if not is_allowed_subtitle_host(host):
        return None
    # Upgrade http to https for subtitle CDN fetches
    normalized_scheme = "https" if scheme == "http" else scheme
    return f"{normalized_scheme}://{host}{path}" + (f"?{query}" if query else "")


def is_allowed_subtitle_url(url: str) -> bool:
    """Return True iff ``url`` is a valid, allowlisted subtitle CDN URL."""
    return normalize_subtitle_url(url) is not None


def _extract_candidate_text(raw: str) -> str:
    """Extract a bare URL from pasted share text when present."""
    stripped = (raw or "").strip()
    if not stripped:
        return ""
    # If the whole string looks like a bare domain without scheme, leave for caller to handle
    match = _URL_CANDIDATE_RE.search(stripped)
    if match:
        candidate = match.group(0).rstrip(".,;!?，。；！？)）]")
        return candidate
    return stripped


def _extract_page_num(query: dict[str, list[str]]) -> Optional[int]:
    vals = query.get("p")
    if not vals:
        return None
    return _parse_positive_int(vals[0])


def parse_bilibili_input(raw: str) -> ParsedBiliUrl:
    """Classify and normalize a Bilibili URL, share text, ``BV`` ID, or ``av`` ID."""
    if not isinstance(raw, str):
        return _invalid("", "请输入有效的 B 站链接或视频编号")

    trimmed = raw.strip()
    if not trimmed:
        return _invalid("", "请输入 B 站合集、系列、视频链接或 BV/av 号")
    if len(trimmed) > MAX_INPUT_LENGTH:
        return _invalid(trimmed[:128], "输入内容过长，请检查链接")
    if _CONTROL_CHAR_RE.search(trimmed.replace("\r", "").replace("\n", "").replace("\t", "")):
        return _invalid(trimmed[:128], "输入包含非法控制字符")

    candidate = _extract_candidate_text(trimmed)

    # 1. Bare BV / av ID
    bvid_bare = _canonical_bvid(candidate)
    if bvid_bare is not None:
        return ParsedBiliUrl(
            kind=UrlKind.VIDEO,
            normalized_url=f"https://www.bilibili.com/video/{bvid_bare}",
            bvid=bvid_bare,
            raw_input=trimmed,
        )

    avid_match = _AVID_EXACT_RE.match(candidate)
    if avid_match:
        aid = int(avid_match.group(1))
        return ParsedBiliUrl(
            kind=UrlKind.VIDEO,
            normalized_url=f"https://www.bilibili.com/video/av{aid}",
            aid=aid,
            raw_input=trimmed,
        )

    # 2. Allow schemeless Bilibili URLs (e.g. www.bilibili.com/video/BV..., b23.tv/abc)
    lower_cand = candidate.lower()
    if not lower_cand.startswith(("http://", "https://")):
        first_token = lower_cand.split("/", 1)[0]
        if is_allowed_bili_host(first_token):
            candidate = "https://" + candidate

    # 3. Validate URL scheme, userinfo, port, and host allowlist
    parsed = _validate_split_http_url(candidate)
    if parsed is None:
        return _invalid(trimmed, "无法识别的链接格式，请粘贴 B 站合集/系列/视频链接或 BV/av 号")

    _, host, path, query_str = parsed
    if not is_allowed_bili_host(host):
        return _invalid(trimmed, "仅支持 bilibili.com 及其子域或 b23.tv 短链")

    query = parse_qs(query_str, keep_blank_values=False)

    # 4. Short link: b23.tv/<code>
    if host == "b23.tv":
        code = path.strip("/")
        if not code or not _SHORT_CODE_RE.match(code):
            return _invalid(trimmed, "b23.tv 短链格式无效")
        return ParsedBiliUrl(
            kind=UrlKind.SHORT_LINK,
            normalized_url=f"https://b23.tv/{code}",
            raw_input=trimmed,
        )

    # 5. Creator space URLs: season / series
    if host == "space.bilibili.com":
        m = _SPACE_LISTS_RE.match(path)
        if m:
            mid = int(m.group(1))
            list_id = int(m.group(2))
            list_type = (query.get("type", ["season"])[0] or "season").strip().lower()
            if list_type == "series":
                return ParsedBiliUrl(
                    kind=UrlKind.SERIES,
                    normalized_url=f"https://space.bilibili.com/{mid}/lists/{list_id}?type=series",
                    mid=mid,
                    series_id=list_id,
                    raw_input=trimmed,
                )
            if list_type in ("season", ""):
                return ParsedBiliUrl(
                    kind=UrlKind.SEASON,
                    normalized_url=f"https://space.bilibili.com/{mid}/lists/{list_id}?type=season",
                    mid=mid,
                    season_id=list_id,
                    raw_input=trimmed,
                )
            return _invalid(trimmed, f"暂不支持的合集类型：type={list_type}")

        m = _SPACE_COLLECTION_RE.match(path)
        if m:
            mid = int(m.group(1))
            sid = _parse_positive_int(query.get("sid", [None])[0])
            if sid is None:
                return _invalid(trimmed, "合集链接缺少有效的 sid 参数")
            return ParsedBiliUrl(
                kind=UrlKind.SEASON,
                normalized_url=f"https://space.bilibili.com/{mid}/lists/{sid}?type=season",
                mid=mid,
                season_id=sid,
                raw_input=trimmed,
            )

        m = _SPACE_SERIES_RE.match(path)
        if m:
            mid = int(m.group(1))
            sid = _parse_positive_int(query.get("sid", [None])[0])
            if sid is None:
                return _invalid(trimmed, "系列链接缺少有效的 sid 参数")
            return ParsedBiliUrl(
                kind=UrlKind.SERIES,
                normalized_url=f"https://space.bilibili.com/{mid}/lists/{sid}?type=series",
                mid=mid,
                series_id=sid,
                raw_input=trimmed,
            )

        if _SPACE_FAVLIST_RE.match(path):
            return _invalid(trimmed, "首版暂不支持收藏夹（favlist）批量提取")

        if _SPACE_ROOT_RE.match(path):
            return _invalid(trimmed, "首版暂不支持 UP 主全部投稿批量提取，请传入具体合集、系列或视频链接")

    # 6. Web playlist URL: www.bilibili.com/list/{mid}?sid={id}
    if _WEB_FAV_LIST_RE.match(path):
        return _invalid(trimmed, "首版暂不支持收藏夹（favlist）批量提取")

    m = _WEB_LIST_RE.match(path)
    if m:
        mid = int(m.group(1))
        sid = _parse_positive_int(query.get("sid", [None])[0])
        if sid is not None:
            list_type = (
                query.get("type", query.get("business", ["season"]))[0] or "season"
            ).strip().lower()
            if list_type == "series":
                return ParsedBiliUrl(
                    kind=UrlKind.SERIES,
                    normalized_url=f"https://space.bilibili.com/{mid}/lists/{sid}?type=series",
                    mid=mid,
                    series_id=sid,
                    raw_input=trimmed,
                )
            return ParsedBiliUrl(
                kind=UrlKind.SEASON,
                normalized_url=f"https://space.bilibili.com/{mid}/lists/{sid}?type=season",
                mid=mid,
                season_id=sid,
                raw_input=trimmed,
            )
        # Fallback if a /list/{mid}?oid=BV... link only carries a video oid
        oid_vals = query.get("bvid") or query.get("oid")
        if oid_vals:
            bvid_oid = _canonical_bvid(oid_vals[0])
            if bvid_oid:
                return ParsedBiliUrl(
                    kind=UrlKind.VIDEO,
                    normalized_url=f"https://www.bilibili.com/video/{bvid_oid}",
                    bvid=bvid_oid,
                    page_num=_extract_page_num(query),
                    raw_input=trimmed,
                )

    # 7. Video pages: /video/BV... or /video/av...
    m = _VIDEO_BV_RE.match(path)
    if m:
        bvid = _canonical_bvid(m.group(1))
        if bvid is None:
            return _invalid(trimmed, "BV 号格式无效")
        page_num = _extract_page_num(query)
        norm = f"https://www.bilibili.com/video/{bvid}" + (f"?p={page_num}" if page_num else "")
        return ParsedBiliUrl(
            kind=UrlKind.VIDEO,
            normalized_url=norm,
            bvid=bvid,
            page_num=page_num,
            raw_input=trimmed,
        )

    m = _VIDEO_AV_RE.match(path)
    if m:
        aid = _parse_positive_int(m.group(1)[2:])
        if aid is None:
            return _invalid(trimmed, "av 号格式无效")
        page_num = _extract_page_num(query)
        norm = f"https://www.bilibili.com/video/av{aid}" + (f"?p={page_num}" if page_num else "")
        return ParsedBiliUrl(
            kind=UrlKind.VIDEO,
            normalized_url=norm,
            aid=aid,
            page_num=page_num,
            raw_input=trimmed,
        )

    if path.startswith("/medialist/"):
        return _invalid(trimmed, "首版暂不支持收藏夹或播放列表 medialist 链接")
    if path.startswith(("/bangumi/", "/cheese/")):
        return _invalid(trimmed, "首版暂不支持番剧或课堂付费内容链接")

    return _invalid(trimmed, "未能从该 B 站链接中识别合集、系列或视频 ID")
