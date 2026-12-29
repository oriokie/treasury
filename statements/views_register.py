"""Bank Statement Register views — the bank's own record, kept separately."""
import datetime as dt
from decimal import Decimal
from itertools import islice

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from core.permissions import DataEntryRequiredMixin, ReadAccessMixin
from core.roles import can_enter_data
from core.utils import default_to_current_month

from .models import BankAccount
from .models_register import RegisterException, StatementRegisterImport
from .services import register as reg_svc


def _account(request):
    """The account being viewed. Most churches have one; the picker only
    matters where there are several."""
    acc_id = request.POST.get("account") or request.GET.get("account")
    if acc_id:
        if not (acc_id.isascii() and acc_id.isdigit() and len(acc_id) <= 19
                and int(acc_id) < 2 ** 63):
            return None
        return BankAccount.objects.filter(pk=acc_id).first()
    return BankAccount.objects.order_by("id").first()


def _statement_page(rows, number, count, size=100):
    """Keep only the requested page. Search needs a pass to count its hits."""
    if count is not None:
        page = Paginator(range(count), size).get_page(number)
        page.object_list = list(islice(rows, max(0, page.start_index() - 1), page.end_index()))
        return page

    # A search can match any row. Retain the last page too, to preserve
    # get_page's fallback for an out-of-bounds page without rerunning it.
    try:
        requested = int(number)
    except (ValueError, TypeError):
        requested = 1
    selected, last, total = [], [], 0
    for row in rows:
        if total % size == 0:
            last = []
            if total // size + 1 == requested:
                selected = last
        last.append(row)
        total += 1
    page = Paginator(range(total), size).get_page(number)
    page.object_list = selected if page.number == requested else last
    return page


class RegisterView(ReadAccessMixin, View):
    """The running bank statement: every line the bank ever sent, in order,
    with a running balance beside the bank's own."""
    template_name = "statements/register.html"

    def get(self, request):
        account = _account(request)
        if account is None:
            return render(request, self.template_name, {"no_account": True})

        start, end = default_to_current_month(request, from_param="start",
                                              to_param="end")
        q = (request.GET.get("q") or "").strip()
        opening = reg_svc._opening_before(account, start, end=end)
        rows = reg_svc.window_rows(account, start=start, end=end, opening=opening)
        needle = q.lower()
        export = request.GET.get("export")
        if export in ("csv", "xlsx"):
            return self._export(account, rows, opening, needle, export, start, end)

        summary = reg_svc.summary(account, start=start, end=end)
        if needle:
            rows = (row for row in rows if reg_svc.matches_search(row["line"], needle))
        page = _statement_page(rows, request.GET.get("page"),
                               None if needle else summary["lines"])

        today = dt.date.today()
        params = request.GET.copy()
        params["account"] = str(account.pk)
        params["start"] = start.isoformat() if start else ""
        params["end"] = end.isoformat() if end else ""
        return render(request, self.template_name, {
            "register_params": params,
            "today": today.isoformat(), "month_start": today.replace(day=1).isoformat(),
            "account": account,
            "accounts": BankAccount.objects.all(),
            "opening": opening,
            "closing": opening + summary["balance"],
            "page_obj": page, "rows": page.object_list,
            "row_count": page.paginator.count,
            "summary": summary,
            "start": start, "end": end, "q": q,
            "needs_opening": summary["needs_opening"],
            "date_default_applied": not request.GET,
        })

    def post(self, request):
        """Set the register's opening balance."""
        account = _account(request)
        if account is None:
            return redirect("bank_register")
        # Read-gated class (Auditors included), but this writes the figure the
        # whole running balance is measured from. See ReconciliationDetailView.
        if not can_enter_data(request.user):
            messages.error(request, "You don't have permission to set the "
                                    "register's opening balance.")
            return redirect(f"/bank-register/?account={account.pk}")
        if request.POST.get("action") == "remove_duplicates":
            from statements.services.register import remove_duplicate_lines
            n = remove_duplicate_lines(account)
            messages.success(request, f"Removed {n} duplicate line{'s' if n != 1 else ''} "
                                      f"from the register.")
            return redirect(f"/bank-register/?account={account.pk}")
        raw = (request.POST.get("register_opening_balance") or "").strip()
        raw_date = (request.POST.get("register_opening_date") or "").strip()
        from decimal import InvalidOperation
        from django.utils.dateparse import parse_date
        try:
            account.register_opening_balance = Decimal(raw) if raw else None
        except InvalidOperation:
            messages.error(request, "That opening balance isn't a number.")
            return redirect(f"/bank-register/?account={account.pk}")
        account.register_opening_date = parse_date(raw_date) if raw_date else None
        account.save(update_fields=["register_opening_balance",
                                    "register_opening_date"])
        messages.success(
            request, "Opening balance saved. The running balance now starts from it.")
        return redirect(f"/bank-register/?account={account.pk}")

    def _export(self, account, rows, opening, needle, fmt, start, end):
        """Download the register — the whole filtered window, not just the page
        being looked at, because someone exporting a statement wants the
        statement, not a screenshot of it."""
        from reports.exports import csv_response, xlsx_response

        header = ["Date", "Narration", "Payer", "Phone", "Reference",
                  "In", "Out", "Running balance", "Bank's own balance", "Drift"]

        def output():
            yield [start.isoformat() if start else "", "OPENING BALANCE", "", "", "",
                   "", "", opening, "", ""]
            closing = opening
            for row in rows:
                closing = row["running"]
                line = row["line"]
                if not reg_svc.matches_search(line, needle):
                    continue
                yield [
                    line.date.isoformat(), line.raw_narration or "", line.payer_name or "",
                    line.payer_phone or "", line.dedup_key, line.credit or "", line.debit or "",
                    row["running"], line.bank_balance if line.bank_balance is not None else "",
                    row["drift"] or "",
                ]
            yield ["", "CLOSING BALANCE", "", "", "", "", "", closing, "", ""]

        span = ""
        if start and end:
            span = f"_{start:%Y%m%d}-{end:%Y%m%d}"
        stem = f"bank_register_{account.name.replace(' ', '_')}{span}"

        if fmt == "csv":
            return csv_response(f"{stem}.csv", header, output())
        from core.models import SiteConfig
        return xlsx_response(
            f"{stem}.xlsx", header, output(),
            title=f"Bank statement register — {account.name}"
                  + (f" ({start:%d %b %Y} – {end:%d %b %Y})" if start and end else ""),
            church=SiteConfig.get().church_name)


