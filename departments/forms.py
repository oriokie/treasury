from django import forms
from accounts.forms import StyledFormMixin
from .models import Department, DevelopmentGroup, FundLeader


class DepartmentForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = Department
        fields = ["name", "parent", "fund_type", "category", "opening_balance",
                  "children_in_expenses", "show_in_expenses", "collection_only",
                  "income_account", "budget_under"]
        # 'active' is derived from lifecycle status on save; use the close/reopen
        # workflow (not this form) to change whether the account is open.

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # only top-level funds may be parents (one level of nesting), never self
        qs = Department.objects.filter(parent__isnull=True)
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        self.fields["parent"].queryset = qs
        self.fields["parent"].required = False
        self.fields["parent"].empty_label = "— none (top-level fund) —"

        # budgeting home: another top-level fund that is not itself budgeted
        # under someone else (one hop, so the budget never loops)
        bq = Department.objects.filter(parent__isnull=True, budget_under__isnull=True,
                                       active=True)
        if self.instance and self.instance.pk:
            bq = bq.exclude(pk=self.instance.pk)
        f = self.fields["budget_under"]
        f.queryset = bq.order_by("name")
        f.required = False
        f.label = "Budget under (optional)"
        f.empty_label = "— its own budget —"

        # `opening_balance` is the FOUNDING figure — what this fund held on the
        # day the church started using this system. It is NOT a yearly opening:
        # every later year's opening is DERIVED from it (founding + all movement
        # before that year), and year-end close never writes it.
        #
        # So editing it does not adjust "the opening" — it silently rewrites the
        # balance of this fund in EVERY year the church has ever recorded,
        # backwards. The budget page was locked against this; this form was the
        # other way in, and had the same hole.
        #
        # Once a year has been formally closed, the history it underpins is final
        # and the field is read-only. Before that, during first-time setup, it is
        # editable — but says plainly what it is.
        from core.models import YearEndClose
        locked = YearEndClose.objects.exists()
        f = self.fields["opening_balance"]
        f.label = "Founding balance (brought forward at first use)"
        if locked:
            last = YearEndClose.objects.order_by("-year").first()
            f.disabled = True
            f.help_text = (
                f"Locked for the {last.year} year-end close. Each year's opening "
                f"balance is calculated automatically.")
            if self.instance.pk:
                for key in ("fund_type", "parent"):
                    self.fields[key].disabled = True
                    self.fields[key].help_text = (
                        "Locked to preserve how this fund is reported in closed years.")
        else:
            f.help_text = (
                "What this fund held on the day the church started using this "
                "system — a ONE-TIME figure, not a yearly one. Every later year's "
                "opening is calculated from it, so changing it shifts this fund's "
                "balance in every period. Set it during first-time setup and then "
                "leave it alone; it locks automatically the first time a year is "
                "closed.")
        self._style()

    def clean(self):
        data = super().clean()
        under = data.get("budget_under")
        if data.get("parent") and self.instance.pk and self.instance.budgeted_funds.exists():
            names = ", ".join(self.instance.budgeted_funds.values_list("name", flat=True)[:3])
            self.add_error("parent",
                f"Other funds are budgeted under this one ({names}). Move them to "
                f"another fund before making this a sub-account.")
        if under is not None:
            if data.get("parent"):
                self.add_error("budget_under",
                    "A sub-account is always budgeted with its parent fund. "
                    "Set this on the parent instead.")
            elif self.instance.pk and self.instance.budgeted_funds.exists():
                names = ", ".join(self.instance.budgeted_funds
                                  .values_list("name", flat=True)[:3])
                self.add_error("budget_under",
                    f"Other funds are budgeted under this one ({names}). Move "
                    f"them first, so a budget never sits two funds deep.")
        return data


class DevelopmentGroupForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = DevelopmentGroup
        fields = ["number", "name", "target", "leader_name", "leader_email", "active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Surface the auto-assigned DEV… bank code so treasurers can share it;
        # it is not editable here (regeneration would break printed cards).
        if self.instance and self.instance.pk and self.instance.match_code:
            self.fields["match_code_display"] = forms.CharField(
                label="Bank reference code",
                required=False,
                initial=self.instance.match_code,
                disabled=True,
                help_text="Put this code in a bank / M-Pesa reference to "
                          "auto-allocate to this development group.")
        self._style()


class FundLeaderForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = FundLeader
        fields = ["name", "phone", "email", "active", "notes",
                  "departments", "groups"]
        widgets = {
            "departments": forms.CheckboxSelectMultiple,
            "groups": forms.CheckboxSelectMultiple,
            "notes": forms.TextInput,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["departments"].queryset = (
            Department.objects.filter(active=True).order_by("name"))
        self.fields["departments"].required = False
        self.fields["departments"].help_text = (
            "Funds this leader receives statements for. Tick a parent fund to "
            "include its sub-accounts as separate emails.")
        self.fields["groups"].queryset = (
            DevelopmentGroup.objects.filter(active=True).order_by("number"))
        self.fields["groups"].required = False
        self.fields["groups"].label = "Development groups"
        self.fields["phone"].widget.attrs["placeholder"] = "07XXXXXXXX"
        self.fields["email"].widget.attrs["placeholder"] = "optional@example.com"
        self._style()

    def clean_phone(self):
        from members.models import normalize_phone
        raw = (self.cleaned_data.get("phone") or "").strip()
        if not raw:
            return ""
        norm = normalize_phone(raw)
        if not norm:
            raise forms.ValidationError(
                "Enter a valid Kenyan mobile number (e.g. 0712 345 678).")
        return norm

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("phone") and not cleaned.get("email"):
            raise forms.ValidationError(
                "Add at least a phone number or an email so statements can be sent.")
        return cleaned


class FundLeaderSendForm(StyledFormMixin, forms.Form):
    start = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    end = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    leader_ids = forms.MultipleChoiceField(
        required=False, widget=forms.CheckboxSelectMultiple)

    def __init__(self, *args, leaders=None, **kwargs):
        super().__init__(*args, **kwargs)
        leaders = leaders or FundLeader.objects.none()
        self.fields["leader_ids"].choices = [
            (str(l.pk), l.name) for l in leaders]
        self._style()

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("start"), cleaned.get("end")
        if start and end and end < start:
            raise forms.ValidationError("End date must be on or after the start.")
        return cleaned

    def selected_leaders(self):
        ids = [int(x) for x in self.cleaned_data.get("leader_ids") or []
               if str(x).isdigit()]
        return FundLeader.objects.filter(pk__in=ids, active=True)
