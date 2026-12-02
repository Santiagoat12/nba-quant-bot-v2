"""Scrapers de casas de apuestas colombianas (v3.2).

Mejoras principales:
- Rate limiting global + reintentos con backoff/jitter en todas las casas.
- Kambi: max 3 hilos, validacion de frescura (<30s), logging de fallos.
- Stake: intento de endpoints JSON internos, normalizacion de probabilidad
  desde la cuota, muestra de HTML en fallo y parser testeable.
- Betano: agenda completa (no hot/trending), health-check y logging detallado.
- ``make_match_key`` incluye fecha.
- ``get_best_available_line`` y construccion de closing lines.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import config
from utils.player_aliases import canonical_player
from utils.rate_limiter import ScraperError, http_get, http_get_json
from utils.teams import (
    NBA_TEAMS,
    make_match_key,
    normalize_date,
    normalize_name,
    parse_match_teams,
    team_to_abbr,
)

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
    "three-point field goals made by the player - including overtime": "player_threes",
    "points, rebounds & assists by the player - including overtime": "player_pra",
    "points & rebounds by the player - including overtime": "player_pr",
    "points & assists by the player - including overtime": "player_pa",
    "rebounds & assists by the player - including overtime": "player_ra",
}

# Kambi cambio el formato de player props: ahora el umbral viene en el
# criterion ("10+ Points Scored By The Player...") y los outcomes son
# Yes/No (OT_YES/OT_NO) en vez de Over/Under.
KAMBI_THRESHOLD_RE = re.compile(r"^\s*(?:(\d+)|N)\s*\+\s*", re.IGNORECASE)


def kambi_prop_stat(label: str) -> Optional[str]:
    """Mapea el criterion EXACTO de Kambi, quitando solo el prefijo N+."""
    low = (label or "").strip().lower()
    if not low:
        return None
    low = KAMBI_THRESHOLD_RE.sub("", low, count=1).strip()
    return KAMBI_PROP_LABELS.get(low)


def _kambi_threshold(label: str) -> Optional[int]:
    match = KAMBI_THRESHOLD_RE.match(label or "")
    return int(match.group(1)) if match and match.group(1) else None

STAKE_BASE = "https://stake.com.co"
STAKE_JSON_CANDIDATES = (
    f"{STAKE_BASE}/_api/sports/basketball/usa/nba",
    f"{STAKE_BASE}/api/sports/basketball/usa/nba",
    f"{STAKE_BASE}/_api/v1/sports/basketball/usa/nba",
)
BETANO_AGENDA_CANDIDATES = (
    "https://www.betano.co/api/sports/BASK/events?req=la,s,stnf,c,mb",
    "https://www.betano.co/api/sports/BASK/all/events?req=la,s,stnf,c,mb",
    "https://www.betano.co/api/sports/BASK/hot/trending/leagues/441g/events?req=la,s,stnf,c,mb",
)

BETANO_ML_TYPES = {"H2H", "BASKH2H", "ML", "H2HT"}
BETANO_ML_NAMES = {"ganador", "ganador (incl. prórroga)", "moneyline", "winner"}
BETANO_TOTAL_TYPES = {"OVER", "BASKOU", "POINTS", "FTPO", "TOTAL"}
BETANO_TOTAL_NAMES = {
    "total",
    "total puntos",
    "total (incl. prórroga)",
    "total puntos (incl. prórroga)",
    "total 1ª parte",
    "total primera mitad",
    "total equipo",
    "total equipo local",
    "total equipo visitante",
}
DRAW_SELECTIONS = {"x", "empate", "draw", "tie"}


def _safe_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _event_date(value: Any) -> str:
    return normalize_date(str(value) if value else None)


def _iso_start(value: Any) -> str:
    """Normaliza epoch ms/segundos o ISO a ISO-8601 UTC."""
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts > 10_000_000_000:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return ""
    text = str(value).strip()
    if re.fullmatch(r"\d{10,13}", text):
        return _iso_start(float(text))
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _signed_line(text: str, fallback: Any = None) -> Optional[float]:
    """Extrae SOLO un numero con signo al final (evita '76ers' -> 76)."""
    match = re.search(r"([+-]\d+(?:\.\d+)?)\s*\)?\s*$", text or "")
    if not match:
        return _safe_float(fallback)
    line = _safe_float(match.group(1))
    return line


def _merge_event(events: Dict[str, Dict[str, Any]], mkey: str, info: Dict[str, Any]) -> None:
    current = events.get(mkey)
    if current is None:
        events[mkey] = info
    elif not _iso_start(current.get("start_time")) and _iso_start(info.get("start_time")):
        events[mkey] = info


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 10_000_000_000:
            ts /= 1000.0
        return ts
    text = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _is_fresh(*timestamps: Any, max_age: Optional[int] = None) -> bool:
    if max_age is None:
        max_age = config.KAMBI_FRESHNESS_SECONDS
    if max_age <= 0:
        # Desactivado por defecto: los timestamps de Kambi son de cuota, no
        # del scrape, y descartaban props validos.
        return True
    now = time.time()
    found = False
    for ts in timestamps:
        parsed = _parse_ts(ts)
        if parsed is None:
            continue
        found = True
        if now - parsed > max_age:
            return False
    return True


def _save_debug_html(prefix: str, html: str) -> str:
    os.makedirs(config.DEBUG_HTML_DIR, exist_ok=True)
    path = os.path.join(config.DEBUG_HTML_DIR, f"{prefix}_{int(time.time())}.html")
    try:
        with open(path, "w", encoding="utf-8", errors="replace") as fh:
            fh.write(html[:2_000_000])
    except OSError:
        logger.exception("[Stake] no se pudo guardar muestra HTML")
        return ""
    return path


# ---------------------------------------------------------------------------
# Kambi (BetPlay / Rushbet)
# ---------------------------------------------------------------------------
def _new_kambi_diag() -> Dict[str, Any]:
    return {
        "betoffers": 0,
        "prop_betoffers": 0,
        "prop_outcomes": 0,
        "props": 0,
        "live_props": 0,
        "one_sided": 0,
        "reasons": {},
        "events": {},
    }


def _event_diag(diag: Dict[str, Any], mkey: str, name: str) -> Dict[str, Any]:
    return diag["events"].setdefault(
        mkey,
        {"event": name, "betoffers": 0, "prop_betoffers": 0, "props": 0, "reasons": {}},
    )


def _bump(diag: Dict[str, Any], key: str, mkey: str, name: str) -> None:
    diag[key] = int(diag.get(key, 0)) + 1
    ev = _event_diag(diag, mkey, name)
    if key in ("betoffers", "prop_betoffers", "props", "prop_outcomes", "one_sided"):
        ev[key] = int(ev.get(key, 0)) + 1


def _drop(diag: Dict[str, Any], reason: str, mkey: str, name: str) -> None:
    diag["reasons"][reason] = int(diag["reasons"].get(reason, 0)) + 1
    ev = _event_diag(diag, mkey, name)
    ev["reasons"][reason] = int(ev["reasons"].get(reason, 0)) + 1


def _merge_kambi_diag(total: Dict[str, Any], part: Dict[str, Any]) -> None:
    for key in ("betoffers", "prop_betoffers", "prop_outcomes", "props", "live_props", "one_sided"):
        total[key] = int(total.get(key, 0)) + int(part.get(key, 0))
    for reason, count in (part.get("reasons") or {}).items():
        total["reasons"][reason] = int(total["reasons"].get(reason, 0)) + int(count)
    for mkey, ev in (part.get("events") or {}).items():
        target = total["events"].setdefault(
            mkey, {"event": ev.get("event"), "betoffers": 0, "prop_betoffers": 0, "props": 0, "reasons": {}}
        )
        for key in ("betoffers", "prop_betoffers", "props", "prop_outcomes", "one_sided"):
            target[key] = int(target.get(key, 0)) + int(ev.get(key, 0))
        for reason, count in (ev.get("reasons") or {}).items():
            target["reasons"][reason] = int(target["reasons"].get(reason, 0)) + int(count)


def _kambi_public_diag(diag: Dict[str, Any]) -> Dict[str, Any]:
    reasons = dict(sorted((diag.get("reasons") or {}).items(), key=lambda kv: -kv[1]))
    events = {}
    for mkey, ev in (diag.get("events") or {}).items():
        events[mkey] = {
            **ev,
            "reasons": dict(sorted((ev.get("reasons") or {}).items(), key=lambda kv: -kv[1])),
        }
    return {
        "betoffers": int(diag.get("betoffers", 0)),
        "prop_betoffers": int(diag.get("prop_betoffers", 0)),
        "prop_outcomes": int(diag.get("prop_outcomes", 0)),
        "props": int(diag.get("props", 0)),
        "live_props": int(diag.get("live_props", 0)),
        "one_sided": int(diag.get("one_sided", 0)),
        "reasons": reasons,
        "events": events,
    }


def _save_debug_json(prefix: str, payload: Any) -> str:
    os.makedirs(config.DEBUG_HTML_DIR, exist_ok=True)
    path = os.path.join(config.DEBUG_HTML_DIR, f"{prefix}.json")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        return path
    except OSError as exc:
        logger.warning("[Kambi] no pude guardar muestra JSON: %s", exc)
        return ""


def fetch_kambi_operator(
    book_name: str,
    include_props: bool = True,
    max_prop_events: Optional[int] = None,
) -> Dict[str, Any]:
    operator_id, referer = KAMBI_OPERATORS[book_name]
    if max_prop_events is None:
        max_prop_events = config.KAMBI_MAX_PROP_EVENTS
    list_url = (
        f"https://us.offering-api.kambicdn.com/offering/v2018/{operator_id}"
        "/listView/basketball/nba/all/all/matches.json"
        "?channel_id=3&client_id=200&lang=es_ES&market=CO&useCombined=true"
    )
    markets: List[Dict[str, Any]] = []
    props: List[Dict[str, Any]] = []
    events_meta: Dict[str, Dict[str, Any]] = {}
    captured_at = _now_iso()
    diag = _new_kambi_diag()

    try:
        payload = http_get_json(
            list_url,
            headers={"Referer": referer},
            timeout=15,
            retries=config.SCRAPER_MAX_RETRIES,
        ).data
    except ScraperError as exc:
        logger.error(
            "[%s] listView FALLO status=%s len=%s url=%s",
            book_name,
            exc.status_code,
            exc.body_len,
            list_url,
        )
        return {
            "events": events_meta,
            "markets": markets,
            "props": props,
            "error": str(exc),
            "scraper_stats": _kambi_public_diag(diag),
        }

    event_ids_for_props: List[Tuple[int, str]] = []
    for item in payload.get("events", []):
        ev = item.get("event", {}) or {}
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

        start = ev.get("start", "")
        mkey = make_match_key(home_abbr, away_abbr, _event_date(start))
        state = ev.get("state", "NOT_STARTED")
        events_meta[mkey] = {
            "match_key": mkey,
            "match_name": f"{away_raw} @ {home_raw}",
            "home_team": home_raw,
            "away_team": away_raw,
            "home_abbr": home_abbr,
            "away_abbr": away_abbr,
            "start_time": start,
            "is_live": state == "STARTED",
            "sport": "NBA",
            "bookmaker": book_name,
        }
        _event_diag(diag, mkey, ev_name)

        for bo in item.get("betOffers", []):
            _parse_kambi_betoffer(
                bo,
                book_name,
                mkey,
                events_meta[mkey],
                markets,
                props,
                captured_at,
                diag=diag,
            )

        if include_props and ev_id:
            event_ids_for_props.append((ev_id, mkey))

    if not events_meta:
        logger.error("[%s] listView devolvio 0 eventos (status=%s)", book_name, 200)

    if include_props and event_ids_for_props:
        # No priorizar solamente no-live: los props pueden existir en eventos
        # live. El limite es configurable (50 por defecto).
        event_ids_for_props.sort(
            key=lambda x: (events_meta[x[1]]["is_live"], events_meta[x[1]].get("start_time", ""))
        )
        subset = event_ids_for_props[:max_prop_events]
        logger.info(
            "[%s] solicitando props de %s eventos (de %s, max=%s)",
            book_name,
            len(subset),
            len(event_ids_for_props),
            max_prop_events,
        )

        sample_path = ""
        def _fetch_detail(
            ev_tuple: Tuple[int, str],
        ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any], Any, int]:
            ev_id, mkey = ev_tuple
            detail_url = (
                f"https://us.offering-api.kambicdn.com/offering/v2018/{operator_id}"
                f"/betoffer/event/{ev_id}.json?lang=es_ES&market=CO&client_id=200&channel_id=3&ncid=1"
            )
            local_m: List[Dict[str, Any]] = []
            local_p: List[Dict[str, Any]] = []
            local_diag = _new_kambi_diag()
            detail = None
            try:
                detail = http_get_json(
                    detail_url,
                    headers={"Referer": referer},
                    timeout=15,
                    retries=2,
                ).data
                for bo in detail.get("betOffers", []):
                    _parse_kambi_betoffer(
                        bo,
                        book_name,
                        mkey,
                        events_meta[mkey],
                        local_m,
                        local_p,
                        captured_at,
                        diag=local_diag,
                    )
            except ScraperError as exc:
                _drop(local_diag, "detail_error", mkey, events_meta[mkey]["match_name"])
                logger.warning(
                    "[%s] detalle evento %s fallo status=%s len=%s",
                    book_name,
                    ev_id,
                    exc.status_code,
                    exc.body_len,
                )
            except Exception as exc:
                _drop(local_diag, "detail_error", mkey, events_meta[mkey]["match_name"])
                logger.warning("[%s] detalle evento %s error: %s", book_name, ev_id, exc)
            return local_m, local_p, local_diag, detail, ev_id

        with ThreadPoolExecutor(max_workers=config.KAMBI_DETAIL_WORKERS) as ex:
            futs = [ex.submit(_fetch_detail, t) for t in subset]
            for fut in as_completed(futs):
                lm, lp, local_diag, detail, ev_id = fut.result()
                _merge_kambi_diag(diag, local_diag)
                markets.extend(lm)
                props.extend(lp)
                if not sample_path and lp and detail and config.KAMBI_DEBUG_SAMPLE:
                    sample_path = _save_debug_json(f"kambi_betoffer_{ev_id}", detail)
                    if sample_path:
                        logger.info("[%s] muestra Kambi guardada en %s", book_name, sample_path)

    public = _kambi_public_diag(diag)
    public["sample_json"] = sample_path if include_props and event_ids_for_props else ""
    if include_props and not props:
        logger.error(
            "[%s] 0 props de jugador: prop_betoffers=%s outcomes=%s motivos=%s",
            book_name,
            public["prop_betoffers"],
            public["prop_outcomes"],
            public["reasons"],
        )

    return {
        "events": events_meta,
        "markets": markets,
        "props": props,
        "captured_at": captured_at,
        "scraper_stats": public,
    }


def _parse_kambi_betoffer(
    bo: Dict[str, Any],
    book_name: str,
    mkey: str,
    ev_info: Dict[str, Any],
    markets_out: List[Dict[str, Any]],
    props_out: List[Dict[str, Any]],
    captured_at: Optional[str] = None,
    diag: Optional[Dict[str, Any]] = None,
) -> None:
    diag = diag if diag is not None else _new_kambi_diag()
    crit = bo.get("criterion", {}) or {}
    eng = (crit.get("englishLabel") or "").strip()
    eng_low = eng.lower()
    outcomes = bo.get("outcomes", []) or []
    captured_at = captured_at or _now_iso()
    offer_ts = bo.get("changedDate") or bo.get("updatedAt") or bo.get("timestamp")
    event_name = ev_info.get("match_name", mkey)
    _bump(diag, "betoffers", mkey, event_name)
    if not outcomes:
        _drop(diag, "no_outcomes", mkey, event_name)
        return

    def _fresh(o: Dict[str, Any]) -> bool:
        return _is_fresh(o.get("changedDate"), o.get("timestamp"), o.get("updatedAt"), offer_ts)

    # Mercados de partido: se conservan para book_counts, dashboard y
    # evaluacion de game markets.
    if eng_low == "moneyline - including overtime":
        for o in outcomes:
            if o.get("status") != "OPEN" or not o.get("odds") or not _fresh(o):
                continue
            abbr = team_to_abbr(o.get("participant") or o.get("label") or "")
            if abbr:
                markets_out.append(
                    {
                        "match_key": mkey,
                        "match_name": event_name,
                        "home_abbr": ev_info["home_abbr"],
                        "away_abbr": ev_info["away_abbr"],
                        "is_live": ev_info["is_live"],
                        "bookmaker": book_name,
                        "market": "moneyline",
                        "selection": abbr,
                        "line": None,
                        "odds": round(float(o["odds"]) / 1000.0, 3),
                        "provider_prob": None,
                        "captured_at": captured_at,
                    }
                )
        return

    if eng_low == "point spread - including overtime":
        for o in outcomes:
            if o.get("status") != "OPEN" or not o.get("odds") or o.get("line") is None or not _fresh(o):
                continue
            abbr = team_to_abbr(o.get("participant") or o.get("label") or "")
            if abbr:
                markets_out.append(
                    {
                        "match_key": mkey,
                        "match_name": event_name,
                        "home_abbr": ev_info["home_abbr"],
                        "away_abbr": ev_info["away_abbr"],
                        "is_live": ev_info["is_live"],
                        "bookmaker": book_name,
                        "market": "spread",
                        "selection": abbr,
                        "line": round(float(o["line"]) / 1000.0, 2),
                        "odds": round(float(o["odds"]) / 1000.0, 3),
                        "provider_prob": None,
                        "captured_at": captured_at,
                    }
                )
        return

    if eng_low == "total points - including overtime":
        for o in outcomes:
            if o.get("status") != "OPEN" or not o.get("odds") or o.get("line") is None or not _fresh(o):
                continue
            otype = (o.get("type") or "").upper()
            side = "Over" if otype == "OT_OVER" else ("Under" if otype == "OT_UNDER" else "")
            if not side:
                continue
            markets_out.append(
                {
                    "match_key": mkey,
                    "match_name": event_name,
                    "home_abbr": ev_info["home_abbr"],
                    "away_abbr": ev_info["away_abbr"],
                    "is_live": ev_info["is_live"],
                    "bookmaker": book_name,
                    "market": "total",
                    "selection": side,
                    "line": round(float(o["line"]) / 1000.0, 2),
                    "odds": round(float(o["odds"]) / 1000.0, 3),
                    "provider_prob": None,
                    "captured_at": captured_at,
                }
            )

    stat_key = kambi_prop_stat(eng_low)
    if not stat_key:
        if "by the player" in eng_low:
            _drop(diag, "unmapped_label", mkey, event_name)
        return

    _bump(diag, "prop_betoffers", mkey, event_name)
    threshold = _kambi_threshold(eng)
    grouped: Dict[Tuple[str, float], Dict[str, Any]] = {}

    for o in outcomes:
        _bump(diag, "prop_outcomes", mkey, event_name)
        if o.get("status") != "OPEN":
            _drop(diag, "status_not_open", mkey, event_name)
            continue
        if not _is_fresh(o.get("changedDate"), o.get("timestamp"), o.get("updatedAt"), offer_ts):
            _drop(diag, "not_fresh", mkey, event_name)
            continue
        player = (o.get("participant") or "").strip()
        if not player:
            _drop(diag, "missing_player", mkey, event_name)
            continue
        otype = (o.get("type") or "").upper()
        if otype in ("OT_OVER", "OT_YES"):
            side = "over"
        elif otype in ("OT_UNDER", "OT_NO"):
            side = "under"
        else:
            _drop(diag, "unknown_outcome_type", mkey, event_name)
            continue
        raw_odds = o.get("odds")
        if not raw_odds:
            _drop(diag, "missing_odds", mkey, event_name)
            continue
        if threshold is not None:
            # "10+" significa P(X >= 10), equivalente a linea 9.5.
            line = round(float(threshold) - 0.5, 2)
            line_label = f"{threshold}+"
        else:
            raw_line = o.get("line")
            if raw_line is None:
                _drop(diag, "invalid_line", mkey, event_name)
                continue
            line = round(float(raw_line) / 1000.0, 2)
            line_label = f"{line:g}"
        odds = round(float(raw_odds) / 1000.0, 3)
        rec = grouped.setdefault(
            (player, line),
            {
                "match_key": mkey,
                "match_name": event_name,
                "home_abbr": ev_info["home_abbr"],
                "away_abbr": ev_info["away_abbr"],
                "is_live": ev_info["is_live"],
                "bookmaker": book_name,
                "player": player,
                "canonical_player": canonical_player(player),
                "market": stat_key,
                "line": line,
                "line_label": line_label,
                "over_odds": None,
                "under_odds": None,
                "captured_at": captured_at,
                "source_format": "threshold_yes_no" if threshold is not None else "over_under",
            },
        )
        if side == "over":
            rec["over_odds"] = odds
        else:
            rec["under_odds"] = odds

    for rec in grouped.values():
        if not rec["over_odds"] or not rec["under_odds"]:
            diag["one_sided"] = int(diag.get("one_sided", 0)) + 1
            _event_diag(diag, mkey, event_name)["one_sided"] = (
                int(_event_diag(diag, mkey, event_name).get("one_sided", 0)) + 1
            )
        if rec["over_odds"] or rec["under_odds"]:
            _bump(diag, "props", mkey, event_name)
            if rec["is_live"]:
                diag["live_props"] += 1
            props_out.append(rec)

# ---------------------------------------------------------------------------
# Stake CO
# ---------------------------------------------------------------------------
def _implied_stake_probability(raw_prob: Any, odds: float) -> float:
    """Probabilidad implicita de Stake (incluye margen).

    No es una probabilidad no-vig: se obtiene SIEMPRE de ``1/cuota``. El
    campo ``provider_prob`` del scraper conserva este valor implicito; el
    consenso sin margen se calcula luego entre casas.
    """
    if odds <= 1.0:
        return 0.0
    implied = 1.0 / odds
    value = _safe_float(raw_prob)
    if value is not None:
        if value > 1.0:
            value /= 100.0
        if not 0.0 < value < 1.0:
            value = implied
    return max(0.001, min(0.999, implied))


# Nombre historico conservado para no romper imports/tests.
_normalize_stake_probability = _implied_stake_probability


def _parse_stake_blob(blob: str, ev_info: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Parser testeable de mercados Stake a partir de JSON serializado."""
    markets: List[Dict[str, Any]] = []
    pattern = re.compile(
        r'"__typename"\s*:\s*"SportMarket".{0,1200}?"name"\s*:\s*"([^"]+)".{0,1200}?"outcomes"\s*:\s*(\[[^\]]+\])',
        re.S,
    )
    for match in pattern.finditer(blob):
        mkt_name, outcomes_raw = match.group(1), match.group(2)
        try:
            outcomes = json.loads(outcomes_raw)
        except Exception:
            continue
        mkt_low = mkt_name.lower()
        for outcome in outcomes:
            if not outcome.get("active", True) or not outcome.get("playable", True):
                continue
            odds = _safe_float(outcome.get("odds"))
            if not odds or odds <= 1.01:
                continue
            prob = _implied_stake_probability(outcome.get("probabilities"), odds)
            oname = (outcome.get("name") or "").strip()
            base = {
                "match_key": ev_info["match_key"],
                "match_name": ev_info["match_name"],
                "home_abbr": ev_info["home_abbr"],
                "away_abbr": ev_info["away_abbr"],
                "is_live": ev_info["is_live"],
                "bookmaker": "Stake",
                "odds": round(odds, 3),
                "provider_prob": round(prob, 4),
                "captured_at": _now_iso(),
            }
            if mkt_low == "winner (incl. overtime)":
                abbr = team_to_abbr(oname)
                if abbr:
                    markets.append({**base, "market": "moneyline", "selection": abbr, "line": None})
            elif mkt_low == "handicap (incl. overtime)":
                line = _signed_line(oname)
                abbr = team_to_abbr(re.sub(r"\s*\(?[+-]\d+(?:\.\d+)?\)?\s*$", "", oname))
                if abbr and line is not None and abs(line) <= 40:
                    markets.append({**base, "market": "spread", "selection": abbr, "line": line})
            elif mkt_low == "total (incl. overtime)":
                tm = re.search(r"^(Over|Under)\s+(\d+(?:\.\d+)?)$", oname, re.I)
                if tm:
                    markets.append(
                        {
                            **base,
                            "market": "total",
                            "selection": tm.group(1).capitalize(),
                            "line": _safe_float(tm.group(2)),
                        }
                    )
            elif mkt_low.endswith("total (incl. overtime)") and mkt_low != "total (incl. overtime)":
                team_part = mkt_name.rsplit("Total", 1)[0].strip()
                abbr = team_to_abbr(team_part)
                tm = re.search(r"^(Over|Under)\s+(\d+(?:\.\d+)?)$", oname, re.I)
                if abbr and tm:
                    markets.append(
                        {
                            **base,
                            "market": "team_total",
                            "selection": f"{abbr} {tm.group(1).capitalize()}",
                            "line": _safe_float(tm.group(2)),
                        }
                    )
    return markets


