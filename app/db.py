"""SQLite WAL persistence layer for collections, videos, subtitles, jobs, and SSE events."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Generator, Iterable, List, Optional, Sequence

from .config import ensure_private_dir
from .core.subtitle_format import (
    cues_to_plain_text,
    make_snippet,
    normalize_cues,
    select_default_track_index,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS collections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL,
    source_url TEXT NOT NULL,
    title TEXT NOT NULL,
    owner_mid INTEGER,
    owner_name TEXT NOT NULL DEFAULT '',
    external_id TEXT NOT NULL DEFAULT '',
    total_videos INTEGER NOT NULL DEFAULT 0,
    season_info_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collection_id INTEGER NOT NULL,
    order_index INTEGER NOT NULL,
    bvid TEXT NOT NULL DEFAULT '',
    aid INTEGER,
    cid INTEGER,
    page_num INTEGER NOT NULL DEFAULT 1,
    part_title TEXT NOT NULL DEFAULT '',
    video_title TEXT NOT NULL DEFAULT '',
    duration_sec INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    error_message TEXT NOT NULL DEFAULT '',
    selected_track_id INTEGER,
    fetched_at TEXT,
    UNIQUE(collection_id, bvid, cid),
    FOREIGN KEY (collection_id) REFERENCES collections(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS subtitles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id INTEGER NOT NULL,
    lan TEXT NOT NULL,
    lan_doc TEXT NOT NULL DEFAULT '',
    is_ai INTEGER NOT NULL DEFAULT 0,
    is_default INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'api',
    body_json TEXT NOT NULL,
    plain_text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(video_id, lan),
    FOREIGN KEY (video_id) REFERENCES videos(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collection_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    video_ids_json TEXT NOT NULL DEFAULT '[]',
    total_count INTEGER NOT NULL DEFAULT 0,
    done_count INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    no_subtitle_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (collection_id) REFERENCES collections(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_collections_source ON collections(source_type, external_id);
CREATE INDEX IF NOT EXISTS idx_videos_collection ON videos(collection_id, order_index);
CREATE INDEX IF NOT EXISTS idx_subtitles_video ON subtitles(video_id);
CREATE INDEX IF NOT EXISTS idx_jobs_collection ON jobs(collection_id, id);
CREATE INDEX IF NOT EXISTS idx_job_events_job ON job_events(job_id, id);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _tighten_db_perms(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        target = Path(f"{db_path}{suffix}")
        if target.exists():
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass


class Database:
    """Thin SQLite WAL wrapper."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def connect(self) -> Generator[sqlite3.Connection, None, None]:
        ensure_private_dir(self.db_path.parent)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=10000;")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
            _tighten_db_perms(self.db_path)

    def init(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
        # Mark any jobs left running from an abrupt shutdown as cancelled
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = 'cancelled',
                    last_error = CASE WHEN last_error = '' THEN '服务重启，任务已中止，可重新发起抓取' ELSE last_error END,
                    updated_at = ?
                WHERE status IN ('queued', 'running')
                """,
                (utc_now_iso(),),
            )

    def upsert_collection_with_videos(
        self,
        *,
        source_type: str,
        source_url: str,
        title: str,
        owner_mid: Optional[int],
        owner_name: str,
        external_id: str,
        videos: Sequence[Dict[str, Any]],
        season_info: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Create or update a collection and sync its videos while preserving fetched subtitles."""
        now = utc_now_iso()
        season_json = json.dumps(season_info, ensure_ascii=False) if season_info else None
        with self.connect() as conn:
            existing = None
            if external_id:
                existing = conn.execute(
                    "SELECT id FROM collections WHERE source_type = ? AND external_id = ? ORDER BY id DESC LIMIT 1",
                    (source_type, external_id),
                ).fetchone()

            if existing is not None:
                collection_id = int(existing["id"])
                conn.execute(
                    """
                    UPDATE collections
                    SET source_url = ?, title = ?, owner_mid = ?, owner_name = ?,
                        total_videos = ?, season_info_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        source_url,
                        title,
                        owner_mid,
                        owner_name,
                        len(videos),
                        season_json,
                        now,
                        collection_id,
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO collections
                        (source_type, source_url, title, owner_mid, owner_name, external_id,
                         total_videos, season_info_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source_type,
                        source_url,
                        title,
                        owner_mid,
                        owner_name,
                        external_id,
                        len(videos),
                        season_json,
                        now,
                        now,
                    ),
                )
                collection_id = int(cur.lastrowid)

            for idx, v in enumerate(videos, start=1):
                bvid = str(v.get("bvid") or "")
                aid = v.get("aid")
                cid_raw = v.get("cid")
                cid = int(cid_raw) if cid_raw not in (None, "") else 0
                page_num = max(1, int(v.get("page_num") or 1))
                part_title = str(v.get("part_title") or "")
                video_title = str(v.get("video_title") or part_title or bvid or f"Video {idx}")
                duration_sec = max(0, int(v.get("duration_sec") or 0))
                order_index = int(v.get("order_index") or idx)

                existing_vid = conn.execute(
                    "SELECT id FROM videos WHERE collection_id = ? AND bvid = ? AND cid = ?",
                    (collection_id, bvid, cid),
                ).fetchone()
                # Also match an earlier row where cid was placeholder 0 and we now know real cid
                if existing_vid is None and bvid and cid > 0:
                    existing_vid = conn.execute(
                        "SELECT id FROM videos WHERE collection_id = ? AND bvid = ? AND (cid = 0 OR cid IS NULL) AND page_num = ?",
                        (collection_id, bvid, page_num),
                    ).fetchone()

                if existing_vid is not None:
                    conn.execute(
                        """
                        UPDATE videos
                        SET order_index = ?, aid = COALESCE(?, aid), cid = ?,
                            page_num = ?, part_title = ?, video_title = ?, duration_sec = ?
                        WHERE id = ?
                        """,
                        (
                            order_index,
                            aid,
                            cid,
                            page_num,
                            part_title,
                            video_title,
                            duration_sec,
                            int(existing_vid["id"]),
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO videos
                            (collection_id, order_index, bvid, aid, cid, page_num,
                             part_title, video_title, duration_sec, status, error_message)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '')
                        """,
                        (
                            collection_id,
                            order_index,
                            bvid,
                            aid,
                            cid,
                            page_num,
                            part_title,
                            video_title,
                            duration_sec,
                        ),
                    )

            total = conn.execute(
                "SELECT COUNT(*) AS cnt FROM videos WHERE collection_id = ?",
                (collection_id,),
            ).fetchone()["cnt"]
            conn.execute(
                "UPDATE collections SET total_videos = ?, updated_at = ? WHERE id = ?",
                (int(total), now, collection_id),
            )
        return collection_id

    def list_collections(self, query: str = "") -> List[Dict[str, Any]]:
        q = (query or "").strip()
        sql = """
            SELECT
                c.*,
                COUNT(v.id) AS video_count,
                SUM(CASE WHEN v.status = 'fetched' THEN 1 ELSE 0 END) AS fetched_count,
                SUM(CASE WHEN v.status = 'no_subtitle' THEN 1 ELSE 0 END) AS no_subtitle_count,
                SUM(CASE WHEN v.status = 'failed' THEN 1 ELSE 0 END) AS failed_count,
                SUM(CASE WHEN v.status = 'pending' THEN 1 ELSE 0 END) AS pending_count
            FROM collections c
            LEFT JOIN videos v ON v.collection_id = c.id
        """
        params: List[Any] = []
        if q:
            like = f"%{q}%"
            sql += " WHERE c.title LIKE ? OR c.owner_name LIKE ? OR c.external_id LIKE ?"
            params.extend([like, like, like])
        sql += " GROUP BY c.id ORDER BY c.updated_at DESC, c.id DESC"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        result: List[Dict[str, Any]] = []
        for r in rows:
            item = self._collection_row_to_dict(r)
            item["stats"] = {
                "total": int(r["video_count"] or 0),
                "fetched": int(r["fetched_count"] or 0),
                "no_subtitle": int(r["no_subtitle_count"] or 0),
                "failed": int(r["failed_count"] or 0),
                "pending": int(r["pending_count"] or 0),
            }
            result.append(item)
        return result

    def get_collection_detail(self, collection_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            col_row = conn.execute(
                "SELECT * FROM collections WHERE id = ?",
                (collection_id,),
            ).fetchone()
            if col_row is None:
                return None
            vid_rows = conn.execute(
                "SELECT * FROM videos WHERE collection_id = ? ORDER BY order_index ASC, id ASC",
                (collection_id,),
            ).fetchall()
            track_rows = conn.execute(
                """
                SELECT s.id, s.video_id, s.lan, s.lan_doc, s.is_ai, s.is_default, s.source
                FROM subtitles s
                JOIN videos v ON v.id = s.video_id
                WHERE v.collection_id = ?
                ORDER BY s.is_default DESC, s.id ASC
                """,
                (collection_id,),
            ).fetchall()
            latest_job = conn.execute(
                "SELECT * FROM jobs WHERE collection_id = ? ORDER BY id DESC LIMIT 1",
                (collection_id,),
            ).fetchone()

        tracks_by_vid: Dict[int, List[Dict[str, Any]]] = {}
        for tr in track_rows:
            tracks_by_vid.setdefault(int(tr["video_id"]), []).append(
                {
                    "id": int(tr["id"]),
                    "lan": tr["lan"],
                    "lan_doc": tr["lan_doc"],
                    "is_ai": bool(tr["is_ai"]),
                    "is_default": bool(tr["is_default"]),
                    "source": tr["source"],
                }
            )

        videos: List[Dict[str, Any]] = []
        counts = {"fetched": 0, "no_subtitle": 0, "failed": 0, "pending": 0, "skipped": 0}
        for vr in vid_rows:
            st = str(vr["status"] or "pending")
            counts[st] = counts.get(st, 0) + 1
            vid_id = int(vr["id"])
            videos.append(
                {
                    "id": vid_id,
                    "collection_id": int(vr["collection_id"]),
                    "order_index": int(vr["order_index"]),
                    "bvid": vr["bvid"],
                    "aid": vr["aid"],
                    "cid": vr["cid"],
                    "page_num": int(vr["page_num"] or 1),
                    "part_title": vr["part_title"],
                    "video_title": vr["video_title"],
                    "duration_sec": int(vr["duration_sec"] or 0),
                    "status": st,
                    "error_message": vr["error_message"],
                    "selected_track_id": vr["selected_track_id"],
                    "fetched_at": vr["fetched_at"],
                    "tracks": tracks_by_vid.get(vid_id, []),
                }
            )

        col = self._collection_row_to_dict(col_row)
        col["stats"] = {"total": len(videos), **counts}
        col["videos"] = videos
        col["latest_job"] = self._job_row_to_dict(latest_job) if latest_job else None
        return col

    def delete_collection(self, collection_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM collections WHERE id = ?", (collection_id,))
            return cur.rowcount > 0

    def get_video_row(self, video_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT v.*, c.source_type, c.source_url AS collection_url, c.title AS collection_title
                FROM videos v
                JOIN collections c ON c.id = v.collection_id
                WHERE v.id = ?
                """,
                (video_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_video_detail(self, video_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            vr = conn.execute(
                """
                SELECT v.*, c.source_url AS collection_url, c.title AS collection_title, c.source_type
                FROM videos v
                JOIN collections c ON c.id = v.collection_id
                WHERE v.id = ?
                """,
                (video_id,),
            ).fetchone()
            if vr is None:
                return None
            subs = conn.execute(
                "SELECT * FROM subtitles WHERE video_id = ? ORDER BY is_default DESC, id ASC",
                (video_id,),
            ).fetchall()

        tracks: List[Dict[str, Any]] = []
        for sr in subs:
            try:
                body = json.loads(sr["body_json"])
            except ValueError:
                body = []
            tracks.append(
                {
                    "id": int(sr["id"]),
                    "lan": sr["lan"],
                    "lan_doc": sr["lan_doc"],
                    "is_ai": bool(sr["is_ai"]),
                    "is_default": bool(sr["is_default"]),
                    "source": sr["source"],
                    "cue_count": len(body),
                    "body": body,
                    "plain_text": sr["plain_text"],
                    "created_at": sr["created_at"],
                }
            )

        return {
            "id": int(vr["id"]),
            "collection_id": int(vr["collection_id"]),
            "collection_title": vr["collection_title"],
            "source_type": vr["source_type"],
            "order_index": int(vr["order_index"]),
            "bvid": vr["bvid"],
            "aid": vr["aid"],
            "cid": vr["cid"],
            "page_num": int(vr["page_num"] or 1),
            "part_title": vr["part_title"],
            "video_title": vr["video_title"],
            "duration_sec": int(vr["duration_sec"] or 0),
            "status": vr["status"],
            "error_message": vr["error_message"],
            "selected_track_id": vr["selected_track_id"],
            "fetched_at": vr["fetched_at"],
            "tracks": tracks,
        }

    def get_videos_with_subtitles_for_collection(self, collection_id: int) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            vids = conn.execute(
                "SELECT * FROM videos WHERE collection_id = ? ORDER BY order_index ASC, id ASC",
                (collection_id,),
            ).fetchall()
            subs = conn.execute(
                """
                SELECT s.*
                FROM subtitles s
                JOIN videos v ON v.id = s.video_id
                WHERE v.collection_id = ?
                ORDER BY s.is_default DESC, s.id ASC
                """,
                (collection_id,),
            ).fetchall()

        subs_by_vid: Dict[int, List[Dict[str, Any]]] = {}
        for sr in subs:
            try:
                body = json.loads(sr["body_json"])
            except ValueError:
                body = []
            subs_by_vid.setdefault(int(sr["video_id"]), []).append(
                {
                    "id": int(sr["id"]),
                    "lan": sr["lan"],
                    "lan_doc": sr["lan_doc"],
                    "is_ai": bool(sr["is_ai"]),
                    "is_default": bool(sr["is_default"]),
                    "source": sr["source"],
                    "body": body,
                    "plain_text": sr["plain_text"],
                }
            )

        out: List[Dict[str, Any]] = []
        for vr in vids:
            item = dict(vr)
            item["tracks"] = subs_by_vid.get(int(vr["id"]), [])
            out.append(item)
        return out

    def update_video_cid(self, video_id: int, cid: int, aid: Optional[int] = None) -> None:
        with self.connect() as conn:
            # Avoid UNIQUE(collection_id, bvid, cid) conflict if duplicate already resolved
            row = conn.execute(
                "SELECT collection_id, bvid FROM videos WHERE id = ?", (video_id,)
            ).fetchone()
            if row is None:
                return
            clash = conn.execute(
                "SELECT id FROM videos WHERE collection_id = ? AND bvid = ? AND cid = ? AND id != ?",
                (row["collection_id"], row["bvid"], cid, video_id),
            ).fetchone()
            if clash is not None:
                return
            conn.execute(
                "UPDATE videos SET cid = ?, aid = COALESCE(?, aid) WHERE id = ?",
                (int(cid), aid, video_id),
            )

    def save_video_subtitles(
        self,
        video_id: int,
        tracks: Sequence[Dict[str, Any]],
    ) -> Optional[int]:
        """Store all fetched subtitle tracks for a video, mark default best track, set fetched."""
        now = utc_now_iso()
        if not tracks:
            self.mark_video_status(video_id, "no_subtitle", "")
            return None

        default_idx = select_default_track_index(tracks)
        default_track_id: Optional[int] = None
        with self.connect() as conn:
            conn.execute("DELETE FROM subtitles WHERE video_id = ?", (video_id,))
            seen_lans: set[str] = set()
            for idx, tr in enumerate(tracks):
                lan = str(tr.get("lan") or f"track-{idx + 1}").strip()
                if lan in seen_lans:
                    suffix = 2
                    while f"{lan}-{suffix}" in seen_lans:
                        suffix += 1
                    lan = f"{lan}-{suffix}"
                seen_lans.add(lan)

                cues = normalize_cues(tr.get("body") or [])
                plain = cues_to_plain_text(cues)
                is_default = 1 if idx == default_idx else 0
                cur = conn.execute(
                    """
                    INSERT INTO subtitles
                        (video_id, lan, lan_doc, is_ai, is_default, source, body_json, plain_text, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        video_id,
                        lan,
                        str(tr.get("lan_doc") or lan),
                        1 if tr.get("is_ai") else 0,
                        is_default,
                        str(tr.get("source") or "api"),
                        json.dumps(cues, ensure_ascii=False),
                        plain,
                        now,
                    ),
                )
                if is_default:
                    default_track_id = int(cur.lastrowid)

            conn.execute(
                """
                UPDATE videos
                SET status = 'fetched', error_message = '', selected_track_id = ?, fetched_at = ?
                WHERE id = ?
                """,
                (default_track_id, now, video_id),
            )
        return default_track_id

    def mark_video_status(self, video_id: int, status: str, error_message: str = "") -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                "UPDATE videos SET status = ?, error_message = ?, fetched_at = ? WHERE id = ?",
                (status, error_message[:500], now, video_id),
            )

    def filter_collection_video_ids(
        self,
        collection_id: int,
        requested_ids: Optional[Sequence[int]] = None,
        *,
        only_failed: bool = False,
    ) -> List[int]:
        with self.connect() as conn:
            if only_failed:
                rows = conn.execute(
                    """
                    SELECT id FROM videos
                    WHERE collection_id = ? AND status IN ('failed', 'pending')
                    ORDER BY order_index ASC, id ASC
                    """,
                    (collection_id,),
                ).fetchall()
                return [int(r["id"]) for r in rows]
            if requested_ids:
                unique_ids = list(dict.fromkeys(int(i) for i in requested_ids))
                placeholders = ",".join("?" for _ in unique_ids)
                rows = conn.execute(
                    f"""
                    SELECT id FROM videos
                    WHERE collection_id = ? AND id IN ({placeholders})
                    ORDER BY order_index ASC, id ASC
                    """,
                    [collection_id, *unique_ids],
                ).fetchall()
                return [int(r["id"]) for r in rows]
            rows = conn.execute(
                "SELECT id FROM videos WHERE collection_id = ? ORDER BY order_index ASC, id ASC",
                (collection_id,),
            ).fetchall()
            return [int(r["id"]) for r in rows]

    def create_job(self, collection_id: int, video_ids: Sequence[int]) -> Dict[str, Any]:
        now = utc_now_iso()
        ids = [int(i) for i in video_ids]
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO jobs
                    (collection_id, status, video_ids_json, total_count, created_at, updated_at)
                VALUES (?, 'queued', ?, ?, ?, ?)
                """,
                (collection_id, json.dumps(ids), len(ids), now, now),
            )
            job_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._job_row_to_dict(row)

    def get_job(self, job_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._job_row_to_dict(row) if row else None

    def update_job(self, job_id: int, **fields: Any) -> Optional[Dict[str, Any]]:
        allowed = {
            "status",
            "done_count",
            "success_count",
            "no_subtitle_count",
            "failed_count",
            "last_error",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        updates["updated_at"] = utc_now_iso()
        if "last_error" in updates and updates["last_error"] is not None:
            updates["last_error"] = str(updates["last_error"])[:500]
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [job_id]
        with self.connect() as conn:
            conn.execute(f"UPDATE jobs SET {set_clause} WHERE id = ?", params)
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._job_row_to_dict(row) if row else None

    def append_job_event(self, job_id: int, event_type: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        now = utc_now_iso()
        payload_json = json.dumps(payload, ensure_ascii=False)
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO job_events (job_id, event_type, payload_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (job_id, event_type, payload_json, now),
            )
            event_id = int(cur.lastrowid)
        return {
            "id": event_id,
            "job_id": job_id,
            "event_type": event_type,
            "payload": payload,
            "created_at": now,
        }

    def list_job_events(self, job_id: int, after_id: int = 0) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM job_events
                WHERE job_id = ? AND id > ?
                ORDER BY id ASC
                """,
                (job_id, int(after_id)),
            ).fetchall()
        events: List[Dict[str, Any]] = []
        for r in rows:
            try:
                payload = json.loads(r["payload_json"])
            except ValueError:
                payload = {}
            events.append(
                {
                    "id": int(r["id"]),
                    "job_id": int(r["job_id"]),
                    "event_type": r["event_type"],
                    "payload": payload,
                    "created_at": r["created_at"],
                }
            )
        return events

    def search(self, query: str, limit: int = 50) -> List[Dict[str, Any]]:
        q = (query or "").strip()
        if not q:
            return []
        like = f"%{q}%"
        safe_limit = max(1, min(200, int(limit)))
        with self.connect() as conn:
            # First search matching subtitles
            sub_rows = conn.execute(
                """
                SELECT
                    s.video_id, s.lan, s.lan_doc, s.is_ai, s.plain_text,
                    v.collection_id, v.order_index, v.bvid, v.video_title, v.part_title, v.status,
                    c.title AS collection_title
                FROM subtitles s
                JOIN videos v ON v.id = s.video_id
                JOIN collections c ON c.id = v.collection_id
                WHERE s.plain_text LIKE ?
                ORDER BY s.is_default DESC, v.id DESC
                LIMIT ?
                """,
                (like, safe_limit),
            ).fetchall()

            seen_video_ids: set[int] = set()
            results: List[Dict[str, Any]] = []
            for r in sub_rows:
                vid_id = int(r["video_id"])
                seen_video_ids.add(vid_id)
                results.append(
                    {
                        "match_type": "subtitle",
                        "collection_id": int(r["collection_id"]),
                        "collection_title": r["collection_title"],
                        "video_id": vid_id,
                        "order_index": int(r["order_index"]),
                        "bvid": r["bvid"],
                        "video_title": r["video_title"],
                        "part_title": r["part_title"],
                        "status": r["status"],
                        "lan": r["lan"],
                        "lan_doc": r["lan_doc"],
                        "is_ai": bool(r["is_ai"]),
                        "snippet": make_snippet(r["plain_text"], q),
                    }
                )

            if len(results) < safe_limit:
                remain = safe_limit - len(results)
                vid_rows = conn.execute(
                    """
                    SELECT
                        v.id AS video_id, v.collection_id, v.order_index, v.bvid,
                        v.video_title, v.part_title, v.status,
                        c.title AS collection_title
                    FROM videos v
                    JOIN collections c ON c.id = v.collection_id
                    WHERE v.video_title LIKE ? OR v.part_title LIKE ? OR v.bvid LIKE ? OR c.title LIKE ?
                    ORDER BY v.id DESC
                    LIMIT ?
                    """,
                    (like, like, like, like, remain + len(seen_video_ids)),
                ).fetchall()
                for r in vid_rows:
                    vid_id = int(r["video_id"])
                    if vid_id in seen_video_ids:
                        continue
                    seen_video_ids.add(vid_id)
                    results.append(
                        {
                            "match_type": "title",
                            "collection_id": int(r["collection_id"]),
                            "collection_title": r["collection_title"],
                            "video_id": vid_id,
                            "order_index": int(r["order_index"]),
                            "bvid": r["bvid"],
                            "video_title": r["video_title"],
                            "part_title": r["part_title"],
                            "status": r["status"],
                            "lan": "",
                            "lan_doc": "",
                            "is_ai": False,
                            "snippet": r["part_title"] or r["video_title"],
                        }
                    )
                    if len(results) >= safe_limit:
                        break
        return results

    @staticmethod
    def _collection_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        season_info = None
        raw_si = row["season_info_json"]
        if raw_si:
            try:
                season_info = json.loads(raw_si)
            except ValueError:
                season_info = None
        return {
            "id": int(row["id"]),
            "source_type": row["source_type"],
            "source_url": row["source_url"],
            "title": row["title"],
            "owner_mid": row["owner_mid"],
            "owner_name": row["owner_name"],
            "external_id": row["external_id"],
            "total_videos": int(row["total_videos"] or 0),
            "season_info": season_info,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _job_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        try:
            video_ids = json.loads(row["video_ids_json"] or "[]")
        except ValueError:
            video_ids = []
        return {
            "id": int(row["id"]),
            "collection_id": int(row["collection_id"]),
            "status": row["status"],
            "video_ids": video_ids,
            "total_count": int(row["total_count"] or 0),
            "done_count": int(row["done_count"] or 0),
            "success_count": int(row["success_count"] or 0),
            "no_subtitle_count": int(row["no_subtitle_count"] or 0),
            "failed_count": int(row["failed_count"] or 0),
            "last_error": row["last_error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
