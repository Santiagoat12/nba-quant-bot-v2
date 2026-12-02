import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Tuple
from curl_cffi import requests

from utils.teams import NBA_TEAMS, make_match_key, parse_match_teams, team_to_abbr

logger = logging.getLogger(__name__)

KAMBI_OPERATORS = {
    "Rushbet": ("rsico", "https://www.rushbet.co/"),
    "BetPlay": ("betplay", "https://betplay.com.co/"),
}

KAMBI_PROP_LABELS = {
    "points scored by the player - including overtime": "player_points",
    "rebounds by the player - including overtime": "player_rebounds",
    "assists by the player - including overtime": "player_assists",
    "3-point field goals made by the player - including overtime": "player_threes",
    "points, rebounds & assists by the player - including overtime": "player_pra",
    "points & rebounds by the player - including overtime": "player_pr",
    "points & assists by the player - including overtime": "player_pa",
    "rebounds & assists by the player - including overtime": "player_ra",
}


def _safe_float(val, default=None):
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def fetch_kambi_operator(book_name: str, include_props: bool = True, max_prop_events: int = 12) -> Dict[str, Any]:
    operator_id, referer = KAMBI_OPERATORS[book_name]
    list_url = (
        f"https://us.offering-api.kambicdn.com/offering/v2018/{operator_id}"
        "/listView/basketball/nba/all/all/matches.json"
        "?channel_id=3&client_id=200&lang=es_ES&market=CO&useCombined=true"
    )
    markets: List[Dict[str, Any]] = []
    props: List[Dict[str, Any]] = []
    events_meta: Dict[str, Dict[str, Any]] = {}

    try:
        r = requests.get(list_url, headers={"Referer": referer}, impersonate="chrome", timeout=15)
        if not r.ok:
            logger.warning("[%s] listView status %s", book_name, r.status_code)
            return {"events": events_meta, "markets": markets, "props": props}
        data = r.json()
    except Exception as exc:
        logger.warning("[%s] error listView: %s", book_name, exc)
        return {"events": events_meta, "markets": markets, "props": props}

    event_ids_for_props: List[Tuple[int, str]] = []

    for item in data.get("events", []):
        ev = item.get("event", {})
        ev_id = ev.get("id")
        ev_name = ev.get("name", "")
        home_raw = ev.get("homeName", "")
        away_raw = ev.get("awayName", "")
        if not home_raw or not away_raw:
            home_raw, away_raw = parse_match_teams(ev_name)

        home_abbr = team_to_abbr(home_raw)
        away_abbr = team_to_abbr(away_raw)
        if not home_abbr or not away_abbr:
            continue

        mkey = make_match_key(home_abbr, away_abbr)
        state = ev.get("state", "NOT_STARTED")
        start = ev.get("start", "")

        events_meta[mkey] = {
            "match_key": mkey,
            "match_name": f"{away_raw} @ {home_raw}",
            "home_team": home_raw,
            "away_team": away_raw,
            "home_abbr": home_abbr,
            "away_abbr": away_abbr,
            "start_time": start,
            "is_live": state == "STARTED",
        }

        for bo in item.get("betOffers", []):
            _parse_kambi_betoffer(bo, book_name, mkey, events_meta[mkey], markets, props)

        if include_props and ev_id:
            event_ids_for_props.append((ev_id, mkey))

    if include_props and event_ids_for_props:
        event_ids_for_props.sort(key=lambda x: events_meta[x[1]]["is_live"])
        subset = event_ids_for_props[:max_prop_events]

        def _fetch_detail(ev_tuple):
            ev_id, mkey = ev_tuple
            detail_url = (
                f"https://us.offering-api.kambicdn.com/offering/v2018/{operator_id}"
                f"/betoffer/event/{ev_id}.json?lang=es_ES&market=CO&client_id=200&channel_id=3&ncid=1"
            )
            local_m, local_p = [], []
            try:
                rd = requests.get(detail_url, headers={"Referer": referer}, impersonate="chrome", timeout=15)
                if rd.ok:
                    for bo in rd.json().get("betOffers", []):
                        _parse_kambi_betoffer(bo, book_name, mkey, events_meta[mkey], local_m, local_p)
            except Exception as exc:
                logger.debug("[%s] detail %s error: %s", book_name, ev_id, exc)
            return local_m, local_p

        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = [ex.submit(_fetch_detail, t) for t in subset]
            for f in as_completed(futs):
                lm, lp = f.result()
                markets.extend(lm)
                props.extend(lp)

    return {"events": events_meta, "markets": markets, "props": props}


