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
    if "DAY" in text and ("TO" in text or "DTD" in text):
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
            status = _normalize_status(str(inj.get("status") or athlete.get("status") or ""))
            detail = (inj.get("shortComment") or inj.get("longComment") or "").strip()
            # El filtro de 48h solo aplica a estados dia-a-dia. Un OUT
            # confirmado no debe desaparecer por la fecha del reporte.
            if status in {"QUESTIONABLE", "GTD", "DAY-TO-DAY"}:
                if updated is not None and (now - updated) > timedelta(hours=max_age_hours):
                    stale_skipped += 1
                    continue
            espn_pos = (
                (athlete.get("position") or {}).get("abbreviation")
                if isinstance(athlete.get("position"), dict)
                else athlete.get("position")
            ) or inj.get("position") or ""
            entry = _find_stats(player_stats, pname) or {}
            pos = entry.get("position") or espn_pos
            minutes = float(entry.get("min_season") or entry.get("min_l10") or 0.0)

            rec = {
                "player": pname,
                "canonical_player": canonical_player(pname),
                "team": abbr,
                "status": status,
                "status_detail": status,
                "detail": detail[:200],
                "position": str(pos).upper()[:3],
                "minutes": round(minutes, 1),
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


def _get_teams_on_date(date_str: str, errors: Optional[List[str]] = None) -> Set[str]:
    teams: Set[str] = set()
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={date_str}"
    try:
        payload = http_get_json(url, headers=ESPN_HEADERS, timeout=12, retries=2).data
    except ScraperError as exc:
        logger.warning("[B2B] scoreboard %s no disponible: %s", date_str, exc)
        if errors is not None:
            errors.append(f"scoreboard {date_str}: {getattr(exc, 'status_code', 'error')}")
        return teams
    for ev in payload.get("events", []):
        for comp in ev.get("competitions", []):
            for c in comp.get("competitors", []):
                team = c.get("team", {}) or {}
                ab = team_to_abbr(team.get("abbreviation", "")) or team_to_abbr(team.get("displayName", ""))
                if ab:
                    teams.add(ab)
    return teams


def fetch_back_to_back_teams(target_dates: Optional[List[str]] = None) -> Dict[str, Any]:
    """Calcula B2B/3-in-4 por fecha de partido (ET), no solo 'hoy'."""
    now_et = datetime.now(NBA_TZ)
    if target_dates:
        targets = sorted({str(d)[:10] for d in target_dates if d})[:14]
    else:
        targets = [now_et.date().isoformat()]
    all_dates = set()
    for target in targets:
        try:
            base = datetime.fromisoformat(target).replace(tzinfo=NBA_TZ).date()
        except ValueError:
            continue
        for offset in range(0, 4):
            all_dates.add((base - timedelta(days=offset)).strftime("%Y%m%d"))
    dates = sorted(all_dates)
    errors: List[str] = []
    played_by_date = {d: _get_teams_on_date(d, errors) for d in dates}

    by_date: Dict[str, Dict[str, str]] = {}
    three_by_date: Dict[str, List[str]] = {}
    b2b_by_date: Dict[str, List[str]] = {}
    for target in targets:
        try:
            base = datetime.fromisoformat(target).replace(tzinfo=NBA_TZ).date()
        except ValueError:
            continue
        target_compact = base.strftime("%Y%m%d")
        previous = (base - timedelta(days=1)).strftime("%Y%m%d")
        last4 = [(base - timedelta(days=offset)).strftime("%Y%m%d") for offset in range(0, 4)]
        playing = played_by_date.get(target_compact, set())
        types: Dict[str, str] = {}
        b2b: List[str] = []
        three: List[str] = []
        for team in sorted(playing):
            games = [d for d in last4 if team in played_by_date.get(d, set())]
            if previous in games:
                types[team] = "b2b"
                b2b.append(team)
            elif len(games) >= 3:
                types[team] = "3in4"
                three.append(team)
            else:
                types[team] = "none"
        by_date[target] = types
        b2b_by_date[target] = b2b
        three_by_date[target] = three

    today = targets[0]
    team_b2b_type = by_date.get(today, {})
    return {
        "date_et": today,
        "target_dates": targets,
        "dates_checked": dates,
        "b2b_by_date": b2b_by_date,
        "three_in_four_by_date": three_by_date,
        "team_b2b_by_date": by_date,
        "played_yesterday": sorted(played_by_date.get((datetime.fromisoformat(today).date() - timedelta(days=1)).strftime("%Y%m%d"), set())),
        "playing_today": sorted(played_by_date.get(datetime.fromisoformat(today).strftime("%Y%m%d"), set())),
        "b2b_teams": b2b_by_date.get(today, []),
        "three_in_four_teams": three_by_date.get(today, []),
        "team_b2b_type": team_b2b_type,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        **({"error": "; ".join(errors)} if errors else {}),
    }
