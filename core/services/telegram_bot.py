"""Telegram bot for remote treasurer access.

Security model
--------------
* Every chat must enter the configured PIN before ANY data is shown or any
  expense is recorded. A correct PIN unlocks the chat for
  ``telegram_session_minutes`` only; after that the PIN is required again.
* Expenses entered remotely are created as PENDING and must be approved inside
  the web app by a treasurer — remote entry never auto-approves money out.
* The bot token is stored encrypted; the webhook is validated against it.

This module is transport-agnostic: ``handle_update(update)`` takes a Telegram
update dict and returns a list of reply dicts ``{"chat_id", "text"}``. It is
driven either by the webhook view or by the ``telegram_bot`` polling command,
and can be unit-tested without a live bot.
"""
import datetime as dt
import json
import urllib.request
import urllib.parse
import uuid
from decimal import Decimal, InvalidOperation

from django.utils import timezone


# ----------------------------------------------------------------------------- helpers
def _cfg():
    from core.models import SiteConfig
    return SiteConfig.get()


def _session(chat_id):
    from core.models import TelegramSession
    s, _ = TelegramSession.objects.get_or_create(chat_id=str(chat_id))
    return s


def _money(v):
    return f"{float(v or 0):,.2f}"


def send_message(chat_id, text, cfg=None):
    """Send a message via the Telegram Bot API. Returns (ok, error)."""
    cfg = cfg or _cfg()
    from core.modules import messaging_on
    from tenants.context import is_training
    if is_training():
        return False, "Training database: messages are never sent."
    if not messaging_on(cfg):
        return False, "Messaging is switched off (Settings -> Modules)."
    token = cfg.telegram_bot_token
    if not token:
        return False, "No bot token configured."
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": chat_id, "text": text, "parse_mode": "HTML"}).encode()
    try:
        req = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(req, timeout=15) as r:
            return (r.status == 200), None
    except Exception as exc:  # noqa
        return False, str(exc)[:120]


def send_document(chat_id, filename, content, caption="", cfg=None):
    """Send a file. Telegram's sendDocument is multipart/form-data, not the
    urlencoded form sendMessage uses, so this builds the body by hand rather
    than pulling in a dependency for one endpoint."""
    cfg = cfg or _cfg()
    from core.modules import messaging_on
    from tenants.context import is_training
    if is_training():
        return False, "Training database: messages are never sent."
    if not messaging_on(cfg):
        return False, "Messaging is switched off (Settings -> Modules)."
    token = cfg.telegram_bot_token
    if not token:
        return False, "No bot token configured."
    url = f"https://api.telegram.org/bot{token}/sendDocument"

    boundary = "----treasury" + uuid.uuid4().hex
    parts = []

    def _field(name, value):
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
            f"{value}\r\n".encode())

    _field("chat_id", str(chat_id))
    if caption:
        _field("caption", caption[:1000])
        _field("parse_mode", "HTML")
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; "
        f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
        .encode())
    parts.append(content)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    body = b"".join(parts)

    try:
        req = urllib.request.Request(url, data=body)
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        with urllib.request.urlopen(req, timeout=30) as r:
            return (r.status == 200), None
    except Exception as exc:  # noqa
        return False, str(exc)[:120]


# ----------------------------------------------------------------------------- commands
def _app_link(path, label="Open in the app", cfg=None):
    """Build an <a> deep-link back to the web app for a path like '/benevolent/cases/12/'.

    Returns a Telegram-HTML anchor when a base URL is configured, so a treasurer
    reading a figure in the chat is one tap from the full record on the web. When
    `site_base_url` has not been set, the link cannot be absolute (Telegram needs
    a full https URL), so rather than drop it silently — which hides a capability
    and leaves people wondering where the detail is — it returns a muted hint
    naming the in-app path and pointing at the setting. Either way the treasurer
    knows the record exists and how to reach it.
    """
    if cfg is None:
        cfg = _cfg()
    base = (getattr(cfg, "site_base_url", "") or "").strip().rstrip("/")
    if base and not base.startswith(("http://", "https://")):
        base = "https://" + base
    if base and path.startswith("/"):
        return f'<a href="{base}{path}">{label}</a>'
    # no base URL configured — name the path so it is still actionable
    return (f"<i>{label}: open <code>{path}</code> in the app "
            f"(set the site address in Settings → Telegram to make this a link)</i>")


