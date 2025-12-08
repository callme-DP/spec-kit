#!/usr/bin/env python3
"""
Aggregate macOS Screen Time data from knowledgeC.db.
Requires Full Disk Access for the calling process.
"""
from __future__ import annotations

import argparse
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Iterable, List


APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)
DEFAULT_STREAMS = ["/app/usage", "/app/webUsage", "/app/mediaUsage"]


@dataclass(frozen=True)
class UsageRecord:
    bundle_id: str
    seconds: float


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Read macOS Screen Time (per-app usage) from knowledgeC.db")
    parser.add_argument(
        "--date",
        type=str,
        help="Target date in YYYY-MM-DD (default: today, local time)",
    )
    parser.add_argument(
        "--last-24h",
        action="store_true",
        help="Use the last 24 hours instead of a calendar day",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Number of apps to show, ordered by usage (default: 20)",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=Path.home() / "Library/Application Support/Knowledge/knowledgeC.db",
        help="Path to knowledgeC.db (default: user's Knowledge database)",
    )
    return parser.parse_args()


def parse_date(date_str: str | None) -> date:
    if not date_str:
        return datetime.now().astimezone().date()
    return datetime.strptime(date_str, "%Y-%m-%d").date()


def apple_timestamp(dt: datetime) -> float:
    """Convert aware datetime to Apple's epoch seconds (since 2001-01-01 UTC)."""
    return (dt.astimezone(timezone.utc) - APPLE_EPOCH).total_seconds()


def load_usage(db_path: Path, start_dt: datetime, end_dt: datetime, streams: List[str]) -> List[UsageRecord]:
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found: {db_path}")

    start_ts = apple_timestamp(start_dt)
    end_ts = apple_timestamp(end_dt)

    uri = f"file:{db_path}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row

    query = """
        SELECT
            ZVALUESTRING AS bundle_id,
            ZSTARTDATE,
            ZENDDATE
        FROM ZOBJECT
        WHERE ZSTREAMNAME IN ({placeholders})
          AND ZSTARTDATE < ?
          AND COALESCE(ZENDDATE, ZSTARTDATE) > ?
    """.format(
        placeholders=",".join(["?"] * len(streams))
    )

    try:
        durations: dict[str, float] = {}
        params = [*streams, end_ts, start_ts]
        rows = conn.execute(query, params).fetchall()
        for row in rows:
            bundle_id = row["bundle_id"] or "unknown"
            start = row["ZSTARTDATE"]
            end = row["ZENDDATE"] or start

            # Only count the portion that overlaps the target day to avoid losing
            # sessions that started before midnight or ended after.
            clipped_start = max(start, start_ts)
            clipped_end = min(end, end_ts)
            overlap = clipped_end - clipped_start

            if overlap > 0:
                durations[bundle_id] = durations.get(bundle_id, 0.0) + overlap

        records = [UsageRecord(bundle_id=bundle_id, seconds=seconds) for bundle_id, seconds in durations.items()]
        return sorted(records, key=lambda r: r.seconds, reverse=True)
    finally:
        conn.close()


def format_duration(seconds: float) -> str:
    total_seconds = int(seconds)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def print_usage(records: Iterable[UsageRecord], label: str, limit: int) -> None:
    print(f"Screen time for {label}")
    print("-" * 60)

    shown = 0
    for record in records:
        if shown >= limit:
            break
        print(f"{record.bundle_id:<40} {format_duration(record.seconds)}")
        shown += 1

    if shown == 0:
        print("No usage records found (check permissions or try another date).")


def main() -> None:
    args = parse_args()
    tznow = datetime.now().astimezone()

    if args.last_24h:
        start_dt = tznow - timedelta(hours=24)
        end_dt = tznow
        label = "last 24 hours (rolling)"
    else:
        target_day = parse_date(args.date)
        start_dt = datetime.combine(target_day, time.min).astimezone()
        end_dt = start_dt + timedelta(days=1)
        label = f"{target_day.isoformat()} (local day)"

    records = load_usage(args.db_path, start_dt, end_dt, DEFAULT_STREAMS)
    print_usage(records, label, args.limit)


if __name__ == "__main__":
    main()
