from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from configdirector import (
    ConfigEvaluatedEvent,
    ConfigEvaluation,
    ConfigState,
    ConfigsUpdatedEvent,
    Context,
    Variation,
)
from configdirector._bundle import BundleKind, ConfigBundle, parse_bundle
from configdirector.client import _ConfigDirectorClient
from tests.helpers import ReportingTelemetry, StubHttp, TransportRecorder, create_stubbed_logger

ENVIRONMENT_ID = "10000000-0000-0000-0000-000000000000"
NEW_CHECKOUT_ID = "11111111-1111-4111-8111-111111111111"
EXPRESS_PAY_ID = "22222222-2222-4222-8222-222222222222"
CHECKOUT_CTA_COPY_ID = "33333333-3333-4333-8333-333333333333"
BETA_TESTERS = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
INTERNAL_STAFF = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
CONTROL_ID = "77777777-7777-4777-8777-777777777777"
TREATMENT_ID = "88888888-8888-4888-8888-888888888888"
HOLDOUT_ID = "99999999-9999-4999-8999-99999999999a"
ROLLOUT_RULE_ID = "44444444-4444-4444-8444-444444444444"
TREATMENT_SHARE_ID = "66666666-6666-4666-8666-666666666666"


def trait_condition(id: str, trait: str, operator: str, target_value: str) -> dict[str, Any]:
    return {
        "id": id,
        "kind": "attribute",
        "attribute": "traits",
        "trait": trait,
        "operator": operator,
        "targetType": "text",
        "targetValues": [target_value],
    }


def in_segment(id: str, segment_id: str) -> dict[str, Any]:
    return {"id": id, "kind": "segment", "operator": "in", "segmentId": segment_id}


BETA_TESTERS_SEGMENT = {
    BETA_TESTERS: {"groups": [[trait_condition("beta-testers-g0c0", "/betaTester", "is one of", "true")]]}
}
STOREFRONT_SEGMENTS = {
    **BETA_TESTERS_SEGMENT,
    INTERNAL_STAFF: {
        "groups": [
            [trait_condition("internal-staff-g0c0", "/email", "ends with any of", "@storefront.example")]
        ]
    },
}

NEW_CHECKOUT = {
    "id": NEW_CHECKOUT_ID,
    "key": "new-checkout",
    "type": "boolean",
    "variations": [],
    "target": {
        "environmentId": ENVIRONMENT_ID,
        "defaultValue": "false",
        "defaultValueId": "value-id-new-checkout-disabled",
        "rules": [
            {
                "id": "new-checkout-rule-1",
                "order": 0,
                "type": "conditional",
                "target": "value",
                "value": "true",
                "valueId": "value-id-new-checkout-enabled",
                "conditions": [in_segment("new-checkout-rule-1-condition", BETA_TESTERS)],
            },
            {
                "id": "new-checkout-rule-2",
                "order": 1,
                "type": "percentage",
                "target": "percentage",
                "percentages": [
                    {
                        "id": "new-checkout-rule-2-share",
                        "percentage": 50,
                        "value": "true",
                        "valueId": "value-id-new-checkout-enabled",
                    }
                ],
            },
        ],
    },
}

NEW_CHECKOUT_FOR_EVERYONE = {
    **NEW_CHECKOUT,
    "target": {
        "environmentId": ENVIRONMENT_ID,
        "defaultValue": "true",
        "defaultValueId": "value-id-new-checkout-enabled",
        "rules": [],
    },
}

NEW_CHECKOUT_IS_ENABLED = {
    "configId": NEW_CHECKOUT_ID,
    "operator": "is one of",
    "targetValues": ["true"],
}

EXPRESS_PAY = {
    "id": EXPRESS_PAY_ID,
    "key": "express-pay",
    "type": "boolean",
    "variations": [],
    "target": {
        "environmentId": ENVIRONMENT_ID,
        "defaultValue": "false",
        "defaultValueId": "value-id-express-pay-disabled",
        "prerequisites": [NEW_CHECKOUT_IS_ENABLED],
        "prerequisitesNotMetValue": "false",
        "prerequisitesNotMetValueId": "value-id-express-pay-not-met",
        "rules": [
            {
                "id": "express-pay-rule-1",
                "order": 0,
                "type": "conditional",
                "target": "value",
                "value": "true",
                "valueId": "value-id-express-pay-enabled",
                "conditions": [trait_condition("express-pay-rule-1-condition", "/plan", "is one of", "team")],
            },
            {
                "id": "express-pay-rule-2",
                "order": 1,
                "type": "conditional",
                "target": "value",
                "value": "true",
                "valueId": "value-id-express-pay-enabled",
                "conditions": [in_segment("express-pay-rule-2-condition", INTERNAL_STAFF)],
            },
        ],
    },
}

