"""Pure subtitle track selection, normalization, rendering, and filename sanitization.

Contracts (pure, no IO, no third-party dependencies):
- ``format_timestamp_ms(ms, sep)``: for any ``ms >= 0``, returns ``HH:MM:SS{sep}mmm`` with
  zero-padded 2+ digit hours, 2-digit minutes in ``00..59``, 2-digit seconds in ``00..59``,
  and 3-digit milliseconds in ``000..999``.
- ``normalize_cues(raw_body)``: every output cue has finite ``from >= 0``, ``to >= from``,
  non-empty ``content`` without NUL or CR characters, ordered by ``(from, to)``.
- ``render_srt(cues)``: indices start at 1 and increment strictly by 1.
- ``sanitize_filename(name)``: output contains no ``/``, ``\\``, ``..``, or ASCII control chars,
  and its length is in ``[1, max_len]`` (assuming ``max_len >= 1``).
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_WHITESPACE_RE = re.compile(r"\s+")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_ZH_SIMPLIFIED_LANS = frozenset({"zh-cn", "zh-hans", "zh", "zh-sg"})
_ZH_TRADITIONAL_LANS = frozenset({"zh-tw", "zh-hk", "zh-hant", "zh-mo"})
_EN_LANS = frozenset({"en", "en-us", "en-gb", "en-ca", "en-au"})


def seconds_to_ms(sec: Any) -> int:
    """Convert a seconds value to a non-negative integer millisecond timestamp."""
    try:
        val = float(sec)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(val) or val <= 0.0:
        return 0
    return int(round(val * 1000.0))


def format_timestamp_ms(ms: int, sep: str = ",") -> str:
    """Format non-negative integer milliseconds as ``HH:MM:SS{sep}mmm``."""
    safe_ms = max(0, int(ms))
    total_sec, rem_ms = divmod(safe_ms, 1000)
    total_min, rem_sec = divmod(total_sec, 60)
    hours, rem_min = divmod(total_min, 60)
    return f"{hours:02d}:{rem_min:02d}:{rem_sec:02d}{sep}{rem_ms:03d}"


def _clean_cue_content(content: Any) -> str:
    text = str(content if content is not None else "")
    text = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln).strip()


def normalize_cues(raw_body: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Normalize Bilibili subtitle cue items into sorted ``[{from, to, content}]`` dicts."""
    normalized: List[Tuple[int, int, int, str]] = []
    for idx, item in enumerate(raw_body or ()):
        if not isinstance(item, Mapping):
            continue
        content = _clean_cue_content(item.get("content", item.get("text", "")))
        if not content:
            continue
        from_ms = seconds_to_ms(item.get("from", item.get("start", 0.0)))
        raw_to = item.get("to", item.get("end", from_ms / 1000.0))
        to_ms = seconds_to_ms(raw_to)
        if to_ms < from_ms:
            to_ms = from_ms
        normalized.append((from_ms, to_ms, idx, content))

    normalized.sort(key=lambda row: (row[0], row[1], row[2]))
    return [
        {
            "from": round(from_ms / 1000.0, 3),
            "to": round(to_ms / 1000.0, 3),
            "content": content,
        }
        for from_ms, to_ms, _, content in normalized
    ]


def cues_to_plain_text(cues: Sequence[Mapping[str, Any]]) -> str:
    """Join cue contents into newline-separated plain text."""
    lines: List[str] = []
    for cue in cues or ():
        if not isinstance(cue, Mapping):
            continue
        text = _clean_cue_content(cue.get("content", ""))
        if text:
            lines.append(text.replace("\n", " "))
    return "\n".join(lines)


