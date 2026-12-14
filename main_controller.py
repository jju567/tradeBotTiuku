"""
main_controller.py - Master Live Daemon for Multi-Portfolio Live Walk-Forward Testing.

Orchestrates 10 parallel paper-trading portfolios with independent parameterizations:
1. Shared Market Data Ingestion (Fetched ONCE per cycle):
   - Ingests data/clean_microcap_universe.csv (106 liquid micro-caps).
   - Fetches live quotes, 20d ADV, and exchange rates strictly ONCE.
   - Pre-computes deterministic financials and LLM/rule-based news radar once per cycle.
2. Multi-Portfolio Execution (P1_Base to P10_Micro_Sniper):
   - Defined in portfolios_config.yaml.
   - Independent state files: data/portfolios/portfolio_<id>_state.json
   - Independent trade logs: data/portfolios/portfolio_<id>_history.csv
   - Independent equity snapshots: data/portfolios/portfolio_<id>_history.json
3. Parameterized Rules per Portfolio:
   - Strategy: Profile B (Deep Value) vs Profile A (Quality Growth)
   - Dead Money Days: 90d, 180d, or 365d
   - Minimum ADV: 50k, 150k, or 250k EUR/USD
   - Position Sizing & Slots: start_cash / slots (e.g., 5 slots = 2,000€, 10 slots = 1,000€, 20 slots = 500€)
   - Geographic Universe: Nordic Only (FI, SE), US Only, or All (FI, SE, US)
   - Extra Filters: e.g. price_to_cash < 0.5
4. Real-Time Email Alerts via email_notifier.py:
   - Dispatches BUY, SELL, and WARN alerts per portfolio with exact ID tagging.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import re
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd
import schedule
import yfinance as yf
import yaml

# Configure cross-platform terminal encoding (Windows cp1252 fix)
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Ensure workspace root is in sys.path
_current_dir = Path(__file__).resolve().parent
BASE_DIR = _current_dir.parent if _current_dir.name == "screener" else _current_dir
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from dotenv import load_dotenv
load_dotenv(BASE_DIR / ".env")

from email_notifier import send_error_alert, send_portfolio_alert, send_run_summary_email
from screener.financial_metrics_engine import (
    audit_candidates_data,
    calculate_candidate_score,
    evaluate_profiles,
    get_hard_financials,
)
from screener.nlp_analyzer import rule_based_analyze_core_fundamentals
from screener.portfolio_manager import evaluate_position
from screener.web_verifier import (
    FATAL_RED_FLAG_PATTERNS,
    RED_FLAG_PATTERNS,
    WARN_PATTERNS,
    TURNAROUND_CATALYST_PATTERNS,
)
from screener.tiered_filters import (
    matches_universe_filter,
    get_market_cap_in_eur,
    get_market_cap_in_usd,
    get_adv_in_eur,
)
from quant_analytics import calculate_top_picks_conviction

# Backwards compatibility exports
try:
    from screener.main_controller import (
        ScreenerPipelineController,
        load_nordnet_universe,
        match_universe_item,
    )
except ImportError:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("master_daemon")

# Path Constants
DEFAULT_PORTFOLIOS_YAML = BASE_DIR / "portfolios_config.yaml"
PORTFOLIOS_DIR = BASE_DIR / "data" / "portfolios"
DEFAULT_CLEAN_UNIVERSE_CSV = BASE_DIR / "data" / "clean_microcap_universe.csv"
DEFAULT_NLP_ARCHIVE_CSV = BASE_DIR / "data" / "nlp_decisions_archive.csv"
DEFAULT_OPERATIONAL_METRICS_JSON = BASE_DIR / "data" / "operational_metrics.json"
DEFAULT_DAEMON_STATUS_JSON = BASE_DIR / "data" / "daemon_status.json"

# Legacy fallback paths for backwards compatibility
DEFAULT_PAPER_ACCOUNT_JSON = BASE_DIR / "data" / "paper_account.json"
DEFAULT_OPEN_POSITIONS_CSV = BASE_DIR / "data" / "open_positions.csv"
DEFAULT_TRADE_HISTORY_CSV = BASE_DIR / "data" / "trade_history.csv"
DEFAULT_PORTFOLIO_HISTORY_JSON = BASE_DIR / "data" / "portfolio_history.json"


def _atomic_write_json(target_path: Path, payload: Any, ensure_ascii: bool = False) -> None:
    """Writes JSON atomically via a PID-scoped temporary file and os.replace to prevent partial reads."""
    target_path = Path(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=ensure_ascii)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass
        raise


def _safe_load_json_list(target_path: Path, retries: int = 3) -> Optional[List[Dict[str, Any]]]:
    """
    Safely loads a JSON list (such as portfolio_*_history.json).
    - Retries on transient read/decode errors (e.g. concurrent network/SMB access).
    - Falls back to regex object recovery if the file tail was truncated.
    - Returns None if a non-empty file cannot be read at all, preventing callers from wiping history.
    """
    target_path = Path(target_path)
    if not target_path.exists():
        return []
    try:
        if target_path.stat().st_size == 0:
            return []
    except Exception:
        pass

    raw_text = ""
    for attempt in range(retries):
        try:
            raw_text = target_path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
            if isinstance(data, list):
                return data
        except Exception:
            if attempt < retries - 1:
                time.sleep(0.1)

    # Regex recovery for truncated JSON list of flat objects
    if raw_text:
        recovered: List[Dict[str, Any]] = []
        for match in re.findall(r"\{[^{}]+\}", raw_text):
            try:
                obj = json.loads(match)
                if isinstance(obj, dict):
                    recovered.append(obj)
            except Exception:
                continue
        if recovered:
            logger.warning(f"Recovered {len(recovered)} JSON entries from partially truncated {target_path.name}")
            return recovered

    return None


def load_operational_metrics(metrics_path: Path = DEFAULT_OPERATIONAL_METRICS_JSON) -> Dict[str, Any]:
    """Loads lightweight operational health counters (LLM fallback rate, data freshness blocks)."""
    default_metrics = {
        "nlp_evaluations_total": 0,
        "llm_calls_attempted": 0,
        "llm_fallbacks": 0,
        "llm_fallback_rate_pct": 0.0,
        "freshness_checks_total": 0,
        "freshness_blocks": 0,
        "freshness_block_rate_pct": 0.0,
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "status": "HEALTHY",
    }
    if metrics_path.exists():
        try:
            with open(metrics_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
                default_metrics.update(saved)
        except Exception as e:
            logger.debug(f"Could not load operational metrics from {metrics_path}: {e}")
    return default_metrics


def save_operational_metrics(metrics: Dict[str, Any], metrics_path: Path = DEFAULT_OPERATIONAL_METRICS_JSON) -> None:
    """Saves updated operational health counters to JSON disk storage."""
    try:
        metrics_path.parent.mkdir(parents=True, exist_ok=True)
        llm_attempts = max(metrics.get("llm_calls_attempted", 0), metrics.get("nlp_evaluations_total", 0))
        fallbacks = metrics.get("llm_fallbacks", 0)
        metrics["llm_fallback_rate_pct"] = round((fallbacks / max(llm_attempts, 1)) * 100.0, 1)

        f_checks = metrics.get("freshness_checks_total", 0)
        f_blocks = metrics.get("freshness_blocks", 0)
        metrics["freshness_block_rate_pct"] = round((f_blocks / max(f_checks, 1)) * 100.0, 1)
        metrics["last_updated"] = datetime.now(timezone.utc).isoformat()

        if llm_attempts < 10 or f_checks < 10:
            metrics["status"] = "INITIALIZING (Pieni otos — odottaa syklejä)"
        elif metrics["llm_fallback_rate_pct"] > 30.0:
            metrics["status"] = "DEGRADED (High LLM Fallback)"
        elif metrics["freshness_block_rate_pct"] > 30.0:
            metrics["status"] = "DATA STALE (High Latency)"
        else:
            metrics["status"] = "HEALTHY"

        _atomic_write_json(metrics_path, metrics, ensure_ascii=True)
    except Exception as e:
        logger.warning(f"Failed to save operational metrics to {metrics_path}: {e}")


def append_nlp_decision(
    ticker: str,
    headline: str,
    llm_decision: str,
    reasoning: str,
    archive_path: Optional[Path] = None,
    timestamp: Optional[str] = None,
) -> None:
    """
    Appends an evaluated press release / news decision to the permanent NLP decision archive CSV.
    Header: Timestamp, Ticker, Headline, LLM_Decision, Reasoning
    """
    clean_headline = " ".join(str(headline).split()) if headline else ""
    if not clean_headline:
        # Strictly skip writing empty headlines to the archive CSV
        return

    target_path = archive_path or DEFAULT_NLP_ARCHIVE_CSV
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        file_exists = target_path.exists()
        ts = timestamp or datetime.now(timezone.utc).isoformat()

        # Sanitize single-line strings
        clean_ticker = str(ticker).strip().upper()
        clean_decision = str(llm_decision).strip().upper()
        clean_reasoning = " ".join(str(reasoning).split())

        with open(target_path, "a", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            if not file_exists or target_path.stat().st_size == 0:
                writer.writerow(["Timestamp", "Ticker", "Headline", "LLM_Decision", "Reasoning"])
            writer.writerow([ts, clean_ticker, clean_headline, clean_decision, clean_reasoning])
    except Exception as e:
        logger.warning(f"Failed to record NLP decision to {target_path}: {e}")


# Strict Fee & Execution Parameters
MIN_BROKER_FEE = 9.00           # Flat domestic (.HE) minimum broker commission (€9.00)
MIN_BROKER_FOREIGN_FEE = 15.00   # Flat foreign (US, .ST, .DE) minimum broker commission (€15.00)
VARIABLE_BROKER_FEE_PCT = 0.002 # 0.20% variable broker commission
MAX_ADV_ALLOCATION_PCT = 0.10   # Max 10% of 20-day ADV to protect order book liquidity
REENTRY_COOLDOWN_DAYS = 30      # 30-day anti-whipsaw cooldown after selling a position
STARTING_BALANCE = 10_000.0     # Default starting balance per portfolio


def get_broker_min_fee_acc(ticker: str = "") -> float:
    """Returns minimum brokerage fee in EUR (9.00 for domestic .HE, 15.00 for foreign)."""
    if not ticker:
        return MIN_BROKER_FEE
    t_up = str(ticker).upper()
    return MIN_BROKER_FEE if t_up.endswith(".HE") else MIN_BROKER_FOREIGN_FEE


def calculate_fx_fee(gross_amount_acc: float, trade_curr: str, acc_curr: str = "EUR") -> float:
    """Calculates Nordnet's 0.25% FX conversion fee (OST/AOT) when trade currency differs from account currency."""
    if not trade_curr or str(trade_curr).upper() == str(acc_curr).upper():
        return 0.0
    return round(abs(gross_amount_acc) * 0.0025, 2)


from screener.currency_utils import (
    get_live_fx_rates,
    get_ticker_currency,
    get_fx_to_account,
    get_ticker_region,
)



def calculate_rsi(prices: pd.Series, period: int = 14) -> float:
    """Calculates Relative Strength Index (RSI)."""
    if len(prices) < period + 1:
        return 50.0
    delta = prices.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.rolling(window=period, min_periods=period).mean()
    avg_loss = loss.rolling(window=period, min_periods=period).mean()
    valid_g = avg_gain.dropna()
    valid_l = avg_loss.dropna()
    if valid_g.empty or valid_l.empty:
        return 50.0
    last_gain = float(valid_g.iloc[-1])
    last_loss = float(valid_l.iloc[-1])
    if last_gain == 0.0 and last_loss == 0.0:
        return 50.0
    if last_loss == 0.0:
        return 100.0
    rs = last_gain / last_loss
    return float(100.0 - (100.0 / (1.0 + rs)))


def calculate_transaction_fee(gross_value: float, min_fee: float = MIN_BROKER_FEE) -> float:
    """Calculates realistic transaction fee: max(Gross Value * 0.20%, min_fee)."""
    return max(gross_value * VARIABLE_BROKER_FEE_PCT, min_fee)


@dataclass
class PortfolioConfig:
    portfolio_id: str
    strategy: str = "Profile B"
    dead_money_days: int = 180
    min_adv: float = 50000.0
    slots: int = 10
    start_cash: float = 10000.0
    regions: List[str] = field(default_factory=lambda: ["FI", "SE", "US"])
    extra_filter: Optional[str] = None
    slot_size: Optional[float] = None
    min_conviction_score: Optional[int] = None
    min_exit_conviction_score: Optional[int] = None
    required_tags: List[str] = field(default_factory=list)
    volume_surge_multiplier: float = 3.0
    min_price_change_pct: float = 2.0
    trailing_stop_pct: float = 0.06
    max_holding_days: int = 21
    require_nlp_clean: bool = True
    min_adv_20d: Optional[float] = None
    # Task 1: Exhaustion & Overbought filter for momentum breakouts
    max_3d_runup_pct: Optional[float] = 0.40
    max_rsi_14: Optional[float] = 80.0
    # Task 2: Partial Take-Profit for fundamental portfolios
    partial_take_profit: bool = False
    take_profit_threshold_pct: float = 0.25
    partial_sell_fraction: float = 0.50
    partial_trailing_stop_pct: float = 0.15
    # Task 4: Region-differentiated Stop-Loss (US -8%, Nordic -12%)
    stop_loss_pct: Optional[float] = None
    us_stop_loss_pct: float = 0.08
    nordic_stop_loss_pct: float = 0.12
    # Task 3: Market Regime cash buffer in CHOPPY/BEAR market
    market_regime_cash_buffer_pct: float = 0.40
    # Architecture requirements: Smart Routing, Strict Limit Orders & Tax Drag Optimization
    order_type: str = "LIMIT"
    limit_buffer_pct: float = 0.002
    time_in_force: str = "FOK_15MIN"
    account_tax_profile: str = "AOT"
    description: Optional[str] = None
    ignore_hodl_positions: bool = False
    portfolio_max_drawdown_alert_pct: float = -15.0
    risk_off_recovery_pct: float = -8.0
    reconcile_p13_next_day_fills: bool = False
    max_new_buys_per_cycle: Optional[int] = None
    min_days_between_buys: Optional[int] = None
    max_new_buys_per_7d: Optional[int] = None
    sub_strategies: Dict[str, Any] = field(default_factory=dict)
    execution_constraints: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, pid: str, data: Dict[str, Any]) -> "PortfolioConfig":
        adv_val = float(data.get("min_adv_20d", data.get("min_adv", 50000.0)))
        sub_strats = data.get("sub_strategies", {})
        exec_constraints = data.get("execution_constraints", {})

        # Compute default slots from sub_strategies if not explicitly present
        if "slots" in data:
            slots_val = int(data["slots"])
        elif sub_strats:
            slots_val = sum(int(s.get("slots", 0)) for s in sub_strats.values())
        else:
            slots_val = 10

        strat_val = data.get("strategy")
        if not strat_val:
            strat_val = "Hybrid Core-Satellite" if sub_strats else "Profile B"

        # Check market_regime_cash_buffer_pct in execution_constraints or top-level
        cash_buf = exec_constraints.get("market_regime_cash_buffer_pct")
        if cash_buf is None:
            cash_buf = float(data.get("market_regime_cash_buffer_pct", 0.40))
        else:
            cash_buf = float(cash_buf)
            if cash_buf > 1.0:
                cash_buf = cash_buf / 100.0

        order_types = exec_constraints.get("allowed_order_types")
        order_type_val = order_types[0] if (order_types and isinstance(order_types, list)) else str(data.get("order_type", "LIMIT"))

        limit_buf = exec_constraints.get("limit_price_buffer_pct")
        if limit_buf is None:
            limit_buf = exec_constraints.get("max_slippage_allowance_pct")
        if limit_buf is not None:
            limit_buf = float(limit_buf)
            if limit_buf > 0.05:
                limit_buf = limit_buf / 100.0
        else:
            limit_buf = float(data.get("limit_buffer_pct", 0.002))

        dd_alert = float(exec_constraints.get("portfolio_max_drawdown_alert_pct", data.get("portfolio_max_drawdown_alert_pct", -15.0)))
        ignore_hodl = bool(data.get("ignore_hodl_positions", False))

        raw_max_cycle = exec_constraints.get("max_new_buys_per_cycle", data.get("max_new_buys_per_cycle"))
        max_new_buys_cycle_val = int(raw_max_cycle) if raw_max_cycle is not None else None

        raw_min_days = exec_constraints.get("min_days_between_buys", data.get("min_days_between_buys"))
        min_days_between_buys_val = int(raw_min_days) if raw_min_days is not None else None

        raw_max_7d = exec_constraints.get("max_new_buys_per_7d", data.get("max_new_buys_per_7d"))
        max_new_buys_7d_val = int(raw_max_7d) if raw_max_7d is not None else None

        has_sub_strat_partial_tp = False
        if isinstance(sub_strats, dict):
            for s_info in sub_strats.values():
                rules = s_info.get("rules", []) if isinstance(s_info, dict) else []
                if any("Partial_TP" in str(r) for r in rules):
                    has_sub_strat_partial_tp = True
                    break

        partial_tp = bool(data.get("partial_take_profit", False)) or has_sub_strat_partial_tp

        return cls(
            portfolio_id=pid,
            strategy=strat_val,
            dead_money_days=int(data.get("dead_money_days", 180)),
            min_adv=adv_val,
            min_adv_20d=adv_val,
            slots=slots_val,
            start_cash=float(data.get("start_cash", 10000.0)),
            regions=data.get("regions", ["FI", "SE", "US"]),
            extra_filter=data.get("extra_filter"),
            slot_size=float(data["slot_size"]) if data.get("slot_size") is not None else None,
            min_conviction_score=int(data["min_conviction_score"]) if data.get("min_conviction_score") is not None else None,
            min_exit_conviction_score=int(data["min_exit_conviction_score"]) if data.get("min_exit_conviction_score") is not None else None,
            required_tags=data.get("required_tags", []),
            volume_surge_multiplier=float(data.get("volume_surge_multiplier", 3.0)),
            min_price_change_pct=float(data.get("min_price_change_pct", 2.0)),
            trailing_stop_pct=float(data.get("trailing_stop_pct", 0.06)),
            max_holding_days=int(data.get("max_holding_days", 21)),
            require_nlp_clean=bool(data.get("require_nlp_clean", True)),
            max_3d_runup_pct=float(data["max_3d_runup_pct"]) if data.get("max_3d_runup_pct") is not None else 0.40,
            max_rsi_14=float(data["max_rsi_14"]) if data.get("max_rsi_14") is not None else 80.0,
            partial_take_profit=partial_tp,
            take_profit_threshold_pct=float(data.get("take_profit_threshold_pct", 0.25)),
            partial_sell_fraction=float(data.get("partial_sell_fraction", 0.50)),
            partial_trailing_stop_pct=float(data.get("partial_trailing_stop_pct", 0.15)),
            stop_loss_pct=float(data["stop_loss_pct"]) if data.get("stop_loss_pct") is not None else None,
            us_stop_loss_pct=float(data.get("us_stop_loss_pct", 0.08)),
            nordic_stop_loss_pct=float(data.get("nordic_stop_loss_pct", 0.12)),
            market_regime_cash_buffer_pct=cash_buf,
            order_type=order_type_val,
            limit_buffer_pct=limit_buf,
            time_in_force=str(data.get("time_in_force", "FOK_15MIN")),
            account_tax_profile=str(data.get("account_tax_profile", "AOT")),
            description=data.get("description"),
            ignore_hodl_positions=ignore_hodl,
            portfolio_max_drawdown_alert_pct=dd_alert,
            reconcile_p13_next_day_fills=bool(data.get("reconcile_p13_next_day_fills", False)),
            max_new_buys_per_cycle=max_new_buys_cycle_val,
            min_days_between_buys=min_days_between_buys_val,
            max_new_buys_per_7d=max_new_buys_7d_val,
            sub_strategies=sub_strats,
            execution_constraints=exec_constraints,
        )