CHECKOUT_CTA_COPY = {
    "id": CHECKOUT_CTA_COPY_ID,
    "key": "checkout-cta-copy",
    "type": "string",
    "variations": [
        {"id": CONTROL_ID, "name": "control", "value": "Start free trial"},
        {"id": TREATMENT_ID, "name": "treatment", "value": "Try it free"},
        {"id": HOLDOUT_ID, "name": "holdout", "value": "Check out"},
    ],
    "target": {
        "environmentId": ENVIRONMENT_ID,
        "defaultValue": "Start free trial",
        "defaultValueId": "value-id-control",
        "defaultVariationId": CONTROL_ID,
        "prerequisites": [NEW_CHECKOUT_IS_ENABLED],
        "prerequisitesNotMetValue": "Check out",
        "prerequisitesNotMetValueId": "value-id-holdout",
        "prerequisitesNotMetVariationId": HOLDOUT_ID,
        "rules": [
            {
                "id": ROLLOUT_RULE_ID,
                "order": 0,
                "type": "percentage",
                "target": "percentage",
                "percentages": [
                    {
                        "id": TREATMENT_SHARE_ID,
                        "percentage": 100,
                        "value": "Try it free",
                        "valueId": "value-id-treatment",
                        "variationId": TREATMENT_ID,
                    }
                ],
            }
        ],
    },
}

DARK_MODE = {
    "id": "99999999-9999-4999-8999-999999999999",
    "key": "dark-mode",
    "type": "boolean",
    "variations": [],
    "target": {
        "environmentId": ENVIRONMENT_ID,
        "defaultValue": "true",
        "defaultValueId": "value-id-on",
        "rules": [],
    },
}

ANA = Context(id="ana", traits={"betaTester": True, "plan": "team"})
BEN = Context(id="ben", traits={"plan": "free"})
CLEO = Context(id="cleo", traits={"plan": "team"})
DEV = Context(id="dev", traits={"email": "dev@storefront.example", "plan": "free"})


def chain_config_id(position: int) -> str:
    return f"c{position}000000-0000-4000-8000-000000000000"


def chain_config_serving(position: int, default_value: str) -> dict[str, Any]:
    return {
        "id": chain_config_id(position),
        "key": f"chain-{position}",
        "type": "string",
        "variations": [],
        "target": {
            "environmentId": ENVIRONMENT_ID,
            "defaultValue": default_value,
            "defaultValueId": f"value-id-{default_value}",
            "rules": [],
        },
    }


def chain_config_requiring(position: int, *prerequisite_config_positions: int) -> dict[str, Any]:
    return {
        "id": chain_config_id(position),
        "key": f"chain-{position}",
        "type": "string",
        "variations": [],
        "target": {
            "environmentId": ENVIRONMENT_ID,
            "defaultValue": "open",
            "defaultValueId": "value-id-open",
            "prerequisites": [
                {
                    "configId": chain_config_id(prerequisite_config_position),
                    "operator": "is one of",
                    "targetValues": ["open"],
                }
                for prerequisite_config_position in prerequisite_config_positions
            ],
            "prerequisitesNotMetValue": "closed",
            "prerequisitesNotMetValueId": "value-id-closed",
            "rules": [],
        },
    }


def under_its_old_key(config: dict[str, Any]) -> dict[str, Any]:
    return {**config, "key": f"old-{config['key']}"}


def payload(
    kind: BundleKind, *configs: dict[str, Any], segments: dict[str, Any] | None = None
) -> ConfigBundle:
    return parse_bundle(
        json.dumps(
            {
                "environmentId": ENVIRONMENT_ID,
                "projectId": "20000000-0000-0000-0000-000000000000",
                "kind": kind,
                "configs": {config["key"]: config for config in configs},
                "segments": segments,
            }
        ),
        create_stubbed_logger(),
    )


STOREFRONT = payload("full", NEW_CHECKOUT, EXPRESS_PAY, segments=STOREFRONT_SEGMENTS)
STOREFRONT_WITH_AN_EXPERIMENT = payload(
    "full", NEW_CHECKOUT, CHECKOUT_CTA_COPY, segments=BETA_TESTERS_SEGMENT
)

