"""migration_report: staff's numbers for one Re-publish, against the fixture's truth."""

from __future__ import annotations

import json
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from io import StringIO
from unittest import mock

import pytest
from django.core.management import CommandError
from django.core.management import call_command

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.site_migration.report import build_report
from permapress_api.auto_publish.site_migration.report import html_text
from permapress_api.auto_publish.site_migration.report import image_count
from permapress_api.auto_publish.site_migration.report import text_similarity

pytestmark = pytest.mark.django_db

Source = MigrationCandidate.Source
State = MigrationCandidate.State
T0 = datetime(2026, 12, 1, tzinfo=UTC)


def truth_post(slug, *, kind="post", aliases=(), **extra):
    return {
        "url": f"https://ghost.test/{slug}/",
        "canonicalUrl": f"https://ghost.test/{slug}/",
        "aliases": list(aliases),
        "title": extra.get("title", slug),
        "datePublished": extra.get("datePublished"),
        "authors": extra.get("authors", ["Ada Lovelace"]),
        "access": extra.get("access", "public"),
        "kind": kind,
        "text": extra.get("text", ""),
        "images": extra.get("images", []),
    }


def only(m, *slugs):
    """Keep only these of ready_migration's candidates."""
    m.candidates.exclude(
        canonical_url__in=[f"https://ghost.test/{s}" for s in slugs],
    ).delete()


def cand(m, slug):
    return m.candidates.get(canonical_url=f"https://ghost.test/{slug}")


def sealed_run(m, slug, *, html="", gas=None, bytes_=None, times=None):  # noqa: PLR0913
    c = cand(m, slug)
    run = FeedItemRun.objects.create(
        pipeline=m.pipeline,
        migration=m,
        item_key=c.canonical_url,
        status=FeedItemRun.Status.SEALED,
        raw_item={"content:encoded": html},
        nonce_from_block=100,
        nonce_sender="0x" + "a" * 40,
    )
    created, queued, publishing, sealed = times or (T0, T0, T0, T0)
    FeedItemRun.objects.filter(pk=run.pk).update(
        created_at=created,
        queued_at=queued,
        publishing_at=publishing,
    )
    MigrationCandidate.objects.filter(pk=c.pk).update(
        run=run,
        state=State.QUEUED,
        sealed_at=sealed,
        gas_used=gas,
        bytes_uploaded=bytes_,
    )
    return run


def test_similarity_is_token_f1():
    assert text_similarity("a b c", "a b c") == 1.0
    assert text_similarity("a b", "a c") == 0.5  # noqa: PLR2004
    assert text_similarity("", "") == 1.0
    assert text_similarity("A, b!", "a b") == 1.0
    assert text_similarity("a", "") == 0.0


def test_html_text_and_images():
    html = "<p>One <b>two</b></p><img src=a.png><figure><img src=b.png></figure>"
    assert html_text(html).split() == ["One", "two"]
    assert image_count(html) == 2  # noqa: PLR2004


def test_recall_and_precision_against_a_small_truth(ready_migration):
    m = ready_migration
    only(m, "post-1", "post-2", "undated")
    truth = {
        "posts": [
            truth_post("post-1"),
            truth_post("post-2"),
            truth_post("post-9"),
            truth_post("about", kind="not-a-post"),
        ],
    }
    d = build_report(m, truth, None)["discovery"]
    assert d["overall"]["recall"] == pytest.approx(2 / 3)
    assert d["overall"]["precision"] == pytest.approx(2 / 3)
    assert d["bySource"]["sitemap"]["recall"] == pytest.approx(2 / 3)
    assert d["bySource"]["sitemap"]["precision"] == 1.0
    assert d["bySource"]["crawl"]["precision"] == 0.0


def test_an_alias_counts_as_its_post(ready_migration):
    m = ready_migration
    only(m, "post-1")
    truth = {
        "posts": [
            truth_post("first", aliases=["https://ghost.test/post-1/"]),
        ],
    }
    d = build_report(m, truth, None)["discovery"]
    assert d["overall"]["recall"] == 1.0
    assert d["overall"]["precision"] == 1.0


def test_no_truth_leaves_discovery_and_inspect_null(ready_migration):
    report = build_report(ready_migration, None, None)
    assert report["discovery"] is None
    assert report["inspect"] is None


