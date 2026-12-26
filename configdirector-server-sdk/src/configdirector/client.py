"""The ConfigDirector client."""

from __future__ import annotations

import os
import threading
import time
import weakref
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
from types import TracebackType
from typing import Any, Literal, cast, overload

from ._bundle import ConfigBundle
from ._connection_plan import Connect, LiveConnectionMode, StayOffline, plan_connection
from ._context_kind import is_valid_kind, kind_sample
from ._evaluation import (
    ConditionalRule,
    Config,
    ConfigEvaluator,
    ConfigsById,
    EvaluationContext,
    SegmentCondition,
    Segments,
)
from ._http import HttpClient
from ._logger import get_default_logger
from ._telemetry import (
    KIND_SAMPLE_LIMIT,
    MAX_EVENT_QUEUE_LIMIT,
    MIN_EVENT_QUEUE_LIMIT,
    DiscardingTelemetry,
    InvalidContextRecording,
    TelemetryCollector,
    TelemetryCollectorOptions,
    TelemetryProtocol,
    admit_tracked_event,
    value_id_for,
)
from ._transport import (
    DEFAULT_POLLING_INTERVAL,
    MIN_POLLING_INTERVAL,
    OfflineTransport,
    Transport,
    TransportOptions,
    create_transport,
)
from ._validation import validate_config_key
from ._value_parser import parse_config_value
from ._version import SERVER_SDK_IDENTITY, SdkIdentity
from .errors import ConfigDirectorTypeError, ConfigDirectorValidationError
from .types import (
    ClientEvent,
    ClientHooks,
    ClientReadyEvent,
    ConfigDirectorClient,
    ConfigDirectorLogger,
    ConfigEvaluatedEvent,
    ConfigEvaluation,
    ConfigState,
    ConfigsUpdatedEvent,
    ConfigValue,
    ConfigValueT,
    ConnectionOptions,
    Context,
    EvaluationReason,
    Metadata,
    Subscription,
    TelemetryOptions,
    TrackedEventDetails,
    WatchHandler,
)

__all__ = ["create_client"]

_EVENT_NAMES: frozenset[str] = frozenset({"client_ready", "configs_updated", "config_evaluated"})

_VALID_VALUE_TYPES: tuple[type, ...] = (str, int, float, bool, dict, list)


@dataclass(slots=True, eq=False)  # identity comparison: two identical watches stay distinct
class _Watcher:
    handler: WatchHandler[Any]
    default: ConfigValue
    context: Context | None


