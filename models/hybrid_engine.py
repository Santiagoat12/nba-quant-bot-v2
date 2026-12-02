"""Motor hibrido v3.2: distribuciones, shrinkage, lesiones contextuales y riesgo.

Puntos centrales del refactor:
- Probabilidad estadistica por distribucion (NB/Poisson/Normal truncada/CDF
  empirica), no ``norm.cdf`` para todo.
- Mezcla en log-odds con peso por mercado y liquidez.
- Bootstrap del edge (300 muestras) y ``needs_review`` cuando el edge no
  supera ``K_EDGE * SE(edge)``.
- Bump de lesiones por posicion/minutos/status, no +2.5% plano.
- Ajuste de matchup por posicion, localia y blowout risk.
- Kelly 10%/6%/3%, sin forzar stake minimo, y combinadas con penalizacion de
  correlacion.
"""

from __future__ import annotations

import math
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

import config
from collectors.nba_stats import (
    LEAGUE_AVG_DEFRTG,
    LEAGUE_AVG_PACE,
    get_stat_std,
    resolve_player_entry,
)
from models.distributions import over_under_probability, sample_projection
from models.funnel import Funnel
from utils.player_aliases import canonical_player, lookup_alias
from utils.teams import normalize_name

PROP_LABELS_ES = {
    "player_points": "Puntos",
    "player_rebounds": "Rebotes",
    "player_assists": "Asistencias",
    "player_threes": "Triples",
    "player_pra": "Puntos+Rebotes+Asistencias",
    "player_pr": "Puntos+Rebotes",
    "player_pa": "Puntos+Asistencias",
    "player_ra": "Rebotes+Asistencias",
}

INJURY_STATUS_WEIGHTS = {
    "OUT": 1.00,
    "DOUBTFUL": 0.65,
    "QUESTIONABLE": 0.35,
    "GTD": 0.20,
    "GAME TIME DECISION": 0.20,
    "DAY-TO-DAY": 0.35,
}

# Sensibilidad de cada prop a pace/defensa segun posicion.
POSITION_SENSITIVITY: Dict[str, Dict[str, float]] = {
    "player_points": {"PG": 0.95, "SG": 1.00, "SF": 1.00, "PF": 1.05, "C": 1.10},
    "player_rebounds": {"PG": 0.80, "SG": 0.85, "SF": 1.00, "PF": 1.15, "C": 1.30},
    "player_assists": {"PG": 1.25, "SG": 1.05, "SF": 0.95, "PF": 0.80, "C": 0.70},
    "player_threes": {"PG": 1.10, "SG": 1.15, "SF": 1.05, "PF": 0.90, "C": 0.70},
    "player_pra": {"PG": 1.05, "SG": 1.00, "SF": 1.00, "PF": 1.05, "C": 1.05},
    "player_pr": {"PG": 0.95, "SG": 0.95, "SF": 1.00, "PF": 1.08, "C": 1.15},
    "player_pa": {"PG": 1.10, "SG": 1.05, "SF": 0.98, "PF": 0.90, "C": 0.85},
    "player_ra": {"PG": 0.88, "SG": 0.90, "SF": 1.00, "PF": 1.12, "C": 1.22},
}


def implied_prob(odds: float) -> float:
    return 1.0 / odds if odds > 1.0 else 0.0


def remove_vig_two_way(odds_a: float, odds_b: float) -> Tuple[float, float]:
    pa = implied_prob(odds_a)
    pb = implied_prob(odds_b)
    tot = pa + pb
    if tot <= 0:
        return 0.5, 0.5
    return pa / tot, pb / tot


def _clip_prob(p: float) -> float:
    return max(1e-6, min(1.0 - 1e-6, float(p)))


def logit(p: float) -> float:
    p = _clip_prob(p)
    return math.log(p / (1.0 - p))


def sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def blend_log_odds(p_stat: float, p_market: float, w_stat: float) -> float:
    w = max(0.0, min(1.0, float(w_stat)))
    return sigmoid(w * logit(p_stat) + (1.0 - w) * logit(p_market))


def kelly_stake_cop(
    prob: float,
    odds: float,
    bankroll_cop: float,
    fraction: float = 0.10,
    max_stake_pct: Optional[float] = None,
) -> int:
    """Kelly fraccional. Devuelve 0 si el stake queda bajo MIN_STAKE_COP.

    v2.2 forzaba ``max(MIN_STAKE_COP, ...)``; eso convertia una apuesta
    marginal en una apuesta real. v3.2 no fuerza: si Kelly no alcanza el
    minimo operativo, no se apuesta.
    """
    b = float(odds) - 1.0
    if b <= 0 or bankroll_cop <= 0:
        return 0
    p = _clip_prob(prob)
    q = 1.0 - p
    full_k = (b * p - q) / b
    if full_k <= 0:
        return 0
    cap = config.MAX_STAKE_PCT if max_stake_pct is None else max_stake_pct
    pct = min(full_k * max(0.0, fraction), cap)
    raw = float(bankroll_cop) * pct
    if raw < config.MIN_STAKE_COP:
        return 0
    rounded = int(math.floor(raw / 100.0) * 100)
    if rounded < config.MIN_STAKE_COP:
        return 0
    return rounded


def classify_tier(prob: float, odds: float, ev: float) -> Optional[str]:
    if (
        prob >= config.TIER_A_MIN_PROB
        and config.TIER_A_MIN_ODDS <= odds <= config.TIER_A_MAX_ODDS
        and ev >= config.TIER_A_MIN_EV
    ):
        return "A"
    if (
        prob >= config.TIER_B_MIN_PROB
        and config.TIER_B_MIN_ODDS <= odds <= config.TIER_B_MAX_ODDS
        and ev >= config.TIER_B_MIN_EV
    ):
        return "B"
    if (
        prob >= config.TIER_C_MIN_PROB
        and config.TIER_C_MIN_ODDS <= odds <= config.TIER_C_MAX_ODDS
        and ev >= config.TIER_C_MIN_EV
    ):
        return "C"
    return None


