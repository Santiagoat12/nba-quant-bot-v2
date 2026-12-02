import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
import api.server as server
from collectors import colombia_scraper as scraper
from collectors import injuries_b2b
from collectors.odds_api_contrast import fetch_odds_api_contrast
from models import hybrid_engine
from storage.db import Database


def test_clv_filters_by_side(tmp_path):
    db = Database(str(tmp_path / "side.sqlite"))
    bet_id = db.add_bet(
        "NBA", "BetPlay", "player_points", "LeBron", 1.95, 500, "A",
        match_key="BOS_vs_LAL_2026-12-02", market_code="player_points",
        player="LeBron", side="over", line=24.5,
    )
    db.save_closing_lines([
        {"match_key": "BOS_vs_LAL_2026-12-02", "market": "player_points", "selection": "LeBron",
         "player": "LeBron", "side": "over", "line": 24.5, "closing_odds": 1.80},
        {"match_key": "BOS_vs_LAL_2026-12-02", "market": "player_points", "selection": "LeBron",
         "player": "LeBron", "side": "under", "line": 24.5, "closing_odds": 2.00},
    ])
    assert db.compute_clv(bet_id)["clv_pct"] == pytest.approx(8.333, abs=0.01)


def test_betano_signed_handicap_and_start_epoch():
    event = {
        "name": "Philadelphia 76ers - Denver Nuggets",
        "startTime": 1796184000000,
        "participants": [
            {"name": "Philadelphia 76ers", "isHome": True},
            {"name": "Denver Nuggets", "isHome": False},
        ],
        "markets": [
            {"type": "HACP", "name": "Hándicap", "selections": [
                {"name": "Philadelphia 76ers -3.5", "price": 1.90},
                {"name": "Philadelphia 76ers -76.0", "price": 1.90},
            ]},
            {"type": "H2H", "name": "Ganador", "selections": [{"name": "X", "price": 1.90}]},
        ],
    }
    events, markets = scraper._parse_betano_events([event])
    assert events
    ev = next(iter(events.values()))
    assert ev["start_time"].startswith("2026-12-02T") or ev["start_time"].startswith("2026-12-03T")
    spreads = [m for m in markets if m["market"] == "spread"]
    assert [m["line"] for m in spreads] == [-3.5]
    assert not [m for m in markets if m["selection"] == "X"]


def test_merge_prefers_parseable_start():
    events = {}
    scraper._merge_event(events, "K", {"start_time": ""})
    scraper._merge_event(events, "K", {"start_time": "2026-12-02T00:00:00+00:00"})
    assert events["K"]["start_time"].startswith("2026-12-02")


def test_game_picks_are_disabled_by_default(monkeypatch):
    monkeypatch.setattr(config, "ENABLE_GAME_PICKS", False)
    market = {
        "match_key": "DEN_vs_PHI_2026-12-02", "match_name": "Denver @ Philadelphia",
        "home_abbr": "PHI", "away_abbr": "DEN", "market": "moneyline",
        "selection": "PHI", "line": None, "odds": 1.80, "bookmaker": "Stake",
    }
    assert hybrid_engine.evaluate_game_markets(
        [market, {**market, "bookmaker": "Betano"}], {}, {"b2b_teams": ["PHI"]}, {"by_team": {}}, 100000
    ) == []


def test_out_player_blocks_props():
    stats = {
        "old out": {
            "player": "Old Out", "team": "LAL", "position": "PF", "gp": 10,
            "gp_l10": 10, "gp_l5": 5, "min_season": 30, "min_l10": 30, "min_l5": 30,
            "season": {"player_points": 15}, "l10": {"player_points": 15},
            "l5": {"player_points": 15}, "game_logs": {"player_points": [12] * 10},
        }
    }
    prop = {
        "match_key": "BOS_vs_LAL_2026-12-02", "match_name": "Lakers @ Celtics",
        "home_abbr": "BOS", "away_abbr": "LAL", "bookmaker": "BetPlay",
        "player": "Old Out", "market": "player_points", "line": 14.5,
        "over_odds": 1.9, "under_odds": 1.95, "is_live": False,
    }
    funnel = hybrid_engine.Funnel()
    assert hybrid_engine.evaluate_player_props(
        [prop], stats, {}, {"by_team": {"LAL": [{"player": "Old Out", "status": "OUT", "position": "PF", "minutes": 30}]},
                            "by_player": {"old out": {"player": "Old Out", "status": "OUT"}}},
        {"b2b_teams": []}, 100000, diagnostics=funnel,
    ) == []
    assert funnel.as_dict()["reasons"][0]["reason"] == "player_out"


