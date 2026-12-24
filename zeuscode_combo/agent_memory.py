"""Bounded, process-local memory for verified results and failure categories."""

from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import json
import math
import re
import threading
import time


_REASONS = frozenset({
    "disagreement", "invalid_format", "wrong_result", "provider_error", "stale_reference",
})
_INTEGER = re.compile(r"-?(?:0|[1-9][0-9]*)\Z")
_MAX_RESULT = 4096
_MAX_DIGITS = 512
_MAX_ITEMS = 100


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _valid_result(text: str) -> bool:
    if not isinstance(text, str) or len(text) > _MAX_RESULT:
        return False
    if _INTEGER.fullmatch(text):
        return len(text.lstrip("-")) <= _MAX_DIGITS
    try:
        value = json.loads(text, object_pairs_hook=_unique_object,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(value, dict)
        and set(value) == {"items", "sum"}
        and isinstance(value["items"], list)
        and len(value["items"]) <= _MAX_ITEMS
        and all(type(item) is int and len(str(abs(item))) <= _MAX_DIGITS for item in value["items"])
        and type(value["sum"]) is int
        and len(str(abs(value["sum"]))) <= _MAX_DIGITS
    )


@dataclass
class _Entry:
    value: str | None = None
    value_until: float = 0
    reasons: dict[str, float] = field(default_factory=dict)


class Memory:
    """Store only bounded result values and fixed reason labels, never raw keys."""

    def __init__(self, max_entries: int = 128, ttl: float = 300):
        if type(max_entries) is not int or max_entries <= 0:
            raise ValueError("max_entries must be a positive integer")
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("ttl must be a positive finite number")
        self._max_entries = max_entries
        self._ttl = ttl
        self._entries: OrderedDict[bytes, _Entry] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def _key(scope: str, goal: str) -> bytes:
        if not isinstance(scope, str) or not isinstance(goal, str):
            raise TypeError("scope and goal must be strings")
        scope_bytes = scope.encode("utf-8")
        goal_bytes = goal.encode("utf-8")
        return hashlib.sha256(len(scope_bytes).to_bytes(8, "big") + scope_bytes + goal_bytes).digest()

    def _entry(self, key: bytes, now: float, create: bool) -> _Entry | None:
        entry = self._entries.get(key)
        if entry is not None:
            if entry.value is not None and entry.value_until <= now:
                entry.value = None
            entry.reasons = {reason: until for reason, until in entry.reasons.items() if until > now}
            if entry.value is None and not entry.reasons:
                del self._entries[key]
                entry = None
        if entry is None and create:
            while len(self._entries) >= self._max_entries:
                self._entries.popitem(last=False)
            entry = _Entry()
            self._entries[key] = entry
        if entry is not None:
            self._entries.move_to_end(key)
        return entry

    def get(self, scope: str, goal: str) -> str | None:
        key = self._key(scope, goal)
        with self._lock:
            entry = self._entry(key, time.monotonic(), False)
            return entry.value if entry is not None else None

    def remember(self, scope: str, goal: str, verified: str) -> None:
        if not _valid_result(verified):
            raise ValueError("verified result must be a bounded integer or items/sum JSON")
        key = self._key(scope, goal)
        with self._lock:
            now = time.monotonic()
            entry = self._entry(key, now, True)
            entry.value = verified
            entry.value_until = now + self._ttl

    def record(self, scope: str, goal: str, reason: str) -> None:
        if not isinstance(reason, str) or reason not in _REASONS:
            raise ValueError("unknown reason")
        key = self._key(scope, goal)
        with self._lock:
            now = time.monotonic()
            entry = self._entry(key, now, True)
            entry.reasons[reason] = now + self._ttl

    def reasons(self, scope: str, goal: str) -> tuple[str, ...]:
        key = self._key(scope, goal)
        with self._lock:
            entry = self._entry(key, time.monotonic(), False)
            return tuple(entry.reasons) if entry is not None else ()
