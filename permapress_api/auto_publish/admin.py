from __future__ import annotations

from django import forms
from django.contrib import admin
from django.contrib import messages
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import format_html
from django.utils.html import format_html_join

from permapress_api.auto_publish.anchors import requeue
from permapress_api.auto_publish.grants import revoke_for_exposure
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedLink
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import FeedPipelineChange
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationApproval
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.models import PublishTurn
from permapress_api.auto_publish.models import SessionKeyRemoval
from permapress_api.auto_publish.models import StandInMint
from permapress_api.auto_publish.models import SupportAccess
from permapress_api.auto_publish.models import SupportAccessChange
from permapress_api.auto_publish.models import SupportRequest
from permapress_api.auto_publish.services import feed_label
from permapress_api.auto_publish.site_migration.discovery import restart_failed
from permapress_api.auto_publish.site_migration.inspect import restart_unreadable
from permapress_api.auto_publish.site_migration.views import counts
from permapress_api.auto_publish.support import SWITCHES
from permapress_api.auto_publish.support import support_access_for
from permapress_api.auto_publish.support import update_support_access
from permapress_api.auto_publish.support_requests import ACTIONS
from permapress_api.auto_publish.support_requests import TURN_FEEDS_ON
from permapress_api.auto_publish.support_requests import SupportRequestError
from permapress_api.auto_publish.support_requests import availability
from permapress_api.auto_publish.support_requests import create_request
from permapress_api.auto_publish.support_requests import evaluate
from permapress_api.auto_publish.support_requests import status_label
from permapress_api.auto_publish.support_requests import validate_request
from permapress_api.auto_publish.support_requests import withdraw


class ReadOnlyAdmin(admin.ModelAdmin):
    """Shown to staff, changed only by the product: never by hand in the admin."""

    def has_add_permission(self, request, obj=None) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


def _ask_the_owner_url(wallet: str) -> str:
    return (
        f"{reverse('admin:auto_publish_supportrequest_add')}"
        f"?wallet_address={wallet.lower()}"
    )


@admin.register(FeedPipeline)
class FeedPipelineAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "chain_id",
        "publication_seed_uid",
        "wallet_address",
        "enabled",
        "connected_at",
        "last_polled_at",
    )
    list_filter = ("enabled", "chain_id")
    search_fields = ("publication_seed_uid", "wallet_address", "feed_url")
    # The map and When are edited in the app, where they are checked (0219). Support
    # opens the owner's page with Open in app, not this form.
    readonly_fields = (
        "support",
        "mapping_document",
        "publish_when",
        "recent_changes",
    )

    @admin.display(description="Support access (set by the owner)")
    def support(self, obj: FeedPipeline) -> str:
        if obj.pk is None:
            return "—"
        access = support_access_for(obj.wallet_address)
        if access is None:
            return "No support access: this wallet has never been Premium."
        if not access.enabled:
            return format_html(
                "Off since {}. Only the owner can turn it back on, from Settings in "
                "PermaPress, or by agreeing to a request.<br>"
                '<a href="{}">Ask the owner</a>',
                f"{access.updated_at:%d %b %Y, %H:%M}",
                _ask_the_owner_url(obj.wallet_address),
            )
        on_off = "On" if access.can_create else "Off"
        turn_on = "On" if access.can_turn_on else "Off"
        links = [
            (reverse("support:open-pipeline", args=[obj.pk]), "Open in app"),
            (_ask_the_owner_url(obj.wallet_address), "Ask the owner"),
        ]
        if access.can_create:
            links.append(
                (
                    reverse("support:new-pipeline", args=[obj.wallet_address]),
                    "New Auto-publish for this wallet",
                ),
            )
        return format_html(
            "On · Create Auto-publish: {} · Turn on: {} · last changed {}<br>{}",
            on_off,
            turn_on,
            f"{access.updated_at:%d %b %Y, %H:%M}",
            format_html_join(" · ", '<a href="{}">{}</a>', links),
        )

    @admin.display(description="Recent changes")
    def recent_changes(self, obj: FeedPipeline) -> str:
        changes = list(obj.changes.select_related("staff_user")[:10]) if obj.pk else []
        if not changes:
            return "—"
        return format_html_join(
            "<br>",
            "{} · {}{} · {}",
            (
                (
                    f"{change.created_at:%d %b %Y, %H:%M}",
                    change.get_actor_display(),
                    f" ({change.staff_user})" if change.staff_user else "",
                    ", ".join(change.fields),
                )
                for change in changes
            ),
        )


