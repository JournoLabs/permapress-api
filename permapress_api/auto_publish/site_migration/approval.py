"""Which posts a Re-publish publishes, and the batch the author's wallet signs.

The selection is the mode and the window on the Re-publish and the picks on its
candidates; it resolves on read, so editing a window writes no candidate. A batch is
the selection's candidates not yet approved, sorted by canonical URL; its
``list_hash`` and the message name exactly those posts.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any

import httpx
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from permapress_api.auto_publish.grants import get_grant_for_wallet
from permapress_api.auto_publish.grants import is_grant_active
from permapress_api.auto_publish.ingest_client import FetchRefusedError
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationApproval
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.site_migration.fetching import REQUEST_BUDGET_S
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.auto_publish.site_migration.fetching import HostBusyError
from permapress_api.auto_publish.site_migration.fetching import OverBudgetError
from permapress_api.auto_publish.site_migration.inspect import held_name
from permapress_api.auto_publish.site_migration.inspect import refresh_when
from permapress_api.auto_publish.site_migration.linkback import check_link
from permapress_api.auto_publish.site_migration.trial import tested_since_map_change
from permapress_api.auto_publish.site_migration.urls import site_label
from permapress_api.billing.siwe import recover_personal_signer
from permapress_api.chain_rpc import ChainUnavailableError

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models import QuerySet


BATCH_CACHE_S = 60 * 60
LIMIT_DAYS = 30

State = MigrationCandidate.State
Reason = MigrationCandidate.Reason


def _day(raw: Any) -> date | None:
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        return None


def selected_queryset(migration: Migration) -> QuerySet[MigrationCandidate]:
    selection = migration.selection or {}
    mode = selection.get("mode") or "all"
    qs = migration.candidates.all()
    if mode == "manual":
        return (
            qs.filter(picked=True)
            .filter(
                state__in=[State.INSPECTED, State.EXCLUDED],
            )
            .exclude(state=State.EXCLUDED, excluded_reason__in=_not_pickable())
        )
    qs = qs.filter(state=State.INSPECTED)
    if mode == "window":
        start, end = _day(selection.get("from")), _day(selection.get("to"))
        if start is None or end is None:
            return qs.none()
        qs = qs.filter(
            date_published__date__gte=start,
            date_published__date__lte=end,
        )
    return qs


def _not_pickable() -> list[str]:
    return [r for r in Reason.values if r not in (Reason.NONE, Reason.ACCESS_UNKNOWN)]


def resolve_selection(migration: Migration) -> list[MigrationCandidate]:
    """The selected candidates not yet approved, by canonical URL."""
    return list(selected_queryset(migration).order_by("canonical_url", "pk"))


def list_hash(urls: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(urls)).encode()).hexdigest()


def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


def approval_message(  # noqa: PLR0913
    *,
    count: int,
    site: str,
    publication: str,
    migration_id: int,
    list_hash: str,
    issued_at: datetime,
    stand_ins: int,
) -> str:
    """The text the wallet signs (personal_sign), short lines, as the UX drafted."""
    posts = f"{count} {_plural(count, 'post', 'posts')}"
    record = "record."
    if stand_ins > 0:
        names = _plural(stand_ins, "name", "names")
        record += f" It publishes {stand_ins} new stand-in {names}."
    issued = issued_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return "\n".join(
        [
            f"PermaPress: publish {posts}",
            "",
            f"I approve publishing {posts} from {site}",
            f"to {publication}. Each becomes a public, permanent",
            record,
            "",
            f"Re-publish: {migration_id}",
            f"List: {list_hash} (SHA-256 of the post addresses)",
            f"Issued: {issued}",
            "",
            "Signing costs nothing.",
        ],
    )


@dataclass
class Batch:
    candidate_ids: list[int]
    canonical_urls: list[str]
    list_hash: str
    count: int
    held_names: list[dict[str, Any]]
    stand_in_names: list[str]
    issued_at: datetime
    message: str


def batch_cache_key(migration_id: int, hash_: str) -> str:
    return f"migration:batch:{migration_id}:{hash_}"


def publication_label(migration: Migration) -> str:
    """The publication's name, or its uid once the feed's name is another one's."""
    pipeline = migration.pipeline
    uid = migration.publication_seed_uid
    if pipeline is None or pipeline.publication_seed_uid != uid:
        return uid
    return pipeline.publication_name.strip() or uid


