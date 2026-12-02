import pytest

from models.distributions import (
    empirical_over_under,
    negative_binomial_over_under,
    over_under_probability,
    poisson_over_under,
    truncated_normal_over_under,
)


def test_nb_probabilities_complement():
    result = negative_binomial_over_under(5.0, 12.0, 4.5)
    assert result["family"] == "negative_binomial"
    assert result["p_over"] + result["p_under"] == pytest.approx(1.0)
    assert 0.0 <= result["p_over"] <= 1.0


def test_nb_falls_back_to_poisson_underdispersion():
    result = negative_binomial_over_under(4.0, 3.0, 3.5)
    assert result["family"] == "poisson"
    assert result["p_over"] + result["p_under"] == pytest.approx(1.0)


def test_poisson_higher_mean_has_higher_over():
    low = poisson_over_under(2.0, 2.5)["p_over"]
    high = poisson_over_under(6.0, 2.5)["p_over"]
    assert high > low


def test_integer_line_push_is_reported():
    result = negative_binomial_over_under(5.0, 15.0, 5.0)
    assert result["p_push"] > 0.0
    assert result["p_over"] + result["p_under"] == pytest.approx(1.0)


def test_truncated_normal_never_negative_and_complements():
    result = truncated_normal_over_under(2.0, 20.0, 5.5)
    assert result["p_over"] + result["p_under"] == pytest.approx(1.0)
    # La masa truncada en 0 debe reducir P(over) frente a una normal sin truncar.
    from scipy.stats import norm

    assert result["p_over"] < float(1 - norm.cdf(5.5, loc=2.0, scale=20.0))


def test_empirical_cdf():
    result = empirical_over_under([1, 2, 3, 4], 2.5)
    assert result["family"] == "empirical"
    assert result["p_over"] == pytest.approx(0.5)
    assert result["p_under"] == pytest.approx(0.5)


def test_combined_uses_empirical_samples():
    result = over_under_probability(
        "player_pra", 30.0, 8.0, 29.5, samples=[20, 25, 30, 35, 40]
    )
    assert result["family"] == "empirical"


def test_threes_are_discrete():
    result = over_under_probability("player_threes", 2.7, 1.4, 2.5)
    assert result["family"] in ("negative_binomial", "poisson")
