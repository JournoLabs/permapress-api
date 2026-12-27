"""``/api/migrations``: a Re-publish's link-back check and discovery.

Every endpoint answers 404 where the ``archive-migration`` flag isn't served, or
isn't on for the wallet where it is on for testers only; 401 without a billing JWT
(a support token is refused); 403 without Premium, except Cancel and the reads a lapsed
owner needs to see what they are cancelling: the list, the Re-publish, its candidates
and its tests.
"""

from __future__ import annotations

import base64
import binascii
import json
from datetime import date
from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any

import httpx
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count
from django.db.models import F
from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from permapress_api.auto_publish.authors import UNASSIGNED_CHOICES
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.services import parse_unassigned_author
from permapress_api.auto_publish.services import run_to_dict
from permapress_api.auto_publish.site_migration import approval
from permapress_api.auto_publish.site_migration import control
from permapress_api.auto_publish.site_migration import discovery
from permapress_api.auto_publish.site_migration import trial
from permapress_api.auto_publish.site_migration.extract import ExtractFailedError
from permapress_api.auto_publish.site_migration.extract import migration_raw_item
from permapress_api.auto_publish.site_migration.fetching import REQUEST_BUDGET_S
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.auto_publish.site_migration.fetching import HostBusyError
from permapress_api.auto_publish.site_migration.fetching import OverBudgetError
from permapress_api.auto_publish.site_migration.inspect import candidate_raw_item
from permapress_api.auto_publish.site_migration.inspect import held_name
from permapress_api.auto_publish.site_migration.inspect import refresh_when
from permapress_api.auto_publish.site_migration.linkback import issue_phrase
from permapress_api.auto_publish.site_migration.runs import feed_waiting
from permapress_api.auto_publish.site_migration.urls import ScopeRefusedError
from permapress_api.auto_publish.site_migration.urls import in_scope
from permapress_api.auto_publish.site_migration.urls import refuse_out_of_scope
from permapress_api.auto_publish.site_migration.urls import scope_for
from permapress_api.auto_publish.site_migration.urls import site_label
from permapress_api.billing.auth import RefusedError
from permapress_api.billing.auth import WalletAPIView
from permapress_api.billing.auth import json_object
from permapress_api.billing.entitlement import wallet_is_premium
from permapress_api.chain_rpc import ChainUnavailableError
from permapress_api.features import feature_on
from permapress_api.features import feature_served
from permapress_api.handles.chain import TargetRefusedError
from permapress_api.handles.chain import check_target

if TYPE_CHECKING:
    from rest_framework.request import Request

FLAG = "archive-migration"
CANDIDATES_LIMIT = 100
CANDIDATES_MAX = 500
# A migration in these states no longer holds its scope.
FINISHED = (
    Migration.Status.DONE,
    Migration.Status.CANCELLED,
    Migration.Status.FAILED,
)
# Extra sources may be added from the link-back's pass until the author approves.
SOURCES_OPEN = (
    Migration.Status.DISCOVERING,
    Migration.Status.INSPECTING,
    Migration.Status.READY,
)

# Run test reads the site and maps; nothing to test before Inspect or after the end.
TEST_REFUSED = (
    Migration.Status.VERIFYING,
    Migration.Status.DISCOVERING,
    Migration.Status.INSPECTING,
    Migration.Status.CANCELLED,
    Migration.Status.FAILED,
)

State = MigrationCandidate.State
Reason = MigrationCandidate.Reason
UNTESTABLE = (Reason.UNREADABLE, Reason.NOT_A_POST)


def _error(message: str, code: int, **extra: Any) -> Response:
    return Response({"error": message, **extra}, status=code)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def counts(migration: Migration) -> dict[str, Any]:
    rows = migration.candidates.values("state", "excluded_reason").annotate(
        n=Count("pk"),
    )
    found = inspected = total = 0
    excluded: dict[str, int] = {}
    for row in rows:
        total += row["n"]
        if row["state"] == State.FOUND:
            found += row["n"]
        elif row["state"] == State.INSPECTED:
            inspected += row["n"]
        elif row["state"] == State.EXCLUDED:
            reason = row["excluded_reason"]
            excluded[reason] = excluded.get(reason, 0) + row["n"]
    return {
        "found": found,
        "inspected": inspected,
        "excluded": excluded,
        "total": total,
    }


