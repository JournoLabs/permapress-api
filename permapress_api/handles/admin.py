from __future__ import annotations

from django import forms
from django.contrib import admin

from permapress_api.handles import rules
from permapress_api.handles.models import Handle
from permapress_api.handles.models import HandleReservation


class HandleAdminForm(forms.ModelForm):
    """
    Staff create a handle for a wallet here, which is how the site's /@ route is
    tested before the app can claim one. The target isn't read from the chain: the
    site 404s a revoked or missing seed itself.
    """

    class Meta:
        model = Handle
        fields = (
            "handle",
            "wallet_address",
            "chain_id",
            "seed_uid",
            "schema",
            "kind",
            "claimed_at",
            "pointed_at",
            "retired_at",
        )

    def clean_handle(self) -> str:
        handle = rules.normalize(self.cleaned_data["handle"])
        reason = rules.invalid_reason(handle)
        if reason:
            raise forms.ValidationError(reason)
        return handle

    def clean_wallet_address(self) -> str:
        return self.cleaned_data["wallet_address"].strip().lower()

    def clean_seed_uid(self) -> str:
        return self.cleaned_data["seed_uid"].strip().lower()


@admin.register(Handle)
class HandleAdmin(admin.ModelAdmin):
    form = HandleAdminForm
    list_display = (
        "handle",
        "wallet_address",
        "schema",
        "seed_uid",
        "kind",
        "claimed_at",
        "retired_at",
    )
    list_filter = ("schema", "kind", "retired_at", "chain_id")
    search_fields = ("handle", "wallet_address", "seed_uid")

    def has_delete_permission(self, request, obj=None) -> bool:
        # A handle is never given to another account (0283), so other staff retire
        # it. A superuser may delete a row that shouldn't exist, which frees the
        # name (0306).
        return request.user.is_superuser

    def get_readonly_fields(self, request, obj=None):
        return ("handle",) if obj else ()


@admin.register(HandleReservation)
class HandleReservationAdmin(admin.ModelAdmin):
    list_display = ("handle", "reason", "created_at")
    search_fields = ("handle", "reason")
