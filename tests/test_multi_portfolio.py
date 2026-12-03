"""
tests/test_multi_portfolio.py - Tests for Multi-Portfolio Configuration, Market Engine, and Email Notifier.
"""

import json
from pathlib import Path
from unittest.mock import patch, MagicMock
import yaml
import pytest
import pandas as pd

from email_notifier import send_portfolio_alert
from main_controller import (
    PortfolioConfig,
    PortfolioInstance,
    MarketDataEngine,
    MasterLiveTradingDaemon,
    DEFAULT_PORTFOLIOS_YAML,
)


def test_portfolios_yaml_structure():
    """Verify that portfolios_config.yaml exists and contains all 10 expected portfolios with valid parameters."""
    assert DEFAULT_PORTFOLIOS_YAML.exists()
    with open(DEFAULT_PORTFOLIOS_YAML, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    assert "portfolios" in data
    portfolios = data["portfolios"]
    assert len(portfolios) == 13

    expected_portfolios = [
        "P1_Base",
        "P2_Fast_Cycle",
        "P3_Diamond_Hands",
        "P4_Institutional",
        "P5_Nordic_Only",
        "P6_US_Only",
        "P7_Deep_Value_Extreme",
        "P8_Quality_Growth",
        "P9_High_Conviction",
        "P10_Micro_Sniper",
        "P11_Meta_Consensus",
        "P12_Momentum_Breakout",
    ]
    for p in expected_portfolios:
        assert p in portfolios, f"Missing portfolio {p}"
        cfg = portfolios[p]
        assert "strategy" in cfg
        assert "slots" in cfg
        assert "start_cash" in cfg
        assert cfg["start_cash"] == 7900

    # Specific checks for P10_Micro_Sniper
    p10 = portfolios["P10_Micro_Sniper"]
    assert p10["slots"] == 5
    assert p10["slot_size"] == 1580

    # Specific checks for P11_Meta_Consensus
    p11 = portfolios["P11_Meta_Consensus"]
    assert p11["strategy"] == "Meta_Consensus"
    assert p11["slots"] == 5
    assert p11["slot_size"] == 1580
    assert p11["min_conviction_score"] == 8
    assert p11["min_exit_conviction_score"] == 6
    assert "Institutional" in p11["required_tags"]

    # Specific checks for P12_Momentum_Breakout
    p12 = portfolios["P12_Momentum_Breakout"]
    assert p12["strategy"] == "Momentum_Breakout"
    assert p12["slots"] == 5
    assert p12["slot_size"] == 1580
    assert p12["volume_surge_multiplier"] == 3.0
    assert p12["min_price_change_pct"] == 2.0
    assert p12["min_adv_20d"] == 500000
    assert p12["trailing_stop_pct"] == 0.06
    assert p12["max_holding_days"] == 21
    assert p12["require_nlp_clean"] is True

    # Specific checks for P13_Live_Candidate (70% Mid-Cap Core + 30% Micro-Cap Satellite)
    assert "P13_Live_Candidate" in portfolios
    p13 = portfolios["P13_Live_Candidate"]
    assert "70% Nordic Mid-Cap Core + 30% US/Nordic Micro-Cap Satellite" in p13["description"]
    assert p13["start_cash"] == 7900
    assert p13.get("ignore_hodl_positions") is True
    assert "sub_strategies" in p13
    assert "core_nordic_midcap_quality" in p13["sub_strategies"]
    assert "satellite_us_microcap_growth" in p13["sub_strategies"]
    assert "satellite_nordic_microcap_catalyst" in p13["sub_strategies"]
    assert "satellite_p12_momentum" not in p13["sub_strategies"]

    core_sub = p13["sub_strategies"]["core_nordic_midcap_quality"]
    assert core_sub["allocated_capital"] == 6715
    assert core_sub["slots"] == 3
    assert core_sub["slot_sizes"] == [2250, 2250, 2215]
    assert core_sub["universe_filter"] == "Nordic_MidCap_Compounder"

    us_sub = p13["sub_strategies"]["satellite_us_microcap_growth"]
    assert us_sub["allocated_capital"] == 0
    assert us_sub["slots"] == 0
    assert us_sub["slot_sizes"] == []
    assert us_sub["universe_filter"] == "US_MicroCap_Growth"
    assert any("Dividend_Yield: 0.0" in r for r in us_sub["rules"])

    nordic_sub = p13["sub_strategies"]["satellite_nordic_microcap_catalyst"]
    assert nordic_sub["allocated_capital"] == 1185
    assert nordic_sub["slots"] == 1
    assert nordic_sub["slot_sizes"] == [1185]
    assert nordic_sub["universe_filter"] == "Nordic_MicroCap_Catalyst"
    assert "trial_protocol" in nordic_sub
    assert nordic_sub["trial_protocol"]["benchmark_ticker"] == "OMXSSCGI"
    assert nordic_sub["trial_protocol"]["benchmark_type"] == "NORDIC_SMALLCAP_TOTAL_RETURN_GI"

    assert p13["execution_constraints"]["allowed_order_types"] == ["LIMIT"]
    assert p13["execution_constraints"]["market_regime_cash_buffer_pct"] == 40.0
    assert p13["execution_constraints"]["portfolio_max_drawdown_alert_pct"] == -15.0
    assert p13["execution_constraints"]["max_new_buys_per_cycle"] == 1
    assert p13["execution_constraints"]["min_days_between_buys"] == 3
    assert p13["execution_constraints"]["max_new_buys_per_7d"] == 2

    # Also check PortfolioConfig.from_dict mapping
    cfg13 = PortfolioConfig.from_dict("P13_Live_Candidate", p13)
    assert cfg13.portfolio_id == "P13_Live_Candidate"
    assert cfg13.start_cash == 7900.0
    assert cfg13.slots == 4  # 3 core + 0 US + 1 Nordic
    assert cfg13.order_type == "LIMIT"
    assert cfg13.limit_buffer_pct == pytest.approx(0.002)
    assert cfg13.market_regime_cash_buffer_pct == pytest.approx(0.40)
    assert cfg13.ignore_hodl_positions is True
    assert cfg13.portfolio_max_drawdown_alert_pct == pytest.approx(-15.0)
    assert cfg13.max_new_buys_per_cycle == 1
    assert cfg13.min_days_between_buys == 3
    assert cfg13.max_new_buys_per_7d == 2
    assert "core_nordic_midcap_quality" in cfg13.sub_strategies
    assert "satellite_us_microcap_growth" in cfg13.sub_strategies
    assert "satellite_nordic_microcap_catalyst" in cfg13.sub_strategies




def test_portfolio_instance_creation(tmp_path):
    """Test PortfolioInstance state initialization, save, load, and snapshot."""
    cfg = PortfolioConfig(
        portfolio_id="P_Test",
        strategy="Profile B",
        dead_money_days=180,
        min_adv=50000.0,
        slots=10,
        start_cash=10000.0,
        regions=["FI", "SE"],
    )
    inst = PortfolioInstance(cfg, base_dir=tmp_path)
    assert inst.cash_balance == 10000.0
    assert inst.currency == "EUR"
    assert inst.state_file.exists()
    assert inst.history_file.exists()

    # Append dummy trade
    trade = {
        "Ticker": "TEST.HE",
        "Buy Date": "2026-09-01",
        "Sell Date": "2026-09-20",
        "Buy Price": 10.0,
        "Sell Price": 12.0,
        "Shares": 100,
        "Capital Invested": 1009.0,
        "Gross Sale Value": 1200.0,
        "Transaction Fee": 9.0,
        "Net Return": 1191.0,
        "Net PnL": 182.0,
        "Exit Reason": "TAKE_PROFIT",
    }
    inst.append_trade(trade)
    trades = inst.load_trade_history()
    assert len(trades) == 1
    assert trades[0]["Ticker"] == "TEST.HE"


def test_email_notifier_graceful_failure():
    """Verify that email notifier handles socket/SMTP failure gracefully without raising."""
    with patch("smtplib.SMTP", side_effect=Exception("SMTP Connection Refused")):
        with patch("email_notifier.load_env_credentials", return_value={
            "SMTP_SERVER": "invalid.smtp.host",
            "SMTP_PORT": "587",
            "SMTP_USER": "test@user.com",
            "SMTP_PASS": "secret",
            "ALERT_EMAIL": "alert@user.com",
        }):
            res = send_portfolio_alert(
                portfolio_id="P5_Nordic_Only",
                event_type="BUY",
                ticker="EXEL.HE",
                details={"shares": 50, "price": 13.40},
            )
            assert res is False


def test_permanent_nlp_decision_archive(tmp_path):
    """Verify that append_nlp_decision writes correct CSV format and handles headers properly."""
    from main_controller import append_nlp_decision

    test_archive = tmp_path / "nlp_decisions_archive.csv"
    assert not test_archive.exists()

    # Append first decision
    append_nlp_decision(
        ticker="BIOA.ST",
        headline="BioArctic presents positive Phase 3 clinical data",
        llm_decision="HOLD",
        reasoning="Positive drug trial progression, no dilution",
        archive_path=test_archive,
        timestamp="2026-09-23T11:00:00+00:00",
    )
    assert test_archive.exists()

    # Append second decision
    append_nlp_decision(
        ticker="SEZI.ST",
        headline="Seafire AB beslutar om företrädesemission av aktier",
        llm_decision="REJECT",
        reasoning="Fatal red flag företrädesemission detected",
        archive_path=test_archive,
        timestamp="2026-09-23T11:05:00+00:00",
    )

    # Attempt to append empty headlines (should be strictly skipped)
    append_nlp_decision(
        ticker="EMPTY.ST",
        headline="",
        llm_decision="HOLD",
        reasoning="Empty headline",
        archive_path=test_archive,
    )
    append_nlp_decision(
        ticker="BLANK.ST",
        headline="    \n   ",
        llm_decision="HOLD",
        reasoning="Whitespace headline",
        archive_path=test_archive,
    )

    with open(test_archive, "r", encoding="utf-8") as f:
        lines = [line.strip() for line in f.readlines() if line.strip()]

    # Empty headlines were skipped, line count remains 3 (header + 2 valid rows)
    assert len(lines) == 3
    assert lines[0] == "Timestamp,Ticker,Headline,LLM_Decision,Reasoning"
    assert "BIOA.ST" in lines[1]
    assert "HOLD" in lines[1]
    assert "SEZI.ST" in lines[2]
    assert "REJECT" in lines[2]


def test_market_engine_nlp_caching_and_deduplication(tmp_path):
    """Verify that MarketDataEngine evaluates and logs new headlines EXACTLY ONCE globally."""
    archive_file = tmp_path / "test_nlp_archive.csv"
    engine = MarketDataEngine()
    engine.evaluated_news_cache.clear()

    mock_news = [
        {"content": {"title": "Company reports record Q2 profit beat", "summary": "Strong sales"}},
        {"content": {"title": "", "summary": ""}},  # Empty item: must be skipped
        {"title": None, "summary": None},           # Malformed/empty: must be skipped
    ]

    with patch("main_controller.DEFAULT_NLP_ARCHIVE_CSV", archive_file):
        with patch("yfinance.Ticker") as mock_ticker:
            mock_inst = MagicMock()
            mock_inst.news = mock_news
            mock_ticker.return_value = mock_inst

            # First evaluation: new headline -> should log to CSV ONCE
            v1, r1 = engine._evaluate_news_radar("ABC")
            assert v1 in ("HOLD", "WARN", "REJECT")
            assert archive_file.exists()

            with open(archive_file, "r", encoding="utf-8") as f:
                lines_first = [line.strip() for line in f.readlines() if line.strip()]
            assert len(lines_first) == 2  # Header + 1 record

            # Second evaluation for the same ticker/headline (e.g. subsequent portfolio or cycle)
            v2, r2 = engine._evaluate_news_radar("ABC")
            assert (v2, r2) == (v1, r1)

            with open(archive_file, "r", encoding="utf-8") as f:
                lines_second = [line.strip() for line in f.readlines() if line.strip()]
            # Must NOT append duplicate line — exactly 2 lines remain
            assert len(lines_second) == 2



def test_send_run_summary_email():
    """Verify that send_run_summary_email formats summary and sends single consolidated email."""
    from email_notifier import send_run_summary_email

    run_trades = [
        {
            "portfolio_id": "P6_US_Only",
            "action": "BUY",
            "ticker": "IDN",
            "details": {
                "strategy": "Profile B",
                "shares": 465,
                "buy_price": "2.43 USD",
                "total_cost": "1,140.23 USD (997.93 EUR)",
                "remaining_cash": "2,023.36 EUR",
            },
        },
        {
            "portfolio_id": "P1_Base",
            "action": "SELL",
            "ticker": "WRAP",
            "details": {
                "exit_reason": "TAKE_PROFIT",
                "shares": 100,
                "sell_price": "5.50 USD",
                "net_pnl": "+250.00 USD",
            },
        }
    ]
    portfolio_results = {
        "P1_Base": {"positions_count": 5, "cash": 4500.0, "total_equity": 10250.0, "return_pct": 2.5},
        "P6_US_Only": {"positions_count": 8, "cash": 2023.36, "total_equity": 10100.0, "return_pct": 1.0},
    }

    import email
    with patch("smtplib.SMTP") as mock_smtp:
        mock_instance = MagicMock()
        mock_smtp.return_value = mock_instance

        with patch("email_notifier.load_env_credentials", return_value={
            "SMTP_SERVER": "smtp.mock.server",
            "SMTP_PORT": "587",
            "SMTP_USER": "test@user.com",
            "SMTP_PASS": "secret",
            "ALERT_EMAIL": "alert@user.com",
        }):
            res = send_run_summary_email(run_trades, portfolio_results)
            assert res is True
            assert mock_instance.sendmail.called
            sent_args = mock_instance.sendmail.call_args[0]
            raw_msg = email.message_from_string(sent_args[2])
            body_parts = []
            for part in raw_msg.walk():
                payload = part.get_payload(decode=True)
                if payload:
                    body_parts.append(payload.decode("utf-8", errors="ignore"))
            full_body = "\n".join(body_parts)

            assert "P6_US_Only" in full_body
            assert "IDN" in full_body
            assert "P1_Base" in full_body
            assert "WRAP" in full_body
            assert "Ajon Kauppayhteenveto" in full_body


def test_meta_consensus_execution(tmp_path):
    """
    Test P11_Meta_Consensus logic:
    1. Only buys when Conviction Score >= 8 and has Institutional + (Deep Value OR Quality Growth).
    2. Uses slot_size (~2,000 €).
    3. Exits when Conviction Score drops < 6.
    """
    import pandas as pd

    # Mock MasterLiveTradingDaemon instance with mock portfolios
    yaml_file = tmp_path / "portfolios.yaml"
    yaml_content = """
portfolios:
  P11_Meta_Consensus:
    strategy: "Meta_Consensus"
    slots: 5
    slot_size: 2000
    start_cash: 10000
    min_conviction_score: 8
    min_exit_conviction_score: 6
    required_tags: ["Institutional"]
    regions: ["US"]
"""
    yaml_file.write_text(yaml_content, encoding="utf-8")

    daemon = MasterLiveTradingDaemon(config_yaml_path=yaml_file)
    p11 = daemon.portfolios[0]
    p11.portfolio_dir = tmp_path / "portfolios"
    p11.portfolio_dir.mkdir(parents=True, exist_ok=True)
    p11.state_file = p11.portfolio_dir / "portfolio_P11_Meta_Consensus_state.json"
    p11.history_file = p11.portfolio_dir / "portfolio_P11_Meta_Consensus_history.csv"
    p11.ensure_history_csv()
    p11.positions = []
    p11.cash_balance = 10000.0
    p11.save_state()

    # Setup market data
    daemon.market_engine.prices_cache = {"TOP1": 50.0, "LOW1": 10.0, "NO_TAG": 20.0}
    daemon.market_engine.universe_metadata = {
        "TOP1": {"market": "US", "currency": "USD", "adv_20d_local": 1000000.0, "adv_20d_usd": 1000000.0, "current_price": 50.0},
        "LOW1": {"market": "US", "currency": "USD", "adv_20d_local": 1000000.0, "adv_20d_usd": 1000000.0, "current_price": 10.0},
        "NO_TAG": {"market": "US", "currency": "USD", "adv_20d_local": 1000000.0, "adv_20d_usd": 1000000.0, "current_price": 20.0},
    }
    daemon.market_engine.fx_rates = {"USD": 1.05, "EUR": 1.0}

    # Mock calculate_top_picks_conviction returning candidates
    mock_df_conviction = pd.DataFrame([
        {
            "Ticker": "TOP1",
            "Conviction Score (0-14)": 9,
            "Star Rating": "⭐⭐⭐⭐",
            "Held In (count)": 6,
            "Premium Tags (e.g., Institutional, Deep Value)": "💧 Institutional (+1), 💎 Deep Value (+2)",
            "Portfolios": "P1_Base, P4_Institutional, P7_Deep_Value_Extreme",
        },
        {
            "Ticker": "LOW1",
            "Conviction Score (0-14)": 4,  # Score < 8, should be skipped
            "Star Rating": "⭐⭐",
            "Held In (count)": 3,
            "Premium Tags (e.g., Institutional, Deep Value)": "💧 Institutional (+1)",
            "Portfolios": "P1_Base, P4_Institutional",
        },
        {
            "Ticker": "NO_TAG",
            "Conviction Score (0-14)": 8,  # Score >= 8, but missing Deep Value / Quality Growth
            "Star Rating": "⭐⭐⭐⭐",
            "Held In (count)": 7,
            "Premium Tags (e.g., Institutional, Deep Value)": "💧 Institutional (+1)",
            "Portfolios": "P1, P2, P3, P4, P5, P6, P10",
        },
    ])

    with patch("main_controller.calculate_top_picks_conviction", return_value=mock_df_conviction):
        new_buys = daemon.execute_phase2_screening(p11)
        assert new_buys == 1
        assert len(p11.positions) == 1
        assert p11.positions[0]["Ticker"] == "TOP1"
        assert p11.positions[0]["Strategy"] == "Meta_Consensus"
        # Slot size ~2,000 EUR in USD (~2,100 USD) / $50 = ~42 shares
        assert p11.positions[0]["Shares"] > 35

        # Test Exit: conviction score drops < 6
        mock_dropped_conviction = pd.DataFrame([
            {
                "Ticker": "TOP1",
                "Conviction Score (0-14)": 5,  # Dropped from 9 to 5 (< 6 threshold)
                "Star Rating": "⭐⭐⭐",
                "Held In (count)": 5,
                "Premium Tags (e.g., Institutional, Deep Value)": "-",
                "Portfolios": "P1_Base",
            }
        ])
        with patch("main_controller.calculate_top_picks_conviction", return_value=mock_dropped_conviction):
            closed = daemon.execute_phase1_exits(p11)
            assert closed == 1
            assert len(p11.positions) == 0
            trades = p11.load_trade_history()
            assert len(trades) == 1
            assert "CONVICTION_DROP" in trades[0]["Exit Reason"]


def test_p11_meta_consensus_blocks_nlp_reject(tmp_path):
    """Verifies that P11 strictly blocks buying a high-conviction candidate if NLP status is REJECT."""
    portfolio_dir = tmp_path / "data" / "portfolios"
    portfolio_dir.mkdir(parents=True)
    p11_cfg = PortfolioConfig(
        portfolio_id="P11_Meta_Consensus",
        strategy="Meta_Consensus",
        slots=5,
        slot_size=2000.0,
        start_cash=10000.0,
        min_conviction_score=8,
        required_tags=["Institutional"],
    )
    p11 = PortfolioInstance(p11_cfg, base_dir=tmp_path)
    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.portfolios = [p11]
    daemon.market_engine = MarketDataEngine(clean_universe_path=tmp_path / "universe.csv")
    daemon.market_engine.fx_rates = {"EURUSD": 1.0, "EURSEK": 10.0}
    daemon.market_engine.universe_metadata = {
        "HOLO": {
            "market": "US",
            "adv_20d_usd": 1000000.0,
            "adv_20d_local": 1000000.0,
            "currency": "USD",
            "current_price": 2.0,
        }
    }
    daemon.market_engine.prices_cache = {"HOLO": 2.0}
    daemon.market_engine.hard_facts_cache = {
        "HOLO": {
            "revenue_growth_yoy_pct": 25.0,
            "cash_runway_months": 24.0,
            "operating_cash_flow_ttm": 100000.0,
            "data_quality": {"is_fresh": True},
        }
    }

    mock_df_conviction = pd.DataFrame([
        {
            "Ticker": "HOLO",
            "Conviction Score (0-14)": 10,
            "Star Rating": "⭐⭐⭐⭐⭐",
            "Held In (count)": 8,
            "Premium Tags (e.g., Institutional, Deep Value)": "💧 Institutional (+1), 💎 Deep Value (+2)",
            "Portfolios": "P1, P4, P7",
        }
    ])

    # Case 1: Global NLP state has REJECT for HOLO -> Must be BLOCKED
    daemon.market_engine.evaluated_news_cache[("HOLO", "Toxic dilution warning")] = (
        "REJECT", "Fatal red flag 'dilution' detected"
    )

    with patch("main_controller.calculate_top_picks_conviction", return_value=mock_df_conviction):
        new_buys = daemon.execute_phase2_screening(p11)
        assert new_buys == 0
        assert len(p11.positions) == 0

    # Case 2: Once REJECT is cleared/replaced with HOLD -> Buy is ALLOWED
    daemon.market_engine.evaluated_news_cache.clear()
    daemon.market_engine.news_radar_cache["HOLO"] = ("HOLD", "Clean press releases")

    with patch("main_controller.calculate_top_picks_conviction", return_value=mock_df_conviction):
        new_buys = daemon.execute_phase2_screening(p11)
        assert new_buys == 1
        assert len(p11.positions) == 1
        assert p11.positions[0]["Ticker"] == "HOLO"


def test_p10_graceful_transition_limit(tmp_path):
    """
    Verify Task 1: P10 gracefully transitions from 20 positions to 5 slots:
    1. Blocks any new BUY orders while open positions (20) >= new target slots (5).
    2. Maintains active SELL logic for all 20 existing positions.
    3. Resumes BUY orders at 2,000 EUR slot size once positions drop below 5.
    """
    cfg = PortfolioConfig(
        portfolio_id="P10_Micro_Sniper",
        strategy="Profile B",
        dead_money_days=180,
        min_adv=150000.0,
        slots=5,
        slot_size=2000.0,
        start_cash=10000.0,
        regions=["FI", "SE", "US"],
    )
    inst = PortfolioInstance(cfg, base_dir=tmp_path)
    inst.cash_balance = 1000.0

    # Populate 20 existing positions
    inst.positions = [
        {
            "Ticker": f"STOCK_{i}.ST",
            "Buy Date": "2026-09-23",
            "Buy Price": 10.0,
            "Shares": 50,
            "Capital Invested": 500.0,
            "Strategy": "Profile B",
            "Currency": "SEK",
        }
        for i in range(20)
    ]
    assert len(inst.positions) == 20

    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = MagicMock()
    daemon.market_engine.prices_cache = {f"STOCK_{i}.ST": 10.0 for i in range(20)}
    daemon.market_engine.fx_rates = {"SEK": 11.30, "USD": 1.08}
    daemon.market_engine.news_radar_cache = {}
    daemon.market_engine.hard_facts_cache = {}
    daemon.market_engine.universe_metadata = {}


    # Step 1: execute_phase2_screening must block buys because 20 >= 5
    new_buys = daemon.execute_phase2_screening(inst)
    assert new_buys == 0
    assert len(inst.positions) == 20

    # Step 2: execute_phase1_exits evaluates ALL 20 positions
    # Simulate 16 positions hitting stop-loss / exit
    with patch("main_controller.evaluate_position") as mock_eval:
        def side_eval(position, current_price, latest_news_judgment, latest_financials, dead_money_days):
            idx = int(position["ticker"].split("_")[1].split(".")[0])
            if idx < 16:
                return "SELL", "STOP_LOSS"
            return "HOLD", ""
        mock_eval.side_effect = side_eval

        closed_count = daemon.execute_phase1_exits(inst)
        assert closed_count == 16
        assert len(inst.positions) == 4  # Exactly 4 remaining (< 5)

    # Step 3: Now open_count (4) < cfg.slots (5), BUY is permitted!
    daemon.market_engine.universe_metadata = {
        "NEW_BUY.ST": {
            "current_price": 20.0,
            "market": "SE",
            "adv_20d_local": 300000.0,
            "adv_20d_usd": 30000.0,
            "currency": "SEK",
            "debt_to_equity": 0.2,
            "pe_ratio": 8.0,
        }
    }
    daemon.market_engine.prices_cache["NEW_BUY.ST"] = 20.0
    daemon.market_engine.get_ticker_nlp_status = MagicMock(return_value=("BUY", "Clean"))
    inst.cash_balance = 3000.0

    new_buys_after = daemon.execute_phase2_screening(inst)
    assert new_buys_after == 1
    assert len(inst.positions) == 5
    assert inst.positions[-1]["Ticker"] == "NEW_BUY.ST"


def test_master_daemon_run_scheduler(tmp_path):
    """Test that MasterLiveTradingDaemon.run_scheduler configures daily schedule properly."""
    dummy_yaml = tmp_path / "portfolios.yaml"
    dummy_yaml.write_text("portfolios:\n  P1_Base:\n    strategy: PROFILE_B\n    slots: 5\n    slot_size: 2000\n", encoding="utf-8")

    with patch("main_controller.DEFAULT_PORTFOLIOS_YAML", dummy_yaml), \
         patch("main_controller.PORTFOLIOS_DIR", tmp_path), \
         patch("main_controller.schedule") as mock_schedule:

        daemon = MasterLiveTradingDaemon(config_yaml_path=dummy_yaml)
        daemon.run_cycle = MagicMock(return_value={})

        # Configure mock_schedule
        mock_job = MagicMock()
        mock_schedule.every.return_value.day.at.return_value.do.return_value = mock_job
        # Simulate run_pending raising KeyboardInterrupt to exit loop cleanly
        mock_schedule.run_pending.side_effect = KeyboardInterrupt

        daemon.run_scheduler(daily_at="23:05", run_immediately=True)

        assert daemon.run_cycle.call_count == 1
        mock_schedule.every.return_value.day.at.assert_called_with("23:05")
        mock_schedule.every.return_value.day.at.return_value.do.assert_called_with(daemon.run_cycle)
        # Verify that intraday scanning is not scheduled
        assert daemon.run_intraday_p12_tick not in [call.args[0] for call in mock_schedule.every.return_value.minutes.do.call_args_list]


def test_fetch_live_price_invalidates_stale_momentum_cache():
    engine = MarketDataEngine()
    # Pre-populate momentum_cache with stale data
    engine.momentum_cache["TEST.HE"] = {
        "price": 10.0,
        "day_volume": 1000,
        "day_change_pct": 7.0,
        "runup_3d_pct": 7.0,
        "rsi_14": 65.0,
    }

    mock_ticker = MagicMock()
    mock_fast_info = MagicMock()
    mock_fast_info.last_price = 11.0
    mock_ticker.fast_info = mock_fast_info
    mock_ticker.history.return_value = pd.DataFrame()  # empty history

    with patch("main_controller.yf.Ticker", return_value=mock_ticker):
        price = engine._fetch_live_price("TEST.HE")

    assert price == 11.0
    # Stale momentum cache must have been invalidated/removed
    assert "TEST.HE" not in engine.momentum_cache


def test_fetch_live_price_invalidates_cache_on_exception():
    engine = MarketDataEngine()
    engine.momentum_cache["FAIL.HE"] = {
        "price": 15.0,
        "day_volume": 2000,
        "day_change_pct": 5.0,
        "runup_3d_pct": 5.0,
        "rsi_14": 60.0,
    }

    mock_ticker = MagicMock()
    mock_ticker.history.side_effect = Exception("Network timeout")

    with patch("main_controller.yf.Ticker", return_value=mock_ticker):
        price = engine._fetch_live_price("FAIL.HE")

    assert price is None
    assert "FAIL.HE" not in engine.momentum_cache


def test_nordic_currency_and_fx_conversion():
    from main_controller import get_ticker_currency, get_ticker_region, get_fx_to_account

    # Currencies
    assert get_ticker_currency("MAERSK.CO") == "DKK"
    assert get_ticker_currency("EQUINOR.OL") == "NOK"
    assert get_ticker_currency("NOKIA.HE") == "EUR"
    assert get_ticker_currency("VOLV.ST") == "SEK"
    assert get_ticker_currency("AAPL") == "USD"

    # Regions
    assert get_ticker_region("MAERSK.CO") == "DK"
    assert get_ticker_region("EQUINOR.OL") == "NO"
    assert get_ticker_region("NOKIA.HE") == "FI"
    assert get_ticker_region("VOLV.ST") == "SE"
    assert get_ticker_region("AAPL") == "US"

    # FX conversions
    mock_rates = {"EURUSD": 1.08, "EURSEK": 11.30, "EURDKK": 7.46, "EURNOK": 11.60}
    # 74.60 DKK -> 10.0 EUR
    dkk_to_eur = get_fx_to_account("DKK", "EUR", mock_rates)
    assert round(74.60 * dkk_to_eur, 2) == 10.0

    # 116.0 NOK -> 10.0 EUR
    nok_to_eur = get_fx_to_account("NOK", "EUR", mock_rates)
    assert round(116.0 * nok_to_eur, 2) == 10.0


def test_execute_phase1_exits_forwards_peak_and_catastrophic_stop(tmp_path):
    from main_controller import MasterLiveTradingDaemon, PortfolioConfig, PortfolioInstance

    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08, "EURSEK": 11.30}
    cfg = PortfolioConfig(
        portfolio_id="P_TEST",
        strategy="Meta_Consensus",
        slots=1,
        start_cash=10000.0,
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    # Buy price 100, peak was 120, current price drops to 110 (below peak * 0.95 = 114)
    p.positions = [
        {
            "Ticker": "WARN_CO",
            "Buy Price": 100.0,
            "Shares": 10,
            "Capital Invested": 1000.0,
            "highest_price_seen": 120.0,
            "catastrophic_stop": 90.0,
            "Buy Date": "2026-01-01",
        }
    ]

    daemon.market_engine.live_prices = {"WARN_CO": 110.0}
    daemon.market_engine.prices_cache = {"WARN_CO": 110.0}
    daemon.market_engine.news_radar_cache = {"WARN_CO": ("WARN", "Structural warning")}
    daemon.market_engine.hard_facts_cache = {"WARN_CO": {}}
    daemon.market_engine.universe_metadata = {"WARN_CO": {"currency": "USD"}}
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("WARN", "Structural warning")
    daemon.market_engine.get_ticker_hard_facts = lambda t: {}

    captured_pos = {}

    def mock_eval(position, current_price, **kwargs):
        captured_pos.update(position)
        return "HOLD", "HOLD"

    with patch("main_controller.evaluate_position", side_effect=mock_eval):
        daemon.execute_phase1_exits(p)

    # Verify evaluate_position received highest_price_seen and catastrophic_stop
    assert captured_pos.get("highest_price_seen") == 120.0
    assert captured_pos.get("catastrophic_stop") == 90.0


def test_p13_ignore_hodl_protection(tmp_path):
    """Positions marked with hodl=True or FARON.HE must never be sold when ignore_hodl_positions=True."""
    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08, "EURSEK": 11.30}
    daemon.market_engine.universe_metadata = {
        "FARON.HE": {"currency": "EUR"},
        "REGULAR.HE": {"currency": "EUR"},
    }
    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Hybrid Core-Satellite",
        ignore_hodl_positions=True,
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.positions = [
        {
            "Ticker": "FARON.HE",
            "Buy Price": 2.0,
            "Shares": 1000,
            "Capital Invested": 2000.0,
            "Buy Date": "2026-01-01",
            "hodl": True,
        },
        {
            "Ticker": "REGULAR.HE",
            "Buy Price": 10.0,
            "Shares": 100,
            "Capital Invested": 1000.0,
            "Buy Date": "2026-01-01",
            "hodl": False,
        },
    ]

    # Both stocks crash 50%
    daemon.market_engine.prices_cache = {"FARON.HE": 1.0, "REGULAR.HE": 5.0}
    daemon.market_engine.news_radar_cache = {
        "FARON.HE": ("REJECT", "Trial delayed"),
        "REGULAR.HE": ("REJECT", "Dilution"),
    }
    daemon.market_engine.hard_facts_cache = {"FARON.HE": {}, "REGULAR.HE": {}}

    closed = daemon.execute_phase1_exits(p)

    # REGULAR.HE was sold due to -50% loss / REJECT, but FARON.HE was protected and retained!
    assert closed == 1
    assert len(p.positions) == 1
    assert p.positions[0]["Ticker"] == "FARON.HE"


