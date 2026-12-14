"""Shared dashboard logic for NJ Stat Cast sports rankings."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from urllib.parse import quote
import base64

import pandas as pd
import streamlit as st
import altair as alt
from PIL import Image

from cache_storage import (
    ensure_local_cache,
    s3_credentials_configured,
    upload_local_cache,
)

SCRIPT_DIR = Path(__file__).resolve().parent
DATA_CACHE_JSON = SCRIPT_DIR / "data_cache.json"
FOOTBALL_DATA_CACHE_JSON = SCRIPT_DIR / "football_data_cache.json"
PLAYER_DATA_CACHE_JSON = SCRIPT_DIR / "player_data_cache.json"
FOOTBALL_PLAYER_DATA_CACHE_JSON = SCRIPT_DIR / "football_player_data_cache.json"
def _image_path(*candidates: Path) -> Path:
    for path in candidates:
        if path.is_file():
            return path
    return candidates[0]


LOGO_PATH = _image_path(
    SCRIPT_DIR / "Images" / "WhiteNJStatCast_nobackground.png",
    SCRIPT_DIR / "Logo" / "WhiteNJStatCast_nobackground.png",
)
LOGO_WORDMARK_PATH = _image_path(
    SCRIPT_DIR / "Images" / "WhiteNJStatCastWords_noBackground.png",
    SCRIPT_DIR / "Logo" / "WhiteNJStatCastWords_noBackground.png",
)
TAB_ICON_PATH = _image_path(
    SCRIPT_DIR / "Images" / "NJStatCast_nobackground_png.png",
    SCRIPT_DIR / "Logo" / "NJStatCast_nobackground_png.png",
)
BASKETBALL_HOME_IMAGE = _image_path(
    SCRIPT_DIR / "Images" / "basketball_home.webp",
    SCRIPT_DIR / "Images" / "basketball_black and white.png",
    SCRIPT_DIR / "Logo" / "basketball_black and white.png",
)
PAGE_ICON = str(TAB_ICON_PATH) if TAB_ICON_PATH.is_file() else "📊"

# Seasons available in the UI (oldest → newest).
AVAILABLE_SEASONS: tuple[str, ...] = (
    "2023-2024",
    "2024-2025",
    "2025-2026",
    "2026-2027",
)
# Preferred season when opening a sport page.
# Current seasons open on 2026-2027 by default.
DEFAULT_UI_SEASON = "2026-2027"
BASKETBALL_DEFAULT_SEASON = "2026-2027"
FOOTBALL_DEFAULT_SEASON = "2026-2027"
# Unversioned basketball cache files (data_cache.json / player_data_cache.json)
# contain the 2025-2026 season.
BASKETBALL_LEGACY_CACHE_SEASON = "2025-2026"
# Unversioned football_data_cache.json maps to the 2026-2027 S3 object.
FOOTBALL_LEGACY_CACHE_SEASON = "2026-2027"


@dataclass(frozen=True)
class SportPageConfig:
    key: str
    label: str
    cache_path: Path
    page_path: str
    description: str
    home_image: Path | None = None
    player_cache_path: Path | None = None


BASKETBALL_CONFIG = SportPageConfig(
    key="basketball",
    label="Basketball",
    cache_path=DATA_CACHE_JSON,
    page_path="pages/1_Basketball.py",
    description="Statewide Net ratings, conference filters, strength of schedule, and league strength.",
    home_image=BASKETBALL_HOME_IMAGE if BASKETBALL_HOME_IMAGE.is_file() else None,
    player_cache_path=PLAYER_DATA_CACHE_JSON,
)

FOOTBALL_CONFIG = SportPageConfig(
    key="football",
    label="Football",
    cache_path=FOOTBALL_DATA_CACHE_JSON,
    page_path="pages/2_Football.py",
    description="Statewide Net ratings, conference filters, strength of schedule, and league strength.",
    player_cache_path=FOOTBALL_PLAYER_DATA_CACHE_JSON,
)

ALL_POSITIONS = "All positions"
FOOTBALL_POSITION_OPTIONS: tuple[str, ...] = (
    ALL_POSITIONS,
    "QB",
    "RB",
    "WR / TE",
    "OL",
    "DL",
    "LB",
    "DB",
    "Specialists",
    "Other",
)
FOOTBALL_STAT_COLUMNS: dict[str, tuple[str, ...]] = {
    "passing": ("COMP", "ATT", "YDS", "TD", "INT", "LNG"),
    "rushing": ("ATT", "YDS", "TD", "LNG"),
    "receiving": ("REC", "YDS", "TD", "LNG"),
    "defense": ("S", "TFL", "T_SOLO", "T_AST", "T_TOT", "FF", "FR", "INT"),
    "kicking": ("FGM", "FGA", "FG_LNG", "XPM", "XPA", "2PT"),
    "punting": ("PUNTS", "YDS", "LNG", "IN_20"),
    "specialists": ("FGM", "FGA", "FG_LNG", "XPM", "XPA", "2PT", "PUNTS", "YDS", "LNG", "IN_20"),
}
FOOTBALL_SPECIALIST_STAT_CATEGORIES: frozenset[str] = frozenset({"kicking", "punting"})
FOOTBALL_SPECIALTY_LABELS: dict[str, str] = {
    "kicking": "Kicking",
    "punting": "Punting",
}
FOOTBALL_STAT_CATEGORY_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Passing", "passing"),
    ("Rushing", "rushing"),
    ("Receiving", "receiving"),
    ("Defense", "defense"),
    ("Specialists", "specialists"),
)
FOOTBALL_POSITION_CODE_TO_GROUP: dict[str, str] = {
    "QB": "QB",
    "RB": "RB",
    "FB": "RB",
    "WR": "WR / TE",
    "TE": "WR / TE",
    "OL": "OL",
    "OT": "OL",
    "OG": "OL",
    "C": "OL",
    "DL": "DL",
    "DE": "DL",
    "DT": "DL",
    "NG": "DL",
    "LB": "LB",
    "DB": "DB",
    "CB": "DB",
    "S": "DB",
    "FS": "DB",
    "SS": "DB",
    "K": "Specialists",
    "P": "Specialists",
    "LS": "Specialists",
}

ALL_CONFERENCES = "All conferences"
FULL_SEASON = "Full season"
NET_WEIGHT_WIN = 0.3
NET_WEIGHT_SOS = 0.5
NET_WEIGHT_MARGIN = 0.2
NET_COMPONENTS = ("Win_Pct", "SOS", "Avg_Margin")
NET_WEIGHTS = {
    "Win_Pct": NET_WEIGHT_WIN,
    "SOS": NET_WEIGHT_SOS,
    "Avg_Margin": NET_WEIGHT_MARGIN,
}
# Bump when SOS column logic changes so Streamlit cache_data refreshes.
SOS_CACHE_VERSION = 3


def _norm_opponent_name(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _season_year_for_month(season: str, month: int) -> int | None:
    """Map a calendar month onto the start/end year of a `YYYY-YYYY` season id."""
    parts = str(season or "").split("-")
    if len(parts) != 2:
        return None
    try:
        start_year = int(parts[0])
        end_year = int(parts[1])
    except ValueError:
        return None
    # High-school seasons: Aug–Dec → start year; Jan–Jul → end year.
    return start_year if month >= 8 else end_year


def _parse_game_date(value: object, *, season: str | None = None) -> datetime | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    # Schedule rows often use MM/DD without a year.
    if season and re.fullmatch(r"\d{1,2}/\d{1,2}", text):
        try:
            month_s, day_s = text.split("/", 1)
            month = int(month_s)
            day = int(day_s)
            year = _season_year_for_month(season, month)
            if year is None:
                return None
            return datetime(year, month, day)
        except ValueError:
            return None
    return None


def _calendar_week_meta(dt: datetime) -> tuple[str, str]:
    iso = dt.isocalendar()
    key = f"{iso.year}-W{iso.week:02d}"
    monday = datetime.fromisocalendar(iso.year, iso.week, 1)
    sunday = monday + timedelta(days=6)
    if monday.year == sunday.year and monday.month == sunday.month:
        label = (
            f"Week of {monday.strftime('%b')} {monday.day}–{sunday.day}, {monday.year}"
        )
    elif monday.year == sunday.year:
        label = (
            f"Week of {monday.strftime('%b')} {monday.day}–"
            f"{sunday.strftime('%b')} {sunday.day}, {monday.year}"
        )
    else:
        label = (
            f"Week of {monday.strftime('%b')} {monday.day}, {monday.year}–"
            f"{sunday.strftime('%b')} {sunday.day}, {sunday.year}"
        )
    return key, label


def _sequential_week_meta(n: int) -> tuple[str, str]:
    return f"SEQ-{n:02d}", f"Week {n}"


def _week_key_sort_tuple(key: str) -> tuple[int, int, int]:
    if key.startswith("SEQ-"):
        try:
            return (1, int(key.split("-", 1)[1]), 0)
        except ValueError:
            return (1, 0, 0)
    if "-W" in key:
        year_s, week_s = key.split("-W", 1)
        try:
            return (0, int(year_s), int(week_s))
        except ValueError:
            return (0, 0, 0)
    return (2, 0, 0)


def _opponent_dates_by_school(players: list[dict]) -> dict[str, dict[str, list[datetime]]]:
    """Map School_Slug -> normalized opponent -> sorted unique game dates."""
    out: dict[str, dict[str, list[datetime]]] = {}
    for player in players:
        if not isinstance(player, dict):
            continue
        slug = str(player.get("School_Slug") or "").strip()
        if not slug:
            continue
        school = out.setdefault(slug, {})
        for game in player.get("Games") or []:
            if not isinstance(game, dict):
                continue
            dt = _parse_game_date(game.get("Date"))
            if dt is None:
                continue
            opp = _norm_opponent_name(game.get("Opponent"))
            if not opp:
                continue
            school.setdefault(opp, []).append(dt)
    for school in out.values():
        for opp, dates in list(school.items()):
            school[opp] = sorted(set(dates))
    return out


def _annotate_game_list(
    games: list,
    *,
    opp_dates: dict[str, list[datetime]] | None = None,
    allow_sequential: bool = True,
) -> list[dict]:
    """Copy games and attach Week_Key / Week labels (calendar when dated)."""
    annotated: list[dict] = []
    used_dates: dict[str, set[int]] = {}
    completed_idx = 0
    for raw in games:
        if not isinstance(raw, dict):
            continue
        game = dict(raw)
        dt = _parse_game_date(game.get("Date"))
        if dt is None and opp_dates:
            opp = _norm_opponent_name(game.get("Opponent"))
            candidates = opp_dates.get(opp) or []
            used = used_dates.setdefault(opp, set())
            for cand in candidates:
                ts = int(cand.timestamp())
                if ts in used:
                    continue
                dt = cand
                used.add(ts)
                game["Date"] = cand.strftime("%m/%d/%Y")
                break
        if dt is not None:
            key, label = _calendar_week_meta(dt)
            game["Week_Key"] = key
            game["Week"] = label
        elif allow_sequential and (
            game.get("Won") is not None or game.get("PF") is not None
        ):
            completed_idx += 1
            key, label = _sequential_week_meta(completed_idx)
            game["Week_Key"] = key
            game["Week"] = label
        annotated.append(game)
    return annotated


def _annotate_player_games(players: list[dict]) -> list[dict]:
    annotated_players: list[dict] = []
    for player in players:
        if not isinstance(player, dict):
            continue
        copy = dict(player)
        games = player.get("Games") or []
        copy["Games"] = _annotate_game_list(
            games if isinstance(games, list) else [],
            allow_sequential=False,
        )
        annotated_players.append(copy)
    return annotated_players


def _annotate_teams_dataframe_weeks(
    df: pd.DataFrame,
    players: list[dict] | None = None,
) -> pd.DataFrame:
    """Attach week labels to team games (calendar dates when possible)."""
    lookup = _opponent_dates_by_school(players or [])
    allow_sequential = not bool(lookup)
    out = df.copy()
    annotated_games: list[object] = []
    for _, row in out.iterrows():
        games = row.get("Games")
        if not isinstance(games, list):
            annotated_games.append(games)
            continue
        slug = str(row.get("School_Slug") or "").strip()
        annotated_games.append(
            _annotate_game_list(
                games,
                opp_dates=lookup.get(slug),
                allow_sequential=allow_sequential,
            )
        )

    def _has_calendar(games_lists: list[object]) -> bool:
        for games in games_lists:
            if not isinstance(games, list):
                continue
            for game in games:
                key = str(game.get("Week_Key") or "") if isinstance(game, dict) else ""
                if key and not key.startswith("SEQ-"):
                    return True
        return False

    if _has_calendar(annotated_games):
        cleaned: list[object] = []
        for games in annotated_games:
            if not isinstance(games, list):
                cleaned.append(games)
                continue
            cleaned_games = []
            for game in games:
                if not isinstance(game, dict):
                    continue
                g = dict(game)
                if str(g.get("Week_Key") or "").startswith("SEQ-"):
                    g.pop("Week_Key", None)
                    g.pop("Week", None)
                cleaned_games.append(g)
            cleaned.append(cleaned_games)
        annotated_games = cleaned
    elif not allow_sequential:
        # Player dates existed but nothing matched; fall back to game-week order.
        rebuilt: list[object] = []
        for _, row in out.iterrows():
            games = row.get("Games")
            if not isinstance(games, list):
                rebuilt.append(games)
                continue
            rebuilt.append(_annotate_game_list(games, allow_sequential=True))
        annotated_games = rebuilt

    out["Games"] = annotated_games
    return out


def _week_options_from_games(games_iter) -> tuple[list[str], dict[str, str | None]]:
    """Return (select labels, label -> Week_Key). Full season is first label."""
    key_to_label: dict[str, str] = {}
    for games in games_iter:
        if not isinstance(games, list):
            continue
        for game in games:
            if not isinstance(game, dict):
                continue
            key = game.get("Week_Key")
            label = game.get("Week")
            if not key or not label:
                continue
            key_to_label[str(key)] = str(label)
    # Prefer calendar weeks when both styles somehow coexist.
    calendar_keys = [k for k in key_to_label if not k.startswith("SEQ-")]
    keys = calendar_keys if calendar_keys else list(key_to_label.keys())
    keys = sorted(keys, key=_week_key_sort_tuple)
    labels = [FULL_SEASON] + [key_to_label[k] for k in keys]
    label_to_key: dict[str, str | None] = {
        FULL_SEASON: None,
        **{key_to_label[k]: k for k in keys},
    }
    return labels, label_to_key


def _week_options_from_teams_df(df: pd.DataFrame) -> tuple[list[str], dict[str, str | None]]:
    if df is None or df.empty or "Games" not in df.columns:
        return [FULL_SEASON], {FULL_SEASON: None}
    return _week_options_from_games(df["Games"].tolist())


def _week_options_from_players(players: list[dict]) -> tuple[list[str], dict[str, str | None]]:
    return _week_options_from_games(
        (p.get("Games") if isinstance(p, dict) else None) for p in players
    )


def _filter_games_by_week(games: list, week_key: str | None) -> list[dict]:
    if not week_key:
        return [dict(g) for g in games if isinstance(g, dict)]
    return [
        dict(g)
        for g in games
        if isinstance(g, dict) and g.get("Week_Key") == week_key
    ]


def _finalize_team_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Recompute NJ-only stats, pace, Net rank, and conference strength."""
    if df is None or df.empty:
        return df
    out = df.copy()
    keep_idx: list = []
    for idx, row in out.iterrows():
        games = row.get("Games")
        if not isinstance(games, list) or not games:
            continue
        record = _nj_record_from_games(games)
        if record is None:
            continue
        for key, val in record.items():
            out.at[idx, key] = val
        keep_idx.append(idx)
    if not keep_idx:
        return out.iloc[0:0].copy()
    out = out.loc[keep_idx].copy()
    out = _recompute_sos_on_dataframe(out)
    out = _add_pace(out)
    out = _rank_by_net(out)
    out = _add_conference_strength(out)
    return out


def _teams_dataframe_for_week(df: pd.DataFrame, week_key: str | None) -> pd.DataFrame:
    if df is None or df.empty:
        return df
    if not week_key:
        return df
    rows: list[dict] = []
    for _, row in df.iterrows():
        games = row.get("Games")
        if not isinstance(games, list):
            continue
        filtered = _filter_games_by_week(games, week_key)
        if not filtered:
            continue
        new_row = row.to_dict()
        new_row["Games"] = filtered
        rows.append(new_row)
    if not rows:
        return df.iloc[0:0].copy()
    return _finalize_team_frame(pd.DataFrame(rows))


def _aggregate_player_games(games: list[dict]) -> dict[str, int] | None:
    completed = [
        g
        for g in games
        if isinstance(g, dict)
        and (
            g.get("GP")
            or g.get("PTS") is not None
            or g.get("REB") is not None
            or g.get("AST") is not None
            or g.get("STL") is not None
            or g.get("BLK") is not None
        )
    ]
    if not completed:
        return None
    gp = 0
    pts = reb = ast = stl = blk = 0
    for g in completed:
        gp_val = pd.to_numeric(g.get("GP"), errors="coerce")
        gp += int(gp_val) if pd.notna(gp_val) and float(gp_val) > 0 else 1
        for key, bucket in (
            ("PTS", "pts"),
            ("REB", "reb"),
            ("AST", "ast"),
            ("STL", "stl"),
            ("BLK", "blk"),
        ):
            val = pd.to_numeric(g.get(key), errors="coerce")
            add = int(val) if pd.notna(val) else 0
            if bucket == "pts":
                pts += add
            elif bucket == "reb":
                reb += add
            elif bucket == "ast":
                ast += add
            elif bucket == "stl":
                stl += add
            else:
                blk += add
    return {"GP": gp, "PTS": pts, "REB": reb, "AST": ast, "STL": stl, "BLK": blk}


def _cache_file_fingerprint(cache_path: Path | None) -> tuple[str, int, int] | None:
    """Stable cache key for a JSON data file (path + mtime_ns + size)."""
    if cache_path is None or not cache_path.is_file():
        return None
    try:
        stat = cache_path.stat()
    except OSError:
        return None
    return (str(cache_path.resolve()), int(stat.st_mtime_ns), int(stat.st_size))


