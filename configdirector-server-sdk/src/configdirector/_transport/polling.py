from __future__ import annotations

import os
import random
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from .._bundle import parse_bundle
from .._clock import SYSTEM_CLOCK, Clock
from .._http import HttpResponse
from ..errors import ConfigDirectorConnectionError, ConfigDirectorValidationError
from .base import TransportOptions, json_body, request_headers, resolve
from .retry_of_a_failed_request import (
    AnotherFailedPoll,
    FailedPoll,
    RejectionLoggedAsAWarning,
    RejectionReportedInFull,
    is_rejection_status,
    retry_of_a_failed_poll,
    wait_in_words,
)

__all__ = ["PollingTransport"]

_PATH = "server/polling/v1"

# How long close() waits for a poll already in flight to return.
_JOIN_TIMEOUT = 5.0


class _UnusableUrlError(ConfigDirectorConnectionError):
    pass


@dataclass(frozen=True, slots=True)
class _PollAccepted:
    pass


@dataclass(frozen=True, slots=True)
class _PollRejectionReportedInFull:
    error: ConfigDirectorConnectionError
    wait_seconds: float


@dataclass(frozen=True, slots=True)
class _PollRejectionLoggedAsAWarning:
    warning: str
    wait_seconds: float


@dataclass(frozen=True, slots=True)
class _PollFailedAnotherWay:
    error: ConfigDirectorConnectionError


@dataclass(frozen=True, slots=True)
class _PollFoundTheUrlUnusable:
    error: ConfigDirectorConnectionError


@dataclass(frozen=True, slots=True)
class _PollAcceptedForAReplacedConnection:
    pass


@dataclass(frozen=True, slots=True)
class _PollFailedForAReplacedConnection:
    error: ConfigDirectorConnectionError


_PollOutcome = (
    _PollAccepted
    | _PollRejectionReportedInFull
    | _PollRejectionLoggedAsAWarning
    | _PollFailedAnotherWay
    | _PollFoundTheUrlUnusable
    | _PollAcceptedForAReplacedConnection
    | _PollFailedForAReplacedConnection
)


