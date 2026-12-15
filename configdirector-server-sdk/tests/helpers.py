from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, cast

from configdirector import _http
from configdirector._bundle import BundleKind, ConfigBundle
from configdirector._evaluation import (
    AttributeCondition,
    ConditionalRule,
    Config,
    Percentage,
    PercentageRule,
    Rule,
    Segments,
    TargetingRules,
)
from configdirector._telemetry import (
    InvalidContextRecording,
    TelemetryCollector,
    TelemetryCollectorOptions,
)
from configdirector._telemetry.tracked_events import TrackedEventAdmission
from configdirector._transport import TransportOptions
from configdirector.client import _ConfigDirectorClient
from configdirector.types import (
    ConfigDirectorLogger,
    ConfigType,
    ConfigValue,
    Context,
    EvaluationReason,
)

WAIT_TIMEOUT = 5.0
NEVER = 3_600.0


def wait_for(predicate: Callable[[], bool], *, timeout: float = WAIT_TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.002)
    return predicate()


class ControlledClock:
    def __init__(self) -> None:
        self._time_passed = threading.Condition()
        self._now_milliseconds = 0
        self.requested_waits: list[float] = []

    def stopped_within(self, stop: threading.Event, seconds: float) -> bool:
        with self._time_passed:
            deadline_milliseconds = self._now_milliseconds + round(seconds * 1_000)
            self.requested_waits.append(seconds)
            while self._now_milliseconds < deadline_milliseconds and not stop.is_set():
                self._time_passed.wait(0.002)
            return stop.is_set()

    def advance(self, seconds: float) -> None:
        with self._time_passed:
            self._now_milliseconds += round(seconds * 1_000)
            self._time_passed.notify_all()

    def wait_until_asked_to_wait(self, times: int) -> None:
        wait_for(lambda: len(self.requested_waits) == times)


def random_fraction_of_the_shortest_wait() -> float:
    return 0.0


def random_fraction_of_the_longest_wait() -> float:
    return 1 - sys.float_info.epsilon


class ThreadWatch:
    def __init__(self) -> None:
        self._before = set(threading.enumerate())

    def new_sdk_threads(self) -> set[str]:
        return {
            thread.name
            for thread in threading.enumerate()
            if thread not in self._before and thread.name.startswith("configdirector-")
        }


class StubbedLogger:
    def debug(self, message: str, /, *args: Any) -> None: ...

    def info(self, message: str, /, *args: Any) -> None: ...

    def warning(self, message: str, /, *args: Any) -> None: ...

    def error(self, message: str, /, *args: Any) -> None: ...


def create_stubbed_logger() -> ConfigDirectorLogger:
    return StubbedLogger()


class RecordingLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def debug(self, message: str, /, *args: Any) -> None:
        self._record("debug", message, args)

    def info(self, message: str, /, *args: Any) -> None:
        self._record("info", message, args)

    def warning(self, message: str, /, *args: Any) -> None:
        self._record("warning", message, args)

    def error(self, message: str, /, *args: Any) -> None:
        self._record("error", message, args)

    def _record(self, level: str, message: str, args: tuple[Any, ...]) -> None:
        self.records.append((level, message % args if args else message))

    def messages(self, level: str) -> list[str]:
        return [message for recorded, message in self.records if recorded == level]


@dataclass
class Call:
    url: str
    body: bytes
    headers: Mapping[str, str]
    timeout: float

    @property
    def payload(self) -> Any:
        return json.loads(self.body)


class StubHttp:
    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.status = 204
        self.error: BaseException | None = None

    def post(self, url: str, body: bytes, headers: Mapping[str, str], timeout: float) -> _http.HttpResponse:
        self.calls.append(Call(url=url, body=body, headers=headers, timeout=timeout))
        if self.error is not None:
            raise self.error
        return _http.HttpResponse(status=self.status, body="")

    @property
    def payload(self) -> Any:
        return self.calls[-1].payload


class FakeTransport:
    """Stands in for a real transport, delivering bundles on demand instead of over a socket."""

    def __init__(self, options: TransportOptions, recorder: TransportRecorder) -> None:
        self.options = options
        self.connect_timeouts: list[float] = []
        self.closed = False
        self.restarts_in_forked_processes = 0
        self._recorder = recorder

    def connect(self, timeout: float) -> None:
        self.connect_timeouts.append(timeout)
        # Read at connect time, not construction time, so a test can set up the response after
        # the client that will receive it has already been built.
        if self._recorder.connect_error is not None:
            raise self._recorder.connect_error
        if self._recorder.initial_bundle is not None:
            self.deliver(self._recorder.initial_bundle)

    def deliver(self, sent: ConfigBundle) -> None:
        self.options.on_bundle(sent)

    @property
    def is_connected(self) -> bool:
        return bool(self.connect_timeouts) and not self.closed

    def close(self) -> None:
        self.closed = True

    def restart_in_forked_process(self) -> None:
        self.restarts_in_forked_processes += 1