def _parse_kambi_betoffer(
    bo: Dict[str, Any],
    book_name: str,
    mkey: str,
    ev_info: Dict[str, Any],
    markets_out: List[Dict[str, Any]],
    props_out: List[Dict[str, Any]],
):
    crit = bo.get("criterion", {})
    eng = (crit.get("englishLabel") or "").strip()
    eng_low = eng.lower()
    outcomes = bo.get("outcomes", [])
    if not outcomes:
        return

    if eng_low in KAMBI_PROP_LABELS:
        stat_key = KAMBI_PROP_LABELS[eng_low]
        grouped: Dict[Tuple[str, float], Dict[str, Any]] = {}
        for o in outcomes:
            if o.get("status") != "OPEN":
                continue
            player = (o.get("participant") or "").strip()
            raw_line = o.get("line")
            raw_odds = o.get("odds")
            otype = o.get("type", "")
            if not player or raw_line is None or not raw_odds:
                continue
            line = round(raw_line / 1000.0, 2)
            odds = round(raw_odds / 1000.0, 3)
            key = (player, line)
            rec = grouped.setdefault(key, {
                "match_key": mkey,
                "match_name": ev_info["match_name"],
                "home_abbr": ev_info["home_abbr"],
                "away_abbr": ev_info["away_abbr"],
                "is_live": ev_info["is_live"],
                "bookmaker": book_name,
                "player": player,
                "market": stat_key,
                "line": line,
                "over_odds": None,
                "under_odds": None,
            })
            if otype == "OT_OVER":
                rec["over_odds"] = odds
            elif otype == "OT_UNDER":
                rec["under_odds"] = odds
        for rec in grouped.values():
            if rec["over_odds"] or rec["under_odds"]:
                props_out.append(rec)
        return

    if eng_low == "moneyline - including overtime":
        for o in outcomes:
            if o.get("status") != "OPEN" or not o.get("odds"):
                continue
            team = o.get("participant") or o.get("label") or ""
            abbr = team_to_abbr(team)
            if not abbr:
                continue
            markets_out.append({
                "match_key": mkey,
                "match_name": ev_info["match_name"],
                "home_abbr": ev_info["home_abbr"],
                "away_abbr": ev_info["away_abbr"],
                "is_live": ev_info["is_live"],
                "bookmaker": book_name,
                "market": "moneyline",
                "selection": abbr,
                "line": None,
                "odds": round(o["odds"] / 1000.0, 3),
                "provider_prob": None,
            })
        return

    if eng_low == "point spread - including overtime":
        for o in outcomes:
            if o.get("status") != "OPEN" or not o.get("odds") or o.get("line") is None:
                continue
            team = o.get("participant") or o.get("label") or ""
            abbr = team_to_abbr(team)
            if not abbr:
                continue
            line = round(o["line"] / 1000.0, 2)
            markets_out.append({
                "match_key": mkey,
                "match_name": ev_info["match_name"],
                "home_abbr": ev_info["home_abbr"],
                "away_abbr": ev_info["away_abbr"],
                "is_live": ev_info["is_live"],
                "bookmaker": book_name,
                "market": "spread",
                "selection": abbr,
                "line": line,
                "odds": round(o["odds"] / 1000.0, 3),
                "provider_prob": None,
            })
        return

    if eng_low == "total points - including overtime":
        for o in outcomes:
            if o.get("status") != "OPEN" or not o.get("odds") or o.get("line") is None:
                continue
            otype = o.get("type", "")
            side = "Over" if otype == "OT_OVER" else ("Under" if otype == "OT_UNDER" else "")
            if not side:
                continue
            line = round(o["line"] / 1000.0, 2)
            markets_out.append({
                "match_key": mkey,
                "match_name": ev_info["match_name"],
                "home_abbr": ev_info["home_abbr"],
                "away_abbr": ev_info["away_abbr"],
                "is_live": ev_info["is_live"],
                "bookmaker": book_name,
                "market": "total",
                "selection": side,
                "line": line,
                "odds": round(o["odds"] / 1000.0, 3),
                "provider_prob": None,
            })


