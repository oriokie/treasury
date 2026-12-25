"""Forms for the console and the public signup page."""
import datetime as dt

from django import forms
from django.conf import settings as django_settings
from django.core.validators import DomainNameValidator
from django.utils import timezone

from core.models import SiteConfig
from tenants.models import CODE_VALIDATOR, Church, ChurchDomain, Plan, normalise_host

# The name and absolute site URL are copied to the new church for reports and mail.
CHURCH_NAME_LIMIT = SiteConfig._meta.get_field("church_name").max_length
CHURCH_HOST_LIMIT = SiteConfig._meta.get_field("site_base_url").max_length - len("https://")

RESERVED_CODES = {"admin", "www", "mail", "billing", "console", "api", "platform",
                  "support", "help", "status", "static", "cpanel", "webmail", "ftp",
                  "training", "test", "demo", "new", "control"}


def church_host(value):
    """Validate the complete name before stripping any port or scheme."""
    host = value.strip().lower().removesuffix(".")
    if host.endswith("."):
        raise forms.ValidationError("Enter the church's domain name.", code="host")
    validator = DomainNameValidator(accept_idna=False, code="host", message=(
        "Enter just the domain name, for example hill.example.org, without a URL or path."))
    validator(host)
    if len(host) > CHURCH_HOST_LIMIT:
        raise forms.ValidationError(
            f"Use a domain of at most {CHURCH_HOST_LIMIT} characters for church links.",
            code="host")
    if host in {normalise_host(h) for h in django_settings.TREASURY_PLATFORM_HOSTS}:
        raise forms.ValidationError("This address belongs to the platform console.", code="host")
    return host


def check_code(code, host="", exclude_signup=None, email="", count_unconfirmed=True):
    """A church address that is free: not taken, not reserved. ``email`` is
    who asks, so their own unconfirmed signup doesn't count; pass
    ``count_unconfirmed=False`` while who asks isn't known yet."""
    code = (code or "").strip().lower()
    CODE_VALIDATOR(code)
    if code.endswith("-"):
        raise forms.ValidationError("An address cannot end with a hyphen.")
    if code in RESERVED_CODES or code.startswith("training-"):
        raise forms.ValidationError("That address is reserved. Choose another.")
    if Church.objects.using("control").filter(code=code).exists():
        raise forms.ValidationError("That address is taken. Choose another.")
    from console.models import ProvisionJob, Signup
    if ProvisionJob.objects.using("control").filter(
            code=code, status__in=(ProvisionJob.PENDING, ProvisionJob.RUNNING)).exists():
        raise forms.ValidationError("That address is being set up already.")
    others = Signup.objects.using("control").filter(
        code=code, status__in=(Signup.EMAIL, Signup.PENDING, Signup.APPROVED))
    if exclude_signup is not None:
        others = others.exclude(pk=exclude_signup.pk)
    # a signup whose confirmation link has expired no longer holds the address
    from console.signup import CONFIRM_DAYS
    others = others.exclude(status=Signup.EMAIL,
                            created_at__lt=timezone.now() - dt.timedelta(days=CONFIRM_DAYS))
    if email:
        # the same person signing up again (the first email never came)
        others = others.exclude(status=Signup.EMAIL, email__iexact=email)
    if not count_unconfirmed:
        others = others.exclude(status=Signup.EMAIL)
    if others.exists():
        raise forms.ValidationError("Someone has asked for that address already.")
    if host:
        host = church_host(host)
        if ChurchDomain.objects.using("control").filter(host=host).exists():
            raise forms.ValidationError("That address is in use.", code="host")
        if ProvisionJob.objects.using("control").filter(
                host=host, status__in=(ProvisionJob.PENDING, ProvisionJob.RUNNING)).exists():
            raise forms.ValidationError("That address is being set up already.", code="host")
    return code


