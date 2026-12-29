from __future__ import annotations

import uuid
from typing import Self

from django.conf import settings
from django.db import models
from django.utils import timezone


def current_chain_id() -> int:
    """The chain this deployment reads and seals on (settings.CHAIN_ID)."""
    return int(settings.CHAIN_ID)


class ChainScopedQuerySet(models.QuerySet):
    def on_this_chain(self) -> ChainScopedQuerySet:
        """Rows from this deployment's chain. Rows from another are never acted on."""
        return self.filter(chain_id=current_chain_id())


class FeedPipeline(models.Model):
    # The chain the publication (and so every run's seed) lives on. A fork shares
    # its parent's seed uids, so the uid alone can't say which.
    chain_id = models.PositiveBigIntegerField(default=current_chain_id, db_index=True)
    publication_seed_uid = models.CharField(max_length=128, db_index=True)
    # The publication's name as the app last saved it, for email (0222). Display
    # only; the seed uid is the reference.
    publication_name = models.CharField(max_length=256, blank=True, default="")
    wallet_address = models.CharField(max_length=42, db_index=True)
    # The client's name for this create, so a repeated POST finds the row it made.
    # Blank on rows made without one. Identifies a create, not a feed: one wallet
    # may map a publication and feed many times (0128).
    create_key = models.CharField(max_length=128, blank=True, default="")
    # Blank only while off: a Re-publish of a site with no feed has a map and no feed.
    feed_url = models.URLField(max_length=2048, blank=True)
    mapping_document = models.JSONField(default=dict)
    # When the map last changed, other than its authors entries (0185). Null on
    # pipelines saved before Re-publish: any test counts.
    mapping_updated_at = models.DateTimeField(blank=True, null=True)
    publish_when = models.JSONField(default=dict, blank=True)
    # Every item_key in the feed at the last Turn on. Poll never runs these:
    # an item that arrived while off is missed, not published late (0149). A change of
    # publication while on adds the items another feed's Re-publish holds.
    baseline_item_keys = models.JSONField(default=list, blank=True)
    enabled = models.BooleanField(default=False)
    # From when each new item needs the site's link back (permapress 0345): the last
    # Turn on, or 30 days after the rule reached a feed that was already on. Null: the
    # rule hasn't reached it.
    link_required_from = models.DateTimeField(blank=True, null=True)
    # When its owner was emailed that date, for a feed that was already on.
    link_notice_sent_at = models.DateTimeField(blank=True, null=True)
    # Why the server turned it off, when it did (0222): "premium_ended", or blank
    # when the author did. Cleared by the next Turn on.
    off_reason = models.CharField(max_length=32, blank=True, default="")
    turned_off_at = models.DateTimeField(blank=True, null=True)
    connected_at = models.DateTimeField(blank=True, null=True)
    last_polled_at = models.DateTimeField(blank=True, null=True)
    last_error = models.TextField(blank=True, default="")
    # What a name with no authors lookup entry does (0184): hold the item, publish
    # it as one identity, with the name only, or under a new stand-in (0251). Lives
    # beside When.
    unassigned_author = models.CharField(max_length=16, default="hold")
    unassigned_author_ref = models.CharField(max_length=128, blank=True, default="")
    unassigned_author_name = models.CharField(max_length=256, blank=True, default="")
    # When an item Auto-publish published changes in the feed (0269): publish an
    # update once it settles, wait in Needs you, or leave the post as it is. New
    # pipelines publish; the migration put every pipeline made before it on ask.
    on_item_change = models.CharField(
        max_length=16,
        db_default="ask",
        default="publish",
    )

    objects = ChainScopedQuerySet.as_manager()

    class Meta:
        verbose_name = "feed pipeline"
        verbose_name_plural = "feed pipelines"
        constraints = [
            models.UniqueConstraint(
                fields=["wallet_address", "chain_id", "create_key"],
                condition=~models.Q(create_key=""),
                name="auto_publish_pipeline_wallet_chain_create_key_uniq",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{self.id} {self.publication_seed_uid} ({'on' if self.enabled else 'off'})"
        )


class FeedLink(models.Model):
    """
    Whether a feed's site links back to the wallet's PermaPress page (permapress 0345),
    for one feed and one publication. feed_links.py checks it.
    """

    class State(models.TextChoices):
        NOT_CHECKED = "not_checked", "Not checked"
        PASSED = "passed", "Passed"
        NOT_FOUND = "not_found", "Not found"
        FAILED = "failed", "Couldn't check"

    chain_id = models.PositiveBigIntegerField(default=current_chain_id, db_index=True)
    wallet_address = models.CharField(max_length=42)
    publication_seed_uid = models.CharField(max_length=128)
    feed_url = models.URLField(max_length=2048)
    # SHA-256 of feed_url, which is too long for a unique index.
    feed_key = models.CharField(max_length=64)
    # The site the feed says it belongs to, as a Re-publish scope. Blank until the feed
    # is read. When it changes, nothing found on the old one counts.
    site = models.URLField(max_length=2048, blank=True, default="")
    # The author's own page on that site, when the feed's address sits under one. Blank
    # when the feed names several people and none of them on every item.
    own_page = models.URLField(max_length=2048, blank=True, default="")
    # The feed's items name two authors or more, so a link in a post doesn't count.
    names_many = models.BooleanField(default=False)
    # What the last check that reached an answer found.
    state = models.CharField(
        max_length=16,
        choices=State.choices,
        default=State.NOT_CHECKED,
    )
    # When the owner last pressed Check. In progress until checked_at passes it.
    check_started_at = models.DateTimeField(blank=True, null=True)
    checked_at = models.DateTimeField(blank=True, null=True)
    pages = models.JSONField(default=list, blank=True)
    error = models.TextField(blank=True, default="")
    # The last pass on this site, and the page it was found on.
    passed_at = models.DateTimeField(blank=True, null=True)
    found_on = models.URLField(max_length=2048, blank=True, default="")
    found_in_post = models.BooleanField(default=False)
    # When a check first read the site and found no link, since the last pass.
    missing_since = models.DateTimeField(blank=True, null=True)
    # When the site stopped being readable, while the last check couldn't read it.
    unread_since = models.DateTimeField(blank=True, null=True)
    # Must be found by the expiry; once found it counts for as long as it stays.
    phrase = models.CharField(max_length=64, blank=True, default="")
    phrase_expires_at = models.DateTimeField(blank=True, null=True)
    phrase_found_at = models.DateTimeField(blank=True, null=True)
    # When the owner was emailed that items are held. Cleared by a pass.
    hold_emailed_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(default=timezone.now)

    objects = ChainScopedQuerySet.as_manager()

    class Meta:
        verbose_name = "feed link"
        verbose_name_plural = "feed links"
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "chain_id",
                    "wallet_address",
                    "publication_seed_uid",
                    "feed_key",
                ],
                name="auto_publish_feed_link_uniq",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.feed_url} ({self.state})"


