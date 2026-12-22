"""The claimant register (recommendation B2).

Everything here leaves the free-text ``Expense.claimant`` and
``StaffAdvance.staff_name`` exactly as they were typed. A claimant record only
gathers rows whose text matches one of its spellings; creating, merging or
splitting records changes which record a row points at, never the row's text.
"""
from collections import Counter, defaultdict
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Max, Sum

from cashbook.models import (Claimant, ClaimantAlias, Expense, ExpenseRefund,
                             StaffAdvance, relink_names)
from members.models import name_key

ZERO = Decimal("0")
OPEN_ADVANCE = (StaffAdvance.Status.ISSUED, StaffAdvance.Status.PARTLY)


# --- statement -----------------------------------------------------------------

def statement(claimant, start=None, end=None):
    """What the church has paid this claimant, what is still waiting, and any
    advance they have not yet accounted for."""
    exps = Expense.objects.filter(claimant_record=claimant)
    if start:
        exps = exps.filter(date__gte=start)
    if end:
        exps = exps.filter(date__lte=end)

    def total(status):
        return exps.filter(status=status).aggregate(t=Sum("amount"))["t"] or ZERO

    advances = list(StaffAdvance.objects.filter(claimant_record=claimant)
                    .select_related("department").order_by("-date_issued", "-id"))
    open_adv = []
    for a in advances:
        if a.status in OPEN_ADVANCE:
            a.outstanding_amount = a.balance
            open_adv.append(a)
    return {
        "paid": total(Expense.Status.PAID),
        # money they brought back on these claims
        "refunded": (ExpenseRefund.objects.filter(
            expense__in=exps, expense__status__in=[Expense.Status.APPROVED,
                                                   Expense.Status.PAID])
            .aggregate(t=Sum("amount"))["t"] or ZERO),
        "approved": total(Expense.Status.APPROVED),
        "pending": total(Expense.Status.PENDING),
        "rejected_count": exps.filter(status=Expense.Status.REJECTED).count(),
        "count": exps.count(),
        "open_advances": open_adv,
        "advance_outstanding": sum((a.outstanding_amount for a in open_adv), ZERO),
        "advances": advances,
        "expenses": exps.select_related("department").order_by("-date", "-id"),
    }


# --- search --------------------------------------------------------------------

def search(term, limit=8):
    """Claimants whose name or any spelling contains ``term``."""
    term = (term or "").strip()
    if len(term) < 2:
        return []
    ids = set(ClaimantAlias.objects.filter(name__icontains=term)
              .values_list("claimant_id", flat=True))
    qs = (Claimant.objects.filter(active=True)
          .filter(pk__in=ids) | Claimant.objects.filter(active=True, name__icontains=term))
    return list(qs.distinct().order_by("name")[:limit])


# --- suggestions from existing text --------------------------------------------

def suggestions(limit=200):
    """Unlinked claimant texts grouped by name key, largest first.

    Each group lists the spellings seen, how many rows and how much money, and
    any member or supplier with the same key, so a treasurer can confirm a
    record in one click. Nothing is created here."""
    groups = defaultdict(lambda: {"spellings": Counter(), "expenses": 0,
                                  "advances": 0, "total": ZERO, "last": None})
    rows = (Expense.objects.filter(claimant_record__isnull=True).exclude(claimant="")
            .values("claimant").annotate(n=Count("id"), t=Sum("amount"), last=Max("date")))
    for r in rows:
        k = name_key(r["claimant"])
        if not k:
            continue
        g = groups[k]
        g["spellings"][r["claimant"].strip()] += r["n"]
        g["expenses"] += r["n"]
        g["total"] += r["t"] or ZERO
        if r["last"] and (g["last"] is None or r["last"] > g["last"]):
            g["last"] = r["last"]
    adv = (StaffAdvance.objects.filter(claimant_record__isnull=True).exclude(staff_name="")
           .values("staff_name").annotate(n=Count("id")))
    for r in adv:
        k = name_key(r["staff_name"])
        if not k:
            continue
        g = groups[k]
        g["spellings"][r["staff_name"].strip()] += r["n"]
        g["advances"] += r["n"]

    # a key that already belongs to a claimant would have been linked; skip
    # any left over (e.g. rows saved by queryset update elsewhere) and offer
    # to link them instead
    owned = dict(ClaimantAlias.objects.filter(name_key__in=list(groups))
                 .values_list("name_key", "claimant_id"))
    from members.models import Member
    from vendors.models import Vendor
    members = defaultdict(list)
    for m in Member.objects.filter(name_key__in=list(groups)).only("id", "name", "name_key"):
        members[m.name_key].append(m)
    vendors = defaultdict(list)
    for v in Vendor.objects.filter(name_key__in=list(groups)).only("id", "name", "name_key"):
        vendors[v.name_key].append(v)

    out = []
    for k, g in groups.items():
        name = g["spellings"].most_common(1)[0][0]
        m, v = members.get(k, []), vendors.get(k, [])
        out.append({
            "key": k, "name": name,
            "spellings": [s for s, _ in g["spellings"].most_common()],
            "expenses": g["expenses"], "advances": g["advances"],
            "total": g["total"], "last": g["last"],
            "member": m[0] if len(m) == 1 else None,
            "vendor": v[0] if len(v) == 1 else None,
            "kind": (Claimant.Kind.MEMBER if len(m) == 1 else
                     Claimant.Kind.SUPPLIER if len(v) == 1 else
                     Claimant.Kind.STAFF if g["advances"] else Claimant.Kind.OTHER),
            "owner_id": owned.get(k),
        })
    out.sort(key=lambda g: (-(g["expenses"] + g["advances"]), -g["total"], g["name"]))
    return out[:limit]