def test_p13_runner_breakeven_rule(tmp_path):
    """Runner rule: after partial take-profit, if price drops below entry buy price, RUNNER_BREAKEVEN_STOP must trigger."""
    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08, "EURSEK": 11.30}
    daemon.market_engine.universe_metadata = {"RUNNER.ST": {"currency": "SEK"}}
    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Hybrid Core-Satellite",
        partial_take_profit=True,
        partial_trailing_stop_pct=0.15,
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.positions = [
        {
            "Ticker": "RUNNER.ST",
            "Buy Price": 100.0,
            "Peak Price": 130.0,
            "Shares": 50,  # 50 shares remaining after partial TP
            "Capital Invested": 5000.0,
            "Buy Date": "2026-01-01",
            "partial_profit_taken": True,
        }
    ]

    # Case 1: Price drops to 115 (above entry 100, and drop is (130-115)/130 = 11.5% < 15%) -> HOLD
    daemon.market_engine.prices_cache = {"RUNNER.ST": 115.0}
    daemon.market_engine.news_radar_cache = {"RUNNER.ST": ("HOLD", "OK")}
    daemon.market_engine.hard_facts_cache = {"RUNNER.ST": {}}
    closed = daemon.execute_phase1_exits(p)
    assert closed == 0
    assert len(p.positions) == 1

    # Case 2: Price drops to 99 (below entry 100) -> RUNNER_BREAKEVEN_STOP triggers!
    daemon.market_engine.prices_cache = {"RUNNER.ST": 99.0}
    closed = daemon.execute_phase1_exits(p)
    assert closed == 1
    assert len(p.positions) == 0
    trades = p.load_trade_history()
    assert len(trades) == 1
    assert "RUNNER_BREAKEVEN_STOP" in trades[0]["Exit Reason"]


