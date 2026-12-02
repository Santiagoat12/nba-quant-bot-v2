import logging

import pytest

from utils.player_aliases import ALIAS_COUNT, canonical_player, lookup_alias, match_player
from utils.teams import make_match_key, normalize_date, team_to_abbr


def test_alias_catalog_has_at_least_150():
    assert ALIAS_COUNT >= 150


def test_canonical_accents_and_nicknames():
    assert canonical_player("Luka Doncic") == "Luka Dončić"
    assert canonical_player("luka") == "Luka Dončić"
    assert canonical_player("Nikola Jokic") == "Nikola Jokić"
    assert lookup_alias("greek freak") == "Giannis Antetokounmpo"


def test_match_player_exact_and_fuzzy():
    candidates = ["Nikola Jokić", "LeBron James", "Stephen Curry"]
    assert match_player("Nikola Jokic", candidates) == "Nikola Jokić"
    assert match_player("Lebron James", candidates) == "LeBron James"


def test_match_player_ambiguous_returns_none():
    candidates = ["Jalen Williams", "Jalen Green"]
    assert match_player("Jalen", candidates) is None


def test_match_player_no_match():
    assert match_player("Random Guy", ["LeBron James", "Stephen Curry"]) is None


def test_match_key_includes_date():
    a = make_match_key("Lakers", "Celtics", "2026-12-01")
    b = make_match_key("Lakers", "Celtics", "2026-12-02")
    assert a == "BOS_vs_LAL_2026-12-01"
    assert a != b
    # 02:00Z del 2 dic sigue siendo 1 dic en ET.
    assert make_match_key("Lakers", "Celtics", "2026-12-02T02:00:00Z") == "BOS_vs_LAL_2026-12-01"


def test_normalize_date_variants():
    assert normalize_date("20261201") == "2026-12-01"
    assert normalize_date("2026-12-01T23:30:00Z") == "2026-12-01"
    assert normalize_date(None)


def test_normalize_date_fallback_logs(caplog):
    with caplog.at_level(logging.WARNING, logger="utils.teams"):
        value = normalize_date("no-es-fecha")
    assert len(value) == 10
    assert "fecha no interpretable" in caplog.text


def test_team_aliases():
    assert team_to_abbr("Los Angeles Lakers") == "LAL"
    assert team_to_abbr("GS") == "GSW"
    assert team_to_abbr("PHI") == "PHI"
