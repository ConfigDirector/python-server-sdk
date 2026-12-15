from __future__ import annotations

import contextlib
import http.server
import json
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from configdirector import ConnectionOptions, Metadata, __version__, create_client
from configdirector._bundle import ConfigBundle
from configdirector._http import HttpClient
from configdirector._transport import (
    PollingTransport,
    StreamingTransport,
    TransportOptions,
)
from configdirector._version import SERVER_SDK_IDENTITY, SdkIdentity
from configdirector.errors import ConfigDirectorConnectionError
from tests.helpers import (
    ControlledClock,
    RecordingLogger,
    random_fraction_of_the_longest_wait,
    random_fraction_of_the_shortest_wait,
    wait_for,
)

Handler = Callable[[http.server.BaseHTTPRequestHandler], None]


class _Server:
    def __init__(self, handle: Handler) -> None:
        outer = self

        class RequestHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                outer.requests.append(json.loads(self.rfile.read(length) or b"{}"))
                outer.paths.append(self.path)
                outer.headers.append(dict(self.headers))
                handle(self)

            def log_message(self, *args: object) -> None:
                pass

        self.paths: list[str] = []
        self.requests: list[Any] = []
        self.headers: list[dict[str, str]] = []
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RequestHandler)
        # Handlers still in flight must not hold up server_close().
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host!s}:{port!s}"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def serve() -> Iterator[Callable[[Handler], _Server]]:
    servers: list[_Server] = []

    def start(handle: Handler) -> _Server:
        server = _Server(handle)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()


class Sink:
    def __init__(self) -> None:
        self.bundles: list[ConfigBundle] = []

    def __call__(self, bundle: ConfigBundle) -> None:
        self.bundles.append(bundle)

    @property
    def keys(self) -> list[list[str]]:
        return [sorted(bundle.configs) for bundle in self.bundles]


def options(url: str, sink: Sink, logger: RecordingLogger, **overrides: Any) -> TransportOptions:
    return TransportOptions(
        server_sdk_key="sdk-key",
        base_url=url,
        meta_context={"sdkName": "python-server-sdk", "sdkVersion": "1.2.3"},
        sdk_identity=overrides.pop("sdk_identity", SERVER_SDK_IDENTITY),
        logger=logger,
        on_bundle=sink,
        **overrides,
    )


def bundle_json(*keys: str) -> str:
    return json.dumps(
        {
            "environmentId": "10000000-0000-0000-0000-000000000000",
            "projectId": "20000000-0000-0000-0000-000000000000",
            "kind": "full",
            "timestamp": "2024-01-01T00:00:00.000Z",
            "configs": {
                key: {
                    "id": f"cfg-{key}",
                    "key": key,
                    "type": "string",
                    "variations": [],
                    "target": {"defaultValue": "hello", "rules": []},
                }
                for key in keys
            },
        }
    )


def respond(request: http.server.BaseHTTPRequestHandler, status: int, body: str = "") -> None:
    payload = body.encode("utf-8")
    request.send_response(status)
    request.send_header("Content-Type", "application/json")
    request.send_header("Content-Length", str(len(payload)))
    request.end_headers()
    if payload:
        request.wfile.write(payload)


def sse_headers(request: http.server.BaseHTTPRequestHandler) -> None:
    request.send_response(200)
    request.send_header("Content-Type", "text/event-stream")
    request.send_header("Cache-Control", "no-cache")
    request.send_header("Connection", "close")
    request.end_headers()


class AnswersInTurn:
    def __init__(self, *answers: Handler) -> None:
        self._answers = answers
        self._given = 0
        self._lock = threading.Lock()

    def __call__(self, request: http.server.BaseHTTPRequestHandler) -> None:
        with self._lock:
            answer = self._answers[min(self._given, len(self._answers) - 1)]
            self._given += 1
        answer(request)


def answered_with(status: int, body: str = "") -> Handler:
    return lambda request: respond(request, status, body)


def stream_that_ends(*keys: str) -> Handler:
    def handle(request: http.server.BaseHTTPRequestHandler) -> None:
        sse_headers(request)
        request.wfile.write(f"data: {bundle_json(*keys)}\n\n".encode())
        request.wfile.flush()

    return handle


def stream_held_open_until(released: threading.Event, *keys: str) -> Handler:
    def handle(request: http.server.BaseHTTPRequestHandler) -> None:
        sse_headers(request)
        request.wfile.write(f"data: {bundle_json(*keys)}\n\n".encode())
        request.wfile.flush()
        released.wait(10)

    return handle


def answered_late_with(status: int, delay: float, body: str = "") -> Handler:
    def handle(request: http.server.BaseHTTPRequestHandler) -> None:
        time.sleep(delay)
        respond(request, status, body)

    return handle


@pytest.fixture
def sink() -> Sink:
    return Sink()


@pytest.fixture
def clock() -> ControlledClock:
    return ControlledClock()


@pytest.fixture
def released() -> Iterator[threading.Event]:
    event = threading.Event()
    yield event
    event.set()


@pytest.fixture
def logger() -> RecordingLogger:
    return RecordingLogger()