@admin.register(FeedItemRun)
class FeedItemRunAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "pipeline",
        "item_key",
        "status",
        "needs_check",
        "seed_uid",
        "anchor_status",
        "created_at",
    )
    # A run that needs a person: check the chain, then set seed_uid and status (or clear
    # needs_check so the owner can Try again).
    list_filter = ("status", "needs_check", "anchor_status")
    actions = ("requeue_anchor",)

    @admin.action(
        description="Try the preserved copy again (stopped or gave up only)",
        permissions=["change"],
    )
    def requeue_anchor(self, request, queryset):
        count = requeue(queryset)
        self.message_user(request, f"{count} anchor(s) queued again.")

    search_fields = (
        "item_key",
        "item_title",
        "seed_uid",
        "pipeline__publication_seed_uid",
    )


@admin.register(FeedLink)
class FeedLinkAdmin(admin.ModelAdmin):
    list_display = (
        "feed_url",
        "site",
        "wallet_address",
        "state",
        "passed_at",
        "missing_since",
        "unread_since",
        "checked_at",
    )
    list_filter = ("state",)
    search_fields = ("feed_url", "site", "wallet_address", "publication_seed_uid")

    # Read-only: a pass typed in here would publish someone else's site.
    def has_add_permission(self, request, obj=None) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


@admin.register(StandInMint)
class StandInMintAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "pipeline",
        "seed_uid",
        "publish_try",
        "needs_check",
        "created_at",
    )
    # One that needs a person: check the chain, then set seed_uid and clear needs_check
    # (or clear it alone when nothing landed) so the owner can Try again.
    list_filter = ("needs_check",)
    readonly_fields = ("pipeline", "run", "kept_for", "name", "name_key")
    search_fields = ("name", "seed_uid", "kept_for")

    def has_add_permission(self, request, obj=None) -> bool:
        return False


@admin.register(PublishTurn)
class PublishTurnAdmin(ReadOnlyAdmin):
    """A superuser may delete a turn to free its account before it expires."""

    list_display = (
        "account",
        "payer",
        "kind",
        "large",
        "exclusive",
        "run",
        "taken_at",
        "expires_at",
    )
    search_fields = ("account", "payer")

    def has_delete_permission(self, request, obj=None) -> bool:
        return bool(request.user.is_superuser)


@admin.register(PublishAutomationGrant)
class PublishAutomationGrantAdmin(admin.ModelAdmin):
    list_display = (
        "wallet_address",
        "chain_id",
        "managed_address",
        "session_key_address",
        "status",
        "expires_at",
        "updated_at",
    )
    list_filter = ("status", "chain_id")
    search_fields = (
        "wallet_address",
        "managed_address",
        "session_key_address",
        "authorization_uid",
    )
    readonly_fields = ("session_key_private_key_encrypted", "key_id")
    actions = ("ask_owner_to_remove_key",)

    @admin.action(
        description="Ask the owner to remove this key",
        permissions=["change"],
    )
    def ask_owner_to_remove_key(self, request, queryset):
        """
        Stop using each grant's key and show its owner the notice to remove it (0301).
        Asks first: a healthy grant's Auto-publish stops too.
        """
        grants = [g for g in queryset if g.session_key_address]
        if request.POST.get("post") != "yes":
            return TemplateResponse(
                request,
                "admin/auto_publish/ask_owner_to_remove_key.html",
                {**self.admin_site.each_context(request), "grants": grants},
            )
        for grant in grants:
            revoke_for_exposure(grant, opened_by=request.user.get_username())
        skipped = queryset.count() - len(grants)
        self.message_user(
            request,
            f"Asked {len(grants)} owner(s) to remove their key."
            + (f" Skipped {skipped} with no key." if skipped else ""),
            messages.SUCCESS,
        )
        return None


class SupportAccessForm(forms.ModelForm):
    reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=(
            "Why you are changing the owner's switches, and how they agreed to it. "
            "Saved with the change (0241)."
        ),
    )

    class Meta:
        model = SupportAccess
        fields = ("enabled", "can_create", "can_turn_on")


