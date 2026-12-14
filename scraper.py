"""
Scrape NJ.com high school sports standings.

Primary team discovery uses gated conference standings pages. Preferred auth:
attach to your open Chrome via NJ_CHROME_CDP / --chrome-cdp (see
scripts/start_chrome_debug.ps1). Cookie files (.nj_cookies.json) are a fallback.
Public school-directory scrape is opt-in only (NJ_PREFER_SCHOOL_DIRECTORY=1).
Schedule scrape for SOS uses Playwright (school pages are public).
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import get_close_matches
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlencode, urlparse, unquote_plus

from playwright.sync_api import Playwright, Page, sync_playwright

WL_RE = re.compile(r"^(\d+)\s*-\s*(\d+)$")
SCHEDULE_RESULT_RE = re.compile(r"^([WL])\s+(\d+)\s*-\s*(\d+)$", re.I)
# School season pages (public, no hs-vgrant): Record + schedule scores.
SCHOOL_RECORD_RE = re.compile(
    r'prop-label">\s*Record:\s*</span>\s*<span class="prop-val">\s*(\d+)\s*-\s*(\d+)\s*</span>',
    re.I,
)
SCHOOL_SCHEDULE_SCORE_RE = re.compile(
    r'<span class="(?P<cls>win|loss)">(?P<wl>[WL])</span>\s*(?P<a>\d+)\s*-\s*(?P<b>\d+)',
    re.I,
)
SCHOOL_SLUG_HREF_RE = re.compile(r'href="(/school/[^"/]+)"', re.I)
HTTP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
SCRIPT_DIR = Path(__file__).resolve().parent
SITE_ORIGIN = "https://highschoolsports.nj.com"
SCHOOL_DIRECTORY_URL = f"{SITE_ORIGIN}/school"
DEFAULT_SEASON = "2025-2026"
# Conservative defaults matching the player scrape that avoided 429s.
DEFAULT_SCHOOL_DIR_WORKERS = 1
DEFAULT_SCHOOL_DIR_MIN_INTERVAL_SEC = 4.0
DEFAULT_SCHEDULE_MIN_INTERVAL_SEC = 4.0
DEFAULT_SCHEDULE_429_WAIT_SEC = 180.0
DEFAULT_SCHEDULE_MAX_CONSECUTIVE_429 = 3
DEFAULT_STANDINGS_MIN_INTERVAL_SEC = 4.0
_SCHEDULE_PACE_LOCK = Lock()
_SCHEDULE_NEXT_SLOT = 0.0
_STANDINGS_PACE_LOCK = Lock()
_STANDINGS_NEXT_SLOT = 0.0


class RateLimitedError(RuntimeError):
    """NJ.com returned HTTP 429 / Too Many Requests body."""


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _pace_slot(lock: Lock, next_slot_attr: str, interval: float) -> None:
    """Generic monotonic pacing helper (mutates module globals by name)."""
    if interval <= 0:
        return
    g = globals()
    with lock:
        now = time.monotonic()
        wait = g[next_slot_attr] - now
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
        g[next_slot_attr] = now + interval

NJ_BASKETBALL_CONFERENCES: tuple[str, ...] = (
    "BCSL",
    "Big North",
    "Cape-Atlantic",
    "Colonial",
    "CVC",
    "GMC",
    "HCIAL",
    "NJAC",
    "NJIC",
    "Olympic",
    "SEC",
    "Shore",
    "Skyland",
    "Tri-County",
    "UCC",
)

NJ_FOOTBALL_CONFERENCES: tuple[str, ...] = (
    "Big Central",
    "Independent",
    "NJIC",
    "SFC",
    "Shore",
    "WJFL",
)


@dataclass(frozen=True)
class SportSettings:
    key: str
    path_segment: str
    conferences: tuple[str, ...]
    cache_filename: str
    json_filename: str
    csv_filename: str

    @property
    def standings_base(self) -> str:
        return f"{SITE_ORIGIN}/{self.path_segment}/standings/season"

    def school_path_re(self) -> re.Pattern[str]:
        return re.compile(rf"/school/([^/]+)/{re.escape(self.path_segment)}", re.I)

    def conference_standings_url(self, season_id: str, conference: str) -> str:
        return f"{self.standings_base}/{season_id}?" + urlencode({"conference": conference})

    def team_season_url(self, season_id: str, school_slug: str) -> str:
        return f"{SITE_ORIGIN}/school/{school_slug}/{self.path_segment}/season/{season_id}"


SPORT_SETTINGS: dict[str, SportSettings] = {
    "basketball": SportSettings(
        key="basketball",
        path_segment="boysbasketball",
        conferences=NJ_BASKETBALL_CONFERENCES,
        cache_filename="data_cache.json",
        json_filename="teams.json",
        csv_filename="data.csv",
    ),
    "football": SportSettings(
        key="football",
        path_segment="football",
        conferences=NJ_FOOTBALL_CONFERENCES,
        cache_filename="football_data_cache.json",
        json_filename="football_teams.json",
        csv_filename="football_data.csv",
    ),
}

DATA_CACHE_PATH = SCRIPT_DIR / SPORT_SETTINGS["basketball"].cache_filename
STANDINGS_BASE = SPORT_SETTINGS["basketball"].standings_base
NJ_CONFERENCES = NJ_BASKETBALL_CONFERENCES
SCHOOL_PATH_RE = SPORT_SETTINGS["basketball"].school_path_re()
DEFAULT_URL = SPORT_SETTINGS["basketball"].conference_standings_url(DEFAULT_SEASON, "GMC")

# Blocking third-party ad/analytics requests prevents sponsored `hs-offer` rows
# from replacing real standings rows in headless Chromium.
BLOCKED_URL_SUBSTRINGS = (
    "googlesyndication",
    "doubleclick.net",
    "adsafeprotected",
    "adsrvr.org",
    "criteo.com",
    "scorecardresearch",
    "linkedin.com/px",
    "tinypass.com",
    "postrelease.com",
    "rubiconproject",
    "openx.net",
    "liadm.com",
    "crwdcntrl.net",
    "amazon-adsystem",
    "analytics.yahoo",
    "google-analytics.com",
    "googletagmanager.com",
    "matheranalytics",
    "parsely.com",
    "i.matheranalytics",
)

# Standings hydration now depends on Piano / tag-manager bootstrapping. Keep ad
# network noise blocked, but allow those scripts so placeholder tables can fill.
STANDINGS_BLOCKED_URL_SUBSTRINGS = tuple(
    s
    for s in BLOCKED_URL_SUBSTRINGS
    if s
    not in {
        "tinypass.com",
        "googletagmanager.com",
        "google-analytics.com",
    }
)


def get_sport_settings(sport: str) -> SportSettings:
    key = (sport or "basketball").strip().lower()
    if key not in SPORT_SETTINGS:
        raise ValueError(f"Unknown sport {sport!r}; expected one of {sorted(SPORT_SETTINGS)}")
    return SPORT_SETTINGS[key]


def conference_standings_url(season_id: str, conference: str, sport: SportSettings | None = None) -> str:
    return (sport or SPORT_SETTINGS["basketball"]).conference_standings_url(season_id, conference)


def team_season_url(season_id: str, school_slug: str, sport: SportSettings | None = None) -> str:
    return (sport or SPORT_SETTINGS["basketball"]).team_season_url(season_id, school_slug)


def compute_avg_margin(pf: int, pa: int, gp: int) -> float:
    """Average scoring margin per game: (PF - PA) / GP."""
    if gp <= 0:
        raise ValueError("GP must be positive")
    return round((pf - pa) / gp, 3)


def _norm_team_name(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


# Out-of-state labels on NJ.com schedules, e.g. "Eagle Academy (NY)".
_OOS_STATE_PAREN_RE = re.compile(
    r"\((?P<code>"
    r"AL|AK|AZ|AR|CA|CO|CT|DC|DE|FL|GA|HI|IA|ID|IL|IN|KS|KY|LA|MA|MD|ME|MI|MN|MO|"
    r"MS|MT|NC|ND|NE|NH|NM|NV|NY|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VA|VT|WA|WI|WV|WY"
    r")\)\s*$",
    re.I,
)
_CAMPUS_PAREN_RE = re.compile(r"\(([^)]+)\)\s*$")


def _is_out_of_state_opponent_label(name: str) -> bool:
    """True when the schedule label is explicitly tagged with a non-NJ state."""
    return bool(_OOS_STATE_PAREN_RE.search((name or "").strip()))


def _campus_qualifier(norm_name: str) -> str | None:
    m = _CAMPUS_PAREN_RE.search(norm_name or "")
    return m.group(1).strip().lower() if m else None


def _cell_text(cell) -> str:
    return (cell.inner_text() or "").strip()


def _strip_html_tags(s: str) -> str:
    """Remove tags and decode entities (e.g. &#x27; → ')."""
    text = re.sub(r"<[^>]+>", "", s or "").replace("\n", " ")
    return html.unescape(text).strip()


def load_nj_cookies() -> list[dict]:
    """Load NJ.com session cookies for gated conference standings.

    Sources (first match wins):
      1. NJ_COM_COOKIES env — JSON list of Playwright cookie dicts, or a raw
         Cookie header string like ``a=b; c=d``
      2. NJ_COM_COOKIES_FILE env — path to a file with the same contents
      3. ``.nj_cookies.json`` in the repo root (gitignored)

    Export while logged into highschoolsports.nj.com (DevTools → Cookies, or
    copy the request Cookie header). Needs a valid ``hs-vgrant`` when possible.
    """
    raw: str | None = None
    env_val = (os.environ.get("NJ_COM_COOKIES") or "").strip()
    if env_val:
        raw = env_val
    else:
        file_env = (os.environ.get("NJ_COM_COOKIES_FILE") or "").strip()
        candidates: list[Path] = []
        if file_env:
            candidates.append(Path(file_env))
        candidates.append(SCRIPT_DIR / ".nj_cookies.json")
        for path in candidates:
            try:
                if path.is_file():
                    raw = path.read_text(encoding="utf-8").strip()
                    if raw:
                        break
            except OSError:
                continue
    if not raw:
        return []
    return _parse_nj_cookie_payload(raw)


def _parse_nj_cookie_payload(raw: str) -> list[dict]:
    text = raw.strip()
    if not text:
        return []
    if text[0] in "[{":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid NJ_COM_COOKIES JSON: {exc}") from exc
        if isinstance(data, dict) and "cookies" in data:
            data = data["cookies"]
        if not isinstance(data, list):
            raise ValueError("NJ_COM_COOKIES JSON must be a list of cookie objects.")
        out: list[dict] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            value = item.get("value")
            if not name or value is None:
                continue
            cookie = {
                "name": name,
                "value": str(value),
                "domain": str(item.get("domain") or ".nj.com"),
                "path": str(item.get("path") or "/"),
            }
            if item.get("expires") is not None:
                try:
                    cookie["expires"] = float(item["expires"])
                except (TypeError, ValueError):
                    pass
            if "httpOnly" in item:
                cookie["httpOnly"] = bool(item["httpOnly"])
            if "secure" in item:
                cookie["secure"] = bool(item["secure"])
            if item.get("sameSite") in {"Strict", "Lax", "None"}:
                cookie["sameSite"] = item["sameSite"]
            out.append(cookie)
        return out

    # Raw Cookie header: "name=value; name2=value2"
    out = []
    for part in text.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if not name:
            continue
        out.append(
            {
                "name": name,
                "value": value.strip(),
                "domain": ".nj.com",
                "path": "/",
            }
        )
    return out


def nj_cookie_header(cookies: list[dict] | None = None) -> str | None:
    cookies = cookies if cookies is not None else load_nj_cookies()
    if not cookies:
        return None
    return "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("name"))


def _http_get_text(
    url: str,
    timeout_sec: int = 45,
    *,
    retries: int = 4,
) -> str | None:
    """GET HTML/text without requiring standings grant. Returns None on errors.

    Retries on 429/5xx with short exponential backoff.
    """
    headers = {
        "User-Agent": HTTP_UA,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
    }
    cookie_header = nj_cookie_header()
    if cookie_header:
        headers["Cookie"] = cookie_header
    delay = 2.0
    for attempt in range(max(1, retries)):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code in {429, 500, 502, 503, 504} and attempt + 1 < retries:
                ra = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    sleep_for = float(ra) if ra else delay
                except ValueError:
                    sleep_for = delay
                # Cap matches player/SOS 429 waits (default 180s).
                max_sleep = _env_float(
                    "NJ_SCHEDULE_429_WAIT_SEC", DEFAULT_SCHEDULE_429_WAIT_SEC
                )
                time.sleep(max(0.5, min(sleep_for, max(15.0, max_sleep))))
                delay = min(delay * 2.0, max(15.0, max_sleep))
                continue
            return None
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt + 1 < retries:
                time.sleep(delay)
                delay = min(delay * 2, 15.0)
                continue
            return None
    return None


def _seed_slug_path(sport: SportSettings) -> Path:
    if sport.key == "football":
        return SCRIPT_DIR / "school_slugs_football.json"
    return SCRIPT_DIR / "school_slugs_boysbasketball.json"


def _load_cached_school_slugs(sport: SportSettings | None = None) -> list[str]:
    """Reuse School_Slug values from seed file + local season caches."""
    sport = sport or SPORT_SETTINGS["basketball"]
    seen: set[str] = set()
    out: list[str] = []

    def _add(slug: str) -> None:
        slug = (slug or "").strip()
        if slug and slug not in seen:
            seen.add(slug)
            out.append(slug)

    seed_path = _seed_slug_path(sport)
    if seed_path.is_file():
        try:
            raw = json.loads(seed_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = None
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str):
                    _add(item)
                elif isinstance(item, dict):
                    _add(str(item.get("School_Slug") or item.get("slug") or ""))

    patterns = (
        "data_cache_*.json",
        "player_data_cache_*.json",
        sport.cache_filename,
    )
    if sport.key == "football":
        patterns = (
            "football_data_cache_*.json",
            sport.cache_filename,
        )
    for pattern in patterns:
        for path in sorted(SCRIPT_DIR.glob(pattern)):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            rows: list = []
            if isinstance(raw, dict):
                for key in ("teams", "players"):
                    val = raw.get(key)
                    if isinstance(val, list):
                        rows.extend(val)
            elif isinstance(raw, list):
                rows = raw
            for row in rows:
                if not isinstance(row, dict):
                    continue
                _add(str(row.get("School_Slug") or ""))
    return out


def list_school_slugs(
    timeout_sec: int = 60,
    sport: SportSettings | None = None,
) -> list[str]:
    """School slugs from seed/caches merged with the public /school directory.

    Directory pass picks up newly added schools; seed/cache fills gaps if the
    directory request fails. Set ``NJ_SCHOOL_SLUG_SOURCE=seed`` to skip the
    directory listing.
    """
    seen: set[str] = set()
    out: list[str] = []

    def _add(slug: str) -> None:
        slug = (slug or "").strip()
        if slug and slug not in seen:
            seen.add(slug)
            out.append(slug)

    for slug in _load_cached_school_slugs(sport):
        _add(slug)

    source = (os.environ.get("NJ_SCHOOL_SLUG_SOURCE") or "all").strip().lower()
    if source in {"seed", "cache", "seed-only", "seed_only"}:
        if not out:
            print(
                "scraper: NJ_SCHOOL_SLUG_SOURCE=seed but no seed/cache slugs found",
                file=sys.stderr,
            )
        else:
            print(
                f"scraper: using seed/cache slugs only ({len(out)}); "
                "skipping /school directory",
                file=sys.stderr,
            )
        return out

    html = _http_get_text(SCHOOL_DIRECTORY_URL, timeout_sec=timeout_sec)
    if html:
        before = len(out)
        for href in SCHOOL_SLUG_HREF_RE.findall(html):
            _add(href.rstrip("/").split("/")[-1])
        print(
            f"scraper: school directory added {len(out) - before} slugs "
            f"(total {len(out)})",
            file=sys.stderr,
        )
    elif not out:
        print(
            "scraper: school directory unavailable and no cached slugs found",
            file=sys.stderr,
        )
    return out


def _conference_from_school_season_html(html: str, sport: SportSettings) -> str:
    seg = re.escape(sport.path_segment)
    m = re.search(
        rf"/{seg}/standings/season/[^\"'?]+(?:\?|&amp;)conference=([^\"'&]+)",
        html,
        re.I,
    )
    if m:
        return unquote_plus(m.group(1).replace("+", " ")).strip()
    m = re.search(
        r'prop-label[^>]*>\s*League:\s*</span>\s*<span[^>]*>\s*\d+\s*-\s*\d+\s+in\s+'
        r"([A-Za-z0-9][A-Za-z0-9 ./-]*)",
        html,
        re.I,
    )
    if m:
        return m.group(1).split("-")[0].strip()
    return ""


def _pf_pa_from_school_schedule_html(html: str) -> tuple[int, int, int]:
    """Sum PF/PA from SSR schedule cells. Scores are winner-loser on NJ.com."""
    pf = pa = games = 0
    for m in SCHOOL_SCHEDULE_SCORE_RE.finditer(html):
        won = m.group("wl").upper() == "W" or m.group("cls").lower() == "win"
        a, b = int(m.group("a")), int(m.group("b"))
        # Winner-loser display: W team-opp, L opp-team.
        if won:
            team_pf, team_pa = a, b
        else:
            team_pf, team_pa = b, a
        pf += team_pf
        pa += team_pa
        games += 1
    return pf, pa, games


def _parse_team_from_school_season_html(
    html: str,
    school_slug: str,
    sport: SportSettings,
) -> dict[str, str | int | float] | None:
    """Build a standings-like row from a public school season page."""
    if not html:
        return None
    if sport.path_segment == "boysbasketball":
        if "Boys Basketball" not in html and "boys basketball" not in html.lower():
            return None
    elif sport.path_segment not in html:
        return None

    record = SCHOOL_RECORD_RE.search(html)
    pf, pa, scored_games = _pf_pa_from_school_schedule_html(html)
    if record:
        wins, losses = int(record.group(1)), int(record.group(2))
    elif scored_games > 0:
        wins = losses = 0
        for m in SCHOOL_SCHEDULE_SCORE_RE.finditer(html):
            if m.group("wl").upper() == "W" or m.group("cls").lower() == "win":
                wins += 1
            else:
                losses += 1
    else:
        return None

    gp = wins + losses
    if gp <= 0:
        return None
    if scored_games <= 0:
        pf = pa = 0

    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S | re.I)
    team = _strip_html_tags(h1.group(1)) if h1 else ""
    if not team:
        team = school_slug.replace("-", " ").strip()
    if not team:
        return None

    margin = compute_avg_margin(pf, pa, gp) if (pf or pa) else 0.0
    win_pct = round(wins / gp, 4)
    conference = _conference_from_school_season_html(html, sport)
    row: dict[str, str | int | float] = {
        "Team": team,
        "Wins": wins,
        "Losses": losses,
        "GP": gp,
        "Win_Pct": win_pct,
        "PF": pf,
        "PA": pa,
        "Avg_Margin": margin,
        "School_Slug": school_slug,
    }
    if conference:
        row["Conference"] = conference
    return row