def _payout_summary(odds: float, stake_cop: int) -> Dict[str, Any]:
    total_return = int(round(stake_cop * odds))
    net_profit = total_return - stake_cop
    return {
        "stake_cop": stake_cop,
        "return_cop": total_return,
        "profit_cop": net_profit,
        "per_1000_return": int(round(1000 * odds)),
        "per_1000_profit": int(round(1000 * (odds - 1.0))),
    }


def _canonical_key(name: str) -> str:
    canon = lookup_alias(name) or canonical_player(name)
    return normalize_name(canon)


def _mark_multi_player_options(picks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    counts = Counter(
        p.get("canonical_player") or _canonical_key(p.get("player", ""))
        for p in picks
        if p.get("kind") == "prop" and p.get("player")
    )
    for p in picks:
        if p.get("kind") == "prop" and p.get("player"):
            key = p.get("canonical_player") or _canonical_key(p["player"])
            p["player_options_count"] = counts[key]
        else:
            p["player_options_count"] = 1
    return picks


def _recent_projection(entry: Dict[str, Any], stat_key: str) -> Tuple[float, Dict[str, Any]]:
    """Combina temporada + tramo L10 sin L5 + L5, sin doble conteo.

    L5 esta dentro de L10. En vez de sumar pesos independientes, separamos
    los ultimos 10 en dos bloques disjuntos: ultimos 5 y los 5 anteriores.
    Los pesos usan minutos jugados, no solo partidos.
    """
    season = float(entry.get("season", {}).get(stat_key) or 0.0)
    l10 = float(entry.get("l10", {}).get(stat_key) or season)
    l5 = float(entry.get("l5", {}).get(stat_key) or l10)
    gp10 = int(entry.get("gp_l10") or 0)
    gp5 = int(entry.get("gp_l5") or 0)
    min_s = float(entry.get("min_season") or 0.0)
    min_l10 = float(entry.get("min_l10") or min_s)
    min_l5 = float(entry.get("min_l5") or min_l10)

    if gp10 > 5:
        # Bloque "5 anteriores" = (suma L10 - suma L5) / (gp10 - gp5)
        if gp10 == 10 and gp5 == 5:
            mid = (l10 * 10.0 - l5 * 5.0) / 5.0
        else:
            mid = (l10 * gp10 - l5 * gp5) / max(1, gp10 - gp5)
    elif gp10 > 0:
        mid = l10
    else:
        mid = season

    season_min_ratio = min(1.25, max(0.6, min_s / max(1.0, min_l10))) if min_l10 else 1.0
    minutes_l5_ratio = min(1.25, max(0.6, min_l5 / max(1.0, min_s))) if min_s else 1.0
    minutes_mid_ratio = min(1.25, max(0.6, min_l10 / max(1.0, min_s))) if min_s else 1.0

    w_l5 = 0.0
    w_mid = 0.0
    if gp5 > 0:
        w_l5 = min(0.35, 0.35 * min(1.0, gp5 / 5.0) * minutes_l5_ratio)
    if gp10 > 5:
        w_mid = min(0.40, 0.40 * min(1.0, gp10 / 10.0) * minutes_mid_ratio)
    w_season = max(0.20, 1.0 - w_l5 - w_mid)
    total = w_season + w_mid + w_l5
    w_season, w_mid, w_l5 = w_season / total, w_mid / total, w_l5 / total

    proj = w_season * season + w_mid * mid + w_l5 * l5
    # Ajuste suave por minutos recientes (si el rol cambio).
    if min_s > 0 and min_l5 > 0 and gp5 >= 3:
        proj *= max(0.88, min(1.12, 0.55 + 0.45 * (min_l5 / min_s)))
    details = {
        "w_season": round(w_season, 3),
        "w_mid": round(w_mid, 3),
        "w_l5": round(w_l5, 3),
        "season_min_ratio": round(season_min_ratio, 3),
    }
    return max(0.0, proj), details


def _injury_lookup(injuries: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    lookup: Dict[str, Dict[str, Any]] = {}
    for key, rec in (injuries.get("by_player") or {}).items():
        lookup[normalize_name(key)] = rec
        lookup[_canonical_key(rec.get("player") or key)] = rec
    return lookup


def _status_weight(status: str) -> float:
    return INJURY_STATUS_WEIGHTS.get((status or "").strip().upper(), 0.0)


def compute_injury_bump(
    player_pos: str,
    injured_players: Sequence[Dict[str, Any]],
    player_minutes: float,
) -> Dict[str, Any]:
    """Minutos/uso liberados por bajas, repartidos por posicion.

    Solo cuenta OUT/DOUBTFUL/QUESTIONABLE/GTD con pesos distintos. Un base
    no absorbe los minutos de un pívot; si no hay reemplazo natural, el
    reparto es parcial (0.15) para no inventar usage.
    """
    pos = (player_pos or "SF").upper()
    guard = {"PG", "SG"}
    big = {"PF", "C"}
    freed = 0.0
    contributors: List[Dict[str, Any]] = []

    for inj in injured_players or []:
        if str(inj.get("status") or "").upper() == "OUT":
            continue
        weight = _status_weight(str(inj.get("status") or ""))
        if weight <= 0:
            continue
        inj_pos = (inj.get("position") or "").upper()
        if inj_pos == pos:
            share = 1.0
        elif (inj_pos in guard and pos in guard) or (inj_pos in big and pos in big):
            share = 0.30
        else:
            share = 0.10
        minutes = max(0.0, float(inj.get("minutes") or inj.get("min_season") or 0.0))
        contribution = minutes * weight * share
        freed += contribution
        if contribution > 0:
            contributors.append(
                {
                    "player": inj.get("player"),
                    "status": inj.get("status"),
                    "position": inj_pos,
                    "minutes": round(minutes, 1),
                    "share": share,
                    "weighted_minutes": round(contribution, 2),
                }
            )

    base_minutes = max(8.0, float(player_minutes or 0.0))
    bump = 1.0 + min(config.MAX_INJURY_BUMP, 0.45 * freed / base_minutes)
    return {
        "bump": round(bump, 4),
        "freed_minutes": round(freed, 2),
        "contributors": contributors,
    }


def compute_matchup_adjustment(
    stat_key: str,
    player_pos: str,
    pace_opp: float,
    def_opp: float,
    is_home: bool,
    spread: float = 0.0,
) -> Dict[str, Any]:
    """Ajuste por pace/defensa/posicion/localia/blowout.

    ``def_opp`` es DEF_RATING del rival: mas alto = peor defensa = mas
    produccion. El signo se aplica explicitamente para evitar el bug de v2.2.
    """
    pos = (player_pos or "SF").upper()
    sens = POSITION_SENSITIVITY.get(stat_key, {}).get(pos, 1.0)
    pace = float(pace_opp or LEAGUE_AVG_PACE)
    defense = float(def_opp or LEAGUE_AVG_DEFRTG)

    pace_factor = 1.0 + 0.45 * ((pace / LEAGUE_AVG_PACE) - 1.0) * sens
    # def_opp alto => factor > 1 (mas puntos/rebotes/asistencias).
    def_factor = 1.0 + 0.38 * ((defense / LEAGUE_AVG_DEFRTG) - 1.0) * sens
    home_factor = 1.0 + (0.008 if is_home else -0.008) * (1.0 if stat_key != "player_rebounds" else 0.5)

    # Blowout risk: si el spread es enorme, los titulares pueden descansar.
    blowout_factor = 1.0
    if abs(float(spread or 0.0)) > 8.0:
        excess = abs(float(spread)) - 8.0
        blowout_factor = 1.0 - min(0.07, 0.007 * excess)
        if stat_key in ("player_assists", "player_threes"):
            blowout_factor -= 0.005
        blowout_factor = max(0.90, blowout_factor)

    multiplier = pace_factor * def_factor * home_factor * blowout_factor
    multiplier = max(0.82, min(1.20, multiplier))
    return {
        "multiplier": round(multiplier, 4),
        "pace_factor": round(pace_factor, 4),
        "def_factor": round(def_factor, 4),
        "home_factor": round(home_factor, 4),
        "blowout_factor": round(blowout_factor, 4),
        "is_home": bool(is_home),
        "spread": round(float(spread or 0.0), 2),
        "sensitivity": sens,
    }


def _stat_weight(stat_key: str, n_books: int, is_low_sample: bool) -> float:
    base = config.MARKET_STAT_WEIGHTS.get(stat_key, config.WEIGHT_STATS)
    w = base - config.LIQUIDITY_STAT_PENALTY * max(0, min(5, int(n_books or 1)) - 1)
    if is_low_sample:
        w = min(w, config.LOW_SAMPLE_MAX_STAT_WEIGHT)
    return max(config.MIN_STAT_WEIGHT, min(config.MAX_STAT_WEIGHT, w))


def bootstrap_edge(
    stat_key: str,
    projection: float,
    std: float,
    line: float,
    p_market: float,
    w_stat: float,
    odds: float,
    n_eff: float,
    *,
    samples: Optional[Sequence[float]] = None,
    n_boot: int = config.BOOTSTRAP_SAMPLES,
    seed: int = config.BOOTSTRAP_SEED,
) -> Dict[str, Any]:
    """Bootstrap de la proyeccion para estimar SE(edge) y decision de revision."""
    rng = np.random.default_rng(seed)
    edges: List[float] = []
    probs: List[float] = []
    for _ in range(max(30, int(n_boot))):
        proj_b = sample_projection(projection, std, n_eff, rng)
        dist = over_under_probability(stat_key, proj_b, std, line, samples=samples)
        p_final = blend_log_odds(dist["p_over"], p_market, w_stat)
        probs.append(p_final)
        edges.append(p_final * odds - 1.0)
    arr = np.asarray(edges, dtype=float)
    probs_arr = np.asarray(probs, dtype=float)
    se = float(np.std(arr, ddof=1)) if arr.size > 1 else 0.0
    return {
        "edge_mean": float(np.mean(arr)) if arr.size else 0.0,
        "edge_se": se,
        "edge_p05": float(np.percentile(arr, 5)) if arr.size else 0.0,
        "edge_p95": float(np.percentile(arr, 95)) if arr.size else 0.0,
        "prob_mean": float(np.mean(probs_arr)) if probs_arr.size else 0.0,
        "samples": int(arr.size),
    }


def _risk_remaining(
    risk_context: Optional[Dict[str, Any]],
    player_key: str,
    market_key: str,
) -> Optional[float]:
    """Exposicion disponible para una pick, o None si no hay contexto."""
    if not risk_context:
        return None
    current = float(risk_context.get("current_cop") or 0.0)
    pending = float(risk_context.get("pending_cop") or 0.0)
    equity = max(1.0, current + pending)
    daily_used = float(risk_context.get("daily_exposure_cop") or 0.0)
    player_map = risk_context.get("player_exposure") or {}
    market_map = risk_context.get("market_exposure") or {}
    daily_limit = equity * config.MAX_DAILY_EXPOSURE_PCT
    player_limit = equity * config.MAX_PLAYER_EXPOSURE_PCT
    market_limit = equity * config.MAX_MARKET_EXPOSURE_PCT
    remaining = min(
        max(0.0, daily_limit - daily_used),
        max(0.0, player_limit - float(player_map.get(player_key, 0.0) or 0.0)),
        max(0.0, market_limit - float(market_map.get(market_key, 0.0) or 0.0)),
    )
    return max(0.0, remaining)


def _consume_risk(
    risk_context: Optional[Dict[str, Any]],
    player_key: str,
    market_key: str,
    stake: float,
) -> None:
    """Acumula el stake aceptado para que el siguiente pick vea menos cupo."""
    if not risk_context:
        return
    risk_context["daily_exposure_cop"] = float(risk_context.get("daily_exposure_cop") or 0.0) + stake
    player_map = risk_context.get("player_exposure")
    if isinstance(player_map, dict):
        player_map[player_key] = float(player_map.get(player_key, 0.0) or 0.0) + stake
    market_map = risk_context.get("market_exposure")
    if isinstance(market_map, dict):
        market_map[market_key] = float(market_map.get(market_key, 0.0) or 0.0) + stake


def _cap_stake_by_risk(stake: int, remaining: Optional[float]) -> int:
    if remaining is None:
        return stake
    if remaining < config.MIN_STAKE_COP:
        return 0
    cap = int(math.floor(remaining / 100.0) * 100)
    if cap < config.MIN_STAKE_COP:
        return 0
    return min(stake, cap)


def evaluate_player_props(
    props: List[Dict[str, Any]],
    player_stats: Dict[str, Dict[str, Any]],
    team_metrics: Dict[str, Dict[str, float]],
    injuries: Dict[str, Any],
    b2b_info: Any,
    bankroll_cop: float,
    player_std: Optional[Dict[str, Dict[str, Any]]] = None,
    diagnostics: Optional[Any] = None,
    risk_context: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    funnel: Funnel = diagnostics if isinstance(diagnostics, Funnel) else Funnel()
    inj_by_player = _injury_lookup(injuries or {})
    inj_by_team = (injuries or {}).get("by_team", {})
    if isinstance(b2b_info, dict):
        b2b_set = set(b2b_info.get("b2b_teams", []))
        b2b_types = b2b_info.get("team_b2b_type", {})
        b2b_by_date = b2b_info.get("team_b2b_by_date", {})
    else:
        b2b_set = set(b2b_info or [])
        b2b_types = {}
        b2b_by_date = {}

    # Agrupamos por linea canonica. Los book-level entries se conservan para
    # calcular la mejor cuota y el consenso sin margen.
    groups: Dict[Tuple[str, str, str, float], Dict[str, Any]] = {}
    for p in props:
        raw_key = (
            p.get("match_key", ""),
            normalize_name(p.get("player", "")),
            p.get("market", ""),
            float(p.get("line") or 0.0),
        )
        funnel.capture(raw_key, p.get("bookmaker", "?"))
        if p.get("is_live"):
            funnel.live_skipped += 1
            funnel.reject(raw_key, "live")
            continue
        matched_key, _entry = resolve_player_entry(player_stats, p.get("player", ""))
        if not matched_key:
            funnel.reject(raw_key, "no_stats_match")
            funnel.add_unmatched(p.get("player", ""), p.get("bookmaker", "?"))
            continue
        funnel.mark("matched", raw_key)
        group_key = (p.get("match_key", ""), matched_key, p.get("market", ""), float(p.get("line") or 0.0))
        group = groups.setdefault(group_key, {"entries": [], "keys": set()})
        group["entries"].append(p)
        group["keys"].add(raw_key)

    picks: List[Dict[str, Any]] = []

    for (mkey, pnorm, stat_key, line), group in groups.items():
        keys = group["keys"]
        entries = group["entries"]
        sample_e = entries[0]
        pstat = player_stats.get(pnorm)
        if not pstat or not pstat.get("season", {}).get(stat_key):
            for key in keys:
                funnel.reject(key, "no_player_stat")
            continue

        inj_info = inj_by_player.get(pnorm) or inj_by_player.get(_canonical_key(sample_e.get("player", "")))
        status = (inj_info or {}).get("status", "").upper()
        if status in ("OUT", "DOUBTFUL"):
            for key in keys:
                funnel.reject(key, "player_out")
            continue

        logs = pstat.get("game_logs", {}).get(stat_key) or []
        if len(logs) < config.MIN_GAME_LOGS:
            for key in keys:
                funnel.reject(key, "insufficient_game_logs")
            continue
        for key in keys:
            funnel.mark("game_logs", key)

        novig_overs, novig_unders = [], []
        over_implied: List[float] = []
        best_over = {"odds": 0.0, "book": ""}
        best_under = {"odds": 0.0, "book": ""}
        for e in entries:
            ov = e.get("over_odds")
            un = e.get("under_odds")
            if ov and ov > best_over["odds"]:
                best_over = {"odds": float(ov), "book": e.get("bookmaker", "")}
            if un and un > best_under["odds"]:
                best_under = {"odds": float(un), "book": e.get("bookmaker", "")}
            if ov:
                over_implied.append(implied_prob(float(ov)))
            if ov and un:
                po, pu = remove_vig_two_way(float(ov), float(un))
                novig_overs.append(po)
                novig_unders.append(pu)
        one_sided = False
        if not novig_overs:
            if not config.ALLOW_ONE_SIDED_PROPS or not over_implied:
                for key in keys:
                    funnel.reject(key, "no_two_way_market")
                continue
            # Kambi hoy publica props de umbral solo con outcome Yes. Usamos
            # la cuota implicita de esa cara; no inventamos un under.
            one_sided = True
            raw_implied = float(np.mean(over_implied))
            # 1/cuota incluye margen. Descontamos un margen conservador para
            # no sobreestimar el EV de una sola cara.
            p_mkt_over = max(0.03, min(0.97, raw_implied * (1.0 - config.ONE_SIDED_MARGIN)))
            p_mkt_under = 0.0
        else:
            p_mkt_over = float(np.mean(novig_overs))
            p_mkt_under = float(np.mean(novig_unders))
        n_books = len({e.get("bookmaker") for e in entries if e.get("bookmaker")})

        proj, blend_info = _recent_projection(pstat, stat_key)
        if proj <= 0:
            for key in keys:
                funnel.reject(key, "projection_zero")
            continue
        base_proj = proj
        for key in keys:
            funnel.mark("projection", key)

        gp_l10 = int(pstat.get("gp_l10") or 0)
        gp_l5 = int(pstat.get("gp_l5") or 0)
        is_low_sample = (0 < gp_l5 <= 2) or (0 < gp_l10 <= 4) or (gp_l10 == 0 and pstat.get("gp", 0) < 8)
        warnings: List[str] = []
        if is_low_sample:
            warnings.append(f"Regreso/muestra baja ({gp_l5}/5, {gp_l10}/10 juegos recientes)")

        min_s = float(pstat.get("min_season") or 0.0)
        min_l10 = float(pstat.get("min_l10") or min_s)
        min_l5 = float(pstat.get("min_l5") or min_l10)
        min_tag = ""
        if min_s > 0 and gp_l5 >= 3 and min_l5 < min_s * 0.85:
            min_tag = " 📉(bajando)"
        elif min_s > 0 and gp_l5 >= 3 and min_l5 > min_s * 1.12:
            min_tag = " 📈(en alza)"
        min_summary = f"Min: Temp {min_s:.1f} | L10 {min_l10:.1f} ({gp_l10}j) | L5 {min_l5:.1f} ({gp_l5}j){min_tag}"

        player_team = pstat.get("team", "")
        opp_team = ""
        is_home = False
        spread = 0.0
        if player_team and player_team == sample_e.get("home_abbr"):
            opp_team = sample_e.get("away_abbr", "")
            is_home = True
        elif player_team and player_team == sample_e.get("away_abbr"):
            opp_team = sample_e.get("home_abbr", "")
        if player_team not in (sample_e.get("home_abbr"), sample_e.get("away_abbr")):
            for key in keys:
                funnel.reject(key, "team_mismatch")
            continue
        spread = float(sample_e.get("spread") or sample_e.get("home_spread") or 0.0)

        # Lesiones contextuales: minutos liberados repartidos por posicion.
        player_pos = pstat.get("position") or (player_std or {}).get(pnorm, {}).get("position") or "SF"
        injured_teammates = [
            x
            for x in inj_by_team.get(player_team, [])
            if _canonical_key(x.get("player", "")) != pnorm
            and _status_weight(x.get("status", "")) > 0
            and str(x.get("status", "")).upper() != "OUT"
        ]
        injury_bump = compute_injury_bump(player_pos, injured_teammates, min_l5 or min_s)
        if injury_bump["bump"] != 1.0:
            proj *= injury_bump["bump"]
            injuries_summary = (
                f"Bajas {player_team}: "
                + ", ".join(
                    f"{c['player']} ({c['status']})" for c in injury_bump["contributors"][:3]
                )
            )
        else:
            injuries_summary = f"Sin bajas relevantes en {player_team or 'equipo'}"

        if status in ("QUESTIONABLE", "GTD", "GAME TIME DECISION", "DAY-TO-DAY"):
            injuries_summary = f"⚠️ Jugador {status} · {injuries_summary}"
            warnings.append(f"Jugador {status}")

        matchup = {"multiplier": 1.0}
        rival_def_txt = ""
        if opp_team and opp_team in team_metrics:
            opp_pace = team_metrics[opp_team].get("pace", LEAGUE_AVG_PACE)
            opp_def = team_metrics[opp_team].get("def_rtg", LEAGUE_AVG_DEFRTG)
            matchup = compute_matchup_adjustment(stat_key, player_pos, opp_pace, opp_def, is_home, spread)
            proj *= matchup["multiplier"]
            if opp_def >= LEAGUE_AVG_DEFRTG + 2.5:
                rival_def_txt = f"Rival {opp_team} defensa floja ({opp_def:.1f})"
            elif opp_def <= LEAGUE_AVG_DEFRTG - 2.5:
                rival_def_txt = f"Rival {opp_team} defensa dura ({opp_def:.1f})"
            else:
                rival_def_txt = f"Rival {opp_team} defensa media ({opp_def:.1f})"

        self_b2b_type = b2b_types.get(player_team, "b2b" if player_team in b2b_set else "none")
        opp_b2b_type = b2b_types.get(opp_team, "b2b" if opp_team in b2b_set else "none")
        date_key = str(mkey).rsplit("_", 1)[-1]
        date_types = b2b_by_date.get(date_key)
        if date_types:
            self_b2b_type = date_types.get(player_team, self_b2b_type)
            opp_b2b_type = date_types.get(opp_team, opp_b2b_type)
        if self_b2b_type == "b2b":
            proj *= 0.955
            b2b_summary = f"⚠️ {player_team} en B2B"
        elif self_b2b_type == "3in4":
            proj *= 0.975
            b2b_summary = f"⚠️ {player_team} en 3 de 4"
        elif opp_b2b_type == "b2b":
            proj *= 1.025
            b2b_summary = f"✅ Descansado (Rival {opp_team} en B2B)"
        else:
            b2b_summary = "✅ Descansado (sin B2B)"

        # Tope global: ningun combo de lesiones+matchup+B2B puede mover la
        # proyeccion mas de +/- MAX_TOTAL_ADJUSTMENT.
        total_adjustment = proj / max(base_proj, 1e-6)
        cap_low = 1.0 - config.MAX_TOTAL_ADJUSTMENT
        cap_high = 1.0 + config.MAX_TOTAL_ADJUSTMENT
        capped = False
        raw_adjustment = total_adjustment
        if total_adjustment < cap_low or total_adjustment > cap_high:
            proj = base_proj * max(cap_low, min(cap_high, total_adjustment))
            capped = True
            warnings.append(
                f"Ajuste total limitado a {config.MAX_TOTAL_ADJUSTMENT:.0%} "
                f"(bruto {(total_adjustment - 1.0) * 100:+.1f}%)"
            )
            total_adjustment = proj / max(base_proj, 1e-6)

        if proj <= 0:
            for key in keys:
                funnel.reject(key, "projection_zero")
            continue

        std, std_source, std_n = get_stat_std(player_stats, pnorm, stat_key, player_std)
        samples = pstat.get("game_logs", {}).get(stat_key)
        dist = over_under_probability(stat_key, proj, std, line, samples=samples)
        p_stat_over, p_stat_under = dist["p_over"], dist["p_under"]

        w_stat = _stat_weight(stat_key, max(1, n_books), is_low_sample)
        market_es = PROP_LABELS_ES.get(stat_key, stat_key)
        n_eff = max(3.0, min(float(std_n or gp_l10 or 5), 30.0))
        line_label = str(sample_e.get("line_label") or f"{line:g}")
        if one_sided:
            warnings.append("Mercado one-sided: solo hay cuota para una cara (Kambi Yes)")

        candidates: List[Dict[str, Any]] = []
        for side, p_stat, p_mkt, best in [
            ("Más de", p_stat_over, p_mkt_over, best_over),
            ("Menos de", p_stat_under, p_mkt_under, best_under),
        ]:
            odds = float(best.get("odds") or 0.0)
            if odds <= 1.05:
                continue
            p_final = blend_log_odds(p_stat, p_mkt, w_stat)
            ev = (p_final * odds) - 1.0
            tier = classify_tier(p_final, odds, ev)
            if not tier:
                continue
            forced_review = False
            if one_sided:
                # Una sola cara no tiene no-vig real: solo Tier C y revision.
                if not (
                    p_final >= config.TIER_C_MIN_PROB
                    and config.TIER_C_MIN_ODDS <= odds <= config.TIER_C_MAX_ODDS
                    and ev >= config.TIER_C_MIN_EV
                ):
                    continue
                tier = "C"
                forced_review = True
            if tier == "A" and is_low_sample:
                tier = "B"
            boot = bootstrap_edge(
                stat_key,
                proj,
                std,
                line,
                p_mkt,
                w_stat,
                odds,
                n_eff,
                samples=samples,
            )
            se_edge = boot["edge_se"]
            needs_review = forced_review or bool(ev < config.K_EDGE * se_edge)
            if needs_review and tier == "A":
                tier = "B"
            candidates.append(
                {
                    "side": side,
                    "p_stat": p_stat,
                    "p_mkt": p_mkt,
                    "best": best,
                    "odds": odds,
                    "p_final": p_final,
                    "ev": ev,
                    "boot": boot,
                    "se_edge": se_edge,
                    "needs_review": needs_review,
                    "tier": tier,
                }
            )

        if not candidates:
            for key in keys:
                funnel.reject(key, "no_tier")
            continue
        if max(c["ev"] for c in candidates) <= 0:
            for key in keys:
                funnel.reject(key, "edge_non_positive")
            continue
        for key in keys:
            funnel.mark("edge_positive", key)
        if any(c["ev"] > config.K_EDGE * c["se_edge"] for c in candidates):
            for key in keys:
                funnel.mark("edge_significant", key)
        for key in keys:
            funnel.mark("tier", key)

        accepted = 0
        risk_reason = ""
        for cand in candidates:
            tier = cand["tier"]
            fraction = config.KELLY_FRACTIONS.get(tier, 0.03)
            stake = kelly_stake_cop(cand["p_final"], cand["odds"], bankroll_cop, fraction=fraction)
            if stake <= 0:
                risk_reason = risk_reason or "kelly_below_min"
                continue
            remaining = _risk_remaining(risk_context, pnorm, stat_key)
            stake = _cap_stake_by_risk(stake, remaining)
            if stake <= 0:
                risk_reason = risk_reason or ("exposure_limit" if remaining is not None else "kelly_below_min")
                continue

            accepted += 1
            odds = cand["odds"]
            p_stat = cand["p_stat"]
            p_mkt = cand["p_mkt"]
            p_final = cand["p_final"]
            ev = cand["ev"]
            boot = cand["boot"]
            se_edge = cand["se_edge"]
            needs_review = cand["needs_review"]
            pick_warnings = list(warnings)
            if needs_review:
                pick_warnings.append(
                    f"Edge dentro del ruido (EV {ev*100:.1f}% < {config.K_EDGE:.1f}×SE {se_edge*100:.1f}%)"
                )
                funnel.needs_review += 1
            if ev > 0.12:
                pick_warnings.append("EV alto: confirmar titularidad/rotación antes de apostar")

            picks.append(
                {
                    "kind": "prop",
                    "tier": tier,
                    "match_key": mkey,
                    "match_name": sample_e.get("match_name", ""),
                    "start_time": sample_e.get("start_time", ""),
                    "bookmaker": cand["best"]["book"],
                    "market": market_es,
                    "market_code": stat_key,
                    "selection": f"{sample_e['player']} — {cand['side']} {line_label} {market_es}",
                    "player": sample_e["player"],
                    "canonical_player": canonical_player(sample_e["player"]),
                    "player_id": pstat.get("player_id"),
                    "team": player_team,
                    "position": player_pos,
                    "line": line,
                    "line_label": line_label,
                    "market_style": "one_sided" if one_sided else "two_way",
                    "one_sided_margin": config.ONE_SIDED_MARGIN if one_sided else 0.0,
                    "odds": round(odds, 2),
                    "implied_prob_pct": round(implied_prob(odds) * 100, 1),
                    "market_prob_pct": round(p_mkt * 100, 1),
                    "stats_prob_pct": round(p_stat * 100, 1),
                    "est_prob_pct": round(p_final * 100, 1),
                    "ev_pct": round(ev * 100, 2),
                    "edge_pct": round(ev * 100, 2),
                    "edge_se_pct": round(se_edge * 100, 2),
                    "edge_p05_pct": round(boot["edge_p05"] * 100, 2),
                    "edge_p95_pct": round(boot["edge_p95"] * 100, 2),
                    "needs_review": needs_review,
                    "projection": round(proj, 2),
                    "avg_season": round(float(pstat.get("season", {}).get(stat_key, 0.0)), 2),
                    "avg_l10": round(float(pstat.get("l10", {}).get(stat_key, 0.0)), 2),
                    "avg_l5": round(float(pstat.get("l5", {}).get(stat_key, 0.0)), 2),
                    "gp_l10": gp_l10,
                    "gp_l5": gp_l5,
                    "min_summary": min_summary,
                    "b2b_summary": b2b_summary,
                    "b2b_type": self_b2b_type,
                    "injuries_summary": injuries_summary,
                    "rival_def": rival_def_txt,
                    "warnings": pick_warnings,
                    "is_b2b": self_b2b_type == "b2b",
                    "opp_b2b": opp_b2b_type == "b2b",
                    "is_home": is_home,
                    "opponent": opp_team,
                    "spread": spread,
                    "std": round(std, 2),
                    "std_source": std_source,
                    "std_n": std_n,
                    "distribution": dist.get("family"),
                    "push_prob_pct": round(float(dist.get("p_push") or 0.0) * 100, 2),
                    "stat_weight": round(w_stat, 3),
                    "blend": blend_info,
                    "injury_bump_pct": round((injury_bump["bump"] - 1.0) * 100, 2),
                    "matchup_adj_pct": round((matchup.get("multiplier", 1.0) - 1.0) * 100, 2),
                    "total_adjustment_pct": round((total_adjustment - 1.0) * 100, 2),
                    "raw_adjustment_pct": round((raw_adjustment - 1.0) * 100, 2),
                    "adjustment_capped": capped,
                    "payout": _payout_summary(odds, stake),
                }
            )
            _consume_risk(risk_context, pnorm, stat_key, stake)

        if accepted:
            for key in keys:
                funnel.mark("risk", key)
                funnel.mark("final", key)
        else:
            for key in keys:
                funnel.reject(key, risk_reason or "kelly_below_min")

    return picks


def evaluate_game_markets(
    markets: List[Dict[str, Any]],
    team_metrics: Dict[str, Dict[str, float]],
    b2b_info: Any,
    injuries: Dict[str, Any],
    bankroll_cop: float,
) -> List[Dict[str, Any]]:
    if not config.ENABLE_GAME_PICKS:
        return []
    if isinstance(b2b_info, dict):
        b2b_set = set(b2b_info.get("b2b_teams", []))
        b2b_types = b2b_info.get("team_b2b_type", {})
        b2b_by_date = b2b_info.get("team_b2b_by_date", {})
    else:
        b2b_set = set(b2b_info or [])
        b2b_types = {}
        b2b_by_date = {}
    inj_by_team = (injuries or {}).get("by_team", {})

    grouped: Dict[Tuple[str, str, str, Optional[float]], List[Dict[str, Any]]] = {}
    for m in markets:
        if m.get("is_live"):
            continue
        key = (m["match_key"], m["market"], m["selection"], m.get("line"))
        grouped.setdefault(key, []).append(m)

    picks: List[Dict[str, Any]] = []
    for (mkey, mkt, sel, line), entries in grouped.items():
        provider_probs = [float(e["provider_prob"]) for e in entries if e.get("provider_prob")]
        if len(entries) < 2 and not provider_probs:
            continue

        best_entry = max(entries, key=lambda x: float(x["odds"]))
        best_odds = float(best_entry["odds"])
        all_odds = [float(e["odds"]) for e in entries]
        p_mkt = float(np.mean(provider_probs)) if provider_probs else min(0.92, implied_prob(float(np.median(all_odds))) * 0.96)
        p_adj = p_mkt
        home_abbr = best_entry.get("home_abbr", "")
        away_abbr = best_entry.get("away_abbr", "")
        b2b_summary = "✅ Sin B2B"
        injuries_summary = "Sin bajas clave reportadas"

        if mkt in ("moneyline", "spread") and sel in (home_abbr, away_abbr):
            opp = away_abbr if sel == home_abbr else home_abbr
            date_types = b2b_by_date.get(str(mkey).rsplit("_", 1)[-1], b2b_types)
            sel_type = date_types.get(sel, "b2b" if sel in b2b_set else "none")
            opp_type = date_types.get(opp, "b2b" if opp in b2b_set else "none")
            if sel_type == "b2b":
                p_adj -= 0.030
                b2b_summary = f"⚠️ {sel} en B2B"
            elif sel_type == "3in4":
                p_adj -= 0.015
                b2b_summary = f"⚠️ {sel} en 3 de 4"
            elif opp_type == "b2b":
                p_adj += 0.025
                b2b_summary = f"✅ {sel} descansado (Rival {opp} en B2B)"
            sel_outs = [x["player"] for x in inj_by_team.get(sel, []) if str(x.get("status", "")).upper() == "OUT"]
            if sel_outs:
                injuries_summary = f"Bajas {sel}: {', '.join(sel_outs[:3])}"
        elif mkt == "total":
            b2b_both = (home_abbr in b2b_set) + (away_abbr in b2b_set)
            if b2b_both >= 1:
                if sel == "Under":
                    p_adj += 0.015 * b2b_both
                else:
                    p_adj -= 0.015 * b2b_both
                b2b_summary = f"⚠️ {b2b_both} equipo(s) en B2B"

        p_final = max(0.05, min(0.92, p_adj))
        ev = (p_final * best_odds) - 1.0
        tier = classify_tier(p_final, best_odds, ev)
        if not tier:
            continue
        stake = kelly_stake_cop(p_final, best_odds, bankroll_cop, fraction=config.KELLY_FRACTIONS.get(tier, 0.03))
        if stake <= 0:
            continue

        mkt_names = {
            "moneyline": "Ganador (ML)",
            "spread": "Hándicap",
            "total": "Total Puntos",
            "team_total": "Total Equipo",
        }
        mkt_label = mkt_names.get(mkt, mkt)
        if mkt == "spread" and line is not None:
            sel_text = f"{sel} {float(line):+.1f} ({mkt_label})"
        elif line is not None:
            sel_text = f"{sel} {line} ({mkt_label})"
        else:
            sel_text = f"{sel} ({mkt_label})"

        picks.append(
            {
                "kind": "game",
                "tier": tier,
                "match_key": mkey,
                "match_name": best_entry["match_name"],
                "start_time": best_entry.get("start_time", ""),
                "bookmaker": best_entry["bookmaker"],
                "market": mkt_label,
                "market_code": mkt,
                "selection": sel_text,
                "line": line,
                "odds": round(best_odds, 2),
                "implied_prob_pct": round(implied_prob(best_odds) * 100, 1),
                "market_prob_pct": round(p_mkt * 100, 1),
                "stats_prob_pct": round(p_final * 100, 1),
                "est_prob_pct": round(p_final * 100, 1),
                "ev_pct": round(ev * 100, 2),
                "needs_review": False,
                "books_compared": len({e["bookmaker"] for e in entries}),
                "b2b_summary": b2b_summary,
                "injuries_summary": injuries_summary,
                "warnings": [],
                "is_b2b": (home_abbr in b2b_set) or (away_abbr in b2b_set),
                "payout": _payout_summary(best_odds, stake),
            }
        )

    return picks


def _pick_player_key(pick: Dict[str, Any]) -> str:
    if pick.get("canonical_player"):
        return normalize_name(pick["canonical_player"])
    return _canonical_key(pick.get("player", ""))


def build_safe_parlays(tier_a_picks: List[Dict[str, Any]], bankroll_cop: float) -> List[Dict[str, Any]]:
    """Combinadas solo Tier A, mismo libro, sin jugador repetido.

    v2.2 asumia independencia total. v3.2 aplica un castigo de correlacion a
    la probabilidad conjunta y bloquea el mismo jugador en ambas piernas.
    """
    parlays: List[Dict[str, Any]] = []
    by_book: Dict[str, List[Dict[str, Any]]] = {}
    for p in tier_a_picks:
        by_book.setdefault(p["bookmaker"], []).append(p)

    for book, plist in by_book.items():
        plist = sorted(plist, key=lambda x: (-x["est_prob_pct"], -x["ev_pct"]))[:12]
        for i in range(len(plist)):
            for j in range(i + 1, len(plist)):
                a, b = plist[i], plist[j]
                if a["match_key"] == b["match_key"]:
                    continue
                if _pick_player_key(a) == _pick_player_key(b) and a.get("kind") == "prop" and b.get("kind") == "prop":
                    continue
                comb_odds = round(float(a["odds"]) * float(b["odds"]), 2)
                if comb_odds > config.MAX_PARLAY_ODDS:
                    continue
                raw_prob = (a["est_prob_pct"] / 100.0) * (b["est_prob_pct"] / 100.0)
                comb_prob = raw_prob * config.PARLAY_CORRELATION_PENALTY
                comb_ev = (comb_prob * comb_odds) - 1.0
                if comb_ev <= 0:
                    continue
                stake = kelly_stake_cop(comb_prob, comb_odds, bankroll_cop, fraction=0.03)
                if stake <= 0:
                    continue
                parlays.append(
                    {
                        "bookmaker": book,
                        "odds": comb_odds,
                        "est_prob_pct": round(comb_prob * 100, 1),
                        "raw_independent_prob_pct": round(raw_prob * 100, 1),
                        "correlation_penalty": config.PARLAY_CORRELATION_PENALTY,
                        "ev_pct": round(comb_ev * 100, 2),
                        "legs": [
                            {"match": a["match_name"], "match_key": a.get("match_key"), "start_time": a.get("start_time"), "market": a["market"], "selection": a["selection"], "odds": a["odds"]},
                            {"match": b["match_name"], "match_key": b.get("match_key"), "start_time": b.get("start_time"), "market": b["market"], "selection": b["selection"], "odds": b["odds"]},
                        ],
                        "payout": _payout_summary(comb_odds, stake),
                    }
                )

    parlays.sort(key=lambda x: (-x["est_prob_pct"], -x["ev_pct"]))
    return parlays[:3]


def run_full_analysis(
    colombia_data: Dict[str, Any],
    player_stats: Dict[str, Dict[str, Any]],
    team_metrics: Dict[str, Dict[str, float]],
    injuries: Dict[str, Any],
    b2b_info: Dict[str, Any],
    bankroll_cop: float,
    player_std: Optional[Dict[str, Dict[str, Any]]] = None,
    risk_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    funnel = Funnel()
    started = time.perf_counter()
    prop_picks = evaluate_player_props(
        colombia_data.get("props", []),
        player_stats,
        team_metrics,
        injuries,
        b2b_info,
        bankroll_cop,
        player_std=player_std,
        diagnostics=funnel,
        risk_context=risk_context,
    )
    game_picks = evaluate_game_markets(
        colombia_data.get("markets", []),
        team_metrics,
        b2b_info,
        injuries,
        bankroll_cop,
    )

    all_picks = prop_picks + game_picks
    tier_a = _mark_multi_player_options(
        sorted([p for p in all_picks if p["tier"] == "A"], key=lambda x: (-x["est_prob_pct"], -x["ev_pct"]))[:12]
    )
    tier_b = _mark_multi_player_options(
        sorted([p for p in all_picks if p["tier"] == "B"], key=lambda x: (-x["ev_pct"], -x["est_prob_pct"]))[:12]
    )
    tier_c = _mark_multi_player_options(
        sorted([p for p in all_picks if p["tier"] == "C"], key=lambda x: (-x["ev_pct"], -x["odds"]))[:8]
    )
    parlays = build_safe_parlays(tier_a, bankroll_cop)
    funnel_data = funnel.as_dict()
    scraper_data = colombia_data.get("scraper_stats", {}) or {}
    scraper_total: Dict[str, Any] = {
        "label": "Props descartados en scraper",
        "prop_betoffers": 0,
        "props": 0,
        "one_sided": 0,
        "live_props": 0,
        "discarded": 0,
        "reasons": {},
    }
    for book_stats in scraper_data.values():
        if not isinstance(book_stats, dict):
            continue
        for key in ("prop_betoffers", "props", "one_sided", "live_props"):
            scraper_total[key] += int(book_stats.get(key, 0) or 0)
        for reason, count in (book_stats.get("reasons") or {}).items():
            scraper_total["reasons"][reason] = int(scraper_total["reasons"].get(reason, 0)) + int(count)
            scraper_total["discarded"] += int(count)
    scraper_total["reasons"] = dict(sorted(scraper_total["reasons"].items(), key=lambda kv: -kv[1]))
    funnel_data["scraper"] = scraper_data
    funnel_data["scraper_stage"] = scraper_total

    return {
        "summary": {
            "version": config.VERSION,
            "events_count": len(colombia_data.get("events", {})),
            "book_counts": colombia_data.get("book_counts", {}),
            "b2b_teams": b2b_info.get("b2b_teams", []) if isinstance(b2b_info, dict) else list(b2b_info or []),
            "tier_a_count": len(tier_a),
            "tier_b_count": len(tier_b),
            "tier_c_count": len(tier_c),
            "parlays_count": len(parlays),
            "bankroll_cop": bankroll_cop,
            "needs_review_count": sum(1 for p in all_picks if p.get("needs_review")),
            "risk_context": risk_context or {},
            "min_stake_cop": config.MIN_STAKE_COP,
            "k_edge": config.K_EDGE,
            "bootstrap_samples": config.BOOTSTRAP_SAMPLES,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            "funnel": funnel_data,
            "unmatched_players": funnel_data["unmatched_players"],
            "scraper": scraper_data,
            "scraper_stage": scraper_total,
        },
        "funnel": funnel_data,
        "unmatched_players": funnel_data["unmatched_players"],
        "tier_a": tier_a,
        "tier_b": tier_b,
        "tier_c": tier_c,
        "parlays": parlays,
    }
