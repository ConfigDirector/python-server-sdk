from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from typing import cast

import pytest

from configdirector._http import HttpClient
from configdirector._telemetry.collector import TelemetryCollector, TelemetryCollectorOptions
from configdirector._telemetry.events import EvaluatedConfigEvent
from configdirector._telemetry.queue import AggregatedEvent, InvalidContextEntry
from configdirector._telemetry.reporter import EventReport, HttpEventReporter
from configdirector._telemetry.tracked_events import TrackedEventEntry, admit_tracked_event
from configdirector._version import SdkIdentity
from configdirector.types import Context
from tests.helpers import NEVER, RecordingLogger, StubHttp

START = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
END = datetime(2026, 12, 11, 10, 0, 30, tzinfo=timezone.utc)


@pytest.fixture
def http() -> StubHttp:
    return StubHttp()


@pytest.fixture
def logger() -> RecordingLogger:
    return RecordingLogger()


def reporter_with_app_name(app_name: str, http: StubHttp, logger: RecordingLogger) -> HttpEventReporter:
    return HttpEventReporter(
        server_sdk_key="sdk-key",
        base_url="https://server-sdk-api.configdirector.com",
        meta_context={"sdkName": "telemetry-tests", "sdkVersion": "1.2.3", "appName": app_name},
        sdk_identity=SdkIdentity(sdk_name="telemetry-tests", sdk_version="1.2.3"),
        logger=logger,
        http=cast(HttpClient, http),
    )


def evaluation_of(key: str, count: int = 1) -> AggregatedEvent:
    return AggregatedEvent(
        start_time=START,
        end_time=END,
        count=count,
        event=EvaluatedConfigEvent.of(
            key=key,
            default="あ" * 500,
            value="い" * 500,
            used_default=False,
            reason="found-match",
            config_type="string",
        ),
    )


def distinct_evaluations(count: int) -> list[AggregatedEvent]:
    return [evaluation_of(f"config-{index:04}") for index in range(count)]


def context_of(identifier: str) -> Context:
    return Context(id=identifier, traits={"plan": "pro"})


INVALID_CONTEXT_SUBMISSION = InvalidContextEntry(
    start_time=START, end_time=END, count=3, reason="invalid-context-kind", kind_sample="Tenant"
)
TRACKED_EVENT = TrackedEventEntry(name="checkout-completed", happened_at=START)


def report_of(
    evaluations: list[AggregatedEvent],
    contexts: list[Context],
    dropped_evaluations: int = 7,
    dropped_contexts: int = 2,
) -> EventReport:
    return EventReport(
        evaluations=evaluations,
        dropped_evaluations=dropped_evaluations,
        contexts=contexts,
        dropped_contexts=dropped_contexts,
        invalid_contexts=[INVALID_CONTEXT_SUBMISSION],
        tracked_events=[TRACKED_EVENT],
    )


def body_byte_count_without_an_app_name(report: EventReport) -> int:
    measuring_http = StubHttp()
    reporter_with_app_name("", measuring_http, RecordingLogger()).report(report)
    return len(measuring_http.calls[0].body)


def reporter_padding_to(
    body_byte_count: int, report: EventReport, http: StubHttp, logger: RecordingLogger
) -> HttpEventReporter:
    padding = body_byte_count - body_byte_count_without_an_app_name(report)
    return reporter_with_app_name("a" * padding, http, logger)


def warning_of(evaluations_left_out: int, captured_contexts_left_out: int) -> str:
    return (
        "[EventReporter] The telemetry report reached the telemetry report size limit of 10485760 bytes. "
        f"{evaluations_left_out} evaluations and {captured_contexts_left_out} captured contexts were not "
        "reported."
    )


def captured_context_identifiers_sent(http: StubHttp) -> list[str]:
    return [context["id"] for context in http.payload["discreteEvents"]["capturedContexts"]]