@admin.register(SupportAccess)
class SupportAccessAdmin(admin.ModelAdmin):
    """
    The owner changes these in the app (0219). A superuser may change them here, for
    an owner who has agreed and can't do it themselves, giving a reason; every
    change is logged with who and why (0241). Other staff can look, not edit.
    """

    form = SupportAccessForm
    list_display = (
        "wallet_address",
        "enabled",
        "can_create",
        "can_turn_on",
        "updated_at",
    )
    list_filter = ("enabled", "can_create", "can_turn_on")
    search_fields = ("wallet_address",)
    readonly_fields = ("wallet_address", "recent_changes")
    fields = (
        "wallet_address",
        "enabled",
        "can_create",
        "can_turn_on",
        "reason",
        "recent_changes",
    )

    def has_add_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return bool(request.user.is_superuser)

    def get_fields(self, request, obj=None):
        if self.has_change_permission(request, obj):
            return self.fields
        return (
            "wallet_address",
            "enabled",
            "can_create",
            "can_turn_on",
            "recent_changes",
        )

    @admin.display(description="Recent changes")
    def recent_changes(self, obj: SupportAccess) -> str:
        changes = SupportAccessChange.objects.filter(
            wallet_address=obj.wallet_address,
        ).select_related("staff_user")[:10]
        if not changes:
            return "None"
        return format_html_join(
            "",
            "<div>{} · {} {} · {}{}</div>",
            (
                (
                    change.created_at.strftime("%Y-%m-%d %H:%M"),
                    change.field,
                    "on" if change.value else "off",
                    change.staff_user or "the owner",
                    f": {change.reason}" if change.reason else "",
                )
                for change in changes
            ),
        )

    def save_model(self, request, obj, form, change) -> None:
        # Through update_support_access, so each switch changed is logged like the
        # owner's, with the superuser and the reason.
        current = SupportAccess.objects.get(pk=obj.pk)
        update_support_access(
            current,
            {api_name: form.cleaned_data[field] for api_name, field in SWITCHES},
            staff_user_id=request.user.pk,
            reason=form.cleaned_data["reason"].strip(),
        )


@admin.register(SessionKeyRemoval)
class SessionKeyRemovalAdmin(ReadOnlyAdmin):
    list_display = (
        "wallet_address",
        "chain_id",
        "session_key_address",
        "opened_by",
        "opened_at",
        "closed_how",
        "closed_at",
    )
    list_filter = ("closed_how", "chain_id")
    search_fields = ("wallet_address", "managed_address", "session_key_address")


@admin.register(SupportAccessChange)
class SupportAccessChangeAdmin(ReadOnlyAdmin):
    list_display = (
        "wallet_address",
        "field",
        "value",
        "staff_user",
        "reason",
        "created_at",
    )
    list_filter = ("field",)
    search_fields = ("wallet_address",)


@admin.register(FeedPipelineChange)
class FeedPipelineChangeAdmin(ReadOnlyAdmin):
    list_display = ("pipeline", "actor", "staff_user", "fields", "created_at")
    list_filter = ("actor",)
    search_fields = ("pipeline__wallet_address", "pipeline__publication_seed_uid")