def fetch_stake_co(max_events: int = 12) -> Dict[str, Any]:
    markets: List[Dict[str, Any]] = []
    events_meta: Dict[str, Dict[str, Any]] = {}

    try:
        r = requests.get(
            "https://stake.com.co/en/sports/basketball/usa/nba",
            impersonate="chrome",
            timeout=15,
        )
        if not r.ok:
            return {"events": events_meta, "markets": markets, "props": []}
        html_list = r.text.replace('\\"', '"')
    except Exception as exc:
        logger.warning("[Stake] list error: %s", exc)
        return {"events": events_meta, "markets": markets, "props": []}

    slugs = sorted(set(re.findall(r'/en/sports/basketball/usa/nba/([^\s"\'<>]+)', html_list)))
    slugs = [s for s in slugs if "-" in s][:max_events]

    def _fetch_stake_event(slug: str):
        local_markets: List[Dict[str, Any]] = []
        ev_info = None
        try:
            rs = requests.get(
                f"https://stake.com.co/en/sports/basketball/usa/nba/{slug}",
                impersonate="chrome",
                timeout=15,
            )
            if not rs.ok:
                return None, []
            scripts = [s for s in re.findall(r"<script[^>]*>(.*?)</script>", rs.text, re.S) if len(s) > 30000]
            if not scripts:
                return None, []
            blob = "\n".join(scripts).replace('\\"', '"')

            clean_slug = re.sub(r"^\d+-", "", slug).replace("-", " ")
            matched_abbrs = []
            seen_abbrs = set()
            for full_name, abbr in sorted(NBA_TEAMS.items(), key=lambda x: -len(x[0])):
                if full_name in clean_slug and abbr not in seen_abbrs:
                    seen_abbrs.add(abbr)
                    matched_abbrs.append((clean_slug.index(full_name), abbr, full_name.title()))
            matched_abbrs.sort(key=lambda x: x[0])
            if len(matched_abbrs) < 2:
                return None, []

            team1_abbr, team1_name = matched_abbrs[0][1], matched_abbrs[0][2]
            team2_abbr, team2_name = matched_abbrs[1][1], matched_abbrs[1][2]
            mkey = make_match_key(team1_abbr, team2_abbr)
            ev_info = {
                "match_key": mkey,
                "match_name": f"{team1_name} - {team2_name}",
                "home_team": team1_name,
                "away_team": team2_name,
                "home_abbr": team1_abbr,
                "away_abbr": team2_abbr,
                "start_time": "",
                "is_live": '"status":"live"' in blob.lower(),
            }

            for m in re.finditer(
                r'"__typename":"SportMarket"[^}]*?"name":"([^"]+)"[^{}]*?"outcomes":(\[[^\]]+\])',
                blob,
            ):
                mkt_name = m.group(1)
                try:
                    outcomes = json.loads(m.group(2))
                except Exception:
                    continue

                mkt_low = mkt_name.lower()
                for o in outcomes:
                    if not o.get("active") or not o.get("playable"):
                        continue
                    odds = _safe_float(o.get("odds"))
                    prob = _safe_float(o.get("probabilities"))
                    oname = (o.get("name") or "").strip()
                    if not odds or odds <= 1.01:
                        continue

                    if mkt_low == "winner (incl. overtime)":
                        abbr = team_to_abbr(oname)
                        if abbr:
                            local_markets.append({
                                "match_key": mkey,
                                "match_name": ev_info["match_name"],
                                "home_abbr": team1_abbr,
                                "away_abbr": team2_abbr,
                                "is_live": ev_info["is_live"],
                                "bookmaker": "Stake",
                                "market": "moneyline",
                                "selection": abbr,
                                "line": None,
                                "odds": round(odds, 3),
                                "provider_prob": round(prob, 4) if prob else None,
                            })
                    elif mkt_low == "handicap (incl. overtime)":
                        hm = re.search(r"(.+?)\s*\(([+-]?\d+(?:\.\d+)?)\)", oname)
                        if hm:
                            abbr = team_to_abbr(hm.group(1))
                            line = _safe_float(hm.group(2))
                            if abbr and line is not None:
                                local_markets.append({
                                    "match_key": mkey,
                                    "match_name": ev_info["match_name"],
                                    "home_abbr": team1_abbr,
                                    "away_abbr": team2_abbr,
                                    "is_live": ev_info["is_live"],
                                    "bookmaker": "Stake",
                                    "market": "spread",
                                    "selection": abbr,
                                    "line": line,
                                    "odds": round(odds, 3),
                                    "provider_prob": round(prob, 4) if prob else None,
                                })
                    elif mkt_low == "total (incl. overtime)":
                        tm = re.search(r"^(Over|Under)\s+(\d+(?:\.\d+)?)$", oname, re.I)
                        if tm:
                            side = tm.group(1).capitalize()
                            line = _safe_float(tm.group(2))
                            if line is not None:
                                local_markets.append({
                                    "match_key": mkey,
                                    "match_name": ev_info["match_name"],
                                    "home_abbr": team1_abbr,
                                    "away_abbr": team2_abbr,
                                    "is_live": ev_info["is_live"],
                                    "bookmaker": "Stake",
                                    "market": "total",
                                    "selection": side,
                                    "line": line,
                                    "odds": round(odds, 3),
                                    "provider_prob": round(prob, 4) if prob else None,
                                })
                    elif mkt_low.endswith("total (incl. overtime)") and mkt_low != "total (incl. overtime)":
                        team_part = mkt_name.rsplit("Total", 1)[0].strip()
                        abbr = team_to_abbr(team_part)
                        tm = re.search(r"^(Over|Under)\s+(\d+(?:\.\d+)?)$", oname, re.I)
                        if abbr and tm:
                            side = tm.group(1).capitalize()
                            line = _safe_float(tm.group(2))
                            if line is not None:
                                local_markets.append({
                                    "match_key": mkey,
                                    "match_name": ev_info["match_name"],
                                    "home_abbr": team1_abbr,
                                    "away_abbr": team2_abbr,
                                    "is_live": ev_info["is_live"],
                                    "bookmaker": "Stake",
                                    "market": "team_total",
                                    "selection": f"{abbr} {side}",
                                    "line": line,
                                    "odds": round(odds, 3),
                                    "provider_prob": round(prob, 4) if prob else None,
                                })
        except Exception as exc:
            logger.debug("[Stake] event %s error: %s", slug, exc)
        return ev_info, local_markets

    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = [ex.submit(_fetch_stake_event, s) for s in slugs]
        for f in as_completed(futs):
            ev_info, lm = f.result()
            if ev_info:
                events_meta[ev_info["match_key"]] = ev_info
            markets.extend(lm)

    return {"events": events_meta, "markets": markets, "props": []}


