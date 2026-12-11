from __future__ import annotations

from typing import Any, Literal

from ..types import Context
from .report_json import to_report_json

__all__ = ["ContextSizeLimitReason", "first_size_limit_passed_by"]

ContextSizeLimitReason = Literal["identifier-too-long", "name-too-long", "traits-too-large"]

_IDENTIFIER_MAXIMUM_CHARACTERS = 256
_NAME_MAXIMUM_CHARACTERS = 256
_TRAITS_MAXIMUM_JSON_BYTES = 65_536


def first_size_limit_passed_by(context: Context) -> ContextSizeLimitReason | None:
    if _has_more_characters_than(_IDENTIFIER_MAXIMUM_CHARACTERS, context.id):
        return "identifier-too-long"
    if _has_more_characters_than(_NAME_MAXIMUM_CHARACTERS, context.name):
        return "name-too-long"
    if _has_more_json_bytes_than(_TRAITS_MAXIMUM_JSON_BYTES, context.traits):
        return "traits-too-large"
    return None


def _has_more_characters_than(maximum_characters: int, text: str | None) -> bool:
    return isinstance(text, str) and len(text) > maximum_characters


def _has_more_json_bytes_than(maximum_bytes: int, traits: dict[str, Any] | None) -> bool:
    try:
        traits_json = to_report_json(traits)
    except Exception:
        return False
    return len(traits_json.encode("utf-8", "replace")) > maximum_bytes
