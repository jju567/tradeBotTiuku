"""
Unit tests for:
1. Emergency Risk-Off + sub_strategies UnboundLocalError fix in main_controller.py.
2. send_error_alert email formatting & cooldown suppression in email_notifier.py.
3. scripts/service_watchdog.py heartbeat and service health checks.
"""

from __future__ import annotations

import email
import json
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import email_notifier
from main_controller import MasterLiveTradingDaemon, PortfolioConfig, PortfolioInstance
from scripts import service_watchdog


def test_risk_off_with_sub_strategies_no_unbound_local_error(tmp_path: Path):
    """
    Regression test for UnboundLocalError:
    When a composite portfolio (e.g. P13_Live_Candidate with sub_strategies) enters
    Emergency Risk-Off mode, execute_phase2_screening must initialize held_tickers,
    today, and cooldown_tickers BEFORE calling execute_phase2_sub_strategies_screening.
    """
    cfg = PortfolioConfig(
        portfolio_id="P13_Test_RiskOff",
        start_cash=7900.0,
        slots=5,
        sub_strategies=[{"name": "core_nordic", "target_allocation_pct": 0.7}],
        portfolio_max_drawdown_alert_pct=-15.0,
        risk_off_recovery_pct=-8.0,
    )
    portfolio = PortfolioInstance(cfg, base_dir=tmp_path)
    portfolio.cash_balance = 5000.0
    portfolio.peak_equity_eur = 10000.0
    portfolio.risk_off_mode = True
    portfolio.positions = [{"Ticker": "RAUTE.HE", "Shares": 10, "Buy Price": 10.0}]

    # Create a closed trade to verify cooldown_tickers is populated
    portfolio.load_trade_history = MagicMock(
        return_value=[{"Ticker": "EXEL.HE", "Sell Date": "2026-12-01"}]
    )

    daemon = object.__new__(MasterLiveTradingDaemon)
    daemon.market_engine = MagicMock()
    daemon.market_engine.market_regime = {"regime": "BEAR", "last_price": 100.0, "sma_50": 110.0}
    daemon.calculate_stock_value_eur = MagicMock(return_value=1000.0)
    daemon._resolve_effective_regime_buffer = MagicMock(return_value=(True, 0.40, 4000.0, None))
    daemon.execute_phase2_sub_strategies_screening = MagicMock(return_value=0)

    result = daemon.execute_phase2_screening(portfolio, run_trades=[])

    assert result == 0
    assert portfolio.last_screening_block_reason == "BLOCKED_BY_DRAWDOWN_RISK_OFF"
    daemon.execute_phase2_sub_strategies_screening.assert_called_once()
    kwargs = daemon.execute_phase2_sub_strategies_screening.call_args.kwargs
    assert kwargs["held_tickers"] == {"RAUTE.HE"}
    assert kwargs["cooldown_tickers"] == {"EXEL.HE": date(2026, 12, 1)}
    assert isinstance(kwargs["today"], date)
    assert kwargs["max_buys_allowed"] == 0
    assert kwargs["available_cash"] == 0.0


def test_send_error_alert_and_cooldown(tmp_path: Path, monkeypatch):
    """Verify send_error_alert sends formatted error + traceback and enforces cooldown."""
    email_notifier._ERROR_ALERT_MEMORY_COOLDOWNS.clear()
    cd_file = tmp_path / "error_alert_cooldowns.json"

    fake_creds = {
        "SMTP_SERVER": "smtp.example.com",
        "SMTP_PORT": "587",
        "SMTP_USER": "bot@example.com",
        "SMTP_PASS": "secret",
        "ALERT_EMAIL": "admin@example.com",
    }
    monkeypatch.setattr(email_notifier, "load_env_credentials", lambda: fake_creds)

    with patch("smtplib.SMTP") as mock_smtp_cls:
        mock_smtp = MagicMock()
        mock_smtp_cls.return_value = mock_smtp

        err = RuntimeError("cannot access local variable 'held_tickers'")
        tb = "Traceback (most recent call last):\n  File 'main_controller.py', line 3005\nRuntimeError: boom"

        # 1st call -> should send
        sent1 = email_notifier.send_error_alert(
            source="Scheduler",
            error=err,
            tb_str=tb,
            cooldown_minutes=45.0,
            cooldown_file=cd_file,
        )
        assert sent1 is True
        assert mock_smtp.sendmail.call_count == 1

        # Verify subject & payload content
        _, to_addrs, raw_msg = mock_smtp.sendmail.call_args[0]
        assert to_addrs == ["admin@example.com"]
        msg_obj = email.message_from_string(raw_msg)
        assert "Scheduler" in msg_obj["Subject"]
        assert "RuntimeError" in msg_obj["Subject"]
        parts = [
            p.get_payload(decode=True).decode("utf-8")
            for p in msg_obj.walk()
            if p.get_content_type() in ("text/plain", "text/html") and p.get_payload(decode=True)
        ]
        combined = "\n".join(parts)
        assert "held_tickers" in combined
        assert "Traceback (most recent call last):" in combined

        # 2nd identical call immediately -> suppressed by cooldown
        sent2 = email_notifier.send_error_alert(
            source="Scheduler",
            error=err,
            tb_str=tb,
            cooldown_minutes=45.0,
            cooldown_file=cd_file,
        )
        assert sent2 is False
        assert mock_smtp.sendmail.call_count == 1

        # Different error -> allowed immediately
        sent3 = email_notifier.send_error_alert(
            source="Scheduler",
            error=ValueError("different failure"),
            tb_str="tb2",
            cooldown_minutes=45.0,
            cooldown_file=cd_file,
        )
        assert sent3 is True
        assert mock_smtp.sendmail.call_count == 2

        # Expire cooldown for first error -> allowed again
        for k in list(email_notifier._ERROR_ALERT_MEMORY_COOLDOWNS.keys()):
            email_notifier._ERROR_ALERT_MEMORY_COOLDOWNS[k] -= 3600
        persisted = json.loads(cd_file.read_text(encoding="utf-8"))
        for k in persisted:
            persisted[k] -= 3600
        cd_file.write_text(json.dumps(persisted), encoding="utf-8")

        sent4 = email_notifier.send_error_alert(
            source="Scheduler",
            error=err,
            tb_str=tb,
            cooldown_minutes=45.0,
            cooldown_file=cd_file,
        )
        assert sent4 is True
        assert mock_smtp.sendmail.call_count == 3


