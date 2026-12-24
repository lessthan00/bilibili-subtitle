"""End-to-end API tests with mocked Bilibili responses (no external network)."""

from __future__ import annotations

import io
import json
import os
import stat
import time
import zipfile
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from app.bilibili.client import BilibiliClient
from app.config import Settings, get_effective_cookie
from app.main import create_app

IMG_KEY = "7cd084941338484aae1ad9425b84077c"
SUB_KEY = "4932caff0ff746eab6f01bf08b70ac45"


def _make_settings(tmp_path: Path, *, enable_ytdlp: bool = False) -> Settings:
    data_dir = tmp_path / "data"
    return Settings(
        host="127.0.0.1",
        port=8960,
        data_dir=data_dir,
        db_path=data_dir / "test.db",
        cookie_file=data_dir / "bilibili_cookie.txt",
        static_dir=Path(__file__).resolve().parent.parent / "static",
        min_delay_sec=0.0,
        max_delay_sec=0.0,
        request_timeout_sec=5.0,
        enable_ytdlp_fallback=enable_ytdlp,
        wbi_cache_ttl_sec=3600.0,
        max_pages_per_collection=10,
        page_delay_sec=0.0,
    )


def _mock_transport(state: dict) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = request.url.path

        # Short link redirect test
        if request.url.host == "b23.tv":
            return httpx.Response(302, headers={"location": "https://www.bilibili.com/video/BV1xx411c7mD"})

        if path == "/x/web-interface/nav":
            cookie_hdr = request.headers.get("cookie", "")
            logged_in = "SESSDATA=" in cookie_hdr
            return httpx.Response(
                200,
                json={
                    "code": 0 if logged_in else -101,
                    "data": {
                        "isLogin": logged_in,
                        "mid": 999888 if logged_in else None,
                        "uname": "测试小号" if logged_in else "",
                        "wbi_img": {
                            "img_url": f"https://i0.hdslb.com/bfs/wbi/{IMG_KEY}.png",
                            "sub_url": f"https://i0.hdslb.com/bfs/wbi/{SUB_KEY}.png",
                        },
                    },
                },
            )

        if path == "/x/polymer/web-space/seasons_archives_list":
            assert "w_rid" in request.url.params and "wts" in request.url.params
            pn = int(request.url.params.get("page_num", "1"))
            if pn == 1:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "meta": {"name": "形式化方法入门合集", "total": 2},
                            "archives": [
                                {"bvid": "BV1aaa111111", "aid": 101, "title": "第1讲 概述", "duration": 180},
                                {"bvid": "BV1bbb222222", "aid": 102, "title": "第2讲 无字幕演示", "duration": 90},
                            ],
                            "page": {"num": 1, "size": 30, "total": 2},
                        },
                    },
                )
            return httpx.Response(200, json={"code": 0, "data": {"archives": [], "page": {"total": 2}}})

        if path == "/x/web-interface/view":
            bvid = request.url.params.get("bvid", "")
            if bvid == "BV1xx411c7mD":
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "bvid": "BV1xx411c7mD",
                            "aid": 170001,
                            "cid": 5001,
                            "title": "多P视频示例",
                            "duration": 300,
                            "owner": {"mid": 123456, "name": "演示UP"},
                            "pages": [
                                {"cid": 5001, "page": 1, "part": "开篇", "duration": 120},
                                {"cid": 5002, "page": 2, "part": "实战", "duration": 180},
                            ],
                            "ugc_season": {
                                "id": 78910,
                                "mid": 123456,
                                "title": "形式化方法入门合集",
                                "ep_count": 2,
                            },
                        },
                    },
                )
            if bvid == "BV1aaa111111":
                return httpx.Response(200, json={"code": 0, "data": {"bvid": bvid, "aid": 101, "cid": 6001}})
            if bvid == "BV1bbb222222":
                return httpx.Response(200, json={"code": 0, "data": {"bvid": bvid, "aid": 102, "cid": 6002}})

        if path == "/x/player/wbi/v2":
            assert "w_rid" in request.url.params
            if state.get("rate_limit"):
                return httpx.Response(412, text="Precondition Failed")
            cid = request.url.params.get("cid", "")
            if cid == "6001":
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "subtitle": {
                                "subtitles": [
                                    {
                                        "lan": "ai-zh",
                                        "lan_doc": "中文（自动生成）",
                                        "ai_type": 1,
                                        "subtitle_url": "//aisubtitle.hdslb.com/bfs/sub/101-ai-zh.json",
                                    },
                                    {
                                        "lan": "zh-CN",
                                        "lan_doc": "中文（简体）",
                                        "ai_type": 0,
                                        "subtitle_url": "//aisubtitle.hdslb.com/bfs/sub/101-zh.json",
                                    },
                                ]
                            }
                        },
                    },
                )
            return httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})

        if request.url.host == "aisubtitle.hdslb.com":
            # Ensure user cookie is NEVER forwarded to CDN
            assert "cookie" not in {k.lower() for k in request.headers.keys()}
            if "101-zh.json" in url:
                return httpx.Response(
                    200,
                    json={
                        "body": [
                            {"from": 0.0, "to": 2.0, "content": "你好，这是人工中文字幕"},
                            {"from": 2.0, "to": 4.5, "content": "包含关键字依赖类型系统"},
                        ]
                    },
                )
            if "101-ai-zh.json" in url:
                return httpx.Response(
                    200,
                    json={"body": [{"from": 0.0, "to": 2.0, "content": "AI识别结果"}]},
                )

        return httpx.Response(404, json={"code": -404, "message": f"unmocked {url}"})

    return httpx.MockTransport(handler)