class TestReportsUnderTheLimit:
    def test_sends_a_report_under_the_limit_byte_for_byte_as_before(
        self, http: StubHttp, logger: RecordingLogger
    ) -> None:
        reporter = reporter_with_app_name("Zoë's shop", http, logger)
        evaluated = EvaluatedConfigEvent.of(
            key="my-config",
            default="default",
            value="hello",
            used_default=False,
            reason="found-match",
            context_id="user-a",
            context_kind="user",
            config_type="string",
        )
        report = EventReport(
            evaluations=[
                AggregatedEvent(start_time=START, end_time=END, count=2, event=evaluated),
                AggregatedEvent(start_time=START, end_time=END, count=1, event=evaluated),
            ],
            dropped_evaluations=7,
            contexts=[Context(id="user-a", name="Zoë", traits={"plan": "pro"}), Context(id="user-b")],
            dropped_contexts=2,
            invalid_contexts=[
                InvalidContextEntry(
                    start_time=START,
                    end_time=END,
                    count=3,
                    reason="invalid-context-kind",
                    kind_sample="Tenant",
                )
            ],
            tracked_events=[
                TrackedEventEntry(
                    name="checkout-completed",
                    happened_at=START,
                    context_kind="user",
                    context_identifier="user-a",
                    value=49.9,
                    details={"plan": "pro"},
                ),
                TrackedEventEntry(name="checkout-started", happened_at=END),
            ],
        )

        reporter.report(report)

        assert (
            http.calls[0].body
            == (
                '{"discreteEvents":{"trackedEvents":['
                '{"value":49.9,"name":"checkout-completed","happenedAt":"2026-12-11T10:00:00.000Z",'
                '"contextKind":"user","contextIdentifier":"user-a","details":{"plan":"pro"}},'
                '{"name":"checkout-started","happenedAt":"2026-12-11T10:00:30.000Z"}],'
                '"capturedContexts":['
                '{"id":"user-a","kind":"user","name":"Zoë","traits":{"plan":"pro"}},'
                '{"id":"user-b","kind":"user"}]},'
                '"serverSdkKey":"sdk-key",'
                '"metaContext":{"sdkName":"telemetry-tests","sdkVersion":"1.2.3","appName":"Zoë\'s shop"},'
                '"aggregatedEvents":{"evaluatedConfig":['
                '{"startTime":"2026-12-11T10:00:00.000Z","endTime":"2026-12-11T10:00:30.000Z","count":2,'
                '"event":{"contextId":"user-a","contextKind":"user","key":"my-config","type":"string",'
                '"defaultValue":{"value":"default"},"requestedType":"str","evaluatedValue":{"value":"hello"},'
                '"usedDefault":false,"evaluationReason":"found-match"}},'
                '{"startTime":"2026-12-11T10:00:00.000Z","endTime":"2026-12-11T10:00:30.000Z","count":1,'
                '"event":{"contextId":"user-a","contextKind":"user","key":"my-config","type":"string",'
                '"defaultValue":{"value":"default"},"requestedType":"str","evaluatedValue":{"value":"hello"},'
                '"usedDefault":false,"evaluationReason":"found-match"}}],'
                '"invalidContext":['
                '{"startTime":"2026-12-11T10:00:00.000Z","endTime":"2026-12-11T10:00:30.000Z","count":3,'
                '"event":{"reason":"invalid-context-kind","kindSample":"Tenant"}}]},'
                '"droppedEvents":{"evaluatedConfig":7,"capturedContexts":2}}'
            ).encode()
        )
        assert logger.records == [("debug", "[EventReporter] Telemetry report successfully sent.")]