def scrape_teams_from_school_directory(
    season_id: str,
    sport: SportSettings | None = None,
    *,
    workers: int = DEFAULT_SCHOOL_DIR_WORKERS,
    timeout_sec: int = 45,
) -> list[dict]:
    """Build team rows from public /school/{slug}/…/season pages (cookie-free).

    NJ.com withholds conference standings HTML without an ``hs-vgrant`` cookie, but
    individual school season pages (record + schedule scores + conference link)
    remain publicly readable. This rebuilds the same team list without Auth0.
    """
    sport = sport or SPORT_SETTINGS["basketball"]
    slugs = list_school_slugs(timeout_sec=max(30, timeout_sec), sport=sport)
    if not slugs:
        print("scraper: no school slugs from directory or local caches", file=sys.stderr)
        return []

    workers = max(1, min(workers, 8))
    min_interval = max(
        0.0,
        _env_float(
            "NJ_SCHOOL_DIR_MIN_INTERVAL_SEC", DEFAULT_SCHOOL_DIR_MIN_INTERVAL_SEC
        ),
    )
    max_consecutive_429 = max(
        1,
        _env_int(
            "NJ_SCHEDULE_MAX_CONSECUTIVE_429", DEFAULT_SCHEDULE_MAX_CONSECUTIVE_429
        ),
    )
    pace_lock = Lock()
    next_slot: dict[str, float] = {"t": 0.0, "interval": min_interval}
    rate_limit_state: dict[str, int] = {"consecutive": 0, "abort": 0}
    print(
        f"scraper: school-directory scrape for {sport.key} {season_id} "
        f"({len(slugs)} schools, {workers} workers, "
        f"min interval {min_interval:.2f}s)",
        file=sys.stderr,
    )

    def _pace() -> None:
        interval = next_slot["interval"]
        if interval <= 0:
            return
        with pace_lock:
            now = time.monotonic()
            wait = next_slot["t"] - now
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            next_slot["t"] = now + interval

    def _one(slug: str) -> tuple[str, dict | None, str]:
        if rate_limit_state["abort"]:
            return slug, None, "abort"
        _pace()
        url = sport.team_season_url(season_id, slug)
        html = _http_get_text(url, timeout_sec=timeout_sec, retries=8)
        if html is None:
            return slug, None, "fetch"
        if _looks_rate_limited_html(html):
            wait_s = _429_wait_sec()
            print(
                f"scraper: rate limited on school page {slug}; "
                f"sleeping {wait_s:.0f}s then retry",
                file=sys.stderr,
            )
            time.sleep(wait_s)
            html = _http_get_text(url, timeout_sec=timeout_sec, retries=3)
            if html is None or _looks_rate_limited_html(html):
                with pace_lock:
                    rate_limit_state["consecutive"] += 1
                    if rate_limit_state["consecutive"] >= max_consecutive_429:
                        rate_limit_state["abort"] = 1
                return slug, None, "429"
        with pace_lock:
            rate_limit_state["consecutive"] = 0
        row = _parse_team_from_school_season_html(html, slug, sport)
        if row:
            return slug, row, "ok"
        return slug, None, "empty"

    def _run_batch(batch: list[str], *, label: str) -> tuple[list[dict], list[str]]:
        found: list[dict] = []
        failed: list[str] = []
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_one, slug): slug for slug in batch}
            for fut in as_completed(futures):
                done += 1
                slug = futures[fut]
                try:
                    _slug, row, status = fut.result()
                except Exception as exc:
                    failed.append(slug)
                    print(
                        f"scraper: school page failed for {slug}: {exc}",
                        file=sys.stderr,
                    )
                    continue
                if status in {"fetch", "429", "abort"}:
                    failed.append(slug)
                    if status == "429" and rate_limit_state["abort"]:
                        print(
                            "scraper: aborting school-directory after repeated 429s",
                            file=sys.stderr,
                        )
                        for fut2 in futures:
                            fut2.cancel()
                        break
                elif row:
                    found.append(row)
                if done % 50 == 0 or done == len(batch):
                    print(
                        f"scraper: {label} progress {done}/{len(batch)} "
                        f"({len(found)} teams, {len(failed)} fetch failures)",
                        file=sys.stderr,
                    )
        return found, failed

    next_slot["interval"] = min_interval
    merged, failed_slugs = _run_batch(slugs, label="school-directory")

    print(
        f"scraper: school-directory found {len(merged)} teams with records "
        f"({len(failed_slugs)} fetch failures)",
        file=sys.stderr,
    )
    if sport.key == "basketball" and 0 < len(merged) < 200:
        print(
            "scraper: warning — basketball team count looks low; "
            "NJ.com may still be rate-limiting. Retry or set NJ_COM_COOKIES "
            "for the gated standings fallback.",
            file=sys.stderr,
        )
    return _dedupe_across_conferences(merged)


