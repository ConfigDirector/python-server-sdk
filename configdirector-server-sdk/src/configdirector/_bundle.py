from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from ._evaluation._json_value import to_json_string
from ._evaluation.types import (
    AttributeCondition,
    Condition,
    ConditionalRule,
    Config,
    ConfigVariation,
    EnumTypeConstraints,
    NumericTypeConstraints,
    Percentage,
    PercentageRule,
    Prerequisite,
    Rule,
    RuleValue,
    Segment,
    SegmentCondition,
    Segments,
    TargetingRules,
)
from .types import ConfigDirectorLogger, ConfigType

__all__ = ["BundleKind", "ConfigBundle", "NotAConfigBundleError", "parse_bundle"]

BundleKind = Literal["full", "delta"]


class NotAConfigBundleError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ConfigBundle:
    configs: dict[str, Config] = field(default_factory=dict)
    segments: Segments = field(default_factory=dict)
    kind: BundleKind = "full"
    unreadable_keys: list[str] = field(default_factory=list)
    environment_id: str | None = None
    project_id: str | None = None
    # Echoed back on the next poll so the server can answer with a delta. The server may omit
    # it, in which case every poll returns a full bundle.
    timestamp: str | None = None


def parse_bundle(payload: str, logger: ConfigDirectorLogger) -> ConfigBundle:
    document = json.loads(payload)
    if not isinstance(document, dict):
        raise ValueError(f"Expected the config bundle to be a JSON object, got {type(document).__name__}")

    raw_configs = document.get("configs")
    if not isinstance(raw_configs, dict):
        raise NotAConfigBundleError(
            f"Expected the config bundle to carry a 'configs' object, got {type(raw_configs).__name__}"
        )

    configs, unreadable_keys = _parse_configs(raw_configs, logger)
    return ConfigBundle(
        configs=configs,
        segments=_parse_segments(document.get("segments"), logger),
        kind="delta" if document.get("kind") == "delta" else "full",
        unreadable_keys=unreadable_keys,
        environment_id=_optional_string(document.get("environmentId")),
        project_id=_optional_string(document.get("projectId")),
        timestamp=_optional_string(document.get("timestamp")),
    )


def _parse_configs(raw: dict[Any, Any], logger: ConfigDirectorLogger) -> tuple[dict[str, Config], list[str]]:
    configs: dict[str, Config] = {}
    unreadable_keys: list[str] = []
    for key, definition in raw.items():
        try:
            configs[str(key)] = _parse_config(definition)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            # One unreadable config must not cost the application every other config in the
            # bundle. The client keeps whatever definition it already had, or falls back to
            # defaults.
            logger.warning("Skipping the config %r, its definition could not be read: %r", key, error)
            unreadable_keys.append(str(key))
    return configs, unreadable_keys


def _parse_config(raw: Any) -> Config:
    target = raw["target"]
    return Config(
        id=str(raw["id"]),
        key=str(raw["key"]),
        type=cast(ConfigType, raw["type"]),
        target=TargetingRules(
            default_value=_as_string(target.get("defaultValue")),
            rules=[_parse_rule(rule) for rule in target.get("rules") or []],
            default_value_id=_optional_string(target.get("defaultValueId")),
            default_variation_id=_optional_string(target.get("defaultVariationId")),
            prerequisites=[
                _parse_prerequisite(prerequisite) for prerequisite in target.get("prerequisites") or []
            ],
            prerequisites_not_met_value=_as_string(target.get("prerequisitesNotMetValue")),
            prerequisites_not_met_value_id=_optional_string(target.get("prerequisitesNotMetValueId")),
            prerequisites_not_met_variation_id=_optional_string(target.get("prerequisitesNotMetVariationId")),
        ),
        variations=[_parse_variation(variation) for variation in raw.get("variations") or []],
        type_constraints=_parse_type_constraints(raw.get("typeConstraints")),
    )


def _parse_prerequisite(raw: Any) -> Prerequisite:
    return Prerequisite(
        config_id=str(raw["configId"]),
        operator=str(raw["operator"]),
        target_values=[_as_string(value) for value in raw.get("targetValues") or []],
    )


