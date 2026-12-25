from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from enum import Enum, auto
from typing import TypeVar, cast

from configdirector import (
    ClientHooks,
    ClientReadyEvent,
    ConfigDirectorLogger,
    ConfigsUpdatedEvent,
    ConfigValue,
    ConnectionOptions,
    Metadata,
    TelemetryOptions,
)
from configdirector._logger import get_default_logger
from configdirector._wrappers import Wrapper, create_wrapped_client
from openfeature.evaluation_context import EvaluationContext
from openfeature.event import ProviderEventDetails
from openfeature.exception import ProviderNotReadyError
from openfeature.flag_evaluation import FlagResolutionDetails, FlagValueType
from openfeature.provider import AbstractProvider, ProviderStatus
from openfeature.provider import Metadata as ProviderMetadata
from openfeature.provider._registry import provider_registry
from openfeature.track import TrackingEventDetails, TrackingValue

from ._context import to_context
from ._resolution import to_resolution_details
from ._values import to_plain

__all__ = ["ConfigDirectorProvider"]

_NAME = "ConfigDirectorProvider"

_NO_CONFIG_IN_TIME = (
    "No config arrived from ConfigDirector within the connection timeout. Flags resolve to their "
    "in-code default values until config arrives."
)

_RECORDED_FAILURE_POLL_INTERVAL = 0.01

_ValueT = TypeVar("_ValueT", bound=ConfigValue)


def _attributes_as_details(attributes: dict[str, TrackingValue]) -> dict[str, TrackingValue] | None:
    try:
        plain_attributes: dict[str, TrackingValue] = to_plain(attributes)
    except RecursionError:
        return attributes
    return plain_attributes or None


class _Startup(Enum):
    INITIALIZING = auto()
    AWAITING_RECORDED_FAILURE = auto()
    AWAITING_CONFIG = auto()
    READY = auto()


