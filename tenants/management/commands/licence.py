"""Licences, plans and their timings (SaaS plan, phase 4). Platform staff
only: a church's own users never run this.

    manage.py licence show kws
    manage.py licence history kws
    manage.py licence plans
    manage.py licence plan standard --monthly-price 2500 --annual-price 25000
    manage.py licence settings --grace-days 14 --readonly-days 90 \\
        --support-contact "billing@example.org, 0700 000000"

    manage.py licence trial grace-sda standard --reason "Signed up"
    manage.py licence set-plan grace-sda complete --term annual --reason "Upgrade"
    manage.py licence renew grace-sda --term annual --reason "Paid INV-0042"
    manage.py licence extend grace-sda --until 2027-02-15 --reason "Board meets 10 Feb"
    manage.py licence modules grace-sda --add loans --remove assets --reason "..."
    manage.py licence update grace-sda --staff-limit 8 --reason "..."
    manage.py licence unlimited kws --reason "Founding church"

    manage.py licence keygen --out /root/treasury-licence-key
    manage.py licence file grace-sda --key /root/treasury-licence-key/private.pem \\
        --out grace-sda.licence
    manage.py licence verify grace-sda.licence --public-key public.pem

Every change to a church's licence needs --reason and is kept forever.
"""
import datetime as dt
import getpass
import os
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError

from tenants import licensing, lookup
from tenants.models import Licence, LicenceSettings, Plan


def _date(value):
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise CommandError(f"'{value}' is not a date (YYYY-MM-DD).") from exc


def _money(value):
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise CommandError(f"'{value}' is not an amount.") from exc


def _limit(value):
    if value is None:
        return None
    if value.lower() in ("none", "no", "unlimited", ""):
        return ""
    if not value.isdigit():
        raise CommandError(f"'{value}' is not a whole number or 'none'.")
    return int(value)


def _module_keys(text):
    from core.modules import BY_KEY, CORE
    keys = [k.strip() for k in (text or "").split(",") if k.strip()]
    bad = [k for k in keys if k not in BY_KEY or k == CORE]
    if bad:
        raise CommandError(f"Unknown module(s): {', '.join(bad)}. Known: "
                           + ", ".join(k for k in BY_KEY if k != CORE))
    return keys


