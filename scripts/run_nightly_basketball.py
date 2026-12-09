"""Nightly basketball team + player scrape, then upload caches to S3.

Intended for GitHub Actions (or any always-on host). Caches are gitignored and
served to Streamlit via S3 (see cache_storage.py).

Usage (from repo root):
  py -3 scripts/run_nightly_basketball.py --season 2026-2027

Requires AWS credentials in the environment (or default AWS chain):
  AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, optional NJ_S3_BUCKET / AWS_DEFAULT_REGION
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from cache_storage import get_s3_settings, local_name_to_s3_key  # noqa: E402


def _run(label: str, args: list[str]) -> None:
    print(f"=== START {label}: {' '.join(args)}", flush=True)
    result = subprocess.run(args, cwd=str(PROJECT_DIR))
    if result.returncode != 0:
        raise SystemExit(f"{label} failed with exit code {result.returncode}")
    print(f"=== DONE {label}", flush=True)


def _require_nonempty_teams(path: Path, *, season: str) -> int:
    if not path.is_file():
        raise SystemExit(f"Team cache missing after scrape: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Failed to read team cache {path}: {exc}") from exc
    teams = payload.get("teams") if isinstance(payload, dict) else None
    if not isinstance(teams, list) or not teams:
        raise SystemExit(
            f"Team cache has no teams ({path.name}, season {season}). "
            "Usually means NJ.com has no school season pages for that season yet "
            "(prefer 2025-2026 until 2026-2027 is populated). "
            "Optional: set NJ_COM_COOKIES for the gated standings fallback."
        )
    return len(teams)


def _upload_files(paths: list[Path]) -> None:
    settings = get_s3_settings()
    if not settings.bucket:
        raise SystemExit("No NJ_S3_BUCKET / default bucket configured.")

    try:
        import boto3
        from botocore.exceptions import ClientError, NoCredentialsError
    except ImportError as exc:
        raise SystemExit("boto3 is required: pip install boto3") from exc

    client_kwargs: dict[str, str] = {"region_name": settings.region}
    if settings.access_key_id and settings.secret_access_key:
        client_kwargs["aws_access_key_id"] = settings.access_key_id
        client_kwargs["aws_secret_access_key"] = settings.secret_access_key
    client = boto3.client("s3", **client_kwargs)

    ok = 0
    for path in paths:
        if not path.is_file():
            raise SystemExit(f"Expected cache file missing before upload: {path}")
        key = local_name_to_s3_key(path)
        if not key:
            raise SystemExit(f"No S3 key mapping for {path.name}")
        try:
            client.upload_file(str(path), settings.bucket, key)
            print(f"Uploaded {path.name} -> s3://{settings.bucket}/{key}", flush=True)
            ok += 1
        except (ClientError, NoCredentialsError, OSError) as exc:
            raise SystemExit(f"Failed uploading {path.name}: {exc}") from exc
    print(f"Done: {ok}/{len(paths)} files uploaded.", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Scrape basketball teams + players for a season and upload to S3."
    )
    parser.add_argument(
        "--season",
        default="2025-2026",
        help="Season id (default: 2025-2026).",
    )
    parser.add_argument(
        "--skip-players",
        action="store_true",
        help="Only scrape / upload the team standings cache.",
    )
    parser.add_argument(
        "--skip-upload",
        action="store_true",
        help="Scrape only; do not upload to S3.",
    )
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="Python executable used to invoke scrapers (default: current interpreter).",
    )
    args = parser.parse_args()
    season = args.season.strip()
    py = args.python

    teams_cache = PROJECT_DIR / f"data_cache_{season}.json"
    players_cache = PROJECT_DIR / f"player_data_cache_{season}.json"

    _run(
        "team scraper",
        [
            py,
            "scraper.py",
            "--sport",
            "basketball",
            "--season",
            season,
            # Fail slow pages faster; continue other teams/conferences.
            "--schedule-timeout-ms",
            "35000",
            "--schedule-workers",
            "3",
        ],
    )
    team_count = _require_nonempty_teams(teams_cache, season=season)
    print(f"Team cache OK: {team_count} teams in {teams_cache.name}", flush=True)

    upload_paths = [teams_cache]
    if not args.skip_players:
        _run(
            "player scraper",
            [
                py,
                "player_scraper.py",
                "--season",
                season,
                "--teams-cache",
                str(teams_cache),
                "--cache-out",
                str(players_cache),
                "--timeout-ms",
                "60000",
                "--workers",
                "3",
            ],
        )
        if not players_cache.is_file():
            raise SystemExit(f"Player cache missing after scrape: {players_cache}")
        upload_paths.append(players_cache)

    if args.skip_upload:
        print("Skip upload requested; leaving S3 unchanged.", flush=True)
        return 0

    _upload_files(upload_paths)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
