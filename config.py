"""Configuracion central de NBA Quant Bot Colombia.

Version 3.2. Todos los valores sensibles se leen desde variables de entorno /
``.env``. El archivo ``.env`` real NUNCA debe subirse al repositorio.
"""

import os
import re
from dotenv import load_dotenv

load_dotenv()

VERSION = "3.2.3"
TIMEZONE = os.getenv("TIMEZONE", "America/Bogota")

_PLACEHOLDERS = {
    "",
    "tu_token_aqui",
    "tu_chat_id_aqui",
    "changeme",
    "your_token_here",
    "your_chat_id_here",
}


def _clean_env(name: str) -> str:
    value = (os.getenv(name, "") or "").strip()
    return "" if value.lower() in _PLACEHOLDERS else value


def telegram_token_valid(token: str = "") -> bool:
    value = (token or "").strip()
    return bool(re.fullmatch(r"\d{6,}:[A-Za-z0-9_-]{30,}", value))


def telegram_chat_valid(chat_id: str = "") -> bool:
    return bool(re.fullmatch(r"-?\d{3,}", (chat_id or "").strip()))

# ---------------------------------------------------------------------------
# Credenciales / API
# ---------------------------------------------------------------------------
TELEGRAM_BOT_TOKEN = _clean_env("TELEGRAM_BOT_TOKEN")
_chat_raw = _clean_env("TELEGRAM_CHAT_ID")
TELEGRAM_CHAT_ID = _chat_raw if telegram_chat_valid(_chat_raw) else ""
ODDS_API_KEY = _clean_env("ODDS_API_KEY")

# Token obligatorio para escrituras y /api/nba/contrast. Sin token: 401.
API_TOKEN = _clean_env("API_TOKEN")
ALLOWED_HOSTS = [
    h.strip()
    for h in os.getenv("ALLOWED_HOSTS", "127.0.0.1,localhost").split(",")
    if h.strip()
]

API_HOST = os.getenv("API_HOST", "127.0.0.1")
API_PORT = int(os.getenv("API_PORT", "8000"))
API_BASE_URL = os.getenv("API_BASE_URL", f"http://{API_HOST}:{API_PORT}")

# ---------------------------------------------------------------------------
# Persistencia
# ---------------------------------------------------------------------------
DB_PATH = os.getenv("DB_PATH", "data/nba_quant_v3.sqlite")
REFRESH_INTERVAL_MIN = int(os.getenv("REFRESH_INTERVAL_MIN", "20"))
AUTO_REFRESH = os.getenv("AUTO_REFRESH", "true").lower() in {"1", "true", "yes", "on"}
STATS_TTL_HOURS = float(os.getenv("STATS_TTL_HOURS", "6"))
ODDS_HISTORY_DAYS = int(os.getenv("ODDS_HISTORY_DAYS", "30"))
PICKS_MAX_AGE_MIN = int(os.getenv("PICKS_MAX_AGE_MIN", "30"))
ENABLE_GAME_PICKS = os.getenv("ENABLE_GAME_PICKS", "false").lower() in {"1", "true", "yes", "on"}
ENABLE_CLOSING_SCHEDULER = os.getenv("ENABLE_CLOSING_SCHEDULER", "true").lower() in {"1", "true", "yes", "on"}
CLOSING_LOOKAHEAD_MIN = int(os.getenv("CLOSING_LOOKAHEAD_MIN", "5"))
CLOSING_POLL_SECONDS = int(os.getenv("CLOSING_POLL_SECONDS", "45"))

# ---------------------------------------------------------------------------
# Bankroll y riesgo (v3.2: mucho mas conservador que v2.2)
# ---------------------------------------------------------------------------
INITIAL_BANKROLL_COP = float(os.getenv("INITIAL_BANKROLL_COP", "30000"))
MAX_STAKE_PCT = float(os.getenv("MAX_STAKE_PCT", "0.02"))
MIN_STAKE_COP = int(os.getenv("MIN_STAKE_COP", "500"))
MAX_DAILY_EXPOSURE_PCT = float(os.getenv("MAX_DAILY_EXPOSURE_PCT", "0.15"))
MAX_PLAYER_EXPOSURE_PCT = float(os.getenv("MAX_PLAYER_EXPOSURE_PCT", "0.05"))
MAX_MARKET_EXPOSURE_PCT = float(os.getenv("MAX_MARKET_EXPOSURE_PCT", "0.08"))
MAX_PARLAY_ODDS = float(os.getenv("MAX_PARLAY_ODDS", "2.50"))
PARLAY_CORRELATION_PENALTY = float(os.getenv("PARLAY_CORRELATION_PENALTY", "0.85"))

# Fracciones de Kelly por Tier. v2.2 usaba 0.25/0.18/0.10.
KELLY_FRACTIONS = {
    "A": float(os.getenv("KELLY_A", "0.10")),
    "B": float(os.getenv("KELLY_B", "0.06")),
    "C": float(os.getenv("KELLY_C", "0.03")),
}

