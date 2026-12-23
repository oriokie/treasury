"""Which report groups a person may open: the "Report access" part of a
permission profile.

A profile that grants *View reports* can name the groups of the reports menu
(Treasurer's cycle, Giving & offerings, Loans …) its people may open. Someone
whose report-granting profiles all leave the choice at "every group" — or who
has no profile at all — sees exactly what they saw before this existed. So the
setting only ever narrows access, and only once a treasurer chooses to.

How a person's scope is worked out (`user_scope`):
  * superuser                          -> every group (None).
  * no profile grants View reports     -> no narrowing (None): their role and
                                          rights decide, as they always have.
  * any such profile allows every group -> every group (None).
  * otherwise                          -> the union of the groups those
                                          profiles name.

The scope is enforced in one place for registry reports (a check registered
on the report engine, so the page, every export, the library and the menu
agree) and in `ReportScopeMiddleware` for the few hand-built report pages the
menu lists. Workflow and tool pages (remittance batches, the payment register,
the designer…) are not reports and stay governed by their own rights.
"""
from . import catalogue

#: groups of the menu a profile can choose from. "Report tools" is left out:
#: its pages are tools, each with its own rights, not reports.
CHOOSABLE = tuple(g for g in catalogue.GROUPS if g.key != "tools")
CHOOSABLE_KEYS = tuple(g.key for g in CHOOSABLE)
GROUP_TITLES = {g.key: g.title for g in catalogue.GROUPS}

#: registry reports not on the menu belong to the group of the page they twin
UNLISTED_GROUP = {
    "budget_document_v2": "budget",
    "budget_review_v2": "budget",
    "trial_balance_v2": "ledger",
}

#: anything else is placed by its registry category
CATEGORY_GROUP = {
    "Assets": "oversight",
    "Audit": "oversight",
    "Control": "oversight",
    "Benevolent": "benevolent",
    "Board": "statements",
    "Budget": "budget",
    "Cash & bank": "cash",
    "Collections": "giving",
    "Expenses": "cash",
    "Financial statements": "statements",
    "Statements": "statements",
    "Funds": "cash",
    "Loans": "loans",
    "Members": "giving",
    "Overview": "cycle",
    "Trust": "trust",
}

#: kinds of menu item the scope applies to
SCOPED_KINDS = ("report", "document")


def _engine_groups():
    out = {}
    for g in catalogue.GROUPS:
        for i in g.items:
            if i.engine:
                out.setdefault(i.engine, g.key)
    return out


def _url_groups():
    out = {}
    for g in catalogue.GROUPS:
        if g.key not in CHOOSABLE_KEYS:
            continue
        for i in g.items:
            if i.url and i.kind in SCOPED_KINDS:
                out.setdefault(i.url, g.key)
    return out


ENGINE_GROUP = _engine_groups()
URL_GROUP = _url_groups()


def group_of_report(report):
    """The menu group a registry report belongs to, or None (a designed
    report, or one in no known category)."""
    key = report.key
    if key in ENGINE_GROUP:
        return ENGINE_GROUP[key]
    if key in UNLISTED_GROUP:
        return UNLISTED_GROUP[key]
    return CATEGORY_GROUP.get(report.category)


def clean_groups(values):
    """Keep only known, choosable group keys, in menu order."""
    chosen = set(values or [])
    return [k for k in CHOOSABLE_KEYS if k in chosen]


def scope_of_profiles(profiles):
    """The scope a set of profiles gives (see the module docstring)."""
    granting = [p for p in profiles if "view_reports" in (p.rights or [])]
    if not granting:
        return None
    scope = set()
    for p in granting:
        if p.report_groups is None:
            return None
        scope |= set(p.report_groups)
    return frozenset(scope)