def _stake_event_info(slug: str) -> Optional[Dict[str, Any]]:
    clean_slug = re.sub(r"^\d+-", "", slug).replace("-", " ").lower()
    matched: List[Tuple[int, str, str]] = []
    seen = set()
    for full_name, abbr in sorted(NBA_TEAMS.items(), key=lambda x: -len(x[0])):
        if full_name in clean_slug and abbr not in seen:
            seen.add(abbr)
            matched.append((clean_slug.index(full_name), abbr, full_name.title()))
    if len(matched) < 2:
        return None
    matched.sort(key=lambda x: x[0])
    team1_abbr, team1_name = matched[0][1], matched[0][2]
    team2_abbr, team2_name = matched[1][1], matched[1][2]
    mkey = make_match_key(team1_abbr, team2_abbr, _event_date(None))
    return {
        "match_key": mkey,
        "match_name": f"{team1_name} - {team2_name}",
        "home_team": team1_name,
        "away_team": team2_name,
        "home_abbr": team1_abbr,
        "away_abbr": team2_abbr,
        "start_time": "",
        "is_live": False,
    }


def _try_stake_json() -> Dict[str, Any]:
    """Busca endpoints JSON internos; si no hay, retorna vacio y cae a HTML."""
    for url in STAKE_JSON_CANDIDATES:
        try:
            payload = http_get_json(
                url,
                headers={"Referer": f"{STAKE_BASE}/"},
                timeout=15,
                retries=1,
                expected_status={404, 403},
            ).data
        except ScraperError as exc:
            logger.info("[Stake] endpoint JSON %s no usable (status=%s len=%s)", url, exc.status_code, exc.body_len)
            continue
        events = payload.get("events") if isinstance(payload, dict) else None
        if not events and isinstance(payload, dict):
            data = payload.get("data")
            events = data.get("events") if isinstance(data, dict) else None
        if events:
            logger.info("[Stake] endpoint JSON interno usable: %s", url)
            return {"events": events, "url": url}
    return {}