def is_ai_track(track: Mapping[str, Any]) -> bool:
    """Determine whether a Bilibili subtitle track is AI-generated."""
    if track.get("is_ai") is True:
        return True
    if track.get("is_ai") is False and "ai_type" not in track and "ai_status" not in track:
        return False
    try:
        ai_type = int(track.get("ai_type") or 0)
    except (TypeError, ValueError):
        ai_type = 0
    if ai_type > 0:
        return True
    try:
        track_type = int(track.get("type") or 0)
    except (TypeError, ValueError):
        track_type = 0
    if track_type == 1:
        return True
    lan = str(track.get("lan") or "").strip().lower()
    if lan.startswith("ai-"):
        return True
    lan_doc = str(track.get("lan_doc") or "").strip().lower()
    if any(marker in lan_doc for marker in ("自动生成", "自动翻译", "(ai)", "（ai）", "ai生成")):
        return True
    return False


def track_priority_key(track: Mapping[str, Any]) -> Tuple[int, int, str]:
    """Compute sort key matching priority: Human ZH > AI ZH > EN > Other."""
    raw_lan = str(track.get("lan") or "").strip().lower()
    lan_doc = str(track.get("lan_doc") or "").strip().lower()
    ai = is_ai_track(track)
    base_lan = raw_lan[3:] if raw_lan.startswith("ai-") else raw_lan

    is_zh_hans = base_lan in _ZH_SIMPLIFIED_LANS or ("中文" in lan_doc and "繁体" not in lan_doc and "繁體" not in lan_doc)
    is_zh_hant = base_lan in _ZH_TRADITIONAL_LANS or "繁体" in lan_doc or "繁體" in lan_doc
    is_zh = is_zh_hans or is_zh_hant or base_lan.startswith("zh")
    is_en = base_lan in _EN_LANS or base_lan.startswith("en-") or "english" in lan_doc or "英文" in lan_doc or "英语" in lan_doc

    if is_zh and not ai:
        bucket = 0
        sub = 0 if is_zh_hans else 1
    elif is_zh and ai:
        bucket = 1
        sub = 0 if is_zh_hans else 1
    elif is_en and not ai:
        bucket = 2
        sub = 0 if base_lan in ("en", "en-us") else 1
    elif is_en and ai:
        bucket = 3
        sub = 0 if base_lan in ("en", "en-us") else 1
    elif not ai:
        bucket = 4
        sub = 0
    else:
        bucket = 5
        sub = 0
    return (bucket, sub, raw_lan)