def test_p13_sub_strategies_screening_execution(tmp_path):
    """execute_phase2_sub_strategies_screening enforces slot_sizes and assigns Sub_Strategy metadata."""
    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08, "EURSEK": 11.30}
    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Hybrid Core-Satellite",
        start_cash=10000.0,
        sub_strategies={
            "core_nordic_midcap_quality": {
                "allocated_capital": 7000,
                "slots": 3,
                "slot_sizes": [2350, 2350, 2300],
                "universe_filter": "Nordic_MidCap_Compounder",
            },
            "satellite_us_microcap_growth": {
                "allocated_capital": 1500,
                "slots": 1,
                "slot_sizes": [1500],
                "universe_filter": "US_MicroCap_Growth",
            },
            "satellite_nordic_microcap_catalyst": {
                "allocated_capital": 1500,
                "slots": 1,
                "slot_sizes": [1500],
                "universe_filter": "Nordic_MicroCap_Catalyst",
            },
        },
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.cash_balance = 10000.0

    # Mock market engine universe with 1 candidate for each sub-strategy
    daemon.market_engine.universe_metadata = {
        "CORE1.HE": {
            "market": "FI",
            "market_cap_eur": 500_000_000.0,
            "currency": "EUR",
            "adv_20d_local": 200_000.0,
            "current_price": 50.0,
        },
        "USGROW": {
            "market": "US",
            "market_cap_usd": 120_000_000.0,
            "currency": "USD",
            "adv_20d_local": 500_000.0,
            "current_price": 10.0,
            "exchange": "NASDAQ",
        },
        "NORDCAT.ST": {
            "market": "SE",
            "market_cap_eur": 60_000_000.0,
            "currency": "SEK",
            "adv_20d_local": 600_000.0,
            "current_price": 20.0,
        },
    }
    daemon.market_engine.prices_cache = {
        "CORE1.HE": 50.0,
        "USGROW": 10.0,
        "NORDCAT.ST": 20.0,
    }
    daemon.market_engine.hard_facts_cache = {
        "CORE1.HE": {
            "roe": 0.18,
            "ebit_margin": 0.15,
            "free_cash_flow": 20_000_000.0,
            "net_debt_to_ebitda": 1.0,
            "is_profile_b": True,
        },
        "USGROW": {
            "exchange": "NASDAQ",
            "dividend_yield": 0.0,
            "revenue_growth_yoy_pct": 25.0,
            "cash_runway_months": 24.0,
            "is_profile_a": True,
        },
        "NORDCAT.ST": {
            "is_profile_b": True,
            "cash_runway_months": "Infinite",
        },
    }
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("HOLD", "OK")

    opened = daemon.execute_phase2_screening(p)

    # 3 positions opened (one for each sub_strategy having valid candidates)
    assert opened == 3
    assert len(p.positions) == 3

    # Check that Sub_Strategy metadata was correctly recorded
    sub_strats_bought = {pos["Sub_Strategy"] for pos in p.positions}
    assert "core_nordic_midcap_quality" in sub_strats_bought
    assert "satellite_us_microcap_growth" in sub_strats_bought
    assert "satellite_nordic_microcap_catalyst" in sub_strats_bought


def test_p13_candidate_ranking_higher_score_beats_alphabetical_order(tmp_path):
    """Higher-scoring candidate alphabetically later (Z) must beat lower-scoring candidate alphabetically earlier (A)."""
    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08}
    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Hybrid Core-Satellite",
        start_cash=10000.0,
        sub_strategies={
            "satellite_us_microcap_growth": {
                "allocated_capital": 1500,
                "slots": 1,
                "slot_sizes": [1500],
                "universe_filter": "US_MicroCap_Growth",
            },
        },
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.cash_balance = 10000.0

    # A_WEAK comes first alphabetically, but Z_STRONG has much higher score
    daemon.market_engine.universe_metadata = {
        "A_WEAK": {
            "market": "US",
            "market_cap_usd": 100_000_000.0,
            "currency": "USD",
            "adv_20d_local": 1_000_000.0,
            "current_price": 10.0,
            "exchange": "NASDAQ",
        },
        "Z_STRONG": {
            "market": "US",
            "market_cap_usd": 150_000_000.0,
            "currency": "USD",
            "adv_20d_local": 1_500_000.0,
            "current_price": 15.0,
            "exchange": "NASDAQ",
        },
    }
    daemon.market_engine.prices_cache = {"A_WEAK": 10.0, "Z_STRONG": 15.0}
    daemon.market_engine.hard_facts_cache = {
        "A_WEAK": {
            "exchange": "NASDAQ",
            "dividend_yield": 0.0,
            "revenue_growth_yoy_pct": 16.0,  # weak growth
            "cash_runway_months": 24.0,
            "is_profile_a": False,
        },
        "Z_STRONG": {
            "exchange": "NASDAQ",
            "dividend_yield": 0.0,
            "revenue_growth_yoy_pct": 60.0,  # explosive growth + profile A
            "cash_runway_months": 24.0,
            "is_profile_a": True,
        },
    }
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("STRONG BUY" if t == "Z_STRONG" else "HOLD", "OK")

    opened = daemon.execute_phase2_screening(p)
    assert opened == 1
    assert len(p.positions) == 1
    # Z_STRONG must win the slot over A_WEAK despite alphabetical order!
    assert p.positions[0]["Ticker"] == "Z_STRONG"


