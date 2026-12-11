from __future__ import annotations

from collections.abc import Iterator

import pytest

from configdirector import Context
from configdirector.client import _ConfigDirectorClient
from tests.helpers import (
    RecordingLogger,
    ReportingTelemetry,
    StubHttp,
    TransportRecorder,
    bundle,
    condition,
    conditional_rule,
    config,
)

SDK_KEY = "test-server-sdk-key"
IDENTIFIER_OF_257_CHARACTERS = "7" * 257


@pytest.fixture
def http() -> StubHttp:
    return StubHttp()


@pytest.fixture
def logger() -> RecordingLogger:
    return RecordingLogger()


@pytest.fixture
def reporting(http: StubHttp) -> ReportingTelemetry:
    return ReportingTelemetry(http)


@pytest.fixture
def client(
    transports: TransportRecorder, reporting: ReportingTelemetry, logger: RecordingLogger
) -> Iterator[_ConfigDirectorClient]:
    client = _ConfigDirectorClient(
        SDK_KEY, logger=logger, transport_factory=transports, telemetry_factory=reporting
    )
    yield client
    client.close()


def traits_of_json_bytes(byte_count: int) -> dict[str, str]:
    return {"plan": "enterprise", "note": "x" * (byte_count - len('{"plan":"enterprise","note":""}'))}


class TestAContextOverTheSizeLimits:
    def test_evaluates_with_traits_of_65_537_bytes_and_reports_traits_too_large_without_the_context(
        self,
        client: _ConfigDirectorClient,
        transports: TransportRecorder,
        reporting: ReportingTelemetry,
        http: StubHttp,
        logger: RecordingLogger,
    ) -> None:
        transports.initial_bundle = bundle(
            config(
                "greeting",
                "hello",
                rules=[
                    conditional_rule(
                        "hello enterprise", condition("traits", "equals", "enterprise", trait="/plan")
                    )
                ],
            )
        )
        client.initialize()

        greeting = client.get_value(
            "greeting", "in-code-default", Context(id="42", traits=traits_of_json_bytes(65_537))
        )
        reporting.last.flush()

        assert greeting == "hello enterprise"
        assert logger.messages("warning") == []
        assert logger.messages("error") == []
        assert http.payload["discreteEvents"]["capturedContexts"] == []
        assert [
            (entry["event"], entry["count"]) for entry in http.payload["aggregatedEvents"]["invalidContext"]
        ] == [({"reason": "traits-too-large"}, 1)]
        evaluated = http.payload["aggregatedEvents"]["evaluatedConfig"]
        assert [(entry["event"]["contextId"], entry["event"]["evaluatedValue"]) for entry in evaluated] == [
            ("42", {"value": "hello enterprise"})
        ]

    def test_evaluates_with_a_257_character_identifier_logs_nothing_and_reports_identifier_too_long(
        self,
        client: _ConfigDirectorClient,
        transports: TransportRecorder,
        reporting: ReportingTelemetry,
        http: StubHttp,
        logger: RecordingLogger,
    ) -> None:
        transports.initial_bundle = bundle(
            config(
                "greeting",
                "hello",
                rules=[
                    conditional_rule(
                        "hello long identifier",
                        condition("identifier", "equals", IDENTIFIER_OF_257_CHARACTERS),
                    )
                ],
            )
        )
        client.initialize()

        greeting = client.get_value("greeting", "in-code-default", Context(id=IDENTIFIER_OF_257_CHARACTERS))
        reporting.last.flush()

        assert greeting == "hello long identifier"
        assert logger.messages("warning") == []
        assert logger.messages("error") == []
        assert http.payload["discreteEvents"]["capturedContexts"] == []
        assert [
            (entry["event"], entry["count"]) for entry in http.payload["aggregatedEvents"]["invalidContext"]
        ] == [({"reason": "identifier-too-long"}, 1)]
        evaluated = http.payload["aggregatedEvents"]["evaluatedConfig"]
        assert [(entry["event"]["contextId"], entry["event"]["evaluatedValue"]) for entry in evaluated] == [
            (IDENTIFIER_OF_257_CHARACTERS, {"value": "hello long identifier"})
        ]