class RegisterImportView(DataEntryRequiredMixin, View):
    """Import a bank file into the register.

    Deliberately its OWN import, not a reuse of the ledger importer's screen —
    because they do genuinely different things and conflating them is how
    someone double-posts a month. This one asserts nothing about the money, so
    it is safe to re-run over any period, as often as you like: re-importing
    January every month adds only what is new.
    """
    right = "import_statements"
    template_name = "statements/register_import.html"

    def get(self, request):
        return render(request, self.template_name, {
            "accounts": BankAccount.objects.all(),
            "account": _account(request),
            "recent": StatementRegisterImport.objects.select_related(
                "account", "uploaded_by")[:10],
        })

    def post(self, request):
        # purge a same-day register upload (a wrong file / wrong account)
        purge_id = request.POST.get("purge")
        if purge_id:
            imp = get_object_or_404(StatementRegisterImport.objects.select_related("account"),
                                    pk=purge_id)
            try:
                result = reg_svc.purge_import(imp, user=request.user)
                messages.success(
                    request,
                    f"Upload undone — {result['lines_removed']} line(s) removed"
                    + (f", {result['exceptions_removed']} exception(s) cleared"
                       if result['exceptions_removed'] else "") + ".")
                # the exception picture changed; re-check
                if imp.account_id:
                    reg_svc.recheck(imp.account)
            except ValidationError as e:
                messages.error(request, "; ".join(e.messages))
            back = f"?account={imp.account_id}" if imp.account_id else ""
            return redirect(f"/bank-register/import/{back}")

        account = _account(request)
        f = request.FILES.get("file")
        if account is None:
            messages.error(request, "Add a bank account first.")
            return redirect("bank_register_import")
        if not f:
            messages.error(request, "Choose a statement file (.csv, .xls or .xlsx).")
            return redirect("bank_register_import")
        try:
            imp = reg_svc.import_file(
                account, path_or_bytes=f.read(), filename=f.name,
                user=request.user, notes=(request.POST.get("notes") or ""))
        except ValueError as e:
            messages.error(request, str(e))
            return redirect("bank_register_import")
        except Exception:  # noqa: BLE001
            from core.utils import log_exception
            log_exception("statements/views_register.py")
            messages.error(request, "Could not read that file.")
            return redirect("bank_register_import")

        msg = (f"{imp.lines_added} new line(s) added"
               f"{f' from {imp.period_start:%d %b %Y} to {imp.period_end:%d %b %Y}' if imp.period_start else ''}. "
               f"{imp.duplicates_skipped} already in the register (skipped).")
        if imp.rows_failed:
            msg += f" {imp.rows_failed} row(s) could not be read."
        messages.success(request, msg)

        # Importing new bank lines is exactly the moment the exception picture
        # changes — so re-check straight away rather than making someone
        # remember to.
        result = reg_svc.recheck(account)
        if result["opened"] or result["auto_closed"]:
            messages.info(
                request,
                f"Exceptions re-checked: {result['opened']} new, "
                f"{result['auto_closed']} closed automatically, "
                f"{result['open']} still open.")
        return redirect(f"/bank-register/?account={account.pk}")


