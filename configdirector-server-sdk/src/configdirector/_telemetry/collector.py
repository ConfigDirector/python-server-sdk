"""Collecting config evaluations and reporting them on an interval."""

from __future__ import annotations

import random
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Protocol

from .._clock import SYSTEM_CLOCK, Clock
from .._http import HttpClient
from .._transport.retry_of_a_failed_request import (
    RejectedTelemetryReport,
    telemetry_pause_after_a_rejected_report,
    wait_in_words,
)
from .._version import SdkIdentity
from ..types import ConfigDirectorLogger, ConfigType, ConfigValue, Context, EvaluationReason
from .context_size_limits import first_size_limit_passed_by
from .events import EvaluatedConfigEvent
from .queue import (
    ContextRegistry,
    EventQueue,
    InvalidContextRecording,
    InvalidContextSubmissions,
    TrackedEventQueue,
    aggregate,
)
from .reported_context import reported_context_of
from .reporter import (
    EventReport,
    EventReporter,
    HttpEventReporter,
    NothingToReport,
    ReportAccepted,
    ReportFailedAnotherWay,
    ReportRejected,
    TelemetryReportOutcome,
    TelemetryUrlUnusable,
)
from .tracked_events import TRACKED_EVENT_WARNING_MESSAGES, TrackedEventAdmission

__all__ = [
    "DEFAULT_EVENT_QUEUE_LIMIT",
    "DEFAULT_FLUSH_INTERVAL",
    "MAX_EVENT_QUEUE_LIMIT",
    "MIN_EVENT_QUEUE_LIMIT",
    "TelemetryCollector",
    "TelemetryCollectorOptions",
    "TelemetryProtocol",
]

DEFAULT_EVENT_QUEUE_LIMIT = 5_000
DEFAULT_FLUSH_INTERVAL = 30.0

MIN_EVENT_QUEUE_LIMIT = 100
MAX_EVENT_QUEUE_LIMIT = 100_000

# The first flush comes early so that a process that runs briefly still reports what it evaluated.
_INITIAL_FLUSH_DELAY = 5.0

# How long close() waits for a report already in flight to return.
_JOIN_TIMEOUT = 5.0

# The queue limit is split between the two things a report carries. Evaluations outnumber the
# distinct contexts they were evaluated against by a wide margin, so they get the larger share.
_EVALUATION_SHARE = 7


@dataclass(frozen=True, slots=True)
class TelemetryCollectorOptions:
    server_sdk_key: str
    base_url: str
    meta_context: Mapping[str, str]
    sdk_identity: SdkIdentity
    logger: ConfigDirectorLogger
    # Owned by the client and shared with the transport. Unused when `reporter` is supplied.
    http: HttpClient = field(default_factory=HttpClient)
    event_queue_limit: int = DEFAULT_EVENT_QUEUE_LIMIT
    flush_interval: float = DEFAULT_FLUSH_INTERVAL
    initial_flush_delay: float = _INITIAL_FLUSH_DELAY
    # Supplied by tests; in production the collector builds its own HTTP reporter.
    reporter: EventReporter | None = field(default=None, compare=False)
    clock: Clock = field(default=SYSTEM_CLOCK, compare=False)
    random_fraction: Callable[[], float] = field(default=random.random, compare=False)


class _CollectionState(Enum):
    COLLECTING = auto()
    PAUSED_AFTER_A_REJECTED_REPORT = auto()
    ENDED_BY_AN_UNUSABLE_URL = auto()
    CLOSED = auto()


@dataclass(frozen=True, slots=True)
class _FlushAfter:
    seconds: float


@dataclass(frozen=True, slots=True)
class _CollectAgainAfter:
    seconds: float


@dataclass(frozen=True, slots=True)
class _NoMoreFlushes:
    pass


_NextFlush = _FlushAfter | _CollectAgainAfter | _NoMoreFlushes


@dataclass(frozen=True, slots=True)
class _TelemetryPaused:
    pause_seconds: float


@dataclass(frozen=True, slots=True)
class _RejectedAfterClose:
    pass


_ConsequenceOfARejectedReport = _TelemetryPaused | _RejectedAfterClose


class TelemetryProtocol(Protocol):
    def record_evaluation(
        self,
        *,
        key: str,
        default: ConfigValue,
        value: ConfigValue,
        used_default: bool,
        reason: EvaluationReason,
        context: Context | None = None,
        config_type: ConfigType | None = None,
        value_id: str | None = None,
        variation_id: str | None = None,
        rule_id: str | None = None,
        share_id: str | None = None,
    ) -> None: ...

    def record_invalid_context(self, kind_sample: str) -> InvalidContextRecording: ...

    def record_tracked_event(self, admission: TrackedEventAdmission) -> None: ...

    def close(self) -> None: ...

    def restart_in_forked_process(self) -> None: ...


