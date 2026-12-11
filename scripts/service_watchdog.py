"""
service_watchdog.py - Lightweight systemd OnFailure & Heartbeat Watchdog for tradeBotTiuku.

Reuses email_notifier.send_error_alert (and its .env SMTP config + cooldown guard) to alert
via email when:
  1. A systemd unit crashes/fails (`--on-failure <unit_name>` via systemd OnFailure=).
  2. A monitored systemd service is not active or `data/daemon_status.json` heartbeat
     becomes stale (`--check-health` via systemd timer or cron).
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from email_notifier import send_error_alert

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("service_watchdog")

DEFAULT_SERVICES = [
    "tradebot-tiuku-daemon.service",
    "tradebot-tiuku-ui.service",
]
DEFAULT_DAEMON_STATUS_PATH = BASE_DIR / "data" / "daemon_status.json"


def _run_cmd(cmd: List[str], timeout: int = 10) -> Tuple[int, str]:
    """Runs a shell command safely and returns (returncode, combined_output)."""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        combined = "\n".join(p for p in (out, err) if p)
        return proc.returncode, combined
    except FileNotFoundError:
        return 127, f"Command not found: {cmd[0]}"
    except Exception as e:
        return 1, f"Command failed ({' '.join(cmd)}): {e}"


def collect_unit_diagnostics(unit_name: str, journal_lines: int = 40) -> str:
    """Collects systemctl status and recent journalctl logs for a systemd unit."""
    parts: List[str] = []
    rc_status, out_status = _run_cmd(["systemctl", "status", unit_name, "--no-pager"])
    if out_status:
        parts.append(f"=== systemctl status {unit_name} (rc={rc_status}) ===\n{out_status}")

    rc_journal, out_journal = _run_cmd(
        ["journalctl", "-u", unit_name, "-n", str(journal_lines), "--no-pager"]
    )
    if out_journal:
        parts.append(f"=== journalctl -u {unit_name} -n {journal_lines} (rc={rc_journal}) ===\n{out_journal}")

    return "\n\n".join(parts) if parts else f"Ei lokitietoja saatavilla yksikölle {unit_name}."


def handle_on_failure(
    unit_name: str,
    cooldown_minutes: float = 60.0,
    cooldown_file: Optional[Path] = None,
) -> bool:
    """Sends an email alert when triggered by systemd OnFailure=."""
    logger.warning(f"OnFailure triggered for systemd unit: {unit_name}")
    diagnostics = collect_unit_diagnostics(unit_name, journal_lines=40)
    return send_error_alert(
        source=f"systemd:{unit_name}",
        error=f"Palvelu {unit_name} kaatui tai pysähtyi virhetilaan (systemd OnFailure)",
        tb_str=diagnostics,
        cooldown_minutes=cooldown_minutes,
        alert_key=f"systemd_on_failure::{unit_name}",
        extra_details={"Systemd-yksikkö": unit_name, "Tila": "FAILED / OnFailure"},
        cooldown_file=cooldown_file,
    )


def check_service_active(unit_name: str) -> Tuple[bool, str]:
    """Checks whether a systemd unit is active via `systemctl is-active`."""
    rc, out = _run_cmd(["systemctl", "is-active", unit_name])
    state = (out.splitlines()[0].strip() if out else f"unknown (rc={rc})")
    return (rc == 0 and state == "active"), state


def check_daemon_heartbeat(
    status_path: Path = DEFAULT_DAEMON_STATUS_PATH,
    max_stale_minutes: float = 45.0,
    now_utc: Optional[datetime] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Validates that data/daemon_status.json exists, has status=='running',
    and its last_heartbeat is fresher than max_stale_minutes.

    Returns (is_healthy, message, details).
    """
    now = now_utc or datetime.now(timezone.utc)
    if not status_path.exists():
        return False, f"Daemonin tilatiedosto puuttuu: {status_path}", {"Polku": str(status_path)}

    try:
        with open(status_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return False, f"Daemonin tilatiedostoa ei voitu lukea: {e}", {"Polku": str(status_path)}

    status = str(data.get("status", "unknown"))
    last_hb_raw = str(data.get("last_heartbeat", "")).strip()
    pid = data.get("pid", "N/A")
    details: Dict[str, Any] = {
        "PID": pid,
        "Daemon status": status,
        "Viimeisin heartbeat": last_hb_raw or "puuttuu",
        "Max ikä": f"{max_stale_minutes:.0f} min",
    }

    if status != "running":
        return False, f"Daemon ei ole ajotilassa (status='{status}')", details

    if not last_hb_raw:
        return False, "Daemonin last_heartbeat-aikaleima puuttuu", details

    try:
        hb_dt = datetime.fromisoformat(last_hb_raw.replace("Z", "+00:00"))
        if hb_dt.tzinfo is None:
            hb_dt = hb_dt.replace(tzinfo=timezone.utc)
    except Exception as e:
        return False, f"Virheellinen last_heartbeat-aikaleima '{last_hb_raw}': {e}", details

    age_minutes = (now - hb_dt).total_seconds() / 60.0
    details["Heartbeat ikä"] = f"{age_minutes:.1f} min"

    if age_minutes > max_stale_minutes:
        return (
            False,
            f"Daemonin heartbeat on jumissa ({age_minutes:.1f} min vanha > {max_stale_minutes:.0f} min raja)",
            details,
        )

    return True, f"Heartbeat OK ({age_minutes:.1f} min vanha)", details


def run_health_check(
    services: List[str],
    status_path: Path = DEFAULT_DAEMON_STATUS_PATH,
    max_stale_minutes: float = 45.0,
    cooldown_minutes: float = 60.0,
    skip_systemd: bool = False,
    cooldown_file: Optional[Path] = None,
) -> int:
    """
    Runs health checks for systemd services and daemon heartbeat.
    Returns 0 if all healthy, 1 if any issue was detected.
    """
    issues_found = 0

    if not skip_systemd:
        for unit in services:
            is_active, state = check_service_active(unit)
            if not is_active:
                issues_found += 1
                logger.error(f"Service {unit} is NOT active (state={state}). Sending alert...")
                diagnostics = collect_unit_diagnostics(unit, journal_lines=30)
                send_error_alert(
                    source=f"watchdog:{unit}",
                    error=f"Palvelu {unit} ei ole käynnissä (tila: {state})",
                    tb_str=diagnostics,
                    cooldown_minutes=cooldown_minutes,
                    alert_key=f"watchdog_inactive::{unit}",
                    extra_details={"Systemd-yksikkö": unit, "Havaittu tila": state},
                    cooldown_file=cooldown_file,
                )
            else:
                logger.info(f"Service {unit}: active")

    hb_ok, hb_msg, hb_details = check_daemon_heartbeat(
        status_path=status_path,
        max_stale_minutes=max_stale_minutes,
    )
    if not hb_ok:
        issues_found += 1
        logger.error(f"Daemon heartbeat check failed: {hb_msg}")
        diagnostics = (
            "" if skip_systemd else collect_unit_diagnostics("tradebot-tiuku-daemon.service", journal_lines=30)
        )
        send_error_alert(
            source="watchdog:daemon_heartbeat",
            error=hb_msg,
            tb_str=diagnostics or None,
            cooldown_minutes=cooldown_minutes,
            alert_key="watchdog_stale_heartbeat",
            extra_details=hb_details,
            cooldown_file=cooldown_file,
        )
    else:
        logger.info(f"Daemon heartbeat check: {hb_msg}")

    return 1 if issues_found > 0 else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="tradeBotTiuku Service Watchdog & Failure Alerter")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--on-failure",
        metavar="UNIT",
        help="Systemd unit name that failed (invoked by tradebot-tiuku-alert@.service).",
    )
    group.add_argument(
        "--check-health",
        action="store_true",
        help="Check systemd service states and daemon_status.json heartbeat freshness.",
    )
    parser.add_argument(
        "--services",
        nargs="+",
        default=DEFAULT_SERVICES,
        help="Systemd services to check in --check-health mode.",
    )
    parser.add_argument(
        "--status-file",
        type=Path,
        default=DEFAULT_DAEMON_STATUS_PATH,
        help="Path to daemon_status.json.",
    )
    parser.add_argument(
        "--max-stale-minutes",
        type=float,
        default=45.0,
        help="Alert if daemon heartbeat is older than this many minutes (default: 45).",
    )
    parser.add_argument(
        "--cooldown-minutes",
        type=float,
        default=60.0,
        help="Minimum minutes between duplicate alerts (default: 60).",
    )
    parser.add_argument(
        "--skip-systemd",
        action="store_true",
        help="Skip systemctl checks (check only daemon_status.json heartbeat).",
    )
    args = parser.parse_args()

    if args.on_failure:
        handle_on_failure(args.on_failure, cooldown_minutes=args.cooldown_minutes)
        return 0

    return run_health_check(
        services=args.services,
        status_path=args.status_file,
        max_stale_minutes=args.max_stale_minutes,
        cooldown_minutes=args.cooldown_minutes,
        skip_systemd=args.skip_systemd,
    )


if __name__ == "__main__":
    sys.exit(main())
