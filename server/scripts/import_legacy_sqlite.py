"""One-time import of the old desktop admin's data into MySQL.

    python -m server.scripts.import_legacy_sqlite --sqlite "%USERPROFILE%\\.office_tracker_admin\\tracker.db" [--dry-run]

Imports employees, status_history and daily totals (daily_summary plus the
still-live today_* counters). Screenshots and capture requests are NOT
imported — the old PNGs stay in the local folder as an archive.

The SQLite file is opened read-only and never modified. Imported rows have
no device (device_id NULL); when an employee installs the new client, the
admin links that device to the imported employee on the Devices page so the
history continues under one record. The import refuses to run twice.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import date, datetime
from typing import Dict

from sqlalchemy import func, select

from server.app.db import session_scope
from server.app.models import DailySummary, Employee, StatusHistory
from server.app.security import utcnow


def _dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None   # legacy values are naive UTC
    except (TypeError, ValueError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sqlite", required=True, help="path to the legacy tracker.db")
    parser.add_argument("--dry-run", action="store_true", help="read and report counts only")
    args = parser.parse_args()

    path = os.path.expandvars(os.path.expanduser(args.sqlite))
    if not os.path.exists(path):
        print(f"Not found: {path}", file=sys.stderr)
        return 1
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    employees = src.execute("SELECT * FROM employees ORDER BY id").fetchall()
    history = src.execute("SELECT * FROM status_history ORDER BY id").fetchall()
    daily = src.execute("SELECT * FROM daily_summary").fetchall() if "daily_summary" in tables else []
    print(f"Legacy DB: {len(employees)} employees, {len(history)} status changes, {len(daily)} daily totals.")
    if args.dry_run:
        return 0

    with session_scope() as db:
        already = db.scalar(select(func.count(StatusHistory.id)).where(StatusHistory.device_id.is_(None),
                                                                         StatusHistory.client_event_id.is_(None)))
        if already:
            print("Legacy rows are already present in MySQL — refusing to import twice.", file=sys.stderr)
            return 2

        now = utcnow()
        by_name: Dict[str, Employee] = {}
        for r in employees:
            e = Employee(
                name=r["name"][:120], created_at=_dt(r["created_at"]) or now, current_status=r["current_status"],
                current_reason=(r["current_reason"] or None), last_seen_at=_dt(r["last_seen"]), last_ip=r["ip_address"],
            )
            db.add(e)
            by_name[r["name"]] = e
        db.flush()

        def employee_for(name: str) -> Employee:
            if name not in by_name:   # history for someone missing from employees
                by_name[name] = Employee(name=name[:120], created_at=now)
                db.add(by_name[name])
                db.flush()
            return by_name[name]

        for r in history:
            ts = _dt(r["timestamp"])
            if ts is None:
                continue
            db.add(StatusHistory(
                employee_id=employee_for(r["employee_name"]).id, from_status=(r["from_status"] or "-")[:16],
                to_status=(r["to_status"] or "")[:16], reason=(r["reason"] or None), occurred_at=ts,
                ip_address=r["ip_address"],
            ))

        totals: Dict[tuple, list] = {}
        for r in daily:
            key = (r["employee_name"], r["day"])
            totals[key] = [max(totals.get(key, [0, 0])[0], r["active_seconds"] or 0),
                           max(totals.get(key, [0, 0])[1], r["idle_seconds"] or 0)]
        for r in employees:   # the last day's counters were still live, not yet archived
            stats_day = r["stats_day"] if "stats_day" in r.keys() else None
            if stats_day:
                key = (r["name"], stats_day)
                cur = totals.get(key, [0, 0])
                totals[key] = [max(cur[0], r["today_active_seconds"] or 0), max(cur[1], r["today_idle_seconds"] or 0)]
        for (name, day), (active, idle) in totals.items():
            db.add(DailySummary(employee_id=employee_for(name).id, device_id=None, day=date.fromisoformat(day),
                                active_seconds=active, idle_seconds=idle, updated_at=now))

        print(f"Imported {len(by_name)} employees, {len(history)} status changes, {len(totals)} daily totals.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
