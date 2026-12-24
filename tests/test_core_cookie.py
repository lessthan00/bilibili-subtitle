"""Unit tests for app.core.cookie_parser (all 5 formats + security/redaction)."""

from __future__ import annotations

import json

import pytest

from app.core.cookie_parser import (
    MAX_COOKIE_FILE_BYTES,
    compute_cookie_fingerprint,
    mask_cookie_preview,
    mask_nickname,
    parse_cookie_file_bytes,
    parse_cookie_header_pairs,
    redact_secrets,
)


SECRET_VAL = "super_secret_sessdata_token_987654"


def test_format_1_header_string_and_dedup():
    raw = f"Cookie: SESSDATA=old_val; bili_jct=abc123; buvid3=b3; SESSDATA={SECRET_VAL}\n".encode()
    res = parse_cookie_file_bytes(raw)
    assert res["detected_format"] == "header_string"
    assert res["has_sessdata"] is True
    assert res["cookie_count"] == 3
    assert res["key_names"] == ["SESSDATA", "bili_jct", "buvid3"]
    assert f"SESSDATA={SECRET_VAL}" in res["cookie_string"]
    assert "old_val" not in res["cookie_string"]


def test_format_2_json_array_and_storage_state():
    arr = [
        {"name": "SESSDATA", "value": SECRET_VAL, "domain": ".bilibili.com"},
        {"name": "other", "value": "ignore_me", "domain": ".example.com"},
        {"name": "bili_jct", "value": "csrf999", "domain": ".bilibili.com"},
    ]
    res_arr = parse_cookie_file_bytes(json.dumps(arr).encode("utf-8"))
    assert res_arr["detected_format"] == "json"
    assert res_arr["key_names"] == ["SESSDATA", "bili_jct"]
    assert "other" not in res_arr["key_names"]

    state = {"cookies": arr, "origins": []}
    res_state = parse_cookie_file_bytes(json.dumps(state).encode("utf-8"))
    assert res_state["detected_format"] == "storage_state"
    assert res_state["key_names"] == ["SESSDATA", "bili_jct"]


def test_format_3_netscape_cookies_with_httponly():
    text = "\n".join(
        [
            "# Netscape HTTP Cookie File",
            f"#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t1800000000\tSESSDATA\t{SECRET_VAL}",
            ".bilibili.com\tTRUE\t/\tFALSE\t1800000000\tDedeUserID\t123456",
            ".other.com\tTRUE\t/\tFALSE\t1800000000\tfoo\tbar",
        ]
    )
    res = parse_cookie_file_bytes(text.encode("utf-8"))
    assert res["detected_format"] == "netscape"
    assert res["key_names"] == ["SESSDATA", "DedeUserID"]
    assert res["auth_status"]["DedeUserID"] is True
    assert res["has_sessdata"] is True


def test_format_4_curl_command():
    cmd = (
        "curl 'https://api.bilibili.com/x/web-interface/nav' \\\n"
        f"  -H 'cookie: SESSDATA={SECRET_VAL}; buvid3=xyz' \\\n"
        "  -b 'bili_jct=jctval'"
    )
    res = parse_cookie_file_bytes(cmd.encode("utf-8"))
    assert res["detected_format"] == "curl"
    assert res["has_sessdata"] is True
    assert res["key_names"] == ["SESSDATA", "buvid3", "bili_jct"]


def test_format_5_raw_http_headers():
    headers = (
        "GET /x/web-interface/nav HTTP/2\r\n"
        "Host: api.bilibili.com\r\n"
        f"Cookie: SESSDATA={SECRET_VAL}; bili_jct=jct1\r\n"
        "User-Agent: Mozilla/5.0\r\n"
    )
    res = parse_cookie_file_bytes(headers.encode("utf-8"))
    assert res["detected_format"] == "http_headers"
    assert res["has_sessdata"] is True
    assert res["key_names"] == ["SESSDATA", "bili_jct"]


def test_reject_invalid_and_oversize_inputs():
    with pytest.raises(ValueError):
        parse_cookie_file_bytes(b"")
    with pytest.raises(ValueError):
        parse_cookie_file_bytes(b"SESSDATA=abc\x00def")
    with pytest.raises(ValueError):
        parse_cookie_file_bytes(b"<!DOCTYPE html><html><body>hi</body></html>")
    with pytest.raises(ValueError):
        parse_cookie_file_bytes(b"a" * (MAX_COOKIE_FILE_BYTES + 1))


def test_masking_fingerprint_and_redaction():
    cookie = f"SESSDATA={SECRET_VAL}; bili_jct=csrf_token_123456; buvid3=b3val"
    preview = mask_cookie_preview(cookie)
    assert SECRET_VAL not in preview
    assert "csrf_token_123456" not in preview
    assert "SESSDATA" in preview
    assert "3 项" in preview

    fp = compute_cookie_fingerprint(cookie)
    assert len(fp) == 16
    assert fp == compute_cookie_fingerprint(cookie)

    assert mask_nickname("测试用户") == "测**户"
    assert mask_nickname("张三") == "张*"
    assert mask_nickname("abcdef") == "ab***f"

    redacted = redact_secrets(f"err SESSDATA={SECRET_VAL} tail", [SECRET_VAL])
    assert SECRET_VAL not in redacted

    pairs, bad = parse_cookie_header_pairs('badchunk; a=1; b="2"')
    assert pairs == [("a", "1"), ("b", "2")]
    assert bad == 1
