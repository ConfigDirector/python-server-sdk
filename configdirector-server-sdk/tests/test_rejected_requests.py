from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import cast

import pytest

from configdirector import ConnectionOptions
from configdirector._http import HttpClient
from configdirector._telemetry import TelemetryCollector, TelemetryCollectorOptions
from configdirector._transport import PollingTransport, StreamingTransport, TransportOptions
from configdirector.client import _ConfigDirectorClient
from configdirector.types import ClientReadyEvent, Context
from tests.forked_processes import POLLING_PATH, STREAMING_PATH, PublishingServer, evaluations_reported
from tests.helpers import (
    ControlledClock,
    RecordingLogger,
    StubHttp,
    TransportRecorder,
    bundle,
    config,
    random_fraction_of_the_longest_wait,
    random_fraction_of_the_shortest_wait,
    wait_for,
)

SDK_KEY = "test-server-sdk-key"
INVALID_KIND_MESSAGE = (
    "Ignored a context with the invalid kind 'Device' and evaluated as if no context was supplied. "
    "A context kind has 1 to 64 characters, using only lowercase letters, digits, '-' and '_'."
)


@pytest.fixture
def server() -> Iterator[PublishingServer]:
    publishing_server = PublishingServer("recovered")
    publishing_server.accepts_the_sdk_key = False
    yield publishing_server
    publishing_server.close()


@pytest.fixture
def clock() -> ControlledClock:
    return ControlledClock()


@pytest.fixture
def logger() -> RecordingLogger:
    return RecordingLogger()


@pytest.fixture
def clients() -> Iterator[list[_ConfigDirectorClient]]:
    built: list[_ConfigDirectorClient] = []
    yield built
    for client in built:
        client.close()


def streaming_transport_on(clock: ControlledClock) -> Callable[[TransportOptions], StreamingTransport]:
    return lambda options: StreamingTransport(
        options, clock=clock, random_fraction=random_fraction_of_the_shortest_wait
    )


def polling_transport_every_minute_at_the_longest_waits_on(
    clock: ControlledClock,
) -> Callable[[TransportOptions], PollingTransport]:
    return lambda options: PollingTransport(
        replace(options, polling_interval=60.0),
        clock=clock,
        random_fraction=random_fraction_of_the_longest_wait,
    )


