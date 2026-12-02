import logging
from typing import Optional
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

import config
from collectors.colombia_scraper import fetch_all_colombia
from collectors.injuries_b2b import fetch_back_to_back_teams, fetch_nba_injuries
from collectors.nba_stats import fetch_player_baselines, fetch_team_advanced_metrics
from collectors.odds_api_contrast import fetch_odds_api_contrast
from models.hybrid_engine import run_full_analysis
from storage.db import Database

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("api.server")

app = FastAPI(
    title="NBA Quant Colombia API v2.2",
    description="API propia (BetPlay, Rushbet, Stake CO, Betano CO + nba_api Shrinkage + Lesiones + B2B + Contraste Sharp opcional)",
    version="2.2.0",
)

db = Database(config.DB_PATH)


class BetCreate(BaseModel):
    match_name: str
    bookmaker: str
    market: str
    selection: str
    odds: float
    stake_cop: float
    tier: str = "B"


class BetSettle(BaseModel):
    result: str


class BankrollUpdate(BaseModel):
    current_cop: float


def perform_refresh(refresh_stats: bool = False):
    logger.info("Iniciando refresco completo de casas CO + lesiones + B2B...")
    colombia = fetch_all_colombia(include_props=True)
    injuries = fetch_nba_injuries()
    b2b = fetch_back_to_back_teams()

    cached_pstats = db.get_latest_snapshot("player_stats")
    cached_tmetrics = db.get_latest_snapshot("team_metrics")

    if refresh_stats or not cached_pstats:
        player_stats = fetch_player_baselines()
        if player_stats:
            db.save_snapshot("player_stats", player_stats)
    else:
        player_stats = cached_pstats["data"]

    if refresh_stats or not cached_tmetrics:
        team_metrics = fetch_team_advanced_metrics()
        if team_metrics:
            db.save_snapshot("team_metrics", team_metrics)
    else:
        team_metrics = cached_tmetrics["data"]

    db.record_odds_batch(colombia.get("markets", []))

    bankroll = db.get_bankroll()
    analysis = run_full_analysis(
        colombia_data=colombia,
        player_stats=player_stats,
        team_metrics=team_metrics,
        injuries=injuries,
        b2b_info=b2b,
        bankroll_cop=bankroll["current_cop"],
    )

    db.save_snapshot("colombia_raw", colombia)
    db.save_snapshot("injuries", injuries)
    db.save_snapshot("b2b", b2b)
    db.save_snapshot("picks", analysis)
    return analysis


@app.get("/health")
def health():
    return {"status": "ok", "version": "2.2.0"}


@app.post("/api/nba/refresh")
def api_refresh(refresh_stats: bool = False):
    analysis = perform_refresh(refresh_stats=refresh_stats)
    return {"ok": True, "summary": analysis["summary"]}


@app.get("/api/nba/contrast")
def api_contrast():
    snap = db.get_latest_snapshot("colombia_raw")
    if not snap:
        perform_refresh(refresh_stats=True)
        snap = db.get_latest_snapshot("colombia_raw")
    return fetch_odds_api_contrast(snap["data"].get("markets", []))


@app.get("/api/nba/events")
def api_events():
    snap = db.get_latest_snapshot("colombia_raw")
    if not snap:
        perform_refresh(refresh_stats=True)
        snap = db.get_latest_snapshot("colombia_raw")
    return {"updated_at": snap["created_at"], "events": snap["data"].get("events", {})}


@app.get("/api/nba/markets")
def api_markets(bookmaker: Optional[str] = None, market: Optional[str] = None):
    snap = db.get_latest_snapshot("colombia_raw")
    if not snap:
        perform_refresh(refresh_stats=True)
        snap = db.get_latest_snapshot("colombia_raw")
    items = snap["data"].get("markets", [])
    if bookmaker:
        items = [x for x in items if x["bookmaker"].lower() == bookmaker.lower()]
    if market:
        items = [x for x in items if x["market"].lower() == market.lower()]
    return {"updated_at": snap["created_at"], "count": len(items), "markets": items}


@app.get("/api/nba/props")
def api_props(bookmaker: Optional[str] = None, player: Optional[str] = None):
    snap = db.get_latest_snapshot("colombia_raw")
    if not snap:
        perform_refresh(refresh_stats=True)
        snap = db.get_latest_snapshot("colombia_raw")
    items = snap["data"].get("props", [])
    if bookmaker:
        items = [x for x in items if x["bookmaker"].lower() == bookmaker.lower()]
    if player:
        items = [x for x in items if player.lower() in x["player"].lower()]
    return {"updated_at": snap["created_at"], "count": len(items), "props": items}


@app.get("/api/nba/injuries")
def api_injuries(team: Optional[str] = None):
    snap = db.get_latest_snapshot("injuries")
    if not snap:
        inj = fetch_nba_injuries()
        db.save_snapshot("injuries", inj)
        snap = db.get_latest_snapshot("injuries")
    by_team = snap["data"].get("by_team", {})
    if team:
        return {"updated_at": snap["created_at"], "team": team.upper(), "injuries": by_team.get(team.upper(), [])}
    return {"updated_at": snap["created_at"], "by_team": by_team}


@app.get("/api/nba/b2b")
def api_b2b():
    snap = db.get_latest_snapshot("b2b")
    if not snap:
        b2b = fetch_back_to_back_teams()
        db.save_snapshot("b2b", b2b)
        snap = db.get_latest_snapshot("b2b")
    return {"updated_at": snap["created_at"], **snap["data"]}


@app.get("/api/nba/picks")
def api_picks():
    snap = db.get_latest_snapshot("picks")
    if not snap:
        perform_refresh(refresh_stats=True)
        snap = db.get_latest_snapshot("picks")
    return {"updated_at": snap["created_at"], **snap["data"]}


@app.get("/api/bankroll")
def api_bankroll():
    return db.get_bankroll()


@app.post("/api/bankroll")
def api_set_bankroll(body: BankrollUpdate):
    db.set_bankroll(body.current_cop)
    return db.get_bankroll()


@app.get("/api/bets")
def api_list_bets(status: Optional[str] = None, limit: int = 20):
    return {"bets": db.list_bets(status=status, limit=limit)}


@app.post("/api/bets")
def api_create_bet(body: BetCreate):
    bet_id = db.add_bet(
        match_name=body.match_name,
        bookmaker=body.bookmaker,
        market=body.market,
        selection=body.selection,
        odds=body.odds,
        stake_cop=body.stake_cop,
        tier=body.tier,
    )
    return {"ok": True, "bet_id": bet_id, "bankroll": db.get_bankroll()}


@app.post("/api/bets/{bet_id}/settle")
def api_settle_bet(bet_id: int, body: BetSettle):
    try:
        res = db.settle_bet(bet_id, body.result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not res:
        raise HTTPException(status_code=404, detail="Apuesta no encontrada o ya liquidada")
    return {"ok": True, "bet": res, "bankroll": db.get_bankroll()}