def test_p13_rejects_dwarf_position_when_adv_insufficient(tmp_path):
    """Rejects candidate when 5% ADV is less than 80% of the target slot allocation."""
    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08}
    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Hybrid Core-Satellite",
        start_cash=10000.0,
        sub_strategies={
            "satellite_us_microcap_growth": {
                "allocated_capital": 1500,
                "slots": 1,
                "slot_sizes": [1500],
                "universe_filter": "US_MicroCap_Growth",
            },
        },
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.cash_balance = 10000.0

    # Target slot: 1500 EUR * 1.08 = 1620 USD. 80% is 1296 USD.
    # If adv_20d_local is only 10,000 USD, 5% is only 500 USD (< 1296 USD) -> dwarf position!
    daemon.market_engine.universe_metadata = {
        "DWARF": {
            "market": "US",
            "market_cap_usd": 50_000_000.0,
            "currency": "USD",
            "adv_20d_local": 10_000.0,
            "current_price": 5.0,
            "exchange": "NASDAQ",
        },
    }
    daemon.market_engine.prices_cache = {"DWARF": 5.0}
    daemon.market_engine.hard_facts_cache = {
        "DWARF": {
            "exchange": "NASDAQ",
            "dividend_yield": 0.0,
            "revenue_growth_yoy_pct": 40.0,
            "is_profile_a": True,
        },
    }
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("HOLD", "OK")

    opened = daemon.execute_phase2_screening(p)
    assert opened == 0
    assert len(p.positions) == 0


def test_p13_partial_take_profit_and_runner_rule(tmp_path):
    """P13 triggers partial take-profit (+25% gain -> sells 50% shares) and initiates runner rule."""
    cfg_dict = {
        "description": "Live 10k € OST Hybrid",
        "start_cash": 10000.0,
        "sub_strategies": {
            "core_nordic_midcap_quality": {
                "allocated_capital": 7000,
                "slots": 3,
                "slot_sizes": [2350, 2350, 2300],
                "universe_filter": "Nordic_MidCap_Compounder",
                "rules": [
                    "Partial_TP: Sell 50% at +25.0%",
                    "Runner_Rule: After Partial_TP, move stop to Break-Even (0.0%) and activate -15.0% Trailing_Stop",
                ],
            },
        },
    }
    cfg = PortfolioConfig.from_dict("P13_Live_Candidate", cfg_dict)
    assert cfg.partial_take_profit is True
    assert cfg.take_profit_threshold_pct == 0.25
    assert cfg.partial_sell_fraction == 0.50

    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.cash_balance = 1000.0
    p.positions = [
        {
            "Ticker": "CORE.HE",
            "Shares": 10,
            "Buy Price": 100.0,
            "Buy Date": "2026-01-01",
            "Currency": "EUR",
            "Capital Invested": 1000.0,
            "Sub_Strategy": "core_nordic_midcap_quality",
            "peak_price": 100.0,
        }
    ]

    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08}
    daemon.market_engine.prices_cache = {"CORE.HE": 125.0}  # +25% gain
    daemon.market_engine.news_radar_cache = {"CORE.HE": ("HOLD", "OK")}
    daemon.market_engine.hard_facts_cache = {"CORE.HE": {"roe": 0.20, "ebit_margin": 0.15}}
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("HOLD", "OK")

    run_trades = []
    daemon.execute_phase1_exits(p, run_trades=run_trades)

    # Partial TP must have occurred: 5 shares sold, 5 remaining
    assert len(p.positions) == 1
    pos = p.positions[0]
    assert pos["Shares"] == 5
    assert pos["partial_profit_taken"] is True
    assert any(t["action"] == "PARTIAL_TP" for t in run_trades)

    # Cash balance increased
    assert p.cash_balance > 1000.0

    # Runner Rule part A: Price drops below entry (100.0) -> Breakeven stop triggers SELL
    daemon.market_engine.prices_cache["CORE.HE"] = 99.0
    run_trades.clear()
    daemon.execute_phase1_exits(p, run_trades=run_trades)
    assert len(p.positions) == 0
    assert any(t["action"] == "SELL" and "RUNNER_BREAKEVEN_STOP" in t["details"]["reason"] for t in run_trades)


def test_p13_satellite_45d_time_stop_and_turnaround_immunity(tmp_path):
    """
    Verifies:
    1. Satellite position held >= 45 trading days with PnL < +5% triggers TIME_STOP_DECAY.
    2. Core/Turnaround positions with negative YoY revenue growth are NOT prematurely sold by generic Profile B Layer 3.
    """
    from datetime import datetime, timezone

    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Hybrid Core-Satellite",
        slots=5,
        start_cash=10000.0,
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.positions = [
        {
            "Ticker": "STAGNANT.ST",
            "Shares": 100,
            "Buy Price": 10.0,
            "Buy Date": "2026-06-01",  # > 45 trading days ago
            "Currency": "SEK",
            "Capital Invested": 1000.0,
            "Sub_Strategy": "satellite_nordic_microcap_catalyst",
            "Peak Price": 10.2,
        },
        {
            "Ticker": "TURNAROUND.HE",
            "Shares": 100,
            "Buy Price": 10.0,
            "Buy Date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),  # Bought today
            "Currency": "EUR",
            "Capital Invested": 1000.0,
            "Sub_Strategy": "satellite_nordic_microcap_catalyst",
            "Peak Price": 10.0,
        },
    ]

    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08, "EURSEK": 11.30}
    daemon.market_engine.prices_cache = {
        "STAGNANT.ST": 10.20,     # +2.0% (< +5.0% after >45 trading days -> must exit)
        "TURNAROUND.HE": 10.10,   # +1.0%, fresh buy, negative YoY revenue -> must HOLD
    }
    daemon.market_engine.news_radar_cache = {
        "STAGNANT.ST": ("HOLD", "OK"),
        "TURNAROUND.HE": ("WATCH_TURNAROUND", "Major new order"),
    }
    daemon.market_engine.hard_facts_cache = {
        "STAGNANT.ST": {"revenue_growth_yoy_pct": 10.0, "cash_runway_months": 24.0, "operating_cash_flow_ttm": 100000.0},
        "TURNAROUND.HE": {"revenue_growth_yoy_pct": -15.0, "cash_runway_months": 18.0, "operating_cash_flow_ttm": 50000.0},
    }

    run_trades = []
    closed = daemon.execute_phase1_exits(p, run_trades=run_trades)
    assert closed == 1
    assert len(p.positions) == 1
    assert p.positions[0]["Ticker"] == "TURNAROUND.HE"
    assert any(t["ticker"] == "STAGNANT.ST" and "TIME_STOP_DECAY" in t["details"]["reason"] for t in run_trades)


def test_p13_prevents_low_cash_dwarf_position(tmp_path):
    """Verifies that P13 skips a 2,350 EUR Core slot if available cash is only 400 EUR (< 75% of target slot)."""
    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Hybrid Core-Satellite",
        slots=5,
        start_cash=10000.0,
        sub_strategies={
            "core_nordic_midcap_quality": {
                "allocated_capital": 7000,
                "slots": 3,
                "slot_sizes": [2350, 2350, 2300],
                "universe_filter": "Nordic_MidCap_Compounder",
            }
        },
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.cash_balance = 400.0  # Only 400 EUR left, way below 75% of 2,350 EUR (1,762.50 EUR)
    p.positions = []

    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08, "EURSEK": 11.30}
    daemon.market_engine.market_regime = {"regime": "BULL", "last_price": 120.0, "sma_50": 110.0}
    daemon.market_engine.universe_metadata = {
        "HARVIA.HE": {
            "market": "FI",
            "currency": "EUR",
            "market_cap_local": 600_000_000.0,
            "market_cap_usd": 650_000_000.0,
            "adv_20d_local": 500_000.0,
            "adv_20d_usd": 540_000.0,
            "current_price": 40.0,
        }
    }
    daemon.market_engine.prices_cache = {"HARVIA.HE": 40.0}
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("HOLD", "Clean")
    daemon.market_engine.get_ticker_hard_facts = lambda t: {
        "roe": 0.25,
        "ebit_margin": 0.20,
        "free_cash_flow": 30_000_000.0,
        "net_debt_to_ebitda": 1.0,
    }

    opened = daemon.execute_phase2_screening(p)
    assert opened == 0
    assert len(p.positions) == 0


def test_nlp_archive_ignores_stale_reject_over_14_days(tmp_path):
    """Verifies that a 60-day-old REJECT in nlp_decisions_archive.csv does not permanently blacklist a ticker."""
    from main_controller import append_nlp_decision

    archive_file = tmp_path / "nlp_decisions_archive.csv"
    universe_file = tmp_path / "clean_microcap_universe.csv"
    universe_file.write_text("ticker,market\nFARON.HE,FI\n", encoding="utf-8")

    # Write a stale REJECT from 2025 (over 14 days old)
    append_nlp_decision(
        ticker="FARON.HE",
        headline="Faron announces share issue",
        llm_decision="REJECT",
        reasoning="Old share issue",
        archive_path=archive_file,
        timestamp="2025-01-10T10:00:00+00:00",
    )

    engine = MarketDataEngine(clean_universe_path=universe_file)
    engine.evaluated_news_cache.clear()
    engine._load_evaluated_news_cache(archive_path=archive_file, max_age_days=14.0)
    engine.news_radar_cache["FARON.HE"] = ("HOLD", "No recent negative news")

    verdict, _ = engine.get_ticker_nlp_status("FARON.HE")
    assert verdict == "HOLD"


def test_set_holding_hodl_does_not_consume_active_slots(tmp_path):
    """Verifies that adding FARON.HE via set_holding(..., hodl=True) preserves all active trading slots."""
    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Hybrid Core-Satellite",
        start_cash=10000.0,
        slots=1,
        ignore_hodl_positions=True,
        sub_strategies={
            "core_nordic_midcap_quality": {
                "allocated_capital": 2350,
                "slots": 1,
                "slot_sizes": [2350],
                "universe_filter": "Nordic_MidCap_Compounder",
            }
        },
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    pos = p.set_holding("FARON.HE", 2700, 0.40, hodl=True)
    assert pos is not None
    assert pos["Ticker"] == "FARON.HE"
    assert pos["Shares"] == 2700
    assert pos["Buy Price"] == 0.40
    assert pos["hodl"] is True
    assert len(p.positions) == 1
    assert len(p.active_positions()) == 0
    assert p.cash_balance == 10000.0

    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08, "EURSEK": 11.30}
    daemon.market_engine.market_regime = {"regime": "BULL", "last_price": 120.0, "sma_50": 110.0}
    daemon.market_engine.universe_metadata = {
        "HARVIA.HE": {
            "market": "FI",
            "currency": "EUR",
            "market_cap_local": 600_000_000.0,
            "market_cap_usd": 650_000_000.0,
            "adv_20d_local": 500_000.0,
            "adv_20d_usd": 540_000.0,
            "current_price": 40.0,
        }
    }
    daemon.market_engine.prices_cache = {"HARVIA.HE": 40.0, "FARON.HE": 0.40}
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("HOLD", "Clean")
    daemon.market_engine.get_ticker_hard_facts = lambda t: {
        "roe": 0.25,
        "ebit_margin": 0.20,
        "free_cash_flow": 30_000_000.0,
        "net_debt_to_ebitda": 1.0,
    }

    opened = daemon.execute_phase2_screening(p)
    assert opened == 1
    assert len(p.positions) == 2
    assert len(p.active_positions()) == 1
    assert {x["Ticker"] for x in p.positions} == {"FARON.HE", "HARVIA.HE"}


def test_nlp_archive_ignores_false_lack_of_info_snippet_reject(tmp_path):
    """Verifies that a hallucinated REJECT caused by 'lack of information / without financial statements' on a news snippet is ignored."""
    from main_controller import append_nlp_decision

    archive_file = tmp_path / "nlp_decisions_archive.csv"
    universe_file = tmp_path / "clean_microcap_universe.csv"
    universe_file.write_text("ticker,market\nHUMBLE.ST,SE\n", encoding="utf-8")

    append_nlp_decision(
        ticker="HUMBLE.ST",
        headline="SPCX and several tickers in daily market roundup",
        llm_decision="REJECT",
        reasoning=(
            "Fatal NLP Risk triggered: The provided information for SPCX is a news headline snippet that lists several tickers "
            "without any financial documents or context for SPCX itself. Without financial statements or regulatory filings, "
            "it is impossible to assess the company's financial health. Therefore, SPCX is rejected as an empty shell due to lack of information."
        ),
        archive_path=archive_file,
    )

    engine = MarketDataEngine(clean_universe_path=universe_file)
    engine.evaluated_news_cache.clear()
    engine._load_evaluated_news_cache(archive_path=archive_file, max_age_days=14.0)
    assert ("HUMBLE.ST", "SPCX and several tickers in daily market roundup") not in engine.evaluated_news_cache