class _ActionChoices(forms.CheckboxSelectMultiple):
    """Checkboxes that draw an action this wallet doesn't need as disabled (0261)."""

    def __init__(self, *args, disabled: set[str] | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.disabled = disabled or set()

    def create_option(  # noqa: PLR0913, PLR0917
        self,
        name,
        value,
        label,
        selected,
        index,
        subindex=None,
        attrs=None,
    ):
        option = super().create_option(
            name,
            value,
            label,
            selected,
            index,
            subindex,
            attrs,
        )
        if value in self.disabled:
            option["attrs"]["disabled"] = True
        return option


class SupportRequestForm(forms.ModelForm):
    """
    Staff pick actions from the registry; they never write what the owner reads.
    With a wallet in the address (?wallet_address=, from Ask the owner), each action
    shows the server's fact and an action the wallet doesn't need can't be ticked.
    """

    wallet_address = forms.CharField(
        max_length=42,
        help_text="The owner's wallet, as Premium knows it.",
    )
    actions = forms.MultipleChoiceField(
        choices=[(a.key, a.staff_label) for a in ACTIONS],
        widget=_ActionChoices,
        help_text=(
            "The server works out each fact. An action this wallet doesn't need can't "
            "be ticked."
        ),
    )
    # The feeds Turn feeds back on names, by staff's pick (0313). Not a model field:
    # create_request stores the ids.
    turn_on_feeds = forms.TypedMultipleChoiceField(
        label="Feeds to turn back on",
        coerce=int,
        required=False,
        choices=[],
        widget=forms.CheckboxSelectMultiple,
        help_text=(
            "For Turn feeds back on. The owner reads each feed's name. Ticked: turned "
            "off when PermaPress stopped using the key."
        ),
    )
    reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=(
            "Why you are asking, and how the owner agreed or was told. Staff only: "
            "the owner never reads this."
        ),
    )

    class Meta:
        model = SupportRequest
        fields = ("wallet_address", "actions", "reason")

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        wallet = (
            self.data.get("wallet_address") or self.initial.get("wallet_address") or ""
        ).strip()
        if not wallet:
            self.fields["actions"].choices = [
                (a.key, format_html("<b>{}</b><br>{}", a.staff_label, _owner_reads(a)))
                for a in ACTIONS
            ]
            return
        checks = availability(wallet)
        self.fields["actions"].choices = [
            (
                a.key,
                format_html(
                    "<b>{}</b> · {}<br><small>Owner reads: {}</small>",
                    a.staff_label,
                    checks[a.key].fact,
                    _owner_reads(a, exposed=bool(checks[a.key].extra.get("exposed"))),
                ),
            )
            for a in ACTIONS
        ]
        self.fields["actions"].widget.disabled = {
            key for key, check in checks.items() if not check.available
        }
        feeds = checks[TURN_FEEDS_ON].extra.get("feeds", [])
        feeds_field = self.fields["turn_on_feeds"]
        assert isinstance(feeds_field, forms.ChoiceField)
        feeds_field.choices = [
            (
                feed.pk,
                format_html(
                    "{} <small>· off since {}</small>",
                    feed_label(feed),
                    f"{feed.turned_off_at:%d %b %Y}" if feed.turned_off_at else "?",
                ),
            )
            for feed, _exposed in feeds
        ]
        if not self.is_bound:
            self.initial["turn_on_feeds"] = [
                feed.pk for feed, exposed in feeds if exposed
            ]

    def clean(self):
        cleaned = super().clean() or {}
        wallet = (cleaned.get("wallet_address") or "").strip().lower()
        self.instance.wallet_address = wallet
        if wallet and cleaned.get("actions") and cleaned.get("reason"):
            try:
                validate_request(
                    wallet=wallet,
                    actions=cleaned["actions"],
                    reason=cleaned["reason"],
                    turn_on_pipeline_ids=cleaned.get("turn_on_feeds") or [],
                )
            except SupportRequestError as exc:
                raise forms.ValidationError(str(exc)) from exc
        return cleaned


def _owner_reads(action, *, exposed: bool = False) -> str:
    title = action.title.format(n="n", items="items", feeds="feeds")
    sentence = action.sentence
    if exposed and action.exposed_sentence:
        sentence = action.exposed_sentence
    return f"{title}. {sentence}"