HELP = (
    "<b>Treasury bot</b>\n"
    "Queries:\n"
    "• /summary — collections, expenses, surplus this month\n"
    "• /trust — trust collected / remitted / outstanding\n"
    "• /pending — the pending-receipt list, as a PDF\n"
    "• /member NAME — standing, arrears and dependants\n"
    "• /case [NUMBER] — a case's WhatsApp statement (blank lists open cases)\n"
    "• /benevolent — how every scheme stands\n"
    "• /arrears [SCHEME] — who owes, worst first\n"
    "• /balance — every fund's closing balance (or /balance &lt;fund&gt; for one fund's full detail)\n"
    "• /today — today's collections\n"
    "• Or just type a question, e.g. <i>how much tithe in May?</i>\n\n"
    "Record an expense:\n"
    "• /expense — guided (amount → fund → description)\n"
    "Record an envelope / offering:\n"
    "• /envelope — guided (Sabbath → member → amount per fund)\n"
    "• /cancel — abandon the current entry\n"
    "• /lock — lock the chat now")


def _do_summary():
    from giving.models import Transaction
    from django.db.models import Q, Sum
    from reports.services import spend
    today = dt.date.today()
    s = today.replace(day=1)
    inc = (Transaction.objects.confirmed_credits()
           .filter(excluded_from_income=False, date__gte=s, date__lte=today,
                   department__is_trust=False)
           .aggregate(t=Sum("amount"))["t"] or Decimal(0))
    exp = spend.total(Q(department__is_trust=False), s, today)
    return (f"<b>{today:%B %Y}</b>\n"
            f"Collections: {_money(inc)}\nExpenditure: {_money(exp)}\n"
            f"Surplus/(deficit): {_money(inc - exp)}")


def _do_trust():
    from reports.services import balances
    rows = balances.trust_summary()
    coll = sum((r["collected"] for r in rows), Decimal(0))
    rem = sum((r["remitted"] for r in rows), Decimal(0))
    out = sum((r["to_remit"] for r in rows), Decimal(0))
    return (f"<b>Trust funds</b>\nCollected: {_money(coll)}\n"
            f"Remitted: {_money(rem)}\nOutstanding: {_money(out)}")


def _do_pending(chat_id):
    """The pending-receipt list, as the same PDF the transactions page serves.

    One function, one query: `giving.services.pending_receipt` is the single
    source, so the bot and the web page can never show a treasurer two
    different answers to the same question.
    """
    from core.models import SiteConfig
    from giving.services.pending_receipt import (pending_receipt_pdf_bytes,
                                                 pending_receipt_rows)
    rows = pending_receipt_rows()
    if not rows:
        return {"chat_id": chat_id,
                "text": "Nothing pending receipt — every bank gift into a "
                        "receiptable fund has been receipted."}
    total = sum((r[3] for r in rows), Decimal(0))
    pdf = pending_receipt_pdf_bytes(church=SiteConfig.get().church_name)
    return {
        "chat_id": chat_id,
        "document": pdf,
        "filename": "pending_receipt.pdf",
        "caption": (f"<b>Items pending receipt</b>\n{len(rows)} item(s), "
                    f"{_money(total)} — bank gifts into a Trust or Local Church "
                    f"Budget fund with no receipt issued yet."),
    }


def _do_member(arg):
    """Look a member up — where they stand, what they owe, who they cover.

    The single most common thing a treasurer or an elder is asked at church, and
    until now it needed a laptop.
    """
    from benevolent.models import SchemeMembership
    from benevolent.services import contributions as contrib_svc
    from django.db.models import Q

    if not arg:
        return ("Who? Send <code>/member NAME</code> or <code>/member PHONE</code> — "
                "e.g. <code>/member Grace</code>.")

    qs = (SchemeMembership.objects
          .filter(Q(member__name__icontains=arg)
                  | Q(member__phone__icontains=arg)
                  | Q(member__phones__number__icontains=arg)
                  | Q(number__icontains=arg))
          .select_related("member", "scheme")
          .prefetch_related("dependants")
          .distinct()[:4])
    if not qs:
        return f"Nobody matching <b>{arg}</b> is enrolled in a scheme."

    out = []
    for m in qs:
        owed = contrib_svc.arrears_for(m)
        deps = [d for d in m.dependants.all() if d.active]
        block = [
            f"<b>{m.member.name}</b>  <code>{m.number}</code>",
            f"{m.scheme.name} · {m.get_status_display()} · <b>{m.get_standing_display()}</b>",
            f"Joined {m.joined_on:%d %b %Y}",
        ]
        if m.member.phone:
            block.append(f"Phone {m.member.phone}")
        block.append(f"Owing: <b>{_money(owed)}</b>" if owed > 0 else "Owing: nothing")
        if deps:
            block.append("Covers: " + ", ".join(
                f"{d.display_name} ({d.get_relationship_display().lower()})"
                for d in deps[:6]))
        block.append(_app_link(f"/benevolent/members/{m.pk}/", "Open this member"))
        out.append("\n".join(block))
    return "\n\n".join(out)


