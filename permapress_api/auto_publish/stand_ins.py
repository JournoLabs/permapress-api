"""Stand-ins Auto-publish makes for names nobody assigned (permapress 0251, 0246).

A run whose item names someone new publishes a stand-in for them before its post. Each
turn on the publish queue does one publish: a run with a name to mint publishes that
stand-in and goes back in line at its place, and the post goes out on the turn that
finds every name on the authors list. So a turn never waits on more than one publish,
which the task limits and the stranded-run window are sized for.

A mint lands at most once, as a run's post does: its row exists before anything is sent,
every send goes out under the row's own nonce key, and a later try asks the chain what
landed under that key before it sends again.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any

from django.db import transaction
from django.utils import timezone

# The module, not its names: tests replace the feed-publish calls there.
from permapress_api.auto_publish import services
from permapress_api.auto_publish.authors import apply_author_resolution
from permapress_api.auto_publish.authors import author_key
from permapress_api.auto_publish.authors import authors_mapping
from permapress_api.auto_publish.authors import lookup_entries
from permapress_api.auto_publish.authors import lookup_entry
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import StandInMint

if TYPE_CHECKING:
    from permapress_api.auto_publish.models import PublishAutomationGrant
    from permapress_api.auto_publish.run_claims import Claim

logger = logging.getLogger(__name__)

# New stand-ins per pipeline in 24 hours; the next new name is Held (0251).
DAILY_LIMIT = 5
MODEL = "Identity"

NEEDS_CHECK = (
    "Something was published for {name}'s stand-in that we can't match to it. Support "
    "needs to check it, or choose an identity for {name} yourself."
)
STRANDED_MINT = (
    "PermaPress stopped while publishing a stand-in for {name}. Try again checks the "
    "chain before publishing, so it can't go out twice."
)
STRANDED_AFTER_MINT = (
    "PermaPress stopped before publishing this post, after its new stand-in. Try again "
    "publishes the post under it."
)


def ready_to_publish(
    run: FeedItemRun,
    grant: PublishAutomationGrant,
    session_key: dict[str, Any],
    claim: Claim,
) -> bool:
    """
    True when the run's post can go out this turn. Otherwise the turn was spent on a
    stand-in, or the run was held, failed or sent back to be mapped.

    Only a run mapped with names to mint does anything here. It reads the authors list
    again, so the second item by one new name finds the entry the first one wrote.
    """
    if not run.stand_ins_to_mint:
        return True
    pipeline = run.pipeline
    authors = services.item_author(
        pipeline,
        run.raw_item,
        services.pipeline_mapping_document(pipeline),
    )
    if authors.held:
        _hold(run, claim, authors.held_sentence, authors.held_author)
        return False
    if authors.mint:
        _mint(run, authors.mint[0], grant, session_key, claim)
        return False
    if author_key(authors.byline or "") != author_key(authors.name) or not authors.name:
        # The map or the choice changed while the run waited, and the post's archive
        # already prints the old byline.
        if claim.write(
            run,
            status=FeedItemRun.Status.DETECTED,
            stand_ins_to_mint=[],
            queued_at=timezone.now(),
        ):
            services.queue_mapping(run)
        return False
    return claim.write(
        run,
        property_bag=apply_author_resolution(run.property_bag or {}, authors),
        stand_ins_to_mint=[],
    )


def stranded_sentence(run: FeedItemRun) -> str:
    """What a run whose worker died says when the worker got as far as a stand-in, or
    "" when it didn't."""
    mint = StandInMint.objects.filter(
        run=run,
        seed_uid="",
        nonce_from_block__isnull=False,
    ).first()
    if mint is not None:
        return STRANDED_MINT.format(name=mint.name)
    return STRANDED_AFTER_MINT if run.new_stand_ins else ""


def _hold(run: FeedItemRun, claim: Claim, sentence: str, name: str) -> None:
    claim.write(
        run,
        status=FeedItemRun.Status.HELD,
        error=sentence,
        held_author=name,
    )


def _fail(run: FeedItemRun, claim: Claim, sentence: str) -> None:
    claim.write(run, status=FeedItemRun.Status.FAILED, error=sentence[:2000])


def _mint(
    run: FeedItemRun,
    name: str,
    grant: PublishAutomationGrant,
    session_key: dict[str, Any],
    claim: Claim,
) -> None:
    """Publish a stand-in for ``name``, write its entry and put the run back in line."""
    mint = _row_for(run, name)
    if mint is None:
        _hold(run, claim, f"{name} is the sixth new name today.", name)
        return
    if mint.needs_check:
        _fail(run, claim, NEEDS_CHECK.format(name=name))
        return
    if not mint.seed_uid:
        try:
            sealed = _publish(run, mint, grant, session_key, claim)
        except Exception as exc:
            # The key and its block stay: the send may still land, and the next try
            # asks the chain about it first.
            logger.exception("stand-in %s failed for run %s", mint.pk, run.pk)
            _fail(run, claim, f"Couldn't publish a stand-in for {name}. {exc}")
            return
        if not sealed:
            return
    _write_entry(run.pipeline, name, mint.seed_uid)
    # Its place in line is `queued_at`; `publishing_at` would send it to the back.
    if claim.write(
        run,
        status=FeedItemRun.Status.AWAITING_SIGNER,
        publishing_at=None,
        error="",
    ):
        from permapress_api.auto_publish.tasks import publish_feed_item  # noqa: PLC0415

        publish_feed_item.delay(run.pk)