ClientHolding = Callable[[ConfigBundle], _ConfigDirectorClient]


@pytest.fixture
def http() -> StubHttp:
    return StubHttp()


@pytest.fixture
def client(transports: TransportRecorder, http: StubHttp) -> Iterator[_ConfigDirectorClient]:
    client = _ConfigDirectorClient(
        "test-server-sdk-key",
        logger=create_stubbed_logger(),
        transport_factory=transports,
        telemetry_factory=ReportingTelemetry(http),
    )
    yield client
    client.close()


@pytest.fixture
def client_holding(client: _ConfigDirectorClient, transports: TransportRecorder) -> ClientHolding:
    def initialize(initial_bundle: ConfigBundle) -> _ConfigDirectorClient:
        transports.initial_bundle = initial_bundle
        client.initialize()
        return client

    return initialize


def evaluation_entries_sent_on_close(client: _ConfigDirectorClient, http: StubHttp) -> list[dict[str, Any]]:
    client.close()
    entries: list[dict[str, Any]] = http.payload["aggregatedEvents"]["evaluatedConfig"]
    return entries


class TestEvaluate:
    def test_serves_a_context_that_meets_the_prerequisite_the_value_of_the_rule_it_matches(
        self, client_holding: ClientHolding
    ) -> None:
        client = client_holding(STOREFRONT)

        evaluation = client.evaluate("express-pay", False, ANA)

        assert evaluation == ConfigEvaluation(
            key="express-pay",
            value=True,
            is_default=False,
            reason="found-match",
            value_id="value-id-express-pay-enabled",
            context=ANA,
        )

    def test_serves_the_default_targeting_rule_value_when_the_prerequisite_is_met_and_no_rule_matches(
        self, client_holding: ClientHolding
    ) -> None:
        client = client_holding(STOREFRONT)

        evaluation = client.evaluate("express-pay", True, BEN)

        assert evaluation == ConfigEvaluation(
            key="express-pay",
            value=False,
            is_default=False,
            reason="found-match",
            value_id="value-id-express-pay-disabled",
            context=BEN,
        )

    def test_serves_a_context_that_fails_the_prerequisite_the_not_met_value(
        self, client_holding: ClientHolding
    ) -> None:
        client = client_holding(STOREFRONT)

        evaluation = client.evaluate("express-pay", True, CLEO)

        assert evaluation == ConfigEvaluation(
            key="express-pay",
            value=False,
            is_default=False,
            reason="prerequisite-not-met",
            value_id="value-id-express-pay-not-met",
            context=CLEO,
        )

    def test_serves_the_not_met_value_to_a_context_in_a_segment_of_the_configs_own_rules(
        self, client_holding: ClientHolding
    ) -> None:
        client = client_holding(STOREFRONT)

        evaluation = client.evaluate("express-pay", True, DEV)

        assert evaluation == ConfigEvaluation(
            key="express-pay",
            value=False,
            is_default=False,
            reason="prerequisite-not-met",
            value_id="value-id-express-pay-not-met",
            context=DEV,
        )

    def test_returns_the_not_met_values_variation(self, client_holding: ClientHolding) -> None:
        client = client_holding(STOREFRONT_WITH_AN_EXPERIMENT)

        evaluation = client.evaluate("checkout-cta-copy", "in-code default", CLEO)

        assert evaluation == ConfigEvaluation(
            key="checkout-cta-copy",
            value="Check out",
            is_default=False,
            reason="prerequisite-not-met",
            value_id="value-id-holdout",
            context=CLEO,
            variation=Variation(id=HOLDOUT_ID, name="holdout"),
        )

    def test_serves_the_not_met_value_when_the_payload_does_not_hold_the_prerequisite_config(
        self, client_holding: ClientHolding
    ) -> None:
        client = client_holding(payload("full", EXPRESS_PAY, segments=STOREFRONT_SEGMENTS))

        evaluation = client.evaluate("express-pay", True, ANA)

        assert evaluation == ConfigEvaluation(
            key="express-pay",
            value=False,
            is_default=False,
            reason="prerequisite-not-met",
            value_id="value-id-express-pay-not-met",
            context=ANA,
        )

    def test_meets_the_prerequisites_of_a_chain_of_five_configs(self, client_holding: ClientHolding) -> None:
        client = client_holding(
            payload(
                "full",
                chain_config_requiring(1, 2),
                chain_config_requiring(2, 3),
                chain_config_requiring(3, 4),
                chain_config_requiring(4, 5),
                chain_config_serving(5, "open"),
            )
        )

        evaluation = client.evaluate("chain-1", "in-code default", CLEO)

        assert evaluation == ConfigEvaluation(
            key="chain-1",
            value="open",
            is_default=False,
            reason="found-match",
            value_id="value-id-open",
            context=CLEO,
        )

    def test_serves_the_not_met_value_when_checking_would_evaluate_the_sixth_config_of_a_chain(
        self, client_holding: ClientHolding
    ) -> None:
        client = client_holding(
            payload(
                "full",
                chain_config_requiring(1, 2),
                chain_config_requiring(2, 3),
                chain_config_requiring(3, 4),
                chain_config_requiring(4, 5),
                chain_config_requiring(5, 6),
                chain_config_serving(6, "open"),
            )
        )

        evaluation = client.evaluate("chain-1", "in-code default", CLEO)

        assert evaluation == ConfigEvaluation(
            key="chain-1",
            value="closed",
            is_default=False,
            reason="prerequisite-not-met",
            value_id="value-id-closed",
            context=CLEO,
        )

    def test_returns_the_in_code_default_value_when_the_not_met_value_cannot_be_read_as_the_requested_type(
        self, client_holding: ClientHolding
    ) -> None:
        client = client_holding(STOREFRONT)

        evaluation = client.evaluate("express-pay", "in-code default", CLEO)

        assert evaluation.value == "in-code default"
        assert evaluation.is_default is True
        assert evaluation.reason == "type-mismatch"
        assert evaluation.variation is None


