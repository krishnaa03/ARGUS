import math
from collections import deque
from datetime import datetime, timedelta


class RollingWindow:
    def __init__(self, window_sec: float) -> None:
        self._span = timedelta(seconds=window_sec)
        self._items: deque[tuple[datetime, float]] = deque()

    def add(self, at: datetime, value: float) -> None:
        self._items.append((at, value))
        self.prune(at)

    def prune(self, now: datetime) -> None:
        cutoff = now - self._span
        while self._items and self._items[0][0] < cutoff:
            self._items.popleft()

    def __len__(self) -> int:
        return len(self._items)

    @property
    def values(self) -> list[float]:
        return [v for _, v in self._items]

    def mean(self) -> float:
        if not self._items:
            return 0.0
        return sum(v for _, v in self._items) / len(self._items)

    def std(self) -> float:
        count = len(self._items)
        if count < 2:
            return 0.0
        mean = self.mean()
        variance = sum((v - mean) ** 2 for _, v in self._items) / (count - 1)
        return math.sqrt(variance)

    def zscore(self, value: float) -> float | None:
        std = self.std()
        if std <= 0.0:
            return None
        return (value - self.mean()) / std