def fetch_betano_co() -> Dict[str, Any]:
    url = "https://www.betano.co/api/sports/BASK/hot/trending/leagues/441g/events?req=la,s,stnf,c,mb"
    markets: List[Dict[str, Any]] = []
    events_meta: Dict[str, Dict[str, Any]] = {}

    try:
        r = requests.get(
            url,
            headers={"Referer": "https://www.betano.co/sport/baloncesto/"},
            impersonate="chrome",
            timeout=15,
        )
        if not r.ok:
            return {"events": events_meta, "markets": markets, "props": []}
        events = r.json().get("data", {}).get("events", [])
    except Exception as exc:
        logger.warning("[Betano] error: %s", exc)
        return {"events": events_meta, "markets": markets, "props": []}

    for ev in events:
        participants = ev.get("participants", [])
        if len(participants) >= 2:
            home_raw = participants[0].get("name", "")
            away_raw = participants[1].get("name", "")
        else:
            home_raw, away_raw = parse_match_teams(ev.get("name", ""))

        home_abbr = team_to_abbr(home_raw)
        away_abbr = team_to_abbr(away_raw)
        if not home_abbr or not away_abbr:
            continue

        mkey = make_match_key(home_abbr, away_abbr)
        is_live = bool(ev.get("liveNow")) or "/live/" in (ev.get("url") or "")
        events_meta[mkey] = {
            "match_key": mkey,
            "match_name": f"{home_raw} - {away_raw}",
            "home_team": home_raw,
            "away_team": away_raw,
            "home_abbr": home_abbr,
            "away_abbr": away_abbr,
            "start_time": str(ev.get("startTime", "")),
            "is_live": is_live,
        }

        for mkt in ev.get("markets", []):
            mtype = (mkt.get("type") or "").upper()
            mname = (mkt.get("name") or "").lower()
            handicap = _safe_float(mkt.get("handicap"))
            for sel in mkt.get("selections", []):
                price = _safe_float(sel.get("price"))
                sname = (sel.get("name") or "").strip()
                if not price or price <= 1.01:
                    continue

                if mtype in ("H2H", "BASKH2H", "ML") or "ganador" in mname:
                    abbr = team_to_abbr(sname) or (home_abbr if sname == "1" else (away_abbr if sname == "2" else ""))
                    if abbr:
                        markets.append({
                            "match_key": mkey,
                            "match_name": events_meta[mkey]["match_name"],
                            "home_abbr": home_abbr,
                            "away_abbr": away_abbr,
                            "is_live": is_live,
                            "bookmaker": "Betano",
                            "market": "moneyline",
                            "selection": abbr,
                            "line": None,
                            "odds": round(price, 3),
                            "provider_prob": None,
                        })
                elif "hándicap" in mname or "handicap" in mname or mtype in ("HACP", "BASKHACP"):
                    hm = re.search(r"([+-]?\d+(?:\.\d+)?)", sname)
                    line = _safe_float(hm.group(1)) if hm else handicap
                    abbr = team_to_abbr(sname)
                    if not abbr:
                        if sname.startswith("1"):
                            abbr = home_abbr
                        elif sname.startswith("2"):
                            abbr = away_abbr
                    if abbr and line is not None:
                        markets.append({
                            "match_key": mkey,
                            "match_name": events_meta[mkey]["match_name"],
                            "home_abbr": home_abbr,
                            "away_abbr": away_abbr,
                            "is_live": is_live,
                            "bookmaker": "Betano",
                            "market": "spread",
                            "selection": abbr,
                            "line": line,
                            "odds": round(price, 3),
                            "provider_prob": None,
                        })
                elif "total" in mname or mtype in ("OVER", "BASKOU", "POINTS"):
                    side = "Over" if ("más" in sname.lower() or "over" in sname.lower()) else (
                        "Under" if ("menos" in sname.lower() or "under" in sname.lower()) else ""
                    )
                    hm = re.search(r"(\d+(?:\.\d+)?)", sname)
                    line = _safe_float(hm.group(1)) if hm else handicap
                    if side and line is not None:
                        markets.append({
                            "match_key": mkey,
                            "match_name": events_meta[mkey]["match_name"],
                            "home_abbr": home_abbr,
                            "away_abbr": away_abbr,
                            "is_live": is_live,
                            "bookmaker": "Betano",
                            "market": "total",
                            "selection": side,
                            "line": line,
                            "odds": round(price, 3),
                            "provider_prob": None,
                        })

    return {"events": events_meta, "markets": markets, "props": []}


