"""Resolve local JSON caches, downloading from S3 when missing or stale."""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_S3_BUCKET = "njstatcast-bucket-082138019717-us-east-2-an"
DEFAULT_S3_REGION = "us-east-2"
# Avoid re-heading S3 on every Streamlit rerun once a cache was verified fresh.
_FRESH_CHECK_TTL_SEC = 300.0
_FRESH_CHECKED_AT: dict[str, float] = {}

# Legacy unversioned local filenames → season-tagged S3 keys used in uploads.
_LEGACY_LOCAL_TO_S3_KEY: dict[str, str] = {
    "data_cache.json": "basketball/data_cache_2025-2026.json",
    "player_data_cache.json": "basketball/player_data_cache_2025-2026.json",
    "football_data_cache.json": "football/football_data_cache_2026-2027.json",
    "football_player_data_cache.json": "football/football_player_data_cache_2025-2026.json",
}

_WARNED_MISSING_SETTINGS = False
_WARNED_KEYS: set[str] = set()


@dataclass(frozen=True)
class S3Settings:
    bucket: str
    region: str
    access_key_id: str | None
    secret_access_key: str | None

    @property
    def configured(self) -> bool:
        return bool(self.bucket and self.access_key_id and self.secret_access_key)


def _secret_get(key: str) -> str | None:
    """Read from env first, then Streamlit secrets if available."""
    env_val = os.environ.get(key)
    if env_val is not None and str(env_val).strip():
        return str(env_val).strip()
    try:
        import streamlit as st

        secrets = getattr(st, "secrets", None)
        if secrets is None:
            return None
        if key in secrets:
            value = secrets[key]
            text = str(value).strip()
            return text or None
    except Exception:
        return None
    return None


def get_s3_settings() -> S3Settings:
    region = (
        _secret_get("AWS_DEFAULT_REGION")
        or _secret_get("AWS_REGION")
        or DEFAULT_S3_REGION
    )
    bucket = _secret_get("NJ_S3_BUCKET") or DEFAULT_S3_BUCKET
    return S3Settings(
        bucket=bucket,
        region=region,
        access_key_id=_secret_get("AWS_ACCESS_KEY_ID"),
        secret_access_key=_secret_get("AWS_SECRET_ACCESS_KEY"),
    )


def local_name_to_s3_key(path: Path) -> str | None:
    """Map a local cache filename to the S3 object key."""
    name = path.name
    if name in _LEGACY_LOCAL_TO_S3_KEY:
        return _LEGACY_LOCAL_TO_S3_KEY[name]

    if name.startswith("data_cache_") and name.endswith(".json"):
        return f"basketball/{name}"
    if name.startswith("player_data_cache_") and name.endswith(".json"):
        return f"basketball/{name}"
    if name.startswith("games_of_the_week_") and name.endswith(".json"):
        # Basketball default; football uses football_games_of_the_week_*.
        return f"basketball/{name}"
    if name.startswith("football_data_cache_") and name.endswith(".json"):
        return f"football/{name}"
    if name.startswith("football_player_data_cache_") and name.endswith(".json"):
        return f"football/{name}"
    if name.startswith("football_games_of_the_week_") and name.endswith(".json"):
        return f"football/{name}"
    return None


def _warn_once(message: str, *, key: str) -> None:
    global _WARNED_MISSING_SETTINGS
    if key == "settings":
        if _WARNED_MISSING_SETTINGS:
            return
        _WARNED_MISSING_SETTINGS = True
    elif key in _WARNED_KEYS:
        return
    else:
        _WARNED_KEYS.add(key)
    print(f"cache_storage: {message}", file=sys.stderr)


def _download_s3_object(settings: S3Settings, key: str, dest: Path) -> bool:
    try:
        import boto3
        from botocore.exceptions import ClientError
    except ImportError:
        _warn_once(
            "boto3 is not installed; cannot download caches from S3.",
            key="boto3",
        )
        return False

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".partial")
    client_kwargs: dict[str, str] = {"region_name": settings.region}
    if settings.access_key_id and settings.secret_access_key:
        client_kwargs["aws_access_key_id"] = settings.access_key_id
        client_kwargs["aws_secret_access_key"] = settings.secret_access_key
    client = boto3.client("s3", **client_kwargs)
    try:
        client.download_file(settings.bucket, key, str(tmp))
        tmp.replace(dest)
        return True
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "ClientError")
        _warn_once(
            f"S3 download failed for s3://{settings.bucket}/{key} ({code}).",
            key=f"dl:{key}",
        )
        if tmp.is_file():
            try:
                tmp.unlink()
            except OSError:
                pass
        return False
    except Exception as exc:
        _warn_once(
            f"S3 download failed for s3://{settings.bucket}/{key}: {exc}",
            key=f"dl:{key}",
        )
        if tmp.is_file():
            try:
                tmp.unlink()
            except OSError:
                pass
        return False


