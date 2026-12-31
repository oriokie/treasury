"""Small shared parsers for optional identifiers in welfare filters."""


def positive_id(value, *, limit=2**63 - 1):
    """Return a valid database key, or None. Never cast unbounded input."""
    raw = str(value or "")
    if raw.isascii() and raw.isdecimal() and len(raw) <= 19:
        parsed = int(raw)
        if 0 < parsed <= limit:
            return parsed
    return None


def contribution_selection(rows, params, *, office=False):
    """Apply the same contribution filters to the list, totals and download.

    The caller supplies the already scoped queryset. Invalid keys must never
    silently broaden a download to cover every scheme or every year.
    """
    from django.db.models import Q
    from .models import BenevolentContribution

    scheme = params.get("scheme", "")
    kind = params.get("kind", "")
    q = params.get("q", "").strip()[:100]
    if scheme:
        rows = rows.filter(scheme_id=positive_id(scheme) or 0)
    if kind:
        rows = rows.filter(kind=kind) if kind in BenevolentContribution.Kind.values else rows.none()
    if q:
        search = (Q(transaction__reference__icontains=q) | Q(period_label__icontains=q)
                  | Q(case__number__icontains=q))
        if office:
            search |= Q(membership__member__name__icontains=q) | Q(membership__number__icontains=q)
        rows = rows.filter(search)
    context = {"scheme_id": scheme, "kind": kind, "q": q,
               "kinds": BenevolentContribution.Kind.choices}
    if not office:
        raw = params.get("year", "")
        year = positive_id(raw, limit=9999)
        if raw:
            rows = rows.filter(transaction__date__year=year) if year else rows.none()
        context["year"] = year
    return rows, context
