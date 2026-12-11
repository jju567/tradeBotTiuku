import os
from pathlib import Path


def load_env_file(filepath: str = ".env") -> dict:
    """Reads key-value pairs from a .env file."""
    configs = {}
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" in line:
                        key, val = line.split("=", 1)
                        configs[key.strip()] = val.strip().strip('"').strip("'")
        except Exception as e:
            print(f"Warning: Could not read .env file at {filepath}: {e}")
    return configs


# Load environment variables
env = load_env_file()

APP_VERSION = "2.0.0"

# Base & Directory paths
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / env.get("DATA_DIR", "data")
LOG_DIR = BASE_DIR / env.get("LOG_DIR", "logs")
REPORT_OUTPUT_DIR = BASE_DIR / env.get("REPORT_OUTPUT_DIR", "reports")
ETF_WATCHLIST_PATH = DATA_DIR / "etf_watchlist.json"

# Ensure required directories exist
for directory in [DATA_DIR, LOG_DIR, REPORT_OUTPUT_DIR]:
    directory.mkdir(parents=True, exist_ok=True)

# API Keys & Services (Unified on OpenRouter & Gemini Flash Lite)
DEFAULT_OPENROUTER_MODEL = "google/gemini-3.5-flash-lite"
RETIRED_OPENROUTER_MODELS = {
    "google/gemini-2.5-flash": DEFAULT_OPENROUTER_MODEL,
    "meta-llama/llama-3-8b-instruct:free": "google/gemini-2.5-flash-lite",
}


def resolve_openrouter_model(model: str | None) -> str:
    """Maps retired OpenRouter model IDs to active equivalents."""
    m = (model or "").strip()
    if not m:
        return DEFAULT_OPENROUTER_MODEL
    return RETIRED_OPENROUTER_MODELS.get(m, m)