class _ConfigDirectorClient(ConfigDirectorClient):
    """The implementation of :class:`~configdirector.types.ConfigDirectorClient`.

    Private, and built through :func:`create_client`. The public interface it satisfies is what
    applications annotate against, and is where the behaviour of each method is documented; the
    docstrings are inherited from it, so they are not repeated here.

    Args:
        server_sdk_key: Your ConfigDirector server SDK key. This is a secret value — do not
            commit it to source control. Required unless ``connection.mode`` is ``"offline"``,
            where it can be left out.
        metadata: Metadata about your application. Supplying ``app_name`` and ``app_version`` is
            recommended so that they can be referenced from targeting rules.
        connection: Connection options such as mode, timeout, and polling interval.
        logger: Any object implementing :class:`~configdirector.types.ConfigDirectorLogger`,
            including a standard library :class:`logging.Logger`. Defaults to the standard
            library logger named ``"configdirector"``, which your application configures like
            any other logger.
        log_level: A level to set on that default logger, as either a :mod:`logging` constant
            or its name. A convenience for applications that do not otherwise configure
            logging; when omitted, the SDK sets no level and the usual ``logging`` rules apply.
            Ignored when ``logger`` is supplied.
        telemetry: Telemetry queue and flush tuning.
        hooks: Event handlers to attach before the client can emit any event.
        transport_factory: Builds the transport from its options. Defaults to the transport of
            ``connection.mode``.
        telemetry_factory: Builds the telemetry collector from its options. Defaults to the
            collector that reports evaluations to ConfigDirector.

    Raises:
        ConfigDirectorValidationError: If ``connection.mode`` is not a known mode, if
            ``server_sdk_key`` is missing or empty outside offline mode, if ``connection.url`` is
            not a valid URL outside offline mode, or if a ``telemetry`` setting is out of range.
    """

    def __init__(
        self,
        server_sdk_key: str | None,
        *,
        metadata: Metadata | None = None,
        connection: ConnectionOptions | None = None,
        logger: ConfigDirectorLogger | None = None,
        log_level: int | str | None = None,
        telemetry: TelemetryOptions | None = None,
        hooks: ClientHooks | None = None,
        sdk_identity: SdkIdentity = SERVER_SDK_IDENTITY,
        transport_factory: Callable[[TransportOptions], Transport] | None = None,
        telemetry_factory: Callable[[TelemetryCollectorOptions], TelemetryProtocol] | None = None,
    ) -> None:
        self._logger = logger if logger is not None else get_default_logger(log_level)
        self._connection = connection if connection is not None else ConnectionOptions()
        self._plan = plan_connection(server_sdk_key, self._connection)
        self._sdk_identity = sdk_identity
        self._metadata = metadata if metadata is not None else Metadata()
        self._telemetry_options = _validated_telemetry(
            telemetry if telemetry is not None else TelemetryOptions()
        )

        # One pool for every request/response call this client makes — polling and telemetry
        # both. Owned here so that close() releases the connections it opened, rather than
        # leaving them in a pool shared by every client in the process.
        self._http = HttpClient()
        self._lock = threading.RLock()
        self._ready = False
        self._closed = False
        self._configs: dict[str, Config] | None = None
        self._configs_by_id: ConfigsById = {}
        self._segments: Segments = {}
        self._watchers: dict[str, list[_Watcher]] = {}
        self._event_handlers: dict[str, list[Callable[[Any], None]]] = {name: [] for name in _EVENT_NAMES}
        self._ready_event = threading.Event()
        self._evaluator = ConfigEvaluator(self._logger)
        meta_context = _meta_context(self._metadata, self._sdk_identity)
        self._transport = self._build_transport(transport_factory, meta_context)

        if hooks is not None:
            for event, handler in (
                ("client_ready", hooks.client_ready),
                ("configs_updated", hooks.configs_updated),
                ("config_evaluated", hooks.config_evaluated),
            ):
                if handler is not None:
                    self.on(event, handler)  # type: ignore[call-overload]

        # Built last, and deliberately so: it starts a background flush thread, which would
        # outlive the client if anything above this line raised.
        self._telemetry: TelemetryProtocol = self._build_telemetry(telemetry_factory, meta_context)
        _UNCLOSED_CLIENTS.add(self)

    def _build_transport(
        self,
        transport_factory: Callable[[TransportOptions], Transport] | None,
        meta_context: Mapping[str, str],
    ) -> Transport:
        match self._plan:
            case StayOffline(source=source):
                return OfflineTransport(source, self._on_bundle)
            case Connect() as plan:
                build_transport = (
                    transport_factory
                    if transport_factory is not None
                    else partial(create_transport, plan.mode)
                )
                return build_transport(
                    TransportOptions(
                        server_sdk_key=plan.server_sdk_key,
                        base_url=plan.base_url,
                        meta_context=meta_context,
                        sdk_identity=self._sdk_identity,
                        logger=self._logger,
                        on_bundle=self._on_bundle,
                        http=self._http,
                        polling_interval=_resolve_polling_interval(
                            plan.mode, self._connection.polling_interval, self._logger
                        ),
                    ),
                )

    def _build_telemetry(
        self,
        telemetry_factory: Callable[[TelemetryCollectorOptions], TelemetryProtocol] | None,
        meta_context: Mapping[str, str],
    ) -> TelemetryProtocol:
        match self._plan:
            case StayOffline():
                return DiscardingTelemetry()
            case Connect() as plan:
                build_telemetry = telemetry_factory if telemetry_factory is not None else TelemetryCollector
                return build_telemetry(
                    TelemetryCollectorOptions(
                        server_sdk_key=plan.server_sdk_key,
                        base_url=plan.base_url,
                        meta_context=meta_context,
                        sdk_identity=self._sdk_identity,
                        logger=self._logger,
                        http=self._http,
                        event_queue_limit=self._telemetry_options.event_queue_limit,
                        flush_interval=self._telemetry_options.flush_interval,
                    )
                )

    # -- lifecycle --------------------------------------------------------------------

    def initialize(self, timeout: float | None = None) -> None:
        match self._plan:
            case StayOffline():
                self._raise_if_closed()
                self._logger.debug("Initializing in 'offline' mode")
                self._transport.connect(self._connection.timeout)
            case Connect() as plan:
                self._connect_and_wait(plan, timeout)

    def _connect_and_wait(self, plan: Connect, timeout: float | None) -> None:
        effective_timeout = timeout if timeout is not None else self._connection.timeout
        if effective_timeout <= 0:
            raise ConfigDirectorValidationError(
                f"Invalid timeout '{effective_timeout}'. The timeout must be a positive number of seconds."
            )

        self._raise_if_closed()
        self._logger.debug(
            "Initializing in %r mode against %s with a %ss timeout",
            plan.mode,
            plan.base_url,
            effective_timeout,
        )

        started = time.monotonic()
        try:
            self._transport.connect(effective_timeout)
        except Exception as error:
            self._logger.error("An error occurred during initialization: %r", error)
            return

        remaining = effective_timeout - (time.monotonic() - started)
        if remaining > 0:
            self._ready_event.wait(remaining)

        if not self.is_ready:
            details = (
                "The client will continue to retry. "
                "Configs will return the default value until the connection succeeds."
                if plan.mode == "streaming"
                else "Since the client was configured without streaming, configs may not update "
                "and will always return the default value."
            )
            self._logger.warning(
                "Timed out waiting for initialization after %ss. %s", effective_timeout, details
            )

    @property
    def is_ready(self) -> bool:
        with self._lock:
            return self._ready

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._ready = False
            self._watchers.clear()
            for handlers in self._event_handlers.values():
                handlers.clear()

        _UNCLOSED_CLIENTS.discard(self)
        self._ready_event.set()  # release anyone still blocked in initialize()
        self._transport.close()
        self._telemetry.close()  # reports whatever was evaluated since the last flush
        # Last: the final telemetry report above is the client's last request, and it needs the
        # pool still open to send it.
        self._http.close()
        self._logger.debug("close() has been called, the client is now closed")

    # -- config state -----------------------------------------------------------------------

    def _on_bundle(self, bundle: ConfigBundle) -> None:
        removed_keys: list[str] = []
        with self._lock:
            if self._closed:
                return
            previous = self._configs
            if previous is None or bundle.kind == "full":
                configs = dict(bundle.configs)
                if previous is not None:
                    for key in bundle.unreadable_keys:
                        if key in previous:
                            configs[key] = previous[key]
                    removed_keys = sorted(key for key in previous if key not in configs)
                self._configs = configs
                self._segments = dict(bundle.segments)
            else:
                configs = {**previous, **bundle.configs}
                self._configs = configs
                self._segments = {**self._segments, **bundle.segments}
            self._configs_by_id = _newest_configs_by_id(self._configs_by_id, configs, bundle.configs)
            segments = self._segments
            configs_by_id = self._configs_by_id
            keys_using_updated_segments = {
                key for key, definition in configs.items() if _uses_any_segment(definition, bundle.segments)
            }
            updated_keys = _with_dependent_config_keys(
                set(bundle.configs) | keys_using_updated_segments, configs, previous or {}
            )

            first_bundle = not self._ready
            self._ready = True
            # Snapshotted under the lock so that user callbacks, which run outside it, cannot
            # observe the watcher list being edited from under them.
            watchers = {
                key: list(entries)
                for key, entries in self._watchers.items()
                if entries and (key in updated_keys or key in removed_keys)
            }
            definitions = {key: configs.get(key) for key in watchers}

        keys = sorted(updated_keys)
        self._logger.debug(
            "Config state updated from the server with %d key(s): %r, %d removed: %r",
            len(keys),
            keys,
            len(removed_keys),
            removed_keys,
        )
        self._emit("configs_updated", ConfigsUpdatedEvent(keys=keys, removed_keys=removed_keys))
        self._notify_watchers(watchers, definitions, segments, configs_by_id)

        if first_bundle:
            self._ready_event.set()
            self._emit("client_ready", ClientReadyEvent())
            self._logger.debug("Received the initial payload from the server, the client is ready")

    def _notify_watchers(
        self,
        watchers: dict[str, list[_Watcher]],
        definitions: dict[str, Config | None],
        segments: Segments,
        configs_by_id: ConfigsById,
    ) -> None:
        for config_key, entries in watchers.items():
            definition = definitions[config_key]
            for watcher in entries:
                try:
                    evaluation = self._evaluate_definition(
                        config_key, definition, watcher.default, watcher.context, segments, configs_by_id
                    )
                    watcher.handler(evaluation.value)
                except Exception as error:
                    # One faulty watcher must not cost the others their update, and it must not
                    # take down the transport thread this runs on.
                    self._logger.error("A watcher for %r raised an exception: %r", config_key, error)

    def __enter__(self) -> ConfigDirectorClient:
        if not self.is_ready:
            self.initialize()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    # -- evaluation -------------------------------------------------------------------

    def get_value(
        self,
        config_key: str,
        default: ConfigValueT,
        context: Context | None = None,
    ) -> ConfigValueT:
        return cast(ConfigValueT, self.evaluate(config_key, default, context).value)

    def evaluate(
        self,
        config_key: str,
        default: ConfigValue,
        context: Context | None = None,
    ) -> ConfigEvaluation:
        validate_config_key(config_key)
        _validate_default(default)

        with self._lock:
            definition = self._configs.get(config_key) if self._configs is not None else None
            segments = self._segments
            configs_by_id = self._configs_by_id

        return self._evaluate_definition(config_key, definition, default, context, segments, configs_by_id)

    def _evaluate_definition(
        self,
        config_key: str,
        definition: Config | None,
        default: ConfigValue,
        supplied_context: Context | None,
        segments: Segments,
        configs_by_id: ConfigsById,
    ) -> ConfigEvaluation:
        context = self._context_to_evaluate(supplied_context)
        if definition is None:
            reason: EvaluationReason = "config-state-missing" if self.is_ready else "client-not-ready"
            self._logger.debug(
                "No config state found for %r, returning default value %r", config_key, default
            )
            value_id: str | None = value_id_for(default)
            self._telemetry.record_evaluation(
                key=config_key,
                default=default,
                value=default,
                used_default=True,
                reason=reason,
                context=context,
                value_id=value_id,
            )
            in_code_default_evaluation = ConfigEvaluation(
                key=config_key,
                value=default,
                is_default=True,
                reason=reason,
                value_id=value_id,
                context=context,
            )
            self._emit("config_evaluated", ConfigEvaluatedEvent(evaluation=in_code_default_evaluation))
            return in_code_default_evaluation

        served_config = self._evaluator.evaluate_with_reason(
            definition, EvaluationContext(context=context, metadata=self._metadata), segments, configs_by_id
        )
        result = parse_config_value(served_config.state, default)
        reason = result.reason if result.used_default else served_config.reason
        value_id = result.value_id or value_id_for(result.value, served_config.state.type)
        self._logger.debug("Evaluated %r to %r", config_key, result.value)
        self._telemetry.record_evaluation(
            key=config_key,
            default=default,
            value=result.value,
            used_default=result.used_default,
            reason=reason,
            context=context,
            config_type=served_config.state.type,
            value_id=value_id,
            variation_id=result.variation.id if result.variation is not None else None,
            rule_id=result.rule_id,
            share_id=result.share_id,
        )
        evaluation = ConfigEvaluation(
            key=config_key,
            value=result.value,
            is_default=result.used_default,
            reason=reason,
            value_id=value_id,
            context=context,
            variation=result.variation,
        )
        self._emit("config_evaluated", ConfigEvaluatedEvent(evaluation=evaluation))
        return evaluation

    def _context_to_evaluate(self, supplied_context: Context | None) -> Context | None:
        if supplied_context is None or supplied_context.kind is None or is_valid_kind(supplied_context.kind):
            return supplied_context
        sample = kind_sample(supplied_context.kind)
        self._log_invalid_context(self._telemetry.record_invalid_context(sample), sample)
        return None

    def _log_invalid_context(self, recording: InvalidContextRecording, sample: str) -> None:
        match recording:
            case "new-kind-sample":
                self._logger.error(
                    "Ignored a context with the invalid kind '%s' and evaluated as if no context was "
                    "supplied. A context kind has 1 to 64 characters, using only lowercase letters, "
                    "digits, '-' and '_'.",
                    sample,
                )
            case "first-beyond-sample-limit":
                self._logger.error(
                    "Ignored a context with another invalid kind and evaluated as if no context was "
                    "supplied. %d different invalid kinds were logged recently, so further invalid "
                    "kinds are not logged individually.",
                    KIND_SAMPLE_LIMIT,
                )
            case "known-kind-sample" | "beyond-sample-limit":
                pass

    def get_all_configs(
        self,
        context: Context | None = None,
        config_keys: Sequence[str] | None = None,
    ) -> dict[str, ConfigState]:
        context_to_evaluate = self._context_to_evaluate(context)
        with self._lock:
            if not self._ready or self._configs is None:
                return {}
            if config_keys is None:
                definitions = dict(self._configs)
            else:
                requested = set(config_keys)
                definitions = {key: config for key, config in self._configs.items() if key in requested}
            segments = self._segments
            configs_by_id = self._configs_by_id

        evaluation_context = EvaluationContext(context=context_to_evaluate, metadata=self._metadata)
        return {
            key: self._evaluator.evaluate(config, evaluation_context, segments, configs_by_id)
            for key, config in definitions.items()
        }

    def track(
        self,
        event_name: str,
        context: Context | None = None,
        *,
        value: int | float | Decimal | None = None,
        details: TrackedEventDetails | None = None,
    ) -> None:
        if self.closed:
            return

        match self._plan:
            case StayOffline():
                return
            case Connect():
                try:
                    self._telemetry.record_tracked_event(
                        admit_tracked_event(
                            name=event_name,
                            context=self._context_to_evaluate(context),
                            value=value,
                            details=details,
                            happened_at=datetime.now(timezone.utc),
                        )
                    )
                except Exception as error:
                    self._logger.warning(
                        "A tracked event was not reported because it could not be read: %r", error
                    )

    # -- watching ---------------------------------------------------------------------

    def watch(
        self,
        config_key: str,
        default: ConfigValueT,
        callback: WatchHandler[ConfigValueT],
        context: Context | None = None,
    ) -> Subscription:
        validate_config_key(config_key)
        _validate_default(default)
        if not callable(callback):
            raise ConfigDirectorTypeError(
                "Invalid callback. The watch callback must be a callable accepting the new value."
            )

        watcher = _Watcher(handler=callback, default=default, context=context)
        with self._lock:
            self._watchers.setdefault(config_key, []).append(watcher)

        return Subscription(lambda: self._remove_watcher(config_key, watcher))

    def unwatch(self, config_key: str, callback: WatchHandler[Any] | None = None) -> None:
        with self._lock:
            watchers = self._watchers.get(config_key)
            if not watchers:
                return

            if callback is None:
                watchers.clear()
                return

            for index, watcher in enumerate(watchers):
                if watcher.handler == callback:
                    del watchers[index]
                    return

    def unwatch_all(self) -> None:
        with self._lock:
            self._watchers.clear()

    def _remove_watcher(self, config_key: str, watcher: _Watcher) -> None:
        with self._lock:
            watchers = self._watchers.get(config_key)
            if watchers is not None and watcher in watchers:
                watchers.remove(watcher)

    # -- events -----------------------------------------------------------------------

    @overload
    def on(
        self, event: Literal["client_ready"], handler: Callable[[ClientReadyEvent], None]
    ) -> Subscription: ...

    @overload
    def on(
        self, event: Literal["configs_updated"], handler: Callable[[ConfigsUpdatedEvent], None]
    ) -> Subscription: ...

    @overload
    def on(
        self, event: Literal["config_evaluated"], handler: Callable[[ConfigEvaluatedEvent], None]
    ) -> Subscription: ...

    def on(self, event: ClientEvent, handler: Callable[[Any], None]) -> Subscription:
        _validate_event_name(event)
        if not callable(handler):
            raise ConfigDirectorTypeError(
                f"Invalid handler for event '{event}'. Event handlers must be callable."
            )
        with self._lock:
            self._event_handlers[event].append(handler)

        return Subscription(lambda: self._remove_handler(event, handler))

    def _remove_handler(self, event: ClientEvent, handler: Callable[[Any], None]) -> None:
        with self._lock:
            handlers = self._event_handlers[event]
            if handler in handlers:
                handlers.remove(handler)

    @overload
    def off(
        self, event: Literal["client_ready"], handler: Callable[[ClientReadyEvent], None] | None = None
    ) -> None: ...

    @overload
    def off(
        self,
        event: Literal["configs_updated"],
        handler: Callable[[ConfigsUpdatedEvent], None] | None = None,
    ) -> None: ...

    @overload
    def off(
        self,
        event: Literal["config_evaluated"],
        handler: Callable[[ConfigEvaluatedEvent], None] | None = None,
    ) -> None: ...

    def off(self, event: ClientEvent, handler: Callable[[Any], None] | None = None) -> None:
        _validate_event_name(event)
        with self._lock:
            handlers = self._event_handlers[event]
            if handler is None:
                handlers.clear()
            elif handler in handlers:
                handlers.remove(handler)

    def _emit(self, event: ClientEvent, payload: Any) -> None:
        with self._lock:
            handlers = list(self._event_handlers[event])

        for handler in handlers:
            try:
                handler(payload)
            except Exception as error:  # a faulty handler must not break the caller
                self._logger.error("A handler for event %r raised an exception: %r", event, error)

    def _raise_if_closed(self) -> None:
        if self.closed:
            raise ConfigDirectorValidationError(
                "This client has been closed and can no longer be used. Create a new one instead."
            )

    def _restart_in_forked_process(self) -> None:
        self._lock = threading.RLock()
        self._ready_event = threading.Event()
        if self._ready or self._closed:
            self._ready_event.set()
        if self._closed:
            return

        self._http.leave_connections_to_the_parent_process()
        try:
            self._telemetry.restart_in_forked_process()
        except Exception as error:
            self._logger.error("Failed to restart telemetry in forked process %d: %r", os.getpid(), error)
        try:
            self._transport.restart_in_forked_process()
        except Exception as error:
            self._logger.error(
                "Failed to restart the connection in forked process %d: %r", os.getpid(), error
            )


