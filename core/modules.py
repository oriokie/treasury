"""Modules: switchable parts of the application (SaaS plan, phase 1).

Every page, right and report belongs to exactly one module. ``core`` is always
on; every other module can be switched **on**, **read-only** or **off** on
Settings → Modules. Nothing is ever deleted when a module goes off: its pages,
menu entries, rights and reports are hidden, and they all come back unchanged
when it is switched on again.

The default for every module is *on*, so an install that has never opened the
Modules page behaves exactly as it did before modules existed.

Where the state is read
    ``SiteConfig.module_states`` — ``{"loans": "off", "assets": "readonly"}``.
    A module missing from the dict is on. The licence (tenants.licensing)
    comes first: a module is on only when the licence includes it *and* the
    church has not switched it off. A module that left the licence is
    read-only; one it never had is off.

How a URL is matched to a module (``module_for_request``), first hit wins
    1. an explicit URL name (``url_names``);
    2. a registry report (``/reports/r/<key>/``) by the report's category;
    3. the longest matching path prefix (``prefixes``);
    4. the app that defines the view (``apps``);
    5. otherwise ``core``.

``core/module_urls.txt`` records the module of every named URL. A test fails
when a URL is added or moves module without that file being regenerated
(``python manage.py module_map --write``), so a new page always gets a
deliberate decision about which module it belongs to.
"""
from dataclasses import dataclass

ON = "on"
READONLY = "readonly"
OFF = "off"
STATES = (ON, READONLY, OFF)
STATE_LABELS = {ON: "On", READONLY: "Read-only", OFF: "Off"}

CORE = "core"


@dataclass(frozen=True)
class Module:
    key: str
    label: str
    blurb: str
    #: other modules this one cannot work without
    depends: tuple = ()
    #: Django apps whose views (and admin pages) wholly belong to this module
    apps: tuple = ()
    #: URL path prefixes, without the leading slash
    prefixes: tuple = ()
    #: individual URL names, for pages that live under another module's prefix
    url_names: tuple = ()
    #: rights (core.rights keys) this module owns
    rights: tuple = ()
    #: registry report categories (core.reporting Report.category)
    report_categories: tuple = ()
    #: individual registry report keys, outside those categories
    report_keys: tuple = ()
    #: roles that only make sense with this module on
    roles: tuple = ()
    always_on: bool = False


