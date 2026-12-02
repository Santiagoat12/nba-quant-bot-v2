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
    monkeypatch.setattr(config, "API_TOKEN", "")
    with TestClient(server.app) as test_client:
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
    # Local writes permitidas sin API_TOKEN.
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
            "summary": {"version": "3.2.0"},
            "tier_a": [{"selection": "x"}],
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
