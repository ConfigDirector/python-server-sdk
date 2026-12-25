from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from configdirector import (
    ConfigDirectorClient,
    ConfigDirectorInitializationError,
    ConfigDirectorValidationError,
    Metadata,
)
from configdirector._transport import StreamingTransport
from configdirector._wrappers import create_wrapped_client
from openfeature import api
from openfeature.evaluation_context import EvaluationContext
from openfeature.event import EventDetails, ProviderEvent, ProviderEventDetails
from openfeature.exception import ErrorCode, OpenFeatureError, ProviderNotReadyError
from openfeature.flag_evaluation import FlagEvaluationDetails, FlagValueType, Reason
from openfeature.hook import Hook, HookContext, HookHints
from openfeature.provider import FeatureProvider, ProviderStatus
from openfeature.provider._registry import provider_registry
from openfeature.track import TrackingEventDetails, TrackingValue

from configdirector_openfeature import ConfigDirectorProvider, __version__
from configdirector_openfeature import provider as provider_module
from tests.conftest import OfflineProviderFactory, ProviderFactory, ServerFactory
from tests.helpers import (
    POLLING_PATH,
    TELEMETRY_PATH,
    ControlledClock,
    FakeConfigDirectorServer,
    ForkedProcess,
    config,
    random_fraction_of_the_shortest_wait,
    rule,
    wait_for,
)

SDK_NAME = "python-openfeature-server-provider"

READINESS_CHECK_THREAD = "configdirector-openfeature-readiness-check"


def readiness_check_is_running() -> bool:
    return READINESS_CHECK_THREAD in [thread.name for thread in threading.enumerate()]


def client_whose_stream_waits_on(clock: ControlledClock) -> Callable[..., ConfigDirectorClient]:
    def create(*arguments: Any, **options: Any) -> ConfigDirectorClient:
        return create_wrapped_client(
            *arguments,
            transport_factory=lambda transport_options: StreamingTransport(
                transport_options, clock=clock, random_fraction=random_fraction_of_the_shortest_wait
            ),
            **options,
        )

    return create


class RecordedEvents:
    def __init__(self, event: ProviderEvent) -> None:
        self.events: list[EventDetails] = []
        api.get_client().add_handler(event, self)

    def __call__(self, details: EventDetails) -> None:
        if details.provider_name == "ConfigDirectorProvider":
            self.events.append(details)

    def __len__(self) -> int:
        return len(self.events)


class RecordingHook(Hook):
    def __init__(self) -> None:
        self.after_details: list[FlagEvaluationDetails[FlagValueType]] = []
        self.errors: list[Exception] = []

    def after(
        self, hook_context: HookContext, details: FlagEvaluationDetails[FlagValueType], hints: HookHints
    ) -> None:
        self.after_details.append(details)

    def error(self, hook_context: HookContext, exception: Exception, hints: HookHints) -> None:
        self.errors.append(exception)