def _do_case(chat_id, arg):
    """A case's WhatsApp statement — who contributed, who did not.

    The same text the web page produces, from the same function, so the bot and
    the page can never tell a treasurer two different stories.
    """
    from benevolent.models import BenevolentCase
    from benevolent.services import statement as stmt_svc
    from core.models import SiteConfig

    if not arg:
        open_cases = (BenevolentCase.objects
                      .exclude(status__in=["CLOSED", "REJECTED", "CANCELLED"])
                      .select_related("membership__member")
                      .order_by("-event_date")[:6])
        if not open_cases:
            return {"chat_id": chat_id, "text": "No open cases."}
        lines = ["<b>Open cases</b> — send <code>/case NUMBER</code> for the statement:"]
        for c in open_cases:
            who = c.beneficiary_name or (
                c.membership.member.name if c.membership_id else "—")
            lines.append(f"• <code>{c.number}</code> — {who} ({c.event_date:%d %b})")
        return {"chat_id": chat_id, "text": "\n".join(lines)}

    case = (BenevolentCase.objects
            .filter(number__icontains=arg)
            .select_related("scheme", "membership__member").first())
    if case is None:
        return {"chat_id": chat_id,
                "text": f"No case matching <b>{arg}</b>. Send <code>/case</code> to list them."}

    data = stmt_svc.case_statement(case)
    text = stmt_svc.as_text(data, currency=SiteConfig.get().currency_symbol)
    link = _app_link(f"/benevolent/cases/{case.pk}/", "Open this case")
    # Telegram messages cap at 4096 characters, and a 200-member scheme's
    # defaulters list will pass that. Send the summary as a message and the full
    # thing as a file the treasurer can open and copy from.
    if len(text) > 3500:
        return {
            "chat_id": chat_id,
            "document": text.encode("utf-8"),
            "filename": f"{case.number}_statement.txt",
            "caption": (f"<b>{case.number}</b>\n"
                        f"{data['n_contributed']} contributed · "
                        f"{data['n_defaulted']} did not · "
                        f"surplus {_money(data['surplus'])}\n"
                        f"Open the file and copy it into WhatsApp.\n{link}"),
        }
    return {"chat_id": chat_id, "text": f"<pre>{text}</pre>\n{link}"}


def _do_benevolent():
    """How every scheme stands, right now."""
    from benevolent.models import BenevolentScheme, SchemeMembership
    from benevolent.services import reporting as report_svc

    schemes = BenevolentScheme.objects.filter(status="ACTIVE")
    if not schemes:
        return "No active benevolent scheme."
    out = []
    for s in schemes:
        snap = report_svc.scheme_standing_snapshot(s)
        open_cases = s.cases.exclude(
            status__in=["CLOSED", "REJECTED", "CANCELLED"]).count()
        out.append(
            f"<b>{s.name}</b>\n"
            f"Balance: <b>{_money(s.balance)}</b>\n"
            f"Members: {snap['total']} "
            f"({len(snap['good'])} good, {len(snap['arrears'])} in arrears)\n"
            f"Open cases: {open_cases}\n"
            f"{_app_link(f'/benevolent/schemes/{s.pk}/', 'Open this scheme')}")
    return "\n\n".join(out)


def _do_arrears(arg):
    """Who owes, worst first — the list an elder actually needs on a Sabbath."""
    from benevolent.models import BenevolentScheme, SchemeMembership
    from benevolent.services import contributions as contrib_svc

    qs = SchemeMembership.objects.filter(status="ACTIVE").select_related(
        "member", "scheme")
    if arg:
        qs = qs.filter(scheme__code__iexact=arg)
        if not qs.exists():
            return f"No active scheme with code <b>{arg}</b>."

    rows = []
    for m in qs[:400]:
        owed = contrib_svc.arrears_for(m)
        if owed > 0:
            rows.append((owed, m))
    if not rows:
        return "Nobody is in arrears. "
    rows.sort(reverse=True, key=lambda r: r[0])
    total = sum(r[0] for r in rows)
    lines = [f"<b>{len(rows)} member(s) in arrears</b> — {_money(total)} in total\n"]
    for owed, m in rows[:20]:
        lines.append(f"• {m.member.name} — <b>{_money(owed)}</b>")
    if len(rows) > 20:
        lines.append(f"…and {len(rows) - 20} more.")
    return "\n".join(lines)