def _fetch_standings_html(url: str, timeout_sec: int = 60) -> str:
    headers = {
        "User-Agent": HTTP_UA,
    }
    cookie_header = nj_cookie_header()
    if cookie_header:
        headers["Cookie"] = cookie_header
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return resp.read().decode("utf-8", "replace")


def _extract_rows_from_standings_html(html: str, sport: SportSettings) -> list[dict[str, str | int | float]]:
    """Parse team rows from standings HTML (SSR or hydrated markup)."""
    rows_out: list[dict[str, str | int | float]] = []
    seg = re.escape(sport.path_segment)
    link_pat = re.compile(
        rf'href="/school/([^/]+)/{seg}(?:/[^"]*)?"[^>]*>([^<]+)</a>',
        re.I,
    )
    for tr_html in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I):
        tr_lower = tr_html.lower()
        # Placeholder ad shells use hs-offer with em-dashes; real hydrated rows may
        # keep that class, so only skip division headers here.
        if "group-header" in tr_lower:
            continue
        link_m = link_pat.search(tr_html)
        if not link_m:
            continue
        slug = link_m.group(1)
        team = _strip_html_tags(link_m.group(2))
        if not team or team.upper() in ("TEAM", "SCHOOL"):
            continue
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr_html, re.S | re.I)
        texts = [_strip_html_tags(t) for t in tds]
        if len(texts) < 3:
            continue
        wl_idx = next((i for i, t in enumerate(texts) if WL_RE.match(t or "")), None)
        if wl_idx is None:
            continue
        w_m = WL_RE.match(texts[wl_idx])
        if not w_m:
            continue
        wins, losses = int(w_m.group(1)), int(w_m.group(2))
        gp = wins + losses
        if gp <= 0:
            continue
        pf = _parse_int(texts[-2])
        pa = _parse_int(texts[-1])
        if pf is None or pa is None:
            continue
        margin = compute_avg_margin(pf, pa, gp)
        win_pct = round(wins / gp, 4) if gp else 0.0
        rows_out.append(
            {
                "Team": team,
                "Wins": wins,
                "Losses": losses,
                "GP": gp,
                "Win_Pct": win_pct,
                "PF": pf,
                "PA": pa,
                "Avg_Margin": margin,
                "School_Slug": slug,
            }
        )
    return rows_out


def _parse_int(s: str) -> int | None:
    try:
        return int(re.sub(r"[^\d-]", "", s))
    except ValueError:
        return None


def _slug_from_href(href: str | None, sport: SportSettings | None = None) -> str:
    if not href:
        return ""
    m = (sport or SPORT_SETTINGS["basketball"]).school_path_re().search(href)
    return m.group(1) if m else ""


def _row_is_data_row(cells: list[str]) -> bool:
    if len(cells) < 3:
        return False
    if WL_RE.match(cells[1] or ""):
        return True
    return False


def _extract_rows_from_table_html(
    frame,
    sport: SportSettings | None = None,
) -> list[dict[str, str | int | float]]:
    """Parse standings-like tables: Team, W-L, ..., PF, PA (last two numeric)."""
    rows_out: list[dict[str, str | int | float]] = []
    tables = frame.locator("table")
    count = tables.count()
    for i in range(count):
        table = tables.nth(i)
        trs = table.locator("tr")
        n = trs.count()
        for r in range(n):
            row = trs.nth(r)
            cls = (row.get_attribute("class") or "").lower()
            # Division headers only. Hydrated standings may retain hs-offer class.
            if "group-header" in cls:
                continue
            tds = row.locator("td, th")
            m = tds.count()
            if m < 9:
                continue
            texts = [_cell_text(tds.nth(j)) for j in range(m)]
            if not _row_is_data_row(texts):
                continue
            w_m = WL_RE.match(texts[1])
            if not w_m:
                continue
            wins, losses = int(w_m.group(1)), int(w_m.group(2))
            gp = wins + losses
            if gp <= 0:
                continue
            pf = _parse_int(texts[-2])
            pa = _parse_int(texts[-1])
            if pf is None or pa is None:
                continue
            team = texts[0].replace("\n", " ").strip()
            if not team or team.upper() in ("TEAM", "SCHOOL") or team in {"—", "-", "–"}:
                continue
            margin = compute_avg_margin(pf, pa, gp)
            first_cell = row.locator("td").first
            href = None
            if first_cell.count() > 0:
                al = first_cell.locator("a")
                if al.count() > 0:
                    href = al.first.get_attribute("href")
            school_slug = _slug_from_href(href, sport)
            win_pct = round(wins / gp, 4) if gp else 0.0
            rows_out.append(
                {
                    "Team": team,
                    "Wins": wins,
                    "Losses": losses,
                    "GP": gp,
                    "Win_Pct": win_pct,
                    "PF": pf,
                    "PA": pa,
                    "Avg_Margin": margin,
                    "School_Slug": school_slug,
                }
            )
    return rows_out


