"""Estadisticas NBA y desviaciones estandar empiricas (v3.2).

Cambios clave frente a v2.2:
- Se descargan game logs reales (ultimos 15 por jugador) para calcular std
  empirica por stat, condicionada a minutos.
- Shrinkage jerarquico: std_jugador -> std_posicion con w = n/(n+k), k=5.
- Se guarda un snapshot ``player_std`` independiente.
- L10/L5 se calculan desde los logs, sin doble conteo.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

import config
from utils.player_aliases import canonical_player, match_player
from utils.teams import normalize_name, team_to_abbr

logger = logging.getLogger(__name__)

LEAGUE_AVG_PACE = 99.5
LEAGUE_AVG_DEFRTG = 113.5

STAT_KEYS = (
    "player_points",
    "player_rebounds",
    "player_assists",
    "player_threes",
    "player_pra",
    "player_pr",
    "player_pa",
    "player_ra",
)

SYNTHETIC_STD_RATIOS = {
    "player_points": 0.34,
    "player_rebounds": 0.38,
    "player_assists": 0.42,
    "player_threes": 0.58,
    "player_pra": 0.28,
    "player_pr": 0.30,
    "player_pa": 0.31,
    "player_ra": 0.35,
}
SYNTHETIC_STD_FLOORS = {
    "player_points": 4.2,
    "player_rebounds": 2.0,
    "player_assists": 1.7,
    "player_threes": 1.1,
    "player_pra": 6.0,
    "player_pr": 5.0,
    "player_pa": 4.8,
    "player_ra": 2.6,
}

_POSITION_CACHE: Dict[str, str] = {}


def _current_nba_season() -> str:
    now = datetime.now()
    year = now.year if now.month >= 10 else now.year - 1
    return f"{year}-{str(year + 1)[-2:]}"


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        text = str(value).strip()
        if not text or text.upper() in {"NONE", "NAN", "NULL", "DNP"}:
            return default
        if ":" in text:  # MIN "34:12"
            parts = text.split(":")
            if len(parts) == 2:
                return float(parts[0]) + float(parts[1]) / 60.0
        return float(text)
    except (TypeError, ValueError):
        return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _season_rows(endpoint, **kwargs):
    return endpoint(**kwargs).get_data_frames()[0]


def fetch_team_advanced_metrics() -> Dict[str, Dict[str, float]]:
    metrics: Dict[str, Dict[str, float]] = {}
    try:
        from nba_api.stats.endpoints import leaguedashteamstats

        season = _current_nba_season()
        df = _season_rows(
            leaguedashteamstats.LeagueDashTeamStats,
            season=season,
            measure_type_detailed_defense="Advanced",
            timeout=20,
        )
        for _, row in df.iterrows():
            abbr = team_to_abbr(str(row.get("TEAM_NAME", "")))
            if not abbr:
                continue
            metrics[abbr] = {
                "pace": _to_float(row.get("PACE"), LEAGUE_AVG_PACE),
                "off_rtg": _to_float(row.get("OFF_RATING"), LEAGUE_AVG_DEFRTG),
                "def_rtg": _to_float(row.get("DEF_RATING"), LEAGUE_AVG_DEFRTG),
                "net_rtg": _to_float(row.get("NET_RATING"), 0.0),
            }
    except Exception as exc:
        logger.warning("[NBAStats] fallback team metrics: %s", exc)
    return metrics


def _load_game_logs(season: str) -> List[Dict[str, Any]]:
    """Intenta varias fuentes de game logs sin romper el refresh."""
    raw_rows: List[Dict[str, Any]] = []

    # 1) Endpoint moderno, una sola llamada para toda la liga. En algunas
    # versiones de nba_api el modulo no existe: se detecta sin lanzar
    # ImportError ruidoso y se cae a LeagueGameLog.
    modern = None
    try:
        from importlib.util import find_spec

        if find_spec("nba_api.stats.endpoints.leaguedashplayergamelogs") is not None:
            from nba_api.stats.endpoints import leaguedashplayergamelogs as modern
    except (ImportError, ModuleNotFoundError, AttributeError):
        modern = None
    if modern is not None and hasattr(modern, "LeagueDashPlayerGameLogs"):
        try:
            df = _season_rows(
                modern.LeagueDashPlayerGameLogs,
                season=season,
                season_type_nullable="Regular Season",
                timeout=30,
            )
            raw_rows = df.to_dict("records")
            logger.info("[NBAStats] game logs via LeagueDashPlayerGameLogs: %s filas", len(raw_rows))
        except Exception as exc:
            logger.info("[NBAStats] LeagueDashPlayerGameLogs fallo (%s); uso fallback LeagueGameLog", exc)
    else:
        logger.info("[NBAStats] nba_api sin LeagueDashPlayerGameLogs; uso LeagueGameLog")

    # 2) LeagueGameLog P (mas universal en versiones viejas de nba_api).
    if not raw_rows:
        try:
            from nba_api.stats.endpoints import leaguegamelog

            df = _season_rows(
                leaguegamelog.LeagueGameLog,
                season=season,
                season_type_all_star="Regular Season",
                player_or_team_abbreviation="P",
                timeout=45,
            )
            raw_rows = df.to_dict("records")
            logger.info("[NBAStats] game logs via LeagueGameLog: %s filas", len(raw_rows))
        except Exception as exc:
            logger.warning("[NBAStats] LeagueGameLog no disponible: %s", exc)

    if not raw_rows:
        return []

    cleaned: List[Dict[str, Any]] = []
    for row in raw_rows:
        name = str(row.get("PLAYER_NAME") or row.get("PLAYER_NAME_LAST_FIRST") or "").strip()
        if not name:
            continue
        date = str(row.get("GAME_DATE") or row.get("GAME_DATE_EST") or "")
        minutes = _to_float(row.get("MIN"), 0.0)
        if minutes <= 0:
            continue
        pts = _to_float(row.get("PTS"))
        reb = _to_float(row.get("REB"))
        ast = _to_float(row.get("AST"))
        fg3m = _to_float(row.get("FG3M"))
        cleaned.append(
            {
                "player_name": name,
                "player_id": row.get("PLAYER_ID"),
                "game_date": date,
                "game_id": str(row.get("GAME_ID") or ""),
                "minutes": minutes,
                "player_points": pts,
                "player_rebounds": reb,
                "player_assists": ast,
                "player_threes": fg3m,
                "player_pra": pts + reb + ast,
                "player_pr": pts + reb,
                "player_pa": pts + ast,
                "player_ra": reb + ast,
            }
        )
    cleaned.sort(key=lambda x: (str(x["game_date"]), str(x["game_id"])))
    return cleaned


def _aggregate_recent(logs: Sequence[Dict[str, Any]], n: int) -> Dict[str, Any]:
    subset = list(logs)[-n:]
    if not subset:
        return {"gp": 0, "min": 0.0, **{k: 0.0 for k in STAT_KEYS}}
    out: Dict[str, Any] = {
        "gp": len(subset),
        "min": round(float(np.mean([x["minutes"] for x in subset])), 2),
    }
    for key in STAT_KEYS:
        out[key] = round(float(np.mean([x[key] for x in subset])), 2)
    return out


def fetch_player_baselines(season: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Descarga promedios de temporada, L10/L5 y game logs por jugador."""
    season = season or _current_nba_season()
    players: Dict[str, Dict[str, Any]] = {}

    try:
        from nba_api.stats.endpoints import leaguedashplayerstats

        df_season = _season_rows(
            leaguedashplayerstats.LeagueDashPlayerStats,
            season=season,
            per_mode_detailed="PerGame",
            timeout=20,
        )

        for _, row in df_season.iterrows():
            name = str(row.get("PLAYER_NAME", "")).strip()
            if not name:
                continue
            key = normalize_name(name)
            pts = _to_float(row.get("PTS"))
            reb = _to_float(row.get("REB"))
            ast = _to_float(row.get("AST"))
            fg3m = _to_float(row.get("FG3M"))
            players[key] = {
                "player": name,
                "canonical_player": canonical_player(name),
                "player_id": row.get("PLAYER_ID"),
                "team": team_to_abbr(str(row.get("TEAM_ABBREVIATION", ""))),
                "position": "",
                "gp": _to_int(row.get("GP")),
                "gp_l10": 0,
                "gp_l5": 0,
                "min_season": round(_to_float(row.get("MIN")), 1),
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
                "game_logs": {},
                "minutes_logs": [],
            }
    except Exception as exc:
        logger.warning("[NBAStats] error consultando promedios de temporada: %s", exc)
        return players

    # Agregados L10/L5 clasicos como fallback (si no hay game logs).
    for n, target_key in ((10, "l10"), (5, "l5")):
        try:
            df_recent = _season_rows(
                leaguedashplayerstats.LeagueDashPlayerStats,
                season=season,
                per_mode_detailed="PerGame",
                last_n_games=n,
                timeout=20,
            )
            for _, row in df_recent.iterrows():
                key = normalize_name(str(row.get("PLAYER_NAME", "")))
                if key not in players:
                    continue
                pts = _to_float(row.get("PTS"))
                reb = _to_float(row.get("REB"))
                ast = _to_float(row.get("AST"))
                fg3m = _to_float(row.get("FG3M"))
                players[key][f"gp_{target_key}"] = _to_int(row.get("GP"))
                players[key][f"min_{target_key}"] = round(_to_float(row.get("MIN")), 1)
                players[key][target_key] = {
                    "player_points": round(pts, 2),
                    "player_rebounds": round(reb, 2),
                    "player_assists": round(ast, 2),
                    "player_threes": round(fg3m, 2),
                    "player_pra": round(pts + reb + ast, 2),
                    "player_pr": round(pts + reb, 2),
                    "player_pa": round(pts + ast, 2),
                    "player_ra": round(reb + ast, 2),
                }
            time.sleep(0.4)
        except Exception as exc:
            logger.warning("[NBAStats] fallback %s no disponible: %s", target_key, exc)

    # Game logs reales: fuente principal para std y para L10/L5 sin doble conteo.
    try:
        logs = _load_game_logs(season)
    except Exception as exc:
        logger.warning("[NBAStats] error game logs: %s", exc)
        logs = []

    if logs:
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for row in logs:
            key = normalize_name(row["player_name"])
            grouped.setdefault(key, []).append(row)

        for key, plogs in grouped.items():
            if key not in players:
                # Jugador con logs pero sin fila de temporada: creamos entrada
                # minima para no perder std.
                name = plogs[0]["player_name"]
                players[key] = {
                    "player": name,
                    "canonical_player": canonical_player(name),
                    "player_id": plogs[0].get("player_id"),
                    "team": "",
                    "position": "",
                    "gp": len(plogs),
                    "season": {},
                    "l10": {},
                    "l5": {},
                }
            entry = players[key]
            entry["player_id"] = entry.get("player_id") or plogs[0].get("player_id")
            recent = plogs[-config.GAME_LOGS_LAST_N :]
            entry["minutes_logs"] = [round(float(x["minutes"]), 2) for x in recent]
            entry["game_logs"] = {stat: [float(x[stat]) for x in recent] for stat in STAT_KEYS}
            entry["game_dates"] = [x["game_date"] for x in recent]

            l10 = _aggregate_recent(plogs, 10)
            l5 = _aggregate_recent(plogs, 5)
            entry["gp_l10"] = l10["gp"]
            entry["gp_l5"] = l5["gp"]
            entry["min_l10"] = l10["min"]
            entry["min_l5"] = l5["min"]
            entry["l10"] = {k: l10[k] for k in STAT_KEYS if k in l10}
            entry["l5"] = {k: l5[k] for k in STAT_KEYS if k in l5}
            # Si el agregado de temporada no existe, derivarlo de logs.
            if not entry.get("season"):
                entry["season"] = {
                    k: round(float(np.mean([x[k] for x in plogs])), 2) for k in STAT_KEYS
                }
                entry["min_season"] = round(float(np.mean([x["minutes"] for x in plogs])), 1)
                entry["gp"] = len(plogs)

    return players