def _do_today():
    from giving.models import Transaction
    from django.db.models import Sum
    today = dt.date.today()
    t = (Transaction.objects.confirmed_credits()
         .filter(excluded_from_income=False, date=today)
         .aggregate(x=Sum("amount"))["x"] or Decimal(0))
    return f"Today's collections ({today:%d %b}): <b>{_money(t)}</b>"


def _do_balance(arg):
    from departments.models import Department
    from reports.services import balances
    rows = balances.department_summary()
    if not arg:
        # no fund named -> show the closing balance of every fund, with a total
        from decimal import Decimal
        lines = ["<b>Fund balances</b>"]
        total = Decimal("0")
        shown = 0
        for r in rows:
            d = r["department"]
            if getattr(d, "parent_id", None):      # roll sub-accounts into parents
                continue
            if not (r["opening"] or r["receipts"] or r["expenses"] or r["closing"]):
                continue
            lines.append(f"{d.name}: <b>{_money(r['closing'])}</b>")
            total += r["closing"] or Decimal("0")
            shown += 1
        if not shown:
            return "No fund activity recorded yet."
        lines.append(f"———\n<b>Total: {_money(total)}</b>")
        lines.append("\n<i>Tip: /balance &lt;fund&gt; for one fund's full detail.</i>")
        return "\n".join(lines)
    dept = (Department.objects.filter(name__icontains=arg).first()
            or Department.objects.filter(slug__icontains=arg).first())
    if not dept:
        return f"No fund matching “{arg}”."
    for r in rows:
        if r["department"].id == dept.id:
            return (f"<b>{dept.name}</b>\nOpening: {_money(r['opening'])}\n"
                    f"Receipts: {_money(r['receipts'])}\nExpenses: {_money(r['expenses'])}\n"
                    f"Closing: <b>{_money(r['closing'])}</b>")
    return f"{dept.name}: no activity recorded."


def _funds_list():
    from departments.models import Department
    qs = Department.objects.filter(active=True, parent__isnull=True).order_by("name")[:40]
    return list(qs)


# ----------------------------------------------------------------------------- expense flow
def _start_expense(session):
    session.state = "EXP_AMOUNT"
    session.state_data = {}
    session.save()
    return "Recording an expense. What is the <b>amount</b>? (e.g. 1500)"


def _match_member(name):
    """Find the most likely member for a typed claimant name. Returns
    (member_or_None, ambiguous_bool). Uses the order-insensitive name key first,
    then a contains search."""
    from members.models import Member
    from members.services.matching import name_key
    key = name_key(name)
    if key:
        exact = list(Member.objects.filter(name_key=key)[:2])
        if len(exact) == 1:
            return exact[0], False
        if len(exact) > 1:
            return None, True
    parts = [p for p in name.strip().split() if len(p) > 1]
    if parts:
        from django.db.models import Q
        q = Q()
        for p in parts:
            q &= Q(name__icontains=p)
        hits = list(Member.objects.filter(q)[:2])
        if len(hits) == 1:
            return hits[0], False
        if len(hits) > 1:
            return None, True
    return None, False


