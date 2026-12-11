from __future__ import annotations

import re

from django import forms
from django.contrib import admin

from permapress_api.features import tester_flag_names
from permapress_api.testers.models import Tester

WALLET = re.compile(r"0x[0-9a-f]{40}")


class TesterAdminForm(forms.ModelForm):
    """
    One checkbox per flag with a ``testers`` list in this deployment's features.json.
    A name ticked earlier and since removed from the file isn't offered, so the next
    save drops it.
    """

    features = forms.MultipleChoiceField(
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    class Meta:
        model = Tester
        fields = ("wallet_address", "label", "features")
        help_texts = {
            "wallet_address": "The wallet they sign in with: Settings › Accounts.",  # noqa: RUF001
        }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields["features"].choices = [(n, n) for n in tester_flag_names()]

    def clean_wallet_address(self) -> str:
        wallet = self.cleaned_data["wallet_address"].strip().lower()
        if not WALLET.fullmatch(wallet):
            msg = "A wallet address is 0x and 40 hex characters."
            raise forms.ValidationError(msg)
        return wallet


@admin.register(Tester)
class TesterAdmin(admin.ModelAdmin):
    form = TesterAdminForm
    list_display = ("label", "wallet_address", "features", "created_at")
    search_fields = ("label", "wallet_address")