OPENROUTER_API_KEY = env.get("OPENROUTER_API_KEY", os.environ.get("OPENROUTER_API_KEY", ""))
OPENROUTER_MODEL = resolve_openrouter_model(
    env.get("OPENROUTER_MODEL", os.environ.get("OPENROUTER_MODEL", DEFAULT_OPENROUTER_MODEL))
)
OPENROUTER_FALLBACK_MODEL = resolve_openrouter_model(
    env.get("OPENROUTER_FALLBACK_MODEL", os.environ.get("OPENROUTER_FALLBACK_MODEL", "google/gemini-2.5-flash-lite"))
)
OPENROUTER_BASE_URL = env.get("OPENROUTER_BASE_URL", os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"))

OPENAI_API_KEY = OPENROUTER_API_KEY or env.get("OPENAI_API_KEY", os.environ.get("OPENAI_API_KEY", ""))
OPENAI_MODEL = resolve_openrouter_model(
    env.get("OPENROUTER_MODEL", env.get("OPENAI_MODEL", DEFAULT_OPENROUTER_MODEL))
)

# Nordnet Credentials & API Settings
NORDNET_USERNAME = env.get("NORDNET_USERNAME", "")
NORDNET_PASSWORD = env.get("NORDNET_PASSWORD", "")
NORDNET_SERVICE_KEY = env.get("NORDNET_SERVICE_KEY", "")
NORDNET_ACCOUNT_ID = env.get("NORDNET_ACCOUNT_ID", "12345678")
NORDNET_ENV = env.get("NORDNET_ENV", "sandbox").lower()  # 'sandbox' or 'production'

# Portfolio & Financial Settings
CURRENCY = env.get("CURRENCY", "EUR")

def _get_float(key: str, default: float) -> float:
    val = env.get(key, os.environ.get(key, str(default)))
    try:
        return float(val)
    except (ValueError, TypeError):
        return default

def _get_int(key: str, default: int) -> int:
    val = env.get(key, os.environ.get(key, str(default)))
    try:
        return int(val)
    except (ValueError, TypeError):
        return default

INITIAL_BALANCE = _get_float("INITIAL_BALANCE", 10000.0)

# Nordnet Brokerage Fee Tiers
# Taso 4 (0 kauppaa/kk): Kotimaa min 9.00 EUR / Ulkomaat min 15.00 EUR (0.20%)
# Taso 3 (1-10 kauppaa/kk): Kotimaa min 7.00 EUR / Ulkomaat min 15.00 EUR (0.15%)
# Taso 2 (11-50 kauppaa/kk): Kotimaa min 5.00 EUR / Ulkomaat min 13.00 EUR (0.10%)
# Taso 1 (>50 kauppaa/kk): Kotimaa min 3.00 EUR / Ulkomaat min 10.00 EUR (0.06%)
NORDNET_FEE_TIER = _get_int("NORDNET_FEE_TIER", 4)

NORDNET_TIERS = {
    1: {"min_eur": 3.00, "min_foreign_eur": 10.00, "percent": 0.0006},
    2: {"min_eur": 5.00, "min_foreign_eur": 13.00, "percent": 0.0010},
    3: {"min_eur": 7.00, "min_foreign_eur": 15.00, "percent": 0.0015},
    4: {"min_eur": 9.00, "min_foreign_eur": 15.00, "percent": 0.0020},
}

_tier_info = NORDNET_TIERS.get(NORDNET_FEE_TIER, NORDNET_TIERS[4])
COMMISSION_MIN_EUR = _get_float("COMMISSION_MIN_EUR", _tier_info["min_eur"])
COMMISSION_MIN_FOREIGN_EUR = _get_float("COMMISSION_MIN_FOREIGN_EUR", _tier_info["min_foreign_eur"])
COMMISSION_PERCENT = _get_float("COMMISSION_PERCENT", _tier_info["percent"])


def calculate_commission(symbol: str, trade_value: float) -> float:
    """Calculates estimated Nordnet commission based on asset market venue (Domestic vs Foreign vs Nordnet Funds)."""
    if symbol.startswith("NN_"):
        return 0.0  # Nordnet index funds have 0 EUR brokerage fee
    
    if symbol.endswith(".HE"):
        min_fee = COMMISSION_MIN_EUR  # Domestic OMX Helsinki
    else:
        min_fee = COMMISSION_MIN_FOREIGN_EUR  # Foreign exchange (Xetra .DE, LSE .L, US)

    return max(min_fee, round(trade_value * COMMISSION_PERCENT, 2))


def get_min_trade_size_for_symbol(symbol: str, max_fee_ratio: float = 0.025) -> float:
    """Returns minimum recommended trade size in EUR to keep commission below max_fee_ratio (default 2.5%)."""
    if symbol.startswith("NN_"):
        return 50.0  # Minimal size for fee-free index funds
    
    min_fee = COMMISSION_MIN_EUR if symbol.endswith(".HE") else COMMISSION_MIN_FOREIGN_EUR
    return max(MIN_TRADE_EUR, round(min_fee / max_fee_ratio, 2))


def _get_bool(key: str, default: bool = False) -> bool:
    val = env.get(key, os.environ.get(key, str(default))).lower()
    return val in ("true", "1", "yes", "on")


# Investment Strategy Settings
INVESTMENT_STRATEGY = env.get("INVESTMENT_STRATEGY", "HYBRID").upper()

STRATEGY_PROFILES = {
    "SWING_TRADING": {
        "name": "Swing Trading (Nopeat voiton keräykset)",
        "take_profit_pct": _get_float("SWING_TRADING_TP", 0.10),
        "stop_loss_pct": _get_float("SWING_TRADING_SL", 0.08),
        "ai_description": "Aktiivinen swing-trading. Tavoitteena nopeat 8-15% voiton kotiutukset ja tiukka riskienhallinta.",
    },
    "LONG_TERM": {
        "name": "Long-Term Investing (Pitkäaikainen sijoittaminen)",
        "take_profit_pct": _get_float("LONG_TERM_TP", 0.50),
        "stop_loss_pct": _get_float("LONG_TERM_SL", 0.25),
        "ai_description": "Pitkäaikainen osta ja pidä -sijoittaminen. Tavoitteena korkoa korolle -kasvu ja fundamenttilaatu.",
    },
    "HYBRID": {
        "name": "Hybrid Strategy (Sekamuotoinen)",
        "take_profit_pct": _get_float("HYBRID_TP", 0.20),
        "stop_loss_pct": _get_float("HYBRID_SL", 0.15),
        "ai_description": "Tasapainotettu yhdistelmästrategia, jossa ETF:ät pidetään pitkässä salkussa ja osakkeissa hyödynnetään swing-mahdollisuuksia.",
    },
}

# Safety Rails & Fee Thresholds
REBALANCE_INTERVAL_DAYS = _get_int("REBALANCE_INTERVAL_DAYS", 7)
MIN_TRADE_EUR = _get_float("MIN_TRADE_EUR", 200.0)            # Minimum baseline trade size
MAX_POSITION_WEIGHT = _get_float("MAX_POSITION_WEIGHT", 0.20)   # Max 20% weight per stock
TARGET_CASH_PERCENT = _get_float("TARGET_CASH_PERCENT", 0.05)   # 5% cash buffer
STOP_LOSS_PERCENT = _get_float("STOP_LOSS_PERCENT", 0.15)       # 15% stop loss threshold
TAKE_PROFIT_PERCENT = _get_float("TAKE_PROFIT_PERCENT", 0.20)   # 20% take profit threshold
MARKET_VOLATILITY_THRESHOLD = _get_float("MARKET_VOLATILITY_THRESHOLD", 0.04) # 4% intraday swing threshold
MONITOR_INTERVAL_MINUTES = _get_int("MONITOR_INTERVAL_MINUTES", 15) # 15 min poll interval
ALERT_COOLDOWN_HOURS = _get_float("ALERT_COOLDOWN_HOURS", 24.0)  # 24 hours cooldown between repeat alerts
ENABLE_MARKET_MONITOR = _get_bool("ENABLE_MARKET_MONITOR", True)


def get_holding_strategy(holding_meta: dict, global_strategy: str = None) -> str:
    """Determines active strategy profile for a specific holding."""
    if holding_meta.get("hodl", False):
        return "LONG_TERM"
    
    holding_strat = holding_meta.get("strategy")
    if holding_strat and holding_strat.upper() in STRATEGY_PROFILES:
        return holding_strat.upper()
    
    eff_global = (global_strategy or INVESTMENT_STRATEGY).upper()
    if eff_global in STRATEGY_PROFILES:
        return eff_global
    
    return "HYBRID"


def get_holding_strategy_params(holding_meta: dict, global_strategy: str = None) -> dict:
    """Returns exact strategy profile parameters for a specific holding."""
    strat = get_holding_strategy(holding_meta, global_strategy)
    return STRATEGY_PROFILES.get(strat, STRATEGY_PROFILES["HYBRID"])


# Email & Notification Settings
ENABLE_EMAIL_REPORTS = _get_bool("ENABLE_EMAIL_REPORTS", False)
SMTP_SERVER = env.get("SMTP_SERVER", os.environ.get("SMTP_SERVER", "smtp.gmail.com"))
SMTP_PORT = _get_int("SMTP_PORT", 587)
SMTP_USERNAME = env.get("SMTP_USERNAME", os.environ.get("SMTP_USERNAME", ""))
SMTP_PASSWORD = env.get("SMTP_PASSWORD", os.environ.get("SMTP_PASSWORD", ""))
EMAIL_TO = env.get("EMAIL_TO", os.environ.get("EMAIL_TO", ""))
EMAIL_FROM = env.get("EMAIL_FROM", os.environ.get("EMAIL_FROM", SMTP_USERNAME))

# Automation & Schedule
WEEKLY_REPORT_DAY = env.get("WEEKLY_REPORT_DAY", "monday").lower()

# Local State & Persistence File Paths
TIUKU_PORTFOLIO_FILE = BASE_DIR / "tiuku_portfolio.json"
HOLDINGS_FILE = DATA_DIR / "holdings.json"
PORTFOLIO_HISTORY_FILE = DATA_DIR / "portfolio_history.json"
REBALANCE_PROPOSALS_FILE = DATA_DIR / "rebalance_proposals.json"
MONITOR_COOLDOWN_FILE = DATA_DIR / "monitor_cooldowns.json"
APP_LOG_FILE = LOG_DIR / "app.log"
TRADE_LOG_FILE = LOG_DIR / "trades.log"