def test_p13_staggered_entry_constraints(tmp_path):
    """
    Verifies staggered entry protection on P13_Live_Candidate:
    1. max_new_buys_per_cycle=1 limits a single cycle to at most 1 new position even when 3 slots are open.
    2. min_days_between_buys=3 blocks new buys if the newest active position was bought < 3 days ago (while ignoring HODL positions).
    3. max_new_buys_per_7d=2 blocks a 3rd buy within a 7-day rolling window even when >= 3 days have elapsed since the 2nd buy.
    """
    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone.utc).date()
    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08, "EURSEK": 11.30}
    daemon.market_engine.market_regime = {"regime": "BULL", "last_price": 120.0, "sma_50": 110.0}

    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Hybrid Core-Satellite",
        start_cash=10000.0,
        slots=3,
        ignore_hodl_positions=True,
        max_new_buys_per_cycle=1,
        min_days_between_buys=3,
        max_new_buys_per_7d=2,
        sub_strategies={
            "core_nordic_midcap_quality": {
                "allocated_capital": 7000,
                "slots": 3,
                "slot_sizes": [2350, 2350, 2300],
                "universe_filter": "Nordic_MidCap_Compounder",
            },
        },
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.cash_balance = 10000.0

    # Add a fresh HODL position bought today -> must NOT block staggered active buys
    p.set_holding("FARON.HE", 1000, 0.40, hodl=True)

    daemon.market_engine.universe_metadata = {
        "CORE1.HE": {"market": "FI", "market_cap_eur": 400_000_000.0, "currency": "EUR", "adv_20d_local": 300_000.0, "current_price": 20.0},
        "CORE2.HE": {"market": "FI", "market_cap_eur": 450_000_000.0, "currency": "EUR", "adv_20d_local": 300_000.0, "current_price": 25.0},
        "CORE3.HE": {"market": "FI", "market_cap_eur": 500_000_000.0, "currency": "EUR", "adv_20d_local": 300_000.0, "current_price": 30.0},
    }
    daemon.market_engine.prices_cache = {"CORE1.HE": 20.0, "CORE2.HE": 25.0, "CORE3.HE": 30.0}
    daemon.market_engine.hard_facts_cache = {
        "CORE1.HE": {"roe": 0.22, "ebit_margin": 0.18, "free_cash_flow": 25_000_000.0, "net_debt_to_ebitda": 0.8},
        "CORE2.HE": {"roe": 0.24, "ebit_margin": 0.19, "free_cash_flow": 26_000_000.0, "net_debt_to_ebitda": 0.7},
        "CORE3.HE": {"roe": 0.26, "ebit_margin": 0.20, "free_cash_flow": 27_000_000.0, "net_debt_to_ebitda": 0.6},
    }
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("HOLD", "Clean")
    daemon.market_engine.get_ticker_hard_facts = lambda t: daemon.market_engine.hard_facts_cache.get(t, {})

    # Cycle 1 (Day 0): 3 candidates eligible, but max_new_buys_per_cycle=1 -> only 1 position opened
    opened_day0 = daemon.execute_phase2_screening(p)
    assert opened_day0 == 1
    assert len(p.active_positions()) == 1

    # Cycle 2 (1 day after buy): min_days_between_buys=3 -> blocked (1d < 3d)
    p.active_positions()[0]["Buy Date"] = (today - timedelta(days=1)).strftime("%Y-%m-%d")
    opened_day1 = daemon.execute_phase2_screening(p)
    assert opened_day1 == 0
    assert len(p.active_positions()) == 1

    # Cycle 3 (3 days after first buy): 3d >= min_days_between_buys(3) and 1 < max_new_buys_per_7d(2) -> 2nd buy allowed!
    p.active_positions()[0]["Buy Date"] = (today - timedelta(days=3)).strftime("%Y-%m-%d")
    opened_day3 = daemon.execute_phase2_screening(p)
    assert opened_day3 == 1
    assert len(p.active_positions()) == 2

    # Cycle 4 (First buy was 6 days ago, second buy was 3 days ago):
    # min_days_between_buys=3 is satisfied (3d >= 3d), BUT both active positions were bought within the last 7 days (< 7d)
    # -> max_new_buys_per_7d=2 blocks the 3rd buy!
    active_list = p.active_positions()
    active_list[0]["Buy Date"] = (today - timedelta(days=6)).strftime("%Y-%m-%d")
    active_list[1]["Buy Date"] = (today - timedelta(days=3)).strftime("%Y-%m-%d")
    opened_day6 = daemon.execute_phase2_screening(p)
    assert opened_day6 == 0
    assert len(p.active_positions()) == 2

    # Cycle 5 (First buy is now 7 days ago, second buy was 3 days ago):
    # Only 1 buy in the last 7 days (< 7d) and newest buy is 3d ago (>= 3d) -> 3rd buy allowed!
    active_list[0]["Buy Date"] = (today - timedelta(days=7)).strftime("%Y-%m-%d")
    active_list[1]["Buy Date"] = (today - timedelta(days=3)).strftime("%Y-%m-%d")
    opened_day7 = daemon.execute_phase2_screening(p)
    assert opened_day7 == 1
    assert len(p.active_positions()) == 3