def test_inspect_accuracy_per_field(ready_migration):
    m = ready_migration
    only(m, "post-1", "post-2")
    MigrationCandidate.objects.filter(pk=cand(m, "post-2").pk).update(
        access=MigrationCandidate.Access.UNKNOWN,
    )
    truth = {
        "posts": [
            truth_post(
                "post-1",
                title="Post 1",
                datePublished="2021-01-01T09:00:00.000Z",
                access="paywalled",
            ),
            truth_post(
                "post-2",
                title="Wrong",
                datePublished="2021-01-02T09:00:00.000Z",
                authors=["Someone Else"],
            ),
        ],
    }
    i = build_report(m, truth, None)["inspect"]
    assert i["title"] == {"correct": 1, "compared": 2, "accuracy": 0.5}
    assert i["date"]["accuracy"] == 1.0
    assert i["authors"]["accuracy"] == 0.5  # noqa: PLR2004
    # Paywalled read as public is wrong; public read as unknown counts.
    assert i["access"] == {"correct": 1, "compared": 2, "accuracy": 0.5}


def test_extraction_compares_text_and_images(ready_migration):
    m = ready_migration
    only(m, "post-1", "post-2")
    sealed_run(m, "post-1", html="<p>a b c</p><img src=x>")
    sealed_run(m, "post-2", html="<p>a b</p>")
    truth = {
        "posts": [
            truth_post("post-1", text="a b c", images=[{"url": "x"}, {"url": "y"}]),
            truth_post("post-2", text="a c"),
        ],
    }
    e = build_report(m, truth, None)["extraction"]
    assert e["similarity"]["min"] == 0.5  # noqa: PLR2004
    assert e["similarity"]["p50"] == 0.75  # noqa: PLR2004
    assert e["images"]["min"] == 0.5  # noqa: PLR2004


def test_times_have_p50_and_p95(ready_migration):
    m = ready_migration
    only(m, "post-1", "post-2")
    for n, slug in enumerate(("post-1", "post-2"), start=1):
        sealed_run(
            m,
            slug,
            times=(
                T0,
                T0 + timedelta(seconds=n),
                T0 + timedelta(seconds=10 * n),
                T0 + timedelta(seconds=100 * n),
            ),
        )
        MigrationCandidate.objects.filter(pk=cand(m, slug).pk).update(
            discovered_at=m.verified_at + timedelta(seconds=n),
            extracted_ms=1000 * n,
        )
    t = build_report(m, None, None)["time"]
    assert t["discover"] == {"p50": 1.5, "p95": 2.0, "n": 2}
    assert t["inspect"]["p50"] == 0.04  # noqa: PLR2004
    assert t["extract"] == {"p50": 1.5, "p95": 2.0, "n": 2}
    assert t["map"] == {"p50": 1.5, "p95": 2.0, "n": 2}
    assert t["queue"] == {"p50": 13.5, "p95": 18.0, "n": 2}
    assert t["publish"] == {"p50": 135.0, "p95": 180.0, "n": 2}


def test_missing_gas_is_read_once_and_saved(ready_migration):
    m = ready_migration
    only(m, "post-1", "post-2")
    sealed_run(m, "post-1", gas=500, bytes_=1000)
    run = sealed_run(m, "post-2", bytes_=3000)
    read_gas = mock.Mock(return_value=700)
    cost = build_report(m, None, read_gas)["cost"]
    read_gas.assert_called_once_with(
        managed_address="0x" + "a" * 40,
        nonce_key=run.nonce_key,
        from_block=100,
    )
    assert cost["totals"] == {"posts": 2, "bytes": 4000, "gas": 1200}
    assert cost["perPost"] == {"bytes": 2000, "gas": 600}
    assert cand(m, "post-2").gas_used == 700  # noqa: PLR2004
    build_report(m, None, read_gas)
    read_gas.assert_called_once()


def test_gas_that_cant_be_read_stays_missing(ready_migration):
    m = ready_migration
    only(m, "post-1")
    sealed_run(m, "post-1", bytes_=10)
    cost = build_report(m, None, mock.Mock(side_effect=RuntimeError("down")))["cost"]
    assert cost["totals"]["gas"] == 0
    assert cost["gasMissing"] == 1
    assert cand(m, "post-1").gas_used is None


