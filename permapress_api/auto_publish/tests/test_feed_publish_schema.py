"""feed-publish seals with its copy of the SPA's seedSchema.json.

The copy must hold every map target. Seed 0.7.4's Item.create rejects a key the model
doesn't have (0.7.2 dropped it silently), so a target missing from the copy fails every
run that maps it.
"""

from __future__ import annotations

import json

from django.conf import settings

from permapress_api.auto_publish.constants import POST_FEED_MAP_TARGETS

SCHEMA_PATH = settings.BASE_DIR / "services" / "feed-publish" / "seedSchema.json"


def _properties(model: str) -> dict[str, dict]:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    models = schema["models"]
    found = (
        next(m for m in models if m.get("name") == model)
        if isinstance(models, list)
        else models[model]
    )
    properties = found["properties"]
    if isinstance(properties, list):
        return {p["name"]: p for p in properties}
    return properties


def test_every_map_target_is_a_post_property():
    properties = _properties("Post")
    missing = [t["name"] for t in POST_FEED_MAP_TARGETS if t["name"] not in properties]
    assert missing == []


def test_publication_is_a_post_property():
    # compose_property_bag sets it from the pipeline, not from the map.
    assert "publication" in _properties("Post")


def test_a_stand_ins_fields_are_identity_properties():
    # stand_ins.py publishes these two (permapress 0246, 0251).
    identity = _properties("Identity")
    assert "displayName" in identity
    assert identity["keptFor"]["ref"] == "Publication"


def test_a_publication_has_the_apps_address_fields():
    publication = _properties("Publication")
    assert publication["canonicalHome"]["dataType"] == "text"
    assert publication["homeAddress"]["dataType"] == "text"