def test_watchdog_heartbeat_fresh_and_stale(tmp_path: Path):
    """Verify check_daemon_heartbeat detects fresh, stale, and stopped daemon states."""
    status_file = tmp_path / "daemon_status.json"
    now = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)

    # Fresh heartbeat (5 min old)
    status_file.write_text(
        json.dumps(
            {
                "pid": 1234,
                "status": "running",
                "last_heartbeat": (now - timedelta(minutes=5)).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    ok, msg, _ = service_watchdog.check_daemon_heartbeat(status_file, max_stale_minutes=45.0, now_utc=now)
    assert ok is True
    assert "OK" in msg

    # Stale heartbeat (90 min old)
    status_file.write_text(
        json.dumps(
            {
                "pid": 1234,
                "status": "running",
                "last_heartbeat": (now - timedelta(minutes=90)).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    ok, msg, _ = service_watchdog.check_daemon_heartbeat(status_file, max_stale_minutes=45.0, now_utc=now)
    assert ok is False
    assert "jumissa" in msg

    # Stopped status
    status_file.write_text(
        json.dumps(
            {
                "pid": 1234,
                "status": "stopped",
                "last_heartbeat": now.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    ok, msg, _ = service_watchdog.check_daemon_heartbeat(status_file, max_stale_minutes=45.0, now_utc=now)
    assert ok is False
    assert "stopped" in msg


def test_watchdog_run_health_check_sends_alert_on_stale(tmp_path: Path):
    """Verify run_health_check dispatches send_error_alert when heartbeat is stale."""
    status_file = tmp_path / "daemon_status.json"
    stale_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    status_file.write_text(
        json.dumps({"pid": 999, "status": "running", "last_heartbeat": stale_ts}),
        encoding="utf-8",
    )

    with patch.object(service_watchdog, "send_error_alert", return_value=True) as mock_alert:
        rc = service_watchdog.run_health_check(
            services=[],
            status_path=status_file,
            max_stale_minutes=45.0,
            cooldown_minutes=60.0,
            skip_systemd=True,
        )
        assert rc == 1
        mock_alert.assert_called_once()
        assert mock_alert.call_args.kwargs["source"] == "watchdog:daemon_heartbeat"


def test_daemon_background_heartbeat_updates_during_long_cycle(tmp_path: Path):
    """Verify background heartbeat thread keeps daemon_status.json fresh during long cycles
    and pauses updates if a cycle exceeds max_cycle_minutes (deadlock guard)."""
    import time
    import main_controller

    status_file = tmp_path / "daemon_status.json"
    daemon = main_controller.MasterLiveTradingDaemon.__new__(main_controller.MasterLiveTradingDaemon)
    daemon._cycle_running = True
    daemon._cycle_started_at = datetime.now(timezone.utc)

    with patch.object(main_controller, "DEFAULT_DAEMON_STATUS_JSON", status_file):
        stop_ev, hb_thread = daemon._start_heartbeat_thread(
            mode="schedule",
            daily_at="23:05",
            interval_seconds=0.05,
            max_cycle_minutes=180.0,
        )
        try:
            time.sleep(0.18)
            assert status_file.exists()
            data1 = json.loads(status_file.read_text(encoding="utf-8"))
            assert data1["status"] == "running"
            assert data1["cycle_running"] is True
            assert "cycle_started_at" in data1
            hb1 = data1["last_heartbeat"]

            # Simulate a stalled cycle exceeding max_cycle_minutes -> heartbeat must pause
            daemon._cycle_started_at = datetime.now(timezone.utc) - timedelta(minutes=200)
            time.sleep(0.12)
            hb_after_stall = json.loads(status_file.read_text(encoding="utf-8"))["last_heartbeat"]
            time.sleep(0.12)
            hb_later = json.loads(status_file.read_text(encoding="utf-8"))["last_heartbeat"]
            assert hb_later == hb_after_stall
            assert hb1 <= hb_after_stall
        finally:
            daemon._stop_heartbeat_thread(stop_ev, hb_thread)
        assert not hb_thread.is_alive()
