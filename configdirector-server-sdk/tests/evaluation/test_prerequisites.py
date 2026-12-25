from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from configdirector import ConfigState, Context, Variation
from configdirector._evaluation import (
    AttributeCondition,
    ConditionalRule,
    Config,
    ConfigEvaluator,
    ConfigVariation,
    EvaluationContext,
    Percentage,
    PercentageRule,
    Prerequisite,
    Rule,
    Segment,
    SegmentCondition,
    TargetingRules,
)
from tests.helpers import RecordingLogger, create_stubbed_logger

NEW_CHECKOUT_ID = "11111111-1111-4111-8111-111111111111"
EXPRESS_PAY_ID = "22222222-2222-4222-8222-222222222222"
GATE_ID = "33333333-3333-4333-8333-333333333333"
SECOND_GATE_ID = "44444444-4444-4444-8444-444444444444"
DEPENDENT_ID = "55555555-5555-4555-8555-555555555555"
EXPERIMENT_ID = "77777777-7777-4777-8777-777777777777"
BETA_TESTERS = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
INTERNAL_STAFF = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

SEGMENTS = {
    BETA_TESTERS: Segment(
        groups=[
            [
                AttributeCondition(
                    id="beta-testers-g0c0",
                    attribute="traits",
                    trait="/betaTester",
                    operator="is one of",
                    target_type="text",
                    target_values=["true"],
                )
            ]
        ]
    ),
    INTERNAL_STAFF: Segment(
        groups=[
            [
                AttributeCondition(
                    id="internal-staff-g0c0",
                    attribute="traits",
                    trait="/email",
                    operator="ends with any of",
                    target_type="text",
                    target_values=["@storefront.example"],
                )
            ]
        ]
    ),
}

NEW_CHECKOUT = Config(
    id=NEW_CHECKOUT_ID,
    key="new-checkout",
    type="boolean",
    target=TargetingRules(
        default_value="false",
        default_value_id="id-of-false",
        rules=[
            ConditionalRule(
                id="new-checkout-r0",
                order=0,
                value="true",
                value_id="id-of-true",
                conditions=[SegmentCondition(id="new-checkout-r0c0", operator="in", segment_id=BETA_TESTERS)],
            ),
            PercentageRule(
                id="new-checkout-r1",
                order=1,
                percentages=[
                    Percentage(id="new-checkout-r1s0", percentage=50, value="true", value_id="id-of-true")
                ],
            ),
        ],
    ),
)

EXPRESS_PAY = Config(
    id=EXPRESS_PAY_ID,
    key="express-pay",
    type="boolean",
    target=TargetingRules(
        default_value="false",
        default_value_id="id-of-false",
        prerequisites=[Prerequisite(config_id=NEW_CHECKOUT_ID, operator="is one of", target_values=["true"])],
        prerequisites_not_met_value="false",
        prerequisites_not_met_value_id="id-of-not-met-false",
        rules=[
            ConditionalRule(
                id="express-pay-r0",
                order=0,
                value="true",
                value_id="id-of-true",
                conditions=[
                    AttributeCondition(
                        id="express-pay-r0c0",
                        attribute="traits",
                        trait="/plan",
                        operator="is one of",
                        target_type="text",
                        target_values=["team"],
                    )
                ],
            ),
            ConditionalRule(
                id="express-pay-r1",
                order=1,
                value="true",
                value_id="id-of-true",
                conditions=[
                    SegmentCondition(id="express-pay-r1c0", operator="in", segment_id=INTERNAL_STAFF)
                ],
            ),
        ],
    ),
)

ANA = EvaluationContext(context=Context(id="ana", traits={"betaTester": True, "plan": "team"}))
BEN = EvaluationContext(context=Context(id="ben", traits={"plan": "free"}))
CLEO = EvaluationContext(context=Context(id="cleo", traits={"plan": "team"}))
DEV = EvaluationContext(context=Context(id="dev", traits={"email": "dev@storefront.example", "plan": "free"}))
USER = EvaluationContext(context=Context(id="u1"))

RULE_THAT_WARNS_WHEN_IT_IS_EVALUATED = PercentageRule(
    id="malformed-rule",
    order=0,
    percentages=[Percentage(id="malformed-share", percentage=None, value="true")],  # type: ignore[arg-type]
)

evaluator = ConfigEvaluator(create_stubbed_logger())