# --- changes -------------------------------------------------------------------

class ClaimantError(ValueError):
    pass


def _spelling_free(raw, claimant=None):
    k = name_key(raw)
    if not k:
        raise ClaimantError("A name needs at least one letter.")
    owner = ClaimantAlias.objects.filter(name_key=k).select_related("claimant").first()
    if owner and (claimant is None or owner.claimant_id != claimant.pk):
        raise ClaimantError(f"“{raw}” already belongs to {owner.claimant.name}. "
                            f"Merge the two records instead.")
    return k


@transaction.atomic
def create(name, *, kind=Claimant.Kind.OTHER, member=None, vendor=None, phone="",
           note="", user=None, extra_spellings=()):
    """A new claimant. Every existing row whose text matches the name (or one
    of ``extra_spellings``) is linked to it. Returns (claimant, linked)."""
    name = " ".join((name or "").split())[:120]
    _spelling_free(name)
    for s in extra_spellings:
        if name_key(s) != name_key(name):
            _spelling_free(s)
    c = Claimant.objects.create(name=name, kind=kind, member=member, vendor=vendor,
                                phone=phone[:20], note=note[:200], created_by=user)
    for s in extra_spellings:
        s = " ".join(s.split())[:120]
        if s and not ClaimantAlias.objects.filter(name_key=name_key(s)).exists():
            ClaimantAlias.objects.create(claimant=c, name=s)
    return c, sum(c.relink())


@transaction.atomic
def update(claimant, *, name, kind, member=None, vendor=None, phone="", note="",
           active=True):
    """Edit a claimant. A new name becomes another spelling; the old one stays,
    so rows typed with it remain linked."""
    name = " ".join((name or "").split())[:120]
    _spelling_free(name, claimant)
    claimant.name, claimant.kind = name, kind
    claimant.member, claimant.vendor = member, vendor
    claimant.phone, claimant.note, claimant.active = phone[:20], note[:200], active
    claimant.save()  # adds the new name as a spelling if it is new
    return sum(claimant.relink())


@transaction.atomic
def add_spelling(claimant, raw):
    """Link another spelling (e.g. 'Jon Motari') to this claimant."""
    raw = " ".join((raw or "").split())[:120]
    k = _spelling_free(raw, claimant)
    if not ClaimantAlias.objects.filter(name_key=k).exists():
        ClaimantAlias.objects.create(claimant=claimant, name=raw)
    return sum(relink_names({k}))


@transaction.atomic
def merge(source, target):
    """Fold ``source`` into ``target``: its spellings move across and its rows
    follow. ``source`` is kept, inactive, with ``merged_into`` set, and each
    moved spelling remembers where it came from, so ``unmerge`` can put
    everything back."""
    if source.pk == target.pk:
        raise ClaimantError("Pick a different record to merge into.")
    if target.merged_into_id:
        raise ClaimantError(f"{target.name} was itself merged into another record.")
    if source.merged_into_id:
        raise ClaimantError(f"{source.name} is already merged into another record.")
    keys = set(source.aliases.values_list("name_key", flat=True))
    for alias in source.aliases.all():
        alias.claimant = target
        if not alias.merged_from_id:
            alias.merged_from = source
        alias.save()
    Claimant.objects.filter(merged_into=source).update(merged_into=target)
    copied = {}
    if not target.member_id and source.member_id:
        target.member_id = copied["member_id"] = source.member_id
    if not target.vendor_id and source.vendor_id:
        target.vendor_id = copied["vendor_id"] = source.vendor_id
    if not target.phone and source.phone:
        target.phone = copied["phone"] = source.phone
    target.save()
    source.active = False
    source.merged_into = target
    source.merge_copied = copied
    source.save()
    return sum(relink_names(keys))


@transaction.atomic
def unmerge(source):
    """Undo ``merge``: the spellings that came from ``source`` go back to it,
    it becomes active again, and its rows follow."""
    target = source.merged_into
    if target is None:
        raise ClaimantError(f"{source.name} is not merged into anything.")
    moved = list(ClaimantAlias.objects.filter(merged_from=source))
    for alias in moved:
        alias.claimant = source
        alias.merged_from = None
        alias.save()
    # Take back what the merge copied onto the other record, unless someone
    # has since changed that field there by hand.
    changed = False
    for field, value in (source.merge_copied or {}).items():
        if field in ("member_id", "vendor_id", "phone") and getattr(target, field) == value:
            setattr(target, field, "" if field == "phone" else None)
            changed = True
    if changed:
        target.save()
    source.merged_into = None
    source.merge_copied = {}
    source.active = True
    source.save()
    return sum(relink_names({a.name_key for a in moved}))


@transaction.atomic
def split_off(alias):
    """Move one spelling that was linked by mistake to a new record of its
    own. Its rows follow. Returns the new claimant."""
    current = alias.claimant
    if name_key(current.name) == alias.name_key:
        raise ClaimantError("This spelling is the record's name. Rename the record "
                            "first if it is the one that is wrong.")
    # Claimant.save() only adds its name as a spelling when no record owns it;
    # this one is still owned by `current` until the alias moves below.
    home = Claimant.objects.create(name=alias.name, kind=current.kind)
    alias.claimant = home
    alias.merged_from = None
    alias.save()
    relink_names({alias.name_key})
    return home
