"""FastAPI application for the Bilibili subtitle extraction Web service."""

from __future__ import annotations

import asyncio
import json
import tempfile
import zipfile
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .bilibili.client import AuthRequiredError, BilibiliClient, BiliError, RateLimitError
from .config import (
    Settings,
    delete_cookie_file,
    get_cookie_status,
    get_effective_cookie,
    load_settings,
    save_cookie_string,
)
from .core.cookie_parser import MAX_COOKIE_FILE_BYTES, parse_cookie_file_bytes
from .core.subtitle_format import (
    build_export_filename,
    render_index_markdown,
    render_json,
    render_markdown,
    render_srt,
    render_txt,
    render_vtt,
    sanitize_filename,
)
from .db import Database
from .worker import FallbackFetcher, JobWorker

VALID_SINGLE_FORMATS = ("srt", "vtt", "txt", "md", "json")
VALID_ZIP_FORMATS = ("srt", "vtt", "txt", "md", "json", "all")
TERMINAL_EVENT_TYPES = frozenset({"completed", "cancelled", "auth_required", "rate_limited", "failed"})
TERMINAL_JOB_STATUSES = frozenset({"completed", "cancelled", "paused_auth", "paused_rate_limit", "failed"})

FORMAT_MEDIA_TYPES = {
    "srt": "application/x-subrip; charset=utf-8",
    "vtt": "text/vtt; charset=utf-8",
    "txt": "text/plain; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
    "json": "application/json; charset=utf-8",
}


class ResolveRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=4096)


class CreateJobRequest(BaseModel):
    collection_id: int = Field(..., ge=1)
    video_ids: Optional[List[int]] = None
    only_failed: bool = False


