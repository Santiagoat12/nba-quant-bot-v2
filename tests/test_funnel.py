import config
from models.funnel import Funnel
from models.hybrid_engine import run_full_analysis


def _stats():
    logs = [24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 24, 25, 26, 27, 28]
    return {
        "lebron james": {
            "player": "LeBron James",
            "canonical_player": "LeBron James",
            "player_id": 2544,
            "team": "LAL",
            "position": "SF",
            "gp": 15,
            "gp_l10": 10,
            "gp_l5": 5,
            "min_season": 35.0,
            "min_l10": 35.0,
            "min_l5": 35.0,
            "season": {
                "player_points": 28.0,
                "player_rebounds": 7.0,
                "player_assists": 7.0,
                "player_threes": 2.0,
                "player_pra": 42.0,
                "player_pr": 35.0,
                "player_pa": 35.0,
                "player_ra": 14.0,
            },
            "l10": {"player_points": 28.5},
            "l5": {"player_points": 29.0},
            "game_logs": {"player_points": logs},
            "minutes_logs": [35.0] * len(logs),
        }
    }


def _props(player="LeBron James", line=24.5):
    return [
        {
            "match_key": "BOS_vs_LAL_2026-12-02",
            "match_name": "Lakers @ Celtics",
            "home_abbr": "BOS",
            "away_abbr": "LAL",
            "bookmaker": "BetPlay",
            "player": player,
            "market": "player_points",
            "line": line,
            "over_odds": 1.95,
            "under_odds": 1.85,
            "is_live": False,
            "spread": 2.0,
        },
        {
            "match_key": "BOS_vs_LAL_2026-12-02",
            "match_name": "Lakers @ Celtics",
            "home_abbr": "BOS",
            "away_abbr": "LAL",
            "bookmaker": "Rushbet",
            "player": player,
            "market": "player_points",
            "line": line,
            "over_odds": 1.90,
            "under_odds": 1.90,
            "is_live": False,
            "spread": 2.0,
        },
    ]


def _analysis(props=None, risk_context=None, scraper_stats=None):
    return run_full_analysis(
        {
            "events": {"BOS_vs_LAL_2026-12-02": {"match_key": "BOS_vs_LAL_2026-12-02"}},
            "markets": [],
            "props": props if props is not None else _props(),
            "book_counts": {"BetPlay": 2, "Rushbet": 2},
            "scraper_stats": scraper_stats or {},
        },
        _stats(),
        {"BOS": {"pace": 100.0, "def_rtg": 114.0}},
        {"by_team": {}, "by_player": {}},
        {"b2b_teams": [], "team_b2b_type": {}},
        1_000_000,
        risk_context=risk_context,
    )


def test_funnel_serialization_and_stage_counts():
    funnel = Funnel()
    funnel.capture(("m", "p", "stat", 1.5), "BetPlay")
    funnel.capture(("m", "p", "stat", 1.5), "Rushbet")
    funnel.capture(("m", "unmatched", "stat", 1.5), "BetPlay")
    funnel.mark("matched", ("m", "p", "stat", 1.5))
    funnel.mark("game_logs", ("m", "p", "stat", 1.5))
    funnel.mark("projection", ("m", "p", "stat", 1.5))
    funnel.mark("edge_positive", ("m", "p", "stat", 1.5))
    funnel.mark("edge_significant", ("m", "p", "stat", 1.5))
    funnel.mark("tier", ("m", "p", "stat", 1.5))
    funnel.mark("risk", ("m", "p", "stat", 1.5))
    funnel.mark("final", ("m", "p", "stat", 1.5))
    funnel.reject(("m", "unmatched", "stat", 1.5), "no_stats_match")
    funnel.add_unmatched("Random Guy", "BetPlay")
    payload = funnel.as_dict()
    assert payload["raw_entries"] == 3
    assert payload["unique_lines"] == 2
    assert payload["book_lines"] == {"BetPlay": 2, "Rushbet": 1}
    stages = {item["key"]: item["count"] for item in payload["stages"]}
    assert stages["captured"] == 2
    assert stages["matched"] == 1
    assert stages["final"] == 1
    assert payload["top_reason"]["reason"] == "no_stats_match"
    assert payload["unmatched_players"][0]["player"] == "Random Guy"


def test_run_full_analysis_exposes_summary_funnel():
    analysis = _analysis()
    summary = analysis["summary"]
    assert "funnel" in summary
    assert "unmatched_players" in summary
    assert analysis["unmatched_players"] == []
    stages = {s["key"]: s["count"] for s in summary["funnel"]["stages"]}
    assert stages["captured"] == 1
    assert stages["matched"] == 1
    assert stages["game_logs"] == 1
    assert stages["projection"] == 1
    assert summary["min_stake_cop"] == config.MIN_STAKE_COP


def test_unmatched_player_is_reported():
    analysis = _analysis(props=_props(player="Jugador Inexistente"))
    summary = analysis["summary"]
    assert analysis["tier_a"] == []
    assert summary["funnel"]["top_reason"]["reason"] == "no_stats_match"
    assert summary["unmatched_players"][0]["player"] == "Jugador Inexistente"


def test_exposure_limit_is_counted_as_reason():
    analysis = _analysis(
        risk_context={
            "daily_exposure_cop": 1_000_000,
            "pending_cop": 0,
            "initial_cop": 30_000,
            "current_cop": 30_000,
            "player_exposure": {},
            "market_exposure": {},
        }
    )
    summary = analysis["summary"]
    reasons = {r["reason"]: r["count"] for r in summary["funnel"]["reasons"]}
    stages = {s["key"]: s["count"] for s in summary["funnel"]["stages"]}
    assert stages["risk"] == 0
    assert reasons.get("exposure_limit") == 1


def test_funnel_with_zero_props_is_explicit():
    analysis = _analysis(props=[])
    funnel = analysis["summary"]["funnel"]
    assert funnel["unique_lines"] == 0
    assert funnel["raw_entries"] == 0
    assert funnel["top_reason"] is None
    assert analysis["summary"]["unmatched_players"] == []


def test_scraper_stage_is_aggregated_in_summary():
    analysis = _analysis(
        scraper_stats={
            "BetPlay": {
                "prop_betoffers": 10,
                "props": 8,
                "one_sided": 8,
                "live_props": 2,
                "reasons": {"status_not_open": 2, "not_fresh": 1},
            }
        }
    )
    stage = analysis["summary"]["scraper_stage"]
    assert stage["label"] == "Props descartados en scraper"
    assert stage["prop_betoffers"] == 10
    assert stage["discarded"] == 3
    assert stage["reasons"]["status_not_open"] == 2