class FeedItemRun(models.Model):
    class Status(models.TextChoices):
        DETECTED = "detected", "Detected"
        MAPPED = "mapped", "Mapped"
        # Queued for a publish turn; PUBLISHING once it starts.
        AWAITING_SIGNER = "awaiting_signer", "Queued"
        PUBLISHING = "publishing", "Publishing"
        FAILED = "failed", "Failed"
        HELD = "held", "Held"
        SKIPPED = "skipped", "Skipped"
        SEALED = "sealed", "Sealed"
        TESTED = "Tested", "Tested"

    # On its way to being published: found, being mapped, queued or publishing.
    IN_FLIGHT = frozenset(
        {
            Status.DETECTED,
            Status.MAPPED,
            Status.AWAITING_SIGNER,
            Status.PUBLISHING,
        },
    )

    class AnchorStatus(models.TextChoices):
        NONE = "", "Not anchored"
        PENDING = "pending", "Pending"
        ANCHORED = "anchored", "Anchored"
        STOPPED = "stopped", "Stopped"
        GAVE_UP = "gave_up", "Gave up"

    pipeline = models.ForeignKey(
        FeedPipeline,
        on_delete=models.CASCADE,
        related_name="runs",
    )
    item_key = models.CharField(max_length=512)
    item_title = models.CharField(max_length=512, blank=True, default="")
    raw_item = models.JSONField(default=dict)
    property_bag = models.JSONField(blank=True, null=True)
    # The bag was over constants.LARGE_BAG_BYTES as JSON when it was queued.
    # db_default: code from before this column still inserts runs after a rollback.
    large = models.BooleanField(default=False, db_default=False)
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.DETECTED,
    )
    error = models.TextField(blank=True, default="")
    seed_uid = models.CharField(max_length=128, blank=True, default="")
    # The name this run waits on, when it is held for an author nobody assigned (0184).
    held_author = models.CharField(max_length=256, blank=True, default="")
    # Names mapped with no authors entry, which get a stand-in at the run's turn on the
    # publish queue (0251). Emptied once the bag names them all, before the post goes.
    stand_ins_to_mint = models.JSONField(default=list, db_default=[], blank=True)
    # Names this run published a stand-in for, or on a test would (0251).
    new_stand_ins = models.JSONField(default=list, db_default=[], blank=True)
    # When the run last joined the publish queue: its place in line (0248).
    queued_at = models.DateTimeField(blank=True, null=True)
    # When the publish worker claimed the run. A queue can hold a run far longer than
    # a publish takes, so `queued_at` can't say whether one is still running (0263).
    publishing_at = models.DateTimeField(blank=True, null=True)
    # Every publish of this run goes out under one EntryPoint nonce key, `nonce_key`,
    # so of all its tries one UserOp can land (Seed 0.8.1). Only a landed revert
    # raises the try number.
    publish_try = models.PositiveIntegerField(default=1)
    # The block read before the first publish under the current key, and the
    # ManagedAccount it was sent from: findPublishByNonceKey reads that sender's logs
    # from this block. Null until the key's first publish; a Try again under the same
    # key keeps both.
    nonce_from_block = models.PositiveBigIntegerField(blank=True, null=True)
    nonce_sender = models.CharField(max_length=42, blank=True, default="")
    # Something landed under the key that Django can't settle alone (several Posts,
    # or none). Try again is refused until a person checks the chain and edits the run.
    needs_check = models.BooleanField(default=False)
    # The feed item a change is read against (0269): the one the last Publish used, or
    # the feed's at the last Turn on. Both sides are read through the current map, so a
    # map edit alone changes nothing. Null on runs sealed before 0269: raw_item is.
    source_item = models.JSONField(blank=True, null=True)
    # The post's current property attestation uids, as feed-publish read them after
    # the last Publish: {propertyName: uid}. A head that differs at the next update
    # means the post changed in PermaPress. Null when not known.
    head = models.JSONField(blank=True, null=True)
    # The preserved copy of the sealed Publish (permapress 0264), made by feed-publish
    # /anchor apart from the publish (anchors.py). Blank for runs sealed before it
    # shipped or with the preserved-copy flag off. Never changes `status`.
    anchor_status = models.CharField(
        max_length=16,
        choices=AnchorStatus.choices,
        blank=True,
        default=AnchorStatus.NONE,
    )
    anchor_uid = models.CharField(max_length=128, blank=True, default="")
    # The last retry code or stop reason feed-publish gave, or the error it raised.
    anchor_error = models.TextField(blank=True, default="")
    anchor_tries = models.PositiveIntegerField(default=0)
    anchor_next_at = models.DateTimeField(blank=True, null=True)
    # `resume` from an interrupted anchor, so the next try reuses its paid uploads.
    anchor_resume = models.JSONField(blank=True, null=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    # The Re-publish this run came from, when one did (archive migration).
    migration = models.ForeignKey(
        "Migration",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="runs",
    )

    class Meta:
        verbose_name = "feed item run"
        verbose_name_plural = "feed item runs"
        constraints = [
            models.UniqueConstraint(
                fields=["pipeline", "item_key"],
                name="auto_publish_feeditemrun_pipeline_item_key_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["anchor_status", "anchor_next_at"],
                name="auto_publish_run_anchor_due",
            ),
        ]
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.item_key} ({self.status})"

    @property
    def nonce_key(self) -> str:
        """The host nonce key every publish of this try is sent under."""
        return f"run:{self.pk}:{self.publish_try}"


