import logging
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta

from app_settings import DATA_DIR


USAGE_FILE = DATA_DIR / "usage.sqlite3"
BASE_METRICS = ("tokens", "characters", "words")
DIRECTION_METRICS = tuple(f"{direction}_{metric}" for direction in ("input", "output") for metric in BASE_METRICS)
METRICS = BASE_METRICS + DIRECTION_METRICS
logger = logging.getLogger(__name__)


def estimate_tokens(text):
    return (len(text.encode("utf-8")) + 3) // 4


def usage_columns(db):
    return {column[1] for column in db.execute("PRAGMA table_info(usage)")}


def record_usage(prompt, reply):
    now = datetime.now()
    incoming = (estimate_tokens(prompt), len(prompt), len(prompt.split()))
    outgoing = (estimate_tokens(reply), len(reply), len(reply.split()))
    totals = tuple(left + right for left, right in zip(incoming, outgoing))
    try:
        USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(USAGE_FILE)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            direction_columns = ", ".join(f"{metric} INTEGER NOT NULL DEFAULT 0" for metric in DIRECTION_METRICS)
            db.execute(f"""
                CREATE TABLE IF NOT EXISTS usage (
                    day TEXT, hour INTEGER, tokens INTEGER, characters INTEGER, words INTEGER,
                    {direction_columns},
                    PRIMARY KEY (day, hour)
                )
            """)
            columns = usage_columns(db)
            for metric in DIRECTION_METRICS:
                if metric not in columns:
                    db.execute(f"ALTER TABLE usage ADD COLUMN {metric} INTEGER NOT NULL DEFAULT 0")
            columns = ", ".join(METRICS)
            parameters = ", ".join("?" for _ in range(len(METRICS) + 2))
            updates = ", ".join(f"{metric} = {metric} + excluded.{metric}" for metric in METRICS)
            db.execute(f"""
                INSERT INTO usage (day, hour, {columns}) VALUES ({parameters})
                ON CONFLICT(day, hour) DO UPDATE SET {updates}
            """, (now.date().isoformat(), now.hour, *totals, *incoming, *outgoing))
    except (OSError, sqlite3.Error):
        logger.warning("Usage counters could not be saved")


def clear_usage():
    if not USAGE_FILE.is_file():
        return True
    try:
        with closing(sqlite3.connect(USAGE_FILE)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if usage_columns(db):
                db.execute("DELETE FROM usage")
        return True
    except (OSError, sqlite3.Error):
        logger.warning("Usage counters could not be cleared")
        return False


def get_usage(period):
    if period not in ("day", "week", "month", "all"):
        raise ValueError("Unknown usage period")
    today = datetime.now().date()
    hourly = period == "day"
    days = {"day": 1, "week": 7, "month": 30}.get(period)
    start = today - timedelta(days=days - 1) if days else None
    rows = []
    if USAGE_FILE.is_file():
        with closing(sqlite3.connect(USAGE_FILE)) as db:
            columns = usage_columns(db)
            metrics = [metric if metric in columns else "0" for metric in METRICS]
            if columns and hourly:
                rows = db.execute(
                    f"SELECT hour, {', '.join(metrics)} FROM usage WHERE day = ?", (today.isoformat(),)
                ).fetchall()
            elif columns:
                totals = ", ".join(f"SUM({metric})" for metric in metrics)
                rows = db.execute(f"""
                    SELECT day, {totals} FROM usage
                    WHERE day BETWEEN ? AND ? GROUP BY day ORDER BY day
                """, (start.isoformat() if start else "", today.isoformat())).fetchall()
    if not start and rows:
        start = date.fromisoformat(rows[0][0])
    values = {key: counts for key, *counts in rows}
    if hourly:
        keys = range(24)
    elif start:
        keys = ((start + timedelta(days=offset)).isoformat() for offset in range((today - start).days + 1))
    else:
        keys = ()
    return [
        {"label": key, **dict(zip(METRICS, values.get(key, (0,) * len(METRICS))))}
        for key in keys
    ]
