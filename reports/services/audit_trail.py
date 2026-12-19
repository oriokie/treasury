"""The audit trail: change history of the audited models, made traceable
(reference, amount, link per row). Shared by the legacy audit page
(/reports/audit/) and the report registry (``audit_log_v2``); moved here
verbatim from AuditLogView._collect and _audit_trace."""


def audit_models():
    from giving.models import Transaction as T, AllocationRule as AR
    from cashbook.models import Expense as X
    from members.models import Member as M
    from envelopes.models import EnvelopeBatch as EB
    candidates = {"Transaction": T, "Expense": X, "Member": M,
                 "Allocation rule": AR, "Envelope batch": EB}
    return {n: m for n, m in candidates.items() if hasattr(m, "history")}



def _audit_trace(name, h):
    """The reference and money that make a history row traceable.

    An audit line saying "Transaction changed by tabitha" is only useful if you
    can then find the transaction. The detail column held `str(instance)`, which
    for a bank receipt is a payer's name and little else, so an auditor holding
    an M-Pesa code, a voucher number or an expense id had nothing to match on and
    no way to search for it.

    Read straight off the historical row's own columns rather than from
    `h.instance`. Building the instance to read one field is what made this view
    issue a query per row before (see the note in `_collect`), and the columns
    are right there.

    Returns (reference, amount, url) — any of which may be empty for a model
    that has no such thing.
    """
    ref, amount, url = "", None, ""
    pk = getattr(h, "id", None)
    amount = getattr(h, "amount", None)

    if name == "Transaction":
        # The bank receipt is what a member quotes when they ring up about a
        # payment ("UER2Q5NF2W"), so it comes first; core_ref is the bank's own
        # unique id, and `reference` the paybill narration.
        for field in ("bank_receipt", "core_ref", "reference"):
            value = (getattr(h, field, "") or "").strip()
            if value:
                ref = value
                break
    elif name == "Expense":
        voucher = (getattr(h, "voucher_no", "") or "").strip()
        ref = f"Voucher {voucher}" if voucher else ""
        if pk:
            from django.urls import reverse
            url = reverse("expense_detail", args=[pk])
    elif name == "Member":
        ref = (getattr(h, "phone", "") or "").strip()
        if pk:
            from django.urls import reverse
            url = reverse("member_detail", args=[pk])
    elif name == "Envelope batch":
        if pk:
            from django.urls import reverse
            url = reverse("envelope_batch_detail", args=[pk])
    elif name == "Allocation rule":
        ref = (getattr(h, "reference", "") or "").strip()
    return ref, amount, url


def audit_trail(start=None, end=None, model="", user="", change_type="",
                q="", cap=1500):
    """History rows of the audited models, newest first, filtered by date,
    record type, user, change type (+ ~ -) and a search term matched against
    the detail, user, type, reference, id and amount. Returns the records and
    every user name seen in the history (for the filter list)."""
    models = audit_models()
    model_f, user_f, type_f = model or "", user or "", change_type or ""
    q = (q or "").strip().lower()

    records, users = [], set()
    # Department/SplitFund names for AllocationRule, prefetched once: its
    # __str__() touches self.split_fund or self.department, and
    # h.instance (a full model reconstructed from the historical row) has
    # no select_related — calling str() on it for every historical
    # AllocationRule row triggered a fresh FK query each time (up to
    # ~1500 extra queries for a church with a large rule history).
    from departments.models import Department
    from giving.models import SplitFund
    dept_names = dict(Department.objects.values_list("id", "name"))
    split_names = dict(SplitFund.objects.values_list("id", "name"))

    for name, model in models.items():
        hq = model.history.all().select_related("history_user")
        if start:
            hq = hq.filter(history_date__date__gte=start)
        if end:
            hq = hq.filter(history_date__date__lte=end)
        if user_f:
            hq = hq.filter(history_user__username=user_f)
        if type_f in ("+", "~", "-"):
            hq = hq.filter(history_type=type_f)
        # collect the user list for the filter dropdown (cheap, distinct)
        for u in (model.history.exclude(history_user__isnull=True)
                  .values_list("history_user__username", flat=True).distinct()[:200]):
            users.add(u)
        if model_f and model_f != name:
            continue
        for h in hq.order_by("-history_date")[:cap]:
            try:
                if name == "Allocation rule":
                    # build the display string from the historical row's
                    # own FK id columns + the prefetched name maps,
                    # instead of str(h.instance) (see note above)
                    target = (split_names.get(h.split_fund_id)
                              or dept_names.get(h.department_id) or "—")
                    obj = f"{h.reference} -> {target}"
                else:
                    obj = str(h.instance)
            except Exception:
                from core.utils import log_exception as _lx; _lx('reports/views.py')
                obj = f"{name} #{h.id}"
            uname = getattr(h.history_user, "username", "") or "system"
            ref, amount, url = _audit_trace(name, h)
            pk = getattr(h, "id", None)
            # The searchable text now carries the record id and its
            # reference, so pasting an M-Pesa code or an expense number into
            # the search box finds the history for that record — which is
            # how somebody actually arrives at this page.
            haystack = " ".join(str(x) for x in
                                (obj, uname, name, ref, pk, amount) if x)
            if q and q not in haystack.lower():
                continue
            records.append({
                "model": name, "when": h.history_date, "user": uname,
                "type": h.get_history_type_display(), "obj": obj,
                "pk": pk, "ref": ref, "amount": amount, "url": url})
    records.sort(key=lambda r: r["when"], reverse=True)
    return {"records": records, "users": sorted(users)}

