from __future__ import annotations

from django.contrib import admin
from django.contrib import messages
from django.utils import timezone
from django.utils.html import format_html

from permapress_api.beta.models import BetaInvite
from permapress_api.beta.services import InviteEmailError
from permapress_api.beta.services import InviteRotateError
from permapress_api.beta.services import create_invite
from permapress_api.beta.services import maybe_send_invite_email
from permapress_api.beta.services import rotate_invite_code


@admin.register(BetaInvite)
class BetaInviteAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "label",
        "email",
        "created_at",
        "expires_at",
        "emailed_at",
        "redeemed_at",
        "revoked_at",
    )
    list_filter = ("redeemed_at", "revoked_at", "emailed_at")
    search_fields = ("label", "email", "id", "code")
    readonly_fields = (
        "id",
        "invite_code_display",
        "code_hash",
        "created_at",
        "emailed_at",
        "redeemed_at",
        "revoked_at",
    )
    actions = ("revoke_invites", "resend_invite_emails")

    class Media:
        js = ("admin/js/beta_invite_code_reveal.js",)

    def get_fields(self, request, obj=None):
        if obj is None:
            return ("label", "email", "expires_at")
        return (
            "label",
            "email",
            "expires_at",
            "id",
            "invite_code_display",
            "code_hash",
            "created_at",
            "emailed_at",
            "redeemed_at",
            "revoked_at",
        )

    @admin.display(description="Invite code")
    def invite_code_display(self, obj: BetaInvite) -> str:
        code = (obj.code or "").strip()
        if not code:
            return (
                "Unavailable for this record — use Resend (or clear email and "
                "set it again) to mint a stored code."
            )
        return format_html(
            '<div class="beta-invite-code-wrap" '
            'style="display:inline-flex;align-items:center;gap:0.5rem">'
            '<input type="password" readonly value="{}" '
            'class="beta-invite-code-input" autocomplete="off" spellcheck="false" '
            'style="font-family:ui-monospace,monospace;letter-spacing:0.05em;'
            'width:12rem">'
            '<button type="button" class="button beta-invite-code-toggle">'
            "Show"
            "</button>"
            "</div>",
            code,
        )

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if "email" in form.base_fields:
            form.base_fields["email"].help_text = (
                "When set for the first time, a new invite code is generated "
                "(if editing an existing invite) and emailed to this address."
            )
        return form

    def save_model(self, request, obj, form, change):
        if not change:
            invite, plaintext = create_invite(
                label=obj.label or "",
                email=obj.email or "",
                expires_at=obj.expires_at,
            )
            obj.pk = invite.pk
            obj.id = invite.id
            obj.code_hash = invite.code_hash
            obj.code = invite.code
            obj.created_at = invite.created_at
            self._try_send(
                request,
                invite,
                plaintext,
                created_banner=f"Invite created. Code: {plaintext}",
            )
            obj.emailed_at = invite.emailed_at
            return

        previous_email = ""
        if obj.pk:
            previous_email = (
                BetaInvite.objects.filter(pk=obj.pk)
                .values_list("email", flat=True)
                .first()
                or ""
            )
        previous_blank = not previous_email.strip()
        new_email = (obj.email or "").strip()
        email_just_set = previous_blank and bool(new_email)

        super().save_model(request, obj, form, change)

        if email_just_set and obj.emailed_at is None:
            try:
                plaintext = rotate_invite_code(obj)
            except InviteRotateError as exc:
                messages.error(request, str(exc))
                return
            self._try_send(
                request,
                obj,
                plaintext,
                created_banner=f"Email added; invite code regenerated: {plaintext}",
            )

    def _try_send(
        self,
        request,
        invite: BetaInvite,
        plaintext: str,
        *,
        created_banner: str,
    ) -> None:
        try:
            sent = maybe_send_invite_email(invite, plaintext)
        except InviteEmailError as exc:
            messages.warning(
                request,
                f"{created_banner} Email not sent: {exc}",
            )
            return
        if sent:
            messages.success(
                request,
                f"{created_banner} Invite email sent to {invite.email}.",
            )
        else:
            messages.success(request, created_banner)

    @admin.action(description="Revoke selected invites", permissions=["change"])
    def revoke_invites(self, request, queryset):
        updated = queryset.filter(revoked_at__isnull=True).update(
            revoked_at=timezone.now(),
        )
        self.message_user(request, f"Revoked {updated} invite(s).")

    @admin.action(
        description="Resend invite email (rotates code)",
        permissions=["change"],
    )
    def resend_invite_emails(self, request, queryset):
        sent = 0
        skipped = 0
        for invite in queryset:
            if not (invite.email or "").strip():
                skipped += 1
                continue
            try:
                plaintext = rotate_invite_code(invite)
                maybe_send_invite_email(invite, plaintext)
            except (InviteRotateError, InviteEmailError) as exc:
                messages.error(
                    request,
                    f"{invite.id}: {exc}",
                )
                skipped += 1
                continue
            sent += 1
        if sent:
            self.message_user(request, f"Resent {sent} invite email(s).")
        if skipped and not sent:
            self.message_user(
                request,
                f"Could not resend {skipped} invite(s).",
                level=messages.WARNING,
            )