def _expense_step(session, text):
    st = session.state
    data = session.state_data or {}
    if st == "EXP_AMOUNT":
        try:
            amt = Decimal(text.replace(",", "").strip())
            if amt <= 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            return "Please send a valid amount, e.g. 1500."
        data["amount"] = str(amt)
        funds = _funds_list()
        data["fund_ids"] = [f.id for f in funds]
        session.state = "EXP_FUND"; session.state_data = data; session.save()
        listing = "\n".join(f"{i+1}. {f.name}" for i, f in enumerate(funds))
        return "Which <b>fund</b>? Reply with the number or part of the name:\n" + listing
    if st == "EXP_FUND":
        from departments.models import Department
        dept = None
        ids = data.get("fund_ids") or []
        if text.strip().isdigit() and ids:
            i = int(text.strip()) - 1
            if 0 <= i < len(ids):
                dept = Department.objects.filter(id=ids[i]).first()
        if not dept:
            dept = Department.objects.filter(name__icontains=text.strip()).first()
        if not dept:
            return "Couldn't find that fund — reply with the number or part of the name."
        data["fund_id"] = dept.id; data["fund_name"] = dept.name
        session.state = "EXP_DESC"; session.state_data = data; session.save()
        return f"Fund: <b>{dept.name}</b>. Now a short <b>description</b>?"
    if st == "EXP_DESC":
        data["description"] = text.strip()[:200]
        session.state = "EXP_CLAIMANT"; session.state_data = data; session.save()
        return ("Who is being <b>paid</b> (the claimant)? Type their name, "
                "or send <b>-</b> to skip.")
    if st == "EXP_CLAIMANT":
        raw = text.strip()
        if raw in ("-", "/skip", "skip"):
            data["claimant"] = ""; data["member_id"] = None
        else:
            data["claimant"] = raw[:120]
            member, ambiguous = _match_member(raw)
            if member:
                data["claimant"] = member.name
                data["member_id"] = member.id
            else:
                data["member_id"] = None
        session.state = "EXP_METHOD"; session.state_data = data; session.save()
        note = ""
        if data.get("member_id"):
            note = f"Matched member <b>{data['claimant']}</b>. "
        return (note + "How was it <b>paid</b>?\n"
                "1. Cash\n2. M-Pesa\n3. Bank / cheque")
    if st == "EXP_METHOD":
        from cashbook.models import Expense
        choice = text.strip().lower()
        method_map = {"1": "CASH", "cash": "CASH",
                      "2": "MPESA", "mpesa": "MPESA", "m-pesa": "MPESA",
                      "3": "BANK", "bank": "BANK", "cheque": "CHEQUE"}
        method = method_map.get(choice)
        if not method:
            return "Reply 1 (cash), 2 (M-Pesa) or 3 (bank/cheque)."
        data["method"] = method
        session.state_data = data; session.save()
        # M-Pesa / bank payments often carry a transaction charge — ask for it
        if method in ("MPESA", "BANK", "CHEQUE"):
            session.state = "EXP_CHARGE"; session.save()
            return ("Any <b>transaction charge</b> on this payment? Send the amount "
                    "(e.g. 30), or <b>0</b> / <b>-</b> if none.")
        data["charge"] = "0"
        session.state = "EXP_CONFIRM"; session.state_data = data; session.save()
        return _expense_summary(data)
    if st == "EXP_CHARGE":
        raw = text.strip().replace(",", "")
        if raw in ("-", "0", "none", "no"):
            data["charge"] = "0"
        else:
            try:
                c = Decimal(raw)
                if c < 0:
                    raise InvalidOperation
                data["charge"] = str(c)
            except (InvalidOperation, ValueError):
                return "Send the charge amount (e.g. 30) or 0 if none."
        session.state = "EXP_CONFIRM"; session.state_data = data; session.save()
        return _expense_summary(data)
    if st == "EXP_CONFIRM":
        if text.strip().lower() not in ("yes", "y"):
            session.reset_flow(); session.save()
            return "Cancelled."
        return _create_expense(session, data)
    return None


def _expense_summary(data):
    lines = ["Confirm expense:",
             f"Amount: {_money(data['amount'])}",
             f"Fund: {data['fund_name']}",
             f"Description: {data['description']}"]
    if data.get("claimant"):
        tag = " (member)" if data.get("member_id") else ""
        lines.append(f"Paid to: {data['claimant']}{tag}")
    method_lbl = {"CASH": "Cash", "MPESA": "M-Pesa", "BANK": "Bank", "CHEQUE": "Cheque"}
    lines.append(f"Method: {method_lbl.get(data.get('method'), data.get('method'))}")
    if Decimal(data.get("charge", "0")) > 0:
        lines.append(f"Transaction charge: {_money(data['charge'])} (posted to LCB)")
    lines.append("\nReply <b>yes</b> to record (PENDING approval) or <b>no</b> to cancel.")
    return "\n".join(lines)


def _create_expense(session, data):
    from cashbook.models import Expense
    from departments.models import Department
    from core.models import entry_blocked
    from django.contrib.auth.models import User
    date = dt.date.today()
    blocked = entry_blocked(date)
    if blocked:
        session.reset_flow(); session.save()
        return f"{blocked} — the expense was not recorded."
    dept = Department.objects.filter(id=data["fund_id"]).first()
    # attribute to the Telegram user who raised it (per-user PIN), else fallback
    user = (session.user if session.user_id else None) \
        or User.objects.filter(groups__name="Treasurer").first() \
        or User.objects.filter(is_superuser=True).first()
    method = data.get("method", "CASH")
    exp = Expense.objects.create(
        date=date, department=dept, description=data["description"],
        amount=Decimal(data["amount"]), category=Expense.Category.OTHER,
        method=method, status=Expense.Status.PENDING,
        claimant=data.get("claimant") or "Telegram",
        voucher_no=f"TG-{session.chat_id}-{int(timezone.now().timestamp())}",
        recorded_by=user)
    extra = ""
    # a transaction charge is its own bank-charge expense, posted to LCB
    charge = Decimal(data.get("charge", "0") or "0")
    if charge > 0:
        lcb = (Department.objects.filter(name__icontains="LCB").first()
               or Department.objects.filter(name__icontains="Local Church Budget").first()
               or dept)
        Expense.objects.create(
            date=date, department=lcb, description=f"Bank/M-Pesa charge — {data['description']}",
            amount=charge, category=Expense.Category.BANK_CHARGE, method=method,
            status=Expense.Status.PENDING, claimant=data.get("claimant") or "Telegram",
            voucher_no=f"TG-{session.chat_id}-chg-{int(timezone.now().timestamp())}",
            recorded_by=user)
        extra = f" A charge of {_money(charge)} was posted to {lcb.name}."
    who = f" by {user.get_full_name() or user.username}" if user else ""
    session.reset_flow(); session.save()
    return (f"✅ Recorded expense #{exp.id} ({_money(exp.amount)}, {dept.name}){who} "
            f"as <b>PENDING</b>.{extra} A treasurer must approve it in the web app.")