class TransportRecorder:
    def __init__(self) -> None:
        self.created: list[FakeTransport] = []
        self.initial_bundle: ConfigBundle | None = bundle()
        self.connect_error: BaseException | None = None

    def __call__(self, options: TransportOptions) -> FakeTransport:
        transport = FakeTransport(options, self)
        self.created.append(transport)
        return transport

    @property
    def last(self) -> FakeTransport:
        return self.created[-1]


@dataclass(frozen=True)
class RecordedEvaluation:
    key: str
    default: ConfigValue
    value: ConfigValue
    used_default: bool
    reason: EvaluationReason
    context: Context | None
    config_type: ConfigType | None
    value_id: str | None
    variation_id: str | None = None
    rule_id: str | None = None
    share_id: str | None = None


class FakeTelemetryCollector:
    """Stands in for the real collector, recording evaluations instead of reporting them."""

    def __init__(self, options: TelemetryCollectorOptions) -> None:
        self.options = options
        self.evaluations: list[RecordedEvaluation] = []
        self.invalid_kind_samples: list[str] = []
        self.tracked_event_admissions: list[TrackedEventAdmission] = []
        self.closed = False
        self.restarts_in_forked_processes = 0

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
        self.evaluations.append(
            RecordedEvaluation(
                key=key,
                default=default,
                value=value,
                used_default=used_default,
                reason=reason,
                context=context,
                config_type=config_type,
                value_id=value_id,
                variation_id=variation_id,
                rule_id=rule_id,
                share_id=share_id,
            )
        )

    def record_invalid_context(self, kind_sample: str) -> InvalidContextRecording:
        self.invalid_kind_samples.append(kind_sample)
        return "new-kind-sample"

    def record_tracked_event(self, admission: TrackedEventAdmission) -> None:
        self.tracked_event_admissions.append(admission)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def restart_in_forked_process(self) -> None:
        self.restarts_in_forked_processes += 1


class TelemetryRecorder:
    def __init__(self) -> None:
        self.created: list[FakeTelemetryCollector] = []

    def __call__(self, options: TelemetryCollectorOptions) -> FakeTelemetryCollector:
        collector = FakeTelemetryCollector(options)
        self.created.append(collector)
        return collector

    @property
    def last(self) -> FakeTelemetryCollector:
        return self.created[-1]

    @property
    def evaluations(self) -> list[RecordedEvaluation]:
        return self.last.evaluations


class ReportingTelemetry:
    def __init__(self, http: StubHttp) -> None:
        self._http = http
        self.collectors: list[TelemetryCollector] = []

    def __call__(self, options: TelemetryCollectorOptions) -> TelemetryCollector:
        collector = TelemetryCollector(
            replace(
                options,
                http=cast(_http.HttpClient, self._http),
                flush_interval=NEVER,
                initial_flush_delay=NEVER,
            )
        )
        self.collectors.append(collector)
        return collector

    @property
    def last(self) -> TelemetryCollector:
        return self.collectors[-1]


ClientBuilder = Callable[..., _ConfigDirectorClient]


def client_builder(transports: TransportRecorder, telemetry: TelemetryRecorder) -> ClientBuilder:
    def build(server_sdk_key: str | None, **options: Any) -> _ConfigDirectorClient:
        return _ConfigDirectorClient(
            server_sdk_key, transport_factory=transports, telemetry_factory=telemetry, **options
        )

    return build


def bundle(
    *configs: Config,
    kind: BundleKind = "full",
    timestamp: str | None = None,
    unreadable_keys: Sequence[str] = (),
    segments: Segments | None = None,
) -> ConfigBundle:
    return ConfigBundle(
        configs={config.key: config for config in configs},
        segments={} if segments is None else dict(segments),
        kind=kind,
        unreadable_keys=list(unreadable_keys),
        environment_id="10000000-0000-0000-0000-000000000000",
        project_id="20000000-0000-0000-0000-000000000000",
        timestamp=timestamp,
    )


def config(
    key: str,
    default_value: str,
    *,
    type: ConfigType = "string",
    rules: Sequence[Rule] = (),
    id: str | None = None,
    default_value_id: str | None = None,
) -> Config:
    return Config(
        id=id or f"cfg_{key}",
        key=key,
        type=type,
        target=TargetingRules(
            default_value=default_value, rules=list(rules), default_value_id=default_value_id
        ),
    )


def conditional_rule(
    value: str | int | float | bool,
    *conditions: AttributeCondition,
    order: int = 0,
    id: str = "rule-1",
    value_id: str | None = None,
) -> ConditionalRule:
    return ConditionalRule(id=id, order=order, value=value, conditions=list(conditions), value_id=value_id)


def percentage_rule(*percentages: Percentage, order: int = 0, id: str = "rule-1") -> PercentageRule:
    return PercentageRule(id=id, order=order, percentages=list(percentages))


def condition(
    attribute: str,
    operator: str,
    *target_values: str,
    target_type: str = "text",
    trait: str | None = None,
    id: str = "condition-1",
) -> AttributeCondition:
    return AttributeCondition(
        id=id,
        attribute=attribute,
        operator=operator,
        target_type=target_type,
        target_values=list(target_values),
        trait=trait,
    )