class FeedItemUpdate(models.Model):
    """
    A change in the feed to an item a run published (0269). The run keeps its one
    row per item; each change gets its own: the source it read, when it settled,
    and what became of it. At most one is open per run at a time.
    """

    class Status(models.TextChoices):
        # Changing, or waiting out the settle window.
        SETTLING = "settling", "Settling"
        # Settled, and waiting for its feed's site to be read for the link back (0345).
        CHECKING = "checking", "Checking the site"
        # Waiting in Needs you; `hold_reason` says why.
        HELD = "held", "Held"
        AWAITING_SIGNER = "awaiting_signer", "Queued"
        PUBLISHING = "publishing", "Publishing"
        SEALED = "sealed", "Sealed"
        FAILED = "failed", "Failed"
        # The owner chose Leave it.
        LEFT = "left", "Left"
        # Nothing to publish: the feed went back, or the post can't take an update.
        SKIPPED = "skipped", "Skipped"

    class Hold(models.TextChoices):
        ASK = "ask", "Ask me"
        SHRANK = "shrank", "Body shrank by more than half"
        MANY = "many", "Many items changed in one poll"
        OWNER_EDITED = "owner_edited", "Changed in PermaPress"
        # Published before heads were recorded: an edit can't be ruled out.
        HEAD_UNKNOWN = "head_unknown", "Can't tell whether it changed in PermaPress"
        MISSING = "missing", "A required field is empty"
        # The feed's site doesn't link back, or can't be read (0345): see `error`.
        LINK = "link", "The site doesn't link back"

    run = models.ForeignKey(
        FeedItemRun,
        on_delete=models.CASCADE,
        related_name="updates",
    )
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.SETTLING,
    )
    hold_reason = models.CharField(
        max_length=16,
        choices=Hold.choices,
        blank=True,
        default="",
    )
    # The feed item as this change last read it.
    raw_item = models.JSONField(default=dict)
    # The mapped fields that differ from the run's source item, as last read.
    changed_fields = models.JSONField(default=list)
    # The full bag mapped at settle; feed-publish gets only the changed properties.
    property_bag = models.JSONField(blank=True, null=True)
    patch = models.JSONField(blank=True, null=True)
    # The poll that put more than five items on hold together, so the page says it once.
    many_at = models.DateTimeField(blank=True, null=True)
    error = models.TextField(blank=True, default="")
    first_seen_at = models.DateTimeField(default=timezone.now)
    # The settle clock: the last poll that saw the source change.
    changed_at = models.DateTimeField(default=timezone.now)
    settled_at = models.DateTimeField(blank=True, null=True)
    queued_at = models.DateTimeField(blank=True, null=True)
    publishing_at = models.DateTimeField(blank=True, null=True)
    sealed_at = models.DateTimeField(blank=True, null=True)
    # The owner chose Publish update over an edit made in PermaPress: no head check.
    override_head = models.BooleanField(default=False)
    # The owner or support pressed Publish update or Try again on this change, so the
    # feed's setting no longer decides whether it goes.
    released = models.BooleanField(default=False)
    # As on FeedItemRun: every try goes out under one EntryPoint nonce key.
    publish_try = models.PositiveIntegerField(default=1)
    nonce_from_block = models.PositiveBigIntegerField(blank=True, null=True)
    nonce_sender = models.CharField(max_length=42, blank=True, default="")
    needs_check = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    OPEN_STATUSES = (
        Status.SETTLING,
        Status.CHECKING,
        Status.HELD,
        Status.AWAITING_SIGNER,
        Status.PUBLISHING,
    )

    class Meta:
        verbose_name = "feed item update"
        verbose_name_plural = "feed item updates"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["run"],
                condition=models.Q(
                    status__in=[
                        "settling",
                        "checking",
                        "held",
                        "awaiting_signer",
                        "publishing",
                    ],
                ),
                name="auto_publish_feeditemupdate_one_open_per_run",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.run_id} update {self.pk} ({self.status})"

    @property
    def nonce_key(self) -> str:
        """Its own namespace: a run's key and an update's never collide."""
        return f"update:{self.pk}:{self.publish_try}"