def test_team_mismatch_is_rejected():
    stats = {
        "lebron james": {
            "player": "LeBron James", "team": "MIA", "position": "SF", "gp": 10,
            "gp_l10": 10, "gp_l5": 5, "min_season": 35, "min_l10": 35, "min_l5": 35,
            "season": {"player_points": 25}, "l10": {"player_points": 25},
            "l5": {"player_points": 25}, "game_logs": {"player_points": [20] * 10},
        }
    }
    prop = {
        "match_key": "BOS_vs_LAL_2026-12-02", "match_name": "Lakers @ Celtics",
        "home_abbr": "BOS", "away_abbr": "LAL", "bookmaker": "BetPlay",
        "player": "LeBron James", "market": "player_points", "line": 24.5,
        "over_odds": 1.9, "under_odds": 1.95, "is_live": False,
    }
    funnel = hybrid_engine.Funnel()
    assert hybrid_engine.evaluate_player_props(
        [prop], stats, {}, {"by_team": {}, "by_player": {}}, {"b2b_teams": []}, 100000,
        diagnostics=funnel,
    ) == []
    assert funnel.as_dict()["reasons"][0]["reason"] == "team_mismatch"


def test_out_player_blocks_but_does_not_bump():
    bump = hybrid_engine.compute_injury_bump(
        "PF", [{"player": "Old Out", "status": "OUT", "position": "C", "minutes": 30}], 30
    )
    assert bump["bump"] == 1.0
    assert bump["freed_minutes"] == 0


def test_cumulative_risk_consumption():
    ctx = {
        "current_cop": 10000, "pending_cop": 0, "daily_exposure_cop": 0,
        "player_exposure": {}, "market_exposure": {},
    }
    assert hybrid_engine._risk_remaining(ctx, "p", "m") == pytest.approx(500)
    hybrid_engine._consume_risk(ctx, "p", "m", 500)
    assert hybrid_engine._risk_remaining(ctx, "p2", "m2") == pytest.approx(500)
    hybrid_engine._consume_risk(ctx, "p2", "m2", 500)
    hybrid_engine._consume_risk(ctx, "p3", "m3", 500)
    assert hybrid_engine._risk_remaining(ctx, "p4", "m4") == 0


def test_contrast_errors_do_not_leak_url_or_body(monkeypatch):
    class Response:
        ok = False
        status_code = 500
        text = "secret body https://api.the-odds-api.com/?apiKey=SECRET"

    monkeypatch.setattr("collectors.odds_api_contrast.requests.get", lambda *a, **k: Response())
    monkeypatch.setattr(config, "ODDS_API_KEY", "SECRET")
    result = fetch_odds_api_contrast([])
    text = json.dumps(result)
    assert "SECRET" not in text
    assert "api.the-odds-api" not in text
    assert result["status"] == 500


def test_b2b_scoreboard_error_is_returned(monkeypatch):
    def broken(date_str, errors=None):
        if errors is not None:
            errors.append("scoreboard 20261202: 500")
        return set()

    monkeypatch.setattr(injuries_b2b, "_get_teams_on_date", broken)
    data = injuries_b2b.fetch_back_to_back_teams(["2026-12-02"])
    assert data.get("error")


def test_stale_stats_download_failure_blocks_without_overwrite(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "ttl.sqlite"))
    db.save_snapshot("player_stats", {"old": {"player": "Old", "team": "LAL"}})
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "fetch_all_colombia", lambda *a, **kwargs: {
        "events": {}, "markets": [], "props": [], "book_counts": {}, "errors": {},
    })
    monkeypatch.setattr(server, "_snapshot_fresh", lambda snap: False)
    monkeypatch.setattr(server, "fetch_player_baselines", lambda: {})
    monkeypatch.setattr(server, "fetch_team_advanced_metrics", lambda: {})
    monkeypatch.setattr(server, "fetch_player_positions", lambda *a, **k: {})
    monkeypatch.setattr(server, "build_player_std_snapshot", lambda *a, **k: {})
    monkeypatch.setattr(server, "fetch_nba_injuries", lambda **k: {"by_team": {}, "by_player": {}})
    monkeypatch.setattr(server, "fetch_back_to_back_teams", lambda *a, **k: {"b2b_teams": []})
    result = server.perform_refresh(False)
    assert result["ok"] is True
    assert "player_stats" in result["summary"]["blocked_reason"]
    assert db.get_latest_snapshot("player_stats")["data"] == {"old": {"player": "Old", "team": "LAL"}}