class TestPollingTransport:
    def test_posts_the_sdk_key_and_meta_context_to_the_polling_endpoint(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 200, bundle_json("greeting")))
        transport = PollingTransport(options(server.url, sink, logger))

        try:
            transport.connect(5.0)
        finally:
            transport.close()

        assert server.paths == ["/server/polling/v1"]
        assert server.requests[0]["serverSdkKey"] == "sdk-key"
        assert server.requests[0]["metaContext"]["sdkName"] == "python-server-sdk"

    def test_delivers_the_bundle_from_the_first_fetch(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 200, bundle_json("greeting")))
        transport = PollingTransport(options(server.url, sink, logger))

        try:
            transport.connect(5.0)
        finally:
            transport.close()

        assert sink.keys == [["greeting"]]

    def test_omits_the_timestamp_on_the_first_request(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 200, bundle_json()))
        transport = PollingTransport(options(server.url, sink, logger))

        try:
            transport.connect(5.0)
        finally:
            transport.close()

        assert "lastUpdateTimestamp" not in server.requests[0]

    def test_sends_the_previous_timestamp_on_later_polls(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 200, bundle_json("greeting")))
        transport = PollingTransport(options(server.url, sink, logger, polling_interval=0.02))

        try:
            transport.connect(5.0)
            assert wait_for(lambda: len(server.requests) >= 2)
        finally:
            transport.close()

        assert server.requests[1]["lastUpdateTimestamp"] == "2024-01-01T00:00:00.000Z"

    def test_sends_a_uuid_session_id(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 200, bundle_json("greeting")))
        transport = PollingTransport(options(server.url, sink, logger))

        try:
            transport.connect(5.0)
        finally:
            transport.close()

        session_id = server.requests[0]["sessionId"]
        assert str(uuid.UUID(session_id)) == session_id

    def test_sends_the_same_session_id_on_every_poll(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 200, bundle_json("greeting")))
        transport = PollingTransport(options(server.url, sink, logger, polling_interval=0.02))

        try:
            transport.connect(5.0)
            assert wait_for(lambda: len(server.requests) >= 2)
        finally:
            transport.close()

        assert server.requests[1]["sessionId"] == server.requests[0]["sessionId"]

    def test_keeps_polling_on_the_interval(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 200, bundle_json("greeting")))
        transport = PollingTransport(options(server.url, sink, logger, polling_interval=0.02))

        try:
            transport.connect(5.0)
            assert wait_for(lambda: len(sink.bundles) >= 3)
        finally:
            transport.close()

    def test_no_content_delivers_nothing(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 204))
        transport = PollingTransport(options(server.url, sink, logger))

        try:
            transport.connect(5.0)
        finally:
            transport.close()

        assert sink.bundles == []

    def test_a_server_error_is_raised_but_leaves_polling_running(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 503, "unavailable"))
        transport = PollingTransport(options(server.url, sink, logger, polling_interval=0.02))

        try:
            with pytest.raises(ConfigDirectorConnectionError, match="status: 503"):
                transport.connect(5.0)

            # A transient failure must not leave the SDK without a connection.
            assert wait_for(lambda: len(server.requests) >= 2)
        finally:
            transport.close()

    def test_a_rate_limit_is_raised_but_leaves_polling_running(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 429, "Too Many Requests"))
        transport = PollingTransport(options(server.url, sink, logger, polling_interval=0.02))

        try:
            with pytest.raises(ConfigDirectorConnectionError, match="status: 429") as raised:
                transport.connect(5.0)

            assert wait_for(lambda: len(server.requests) >= 2)
            assert transport.is_connected is True
        finally:
            transport.close()

        assert "unrecoverable" not in str(raised.value)

    def test_a_first_response_without_configs_is_reported_and_leaves_polling_running(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 200, json.dumps({"kind": "full"})))
        transport = PollingTransport(options(server.url, sink, logger, polling_interval=0.02))

        try:
            with pytest.raises(ConfigDirectorConnectionError, match="Failed to parse the response"):
                transport.connect(5.0)

            assert wait_for(lambda: len(server.requests) >= 2)
        finally:
            transport.close()

        assert sink.bundles == []

    def test_a_later_response_without_configs_leaves_the_delivered_bundle_alone(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        responses = iter([bundle_json("greeting"), json.dumps({"kind": "full"})])

        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            respond(request, 200, next(responses, json.dumps({"kind": "full"})))

        server = serve(handle)
        transport = PollingTransport(options(server.url, sink, logger, polling_interval=0.02))

        try:
            transport.connect(5.0)
            assert wait_for(lambda: len(server.requests) >= 2)
            assert wait_for(
                lambda: any("Failed to parse the response" in m for m in logger.messages("error"))
            )
        finally:
            transport.close()

        assert sink.keys == [["greeting"]]

    def test_a_malformed_response_body_is_reported(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 200, "{not json"))
        transport = PollingTransport(options(server.url, sink, logger))

        try:
            with pytest.raises(ConfigDirectorConnectionError, match="Failed to parse the response"):
                transport.connect(5.0)
        finally:
            transport.close()

    def test_an_unreachable_server_is_reported_as_transient(
        self, sink: Sink, logger: RecordingLogger
    ) -> None:
        # Port 1 is reserved and never listening.
        transport = PollingTransport(options("http://127.0.0.1:1", sink, logger))

        try:
            with pytest.raises(ConfigDirectorConnectionError, match="Connection failed with error"):
                transport.connect(1.0)
        finally:
            transport.close()

    def test_close_stops_the_polling_thread(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 200, bundle_json("greeting")))
        transport = PollingTransport(options(server.url, sink, logger, polling_interval=0.02))
        transport.connect(5.0)
        assert transport.is_connected is True

        transport.close()

        assert wait_for(lambda: transport.is_connected is False)
        polled = len(server.requests)
        assert wait_for(lambda: len(server.requests) > polled, timeout=0.2) is False

    def test_a_proxy_base_url_keeps_its_path(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 200, bundle_json()))
        transport = PollingTransport(options(f"{server.url}/proxy", sink, logger))

        try:
            transport.connect(5.0)
        finally:
            transport.close()

        assert server.paths == ["/proxy/server/polling/v1"]


