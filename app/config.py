"""Application configuration and atomic 0600 Cookie storage."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Tuple

from .core.cookie_parser import inspect_cookie_metadata

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return max(0.0, val)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


@dataclass
class Settings:
    host: str
    port: int
    data_dir: Path
    db_path: Path
    cookie_file: Path
    static_dir: Path
    min_delay_sec: float
    max_delay_sec: float
    request_timeout_sec: float
    enable_ytdlp_fallback: bool
    wbi_cache_ttl_sec: float
    max_pages_per_collection: int
    page_delay_sec: float


def load_settings() -> Settings:
    data_dir = Path(os.environ.get("BILI_SUB_DATA_DIR", str(BASE_DIR / "data"))).expanduser()
    db_path = Path(os.environ.get("BILI_SUB_DB_PATH", str(data_dir / "bilibili_subtitle.db"))).expanduser()
    cookie_file = Path(
        os.environ.get("BILI_SUB_COOKIE_FILE", str(data_dir / "bilibili_cookie.txt"))
    ).expanduser()
    static_dir = Path(os.environ.get("BILI_SUB_STATIC_DIR", str(BASE_DIR / "static"))).expanduser()
    min_delay = _env_float("BILI_SUB_MIN_DELAY", 0.8)
    max_delay = max(min_delay, _env_float("BILI_SUB_MAX_DELAY", 1.8))
    return Settings(
        host=os.environ.get("BILI_SUB_HOST", "127.0.0.1"),
        port=int(os.environ.get("BILI_SUB_PORT", "8960")),
        data_dir=data_dir,
        db_path=db_path,
        cookie_file=cookie_file,
        static_dir=static_dir,
        min_delay_sec=min_delay,
        max_delay_sec=max_delay,
        request_timeout_sec=_env_float("BILI_SUB_TIMEOUT", 20.0),
        enable_ytdlp_fallback=_env_bool("BILI_SUB_ENABLE_YTDLP", True),
        wbi_cache_ttl_sec=_env_float("BILI_SUB_WBI_TTL", 6 * 3600.0),
        max_pages_per_collection=max(1, int(os.environ.get("BILI_SUB_MAX_PAGES", "50"))),
        page_delay_sec=_env_float("BILI_SUB_PAGE_DELAY", 0.4),
    )


def ensure_private_dir(path: Path) -> None:
    """Create directory if missing and tighten permissions to 0700."""
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def atomic_write_secret_file(path: Path, content: str) -> None:
    """Atomically write secret text with 0700 parent dir, 0600 mode, fsync, and os.replace."""
    ensure_private_dir(path.parent)
    tmp_name = f".{path.name}.{secrets.token_hex(8)}.tmp"
    tmp_path = path.parent / tmp_name
    fd = os.open(
        str(tmp_path),
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        0o600,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def get_effective_cookie(settings: Settings) -> Tuple[str, str]:
    """Return ``(cookie_string, source)`` where source is ``file``, ``env``, or ``none``."""
    cookie_path = settings.cookie_file
    if cookie_path.is_file():
        try:
            text = cookie_path.read_text(encoding="utf-8").strip()
            if text:
                return text, "file"
        except OSError:
            pass

    env_val = os.environ.get("BILIBILI_COOKIE", "").strip()
    if env_val:
        return env_val, "env"

    return "", "none"


def save_cookie_string(settings: Settings, cookie_string: str) -> Dict[str, Any]:
    """Atomically persist a normalized cookie string to ``0600`` storage."""
    cleaned = cookie_string.strip()
    atomic_write_secret_file(settings.cookie_file, cleaned + "\n")
    return get_cookie_status(settings)


def delete_cookie_file(settings: Settings) -> Dict[str, Any]:
    """Delete the local saved cookie file if present."""
    try:
        settings.cookie_file.unlink(missing_ok=True)
    except OSError:
        pass
    return get_cookie_status(settings)


def get_cookie_status(settings: Settings) -> Dict[str, Any]:
    """Return non-sensitive metadata describing the active cookie configuration."""
    cookie, source = get_effective_cookie(settings)
    meta = inspect_cookie_metadata(cookie)
    return {
        "configured": source != "none" and bool(cookie),
        "source": source,
        "cookie_count": meta["cookie_count"],
        "key_names": meta["key_names"],
        "has_sessdata": meta["has_sessdata"],
        "auth_status": meta["auth_status"],
        "present_auth_keys": meta["present_auth_keys"],
        "missing_auth_keys": meta["missing_auth_keys"],
        "fingerprint": meta["fingerprint"],
        "preview": meta["preview"],
        "can_delete_file": settings.cookie_file.is_file(),
    }
