import os
from dotenv import load_dotenv

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
ODDS_API_KEY = os.getenv("ODDS_API_KEY", "")

INITIAL_BANKROLL_COP = float(os.getenv("INITIAL_BANKROLL_COP", "30000"))
MAX_STAKE_PCT = float(os.getenv("MAX_STAKE_PCT", "0.04"))
MIN_STAKE_COP = int(os.getenv("MIN_STAKE_COP", "500"))

API_HOST = os.getenv("API_HOST", "127.0.0.1")
API_PORT = int(os.getenv("API_PORT", "8000"))
API_BASE_URL = os.getenv("API_BASE_URL", f"http://{API_HOST}:{API_PORT}")

DB_PATH = os.getenv("DB_PATH", "data/nba_quant_v2.sqlite")
REFRESH_INTERVAL_MIN = int(os.getenv("REFRESH_INTERVAL_MIN", "20"))

# Pesos del modelo hibrido (mercado + estadistica)
WEIGHT_MARKET = 0.55
WEIGHT_STATS = 0.45

# Umbrales de Tiers para sencillas
TIER_A_MIN_PROB = 0.58       # >= 58% probabilidad estimada (alta fidelidad)
TIER_A_MIN_ODDS = 1.40
TIER_A_MAX_ODDS = 1.92
TIER_A_MIN_EV = 0.015        # +1.5% EV minimo

TIER_B_MIN_PROB = 0.50       # 50% - 58% probabilidad (valor estandar)
TIER_B_MIN_ODDS = 1.75
TIER_B_MAX_ODDS = 2.35
TIER_B_MIN_EV = 0.025        # +2.5% EV minimo

TIER_C_MIN_PROB = 0.36       # 36% - 50% (opcionales / "por si acaso")
TIER_C_MIN_ODDS = 2.10
TIER_C_MAX_ODDS = 3.80
TIER_C_MIN_EV = 0.030        # +3.0% EV minimo

# Tope de combinada segura (solo piernas Tier A)
MAX_PARLAY_ODDS = 2.50
