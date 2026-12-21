"""Staff's Re-publish dry run: discovery and Inspect on a fixture site, no link-back.

Only hosts in ``FEED_INGEST_ALLOW_HOSTS`` (the fixture sites) are read, so the
link-back is skipped and no Premium is needed. The migration is marked
``dry_run`` and is never sealed.

With ``--wait``, ``--approve`` approves the first N selected posts by date (or
``all``) with a blank signature and runs Run test on each: every run stays
``Tested`` and nothing reaches the publish queue. ``--map`` writes a map to the dry
run's own pipeline, never an author's. ``--truth`` prints migration_report's
sections against a fixture's truth file.
"""

from __future__ import annotations

import json
import math
import time
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.utils import timezone

from permapress_api.auto_publish.management.commands.migration_report import lines
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationApproval
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.site_migration import discovery
from permapress_api.auto_publish.site_migration import inspect
from permapress_api.auto_publish.site_migration import trial
from permapress_api.auto_publish.site_migration.approval import list_hash
from permapress_api.auto_publish.site_migration.approval import resolve_selection
from permapress_api.auto_publish.site_migration.fetching import HostBusyError
from permapress_api.auto_publish.site_migration.report import build_report
from permapress_api.auto_publish.site_migration.urls import ScopeRefusedError
from permapress_api.auto_publish.site_migration.urls import scope_for
from permapress_api.auto_publish.site_migration.views import counts

DRY_RUN_WALLET = "0x" + "0" * 40
DRY_RUN_PUBLICATION = "0x" + "0" * 64
PASS_SECONDS = 45