MODULES = (
    Module(
        CORE, "Core",
        "Members, giving, statement import, review queue, envelopes, cashbook, "
        "funds, expenses, refunds, petty cash, general ledger, bank "
        "reconciliation, period close, users, settings and backup.",
        always_on=True),
    Module(
        "budget", "Budget",
        "Annual budget, fund budgets and goals, budget vs actual, budget "
        "documents and next-year estimates.",
        prefixes=("budget/", "reports/budget-vs-actual/", "reports/budget-board/",
                  "reports/budget-document/", "reports/budget-review/",
                  "reports/budget-estimates/",
                  "admin/departments/budget", "admin/cashbook/budgetline/"),
        url_names=("fund_budget", "group_goals_png", "budget_items_png",
                   "budget_template_download", "budget_lines", "budget_year"),
        rights=("manage_budgets", "view_fund_budget"),
        report_categories=("Budget",),
        report_keys=("budget_vs_actual_v2",)),
    Module(
        "leaders", "Departmental leaders",
        "Leader logins and dashboards, fund leaders, requests for funds from "
        "leaders and departmental budget proposals.",
        depends=("budget",),
        apps=("leaders",),
        prefixes=("leader/", "fund-leaders/", "expenses/requests/",
                  "budget/proposals/", "admin/departments/fundleader/",
                  "admin/departments/budgetproposal", "admin/cashbook/fundrequest"),
        roles=("Leader",)),
    Module(
        "pledges", "Pledges",
        "Pledges, pledge campaigns, public pledge forms, matching gifts to "
        "pledges and pledge reminders.",
        apps=("pledges",),
        prefixes=("pledges/", "pledge/", "admin/pledges/"),
        url_names=("leader_pledges", "leader_pledge_import",
                   "leader_pledge_approvals", "portal_pledges")),
    Module(
        "loans", "Loans",
        "Lenders, loans, receipts, repayments, interest, conversion and "
        "write-off, and liability transactions.",
        apps=("loans",),
        prefixes=("loans/", "reports/loans/", "liabilities/", "admin/loans/"),
        url_names=("leader_loans", "leader_loan_detail"),
        rights=("view_loans", "manage_loans", "convert_loans",
                "view_liabilities", "manage_liabilities"),
        report_categories=("Loans",)),
    Module(
        "payables", "Payables and suppliers",
        "Supplier register, payables, accruals and prepayments, the payment "
        "register and cheques.",
        apps=("vendors",),
        prefixes=("vendors/", "payables/", "payments/", "cheques/",
                  "admin/vendors/", "admin/cashbook/payable",
                  "admin/cashbook/accrual/", "admin/cashbook/prepayment/",
                  "admin/cashbook/paymentinstrument/",
                  "admin/cashbook/paymentevent/",
                  "admin/cashbook/paymentattachment/",
                  "admin/cashbook/chequeregister/"),
        url_names=("expense_raise_payable",),
        rights=("manage_vendors", "manage_vendor_bank_details", "view_payments",
                "manage_payments", "approve_payments", "clear_payments",
                "void_payments")),
    Module(
        "assets", "Fixed assets",
        "Asset register, acquisitions, depreciation runs, transfers and "
        "disposals.",
        apps=("assets",),
        prefixes=("assets/", "admin/assets/"),
        rights=("manage_assets",),
        report_categories=("Assets",)),
    Module(
        "benevolent", "Benevolent",
        "Benevolent schemes, member registry, cases, committee, contributions "
        "and the scheme's automation.",
        apps=("benevolent",),
        prefixes=("benevolent/", "admin/benevolent/"),
        rights=("view_benevolent", "manage_benevolent",
                "benevolent_register_members", "benevolent_manage_cases",
                "benevolent_manage_finance", "approve_benevolent",
                "benevolent_committee", "manage_benevolent_schemes",
                "manage_benevolent_settings"),
        report_categories=("Benevolent",)),
    Module(
        "portal", "Member portal",
        "Member self-service logins: my scheme, contributions, giving, "
        "pledges, household, cases and requests.",
        depends=("benevolent",),
        prefixes=("portal/", "accounts/portal-claim/"),
        roles=("Member",)),
    Module(
        "designer", "Report designer",
        "Designing your own reports from components, KPIs and charts.",
        prefixes=("reports/designer/", "reports/components/",
                  "reports/metrics/")),
    Module(
        "messaging", "Messaging",
        "SMS receipts and thank-yous, statement, campaign and group texts, "
        "WhatsApp and the Telegram bot. Sign-in codes, password resets and "
        "error alerts to the administrator are always sent.",
        url_names=("telegram_set_pin", "dev_group_sms", "dev_group_sms_one",
                   "member_sms", "member_contrib_sms", "member_contrib_sms_one",
                   "queue_inquiry_sms", "queue_inquiry_sms_send",
                   "campaign_group_sms", "envelope_send_receipt",
                   "envelope_send_bulk", "fund_thank_sms",
                   "benevolent_sms_center")),
    Module(
        "assistant", "Assistant",
        "The chat assistant and AI-written report narrative. The treasurer "
        "workspace and the executive overview's insights stay in Core.",
        prefixes=("assistant/", "reports/narrative/ai/")),
)

BY_KEY = {m.key: m for m in MODULES}
OPTIONAL = tuple(m for m in MODULES if not m.always_on)


def get(key):
    return BY_KEY[key]


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

_GENERATION = 0


def generation():
    """Bumped whenever the settings row is saved, so memos that depend on the
    module states (a user's rights) are dropped at once, mid-request too."""
    return _GENERATION


def _bump_generation(**kwargs):
    global _GENERATION
    _GENERATION += 1


