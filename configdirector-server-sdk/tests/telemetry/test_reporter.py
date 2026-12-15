from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import cast

import pytest

from configdirector._http import HttpClient
from configdirector._telemetry import reporter as reporter_module
from configdirector._telemetry.events import EvaluatedConfigEvent
from configdirector._telemetry.queue import AggregatedEvent, InvalidContextEntry
from configdirector._telemetry.reporter import EventReport, HttpEventReporter
from configdirector._telemetry.tracked_events import TrackedEventEntry
from configdirector._version import SdkIdentity
from configdirector.errors import ConfigDirectorConnectionError, ConfigDirectorValidationError
from configdirector.types import Context
from tests.helpers import RecordingLogger, StubHttp

BASE_URL = "https://server-sdk-api.configdirector.com"
SDK_IDENTITY = SdkIdentity(sdk_name="telemetry-tests", sdk_version="1.2.3")
META_CONTEXT = {"sdkName": "telemetry-tests", "sdkVersion": "1.2.3"}
START = datetime(2026, 1, 1, 0, 0, 0, 500_000, tzinfo=timezone.utc)
END = datetime(2026, 1, 1, 0, 1, 0, tzinfo=timezone.utc)


@pytest.fixture
def http() -> StubHttp:
    # Injected as the reporter's HttpClient, so nothing has to be patched into place.
    return StubHttp()


@pytest.fixture
def logger() -> RecordingLogger:
    return RecordingLogger()


@pytest.fixture
def reporter(logger: RecordingLogger, http: StubHttp) -> HttpEventReporter:
    return HttpEventReporter(
        server_sdk_key="sdk-key",
        base_url=BASE_URL,
        meta_context=META_CONTEXT,
        sdk_identity=SDK_IDENTITY,
        logger=logger,
        http=cast(HttpClient, http),
    )


def event(
    key: str = "my-config", context_id: str | None = None, context_kind: str | None = None
) -> EvaluatedConfigEvent:
    return EvaluatedConfigEvent.of(
        key=key,
        default="default",
        value="hello",
        used_default=False,
        reason="found-match",
        context_id=context_id,
        context_kind=context_kind,
        config_type="string",
    )


def report(
    *events: EvaluatedConfigEvent,
    contexts: list[Context] | None = None,
    dropped_evaluations: int = 0,
    dropped_contexts: int = 0,
    invalid_contexts: list[InvalidContextEntry] | None = None,
    tracked_events: list[TrackedEventEntry] | None = None,
) -> EventReport:
    return EventReport(
        evaluations=[
            AggregatedEvent(start_time=START, end_time=END, count=1, event=evaluated_config)
            for evaluated_config in events
        ],
        dropped_evaluations=dropped_evaluations,
        contexts=contexts or [],
        dropped_contexts=dropped_contexts,
        invalid_contexts=invalid_contexts or [],
        tracked_events=tracked_events or [],
    )


