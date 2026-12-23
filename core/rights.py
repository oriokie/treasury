"""Granular rights, layered on top of the existing role groups.

A right is a fine-grained capability (e.g. "approve expenses", "see member
phone numbers in full"). Rights are bundled into **profiles** (accounts.Profile)
that a treasurer can create freely and assign to users.

How a user's effective rights are resolved (`user_rights`):
  * superuser            -> every right.
  * has assigned profiles -> exactly the union of those profiles' rights. This
    lets a profile RESTRICT access (e.g. masked phone numbers) — the whole point
    of configurable profiles.
  * no profiles assigned  -> the rights implied by their existing role group
    (Treasurer/Assistant/Auditor/Leader). This is the backwards-compatible
    fallback, so every existing user keeps working exactly as before until a
    profile is deliberately assigned to them.

So nothing breaks for current users, and new profiles are fully configurable.
"""
from . import roles

# (key, label, group) — the catalogue shown on the profile editor.
RIGHTS = [
    # Data entry
    ("record_giving",        "Record giving / cash",               "Data entry"),
    ("count_envelopes",      "Count envelopes",                    "Data entry"),
    ("import_statements",    "Import bank statements",             "Data entry"),
    ("allocate_transactions","Allocate / resolve the review queue", "Data entry"),
    ("classify_debits",      "Classify bank-statement debits",      "Data entry"),
    ("record_expenses",      "Record expenses / claims",           "Data entry"),
    ("manage_members",       "Add / edit members",                 "Data entry"),
    ("manage_campaigns",     "Manage campaigns",                   "Data entry"),
    ("allocate_dev_offering","Allocate development offering",       "Data entry"),
    ("manage_advances",      "Manage staff advances",              "Data entry"),
    ("build_dev_groups",     "Build balanced development groups",   "Data entry"),
    # Money controls
    ("approve_expenses",     "Approve / reject expenses",          "Money controls"),
    ("second_approve",       "Second approval (high value)",       "Money controls"),
    ("mark_paid",            "Mark expenses paid",                 "Money controls"),
    ("reverse_transactions", "Reverse transactions",               "Money controls"),
    ("manage_remittance",    "Prepare / post remittances",         "Money controls"),
    ("manage_transfers",     "Make fund transfers",                "Money controls"),
    ("view_loans",           "View loans & lenders",               "Money controls"),
    ("manage_loans",         "Record loans / receipts / repayments", "Money controls"),
    ("convert_loans",        "Convert / write off loans",          "Money controls"),
    ("view_liabilities",     "View liability transactions",        "Money controls"),
    ("manage_liabilities",   "Record liability transactions",      "Money controls"),
    ("view_payments",        "View the payment register",          "Money controls"),
    ("manage_payments",      "Create / issue payment instruments", "Money controls"),
    ("approve_payments",     "Approve payment instruments",        "Money controls"),
    ("clear_payments",       "Mark payments cleared",              "Money controls"),
    ("void_payments",        "Void / cancel / reverse payments",   "Money controls"),
    ("view_benevolent",      "View benevolent schemes & cases",    "Money controls"),
    ("manage_benevolent",    "Benevolent: full day-to-day administration (superset of the "
                             "three roles below — kept for backward compatibility)", "Money controls"),
    ("benevolent_register_members", "Benevolent Registration Officer — enrol, admit, "
                             "transfer, reinstate members", "Money controls"),
    ("benevolent_manage_cases", "Benevolent Case Officer — raise, submit, assess cases, "
                             "manage documents", "Money controls"),
    ("benevolent_manage_finance", "Benevolent Finance Officer — record contributions, "
                             "fees, adjustments, refunds", "Money controls"),
    ("approve_benevolent",   "Benevolent Treasurer/Approver — authorise or refuse a case",
                             "Money controls"),
    ("benevolent_committee", "Benevolent Committee Member — sit on the committee and vote "
                             "on cases", "Money controls"),
    ("lock_periods",         "Lock / unlock periods",              "Money controls"),
    # Setup
    ("manage_funds",         "Manage funds & structure",           "Setup"),
    ("manage_budgets",       "Manage budgets",                     "Setup"),
    ("manage_rules",         "Manage allocation rules",            "Setup"),
    ("manage_assets",        "Manage assets",                      "Setup"),
    ("manage_vendors",       "Manage the supplier register",       "Setup"),
    # Its own right, not part of managing suppliers generally. Changing where a
    # supplier is paid is the single highest-risk edit in that module: the
    # commonest fraud against churches is a letter announcing new bank details.
    # A church that wants the office to maintain supplier records while only the
    # treasurer touches payment details can now express that.
    ("manage_vendor_bank_details", "Change supplier bank / M-Pesa payment details",
                             "Money controls"),
    ("manage_channels",      "Manage SMS / channels / settings",   "Setup"),
    ("manage_profiles",      "Manage profiles & users",            "Setup"),
    ("manage_benevolent_schemes", "Set up benevolent schemes & policies", "Setup"),
    ("manage_benevolent_settings", "Change benevolent settings, profiles & automation", "Setup"),
    # Reports
    ("view_reports",         "View reports",                       "Reports"),
    ("export_reports",       "Export reports (Excel / PDF)",       "Reports"),
    ("view_audit",           "View the audit log",                 "Reports"),
    ("download_backup",      "Download the full backup",           "Reports"),
    ("view_fund_budget",     "View a fund's budget & goals page",  "Reports"),
    ("view_executive_dashboard", "View the executive overview",    "Reports"),
    # Sensitive data
    ("view_member_phone_full", "See member phone numbers in full (otherwise masked)", "Sensitive data"),
    ("view_giver_identity",    "See giver identities (otherwise anonymised)",         "Sensitive data"),
    ("view_member_statements", "See individual member giving statements",             "Sensitive data"),
]

