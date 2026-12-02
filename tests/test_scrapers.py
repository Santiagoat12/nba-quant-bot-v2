import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collectors.colombia_scraper import (
    _normalize_stake_probability,
    _parse_betano_events,
    _parse_kambi_betoffer,
    _parse_stake_blob,
    build_closing_line_rows,
    capture_closing_lines,
    kambi_prop_stat,
)


def _ev_info(mkey="BOS_vs_LAL_2026-12-02"):
    return {
        "match_key": mkey,
        "match_name": "Lakers @ Celtics",
        "home_abbr": "BOS",
        "away_abbr": "LAL",
        "is_live": False,
    }


def test_kambi_prop_parser():
    bo = {
        "criterion": {"englishLabel": "Points scored by the player - including overtime"},
        "outcomes": [
            {"status": "OPEN", "participant": "LeBron James", "line": 24500, "odds": 1750, "type": "OT_OVER"},
            {"status": "OPEN", "participant": "LeBron James", "line": 24500, "odds": 2100, "type": "OT_UNDER"},
        ],
    }
    markets, props = [], []
    _parse_kambi_betoffer(bo, "BetPlay", "BOS_vs_LAL_2026-12-02", _ev_info(), markets, props)
    assert len(props) == 1
    assert props[0]["line"] == 24.5
    assert props[0]["over_odds"] == 1.75
    assert props[0]["under_odds"] == 2.1
    assert props[0]["canonical_player"] == "LeBron James"


def test_kambi_current_threshold_fixture_is_parsed():
    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "kambi_player_props.json").read_text(encoding="utf-8")
    )
    markets, props = [], []
    for bo in fixture["betOffers"]:
        _parse_kambi_betoffer(bo, "BetPlay", "POR_vs_MIN_2026-12-02", _ev_info("POR_vs_MIN_2026-12-02"), markets, props)
    assert len(props) == 16
    assert kambi_prop_stat("10+ Points Scored By The Player - Including Overtime") == "player_points"
    assert kambi_prop_stat("Points Scored By The Player - Including Overtime") == "player_points"
    assert kambi_prop_stat("25+ Points, Rebounds & Assists By The Player - Including Overtime") == "player_pra"
    assert kambi_prop_stat("3-Point Field Goals Made By The Player - Including Overtime") == "player_threes"
    assert kambi_prop_stat("N+ Three-Point Field Goals Made By The Player - Including Overtime") == "player_threes"
    assert kambi_prop_stat("1st Half Points Scored By The Player - Including Overtime") is None
    by_player = {p["player"]: p for p in props}
    assert by_player["Sidy Cissoko"]["line"] == 9.5
    assert by_player["Sidy Cissoko"]["line_label"] == "10+"
    assert by_player["Sidy Cissoko"]["over_odds"] == 3.1
    assert by_player["Sidy Cissoko"]["under_odds"] is None
    assert by_player["Donovan Clingan"]["market"] == "player_rebounds"
    assert by_player["Deni Avdija"]["market"] == "player_pra"
    assert by_player["Three Guy"]["market"] == "player_threes"
    assert by_player["Plain Points"]["market"] == "player_points"
    assert {p["market"] for p in props} == {
        "player_points", "player_rebounds", "player_pra",
        "player_assists", "player_pr", "player_pa", "player_ra", "player_threes",
    }
    assert len(markets) == 1 and markets[0]["market"] == "moneyline"


def test_kambi_stale_outcome_is_skipped(monkeypatch):
    monkeypatch.setattr("config.KAMBI_FRESHNESS_SECONDS", 30)
    old = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    bo = {
        "criterion": {"englishLabel": "Points scored by the player - including overtime"},
        "outcomes": [
            {"status": "OPEN", "participant": "LeBron James", "line": 24500, "odds": 1750, "type": "OT_OVER", "timestamp": old},
            {"status": "OPEN", "participant": "LeBron James", "line": 24500, "odds": 2100, "type": "OT_UNDER", "timestamp": old},
        ],
    }
    markets, props = [], []
    _parse_kambi_betoffer(bo, "BetPlay", "BOS_vs_LAL_2026-12-02", _ev_info(), markets, props)
    assert props == []