# ----------------------------------------------------------------------------- envelope flow
def _tg_envelope_funds(cfg):
    """The funds offered for envelope entry: the configured set, or — if none is
    configured — the active top-level funds."""
    from departments.models import Department
    qs = cfg.telegram_envelope_funds.filter(active=True).order_by("name")
    funds = list(qs)
    if not funds:
        funds = list(Department.objects.filter(active=True, parent__isnull=True)
                     .order_by("name")[:40])
    return funds


def _start_envelope(session, cfg):
    if not cfg.telegram_envelope_enabled:
        return "Recording envelopes from Telegram is switched off."
    from core.utils import sabbath_of
    sab = sabbath_of(dt.date.today())
    session.state = "ENV_SABBATH"
    session.state_data = {}
    session.save()
    return ("Recording an <b>envelope</b>.\n"
            f"Which <b>Sabbath</b>? Send a date (YYYY-MM-DD), or <b>-</b> for the "
            f"current Sabbath ({sab:%d %b %Y}).")


def _envelope_step(session, text, cfg):
    from decimal import Decimal, InvalidOperation
    from core.utils import sabbath_of
    st = session.state
    data = session.state_data or {}
    raw = text.strip()

    if st == "ENV_SABBATH":
        if raw in ("-", "today", "/skip"):
            sab = sabbath_of(dt.date.today())
        else:
            try:
                sab = sabbath_of(dt.date.fromisoformat(raw))
            except ValueError:
                return "Send the Sabbath as YYYY-MM-DD (e.g. 2026-06-13), or - for this week."
        data["date"] = sab.isoformat()
        session.state = "ENV_MEMBER"; session.state_data = data; session.save()
        return f"Sabbath: <b>{sab:%d %b %Y}</b>.\nWhose envelope is it? Type the <b>member's name</b>."

    if st == "ENV_MEMBER":
        member, ambiguous = _match_member(raw)
        if ambiguous:
            return "Several members match that — type more of the name to narrow it down."
        if not member:
            if cfg.telegram_allow_new_member:
                from members.models import Member
                member = Member.objects.create(name=raw[:120], source=Member.Source.MANUAL)
            else:
                return (f"No member matches “{raw}”. Try another spelling, or ask a "
                        f"treasurer to add them in the app. (Creating new members from "
                        f"Telegram is turned off.)")
        data["member_id"] = member.id
        data["member_name"] = member.name
        funds = _tg_envelope_funds(cfg)
        data["fund_ids"] = [f.id for f in funds]
        data["fund_names"] = [f.name for f in funds]
        data["idx"] = 0
        data["lines"] = []
        session.state = "ENV_AMT"; session.state_data = data; session.save()
        return (f"Member: <b>{member.name}</b>.\nNow the amount per fund — send <b>0</b> or "
                f"<b>-</b> to skip a fund.\n\nAmount for <b>{data['fund_names'][0]}</b>?")

    if st == "ENV_AMT":
        idx = data.get("idx", 0)
        names = data.get("fund_names", [])
        ids = data.get("fund_ids", [])
        if raw in ("-", "0", "skip", "/skip", "no", "none"):
            amt = Decimal("0")
        else:
            try:
                amt = Decimal(raw.replace(",", ""))
                if amt < 0:
                    raise InvalidOperation
            except (InvalidOperation, ValueError):
                return f"Send a number for <b>{names[idx]}</b> (e.g. 2000), or - to skip."
        if amt > 0:
            data.setdefault("lines", []).append([ids[idx], str(amt)])
        idx += 1
        data["idx"] = idx
        if idx < len(ids):
            session.state_data = data; session.save()
            return f"Amount for <b>{names[idx]}</b>?"
        # done collecting
        if not data.get("lines"):
            session.reset_flow(); session.save()
            return "No amounts entered — nothing to record. Cancelled."
        if cfg.telegram_envelope_confirm:
            session.state = "ENV_CONFIRM"; session.state_data = data; session.save()
            return _envelope_summary(data, cfg)
        return _create_envelope(session, data, cfg)

    if st == "ENV_CONFIRM":
        if raw.lower() not in ("yes", "y"):
            session.reset_flow(); session.save()
            return "Cancelled."
        return _create_envelope(session, data, cfg)
    return None


