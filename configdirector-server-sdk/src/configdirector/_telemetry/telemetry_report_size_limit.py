from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, TypeVar

from ..types import Context
from .queue import AggregatedEvent

__all__ = [
    "TELEMETRY_REPORT_SIZE_LIMIT_BYTES",
    "DroppedCounts",
    "TelemetryReportWithEntriesLeftOut",
    "WholeTelemetryReport",
    "bound_telemetry_report",
]

TELEMETRY_REPORT_SIZE_LIMIT_BYTES = 10_485_760

_ENTRY_SEPARATOR_BYTE_COUNT = len(",")

_Entry = TypeVar("_Entry")


@dataclass(frozen=True, slots=True)
class DroppedCounts:
    evaluations: int
    captured_contexts: int


class _TelemetryReportWriter(Protocol):
    def evaluation_json_of(self, evaluation: AggregatedEvent) -> str: ...

    def captured_context_json_of(self, context: Context) -> str: ...

    def body_holding(
        self,
        evaluations_json: Sequence[str],
        captured_contexts_json: Sequence[str],
        dropped: DroppedCounts,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class WholeTelemetryReport:
    body: bytes


@dataclass(frozen=True, slots=True)
class TelemetryReportWithEntriesLeftOut:
    body: bytes
    evaluations_left_out: int
    captured_contexts_left_out: int


_BoundedTelemetryReport = WholeTelemetryReport | TelemetryReportWithEntriesLeftOut


@dataclass(frozen=True, slots=True)
class _FittingPrefix:
    entries_json: Sequence[str]
    byte_count: int


_NO_ENTRIES = _FittingPrefix(entries_json=(), byte_count=0)


def bound_telemetry_report(
    evaluations: Sequence[AggregatedEvent],
    captured_contexts: Sequence[Context],
    dropped_by_the_queues: DroppedCounts,
    writer: _TelemetryReportWriter,
) -> _BoundedTelemetryReport:
    byte_count_around_the_counts = (
        _utf8_byte_count_of(writer.body_holding([], [], dropped_by_the_queues))
        - _digits_of(dropped_by_the_queues.evaluations)
        - _digits_of(dropped_by_the_queues.captured_contexts)
    )

    evaluations_fitting = _longest_prefix_fitting(
        evaluations,
        writer.evaluation_json_of,
        lambda evaluation: evaluation.count,
        lambda evaluations_left_out: (
            byte_count_around_the_counts
            + _digits_of(dropped_by_the_queues.evaluations + evaluations_left_out)
            + _digits_of(dropped_by_the_queues.captured_contexts + len(captured_contexts))
        ),
    )
    evaluations_left_out = sum(
        evaluation.count for evaluation in evaluations[len(evaluations_fitting.entries_json) :]
    )
    every_evaluation_fits = evaluations_left_out == 0
    captured_contexts_fitting = (
        _longest_prefix_fitting(
            captured_contexts,
            writer.captured_context_json_of,
            lambda _context: 1,
            lambda captured_contexts_left_out: (
                byte_count_around_the_counts
                + _digits_of(dropped_by_the_queues.evaluations)
                + _digits_of(dropped_by_the_queues.captured_contexts + captured_contexts_left_out)
                + evaluations_fitting.byte_count
            ),
        )
        if every_evaluation_fits
        else _NO_ENTRIES
    )
    captured_contexts_left_out = len(captured_contexts) - len(captured_contexts_fitting.entries_json)

    body = _utf8_of(
        writer.body_holding(
            evaluations_fitting.entries_json,
            captured_contexts_fitting.entries_json,
            DroppedCounts(
                evaluations=dropped_by_the_queues.evaluations + evaluations_left_out,
                captured_contexts=dropped_by_the_queues.captured_contexts + captured_contexts_left_out,
            ),
        )
    )
    if every_evaluation_fits and captured_contexts_left_out == 0:
        return WholeTelemetryReport(body=body)
    return TelemetryReportWithEntriesLeftOut(
        body=body,
        evaluations_left_out=evaluations_left_out,
        captured_contexts_left_out=captured_contexts_left_out,
    )


def _longest_prefix_fitting(
    entries: Sequence[_Entry],
    json_of: Callable[[_Entry], str],
    events_stood_for_by: Callable[[_Entry], int],
    byte_count_around_the_prefix: Callable[[int], int],
) -> _FittingPrefix:
    entries_json: list[str] = []
    prefix_byte_count = 0
    stood_for_by_the_rest = sum(events_stood_for_by(entry) for entry in entries)
    for entry in entries:
        entry_json = json_of(entry)
        separator_byte_count = _ENTRY_SEPARATOR_BYTE_COUNT if entries_json else 0
        entry_byte_count = separator_byte_count + _utf8_byte_count_of(entry_json)
        stood_for_by_the_rest_if_kept = stood_for_by_the_rest - events_stood_for_by(entry)
        report_byte_count_if_kept = (
            byte_count_around_the_prefix(stood_for_by_the_rest_if_kept) + prefix_byte_count + entry_byte_count
        )
        if report_byte_count_if_kept > TELEMETRY_REPORT_SIZE_LIMIT_BYTES:
            break
        entries_json.append(entry_json)
        prefix_byte_count += entry_byte_count
        stood_for_by_the_rest = stood_for_by_the_rest_if_kept
    return _FittingPrefix(entries_json=entries_json, byte_count=prefix_byte_count)


def _digits_of(count: int) -> int:
    return len(str(count))


def _utf8_of(text: str) -> bytes:
    return text.encode("utf-8", "replace")


def _utf8_byte_count_of(text: str) -> int:
    return len(_utf8_of(text))