class PollingTransport:
    def __init__(
        self,
        options: TransportOptions,
        clock: Clock = SYSTEM_CLOCK,
        random_fraction: Callable[[], float] = random.random,
    ) -> None:
        self._options = options
        self._logger = options.logger
        self._headers = request_headers(options.sdk_identity)
        self._url = resolve(options.base_url, _PATH)
        self._interval = max(options.polling_interval, 0.0)
        self._clock = clock
        self._random_fraction = random_fraction
        self._last_update_timestamp: str | None = None
        self._session_id = str(uuid.uuid4())
        self._url_proved_unusable = False
        self._connection_number = 0
        self._rejections_in_a_row = 0
        self._next_poll_after = self._interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def connect(self, timeout: float) -> None:
        self._poll_timeout = timeout
        if self._has_the_url_proved_unusable():
            self._logger.warning(
                "[PollingTransport] There was a prior unrecoverable error. Ignoring attempt to reconnect."
            )
            return

        connection_number = self._begin_connection()
        self._poll_then_schedule(connection_number, timeout, application_asked_for_the_poll=True)

    @property
    def is_connected(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def session_id(self) -> str:
        return self._session_id

    def close(self) -> None:
        with self._lock:
            thread, self._thread = self._thread, None
            self._connection_number += 1
            stop = self._stop
        stop.set()
        # Joining from the polling thread itself would deadlock.
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=_JOIN_TIMEOUT)

    def restart_in_forked_process(self) -> None:
        polled_in_the_parent_process = self._thread is not None
        self._lock = threading.Lock()
        if not polled_in_the_parent_process:
            return
        self._logger.debug("Restarting the connection in forked process %d", os.getpid())
        self._session_id = str(uuid.uuid4())
        self._stop = threading.Event()
        self._thread = None
        self._poll_again_after(self._connection_number, self._poll_timeout, wait_seconds=0.0)

    # -- polling loop -----------------------------------------------------------------------

    def _begin_connection(self) -> int:
        self.close()
        with self._lock:
            self._stop = threading.Event()
            return self._connection_number

    def _poll_then_schedule(
        self, connection_number: int, timeout: float, application_asked_for_the_poll: bool
    ) -> None:
        match self._outcome_of_polling(connection_number, timeout, application_asked_for_the_poll):
            case _PollAccepted():
                self._poll_again_after(connection_number, timeout, wait_seconds=self._interval)
            case _PollRejectionReportedInFull(error=error, wait_seconds=wait_seconds):
                self._poll_again_after(connection_number, timeout, wait_seconds=wait_seconds)
                raise error
            case _PollRejectionLoggedAsAWarning(warning=warning, wait_seconds=wait_seconds):
                self._poll_again_after(connection_number, timeout, wait_seconds=wait_seconds)
                self._logger.warning("[PollingTransport] %s", warning)
            case _PollFailedAnotherWay(error=error):
                self._poll_again_after(connection_number, timeout, wait_seconds=self._interval)
                raise error
            case _PollFoundTheUrlUnusable(error=error):
                self._stop_polling_for_good()
                raise error
            case _PollAcceptedForAReplacedConnection():
                return
            case _PollFailedForAReplacedConnection(error=error):
                raise error

    def _poll_again_after(self, connection_number: int, timeout: float, wait_seconds: float) -> None:
        if self._interval <= 0:
            return
        with self._lock:
            if not self._is_current_connection(connection_number):
                return
            self._next_poll_after = wait_seconds
            if self._thread is not None:
                return
            self._thread = threading.Thread(
                target=self._poll_on_schedule,
                args=(connection_number, self._stop, timeout),
                name="configdirector-polling",
                daemon=True,
            )
            self._thread.start()

    def _poll_on_schedule(self, connection_number: int, stop: threading.Event, timeout: float) -> None:
        while not self._clock.stopped_within(stop, self._wait_before_the_next_poll()):
            try:
                self._poll_then_schedule(connection_number, timeout, application_asked_for_the_poll=False)
            except ConfigDirectorConnectionError as error:
                self._logger.error("[PollingTransport] Error during polling: %r", error)

    def _wait_before_the_next_poll(self) -> float:
        with self._lock:
            return self._next_poll_after

    def _is_current_connection(self, connection_number: int) -> bool:
        return connection_number == self._connection_number

    def _outcome_of_polling(
        self, connection_number: int, timeout: float, application_asked_for_the_poll: bool
    ) -> _PollOutcome:
        try:
            self._fetch(timeout)
        except _UnusableUrlError as unusable:
            return _PollFoundTheUrlUnusable(error=ConfigDirectorConnectionError(f"{unusable}"))
        except Exception as failure:
            return self._outcome_of_a_failed_poll(
                connection_number, _connection_error_of(failure), application_asked_for_the_poll
            )

        with self._lock:
            if not self._is_current_connection(connection_number):
                return _PollAcceptedForAReplacedConnection()
            self._rejections_in_a_row = 0
            return _PollAccepted()

    def _outcome_of_a_failed_poll(
        self,
        connection_number: int,
        failure: ConfigDirectorConnectionError,
        application_asked_for_the_poll: bool,
    ) -> _PollOutcome:
        with self._lock:
            if not self._is_current_connection(connection_number):
                return _PollFailedForAReplacedConnection(error=failure)
            retry = retry_of_a_failed_poll(
                FailedPoll(
                    poll_rejected=is_rejection_status(failure.status),
                    rejections_in_a_row_before=self._rejections_in_a_row,
                    application_asked_for_the_poll=application_asked_for_the_poll,
                    random_fraction=self._random_fraction(),
                    polling_interval_seconds=self._interval,
                )
            )
            self._rejections_in_a_row = retry.rejections_in_a_row

        match retry:
            case RejectionReportedInFull(wait_seconds=wait_seconds):
                return _PollRejectionReportedInFull(
                    error=ConfigDirectorConnectionError(
                        f"{failure}. The client will try again in {wait_in_words(wait_seconds)}.",
                        failure.status,
                    ),
                    wait_seconds=wait_seconds,
                )
            case RejectionLoggedAsAWarning(wait_seconds=wait_seconds):
                return _PollRejectionLoggedAsAWarning(
                    warning=f"{failure} again. The client will try again in {wait_in_words(wait_seconds)}.",
                    wait_seconds=wait_seconds,
                )
            case AnotherFailedPoll():
                return _PollFailedAnotherWay(error=failure)

    def _fetch(self, timeout: float) -> None:
        response = self._post(timeout)
        if not response.ok:
            if is_rejection_status(response.status):
                server_answer = response.body.strip()
                answer_in_words = f" ({server_answer})" if server_answer else ""
                raise ConfigDirectorConnectionError(
                    f"Connection failed with status: {response.status}{answer_in_words}", response.status
                )
            raise ConfigDirectorConnectionError(
                f"Connection failed with status: {response.status}", response.status
            )

        # 204 means the server has nothing newer than the timestamp that was sent.
        if response.status != 200:
            return

        try:
            bundle = parse_bundle(response.body, self._logger)
        except ValueError as error:
            raise ConfigDirectorConnectionError(
                f"Failed to parse the response from the server: {error}"
            ) from error

        if bundle.timestamp is not None:
            with self._lock:
                self._last_update_timestamp = bundle.timestamp
        self._options.on_bundle(bundle)

    def _post(self, timeout: float) -> HttpResponse:
        with self._lock:
            last_update_timestamp = self._last_update_timestamp
        body = json_body(
            {
                "serverSdkKey": self._options.server_sdk_key,
                "metaContext": self._options.meta_context,
                "lastUpdateTimestamp": last_update_timestamp,
                "sessionId": self._session_id,
            }
        )
        try:
            # Network-level failures — refused, unresolved, timed out — arrive as
            # ConfigDirectorConnectionError and are left to propagate: all are worth retrying.
            return self._options.http.post(self._url, body, self._headers, timeout)
        except ConfigDirectorValidationError as error:
            raise _UnusableUrlError(
                f"Connection failed with an unusable URL '{self._url}': {error}. "
                f"This is an unrecoverable error, retry attempts will be ignored."
            ) from error

    def _has_the_url_proved_unusable(self) -> bool:
        with self._lock:
            return self._url_proved_unusable

    def _stop_polling_for_good(self) -> None:
        with self._lock:
            self._url_proved_unusable = True
        # Deliberately outside the lock: close() takes it too, and this Lock is not reentrant.
        self.close()


def _connection_error_of(failure: Exception) -> ConfigDirectorConnectionError:
    if isinstance(failure, ConfigDirectorConnectionError):
        return failure
    return ConfigDirectorConnectionError(f"Connection failed with error: {failure}.")
