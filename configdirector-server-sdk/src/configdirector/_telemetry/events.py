from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from .._evaluation._json_value import to_json_string
from ..types import ConfigType, ConfigValue, EvaluationReason
from .compact_json import to_compact_json
from .value_id import generate_value_id

__all__ = [
    "CONFIG_VALUE_MAX_LENGTH",
    "EvaluatedConfigEvent",
    "TelemetryValue",
    "render_value",
    "requested_type_of",
    "value_id_for",
]

# Values longer than this are reported by ID rather than inline, to keep telemetry payloads small.
CONFIG_VALUE_MAX_LENGTH = 500

_BYTES_PER_UTF16_CODE_UNIT = 2


# The name reported for the type a caller asked a config to be returned as. Each SDK reports the
# name its own language uses, so this is str/int/dict where the JavaScript SDK reports
# string/number/Object.
def requested_type_of(default: ConfigValue) -> str:
    return type(default).__name__


@dataclass(frozen=True, slots=True)
class TelemetryValue:
    value: str | None = None
    value_id: str | None = None
    type: ConfigType | None = None

    # `value_id` is the ID the server sent along with the config state, when there was one.
    @classmethod
    def of(
        cls,
        value: ConfigValue,
        *,
        value_id: str | None = None,
        config_type: ConfigType | None = None,
    ) -> TelemetryValue:
        if _is_json(value, config_type):
            if value_id is not None:
                return cls(value_id=value_id, type="json")
            return cls(value=render_value(value, config_type), type="json")

        rendered = render_value(value, config_type)
        if _is_short_enough_to_report_as_text(rendered):
            return cls(value=rendered)
        return cls(value_id=value_id) if value_id is not None else cls(value=rendered)

    # The form that is sent to the server: values too large to report inline, and every JSON
    # document, are replaced by their ID. This is the only step that hashes, which is why it
    # runs on the flush thread rather than on the caller's.
    def compacted(self) -> TelemetryValue:
        if self.value_id is not None:
            return TelemetryValue(value_id=self.value_id)
        if self.value and (self.type == "json" or not _is_short_enough_to_report_as_text(self.value)):
            return TelemetryValue(value_id=generate_value_id(self.value))
        return TelemetryValue(value=self.value)

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {}
        if self.value is not None:
            wire["value"] = self.value
        if self.value_id is not None:
            wire["valueId"] = self.value_id
        if self.type is not None:
            wire["type"] = self.type
        return wire


@dataclass(frozen=True, slots=True)
class EvaluatedConfigEvent:
    key: str
    default_value: TelemetryValue
    evaluated_value: TelemetryValue
    requested_type: str
    used_default: bool
    evaluation_reason: EvaluationReason
    context_id: str | None = None
    context_kind: str | None = None
    type: ConfigType | None = None
    evaluated_value_id: str | None = None
    variation_id: str | None = None
    rule_id: str | None = None
    share_id: str | None = None

    @classmethod
    def of(
        cls,
        *,
        key: str,
        default: ConfigValue,
        value: ConfigValue,
        used_default: bool,
        reason: EvaluationReason,
        context_id: str | None = None,
        context_kind: str | None = None,
        config_type: ConfigType | None = None,
        value_id: str | None = None,
        variation_id: str | None = None,
        rule_id: str | None = None,
        share_id: str | None = None,
    ) -> EvaluatedConfigEvent:
        return cls(
            key=key,
            default_value=TelemetryValue.of(default, config_type=config_type),
            evaluated_value=TelemetryValue.of(value, value_id=value_id, config_type=config_type),
            requested_type=requested_type_of(default),
            used_default=used_default,
            evaluation_reason=reason,
            context_id=context_id,
            context_kind=context_kind,
            type=config_type,
            evaluated_value_id=value_id,
            variation_id=variation_id,
            rule_id=rule_id,
            share_id=share_id,
        )

    def compacted(self) -> EvaluatedConfigEvent:
        return replace(
            self,
            default_value=self.default_value.compacted(),
            evaluated_value=self.evaluated_value.compacted(),
        )

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {}
        if self.context_id is not None:
            wire["contextId"] = self.context_id
        if self.context_kind is not None:
            wire["contextKind"] = self.context_kind
        wire["key"] = self.key
        if self.type is not None:
            wire["type"] = self.type
        wire["defaultValue"] = self.default_value.to_wire()
        wire["requestedType"] = self.requested_type
        wire["evaluatedValue"] = self.evaluated_value.to_wire()
        if self.evaluated_value_id is not None:
            wire["evaluatedValueId"] = self.evaluated_value_id
        wire["usedDefault"] = self.used_default
        wire["evaluationReason"] = self.evaluation_reason
        if self.rule_id is not None:
            wire["ruleId"] = self.rule_id
        if self.share_id is not None:
            wire["shareId"] = self.share_id
        if self.variation_id is not None:
            wire["variationId"] = self.variation_id
        return wire


def render_value(value: ConfigValue, config_type: ConfigType | None = None) -> str:
    if _is_json(value, config_type):
        try:
            return to_compact_json(value)
        except TypeError:
            # A default the caller built out of something JSON cannot represent is still worth
            # counting, so fall back to however the value describes itself.
            return str(value)
    return to_json_string(value)


def value_id_for(value: ConfigValue, config_type: ConfigType | None = None) -> str:
    return generate_value_id(render_value(value, config_type))


def _is_json(value: ConfigValue, config_type: ConfigType | None) -> bool:
    # An evaluation that found no config state has no declared type, so the value itself is all
    # there is to go on.
    return config_type == "json" or (config_type is None and isinstance(value, (dict, list)))


def _is_short_enough_to_report_as_text(text: str) -> bool:
    return (
        len(text) <= CONFIG_VALUE_MAX_LENGTH and _length_in_utf16_code_units(text) <= CONFIG_VALUE_MAX_LENGTH
    )


def _length_in_utf16_code_units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // _BYTES_PER_UTF16_CODE_UNIT