def flag_serving(id: str, key: str, default_value: str, rules: Sequence[Rule] = ()) -> Config:
    return Config(
        id=id,
        key=key,
        type="boolean",
        target=TargetingRules(
            default_value=default_value, default_value_id=f"id-of-{default_value}", rules=list(rules)
        ),
    )


def prerequisite_on(config_id: str, operator: str, *target_values: str) -> Prerequisite:
    return Prerequisite(config_id=config_id, operator=operator, target_values=list(target_values))


def dependent_on(*prerequisites: Prerequisite) -> Config:
    return Config(
        id=DEPENDENT_ID,
        key="dependent",
        type="string",
        target=TargetingRules(
            default_value="default",
            default_value_id="id-of-default",
            prerequisites=list(prerequisites),
            prerequisites_not_met_value="not-met",
            prerequisites_not_met_value_id="id-of-not-met",
        ),
    )


def chain_config_id(position: int) -> str:
    return f"c{position}000000-0000-4000-8000-000000000000"


def chain_config_serving_open(position: int, rules: Sequence[Rule] = ()) -> Config:
    return Config(
        id=chain_config_id(position),
        key=f"chain-{position}",
        type="string",
        target=TargetingRules(default_value="open", default_value_id="id-of-open", rules=list(rules)),
    )


def chain_config_requiring_the_next(position: int) -> Config:
    return Config(
        id=chain_config_id(position),
        key=f"chain-{position}",
        type="string",
        target=TargetingRules(
            default_value="open",
            default_value_id="id-of-open",
            prerequisites=[prerequisite_on(chain_config_id(position + 1), "is one of", "open")],
            prerequisites_not_met_value="closed",
            prerequisites_not_met_value_id="id-of-closed",
        ),
    )


def by_id(*configs: Config) -> dict[str, Config]:
    return {config.id: config for config in configs}


CHAIN_OF_FIVE = by_id(
    chain_config_requiring_the_next(1),
    chain_config_requiring_the_next(2),
    chain_config_requiring_the_next(3),
    chain_config_requiring_the_next(4),
    chain_config_serving_open(5),
)
CHAIN_OF_SIX = by_id(
    chain_config_requiring_the_next(1),
    chain_config_requiring_the_next(2),
    chain_config_requiring_the_next(3),
    chain_config_requiring_the_next(4),
    chain_config_requiring_the_next(5),
    chain_config_serving_open(6),
)


class TestAConfigWithOnePrerequisite:
    def test_runs_the_rules_for_a_context_that_meets_the_prerequisite_and_serves_the_rule_that_matches(
        self,
    ) -> None:
        served = evaluator.evaluate_with_reason(EXPRESS_PAY, ANA, SEGMENTS, by_id(NEW_CHECKOUT, EXPRESS_PAY))

        assert (served.state.value, served.state.value_id) == ("true", "id-of-true")
        assert served.reason == "found-match"

    def test_serves_the_default_targeting_rule_value_when_the_prerequisite_is_met_and_no_rule_matches(
        self,
    ) -> None:
        served = evaluator.evaluate_with_reason(EXPRESS_PAY, BEN, SEGMENTS, by_id(NEW_CHECKOUT, EXPRESS_PAY))

        assert (served.state.value, served.state.value_id) == ("false", "id-of-false")
        assert served.reason == "found-match"

    def test_serves_the_not_met_value_with_its_value_id_to_a_context_that_fails_the_prerequisite(
        self,
    ) -> None:
        served = evaluator.evaluate_with_reason(EXPRESS_PAY, CLEO, SEGMENTS, by_id(NEW_CHECKOUT, EXPRESS_PAY))

        assert served.state == ConfigState(
            id=EXPRESS_PAY_ID,
            key="express-pay",
            type="boolean",
            value="false",
            value_id="id-of-not-met-false",
        )
        assert served.reason == "prerequisite-not-met"

    def test_serves_the_not_met_value_to_a_context_in_a_segment_of_the_configs_own_rules(self) -> None:
        served = evaluator.evaluate_with_reason(EXPRESS_PAY, DEV, SEGMENTS, by_id(NEW_CHECKOUT, EXPRESS_PAY))

        assert (served.state.value, served.state.value_id) == ("false", "id-of-not-met-false")
        assert served.reason == "prerequisite-not-met"

    def test_a_config_without_prerequisites_serves_its_default_targeting_rule_value(self) -> None:
        served = evaluator.evaluate_with_reason(
            NEW_CHECKOUT, CLEO, SEGMENTS, by_id(NEW_CHECKOUT, EXPRESS_PAY)
        )

        assert (served.state.value, served.state.value_id) == ("false", "id-of-false")
        assert served.reason == "found-match"