def _dedupe_within_page(rows: list[dict]) -> list[dict]:
    by_team: dict[str, dict] = {}
    for row in rows:
        by_team[row["Team"]] = row
    return list(by_team.values())


def _dedupe_across_conferences(rows: list[dict]) -> list[dict]:
    """Same team name in multiple conferences: larger GP wins; tie-breaker prefers row with School_Slug."""
    by_team: dict[str, dict] = {}
    for row in rows:
        name = row["Team"]
        if name not in by_team:
            by_team[name] = row
            continue
        cur = by_team[name]
        rgp, cgp = int(row["GP"]), int(cur["GP"])
        if rgp > cgp:
            by_team[name] = row
        elif rgp < cgp:
            continue
        else:
            rs = (row.get("School_Slug") or "").strip()
            cs = (cur.get("School_Slug") or "").strip()
            if rs and not cs:
                by_team[name] = row
    return list(by_team.values())


def _conference_from_standings_url(url: str) -> str | None:
    vals = parse_qs(urlparse(url).query).get("conference")
    return vals[0] if vals else None


def _route_handler(route):
    u = route.request.url
    if any(s in u for s in BLOCKED_URL_SUBSTRINGS):
        return route.abort()
    return route.continue_()


def _standings_route_handler(route):
    """Block ad networks on standings pages, but keep Piano/GTM for table hydration."""
    u = route.request.url
    if any(s in u for s in STANDINGS_BLOCKED_URL_SUBSTRINGS):
        return route.abort()
    return route.continue_()


def _schedule_route_handler(route):
    """Block ads/analytics plus heavy assets on schedule pages (faster loads; DOM text unchanged)."""
    req = route.request
    u = req.url
    if any(s in u for s in BLOCKED_URL_SUBSTRINGS):
        return route.abort()
    if req.resource_type in ("image", "font", "media"):
        return route.abort()
    return route.continue_()


DEFAULT_CHROME_CDP = "http://127.0.0.1:9333"


def chrome_cdp_endpoint() -> str | None:
    """Return CDP URL if set (e.g. http://127.0.0.1:9333), else None."""
    raw = (os.environ.get("NJ_CHROME_CDP") or "").strip()
    return raw or None


def _cdp_browser_identity(cdp: str) -> str:
    """Read /json/version Browser field (e.g. 'Chrome/131.0.0.0')."""
    version_url = cdp.rstrip("/") + "/json/version"
    try:
        with urllib.request.urlopen(version_url, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return str(data.get("Browser") or data.get("User-Agent") or "")
    except Exception as exc:
        raise RuntimeError(
            f"Could not reach CDP endpoint {cdp} ({exc}). "
            "Run scripts/start_chrome_debug.ps1, then set "
            f"NJ_CHROME_CDP={DEFAULT_CHROME_CDP}."
        ) from exc


def _assert_cdp_is_chrome(cdp: str) -> str:
    """Fail fast if port points at Edge WebView / Lenovo / non-Chrome."""
    identity = _cdp_browser_identity(cdp)
    # Real Chrome reports "Chrome/…"; Edge WebView reports "Edg/…" or similar.
    if "Chrome/" not in identity:
        raise RuntimeError(
            f"CDP at {cdp} is not Google Chrome (got {identity!r}). "
            "On many Windows PCs port 9222 is taken by msedgewebview2 "
            "(Lenovo Vantage, etc.), so the scraper attaches to the wrong app. "
            "Close Chrome fully, run scripts/start_chrome_debug.ps1 "
            f"(uses port 9333), then set NJ_CHROME_CDP={DEFAULT_CHROME_CDP}."
        )
    return identity


def _new_cdp_page(context):
    """Open a fresh tab in the attached Chrome profile (shares login cookies).

    Reusing an already-open standings tab caused net::ERR_BLOCKED_BY_RESPONSE /
    Frame was detached when Playwright navigated conference URLs. A new tab in
    the same context keeps hs-vgrant and avoids fighting the live page.
    """
    page = context.new_page()
    print("scraper: opened new Chrome tab (same login profile)", file=sys.stderr)
    return page


def _launch_context_page(p: Playwright, *, standings: bool = False):
    """Launch Playwright page.

    Returns ``(browser, context, page, owns_browser, created_page)``.
    When ``NJ_CHROME_CDP`` is set, attaches to your open Chrome (live login /
    hs-vgrant). In that mode ``owns_browser`` is False — disconnect only;
    close the page only if we created it.
    """
    cdp = chrome_cdp_endpoint()
    if cdp:
        identity = _assert_cdp_is_chrome(cdp)
        print(
            f"scraper: attaching to open Chrome via CDP ({cdp}) [{identity}]",
            file=sys.stderr,
        )
        try:
            browser = p.chromium.connect_over_cdp(cdp)
        except Exception as exc:
            raise RuntimeError(
                f"Could not connect to Chrome at {cdp}. "
                "Close Chrome fully, then run scripts/start_chrome_debug.ps1 "
                f"(or start Chrome with --remote-debugging-port=9333), "
                "sign into NJ.com standings, and retry."
            ) from exc
        if not browser.contexts:
            context = browser.new_context()
        else:
            context = browser.contexts[0]
        # Fresh tab + no route.abort in CDP mode — route filtering can make
        # Chromium report net::ERR_BLOCKED_BY_RESPONSE on main-frame navigations.
        page = _new_cdp_page(context)
        print(
            "scraper: using your open Chrome session (no cookie file needed for standings)",
            file=sys.stderr,
        )
        return browser, context, page, False, True

    browser = p.chromium.launch(headless=True)
    context = browser.new_context(
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1400, "height": 900},
    )
    cookies = load_nj_cookies()
    if cookies:
        try:
            # Playwright requires a URL origin before adding host-only cookies.
            context.add_cookies(cookies)
            print(
                f"scraper: loaded {len(cookies)} NJ.com cookie(s) for authenticated scrape",
                file=sys.stderr,
            )
        except Exception as exc:
            print(f"scraper: failed to apply NJ.com cookies: {exc}", file=sys.stderr)
    elif standings:
        print(
            "scraper: no NJ_COM_COOKIES set; standings may stay empty for guests. "
            f"Or set NJ_CHROME_CDP={DEFAULT_CHROME_CDP} to use open Chrome.",
            file=sys.stderr,
        )
    page = context.new_page()
    page.route("**/*", _standings_route_handler if standings else _route_handler)
    return browser, context, page, True, True


def _close_launch(
    browser, context, page, owns_browser: bool, created_page: bool = True
) -> None:
    """Close page we created; only close context/browser when we launched them."""
    if created_page:
        try:
            page.close()
        except Exception:
            pass
    if not owns_browser:
        # Disconnect Playwright from Chrome without quitting the user's browser.
        try:
            browser.close()
        except Exception:
            pass
        return
    try:
        context.close()
    except Exception:
        pass
    try:
        browser.close()
    except Exception:
        pass


def _wait_for_standings_rows(page: Page, timeout_ms: int) -> bool:
    """Wait until hydrated standings expose school links (not just placeholders)."""
    # Cap hard — empty/gated pages should fail fast, not burn 60s+ per conference.
    wait_ms = max(3000, min(timeout_ms, 20000))
    try:
        page.wait_for_selector("table a[href*='/school/']", timeout=wait_ms)
        return True
    except Exception:
        return False


def _click_overall_standings_tab(page: Page) -> None:
    """Some seasons hide Overall behind a tab; clicking can force a re-render."""
    for label in ("Overall", "By Division"):
        try:
            btn = page.get_by_role("button", name=label)
            if btn.count() > 0:
                btn.first.click(timeout=1500)
                page.wait_for_timeout(800)
        except Exception:
            continue


def _collect_standings_rows_from_page(page: Page, sport: SportSettings) -> list[dict]:
    all_rows: list[dict] = []
    for frame in page.frames:
        try:
            all_rows.extend(_extract_rows_from_table_html(frame, sport))
        except Exception:
            continue
    if all_rows:
        return all_rows
    # Fallback: parse current HTML after hydration.
    try:
        return _extract_rows_from_standings_html(page.content(), sport)
    except Exception:
        return []