class TestReportsAtTheLimit:
    def test_sends_a_report_of_exactly_10_485_760_bytes_whole_without_a_warning(
        self, http: StubHttp, logger: RecordingLogger
    ) -> None:
        report = report_of(distinct_evaluations(2_800), [context_of("user-a"), context_of("user-b")])
        reporter = reporter_padding_to(10_485_760, report, http, logger)

        reporter.report(report)

        assert len(http.calls[0].body) == 10_485_760
        assert len(http.payload["aggregatedEvents"]["evaluatedConfig"]) == 2_800
        assert captured_context_identifiers_sent(http) == ["user-a", "user-b"]
        assert http.payload["droppedEvents"] == {"evaluatedConfig": 7, "capturedContexts": 2}
        assert logger.messages("warning") == []

    def test_leaves_the_last_captured_context_out_of_a_report_one_byte_over_the_limit_and_counts_it(
        self, http: StubHttp, logger: RecordingLogger
    ) -> None:
        report = report_of(distinct_evaluations(2_800), [context_of("user-a"), context_of("user-b")])
        reporter = reporter_padding_to(10_485_761, report, http, logger)

        reporter.report(report)

        assert len(http.calls) == 1
        assert len(http.calls[0].body) <= 10_485_760
        assert len(http.payload["aggregatedEvents"]["evaluatedConfig"]) == 2_800
        assert captured_context_identifiers_sent(http) == ["user-a"]
        assert http.payload["droppedEvents"] == {"evaluatedConfig": 7, "capturedContexts": 3}
        assert logger.messages("warning") == [warning_of(0, 1)]

    def test_fits_one_more_evaluation_when_it_is_exactly_the_room_left_and_leaves_the_context_out(
        self, http: StubHttp, logger: RecordingLogger
    ) -> None:
        evaluations = [*distinct_evaluations(2_800), evaluation_of("config-last")]
        reporter = reporter_padding_to(10_485_760, report_of(evaluations, []), http, logger)

        reporter.report(report_of(evaluations, [context_of("user-a")]))

        assert len(http.calls[0].body) == 10_485_760
        sent = http.payload["aggregatedEvents"]["evaluatedConfig"]
        assert len(sent) == 2_801
        assert sent[-1]["event"]["key"] == "config-last"
        assert captured_context_identifiers_sent(http) == []
        assert http.payload["droppedEvents"] == {"evaluatedConfig": 7, "capturedContexts": 3}
        assert logger.messages("warning") == [warning_of(0, 1)]

    def test_leaves_the_last_evaluation_out_when_a_digit_more_in_the_dropped_contexts_count_passes_the_limit(
        self, http: StubHttp, logger: RecordingLogger
    ) -> None:
        evaluations = distinct_evaluations(2_800)
        reporter = reporter_padding_to(
            10_485_760, report_of(evaluations, [], dropped_contexts=9), http, logger
        )

        reporter.report(report_of(evaluations, [context_of("user-a")], dropped_contexts=9))

        assert len(http.calls[0].body) <= 10_485_760
        sent = http.payload["aggregatedEvents"]["evaluatedConfig"]
        assert len(sent) == 2_799
        assert sent[-1]["event"]["key"] == "config-2798"
        assert captured_context_identifiers_sent(http) == []
        assert http.payload["droppedEvents"] == {"evaluatedConfig": 8, "capturedContexts": 10}
        assert logger.messages("warning") == [warning_of(1, 1)]

    def test_leaves_a_second_evaluation_out_when_a_digit_more_in_the_dropped_evaluations_count_passes(
        self, http: StubHttp, logger: RecordingLogger
    ) -> None:
        evaluations = distinct_evaluations(2_800)
        reporter = reporter_padding_to(
            10_485_761, report_of(evaluations, [], dropped_evaluations=10), http, logger
        )

        reporter.report(
            report_of([*evaluations, evaluation_of("config-last", count=10)], [], dropped_evaluations=0)
        )

        assert len(http.calls[0].body) <= 10_485_760
        sent = http.payload["aggregatedEvents"]["evaluatedConfig"]
        assert len(sent) == 2_799
        assert sent[-1]["event"]["key"] == "config-2798"
        assert http.payload["droppedEvents"] == {"evaluatedConfig": 11, "capturedContexts": 2}
        assert logger.messages("warning") == [warning_of(11, 0)]

    def test_leaves_the_first_context_out_when_a_digit_more_in_the_dropped_contexts_count_passes_the_limit(
        self, http: StubHttp, logger: RecordingLogger
    ) -> None:
        evaluations = distinct_evaluations(2_800)
        reporter = reporter_padding_to(
            10_485_760, report_of(evaluations, [context_of("user-a")], dropped_contexts=9), http, logger
        )

        reporter.report(
            report_of(evaluations, [context_of("user-a"), context_of("user-b")], dropped_contexts=9)
        )

        assert len(http.calls[0].body) <= 10_485_760
        assert len(http.payload["aggregatedEvents"]["evaluatedConfig"]) == 2_800
        assert captured_context_identifiers_sent(http) == []
        assert http.payload["droppedEvents"] == {"evaluatedConfig": 7, "capturedContexts": 11}
        assert logger.messages("warning") == [warning_of(0, 2)]


class TestReportsOverTheLimit:
    def test_keeps_tracked_events_invalid_contexts_and_the_first_evaluations_and_drops_every_context(
        self, http: StubHttp, logger: RecordingLogger
    ) -> None:
        evaluations = [evaluation_of(f"config-{index:04}", count=1_000 + index) for index in range(3_800)]
        report_holding_the_first_2_800 = report_of(
            evaluations[:2_800], [], dropped_evaluations=4_299_507, dropped_contexts=4
        )
        reporter = reporter_padding_to(10_485_760, report_holding_the_first_2_800, http, logger)

        reporter.report(report_of(evaluations, [context_of("user-a"), context_of("user-b")]))

        assert len(http.calls) == 1
        assert len(http.calls[0].body) == 10_485_760
        sent = http.payload["aggregatedEvents"]["evaluatedConfig"]
        assert [entry["event"]["key"] for entry in sent] == [f"config-{index:04}" for index in range(2_800)]
        assert [entry["count"] for entry in sent] == [1_000 + index for index in range(2_800)]
        assert http.payload["discreteEvents"]["trackedEvents"] == [
            {"name": "checkout-completed", "happenedAt": "2026-12-11T10:00:00.000Z"}
        ]
        assert captured_context_identifiers_sent(http) == []
        assert http.payload["aggregatedEvents"]["invalidContext"] == [
            {
                "startTime": "2026-12-11T10:00:00.000Z",
                "endTime": "2026-12-11T10:00:30.000Z",
                "count": 3,
                "event": {"reason": "invalid-context-kind", "kindSample": "Tenant"},
            }
        ]
        assert http.payload["droppedEvents"] == {"evaluatedConfig": 4_299_507, "capturedContexts": 4}
        assert http.payload["serverSdkKey"] == "sdk-key"
        assert logger.messages("warning") == [warning_of(4_299_500, 2)]