@admin.register(SupportRequest)
class SupportRequestAdmin(admin.ModelAdmin):
    """
    Ask an owner to take named actions with one press in the app (0261). Made here,
    never edited: Withdraw ends one. The status comes from the server's checks, so a
    request closes itself however the owner settled it.
    """

    form = SupportRequestForm
    list_display = (
        "wallet_address",
        "asks_for",
        "reason",
        "status",
        "staff_user",
        "created_at",
    )
    list_filter = ("chain_id",)
    search_fields = ("wallet_address", "reason")
    actions = ("withdraw_requests",)
    readonly_fields = (
        "wallet_address",
        "chain_id",
        "asks_for",
        "reason",
        "status",
        "staff_user",
        "created_at",
        "emailed_at",
        "seen_at",
        "done_at",
        "withdrawn_at",
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("staff_user")

    def get_fields(self, request, obj=None):
        if obj is None:
            return ("wallet_address", "actions", "turn_on_feeds", "reason")
        return self.readonly_fields

    def get_readonly_fields(self, request, obj=None):
        return () if obj is None else self.readonly_fields

    def has_change_permission(self, request, obj=None) -> bool:
        # Viewable; never edited. Withdraw is the one change.
        return obj is None and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    @admin.display(description="Asks for")
    def asks_for(self, obj: SupportRequest) -> str:
        labels = {a.key: a.staff_label for a in ACTIONS}
        return format_html_join(
            "",
            "<div>{}</div>",
            ((labels.get(key, key),) for key in obj.actions),
        )

    @admin.display(description="Status")
    def status(self, obj: SupportRequest) -> str:
        if obj.is_open:
            evaluate(obj)
        return status_label(obj)

    def save_model(self, request, obj, form, change) -> None:
        if change:
            return
        # Through create_request, so it's checked once more and the owner is emailed.
        made = create_request(
            wallet=form.cleaned_data["wallet_address"],
            actions=form.cleaned_data["actions"],
            reason=form.cleaned_data["reason"],
            staff_user_id=request.user.pk,
            turn_on_pipeline_ids=form.cleaned_data.get("turn_on_feeds") or [],
        )
        obj.pk = made.pk
        obj.__dict__.update(made.__dict__)

    @admin.action(description="Withdraw the selected requests", permissions=["change"])
    def withdraw_requests(self, request, queryset) -> None:
        count = 0
        for obj in queryset:
            if obj.is_open:
                withdraw(obj)
                count += 1
        self.message_user(
            request,
            f"Withdrew {count} request{'s' if count != 1 else ''}.",
        )


@admin.register(Migration)
class MigrationAdmin(ReadOnlyAdmin):
    """Read-only but for two actions, which restart a stopped discovery or Inspect. They
    need the change permission, which ``ReadOnlyAdmin`` denies everyone for editing."""

    list_display = (
        "id",
        "scope",
        "wallet_address",
        "status",
        "linkback_state",
        "platform",
        "dry_run",
        "created_at",
    )
    list_filter = ("status", "linkback_state", "platform", "dry_run")
    search_fields = ("scope", "source_url", "wallet_address", "publication_seed_uid")
    readonly_fields = ("candidate_counts",)

    @admin.display(description="Candidates")
    def candidate_counts(self, obj: Migration) -> str:
        c = counts(obj)
        url = (
            reverse("admin:auto_publish_migrationcandidate_changelist")
            + f"?migration__id__exact={obj.pk}"
        )
        parts = [
            ("found", c["found"]),
            ("inspected", c["inspected"]),
            *sorted(c["excluded"].items()),
        ]
        return format_html(
            '<a href="{}">{} candidates</a>: {}',
            url,
            c["total"],
            ", ".join(f"{name or 'excluded'} {n}" for name, n in parts),
        )

    actions = ("start_discovery_again", "inspect_unreadable_again")

    def has_restart_permission(self, request) -> bool:
        return request.user.has_perm("auto_publish.change_migration")

    @admin.action(description="Start discovery again", permissions=["restart"])
    def start_discovery_again(self, request, queryset) -> None:
        started = sum(restart_failed(m) for m in queryset)
        self.message_user(request, f"Started discovery again for {started}.")

    @admin.action(description="Inspect unreadable again", permissions=["restart"])
    def inspect_unreadable_again(self, request, queryset) -> None:
        queued = sum(restart_unreadable(m) for m in queryset)
        self.message_user(request, f"Queued Inspect again for {queued}.")


@admin.register(MigrationApproval)
class MigrationApprovalAdmin(ReadOnlyAdmin):
    list_display = ("id", "migration", "list_hash", "signer", "issued_at", "created_at")
    list_filter = ("created_at",)
    search_fields = ("list_hash", "signer")
    list_select_related = ("migration",)
    raw_id_fields = ("migration",)


@admin.register(MigrationCandidate)
class MigrationCandidateAdmin(ReadOnlyAdmin):
    list_display = (
        "id",
        "migration",
        "canonical_url",
        "state",
        "excluded_reason",
        "access",
        "discovered_by",
        "date_published",
    )
    list_filter = ("state", "excluded_reason", "access", "discovered_by")
    search_fields = ("url", "canonical_url", "title")
    list_select_related = ("migration",)
    raw_id_fields = ("migration", "duplicate_of_run", "duplicate_of_candidate", "run")