def _parse_rule(raw: Any) -> Rule:
    kind = raw.get("type")
    raw_percentages = raw.get("percentages")
    percentages = (
        None if raw_percentages is None else [_parse_percentage(percentage) for percentage in raw_percentages]
    )

    if kind == "percentage":
        return PercentageRule(
            id=str(raw["id"]),
            order=_optional_int(raw.get("order")),
            percentages=percentages,
        )

    # Anything that is not a percentage rule is carried as a conditional rule with its wire type
    # intact. A rule kind this SDK version predates is then skipped during evaluation rather than
    # discarded here, which keeps the reason for the skip visible in one place.
    return ConditionalRule(
        id=str(raw["id"]),
        order=_optional_int(raw.get("order")),
        value=_rule_value(raw.get("value")),
        conditions=[_parse_condition(condition) for condition in raw.get("conditions") or []],
        percentages=percentages,
        target=str(raw.get("target") or "value"),
        type=str(kind) if kind is not None else "conditional",
        value_id=_optional_string(raw.get("valueId")),
        variation_id=_optional_string(raw.get("variationId")),
    )


def _parse_segments(raw: Any, logger: ConfigDirectorLogger) -> Segments:
    if not isinstance(raw, dict):
        return {}
    segments: Segments = {}
    for segment_id, definition in raw.items():
        try:
            segments[str(segment_id)] = _parse_segment(definition)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            logger.warning("Skipping the segment %r, its definition could not be read: %r", segment_id, error)
    return segments


def _parse_segment(raw: Any) -> Segment:
    return Segment(
        groups=[[_parse_attribute_condition(condition) for condition in group] for group in raw["groups"]]
    )


def _condition_kind(raw: Any) -> str:
    return str(raw.get("kind", "attribute"))


def _parse_condition(raw: Any) -> Condition:
    kind = _condition_kind(raw)
    if kind == "attribute":
        return _parse_attribute_condition(raw)
    if kind == "segment":
        return SegmentCondition(
            id=str(raw["id"]),
            operator=str(raw["operator"]),
            segment_id=str(raw["segmentId"]),
        )
    raise ValueError(f"Unknown condition kind {kind!r}")


def _parse_attribute_condition(raw: Any) -> AttributeCondition:
    if _condition_kind(raw) != "attribute":
        raise ValueError("A condition group holds attribute conditions only")
    return AttributeCondition(
        id=str(raw["id"]),
        attribute=str(raw["attribute"]),
        operator=str(raw["operator"]),
        target_type=str(raw["targetType"]),
        target_values=[_as_string(value) for value in raw.get("targetValues") or []],
        trait=_optional_string(raw.get("trait")),
    )


def _parse_percentage(raw: Any) -> Percentage:
    return Percentage(
        id=str(raw["id"]),
        percentage=float(raw["percentage"]),
        value=_rule_value(raw.get("value")),
        value_id=_optional_string(raw.get("valueId")),
        variation_id=_optional_string(raw.get("variationId")),
    )


def _parse_variation(raw: Any) -> ConfigVariation:
    value = raw.get("value")
    return ConfigVariation(
        value=value if isinstance(value, (str, int, float, bool)) else _as_string(value),
        name=_optional_string(raw.get("name")),
        id=_optional_string(raw.get("id")),
    )


def _parse_type_constraints(raw: Any) -> NumericTypeConstraints | EnumTypeConstraints | None:
    if not isinstance(raw, dict):
        return None
    if "valueType" in raw:
        return EnumTypeConstraints(
            value_type="number" if raw.get("valueType") == "number" else "string",
            values=[_as_string(value) for value in raw.get("values") or []],
        )
    return NumericTypeConstraints(min=raw.get("min"), max=raw.get("max"))


def _rule_value(value: Any) -> RuleValue:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    # A structured value reaches the application as the JSON text it was sent as.
    return json.dumps(value, separators=(",", ":"))


def _as_string(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, (int, float, bool)):
        # Rendered the way every other ConfigDirector SDK renders it, so that a rule written
        # against `true` or `26` compares the same everywhere.
        return to_json_string(value)
    return json.dumps(value, separators=(",", ":"))


def _optional_string(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _optional_int(value: Any) -> int | None:
    # Rules without a usable order evaluate last, in the order the server sent them.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)
