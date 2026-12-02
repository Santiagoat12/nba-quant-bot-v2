from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import config
import api.server as server
from models.hybrid_engine import _risk_remaining
from storage.db import Database, ExposureLimitError, _local_day_bounds_utc, _today_local


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "audit.sqlite"))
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


def test_local_day_bounds_are_bogota_not_utc():
    start, end = _local_day_bounds_utc()
    assert start.endswith("05:00:00+00:00"), start
    assert end.endswith("04:59:59.999999+00:00"), end
    assert len(_today_local()) == 10


def test_equity_is_current_not_initial(tmp_path):
    db = Database(str(tmp_path / "equity.sqlite"))
    db.set_bankroll(10_000)
    with pytest.raises(ExposureLimitError):
        db.add_bet("NBA", "BetPlay", "Puntos", "x", 1.8, 500, "A")
    # 2% de equity actual (10.000) = 200, no 600 del initial 30.000.
    bet_id = db.add_bet("NBA", "BetPlay", "Puntos", "x", 1.8, 200, "A")
    assert bet_id == 1


def test_risk_remaining_uses_current_equity():
    remaining = _risk_remaining(
        {
            "current_cop": 10_000,
            "pending_cop": 0,
            "initial_cop": 30_000,
            "daily_exposure_cop": 0,
            "player_exposure": {},
            "market_exposure": {},
        },
        "lebron james",
        "player_points",
    )
    assert remaining == pytest.approx(500.0)


def test_snapshot_ttl():
    now = datetime.now(timezone.utc)
    assert server._snapshot_fresh({"created_at": now.isoformat()}) is True
    old = (now - timedelta(hours=config.STATS_TTL_HOURS + 1)).isoformat()
    assert server._snapshot_fresh({"created_at": old}) is False
    assert server._snapshot_fresh(None) is False


def test_auth_requires_token_when_none_configured(client, monkeypatch):
    test_client, _ = client
    monkeypatch.setattr(config, "API_TOKEN", "")
    response = test_client.post("/api/bankroll", json={"current_cop": 1000})
    assert response.status_code == 401


def test_auth_rejects_wrong_token(client, monkeypatch):
    test_client, _ = client
    monkeypatch.setattr(config, "API_TOKEN", "correct-token")
    response = test_client.post(
        "/api/bankroll", json={"current_cop": 1000}, headers={"X-API-Token": "wrong"}
    )
    assert response.status_code == 401


def test_auth_accepts_correct_token(client, monkeypatch):
    test_client, _ = client
    monkeypatch.setattr(config, "API_TOKEN", "correct-token")
    response = test_client.post(
        "/api/bankroll", json={"current_cop": 1000}, headers={"X-API-Token": "correct-token"}
    )
    assert response.status_code == 200


def test_host_not_in_allowed_hosts_is_rejected(client):
    test_client, _ = client
    response = test_client.get("/health", headers={"Host": "evil.example"})
    assert response.status_code == 400