def test_stake_parser_normalizes_probability_from_odds():
    blob = json.dumps(
        {
            "__typename": "SportMarket",
            "name": "Winner (incl. overtime)",
            "outcomes": [
                {
                    "active": True,
                    "playable": True,
                    "odds": 1.8,
                    "probabilities": 70,
                    "name": "Boston Celtics",
                }
            ],
        }
    )
    markets = _parse_stake_blob(blob, _ev_info())
    assert len(markets) == 1
    assert markets[0]["market"] == "moneyline"
    assert markets[0]["selection"] == "BOS"
    assert abs(markets[0]["provider_prob"] - (1 / 1.8)) < 1e-3


def test_stake_probability_never_uses_raw_percentage():
    assert abs(_normalize_stake_probability(99, 2.0) - 0.5) < 1e-9
    assert abs(_normalize_stake_probability(0.2, 2.0) - 0.5) < 1e-9


def test_betano_home_away_flags():
    events = [
        {
            "name": "ignored",
            "startTime": "2026-12-02T00:00:00Z",
            "participants": [
                {"name": "Los Angeles Lakers", "qualifier": "away"},
                {"name": "Boston Celtics", "qualifier": "home"},
            ],
            "markets": [
                {
                    "type": "H2H",
                    "name": "Ganador",
                    "selections": [
                        {"name": "1", "price": 1.9},
                        {"name": "2", "price": 1.95},
                    ],
                }
            ],
        }
    ]
    meta, markets = _parse_betano_events(events)
    ev = next(iter(meta.values()))
    assert ev["home_abbr"] == "BOS"
    assert ev["away_abbr"] == "LAL"
    assert markets[0]["selection"] == "BOS"


def test_closing_line_rows_include_props():
    data = {
        "markets": [
            {
                "match_key": "BOS_vs_LAL_2026-12-02",
                "market": "moneyline",
                "selection": "BOS",
                "line": None,
                "odds": 1.9,
                "bookmaker": "BetPlay",
                "is_live": False,
            }
        ],
        "props": [
            {
                "match_key": "BOS_vs_LAL_2026-12-02",
                "market": "player_points",
                "player": "LeBron James",
                "line": 24.5,
                "over_odds": 1.8,
                "under_odds": 2.0,
                "bookmaker": "Rushbet",
                "is_live": False,
            }
        ],
    }
    rows = build_closing_line_rows(data)
    assert len(rows) == 3
    assert any(r["side"] == "over" and r["player"] == "LeBron James" for r in rows)
    captured = capture_closing_lines("BOS_vs_LAL_2026-12-02", colombia_data=data)
    assert len(captured) == 3


def test_betano_sixpack_parser():
    events = [
        {
            "shortName": "Phoenix Suns - LA Clippers",
            "startTime": 1796176800000,
            "participants": [{"name": "Phoenix Suns"}, {"name": "LA Clippers"}],
            "sixPackBlocks": [
                {
                    "columns": [
                        {
                            "name": "Ganador",
                            "type": "H2HT",
                            "handicap": 0,
                            "selections": [
                                {"name": "Phoenix Suns", "price": 2.87},
                                {"name": "LA Clippers", "price": 1.40},
                            ],
                        },
                        {
                            "name": "Hándicap",
                            "type": "FHOT",
                            "handicap": 0,
                            "selections": [
                                {"name": "Phoenix Suns +3.5", "price": 1.98},
                                {"name": "LA Clippers -3.5", "price": 1.78},
                            ],
                        },
                        {
                            "name": "Total de Puntos",
                            "type": "FTPO",
                            "handicap": 0,
                            "selections": [
                                {"name": "Más de 205.5", "price": 1.90},
                                {"name": "Menos 205.5", "price": 1.90},
                            ],
                        },
                    ]
                }
            ],
        }
    ]
    meta, markets = _parse_betano_events(events)
    assert meta
    kinds = {m["market"] for m in markets}
    assert kinds == {"moneyline", "spread", "total"}