class TestGetValue:
    def test_returns_the_not_met_value_for_a_context_that_fails_the_prerequisite(
        self, client_holding: ClientHolding
    ) -> None:
        client = client_holding(STOREFRONT)

        value = client.get_value("express-pay", True, CLEO)

        assert value is False

    def test_returns_the_value_the_targeting_rules_serve_for_a_context_that_meets_the_prerequisite(
        self, client_holding: ClientHolding
    ) -> None:
        client = client_holding(STOREFRONT)

        value = client.get_value("express-pay", False, ANA)

        assert value is True


class TestConfigEvaluated:
    def test_is_emitted_once_for_the_config_that_was_read_and_not_for_the_prerequisite_config(
        self, client_holding: ClientHolding
    ) -> None:
        client = client_holding(STOREFRONT)
        events: list[ConfigEvaluatedEvent] = []
        client.on("config_evaluated", events.append)

        client.get_value("express-pay", True, CLEO)

        assert events == [
            ConfigEvaluatedEvent(
                evaluation=ConfigEvaluation(
                    key="express-pay",
                    value=False,
                    is_default=False,
                    reason="prerequisite-not-met",
                    value_id="value-id-express-pay-not-met",
                    context=CLEO,
                )
            )
        ]


class TestEvaluationEvents:
    def test_report_one_evaluation_of_the_config_that_was_read_and_none_of_the_prerequisite_config(
        self, client_holding: ClientHolding, http: StubHttp
    ) -> None:
        client = client_holding(STOREFRONT)

        client.get_value("express-pay", True, CLEO)

        entries = evaluation_entries_sent_on_close(client, http)
        assert len(entries) == 1
        assert entries[0]["count"] == 1
        event = entries[0]["event"]
        assert event["key"] == "express-pay"
        assert event["contextId"] == "cleo"
        assert event["evaluatedValue"]["value"] == "false"
        assert event["usedDefault"] is False
        assert event["evaluationReason"] == "prerequisite-not-met"
        assert "ruleId" not in event
        assert "shareId" not in event

    def test_report_the_not_met_values_variation_and_no_rule_or_share_of_a_rollout_never_reached(
        self, client_holding: ClientHolding, http: StubHttp
    ) -> None:
        client = client_holding(STOREFRONT_WITH_AN_EXPERIMENT)

        client.get_value("checkout-cta-copy", "in-code default", CLEO)

        entries = evaluation_entries_sent_on_close(client, http)
        assert len(entries) == 1
        event = entries[0]["event"]
        assert event["key"] == "checkout-cta-copy"
        assert event["evaluatedValue"]["value"] == "Check out"
        assert event["usedDefault"] is False
        assert event["evaluationReason"] == "prerequisite-not-met"
        assert event["variationId"] == HOLDOUT_ID
        assert "ruleId" not in event
        assert "shareId" not in event

    def test_report_the_rule_share_and_variation_of_the_rollout_that_served_when_the_prerequisite_is_met(
        self, client_holding: ClientHolding, http: StubHttp
    ) -> None:
        client = client_holding(STOREFRONT_WITH_AN_EXPERIMENT)

        client.get_value("checkout-cta-copy", "in-code default", ANA)

        entries = evaluation_entries_sent_on_close(client, http)
        assert len(entries) == 1
        event = entries[0]["event"]
        assert event["key"] == "checkout-cta-copy"
        assert event["evaluatedValue"]["value"] == "Try it free"
        assert event["usedDefault"] is False
        assert event["evaluationReason"] == "found-match"
        assert event["ruleId"] == ROLLOUT_RULE_ID
        assert event["shareId"] == TREATMENT_SHARE_ID
        assert event["variationId"] == TREATMENT_ID