def user_scope(user):
    """None for no narrowing, else the frozenset of group keys the user may
    open. Memoised on the user like core.rights.user_rights, and keyed to the
    same profile generation counter, so an edited profile is seen at once."""
    from core import rights
    if user is None or not getattr(user, "is_authenticated", False):
        return frozenset()
    if user.is_superuser:
        return None
    stamp = rights._PROFILES_GENERATION
    cached = getattr(user, "_treasury_report_scope", None)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    try:
        profiles = list(user.profiles.all())
    except Exception:  # noqa: BLE001 — an unsaved or odd user object
        profiles = []
    scope = scope_of_profiles(profiles)
    try:
        user._treasury_report_scope = (stamp, scope)
    except AttributeError:
        pass
    return scope


def group_allowed(user, group_key):
    scope = user_scope(user)
    return scope is None or group_key in scope


def report_allowed(report, user):
    """Engine access check: a report outside the user's chosen groups is
    refused. A report in no group (e.g. a designed report) is open only to
    someone whose report access is not narrowed."""
    scope = user_scope(user)
    if scope is None:
        return True
    group = group_of_report(report)
    return group is not None and group in scope


def url_allowed(user, url_name):
    group = URL_GROUP.get(url_name)
    return group is None or group_allowed(user, group)


def item_allowed(item, group_key, user):
    """A menu item: reports and documents follow the scope; workflows and
    tools do not (they are governed by their own rights)."""
    if item.kind not in SCOPED_KINDS:
        return True
    if item.engine:
        from core.reporting import registry
        report = registry.get(item.engine)
        if report is not None:
            return report_allowed(report, user)
    return group_allowed(user, group_key)


# ------------------------------------------------------- profile previews ---

def probe_user(rights_held, role_names=(), scope=None):
    """An unsaved stand-in for "someone holding exactly these rights, these
    roles and this report scope", so a profile can be previewed with the very
    checks the reports use rather than a second copy of them. Its memos are
    primed, so no check reaches the database for it."""
    from django.contrib.auth.models import User
    from core import rights, roles
    u = User(username="__preview__", is_superuser=False, is_active=True)
    u._treasury_roles = (roles._GROUPS_GENERATION, set(role_names))
    from core.modules import visible_rights
    held = frozenset(visible_rights(rights_held))   # may create the settings row
    u._treasury_rights = (rights.memo_stamp(), held)
    u._treasury_report_scope = (rights._PROFILES_GENERATION, scope)
    return u


def menu_for(user):
    """{group_key: [item, ...]} of the menu reports and documents this user
    can open (workflows and tools left out: they are not reports)."""
    out = {}
    try:
        groups = catalogue.for_user(user)
    except Exception:  # noqa: BLE001 — a preview must never break the page
        return out
    for g in groups:
        items = [i for i in g["items"] if i.kind in SCOPED_KINDS]
        if items:
            out[g["group"].key] = items
    return out


def report_totals():
    """{group_key: number of reports and documents in it} over the menu."""
    return {g.key: sum(i.kind in SCOPED_KINDS and bool(i.href) for i in g.items)
            for g in CHOOSABLE}


def profile_preview(profile_rights, report_groups):
    """What a holder of a profile with these rights and this report choice
    can open, assuming no office role (an office role also opens general
    reports by itself). Returns per-group rows for the editor and matrix."""
    rights_held = set(profile_rights or [])
    scope = (None if "view_reports" not in rights_held or report_groups is None
             else frozenset(report_groups))
    menu = menu_for(probe_user(rights_held, (), scope))
    totals = report_totals()
    return [{"key": g.key, "title": g.title, "icon": g.icon,
             "open": menu.get(g.key, []), "n": len(menu.get(g.key, [])),
             "of": totals[g.key]} for g in CHOOSABLE]


def role_preview(role, role_rights):
    menu = menu_for(probe_user(role_rights, (role,), None))
    totals = report_totals()
    return [{"key": g.key, "n": len(menu.get(g.key, [])), "of": totals[g.key]}
            for g in CHOOSABLE]


def group_needs():
    """{group_key: [right label, ...]} the rights a group's reports need
    beyond View reports, for the editor's hints."""
    from core.rights import RIGHT_LABELS
    out = {}
    for g in CHOOSABLE:
        keys = [n[6:] for n in g.need if n.startswith("right:")]
        out[g.key] = [{"key": k, "label": RIGHT_LABELS.get(k, k)} for k in keys]
    return out