def selection_counts(m: Migration) -> dict[str, int]:
    selected = approval.selected_queryset(m)
    return {
        "selected": selected.count(),
        "undated": m.candidates.filter(
            state=State.INSPECTED,
            date_published__isnull=True,
        ).count(),
        "unknownPicked": selected.filter(
            access=MigrationCandidate.Access.UNKNOWN,
        ).count(),
    }


def migration_to_dict(m: Migration) -> dict[str, Any]:
    return {
        "id": m.pk,
        "status": m.status,
        "failure": m.failure,
        "sourceUrl": m.source_url,
        "scope": m.scope,
        "site": site_label(m.scope),
        "platform": m.platform,
        "pipelineId": m.pipeline_id,
        "feedUrl": (m.pipeline.feed_url or None) if m.pipeline else None,
        "publicationSeedUid": m.publication_seed_uid,
        "linkBack": {
            "state": m.linkback_state,
            "checkedAt": _iso(m.linkback_checked_at),
            "pages": m.linkback_pages,
            "verifiedAt": _iso(m.verified_at),
            "verifiedByUrl": m.verified_by_url,
            "error": m.linkback_error,
            "phrase": m.linkback_phrase,
            "phraseExpiresAt": _iso(m.linkback_phrase_expires_at),
        },
        "counts": counts(m),
        "discoveryLog": m.discovery_log,
        "selection": m.selection,
        "selectionCounts": selection_counts(m),
        # Null: the pipeline's rule for a name nobody assigned.
        "unassignedAuthor": m.unassigned_author or None,
        "unassignedAuthorRef": m.unassigned_author_ref or None,
        "unassignedAuthorName": m.unassigned_author_name or None,
        "pausedReason": m.paused_reason or None,
        "pausedAt": _iso(m.paused_at),
        "approvedCount": m.approved_count,
        "approvedAt": _iso(m.approved_at),
        "finishedAt": _iso(m.finished_at),
        "cancelledAt": _iso(m.cancelled_at),
        "progress": progress(m),
        "createdAt": _iso(m.created_at),
    }


ON_ITS_WAY = (
    FeedItemRun.Status.DETECTED,
    FeedItemRun.Status.MAPPED,
    FeedItemRun.Status.AWAITING_SIGNER,
    FeedItemRun.Status.PUBLISHING,
)


def progress(m: Migration) -> dict[str, Any]:
    """Where each approved post stands, for the Re-publish tab."""
    runs = FeedItemRun.objects.filter(migration=m).exclude(
        status=FeedItemRun.Status.TESTED,
    )
    by_status = dict(
        runs.values_list("status").annotate(n=Count("pk")).values_list("status", "n"),
    )

    def n(*statuses: str) -> int:
        return sum(by_status.get(s, 0) for s in statuses)

    duplicates = m.candidates.filter(
        state=State.EXCLUDED,
        excluded_reason=MigrationCandidate.Reason.DUPLICATE,
        approval__isnull=False,
    )
    sealed = Q(duplicate_of_run__status=FeedItemRun.Status.SEALED) | Q(
        duplicate_of_candidate__run__status=FeedItemRun.Status.SEALED,
    )

    return {
        "approved": m.approved_count,
        "waitingTurn": m.candidates.filter(state=State.APPROVED).count(),
        "publishing": n(*ON_ITS_WAY),
        "published": n(FeedItemRun.Status.SEALED),
        # A signed-for post another run holds: published, or waiting on that run.
        "alreadyPublished": duplicates.filter(sealed).count(),
        "waitingElsewhere": duplicates.exclude(sealed).count(),
        "waitingForYou": n(FeedItemRun.Status.HELD),
        "didntPublish": n(FeedItemRun.Status.FAILED, FeedItemRun.Status.SKIPPED),
        "lastPublishedAt": _iso(m.last_published_at),
        # A feed's post waits to publish: Re-publish posts go after it.
        "feedAhead": feed_waiting(m.chain_id),
    }