def _held_names(migration: Migration, cands: list[MigrationCandidate]) -> list[dict]:
    counts: dict[str, int] = {}
    for c in cands:
        name = held_name(c, migration)
        if name:
            counts[name] = counts.get(name, 0) + 1
    return [
        {"name": name, "count": n}
        for name, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def build_batch(migration: Migration, issued_at: datetime) -> Batch:
    cands = resolve_selection(migration)
    for c in cands:
        c.migration = migration
    urls = [c.canonical_url for c in cands]
    hash_ = list_hash(urls)
    ids = [c.pk for c in cands]
    message = approval_message(
        count=len(cands),
        site=site_label(migration.scope),
        publication=publication_label(migration),
        migration_id=migration.pk,
        list_hash=hash_,
        issued_at=issued_at,
        # Stand-ins wait for 0251: no name in a batch mints one yet.
        stand_ins=0,
    )
    cache.set(batch_cache_key(migration.pk, hash_), ids, timeout=BATCH_CACHE_S)
    return Batch(
        candidate_ids=ids,
        canonical_urls=urls,
        list_hash=hash_,
        count=len(cands),
        held_names=_held_names(migration, cands),
        stand_in_names=[],
        issued_at=issued_at,
        message=message,
    )


def limits(migration: Migration) -> dict[str, int]:
    per_migration = int(settings.MIGRATION_MAX_APPROVED)
    per_wallet = int(settings.MIGRATION_MAX_APPROVED_PER_WALLET)
    since = timezone.now() - timedelta(days=LIMIT_DAYS)
    recent = MigrationApproval.objects.filter(
        migration__wallet_address=migration.wallet_address,
        migration__chain_id=migration.chain_id,
        created_at__gte=since,
    ).values_list("candidate_ids", flat=True)
    used = sum(len(ids or []) for ids in recent)
    remaining = min(
        per_migration - migration.approved_count,
        per_wallet - used,
    )
    return {
        "perMigration": per_migration,
        "perWallet": per_wallet,
        "remaining": max(remaining, 0),
    }


def blockers(migration: Migration, batch: Batch) -> list[str]:
    """What approval waits for, in the order the app shows them."""
    out = []
    if migration.status == Migration.Status.PAUSED:
        out.append("paused")
    if batch.count == 0:
        out.append("nothing_selected")
    if not tested_since_map_change(migration):
        out.append("needs_test")
    if batch.count > limits(migration)["remaining"]:
        out.append("over_limit")
    if not is_grant_active(get_grant_for_wallet(migration.wallet_address)):
        out.append("grant_inactive")
    return out


# --- approve ------------------------------------------------------------------------

SIGNATURE_TTL = timedelta(minutes=30)
CLOCK_SKEW = timedelta(seconds=60)
LINK_WAIT_S = 10
APPROVABLE = (
    Migration.Status.READY,
    Migration.Status.RUNNING,
    Migration.Status.DONE,
)
_ISSUED_RE = re.compile(r"^Issued: (\S+)$", re.MULTILINE)

BLOCKER_SENTENCES = {
    "paused": "This Re-publish is paused. Resume it, then approve.",
    "nothing_selected": "Choose at least one post to approve.",
    "needs_test": "Your map changed since the last test. Test a post, then approve.",
    "over_limit": "That's more posts than this Re-publish can approve now.",
    "grant_inactive": (
        "Auto-publish's publishing key isn't active. Set it up again, then approve."
    ),
}


class ApprovalRefusedError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}


def issued_from(message: str) -> datetime | None:
    match = _ISSUED_RE.search(message or "")
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=UTC,
        )
    except ValueError:
        return None


def _refuse(status: int, code: str, message: str, **extra: Any) -> None:
    raise ApprovalRefusedError(status, code, message, extra)


def _fields(body: dict) -> tuple[int, str, str, str]:
    count = body.get("expectedCount")
    hash_, message, signature = (
        body.get("listHash"),
        body.get("message"),
        body.get("signature"),
    )
    if (
        isinstance(count, bool)
        or not isinstance(count, int)
        or not all(isinstance(v, str) and v for v in (hash_, message, signature))
    ):
        _refuse(
            400,
            "bad_request",
            "Send expectedCount, listHash, message and signature.",
        )
    assert isinstance(count, int)
    return count, str(hash_), str(message), str(signature)


