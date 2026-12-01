import logging
import os
import zoneinfo
from pathlib import Path

logger = logging.getLogger("slate.time_zone")
DEFAULT_ZONE = "America/Indiana/Indianapolis"
POSIX_LIMIT = 48
KNOWN = {
    "America/Indiana/Indianapolis": "EST5EDT,M3.2.0,M11.1.0",
    "America/New_York": "EST5EDT,M3.2.0,M11.1.0",
    "America/Chicago": "CST6CDT,M3.2.0,M11.1.0",
    "America/Denver": "MST7MDT,M3.2.0,M11.1.0",
    "America/Phoenix": "MST7",
    "America/Los_Angeles": "PST8PDT,M3.2.0,M11.1.0",
    "Asia/Kolkata": "IST-5:30",
    "Europe/London": "GMT0BST,M3.5.0/1,M10.5.0",
    "UTC": "UTC0",
}


def posix_rule(zone: str) -> str | None:
    for root in zoneinfo.TZPATH:
        path = Path(root) / zone
        try:
            lines = path.read_bytes().rstrip(b"\n").rsplit(b"\n", 1)
        except OSError:
            continue
        if len(lines) == 2 and lines[1]:
            return lines[1].decode("ascii", "replace")
    return KNOWN.get(zone)


def default_zone() -> str:
    configured = os.getenv("SLATE_TIME_ZONE", "").strip()
    if not configured:
        return DEFAULT_ZONE
    try:
        zoneinfo.ZoneInfo(configured)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        logger.error(
            "slate.time_zone: SLATE_TIME_ZONE %r is not a time zone; using %s",
            configured,
            DEFAULT_ZONE,
        )
        return DEFAULT_ZONE
    return configured


def device_time_zone(home_zone: str | None = None) -> str | None:
    rule = None if home_zone else os.getenv("SLATE_TIME_ZONE_POSIX")
    zone = home_zone or default_zone()
    if not rule:
        rule = posix_rule(zone)
    if not rule or len(rule) > POSIX_LIMIT or not rule.isascii():
        logger.error("slate.time_zone: no usable POSIX rule for %r", zone)
        return None
    return rule