def connect_signals():
    from django.db.models.signals import post_save
    from core.models import SiteConfig
    post_save.connect(_bump_generation, sender=SiteConfig,
                      dispatch_uid="core.modules.bump_generation")


def licensed_modules():
    """Modules the church's licence lets it use (tenants.licensing). Every
    module in single-church mode and for a church with no licence row."""
    from tenants import licensing
    return licensing.licensed_modules(m.key for m in MODULES) | {CORE}


def licence_readonly_modules():
    """Modules that left the licence: still visible, nothing can change."""
    from tenants import licensing
    return licensing.readonly_modules()


def _stored_states():
    try:
        from core.models import SiteConfig
        raw = SiteConfig.get().module_states or {}
    except Exception:  # noqa: BLE001 — no table yet (migrations), never block
        return {}
    return raw if isinstance(raw, dict) else {}


def states(stored=None):
    """``{module key: "on" | "readonly" | "off"}`` for every module.

    A module is off when it is not licensed, when the church switched it off,
    or when a module it depends on is off. It is read-only when it, or a
    module it depends on, is read-only. Core is always on. ``stored`` is a
    ``module_states`` dict to resolve instead of the saved one.
    """
    if stored is None:
        stored = _stored_states()
    elif not isinstance(stored, dict):
        stored = {}
    licensed = licensed_modules()
    kept = licence_readonly_modules() if len(licensed) < len(MODULES) else set()
    out = {}

    def resolve(key, seen=()):
        if key in out:
            return out[key]
        mod = BY_KEY[key]
        if mod.always_on:
            out[key] = ON
            return ON
        state = stored.get(key, ON)
        if state not in STATES:
            state = ON
        if key not in licensed:
            # a module dropped from the licence stays visible, read-only, so
            # its history can still be seen; one never licensed is off
            state = OFF if key not in kept or state == OFF else READONLY
        for dep in mod.depends:
            if dep in seen:
                continue
            dep_state = resolve(dep, seen + (key,))
            if dep_state == OFF:
                state = OFF
            elif dep_state == READONLY and state == ON:
                state = READONLY
        out[key] = state
        return state

    for m in MODULES:
        resolve(m.key)
    return out


def state(key):
    return states().get(key, ON)


def is_on(key):
    """True when the module's pages and features can be seen (on or read-only)."""
    return state(key) != OFF


def is_writable(key):
    return state(key) == ON


def off_modules():
    return {k for k, s in states().items() if s == OFF}


def missing_dependencies(keys):
    """Messages for each module in ``keys`` whose needed module is not in
    ``keys`` too, so a plan or licence never lists a module that would
    always be off (the Member portal without Benevolent, say)."""
    keys = set(keys or ())
    out = []
    for m in MODULES:
        if m.key not in keys or m.always_on:
            continue
        for dep in m.depends:
            if dep not in keys and not BY_KEY[dep].always_on:
                out.append(f"{m.label} needs {BY_KEY[dep].label}.")
    return out


def dependants(key):
    """Modules that need ``key`` (directly or through another module)."""
    out = set()
    changed = True
    while changed:
        changed = False
        for m in MODULES:
            if m.key not in out and (key in m.depends or out & set(m.depends)):
                out.add(m.key)
                changed = True
    return out


# ---------------------------------------------------------------------------
# What belongs to which module
# ---------------------------------------------------------------------------

_RIGHT_MODULE = {r: m.key for m in MODULES for r in m.rights}
_ROLE_MODULE = {r: m.key for m in MODULES for r in m.roles}
_NAME_MODULE = {n: m.key for m in MODULES for n in m.url_names}
_APP_MODULE = {a: m.key for m in MODULES for a in m.apps}
_PREFIXES = sorted(((p, m.key) for m in MODULES for p in m.prefixes),
                   key=lambda pm: -len(pm[0]))
_CATEGORY_MODULE = {c: m.key for m in MODULES for c in m.report_categories}
_REPORT_KEY_MODULE = {k: m.key for m in MODULES for k in m.report_keys}

