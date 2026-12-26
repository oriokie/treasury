"""Controls specific to the church settings editor."""
from django import forms
from django.core.validators import MaxValueValidator, MinValueValidator, URLValidator

from . import modules
from .fields import EncryptedCharField

# Public URLs, email and background jobs are shared across several modules.
_MODULE_FIELDS = {
    "assets": ("asset_depr_", "capitalisation_threshold"),
    "assistant": ("llm_",),
    "pledges": ("pledge_", "mb_code_group_history", "dev_live_", "dev_codes_"),
    "messaging": ("telegram_", "sms_", "queue_inquiry_", "whatsapp_"),
    "payables": ("cheque_",),
    "portal": ("portal_self_claim_enabled",),
}

_LIMITS = {
    "trust_remit_due_day": (1, 31),
    "pledge_match_fuzzy_threshold": (0, 1),
    "mb_code_group_history_months": (1, 24),
    "email_port": (1, 65535),
    "asset_depr_rate": (0, 100),
    "capitalisation_threshold": (0, None),
    "petty_cash_float": (0, None),
    "dual_approval_threshold": (0, None),
    "sms_cost_per_message": (0, None),
    "sms_rate_per_minute": (1, None),
    "telegram_session_minutes": (1, None),
    "camp_offering_goal": (0, None),
    "cheque_width_mm": (1, None),
    "cheque_height_mm": (1, None),
    "cheque_font_pt": (1, None),
}


class SettingSecret(forms.PasswordInput):
    """Never return a stored or newly submitted credential in the page."""

    template_name = "core/widgets/setting_secret.html"

    def __init__(self, form, name, password):
        field = form.fields[name]
        saved = bool(form.initial.get(name))
        super().__init__(attrs={
            **password.attrs,
            "maxlength": field.max_length,
            "placeholder": "Saved. Leave blank to keep." if saved else "No value saved",
        })
        self.saved = saved
        self.label = field.label
        self.clear = bool(form.data.get(name + "_clear")) and not field.disabled
        self.reenter = bool(form.data.get(name)) and not field.disabled

    def get_context(self, name, value, attrs):
        ctx = super().get_context(name, value, attrs)
        ctx["widget"].update(saved=self.saved, clear=self.clear, label=self.label,
                             reenter=self.reenter)
        return ctx


def configure_inputs(form):
    # Use the same password control attributes for all credential inputs.
    password = form.fields["sms_api_key"].widget
    states = modules.states(form.instance.module_states)
    locked = tuple(prefix for module, prefixes in _MODULE_FIELDS.items()
                   if states[module] != modules.ON for prefix in prefixes)
    for name, field in form.fields.items():
        if name.startswith(locked):
            # A hidden tab or an old browser page cannot change disabled modules.
            field.disabled = True
        if name == "setup_pending":
            field.label = "Show the church setup checklist"
            field.help_text = "Turn this on to resume guided setup."
        if name == "daraja_enabled":
            field.help_text = field.help_text.replace("Telegram tab", "Features tab")
        if name == "telegram_pin":
            field.label = "Shared Telegram PIN"
            field.help_text = "Removing this PIN leaves only personal PINs for sign-in."
        if isinstance(form.instance._meta.get_field(name), EncryptedCharField) or name == "telegram_pin":
            field.widget = SettingSecret(form, name, password)
        if name in ("site_base_url", "sms_api_url", "whatsapp_api_url", "llm_base_url"):
            field.widget = forms.URLInput(attrs=field.widget.attrs)
            if not field.disabled:
                field.validators.append(URLValidator(schemes=["https", "http"]))
        if isinstance(field, forms.DateField):
            field.widget = forms.DateInput(format="%Y-%m-%d", attrs={"type": "date", "class": "field"})
        if field.disabled:
            continue
        if name in _LIMITS:
            low, high = _LIMITS[name]
            field.widget.attrs["min"] = low
            field.validators.append(MinValueValidator(low))
            if high is not None:
                field.widget.attrs["max"] = high
                field.validators.append(MaxValueValidator(high))


def clean_secrets(form):
    data = form.cleaned_data
    for name, field in form.fields.items():
        widget = field.widget
        if not isinstance(widget, SettingSecret) or field.disabled or name not in data:
            continue
        if widget.clear:
            if data[name]:
                form.add_error(name, "Choose either replacement or removal.")
        elif not data[name]:
            data[name] = form.initial.get(name, "")


def settings_revision(form):
    """Compare the page with the record before saving the whole settings form.

    Individual editors use update_fields, which can leave updated_at unchanged.
    Include their values and the chosen funds without putting credentials in HTML.
    """
    import json
    from django.core.signing import Signer

    values = {}
    for name, value in form.initial.items():
        if isinstance(form.fields[name], forms.ModelMultipleChoiceField):
            value = sorted(item.pk for item in value)
        values[name] = value
    values["module_states"] = form.instance.module_states
    return Signer(salt="church-settings").signature(json.dumps(values, sort_keys=True, default=str))