class TestTheNotMetValue:
    def test_has_its_own_variation_and_no_rule_or_share_of_the_configs_own_rollout(self) -> None:
        experiment = Config(
            id=EXPERIMENT_ID,
            key="checkout-experiment",
            type="string",
            variations=[
                ConfigVariation(id="variation-control", name="Control", value="control"),
                ConfigVariation(id="variation-treatment", name="Treatment", value="treatment"),
            ],
            target=TargetingRules(
                default_value="treatment",
                default_value_id="id-of-treatment",
                default_variation_id="variation-treatment",
                prerequisites=[prerequisite_on(GATE_ID, "is one of", "true")],
                prerequisites_not_met_value="control",
                prerequisites_not_met_value_id="id-of-control",
                prerequisites_not_met_variation_id="variation-control",
                rules=[
                    PercentageRule(
                        id="checkout-experiment-r0",
                        order=0,
                        percentages=[
                            Percentage(
                                id="checkout-experiment-r0s0",
                                percentage=100,
                                value="treatment",
                                value_id="id-of-treatment",
                                variation_id="variation-treatment",
                            )
                        ],
                    )
                ],
            ),
        )

        state = evaluator.evaluate(
            experiment, USER, {}, by_id(flag_serving(GATE_ID, "gate", "false"), experiment)
        )

        assert state == ConfigState(
            id=EXPERIMENT_ID,
            key="checkout-experiment",
            type="string",
            value="control",
            value_id="id-of-control",
            variation=Variation(id="variation-control", name="Control"),
            rule_id=None,
            share_id=None,
        )

    def test_is_served_when_no_configs_are_given_to_look_the_prerequisite_config_up_in(self) -> None:
        state = evaluator.evaluate(dependent_on(prerequisite_on(GATE_ID, "is one of", "true")), USER)

        assert state.value == "not-met"

    def test_is_not_served_by_a_config_whose_prerequisites_list_is_empty(self) -> None:
        served = evaluator.evaluate_with_reason(dependent_on(), USER, {}, {})

        assert served.state.value == "default"
        assert served.reason == "found-match"