def s3_credentials_configured() -> bool:
    """True when explicit access keys are available (required on Streamlit Cloud)."""
    settings = get_s3_settings()
    return bool(settings.access_key_id and settings.secret_access_key)


def _s3_object_last_modified(settings: S3Settings, key: str) -> datetime | None:
    """Return S3 object LastModified (UTC) or None if unavailable."""
    try:
        import boto3
        from botocore.exceptions import ClientError
    except ImportError:
        return None

    client_kwargs: dict[str, str] = {"region_name": settings.region}
    if settings.access_key_id and settings.secret_access_key:
        client_kwargs["aws_access_key_id"] = settings.access_key_id
        client_kwargs["aws_secret_access_key"] = settings.secret_access_key
    client = boto3.client("s3", **client_kwargs)
    try:
        head = client.head_object(Bucket=settings.bucket, Key=key)
    except ClientError:
        return None
    except Exception:
        return None
    modified = head.get("LastModified")
    if not isinstance(modified, datetime):
        return None
    if modified.tzinfo is None:
        return modified.replace(tzinfo=timezone.utc)
    return modified.astimezone(timezone.utc)


def _local_mtime_utc(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def _should_refresh_from_s3(path: Path, settings: S3Settings, key: str) -> bool:
    """True when local file is missing or older than the S3 object."""
    cache_key = f"{settings.bucket}:{key}"
    now = time.monotonic()
    checked_at = _FRESH_CHECKED_AT.get(cache_key)
    if (
        path.is_file()
        and checked_at is not None
        and (now - checked_at) < _FRESH_CHECK_TTL_SEC
    ):
        return False

    remote_mtime = _s3_object_last_modified(settings, key)
    if remote_mtime is None:
        # Can't compare; only download when missing.
        return not path.is_file()

    local_mtime = _local_mtime_utc(path) if path.is_file() else None
    if local_mtime is None or remote_mtime > local_mtime:
        return True

    _FRESH_CHECKED_AT[cache_key] = now
    return False


def ensure_local_cache(path: Path | None) -> Path | None:
    """
    Ensure ``path`` exists locally, downloading from S3 when missing or stale.

    If the local file exists but S3's LastModified is newer, replace it so
    Streamlit Cloud / local apps pick up nightly uploads without a manual delete.
    Uses explicit keys from env/secrets when present; otherwise the default
    AWS credential chain (e.g. `aws configure` on a local machine).
    """
    if path is None:
        return None

    key = local_name_to_s3_key(path)
    if key is None:
        return path

    settings = get_s3_settings()
    if not settings.bucket:
        return path

    if not settings.configured:
        _warn_once(
            "S3 bucket is set but AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY "
            "are missing. On Streamlit Cloud, add them under App settings → Secrets.",
            key="settings",
        )

    if not _should_refresh_from_s3(path, settings, key):
        return path

    if _download_s3_object(settings, key, path):
        _FRESH_CHECKED_AT[f"{settings.bucket}:{key}"] = time.monotonic()
    return path


def upload_local_cache(path: Path) -> bool:
    """Upload one local cache file to its mapped S3 key. Returns True on success."""
    key = local_name_to_s3_key(path)
    if key is None or not path.is_file():
        return False
    settings = get_s3_settings()
    if not settings.bucket:
        return False
    try:
        import boto3
    except ImportError:
        _warn_once(
            "boto3 is not installed; cannot upload caches to S3.",
            key="boto3-upload",
        )
        return False

    client_kwargs: dict[str, str] = {"region_name": settings.region}
    if settings.access_key_id and settings.secret_access_key:
        client_kwargs["aws_access_key_id"] = settings.access_key_id
        client_kwargs["aws_secret_access_key"] = settings.secret_access_key
    client = boto3.client("s3", **client_kwargs)
    try:
        client.upload_file(str(path), settings.bucket, key)
        _FRESH_CHECKED_AT[f"{settings.bucket}:{key}"] = time.monotonic()
        return True
    except Exception as exc:
        _warn_once(
            f"S3 upload failed for s3://{settings.bucket}/{key}: {exc}",
            key=f"ul:{key}",
        )
        return False


def iter_upload_pairs(project_dir: Path) -> list[tuple[Path, str]]:
    """Local files that exist and have a known S3 key mapping."""
    pairs: list[tuple[Path, str]] = []
    seen_keys: set[str] = set()
    for path in sorted(project_dir.glob("*.json")):
        key = local_name_to_s3_key(path)
        if not key or not path.is_file():
            continue
        # Prefer versioned local file over legacy when both map to same key.
        if key in seen_keys and path.name in _LEGACY_LOCAL_TO_S3_KEY:
            continue
        if key in seen_keys:
            # Replace legacy entry with versioned name if we see versioned later —
            # sorted order may put legacy first; drop legacy if versioned present.
            pairs = [(p, k) for p, k in pairs if k != key]
        seen_keys.add(key)
        pairs.append((path, key))
    return pairs
