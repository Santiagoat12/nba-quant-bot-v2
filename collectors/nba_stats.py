import logging
import time
from typing import Any, Dict, Optional

from utils.teams import normalize_name, team_to_abbr

logger = logging.getLogger(__name__)

LEAGUE_AVG_PACE = 99.5
LEAGUE_AVG_DEFRTG = 113.5


def _current_nba_season() -> str:
    from datetime import datetime
    now = datetime.now()
    year = now.year if now.month >= 10 else now.year - 1
    return f"{year}-{str(year + 1)[-2:]}"


def fetch_team_advanced_metrics() -> Dict[str, Dict[str, float]]:
    metrics: Dict[str, Dict[str, float]] = {}
    try:
        from nba_api.stats.endpoints import leaguedashteamstats

        season = _current_nba_season()
        resp = leaguedashteamstats.LeagueDashTeamStats(
            season=season,
            measure_type_detailed_defense="Advanced",
            timeout=15,
        )
        df = resp.get_data_frames()[0]
        for _, row in df.iterrows():
            abbr = team_to_abbr(str(row.get("TEAM_NAME", "")))
            if not abbr:
                continue
            metrics[abbr] = {
                "pace": float(row.get("PACE", LEAGUE_AVG_PACE)),
                "off_rtg": float(row.get("OFF_RATING", LEAGUE_AVG_DEFRTG)),
                "def_rtg": float(row.get("DEF_RATING", LEAGUE_AVG_DEFRTG)),
                "net_rtg": float(row.get("NET_RATING", 0.0)),
            }
    except Exception as exc:
        logger.warning("[NBAStats] fallback team metrics: %s", exc)
    return metrics


def fetch_player_baselines(season: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Descarga promedios de temporada, L10 y L5 incluyendo partidos jugados reales (gp_l10, gp_l5)."""
    season = season or _current_nba_season()
    players: Dict[str, Dict[str, Any]] = {}

    try:
        from nba_api.stats.endpoints import leaguedashplayerstats

        df_season = leaguedashplayerstats.LeagueDashPlayerStats(
            season=season,
            per_mode_detailed="PerGame",
            timeout=15,
        ).get_data_frames()[0]

        for _, row in df_season.iterrows():
            name = str(row.get("PLAYER_NAME", "")).strip()
            if not name:
                continue
            key = normalize_name(name)
            pts = float(row.get("PTS", 0.0))
            reb = float(row.get("REB", 0.0))
            ast = float(row.get("AST", 0.0))
            fg3m = float(row.get("FG3M", 0.0))
            mins = float(row.get("MIN", 0.0))
            gp = int(row.get("GP", 0))
            players[key] = {
                "player": name,
                "team": team_to_abbr(str(row.get("TEAM_ABBREVIATION", ""))),
                "gp": gp,
                "gp_l10": 0,
                "gp_l5": 0,
                "min_season": round(mins, 1),
                "season": {
                    "player_points": round(pts, 2),
                    "player_rebounds": round(reb, 2),
                    "player_assists": round(ast, 2),
                    "player_threes": round(fg3m, 2),
                    "player_pra": round(pts + reb + ast, 2),
                    "player_pr": round(pts + reb, 2),
                    "player_pa": round(pts + ast, 2),
                    "player_ra": round(reb + ast, 2),
                },
                "l10": {},
                "l5": {},
            }

        time.sleep(0.6)

        df_l10 = leaguedashplayerstats.LeagueDashPlayerStats(
            season=season,
            per_mode_detailed="PerGame",
            last_n_games=10,
            timeout=15,
        ).get_data_frames()[0]

        for _, row in df_l10.iterrows():
            key = normalize_name(str(row.get("PLAYER_NAME", "")))
            if key not in players:
                continue
            pts = float(row.get("PTS", 0.0))
            reb = float(row.get("REB", 0.0))
            ast = float(row.get("AST", 0.0))
            fg3m = float(row.get("FG3M", 0.0))
            players[key]["gp_l10"] = int(row.get("GP", 0))
            players[key]["min_l10"] = round(float(row.get("MIN", 0.0)), 1)
            players[key]["l10"] = {
                "player_points": round(pts, 2),
                "player_rebounds": round(reb, 2),
                "player_assists": round(ast, 2),
                "player_threes": round(fg3m, 2),
                "player_pra": round(pts + reb + ast, 2),
                "player_pr": round(pts + reb, 2),
                "player_pa": round(pts + ast, 2),
                "player_ra": round(reb + ast, 2),
            }

        time.sleep(0.6)

        df_l5 = leaguedashplayerstats.LeagueDashPlayerStats(
            season=season,
            per_mode_detailed="PerGame",
            last_n_games=5,
            timeout=15,
        ).get_data_frames()[0]

        for _, row in df_l5.iterrows():
            key = normalize_name(str(row.get("PLAYER_NAME", "")))
            if key not in players:
                continue
            pts = float(row.get("PTS", 0.0))
            reb = float(row.get("REB", 0.0))
            ast = float(row.get("AST", 0.0))
            fg3m = float(row.get("FG3M", 0.0))
            players[key]["gp_l5"] = int(row.get("GP", 0))
            players[key]["min_l5"] = round(float(row.get("MIN", 0.0)), 1)
            players[key]["l5"] = {
                "player_points": round(pts, 2),
                "player_rebounds": round(reb, 2),
                "player_assists": round(ast, 2),
                "player_threes": round(fg3m, 2),
                "player_pra": round(pts + reb + ast, 2),
                "player_pr": round(pts + reb, 2),
                "player_pa": round(pts + ast, 2),
                "player_ra": round(reb + ast, 2),
            }

    except Exception as exc:
        logger.warning("[NBAStats] error consultando nba_api players: %s", exc)

    return players


def estimate_stat_std(stat_key: str, mean_val: float) -> float:
    ratios = {
        "player_points": 0.34,
        "player_rebounds": 0.38,
        "player_assists": 0.42,
        "player_threes": 0.58,
        "player_pra": 0.28,
        "player_pr": 0.30,
        "player_pa": 0.31,
        "player_ra": 0.35,
    }
    floor_vals = {
        "player_points": 4.2,
        "player_rebounds": 2.0,
        "player_assists": 1.7,
        "player_threes": 1.1,
        "player_pra": 6.0,
        "player_pr": 5.0,
        "player_pa": 4.8,
        "player_ra": 2.6,
    }
    return max(floor_vals.get(stat_key, 2.5), mean_val * ratios.get(stat_key, 0.35))