class TelemetryCollector:
    def __init__(self, options: TelemetryCollectorOptions) -> None:
        self._logger = options.logger
        self._flush_interval = options.flush_interval
        self._initial_flush_delay = options.initial_flush_delay
        self._reporter = options.reporter or HttpEventReporter(
            server_sdk_key=options.server_sdk_key,
            base_url=options.base_url,
            meta_context=options.meta_context,
            sdk_identity=options.sdk_identity,
            logger=options.logger,
            http=options.http,
        )

        self._clock = options.clock
        self._random_fraction = options.random_fraction
        self._event_queue_limit = options.event_queue_limit
        self._state = _CollectionState.COLLECTING
        self._rejected_reports_in_a_row = 0
        self._begin_with_nothing_collected()
        self._begin_with_unheld_locks()
        self._begin_reporting_on_the_interval()

    def record_evaluation(
        self,
        *,
        key: str,
        default: ConfigValue,
        value: ConfigValue,
        used_default: bool,
        reason: EvaluationReason,
        context: Context | None = None,
        config_type: ConfigType | None = None,
        value_id: str | None = None,
        variation_id: str | None = None,
        rule_id: str | None = None,
        share_id: str | None = None,
    ) -> None:
        if not self._is_collecting():
            return

        # An anonymous context still targets rules, but it is not persisted and must not be
        # identifiable in what is reported.
        reported_context = reported_context_of(context)
        if context is not None and reported_context is not None:
            passed_size_limit = first_size_limit_passed_by(context)
            if passed_size_limit is None:
                self._contexts.add(*reported_context, context)
            else:
                self._invalid_contexts.record_over_size_limit(passed_size_limit)
        context_kind, context_id = reported_context or (None, None)

        self._events.push(
            EvaluatedConfigEvent.of(
                key=key,
                default=default,
                value=value,
                used_default=used_default,
                reason=reason,
                context_id=context_id,
                context_kind=context_kind,
                config_type=config_type,
                value_id=value_id,
                variation_id=variation_id,
                rule_id=rule_id,
                share_id=share_id,
            )
        )

    def record_invalid_context(self, kind_sample: str) -> InvalidContextRecording:
        with self._lock:
            if self._state is _CollectionState.COLLECTING:
                return self._invalid_contexts.record(kind_sample)
            return self._invalid_contexts_while_not_collecting.record(kind_sample)

    def record_tracked_event(self, admission: TrackedEventAdmission) -> None:
        if not self._is_collecting():
            return
        for warning in self._tracked_events.add(admission):
            self._logger.warning(
                "%s Further tracked events like it are not logged until the next telemetry batch is sent.",
                TRACKED_EVENT_WARNING_MESSAGES[warning],
            )

    # Reports everything collected so far without waiting for the next interval, blocking until
    # the request completes. Nothing is sent when there is nothing to report.
    def flush(self) -> None:
        self._next_flush_after_flushing()

    def _next_flush_after_flushing(self) -> _NextFlush:
        with self._flush_lock:
            return self._next_flush_after(self._outcome_of_reporting_held_telemetry())

    def _outcome_of_reporting_held_telemetry(self) -> TelemetryReportOutcome:
        snapshot = self._events.take_snapshot()
        contexts, dropped_contexts = self._contexts.take_snapshot()
        report = EventReport(
            evaluations=aggregate(
                [event.compacted() for event in snapshot.events],
                snapshot.start_time,
                snapshot.end_time,
            ),
            dropped_evaluations=snapshot.dropped_count,
            contexts=contexts,
            dropped_contexts=dropped_contexts,
            invalid_contexts=self._invalid_contexts.take_snapshot(),
            tracked_events=self._tracked_events.take_batch(),
        )
        if report.is_empty:
            return NothingToReport()

        try:
            return self._reporter.report(report)
        except Exception as error:  # a failed report must not take down the flush thread
            self._logger.warning("[TelemetryCollector] Error reporting telemetry data: %r", error)
            return ReportFailedAnotherWay()

    def _next_flush_after(self, outcome: TelemetryReportOutcome) -> _NextFlush:
        match outcome:
            case ReportAccepted():
                with self._lock:
                    self._rejected_reports_in_a_row = 0
                return _FlushAfter(self._flush_interval)
            case NothingToReport() | ReportFailedAnotherWay():
                return _FlushAfter(self._flush_interval)
            case ReportRejected(status=status):
                return self._next_flush_after_a_rejected_report(status)
            case TelemetryUrlUnusable():
                self._stop_collecting()
                return _NoMoreFlushes()

    def _next_flush_after_a_rejected_report(self, status: int) -> _NextFlush:
        match self._consequence_of_a_rejected_report():
            case _TelemetryPaused(pause_seconds=pause_seconds):
                self._discard_held_telemetry()
                self._logger.warning(
                    "[TelemetryCollector] A telemetry report was rejected with status %s. "
                    "Telemetry is paused for %s.",
                    status,
                    wait_in_words(pause_seconds),
                )
                return _CollectAgainAfter(pause_seconds)
            case _RejectedAfterClose():
                self._logger.warning(
                    "[TelemetryCollector] A telemetry report was rejected with status %s.", status
                )
                return _NoMoreFlushes()

    def _consequence_of_a_rejected_report(self) -> _ConsequenceOfARejectedReport:
        with self._lock:
            if self._state is _CollectionState.CLOSED:
                return _RejectedAfterClose()
            pause = telemetry_pause_after_a_rejected_report(
                RejectedTelemetryReport(
                    rejected_reports_in_a_row_before=self._rejected_reports_in_a_row,
                    random_fraction=self._random_fraction(),
                )
            )
            self._rejected_reports_in_a_row = pause.rejected_reports_in_a_row
            self._state = _CollectionState.PAUSED_AFTER_A_REJECTED_REPORT
            return _TelemetryPaused(pause_seconds=pause.pause_seconds)

    def _collect_again_after_the_pause(self) -> None:
        self._discard_held_telemetry()
        with self._lock:
            if self._state is not _CollectionState.PAUSED_AFTER_A_REJECTED_REPORT:
                return
            self._state = _CollectionState.COLLECTING
            self._invalid_contexts_while_not_collecting.clear()

    # Reports whatever is left and stops collecting. Safe to call more than once.
    def close(self) -> None:
        with self._lock:
            state_before_closing, self._state = self._state, _CollectionState.CLOSED
        if state_before_closing is _CollectionState.CLOSED:
            return

        self._stop.set()
        # Joining from the flush thread itself would deadlock.
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=_JOIN_TIMEOUT)

        if state_before_closing is _CollectionState.COLLECTING:
            self.flush()
        self._discard_held_telemetry()

    def restart_in_forked_process(self) -> None:
        reported_in_the_parent_process = self._state in (
            _CollectionState.COLLECTING,
            _CollectionState.PAUSED_AFTER_A_REJECTED_REPORT,
        )
        self._begin_with_nothing_collected()
        self._begin_with_unheld_locks()
        if reported_in_the_parent_process:
            self._state = _CollectionState.COLLECTING
            self._begin_reporting_on_the_interval()

    def _begin_with_nothing_collected(self) -> None:
        evaluation_limit = self._event_queue_limit * _EVALUATION_SHARE // 10
        self._events = EventQueue(evaluation_limit)
        self._contexts = ContextRegistry(self._event_queue_limit - evaluation_limit)
        self._invalid_contexts = InvalidContextSubmissions()
        self._invalid_contexts_while_not_collecting = InvalidContextSubmissions()
        self._tracked_events = TrackedEventQueue()

    def _begin_with_unheld_locks(self) -> None:
        self._lock = threading.Lock()
        # Held for the whole of a flush, so that a report triggered by close() cannot overtake
        # one the interval already started.
        self._flush_lock = threading.Lock()

    def _begin_reporting_on_the_interval(self) -> None:
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="configdirector-telemetry", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        next_flush: _NextFlush = _FlushAfter(self._initial_flush_delay)
        while True:
            match next_flush:
                case _FlushAfter(seconds=seconds):
                    if self._clock.stopped_within(self._stop, seconds):
                        return
                    next_flush = self._next_flush_after_flushing()
                case _CollectAgainAfter(seconds=seconds):
                    if self._clock.stopped_within(self._stop, seconds):
                        return
                    self._collect_again_after_the_pause()
                    next_flush = _FlushAfter(self._flush_interval)
                case _NoMoreFlushes():
                    return

    def _is_collecting(self) -> bool:
        with self._lock:
            return self._state is _CollectionState.COLLECTING

    def _stop_collecting(self) -> None:
        with self._lock:
            if self._state is not _CollectionState.COLLECTING:
                return
            self._state = _CollectionState.ENDED_BY_AN_UNUSABLE_URL

        self._stop.set()
        self._discard_held_telemetry()
        self._logger.warning(
            "[TelemetryCollector] Received a fatal error while reporting telemetry. No longer "
            "collecting events."
        )

    def _discard_held_telemetry(self) -> None:
        self._events.clear()
        self._contexts.clear()
        self._invalid_contexts.clear()
        self._tracked_events.clear()