class TestRequest:
    def test_posts_to_the_telemetry_endpoint(self, reporter: HttpEventReporter, http: StubHttp) -> None:
        reporter.report(report(event()))

        assert http.calls[0].url == f"{BASE_URL}/server/telemetry/v1"

    def test_keeps_the_path_of_a_proxy_base_url(self, logger: RecordingLogger, http: StubHttp) -> None:
        proxied = HttpEventReporter(
            server_sdk_key="sdk-key",
            base_url="https://proxy.example.com/configdirector",
            meta_context=META_CONTEXT,
            sdk_identity=SDK_IDENTITY,
            logger=logger,
            http=cast(HttpClient, http),
        )

        proxied.report(report(event()))

        assert http.calls[0].url == "https://proxy.example.com/configdirector/server/telemetry/v1"

    def test_identifies_the_sdk_and_sends_json(self, reporter: HttpEventReporter, http: StubHttp) -> None:
        reporter.report(report(event()))

        headers = http.calls[0].headers
        assert headers["Content-Type"] == "application/json"
        assert headers["User-Agent"] == "telemetry-tests/1.2.3"

    def test_gives_up_on_a_request_sooner_than_the_transport_does(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(report(event()))

        assert http.calls[0].timeout == reporter_module.REQUEST_TIMEOUT


class TestPayload:
    def test_sends_the_sdk_key(self, reporter: HttpEventReporter, http: StubHttp) -> None:
        reporter.report(report(event()))

        assert http.payload["serverSdkKey"] == "sdk-key"

    def test_sends_the_sdk_name_and_version(self, reporter: HttpEventReporter, http: StubHttp) -> None:
        reporter.report(report(event()))

        assert http.payload["metaContext"]["sdkName"] == "telemetry-tests"
        assert http.payload["metaContext"]["sdkVersion"] == "1.2.3"

    def test_sends_the_app_name_and_version_from_the_meta_context(
        self, logger: RecordingLogger, http: StubHttp
    ) -> None:
        identified = HttpEventReporter(
            server_sdk_key="sdk-key",
            base_url=BASE_URL,
            meta_context={**META_CONTEXT, "appName": "checkout", "appVersion": "2.1.0"},
            sdk_identity=SDK_IDENTITY,
            logger=logger,
            http=cast(HttpClient, http),
        )

        identified.report(report(event()))

        assert http.payload["metaContext"] == {
            "sdkName": "telemetry-tests",
            "sdkVersion": "1.2.3",
            "appName": "checkout",
            "appVersion": "2.1.0",
        }

    def test_omits_the_app_name_and_version_when_the_meta_context_has_none(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(report(event()))

        assert http.payload["metaContext"] == {"sdkName": "telemetry-tests", "sdkVersion": "1.2.3"}

    def test_sends_each_aggregated_evaluation_with_its_window_and_count(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(report(event()))

        assert http.payload["aggregatedEvents"]["evaluatedConfig"] == [
            {
                "startTime": "2026-01-01T00:00:00.500Z",
                "endTime": "2026-01-01T00:01:00.000Z",
                "count": 1,
                "event": {
                    "key": "my-config",
                    "type": "string",
                    "defaultValue": {"value": "default"},
                    "requestedType": "str",
                    "evaluatedValue": {"value": "hello"},
                    "usedDefault": False,
                    "evaluationReason": "found-match",
                },
            }
        ]

    def test_timestamps_are_rfc3339_in_utc(self, reporter: HttpEventReporter, http: StubHttp) -> None:
        reporter.report(report(event()))

        aggregated = http.payload["aggregatedEvents"]["evaluatedConfig"][0]
        for field in ("startTime", "endTime"):
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", aggregated[field])

    def test_sends_the_captured_contexts(self, reporter: HttpEventReporter, http: StubHttp) -> None:
        reporter.report(
            report(event(), contexts=[Context(id="user-a", name="Admin", traits={"plan": "pro"})])
        )

        assert http.payload["discreteEvents"]["capturedContexts"] == [
            {"id": "user-a", "kind": "user", "name": "Admin", "traits": {"plan": "pro"}}
        ]

    def test_sends_the_kind_of_each_captured_context(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(report(event(), contexts=[Context(id="42"), Context(id="42", kind="device")]))

        assert http.payload["discreteEvents"]["capturedContexts"] == [
            {"id": "42", "kind": "user"},
            {"id": "42", "kind": "device"},
        ]

    def test_omits_context_fields_that_were_not_supplied(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(report(event(), contexts=[Context(id="user-a")]))

        assert http.payload["discreteEvents"]["capturedContexts"] == [{"id": "user-a", "kind": "user"}]

    def test_always_sends_both_dropped_counts(self, reporter: HttpEventReporter, http: StubHttp) -> None:
        # The server rejects a droppedEvents object without an evaluatedConfig count.
        reporter.report(report(event()))

        assert http.payload["droppedEvents"] == {"evaluatedConfig": 0, "capturedContexts": 0}

    def test_reports_what_was_dropped(self, reporter: HttpEventReporter, http: StubHttp) -> None:
        reporter.report(report(event(), dropped_evaluations=7, dropped_contexts=3))

        assert http.payload["droppedEvents"] == {"evaluatedConfig": 7, "capturedContexts": 3}

    def test_sends_the_context_id_an_event_was_evaluated_against(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(report(event(context_id="user-a")))

        assert http.payload["aggregatedEvents"]["evaluatedConfig"][0]["event"]["contextId"] == "user-a"

    def test_sends_each_tracked_event_with_its_context_value_details_and_time(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        entry = TrackedEventEntry(
            name="checkout-completed",
            happened_at=START,
            context_kind="organization",
            context_identifier="acme",
            value=49.9,
            details={"plan": "pro"},
        )

        reporter.report(report(contexts=[Context(id="user-a")], tracked_events=[entry]))

        assert http.payload["discreteEvents"] == {
            "capturedContexts": [{"id": "user-a", "kind": "user"}],
            "trackedEvents": [
                {
                    "name": "checkout-completed",
                    "contextKind": "organization",
                    "contextIdentifier": "acme",
                    "value": 49.9,
                    "details": {"plan": "pro"},
                    "happenedAt": "2026-01-01T00:00:00.500Z",
                }
            ],
        }

    def test_sends_a_tracked_event_without_the_fields_it_does_not_have(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(report(tracked_events=[TrackedEventEntry(name="checkout", happened_at=START)]))

        assert http.payload["discreteEvents"]["trackedEvents"] == [
            {"name": "checkout", "happenedAt": "2026-01-01T00:00:00.500Z"}
        ]

    def test_sends_an_empty_list_of_tracked_events_when_there_were_none(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(report(event()))

        assert http.payload["discreteEvents"]["trackedEvents"] == []

    def test_writes_text_outside_ascii_as_utf8_rather_than_escaping_it(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        entry = TrackedEventEntry(name="checkout", happened_at=START, details={"note": "é"})

        reporter.report(report(tracked_events=[entry]))

        assert "é".encode() in http.calls[-1].body
        assert b"\\u00e9" not in http.calls[-1].body

    def test_still_sends_a_report_holding_text_that_utf8_cannot_represent(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(report(contexts=[Context(id="user-\ud83d")]))

        assert http.payload["discreteEvents"]["capturedContexts"][0]["id"] == "user-?"

    def test_sends_the_invalid_context_submissions_with_their_kind_samples(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(
            report(
                event(),
                invalid_contexts=[
                    InvalidContextEntry(
                        start_time=START,
                        end_time=END,
                        count=3,
                        reason="invalid-context-kind",
                        kind_sample="Tenant",
                    ),
                    InvalidContextEntry(
                        start_time=START, end_time=END, count=5, reason="invalid-context-kind"
                    ),
                ],
            )
        )

        assert http.payload["aggregatedEvents"]["invalidContext"] == [
            {
                "startTime": "2026-01-01T00:00:00.500Z",
                "endTime": "2026-01-01T00:01:00.000Z",
                "count": 3,
                "event": {"reason": "invalid-context-kind", "kindSample": "Tenant"},
            },
            {
                "startTime": "2026-01-01T00:00:00.500Z",
                "endTime": "2026-01-01T00:01:00.000Z",
                "count": 5,
                "event": {"reason": "invalid-context-kind"},
            },
        ]

    def test_sends_the_invalid_context_submissions_over_a_size_limit_with_their_reason(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(
            report(
                event(),
                invalid_contexts=[
                    InvalidContextEntry(
                        start_time=START, end_time=END, count=2, reason="identifier-too-long"
                    ),
                    InvalidContextEntry(start_time=START, end_time=END, count=1, reason="traits-too-large"),
                ],
            )
        )

        assert http.payload["aggregatedEvents"]["invalidContext"] == [
            {
                "startTime": "2026-01-01T00:00:00.500Z",
                "endTime": "2026-01-01T00:01:00.000Z",
                "count": 2,
                "event": {"reason": "identifier-too-long"},
            },
            {
                "startTime": "2026-01-01T00:00:00.500Z",
                "endTime": "2026-01-01T00:01:00.000Z",
                "count": 1,
                "event": {"reason": "traits-too-large"},
            },
        ]

    def test_sends_an_empty_list_of_invalid_context_submissions_when_there_were_none(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(report(event()))

        assert http.payload["aggregatedEvents"]["invalidContext"] == []

    def test_sends_the_context_kind_beside_the_context_id(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(report(event(context_id="42", context_kind="device")))

        sent = http.payload["aggregatedEvents"]["evaluatedConfig"][0]["event"]
        assert (sent["contextId"], sent["contextKind"]) == ("42", "device")


class TestEmptyReports:
    def test_does_not_send_a_report_with_nothing_in_it(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        outcome = reporter.report(report())

        assert http.calls == []
        assert outcome == reporter_module.NothingToReport()

    def test_sends_a_report_that_holds_only_dropped_counts(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        # Losing every event is exactly what ConfigDirector needs to hear about.
        reporter.report(report(dropped_evaluations=5))

        assert len(http.calls) == 1

    def test_sends_a_report_that_holds_only_invalid_context_submissions(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(
            report(
                invalid_contexts=[
                    InvalidContextEntry(
                        start_time=START,
                        end_time=END,
                        count=1,
                        reason="invalid-context-kind",
                        kind_sample="X",
                    )
                ]
            )
        )

        assert len(http.calls) == 1
        assert http.payload["aggregatedEvents"]["evaluatedConfig"] == []

    def test_sends_a_report_that_holds_only_contexts(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(report(contexts=[Context(id="user-a")]))

        assert len(http.calls) == 1

    def test_sends_a_report_that_holds_only_tracked_events(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        reporter.report(report(tracked_events=[TrackedEventEntry(name="checkout", happened_at=START)]))

        assert len(http.calls) == 1


class TestFailures:
    def test_a_successful_status_means_the_report_was_accepted(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        http.status = 204

        assert reporter.report(report(event())) == reporter_module.ReportAccepted()

    def test_a_400_rejects_the_report(self, reporter: HttpEventReporter, http: StubHttp) -> None:
        http.status = 400

        assert reporter.report(report(event())) == reporter_module.ReportRejected(status=400)

    def test_a_401_rejects_the_report(self, reporter: HttpEventReporter, http: StubHttp) -> None:
        http.status = 401

        assert reporter.report(report(event())) == reporter_module.ReportRejected(status=401)

    def test_a_404_rejects_the_report(self, reporter: HttpEventReporter, http: StubHttp) -> None:
        http.status = 404

        assert reporter.report(report(event())) == reporter_module.ReportRejected(status=404)

    def test_leaves_the_warning_about_a_rejected_report_to_the_collector(
        self, reporter: HttpEventReporter, http: StubHttp, logger: RecordingLogger
    ) -> None:
        http.status = 401

        reporter.report(report(event()))

        assert logger.messages("warning") == []

    def test_sends_the_next_report_after_a_rejected_one(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        http.status = 401
        reporter.report(report(event()))

        http.status = 204
        outcome = reporter.report(report(event()))

        assert len(http.calls) == 2
        assert outcome == reporter_module.ReportAccepted()

    def test_a_report_too_large_for_configdirector_is_discarded_with_a_warning_and_reporting_continues(
        self, reporter: HttpEventReporter, http: StubHttp, logger: RecordingLogger
    ) -> None:
        http.status = 413

        outcome = reporter.report(report(event("too-large")))
        http.status = 204
        reporter.report(report(event("next")))

        assert outcome == reporter_module.ReportFailedAnotherWay()
        assert any("413" in message for message in logger.messages("warning"))
        assert len(http.calls) == 2

    def test_a_rate_limit_is_worth_retrying(self, reporter: HttpEventReporter, http: StubHttp) -> None:
        http.status = 429

        assert reporter.report(report(event())) == reporter_module.ReportFailedAnotherWay()

    def test_a_500_fails_the_report_without_rejecting_it(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        http.status = 500

        assert reporter.report(report(event())) == reporter_module.ReportFailedAnotherWay()

    def test_a_502_fails_the_report_without_rejecting_it(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        http.status = 502

        assert reporter.report(report(event())) == reporter_module.ReportFailedAnotherWay()

    def test_a_503_fails_the_report_without_rejecting_it(
        self, reporter: HttpEventReporter, http: StubHttp
    ) -> None:
        http.status = 503

        assert reporter.report(report(event())) == reporter_module.ReportFailedAnotherWay()

    def test_a_connection_error_is_worth_retrying(
        self, reporter: HttpEventReporter, http: StubHttp, logger: RecordingLogger
    ) -> None:
        http.error = ConfigDirectorConnectionError("refused")

        outcome = reporter.report(report(event()))

        assert outcome == reporter_module.ReportFailedAnotherWay()
        assert any("Error attempting to send" in m for m in logger.messages("warning"))

    def test_an_unusable_url_is_fatal(
        self, reporter: HttpEventReporter, http: StubHttp, logger: RecordingLogger
    ) -> None:
        # Every retry would fail identically, so there is no point making them.
        http.error = ConfigDirectorValidationError("no host")

        outcome = reporter.report(report(event()))

        assert outcome == reporter_module.TelemetryUrlUnusable()
        assert any("unusable" in m for m in logger.messages("warning"))
