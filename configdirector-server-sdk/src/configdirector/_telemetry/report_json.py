from __future__ import annotations

import json
from typing import Any

__all__ = ["to_report_json"]


def to_report_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