def _scrape_standings_page(
    page: Page,
    url: str,
    timeout_ms: int,
    sport: SportSettings | None = None,
) -> list[dict]:
    sport = sport or SPORT_SETTINGS["basketball"]
    # Cookie-file HTTP path often fails while a live Chrome session works — skip
    # HTTP when attached via CDP so we always use the open browser.
    if not chrome_cdp_endpoint():
        http_timeout = max(10, min(timeout_ms // 1000, 20))
        try:
            html = _fetch_standings_html(url, timeout_sec=http_timeout)
            http_rows = _extract_rows_from_standings_html(html, sport)
            if http_rows:
                return _dedupe_within_page(http_rows)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            print(f"scraper: HTTP standings fetch failed for {url!r}: {e}", file=sys.stderr)

    goto_ms = max(15000, min(timeout_ms, 45000))
    # CDP / live Chrome: "commit" is more reliable than domcontentloaded when
    # Piano iframes keep the load event busy; retry once on blocked/detached.
    wait_until = "commit" if chrome_cdp_endpoint() else "domcontentloaded"
    wait_s = _429_wait_sec()

    def _goto_standings() -> None:
        _standings_pace()
        page.goto(url, wait_until=wait_until, timeout=goto_ms)
        try:
            html = page.content()
        except Exception:
            html = ""
        if _looks_rate_limited_html(html):
            raise RateLimitedError(f"429 Too Many Requests for {url}")

    try:
        _goto_standings()
    except RateLimitedError:
        print(
            f"scraper: rate limited on standings {url!r}; "
            f"sleeping {wait_s:.0f}s then retry",
            file=sys.stderr,
        )
        time.sleep(wait_s)
        _goto_standings()
    except Exception as e:
        msg = str(e)
        print(f"scraper: page.goto timed out/failed for {url!r}: {e}", file=sys.stderr)
        if chrome_cdp_endpoint() and (
            "ERR_BLOCKED_BY_RESPONSE" in msg
            or "Frame was detached" in msg
            or "Target closed" in msg
        ):
            try:
                _standings_pace()
                page.goto(url, wait_until="commit", timeout=goto_ms)
            except Exception as e2:
                print(
                    f"scraper: page.goto retry failed for {url!r}: {e2}",
                    file=sys.stderr,
                )
                return []
        else:
            return []
    try:
        page.wait_for_selector("table", timeout=min(goto_ms, 15000))
    except Exception:
        pass
    _click_overall_standings_tab(page)
    hydrated = _wait_for_standings_rows(page, min(timeout_ms, 20000))
    if not hydrated:
        page.wait_for_timeout(1500)
        _wait_for_standings_rows(page, 8000)

    all_rows = _collect_standings_rows_from_page(page, sport)
    return _dedupe_within_page(all_rows)


def _opponent_name_from_schedule_row(row) -> str:
    link = row.locator("a[href^='/game/']").first
    if link.count() == 0:
        return ""
    name_el = link.locator("span.ml-1")
    if name_el.count() > 0:
        return name_el.inner_text().strip()
    img = link.locator("img")
    if img.count() > 0:
        return (img.get_attribute("alt") or "").strip()
    return ""


def _home_away_from_schedule_row(row) -> bool | None:
    """True=home, False=away from NJ.com '@' / 'vs.' marker on the opponent cell."""
    tds = row.locator("td")
    if tds.count() < 2:
        return None
    opp_cell = tds.nth(1)
    marker = opp_cell.locator("span.mr-2").first
    if marker.count() > 0:
        text = marker.inner_text().strip().lower()
        if text.startswith("@"):
            return False
        if text.startswith("vs"):
            return True
    raw = opp_cell.inner_text().strip().lower()
    if raw.startswith("@"):
        return False
    if raw.startswith("vs"):
        return True
    return None


def _parse_schedule_game_row(row) -> dict | None:
    """Parse one schedule row; returns game dict or None if opponent missing."""
    opponent = _opponent_name_from_schedule_row(row)
    if not opponent:
        return None
    game: dict = {"Opponent": opponent}
    home = _home_away_from_schedule_row(row)
    if home is not None:
        game["Home"] = home
    tds = row.locator("td")
    n = tds.count()
    if n >= 1:
        date_text = tds.nth(0).inner_text().strip()
        # Common NJ.com formats: "12/15/2025", "Dec 15", "Fri, Dec 15"
        date_text = re.sub(r"\s+", " ", date_text)
        date_text = re.sub(
            r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*,\s*",
            "",
            date_text,
            flags=re.I,
        )
        if date_text:
            game["Date"] = date_text
    if n >= 3:
        result_text = tds.nth(2).inner_text().strip()
        m = SCHEDULE_RESULT_RE.match(result_text)
        if m:
            # NJ.com schedule scores are winner-loser (W team-opp, L opp-team).
            a, b = int(m.group(2)), int(m.group(3))
            won = m.group(1).upper() == "W"
            pf, pa = (a, b) if won else (b, a)
            game["Won"] = won
            game["PF"] = pf
            game["PA"] = pa
            game["Margin"] = pf - pa
    return game


def repair_winner_loser_game_scores(teams: list[dict]) -> int:
    """Fix Games where losses still store winner-loser as PF/PA (PF > PA on an L).

    Returns the number of game rows corrected. Recomputes team PF/PA/Avg_Margin
    from all completed games when any row on that team was fixed.
    """
    fixed = 0
    for team in teams:
        games = team.get("Games")
        if not isinstance(games, list) or not games:
            continue
        team_fixed = 0
        for game in games:
            if not isinstance(game, dict):
                continue
            if game.get("Won") is not False:
                continue
            pf = game.get("PF")
            pa = game.get("PA")
            try:
                pf_i, pa_i = int(pf), int(pa)
            except (TypeError, ValueError):
                continue
            if pf_i <= pa_i:
                continue
            game["PF"], game["PA"] = pa_i, pf_i
            game["Margin"] = pa_i - pf_i
            team_fixed += 1
        if not team_fixed:
            continue
        fixed += team_fixed
        completed = [
            g
            for g in games
            if isinstance(g, dict) and g.get("PF") is not None and g.get("PA") is not None
        ]
        if not completed:
            continue
        pf_tot = sum(int(g["PF"]) for g in completed)
        pa_tot = sum(int(g["PA"]) for g in completed)
        gp = len(completed)
        team["PF"] = pf_tot
        team["PA"] = pa_tot
        team["Avg_Margin"] = round((pf_tot - pa_tot) / gp, 3) if gp else 0.0
    return fixed


def _schedule_pace(min_interval: float | None = None) -> None:
    """Space schedule page loads (shared across Playwright worker threads)."""
    interval = (
        DEFAULT_SCHEDULE_MIN_INTERVAL_SEC
        if min_interval is None
        else min_interval
    )
    interval = max(0.0, _env_float("NJ_SCHEDULE_MIN_INTERVAL_SEC", interval))
    _pace_slot(_SCHEDULE_PACE_LOCK, "_SCHEDULE_NEXT_SLOT", interval)


def _standings_pace(min_interval: float | None = None) -> None:
    """Space conference standings navigations (team scraper)."""
    interval = (
        DEFAULT_STANDINGS_MIN_INTERVAL_SEC
        if min_interval is None
        else min_interval
    )
    interval = max(0.0, _env_float("NJ_STANDINGS_MIN_INTERVAL_SEC", interval))
    _pace_slot(_STANDINGS_PACE_LOCK, "_STANDINGS_NEXT_SLOT", interval)


def _looks_rate_limited_html(html: str | None) -> bool:
    if not html:
        return False
    low = html.lower()
    return "429" in html[:800] and (
        "too many requests" in low or "rate limit" in low
    )


def _429_wait_sec() -> float:
    return max(15.0, _env_float("NJ_SCHEDULE_429_WAIT_SEC", DEFAULT_SCHEDULE_429_WAIT_SEC))


def scrape_schedule_games(
    page: Page,
    season_id: str,
    school_slug: str,
    timeout_ms: int,
    sport: SportSettings | None = None,
) -> list[dict]:
    """Completed and scheduled games from the team season schedule table."""
    url = team_season_url(season_id, school_slug, sport)
    goto_ms = max(10000, min(timeout_ms, 45000))
    wait_s = _429_wait_sec()

    def _goto_once() -> None:
        _schedule_pace()
        page.goto(url, wait_until="domcontentloaded", timeout=goto_ms)
        try:
            html = page.content()
        except Exception:
            html = ""
        if _looks_rate_limited_html(html):
            raise RateLimitedError(f"429 Too Many Requests for {url}")

    try:
        _goto_once()
    except RateLimitedError:
        print(
            f"scraper: rate limited on schedule {school_slug}; "
            f"sleeping {wait_s:.0f}s then retry",
            file=sys.stderr,
        )
        time.sleep(wait_s)
        _goto_once()
    except Exception as e:
        print(
            f"scraper: schedule goto failed for {school_slug}: {e}",
            file=sys.stderr,
        )
        return []
    page.wait_for_timeout(500)
    try:
        page.wait_for_selector(
            "tr:has(a[href*='/game/'])",
            timeout=min(timeout_ms, 12000),
        )
    except Exception:
        pass
    rows = page.locator("tr:has(a[href*='/game/'])")
    k = rows.count()
    games: list[dict] = []
    seen: set[tuple[str, int, int]] = set()
    for i in range(k):
        row = rows.nth(i)
        game = _parse_schedule_game_row(row)
        if not game:
            continue
        if "PF" in game and "PA" in game:
            key = (_norm_team_name(game["Opponent"]), int(game["PF"]), int(game["PA"]))
            if key in seen:
                continue
            seen.add(key)
        games.append(game)
    return games


def scrape_schedule_opponent_names(
    page: Page,
    season_id: str,
    school_slug: str,
    timeout_ms: int,
    sport: SportSettings | None = None,
) -> list[str]:
    """Opponent display names from the team season schedule table."""
    names: list[str] = []
    seen: set[str] = set()
    for game in scrape_schedule_games(page, season_id, school_slug, timeout_ms, sport):
        key = _norm_team_name(game["Opponent"])
        if key in seen:
            continue
        seen.add(key)
        names.append(game["Opponent"])
    return names


def _resolve_opponent_to_slug(opponent_name: str, slug_by_norm: dict[str, str], norm_list: list[str]) -> str | None:
    """Map schedule opponent label to a School_Slug from our standings set.

    Out-of-state labels (e.g. ``Eagle Academy (NY)``) never match. Campus
    qualifiers like ``(Met.)`` / ``(Hamm.)`` must agree — no fuzzy cross-match.
    """
    raw = (opponent_name or "").strip()
    if not raw:
        return None
    # Explicit non-NJ state tag → national / out-of-state (no SOS credit).
    if _is_out_of_state_opponent_label(raw):
        return None

    o = _norm_team_name(raw)
    if not o:
        return None
    if o in slug_by_norm:
        return slug_by_norm[o]

    o_qual = _campus_qualifier(o)

    # Substring match only when campus qualifiers are compatible.
    for tn, slug in slug_by_norm.items():
        if len(o) < 8 or len(tn) < 8:
            continue
        if not (o in tn or tn in o):
            continue
        if abs(len(tn) - len(o)) > 24:
            continue
        tn_qual = _campus_qualifier(tn)
        if o_qual or tn_qual:
            if o_qual != tn_qual:
                continue
        return slug

    # Fuzzy match: never across different campus tags; stricter cutoff with a tag.
    candidates = norm_list
    if o_qual:
        candidates = [n for n in norm_list if _campus_qualifier(n) == o_qual]
        if not candidates:
            return None
        cutoff = 0.9
    else:
        # Unqualified names must not fuzzy onto a tagged campus school.
        candidates = [n for n in norm_list if _campus_qualifier(n) is None]
        cutoff = 0.88
    close = get_close_matches(o, candidates, n=1, cutoff=cutoff)
    if close:
        return slug_by_norm.get(close[0])
    return None


def _resolve_games_to_slugs(
    games: list[dict],
    self_slug: str,
    slug_by_norm: dict[str, str],
    norm_list: list[str],
) -> list[dict]:
    resolved: list[dict] = []
    for game in games:
        copy = dict(game)
        opp_slug = _resolve_opponent_to_slug(str(game.get("Opponent", "")), slug_by_norm, norm_list)
        copy["Opponent_Slug"] = opp_slug
        if not opp_slug:
            copy["National"] = True
        resolved.append(copy)
    return resolved


def _opponent_slugs_from_games(
    games: list[dict],
    self_slug: str,
    *,
    played_only: bool = False,
) -> list[str]:
    """Unique in-state opponent slugs from schedule rows.

    played_only=True keeps only games with a result (Won is not None).
    """
    slugs: list[str] = []
    seen: set[str] = set()
    for game in games:
        if played_only and game.get("Won") is None:
            continue
        opp = (game.get("Opponent_Slug") or "").strip()
        if not opp or opp == self_slug or opp in seen:
            continue
        seen.add(opp)
        slugs.append(opp)
    return slugs


def _resolve_names_to_slugs(
    names: list[str],
    self_slug: str,
    slug_by_norm: dict[str, str],
    norm_list: list[str],
) -> list[str]:
    resolved: list[str] = []
    seen: set[str] = set()
    for nm in names:
        r = _resolve_opponent_to_slug(nm, slug_by_norm, norm_list)
        if r and r != self_slug and r not in seen:
            seen.add(r)
            resolved.append(r)
    return resolved


def _build_slug_lookup(teams: list[dict]) -> tuple[dict[str, str], list[str]]:
    slug_by_norm: dict[str, str] = {}
    for t in teams:
        slug = (t.get("School_Slug") or "").strip()
        if not slug:
            continue
        n = _norm_team_name(str(t["Team"]))
        slug_by_norm.setdefault(n, slug)
    return slug_by_norm, sorted(slug_by_norm.keys())


def _avg_win_pct(slugs: list[str], win_pct: dict[str, float]) -> float | None:
    vals = [win_pct[s] for s in slugs if s in win_pct]
    if not vals:
        return None
    return sum(vals) / len(vals)


def _sos_components(
    opps: list[str],
    opponents_by_slug: dict[str, list[str]],
    win_pct: dict[str, float],
) -> tuple[float | None, float | None, float | None]:
    """Return (Opp_Win_Pct, Opp_Opp_Win_Pct, SOS)."""
    ow = _avg_win_pct(opps, win_pct)
    oow_parts: list[float] = []
    for o in opps:
        sub = _avg_win_pct(opponents_by_slug.get(o, []), win_pct)
        if sub is not None:
            oow_parts.append(sub)
    oow = sum(oow_parts) / len(oow_parts) if oow_parts else None
    if ow is not None and oow is not None:
        sos = round((2 * ow + oow) / 3, 4)
    else:
        sos = None
    return (
        round(ow, 4) if ow is not None else None,
        round(oow, 4) if oow is not None else None,
        sos,
    )


def compute_sos_for_teams(
    teams: list[dict],
    opponents_played: dict[str, list[str]],
    opponents_season: dict[str, list[str]] | None = None,
) -> None:
    """
    SOS = (2 * Opp_Win_Pct + Opp_Opp_Win_Pct) / 3 using games played so far.
    SOS_Season uses every in-state opponent on the posted schedule (incl. future).

    Opponent win% values are always each team's current season record.
    Mutates teams in place.
    """
    if opponents_season is None:
        opponents_season = opponents_played

    win_pct: dict[str, float] = {}
    for t in teams:
        slug = (t.get("School_Slug") or "").strip()
        if not slug:
            continue
        gp = int(t["GP"])
        w = int(t["Wins"])
        win_pct[slug] = (w / gp) if gp else 0.0

    for t in teams:
        slug = (t.get("School_Slug") or "").strip()
        if not slug:
            t["Opp_Win_Pct"] = None
            t["Opp_Opp_Win_Pct"] = None
            t["SOS"] = None
            t["Opp_Win_Pct_Season"] = None
            t["Opp_Opp_Win_Pct_Season"] = None
            t["SOS_Season"] = None
            continue
        ow, oow, sos = _sos_components(
            opponents_played.get(slug, []), opponents_played, win_pct
        )
        t["Opp_Win_Pct"] = ow
        t["Opp_Opp_Win_Pct"] = oow
        t["SOS"] = sos
        ow_s, oow_s, sos_s = _sos_components(
            opponents_season.get(slug, []), opponents_season, win_pct
        )
        t["Opp_Win_Pct_Season"] = ow_s
        t["Opp_Opp_Win_Pct_Season"] = oow_s
        t["SOS_Season"] = sos_s


def _schedule_worker(
    worker_id: int,
    slugs: list[str],
    season_id: str,
    timeout_ms: int,
    slug_by_norm: dict[str, str],
    norm_list: list[str],
    sport: SportSettings,
) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    if not slugs:
        return out
    try:
        max_consecutive_429 = int(
            os.environ.get(
                "NJ_SCHEDULE_MAX_CONSECUTIVE_429",
                str(DEFAULT_SCHEDULE_MAX_CONSECUTIVE_429),
            )
        )
    except ValueError:
        max_consecutive_429 = DEFAULT_SCHEDULE_MAX_CONSECUTIVE_429
    max_consecutive_429 = max(1, max_consecutive_429)
    consecutive_429 = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1400, "height": 900},
        )
        cookies = load_nj_cookies()
        if cookies:
            try:
                context.add_cookies(cookies)
            except Exception as exc:
                print(
                    f"scraper: worker{worker_id} cookie apply failed: {exc}",
                    file=sys.stderr,
                )
        page = context.new_page()
        page.route("**/*", _standings_route_handler)
        try:
            total = len(slugs)
            for n, slug in enumerate(slugs, start=1):
                if n == 1 or n % 25 == 0 or n == total:
                    print(
                        f"scraper: worker{worker_id} schedule {n}/{total} …",
                        file=sys.stderr,
                    )
                try:
                    games = scrape_schedule_games(
                        page, season_id, slug, timeout_ms, sport
                    )
                    out[slug] = _resolve_games_to_slugs(
                        games, slug, slug_by_norm, norm_list
                    )
                    consecutive_429 = 0
                except RateLimitedError as e:
                    consecutive_429 += 1
                    print(
                        f"scraper: schedule rate-limited for {slug!r}: {e}",
                        file=sys.stderr,
                    )
                    # Omit slug so attach_schedule_and_sos can keep prior Games.
                    if consecutive_429 >= max_consecutive_429:
                        print(
                            f"scraper: worker{worker_id} aborting after "
                            f"{consecutive_429} consecutive 429s — resume later "
                            "with --sos-only (prior Games preserved when possible).",
                            file=sys.stderr,
                        )
                        break
                except Exception as e:
                    print(
                        f"scraper: schedule failed for {slug!r}: {e}",
                        file=sys.stderr,
                    )
                    out[slug] = []
        finally:
            context.close()
            browser.close()
    return out