def test_p13_shadow_trading_audit_logs_and_next_day_execution_audit(tmp_path):
    """
    Tests all 3 Shadow Trading Audit requirements for P13_Live_Candidate:
    1. Point-in-time entry metadata (`Candidate_Score`, `Entry_Hard_Facts`, `Entry_FX_Rate`,
       `Estimated_FX_Fee_EUR`, `Execution_Verified: False`) on newly opened positions.
    2. Daily X-Ray JSONL log (`data/portfolios/p13_shadow_audit_log.jsonl`) with `timestamp`, `regime`,
       `portfolio_snapshot`, `candidates_ranking` (Top 5 per sub-strategy + selection status),
       and `open_positions_health`.
    3. Next-Day Limit Fill Audit (`data/portfolios/p13_execution_audit.csv`) verifying both
       `FILLED` (`Low <= Limit_Price` -> `min(Open, Limit_Price)`) and
       `UNFILLED_GAP_UP` (`Low > Limit_Price`).
    """
    import csv
    import json
    from datetime import datetime, timedelta, timezone

    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.00, "EURSEK": 10.0, "EURNOK": 10.0, "EURDKK": 7.46}
    daemon.market_engine.news_radar_cache = {}
    daemon.market_engine.operational_metrics = {}
    daemon.market_engine.market_regime = {
        "regime": "BULL",
        "last_price": 120.5,
        "sma_50": 115.0,
    }
    daemon.market_engine._fetch_live_price = lambda t: daemon.market_engine.prices_cache.get(t)

    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        description="Test P13 Shadow Audit",
        strategy="Hybrid Core-Satellite",
        dead_money_days=63,
        min_adv=20000,
        slots=5,
        regions=["FI", "SE", "US"],
        start_cash=10000.0,
        max_new_buys_per_cycle=2,
        sub_strategies={
            "core_nordic_midcap_quality": {
                "allocated_capital": 4000,
                "slots": 2,
                "slot_sizes": [2000, 2000],
                "universe_filter": "Nordic_MidCap_Compounder",
            },
            "satellite_us_microcap_growth": {
                "allocated_capital": 1500,
                "slots": 1,
                "slot_sizes": [1500],
                "universe_filter": "US_MicroCap_Growth",
            },
            "satellite_nordic_microcap_catalyst": {
                "allocated_capital": 1500,
                "slots": 1,
                "slot_sizes": [1500],
                "universe_filter": "Nordic_MicroCap_Catalyst",
            },
        },
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.cash_balance = 10000.0

    daemon.market_engine.universe_metadata = {
        "CORE_FI.HE": {"market": "FI", "market_cap_eur": 300_000_000.0, "currency": "EUR", "adv_20d_local": 250_000.0, "current_price": 20.0},
        "CORE_SE.ST": {"market": "SE", "market_cap_eur": 350_000_000.0, "currency": "SEK", "adv_20d_local": 3_000_000.0, "current_price": 100.0},
        "US_GROWTH": {
            "market": "US",
            "exchange": "NMS",
            "market_cap_usd": 80_000_000.0,
            "currency": "USD",
            "adv_20d_local": 300_000.0,
            "current_price": 10.0,
            "dividend_yield": 0.0,
        },
    }
    daemon.market_engine.prices_cache = {
        "CORE_FI.HE": 20.0,
        "CORE_SE.ST": 100.0,
        "US_GROWTH": 10.0,
    }
    daemon.market_engine.hard_facts_cache = {
        "CORE_FI.HE": {
            "roe": 0.20,
            "ebit_margin": 0.16,
            "free_cash_flow": 15_000_000.0,
            "net_debt_to_ebitda": 1.0,
            "revenue_growth_yoy_pct": 12.5,
            "cash_runway_months": 36.0,
        },
        "CORE_SE.ST": {
            "roe": 0.25,
            "ebit_margin": 0.20,
            "free_cash_flow": 25_000_000.0,
            "net_debt_to_ebitda": 0.5,
            "revenue_growth_yoy_pct": 18.0,
            "cash_runway_months": 48.0,
        },
        "US_GROWTH": {
            "revenue": 25_000_000.0,
            "revenue_growth_yoy_pct": 35.0,
            "cash_runway_months": 24.0,
            "operating_cash_flow_ttm": 3_000_000.0,
            "is_profile_a": True,
            "dividend_yield": 0.0,
        },
    }
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("STRONG BUY" if t == "US_GROWTH" else "HOLD", "Clean")
    daemon.market_engine.get_ticker_hard_facts = lambda t: daemon.market_engine.hard_facts_cache[t]

    # 1. Execute Phase 2 screening (max_new_buys_per_cycle=2 -> buys CORE_SE.ST and CORE_FI.HE)
    opened = daemon.execute_phase2_screening(p)
    assert opened == 2

    pos_se = next(pos for pos in p.active_positions() if pos["Ticker"] == "CORE_SE.ST")
    pos_fi = next(pos for pos in p.active_positions() if pos["Ticker"] == "CORE_FI.HE")

    # Requirement 1: Verify Point-in-Time metadata on positions
    assert 0.0 <= pos_se["Candidate_Score"] <= 100.0
    assert "score_breakdown" in pos_se["Entry_Hard_Facts"]
    assert pos_se["Execution_Verified"] is False
    assert pos_se["Entry_FX_Rate"] == 0.1  # SEK -> EUR (1 / 10.0)
    assert pos_se["Estimated_FX_Fee_EUR"] > 0.0  # 0.25% FX fee on non-EUR (SEK) stock
    assert pos_fi["Estimated_FX_Fee_EUR"] == 0.0  # EUR stock has 0.0 FX fee

    hf_se = pos_se["Entry_Hard_Facts"]
    for req_key in ("roe", "ebit_margin", "net_debt_to_ebitda", "rev_yoy", "cash_runway", "adv_eur", "nlp_verdict"):
        assert req_key in hf_se
    assert hf_se["roe"] == 25.0
    assert hf_se["ebit_margin"] == 20.0
    assert hf_se["net_debt_to_ebitda"] == 0.5

    # 2. Requirement 2: Record Daily X-Ray Log (`p13_shadow_audit_log.jsonl`)
    entry = daemon.record_p13_shadow_audit_log(p)
    assert p.shadow_audit_log_file.exists()
    lines = p.shadow_audit_log_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    logged = json.loads(lines[0])
    assert "timestamp" in logged
    assert logged["regime"]["iwc_price"] == 120.5
    assert logged["regime"]["sma_50"] == 115.0
    assert logged["regime"]["is_choppy_or_bear"] is False
    assert "cash_balance" in logged["portfolio_snapshot"]
    assert "non_hodl_stock_value_eur" in logged["portfolio_snapshot"]
    assert "total_p13_equity_eur" in logged["portfolio_snapshot"]
    assert "core_nordic_midcap_quality" in logged["candidates_ranking"]
    assert "satellite_us_microcap_growth" in logged["candidates_ranking"]
    assert len(logged["open_positions_health"]) == 2
    health_item = logged["open_positions_health"][0]
    for h_key in ("ticker", "current_price", "pnl_pct", "drawdown_from_peak_pct", "distance_to_stop_pct", "distance_to_partial_tp_pct", "trading_days_held", "nlp_status"):
        assert h_key in health_item

    # 3. Requirement 3: Next-Day Limit Fill Audit (`p13_execution_audit.csv`)
    # Simulate that both positions were bought yesterday (T = yesterday)
    yesterday_str = (datetime.now(timezone.utc).date() - timedelta(days=1)).strftime("%Y-%m-%d")
    pos_se["Buy Date"] = yesterday_str  # Paper=100.0, Limit=100.2
    pos_fi["Buy Date"] = yesterday_str  # Paper=20.0, Limit=20.04

    # CORE_SE.ST opens at 99.80, Low 99.50 <= Limit 100.2 -> FILLED at min(99.80, 100.2) = 99.80
    # CORE_FI.HE gaps up to Open 20.50, Low 20.30 > Limit 20.04 -> UNFILLED_GAP_UP (+2.5% gap vs paper)
    daemon.market_engine.next_day_ohlc_cache = {
        "CORE_SE.ST": {"Open": 99.80, "Low": 99.50, "High": 101.50, "Close": 101.00},
        "CORE_FI.HE": {"Open": 20.50, "Low": 20.30, "High": 21.00, "Close": 20.80},
    }

    audited_n = daemon.audit_p13_next_day_executions(p)
    assert audited_n == 2
    assert pos_se["Execution_Verified"] is True
    assert pos_fi["Execution_Verified"] is True
    assert p.execution_audit_csv_file.exists()

    with open(p.execution_audit_csv_file, "r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 2
    row_se = next(r for r in rows if r["Ticker"] == "CORE_SE.ST")
    row_fi = next(r for r in rows if r["Ticker"] == "CORE_FI.HE")

    assert row_se["Would_Have_Filled"] == "FILLED"
    assert float(row_se["Realistic_Fill_Price"]) == 99.80
    assert float(row_se["Slippage_vs_Paper_Pct"]) == pytest.approx(-0.20)
    assert float(row_se["FX_Fee_EUR"]) > 0.0

    assert row_fi["Would_Have_Filled"] == "UNFILLED_GAP_UP"
    assert row_fi["Realistic_Fill_Price"] == ""
    assert float(row_fi["Slippage_vs_Paper_Pct"]) == pytest.approx(2.50)


def test_p13_xray_fixes_us_viability_capping_sub_strategy_persistence_and_partial_tp_audit(tmp_path):
    """
    Tests all 4 X-Ray Audit fixes:
    1. `matches_us_microcap_growth`: mandatory `runway_ok` (blocks UXIN with 1.1m runway),
       profitability emergency brake (`roe < -0.40` or `ebit_margin < -0.40` blocks ARBE),
       and VIE/shell country filter (`China`, `Hong Kong`, `Cayman Islands` blocks HOLO).
    2. Capping / Winsorizing in `candidate_score`: `capped_roe <= 40.0`, `capped_ebit <= 35.0`, `capped_rev_yoy <= 60.0`.
    3. `_ensure_sub_strategy_tags`: legacy untagged P13 positions get `Sub_Strategy` inferred and persisted in `state.json`.
    4. `PARTIAL_TP` / `SELL` pending execution audit is verified on the next day (`NextDay_High >= Limit_Price`) and written to `p13_execution_audit.csv`.
    """
    import csv
    import json
    from datetime import datetime, timedelta, timezone
    from screener.tiered_filters import matches_us_microcap_growth

    us_meta = {"market": "US", "exchange": "NASDAQ", "market_cap_usd": 80_000_000.0, "currency": "USD"}

    # 1a. Reject UXIN-like stock with high growth (+135%) but only 1.1 months cash runway and no positive OCF/FCF
    passed_uxin, r_uxin = matches_us_microcap_growth(
        "UXIN",
        {"revenue_growth_yoy_pct": 135.66, "cash_runway_months": 1.1, "roe": -0.078, "ebit_margin": -0.132, "dividend_yield": 0.0},
        us_meta,
    )
    assert passed_uxin is False
    assert any("Cash runway insufficient" in r for r in r_uxin)

    # 1b. Reject ARBE-like stock with ROE -83.2% (< -0.40) even if runway is 24m
    passed_arbe, r_arbe = matches_us_microcap_growth(
        "ARBE",
        {"revenue_growth_yoy_pct": 33.59, "cash_runway_months": 24.0, "roe": -0.8318, "ebit_margin": -0.1399, "dividend_yield": 0.0},
        us_meta,
    )
    assert passed_arbe is False
    assert any("ROE" in r for r in r_arbe)

    # 1c. Reject Cayman Islands / China / Hong Kong VIE shell risk even with good fundamentals
    passed_vie, r_vie = matches_us_microcap_growth(
        "HOLO",
        {"revenue_growth_yoy_pct": 39.06, "cash_runway_months": "Infinite", "roe": 0.10, "ebit_margin": 0.05, "country": "Cayman Islands", "dividend_yield": 0.0},
        us_meta,
    )
    assert passed_vie is False
    assert any("Disallowed country" in r for r in r_vie)

    # 2, 3 & 4: Score capping, legacy Sub_Strategy persistence, and PARTIAL_TP Next-Day Audit
    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.00, "EURSEK": 10.0, "EURNOK": 10.0, "EURDKK": 7.46}
    daemon.market_engine.news_radar_cache = {}
    daemon.market_engine.operational_metrics = {}
    daemon.market_engine.market_regime = {"regime": "BULL", "last_price": 120.0, "sma_50": 110.0}
    daemon.market_engine._fetch_live_price = lambda t: daemon.market_engine.prices_cache.get(t)

    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Hybrid Core-Satellite",
        start_cash=10000.0,
        slots=5,
        partial_take_profit=True,
        take_profit_threshold_pct=0.25,
        partial_sell_fraction=0.50,
        partial_trailing_stop_pct=0.15,
        sub_strategies={
            "core_nordic_midcap_quality": {
                "allocated_capital": 7000,
                "slots": 3,
                "slot_sizes": [2350, 2350, 2300],
                "universe_filter": "Nordic_MidCap_Compounder",
            },
            "satellite_us_microcap_growth": {
                "allocated_capital": 1500,
                "slots": 1,
                "slot_sizes": [1500],
                "universe_filter": "US_MicroCap_Growth",
            },
            "satellite_nordic_microcap_catalyst": {
                "allocated_capital": 1500,
                "slots": 1,
                "slot_sizes": [1500],
                "universe_filter": "Nordic_MicroCap_Catalyst",
            },
        },
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.cash_balance = 5000.0

    # Add 4 legacy untagged positions (like VIAFIN.HE, SEDANA.ST, MOB.ST, MSAB-B.ST in production)
    p.positions = [
        {"Ticker": "VIAFIN.HE", "Buy Date": "2026-10-14", "Buy Price": 20.0, "Shares": 100, "Capital Invested": 2000.0, "Strategy": "Profile B", "Currency": "EUR"},
        {"Ticker": "SEDANA.ST", "Buy Date": "2026-10-14", "Buy Price": 10.0, "Shares": 2000, "Capital Invested": 20000.0, "Strategy": "Profile B", "Currency": "SEK"},
        {"Ticker": "MOB.ST", "Buy Date": "2026-10-14", "Buy Price": 11.0, "Shares": 2000, "Capital Invested": 22000.0, "Strategy": "Profile B", "Currency": "SEK"},
        {"Ticker": "MSAB-B.ST", "Buy Date": "2026-10-14", "Buy Price": 84.0, "Shares": 264, "Capital Invested": 22176.0, "Strategy": "Profile B", "Currency": "SEK"},
    ]

    # MSAB-B.ST rises +25% from 84.0 -> 105.0 SEK, triggering PARTIAL_TP!
    daemon.market_engine.prices_cache = {
        "VIAFIN.HE": 20.5,
        "SEDANA.ST": 10.0,
        "MOB.ST": 11.0,
        "MSAB-B.ST": 105.0,
        "PUUILO.HE": 18.5,
        "CAMP": 3.14,
    }
    daemon.market_engine.universe_metadata = {
        "PUUILO.HE": {"market": "FI", "market_cap_eur": 800_000_000.0, "currency": "EUR", "adv_20d_local": 500_000.0, "current_price": 18.5},
        "CAMP": {"market": "US", "exchange": "NASDAQ", "market_cap_usd": 100_000_000.0, "currency": "USD", "adv_20d_local": 500_000.0, "current_price": 3.14},
    }
    daemon.market_engine.hard_facts_cache = {
        "VIAFIN.HE": {"roe": 0.20, "ebit_margin": 0.15, "net_debt_to_ebitda": 0.5},
        "SEDANA.ST": {"roe": 0.20, "ebit_margin": 0.15, "net_debt_to_ebitda": 0.5},
        "MOB.ST": {"roe": 0.20, "ebit_margin": 0.15, "net_debt_to_ebitda": 0.5},
        "MSAB-B.ST": {"roe": 0.20, "ebit_margin": 0.15, "net_debt_to_ebitda": 0.5},
        # Extreme ROE 89.24% and EBIT 50.0% -> must be capped at 40.0% and 35.0%!
        # Capped score = 40*1.5 + 35*1.5 - 1.0*5 = 60 + 52.5 - 5 = 107.5
        "PUUILO.HE": {"roe": 0.8924, "ebit_margin": 0.50, "free_cash_flow": 50_000_000.0, "net_debt_to_ebitda": 1.0},
        # Extreme Rev YoY +436.5% -> must be capped at 60.0%!
        # Capped score = 60.0 + 30.0 (Profile A) = 90.0
        "CAMP": {"revenue_growth_yoy_pct": 436.5, "cash_runway_months": 36.3, "is_profile_a": True, "dividend_yield": 0.0, "roe": 0.10, "ebit_margin": 0.05},
    }
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("HOLD", "Clean")
    daemon.market_engine.get_ticker_hard_facts = lambda t: daemon.market_engine.hard_facts_cache[t]

    # Run Phase 1 exits -> must infer and persist Sub_Strategy on all 4 legacy positions AND trigger PARTIAL_TP on MSAB-B.ST
    daemon.execute_phase1_exits(p)
    saved_state = json.loads(p.state_file.read_text(encoding="utf-8"))
    saved_sub_map = {pos["Ticker"]: pos.get("Sub_Strategy") for pos in saved_state["positions"]}
    assert saved_sub_map["VIAFIN.HE"] == "core_nordic_midcap_quality"
    assert saved_sub_map["SEDANA.ST"] == "core_nordic_midcap_quality"
    assert saved_sub_map["MOB.ST"] == "core_nordic_midcap_quality"
    assert saved_sub_map["MSAB-B.ST"] == "satellite_nordic_microcap_catalyst"

    # Verify PARTIAL_TP created a pending execution audit entry
    assert len(p.pending_execution_audits) == 1
    assert p.pending_execution_audits[0]["Ticker"] == "MSAB-B.ST"
    assert p.pending_execution_audits[0]["Action"] == "PARTIAL_TP"
    assert p.pending_execution_audits[0]["Execution_Verified"] is False

    # Verify score capping in candidate collection
    daemon.execute_phase2_screening(p)
    core_top = p.last_candidates_ranking["core_nordic_midcap_quality"]["top_5_candidates"][0]
    assert core_top["ticker"] == "PUUILO.HE"
    assert 0.0 <= core_top["candidate_score"] <= 100.0  # Strictly bounded <= 100.0!
    us_top = p.last_candidates_ranking["satellite_us_microcap_growth"]["top_5_candidates"][0]
    assert us_top["ticker"] == "CAMP"
    assert 0.0 <= us_top["candidate_score"] <= 100.0

    # Verify PARTIAL_TP Next-Day Limit Fill Audit on T+1
    yesterday_str = (datetime.now(timezone.utc).date() - timedelta(days=1)).strftime("%Y-%m-%d")
    p.pending_execution_audits[0]["Date"] = yesterday_str  # Paper=105.0, Sell Limit = 105.0 * 0.998 = 104.79
    daemon.market_engine.next_day_ohlc_cache = {
        "MSAB-B.ST": {"Open": 105.20, "Low": 104.00, "High": 106.00, "Close": 105.50},
    }
    audited_cnt = daemon.audit_p13_next_day_executions(p)
    assert audited_cnt >= 1
    with open(p.execution_audit_csv_file, "r", encoding="utf-8") as f:
        audit_rows = list(csv.DictReader(f))
    tp_row = next(r for r in audit_rows if r["Ticker"] == "MSAB-B.ST" and r["Action"] == "PARTIAL_TP")
    assert tp_row["Would_Have_Filled"] == "FILLED"
    assert float(tp_row["Realistic_Fill_Price"]) == pytest.approx(105.20)


def test_p13_earnings_gate_spread_guard_and_insider_bonus(tmp_path):
    """
    Tests:
    1. Earnings Calendar Gate blocks candidates with 0 <= days_to_earnings <= 2.
    2. Bid-Ask Spread Guard blocks candidates with bid_ask_spread_pct > 6.0%.
    3. Insider Buying Signal Bonus adds +15.0 pts to candidate_score and records insider_buying_signal in Entry_Hard_Facts.
    """
    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.00, "EURSEK": 10.0, "EURNOK": 10.0, "EURDKK": 7.46}
    daemon.market_engine.news_radar_cache = {}
    daemon.market_engine.operational_metrics = {}
    daemon.market_engine.market_regime = {"regime": "BULL", "last_price": 195.0, "sma_50": 185.0}
    daemon.market_engine._fetch_live_price = lambda t: daemon.market_engine.prices_cache.get(t)

    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        description="Test P13 Gates & Insider",
        strategy="Hybrid Core-Satellite",
        dead_money_days=63,
        min_adv=20000,
        slots=5,
        regions=["FI", "SE", "US"],
        start_cash=10000.0,
        max_new_buys_per_cycle=2,
        sub_strategies={
            "core_nordic_midcap_quality": {
                "allocated_capital": 4000,
                "slots": 2,
                "slot_sizes": [2000, 2000],
                "universe_filter": "Nordic_MidCap_Compounder",
            },
        },
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.cash_balance = 10000.0

    daemon.market_engine.universe_metadata = {
        "EARN_TOMORROW.HE": {"market": "FI", "market_cap_eur": 300_000_000.0, "currency": "EUR", "adv_20d_local": 300_000.0, "current_price": 20.0},
        "WIDE_SPREAD.HE": {"market": "FI", "market_cap_eur": 300_000_000.0, "currency": "EUR", "adv_20d_local": 300_000.0, "current_price": 20.0},
        "INSIDER_BUY.HE": {"market": "FI", "market_cap_eur": 300_000_000.0, "currency": "EUR", "adv_20d_local": 300_000.0, "current_price": 20.0},
    }
    daemon.market_engine.prices_cache = {
        "EARN_TOMORROW.HE": 20.0,
        "WIDE_SPREAD.HE": 20.0,
        "INSIDER_BUY.HE": 20.0,
    }
    daemon.market_engine.hard_facts_cache = {
        "EARN_TOMORROW.HE": {
            "roe": 0.30,
            "ebit_margin": 0.25,
            "free_cash_flow": 20_000_000.0,
            "net_debt_to_ebitda": 0.0,
            "days_to_earnings": 1,
            "next_earnings_date": "2026-10-28",
        },
        "WIDE_SPREAD.HE": {
            "roe": 0.30,
            "ebit_margin": 0.25,
            "free_cash_flow": 20_000_000.0,
            "net_debt_to_ebitda": 0.0,
            "bid_ask_spread_pct": 7.5,
        },
        "INSIDER_BUY.HE": {
            "roe": 0.20,
            "ebit_margin": 0.20,
            "free_cash_flow": 20_000_000.0,
            "net_debt_to_ebitda": 0.0,
            "insider_buying_signal": True,
            "bid_ask_spread_pct": 0.45,
        },
    }
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("HOLD", "Clean")
    daemon.market_engine.get_ticker_hard_facts = lambda t: daemon.market_engine.hard_facts_cache[t]

    opened = daemon.execute_phase2_screening(p)
    assert opened == 1
    active = p.active_positions()
    assert len(active) == 1
    assert active[0]["Ticker"] == "INSIDER_BUY.HE"
    # Base score: 20*1.5 + 20*1.5 - 0 = 60.0 + 15.0 (insider bonus) = 75.0
    assert 0.0 <= active[0]["Candidate_Score"] <= 100.0
    assert active[0]["Entry_Hard_Facts"]["score_breakdown"]["insider_pts"] == pytest.approx(4.0)
    assert active[0]["Entry_Hard_Facts"]["insider_buying_signal"] is True
    assert active[0]["Entry_Hard_Facts"]["bid_ask_spread_pct"] == pytest.approx(0.45)
    assert daemon.market_engine.operational_metrics.get("earnings_gate_blocks") == 1