class TestGetAllConfigs:
    def test_returns_the_not_met_value_and_its_value_id_for_a_context_that_fails_the_prerequisite(
        self, client_holding: ClientHolding
    ) -> None:
        client = client_holding(STOREFRONT)

        configs = client.get_all_configs(CLEO)

        assert configs == {
            "new-checkout": ConfigState(
                id=NEW_CHECKOUT_ID,
                key="new-checkout",
                type="boolean",
                value="false",
                value_id="value-id-new-checkout-disabled",
            ),
            "express-pay": ConfigState(
                id=EXPRESS_PAY_ID,
                key="express-pay",
                type="boolean",
                value="false",
                value_id="value-id-express-pay-not-met",
            ),
        }

    def test_returns_the_not_met_values_variation_and_no_rule_or_share(
        self, client_holding: ClientHolding
    ) -> None:
        client = client_holding(STOREFRONT_WITH_AN_EXPERIMENT)

        configs = client.get_all_configs(CLEO)

        assert configs["checkout-cta-copy"] == ConfigState(
            id=CHECKOUT_CTA_COPY_ID,
            key="checkout-cta-copy",
            type="string",
            value="Check out",
            value_id="value-id-holdout",
            variation=Variation(id=HOLDOUT_ID, name="holdout"),
            rule_id=None,
            share_id=None,
        )

    def test_checks_a_prerequisite_config_that_the_requested_config_keys_leave_out(
        self, client_holding: ClientHolding
    ) -> None:
        client = client_holding(STOREFRONT)

        configs = client.get_all_configs(ANA, config_keys=["express-pay"])

        assert configs == {
            "express-pay": ConfigState(
                id=EXPRESS_PAY_ID,
                key="express-pay",
                type="boolean",
                value="true",
                value_id="value-id-express-pay-enabled",
            )
        }