_UNCLOSED_CLIENTS: weakref.WeakSet[_ConfigDirectorClient] = weakref.WeakSet()


def _restart_unclosed_clients_in_forked_process() -> None:
    for client in list(_UNCLOSED_CLIENTS):
        client._restart_in_forked_process()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_restart_unclosed_clients_in_forked_process)


def create_client(
    server_sdk_key: str | None = None,
    *,
    metadata: Metadata | None = None,
    connection: ConnectionOptions | None = None,
    logger: ConfigDirectorLogger | None = None,
    log_level: int | str | None = None,
    telemetry: TelemetryOptions | None = None,
    hooks: ClientHooks | None = None,
) -> ConfigDirectorClient:
    """Create an uninitialized :class:`~configdirector.types.ConfigDirectorClient`.

    The only supported way to build a client — the returned type is an interface, so it cannot
    be instantiated. See :class:`~configdirector.types.ConfigDirectorClient` for what a client
    does, and the arguments below for how to configure one.

    Args:
        server_sdk_key: Your ConfigDirector server SDK key. This is a secret value — do not
            commit it to source control. Required unless ``connection.mode`` is ``"offline"``,
            where it can be left out.
        metadata: Metadata about your application. Supplying ``app_name`` and ``app_version`` is
            recommended so that they can be referenced from targeting rules.
        connection: Connection options such as mode, timeout, and polling interval.
        logger: Any object implementing :class:`~configdirector.types.ConfigDirectorLogger`,
            including a standard library :class:`logging.Logger`. Defaults to the standard
            library logger named ``"configdirector"``, which your application configures like
            any other logger.
        log_level: A level to set on that default logger, as either a :mod:`logging` constant
            or its name. A convenience for applications that do not otherwise configure
            logging; when omitted, the SDK sets no level and the usual ``logging`` rules apply.
            Ignored when ``logger`` is supplied.
        telemetry: Telemetry queue and flush tuning.
        hooks: Event handlers to attach before the client can emit any event.

    Raises:
        ConfigDirectorValidationError: If ``connection.mode`` is not a known mode, if
            ``server_sdk_key`` is missing or empty outside offline mode, if ``connection.url`` is
            not a valid URL outside offline mode, or if a ``telemetry`` setting is out of range.
    """
    return _ConfigDirectorClient(
        server_sdk_key,
        metadata=metadata,
        connection=connection,
        logger=logger,
        log_level=log_level,
        telemetry=telemetry,
        hooks=hooks,
    )