# What the server promises: axum's KeepAlive::default() sends a comment every 15 seconds, so a
# stream silent for meaningfully longer than that is not idle, it is broken.
_SERVER_KEEPALIVE = 15.0


class TestStreamingTransport:
    def test_posts_the_sdk_key_to_the_sse_endpoint(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            sse_headers(request)
            request.wfile.write(f"data: {bundle_json('greeting')}\n\n".encode())
            request.wfile.flush()

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger))

        try:
            transport.connect(5.0)
            assert wait_for(lambda: len(sink.bundles) == 1)
        finally:
            transport.close()

        assert server.paths == ["/server/sse/v1"]
        assert server.requests[0]["serverSdkKey"] == "sdk-key"
        assert sink.keys == [["greeting"]]

    def test_a_client_sends_an_app_version_given_as_a_number_as_text(
        self, serve: Callable[[Handler], _Server]
    ) -> None:
        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            sse_headers(request)
            request.wfile.write(f"data: {bundle_json('greeting')}\n\n".encode())
            request.wfile.flush()

        server = serve(handle)
        client = create_client(
            "sdk-key",
            metadata=Metadata(app_name="checkout", app_version=2),  # type: ignore[arg-type]
            connection=ConnectionOptions(url=server.url),
        )

        try:
            client.initialize()
        finally:
            client.close()

        assert server.paths[0] == "/server/sse/v1"
        assert server.requests[0]["metaContext"] == {
            "sdkName": "python-server-sdk",
            "sdkVersion": __version__,
            "appName": "checkout",
            "appVersion": "2",
        }

    def test_connect_returns_once_the_stream_is_open(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        release = threading.Event()

        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            sse_headers(request)
            request.wfile.write(b": open\n\n")
            request.wfile.flush()
            release.wait(5)

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger))

        try:
            transport.connect(5.0)
            assert transport.is_connected is True
        finally:
            release.set()
            transport.close()

    def test_delivers_every_update_on_the_stream(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            sse_headers(request)
            for key in ("first", "second"):
                request.wfile.write(f"data: {bundle_json(key)}\n\n".encode())
                request.wfile.flush()

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger))

        try:
            transport.connect(5.0)
            assert wait_for(lambda: len(sink.bundles) == 2)
        finally:
            transport.close()

        assert sink.keys == [["first"], ["second"]]

    def test_sends_a_uuid_session_id(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            sse_headers(request)
            request.wfile.write(f"data: {bundle_json('greeting')}\n\n".encode())
            request.wfile.flush()

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger))

        try:
            transport.connect(5.0)
            assert wait_for(lambda: len(sink.bundles) == 1)
        finally:
            transport.close()

        session_id = server.requests[0]["sessionId"]
        assert str(uuid.UUID(session_id)) == session_id

    def test_generates_a_new_session_id_on_each_reconnect(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        release = threading.Event()

        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            sse_headers(request)
            request.wfile.write(f"data: {bundle_json('greeting')}\n\n".encode())
            request.wfile.flush()
            release.wait(10)

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger), read_timeout=0.3)

        try:
            transport.connect(5.0)
            assert wait_for(lambda: len(server.requests) > 1, timeout=10)
        finally:
            release.set()
            transport.close()

        assert server.requests[1]["sessionId"] != server.requests[0]["sessionId"]

    def test_a_malformed_message_is_logged_and_skipped(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            sse_headers(request)
            request.wfile.write(b"data: {not json\n\n")
            request.wfile.write(f"data: {bundle_json('greeting')}\n\n".encode())
            request.wfile.flush()

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger))

        try:
            transport.connect(5.0)
            assert wait_for(lambda: len(sink.bundles) == 1)
        finally:
            transport.close()

        assert sink.keys == [["greeting"]]
        assert any("Error parsing a config update" in m for m in logger.messages("error"))

    def test_a_message_without_configs_is_skipped_quietly(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            sse_headers(request)
            request.wfile.write(f"data: {bundle_json('greeting')}\n\n".encode())
            request.wfile.write(b'data: {"type":"heartbeat"}\n\n')
            request.wfile.write(b'data: {"kind":"delta"}\n\n')
            request.wfile.write(f"data: {bundle_json('other')}\n\n".encode())
            request.wfile.flush()

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger))

        try:
            transport.connect(5.0)
            assert wait_for(lambda: len(sink.bundles) == 2)
        finally:
            transport.close()

        assert sink.keys == [["greeting"], ["other"]]
        assert logger.messages("error") == []
        assert sum("not a config bundle" in m for m in logger.messages("debug")) == 2

    def test_a_server_error_status_is_retried(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            if len(server.requests) == 1:
                respond(request, 503, "unavailable")
                return
            sse_headers(request)
            request.wfile.write(f"data: {bundle_json('greeting')}\n\n".encode())
            request.wfile.flush()

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger))

        try:
            # The first attempt fails; the backoff schedules the retry that succeeds.
            transport.connect(0.1)
            assert wait_for(lambda: len(sink.bundles) == 1, timeout=10)
        finally:
            transport.close()

        assert sink.keys == [["greeting"]]

    def test_a_rate_limit_status_is_retried(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            if len(server.requests) == 1:
                respond(request, 429, "Too Many Requests")
                return
            sse_headers(request)
            request.wfile.write(f"data: {bundle_json('greeting')}\n\n".encode())
            request.wfile.flush()

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger))

        try:
            transport.connect(0.1)
            assert wait_for(lambda: len(sink.bundles) == 1, timeout=10)
        finally:
            transport.close()

        assert sink.keys == [["greeting"]]

    def test_a_silent_stream_is_given_up_on_and_reconnected(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        release = threading.Event()

        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            sse_headers(request)
            request.wfile.write(f"data: {bundle_json('greeting')}\n\n".encode())
            request.wfile.flush()
            # And then nothing: no events, no keepalive comments, and no close either. Only a
            # clock can tell this apart from a stream that simply has nothing to say.
            release.wait(10)

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger), read_timeout=0.3)

        try:
            transport.connect(5.0)
            assert wait_for(lambda: len(server.requests) > 1, timeout=10)
        finally:
            release.set()
            transport.close()

    def test_the_default_read_timeout_outlasts_a_missed_keepalive_or_two(
        self, sink: Sink, logger: RecordingLogger
    ) -> None:
        transport = StreamingTransport(options("https://api.test/", sink, logger))

        # None would mean waiting forever for the next byte, which is how a half-open connection
        # goes unnoticed.
        assert transport.read_timeout is not None
        assert transport.read_timeout > _SERVER_KEEPALIVE * 2

    def test_sends_a_heartbeat_with_the_current_session_id(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        release = threading.Event()

        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            if request.path.endswith("/server/heartbeat/v1"):
                respond(request, 204)
                return
            sse_headers(request)
            request.wfile.write(f"data: {bundle_json('greeting')}\n\n".encode())
            request.wfile.flush()
            release.wait(10)

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger), heartbeat_interval=0.05)

        try:
            transport.connect(5.0)
            assert wait_for(lambda: "/server/heartbeat/v1" in server.paths)
        finally:
            release.set()
            transport.close()

        heartbeat = server.requests[server.paths.index("/server/heartbeat/v1")]
        assert heartbeat["serverSdkKey"] == "sdk-key"
        assert heartbeat["sessionId"] == server.requests[0]["sessionId"]

    def test_close_stops_the_heartbeat(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        release = threading.Event()

        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            if request.path.endswith("/server/heartbeat/v1"):
                respond(request, 204)
                return
            sse_headers(request)
            request.wfile.write(f"data: {bundle_json('greeting')}\n\n".encode())
            request.wfile.flush()
            release.wait(10)

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger), heartbeat_interval=0.05)

        try:
            transport.connect(5.0)
            assert wait_for(lambda: "/server/heartbeat/v1" in server.paths)
        finally:
            release.set()
            transport.close()

        settled = len(server.paths)
        assert wait_for(lambda: len(server.paths) > settled, timeout=0.3) is False

    def test_the_default_heartbeat_interval_is_90_seconds(self, sink: Sink, logger: RecordingLogger) -> None:
        transport = StreamingTransport(options("https://api.test/", sink, logger))

        assert transport.heartbeat_interval == 90.0

    def test_close_stops_the_stream(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        release = threading.Event()

        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            sse_headers(request)
            request.wfile.write(b": open\n\n")
            request.wfile.flush()
            release.wait(5)

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger))
        transport.connect(5.0)

        try:
            transport.close()
        finally:
            release.set()

        assert transport.is_connected is False