def _duplicate_of(c: MigrationCandidate, m: Migration) -> dict[str, Any] | None:
    other = c.duplicate_of_candidate
    if other is not None:
        run = other.run
        return {
            "runId": run.pk if run else None,
            "seedUid": run.seed_uid if run and run.seed_uid else None,
            "pipelineId": run.pipeline_id if run else m.pipeline_id,
            "by": "re-publish",
        }
    run = c.duplicate_of_run
    if run is None:
        return None
    by_migration = MigrationCandidate.objects.filter(run=run).exists()
    return {
        "runId": run.pk,
        "seedUid": run.seed_uid or None,
        "pipelineId": run.pipeline_id,
        "by": "re-publish" if by_migration else "auto-publish",
    }


def candidate_to_dict(
    c: MigrationCandidate,
    m: Migration,
    selected: set[int] | None = None,
) -> dict[str, Any]:
    return {
        "id": c.pk,
        "url": c.url,
        "canonicalUrl": c.canonical_url,
        "discoveredBy": c.discovered_by,
        "title": c.title,
        "datePublished": _iso(c.date_published),
        "authorNames": c.author_names,
        "wordEstimate": c.word_estimate,
        "featureImageUrl": c.feature_image_url,
        "access": c.access,
        "state": c.state,
        "excludedReason": c.excluded_reason,
        "inspectError": c.inspect_error,
        "heldName": held_name(c, m) if c.state != State.EXCLUDED else "",
        "duplicateOf": _duplicate_of(c, m),
        "selected": c.pk in selected if selected is not None else False,
        "approvalId": c.approval_id,
        "run": run_to_dict(c.run) if c.run else None,
    }


class MigrationView(WalletAPIView):
    """A ``/api/migrations`` endpoint: 404 wherever the flag isn't served (0291)."""

    def initial(self, request, *args, **kwargs):
        if not feature_served(FLAG):
            raise Http404
        super().initial(request, *args, **kwargs)

    def sign_in(self, request: Request) -> None:
        super().sign_in(request)
        if not feature_on(FLAG, self.wallet):
            raise RefusedError(_error("Not found", status.HTTP_404_NOT_FOUND))

    def premium_refusal(self) -> Response | None:
        if wallet_is_premium(self.wallet):
            return None
        return _error("Premium required", status.HTTP_403_FORBIDDEN)

    def owned(
        self,
        migration_id: int,
        *,
        lock: bool = False,
        premium: bool = True,
    ) -> tuple[Migration | None, Response | None]:
        refused = self.premium_refusal() if premium else None
        if refused:
            return None, refused
        qs = Migration.objects.on_this_chain().select_related("pipeline")
        if lock:
            qs = qs.select_for_update(of=("self",))
        m = qs.filter(pk=migration_id, wallet_address=self.wallet).first()
        if m is None:
            return None, _error("Not found", status.HTTP_404_NOT_FOUND)
        return m, None


class MigrationListView(MigrationView):
    def get(self, request: Request) -> Response:
        wallet = self.wallet
        qs = Migration.objects.on_this_chain().filter(wallet_address=wallet)
        raw = request.query_params.get("pipelineId")
        if raw is not None:
            if not raw.isdigit():
                return _error("pipelineId is a number", status.HTTP_400_BAD_REQUEST)
            qs = qs.filter(pipeline_id=int(raw))
        rows = qs.select_related("pipeline").order_by("-created_at", "-pk")
        return Response({"migrations": [migration_to_dict(m) for m in rows]})

    def post(self, request: Request) -> Response:  # noqa: PLR0911
        refused = self.premium_refusal()
        if refused:
            return refused
        wallet = self.wallet
        body = json_object(request)
        try:
            scope = scope_for(str(body.get("sourceUrl") or ""))
        except ScopeRefusedError as exc:
            return _error(exc.reason, status.HTTP_400_BAD_REQUEST)
        publication = str(body.get("publicationSeedUid") or "").strip()
        if not publication:
            return _error("publicationSeedUid is required", status.HTTP_400_BAD_REQUEST)
        refused = _publication_refused(wallet, publication)
        if refused:
            return refused
        pipeline = None
        if body.get("pipelineId") is not None:
            pipeline, err = _wallets_pipeline(wallet, body["pipelineId"], publication)
            if err:
                return err
        for other in (
            Migration.objects.on_this_chain()
            .filter(wallet_address=wallet)
            .exclude(status__in=FINISHED)
        ):
            if in_scope(scope, other.scope) and in_scope(other.scope, scope):
                return _error(
                    "This site already has a Re-publish.",
                    status.HTTP_409_CONFLICT,
                    migrationId=other.pk,
                )
        m = Migration(
            wallet_address=wallet,
            pipeline=pipeline,
            publication_seed_uid=publication,
            source_url=str(body["sourceUrl"]).strip(),
            scope=scope,
        )
        issue_phrase(m, timezone.now())
        m.save()
        return Response(migration_to_dict(m), status=status.HTTP_201_CREATED)