def _meta_context(metadata: Metadata, sdk_identity: SdkIdentity) -> dict[str, str]:
    # The wire format is camelCase, and the server treats every field but the SDK identity as
    # optional, so absent metadata is left out rather than sent as null.
    context = {"sdkName": sdk_identity.sdk_name, "sdkVersion": sdk_identity.sdk_version}
    if metadata.app_name is not None:
        context["appName"] = metadata.app_name
    if metadata.app_version is not None:
        context["appVersion"] = metadata.app_version
    return context


def _uses_any_segment(definition: Config, segments: Segments) -> bool:
    return any(
        isinstance(condition, SegmentCondition) and condition.segment_id in segments
        for rule in definition.target.rules
        if isinstance(rule, ConditionalRule)
        for condition in rule.conditions
    )


def _has_prerequisite_on_any_config(definition: Config, config_ids: set[str]) -> bool:
    return any(prerequisite.config_id in config_ids for prerequisite in definition.target.prerequisites)


def _newest_configs_by_id(
    previous_configs_by_id: ConfigsById,
    held_configs: Mapping[str, Config],
    received_configs: Mapping[str, Config],
) -> ConfigsById:
    held_config_ids = {definition.id for definition in held_configs.values()}
    still_held_configs_by_id = {
        config_id: definition
        for config_id, definition in previous_configs_by_id.items()
        if config_id in held_config_ids
    }
    received_configs_by_id = {definition.id: definition for definition in received_configs.values()}
    return {**still_held_configs_by_id, **received_configs_by_id}


