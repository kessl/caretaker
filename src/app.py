"""Placeholder app: records free disk space once per run.

This module is the stand-in for your actual application. The caretaker pattern
does not care what the app is; it only needs the app to

  1. run on a timer or as a service (ops/caretaker-app.timer),
  2. keep state somewhere the agent can inspect (here: SQLite in data/),
  3. print to stdout so failures land in journald.

Replace this module and its systemd unit; keep the shape.
"""

import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "app.db"


def main():
    DB.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB)
    db.execute("CREATE TABLE IF NOT EXISTS disk_free (time TEXT, bytes INTEGER)")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    free = shutil.disk_usage("/").free
    db.execute("INSERT INTO disk_free VALUES (?, ?)", (now, free))
    db.commit()
    print(f"{now} recorded {free} bytes free")
