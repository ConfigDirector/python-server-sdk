from __future__ import annotations

import math
from dataclasses import dataclass, replace

__all__ = [
    "AnotherFailedPoll",
    "AnotherFailure",
    "FailedPoll",
    "FailedRequest",
    "RejectedTelemetryReport",
    "RejectionLoggedAsAWarning",
    "RejectionReportedInFull",
    "is_rejection_status",
    "retry_of_a_failed_poll",
    "retry_of_a_failed_request",
    "telemetry_pause_after_a_rejected_report",
    "wait_in_words",
]

_MILLISECONDS_PER_SECOND = 1_000
_MILLISECONDS_PER_MINUTE = 60_000
_SECONDS_PER_MINUTE = 60
_DOUBLING_REJECTION_STEPS_MINUTES = (1, 2, 4, 8, 16, 32)
_LONGEST_REJECTION_STEP_MINUTES = 60
_LARGEST_RECONNECT_STEP_EXPONENT = 9


@dataclass(frozen=True, slots=True)
class FailedRequest:
    request_rejected: bool
    rejections_in_a_row_before: int
    failed_attempts_in_a_row: int
    application_asked_for_the_request: bool
    random_fraction: float


@dataclass(frozen=True, slots=True)
class FailedPoll:
    poll_rejected: bool
    rejections_in_a_row_before: int
    application_asked_for_the_poll: bool
    random_fraction: float
    polling_interval_seconds: float


@dataclass(frozen=True, slots=True)
class RejectedTelemetryReport:
    rejected_reports_in_a_row_before: int
    random_fraction: float


@dataclass(frozen=True, slots=True)
class RejectionReportedInFull:
    rejections_in_a_row: int
    wait_seconds: float


@dataclass(frozen=True, slots=True)
class RejectionLoggedAsAWarning:
    rejections_in_a_row: int
    wait_seconds: float


@dataclass(frozen=True, slots=True)
class AnotherFailure:
    rejections_in_a_row: int
    wait_seconds: float


@dataclass(frozen=True, slots=True)
class AnotherFailedPoll:
    rejections_in_a_row: int


@dataclass(frozen=True, slots=True)
class TelemetryPause:
    rejected_reports_in_a_row: int
    pause_seconds: float


_RetryOfARejectedRequest = RejectionReportedInFull | RejectionLoggedAsAWarning
RetryOfAFailedRequest = RejectionReportedInFull | RejectionLoggedAsAWarning | AnotherFailure
RetryOfAFailedPoll = RejectionReportedInFull | RejectionLoggedAsAWarning | AnotherFailedPoll


def is_rejection_status(status: int | None) -> bool:
    return status is not None and 400 <= status < 500 and status != 429


def retry_of_a_failed_request(failed_request: FailedRequest) -> RetryOfAFailedRequest:
    if not failed_request.request_rejected:
        return AnotherFailure(
            rejections_in_a_row=failed_request.rejections_in_a_row_before,
            wait_seconds=_wait_seconds_spread_over_step(
                _reconnect_step_milliseconds(failed_request.failed_attempts_in_a_row),
                failed_request.random_fraction,
            ),
        )

    return _retry_of_a_rejected_request(
        failed_request.rejections_in_a_row_before,
        failed_request.application_asked_for_the_request,
        failed_request.random_fraction,
    )


def retry_of_a_failed_poll(failed_poll: FailedPoll) -> RetryOfAFailedPoll:
    if not failed_poll.poll_rejected:
        return AnotherFailedPoll(rejections_in_a_row=failed_poll.rejections_in_a_row_before)

    retry = _retry_of_a_rejected_request(
        failed_poll.rejections_in_a_row_before,
        failed_poll.application_asked_for_the_poll,
        failed_poll.random_fraction,
    )
    return replace(retry, wait_seconds=max(failed_poll.polling_interval_seconds, retry.wait_seconds))


def telemetry_pause_after_a_rejected_report(rejected_report: RejectedTelemetryReport) -> TelemetryPause:
    rejected_reports_in_a_row = rejected_report.rejected_reports_in_a_row_before + 1
    return TelemetryPause(
        rejected_reports_in_a_row=rejected_reports_in_a_row,
        pause_seconds=_wait_seconds_spread_over_step(
            _rejection_step_milliseconds(rejected_reports_in_a_row), rejected_report.random_fraction
        ),
    )


def wait_in_words(wait_seconds: float) -> str:
    whole_seconds = _rounded_half_up(wait_seconds)
    if whole_seconds < _SECONDS_PER_MINUTE:
        return _count_in_words(whole_seconds, "second")
    return _count_in_words(_rounded_half_up(wait_seconds / _SECONDS_PER_MINUTE), "minute")


def _retry_of_a_rejected_request(
    rejections_in_a_row_before: int, application_asked_for_the_request: bool, random_fraction: float
) -> _RetryOfARejectedRequest:
    rejections_in_a_row = rejections_in_a_row_before + 1
    wait_seconds = _wait_seconds_spread_over_step(
        _rejection_step_milliseconds(rejections_in_a_row), random_fraction
    )
    first_rejection_of_the_run = rejections_in_a_row_before == 0
    if first_rejection_of_the_run or application_asked_for_the_request:
        return RejectionReportedInFull(rejections_in_a_row=rejections_in_a_row, wait_seconds=wait_seconds)
    return RejectionLoggedAsAWarning(rejections_in_a_row=rejections_in_a_row, wait_seconds=wait_seconds)


def _rejection_step_milliseconds(rejections_in_a_row: int) -> int:
    doubling_steps = len(_DOUBLING_REJECTION_STEPS_MINUTES)
    step_minutes = (
        _DOUBLING_REJECTION_STEPS_MINUTES[rejections_in_a_row - 1]
        if rejections_in_a_row <= doubling_steps
        else _LONGEST_REJECTION_STEP_MINUTES
    )
    return step_minutes * _MILLISECONDS_PER_MINUTE


def _reconnect_step_milliseconds(failed_attempts_in_a_row: int) -> int:
    step_seconds: int = 2 ** min(failed_attempts_in_a_row, _LARGEST_RECONNECT_STEP_EXPONENT)
    return step_seconds * _MILLISECONDS_PER_SECOND


def _wait_seconds_spread_over_step(step_milliseconds: int, random_fraction: float) -> float:
    fixed_half = step_milliseconds / 2
    return math.floor(fixed_half + random_fraction * fixed_half) / _MILLISECONDS_PER_SECOND


def _rounded_half_up(value: float) -> int:
    return math.floor(value + 0.5)


def _count_in_words(count: int, unit: str) -> str:
    return f"{count} {unit}" if count == 1 else f"{count} {unit}s"
