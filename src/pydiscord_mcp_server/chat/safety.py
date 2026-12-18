"""Guard rails for the in-Discord chat interface.

The defaults here are the reason a chat message cannot turn into a mass
mutation: only allow-listed people are answered, each of them has a budget,
and destructive tools are refused outright unless an operator turns them on
and then confirms each action with a second message.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

MINUTE = 60.0
HOUR = 3600.0


class RateLimiter:
    """Sliding-window limiter: a per-minute and a per-hour budget per key."""

    def __init__(self, per_minute: int, per_hour: int) -> None:
        self.per_minute = per_minute
        self.per_hour = per_hour
        self._events: dict[str, deque[float]] = {}

    def allow(self, key: str, now: float | None = None) -> bool:
        # 0/0 means the limiter is off: an allow-listed operator has no budget.
        if self.per_minute <= 0 and self.per_hour <= 0:
            return True
        moment = time.monotonic() if now is None else now
        events = self._events.setdefault(key, deque())
        self._prune(events, moment)
        if self.per_minute > 0 and self._count(events, moment, MINUTE) >= self.per_minute:
            return False
        if self.per_hour > 0 and self._count(events, moment, HOUR) >= self.per_hour:
            return False
        events.append(moment)
        return True

    @staticmethod
    def _prune(events: deque[float], now: float) -> None:
        while events and now - events[0] > HOUR:
            events.popleft()

    @staticmethod
    def _count(events: deque[float], now: float, window: float) -> int:
        return sum(1 for stamp in events if now - stamp < window)


@dataclass
class PendingAction:
    """A destructive call waiting for the same person to confirm it."""

    tool: str
    arguments: dict[str, Any]
    created_at: float
    extra: dict[str, Any] = field(default_factory=dict)


class ConfirmationStore:
    """One pending destructive action per channel, expiring quickly."""

    def __init__(self, ttl_seconds: float = 60.0) -> None:
        self.ttl = ttl_seconds
        self._pending: dict[int, PendingAction] = {}

    def put(self, channel_id: int, action: PendingAction) -> None:
        self._pending[channel_id] = action

    def pop(self, channel_id: int, now: float | None = None) -> PendingAction | None:
        moment = time.monotonic() if now is None else now
        action = self._pending.pop(channel_id, None)
        if action is None:
            return None
        if moment - action.created_at > self.ttl:
            return None
        return action

    def clear(self, channel_id: int) -> None:
        self._pending.pop(channel_id, None)


CONFIRM_WORDS = ("أكد", "اكد", "تأكيد", "confirm", "yes")


def is_confirmation(text: str) -> bool:
    lowered = text.strip().lower()
    return any(word in lowered for word in CONFIRM_WORDS)
