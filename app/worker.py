"""Serial background subtitle fetch queue with jitter, auth/rate-limit pausing, and SSE broadcast."""

from __future__ import annotations

import asyncio
import random
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

from .bilibili.client import AuthRequiredError, BilibiliClient, BiliError, RateLimitError
from .bilibili.ytdlp_fallback import fetch_subtitles_via_ytdlp
from .config import Settings, get_effective_cookie
from .core.cookie_parser import redact_secrets
from .db import Database

FallbackFetcher = Callable[..., Awaitable[List[Dict[str, Any]]]]


class JobWorker:
    """Single-concurrency async worker managing subtitle extraction jobs and SSE streams."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        client: BilibiliClient,
        *,
        fallback_fetcher: Optional[FallbackFetcher] = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.client = client
        self._fallback_fetcher = fallback_fetcher or fetch_subtitles_via_ytdlp

        self._queue: asyncio.Queue[int] = asyncio.Queue()
        self._runner_task: Optional[asyncio.Task[None]] = None
        self._cancel_flags: Dict[int, asyncio.Event] = {}
        self._subscribers: Dict[int, Set[asyncio.Queue[Dict[str, Any]]]] = {}
        self._active_job_id: Optional[int] = None

    def start(self) -> None:
        if self._runner_task is None or self._runner_task.done():
            self._runner_task = asyncio.create_task(self._loop(), name="bili-sub-worker")

    async def stop(self) -> None:
        for ev in self._cancel_flags.values():
            ev.set()
        if self._runner_task is not None and not self._runner_task.done():
            self._runner_task.cancel()
            try:
                await self._runner_task
            except asyncio.CancelledError:
                pass
        self._runner_task = None

    def enqueue(self, job_id: int) -> None:
        self._cancel_flags[job_id] = asyncio.Event()
        self._queue.put_nowait(job_id)

    def cancel(self, job_id: int) -> bool:
        job = self.db.get_job(job_id)
        if not job:
            return False
        ev = self._cancel_flags.setdefault(job_id, asyncio.Event())
        ev.set()
        if job["status"] == "queued" and self._active_job_id != job_id:
            updated = self.db.update_job(job_id, status="cancelled", last_error="用户已取消任务")
            self._emit(job_id, "cancelled", {"job": updated})
        return True

    def subscribe(self, job_id: int) -> asyncio.Queue[Dict[str, Any]]:
        q: asyncio.Queue[Dict[str, Any]] = asyncio.Queue()
        self._subscribers.setdefault(job_id, set()).add(q)
        return q

    def unsubscribe(self, job_id: int, q: asyncio.Queue[Dict[str, Any]]) -> None:
        subs = self._subscribers.get(job_id)
        if subs is not None:
            subs.discard(q)
            if not subs:
                self._subscribers.pop(job_id, None)

    def _emit(self, job_id: int, event_type: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        ev = self.db.append_job_event(job_id, event_type, payload)
        subs = self._subscribers.get(job_id)
        if subs:
            for q in list(subs):
                try:
                    q.put_nowait(ev)
                except asyncio.QueueFull:
                    pass
        return ev

    async def _loop(self) -> None:
        while True:
            job_id = await self._queue.get()
            try:
                await self._run_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # Defensive safeguard so worker loop never dies
                safe_err = redact_secrets(str(exc))
                job = self.db.update_job(job_id, status="failed", last_error=f"任务执行异常: {safe_err}")
                self._emit(job_id, "failed", {"job": job, "error": safe_err})
            finally:
                self._active_job_id = None
                self._cancel_flags.pop(job_id, None)
                self._queue.task_done()

    async def _sleep_with_cancel(self, delay: float, cancel_ev: asyncio.Event) -> bool:
        """Sleep up to ``delay`` seconds; returns True if cancelled early."""
        if delay <= 0:
            return cancel_ev.is_set()
        try:
            await asyncio.wait_for(cancel_ev.wait(), timeout=delay)
            return True
        except asyncio.TimeoutError:
            return False

    async def _run_job(self, job_id: int) -> None:
        job = self.db.get_job(job_id)
        if not job or job["status"] == "cancelled":
            return

        cancel_ev = self._cancel_flags.setdefault(job_id, asyncio.Event())
        if cancel_ev.is_set():
            updated = self.db.update_job(job_id, status="cancelled", last_error="用户已取消任务")
            self._emit(job_id, "cancelled", {"job": updated})
            return

        self._active_job_id = job_id
        video_ids: List[int] = [int(v) for v in (job.get("video_ids") or [])]
        done = 0
        success = 0
        no_sub = 0
        failed = 0

        updated = self.db.update_job(job_id, status="running", last_error="")
        self._emit(job_id, "started", {"job": updated, "total": len(video_ids)})

        for idx, video_id in enumerate(video_ids):
            if cancel_ev.is_set():
                updated = self.db.update_job(
                    job_id,
                    status="cancelled",
                    done_count=done,
                    success_count=success,
                    no_subtitle_count=no_sub,
                    failed_count=failed,
                    last_error="用户已取消任务",
                )
                self._emit(job_id, "cancelled", {"job": updated})
                return

            video = self.db.get_video_row(video_id)
            if video is None:
                done += 1
                failed += 1
                continue

            self._emit(
                job_id,
                "item_started",
                {
                    "video_id": video_id,
                    "order_index": int(video["order_index"]),
                    "bvid": video["bvid"],
                    "title": video["part_title"] or video["video_title"],
                    "progress": done,
                    "total": len(video_ids),
                },
            )

            try:
                api_error: Optional[BiliError] = None
                resolved_cid: Optional[int] = None
                tracks: List[Dict[str, Any]] = []
                try:
                    tracks, resolved_cid = await self.client.fetch_video_subtitles(
                        bvid=str(video.get("bvid") or ""),
                        aid=video.get("aid"),
                        cid=video.get("cid"),
                    )
                except (AuthRequiredError, RateLimitError):
                    raise
                except BiliError as exc:
                    api_error = exc

                if resolved_cid and int(resolved_cid) != int(video.get("cid") or 0):
                    self.db.update_video_cid(video_id, int(resolved_cid))

                # Optional yt-dlp fallback ONLY when native API returned empty or non-risk structural error
                if not tracks and self.settings.enable_ytdlp_fallback:
                    try:
                        tracks = await self._fallback_fetcher(
                            bvid=str(video.get("bvid") or ""),
                            aid=video.get("aid"),
                            page_num=int(video.get("page_num") or 1),
                            cookie_provider=lambda: get_effective_cookie(self.settings),
                        )
                    except (AuthRequiredError, RateLimitError):
                        raise
                    except BiliError:
                        tracks = []

                if not tracks and api_error is not None:
                    raise api_error

                if tracks:
                    default_track_id = self.db.save_video_subtitles(video_id, tracks)
                    done += 1
                    success += 1
                    status = "fetched"
                    track_lans = [t["lan"] for t in tracks]
                    msg = f"已获取 {len(tracks)} 条轨道"
                else:
                    self.db.mark_video_status(video_id, "no_subtitle", "")
                    default_track_id = None
                    done += 1
                    no_sub += 1
                    status = "no_subtitle"
                    track_lans = []
                    msg = "无可用字幕"

                updated = self.db.update_job(
                    job_id,
                    done_count=done,
                    success_count=success,
                    no_subtitle_count=no_sub,
                    failed_count=failed,
                )
                self._emit(
                    job_id,
                    "item_done",
                    {
                        "video_id": video_id,
                        "order_index": int(video["order_index"]),
                        "bvid": video["bvid"],
                        "status": status,
                        "track_count": len(tracks),
                        "track_lans": track_lans,
                        "selected_track_id": default_track_id,
                        "message": msg,
                        "job": updated,
                    },
                )

            except AuthRequiredError as exc:
                safe_err = redact_secrets(str(exc))
                self.db.mark_video_status(video_id, "failed", safe_err)
                failed += 1
                updated = self.db.update_job(
                    job_id,
                    status="paused_auth",
                    done_count=done,
                    success_count=success,
                    no_subtitle_count=no_sub,
                    failed_count=failed,
                    last_error=safe_err,
                )
                self._emit(
                    job_id,
                    "auth_required",
                    {"video_id": video_id, "error": safe_err, "job": updated},
                )
                return

            except RateLimitError as exc:
                safe_err = redact_secrets(str(exc))
                self.db.mark_video_status(video_id, "failed", safe_err)
                failed += 1
                updated = self.db.update_job(
                    job_id,
                    status="paused_rate_limit",
                    done_count=done,
                    success_count=success,
                    no_subtitle_count=no_sub,
                    failed_count=failed,
                    last_error=safe_err,
                )
                self._emit(
                    job_id,
                    "rate_limited",
                    {"video_id": video_id, "error": safe_err, "job": updated},
                )
                return

            except BiliError as exc:
                safe_err = redact_secrets(str(exc))
                self.db.mark_video_status(video_id, "failed", safe_err)
                done += 1
                failed += 1
                updated = self.db.update_job(
                    job_id,
                    done_count=done,
                    success_count=success,
                    no_subtitle_count=no_sub,
                    failed_count=failed,
                    last_error=safe_err,
                )
                self._emit(
                    job_id,
                    "item_done",
                    {
                        "video_id": video_id,
                        "order_index": int(video["order_index"]),
                        "bvid": video["bvid"],
                        "status": "failed",
                        "track_count": 0,
                        "track_lans": [],
                        "error": safe_err,
                        "job": updated,
                    },
                )

            if idx + 1 < len(video_ids):
                delay = random.uniform(self.settings.min_delay_sec, self.settings.max_delay_sec)
                cancelled = await self._sleep_with_cancel(delay, cancel_ev)
                if cancelled:
                    updated = self.db.update_job(
                        job_id,
                        status="cancelled",
                        done_count=done,
                        success_count=success,
                        no_subtitle_count=no_sub,
                        failed_count=failed,
                        last_error="用户已取消任务",
                    )
                    self._emit(job_id, "cancelled", {"job": updated})
                    return

        updated = self.db.update_job(
            job_id,
            status="completed",
            done_count=done,
            success_count=success,
            no_subtitle_count=no_sub,
            failed_count=failed,
            last_error="",
        )
        self._emit(job_id, "completed", {"job": updated})
