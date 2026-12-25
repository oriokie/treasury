"""Shared building blocks for the registry versions of the legacy reports.

Everything a migrated report needs more than once lives here, once:

* the report-access permission and small period / drill-down helpers;
* the shared filters — fund, member, development group, year, single date,
  as-at date and the loan filters — each a ``Filter`` factory so every report
  offers the same picker with the same parameter name;
* :class:`MetricTable`, one generic, parameterised section. It reads ONE
  registered metric through the report's ``ReportContext`` and maps the
  metric's result onto columns and rows. Reports describe *which* figures go
  in *which* column; they never compute a figure. A figure that is not yet a
  metric is added to ``core.metrics`` (pointing at the service the legacy
  page uses), never worked out here.
"""
from __future__ import annotations

import calendar
import datetime as dt
from decimal import Decimal

from core import roles
from core.reporting import Column, Filter, Row, SectionData
from core.reporting.components import ComponentSection, component_registry


# ===========================================================================
# Permission + small helpers
# ===========================================================================

def can_view_reports(user):
    """Same gate as ReportAccessMixin on the legacy pages."""
    from core.rights import has_right
    return roles.is_staff_role(user) or has_right(user, "view_reports")


def can_view_audit(user):
    """The audit log: report access plus the 'View the audit log' right."""
    from core.rights import has_right
    return can_view_reports(user) and has_right(user, "view_audit")


def can_view_member_statements(user):
    """One member's giving: report access plus the 'See individual member
    giving statements' right."""
    from core.rights import has_right
    return can_view_reports(user) and has_right(user, "view_member_statements")


def n(v):
    """A missing figure reads as zero."""
    return v if v is not None else Decimal(0)


def year_to_date(today):
    return dt.date(today.year, 1, 1), today


def this_month(today):
    last = calendar.monthrange(today.year, today.month)[1]
    return today.replace(day=1), today.replace(day=last)


def whole_year(today):
    return dt.date(today.year, 1, 1), dt.date(today.year, 12, 31)


def month_to_date(today):
    """The legacy pages' default period (parse_period with no dates): the 1st
    of this month to today."""
    return today.replace(day=1), today


def all_time(today):
    """No period: the report reads the whole history (as at today)."""
    return None, None


def url(name, **query):
    """A drill-down link, or None when the route can't be reversed."""
    from reports.legacy_redirects import report_url
    args = query.pop("_args", None) or []
    try:        # a retired page's name links straight to its registry report
        return report_url(name, *args, **query)
    except Exception:  # noqa: BLE001 — drill-down is best-effort
        return None


def period_query(ctx):
    """?start&end of the context, for drill-down links."""
    q = {}
    if getattr(ctx, "start", None):
        q["start"] = ctx.start.isoformat()
    if getattr(ctx, "end", None):
        q["end"] = ctx.end.isoformat()
    return q


def date_filter_period(name, span=None):
    """A ``Report.resolve_period`` for reports read at one date (a Sabbath, a
    day, a week): ``?<name>=YYYY-MM-DD`` → ``span(date)`` → (start, end)."""
    def resolve(request):
        raw = request.GET.get(name)
        if not raw:
            return None
        try:
            d = dt.date.fromisoformat(raw)
        except ValueError:
            return None
        return span(d) if span else (d, d)
    return resolve


# ===========================================================================
# Shared filters
# ===========================================================================

def _fund_choices():
    from departments.models import Department
    out = []
    for d in Department.objects.select_related("parent").order_by("name"):
        label = f"{d.parent.name} › {d.name}" if d.parent_id else d.name
        out.append((str(d.id), label))
    out.sort(key=lambda x: x[1].lower())
    return out


def _member_choices():
    from members.models import Member
    return [(str(i), name) for i, name in
            Member.objects.order_by("name").values_list("id", "name")]


def _dev_group_choices():
    from departments.models import DevelopmentGroup
    return [(str(g.id), g.label) for g in
            DevelopmentGroup.objects.filter(active=True).order_by("number")]


def _year_choices():
    y = dt.date.today().year
    return [(str(v), str(v)) for v in range(y + 1, y - 7, -1)]


def fund_filter(label="Fund"):
    return Filter("fund", label, kind="choice", choices=_fund_choices)


def member_filter(label="Member"):
    return Filter("member", label, kind="choice", choices=_member_choices)


def dev_group_filter(label="Development group"):
    return Filter("group", label, kind="choice", choices=_dev_group_choices)


def year_filter(label="Year"):
    """?year — the shared period parser reads it as 1 Jan – 31 Dec."""
    return Filter("year", label, kind="choice", choices=_year_choices,
                  sets_period=True)


def date_filter(name="date", label="Date"):
    return Filter(name, label, kind="date")


def as_of_filter(label="As at"):
    return Filter("as_of", label, kind="date")


def _lender_choices():
    from loans.models import Lender
    return [(str(x.id), x.name) for x in Lender.objects.filter(merged_into__isnull=True).order_by("name")]


def _loan_status_choices():
    from loans.models import Loan
    return list(Loan.Status.choices)


def _loan_type_choices():
    from loans.models import Loan
    return list(Loan.LoanType.choices)


def loan_filters():
    return [fund_filter(), Filter("lender", "Lender", kind="choice",
                                  choices=_lender_choices),
            Filter("status", "Status", kind="choice",
                   choices=_loan_status_choices),
            Filter("loan_type", "Loan type", kind="choice",
                   choices=_loan_type_choices)]