def fetch_all_colombia(include_props: bool = True) -> Dict[str, Any]:
    all_events: Dict[str, Dict[str, Any]] = {}
    all_markets: List[Dict[str, Any]] = []
    all_props: List[Dict[str, Any]] = []
    book_counts: Dict[str, int] = {}

    tasks = {
        "Rushbet": lambda: fetch_kambi_operator("Rushbet", include_props=include_props),
        "BetPlay": lambda: fetch_kambi_operator("BetPlay", include_props=include_props),
        "Stake": lambda: fetch_stake_co(),
        "Betano": lambda: fetch_betano_co(),
    }

    with ThreadPoolExecutor(max_workers=4) as ex:
        fut_map = {ex.submit(fn): name for name, fn in tasks.items()}
        for fut in as_completed(fut_map):
            name = fut_map[fut]
            try:
                res = fut.result()
                for mk, ev in res.get("events", {}).items():
                    if mk not in all_events:
                        all_events[mk] = ev
                ms = res.get("markets", [])
                ps = res.get("props", [])
                all_markets.extend(ms)
                all_props.extend(ps)
                book_counts[name] = len(ms) + len(ps)
            except Exception as exc:
                logger.error("[%s] fallo en colector: %s", name, exc)
                book_counts[name] = 0

    return {
        "events": all_events,
        "markets": all_markets,
        "props": all_props,
        "book_counts": book_counts,
    }