def scrape_games_map(
    season_id: str,
    teams: list[dict],
    timeout_ms: int,
    parallel_workers: int = 1,
    sport: SportSettings | None = None,
) -> dict[str, list[dict]]:
    sport = sport or SPORT_SETTINGS["basketball"]
    slug_by_norm, norm_list = _build_slug_lookup(teams)
    slugs = [(t.get("School_Slug") or "").strip() for t in teams if (t.get("School_Slug") or "").strip()]
    if not slugs:
        return {}

    try:
        min_interval = float(
            os.environ.get(
                "NJ_SCHEDULE_MIN_INTERVAL_SEC",
                str(DEFAULT_SCHEDULE_MIN_INTERVAL_SEC),
            )
        )
    except ValueError:
        min_interval = DEFAULT_SCHEDULE_MIN_INTERVAL_SEC
    workers = max(1, min(max(1, parallel_workers), len(slugs)))
    print(
        f"scraper: schedule scrape ({len(slugs)} teams, {workers} worker(s), "
        f"min interval {max(0.0, min_interval):.1f}s)",
        file=sys.stderr,
    )
    if workers == 1:
        return _schedule_worker(0, slugs, season_id, timeout_ms, slug_by_norm, norm_list, sport)

    chunks: list[list[str]] = [[] for _ in range(workers)]
    for i, s in enumerate(slugs):
        chunks[i % workers].append(s)

    merged: dict[str, list[dict]] = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = []
        for wid, chunk in enumerate(chunks):
            if not chunk:
                continue
            futs.append(
                ex.submit(
                    _schedule_worker,
                    wid,
                    chunk,
                    season_id,
                    timeout_ms,
                    slug_by_norm,
                    norm_list,
                    sport,
                )
            )
        for fut in as_completed(futs):
            merged.update(fut.result())
    return merged