def sort_tracks(tracks: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Return a priority-sorted list of shallow-copied track dicts."""
    copies = [dict(t) for t in tracks if isinstance(t, Mapping)]
    copies.sort(key=track_priority_key)
    return copies


def select_default_track_index(tracks: Sequence[Mapping[str, Any]]) -> int:
    """Return the index of the best default track in ``tracks``, or ``-1`` if empty."""
    best_idx = -1
    best_key: Optional[Tuple[int, int, str]] = None
    for idx, track in enumerate(tracks or ()):
        if not isinstance(track, Mapping):
            continue
        key = track_priority_key(track)
        if best_key is None or key < best_key:
            best_key = key
            best_idx = idx
    return best_idx


def _iter_normalized_ms_cues(cues: Sequence[Mapping[str, Any]]) -> List[Tuple[int, int, str]]:
    norm = normalize_cues(cues)
    return [
        (seconds_to_ms(c["from"]), seconds_to_ms(c["to"]), str(c["content"]))
        for c in norm
    ]


def render_srt(cues: Sequence[Mapping[str, Any]]) -> str:
    """Render normalized cues as standard SRT subtitle text."""
    rows = _iter_normalized_ms_cues(cues)
    blocks: List[str] = []
    for idx, (from_ms, to_ms, content) in enumerate(rows, start=1):
        start_str = format_timestamp_ms(from_ms, ",")
        end_str = format_timestamp_ms(max(from_ms, to_ms), ",")
        blocks.append(f"{idx}\n{start_str} --> {end_str}\n{content}")
    return ("\n\n".join(blocks) + "\n") if blocks else ""


def render_vtt(cues: Sequence[Mapping[str, Any]]) -> str:
    """Render normalized cues as WebVTT subtitle text."""
    rows = _iter_normalized_ms_cues(cues)
    blocks: List[str] = ["WEBVTT"]
    for from_ms, to_ms, content in rows:
        start_str = format_timestamp_ms(from_ms, ".")
        end_str = format_timestamp_ms(max(from_ms, to_ms), ".")
        blocks.append(f"{start_str} --> {end_str}\n{content}")
    return "\n\n".join(blocks) + "\n"


def render_txt(cues: Sequence[Mapping[str, Any]]) -> str:
    """Render normalized cues as plain UTF-8 text."""
    text = cues_to_plain_text(normalize_cues(cues))
    return (text + "\n") if text else ""


def render_markdown(
    title: str,
    cues: Sequence[Mapping[str, Any]],
    *,
    bvid: str = "",
    page_num: Optional[int] = None,
    lan: str = "",
    lan_doc: str = "",
    is_ai: bool = False,
    source: str = "",
    source_url: str = "",
    include_timestamps: bool = True,
) -> str:
    """Render a subtitle track as structured Markdown."""
    heading = (title or "Untitled").replace("\r", "").replace("\n", " ").strip()
    lines: List[str] = [f"# {heading}", ""]

    meta: List[str] = []
    if bvid:
        meta.append(f"- **BV**: `{bvid}`" + (f" (P{page_num})" if page_num else ""))
    if lan or lan_doc:
        track_label = lan_doc or lan
        if lan and lan_doc and lan != lan_doc:
            track_label = f"{lan_doc} (`{lan}`)"
        kind = "AI" if is_ai else "人工/官方"
        meta.append(f"- **轨道**: {track_label} · {kind}")
    if source:
        meta.append(f"- **来源通道**: `{source}`")
    if source_url:
        meta.append(f"- **链接**: {source_url}")

    if meta:
        lines.extend(meta)
        lines.append("")
        lines.append("---")
        lines.append("")

    rows = _iter_normalized_ms_cues(cues)
    if not rows:
        lines.append("_（无字幕内容）_")
    elif include_timestamps:
        for from_ms, _, content in rows:
            ts = format_timestamp_ms(from_ms, ".")[:-4]  # HH:MM:SS
            flat = content.replace("\n", " ")
            lines.append(f"- `[{ts}]` {flat}")
    else:
        for _, _, content in rows:
            lines.append(content.replace("\n", " "))
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_json(
    title: str,
    cues: Sequence[Mapping[str, Any]],
    *,
    bvid: str = "",
    aid: Optional[int] = None,
    cid: Optional[int] = None,
    page_num: Optional[int] = None,
    lan: str = "",
    lan_doc: str = "",
    is_ai: bool = False,
    source: str = "",
    source_url: str = "",
) -> str:
    """Render a normalized subtitle track as UTF-8 JSON."""
    payload = {
        "title": title,
        "bvid": bvid,
        "aid": aid,
        "cid": cid,
        "page_num": page_num,
        "lan": lan,
        "lan_doc": lan_doc,
        "is_ai": bool(is_ai),
        "source": source,
        "source_url": source_url,
        "body": normalize_cues(cues),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def sanitize_filename(name: str, *, max_len: int = 80, fallback: str = "subtitle") -> str:
    """Sanitize an arbitrary string for safe ZIP archive entries and Content-Disposition."""
    limit = max(1, int(max_len))
    safe_fallback = _INVALID_FILENAME_CHARS_RE.sub("_", fallback or "subtitle").strip(" .") or "subtitle"
    text = str(name if name is not None else "")
    text = text.replace("\x00", "")
    text = _INVALID_FILENAME_CHARS_RE.sub("_", text)
    # Neutralize parent directory traversals
    while ".." in text:
        text = text.replace("..", "_")
    text = _WHITESPACE_RE.sub(" ", text).strip(" ._")
    if not text:
        text = safe_fallback
    if text.upper() in _WINDOWS_RESERVED_NAMES:
        text = f"_{text}"
    if len(text) > limit:
        text = text[:limit].rstrip(" ._")
    return text or safe_fallback


def build_export_filename(
    order_index: int,
    video_title: str,
    part_title: str,
    bvid: str,
    lan: str,
    ext: str,
    *,
    is_multi_page: bool = False,
) -> str:
    """Build a safe, deterministic export filename."""
    prefix = f"{max(1, int(order_index)):03d}"
    display = video_title or part_title or bvid or "video"
    if is_multi_page and part_title and part_title != video_title:
        display = f"{video_title}-{part_title}" if video_title else part_title
    clean_title = sanitize_filename(display, max_len=60, fallback="video")
    clean_bvid = sanitize_filename(bvid or "item", max_len=24, fallback="item")
    clean_lan = sanitize_filename(lan or "sub", max_len=20, fallback="sub")
    clean_ext = sanitize_filename(ext.lstrip("."), max_len=10, fallback="txt").lower()
    return f"{prefix}-{clean_title}-{clean_bvid}-{clean_lan}.{clean_ext}"


def _escape_md_cell(value: Any) -> str:
    return str(value if value is not None else "").replace("\r", "").replace("\n", " ").replace("|", "\\|").strip()


def render_index_markdown(
    collection: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
) -> str:
    """Generate ``00-index.md`` summary table for a collection ZIP export."""
    title = str(collection.get("title") or "未命名合集").strip()
    source_type = str(collection.get("source_type") or "")
    source_url = str(collection.get("source_url") or "")
    owner_name = str(collection.get("owner_name") or "")

    counts = {"fetched": 0, "no_subtitle": 0, "failed": 0, "pending": 0, "skipped": 0}
    for row in items:
        st = str(row.get("status") or "pending")
        counts[st] = counts.get(st, 0) + 1

    lines: List[str] = [
        f"# {title}",
        "",
        f"- **类型**: `{source_type}`",
    ]
    if owner_name:
        lines.append(f"- **UP 主**: {owner_name}")
    if source_url:
        lines.append(f"- **来源链接**: {source_url}")
    lines.extend(
        [
            f"- **统计**: 共 {len(items)} 条 · 已提取 {counts['fetched']} · 无字幕 {counts['no_subtitle']} · 失败 {counts['failed']} · 待抓取 {counts['pending']}",
            "",
            "| # | 标题 | BV号 | 时长 | 状态 | 轨道 | 导出文件 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )

    for row in items:
        order = int(row.get("order_index") or 0)
        v_title = _escape_md_cell(row.get("display_title") or row.get("video_title") or row.get("part_title") or "")
        bvid = _escape_md_cell(row.get("bvid") or (f"av{row.get('aid')}" if row.get("aid") else ""))
        dur_sec = max(0, int(row.get("duration_sec") or 0))
        dur = f"{dur_sec // 60:02d}:{dur_sec % 60:02d}" if dur_sec else "-"
        status = _escape_md_cell(row.get("status") or "pending")
        track_info = _escape_md_cell(row.get("track_summary") or "-")
        files_list = row.get("export_files") or []
        files_cell = ", ".join(f"`{_escape_md_cell(f)}`" for f in files_list) if files_list else "-"
        lines.append(f"| {order} | {v_title} | `{bvid}` | {dur} | {status} | {track_info} | {files_cell} |")

    return "\n".join(lines) + "\n"


def make_snippet(plain_text: str, query: str, *, radius: int = 40) -> str:
    """Extract a short surrounding excerpt around the first case-insensitive match."""
    text = (plain_text or "").replace("\r", " ").replace("\n", " ").strip()
    q = (query or "").strip()
    if not text:
        return ""
    if not q:
        return text[: radius * 2] + ("…" if len(text) > radius * 2 else "")
    idx = text.lower().find(q.lower())
    if idx < 0:
        return text[: radius * 2] + ("…" if len(text) > radius * 2 else "")
    start = max(0, idx - radius)
    end = min(len(text), idx + len(q) + radius)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{text[start:end]}{suffix}"
