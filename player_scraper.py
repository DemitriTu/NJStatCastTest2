"""
Scrape NJ.com boys basketball athlete rosters and per-game stats.

Basketball only. Reads School_Slug list from the team standings cache, then
scrapes each team roster and each linked player's season game log.
Players with zero games played are skipped.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

from playwright.sync_api import sync_playwright

from scraper import (
    BLOCKED_URL_SUBSTRINGS,
    DEFAULT_SEASON,
    SCRIPT_DIR,
    SITE_ORIGIN,
    _http_get_text,
    _strip_html_tags,
    get_sport_settings,
    load_nj_cookies,
    load_teams_from_cache,
    nj_cookie_header,
)

# Pace roster/player HTTP so Actions doesn't 429 right after the team scrape.
# After ~400 schedule pages, NJ.com often 429s for a while — keep this high.
DEFAULT_PLAYER_MIN_INTERVAL_SEC = 2.5
_PLAYER_PACE_LOCK = Lock()
_PLAYER_NEXT_SLOT = 0.0


class RateLimitedError(RuntimeError):
    """NJ.com returned HTTP 429 / Too Many Requests body."""

SPORT_KEY = "basketball"
PATH_SEGMENT = "boysbasketball"
DEFAULT_TEAMS_CACHE = SCRIPT_DIR / "data_cache.json"
DEFAULT_PLAYER_CACHE = SCRIPT_DIR / "player_data_cache.json"

PLAYER_HREF_RE = re.compile(
    rf'href="(/player/([^/"]+)(?:/{re.escape(PATH_SEGMENT)}(?:/season/[^"/]+)?)?)"',
    re.I,
)
STAT_KEYS = ("2PT", "3PT", "FTM", "FTA", "PTS", "REB", "AST", "BLK", "STL", "GP")
# NJ.com game logs insert FT% between FTA and PTS; career rows omit it.
# Always map by header name when possible so extra columns don't shift stats.
STAT_HEADER_ALIASES = {
    "2PT": "2PT",
    "2P": "2PT",
    "3PT": "3PT",
    "3P": "3PT",
    "FTM": "FTM",
    "FTA": "FTA",
    "PTS": "PTS",
    "REB": "REB",
    "AST": "AST",
    "BLK": "BLK",
    "STL": "STL",
    "GP": "GP",
}
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


def roster_url(season_id: str, school_slug: str) -> str:
    return (
        f"{SITE_ORIGIN}/school/{school_slug}/{PATH_SEGMENT}/"
        f"season/{season_id}/roster"
    )


def player_season_url(player_slug: str, season_id: str) -> str:
    return f"{SITE_ORIGIN}/player/{player_slug}/{PATH_SEGMENT}/season/{season_id}"


def _parse_int(s: str | None) -> int | None:
    if s is None:
        return None
    cleaned = re.sub(r"[^\d-]", "", str(s).strip())
    if cleaned in ("", "-"):
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


def _empty_to_none(s: str | None) -> str | None:
    if s is None:
        return None
    text = str(s).strip()
    return text or None


def _player_pace(min_interval: float | None = None) -> None:
    """Serialize/spacing for NJ.com requests across worker threads."""
    global _PLAYER_NEXT_SLOT
    try:
        interval = float(
            os.environ.get(
                "NJ_PLAYER_MIN_INTERVAL_SEC",
                str(
                    DEFAULT_PLAYER_MIN_INTERVAL_SEC
                    if min_interval is None
                    else min_interval
                ),
            )
        )
    except ValueError:
        interval = DEFAULT_PLAYER_MIN_INTERVAL_SEC if min_interval is None else min_interval
    interval = max(0.0, interval)
    if interval <= 0:
        return
    with _PLAYER_PACE_LOCK:
        now = time.monotonic()
        wait = _PLAYER_NEXT_SLOT - now
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
        _PLAYER_NEXT_SLOT = now + interval


def _looks_rate_limited(html: str | None) -> bool:
    if not html:
        return False
    low = html.lower()
    return "429" in html[:500] and (
        "too many requests" in low or "rate limit" in low
    )


def _raise_if_rate_limited(html: str | None, url: str) -> str:
    if html is None:
        raise urllib.error.URLError(f"HTTP fetch failed for {url}")
    if _looks_rate_limited(html):
        raise RateLimitedError(f"429 Too Many Requests for {url}")
    return html


def fetch_html(url: str, timeout_sec: int = 60) -> str:
    """Fetch HTML with 429 retries. Raises on hard failure / rate limit body."""
    _player_pace()
    # Longer backoff budget — schedule scrape often leaves the IP hot.
    html = _http_get_text(url, timeout_sec=timeout_sec, retries=8)
    return _raise_if_rate_limited(html, url)


def fetch_html_playwright(url: str, timeout_ms: int) -> str:
    _player_pace()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport={"width": 1400, "height": 900},
            )
            cookies = load_nj_cookies()
            if cookies:
                try:
                    context.add_cookies(cookies)
                except Exception as exc:
                    print(f"player_scraper: failed to apply cookies: {exc}", file=sys.stderr)
            page = context.new_page()

            def _route(route):
                req = route.request
                u = req.url
                # Keep Piano available; player pages can also be gated.
                blocked = tuple(
                    s
                    for s in BLOCKED_URL_SUBSTRINGS
                    if s
                    not in {
                        "tinypass.com",
                        "googletagmanager.com",
                        "google-analytics.com",
                    }
                )
                if any(s in u for s in blocked):
                    return route.abort()
                if req.resource_type in ("image", "font", "media"):
                    return route.abort()
                return route.continue_()

            page.route("**/*", _route)
            goto_ms = max(10000, min(timeout_ms, 45000))
            page.goto(url, wait_until="domcontentloaded", timeout=goto_ms)
            try:
                page.wait_for_selector("table", timeout=min(goto_ms, 10000))
            except Exception:
                pass
            return _raise_if_rate_limited(page.content(), url)
        finally:
            browser.close()


def fetch_html_with_fallback(url: str, timeout_ms: int) -> str:
    http_timeout = max(10, min(timeout_ms // 1000, 25))
    try:
        return fetch_html(url, timeout_sec=http_timeout)
    except RateLimitedError as e:
        # Shared IP budget — Playwright hits the same 429; wait then one retry.
        wait_s = float(os.environ.get("NJ_PLAYER_429_WAIT_SEC", "90"))
        print(
            f"player_scraper: rate limited on {url!r}; sleeping {wait_s:.0f}s then retry",
            file=sys.stderr,
        )
        time.sleep(max(15.0, wait_s))
        try:
            return fetch_html(url, timeout_sec=http_timeout)
        except Exception:
            print(
                f"player_scraper: still rate limited after wait ({e}); trying Playwright",
                file=sys.stderr,
            )
            return fetch_html_playwright(url, timeout_ms)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"player_scraper: HTTP failed for {url!r}: {e}; trying Playwright", file=sys.stderr)
        try:
            return fetch_html_playwright(url, timeout_ms)
        except RateLimitedError as pw_rl:
            raise pw_rl
        except Exception as pw_exc:
            print(
                f"player_scraper: Playwright also failed for {url!r}: {pw_exc}",
                file=sys.stderr,
            )
            return ""


def _cell_texts(tr_html: str) -> list[str]:
    return [
        _strip_html_tags(td)
        for td in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr_html, re.S | re.I)
    ]


def parse_roster_html(html: str, *, school_slug: str, team_name: str | None) -> list[dict]:
    """Parse roster table rows into athlete dicts (may lack Player_Slug)."""
    athletes: list[dict] = []
    for tr_html in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I):
        cells = _cell_texts(tr_html)
        if len(cells) < 2:
            continue
        number = _empty_to_none(cells[0])
        if number and number.lower() in ("#", "no.", "number"):
            continue

        link_m = PLAYER_HREF_RE.search(tr_html)
        player_slug: str | None = None
        if link_m:
            player_slug = link_m.group(2)
            name_m = re.search(
                rf'href="/player/{re.escape(player_slug)}[^"]*"[^>]*>([^<]+)</a>',
                tr_html,
                re.I,
            )
            name = _empty_to_none(name_m.group(1) if name_m else cells[1])
        else:
            name = _empty_to_none(cells[1])

        if not name or name.lower() == "name":
            continue

        positions = _empty_to_none(cells[2]) if len(cells) > 2 else None
        class_year = _empty_to_none(cells[3]) if len(cells) > 3 else None
        ht = _empty_to_none(cells[4]) if len(cells) > 4 else None
        wt = _empty_to_none(cells[5]) if len(cells) > 5 else None

        athletes.append(
            {
                "Player_Slug": player_slug,
                "Name": name,
                "Number": number,
                "Positions": positions,
                "Class": class_year,
                "Ht": ht,
                "Wt": wt,
                "Team": team_name,
                "School_Slug": school_slug,
            }
        )
    return athletes


def _parse_opponent_field(raw: str) -> tuple[str, bool | None]:
    text = (raw or "").strip()
    home: bool | None = None
    if text.lower().startswith("vs."):
        home = True
        text = text[3:].strip()
    elif text.startswith("@"):
        home = False
        text = text[1:].strip()
    return text, home


def _stats_from_cells(cells: list[str], start_idx: int) -> dict[str, int | None]:
    """Legacy positional map (career table: no FT% column)."""
    out: dict[str, int | None] = {}
    for i, key in enumerate(STAT_KEYS):
        idx = start_idx + i
        out[key] = _parse_int(cells[idx]) if idx < len(cells) else None
    return out


def _stat_header_index_map(header_cells: list[str]) -> dict[str, int] | None:
    """Map STAT_KEYS to column indexes from a header row. Ignores FT% etc."""
    index_map: dict[str, int] = {}
    for i, raw in enumerate(header_cells):
        token = re.sub(r"\s+", "", str(raw or "").strip().upper())
        key = STAT_HEADER_ALIASES.get(token)
        if key and key not in index_map:
            index_map[key] = i
    if "PTS" not in index_map or "REB" not in index_map:
        return None
    return index_map


# Date, Opp, Result, 2PT, 3PT, FTM, FTA, FT%, PTS, REB, AST, BLK, STL, GP
_GAME_LOG_WITH_FT_PCT_INDEX = {
    "2PT": 3,
    "3PT": 4,
    "FTM": 5,
    "FTA": 6,
    "PTS": 8,
    "REB": 9,
    "AST": 10,
    "BLK": 11,
    "STL": 12,
    "GP": 13,
}


def _fallback_game_log_index_map(n_cells: int) -> dict[str, int]:
    """Positional map when the header row is missing.

    14+ cells ⇒ current NJ.com layout with FT% between FTA and PTS.
    Shorter rows ⇒ legacy layout without FT%.
    """
    if n_cells >= 14:
        return dict(_GAME_LOG_WITH_FT_PCT_INDEX)
    return {key: 3 + i for i, key in enumerate(STAT_KEYS)}


def _stats_from_header_map(
    cells: list[str], index_map: dict[str, int]
) -> dict[str, int | None]:
    out: dict[str, int | None] = {}
    for key in STAT_KEYS:
        idx = index_map.get(key)
        out[key] = _parse_int(cells[idx]) if idx is not None and idx < len(cells) else None
    return out


def parse_player_page_html(html: str, season_id: str, base: dict) -> dict | None:
    """Build a player record with Games + Season_Totals for season_id."""
    player = dict(base)

    h1_m = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S | re.I)
    if h1_m:
        h1 = _strip_html_tags(h1_m.group(1))
        num_m = re.search(r"#\s*(\d+)\s*$", h1)
        if num_m and not player.get("Number"):
            player["Number"] = num_m.group(1)
        name = re.sub(r"\s*#\s*\d+\s*$", "", h1).strip()
        if name:
            player["Name"] = name

    # Season totals from Career Stats table row matching season_id.
    # Current NJ.com career headers also insert FT% between FTA and PTS.
    season_totals: dict[str, int | None] | None = None
    career_header_map: dict[str, int] | None = None
    for tr_html in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I):
        cells = _cell_texts(tr_html)
        if not cells:
            continue
        if cells[0].strip().lower() == "season":
            career_header_map = _stat_header_index_map(cells)
            continue
        if len(cells) >= 11 and cells[0].strip() == season_id:
            if career_header_map is not None:
                season_totals = _stats_from_header_map(cells, career_header_map)
            elif len(cells) >= 12:
                # Season + FT% layout without a header row.
                season_totals = _stats_from_header_map(
                    cells,
                    {
                        "2PT": 1,
                        "3PT": 2,
                        "FTM": 3,
                        "FTA": 4,
                        "PTS": 6,
                        "REB": 7,
                        "AST": 8,
                        "BLK": 9,
                        "STL": 10,
                        "GP": 11,
                    },
                )
            else:
                season_totals = _stats_from_cells(cells, 1)
            break

    # Game log: section titled "{season} Game Log" through Season Totals footer.
    # Current NJ.com game-log headers include FT% between FTA and PTS — map by
    # header name so PTS/REB/AST are not shifted into neighboring columns.
    games: list[dict] = []
    section_re = re.compile(
        rf"{re.escape(season_id)}\s+Game Log(.*?)Season Totals",
        re.S | re.I,
    )
    section_m = section_re.search(html)
    if section_m:
        header_map: dict[str, int] | None = None
        for tr_html in re.findall(r"<tr[^>]*>(.*?)</tr>", section_m.group(1), re.S | re.I):
            cells = _cell_texts(tr_html)
            if len(cells) < 11:
                continue
            if cells[0].strip().lower() == "date":
                header_map = _stat_header_index_map(cells)
                continue
            date = _empty_to_none(cells[0])
            opponent_raw = cells[1]
            opponent, home = _parse_opponent_field(opponent_raw)
            result = _empty_to_none(cells[2])
            if header_map is not None:
                stats = _stats_from_header_map(cells, header_map)
            else:
                # Never use start_idx=3 on 14-col FT% tables — that parks PTS in REB.
                stats = _stats_from_header_map(
                    cells, _fallback_game_log_index_map(len(cells))
                )
            if not date or not opponent:
                continue
            game = {
                "Date": date,
                "Opponent": opponent,
                "Home": home,
                "Result": result,
                **stats,
            }
            repair_shifted_game_stats(game)
            games.append(game)

    if season_totals is None and games:
        season_totals = {k: None for k in STAT_KEYS}
        season_totals["GP"] = len(games)
        for key in STAT_KEYS:
            if key == "GP":
                continue
            vals = [g[key] for g in games if isinstance(g.get(key), int)]
            season_totals[key] = sum(vals) if vals else None
    elif season_totals is not None and games and not isinstance(season_totals.get("GP"), int):
        season_totals["GP"] = len(games)

    player["Season_Totals"] = season_totals or {k: None for k in STAT_KEYS}
    player["Games"] = games
    return player


def player_has_games(player: dict) -> bool:
    """Keep only players with a non-empty game log and GP > 0."""
    totals = player.get("Season_Totals") or {}
    gp = totals.get("GP")
    games = player.get("Games") or []
    if not games:
        return False
    if not isinstance(gp, int) or gp <= 0:
        return False
    return True


def _shooting_points(game: dict) -> int | None:
    twos = game.get("2PT")
    threes = game.get("3PT")
    ftm = game.get("FTM")
    if not all(isinstance(v, int) for v in (twos, threes, ftm)):
        return None
    return 2 * int(twos) + 3 * int(threes) + int(ftm)


def _apply_left_shift_from_pts(game: dict) -> None:
    """Undo one-column left shift: REB→PTS, AST→REB, …, GP←STL, GP=1."""
    game["PTS"] = int(game["REB"]) if isinstance(game.get("REB"), int) else 0
    game["REB"] = game.get("AST") if isinstance(game.get("AST"), int) else 0
    game["AST"] = game.get("BLK") if isinstance(game.get("BLK"), int) else 0
    game["BLK"] = game.get("STL") if isinstance(game.get("STL"), int) else 0
    game["STL"] = game.get("GP") if isinstance(game.get("GP"), int) else 0
    # Per-game rows should be GP=1; positional bug stored STL there.
    game["GP"] = 1


def repair_shifted_game_stats(game: dict) -> bool:
    """Fix game rows where FT% shifted PTS→REB→AST→BLK→STL→GP.

    Returns True if the game dict was mutated.
    """
    if not isinstance(game, dict):
        return False
    pts = game.get("PTS")
    reb = game.get("REB")
    gp = game.get("GP")
    if not isinstance(reb, int):
        return False

    computed = _shooting_points(game)
    pts_missing = pts in (0, None)
    # FT% masquerading as PTS: disagree with shooting, while REB matches shooting.
    pts_looks_like_ft_pct = (
        isinstance(pts, int)
        and 0 < pts <= 100
        and computed is not None
        and computed >= 5
        and abs(int(pts) - computed) > 3
        and abs(int(reb) - computed) <= 3
    )
    gp_suspicious = isinstance(gp, int) and gp != 1

    # Strongest signal: game-log GP must be 1; positional bug puts STL in GP
    # and FT% (often 0) in PTS, with real points sitting in REB.
    if gp_suspicious and (pts_missing or pts_looks_like_ft_pct) and reb >= 0:
        if pts_missing or reb >= 5 or (computed is not None and computed >= 1):
            _apply_left_shift_from_pts(game)
            return True

    if not (pts_missing or pts_looks_like_ft_pct):
        return False

    # GP often stays 1 when the player had 1 steal (STL landed in GP).
    # Prefer REB≈shooting; also accept blank PTS with clear scoring line.
    if computed is not None and computed >= 1 and abs(int(reb) - computed) <= 3:
        _apply_left_shift_from_pts(game)
        return True
    if pts_missing and computed is not None and computed >= 5 and reb >= 5:
        _apply_left_shift_from_pts(game)
        return True
    return False


def _recompute_season_totals_from_games(games: list) -> dict[str, int | None]:
    rebuilt: dict[str, int | None] = {k: None for k in STAT_KEYS}
    valid = [g for g in games if isinstance(g, dict)]
    rebuilt["GP"] = sum(
        int(g["GP"]) for g in valid if isinstance(g.get("GP"), int)
    ) or len(valid)
    for key in STAT_KEYS:
        if key == "GP":
            continue
        vals = [int(g[key]) for g in valid if isinstance(g.get(key), int)]
        rebuilt[key] = sum(vals) if vals else None
    return rebuilt


def _season_totals_look_shifted(totals: dict, games: list) -> bool:
    """Detect career-row FT% shift (PTS holds percent-like junk)."""
    if not isinstance(totals, dict) or not games:
        return False
    game_pts = sum(
        int(g["PTS"])
        for g in games
        if isinstance(g, dict) and isinstance(g.get("PTS"), int)
    )
    total_pts = totals.get("PTS")
    total_reb = totals.get("REB")
    if not isinstance(total_pts, int):
        return True
    # FT% parsed via _parse_int('.545') → 545, '1.000' → 1000, etc.
    if total_pts >= 100 and abs(total_pts - game_pts) > max(5, int(0.2 * max(game_pts, 1))):
        return True
    if game_pts > 0 and total_pts == 0 and isinstance(total_reb, int) and total_reb >= game_pts:
        return True
    if abs(total_pts - game_pts) > max(5, int(0.2 * max(game_pts, 1))):
        return True
    return False


def repair_player_games_in_place(player: dict) -> int:
    """Repair shifted game rows on one player. Returns number of games fixed."""
    if not isinstance(player, dict):
        return 0
    games = player.get("Games") or []
    if not isinstance(games, list):
        return 0
    fixed = 0
    for game in games:
        if repair_shifted_game_stats(game):
            fixed += 1
    totals = player.get("Season_Totals") or {}
    if fixed or _season_totals_look_shifted(totals, games):
        player["Season_Totals"] = _recompute_season_totals_from_games(games)
        if not fixed:
            # Count totals-only fixes so cache rewrite still happens.
            fixed = 1
    return fixed


def repair_players_shifted_stats(players: list) -> tuple[int, int]:
    """Repair a list of player dicts in memory. Returns (players_fixed, games_fixed)."""
    fixed_players = 0
    fixed_games = 0
    for player in players:
        n = repair_player_games_in_place(player)
        if n:
            fixed_players += 1
            fixed_games += n
    return fixed_players, fixed_games


def repair_player_cache_shifted_stats(path: Path) -> tuple[int, int]:
    """Repair FT%-shift corruption in an existing player cache. Returns (players, games)."""
    payload = load_player_cache(path)
    players = payload.get("players") or []
    fixed_players, fixed_games = repair_players_shifted_stats(players)
    if fixed_games:
        save_player_cache(
            path,
            season=str(payload.get("season") or DEFAULT_SEASON),
            players=players,
        )
    return fixed_players, fixed_games


def load_player_cache(path: Path) -> dict:
    if not path.is_file():
        return {
            "last_updated": None,
            "season": None,
            "sport": SPORT_KEY,
            "players": [],
        }
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Player cache must be a JSON object.")
    raw.setdefault("players", [])
    raw.setdefault("sport", SPORT_KEY)
    return raw


def save_player_cache(path: Path, *, season: str, players: list[dict]) -> None:
    payload = {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "season": season,
        "sport": SPORT_KEY,
        "players": players,
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def scrape_roster(
    season_id: str,
    school_slug: str,
    team_name: str | None,
    timeout_ms: int,
) -> list[dict]:
    url = roster_url(season_id, school_slug)
    html = fetch_html_with_fallback(url, timeout_ms)
    athletes = parse_roster_html(html, school_slug=school_slug, team_name=team_name)
    if athletes:
        return athletes
    if not html:
        return []
    # Playwright retry if HTTP had no rows (and was not a 429 body — those raise).
    try:
        html = fetch_html_playwright(url, timeout_ms)
    except RateLimitedError:
        raise
    except Exception as e:
        print(f"player_scraper: Playwright roster failed for {school_slug}: {e}", file=sys.stderr)
        return []
    return parse_roster_html(html, school_slug=school_slug, team_name=team_name)


def scrape_player(
    season_id: str,
    athlete: dict,
    timeout_ms: int,
) -> dict | None:
    slug = athlete.get("Player_Slug")
    if not slug:
        return None
    url = player_season_url(str(slug), season_id)
    try:
        html = fetch_html_with_fallback(url, timeout_ms)
    except RateLimitedError:
        # Let the orchestrator abort / resume; do not treat 429 as zero-GP.
        raise
    except Exception as e:
        print(f"player_scraper: failed {slug}: {e}", file=sys.stderr)
        return None
    player = parse_player_page_html(html, season_id, athlete)
    if player is None or not player_has_games(player):
        return None
    repair_player_games_in_place(player)
    return player


def resolve_teams(
    *,
    teams_cache: Path,
    school_slug: str | None,
) -> list[dict]:
    if school_slug:
        team_name: str | None = None
        if teams_cache.is_file():
            try:
                for t in load_teams_from_cache(teams_cache):
                    if t.get("School_Slug") == school_slug:
                        team_name = t.get("Team")
                        break
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        return [{"School_Slug": school_slug, "Team": team_name}]

    if not teams_cache.is_file():
        raise FileNotFoundError(
            f"Teams cache not found at {teams_cache}. "
            "Run scraper.py first, or pass --school-slug for a single team."
        )
    teams = load_teams_from_cache(teams_cache)
    out = []
    seen: set[str] = set()
    for t in teams:
        slug = t.get("School_Slug")
        if not slug or slug in seen:
            continue
        seen.add(str(slug))
        out.append({"School_Slug": str(slug), "Team": t.get("Team")})
    if not out:
        raise ValueError("No School_Slug values found in teams cache.")
    return out


def scrape_all_players(
    *,
    season: str,
    teams: list[dict],
    cache_out: Path,
    workers: int,
    timeout_ms: int,
    resume: bool,
) -> list[dict]:
    existing = load_player_cache(cache_out) if resume else {
        "players": [],
        "season": season,
        "sport": SPORT_KEY,
    }
    # On resume for a different season, start fresh
    if resume and existing.get("season") not in (None, season):
        print(
            f"player_scraper: cache season {existing.get('season')!r} != {season!r}; starting fresh",
            file=sys.stderr,
        )
        players_by_slug: dict[str, dict] = {}
    else:
        players_by_slug = {
            str(p["Player_Slug"]): p
            for p in existing.get("players", [])
            if p.get("Player_Slug")
        }

    done_slugs = set(players_by_slug)
    total_skipped_no_slug = 0
    total_skipped_zero_gp = 0
    total_saved = 0
    consecutive_rate_limits = 0
    max_consecutive_429 = int(os.environ.get("NJ_PLAYER_MAX_CONSECUTIVE_429", "3"))

    for team_i, team in enumerate(teams, start=1):
        school_slug = str(team["School_Slug"])
        team_name = team.get("Team")
        print(
            f"player_scraper: [{team_i}/{len(teams)}] roster {school_slug}",
            file=sys.stderr,
        )
        try:
            athletes = scrape_roster(season, school_slug, team_name, timeout_ms)
            consecutive_rate_limits = 0
        except RateLimitedError as e:
            consecutive_rate_limits += 1
            print(f"player_scraper: roster error {school_slug}: {e}", file=sys.stderr)
            if consecutive_rate_limits >= max_consecutive_429:
                print(
                    f"player_scraper: aborting after {consecutive_rate_limits} consecutive "
                    "429s — NJ.com is rate-limiting this IP. Cache checkpoint kept; "
                    "re-run later with --resume / --players-only once cooled down "
                    "(often 15–60+ minutes after a full schedule scrape).",
                    file=sys.stderr,
                )
                break
            continue
        except Exception as e:
            print(f"player_scraper: roster error {school_slug}: {e}", file=sys.stderr)
            continue

        linked = [a for a in athletes if a.get("Player_Slug")]
        skipped_no_slug = len(athletes) - len(linked)
        total_skipped_no_slug += skipped_no_slug

        to_fetch = [
            a for a in linked if str(a["Player_Slug"]) not in done_slugs
        ]
        already = len(linked) - len(to_fetch)
        skipped_zero = 0
        skipped_fetch = 0
        saved_here = 0

        if to_fetch:
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                futures = {
                    pool.submit(scrape_player, season, athlete, timeout_ms): athlete
                    for athlete in to_fetch
                }
                for fut in as_completed(futures):
                    athlete = futures[fut]
                    try:
                        player = fut.result()
                    except RateLimitedError as e:
                        consecutive_rate_limits += 1
                        print(
                            f"player_scraper: worker rate-limited "
                            f"{athlete.get('Player_Slug')}: {e}",
                            file=sys.stderr,
                        )
                        continue
                    except Exception as e:
                        skipped_fetch += 1
                        print(
                            f"player_scraper: worker error {athlete.get('Player_Slug')}: {e}",
                            file=sys.stderr,
                        )
                        continue
                    if player is None:
                        # Empty season game log on NJ.com (common early season)
                        # or unparseable page — not a hard failure.
                        skipped_zero += 1
                        continue
                    slug = str(player["Player_Slug"])
                    players_by_slug[slug] = player
                    done_slugs.add(slug)
                    saved_here += 1
                    consecutive_rate_limits = 0

        total_skipped_zero_gp += skipped_zero
        total_saved += saved_here
        print(
            f"player_scraper:   {school_slug}: "
            f"roster={len(athletes)} linked={len(linked)} "
            f"new={saved_here} resumed={already} "
            f"skip_no_slug={skipped_no_slug} skip_no_gamelog={skipped_zero} "
            f"skip_fetch_err={skipped_fetch}",
            file=sys.stderr,
        )

        # Checkpoint after each team
        save_player_cache(
            cache_out,
            season=season,
            players=sorted(players_by_slug.values(), key=lambda p: (p.get("Team") or "", p.get("Name") or "")),
        )
        if consecutive_rate_limits >= max_consecutive_429:
            print(
                "player_scraper: aborting — too many 429s mid-roster. Re-run with --resume later.",
                file=sys.stderr,
            )
            break

    print(
        f"player_scraper: done. saved_total={len(players_by_slug)} "
        f"new_this_run={total_saved} "
        f"skip_no_slug={total_skipped_no_slug} skip_zero_gp={total_skipped_zero_gp}",
        file=sys.stderr,
    )
    return list(players_by_slug.values())


def main() -> int:
    # Ensure basketball settings exist (validates sport registry)
    get_sport_settings(SPORT_KEY)

    parser = argparse.ArgumentParser(
        description="Scrape NJ.com boys basketball player game logs (backend/CLI only)."
    )
    parser.add_argument(
        "--season",
        default=DEFAULT_SEASON,
        help=f"Season id (default: {DEFAULT_SEASON}).",
    )
    parser.add_argument(
        "--school-slug",
        default=None,
        help="Scrape a single team roster (e.g. edison-edison).",
    )
    parser.add_argument(
        "--teams-cache",
        type=Path,
        default=None,
        help="Team standings cache with School_Slug values (default: season-named or legacy cache).",
    )
    parser.add_argument(
        "--cache-out",
        type=Path,
        default=None,
        help="Output player cache path (default: player_data_cache_{season}.json).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=int(os.environ.get("NJ_PLAYER_WORKERS", "2")),
        help="Parallel HTTP workers for player pages (default: 2).",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip players already present in --cache-out.",
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=45000,
        help="Per-page timeout in ms (default: 45000).",
    )
    parser.add_argument(
        "--repair-cache",
        action="store_true",
        help="Only repair FT%% column-shift corruption in --cache-out (no scrape).",
    )
    args = parser.parse_args()

    season = args.season.strip()
    timeout_ms = max(5000, args.timeout_ms)
    workers = max(1, args.workers)

    versioned_teams = SCRIPT_DIR / f"data_cache_{season}.json"
    teams_cache = args.teams_cache or (
        versioned_teams
        if versioned_teams.is_file()
        else (DEFAULT_TEAMS_CACHE if season == DEFAULT_SEASON else versioned_teams)
    )
    cache_out = args.cache_out or (SCRIPT_DIR / f"player_data_cache_{season}.json")

    if args.repair_cache:
        fixed_players, fixed_games = repair_player_cache_shifted_stats(cache_out)
        print(
            f"Repaired {fixed_games} games across {fixed_players} players in {cache_out}"
        )
        return 0

    try:
        teams = resolve_teams(teams_cache=teams_cache, school_slug=args.school_slug)
    except (FileNotFoundError, ValueError, OSError, json.JSONDecodeError) as e:
        print(f"player_scraper: {e}", file=sys.stderr)
        return 1

    players = scrape_all_players(
        season=season,
        teams=teams,
        cache_out=cache_out,
        workers=workers,
        timeout_ms=timeout_ms,
        resume=args.resume,
    )
    # Belt-and-suspenders for resumed rows scraped before the FT% header fix.
    fixed_players, fixed_games = repair_players_shifted_stats(players)
    if fixed_games:
        save_player_cache(cache_out, season=season, players=players)
        print(
            f"player_scraper: repaired {fixed_games} shifted games "
            f"across {fixed_players} players before save",
            file=sys.stderr,
        )
    print(f"Saved {len(players)} players to {cache_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
