"""Replay a new, normally accepted renewal alongside the ordinary historical case."""
from dataclasses import replace
from datetime import date
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from custody.migration.scenarios import build_orders, run_demo, seal_order
from custody.model import StoreLogEntry


def replay(path):
    return subprocess.run(
        [sys.executable, "-B", "-m", "custody.cli", "replay", "--journal", str(path)],
        check=False, capture_output=True, text=True,
    )


def check():
    with TemporaryDirectory() as folder:
        path = Path(folder) / "journal.json"
        station = run_demo(verbose=False)
        station.save_journal(str(path))
        assert replay(path).returncode == 0
        renewed = seal_order(replace(
            build_orders()["R-NRN"], order_id="LOCAL-RENEWAL-21",
            issued_on=date(2025, 12, 21), text="Exercise deposit renewal"
        ))
        station.intake_renewal(renewed, date(2025, 12, 21))
        accepted = station.dispatch(renewed.order_id, "STORE-C", date(2025, 12, 21))
        assert isinstance(accepted, StoreLogEntry) and accepted.action == "receive"
        print("Control: the old journal replays and the new renewal is received.", flush=True)
        station.save_journal(str(path))
        result = replay(path)
        assert result.returncode == 0, (
            "NEW_RENEWAL_NOT_REPLAYED: the local replay rejected a normally accepted renewal."
        )
        assert renewed.order_id in result.stdout


if __name__ == "__main__":
    check()