def test_failures_count_reasons_and_run_errors(ready_migration):
    m = ready_migration
    only(m, "post-1", "post-2", "post-3")
    MigrationCandidate.objects.filter(pk=cand(m, "post-1").pk).update(
        state=State.EXCLUDED,
        excluded_reason=MigrationCandidate.Reason.PAYWALLED,
    )
    for slug in ("post-2", "post-3"):
        run = FeedItemRun.objects.create(
            pipeline=m.pipeline,
            migration=m,
            item_key=slug,
            status=FeedItemRun.Status.FAILED,
            error="ghost.test kept asking us to wait.",
        )
        MigrationCandidate.objects.filter(pk=cand(m, slug).pk).update(run=run)
    f = build_report(m, None, None)["failures"]
    assert f["excluded"] == {"paywalled": 1}
    assert f["runs"] == {"ghost.test kept asking us to wait.": 2}


def test_command_prints_and_stores_the_report(ready_migration, tmp_path):
    m = ready_migration
    only(m, "post-1")
    path = tmp_path / "truth.json"
    path.write_text(json.dumps({"posts": [truth_post("post-1", title="Post 1")]}))
    out = StringIO()
    call_command(
        "migration_report",
        str(m.pk),
        "--truth",
        str(path),
        "--no-gas",
        stdout=out,
    )
    text = out.getvalue()
    assert "Discovery" in text
    assert "recall" in text
    assert "Time" in text
    m = Migration.objects.get(pk=m.pk)
    assert m.report["discovery"]["overall"]["recall"] == 1.0
    assert m.reported_at is not None


def test_command_refuses_a_re_publish_on_another_chain(ready_migration):
    m = ready_migration
    Migration.objects.filter(pk=m.pk).update(chain_id=m.chain_id + 1)
    with pytest.raises(CommandError, match=rf"^No Re-publish {m.pk} on this chain\.$"):
        call_command("migration_report", str(m.pk), "--no-gas", stdout=StringIO())
    assert Migration.objects.get(pk=m.pk).reported_at is None


def _feed_publish(responses, sent):
    import httpx  # noqa: PLC0415

    real_client = httpx.Client

    def handler(request):
        sent.append({"path": request.url.path, **json.loads(request.content)})
        return responses.pop(0)

    transport = httpx.MockTransport(handler)
    return mock.patch(
        "permapress_api.auto_publish.publish_client.httpx.Client",
        side_effect=lambda **kw: real_client(transport=transport, **kw),
    )


def test_read_gas_asks_feed_publish():
    import httpx  # noqa: PLC0415

    from permapress_api.auto_publish.publish_client import read_gas  # noqa: PLC0415

    sent: list[dict] = []
    answers = [
        httpx.Response(200, json={"outcome": "sealed", "gasUsed": "123456"}),
        httpx.Response(200, json={"outcome": "retry"}),
        httpx.Response(502, json={"error": "rpc down"}),
    ]
    with _feed_publish(answers, sent):
        args = {
            "managed_address": "0x" + "a" * 40,
            "nonce_key": "run:1:1",
            "from_block": 7,
        }
        assert read_gas(**args) == 123456  # noqa: PLR2004
        assert read_gas(**args) is None
        with pytest.raises(RuntimeError, match="rpc down"):
            read_gas(**args)
    assert sent[0]["path"] == "/gas"
    assert sent[0]["nonceKey"] == "run:1:1"
    assert sent[0]["fromBlock"] == 7  # noqa: PLR2004


def test_report_labels_bytes_as_a_lower_bound(ready_migration):
    from permapress_api.auto_publish.management.commands.migration_report import _cost  # noqa: PLC0415

    m = ready_migration
    only(m, "post-1")
    sealed_run(m, "post-1", gas=500, bytes_=1000)
    cost = build_report(m, None, None)["cost"]
    # Seed reports no upload size yet: what feed-publish sent is all it knows.
    assert cost["bytesUploadedIsLowerBound"] is True
    printed = "\n".join(_cost(cost))
    assert "bytes sent (lower bound)" in printed