def _wait_job_terminal(client: TestClient, job_id: int, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = client.get(f"/api/jobs/{job_id}").json()
        if data["status"] in ("completed", "cancelled", "paused_auth", "paused_rate_limit", "failed"):
            return data
        time.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not finish in time")


def test_full_flow_cookie_resolve_job_sse_search_zip(tmp_path: Path):
    cfg = _make_settings(tmp_path)
    state = {"rate_limit": False}
    bili = BilibiliClient(
        lambda: get_effective_cookie(cfg),
        transport=_mock_transport(state),
        page_delay_sec=0.0,
    )
    app = create_app(cfg, client=bili)

    secret = "SESSDATA_TOP_SECRET_VALUE_ABC123"
    with TestClient(app) as tc:
        # 1. Health & security headers
        hr = tc.get("/api/health")
        assert hr.status_code == 200
        assert hr.json()["status"] == "ok"
        assert hr.headers["x-content-type-options"] == "nosniff"
        assert "default-src 'self'" in hr.headers["content-security-policy"]

        # 2. Cookie upload (never echoed, stored 0600)
        cr = tc.post("/api/cookie", json={"cookie_text": f"SESSDATA={secret}; bili_jct=jct123"})
        assert cr.status_code == 200
        assert secret not in cr.text
        mode = stat.S_IMODE(os.stat(cfg.cookie_file).st_mode)
        assert mode == 0o600
        dir_mode = stat.S_IMODE(os.stat(cfg.data_dir).st_mode)
        assert dir_mode == 0o700

        st = tc.get("/api/cookie/status").json()
        assert st["configured"] is True
        assert st["has_sessdata"] is True
        assert secret not in json.dumps(st)

        # Verify login
        vr = tc.post("/api/cookie/verify").json()
        assert vr["is_login"] is True
        assert vr["uname_masked"] == "测**号"
        assert secret not in json.dumps(vr)

        # 3. Resolve short link -> multi-P video with ugc_season hint
        r_vid = tc.post("/api/resolve", json={"url": "https://b23.tv/demo123"})
        assert r_vid.status_code == 200
        v_col = r_vid.json()
        assert v_col["source_type"] == "video"
        assert len(v_col["videos"]) == 2
        assert v_col["season_info"]["season_id"] == 78910

        # 4. Expand season
        r_season = tc.post("/api/resolve", json={"url": v_col["season_info"]["season_url"]})
        assert r_season.status_code == 200
        s_col = r_season.json()
        assert s_col["source_type"] == "season"
        assert len(s_col["videos"]) == 2
        col_id = s_col["id"]
        vid1_id = s_col["videos"][0]["id"]
        vid2_id = s_col["videos"][1]["id"]

        # 5. Create job & verify SSE replay
        jr = tc.post("/api/jobs", json={"collection_id": col_id, "video_ids": [vid1_id, vid2_id]})
        assert jr.status_code == 201
        job_id = jr.json()["id"]
        done_job = _wait_job_terminal(tc, job_id)
        assert done_job["status"] == "completed"
        assert done_job["success_count"] == 1
        assert done_job["no_subtitle_count"] == 1

        sse_resp = tc.get(f"/api/jobs/{job_id}/events")
        assert sse_resp.status_code == 200
        assert "event: started" in sse_resp.text
        assert "event: item_done" in sse_resp.text
        assert "event: completed" in sse_resp.text

        # 6. Multi-track detail (default should be human zh-CN over ai-zh)
        v_detail = tc.get(f"/api/videos/{vid1_id}").json()
        assert len(v_detail["tracks"]) == 2
        assert v_detail["tracks"][0]["lan"] == "zh-CN"
        assert v_detail["tracks"][0]["is_default"] is True
        assert v_detail["tracks"][1]["lan"] == "ai-zh"

        # 7. Search full text
        sr = tc.get("/api/search", params={"q": "依赖类型"}).json()
        assert len(sr["items"]) == 1
        assert sr["items"][0]["video_id"] == vid1_id
        assert "依赖类型" in sr["items"][0]["snippet"]

        # 8. Single export
        exp_srt = tc.get(f"/api/videos/{vid1_id}/export", params={"format": "srt"})
        assert exp_srt.status_code == 200
        assert "00:00:00,000 --> 00:00:02,000" in exp_srt.text

        exp_ai_txt = tc.get(f"/api/videos/{vid1_id}/export", params={"format": "txt", "lan": "ai-zh"})
        assert exp_ai_txt.status_code == 200
        assert "AI识别结果" in exp_ai_txt.text

        # 9. Collection ZIP export with 00-index.md
        zip_resp = tc.get(f"/api/collections/{col_id}/export.zip", params={"format": "all"})
        assert zip_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
            names = zf.namelist()
            assert "00-index.md" in names
            assert any(n.startswith("srt/") and n.endswith(".srt") for n in names)
            assert any(n.startswith("md/") and n.endswith(".md") for n in names)
            index_text = zf.read("00-index.md").decode("utf-8")
            assert "形式化方法入门合集" in index_text
            assert "no_subtitle" in index_text

        # 10. Rate limit 412 pauses job cleanly
        state["rate_limit"] = True
        jr2 = tc.post("/api/jobs", json={"collection_id": col_id, "video_ids": [vid1_id]})
        assert jr2.status_code == 201
        paused = _wait_job_terminal(tc, jr2.json()["id"])
        assert paused["status"] == "paused_rate_limit"
        assert "412" in paused["last_error"]

        # 11. Delete cookie & collection
        dr = tc.delete("/api/cookie").json()
        assert dr["status"]["configured"] is False
        assert not cfg.cookie_file.exists()

        dc = tc.delete(f"/api/collections/{col_id}").json()
        assert dc["deleted"] is True
        assert tc.get(f"/api/collections/{col_id}").status_code == 404


def test_ssrf_shortlink_and_multipart_cookie_and_last_event_id_and_fallback(tmp_path: Path):
    cfg = _make_settings(tmp_path, enable_ytdlp=True)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "b23.tv" and "evil" in request.url.path:
            return httpx.Response(302, headers={"location": "http://127.0.0.1:8960/api/health"})
        if request.url.path == "/x/web-interface/nav":
            return httpx.Response(
                200,
                json={
                    "code": -101,
                    "data": {
                        "isLogin": False,
                        "wbi_img": {
                            "img_url": f"https://i0.hdslb.com/bfs/wbi/{IMG_KEY}.png",
                            "sub_url": f"https://i0.hdslb.com/bfs/wbi/{SUB_KEY}.png",
                        },
                    },
                },
            )
        if request.url.path == "/x/series/series":
            return httpx.Response(200, json={"code": 0, "data": {"meta": {"name": "测试系列"}}})
        if request.url.path == "/x/series/archives":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "archives": [{"bvid": "BV1ccc333333", "aid": 201, "title": "系列视频1", "duration": 60}],
                        "page": {"num": 1, "size": 30, "total": 1},
                    },
                },
            )
        if request.url.path == "/x/web-interface/view":
            return httpx.Response(200, json={"code": 0, "data": {"bvid": "BV1ccc333333", "aid": 201, "cid": 7001}})
        if request.url.path == "/x/player/wbi/v2":
            return httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})
        return httpx.Response(404, json={"code": -404})

    async def fake_fallback(**_kwargs):
        return [
            {
                "lan": "ai-zh",
                "lan_doc": "中文（自动生成）",
                "is_ai": True,
                "source": "ytdlp",
                "body": [{"from": 1.0, "to": 3.0, "content": "来自 ytdlp 兜底字幕"}],
            }
        ]

    bili = BilibiliClient(
        lambda: get_effective_cookie(cfg),
        transport=httpx.MockTransport(handler),
        page_delay_sec=0.0,
    )
    app = create_app(cfg, client=bili, fallback_fetcher=fake_fallback)

    with TestClient(app) as tc:
        # 1. SSRF redirect blocked
        r_evil = tc.post("/api/resolve", json={"url": "https://b23.tv/evil"})
        assert r_evil.status_code == 400
        assert "白名单" in r_evil.json()["detail"]

        # 2. Multipart Netscape cookie upload
        netscape = "# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tmy_netscape_secret_xyz\n"
        up_ok = tc.post("/api/cookie", files={"file": ("cookies.txt", netscape.encode("utf-8"), "text/plain")})
        assert up_ok.status_code == 200
        assert up_ok.json()["detected_format"] == "netscape"
        assert "my_netscape_secret_xyz" not in up_ok.text

        # Oversized upload rejected
        up_big = tc.post("/api/cookie", files={"file": ("big.txt", b"x" * (2 * 1024 * 1024 + 5), "text/plain")})
        assert up_big.status_code == 400

        # 3. Series resolution + ytdlp fallback
        r_ser = tc.post("/api/resolve", json={"url": "https://space.bilibili.com/77/lists/88?type=series"})
        assert r_ser.status_code == 200
        col = r_ser.json()
        assert col["source_type"] == "series"
        assert col["title"] == "测试系列"
        vid_id = col["videos"][0]["id"]

        jr = tc.post("/api/jobs", json={"collection_id": col["id"], "video_ids": [vid_id]})
        assert jr.status_code == 201
        job_id = jr.json()["id"]
        done = _wait_job_terminal(tc, job_id)
        assert done["status"] == "completed"
        assert done["success_count"] == 1

        detail = tc.get(f"/api/videos/{vid_id}").json()
        assert detail["tracks"][0]["source"] == "ytdlp"
        assert "兜底字幕" in detail["tracks"][0]["plain_text"]

        # 4. Last-Event-ID replay skips already-seen events
        sse_all = tc.get(f"/api/jobs/{job_id}/events").text
        ev_ids = [int(ln.split(": ", 1)[1]) for ln in sse_all.splitlines() if ln.startswith("id: ")]
        assert len(ev_ids) >= 3
        sse_tail = tc.get(f"/api/jobs/{job_id}/events", headers={"Last-Event-ID": str(ev_ids[-2])}).text
        tail_ids = [int(ln.split(": ", 1)[1]) for ln in sse_tail.splitlines() if ln.startswith("id: ")]
        assert tail_ids == [ev_ids[-1]]


