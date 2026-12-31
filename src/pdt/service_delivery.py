"""When `pdt service` reads its doorbell and checks in with AutoIDM.

The doorbell is a presigned S3 URL that changes when AutoIDM has a command, so a read that finds
nothing new reaches no AutoIDM code. A change asks for a check-in, and a check-in also runs each
`checkin_seconds`, so a lost doorbell only delays a command. The check-in answer sets the intervals.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

BACKOFF_FIRST_SECONDS = 1.0
BACKOFF_MOST_SECONDS = 300.0


@dataclass
class Schedule:
    poll_seconds: int = 10
    checkin_seconds: int = 900
    min_checkin_seconds: int = 10
    last_read: float = 0.0
    last_checkin: float = 0.0
    wanted: bool = True
    failures: int = 0
    retry_at: float = 0.0

    ANSWER_FIELDS = ("poll_seconds", "checkin_seconds", "min_checkin_seconds")

    def apply(self, answer: dict) -> None:
        for name in self.ANSWER_FIELDS:
            value = answer.get(name)
            if type(value) is int and value >= 0:
                setattr(self, name, value)

    def doorbell_due(self, now: float) -> bool:
        return now >= self.last_read + self.poll_seconds

    def doorbell_read(self, status: int, now: float) -> None:
        """A 403 asks for a check-in too, because its answer holds a new URL."""
        if status in (200, 403):
            self.wanted = True
        self.last_read = now

    def checkin_due(self, now: float) -> bool:
        if now < self.retry_at or now < self.last_checkin + self.min_checkin_seconds:
            return False
        return self.wanted or now - self.last_checkin >= self.checkin_seconds

    def checkin_done(self, now: float, more: bool) -> None:
        self.last_checkin = now
        self.wanted = more
        self.failures = 0
        self.retry_at = 0.0

    def checkin_failed(self, now: float) -> None:
        self.failures += 1
        most = min(BACKOFF_FIRST_SECONDS * 2 ** self.failures, BACKOFF_MOST_SECONDS)
        self.retry_at = now + random.uniform(most / 2, most)