#: registry keys of reports built with the report designer
DESIGNED_REPORT_PREFIX = "def__"

#: URL names that carry a registry report's key in their ``key`` argument
_REPORT_URL_NAMES = {"engine_report", "report_drill"}


def module_for_right(right):
    return _RIGHT_MODULE.get(right, CORE)


def module_for_role(role):
    return _ROLE_MODULE.get(role, CORE)


def module_for_report(report):
    """The module of a registry report (``core.reporting.Report``) or its key."""
    key = getattr(report, "key", report)
    if key in _REPORT_KEY_MODULE:
        return _REPORT_KEY_MODULE[key]
    if isinstance(key, str) and key.startswith(DESIGNED_REPORT_PREFIX):
        return "designer"
    if not hasattr(report, "category"):
        from core.reporting import registry
        report = registry.get(key)
    category = getattr(report, "category", None)
    return _CATEGORY_MODULE.get(category, CORE)


def module_for_path(path):
    """Module by path prefix alone (no leading slash needed)."""
    path = path.lstrip("/")
    for prefix, key in _PREFIXES:
        if path.startswith(prefix):
            return key
    return None


def _app_of(func):
    view = getattr(func, "view_class", None) or func
    mod = getattr(view, "__module__", "") or ""
    return mod.split(".", 1)[0]


def module_for_match(match, path=""):
    """The module a resolved URL (a ``ResolverMatch``) belongs to."""
    if match is None:
        return module_for_path(path) or CORE
    name = match.url_name
    if name in _NAME_MODULE:
        return _NAME_MODULE[name]
    if name in _REPORT_URL_NAMES and match.kwargs.get("key"):
        found = module_for_report(match.kwargs["key"])
        if found != CORE:
            return found
    by_path = module_for_path(path or match.route or "")
    if by_path:
        return by_path
    return _APP_MODULE.get(_app_of(match.func), CORE)


def modules_for_match(match, path=""):
    """Every module a resolved URL belongs to, most specific first.

    A page can sit in two: ``/portal/pledges/`` is a Pledges page inside the
    Member portal, ``/leader/loans/`` a Loans page inside Departmental leaders.
    It is reachable only while *all* of them are, so the gate takes the most
    restrictive state among these (``gate``).

    Not memoised: a ``ResolverMatch`` is a new object on every request, so a
    cache keyed on it would only grow (it did, in phase 1a). The work is a
    few dict lookups and one pass over the path prefixes."""
    if match is None:
        found = [module_for_path(path)]
    else:
        found = [_NAME_MODULE.get(match.url_name)]
        if match.url_name in _REPORT_URL_NAMES and match.kwargs.get("key"):
            found.append(module_for_report(match.kwargs["key"]))
        found.append(module_for_path(path or match.route or ""))
        found.append(_APP_MODULE.get(_app_of(match.func)))
    out = []
    for key in found:
        if key and key != CORE and key not in out:
            out.append(key)
    return out or [CORE]


_RANK = {ON: 0, READONLY: 1, OFF: 2}


def gate(match, path=""):
    """``(module key, state)`` that decides access to a resolved URL: the most
    restrictive of the modules it belongs to."""
    st = states()
    keys = modules_for_match(match, path)
    worst = max(keys, key=lambda k: _RANK[st.get(k, ON)])
    return worst, st.get(worst, ON)


def module_for_url_name(url_name):
    """The module of a named URL, or core when it cannot be reversed."""
    from django.urls import NoReverseMatch, resolve, reverse
    try:
        path = reverse(url_name)
    except NoReverseMatch:
        # a URL with arguments: find its pattern instead
        return _module_for_pattern_name(url_name)
    try:
        return module_for_match(resolve(path), path)
    except Exception:  # noqa: BLE001
        return CORE


def _module_for_pattern_name(url_name):
    for route, name, func in iter_url_patterns():
        if name == url_name:
            return module_for_route(route, name, func)
    return CORE