class NewChurchForm(forms.Form):
    church_name = forms.CharField(max_length=CHURCH_NAME_LIMIT)
    code = forms.CharField(max_length=30, help_text="Lower-case letters, digits and hyphens.")
    host = forms.CharField(max_length=253, required=False,
                           help_text="Blank: <code>.<product domain>.")
    field_name = forms.CharField(max_length=120, required=False,
                                 label="Field or conference")
    licence = forms.ChoiceField(choices=[("trial", "A trial of the plan"),
                                         ("open", "Every module, no end date")])
    plan = forms.ModelChoiceField(queryset=Plan.objects.none(), required=False)
    treasurer_name = forms.CharField(max_length=150)
    treasurer_email = forms.EmailField()
    treasurer_phone = forms.CharField(max_length=30, required=False)
    db_name = forms.CharField(max_length=200, required=False,
                              help_text="Only when you created the database yourself.")
    db_user = forms.CharField(max_length=100, required=False)
    db_password = forms.CharField(max_length=300, required=False,
                                  widget=forms.PasswordInput(render_value=True))

    def __init__(self, *args, settings=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.ps = settings
        self.fields["plan"].queryset = Plan.objects.using("control").filter(active=True) \
            .order_by("sort_order")

    def clean(self):
        data = super().clean()
        code = data.get("code")
        if code:
            host = (data.get("host") or "").strip() or self.ps.host_for(code.strip().lower())
            if not host:
                self.add_error("host", "Give the address, or set the product domain in Settings.")
            else:
                try:
                    data["code"] = check_code(code, host)
                    data["host"] = normalise_host(host)
                except forms.ValidationError as exc:
                    self.add_error("host" if data.get("host") and exc.code == "host" else "code", exc)
        if data.get("licence") == "trial" and not data.get("plan"):
            self.add_error("plan", "Choose the plan for the trial.")
        if self.ps.provision_backend == self.ps.BACKEND_MANUAL and not data.get("db_name"):
            self.add_error("db_name", "Create the database in cPanel and give its name, "
                                      "or let cPanel create it (Settings).")
        if self.ps.provision_backend != self.ps.BACKEND_MANUAL:
            data["db_name"] = data["db_user"] = data["db_password"] = ""
        return data

    #: the wizard's steps and the fields on each
    STEPS = {"church": ("church_name", "code", "host", "field_name"),
             "licence": ("licence", "plan"),
             "treasurer": ("treasurer_name", "treasurer_email", "treasurer_phone"),
             "database": ("db_name", "db_user", "db_password")}

    def check_database(self):
        """Open the database given by hand and make sure it is empty. Kept out
        of clean(), so checking an earlier step doesn't connect to it."""
        from console.onboarding import check_database
        from console.provision import ProvisionError
        d = self.cleaned_data
        if self.ps.provision_backend != self.ps.BACKEND_MANUAL or not d.get("db_name"):
            return
        try:
            check_database(self.ps, d["db_name"], d.get("db_user"), d.get("db_password"))
        except ProvisionError as exc:
            self.add_error("db_name", str(exc))

    def first_step_with_errors(self):
        return next((step for step, fields in self.STEPS.items()
                     if any(f in self.errors for f in fields)), "church")

    def make_job(self, by):
        from console.models import ProvisionJob
        d = self.cleaned_data
        return ProvisionJob.objects.using("control").create(
            code=d["code"], church_name=d["church_name"].strip(), field_name=d["field_name"],
            host=d["host"], plan=d.get("plan"), licence=d["licence"],
            treasurer_name=d["treasurer_name"].strip(), treasurer_email=d["treasurer_email"],
            treasurer_phone=d.get("treasurer_phone", ""), db_name=d.get("db_name", ""),
            db_user=d.get("db_user", ""), db_password=d.get("db_password", ""),
            requested_by=by)


def _text(autocomplete, **attrs):
    return forms.TextInput(attrs={"autocomplete": autocomplete, **attrs})


class SignupForm(forms.Form):
    plan = forms.ModelChoiceField(queryset=Plan.objects.none(), empty_label=None,
                                  error_messages={"required": "Choose a plan.",
                                                  "invalid_choice": "Choose a plan."})
    church_name = forms.CharField(
        max_length=CHURCH_NAME_LIMIT, label="Church name", widget=_text("organization"),
        error_messages={"required": "Give your church's name."})
    code = forms.CharField(
        max_length=30, label="Your Treasury address",
        widget=_text("off", autocapitalize="none", spellcheck="false"),
        help_text="This is where you sign in. Small letters, numbers and hyphens.",
        error_messages={"required": "Choose an address."})
    field_name = forms.CharField(max_length=120, required=False,
                                 label="Field or conference", widget=_text("off"))
    location = forms.CharField(max_length=200, required=False, label="Town or county",
                               widget=_text("off"))
    contact_name = forms.CharField(
        max_length=150, label="Your name", widget=_text("name"),
        help_text="You become the church's first treasurer in Treasury.",
        error_messages={"required": "Give your name."})
    email = forms.EmailField(
        label="Email", widget=forms.EmailInput(attrs={"autocomplete": "email"}),
        error_messages={"required": "Give your email address."})
    phone = forms.CharField(
        max_length=30, label="Phone",
        widget=_text("tel", type="tel", inputmode="tel", placeholder="0712 345 678"),
        error_messages={"required": "Give a phone number we can reach you on."})
    accept = forms.BooleanField(
        label="I accept the terms of service, privacy policy and data processing agreement",
        error_messages={"required": "Please accept these to sign up."})
    #: left empty by people; robots fill it in
    website = forms.CharField(required=False, label="Leave this empty",
                              widget=_text("off", tabindex="-1"))

    #: the steps of the page and the fields on each
    STEPS = {"plan": ("plan",),
             "church": ("church_name", "code", "field_name", "location"),
             "you": ("contact_name", "email", "phone", "accept")}

    def first_step_with_errors(self):
        """Where to open the page again: the first step with something to put
        right, or the last one when the trouble isn't in a field."""
        return next((step for step, fields in self.STEPS.items()
                     if any(f in self.errors for f in fields)), "you")

    def __init__(self, *args, settings=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.ps = settings
        qs = Plan.objects.using("control").filter(active=True).order_by("sort_order")
        if settings and settings.signup_plan_codes:
            qs = qs.filter(code__in=settings.signup_plan_codes)
        self.fields["plan"].queryset = qs

    def clean_code(self):
        code = self.cleaned_data["code"]
        # the raw email: the same person signing up again is not "someone else".
        # The church step comes before the email, so until there is one, an
        # unconfirmed signup may be their own; sending the form checks it again.
        email = (self.data.get("email") or "").strip()
        return check_code(code, self.ps.host_for(code.strip().lower()) if self.ps else "",
                          email=email, count_unconfirmed=bool(email))

    def clean_phone(self):
        phone = "".join(c for c in self.cleaned_data["phone"] if c.isdigit() or c == "+")
        if len(phone.lstrip("+")) < 9:
            raise forms.ValidationError("Give a phone number we can reach you on.")
        return phone

    def clean(self):
        data = super().clean()
        if data.get("website"):
            raise forms.ValidationError("Please try again.")
        return data

    def save(self, ip=None):
        from console.models import Signup
        d = self.cleaned_data
        # an earlier unconfirmed signup for the same address by the same person
        # is replaced by this one
        Signup.objects.using("control").filter(
            code=d["code"], email__iexact=d["email"], status=Signup.EMAIL).delete()
        return Signup.objects.using("control").create(
            church_name=d["church_name"].strip(), code=d["code"],
            field_name=d.get("field_name", ""), location=d.get("location", ""),
            contact_name=d["contact_name"].strip(), email=d["email"], phone=d["phone"],
            plan=d["plan"], terms_version=self.ps.terms_version, accepted_at=timezone.now(),
            ip=ip)
