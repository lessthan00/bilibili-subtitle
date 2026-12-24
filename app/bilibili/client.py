"""Bilibili native API HTTP client with WBI signing and SSRF protections."""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin

import httpx

from ..core.cookie_parser import mask_nickname, redact_secrets
from ..core.subtitle_format import is_ai_track, normalize_cues
from ..core.url_parser import (
    ParsedBiliUrl,
    UrlKind,
    is_allowed_bili_page_url,
    is_allowed_short_link_url,
    normalize_subtitle_url,
    parse_bilibili_input,
)
from .wbi import WbiKeyCache, enc_wbi, extract_wbi_keys_from_nav

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BILI_REFERER = "https://www.bilibili.com/"
API_BASE = "https://api.bilibili.com"

AUTH_API_CODES = frozenset({-101, -111})
RATE_LIMIT_API_CODES = frozenset({-412, -352, -509, -799})
WBI_RETRY_CODES = frozenset({-403})


class BiliError(Exception):
    """Base error for Bilibili operations."""


class AuthRequiredError(BiliError):
    """Raised when login Cookie is missing, expired, or required for subtitles."""


class RateLimitError(BiliError):
    """Raised when Bilibili returns 412/429, CAPTCHA/v_voucher, or risk-control codes."""


class BiliApiError(BiliError):
    """Raised on non-auth, non-rate-limit Bilibili API failures."""


