import math

import pytest

import config
from models.hybrid_engine import (
    bootstrap_edge,
    build_safe_parlays,
    blend_log_odds,
    classify_tier,
    compute_injury_bump,
    compute_matchup_adjustment,
    evaluate_player_props,
    kelly_stake_cop,
    _recent_projection,
)


def test_kelly_does_not_force_min_stake():
    # Kelly positivo pero diminuto: 0.55/1.60 no da edge; usamos 0.60/1.80.
    stake = kelly_stake_cop(0.60, 1.80, 10_000, fraction=0.03)
    assert stake == 0


def test_kelly_caps_at_two_percent():
    stake = kelly_stake_cop(0.90, 2.00, 100_000, fraction=0.50)
    assert stake == 2000


def test_kelly_zero_for_negative_edge():
    assert kelly_stake_cop(0.40, 1.80, 30_000, fraction=0.10) == 0


def test_tiers():
    assert classify_tier(0.62, 1.70, 0.05) == "A"
    assert classify_tier(0.54, 2.00, 0.08) == "B"
    assert classify_tier(0.40, 2.50, 0.06) == "C"
    assert classify_tier(0.30, 5.00, 0.50) is None


def test_recent_projection_does_not_double_count_l5():
    entry = {
        "season": {"player_points": 20.0},
        "l10": {"player_points": 30.0},
        "l5": {"player_points": 40.0},
        "gp_l10": 10,
        "gp_l5": 5,
        "min_season": 30.0,
        "min_l10": 30.0,
        "min_l5": 30.0,
    }
    proj, details = _recent_projection(entry, "player_points")
    # Bloque 5 anteriores = 20, L5 = 40, temporada = 20.
    assert details["w_l5"] == pytest.approx(0.35)
    assert details["w_mid"] == pytest.approx(0.40)
    assert 25.0 <= proj <= 29.0


def test_injury_bump_same_position_larger_than_other():
    big = compute_injury_bump("C", [{"player": "A", "status": "DOUBTFUL", "position": "C", "minutes": 30.0}], 30.0)
    guard = compute_injury_bump("SG", [{"player": "A", "status": "DOUBTFUL", "position": "C", "minutes": 30.0}], 30.0)
    assert big["bump"] > guard["bump"]
    assert big["bump"] <= 1.13


def test_injury_status_weights():
    out = compute_injury_bump("PG", [{"status": "OUT", "position": "PG", "minutes": 30}], 30)
    gtd = compute_injury_bump("PG", [{"status": "GTD", "position": "PG", "minutes": 30}], 30)
    assert out["bump"] == 1.0
    assert gtd["bump"] > out["bump"]


def test_matchup_defense_sign_and_home():
    bad_defense = compute_matchup_adjustment("player_points", "SG", 100, 120, True, 2)
    good_defense = compute_matchup_adjustment("player_points", "SG", 100, 107, True, 2)
    assert bad_defense["multiplier"] > 1.0
    assert good_defense["multiplier"] < bad_defense["multiplier"]


def test_matchup_blowout_reduces():
    normal = compute_matchup_adjustment("player_points", "SF", 100, 113.5, True, 3)
    blowout = compute_matchup_adjustment("player_points", "SF", 100, 113.5, True, 15)
    assert blowout["blowout_factor"] < normal["blowout_factor"]


def test_log_odds_blend_between():
    p = blend_log_odds(0.65, 0.52, 0.40)
    assert 0.52 < p < 0.65


def test_bootstrap_edge_has_uncertainty():
    result = bootstrap_edge("player_points", 25.0, 6.0, 24.5, 0.52, 0.4, 1.85, 10)
    assert result["samples"] == config.BOOTSTRAP_SAMPLES
    assert result["edge_se"] >= 0.0
    assert math.isfinite(result["edge_mean"])


def _player_fixture():
    logs = [22, 24, 26, 28, 30, 21, 23, 25, 27, 29, 24, 26, 28, 30, 32]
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
                "player_points": 26.0,
                "player_rebounds": 7.0,
                "player_assists": 7.0,
                "player_threes": 2.0,
                "player_pra": 40.0,
                "player_pr": 33.0,
                "player_pa": 33.0,
                "player_ra": 14.0,
            },
            "l10": {"player_points": 27.0},
            "l5": {"player_points": 28.0},
            "game_logs": {"player_points": logs},
            "minutes_logs": [35] * 15,
        }
    }