def _publication_refused(wallet: str, publication: str) -> Response | None:
    """The publication must be one the wallet (or its managed account) attested."""
    try:
        target = check_target(wallet, publication)
    except TargetRefusedError:
        target = None
    except ChainUnavailableError:
        return _error(
            "Couldn't read the chain to check that publication. Try again.",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if target is None or target.schema != "publication":
        return _error(
            "That publication isn't one of yours.",
            status.HTTP_400_BAD_REQUEST,
        )
    return None


def _wallets_pipeline(
    wallet: str,
    pipeline_id: Any,
    publication: str,
) -> tuple[FeedPipeline | None, Response | None]:
    refused = _error(
        "That Auto-publish isn't one of yours for this publication.",
        status.HTTP_400_BAD_REQUEST,
    )
    if isinstance(pipeline_id, bool) or not isinstance(pipeline_id, int | str):
        return None, refused
    try:
        pk = int(pipeline_id)
    except ValueError:
        return None, refused
    # Locked until the Re-publish is saved: a save changing the publication waits, then
    # sees it; one that got here first leaves no row for this publication.
    pipeline = (
        FeedPipeline.objects.on_this_chain()
        .select_for_update(no_key=True)
        .filter(pk=pk, wallet_address=wallet, publication_seed_uid=publication)
        .first()
    )
    if pipeline is None:
        return None, refused
    return pipeline, None


class MigrationDetailView(MigrationView):
    def get(self, request: Request, migration_id: int) -> Response:
        m, err = self.owned(migration_id, premium=False)
        if err:
            return err
        assert m is not None
        return Response(migration_to_dict(m))


class MigrationVerifyView(MigrationView):
    def post(self, request: Request, migration_id: int) -> Response:
        from permapress_api.auto_publish import tasks  # noqa: PLC0415

        with transaction.atomic():
            m, err = self.owned(migration_id, lock=True)
            if err:
                return err
            assert m is not None
            if m.status not in (Migration.Status.VERIFYING, Migration.Status.FAILED):
                return _error(
                    "This site's link has already been checked.",
                    status.HTTP_409_CONFLICT,
                )
            if m.linkback_state == Migration.LinkbackState.CHECKING:
                return _error(
                    "The link is being checked now.",
                    status.HTTP_409_CONFLICT,
                )
            now = timezone.now()
            if (
                not m.linkback_phrase
                or m.linkback_phrase_expires_at is None
                or m.linkback_phrase_expires_at <= now
            ):
                issue_phrase(m, now)
            m.status = Migration.Status.VERIFYING
            m.failure = ""
            m.linkback_state = Migration.LinkbackState.CHECKING
            m.save()
            pk = m.pk
            transaction.on_commit(lambda: tasks.check_migration_link.delay(pk))
        return Response(migration_to_dict(m), status=status.HTTP_202_ACCEPTED)


def _parse_day(raw: str) -> date | None:
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _encode_cursor(c: MigrationCandidate) -> str:
    key = {"d": _iso(c.date_published), "i": c.pk}
    return base64.urlsafe_b64encode(json.dumps(key).encode()).decode().rstrip("=")


def _decode_cursor(raw: str) -> Q | None:
    try:
        padded = raw + "=" * (-len(raw) % 4)
        key = json.loads(base64.urlsafe_b64decode(padded.encode()))
        pk = int(key["i"])
        day = datetime.fromisoformat(key["d"]) if key["d"] is not None else None
    except binascii.Error, ValueError, TypeError, KeyError, UnicodeDecodeError:
        return None
    # After (day, pk) in "date_published desc nulls last, pk asc".
    if day is None:
        return Q(date_published__isnull=True, pk__gt=pk)
    return (
        Q(date_published__lt=day)
        | Q(date_published=day, pk__gt=pk)
        | Q(date_published__isnull=True)
    )


def _filtered(qs, params) -> tuple[Any, Response | None]:
    """The candidates the query's state, reason, from, to and cursor name."""
    state = params.get("state")
    if state:
        if state not in State.values:
            return None, _error("Unknown state", status.HTTP_400_BAD_REQUEST)
        qs = qs.filter(state=state)
    reason = params.get("reason")
    if reason:
        if reason not in Reason.values:
            return None, _error("Unknown reason", status.HTTP_400_BAD_REQUEST)
        qs = qs.filter(excluded_reason=reason)
    for name, lookup in (("from", "gte"), ("to", "lte")):
        if params.get(name):
            day = _parse_day(params[name])
            if day is None:
                return None, _error(f"{name} is a date", status.HTTP_400_BAD_REQUEST)
            qs = qs.filter(**{f"date_published__date__{lookup}": day})
    if params.get("cursor"):
        after = _decode_cursor(params["cursor"])
        if after is None:
            return None, _error("Unknown cursor", status.HTTP_400_BAD_REQUEST)
        qs = qs.filter(after)
    return qs, None


def _limit(params) -> int | None:
    try:
        limit = int(params.get("limit") or CANDIDATES_LIMIT)
    except ValueError:
        return None
    return limit if 1 <= limit <= CANDIDATES_MAX else None


class MigrationCandidatesView(MigrationView):
    def get(self, request: Request, migration_id: int) -> Response:
        m, err = self.owned(migration_id, premium=False)
        if err:
            return err
        assert m is not None
        limit = _limit(request.query_params)
        if limit is None:
            return _error(
                f"limit is 1 to {CANDIDATES_MAX}",
                status.HTTP_400_BAD_REQUEST,
            )
        qs, err = _filtered(
            m.candidates.select_related(
                "duplicate_of_run",
                "duplicate_of_candidate__run",
            ),
            request.query_params,
        )
        if err:
            return err
        refresh_when(m)
        rows = list(
            qs.select_related("run").order_by(
                F("date_published").desc(nulls_last=True),
                "pk",
            )[: limit + 1],
        )
        more = len(rows) > limit
        rows = rows[:limit]
        selected = set(approval.selected_queryset(m).values_list("pk", flat=True))
        return Response(
            {
                "candidates": [candidate_to_dict(c, m, selected) for c in rows],
                "next": _encode_cursor(rows[-1]) if more else None,
            },
        )


def _url_list(body: dict, key: str) -> list[str] | None:
    value = body.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(u, str) for u in value):
        return None
    return [u.strip() for u in value if u.strip()]


