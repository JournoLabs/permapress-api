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


def _post_properties() -> dict[str, dict]:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    models = schema["models"]
    post = (
        next(m for m in models if m.get("name") == "Post")
        if isinstance(models, list)
        else models["Post"]
    )
    properties = post["properties"]
    if isinstance(properties, list):
        return {p["name"]: p for p in properties}
    return properties


def test_every_map_target_is_a_post_property():
    properties = _post_properties()
    missing = [t["name"] for t in POST_FEED_MAP_TARGETS if t["name"] not in properties]
    assert missing == []


def test_publication_is_a_post_property():
    # compose_property_bag sets it from the pipeline, not from the map.
    assert "publication" in _post_properties()