class PublishTurn(models.Model):
    """
    A turn to send from one account. `account` is unique, so two workers never send from
    one account at once. A turn past `expires_at` belongs to a worker that died.
    """

    account = models.CharField(max_length=42, unique=True)
    payer = models.CharField(max_length=64)
    kind = models.CharField(max_length=16)
    large = models.BooleanField(default=False)
    exclusive = models.BooleanField(default=False)
    run = models.ForeignKey(
        FeedItemRun,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="turns",
    )
    token = models.UUIDField(default=uuid.uuid4)
    taken_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()

    class Meta:
        verbose_name = "publish turn"
        verbose_name_plural = "publish turns"

    def __str__(self) -> str:
        return f"{self.account} ({self.kind})"

    def save(self, *args, **kwargs) -> None:
        self.account = self.account.lower()
        self.payer = self.payer.lower()
        super().save(*args, **kwargs)


class StandInMint(models.Model):
    """
    A stand-in Auto-publish publishes for a name (permapress 0251), one per name. The
    row is saved before anything is sent, so every try goes out under its one nonce key
    and a stand-in lands at most once. The daily limit counts these rows.
    """

    pipeline = models.ForeignKey(
        FeedPipeline,
        on_delete=models.CASCADE,
        related_name="stand_in_mints",
    )
    # The run that last sent it.
    run = models.ForeignKey(
        FeedItemRun,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="stand_in_mints",
    )
    # The publication that keeps it: `keptFor` on the record (0246).
    kept_for = models.CharField(max_length=128)
    name = models.TextField()
    # authors.author_key of the name.
    name_key = models.TextField()
    # Blank until it has landed.
    seed_uid = models.CharField(max_length=128, blank=True, default="")
    # As on FeedItemRun: only a landed revert raises the try, and the block and sender
    # are saved before the key's first send.
    publish_try = models.PositiveIntegerField(default=1)
    nonce_from_block = models.PositiveBigIntegerField(blank=True, null=True)
    nonce_sender = models.CharField(max_length=42, blank=True, default="")
    # Something landed under the key that Django can't settle alone. A person checks the
    # chain, then sets seed_uid or clears this.
    needs_check = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "stand-in mint"
        verbose_name_plural = "stand-in mints"
        constraints = [
            models.UniqueConstraint(
                fields=["pipeline", "kept_for", "name_key"],
                name="auto_publish_stand_in_mint_one_per_name",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.seed_uid or 'not published'})"

    @property
    def nonce_key(self) -> str:
        """The host nonce key every publish of this try is sent under."""
        return f"stand-in:{self.pk}:{self.publish_try}"


