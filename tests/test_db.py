import sqlite3

import pytest

import config
from storage.db import BankrollError, Database, ExposureLimitError, _local_day_bounds_utc


def _db(tmp_path):
    return Database(str(tmp_path / "test.sqlite"))


def test_schema_migrates_legacy_v22(tmp_path):
    path = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            kind TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE odds_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at TEXT NOT NULL,
            match_key TEXT NOT NULL,
            bookmaker TEXT NOT NULL,
            market TEXT NOT NULL,
            selection TEXT NOT NULL,
            line REAL,
            odds REAL NOT NULL
        );
        CREATE TABLE bankroll_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            initial_cop REAL NOT NULL,
            current_cop REAL NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE bets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            match_name TEXT NOT NULL,
            bookmaker TEXT NOT NULL,
            market TEXT NOT NULL,
            selection TEXT NOT NULL,
            tier TEXT DEFAULT 'B',
            odds REAL NOT NULL,
            stake_cop REAL NOT NULL,
            potential_return_cop REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            profit_cop REAL DEFAULT 0,
            settled_at TEXT
        );
        INSERT INTO bankroll_state VALUES (1, 30000, 30000, '2026-01-01T00:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()

    db = Database(str(path))
    conn = sqlite3.connect(path)
    odds_cols = {row[1] for row in conn.execute("PRAGMA table_info(odds_history)")}
    bet_cols = {row[1] for row in conn.execute("PRAGMA table_info(bets)")}
    bank_cols = {row[1] for row in conn.execute("PRAGMA table_info(bankroll_state)")}
    conn.close()
    assert {"player", "side", "closing_odds", "closing_at", "result", "bet_id"} <= odds_cols
    assert {"match_key", "market_code", "player", "side", "line", "odds_close", "clv"} <= bet_cols
    assert {"daily_exposure_cop", "daily_exposure_date", "player_exposure_cop", "market_exposure_cop"} <= bank_cols


def test_wal_and_busy_timeout(tmp_path):
    db = _db(tmp_path)
    conn = db._connect()
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        conn.close()


def test_add_bet_and_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "INITIAL_BANKROLL_COP", 30000)
    db = _db(tmp_path)
    bet_id = db.add_bet("NBA", "BetPlay", "Puntos", "LeBron over", 1.8, 500, "A", player="LeBron James", market_code="player_points")
    assert bet_id == 1
    bank = db.get_bankroll()
    assert bank["current_cop"] == pytest.approx(29500)
    assert bank["daily_exposure_cop"] == 500

    with pytest.raises(ExposureLimitError):
        db.add_bet("NBA", "BetPlay", "Puntos", "LeBron over 2", 1.8, 700, "A", player="LeBron James", market_code="player_points")

    with pytest.raises(BankrollError):
        db.add_bet("NBA", "BetPlay", "Puntos", "x", 1.8, 40000, "A", player="Other", market_code="player_points")


def test_rollback_does_not_change_bankroll(tmp_path):
    db = _db(tmp_path)
    before = db.get_bankroll()["current_cop"]
    with pytest.raises(ExposureLimitError):
        db.add_bet("NBA", "BetPlay", "Puntos", "x", 1.8, 1000, "A")
    assert db.get_bankroll()["current_cop"] == before


def test_daily_exposure_cap(tmp_path):
    db = _db(tmp_path)
    # 15% de 30.000 = 4.500. Nueve apuestas de 500 caben; la decima no.
    for i in range(9):
        db.add_bet("NBA", "BetPlay", f"m{i}", f"sel{i}", 1.8, 500, "A", player=f"p{i}", market_code=f"m{i}")
    with pytest.raises(ExposureLimitError):
        db.add_bet("NBA", "BetPlay", "m10", "sel10", 1.8, 500, "A", player="p10", market_code="m10")


def test_settle_releases_player_exposure(tmp_path):
    db = _db(tmp_path)
    bet_id = db.add_bet("NBA", "BetPlay", "Puntos", "LeBron over", 1.8, 500, "A", player="LeBron James", market_code="player_points")
    db.settle_bet(bet_id, "WON")
    bank = db.get_bankroll()
    assert bank["player_exposure"]["lebron james"] == 0
    assert bank["current_cop"] == pytest.approx(30000 + 400)


def test_clv_flow(tmp_path):
    db = _db(tmp_path)
    bet_id = db.add_bet(
        "NBA",
        "BetPlay",
        "player_points",
        "LeBron James — Más de 24.5 Puntos",
        1.95,
        500,
        "A",
        match_key="BOS_vs_LAL_2026-12-02",
        market_code="player_points",
        player="LeBron James",
        side="over",
        line=24.5,
    )
    saved = db.save_closing_lines(
        [
            {
                "match_key": "BOS_vs_LAL_2026-12-02",
                "market": "player_points",
                "selection": "LeBron James",
                "player": "LeBron James",
                "side": "over",
                "line": 24.5,
                "bookmaker": "Rushbet",
                "closing_odds": 1.80,
            }
        ]
    )
    assert saved == 1
    clv = db.compute_clv(bet_id)
    assert clv["available"] is True
    assert clv["closing_odds"] == 1.80
    assert clv["clv_pct"] > 0
    summary = db.get_clv_summary()
    assert summary["n"] == 1
    assert "A" in summary["by_tier"]


def test_snapshot_roundtrip(tmp_path):
    db = _db(tmp_path)
    db.save_snapshot("picks", {"tier_a": [1], "tier_b": []})
    snap = db.get_latest_snapshot("picks")
    assert snap["data"]["tier_a"] == [1]


def test_pending_exposure_uses_bogota_day(tmp_path):
    db = _db(tmp_path)
    bet_id = db.add_bet("NBA", "BetPlay", "Puntos", "x", 1.8, 500, "A")
    start_utc, _ = _local_day_bounds_utc()
    from datetime import datetime, timedelta, timezone
    local_start = datetime.fromisoformat(start_utc)
    created = (local_start + timedelta(hours=1)).astimezone(timezone.utc).isoformat()
    with db._transaction() as conn:
        conn.execute("UPDATE bets SET created_at = ? WHERE id = ?", (created, bet_id))
    assert db.pending_exposure()["daily_stakes"] == 500
    with db._transaction() as conn:
        conn.execute("UPDATE bets SET created_at = ? WHERE id = ?", ("2020-01-01T02:00:00+00:00", bet_id))
    assert db.pending_exposure()["daily_stakes"] == 0


def test_odds_history_retention_keeps_bet_odds(tmp_path):
    db = _db(tmp_path)
    old = "2020-01-01T00:00:00+00:00"
    db.record_odds_batch([{
        "captured_at": old, "match_key": "A_vs_B_2026-12-02", "bookmaker": "BetPlay",
        "market": "player_points", "selection": "LeBron", "line": 24.5, "odds": 1.9,
    }])
    bet_id = db.add_bet(
        "NBA", "BetPlay", "player_points", "LeBron", 1.9, 500, "A",
        match_key="A_vs_B_2026-12-02", market_code="player_points", player="LeBron", side="over", line=24.5,
    )
    removed = db.purge_old_odds(days=30)
    assert removed == 1
    assert db.get_odds_history(limit=10)[0]["bet_id"] == bet_id