class TestIdentity:
    def test_fetches_configs_under_its_own_name_and_version(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve(config("greeting", "string", "hello"))

        provide(server).initialize(EvaluationContext())

        request = server.requests_to(POLLING_PATH)[0]
        assert request.body["metaContext"]["sdkName"] == SDK_NAME
        assert request.body["metaContext"]["sdkVersion"] == __version__
        assert request.headers["User-Agent"] == f"{SDK_NAME}/{__version__}"

    def test_reports_telemetry_under_its_own_name_and_version(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve(config("greeting", "string", "hello"))
        provider = provide(server)
        provider.initialize(EvaluationContext())
        provider.resolve_string_details("greeting", "default")

        provider.shutdown()

        request = server.requests_to(TELEMETRY_PATH)[0]
        assert request.body["metaContext"] == {"sdkName": SDK_NAME, "sdkVersion": __version__}
        assert request.headers["User-Agent"] == f"{SDK_NAME}/{__version__}"

    def test_names_itself_to_openfeature(self, serve: ServerFactory, provide: ProviderFactory) -> None:
        assert provide(serve()).get_metadata().name == "ConfigDirectorProvider"


class TestConstruction:
    def test_passes_the_client_options_through(self, serve: ServerFactory, provide: ProviderFactory) -> None:
        server = serve(config("greeting", "string", "hello"))

        provide(server, metadata=Metadata(app_name="checkout", app_version="2.1.0")).initialize(
            EvaluationContext()
        )

        meta_context = server.requests_to(POLLING_PATH)[0].body["metaContext"]
        assert meta_context["appName"] == "checkout"
        assert meta_context["appVersion"] == "2.1.0"

    def test_reports_telemetry_with_the_app_name_and_version(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve(config("greeting", "string", "hello"))
        provider = provide(server, metadata=Metadata(app_name="checkout", app_version="2.1.0"))
        provider.initialize(EvaluationContext())
        provider.resolve_string_details("greeting", "default")

        provider.shutdown()

        meta_context = server.requests_to(TELEMETRY_PATH)[0].body["metaContext"]
        assert meta_context["appName"] == "checkout"
        assert meta_context["appVersion"] == "2.1.0"

    def test_rejects_a_blank_sdk_key(self) -> None:
        with pytest.raises(ConfigDirectorValidationError):
            ConfigDirectorProvider(" ")

    def test_requires_a_server_sdk_key_outside_offline_mode(self) -> None:
        with pytest.raises(ConfigDirectorValidationError):
            ConfigDirectorProvider()


class TestResolution:
    @pytest.fixture
    def provider(self, serve: ServerFactory, provide: ProviderFactory) -> ConfigDirectorProvider:
        server = serve(
            config("enabled", "boolean", "true"),
            config("greeting", "string", "hello"),
            config("limit", "integer", "42"),
            config("ratio", "float", "1.5"),
            config("whole-ratio", "float", "2"),
            config("theme", "json", '{"color": "blue", "sizes": [1, 2]}'),
            config("regions", "json", '["eu", "us"]'),
            config("bare-limit", "json", "42"),
        )
        provider = provide(server)
        provider.initialize(EvaluationContext())
        return provider

    def test_resolves_a_boolean(self, provider: ConfigDirectorProvider) -> None:
        details = provider.resolve_boolean_details("enabled", False)

        assert details.value is True
        assert details.reason == Reason.TARGETING_MATCH
        assert details.variant == "default-of-enabled"
        assert details.error_code is None

    def test_resolves_a_string(self, provider: ConfigDirectorProvider) -> None:
        assert provider.resolve_string_details("greeting", "default").value == "hello"

    def test_resolves_an_integer(self, provider: ConfigDirectorProvider) -> None:
        assert provider.resolve_integer_details("limit", 0).value == 42

    def test_resolves_a_float(self, provider: ConfigDirectorProvider) -> None:
        assert provider.resolve_float_details("ratio", 0.0).value == 1.5

    def test_resolves_a_float_when_the_default_is_a_whole_number(
        self, provider: ConfigDirectorProvider
    ) -> None:
        value = provider.resolve_float_details("whole-ratio", 1).value

        assert value == 2.0
        assert isinstance(value, float)

    def test_resolves_an_object(self, provider: ConfigDirectorProvider) -> None:
        details = provider.resolve_object_details("theme", {})

        assert details.value == {"color": "blue", "sizes": [1, 2]}
        assert details.reason == Reason.TARGETING_MATCH

    def test_resolves_a_list(self, provider: ConfigDirectorProvider) -> None:
        details = provider.resolve_object_details("regions", ())

        assert details.value == ["eu", "us"]
        assert details.reason == Reason.TARGETING_MATCH

    def test_reports_a_type_mismatch_for_an_object_flag_holding_a_number(
        self, provider: ConfigDirectorProvider
    ) -> None:
        details = provider.resolve_object_details("bare-limit", {"max": 1})

        assert details.value == {"max": 1}
        assert details.reason == Reason.ERROR
        assert details.error_code == ErrorCode.TYPE_MISMATCH
        assert "bare-limit" in (details.error_message or "")

    def test_returns_the_default_for_an_unknown_flag(self, provider: ConfigDirectorProvider) -> None:
        details = provider.resolve_string_details("missing", "default")

        assert details.value == "default"
        assert details.reason == Reason.ERROR
        assert details.error_code == ErrorCode.FLAG_NOT_FOUND
        assert details.variant is None

    def test_returns_a_plain_default_for_an_unknown_object_flag(
        self, provider: ConfigDirectorProvider
    ) -> None:
        details = provider.resolve_object_details("missing", ("a", {"b": ("c",)}))

        assert details.value == ["a", {"b": ["c"]}]

    def test_reports_a_type_mismatch(self, provider: ConfigDirectorProvider) -> None:
        details = provider.resolve_integer_details("greeting", 7)

        assert details.value == 7
        assert details.reason == Reason.ERROR
        assert details.error_code == ErrorCode.TYPE_MISMATCH
        assert "greeting" in (details.error_message or "")


class TestVariations:
    CONTROL_ID = "77777777-7777-4777-8777-777777777777"
    TREATMENT_ID = "88888888-8888-4888-8888-888888888888"
    UNNAMED_ID = "99999999-9999-4999-8999-999999999999"
    ROLLOUT_RULE_ID = "22222222-2222-4222-8222-222222222222"
    TREATMENT_SHARE_ID = "66666666-6666-4666-8666-666666666666"

    def experiment(self) -> dict[str, Any]:
        return {
            "id": "00000000-0000-0000-0000-000000000001",
            "key": "checkout-cta-copy",
            "type": "string",
            "variations": [
                {"id": self.CONTROL_ID, "name": "control", "value": "Start free trial"},
                {"id": self.TREATMENT_ID, "name": "treatment", "value": "Try it free"},
                {"id": self.UNNAMED_ID, "name": None, "value": "Get started"},
            ],
            "target": {
                "defaultValue": "Start free trial",
                "defaultValueId": "value-id-control",
                "defaultVariationId": self.CONTROL_ID,
                "rules": [
                    {
                        "id": "33333333-3333-4333-8333-333333333333",
                        "order": 0,
                        "type": "conditional",
                        "target": "value",
                        "value": "Get started",
                        "valueId": "value-id-get-started",
                        "variationId": self.UNNAMED_ID,
                        "conditions": [
                            {
                                "id": "44444444-4444-4444-8444-444444444444",
                                "attribute": "name",
                                "operator": "equals",
                                "targetType": "text",
                                "targetValues": ["Ada Lovelace"],
                            }
                        ],
                    },
                    {
                        "id": self.ROLLOUT_RULE_ID,
                        "order": 1,
                        "type": "percentage",
                        "target": "percentage",
                        "percentages": [
                            {
                                "id": self.TREATMENT_SHARE_ID,
                                "percentage": 100,
                                "value": "Try it free",
                                "valueId": "value-id-treatment",
                                "variationId": self.TREATMENT_ID,
                            }
                        ],
                    },
                ],
            },
        }

    def test_resolves_a_named_variation_with_its_name_as_the_variant(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        provider = provide(serve(self.experiment()))
        provider.initialize(EvaluationContext())

        details = provider.resolve_string_details(
            "checkout-cta-copy", "in-code default", EvaluationContext("user-1")
        )

        assert (details.value, details.reason, details.variant) == (
            "Try it free",
            Reason.TARGETING_MATCH,
            "treatment",
        )

    def test_resolves_an_unnamed_variation_with_its_value_id_as_the_variant(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        provider = provide(serve(self.experiment()))
        provider.initialize(EvaluationContext())

        details = provider.resolve_string_details(
            "checkout-cta-copy", "in-code default", EvaluationContext("user-1", {"name": "Ada Lovelace"})
        )

        assert (details.value, details.reason, details.variant) == (
            "Get started",
            Reason.TARGETING_MATCH,
            "value-id-get-started",
        )

    def test_resolves_a_flag_with_its_value_id_as_the_variant(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        provider = provide(serve(config("enabled", "boolean", "true")))
        provider.initialize(EvaluationContext())

        details = provider.resolve_boolean_details("enabled", False)

        assert (details.value, details.reason, details.variant) == (
            True,
            Reason.TARGETING_MATCH,
            "default-of-enabled",
        )

    def test_a_context_without_a_targeting_key_or_id_at_a_rollout_gets_the_default_targeting_rule_value(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        provider = provide(serve(self.experiment()))
        provider.initialize(EvaluationContext())

        details = provider.resolve_string_details(
            "checkout-cta-copy", "in-code default", EvaluationContext(attributes={"name": "Grace Hopper"})
        )

        assert (details.value, details.reason, details.variant, details.error_code) == (
            "Start free trial",
            Reason.DEFAULT,
            "control",
            None,
        )

    def test_a_flag_in_a_rollout_for_a_context_without_a_targeting_key_resolves_with_its_value_id(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        flag = config("dark-mode", "boolean", "false")
        flag["target"]["rules"] = [
            {
                "id": self.ROLLOUT_RULE_ID,
                "order": 0,
                "type": "percentage",
                "target": "percentage",
                "percentages": [
                    {
                        "id": self.TREATMENT_SHARE_ID,
                        "percentage": 100,
                        "value": "true",
                        "valueId": "value-id-dark-mode-on",
                    }
                ],
            }
        ]
        provider = provide(serve(flag))
        provider.initialize(EvaluationContext())

        details = provider.resolve_boolean_details("dark-mode", True)

        assert (details.value, details.reason, details.variant) == (
            False,
            Reason.DEFAULT,
            "default-of-dark-mode",
        )

    def test_reports_the_rule_share_and_variation_of_a_resolved_rollout(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve(self.experiment())
        provider = provide(server)
        provider.initialize(EvaluationContext())
        provider.resolve_string_details("checkout-cta-copy", "in-code default", EvaluationContext("user-1"))

        provider.shutdown()

        event = server.requests_to(TELEMETRY_PATH)[0].body["aggregatedEvents"]["evaluatedConfig"][0]["event"]
        assert event["ruleId"] == self.ROLLOUT_RULE_ID
        assert event["shareId"] == self.TREATMENT_SHARE_ID
        assert event["variationId"] == self.TREATMENT_ID

    def test_runs_an_after_hook_that_sees_the_variation_name_as_the_variant(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        api.set_provider_and_wait(provide(serve(self.experiment())))
        hook = RecordingHook()
        client = api.get_client()
        client.add_hooks([hook])

        client.get_string_value("checkout-cta-copy", "in-code default", EvaluationContext("user-1"))

        assert [(details.reason, details.variant) for details in hook.after_details] == [
            (Reason.TARGETING_MATCH, "treatment")
        ]


class TestPrerequisites:
    NEW_CHECKOUT_FOR_ANA = config("new-checkout", "boolean", "false", [rule("identifier", "ana", "true")])

    def express_pay(self) -> dict[str, Any]:
        express_pay = config("express-pay", "boolean", "true")
        express_pay["target"]["prerequisites"] = [
            {"configId": "cfg-new-checkout", "operator": "is one of", "targetValues": ["true"]}
        ]
        express_pay["target"]["prerequisitesNotMetValue"] = "false"
        express_pay["target"]["prerequisitesNotMetValueId"] = "not-met-value-of-express-pay"
        return express_pay

    def test_a_context_that_fails_a_prerequisite_resolves_to_the_not_met_value_with_the_reason_default(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        api.set_provider_and_wait(provide(serve(self.NEW_CHECKOUT_FOR_ANA, self.express_pay())))

        details = api.get_client().get_boolean_details("express-pay", True, EvaluationContext("cleo"))

        assert (details.value, details.reason, details.variant, details.error_code) == (
            False,
            Reason.DEFAULT,
            "not-met-value-of-express-pay",
            None,
        )

    def test_a_context_that_meets_a_prerequisite_resolves_to_the_value_the_targeting_rules_serve(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        api.set_provider_and_wait(provide(serve(self.NEW_CHECKOUT_FOR_ANA, self.express_pay())))

        details = api.get_client().get_boolean_details("express-pay", False, EvaluationContext("ana"))

        assert (details.value, details.reason, details.variant, details.error_code) == (
            True,
            Reason.TARGETING_MATCH,
            "default-of-express-pay",
            None,
        )

    def test_announces_a_flag_when_an_update_carries_only_its_prerequisite_config(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve(self.NEW_CHECKOUT_FOR_ANA, self.express_pay())
        changes: list[EventDetails] = []
        client = api.get_client()
        client.add_handler(ProviderEvent.PROVIDER_CONFIGURATION_CHANGED, changes.append)
        api.set_provider_and_wait(provide(server, mode="streaming"))
        wait_for(lambda: len(changes) == 1)

        server.push(config("new-checkout", "boolean", "true"), kind="delta")

        wait_for(lambda: len(changes) == 2)
        assert changes[1].flags_changed == ["express-pay", "new-checkout"]
        assert client.get_boolean_value("express-pay", False, EvaluationContext("cleo")) is True


class TestContext:
    def test_targets_by_the_mapped_context(self, serve: ServerFactory, provide: ProviderFactory) -> None:
        server = serve(
            config("by-key", "string", "nobody", [rule("identifier", "user-1", "matched")]),
            config("by-name", "string", "nobody", [rule("name", "Ada", "matched")]),
            config("by-trait", "string", "nobody", [rule("traits", "pro", "matched", trait="/plan")]),
        )
        provider = provide(server)
        provider.initialize(EvaluationContext())
        context = EvaluationContext("user-1", {"name": "Ada", "traits": {"plan": "pro"}})

        for key in ("by-key", "by-name", "by-trait"):
            details = provider.resolve_string_details(key, "default", context)
            assert (key, details.value, details.variant) == (key, "matched", "rule-value-matched")
            assert provider.resolve_string_details(key, "default").value == "nobody"


class TestContextKind:
    @pytest.fixture
    def provider(self, serve: ServerFactory, provide: ProviderFactory) -> ConfigDirectorProvider:
        server = serve(
            config("by-key", "string", "nobody", [rule("identifier", "user-1", "matched")]),
            config("by-kind", "string", "nobody", [rule("kind", "device", "matched")]),
        )
        provider = provide(server)
        provider.initialize(EvaluationContext())
        return provider

    def test_targets_by_the_mapped_kind(self, provider: ConfigDirectorProvider) -> None:
        device = provider.resolve_string_details(
            "by-kind", "default", EvaluationContext("42", {"kind": "device"})
        )
        user = provider.resolve_string_details("by-kind", "default", EvaluationContext("42"))

        assert (device.value, device.variant) == ("matched", "rule-value-matched")
        assert (user.value, user.variant) == ("nobody", "default-of-by-kind")

    def test_a_kind_inside_traits_does_not_set_the_kind(self, provider: ConfigDirectorProvider) -> None:
        details = provider.resolve_string_details(
            "by-kind", "default", EvaluationContext("42", {"traits": {"kind": "device"}})
        )

        assert details.value == "nobody"

    @pytest.mark.parametrize("kind", ["Device", "", 42])
    def test_an_invalid_kind_resolves_successfully_to_the_value_for_no_context(
        self, provider: ConfigDirectorProvider, kind: Any
    ) -> None:
        without_a_context = provider.resolve_string_details("by-key", "default")

        details = provider.resolve_string_details(
            "by-key", "default", EvaluationContext("user-1", {"kind": kind})
        )

        assert (details.value, details.reason, details.variant, details.error_code) == (
            "nobody",
            Reason.TARGETING_MATCH,
            "default-of-by-key",
            None,
        )
        assert details == without_a_context


class TestLifecycle:
    def test_evaluates_through_the_openfeature_api(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve(config("enabled", "boolean", "true"))

        api.set_provider_and_wait(provide(server))
        details = api.get_client().get_boolean_details("enabled", False)

        assert details.value is True
        assert details.reason == Reason.TARGETING_MATCH
        assert details.variant == "default-of-enabled"

    def test_announces_the_flags_that_changed(self, serve: ServerFactory, provide: ProviderFactory) -> None:
        server = serve(config("b", "string", "1"), config("a", "string", "2"))
        changes: list[EventDetails] = []
        api.get_client().add_handler(ProviderEvent.PROVIDER_CONFIGURATION_CHANGED, changes.append)

        api.set_provider_and_wait(provide(server))

        wait_for(lambda: bool(changes))
        assert changes[0].flags_changed == ["a", "b"]

    def test_announces_removed_flags_after_the_flags_an_update_carried(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve(config("a", "string", "1"), config("b", "string", "2"))
        changes: list[EventDetails] = []
        api.get_client().add_handler(ProviderEvent.PROVIDER_CONFIGURATION_CHANGED, changes.append)
        api.set_provider_and_wait(provide(server, mode="streaming"))
        wait_for(lambda: bool(changes))

        server.push(config("a", "string", "3"))

        wait_for(lambda: len(changes) == 2)
        assert changes[1].flags_changed == ["a", "b"]
        assert api.get_client().get_string_value("b", "fallback") == "fallback"

    def test_fails_to_initialize_when_no_config_state_arrives_within_the_timeout(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve(config("greeting", "string", "hello"))
        server.stream_released.clear()
        errors = RecordedEvents(ProviderEvent.PROVIDER_ERROR)
        changes_after_the_failure = RecordedEvents(ProviderEvent.PROVIDER_CONFIGURATION_CHANGED)
        client = api.get_client()

        with pytest.raises(ProviderNotReadyError) as failure:
            api.set_provider_and_wait(provide(server, mode="streaming", timeout=0.2))
        wait_for(lambda: not readiness_check_is_running())
        status = client.get_provider_status()
        details = client.get_string_details("greeting", "default")
        server.stream_released.set()
        wait_for(lambda: len(changes_after_the_failure) > 0)

        assert failure.value.error_code == ErrorCode.PROVIDER_NOT_READY
        assert status == ProviderStatus.ERROR
        assert [event.error_code for event in errors.events] == [ErrorCode.PROVIDER_NOT_READY]
        assert (details.value, details.error_code) == ("default", ErrorCode.PROVIDER_NOT_READY)

    def test_fails_to_initialize_when_the_sdk_key_is_rejected(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve(config("greeting", "string", "hello"))
        server.accepts_the_sdk_key = False
        client = api.get_client()

        with pytest.raises(ProviderNotReadyError) as failure:
            api.set_provider_and_wait(provide(server))
        details = client.get_string_details("greeting", "default")

        assert failure.value.error_code == ErrorCode.PROVIDER_NOT_READY
        assert client.get_provider_status() == ProviderStatus.ERROR
        assert (details.value, details.error_code) == ("default", ErrorCode.PROVIDER_NOT_READY)

    def test_reports_ready_once_configdirector_accepts_the_sdk_key_it_rejected(
        self, serve: ServerFactory, provide: ProviderFactory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = serve(config("greeting", "string", "hello"))
        server.accepts_the_sdk_key = False
        clock = ControlledClock()
        monkeypatch.setattr(provider_module, "create_wrapped_client", client_whose_stream_waits_on(clock))
        ready = RecordedEvents(ProviderEvent.PROVIDER_READY)
        errors = RecordedEvents(ProviderEvent.PROVIDER_ERROR)
        changes = RecordedEvents(ProviderEvent.PROVIDER_CONFIGURATION_CHANGED)
        client = api.get_client()
        with contextlib.suppress(ProviderNotReadyError):
            api.set_provider_and_wait(provide(server, mode="streaming"))
        clock.wait_until_asked_to_wait(times=1)
        server.accepts_the_sdk_key = True

        clock.advance(30.0)
        wait_for(lambda: len(ready) > 0)
        server.push(config("greeting", "string", "hello again"))
        wait_for(lambda: len(changes) == 2)
        details = client.get_string_details("greeting", "default")

        assert [event.error_code for event in errors.events] == [ErrorCode.PROVIDER_NOT_READY]
        assert len(ready) == 1
        assert client.get_provider_status() == ProviderStatus.READY
        assert (details.value, details.error_code) == ("hello again", None)

    def test_reports_ready_once_when_config_state_arrives_after_a_failed_initialization(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve(config("greeting", "string", "hello"))
        server.stream_released.clear()
        ready = RecordedEvents(ProviderEvent.PROVIDER_READY)
        errors = RecordedEvents(ProviderEvent.PROVIDER_ERROR)
        changes = RecordedEvents(ProviderEvent.PROVIDER_CONFIGURATION_CHANGED)
        client = api.get_client()
        with contextlib.suppress(ProviderNotReadyError):
            api.set_provider_and_wait(provide(server, mode="streaming", timeout=0.2))
        wait_for(lambda: len(ready) + len(errors) > 0)
        announced_before_config = len(ready)

        server.stream_released.set()
        wait_for(lambda: len(ready) > announced_before_config)
        server.push(config("greeting", "string", "hello again"))
        wait_for(lambda: len(changes) == 2)
        details = client.get_string_details("greeting", "default")

        assert len(ready) == 1
        assert client.get_provider_status() == ProviderStatus.READY
        assert (details.value, details.error_code) == ("hello again", None)

    def test_reports_ready_when_config_state_arrives_while_openfeature_records_the_failure(
        self, serve: ServerFactory, provide: ProviderFactory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = serve(config("greeting", "string", "hello"))
        server.stream_released.clear()
        provider = provide(server, mode="streaming", timeout=0.2)
        config_state_handled = threading.Event()
        provider._client.on("client_ready", lambda _event: config_state_handled.set())
        config_state_handled_before_the_error_was_recorded: list[bool] = []
        dispatch_event = provider_registry.dispatch_event

        def deliver_config_state_before_recording_the_failure(
            source: FeatureProvider, event: ProviderEvent, details: ProviderEventDetails
        ) -> None:
            if event == ProviderEvent.PROVIDER_ERROR:
                server.stream_released.set()
                config_state_handled_before_the_error_was_recorded.append(config_state_handled.wait(5))
            dispatch_event(source, event, details)

        monkeypatch.setattr(
            provider_registry, "dispatch_event", deliver_config_state_before_recording_the_failure
        )

        with contextlib.suppress(ProviderNotReadyError):
            api.set_provider_and_wait(provider)
        wait_for(lambda: api.get_client().get_provider_status() == ProviderStatus.READY)

        assert config_state_handled_before_the_error_was_recorded == [True]

    def test_does_not_announce_ready_twice_when_config_state_arrives_in_time(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve(config("greeting", "string", "hello"))
        ready = RecordedEvents(ProviderEvent.PROVIDER_READY)
        changes = RecordedEvents(ProviderEvent.PROVIDER_CONFIGURATION_CHANGED)

        api.set_provider_and_wait(provide(server, mode="streaming"))
        wait_for(lambda: len(ready) > 0)
        server.push(config("greeting", "string", "hello again"))
        wait_for(lambda: len(changes) == 2)

        assert len(ready) == 1

    @pytest.mark.skipif(not hasattr(os, "fork"), reason="This platform cannot fork a process")
    @pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
    def test_a_provider_set_before_a_fork_resolves_a_value_pushed_after_it_in_the_forked_process(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve(config("greeting", "string", "before the fork"))
        api.set_provider_and_wait(provide(server, mode="streaming"))
        client = api.get_client()

        def greeting_once_pushed() -> str:
            wait_for(lambda: client.get_string_value("greeting", "in-code default") == "after the fork")
            return client.get_string_value("greeting", "in-code default")

        forked_process = ForkedProcess(greeting_once_pushed)
        server.push(config("greeting", "string", "after the fork"))

        assert forked_process.reported_text() == "after the fork"

    def test_shutting_down_closes_the_client(self, serve: ServerFactory, provide: ProviderFactory) -> None:
        provider = provide(serve())
        provider.initialize(EvaluationContext())

        provider.shutdown()

        assert provider._client.closed is True

    def test_shutting_down_stops_waiting_for_openfeature_to_record_a_failure(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve(config("greeting", "string", "hello"))
        server.available = False
        provider = provide(server, timeout=0.2)
        with contextlib.suppress(ProviderNotReadyError):
            provider.initialize(EvaluationContext())

        provider.shutdown()

        assert readiness_check_is_running() is False


class TestHooks:
    def test_runs_an_after_hook_that_sees_targeting_match_and_the_value_id_for_a_served_value(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        api.set_provider_and_wait(provide(serve(config("enabled", "boolean", "true"))))
        hook = RecordingHook()
        client = api.get_client()
        client.add_hooks([hook])

        client.get_boolean_value("enabled", False)

        assert [(details.reason, details.variant) for details in hook.after_details] == [
            (Reason.TARGETING_MATCH, "default-of-enabled")
        ]

    def test_runs_an_error_hook_that_sees_flag_not_found_for_a_config_that_does_not_exist(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        api.set_provider_and_wait(provide(serve()))
        hook = RecordingHook()
        client = api.get_client()
        client.add_hooks([hook])

        client.get_boolean_value("missing", False)

        [error] = hook.errors
        assert isinstance(error, OpenFeatureError)
        assert error.error_code == ErrorCode.FLAG_NOT_FOUND


class TestOfflineMode:
    def test_resolves_the_offline_values_without_a_server_sdk_key(
        self, provide_offline: OfflineProviderFactory
    ) -> None:
        api.set_provider_and_wait(provide_offline(values={"enabled": True}))

        details = api.get_client().get_boolean_details("enabled", False)

        assert (details.value, details.error_code) == (True, None)

    def test_fails_to_initialize_when_the_offline_values_cannot_be_loaded(
        self, provide_offline: OfflineProviderFactory, tmp_path: Path
    ) -> None:
        provider = provide_offline(file=str(tmp_path / "missing.json"))

        with pytest.raises(ConfigDirectorInitializationError):
            provider.initialize(EvaluationContext())

    def test_is_left_in_the_error_state_when_the_offline_values_cannot_be_loaded(
        self, provide_offline: OfflineProviderFactory, tmp_path: Path
    ) -> None:
        provider = provide_offline(file=str(tmp_path / "missing.json"))

        with contextlib.suppress(ConfigDirectorInitializationError):
            api.set_provider_and_wait(provider)

        assert api.get_client().get_provider_status() == ProviderStatus.ERROR


class TestTrack:
    @staticmethod
    def entries_sent_on_shutdown(
        provider: ConfigDirectorProvider, server: FakeConfigDirectorServer
    ) -> list[dict[str, Any]]:
        provider.shutdown()
        entries: list[dict[str, Any]] = server.requests_to(TELEMETRY_PATH)[0].body["discreteEvents"][
            "trackedEvents"
        ]
        return [
            {field: value for field, value in entry.items() if field != "happenedAt"} for entry in entries
        ]

    def test_reports_a_tracked_event_with_its_value_its_attributes_and_the_evaluation_context(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve()
        provider = provide(server)
        api.set_provider_and_wait(provider)

        api.get_client().track(
            "checkout-completed",
            EvaluationContext("acme", {"kind": "organization"}),
            TrackingEventDetails(value=49.9, attributes={"plan": "pro", "seats": 3}),
        )

        assert self.entries_sent_on_shutdown(provider, server) == [
            {
                "name": "checkout-completed",
                "contextKind": "organization",
                "contextIdentifier": "acme",
                "value": 49.9,
                "details": {"plan": "pro", "seats": 3},
            }
        ]

    def test_reports_an_event_tracked_without_details_or_an_evaluation_context_with_its_name_alone(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve()
        provider = provide(server)
        api.set_provider_and_wait(provider)

        api.get_client().track("nightly-import-finished")

        assert self.entries_sent_on_shutdown(provider, server) == [{"name": "nightly-import-finished"}]

    def test_reports_an_event_tracked_with_a_value_alone_without_details(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve()
        provider = provide(server)
        api.set_provider_and_wait(provider)

        api.get_client().track(
            "checkout-completed", EvaluationContext("user-1"), TrackingEventDetails(value=49.9)
        )

        assert self.entries_sent_on_shutdown(provider, server) == [
            {
                "name": "checkout-completed",
                "contextKind": "user",
                "contextIdentifier": "user-1",
                "value": 49.9,
            }
        ]

    def test_reports_a_date_in_the_attributes_as_an_iso_8601_string(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve()
        provider = provide(server)
        api.set_provider_and_wait(provider)
        attributes = cast("dict[str, TrackingValue]", {"ends_on": datetime(2026, 12, 1, tzinfo=timezone.utc)})

        api.get_client().track(
            "trial-started", tracking_event_details=TrackingEventDetails(attributes=attributes)
        )

        entries = self.entries_sent_on_shutdown(provider, server)
        assert entries[0]["details"] == {"ends_on": "2026-12-01T00:00:00+00:00"}

    def test_reports_an_event_for_the_context_set_on_the_openfeature_client(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve()
        provider = provide(server)
        api.set_provider_and_wait(provider)
        client = api.get_client()
        client.context = EvaluationContext("user-7")

        client.track("checkout-completed")

        assert self.entries_sent_on_shutdown(provider, server)[0]["contextIdentifier"] == "user-7"

    def test_withholds_the_targeting_key_of_a_context_marked_anonymous(
        self, serve: ServerFactory, provide: ProviderFactory
    ) -> None:
        server = serve()
        provider = provide(server)
        api.set_provider_and_wait(provider)

        api.get_client().track("checkout-completed", EvaluationContext("visitor-7", {"anonymous": True}))

        assert self.entries_sent_on_shutdown(provider, server) == [{"name": "checkout-completed"}]

    def test_reports_an_event_without_attributes_that_cannot_be_written_and_logs_a_warning(
        self, serve: ServerFactory, provide: ProviderFactory, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = serve()
        provider = provide(server)
        api.set_provider_and_wait(provider)
        circular: dict[str, Any] = {}
        circular["self"] = circular

        api.get_client().track(
            "checkout-completed", tracking_event_details=TrackingEventDetails(attributes=circular)
        )

        assert self.entries_sent_on_shutdown(provider, server) == [{"name": "checkout-completed"}]
        assert [record.levelname for record in caplog.records] == ["WARNING"]

    def test_does_not_raise_and_logs_a_warning_when_the_evaluation_context_cannot_be_read(
        self, serve: ServerFactory, provide: ProviderFactory, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = serve()
        provider = provide(server)
        api.set_provider_and_wait(provider)
        circular: dict[str, Any] = {}
        circular["self"] = circular

        api.get_client().track("checkout-completed", EvaluationContext("user-1", {"traits": circular}))
        provider.shutdown()

        assert server.requests_to(TELEMETRY_PATH) == []
        assert [record.levelname for record in caplog.records] == ["WARNING"]