LARGEST_VALUE = "あ" * 500
LARGEST_TRAITS = {"note": "t" * (65_536 - len('{"note":""}'))}
LARGEST_DETAILS = {"note": "d" * (1_024 - len('{"note":""}'))}


@pytest.fixture
def collector_at_the_largest_event_queue_limit(
    http: StubHttp, logger: RecordingLogger
) -> Iterator[TelemetryCollector]:
    collector = TelemetryCollector(
        TelemetryCollectorOptions(
            server_sdk_key="sdk-key",
            base_url="https://server-sdk-api.configdirector.com",
            meta_context={"sdkName": "telemetry-tests", "sdkVersion": "1.2.3"},
            sdk_identity=SdkIdentity(sdk_name="telemetry-tests", sdk_version="1.2.3"),
            logger=logger,
            http=cast(HttpClient, http),
            event_queue_limit=100_000,
            flush_interval=NEVER,
            initial_flush_delay=NEVER,
        )
    )
    yield collector
    collector.close()


def record_the_largest_evaluation(
    collector: TelemetryCollector, key: str, context: Context | None = None
) -> None:
    collector.record_evaluation(
        key=key,
        default=LARGEST_VALUE,
        value=LARGEST_VALUE,
        used_default=False,
        reason="found-match",
        context=context,
        config_type="string",
    )


def largest_context_of(index: int) -> Context:
    return Context(id=f"{index:0256}", name="n" * 256, traits=LARGEST_TRAITS)


class TestFullQueues:
    def test_sends_at_most_10_485_760_bytes_with_queues_full_of_the_largest_entries_at_limit_100_000(
        self,
        collector_at_the_largest_event_queue_limit: TelemetryCollector,
        http: StubHttp,
        logger: RecordingLogger,
    ) -> None:
        collector = collector_at_the_largest_event_queue_limit
        for index in range(1_000):
            collector.record_tracked_event(
                admit_tracked_event(
                    name=f"checkout-{index}",
                    context=None,
                    value=None,
                    details=LARGEST_DETAILS,
                    happened_at=START,
                )
            )
        for index in range(30_000):
            record_the_largest_evaluation(collector, f"config-{index}", largest_context_of(index))
        for index in range(30_000, 70_000):
            record_the_largest_evaluation(collector, f"config-{index}")

        collector.flush()

        assert len(http.calls) == 1
        assert 10_000_000 < len(http.calls[0].body) <= 10_485_760
        tracked_events = http.payload["discreteEvents"]["trackedEvents"]
        assert len(tracked_events) == 1_000
        assert tracked_events[999]["details"] == LARGEST_DETAILS
        assert http.payload["discreteEvents"]["capturedContexts"] == []
        sent = http.payload["aggregatedEvents"]["evaluatedConfig"]
        assert len(sent) > 0
        assert [entry["event"]["key"] for entry in sent] == [f"config-{index}" for index in range(len(sent))]
        assert sent[0]["event"]["evaluatedValue"] == {"value": LARGEST_VALUE}
        evaluations_dropped = http.payload["droppedEvents"]["evaluatedConfig"]
        assert sum(entry["count"] for entry in sent) + evaluations_dropped == 70_000
        assert http.payload["droppedEvents"]["capturedContexts"] == 30_000
        assert logger.messages("warning") == [warning_of(evaluations_dropped, 30_000)]

    def test_leaves_an_aggregated_entry_out_whole_and_counts_the_evaluations_it_stood_for(
        self,
        collector_at_the_largest_event_queue_limit: TelemetryCollector,
        http: StubHttp,
        logger: RecordingLogger,
    ) -> None:
        collector = collector_at_the_largest_event_queue_limit
        for index in range(3_500):
            record_the_largest_evaluation(collector, f"config-{index}")
        for _ in range(5):
            record_the_largest_evaluation(collector, "config-1")
        record_the_largest_evaluation(collector, "config-last")
        record_the_largest_evaluation(collector, "config-last")
        record_the_largest_evaluation(collector, "config-a", Context(id="user-a"))

        collector.flush()

        assert len(http.calls[0].body) <= 10_485_760
        sent = http.payload["aggregatedEvents"]["evaluatedConfig"]
        keys = [entry["event"]["key"] for entry in sent]
        assert "config-last" not in keys
        assert "config-a" not in keys
        assert (sent[1]["event"]["key"], sent[1]["count"]) == ("config-1", 6)
        evaluations_dropped = http.payload["droppedEvents"]["evaluatedConfig"]
        assert sum(entry["count"] for entry in sent) + evaluations_dropped == 3_508
        assert http.payload["droppedEvents"]["capturedContexts"] == 1
        assert logger.messages("warning") == [warning_of(evaluations_dropped, 1)]
