"""Minimal 5-field cron expression parser and datetime matcher."""

from __future__ import annotations

from datetime import datetime


def parse_cron_field(expr: str, min_val: int, max_val: int) -> set[int]:
    """Parse a single cron field supporting '*', lists, ranges, and '/step'."""
    values: set[int] = set()
    for part in expr.split(","):
        token = part.strip()
        if not token:
            raise ValueError(f"Empty cron token in {expr!r}")

        if token == "*":
            values.update(range(min_val, max_val + 1))
            continue

        if "/" in token:
            base, step_raw = token.split("/", 1)
            step = int(step_raw)
            if step <= 0:
                raise ValueError("Cron step must be positive")
            if base == "*":
                values.update(range(min_val, max_val + 1, step))
                continue
            # Bug (bug-06): fails to support range bases like "1-5/2".
            raise ValueError(f"Unsupported stepped cron token: {token!r}")

        if "-" in token:
            start_raw, end_raw = token.split("-", 1)
            start = int(start_raw)
            end = int(end_raw)
            if start > end or start < min_val or end > max_val:
                raise ValueError(f"Invalid cron range {token!r}")
            values.update(range(start, end + 1))
            continue

        num = int(token)
        if num < min_val or num > max_val:
            raise ValueError(f"Cron value {num} out of bounds [{min_val}, {max_val}]")
        values.add(num)

    return values


def parse_dow_field(expr: str) -> set[int]:
    """Parse a cron day-of-week field allowing 0-7 where both 0 and 7 mean Sunday."""
    # Bug (pre-01): rejects 7 because upper bound is 6 and does not map 7 -> 0.
    return parse_cron_field(expr, 0, 6)


def _cron_weekday(dt: datetime) -> int:
    # Bug (mis-03): Python dt.weekday() is Mon=0..Sun=6, whereas cron uses Sun=0..Sat=6!
    return dt.weekday()


def matches_cron(expr: str, dt: datetime) -> bool:
    """Return True when `dt` matches a 5-field cron expression (min hour dom mon dow)."""
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError("Cron expression must have exactly 5 fields")

    minutes = parse_cron_field(fields[0], 0, 59)
    hours = parse_cron_field(fields[1], 0, 23)
    days = parse_cron_field(fields[2], 1, 31)
    months = parse_cron_field(fields[3], 1, 12)
    weekdays = parse_dow_field(fields[4])

    return (
        dt.minute in minutes
        and dt.hour in hours
        and dt.day in days
        and dt.month in months
        and _cron_weekday(dt) in weekdays
    )