def scrape_opponents_map(
    season_id: str,
    teams: list[dict],
    timeout_ms: int,
    parallel_workers: int = 1,
    sport: SportSettings | None = None,
) -> dict[str, list[str]]:
    games_by_slug = scrape_games_map(
        season_id,
        teams,
        timeout_ms,
        parallel_workers=parallel_workers,
        sport=sport,
    )
    return {
        slug: _opponent_slugs_from_games(games, slug)
        for slug, games in games_by_slug.items()
    }


def attach_schedule_and_sos(
    season_id: str,
    teams: list[dict],
    timeout_ms: int = 60000,
    parallel_workers: int = 1,
    sport: SportSettings | None = None,
) -> None:
    games_by_slug = scrape_games_map(
        season_id,
        teams,
        timeout_ms,
        parallel_workers=parallel_workers,
        sport=sport,
    )
    slug_to_team = {
        (t.get("School_Slug") or "").strip(): t for t in teams if (t.get("School_Slug") or "").strip()
    }
    preserved = 0
    for slug, team in slug_to_team.items():
        prior = team.get("Games") or []
        if slug not in games_by_slug:
            # Skipped (e.g. rate-limit abort) — keep whatever we already had.
            team.setdefault("Games", [])
            if prior:
                preserved += 1
            continue
        games = games_by_slug[slug]
        if games:
            team["Games"] = games
        elif prior:
            # Empty scrape (often 429 HTML) must not wipe a good prior schedule.
            preserved += 1
            team["Games"] = prior
        else:
            team["Games"] = []
    if preserved:
        print(
            f"scraper: preserved prior Games for {preserved} team(s) "
            "(empty/rate-limited schedule fetch)",
            file=sys.stderr,
        )
    for t in teams:
        t.setdefault("Games", [])
    fixed = repair_winner_loser_game_scores(teams)
    if fixed:
        print(
            f"scraper: repaired {fixed} loss game(s) with winner-loser PF/PA swapped",
            file=sys.stderr,
        )
    opponents_played = {
        (t.get("School_Slug") or "").strip(): _opponent_slugs_from_games(
            t.get("Games") or [],
            (t.get("School_Slug") or "").strip(),
            played_only=True,
        )
        for t in teams
        if (t.get("School_Slug") or "").strip()
    }
    opponents_season = {
        (t.get("School_Slug") or "").strip(): _opponent_slugs_from_games(
            t.get("Games") or [],
            (t.get("School_Slug") or "").strip(),
            played_only=False,
        )
        for t in teams
        if (t.get("School_Slug") or "").strip()
    }
    compute_sos_for_teams(teams, opponents_played, opponents_season)


def scrape_standings(
    url: str,
    timeout_ms: int = 60000,
    sport: SportSettings | None = None,
) -> list[dict[str, str | int | float]]:
    with sync_playwright() as p:
        browser, context, page, owns, created = _launch_context_page(p, standings=True)
        try:
            rows = _scrape_standings_page(page, url, timeout_ms, sport)
        finally:
            _close_launch(browser, context, page, owns, created)
    conf = _conference_from_standings_url(url)
    if conf:
        for r in rows:
            r["Conference"] = conf
    return rows


def scrape_all_conferences(
    season_id: str = DEFAULT_SEASON,
    timeout_ms: int = 60000,
    sport: SportSettings | None = None,
    *,
    prefer_school_directory: bool | None = None,
) -> list[dict]:
    sport = sport or SPORT_SETTINGS["basketball"]

    # Default: conference standings only (needs cookies). School-directory is
    # opt-in via NJ_PREFER_SCHOOL_DIRECTORY=1 — never an automatic fallback,
    # because empty standings usually means expired hs-vgrant and the directory
    # path burns the IP with 429s.
    if prefer_school_directory is None:
        env = (os.environ.get("NJ_PREFER_SCHOOL_DIRECTORY") or "").strip().lower()
        prefer_school_directory = env in {"1", "true", "yes", "on"}

    def _directory_scrape() -> list[dict]:
        try:
            workers = int(os.environ.get("NJ_SCHOOL_DIR_WORKERS", str(DEFAULT_SCHOOL_DIR_WORKERS)))
        except ValueError:
            workers = DEFAULT_SCHOOL_DIR_WORKERS
        return scrape_teams_from_school_directory(
            season_id,
            sport=sport,
            workers=workers,
        )

    def _standings_scrape() -> list[dict]:
        merged: list[dict] = []
        max_consecutive_429 = max(
            1,
            _env_int(
                "NJ_SCHEDULE_MAX_CONSECUTIVE_429",
                DEFAULT_SCHEDULE_MAX_CONSECUTIVE_429,
            ),
        )
        consecutive_429 = 0
        standings_interval = max(
            0.0,
            _env_float(
                "NJ_STANDINGS_MIN_INTERVAL_SEC", DEFAULT_STANDINGS_MIN_INTERVAL_SEC
            ),
        )
        print(
            f"scraper: conference standings "
            f"({len(sport.conferences)} conferences, "
            f"min interval {standings_interval:.1f}s)",
            file=sys.stderr,
        )
        with sync_playwright() as p:
            browser, context, page, owns, created = _launch_context_page(
                p, standings=True
            )
            try:
                for conf in sport.conferences:
                    url = sport.conference_standings_url(season_id, conf)
                    try:
                        # If a prior navigation killed the tab, open a fresh one
                        # in the same logged-in Chrome context.
                        try:
                            _ = page.url
                        except Exception:
                            if created:
                                try:
                                    page.close()
                                except Exception:
                                    pass
                            page = _new_cdp_page(context)
                            created = True
                        rows = _scrape_standings_page(page, url, timeout_ms, sport)
                        consecutive_429 = 0
                        for r in rows:
                            copy = dict(r)
                            copy["Conference"] = conf
                            merged.append(copy)
                    except RateLimitedError as e:
                        consecutive_429 += 1
                        print(
                            f"scraper: standings rate-limited for {conf!r}: {e}",
                            file=sys.stderr,
                        )
                        if consecutive_429 >= max_consecutive_429:
                            print(
                                "scraper: aborting standings after repeated 429s; "
                                "returning conferences scraped so far.",
                                file=sys.stderr,
                            )
                            break
                    except Exception as e:
                        print(
                            f"scraper: skipping conference {conf!r} ({url}): {e}",
                            file=sys.stderr,
                        )
                        if chrome_cdp_endpoint() and (
                            "Frame was detached" in str(e)
                            or "Target closed" in str(e)
                        ):
                            try:
                                page = _new_cdp_page(context)
                                created = True
                            except Exception:
                                pass
            finally:
                _close_launch(browser, context, page, owns, created)
        return _dedupe_across_conferences(merged)

    if prefer_school_directory:
        print(
            "scraper: NJ_PREFER_SCHOOL_DIRECTORY set — using public school-directory scrape",
            file=sys.stderr,
        )
        return _directory_scrape()

    if chrome_cdp_endpoint():
        print(
            "scraper: using gated conference standings via open Chrome (NJ_CHROME_CDP)",
            file=sys.stderr,
        )
    else:
        print(
            "scraper: using gated conference standings "
            f"(set NJ_CHROME_CDP={DEFAULT_CHROME_CDP} to use open Chrome, "
            "or refresh .nj_cookies.json)",
            file=sys.stderr,
        )
    standings_teams = _standings_scrape()
    if standings_teams:
        return standings_teams

    has_cookies = bool(load_nj_cookies())
    print(
        "scraper: conference standings empty — not falling back to school-directory. "
        + (
            "If standings are visible in Chrome, start it with remote debugging "
            f"(scripts/start_chrome_debug.ps1) and set NJ_CHROME_CDP={DEFAULT_CHROME_CDP}. "
            if chrome_cdp_endpoint()
            else (
                "Cookies are loaded but hs-vgrant may be unusable in headless mode; "
                "prefer NJ_CHROME_CDP with open Chrome. "
                if has_cookies
                else "No usable session; set NJ_CHROME_CDP or .nj_cookies.json. "
            )
        )
        + "Opt-in heavy path: NJ_PREFER_SCHOOL_DIRECTORY=1.",
        file=sys.stderr,
    )
    return []


