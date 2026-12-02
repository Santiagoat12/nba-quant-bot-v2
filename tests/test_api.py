import pytest
from fastapi.testclient import TestClient

import config
import api.server as server
from storage.db import Database


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "api.sqlite"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "API_HOST", "127.0.0.1")
    monkeypatch.setattr(config, "API_TOKEN", "test-token")
    with TestClient(
        server.app,
        headers={"X-API-Token": "test-token", "Host": "127.0.0.1"},
    ) as test_client:
        yield test_client, db


def test_health_and_dashboard(client):
    test_client, _ = client
    health = test_client.get("/health")
    assert health.status_code == 200
    assert health.json()["version"] == config.VERSION
    root = test_client.get("/")
    assert root.status_code == 200
    assert "NBA Quant Bot" in root.text


def test_get_without_snapshot_returns_404(client):
    test_client, _ = client
    response = test_client.get("/api/nba/picks")
    assert response.status_code == 404
    assert "refresh" in response.json()["detail"].lower()


def test_write_endpoint_auth(client, monkeypatch):
    test_client, _ = client
    ok = test_client.post(
        "/api/bets",
        json={
            "match_name": "NBA",
            "bookmaker": "BetPlay",
            "market": "Puntos",
            "selection": "LeBron over",
            "odds": 1.8,
            "stake_cop": 500,
            "tier": "A",
        },
    )
    assert ok.status_code == 200

    monkeypatch.setattr(config, "API_TOKEN", "secret-token")
    denied = test_client.post("/api/bankroll", json={"current_cop": 10000})
    assert denied.status_code == 401
    allowed = test_client.post(
        "/api/bankroll", json={"current_cop": 10000}, headers={"X-API-Token": "secret-token"}
    )
    assert allowed.status_code == 200


def test_contrast_requires_token(client):
    test_client, _ = client
    response = test_client.get("/api/nba/contrast", headers={"X-API-Token": "wrong"})
    assert response.status_code == 401


def test_bet_limit_returns_409(client):
    test_client, _ = client
    response = test_client.post(
        "/api/bets",
        json={
            "match_name": "NBA",
            "bookmaker": "BetPlay",
            "market": "Puntos",
            "selection": "LeBron over",
            "odds": 1.8,
            "stake_cop": 5000,
            "tier": "A",
        },
    )
    assert response.status_code == 409


def test_picks_served_after_snapshot(client):
    test_client, db = client
    db.save_snapshot(
        "picks",
        {
            "summary": {
                "version": "3.2.0",
                "funnel": {
                    "stages": [{"key": "captured", "label": "Lineas capturadas", "count": 10, "pct_of_captured": 100.0}],
                    "reasons": [{"reason": "no_tier", "count": 9, "pct": 90.0}],
                    "top_reason": {"reason": "no_tier", "count": 9, "pct": 90.0},
                    "unmatched_players": [{"player": "X", "count": 1, "books": ["BetPlay"]}],
                },
                "unmatched_players": [{"player": "X", "count": 1, "books": ["BetPlay"]}],
            },
            "tier_a": [{"selection": "x", "match_key": "A_vs_B_2026-12-02", "start_time": "2099-01-01T00:00:00+00:00"}],
            "tier_b": [],
            "tier_c": [],
            "parlays": [],
        },
    )
    response = test_client.get("/api/nba/picks")
    assert response.status_code == 200
    body = response.json()
    assert body["tier_a"][0]["selection"] == "x"
    assert body["updated_at"]
    assert body["summary"]["funnel"]["top_reason"]["reason"] == "no_tier"
    assert body["unmatched_players"][0]["player"] == "X"


def _pick(start, name="x", mkey="A_vs_B_2026-12-02"):
    return {"selection": name, "match_key": mkey, "start_time": start}