class Command(BaseCommand):
    help = "Run Re-publish discovery and Inspect on a fixture site, without sealing."

    def add_arguments(self, parser) -> None:
        parser.add_argument("source_url")
        parser.add_argument("--pipeline", type=int)
        parser.add_argument("--wallet")
        parser.add_argument("--publication")
        parser.add_argument(
            "--wait",
            action="store_true",
            help="Run discovery and Inspect here instead of queueing them.",
        )
        parser.add_argument(
            "--approve",
            help="With --wait: approve the first N selected posts by date, or all, "
            "and Run test on each. Nothing seals.",
        )
        parser.add_argument(
            "--map",
            help="A map document to write to the dry run's pipeline",
        )
        parser.add_argument("--truth", help="The fixture site's /_truth.json, saved")

    def _scope(self, source_url: str) -> str:
        try:
            scope = scope_for(source_url)
        except ScopeRefusedError as exc:
            raise CommandError(exc.reason) from exc
        host = (urlsplit(scope).hostname or "").lower()
        allowed = {h.strip().lower() for h in settings.FEED_INGEST_ALLOW_HOSTS}
        if host not in allowed:
            msg = (
                f"{host} isn't in FEED_INGEST_ALLOW_HOSTS. A dry run reads only the "
                "fixture sites; an author's own site goes through the link-back."
            )
            raise CommandError(msg)
        return scope

    def _pipeline(self, pk: int | None) -> FeedPipeline | None:
        if pk is None:
            return None
        pipeline = FeedPipeline.objects.on_this_chain().filter(pk=pk).first()
        if pipeline is None:
            msg = f"No pipeline {pk} on this chain."
            raise CommandError(msg)
        return pipeline

    def handle(self, *args, **options) -> None:
        scope = self._scope(options["source_url"])
        approve = self._approve_count(options)
        document = self._read_json(options.get("map"), "map")
        truth = self._read_json(options.get("truth"), "truth file")
        pipeline = self._pipeline(options["pipeline"])
        wallet = options["wallet"] or (
            pipeline.wallet_address if pipeline else DRY_RUN_WALLET
        )
        publication = options["publication"] or (
            pipeline.publication_seed_uid if pipeline else DRY_RUN_PUBLICATION
        )
        if document is not None and wallet != DRY_RUN_WALLET:
            msg = (
                "--map won't write to an author's pipeline. Leave out --pipeline and "
                "--wallet, and the dry run makes its own."
            )
            raise CommandError(msg)
        now = timezone.now()
        m = Migration.objects.create(
            wallet_address=wallet,
            pipeline=pipeline,
            publication_seed_uid=publication,
            source_url=options["source_url"],
            scope=scope,
            dry_run=True,
            linkback_state=Migration.LinkbackState.PASSED,
            linkback_checked_at=now,
            verified_at=now,
            status=Migration.Status.DISCOVERING,
        )
        self.stdout.write(f"Re-publish {m.pk} · {scope} · dry run")
        if not options["wait"]:
            discovery.start_discovery(m)
            self.stdout.write("Discovery queued; Inspect follows it.")
            return
        if self._discover(m):
            self._inspect(m)
        m.refresh_from_db()
        if m.status == Migration.Status.READY:
            self._past_inspect(m, document, approve)
        m.refresh_from_db()
        self._report(m)
        if truth is not None:
            for line in lines(build_report(m, truth, None)):
                self.stdout.write(line)

    def _past_inspect(
        self,
        m: Migration,
        document: dict[str, Any] | None,
        approve: int | None,
    ) -> None:
        if document is not None:
            self._write_map(m, document)
        if approve is not None:
            self._approve_and_test(m, approve)

    def _approve_count(self, options: dict[str, Any]) -> int | None:
        """None without --approve; 0 for all."""
        raw = options.get("approve")
        if raw is None:
            return None
        if not options["wait"]:
            msg = "--approve needs --wait: it tests each post here."
            raise CommandError(msg)
        if raw == "all":
            return 0
        if not raw.isdigit() or int(raw) < 1:
            msg = "--approve takes a number of posts, or all."
            raise CommandError(msg)
        return int(raw)

    def _read_json(self, path: str | None, what: str) -> Any:
        if not path:
            return None
        try:
            return json.loads(Path(path).read_text())
        except (OSError, ValueError) as exc:
            msg = f"Can't read the {what}: {exc}"
            raise CommandError(msg) from exc

    def _write_map(self, m: Migration, document: dict[str, Any]) -> None:
        pipeline = m.pipeline
        assert pipeline is not None
        pipeline.mapping_document = document
        pipeline.mapping_updated_at = timezone.now()
        pipeline.save(update_fields=["mapping_document", "mapping_updated_at"])

    def _approve_and_test(self, m: Migration, count: int) -> None:
        """An approval with no signature, then Run test on each post; none seals."""
        oldest = datetime.max.replace(tzinfo=UTC)
        cands = sorted(
            resolve_selection(m),
            key=lambda c: (c.date_published or oldest, c.pk),
        )
        if count:
            cands = cands[:count]
        now = timezone.now()
        approval = MigrationApproval.objects.create(
            migration=m,
            list_hash=list_hash(c.canonical_url for c in cands),
            candidate_ids=[c.pk for c in cands],
            message=f"Dry run: {len(cands)} posts, not signed.",
            issued_at=now,
        )
        MigrationCandidate.objects.filter(pk__in=[c.pk for c in cands]).update(
            state=MigrationCandidate.State.APPROVED,
            approval=approval,
        )
        Migration.objects.filter(pk=m.pk).update(
            approved_count=len(cands),
            approved_at=now,
        )
        self.stdout.write(f"approved {len(cands)}")
        fetcher = trial.Fetcher()
        held = 0
        for c in cands:
            run, _bag, missing = self._test(m, c, fetcher)
            held += bool(missing)
            MigrationCandidate.objects.filter(pk=c.pk).update(
                run=run,
                state=MigrationCandidate.State.QUEUED,
            )
        self.stdout.write(f"tested {len(cands)}, would hold {held}")

    def _test(self, m: Migration, c: MigrationCandidate, fetcher: trial.Fetcher):
        while True:
            try:
                return trial.test_candidate(m, c, fetcher)
            except HostBusyError as exc:
                time.sleep(max(1, math.ceil(exc.retry_in)))

    def _discover(self, m: Migration) -> bool:
        m.discovery_cursor = discovery.initial_cursor()
        m.save(update_fields=["discovery_cursor", "updated_at"])
        fetcher = discovery.Fetcher()
        while True:
            try:
                done = discovery.run_discovery(
                    m,
                    fetcher,
                    time.monotonic() + PASS_SECONDS,
                )
            except discovery.SiteUnreadableError as exc:
                discovery.fail(m, exc)
                return False
            except HostBusyError as exc:
                time.sleep(max(1, math.ceil(exc.retry_in)))
                continue
            if done:
                return discovery.finish(m)

    def _inspect(self, m: Migration) -> None:
        fetcher = inspect.Fetcher()
        while True:
            wait = inspect.inspect_pass(m, fetcher, time.monotonic() + PASS_SECONDS)
            if wait is None:
                return
            if wait > 0:
                time.sleep(math.ceil(wait))

    def _report(self, m: Migration) -> None:
        self.stdout.write(f"status {m.status}")
        if m.failure:
            self.stdout.write(f"  {m.failure}")
        if m.pipeline_id:
            self.stdout.write(f"pipeline {m.pipeline_id}")
        self.stdout.write("sources (found / added):")
        for entry in m.discovery_log:
            line = (
                f"  {entry.get('source')} {entry.get('found', 0)} / "
                f"{entry.get('added', 0)}"
            )
            if entry.get("url"):
                line += f"  {entry['url']}"
            self.stdout.write(line)
            if entry.get("error"):
                self.stdout.write(f"    error: {entry['error']}")
        c = counts(m)
        self.stdout.write("candidates:")
        self.stdout.write(f"  found {c['found']}")
        self.stdout.write(f"  inspected {c['inspected']}")
        for reason, n in sorted(c["excluded"].items()):
            self.stdout.write(f"  {reason or 'excluded'} {n}")
        self.stdout.write(f"  total {c['total']}")
        access: dict[str, int] = {}
        for value in m.candidates.values_list("access", flat=True):
            access[value or "none"] = access.get(value or "none", 0) + 1
        self.stdout.write(
            "access: " + ", ".join(f"{k} {n}" for k, n in sorted(access.items())),
        )
