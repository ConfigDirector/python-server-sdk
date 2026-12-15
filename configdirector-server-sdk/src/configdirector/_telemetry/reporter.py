from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from .._context_kind import effective_kind
from .._http import HttpClient
from .._transport.base import request_headers, resolve
from .._transport.retry_of_a_failed_request import is_rejection_status
from .._version import SdkIdentity
from ..errors import ConfigDirectorConnectionError, ConfigDirectorValidationError
from ..types import ConfigDirectorLogger, Context
from .queue import AggregatedEvent, InvalidContextEntry
from .report_json import to_report_json
from .telemetry_report_size_limit import (
    TELEMETRY_REPORT_SIZE_LIMIT_BYTES,
    DroppedCounts,
    TelemetryReportWithEntriesLeftOut,
    WholeTelemetryReport,
    bound_telemetry_report,
)
from .tracked_events import TrackedEventEntry, number_as_json

__all__ = [
    "REQUEST_TIMEOUT",
    "EventReport",
    "EventReporter",
    "HttpEventReporter",
    "NothingToReport",
    "ReportAccepted",
    "ReportFailedAnotherWay",
    "ReportRejected",
    "TelemetryReportOutcome",
    "TelemetryUrlUnusable",
]

_PATH = "server/telemetry/v1"
_REPORT_TOO_LARGE_STATUS = 413

# Telemetry is best-effort background work, so it waits a good deal less than the transport does
# before giving up on a request and letting the next flush carry the events instead.
REQUEST_TIMEOUT = 5.0


@dataclass(frozen=True, slots=True)
class EventReport:
    evaluations: list[AggregatedEvent]
    dropped_evaluations: int
    contexts: list[Context]
    dropped_contexts: int
    invalid_contexts: list[InvalidContextEntry] = field(default_factory=list)
    tracked_events: list[TrackedEventEntry] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return (
            not self.evaluations
            and not self.contexts
            and not self.invalid_contexts
            and not self.tracked_events
            and self.dropped_evaluations == 0
            and self.dropped_contexts == 0
        )


@dataclass(frozen=True, slots=True)
class ReportAccepted:
    pass


@dataclass(frozen=True, slots=True)
class NothingToReport:
    pass


@dataclass(frozen=True, slots=True)
class ReportRejected:
    status: int


@dataclass(frozen=True, slots=True)
class ReportFailedAnotherWay:
    pass


@dataclass(frozen=True, slots=True)
class TelemetryUrlUnusable:
    pass


TelemetryReportOutcome = (
    ReportAccepted | NothingToReport | ReportRejected | ReportFailedAnotherWay | TelemetryUrlUnusable
)


class EventReporter(Protocol):
    def report(self, report: EventReport) -> TelemetryReportOutcome: ...


class HttpEventReporter:
    def __init__(
        self,
        *,
        server_sdk_key: str,
        base_url: str,
        meta_context: Mapping[str, str],
        sdk_identity: SdkIdentity,
        logger: ConfigDirectorLogger,
        http: HttpClient,
        timeout: float = REQUEST_TIMEOUT,
    ) -> None:
        self._server_sdk_key = server_sdk_key
        self._meta_context = meta_context
        self._headers = request_headers(sdk_identity)
        self._http = http
        self._url = resolve(base_url, _PATH)
        self._logger = logger
        self._timeout = timeout

    def report(self, report: EventReport) -> TelemetryReportOutcome:
        if report.is_empty:
            return NothingToReport()

        return self._send(self._bounded_body_of(report))

    def _bounded_body_of(self, report: EventReport) -> bytes:
        bounded = bound_telemetry_report(
            report.evaluations,
            report.contexts,
            DroppedCounts(evaluations=report.dropped_evaluations, captured_contexts=report.dropped_contexts),
            _EventReportWriter(report, server_sdk_key=self._server_sdk_key, meta_context=self._meta_context),
        )
        match bounded:
            case WholeTelemetryReport(body=body):
                return body
            case TelemetryReportWithEntriesLeftOut(
                body=body,
                evaluations_left_out=evaluations_left_out,
                captured_contexts_left_out=captured_contexts_left_out,
            ):
                self._logger.warning(
                    "[EventReporter] The telemetry report reached the telemetry report size limit of %s "
                    "bytes. %s evaluations and %s captured contexts were not reported.",
                    TELEMETRY_REPORT_SIZE_LIMIT_BYTES,
                    evaluations_left_out,
                    captured_contexts_left_out,
                )
                return body

    def _send(self, body: bytes) -> TelemetryReportOutcome:
        try:
            response = self._http.post(self._url, body, self._headers, self._timeout)
        except ConfigDirectorValidationError as error:
            # The URL itself is unusable, so every retry would fail identically.
            self._logger.warning(
                "[EventReporter] The telemetry URL %r is unusable: %r. No more telemetry data will be sent.",
                self._url,
                error,
            )
            return TelemetryUrlUnusable()
        except ConfigDirectorConnectionError as error:
            self._logger.warning("[EventReporter] Error attempting to send telemetry data: %r", error)
            return ReportFailedAnotherWay()

        if _status_rejects_the_report(response.status):
            return ReportRejected(status=response.status)

        if response.ok:
            self._logger.debug("[EventReporter] Telemetry report successfully sent.")
            return ReportAccepted()

        self._logger.warning(
            "[EventReporter] The telemetry endpoint responded with status %s. The events in "
            "this report were discarded.",
            response.status,
        )
        return ReportFailedAnotherWay()