RIGHT_KEYS = [r[0] for r in RIGHTS]
RIGHT_LABELS = {r[0]: r[1] for r in RIGHTS}

#: What each right actually opens or changes, shown on the profile editor and
#: the rights matrix. core/test_rights_enforced.py checks that every right is
#: checked somewhere in the code, so this list cannot describe a dead switch.
RIGHT_CONTROLS = {
    "record_giving": "Cash entry: record and delete cash gifts.",
    "count_envelopes": "Envelope ledgers, envelope batches (draft and submit) "
                       "and cash-count sessions.",
    "import_statements": "Upload bank statements, import the M-Pesa register "
                         "and giving-queue files.",
    "allocate_transactions": "The giving review queue: allocate and resolve "
                             "transactions.",
    "classify_debits": "Classify bank-statement debits as expenses or "
                       "transfers.",
    "record_expenses": "Record, edit and import expenses; payables, accruals, "
                       "prepayments, recurring bills and petty cash.",
    "manage_members": "Add, edit, merge, import members and their households.",
    "manage_campaigns": "Giving campaigns and pledge campaigns: create, import, "
                        "delete.",
    "allocate_dev_offering": "Allocate unassigned development offering to "
                             "groups.",
    "manage_advances": "Staff advances: issue, top up and settle.",
    "build_dev_groups": "The balanced development-group builder.",
    "approve_expenses": "Approve or reject expenses (single and bulk).",
    "second_approve": "Co-approve an expense above the dual-approval "
                      "threshold.",
    "mark_paid": "Mark approved expenses paid (single and bulk).",
    "reverse_transactions": "Reverse giving transactions (single and bulk) "
                            "and fund transfers.",
    "manage_remittance": "Remit trust funds; create, approve and pay "
                         "remittance batches; the remittance calendar.",
    "manage_transfers": "Make and edit fund transfers.",
    "view_loans": "The loans register, lenders and loan reports.",
    "manage_loans": "Record loans, receipts and repayments; manage lenders.",
    "convert_loans": "Convert a loan to a donation or write it off.",
    "view_liabilities": "The liability register.",
    "manage_liabilities": "Record liability transactions.",
    "view_payments": "The payment register and its reports.",
    "manage_payments": "Create and issue cheques and other payment "
                       "instruments.",
    "approve_payments": "Approve payment instruments.",
    "clear_payments": "Mark payment instruments cleared.",
    "void_payments": "Void, cancel or reverse payment instruments.",
    "view_benevolent": "Benevolent schemes, memberships, cases and reports.",
    "manage_benevolent": "All day-to-day benevolent work (registration, cases "
                         "and finance together).",
    "benevolent_register_members": "Benevolent: enrol, admit, transfer and "
                                   "reinstate members.",
    "benevolent_manage_cases": "Benevolent: raise, submit and assess cases; "
                               "case documents.",
    "benevolent_manage_finance": "Benevolent: contributions, fees, "
                                 "adjustments and refunds.",
    "approve_benevolent": "Benevolent: authorise or refuse a case.",
    "benevolent_committee": "Benevolent: sit on the committee and vote on "
                            "cases.",
    "lock_periods": "Period locks & controls: lock and unlock months.",
    "manage_funds": "Create, edit, import, consolidate, close and reopen funds.",
    "manage_budgets": "Fund budgets, budget lines and budget proposals.",
    "manage_rules": "Allocation rules and allocation settings.",
    "manage_assets": "The asset register: add, edit, dispose, transfer, "
                     "depreciate.",
    "manage_vendors": "The supplier register: add, edit, archive, merge.",
    "manage_vendor_bank_details": "Change a supplier's bank or M-Pesa payment "
                                  "details.",
    "manage_channels": "Settings & setup, including SMS and channels.",
    "manage_profiles": "Users & roles and Profiles & rights.",
    "manage_benevolent_schemes": "Benevolent: create schemes and publish "
                                 "policies.",
    "manage_benevolent_settings": "Benevolent: settings, profiles and "
                                  "automation.",
    "view_reports": "The reports menu and every general report.",
    "export_reports": "Download reports as Excel, CSV, PDF or Word. Without "
                      "it, reports are on screen only.",
    "view_audit": "The audit log report.",
    "download_backup": "Download the full backup and data export.",
    "view_fund_budget": "A fund's budget & goals page.",
    "view_executive_dashboard": "The executive overview.",
    "view_member_phone_full": "Member phone numbers in full; otherwise masked.",
    "view_giver_identity": "Givers' names on leader pages; otherwise "
                           "\"Giver (hidden)\".",
    "view_member_statements": "The member giving statement report.",
}