def test_need_login_subtitle_pauses_auth(tmp_path: Path):
    cfg = _make_settings(tmp_path, enable_ytdlp=False)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/web-interface/nav":
            return httpx.Response(
                200,
                json={
                    "code": -101,
                    "data": {
                        "isLogin": False,
                        "wbi_img": {
                            "img_url": f"https://i0.hdslb.com/bfs/wbi/{IMG_KEY}.png",
                            "sub_url": f"https://i0.hdslb.com/bfs/wbi/{SUB_KEY}.png",
                        },
                    },
                },
            )
        if request.url.path == "/x/web-interface/view":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "bvid": "BV1ddd444444",
                        "aid": 301,
                        "cid": 8001,
                        "title": "需登录字幕视频",
                        "duration": 60,
                        "owner": {"mid": 1, "name": "UP"},
                        "pages": [{"cid": 8001, "page": 1, "part": "", "duration": 60}],
                    },
                },
            )
        if request.url.path == "/x/player/wbi/v2":
            # Matches real Bilibili response: need_login_subtitle is top-level on data
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "need_login_subtitle": True,
                        "subtitle": {"subtitles": []},
                    },
                },
            )
        return httpx.Response(404)

    bili = BilibiliClient(
        lambda: get_effective_cookie(cfg),
        transport=httpx.MockTransport(handler),
        page_delay_sec=0.0,
    )
    app = create_app(cfg, client=bili)

    with TestClient(app) as tc:
        col = tc.post("/api/resolve", json={"url": "BV1ddd444444"}).json()
        vid_id = col["videos"][0]["id"]
        job = tc.post("/api/jobs", json={"collection_id": col["id"], "video_ids": [vid_id]}).json()
        paused = _wait_job_terminal(tc, job["id"])
        assert paused["status"] == "paused_auth"
        assert "need_login_subtitle" in paused["last_error"]
        assert "Cookie 管理" in paused["last_error"]


