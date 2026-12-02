from collections import Counter
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
from scipy.stats import norm

import config
from collectors.nba_stats import LEAGUE_AVG_DEFRTG, LEAGUE_AVG_PACE, estimate_stat_std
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


def implied_prob(odds: float) -> float:
    return 1.0 / odds if odds > 1.0 else 0.0


def remove_vig_two_way(odds_a: float, odds_b: float) -> Tuple[float, float]:
    pa = implied_prob(odds_a)
    pb = implied_prob(odds_b)
    tot = pa + pb
    if tot <= 0:
        return 0.5, 0.5
    return pa / tot, pb / tot


def kelly_stake_cop(prob: float, odds: float, bankroll_cop: float, fraction: float = 0.25) -> int:
    b = odds - 1.0
    if b <= 0:
        return 0
    q = 1.0 - prob
    full_k = (b * prob - q) / b
    if full_k <= 0:
        return 0
    pct = min(full_k * fraction, config.MAX_STAKE_PCT)
    raw = bankroll_cop * pct
    rounded = int(round(raw / 100.0) * 100)
    return max(config.MIN_STAKE_COP, rounded)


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


def _mark_multi_player_options(picks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    counts = Counter(
        normalize_name(p.get("player", ""))
        for p in picks
        if p.get("kind") == "prop" and p.get("player")
    )
    for p in picks:
        if p.get("kind") == "prop" and p.get("player"):
            p["player_options_count"] = counts[normalize_name(p["player"])]
        else:
            p["player_options_count"] = 1
    return picks


def evaluate_player_props(
    props: List[Dict[str, Any]],
    player_stats: Dict[str, Dict[str, Any]],
    team_metrics: Dict[str, Dict[str, float]],
    injuries: Dict[str, Any],
    b2b_teams: List[str],
    bankroll_cop: float,
) -> List[Dict[str, Any]]:
    inj_by_player = injuries.get("by_player", {})
    inj_by_team = injuries.get("by_team", {})
    b2b_set = set(b2b_teams or [])

    grouped: Dict[Tuple[str, str, str, float], List[Dict[str, Any]]] = {}
    for p in props:
        if p.get("is_live"):
            continue
        key = (p["match_key"], normalize_name(p["player"]), p["market"], float(p["line"]))
        grouped.setdefault(key, []).append(p)

    picks: List[Dict[str, Any]] = []

    for (mkey, pnorm, stat_key, line), entries in grouped.items():
        inj_info = inj_by_player.get(pnorm)
        if inj_info and inj_info["status"].lower() in ("out", "doubtful"):
            continue

        novig_overs, novig_unders = [], []
        best_over = {"odds": 0.0, "book": ""}
        best_under = {"odds": 0.0, "book": ""}

        for e in entries:
            ov = e.get("over_odds")
            un = e.get("under_odds")
            if ov and ov > best_over["odds"]:
                best_over = {"odds": ov, "book": e["bookmaker"]}
            if un and un > best_under["odds"]:
                best_under = {"odds": un, "book": e["bookmaker"]}
            if ov and un:
                po, pu = remove_vig_two_way(ov, un)
                novig_overs.append(po)
                novig_unders.append(pu)

        if not novig_overs:
            continue

        p_mkt_over = float(np.mean(novig_overs))
        p_mkt_under = float(np.mean(novig_unders))

        pstat = player_stats.get(pnorm)
        if not pstat or pstat.get("gp", 0) < 4:
            continue

        s_val = pstat["season"].get(stat_key)
        l10_val = pstat.get("l10", {}).get(stat_key, s_val)
        l5_val = pstat.get("l5", {}).get(stat_key, l10_val)
        if s_val is None or s_val <= 0:
            continue

        # === v2.2 SHRINKAGE BAYESIANO POR PARTIDOS JUGADOS (corrige trampa tipo Ja Morant) ===
        gp_l10 = int(pstat.get("gp_l10") or 0)
        gp_l5 = int(pstat.get("gp_l5") or 0)
        # Escalar peso de L10 y L5 segun muestra real; el sobrante vuelve al promedio de temporada
        w_l10 = 0.40 * min(1.0, gp_l10 / 10.0) if gp_l10 > 0 else 0.0
        w_l5 = 0.25 * min(1.0, gp_l5 / 5.0) if gp_l5 > 0 else 0.0
        w_season = 1.0 - w_l10 - w_l5

        proj = (w_season * s_val) + (w_l10 * l10_val) + (w_l5 * l5_val)

        # Deteccion de regreso reciente / muestra baja
        is_low_sample = (gp_l5 <= 2) or (gp_l10 <= 4)
        warnings: List[str] = []
        if is_low_sample:
            warnings.append(f"Regreso/muestra baja ({gp_l5}/5 juegos recientes)")

        # Analisis de minutos (Temp / L10 / L5)
        min_s = float(pstat.get("min_season") or 0.0)
        min_l10 = float(pstat.get("min_l10") or min_s)
        min_l5 = float(pstat.get("min_l5") or min_l10)
        min_tag = ""
        if min_s > 0 and gp_l5 >= 3:
            if min_l5 < min_s * 0.85:
                proj *= max(0.82, min_l5 / min_s)
                min_tag = " 📉(bajando)"
            elif min_l5 > min_s * 1.12:
                min_tag = " 📈(en alza)"
        min_summary = f"Min: Temp {min_s:.1f} | L10 {min_l10:.1f} ({gp_l10}j) | L5 {min_l5:.1f} ({gp_l5}j){min_tag}"

        player_team = pstat.get("team", "")
        sample_e = entries[0]
        opp_team = (
            sample_e["away_abbr"]
            if player_team == sample_e["home_abbr"]
            else (sample_e["home_abbr"] if player_team == sample_e["away_abbr"] else "")
        )

        # Pace y Defensa rival
        rival_def_txt = ""
        if opp_team and opp_team in team_metrics:
            opp_pace = team_metrics[opp_team]["pace"]
            opp_def = team_metrics[opp_team]["def_rtg"]
            pace_factor = opp_pace / LEAGUE_AVG_PACE
            def_factor = opp_def / LEAGUE_AVG_DEFRTG
            adj = 1.0 + 0.5 * ((pace_factor * def_factor) - 1.0)
            proj *= adj
            if opp_def >= LEAGUE_AVG_DEFRTG + 2.5:
                rival_def_txt = f"Rival {opp_team} defensa floja ({opp_def:.1f})"
            elif opp_def <= LEAGUE_AVG_DEFRTG - 2.5:
                rival_def_txt = f"Rival {opp_team} defensa dura ({opp_def:.1f})"
            else:
                rival_def_txt = f"Rival {opp_team} defensa media ({opp_def:.1f})"

        # Back-to-Back (B2B)
        is_b2b = player_team in b2b_set
        opp_b2b = opp_team in b2b_set
        if is_b2b:
            proj *= 0.955
            b2b_summary = f"⚠️ {player_team} en B2B"
        elif opp_b2b:
            proj *= 1.025
            b2b_summary = f"✅ Descansado (Rival {opp_team} en B2B)"
        else:
            b2b_summary = "✅ Descansado (sin B2B)"

        # Lesiones del equipo
        team_outs = [
            x["player"]
            for x in inj_by_team.get(player_team, [])
            if x["status"].lower() == "out" and normalize_name(x["player"]) != pnorm
        ]
        if team_outs:
            bump = min(1.0 + 0.025 * len(team_outs), 1.075)
            proj *= bump
            injuries_summary = f"Bajas {player_team}: {', '.join(team_outs[:3])}"
        else:
            injuries_summary = f"Sin bajas OUT en {player_team or 'equipo'}"

        if inj_info and inj_info["status"].lower() == "questionable":
            injuries_summary = f"⚠️ Jugador QUESTIONABLE · {injuries_summary}"
            warnings.append("Jugador Questionable")

        std = estimate_stat_std(stat_key, proj)
        p_stat_over = float(1.0 - norm.cdf(line, loc=proj, scale=std))
        p_stat_under = 1.0 - p_stat_over

        # Si hay muestra baja, dar mas peso al mercado (75% mercado / 25% estadistica)
        w_mkt = 0.75 if is_low_sample else config.WEIGHT_MARKET
        w_st = 1.0 - w_mkt

        p_final_over = w_mkt * p_mkt_over + w_st * p_stat_over
        p_final_under = w_mkt * p_mkt_under + w_st * p_stat_under

        market_es = PROP_LABELS_ES.get(stat_key, stat_key)

        for side, p_final, p_mkt, p_st, best in [
            ("Más de", p_final_over, p_mkt_over, p_stat_over, best_over),
            ("Menos de", p_final_under, p_mkt_under, p_stat_under, best_under),
        ]:
            odds = best["odds"]
            if odds <= 1.05:
                continue
            raw_ev = (p_final * odds) - 1.0
            pick_warnings = list(warnings)

            # === v2.2 FILTRO ANTI-EXTREMOS (EV > 12% amortiguado + alerta de titularidad) ===
            if raw_ev > 0.12:
                # Amortiguar divergencia extrema hacia el mercado para evitar falsos positivos de rotacion
                p_final = 0.65 * p_mkt + 0.35 * p_final
                ev = (p_final * odds) - 1.0
                pick_warnings.append("EV alto: confirmar titularidad/rotación antes de apostar")
            else:
                ev = raw_ev

            tier = classify_tier(p_final, odds, ev)
            if not tier:
                continue

            # Si el jugador viene regresando (muestra baja), no entra a Tier A automaticamente
            if tier == "A" and is_low_sample:
                tier = "B"

            stake = kelly_stake_cop(
                p_final,
                odds,
                bankroll_cop,
                fraction=0.25 if tier == "A" else (0.18 if tier == "B" else 0.10),
            )
            if tier == "C":
                stake = min(stake, config.MIN_STAKE_COP)

            picks.append({
                "kind": "prop",
                "tier": tier,
                "match_key": mkey,
                "match_name": sample_e["match_name"],
                "bookmaker": best["book"],
                "market": market_es,
                "market_code": stat_key,
                "selection": f"{sample_e['player']} — {side} {line} {market_es}",
                "player": sample_e["player"],
                "team": player_team,
                "line": line,
                "odds": round(odds, 2),
                "implied_prob_pct": round(implied_prob(odds) * 100, 1),
                "market_prob_pct": round(p_mkt * 100, 1),
                "stats_prob_pct": round(p_st * 100, 1),
                "est_prob_pct": round(p_final * 100, 1),
                "ev_pct": round(ev * 100, 2),
                "projection": round(proj, 2),
                "avg_season": s_val,
                "avg_l10": l10_val,
                "avg_l5": l5_val,
                "gp_l10": gp_l10,
                "gp_l5": gp_l5,
                "min_summary": min_summary,
                "b2b_summary": b2b_summary,
                "injuries_summary": injuries_summary,
                "rival_def": rival_def_txt,
                "warnings": pick_warnings,
                "is_b2b": is_b2b,
                "opp_b2b": opp_b2b,
                "payout": _payout_summary(odds, stake),
            })

    return picks


def evaluate_game_markets(
    markets: List[Dict[str, Any]],
    team_metrics: Dict[str, Dict[str, float]],
    b2b_teams: List[str],
    injuries: Dict[str, Any],
    bankroll_cop: float,
) -> List[Dict[str, Any]]:
    b2b_set = set(b2b_teams or [])
    inj_by_team = injuries.get("by_team", {})

    grouped: Dict[Tuple[str, str, str, Optional[float]], List[Dict[str, Any]]] = {}
    for m in markets:
        if m.get("is_live"):
            continue
        key = (m["match_key"], m["market"], m["selection"], m.get("line"))
        grouped.setdefault(key, []).append(m)

    picks: List[Dict[str, Any]] = []

    for (mkey, mkt, sel, line), entries in grouped.items():
        provider_probs = [e["provider_prob"] for e in entries if e.get("provider_prob")]
        if len(entries) < 2 and not provider_probs:
            continue

        best_entry = max(entries, key=lambda x: x["odds"])
        best_odds = float(best_entry["odds"])
        all_odds = [float(e["odds"]) for e in entries]

        if provider_probs:
            p_mkt = float(np.mean(provider_probs))
        else:
            med_odds = float(np.median(all_odds))
            p_mkt = min(0.92, implied_prob(med_odds) * 0.96)

        p_adj = p_mkt
        home_abbr = best_entry["home_abbr"]
        away_abbr = best_entry["away_abbr"]
        b2b_summary = "✅ Sin B2B"
        injuries_summary = "Sin bajas clave reportadas"

        if mkt in ("moneyline", "spread") and sel in (home_abbr, away_abbr):
            opp = away_abbr if sel == home_abbr else home_abbr
            if sel in b2b_set and opp not in b2b_set:
                p_adj -= 0.030
                b2b_summary = f"⚠️ {sel} en B2B"
            elif opp in b2b_set and sel not in b2b_set:
                p_adj += 0.025
                b2b_summary = f"✅ {sel} descansado (Rival {opp} en B2B)"

            sel_outs = [x["player"] for x in inj_by_team.get(sel, []) if x["status"].lower() == "out"]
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

        stake = kelly_stake_cop(
            p_final,
            best_odds,
            bankroll_cop,
            fraction=0.25 if tier == "A" else (0.18 if tier == "B" else 0.10),
        )
        if tier == "C":
            stake = min(stake, config.MIN_STAKE_COP)

        mkt_names = {
            "moneyline": "Ganador (ML)",
            "spread": "Hándicap",
            "total": "Total Puntos",
            "team_total": "Total Equipo",
        }
        mkt_label = mkt_names.get(mkt, mkt)
        sel_text = f"{sel} {line:+.1f} ({mkt_label})" if (mkt == "spread" and line is not None) else (
            f"{sel} {line} ({mkt_label})" if line is not None else f"{sel} ({mkt_label})"
        )

        picks.append({
            "kind": "game",
            "tier": tier,
            "match_key": mkey,
            "match_name": best_entry["match_name"],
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
            "books_compared": len(set(e["bookmaker"] for e in entries)),
            "b2b_summary": b2b_summary,
            "injuries_summary": injuries_summary,
            "warnings": [],
            "is_b2b": (home_abbr in b2b_set) or (away_abbr in b2b_set),
            "payout": _payout_summary(best_odds, stake),
        })

    return picks


def build_safe_parlays(tier_a_picks: List[Dict[str, Any]], bankroll_cop: float) -> List[Dict[str, Any]]:
    parlays: List[Dict[str, Any]] = []
    by_book: Dict[str, List[Dict[str, Any]]] = {}
    for p in tier_a_picks:
        by_book.setdefault(p["bookmaker"], []).append(p)

    for book, plist in by_book.items():
        plist = sorted(plist, key=lambda x: (-x["est_prob_pct"], -x["ev_pct"]))[:10]
        for i in range(len(plist)):
            for j in range(i + 1, len(plist)):
                a, b = plist[i], plist[j]
                if a["match_key"] == b["match_key"]:
                    continue
                comb_odds = round(a["odds"] * b["odds"], 2)
                if comb_odds > config.MAX_PARLAY_ODDS:
                    continue
                comb_prob = (a["est_prob_pct"] / 100.0) * (b["est_prob_pct"] / 100.0)
                comb_ev = (comb_prob * comb_odds) - 1.0
                if comb_ev <= 0:
                    continue
                stake = min(config.MIN_STAKE_COP * 2, kelly_stake_cop(comb_prob, comb_odds, bankroll_cop, fraction=0.12))
                parlays.append({
                    "bookmaker": book,
                    "odds": comb_odds,
                    "est_prob_pct": round(comb_prob * 100, 1),
                    "ev_pct": round(comb_ev * 100, 2),
                    "legs": [
                        {"match": a["match_name"], "market": a["market"], "selection": a["selection"], "odds": a["odds"]},
                        {"match": b["match_name"], "market": b["market"], "selection": b["selection"], "odds": b["odds"]},
                    ],
                    "payout": _payout_summary(comb_odds, stake),
                })

    parlays.sort(key=lambda x: (-x["est_prob_pct"], -x["ev_pct"]))
    return parlays[:3]


def run_full_analysis(
    colombia_data: Dict[str, Any],
    player_stats: Dict[str, Dict[str, Any]],
    team_metrics: Dict[str, Dict[str, float]],
    injuries: Dict[str, Any],
    b2b_info: Dict[str, Any],
    bankroll_cop: float,
) -> Dict[str, Any]:
    b2b_teams = b2b_info.get("b2b_teams", [])

    prop_picks = evaluate_player_props(
        colombia_data.get("props", []),
        player_stats,
        team_metrics,
        injuries,
        b2b_teams,
        bankroll_cop,
    )
    game_picks = evaluate_game_markets(
        colombia_data.get("markets", []),
        team_metrics,
        b2b_teams,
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

    return {
        "summary": {
            "events_count": len(colombia_data.get("events", {})),
            "book_counts": colombia_data.get("book_counts", {}),
            "b2b_teams": b2b_teams,
            "tier_a_count": len(tier_a),
            "tier_b_count": len(tier_b),
            "tier_c_count": len(tier_c),
            "parlays_count": len(parlays),
            "bankroll_cop": bankroll_cop,
        },
        "tier_a": tier_a,
        "tier_b": tier_b,
        "tier_c": tier_c,
        "parlays": parlays,
    }