def selected(model_path, value):
    """The object a picker filter names, or None."""
    if not value:
        return None
    from django.apps import apps
    model = apps.get_model(model_path)
    try:
        return model.objects.filter(pk=int(value)).first()
    except (TypeError, ValueError):
        return None


def fund_of(filters):
    return selected("departments.Department", filters.get("fund"))


def member_of(filters):
    return selected("members.Member", filters.get("member"))


def group_of(filters):
    return selected("departments.DevelopmentGroup", filters.get("group"))


#: required picker filters that name a record, and how to look each one up
_SELECTIONS = {"fund": fund_of, "member": member_of, "group": group_of}
_SELECTION_LABELS = {"fund": "fund", "member": "member",
                     "group": "development group"}


# ===========================================================================
# MetricTable — the one generic section
# ===========================================================================

def _call(value, *args):
    return value(*args) if callable(value) else value


class MetricTable(ComponentSection):
    """A table (or label/value statement) drawn from one registered metric.

    Parameters
    ----------
    metric : str
        The registered metric to read.
    columns : list[Column] | callable(data, filters) -> list[Column]
    rows : callable(data, filters) -> iterable
        Each item is a ``Row``, or a dict of cells with optional ``_url``,
        ``_emphasis`` and ``_level`` keys. For ``kind="keyvalue"`` each item
        is a ``(label, value[, level])`` tuple.
    total : callable(data, filters) -> dict | None
        The total row's cells.
    args : callable(ctx, filters) -> dict
        Keyword arguments for the metric (a fund, a year, a date…). Period
        metrics receive the report's period automatically.
    requires : tuple[str]
        Filters that must be set for the section to mean anything (e.g. the
        fund of a fund ledger); without them the section asks for them.
    note, title : str | callable(data, filters)
    count_labels : tuple[str]
        For ``kind="keyvalue"``: rows whose figure is a count, not money.
    links : callable(ctx, filters) -> {label: url}
        For ``kind="keyvalue"``: lines whose figure opens the entries behind it.
    """

    def __init__(self, key, title, metric, columns=None, rows=None, total=None,
                 args=None, note="", kind="table", requires=(), layout=None,
                 permission=None, count_labels=(), links=None):
        super().__init__(key=key, title=title if isinstance(title, str) else key,
                         layout=layout, permission=permission)
        self._title = title
        self.metric = metric
        self.declared_metrics = (metric,)
        self._columns = columns or []
        self._rows = rows or (lambda data, f: [])
        self._total = total
        self._args = args
        self._note = note
        self.kind = kind
        self.requires = tuple(requires)
        self.count_labels = tuple(count_labels)
        self._links = links

    def _info(self, text):
        return SectionData(key=self.key, title=self.title, columns=[], rows=[],
                           kind="info", extra={"text": text})

    def render(self, ctx, filters):
        missing = [r for r in self.requires if not filters.get(r)]
        if missing:
            return self._info("Choose a " + " and ".join(
                m.replace("_", " ") for m in missing) + " above to see this report.")
        # a picked fund / group / member that no longer exists (a bookmark to
        # a deleted record) asks again rather than reaching the metric as None
        stale = [r for r in self.requires
                 if r in _SELECTIONS and _SELECTIONS[r](filters) is None]
        if stale:
            return self._info(" and ".join(
                f"That {_SELECTION_LABELS[r]} no longer exists" for r in stale)
                + " — choose one above to see this report.")
        kwargs = self._args(ctx, filters) if self._args else {}
        data = ctx.metric(self.metric, **kwargs)
        title = _call(self._title, data, filters)
        note = _call(self._note, data, filters) or ""
        if self.kind == "keyvalue":
            sd = self.keyvalue(self.key, title, list(self._rows(data, filters)),
                               note=note)
            cols = _call(self._columns, data, filters)
            if cols:                               # name the two columns
                sd.columns = cols
            links = self._links(ctx, filters) if self._links else {}
            for row in sd.rows:
                if row.cells.get("label") in self.count_labels:
                    row.meta["fmt"] = "count"
                if row.url is None and row.cells.get("label") in links:
                    row.url = links[row.cells["label"]]
            return sd
        cols = _call(self._columns, data, filters)
        rows = [self._row(r) for r in self._rows(data, filters)]
        total = None
        if self._total is not None and rows:
            t = self._total(data, filters)
            if t is not None:
                total = t if isinstance(t, Row) else Row(cells=t, emphasis=True)
        return SectionData(key=self.key, title=title, columns=cols, rows=rows,
                           total=total, note=note, kind="table")

    @staticmethod
    def _row(item):
        if isinstance(item, Row):
            return item
        cells = {k: v for k, v in item.items() if not k.startswith("_")}
        level = item.get("_level", "")
        return Row(cells=cells, url=item.get("_url"),
                   emphasis=bool(item.get("_emphasis") or level),
                   meta={"level": level} if level else {})


component_registry.register(
    "metric_table", MetricTable, label="Metric table",
    category="Tables",
    description="A table or statement drawn from one registered metric, with "
                "its columns and rows described by the report.",
    designer_safe=False)


# column shorthands, so reports read as a list of what each column holds
def text(key, label, drilldown=False):
    return Column(key, label, drilldown=drilldown, fmt="text")


def money(key, label, places=2):
    return Column(key, label, numeric=True, places=places)


def count(key, label):
    return Column(key, label, numeric=True, places=0, fmt="count")


def date(key, label):
    return Column(key, label, fmt="date")


def percent(key, label):
    return Column(key, label, numeric=True, places=1, fmt="percent")