class BilibiliClient:
    """Async HTTP client for Bilibili public/web APIs."""

    def __init__(
        self,
        cookie_provider: Callable[[], Tuple[str, str]],
        *,
        timeout_sec: float = 20.0,
        wbi_ttl_sec: float = 6 * 3600.0,
        max_pages: int = 50,
        page_delay_sec: float = 0.4,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self._cookie_provider = cookie_provider
        self._timeout_sec = timeout_sec
        self._max_pages = max(1, max_pages)
        self._page_delay_sec = max(0.0, page_delay_sec)
        self._wbi_cache = WbiKeyCache(ttl_sec=wbi_ttl_sec)
        self._transport = transport
        self._last_cookie_sig = ""

    def _active_cookie(self) -> Tuple[str, str]:
        cookie, source = self._cookie_provider()
        if cookie != self._last_cookie_sig:
            self._last_cookie_sig = cookie
            self._wbi_cache.invalidate()
        return cookie, source

    def _build_headers(self, *, include_cookie: bool = True) -> Tuple[Dict[str, str], str]:
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": BILI_REFERER,
            "Origin": "https://www.bilibili.com",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        cookie = ""
        if include_cookie:
            cookie, _ = self._active_cookie()
            if cookie:
                headers["Cookie"] = cookie
        return headers, cookie

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout_sec),
            follow_redirects=False,
            transport=self._transport,
        )

    @staticmethod
    def _cookie_secrets(cookie: str) -> List[str]:
        if not cookie:
            return []
        secrets_list: List[str] = []
        for chunk in cookie.split(";"):
            if "=" in chunk:
                val = chunk.split("=", 1)[1].strip()
                if len(val) >= 6:
                    secrets_list.append(val)
        return secrets_list

    def _check_http_status(self, resp: httpx.Response, cookie: str) -> None:
        if resp.status_code in (412, 429):
            raise RateLimitError(
                f"触发 B 站风控或请求频率限制（HTTP {resp.status_code}），任务已暂停，请稍后再试或更新 Cookie"
            )
        if resp.status_code == 401:
            raise AuthRequiredError("B 站登录态失效（HTTP 401），请更新 Cookie 后重试")
        if resp.status_code >= 400:
            msg = redact_secrets(f"B 站接口返回异常状态码 HTTP {resp.status_code}", self._cookie_secrets(cookie))
            raise BiliApiError(msg)

    def _check_api_payload(self, payload: Any, cookie: str) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise BiliApiError("B 站接口返回了非 JSON 对象响应")
        code = payload.get("code")
        raw_msg = str(payload.get("message") or payload.get("msg") or "")
        safe_msg = redact_secrets(raw_msg, self._cookie_secrets(cookie))
        if code == 0:
            data = payload.get("data")
            if isinstance(data, dict) and data.get("v_voucher"):
                raise RateLimitError(
                    "B 站返回安全验证凭证（v_voucher），任务已暂停，请人工在浏览器完成验证并更新 Cookie"
                )
            return payload
        if code in RATE_LIMIT_API_CODES or any(k in safe_msg.lower() for k in ("风控", "验证码", "请求过于频繁")):
            raise RateLimitError(
                f"触发 B 站风控限制（code={code}: {safe_msg or '请人工处理'}），任务已暂停"
            )
        if code in AUTH_API_CODES:
            raise AuthRequiredError(
                f"B 站登录态无效或已过期（code={code}: {safe_msg or '账号未登录'}），请更新 Cookie"
            )
        raise BiliApiError(f"B 站接口错误（code={code}）: {safe_msg or '未知错误'}")

    async def _get_json(
        self,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        include_cookie: bool = True,
    ) -> Dict[str, Any]:
        headers, cookie = self._build_headers(include_cookie=include_cookie)
        try:
            async with self._client() as client:
                resp = await client.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            safe_err = redact_secrets(str(exc), self._cookie_secrets(cookie))
            raise BiliApiError(f"网络请求失败: {safe_err}") from exc

        self._check_http_status(resp, cookie)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise BiliApiError("B 站接口响应不是合法 JSON（可能被拦截或重定向）") from exc
        return self._check_api_payload(payload, cookie)

    async def _fetch_nav_payload(self) -> Dict[str, Any]:
        headers, cookie = self._build_headers(include_cookie=True)
        try:
            async with self._client() as client:
                resp = await client.get(f"{API_BASE}/x/web-interface/nav", headers=headers)
        except httpx.HTTPError as exc:
            safe_err = redact_secrets(str(exc), self._cookie_secrets(cookie))
            raise BiliApiError(f"请求 nav 接口失败: {safe_err}") from exc
        self._check_http_status(resp, cookie)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise BiliApiError("nav 接口响应不是合法 JSON") from exc
        if not isinstance(payload, dict):
            raise BiliApiError("nav 接口响应格式异常")
        # Note: unauthenticated nav returns code=-101 while STILL carrying wbi_img keys!
        if payload.get("code") in RATE_LIMIT_API_CODES:
            raise RateLimitError(
                f"请求 nav 接口触发风控（code={payload.get('code')}），请稍后再试"
            )
        return payload

    async def _fetch_wbi_keys(self) -> Tuple[str, str]:
        payload = await self._fetch_nav_payload()
        return extract_wbi_keys_from_nav(payload)

    async def _get_wbi_json(self, url: str, params: Dict[str, Any]) -> Dict[str, Any]:
        img_key, sub_key = await self._wbi_cache.get_keys(self._fetch_wbi_keys)
        signed = enc_wbi(params, img_key, sub_key)
        try:
            return await self._get_json(url, params=signed, include_cookie=True)
        except BiliApiError as exc:
            if "code=-403" in str(exc):
                img_key, sub_key = await self._wbi_cache.get_keys(
                    self._fetch_wbi_keys, force_refresh=True
                )
                signed = enc_wbi(params, img_key, sub_key)
                return await self._get_json(url, params=signed, include_cookie=True)
            raise

    async def verify_login(self) -> Dict[str, Any]:
        """Verify active Cookie against ``/x/web-interface/nav`` without exposing raw secrets."""
        payload = await self._fetch_nav_payload()
        code = payload.get("code")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        wbi_ready = False
        try:
            img_key, sub_key = extract_wbi_keys_from_nav(payload)
            self._wbi_cache.set_keys(img_key, sub_key)
            wbi_ready = True
        except ValueError:
            pass

        is_login = bool(code == 0 and data.get("isLogin"))
        mid = data.get("mid") if is_login else None
        uname = str(data.get("uname") or "") if is_login else ""
        return {
            "is_login": is_login,
            "code": code,
            "mid": mid,
            "uname_masked": mask_nickname(uname) if is_login else "",
            "wbi_ready": wbi_ready,
            "message": "登录态有效" if is_login else "当前 Cookie 未登录或已失效（游客态仍可解析链接，但多数字幕需要登录）",
        }

    async def resolve_short_link(self, short_url: str) -> str:
        """Resolve a ``b23.tv`` short link safely with SSRF allowlist checks on every hop."""
        if not is_allowed_short_link_url(short_url):
            raise BiliApiError("短链地址不在允许的 b23.tv 白名单内")
        current = short_url
        headers = {"User-Agent": DEFAULT_USER_AGENT, "Referer": BILI_REFERER}
        async with self._client() as client:
            for _ in range(5):
                try:
                    resp = await client.get(current, headers=headers)
                except httpx.HTTPError as exc:
                    raise BiliApiError(f"短链跳转解析失败: {exc}") from exc
                if resp.status_code in (412, 429):
                    raise RateLimitError(f"短链解析触发限制（HTTP {resp.status_code}）")
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location", "").strip()
                    if not location:
                        raise BiliApiError("短链重定向缺少 Location 头")
                    target = urljoin(current, location)
                    if not is_allowed_bili_page_url(target):
                        raise BiliApiError("短链跳转目标不在 bilibili.com 白名单内，已拦截")
                    if is_allowed_short_link_url(target):
                        current = target
                        continue
                    return target
                raise BiliApiError(f"短链未返回有效跳转（HTTP {resp.status_code}）")
        raise BiliApiError("短链跳转次数过多，已停止")

    async def get_video_view(self, *, bvid: Optional[str] = None, aid: Optional[int] = None) -> Dict[str, Any]:
        params: Dict[str, Any] = {}
        if bvid:
            params["bvid"] = bvid
        elif aid:
            params["aid"] = aid
        else:
            raise BiliApiError("缺少 bvid 或 aid")
        payload = await self._get_json(f"{API_BASE}/x/web-interface/view", params=params)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise BiliApiError("视频详情响应缺少 data 字段")
        return data

    async def resolve_input(self, raw_input: str) -> Dict[str, Any]:
        """Parse input URL/ID, expand short link if needed, and fetch collection/video metadata."""
        parsed = parse_bilibili_input(raw_input)
        if parsed.kind == UrlKind.INVALID:
            raise BiliApiError(parsed.error or "链接格式无效")

        if parsed.kind == UrlKind.SHORT_LINK:
            resolved_url = await self.resolve_short_link(parsed.normalized_url)
            parsed = parse_bilibili_input(resolved_url)
            if parsed.kind == UrlKind.INVALID:
                raise BiliApiError(parsed.error or "短链指向的 B 站链接暂不支持")

        if parsed.kind == UrlKind.SEASON:
            return await self._resolve_season(parsed)
        if parsed.kind == UrlKind.SERIES:
            return await self._resolve_series(parsed)
        if parsed.kind == UrlKind.VIDEO:
            return await self._resolve_video(parsed)
        raise BiliApiError("不支持的链接类型")

    async def _resolve_season(self, parsed: ParsedBiliUrl) -> Dict[str, Any]:
        if not parsed.mid or not parsed.season_id:
            raise BiliApiError("合集链接缺少 mid 或 season_id")

        all_videos: List[Dict[str, Any]] = []
        title = f"合集 {parsed.season_id}"
        owner_name = ""
        page_num = 1
        page_size = 30
        seen_bvids: set[str] = set()

        while page_num <= self._max_pages:
            payload = await self._get_wbi_json(
                f"{API_BASE}/x/polymer/web-space/seasons_archives_list",
                {
                    "mid": parsed.mid,
                    "season_id": parsed.season_id,
                    "sort_reverse": "false",
                    "page_num": page_num,
                    "page_size": page_size,
                },
            )
            data = payload.get("data") or {}
            meta = data.get("meta") or {}
            if page_num == 1 and meta.get("name"):
                title = str(meta["name"])
            if not owner_name and data.get("owner") and isinstance(data["owner"], dict):
                owner_name = str(data["owner"].get("name") or "")

            archives = data.get("archives") or []
            if not archives:
                break

            for arc in archives:
                if not isinstance(arc, dict):
                    continue
                bvid = str(arc.get("bvid") or "")
                aid = arc.get("aid")
                if bvid and bvid in seen_bvids:
                    continue
                if bvid:
                    seen_bvids.add(bvid)
                cid = int(arc.get("cid") or 0) if arc.get("cid") else 0
                all_videos.append(
                    {
                        "order_index": len(all_videos) + 1,
                        "bvid": bvid,
                        "aid": int(aid) if aid else None,
                        "cid": cid,
                        "page_num": 1,
                        "part_title": "",
                        "video_title": str(arc.get("title") or bvid),
                        "duration_sec": int(arc.get("duration") or 0),
                    }
                )

            page_info = data.get("page") or {}
            total = int(page_info.get("total") or meta.get("total") or len(all_videos))
            if len(all_videos) >= total or len(archives) < page_size:
                break
            page_num += 1
            if self._page_delay_sec > 0:
                await asyncio.sleep(self._page_delay_sec)

        if not all_videos:
            raise BiliApiError("未从该合集中解析到任何视频")

        return {
            "source_type": "season",
            "source_url": parsed.normalized_url,
            "title": title,
            "owner_mid": parsed.mid,
            "owner_name": owner_name,
            "external_id": f"{parsed.mid}:{parsed.season_id}",
            "videos": all_videos,
            "season_info": None,
        }

    async def _resolve_series(self, parsed: ParsedBiliUrl) -> Dict[str, Any]:
        if not parsed.mid or not parsed.series_id:
            raise BiliApiError("系列链接缺少 mid 或 series_id")

        title = f"系列 {parsed.series_id}"
        owner_name = ""
        try:
            meta_payload = await self._get_json(
                f"{API_BASE}/x/series/series",
                params={"series_id": parsed.series_id},
            )
            meta = (meta_payload.get("data") or {}).get("meta") or {}
            if meta.get("name"):
                title = str(meta["name"])
        except BiliError:
            pass

        all_videos: List[Dict[str, Any]] = []
        page_num = 1
        page_size = 30
        seen_bvids: set[str] = set()

        while page_num <= self._max_pages:
            payload = await self._get_json(
                f"{API_BASE}/x/series/archives",
                params={
                    "mid": parsed.mid,
                    "series_id": parsed.series_id,
                    "only_normal": "true",
                    "sort": "asc",
                    "pn": page_num,
                    "ps": page_size,
                },
            )
            data = payload.get("data") or {}
            archives = data.get("archives") or []
            if not archives:
                break

            for arc in archives:
                if not isinstance(arc, dict):
                    continue
                bvid = str(arc.get("bvid") or "")
                aid = arc.get("aid")
                if bvid and bvid in seen_bvids:
                    continue
                if bvid:
                    seen_bvids.add(bvid)
                cid = int(arc.get("cid") or 0) if arc.get("cid") else 0
                all_videos.append(
                    {
                        "order_index": len(all_videos) + 1,
                        "bvid": bvid,
                        "aid": int(aid) if aid else None,
                        "cid": cid,
                        "page_num": 1,
                        "part_title": "",
                        "video_title": str(arc.get("title") or bvid),
                        "duration_sec": int(arc.get("duration") or 0),
                    }
                )

            page_info = data.get("page") or {}
            total = int(page_info.get("total") or len(all_videos))
            if len(all_videos) >= total or len(archives) < page_size:
                break
            page_num += 1
            if self._page_delay_sec > 0:
                await asyncio.sleep(self._page_delay_sec)

        if not all_videos:
            raise BiliApiError("未从该系列中解析到任何视频")

        return {
            "source_type": "series",
            "source_url": parsed.normalized_url,
            "title": title,
            "owner_mid": parsed.mid,
            "owner_name": owner_name,
            "external_id": f"{parsed.mid}:{parsed.series_id}",
            "videos": all_videos,
            "season_info": None,
        }

    async def _resolve_video(self, parsed: ParsedBiliUrl) -> Dict[str, Any]:
        data = await self.get_video_view(bvid=parsed.bvid, aid=parsed.aid)
        bvid = str(data.get("bvid") or parsed.bvid or "")
        aid = int(data["aid"]) if data.get("aid") else parsed.aid
        title = str(data.get("title") or bvid or f"av{aid}")
        owner = data.get("owner") if isinstance(data.get("owner"), dict) else {}
        owner_mid = int(owner["mid"]) if owner.get("mid") else None
        owner_name = str(owner.get("name") or "")

        pages = data.get("pages") if isinstance(data.get("pages"), list) else []
        videos: List[Dict[str, Any]] = []
        if pages:
            for idx, page in enumerate(pages, start=1):
                if not isinstance(page, dict):
                    continue
                p_num = int(page.get("page") or idx)
                part = str(page.get("part") or "")
                videos.append(
                    {
                        "order_index": idx,
                        "bvid": bvid,
                        "aid": aid,
                        "cid": int(page.get("cid") or 0),
                        "page_num": p_num,
                        "part_title": part if len(pages) > 1 else "",
                        "video_title": title,
                        "duration_sec": int(page.get("duration") or data.get("duration") or 0),
                    }
                )
        else:
            videos.append(
                {
                    "order_index": 1,
                    "bvid": bvid,
                    "aid": aid,
                    "cid": int(data.get("cid") or 0),
                    "page_num": 1,
                    "part_title": "",
                    "video_title": title,
                    "duration_sec": int(data.get("duration") or 0),
                }
            )

        season_info = None
        ugc_season = data.get("ugc_season")
        if isinstance(ugc_season, dict) and ugc_season.get("id"):
            s_mid = int(ugc_season.get("mid") or owner_mid or 0)
            s_id = int(ugc_season["id"])
            if s_mid > 0 and s_id > 0:
                season_info = {
                    "season_id": s_id,
                    "mid": s_mid,
                    "title": str(ugc_season.get("title") or f"合集 {s_id}"),
                    "ep_count": int(ugc_season.get("ep_count") or 0),
                    "season_url": f"https://space.bilibili.com/{s_mid}/lists/{s_id}?type=season",
                }

        norm_url = f"https://www.bilibili.com/video/{bvid}" if bvid else parsed.normalized_url
        return {
            "source_type": "video",
            "source_url": norm_url,
            "title": title,
            "owner_mid": owner_mid,
            "owner_name": owner_name,
            "external_id": bvid or (f"av{aid}" if aid else ""),
            "videos": videos,
            "season_info": season_info,
        }

    async def fetch_subtitle_json(self, subtitle_url: str) -> List[Dict[str, Any]]:
        """Download and normalize a Bilibili subtitle JSON body without sending user cookies."""
        safe_url = normalize_subtitle_url(subtitle_url)
        if not safe_url:
            raise BiliApiError("字幕下载地址不在允许的 hdslb.com / bilibili.com 白名单内")
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": BILI_REFERER,
        }
        try:
            async with self._client() as client:
                resp = await client.get(safe_url, headers=headers)
        except httpx.HTTPError as exc:
            raise BiliApiError(f"下载字幕内容失败: {exc}") from exc
        if resp.status_code in (412, 429):
            raise RateLimitError(f"下载字幕触发限流（HTTP {resp.status_code}）")
        if resp.status_code >= 400:
            raise BiliApiError(f"下载字幕失败（HTTP {resp.status_code}）")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise BiliApiError("字幕 JSON 解析失败") from exc
        if isinstance(payload, dict) and isinstance(payload.get("body"), list):
            return normalize_cues(payload["body"])
        if isinstance(payload, list):
            return normalize_cues(payload)
        return []

    async def fetch_video_subtitles(
        self,
        *,
        bvid: str = "",
        aid: Optional[int] = None,
        cid: Optional[int] = None,
    ) -> Tuple[List[Dict[str, Any]], Optional[int]]:
        """Fetch all subtitle tracks via ``/x/player/wbi/v2``; returns ``(tracks, resolved_cid)``."""
        resolved_cid = int(cid) if cid else 0
        resolved_aid = aid
        if resolved_cid <= 0:
            view = await self.get_video_view(bvid=bvid or None, aid=resolved_aid)
            resolved_cid = int(view.get("cid") or 0)
            if not resolved_aid and view.get("aid"):
                resolved_aid = int(view["aid"])
            if resolved_cid <= 0:
                pages = view.get("pages") or []
                if pages and isinstance(pages[0], dict):
                    resolved_cid = int(pages[0].get("cid") or 0)
        if resolved_cid <= 0:
            raise BiliApiError("未能获取视频分 P 的 cid")

        params: Dict[str, Any] = {"cid": resolved_cid}
        if bvid:
            params["bvid"] = bvid
        elif resolved_aid:
            params["aid"] = resolved_aid
        else:
            raise BiliApiError("缺少 bvid 或 aid")

        payload = await self._get_wbi_json(f"{API_BASE}/x/player/wbi/v2", params)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        subtitle_block = data.get("subtitle") if isinstance(data.get("subtitle"), dict) else {}
        raw_tracks = subtitle_block.get("subtitles") or []
        need_login = bool(
            data.get("need_login_subtitle") or subtitle_block.get("need_login_subtitle")
        )

        if not raw_tracks:
            if need_login:
                cookie, _ = self._active_cookie()
                if not cookie:
                    raise AuthRequiredError(
                        "该视频字幕（含中文 AI 字幕）需登录后才能获取（need_login_subtitle=true），请先在「Cookie 管理」中导入 B 站 Cookie 后重试"
                    )
                raise AuthRequiredError(
                    "该视频需登录后才能获取字幕（need_login_subtitle=true），当前 Cookie 可能已过期或缺少 SESSDATA，请更新后重试"
                )
            return [], resolved_cid

        tracks: List[Dict[str, Any]] = []
        for item in raw_tracks:
            if not isinstance(item, dict):
                continue
            sub_url = str(item.get("subtitle_url") or "").strip()
            if not sub_url:
                continue
            cues = await self.fetch_subtitle_json(sub_url)
            if not cues:
                continue
            lan = str(item.get("lan") or "").strip() or "unknown"
            lan_doc = str(item.get("lan_doc") or lan).strip()
            tracks.append(
                {
                    "lan": lan,
                    "lan_doc": lan_doc,
                    "is_ai": is_ai_track(item),
                    "source": "api",
                    "body": cues,
                }
            )
        return tracks, resolved_cid
