from django import forms
from accounts.forms import StyledFormMixin
from .models import SiteConfig


def opening_cash_locked():
    """Changing a founding balance would restate every completed year."""
    from .models import YearEndClose
    return YearEndClose.objects.filter(lines__isnull=False).exists()


class SiteConfigForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = SiteConfig
        # DENYLIST, not allowlist (recommendation #74a). A ModelForm bound with
        # `fields = [...]` silently omits any model field not named in the list,
        # so adding a setting to SiteConfig used to require also remembering to
        # add it here — and forgetting left the setting unreachable with no error.
        # `exclude` inverts that: every editable field binds automatically, and
        # only the deliberately-excluded few are named. `board_config` is edited
        # through its own board-configuration screen, not this general form;
        # id/updated_at are not user-editable. A test
        # (test_siteconfig_form_binds_every_field) asserts this stays true.
        exclude = ["id", "updated_at", "board_config", "module_states",
                   "dev_codes_share_token", "dev_live_share_token"]
        widgets = {"sms_receipt_template": forms.Textarea(attrs={"rows": 3}),
                   "queue_inquiry_sms_template": forms.Textarea(attrs={"rows": 4}),
                   "contrib_sms_template": forms.Textarea(attrs={"rows": 4}),
                   "receipt_message": forms.Textarea(attrs={"rows": 3}),
                   "pledge_thanks_template": forms.Textarea(attrs={"rows": 2}),
                   "pledge_reminder_template": forms.Textarea(attrs={"rows": 2}),
                   "pledge_fulfilled_template": forms.Textarea(attrs={"rows": 2}),
                   "telegram_envelope_funds": forms.CheckboxSelectMultiple(),
                   "lcb_departments": forms.CheckboxSelectMultiple()}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style()
        self.opening_cash_locked = opening_cash_locked()
        for name, help_text in {
            "opening_bank_balance": "Bank balance before the first recorded transaction.",
            "opening_cash_on_hand": "Cash still to be banked when records began.",
            "opening_unremitted_trust": "Unremitted trust funds when records began.",
        }.items():
            self.fields[name].help_text = help_text
            self.fields[name].disabled = self.opening_cash_locked
        self.fields["opening_bank_balance_confirmed"].disabled = self.opening_cash_locked
        self.fields["sms_api_key"].widget = forms.PasswordInput(
            render_value=True, attrs={"class": "field"})
        self.fields["llm_api_key"].widget = forms.PasswordInput(
            render_value=True, attrs={"class": "field"})
        self.fields["telegram_bot_token"].widget = forms.PasswordInput(
            render_value=True, attrs={"class": "field"})
        self.fields["daraja_passkey"].widget = forms.PasswordInput(
            render_value=True, attrs={"class": "field"})
        self.fields["daraja_consumer_secret"].widget = forms.PasswordInput(
            render_value=True, attrs={"class": "field"})
        _env_help = self.fields["daraja_env"].help_text
        self.fields["daraja_env"] = forms.ChoiceField(
            label="Daraja environment",
            choices=[("SANDBOX", "Sandbox (test)"), ("PRODUCTION", "Production (live)")],
            initial=self.instance.daraja_env or "SANDBOX", required=False,
            help_text=_env_help)
        self.fields["daraja_env"].widget.attrs.update({"class": "field field--select"})
        from departments.models import Department
        self.fields["contrib_fund"].queryset = (
            Department.objects.filter(active=True).order_by("name"))
        self.fields["contrib_fund"].required = False
        self.fields["telegram_envelope_funds"].queryset = (
            Department.objects.filter(active=True).select_related("parent").order_by("name"))
        self.fields["telegram_envelope_funds"].required = False
        # LCB department picker — local funds only
        self.fields["lcb_departments"].queryset = (
            Department.objects.filter(fund_type=Department.FundType.LOCAL)
            .order_by("name"))
        self.fields["lcb_departments"].required = False
        self.fields["asset_depr_method"] = forms.ChoiceField(
            label="Default depreciation method",
            choices=[("STRAIGHT", "Straight-line"), ("REDUCING", "Reducing balance"),
                     ("NONE", "Not depreciated")],
            initial=self.instance.asset_depr_method or "STRAIGHT", required=False)
        self.fields["asset_depr_method"].widget.attrs.update({"class": "field--select"})
        if "mb_code_group_history_months" in self.fields:
            self.fields["mb_code_group_history_months"].widget.attrs.update(
                {"min": 1, "max": 24, "step": 1})

    def clean_mb_code_group_history_months(self):
        n = self.cleaned_data.get("mb_code_group_history_months") or 6
        return max(1, min(24, int(n)))


class UserPreferenceForm(StyledFormMixin, forms.ModelForm):
    """Per-user appearance & workspace preferences.

    Uses ``exclude`` rather than a ``fields`` allowlist (the frozen-allowlist
    trap, rec #114): a preference field added to the model later appears here
    automatically instead of silently vanishing from the page. Excluded are
    only the non-form fields (relations, JSON blobs managed by their own UIs,
    timestamps)."""
    class Meta:
        from core.models import UserPreference
        model = UserPreference
        exclude = ["user", "dashboard_widgets", "favourite_pages", "table_state", "updated_at"]

    def __init__(self, *args, **kwargs):
        from core.models import UserPreference
        super().__init__(*args, **kwargs)
        self._style()
        from core.modules import is_on, module_for_url_name
        current = self.instance.landing_page or "dashboard"
        self.fields["landing_page"] = forms.ChoiceField(
            choices=[(k, label) for k, label in UserPreference.LANDING_CHOICES
                     if k == current or is_on(module_for_url_name(k))],
            required=False,
            initial=self.instance.landing_page or "dashboard")
        self.fields["landing_page"].widget.attrs.update({"class": "field field--select"})
        from core.appearance import HEX_COLOUR
        self.fields["accent"] = forms.ChoiceField(
            choices=[(key, key.title()) for key in UserPreference.ACCENT_PRESETS]
                    + [("custom", "Custom")],
            widget=forms.Select(attrs={"class": "field field--select"}))
        self.fields["accent_custom"] = forms.RegexField(
            regex=HEX_COLOUR, required=False, label="Custom colour",
            error_messages={"invalid": "Use a six-digit hex colour such as #145d82."},
            widget=forms.TextInput(attrs={"class": "field", "placeholder": "#145d82"}))
        self.fields["rows_per_page"].widget.attrs.update(
            {"min": 5, "max": 200, "step": 1})
        self.fields["toast_duration"].widget.attrs.update(
            {"min": 2, "max": 30, "step": 1})

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("accent") == "custom" and not cleaned.get(
                "accent_custom", self.instance.accent_custom):
            raise forms.ValidationError("Choose a custom colour before selecting Custom.")
        return cleaned

    def clean_rows_per_page(self):
        n = self.cleaned_data["rows_per_page"]
        return max(5, min(200, n))

    def clean_toast_duration(self):
        n = self.cleaned_data["toast_duration"]
        return max(2, min(30, n))
