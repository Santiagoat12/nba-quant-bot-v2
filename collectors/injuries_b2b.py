import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Set
from zoneinfo import ZoneInfo
import requests

from utils.teams import normalize_name, team_to_abbr

logger = logging.getLogger(__name__)
NBA_TZ = ZoneInfo("America/New_York")


def fetch_nba_injuries() -> Dict[str, Any]:
    url = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
    by_player: Dict[str, Dict[str, Any]] = {}
    by_team: Dict[str, List[Dict[str, Any]]] = {}

    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        logger.warning("[Injuries] error ESPN: %s", exc)
        return {"by_player": by_player, "by_team": by_team}

    for team_block in data.get("injuries", []):
        team_name = team_block.get("displayName", "")
        abbr = team_to_abbr(team_name)
        for inj in team_block.get("injuries", []):
            athlete = inj.get("athlete", {})
            pname = athlete.get("displayName", "").strip()
            status = (inj.get("status") or "").strip()
            detail = (inj.get("shortComment") or inj.get("longComment") or "").strip()
            if not pname:
                continue
            rec = {
                "player": pname,
                "team": abbr,
                "status": status,
                "detail": detail[:160],
            }
            by_player[normalize_name(pname)] = rec
            if abbr:
                by_team.setdefault(abbr, []).append(rec)

    return {"by_player": by_player, "by_team": by_team}


def fetch_back_to_back_teams() -> Dict[str, Any]:
    now_et = datetime.now(NBA_TZ)
    yesterday_str = (now_et - timedelta(days=1)).strftime("%Y%m%d")
    today_str = now_et.strftime("%Y%m%d")

    def _get_teams_on_date(date_str: str) -> Set[str]:
        teams: Set[str] = set()
        url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={date_str}"
        try:
            r = requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
            if not r.ok:
                return teams
            for ev in r.json().get("events", []):
                for comp in ev.get("competitions", []):
                    for c in comp.get("competitors", []):
                        ab = team_to_abbr(c.get("team", {}).get("abbreviation", "")) or team_to_abbr(
                            c.get("team", {}).get("displayName", "")
                        )
                        if ab:
                            teams.add(ab)
        except Exception as exc:
            logger.warning("[B2B] error scoreboard %s: %s", date_str, exc)
        return teams

    played_yesterday = _get_teams_on_date(yesterday_str)
    playing_today = _get_teams_on_date(today_str)
    b2b_teams = sorted(played_yesterday.intersection(playing_today))

    return {
        "date_et": today_str,
        "played_yesterday": sorted(played_yesterday),
        "playing_today": sorted(playing_today),
        "b2b_teams": b2b_teams,
    }
