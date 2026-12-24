"""yt-dlp fallback channel (subtitle metadata only; never downloads audio/video)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from ..core.cookie_parser import parse_cookie_header_pairs, redact_secrets
from ..core.subtitle_format import is_ai_track, normalize_cues
from ..core.url_parser import is_allowed_bili_page_url, normalize_subtitle_url
from .client import AuthRequiredError, BiliApiError, DEFAULT_USER_AGENT, RateLimitError

_SRT_VTT_TIME_RE = re.compile(
    r"(?:(\d{2,}):)?(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(?:(\d{2,}):)?(\d{2}):(\d{2})[,.](\d{3})"
)


def _write_temp_netscape_cookie(directory: Path, cookie_string: str) -> Optional[Path]:
    pairs, _ = parse_cookie_header_pairs(cookie_string)
    if not pairs:
        return None
    cookie_path = directory / "cookies.txt"
    lines = ["# Netscape HTTP Cookie File"]
    for name, value in pairs:
        lines.append(f".bilibili.com\tTRUE\t/\tTRUE\t0\t{name}\t{value}")
    fd = os.open(str(cookie_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return cookie_path


def _parse_srt_or_vtt(text: str) -> List[Dict[str, Any]]:
    raw_cues: List[Dict[str, Any]] = []
    blocks = re.split(r"\r?\n\s*\r?\n", text.strip())
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines or lines[0].upper().startswith("WEBVTT"):
            continue
        time_idx = -1
        match = None
        for i, ln in enumerate(lines):
            m = _SRT_VTT_TIME_RE.search(ln)
            if m:
                time_idx = i
                match = m
                break
        if match is None:
            continue
        content = "\n".join(lines[time_idx + 1 :]).strip()
        if not content:
            continue
        sh, sm, ss, sms = int(match.group(1) or 0), int(match.group(2)), int(match.group(3)), int(match.group(4))
        eh, em, es, ems = int(match.group(5) or 0), int(match.group(6)), int(match.group(7)), int(match.group(8))
        raw_cues.append(
            {
                "from": sh * 3600 + sm * 60 + ss + sms / 1000.0,
                "to": eh * 3600 + em * 60 + es + ems / 1000.0,
                "content": content,
            }
        )
    return normalize_cues(raw_cues)


def _parse_json3_or_bcc(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, dict):
        if isinstance(payload.get("body"), list):
            return normalize_cues(payload["body"])
        if isinstance(payload.get("events"), list):
            raw: List[Dict[str, Any]] = []
            for ev in payload["events"]:
                if not isinstance(ev, dict):
                    continue
                segs = ev.get("segs")
                if not isinstance(segs, list):
                    continue
                text = "".join(str(s.get("utf8") or "") for s in segs if isinstance(s, dict)).strip()
                if not text:
                    continue
                start_ms = float(ev.get("tStartMs") or 0)
                dur_ms = float(ev.get("dDurationMs") or 0)
                raw.append(
                    {
                        "from": start_ms / 1000.0,
                        "to": (start_ms + max(0.0, dur_ms)) / 1000.0,
                        "content": text,
                    }
                )
            return normalize_cues(raw)
    if isinstance(payload, list):
        return normalize_cues(payload)
    return []


def _choose_subtitle_candidate(entries: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    preference = {"json": 0, "json3": 1, "srt": 2, "vtt": 3}
    valid = [
        e for e in entries if isinstance(e, dict) and e.get("url") and normalize_subtitle_url(str(e["url"]))
    ]
    if not valid:
        return None
    valid.sort(key=lambda e: preference.get(str(e.get("ext") or "").lower(), 9))
    return valid[0]


async def fetch_subtitles_via_ytdlp(
    *,
    bvid: str = "",
    aid: Optional[int] = None,
    page_num: int = 1,
    cookie_provider: Callable[[], Tuple[str, str]],
    timeout_sec: float = 35.0,
) -> List[Dict[str, Any]]:
    """Fallback using local ``yt-dlp -J --skip-download`` to read subtitle URLs only."""
    ytdlp_bin = shutil.which("yt-dlp")
    if not ytdlp_bin:
        return []

    if bvid:
        target_url = f"https://www.bilibili.com/video/{bvid}"
    elif aid:
        target_url = f"https://www.bilibili.com/video/av{aid}"
    else:
        return []
    if page_num > 1:
        target_url += f"?p={page_num}"
    if not is_allowed_bili_page_url(target_url):
        raise BiliApiError("目标视频地址未通过白名单校验")

    cookie, _ = cookie_provider()
    with tempfile.TemporaryDirectory(prefix="bili-sub-ytdlp-") as tmpdir:
        tmp_path = Path(tmpdir)
        try:
            os.chmod(tmp_path, 0o700)
        except OSError:
            pass
        cmd = [
            ytdlp_bin,
            "-J",
            "--skip-download",
            "--no-playlist",
            "--no-warnings",
            "--socket-timeout",
            "15",
        ]
        if cookie:
            cookie_file = _write_temp_netscape_cookie(tmp_path, cookie)
            if cookie_file is not None:
                cmd.extend(["--cookies", str(cookie_file)])
        cmd.append(target_url)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except asyncio.TimeoutError as exc:
            try:
                proc.kill()
            except Exception:
                pass
            raise BiliApiError("yt-dlp 兜底解析超时") from exc
        except OSError as exc:
            raise BiliApiError(f"无法调用 yt-dlp: {exc}") from exc

        stderr_text = redact_secrets(stderr.decode("utf-8", errors="replace"))
        lower_err = stderr_text.lower()
        if any(
            k in lower_err
            for k in (
                "http error 412",
                "http error 429",
                "status 412",
                "status 429",
                "too many requests",
                "captcha",
                "v_voucher",
                "risk control",
            )
        ):
            raise RateLimitError("yt-dlp 兜底通道触发 B 站风控或限流，任务已暂停")
        if any(k in lower_err for k in ("sign in", "please log in", "login required", "http error 401", "code=-101")):
            raise AuthRequiredError("yt-dlp 兜底通道提示需要登录 Cookie")
        if proc.returncode != 0:
            raise BiliApiError(f"yt-dlp 兜底失败: {stderr_text.strip()[:200]}")

        try:
            info = json.loads(stdout.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise BiliApiError("yt-dlp 返回的元数据不是合法 JSON") from exc

    if not isinstance(info, dict):
        return []

    sub_groups = [
        (info.get("subtitles") or {}, False),
        (info.get("automatic_captions") or {}, True),
    ]
    tracks: List[Dict[str, Any]] = []
    seen_lans: set[str] = set()

    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0), follow_redirects=False) as client:
        for group, group_is_ai in sub_groups:
            if not isinstance(group, dict):
                continue
            for lan, entries in group.items():
                lan_key = str(lan or "").strip()
                if not lan_key or lan_key.lower() == "danmaku" or lan_key in seen_lans:
                    continue
                if not isinstance(entries, list):
                    continue
                chosen = _choose_subtitle_candidate(entries)
                if not chosen:
                    continue
                safe_url = normalize_subtitle_url(str(chosen["url"]))
                if not safe_url:
                    continue
                try:
                    resp = await client.get(
                        safe_url,
                        headers={"User-Agent": DEFAULT_USER_AGENT, "Referer": "https://www.bilibili.com/"},
                    )
                except httpx.HTTPError:
                    continue
                if resp.status_code in (412, 429):
                    raise RateLimitError(f"下载兜底字幕触发限流（HTTP {resp.status_code}）")
                if resp.status_code >= 400:
                    continue

                ext = str(chosen.get("ext") or "").lower()
                cues: List[Dict[str, Any]] = []
                if ext in ("json", "json3") or resp.text.lstrip().startswith(("{", "[")):
                    try:
                        cues = _parse_json3_or_bcc(resp.json())
                    except ValueError:
                        cues = []
                else:
                    cues = _parse_srt_or_vtt(resp.text)

                if not cues:
                    continue
                seen_lans.add(lan_key)
                lan_doc = str(chosen.get("name") or lan_key)
                ai_flag = group_is_ai or is_ai_track({"lan": lan_key, "lan_doc": lan_doc, "is_ai": group_is_ai})
                tracks.append(
                    {
                        "lan": lan_key,
                        "lan_doc": lan_doc,
                        "is_ai": ai_flag,
                        "source": "ytdlp",
                        "body": cues,
                    }
                )
    return tracks
