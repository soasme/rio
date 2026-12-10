"""Zero-dependency, passive callback-scoped telemetry contracts for Rio.

Follows a strict passive contract:
- Explicit callback-scoped spans (no ambient global state, no public ``end()``).
- Telemetry errors are suppressed so instrumentation never breaks callers.
- Return values and exceptions from instrumented functions are preserved verbatim.
- Automatic ``ok`` / ``error`` status on settlement unless ``set_status()`` was called.
- Post-settlement mutations on a span are ignored.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

SpanStatus = Literal["ok", "error"]


class TelemetrySpan(Protocol):
    """Active span handle passed to a ``start_span`` callback."""

    def add_event(self, name: str, attributes: Mapping[str, Any] | None = None) -> None: ...

    def set_attributes(self, attributes: Mapping[str, Any]) -> None: ...

    def set_status(self, status: SpanStatus, message: str = "") -> None: ...

    def start_span[T](
        self,
        name: str,
        fn: Callable[[TelemetrySpan], T],
        *,
        attributes: Mapping[str, Any] | None = None,
    ) -> T: ...


class TelemetryContext(Protocol):
    """Vendor-neutral tracing context accepted by ``rio.run()`` and ``rio.Session``."""

    def start_span[T](
        self,
        name: str,
        fn: Callable[[TelemetrySpan], T],
        *,
        attributes: Mapping[str, Any] | None = None,
    ) -> T: ...


class _NoopSpan:
    def add_event(self, name: str, attributes: Mapping[str, Any] | None = None) -> None:
        return None

    def set_attributes(self, attributes: Mapping[str, Any]) -> None:
        return None

    def set_status(self, status: SpanStatus, message: str = "") -> None:
        return None

    def start_span[T](
        self,
        name: str,
        fn: Callable[[TelemetrySpan], T],
        *,
        attributes: Mapping[str, Any] | None = None,
    ) -> T:
        return fn(self)


NOOP_TELEMETRY: TelemetryContext = _NoopSpan()


@dataclass
class RecordedEvent:
    """One timestamp-free event recorded inside an ``InMemoryTelemetry`` span."""

    name: str
    attributes: dict[str, Any] = field(default_factory=dict)


@dataclass
class RecordedSpan:
    """Detached snapshot of one span recorded by ``InMemoryTelemetry``."""

    id: int
    parent_id: int | None
    name: str
    attributes: dict[str, Any] = field(default_factory=dict)
    events: list[RecordedEvent] = field(default_factory=list)
    status: SpanStatus = "ok"
    status_message: str = ""
    settled: bool = False
    end_sequence: int | None = None


def _clean_attrs(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    if not attributes:
        return {}
    return {k: v for k, v in attributes.items() if isinstance(k, str) and v is not None}


class _MemorySpan:
    def __init__(self, owner: InMemoryTelemetry, record: RecordedSpan) -> None:
        self._owner = owner
        self._record = record
        self._status_set = False

    def add_event(self, name: str, attributes: Mapping[str, Any] | None = None) -> None:
        with self._owner._lock:
            if self._record.settled:
                return
            self._record.events.append(
                RecordedEvent(name=name, attributes=_clean_attrs(attributes))
            )

    def set_attributes(self, attributes: Mapping[str, Any]) -> None:
        with self._owner._lock:
            if self._record.settled:
                return
            self._record.attributes.update(_clean_attrs(attributes))

    def set_status(self, status: SpanStatus, message: str = "") -> None:
        with self._owner._lock:
            if self._record.settled:
                return
            self._record.status = status
            self._record.status_message = message
            self._status_set = True

    def start_span[T](
        self,
        name: str,
        fn: Callable[[TelemetrySpan], T],
        *,
        attributes: Mapping[str, Any] | None = None,
    ) -> T:
        return self._owner._run_span(name, fn, parent_id=self._record.id, attributes=attributes)


class InMemoryTelemetry:
    """Process-local reference ``TelemetryContext`` recording detached span snapshots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_id = 0
        self._end_seq = 0
        self._spans: list[RecordedSpan] = []

    def start_span[T](
        self,
        name: str,
        fn: Callable[[TelemetrySpan], T],
        *,
        attributes: Mapping[str, Any] | None = None,
    ) -> T:
        return self._run_span(name, fn, parent_id=None, attributes=attributes)

    def _run_span[T](
        self,
        name: str,
        fn: Callable[[TelemetrySpan], T],
        *,
        parent_id: int | None,
        attributes: Mapping[str, Any] | None,
    ) -> T:
        with self._lock:
            self._next_id += 1
            rec = RecordedSpan(
                id=self._next_id,
                parent_id=parent_id,
                name=name,
                attributes=_clean_attrs(attributes),
            )
            self._spans.append(rec)
        span = _MemorySpan(self, rec)
        failed: BaseException | None = None
        try:
            return fn(span)
        except BaseException as exc:
            failed = exc
            raise
        finally:
            with self._lock:
                if not span._status_set:
                    if failed is not None:
                        rec.status = "error"
                        rec.status_message = str(failed)
                    else:
                        rec.status = "ok"
                self._end_seq += 1
                rec.end_sequence = self._end_seq
                rec.settled = True

    def spans(self) -> list[RecordedSpan]:
        """Return detached copies of all recorded spans."""
        with self._lock:
            return [
                RecordedSpan(
                    id=s.id,
                    parent_id=s.parent_id,
                    name=s.name,
                    attributes=dict(s.attributes),
                    events=[RecordedEvent(e.name, dict(e.attributes)) for e in s.events],
                    status=s.status,
                    status_message=s.status_message,
                    settled=s.settled,
                    end_sequence=s.end_sequence,
                )
                for s in self._spans
            ]


def run_in_span[T](
    telemetry: TelemetryContext | None,
    name: str,
    fn: Callable[[TelemetrySpan], T],
    *,
    attributes: Mapping[str, Any] | None = None,
) -> T:
    """Invoke ``fn`` inside a passive span; telemetry adapter errors never break ``fn``."""
    ctx = telemetry if telemetry is not None else NOOP_TELEMETRY
    called = False
    outcome: list[T] = []
    raised: list[BaseException] = []

    def _wrapped(span: TelemetrySpan) -> T:
        nonlocal called
        called = True
        try:
            val = fn(span)
            outcome.append(val)
            return val
        except BaseException as exc:
            raised.append(exc)
            raise

    try:
        return ctx.start_span(name, _wrapped, attributes=attributes)
    except BaseException:
        if raised:
            raise raised[0] from None
        if outcome:
            return outcome[0]
        if not called:
            return fn(_NoopSpan())
        raise


def safe_span_attrs(span: TelemetrySpan, attributes: Mapping[str, Any]) -> None:
    """Best-effort attribute enrichment that never raises."""
    with suppress(Exception):
        span.set_attributes(attributes)
