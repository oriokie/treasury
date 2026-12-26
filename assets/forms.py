from django import forms
from accounts.forms import StyledFormMixin
from departments.models import Department
from .models import FixedAsset, DepreciationRule, Acquisition, Location


class FixedAssetForm(StyledFormMixin, forms.ModelForm):
    """The register entry plus how the asset was acquired.

    Every asset records its provenance (EAM §9.3), so the acquisition is never
    guessed later: a purchase is paid through an expense, a donation is
    recognised at fair value, and an opening-balance asset predates the system.
    """
    acq_source = forms.ChoiceField(
        label="How acquired", choices=Acquisition.Source.choices,
        initial=Acquisition.Source.PURCHASE, required=False)
    donor_name = forms.CharField(
        label="Donor", max_length=120, required=False,
        help_text="For a donated asset: who gave it.")

    class Meta:
        model = FixedAsset
        fields = ["name", "asset_class", "category", "status", "tag", "serial_no",
                  "acquired_on", "in_service_on", "cost", "salvage_value",
                  "method", "rate", "department", "location_fk", "location",
                  "custodian", "reference", "notes"]
        widgets = {"acquired_on": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
                   "in_service_on": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
                   "notes": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["department"].queryset = Department.objects.filter(active=True).select_related("parent")
        self.fields["department"].required = False
        self.fields["method"].required = False
        self.fields["rate"].required = False
        self.fields["method"].help_text = "Leave blank to use the category rule / default."
        for f in ("asset_class", "status", "tag", "serial_no", "in_service_on",
                  "location_fk", "custodian"):
            self.fields[f].required = False
        existing = getattr(self.instance, "pk", None)
        if existing:
            self.fields["department"].help_text = "Use the transfer form on the asset page to change funds."
            self.fields["status"].help_text = "Use the asset page to record a change of status."
            # provenance is recorded once, on the way in
            for f in ("acq_source", "donor_name"):
                self.fields[f].widget = forms.HiddenInput()
        self._style()

    def clean_status(self):
        current = self.instance.status or FixedAsset.Status.IN_SERVICE
        status = self.cleaned_data.get("status") or current
        if self.instance.pk and status != current:
            raise forms.ValidationError("Use the asset page to record a change of status.")
        if not self.instance.pk and status == FixedAsset.Status.DISPOSED:
            raise forms.ValidationError("Record a disposal on the asset page after acquisition.")
        return status

    def clean(self):
        data = super().clean()
        if data.get("in_service_on") and data.get("acquired_on") and (
                data["in_service_on"] < data["acquired_on"]):
            self.add_error("in_service_on", "Commissioning cannot precede acquisition.")
        if not self.instance.pk:
            return data
        if "department" in self.changed_data:
            self.add_error("department", "Request a fund transfer on the asset page for approval.")
        financial = {"cost", "category", "asset_class", "salvage_value", "method", "rate",
                     "acquired_on", "in_service_on"}
        if financial.intersection(self.changed_data):
            from core.models import period_locked
            if self.instance.disposed:
                raise forms.ValidationError("A disposed asset’s recorded financial terms cannot change.")
            if any(period_locked(day) for day in (self.instance.acquired_on, self.instance.in_service_on,
                                                   data.get("acquired_on"), data.get("in_service_on"))):
                raise forms.ValidationError("The asset’s financial details affect a locked period.")
            acquisition = getattr(self.instance, "acquisition", None)
            if (acquisition and acquisition.posts_own_journal
                    and {"cost", "acquired_on"}.intersection(self.changed_data)):
                raise forms.ValidationError("A recorded donation has its own voucher. Use a dated "
                                            "capital payment to add costs.")
        return data

    def clean_cost(self):
        """Keep small purchases off the register when a threshold is set."""
        from core.models import SiteConfig
        cost = self.cleaned_data.get("cost")
        floor = SiteConfig.get().capitalisation_threshold or 0
        if cost is not None and floor and cost < floor and not getattr(self.instance, "pk", None):
            raise forms.ValidationError(
                f"Below the capitalisation threshold of {floor:,.2f} — record this as "
                f"a running cost (an expense) rather than an asset.")
        return cost


class DepreciationRuleForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = DepreciationRule
        fields = ["category", "method", "rate"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"] = forms.ChoiceField(choices=FixedAsset.Category.choices)
        self._style()


class DisposalForm(forms.Form):
    disposed_on = forms.DateField(input_formats=["%Y-%m-%d"])
    method = forms.ChoiceField(choices=FixedAsset.DisposalMethod.choices)
    proceeds = forms.DecimalField(max_digits=12, decimal_places=2, min_value=0)
    # Disposal cash belongs to a local fund. Crediting a trust fund and
    # reversing TRUST_PAYABLE would incorrectly erase the fund's liability.
    fund = forms.ModelChoiceField(queryset=Department.objects.filter(
        active=True, fund_type=Department.FundType.LOCAL))


class TransferForm(forms.Form):
    date = forms.DateField(input_formats=["%Y-%m-%d"], required=False)
    to_location = forms.ModelChoiceField(queryset=Location.objects.filter(active=True), required=False)
    to_fund = forms.ModelChoiceField(queryset=Department.objects.filter(active=True), required=False)
