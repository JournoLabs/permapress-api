from __future__ import annotations

import io
import json
from pathlib import Path
from unittest import mock

import pytest
from django.core.management import CommandError
from django.core.management import call_command

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationApproval
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.site_migration import discovery
from permapress_api.auto_publish.site_migration import inspect
from permapress_api.auto_publish.site_migration.urls import canonicalize
from permapress_api.auto_publish.tests.conftest import MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.auto_publish.tests.fake_site import FakeFetcher

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("feed_parser")]

SITES = Path(__file__).parent / "fixtures" / "sites"


@pytest.fixture
def ghost(settings):
    dump = json.loads((SITES / "ghost.json").read_text())
    settings.FEED_INGEST_ALLOW_HOSTS = [dump["host"], "other.test"]
    return dump


def run(*args: str) -> str:
    out = io.StringIO()
    call_command("migration_dry_run", *args, stdout=out)
    return out.getvalue()


def test_the_dry_run_finds_every_truth_post_and_prints_counts(ghost):
    f = FakeFetcher.from_dump(ghost)
    with (
        mock.patch.object(discovery, "Fetcher", return_value=f),
        mock.patch.object(inspect, "Fetcher", return_value=f),
    ):
        out = run(ghost["base"], "--wait")
    m = Migration.objects.get()
    assert m.dry_run
    assert m.linkback_state == Migration.LinkbackState.PASSED
    assert m.verified_by_url == ""
    assert m.verified_at is not None
    assert m.status == Migration.Status.READY
    posts = {
        canonicalize(p["canonicalUrl"], m.scope)
        for p in ghost["truth"]["posts"]
        if p["kind"] == "post"
    }
    have = set(m.candidates.values_list("canonical_url", flat=True))
    assert posts <= have
    assert f"Re-publish {m.pk}" in out
    assert f"total {len(have)}" in out
    for entry in m.discovery_log:
        assert entry["source"] in out
    feed = next(e for e in m.discovery_log if e["source"] == "feed-page")
    assert feed["found"] > 0
    # The fake serves no Inspect data, so every candidate is unreadable here.
    assert f"unreadable {len(have)}" in out


def test_without_wait_discovery_is_queued(ghost):
    with mock.patch(
        "permapress_api.auto_publish.tasks.discover_migration.delay",
    ) as delay:
        out = run(ghost["base"])
    m = Migration.objects.get()
    delay.assert_called_once_with(m.pk)
    assert m.status == Migration.Status.DISCOVERING
    assert "queued" in out


def test_a_host_outside_the_allow_list_is_refused(ghost):
    with pytest.raises(CommandError, match="FEED_INGEST_ALLOW_HOSTS"):
        run("https://ghost.example.com/")
    assert not Migration.objects.exists()


def test_a_bad_address_is_refused(ghost):
    with pytest.raises(CommandError, match="http or https"):
        run("ftp://other.test/")


def test_the_pipeline_names_the_wallet_and_publication(ghost):
    pipeline = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://other.test/rss/",
    )
    with mock.patch("permapress_api.auto_publish.tasks.discover_migration.delay"):
        run("https://other.test/", "--pipeline", str(pipeline.pk))
    m = Migration.objects.get()
    assert m.pipeline == pipeline
    assert m.wallet_address == MIGRATION_WALLET
    assert m.publication_seed_uid == MIGRATION_PUBLICATION


def test_an_unknown_pipeline_is_refused(ghost):
    with pytest.raises(CommandError, match="No pipeline"):
        run("https://other.test/", "--pipeline", "999")


def test_the_admin_lists_migrations_and_their_candidates(admin_client, migration):
    migration.candidates.create(
        url="https://ghost.test/a/",
        canonical_url="https://ghost.test/a",
        state="excluded",
        excluded_reason="paywalled",
    )
    page = admin_client.get(f"/admin/auto_publish/migration/{migration.pk}/change/")
    assert page.status_code == 200  # noqa: PLR2004
    assert "1 candidates</a>: found 0, inspected 0, paywalled 1" in page.text
    listing = admin_client.get(
        f"/admin/auto_publish/migrationcandidate/?migration__id__exact={migration.pk}",
    )
    assert listing.status_code == 200  # noqa: PLR2004
    assert "https://ghost.test/a" in listing.text


# --- plan 3: past Inspect -----------------------------------------------------------

