"""Distribuciones por tipo de prop (v3.2).

v2.2 usaba ``norm.cdf`` para todo. Eso ignora que:
- triples, asistencias y rebotes son conteos discretos y sobredispersos,
- los props combinados (PRA, PR, PA, RA) no son normales,
- una linea .5 y una linea entera no se resuelven igual (push).

Aqui se implementan Binomial Negativa, Poisson, Normal truncada en 0 y CDF
empirica. Todas las funciones devuelven probabilidades condicionadas a que no
haya push, de modo que ``p_over + p_under == 1``.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Sequence

import numpy as np
from scipy import stats

# Props que son conteos discretos.
DISCRETE_STATS = {
    "player_threes",
    "player_assists",
    "player_rebounds",
    "player_points",
    "player_pra",
    "player_pr",
    "player_pa",
    "player_ra",
}

# Props combinados: se modelan con CDF empirica cuando hay game logs.
COMBINED_STATS = {"player_pra", "player_pr", "player_pa", "player_ra"}


def _safe_mean_std(mean: float, std: float) -> tuple[float, float]:
    mean = max(0.0, float(mean or 0.0))
    std = max(1e-6, float(std or 0.0))
    # Evita colas absurdas por std sintetica mal calibrada.
    std = min(std, max(1.0, mean * 2.5))
    return mean, std


def _finish(p_over: float, p_under: float, p_push: float, family: str) -> Dict[str, Any]:
    p_over = max(0.0, min(1.0, float(p_over)))
    p_under = max(0.0, min(1.0, float(p_under)))
    p_push = max(0.0, min(1.0, float(p_push)))
    denom = p_over + p_under
    if denom <= 1e-12:
        return {
            "p_over": 0.5,
            "p_under": 0.5,
            "p_push": p_push,
            "family": family,
        }
    p_over = p_over / denom
    p_under = p_under / denom
    # Evita que un game log pequeno produzca probabilidades 0/1 y un EV
    # artificial antes de la mezcla en log-odds.
    p_over = max(0.03, min(0.97, p_over))
    p_under = max(0.03, min(0.97, p_under))
    total = p_over + p_under
    return {
        "p_over": p_over / total,
        "p_under": p_under / total,
        "p_push": p_push,
        "family": family,
    }


def poisson_over_under(mean: float, line: float) -> Dict[str, Any]:
    mean = max(1e-6, float(mean or 0.0))
    threshold = math.floor(float(line))
    p_over = float(stats.poisson.sf(threshold, mean))
    if float(line).is_integer():
        p_under = float(stats.poisson.cdf(threshold - 1, mean))
        p_push = float(stats.poisson.pmf(threshold, mean))
    else:
        p_under = float(stats.poisson.cdf(threshold, mean))
        p_push = 0.0
    return _finish(p_over, p_under, p_push, "poisson")


def negative_binomial_params(mean: float, variance: float) -> Optional[tuple[float, float]]:
    """Metodo de momentos para NB. Devuelve (r, p) o None si no aplica."""
    mean = float(mean or 0.0)
    variance = float(variance or 0.0)
    if mean <= 0:
        return None
    if variance <= mean * 1.02:
        return None
    r = (mean * mean) / max(1e-9, variance - mean)
    if not math.isfinite(r) or r <= 0:
        return None
    r = min(r, 1_000_000.0)
    p = r / (r + mean)
    return r, p


def negative_binomial_over_under(mean: float, variance: float, line: float) -> Dict[str, Any]:
    params = negative_binomial_params(mean, variance)
    if params is None:
        return poisson_over_under(mean, line)
    r, p = params
    threshold = math.floor(float(line))
    p_over = float(stats.nbinom.sf(threshold, r, p))
    if float(line).is_integer():
        p_under = float(stats.nbinom.cdf(threshold - 1, r, p))
        p_push = float(stats.nbinom.pmf(threshold, r, p))
    else:
        p_under = float(stats.nbinom.cdf(threshold, r, p))
        p_push = 0.0
    return _finish(p_over, p_under, p_push, "negative_binomial")


def truncated_normal_over_under(mean: float, std: float, line: float) -> Dict[str, Any]:
    mean, std = _safe_mean_std(mean, std)
    # Truncada en 0: una proyeccion de 1.5 puntos no puede producir -3.
    a = (0.0 - mean) / std
    dist = stats.truncnorm(a=a, b=np.inf, loc=mean, scale=std)
    p_over = float(dist.sf(line))
    p_under = float(dist.cdf(line))
    return _finish(p_over, p_under, 0.0, "truncated_normal")


def empirical_over_under(samples: Sequence[float], line: float) -> Dict[str, Any]:
    arr = np.asarray([float(x) for x in samples if x is not None and math.isfinite(float(x))], dtype=float)
    if arr.size < 3:
        return {"p_over": 0.5, "p_under": 0.5, "p_push": 0.0, "family": "empirical_insufficient"}
    # Suavizado de Laplace: evita 0/1 con muestras pequenas.
    n = arr.size
    p_over = float((np.sum(arr > line) + 1.0) / (n + 2.0))
    p_under = float((np.sum(arr < line) + 1.0) / (n + 2.0))
    p_push = float(np.mean(np.isclose(arr, line)))
    return _finish(p_over, p_under, p_push, "empirical")


def over_under_probability(
    stat_key: str,
    projection: float,
    std: float,
    line: float,
    *,
    samples: Optional[Sequence[float]] = None,
) -> Dict[str, Any]:
    """Elige la distribucion correcta segun el mercado."""
    if stat_key in COMBINED_STATS and samples:
        # La CDF empirica se escala al nivel proyectado para no mezclar el
        # promedio historico con el ajuste de matchup/lesiones.
        arr = np.asarray([float(x) for x in samples if x is not None], dtype=float)
        if arr.size >= 3:
            mean_logs = float(arr.mean())
            if mean_logs > 0:
                scaled = arr * (max(1e-6, projection) / mean_logs)
            else:
                scaled = arr
            return empirical_over_under(scaled, line)

    if stat_key == "player_threes":
        variance = max(projection, float(std) ** 2)
        return negative_binomial_over_under(projection, variance, line)

    if stat_key in ("player_assists", "player_rebounds"):
        variance = max(projection, float(std) ** 2)
        return negative_binomial_over_under(projection, variance, line)

    if stat_key in COMBINED_STATS:
        return truncated_normal_over_under(projection, std, line)

    # Puntos: normal truncada en 0. Fallback conservador.
    return truncated_normal_over_under(projection, std, line)


def sample_projection(
    projection: float,
    std: float,
    n_eff: float,
    rng: np.random.Generator,
) -> float:
    """Bootstrap parametrico de la media proyectada."""
    n_eff = max(1.0, float(n_eff or 1.0))
    se = max(0.05, float(std or 1.0) / math.sqrt(n_eff))
    return float(rng.normal(projection, se))


def probability_for_projection(
    stat_key: str,
    projection: float,
    std: float,
    line: float,
    *,
    samples: Optional[Sequence[float]] = None,
) -> Dict[str, Any]:
    return over_under_probability(stat_key, projection, std, line, samples=samples)