class ConfigDirectorProvider(AbstractProvider):
    """An OpenFeature provider backed by the ConfigDirector Python server SDK.

    Register it with the OpenFeature API and read values through an OpenFeature client. The
    provider owns a ConfigDirector client: it connects when OpenFeature initializes the provider,
    and closes when OpenFeature shuts it down. Targeting rules are evaluated locally, so an
    evaluation makes no network calls.

    Example::

        from configdirector_openfeature import ConfigDirectorProvider
        from openfeature import api

        api.set_provider_and_wait(ConfigDirectorProvider("YOUR-SERVER-SDK-KEY"))

        enabled = api.get_client().get_boolean_value("new-checkout", False)

    The OpenFeature evaluation context maps onto the ConfigDirector
    :class:`~configdirector.Context`: the targeting key, or failing that an ``id`` attribute,
    becomes the context's id, ``kind`` its kind, ``name`` its name, a ``traits`` mapping its
    traits, and a boolean ``anonymous`` its anonymous flag. Without a ``kind`` attribute the
    context is a ``user``, and a ``kind`` inside ``traits`` is an ordinary trait. When the kind is
    invalid, including any kind that is not a string, the whole context is ignored: the evaluation
    still resolves successfully, to the value for no context, and the SDK logs an error. A context
    with neither a targeting key nor an ``id`` attribute skips percentage rollouts: the flag
    resolves to the default targeting rule value, with the reason ``DEFAULT``. A context that does
    not meet a config's prerequisites resolves to the config's not-met value, also with the reason
    ``DEFAULT``.

    Evaluation details carry the variation's name as the ``variant`` when the value served belongs
    to a named variation, and the value's id otherwise.

    An OpenFeature client's ``track`` reports to ConfigDirector that something happened, such as a
    completed checkout, with the next telemetry batch: the details' ``value`` as the event's value,
    their other attributes as the event's details, and the evaluation context as the context the
    event happened for. An event counts for an experiment only when its evaluation context has the
    targeting key the experiment's flag was evaluated with. Without one the event is still
    reported, and the targeting key of a context marked ``anonymous`` is not sent. A telemetry batch
    holds at most 1,000 tracked events, and events beyond that are not reported. An event whose name
    does not have 1 to 150 characters is not reported. Details with more than 20 top-level keys or
    larger than 1 KB as JSON, and a value that is not a finite number, are left out and the event is
    still reported. Each of these logs one warning per telemetry batch. ``track`` does nothing in
    offline mode.

    If no config arrives within the connection timeout, or ConfigDirector rejects the server SDK
    key, initialization fails with :class:`~openfeature.exception.ProviderNotReadyError`:
    ``set_provider_and_wait`` raises it, OpenFeature reports the ``ERROR`` status, and evaluations
    return their in-code default values with the error code ``PROVIDER_NOT_READY``. The provider
    keeps connecting, and OpenFeature reports ``READY`` once config arrives. After a rejected key it
    retries with longer waits, from about a minute up to an hour.
    To start without waiting for ConfigDirector, register the provider with ``set_provider``,
    which initializes it in the background, or catch the error.

    In offline mode, ``connection=ConnectionOptions(mode="offline")``, the provider never connects
    to ConfigDirector and needs no server SDK key. It serves the values of a JSON file or of an
    inline mapping to every evaluation, as :class:`~configdirector.ConnectionOptions` describes.

    Args:
        server_sdk_key: Your ConfigDirector server SDK key. This is a secret value — do not
            commit it to source control. Required unless ``connection.mode`` is ``"offline"``,
            where it can be left out.
        metadata: Metadata about your application. Supplying ``app_name`` and ``app_version`` is
            recommended so that they can be referenced from targeting rules.
        connection: Connection options such as mode, timeout, and polling interval.
        logger: Any object implementing :class:`~configdirector.ConfigDirectorLogger`, including
            a standard library :class:`logging.Logger`. Defaults to the standard library logger
            named ``"configdirector"``.
        log_level: A level to set on that default logger, as either a :mod:`logging` constant or
            its name. Ignored when ``logger`` is supplied.
        telemetry: Telemetry queue and flush tuning.

    Raises:
        configdirector.ConfigDirectorValidationError: If ``server_sdk_key`` is missing or empty
            outside offline mode, or if a ``connection`` or ``telemetry`` setting is invalid.
    """

    def __init__(
        self,
        server_sdk_key: str | None = None,
        *,
        metadata: Metadata | None = None,
        connection: ConnectionOptions | None = None,
        logger: ConfigDirectorLogger | None = None,
        log_level: int | str | None = None,
        telemetry: TelemetryOptions | None = None,
    ) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._startup = _Startup.INITIALIZING
        self._readiness_check: threading.Thread | None = None
        self._shut_down = threading.Event()
        self._logger = logger if logger is not None else get_default_logger(log_level)
        self._client = create_wrapped_client(
            Wrapper.OPENFEATURE_SERVER_PROVIDER,
            server_sdk_key,
            metadata=metadata,
            connection=connection,
            logger=self._logger,
            telemetry=telemetry,
            hooks=ClientHooks(
                client_ready=self._on_client_ready,
                configs_updated=self._on_configs_updated,
            ),
        )

    def get_metadata(self) -> ProviderMetadata:
        """The name this provider is registered under with OpenFeature."""
        return ProviderMetadata(name=_NAME)

    def initialize(self, evaluation_context: EvaluationContext) -> None:
        """Connects to ConfigDirector, waiting up to the configured timeout for config state.

        In offline mode, loads the offline values instead.

        Raises:
            openfeature.exception.ProviderNotReadyError: If no config arrives within the
                connection timeout, or ConfigDirector rejects the server SDK key.
            configdirector.ConfigDirectorInitializationError: If the offline values cannot be
                loaded, ``file`` and ``values`` are both given, or either is given when the
                connection mode is ``"streaming"`` or ``"polling"``.
        """
        self._client.initialize()
        with self._lock:
            if self._client.is_ready:
                self._startup = _Startup.READY
                return
            self._startup = _Startup.AWAITING_RECORDED_FAILURE
            self._readiness_check = threading.Thread(
                target=self._report_ready_once_the_failure_is_recorded,
                name="configdirector-openfeature-readiness-check",
                daemon=True,
            )
            self._readiness_check.start()
        raise ProviderNotReadyError(_NO_CONFIG_IN_TIME)

    def shutdown(self) -> None:
        """Closes the connection to ConfigDirector and flushes pending telemetry."""
        self._shut_down.set()
        with self._lock:
            readiness_check = self._readiness_check
        if readiness_check is not None:
            readiness_check.join()
        self._client.close()

    def resolve_boolean_details(
        self,
        flag_key: str,
        default_value: bool,
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[bool]:
        """Evaluates ``flag_key`` as a boolean."""
        return self._resolve(flag_key, default_value, evaluation_context)

    def resolve_string_details(
        self,
        flag_key: str,
        default_value: str,
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[str]:
        """Evaluates ``flag_key`` as a string."""
        return self._resolve(flag_key, default_value, evaluation_context)

    def resolve_integer_details(
        self,
        flag_key: str,
        default_value: int,
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[int]:
        """Evaluates ``flag_key`` as an integer."""
        return self._resolve(flag_key, default_value, evaluation_context)

    def resolve_float_details(
        self,
        flag_key: str,
        default_value: float,
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[float]:
        """Evaluates ``flag_key`` as a float."""
        return self._resolve(flag_key, float(default_value), evaluation_context)

    def resolve_object_details(
        self,
        flag_key: str,
        default_value: Sequence[FlagValueType] | Mapping[str, FlagValueType],
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[Sequence[FlagValueType] | Mapping[str, FlagValueType]]:
        """Evaluates ``flag_key`` as a JSON object or array."""
        default: dict[str, FlagValueType] | list[FlagValueType] = to_plain(default_value)
        return self._resolve(flag_key, default, evaluation_context)

    def track(
        self,
        tracking_event_name: str,
        evaluation_context: EvaluationContext | None = None,
        tracking_event_details: TrackingEventDetails | None = None,
    ) -> None:
        """Reports to ConfigDirector that something happened. Never raises."""
        details = tracking_event_details if tracking_event_details is not None else TrackingEventDetails()
        try:
            self._client.track(
                tracking_event_name,
                to_context(evaluation_context),
                value=details.value,
                details=_attributes_as_details(details.attributes),
            )
        except Exception as error:
            self._logger.warning("A tracked event was not reported because it could not be read: %r", error)

    def _resolve(
        self, flag_key: str, default_value: _ValueT, evaluation_context: EvaluationContext | None
    ) -> FlagResolutionDetails[_ValueT]:
        evaluation = self._client.evaluate(flag_key, default_value, to_context(evaluation_context))
        return cast(FlagResolutionDetails[_ValueT], to_resolution_details(evaluation))

    def _on_configs_updated(self, event: ConfigsUpdatedEvent) -> None:
        self.emit_provider_configuration_changed(
            ProviderEventDetails(flags_changed=[*event.keys, *event.removed_keys])
        )

    def _on_client_ready(self, _event: ClientReadyEvent) -> None:
        self._report_ready_if_config_arrived()

    def _report_ready_once_the_failure_is_recorded(self) -> None:
        while provider_registry.get_provider_status(self) is not ProviderStatus.ERROR:
            if self._shut_down.wait(_RECORDED_FAILURE_POLL_INTERVAL):
                return
        with self._lock:
            self._startup = _Startup.AWAITING_CONFIG
        self._report_ready_if_config_arrived()

    def _report_ready_if_config_arrived(self) -> None:
        with self._lock:
            if self._startup is not _Startup.AWAITING_CONFIG or not self._client.is_ready:
                return
            self._startup = _Startup.READY
        self.emit_provider_ready(ProviderEventDetails())