def fetch_player_positions(
    player_stats: Dict[str, Dict[str, Any]],
    max_lookups: int = 80,
    cached_positions: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Obtiene posicion PG/SG/SF/PF/C.

    Primero intenta un endpoint masivo; si no existe la columna, cae a
    ``CommonPlayerInfo`` para los jugadores con mas minutos. Las posiciones
    ya conocidas (SQLite) se reutilizan y cada refresh cubre el siguiente
    lote de hasta 80 jugadores.
    """
    positions: Dict[str, str] = dict(cached_positions or {})
    positions.update(_POSITION_CACHE)
    season = _current_nba_season()

    # Intento masivo (columnas varian entre temporadas/versiones).
    try:
        from nba_api.stats.endpoints import leaguedashplayerbiostats

        df = _season_rows(
            leaguedashplayerbiostats.LeagueDashPlayerBioStats,
            season=season,
            timeout=20,
        )
        pos_col = next((c for c in df.columns if "POSITION" in str(c).upper()), None)
        if pos_col:
            for _, row in df.iterrows():
                name = str(row.get("PLAYER_NAME", "")).strip()
                pos = _normalize_position(str(row.get(pos_col, "")))
                if name and pos:
                    positions[normalize_name(name)] = pos
    except Exception as exc:
        logger.debug("[NBAStats] bio stats no disponibles: %s", exc)

    missing = [
        entry
        for key, entry in player_stats.items()
        if key not in positions and entry.get("player_id") is not None
    ]
    missing.sort(key=lambda x: float(x.get("min_season") or 0.0), reverse=True)
    if missing:
        try:
            from nba_api.stats.endpoints import commonplayerinfo

            for entry in missing[:max_lookups]:
                pid = int(entry["player_id"])
                try:
                    df = _season_rows(commonplayerinfo.CommonPlayerInfo, player_id=pid, timeout=10)
                    if df.empty:
                        continue
                    row = df.iloc[0]
                    pos = _normalize_position(str(row.get("POSITION", "")))
                    if pos:
                        key = normalize_name(entry["player"])
                        positions[key] = pos
                        _POSITION_CACHE[key] = pos
                except Exception:
                    continue
                time.sleep(0.15)
        except Exception as exc:
            logger.warning("[NBAStats] CommonPlayerInfo no disponible: %s", exc)

    for key, entry in player_stats.items():
        if key in positions:
            entry["position"] = positions[key]
    remaining = [k for k in player_stats if k not in positions]
    logger.info(
        "[NBAStats] posiciones: %s/%s conocidas, %s sin posicion (lote=%s)",
        len(player_stats) - len(remaining),
        len(player_stats),
        len(remaining),
        max_lookups,
    )
    return positions


def _normalize_position(raw: str) -> str:
    text = (raw or "").upper().replace("POINT GUARD", "PG").replace("SHOOTING GUARD", "SG")
    text = text.replace("SMALL FORWARD", "SF").replace("POWER FORWARD", "PF").replace("CENTER", "C")
    for pos in ("PG", "SG", "SF", "PF", "C"):
        if pos in text:
            return pos
    if text.startswith("G"):
        return "SG"
    if text.startswith("F"):
        return "SF"
    return ""


def conditional_std(
    values: Sequence[float],
    minutes: Optional[Sequence[float]] = None,
    target_minutes: Optional[float] = None,
) -> Optional[float]:
    """Std empirica; si hay minutos, usa el residual de una regresion simple."""
    vals = np.asarray([float(v) for v in values if v is not None and math.isfinite(float(v))], dtype=float)
    if vals.size < 2:
        return None
    if minutes is not None and len(minutes) == len(values):
        mins = np.asarray([float(m) for m in minutes if m is not None], dtype=float)
        if mins.size == vals.size and float(np.var(mins)) > 1e-9:
            slope, intercept = np.polyfit(mins, vals, 1)
            residuals = vals - (intercept + slope * mins)
            residual_std = float(np.std(residuals, ddof=1))
            # La proyeccion se hace con minutos desconocidos: incorporamos la
            # variabilidad de minutos para no subestimar la varianza real.
            minute_std = float(np.std(mins, ddof=1))
            total_std = math.sqrt(residual_std ** 2 + (float(slope) * minute_std) ** 2)
            if target_minutes and float(np.mean(mins)) > 0:
                ratio = max(0.75, min(1.35, float(target_minutes) / float(np.mean(mins))))
                total_std *= math.sqrt(ratio)
            return max(1e-6, total_std)
    return max(1e-6, float(np.std(vals, ddof=1)))


def estimate_stat_std(stat_key: str, mean_val: float) -> float:
    """Fallback sintetico (se mantiene por compatibilidad y para n<5)."""
    return max(SYNTHETIC_STD_FLOORS.get(stat_key, 2.5), float(mean_val) * SYNTHETIC_STD_RATIOS.get(stat_key, 0.35))


def _position_defaults(
    player_rows: Dict[str, Dict[str, Any]],
    raw_std: Dict[str, Dict[str, Any]],
) -> Dict[str, float]:
    buckets: Dict[str, List[float]] = {}
    for key, per_stat in raw_std.items():
        pos = player_rows.get(key, {}).get("position") or "SF"
        for stat, payload in per_stat.items():
            if payload.get("std") is not None:
                buckets.setdefault(f"{pos}:{stat}", []).append(float(payload["std"]))
    defaults: Dict[str, float] = {}
    all_stats = {s for per_stat in raw_std.values() for s in per_stat}
    for pos in ("PG", "SG", "SF", "PF", "C"):
        for stat in all_stats:
            vals = buckets.get(f"{pos}:{stat}")
            if vals:
                defaults[f"{pos}:{stat}"] = float(np.sqrt(np.mean(np.square(vals))))
    for stat in all_stats:
        vals = [p["std"] for per_stat in raw_std.values() for s, p in per_stat.items() if s == stat and p.get("std")]
        if vals:
            defaults[f"*:{stat}"] = float(np.sqrt(np.mean(np.square(vals))))
    return defaults


def build_player_std_snapshot(
    player_stats: Dict[str, Dict[str, Any]],
    positions: Optional[Dict[str, str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Calcula std empirica + shrinkage jerarquico por posicion."""
    raw: Dict[str, Dict[str, Any]] = {}
    for key, entry in player_stats.items():
        pos = (positions or {}).get(key) or entry.get("position") or "SF"
        entry["position"] = pos
        logs = entry.get("game_logs") or {}
        minutes = entry.get("minutes_logs") or []
        raw[key] = {}
        for stat in STAT_KEYS:
            values = logs.get(stat) or []
            n = len(values)
            std = conditional_std(values, minutes if len(minutes) == n else None, entry.get("min_season"))
            raw[key][stat] = {"std": std, "n": n}

    defaults = _position_defaults(player_stats, raw)
    snapshot: Dict[str, Dict[str, Any]] = {}

    for key, entry in player_stats.items():
        pos = entry.get("position") or "SF"
        per_stat: Dict[str, Dict[str, Any]] = {}
        for stat in STAT_KEYS:
            info = raw.get(key, {}).get(stat, {})
            n = int(info.get("n") or 0)
            std_player = info.get("std")
            fallback = estimate_stat_std(stat, entry.get("season", {}).get(stat, 0.0) or 0.0)
            if n >= config.MIN_GAME_LOGS and std_player:
                std_pos = defaults.get(f"{pos}:{stat}") or defaults.get(f"*:{stat}") or fallback
                w = n / (n + config.STD_SHRINK_K)
                std_shrunk = w * float(std_player) + (1.0 - w) * float(std_pos)
                source = "empirical_shrunk"
            else:
                std_shrunk = fallback
                source = "synthetic_fallback"
                logger.warning(
                    "[NBAStats] std sintetica para %s/%s (n=%s < %s)",
                    entry.get("player"),
                    stat,
                    n,
                    config.MIN_GAME_LOGS,
                )
            per_stat[stat] = {
                "std": round(max(0.5, float(std_shrunk)), 3),
                "n": n,
                "source": source,
                "std_player": round(float(std_player), 3) if std_player else None,
                "std_position": round(float(defaults.get(f"{pos}:{stat}", fallback)), 3),
            }
        snapshot[key] = {
            "player": entry.get("player"),
            "canonical_player": entry.get("canonical_player") or canonical_player(entry.get("player", "")),
            "player_id": entry.get("player_id"),
            "team": entry.get("team"),
            "position": pos,
            "stats": per_stat,
        }
    return snapshot


def get_stat_std(
    player_stats: Dict[str, Dict[str, Any]],
    player_key: str,
    stat_key: str,
    player_std: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[float, str, int]:
    """Devuelve (std, fuente, n) para un jugador/stat."""
    entry = player_stats.get(player_key, {})
    std_snap = (player_std or {}).get(player_key, {})
    info = (std_snap.get("stats") or {}).get(stat_key)
    if info and info.get("std"):
        return float(info["std"]), str(info.get("source") or "snapshot"), int(info.get("n") or 0)
    # Si el jugador no estaba en el snapshot, intentar std empirica directa.
    logs = entry.get("game_logs", {}).get(stat_key, [])
    std = conditional_std(logs, entry.get("minutes_logs") if len(entry.get("minutes_logs", [])) == len(logs) else None, entry.get("min_season"))
    if std:
        return float(std), "empirical_direct", len(logs)
    return estimate_stat_std(stat_key, entry.get("season", {}).get(stat_key, 0.0) or 0.0), "synthetic_fallback", 0


def resolve_player_entry(
    player_stats: Dict[str, Dict[str, Any]],
    raw_name: str,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Mapea un nombre de casa de apuestas a la clave canonica de stats."""
    if not raw_name:
        return None, None
    direct = normalize_name(raw_name)
    if direct in player_stats:
        return direct, player_stats[direct]
    matched = match_player(raw_name, list(player_stats.keys()), threshold=0.88)
    if matched:
        return matched, player_stats.get(matched)
    # Comparar contra el nombre de display (no solo la clave normalizada).
    matched = match_player(raw_name, [e.get("player", k) for k, e in player_stats.items()], threshold=0.88)
    if matched:
        key = normalize_name(str(matched))
        if key in player_stats:
            return key, player_stats[key]
    return None, None