@st.cache_data(show_spinner=False)
def _cached_load_raw_players(
    path: str, mtime_ns: int, size: int
) -> tuple[list[dict], str | None]:
    del mtime_ns, size  # fingerprint inputs only
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return [], None
    players = payload.get("players") or []
    if not isinstance(players, list):
        return [], payload.get("last_updated")
    cleaned = [p for p in players if isinstance(p, dict)]
    # Fix FT%→PTS column shift still present in older S3 caches.
    from player_scraper import repair_players_shifted_stats

    repair_players_shifted_stats(cleaned)
    return cleaned, payload.get("last_updated")


@st.cache_data(show_spinner=False)
def _cached_annotate_players(
    path: str, mtime_ns: int, size: int
) -> tuple[list[dict], str | None]:
    players, last_updated = _cached_load_raw_players(path, mtime_ns, size)
    if not players:
        return [], last_updated
    return _annotate_player_games(players), last_updated


def load_raw_players(cache_path: Path | None) -> tuple[list[dict], str | None]:
    fp = _cache_file_fingerprint(cache_path)
    if fp is None:
        return [], None
    return _cached_load_raw_players(*fp)


def load_annotated_players(cache_path: Path | None) -> tuple[list[dict], str | None]:
    """Load player cache and attach week labels (cached across reruns)."""
    fp = _cache_file_fingerprint(cache_path)
    if fp is None:
        return [], None
    return _cached_annotate_players(*fp)


def _stat_int(game: dict, key: str) -> int:
    value = game.get(key)
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        num = pd.to_numeric(value, errors="coerce")
        return int(num) if pd.notna(num) else 0


def _game_performance_tags(game: dict) -> list[str]:
    """Return milestone labels for a single basketball game line (any-one criteria)."""
    if not isinstance(game, dict):
        return []
    pts = _stat_int(game, "PTS")
    reb = _stat_int(game, "REB")
    ast = _stat_int(game, "AST")
    blk = _stat_int(game, "BLK")
    stl = _stat_int(game, "STL")
    threes = _stat_int(game, "3PT")
    tags: list[str] = []
    if pts >= 30:
        tags.append("30+ PTS")
    if pts + reb + ast >= 40:
        tags.append("40+ PRA")
    if blk >= 8:
        tags.append("8+ BLK")
    if stl >= 8:
        tags.append("8+ STL")
    if blk + stl >= 12:
        tags.append("12+ BLK+STL")
    if sum(1 for value in (pts, reb, ast, stl, blk) if value >= 10) >= 3:
        tags.append("Triple-double")
    if pts >= 5 and reb >= 5 and ast >= 5 and stl >= 5 and blk >= 5:
        tags.append("5x5")
    if ast >= 15:
        tags.append("15+ AST")
    if reb >= 20:
        tags.append("20+ REB")
    if threes >= 8:
        tags.append("8+ 3PT")
    return tags


def _collect_week_performances(players: list[dict]) -> dict[str, list[dict]]:
    """Group qualifying single-game performances by Week_Key."""
    by_week: dict[str, list[dict]] = {}
    for player in players:
        if not isinstance(player, dict):
            continue
        games = player.get("Games") or []
        if not isinstance(games, list):
            continue
        name = str(player.get("Name") or "").strip()
        player_slug = str(player.get("Player_Slug") or "").strip()
        team = str(player.get("Team") or "").strip()
        school_slug = str(player.get("School_Slug") or "").strip()
        player_class = str(player.get("Class") or "").strip() or None
        for game in games:
            if not isinstance(game, dict):
                continue
            tags = _game_performance_tags(game)
            if not tags:
                continue
            week_key = str(game.get("Week_Key") or "").strip()
            if not week_key:
                continue
            pts = _stat_int(game, "PTS")
            reb = _stat_int(game, "REB")
            ast = _stat_int(game, "AST")
            stl = _stat_int(game, "STL")
            blk = _stat_int(game, "BLK")
            threes = _stat_int(game, "3PT")
            row = {
                "Week_Key": week_key,
                "Week": game.get("Week"),
                "Date": game.get("Date"),
                "Player": name,
                "Player_Slug": player_slug,
                "Team": team,
                "School_Slug": school_slug,
                "Class": player_class,
                "Opponent": str(game.get("Opponent") or "").strip(),
                "Opponent_Slug": str(game.get("Opponent_Slug") or "").strip() or None,
                "Result": _game_result_label(game) or game.get("Result"),
                "PTS": pts,
                "REB": reb,
                "AST": ast,
                "STL": stl,
                "BLK": blk,
                "3PT": threes,
                "Tags": ", ".join(tags),
                "_sort_date": _parse_game_date(game.get("Date")),
            }
            by_week.setdefault(week_key, []).append(row)

    for rows in by_week.values():
        rows.sort(
            key=lambda r: (
                -int(r.get("PTS") or 0),
                -(
                    r["_sort_date"].timestamp()
                    if isinstance(r.get("_sort_date"), datetime)
                    else 0.0
                ),
            )
        )
        for row in rows:
            row.pop("_sort_date", None)
    return by_week


@st.cache_data(show_spinner=False)
def _cached_week_performances(
    path: str, mtime_ns: int, size: int
) -> dict[str, list[dict]]:
    players, _ = _cached_annotate_players(path, mtime_ns, size)
    if not players:
        return {}
    return _collect_week_performances(players)


def load_week_performances(cache_path: Path | None) -> dict[str, list[dict]]:
    """Load cached single-game performances of the week, keyed by Week_Key."""
    fp = _cache_file_fingerprint(cache_path)
    if fp is None:
        return {}
    return _cached_week_performances(*fp)


def _week_selectbox(
    *,
    labels: list[str],
    label_to_key: dict[str, str | None],
    widget_key: str,
) -> str | None:
    selected_label = st.selectbox(
        "Week",
        options=labels,
        index=0,
        key=widget_key,
        help="Filter leaderboard stats to a single week, or keep the full season.",
    )
    return label_to_key.get(selected_label)


def _season_key(season: str) -> str:
    return season.replace("-", "_")


def team_cache_path_for_season(sport: SportPageConfig, season: str) -> Path:
    """Resolve team rankings cache for a season (legacy unversioned file for current)."""
    if sport.key == "basketball":
        versioned = SCRIPT_DIR / f"data_cache_{season}.json"
        # Refresh from S3 when remote is newer (nightly uploads).
        ensured = ensure_local_cache(versioned)
        if ensured is not None and ensured.is_file():
            return ensured
        # Legacy data_cache.json is the 2025-2026 scrape, not 2026-2027+.
        if season == BASKETBALL_LEGACY_CACHE_SEASON:
            legacy_ensured = ensure_local_cache(DATA_CACHE_JSON)
            if legacy_ensured is not None and legacy_ensured.is_file():
                return legacy_ensured
        return versioned

    if sport.key == "football":
        versioned = SCRIPT_DIR / f"football_data_cache_{season}.json"
        legacy = FOOTBALL_DATA_CACHE_JSON
        ensured = ensure_local_cache(versioned)
        if ensured is not None and ensured.is_file():
            return ensured
        if season == FOOTBALL_LEGACY_CACHE_SEASON:
            legacy_ensured = ensure_local_cache(legacy)
            if legacy_ensured is not None and legacy_ensured.is_file():
                return legacy_ensured
        return versioned

    ensured = ensure_local_cache(sport.cache_path)
    return ensured if ensured is not None else sport.cache_path


def default_season_for_sport(sport: SportPageConfig) -> str:
    if sport.key == "basketball":
        return BASKETBALL_DEFAULT_SEASON
    if sport.key == "football":
        return FOOTBALL_DEFAULT_SEASON
    return DEFAULT_UI_SEASON


def player_cache_path_for_season(sport: SportPageConfig, season: str) -> Path | None:
    """Resolve player stats cache for a season; None if sport has no players."""
    if sport.player_cache_path is None:
        return None

    if sport.key == "football":
        versioned = SCRIPT_DIR / f"football_player_data_cache_{season}.json"
        legacy = FOOTBALL_PLAYER_DATA_CACHE_JSON
        ensured = ensure_local_cache(versioned)
        if ensured is not None and ensured.is_file():
            return ensured
        # Unversioned football player cache is the 2025-2026 scrape.
        if season == "2025-2026":
            legacy_ensured = ensure_local_cache(legacy)
            if legacy_ensured is not None and legacy_ensured.is_file():
                return legacy_ensured
        return versioned

    # Basketball: versioned season file first; refresh from S3 when newer.
    versioned = SCRIPT_DIR / f"player_data_cache_{season}.json"
    ensured = ensure_local_cache(versioned)
    if ensured is not None and ensured.is_file():
        return ensured
    if season == BASKETBALL_LEGACY_CACHE_SEASON:
        legacy_ensured = ensure_local_cache(PLAYER_DATA_CACHE_JSON)
        if legacy_ensured is not None and legacy_ensured.is_file():
            return legacy_ensured
    return versioned


# (display label, header tooltip) for st.dataframe column_config
COLUMN_HELP: dict[str, tuple[str, str]] = {
    "Rank": ("Rank", "Order by Net rating within the current view (statewide or selected conference)."),
    "Net": (
        "Net",
        "Composite rating: 0.5×norm(SOS) + 0.3×norm(Win%) + 0.2×norm(Avg Margin). "
        "SOS here is games played so far (not the full posted schedule). "
        "Each input is min–max scaled to 0–1 in the current view.",
    ),
    "Team": ("Team", "School name from NJ.com standings."),
    "Conference": ("Conference", "NJ.com conference assignment for this season."),
    "Conf_Strength": (
        "Conf Strength",
        "Average win% of all teams in this conference (statewide). "
        "Higher means a stronger league by win record.",
    ),
    "GP": ("GP", "Games played vs in-state opponents (from schedule when available)."),
    "W-L": (
        "W-L",
        "Wins and losses vs in-state opponents only (Opponent_Slug present). "
        "Out-of-state/national games excluded when schedule data exists.",
    ),
    "Win_Pct": (
        "Win%",
        "Winning percentage vs in-state opponents only (Opponent_Slug present). "
        "Out-of-state/national games excluded when schedule data exists.",
    ),
    "PF": ("PF", "Total points scored vs in-state opponents (when schedule data exists)."),
    "PA": ("PA", "Total points allowed vs in-state opponents (when schedule data exists)."),
    "Pace": (
        "Pace",
        "Average of points for and points against per game: ((PF/GP) + (PA/GP)) ÷ 2.",
    ),
    "Avg_Margin": (
        "Avg Margin",
        "Average scoring margin vs in-state opponents: (PF − PA) ÷ GP. "
        "National/out-of-state games excluded when schedule data exists.",
    ),
    "SOS": (
        "SOS (played)",
        "Strength of schedule vs in-state opponents already played: "
        "(2 × opponents' avg win% + opponents' opponents' avg win%) ÷ 3. "
        "Used in Net rankings.",
    ),
    "SOS_Season": (
        "SOS (season)",
        "Strength of schedule vs every in-state opponent on the posted schedule "
        "(including games not played yet). Same formula as SOS; opponent win% "
        "values are still current season records.",
    ),
    "Opp_Win_Pct": (
        "Opp Win%",
        "Average win% of in-state opponents already played.",
    ),
    "Opp_Opp_Win_Pct": (
        "Opp Opp Win%",
        "Average win% of in-state opponents' opponents (played slate).",
    ),
    "Player": ("Player", "Athlete name from NJ.com roster / player page."),
    "Opponent": ("Opponent", "Opposing school from the schedule."),
    "Date": ("Date", "Game date from NJ.com game logs."),
    "Result": ("Result", "Win/loss and final score from the game log."),
    "Box": ("Box score", "Open the player box score assembled from game logs."),
    "Class": ("Class", "Grade/class year from the roster."),
    "Positions": ("Pos", "Listed position(s) from the roster."),
    "PTS": ("PTS", "Season points total from NJ.com game logs."),
    "REB": ("REB", "Season rebounds total from NJ.com game logs."),
    "AST": ("AST", "Season assists total from NJ.com game logs."),
    "STL": ("STL", "Steals from NJ.com game logs."),
    "BLK": ("BLK", "Blocks from NJ.com game logs."),
    "3PT": ("3PT", "Three-pointers made from NJ.com game logs."),
    "Tags": (
        "Tags",
        "Milestone thresholds hit in this single game "
        "(30+ PTS, 40+ PRA, 8+ BLK/STL, triple-double, 5x5, etc.).",
    ),
    "PPG": ("PPG", "Points per game: PTS ÷ GP."),
    "RPG": ("RPG", "Rebounds per game: REB ÷ GP."),
    "APG": ("APG", "Assists per game: AST ÷ GP."),
    "SPG": ("SPG", "Steals per game: STL ÷ GP."),
    "BPG": ("BPG", "Blocks per game: BLK ÷ GP."),
    "Team_Pts_Pct": (
        "Team Points %",
        "Share of team points scored by this player: (player PTS ÷ team points) × 100. "
        "Denominator sums points from all completed team games including out-of-state, "
        "matching all-games player PTS. Team Net / leaderboard PF stay in-state only. "
        "Uses the same week filter as the player totals when a week is selected.",
    ),
    "Number": ("#", "Jersey number from the roster."),
    "Stat_Category": ("Category", "Stat table from NJ.com (passing, rushing, receiving, defense)."),
    "Position_Group": ("Pos Group", "Primary position group derived from roster positions."),
    "COMP": ("COMP", "Pass completions."),
    "ATT": ("ATT", "Pass or rush attempts."),
    "YDS": ("YDS", "Yards gained."),
    "TD": ("TD", "Touchdowns."),
    "INT": ("INT", "Interceptions thrown (passing) or caught (defense)."),
    "LNG": ("LNG", "Longest play."),
    "REC": ("REC", "Receptions."),
    "S": ("S", "Sacks."),
    "TFL": ("TFL", "Tackles for loss."),
    "T_SOLO": ("T/SOLO", "Solo tackles."),
    "T_AST": ("T/AST", "Assisted tackles."),
    "T_TOT": ("T/TOT", "Total tackles."),
    "FF": ("FF", "Forced fumbles."),
    "FR": ("FR", "Fumble recoveries."),
    "Specialty": ("Specialty", "Kicking or punting stat line from NJ.com."),
    "FGM": ("FGM", "Field goals made."),
    "FGA": ("FGA", "Field goals attempted."),
    "FG_LNG": ("FG LNG", "Longest field goal made (yards)."),
    "XPM": ("XPM", "Extra points made."),
    "XPA": ("XPA", "Extra points attempted."),
    "2PT": ("2PT", "Two-point conversions made."),
    "PUNTS": ("Punts", "Punts."),
    "IN_20": ("IN 20", "Punts downed inside the 20."),
}