class PublishAutomationGrant(models.Model):
    """App-held session key + EAS publishAuthorization for a ManagedAccount."""

    class Status(models.TextChoices):
        PENDING_ENROLL = "pending_enroll", "Pending enroll"
        ACTIVE = "active", "Active"
        REVOKED = "revoked", "Revoked"

    # Billing JWT wallet (SIWE admin / EOA) that owns this grant. One grant per
    # wallet per chain: the session key and publishAuthorization are on-chain.
    wallet_address = models.CharField(max_length=42, db_index=True)
    chain_id = models.PositiveBigIntegerField(default=current_chain_id)
    managed_address = models.CharField(max_length=42, db_index=True)
    session_key_address = models.CharField(max_length=42)
    # A local key, encrypted with AUTOMATION_KEY_SECRET. Empty when the key signer holds
    # the key in KMS (key_id).
    session_key_private_key_encrypted = models.TextField(blank=True, default="")
    # The key signer's KMS key id (services/key-signer), or empty for a local key.
    key_id = models.CharField(max_length=256, blank=True, default="")
    authorization_uid = models.CharField(max_length=128, blank=True, default="")
    # The Seed executor the session key was enrolled for: its only approved call
    # target. A key enrolled for another executor can't publish through this one,
    # so prepare rotates the grant when the app's executor differs. Blank for
    # grants made before this was recorded.
    executor_address = models.CharField(max_length=42, blank=True, default="")
    expires_at = models.DateTimeField(blank=True, null=True)
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.PENDING_ENROLL,
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ChainScopedQuerySet.as_manager()

    class Meta:
        verbose_name = "publish automation grant"
        verbose_name_plural = "publish automation grants"
        constraints = [
            models.UniqueConstraint(
                fields=["wallet_address", "chain_id"],
                name="auto_publish_grant_wallet_chain_uniq",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{self.wallet_address} on {self.chain_id} → {self.managed_address} "
            f"({self.status})"
        )


class SessionKeyRemoval(models.Model):
    """
    A session key the owner must remove from their managed account (permapress
    0301). Kept apart from the grant, which re-enrolling overwrites. Closes only
    when the chain shows the key gone, or after it expires.
    """

    class ClosedHow(models.TextChoices):
        REMOVED = "removed", "Removed by the owner"
        GONE = "gone", "Gone from the account"
        EXPIRED = "expired", "Expired"

    wallet_address = models.CharField(max_length=42)
    chain_id = models.PositiveBigIntegerField(default=current_chain_id)
    managed_address = models.CharField(max_length=42)
    session_key_address = models.CharField(max_length=42)
    # Blank when the key was installed but never authorized.
    authorization_uid = models.CharField(max_length=128, blank=True, default="")
    expires_at = models.DateTimeField(blank=True, null=True)
    # Internal; never sent to the app.
    reason = models.TextField(blank=True, default="")
    # "incident", or the staff user's username.
    opened_by = models.CharField(max_length=150)
    opened_at = models.DateTimeField(default=timezone.now)
    closed_at = models.DateTimeField(blank=True, null=True)
    closed_how = models.CharField(
        max_length=16,
        choices=ClosedHow.choices,
        blank=True,
        default="",
    )

    objects = ChainScopedQuerySet.as_manager()

    class Meta:
        verbose_name = "session key removal"
        verbose_name_plural = "session key removals"
        constraints = [
            models.UniqueConstraint(
                fields=["chain_id", "managed_address", "session_key_address"],
                name="auto_publish_key_removal_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["wallet_address", "chain_id", "closed_at"],
                name="auto_publish_key_removal_open",
            ),
        ]

    def __str__(self) -> str:
        state = self.closed_how or "open"
        return f"{self.session_key_address} on {self.managed_address} ({state})"


class OwnerManagedAccount(models.Model):
    """
    The managed account that attests a wallet's records, as the owner's app last
    reported it at billing sign-in. Support mode reads the owner's publications and
    identities by this attester (0219), since a support token names only the wallet.
    """

    wallet_address = models.CharField(max_length=42, primary_key=True)
    managed_address = models.CharField(max_length=42)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"{self.wallet_address} → {self.managed_address}"


class SupportAccess(models.Model):
    """
    What the owner lets PermaPress support do with their Auto-publish (0219, 0224).
    One row per wallet in each environment's database, made at the first active
    subscription. Only the owner changes it; billing never does after that.
    """

    wallet_address = models.CharField(max_length=42, primary_key=True)
    # Support access: read, change and test feeds that are off; Turn off.
    enabled = models.BooleanField(default=False)
    # Create Auto-publish: a new pipeline, off, for this wallet.
    can_create = models.BooleanField(default=False)
    # Turn on: off → on, with the owner's grant active.
    can_turn_on = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "support access"
        verbose_name_plural = "support access"

    def __str__(self) -> str:
        if not self.enabled:
            return f"{self.wallet_address} (off)"
        extras = [
            name
            for name, on in (("create", self.can_create), ("turn on", self.can_turn_on))
            if on
        ]
        return f"{self.wallet_address} (on{', ' + ', '.join(extras) if extras else ''})"


class SupportAccessChange(models.Model):
    """
    A change to one support access switch (0219): which, to what, when. The owner's
    have no staff user; a superuser's in the admin name them and say why (0241).
    """

    wallet_address = models.CharField(max_length=42, db_index=True)
    field = models.CharField(max_length=32)
    value = models.BooleanField()
    staff_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    reason = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "support access change"
        verbose_name_plural = "support access changes"

    def __str__(self) -> str:
        return f"{self.wallet_address} {self.field}={self.value}"


class FeedPipelineChange(models.Model):
    """
    A write to a pipeline, and who made it (0219). Support writes are always
    recorded; the owner sees them on the pipeline page and by email (0221).
    """

    class Actor(models.TextChoices):
        OWNER = "owner", "Owner"
        SUPPORT = "support", "Support"
        BILLING = "billing", "Billing"

    pipeline = models.ForeignKey(
        FeedPipeline,
        on_delete=models.CASCADE,
        related_name="changes",
    )
    actor = models.CharField(max_length=16, choices=Actor.choices)
    staff_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # Names of the fields that changed, in a fixed order; "created" for a new pipeline.
    fields = models.JSONField(default=list)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    # When the owner was emailed about it (0221); null until its batch goes out.
    emailed_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "feed pipeline change"
        verbose_name_plural = "feed pipeline changes"

    def __str__(self) -> str:
        return f"{self.pipeline_id} {self.actor}: {', '.join(self.fields)}"


class NotificationPreference(models.Model):
    """
    One owner email kind, on or off (0221), and the token in that email's
    unsubscribe link (0223). Made the first time an email of the kind goes to the
    wallet, so a default-on preference still has a link. No row means the default.
    """

    class Kind(models.TextChoices):
        SUPPORT_CHANGES = "support_changes", "Support changes"
        SUPPORT_REQUESTS = "support_requests", "Support requests"
        REPUBLISH = "republish", "Re-publish"
        FEED_LINK = "feed_link", "Held for a link"

    wallet_address = models.CharField(max_length=42, db_index=True)
    kind = models.CharField(max_length=32, choices=Kind.choices)
    enabled = models.BooleanField(default=True)
    unsubscribe_token = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "notification preference"
        verbose_name_plural = "notification preferences"
        constraints = [
            models.UniqueConstraint(
                fields=["wallet_address", "kind"],
                name="auto_publish_notification_wallet_kind_uniq",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.wallet_address} {self.kind} ({'on' if self.enabled else 'off'})"


class SupportRequest(models.Model):
    """
    Actions PermaPress support asks an owner to take with one press in the app
    (0261). Staff pick actions from a registry in support_requests.py; they never
    write what the owner reads. Each action is done when its server check says so,
    whoever did it. One open request per wallet per chain.
    """

    wallet_address = models.CharField(max_length=42, db_index=True)
    chain_id = models.PositiveBigIntegerField(default=current_chain_id, db_index=True)
    # Registry keys, in registry order.
    actions = models.JSONField(default=list)
    # The failed runs `retry_failed` tries again, fixed when the request is made.
    retry_run_ids = models.JSONField(default=list, blank=True)
    # The feeds `turn_feeds_on` turns back on, picked by staff (0313).
    turn_on_pipeline_ids = models.JSONField(default=list, blank=True)
    # Why staff asked and how the owner agreed. Staff only: the owner never sees it.
    reason = models.TextField()
    staff_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(default=timezone.now)
    emailed_at = models.DateTimeField(blank=True, null=True)
    seen_at = models.DateTimeField(blank=True, null=True)
    # The last action the owner's press couldn't finish, and why; cleared once done.
    failed_action = models.CharField(max_length=32, blank=True, default="")
    failure = models.TextField(blank=True, default="")
    failed_at = models.DateTimeField(blank=True, null=True)
    done_at = models.DateTimeField(blank=True, null=True)
    withdrawn_at = models.DateTimeField(blank=True, null=True)

    objects = ChainScopedQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "support request"
        verbose_name_plural = "support requests"
        constraints = [
            models.UniqueConstraint(
                fields=["wallet_address", "chain_id"],
                condition=models.Q(done_at__isnull=True, withdrawn_at__isnull=True),
                name="auto_publish_support_request_one_open",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.wallet_address}: {', '.join(self.actions)}"

    @property
    def is_open(self) -> bool:
        return self.done_at is None and self.withdrawn_at is None


def default_selection() -> dict:
    return {"mode": "all"}


class MigrationQuerySet(ChainScopedQuerySet):
    def unfinished(self) -> Self:
        """Re-publishes that still hold their site and need their pipeline."""
        return self.exclude(status__in=Migration.FINISHED)


class Migration(models.Model):
    """
    A Re-publish: an author's back catalogue on a site they publish on today, read
    and published to Seed through one pipeline (archive migration). The link-back
    check proves the site is theirs; discovery and Inspect make its candidates.
    """

    class Status(models.TextChoices):
        VERIFYING = "verifying", "Verifying"
        DISCOVERING = "discovering", "Discovering"
        INSPECTING = "inspecting", "Inspecting"
        READY = "ready", "Ready"
        RUNNING = "running", "Running"
        PAUSED = "paused", "Paused"
        DONE = "done", "Done"
        CANCELLED = "cancelled", "Cancelled"
        FAILED = "failed", "Failed"

    # In these states it no longer holds its site or needs its pipeline.
    FINISHED = frozenset({Status.DONE, Status.CANCELLED, Status.FAILED})

    class PausedReason(models.TextChoices):
        AUTHOR = "author", "The author"
        PREMIUM_ENDED = "premium_ended", "Premium ended"
        GRANT_INACTIVE = "grant_inactive", "The Auto-publish key isn't active"
        MAP_CHANGED = "map_changed", "The map changed"

    class Platform(models.TextChoices):
        NONE = "", "Unknown"
        GHOST = "ghost", "Ghost"
        SUBSTACK = "substack", "Substack"
        WORDPRESS = "wordpress", "WordPress"

    class LinkbackState(models.TextChoices):
        NOT_CHECKED = "not_checked", "Not checked"
        CHECKING = "checking", "Checking"
        PASSED = "passed", "Passed"
        NOT_FOUND = "not_found", "Not found"
        FAILED = "failed", "Failed"

    chain_id = models.PositiveBigIntegerField(default=current_chain_id, db_index=True)
    wallet_address = models.CharField(max_length=42, db_index=True)
    # Made by discovery when none was given: off, and with no feed address when the
    # site has no feed. Null until then.
    pipeline = models.ForeignKey(
        FeedPipeline,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="migrations",
    )
    publication_seed_uid = models.CharField(max_length=128)
    source_url = models.URLField(max_length=2048)
    scope = models.URLField(max_length=2048)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.VERIFYING,
    )
    failure = models.TextField(blank=True, default="")
    platform = models.CharField(
        max_length=16,
        choices=Platform.choices,
        blank=True,
        default=Platform.NONE,
    )
    linkback_state = models.CharField(
        max_length=16,
        choices=LinkbackState.choices,
        default=LinkbackState.NOT_CHECKED,
    )
    linkback_checked_at = models.DateTimeField(blank=True, null=True)
    # The URLs the last check read.
    linkback_pages = models.JSONField(default=list, blank=True)
    linkback_error = models.TextField(blank=True, default="")
    linkback_phrase = models.CharField(max_length=64, blank=True, default="")
    linkback_phrase_expires_at = models.DateTimeField(blank=True, null=True)
    verified_at = models.DateTimeField(blank=True, null=True)
    # The page whose link (or phrase) passed; blank for a staff dry run.
    verified_by_url = models.URLField(max_length=2048, blank=True, default="")
    # One entry per source read: { source, url, found, added, error }.
    discovery_log = models.JSONField(default=list, blank=True)
    # Where discovery resumes; null when it is idle.
    discovery_cursor = models.JSONField(blank=True, null=True)
    selection = models.JSONField(default=default_selection, blank=True)
    approved_at = models.DateTimeField(blank=True, null=True)
    approved_count = models.PositiveIntegerField(default=0)
    paused_reason = models.TextField(blank=True, default="")
    paused_at = models.DateTimeField(blank=True, null=True)
    # The ticker's order: the Re-publish that started a post least recently goes next.
    last_started_at = models.DateTimeField(blank=True, null=True)
    last_published_at = models.DateTimeField(blank=True, null=True)
    finished_at = models.DateTimeField(blank=True, null=True)
    cancelled_at = models.DateTimeField(blank=True, null=True)
    # migration_report's last output.
    report = models.JSONField(blank=True, null=True)
    reported_at = models.DateTimeField(blank=True, null=True)
    # Made by staff's migration_dry_run: never approved, never sealed.
    dry_run = models.BooleanField(default=False)
    # Blank means the pipeline's setting.
    unassigned_author = models.CharField(max_length=16, blank=True, default="")
    unassigned_author_ref = models.CharField(max_length=128, blank=True, default="")
    unassigned_author_name = models.CharField(max_length=256, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    objects = MigrationQuerySet.as_manager()

    class Meta:
        verbose_name = "Re-publish"
        verbose_name_plural = "Re-publishes"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.id} {self.scope} ({self.status})"

    def save(self, *args, **kwargs) -> None:
        self.wallet_address = self.wallet_address.lower()
        super().save(*args, **kwargs)


class MigrationApproval(models.Model):
    """
    One batch of a Re-publish's posts the author's wallet signed for. The ticker
    starts only candidates an approval names; nothing else publishes.
    """

    migration = models.ForeignKey(
        Migration,
        on_delete=models.CASCADE,
        related_name="approvals",
    )
    # SHA-256, lowercase hex, of the batch's canonical URLs sorted, joined by "\n".
    list_hash = models.CharField(max_length=64)
    candidate_ids = models.JSONField(default=list)
    # { name, count } per name the author rule would hold, most posts first.
    held_names = models.JSONField(default=list, blank=True)
    # Names this batch may mint as stand-ins (0251); empty until stand-ins ship.
    stand_in_names = models.JSONField(default=list, blank=True)
    message = models.TextField()
    # Blank only for a staff dry run.
    signature = models.CharField(max_length=132, blank=True, default="")
    signer = models.CharField(max_length=42, blank=True, default="")
    issued_at = models.DateTimeField()
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "Re-publish approval"
        verbose_name_plural = "Re-publish approvals"
        ordering = ["created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["migration", "list_hash"],
                name="auto_publish_approval_migration_hash_uniq",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.migration_id} {self.list_hash[:12]} ({len(self.candidate_ids)})"

    def save(self, *args, **kwargs) -> None:
        self.signer = self.signer.lower()
        super().save(*args, **kwargs)


class MigrationCandidate(models.Model):
    """One URL a Re-publish found on the site, and what Inspect made of it."""

    class Access(models.TextChoices):
        NONE = "", "Not inspected"
        PUBLIC = "public", "Public"
        PAYWALLED = "paywalled", "Paywalled"
        UNKNOWN = "unknown", "Unknown"

    class State(models.TextChoices):
        FOUND = "found", "Found"
        INSPECTED = "inspected", "Inspected"
        EXCLUDED = "excluded", "Excluded"
        APPROVED = "approved", "Approved"
        QUEUED = "queued", "Queued"

    class Reason(models.TextChoices):
        NONE = "", "None"
        PAYWALLED = "paywalled", "Paywalled"
        DUPLICATE = "duplicate", "Duplicate"
        OUTSIDE_WINDOW = "outside_window", "Outside the window"
        OUTSIDE_WHEN = "outside_when", "Outside When"
        ACCESS_UNKNOWN = "access_unknown", "Access unknown"
        NOT_PICKED = "not_picked", "Not picked"
        NOT_A_POST = "not_a_post", "Not a post"
        UNREADABLE = "unreadable", "Unreadable"

    class Source(models.TextChoices):
        SUBSTACK_ARCHIVE = "substack-archive", "Substack archive"
        SITEMAP = "sitemap", "Sitemap"
        FEED_PAGE = "feed-page", "Feed page"
        CRAWL = "crawl", "Crawl"
        LISTING = "listing", "Listing"
        PASTED = "pasted", "Pasted"

    migration = models.ForeignKey(
        Migration,
        on_delete=models.CASCADE,
        related_name="candidates",
    )
    # As discovered. Extract reads this one: the canonical may drop a slash the
    # site needs.
    url = models.URLField(max_length=2048)
    canonical_url = models.URLField(max_length=2048)
    discovered_by = models.CharField(max_length=32, choices=Source.choices, blank=True)
    title = models.CharField(max_length=1024, blank=True, default="")
    date_published = models.DateTimeField(blank=True, null=True)
    # The date as the page wrote it.
    date_published_raw = models.CharField(max_length=128, blank=True, default="")
    author_names = models.JSONField(default=list, blank=True)
    feature_image_url = models.URLField(max_length=2048, blank=True, default="")
    word_estimate = models.PositiveIntegerField(blank=True, null=True)
    image_count = models.PositiveIntegerField(blank=True, null=True)
    tags = models.JSONField(default=list, blank=True)
    access = models.CharField(
        max_length=16,
        choices=Access.choices,
        blank=True,
        default=Access.NONE,
    )
    # The paywall marker or heuristic that decided `access`.
    access_signal = models.CharField(max_length=128, blank=True, default="")
    inspect_error = models.TextField(blank=True, default="")
    inspect_tries = models.PositiveIntegerField(default=0)
    state = models.CharField(max_length=16, choices=State.choices, default=State.FOUND)
    excluded_reason = models.CharField(
        max_length=32,
        choices=Reason.choices,
        blank=True,
        default=Reason.NONE,
    )
    duplicate_of_run = models.ForeignKey(
        FeedItemRun,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    duplicate_of_candidate = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    picked = models.BooleanField(default=False)
    run = models.OneToOneField(
        FeedItemRun,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="migration_candidate",
    )
    approval = models.ForeignKey(
        MigrationApproval,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="candidates",
    )
    inspected_ms = models.PositiveIntegerField(blank=True, null=True)
    extracted_ms = models.PositiveIntegerField(blank=True, null=True)
    sealed_at = models.DateTimeField(blank=True, null=True)
    bytes_uploaded = models.PositiveBigIntegerField(blank=True, null=True)
    gas_used = models.PositiveBigIntegerField(blank=True, null=True)
    discovered_at = models.DateTimeField(default=timezone.now)
    inspected_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        verbose_name = "Re-publish candidate"
        verbose_name_plural = "Re-publish candidates"
        constraints = [
            models.UniqueConstraint(
                fields=["migration", "canonical_url"],
                name="auto_publish_candidate_migration_canonical_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["migration", "state", "excluded_reason"],
                name="auto_publish_candidate_counts",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.canonical_url} ({self.state})"
