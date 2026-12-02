"""API FastAPI v3.2 no bloqueante + dashboard + scheduler de closing lines."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi import status as http_status
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import config
from collectors.colombia_scraper import capture_closing_lines, fetch_all_colombia
from collectors.injuries_b2b import fetch_back_to_back_teams, fetch_nba_injuries
from collectors.nba_stats import (
    build_player_std_snapshot,
    fetch_player_baselines,
    fetch_player_positions,
    fetch_team_advanced_metrics,
    resolve_player_entry,
)
from collectors.odds_api_contrast import fetch_odds_api_contrast
from models.hybrid_engine import run_full_analysis
from storage.db import BankrollError, Database, ExposureLimitError

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("api.server")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

db = Database(config.DB_PATH)
_refresh_lock = threading.Lock()
_refresh_state: Dict[str, Any] = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "last_error": None,
    "last_summary": None,
    "progress": 0,
    "stage": "idle",
    "message": "Sin refresco en curso",
}


def _set_progress(progress: int, stage: str, message: str) -> None:
    _refresh_state.update(
        {
            "progress": max(0, min(100, int(progress))),
            "stage": stage,
            "message": message,
        }
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _snapshot_age_hours(snapshot: Optional[Dict[str, Any]]) -> Optional[float]:
    if not snapshot or not snapshot.get("created_at"):
        return None
    try:
        created = datetime.fromisoformat(str(snapshot["created_at"]).replace("Z", "+00:00"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - created).total_seconds() / 3600.0)
    except ValueError:
        return None


def _snapshot_fresh(snapshot: Optional[Dict[str, Any]]) -> bool:
    age = _snapshot_age_hours(snapshot)
    return age is not None and age <= config.STATS_TTL_HOURS


def verify_token(request: Request) -> None:
    """Toda escritura y /api/nba/contrast exigen API_TOKEN."""
    header = request.headers.get("X-API-Token", "")
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        header = auth[7:].strip() or header
    if not config.API_TOKEN or not header or not hmac.compare_digest(header, config.API_TOKEN):
        raise HTTPException(
            status_code=http_status.HTTP_401_UNAUTHORIZED,
            detail="API_TOKEN requerido",
        )


def _props_to_odds_rows(colombia: Dict[str, Any]) -> list[Dict[str, Any]]:
    rows: list[Dict[str, Any]] = []
    for prop in colombia.get("props", []) or []:
        for side, field in (("over", "over_odds"), ("under", "under_odds")):
            odds = prop.get(field)
            if odds:
                rows.append(
                    {
                        "captured_at": prop.get("captured_at") or _now_iso(),
                        "match_key": prop["match_key"],
                        "bookmaker": prop["bookmaker"],
                        "market": prop["market"],
                        "selection": prop.get("player", ""),
                        "line": prop.get("line"),
                        "odds": float(odds),
                        "player": prop.get("player"),
                        "side": side,
                    }
                )
    return rows


def _attach_spreads(colombia: Dict[str, Any]) -> Dict[str, Any]:
    """Propaga el spread del partido a los props para blowout risk."""
    spreads: Dict[str, float] = {}
    for market in colombia.get("markets", []) or []:
        if market.get("market") != "spread" or market.get("line") is None:
            continue
        mkey = market.get("match_key")
        if market.get("selection") == market.get("home_abbr"):
            spreads[mkey] = float(market["line"])
        elif market.get("selection") == market.get("away_abbr"):
            spreads.setdefault(mkey, -float(market["line"]))
    for prop in colombia.get("props", []) or []:
        prop["spread"] = spreads.get(prop.get("match_key"), 0.0)
    return colombia


def _blocked_analysis(reason: str, colombia: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "summary": {
            "version": config.VERSION,
            "blocked_reason": reason,
            "book_counts": colombia.get("book_counts", {}),
            "events_count": len(colombia.get("events") or {}),
            "tier_a_count": 0,
            "tier_b_count": 0,
            "tier_c_count": 0,
            "parlays_count": 0,
            "needs_review_count": 0,
            "funnel": {"stages": [], "reasons": [], "top_reason": None, "unmatched_players": []},
            "unmatched_players": [],
            "scraper": colombia.get("scraper_stats", {}),
            "scraper_stage": {},
        },
        "funnel": {"stages": [], "reasons": [], "top_reason": None, "unmatched_players": []},
        "unmatched_players": [],
        "tier_a": [],
        "tier_b": [],
        "tier_c": [],
        "parlays": [],
    }


def perform_refresh(refresh_stats: bool = False) -> Dict[str, Any]:
    """Refresco completo. El lock impide ejecuciones concurrentes."""
    if not _refresh_lock.acquire(blocking=False):
        return {"ok": False, "busy": True, "message": "Ya hay un refresco en curso"}
    _refresh_state.update(
        {"running": True, "started_at": _now_iso(), "finished_at": None, "last_error": None}
    )
    _set_progress(2, "scraping", "Consultando BetPlay, Rushbet, Stake y Betano")
    started = datetime.now(timezone.utc)
    try:
        logger.info("Iniciando refresco v3.2 (stats=%s)...", refresh_stats)
        colombia = fetch_all_colombia(include_props=True)
        colombia = _attach_spreads(colombia)
        _set_progress(35, "stats", "Cargando promedios y game logs NBA")

        cached_pstats = db.get_latest_snapshot("player_stats")
        cached_tmetrics = db.get_latest_snapshot("team_metrics")
        cached_std = db.get_latest_snapshot("player_std")
        block_reason = ""
        team_metrics: Dict[str, Dict[str, float]] = {}

        if refresh_stats or not _snapshot_fresh(cached_pstats):
            player_stats = fetch_player_baselines()
            if player_stats:
                db.save_snapshot("player_stats", player_stats)
            else:
                block_reason = "player_stats vencido y descarga vacia/fallida"
                player_stats = {}
        else:
            player_stats = cached_pstats["data"]
        _set_progress(55, "std", "Calculando varianza empirica y shrinkage")

        if refresh_stats or not _snapshot_fresh(cached_tmetrics):
            team_metrics = fetch_team_advanced_metrics()
            if team_metrics:
                db.save_snapshot("team_metrics", team_metrics)
            elif not block_reason:
                block_reason = "team_metrics vencido y descarga vacia/fallida"
                team_metrics = {}
        else:
            team_metrics = cached_tmetrics["data"]

        if refresh_stats or not _snapshot_fresh(cached_std):
            if player_stats:
                cached_positions = db.get_player_positions()
                positions = fetch_player_positions(player_stats, cached_positions=cached_positions)
                db.upsert_player_positions(positions)
                missing_positions = [k for k in player_stats if k not in positions]
                logger.info(
                    "[NBAStats] posiciones tras refresh: %s/%s, faltan %s",
                    len(player_stats) - len(missing_positions),
                    len(player_stats),
                    len(missing_positions),
                )
                player_std = build_player_std_snapshot(player_stats, positions)
                if player_std:
                    db.save_snapshot("player_std", player_std)
                elif not block_reason:
                    block_reason = "player_std vacio"
                    player_std = {}
            else:
                player_std = {}
        else:
            player_std = cached_std["data"]
        _set_progress(70, "context", "Consultando lesiones y Back-to-Back")

        injuries = fetch_nba_injuries(player_stats=player_stats)
        event_dates = sorted({str(k).rsplit("_", 1)[-1] for k in (colombia.get("events") or {})})
        b2b = fetch_back_to_back_teams(event_dates or None)
        if injuries.get("error") and not block_reason:
            block_reason = f"lesiones: {injuries['error']}"
        if b2b.get("error") and not block_reason:
            block_reason = f"b2b: {b2b['error']}"
        _set_progress(82, "analysis", "Calculando edge, tiers y embudo")

        db.record_odds_batch(colombia.get("markets", []))
        db.record_odds_batch(_props_to_odds_rows(colombia))
        purged = db.purge_old_odds(config.ODDS_HISTORY_DAYS)
        if purged:
            logger.info("[DB] odds_history retenidas: %s filas eliminadas (>%s dias)", purged, config.ODDS_HISTORY_DAYS)

        bankroll = db.get_bankroll()
        if block_reason:
            analysis = _blocked_analysis(block_reason, colombia)
            logger.error("[Refresh] bloqueado: %s", block_reason)
        else:
            analysis = run_full_analysis(
                colombia_data=colombia,
                player_stats=player_stats,
                team_metrics=team_metrics,
                injuries=injuries,
                b2b_info=b2b,
                bankroll_cop=float(bankroll["current_cop"]) + float(bankroll.get("in_play_cop") or 0.0),
                player_std=player_std,
                risk_context={
                    "daily_exposure_cop": bankroll.get("daily_exposure_cop", 0),
                    "pending_cop": bankroll.get("in_play_cop", 0),
                    "initial_cop": bankroll.get("initial_cop", 0),
                    "current_cop": bankroll.get("current_cop", 0),
                    "player_exposure": bankroll.get("player_exposure", {}),
                    "market_exposure": bankroll.get("market_exposure", {}),
                },
            )
        analysis["summary"]["book_errors"] = colombia.get("errors", {})
        analysis["summary"]["refresh_seconds"] = round((datetime.now(timezone.utc) - started).total_seconds(), 2)
        _set_progress(94, "saving", "Guardando snapshots")

        db.save_snapshot("colombia_raw", colombia)
        db.save_snapshot("injuries", injuries)
        db.save_snapshot("b2b", b2b)
        db.save_snapshot("picks", analysis)
        _refresh_state["last_summary"] = analysis.get("summary")
        logger.info(
            "Refresco completado: events=%s tiers A/B/C=%s/%s/%s top_reason=%s",
            analysis.get("summary", {}).get("events_count"),
            analysis.get("summary", {}).get("tier_a_count"),
            analysis.get("summary", {}).get("tier_b_count"),
            analysis.get("summary", {}).get("tier_c_count"),
            (analysis.get("summary", {}).get("funnel", {}) or {}).get("top_reason"),
        )
        _set_progress(100, "done", "Refresco completado")
        return {"ok": True, "summary": analysis.get("summary", {})}
    except Exception as exc:
        logger.exception("Refresco fallo: %s", exc)
        _refresh_state["last_error"] = str(exc)
        _set_progress(100, "error", f"Error: {exc}")
        return {"ok": False, "error": str(exc)}
    finally:
        _refresh_state["running"] = False
        _refresh_state["finished_at"] = _now_iso()
        _refresh_lock.release()


def _background_refresh(refresh_stats: bool) -> None:
    try:
        perform_refresh(refresh_stats=refresh_stats)
    except Exception:
        logger.exception("Background refresh fallo")


def _parse_start(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts > 10_000_000_000:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip().replace("Z", "+00:00")
    if text.isdigit() and len(text) >= 10:
        return _parse_start(float(text))
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _due_match_keys(snapshot: Optional[Dict[str, Any]], now: Optional[datetime] = None) -> set[str]:
    if not snapshot:
        return set()
    now = now or datetime.now(timezone.utc)
    due: set[str] = set()
    for mkey, ev in (snapshot.get("data", {}).get("events") or {}).items():
        start = _parse_start(ev.get("start_time"))
        if not start:
            continue
        seconds = (start - now).total_seconds()
        if 0 <= seconds <= config.CLOSING_LOOKAHEAD_MIN * 60:
            due.add(mkey)
    return due


async def _closing_scheduler() -> None:
    """Captura cierre una vez por partido/dia y solo para partidos proximos."""
    captured: set[tuple[str, str]] = set()
    while True:
        try:
            snap = db.get_latest_snapshot("colombia_raw")
            due = _due_match_keys(snap)
            due = {
                mkey
                for mkey in due
                if (str(mkey).rsplit("_", 1)[-1], mkey) not in captured
            }
            if due:
                logger.info("[CLV] Capturando cierre para %s partidos", len(due))
                data = await asyncio.to_thread(fetch_all_colombia, True, due)
                rows: list[Dict[str, Any]] = []
                for mkey in due:
                    rows.extend(capture_closing_lines(mkey, colombia_data=data))
                saved = await asyncio.to_thread(db.save_closing_lines, rows)
                for mkey in due:
                    captured.add((str(mkey).rsplit("_", 1)[-1], mkey))
                logger.info("[CLV] Closing lines guardadas: %s", saved)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[CLV] scheduler error")
        await asyncio.sleep(config.CLOSING_POLL_SECONDS)


async def _auto_refresh_scheduler() -> None:
    if not config.AUTO_REFRESH:
        return
    while True:
        try:
            await asyncio.sleep(max(60, config.REFRESH_INTERVAL_MIN * 60))
            if _refresh_lock.locked():
                continue
            logger.info("[AUTO] refresh programado cada %s min", config.REFRESH_INTERVAL_MIN)
            await asyncio.to_thread(perform_refresh, False)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[AUTO] refresh fallo")


@asynccontextmanager
async def lifespan(app: FastAPI):
    tasks = []
    if config.ENABLE_CLOSING_SCHEDULER:
        tasks.append(asyncio.create_task(_closing_scheduler()))
    if config.AUTO_REFRESH:
        tasks.append(asyncio.create_task(_auto_refresh_scheduler()))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task


app = FastAPI(
    title="NBA Quant Colombia API v3.2",
    description="API propia + dashboard en tiempo real + CLV + control de exposicion",
    version=config.VERSION,
    lifespan=lifespan,
)
os.makedirs(STATIC_DIR, exist_ok=True)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.ALLOWED_HOSTS)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class BetCreate(BaseModel):
    match_name: str
    bookmaker: str
    market: str
    selection: str
    odds: float = Field(gt=1.0)
    stake_cop: float = Field(gt=0)
    tier: str = "B"
    match_key: Optional[str] = None
    market_code: Optional[str] = None
    player: Optional[str] = None
    side: Optional[str] = None
    line: Optional[float] = None


class BetSettle(BaseModel):
    result: str


class BankrollUpdate(BaseModel):
    current_cop: float = Field(ge=0)


@app.get("/")
def dashboard():
    index = STATIC_DIR / "index.html"
    if not index.exists():
        raise HTTPException(status_code=404, detail="Dashboard no instalado")
    return FileResponse(str(index))


@app.get("/health")
def health():
    return {"status": "ok", "version": config.VERSION, "refresh": _refresh_state}


@app.post("/api/nba/refresh", status_code=http_status.HTTP_202_ACCEPTED)
def api_refresh(
    background_tasks: BackgroundTasks,
    refresh_stats: bool = False,
    _: None = Depends(verify_token),
):
    if _refresh_lock.locked():
        raise HTTPException(status_code=409, detail="Ya hay un refresco en curso")
    background_tasks.add_task(_background_refresh, refresh_stats)
    return {"ok": True, "accepted": True, "message": "Refresco en background"}


@app.get("/api/nba/refresh/status")
def api_refresh_status():
    return _refresh_state


def _require_snapshot(kind: str) -> Dict[str, Any]:
    snap = db.get_latest_snapshot(kind)
    if not snap:
        raise HTTPException(
            status_code=404,
            detail=f"No hay snapshot '{kind}'. Ejecuta POST /api/nba/refresh.",
        )
    return snap


@app.get("/api/nba/contrast")
def api_contrast(_: None = Depends(verify_token)):
    snap = _require_snapshot("colombia_raw")
    return fetch_odds_api_contrast(snap["data"].get("markets", []))


@app.get("/api/nba/events")
def api_events():
    snap = _require_snapshot("colombia_raw")
    return {"updated_at": snap["created_at"], "events": snap["data"].get("events", {})}


@app.get("/api/nba/markets")
def api_markets(bookmaker: Optional[str] = None, market: Optional[str] = None):
    snap = _require_snapshot("colombia_raw")
    items = snap["data"].get("markets", [])
    if bookmaker:
        items = [x for x in items if str(x.get("bookmaker", "")).lower() == bookmaker.lower()]
    if market:
        items = [x for x in items if str(x.get("market", "")).lower() == market.lower()]
    return {"updated_at": snap["created_at"], "count": len(items), "markets": items}


@app.get("/api/nba/props")
def api_props(bookmaker: Optional[str] = None, player: Optional[str] = None):
    snap = _require_snapshot("colombia_raw")
    items = snap["data"].get("props", [])
    if bookmaker:
        items = [x for x in items if str(x.get("bookmaker", "")).lower() == bookmaker.lower()]
    if player:
        items = [x for x in items if player.lower() in str(x.get("player", "")).lower()]
    return {"updated_at": snap["created_at"], "count": len(items), "props": items}


@app.get("/api/nba/odds-history")
def api_odds_history(
    match_key: Optional[str] = None,
    market: Optional[str] = None,
    line: Optional[float] = None,
    player: Optional[str] = None,
    limit: int = 120,
):
    rows = db.get_odds_history(
        match_key=match_key,
        market=market,
        line=line,
        player=player,
        limit=limit,
    )
    return {"count": len(rows), "history": rows}


@app.get("/api/nba/player/{player_name}")
def api_player_detail(player_name: str):
    stats_snap = db.get_latest_snapshot("player_stats")
    if not stats_snap:
        raise HTTPException(status_code=404, detail="Sin snapshot de jugadores")
    player_stats = stats_snap["data"]
    key, entry = resolve_player_entry(player_stats, player_name)
    if not key or not entry:
        raise HTTPException(status_code=404, detail="Jugador no encontrado en nba_api")
    std_snap = db.get_latest_snapshot("player_std")
    std_entry = (std_snap["data"] if std_snap else {}).get(key, {})
    return {
        "player": entry.get("player"),
        "canonical_player": entry.get("canonical_player"),
        "player_id": entry.get("player_id"),
        "team": entry.get("team"),
        "position": entry.get("position"),
        "gp": entry.get("gp"),
        "gp_l10": entry.get("gp_l10"),
        "gp_l5": entry.get("gp_l5"),
        "min_season": entry.get("min_season"),
        "season": entry.get("season", {}),
        "l10": entry.get("l10", {}),
        "l5": entry.get("l5", {}),
        "game_logs": entry.get("game_logs", {}),
        "minutes_logs": entry.get("minutes_logs", []),
        "game_dates": entry.get("game_dates", []),
        "std": std_entry.get("stats", {}),
    }


@app.get("/api/nba/injuries")
def api_injuries(team: Optional[str] = None):
    snap = _require_snapshot("injuries")
    by_team = snap["data"].get("by_team", {})
    if team:
        return {"updated_at": snap["created_at"], "team": team.upper(), "injuries": by_team.get(team.upper(), [])}
    return {"updated_at": snap["created_at"], "by_team": by_team}


@app.get("/api/nba/b2b")
def api_b2b():
    snap = _require_snapshot("b2b")
    return {"updated_at": snap["created_at"], **snap["data"]}


def _pick_is_current(pick: Dict[str, Any], now: datetime) -> bool:
    start = _parse_start((pick or {}).get("start_time"))
    return bool(start and start > now)


@app.get("/api/nba/picks")
def api_picks():
    snap = _require_snapshot("picks")
    payload = {"updated_at": snap["created_at"], **snap["data"]}
    summary = payload.get("summary") or {}
    payload.setdefault("unmatched_players", summary.get("unmatched_players", []))
    now = datetime.now(timezone.utc)
    age = _snapshot_age_hours(snap)
    age_min = age * 60 if age is not None else None
    tiers = ("tier_a", "tier_b", "tier_c")
    for key in tiers:
        payload.setdefault(key, [])
    payload.setdefault("parlays", [])
    has_picks = any(payload.get(t) for t in tiers) or bool(payload.get("parlays"))
    stale_reason = ""

    if age_min is None or age_min > config.PICKS_MAX_AGE_MIN:
        stale_reason = f"snapshot con mas de {config.PICKS_MAX_AGE_MIN} min"
        for key in tiers:
            payload[key] = []
        payload["parlays"] = []
    else:
        filtered: Dict[str, list] = {}
        for key in tiers:
            filtered[key] = [
                p for p in (payload.get(key) or [])
                if _pick_is_current(p, now)
            ]
        payload.update(filtered)
        payload["parlays"] = [
            par for par in (payload.get("parlays") or [])
            if par.get("legs") and all(_pick_is_current(leg, now) for leg in par["legs"])
        ]
        if has_picks and not any(payload.get(t) for t in tiers) and not payload["parlays"]:
            stale_reason = "todos los picks son de partidos iniciados o sin start_time valido"

    if stale_reason:
        payload["stale"] = True
        payload["stale_reason"] = stale_reason
    else:
        payload["stale"] = False
        payload["stale_reason"] = ""
    if summary:
        summary["tier_a_count"] = len(payload.get("tier_a") or [])
        summary["tier_b_count"] = len(payload.get("tier_b") or [])
        summary["tier_c_count"] = len(payload.get("tier_c") or [])
        summary["parlays_count"] = len(payload.get("parlays") or [])
        summary["stale"] = payload["stale"]
        summary["stale_reason"] = stale_reason
    return payload


@app.get("/api/bankroll")
def api_bankroll():
    return db.get_bankroll()


@app.post("/api/bankroll")
def api_set_bankroll(body: BankrollUpdate, _: None = Depends(verify_token)):
    db.set_bankroll(body.current_cop)
    return db.get_bankroll()


@app.get("/api/bets")
def api_list_bets(status: Optional[str] = None, limit: int = 20):
    return {"bets": db.list_bets(status=status, limit=min(max(limit, 1), 200))}


@app.post("/api/bets")
def api_create_bet(body: BetCreate, _: None = Depends(verify_token)):
    try:
        bet_id = db.add_bet(
            match_name=body.match_name,
            bookmaker=body.bookmaker,
            market=body.market,
            selection=body.selection,
            odds=body.odds,
            stake_cop=body.stake_cop,
            tier=body.tier,
            match_key=body.match_key,
            market_code=body.market_code,
            player=body.player,
            side=body.side,
            line=body.line,
        )
    except ExposureLimitError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except BankrollError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "bet_id": bet_id, "bankroll": db.get_bankroll()}


@app.post("/api/bets/{bet_id}/settle")
def api_settle_bet(bet_id: int, body: BetSettle, _: None = Depends(verify_token)):
    try:
        res = db.settle_bet(bet_id, body.result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not res:
        raise HTTPException(status_code=404, detail="Apuesta no encontrada o ya liquidada")
    return {"ok": True, "bet": res, "bankroll": db.get_bankroll()}


@app.get("/api/clv")
def api_clv():
    return db.get_clv_summary()


@app.get("/api/clv/{bet_id}")
def api_clv_bet(bet_id: int):
    try:
        return db.compute_clv(bet_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/exposure")
def api_exposure():
    return {
        "bankroll": db.get_bankroll(),
        "pending": db.pending_exposure(),
        "limits": {
            "MAX_STAKE_PCT": config.MAX_STAKE_PCT,
            "MAX_DAILY_EXPOSURE_PCT": config.MAX_DAILY_EXPOSURE_PCT,
            "MAX_PLAYER_EXPOSURE_PCT": config.MAX_PLAYER_EXPOSURE_PCT,
            "MAX_MARKET_EXPOSURE_PCT": config.MAX_MARKET_EXPOSURE_PCT,
        },
    }