APP_CSS = """
<style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');

    :root {
        --nj-bg: #09090b;
        --nj-surface: #18181b;
        --nj-surface-raised: #1f1f23;
        --nj-border: #27272a;
        --nj-border-subtle: #3f3f46;
        --nj-text: #fafafa;
        --nj-text-muted: #a1a1aa;
        --nj-text-faint: #71717a;
        --nj-accent: #2563eb;
        --nj-accent-hover: #1d4ed8;
        --nj-radius: 12px;
        --nj-radius-sm: 8px;
    }

    html, body, [class*="css"] {
        font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
    }

    .stApp {
        background: linear-gradient(180deg, #09090b 0%, #0c0c0f 100%);
        color: var(--nj-text);
    }

    .block-container {
        max-width: 1200px;
        padding-top: 3.75rem;
        padding-bottom: 3rem;
    }

    header[data-testid="stHeader"] {
        background: rgba(9, 9, 11, 0.85);
        backdrop-filter: blur(8px);
        border-bottom: 1px solid var(--nj-border);
    }

    header[data-testid="stHeader"] a {
        color: var(--nj-text-muted) !important;
        font-weight: 500;
        text-decoration: none !important;
    }

    header[data-testid="stHeader"] a[aria-current="page"] {
        color: var(--nj-text) !important;
        font-weight: 600;
    }

    [data-testid="stSidebar"],
    [data-testid="stSidebarCollapsedControl"],
    [data-testid="collapsedControl"],
    section[data-testid="stSidebar"] {
        display: none !important;
        width: 0 !important;
        min-width: 0 !important;
        transform: translateX(-100%) !important;
    }

    [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p,
    [data-testid="stSidebar"] label,
    [data-testid="stSidebar"] .stCaption,
    [data-testid="stSidebar"] h1,
    [data-testid="stSidebar"] h2,
    [data-testid="stSidebar"] h3 {
        display: none !important;
    }

    [data-testid="stSidebar"],
    [data-testid="stSidebarCollapsedControl"],
    button[kind="headerNoPadding"] {
        display: none !important;
    }

    section[data-testid="stSidebar"] {
        display: none !important;
        width: 0 !important;
        min-width: 0 !important;
    }

    #MainMenu, footer {
        visibility: hidden;
    }

    [data-testid="stHeader"] [data-testid="stDecoration"] {
        background: var(--nj-border);
    }

    [data-testid="stMarkdownContainer"] h1,
    [data-testid="stMarkdownContainer"] h2,
    [data-testid="stMarkdownContainer"] h3 {
        color: var(--nj-text) !important;
        letter-spacing: -0.02em;
    }

    .stCaption, [data-testid="stMarkdownContainer"] p {
        color: var(--nj-text-muted) !important;
        line-height: 1.6;
    }

    .stButton > button[kind="primary"],
    .stButton > button[data-testid="stBaseButton-primary"] {
        background: var(--nj-accent) !important;
        color: #fff !important;
        border: none !important;
        border-radius: var(--nj-radius-sm) !important;
        font-weight: 600 !important;
        padding: 0.625rem 1.25rem !important;
        transition: background 0.15s ease, transform 0.15s ease;
    }

    .stButton > button[kind="primary"]:hover,
    .stButton > button[data-testid="stBaseButton-primary"]:hover {
        background: var(--nj-accent-hover) !important;
        border: none !important;
        color: #fff !important;
    }

    .stButton > button {
        border-radius: var(--nj-radius-sm) !important;
        font-weight: 500 !important;
    }

    [data-testid="stMetric"] {
        background: var(--nj-surface);
        border: 1px solid var(--nj-border);
        border-radius: var(--nj-radius);
        padding: 1rem 1.25rem;
    }

    [data-testid="stMetric"] label {
        color: var(--nj-text-faint) !important;
        font-size: 0.75rem !important;
        font-weight: 600 !important;
        letter-spacing: 0.06em;
        text-transform: uppercase;
    }

    [data-testid="stMetric"] div[data-testid="stMetricValue"] {
        color: var(--nj-text) !important;
        font-weight: 700 !important;
        letter-spacing: -0.02em;
    }

    [data-testid="stDataFrame"] {
        border: 1px solid var(--nj-border);
        border-radius: var(--nj-radius);
        overflow: hidden;
        box-shadow: 0 1px 2px rgba(0, 0, 0, 0.24);
    }

    [data-testid="stDataFrame"] div[role="columnheader"] {
        background: #f4f4f5 !important;
        font-weight: 600 !important;
        font-size: 0.8125rem !important;
    }

    [data-testid="stDataFrame"] div[role="gridcell"],
    [data-testid="stDataFrame"] span {
        font-size: 0.875rem !important;
    }

    [data-baseweb="select"] > div,
    [data-testid="stTextInput"] input,
    [data-testid="stTextArea"] textarea {
        background: var(--nj-surface-raised) !important;
        border: 1px solid var(--nj-border) !important;
        border-radius: var(--nj-radius-sm) !important;
        color: var(--nj-text) !important;
    }

    [data-testid="stExpander"] {
        background: var(--nj-surface);
        border: 1px solid var(--nj-border);
        border-radius: var(--nj-radius);
    }

    hr {
        border-color: var(--nj-border) !important;
        margin: 2rem 0 !important;
    }

    .nj-hero {
        text-align: center;
        padding: 3.5rem 1rem 2.5rem;
        margin-bottom: 1rem;
    }

    .nj-eyebrow {
        display: inline-block;
        margin: 0 0 1rem;
        padding: 0.35rem 0.75rem;
        font-size: 0.75rem;
        font-weight: 600;
        letter-spacing: 0.08em;
        text-transform: uppercase;
        color: #93c5fd !important;
        background: rgba(37, 99, 235, 0.12);
        border: 1px solid rgba(37, 99, 235, 0.25);
        border-radius: 999px;
    }

    .nj-hero h1 {
        margin: 0 0 0.75rem;
        font-size: clamp(2.25rem, 5vw, 3.25rem);
        font-weight: 700;
        letter-spacing: -0.04em;
        line-height: 1.1;
        color: var(--nj-text) !important;
    }

    .nj-hero-sub {
        max-width: 34rem;
        margin: 0 auto;
        font-size: 1.0625rem;
        color: var(--nj-text-muted) !important;
    }

    .nj-card {
        background: var(--nj-surface);
        border: 1px solid var(--nj-border);
        border-radius: var(--nj-radius);
        padding: 1.5rem;
        transition: border-color 0.15s ease, box-shadow 0.15s ease;
    }

    .nj-card:hover {
        border-color: var(--nj-border-subtle);
        box-shadow: 0 8px 24px rgba(0, 0, 0, 0.25);
    }

    .nj-card-label {
        margin: 0 0 0.35rem;
        font-size: 0.6875rem;
        font-weight: 600;
        letter-spacing: 0.08em;
        text-transform: uppercase;
        color: var(--nj-text-faint) !important;
    }

    .nj-card h3 {
        margin: 0 0 0.5rem;
        font-size: 1.25rem;
        font-weight: 600;
        color: var(--nj-text) !important;
    }

    .nj-card p {
        margin: 0;
        font-size: 0.9375rem;
        color: var(--nj-text-muted) !important;
    }

    [data-testid="stVerticalBlockBorderWrapper"]:has(.nj-sport-card-wrap) {
        background: var(--nj-surface) !important;
        border-color: var(--nj-border) !important;
        border-radius: var(--nj-radius) !important;
        overflow: hidden;
        padding: 0 !important;
        transition: border-color 0.15s ease, box-shadow 0.15s ease;
    }

    [data-testid="stVerticalBlockBorderWrapper"]:has(.nj-sport-card-wrap):hover {
        border-color: var(--nj-border-subtle) !important;
        box-shadow: 0 8px 24px rgba(0, 0, 0, 0.25);
    }

    [data-testid="stVerticalBlockBorderWrapper"]:has(.nj-sport-card-wrap) [data-testid="stImage"] {
        margin: 0;
    }

    [data-testid="stVerticalBlockBorderWrapper"]:has(.nj-sport-card-wrap) [data-testid="stImage"] img {
        display: block;
        width: 100%;
        max-height: 240px;
        object-fit: cover;
        object-position: center 35%;
        border-bottom: 1px solid var(--nj-border);
    }

    .nj-sport-card-body {
        padding: 1.5rem 1.5rem 0;
    }

    [data-testid="stVerticalBlockBorderWrapper"]:has(.nj-sport-card-wrap) .stButton {
        padding: 0.75rem 1.5rem 1.5rem;
    }

    .nj-sport-card-body h3 {
        margin: 0 0 0.5rem;
        font-size: 1.25rem;
        font-weight: 600;
        color: var(--nj-text) !important;
    }

    .nj-page-header {
        margin-bottom: 1.75rem;
        padding-bottom: 1.5rem;
        border-bottom: 1px solid var(--nj-border);
    }

    .nj-sport-hero {
        display: flex;
        align-items: stretch;
        gap: 1.25rem;
        margin-top: 0.75rem;
        margin-bottom: 1.75rem;
        padding-bottom: 1.5rem;
        border-bottom: 1px solid var(--nj-border);
    }

    .nj-sport-hero .nj-eyebrow {
        margin-top: 0.35rem;
    }

    .nj-sport-hero .nj-page-header {
        flex: 1;
        min-width: 0;
        margin-bottom: 0;
        padding-bottom: 0;
        border-bottom: none;
    }

    .nj-sport-hero-logo-wrap {
        flex: 0 0 auto;
        display: flex;
        align-items: stretch;
        max-width: 12rem;
    }

    .nj-sport-hero-logo {
        height: 100%;
        width: auto;
        max-width: 100%;
        object-fit: contain;
        object-position: left center;
    }

    .nj-page-header h1 {
        margin: 0.5rem 0 0.5rem;
        font-size: 2rem;
        font-weight: 700;
        letter-spacing: -0.03em;
    }

    .nj-page-sub {
        margin: 0;
        max-width: 42rem;
        font-size: 1rem;
        color: var(--nj-text-muted) !important;
    }

    .nj-section-title {
        margin: 0 0 0.35rem;
        font-size: 1.125rem;
        font-weight: 600;
        color: var(--nj-text) !important;
        letter-spacing: -0.01em;
    }

    .nj-section-desc {
        margin: 0 0 1rem;
        font-size: 0.875rem;
        color: var(--nj-text-faint) !important;
    }

    .nj-last-updated {
        margin: -0.75rem 0 1.25rem;
        font-size: 0.8125rem;
        color: var(--nj-text-faint) !important;
    }
</style>
"""

DARK_CSS = APP_CSS


def _ga_measurement_id() -> str | None:
    """GA4 ID from env (Railway) or Streamlit secrets (local / Cloud)."""
    for key in ("GOOGLE_ANALYTICS_ID", "GA_MEASUREMENT_ID"):
        env_val = os.environ.get(key)
        if env_val and str(env_val).strip():
            return str(env_val).strip()
    try:
        secrets = getattr(st, "secrets", None)
        if secrets is None:
            return None
        for key in ("GOOGLE_ANALYTICS_ID", "GA_MEASUREMENT_ID"):
            if key in secrets:
                text = str(secrets[key]).strip()
                if text:
                    return text
    except Exception:
        return None
    return None


def _inject_google_analytics() -> None:
    """Load gtag once and send a page_view when the path changes (SPA-safe)."""
    measurement_id = _ga_measurement_id()
    if not measurement_id:
        return
    if not re.fullmatch(r"G-[A-Z0-9]+", measurement_id, flags=re.IGNORECASE):
        return

    # Escape for JS string literal (measurement IDs are alphanumeric + hyphen).
    mid = measurement_id.replace("\\", "\\\\").replace("'", "\\'")
    st.html(
        f"""
<script>
(function () {{
  var id = '{mid}';
  var path = window.location.pathname + window.location.search;
  window.dataLayer = window.dataLayer || [];
  function gtag() {{ window.dataLayer.push(arguments); }}
  window.gtag = window.gtag || gtag;

  if (!window.__njGaLoaded) {{
    window.__njGaLoaded = true;
    var s = document.createElement('script');
    s.async = true;
    s.src = 'https://www.googletagmanager.com/gtag/js?id=' + id;
    document.head.appendChild(s);
    gtag('js', new Date());
    gtag('config', id, {{ send_page_view: false }});
  }}

  if (window.__njGaPath !== path) {{
    window.__njGaPath = path;
    gtag('event', 'page_view', {{
      page_path: path,
      page_location: window.location.href,
      page_title: document.title
    }});
  }}
}})();
</script>
""",
        unsafe_allow_javascript=True,
    )


def inject_app_styles() -> None:
    st.markdown(APP_CSS, unsafe_allow_html=True)
    _inject_google_analytics()


@lru_cache(maxsize=4)
def _logo_cropped_sides(path: str, side_crop: float = 0.2) -> Image.Image:
    """Crop `side_crop` fraction from left and right (keep center width)."""
    img = Image.open(path).convert("RGBA")
    w, h = img.size
    left = int(round(w * side_crop))
    right = int(round(w * (1.0 - side_crop)))
    if right <= left:
        return img
    return img.crop((left, 0, right, h))


@lru_cache(maxsize=1)
def _logo_png_data_uri() -> str | None:
    if not LOGO_PATH.is_file():
        return None
    img = _logo_cropped_sides(str(LOGO_PATH), 0.2)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _render_wordmark(*, use_container_width: bool = True) -> None:
    path = LOGO_WORDMARK_PATH if LOGO_WORDMARK_PATH.is_file() else LOGO_PATH
    if path.is_file():
        st.image(str(path), use_container_width=use_container_width)


def _render_home_sport_card(sport: SportPageConfig) -> None:
    _, center, _ = st.columns([1, 1.4, 1])
    with center:
        with st.container(border=True):
            st.markdown('<div class="nj-sport-card-wrap" aria-hidden="true"></div>', unsafe_allow_html=True)
            if sport.home_image and sport.home_image.is_file():
                st.image(str(sport.home_image), use_container_width=True)
            st.markdown(
                f"""
                <div class="nj-sport-card-body">
                    <p class="nj-card-label">Season analytics</p>
                    <h3>{sport.label}</h3>
                    <p>{sport.description}</p>
                </div>
                """,
                unsafe_allow_html=True,
            )
            if st.button(
                f"Open {sport.label.lower()} rankings",
                type="primary",
                use_container_width=True,
                key=f"open_{sport.key}",
            ):
                st.switch_page(sport.page_path)