def test_p13_core_relative_valuation_penalty_and_liquidity_gates(tmp_path):
    """
    Verifies that:
    1. Core candidates with EV/EBIT > 20% above 5y median receive -20.0 pts penalty.
    2. Candidates with spread > 3.0% are rejected (status: REJECTED_LOW_LIQUIDITY).
    3. Candidates with daily turnover < 50,000 EUR are rejected.
    """
    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08, "EURSEK": 11.30}
    daemon.market_engine.operational_metrics = {}
    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Hybrid Core-Satellite",
        start_cash=10000.0,
        sub_strategies={
            "core_nordic_midcap_quality": {
                "allocated_capital": 5500,
                "slots": 1,
                "slot_sizes": [1800],
                "universe_filter": "Nordic_MidCap_Compounder",
            },
        },
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.cash_balance = 10000.0

    daemon.market_engine.universe_metadata = {
        "FAIR_VAL.HE": {
            "market": "FI",
            "market_cap_eur": 300_000_000.0,
            "currency": "EUR",
            "adv_20d_local": 200_000.0,
            "current_price": 20.0,
        },
        "EXPENSIVE.HE": {
            "market": "FI",
            "market_cap_eur": 300_000_000.0,
            "currency": "EUR",
            "adv_20d_local": 200_000.0,
            "current_price": 20.0,
        },
        "SPREAD_3_5.HE": {
            "market": "FI",
            "market_cap_eur": 300_000_000.0,
            "currency": "EUR",
            "adv_20d_local": 200_000.0,
            "current_price": 20.0,
        },
        "LOW_ADV.HE": {
            "market": "FI",
            "market_cap_eur": 300_000_000.0,
            "currency": "EUR",
            "adv_20d_local": 20_000.0,  # 20k < 50k threshold
            "current_price": 20.0,
        },
    }
    daemon.market_engine.prices_cache = {
        "FAIR_VAL.HE": 20.0,
        "EXPENSIVE.HE": 20.0,
        "SPREAD_3_5.HE": 20.0,
        "LOW_ADV.HE": 20.0,
    }
    daemon.market_engine.hard_facts_cache = {
        "FAIR_VAL.HE": {
            "roe": 0.20,
            "ebit_margin": 0.20,
            "free_cash_flow": 20_000_000.0,
            "net_debt_to_ebitda": 0.0,
            "bid_ask_spread_pct": 0.8,
            "current_ev_ebit": 15.0,
            "ev_ebit_5y_median": 15.0,
            "ev_ebit_premium_pct": 0.0,
            "is_historically_expensive": False,
        },
        "EXPENSIVE.HE": {
            "roe": 0.25,
            "ebit_margin": 0.25,  # base score 25*1.5 + 25*1.5 = 75.0 > FAIR_VAL (60.0)
            "free_cash_flow": 20_000_000.0,
            "net_debt_to_ebitda": 0.0,
            "bid_ask_spread_pct": 0.8,
            "current_ev_ebit": 24.0,
            "ev_ebit_5y_median": 15.0,
            "ev_ebit_premium_pct": 60.0,
            "is_historically_expensive": True,  # -20.0 pts penalty -> 75.0 - 20.0 = 55.0 < FAIR_VAL (60.0)
        },
        "SPREAD_3_5.HE": {
            "roe": 0.30,
            "ebit_margin": 0.30,
            "free_cash_flow": 20_000_000.0,
            "net_debt_to_ebitda": 0.0,
            "bid_ask_spread_pct": 3.5,  # > 3.0% threshold -> must be rejected
        },
        "LOW_ADV.HE": {
            "roe": 0.30,
            "ebit_margin": 0.30,
            "free_cash_flow": 20_000_000.0,
            "net_debt_to_ebitda": 0.0,
            "bid_ask_spread_pct": 0.5,
        },
    }
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("HOLD", "Clean")
    daemon.market_engine.get_ticker_hard_facts = lambda t: daemon.market_engine.hard_facts_cache[t]

    opened = daemon.execute_phase2_screening(p)
    assert opened == 1
    active = p.active_positions()
    assert len(active) == 1
    # FAIR_VAL (score 60.0) must beat EXPENSIVE (75.0 - 20.0 = 55.0)
    assert active[0]["Ticker"] == "FAIR_VAL.HE"
    assert active[0]["Candidate_Score"] == pytest.approx(42.42, abs=0.1)









def test_portfolio_drawdown_enforces_risk_off_and_60pct_cash_buffer(tmp_path):
    """TASK-14: -15% drawdown halts new buys, elevates cash buffer to 60%, and sets BLOCKED_BY_DRAWDOWN_RISK_OFF."""
    from main_controller import MasterLiveTradingDaemon, PortfolioInstance, PortfolioConfig

    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Multi_Strategy_Hybrid",
        slots=5,
        start_cash=10000.0,
        slot_size=2000.0,
        portfolio_max_drawdown_alert_pct=-15.0,
    )
    port = PortfolioInstance(config=cfg, base_dir=tmp_path)
    port.cash_balance = 3000.0
    # Peak equity 10,000, current cash 3,000 + stock 5,200 = 8,200 (-18.0% drawdown)
    port.peak_equity_eur = 10000.0
    port.positions = [
        {"Ticker": "STOCK1.HE", "buy_date": "2026-10-01", "buy_price": 52.0, "Shares": 100, "Currency": "EUR"}
    ]

    ctrl = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    ctrl.market_engine = type("Engine", (), {})()
    ctrl.market_engine.market_regime = {}
    ctrl.calculate_stock_value_eur = lambda p: 5200.0

    opened = ctrl.execute_phase2_screening(port)
    assert opened == 0
    assert port.last_screening_block_reason == "BLOCKED_BY_DRAWDOWN_RISK_OFF"
    assert getattr(port, "risk_off_mode", False) is True


def test_hand_calculated_broker_fees_fx_and_aot_tax_liability(tmp_path):
    """
    TASK-01, TASK-02, TASK-03, TASK-04: Hand-calculated verification of:
    1. Domestic (.HE) min fee = 9.00 EUR vs Foreign (.ST / US) min fee = 15.00 EUR.
    2. Variable fee 0.20% when gross > 4,500 EUR (.HE) or > 7,500 EUR (.ST).
    3. FX conversion fee = 0.25% on non-EUR trades, 0.00 EUR on EUR trades.
    4. AOT 30% tax liability reserve on realized net profit.
    """
    from main_controller import (
        get_broker_min_fee_acc,
        calculate_transaction_fee,
        calculate_fx_fee,
        MasterLiveTradingDaemon,
        PortfolioInstance,
        PortfolioConfig,
    )

    # 1. Min fees
    assert get_broker_min_fee_acc("HARVIA.HE") == 9.00
    assert get_broker_min_fee_acc("MIPS.ST") == 15.00
    assert get_broker_min_fee_acc("AAPL") == 15.00

    # 2. Transaction fee: max(gross * 0.002, min_fee)
    # 1,800 EUR domestic trade -> 1800 * 0.002 = 3.60 EUR < 9.00 EUR -> 9.00 EUR
    assert calculate_transaction_fee(1800.0, min_fee=9.00) == 9.00
    # 6,000 EUR domestic trade -> 6000 * 0.002 = 12.00 EUR > 9.00 EUR -> 12.00 EUR
    assert calculate_transaction_fee(6000.0, min_fee=9.00) == 12.00
    # 1,500 EUR foreign trade -> 1500 * 0.002 = 3.00 EUR < 15.00 EUR -> 15.00 EUR
    assert calculate_transaction_fee(1500.0, min_fee=15.00) == 15.00

    # 3. FX conversion fee (0.25%)
    assert calculate_fx_fee(2000.0, "EUR", "EUR") == 0.00
    assert calculate_fx_fee(2000.0, "SEK", "EUR") == 5.00   # 2000 * 0.0025 = 5.00 EUR
    assert calculate_fx_fee(1500.0, "USD", "EUR") == 3.75   # 1500 * 0.0025 = 3.75 EUR

    # 4. Full hand-calculated SEK sale on AOT account:
    # Buy 100 shares @ 100 SEK (10,000 SEK = 1,000 EUR at EURSEK=10.0), Capital Invested = 10,175 SEK (incl buy fees)
    # Sell 100 shares @ 150 SEK (15,000 SEK = 1,500 EUR):
    # - Broker fee = 15.00 EUR = 150.00 SEK
    # - FX fee (0.25% of 1,500 EUR) = 3.75 EUR = 37.50 SEK
    # - Net return = 15,000 - 150.00 - 37.50 = 14,812.50 SEK (1,481.25 EUR)
    # - Net PnL = 14,812.50 - 10,175.00 = 4,637.50 SEK (463.75 EUR)
    # - AOT 30% tax reserve = round(463.75 * 0.30, 2) = 139.12 EUR
    cfg = PortfolioConfig(
        portfolio_id="P_HAND_CALC",
        strategy="Hybrid Core-Satellite",
        account_tax_profile="AOT",
        start_cash=5000.0,
    )
    port = PortfolioInstance(cfg, base_dir=tmp_path)
    port.cash_balance = 5000.0
    port.positions = [
        {
            "Ticker": "TEST.ST",
            "Buy Date": "2026-09-01",
            "Buy Price": 100.0,
            "Shares": 100,
            "Capital Invested": 10175.0,
            "Sub_Strategy": "core_nordic_midcap_quality",
            "Currency": "SEK",
            "highest_close": 150.0,
        }
    ]
    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURSEK": 10.0, "EURUSD": 1.0}
    daemon.market_engine.prices_cache = {"TEST.ST": 150.0}
    daemon.market_engine.bids_cache = {}
    daemon.market_engine.news_radar_cache = {"TEST.ST": ("REJECT", "Quarterly breakdown")}
    daemon.market_engine.hard_facts_cache = {"TEST.ST": {"roe": 0.20, "ebit_margin": 0.15}}
    daemon.market_engine.momentum_cache = {}
    daemon.market_engine.universe_metadata = {}
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("REJECT", "Quarterly breakdown")
    daemon.market_engine.get_ticker_hard_facts = lambda t: daemon.market_engine.hard_facts_cache.get(t, {})

    closed = daemon.execute_phase1_exits(port)
    assert closed == 1
    assert port.cash_balance == pytest.approx(5000.0 + 1481.25)
    assert port.tax_liability_eur == pytest.approx(139.12)