DRY_RUN_WALLET = "0x" + "0" * 40
MAP_PATH = Path(__file__).parent / "fixtures" / "republish-map.json"


def readable(dump) -> FakeFetcher:
    """The dump's site, with every page answering Inspect and extract as a post."""
    f = FakeFetcher.from_dump(dump)
    for n, (url, p) in enumerate(sorted(f.pages.items()), start=1):
        if not isinstance(p, str) and p.status == 200 and "html" in p.content_type:  # noqa: PLR2004
            p.page = {
                "isPost": True,
                "title": f"Post {n}",
                "datePublished": f"2021-01-{(n % 28) + 1:02d}T09:00:00Z",
                "authors": ["Ada Lovelace"],
                "access": "public",
                "accessSignal": "",
                "wordEstimate": 300,
                "imageCount": 0,
                "feedUrls": [],
                "html": f"<p>Body of post {n}.</p>",
                "finalUrl": url,
            }
    return f


def test_dry_run_approve_tests_each_post_and_seals_nothing(ghost, sidecar):
    f = readable(ghost)
    with (
        mock.patch.object(discovery, "Fetcher", return_value=f),
        mock.patch.object(inspect, "Fetcher", return_value=f),
        mock.patch(
            "permapress_api.auto_publish.site_migration.trial.Fetcher",
            return_value=f,
        ),
        mock.patch(
            "permapress_api.auto_publish.tasks.publish_feed_item.delay",
        ) as publish,
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as mapped,
    ):
        out = run(ghost["base"], "--wait", "--approve", "5", "--map", str(MAP_PATH))
    m = Migration.objects.get()
    assert m.pipeline.wallet_address == DRY_RUN_WALLET
    assert m.pipeline.mapping_document == json.loads(MAP_PATH.read_text())
    approval = MigrationApproval.objects.get(migration=m)
    assert approval.signature == ""
    assert approval.signer == ""
    approved = list(m.candidates.filter(approval=approval))
    assert len(approved) == 5  # noqa: PLR2004
    for c in approved:
        assert c.state == MigrationCandidate.State.QUEUED
        assert c.run.status == FeedItemRun.Status.TESTED
        assert c.run.migration_id == m.pk
    assert not FeedItemRun.objects.exclude(status=FeedItemRun.Status.TESTED).exists()
    publish.assert_not_called()
    mapped.assert_not_called()
    assert "approved 5" in out


def test_dry_run_approve_all_takes_every_selected_post(ghost, sidecar):
    f = readable(ghost)
    with (
        mock.patch.object(discovery, "Fetcher", return_value=f),
        mock.patch.object(inspect, "Fetcher", return_value=f),
        mock.patch(
            "permapress_api.auto_publish.site_migration.trial.Fetcher",
            return_value=f,
        ),
    ):
        run(ghost["base"], "--wait", "--approve", "all", "--map", str(MAP_PATH))
    m = Migration.objects.get()
    assert m.candidates.filter(state=MigrationCandidate.State.QUEUED).count() > 5  # noqa: PLR2004
    assert not m.candidates.filter(state=MigrationCandidate.State.APPROVED).exists()


def test_dry_run_approve_needs_wait(ghost):
    with pytest.raises(CommandError, match="--wait"):
        run(ghost["base"], "--approve", "3")
    assert not Migration.objects.exists()


def test_dry_run_map_is_refused_on_an_authors_pipeline(ghost):
    pipeline = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://other.test/rss/",
        mapping_document={"mappings": []},
    )
    with pytest.raises(CommandError, match="author's pipeline"):
        run(
            "https://other.test/",
            "--pipeline",
            str(pipeline.pk),
            "--wait",
            "--map",
            str(MAP_PATH),
        )
    pipeline.refresh_from_db()
    assert pipeline.mapping_document == {"mappings": []}
    assert not Migration.objects.exists()


def test_dry_run_truth_prints_the_report(ghost, tmp_path):
    f = readable(ghost)
    truth = tmp_path / "truth.json"
    truth.write_text(json.dumps(ghost["truth"]))
    with (
        mock.patch.object(discovery, "Fetcher", return_value=f),
        mock.patch.object(inspect, "Fetcher", return_value=f),
    ):
        out = run(ghost["base"], "--wait", "--truth", str(truth))
    assert "Discovery" in out
    assert "recall" in out
    assert "Time (seconds)" in out