class PortfolioInstance:
    """
    Manages state and trade log for a single portfolio in data/portfolios/.
    State JSON contains cash balance, starting balance, currency, timestamps, and open positions.
    """

    def __init__(self, config: PortfolioConfig, base_dir: Path = BASE_DIR):
        self.config = config
        self.portfolio_dir = base_dir / "data" / "portfolios"
        self.portfolio_dir.mkdir(parents=True, exist_ok=True)

        self.state_file = self.portfolio_dir / f"portfolio_{config.portfolio_id}_state.json"
        self.history_file = self.portfolio_dir / f"portfolio_{config.portfolio_id}_history.csv"
        self.equity_file = self.portfolio_dir / f"portfolio_{config.portfolio_id}_history.json"
        self.shadow_audit_log_file = self.portfolio_dir / "p13_shadow_audit_log.jsonl"
        self.execution_audit_csv_file = self.portfolio_dir / "p13_execution_audit.csv"

        self.cash_balance = float(config.start_cash)
        self.starting_balance = float(config.start_cash)
        self.tax_liability_eur: float = 0.0
        self.net_cash_flows_eur: float = 0.0
        self.peak_equity_eur: Optional[float] = None
        self.risk_off_mode: bool = False
        self.currency = "EUR"
        self.positions: List[Dict[str, Any]] = []
        self.pending_execution_audits: List[Dict[str, Any]] = []
        self.last_candidates_ranking: Dict[str, Any] = {}
        self.last_screening_block_reason: Optional[str] = None
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.updated_at = self.created_at

        self.ensure_history_csv()
        self.load_state()

    def ensure_history_csv(self) -> None:
        """Ensures trade history CSV has standard header."""
        header = [
            "Ticker", "Buy Date", "Sell Date", "Buy Price", "Sell Price",
            "Shares", "Capital Invested", "Gross Sale Value", "Transaction Fee",
            "Net Return", "Net PnL", "Exit Reason"
        ]
        if not self.history_file.exists():
            with open(self.history_file, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(header)

    def load_state(self) -> None:
        """Loads state from JSON or initializes default."""
        if self.state_file.exists():
            last_err = None
            for attempt in range(3):
                try:
                    with open(self.state_file, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        self.cash_balance = float(data.get("cash_balance", self.config.start_cash))
                        self.starting_balance = float(data.get("starting_balance", self.config.start_cash))
                        self.tax_liability_eur = float(data.get("tax_liability_eur", 0.0))
                        self.net_cash_flows_eur = float(data.get("net_cash_flows_eur", 0.0))
                        self.peak_equity_eur = float(data["peak_equity_eur"]) if data.get("peak_equity_eur") is not None else None
                        self.risk_off_mode = bool(data.get("risk_off_mode", False))
                        self.currency = data.get("currency", "EUR")
                        self.positions = [self._normalize_position(p) for p in data.get("positions", [])]
                        self.pending_execution_audits = list(data.get("pending_execution_audits", []))
                        self.created_at = data.get("created_at", self.created_at)
                        self.updated_at = data.get("updated_at", self.updated_at)
                        try:
                            self._loaded_mtime = self.state_file.stat().st_mtime
                        except Exception:
                            self._loaded_mtime = 0.0
                        return
                except Exception as e:
                    last_err = e
                    if attempt < 2:
                        time.sleep(0.1)
            logger.warning(f"[{self.config.portfolio_id}] Could not load {self.state_file.name}: {last_err}. Initializing.")

        self.save_state()

    def reload_if_changed_on_disk(self) -> None:
        """Reloads state from disk if the state file was modified externally (e.g. via CLI --set-holding) since last load/save."""
        if not self.state_file.exists():
            return
        try:
            current_mtime = self.state_file.stat().st_mtime
            last_mtime = getattr(self, "_loaded_mtime", 0.0) or 0.0
            if current_mtime > last_mtime + 1e-6:
                logger.info(f"[{self.config.portfolio_id}] Detected external state update on disk ({self.state_file.name}); reloading before cycle execution.")
                self.load_state()
        except Exception:
            pass

    @staticmethod
    def _normalize_position(pos: Dict[str, Any]) -> Dict[str, Any]:
        """Ensures position dict uses canonical Title Case keys regardless of source format."""
        # Build a lowercase lookup for flexible key matching
        lower = {k.lower().replace(" ", "_").replace("-", "_"): v for k, v in pos.items()}
        def _get(*candidates):
            for c in candidates:
                if c in lower:
                    return lower[c]
            return None

        buy_px = float(_get("buy_price", "buy price") or pos.get("Buy Price", 0.0))
        sh = float(_get("shares") or pos.get("Shares", 0.0))
        cap_inv = float(_get("capital_invested", "capital invested") or pos.get("Capital Invested", 0.0))
        if cap_inv <= 0.0 and buy_px > 0.0 and sh > 0.0:
            cap_inv = round(buy_px * sh, 2)

        normalized = {
            "Ticker":           _get("ticker") or pos.get("Ticker", ""),
            "Buy Date":         _get("buy_date", "buy date") or pos.get("Buy Date", ""),
            "Buy Price":        buy_px,
            "Shares":           sh,
            "Capital Invested": cap_inv,
            "Strategy":         _get("strategy") or pos.get("Strategy", "Profile B"),
            "Currency":         _get("currency") or pos.get("Currency", "EUR"),
        }
        # Preserve any extra keys (highest_price_seen, catastrophic_stop, market, etc.)
        canonical_lower = {"ticker", "buy_date", "buy price", "buy_price", "shares",
                           "capital_invested", "capital invested", "strategy", "currency"}
        for k, v in pos.items():
            k_norm = k.lower().replace(" ", "_")
            if k_norm not in canonical_lower and k not in normalized:
                normalized[k] = v
        return normalized


    def is_hodl_position(self, pos: Dict[str, Any]) -> bool:
        """Returns True if the position is marked as an isolated HODL position."""
        if bool(pos.get("hodl", False)):
            return True
        if self.config.ignore_hodl_positions:
            t_sym = str(pos.get("Ticker") or pos.get("ticker", "")).strip().upper()
            if t_sym in ["FARON.HE", "FARON"] or pos.get("note") == "Lottolappu":
                return True
        return False

    def active_positions(self) -> List[Dict[str, Any]]:
        """Returns non-HODL positions that count toward active strategy trading slots."""
        return [p for p in self.positions if not self.is_hodl_position(p)]

    def set_holding(self, symbol: str, shares: int, buy_price: float, hodl: bool = False) -> Optional[Dict[str, Any]]:
        """Adds, updates, or removes (if shares <= 0) a stock holding in this portfolio and saves state."""
        sym_upper = str(symbol).strip().upper()
        shares_int = int(shares)
        price_f = float(buy_price)
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        if shares_int <= 0:
            self.positions = [
                p for p in self.positions
                if str(p.get("Ticker") or p.get("ticker", "")).strip().upper() != sym_upper
            ]
            self.save_state()
            return None

        curr = get_ticker_currency(sym_upper)
        cap_inv = round(shares_int * price_f, 2)

        updated_pos: Optional[Dict[str, Any]] = None
        for p in self.positions:
            if str(p.get("Ticker") or p.get("ticker", "")).strip().upper() == sym_upper:
                p["Ticker"] = sym_upper
                p["Shares"] = shares_int
                p["Buy Price"] = price_f
                p["Capital Invested"] = cap_inv
                p["Currency"] = p.get("Currency") or curr
                if not p.get("Buy Date"):
                    p["Buy Date"] = today_str
                if hodl:
                    p["hodl"] = True
                    p["Strategy"] = "HODL"
                    p["Sub_Strategy"] = "hodl_isolated"
                updated_pos = p
                break

        if updated_pos is None:
            new_pos: Dict[str, Any] = {
                "Ticker": sym_upper,
                "Buy Date": today_str,
                "Buy Price": price_f,
                "Shares": shares_int,
                "Capital Invested": cap_inv,
                "Strategy": "HODL" if hodl else self.config.strategy,
                "Currency": curr,
                "Peak Price": price_f,
                "highest_close": price_f,
                "Highest Close": price_f,
                "stop_threshold": round(price_f * 0.85, 4),
            }
            if hodl:
                new_pos["hodl"] = True
                new_pos["Sub_Strategy"] = "hodl_isolated"
            self.positions.append(new_pos)
            updated_pos = new_pos

        self.save_state()
        return updated_pos

    def record_capital_flow(self, amount_eur: float) -> None:
        """
        Records a deposit (+amount_eur) or withdrawal (-amount_eur) and adjusts
        peak_equity_eur and starting_balance by the same capital flow so deposits
        do not artificially inflate peak equity and withdrawals do not trigger false
        -15% drawdown brakes.
        """
        flow = float(amount_eur)
        self.cash_balance = max(0.0, self.cash_balance + flow)
        self.net_cash_flows_eur = getattr(self, "net_cash_flows_eur", 0.0) + flow
        self.starting_balance = max(0.0, self.starting_balance + flow)
        if getattr(self, "peak_equity_eur", None) is not None:
            self.peak_equity_eur = max(0.0, float(self.peak_equity_eur) + flow)
        self.save_state()

    def set_cash(self, cash_eur: float) -> None:
        """Sets current cash balance and saves state atomically."""
        self.cash_balance = float(cash_eur)
        self.save_state()
        if self.config.portfolio_id == "P13_Live_Candidate":
            try:
                from core.portfolio import PortfolioManager
                pm = PortfolioManager()
                pm.set_cash_balance(self.cash_balance, sync_p13=False)
            except Exception as e:
                logger.warning(f"Failed to sync cash balance to tiuku_portfolio.json: {e}")

    def save_state(self) -> None:
        """Saves current state to JSON file atomically, backing up rolling state first via StateVault."""
        try:
            from core.portfolio import StateVault
            StateVault().backup_state(self.state_file)
        except Exception as e:
            logger.warning(f"[{self.config.portfolio_id}] StateVault backup notice: {e}")
        self.updated_at = datetime.now(timezone.utc).isoformat()
        payload: Dict[str, Any] = {
            "portfolio_id": self.config.portfolio_id,
            "starting_balance": round(self.starting_balance, 2),
            "cash_balance": round(self.cash_balance, 2),
            "tax_liability_eur": round(getattr(self, "tax_liability_eur", 0.0), 2),
            "net_cash_flows_eur": round(getattr(self, "net_cash_flows_eur", 0.0), 2),
            "peak_equity_eur": round(float(self.peak_equity_eur), 2) if getattr(self, "peak_equity_eur", None) is not None else None,
            "risk_off_mode": bool(getattr(self, "risk_off_mode", False)),
            "currency": self.currency,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "positions": self.positions,
        }
        if self.pending_execution_audits:
            payload["pending_execution_audits"] = self.pending_execution_audits
        try:
            _atomic_write_json(self.state_file, payload, ensure_ascii=False)
            try:
                self._loaded_mtime = self.state_file.stat().st_mtime
            except Exception:
                pass
        except Exception as e:
            logger.error(f"[{self.config.portfolio_id}] Failed to save state to {self.state_file}: {e}")

    def reset(self) -> None:
        """Resets portfolio state to starting cash and empty positions."""
        self.cash_balance = self.config.start_cash
        self.starting_balance = self.config.start_cash
        self.positions = []
        self.pending_execution_audits = []
        self.last_candidates_ranking = {}
        self.last_screening_block_reason = None
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.save_state()
        if self.history_file.exists():
            try:
                self.history_file.unlink()
            except Exception:
                pass
        self.ensure_history_csv()
        if self.equity_file.exists():
            try:
                self.equity_file.unlink()
            except Exception:
                pass
        logger.info(f"🔄 [{self.config.portfolio_id}] Reset state to {self.cash_balance:,.2f} {self.currency}")

    def append_trade(self, trade: Dict[str, Any]) -> None:
        """Appends closed trade to trade history CSV."""
        with open(self.history_file, "a", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                trade["Ticker"],
                trade["Buy Date"],
                trade["Sell Date"],
                f"{trade['Buy Price']:.4f}",
                f"{trade['Sell Price']:.4f}",
                int(trade["Shares"]),
                f"{trade['Capital Invested']:.2f}",
                f"{trade['Gross Sale Value']:.2f}",
                f"{trade['Transaction Fee']:.2f}",
                f"{trade['Net Return']:.2f}",
                f"{trade['Net PnL']:+.2f}",
                trade["Exit Reason"],
            ])

    def load_trade_history(self) -> List[Dict[str, Any]]:
        """Reads closed trade history."""
        if not self.history_file.exists():
            return []
        trades = []
        try:
            with open(self.history_file, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    t = (row.get("Ticker") or row.get("ticker") or "").strip().upper()
                    if t:
                        trades.append(row)
        except Exception as e:
            logger.debug(f"[{self.config.portfolio_id}] Error reading trade history: {e}")
        return trades

    def record_snapshot(self, stock_value_eur: float) -> None:
        """Records an equity snapshot to history JSON for chart visualization."""
        total_equity = self.cash_balance + stock_value_eur
        loaded_history = _safe_load_json_list(self.equity_file)
        if loaded_history is None:
            logger.warning(
                f"[{self.config.portfolio_id}] Skipping snapshot write: could not safely read existing {self.equity_file.name}"
            )
            return
        history = loaded_history

        now_dt = datetime.now(timezone.utc)
        should_append = True
        if history:
            last = history[-1]
            try:
                last_dt = datetime.fromisoformat(str(last.get("timestamp")))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                if abs((now_dt - last_dt).total_seconds()) < 60 and abs(float(last.get("total_equity", 0.0)) - total_equity) < 0.50:
                    should_append = False
            except Exception:
                pass

        # Guard: If portfolio has active (non-HODL) positions but valuation returned 0.0 (API/feed glitch), skip snapshot
        active_pos = self.active_positions()
        if active_pos and stock_value_eur <= 0.0:
            logger.warning(
                f"[{self.config.portfolio_id}] Skipping snapshot: {len(active_pos)} active positions exist but stock_value_eur is 0.0"
            )
            return

        if should_append:
            snapshot = {
                "timestamp": now_dt.isoformat(),
                "total_equity": round(total_equity, 2),
                "cash_balance": round(self.cash_balance, 2),
                "total_stock_value": round(stock_value_eur, 2),
                "total_return": round(total_equity - self.starting_balance, 2),
                "total_return_pct": round(
                    ((total_equity - self.starting_balance) / self.starting_balance) * 100.0, 2
                ) if self.starting_balance > 0 else 0.0,
            }
            history.append(snapshot)
            if len(history) > 10000:
                history = history[-10000:]
            try:
                _atomic_write_json(self.equity_file, history, ensure_ascii=False)
            except Exception as e:
                logger.debug(f"[{self.config.portfolio_id}] Failed to save snapshot: {e}")


class MarketDataEngine:
    """
    Central shared market data cache. Fetches price updates, 20d ADV,
    press releases / news radar, and deterministic financials strictly ONCE per cycle.
    """

    def __init__(self, clean_universe_path: Path = DEFAULT_CLEAN_UNIVERSE_CSV):
        self.clean_universe_path = clean_universe_path
        self.universe_df: pd.DataFrame = pd.DataFrame()
        self.fx_rates: Dict[str, float] = {"EURUSD": 1.08, "EURSEK": 11.30}
        self.prices_cache: Dict[str, float] = {}
        self.bids_cache: Dict[str, float] = {}
        self.hard_facts_cache: Dict[str, Dict[str, Any]] = {}
        self.eval_profiles_cache: Dict[str, Dict[str, Any]] = {}
        self.news_radar_cache: Dict[str, Tuple[str, str]] = {}
        self.momentum_cache: Dict[str, Dict[str, Any]] = {}
        self.universe_metadata: Dict[str, Dict[str, Any]] = {}
        self.market_regime: Dict[str, Any] = {}
        # Operational health tracker (LLM fallback rate, data freshness blocks)
        self.operational_metrics: Dict[str, Any] = load_operational_metrics()
        # Global cache of evaluated news items (ticker, clean_headline) -> (decision, reason)
        self.evaluated_news_cache: Dict[Tuple[str, str], Tuple[str, str]] = {}
        self._load_evaluated_news_cache()

    def _load_evaluated_news_cache(self, archive_path: Path = DEFAULT_NLP_ARCHIVE_CSV, max_age_days: float = 14.0) -> None:
        """Pre-populates the in-memory news evaluation cache from existing archive (filtering out stale >14d REJECTs)."""
        if not archive_path.exists():
            return
        now_utc = datetime.now(timezone.utc)
        try:
            with open(archive_path, "r", encoding="utf-8", errors="ignore") as f:
                reader = csv.reader(f)
                header = next(reader, None)
                for row in reader:
                    if len(row) >= 5:
                        ts_str = row[0].strip()
                        ticker = row[1].strip().upper()
                        headline = " ".join(row[2].split())
                        decision = row[3].strip().upper()
                        reason = row[4].strip()
                        if not (ticker and headline):
                            continue
                        if decision == "REJECT":
                            # Filter out hallucinated "lack of information / missing financial statements in news snippet" or wrong-ticker REJECTs
                            r_low = reason.lower()
                            if any(
                                phrase in r_low
                                for phrase in (
                                    "lack of information",
                                    "without financial statements",
                                    "impossible to assess",
                                    "news headline snippet",
                                    "cryptocurrency token",
                                    "empty shell spac",
                                    "insufficient information",
                                )
                            ):
                                continue
                            if ts_str:
                                try:
                                    clean_ts = ts_str[:-1] + "+00:00" if ts_str.endswith("Z") else ts_str
                                    dt_val = datetime.fromisoformat(clean_ts)
                                    if dt_val.tzinfo is None:
                                        dt_val = dt_val.replace(tzinfo=timezone.utc)
                                    age_days = (now_utc - dt_val).total_seconds() / 86400.0
                                    if age_days > max_age_days:
                                        # Stale historical REJECT (>14d old): do not permanently blacklist ticker
                                        continue
                                except Exception:
                                    pass
                        self.evaluated_news_cache[(ticker, headline)] = (decision, reason)
            if self.evaluated_news_cache:
                logger.info(f"Loaded {len(self.evaluated_news_cache)} active news evaluations into NLP cache.")
        except Exception as e:
            logger.debug(f"Could not pre-load NLP cache: {e}")

    def maybe_update_universe(self, force: bool = False, max_age_days: float = 7.0) -> Tuple[int, List[str]]:
        """
        Triggers periodic dynamic universe update (weekly) to scan Nordnet for new liquid listings.
        If new tickers were added, re-reads universe metadata into memory.
        """
        try:
            from screener.dynamic_universe_updater import scan_and_update_universe
            added_cnt, added_tickers = scan_and_update_universe(
                clean_csv_path=self.clean_universe_path,
                force=force,
                max_age_days=max_age_days,
            )
            return added_cnt, added_tickers
        except Exception as e:
            logger.warning(f"Dynamic universe update encountered an error: {e}")
            return 0, []

    def refresh_data(self, held_tickers: Set[str], force_universe_sync: bool = False) -> None:
        """Fetches live data strictly ONCE for all universe stocks and held tickers."""
        # 0. Check periodic dynamic universe update (weekly scan from Nordnet)
        self.maybe_update_universe(force=force_universe_sync)

        logger.info("📡 [MARKET ENGINE] Refreshing shared market data strictly ONCE for this cycle...")
        self.fx_rates = get_live_fx_rates()
        logger.info(f"📡 [MARKET ENGINE] Live FX Rates: EURUSD={self.fx_rates.get('EURUSD', 1.08):.4f}, EURSEK={self.fx_rates.get('EURSEK', 11.30):.4f}")

        # Compute fresh live institutional market regime on every cycle (falling back to cached file only if offline)
        self.market_regime = {}
        regime_file = BASE_DIR / "data" / "market_regime.json"
        try:
            from quant_analytics import get_market_regime, get_regional_market_regimes
            self.market_regime = get_market_regime(benchmark_ticker="IWC", cache_path=regime_file)
            try:
                reg_map = get_regional_market_regimes()
                if reg_map:
                    self.market_regime["regional_regimes"] = reg_map
                    try:
                        _atomic_write_json(regime_file, self.market_regime, ensure_ascii=False)
                    except Exception:
                        pass
            except Exception as reg_err:
                logger.debug(f"Could not calculate regional market regimes: {reg_err}")
        except Exception as e:
            logger.debug(f"Could not calculate live market regime: {e}")
            if regime_file.exists():
                try:
                    self.market_regime = json.loads(regime_file.read_text(encoding="utf-8"))
                except Exception:
                    pass
        if self.market_regime:
            reg_name = self.market_regime.get("regime", "UNKNOWN")
            sma_50 = self.market_regime.get("sma_50", 0.0)
            last_p = self.market_regime.get("last_price", 0.0)
            rebound_flag = self.market_regime.get("is_early_rebound", False)
            logger.info(
                f"📊 [MARKET ENGINE] Market Regime: {reg_name} (IWC: {last_p:.2f}, SMA50: {sma_50:.2f}, EarlyRebound: {rebound_flag})"
            )

        if self.clean_universe_path.exists():
            try:
                self.universe_df = pd.read_csv(self.clean_universe_path)
            except Exception as e:
                logger.error(f"Failed to read universe file {self.clean_universe_path}: {e}")
                self.universe_df = pd.DataFrame()

        # Build metadata map from universe CSV
        for _, row in self.universe_df.iterrows():
            ticker = str(row["ticker"]).strip().upper()
            self.universe_metadata[ticker] = {
                "market": str(row.get("market", "")).strip().upper(),
                "market_cap_usd": float(row.get("market_cap_usd", 0.0) or 0.0),
                "market_cap_local": float(row.get("market_cap_local", 0.0) or 0.0),
                "currency": str(row.get("currency", "")).strip().upper() or get_ticker_currency(ticker),
                "adv_20d_local": float(row.get("adv_20d_local", 0.0) or 0.0),
                "adv_20d_usd": float(row.get("adv_20d_usd", 0.0) or 0.0),
                "current_price": float(row.get("current_price", 0.0) or 0.0),
            }

        all_tickers = set(self.universe_metadata.keys()).union(held_tickers)
        logger.info(f"📡 [MARKET ENGINE] Initializing data cache for {len(all_tickers)} symbols ({len(held_tickers)} held across portfolios)...")

        for ticker in all_tickers:
            fallback_px = self.universe_metadata.get(ticker, {}).get("current_price", 0.0)
            if fallback_px > 0:
                self.prices_cache[ticker] = fallback_px

        # Refresh live price, financials, and news radar for active held positions
        for ticker in held_tickers:
            px = self._fetch_live_price(ticker)
            if px and px > 0:
                self.prices_cache[ticker] = px
            self.get_ticker_hard_facts(ticker)
            self.news_radar_cache[ticker] = self._evaluate_news_radar(ticker)

        logger.info(f"✅ [MARKET ENGINE] Market data pre-fetch completed. Ready to process portfolios.")

    def get_ticker_hard_facts(self, ticker: str) -> Dict[str, Any]:
        """Returns hard financials from cache, or fetches on-demand."""
        if ticker in self.hard_facts_cache:
            hard_facts = self.hard_facts_cache[ticker]
            if "is_profile_a" not in hard_facts:
                prof_eval = evaluate_profiles(hard_facts)
                hard_facts["is_profile_a"] = prof_eval.get("is_profile_a", False)
                hard_facts["is_profile_b"] = prof_eval.get("is_profile_b", False)
                hard_facts["profile_signal"] = prof_eval.get("signal", "REJECT")
                self.eval_profiles_cache[ticker] = prof_eval
            return hard_facts
        hard_facts = get_hard_financials(ticker)
        prof_eval = evaluate_profiles(hard_facts)
        hard_facts["is_profile_a"] = prof_eval.get("is_profile_a", False)
        hard_facts["is_profile_b"] = prof_eval.get("is_profile_b", False)
        hard_facts["profile_signal"] = prof_eval.get("signal", "REJECT")
        self.hard_facts_cache[ticker] = hard_facts
        self.eval_profiles_cache[ticker] = prof_eval
        return hard_facts

    def _fetch_live_price(self, ticker: str) -> Optional[float]:
        try:
            t = yf.Ticker(ticker)
            cur_price = None
            info = getattr(t, "fast_info", None)
            if info and hasattr(info, "last_price") and info.last_price:
                cur_price = float(info.last_price)
            try:
                t_info = getattr(t, "info", None)
                if isinstance(t_info, dict) and t_info.get("bid"):
                    self.bids_cache[ticker] = float(t_info["bid"])
            except Exception:
                pass
            hist = t.history(period="1mo")
            if not hist.empty:
                valid = hist["Close"].dropna()
                if not valid.empty:
                    if not cur_price:
                        cur_price = float(valid.iloc[-1])
                    day_vol = float(hist["Volume"].iloc[-1]) if "Volume" in hist else 0.0
                    prev = float(valid.iloc[-2]) if len(valid) >= 2 else (float(getattr(info, "previous_close", 0.0) or 0.0) if info else 0.0)

                    # Split sanity check: If overnight ratio > 2.0 or < 0.5, verify if an unadjusted stock split occurred
                    if prev > 0 and (cur_price / prev > 2.0 or cur_price / prev < 0.5):
                        try:
                            sp = t.splits
                            if not sp.empty:
                                last_sp_date = pd.Timestamp(sp.index[-1]).tz_convert(None).floor("D") if getattr(sp.index[-1], "tz", None) else pd.Timestamp(sp.index[-1]).floor("D")
                                today_dt = pd.Timestamp.now().floor("D")
                                if (today_dt - last_sp_date).days <= 7:
                                    factor = float(sp.iloc[-1])
                                    if factor > 0 and factor != 1.0:
                                        prev = prev / factor
                        except Exception:
                            pass

                    chg_pct = round(((cur_price - prev) / prev) * 100.0, 2) if prev > 0 else 0.0

                    # 3-day cumulative runup calculation
                    if len(valid) >= 4:
                        p_3d = float(valid.iloc[-4])
                        runup_3d_pct = round(((cur_price - p_3d) / p_3d) * 100.0, 2) if p_3d > 0 else 0.0
                    elif len(valid) >= 2:
                        p_old = float(valid.iloc[0])
                        runup_3d_pct = round(((cur_price - p_old) / p_old) * 100.0, 2) if p_old > 0 else 0.0
                    else:
                        runup_3d_pct = chg_pct

                    # 14-period technical RSI calculation
                    rsi_14 = round(calculate_rsi(valid, period=14), 2)

                    # TASK-07: Typical VWAP and Day OHLC approximation for Smart Limit and Intraday Low Stops
                    h_val = float(hist["High"].iloc[-1]) if "High" in hist and not hist["High"].isna().iloc[-1] else cur_price
                    l_val = float(hist["Low"].iloc[-1]) if "Low" in hist and not hist["Low"].isna().iloc[-1] else cur_price
                    o_val = float(hist["Open"].iloc[-1]) if "Open" in hist and not hist["Open"].isna().iloc[-1] else cur_price
                    vwap_val = round((h_val + l_val + cur_price) / 3.0, 4)
                    last_c_close = prev if prev > 0 else cur_price

                    self.momentum_cache[ticker] = {
                        "price": cur_price,
                        "day_volume": day_vol,
                        "day_change_pct": chg_pct,
                        "runup_3d_pct": runup_3d_pct,
                        "rsi_14": rsi_14,
                        "typical_price": vwap_val,
                        "vwap": vwap_val,  # DEPRECATED: alias for typical_price ((H+L+C)/3), scheduled for removal
                        "last_candle_close": last_c_close,
                        "day_high": h_val,
                        "day_low": l_val,
                        "day_open": o_val,
                    }
                    return cur_price
            if cur_price:
                # History was empty or missing valid closes.
                # Invalidate stale momentum cache so stale price and signals won't be used!
                self.momentum_cache.pop(ticker, None)
                return cur_price
        except Exception as e:
            logger.debug(f"Could not fetch price for {ticker}: {e}")
            self.momentum_cache.pop(ticker, None)
        return None

    def _evaluate_news_radar(self, ticker: str) -> Tuple[str, str]:
        """
        Evaluates news items for a ticker using rule-based/LLM radar.
        Workflow:
          1. Extract valid news items with non-empty headlines (supports both yfinance formats).
          2. Skip empty headlines completely.
          3. Check global cache:
             - If (ticker, headline) in self.evaluated_news_cache:
                 use cached decision and reasoning without re-running NLP and without re-appending to CSV.
             - If new:
                 run NLP checks, call append_nlp_decision() EXACTLY ONCE, and store in self.evaluated_news_cache.
          4. Aggregate decisions: FATAL REJECT overrides WARN overrides HOLD.
        """
        try:
            raw_news = []
            try:
                t = yf.Ticker(ticker)
                raw_news = getattr(t, "news", []) or []
            except Exception as yf_news_err:
                logger.debug(f"yfinance news endpoint unavailable for {ticker} ({yf_news_err}); falling back to WebSearchVerifier.")
                raw_news = []

            if not raw_news:
                # Yahoo Finance does not index Nordic micro/midcap news (or endpoint is down).
                # Fall back to localized Google News RSS & regulatory PR channels (Cision, MFN, Kauppalehti).
                if not hasattr(self, "_web_verifier") or self._web_verifier is None:
                    from screener.web_verifier import WebSearchVerifier
                    self._web_verifier = WebSearchVerifier()
                try:
                    from utils.company_names import get_company_name
                    comp_name = get_company_name(ticker, default="")
                    if comp_name.strip().upper() == ticker.strip().upper():
                        comp_name = ""
                    snippets = self._web_verifier.fetch_snippets(ticker, company_name=comp_name)
                    raw_news = [{"title": s, "summary": ""} for s in snippets]
                except Exception as snip_err:
                    logger.debug(f"WebSearchVerifier fetch failed for {ticker}: {snip_err}")
                    raw_news = []

            if not raw_news:
                return "HOLD", "No new press releases"

            warning_found = False
            warning_reason = ""
            strong_buy_found = False
            strong_buy_reason = ""
            turnaround_found = False
            turnaround_reason = ""
            valid_headline_count = 0

            for item in raw_news[:10]:
                if not isinstance(item, dict):
                    continue

                # Support both yfinance formats: item["content"]["title"] or item["title"]
                content = item.get("content", item) if isinstance(item.get("content"), dict) else item
                title = str(content.get("title", "") or "").strip()
                summary = str(content.get("summary", "") or "").strip()

                # Requirement 1: Skip Empty News strictly
                clean_headline = " ".join((title or summary).split())
                if not clean_headline:
                    continue

                valid_headline_count += 1
                full_text = f"{title} {summary}".strip()
                cache_key = (ticker, clean_headline)

                # Requirement 2: Check global cache -> if new, call LLM -> log ONCE -> store in cache
                if cache_key in self.evaluated_news_cache:
                    item_decision, item_reason = self.evaluated_news_cache[cache_key]
                    if "API_DOWN" in str(item_reason):
                        hf_entry = self.hard_facts_cache.setdefault(ticker, {})
                        hf_entry["catalyst_source"] = "API_DOWN"
                        hf_entry["manual_review_required"] = True
                        hf_entry["requires_manual_review"] = True
                        if "audit_flags" not in hf_entry or not isinstance(hf_entry["audit_flags"], list):
                            hf_entry["audit_flags"] = []
                        if "MANUAL_REVIEW_API_DOWN" not in hf_entry["audit_flags"]:
                            hf_entry["audit_flags"].append("MANUAL_REVIEW_API_DOWN")
                        hf_entry["audit_warning"] = "⚠️ HUOM: LLM API alhaalla - Vaatii manuaalisen tarkistuksen"
                        if hasattr(self, "universe_metadata") and ticker in self.universe_metadata:
                            self.universe_metadata[ticker]["catalyst_source"] = "API_DOWN"
                            self.universe_metadata[ticker]["manual_review_required"] = True
                            self.universe_metadata[ticker]["requires_manual_review"] = True
                else:
                    item_decision = "HOLD"
                    item_reason = "No fatal red flags detected"
                    fatal_detected = False

                    # Check fatal patterns
                    for pattern in FATAL_RED_FLAG_PATTERNS:
                        if pattern.lower() in full_text.lower():
                            item_decision = "REJECT"
                            item_reason = f"Fatal red flag '{pattern}' detected in headline: {title or clean_headline}"
                            fatal_detected = True
                            break

                    if not fatal_detected:
                        # Check warning patterns
                        for pattern in WARN_PATTERNS:
                            if pattern.lower() in full_text.lower():
                                item_decision = "WARN"
                                item_reason = f"Warning '{pattern}' detected in headline: {title or clean_headline}"
                                break

                        # Core NLP analysis with operational health tracking
                        self.operational_metrics["nlp_evaluations_total"] = self.operational_metrics.get("nlp_evaluations_total", 0) + 1
                        self.operational_metrics["llm_calls_attempted"] = self.operational_metrics.get("llm_calls_attempted", 0) + 1
                        nlp_res = None
                        llm_api_failed = False

                        # Check if LLM API is configured and attempt LLM evaluation
                        if os.getenv("OPENROUTER_API_KEY"):
                            try:
                                from screener.nlp_analyzer import analyze_core_fundamentals
                                hf_context = self.hard_facts_cache.get(ticker)
                                nlp_res = analyze_core_fundamentals(
                                    full_text,
                                    ticker=ticker,
                                    hard_financials=hf_context,
                                )
                                if not nlp_res or not isinstance(nlp_res, dict) or "financial_safety" not in nlp_res:
                                    llm_api_failed = True
                            except Exception as e:
                                logger.warning(f"⚠️ [OPERATIONAL HEALTH] LLM API call error for {ticker}: {e}")
                                nlp_res = None
                                llm_api_failed = True

                        if llm_api_failed:
                            self.operational_metrics["llm_fallbacks"] = self.operational_metrics.get("llm_fallbacks", 0) + 1
                            logger.info(f"⚡ [OPERATIONAL HEALTH] LLM check failed/timeout for {ticker}. Seamlessly fallen back to rule-based engine.")
                            # Graceful Degradation: Set catalyst_source = 'API_DOWN_MANUAL_CHECK' & manual_review = True
                            fallback_reason = "Gemini API kaatui tai ei vastannut. Tarkista katalyytti käsin."
                            hf_entry = self.hard_facts_cache.setdefault(ticker, {})
                            hf_entry["catalyst_source"] = "API_DOWN_MANUAL_CHECK"
                            hf_entry["score_impact"] = 0.0
                            hf_entry["reject"] = False
                            hf_entry["manual_review"] = True
                            hf_entry["manual_review_required"] = True
                            hf_entry["requires_manual_review"] = True
                            hf_entry["reason"] = fallback_reason
                            if "audit_flags" not in hf_entry or not isinstance(hf_entry["audit_flags"], list):
                                hf_entry["audit_flags"] = []
                            if "MANUAL_REVIEW_API_DOWN" not in hf_entry["audit_flags"]:
                                hf_entry["audit_flags"].append("MANUAL_REVIEW_API_DOWN")
                            hf_entry["audit_warning"] = f"⚠️ HUOM: {fallback_reason}"

                            if hasattr(self, "universe_metadata") and ticker in self.universe_metadata:
                                self.universe_metadata[ticker]["catalyst_source"] = "API_DOWN_MANUAL_CHECK"
                                self.universe_metadata[ticker]["score_impact"] = 0.0
                                self.universe_metadata[ticker]["reject"] = False
                                self.universe_metadata[ticker]["manual_review"] = True
                                self.universe_metadata[ticker]["manual_review_required"] = True
                                self.universe_metadata[ticker]["requires_manual_review"] = True
                                self.universe_metadata[ticker]["reason"] = fallback_reason

                        # If LLM failed, timed out, or unconfigured, execute rule-based fallback
                        if not nlp_res or not isinstance(nlp_res, dict) or "financial_safety" not in nlp_res:
                            if os.getenv("OPENROUTER_API_KEY") and not llm_api_failed:
                                self.operational_metrics["llm_fallbacks"] = self.operational_metrics.get("llm_fallbacks", 0) + 1
                                logger.info(f"⚡ [OPERATIONAL HEALTH] LLM check failed/timeout for {ticker}. Seamlessly fallen back to rule-based engine.")
                            nlp_res = rule_based_analyze_core_fundamentals(full_text)

                        safety = nlp_res.get("financial_safety", {})
                        v_reason_raw = str(nlp_res.get("verdict_details", {}).get("reasoning", "") or "")
                        v_reason_low = v_reason_raw.lower()
                        ticker_root = str(ticker).split(".")[0].split("-")[0].lower()
                        is_mismatched_ticker_reject = (
                            bool(ticker_root)
                            and ticker_root not in v_reason_low
                            and any(p in v_reason_low for p in ("is rejected", "empty shell", "going concern"))
                            and not any(p in full_text.lower() for p in ("bankruptcy", "insolvency", "chapter 11", "going concern"))
                        )
                        is_false_snippet_reject = is_mismatched_ticker_reject or any(
                            phrase in v_reason_low
                            for phrase in (
                                "lack of information",
                                "without financial statements",
                                "impossible to assess",
                                "news headline snippet",
                                "cryptocurrency token",
                                "empty shell spac",
                                "insufficient information",
                            )
                        )
                        if (safety.get("going_concern_risk") or safety.get("erratic_pivots_detected")) and not is_false_snippet_reject:
                            item_decision = "REJECT"
                            item_reason = f"Fatal NLP Risk triggered: {v_reason_raw}"
                        elif nlp_res.get("verdict_details", {}).get("verdict") == "WARN" or safety.get("warning_detected"):
                            if item_decision != "REJECT":
                                item_decision = "WARN"
                                item_reason = f"NLP Warning: {nlp_res.get('verdict_details', {}).get('reasoning')}"
                        elif item_decision not in ("REJECT", "WARN"):
                            if llm_api_failed:
                                item_decision = "HOLD"
                                item_reason = "Gemini API kaatui tai ei vastannut. Tarkista katalyytti käsin."
                            else:
                                # Check positive catalysts (STRONG BUY / WATCH_TURNAROUND)
                                v_details = nlp_res.get("verdict_details", {}) if isinstance(nlp_res, dict) else {}
                                verdict = (
                                    (nlp_res.get("verdict") if isinstance(nlp_res, dict) else None)
                                    or v_details.get("verdict")
                                )
                                v_reason = v_details.get("reasoning", "")
                                if verdict in ("STRONG BUY", "BUY_PROFILE_A"):
                                    item_decision = "STRONG BUY"
                                    item_reason = f"Strong NLP Catalyst: {v_reason or title or clean_headline}"
                                elif verdict == "WATCH_TURNAROUND":
                                    item_decision = "WATCH_TURNAROUND"
                                    item_reason = f"Turnaround Catalyst: {v_reason or title or clean_headline}"
                                else:
                                    for pat in TURNAROUND_CATALYST_PATTERNS:
                                        if pat.lower() in full_text.lower():
                                            item_decision = "WATCH_TURNAROUND"
                                            item_reason = f"Turnaround catalyst '{pat}' detected in headline: {title or clean_headline}"
                                            break

                    # Log ONCE to CSV
                    append_nlp_decision(ticker, clean_headline, item_decision, item_reason)

                    # Store in global cache
                    self.evaluated_news_cache[cache_key] = (item_decision, item_reason)

                # Aggregate ticker status: REJECT > WARN > STRONG BUY > WATCH_TURNAROUND > HOLD
                if item_decision == "REJECT":
                    return "REJECT", item_reason
                elif item_decision == "WARN":
                    warning_found = True
                    warning_reason = item_reason
                elif item_decision == "STRONG BUY":
                    if not strong_buy_found:
                        strong_buy_found = True
                        strong_buy_reason = item_reason
                elif item_decision == "WATCH_TURNAROUND":
                    if not turnaround_found:
                        turnaround_found = True
                        turnaround_reason = item_reason

            if warning_found:
                return "WARN", warning_reason
            if strong_buy_found:
                return "STRONG BUY", strong_buy_reason
            if turnaround_found:
                return "WATCH_TURNAROUND", turnaround_reason

            if valid_headline_count == 0:
                return "HOLD", "No new press releases"

            return "HOLD", f"Scanned {valid_headline_count} recent news items with no fatal red flags"

        except Exception as e:
            logger.warning(f"⚠️ [OPERATIONAL HEALTH] News evaluation exception for {ticker}: {e}")
            fallback_reason = "Gemini API kaatui tai ei vastannut. Tarkista katalyytti käsin."
            hf_entry = getattr(self, "hard_facts_cache", {}).setdefault(ticker, {})
            hf_entry["catalyst_source"] = "API_DOWN_MANUAL_CHECK"
            hf_entry["score_impact"] = 0.0
            hf_entry["reject"] = False
            hf_entry["manual_review"] = True
            hf_entry["manual_review_required"] = True
            hf_entry["requires_manual_review"] = True
            hf_entry["reason"] = fallback_reason
            if "audit_flags" not in hf_entry or not isinstance(hf_entry["audit_flags"], list):
                hf_entry["audit_flags"] = []
            if "MANUAL_REVIEW_API_DOWN" not in hf_entry["audit_flags"]:
                hf_entry["audit_flags"].append("MANUAL_REVIEW_API_DOWN")
            hf_entry["audit_warning"] = f"⚠️ HUOM: {fallback_reason}"
            if hasattr(self, "universe_metadata") and ticker in self.universe_metadata:
                self.universe_metadata[ticker]["catalyst_source"] = "API_DOWN_MANUAL_CHECK"
                self.universe_metadata[ticker]["score_impact"] = 0.0
                self.universe_metadata[ticker]["reject"] = False
                self.universe_metadata[ticker]["manual_review"] = True
                self.universe_metadata[ticker]["manual_review_required"] = True
                self.universe_metadata[ticker]["requires_manual_review"] = True
                self.universe_metadata[ticker]["reason"] = fallback_reason
            return "HOLD", fallback_reason

    def get_ticker_nlp_status(self, ticker: str) -> Tuple[str, str]:
        """
        Determines the active global NLP status for a ticker.
        Checks:
          1. Any REJECT in evaluated_news_cache (populated from nlp_decisions_archive.csv & runtime)
          2. Cached result in news_radar_cache
          3. Direct archive CSV scan fallback
          4. On-demand evaluation via _evaluate_news_radar(ticker)
        Returns (decision, reason), e.g. ("REJECT", "Fatal red flag...") or ("HOLD", "...").
        """
        ticker_clean = ticker.strip().upper()

        # 1. Any historical or cached REJECT in evaluated_news_cache overrides everything
        for (t, _), (dec, rsn) in self.evaluated_news_cache.items():
            if t == ticker_clean and dec == "REJECT":
                return "REJECT", rsn

        # 2. Check pre-fetched news radar cache
        if ticker_clean in self.news_radar_cache:
            v, r = self.news_radar_cache[ticker_clean]
            if v == "REJECT":
                return v, r

        # 3. Direct archive scan fallback (only recent <= 14d REJECTs)
        archive_file = self.clean_universe_path.parent / "nlp_decisions_archive.csv"
        if archive_file.exists():
            now_utc = datetime.now(timezone.utc)
            try:
                with open(archive_file, "r", encoding="utf-8", errors="ignore") as f:
                    reader = csv.reader(f)
                    next(reader, None)
                    for row in reader:
                        if len(row) >= 5 and row[1].strip().upper() == ticker_clean and row[3].strip().upper() == "REJECT":
                            ts_str = row[0].strip()
                            if ts_str:
                                try:
                                    clean_ts = ts_str[:-1] + "+00:00" if ts_str.endswith("Z") else ts_str
                                    dt_val = datetime.fromisoformat(clean_ts)
                                    if dt_val.tzinfo is None:
                                        dt_val = dt_val.replace(tzinfo=timezone.utc)
                                    if (now_utc - dt_val).total_seconds() / 86400.0 > 14.0:
                                        continue
                                except Exception:
                                    pass
                            return "REJECT", row[4].strip()
            except Exception:
                pass

        if ticker_clean in self.news_radar_cache:
            return self.news_radar_cache[ticker_clean]

        # 4. On-demand evaluation if never checked
        verdict, reason = self._evaluate_news_radar(ticker_clean)
        self.news_radar_cache[ticker_clean] = (verdict, reason)
        return verdict, reason



class MasterLiveTradingDaemon:
    """
    Master Live Trading Daemon.
    Orchestrates the 10 parallel portfolios defined in portfolios_config.yaml.
    """

    def __init__(self, config_yaml_path: Path = DEFAULT_PORTFOLIOS_YAML, tax_profile: Optional[str] = None):
        self.config_yaml_path = config_yaml_path
        self.tax_profile = tax_profile
        self.portfolios: List[PortfolioInstance] = []
        self.market_engine = MarketDataEngine()
        self.load_configurations(tax_profile_override=tax_profile)

    def load_configurations(self, tax_profile_override: Optional[str] = None) -> None:
        """Loads portfolios from YAML and applies tax efficiency & smart routing policies."""
        if not self.config_yaml_path.exists():
            raise FileNotFoundError(f"Config file not found: {self.config_yaml_path}")

        with open(self.config_yaml_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

        tax_profile = (tax_profile_override or str(data.get("account_tax_profile", "AOT"))).upper()
        order_routing = data.get("order_routing", {})
        limit_buffer = float(order_routing.get("limit_buffer_pct", 0.002))
        tif = str(order_routing.get("time_in_force", "FOK_15MIN"))

        portfolios_dict = data.get("portfolios", {})
        self.portfolios = []
        for pid, pdata in portfolios_dict.items():
            pdata_copy = dict(pdata)
            pdata_copy.setdefault("account_tax_profile", tax_profile)
            pdata_copy.setdefault("limit_buffer_pct", limit_buffer)
            pdata_copy.setdefault("time_in_force", tif)

            cfg = PortfolioConfig.from_dict(pid, pdata_copy)

            # Tax Drag Optimization & Capital Allocation
            if tax_profile == "AOT":
                # On personal AOT account: suppress P12 allocation to minimize tax churn
                if pid == "P12_Momentum_Breakout":
                    cfg.start_cash = round(cfg.start_cash * 0.50, 2)
                    cfg.slot_size = round(cfg.start_cash / cfg.slots, 2) if cfg.slots > 0 else 1000.0
                    cfg.min_adv = max(cfg.min_adv, 500000.0)
                    cfg.min_adv_20d = max(cfg.min_adv_20d or 0.0, 500000.0)
                elif pid in ["P5_Nordic_Only", "P9_High_Conviction", "P10_Micro_Sniper", "P11_Meta_Consensus"]:
                    # Reallocate capital into multi-week/month holding portfolios proportionally
                    cfg.start_cash = round(cfg.start_cash * 1.125, 2)
                    if cfg.slot_size:
                        cfg.slot_size = round(cfg.start_cash / cfg.slots, 2)
            else:
                # OY / corporate account: full 10,000 € compounding
                if pid == "P12_Momentum_Breakout":
                    cfg.min_adv = max(cfg.min_adv, 500000.0)
                    cfg.min_adv_20d = max(cfg.min_adv_20d or 0.0, 500000.0)

            self.portfolios.append(PortfolioInstance(cfg))

        logger.info(f"Loaded {len(self.portfolios)} portfolio configurations from {self.config_yaml_path.name}")
        if tax_profile == "AOT":
            logger.info(
                f"🏛️ [TAX OPTIMIZATION: AOT ACTIVE] High-turnover P12 capital reduced to 5,000 € (slot 1,000 €) "
                f"to minimize capital gains tax drag. Long-holding portfolios P5/P9/P10/P11 boosted to 11,250 €."
            )
        elif tax_profile == "OST":
            logger.info(
                f"🏛️ [TAX PROFILE: OST ACTIVE] Finnish Equity Savings Account mode active (0% capital gains tax within envelope). "
                f"0.50% FX conversion cost on US stocks, no dividend-paying US stocks permitted."
            )
        else:
            logger.info(
                f"🏢 [TAX OPTIMIZATION: OY ACTIVE] Full compounding mode active. All portfolios operate at 10,000 € capital."
            )

        # Task 3 Architectural Note (P1_Base, P2_Fast_Cycle, P3_Diamond_Hands):
        # Empirical overlap tests confirmed that P1, P2, and P3 currently have 100% portfolio overlap.
        # However, they intentionally require no parameter changes: their strategic divergence is handled
        # by existing temporal exit rules (dead_money_days: 90d for P2 vs 180d for P1 vs 365d for P3)
        # which have simply not triggered yet due to the short walk-forward history.


    def _ensure_sub_strategy_tags(self, portfolio: PortfolioInstance) -> Dict[str, List[Dict[str, Any]]]:
        """
        Ensures every active (non-HODL) position in a composite portfolio has its `Sub_Strategy` tag
        inferred and persisted in `pos["Sub_Strategy"]` and `state.json`.
        Returns the mapping `positions_by_sub`.
        """
        cfg = portfolio.config
        if not cfg.sub_strategies:
            return {}

        positions_by_sub: Dict[str, List[Dict[str, Any]]] = {k: [] for k in cfg.sub_strategies.keys()}
        dirty = False

        for pos in portfolio.positions:
            if portfolio.is_hodl_position(pos):
                continue
            s_name = pos.get("Sub_Strategy") or pos.get("sub_strategy")
            if s_name and s_name in positions_by_sub:
                if pos.get("Sub_Strategy") != s_name:
                    pos["Sub_Strategy"] = s_name
                    dirty = True
                positions_by_sub[s_name].append(pos)
            else:
                # Infer for legacy or untagged positions (e.g. opened before Sub_Strategy tagging)
                t_sym = str(pos.get("Ticker") or pos.get("ticker", "")).strip().upper()
                is_us = ("." not in t_sym)
                assigned = False
                for k, sc in cfg.sub_strategies.items():
                    u_filt = str(sc.get("universe_filter", ""))
                    if is_us and "US" in u_filt:
                        pos["Sub_Strategy"] = k
                        positions_by_sub[k].append(pos)
                        dirty = True
                        assigned = True
                        break
                    elif not is_us and "Nordic" in u_filt:
                        if "MidCap" in u_filt and len(positions_by_sub[k]) < int(sc.get("slots", 3)):
                            pos["Sub_Strategy"] = k
                            positions_by_sub[k].append(pos)
                            dirty = True
                            assigned = True
                            break
                        elif "MicroCap" in u_filt:
                            pos["Sub_Strategy"] = k
                            positions_by_sub[k].append(pos)
                            dirty = True
                            assigned = True
                            break
                if not assigned and positions_by_sub:
                    first_k = next(iter(cfg.sub_strategies.keys()))
                    pos["Sub_Strategy"] = first_k
                    positions_by_sub[first_k].append(pos)
                    dirty = True

        if dirty:
            portfolio.save_state()

        return positions_by_sub

    def execute_phase1_exits(self, portfolio: PortfolioInstance, run_trades: Optional[List[Dict[str, Any]]] = None) -> int:
        """
        Phase 1: Portfolio Management (Tri-Layer Exit & Dead Money Timer).
        Returns count of closed positions.
        """
        closed_count = 0
        retained_positions: List[Dict[str, Any]] = []
        today = datetime.now(timezone.utc).date()

        if portfolio.config.sub_strategies:
            self._ensure_sub_strategy_tags(portfolio)

        # Check if portfolio uses consensus conviction exits
        conviction_map: Dict[str, int] = {}
        if portfolio.config.strategy == "Meta_Consensus" or portfolio.config.min_exit_conviction_score is not None:
            try:
                df_conv = calculate_top_picks_conviction(portfolio.portfolio_dir)
                if not df_conv.empty and "Ticker" in df_conv.columns and "Conviction Score (0-14)" in df_conv.columns:
                    conviction_map = dict(zip(df_conv["Ticker"].str.upper(), df_conv["Conviction Score (0-14)"]))
            except Exception as e:
                logger.debug(f"Failed to calculate conviction map for {portfolio.config.portfolio_id} exits: {e}")

        for pos in portfolio.positions:
            ticker = pos.get("Ticker") or pos.get("ticker")
            buy_price = float(pos.get("Buy Price") or pos.get("buy_price", 0.0))
            shares = int(float(pos.get("Shares") or pos.get("shares", 0)))
            capital_invested = float(pos.get("Capital Invested") or pos.get("capital_invested", shares * buy_price))
            buy_date = pos.get("Buy Date") or pos.get("buy_date")
            ticker_curr = pos.get("Currency") or pos.get("currency") or get_ticker_currency(ticker)
            fx_to_acc = get_fx_to_account(ticker_curr, portfolio.currency, self.market_engine.fx_rates)
            fx_acc_to_local = 1.0 / fx_to_acc if fx_to_acc > 0 else 1.0

            # --- HODL Protection (Task 3: Never touch holdings where hodl=True) ---
            is_hodl = bool(pos.get("hodl", False))
            if not is_hodl and portfolio.config.ignore_hodl_positions:
                if str(ticker).upper() in ["FARON.HE", "FARON"] or pos.get("note") == "Lottolappu":
                    is_hodl = True
            if is_hodl:
                logger.info(f"[{portfolio.config.portfolio_id}] 🔒 HODL position {ticker} protected. Retaining.")
                retained_positions.append(pos)
                continue

            current_price = self.market_engine.prices_cache.get(ticker)
            if not current_price or current_price <= 0:
                logger.warning(f"[{portfolio.config.portfolio_id}] ⚠️ {ticker}: Price unavailable. Retaining.")
                retained_positions.append(pos)
                continue

            # Trailing EOD Peak tracking (Closing price only, no intraday spikes)
            highest_close = float(
                pos.get("highest_close")
                or pos.get("Highest Close")
                or pos.get("Peak Price")
                or pos.get("peak_price")
                or pos.get("highest_price_seen")
                or buy_price
            )
            if current_price > highest_close:
                highest_close = current_price
            pos["highest_close"] = round(highest_close, 4)
            pos["Highest Close"] = round(highest_close, 4)
            pos["Peak Price"] = round(highest_close, 4)
            if "peak_price" in pos:
                pos["peak_price"] = round(highest_close, 4)
            if "highest_price_seen" in pos:
                pos["highest_price_seen"] = round(highest_close, 4)
            cur_peak = highest_close

            # TASK-09: Dynamic 2.5x ATR Stop-Loss with -20.0% hard ceiling (defaults to -15.0% when ATR is not provided)
            mom_info = getattr(self.market_engine, "momentum_cache", {}).get(ticker, {}) if hasattr(self.market_engine, "momentum_cache") else {}
            hf_cached = getattr(self.market_engine, "hard_facts_cache", {}).get(ticker, {}) if hasattr(self.market_engine, "hard_facts_cache") else {}
            atr_pct_raw = (
                pos.get("atr_pct")
                or (hf_cached.get("atr_pct") if isinstance(hf_cached, dict) else None)
                or (mom_info.get("atr_pct") if isinstance(mom_info, dict) else None)
            )
            if atr_pct_raw is not None and float(atr_pct_raw) > 0:
                atr_f = float(atr_pct_raw)
                atr_frac = atr_f / 100.0 if atr_f > 1.0 else atr_f
                dynamic_stop_pct = min(0.20, max(0.12, 2.5 * atr_frac))
            else:
                dynamic_stop_pct = 0.15
            stop_threshold = round(highest_close * (1.0 - dynamic_stop_pct), 4)
            pos["stop_threshold"] = stop_threshold
            pos["eod_stop_threshold"] = stop_threshold
            pos["dynamic_stop_pct"] = round(dynamic_stop_pct * 100.0, 2)

            # --- Task 2: Partial Take-Profit (+25% gain triggers 50% partial sale into cash) ---
            if portfolio.config.partial_take_profit:
                has_taken_partial = bool(pos.get("partial_profit_taken", False))
                gain_from_buy = (current_price - buy_price) / buy_price if buy_price > 0 else 0.0

                if not has_taken_partial and gain_from_buy >= portfolio.config.take_profit_threshold_pct:
                    shares_to_sell = math.floor(shares * portfolio.config.partial_sell_fraction)
                    if shares_to_sell >= 1 and (shares - shares_to_sell) >= 1:
                        gross_sale_value = shares_to_sell * current_price
                        min_fee_acc = get_broker_min_fee_acc(ticker)
                        min_fee_local = min_fee_acc * fx_acc_to_local
                        transaction_fee = calculate_transaction_fee(gross_sale_value, min_fee=min_fee_local)

                        # TASK-03: Partial Take-Profit cost-efficiency check (skip if fee > 2.5% of sale or remaining < 400 EUR)
                        remaining_gross_acc = ((shares - shares_to_sell) * current_price) * fx_to_acc
                        sale_gross_acc = gross_sale_value * fx_to_acc
                        fee_acc = transaction_fee * fx_to_acc
                        if (fee_acc / max(sale_gross_acc, 1e-9) > 0.025) or (remaining_gross_acc < 400.0):
                            logger.info(
                                f"[{portfolio.config.portfolio_id}] ⏭️ SKIPPED Partial TP for {ticker}: Position too small for cost-efficient split "
                                f"(Sale {sale_gross_acc:.0f} EUR, Fee {fee_acc:.2f} EUR, Remaining {remaining_gross_acc:.0f} EUR)."
                            )
                        else:
                            # TASK-01: Deduct 0.25% FX fee from cash and net return
                            fx_fee_acc = calculate_fx_fee(sale_gross_acc, ticker_curr, portfolio.currency)
                            fx_fee_local = fx_fee_acc * fx_acc_to_local
                            net_return = gross_sale_value - transaction_fee - fx_fee_local
                            cap_sold = capital_invested * (shares_to_sell / shares)
                            net_pnl = net_return - cap_sold
                            net_return_acc = net_return * fx_to_acc

                            portfolio.cash_balance += net_return_acc

                            tp_reason = (
                                f"PARTIAL_TAKE_PROFIT (+{gain_from_buy*100:.1f}% >= +{portfolio.config.take_profit_threshold_pct*100:.0f}%, "
                                f"sold {shares_to_sell}/{shares} shares)"
                            )
                            trade_record = {
                                "Ticker": ticker,
                                "Buy Date": buy_date,
                                "Sell Date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                                "Buy Price": buy_price,
                                "Sell Price": current_price,
                                "Shares": shares_to_sell,
                                "Capital Invested": round(cap_sold, 2),
                                "Gross Sale Value": round(gross_sale_value, 2),
                                "Transaction Fee": round(transaction_fee, 2),
                                "Net Return": round(net_return, 2),
                                "Net PnL": round(net_pnl, 2),
                                "Exit Reason": tp_reason,
                            }
                            portfolio.append_trade(trade_record)

                            if portfolio.config.sub_strategies or portfolio.config.portfolio_id == "P13_Live_Candidate":
                                limit_buf = getattr(portfolio.config, "limit_buffer_pct", 0.002) or 0.002
                                sell_limit_px = round(current_price * (1.0 - limit_buf), 4)
                                est_fx_fee_eur = round(gross_sale_value * fx_to_acc * 0.0025, 2) if str(ticker_curr).upper() != "EUR" else 0.0
                                broker_fee_eur = round(transaction_fee * fx_to_acc, 2)
                                portfolio.pending_execution_audits.append({
                                    "Date": today.strftime("%Y-%m-%d"),
                                    "Ticker": ticker,
                                    "Sub_Strategy": pos.get("Sub_Strategy") or pos.get("sub_strategy") or "HODL",
                                    "Action": "PARTIAL_TP",
                                    "Paper_Price": round(current_price, 4),
                                    "Limit_Price": sell_limit_px,
                                    "FX_Fee_EUR": est_fx_fee_eur,
                                    "Broker_Fee_EUR": broker_fee_eur,
                                    "Execution_Verified": False,
                                })

                            logger.info(
                                f"💰 [{portfolio.config.portfolio_id} PARTIAL TP] {ticker} | "
                                f"Sold {shares_to_sell}/{shares} shares @ {current_price:.2f} {ticker_curr} (+{gain_from_buy*100:.1f}%) | "
                                f"Locked profit: {net_pnl:+.2f} {ticker_curr} ({net_return_acc:,.2f} {portfolio.currency} to cash) | "
                                f"Remaining: {shares - shares_to_sell} shares"
                            )

                            if run_trades is not None:
                                run_trades.append({
                                    "portfolio_id": portfolio.config.portfolio_id,
                                    "action": "PARTIAL_TP",
                                    "ticker": ticker,
                                    "details": {
                                        "exit_reason": tp_reason,
                                        "sold_shares": shares_to_sell,
                                        "remaining_shares": shares - shares_to_sell,
                                        "sell_price": f"{current_price:.2f} {ticker_curr}",
                                        "net_pnl": f"{net_pnl:+.2f} {ticker_curr}",
                                        "cash_balance": f"{portfolio.cash_balance:,.2f} {portfolio.currency}",
                                    },
                                })

                            rem_shares = shares - shares_to_sell
                            rem_capital = round(capital_invested - cap_sold, 2)
                            for k_sh in ("Shares", "shares"):
                                if k_sh in pos:
                                    pos[k_sh] = rem_shares
                            for k_cap in ("Capital Invested", "capital_invested"):
                                if k_cap in pos:
                                    pos[k_cap] = rem_capital
                            pos["partial_profit_taken"] = True
                            pos["partial_profit_date"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                            pos["Peak Price"] = cur_peak
                            if "peak_price" in pos:
                                pos["peak_price"] = cur_peak
                            if "highest_price_seen" in pos:
                                pos["highest_price_seen"] = cur_peak

                            retained_positions.append(pos)
                            continue

            news_verdict, news_reason = self.market_engine.news_radar_cache.get(ticker, ("HOLD", "No news"))
            if news_verdict == "WARN" and run_trades is not None:
                run_trades.append({
                    "portfolio_id": portfolio.config.portfolio_id,
                    "action": "WARN",
                    "ticker": ticker,
                    "details": {
                        "reason": news_reason,
                        "current_price": f"{current_price:.2f}",
                        "shares": shares,
                    },
                })

            hard_facts = self.market_engine.hard_facts_cache.get(ticker, {})
            financials_payload = {
                "revenue_growth_yoy": hard_facts.get("revenue_growth_yoy_pct"),
                "cash_runway_months": hard_facts.get("cash_runway_months"),
                "operating_cash_flow": hard_facts.get("operating_cash_flow_ttm"),
            }

            # Check conviction drop for Meta_Consensus
            exit_min_score = portfolio.config.min_exit_conviction_score
            is_conviction_exit = False
            conviction_reason = ""
            if exit_min_score is not None or portfolio.config.strategy == "Meta_Consensus":
                thresh = exit_min_score if exit_min_score is not None else 6
                current_score = int(conviction_map.get(ticker.upper(), 0))
                if current_score < thresh:
                    is_conviction_exit = True
                    conviction_reason = f"CONVICTION_DROP (Score {current_score} < {thresh})"

            sub_strat = pos.get("Sub_Strategy") or pos.get("sub_strategy")
            is_p13_sub_strat = sub_strat in (
                "core_nordic_midcap_quality",
                "satellite_us_microcap_growth",
                "satellite_nordic_microcap_catalyst",
            )

            # For P13 sub-strategies, do not let generic Profile B Layer 3 (revenue_growth_yoy < 0) or generic dead_money_days
            # prematurely force-sell Core compounders or Turnaround satellites; P13 sub-strategies enforce their own tailored rules below.
            action, reason = evaluate_position(
                position={
                    "buy_price": buy_price,
                    "ticker": ticker,
                    "buy_date": buy_date,
                    "highest_price_seen": cur_peak,
                    "catastrophic_stop": pos.get("catastrophic_stop") or pos.get("trailing_stop"),
                },
                current_price=current_price,
                latest_news_judgment=news_verdict,
                latest_financials=None if is_p13_sub_strat else financials_payload,
                dead_money_days=None if (pos.get("partial_profit_taken") or is_p13_sub_strat) else portfolio.config.dead_money_days,
            )

            if is_p13_sub_strat and reason == "LLM_NEWS_WARN_CONFIRMED":
                action = "HOLD"
                reason = "HOLD"

            if is_conviction_exit:
                action = "SELL"
                reason = conviction_reason
            elif portfolio.config.strategy == "Meta_Consensus" and news_verdict in ("WARN", "REJECT"):
                action = "SELL"
                reason = f"NLP_{news_verdict} ({news_reason})"

            # --- Task 4 & Task 3: Stop-Loss, Runner Rule, and Sub-Strategy Exits ---
            if portfolio.config.strategy != "Momentum_Breakout":
                if pos.get("partial_profit_taken", False):
                    # Runner_Rule: After Partial_TP, move stop to Break-Even (0.0%) and activate -15.0% Trailing_Stop
                    if current_price < buy_price:
                        action = "SELL"
                        reason = f"RUNNER_BREAKEVEN_STOP (Current {current_price:.2f} < Entry {buy_price:.2f})"
                    else:
                        if current_price <= stop_threshold:
                            action = "SELL"
                            reason = f"PARTIAL_RUNNER_TRAILING_STOP / EOD_TRAILING_STOP (Close {current_price:.2f} <= Stop {stop_threshold:.2f}, -15.0% from Peak Close {highest_close:.2f})"
                elif action != "SELL":
                    loss_from_buy = (buy_price - current_price) / buy_price if buy_price > 0 else 0.0

                    if sub_strat == "core_nordic_midcap_quality":
                        # Core: Exit on Quarterly Fundamental Breakdown or Catastrophic Stop Loss (-15.0%)
                        if loss_from_buy >= 0.15:
                            action = "SELL"
                            reason = f"CATASTROPHIC_STOP_LOSS_CORE (Loss -{loss_from_buy*100:.1f}% >= -15.0%)"
                        elif news_verdict == "REJECT":
                            action = "SELL"
                            reason = f"QUARTERLY_FUNDAMENTAL_BREAKDOWN ({news_reason})"
                        else:
                            # Check fundamental deterioration from hard_facts
                            roe = hard_facts.get("roe")
                            roe_val = (roe * 100.0 if abs(roe) <= 2.0 else float(roe)) if roe is not None else None
                            ebit_margin = hard_facts.get("ebit_margin") or hard_facts.get("operating_margin")
                            ebit_val = (ebit_margin * 100.0 if abs(ebit_margin) <= 2.0 else float(ebit_margin)) if ebit_margin is not None else None
                            nd_ebitda = hard_facts.get("net_debt_to_ebitda")
                            if nd_ebitda is None:
                                net_debt = hard_facts.get("net_debt")
                                net_cash = hard_facts.get("net_cash")
                                if net_debt is None and net_cash is not None:
                                    net_debt = -net_cash
                                ebitda = hard_facts.get("ebitda")
                                if net_debt is not None and ebitda and ebitda > 0:
                                    nd_ebitda = net_debt / ebitda

                            breakdown_reasons = []
                            if roe_val is not None and roe_val < 8.0:
                                breakdown_reasons.append(f"ROE {roe_val:.1f}% < 8.0%")
                            if ebit_val is not None and ebit_val < 5.0:
                                breakdown_reasons.append(f"EBIT Margin {ebit_val:.1f}% < 5.0%")
                            if nd_ebitda is not None and float(nd_ebitda) > 3.5:
                                breakdown_reasons.append(f"Net Debt/EBITDA {float(nd_ebitda):.2f} > 3.5")

                            if breakdown_reasons:
                                action = "SELL"
                                reason = f"QUARTERLY_FUNDAMENTAL_BREAKDOWN ({', '.join(breakdown_reasons)})"

                    elif sub_strat in ["satellite_us_microcap_growth", "satellite_nordic_microcap_catalyst"]:
                        # Satellite: EOD Trailing Stop (2.5x ATR capped at -20%, or -15% default) + Gap-Down min(Open, Stop)
                        day_low_sat = pos.get("day_low") or (mom_info.get("day_low") if isinstance(mom_info, dict) else None)
                        day_open_sat = pos.get("day_open") or (mom_info.get("day_open") if isinstance(mom_info, dict) else None)
                        if current_price <= stop_threshold or (day_low_sat is not None and float(day_low_sat) <= stop_threshold):
                            if day_open_sat is not None and float(day_open_sat) > 0:
                                current_price = round(min(float(day_open_sat), float(stop_threshold), float(current_price)), 4)
                            action = "SELL"
                            reason = f"EOD_TRAILING_STOP (Close {current_price:.2f} <= Stop {stop_threshold:.2f}, -{dynamic_stop_pct*100:.1f}% from Peak Close {highest_close:.2f})"
                        elif news_verdict == "REJECT":
                            action = "SELL"
                            reason = f"LLM_NEWS_REJECT ({news_reason})"
                        else:
                            try:
                                b_date = datetime.strptime(str(buy_date)[:10], "%Y-%m-%d").date()
                                try:
                                    import numpy as np
                                    trading_days = int(np.busday_count(b_date, today))
                                except Exception:
                                    trading_days = int((today - b_date).days * 5 / 7)
                                cal_days = (today - b_date).days
                            except Exception as e_dt:
                                logger.debug(f"Could not parse buy_date {buy_date} for {ticker}: {e_dt}")
                                trading_days = 0
                                cal_days = 0
                            pnl_pct = ((current_price - buy_price) / buy_price * 100.0) if buy_price > 0 else 0.0
                            sub_cfg_dict = (portfolio.config.sub_strategies or {}).get(sub_strat, {}) if sub_strat else {}
                            trial_proto = sub_cfg_dict.get("trial_protocol") or {}
                            time_stop_mode = str(trial_proto.get("time_stop_mode") or "FORCED_SELL").upper()
                            checkpoint_days = int(trial_proto.get("time_checkpoint_trading_days") or 45)
                            if (trading_days >= checkpoint_days or cal_days >= int(checkpoint_days * 1.4)) and pnl_pct < 5.0:
                                if time_stop_mode == "CHECKPOINT_REVIEW_ONLY":
                                    pos["time_checkpoint_review_alert"] = (
                                        f"TIME_CHECKPOINT_REVIEW ({trading_days} trading days >= {checkpoint_days}d, "
                                        f"PnL {pnl_pct:+.1f}% < +5.0% — manual thesis review; forced sell disabled to preserve <= 1 round-trip/yr cost cap)"
                                    )
                                else:
                                    action = "SELL"
                                    reason = f"TIME_STOP_DECAY ({trading_days} trading days >= {checkpoint_days}d, PnL {pnl_pct:+.1f}% < +5.0%)"
                    else:
                        pos_market = pos.get("market") or pos.get("Market")
                        region = get_ticker_region(ticker, pos_market)
                        if portfolio.config.stop_loss_pct is not None:
                            effective_stop = portfolio.config.stop_loss_pct
                        elif region == "US":
                            effective_stop = portfolio.config.us_stop_loss_pct
                        else:
                            effective_stop = portfolio.config.nordic_stop_loss_pct

                        if loss_from_buy >= effective_stop:
                            action = "SELL"
                            reason = f"STOP_LOSS_{region} (Loss -{loss_from_buy*100:.1f}% >= -{effective_stop*100:.1f}%)" 

            # Dedicated Momentum Breakout Exits (Strict Trailing Stop 6%, Intraday Low & Gap-Down min(Open, Stop), Stalled Momentum 21d, NLP Clean Guard)
            if portfolio.config.strategy == "Momentum_Breakout":
                mom_stop_px = round(cur_peak * (1.0 - portfolio.config.trailing_stop_pct), 4)
                day_low_mom = pos.get("day_low") or (mom_info.get("day_low") if isinstance(mom_info, dict) else None)
                day_open_mom = pos.get("day_open") or (mom_info.get("day_open") if isinstance(mom_info, dict) else None)
                drawdown_from_peak = (cur_peak - current_price) / cur_peak if cur_peak > 0 else 0.0
                intraday_stop_hit = day_low_mom is not None and float(day_low_mom) <= mom_stop_px
                try:
                    b_date = datetime.strptime(str(buy_date)[:10], "%Y-%m-%d").date()
                    holding_days = (today - b_date).days
                except Exception:
                    holding_days = 0

                if drawdown_from_peak >= portfolio.config.trailing_stop_pct or intraday_stop_hit:
                    if day_open_mom is not None and float(day_open_mom) > 0:
                        current_price = round(min(float(day_open_mom), mom_stop_px), 4)
                        drawdown_from_peak = (cur_peak - current_price) / cur_peak if cur_peak > 0 else 0.0
                    action = "SELL"
                    reason = f"TRAILING_STOP (Peak {cur_peak:.2f} -> {current_price:.2f}, -{drawdown_from_peak*100:.1f}%)"
                elif holding_days >= portfolio.config.max_holding_days:
                    action = "SELL"
                    reason = f"MOMENTUM_STALL ({holding_days}d >= {portfolio.config.max_holding_days}d)"
                elif portfolio.config.require_nlp_clean and news_verdict == "REJECT":
                    action = "SELL"
                    reason = f"NLP_REJECT ({news_reason})"
                else:
                    action = "HOLD"
                    reason = ""

            if action == "SELL":
                gross_sale_value = shares * current_price
                ticker_curr = pos.get("Currency") or get_ticker_currency(ticker)
                fx_to_acc = get_fx_to_account(ticker_curr, portfolio.currency, self.market_engine.fx_rates)
                fx_acc_to_local = 1.0 / fx_to_acc if fx_to_acc > 0 else 1.0

                min_fee_acc = get_broker_min_fee_acc(ticker)
                min_fee_local = min_fee_acc * fx_acc_to_local
                transaction_fee = calculate_transaction_fee(gross_sale_value, min_fee=min_fee_local)

                # TASK-01: Deduct 0.25% FX fee from cash and net return
                sale_gross_acc = gross_sale_value * fx_to_acc
                fx_fee_acc = calculate_fx_fee(sale_gross_acc, ticker_curr, portfolio.currency)
                fx_fee_local = fx_fee_acc * fx_acc_to_local
                net_return = gross_sale_value - transaction_fee - fx_fee_local
                net_pnl = net_return - capital_invested
                net_return_acc = net_return * fx_to_acc

                portfolio.cash_balance += net_return_acc

                # TASK-04: AOT / OY tax liability reserve on realized gains
                if getattr(portfolio.config, "account_tax_profile", "OST") == "AOT" and net_pnl > 0:
                    net_pnl_acc = net_pnl * fx_to_acc
                    tax_reserve = round(net_pnl_acc * 0.30, 2)
                    pos["Tax_Reserve_EUR"] = tax_reserve
                    portfolio.tax_liability_eur = getattr(portfolio, "tax_liability_eur", 0.0) + tax_reserve
                trade_record = {
                    "Ticker": ticker,
                    "Buy Date": buy_date,
                    "Sell Date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                    "Buy Price": buy_price,
                    "Sell Price": current_price,
                    "Shares": shares,
                    "Capital Invested": capital_invested,
                    "Gross Sale Value": gross_sale_value,
                    "Transaction Fee": transaction_fee,
                    "Net Return": net_return,
                    "Net PnL": net_pnl,
                    "Exit Reason": reason,
                }
                portfolio.append_trade(trade_record)
                closed_count += 1

                # Calculate recommended Limit price for SELL at 10:15 next morning (Bid or Close * 0.985)
                bid_px = getattr(self.market_engine, "bids_cache", {}).get(ticker)
                if bid_px and isinstance(bid_px, (int, float)) and bid_px > 0 and (0.90 * current_price <= bid_px <= 1.05 * current_price):
                    sell_limit_px = round(float(bid_px), 4)
                    limit_note = f"Päätöspäivän Bid ({bid_px:.2f})"
                else:
                    sell_limit_px = round(current_price * 0.985, 4)
                    limit_note = "Close * 0.985 (-1.5% joustovara)"

                if portfolio.config.sub_strategies or portfolio.config.portfolio_id == "P13_Live_Candidate":
                    est_fx_fee_eur = round(gross_sale_value * fx_to_acc * 0.0025, 2) if str(ticker_curr).upper() != "EUR" else 0.0
                    broker_fee_eur = round(transaction_fee * fx_to_acc, 2)
                    portfolio.pending_execution_audits.append({
                        "Date": today.strftime("%Y-%m-%d"),
                        "Ticker": ticker,
                        "Sub_Strategy": pos.get("Sub_Strategy") or pos.get("sub_strategy") or "HODL",
                        "Action": "SELL",
                        "Paper_Price": round(current_price, 4),
                        "Limit_Price": sell_limit_px,
                        "FX_Fee_EUR": est_fx_fee_eur,
                        "Broker_Fee_EUR": broker_fee_eur,
                        "Execution_Verified": False,
                    })

                logger.info(
                    f"🚨 [{portfolio.config.portfolio_id} SELL] {ticker} | Exit: {reason} | "
                    f"Shares: {shares} @ {current_price:.2f} {ticker_curr} | PnL: {net_pnl:+.2f} {ticker_curr}"
                )

                if run_trades is not None:
                    run_trades.append({
                        "portfolio_id": portfolio.config.portfolio_id,
                        "action": "SELL",
                        "ticker": ticker,
                        "details": {
                            "exit_reason": reason,
                            "reason": reason,
                            "shares": shares,
                            "sell_price": f"{current_price:.2f} {ticker_curr}",
                            "limit_price": sell_limit_px,
                            "limit_note": limit_note,
                            "highest_close": highest_close,
                            "stop_threshold": stop_threshold,
                            "sub_strategy": pos.get("Sub_Strategy") or pos.get("sub_strategy"),
                            "net_pnl": f"{net_pnl:+.2f} {ticker_curr}",
                            "remaining_cash": f"{portfolio.cash_balance:,.2f} {portfolio.currency}",
                        },
                    })
            else:
                retained_positions.append(pos)

        portfolio.positions = retained_positions
        portfolio.save_state()
        return closed_count

    def _get_allowed_new_buys_this_cycle(self, portfolio: PortfolioInstance, today: Any) -> int:
        """
        Evaluates staggered entry constraints (`max_new_buys_per_cycle`, `min_days_between_buys`, `max_new_buys_per_7d`)
        against the portfolio's active (non-HODL) positions' `Buy Date` timestamps.
        Returns the maximum number of new positions allowed to be opened in the current cycle.
        """
        cfg = portfolio.config
        active_pos = portfolio.active_positions()
        remaining_slots = max(0, cfg.slots - len(active_pos))
        if remaining_slots <= 0:
            return 0

        min_days_elapsed: Optional[int] = None
        latest_ticker = ""
        latest_buy_date_str = ""
        recent_7d_buys = 0

        for pos in active_pos:
            b_str = str(pos.get("Buy Date") or pos.get("buy_date") or "").strip()[:10]
            if not b_str:
                continue
            try:
                b_dt = datetime.strptime(b_str, "%Y-%m-%d").date()
                days_ago = (today - b_dt).days
                if days_ago >= 0:
                    if min_days_elapsed is None or days_ago < min_days_elapsed:
                        min_days_elapsed = days_ago
                        latest_ticker = str(pos.get("Ticker") or pos.get("ticker") or "")
                        latest_buy_date_str = b_str
                    if days_ago < 7:
                        recent_7d_buys += 1
            except Exception:
                continue

        if cfg.min_days_between_buys is not None and cfg.min_days_between_buys > 0:
            if min_days_elapsed is not None and min_days_elapsed < cfg.min_days_between_buys:
                logger.info(
                    f"[{cfg.portfolio_id}] ⏳ Staggered Entry Guard (min_days_between_buys={cfg.min_days_between_buys}d): "
                    f"Latest active position ({latest_ticker} on {latest_buy_date_str}) was bought {min_days_elapsed}d ago "
                    f"(< {cfg.min_days_between_buys}d). Skipping new buys this cycle."
                )
                return 0

        allowed = remaining_slots
        if cfg.max_new_buys_per_7d is not None and cfg.max_new_buys_per_7d > 0:
            rem_7d = cfg.max_new_buys_per_7d - recent_7d_buys
            if rem_7d <= 0:
                logger.info(
                    f"[{cfg.portfolio_id}] ⏳ Staggered Entry Guard (max_new_buys_per_7d={cfg.max_new_buys_per_7d}): "
                    f"{recent_7d_buys} active position(s) already opened within the last 7 days. Skipping new buys this cycle."
                )
                return 0
            allowed = min(allowed, rem_7d)

        if cfg.max_new_buys_per_cycle is not None and cfg.max_new_buys_per_cycle > 0:
            allowed = min(allowed, cfg.max_new_buys_per_cycle)
        if cfg.min_days_between_buys is not None and cfg.min_days_between_buys > 0:
            allowed = min(allowed, 1)

        return max(0, allowed)

    def _collect_sub_strategy_candidates(
        self,
        portfolio: PortfolioInstance,
        sub_name: str,
        sub_cfg: Dict[str, Any],
        held_tickers: Set[str],
        cooldown_tickers: Dict[str, Any],
        today: date,
        target_alloc_ref: float,
        eff_allocation_acc: float,
    ) -> List[Dict[str, Any]]:
        """
        Collects, validates, and scores all passing universe candidates for a sub-strategy.
        Returns candidates sorted descending by (candidate_score, adv_eur).
        """
        u_filter = str(sub_cfg.get("universe_filter", ""))
        valid_candidates: List[Dict[str, Any]] = []
        sizing_alloc_acc = eff_allocation_acc if eff_allocation_acc >= (MIN_BROKER_FEE + 10.0) else target_alloc_ref

        for ticker, meta in self.market_engine.universe_metadata.items():
            if ticker in held_tickers:
                continue

            # State leakage guard: Re-initialize all ticker candidate variables to default/None immediately
            cand_price = None
            hard_facts = {}
            entry_hard_facts = {}
            news_verdict = None
            news_reason = None
            roe_raw = None
            roe_pct = None
            ebit_raw = None
            ebit_margin_pct = None
            net_debt = None
            net_cash = None
            nd_ebitda = None
            nd_val = None
            rev_yoy_raw = None
            rev_yoy_val = None
            cash_runway_raw = None
            cash_runway_val = None
            cand_score = 0.0
            spread_pct = None
            days_to_earn = None
            insider_sig = False
            adv_local = 0.0
            adv_eur = 0.0
            max_adv_allowed = 0.0
            shares_to_buy = 0
            investable_cash_local = 0.0

            # Anti-whipsaw cooldown
            if ticker in cooldown_tickers:
                days_since_exit = (today - cooldown_tickers[ticker]).days
                if days_since_exit < REENTRY_COOLDOWN_DAYS:
                    continue

            # Region pre-filter to bypass irrelevant stocks instantly
            m_reg = str(meta.get("market", "")).strip().upper()
            if "nordic" in u_filter.lower() and m_reg not in ("FI", "SE", "DK", "NO"):
                continue
            if "us_" in u_filter.lower() and m_reg != "US":
                continue

            # Market cap tier pre-filter to avoid expensive network calls for out-of-tier tickers
            if u_filter == "Nordic_MidCap_Compounder":
                mcap_eur = get_market_cap_in_eur(meta, fx_rates=self.market_engine.fx_rates)
                if mcap_eur > 0 and not (150_000_000.0 <= mcap_eur <= 2_000_000_000.0):
                    continue
            elif u_filter == "US_MicroCap_Growth":
                mcap_usd = get_market_cap_in_usd(meta, fx_rates=self.market_engine.fx_rates)
                if mcap_usd > 0 and not (30_000_000.0 <= mcap_usd <= 350_000_000.0):
                    continue
            elif u_filter == "Nordic_MicroCap_Catalyst":
                mcap_eur = get_market_cap_in_eur(meta, fx_rates=self.market_engine.fx_rates)
                if mcap_eur > 0 and not (15_000_000.0 <= mcap_eur < 150_000_000.0):
                    continue

            # NLP Safety Guard
            news_verdict, news_reason = self.market_engine.get_ticker_nlp_status(ticker)
            if news_verdict == "REJECT":
                continue

            if hasattr(self.market_engine, "get_ticker_hard_facts"):
                hard_facts = self.market_engine.get_ticker_hard_facts(ticker)
            else:
                hard_facts = getattr(self.market_engine, "hard_facts_cache", {}).get(ticker, {})

            # Tiered Filter Validation
            passed, reasons = matches_universe_filter(
                ticker=ticker,
                filter_name=u_filter,
                hard_facts=hard_facts,
                meta=meta,
                nlp_verdict=news_verdict,
                fx_rates=self.market_engine.fx_rates,
            )

            if not passed:
                continue

            # Earnings Calendar Gate: Prevent binary earnings gap risk 0–5 days before earnings report
            days_to_earn = hard_facts.get("days_to_earnings")
            has_earn_blackout = "EARNINGS_BLACKOUT_5D" in (hard_facts.get("audit_flags") or [])
            if has_earn_blackout or (isinstance(days_to_earn, (int, float)) and not isinstance(days_to_earn, bool) and 0 <= int(days_to_earn) <= 5):
                logger.info(
                    f"[{portfolio.config.portfolio_id}] 📅 [EARNINGS GATE] Skipping {ticker}: "
                    f"Earnings report in {int(days_to_earn)}d ({hard_facts.get('next_earnings_date')}) — avoiding pre-earnings binary gap."
                )
                if hasattr(self.market_engine, "operational_metrics") and isinstance(self.market_engine.operational_metrics, dict):
                    self.market_engine.operational_metrics["earnings_gate_blocks"] = (
                        self.market_engine.operational_metrics.get("earnings_gate_blocks", 0) + 1
                    )
                continue

            # Bid-Ask Spread Guard: Reject illiquid traps with > 3.0% live spread
            spread_pct = hard_facts.get("bid_ask_spread_pct")
            if isinstance(spread_pct, (int, float)) and not isinstance(spread_pct, bool) and float(spread_pct) > 3.0:
                logger.info(
                    f"[{portfolio.config.portfolio_id}] 🛑 [REJECTED_LOW_LIQUIDITY] Skipping {ticker}: "
                    f"Live bid-ask spread {float(spread_pct):.2f}% > 3.0% threshold."
                )
                continue

            # Minimum Daily Turnover Guard: Mandate >= 50,000 EUR / day
            # (Average Daily Volume * Close Price converted to EUR)
            adv_eur = get_adv_in_eur(meta, ticker, self.market_engine.fx_rates)
            if adv_eur <= 0.0 and hard_facts.get("avg_daily_turnover_eur"):
                adv_eur = float(hard_facts["avg_daily_turnover_eur"])

            if (adv_eur > 0.0 and adv_eur < 50_000.0) or hard_facts.get("liquidity_status") == "REJECTED_LOW_LIQUIDITY":
                logger.info(
                    f"[{portfolio.config.portfolio_id}] 🛑 [REJECTED_LOW_LIQUIDITY] Skipping {ticker}: "
                    f"Average daily turnover {adv_eur:,.0f} EUR < 50,000 EUR threshold."
                )
                continue

            # Fetch fresh live market price for the validated candidate
            cand_price = None
            if hasattr(self.market_engine, "_fetch_live_price"):
                try:
                    live_px = self.market_engine._fetch_live_price(ticker)
                    if isinstance(live_px, (int, float)) and not isinstance(live_px, bool) and live_px > 0:
                        cand_price = float(live_px)
                except Exception:
                    cand_price = None
            if cand_price is None:
                cached_px = self.market_engine.prices_cache.get(ticker, meta.get("current_price", 0.0))
                if isinstance(cached_px, (int, float)) and not isinstance(cached_px, bool) and cached_px > 0:
                    cand_price = float(cached_px)
            if not cand_price or cand_price <= 0:
                continue
            self.market_engine.prices_cache[ticker] = cand_price

            # Exit criteria pre-validation (only check Layer 1/2 safety, as matches_universe_filter already validated sub-strategy fundamentals)
            exit_act, _ = evaluate_position(
                position={"buy_price": cand_price, "ticker": ticker, "buy_date": today.strftime("%Y-%m-%d")},
                current_price=cand_price,
                latest_news_judgment=news_verdict,
                latest_financials=None,
                dead_money_days=None,
            )
            if exit_act == "SELL":
                continue

            # Position sizing & liquidity checks
            ticker_curr = meta.get("currency", get_ticker_currency(ticker))
            fx_to_acc = get_fx_to_account(ticker_curr, portfolio.currency, self.market_engine.fx_rates)
            fx_acc_to_local = 1.0 / fx_to_acc if fx_to_acc > 0 else 1.0

            full_slot_local = target_alloc_ref * fx_acc_to_local
            target_allocation_local = sizing_alloc_acc * fx_acc_to_local
            min_fee_local = MIN_BROKER_FEE * fx_acc_to_local

            # Max ADV allocation constraint
            adv_local = float(meta.get("adv_20d_local", 0.0) or 0.0)
            max_adv_allowed = adv_local * MAX_ADV_ALLOCATION_PCT if adv_local > 0 else 0.0

            # Bug 6 fix: Reject dwarf positions if ADV cap does not cover at least 75% of full target slot
            if max_adv_allowed <= 0 or max_adv_allowed < (full_slot_local * 0.75):
                continue

            if target_allocation_local < (min_fee_local + (10.0 * fx_acc_to_local)):
                continue

            investable_cash_local = min(target_allocation_local, max_adv_allowed) - min_fee_local
            shares_to_buy = math.floor(investable_cash_local / cand_price)
            if shares_to_buy <= 0:
                continue

            # Extract normalized hard facts for Point-in-Time audit metadata & scoring
            roe_raw = hard_facts.get("roe") if hard_facts.get("roe") is not None else hard_facts.get("return_on_equity")
            roe_pct = (float(roe_raw) * 100.0 if abs(float(roe_raw)) <= 2.0 else float(roe_raw)) if roe_raw is not None else None

            ebit_raw = hard_facts.get("ebit_margin") if hard_facts.get("ebit_margin") is not None else hard_facts.get("operating_margin")
            ebit_margin_pct = (float(ebit_raw) * 100.0 if abs(float(ebit_raw)) <= 2.0 else float(ebit_raw)) if ebit_raw is not None else None

            net_debt = hard_facts.get("net_debt")
            net_cash = hard_facts.get("net_cash")
            if net_debt is None and net_cash is not None:
                net_debt = -net_cash
            nd_ebitda = hard_facts.get("net_debt_to_ebitda")
            if nd_ebitda is None and net_debt is not None:
                ebitda = hard_facts.get("ebitda") or 0.0
                nd_ebitda = (net_debt / ebitda) if ebitda > 0 else (0.0 if net_debt <= 0 else 3.0)
            nd_val = float(nd_ebitda) if nd_ebitda is not None else None

            rev_yoy_raw = hard_facts.get("revenue_growth_yoy_pct") if hard_facts.get("revenue_growth_yoy_pct") is not None else hard_facts.get("revenue_yoy")
            rev_yoy_val = float(rev_yoy_raw) if rev_yoy_raw is not None else None

            cash_runway_raw = hard_facts.get("cash_runway_months")
            cash_runway_val = round(float(cash_runway_raw), 2) if isinstance(cash_runway_raw, (int, float)) and not isinstance(cash_runway_raw, bool) else cash_runway_raw

            cand_ocf = hard_facts.get("operating_cash_flow_ttm") if hard_facts.get("operating_cash_flow_ttm") is not None else hard_facts.get("ocf")
            cand_fcf = hard_facts.get("free_cash_flow") if hard_facts.get("free_cash_flow") is not None else hard_facts.get("fcf")
            is_cash_burner = (
                hard_facts.get("data_quality", {}).get("cash_burner") is True
                or hard_facts.get("cash_burner") is True
                or (
                    cand_ocf is not None and float(cand_ocf) <= 0.0
                    and (cand_fcf is None or float(cand_fcf) <= 0.0)
                )
                or (
                    cand_fcf is not None and float(cand_fcf) <= 0.0
                    and (cand_ocf is None or float(cand_ocf) <= 0.0)
                    and (cand_ocf is not None or cand_fcf is not None)
                )
            )
            # TASK-10: Allow turnaround candidates with verified news, cash runway >= 12m, and no share dilution
            is_turnaround_cand = (
                sub_name == "satellite_nordic_microcap_catalyst"
                and (news_verdict in ["WATCH_TURNAROUND", "STRONG BUY"] or meta.get("is_turnaround", False))
                and hard_facts.get("runway_status") != "REJECTED_LOW_RUNWAY"
                and hard_facts.get("status") != "REJECTED_LOW_RUNWAY"
                and not hard_facts.get("has_share_dilution", False)
                and hard_facts.get("dilution_flag") != "DILUTION_WARNING_RECENT_ISSUE"
            )
            runway_val = hard_facts.get("cash_runway_months")
            runway_ok = (str(runway_val).lower() == "infinite") or (isinstance(runway_val, (int, float)) and float(runway_val) >= 12.0)

            if is_cash_burner and not (is_turnaround_cand and runway_ok):
                logger.info(
                    f"[{portfolio.config.portfolio_id}] 🛑 [CASH BURNER GUARD] Skipping {ticker}: "
                    f"Verified cash burner with non-positive cash flow (OCF={cand_ocf}, FCF={cand_fcf})."
                )
                continue

            if hard_facts.get("runway_status") == "REJECTED_LOW_RUNWAY" or hard_facts.get("status") == "REJECTED_LOW_RUNWAY":
                logger.info(
                    f"[{portfolio.config.portfolio_id}] 🛑 [LOW RUNWAY GUARD] Skipping {ticker}: "
                    f"Cash runway < 1.0 year with negative TTM operating cash flow."
                )
                continue

            # Step 1.3: Normalized 0-100 Continuous Candidate Scoring Function (The Hardened Path v2)
            cand_score, score_breakdown = calculate_candidate_score(
                ticker=ticker,
                hard_facts=hard_facts,
                meta=meta,
                universe_filter=u_filter,
                news_verdict=news_verdict,
                news_reason=news_reason,
            )
            if "midcap" in u_filter.lower() and bool(hard_facts.get("is_historically_expensive", False)):
                prem_pct = hard_facts.get("ev_ebit_premium_pct")
                logger.info(
                    f"[{portfolio.config.portfolio_id}] ⚠️ [VALUATION DISCOUNT] {ticker}: "
                    f"Current EV/EBIT is +{prem_pct}% above its 5-year historical median "
                    f"(valuation_pts={score_breakdown.get('valuation_pts')}/25.0, total_score={cand_score}/100.0)."
                )
            insider_sig = bool(score_breakdown.get("insider_pts", 0.0) > 0.0)

            rates = self.market_engine.fx_rates or {"EURUSD": 1.08, "EURSEK": 11.30, "EURNOK": 11.50, "EURDKK": 7.46}
            fx_to_eur = 1.0
            if ticker_curr == "SEK":
                fx_to_eur = 1.0 / rates.get("EURSEK", 11.30)
            elif ticker_curr == "NOK":
                fx_to_eur = 1.0 / rates.get("EURNOK", 11.50)
            elif ticker_curr == "DKK":
                fx_to_eur = 1.0 / rates.get("EURDKK", 7.46)
            elif ticker_curr == "USD":
                fx_to_eur = 1.0 / rates.get("EURUSD", 1.08)
            adv_eur = adv_local * fx_to_eur

            entry_hard_facts = {
                "roe": round(roe_pct, 2) if roe_pct is not None else None,
                "ebit_margin": round(ebit_margin_pct, 2) if ebit_margin_pct is not None else None,
                "net_debt_to_ebitda": round(nd_val, 2) if nd_val is not None else None,
                "rev_yoy": round(rev_yoy_val, 2) if rev_yoy_val is not None else None,
                "cash_runway": cash_runway_val,
                "adv_eur": round(adv_eur, 2),
                "nlp_verdict": news_verdict,
                "score_breakdown": score_breakdown,
            }
            if hard_facts.get("roic") is not None:
                roic_r = float(hard_facts["roic"])
                entry_hard_facts["roic"] = round(roic_r * 100.0 if abs(roic_r) <= 2.0 else roic_r, 2)
            if hard_facts.get("revenue_cagr_3y_pct") is not None:
                entry_hard_facts["revenue_cagr_3y_pct"] = round(float(hard_facts["revenue_cagr_3y_pct"]), 2)
            if hard_facts.get("fcf_yield_pct") is not None:
                entry_hard_facts["fcf_yield_pct"] = round(float(hard_facts["fcf_yield_pct"]), 2)
            if insider_sig:
                entry_hard_facts["insider_buying_signal"] = True
            if days_to_earn is not None:
                entry_hard_facts["days_to_earnings"] = int(days_to_earn)
            if spread_pct is not None:
                entry_hard_facts["bid_ask_spread_pct"] = round(float(spread_pct), 3)
            if hard_facts.get("avg_daily_turnover_eur") is not None:
                entry_hard_facts["avg_daily_turnover_eur"] = hard_facts.get("avg_daily_turnover_eur")
            if hard_facts.get("current_ev_ebit") is not None:
                entry_hard_facts["current_ev_ebit"] = hard_facts.get("current_ev_ebit")
            if hard_facts.get("ev_ebit_5y_median") is not None:
                entry_hard_facts["ev_ebit_5y_median"] = hard_facts.get("ev_ebit_5y_median")
            if hard_facts.get("ev_ebit_premium_pct") is not None:
                entry_hard_facts["ev_ebit_premium_pct"] = hard_facts.get("ev_ebit_premium_pct")
            entry_hard_facts["is_historically_expensive"] = bool(hard_facts.get("is_historically_expensive", False))
            if hard_facts.get("adjusted_cash") is not None:
                entry_hard_facts["adjusted_cash"] = hard_facts.get("adjusted_cash")
            if hard_facts.get("cash_runway_years") is not None:
                entry_hard_facts["cash_runway_years"] = hard_facts.get("cash_runway_years")
            if hard_facts.get("share_dilution_pct") is not None:
                entry_hard_facts["share_dilution_pct"] = hard_facts.get("share_dilution_pct")
            if hard_facts.get("latest_statement_date") is not None:
                entry_hard_facts["latest_statement_date"] = hard_facts.get("latest_statement_date")
            if hard_facts.get("data_age_days") is not None:
                entry_hard_facts["data_age_days"] = hard_facts.get("data_age_days")
            if (hard_facts.get("data_quality") or {}).get("metrics_period_basis") is not None:
                entry_hard_facts["metrics_period_basis"] = (hard_facts.get("data_quality") or {}).get("metrics_period_basis")
            if hard_facts.get("audit_flags"):
                entry_hard_facts["audit_flags"] = hard_facts.get("audit_flags")
            if hard_facts.get("audit_warning"):
                entry_hard_facts["audit_warning"] = hard_facts.get("audit_warning")
            if hard_facts.get("catalyst_source"):
                entry_hard_facts["catalyst_source"] = hard_facts.get("catalyst_source")
            if hard_facts.get("manual_review_required"):
                entry_hard_facts["manual_review_required"] = True
            if hard_facts.get("requires_manual_review"):
                entry_hard_facts["requires_manual_review"] = True

            cand_audit_flags = list(hard_facts.get("audit_flags", []))
            cand_manual_rev = bool(hard_facts.get("manual_review_required") or hard_facts.get("requires_manual_review"))

            valid_candidates.append({
                "ticker": ticker,
                "score": cand_score,
                "candidate_score": cand_score,
                "score_breakdown": score_breakdown,
                "adv_eur": adv_eur,
                "meta": meta,
                "hard_facts": hard_facts,
                "entry_hard_facts": entry_hard_facts,
                "cand_price": cand_price,
                "ticker_curr": ticker_curr,
                "fx_to_acc": fx_to_acc,
                "fx_acc_to_local": fx_acc_to_local,
                "adv_local": adv_local,
                "max_adv_allowed": max_adv_allowed,
                "audit_flags": cand_audit_flags,
                "audit_warning": hard_facts.get("audit_warning"),
                "manual_review_required": cand_manual_rev,
                "catalyst_source": hard_facts.get("catalyst_source"),
            })

        valid_candidates = audit_candidates_data(valid_candidates)
        # TASK-00: Filter out quarantined data leak candidates
        valid_candidates = [
            c for c in valid_candidates
            if not c.get("data_leak_quarantine")
            and c.get("status") != "REJECTED_DATA_LEAK"
            and (c.get("hard_facts") or {}).get("status") != "REJECTED_DATA_LEAK"
        ]
        # Deterministic Tie-Breaking: (1) candidate_score DESC, (2) adv_eur liquidity DESC, (3) free_cash_flow DESC, (4) ticker ASC
        valid_candidates.sort(
            key=lambda x: (
                -round(float(x.get("score") or 0.0), 4),
                -round(float(x.get("adv_eur") or 0.0), 2),
                -float((x.get("hard_facts") or {}).get("free_cash_flow") or 0.0),
                str(x.get("ticker") or ""),
            )
        )
        return valid_candidates

    def execute_phase2_sub_strategies_screening(
        self,
        portfolio: PortfolioInstance,
        run_trades: Optional[List[Dict[str, Any]]] = None,
        available_cash: float = 0.0,
        held_tickers: Optional[Set[str]] = None,
        cooldown_tickers: Optional[Dict[str, Any]] = None,
        today: Optional[date] = None,
        max_buys_allowed: Optional[int] = None,
    ) -> int:
        """
        Executes screening and sizing for composite/hybrid portfolios using sub-strategies
        (such as P13_Live_Candidate with Nordic MidCap Core and US/Nordic MicroCap Satellites).
        """
        cfg = portfolio.config
        if held_tickers is None:
            held_tickers = {p["Ticker"] for p in portfolio.positions}
        if cooldown_tickers is None:
            cooldown_tickers = {}
        if today is None:
            today = datetime.now(timezone.utc).date()

        if max_buys_allowed is None:
            max_buys_allowed = self._get_allowed_new_buys_this_cycle(portfolio, today)

        new_buys = 0
        portfolio.last_candidates_ranking = {}

        # Map each existing active (non-HODL) position to its sub-strategy and persist missing Sub_Strategy tags
        positions_by_sub = self._ensure_sub_strategy_tags(portfolio)

        # Iterate through each sub_strategy in order
        for sub_name, sub_cfg in cfg.sub_strategies.items():
            sub_slots = int(sub_cfg.get("slots", 1))
            current_held = len(positions_by_sub.get(sub_name, []))
            needed = sub_slots - current_held
            u_filter = str(sub_cfg.get("universe_filter", ""))
            slot_sizes = sub_cfg.get("slot_sizes") or [
                sub_cfg.get("slot_size")
                or (float(sub_cfg.get("allocated_capital", 1500)) / max(1, sub_slots) if sub_slots > 0 else 0.0)
            ]
            target_alloc_ref = float(
                slot_sizes[current_held]
                if current_held < len(slot_sizes)
                else (slot_sizes[-1] if slot_sizes else 0.0)
            )
            eff_allocation_acc = min(target_alloc_ref, max(0.0, available_cash))

            # Collect and score candidates for audit & ranking even if slots/cash/staggered guard block buying
            valid_candidates = self._collect_sub_strategy_candidates(
                portfolio=portfolio,
                sub_name=sub_name,
                sub_cfg=sub_cfg,
                held_tickers=held_tickers,
                cooldown_tickers=cooldown_tickers,
                today=today,
                target_alloc_ref=target_alloc_ref,
                eff_allocation_acc=eff_allocation_acc,
            )
            top_5_snapshot = list(valid_candidates[:5])
            selected_in_sub: List[str] = []
            sub_block_reason: Optional[str] = portfolio.last_screening_block_reason

            if sub_block_reason:
                pass
            elif len(portfolio.active_positions()) >= cfg.slots:
                sub_block_reason = "PORTFOLIO_SLOTS_FULL"
            elif needed <= 0:
                logger.info(f"[{cfg.portfolio_id}] Sub-strategy `{sub_name}` slots full ({current_held}/{sub_slots}). Skipping.")
                sub_block_reason = "SUB_STRATEGY_SLOTS_FULL"
            elif max_buys_allowed <= 0 or new_buys >= max_buys_allowed:
                logger.info(
                    f"[{cfg.portfolio_id}] ⏳ Staggered Entry Guard: reached cycle buy limit ({new_buys}/{max_buys_allowed} new position(s)). "
                    f"Deferring remaining open slots in `{sub_name}` to subsequent cycles."
                )
                sub_block_reason = "STAGGERED_ENTRY_GUARD"
            elif available_cash < (target_alloc_ref * 0.75):
                logger.info(
                    f"[{cfg.portfolio_id}] Available cash ({available_cash:.2f}€) < 75% of target slot ({target_alloc_ref:.2f}€) "
                    f"for `{sub_name}`. Skipping sub-strategy to prevent dwarf position."
                )
                sub_block_reason = "INSUFFICIENT_CASH"
            else:
                logger.info(f"[{cfg.portfolio_id}] Screening for `{sub_name}` ({needed} slots open, filter: `{u_filter}`)...")

                # Step 1.5: Fill available slots using top-ranked candidates
                for slot_idx in range(current_held, sub_slots):
                    if len(portfolio.active_positions()) >= cfg.slots:
                        if not selected_in_sub:
                            sub_block_reason = "PORTFOLIO_SLOTS_FULL"
                        break
                    if new_buys >= max_buys_allowed:
                        logger.info(
                            f"[{cfg.portfolio_id}] ⏳ Staggered Entry Guard: reached cycle buy limit ({new_buys}/{max_buys_allowed} new position(s)). "
                            f"Deferring remaining open slots in `{sub_name}` to subsequent cycles."
                        )
                        if not selected_in_sub:
                            sub_block_reason = "STAGGERED_ENTRY_GUARD"
                        break
                    if available_cash < (MIN_BROKER_FEE + 10.0):
                        logger.info(f"[{cfg.portfolio_id}] Available cash exhausted ({available_cash:.2f}€). Halting buys.")
                        if not selected_in_sub:
                            sub_block_reason = "INSUFFICIENT_CASH"
                        break
                    if not valid_candidates:
                        logger.info(f"[{cfg.portfolio_id}] No eligible candidates found for slot {slot_idx+1} in `{sub_name}`.")
                        if not selected_in_sub:
                            sub_block_reason = "NO_ELIGIBLE_CANDIDATES"
                        break

                    target_alloc_acc = float(slot_sizes[slot_idx] if slot_idx < len(slot_sizes) else slot_sizes[-1])
                    if available_cash < (target_alloc_acc * 0.75):
                        logger.info(
                            f"[{cfg.portfolio_id}] Remaining cash ({available_cash:.2f}€) < 75% of target slot {slot_idx+1} ({target_alloc_acc:.2f}€) "
                            f"in `{sub_name}`. Halting slot fills for `{sub_name}` to prevent dwarf position."
                        )
                        if not selected_in_sub:
                            sub_block_reason = "INSUFFICIENT_CASH"
                        break

                    eff_allocation_acc = min(target_alloc_acc, available_cash)

                    # Near-Tie Sector Diversification Rule (<= 5.0 pts band):
                    # When top candidates are within 5.0 points of each other, prefer a candidate from an unheld sector
                    # rather than mechanically buying multiple stocks from the exact same sector.
                    held_sectors = {
                        str(pos.get("Sector") or (pos.get("Entry_Hard_Facts") or {}).get("sector") or "").strip().lower()
                        for pos in portfolio.active_positions()
                    } - {"", "none", "unknown"}
                    pick_idx = 0
                    if "midcap" in u_filter.lower() and held_sectors and len(valid_candidates) > 1:
                        top_s = float(valid_candidates[0].get("score") or 0.0)
                        top_sec = str((valid_candidates[0].get("hard_facts") or {}).get("sector") or (valid_candidates[0].get("meta") or {}).get("sector") or "").strip().lower()
                        if top_sec in held_sectors:
                            for idx_alt in range(1, len(valid_candidates)):
                                alt_c = valid_candidates[idx_alt]
                                if (top_s - float(alt_c.get("score") or 0.0)) > 5.0:
                                    break
                                alt_sec = str((alt_c.get("hard_facts") or {}).get("sector") or (alt_c.get("meta") or {}).get("sector") or "").strip().lower()
                                if alt_sec and alt_sec not in held_sectors:
                                    pick_idx = idx_alt
                                    logger.info(
                                        f"[{cfg.portfolio_id}] 🌐 [SECTOR DIVERSIFICATION] Promoting {alt_c['ticker']} "
                                        f"(score={alt_c['score']:.2f}, sector={alt_sec}) over {valid_candidates[0]['ticker']} "
                                        f"(score={top_s:.2f}, already-held sector={top_sec}) within 5.0 pt tie band."
                                    )
                                    break

                    cand = valid_candidates.pop(pick_idx)
                    ticker = cand["ticker"]
                    cand_price = cand["cand_price"]
                    ticker_curr = cand["ticker_curr"]
                    fx_to_acc = cand["fx_to_acc"]
                    fx_acc_to_local = cand["fx_acc_to_local"]
                    max_adv_allowed = cand["max_adv_allowed"]

                    full_slot_local = target_alloc_acc * fx_acc_to_local
                    target_allocation_local = eff_allocation_acc * fx_acc_to_local
                    min_fee_local = MIN_BROKER_FEE * fx_acc_to_local

                    if max_adv_allowed <= 0 or max_adv_allowed < (full_slot_local * 0.75):
                        continue

                    if target_allocation_local > max_adv_allowed:
                        target_allocation_local = max_adv_allowed

                    if target_allocation_local < (min_fee_local + (10.0 * fx_acc_to_local)):
                        continue

                    investable_cash_local = target_allocation_local - min_fee_local
                    if investable_cash_local <= 0:
                        continue

                    shares_to_buy = math.floor(investable_cash_local / cand_price)
                    if shares_to_buy <= 0:
                        continue

                    actual_gross_buy = shares_to_buy * cand_price
                    min_fee_acc = get_broker_min_fee_acc(ticker)
                    min_fee_local = min_fee_acc * fx_acc_to_local
                    actual_fee = calculate_transaction_fee(actual_gross_buy, min_fee=min_fee_local)
                    est_fx_fee_eur = calculate_fx_fee(actual_gross_buy * fx_to_acc, ticker_curr, portfolio.currency)
                    broker_fee_eur = round(actual_fee * fx_to_acc, 2)

                    total_cost_acc = (actual_gross_buy + actual_fee) * fx_to_acc + est_fx_fee_eur
                    total_cost_local = actual_gross_buy + actual_fee + (est_fx_fee_eur * fx_acc_to_local)

                    while total_cost_acc > available_cash and shares_to_buy > 1:
                        shares_to_buy -= 1
                        actual_gross_buy = shares_to_buy * cand_price
                        actual_fee = calculate_transaction_fee(actual_gross_buy, min_fee=min_fee_local)
                        est_fx_fee_eur = calculate_fx_fee(actual_gross_buy * fx_to_acc, ticker_curr, portfolio.currency)
                        broker_fee_eur = round(actual_fee * fx_to_acc, 2)
                        total_cost_acc = (actual_gross_buy + actual_fee) * fx_to_acc + est_fx_fee_eur
                        total_cost_local = actual_gross_buy + actual_fee + (est_fx_fee_eur * fx_acc_to_local)

                    if total_cost_acc > available_cash or shares_to_buy <= 0:
                        continue

                    # Limit price calculation (Prev Close + 0.2%)
                    limit_buf = getattr(cfg, "limit_buffer_pct", 0.002) or 0.002
                    target_limit = round(cand_price * (1.0 + limit_buf), 4)

                    portfolio.cash_balance -= total_cost_acc
                    available_cash -= total_cost_acc

                    pos_audit_flags = list(cand.get("audit_flags") or [])
                    pos_audit_warning = cand.get("audit_warning")
                    if "satellite" in sub_name.lower():
                        if (
                            cand.get("manual_review_required")
                            or (cand.get("entry_hard_facts") or {}).get("manual_review_required")
                            or (cand.get("entry_hard_facts") or {}).get("catalyst_source") == "API_DOWN"
                            or (cand.get("hard_facts") or {}).get("catalyst_source") == "API_DOWN"
                        ):
                            if "MANUAL_REVIEW_API_DOWN" not in pos_audit_flags:
                                pos_audit_flags.append("MANUAL_REVIEW_API_DOWN")
                            if not pos_audit_warning or "LLM API" in pos_audit_warning:
                                pos_audit_warning = "⚠️ HUOM: Vaatii manuaalisen tarkistuksen - LLM API alhaalla (Satelliittiehdokas siirretty manuaaliseen tarkistukseen)"

                    new_pos = {
                        "Ticker": ticker,
                        "Buy Date": today.strftime("%Y-%m-%d"),
                        "Buy Price": cand_price,
                        "Shares": shares_to_buy,
                        "Capital Invested": round(total_cost_local, 2),
                        "Strategy": "Hybrid Core-Satellite",
                        "Sub_Strategy": sub_name,
                        "Universe_Filter": u_filter,
                        "Currency": ticker_curr,
                        "Peak Price": cand_price,
                        "highest_close": cand_price,
                        "Highest Close": cand_price,
                        "stop_threshold": round(cand_price * 0.85, 4),
                        "Order Type": "LIMIT",
                        "Limit Price": target_limit,
                        "Time In Force": getattr(cfg, "time_in_force", "FOK_15MIN"),
                        "Candidate_Score": round(cand["candidate_score"], 2),
                        "Entry_Hard_Facts": cand["entry_hard_facts"],
                        "Entry_FX_Rate": round(fx_to_acc, 6),
                        "Estimated_FX_Fee_EUR": est_fx_fee_eur,
                        "Broker_Fee_EUR": broker_fee_eur,
                        "Total_Cost_EUR": round(total_cost_acc, 4),
                        "Execution_Verified": False,
                        "Audit_Flags": pos_audit_flags,
                        "Audit_Warning": pos_audit_warning,
                    }
                    portfolio.positions.append(new_pos)
                    positions_by_sub[sub_name].append(new_pos)
                    held_tickers.add(ticker)
                    selected_in_sub.append(ticker)
                    new_buys += 1

                    logger.info(
                        f"🎯 [{cfg.portfolio_id} BUY] [{sub_name}] {ticker} (Filter: {u_filter}, Score: {cand['candidate_score']:.1f}) | "
                        f"Bought {shares_to_buy} shares @ {cand_price:.2f} {ticker_curr} | "
                        f"Cost: {total_cost_local:,.2f} {ticker_curr} ({total_cost_acc:,.2f} {portfolio.currency}) | "
                        f"Remaining Cash: {portfolio.cash_balance:,.2f} {portfolio.currency}"
                    )

                    if run_trades is not None:
                        run_trades.append({
                            "portfolio_id": cfg.portfolio_id,
                            "action": "BUY",
                            "ticker": ticker,
                            "details": {
                                "strategy": "Hybrid Core-Satellite",
                                "sub_strategy": sub_name,
                                "universe_filter": u_filter,
                                "candidate_score": round(cand["candidate_score"], 2),
                                "shares": shares_to_buy,
                                "buy_price": f"{cand_price:.2f} {ticker_curr}",
                                "total_cost": f"{total_cost_local:,.2f} {ticker_curr} ({total_cost_acc:,.2f} {portfolio.currency})",
                                "remaining_cash": f"{portfolio.cash_balance:,.2f} {portfolio.currency}",
                                "audit_flags": pos_audit_flags,
                                "audit_warning": pos_audit_warning,
                            },
                        })

            # Record Top 5 candidates ranking for this sub-strategy
            top5_records = []
            for rank_idx, c_item in enumerate(top_5_snapshot, start=1):
                c_ticker = c_item["ticker"]
                is_sel = c_ticker in selected_in_sub
                if is_sel:
                    sel_status = "SELECTED_BUY"
                elif sub_block_reason:
                    sel_status = sub_block_reason
                elif selected_in_sub:
                    sel_status = "RUNNER_UP_SLOT_FILLED_OR_STAGGERED_LIMIT"
                else:
                    sel_status = "NOT_SELECTED"
                top5_records.append({
                    "rank": rank_idx,
                    "ticker": c_ticker,
                    "candidate_score": round(c_item["candidate_score"], 2),
                    "price": round(c_item["cand_price"], 4),
                    "currency": c_item["ticker_curr"],
                    "hard_facts": c_item["entry_hard_facts"],
                    "selected": is_sel,
                    "selection_status": sel_status,
                    "manual_review_required": bool(
                        c_item.get("manual_review_required")
                        or (c_item.get("entry_hard_facts") or {}).get("manual_review_required")
                        or (c_item.get("hard_facts") or {}).get("manual_review_required")
                    ),
                    "catalyst_source": (
                        (c_item.get("entry_hard_facts") or {}).get("catalyst_source")
                        or (c_item.get("hard_facts") or {}).get("catalyst_source")
                        or c_item.get("catalyst_source")
                    ),
                })

            portfolio.last_candidates_ranking[sub_name] = {
                "universe_filter": u_filter,
                "slots_held": len(positions_by_sub.get(sub_name, [])),
                "slots_total": sub_slots,
                "selected_tickers": selected_in_sub,
                "status": "SELECTED_BUY" if selected_in_sub else (sub_block_reason or ("NO_ELIGIBLE_CANDIDATES" if not top5_records else "SKIPPED")),
                "top_5_candidates": top5_records,
            }

        if new_buys > 0:
            portfolio.save_state()

        return new_buys

    def _resolve_effective_regime_buffer(
        self,
        portfolio: PortfolioInstance,
        baseline_equity: float,
    ) -> Tuple[bool, float, float, Optional[str]]:
        """
        Determines whether market regime cash buffer is active and computes the effective
        buffer percentage and required cash reserve in EUR.

        Includes Early Bottom / Rebound Detection so the bot does not wait 3-5 weeks for
        lagging SMA50 + Vol<20% after a market bottom:
          1. Global Benchmark Early Rebound (`is_early_rebound`: Price >= SMA10, 5d return >= +1.5%, bounce from 20d low >= +3.0%, or Price >= SMA20 & 5d >= +1.0%).
          2. Nordic Regional Turn (`^OMXSPI` / `^OMXH25` in `is_early_rebound` or `BULL / RISK_ON` with positive 5d momentum) for Nordic/P13 portfolios.
        When an early rebound is detected during a CHOPPY/BEAR regime, the required cash buffer
        steps down from 40% (3,160 EUR) to 15% (1,185 EUR), immediately unlocking P13's 3rd Core
        compounder slot (2,215 EUR) near the bottom while retaining a 15% safety reserve until full Bull regime.
        """
        cfg = portfolio.config
        regime_data = getattr(self.market_engine, "market_regime", {}) or {}
        regime_str = str(regime_data.get("regime", "")).upper()
        last_px = float(regime_data.get("last_price", 0.0) or 0.0)
        sma_50 = float(regime_data.get("sma_50", 0.0) or 0.0)
        is_below_sma50 = (last_px > 0 and sma_50 > 0 and last_px < sma_50)
        is_choppy_or_bear = ("CHOPPY" in regime_str or "BEAR" in regime_str or is_below_sma50)

        if not is_choppy_or_bear:
            return False, 0.0, 0.0, None

        base_buffer_pct = float(getattr(cfg, "market_regime_cash_buffer_pct", 0.40) or 0.40)
        rebound_reason: Optional[str] = None

        if bool(regime_data.get("is_early_rebound", False)):
            rebound_reason = "GLOBAL_BENCHMARK_EARLY_REBOUND"
        else:
            regional_regimes = regime_data.get("regional_regimes") or {}
            is_nordic_portfolio = (
                cfg.portfolio_id in ("P13_Live_Candidate", "P5_Nordic_Only")
                or bool(cfg.sub_strategies)
                or (getattr(cfg, "regions", None) and set(cfg.regions) <= {"FI", "SE"})
            )
            if is_nordic_portfolio and isinstance(regional_regimes, dict):
                for reg_key in ("SE", "FI"):
                    r_info = regional_regimes.get(reg_key)
                    if not isinstance(r_info, dict):
                        continue
                    r_rebound = bool(r_info.get("is_early_rebound", False))
                    r_bull = "BULL" in str(r_info.get("regime", "")).upper()
                    r_ret5 = r_info.get("ret_5d_pct")
                    if r_rebound:
                        rebound_reason = f"NORDIC_EARLY_REBOUND_{reg_key}"
                        break
                    if r_bull and r_ret5 is not None and float(r_ret5) >= 0.0:
                        rebound_reason = f"NORDIC_BULL_UPTREND_{reg_key}"
                        break

        if rebound_reason:
            eff_buffer_pct = min(base_buffer_pct, 0.15)
            logger.info(
                f"[{cfg.portfolio_id}] 🚀 Early Rebound / Bottom Turn detected ({rebound_reason})! "
                f"Stepping regime cash buffer down from {base_buffer_pct*100:.0f}% to {eff_buffer_pct*100:.0f}% "
                f"({baseline_equity * eff_buffer_pct:,.2f} EUR) to allow bottom-turn entry."
            )
        else:
            eff_buffer_pct = base_buffer_pct

        min_required_cash = baseline_equity * eff_buffer_pct
        return True, eff_buffer_pct, min_required_cash, rebound_reason

    def execute_phase2_screening(self, portfolio: PortfolioInstance, run_trades: Optional[List[Dict[str, Any]]] = None) -> int:
        """
        Phase 2: Screening & Sizing for a specific portfolio based on its parameters.
        Returns count of new positions opened.
        """
        cfg = portfolio.config
        portfolio.last_screening_block_reason = None
        portfolio.last_candidates_ranking = {}

        # Market Regime Cash Buffer (Task 3: Enforce max 60% investment / min 40% cash in CHOPPY/BEAR market,
        # stepped down to 15% when Early Rebound / Bottom Turn is detected)
        regime_data = getattr(self.market_engine, "market_regime", {}) or {}
        regime_str = str(regime_data.get("regime", "")).upper()
        last_px = float(regime_data.get("last_price", 0.0) or 0.0)
        sma_50 = float(regime_data.get("sma_50", 0.0) or 0.0)
        is_below_sma50 = (last_px > 0 and sma_50 > 0 and last_px < sma_50)

        # TASK-14: Compute dynamic cash buffer from current total equity (with start_cash floor)
        cur_stock_val = self.calculate_stock_value_eur(portfolio)
        cur_total_equity = portfolio.cash_balance + cur_stock_val
        baseline_equity = max(float(cfg.start_cash), cur_total_equity)
        is_choppy_or_bear, buffer_pct, min_required_cash, rebound_reason = self._resolve_effective_regime_buffer(
            portfolio, baseline_equity
        )

        # Portfolio Max Drawdown alert & TASK-14 Emergency Risk-Off Mode with Hysteresis (-15% trigger, -8% recovery)
        peak_eq = getattr(portfolio, "peak_equity_eur", None)
        if peak_eq is None:
            peak_eq = cur_total_equity
        else:
            peak_eq = max(float(peak_eq), cur_total_equity)
        portfolio.peak_equity_eur = peak_eq
        port_dd_pct = 0.0
        dd_alert = getattr(cfg, "portfolio_max_drawdown_alert_pct", -15.0) or -15.0
        recovery_pct = getattr(cfg, "risk_off_recovery_pct", -8.0) or -8.0
        if peak_eq > 0:
            port_dd_pct = ((cur_total_equity - peak_eq) / peak_eq) * 100.0
            if port_dd_pct <= dd_alert:
                portfolio.risk_off_mode = True
                logger.warning(
                    f"🚨 [{cfg.portfolio_id}] PORTFOLIO DRAWDOWN ALERT: Current equity {cur_total_equity:.2f}€ is {port_dd_pct:.1f}% below peak {peak_eq:.2f}€ (Alert threshold: {dd_alert:.1f}%). "
                    f"Enforcing EMERGENCY RISK-OFF: New buys halted and cash buffer elevated to 60%."
                )
            elif getattr(portfolio, "risk_off_mode", False) and port_dd_pct >= recovery_pct:
                portfolio.risk_off_mode = False
                logger.info(
                    f"✅ [{cfg.portfolio_id}] Drawdown recovered to {port_dd_pct:.1f}% (>= {recovery_pct:.1f}% hysteresis threshold). Exiting RISK-OFF mode."
                )

        held_tickers = {p["Ticker"] for p in portfolio.positions}
        today = datetime.now(timezone.utc).date()

        # Cooldown guard from closed trades
        cooldown_tickers: Dict[str, Any] = {}
        for trade in portfolio.load_trade_history():
            t_sym = (trade.get("Ticker") or "").strip().upper()
            s_date_str = trade.get("Sell Date")
            if t_sym and s_date_str:
                try:
                    s_dt = datetime.strptime(str(s_date_str)[:10], "%Y-%m-%d").date()
                    if t_sym not in cooldown_tickers or s_dt > cooldown_tickers[t_sym]:
                        cooldown_tickers[t_sym] = s_dt
                except Exception:
                    pass

        if getattr(portfolio, "risk_off_mode", False):
            buffer_pct = 0.60
            min_required_cash = baseline_equity * buffer_pct
            portfolio.last_screening_block_reason = "BLOCKED_BY_DRAWDOWN_RISK_OFF"
            logger.info(
                f"[{cfg.portfolio_id}] 🛑 Emergency Risk-Off active (Drawdown {port_dd_pct:.1f}% <= {getattr(cfg, 'portfolio_max_drawdown_alert_pct', -15.0):.1f}%). "
                f"Halting all new buys and locking 60% cash buffer ({min_required_cash:,.2f} EUR)."
            )
            if cfg.sub_strategies:
                self.execute_phase2_sub_strategies_screening(
                    portfolio=portfolio,
                    run_trades=run_trades,
                    available_cash=0.0,
                    held_tickers=held_tickers,
                    cooldown_tickers=cooldown_tickers,
                    today=today,
                    max_buys_allowed=0,
                )
            return 0

        open_count = len(portfolio.active_positions())
        if open_count >= cfg.slots:
            if open_count > cfg.slots:
                logger.info(
                    f"[{cfg.portfolio_id}] ⏳ Transition limit active: open positions ({open_count}) exceed new target slots ({cfg.slots}). "
                    f"Gracefully retaining existing {open_count} positions with active SELL stops; no new BUY orders permitted until count naturally drops below {cfg.slots}."
                )
            else:
                logger.info(f"[{cfg.portfolio_id}] Max slots full ({open_count}/{cfg.slots}). Skipping new buys.")
            portfolio.last_screening_block_reason = "PORTFOLIO_SLOTS_FULL"
            if cfg.sub_strategies:
                self.execute_phase2_sub_strategies_screening(
                    portfolio=portfolio,
                    run_trades=run_trades,
                    available_cash=0.0,
                    held_tickers=held_tickers,
                    cooldown_tickers=cooldown_tickers,
                    today=today,
                    max_buys_allowed=0,
                )
            return 0

        if is_choppy_or_bear and portfolio.cash_balance < min_required_cash:
            buffer_pct = getattr(cfg, "market_regime_cash_buffer_pct", 0.40) or 0.40
            logger.info(
                f"[{cfg.portfolio_id}] 🛡️ Market Regime Filter ACTIVE (Regime: {regime_str or 'CHOPPY'}, IWC < SMA50={is_below_sma50}). "
                f"Current cash ({portfolio.cash_balance:,.2f} EUR) < required cash reserve ({min_required_cash:,.2f} EUR / {buffer_pct*100:.0f}%). "
                f"Halting new BUY orders to enforce max {100-buffer_pct*100:.0f}% investment limit."
            )
            portfolio.last_screening_block_reason = "BLOCKED_BY_REGIME_CASH_BUFFER"
            if cfg.sub_strategies:
                self.execute_phase2_sub_strategies_screening(
                    portfolio=portfolio,
                    run_trades=run_trades,
                    available_cash=0.0,
                    held_tickers=held_tickers,
                    cooldown_tickers=cooldown_tickers,
                    today=today,
                    max_buys_allowed=0,
                )
            return 0

        target_allocation_acc = cfg.slot_size if (cfg.slot_size and cfg.slot_size > 0) else (cfg.start_cash / cfg.slots)
        available_cash = portfolio.cash_balance - min_required_cash
        if available_cash < (MIN_BROKER_FEE + 10.0):
            logger.info(f"[{cfg.portfolio_id}] Available investable cash above regime buffer depleted ({available_cash:.2f}€). Skipping new buys.")
            portfolio.last_screening_block_reason = "INSUFFICIENT_CASH"
            if cfg.sub_strategies:
                self.execute_phase2_sub_strategies_screening(
                    portfolio=portfolio,
                    run_trades=run_trades,
                    available_cash=available_cash,
                    held_tickers=held_tickers,
                    cooldown_tickers=cooldown_tickers,
                    today=today,
                    max_buys_allowed=0,
                )
            return 0

        new_buys = 0
        max_buys_allowed = self._get_allowed_new_buys_this_cycle(portfolio, today)
        if max_buys_allowed <= 0:
            portfolio.last_screening_block_reason = "STAGGERED_ENTRY_GUARD"
            if cfg.sub_strategies:
                self.execute_phase2_sub_strategies_screening(
                    portfolio=portfolio,
                    run_trades=run_trades,
                    available_cash=available_cash,
                    held_tickers=held_tickers,
                    cooldown_tickers=cooldown_tickers,
                    today=today,
                    max_buys_allowed=0,
                )
            return 0

        # Dedicated execution branch for composite portfolios with sub_strategies (e.g. P13_Live_Candidate)
        if cfg.sub_strategies:
            return self.execute_phase2_sub_strategies_screening(
                portfolio=portfolio,
                run_trades=run_trades,
                available_cash=available_cash,
                held_tickers=held_tickers,
                cooldown_tickers=cooldown_tickers,
                today=today,
                max_buys_allowed=max_buys_allowed,
            )

        # Dedicated execution branch for P11 Meta_Consensus strategy
        if cfg.strategy == "Meta_Consensus":
            try:
                df_conv = calculate_top_picks_conviction(portfolio.portfolio_dir)
            except Exception as e:
                logger.error(f"[{cfg.portfolio_id}] Failed to calculate conviction: {e}")
                df_conv = pd.DataFrame()

            if df_conv.empty:
                logger.info(f"[{cfg.portfolio_id}] No consensus conviction candidates available.")
                return 0

            min_score = cfg.min_conviction_score if cfg.min_conviction_score is not None else 8

            for _, row in df_conv.iterrows():
                if open_count + new_buys >= cfg.slots or new_buys >= max_buys_allowed:
                    break

                ticker = str(row["Ticker"]).strip().upper()
                if ticker in held_tickers:
                    continue

                # Anti-Whipsaw Cooldown
                if ticker in cooldown_tickers:
                    days_since_exit = (today - cooldown_tickers[ticker]).days
                    if days_since_exit < REENTRY_COOLDOWN_DAYS:
                        continue

                # Conviction Score check (e.g. >= 8)
                score = int(row.get("Conviction Score (0-14)", 0))
                if score < min_score:
                    continue

                # Required tags check: Must have Institutional + (Deep Value OR Quality Growth)
                tags_str = str(row.get("Premium Tags (e.g., Institutional, Deep Value)", ""))
                tags_lower = tags_str.lower()
                has_inst = "institutional" in tags_lower
                has_dv = "deep value" in tags_lower
                has_qg = "quality growth" in tags_lower

                if not (has_inst and (has_dv or has_qg)):
                    continue

                if cfg.required_tags:
                    if not all(rt.lower() in tags_lower for rt in cfg.required_tags):
                        continue

                meta = self.market_engine.universe_metadata.get(ticker, {})

                # Region filter
                market = meta.get("market", "")
                if cfg.regions and market and market not in cfg.regions:
                    continue

                # ADV check
                adv_local = meta.get("adv_20d_local", 0.0)
                adv_usd = meta.get("adv_20d_usd", 0.0)
                if cfg.min_adv > 0 and (adv_usd > 0 or adv_local > 0):
                    if adv_usd < cfg.min_adv and adv_local < cfg.min_adv:
                        continue

                # -----------------------------------------------------------------
                # Global NLP Safety Guard: Block if active NLP status is REJECT
                # -----------------------------------------------------------------
                news_verdict, news_reason = self.market_engine.get_ticker_nlp_status(ticker)
                if news_verdict == "REJECT":
                    logger.warning(
                        f"🚨 [{cfg.portfolio_id} BUY BLOCKED] {ticker} has high conviction "
                        f"(Score {score}) but an active NLP REJECT status: {news_reason}"
                    )
                    continue

                cand_price = self.market_engine.prices_cache.get(ticker, meta.get("current_price", 0.0))
                if not cand_price or cand_price <= 0:
                    cand_price = self.market_engine._fetch_live_price(ticker)
                if not cand_price or cand_price <= 0:
                    continue

                hard_facts = self.market_engine.hard_facts_cache.get(ticker, {})
                financials_payload = {
                    "revenue_growth_yoy": hard_facts.get("revenue_growth_yoy_pct"),
                    "cash_runway_months": hard_facts.get("cash_runway_months"),
                    "operating_cash_flow": hard_facts.get("operating_cash_flow_ttm"),
                }
                exit_act, _ = evaluate_position(
                    position={"buy_price": cand_price, "ticker": ticker, "buy_date": today.strftime("%Y-%m-%d")},
                    current_price=cand_price,
                    latest_news_judgment=news_verdict,
                    latest_financials=financials_payload,
                    dead_money_days=cfg.dead_money_days,
                )
                if exit_act == "SELL":
                    continue

                # Position sizing (slot_size or start_cash/slots)
                eff_allocation_acc = min(target_allocation_acc, available_cash)
                ticker_curr = meta.get("currency", get_ticker_currency(ticker))
                fx_to_acc = get_fx_to_account(ticker_curr, portfolio.currency, self.market_engine.fx_rates)
                fx_acc_to_local = 1.0 / fx_to_acc if fx_to_acc > 0 else 1.0

                target_allocation_local = eff_allocation_acc * fx_acc_to_local
                min_fee_local = MIN_BROKER_FEE * fx_acc_to_local

                max_adv_allowed = adv_local * MAX_ADV_ALLOCATION_PCT if adv_local > 0 else 0.0
                if max_adv_allowed > 0 and target_allocation_local > max_adv_allowed:
                    target_allocation_local = max_adv_allowed

                if target_allocation_local < (min_fee_local + (10.0 * fx_acc_to_local)):
                    continue

                investable_cash_local = target_allocation_local - min_fee_local
                if investable_cash_local <= 0:
                    continue

                shares_to_buy = math.floor(investable_cash_local / cand_price)
                if shares_to_buy <= 0:
                    continue

                actual_gross_buy = shares_to_buy * cand_price
                actual_fee = calculate_transaction_fee(actual_gross_buy, min_fee=min_fee_local)
                total_cost_local = actual_gross_buy + actual_fee
                total_cost_acc = total_cost_local * fx_to_acc

                if total_cost_acc > available_cash:
                    continue

                portfolio.cash_balance -= total_cost_acc
                available_cash -= total_cost_acc
                limit_buf = getattr(cfg, "limit_buffer_pct", 0.002) or 0.002
                target_limit = round(cand_price * (1.0 + limit_buf), 4)
                new_pos = {
                    "Ticker": ticker,
                    "Buy Date": today.strftime("%Y-%m-%d"),
                    "Buy Price": cand_price,
                    "Shares": shares_to_buy,
                    "Capital Invested": round(total_cost_local, 2),
                    "Strategy": cfg.strategy,
                    "Currency": ticker_curr,
                    "Order Type": "LIMIT",
                    "Limit Price": target_limit,
                    "Time In Force": getattr(cfg, "time_in_force", "FOK_15MIN"),
                }
                portfolio.positions.append(new_pos)
                held_tickers.add(ticker)
                new_buys += 1

                logger.info(
                    f"⭐ [{cfg.portfolio_id} BUY] {ticker} ({cfg.strategy}, Score: {score}) | "
                    f"Bought {shares_to_buy} shares @ {cand_price:.2f} {ticker_curr} | "
                    f"Cost: {total_cost_local:,.2f} {ticker_curr} ({total_cost_acc:,.2f} {portfolio.currency}) | "
                    f"Remaining Cash: {portfolio.cash_balance:,.2f} {portfolio.currency}"
                )

                if run_trades is not None:
                    run_trades.append({
                        "portfolio_id": cfg.portfolio_id,
                        "action": "BUY",
                        "ticker": ticker,
                        "details": {
                            "strategy": cfg.strategy,
                            "conviction_score": score,
                            "shares": shares_to_buy,
                            "buy_price": f"{cand_price:.2f} {ticker_curr}",
                            "total_cost": f"{total_cost_local:,.2f} {ticker_curr} ({total_cost_acc:,.2f} {portfolio.currency})",
                            "remaining_cash": f"{portfolio.cash_balance:,.2f} {portfolio.currency}",
                        },
                    })

            if new_buys > 0:
                portfolio.save_state()

            return new_buys

        # Dedicated execution branch for P12 Momentum_Breakout strategy
        if cfg.strategy == "Momentum_Breakout":
            breakout_candidates = []
            for ticker, meta in self.market_engine.universe_metadata.items():
                if ticker in held_tickers:
                    continue

                # Region filter
                market = meta.get("market", "")
                if cfg.regions and market and market not in cfg.regions:
                    continue

                # Micro-cap ceiling guard (shared universe may include Nordic Mid-Caps up to 2,000M EUR for P13)
                mcap_usd = float(meta.get("market_cap_usd", 0.0) or 0.0)
                if mcap_usd > 350_000_000.0:
                    continue

                # Anti-whipsaw cooldown
                if ticker in cooldown_tickers:
                    days_since_exit = (today - cooldown_tickers[ticker]).days
                    if days_since_exit < REENTRY_COOLDOWN_DAYS:
                        continue

                # ADV baseline check (P12 enforces minimum 500,000 USD/EUR liquidity protection)
                adv_local = meta.get("adv_20d_local", 0.0)
                adv_usd = meta.get("adv_20d_usd", 0.0)
                min_adv_threshold = float(cfg.min_adv if cfg.min_adv is not None else 500000.0)
                adv_curr = adv_local if adv_local > 0 else adv_usd
                if adv_curr < min_adv_threshold:
                    continue

                # NLP clean guard: Must NOT have an active NLP REJECT
                if cfg.require_nlp_clean:
                    news_verdict, news_reason = self.market_engine.get_ticker_nlp_status(ticker)
                    if news_verdict == "REJECT":
                        continue
                    # Extra protection for momentum breakouts: reject reverse splits and dilutive consolidation warnings
                    split_patterns = ["reverse split", "omvänd split", "käänteinen split", "share consolidation", "sammanläggning"]
                    if any(sp in (news_reason or "").lower() for sp in split_patterns):
                        logger.info(f"[{cfg.portfolio_id}] 🛡️ Skipping {ticker}: Reverse split / consolidation news detected ({news_reason}).")
                        continue

                # Retrieve momentum metrics from cache or live query
                mom = self.market_engine.momentum_cache.get(ticker)
                if not mom:
                    cand_px = self.market_engine.prices_cache.get(ticker, 0.0)
                    if not cand_px or cand_px <= 0:
                        cand_px = self.market_engine._fetch_live_price(ticker)
                    mom = self.market_engine.momentum_cache.get(ticker, {})

                cand_price = mom.get("price") or self.market_engine.prices_cache.get(ticker, meta.get("current_price", 0.0))
                if not cand_price or cand_price <= 0:
                    continue

                day_change_pct = float(mom.get("day_change_pct", 0.0) or 0.0)
                day_volume_shares = float(mom.get("day_volume", 0.0) or 0.0)
                runup_3d_pct = float(mom.get("runup_3d_pct", 0.0) or 0.0)
                rsi_14 = float(mom.get("rsi_14", 50.0) or 50.0)

                # Sanity guard: reject unadjusted glitch jumps exceeding +300% on a single day
                if day_change_pct > 300.0:
                    logger.warning(f"[{cfg.portfolio_id}] ⚠️ Skipping {ticker}: Suspicious parabolic spike (+{day_change_pct:.1f}%), likely split glitch.")
                    continue

                # Task 1: Exhaustion Filter (max 3-day runup, default +40%)
                max_runup = cfg.max_3d_runup_pct * 100.0 if (cfg.max_3d_runup_pct and cfg.max_3d_runup_pct <= 1.0) else (cfg.max_3d_runup_pct or 40.0)
                if runup_3d_pct > max_runup:
                    logger.info(f"[{cfg.portfolio_id}] 🛑 Exhaustion filter: Skipping {ticker} (3-day runup +{runup_3d_pct:.1f}% > +{max_runup:.1f}%).")
                    continue

                # Task 1: Overbought Filter (max RSI14, default 80.0)
                if cfg.max_rsi_14 is not None and rsi_14 > cfg.max_rsi_14:
                    logger.info(f"[{cfg.portfolio_id}] 🛑 Overbought filter: Skipping {ticker} (RSI14 {rsi_14:.1f} > {cfg.max_rsi_14:.1f}).")
                    continue

                # Volume surge multiplier: current volume in local currency vs 20d ADV
                day_volume_curr = day_volume_shares * cand_price
                adv_curr = adv_local if adv_local > 0 else adv_usd
                vol_surge = (day_volume_curr / adv_curr) if adv_curr > 0 else 0.0

                # Check breakout criteria:
                # 1. Price change >= min_price_change_pct (default +2.0%)
                # 2. Volume surge >= volume_surge_multiplier (default 3.0x ADV)
                if day_change_pct >= cfg.min_price_change_pct and vol_surge >= cfg.volume_surge_multiplier:
                    breakout_candidates.append({
                        "ticker": ticker,
                        "cand_price": cand_price,
                        "day_change_pct": day_change_pct,
                        "runup_3d_pct": runup_3d_pct,
                        "rsi_14": rsi_14,
                        "vol_surge": vol_surge,
                        "meta": meta,
                        "mom": mom or {},
                        "score": vol_surge * day_change_pct,
                    })

            # Sort breakout candidates primarily by highest volume surge anomaly (tie-break: day_change_pct)
            breakout_candidates.sort(key=lambda x: (x["vol_surge"], x["day_change_pct"]), reverse=True)

            for cand in breakout_candidates:
                if open_count + new_buys >= cfg.slots or new_buys >= max_buys_allowed:
                    break

                ticker = cand["ticker"]
                cand_price = cand["cand_price"]
                meta = cand["meta"]
                score = cand["score"]
                vol_surge = cand["vol_surge"]
                day_change_pct = cand["day_change_pct"]

                # Smart Routing & Limit Protection (Strict prohibition of Market orders)
                cand_mom = cand.get("mom") or self.market_engine.momentum_cache.get(ticker) or {}
                ref_px = cand_mom.get("vwap") if (cand_mom.get("vwap") and cand_mom.get("vwap") > 0) else (cand_mom.get("last_candle_close") or cand_price)
                limit_buf = getattr(cfg, "limit_buffer_pct", 0.002) or 0.002
                target_limit = round(ref_px * (1.0 + limit_buf), 4)

                if cand_price > target_limit:
                    logger.info(
                        f"🛑 [{cfg.portfolio_id}] Smart Routing Limit: Skipping {ticker} (Market ask {cand_price:.2f} > Limit {target_limit:.2f}, "
                        f"Ref {ref_px:.2f} +{limit_buf*100:.1f}%). Order killed (FOK 15min TTL) to prevent market impact slippage."
                    )
                    continue

                fill_price = min(cand_price, target_limit)

                eff_allocation_acc = min(target_allocation_acc, available_cash)
                ticker_curr = meta.get("currency", get_ticker_currency(ticker))
                fx_to_acc = get_fx_to_account(ticker_curr, portfolio.currency, self.market_engine.fx_rates)
                fx_acc_to_local = 1.0 / fx_to_acc if fx_to_acc > 0 else 1.0

                target_allocation_local = eff_allocation_acc * fx_acc_to_local
                min_fee_acc = get_broker_min_fee_acc(ticker)
                min_fee_local = min_fee_acc * fx_acc_to_local

                if target_allocation_local < (min_fee_local + (10.0 * fx_acc_to_local)):
                    continue

                investable_cash_local = target_allocation_local - min_fee_local
                if investable_cash_local <= 0:
                    continue

                shares_to_buy = math.floor(investable_cash_local / fill_price)
                if shares_to_buy <= 0:
                    continue

                actual_gross_buy = shares_to_buy * fill_price
                actual_fee = calculate_transaction_fee(actual_gross_buy, min_fee=min_fee_local)
                est_fx_fee_eur = calculate_fx_fee(actual_gross_buy * fx_to_acc, ticker_curr, portfolio.currency)
                total_cost_acc = (actual_gross_buy + actual_fee) * fx_to_acc + est_fx_fee_eur
                total_cost_local = actual_gross_buy + actual_fee + (est_fx_fee_eur * fx_acc_to_local)

                if total_cost_acc > available_cash:
                    continue

                portfolio.cash_balance -= total_cost_acc
                available_cash -= total_cost_acc
                new_pos = {
                    "Ticker": ticker,
                    "Buy Date": today.strftime("%Y-%m-%d"),
                    "Buy Price": fill_price,
                    "Shares": shares_to_buy,
                    "Capital Invested": round(total_cost_local, 2),
                    "Strategy": cfg.strategy,
                    "Currency": ticker_curr,
                    "Peak Price": fill_price,
                    "Order Type": "LIMIT",
                    "Limit Price": target_limit,
                    "Time In Force": getattr(cfg, "time_in_force", "FOK_15MIN"),
                }
                portfolio.positions.append(new_pos)
                held_tickers.add(ticker)
                new_buys += 1

                logger.info(
                    f"🚀 [{cfg.portfolio_id} LIMIT BUY] {ticker} (Surge: {vol_surge:.1f}x ADV, +{day_change_pct:.1f}%) | "
                    f"Limit: {target_limit:.2f} | Fill: {fill_price:.2f} {ticker_curr} | "
                    f"Bought {shares_to_buy} shares | Cost: {total_cost_local:,.2f} {ticker_curr} ({total_cost_acc:,.2f} {portfolio.currency}) | "
                    f"Remaining Cash: {portfolio.cash_balance:,.2f} {portfolio.currency}"
                )

                if run_trades is not None:
                    run_trades.append({
                        "portfolio_id": cfg.portfolio_id,
                        "action": "BUY",
                        "ticker": ticker,
                        "details": {
                            "strategy": cfg.strategy,
                            "volume_surge": f"{vol_surge:.1f}x ADV",
                            "day_change": f"+{day_change_pct:.1f}%",
                            "shares": shares_to_buy,
                            "buy_price": f"{cand_price:.2f} {ticker_curr}",
                            "total_cost": f"{total_cost_local:,.2f} {ticker_curr} ({total_cost_acc:,.2f} {portfolio.currency})",
                            "remaining_cash": f"{portfolio.cash_balance:,.2f} {portfolio.currency}",
                        },
                    })

            if new_buys > 0:
                portfolio.save_state()

            return new_buys

        # TASK-08: Sort candidates by news conviction and cash flow instead of CSV row order
        def _get_candidate_rank_key(item):
            t_cand, m_meta = item
            hf_cache = getattr(self.market_engine, "hard_facts_cache", {}) or {}
            fc = hf_cache.get(t_cand) or {}
            nr_cache = getattr(self.market_engine, "news_radar_cache", {}) or {}
            nlp_v, _ = nr_cache.get(t_cand, ("HOLD", ""))
            v_rank = 2 if nlp_v == "STRONG BUY" else (1 if nlp_v in ("HOLD", "WATCH_TURNAROUND") else 0)
            conv = float(m_meta.get("conviction_score") or fc.get("conviction_score") or 0.0)
            fcf = float(fc.get("free_cash_flow") or fc.get("operating_cash_flow_ttm") or 0.0)
            return (v_rank, conv, fcf)

        sorted_candidates = sorted(
            self.market_engine.universe_metadata.items(),
            key=_get_candidate_rank_key,
            reverse=True,
        )
        for ticker, meta in sorted_candidates:
            if open_count + new_buys >= cfg.slots or new_buys >= max_buys_allowed:
                break

            if ticker in held_tickers:
                continue

            # Check geographic region filter
            market = meta.get("market", "")
            if cfg.regions and market not in cfg.regions:
                continue

            # Micro-cap ceiling guard (shared universe may include Nordic Mid-Caps up to 2,000M EUR for P13)
            mcap_usd = float(meta.get("market_cap_usd", 0.0) or 0.0)
            if mcap_usd > 350_000_000.0:
                continue

            # Anti-Whipsaw Cooldown
            if ticker in cooldown_tickers:
                days_since_exit = (today - cooldown_tickers[ticker]).days
                if days_since_exit < REENTRY_COOLDOWN_DAYS:
                    continue

            # Check ADV threshold
            adv_local = meta.get("adv_20d_local", 0.0)
            adv_usd = meta.get("adv_20d_usd", 0.0)
            if adv_usd < cfg.min_adv and adv_local < cfg.min_adv:
                continue

            # Check Strategy profile
            hard_facts = self.market_engine.get_ticker_hard_facts(ticker) if hasattr(self.market_engine, "get_ticker_hard_facts") else getattr(self.market_engine, "hard_facts_cache", {}).get(ticker, {})
            eval_res = getattr(self.market_engine, "eval_profiles_cache", {}).get(ticker, {})

            if cfg.strategy.lower() == "profile a":
                if not eval_res.get("is_profile_a"):
                    continue
            else:
                if not eval_res.get("is_profile_b"):
                    continue

            # Extra filter check (e.g. price_to_cash < 0.5)
            if cfg.extra_filter:
                if "price_to_cash" in cfg.extra_filter:
                    cash_val = hard_facts.get("cash_and_equivalents")
                    mkt_cap = meta.get("market_cap_local") or meta.get("market_cap_usd")
                    if not cash_val or not mkt_cap or cash_val <= 0:
                        continue
                    price_to_cash = mkt_cap / cash_val
                    if "< 0.5" in cfg.extra_filter and price_to_cash >= 0.5:
                        continue

            # Exit criteria pre-validation (ensure entry does not immediately fail exit rules)
            cand_price = None
            if hasattr(self.market_engine, "_fetch_live_price"):
                try:
                    live_px = self.market_engine._fetch_live_price(ticker)
                    if isinstance(live_px, (int, float)) and not isinstance(live_px, bool) and live_px > 0:
                        cand_price = float(live_px)
                except Exception:
                    cand_price = None
            if cand_price is None:
                cached_px = self.market_engine.prices_cache.get(ticker, meta.get("current_price", 0.0))
                if isinstance(cached_px, (int, float)) and not isinstance(cached_px, bool) and cached_px > 0:
                    cand_price = float(cached_px)
            if not cand_price or cand_price <= 0:
                continue
            self.market_engine.prices_cache[ticker] = cand_price

            financials_payload = {
                "revenue_growth_yoy": hard_facts.get("revenue_growth_yoy_pct"),
                "cash_runway_months": hard_facts.get("cash_runway_months"),
                "operating_cash_flow": hard_facts.get("operating_cash_flow_ttm"),
            }
            exit_act, exit_rsn = evaluate_position(
                position={"buy_price": cand_price, "ticker": ticker, "buy_date": today.strftime("%Y-%m-%d")},
                current_price=cand_price,
                latest_news_judgment="HOLD",
                latest_financials=financials_payload,
                dead_money_days=cfg.dead_money_days,
            )
            if exit_act == "SELL":
                continue

            # Stale statement guard (>120 days) with operational freshness tracking
            dq = hard_facts.get("data_quality", {})
            self.market_engine.operational_metrics["freshness_checks_total"] = (
                self.market_engine.operational_metrics.get("freshness_checks_total", 0) + 1
            )
            if dq.get("is_fresh") is False:
                self.market_engine.operational_metrics["freshness_blocks"] = (
                    self.market_engine.operational_metrics.get("freshness_blocks", 0) + 1
                )
                logger.info(
                    f"🚫 [FRESHNESS GUARD] Candidate {ticker} trade blocked due to stale/delayed data (>120d). "
                    f"Total freshness blocks: {self.market_engine.operational_metrics['freshness_blocks']}"
                )
                continue

            # Position sizing
            eff_allocation_acc = min(target_allocation_acc, available_cash)
            ticker_curr = meta.get("currency", get_ticker_currency(ticker))
            fx_to_acc = get_fx_to_account(ticker_curr, portfolio.currency, self.market_engine.fx_rates)
            fx_acc_to_local = 1.0 / fx_to_acc if fx_to_acc > 0 else 1.0

            target_allocation_local = eff_allocation_acc * fx_acc_to_local
            min_fee_acc = get_broker_min_fee_acc(ticker)
            min_fee_local = min_fee_acc * fx_acc_to_local

            # Cap to 10% ADV
            max_adv_allowed = adv_local * MAX_ADV_ALLOCATION_PCT if adv_local > 0 else 0.0
            if max_adv_allowed > 0 and target_allocation_local > max_adv_allowed:
                target_allocation_local = max_adv_allowed

            if target_allocation_local < (min_fee_local + (10.0 * fx_acc_to_local)):
                continue

            investable_cash_local = target_allocation_local - min_fee_local
            if investable_cash_local <= 0:
                continue

            shares_to_buy = math.floor(investable_cash_local / cand_price)
            if shares_to_buy <= 0:
                continue

            actual_gross_buy = shares_to_buy * cand_price
            actual_fee = calculate_transaction_fee(actual_gross_buy, min_fee=min_fee_local)
            est_fx_fee_eur = calculate_fx_fee(actual_gross_buy * fx_to_acc, ticker_curr, portfolio.currency)
            total_cost_acc = (actual_gross_buy + actual_fee) * fx_to_acc + est_fx_fee_eur
            total_cost_local = actual_gross_buy + actual_fee + (est_fx_fee_eur * fx_acc_to_local)

            if total_cost_acc > available_cash:
                continue

            portfolio.cash_balance -= total_cost_acc
            available_cash -= total_cost_acc
            limit_buf = getattr(cfg, "limit_buffer_pct", 0.002) or 0.002
            target_limit = round(cand_price * (1.0 + limit_buf), 4)
            new_pos = {
                "Ticker": ticker,
                "Buy Date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "Buy Price": cand_price,
                "Shares": shares_to_buy,
                "Capital Invested": round(total_cost_local, 2),
                "Strategy": cfg.strategy,
                "Currency": ticker_curr,
                "Order Type": "LIMIT",
                "Limit Price": target_limit,
                "Time In Force": getattr(cfg, "time_in_force", "FOK_15MIN"),
            }
            portfolio.positions.append(new_pos)
            held_tickers.add(ticker)
            new_buys += 1

            logger.info(
                f"🎯 [{cfg.portfolio_id} BUY] {ticker} ({cfg.strategy}) | "
                f"Bought {shares_to_buy} shares @ {cand_price:.2f} {ticker_curr} | "
                f"Cost: {total_cost_local:,.2f} {ticker_curr} ({total_cost_acc:,.2f} {portfolio.currency}) | "
                f"Remaining Cash: {portfolio.cash_balance:,.2f} {portfolio.currency}"
            )

            if run_trades is not None:
                run_trades.append({
                    "portfolio_id": cfg.portfolio_id,
                    "action": "BUY",
                    "ticker": ticker,
                    "details": {
                        "strategy": cfg.strategy,
                        "shares": shares_to_buy,
                        "buy_price": f"{cand_price:.2f} {ticker_curr}",
                        "total_cost": f"{total_cost_local:,.2f} {ticker_curr} ({total_cost_acc:,.2f} {portfolio.currency})",
                        "remaining_cash": f"{portfolio.cash_balance:,.2f} {portfolio.currency}",
                    },
                })

        if new_buys > 0:
            portfolio.save_state()

        return new_buys

    def calculate_stock_value_eur(self, portfolio: PortfolioInstance) -> float:
        """Calculates total market value of portfolio active (non-HODL) open positions converted to EUR."""
        total_eur = 0.0
        for p in portfolio.positions:
            if portfolio.is_hodl_position(p):
                continue
            t = p["Ticker"]
            shares = float(p.get("Shares", 0))
            px = self.market_engine.prices_cache.get(t, float(p.get("Buy Price", 0.0)))
            curr = p.get("Currency", get_ticker_currency(t))
            fx_to_eur = get_fx_to_account(curr, "EUR", self.market_engine.fx_rates)
            total_eur += shares * px * fx_to_eur
        return total_eur

    def _fetch_next_day_ohlc(self, ticker: str, order_date_str: str) -> Optional[Dict[str, float]]:
        """
        Fetches the OHLC bar (Open, Low, High, Close) for the trading session immediately following `order_date_str`.
        Checks `self.market_engine.next_day_ohlc_cache` first (for deterministic testing), then queries `yfinance`.
        """
        ohlc_cache = getattr(self.market_engine, "next_day_ohlc_cache", None)
        if isinstance(ohlc_cache, dict):
            cached = ohlc_cache.get(ticker) or ohlc_cache.get((ticker, order_date_str))
            if isinstance(cached, dict) and all(k in cached for k in ("Open", "Low", "High", "Close")):
                return {
                    "Open": float(cached["Open"]),
                    "Low": float(cached["Low"]),
                    "High": float(cached["High"]),
                    "Close": float(cached["Close"]),
                }

        try:
            order_dt = datetime.strptime(str(order_date_str)[:10], "%Y-%m-%d").date()
        except Exception:
            return None

        try:
            hist = yf.Ticker(ticker).history(period="15d", auto_adjust=False)
            if hist is None or hist.empty:
                return None
            for idx, row in hist.iterrows():
                try:
                    bar_date = idx.date() if hasattr(idx, "date") else datetime.strptime(str(idx)[:10], "%Y-%m-%d").date()
                except Exception:
                    continue
                if bar_date > order_dt:
                    o_px = float(row.get("Open", 0.0) or 0.0)
                    l_px = float(row.get("Low", 0.0) or 0.0)
                    h_px = float(row.get("High", 0.0) or 0.0)
                    c_px = float(row.get("Close", 0.0) or 0.0)
                    if o_px > 0 and l_px > 0 and h_px > 0 and c_px > 0:
                        return {
                            "Open": o_px,
                            "Low": l_px,
                            "High": h_px,
                            "Close": c_px,
                        }
        except Exception as e:
            logger.debug(f"[{ticker}] Could not fetch next-day OHLC after {order_date_str}: {e}")
        return None

    def audit_p13_next_day_executions(self, portfolio: PortfolioInstance, today: Optional[date] = None) -> int:
        """
        Next-Day Limit Fill Audit (`data/portfolios/p13_execution_audit.csv`).
        Evaluates unverified P13 BUY / SELL / PARTIAL_TP limit orders placed on a prior date (T)
        against Day T+1 market Open, Low, High, and Close prices.
        """
        if today is None:
            today = datetime.now(timezone.utc).date()
        today_str = today.strftime("%Y-%m-%d")

        csv_path = portfolio.execution_audit_csv_file
        header = [
            "Date", "Ticker", "Sub_Strategy", "Action", "Paper_Price", "Limit_Price",
            "NextDay_Open", "NextDay_Low", "NextDay_High", "NextDay_Close",
            "Would_Have_Filled", "Realistic_Fill_Price", "Slippage_vs_Paper_Pct",
            "FX_Fee_EUR", "Broker_Fee_EUR",
        ]
        if not csv_path.exists():
            csv_path.parent.mkdir(parents=True, exist_ok=True)
            with open(csv_path, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(header)

        audited_count = 0
        rows_to_append: List[List[Any]] = []
        state_dirty = False
        limit_buf = getattr(portfolio.config, "limit_buffer_pct", 0.002) or 0.002

        # 1. Audit open positions with Execution_Verified == False
        unfilled_positions_to_cancel: List[Dict[str, Any]] = []
        reconcile_fills = bool(getattr(portfolio.config, "reconcile_p13_next_day_fills", False))
        for pos in list(portfolio.positions):
            if portfolio.is_hodl_position(pos):
                continue
            if pos.get("Execution_Verified", True) is not False:
                continue

            order_date_str = str(pos.get("Buy Date") or pos.get("buy_date") or "").strip()[:10]
            if not order_date_str or order_date_str >= today_str:
                continue

            ticker = str(pos.get("Ticker") or pos.get("ticker") or "").strip()
            ohlc = self._fetch_next_day_ohlc(ticker, order_date_str)
            if not ohlc:
                continue

            paper_price = float(pos.get("Buy Price") or pos.get("buy_price") or 0.0)
            limit_price = float(pos.get("Limit Price") or round(paper_price * (1.0 + limit_buf), 4))
            next_open = ohlc["Open"]
            next_low = ohlc["Low"]
            next_high = ohlc["High"]
            next_close = ohlc["Close"]

            if next_low <= limit_price:
                would_have_filled = "FILLED"
                realistic_fill_val = round(min(next_open, limit_price), 4)
                realistic_fill_str: Any = realistic_fill_val
                slippage_pct = round(((realistic_fill_val - paper_price) / paper_price) * 100.0, 4) if paper_price > 0 else 0.0
            else:
                would_have_filled = "UNFILLED_GAP_UP"
                realistic_fill_str = ""
                slippage_pct = round(((next_open - paper_price) / paper_price) * 100.0, 4) if paper_price > 0 else 0.0

            shares = int(float(pos.get("Shares") or pos.get("shares") or 0))
            ticker_curr = str(pos.get("Currency") or get_ticker_currency(ticker))
            fx_to_acc = float(pos.get("Entry_FX_Rate") or get_fx_to_account(ticker_curr, portfolio.currency, self.market_engine.fx_rates))
            fx_acc_to_local = 1.0 / fx_to_acc if fx_to_acc > 0 else 1.0

            fx_fee_eur = pos.get("Estimated_FX_Fee_EUR")
            if fx_fee_eur is None:
                fx_fee_eur = round((shares * paper_price) * fx_to_acc * 0.0025, 2) if ticker_curr.upper() != "EUR" else 0.0

            broker_fee_eur = pos.get("Broker_Fee_EUR")
            if broker_fee_eur is None:
                fee_local = calculate_transaction_fee(shares * paper_price, min_fee=MIN_BROKER_FEE * fx_acc_to_local)
                broker_fee_eur = round(fee_local * fx_to_acc, 2)

            sub_strat = str(pos.get("Sub_Strategy") or pos.get("sub_strategy") or "Hybrid Core-Satellite")

            rows_to_append.append([
                order_date_str,
                ticker,
                sub_strat,
                "BUY",
                round(paper_price, 4),
                round(limit_price, 4),
                round(next_open, 4),
                round(next_low, 4),
                round(next_high, 4),
                round(next_close, 4),
                would_have_filled,
                realistic_fill_str,
                slippage_pct,
                round(float(fx_fee_eur), 2),
                round(float(broker_fee_eur), 2),
            ])

            pos["Execution_Verified"] = True
            pos["Would_Have_Filled"] = would_have_filled
            pos["Realistic_Fill_Price"] = realistic_fill_str if realistic_fill_str != "" else None
            pos["Slippage_vs_Paper_Pct"] = slippage_pct

            if reconcile_fills:
                if would_have_filled == "UNFILLED_GAP_UP":
                    refund_eur = pos.get("Total_Cost_EUR")
                    if refund_eur is None:
                        refund_eur = (shares * paper_price) * fx_to_acc + float(broker_fee_eur) + float(fx_fee_eur)
                    portfolio.cash_balance = round(portfolio.cash_balance + float(refund_eur), 2)
                    pos["Cancelled_Unfilled_Gap_Up"] = True
                    unfilled_positions_to_cancel.append(pos)
                    logger.warning(
                        f"🚫 [{portfolio.config.portfolio_id}] T+1 UNFILLED_GAP_UP on {ticker}: "
                        f"Next-day Low {next_low:.4f} > Limit {limit_price:.4f}. Cancelled ghost buy and refunded {float(refund_eur):.2f} EUR."
                    )
                elif would_have_filled == "FILLED" and isinstance(realistic_fill_str, (int, float)) and abs(float(realistic_fill_str) - paper_price) > 1e-6:
                    fill_px = float(realistic_fill_str)
                    price_diff_eur = (paper_price - fill_px) * shares * fx_to_acc
                    portfolio.cash_balance = round(portfolio.cash_balance + price_diff_eur, 2)
                    pos["Buy Price"] = fill_px
                    pos["Capital Invested"] = round( pos.get("Capital Invested", shares * paper_price) - (paper_price - fill_px) * shares, 2)

            state_dirty = True
            audited_count += 1

        if unfilled_positions_to_cancel:
            portfolio.positions = [p for p in portfolio.positions if p not in unfilled_positions_to_cancel]

        # 2. Audit pending SELL / PARTIAL_TP executions
        remaining_pending: List[Dict[str, Any]] = []
        for aud in portfolio.pending_execution_audits:
            if aud.get("Execution_Verified", False) is True:
                state_dirty = True
                continue
            order_date_str = str(aud.get("Date") or "").strip()[:10]
            if not order_date_str or order_date_str >= today_str:
                remaining_pending.append(aud)
                continue

            ticker = str(aud.get("Ticker") or "").strip()
            ohlc = self._fetch_next_day_ohlc(ticker, order_date_str)
            if not ohlc:
                remaining_pending.append(aud)
                continue

            action_str = str(aud.get("Action") or "SELL").upper()
            paper_price = float(aud.get("Paper_Price") or 0.0)
            limit_price = float(aud.get("Limit_Price") or round(paper_price * (1.0 - limit_buf), 4))
            next_open = ohlc["Open"]
            next_low = ohlc["Low"]
            next_high = ohlc["High"]
            next_close = ohlc["Close"]

            if action_str == "BUY":
                if next_low <= limit_price:
                    would_have_filled = "FILLED"
                    realistic_fill_val = round(min(next_open, limit_price), 4)
                    realistic_fill_str = realistic_fill_val
                    slippage_pct = round(((realistic_fill_val - paper_price) / paper_price) * 100.0, 4) if paper_price > 0 else 0.0
                else:
                    would_have_filled = "UNFILLED_GAP_UP"
                    realistic_fill_str = ""
                    slippage_pct = round(((next_open - paper_price) / paper_price) * 100.0, 4) if paper_price > 0 else 0.0
            else:
                if next_high >= limit_price:
                    would_have_filled = "FILLED"
                    realistic_fill_val = round(max(next_open, limit_price), 4)
                    realistic_fill_str = realistic_fill_val
                    slippage_pct = round(((realistic_fill_val - paper_price) / paper_price) * 100.0, 4) if paper_price > 0 else 0.0
                else:
                    would_have_filled = "UNFILLED_GAP_DOWN"
                    realistic_fill_str = ""
                    slippage_pct = round(((next_open - paper_price) / paper_price) * 100.0, 4) if paper_price > 0 else 0.0

            rows_to_append.append([
                order_date_str,
                ticker,
                str(aud.get("Sub_Strategy") or "Hybrid Core-Satellite"),
                action_str,
                round(paper_price, 4),
                round(limit_price, 4),
                round(next_open, 4),
                round(next_low, 4),
                round(next_high, 4),
                round(next_close, 4),
                would_have_filled,
                realistic_fill_str,
                slippage_pct,
                round(float(aud.get("FX_Fee_EUR") or 0.0), 2),
                round(float(aud.get("Broker_Fee_EUR") or 0.0), 2),
            ])
            state_dirty = True
            audited_count += 1

        portfolio.pending_execution_audits = remaining_pending

        if rows_to_append:
            with open(csv_path, "a", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerows(rows_to_append)

        if state_dirty:
            portfolio.save_state()

        return audited_count

    def record_p13_shadow_audit_log(self, portfolio: PortfolioInstance, today: Optional[date] = None) -> Dict[str, Any]:
        """
        Appends a daily X-Ray JSONL entry to `data/portfolios/p13_shadow_audit_log.jsonl` for P13_Live_Candidate.
        Includes `timestamp`, `regime`, `portfolio_snapshot`, `candidates_ranking` (Top 5 per sub-strategy),
        and `open_positions_health`.
        """
        if today is None:
            today = datetime.now(timezone.utc).date()

        cfg = portfolio.config
        if cfg.sub_strategies:
            self._ensure_sub_strategy_tags(portfolio)
        regime_data = getattr(self.market_engine, "market_regime", {}) or {}
        last_px = float(regime_data.get("last_price", 0.0) or 0.0)
        sma_50 = float(regime_data.get("sma_50", 0.0) or 0.0)

        stock_val_eur = self.calculate_stock_value_eur(portfolio)
        total_p13_equity_eur = portfolio.cash_balance + stock_val_eur
        baseline_equity = max(float(cfg.start_cash), total_p13_equity_eur)
        is_choppy_or_bear, buffer_pct, required_cash_buffer_eur, rebound_reason = self._resolve_effective_regime_buffer(
            portfolio, baseline_equity
        )

        # Ensure candidates_ranking is populated for all 3 sub-strategies
        if not portfolio.last_candidates_ranking and cfg.sub_strategies:
            held_tickers = {p["Ticker"] for p in portfolio.positions}
            self.execute_phase2_sub_strategies_screening(
                portfolio=portfolio,
                run_trades=None,
                available_cash=0.0,
                held_tickers=held_tickers,
                cooldown_tickers={},
                today=today,
                max_buys_allowed=0,
            )

        open_positions_health: List[Dict[str, Any]] = []
        for pos in portfolio.active_positions():
            ticker = str(pos.get("Ticker") or pos.get("ticker") or "")
            buy_price = float(pos.get("Buy Price") or pos.get("buy_price") or 0.0)
            current_price = float(self.market_engine.prices_cache.get(ticker, buy_price) or buy_price)
            cur_peak = float(pos.get("Peak Price") or pos.get("peak_price") or pos.get("highest_price_seen") or max(buy_price, current_price))
            if current_price > cur_peak:
                cur_peak = current_price

            pnl_pct = ((current_price - buy_price) / buy_price * 100.0) if buy_price > 0 else 0.0
            drawdown_from_peak_pct = ((cur_peak - current_price) / cur_peak * 100.0) if cur_peak > 0 else 0.0

            sub_strat = str(pos.get("Sub_Strategy") or pos.get("sub_strategy") or "")
            if pos.get("partial_profit_taken", False):
                trail_stop_px = cur_peak * (1.0 - float(cfg.partial_trailing_stop_pct or 0.15))
                stop_price = max(buy_price, trail_stop_px)
            elif sub_strat == "core_nordic_midcap_quality":
                stop_price = buy_price * (1.0 - 0.15)
            elif sub_strat in ("satellite_us_microcap_growth", "satellite_nordic_microcap_catalyst"):
                stop_price = buy_price * (1.0 - 0.12)
            else:
                stop_price = buy_price * (1.0 - float(cfg.stop_loss_pct or 0.12))

            distance_to_stop_pct = ((current_price - stop_price) / current_price * 100.0) if current_price > 0 else 0.0

            tp_thresh = float(cfg.take_profit_threshold_pct or 0.25)
            tp_price = buy_price * (1.0 + tp_thresh)
            if pos.get("partial_profit_taken", False):
                distance_to_partial_tp_pct = 0.0
            else:
                distance_to_partial_tp_pct = max(0.0, ((tp_price - current_price) / current_price * 100.0)) if current_price > 0 else 0.0

            buy_date_str = str(pos.get("Buy Date") or pos.get("buy_date") or "")[:10]
            try:
                b_date = datetime.strptime(buy_date_str, "%Y-%m-%d").date()
                try:
                    import numpy as np
                    trading_days_held = max(0, int(np.busday_count(b_date, today)))
                except Exception:
                    trading_days_held = max(0, int((today - b_date).days * 5 / 7))
            except Exception:
                trading_days_held = 0

            if ticker in getattr(self.market_engine, "news_radar_cache", {}):
                nlp_status = self.market_engine.news_radar_cache[ticker][0]
            elif hasattr(self.market_engine, "get_ticker_nlp_status"):
                nlp_status = self.market_engine.get_ticker_nlp_status(ticker)[0]
            else:
                nlp_status = "HOLD"

            open_positions_health.append({
                "ticker": ticker,
                "sub_strategy": sub_strat,
                "current_price": round(current_price, 4),
                "pnl_pct": round(pnl_pct, 2),
                "drawdown_from_peak_pct": round(drawdown_from_peak_pct, 2),
                "distance_to_stop_pct": round(distance_to_stop_pct, 2),
                "distance_to_partial_tp_pct": round(distance_to_partial_tp_pct, 2),
                "trading_days_held": trading_days_held,
                "nlp_status": nlp_status,
            })

        audit_entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "regime": {
                "iwc_price": round(last_px, 4),
                "sma_50": round(sma_50, 4),
                "is_choppy_or_bear": bool(is_choppy_or_bear),
                "is_early_rebound": bool(rebound_reason is not None),
                "rebound_unlock_reason": rebound_reason,
                "effective_buffer_pct": round(buffer_pct * 100.0, 1) if is_choppy_or_bear else 0.0,
                "required_cash_buffer_eur": round(required_cash_buffer_eur, 2),
            },
            "portfolio_snapshot": {
                "cash_balance": round(portfolio.cash_balance, 2),
                "non_hodl_stock_value_eur": round(stock_val_eur, 2),
                "total_p13_equity_eur": round(total_p13_equity_eur, 2),
            },
            "candidates_ranking": portfolio.last_candidates_ranking,
            "open_positions_health": open_positions_health,
        }

        log_path = portfolio.shadow_audit_log_file
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(audit_entry, ensure_ascii=False) + "\n")

        return audit_entry

    def run_cycle(self) -> Dict[str, Dict[str, Any]]:
        """Runs a complete walk-forward cycle across all 10 portfolios."""
        self._cycle_running = True
        self._cycle_started_at = datetime.now(timezone.utc)
        try:
            return self._run_cycle_impl()
        finally:
            self._cycle_running = False
            self._cycle_started_at = None

    def _run_cycle_impl(self) -> Dict[str, Dict[str, Any]]:
        """Internal implementation of a complete walk-forward cycle across all portfolios."""
        print("\n" + "=" * 100)
        print(f"🚀 MULTI-PORTFOLIO LIVE WALK-FORWARD ENGINE: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}")
        print("=" * 100)

        # Step 0: Gather union of held tickers and pre-fetch shared market data strictly ONCE
        all_held: Set[str] = set()
        for p in self.portfolios:
            p.reload_if_changed_on_disk()
            for pos in p.positions:
                all_held.add(pos["Ticker"])

        self.market_engine.refresh_data(held_tickers=all_held)

        results: Dict[str, Dict[str, Any]] = {}
        run_trades: List[Dict[str, Any]] = []

        # Step 1: Execute Base Portfolios (P1 through P10) first so their state files and active positions are fully updated
        base_portfolios = [p for p in self.portfolios if p.config.strategy != "Meta_Consensus"]
        meta_portfolios = [p for p in self.portfolios if p.config.strategy == "Meta_Consensus"]

        logger.info(f"Executing Phase A: Base Signal Portfolios ({len(base_portfolios)} portfolios: P1–P10)")
        for p in base_portfolios:
            p.reload_if_changed_on_disk()
            if p.config.portfolio_id == "P13_Live_Candidate" or p.config.sub_strategies:
                self.audit_p13_next_day_executions(p)
            closed = self.execute_phase1_exits(p, run_trades=run_trades)
            opened = self.execute_phase2_screening(p, run_trades=run_trades)
            stock_val_eur = self.calculate_stock_value_eur(p)
            p.record_snapshot(stock_val_eur)
            if p.config.portfolio_id == "P13_Live_Candidate" or p.config.sub_strategies:
                self.record_p13_shadow_audit_log(p)

            total_equity = p.cash_balance + stock_val_eur
            ret_pct = ((total_equity - p.starting_balance) / p.starting_balance) * 100.0 if p.starting_balance > 0 else 0.0

            results[p.config.portfolio_id] = {
                "closed": closed,
                "opened": opened,
                "positions_count": len(p.positions),
                "cash": p.cash_balance,
                "stock_val_eur": stock_val_eur,
                "total_equity": total_equity,
                "return_pct": ret_pct,
            }

        # Step 2: Execute Meta-Portfolios (P11_Meta_Consensus) based on fresh, updated consensus from P1-P10
        if meta_portfolios:
            logger.info(f"Executing Phase B: Meta-Portfolios ({len(meta_portfolios)} portfolios: P11_Meta_Consensus)")
        for p in meta_portfolios:
            p.reload_if_changed_on_disk()
            closed = self.execute_phase1_exits(p, run_trades=run_trades)
            opened = self.execute_phase2_screening(p, run_trades=run_trades)
            stock_val_eur = self.calculate_stock_value_eur(p)
            p.record_snapshot(stock_val_eur)

            total_equity = p.cash_balance + stock_val_eur
            ret_pct = ((total_equity - p.starting_balance) / p.starting_balance) * 100.0 if p.starting_balance > 0 else 0.0

            results[p.config.portfolio_id] = {
                "closed": closed,
                "opened": opened,
                "positions_count": len(p.positions),
                "cash": p.cash_balance,
                "stock_val_eur": stock_val_eur,
                "total_equity": total_equity,
                "return_pct": ret_pct,
            }

        # Send a single consolidated email summary of all executed trades across all portfolios
        if run_trades:
            send_run_summary_email(
                run_trades=run_trades,
                portfolio_results=results,
            )

        # Send dedicated P13 EOD Action List email for manual OST execution
        p13_inst = next((p for p in self.portfolios if p.config.portfolio_id == "P13_Live_Candidate"), None)
        if p13_inst:
            try:
                from email_generator import generate_and_send_p13_eod_action_email
                generate_and_send_p13_eod_action_email(
                    portfolio=p13_inst,
                    daemon=self,
                    run_trades=run_trades,
                )
            except Exception as e:
                logger.warning(f"Could not send P13 EOD action list email: {e}")

        # Consolidated Summary Table
        print("\n" + "-" * 100)
        print(f"{'PORTFOLIO ID':<22} | {'STRATEGY':<12} | {'SLOTS':<6} | {'POS':<5} | {'CASH (€)':<10} | {'EQUITY (€)':<11} | {'RETURN':<8}")
        print("-" * 100)
        for p in self.portfolios:
            r = results[p.config.portfolio_id]
            print(
                f"{p.config.portfolio_id:<22} | "
                f"{p.config.strategy:<12} | "
                f"{p.config.slots:<6} | "
                f"{r['positions_count']:<5} | "
                f"{r['cash']:>10,.2f} | "
                f"{r['total_equity']:>11,.2f} | "
                f"{r['return_pct']:>+7.2f}%"
            )
        print("-" * 100 + "\n")

        # Save and display operational health metrics
        save_operational_metrics(self.market_engine.operational_metrics)
        m = self.market_engine.operational_metrics
        print(f"🏥 [BOT HEALTH] LLM Fallback Rate: {m.get('llm_fallbacks', 0)} / {max(m.get('llm_calls_attempted', 0), 1)} ({m.get('llm_fallback_rate_pct', 0.0):.1f}%) | "
              f"Freshness Blocks: {m.get('freshness_blocks', 0)} / {max(m.get('freshness_checks_total', 0), 1)} ({m.get('freshness_block_rate_pct', 0.0):.1f}%) | "
              f"Status: {m.get('status', 'HEALTHY')}\n")

        return results

    def _update_daemon_status(self, status: str = "running", mode: str = "schedule", daily_at: str = "23:05") -> None:
        """Writes/updates daemon process status and heartbeat to data/daemon_status.json."""
        lock = getattr(self, "_daemon_status_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._daemon_status_lock = lock
        with lock:
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                if not hasattr(self, "_daemon_started_at"):
                    self._daemon_started_at = now_iso
                cycle_running = bool(getattr(self, "_cycle_running", False))
                cycle_started_dt = getattr(self, "_cycle_started_at", None)
                payload: Dict[str, Any] = {
                    "pid": os.getpid(),
                    "status": status,
                    "mode": mode,
                    "daily_at": daily_at,
                    "started_at": self._daemon_started_at,
                    "last_heartbeat": now_iso,
                    "cycle_running": cycle_running,
                }
                if cycle_running and isinstance(cycle_started_dt, datetime):
                    payload["cycle_started_at"] = cycle_started_dt.isoformat()
                _atomic_write_json(DEFAULT_DAEMON_STATUS_JSON, payload)
            except Exception as e:
                logger.debug(f"Could not update daemon status JSON: {e}")

    def _start_heartbeat_thread(
        self,
        mode: str = "schedule",
        daily_at: str = "23:05",
        interval_seconds: float = 30.0,
        max_cycle_minutes: float = 180.0,
    ) -> Tuple[threading.Event, threading.Thread]:
        """
        Starts a background daemon thread that keeps data/daemon_status.json fresh
        while long-running EOD/weekly cycles are executing in the main thread.

        If a single cycle runs longer than `max_cycle_minutes`, the heartbeat pauses
        so the external watchdog can still detect genuine infinite hangs/deadlocks.
        """
        stop_event = threading.Event()
        stall_warned = False

        def _heartbeat_worker() -> None:
            nonlocal stall_warned
            while not stop_event.wait(timeout=interval_seconds):
                cycle_running = bool(getattr(self, "_cycle_running", False))
                cycle_started_dt = getattr(self, "_cycle_started_at", None)
                if cycle_running and isinstance(cycle_started_dt, datetime):
                    elapsed_min = (datetime.now(timezone.utc) - cycle_started_dt).total_seconds() / 60.0
                    if elapsed_min > max_cycle_minutes:
                        if not stall_warned:
                            logger.warning(
                                f"⚠️ [Heartbeat] Cycle has exceeded {max_cycle_minutes:.0f} min "
                                f"({elapsed_min:.1f} min). Pausing heartbeat updates so watchdog can alert."
                            )
                            stall_warned = True
                        continue
                stall_warned = False
                self._update_daemon_status("running", mode, daily_at=daily_at)

        hb_thread = threading.Thread(
            target=_heartbeat_worker,
            name="tiuku-daemon-heartbeat",
            daemon=True,
        )
        hb_thread.start()
        return stop_event, hb_thread

    def _stop_heartbeat_thread(
        self,
        stop_event: Optional[threading.Event],
        hb_thread: Optional[threading.Thread],
    ) -> None:
        """Stops the background heartbeat thread cleanly."""
        if stop_event is not None:
            stop_event.set()
        if hb_thread is not None and hb_thread.is_alive():
            hb_thread.join(timeout=5.0)

    def run_loop(self, interval_hours: float = 24.0) -> None:
        """Runs the multi-portfolio engine continuously with a sleep loop."""
        interval_seconds = int(interval_hours * 3600)
        logger.info(f"Starting continuous multi-portfolio daemon loop (Interval: {interval_hours}h)...")
        self._update_daemon_status("running", "loop", daily_at="N/A")
        hb_stop, hb_thread = self._start_heartbeat_thread(mode="loop", daily_at="N/A")
        try:
            while True:
                try:
                    self._update_daemon_status("running", "loop", daily_at="N/A")
                    self.run_cycle()
                    logger.info(f"Sleeping for {interval_hours} hours until next cycle...")
                    self._update_daemon_status("running", "loop", daily_at="N/A")
                    time.sleep(interval_seconds)
                except KeyboardInterrupt:
                    logger.info("Daemon stopped by user.")
                    break
                except Exception as e:
                    tb_str = traceback.format_exc()
                    logger.error(f"Unexpected error in daemon loop: {e}. Retrying in 60s...\n{tb_str}")
                    send_error_alert(
                        source="Daemon Loop",
                        error=e,
                        tb_str=tb_str,
                        cooldown_minutes=45.0,
                    )
                    time.sleep(60)
        finally:
            self._stop_heartbeat_thread(hb_stop, hb_thread)
            self._update_daemon_status("stopped", "loop", daily_at="N/A")

    def run_intraday_p12_tick(self) -> None:
        """DECOMMISSIONED: Intraday scanning is disabled. Retained for backward compatibility."""
        logger.info("ℹ️ Intraday P12 scanning is decommissioned. All analysis operates purely End-Of-Day (EOD).")

    def run_scheduler(
        self,
        daily_at: str = "23:05",
        interval_hours: Optional[float] = None,
        run_immediately: bool = True,
        intraday_p12_minutes: Optional[int] = None,
    ) -> None:
        """Runs the multi-portfolio engine on an autonomous schedule using Python's schedule library.

        Designed for 24/7 background deployment on Linux servers (e.g. systemd).
        - Executes daily post-market close sync at daily_at (Nordic + US markets close by 23:00).
        - Purely End-Of-Day (EOD) analysis. Intraday market-hours scanning is decommissioned.
        """
        self._update_daemon_status("running", "schedule", daily_at=daily_at)
        hb_stop, hb_thread = self._start_heartbeat_thread(mode="schedule", daily_at=daily_at)
        try:
            if run_immediately:
                logger.info("🚀 [Scheduler] Suoritetaan välitön alkukierros käynnistyksen yhteydessä...")
                try:
                    self.run_cycle()
                except Exception as e:
                    tb_str = traceback.format_exc()
                    logger.error(f"Virhe alkukierroksessa: {e}\n{tb_str}")
                    send_error_alert(
                        source="Scheduler (Alkukierros)",
                        error=e,
                        tb_str=tb_str,
                        cooldown_minutes=45.0,
                    )

            logger.info(f"⏰ [Scheduler] Ajastin aktivoitu: Päivittäinen iltasykli asetettu klo {daily_at} (järjestelmäaika)")
            schedule.every().day.at(daily_at).do(self.run_cycle)

            if interval_hours and interval_hours > 0:
                logger.info(f"⏰ [Scheduler] Lisätty jaksottainen ajo {interval_hours} tunnin välein")
                schedule.every(interval_hours).hours.do(self.run_cycle)

            logger.info("⏳ [Scheduler] Valmiustilassa. Odotetaan ajastettua ilta-ajoa (tarkistus 30s välein)...")
            while True:
                try:
                    self._update_daemon_status("running", "schedule", daily_at=daily_at)
                    schedule.run_pending()
                    time.sleep(30)
                except KeyboardInterrupt:
                    logger.info("🛑 [Scheduler] Ajastin pysäytetty käyttäjän toimesta.")
                    break
                except Exception as e:
                    tb_str = traceback.format_exc()
                    logger.error(f"❌ [Scheduler] Odottamaton virhe ajastinsilmukassa: {e}. Yritetään uudelleen 60s kuluttua...\n{tb_str}")
                    send_error_alert(
                        source="Scheduler",
                        error=e,
                        tb_str=tb_str,
                        cooldown_minutes=45.0,
                    )
                    time.sleep(60)
        finally:
            self._stop_heartbeat_thread(hb_stop, hb_thread)
            self._update_daemon_status("stopped", "schedule", daily_at=daily_at)


KNOWN_ENTRY_PRICES: Dict[str, float] = {
    "VIAFIN.HE": 19.80,
    "SEDANA.ST": 10.54,
    "MOB.ST": 10.60,
    "MSAB-B.ST": 93.00,
    "WATT": 11.73,
    "OSS": 9.18,
    "SSH1V.HE": 2.205,
    "RAUTE.HE": 15.20,
    "STIL.ST": 241.50,
    "SEZI.ST": 2.87,
    "VUZI": 2.76,
    "DUOT": 8.54,
    "HOLO": 1.66,
    "CAMP": 4.24,
    "EGAN": 5.36,
    "GROW": 3.06,
}


class PaperAccountManager:
    """Manages virtual paper trading cash, total portfolio equity, and persistence."""

    def __init__(
        self,
        account_path: Path | str = DEFAULT_PAPER_ACCOUNT_JSON,
        starting_balance: float = STARTING_BALANCE,
        currency: str = "USD",
    ):
        self.account_path = Path(account_path)
        self.starting_balance = float(starting_balance)
        self.cash_balance = self.starting_balance
        self.currency = currency
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.updated_at = self.created_at
        self.load()

    def load(self) -> None:
        """Loads paper account state from JSON file or initializes default."""
        if self.account_path.exists():
            try:
                with open(self.account_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.cash_balance = float(data.get("cash_balance", self.starting_balance))
                    self.currency = data.get("currency", self.currency)
                    self.created_at = data.get("created_at", self.created_at)
                    self.updated_at = data.get("updated_at", self.updated_at)
                    return
            except Exception as e:
                logger.warning(f"Could not read {self.account_path}: {e}. Reinitializing.")
        self.save()

    def save(self) -> None:
        """Saves current paper account state to JSON file."""
        self.account_path.parent.mkdir(parents=True, exist_ok=True)
        self.updated_at = datetime.now(timezone.utc).isoformat()
        payload = {
            "cash_balance": round(self.cash_balance, 2),
            "currency": self.currency,
            "starting_balance": self.starting_balance,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        _atomic_write_json(self.account_path, payload)

    def reset(self, balance: Optional[float] = None) -> None:
        """Resets account to starting capital."""
        if balance is not None:
            self.starting_balance = float(balance)
        self.cash_balance = self.starting_balance
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.save()


class LiveTradingDaemon:
    """
    Single-portfolio live trading daemon (retained for backward compatibility and test suites).
    """

    def __init__(
        self,
        account_path: Path | str = DEFAULT_PAPER_ACCOUNT_JSON,
        open_positions_path: Path | str = DEFAULT_OPEN_POSITIONS_CSV,
        trade_history_path: Path | str = DEFAULT_TRADE_HISTORY_CSV,
        clean_universe_path: Path | str = DEFAULT_CLEAN_UNIVERSE_CSV,
        portfolio_history_path: Path | str = DEFAULT_PORTFOLIO_HISTORY_JSON,
        starting_balance: float = STARTING_BALANCE,
    ):
        self.account_path = Path(account_path)
        self.open_positions_path = Path(open_positions_path)
        self.trade_history_path = Path(trade_history_path)
        self.clean_universe_path = Path(clean_universe_path)
        self.portfolio_history_path = Path(portfolio_history_path)

        self.account = PaperAccountManager(self.account_path, starting_balance)
        self.ensure_files_exist()

    def ensure_files_exist(self) -> None:
        self.open_positions_path.parent.mkdir(parents=True, exist_ok=True)
        self.trade_history_path.parent.mkdir(parents=True, exist_ok=True)

        if not self.open_positions_path.exists():
            with open(self.open_positions_path, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["Ticker", "Buy Date", "Buy Price", "Shares", "Capital Invested", "Strategy"])

        standard_history_header = [
            "Ticker", "Buy Date", "Sell Date", "Buy Price", "Sell Price",
            "Shares", "Capital Invested", "Gross Sale Value", "Transaction Fee",
            "Net Return", "Net PnL", "Exit Reason"
        ]
        if not self.trade_history_path.exists():
            with open(self.trade_history_path, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(standard_history_header)

    def load_open_positions(self) -> List[Dict[str, Any]]:
        if not self.open_positions_path.exists():
            return []
        positions: List[Dict[str, Any]] = []
        try:
            with open(self.open_positions_path, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for raw_row in reader:
                    row = {str(k).strip().lower(): str(v).strip() for k, v in raw_row.items() if k}
                    ticker = (row.get("ticker") or "").strip().upper()
                    if not ticker:
                        continue
                    buy_date = row.get("buy date") or row.get("buy_date") or row.get("entrydate") or row.get("entry_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    buy_price = float(row.get("buy price") or row.get("buy_price") or row.get("entryprice") or row.get("entry_price") or 0.0)
                    shares = int(float(row.get("shares") or 0))
                    if buy_price <= 0.0:
                        if ticker in KNOWN_ENTRY_PRICES:
                            buy_price = KNOWN_ENTRY_PRICES[ticker]
                        else:
                            curr_fallback = float(row.get("current_price") or row.get("currentprice") or row.get("highest_price_seen") or 0.0)
                            if curr_fallback > 0.0:
                                buy_price = curr_fallback
                    cap_invested_raw = row.get("capital invested") or row.get("capital_invested") or row.get("positionvalue") or row.get("position_value")
                    if cap_invested_raw is not None and str(cap_invested_raw).strip() and float(cap_invested_raw) > 0:
                        capital_invested = float(cap_invested_raw)
                    else:
                        capital_invested = (shares * buy_price) + calculate_transaction_fee(shares * buy_price)
                    strategy = row.get("strategy") or row.get("strategy_type") or "PROFILE_B"
                    if buy_price > 0 and shares > 0:
                        positions.append({
                            "Ticker": ticker,
                            "Buy Date": buy_date,
                            "Buy Price": buy_price,
                            "Shares": shares,
                            "Capital Invested": capital_invested,
                            "Strategy": strategy,
                        })
        except Exception as e:
            logger.error(f"Error reading {self.open_positions_path}: {e}")
        return positions

    def save_open_positions(self, positions: List[Dict[str, Any]]) -> None:
        with open(self.open_positions_path, "w", encoding="utf-8", newline="") as f:
            fieldnames = ["Ticker", "Buy Date", "Buy Price", "Shares", "Capital Invested", "Strategy"]
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for p in positions:
                writer.writerow({
                    "Ticker": p["Ticker"],
                    "Buy Date": p["Buy Date"],
                    "Buy Price": round(float(p["Buy Price"]), 4),
                    "Shares": int(p["Shares"]),
                    "Capital Invested": round(float(p.get("Capital Invested", p["Shares"] * p["Buy Price"])), 2),
                    "Strategy": p.get("Strategy", "PROFILE_B"),
                })

    def append_trade_history(self, trade: Dict[str, Any]) -> None:
        with open(self.trade_history_path, "a", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                trade["Ticker"],
                trade["Buy Date"],
                trade["Sell Date"],
                f"{trade['Buy Price']:.4f}",
                f"{trade['Sell Price']:.4f}",
                int(trade["Shares"]),
                f"{trade['Capital Invested']:.2f}",
                f"{trade['Gross Sale Value']:.2f}",
                f"{trade['Transaction Fee']:.2f}",
                f"{trade['Net Return']:.2f}",
                f"{trade['Net PnL']:+.2f}",
                trade["Exit Reason"],
            ])

    def load_trade_history(self) -> List[Dict[str, Any]]:
        if not self.trade_history_path.exists():
            return []
        trades: List[Dict[str, Any]] = []
        try:
            with open(self.trade_history_path, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    ticker = (row.get("Ticker") or row.get("ticker") or "").strip().upper()
                    if ticker:
                        trades.append(row)
        except Exception as e:
            logger.debug(f"Could not read {self.trade_history_path}: {e}")
        return trades

    def fetch_live_price(self, ticker: str) -> Optional[float]:
        try:
            t = yf.Ticker(ticker)
            info = getattr(t, "fast_info", None)
            if info and hasattr(info, "last_price") and info.last_price:
                return float(info.last_price)
            hist = t.history(period="5d")
            if not hist.empty:
                valid = hist["Close"].dropna()
                if not valid.empty:
                    return float(valid.iloc[-1])
        except Exception as e:
            logger.warning(f"Could not fetch live price for {ticker}: {e}")
        return None

    def evaluate_news_radar(self, ticker: str) -> Tuple[str, str]:
        try:
            t = yf.Ticker(ticker)
            news_items = getattr(t, "news", []) or []
            if not news_items:
                return "HOLD", "No new press releases"
            warning_found = False
            warning_reason = ""
            for item in news_items[:10]:
                title = str(item.get("title", "")).strip()
                summary = str(item.get("summary", "")).strip()
                full_text = f"{title} {summary}"
                for pattern in FATAL_RED_FLAG_PATTERNS:
                    if pattern.lower() in full_text.lower():
                        reason = f"Fatal red flag '{pattern}' detected in headline: {title}"
                        return "REJECT", reason
                for pattern in WARN_PATTERNS:
                    if pattern.lower() in full_text.lower():
                        warning_found = True
                        warning_reason = f"Warning '{pattern}' detected in headline: {title}"
                nlp_res = rule_based_analyze_core_fundamentals(full_text)
                safety = nlp_res.get("financial_safety", {})
                if safety.get("going_concern_risk") or safety.get("erratic_pivots_detected"):
                    reason = f"Fatal NLP Risk triggered: {nlp_res.get('verdict_details', {}).get('reasoning')}"
                    return "REJECT", reason
                elif nlp_res.get("verdict_details", {}).get("verdict") == "WARN" or safety.get("warning_detected"):
                    warning_found = True
                    warning_reason = f"NLP Warning: {nlp_res.get('verdict_details', {}).get('reasoning')}"
            if warning_found:
                return "WARN", warning_reason
            return "HOLD", f"Scanned {len(news_items)} recent news items with no fatal red flags"
        except Exception as e:
            logger.warning(f"Error checking news for {ticker}: {e}")
            return "HOLD", "News scan error"

    def execute_portfolio_management(self) -> int:
        open_positions = self.load_open_positions()
        if not open_positions:
            return 0
        retained_positions: List[Dict[str, Any]] = []
        closed_count = 0
        for pos in open_positions:
            ticker = pos["Ticker"]
            buy_price = float(pos["Buy Price"])
            shares = int(pos["Shares"])
            capital_invested = float(pos.get("Capital Invested", shares * buy_price))
            buy_date = pos["Buy Date"]
            current_price = self.fetch_live_price(ticker)
            if current_price is None or current_price <= 0:
                retained_positions.append(pos)
                continue
            news_verdict, news_reason = self.evaluate_news_radar(ticker)
            hard_facts = get_hard_financials(ticker)
            financials_payload = {
                "revenue_growth_yoy": hard_facts.get("revenue_growth_yoy_pct"),
                "cash_runway_months": hard_facts.get("cash_runway_months"),
                "operating_cash_flow": hard_facts.get("operating_cash_flow_ttm"),
            }
            action, reason = evaluate_position(
                position={"buy_price": buy_price, "ticker": ticker, "buy_date": buy_date},
                current_price=current_price,
                latest_news_judgment=news_verdict,
                latest_financials=financials_payload,
            )
            if action == "SELL":
                gross_sale_value = shares * current_price
                ticker_curr = get_ticker_currency(ticker)
                fx_to_acc = get_fx_to_account(ticker_curr, self.account.currency)
                fx_acc_to_local = 1.0 / fx_to_acc if fx_to_acc > 0 else 1.0
                min_fee_local = MIN_BROKER_FEE * fx_acc_to_local
                transaction_fee = calculate_transaction_fee(gross_sale_value, min_fee=min_fee_local)
                net_return = gross_sale_value - transaction_fee
                net_pnl = net_return - capital_invested
                net_return_acc = net_return * fx_to_acc
                self.account.cash_balance += net_return_acc
                self.account.save()
                trade_record = {
                    "Ticker": ticker,
                    "Buy Date": buy_date,
                    "Sell Date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                    "Buy Price": buy_price,
                    "Sell Price": current_price,
                    "Shares": shares,
                    "Capital Invested": capital_invested,
                    "Gross Sale Value": gross_sale_value,
                    "Transaction Fee": transaction_fee,
                    "Net Return": net_return,
                    "Net PnL": net_pnl,
                    "Exit Reason": reason,
                }
                self.append_trade_history(trade_record)
                closed_count += 1
            else:
                retained_positions.append(pos)
        self.save_open_positions(retained_positions)
        return closed_count

    def execute_market_screening(self) -> int:
        if not self.clean_universe_path.exists():
            return 0
        u_df = pd.read_csv(self.clean_universe_path)
        open_positions = self.load_open_positions()
        held_tickers = {p["Ticker"] for p in open_positions}
        new_buys = 0
        today = datetime.now(timezone.utc).date()
        cooldown_tickers: Dict[str, Any] = {}
        for trade in self.load_trade_history():
            t_sym = (trade.get("Ticker") or "").strip().upper()
            s_date_str = trade.get("Sell Date")
            if t_sym and s_date_str:
                try:
                    s_dt = datetime.strptime(str(s_date_str)[:10], "%Y-%m-%d").date()
                    if t_sym not in cooldown_tickers or s_dt > cooldown_tickers[t_sym]:
                        cooldown_tickers[t_sym] = s_dt
                except Exception:
                    pass
        for idx, row in u_df.iterrows():
            ticker = str(row["ticker"]).strip().upper()
            if ticker in held_tickers:
                continue
            if ticker in cooldown_tickers:
                days_since_exit = (today - cooldown_tickers[ticker]).days
                if days_since_exit < REENTRY_COOLDOWN_DAYS:
                    continue
            if self.account.cash_balance < (MIN_BROKER_FEE + 10.0):
                break
            hard_facts = get_hard_financials(ticker)
            eval_res = evaluate_profiles(hard_facts)
            if not eval_res.get("is_profile_b", False):
                continue
            financials_payload = {
                "revenue_growth_yoy": hard_facts.get("revenue_growth_yoy_pct"),
                "cash_runway_months": hard_facts.get("cash_runway_months"),
                "operating_cash_flow": hard_facts.get("operating_cash_flow_ttm"),
            }
            cand_price = self.fetch_live_price(ticker) or float(row.get("current_price", 0.0) or 0.0)
            if cand_price > 0:
                exit_action, exit_reason = evaluate_position(
                    position={"buy_price": cand_price, "ticker": ticker, "buy_date": today.strftime("%Y-%m-%d")},
                    current_price=cand_price,
                    latest_news_judgment="HOLD",
                    latest_financials=financials_payload,
                )
                if exit_action == "SELL":
                    continue
            target_allocation_acc = 1_000.0
            if target_allocation_acc > self.account.cash_balance:
                target_allocation_acc = self.account.cash_balance
            ticker_curr = get_ticker_currency(ticker, row.get("currency"))
            fx_to_acc = get_fx_to_account(ticker_curr, self.account.currency)
            fx_acc_to_local = 1.0 / fx_to_acc if fx_to_acc > 0 else 1.0
            target_allocation_local = target_allocation_acc * fx_acc_to_local
            min_fee_local = MIN_BROKER_FEE * fx_acc_to_local
            adv_20d_local = float(row.get("adv_20d_local", 0.0) or 0.0)
            max_adv_allowed = adv_20d_local * MAX_ADV_ALLOCATION_PCT if adv_20d_local > 0 else 0.0
            if max_adv_allowed > 0 and target_allocation_local > max_adv_allowed:
                target_allocation_local = max_adv_allowed
            if target_allocation_local < (min_fee_local + (10.0 * fx_acc_to_local)):
                continue
            investable_cash_local = target_allocation_local - min_fee_local
            if investable_cash_local <= 0 or cand_price <= 0:
                continue
            shares_to_buy = math.floor(investable_cash_local / cand_price)
            if shares_to_buy <= 0:
                continue
            actual_gross_buy = shares_to_buy * cand_price
            actual_fee = calculate_transaction_fee(actual_gross_buy, min_fee=min_fee_local)
            total_cost_local = actual_gross_buy + actual_fee
            total_cost_acc = total_cost_local * fx_to_acc
            if total_cost_acc > self.account.cash_balance:
                continue
            self.account.cash_balance -= total_cost_acc
            self.account.save()
            new_pos = {
                "Ticker": ticker,
                "Buy Date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "Buy Price": cand_price,
                "Shares": shares_to_buy,
                "Capital Invested": round(total_cost_local, 2),
                "Strategy": "PROFILE_B",
            }
            open_positions.append(new_pos)
            held_tickers.add(ticker)
            new_buys += 1
        if new_buys > 0:
            self.save_open_positions(open_positions)
        return new_buys

    def record_portfolio_snapshot(self) -> None:
        pass

    def run_daily_cycle(self) -> Tuple[int, int]:
        sold_count = self.execute_portfolio_management()
        bought_count = self.execute_market_screening()
        self.record_portfolio_snapshot()
        return sold_count, bought_count


def main() -> None:
    parser = argparse.ArgumentParser(description="tradeBotTiuku Multi-Portfolio Walk-Forward Engine")
    parser.add_argument("--run-once", action="store_true", help="Execute a single daily cycle across all portfolios and exit")
    parser.add_argument("--schedule", action="store_true", help="Run with in-code scheduler at configured daily time (e.g. 23:05)")
    parser.add_argument("--daily-at", type=str, default="23:05", help="Daily execution time in HH:MM format (default: 23:05)")
    parser.add_argument("--no-initial-run", action="store_true", help="Skip the initial execution upon startup in schedule mode")
    parser.add_argument("--intraday-p12-minutes", type=int, default=30, help="Interval in minutes for intraday P12 scans during market hours (default: 30)")
    parser.add_argument("--loop", action="store_true", help="Run continuously in a sleep loop")
    parser.add_argument("--interval-hours", type=float, default=24.0, help="Interval in hours for loop mode (default: 24)")
    parser.add_argument("--reset-portfolios", action="store_true", help="Reset all portfolios to 10,000 EUR starting capital")
    parser.add_argument("--portfolio", type=str, default=None, help="Optionally run or test a single portfolio by ID")
    parser.add_argument("--sync-universe", action="store_true", help="Force an immediate dynamic universe scan for new listings from Nordnet")
    parser.add_argument("--tax-profile", type=str, choices=["AOT", "OY", "OST"], default=None, help="Tax structure ('AOT' for taxable account, 'OY' for corporate account, 'OST' for Finnish Equity Savings Account)")
    parser.add_argument("--set-holding", nargs=3, metavar=("SYMBOL", "QTY", "AVG_PRICE"), help="Add, update, or remove (QTY=0) a stock holding in target portfolio (default: P13_Live_Candidate)")
    parser.add_argument("--hodl", action="store_true", help="Mark the holding set via --set-holding as an isolated HODL position (never sold by bot, does not consume trading slots)")
    parser.add_argument("--set-cash", type=float, metavar="EUR", help="Set current cash balance in EUR for target portfolio (default: P13_Live_Candidate)")
    parser.add_argument("--show-portfolio", action="store_true", help="Display current holdings and cash balance for target portfolio (default: P13_Live_Candidate)")

    args = parser.parse_args()

    daemon = MasterLiveTradingDaemon(tax_profile=args.tax_profile)

    if args.sync_universe:
        logger.info("🔄 [CLI] Forcing immediate dynamic universe scan from Nordnet...")
        added_cnt, added_tickers = daemon.market_engine.maybe_update_universe(force=True)
        logger.info(f"Scan complete. Added {added_cnt} new stocks: {added_tickers}")

    if args.portfolio:
        selected = [p for p in daemon.portfolios if p.config.portfolio_id.lower() == args.portfolio.lower()]
        if not selected:
            logger.error(f"Portfolio '{args.portfolio}' not found in configuration.")
            return
        daemon.portfolios = selected

    # Handle manual portfolio state management flags (--set-holding, --set-cash, --show-portfolio)
    cli_state_action = False
    target_pid = args.portfolio or "P13_Live_Candidate"
    target_p = next((p for p in daemon.portfolios if p.config.portfolio_id.lower() == target_pid.lower()), None)

    if args.set_cash is not None:
        if not target_p:
            logger.error(f"Target portfolio '{target_pid}' not found.")
            return
        target_p.set_cash(args.set_cash)
        print(f"✅ [{target_p.config.portfolio_id}] Cash balance updated to {target_p.cash_balance:,.2f} {target_p.currency} ({target_p.state_file.name})")
        cli_state_action = True

    if args.set_holding is not None:
        if not target_p:
            logger.error(f"Target portfolio '{target_pid}' not found.")
            return
        sym, qty_str, price_str = args.set_holding
        try:
            qty = int(float(qty_str))
            price = float(price_str)
            pos = target_p.set_holding(sym, qty, price, hodl=bool(args.hodl))
            if pos is None:
                print(f"🗑️ [{target_p.config.portfolio_id}] Holding {sym.upper()} removed ({target_p.state_file.name})")
            else:
                hodl_tag = " [🔒 HODL=True - Isolated from bot exits & trading slots]" if pos.get("hodl") else ""
                print(
                    f"✅ [{target_p.config.portfolio_id}] Holding {pos['Ticker']} updated: "
                    f"{pos['Shares']} pcs @ {pos['Buy Price']:.4f} {pos['Currency']} "
                    f"(Invested: {pos['Capital Invested']:,.2f} {pos['Currency']}){hodl_tag}"
                )
        except ValueError as e:
            logger.error(f"Invalid argument format for --set-holding: {e}")
            return
        cli_state_action = True

    if args.show_portfolio:
        if not target_p:
            logger.error(f"Target portfolio '{target_pid}' not found.")
            return
        print(f"\n=== {target_p.config.portfolio_id} ({target_p.state_file.name}) ===")
        print(f"Cash Balance:     {target_p.cash_balance:,.2f} {target_p.currency}")
        print(f"Active Slots:     {len(target_p.active_positions())} / {target_p.config.slots}")
        print("Positions:")
        if not target_p.positions:
            print("  (empty)")
        for p in target_p.positions:
            h_str = " [🔒 HODL]" if target_p.is_hodl_position(p) else f" [{p.get('Sub_Strategy') or p.get('Strategy', '')}]"
            print(
                f"  - {p.get('Ticker')}: {int(float(p.get('Shares', 0)))} pcs @ {float(p.get('Buy Price', 0.0)):.4f} {p.get('Currency', 'EUR')} "
                f"(Invested: {float(p.get('Capital Invested', 0.0)):,.2f} {p.get('Currency', 'EUR')}){h_str}"
            )
        print("=" * 60 + "\n")
        cli_state_action = True

    if cli_state_action and not (args.run_once or args.schedule or args.loop or args.reset_portfolios):
        return

    if args.reset_portfolios:
        for p in daemon.portfolios:
            p.reset()
        logger.info(f"Portfolios reset successfully ({len(daemon.portfolios)} portfolio(s)).")

    if args.schedule:
        daemon.run_scheduler(
            daily_at=args.daily_at,
            interval_hours=args.interval_hours if args.loop else None,
            run_immediately=not args.no_initial_run,
            intraday_p12_minutes=args.intraday_p12_minutes,
        )
    elif args.loop:
        daemon.run_loop(interval_hours=args.interval_hours)
    else:
        daemon.run_cycle()


if __name__ == "__main__":
    main()