def _envelope_summary(data, cfg):
    from decimal import Decimal
    names = {str(i): n for i, n in zip(data["fund_ids"], data["fund_names"])}
    sab = dt.date.fromisoformat(data["date"])
    total = sum((Decimal(a) for _, a in data["lines"]), Decimal(0))
    lines = [f"Confirm envelope — <b>{sab:%d %b %Y}</b>",
             f"Member: {data['member_name']}"]
    for fid, amt in data["lines"]:
        lines.append(f"  {names.get(str(fid), fid)}: {_money(amt)}")
    chan = "Bank / already given" if cfg.telegram_envelope_channel == "BANK" else "Cash"
    lines.append(f"Channel: {chan}")
    lines.append(f"<b>Total: {_money(total)}</b>")
    lines.append("\nReply <b>yes</b> to record, or <b>no</b> to cancel.")
    return "\n".join(lines)


def _create_envelope(session, data, cfg):
    from decimal import Decimal
    from departments.models import Department
    from members.models import Member
    from core.models import entry_blocked
    from django.contrib.auth.models import User
    from django.utils import timezone
    from envelopes.views import _save_envelope
    date = dt.date.fromisoformat(data["date"])
    blocked = entry_blocked(date)
    if blocked:
        session.reset_flow(); session.save()
        return f"{blocked} — the envelope was not recorded."
    member = Member.objects.filter(id=data.get("member_id")).first()
    fund_by_id = {d.id: d for d in Department.objects.filter(id__in=[int(f) for f, _ in data["lines"]])}
    lines = [(fund_by_id[int(fid)], Decimal(amt)) for fid, amt in data["lines"]
             if int(fid) in fund_by_id]
    if not lines:
        session.reset_flow(); session.save()
        return "Those funds are no longer available — cancelled."
    user = (session.user if session.user_id else None) \
        or User.objects.filter(groups__name="Treasurer").first() \
        or User.objects.filter(is_superuser=True).first()
    receipt = f"TG{session.chat_id}-{int(timezone.now().timestamp())}"
    env = _save_envelope(date=date, name=member.name if member else (data.get("member_name") or ""),
                         receipt=receipt, channel=cfg.telegram_envelope_channel,
                         lines=lines, member=member, user=user, cfg=cfg)
    who = f" by {user.get_full_name() or user.username}" if user else ""
    session.reset_flow(); session.save()
    return (f"✅ Recorded envelope #{env.id} for <b>{member.name if member else data.get('member_name')}</b> "
            f"({_money(env.total)}) on {date:%d %b %Y}{who}. It's in the books and will appear in "
            f"reports and reconciliation.")


def _format_assistant(ans, cfg):
    """Render the assistant's answer (string or dict with text/rows/note/link)
    into Telegram HTML."""
    if ans is None:
        return ""
    if isinstance(ans, str):
        return ans
    if isinstance(ans, tuple):
        ans = ans[0] if ans else ""
        return ans if isinstance(ans, str) else ""
    if not isinstance(ans, dict):
        return str(ans)
    parts = [ans.get("text", "").strip()]
    for row in ans.get("rows", []) or []:
        try:
            label, value = row
            parts.append(f"• {label}: <b>{value}</b>")
        except (ValueError, TypeError):
            continue
    if ans.get("note"):
        parts.append(f"<i>{ans['note']}</i>")
    link = ans.get("link")
    if link and link.startswith("/"):
        parts.append(_app_link(link, ans.get("link_label") or "Open report", cfg=cfg))
    return "\n".join(p for p in parts if p)