class Command(BaseCommand):
    help = "Show and change church licences, plans and licence timings."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)

        def church_cmd(name, help_text, reason=True):
            p = sub.add_parser(name, help=help_text)
            p.add_argument("code")
            if reason:
                p.add_argument("--reason", required=True)
                p.add_argument("--by", default="")
            return p

        church_cmd("show", "Show a church's licence and state.", reason=False)
        church_cmd("history", "Every change to a church's licence.", reason=False)
        sub.add_parser("plans", help="List the plans.")

        p = sub.add_parser("plan", help="Change a plan's contents or prices.")
        p.add_argument("plan_code")
        p.add_argument("--name")
        p.add_argument("--modules", help="Comma-separated module keys (Core is always in).")
        p.add_argument("--monthly-price")
        p.add_argument("--annual-price")
        p.add_argument("--currency")
        p.add_argument("--staff-limit", help="A number, or 'none'.")
        p.add_argument("--member-limit", help="A number, or 'none'.")
        p.add_argument("--training", choices=("yes", "no"))
        p.add_argument("--create", action="store_true", help="Create the plan.")

        p = sub.add_parser("settings", help="Licence timings and the renewal contact.")
        for flag in ("--trial-days", "--expiring-days", "--grace-days",
                     "--readonly-days", "--archive-days"):
            p.add_argument(flag, type=int)
        p.add_argument("--currency")
        p.add_argument("--support-contact")

        p = church_cmd("trial", "Start a trial of a plan.")
        p.add_argument("plan_code")
        p = church_cmd("set-plan", "Move a church to another plan.")
        p.add_argument("plan_code")
        p.add_argument("--term", choices=("monthly", "annual", "open"))
        p.add_argument("--price")
        p = church_cmd("renew", "Add one paid term.")
        p.add_argument("--term", choices=("monthly", "annual"))
        p = church_cmd("extend", "Extend by hand; renewal still counts from the paid end.")
        p.add_argument("--until", required=True)
        p = church_cmd("modules", "Add or remove single modules.")
        p.add_argument("--add", default="")
        p.add_argument("--remove", default="")
        p.add_argument("--at-renewal", action="store_true",
                       help="Remove at the next renewal rather than now.")
        p.add_argument("--invoice", action="store_true",
                       help="Invoice what is added for the rest of the term.")
        p = church_cmd("update", "Change limits, price, dates or timings for one church.")
        p.add_argument("--staff-limit")
        p.add_argument("--member-limit")
        p.add_argument("--price")
        p.add_argument("--term", choices=("monthly", "annual", "trial", "open"))
        p.add_argument("--starts")
        p.add_argument("--ends", help="A date, or 'none' for no end date.")
        p.add_argument("--grace-days", help="A number, or 'default'.")
        p.add_argument("--readonly-days", help="A number, or 'default'.")
        p.add_argument("--training", choices=("yes", "no"))
        church_cmd("unlimited", "Every module, no end date, no limits.")

        p = sub.add_parser("keygen", help="Make the platform's licence signing key.")
        p.add_argument("--out", required=True, help="A new folder for the two key files.")
        p = church_cmd("file", "Write a signed licence file for a church's own server.",
                       reason=False)
        p.add_argument("--key", required=True, help="The platform's private.pem")
        p.add_argument("--out", required=True)
        p = sub.add_parser("verify", help="Check a licence file's signature.")
        p.add_argument("path")
        p.add_argument("--public-key", default="")

    # -- helpers ------------------------------------------------------------

    def _church(self, code):
        church = lookup.church_by_code(code)
        if church is None:
            raise CommandError(f"No church with code '{code}'.")
        return church

    def _licence(self, code):
        return licensing.ensure_licence(self._church(code), by="licence command")

    def _plan(self, code):
        plan = Plan.objects.using("control").filter(code=code).first()
        if plan is None:
            raise CommandError(f"No plan '{code}'. Plans: " + ", ".join(
                Plan.objects.using("control").values_list("code", flat=True)))
        return plan

    def _by(self, o):
        return o.get("by") or os.environ.get("SUDO_USER") or getpass.getuser() or "platform"

    def _show(self, church):
        info = licensing.for_church(church)
        state = info.state()
        w = self.stdout.write
        w(f"{church.name} ({church.code})")
        if info.unlimited:
            w("  No licence row: every module, no end date.")
            return
        w(f"  Plan: {info.plan_name}, {info.term}")
        w(f"  State: {licensing.STATE_LABELS[state]}")
        if info.starts_on:
            w(f"  Term: {info.starts_on} to {info.ends_on}"
              + (f", extended to {info.extended_until}" if info.extended_until else ""))
        else:
            w(f"  Ends: {info.end or 'no end date'}")
        for label, day in info.milestones().items():
            w(f"  {label.replace('_', ' ')}: {day}")
        w(f"  Modules: {', '.join(sorted(info.modules)) or 'Core only'}")
        if info.readonly_modules:
            w(f"  Read-only (left the licence): {', '.join(sorted(info.readonly_modules))}")
        lic = Licence.objects.using("control").filter(church=church).first()
        if lic is not None and lic.remove_at_renewal:
            w(f"  Leaving at renewal: {', '.join(lic.remove_at_renewal)}")
        w(f"  Office users limit: {info.staff_user_limit if info.staff_user_limit is not None else 'none'}")
        w(f"  Member limit: {info.member_limit if info.member_limit is not None else 'none'}")
        w(f"  Price: {info.currency} {info.price}")
        w(f"  Training copy: {'included' if info.includes_training else 'not included'}")
        w(f"  Grace {info.grace_days} days, read-only until day {info.readonly_until_day}")

    # -- actions ------------------------------------------------------------

    def handle(self, *args, **o):
        action = o["action"].replace("-", "_")
        getattr(self, f"do_{action}")(o)
        licensing.clear()

    def do_show(self, o):
        self._show(self._church(o["code"]))

    def do_history(self, o):
        lic = Licence.objects.using("control").filter(church=self._church(o["code"])).first()
        if lic is None:
            self.stdout.write("No licence row.")
            return
        for ch in lic.changes.all():
            self.stdout.write(f"{ch.at:%Y-%m-%d %H:%M} {ch.action:<10} {ch.by}: {ch.reason}")

    def do_plans(self, o):
        for p in Plan.objects.using("control").all():
            self.stdout.write(
                f"{p.code:<10} {p.name:<12} {p.currency} {p.monthly_price}/month, "
                f"{p.annual_price}/year; staff {p.staff_user_limit or 'no limit'}, "
                f"members {p.member_limit or 'no limit'}, training "
                f"{'yes' if p.includes_training else 'no'}; modules: "
                f"{', '.join(p.modules) or 'Core only'}{'' if p.active else ' (retired)'}")

    def do_plan(self, o):
        if o["create"]:
            plan = Plan(code=o["plan_code"], name=o["name"] or o["plan_code"].title())
        else:
            plan = self._plan(o["plan_code"])
        if o["name"]:
            plan.name = o["name"]
        if o["modules"] is not None:
            plan.modules = _module_keys(o["modules"])
        if o["monthly_price"] is not None:
            plan.monthly_price = _money(o["monthly_price"])
        if o["annual_price"] is not None:
            plan.annual_price = _money(o["annual_price"])
        if o["currency"]:
            plan.currency = o["currency"].upper()
        for flag, field in (("staff_limit", "staff_user_limit"),
                            ("member_limit", "member_limit")):
            value = _limit(o[flag])
            if value is not None:
                setattr(plan, field, None if value == "" else value)
        if o["training"]:
            plan.includes_training = o["training"] == "yes"
        plan.full_clean()
        plan.save(using="control")
        self.stdout.write(f"Saved plan {plan.code}. Licences already on it keep their "
                          f"own modules, limits and price until moved with set-plan.")

    def do_settings(self, o):
        s = LicenceSettings.get()
        for flag, field in (("trial_days", "trial_days"), ("expiring_days", "expiring_days"),
                            ("grace_days", "grace_days"),
                            ("readonly_days", "readonly_until_day"),
                            ("archive_days", "archive_after_days")):
            if o[flag] is not None:
                setattr(s, field, o[flag])
        if s.readonly_until_day < s.grace_days:
            raise CommandError("Read-only must last until at least the end of the grace period.")
        if o["currency"]:
            s.currency = o["currency"].upper()
        if o["support_contact"] is not None:
            s.support_contact = o["support_contact"]
        s.save(using="control")
        self.stdout.write(
            f"Trial {s.trial_days} days; warned {s.expiring_days} days before the end; "
            f"grace {s.grace_days} days; read-only until day {s.readonly_until_day}; "
            f"archive due {s.archive_after_days} days after that; {s.currency}; "
            f"contact: {s.support_contact or '(none)'}")

    def do_trial(self, o):
        church = self._church(o["code"])
        licensing.start_trial(church, self._plan(o["plan_code"]), self._by(o), o["reason"])
        licensing.clear()
        self._show(church)

    def do_set_plan(self, o):
        lic = self._licence(o["code"])
        price = _money(o["price"]) if o["price"] else None
        licensing.change_plan(lic, self._plan(o["plan_code"]), self._by(o), o["reason"],
                              term=o["term"], price=price)
        licensing.clear()
        self._show(lic.church)

    def do_renew(self, o):
        lic = self._licence(o["code"])
        try:
            licensing.renew(lic, self._by(o), o["reason"], term=o["term"])
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        licensing.clear()
        self._show(lic.church)

    def do_extend(self, o):
        lic = self._licence(o["code"])
        until = _date(o["until"])
        if lic.ends_on is None:
            raise CommandError("This licence has no end date to extend.")
        licensing.extend(lic, until, self._by(o), o["reason"])
        licensing.clear()
        self._show(lic.church)

    def do_modules(self, o):
        lic = self._licence(o["code"])
        added = [k for k in _module_keys(o["add"]) if k not in (lic.modules or ())]
        licensing.set_modules(lic, add=_module_keys(o["add"]), remove=_module_keys(o["remove"]),
                              by=self._by(o), reason=o["reason"], at_renewal=o["at_renewal"])
        if o["invoice"] and added:
            from billing.services import invoices
            inv = invoices.raise_change(lic, modules=added, by=self._by(o), reason=o["reason"])
            self.stdout.write(f"Invoiced: {inv.number} for {inv.currency} {inv.total}"
                              if inv else "Nothing to invoice (no price or no current term).")
        licensing.clear()
        self._show(lic.church)

    def do_update(self, o):
        lic = self._licence(o["code"])
        fields = {}
        for flag, field in (("staff_limit", "staff_user_limit"),
                            ("member_limit", "member_limit")):
            value = _limit(o[flag])
            if value is not None:
                fields[field] = None if value == "" else value
        if o["price"] is not None:
            fields["price"] = _money(o["price"])
        if o["term"]:
            fields["term"] = o["term"]
        if o["starts"]:
            fields["starts_on"] = _date(o["starts"])
        if o["ends"]:
            fields["ends_on"] = None if o["ends"].lower() == "none" else _date(o["ends"])
        for flag, field in (("grace_days", "grace_days"),
                            ("readonly_days", "readonly_until_day")):
            if o[flag]:
                fields[field] = None if o[flag] == "default" else int(o[flag])
        if o["training"]:
            fields["includes_training"] = o["training"] == "yes"
        if not fields:
            raise CommandError("Nothing to change.")
        licensing.update(lic, self._by(o), o["reason"], **fields)
        licensing.clear()
        self._show(lic.church)

    def do_unlimited(self, o):
        lic = self._licence(o["code"])
        licensing.make_unlimited(lic, self._by(o), o["reason"])
        licensing.clear()
        self._show(lic.church)

    def do_keygen(self, o):
        out = o["out"]
        if os.path.exists(os.path.join(out, "private.pem")):
            raise CommandError(f"{out} already holds a key; it is never overwritten.")
        os.makedirs(out, mode=0o700, exist_ok=True)
        private, public = licensing.generate_keypair()
        path = os.path.join(out, "private.pem")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(private)
        with open(os.path.join(out, "public.pem"), "wb") as fh:
            fh.write(public)
        self.stdout.write(f"Wrote {path} (keep it secret and backed up) and "
                          f"{os.path.join(out, 'public.pem')} (goes into every "
                          f"self-hosted install as TREASURY_LICENCE_PUBLIC_KEY).")

    def do_file(self, o):
        church = self._church(o["code"])
        lic = Licence.objects.using("control").filter(church=church).first()
        if lic is None:
            raise CommandError("This church has no licence row to put in a file.")
        with open(o["key"], "rb") as fh:
            key = fh.read()
        text = licensing.sign(licensing.licence_payload(lic), key)
        with open(o["out"], "w", encoding="utf-8") as fh:
            fh.write(text)
        self.stdout.write(f"Wrote {o['out']}. On the church's server set "
                          f"TREASURY_LICENCE_FILE to its path.")

    def do_verify(self, o):
        pem = None
        if o["public_key"]:
            with open(o["public_key"], "rb") as fh:
                pem = fh.read()
        with open(o["path"], encoding="utf-8") as fh:
            text = fh.read()
        try:
            payload = licensing.verify(text, pem)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        info = licensing.info_from_payload(payload)
        self.stdout.write(f"Signature good: {payload.get('church_name')} "
                          f"({payload.get('church_code')}), {info.plan_name}, ends "
                          f"{info.end or 'never'}, now {licensing.STATE_LABELS[info.state()]}.")
