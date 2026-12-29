from __future__ import annotations

from typing import TYPE_CHECKING

from django import forms
from django.contrib import admin

from permapress_api.testers.admin import WALLET
from permapress_api.uploads.models import AllowanceOverride
from permapress_api.uploads.models import UploadCharge

if TYPE_CHECKING:
    from django.http import HttpRequest


@admin.register(UploadCharge)
class UploadChargeAdmin(admin.ModelAdmin):
    list_display = ("wallet", "charged_bytes", "shared", "state", "created_at")
    list_filter = ("state", "shared")
    search_fields = ("wallet",)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj=None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj=None) -> bool:
        return False


class AllowanceOverrideForm(forms.ModelForm):
    class Meta:
        model = AllowanceOverride
        fields = ("wallet", "limit_bytes", "reason")

    def clean_wallet(self) -> str:
        wallet = self.cleaned_data["wallet"].strip().lower()
        if not WALLET.fullmatch(wallet):
            msg = "A wallet address is 0x and 40 hex characters."
            raise forms.ValidationError(msg)
        return wallet


@admin.register(AllowanceOverride)
class AllowanceOverrideAdmin(admin.ModelAdmin):
    form = AllowanceOverrideForm
    list_display = ("wallet", "limit_bytes", "reason", "updated_at")
    search_fields = ("wallet",)
