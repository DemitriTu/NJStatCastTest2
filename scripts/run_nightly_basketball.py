"""Nightly basketball team + player scrape, then upload caches to S3.

Intended for GitHub Actions (or any always-on host). Caches are gitignored and
served to Streamlit via S3 (see cache_storage.py).

Usage (from repo root):
  py -3 scripts/run_nightly_basketball.py --season 2026-2027
  py -3 scripts/run_nightly_basketball.py --season 2026-2027 --skip-players
  py -3 scripts/run_nightly_basketball.py --season 2026-2027 --players-only
  py -3 scripts/run_nightly_basketball.py --season 2026-2027 --sos-only --skip-players

GitHub Actions uses --sos-only (refresh schedules/SOS from the S3 team cache;
conference standings are done locally once per season via Chrome CDP).

Requires AWS credentials in the environment (or default AWS chain):
  AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, optional NJ_S3_BUCKET / AWS_DEFAULT_REGION
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from cache_storage import ensure_local_cache, get_s3_settings, local_name_to_s3_key  # noqa: E402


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
            "Usually means: (1) season has no data yet, or "
            "(2) NJ_COM_COOKIES missing/expired for gated standings. "
            "Refresh conference standings locally via Chrome CDP, then upload."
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


def _download_teams_cache(path: Path) -> None:
    """Pull teams cache from S3 when running players-only on a fresh runner."""
    ensure_local_cache(path)
    if not path.is_file():
        raise SystemExit(
            f"Teams cache not found locally or on S3: {path.name}. "
            "Run a teams scrape first (--skip-players)."
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Scrape basketball teams + players for a season and upload to S3."
    )
    parser.add_argument(
        "--season",
        default="2026-2027",
        help="Season id (default: 2026-2027).",
    )
    parser.add_argument(
        "--skip-players",
        action="store_true",
        help="Only scrape / upload the team cache (standings or SOS).",
    )
    parser.add_argument(
        "--players-only",
        action="store_true",
        help="Skip team scrape; download teams cache from S3 and scrape players.",
    )
    parser.add_argument(
        "--sos-only",
        action="store_true",
        help=(
            "Skip conference standings; download team cache from S3 and refresh "
            "schedules/SOS only (for Actions / nightly)."
        ),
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
    parser.add_argument(
        "--chrome-cdp",
        default=os.environ.get("NJ_CHROME_CDP"),
        help=(
            "Attach to open Chrome for standings (e.g. http://127.0.0.1:9333). "
            "Run scripts/start_chrome_debug.ps1 first (not port 9222 — often Edge WebView)."
        ),
    )
    args = parser.parse_args()
    if args.skip_players and args.players_only:
        raise SystemExit("Use only one of --skip-players / --players-only.")
    if args.sos_only and args.players_only:
        raise SystemExit("Use only one of --sos-only / --players-only.")

    if args.chrome_cdp:
        os.environ["NJ_CHROME_CDP"] = str(args.chrome_cdp).strip()

    season = args.season.strip()
    py = args.python

    teams_cache = PROJECT_DIR / f"data_cache_{season}.json"
    players_cache = PROJECT_DIR / f"player_data_cache_{season}.json"

    # Conservative defaults (override via env) — match the player-scrape pacing
    # that avoided 429s: 1 worker + multi-second gaps.
    schedule_workers = os.environ.get("NJ_SCHEDULE_WORKERS", "1")
    player_workers = os.environ.get("NJ_PLAYER_WORKERS", "1")
    # Never auto-run school-directory in Actions (burns IP). Standings are local.
    os.environ.setdefault("NJ_PREFER_SCHOOL_DIRECTORY", "0")
    os.environ.setdefault("NJ_STANDINGS_MIN_INTERVAL_SEC", "4")
    os.environ.setdefault("NJ_SCHEDULE_MIN_INTERVAL_SEC", "4")
    os.environ.setdefault("NJ_SCHEDULE_429_WAIT_SEC", "180")
    os.environ.setdefault("NJ_SCHEDULE_MAX_CONSECUTIVE_429", "3")
    os.environ.setdefault("NJ_SCHOOL_DIR_MIN_INTERVAL_SEC", "4")
    os.environ.setdefault("NJ_SCHOOL_DIR_WORKERS", "1")
    # After a full SOS schedule pass, keep player pacing conservative too.
    os.environ.setdefault("NJ_PLAYER_MIN_INTERVAL_SEC", "4")
    os.environ.setdefault("NJ_PLAYER_429_WAIT_SEC", "180")
    os.environ.setdefault("NJ_PLAYER_MAX_CONSECUTIVE_429", "3")
    print(
        "Scrape pacing: "
        f"schedule_workers={schedule_workers}, "
        f"player_workers={player_workers}, "
        f"standings_interval={os.environ.get('NJ_STANDINGS_MIN_INTERVAL_SEC')}s, "
        f"schedule_interval={os.environ.get('NJ_SCHEDULE_MIN_INTERVAL_SEC')}s, "
        f"player_interval={os.environ.get('NJ_PLAYER_MIN_INTERVAL_SEC')}s, "
        f"429_wait={os.environ.get('NJ_SCHEDULE_429_WAIT_SEC')}s",
        flush=True,
    )

    upload_paths: list[Path] = []

    if args.players_only:
        print("Players-only mode: loading teams cache from S3 if needed…", flush=True)
        _download_teams_cache(teams_cache)
        team_count = _require_nonempty_teams(teams_cache, season=season)
        print(f"Team cache OK: {team_count} teams in {teams_cache.name}", flush=True)
    elif args.sos_only:
        print(
            "SOS-only mode: skipping conference standings; "
            "loading team cache from S3…",
            flush=True,
        )
        _download_teams_cache(teams_cache)
        team_count = _require_nonempty_teams(teams_cache, season=season)
        print(f"Team cache OK: {team_count} teams in {teams_cache.name}", flush=True)
        _run(
            "SOS / schedule scrape",
            [
                py,
                "scraper.py",
                "--sport",
                "basketball",
                "--season",
                season,
                "--sos-only",
                "--cache-in",
                str(teams_cache),
                "--cache-out",
                str(teams_cache),
                "--schedule-timeout-ms",
                "35000",
                "--schedule-workers",
                schedule_workers,
            ],
        )
        team_count = _require_nonempty_teams(teams_cache, season=season)
        print(f"Team cache OK after SOS: {team_count} teams", flush=True)
        upload_paths.append(teams_cache)
    else:
        _run(
            "team scraper",
            [
                py,
                "scraper.py",
                "--sport",
                "basketball",
                "--season",
                season,
                "--schedule-timeout-ms",
                "35000",
                "--schedule-workers",
                schedule_workers,
            ],
        )
        team_count = _require_nonempty_teams(teams_cache, season=season)
        print(f"Team cache OK: {team_count} teams in {teams_cache.name}", flush=True)
        upload_paths.append(teams_cache)

    if not args.skip_players:
        # Schedule scrape burns the shared NJ.com budget; wait before rosters.
        try:
            cooldown = float(os.environ.get("NJ_PLAYER_COOLDOWN_SEC", "300"))
        except ValueError:
            cooldown = 300.0
        if not args.players_only and cooldown > 0:
            print(
                f"Cooling down {cooldown:.0f}s before player scrape "
                "(NJ.com 429s right after SOS). Set NJ_PLAYER_COOLDOWN_SEC=0 to skip.",
                flush=True,
            )
            time.sleep(cooldown)
        # Prefer resume so a re-run after 429s keeps earlier successes.
        player_args = [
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
            player_workers,
            "--resume",
        ]
        if args.players_only:
            # Also resume from S3 player cache when present.
            ensure_local_cache(players_cache)
        _run("player scraper", player_args)
        if not players_cache.is_file():
            raise SystemExit(f"Player cache missing after scrape: {players_cache}")
        upload_paths.append(players_cache)

    if args.skip_upload:
        print("Skip upload requested; leaving S3 unchanged.", flush=True)
        return 0

    if not upload_paths:
        raise SystemExit("Nothing to upload.")
    _upload_files(upload_paths)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