class MigrationSourcesView(MigrationView):
    def sign_in(self, request: Request) -> None:
        # A body that isn't JSON has always been a 400 here, whatever the token.
        json_object(request)
        super().sign_in(request)

    def post(self, request: Request, migration_id: int) -> Response:
        body = json_object(request)
        listing = _url_list(body, "listingUrls")
        pasted = _url_list(body, "urls")
        with transaction.atomic():
            # The row lock: an approval can't land between the check and the add.
            m, err = self.owned(migration_id, lock=True)
            if err:
                return err
            assert m is not None
            return self._add(m, listing, pasted)

    def _add(
        self,
        m: Migration,
        listing: list[str] | None,
        pasted: list[str] | None,
    ) -> Response:
        if listing is None or pasted is None or not (listing or pasted):
            return _error(
                "Send listingUrls or urls, each a list of addresses.",
                status.HTTP_400_BAD_REQUEST,
            )
        if (
            m.linkback_state != Migration.LinkbackState.PASSED
            or m.status not in SOURCES_OPEN
        ):
            return _error(
                "Sources can be added once the link is found, before approval.",
                status.HTTP_409_CONFLICT,
            )
        listing = [_with_scheme(u) for u in listing]
        pasted = [_with_scheme(u) for u in pasted]
        refused = []
        for url in listing + pasted:
            try:
                refuse_out_of_scope(url, m.scope)
            except ScopeRefusedError as exc:
                refused.append({"url": url, "reason": exc.reason})
        if refused:
            return Response({"refused": refused}, status=status.HTTP_400_BAD_REQUEST)
        discovery.add_sources(m, {"listing": listing, "pasted": pasted})
        return Response(migration_to_dict(m), status=status.HTTP_202_ACCEPTED)


