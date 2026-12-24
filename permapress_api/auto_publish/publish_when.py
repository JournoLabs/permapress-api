"""Mail-style When predicate (0130). Mirrors packages/app feedMapWhen.ts."""

from __future__ import annotations

from typing import Any

WHEN_OPS = frozenset(
    {"is", "is-not", "contains", "not-contains", "empty", "not-empty"},
)


class InvalidPublishWhenError(ValueError):
    """Closed-set validation failed."""


def _needs_value(op: str) -> bool:
    return op not in {"empty", "not-empty"}


def empty_publish_when() -> dict[str, Any]:
    return {"join": "all", "conditions": []}


def _parse_condition(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        msg = "publishWhen condition must be an object"
        raise InvalidPublishWhenError(msg)
    field = item.get("field")
    op = item.get("op")
    if not isinstance(field, str) or not field.strip():
        msg = "publishWhen condition needs a field"
        raise InvalidPublishWhenError(msg)
    if not isinstance(op, str) or op not in WHEN_OPS:
        msg = "publishWhen condition has an unknown comparison"
        raise InvalidPublishWhenError(msg)
    cond: dict[str, Any] = {"field": field.strip(), "op": op}
    if _needs_value(op):
        value = item.get("value", "")
        cond["value"] = value if isinstance(value, str) else ""
    return cond


def parse_publish_when(raw: Any) -> dict[str, Any]:
    if raw is None or raw == {}:
        return empty_publish_when()
    if not isinstance(raw, dict):
        msg = "publishWhen must be an object"
        raise InvalidPublishWhenError(msg)
    join = raw.get("join", "all")
    if join not in {"all", "any"}:
        msg = "publishWhen.join must be all or any"
        raise InvalidPublishWhenError(msg)
    conditions_raw = raw.get("conditions", [])
    if conditions_raw is None:
        conditions_raw = []
    if not isinstance(conditions_raw, list):
        msg = "publishWhen.conditions must be a list"
        raise InvalidPublishWhenError(msg)
    return {
        "join": join,
        "conditions": [_parse_condition(item) for item in conditions_raw],
    }


def is_when_active(when: dict[str, Any] | None) -> bool:
    return bool(when and when.get("conditions"))


def _rss_field_key(rss_source_id: str) -> str:
    if rss_source_id.startswith("rss-"):
        return rss_source_id[4:]
    return rss_source_id


def _normalize_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, list):
        return ", ".join(
            part for part in (_normalize_text(item) for item in value) if part
        )
    if isinstance(value, dict):
        for key in ("_", "value", "#text", "url", "href"):
            inner = value.get(key)
            if isinstance(inner, str) and inner.strip():
                return inner
    return ""


def item_field_value(item: dict[str, Any], field: str) -> str:
    keys = [field]
    stripped = _rss_field_key(field)
    if stripped != field:
        keys.append(stripped)
    else:
        keys.append(f"rss-{field}")
    for key in keys:
        if key in item:
            return _normalize_text(item[key])
    return ""


def _condition_matches(cond: dict[str, Any], item: dict[str, Any]) -> bool:
    raw = item_field_value(item, str(cond.get("field") or ""))
    value = str(cond.get("value") or "")
    op = cond.get("op")
    left = raw.lower()
    right = value.lower()
    if op == "is":
        return left == right
    if op == "is-not":
        return left != right
    if op == "contains":
        return right in left
    if op == "not-contains":
        return right not in left
    if op == "empty":
        return raw.strip() == ""
    return raw.strip() != ""


def unmet_conditions(when: dict[str, Any] | None, item: dict[str, Any]) -> list[int]:
    """The conditions that leave the item out, by index; empty when it matches.

    With join "any" a mismatch means none matched, so every condition is listed.
    """
    parsed = parse_publish_when(when) if when else empty_publish_when()
    conditions = parsed["conditions"]
    unmet = [i for i, c in enumerate(conditions) if not _condition_matches(c, item)]
    if parsed["join"] == "any" and len(unmet) < len(conditions):
        return []
    return unmet


def item_matches_when(when: dict[str, Any] | None, item: dict[str, Any]) -> bool:
    return not unmet_conditions(when, item)