class _EventReportWriter:
    def __init__(self, report: EventReport, *, server_sdk_key: str, meta_context: Mapping[str, str]) -> None:
        self._tracked_events_json = _json_array_of(
            _tracked_event_to_json(entry) for entry in report.tracked_events
        )
        self._server_sdk_key_json = to_report_json(server_sdk_key)
        self._meta_context_json = to_report_json(dict(meta_context))
        self._invalid_contexts_json = to_report_json(
            [_invalid_context_to_wire(entry) for entry in report.invalid_contexts]
        )

    def evaluation_json_of(self, evaluation: AggregatedEvent) -> str:
        return to_report_json(_aggregated_to_wire(evaluation))

    def captured_context_json_of(self, context: Context) -> str:
        return to_report_json(_context_to_wire(context))

    def body_holding(
        self,
        evaluations_json: Sequence[str],
        captured_contexts_json: Sequence[str],
        dropped: DroppedCounts,
    ) -> str:
        discrete_events_json = _json_object_of(
            ("trackedEvents", self._tracked_events_json),
            ("capturedContexts", _json_array_of(captured_contexts_json)),
        )
        aggregated_events_json = _json_object_of(
            ("evaluatedConfig", _json_array_of(evaluations_json)),
            ("invalidContext", self._invalid_contexts_json),
        )
        dropped_events_json = _json_object_of(
            ("evaluatedConfig", to_report_json(dropped.evaluations)),
            ("capturedContexts", to_report_json(dropped.captured_contexts)),
        )
        return _json_object_of(
            ("discreteEvents", discrete_events_json),
            ("serverSdkKey", self._server_sdk_key_json),
            ("metaContext", self._meta_context_json),
            ("aggregatedEvents", aggregated_events_json),
            ("droppedEvents", dropped_events_json),
        )


def _status_rejects_the_report(status: int) -> bool:
    return is_rejection_status(status) and status != _REPORT_TOO_LARGE_STATUS


def _aggregated_to_wire(aggregated: AggregatedEvent) -> dict[str, Any]:
    return {
        "startTime": _timestamp(aggregated.start_time),
        "endTime": _timestamp(aggregated.end_time),
        "count": aggregated.count,
        "event": aggregated.event.to_wire(),
    }


def _invalid_context_to_wire(entry: InvalidContextEntry) -> dict[str, Any]:
    event: dict[str, Any] = {"reason": entry.reason}
    if entry.kind_sample is not None:
        event["kindSample"] = entry.kind_sample
    return {
        "startTime": _timestamp(entry.start_time),
        "endTime": _timestamp(entry.end_time),
        "count": entry.count,
        "event": event,
    }


def _context_to_wire(context: Context) -> dict[str, Any]:
    # Only identified, non-anonymous contexts are ever captured, so `anonymous` is left out
    # rather than sent as a constant false.
    wire: dict[str, Any] = {"id": context.id, "kind": effective_kind(context)}
    if context.name is not None:
        wire["name"] = context.name
    if context.traits is not None:
        wire["traits"] = context.traits
    return wire


def _tracked_event_to_json(entry: TrackedEventEntry) -> str:
    wire: dict[str, Any] = {"name": entry.name, "happenedAt": _timestamp(entry.happened_at)}
    if entry.context_kind is not None:
        wire["contextKind"] = entry.context_kind
    if entry.context_identifier is not None:
        wire["contextIdentifier"] = entry.context_identifier
    if entry.details is not None:
        wire["details"] = entry.details
    value_as_json = number_as_json(entry.value)
    return (
        to_report_json(wire)
        if value_as_json is None
        else _with_leading_member("value", value_as_json, to_report_json(wire))
    )


def _json_object_of(*members_json: tuple[str, str]) -> str:
    members = ",".join(f"{to_report_json(name)}:{value_json}" for name, value_json in members_json)
    return f"{{{members}}}"


def _json_array_of(items_json: Iterable[str]) -> str:
    return f"[{','.join(items_json)}]"


def _with_leading_member(name: str, value_as_json: str, json_object: str) -> str:
    return f'{{"{name}":{value_as_json},{json_object[1:]}'


def _timestamp(moment: datetime) -> str:
    # RFC 3339 with a trailing Z, the spelling the other SDKs send and the server parses.
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")