def fetch_stake_co(max_events: int = 12) -> Dict[str, Any]:
    markets: List[Dict[str, Any]] = []
    events_meta: Dict[str, Dict[str, Any]] = {}
    json_payload = _try_stake_json()
    if json_payload:
        # Contrato defensivo: si el esquema no es el esperado, seguimos con HTML.
        logger.info("[Stake] JSON con %s eventos (parser HTML conservado como fallback)", len(json_payload["events"]))

    try:
        response = http_get(
            f"{STAKE_BASE}/en/sports/basketball/usa/nba",
            headers={"Referer": f"{STAKE_BASE}/"},
            timeout=15,
            retries=config.SCRAPER_MAX_RETRIES,
        )
        html = response.text or ""
    except ScraperError as exc:
        logger.error("[Stake] listado FALLO status=%s len=%s", exc.status_code, exc.body_len)
        return {"events": events_meta, "markets": markets, "props": [], "error": str(exc)}

    html_list = html.replace('\\"', '"')
    slugs = sorted(set(re.findall(r'/en/sports/basketball/usa/nba/([^\s"\'<>]+)', html_list)))
    slugs = [s for s in slugs if "-" in s][:max_events]
    if not slugs:
        sample = _save_debug_html("stake_empty", html)
        logger.error("[Stake] 0 slugs de eventos; muestra HTML=%s", sample)
        return {"events": events_meta, "markets": markets, "props": [], "debug_html": sample}

    def _fetch_event(slug: str) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        ev_info = _stake_event_info(slug)
        if not ev_info:
            return None, []
        try:
            rs = http_get(
                f"{STAKE_BASE}/en/sports/basketball/usa/nba/{slug}",
                headers={"Referer": f"{STAKE_BASE}/"},
                timeout=15,
                retries=2,
            )
            body = rs.text or ""
        except ScraperError as exc:
            logger.warning("[Stake] evento %s fallo status=%s len=%s", slug, exc.status_code, exc.body_len)
            return ev_info, []
        scripts = [s for s in re.findall(r"<script[^>]*>(.*?)</script>", body, re.S) if len(s) > 1000]
        if not scripts:
            sample = _save_debug_html(f"stake_{slug[:20]}", body)
            logger.warning("[Stake] sin scripts JSON en %s; muestra=%s", slug, sample)
            return ev_info, []
        blob = "\n".join(scripts).replace('\\"', '"')
        ev_info["is_live"] = '"status":"live"' in blob.lower()
        start_match = re.search(
            r'"(?:startTime|start_time|commenceTime|startDate)"\s*:\s*"([^"]+)"', blob
        )
        if start_match:
            ev_info["start_time"] = _iso_start(start_match.group(1))
            ev_info["match_key"] = make_match_key(
                ev_info["home_abbr"], ev_info["away_abbr"], _event_date(ev_info["start_time"])
            )
        return ev_info, _parse_stake_blob(blob, ev_info)

    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = [ex.submit(_fetch_event, s) for s in slugs]
        for fut in as_completed(futs):
            ev_info, local = fut.result()
            if ev_info:
                events_meta[ev_info["match_key"]] = ev_info
            markets.extend(local)

    return {"events": events_meta, "markets": markets, "props": [], "json_endpoint_used": bool(json_payload)}


