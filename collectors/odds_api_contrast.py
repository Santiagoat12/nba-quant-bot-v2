import logging
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
import requests

import config
from utils.teams import make_match_key, team_to_abbr

logger = logging.getLogger(__name__)


def _implied(odds: float) -> float:
    return 1.0 / odds if odds > 1.0 else 0.0


def fetch_odds_api_contrast(colombia_markets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Consulta The Odds API SOLO bajo demanda (/contraste) para contrastar
    las cuotas de Colombia (BetPlay, Rushbet, Stake, Betano) contra Pinnacle / sharp books.
    """
    if not config.ODDS_API_KEY:
        return {
            "ok": False,
            "error": "No hay ODDS_API_KEY configurada en .env (el bot sigue operando 100% gratis con la API propia).",
            "comparisons": [],
        }

    url = "https://api.the-odds-api.com/v4/sports/basketball_nba/odds"
    params = {
        "apiKey": config.ODDS_API_KEY,
        "regions": "eu,us",
        "markets": "h2h,spreads,totals",
        "oddsFormat": "decimal",
    }
    try:
        r = requests.get(url, params=params, timeout=15)
        if not r.ok:
            return {"ok": False, "error": "odds_api_http_error", "status": r.status_code, "comparisons": []}
        remaining = r.headers.get("x-requests-remaining", "?")
        events = r.json()
    except requests.RequestException as exc:
        return {"ok": False, "error": type(exc).__name__, "comparisons": []}
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__, "comparisons": []}

    # Indexar mejores cuotas de Colombia por (match_key, market, selection, line)
    co_best: Dict[Tuple[str, str, str, Optional[float]], Dict[str, Any]] = {}
    for m in colombia_markets:
        if m.get("is_live"):
            continue
        key = (m["match_key"], m["market"], m["selection"], m.get("line"))
        if key not in co_best or m["odds"] > co_best[key]["odds"]:
            co_best[key] = m

    comparisons: List[Dict[str, Any]] = []

    for ev in events:
        home_abbr = team_to_abbr(ev.get("home_team", ""))
        away_abbr = team_to_abbr(ev.get("away_team", ""))
        if not home_abbr or not away_abbr:
            continue
        mkey = make_match_key(home_abbr, away_abbr, ev.get("commence_time"))
        match_name = f"{ev.get('away_team')} @ {ev.get('home_team')}"

        # Recolectar cuotas sharp (Pinnacle prioritario, si no consenso US/EU)
        sharp_bucket: Dict[Tuple[str, str, Optional[float]], List[float]] = {}
        pinnacle_bucket: Dict[Tuple[str, str, Optional[float]], float] = {}

        for bm in ev.get("bookmakers", []):
            bkey = bm.get("key", "")
            for mk in bm.get("markets", []):
                mcode = mk.get("key")
                mapped_mkt = "moneyline" if mcode == "h2h" else ("spread" if mcode == "spreads" else ("total" if mcode == "totals" else ""))
                if not mapped_mkt:
                    continue
                for o in mk.get("outcomes", []):
                    price = float(o.get("price", 0.0))
                    if price <= 1.01:
                        continue
                    line = o.get("point")
                    if line is not None:
                        line = float(line)
                    if mapped_mkt in ("moneyline", "spread"):
                        sel = team_to_abbr(o.get("name", ""))
                    else:
                        sel = o.get("name", "").capitalize()
                    if not sel:
                        continue
                    skey = (mapped_mkt, sel, line)
                    sharp_bucket.setdefault(skey, []).append(price)
                    if bkey == "pinnacle":
                        pinnacle_bucket[skey] = price

        for (mkt, sel, line), odds_list in sharp_bucket.items():
            co_entry = co_best.get((mkey, mkt, sel, line))
            if not co_entry:
                continue
            ref_odds = pinnacle_bucket.get((mkt, sel, line), float(np.median(odds_list)))
            ref_source = "Pinnacle" if (mkt, sel, line) in pinnacle_bucket else f"Consenso ({len(odds_list)} books)"
            co_odds = float(co_entry["odds"])
            # Estimacion conservadora de prob real desde sharp (quitando ~2.5% vig de Pinnacle)
            fair_prob = min(0.92, _implied(ref_odds) * 0.975)
            ev_vs_sharp = (fair_prob * co_odds) - 1.0
            diff_pct = round(((co_odds / ref_odds) - 1.0) * 100, 2)

            if diff_pct >= 1.5 or ev_vs_sharp >= 0.01:
                comparisons.append({
                    "match_name": match_name,
                    "market": mkt,
                    "selection": f"{sel} {line:+.1f}" if (mkt == "spread" and line is not None) else (f"{sel} {line}" if line is not None else sel),
                    "co_book": co_entry["bookmaker"],
                    "co_odds": round(co_odds, 2),
                    "ref_source": ref_source,
                    "ref_odds": round(ref_odds, 2),
                    "diff_pct": diff_pct,
                    "ev_vs_sharp_pct": round(ev_vs_sharp * 100, 2),
                })

    comparisons.sort(key=lambda x: (-x["ev_vs_sharp_pct"], -x["diff_pct"]))
    return {
        "ok": True,
        "credits_remaining": remaining,
        "count": len(comparisons),
        "comparisons": comparisons[:12],
    }