def render_home_page(sports: list[SportPageConfig]) -> None:
    _, logo_col, _ = st.columns([0.75, 2.5, 0.75])
    with logo_col:
        _render_wordmark()

    st.markdown(
        """
        <div class="nj-hero">
            <p class="nj-eyebrow">New Jersey High School Sports</p>
            <p class="nj-hero-sub">
                Rankings and analytics built from NJ.com standings and schedules.
            </p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    for sport in sports:
        _render_home_sport_card(sport)


def _minmax_normalize(series: pd.Series) -> pd.Series:
    valid = series.dropna()
    if valid.empty:
        return pd.Series(0.0, index=series.index)
    lo, hi = valid.min(), valid.max()
    if hi == lo:
        return pd.Series(0.5, index=series.index)
    return ((series - lo) / (hi - lo)).fillna(0.0)


LINK_COLUMN_DISPLAY_TEXT = r"[?&]label=([^&]*)"
GAME_LOG_LINK_COLS = frozenset({"Team", "Player", "Box"})

# Streamlit LinkColumn opens via window.open(url, "_blank"), not a normal <a> click.
# Patch window.open in the main page (via st.html) so in-app game-log URLs stay
# in the same tab. Do NOT use components.html — that iframe is sandboxed and
# location changes from a patched open are ignored (clicks appear to do nothing).
_SAME_TAB_LINKS_JS = """
<script>
(function () {
  function isInAppGameLogUrl(url) {
    const href = String(url || "");
    return href.indexOf("view=") !== -1 && href.indexOf("slug=") !== -1;
  }

  function navigateSameTab(url) {
    const abs = new URL(String(url), window.location.href).href;
    window.location.assign(abs);
  }

  if (!window.__njOpenPatched) {
    window.__njOpenPatched = true;
    const originalOpen = window.open.bind(window);
    window.open = function (url, target, features) {
      if (isInAppGameLogUrl(url)) {
        navigateSameTab(url);
        return null;
      }
      return originalOpen(url, target, features);
    };
  }

  function retargetAnchors() {
    document.querySelectorAll('a[href*="view="][href*="slug="], a.nj-same-tab').forEach(function (a) {
      if (a.getAttribute("target") !== "_self") {
        a.setAttribute("target", "_self");
        a.removeAttribute("rel");
      }
    });
  }
  retargetAnchors();
  if (!window.__njSameTabObs) {
    window.__njSameTabObs = new MutationObserver(retargetAnchors);
    window.__njSameTabObs.observe(document.body, { childList: true, subtree: true });
  }
})();
</script>
"""


def _enable_same_tab_in_app_links() -> None:
    # window.open patch survives Streamlit reruns; skip re-injecting the script.
    if st.session_state.get("_nj_same_tab_js"):
        return
    st.html(_SAME_TAB_LINKS_JS, unsafe_allow_javascript=True)
    st.session_state["_nj_same_tab_js"] = True


def _sport_page_url_path(sport: SportPageConfig) -> str:
    """URL path for sport pages registered in app.py st.navigation (url_path=sport.key)."""
    return f"/{sport.key}"


def _query_param_first(key: str) -> str | None:
    value = st.query_params.get(key)
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        if not value:
            return None
        value = value[0]
    text = str(value).strip()
    return text or None


def _read_game_log_query() -> dict[str, str | None]:
    return {
        "view": _query_param_first("view"),
        "season": _query_param_first("season"),
        "slug": _query_param_first("slug"),
        "label": _query_param_first("label"),
        "category": _query_param_first("category"),
        "opp": _query_param_first("opp"),
        "pf": _query_param_first("pf"),
        "pa": _query_param_first("pa"),
        "opp_slug": _query_param_first("opp_slug"),
        "team_label": _query_param_first("team_label"),
    }


def _game_log_detail_url(
    sport: SportPageConfig,
    *,
    view: str,
    season: str,
    slug: str,
    label: str,
    category: str | None = None,
    opp: str | None = None,
    pf: int | str | None = None,
    pa: int | str | None = None,
    opp_slug: str | None = None,
    team_label: str | None = None,
) -> str:
    """Relative URL for LinkColumn; label is embedded for display_text capture."""

    def _enc(value: object) -> str:
        # Fully encode; LinkColumn display_text decodes the label capture group.
        return quote(str(value), safe="")

    parts = [
        f"view={_enc(view)}",
        f"season={_enc(season)}",
        f"slug={_enc(slug)}",
        f"label={_enc(label)}",
    ]
    if category:
        parts.append(f"category={_enc(category)}")
    if opp:
        parts.append(f"opp={_enc(opp)}")
    if pf is not None and str(pf) != "":
        parts.append(f"pf={_enc(pf)}")
    if pa is not None and str(pa) != "":
        parts.append(f"pa={_enc(pa)}")
    if opp_slug:
        parts.append(f"opp_slug={_enc(opp_slug)}")
    if team_label:
        parts.append(f"team_label={_enc(team_label)}")
    return f"{_sport_page_url_path(sport)}?{'&'.join(parts)}"


def _sport_home_url(sport: SportPageConfig) -> str:
    return _sport_page_url_path(sport)


def _link_column_config(col: str, help_text: str) -> st.column_config.LinkColumn:
    # LinkColumn sizes from the underlying URL unless width is set explicitly.
    if col == "Box":
        return st.column_config.LinkColumn(
            "Box score",
            help=help_text,
            display_text="Open",
            width=70,
            alignment="center",
        )
    width_by_col = {"Player": 150, "Team": 160, "Opponent": 160}
    width = width_by_col.get(col, "medium")
    return st.column_config.LinkColumn(
        COLUMN_HELP.get(col, (col, help_text))[0],
        help=help_text,
        display_text=LINK_COLUMN_DISPLAY_TEXT,
        width=width,
        alignment="left",
    )


def _leaderboard_column_config(
    columns: list[str],
    *,
    link_cols: frozenset[str] | set[str] | None = None,
) -> dict[str, st.column_config.Column]:
    linked = link_cols or frozenset()
    configs: dict[str, st.column_config.Column] = {}
    for col in columns:
        meta = COLUMN_HELP.get(col)
        if not meta:
            continue
        label, help_text = meta
        if col in linked and col in GAME_LOG_LINK_COLS:
            configs[col] = _link_column_config(col, help_text)
        elif col in (
            "Team",
            "Conference",
            "Player",
            "Opponent",
            "Class",
            "Positions",
            "Stat_Category",
            "Position_Group",
            "Specialty",
            "Location",
            "Result",
            "Date",
            "Week",
            "Tags",
            "W-L",
        ):
            configs[col] = st.column_config.TextColumn(label, help=help_text)
        elif col in ("Rank", "Number"):
            configs[col] = st.column_config.NumberColumn(label, help=help_text, format="%d")
        elif col in (
            "PF", "PA", "GP", "PTS", "REB", "AST", "COMP", "ATT", "YDS", "TD", "INT", "LNG", "REC",
            "T_SOLO", "T_AST", "T_TOT", "FF", "FR", "FGM", "FGA", "FG_LNG", "XPM", "XPA", "2PT", "PUNTS", "IN_20",
            "BLK", "STL", "3PT", "FTM", "FTA",
        ):
            configs[col] = st.column_config.NumberColumn(label, help=help_text, format="%d")
        elif col in ("S", "TFL"):
            configs[col] = st.column_config.NumberColumn(label, help=help_text, format="%.1f")
        elif col in (
            "Win_Pct",
            "SOS",
            "SOS_Season",
            "Opp_Win_Pct",
            "Opp_Opp_Win_Pct",
            "Net",
            "Conf_Strength",
        ):
            configs[col] = st.column_config.NumberColumn(label, help=help_text, format="%.4f")
        elif col == "Team_Pts_Pct":
            configs[col] = st.column_config.NumberColumn(label, help=help_text, format="%.1f%%")
        elif col in ("PPG", "RPG", "APG", "SPG", "BPG"):
            configs[col] = st.column_config.NumberColumn(label, help=help_text, format="%.1f")
        else:
            configs[col] = st.column_config.NumberColumn(label, help=help_text, format="%.3f")
    return configs


def _series_all_app_links(series: pd.Series) -> bool:
    values = series.dropna().astype(str)
    return (not values.empty) and bool(values.str.startswith("/").all())


def _with_team_game_log_links(
    df: pd.DataFrame,
    sport: SportPageConfig,
    season: str,
) -> tuple[pd.DataFrame, set[str]]:
    linked_cols: set[str] = set()
    if df is None or df.empty or "Team" not in df.columns or "School_Slug" not in df.columns:
        return df, linked_cols
    out = df.copy()
    slugs = out["School_Slug"].fillna("").astype(str).str.strip()
    names = out["Team"].fillna("").astype(str).str.strip()
    names = names.where(names.ne(""), slugs)
    base = (
        f"{_sport_page_url_path(sport)}?view=team"
        f"&season={quote(season, safe='')}"
        f"&slug="
    )
    urls = (
        base
        + slugs.map(lambda s: quote(s, safe=""))
        + "&label="
        + names.map(lambda s: quote(s, safe=""))
    )
    out["Team"] = urls.where(slugs.ne(""), names)
    if _series_all_app_links(out["Team"]):
        linked_cols.add("Team")
    return out, linked_cols


def _with_player_game_log_links(
    df: pd.DataFrame,
    sport: SportPageConfig,
    season: str,
    *,
    link_team: bool = True,
) -> tuple[pd.DataFrame, set[str]]:
    """Return frame with name URLs and the set of columns that are linkable."""
    linked_cols: set[str] = set()
    if df is None or df.empty:
        return df, linked_cols
    out = df.copy()

    if "Player" in out.columns:
        has_slug = out.get("Player_Slug")
        can_link_players = (
            has_slug is not None
            and has_slug.fillna("").astype(str).str.strip().ne("").all()
        )
        if can_link_players:
            slugs = out["Player_Slug"].fillna("").astype(str).str.strip()
            names = out["Player"].fillna("").astype(str).str.strip()
            names = names.where(names.ne(""), slugs)
            base = (
                f"{_sport_page_url_path(sport)}?view=player"
                f"&season={quote(season, safe='')}"
                f"&slug="
            )
            urls = (
                base
                + slugs.map(lambda s: quote(s, safe=""))
                + "&label="
                + names.map(lambda s: quote(s, safe=""))
            )
            if "Stat_Category" in out.columns:
                cats = out["Stat_Category"].fillna("").astype(str).str.strip()
                urls = urls.where(
                    cats.eq(""),
                    urls + "&category=" + cats.map(lambda s: quote(s, safe="")),
                )
            out["Player"] = urls
            linked_cols.add("Player")

    if link_team and "Team" in out.columns and "School_Slug" in out.columns:
        out, team_links = _with_team_game_log_links(out, sport, season)
        linked_cols |= team_links
    return out, linked_cols


def _is_nj_game(game: object) -> bool:
    if not isinstance(game, dict):
        return False
    if game.get("National") is True:
        return False
    # Explicit out-of-state schedule labels must never count as NJ, even if an
    # older cache wrongly attached an Opponent_Slug via fuzzy name match.
    opp = str(game.get("Opponent") or "")
    if re.search(
        r"\((AL|AK|AZ|AR|CA|CO|CT|DC|DE|FL|GA|HI|IA|ID|IL|IN|KS|KY|LA|MA|MD|ME|"
        r"MI|MN|MO|MS|MT|NC|ND|NE|NH|NM|NV|NY|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|"
        r"VA|VT|WA|WI|WV|WY)\)\s*$",
        opp,
        flags=re.I,
    ):
        return False
    return bool(str(game.get("Opponent_Slug") or "").strip())


def _nj_record_from_games(games: list) -> dict[str, int | float] | None:
    completed = [
        g
        for g in games
        if isinstance(g, dict) and _is_nj_game(g) and g.get("Won") is not None
    ]
    if not completed:
        return None
    wins = sum(1 for g in completed if g["Won"])
    gp = len(completed)
    losses = gp - wins
    pf = sum(int(g["PF"]) for g in completed)
    pa = sum(int(g["PA"]) for g in completed)
    return {
        "Wins": wins,
        "Losses": losses,
        "GP": gp,
        "PF": pf,
        "PA": pa,
        "Win_Pct": round(wins / gp, 4) if gp else 0.0,
        "Avg_Margin": round((pf - pa) / gp, 3) if gp else 0.0,
    }


def _nj_opponent_slugs(
    games: list,
    self_slug: str,
    *,
    played_only: bool = False,
) -> list[str]:
    slugs: list[str] = []
    seen: set[str] = set()
    for game in games:
        if not isinstance(game, dict) or not _is_nj_game(game):
            continue
        if played_only and game.get("Won") is None:
            continue
        opp = str(game.get("Opponent_Slug") or "").strip()
        if not opp or opp == self_slug or opp in seen:
            continue
        seen.add(opp)
        slugs.append(opp)
    return slugs


def _avg_win_pct(slugs: list[str], win_pct: dict[str, float]) -> float | None:
    vals = [win_pct[s] for s in slugs if s in win_pct]
    if not vals:
        return None
    return sum(vals) / len(vals)


def _sos_components_from_maps(
    opps: list[str],
    opponents_by_slug: dict[str, list[str]],
    win_pct: dict[str, float],
) -> tuple[float | None, float | None, float | None]:
    ow = _avg_win_pct(opps, win_pct)
    oow_parts: list[float] = []
    for opp in opps:
        sub = _avg_win_pct(opponents_by_slug.get(opp, []), win_pct)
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


def _recompute_sos_on_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    if "School_Slug" not in out.columns:
        return out

    win_pct: dict[str, float] = {}
    for _, row in out.iterrows():
        slug = str(row.get("School_Slug") or "").strip()
        if not slug:
            continue
        wp = row.get("Win_Pct")
        if wp is not None and not pd.isna(wp):
            win_pct[slug] = float(wp)

    opponents_played: dict[str, list[str]] = {}
    opponents_season: dict[str, list[str]] = {}
    for _, row in out.iterrows():
        slug = str(row.get("School_Slug") or "").strip()
        if not slug:
            continue
        games = row.get("Games")
        if isinstance(games, list):
            opponents_played[slug] = _nj_opponent_slugs(games, slug, played_only=True)
            opponents_season[slug] = _nj_opponent_slugs(games, slug, played_only=False)
        else:
            opponents_played[slug] = []
            opponents_season[slug] = []

    opp_win: list[float | None] = []
    opp_opp_win: list[float | None] = []
    sos_vals: list[float | None] = []
    opp_win_season: list[float | None] = []
    opp_opp_win_season: list[float | None] = []
    sos_season: list[float | None] = []
    for _, row in out.iterrows():
        slug = str(row.get("School_Slug") or "").strip()
        if not slug:
            opp_win.append(None)
            opp_opp_win.append(None)
            sos_vals.append(None)
            opp_win_season.append(None)
            opp_opp_win_season.append(None)
            sos_season.append(None)
            continue
        ow, oow, sos = _sos_components_from_maps(
            opponents_played.get(slug, []), opponents_played, win_pct
        )
        ow_s, oow_s, sos_s = _sos_components_from_maps(
            opponents_season.get(slug, []), opponents_season, win_pct
        )
        opp_win.append(ow)
        opp_opp_win.append(oow)
        sos_vals.append(sos)
        opp_win_season.append(ow_s)
        opp_opp_win_season.append(oow_s)
        sos_season.append(sos_s)

    out["Opp_Win_Pct"] = opp_win
    out["Opp_Opp_Win_Pct"] = opp_opp_win
    out["SOS"] = sos_vals
    out["Opp_Win_Pct_Season"] = opp_win_season
    out["Opp_Opp_Win_Pct_Season"] = opp_opp_win_season
    out["SOS_Season"] = sos_season
    return out


def _repair_winner_loser_scores_in_games(games: list) -> tuple[list, int]:
    """Flip PF/PA on losses still stored as NJ.com winner-loser (PF > PA on an L)."""
    if not isinstance(games, list) or not games:
        return games, 0
    fixed = 0
    out: list = []
    for game in games:
        if not isinstance(game, dict):
            out.append(game)
            continue
        g = dict(game)
        if g.get("Won") is False:
            try:
                pf_i, pa_i = int(g["PF"]), int(g["PA"])
            except (TypeError, ValueError, KeyError):
                out.append(g)
                continue
            if pf_i > pa_i:
                g["PF"], g["PA"] = pa_i, pf_i
                g["Margin"] = pa_i - pf_i
                fixed += 1
        out.append(g)
    return out, fixed


def _apply_nj_only_stats(df: pd.DataFrame) -> pd.DataFrame:
    """Replace season totals with stats from in-state games only (Opponent_Slug set)."""
    out = df.copy()
    if "Games" not in out.columns:
        return out

    repaired_games: list = []
    for _, row in out.iterrows():
        games = row.get("Games")
        fixed_games, _ = _repair_winner_loser_scores_in_games(
            games if isinstance(games, list) else []
        )
        repaired_games.append(fixed_games)
    out["Games"] = repaired_games

    for idx, row in out.iterrows():
        games = row.get("Games")
        if not isinstance(games, list) or not games:
            continue
        record = _nj_record_from_games(games)
        if record is None:
            continue
        for key, val in record.items():
            out.at[idx, key] = val

    # Always recompute both SOS variants when schedule rows exist.
    out = _recompute_sos_on_dataframe(out)
    return out


def _add_pace(df: pd.DataFrame) -> pd.DataFrame:
    """Pace = average of PF/GP and PA/GP; also expose PF_PG and PA_PG for charts."""
    out = df.copy()
    if not {"PF", "PA", "GP"}.issubset(out.columns):
        return out
    gp = pd.to_numeric(out["GP"], errors="coerce")
    pf = pd.to_numeric(out["PF"], errors="coerce")
    pa = pd.to_numeric(out["PA"], errors="coerce")
    valid_gp = gp.gt(0)
    out["PF_PG"] = (pf / gp).where(valid_gp).round(1)
    out["PA_PG"] = (pa / gp).where(valid_gp).round(1)
    out["Pace"] = ((pf + pa) / (2 * gp)).where(valid_gp).round(1)
    return out


def _add_net_rating(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    net = pd.Series(0.0, index=out.index)
    for col in NET_COMPONENTS:
        if col not in out.columns:
            continue
        normed = _minmax_normalize(pd.to_numeric(out[col], errors="coerce"))
        net = net + normed * NET_WEIGHTS[col]
    out["Net"] = net.round(4)
    return out


def _build_h2h_winners(df: pd.DataFrame) -> dict[tuple[str, str], str]:
    """Decisive head-to-head series winner keyed by sorted slug pair."""
    win_counts: dict[tuple[str, str], dict[str, int]] = {}
    if "School_Slug" not in df.columns or "Games" not in df.columns:
        return {}

    for _, row in df.iterrows():
        slug = str(row.get("School_Slug") or "").strip()
        games = row.get("Games")
        if not slug or not isinstance(games, list):
            continue
        for game in games:
            if not isinstance(game, dict):
                continue
            opp = str(game.get("Opponent_Slug") or "").strip()
            won = game.get("Won")
            if not opp or won is None:
                continue
            pair = tuple(sorted((slug, opp)))
            bucket = win_counts.setdefault(pair, {})
            winner = slug if won else opp
            bucket[winner] = bucket.get(winner, 0) + 1

    winners: dict[tuple[str, str], str] = {}
    for pair, counts in win_counts.items():
        a, b = pair
        ca, cb = counts.get(a, 0), counts.get(b, 0)
        if ca > cb:
            winners[pair] = a
        elif cb > ca:
            winners[pair] = b
    return winners


def _h2h_winner(slug_a: str, slug_b: str, h2h: dict[tuple[str, str], str]) -> str | None:
    if not slug_a or not slug_b:
        return None
    return h2h.get(tuple(sorted((slug_a, slug_b))))


def _apply_h2h_adjacent_swaps(df: pd.DataFrame, h2h: dict[tuple[str, str], str]) -> pd.DataFrame:
    if df.empty or not h2h:
        return df
    rows = df.to_dict("records")
    changed = True
    while changed:
        changed = False
        for i in range(len(rows) - 1):
            slug_a = str(rows[i].get("School_Slug") or "").strip()
            slug_b = str(rows[i + 1].get("School_Slug") or "").strip()
            if _h2h_winner(slug_a, slug_b, h2h) == slug_b:
                rows[i], rows[i + 1] = rows[i + 1], rows[i]
                changed = True
    return pd.DataFrame(rows)


def _rank_by_net(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    out = _add_net_rating(df)
    out = out.sort_values("Net", ascending=False, na_position="last").reset_index(drop=True)
    h2h = _build_h2h_winners(out)
    out = _apply_h2h_adjacent_swaps(out, h2h).reset_index(drop=True)
    if "Rank" in out.columns:
        out = out.drop(columns=["Rank"])
    out.insert(0, "Rank", range(1, len(out) + 1))
    return out


def _add_conference_strength(df: pd.DataFrame) -> pd.DataFrame:
    """Statewide mean Win_Pct by conference, mapped to each team row."""
    out = df.copy()
    if "Conference" not in out.columns or "Win_Pct" not in out.columns:
        return out
    out["Conf_Strength"] = (
        out.groupby("Conference", dropna=False)["Win_Pct"].transform("mean").round(4)
    )
    return out


def _conference_strength_chart_df(df: pd.DataFrame) -> pd.DataFrame | None:
    """One row per conference, highest Conf Strength first (top of horizontal chart)."""
    if "Conference" not in df.columns or "Conf_Strength" not in df.columns:
        return None
    chart = (
        df.dropna(subset=["Conference", "Conf_Strength"])
        .groupby("Conference", as_index=False)["Conf_Strength"]
        .first()
        .sort_values("Conf_Strength", ascending=False)
    )
    if chart.empty:
        return None
    order = chart["Conference"].tolist()
    chart["Conference"] = pd.Categorical(chart["Conference"], categories=order, ordered=True)
    return chart[["Conference", "Conf_Strength"]].reset_index(drop=True)


def _render_conference_strength_chart(chart: pd.DataFrame) -> None:
    chart_args = {
        "data": chart,
        "x": "Conference",
        "y": "Conf_Strength",
        "horizontal": True,
        "color": "#3b82f6",
    }
    try:
        st.bar_chart(**chart_args, sort="-Conf_Strength")
    except TypeError:
        st.bar_chart(**chart_args, sort=False)


SCATTER_PLOTS: tuple[dict[str, str | float], ...] = (
    {
        "label": "Pace vs Net",
        "desc": "Each point is a team in the current view.",
        "x_col": "Pace",
        "y_col": "Net",
        "x_label": "Pace",
        "y_label": "Net",
        "x_pad": 5,
        "y_pad": 0.1,
        "x_format": ".1f",
        "y_format": ".4f",
        "key": "pace_net",
    },
    {
        "label": "SOS vs Win%",
        "desc": "Schedule strength vs winning percentage for teams in the current view.",
        "x_col": "SOS",
        "y_col": "Win_Pct",
        "x_label": "SOS",
        "y_label": "Win%",
        "x_pad": 0.05,
        "y_pad": 0.05,
        "x_format": ".4f",
        "y_format": ".4f",
        "key": "sos_win",
    },
    {
        "label": "Net vs PF/G",
        "desc": "Points scored per game vs Net rating for teams in the current view.",
        "x_col": "PF_PG",
        "y_col": "Net",
        "x_label": "PF/G",
        "y_label": "Net",
        "x_pad": 5,
        "y_pad": 0.1,
        "x_format": ".1f",
        "y_format": ".4f",
        "key": "net_pf",
    },
    {
        "label": "Net vs PA/G",
        "desc": "Points allowed per game vs Net rating for teams in the current view.",
        "x_col": "PA_PG",
        "y_col": "Net",
        "x_label": "PA/G",
        "y_label": "Net",
        "x_pad": 5,
        "y_pad": 0.1,
        "x_format": ".1f",
        "y_format": ".4f",
        "key": "net_pa",
    },
)


def _scatter_df(df: pd.DataFrame, x_col: str, y_col: str) -> pd.DataFrame | None:
    """One point per team with valid x/y values for a scatter chart."""
    if df.empty or not {x_col, y_col}.issubset(df.columns):
        return None
    cols = [x_col, y_col]
    if "Team" in df.columns:
        cols.append("Team")
    if "Conference" in df.columns:
        cols.append("Conference")
    chart = df[cols].copy()
    chart[x_col] = pd.to_numeric(chart[x_col], errors="coerce")
    chart[y_col] = pd.to_numeric(chart[y_col], errors="coerce")
    chart = chart.dropna(subset=[x_col, y_col]).reset_index(drop=True)
    if chart.empty:
        return None
    return chart


def _render_team_scatter(
    chart: pd.DataFrame,
    *,
    x_col: str,
    y_col: str,
    x_label: str,
    y_label: str,
    x_pad: float,
    y_pad: float,
    x_format: str,
    y_format: str,
    widget_key: str,
) -> None:
    selected_team: str | None = None
    if "Team" in chart.columns:
        team_names = sorted(chart["Team"].dropna().astype(str).unique().tolist())
        selected_team = st.selectbox(
            "Find a team",
            options=[""] + team_names,
            format_func=lambda t: "Search teams…" if t == "" else t,
            key=f"scatter_team_{widget_key}",
        )
        if not selected_team:
            selected_team = None

    x_field = f"{x_col}:Q"
    y_field = f"{y_col}:Q"
    tooltip_fields = [
        alt.Tooltip("Team:N", title="Team") if "Team" in chart.columns else None,
        alt.Tooltip(x_field, title=x_label, format=x_format),
        alt.Tooltip(y_field, title=y_label, format=y_format),
    ]
    if "Conference" in chart.columns:
        tooltip_fields.append(alt.Tooltip("Conference:N", title="Conference"))
    tooltip = [t for t in tooltip_fields if t is not None]

    x_min = float(chart[x_col].min())
    x_max = float(chart[x_col].max())
    y_min = float(chart[y_col].min())
    y_max = float(chart[y_col].max())
    x_domain = [x_min - x_pad, x_max + x_pad]
    y_domain = [y_min - y_pad, y_max + y_pad]

    x_enc = alt.X(
        x_field,
        title=x_label,
        scale=alt.Scale(domain=x_domain, nice=False, zero=False, clamp=True),
    )
    y_enc = alt.Y(
        y_field,
        title=y_label,
        scale=alt.Scale(domain=y_domain, nice=False, zero=False, clamp=True),
    )

    base_encode: dict = {"x": x_enc, "y": y_enc, "tooltip": tooltip}
    if "Conference" in chart.columns:
        base_encode["color"] = alt.Color(
            "Conference:N",
            title="Conference",
            legend=alt.Legend(orient="right"),
        )

    if selected_team and "Team" in chart.columns:
        others = chart[chart["Team"] != selected_team]
        highlight = chart[chart["Team"] == selected_team]
        background = (
            alt.Chart(others)
            .mark_circle(size=55, opacity=0.35, clip=True)
            .encode(**base_encode)
        )
        ring = (
            alt.Chart(highlight)
            .mark_circle(size=280, opacity=1, color="#fafafa", clip=True)
            .encode(x=x_enc, y=y_enc, tooltip=tooltip)
        )
        point = (
            alt.Chart(highlight)
            .mark_circle(size=140, opacity=1, color="#2563eb", clip=True)
            .encode(x=x_enc, y=y_enc, tooltip=tooltip)
        )
        label = (
            alt.Chart(highlight)
            .mark_text(
                align="left",
                dx=10,
                dy=-10,
                fontSize=13,
                fontWeight="bold",
                color="#fafafa",
            )
            .encode(x=x_enc, y=y_enc, text="Team:N")
        )
        plot = (background + ring + point + label).properties(height=420)
    else:
        plot = (
            alt.Chart(chart)
            .mark_circle(size=60, opacity=0.85, clip=True)
            .encode(**base_encode)
            .properties(height=420)
        )

    # theme=None keeps Altair axis domains; Streamlit's theme can force axes to start at 0.
    st.altair_chart(plot, use_container_width=True, theme=None)


def _render_scatter_section(view: pd.DataFrame, sport_key: str) -> None:
    available: list[tuple[dict[str, str | float], pd.DataFrame]] = []
    for cfg in SCATTER_PLOTS:
        chart = _scatter_df(view, str(cfg["x_col"]), str(cfg["y_col"]))
        if chart is not None:
            available.append((cfg, chart))
    if not available:
        return

    st.divider()
    st.markdown(
        '<p class="nj-section-title">Team scatter</p>',
        unsafe_allow_html=True,
    )

    labels = [str(cfg["label"]) for cfg, _ in available]
    selected_label = st.selectbox(
        "Chart",
        options=labels,
        key=f"scatter_plot_{sport_key}",
    )
    cfg, chart = next(item for item in available if item[0]["label"] == selected_label)

    st.markdown(
        f'<p class="nj-section-desc">{cfg["desc"]}</p>',
        unsafe_allow_html=True,
    )
    _render_team_scatter(
        chart,
        x_col=str(cfg["x_col"]),
        y_col=str(cfg["y_col"]),
        x_label=str(cfg["x_label"]),
        y_label=str(cfg["y_label"]),
        x_pad=float(cfg["x_pad"]),
        y_pad=float(cfg["y_pad"]),
        x_format=str(cfg["x_format"]),
        y_format=str(cfg["y_format"]),
        widget_key=f"{sport_key}_{cfg['key']}",
    )


def _format_timestamp(ts: str | None) -> str:
    if not ts:
        return "Unknown"
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M:%S %Z")
    except ValueError:
        return ts


@st.cache_data(show_spinner=False)
def _cached_load_teams(
    path: str, mtime_ns: int, size: int, sos_version: int = SOS_CACHE_VERSION
) -> tuple[pd.DataFrame | None, str | None]:
    del mtime_ns, size, sos_version  # fingerprint inputs only
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None, None
    teams = payload.get("teams")
    if not teams:
        return None, payload.get("last_updated")
    df = pd.DataFrame(teams)
    df = _apply_nj_only_stats(df)
    df = _add_pace(df)
    df = _rank_by_net(df)
    df = _add_conference_strength(df)
    return df, payload.get("last_updated")


@st.cache_data(show_spinner=False)
def _cached_teams_with_weeks(
    team_path: str,
    team_mtime_ns: int,
    team_size: int,
    player_path: str,
    player_mtime_ns: int,
    player_size: int,
    use_player_dates: bool,
    sos_version: int = SOS_CACHE_VERSION,
) -> tuple[pd.DataFrame | None, str | None]:
    """Teams frame with Week_Key labels attached (cached)."""
    df, last_updated = _cached_load_teams(
        team_path, team_mtime_ns, team_size, sos_version
    )
    if df is None:
        return None, last_updated
    players: list[dict] = []
    if use_player_dates and player_path:
        players, _ = _cached_load_raw_players(
            player_path, player_mtime_ns, player_size
        )
    # Raw player dates are enough for team calendar weeks; skip full player annotate.
    df = _annotate_teams_dataframe_weeks(df, players if use_player_dates else None)
    return df, last_updated


def load_cached_data(cache_path: Path = DATA_CACHE_JSON) -> tuple[pd.DataFrame | None, str | None]:
    fp = _cache_file_fingerprint(cache_path)
    if fp is None:
        return None, None
    return _cached_load_teams(*fp, SOS_CACHE_VERSION)


def load_teams_with_weeks(
    sport: SportPageConfig,
    teams_cache: Path,
    players_cache: Path | None,
) -> tuple[pd.DataFrame | None, str | None]:
    """Load ranked teams and attach week labels for the UI week filter."""
    team_fp = _cache_file_fingerprint(teams_cache)
    if team_fp is None:
        return None, None
    player_fp = _cache_file_fingerprint(players_cache)
    use_player_dates = sport.key == "basketball" and player_fp is not None
    if player_fp is None:
        player_fp = ("", 0, 0)
    return _cached_teams_with_weeks(
        team_fp[0],
        team_fp[1],
        team_fp[2],
        player_fp[0],
        player_fp[1],
        player_fp[2],
        use_player_dates,
        SOS_CACHE_VERSION,
    )


def _team_points_by_slug(
    teams_df: pd.DataFrame | None,
    *,
    week_key: str | None = None,
) -> dict[str, float]:
    """Map School_Slug -> team points for Team Points % (all completed games).

    Sums PF from schedule rows including out-of-state / National games so the
    denominator matches all-games player PTS. Does not use the NJ-only ranking
    PF column (that stays for Net / team leaderboard only).
    """
    if teams_df is None or teams_df.empty or "School_Slug" not in teams_df.columns:
        return {}

    out: dict[str, float] = {}
    for _, row in teams_df.iterrows():
        slug = str(row.get("School_Slug") or "").strip()
        if not slug:
            continue
        games = row.get("Games")
        if not isinstance(games, list):
            continue
        filtered = _filter_games_by_week(games, week_key)
        total = 0.0
        has_pf = False
        for game in filtered:
            if not isinstance(game, dict):
                continue
            # Include every completed game with a score — do not filter NJ-only.
            pf_val = pd.to_numeric(game.get("PF"), errors="coerce")
            if pd.isna(pf_val):
                continue
            total += float(pf_val)
            has_pf = True
        if has_pf:
            out[slug] = total
    return out


def _players_frame_from_records(
    players: list[dict],
    teams_df: pd.DataFrame | None = None,
    *,
    week_key: str | None = None,
) -> pd.DataFrame | None:
    """Build a ranked player leaderboard from raw player records."""
    if not players:
        return None

    team_points_by_slug = _team_points_by_slug(teams_df, week_key=week_key)

    rows: list[dict] = []
    for p in players:
        if not isinstance(p, dict):
            continue
        if week_key:
            games = _filter_games_by_week(
                p.get("Games") if isinstance(p.get("Games"), list) else [],
                week_key,
            )
            totals = _aggregate_player_games(games)
            if totals is None:
                continue
            gp = float(totals["GP"])
            pts = float(totals["PTS"])
            reb = float(totals["REB"])
            ast = float(totals["AST"])
            stl = float(totals["STL"])
            blk = float(totals["BLK"])
        else:
            totals = p.get("Season_Totals") or {}
            if not isinstance(totals, dict):
                totals = {}
            gp = pd.to_numeric(totals.get("GP"), errors="coerce")
            pts = pd.to_numeric(totals.get("PTS"), errors="coerce")
            reb = pd.to_numeric(totals.get("REB"), errors="coerce")
            ast = pd.to_numeric(totals.get("AST"), errors="coerce")
            stl = pd.to_numeric(totals.get("STL"), errors="coerce")
            blk = pd.to_numeric(totals.get("BLK"), errors="coerce")
            gp = float(gp) if pd.notna(gp) else None
            pts = float(pts) if pd.notna(pts) else None
            reb = float(reb) if pd.notna(reb) else None
            ast = float(ast) if pd.notna(ast) else None
            stl = float(stl) if pd.notna(stl) else None
            blk = float(blk) if pd.notna(blk) else None

        school_slug = str(p.get("School_Slug") or "").strip()
        team_pf = team_points_by_slug.get(school_slug)
        team_pts_pct = (
            round(100.0 * float(pts) / float(team_pf), 1)
            if pts is not None and team_pf and float(team_pf) > 0
            else None
        )

        row = {
            "Player": p.get("Name"),
            "Player_Slug": p.get("Player_Slug"),
            "Team": p.get("Team"),
            "School_Slug": p.get("School_Slug"),
            "Class": p.get("Class"),
            "Positions": p.get("Positions"),
            "GP": int(gp) if gp is not None else None,
            "PTS": int(pts) if pts is not None else None,
            "REB": int(reb) if reb is not None else None,
            "AST": int(ast) if ast is not None else None,
            "STL": int(stl) if stl is not None else None,
            "BLK": int(blk) if blk is not None else None,
            "Team_Pts_Pct": team_pts_pct,
        }
        if gp is not None and gp > 0:
            row["PPG"] = round(float(pts) / float(gp), 1) if pts is not None else None
            row["RPG"] = round(float(reb) / float(gp), 1) if reb is not None else None
            row["APG"] = round(float(ast) / float(gp), 1) if ast is not None else None
            row["SPG"] = round(float(stl) / float(gp), 1) if stl is not None else None
            row["BPG"] = round(float(blk) / float(gp), 1) if blk is not None else None
        else:
            row["PPG"] = None
            row["RPG"] = None
            row["APG"] = None
            row["SPG"] = None
            row["BPG"] = None
        rows.append(row)

    if not rows:
        return None

    pdf = pd.DataFrame(rows)
    if (
        teams_df is not None
        and not teams_df.empty
        and "School_Slug" in teams_df.columns
        and "Conference" in teams_df.columns
    ):
        conf_map = (
            teams_df[["School_Slug", "Conference"]]
            .dropna(subset=["School_Slug"])
            .drop_duplicates(subset=["School_Slug"])
        )
        pdf = pdf.merge(conf_map, on="School_Slug", how="left")

    pdf = pdf.sort_values(
        by=["PTS", "REB", "AST", "STL", "BLK", "Player"],
        ascending=[False, False, False, False, False, True],
        na_position="last",
    ).reset_index(drop=True)
    pdf.insert(0, "Rank", range(1, len(pdf) + 1))
    return pdf


def load_cached_players(
    cache_path: Path | None,
    teams_df: pd.DataFrame | None = None,
    *,
    week_key: str | None = None,
) -> tuple[pd.DataFrame | None, str | None]:
    """Flatten player_data_cache.json into a season or weekly leaderboard frame."""
    if week_key:
        players, last_updated = load_annotated_players(cache_path)
    else:
        players, last_updated = load_raw_players(cache_path)
    if not players:
        return None, last_updated
    pdf = _players_frame_from_records(players, teams_df, week_key=week_key)
    return pdf, last_updated


def _filter_players(pdf: pd.DataFrame, conference: str | None) -> pd.DataFrame:
    if not conference or conference == ALL_CONFERENCES or "Conference" not in pdf.columns:
        return pdf
    view = pdf[pdf["Conference"] == conference].copy()
    if view.empty:
        return view
    view = view.sort_values(
        by=["PTS", "REB", "AST", "Player"],
        ascending=[False, False, False, True],
        na_position="last",
    ).reset_index(drop=True)
    view["Rank"] = range(1, len(view) + 1)
    return view


def _filter_players_by_search(pdf: pd.DataFrame, query: str | None) -> pd.DataFrame:
    """Case-insensitive substring match on player name and team."""
    q = (query or "").strip().lower()
    if not q or pdf.empty:
        return pdf
    mask = pd.Series(False, index=pdf.index)
    for col in ("Player", "Team"):
        if col not in pdf.columns:
            continue
        mask = mask | pdf[col].astype(str).str.lower().str.contains(
            q, regex=False, na=False
        )
    return pdf.loc[mask].copy()


def _football_position_groups(positions: str | None, fallback: str | None = None) -> set[str]:
    """Map roster position codes to all applicable UI position groups."""
    if not positions or not str(positions).strip():
        return {fallback or "Other"}
    codes = {c.strip().upper() for c in re.split(r"[,/]", str(positions)) if c.strip()}
    groups = {
        FOOTBALL_POSITION_CODE_TO_GROUP.get(code, "Other")
        for code in codes
    }
    if groups == {"Other"} and fallback:
        groups.add(fallback)
    return groups or {fallback or "Other"}


def _player_matches_football_position(
    positions: str | None,
    position_group: str,
    *,
    fallback_group: str | None = None,
) -> bool:
    if position_group == ALL_POSITIONS:
        return True
    return position_group in _football_position_groups(positions, fallback_group)


def _aggregate_football_player_games(
    games: list[dict],
    stat_cols: tuple[str, ...],
) -> dict[str, int | float | None] | None:
    if not games:
        return None
    totals: dict[str, float] = {col: 0.0 for col in stat_cols}
    has_value = {col: False for col in stat_cols}
    for game in games:
        if not isinstance(game, dict):
            continue
        for col in stat_cols:
            val = game.get(col)
            if isinstance(val, bool) or val is None:
                continue
            num = pd.to_numeric(val, errors="coerce")
            if pd.isna(num):
                continue
            totals[col] += float(num)
            has_value[col] = True
    if not any(has_value.values()):
        return None
    out: dict[str, int | float | None] = {}
    for col in stat_cols:
        if not has_value[col]:
            out[col] = None
        elif col in ("S", "TFL"):
            out[col] = totals[col]
        elif float(totals[col]).is_integer():
            out[col] = int(totals[col])
        else:
            out[col] = totals[col]
    return out


def _football_stat_cols_for_record(stat_category: str, player_category: str) -> tuple[str, ...]:
    if stat_category == "specialists":
        return FOOTBALL_STAT_COLUMNS.get(player_category, ())
    return FOOTBALL_STAT_COLUMNS.get(stat_category, ())


def _football_primary_sort_key(row: pd.Series) -> tuple[float, float, float, str]:
    category = str(row.get("Stat_Category") or "")
    if category == "passing":
        return (
            float(row.get("YDS") or 0),
            float(row.get("TD") or 0),
            float(row.get("COMP") or 0),
            str(row.get("Player") or ""),
        )
    if category == "rushing":
        return (
            float(row.get("YDS") or 0),
            float(row.get("TD") or 0),
            float(row.get("ATT") or 0),
            str(row.get("Player") or ""),
        )
    if category == "receiving":
        return (
            float(row.get("YDS") or 0),
            float(row.get("TD") or 0),
            float(row.get("REC") or 0),
            str(row.get("Player") or ""),
        )
    if category == "defense":
        return (
            float(row.get("T_TOT") or 0),
            float(row.get("INT") or 0),
            float(row.get("S") or 0),
            str(row.get("Player") or ""),
        )
    if category == "kicking":
        return (
            float(row.get("FGM") or 0),
            float(row.get("FGA") or 0),
            float(row.get("XPM") or 0),
            str(row.get("Player") or ""),
        )
    if category == "punting":
        return (
            float(row.get("PUNTS") or 0),
            float(row.get("YDS") or 0),
            float(row.get("LNG") or 0),
            str(row.get("Player") or ""),
        )
    if category == "kicking":
        return (
            float(row.get("FGM") or 0),
            float(row.get("FGA") or 0),
            float(row.get("XPM") or 0),
            str(row.get("Player") or ""),
        )
    return (0.0, 0.0, 0.0, str(row.get("Player") or ""))


def _football_players_frame_from_records(
    players: list[dict],
    teams_df: pd.DataFrame | None = None,
    *,
    stat_category: str,
    week_key: str | None = None,
) -> pd.DataFrame | None:
    if not players:
        return None

    if stat_category == "specialists":
        categories_to_include = FOOTBALL_SPECIALIST_STAT_CATEGORIES
        display_stat_cols = FOOTBALL_STAT_COLUMNS["specialists"]
    else:
        categories_to_include = {stat_category}
        display_stat_cols = FOOTBALL_STAT_COLUMNS.get(stat_category, ())

    rows: list[dict] = []
    for player in players:
        if not isinstance(player, dict):
            continue
        player_category = str(player.get("Stat_Category") or "")
        if player_category not in categories_to_include:
            continue

        record_stat_cols = _football_stat_cols_for_record(stat_category, player_category)
        if week_key:
            games = _filter_games_by_week(
                player.get("Games") if isinstance(player.get("Games"), list) else [],
                week_key,
            )
            stats = _aggregate_football_player_games(games, record_stat_cols)
            if stats is None:
                continue
        else:
            stats = player.get("Stats") if isinstance(player.get("Stats"), dict) else {}

        row: dict[str, object] = {
            "Player": player.get("Name"),
            "Player_Slug": player.get("Player_Slug"),
            "Number": _jersey_number_int(player.get("Number")),
            "Team": player.get("Team"),
            "School_Slug": player.get("School_Slug"),
            "Class": player.get("Class"),
            "Positions": player.get("Positions"),
            "Position_Group": player.get("Position_Group"),
            "Stat_Category": player_category,
        }
        if stat_category == "specialists":
            row["Specialty"] = FOOTBALL_SPECIALTY_LABELS.get(
                player_category, player_category.title()
            )
        for col in display_stat_cols:
            row[col] = stats.get(col) if isinstance(stats, dict) else None
        rows.append(row)

    if not rows:
        return None

    pdf = pd.DataFrame(rows)
    if (
        teams_df is not None
        and not teams_df.empty
        and "School_Slug" in teams_df.columns
        and "Conference" in teams_df.columns
    ):
        conf_map = (
            teams_df[["School_Slug", "Conference"]]
            .dropna(subset=["School_Slug"])
            .drop_duplicates(subset=["School_Slug"])
        )
        pdf = pdf.merge(conf_map, on="School_Slug", how="left")

    sort_keys = pdf.apply(_football_primary_sort_key, axis=1, result_type="expand")
    pdf = pdf.assign(_s0=sort_keys[0], _s1=sort_keys[1], _s2=sort_keys[2], _s3=sort_keys[3])
    pdf = pdf.sort_values(
        by=["_s0", "_s1", "_s2", "_s3"],
        ascending=[False, False, False, True],
    ).drop(columns=["_s0", "_s1", "_s2", "_s3"]).reset_index(drop=True)
    pdf.insert(0, "Rank", range(1, len(pdf) + 1))
    return pdf


def _filter_football_players(
    pdf: pd.DataFrame,
    conference: str | None,
    position_group: str,
) -> pd.DataFrame:
    view = pdf
    if conference and conference != ALL_CONFERENCES and "Conference" in view.columns:
        view = view[view["Conference"] == conference].copy()
    if view.empty:
        return view
    if position_group != ALL_POSITIONS:
        mask = view.apply(
            lambda row: _player_matches_football_position(
                row.get("Positions"),
                position_group,
                fallback_group=str(row.get("Position_Group") or "Other"),
            ),
            axis=1,
        )
        view = view[mask].copy()
    if view.empty:
        return view

    sort_keys = view.apply(_football_primary_sort_key, axis=1, result_type="expand")
    view = view.assign(_s0=sort_keys[0], _s1=sort_keys[1], _s2=sort_keys[2], _s3=sort_keys[3])
    view = view.sort_values(
        by=["_s0", "_s1", "_s2", "_s3"],
        ascending=[False, False, False, True],
    ).drop(columns=["_s0", "_s1", "_s2", "_s3"]).reset_index(drop=True)
    view["Rank"] = range(1, len(view) + 1)
    return view


def _football_display_columns(stat_category: str) -> list[str]:
    base = ["Rank", "Player", "Number", "Team", "Conference", "Class", "Positions"]
    if stat_category == "specialists":
        return base + ["Specialty"] + list(FOOTBALL_STAT_COLUMNS["specialists"])
    stat_cols = list(FOOTBALL_STAT_COLUMNS.get(stat_category, ()))
    return base + stat_cols


def _render_football_players_section(
    sport: SportPageConfig,
    teams_df: pd.DataFrame,
    *,
    season: str,
    player_cache: Path | None,
    annotated_players: list[dict] | None = None,
) -> None:
    players = annotated_players
    last_updated = None
    if players is None:
        players, last_updated = load_annotated_players(player_cache)
    if not players:
        st.info(
            f"No player data found for {season}. Run the football player scraper with "
            f"`py -3 football_player_scraper.py --season {season}` to populate the cache."
        )
        return

    season_suffix = _season_key(season)
    if "Conference" in teams_df.columns:
        conferences = sorted(
            c for c in teams_df["Conference"].dropna().astype(str).unique() if c.strip()
        )
    else:
        conferences = []

    week_labels, week_label_to_key = _week_options_from_players(players)

    search_query = st.text_input(
        "Search players",
        value="",
        placeholder="Search by player or team name…",
        key=f"player_search_{sport.key}_{season_suffix}",
    )

    filter_col, position_col, stat_col, week_col, metric_col = st.columns([2, 2, 2, 2, 1])
    with filter_col:
        selected_conf = st.selectbox(
            "Conference",
            options=[ALL_CONFERENCES] + conferences,
            index=0,
            key=f"player_conference_{sport.key}_{season_suffix}",
        )
    with position_col:
        selected_pos = st.selectbox(
            "Position",
            options=list(FOOTBALL_POSITION_OPTIONS),
            index=0,
            key=f"player_position_{sport.key}_{season_suffix}",
            help="Players with multiple listed positions appear in each matching group.",
        )
    with stat_col:
        stat_labels = [label for label, _ in FOOTBALL_STAT_CATEGORY_OPTIONS]
        stat_label_to_key = {label: key for label, key in FOOTBALL_STAT_CATEGORY_OPTIONS}
        selected_stat_label = st.selectbox(
            "Stat category",
            options=stat_labels,
            index=0,
            key=f"player_stat_category_{sport.key}_{season_suffix}",
        )
        selected_stat = stat_label_to_key[selected_stat_label]
    with week_col:
        week_key = _week_selectbox(
            labels=week_labels,
            label_to_key=week_label_to_key,
            widget_key=f"player_week_{sport.key}_{season_suffix}",
        )

    pdf = _football_players_frame_from_records(
        players,
        teams_df,
        stat_category=selected_stat,
        week_key=week_key,
    )
    if pdf is None or pdf.empty:
        st.info(
            f"No {selected_stat_label.lower()} stats found for the selected week."
            if week_key
            else f"No {selected_stat_label.lower()} stats found for this season."
        )
        return

    view = _filter_football_players(pdf, selected_conf, selected_pos)
    view = _filter_players_by_search(view, search_query)
    if not view.empty and "Rank" in view.columns:
        view = view.reset_index(drop=True)
        view["Rank"] = range(1, len(view) + 1)
    with metric_col:
        st.metric("Players", len(view))

    pos_desc = (
        f"{selected_stat_label} leaders"
        + (f" — {selected_pos}" if selected_pos != ALL_POSITIONS else "")
        + (
            ", weekly totals from game logs in the selected week."
            if week_key
            else ", season totals from NJ.com."
        )
        + " Players with multiple positions appear in each matching group."
    )
    st.markdown(
        f'<p class="nj-section-title">Player leaderboard</p>'
        f'<p class="nj-section-desc">{pos_desc}</p>',
        unsafe_allow_html=True,
    )

    display_cols = [c for c in _football_display_columns(selected_stat) if c in view.columns]
    if view.empty and (search_query or "").strip():
        st.warning(f"No players match “{(search_query or '').strip()}”.")
    elif view.empty and selected_conf != ALL_CONFERENCES:
        st.warning(f"No players found for conference: {selected_conf}")
    if view.empty:
        linked_view, link_cols = view, set()
    else:
        linked_view, link_cols = _with_player_game_log_links(
            view, sport, season, link_team=True
        )
    table = linked_view[display_cols] if not linked_view.empty else linked_view
    st.dataframe(
        table,
        use_container_width=True,
        hide_index=True,
        column_config=_leaderboard_column_config(
            display_cols,
            link_cols=link_cols,
        ),
    )
    _ = last_updated


def _render_performances_of_the_week(
    sport: SportPageConfig,
    teams_df: pd.DataFrame,
    *,
    season: str,
    player_cache: Path | None,
) -> None:
    """Basketball-only single-game milestone performances, newest week first."""
    if sport.key != "basketball":
        return

    by_week = load_week_performances(player_cache)
    st.markdown(
        '<p class="nj-section-title">Performances of the week</p>'
        '<p class="nj-section-desc">'
        "Single-game highlights that hit a milestone threshold "
        "(30+ PTS, 40+ PRA, 8+ BLK/STL, triple-double, 5x5, and more). "
        "Open Box for that game’s full box score."
        "</p>",
        unsafe_allow_html=True,
    )
    if not by_week:
        st.info("No single-game performances of the week yet for this season.")
        return

    week_keys = sorted(by_week.keys(), key=_week_key_sort_tuple, reverse=True)
    labels: list[str] = []
    label_to_key: dict[str, str] = {}
    used_labels: set[str] = set()
    for key in week_keys:
        rows = by_week.get(key) or []
        base_label = str((rows[0].get("Week") if rows else None) or key)
        label = base_label
        if label in used_labels:
            label = f"{base_label} ({key})"
        used_labels.add(label)
        labels.append(label)
        label_to_key[label] = key

    season_suffix = _season_key(season)
    selected_label = st.selectbox(
        "Week",
        options=labels,
        index=0,
        key=f"potw_week_{sport.key}_{season_suffix}",
        help="Show milestone performances from a single week. Defaults to the most recent week.",
    )
    if selected_label is None or selected_label not in label_to_key:
        selected_label = labels[0]
    week_key = label_to_key[selected_label]
    rows = list(by_week.get(week_key) or [])
    if not rows:
        st.info("No performances for the selected week.")
        return

    display_rows: list[dict] = []
    any_box_link = False
    for row in rows:
        out = dict(row)
        school_slug = str(out.get("School_Slug") or "").strip()
        opponent = str(out.get("Opponent") or "").strip()
        scores = _parse_result_scores(out.get("Result"))
        box_url = None
        if school_slug and opponent and scores is not None:
            pf, pa = scores
            box_url = _game_log_detail_url(
                sport,
                view="boxscore",
                season=season,
                slug=school_slug,
                label=opponent,
                opp=opponent,
                pf=pf,
                pa=pa,
                opp_slug=out.get("Opponent_Slug"),
                team_label=str(out.get("Team") or school_slug),
            )
            any_box_link = True
        out["Box"] = box_url
        display_rows.append(out)

    pdf = pd.DataFrame(display_rows)
    if (
        teams_df is not None
        and not teams_df.empty
        and "School_Slug" in teams_df.columns
        and "Conference" in teams_df.columns
        and "School_Slug" in pdf.columns
    ):
        conf_map = (
            teams_df[["School_Slug", "Conference"]]
            .dropna(subset=["School_Slug"])
            .drop_duplicates(subset=["School_Slug"])
        )
        pdf = pdf.merge(conf_map, on="School_Slug", how="left")
    if not any_box_link and "Box" in pdf.columns:
        pdf = pdf.drop(columns=["Box"])

    linked_view, link_cols = _with_player_game_log_links(
        pdf, sport, season, link_team=True
    )
    if "Box" in linked_view.columns:
        link_cols.add("Box")

    display_cols = [
        c
        for c in [
            "Date",
            "Player",
            "Class",
            "Team",
            "Conference",
            "Opponent",
            "Result",
            "PTS",
            "REB",
            "AST",
            "STL",
            "BLK",
            "3PT",
            "Tags",
            "Box",
        ]
        if c in linked_view.columns
    ]
    st.dataframe(
        linked_view[display_cols],
        use_container_width=True,
        hide_index=True,
        column_config=_leaderboard_column_config(
            display_cols,
            link_cols=link_cols,
        ),
    )


def _render_players_section(
    sport: SportPageConfig,
    teams_df: pd.DataFrame,
    *,
    season: str,
    player_cache: Path | None,
    annotated_players: list[dict] | None = None,
) -> None:
    if sport.key == "football":
        _render_football_players_section(
            sport,
            teams_df,
            season=season,
            player_cache=player_cache,
            annotated_players=annotated_players,
        )
        return

    if player_cache is None and sport.player_cache_path is None:
        st.info(f"Player stats are not available for {sport.label} yet.")
        return

    players = annotated_players
    last_updated = None
    if players is None:
        players, last_updated = load_annotated_players(player_cache)
    if not players:
        st.info(
            f"No player data found for {season}. Run the player scraper with "
            f"`py -3 player_scraper.py --season {season}` to populate the cache."
        )
        return

    season_suffix = _season_key(season)
    _render_performances_of_the_week(
        sport,
        teams_df,
        season=season,
        player_cache=player_cache or sport.player_cache_path,
    )
    week_labels, week_label_to_key = _week_options_from_players(players)

    if "Conference" in teams_df.columns:
        # Conference list comes from teams; player frame may add it after build.
        conferences = sorted(
            c for c in teams_df["Conference"].dropna().astype(str).unique() if c.strip()
        )
    else:
        conferences = []

    search_query = st.text_input(
        "Search players",
        value="",
        placeholder="Search by player or team name…",
        key=f"player_search_{sport.key}_{season_suffix}",
    )

    filter_col, week_col, mode_col, metric_col = st.columns([2, 2, 2, 1])
    with filter_col:
        selected = st.selectbox(
            "Conference",
            options=[ALL_CONFERENCES] + conferences,
            index=0,
            key=f"player_conference_{sport.key}_{season_suffix}",
        )
    with week_col:
        week_key = _week_selectbox(
            labels=week_labels,
            label_to_key=week_label_to_key,
            widget_key=f"player_week_{sport.key}_{season_suffix}",
        )
    with mode_col:
        stat_mode = st.segmented_control(
            "Stat view",
            options=["Totals", "Per game"],
            default="Totals",
            key=f"player_stat_mode_{sport.key}_{season_suffix}",
        )
    if stat_mode is None:
        stat_mode = "Totals"
    per_game = stat_mode == "Per game"

    pdf = _players_frame_from_records(players, teams_df, week_key=week_key)
    if pdf is None or pdf.empty:
        st.info(
            "No player stats found for the selected week."
            if week_key
            else (
                f"No player data found for {season}. Run the player scraper with "
                f"`py -3 player_scraper.py --season {season}` to populate the cache."
            )
        )
        return

    view = _filter_players(pdf, selected)
    view = _filter_players_by_search(view, search_query)
    with metric_col:
        st.metric("Players", len(view))

    if not view.empty:
        if per_game:
            view = view.sort_values(
                by=["PPG", "RPG", "APG", "SPG", "BPG", "Player"],
                ascending=[False, False, False, False, False, True],
                na_position="last",
            ).reset_index(drop=True)
        else:
            view = view.sort_values(
                by=["PTS", "REB", "AST", "STL", "BLK", "Player"],
                ascending=[False, False, False, False, False, True],
                na_position="last",
            ).reset_index(drop=True)
        view["Rank"] = range(1, len(view) + 1)

    if per_game:
        week_desc = (
            "Weekly per-game averages from game logs in the selected week, sorted by PPG."
            if week_key
            else "Season per-game averages sorted by PPG."
        )
        stat_cols = ["GP", "PPG", "RPG", "APG", "SPG", "BPG", "Team_Pts_Pct"]
    else:
        week_desc = (
            "Weekly totals from game logs in the selected week, sorted by points (PTS)."
            if week_key
            else "Season totals sorted by points (PTS)."
        )
        stat_cols = ["GP", "PTS", "REB", "AST", "STL", "BLK", "Team_Pts_Pct"]
    st.markdown(
        f'<p class="nj-section-title">Player leaderboard</p>'
        f'<p class="nj-section-desc">{week_desc}</p>',
        unsafe_allow_html=True,
    )

    display_cols = [
        c
        for c in [
            "Rank",
            "Player",
            "Team",
            "Conference",
            "Class",
            "Positions",
            *stat_cols,
        ]
        if c in view.columns
    ]
    if view.empty and (search_query or "").strip():
        st.warning(f"No players match “{(search_query or '').strip()}”.")
    elif view.empty and selected != ALL_CONFERENCES:
        st.warning(f"No players found for conference: {selected}")
    if view.empty:
        linked_view, link_cols = view, set()
    else:
        linked_view, link_cols = _with_player_game_log_links(
            view, sport, season, link_team=True
        )
    table = linked_view[display_cols] if not linked_view.empty else linked_view
    st.dataframe(
        table,
        use_container_width=True,
        hide_index=True,
        column_config=_leaderboard_column_config(
            display_cols,
            link_cols=link_cols,
        ),
    )
    _ = last_updated


def _filter_and_rank(df: pd.DataFrame, conference: str | None) -> pd.DataFrame:
    if not conference or conference == ALL_CONFERENCES:
        return df
    view = df[df["Conference"] == conference].copy()
    if view.empty:
        return view
    return _rank_by_net(view)


def _filter_teams_by_search(df: pd.DataFrame, query: str | None) -> pd.DataFrame:
    """Case-insensitive substring match on team name and conference."""
    q = (query or "").strip().lower()
    if not q or df.empty:
        return df
    mask = pd.Series(False, index=df.index)
    for col in ("Team", "Conference"):
        if col not in df.columns:
            continue
        mask = mask | df[col].astype(str).str.lower().str.contains(
            q, regex=False, na=False
        )
    return df.loc[mask].copy()


GOTW_COUNT = 15


def _gotw_cache_path(sport: SportPageConfig, season: str) -> Path:
    if sport.key == "football":
        return SCRIPT_DIR / f"football_games_of_the_week_{season}.json"
    return SCRIPT_DIR / f"games_of_the_week_{season}.json"


def _load_gotw_store(path: Path) -> dict:
    ensure_local_cache(path)
    if not path.is_file():
        return {"season": None, "sport": None, "weeks": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"season": None, "sport": None, "weeks": {}}
    if not isinstance(raw, dict):
        return {"season": None, "sport": None, "weeks": {}}
    weeks = raw.get("weeks")
    if not isinstance(weeks, dict):
        weeks = {}
    return {
        "season": raw.get("season"),
        "sport": raw.get("sport"),
        "weeks": weeks,
    }


def _save_gotw_store(path: Path, *, season: str, sport_key: str, store: dict) -> None:
    payload = {
        "season": season,
        "sport": sport_key,
        "weeks": store.get("weeks") if isinstance(store.get("weeks"), dict) else {},
        "last_updated": datetime.now().astimezone().isoformat(),
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    upload_local_cache(path)


def _team_lookup_from_df(df: pd.DataFrame) -> dict[str, dict]:
    """School_Slug -> {Team, Rank, Net} from a statewide ranked frame."""
    out: dict[str, dict] = {}
    if df is None or df.empty or "School_Slug" not in df.columns:
        return out
    for _, row in df.iterrows():
        slug = str(row.get("School_Slug") or "").strip()
        if not slug:
            continue
        rank = pd.to_numeric(row.get("Rank"), errors="coerce")
        net = pd.to_numeric(row.get("Net"), errors="coerce")
        out[slug] = {
            "Team": str(row.get("Team") or slug),
            "Rank": int(rank) if pd.notna(rank) else None,
            "Net": float(net) if pd.notna(net) else None,
        }
    return out


def _collect_week_nj_matchups(
    df: pd.DataFrame,
    *,
    week_key: str,
    season: str,
) -> list[dict]:
    """Unique in-state matchups scheduled in ``week_key`` (played or upcoming)."""
    if df is None or df.empty or "Games" not in df.columns:
        return []

    matchups: dict[tuple[str, str], dict] = {}
    for _, row in df.iterrows():
        school_slug = str(row.get("School_Slug") or "").strip()
        team_name = str(row.get("Team") or school_slug)
        games = row.get("Games")
        if not school_slug or not isinstance(games, list):
            continue
        for game in games:
            if not isinstance(game, dict) or not _is_nj_game(game):
                continue
            opp_slug = str(game.get("Opponent_Slug") or "").strip()
            if not opp_slug or opp_slug == school_slug:
                continue
            dt = _parse_game_date(game.get("Date"), season=season)
            if dt is None:
                continue
            game_week, _ = _calendar_week_meta(dt)
            if game_week != week_key:
                continue
            pair = tuple(sorted((school_slug, opp_slug)))
            a_slug, b_slug = pair
            entry = matchups.get(pair)
            if entry is None:
                entry = {
                    "team_a_slug": a_slug,
                    "team_b_slug": b_slug,
                    "date": str(game.get("Date") or ""),
                    "date_iso": dt.strftime("%Y-%m-%d"),
                }
                matchups[pair] = entry
            # Prefer a completed row / clearer home flag when available.
            if game.get("Won") is not None:
                entry["date"] = str(game.get("Date") or entry.get("date") or "")
                entry["date_iso"] = dt.strftime("%Y-%m-%d")
            if game.get("Home") is True:
                entry["home_slug"] = school_slug
                entry["away_slug"] = opp_slug
            elif game.get("Home") is False and not entry.get("home_slug"):
                entry["home_slug"] = opp_slug
                entry["away_slug"] = school_slug
            # Keep display names loosely available for lock-time labels.
            if school_slug == a_slug:
                entry["team_a_name"] = team_name
            elif school_slug == b_slug:
                entry["team_b_name"] = team_name

    return list(matchups.values())


def _select_games_of_the_week(
    df: pd.DataFrame,
    *,
    week_key: str,
    week_label: str,
    season: str,
    limit: int = GOTW_COUNT,
) -> dict | None:
    """
    Lock top ``limit`` matchups: smallest statewide Net rank gap, then order by
    combined Net rating (high → low). Snapshot ranks/Nets so the card stays fixed.
    """
    ranked = df
    if ranked is None or ranked.empty:
        return None
    if "Rank" not in ranked.columns or "Net" not in ranked.columns:
        ranked = _rank_by_net(ranked)

    lookup = _team_lookup_from_df(ranked)
    candidates: list[dict] = []
    for raw in _collect_week_nj_matchups(ranked, week_key=week_key, season=season):
        a_slug = str(raw["team_a_slug"])
        b_slug = str(raw["team_b_slug"])
        a = lookup.get(a_slug)
        b = lookup.get(b_slug)
        if not a or not b:
            continue
        if a.get("Rank") is None or b.get("Rank") is None:
            continue
        if a.get("Net") is None or b.get("Net") is None:
            continue
        rank_diff = abs(int(a["Rank"]) - int(b["Rank"]))
        combined_net = float(a["Net"]) + float(b["Net"])
        candidates.append(
            {
                "team_a_slug": a_slug,
                "team_b_slug": b_slug,
                "team_a": a["Team"],
                "team_b": b["Team"],
                "rank_a": int(a["Rank"]),
                "rank_b": int(b["Rank"]),
                "net_a": round(float(a["Net"]), 4),
                "net_b": round(float(b["Net"]), 4),
                "rank_diff": rank_diff,
                "combined_net": round(combined_net, 4),
                "date": raw.get("date") or "",
                "date_iso": raw.get("date_iso") or "",
                "home_slug": raw.get("home_slug"),
                "away_slug": raw.get("away_slug"),
            }
        )

    if not candidates:
        return None

    candidates.sort(
        key=lambda m: (int(m["rank_diff"]), -float(m["combined_net"]), m["team_a"], m["team_b"])
    )
    chosen = candidates[: max(1, int(limit))]
    # Display order is frozen: strongest combined Net first among the locked set.
    chosen.sort(
        key=lambda m: (-float(m["combined_net"]), int(m["rank_diff"]), m["team_a"], m["team_b"])
    )
    for i, row in enumerate(chosen, start=1):
        row["slot"] = i

    return {
        "week_key": week_key,
        "week_label": week_label,
        "locked_at": datetime.now().astimezone().isoformat(),
        "matchups": chosen,
    }


def _lookup_matchup_game(
    df: pd.DataFrame,
    *,
    team_a_slug: str,
    team_b_slug: str,
    date_iso: str | None = None,
    season: str | None = None,
) -> dict | None:
    """Find the schedule row for a locked matchup (prefer completed with scores)."""
    if df is None or df.empty or "Games" not in df.columns:
        return None
    target = {team_a_slug, team_b_slug}
    best: dict | None = None
    for _, row in df.iterrows():
        school_slug = str(row.get("School_Slug") or "").strip()
        if school_slug not in target:
            continue
        games = row.get("Games")
        if not isinstance(games, list):
            continue
        for game in games:
            if not isinstance(game, dict):
                continue
            opp_slug = str(game.get("Opponent_Slug") or "").strip()
            if opp_slug not in target or opp_slug == school_slug:
                continue
            if date_iso:
                dt = _parse_game_date(game.get("Date"), season=season)
                if dt is not None and dt.strftime("%Y-%m-%d") != date_iso:
                    continue
            candidate = dict(game)
            candidate["_school_slug"] = school_slug
            if candidate.get("Won") is not None and candidate.get("PF") is not None:
                return candidate
            if best is None:
                best = candidate
    return best


def _gotw_result_label(
    game: dict | None,
    *,
    team_a: str,
    team_b: str,
    team_a_slug: str,
    team_b_slug: str,
) -> str:
    if game is None:
        return "Upcoming"
    if game.get("Won") is None or game.get("PF") is None or game.get("PA") is None:
        date = str(game.get("Date") or "").strip()
        return f"Upcoming · {date}" if date else "Upcoming"
    school_slug = str(game.get("_school_slug") or "")
    pf = int(game["PF"])
    pa = int(game["PA"])
    if school_slug == team_a_slug:
        return f"Final · {team_a} {pf}, {team_b} {pa}"
    if school_slug == team_b_slug:
        return f"Final · {team_b} {pf}, {team_a} {pa}"
    return f"Final · {pf}-{pa}"


def _ensure_games_of_the_week(
    sport: SportPageConfig,
    df: pd.DataFrame,
    *,
    season: str,
    week_key: str | None = None,
    as_of: datetime | None = None,
) -> dict | None:
    """Return the locked GOTW payload for the week, creating it once if needed."""
    now = as_of or datetime.now()
    if week_key:
        key = week_key
        # Label from first matchup date if needed.
        label = _calendar_week_meta(now)[1]
        try:
            year_s, week_s = key.split("-W", 1)
            monday = datetime.fromisocalendar(int(year_s), int(week_s), 1)
            label = _calendar_week_meta(monday)[1]
        except ValueError:
            pass
    else:
        key, label = _calendar_week_meta(now)

    path = _gotw_cache_path(sport, season)
    store = _load_gotw_store(path)
    weeks = store.setdefault("weeks", {})
    existing = weeks.get(key)
    if isinstance(existing, dict) and isinstance(existing.get("matchups"), list):
        existing.setdefault("week_key", key)
        existing.setdefault("week_label", label)
        return existing

    locked = _select_games_of_the_week(
        df,
        week_key=key,
        week_label=label,
        season=season,
    )
    if locked is None:
        return None
    weeks[key] = locked
    _save_gotw_store(path, season=season, sport_key=sport.key, store=store)
    return locked


def _render_games_of_the_week(
    sport: SportPageConfig,
    df: pd.DataFrame,
    *,
    season: str,
) -> None:
    """Bottom-of-Teams-tab Games of the Week (locked top-15 closest Net ranks)."""
    st.divider()
    st.markdown(
        '<p class="nj-section-title">Games of the week</p>'
        '<p class="nj-section-desc">'
        "Top in-state matchups this calendar week: closest statewide Net ranks "
        f"(up to {GOTW_COUNT}), locked at first selection so the list does not reshuffle. "
        "Ordered by combined Net at lock time; results fill in when the game is final."
        "</p>",
        unsafe_allow_html=True,
    )

    # Always use full-season Net ranks for selection / labels — not the week filter.
    ranked = df
    if ranked is not None and not ranked.empty and "Rank" not in ranked.columns:
        ranked = _rank_by_net(ranked)

    locked = _ensure_games_of_the_week(sport, ranked, season=season)
    if locked is None or not locked.get("matchups"):
        st.info(
            "No in-state matchups with Net ranks found for the current calendar week yet."
        )
        return

    week_label = str(locked.get("week_label") or locked.get("week_key") or "")
    locked_at = str(locked.get("locked_at") or "")
    caption = week_label
    if locked_at:
        caption = f"{week_label} · locked {locked_at[:10]}"
    st.caption(caption)

    rows: list[dict] = []
    for matchup in locked.get("matchups") or []:
        if not isinstance(matchup, dict):
            continue
        a_slug = str(matchup.get("team_a_slug") or "")
        b_slug = str(matchup.get("team_b_slug") or "")
        a_name = str(matchup.get("team_a") or a_slug)
        b_name = str(matchup.get("team_b") or b_slug)
        game = _lookup_matchup_game(
            ranked,
            team_a_slug=a_slug,
            team_b_slug=b_slug,
            date_iso=str(matchup.get("date_iso") or "") or None,
            season=season,
        )
        result = _gotw_result_label(
            game,
            team_a=a_name,
            team_b=b_name,
            team_a_slug=a_slug,
            team_b_slug=b_slug,
        )
        home_slug = matchup.get("home_slug")
        if home_slug == a_slug:
            matchup_label = f"{b_name} @ {a_name}"
        elif home_slug == b_slug:
            matchup_label = f"{a_name} @ {b_name}"
        else:
            matchup_label = f"{a_name} vs {b_name}"

        rows.append(
            {
                "#": matchup.get("slot"),
                "Matchup": matchup_label,
                "Ranks": f"#{matchup.get('rank_a')} vs #{matchup.get('rank_b')}",
                "Rank diff": matchup.get("rank_diff"),
                "Combined Net": matchup.get("combined_net"),
                "Date": matchup.get("date") or "",
                "Result": result,
                "Team_A_Slug": a_slug,
                "Team_B_Slug": b_slug,
                "Team_A": a_name,
                "Team_B": b_name,
            }
        )

    if not rows:
        st.info("Games of the week list is empty for this lock.")
        return

    pdf = pd.DataFrame(rows)
    # Link both team names via Matchup is hard in one column; keep plain text + ranks.
    display_cols = ["#", "Matchup", "Ranks", "Rank diff", "Combined Net", "Date", "Result"]
    st.dataframe(
        pdf[display_cols],
        use_container_width=True,
        hide_index=True,
        column_config={
            "#": st.column_config.NumberColumn("#", help="Locked display order.", width="small"),
            "Matchup": st.column_config.TextColumn(
                "Matchup",
                help="Locked at week selection; does not reshuffle mid-week.",
            ),
            "Ranks": st.column_config.TextColumn(
                "Ranks",
                help="Statewide Net ranks at lock time.",
            ),
            "Rank diff": st.column_config.NumberColumn(
                "Rank diff",
                help="Absolute difference in Net ranks (selection criterion).",
                width="small",
            ),
            "Combined Net": st.column_config.NumberColumn(
                "Combined Net",
                help="Sum of both teams' Net ratings at lock time (display sort).",
                format="%.3f",
            ),
            "Date": st.column_config.TextColumn("Date"),
            "Result": st.column_config.TextColumn(
                "Result",
                help="Updates in place when the game is final; slot stays fixed.",
            ),
        },
    )


def _game_result_label(game: dict) -> str | None:
    result = game.get("Result")
    if result:
        return str(result)
    won = game.get("Won")
    pf = game.get("PF")
    pa = game.get("PA")
    if won is None and pf is None and pa is None:
        return None
    if won is True:
        prefix = "W"
    elif won is False:
        prefix = "L"
    else:
        prefix = ""
    if pf is not None and pa is not None:
        score = f"{pf}-{pa}"
        return f"{prefix} {score}".strip()
    return prefix or None


def _location_label(home: object) -> str | None:
    if home is True:
        return "Home"
    if home is False:
        return "Away"
    return None


def _home_by_opponent_from_players(
    players: list[dict],
    school_slug: str,
) -> dict[str, bool]:
    """Map normalized opponent name -> Home flag from player game logs."""
    out: dict[str, bool] = {}
    for player in players:
        if not isinstance(player, dict):
            continue
        if str(player.get("School_Slug") or "").strip() != school_slug:
            continue
        for game in player.get("Games") or []:
            if not isinstance(game, dict):
                continue
            home = game.get("Home")
            if home is not True and home is not False:
                continue
            opp = _norm_opponent_name(game.get("Opponent"))
            if opp and opp not in out:
                out[opp] = bool(home)
    return out


def _enrich_team_games_home(
    games: list,
    *,
    home_by_opponent: dict[str, bool] | None = None,
) -> list[dict]:
    """Fill missing Home flags from player logs (or leave unchanged)."""
    enriched: list[dict] = []
    lookup = home_by_opponent or {}
    for raw in games:
        if not isinstance(raw, dict):
            continue
        game = dict(raw)
        if game.get("Home") is not True and game.get("Home") is not False:
            opp = _norm_opponent_name(game.get("Opponent"))
            if opp in lookup:
                game["Home"] = lookup[opp]
        enriched.append(game)
    return enriched


def _jersey_number_int(value: object) -> int | None:
    """Coerce roster jersey numbers to plain integers when possible."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null", "-"}:
        return None
    # Allow values like "00", "0", "12"
    if re.fullmatch(r"\d+", text):
        return int(text)
    num = pd.to_numeric(text, errors="coerce")
    if pd.isna(num):
        return None
    return int(num)