class RegisterExceptionsView(ReadAccessMixin, View):
    """Where the bank's record and ours disagree."""
    template_name = "statements/register_exceptions.html"

    def get(self, request):
        account = _account(request)
        if account is None:
            return render(request, self.template_name, {"no_account": True})

        f_kind = request.GET.get("kind") or ""
        f_status = request.GET.get("status", RegisterException.Status.OPEN)
        qs = (RegisterException.objects.filter(account=account)
              .select_related("line", "transaction__department")
              .only("kind", "date", "amount", "ref", "detail", "status", "resolution",
                    "line__credit", "transaction__department__name"))
        if f_kind:
            qs = qs.filter(kind=f_kind)
        if f_status:
            qs = qs.filter(status=f_status)

        page = Paginator(qs, 50).get_page(request.GET.get("page"))
        from departments.models import Department
        from statements.services import exceptions_intake as ei
        rows = []
        writable = can_enter_data(request.user)
        for exc in page.object_list:
            choices = ei.applicable_dispositions(exc) if writable and exc.is_open else ()
            rows.append({"exc": exc, "can_charge": ei.BANK_CHARGE in choices,
                         "dispositions": [(d, ei.DISPOSITIONS[d]) for d in choices]})
        unchecked = reg_svc.unverifiable(account).only(
            "date", "amount", "reference", "department__name", "member__name")
        unchecked_page = Paginator(unchecked, 50).get_page(request.GET.get("unchecked"))
        return render(request, self.template_name, {
            "account": account,
            "accounts": BankAccount.objects.all(),
            "page_obj": page, "exceptions": page.object_list,
            "rows": rows,
            "kinds": RegisterException.Kind.choices,
            "statuses": RegisterException.Status.choices,
            "f_kind": f_kind, "f_status": f_status,
            "summary": reg_svc.exception_counts(account),
            "unverifiable": unchecked_page.object_list,
            "unchecked_page": unchecked_page,
            "funds": Department.objects.filter(active=True).select_related(None).only("name").order_by("name"),
            "dispositions": ei.DISPOSITIONS,
        })

    def post(self, request):
        account = _account(request)
        if account is None:
            return redirect("bank_register_exceptions")
        # Every branch below writes: it re-opens/closes exception rows, or
        # closes an exception outright. The class gate is read-only (Auditors
        # included), and only the two `take_to_books` branches checked — so an
        # auditor could close the very bank discrepancies they exist to
        # scrutinise. One guard at the door covers all four; the checks inside
        # `_take_single`/`_bulk_take` stay as belt-and-braces.
        if not can_enter_data(request.user):
            messages.error(request, "You don't have permission to change "
                                    "register exceptions.")
            return redirect(f"/bank-register/exceptions/"
                            f"?account={account.pk if account else ''}")
        if request.POST.get("recheck"):
            result = reg_svc.recheck(account)
            messages.success(
                request,
                f"Checked. {result['matched']} statement line(s) matched a "
                f"transaction. {result['opened']} new exception(s), "
                f"{result['auto_closed']} closed automatically, "
                f"{result['open']} open now.")
            return redirect(f"/bank-register/exceptions/?account={account.pk}")

        exc_id = request.POST.get("resolve")
        if exc_id:
            exc = get_object_or_404(RegisterException, pk=exc_id, account=account)
            reason = (request.POST.get("resolution") or "").strip()
            if not reason:
                messages.error(request, "Say what the explanation is — an exception "
                                        "closed without one teaches the next person "
                                        "nothing.")
            else:
                reg_svc.resolve(exc, user=request.user, resolution=reason,
                                ignore=bool(request.POST.get("ignore")))
                messages.success(request, "Exception closed.")
            return redirect(f"/bank-register/exceptions/?account={account.pk}")

        # take a SINGLE exception to the books with a chosen disposition
        take_id = request.POST.get("take_to_books")
        if take_id:
            return self._take_single(request, account, take_id)

        # bulk: one disposition applied to several selected exceptions
        if request.POST.get("bulk_take"):
            return self._bulk_take(request, account)

        return redirect(f"/bank-register/exceptions/?account={account.pk}")

    def _take_single(self, request, account, take_id):
        if not can_enter_data(request.user):
            messages.error(request, "You do not have permission to take entries to "
                                    "the books.")
            return redirect(f"/bank-register/exceptions/?account={account.pk}")
        from statements.services import exceptions_intake as ei
        from departments.models import Department
        exc = get_object_or_404(RegisterException, pk=take_id, account=account)
        disposition = request.POST.get("disposition") or ""
        note = (request.POST.get("note") or "").strip()
        dept = None
        if request.POST.get("department"):
            dept = Department.objects.filter(pk=request.POST["department"]).first()
        linked = request.POST.getlist("linked_transaction_ids")
        try:
            result = ei.take_to_books(
                exc, disposition=disposition, user=request.user, account=account,
                note=note, department=dept, linked_transaction_ids=linked)
            messages.success(request, result["message"])
        except ei.DispositionNotApplicable as e:
            messages.error(request, "; ".join(e.messages))
        except ValidationError as e:
            messages.error(request, "; ".join(e.messages))
        return redirect(f"/bank-register/exceptions/?account={account.pk}")

    def _bulk_take(self, request, account):
        if not can_enter_data(request.user):
            messages.error(request, "You do not have permission to take entries to "
                                    "the books.")
            return redirect(f"/bank-register/exceptions/?account={account.pk}")
        from statements.services import exceptions_intake as ei
        from departments.models import Department
        ids = request.POST.getlist("selected")
        disposition = request.POST.get("bulk_disposition") or ""
        note = (request.POST.get("bulk_note") or "").strip()
        dept = None
        if request.POST.get("bulk_department"):
            dept = Department.objects.filter(pk=request.POST["bulk_department"]).first()
        if not ids:
            messages.error(request, "Select at least one exception to act on.")
            return redirect(f"/bank-register/exceptions/?account={account.pk}")
        if disposition not in ei.DISPOSITIONS:
            messages.error(request, "Choose what to do with the selected exceptions.")
            return redirect(f"/bank-register/exceptions/?account={account.pk}")
        if disposition == ei.BANK_CHARGE and dept is None:
            messages.error(request, "Choose the fund the bank charges should be "
                                    "posted to.")
            return redirect(f"/bank-register/exceptions/?account={account.pk}")

        exceptions = list(RegisterException.objects.filter(
            pk__in=ids, account=account).select_related("line"))
        outcome = ei.bulk_take_to_books(
            exceptions, disposition=disposition, user=request.user,
            account=account, note=note, department=dept)

        done, skipped = outcome["done"], outcome["skipped"]
        if done:
            messages.success(
                request, f"{len(done)} exception(s) taken to the books as "
                         f"'{ei.DISPOSITIONS[disposition].split(' — ')[0]}'.")
        if skipped:
            detail = "; ".join(
                f"{e.date} {e.amount:,.2f} — {reason}" for e, reason in skipped[:10])
            more = "" if len(skipped) <= 10 else f" (+{len(skipped)-10} more)"
            messages.warning(
                request, f"{len(skipped)} skipped because the disposition did not "
                         f"fit: {detail}{more}.")
        if not done and not skipped:
            messages.info(request, "Nothing to do.")
        return redirect(f"/bank-register/exceptions/?account={account.pk}")
