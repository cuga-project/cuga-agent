"""steptrace.py — named, timed spans grouped by step.

A span is one stretch of time with a name ("model", "tool", "checkpoint") and,
optionally, the step it belongs to. The tracer only stores spans and adds them
up; it never decides what a step is. Spans of different names may overlap, so
add up one name at a time, or pass a time window to ``total``.

No third-party imports, so it can be loaded before or without ``cuga``.
"""

from __future__ import annotations

import math
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple


@dataclass(frozen=True)
class Span:
    name: str
    start: float
    end: float
    step: Optional[int] = None
    attrs: Dict[str, Any] = field(default_factory=dict)

    @property
    def seconds(self) -> float:
        return self.end - self.start

    def to_row(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "step": self.step,
            "start": self.start,
            "end": self.end,
            "seconds": self.seconds,
            **self.attrs,
        }


def percentile(values: List[float], fraction: float) -> float:
    """Nearest-rank percentile: the smallest value with at least ``fraction`` of the data at or below it."""
    if not values:
        raise ValueError("percentile of an empty list")
    if not 0.0 < fraction <= 1.0:
        raise ValueError(f"fraction must be in (0, 1], got {fraction}")
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


def describe(values: List[float]) -> Dict[str, float]:
    """Count, total, mean, median, 95th percentile and maximum of a list of seconds."""
    if not values:
        return {"count": 0, "total": 0.0, "mean": 0.0, "median": 0.0, "p95": 0.0, "max": 0.0}
    return {
        "count": len(values),
        "total": sum(values),
        "mean": sum(values) / len(values),
        "median": percentile(values, 0.5),
        "p95": percentile(values, 0.95),
        "max": max(values),
    }


class StepTrace:
    """Collects spans. ``clock`` must be monotonic; tests pass a fake one."""

    def __init__(self, clock: Callable[[], float] = time.perf_counter) -> None:
        self._clock = clock
        self._spans: List[Span] = []

    def now(self) -> float:
        return self._clock()

    def record(
        self, name: str, start: float, end: float, *, step: Optional[int] = None, **attrs: Any
    ) -> Span:
        if end < start:
            raise ValueError(f"span {name!r} ends before it starts ({end} < {start})")
        span = Span(name=name, start=start, end=end, step=step, attrs=dict(attrs))
        self._spans.append(span)
        return span

    @contextmanager
    def span(self, name: str, *, step: Optional[int] = None, **attrs: Any) -> Iterator[Dict[str, Any]]:
        """Time a block. The yielded dict is stored with the span, so the block can add what it learned."""
        extra: Dict[str, Any] = dict(attrs)
        start = self._clock()
        try:
            yield extra
        finally:
            self.record(name, start, self._clock(), step=step, **extra)

    @property
    def spans(self) -> Tuple[Span, ...]:
        return tuple(self._spans)

    def named(self, name: str) -> List[Span]:
        """Spans of one name, in the order they started."""
        return sorted((s for s in self._spans if s.name == name), key=lambda s: s.start)

    def total(self, name: str, *, within: Optional[Tuple[float, float]] = None) -> float:
        """Seconds spent in spans of one name; with ``within``, only spans that lie inside that window."""
        return sum(s.seconds for s in self._inside(name, within))

    def count(self, name: str, *, within: Optional[Tuple[float, float]] = None) -> int:
        return len(self._inside(name, within))

    def sum_attr(self, name: str, attr: str, *, within: Optional[Tuple[float, float]] = None) -> float:
        """Add up one numeric attribute over spans of one name."""
        return sum(s.attrs.get(attr, 0) for s in self._inside(name, within))

    def summary(self) -> Dict[str, Dict[str, float]]:
        names = sorted({s.name for s in self._spans})
        return {name: describe([s.seconds for s in self.named(name)]) for name in names}

    def to_rows(self) -> List[Dict[str, Any]]:
        return [s.to_row() for s in sorted(self._spans, key=lambda s: s.start)]

    def _inside(self, name: str, within: Optional[Tuple[float, float]]) -> List[Span]:
        spans = self.named(name)
        if within is None:
            return spans
        low, high = within
        return [s for s in spans if s.start >= low and s.end <= high]