def grouped_rights(visible=False):
    """[(group, [(key, label), ...]), ...] preserving catalogue order.

    ``visible``: leave out rights owned by switched-off modules (Settings ->
    Modules), for the screens that grant rights. They stay on profiles."""
    shown = None
    if visible:
        from core.modules import visible_rights
        shown = visible_rights(RIGHT_KEYS)
    out, seen = [], {}
    for key, label, group in RIGHTS:
        if shown is not None and key not in shown:
            continue
        if group not in seen:
            seen[group] = []
            out.append((group, seen[group]))
        seen[group].append((key, label))
    return out


# Every sensitive/identity right is granted to existing staff groups so today's
# behaviour (full phone numbers, visible identities) is unchanged.
_ALL = set(RIGHT_KEYS)
_DATA_ENTRY = {"record_giving", "count_envelopes", "import_statements",
               "allocate_transactions", "classify_debits",
               "record_expenses", "manage_members", "manage_campaigns",
               "manage_rules", "allocate_dev_offering", "manage_advances",
               "view_loans", "manage_loans",
               "view_liabilities", "manage_liabilities",
               "view_payments", "manage_payments", "clear_payments",
               "view_benevolent", "manage_benevolent",
               # the three granular roles are folded into the same set as the
               # coarse manage_benevolent right, so a Treasurer/Assistant loses
               # nothing by this split — they still hold all three, exactly as
               # they held the one right that used to cover all three
               "benevolent_register_members", "benevolent_manage_cases",
               "benevolent_manage_finance"}
_SENSITIVE = {"view_member_phone_full", "view_giver_identity", "view_member_statements"}
_REPORTS = {"view_reports", "export_reports"}

GROUP_RIGHTS = {
    roles.TREASURER: set(_ALL),                                   # everything
    # view_audit keeps the audit log open to assistants, as it always was,
    # now that the log checks the right
    roles.ASSISTANT: _DATA_ENTRY | _REPORTS | _SENSITIVE | {"view_audit"},
    roles.AUDITOR:   _REPORTS | {"view_audit", "download_backup", "view_loans",
                                 "view_liabilities", "view_payments",
                                 "view_benevolent"} | _SENSITIVE,
    roles.LEADER:    {"view_giver_identity"},     # names visible; phones masked unless a profile grants more.
                                                    # Deliberately NOT view_reports: a leader's own
                                                    # department views don't gate on it, and granting it
                                                    # would open every general report (via ReportAccessMixin)
                                                    # to every leader church-wide, not just their own fund.
    # An elder's own dashboard and the executive overview are granted by
    # default — that's the point of the role. Full "reports" access
    # (view_reports/export_reports) is deliberately NOT included here: it's
    # in the general RIGHTS catalogue so a treasurer can assign it to a
    # specific elder via a profile if wanted, but no elder gets it just by
    # being an elder.
    roles.ELDER:     {"view_executive_dashboard"},
}