class TestOperators:
    def test_meets_is_not_one_of_when_the_prerequisite_config_serves_a_value_outside_the_list(self) -> None:
        dependent = dependent_on(prerequisite_on(GATE_ID, "is NOT one of", "true"))

        served = evaluator.evaluate_with_reason(
            dependent, USER, {}, by_id(flag_serving(GATE_ID, "gate", "false"), dependent)
        )

        assert (served.state.value, served.reason) == ("default", "found-match")

    def test_does_not_meet_is_not_one_of_when_the_prerequisite_config_serves_a_listed_value(self) -> None:
        dependent = dependent_on(prerequisite_on(GATE_ID, "is NOT one of", "true"))

        served = evaluator.evaluate_with_reason(
            dependent, USER, {}, by_id(flag_serving(GATE_ID, "gate", "true"), dependent)
        )

        assert (served.state.value, served.reason) == ("not-met", "prerequisite-not-met")

    def test_are_matched_without_regard_to_case(self) -> None:
        dependent = dependent_on(prerequisite_on(GATE_ID, "IS NOT ONE OF", "true"))

        served = evaluator.evaluate_with_reason(
            dependent, USER, {}, by_id(flag_serving(GATE_ID, "gate", "false"), dependent)
        )

        assert (served.state.value, served.reason) == ("default", "found-match")

    def test_an_operator_the_evaluator_does_not_know_is_not_met(self) -> None:
        dependent = dependent_on(prerequisite_on(GATE_ID, "equals", "true"))

        served = evaluator.evaluate_with_reason(
            dependent, USER, {}, by_id(flag_serving(GATE_ID, "gate", "true"), dependent)
        )

        assert (served.state.value, served.reason) == ("not-met", "prerequisite-not-met")

    def test_text_that_differs_only_in_case_is_not_the_served_value(self) -> None:
        dependent = dependent_on(prerequisite_on(GATE_ID, "is one of", "pro"))
        plan = replace(flag_serving(GATE_ID, "plan", "Pro"), type="string")

        served = evaluator.evaluate_with_reason(dependent, USER, {}, by_id(plan, dependent))

        assert (served.state.value, served.reason) == ("not-met", "prerequisite-not-met")

    def test_a_number_written_differently_is_not_the_served_value(self) -> None:
        dependent = dependent_on(prerequisite_on(GATE_ID, "is one of", "10.0"))
        limit = replace(flag_serving(GATE_ID, "limit", "10"), type="integer")

        served = evaluator.evaluate_with_reason(dependent, USER, {}, by_id(limit, dependent))

        assert (served.state.value, served.reason) == ("not-met", "prerequisite-not-met")

    def test_does_not_meet_is_one_of_when_the_prerequisite_config_is_not_among_the_configs_given(
        self,
    ) -> None:
        dependent = dependent_on(prerequisite_on(GATE_ID, "is one of", "true"))

        served = evaluator.evaluate_with_reason(dependent, USER, {}, by_id(dependent))

        assert (served.state.value, served.reason) == ("not-met", "prerequisite-not-met")

    def test_does_not_meet_is_not_one_of_when_the_prerequisite_config_is_not_among_the_configs_given(
        self,
    ) -> None:
        dependent = dependent_on(prerequisite_on(GATE_ID, "is NOT one of", "true"))

        served = evaluator.evaluate_with_reason(dependent, USER, {}, by_id(dependent))

        assert (served.state.value, served.reason) == ("not-met", "prerequisite-not-met")

    def test_meets_is_not_one_of_when_the_prerequisite_config_serves_no_value(self) -> None:
        dependent = dependent_on(prerequisite_on(GATE_ID, "is NOT one of", "true"))
        gate_without_a_value = flag_serving(GATE_ID, "gate", "")

        served = evaluator.evaluate_with_reason(dependent, USER, {}, by_id(gate_without_a_value, dependent))

        assert (served.state.value, served.reason) == ("default", "found-match")

    def test_does_not_meet_is_one_of_when_the_prerequisite_config_serves_no_value(self) -> None:
        dependent = dependent_on(prerequisite_on(GATE_ID, "is one of", "true"))
        gate_without_a_value = flag_serving(GATE_ID, "gate", "")

        served = evaluator.evaluate_with_reason(dependent, USER, {}, by_id(gate_without_a_value, dependent))

        assert (served.state.value, served.reason) == ("not-met", "prerequisite-not-met")


class TestTwoPrerequisites:
    def test_serve_the_not_met_value_when_only_the_second_is_not_met(self) -> None:
        dependent = dependent_on(
            prerequisite_on(GATE_ID, "is one of", "true"),
            prerequisite_on(SECOND_GATE_ID, "is one of", "true"),
        )

        served = evaluator.evaluate_with_reason(
            dependent,
            USER,
            {},
            by_id(
                flag_serving(GATE_ID, "gate", "true"),
                flag_serving(SECOND_GATE_ID, "second-gate", "false"),
                dependent,
            ),
        )

        assert (served.state.value, served.reason) == ("not-met", "prerequisite-not-met")

    def test_run_the_rules_when_both_are_met(self) -> None:
        dependent = dependent_on(
            prerequisite_on(GATE_ID, "is one of", "true"),
            prerequisite_on(SECOND_GATE_ID, "is one of", "true"),
        )

        served = evaluator.evaluate_with_reason(
            dependent,
            USER,
            {},
            by_id(
                flag_serving(GATE_ID, "gate", "true"),
                flag_serving(SECOND_GATE_ID, "second-gate", "true"),
                dependent,
            ),
        )

        assert (served.state.value, served.reason) == ("default", "found-match")

    def test_stop_at_the_first_one_that_is_not_met(self) -> None:
        logger = RecordingLogger()
        dependent = dependent_on(
            prerequisite_on(GATE_ID, "is one of", "true"),
            prerequisite_on(SECOND_GATE_ID, "is one of", "true"),
        )

        served = ConfigEvaluator(logger).evaluate_with_reason(
            dependent,
            USER,
            {},
            by_id(
                flag_serving(GATE_ID, "gate", "false"),
                flag_serving(SECOND_GATE_ID, "second-gate", "true", [RULE_THAT_WARNS_WHEN_IT_IS_EVALUATED]),
                dependent,
            ),
        )

        assert (served.state.value, served.reason) == ("not-met", "prerequisite-not-met")
        assert logger.messages("warning") == []

    def test_are_checked_in_list_order(self) -> None:
        logger = RecordingLogger()
        dependent = dependent_on(
            prerequisite_on(GATE_ID, "is one of", "true"),
            prerequisite_on(SECOND_GATE_ID, "is one of", "true"),
        )

        served = ConfigEvaluator(logger).evaluate_with_reason(
            dependent,
            USER,
            {},
            by_id(
                flag_serving(GATE_ID, "gate", "true", [RULE_THAT_WARNS_WHEN_IT_IS_EVALUATED]),
                flag_serving(SECOND_GATE_ID, "second-gate", "false"),
                dependent,
            ),
        )

        assert (served.state.value, served.reason) == ("not-met", "prerequisite-not-met")
        assert len(logger.messages("warning")) == 1