def _row_for(run: FeedItemRun, name: str) -> StandInMint | None:
    """The mint for this name, made now if there is none. None past the day's limit."""
    pipeline = run.pipeline
    key = author_key(name)
    # The post's own publication: the feed may have been given another since.
    kept_for = (run.property_bag or {}).get("publication") or (
        pipeline.publication_seed_uid
    )
    rows = StandInMint.objects.filter(pipeline=pipeline)
    mint = rows.filter(kept_for=kept_for, name_key=key).first()
    if mint is not None:
        return mint
    today = rows.filter(created_at__gte=timezone.now() - timedelta(days=1))
    if today.count() >= DAILY_LIMIT:
        return None
    mint, _created = StandInMint.objects.get_or_create(
        pipeline=pipeline,
        kept_for=kept_for,
        name_key=key,
        defaults={"name": name, "run": run},
    )
    return mint


def _publish(
    run: FeedItemRun,
    mint: StandInMint,
    grant: PublishAutomationGrant,
    session_key: dict[str, Any],
    claim: Claim,
) -> bool:
    """Send the stand-in under its own key. True once its uid is saved; False when the
    run was failed for a person or the claim was lost."""
    if mint.nonce_from_block is not None:
        landed = services.lookup_nonce_key(
            managed_address=mint.nonce_sender,
            nonce_key=mint.nonce_key,
            from_block=mint.nonce_from_block,
            model_name=MODEL,
        )
        settled = _apply_landed(run, mint, landed, claim, from_publish=False)
        if settled is not None:
            return settled
    # Twice at most: a landed revert moves to the next key, which nothing has used.
    for _ in range(2):
        if mint.nonce_from_block is None or mint.nonce_sender != grant.managed_address:
            mint.nonce_from_block = services.read_block()
            mint.nonce_sender = grant.managed_address
        # Saved before anything is sent. A run settled meanwhile sends nothing.
        mint.run = run
        mint.save(update_fields=["nonce_from_block", "nonce_sender", "run"])
        if not claim.held():
            return False
        landed = services.publish_property_bag(
            managed_address=grant.managed_address,
            session_key=session_key,
            property_bag={"displayName": mint.name, "keptFor": mint.kept_for},
            nonce_key=mint.nonce_key,
            from_block=mint.nonce_from_block,
            executor_address=grant.executor_address,
            model_name=MODEL,
        )
        settled = _apply_landed(run, mint, landed, claim, from_publish=True)
        if settled is not None:
            return settled
    msg = "Two tries in a row reverted on chain."
    raise RuntimeError(msg)


def _apply_landed(
    run: FeedItemRun,
    mint: StandInMint,
    landed: dict[str, Any],
    claim: Claim,
    *,
    from_publish: bool,
) -> bool | None:
    """
    Act on what landed under the mint's key, by the rules of ``services._apply_landed``:
    True when it sealed, False when a person must look, None when a publish may go on.
    """
    outcome = landed["outcome"]
    if outcome == "sealed":
        # Whoever holds the claim: what is on the chain is so.
        mint.seed_uid = landed["seedUid"]
        mint.save(update_fields=["seed_uid"])
        _note_new(run, mint)
        return True
    if outcome == "needs_check" or (outcome == "partial" and from_publish):
        mint.needs_check = True
        mint.save(update_fields=["needs_check"])
        logger.warning("stand-in %s needs a person: %s", mint.pk, landed)
        _fail(run, claim, NEEDS_CHECK.format(name=mint.name))
        return False
    if outcome == "reverted":
        mint.publish_try += 1
        mint.nonce_from_block = None
        mint.nonce_sender = ""
        mint.save(update_fields=["publish_try", "nonce_from_block", "nonce_sender"])
    return None


def _note_new(run: FeedItemRun, mint: StandInMint) -> None:
    """The run that sent the stand-in says so in Runs, even when another run is the one
    that finds it landed."""
    sender = run if mint.run_id == run.pk else mint.run
    if sender is None or mint.name in sender.new_stand_ins:
        return
    sender.new_stand_ins = [*sender.new_stand_ins, mint.name]
    FeedItemRun.objects.filter(pk=sender.pk).update(new_stand_ins=sender.new_stand_ins)


def _write_entry(pipeline: FeedPipeline, name: str, seed_uid: str) -> None:
    """Add the stand-in's authors entry (0185). One the owner wrote meanwhile stays."""
    with transaction.atomic():
        locked = FeedPipeline.objects.select_for_update().get(pk=pipeline.pk)
        edge = authors_mapping(services.pipeline_mapping_document(locked))
        entries = lookup_entries(edge)
        if edge is None or lookup_entry(entries, name) is not None:
            return
        services.set_author_entries(
            locked,
            [*entries, {"value": name, "refs": [seed_uid]}],
        )