# ---------------------------------------------------------------------------
# Modelo hibrido
# ---------------------------------------------------------------------------
# Pesos historicos conservados por compatibilidad. El peso estadistico real
# se calcula por mercado + liquidez en models.hybrid_engine.
WEIGHT_MARKET = 0.55
WEIGHT_STATS = 0.45

# Peso base de la estadistica en log-odds. El resto es mercado.
MARKET_STAT_WEIGHTS = {
    "player_points": 0.42,
    "player_rebounds": 0.40,
    "player_assists": 0.38,
    "player_threes": 0.34,
    "player_pra": 0.40,
    "player_pr": 0.38,
    "player_pa": 0.37,
    "player_ra": 0.36,
}
# Cuantos libros mas => mercado mas eficiente => menos peso a la estadistica.
LIQUIDITY_STAT_PENALTY = 0.04
MIN_STAT_WEIGHT = 0.15
MAX_STAT_WEIGHT = 0.60
LOW_SAMPLE_MAX_STAT_WEIGHT = 0.25

# Incertidumbre del edge: bootstrap de la proyeccion.
BOOTSTRAP_SAMPLES = int(os.getenv("BOOTSTRAP_SAMPLES", "300"))
BOOTSTRAP_SEED = int(os.getenv("BOOTSTRAP_SEED", "42"))
K_EDGE = float(os.getenv("K_EDGE", "1.0"))

# Shrinkage jerarquico de la desviacion estandar por posicion.
STD_SHRINK_K = int(os.getenv("STD_SHRINK_K", "5"))
MIN_GAME_LOGS = int(os.getenv("MIN_GAME_LOGS", "5"))
GAME_LOGS_LAST_N = int(os.getenv("GAME_LOGS_LAST_N", "15"))
MAX_INJURY_BUMP = float(os.getenv("MAX_INJURY_BUMP", "0.12"))
MAX_TOTAL_ADJUSTMENT = float(os.getenv("MAX_TOTAL_ADJUSTMENT", "0.15"))
ONE_SIDED_MARGIN = float(os.getenv("ONE_SIDED_MARGIN", "0.07"))

# ---------------------------------------------------------------------------
# Scrapers
# ---------------------------------------------------------------------------
SCRAPER_REQUESTS_PER_SECOND = float(os.getenv("SCRAPER_REQUESTS_PER_SECOND", "4.0"))
SCRAPER_BURST = int(os.getenv("SCRAPER_BURST", "8"))
SCRAPER_MAX_RETRIES = int(os.getenv("SCRAPER_MAX_RETRIES", "3"))
SCRAPER_BACKOFF_BASE = float(os.getenv("SCRAPER_BACKOFF_BASE", "0.6"))
SCRAPER_TIMEOUT = float(os.getenv("SCRAPER_TIMEOUT", "15"))
KAMBI_DETAIL_WORKERS = int(os.getenv("KAMBI_DETAIL_WORKERS", "3"))
KAMBI_MAX_PROP_EVENTS = int(os.getenv("KAMBI_MAX_PROP_EVENTS", "50"))
KAMBI_FRESHNESS_SECONDS = int(os.getenv("KAMBI_FRESHNESS_SECONDS", "0"))
KAMBI_DEBUG_SAMPLE = os.getenv("KAMBI_DEBUG_SAMPLE", "true").lower() in {"1", "true", "yes", "on"}
# Kambi publica actualmente props de umbral ("10+ puntos") solo con outcome
# Yes (OT_YES). v2.2 exigia over+under y por eso los descartaba. v3.2.1 puede
# modelar una sola cara usando la cuota implicita; se puede desactivar.
ALLOW_ONE_SIDED_PROPS = os.getenv("ALLOW_ONE_SIDED_PROPS", "false").lower() in {"1", "true", "yes", "on"}
BETANO_MIN_EVENTS = int(os.getenv("BETANO_MIN_EVENTS", "1"))
DEBUG_HTML_DIR = os.getenv("DEBUG_HTML_DIR", "data/debug")

# ---------------------------------------------------------------------------
# Umbrales de Tiers para sencillas (sin cambios de v2.2)
# ---------------------------------------------------------------------------
TIER_A_MIN_PROB = 0.58
TIER_A_MIN_ODDS = 1.40
TIER_A_MAX_ODDS = 1.92
TIER_A_MIN_EV = 0.015

TIER_B_MIN_PROB = 0.50
TIER_B_MIN_ODDS = 1.75
TIER_B_MAX_ODDS = 2.35
TIER_B_MIN_EV = 0.025

TIER_C_MIN_PROB = 0.36
TIER_C_MIN_ODDS = 2.10
TIER_C_MAX_ODDS = 3.80
TIER_C_MIN_EV = 0.030