def _parse_result_scores(result: object) -> tuple[int, int] | None:
    text = str(result or "").strip()
    match = re.match(r"^[WL]\s+(\d+)\s*-\s*(\d+)", text, flags=re.IGNORECASE)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _player_game_matches_boxscore(
    game: dict,
    *,
    opponent: str,
    pf: int | None,
    pa: int | None,
) -> bool:
    if _norm_opponent_name(game.get("Opponent")) != _norm_opponent_name(opponent):
        return False
    if pf is None or pa is None:
        return True
    scores = _parse_result_scores(game.get("Result"))
    if scores is None:
        return False
    return scores[0] == int(pf) and scores[1] == int(pa)


def _boxscore_side_frame(
    players: list[dict],
    *,
    school_slug: str,
    opponent: str,
    pf: int | None,
    pa: int | None,
) -> pd.DataFrame:
    """Collect one team's player lines for a matched game."""
    rows: list[dict] = []
    for player in players:
        if not isinstance(player, dict):
            continue
        if str(player.get("School_Slug") or "").strip() != school_slug:
            continue
        for game in player.get("Games") or []:
            if not isinstance(game, dict):
                continue
            if not _player_game_matches_boxscore(
                game, opponent=opponent, pf=pf, pa=pa
            ):
                continue
            row = {
                "Player": player.get("Name"),
                "Number": _jersey_number_int(player.get("Number")),
                "Class": player.get("Class"),
                "Positions": player.get("Positions"),
                "Date": game.get("Date"),
                "Result": game.get("Result"),
            }
            for col in (
                "PTS",
                "REB",
                "AST",
                "BLK",
                "STL",
                "2PT",
                "3PT",
                "FTM",
                "FTA",
                "COMP",
                "ATT",
                "YDS",
                "TD",
                "INT",
                "LNG",
                "REC",
                "S",
                "TFL",
                "T_SOLO",
                "T_AST",
                "T_TOT",
                "FF",
                "FR",
                "FGM",
                "FGA",
                "FG_LNG",
                "XPM",
                "XPA",
                "PUNTS",
                "IN_20",
                "GP",
            ):
                if col in game:
                    row[col] = game.get(col)
            rows.append(row)
            break
    if not rows:
        return pd.DataFrame()
    pdf = pd.DataFrame(rows)
    sort_cols = [c for c in ("PTS", "YDS", "T_TOT", "Player") if c in pdf.columns]
    ascending = [False if c != "Player" else True for c in sort_cols]
    if sort_cols:
        pdf = pdf.sort_values(
            by=sort_cols, ascending=ascending, na_position="last"
        ).reset_index(drop=True)
    return pdf


