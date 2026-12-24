"""Small display helpers for the platform console's pages: icons, the colour
of a state, and plain words for the actions in the audit log."""
from django import template
from django.utils.html import format_html
from django.utils.safestring import mark_safe

register = template.Library()

#: 24x24 line icons, drawn here so the console needs no icon font
ICONS = {
    "home": '<path d="M3 11l9-7 9 7"/><path d="M5 10v10h14V10"/><path d="M10 20v-6h4v6"/>',
    "church": '<path d="M12 2v5M10 4h4"/><path d="M12 7l6 5v9H6v-9z"/><path d="M10.5 21v-4a1.5 1.5 0 013 0v4"/><path d="M6 15H3v6h3M18 15h3v6h-3"/>',
    "inbox": '<path d="M3 13l3-8h12l3 8v6H3z"/><path d="M3 13h5l1.5 3h5L16 13h5"/>',
    "receipt": '<path d="M6 3h12v18l-3-2-3 2-3-2-3 2z"/><path d="M9 8h6M9 12h6"/>',
    "tag": '<path d="M3 12V4h8l10 10-8 8z"/><circle cx="7.5" cy="8.5" r="1.2"/>',
    "release": '<path d="M12 16V4M7 9l5-5 5 5"/><path d="M4 16v4h16v-4"/>',
    "pulse": '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
    "megaphone": '<path d="M4 10v4h3l9 5V5l-9 5z"/><path d="M19 9.5a4 4 0 010 5"/>',
    "list": '<path d="M8 6h12M8 12h12M8 18h12"/><path d="M4 6h.01M4 12h.01M4 18h.01"/>',
    "gear": '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>',
    "users": '<circle cx="9" cy="8" r="3.2"/><path d="M3 20c0-3.5 2.6-6 6-6s6 2.5 6 6"/><path d="M16 5.2a3.2 3.2 0 010 5.6M17.5 14.5c2.1.7 3.5 2.7 3.5 5.5"/>',
    "user": '<circle cx="12" cy="8" r="3.6"/><path d="M5 20.5c0-4 3.1-6.5 7-6.5s7 2.5 7 6.5"/>',
    "lifebuoy": '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="3.5"/><path d="M6 6l3.5 3.5M14.5 14.5L18 18M18 6l-3.5 3.5M9.5 14.5L6 18"/>',
    "clip": '<path d="M19 11l-7.5 7.5a4.2 4.2 0 01-6-6L13 5a2.8 2.8 0 014 4l-7.5 7.5a1.4 1.4 0 01-2-2L14 8"/>',
    "search": '<circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "alert": '<path d="M12 3l9.5 17h-19z"/><path d="M12 10v4M12 17h.01"/>',
    "check": '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    "clock": '<circle cx="12" cy="12" r="8.5"/><path d="M12 7v5l3.5 2"/>',
    "external": '<path d="M14 4h6v6M20 4l-9 9"/><path d="M18 14v6H4V6h6"/>',
    "lock": '<path d="M5 11h14v10H5z"/><path d="M8 11V7.5a4 4 0 018 0V11"/>',
    "logout": '<path d="M14 4h5v16h-5"/><path d="M4 12h11M11 8l4 4-4 4"/>',
    "menu": '<path d="M4 7h16M4 12h16M4 17h16"/>',
    "copy": '<path d="M9 9h11v11H9z"/><path d="M5 15H4V4h11v1"/>',
    "right": '<path d="M9 5l7 7-7 7"/>',
}

#: licence and church states, invoice and job statuses: the pill's colour
TONES = {
    "trial": "blue", "active": "green", "expiring": "amber", "grace": "amber",
    "readonly": "red", "suspended": "red", "archived": "grey",
    "draft": "grey", "sent": "blue", "part_paid": "amber", "paid": "green", "void": "grey",
    "overdue": "red",
    "email": "grey", "pending": "amber", "approved": "blue", "done": "green",
    "open": "amber", "waiting": "blue", "solved": "green",
    "rejected": "grey", "failed": "red", "running": "blue",
    "waiting": "grey", "todo": "amber",
}