class TestAStreamingClientWhoseConnectionWasRejected:
    def test_serves_the_values_once_configdirector_accepts_its_key(
        self,
        server: PublishingServer,
        clock: ControlledClock,
        logger: RecordingLogger,
        clients: list[_ConfigDirectorClient],
    ) -> None:
        client = _ConfigDirectorClient(
            SDK_KEY,
            connection=ConnectionOptions(url=server.url),
            logger=logger,
            transport_factory=streaming_transport_on(clock),
        )
        clients.append(client)
        client.initialize()
        clock.wait_until_asked_to_wait(times=1)
        server.accepts_the_sdk_key = True

        clock.advance(30.0)

        assert wait_for(lambda: client.is_ready)
        assert client.get_value("greeting", "in-code default value") == "recovered"

    def test_runs_the_client_ready_handlers_once_configdirector_accepts_its_key(
        self,
        server: PublishingServer,
        clock: ControlledClock,
        logger: RecordingLogger,
        clients: list[_ConfigDirectorClient],
    ) -> None:
        client = _ConfigDirectorClient(
            SDK_KEY,
            connection=ConnectionOptions(url=server.url),
            logger=logger,
            transport_factory=streaming_transport_on(clock),
        )
        clients.append(client)
        ready_events: list[ClientReadyEvent] = []
        client.on("client_ready", ready_events.append)
        client.initialize()
        clock.wait_until_asked_to_wait(times=1)
        ready_before_the_retry = len(ready_events)
        server.accepts_the_sdk_key = True

        clock.advance(30.0)

        assert wait_for(lambda: len(ready_events) == 1)
        assert ready_before_the_retry == 0

    def test_returns_from_initialize_without_waiting_for_the_timeout(
        self,
        server: PublishingServer,
        clock: ControlledClock,
        logger: RecordingLogger,
        clients: list[_ConfigDirectorClient],
    ) -> None:
        client = _ConfigDirectorClient(
            SDK_KEY,
            connection=ConnectionOptions(url=server.url),
            logger=logger,
            transport_factory=streaming_transport_on(clock),
        )
        clients.append(client)
        started = time.monotonic()

        client.initialize(timeout=30.0)

        assert time.monotonic() - started < 5.0
        assert client.is_ready is False

    def test_logs_the_rejection_naming_the_status_and_the_next_wait(
        self,
        server: PublishingServer,
        clock: ControlledClock,
        logger: RecordingLogger,
        clients: list[_ConfigDirectorClient],
    ) -> None:
        client = _ConfigDirectorClient(
            SDK_KEY,
            connection=ConnectionOptions(url=server.url),
            logger=logger,
            transport_factory=streaming_transport_on(clock),
        )
        clients.append(client)

        client.initialize()

        assert logger.messages("error") == [
            "[StreamingTransport] Connection failed with status: 401. "
            "The client will try again in 30 seconds.",
            "An error occurred during initialization: ConfigDirectorConnectionError('Connection failed with "
            "status: 401. The client will try again in 30 seconds.')",
        ]

    def test_sends_a_request_at_once_when_initialize_is_called_again(
        self,
        server: PublishingServer,
        clock: ControlledClock,
        logger: RecordingLogger,
        clients: list[_ConfigDirectorClient],
    ) -> None:
        client = _ConfigDirectorClient(
            SDK_KEY,
            connection=ConnectionOptions(url=server.url),
            logger=logger,
            transport_factory=streaming_transport_on(clock),
        )
        clients.append(client)
        client.initialize()

        client.initialize()

        assert len(server.requests_to(STREAMING_PATH)) == 2
        assert logger.messages("error")[-1] == (
            "An error occurred during initialization: ConfigDirectorConnectionError('Connection failed with "
            "status: 401. The client will try again in 1 minute.')"
        )

    def test_sends_no_request_after_it_is_closed_during_the_wait(
        self,
        server: PublishingServer,
        clock: ControlledClock,
        logger: RecordingLogger,
    ) -> None:
        client = _ConfigDirectorClient(
            SDK_KEY,
            connection=ConnectionOptions(url=server.url),
            logger=logger,
            transport_factory=streaming_transport_on(clock),
        )
        client.initialize()
        clock.wait_until_asked_to_wait(times=1)

        client.close()
        clock.advance(60.0)

        assert wait_for(lambda: len(server.requests_to(STREAMING_PATH)) > 1, timeout=0.2) is False