def _team_games_frame(
    games: list,
    *,
    sport: SportPageConfig | None = None,
    season: str | None = None,
    school_slug: str | None = None,
    team_label: str | None = None,
) -> tuple[pd.DataFrame, set[str]]:
    """Build team schedule frame; completed games get a Box score link."""
    linked_cols: set[str] = set()
    rows: list[dict] = []
    any_box_link = False
    for game in games:
        if not isinstance(game, dict):
            continue
        opponent = str(game.get("Opponent") or "").strip()
        pf = game.get("PF")
        pa = game.get("PA")
        opp_slug = str(game.get("Opponent_Slug") or "").strip() or None
        box_url = None
        if (
            sport is not None
            and season
            and school_slug
            and opponent
            and pf is not None
            and pa is not None
        ):
            box_url = _game_log_detail_url(
                sport,
                view="boxscore",
                season=season,
                slug=school_slug,
                label=opponent,
                opp=opponent,
                pf=pf,
                pa=pa,
                opp_slug=opp_slug,
                team_label=team_label or school_slug,
            )
            any_box_link = True
        row = {
            "Date": game.get("Date"),
            "Opponent": opponent,
            "Location": _location_label(game.get("Home")),
            "Result": _game_result_label(game),
            "PF": pf,
            "PA": pa,
            "Margin": game.get("Margin"),
            "Week": game.get("Week"),
            "Box": box_url,
        }
        rows.append(row)
    if not rows:
        return pd.DataFrame(), linked_cols
    pdf = pd.DataFrame(rows)
    if "Location" in pdf.columns and pdf["Location"].isna().all():
        pdf = pdf.drop(columns=["Location"])
    if not any_box_link:
        pdf = pdf.drop(columns=["Box"])
    else:
        linked_cols.add("Box")
    return pdf, linked_cols