# ---------------------------------------------------------------------------
# Betano CO
# ---------------------------------------------------------------------------
def _betano_teams(ev: Dict[str, Any]) -> Tuple[str, str]:
    participants = ev.get("participants", []) or []
    if len(participants) >= 2:
        home = None
        away = None
        for p in participants:
            name = p.get("name", "")
            side = str(p.get("isHome", p.get("home", ""))).lower()
            qualifier = str(p.get("qualifier", "")).lower()
            if side in ("true", "1") or qualifier in ("home", "1"):
                home = name
            elif side in ("false", "0") or qualifier in ("away", "2"):
                away = name
        if home and away:
            return home, away
        return participants[0].get("name", ""), participants[1].get("name", "")
    return parse_match_teams(ev.get("name", ""))


def _betano_market_list(ev: Dict[str, Any]) -> List[Dict[str, Any]]:
    """El endpoint de Betano devuelve mercados en ``markets`` o en ``sixPackBlocks``."""
    markets = list(ev.get("markets") or [])
    for block in ev.get("sixPackBlocks") or []:
        for column in block.get("columns") or []:
            if column.get("selections"):
                markets.append(column)
    return markets


def _parse_betano_events(events: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    events_meta: Dict[str, Dict[str, Any]] = {}
    markets: List[Dict[str, Any]] = []
    for ev in events:
        home_raw, away_raw = _betano_teams(ev)
        home_abbr = team_to_abbr(home_raw)
        away_abbr = team_to_abbr(away_raw)
        if not home_abbr or not away_abbr or home_abbr == away_abbr:
            continue
        start = _iso_start(ev.get("startTime") or ev.get("start") or "")
        mkey = make_match_key(home_abbr, away_abbr, _event_date(start))
        is_live = bool(ev.get("liveNow")) or "/live/" in (ev.get("url") or "")
        events_meta[mkey] = {
            "match_key": mkey,
            "match_name": f"{home_raw} - {away_raw}",
            "home_team": home_raw,
            "away_team": away_raw,
            "home_abbr": home_abbr,
            "away_abbr": away_abbr,
            "start_time": start,
            "is_live": is_live,
            "bookmaker": "Betano",
        }
        for mkt in _betano_market_list(ev):
            mtype = (mkt.get("type") or "").upper()
            mname = re.sub(r"\s+", " ", (mkt.get("name") or "").strip().lower())
            handicap = _safe_float(mkt.get("handicap"))
            for sel in mkt.get("selections", []) or []:
                price = _safe_float(sel.get("price"))
                sname = (sel.get("name") or "").strip()
                if not price or price <= 1.01:
                    continue
                if sname.lower() in DRAW_SELECTIONS:
                    continue
                captured_at = _now_iso()
                if mtype in BETANO_ML_TYPES or mname in BETANO_ML_NAMES:
                    abbr = team_to_abbr(sname) or (home_abbr if sname == "1" else (away_abbr if sname == "2" else ""))
                    if abbr:
                        markets.append(
                            {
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
                                "captured_at": captured_at,
                            }
                        )
                elif "hándicap" in mname or "handicap" in mname or mtype in ("HACP", "BASKHACP", "FHOT"):
                    line = _signed_line(sname, handicap)
                    abbr = team_to_abbr(re.sub(r"\s*\(?[+-]\d+(?:\.\d+)?\)?\s*$", "", sname))
                    if not abbr:
                        if sname.startswith("1"):
                            abbr = home_abbr
                        elif sname.startswith("2"):
                            abbr = away_abbr
                    if abbr and line is not None and abs(line) <= 40:
                        markets.append(
                            {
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
                                "captured_at": captured_at,
                            }
                        )
                elif mtype in BETANO_TOTAL_TYPES or mname in BETANO_TOTAL_NAMES:
                    side = "Over" if ("más" in sname.lower() or "over" in sname.lower()) else (
                        "Under" if ("menos" in sname.lower() or "under" in sname.lower()) else ""
                    )
                    hm = re.search(r"(\d+(?:\.\d+)?)", sname)
                    line = _safe_float(hm.group(1)) if hm else handicap
                    if side and line is not None:
                        markets.append(
                            {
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
                                "captured_at": captured_at,
                            }
                        )
    return events_meta, markets


def fetch_betano_co() -> Dict[str, Any]:
    last_error = ""
    for url in BETANO_AGENDA_CANDIDATES:
        try:
            response = http_get_json(
                url,
                headers={"Referer": "https://www.betano.co/sport/baloncesto/"},
                timeout=15,
                retries=2,
                expected_status={404, 403},
            )
        except ScraperError as exc:
            last_error = f"status={exc.status_code} len={exc.body_len}"
            logger.warning("[Betano] agenda %s fallo %s", url, last_error)
            continue
        payload = response.data
        events = payload.get("data", {}).get("events", []) if isinstance(payload, dict) else []
        if not events and isinstance(payload, dict):
            events = payload.get("events", [])
        events_meta, markets = _parse_betano_events(events or [])
        if len(events_meta) >= config.BETANO_MIN_EVENTS:
            logger.info("[Betano] agenda OK url=%s eventos=%s mercados=%s", url, len(events_meta), len(markets))
            return {
                "events": events_meta,
                "markets": markets,
                "props": [],
                "source_url": url,
                "body_len": response.body_len,
            }
        last_error = f"eventos={len(events_meta)} (min {config.BETANO_MIN_EVENTS}) body_len={response.body_len}"
        logger.error("[Betano] health-check fallo en %s: %s", url, last_error)

    return {"events": {}, "markets": [], "props": [], "error": last_error or "agenda sin eventos"}


# ---------------------------------------------------------------------------
# Orquestacion / closing lines
# ---------------------------------------------------------------------------
def fetch_all_colombia(include_props: bool = True, match_keys: Optional[set[str]] = None) -> Dict[str, Any]:
    all_events: Dict[str, Dict[str, Any]] = {}
    all_markets: List[Dict[str, Any]] = []
    all_props: List[Dict[str, Any]] = []
    book_counts: Dict[str, int] = {}
    errors: Dict[str, str] = {}
    scraper_stats: Dict[str, Any] = {}
    captured_at = _now_iso()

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
                    _merge_event(all_events, mk, ev)
                ms = res.get("markets", []) or []
                ps = res.get("props", []) or []
                all_markets.extend(ms)
                all_props.extend(ps)
                book_counts[name] = len(ms) + len(ps)
                if res.get("scraper_stats"):
                    scraper_stats[name] = res["scraper_stats"]
                if res.get("error"):
                    errors[name] = res["error"]
                if book_counts[name] == 0:
                    logger.error("[%s] colector devolvio 0 mercados/props", name)
            except Exception as exc:
                logger.exception("[%s] fallo en colector: %s", name, exc)
                book_counts[name] = 0
                errors[name] = str(exc)

    for item in all_markets:
        if not item.get("start_time"):
            item["start_time"] = (all_events.get(item.get("match_key"), {}) or {}).get("start_time", "")
    for item in all_props:
        if not item.get("start_time"):
            item["start_time"] = (all_events.get(item.get("match_key"), {}) or {}).get("start_time", "")

    return {
        "events": all_events if not match_keys else {k: v for k, v in all_events.items() if k in match_keys},
        "markets": all_markets if not match_keys else [x for x in all_markets if x.get("match_key") in match_keys],
        "props": all_props if not match_keys else [x for x in all_props if x.get("match_key") in match_keys],
        "book_counts": book_counts,
        "errors": errors,
        "scraper_stats": scraper_stats,
        "captured_at": captured_at,
    }


def get_best_available_line(
    match_key: str,
    *,
    market: Optional[str] = None,
    selection: Optional[str] = None,
    line: Optional[float] = None,
    player: Optional[str] = None,
    side: Optional[str] = None,
    colombia_data: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Mejor cuota disponible para un partido/mercado, con datos ya scrapados."""
    data = colombia_data or fetch_all_colombia(include_props=False)
    candidates: List[Dict[str, Any]] = []
    for item in data.get("markets", []):
        if item.get("match_key") != match_key or item.get("is_live"):
            continue
        if market and item.get("market") != market:
            continue
        if selection and item.get("selection") != selection:
            continue
        if line is not None and item.get("line") != line:
            continue
        candidates.append(item)
    if not candidates and player:
        for prop in data.get("props", []):
            if prop.get("match_key") != match_key or prop.get("is_live"):
                continue
            if market and prop.get("market") != market:
                continue
            if line is not None and float(prop.get("line")) != float(line):
                continue
            if player and normalize_name(str(prop.get("player"))) != normalize_name(player):
                continue
            for candidate_side, field in (("over", "over_odds"), ("under", "under_odds")):
                if side and candidate_side != side.lower():
                    continue
                odds = prop.get(field)
                if odds:
                    candidates.append(
                        {
                            "match_key": prop["match_key"],
                            "market": prop["market"],
                            "selection": prop.get("player"),
                            "player": prop.get("player"),
                            "side": candidate_side,
                            "line": prop.get("line"),
                            "bookmaker": prop.get("bookmaker"),
                            "odds": float(odds),
                            "captured_at": prop.get("captured_at"),
                        }
                    )
    if not candidates:
        return None
    best = max(candidates, key=lambda x: float(x.get("odds") or 0.0))
    return {
        "match_key": best["match_key"],
        "market": best["market"],
        "selection": best["selection"],
        "player": best.get("player"),
        "side": best.get("side"),
        "line": best.get("line"),
        "bookmaker": best.get("bookmaker"),
        "odds": float(best["odds"]),
        "captured_at": best.get("captured_at") or _now_iso(),
    }


def capture_closing_lines(
    match_key: str,
    *,
    colombia_data: Optional[Dict[str, Any]] = None,
    database: Any = None,
) -> List[Dict[str, Any]]:
    """Captura el cierre de un partido (precio justo antes del inicio).

    Se llama desde el scheduler de ``api/server.py``. Si se pasa ``database``
    persiste las filas con ``save_closing_lines`` y actualiza CLV.
    """
    data = colombia_data or fetch_all_colombia(include_props=True)
    rows = [r for r in build_closing_line_rows(data) if r.get("match_key") == match_key]
    if database is not None and rows:
        database.save_closing_lines(rows)
    return rows


def build_closing_line_rows(colombia_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Construye filas de cierre para game markets y props (over/under)."""
    rows: List[Dict[str, Any]] = []
    now = _now_iso()

    best_game: Dict[Tuple[str, str, str, Optional[float]], Dict[str, Any]] = {}
    for item in colombia_data.get("markets", []) or []:
        if item.get("is_live"):
            continue
        key = (item["match_key"], item["market"], item["selection"], item.get("line"))
        if key not in best_game or float(item["odds"]) > float(best_game[key]["odds"]):
            best_game[key] = item
    for (mkey, market, selection, line), item in best_game.items():
        rows.append(
            {
                "match_key": mkey,
                "market": market,
                "selection": selection,
                "player": None,
                "side": None,
                "line": line,
                "bookmaker": item.get("bookmaker"),
                "closing_odds": float(item["odds"]),
                "captured_at": item.get("captured_at") or now,
            }
        )

    best_props: Dict[Tuple[str, str, float, str], Dict[str, Any]] = {}
    for prop in colombia_data.get("props", []) or []:
        if prop.get("is_live"):
            continue
        for side, field in (("over", "over_odds"), ("under", "under_odds")):
            odds = prop.get(field)
            if odds:
                key = (prop["match_key"], prop["market"], float(prop["line"]), side)
                if key not in best_props or float(odds) > float(best_props[key][field]):
                    best_props[key] = prop
    for (mkey, market, line, side), prop in best_props.items():
        odds = prop.get("over_odds") if side == "over" else prop.get("under_odds")
        if odds:
            rows.append(
                {
                    "match_key": mkey,
                    "market": market,
                    "selection": prop.get("player", ""),
                    "player": prop.get("player"),
                    "side": side,
                    "line": line,
                    "bookmaker": prop.get("bookmaker"),
                    "closing_odds": float(odds),
                    "captured_at": prop.get("captured_at") or now,
                }
            )
    return rows
