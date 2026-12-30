import math
from dataclasses import dataclass, field
from datetime import datetime, timezone


def check_is_integer(value) -> bool:
    """A real int: not bool (True is an int in Python), not float, not str."""
    return isinstance(value, int) and not isinstance(value, bool)


def check_is_positive_integer(value) -> bool:
    return check_is_integer(value) and value > 0


def check_is_correct_reason(reason):
    return isinstance(reason, str) and reason.strip() != ""


def utc_now():
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class FramesEntry:
    amount: int
    reason: str
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self):
        if not check_is_integer(self.amount) or self.amount == 0:
            raise ValueError(f"amount must be a non-zero integer, got {self.amount!r}")
        if not check_is_correct_reason(self.reason):
            raise ValueError(f"reason must be a non-empty string, got {self.reason!r}")
        if not isinstance(self.created_at, datetime) or self.created_at.tzinfo is None:
            raise ValueError(f"created_at must be an aware datetime, got {self.created_at!r}")


class Wallet:
    def __init__(self, entries=()):
        self._entries = list(entries)
        for entry in self._entries:
            if not isinstance(entry, FramesEntry):
                raise TypeError(f"Wallet accepts only FramesEntry, got {type(entry).__name__}")

    @property
    def entries(self):
        return tuple(self._entries)

    @property
    def balance(self):
        return sum(entry.amount for entry in self._entries)

    @property
    def level(self):
        balance = self.balance
        if balance <= 0:
            return 1
        return max(1, int(0.1 * math.sqrt(balance)))

    def award(self, amount, reason):
        if not check_is_positive_integer(amount):
            raise ValueError(f"award amount must be a positive integer, got {amount!r}")
        entry = FramesEntry(amount, reason)
        self._entries.append(entry)
        return entry

    def revoke(self, amount, reason):
        if not check_is_positive_integer(amount):
            raise ValueError(f"revoke amount must be a positive integer, got {amount!r}")
        if not check_is_correct_reason(reason):
            # checked here too: with nothing to revoke no FramesEntry is created to check it
            raise ValueError(f"reason must be a non-empty string, got {reason!r}")
        to_revoke = min(amount, self.balance)
        if to_revoke <= 0:
            return None
        entry = FramesEntry(-to_revoke, reason)
        self._entries.append(entry)
        return entry

    def __len__(self):
        return len(self._entries)

    def __iter__(self):
        for entry in tuple(self._entries):
            yield entry

    def __repr__(self):
        return f"{self.__class__.__name__}(balance={self.balance}, level={self.level}, entries={len(self)})"