def _with_dependent_config_keys(
    updated_keys: set[str], configs: Mapping[str, Config], previous_configs: Mapping[str, Config]
) -> set[str]:
    listed_keys = set(updated_keys)
    updated_config_ids = {definition.id for key, definition in configs.items() if key in updated_keys}
    replaced_and_removed_config_ids = {
        definition.id
        for key, definition in previous_configs.items()
        if key in updated_keys or key not in configs
    }
    newly_listed_config_ids = updated_config_ids | replaced_and_removed_config_ids
    while newly_listed_config_ids:
        dependent_keys = {
            key
            for key, definition in configs.items()
            if key not in listed_keys and _has_prerequisite_on_any_config(definition, newly_listed_config_ids)
        }
        listed_keys |= dependent_keys
        newly_listed_config_ids = {configs[key].id for key in dependent_keys}
    return listed_keys


def _validate_default(default: ConfigValue) -> None:
    if default is None:
        raise ConfigDirectorTypeError(
            "Invalid default value. The default value for a config must not be None."
        )

    if not isinstance(default, _VALID_VALUE_TYPES):
        raise ConfigDirectorTypeError(
            f"Invalid default value of type '{type(default).__name__}'. The default value for a "
            f"config must be a str, int, float, bool, dict, or list."
        )