def test_evaluate_player_props_contract():
    stats = _player_fixture()
    props = [
        {
            "match_key": "LAL_vs_BOS_2026-12-02",
            "match_name": "Lakers @ Celtics",
            "home_abbr": "BOS",
            "away_abbr": "LAL",
            "bookmaker": "BetPlay",
            "player": "LeBron James",
            "market": "player_points",
            "line": 24.5,
            "over_odds": 1.70,
            "under_odds": 2.10,
            "is_live": False,
            "spread": 3.0,
            "start_time": "2099-01-01T00:00:00+00:00",
        }
    ]
    std = {
        "lebron james": {
            "position": "SF",
            "stats": {"player_points": {"std": 5.0, "n": 15, "source": "empirical_shrunk"}},
        }
    }
    picks = evaluate_player_props(
        props,
        stats,
        {"BOS": {"pace": 100, "def_rtg": 114}},
        {"by_team": {}, "by_player": {}},
        {"b2b_teams": [], "team_b2b_type": {}},
        1_000_000,
        player_std=std,
    )
    assert picks
    pick = picks[0]
    assert pick["distribution"] in ("truncated_normal", "empirical")
    assert "edge_se_pct" in pick
    assert "needs_review" in pick
    assert pick["std_source"] == "empirical_shrunk"
    assert pick["payout"]["stake_cop"] > 0


def test_one_sided_prop_is_supported(monkeypatch):
    monkeypatch.setattr(config, "ALLOW_ONE_SIDED_PROPS", True)
    stats = _player_fixture()
    props = [
        {
            "match_key": "LAL_vs_BOS_2026-12-03",
            "match_name": "Lakers @ Celtics",
            "home_abbr": "BOS",
            "away_abbr": "LAL",
            "bookmaker": "BetPlay",
            "player": "LeBron James",
            "market": "player_points",
            "line": 24.5,
            "line_label": "25+",
            "over_odds": 2.25,
            "under_odds": None,
            "is_live": False,
            "spread": 2.0,
        },
        {
            "match_key": "LAL_vs_BOS_2026-12-03",
            "match_name": "Lakers @ Celtics",
            "home_abbr": "BOS",
            "away_abbr": "LAL",
            "bookmaker": "Rushbet",
            "player": "LeBron James",
            "market": "player_points",
            "line": 24.5,
            "line_label": "25+",
            "over_odds": 2.20,
            "under_odds": None,
            "is_live": False,
            "spread": 2.0,
        },
    ]
    picks = evaluate_player_props(
        props,
        stats,
        {"BOS": {"pace": 100, "def_rtg": 114}},
        {"by_team": {}, "by_player": {}},
        {"b2b_teams": [], "team_b2b_type": {}},
        1_000_000,
    )
    assert picks
    assert picks[0]["market_style"] == "one_sided"
    assert picks[0]["line_label"] == "25+"
    assert picks[0]["tier"] == "C"
    assert picks[0]["needs_review"] is True
    assert picks[0]["one_sided_margin"] == config.ONE_SIDED_MARGIN
    assert picks[0]["market_prob_pct"] < 100 / 2.20
    assert "one-sided" in " ".join(picks[0]["warnings"])


def test_one_sided_props_disabled_by_default(monkeypatch):
    monkeypatch.setattr(config, "ALLOW_ONE_SIDED_PROPS", False)
    stats = _player_fixture()
    props = [{
        "match_key": "LAL_vs_BOS_2026-12-03", "match_name": "Lakers @ Celtics",
        "home_abbr": "BOS", "away_abbr": "LAL", "bookmaker": "BetPlay",
        "player": "LeBron James", "market": "player_points", "line": 24.5,
        "line_label": "25+", "over_odds": 2.25, "under_odds": None, "is_live": False,
    }]
    assert evaluate_player_props(
        props, stats, {"BOS": {"pace": 100, "def_rtg": 114}},
        {"by_team": {}, "by_player": {}}, {"b2b_teams": [], "team_b2b_by_type": {}}, 1_000_000,
    ) == []


def test_parlay_blocks_same_player():
    legs = [
        {
            "kind": "prop",
            "tier": "A",
            "bookmaker": "BetPlay",
            "match_key": "A_vs_B_2026-12-01",
            "match_name": "A @ B",
            "market": "Puntos",
            "selection": "LeBron James — Más de 24.5 Puntos",
            "player": "LeBron James",
            "canonical_player": "LeBron James",
            "est_prob_pct": 70.0,
            "ev_pct": 10.0,
            "odds": 1.60,
        },
        {
            "kind": "prop",
            "tier": "A",
            "bookmaker": "BetPlay",
            "match_key": "C_vs_D_2026-12-01",
            "match_name": "C @ D",
            "market": "Puntos",
            "selection": "LeBron James — Más de 25.5 Puntos",
            "player": "LeBron James",
            "canonical_player": "LeBron James",
            "est_prob_pct": 70.0,
            "ev_pct": 10.0,
            "odds": 1.60,
        },
    ]
    assert build_safe_parlays(legs, 100_000) == []