#: Bumped whenever a Profile, or who holds one, changes (see core.apps). The
#: memo on the user instance is only trusted while this matches the number it
#: was stored with — the same scheme as core.roles._GROUPS_GENERATION.
_PROFILES_GENERATION = 0


def _bump_profiles_generation(**kwargs):
    """Any change to a profile or its holders invalidates every rights memo."""
    global _PROFILES_GENERATION
    _PROFILES_GENERATION += 1


def visible_rights_set():
    """Every right key not owned by a switched-off module."""
    from core.modules import visible_rights
    return visible_rights(RIGHT_KEYS)


def memo_stamp():
    """The key a user's rights memo must carry to be trusted (see user_rights).
    Code that builds a stand-in user with preset rights uses this, so its memo
    stays valid as the generations move."""
    from core.modules import generation
    return (_PROFILES_GENERATION, roles._GROUPS_GENERATION, generation())


def user_rights(user):
    """The set of right keys a user effectively holds.

    Memoised on the user instance, like ``core.roles.user_roles``. Masking a
    phone or a giver's name asks this once per row: the envelope ledger asked
    for every active member, and each call read the user's profiles again,
    so one page made ~1,500 identical queries for any office user who was not a
    superuser. ``request.user`` is one instance for the life of a request, so
    one read now answers every row. The memo is keyed to both generation
    counters, so a profile edited or a role granted mid-request is seen at once.
    Callers get a copy, as before.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return set()
    # A right owned by a switched-off module (Settings -> Modules) is held but
    # not in force: it stays on the profile and works again the moment the
    # module is switched back on. Nothing changes while every module is on.
    from core import modules
    if user.is_superuser:
        return modules.visible_rights(RIGHT_KEYS)
    stamp = memo_stamp()
    cached = getattr(user, "_treasury_rights", None)
    if cached is not None and cached[0] == stamp:
        return set(cached[1])
    # explicit profiles define access (and can restrict)
    try:
        profiles = list(user.profiles.all())
    except Exception:
        profiles = []
    if profiles:
        granted = set()
        for p in profiles:
            granted |= set(p.rights or [])
        granted &= set(RIGHT_KEYS)
    else:
        # fallback: rights implied by the user's role group(s)
        granted = set()
        for g in roles.user_roles(user):
            granted |= GROUP_RIGHTS.get(g, set())
    granted = modules.visible_rights(granted)
    # read the generation again: the first read of the settings row may have
    # created it, and that save bumps the generation
    stamp = stamp[:2] + (modules.generation(),)
    try:
        user._treasury_rights = (stamp, frozenset(granted))
    except AttributeError:
        pass
    return set(granted)


def role_defaults():
    """[(role, set of rights)] a user on that role holds with no profile."""
    return [(role, set(GROUP_RIGHTS[role])) for role in
            (roles.TREASURER, roles.ASSISTANT, roles.AUDITOR, roles.LEADER,
             roles.ELDER)]


def has_right(user, key):
    if user is not None and getattr(user, "is_superuser", False):
        from core.modules import is_on, module_for_right
        return is_on(module_for_right(key))
    return key in user_rights(user)


def display_phone(user, phone):
    """Full number if the user may see it, otherwise masked."""
    from members.models import mask_phone
    if not phone:
        return ""
    return phone if has_right(user, "view_member_phone_full") else mask_phone(phone)


def display_giver(user, name):
    """Giver/member name if the user may see identities, else anonymised. Used
    anywhere a contributor's name is shown to a user whose profile withholds the
    'view_giver_identity' right (e.g. a department leader given totals but not
    identities)."""
    if not name:
        return ""
    return name if has_right(user, "view_giver_identity") else "Giver (hidden)"