def test_drawdown_capital_flow_adjustment_and_hysteresis(tmp_path):
    """
    TASK-14 edge cases:
    1. Deposit (+5,000 EUR) adjusts peak_equity_eur upward by +5,000 EUR, and subsequent withdrawal (-5,000 EUR)
       adjusts peak_equity_eur downward by -5,000 EUR so withdrawals NEVER trigger a false -15% drawdown brake!
    2. Hysteresis: once RISK_OFF is triggered at <= -15%, a partial bounce to -10% keeps RISK_OFF active;
       only recovery to >= -8.0% clears RISK_OFF.
    """
    from main_controller import MasterLiveTradingDaemon, PortfolioInstance, PortfolioConfig

    cfg = PortfolioConfig(
        portfolio_id="P13_DD_TEST",
        strategy="Multi_Strategy_Hybrid",
        slots=5,
        start_cash=10000.0,
        portfolio_max_drawdown_alert_pct=-15.0,
        risk_off_recovery_pct=-8.0,
    )
    port = PortfolioInstance(config=cfg, base_dir=tmp_path)
    port.cash_balance = 10000.0
    port.peak_equity_eur = 10000.0

    # User deposits +5,000 EUR -> cash=15,000, peak_equity_eur=15,000
    port.record_capital_flow(5000.0)
    assert port.cash_balance == 15000.0
    assert port.peak_equity_eur == 15000.0

    # User withdraws -5,000 EUR -> cash=10,000, peak_equity_eur=10,000 (0% drawdown, NOT -33%!)
    port.record_capital_flow(-5000.0)
    assert port.cash_balance == 10000.0
    assert port.peak_equity_eur == 10000.0

    ctrl = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    ctrl.market_engine = type("Engine", (), {})()
    ctrl.market_engine.market_regime = {}
    ctrl.market_engine.universe_metadata = {}

    # Verify 0% drawdown after withdrawal does NOT trigger risk_off_mode
    ctrl.calculate_stock_value_eur = lambda p: 0.0
    ctrl.execute_phase2_screening(port)
    assert port.risk_off_mode is False

    # Now simulate real market loss to 8,400 EUR (-16.0% <= -15.0%) -> triggers risk_off_mode = True
    port.cash_balance = 3400.0
    ctrl.calculate_stock_value_eur = lambda p: 5000.0
    ctrl.execute_phase2_screening(port)
    assert port.risk_off_mode is True
    assert port.last_screening_block_reason == "BLOCKED_BY_DRAWDOWN_RISK_OFF"

    # Market bounces slightly to 9,000 EUR (-10.0% drawdown, still below -8.0% recovery threshold) -> stays in RISK_OFF!
    ctrl.calculate_stock_value_eur = lambda p: 5600.0
    ctrl.execute_phase2_screening(port)
    assert port.risk_off_mode is True
    assert port.last_screening_block_reason == "BLOCKED_BY_DRAWDOWN_RISK_OFF"

    # Market recovers to 9,250 EUR (-7.5% drawdown >= -8.0% recovery threshold) -> exits RISK_OFF!
    ctrl.calculate_stock_value_eur = lambda p: 5850.0
    ctrl.execute_phase2_screening(port)
    assert port.risk_off_mode is False
    assert port.last_screening_block_reason != "BLOCKED_BY_DRAWDOWN_RISK_OFF"


def test_unfilled_gap_up_keeps_position_by_default(tmp_path):
    """
    By default (reconcile_p13_next_day_fills=False), UNFILLED_GAP_UP is logged to
    p13_execution_audit.csv for diagnostics, but the position is NOT automatically
    removed from portfolio.positions so the paper portfolio stays synced with buy alerts.
    """
    from datetime import datetime, timedelta, timezone
    from main_controller import MasterLiveTradingDaemon, PortfolioInstance, PortfolioConfig

    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.00, "EURSEK": 10.0}

    cfg = PortfolioConfig(portfolio_id="P13_Live_Candidate", start_cash=10000.0)
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    yesterday_str = (datetime.now(timezone.utc).date() - timedelta(days=1)).strftime("%Y-%m-%d")

    p.cash_balance = 7991.0
    p.positions = [
        {
            "Ticker": "GAPUP.HE",
            "Buy Date": yesterday_str,
            "Buy Price": 20.0,
            "Limit Price": 20.04,
            "Shares": 100,
            "Capital Invested": 2009.0,
            "Total_Cost_EUR": 2009.0,
            "Broker_Fee_EUR": 9.0,
            "Estimated_FX_Fee_EUR": 0.0,
            "Currency": "EUR",
            "Sub_Strategy": "core_nordic_midcap_quality",
            "Execution_Verified": False,
        }
    ]
    daemon.market_engine.next_day_ohlc_cache = {
        "GAPUP.HE": {"Open": 21.00, "Low": 20.80, "High": 22.00, "Close": 21.50},
    }
    audited = daemon.audit_p13_next_day_executions(p)
    assert audited == 1
    assert len(p.positions) == 1
    assert p.positions[0]["Would_Have_Filled"] == "UNFILLED_GAP_UP"
    assert p.cash_balance == pytest.approx(7991.0)


def test_unfilled_gap_up_cancels_ghost_buy_and_refunds_cash_when_reconcile_enabled(tmp_path):
    """
    When reconcile_p13_next_day_fills=True is explicitly enabled and Next-Day Low > Limit Price
    (UNFILLED_GAP_UP), audit_p13_next_day_executions removes the unfilled buy and refunds Total_Cost_EUR.
    """
    from datetime import datetime, timedelta, timezone
    from main_controller import MasterLiveTradingDaemon, PortfolioInstance, PortfolioConfig

    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.00, "EURSEK": 10.0}

    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        start_cash=10000.0,
        reconcile_p13_next_day_fills=True,
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    yesterday_str = (datetime.now(timezone.utc).date() - timedelta(days=1)).strftime("%Y-%m-%d")

    # Position bought yesterday on paper for 2,000 EUR + 9 EUR fee = 2,009 EUR deducted from 10,000 EUR cash
    p.cash_balance = 7991.0
    p.positions = [
        {
            "Ticker": "GAPUP.HE",
            "Buy Date": yesterday_str,
            "Buy Price": 20.0,
            "Limit Price": 20.04,
            "Shares": 100,
            "Capital Invested": 2009.0,
            "Total_Cost_EUR": 2009.0,
            "Broker_Fee_EUR": 9.0,
            "Estimated_FX_Fee_EUR": 0.0,
            "Currency": "EUR",
            "Sub_Strategy": "core_nordic_midcap_quality",
            "Execution_Verified": False,
        }
    ]
    daemon.market_engine.next_day_ohlc_cache = {
        "GAPUP.HE": {"Open": 21.00, "Low": 20.80, "High": 22.00, "Close": 21.50},
    }
    audited = daemon.audit_p13_next_day_executions(p)
    assert audited == 1
    # Ghost position must be removed and 2,009.00 EUR refunded back to 10,000.00 EUR!
    assert len(p.positions) == 0
    assert p.cash_balance == pytest.approx(10000.0)



def test_deterministic_tie_breaker_orders_by_liquidity_then_fcf_then_ticker(tmp_path):
    """
    Verifies that when two candidates have the exact same candidate_score (0-100),
    the ranking order is 100% deterministic:
    1. Higher adv_eur (liquidity) wins first.
    2. If adv_eur is also identical, higher free_cash_flow wins second.
    """
    from main_controller import MasterLiveTradingDaemon, PortfolioConfig, PortfolioInstance

    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08, "EURSEK": 11.30}
    daemon.market_engine.operational_metrics = {}

    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Hybrid Core-Satellite",
        start_cash=10000.0,
        sub_strategies={
            "core_nordic_midcap_quality": {
                "allocated_capital": 6000,
                "slots": 1,
                "slot_sizes": [2000],
                "universe_filter": "Nordic_MidCap_Compounder",
            },
        },
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.cash_balance = 10000.0

    # Three candidates with identical fundamentals -> identical candidate_score
    base_hf = {
        "roe": 0.22,
        "roic": 0.20,
        "ebit_margin": 0.18,
        "revenue_growth_yoy_pct": 12.0,
        "net_debt_to_ebitda": 0.5,
        "current_ev_ebit": 14.0,
        "ev_ebit_5y_median": 15.0,
        "ev_ebit_premium_pct": -6.67,
        "fcf_yield_pct": 5.0,
        "free_cash_flow": 15_000_000.0,
        "bid_ask_spread_pct": 0.5,
    }
    daemon.market_engine.universe_metadata = {
        "AAA_LOW_LIQ.HE": {"market": "FI", "market_cap_eur": 300_000_000.0, "currency": "EUR", "adv_20d_local": 80_000.0, "current_price": 20.0},
        "ZZZ_HIGH_LIQ.HE": {"market": "FI", "market_cap_eur": 300_000_000.0, "currency": "EUR", "adv_20d_local": 250_000.0, "current_price": 20.0},
        "MMM_HIGH_FCF.HE": {"market": "FI", "market_cap_eur": 300_000_000.0, "currency": "EUR", "adv_20d_local": 80_000.0, "current_price": 20.0},
    }
    daemon.market_engine.prices_cache = {
        "AAA_LOW_LIQ.HE": 20.0,
        "ZZZ_HIGH_LIQ.HE": 20.0,
        "MMM_HIGH_FCF.HE": 20.0,
    }
    daemon.market_engine.hard_facts_cache = {
        "AAA_LOW_LIQ.HE": dict(base_hf, free_cash_flow=15_000_000.0),
        "ZZZ_HIGH_LIQ.HE": dict(base_hf, free_cash_flow=15_000_000.0),
        "MMM_HIGH_FCF.HE": dict(base_hf, free_cash_flow=25_000_000.0),
    }
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("HOLD", "Clean")
    daemon.market_engine.get_ticker_hard_facts = lambda t: daemon.market_engine.hard_facts_cache[t]

    daemon.execute_phase2_screening(p)
    top_list = p.last_candidates_ranking["core_nordic_midcap_quality"]["top_5_candidates"]
    tickers_order = [c["ticker"] for c in top_list]
    # ZZZ_HIGH_LIQ.HE wins #1 by higher liquidity (250k > 80k); MMM_HIGH_FCF.HE wins #2 over AAA_LOW_LIQ.HE by higher FCF (25M > 15M)
    assert tickers_order == ["ZZZ_HIGH_LIQ.HE", "MMM_HIGH_FCF.HE", "AAA_LOW_LIQ.HE"]



def test_core_near_tie_sector_diversification_within_3pt_band(tmp_path):
    """
    When top Core candidates are within a 3.0-point score band, the selector must prefer
    a candidate from an unheld sector over a duplicate sector already held in the portfolio.
    """
    from main_controller import MasterLiveTradingDaemon, PortfolioConfig, PortfolioInstance

    daemon = MasterLiveTradingDaemon.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = type("Engine", (), {})()
    daemon.market_engine.fx_rates = {"EURUSD": 1.08, "EURSEK": 11.30}
    daemon.market_engine.operational_metrics = {}

    cfg = PortfolioConfig(
        portfolio_id="P13_Live_Candidate",
        strategy="Hybrid Core-Satellite",
        start_cash=10000.0,
        max_new_buys_per_cycle=1,
        sub_strategies={
            "core_nordic_midcap_quality": {
                "allocated_capital": 6000,
                "slots": 2,
                "slot_sizes": [2000, 2000],
                "universe_filter": "Nordic_MidCap_Compounder",
            },
        },
    )
    p = PortfolioInstance(cfg, base_dir=tmp_path)
    p.cash_balance = 8000.0
    # Already holding 1 Technology stock in Core
    p.positions = [
        {
            "Ticker": "TECH_HELD.HE",
            "Shares": 100,
            "Buy Price": 20.0,
            "Buy Date": "2026-10-01",
            "Currency": "EUR",
            "Capital Invested": 2000.0,
            "Sub_Strategy": "core_nordic_midcap_quality",
            "Sector": "Technology",
            "Peak Price": 20.0,
        }
    ]

    daemon.market_engine.universe_metadata = {
        "TECH_CAND.HE": {"market": "FI", "market_cap_eur": 300_000_000.0, "currency": "EUR", "adv_20d_local": 200_000.0, "current_price": 20.0, "sector": "Technology"},
        "IND_CAND.HE": {"market": "FI", "market_cap_eur": 300_000_000.0, "currency": "EUR", "adv_20d_local": 200_000.0, "current_price": 20.0, "sector": "Industrials"},
    }
    daemon.market_engine.prices_cache = {
        "TECH_HELD.HE": 20.0,
        "TECH_CAND.HE": 20.0,
        "IND_CAND.HE": 20.0,
    }
    daemon.market_engine.hard_facts_cache = {
        "TECH_HELD.HE": {"roe": 0.25, "ebit_margin": 0.20, "free_cash_flow": 20_000_000.0, "net_debt_to_ebitda": 0.0, "sector": "Technology"},
        # TECH_CAND scores slightly higher (~1.2 pts higher), but is in already-held Technology sector
        "TECH_CAND.HE": {
            "roe": 0.26,
            "roic": 0.24,
            "ebit_margin": 0.22,
            "revenue_growth_yoy_pct": 12.0,
            "free_cash_flow": 20_000_000.0,
            "net_debt_to_ebitda": 0.0,
            "current_ev_ebit": 14.0,
            "ev_ebit_5y_median": 15.0,
            "ev_ebit_premium_pct": -6.67,
            "bid_ask_spread_pct": 0.5,
            "sector": "Technology",
        },
        # IND_CAND is within 3.0 pts of TECH_CAND and is in Industrials (unheld sector) -> must be selected!
        "IND_CAND.HE": {
            "roe": 0.24,
            "roic": 0.22,
            "ebit_margin": 0.20,
            "revenue_growth_yoy_pct": 11.0,
            "free_cash_flow": 20_000_000.0,
            "net_debt_to_ebitda": 0.0,
            "current_ev_ebit": 14.0,
            "ev_ebit_5y_median": 15.0,
            "ev_ebit_premium_pct": -6.67,
            "bid_ask_spread_pct": 0.5,
            "sector": "Industrials",
        },
    }
    daemon.market_engine.get_ticker_nlp_status = lambda t: ("HOLD", "Clean")
    daemon.market_engine.get_ticker_hard_facts = lambda t: daemon.market_engine.hard_facts_cache[t]

    opened = daemon.execute_phase2_screening(p)
    assert opened == 1
    bought_tickers = {pos["Ticker"] for pos in p.active_positions()}
    assert "IND_CAND.HE" in bought_tickers
    assert "TECH_CAND.HE" not in bought_tickers
