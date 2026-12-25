"""Read-only liveness check; never creates a ledger or calls a model/broker."""

import argparse
import json
import sqlite3
from pathlib import Path

from .config import Settings
from .models import dt, now
from .risk import rollover_window


def check_health(cfg):
    uri = Path(cfg.database).resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=5) as db:

        def read(scope, key):
            row = db.execute(
                "SELECT body FROM documents WHERE scope=? AND kind='state' AND key=?", (scope, key)
            ).fetchone()
            return json.loads(row[0]) if row else None

        experiment = read("global", "active")
        if not experiment:
            raise ValueError("No initialized experiment")
        heartbeat = read(experiment["id"], "heartbeat")
        recon = read(experiment["id"], "reconciliation")
        if not heartbeat or not recon or not recon.get("ok"):
            raise ValueError("Heartbeat or successful reconciliation missing")
        current = now()
        limit = read(experiment["id"], "loss_limit")
        if not limit or not limit.get("at"):
            raise ValueError("Daily loss baseline missing")
        for item in (heartbeat, recon, limit):
            age = (current - dt(item["at"])).total_seconds()
            if not -5 <= age <= max(300, cfg.poll_seconds * 5):
                raise ValueError("Monitoring or reconciliation is stale")
        review = read(experiment["id"], "position_review")
        if limit.get("latched") or limit.get("breached"):
            raise ValueError("Portfolio loss limit requires operator attention")
        daily = limit.get("daily") or {}
        pending = (
            daily.get("rollover_pending") is True
            and daily.get("valid") is False
            and daily.get("breached") is False
            and rollover_window(daily.get("date"), current)
        )
        if daily.get("breached") or (daily.get("valid") is not True and not pending):
            raise ValueError("Daily loss baseline requires operator attention")
        if review and review.get("issues"):
            raise ValueError("Held-position review requires operator attention")
        return pending


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.toml")
    args = parser.parse_args()
    try:
        pending = check_health(Settings.load(args.config))
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"Unhealthy: {type(error).__name__}")
        return 1
    if pending:
        print("Monitoring current. Awaiting overnight broker balance. New purchases blocked.")
    else:
        print("Healthy: recent monitoring and successful reconciliation")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