def _check_link_now(migration: Migration) -> None:
    site = site_label(migration.scope)
    unchecked = (
        f"PermaPress couldn't check {site} just now. Try again in a minute; "
        "your signature counts for 30 minutes."
    )
    try:
        fetcher = Fetcher(budget_s=REQUEST_BUDGET_S, wait_s=LINK_WAIT_S)
        result = check_link(migration, fetcher)
    except (
        HostBusyError,
        OverBudgetError,
        ChainUnavailableError,
        FetchRefusedError,
        httpx.TransportError,
    ):
        _refuse(503, "link_unchecked", unchecked)
    if result.passed:
        return
    if result.failed:
        _refuse(503, "link_unchecked", unchecked)
    _refuse(
        409,
        "link_gone",
        f"The link to your PermaPress page isn't on {site} any more. "
        "Put it back, then approve.",
    )


def _existing(migration_id: int, hash_: str) -> MigrationApproval | None:
    return MigrationApproval.objects.filter(
        migration_id=migration_id,
        list_hash=hash_,
    ).first()


def _signed(
    message: str,
    signature: str,
    wallet: str,
    now: datetime,
) -> tuple[datetime, str]:
    """The signature's ``Issued:`` time and signer, or the refusal."""
    issued = issued_from(message)
    if issued is None:
        _refuse(400, "bad_message", "The signed message has no Issued time.")
    assert issued is not None
    if now - issued > SIGNATURE_TTL or issued - now > CLOCK_SKEW:
        _refuse(
            409,
            "signature_expired",
            "This approval has expired. Approve again to sign a new one.",
        )
    signer = recover_personal_signer(message, signature)
    if signer is None:
        _refuse(400, "bad_signature", "The signature couldn't be read.")
    if signer != wallet.lower():
        _refuse(
            403,
            "wrong_signer",
            "This wasn't signed by the wallet that started this Re-publish.",
        )
    assert signer is not None
    return issued, signer


def approve(
    migration_id: int,
    wallet: str,
    body: dict,
    now: datetime,
) -> tuple[MigrationApproval, bool]:
    """Approve the batch the wallet signed: the approval, and whether it is new."""
    count, hash_, message, signature = _fields(body)
    found = _existing(migration_id, hash_)
    if found is not None:
        return found, False
    issued, signer = _signed(message, signature, wallet, now)
    migration = Migration.objects.on_this_chain().get(pk=migration_id)
    _check_link_now(migration)
    with transaction.atomic():
        # The pipeline's row lock, then the Re-publish's: the order a feed save takes
        # them in. A save changing the publication lands before this or waits for it.
        FeedPipeline.objects.select_for_update(no_key=True).filter(
            pk=migration.pipeline_id,
        ).first()
        migration = (
            Migration.objects.on_this_chain()
            .select_for_update(of=("self",))
            .select_related("pipeline")
            .get(pk=migration_id)
        )
        found = _existing(migration_id, hash_)
        if found is not None:
            return found, False
        if migration.status == Migration.Status.PAUSED:
            _refuse(409, "paused", BLOCKER_SENTENCES["paused"])
        if migration.status not in APPROVABLE:
            _refuse(
                409,
                "not_ready",
                "Posts can be approved once every page has been read.",
            )
        # An ended Re-publish doesn't hold the feed to its publication, but a done one
        # can be approved again and a failed one restarted.
        pipeline = migration.pipeline
        if (
            pipeline is not None
            and pipeline.publication_seed_uid != migration.publication_seed_uid
        ):
            _refuse(
                409,
                "publication_changed",
                "This Auto-publish now publishes to another publication. "
                "Start a new Re-publish for these posts.",
            )
        refresh_when(migration)
        batch = build_batch(migration, issued)
        for code in blockers(migration, batch):
            _refuse(409, code, BLOCKER_SENTENCES[code])
        if batch.list_hash != hash_ or batch.count != count or batch.message != message:
            before = cache.get(batch_cache_key(migration_id, hash_))
            added, removed = [], []
            if before is not None:
                added = sorted(set(batch.candidate_ids) - set(before))
                removed = sorted(set(before) - set(batch.candidate_ids))
            _refuse(
                409,
                "list_changed",
                "The posts changed since you signed. Check the list and sign again.",
                count=batch.count,
                listHash=batch.list_hash,
                added=added,
                removed=removed,
            )
        made = MigrationApproval.objects.create(
            migration=migration,
            list_hash=hash_,
            candidate_ids=batch.candidate_ids,
            held_names=batch.held_names,
            stand_in_names=batch.stand_in_names,
            message=message,
            signature=signature,
            signer=signer,
            issued_at=issued,
        )
        migration.candidates.filter(pk__in=batch.candidate_ids).update(
            state=State.APPROVED,
            approval=made,
        )
        migration.approved_at = now
        migration.approved_count += batch.count
        migration.status = Migration.Status.RUNNING
        migration.finished_at = None
        migration.save()
    return made, True