# ----------------------------------------------------------------------------- dispatch
def handle_update(update):
    """Process one Telegram update dict. Returns a list of {chat_id, text}."""
    msg = update.get("message") or update.get("edited_message") or {}
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    text = (msg.get("text") or "").strip()
    if chat_id is None or not text:
        return []
    cfg = _cfg()
    if not cfg.telegram_active:
        return [{"chat_id": chat_id, "text": "The treasury bot is currently switched off."}]

    session = _session(chat_id)
    low = text.lower()

    # Always-available controls
    if low in ("/lock", "/logout"):
        session.authenticated_until = None
        session.reset_flow(); session.save()
        return [{"chat_id": chat_id, "text": "🔒 Chat locked. Send your PIN to unlock."}]

    # PIN gate
    if not session.is_authenticated():
        from core.models import TelegramProfile
        # personal PIN first (identifies the user), then the shared fallback PIN
        user = TelegramProfile.user_for_pin(text)
        shared = (cfg.telegram_pin or "1234").strip()
        if user or (text.strip() and text.strip() == shared):
            session.user = user
            session.authenticated_until = timezone.now() + dt.timedelta(
                minutes=cfg.telegram_session_minutes or 30)
            session.reset_flow(); session.save()
            who = f" Signed in as <b>{user.get_full_name() or user.username}</b>." if user else ""
            return [{"chat_id": chat_id, "text": f"🔓 Unlocked.{who}\n\n" + HELP}]
        return [{"chat_id": chat_id,
                 "text": "🔐 Please enter your PIN to continue."}]

    # Authenticated --------------------------------------------------------
    if low in ("/cancel",):
        session.reset_flow(); session.save()
        return [{"chat_id": chat_id, "text": "Cancelled."}]

    # mid-flow (expense entry)
    if session.state.startswith("EXP_"):
        if low == "/cancel":
            session.reset_flow(); session.save()
            return [{"chat_id": chat_id, "text": "Cancelled."}]
        reply = _expense_step(session, text)
        if reply is not None:
            return [{"chat_id": chat_id, "text": reply}]

    # mid-flow (envelope entry)
    if session.state.startswith("ENV_"):
        reply = _envelope_step(session, text, cfg)
        if reply is not None:
            return [{"chat_id": chat_id, "text": reply}]

    if low in ("/start", "/help"):
        return [{"chat_id": chat_id, "text": HELP}]
    if low == "/expense":
        return [{"chat_id": chat_id, "text": _start_expense(session)}]
    if low == "/envelope":
        return [{"chat_id": chat_id, "text": _start_envelope(session, cfg)}]
    if low == "/summary":
        return [{"chat_id": chat_id, "text": _do_summary()}]
    if low == "/trust":
        return [{"chat_id": chat_id, "text": _do_trust()}]
    if low in ("/pending", "/receipt", "/receipts"):
        return [_do_pending(chat_id)]
    if low.startswith(("/member", "/case", "/benevolent", "/ben", "/scheme",
                       "/arrears")):
        from core.modules import is_on
        if not is_on("benevolent"):
            return [{"chat_id": chat_id, "text": (
                "The Benevolent module is switched off for this church "
                "(Settings → Modules).")}]
    if low.startswith("/member"):
        return [{"chat_id": chat_id, "text": _do_member(text[7:].strip())}]
    if low.startswith("/case"):
        return [_do_case(chat_id, text[5:].strip())]
    if low in ("/benevolent", "/ben", "/scheme"):
        return [{"chat_id": chat_id, "text": _do_benevolent()}]
    if low.startswith("/arrears"):
        return [{"chat_id": chat_id, "text": _do_arrears(text[8:].strip())}]
    if low == "/today":
        return [{"chat_id": chat_id, "text": _do_today()}]
    if low.startswith("/balance"):
        return [{"chat_id": chat_id, "text": _do_balance(text[8:].strip())}]

    # free text -> natural-language assistant (read-only). When the LLM is
    # enabled in settings the assistant answers conversationally; otherwise it
    # falls back to the rule-based responder.
    try:
        from core.services.assistant import answer
        ans = answer(text, user=session.user)
        reply = _format_assistant(ans, cfg)
        hint = "" if cfg.llm_enabled else "\n\n<i>Tip: try /summary, /trust, /today or /expense.</i>"
        return [{"chat_id": chat_id, "text": (reply or "I didn't catch that.") + hint}]
    except Exception:
        return [{"chat_id": chat_id, "text": "Try /help for what I can do."}]


def process_and_reply(update):
    """Handle an update and actually send the replies. Returns count sent."""
    cfg = _cfg()
    sent = 0
    for r in handle_update(update):
        if r.get("document") is not None:
            ok, _ = send_document(r["chat_id"], r.get("filename", "file.pdf"),
                                  r["document"], r.get("caption", ""), cfg)
        else:
            ok, _ = send_message(r["chat_id"], r["text"], cfg)
        sent += 1 if ok else 0
    return sent
