from __future__ import annotations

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
    feed_url = models.URLField(max_length=2048)
    mapping_document = models.JSONField(default=dict)
    publish_when = models.JSONField(default=dict, blank=True)
    # Every item_key in the feed at the last Turn on. Poll never runs these:
    # an item that arrived while off is missed, not published late (0149).
    baseline_item_keys = models.JSONField(default=list, blank=True)
    enabled = models.BooleanField(default=False)
    # Why the server turned it off, when it did (0222): "premium_ended", or blank
    # when the author did. Cleared by the next Turn on.
    off_reason = models.CharField(max_length=32, blank=True, default="")
    turned_off_at = models.DateTimeField(blank=True, null=True)
    connected_at = models.DateTimeField(blank=True, null=True)
    last_polled_at = models.DateTimeField(blank=True, null=True)
    last_error = models.TextField(blank=True, default="")
    # What a name with no authors lookup entry does (0184): hold the item, publish
    # it as one identity, or publish it with the name only. Lives beside When.
    unassigned_author = models.CharField(max_length=16, default="hold")
    unassigned_author_ref = models.CharField(max_length=128, blank=True, default="")
    unassigned_author_name = models.CharField(max_length=256, blank=True, default="")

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


class FeedItemRun(models.Model):
    class Status(models.TextChoices):
        DETECTED = "detected", "Detected"
        MAPPED = "mapped", "Mapped"
        # Queued for the one-at-a-time publish worker; PUBLISHING once it starts (0248).
        AWAITING_SIGNER = "awaiting_signer", "Queued"
        PUBLISHING = "publishing", "Publishing"
        FAILED = "failed", "Failed"
        HELD = "held", "Held"
        SKIPPED = "skipped", "Skipped"
        SEALED = "sealed", "Sealed"
        TESTED = "Tested", "Tested"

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
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.DETECTED,
    )
    error = models.TextField(blank=True, default="")
    seed_uid = models.CharField(max_length=128, blank=True, default="")
    # The name this run waits on, when it is held for an author nobody assigned (0184).
    held_author = models.CharField(max_length=256, blank=True, default="")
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
    session_key_private_key_encrypted = models.TextField()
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
