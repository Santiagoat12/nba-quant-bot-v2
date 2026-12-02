"""Lesiones ESPN y Back-to-Back / 3-in-4 (v3.2).

Mejoras:
- filtro de antiguedad (<48h) configurable,
- reintentos con backoff,
- enriquecimiento con posicion, minutos y usage,
- ``b2b_type`` (b2b / 3in4 / none), no solo un booleano.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set
from zoneinfo import ZoneInfo

import config
from utils.player_aliases import canonical_player, match_player
from utils.rate_limiter import ScraperError, http_get_json
from utils.teams import normalize_name, team_to_abbr

logger = logging.getLogger(__name__)
NBA_TZ = ZoneInfo("America/New_York")
ESPN_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def _parse_datetime(value: Any) -> Optional[datetime]:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(text[:19], fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _normalize_status(raw: str) -> str:
    text = (raw or "").strip().upper()
    if "OUT" in text:
        return "OUT"
    if "DOUBT" in text:
        return "DOUBTFUL"
    if "QUESTION" in text:
        return "QUESTIONABLE"
    if "GTD" in text or "GAME TIME" in text:
        return "GTD"
    if "DAY" in text and "DAY" in text:
        return "DAY-TO-DAY"
    return text


def _find_stats(player_stats: Optional[Dict[str, Dict[str, Any]]], name: str) -> Optional[Dict[str, Any]]:
    if not player_stats:
        return None
    key = normalize_name(name)
    if key in player_stats:
        return player_stats[key]
    matched = match_player(name, [e.get("player", k) for k, e in player_stats.items()], threshold=0.88)
    if matched:
        for entry in player_stats.values():
            if entry.get("player") == matched:
                return entry
    return None


def fetch_nba_injuries(
    player_stats: Optional[Dict[str, Dict[str, Any]]] = None,
    *,
    max_age_hours: float = 48.0,
) -> Dict[str, Any]:
    url = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
    by_player: Dict[str, Dict[str, Any]] = {}
    by_team: Dict[str, List[Dict[str, Any]]] = {}
    now = datetime.now(timezone.utc)
    stale_skipped = 0

    try:
        payload = http_get_json(url, headers=ESPN_HEADERS, timeout=15, retries=3).data
    except ScraperError as exc:
        logger.error("[Injuries] ESPN no disponible: %s", exc)
        return {"by_player": by_player, "by_team": by_team, "stale_skipped": 0, "error": str(exc)}

    for team_block in payload.get("injuries", []):
        team_name = team_block.get("displayName", "")
        abbr = team_to_abbr(team_name)
        for inj in team_block.get("injuries", []):
            athlete = inj.get("athlete", {}) or {}
            pname = (athlete.get("displayName") or inj.get("player") or "").strip()
            if not pname:
                continue
            updated = _parse_datetime(
                inj.get("date") or inj.get("updatedAt") or athlete.get("updatedAt")
            )
            if updated is not None and (now - updated) > timedelta(hours=max_age_hours):
                stale_skipped += 1
                continue

            status = _normalize_status(str(inj.get("status") or athlete.get("status") or ""))
            detail = (inj.get("shortComment") or inj.get("longComment") or "").strip()
            pos = (
                (athlete.get("position") or {}).get("abbreviation")
                if isinstance(athlete.get("position"), dict)
                else athlete.get("position")
            ) or inj.get("position") or ""
            entry = _find_stats(player_stats, pname) or {}
            minutes = float(entry.get("min_season") or entry.get("min_l10") or 0.0)
            usage = float(entry.get("usage_rate") or 1.0)

            rec = {
                "player": pname,
                "canonical_player": canonical_player(pname),
                "team": abbr,
                "status": status,
                "status_detail": status,
                "detail": detail[:200],
                "position": str(pos).upper()[:3],
                "minutes": round(minutes, 1),
                "usage_rate": usage,
                "updated_at": updated.isoformat() if updated else None,
            }
            norm = normalize_name(pname)
            canon = normalize_name(canonical_player(pname))
            by_player[norm] = rec
            by_player[canon] = rec
            if abbr:
                by_team.setdefault(abbr, []).append(rec)

    logger.info(
        "[Injuries] %s registros, %s descartados por antiguedad > %.0fh",
        len({id(v): v for v in by_player.values()}),
        stale_skipped,
        max_age_hours,
    )
    return {
        "by_player": by_player,
        "by_team": by_team,
        "stale_skipped": stale_skipped,
        "fetched_at": now.isoformat(),
    }


def _get_teams_on_date(date_str: str) -> Set[str]:
    teams: Set[str] = set()
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={date_str}"
    try:
        payload = http_get_json(url, headers=ESPN_HEADERS, timeout=12, retries=2).data
    except ScraperError as exc:
        logger.warning("[B2B] scoreboard %s no disponible: %s", date_str, exc)
        return teams
    for ev in payload.get("events", []):
        for comp in ev.get("competitions", []):
            for c in comp.get("competitors", []):
                team = c.get("team", {}) or {}
                ab = team_to_abbr(team.get("abbreviation", "")) or team_to_abbr(team.get("displayName", ""))
                if ab:
                    teams.add(ab)
    return teams


def fetch_back_to_back_teams() -> Dict[str, Any]:
    now_et = datetime.now(NBA_TZ)
    dates = [(now_et - timedelta(days=offset)).strftime("%Y%m%d") for offset in range(0, 4)]
    played_by_date = {d: _get_teams_on_date(d) for d in dates}
    today = dates[0]
    playing_today = played_by_date.get(today, set())
    played_yesterday = played_by_date.get(dates[1], set())

    team_b2b_type: Dict[str, str] = {}
    b2b_teams: List[str] = []
    three_in_four: List[str] = []
    for team in sorted(playing_today):
        games = [d for d in dates if team in played_by_date.get(d, set())]
        if dates[1] in games:
            b2b_type = "b2b"
            b2b_teams.append(team)
        elif len(games) >= 3:
            b2b_type = "3in4"
            three_in_four.append(team)
        else:
            b2b_type = "none"
        team_b2b_type[team] = b2b_type

    return {
        "date_et": today,
        "dates_checked": dates,
        "played_yesterday": sorted(played_yesterday),
        "playing_today": sorted(playing_today),
        "b2b_teams": b2b_teams,
        "three_in_four_teams": sorted(three_in_four),
        "team_b2b_type": team_b2b_type,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
