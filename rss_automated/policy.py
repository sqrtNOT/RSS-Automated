"""Per-feed policy and filters (spec section 6.4).

filters keys (all optional):
    shorts          "include" | "exclude"
    live            "include" | "exclude"     (live streams and premieres)
    live_mode       "wait" | "record"         (wait for the VOD, or record while live)
    title_include   regex
    title_exclude   regex
    min_duration    seconds
    max_duration    seconds
    max_age_days    int
A failing filter demotes an auto item to manual review; it never drops it.
"""

from __future__ import annotations

import re
import time
from typing import Any

from . import db


def _regex(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern, re.I) if pattern else None
    except re.error:
        return None


def too_old(published: float | None, filters: dict[str, Any], now: float | None = None) -> bool:
    days = filters.get("max_age_days")
    if not days or not published:
        return False
    return (now or time.time()) - published > float(days) * 86400


def check_feed_filters(item: dict[str, Any], filters: dict[str, Any]) -> str | None:
    """Filters decidable from feed data. Returns the reason an item fails, or None."""
    kind = item.get("media_kind")
    if filters.get("shorts") == "exclude" and kind == "short":
        return "Shorts are excluded"
    if filters.get("live") == "exclude" and kind in ("live", "upcoming"):
        return "Live streams and premieres are excluded"
    title = item.get("title") or ""
    inc = _regex(filters.get("title_include", ""))
    if inc and not inc.search(title):
        return "Title doesn't match the include filter"
    exc = _regex(filters.get("title_exclude", ""))
    if exc and exc.search(title):
        return "Title matches the exclude filter"
    return None


def needs_probe(filters: dict[str, Any]) -> bool:
    return bool(filters.get("min_duration") or filters.get("max_duration"))


def check_probe_filters(info: dict[str, Any], filters: dict[str, Any]) -> str | None:
    """Filters that need yt-dlp metadata (duration, live status)."""
    duration = info.get("duration")
    if duration:
        if filters.get("min_duration") and duration < float(filters["min_duration"]):
            return "Shorter than the minimum duration"
        if filters.get("max_duration") and duration > float(filters["max_duration"]):
            return "Longer than the maximum duration"
    if filters.get("live") == "exclude" and info.get("live_status") in ("is_live", "is_upcoming", "was_live", "post_live"):
        return "Live streams and premieres are excluded"
    return None


def state_for_new_item(policy: str, filter_failure: str | None) -> str:
    if policy == "auto":
        return db.PENDING_REVIEW if filter_failure else db.QUEUED
    if policy == "manual":
        return db.PENDING_REVIEW
    return db.NEW


def validate_filters(filters: dict[str, Any]) -> list[str]:
    problems = []
    for key in ("title_include", "title_exclude"):
        if filters.get(key) and _regex(filters[key]) is None:
            problems.append(f"{key} is not a valid regular expression")
    for key in ("min_duration", "max_duration", "max_age_days"):
        v = filters.get(key)
        if v not in (None, "", 0):
            try:
                if float(v) < 0:
                    raise ValueError
            except (TypeError, ValueError):
                problems.append(f"{key} must be a positive number")
    return problems