class TestUserAgent:
    # Without an explicit User-Agent, urllib identifies itself as "Python-urllib/3.x", which
    # bot-protection layers in front of the API reject outright — the request never reaches the
    # origin, and the SDK reports a 403 that looks like a bad SDK key.
    def test_polling_identifies_the_sdk(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 200, bundle_json("a")))
        transport = PollingTransport(options(server.url, sink, logger))
        try:
            transport.connect(5.0)
        finally:
            transport.close()

        user_agent = server.headers[0].get("User-Agent", "")
        assert "python-server-sdk" in user_agent
        assert "Python-urllib" not in user_agent

    def test_polling_identifies_a_wrapper_by_its_own_name_and_version(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        server = serve(lambda request: respond(request, 200, bundle_json("a")))
        identity = SdkIdentity(sdk_name="wrapper-tests", sdk_version="9.8.7")
        transport = PollingTransport(options(server.url, sink, logger, sdk_identity=identity))
        try:
            transport.connect(5.0)
        finally:
            transport.close()

        assert server.headers[0].get("User-Agent") == "wrapper-tests/9.8.7"

    def test_streaming_identifies_a_wrapper_by_its_own_name_and_version(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            sse_headers(request)
            request.wfile.write(f"data: {bundle_json('a')}\n\n".encode())
            request.wfile.flush()

        server = serve(handle)
        identity = SdkIdentity(sdk_name="wrapper-tests", sdk_version="9.8.7")
        transport = StreamingTransport(options(server.url, sink, logger, sdk_identity=identity))
        transport.connect(5.0)
        wait_for(lambda: bool(server.headers))
        transport.close()

        assert server.headers[0].get("User-Agent") == "wrapper-tests/9.8.7"

    def test_streaming_identifies_the_sdk(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger
    ) -> None:
        def handle(request: http.server.BaseHTTPRequestHandler) -> None:
            sse_headers(request)
            request.wfile.write(f"data: {bundle_json('a')}\n\n".encode())
            request.wfile.flush()

        server = serve(handle)
        transport = StreamingTransport(options(server.url, sink, logger))
        transport.connect(5.0)
        wait_for(lambda: bool(server.headers))
        transport.close()

        user_agent = server.headers[0].get("User-Agent", "")
        assert "python-server-sdk" in user_agent
        assert "Python-urllib" not in user_agent


def streaming_transport(
    url: str,
    sink: Sink,
    logger: RecordingLogger,
    clock: ControlledClock,
    random_fraction: Callable[[], float] = random_fraction_of_the_shortest_wait,
) -> StreamingTransport:
    return StreamingTransport(options(url, sink, logger), clock=clock, random_fraction=random_fraction)


class TestAStreamingTransportAfterARejectedConnection:
    def test_raises_an_error_naming_the_status_and_the_next_wait(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401, "Unauthorized"))
        transport = streaming_transport(server.url, sink, logger, clock)

        try:
            with pytest.raises(ConfigDirectorConnectionError) as raised:
                transport.connect(5.0)
        finally:
            transport.close()

        assert (
            str(raised.value)
            == "Connection failed with status: 401. The client will try again in 30 seconds."
        )
        assert raised.value.status == 401

    def test_returns_from_connect_without_waiting_for_the_timeout(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = streaming_transport(server.url, sink, logger, clock)
        started = time.monotonic()

        try:
            with pytest.raises(ConfigDirectorConnectionError):
                transport.connect(30.0)
        finally:
            transport.close()

        assert time.monotonic() - started < 5.0

    def test_logs_an_error_naming_the_status_and_the_next_wait(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = streaming_transport(server.url, sink, logger, clock)

        try:
            with pytest.raises(ConfigDirectorConnectionError):
                transport.connect(5.0)
        finally:
            transport.close()

        assert logger.messages("error") == [
            "[StreamingTransport] Connection failed with status: 401. "
            "The client will try again in 30 seconds."
        ]

    def test_connects_on_the_retry_once_the_rejection_wait_has_passed(
        self,
        serve: Callable[[Handler], _Server],
        sink: Sink,
        logger: RecordingLogger,
        clock: ControlledClock,
        released: threading.Event,
    ) -> None:
        server = serve(AnswersInTurn(answered_with(401), stream_held_open_until(released, "greeting")))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            assert wait_for(lambda: len(sink.bundles) == 1)
            connected = transport.is_connected
        finally:
            transport.close()

        assert sink.keys == [["greeting"]]
        assert connected is True

    def test_does_not_retry_before_the_shortest_wait_of_the_first_step(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(29.999)
            retried = wait_for(lambda: len(server.requests) > 1, timeout=0.2)
        finally:
            transport.close()

        assert retried is False

    def test_retries_at_the_shortest_wait_of_the_first_step(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(29.999)
            clock.advance(0.001)
            retried = wait_for(lambda: len(server.requests) == 2)
        finally:
            transport.close()

        assert retried is True

    def test_does_not_retry_before_the_longest_wait_of_the_first_step_when_the_spread_lands_there(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = streaming_transport(
            server.url, sink, logger, clock, random_fraction=random_fraction_of_the_longest_wait
        )
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(59.998)
            retried = wait_for(lambda: len(server.requests) > 1, timeout=0.2)
        finally:
            transport.close()

        assert retried is False

    def test_retries_at_the_longest_wait_of_the_first_step_when_the_spread_lands_there(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = streaming_transport(
            server.url, sink, logger, clock, random_fraction=random_fraction_of_the_longest_wait
        )
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(59.999)
            retried = wait_for(lambda: len(server.requests) == 2)
        finally:
            transport.close()

        assert retried is True

    def test_waits_the_second_step_after_a_second_rejection_in_a_row(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            clock.wait_until_asked_to_wait(times=2)
        finally:
            transport.close()

        assert clock.requested_waits == [30.0, 60.0]

    def test_logs_one_warning_naming_the_status_and_the_next_wait_for_a_later_rejection_of_the_run(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            clock.wait_until_asked_to_wait(times=2)
        finally:
            transport.close()

        assert logger.messages("warning") == [
            "[StreamingTransport] Connection failed with status: 401 again. "
            "The client will try again in 1 minute."
        ]

    def test_logs_one_error_for_a_run_of_rejections(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            clock.wait_until_asked_to_wait(times=2)
            clock.advance(60.0)
            clock.wait_until_asked_to_wait(times=3)
        finally:
            transport.close()

        assert len(logger.messages("error")) == 1

    def test_logs_an_error_again_for_a_rejection_that_follows_a_connection(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(AnswersInTurn(answered_with(401), stream_that_ends("greeting"), answered_with(401)))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            clock.wait_until_asked_to_wait(times=2)
            clock.advance(1.0)
            clock.wait_until_asked_to_wait(times=3)
        finally:
            transport.close()

        assert logger.messages("error") == [
            "[StreamingTransport] Connection failed with status: 401. "
            "The client will try again in 30 seconds.",
            "[StreamingTransport] Connection failed with status: 401. "
            "The client will try again in 30 seconds.",
        ]

    def test_starts_at_the_first_step_again_for_a_rejection_that_follows_a_connection(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(AnswersInTurn(answered_with(401), stream_that_ends("greeting"), answered_with(401)))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            clock.wait_until_asked_to_wait(times=2)
            clock.advance(1.0)
            clock.wait_until_asked_to_wait(times=3)
        finally:
            transport.close()

        assert clock.requested_waits == [30.0, 1.0, 30.0]

    def test_sends_a_request_at_once_when_connect_is_called_during_the_wait(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)

        try:
            with pytest.raises(ConfigDirectorConnectionError):
                transport.connect(5.0)
        finally:
            transport.close()

        assert len(server.requests) == 2

    def test_reports_in_full_a_rejected_connect_that_was_called_during_the_wait(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)

        try:
            with pytest.raises(ConfigDirectorConnectionError):
                transport.connect(5.0)
        finally:
            transport.close()

        assert len(logger.messages("error")) == 2
        assert logger.messages("warning") == []

    def test_counts_a_rejected_connect_called_during_the_wait_as_the_next_rejection_of_the_run(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)

        try:
            with pytest.raises(ConfigDirectorConnectionError) as raised:
                transport.connect(5.0)
        finally:
            transport.close()

        assert (
            str(raised.value) == "Connection failed with status: 401. The client will try again in 1 minute."
        )

    def test_reports_in_full_a_rejected_connect_whose_answer_arrives_after_the_connect_timeout(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(AnswersInTurn(answered_with(401), answered_late_with(401, 0.3)))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)

        try:
            transport.connect(0.05)
            clock.wait_until_asked_to_wait(times=2)
        finally:
            transport.close()

        assert logger.messages("error") == [
            "[StreamingTransport] Connection failed with status: 401. "
            "The client will try again in 30 seconds.",
            "[StreamingTransport] Connection failed with status: 401. The client will try again in 1 minute.",
        ]

    def test_sends_no_further_request_when_it_is_closed_during_the_wait(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        transport.close()
        clock.advance(60.0)

        assert wait_for(lambda: len(server.requests) > 1, timeout=0.2) is False


class TestAStreamingTransportAfterAFailureThatIsNotARejection:
    def test_does_not_reconnect_before_the_shortest_wait_of_the_first_step(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(503))
        transport = streaming_transport(server.url, sink, logger, clock)
        transport.connect(0.05)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(0.999)
            reconnected = wait_for(lambda: len(server.requests) > 1, timeout=0.2)
        finally:
            transport.close()

        assert reconnected is False

    def test_reconnects_at_the_shortest_wait_of_the_first_step(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(503))
        transport = streaming_transport(server.url, sink, logger, clock)
        transport.connect(0.05)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(1.0)
            reconnected = wait_for(lambda: len(server.requests) == 2)
        finally:
            transport.close()

        assert reconnected is True

    def test_waits_the_longest_wait_of_the_first_step_when_the_spread_lands_there(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(503))
        transport = streaming_transport(
            server.url, sink, logger, clock, random_fraction=random_fraction_of_the_longest_wait
        )

        try:
            transport.connect(0.05)
            clock.wait_until_asked_to_wait(times=1)
        finally:
            transport.close()

        assert clock.requested_waits == [1.999]

    def test_waits_the_second_step_after_a_second_failure_in_a_row(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(503))
        transport = streaming_transport(server.url, sink, logger, clock)
        transport.connect(0.05)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(1.0)
            clock.wait_until_asked_to_wait(times=2)
        finally:
            transport.close()

        assert clock.requested_waits == [1.0, 2.0]

    def test_logs_no_error_after_a_503(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(503))
        transport = streaming_transport(server.url, sink, logger, clock)

        try:
            transport.connect(0.05)
            clock.wait_until_asked_to_wait(times=1)
        finally:
            transport.close()

        assert logger.messages("error") == []

    def test_keeps_the_count_of_rejections_in_a_row_across_a_503(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(AnswersInTurn(answered_with(401), answered_with(503), answered_with(401)))
        transport = streaming_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            clock.wait_until_asked_to_wait(times=2)
            clock.advance(4.0)
            clock.wait_until_asked_to_wait(times=3)
        finally:
            transport.close()

        assert clock.requested_waits == [30.0, 2.0, 60.0]


_POLLING_INTERVAL = 20.0


def polling_transport(
    url: str,
    sink: Sink,
    logger: RecordingLogger,
    clock: ControlledClock,
    polling_interval: float = _POLLING_INTERVAL,
    random_fraction: Callable[[], float] = random_fraction_of_the_shortest_wait,
) -> PollingTransport:
    return PollingTransport(
        options(url, sink, logger, polling_interval=polling_interval),
        clock=clock,
        random_fraction=random_fraction,
    )


def polling_thread_count() -> int:
    return sum(thread.name == "configdirector-polling" for thread in threading.enumerate())


def answered_with_a_body_cut_short(request: http.server.BaseHTTPRequestHandler) -> None:
    request.send_response(200)
    request.send_header("Content-Type", "application/json")
    request.send_header("Content-Length", "1000")
    request.end_headers()
    request.wfile.write(b'{"kind": "full"')
    request.wfile.flush()
    request.close_connection = True


class SinkThatFailsOnTheSecondBundle(Sink):
    def __call__(self, bundle: ConfigBundle) -> None:
        super().__call__(bundle)
        if len(self.bundles) == 2:
            raise RuntimeError("the second config bundle could not be stored")


def connect_in_the_background(
    transport: PollingTransport, failures: list[ConfigDirectorConnectionError]
) -> threading.Thread:
    def connect() -> None:
        try:
            transport.connect(5.0)
        except ConfigDirectorConnectionError as failure:
            failures.append(failure)

    connecting = threading.Thread(target=connect)
    connecting.start()
    return connecting


class TestHttpClient:
    def test_reports_an_answer_cut_short_as_a_connection_error(
        self, serve: Callable[[Handler], _Server]
    ) -> None:
        server = serve(answered_with_a_body_cut_short)
        http_client = HttpClient()

        try:
            with pytest.raises(ConfigDirectorConnectionError, match="Connection failed with error"):
                http_client.post(f"{server.url}/server/polling/v1", b"{}", {}, 5.0)
        finally:
            http_client.close()


class TestAPollingTransportAfterAFailureThatIsNotARejection:
    def test_polls_again_at_its_interval_when_the_answer_to_its_first_poll_is_cut_short(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(
            AnswersInTurn(answered_with_a_body_cut_short, answered_with(200, bundle_json("greeting")))
        )
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(_POLLING_INTERVAL)
            polled_again = wait_for(lambda: len(server.requests) == 2)
        finally:
            transport.close()

        assert polled_again is True
        assert clock.requested_waits[0] == _POLLING_INTERVAL

    def test_polls_again_at_its_interval_when_storing_the_config_bundle_of_a_scheduled_poll_fails(
        self, serve: Callable[[Handler], _Server], logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(200, bundle_json("greeting")))
        transport = polling_transport(server.url, SinkThatFailsOnTheSecondBundle(), logger, clock)
        transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(_POLLING_INTERVAL)
            clock.wait_until_asked_to_wait(times=2)
        finally:
            transport.close()

        assert clock.requested_waits == [_POLLING_INTERVAL, _POLLING_INTERVAL]


class TestAPollingTransportAfterARejectedPoll:
    def test_names_the_status_the_servers_answer_and_the_next_wait_for_a_rejected_connect(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401, "Unauthorized"))
        transport = polling_transport(server.url, sink, logger, clock)

        try:
            with pytest.raises(ConfigDirectorConnectionError) as raised:
                transport.connect(5.0)
        finally:
            transport.close()

        assert str(raised.value) == (
            "Connection failed with status: 401 (Unauthorized). The client will try again in 30 seconds."
        )

    def test_carries_the_status_on_the_error_of_a_rejected_connect(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(404, "Not Found"))
        transport = polling_transport(server.url, sink, logger, clock)

        try:
            with pytest.raises(ConfigDirectorConnectionError) as raised:
                transport.connect(5.0)
        finally:
            transport.close()

        assert raised.value.status == 404

    def test_leaves_an_empty_server_answer_out_of_the_error_of_a_rejection(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = polling_transport(server.url, sink, logger, clock)

        try:
            with pytest.raises(ConfigDirectorConnectionError) as raised:
                transport.connect(5.0)
        finally:
            transport.close()

        assert (
            str(raised.value)
            == "Connection failed with status: 401. The client will try again in 30 seconds."
        )

    def test_sends_no_poll_while_the_rejection_wait_lasts(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(29.999)
            polled_again = wait_for(lambda: len(server.requests) > 1, timeout=0.2)
        finally:
            transport.close()

        assert polled_again is False

    def test_polls_again_when_the_rejection_wait_is_over(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            polled_again = wait_for(lambda: len(server.requests) == 2)
        finally:
            transport.close()

        assert polled_again is True

    def test_delivers_the_config_bundle_of_the_poll_accepted_after_a_rejection(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(AnswersInTurn(answered_with(401), answered_with(200, bundle_json("greeting"))))
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            assert wait_for(lambda: len(sink.bundles) == 1)
        finally:
            transport.close()

        assert sink.keys == [["greeting"]]

    def test_polls_on_its_interval_again_once_a_poll_is_accepted(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(AnswersInTurn(answered_with(401), answered_with(200, bundle_json("greeting"))))
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            clock.wait_until_asked_to_wait(times=2)
        finally:
            transport.close()

        assert clock.requested_waits == [30.0, _POLLING_INTERVAL]

    def test_waits_its_polling_interval_when_that_is_longer_than_the_rejection_wait(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = polling_transport(
            server.url,
            sink,
            logger,
            clock,
            polling_interval=300.0,
            random_fraction=random_fraction_of_the_longest_wait,
        )

        try:
            with pytest.raises(ConfigDirectorConnectionError):
                transport.connect(5.0)
            clock.wait_until_asked_to_wait(times=1)
        finally:
            transport.close()

        assert clock.requested_waits == [300.0]

    def test_waits_the_second_step_of_the_rejection_schedule_after_two_rejections_in_a_row(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            clock.wait_until_asked_to_wait(times=2)
        finally:
            transport.close()

        assert clock.requested_waits == [30.0, 60.0]

    def test_starts_the_rejection_schedule_over_after_an_accepted_poll(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(
            AnswersInTurn(answered_with(401), answered_with(200, bundle_json("greeting")), answered_with(401))
        )
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            clock.wait_until_asked_to_wait(times=2)
            clock.advance(_POLLING_INTERVAL)
            clock.wait_until_asked_to_wait(times=3)
        finally:
            transport.close()

        assert clock.requested_waits == [30.0, _POLLING_INTERVAL, 30.0]

    def test_keeps_the_count_of_rejections_in_a_row_across_a_failure_that_is_not_a_rejection(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(AnswersInTurn(answered_with(401), answered_with(503), answered_with(401)))
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            clock.wait_until_asked_to_wait(times=2)
            clock.advance(_POLLING_INTERVAL)
            clock.wait_until_asked_to_wait(times=3)
        finally:
            transport.close()

        assert clock.requested_waits == [30.0, _POLLING_INTERVAL, 60.0]

    def test_logs_an_error_when_a_poll_is_rejected_after_an_accepted_connect(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(
            AnswersInTurn(answered_with(200, bundle_json("greeting")), answered_with(401, "Unauthorized"))
        )
        transport = polling_transport(server.url, sink, logger, clock)
        transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(_POLLING_INTERVAL)
            clock.wait_until_asked_to_wait(times=2)
        finally:
            transport.close()

        assert logger.messages("error") == [
            "[PollingTransport] Error during polling: ConfigDirectorConnectionError('Connection failed "
            "with status: 401 (Unauthorized). The client will try again in 30 seconds.')"
        ]

    def test_logs_one_warning_naming_the_next_wait_for_a_later_rejection_of_the_run(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401, "Unauthorized"))
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            clock.wait_until_asked_to_wait(times=2)
        finally:
            transport.close()

        assert logger.messages("warning") == [
            "[PollingTransport] Connection failed with status: 401 (Unauthorized) again. "
            "The client will try again in 1 minute."
        ]

    def test_logs_no_error_for_a_later_rejection_of_the_run(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        try:
            clock.advance(30.0)
            clock.wait_until_asked_to_wait(times=2)
        finally:
            transport.close()

        assert logger.messages("error") == []

    def test_polls_at_once_when_connect_is_called_during_the_rejection_wait(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(AnswersInTurn(answered_with(401), answered_with(200, bundle_json("greeting"))))
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)

        try:
            transport.connect(5.0)
        finally:
            transport.close()

        assert len(server.requests) == 2
        assert sink.keys == [["greeting"]]

    def test_reports_a_connect_rejected_during_the_rejection_wait_in_full(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)

        try:
            with pytest.raises(ConfigDirectorConnectionError) as raised:
                transport.connect(5.0)
        finally:
            transport.close()

        assert (
            str(raised.value) == "Connection failed with status: 401. The client will try again in 1 minute."
        )

    def test_leaves_one_polling_thread_after_connect_is_called_during_the_rejection_wait(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = polling_transport(server.url, sink, logger, clock)
        threads_before = polling_thread_count()
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)

        try:
            with contextlib.suppress(ConfigDirectorConnectionError):
                transport.connect(5.0)
            polling_threads_after = polling_thread_count() - threads_before
        finally:
            transport.close()

        assert polling_threads_after == 1

    def test_sends_no_poll_after_it_is_closed_during_the_rejection_wait(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_with(401))
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        clock.wait_until_asked_to_wait(times=1)

        transport.close()
        clock.advance(60.0)

        assert wait_for(lambda: len(server.requests) > 1, timeout=0.2) is False

    def test_schedules_no_poll_when_it_is_closed_while_its_rejected_connect_is_in_flight(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_late_with(401, 0.3))
        transport = polling_transport(server.url, sink, logger, clock)
        connecting = connect_in_the_background(transport, [])
        assert wait_for(lambda: len(server.requests) == 1)

        transport.close()
        connecting.join(5.0)

        assert clock.requested_waits == []

    def test_raises_a_rejection_that_arrives_after_it_was_closed_without_naming_a_next_wait(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_late_with(401, 0.3, "Unauthorized"))
        transport = polling_transport(server.url, sink, logger, clock)
        failures: list[ConfigDirectorConnectionError] = []
        connecting = connect_in_the_background(transport, failures)
        assert wait_for(lambda: len(server.requests) == 1)

        transport.close()
        connecting.join(5.0)

        assert [str(failure) for failure in failures] == ["Connection failed with status: 401 (Unauthorized)"]

    def test_does_not_count_a_rejection_that_arrives_after_it_was_closed(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(AnswersInTurn(answered_with(401), answered_late_with(401, 0.3), answered_with(401)))
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        connecting = connect_in_the_background(transport, [])
        wait_for(lambda: len(server.requests) == 2)
        transport.close()
        connecting.join(5.0)

        try:
            with pytest.raises(ConfigDirectorConnectionError) as raised:
                transport.connect(5.0)
        finally:
            transport.close()

        assert (
            str(raised.value) == "Connection failed with status: 401. The client will try again in 1 minute."
        )

    def test_does_not_count_an_accepted_poll_that_arrives_after_it_was_closed(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(
            AnswersInTurn(
                answered_with(401), answered_late_with(200, 0.3, bundle_json("greeting")), answered_with(401)
            )
        )
        transport = polling_transport(server.url, sink, logger, clock)
        with pytest.raises(ConfigDirectorConnectionError):
            transport.connect(5.0)
        connecting = connect_in_the_background(transport, [])
        wait_for(lambda: len(server.requests) == 2)
        transport.close()
        connecting.join(5.0)

        try:
            with pytest.raises(ConfigDirectorConnectionError) as raised:
                transport.connect(5.0)
        finally:
            transport.close()

        assert (
            str(raised.value) == "Connection failed with status: 401. The client will try again in 1 minute."
        )

    def test_schedules_no_poll_when_it_is_closed_while_its_accepted_connect_is_in_flight(
        self, serve: Callable[[Handler], _Server], sink: Sink, logger: RecordingLogger, clock: ControlledClock
    ) -> None:
        server = serve(answered_late_with(200, 0.3, bundle_json("greeting")))
        transport = polling_transport(server.url, sink, logger, clock)
        connecting = connect_in_the_background(transport, [])
        assert wait_for(lambda: len(server.requests) == 1)

        transport.close()
        connecting.join(5.0)

        assert clock.requested_waits == []