def load_teams_from_cache(path: Path) -> list[dict]:
    """Load team rows from data_cache.json ({teams: [...]}) or a plain JSON list."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "teams" in raw:
        teams = raw["teams"]
    elif isinstance(raw, list):
        teams = raw
    else:
        raise ValueError("Cache file must be a list of teams or { \"teams\": [...] }.")
    if not teams:
        raise ValueError("Cache file contains no teams.")
    fixed = repair_winner_loser_game_scores(teams)
    if fixed:
        print(
            f"scraper: repaired {fixed} loss game(s) with winner-loser PF/PA swapped",
            file=sys.stderr,
        )
    return teams


def save_teams(
    teams: list[dict],
    json_path: Path | None = None,
    csv_path: Path | None = None,
    cache_path: Path | None = None,
) -> None:
    json_path = json_path or (SCRIPT_DIR / "teams.json")
    csv_path = csv_path or (SCRIPT_DIR / "data.csv")
    cache_path = cache_path or DATA_CACHE_PATH
    ranked = sorted(teams, key=lambda x: float(x["Avg_Margin"]), reverse=True)
    ranked = [{k: v for k, v in t.items() if k != "Category"} for t in ranked]
    json_path.write_text(json.dumps(ranked, indent=2), encoding="utf-8")
    cache_payload = {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "teams": ranked,
    }
    cache_path.write_text(json.dumps(cache_payload, indent=2), encoding="utf-8")
    if ranked:
        csv_rows = [{k: v for k, v in t.items() if k != "Games"} for t in ranked]
        fieldnames = list(csv_rows[0].keys())
        with csv_path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames)
            w.writeheader()
            w.writerows(csv_rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Scrape NJ.com high school sports standings.")
    parser.add_argument(
        "--sport",
        choices=sorted(SPORT_SETTINGS),
        default=os.environ.get("NJ_STANDINGS_SPORT", "basketball"),
        help="Sport to scrape (default: basketball).",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="If set, scrape only this standings URL (single conference).",
    )
    parser.add_argument(
        "--season",
        default=os.environ.get("NJ_STANDINGS_SEASON", DEFAULT_SEASON),
        help="Season id for multi-conference scrape (e.g. 2025-2026).",
    )
    parser.add_argument(
        "--skip-schedule",
        action="store_true",
        help="Skip schedule scrape and SOS (standings only, faster).",
    )
    parser.add_argument(
        "--sos-only",
        action="store_true",
        help="Skip standings scrape; load teams from --cache-in and compute SOS only.",
    )
    parser.add_argument(
        "--cache-in",
        type=Path,
        default=None,
        help="JSON file for --sos-only (default: sport cache file).",
    )
    parser.add_argument(
        "--cache-out",
        type=Path,
        default=None,
        help="JSON cache file to write (default: sport cache file).",
    )
    parser.add_argument(
        "--schedule-timeout-ms",
        type=int,
        default=int(os.environ.get("NJ_SCHEDULE_TIMEOUT_MS", "45000")),
        help="Timeout (ms) for each team schedule page during SOS.",
    )
    parser.add_argument(
        "--schedule-workers",
        type=int,
        default=int(os.environ.get("NJ_SCHEDULE_WORKERS", "1")),
        help=(
            "Parallel Playwright workers for schedule pages (default: 1). "
            "Use 1 with NJ_SCHEDULE_MIN_INTERVAL_SEC≈4 to avoid 429s."
        ),
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
    )
    parser.add_argument(
        "--csv-out",
        type=Path,
        default=None,
    )
    parser.add_argument(
        "--chrome-cdp",
        default=os.environ.get("NJ_CHROME_CDP"),
        help=(
            f"Attach to open Chrome for standings (e.g. {DEFAULT_CHROME_CDP}). "
            "Start Chrome via scripts/start_chrome_debug.ps1 first."
        ),
    )
    args = parser.parse_args()

    if args.chrome_cdp:
        os.environ["NJ_CHROME_CDP"] = str(args.chrome_cdp).strip()

    sport = get_sport_settings(args.sport)
    season = str(args.season).strip()
    versioned_cache = SCRIPT_DIR / (
        f"data_cache_{season}.json"
        if sport.key == "basketball"
        else f"football_data_cache_{season}.json"
    )
    cache_out = args.cache_out or versioned_cache
    cache_in = args.cache_in or cache_out
    # Prefer season-named cache; fall back to legacy unversioned file for sos-only.
    if args.sos_only and not cache_in.is_file() and (SCRIPT_DIR / sport.cache_filename).is_file():
        cache_in = SCRIPT_DIR / sport.cache_filename
    json_out = args.json_out or (SCRIPT_DIR / sport.json_filename)
    csv_out = args.csv_out or (SCRIPT_DIR / sport.csv_filename)

    schedule_ms = max(5000, args.schedule_timeout_ms)
    schedule_workers = max(1, args.schedule_workers)
    print(
        "scraper: anti-429 pacing "
        f"(schedule_workers={schedule_workers}, "
        f"standings_interval={_env_float('NJ_STANDINGS_MIN_INTERVAL_SEC', DEFAULT_STANDINGS_MIN_INTERVAL_SEC):.1f}s, "
        f"schedule_interval={_env_float('NJ_SCHEDULE_MIN_INTERVAL_SEC', DEFAULT_SCHEDULE_MIN_INTERVAL_SEC):.1f}s, "
        f"429_wait={_429_wait_sec():.0f}s)",
        file=sys.stderr,
    )

    if args.sos_only:
        if args.skip_schedule:
            print("scraper: --sos-only ignores --skip-schedule", file=sys.stderr)
        if not cache_in.is_file():
            print(f"scraper: no cache file at {cache_in}", file=sys.stderr)
            return 1
        try:
            teams = load_teams_from_cache(cache_in)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            print(f"scraper: failed to load cache: {e}", file=sys.stderr)
            return 1
        attach_schedule_and_sos(
            args.season,
            teams,
            timeout_ms=schedule_ms,
            parallel_workers=schedule_workers,
            sport=sport,
        )
        save_teams(
            teams,
            json_path=json_out,
            csv_path=csv_out,
            cache_path=cache_out,
        )
        with_sos = sum(1 for t in teams if t.get("SOS") is not None)
        print(
            f"SOS computed for {with_sos}/{len(teams)} teams.",
            file=sys.stderr,
        )
        print(f"Saved {len(teams)} teams to {json_out} and {csv_out}")
        return 0

    url = args.url or os.environ.get("NJ_STANDINGS_URL")
    if url:
        teams = scrape_standings(url, sport=sport)
    else:
        teams = scrape_all_conferences(args.season, sport=sport)

    if not teams:
        print(
            "No teams extracted. Refresh NJ_COM_COOKIES / .nj_cookies.json "
            "(hs-vgrant expires). School-directory is opt-in only: "
            "NJ_PREFER_SCHOOL_DIRECTORY=1.",
            file=sys.stderr,
        )
        return 1

    if args.skip_schedule:
        for t in teams:
            t.setdefault("Opp_Win_Pct", None)
            t.setdefault("Opp_Opp_Win_Pct", None)
            t.setdefault("SOS", None)
            t.setdefault("Opp_Win_Pct_Season", None)
            t.setdefault("Opp_Opp_Win_Pct_Season", None)
            t.setdefault("SOS_Season", None)
            t.setdefault("Games", [])
        save_teams(
            teams,
            json_path=json_out,
            csv_path=csv_out,
            cache_path=cache_out,
        )
        print(f"Saved {len(teams)} teams to {json_out} and {csv_out}")
        return 0

    for t in teams:
        t.setdefault("Opp_Win_Pct", None)
        t.setdefault("Opp_Opp_Win_Pct", None)
        t.setdefault("SOS", None)
        t.setdefault("Opp_Win_Pct_Season", None)
        t.setdefault("Opp_Opp_Win_Pct_Season", None)
        t.setdefault("SOS_Season", None)
        t.setdefault("Games", [])
    save_teams(
        teams,
        json_path=json_out,
        csv_path=csv_out,
        cache_path=cache_out,
    )
    print(
        "Checkpoint: standings saved (SOS not computed yet). "
        "If this run is interrupted, use --sos-only to finish SOS.",
        file=sys.stderr,
    )

    attach_schedule_and_sos(
        args.season,
        teams,
        timeout_ms=schedule_ms,
        parallel_workers=schedule_workers,
        sport=sport,
    )
    save_teams(
        teams,
        json_path=json_out,
        csv_path=csv_out,
        cache_path=cache_out,
    )
    with_sos = sum(1 for t in teams if t.get("SOS") is not None)
    print(f"SOS computed for {with_sos}/{len(teams)} teams.", file=sys.stderr)
    print(f"Saved {len(teams)} teams to {json_out} and {csv_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