class TestChains:
    def test_compare_a_prerequisite_config_that_fails_its_own_prerequisites_by_its_not_met_value(
        self,
    ) -> None:
        gate = Config(
            id=GATE_ID,
            key="gate",
            type="boolean",
            target=TargetingRules(
                default_value="true",
                default_value_id="id-of-true",
                prerequisites=[prerequisite_on(SECOND_GATE_ID, "is one of", "true")],
                prerequisites_not_met_value="false",
                prerequisites_not_met_value_id="id-of-false",
            ),
        )
        dependent = dependent_on(prerequisite_on(GATE_ID, "is one of", "false"))

        served = evaluator.evaluate_with_reason(
            dependent, USER, {}, by_id(gate, flag_serving(SECOND_GATE_ID, "second-gate", "false"), dependent)
        )

        assert (served.state.value, served.reason) == ("default", "found-match")

    def test_keep_the_reason_found_match_when_a_rollout_was_skipped_inside_the_prerequisite_config(
        self,
    ) -> None:
        gate = flag_serving(
            GATE_ID,
            "gate",
            "false",
            [
                PercentageRule(
                    id="gate-r0",
                    order=0,
                    percentages=[Percentage(id="gate-r0s0", percentage=100, value="true")],
                )
            ],
        )
        dependent = dependent_on(prerequisite_on(GATE_ID, "is one of", "false"))
        context_without_an_id = EvaluationContext(context=Context(traits={"plan": "team"}))

        served = evaluator.evaluate_with_reason(dependent, context_without_an_id, {}, by_id(gate, dependent))

        assert (served.state.value, served.state.value_id) == ("default", "id-of-default")
        assert served.reason == "found-match"

    def test_of_five_configs_are_met(self) -> None:
        served = evaluator.evaluate_with_reason(CHAIN_OF_FIVE[chain_config_id(1)], USER, {}, CHAIN_OF_FIVE)

        assert (served.state.value, served.reason) == ("open", "found-match")

    def test_of_six_configs_are_met_when_evaluated_from_the_second_config(self) -> None:
        served = evaluator.evaluate_with_reason(CHAIN_OF_SIX[chain_config_id(2)], USER, {}, CHAIN_OF_SIX)

        assert (served.state.value, served.reason) == ("open", "found-match")

    def test_of_six_configs_are_not_met_and_the_sixth_config_is_not_evaluated(self) -> None:
        logger = RecordingLogger()
        chain = by_id(
            *CHAIN_OF_SIX.values(), chain_config_serving_open(6, [RULE_THAT_WARNS_WHEN_IT_IS_EVALUATED])
        )

        served = ConfigEvaluator(logger).evaluate_with_reason(chain[chain_config_id(1)], USER, {}, chain)

        assert (served.state.value, served.state.value_id) == ("closed", "id-of-closed")
        assert served.reason == "prerequisite-not-met"
        assert logger.messages("warning") == []

    def test_of_a_config_that_is_its_own_prerequisite_end_in_its_not_met_value(self) -> None:
        self_dependent = dependent_on(prerequisite_on(DEPENDENT_ID, "is one of", "default"))

        served = evaluator.evaluate_with_reason(self_dependent, USER, {}, by_id(self_dependent))

        assert (served.state.value, served.reason) == ("not-met", "prerequisite-not-met")