def _validate_event_name(event: str) -> None:
    if event not in _EVENT_NAMES:
        raise ConfigDirectorValidationError(
            f"Unknown event '{event}'. Expected one of: {', '.join(sorted(_EVENT_NAMES))}."
        )


def _validated_telemetry(options: TelemetryOptions) -> TelemetryOptions:
    if not MIN_EVENT_QUEUE_LIMIT <= options.event_queue_limit <= MAX_EVENT_QUEUE_LIMIT:
        raise ConfigDirectorValidationError(
            f"Invalid telemetry event queue limit '{options.event_queue_limit}'. It must be "
            f"between {MIN_EVENT_QUEUE_LIMIT} and {MAX_EVENT_QUEUE_LIMIT}."
        )

    if options.flush_interval <= 0:
        raise ConfigDirectorValidationError(
            f"Invalid telemetry flush interval '{options.flush_interval}'. It must be a positive "
            f"number of seconds."
        )
    return options


def _resolve_polling_interval(
    mode: LiveConnectionMode, configured_interval: float | None, logger: ConfigDirectorLogger
) -> float:
    if configured_interval is None:
        return DEFAULT_POLLING_INTERVAL

    if mode != "polling" or configured_interval >= MIN_POLLING_INTERVAL:
        return configured_interval

    logger.warning(
        "polling_interval of %g seconds is below the minimum of %g seconds. Using %g seconds.",
        configured_interval,
        MIN_POLLING_INTERVAL,
        MIN_POLLING_INTERVAL,
    )
    return MIN_POLLING_INTERVAL