def module_for_route(route, name, func):
    """Module of a URL pattern, from its full route, name and view."""
    if name in _NAME_MODULE:
        return _NAME_MODULE[name]
    by_path = module_for_path(route)
    if by_path:
        return by_path
    return _APP_MODULE.get(_app_of(func), CORE)


def iter_url_patterns():
    """``(full route, url name, view)`` for every URL pattern of the project."""
    from django.urls import URLResolver, get_resolver

    def walk(patterns, prefix):
        for p in patterns:
            if isinstance(p, URLResolver):
                yield from walk(p.url_patterns, prefix + str(p.pattern))
            else:
                yield prefix + str(p.pattern), p.name, p.callback

    yield from walk(get_resolver().url_patterns, "")


def url_module_map():
    """``{url name: module}`` for every named, non-admin URL (sorted)."""
    out = {}
    for route, name, func in iter_url_patterns():
        if not name or route.startswith("admin/"):
            continue
        out.setdefault(name, module_for_route(route, name, func))
    return dict(sorted(out.items()))


def module_for_full_path(path):
    """The module of a site path such as a saved favourite ("/loans/?x=1")."""
    from django.urls import Resolver404, resolve
    clean = (path or "").split("?", 1)[0].split("#", 1)[0] or "/"
    try:
        return module_for_match(resolve(clean), clean)
    except Resolver404:
        return module_for_path(clean) or CORE


def path_is_on(path):
    """True when a site path can be opened (none of its modules is off)."""
    from django.urls import Resolver404, resolve
    clean = (path or "").split("?", 1)[0].split("#", 1)[0] or "/"
    try:
        match = resolve(clean)
    except Resolver404:
        match = None
    return gate(match, clean)[1] != OFF


def report_allowed(report, user=None):
    """Registry access check: a report of a switched-off module is refused."""
    return is_on(module_for_report(report))


def visible_rights(rights):
    """``rights`` without those owned by switched-off modules."""
    off = off_modules()
    if not off:
        return set(rights)
    return {r for r in rights if _RIGHT_MODULE.get(r, CORE) not in off}


def context():
    """Template context: ``mod.<key>`` is True when the module can be seen,
    ``mod_writable.<key>`` when it can also be changed."""
    st = states()
    return ({k: s != OFF for k, s in st.items()},
            {k: s == ON for k, s in st.items()})


# ---------------------------------------------------------------------------
# Phase 1b: the edges (links, roles, report groups, messaging)
# ---------------------------------------------------------------------------

#: report library groups (reports.catalogue.GROUPS) that belong to a module
REPORT_GROUP_MODULE = {"budget": "budget", "loans": "loans",
                       "benevolent": "benevolent"}


def report_group_on(group_key):
    return is_on(REPORT_GROUP_MODULE.get(group_key, CORE))


def role_allowed(role):
    """A role can be granted only while its module is on (Leader, Member)."""
    return is_on(module_for_role(role))


def links_on(items, key="url"):
    """``items`` (dicts, or objects with a ``key`` attribute) without those
    whose link opens a page of a switched-off module: dashboard attention
    rows, inbox items, notifications."""
    if not off_modules():
        return list(items)
    out = []
    for item in items:
        url = item.get(key) if isinstance(item, dict) else getattr(item, key, "")
        if not url or not str(url).startswith("/") or path_is_on(str(url)):
            out.append(item)
    return out


def messaging_on(cfg=None):
    """True when texts, WhatsApp and the Telegram bot may send. Pass the
    settings row being used so an unsaved change is honoured."""
    stored = getattr(cfg, "module_states", None) if cfg is not None else None
    return states(stored).get("messaging", ON) == ON


def unlink_off(items, key="link"):
    """Keep every item but blank the link of those that would open a page of
    a switched-off module: a figure stays (the books are the books), only the
    way into the switched-off module goes."""
    if not off_modules():
        return items
    for item in items:
        url = item.get(key) if isinstance(item, dict) else None
        if url and str(url).startswith("/") and not path_is_on(str(url)):
            item[key] = ""
    return items
