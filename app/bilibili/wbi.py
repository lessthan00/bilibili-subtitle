"""Bilibili WBI dynamic key extraction, caching, and query signing."""

from __future__ import annotations

import asyncio
import hashlib
import time
import urllib.parse
from functools import reduce
from typing import Any, Callable, Coroutine, Dict, Optional, Tuple

MIXIN_KEY_ENC_TAB: Tuple[int, ...] = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)

_FORBIDDEN_CHARS = frozenset("!'()*")


def get_mixin_key(orig: str) -> str:
    """Shuffle concatenated ``img_key + sub_key`` using ``MIXIN_KEY_ENC_TAB`` and take 32 chars."""
    if len(orig) < 64:
        raise ValueError("WBI key material must be at least 64 characters long")
    return reduce(lambda acc, idx: acc + orig[idx], MIXIN_KEY_ENC_TAB, "")[:32]


def extract_wbi_keys_from_nav(nav_payload: Dict[str, Any]) -> Tuple[str, str]:
    """Extract ``(img_key, sub_key)`` from a ``/x/web-interface/nav`` JSON response."""
    data = nav_payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("nav 响应缺少 data 字段")
    wbi_img = data.get("wbi_img")
    if not isinstance(wbi_img, dict):
        raise ValueError("nav 响应缺少 wbi_img 字段")
    img_url = str(wbi_img.get("img_url") or "")
    sub_url = str(wbi_img.get("sub_url") or "")
    img_key = img_url.rsplit("/", 1)[-1].split(".", 1)[0].strip()
    sub_key = sub_url.rsplit("/", 1)[-1].split(".", 1)[0].strip()
    if not img_key or not sub_key or len(img_key + sub_key) < 64:
        raise ValueError("无法从 wbi_img URL 中提取有效的 WBI 密钥")
    return img_key, sub_key


def enc_wbi(
    params: Dict[str, Any],
    img_key: str,
    sub_key: str,
    *,
    timestamp: Optional[int] = None,
) -> Dict[str, str]:
    """Sign request query parameters with ``wts`` and ``w_rid``."""
    mixin_key = get_mixin_key(img_key + sub_key)
    signed: Dict[str, str] = {}
    for k, v in params.items():
        if v is None:
            continue
        cleaned = "".join(ch for ch in str(v) if ch not in _FORBIDDEN_CHARS)
        signed[str(k)] = cleaned
    signed["wts"] = str(int(round(time.time())) if timestamp is None else int(timestamp))
    ordered = dict(sorted(signed.items(), key=lambda kv: kv[0]))
    query = urllib.parse.urlencode(ordered)
    ordered["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return ordered


class WbiKeyCache:
    """In-memory TTL cache for Bilibili WBI keys to avoid repeatedly hitting ``nav``."""

    def __init__(self, ttl_sec: float = 6 * 3600.0) -> None:
        self.ttl_sec = max(60.0, float(ttl_sec))
        self._keys: Optional[Tuple[str, str]] = None
        self._expires_at: float = 0.0
        self._lock = asyncio.Lock()

    def set_keys(self, img_key: str, sub_key: str) -> None:
        self._keys = (img_key, sub_key)
        self._expires_at = time.monotonic() + self.ttl_sec

    def invalidate(self) -> None:
        self._keys = None
        self._expires_at = 0.0

    async def get_keys(
        self,
        fetcher: Callable[[], Coroutine[Any, Any, Tuple[str, str]]],
        *,
        force_refresh: bool = False,
    ) -> Tuple[str, str]:
        now = time.monotonic()
        if not force_refresh and self._keys is not None and now < self._expires_at:
            return self._keys
        async with self._lock:
            now = time.monotonic()
            if not force_refresh and self._keys is not None and now < self._expires_at:
                return self._keys
            img_key, sub_key = await fetcher()
            self.set_keys(img_key, sub_key)
            return img_key, sub_key