class TestAPollingClientWhosePollWasRejected:
    def test_does_not_poll_again_before_the_rejection_wait_is_over(
        self,
        server: PublishingServer,
        clock: ControlledClock,
        logger: RecordingLogger,
        clients: list[_ConfigDirectorClient],
    ) -> None:
        client = _ConfigDirectorClient(
            SDK_KEY,
            connection=ConnectionOptions(url=server.url, mode="polling"),
            logger=logger,
            transport_factory=polling_transport_every_minute_at_the_longest_waits_on(clock),
        )
        clients.append(client)
        client.initialize()
        clock.wait_until_asked_to_wait(times=1)
        clock.advance(60.0)
        clock.wait_until_asked_to_wait(times=2)

        clock.advance(119.998)

        assert wait_for(lambda: len(server.requests_to(POLLING_PATH)) > 2, timeout=0.2) is False

    def test_serves_the_values_of_the_poll_accepted_once_the_rejection_wait_is_over(
        self,
        server: PublishingServer,
        clock: ControlledClock,
        logger: RecordingLogger,
        clients: list[_ConfigDirectorClient],
    ) -> None:
        client = _ConfigDirectorClient(
            SDK_KEY,
            connection=ConnectionOptions(url=server.url, mode="polling"),
            logger=logger,
            transport_factory=polling_transport_every_minute_at_the_longest_waits_on(clock),
        )
        clients.append(client)
        client.initialize()
        clock.wait_until_asked_to_wait(times=1)
        clock.advance(60.0)
        clock.wait_until_asked_to_wait(times=2)
        server.accepts_the_sdk_key = True

        clock.advance(119.999)

        assert wait_for(lambda: client.is_ready)
        assert client.get_value("greeting", "in-code default value") == "recovered"

    def test_polls_at_once_when_initialize_is_called_again(
        self,
        server: PublishingServer,
        clock: ControlledClock,
        logger: RecordingLogger,
        clients: list[_ConfigDirectorClient],
    ) -> None:
        client = _ConfigDirectorClient(
            SDK_KEY,
            connection=ConnectionOptions(url=server.url, mode="polling"),
            logger=logger,
            transport_factory=polling_transport_every_minute_at_the_longest_waits_on(clock),
        )
        clients.append(client)
        client.initialize()
        server.accepts_the_sdk_key = True

        client.initialize()

        assert len(server.requests_to(POLLING_PATH)) == 2
        assert client.get_value("greeting", "in-code default value") == "recovered"

    def test_reports_the_evaluations_it_made_while_its_polls_were_rejected(
        self, server: PublishingServer, logger: RecordingLogger, clients: list[_ConfigDirectorClient]
    ) -> None:
        client = _ConfigDirectorClient(
            SDK_KEY,
            connection=ConnectionOptions(url=server.url, mode="polling"),
            logger=logger,
            telemetry_factory=lambda options: TelemetryCollector(replace(options, initial_flush_delay=0.02)),
        )
        clients.append(client)
        client.initialize()

        client.get_value("greeting", "in-code default value")

        assert wait_for(lambda: evaluations_reported(server, "greeting") == 1)


class TestAClientWhoseTelemetryReportWasRejected:
    def test_stays_ready(self, logger: RecordingLogger, clients: list[_ConfigDirectorClient]) -> None:
        transports = TransportRecorder()
        transports.initial_bundle = bundle(config("greeting", "hello"))
        http = StubHttp()
        http.status = 401
        collectors: list[TelemetryCollector] = []

        def reporting_now(options: TelemetryCollectorOptions) -> TelemetryCollector:
            collectors.append(TelemetryCollector(replace(options, http=cast(HttpClient, http))))
            return collectors[-1]

        client = _ConfigDirectorClient(
            SDK_KEY, logger=logger, transport_factory=transports, telemetry_factory=reporting_now
        )
        clients.append(client)
        client.initialize()
        client.get_value("greeting", "in-code default value")

        collectors[-1].flush()

        assert client.is_ready is True
        assert client.get_value("greeting", "in-code default value") == "hello"

    def test_logs_an_invalid_kind_once_during_the_pause_and_again_after_it(
        self, clock: ControlledClock, logger: RecordingLogger, clients: list[_ConfigDirectorClient]
    ) -> None:
        http = StubHttp()
        http.status = 401

        def reporting_on(options: TelemetryCollectorOptions) -> TelemetryCollector:
            return TelemetryCollector(
                replace(
                    options,
                    http=cast(HttpClient, http),
                    initial_flush_delay=1.0,
                    flush_interval=10.0,
                    clock=clock,
                    random_fraction=random_fraction_of_the_shortest_wait,
                )
            )

        client = _ConfigDirectorClient(
            SDK_KEY, logger=logger, transport_factory=TransportRecorder(), telemetry_factory=reporting_on
        )
        clients.append(client)
        client.get_value("greeting", "in-code default value")
        clock.wait_until_asked_to_wait(times=1)
        clock.advance(1.0)
        clock.wait_until_asked_to_wait(times=2)

        client.get_value("greeting", "in-code default value", Context(kind="Device"))
        client.get_value("greeting", "in-code default value", Context(kind="Device"))
        clock.advance(30.0)
        clock.wait_until_asked_to_wait(times=3)
        client.get_value("greeting", "in-code default value", Context(kind="Device"))

        assert logger.messages("error") == [INVALID_KIND_MESSAGE, INVALID_KIND_MESSAGE]
