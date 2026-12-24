"""Unit tests for app.core.url_parser."""

from __future__ import annotations

import pytest

from app.core.url_parser import (
    UrlKind,
    is_allowed_bili_host,
    is_allowed_bili_page_url,
    is_allowed_short_link_url,
    is_allowed_subtitle_host,
    normalize_subtitle_url,
    parse_bilibili_input,
)


@pytest.mark.parametrize(
    "raw,expected_kind,expected_mid,expected_sid",
    [
        (
            "https://space.bilibili.com/123456/lists/78910?type=season",
            UrlKind.SEASON,
            123456,
            78910,
        ),
        (
            "https://space.bilibili.com/123456/lists/78910?type=series",
            UrlKind.SERIES,
            123456,
            78910,
        ),
        (
            "https://space.bilibili.com/42/channel/collectiondetail?sid=999",
            UrlKind.SEASON,
            42,
            999,
        ),
        (
            "https://space.bilibili.com/42/channel/seriesdetail?sid=888",
            UrlKind.SERIES,
            42,
            888,
        ),
        (
            "https://www.bilibili.com/list/42?sid=777&desc=1",
            UrlKind.SEASON,
            42,
            777,
        ),
        (
            "https://www.bilibili.com/list/42?sid=666&type=series",
            UrlKind.SERIES,
            42,
            666,
        ),
    ],
)
def test_parse_collections_and_series(raw, expected_kind, expected_mid, expected_sid):
    parsed = parse_bilibili_input(raw)
    assert parsed.kind == expected_kind
    assert parsed.mid == expected_mid
    if expected_kind == UrlKind.SEASON:
        assert parsed.season_id == expected_sid
    else:
        assert parsed.series_id == expected_sid


def test_parse_videos_and_short_links():
    p_bv = parse_bilibili_input("BV1xx411c7mD")
    assert p_bv.kind == UrlKind.VIDEO
    assert p_bv.bvid == "BV1xx411c7mD"

    p_bv_url = parse_bilibili_input("https://www.bilibili.com/video/BV1xx411c7mD/?p=3&spm_id_from=333")
    assert p_bv_url.kind == UrlKind.VIDEO
    assert p_bv_url.bvid == "BV1xx411c7mD"
    assert p_bv_url.page_num == 3

    p_av = parse_bilibili_input("av170001")
    assert p_av.kind == UrlKind.VIDEO
    assert p_av.aid == 170001

    p_av_url = parse_bilibili_input("https://m.bilibili.com/video/av170001?p=2")
    assert p_av_url.kind == UrlKind.VIDEO
    assert p_av_url.aid == 170001
    assert p_av_url.page_num == 2

    p_short = parse_bilibili_input("【好视频】 https://b23.tv/AbCd123 快来看看")
    assert p_short.kind == UrlKind.SHORT_LINK
    assert p_short.normalized_url == "https://b23.tv/AbCd123"

    p_schemeless = parse_bilibili_input("www.bilibili.com/video/BV1xx411c7mD")
    assert p_schemeless.kind == UrlKind.VIDEO
    assert p_schemeless.bvid == "BV1xx411c7mD"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "https://evilbilibili.com/video/BV1xx411c7mD",
        "https://bilibili.com.evil.com/video/BV1xx411c7mD",
        "https://www.bilibili.com@evil.com/video/BV1xx411c7mD",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://127.0.0.1:8960/api/health",
        "https://www.bilibili.com:8443/video/BV1xx411c7mD",
        "https://space.bilibili.com/12345/favlist?fid=99",
        "https://space.bilibili.com/12345/video",
        "https://www.bilibili.com/list/ml123456",
        "https://www.bilibili.com/bangumi/play/ep1234",
        "https://evil.com/https://www.bilibili.com/video/BV1xx411c7mD",
        "https://b23.tv/../../admin",
        "BV1short",
    ],
)
def test_parse_invalid_and_ssrf_cases(raw):
    parsed = parse_bilibili_input(raw)
    assert parsed.kind == UrlKind.INVALID
    assert parsed.error


def test_host_allowlists_and_subtitle_url():
    assert is_allowed_bili_host("bilibili.com")
    assert is_allowed_bili_host("www.bilibili.com")
    assert is_allowed_bili_host("space.bilibili.com")
    assert is_allowed_bili_host("b23.tv")
    assert not is_allowed_bili_host("evilbilibili.com")
    assert not is_allowed_bili_host("bilibili.com.evil.com")
    assert not is_allowed_bili_host("b23.tv.evil.com")
    assert not is_allowed_bili_host("127.0.0.1")

    assert is_allowed_bili_page_url("https://www.bilibili.com/video/BV1xx411c7mD")
    assert not is_allowed_bili_page_url("https://user:pass@www.bilibili.com/video/BV1xx411c7mD")
    assert not is_allowed_bili_page_url("http://169.254.169.254/latest/meta-data/")

    assert is_allowed_short_link_url("https://b23.tv/xyz123")
    assert not is_allowed_short_link_url("https://www.b23.tv/xyz123")

    assert is_allowed_subtitle_host("aisubtitle.hdslb.com")
    assert is_allowed_subtitle_host("boss.hdslb.com")
    assert not is_allowed_subtitle_host("evilhdslb.com")
    assert not is_allowed_subtitle_host("hdslb.com.evil.com")

    assert (
        normalize_subtitle_url("//aisubtitle.hdslb.com/bfs/ai_subtitle/test.json?auth_key=1")
        == "https://aisubtitle.hdslb.com/bfs/ai_subtitle/test.json?auth_key=1"
    )
    assert normalize_subtitle_url("//evil.com/sub.json") is None
    assert normalize_subtitle_url("http://aisubtitle.hdslb.com:8080/sub.json") is None