ACTIONS = {
    "announcement.created": "Published an announcement",
    "announcement.ended": "Ended an announcement",
    "billing.invoice_renewal": "Raised the renewal invoice",
    "billing.invoice_issue": "Issued an invoice",
    "billing.invoice_send": "Emailed an invoice again",
    "billing.invoice_pay": "Recorded a payment",
    "billing.invoice_credit": "Issued a credit note",
    "billing.invoice_void": "Voided an invoice",
    "billing.pause": "Paused reminders",
    "billing.resume": "Turned reminders back on",
    "billing.payment_matched": "Matched a payment",
    "billing.register_urls": "Registered the M-Pesa addresses",
    "billing.settings": "Changed the billing settings",
    "case.logged": "Logged a support case",
    "case.replied": "Answered a support case",
    "case.solved": "Solved a support case",
    "church.archived": "Archived the church",
    "church.contact": "Updated the billing contact",
    "church.domain_add": "Added an address",
    "church.domain_remove": "Removed an address",
    "church.erased": "Deleted the church's data",
    "church.provision_failed": "Setting up a church failed",
    "church.provision_requested": "Asked for a new church",
    "church.provision_retry": "Tried the set-up again",
    "church.provisioned": "Set up a church",
    "church.reactivated": "Opened the church again",
    "church.setup_link_shown": "Viewed the treasurer's sign-in link",
    "church.setup_resent": "Resent the setup email",
    "church.site_live": "The church's address opened",
    "church.suspended": "Closed the church for now",
    "licence.settings": "Changed the licence lengths",
    "plan.saved": "Saved a plan",
    "platform.settings": "Changed the platform settings",
    "release.migrate_failed": "An update failed",
    "release.migrated": "Updated the church",
    "signup.rejected": "Rejected a signup",
    "staff.added": "Added a staff member",
    "staff.login": "Signed in",
    "staff.logout": "Signed out",
    "staff.password_changed": "Changed their password",
    "staff.totp_on": "Turned the authenticator code on",
    "staff.totp_off": "Turned the authenticator code off",
    "staff.edited": "Changed a staff member's details",
    "staff.promote": "Made a staff member an owner",
    "staff.demote": "Made an owner an ordinary staff member",
    "staff.password": "Set a staff member's password",
    "staff.off": "Switched a staff member off",
    "staff.on": "Switched a staff member on",
    "staff.signout": "Signed a staff member out everywhere",
    "staff.unlock": "Unlocked a staff member",
    "staff.reset_totp": "Removed a staff member's code",
    "support.start_view": "Started a view-only support login",
    "support.start_edit": "Started a support login with edit rights",
    "support.entered": "Entered the church as support",
    "support.end": "Ended a support login",
    "training.created": "Created a training copy",
    "training.create_failed": "Creating a training copy failed",
    "training.deleted": "Deleted a training copy",
    "training.reset": "Reset a training copy",
    "user.reset": "Reset a church user's sign-in",
}


@register.simple_tag
def icon(name):
    return format_html(
        '<svg class="i" viewBox="0 0 24 24" aria-hidden="true" focusable="false">{}</svg>',
        mark_safe(ICONS.get(name, "")))  # noqa: S308 - fixed drawings above


@register.filter
def tone(state):
    """The pill colour of a state: ``pill-{{ state|tone }}``."""
    return TONES.get(str(state), "grey")


@register.filter
def action_label(action):
    """Plain words for an audit action; one not listed is tidied up."""
    action = str(action)
    return ACTIONS.get(action) or action.replace(".", ": ").replace("_", " ").capitalize()


#: words nearly every church's name has, so they tell none apart
_COMMON = {"SDA", "CHURCH", "ADVENTIST", "SEVENTH-DAY", "THE", "OF"}


@register.filter
def initials(name):
    """Two letters for a church's or person's badge: "Hope Hill SDA Church"
    is HH, and "Bethel SDA Church" is BE."""
    words = [w for w in str(name).split() if w[:1].isalnum()]
    words = [w for w in words if w.upper() not in _COMMON] or words
    if len(words) == 1:
        return words[0][:2].upper()
    return "".join(w[0] for w in words[:2]).upper() or "?"


@register.filter
def first_name(staff):
    """What to call someone in a greeting."""
    return (str(staff).split() or [""])[0]


@register.filter
def short_name(name):
    """A church's name without the words they all share, for a picture's
    labels: "Riverside SDA Church" is "Riverside"."""
    words = str(name).split()
    while len(words) > 1 and words[-1].upper() in _COMMON:
        words.pop()
    return " ".join(words)


@register.filter
def size_of(value):
    """The other way a growth figure reads: -12 is 12 (with "down")."""
    return abs(value)


@register.filter
def percent_of(value, limit):
    """How full a limit is, 0 to 100, for a meter's width."""
    try:
        return min(100, max(0, round(100 * int(value) / int(limit))))
    except (TypeError, ValueError, ZeroDivisionError):
        return 100 if value else 0


@register.filter
def timesince_days(day):
    """How long ago a date was: "6 days"."""
    from django.utils import timezone
    n = (timezone.localdate() - day).days
    return f"{n} day{'' if n == 1 else 's'}"