def test_picks_stale_when_snapshot_old(client, monkeypatch):
    test_client, db = client
    db.save_snapshot("picks", {"tier_a": [_pick("2099-01-01T00:00:00+00:00")], "tier_b": [], "tier_c": [], "parlays": []})
    monkeypatch.setattr(server, "_snapshot_age_hours", lambda snap: 31 / 60)
    body = test_client.get("/api/nba/picks").json()
    assert body["stale"] is True
    assert body["tier_a"] == []
    assert "30" in body["stale_reason"]


def test_picks_stale_when_started_and_unknown_start(client):
    test_client, db = client
    db.save_snapshot("picks", {
        "tier_a": [
            _pick("2020-01-01T00:00:00+00:00", "old"),
            _pick("", "unknown"),
        ],
        "tier_b": [], "tier_c": [], "parlays": [],
    })
    body = test_client.get("/api/nba/picks").json()
    assert body["stale"] is True
    assert body["tier_a"] == []


def test_picks_keeps_only_current_and_drops_started_parlay(client):
    test_client, db = client
    future = "2099-01-01T00:00:00+00:00"
    past = "2020-01-01T00:00:00+00:00"
    db.save_snapshot("picks", {
        "tier_a": [_pick(future, "live"), _pick(past, "old")],
        "tier_b": [], "tier_c": [],
        "parlays": [
            {"legs": [_pick(future, "a"), _pick(future, "b")]},
            {"legs": [_pick(future, "a"), _pick(past, "c")]},
        ],
    })
    body = test_client.get("/api/nba/picks").json()
    assert body["stale"] is False
    assert [p["selection"] for p in body["tier_a"]] == ["live"]
    assert len(body["parlays"]) == 1


def test_odds_history_endpoint(client):
    test_client, db = client
    db.record_odds_batch(
        [
            {
                "match_key": "BOS_vs_LAL_2026-12-02",
                "bookmaker": "BetPlay",
                "market": "player_points",
                "selection": "LeBron James",
                "line": 24.5,
                "odds": 1.95,
                "player": "LeBron James",
                "side": "over",
            }
        ]
    )
    response = test_client.get(
        "/api/nba/odds-history?match_key=BOS_vs_LAL_2026-12-02&market=player_points&line=24.5&player=LeBron%20James"
    )
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["history"][0]["bookmaker"] == "BetPlay"


def test_player_detail_endpoint(client):
    test_client, db = client
    db.save_snapshot(
        "player_stats",
        {
            "lebron james": {
                "player": "LeBron James",
                "canonical_player": "LeBron James",
                "player_id": 2544,
                "team": "LAL",
                "position": "SF",
                "gp": 15,
                "gp_l10": 10,
                "gp_l5": 5,
                "season": {"player_points": 26.0},
                "l10": {"player_points": 27.0},
                "l5": {"player_points": 28.0},
                "game_logs": {"player_points": [20, 21, 22, 23, 24]},
                "minutes_logs": [30, 31, 32, 33, 34],
                "game_dates": ["2026-12-01"] * 5,
            }
        },
    )
    response = test_client.get("/api/nba/player/LeBron%20James")
    assert response.status_code == 200
    body = response.json()
    assert body["player"] == "LeBron James"
    assert body["game_logs"]["player_points"][-1] == 24


def test_refresh_status_has_progress(client):
    test_client, _ = client
    server._refresh_state.update({"running": False, "progress": 100, "stage": "done", "message": "ok"})
    response = test_client.get("/api/nba/refresh/status")
    assert response.status_code == 200
    assert response.json()["progress"] == 100
    assert response.json()["stage"] == "done"


def test_refresh_returns_accepted_in_background(client, monkeypatch):
    test_client, _ = client
    calls = []
    monkeypatch.setattr(server, "_background_refresh", lambda refresh_stats: calls.append(refresh_stats))
    response = test_client.post("/api/nba/refresh")
    assert response.status_code in (200, 202)
    assert response.json()["accepted"] is True
    assert calls == [False]


def test_clv_endpoint_404(client):
    test_client, _ = client
    response = test_client.get("/api/clv/999")
    assert response.status_code == 404