def test_ai_zh_only_video_selected_as_default(tmp_path: Path):
    cfg = _make_settings(tmp_path, enable_ytdlp=False)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/web-interface/nav":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "isLogin": True,
                        "mid": 123,
                        "uname": "测试",
                        "wbi_img": {
                            "img_url": f"https://i0.hdslb.com/bfs/wbi/{IMG_KEY}.png",
                            "sub_url": f"https://i0.hdslb.com/bfs/wbi/{SUB_KEY}.png",
                        },
                    },
                },
            )
        if request.url.path == "/x/web-interface/view":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "bvid": "BV1eee555555",
                        "aid": 401,
                        "cid": 9001,
                        "title": "仅AI中字视频",
                        "duration": 60,
                        "owner": {"mid": 1, "name": "UP"},
                        "pages": [{"cid": 9001, "page": 1, "part": "", "duration": 60}],
                    },
                },
            )
        if request.url.path == "/x/player/wbi/v2":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "need_login_subtitle": False,
                        "subtitle": {
                            "subtitles": [
                                {
                                    "lan": "ai-zh",
                                    "lan_doc": "中文（自动生成）",
                                    "ai_type": 1,
                                    "subtitle_url": "//aisubtitle.hdslb.com/bfs/sub/401-ai-zh.json",
                                }
                            ]
                        },
                    },
                },
            )
        if request.url.host == "aisubtitle.hdslb.com":
            return httpx.Response(
                200,
                json={"body": [{"from": 0.0, "to": 3.0, "content": "这是中文 AI 自动生成字幕"}]},
            )
        return httpx.Response(404)

    bili = BilibiliClient(
        lambda: get_effective_cookie(cfg),
        transport=httpx.MockTransport(handler),
        page_delay_sec=0.0,
    )
    app = create_app(cfg, client=bili)

    with TestClient(app) as tc:
        col = tc.post("/api/resolve", json={"url": "BV1eee555555"}).json()
        vid_id = col["videos"][0]["id"]
        job = tc.post("/api/jobs", json={"collection_id": col["id"], "video_ids": [vid_id]}).json()
        done = _wait_job_terminal(tc, job["id"])
        assert done["status"] == "completed"
        assert done["success_count"] == 1
        detail = tc.get(f"/api/videos/{vid_id}").json()
        assert len(detail["tracks"]) == 1
        assert detail["tracks"][0]["lan"] == "ai-zh"
        assert detail["tracks"][0]["is_ai"] is True
        assert detail["tracks"][0]["is_default"] is True
        assert "中文 AI 自动生成字幕" in detail["tracks"][0]["plain_text"]