def test_fresh_stats_are_not_refetched(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "fresh.sqlite"))
    db.save_snapshot("player_stats", {"ok": {"player": "X", "team": "LAL"}})
    db.save_snapshot("team_metrics", {"LAL": {"pace": 100, "def_rtg": 110}})
    db.save_snapshot("player_std", {"ok": {"position": "SF"}})
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "fetch_all_colombia", lambda *a, **kwargs: {
        "events": {}, "markets": [], "props": [], "book_counts": {}, "errors": {},
    })
    monkeypatch.setattr(server, "_snapshot_fresh", lambda snap: True)
    called = {"n": 0}

    def bad(*a, **k):
        called["n"] += 1
        raise AssertionError("no debe descargar stats vigentes")

    monkeypatch.setattr(server, "fetch_player_baselines", bad)
    monkeypatch.setattr(server, "fetch_team_advanced_metrics", bad)
    monkeypatch.setattr(server, "fetch_player_positions", bad)
    monkeypatch.setattr(server, "fetch_nba_injuries", lambda **k: {"by_team": {}, "by_player": {}})
    monkeypatch.setattr(server, "fetch_back_to_back_teams", lambda *a, **k: {"b2b_teams": []})
    server.perform_refresh(False)
    assert called["n"] == 0


def test_collector_error_blocks_picks(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "blocked.sqlite"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "fetch_all_colombia", lambda *a, **kwargs: {
        "events": {}, "markets": [], "props": [], "book_counts": {}, "errors": {},
    })
    monkeypatch.setattr(server, "_snapshot_fresh", lambda snap: True)
    snap = {"ok": {"player": "X", "team": "LAL", "season": {"player_points": 20}}}
    db.save_snapshot("player_stats", snap)
    db.save_snapshot("team_metrics", {"LAL": {"pace": 100, "def_rtg": 110}})
    db.save_snapshot("player_std", {"ok": {"position": "SF"}})
    monkeypatch.setattr(server, "fetch_nba_injuries", lambda **k: {"by_team": {}, "by_player": {}, "error": "ESPN 500"})
    monkeypatch.setattr(server, "fetch_back_to_back_teams", lambda *a, **k: {"b2b_teams": []})
    result = server.perform_refresh(False)
    assert "lesiones" in result["summary"]["blocked_reason"]
    assert result["summary"]["tier_a_count"] == 0


def test_kambi_zero_freshness_disables_filter(monkeypatch):
    monkeypatch.setattr(config, "KAMBI_FRESHNESS_SECONDS", 0)
    assert scraper._is_fresh("2020-01-01T00:00:00+00:00") is True


def test_requirements_are_pinned_as_requested():
    req = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text(encoding="utf-8").splitlines()
    expected = {
        "curl_cffi==0.17.0", "fastapi==0.165.0", "httpx==0.28.1", "nba_api==1.12.0",
        "numpy==2.5.5", "pydantic==2.14.4", "python-telegram-bot==22.8",
        "scipy==1.18.1", "uvicorn[standard]==0.55.0",
    }
    assert expected <= set(req)


def test_injuries_do_not_carry_usage_rate(monkeypatch):
    payload = {"injuries": [{"displayName": "LAL", "injuries": [
        {"athlete": {"displayName": "X", "position": {"abbreviation": "PG"}},
         "status": "Questionable", "date": datetime.now(timezone.utc).isoformat()}
    ]}]}

    class R:
        data = payload

    monkeypatch.setattr(injuries_b2b, "http_get_json", lambda *a, **k: R())
    data = injuries_b2b.fetch_nba_injuries(player_stats={})
    assert "usage_rate" not in next(iter(data["by_player"].values()))


def test_bot_alias_scoring_is_deterministic():
    root = Path(__file__).resolve().parents[1]
    code = (
        "from utils.player_aliases import match_player\n"
        "assert match_player('Jaren Jackson Jr.', ['Jaren Jackson Jr.']) == 'Jaren Jackson Jr.'\n"
        "assert match_player('Marcus Morris', ['Marcus Smart']) is None\n"
    )
    for seed in ("1", "2", "3"):
        env = dict(os.environ, PYTHONHASHSEED=seed, PYTHONPATH=str(root))
        subprocess.run([sys.executable, "-c", code], check=True, env=env, cwd=str(root))