class TestConfigUpdates:
    def test_reach_the_watchers_of_a_dependent_config_when_a_delta_carries_only_its_prerequisite_config(
        self, client: _ConfigDirectorClient, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        updates: list[ConfigsUpdatedEvent] = []
        express_pay_values: list[bool] = []
        dark_mode_values: list[bool] = []
        client.on("configs_updated", updates.append)
        client.watch("express-pay", False, express_pay_values.append, CLEO)
        client.watch("dark-mode", False, dark_mode_values.append, CLEO)
        client_holding(payload("full", NEW_CHECKOUT, EXPRESS_PAY, DARK_MODE, segments=STOREFRONT_SEGMENTS))

        transports.last.deliver(payload("delta", NEW_CHECKOUT_FOR_EVERYONE))

        assert updates[-1] == ConfigsUpdatedEvent(keys=["express-pay", "new-checkout"], removed_keys=[])
        assert express_pay_values == [False, True]
        assert dark_mode_values == [True]

    def test_reach_the_watchers_of_every_config_that_depends_on_the_carried_config_through_a_chain(
        self, client: _ConfigDirectorClient, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        updates: list[ConfigsUpdatedEvent] = []
        first_config_values: list[str] = []
        second_config_values: list[str] = []
        client.on("configs_updated", updates.append)
        client.watch("chain-1", "in-code default", first_config_values.append)
        client.watch("chain-2", "in-code default", second_config_values.append)
        client_holding(
            payload(
                "full",
                chain_config_requiring(1, 2),
                chain_config_requiring(2, 3),
                chain_config_serving(3, "open"),
            )
        )

        transports.last.deliver(payload("delta", chain_config_serving(3, "shut")))

        assert updates[-1] == ConfigsUpdatedEvent(keys=["chain-1", "chain-2", "chain-3"], removed_keys=[])
        assert first_config_values == ["open", "closed"]
        assert second_config_values == ["open", "closed"]

    def test_reach_the_watchers_of_a_dependent_config_when_a_delta_carries_a_segment_its_prerequisite_uses(
        self, client: _ConfigDirectorClient, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        updates: list[ConfigsUpdatedEvent] = []
        express_pay_values: list[bool] = []
        client.on("configs_updated", updates.append)
        client.watch("express-pay", False, express_pay_values.append, CLEO)
        client_holding(STOREFRONT)
        team_plan_is_beta_testing = {
            BETA_TESTERS: {"groups": [[trait_condition("beta-testers-g0c0", "/plan", "is one of", "team")]]}
        }

        transports.last.deliver(payload("delta", segments=team_plan_is_beta_testing))

        assert updates[-1] == ConfigsUpdatedEvent(keys=["express-pay", "new-checkout"], removed_keys=[])
        assert express_pay_values == [False, True]

    def test_reach_the_watchers_of_a_config_whose_second_prerequisite_is_on_the_carried_config(
        self, client: _ConfigDirectorClient, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        updates: list[ConfigsUpdatedEvent] = []
        dependent_config_values: list[str] = []
        client.on("configs_updated", updates.append)
        client.watch("chain-1", "in-code default", dependent_config_values.append)
        client_holding(
            payload(
                "full",
                chain_config_requiring(1, 2, 3),
                chain_config_serving(2, "open"),
                chain_config_serving(3, "open"),
            )
        )

        transports.last.deliver(payload("delta", chain_config_serving(3, "shut")))

        assert updates[-1] == ConfigsUpdatedEvent(keys=["chain-1", "chain-3"], removed_keys=[])
        assert dependent_config_values == ["open", "closed"]

    def test_keep_a_prerequisite_config_from_an_earlier_payload_after_a_delta_that_does_not_carry_it(
        self, client: _ConfigDirectorClient, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        updates: list[ConfigsUpdatedEvent] = []
        client.on("configs_updated", updates.append)
        client_holding(STOREFRONT)

        transports.last.deliver(payload("delta", DARK_MODE))
        evaluation = client.evaluate("express-pay", False, ANA)

        assert updates[-1] == ConfigsUpdatedEvent(keys=["dark-mode"], removed_keys=[])
        assert evaluation == ConfigEvaluation(
            key="express-pay",
            value=True,
            is_default=False,
            reason="found-match",
            value_id="value-id-express-pay-enabled",
            context=ANA,
        )

    def test_stop_meeting_a_prerequisite_when_a_full_update_no_longer_carries_its_config(
        self, client: _ConfigDirectorClient, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        updates: list[ConfigsUpdatedEvent] = []
        express_pay_values: list[bool] = []
        client.on("configs_updated", updates.append)
        client.watch("express-pay", False, express_pay_values.append, ANA)
        client_holding(STOREFRONT)

        transports.last.deliver(payload("full", EXPRESS_PAY, segments=STOREFRONT_SEGMENTS))

        assert updates[-1] == ConfigsUpdatedEvent(keys=["express-pay"], removed_keys=["new-checkout"])
        assert express_pay_values == [True, False]

    def test_list_a_dependent_config_once_when_a_delta_carries_it_together_with_its_prerequisite_config(
        self, client: _ConfigDirectorClient, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        updates: list[ConfigsUpdatedEvent] = []
        express_pay_values: list[bool] = []
        client.on("configs_updated", updates.append)
        client.watch("express-pay", False, express_pay_values.append, CLEO)
        client_holding(STOREFRONT)

        transports.last.deliver(payload("delta", NEW_CHECKOUT_FOR_EVERYONE, EXPRESS_PAY))

        assert updates[-1] == ConfigsUpdatedEvent(keys=["express-pay", "new-checkout"], removed_keys=[])
        assert express_pay_values == [False, True]

    def test_list_each_of_two_configs_that_are_each_others_prerequisite_once(
        self, client: _ConfigDirectorClient, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        updates: list[ConfigsUpdatedEvent] = []
        client.on("configs_updated", updates.append)
        client_holding(payload("full", chain_config_requiring(1, 2), chain_config_requiring(2, 1)))

        transports.last.deliver(payload("delta", chain_config_requiring(1, 2)))

        assert updates[-1] == ConfigsUpdatedEvent(keys=["chain-1", "chain-2"], removed_keys=[])

    def test_check_a_prerequisite_on_a_renamed_config_against_the_delta_that_carried_only_its_current_key(
        self, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        client = client_holding(
            payload(
                "full",
                chain_config_requiring(1, 2),
                chain_config_serving(2, "shut"),
                under_its_old_key(chain_config_serving(2, "shut")),
            )
        )

        transports.last.deliver(payload("delta", chain_config_serving(2, "open")))

        assert client.get_value("chain-2", "in-code default") == "open"
        assert client.get_value("chain-1", "in-code default") == "open"

    def test_keep_checking_a_renamed_prerequisite_configs_newest_definition_after_a_delta_of_another_config(
        self, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        client = client_holding(
            payload(
                "full",
                chain_config_requiring(1, 2),
                chain_config_serving(2, "shut"),
                under_its_old_key(chain_config_serving(2, "shut")),
            )
        )

        transports.last.deliver(payload("delta", chain_config_serving(2, "open")))
        transports.last.deliver(payload("delta", chain_config_serving(3, "open")))

        assert client.get_value("chain-1", "in-code default") == "open"

    def test_keep_serving_the_old_key_of_a_renamed_config_after_a_delta_that_carries_only_its_new_key(
        self, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        client = client_holding(
            payload(
                "full",
                under_its_old_key(chain_config_serving(2, "open")),
            )
        )

        transports.last.deliver(payload("delta", chain_config_serving(2, "open")))

        assert client.get_value("chain-2", "in-code default") == "open"
        assert client.get_value("old-chain-2", "in-code default") == "open"

    def test_stop_meeting_a_prerequisite_once_its_configs_key_belongs_to_a_config_with_another_id(
        self, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        client = client_holding(
            payload(
                "full",
                chain_config_requiring(1, 2),
                chain_config_serving(2, "open"),
            )
        )

        transports.last.deliver(
            payload("delta", {**chain_config_serving(2, "open"), "id": chain_config_id(3)})
        )

        assert client.get_value("chain-2", "in-code default") == "open"
        assert client.get_value("chain-1", "in-code default") == "closed"

    def test_keep_checking_a_prerequisite_config_whose_definition_in_a_full_update_cannot_be_read(
        self, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        client = client_holding(
            payload(
                "full",
                chain_config_requiring(1, 2),
                chain_config_serving(2, "open"),
            )
        )

        transports.last.deliver(payload("full", chain_config_requiring(1, 2), {"key": "chain-2"}))

        assert client.get_value("chain-2", "in-code default") == "open"
        assert client.get_value("chain-1", "in-code default") == "open"

    def test_reach_the_watchers_of_a_dependent_config_when_its_prerequisite_configs_key_goes_to_another_id(
        self, client: _ConfigDirectorClient, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        updates: list[ConfigsUpdatedEvent] = []
        dependent_config_values: list[str] = []
        client.on("configs_updated", updates.append)
        client.watch("chain-1", "in-code default", dependent_config_values.append)
        client_holding(payload("full", chain_config_requiring(1, 2), chain_config_serving(2, "open")))

        transports.last.deliver(
            payload("delta", {**chain_config_serving(2, "open"), "id": chain_config_id(3)})
        )

        assert updates[-1] == ConfigsUpdatedEvent(keys=["chain-1", "chain-2"], removed_keys=[])
        assert dependent_config_values == ["open", "closed"]

    def test_reach_the_watchers_of_an_unreadable_dependent_config_when_a_full_update_drops_its_prerequisite(
        self, client: _ConfigDirectorClient, client_holding: ClientHolding, transports: TransportRecorder
    ) -> None:
        updates: list[ConfigsUpdatedEvent] = []
        dependent_config_values: list[str] = []
        client.on("configs_updated", updates.append)
        client.watch("chain-1", "in-code default", dependent_config_values.append)
        client_holding(payload("full", chain_config_requiring(1, 2), chain_config_serving(2, "open")))

        transports.last.deliver(payload("full", {"key": "chain-1"}))

        assert updates[-1] == ConfigsUpdatedEvent(keys=["chain-1"], removed_keys=["chain-2"])
        assert dependent_config_values == ["open", "closed"]