def _player_games_frame(games: list, *, category: str | None = None) -> pd.DataFrame:
    rows: list[dict] = []
    for game in games:
        if not isinstance(game, dict):
            continue
        row = dict(game)
        if category:
            row.setdefault("Stat_Category", category)
        if "Result" not in row or row.get("Result") is None:
            row["Result"] = _game_result_label(game)
        rows.append(row)
    if not rows:
        return pd.DataFrame()
    pdf = pd.DataFrame(rows)
    preferred = [
        "Date",
        "Opponent",
        "Home",
        "Result",
        "Stat_Category",
        "Week",
        "PTS",
        "REB",
        "AST",
        "BLK",
        "STL",
        "2PT",
        "3PT",
        "FTM",
        "FTA",
        "GP",
        "COMP",
        "ATT",
        "YDS",
        "TD",
        "INT",
        "LNG",
        "REC",
        "S",
        "TFL",
        "T_SOLO",
        "T_AST",
        "T_TOT",
        "FF",
        "FR",
        "FGM",
        "FGA",
        "FG_LNG",
        "XPM",
        "XPA",
        "PUNTS",
        "IN_20",
        "PF",
        "PA",
        "Margin",
    ]
    hide = {"Week_Key"}
    cols: list[str] = []
    for col in preferred:
        if col in pdf.columns and col not in cols and col not in hide:
            cols.append(col)
    for col in pdf.columns:
        if col not in cols and col not in hide:
            cols.append(str(col))
    return pdf.loc[:, cols]


