"""Time: the wall clock (injectable as `STEWARD_CLOCK`) and the hybrid logical clock that orders events."""

from __future__ import annotations

import datetime
import re
from collections.abc import Mapping
from typing import NamedTuple

# ASCII digits alone: `\d` takes any script's, and such a text sorts above every clock (#452)
HLC_PATTERN = re.compile(r"([0-9]{13})-([0-9]{4})")
MAX_COUNTER = 9999
MAX_WALL = 10**13 - 1  # the most milliseconds 13 digits hold: 2286-11-20
# Milliseconds a clock in the logs may run past this host's wall clock, far past any skew between hosts: a
# line further ahead is invalid (`eventread.accepted`), so no line can run the clock to its end (#452).
AHEAD = 24 * 60 * 60 * 1000


def now(environ: Mapping[str, str]) -> datetime.datetime:
    """The current UTC time, or `STEWARD_CLOCK` (an ISO 8601 time; a naive one is UTC) when it is set.

    Refuses a time the event clock cannot encode: before 1970, or past 13 digits of milliseconds.
    """
    fixed = environ.get("STEWARD_CLOCK")
    if not fixed:
        moment = datetime.datetime.now(datetime.UTC)
    else:
        try:
            moment = datetime.datetime.fromisoformat(fixed)
            moment = moment.replace(tzinfo=datetime.UTC) if moment.tzinfo is None else moment
            moment = moment.astimezone(datetime.UTC)
        except (ValueError, OverflowError):
            raise ValueError(
                f"STEWARD_CLOCK is not an ISO 8601 time in UTC's years 1 to 9999: {fixed!r}"
            ) from None
    if not 0 <= millis(moment) <= MAX_WALL:
        raise ValueError(f"the clock reads {moment.isoformat()}, outside the event clock's 1970 to 2286")
    return moment


def span(seconds: float) -> str:
    """A duration as people read it, to its two largest units: `45s`, `25m`, `1h05m`, `2d03h`."""
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    if days:
        return f"{days}d{hours:02d}h"
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m" if minutes else f"{seconds}s"


def aware(text: object) -> datetime.datetime | None:
    """`text` as an ISO time with its offset, or None for one a synced line left missing, malformed or naive,
    which no time can be compared with (#452)."""
    try:
        moment = datetime.datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def millis(moment: datetime.datetime) -> int:
    return int(moment.timestamp() * 1000)


def iso(moment: datetime.datetime) -> str:
    """`2026-10-16T04:37:12.345Z`: UTC with milliseconds, so the text sorts as the time does."""
    return (
        moment.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"
    )


class Hlc(NamedTuple):
    """A hybrid logical clock value: wall milliseconds, then a counter for events within one millisecond.

    Its text form `<13-digit ms>-<4-digit counter>` sorts as the value does.
    """

    wall: int
    counter: int

    def __str__(self) -> str:
        return f"{self.wall:013d}-{self.counter:04d}"

    @classmethod
    def parse(cls, text: object) -> Hlc | None:
        match = HLC_PATTERN.fullmatch(text) if isinstance(text, str) else None
        return cls(int(match.group(1)), int(match.group(2))) if match else None

    def tick(self, wall: int) -> Hlc:
        """The next value after this one at physical time `wall`: never below this one, whatever `wall` is.

        Refuses (ValueError) to pass the largest value its text form holds, which a synced log can reach.
        """
        if wall > self.wall:
            return Hlc(wall, 0)
        if self.counter < MAX_COUNTER:
            return Hlc(self.wall, self.counter + 1)
        if self.wall >= MAX_WALL:
            raise ValueError(f"the event clock is at {self}, the largest it can encode, so it cannot advance")
        return Hlc(self.wall + 1, 0)

    def date(self) -> str:
        """The UTC day of its wall part: the day file an event with this clock goes to."""
        return datetime.datetime.fromtimestamp(self.wall / 1000, datetime.UTC).strftime("%Y-%m-%d")
