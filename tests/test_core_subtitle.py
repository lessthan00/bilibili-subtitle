"""Unit tests for app.core.subtitle_format."""

from __future__ import annotations

import json

from app.core.subtitle_format import (
    build_export_filename,
    format_timestamp_ms,
    make_snippet,
    normalize_cues,
    render_index_markdown,
    render_json,
    render_markdown,
    render_srt,
    render_txt,
    render_vtt,
    sanitize_filename,
    select_default_track_index,
    sort_tracks,
)


def test_timestamp_formatting():
    assert format_timestamp_ms(0, ",") == "00:00:00,000"
    assert format_timestamp_ms(1234, ",") == "00:00:01,234"
    assert format_timestamp_ms(3661500, ".") == "01:01:01.500"
    assert format_timestamp_ms(100 * 3600 * 1000 + 5, ",") == "100:00:00,005"
    assert format_timestamp_ms(-50, ",") == "00:00:00,000"


def test_track_priority_ordering():
    tracks = [
        {"lan": "ja", "lan_doc": "日本語", "ai_type": 0},
        {"lan": "ai-en", "lan_doc": "英文（自动生成）", "ai_type": 1},
        {"lan": "en-US", "lan_doc": "English", "ai_type": 0},
        {"lan": "ai-zh", "lan_doc": "中文（自动生成）", "ai_type": 1},
        {"lan": "zh-CN", "lan_doc": "中文（简体）", "ai_type": 0},
        {"lan": "zh-TW", "lan_doc": "中文（繁体）", "ai_type": 0},
    ]
    sorted_tracks = sort_tracks(tracks)
    assert [t["lan"] for t in sorted_tracks] == [
        "zh-CN",
        "zh-TW",
        "ai-zh",
        "en-US",
        "ai-en",
        "ja",
    ]
    assert select_default_track_index(tracks) == 4
    assert select_default_track_index([]) == -1


def test_normalize_and_render_formats():
    raw_cues = [
        {"from": 5.0, "to": 3.0, "content": "第二句\r\n换行"},
        {"from": -1.0, "to": 2.5, "content": "第一句"},
        {"from": 2.5, "to": 3.0, "content": "   "},
        {"from": float("nan"), "to": 1.0, "content": "零起点"},
    ]
    cues = normalize_cues(raw_cues)
    assert len(cues) == 3
    assert all(c["from"] >= 0 and c["to"] >= c["from"] for c in cues)
    assert cues[0]["content"] == "零起点"
    assert cues[1]["content"] == "第一句"
    assert cues[2]["from"] == 5.0 and cues[2]["to"] == 5.0

    srt = render_srt(cues)
    assert "1\n00:00:00,000 --> 00:00:01,000\n零起点" in srt
    assert "2\n00:00:00,000 --> 00:00:02,500\n第一句" in srt
    assert "3\n00:00:05,000 --> 00:00:05,000\n第二句\n换行" in srt

    vtt = render_vtt(cues)
    assert vtt.startswith("WEBVTT\n\n")
    assert "00:00:00.000 --> 00:00:01.000\n零起点" in vtt

    txt = render_txt(cues)
    assert "零起点\n第一句\n第二句 换行" in txt

    md = render_markdown("测试标题", cues, bvid="BV1xx411c7mD", lan="zh-CN", lan_doc="中文", is_ai=False)
    assert "# 测试标题" in md
    assert "- `[00:00:00]` 零起点" in md

    parsed_json = json.loads(render_json("测试标题", cues, bvid="BV1xx411c7mD", lan="zh-CN"))
    assert parsed_json["bvid"] == "BV1xx411c7mD"
    assert len(parsed_json["body"]) == 3


def test_filename_sanitization_and_index_markdown():
    assert sanitize_filename("../../etc/passwd") == "etc_passwd"
    assert "/" not in sanitize_filename("a/b\\c:d*e?f")
    assert "\\" not in sanitize_filename("a/b\\c:d*e?f")
    assert ".." not in sanitize_filename("foo..bar")
    assert sanitize_filename("CON") == "_CON"
    assert len(sanitize_filename("字" * 200, max_len=30)) <= 30

    fname = build_export_filename(1, "标题/测试", "第1P", "BV1xx411c7mD", "zh-CN", "srt", is_multi_page=True)
    assert fname.startswith("001-")
    assert fname.endswith(".srt")
    assert "/" not in fname

    idx_md = render_index_markdown(
        {"title": "测试合集", "source_type": "season", "owner_name": "UP主", "source_url": "https://bilibili.com"},
        [
            {
                "order_index": 1,
                "display_title": "第一集 | 导论",
                "bvid": "BV1xx411c7mD",
                "duration_sec": 125,
                "status": "fetched",
                "track_summary": "中文 (人工/官方)",
                "export_files": ["001-a.md"],
            }
        ],
    )
    assert "# 测试合集" in idx_md
    assert "第一集 \\| 导论" in idx_md
    assert "02:05" in idx_md
    assert "已提取 1" in idx_md

    snippet = make_snippet("这是一段用于测试全文检索命中的示例字幕文本", "全文检索", radius=6)
    assert "全文检索" in snippet