def _render_game_log_back_link(sport: SportPageConfig) -> None:
    st.markdown(
        f'<a class="nj-same-tab" href="{_sport_home_url(sport)}" target="_self">'
        f"← Back to {sport.label} rankings</a>",
        unsafe_allow_html=True,
    )


def _render_team_back_link(
    sport: SportPageConfig,
    *,
    season: str,
    school_slug: str,
    team_label: str,
) -> None:
    href = _game_log_detail_url(
        sport,
        view="team",
        season=season,
        slug=school_slug,
        label=team_label,
    )
    st.markdown(
        f'<a class="nj-same-tab" href="{href}" target="_self">'
        f"← Back to {team_label} game log</a>",
        unsafe_allow_html=True,
    )


def render_team_game_log(
    sport: SportPageConfig,
    *,
    season: str,
    school_slug: str,
    label: str | None = None,
) -> None:
    teams_cache = team_cache_path_for_season(sport, season)
    players_cache = player_cache_path_for_season(sport, season)
    df, last_updated = load_teams_with_weeks(sport, teams_cache, players_cache)
    if df is None or df.empty:
        st.info(f"No {sport.label.lower()} team data found for {season}.")
        _render_game_log_back_link(sport)
        return

    matches = df[df["School_Slug"].astype(str) == school_slug]
    if matches.empty:
        st.warning(f"Team not found for slug `{school_slug}` in {season}.")
        _render_game_log_back_link(sport)
        return

    team_row = matches.iloc[0]
    team_name = str(team_row.get("Team") or label or school_slug)
    conference = team_row.get("Conference")
    games = team_row.get("Games") if isinstance(team_row.get("Games"), list) else []
    # Existing caches often lack Home; fill from player game logs when available.
    # Raw players are enough for Home/Away enrichment (cached JSON load).
    raw_players, _ = load_raw_players(players_cache)
    games = _enrich_team_games_home(
        games,
        home_by_opponent=_home_by_opponent_from_players(raw_players, school_slug),
    )

    _render_game_log_back_link(sport)
    st.markdown(
        f'<p class="nj-eyebrow">{sport.label} · {season}</p>'
        f"<h1>{team_name}</h1>"
        f'<p class="nj-page-sub">Team game log'
        + (f" · {conference}" if conference else "")
        + "</p>",
        unsafe_allow_html=True,
    )
    st.markdown(
        f'<p class="nj-last-updated">Last updated {_format_timestamp(last_updated)}</p>',
        unsafe_allow_html=True,
    )

    games_df, link_cols = _team_games_frame(
        games,
        sport=sport,
        season=season,
        school_slug=school_slug,
        team_label=team_name,
    )
    if games_df.empty:
        st.info("No schedule games found for this team.")
        return
    st.metric("Games", len(games_df))
    if "Box" in games_df.columns:
        st.caption("Open a box score for any completed game with player logs.")
    display_cols = [c for c in games_df.columns]
    st.dataframe(
        games_df,
        use_container_width=True,
        hide_index=True,
        column_config=_leaderboard_column_config(
            display_cols,
            link_cols=link_cols,
        ),
    )


def render_box_score(
    sport: SportPageConfig,
    *,
    season: str,
    school_slug: str,
    opponent: str,
    pf: int | None,
    pa: int | None,
    team_label: str | None = None,
    opp_slug: str | None = None,
) -> None:
    """Show both teams' player lines for one game, assembled from player caches."""
    players_cache = player_cache_path_for_season(sport, season)
    players, last_updated = load_raw_players(players_cache)

    teams_cache = team_cache_path_for_season(sport, season)
    teams_df, _ = load_cached_data(teams_cache)
    team_name = team_label or school_slug
    if teams_df is not None and not teams_df.empty and "School_Slug" in teams_df.columns:
        matches = teams_df[teams_df["School_Slug"].astype(str) == school_slug]
        if not matches.empty:
            team_name = str(matches.iloc[0].get("Team") or team_name)

    opp_name = opponent
    if (
        opp_slug
        and teams_df is not None
        and not teams_df.empty
        and "School_Slug" in teams_df.columns
    ):
        opp_matches = teams_df[teams_df["School_Slug"].astype(str) == opp_slug]
        if not opp_matches.empty:
            opp_name = str(opp_matches.iloc[0].get("Team") or opp_name)

    _render_team_back_link(
        sport,
        season=season,
        school_slug=school_slug,
        team_label=team_name,
    )

    score_bit = ""
    if pf is not None and pa is not None:
        score_bit = f" · {pf}–{pa}"
    st.markdown(
        f'<p class="nj-eyebrow">{sport.label} · {season}</p>'
        f"<h1>{team_name} vs {opp_name}</h1>"
        f'<p class="nj-page-sub">Box score{score_bit}</p>',
        unsafe_allow_html=True,
    )
    st.markdown(
        f'<p class="nj-last-updated">Last updated {_format_timestamp(last_updated)}</p>',
        unsafe_allow_html=True,
    )

    if not players:
        st.info(
            "No player data found for this season, so a box score cannot be built yet."
        )
        return

    home_side = _boxscore_side_frame(
        players,
        school_slug=school_slug,
        opponent=opponent,
        pf=pf,
        pa=pa,
    )
    away_side = pd.DataFrame()
    if opp_slug:
        away_side = _boxscore_side_frame(
            players,
            school_slug=opp_slug,
            opponent=team_name,
            pf=pa,
            pa=pf,
        )

    if home_side.empty and away_side.empty:
        st.info(
            "No matching player game logs were found for this matchup "
            "(opponent and final score)."
        )
        return

    def _show_side(title: str, side: pd.DataFrame) -> None:
        st.markdown(
            f'<p class="nj-section-title">{title}</p>',
            unsafe_allow_html=True,
        )
        if side.empty:
            st.caption("No player lines found for this side.")
            return
        hide = {"Date", "Result"}
        cols = [c for c in side.columns if c not in hide]
        # Drop columns that are entirely empty.
        usable = [
            c
            for c in cols
            if c in ("Player", "Number", "Class", "Positions")
            or side[c].notna().any()
        ]
        st.dataframe(
            side[usable],
            use_container_width=True,
            hide_index=True,
            column_config=_leaderboard_column_config(usable),
        )
        if "PTS" in side.columns:
            total = pd.to_numeric(side["PTS"], errors="coerce").sum(min_count=1)
            if pd.notna(total):
                st.caption(f"Listed points: {int(total)}")

    _show_side(team_name, home_side)
    if opp_slug or not away_side.empty:
        st.divider()
        _show_side(opp_name, away_side)


def render_player_game_log(
    sport: SportPageConfig,
    *,
    season: str,
    player_slug: str,
    label: str | None = None,
    category: str | None = None,
) -> None:
    players_cache = player_cache_path_for_season(sport, season)
    players, last_updated = load_annotated_players(players_cache)
    matches = [
        p
        for p in players
        if isinstance(p, dict) and str(p.get("Player_Slug") or "") == player_slug
    ]
    if not matches:
        st.warning(f"Player not found for slug `{player_slug}` in {season}.")
        _render_game_log_back_link(sport)
        return

    if category:
        categorized = [
            p for p in matches if str(p.get("Stat_Category") or "") == category
        ]
        if categorized:
            matches = categorized

    primary = matches[0]
    player_name = str(primary.get("Name") or label or player_slug)
    team_name = primary.get("Team")
    positions = primary.get("Positions")

    _render_game_log_back_link(sport)
    subtitle_bits = [f"{sport.label} · {season}", "Player game log"]
    if team_name:
        subtitle_bits.append(str(team_name))
    if positions:
        subtitle_bits.append(str(positions))
    st.markdown(
        f'<p class="nj-eyebrow">{sport.label} · {season}</p>'
        f"<h1>{player_name}</h1>"
        f'<p class="nj-page-sub">{" · ".join(subtitle_bits[1:])}</p>',
        unsafe_allow_html=True,
    )
    st.markdown(
        f'<p class="nj-last-updated">Last updated {_format_timestamp(last_updated)}</p>',
        unsafe_allow_html=True,
    )

    game_frames: list[pd.DataFrame] = []
    for player in matches:
        games = player.get("Games") if isinstance(player.get("Games"), list) else []
        cat = str(player.get("Stat_Category") or "") or None
        frame = _player_games_frame(games, category=cat if sport.key == "football" else None)
        if not frame.empty:
            game_frames.append(frame)

    if not game_frames:
        if sport.key == "football":
            st.info(
                "No per-game logs found for this player. Re-run "
                "`py -3 football_player_scraper.py` without `--no-games` to populate game logs."
            )
        else:
            st.info("No game log found for this player.")
        return

    games_df = pd.concat(game_frames, ignore_index=True)
    st.metric("Games", len(games_df))
    st.dataframe(games_df, use_container_width=True, hide_index=True)


def render_sport_page(sport: SportPageConfig) -> None:
    _enable_same_tab_in_app_links()

    detail = _read_game_log_query()
    detail_view = (detail.get("view") or "").lower()
    detail_slug = detail.get("slug")
    detail_season = detail.get("season") or DEFAULT_UI_SEASON
    if detail_view == "boxscore" and detail_slug and detail.get("opp"):
        pf_raw, pa_raw = detail.get("pf"), detail.get("pa")
        pf_val = int(pf_raw) if pf_raw and str(pf_raw).isdigit() else None
        pa_val = int(pa_raw) if pa_raw and str(pa_raw).isdigit() else None
        render_box_score(
            sport,
            season=detail_season,
            school_slug=detail_slug,
            opponent=str(detail.get("opp") or ""),
            pf=pf_val,
            pa=pa_val,
            team_label=detail.get("team_label") or detail.get("label"),
            opp_slug=detail.get("opp_slug"),
        )
        return
    if detail_view in ("team", "player") and detail_slug:
        if detail_view == "team":
            render_team_game_log(
                sport,
                season=detail_season,
                school_slug=detail_slug,
                label=detail.get("label"),
            )
        else:
            render_player_game_log(
                sport,
                season=detail_season,
                player_slug=detail_slug,
                label=detail.get("label"),
                category=detail.get("category"),
            )
        return

    logo_uri = _logo_png_data_uri()
    logo_html = (
        f'<div class="nj-sport-hero-logo-wrap">'
        f'<img class="nj-sport-hero-logo" src="{logo_uri}" alt="NJ Stat Cast" />'
        f"</div>"
        if logo_uri
        else ""
    )
    st.markdown(
        f"""
        <div class="nj-sport-hero">
            {logo_html}
            <div class="nj-page-header">
                <p class="nj-eyebrow">{sport.label}</p>
                <h1>Statewide Rankings</h1>
                <p class="nj-page-sub">
                    Net rating leaderboard with in-state schedule adjustments and head-to-head tiebreakers.
                </p>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    preferred = default_season_for_sport(sport)
    default_idx = (
        AVAILABLE_SEASONS.index(preferred)
        if preferred in AVAILABLE_SEASONS
        else len(AVAILABLE_SEASONS) - 1
    )
    season = st.selectbox(
        "Season",
        options=list(AVAILABLE_SEASONS),
        index=default_idx,
        # Bump key when defaults change so Cloud/session do not stick on an empty season.
        key=f"season_{sport.key}_v4",
        help="Choose a season. Scraped data loads when a cache file exists for that year.",
    )
    season_suffix = _season_key(season)
    teams_cache = team_cache_path_for_season(sport, season)
    players_cache = player_cache_path_for_season(sport, season)

    df, last_updated = load_teams_with_weeks(sport, teams_cache, players_cache)
    st.markdown(
        f'<p class="nj-last-updated">Last updated {_format_timestamp(last_updated)}</p>',
        unsafe_allow_html=True,
    )

    with st.expander("How rankings are calculated"):
        st.markdown(
            "Rankings use **Net = 0.5×norm(SOS) + 0.3×norm(Win%) + 0.2×norm(Avg Margin)**, "
            "with each stat min–max scaled to 0–1 within the current view (statewide or conference). "
            "**SOS** uses in-state opponents **already played**; **SOS Season** uses every in-state "
            "opponent on the posted schedule (including future games). Opponent win% values are "
            "always current season records. Out-of-state games are excluded when schedule data exists. "
            "Adjacent teams may swap when the lower-Net team won the head-to-head series. "
            "Use the **Week** dropdown on Teams or Players to isolate stats to a single week "
            "(calendar week when dates are available; otherwise game-week order)."
        )

    if df is None:
        if not s3_credentials_configured():
            st.warning(
                "No local cache and AWS credentials are not configured. "
                "On Streamlit Cloud, add `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, "
                "`AWS_DEFAULT_REGION`, and `NJ_S3_BUCKET` under **App settings → Secrets** "
                "(see `.streamlit/secrets.toml.example`)."
            )
        st.info(
            f"No {sport.label.lower()} data found for {season}. "
            f"Use a season that has been uploaded to S3, or run "
            f"`py -3 scraper.py --sport {sport.key} --season {season}` "
            "and `py -3 scripts/upload_caches_to_s3.py`."
        )
        return

    section = st.segmented_control(
        "Section",
        options=["Teams", "Players"],
        default="Teams",
        key=f"section_{sport.key}_{season_suffix}",
        label_visibility="collapsed",
    )
    if section is None:
        section = "Teams"

    if section == "Players":
        # Heavy player annotate (~2s cold) only runs when this section is open,
        # and is cached across reruns afterward.
        annotated_players, _player_updated = load_annotated_players(players_cache)
        _render_players_section(
            sport,
            df,
            season=season,
            player_cache=players_cache,
            annotated_players=annotated_players,
        )
        return

    team_week_labels, team_week_label_to_key = _week_options_from_teams_df(df)

    if "Conference" in df.columns:
        conferences = sorted(
            c for c in df["Conference"].dropna().astype(str).unique() if c.strip()
        )
    else:
        conferences = []

    search_query = st.text_input(
        "Search teams",
        value="",
        placeholder="Search by team or conference name…",
        key=f"team_search_{sport.key}_{season_suffix}",
    )

    filter_col, week_col, metric_col = st.columns([2, 2, 1])
    with filter_col:
        selected = st.selectbox(
            "Conference",
            options=[ALL_CONFERENCES] + conferences,
            index=0,
            key=f"conference_{sport.key}_{season_suffix}",
        )
    with week_col:
        week_key = _week_selectbox(
            labels=team_week_labels,
            label_to_key=team_week_label_to_key,
            widget_key=f"team_week_{sport.key}_{season_suffix}",
        )

    week_df = _teams_dataframe_for_week(df, week_key)
    # Always refresh both SOS columns here so stale Streamlit caches can't hide them.
    if week_df is not None and not week_df.empty and "Games" in week_df.columns:
        week_df = _recompute_sos_on_dataframe(week_df)
        week_df = _add_pace(week_df)
        week_df = _rank_by_net(week_df)
        week_df = _add_conference_strength(week_df)
    with metric_col:
        view = _filter_and_rank(week_df, selected)
        view = _filter_teams_by_search(view, search_query)
        if not view.empty and "Rank" in view.columns:
            view = view.reset_index(drop=True)
            view["Rank"] = range(1, len(view) + 1)
        st.metric("Teams", len(view))

    leaderboard_desc = (
        "Sorted by Net within the selected week and conference view."
        if week_key
        else "Sorted by Net within the selected view."
    )
    st.markdown(
        f'<p class="nj-section-title">Leaderboard</p>'
        f'<p class="nj-section-desc">{leaderboard_desc}</p>',
        unsafe_allow_html=True,
    )

    if not view.empty and "Wins" in view.columns and "Losses" in view.columns:
        view = view.copy()
        wins = pd.to_numeric(view["Wins"], errors="coerce").fillna(0).astype(int)
        losses = pd.to_numeric(view["Losses"], errors="coerce").fillna(0).astype(int)
        view["W-L"] = wins.astype(str) + "-" + losses.astype(str)

    display_cols = [
        c
        for c in [
            "Rank",
            "Net",
            "Team",
            "Conference",
            "Conf_Strength",
            "GP",
            "W-L",
            "Win_Pct",
            "SOS",
            "SOS_Season",
            "PF",
            "PA",
            "Pace",
            "Avg_Margin",
        ]
        if c in view.columns
    ]
    if view.empty and (search_query or "").strip():
        st.warning(f"No teams match “{(search_query or '').strip()}”.")
    elif view.empty and selected != ALL_CONFERENCES:
        st.warning(f"No teams found for conference: {selected}")
    elif view.empty and week_key:
        st.warning("No teams found for the selected week.")
    if view.empty:
        linked_view, link_cols = view, set()
    else:
        linked_view, link_cols = _with_team_game_log_links(view, sport, season)
    table = linked_view[display_cols] if not linked_view.empty else linked_view
    st.dataframe(
        table,
        use_container_width=True,
        hide_index=True,
        # Version the widget so newly added SOS columns aren't stuck hidden
        # from an older Streamlit column-visibility state.
        key=f"teams_lb_{sport.key}_{season_suffix}_{SOS_CACHE_VERSION}",
        column_order=display_cols,
        column_config=_leaderboard_column_config(
            display_cols,
            link_cols=link_cols,
        ),
    )

    if not view.empty:
        week_suffix = week_key or "full"
        _render_scatter_section(view, f"{sport.key}_{season_suffix}_{week_suffix}")

    conf_chart = _conference_strength_chart_df(week_df if week_key else df)
    if conf_chart is not None:
        st.divider()
        st.markdown(
            '<p class="nj-section-title">Conference strength</p>'
            '<p class="nj-section-desc">Average statewide win% by conference.</p>',
            unsafe_allow_html=True,
        )
        _render_conference_strength_chart(conf_chart)

    # Full-season Net ranks (df), not the conference/week-filtered leaderboard view.
    _render_games_of_the_week(sport, df, season=season)


def render_basketball_page() -> None:
    render_sport_page(BASKETBALL_CONFIG)


def render_football_page() -> None:
    render_sport_page(FOOTBALL_CONFIG)
