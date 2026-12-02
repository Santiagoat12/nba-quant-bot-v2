from datetime import datetime, timedelta, timezone

import pytest

import config
import api.server as server
from collectors import injuries_b2b
from collectors import colombia_scraper
from models import hybrid_engine
from models.distributions import empirical_over_under
from storage.db import Database
from utils.rate_limiter import ScraperError, http_get


def _json_response(payload):
    class R:
        data = payload
    return R()


def test_injuries_keep_old_out_but_drop_old_questionable(monkeypatch):
    old = (datetime.now(timezone.utc) - timedelta(hours=100)).isoformat()
    payload = {
        "injuries": [
            {
                "displayName": "Boston Celtics",
                "injuries": [
                    {"athlete": {"displayName": "Old Out", "position": {"abbreviation": "C"}}, "status": "Out", "date": old},
                    {"athlete": {"displayName": "Old Q", "position": {"abbreviation": "PG"}}, "status": "Questionable", "date": old},
                ],
            }
        ]
    }
    monkeypatch.setattr(injuries_b2b, "http_get_json", lambda *a, **k: _json_response(payload))
    stats = {"old out": {"player": "Old Out", "position": "PF"}}
    data = injuries_b2b.fetch_nba_injuries(player_stats=stats)
    assert data["by_player"]["old out"]["status"] == "OUT"
    assert data["by_player"]["old out"]["position"] == "PF"
    assert "old q" not in data["by_player"]
    assert injuries_b2b._normalize_status("Day-To-Day") == "DAY-TO-DAY"


def test_b2b_by_each_match_date(monkeypatch):
    teams = {
        "20261203": {"BOS", "LAL"},
        "20261202": {"BOS"},
        "20261130": {"BOS"},
    }
    monkeypatch.setattr(injuries_b2b, "_get_teams_on_date", lambda d, errors=None: teams.get(d, set()))
    data = injuries_b2b.fetch_back_to_back_teams(["2026-12-03"])
    assert data["b2b_by_date"]["2026-12-03"] == ["BOS"]
    assert data["team_b2b_by_date"]["2026-12-03"]["BOS"] == "b2b"
    assert data["team_b2b_by_date"]["2026-12-03"]["LAL"] == "none"


def test_positions_persist_in_sqlite(tmp_path):
    db = Database(str(tmp_path / "positions.sqlite"))
    assert db.upsert_player_positions({"lebron james": "SF", "stephen curry": "PG"}) == 2
    assert db.get_player_positions() == {"lebron james": "SF", "stephen curry": "PG"}


def test_empirical_laplace_and_clamp():
    result = empirical_over_under([10] * 100, 5.5)
    assert result["p_over"] <= 0.97
    assert result["p_under"] >= 0.03
    assert result["p_over"] + result["p_under"] == pytest.approx(1.0)


def test_total_adjustment_cap(monkeypatch):
    stats = {
        "lebron james": {
            "player": "LeBron James",
            "canonical_player": "LeBron James",
            "team": "LAL",
            "position": "SF",
            "gp": 15,
            "gp_l10": 10,
            "gp_l5": 5,
            "min_season": 35,
            "min_l10": 35,
            "min_l5": 35,
            "season": {"player_points": 25, "player_rebounds": 7, "player_assists": 7, "player_threes": 2, "player_pra": 39, "player_pr": 32, "player_pa": 32, "player_ra": 14},
            "l10": {"player_points": 25},
            "l5": {"player_points": 25},
            "game_logs": {"player_points": [20, 21, 22, 23, 24, 25, 26, 27, 28, 29]},
            "minutes_logs": [35] * 10,
        }
    }
    prop = {
        "match_key": "BOS_vs_LAL_2026-12-02",
        "match_name": "Lakers @ Celtics",
        "home_abbr": "BOS",
        "away_abbr": "LAL",
        "bookmaker": "BetPlay",
        "player": "LeBron James",
        "market": "player_points",
        "line": 24.5,
        "over_odds": 1.80,
        "under_odds": 2.00,
        "is_live": False,
    }
    monkeypatch.setattr(hybrid_engine, "compute_injury_bump", lambda *a, **k: {"bump": 1.5, "contributors": []})
    monkeypatch.setattr(hybrid_engine, "compute_matchup_adjustment", lambda *a, **k: {"multiplier": 1.3})
    picks = hybrid_engine.evaluate_player_props(
        [prop], stats, {"BOS": {"pace": 100, "def_rtg": 115}},
        {"by_team": {}, "by_player": {}}, {"b2b_teams": [], "team_b2b_by_date": {}},
        1_000_000,
    )
    assert picks
    assert picks[0]["total_adjustment_pct"] <= config.MAX_TOTAL_ADJUSTMENT * 100 + 0.1
    assert picks[0]["adjustment_capped"] is True
    assert any("Ajuste total limitado" in w for w in picks[0]["warnings"])


def test_due_match_keys_only_upcoming():
    now = datetime.now(timezone.utc)
    snap = {
        "data": {
            "events": {
                "A_vs_B_2026-12-02": {"start_time": (now + timedelta(minutes=2)).isoformat()},
                "C_vs_D_2026-12-02": {"start_time": (now + timedelta(minutes=30)).isoformat()},
            }
        }
    }
    assert server._due_match_keys(snap, now) == {"A_vs_B_2026-12-02"}


def test_auto_refresh_can_be_disabled(monkeypatch):
    async def run():
        monkeypatch.setattr(config, "AUTO_REFRESH", False)
        await server._auto_refresh_scheduler()

    import asyncio
    asyncio.run(run())


def test_expected_status_does_not_log_error(monkeypatch, caplog):
    class Response:
        status_code = 404
        text = "not found"
        headers = {}

    monkeypatch.setattr("utils.rate_limiter._transport_get", lambda *a, **k: Response())
    with caplog.at_level("INFO"):
        with pytest.raises(ScraperError):
            http_get("https://example.test/missing", retries=0, expected_status={404})
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_unknown_player_prop_is_counted():
    diag = colombia_scraper._new_kambi_diag()
    bo = {
        "criterion": {"englishLabel": "Mystery Stat By The Player - Including Overtime"},
        "outcomes": [{"status": "OPEN", "participant": "X", "line": 5000, "odds": 1900, "type": "OT_YES"}],
    }
    markets, props = [], []
    colombia_scraper._parse_kambi_betoffer(
        bo, "BetPlay", "A_vs_B_2026-12-02",
        {"match_key": "A_vs_B_2026-12-02", "match_name": "B @ A", "home_abbr": "A", "away_abbr": "B", "is_live": False},
        markets, props, diag=diag,
    )
    assert diag["reasons"]["unmapped_label"] == 1