def _content_disposition_attachment(filename: str) -> str:
    safe_name = sanitize_filename(filename, max_len=140, fallback="subtitle.txt")
    # Preserve extension if sanitize_filename stripped dot edge cases
    ascii_fallback = safe_name.encode("ascii", errors="ignore").decode("ascii").strip(" ._") or "subtitle"
    if "." in safe_name and "." not in ascii_fallback:
        ext = safe_name.rsplit(".", 1)[-1]
        ascii_fallback = f"subtitle.{ext}"
    encoded = quote(safe_name, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def _select_track(tracks: List[Dict[str, Any]], lan: Optional[str]) -> Optional[Dict[str, Any]]:
    if not tracks:
        return None
    if lan:
        target = lan.strip().lower()
        for tr in tracks:
            if str(tr.get("lan") or "").lower() == target:
                return tr
        return None
    for tr in tracks:
        if tr.get("is_default"):
            return tr
    return tracks[0]


def _render_track_content(
    fmt: str,
    video: Dict[str, Any],
    track: Dict[str, Any],
    *,
    is_multi_page: bool = False,
) -> str:
    title = str(video.get("video_title") or video.get("part_title") or video.get("bvid") or "video")
    if is_multi_page and video.get("part_title") and video["part_title"] != video.get("video_title"):
        title = f"{video['video_title']} - {video['part_title']}"
    bvid = str(video.get("bvid") or "")
    aid = video.get("aid")
    cid = video.get("cid")
    page_num = int(video.get("page_num") or 1)
    source_url = (
        f"https://www.bilibili.com/video/{bvid}" + (f"?p={page_num}" if is_multi_page and page_num > 1 else "")
        if bvid
        else (f"https://www.bilibili.com/video/av{aid}" if aid else "")
    )
    body = track.get("body") or []
    lan = str(track.get("lan") or "")
    lan_doc = str(track.get("lan_doc") or lan)
    is_ai = bool(track.get("is_ai"))
    source = str(track.get("source") or "api")

    if fmt == "srt":
        return render_srt(body)
    if fmt == "vtt":
        return render_vtt(body)
    if fmt == "txt":
        return render_txt(body)
    if fmt == "md":
        return render_markdown(
            title,
            body,
            bvid=bvid,
            page_num=page_num if is_multi_page else None,
            lan=lan,
            lan_doc=lan_doc,
            is_ai=is_ai,
            source=source,
            source_url=source_url,
            include_timestamps=True,
        )
    if fmt == "json":
        return render_json(
            title,
            body,
            bvid=bvid,
            aid=aid,
            cid=cid,
            page_num=page_num if is_multi_page else None,
            lan=lan,
            lan_doc=lan_doc,
            is_ai=is_ai,
            source=source,
            source_url=source_url,
        )
    raise ValueError(f"Unsupported format: {fmt}")


def _format_sse_message(ev: Dict[str, Any]) -> str:
    ev_id = ev["id"]
    ev_type = ev["event_type"]
    data = json.dumps(ev["payload"], ensure_ascii=False)
    return f"id: {ev_id}\nevent: {ev_type}\ndata: {data}\n\n"


def create_app(
    settings: Optional[Settings] = None,
    *,
    client: Optional[BilibiliClient] = None,
    fallback_fetcher: Optional[FallbackFetcher] = None,
) -> FastAPI:
    cfg = settings or load_settings()
    db = Database(cfg.db_path)
    bili_client = client or BilibiliClient(
        lambda: get_effective_cookie(cfg),
        timeout_sec=cfg.request_timeout_sec,
        wbi_ttl_sec=cfg.wbi_cache_ttl_sec,
        max_pages=cfg.max_pages_per_collection,
        page_delay_sec=cfg.page_delay_sec,
    )
    worker = JobWorker(cfg, db, bili_client, fallback_fetcher=fallback_fetcher)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        db.init()
        worker.start()
        try:
            yield
        finally:
            await worker.stop()

    app = FastAPI(title="Bilibili Subtitle Extractor", version=__version__, lifespan=lifespan)
    app.state.settings = cfg
    app.state.db = db
    app.state.client = bili_client
    app.state.worker = worker

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )
        return response

    @app.get("/api/health")
    async def health() -> Dict[str, str]:
        return {"status": "ok", "version": __version__}

    # --- Cookie Management ---
    @app.get("/api/cookie/status")
    async def cookie_status() -> Dict[str, Any]:
        return get_cookie_status(cfg)

    @app.post("/api/cookie")
    async def upload_cookie(request: Request) -> Dict[str, Any]:
        content_type = (request.headers.get("content-type") or "").lower()
        raw_bytes = b""
        filename = ""

        if "multipart/form-data" in content_type:
            form = await request.form()
            file_item = form.get("file")
            text_item = form.get("cookie_text")
            if file_item is not None and hasattr(file_item, "read"):
                # Read at most MAX_COOKIE_FILE_BYTES + 1 bytes to prevent memory abuse
                raw_bytes = await file_item.read(MAX_COOKIE_FILE_BYTES + 1)
                filename = str(getattr(file_item, "filename", "") or "")
            elif isinstance(text_item, str):
                raw_bytes = text_item.encode("utf-8")
            else:
                raise HTTPException(status_code=400, detail="请粘贴 Cookie 内容或选择 Cookie 文件")
        else:
            raw_body = await request.body()
            if len(raw_body) > MAX_COOKIE_FILE_BYTES + 65536:
                raise HTTPException(status_code=400, detail="提交内容过大（超过 2 MB 上限）")
            try:
                body_json = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="请求体必须是合法 JSON 或 multipart/form-data") from exc
            cookie_text = body_json.get("cookie_text") if isinstance(body_json, dict) else None
            if not isinstance(cookie_text, str):
                raise HTTPException(status_code=400, detail="缺少 cookie_text 字段")
            raw_bytes = cookie_text.encode("utf-8")

        try:
            parsed = parse_cookie_file_bytes(raw_bytes, filename=filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        status = save_cookie_string(cfg, parsed["cookie_string"])
        return {
            "status": status,
            "detected_format": parsed["detected_format"],
            "cookie_count": parsed["cookie_count"],
            "warnings": parsed["warnings"],
        }

    @app.post("/api/cookie/verify")
    async def verify_cookie() -> Dict[str, Any]:
        try:
            result = await bili_client.verify_login()
        except RateLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except BiliError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        result["cookie_status"] = get_cookie_status(cfg)
        return result

    @app.delete("/api/cookie")
    async def clear_cookie() -> Dict[str, Any]:
        return {"status": delete_cookie_file(cfg)}

    # --- Resolve & History ---
    @app.post("/api/resolve")
    async def resolve_url(req: ResolveRequest) -> Dict[str, Any]:
        try:
            resolved = await bili_client.resolve_input(req.url)
        except AuthRequiredError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except RateLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except BiliError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        collection_id = db.upsert_collection_with_videos(
            source_type=resolved["source_type"],
            source_url=resolved["source_url"],
            title=resolved["title"],
            owner_mid=resolved.get("owner_mid"),
            owner_name=resolved.get("owner_name", ""),
            external_id=resolved.get("external_id", ""),
            videos=resolved["videos"],
            season_info=resolved.get("season_info"),
        )
        detail = db.get_collection_detail(collection_id)
        if detail is None:
            raise HTTPException(status_code=500, detail="保存解析结果失败")
        return detail

    @app.get("/api/collections")
    async def list_collections(q: str = Query(default="", max_length=200)) -> Dict[str, Any]:
        return {"items": db.list_collections(q)}

    @app.get("/api/collections/{collection_id}")
    async def get_collection(collection_id: int) -> Dict[str, Any]:
        detail = db.get_collection_detail(collection_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="未找到该合集记录")
        return detail

    @app.delete("/api/collections/{collection_id}")
    async def delete_collection(collection_id: int) -> Dict[str, bool]:
        deleted = db.delete_collection(collection_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="未找到该合集记录")
        return {"deleted": True}

    @app.get("/api/videos/{video_id}")
    async def get_video(video_id: int) -> Dict[str, Any]:
        detail = db.get_video_detail(video_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="未找到该视频记录")
        return detail

    @app.get("/api/search")
    async def search(
        q: str = Query(default="", max_length=200),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> Dict[str, Any]:
        cleaned = q.strip()
        if not cleaned:
            return {"query": "", "items": []}
        return {"query": cleaned, "items": db.search(cleaned, limit=limit)}

    # --- Jobs & SSE ---
    @app.post("/api/jobs")
    async def create_job(req: CreateJobRequest) -> JSONResponse:
        col = db.get_collection_detail(req.collection_id)
        if col is None:
            raise HTTPException(status_code=404, detail="未找到该合集记录")
        target_ids = db.filter_collection_video_ids(
            req.collection_id,
            requested_ids=req.video_ids,
            only_failed=req.only_failed,
        )
        if not target_ids:
            raise HTTPException(status_code=400, detail="没有符合条件的可抓取视频条目")
        job = db.create_job(req.collection_id, target_ids)
        worker.enqueue(int(job["id"]))
        return JSONResponse(status_code=201, content=job)

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: int) -> Dict[str, Any]:
        job = db.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="未找到该任务")
        return job

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel_job(job_id: int) -> Dict[str, Any]:
        ok = worker.cancel(job_id)
        if not ok:
            raise HTTPException(status_code=404, detail="未找到该任务")
        return {"cancelled": True, "job": db.get_job(job_id)}

    @app.get("/api/jobs/{job_id}/events")
    async def job_events(
        job_id: int,
        request: Request,
        last_event_id_qs: Optional[int] = Query(default=None, alias="last_event_id", ge=0),
    ) -> StreamingResponse:
        job = db.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="未找到该任务")

        last_id = 0
        header_id = request.headers.get("last-event-id", "").strip()
        if header_id.isdigit():
            last_id = int(header_id)
        elif last_event_id_qs is not None:
            last_id = int(last_event_id_qs)

        async def event_stream() -> AsyncGenerator[str, None]:
            nonlocal last_id
            # Subscribe BEFORE replaying DB events so nothing is missed in between
            queue = worker.subscribe(job_id)
            try:
                backlog = db.list_job_events(job_id, after_id=last_id)
                saw_terminal = False
                for ev in backlog:
                    last_id = max(last_id, int(ev["id"]))
                    yield _format_sse_message(ev)
                    if ev["event_type"] in TERMINAL_EVENT_TYPES:
                        saw_terminal = True

                current_job = db.get_job(job_id)
                if saw_terminal or (current_job and current_job["status"] in TERMINAL_JOB_STATUSES):
                    return

                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    ev_id = int(ev["id"])
                    if ev_id <= last_id:
                        continue
                    last_id = ev_id
                    yield _format_sse_message(ev)
                    if ev["event_type"] in TERMINAL_EVENT_TYPES:
                        return
            finally:
                worker.unsubscribe(job_id, queue)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # --- Exports ---
    @app.get("/api/videos/{video_id}/export")
    async def export_video(
        video_id: int,
        format: str = Query(default="srt"),
        lan: Optional[str] = Query(default=None, max_length=64),
    ) -> Response:
        fmt = format.strip().lower()
        if fmt not in VALID_SINGLE_FORMATS:
            raise HTTPException(status_code=400, detail=f"不支持的导出格式：{fmt}")

        video = db.get_video_detail(video_id)
        if video is None:
            raise HTTPException(status_code=404, detail="未找到该视频记录")
        tracks = video.get("tracks") or []
        track = _select_track(tracks, lan)
        if track is None:
            raise HTTPException(status_code=404, detail="该视频没有匹配的可用字幕轨")

        is_multi_page = bool(video.get("part_title"))
        content = _render_track_content(fmt, video, track, is_multi_page=is_multi_page)
        filename = build_export_filename(
            int(video.get("order_index") or 1),
            str(video.get("video_title") or ""),
            str(video.get("part_title") or ""),
            str(video.get("bvid") or f"av{video.get('aid') or ''}"),
            str(track.get("lan") or "sub"),
            fmt,
            is_multi_page=is_multi_page,
        )
        return Response(
            content=content.encode("utf-8"),
            media_type=FORMAT_MEDIA_TYPES[fmt],
            headers={"Content-Disposition": _content_disposition_attachment(filename)},
        )

    @app.get("/api/collections/{collection_id}/export.zip")
    async def export_collection_zip(
        collection_id: int,
        format: str = Query(default="md"),
        lan: Optional[str] = Query(default=None, max_length=64),
    ) -> StreamingResponse:
        fmt = format.strip().lower()
        if fmt not in VALID_ZIP_FORMATS:
            raise HTTPException(status_code=400, detail=f"不支持的 ZIP 导出格式：{fmt}")

        col = db.get_collection_detail(collection_id)
        if col is None:
            raise HTTPException(status_code=404, detail="未找到该合集记录")
        videos = db.get_videos_with_subtitles_for_collection(collection_id)
        target_formats: Tuple[str, ...] = VALID_SINGLE_FORMATS if fmt == "all" else (fmt,)

        spool = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)
        used_paths: set[str] = set()
        index_rows: List[Dict[str, Any]] = []

        def _unique_arcname(name: str) -> str:
            candidate = name
            if candidate not in used_paths:
                used_paths.add(candidate)
                return candidate
            if "." in name:
                stem, ext = name.rsplit(".", 1)
                idx = 2
                while f"{stem}-{idx}.{ext}" in used_paths:
                    idx += 1
                candidate = f"{stem}-{idx}.{ext}"
            else:
                idx = 2
                while f"{name}-{idx}" in used_paths:
                    idx += 1
                candidate = f"{name}-{idx}"
            used_paths.add(candidate)
            return candidate

        is_multi_page_col = col.get("source_type") == "video" and len(videos) > 1
        with zipfile.ZipFile(spool, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for video in videos:
                tracks = video.get("tracks") or []
                chosen = _select_track(tracks, lan)
                if chosen is None and tracks and not lan:
                    chosen = tracks[0]

                export_files: List[str] = []
                track_summary = "-"
                if chosen is not None:
                    kind = "AI" if chosen.get("is_ai") else "人工/官方"
                    track_summary = f"{chosen.get('lan_doc') or chosen.get('lan')} ({kind})"
                    for f in target_formats:
                        raw_fname = build_export_filename(
                            int(video.get("order_index") or 1),
                            str(video.get("video_title") or ""),
                            str(video.get("part_title") or ""),
                            str(video.get("bvid") or f"av{video.get('aid') or ''}"),
                            str(chosen.get("lan") or "sub"),
                            f,
                            is_multi_page=is_multi_page_col or bool(video.get("part_title")),
                        )
                        arcname = f"{f}/{raw_fname}" if fmt == "all" else raw_fname
                        arcname = _unique_arcname(arcname)
                        text = _render_track_content(
                            f,
                            video,
                            chosen,
                            is_multi_page=is_multi_page_col or bool(video.get("part_title")),
                        )
                        zf.writestr(arcname, text.encode("utf-8"))
                        export_files.append(arcname)

                display_title = str(video.get("video_title") or "")
                if video.get("part_title") and video["part_title"] != display_title:
                    display_title = f"{display_title} - {video['part_title']}"
                index_rows.append(
                    {
                        "order_index": int(video.get("order_index") or 0),
                        "display_title": display_title,
                        "bvid": video.get("bvid") or "",
                        "aid": video.get("aid"),
                        "duration_sec": int(video.get("duration_sec") or 0),
                        "status": str(video.get("status") or "pending"),
                        "track_summary": track_summary,
                        "export_files": export_files,
                    }
                )

            index_md = render_index_markdown(col, index_rows)
            zf.writestr("00-index.md", index_md.encode("utf-8"))

        spool.seek(0)
        zip_base = sanitize_filename(str(col.get("title") or "bilibili-subtitles"), max_len=60, fallback="subtitles")
        zip_name = f"{zip_base}-{fmt}.zip"

        def iter_zip() -> Any:
            try:
                while True:
                    chunk = spool.read(65536)
                    if not chunk:
                        break
                    yield chunk
            finally:
                spool.close()

        return StreamingResponse(
            iter_zip(),
            media_type="application/zip",
            headers={"Content-Disposition": _content_disposition_attachment(zip_name)},
        )

    # --- Static Frontend ---
    static_dir = cfg.static_dir
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

        @app.get("/", include_in_schema=False)
        async def serve_index() -> FileResponse:
            return FileResponse(str(static_dir / "index.html"))

    return app


app = create_app()