def _with_scheme(url: str) -> str:
    return url if "://" in url else "https://" + url


def _candidate_id(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return None


# A post that couldn't be read just now: the site is busy, slow or out of reach.
NOT_NOW = (HostBusyError, OverBudgetError, httpx.TransportError)


def _not_now(exc: Exception, site: str) -> Response:
    """The 503 for a ``NOT_NOW`` error."""
    why = (
        f"{site} asked us to wait."
        if isinstance(exc, HostBusyError)
        else f"PermaPress couldn't read {site} just now."
    )
    return _error(f"{why} Try again in a minute.", status.HTTP_503_SERVICE_UNAVAILABLE)


class MigrationTestView(MigrationView):
    def post(self, request: Request, migration_id: int) -> Response:  # noqa: PLR0911
        m, err = self.owned(migration_id)
        if err:
            return err
        assert m is not None
        pk = _candidate_id(json_object(request).get("candidateId"))
        if pk is None:
            return _error("candidateId is a number", status.HTTP_400_BAD_REQUEST)
        candidate = m.candidates.filter(pk=pk).first()
        if candidate is None:
            return _error("Not found", status.HTTP_404_NOT_FOUND)
        site = site_label(m.scope)
        if m.status in TEST_REFUSED or m.pipeline is None:
            return _error(
                "This Re-publish has no posts to test now.",
                status.HTTP_409_CONFLICT,
            )
        if candidate.excluded_reason in UNTESTABLE:
            return _error(
                f"That page on {site} can't be tested: it isn't a post we can read.",
                status.HTTP_409_CONFLICT,
            )
        try:
            fetcher = trial.Fetcher(budget_s=REQUEST_BUDGET_S)
            run, bag, missing = trial.test_candidate(m, candidate, fetcher)
        except NOT_NOW as exc:
            return _not_now(exc, site)
        return Response(
            {
                "run": run_to_dict(run),
                "bag": bag,
                "missing": missing,
                "rawItem": run.raw_item,
            },
        )


SAMPLE_CACHE_S = 10 * 60
# A sample is a found post as Setup reads it: there are none before Inspect ends.
SAMPLE_REFUSED = (
    Migration.Status.VERIFYING,
    Migration.Status.DISCOVERING,
    Migration.Status.INSPECTING,
)


# Approving a post doesn't take it out of Setup's samples, so indices hold as posts
# publish. The app's sampleIndexOf (republishView.ts) reads the same states and order.
SAMPLE_STATES = (State.INSPECTED, State.APPROVED, State.QUEUED)


def sample_cache_key(candidate_id: int) -> str:
    return f"migration:sample:{candidate_id}"


class MigrationSampleView(MigrationView):
    """A found post as a feed item, for Setup when the pipeline has no feed."""

    def get(self, request: Request, migration_id: int) -> Response:
        m, err = self.owned(migration_id)
        if err:
            return err
        assert m is not None
        raw_index = request.query_params.get("index") or "0"
        if not raw_index.isdigit():
            return _error("index is a number", status.HTTP_400_BAD_REQUEST)
        if m.status in SAMPLE_REFUSED:
            return _error(
                "Posts can be read once every page has been read.",
                status.HTTP_409_CONFLICT,
            )
        rows = m.candidates.filter(state__in=SAMPLE_STATES).order_by(
            F("date_published").desc(nulls_last=True),
            "pk",
        )
        count = rows.count()
        if count == 0:
            return _error("No posts found to read.", status.HTTP_404_NOT_FOUND)
        index = min(int(raw_index), count - 1)
        candidate = rows[index]
        key = sample_cache_key(candidate.pk)
        raw = cache.get(key)
        if raw is None:
            try:
                fetcher = Fetcher(budget_s=REQUEST_BUDGET_S)
                raw, _ = migration_raw_item(candidate, fetcher)
            except ExtractFailedError:
                # The fields Inspect read, without a body: Setup still shapes them.
                raw = candidate_raw_item(candidate)
            except NOT_NOW as exc:
                return _not_now(exc, site_label(m.scope))
            cache.set(key, raw, timeout=SAMPLE_CACHE_S)
        return Response(
            {
                "rawItem": raw,
                "candidateId": candidate.pk,
                "index": index,
                "count": count,
            },
        )


class MigrationTestsView(MigrationView):
    def get(self, request: Request, migration_id: int) -> Response:
        m, err = self.owned(migration_id, premium=False)
        if err:
            return err
        assert m is not None
        runs = list(
            FeedItemRun.objects.filter(
                migration=m,
                status=FeedItemRun.Status.TESTED,
            ).order_by("-created_at", "-pk"),
        )
        guids = {str((r.raw_item or {}).get("guid") or "") for r in runs}
        ids = dict(
            m.candidates.filter(canonical_url__in=guids).values_list(
                "canonical_url",
                "pk",
            ),
        )
        changed = m.pipeline.mapping_updated_at if m.pipeline else None
        return Response(
            {
                "tests": [
                    {
                        "run": run_to_dict(r),
                        "candidateId": ids.get(
                            str((r.raw_item or {}).get("guid") or ""),
                        ),
                        "sinceMapChange": changed is None or r.created_at >= changed,
                    }
                    for r in runs
                ],
            },
        )


# The selection can change once Inspect has finished, and for each later batch.
SELECTION_OPEN = (
    Migration.Status.READY,
    Migration.Status.RUNNING,
    Migration.Status.PAUSED,
    Migration.Status.DONE,
)
MODES = ("all", "window", "manual")


def _selection_from(body: dict) -> tuple[dict[str, Any] | None, str | None]:
    mode = body.get("mode")
    if mode not in MODES:
        return None, "mode is all, window or manual."
    if mode != "window":
        return {"mode": mode}, None
    start, end = (
        _parse_day(str(body.get("from") or "")),
        _parse_day(
            str(body.get("to") or ""),
        ),
    )
    if start is None or end is None:
        return None, "A date range needs from and to as dates (YYYY-MM-DD)."
    if start > end:
        return None, "The range starts after it ends."
    return {"mode": mode, "from": start.isoformat(), "to": end.isoformat()}, None


def _author_rule(body: dict) -> tuple[dict[str, str] | None, str | None]:
    """The Re-publish's rule for a name nobody assigned; null clears it."""
    if "unassignedAuthor" not in body:
        return None, None
    if body.get("unassignedAuthor") is None:
        return {
            "unassigned_author": "",
            "unassigned_author_ref": "",
            "unassigned_author_name": "",
        }, None
    if body.get("unassignedAuthor") not in UNASSIGNED_CHOICES:
        # as_stand_in joins when stand-ins ship (0251).
        return None, "unassignedAuthor must be hold, as_identity or name_only."
    return parse_unassigned_author(body)


def _picked(body: dict, mode: str) -> list[int] | None:
    """The candidate ids a manual choice names, or None when it names none."""
    picked = body.get("picked")
    if mode != "manual" or picked is None:
        return None
    ids = [_candidate_id(p) for p in picked] if isinstance(picked, list) else [None]
    known = [pk for pk in ids if pk is not None]
    if len(known) != len(ids):
        raise RefusedError(
            _error(
                "picked is a list of candidate ids.",
                status.HTTP_400_BAD_REQUEST,
            ),
        )
    return known


class MigrationSelectionView(MigrationView):
    selection: dict[str, Any]
    rule: dict[str, str]
    picked: list[int] | None

    def sign_in(self, request: Request) -> None:
        # A choice that can't be read has always been a 400 here, whatever the token.
        self._read_choice(json_object(request))
        super().sign_in(request)

    def _read_choice(self, body: dict) -> None:
        selection, err_text = _selection_from(body)
        if selection is None:
            raise RefusedError(_error(err_text or "", status.HTTP_400_BAD_REQUEST))
        rule, err_text = _author_rule(body)
        if err_text:
            raise RefusedError(_error(err_text, status.HTTP_400_BAD_REQUEST))
        self.selection = selection
        self.rule = rule or {}
        self.picked = _picked(body, selection["mode"])

    def put(self, request: Request, migration_id: int) -> Response:
        picked = self.picked
        with transaction.atomic():
            m, err = self.owned(migration_id, lock=True)
            if err:
                return err
            assert m is not None
            if m.status not in SELECTION_OPEN:
                return _error(
                    "Posts can be chosen once every page has been read.",
                    status.HTTP_409_CONFLICT,
                )
            if picked is not None:
                rows = m.candidates.filter(pk__in=picked)
                if rows.count() != len(set(picked)):
                    return _error(
                        "Some of those posts aren't in this Re-publish.",
                        status.HTTP_400_BAD_REQUEST,
                    )
                if rows.filter(access=MigrationCandidate.Access.PAYWALLED).exists():
                    return _error(
                        "A paywalled post can't be re-published.",
                        status.HTTP_400_BAD_REQUEST,
                    )
                m.candidates.exclude(pk__in=picked).update(picked=False)
                rows.update(picked=True)
            m.selection = self.selection
            for key, value in self.rule.items():
                setattr(m, key, value)
            m.save()
        return Response(migration_to_dict(m))


class MigrationApprovalView(MigrationView):
    def get(self, request: Request, migration_id: int) -> Response:
        m, err = self.owned(migration_id)
        if err:
            return err
        assert m is not None
        refresh_when(m)
        issued = timezone.now().replace(microsecond=0)
        batch = approval.build_batch(m, issued)
        return Response(
            {
                "count": batch.count,
                "listHash": batch.list_hash,
                "candidateIds": batch.candidate_ids,
                "canonicalUrls": batch.canonical_urls,
                "heldNames": batch.held_names,
                "standInNames": batch.stand_in_names,
                "message": batch.message,
                "issuedAt": issued.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "testedSinceMapChange": trial.tested_since_map_change(m),
                "limits": approval.limits(m),
                "blockers": approval.blockers(m, batch),
            },
        )


def _approval_to_dict(a: Any) -> dict[str, Any]:
    return {
        "id": a.pk,
        "count": len(a.candidate_ids or []),
        "listHash": a.list_hash,
        "createdAt": _iso(a.created_at),
    }


class MigrationApproveView(MigrationView):
    def post(self, request: Request, migration_id: int) -> Response:
        m, err = self.owned(migration_id)
        if err:
            return err
        assert m is not None
        try:
            made, new = approval.approve(
                m.pk,
                m.wallet_address,
                json_object(request),
                timezone.now(),
            )
        except approval.ApprovalRefusedError as exc:
            return Response(
                {"error": exc.message, "code": exc.code, **exc.extra},
                status=exc.status,
            )
        m = Migration.objects.select_related("pipeline").get(pk=m.pk)
        return Response(
            {"approval": _approval_to_dict(made), "migration": migration_to_dict(m)},
            status=status.HTTP_201_CREATED if new else status.HTTP_200_OK,
        )


class _MigrationControlView(MigrationView):
    premium = True

    def act(self, m: Migration) -> None:
        raise NotImplementedError

    def post(self, request: Request, migration_id: int) -> Response:
        m, err = self.owned(migration_id, premium=self.premium)
        if err:
            return err
        assert m is not None
        try:
            self.act(m)
        except control.MigrationRefusedError as exc:
            return Response(
                {"error": exc.message, "code": exc.code},
                status=status.HTTP_409_CONFLICT,
            )
        m = Migration.objects.select_related("pipeline").get(pk=m.pk)
        return Response(migration_to_dict(m))


class MigrationPauseView(_MigrationControlView):
    def act(self, m: Migration) -> None:
        control.author_pause(m)


class MigrationResumeView(_MigrationControlView):
    def act(self, m: Migration) -> None:
        control.resume(m)


class MigrationCancelView(_MigrationControlView):
    # Cancel publishes nothing, so a lapsed owner can stop a Re-publish.
    premium = False

    def act(self, m: Migration) -> None:
        control.cancel(m)
