import datetime as dt
from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError

from django.contrib import messages
from django.http import HttpResponseBadRequest
from django.shortcuts import render, redirect, get_object_or_404
from django.views import View

from core.permissions import ReadAccessMixin, TreasurerRequiredMixin
from core.utils import parse_period
from .models import Account, JournalEntry, JournalLine
from .services import posting


class ChartOfAccountsView(ReadAccessMixin, View):
    template_name = "ledger/chart.html"

    def get(self, request):
        groups = []
        for value, label in Account.Type.choices:
            accts = Account.objects.filter(type=value).order_by("code")
            if accts:
                groups.append({"label": label, "type": value, "accounts": accts})
        return render(request, self.template_name,
                      {"groups": groups, "ready": posting.chart_ready()})


class TrialBalanceView(ReadAccessMixin, View):
    template_name = "ledger/trial_balance.html"

    def get(self, request):
        start, end = parse_period(request)
        rows, totals = posting.trial_balance(start, end)
        if request.GET.get("export") in ("csv", "xlsx"):
            from reports.exports import csv_response, xlsx_response
            from core.models import SiteConfig
            header = ["Code", "Account", "Type", "Debit", "Credit"]
            data = [[r["account"].code, r["account"].name, r["account"].get_type_display(),
                     r["debit"], r["credit"]] for r in rows]
            data.append(["", "TOTALS", "", totals["debit"], totals["credit"]])
            fn = f"trial_balance_{end}"
            if request.GET.get("export") == "xlsx":
                return xlsx_response(fn + ".xlsx", header, data, title="Trial Balance",
                                     church=SiteConfig.get().church_name)
            return csv_response(fn + ".csv", header, data)
        return render(request, self.template_name, {
            "rows": rows, "totals": totals, "start": start, "end": end,
            "balanced": totals["debit"] == totals["credit"], "ready": posting.chart_ready()})


class GeneralLedgerView(ReadAccessMixin, View):
    template_name = "ledger/general_ledger.html"

    def get(self, request):
        start, end = parse_period(request)
        accounts = Account.objects.filter(active=True).order_by("code")
        code = request.GET.get("account") or (accounts.first().code if accounts else None)
        account = Account.objects.filter(code=code).first()
        rows = posting.ledger_for(account, start, end) if account else []
        return render(request, self.template_name, {
            "accounts": accounts, "account": account, "rows": rows,
            "start": start, "end": end})


class JournalView(ReadAccessMixin, View):
    template_name = "ledger/journal.html"

    def get(self, request):
        start, end = parse_period(request)
        entries = (JournalEntry.objects.filter(date__gte=start, date__lte=end)
                   .prefetch_related("lines__account").order_by("-date", "-id"))
        if request.GET.get("export") in ("csv", "xlsx"):
            from reports.exports import csv_response, xlsx_response
            from core.models import SiteConfig
            header = ["JV #", "Date", "Source", "Account", "Memo", "Debit", "Credit"]
            def export_rows():
                # Export the whole selected period, not just the first 2,000
                # entries. Prefetch in bounded batches instead of retaining
                # every entry and its associated lines in memory.
                for en in entries.iterator(chunk_size=500):
                    for ln in en.lines.all():
                        yield [en.number or "", en.date.isoformat(),
                               f"{en.source_type}#{en.source_id}" if en.source_id else en.source_type,
                               ln.account.name if ln.account else "",
                               en.memo or "", ln.debit or 0, ln.credit or 0]
            fn = f"general_journal_{start}_{end}"
            if request.GET.get("export") == "xlsx":
                return xlsx_response(fn + ".xlsx", header, export_rows(),
                    title=f"General journal {start} to {end}",
                    church=SiteConfig.get().church_name)
            return csv_response(fn + ".csv", header, export_rows())
        from django.core.paginator import Paginator
        page_obj = Paginator(entries, 200).get_page(request.GET.get("page"))
        return render(request, self.template_name,
                      {"entries": page_obj.object_list, "page_obj": page_obj,
                       "start": start, "end": end})


class JournalArchiveView(ReadAccessMixin, View):
    """Snapshots of journal entries taken just before they were replaced by a
    correction — see SiteConfig.archive_replaced_ledger_entries. The live
    ledger only ever shows the current, correct posting; this page is where
    'what did this entry say before it was corrected' can still be found."""
    template_name = "ledger/journal_archive.html"

    def get(self, request):
        from ledger.models import JournalEntryArchive
        from core.models import SiteConfig
        start, end = parse_period(request)
        archives = (JournalEntryArchive.objects.filter(date__gte=start, date__lte=end)
                    .order_by("-replaced_at", "-id"))
        from django.core.paginator import Paginator
        page_obj = Paginator(archives, 200).get_page(request.GET.get("page"))
        return render(request, self.template_name, {
            "archives": page_obj.object_list, "page_obj": page_obj,
            "start": start, "end": end,
            "archiving_on": SiteConfig.get().archive_replaced_ledger_entries})


class RebuildLedgerView(TreasurerRequiredMixin, View):
    def post(self, request):
        try:
            n = posting.rebuild()
        except posting.UnbalancedEntryError as exc:
            messages.error(request, f"Ledger rebuild cancelled. No changes saved. {exc}")
            return redirect("ledger_health")
        messages.success(request, f"General ledger rebuilt from source documents for open periods. Locked vouchers and "
                                  f"manual entries were preserved. {n} entries in the ledger.")
        return redirect(request.META.get("HTTP_REFERER") or "trial_balance")


class LedgerHealthView(ReadAccessMixin, View):
    """Proactive integrity monitoring: trial balance, unbalanced journals,
    orphan journals, missing source documents, duplicate postings/references,
    and funds out of balance — everything an internal audit would otherwise
    have to check by hand, run on demand instead of discovered during an
    audit."""
    template_name = "ledger/health.html"

    def get(self, request):
        from ledger.services.health import run_health_check
        r = run_health_check()
        # a "duplicate reference" that's actually a legitimate split gift
        # (Transaction.split_into — several rows from one payment, by design
        # sharing one mpesa_ref) isn't something to warn about; only count
        # towards the summary card and the overall picture the references
        # that are genuinely unexplained and worth a human's attention.
        r["duplicate_references_concerning"] = [
            d for d in r["duplicate_references"] if not d["likely_split"]]
        r["duplicate_references_split_count"] = (
            len(r["duplicate_references"]) - len(r["duplicate_references_concerning"]))
        all_clear = (r["trial_balance_balanced"] and r["accounting_equation"]["balanced"]
                     and not r["unbalanced_journals"] and not r["orphan_journals"]
                     and not any(r["missing_source_documents"].values())
                     and not r["source_review"]["count"] and r["chart_ready"]
                     and not r["duplicate_postings"] and not r["duplicate_references_concerning"]
                     and not r["funds_out_of_balance"])
        r["missing_posting_count"] = sum(len(rows) for rows in r["missing_source_documents"].values())
        r["more_missing"] = [
            (label, r["missing_source_documents"][key]) for key, label in (
                ("refunds", "Expense refunds"), ("transfers", "Fund transfers"),
                ("donations", "Asset donations"), ("depreciation", "Depreciation runs"),
                ("disposals", "Asset disposals"),
            ) if r["missing_source_documents"][key]
        ]
        r["missing_capped"] = any(len(rows) == 200 for rows in r["missing_source_documents"].values())
        r["all_clear"] = all_clear
        return render(request, self.template_name, r)


def _reconciliation_end(request):
    """Keep the existing all-entries view on a bare visit."""
    end = request.GET.get("end")
    return dt.date.fromisoformat(end) if end else None


class ReconciliationReportView(ReadAccessMixin, View):
    """Proves the general ledger ties to the fund reports: per fund, the balance
    per the fund engine vs the balance per the GL, plus the entity equation."""
    template_name = "ledger/reconciliation.html"

    def get(self, request):
        from decimal import Decimal
        from departments.models import Department
        from reports.services import balances
        try:
            end = _reconciliation_end(request)
        except ValueError:
            return HttpResponseBadRequest("Use a valid as-at date (YYYY-MM-DD).")
        eng = {r["department"].id: r for r in balances.department_summary(None, end, consolidated=False)}
        # Include historical funds: even an inactive fund with no source
        # movements may have a stray ledger-only balance.
        funds = list(Department.objects.order_by("is_trust", "name"))
        # One grouped aggregate for every fund, not a query pair per fund.
        # `fund_balances_from_ledger_bulk` was written for this page — its
        # docstring names it — but the page went on calling the single-fund
        # version in the loop below, so the cost grew with the fund list: four
        # queries per fund, 258 on a 59-fund register. The health check next
        # door has always used the bulk helper and stays flat, which is what
        # made the difference visible.
        gl_balances = posting.fund_balances_from_ledger_bulk([d.id for d in funds], end=end)
        rows, diffs = [], Decimal(0)
        for d in funds:
            engine_bal = posting._stored_cents(eng.get(d.id, {}).get("closing"))
            gl_bal = gl_balances.get(d.id, Decimal(0))
            diff = engine_bal - gl_bal
            diffs += abs(diff)
            if engine_bal == 0 and gl_bal == 0:
                continue
            rows.append({"fund": d, "engine": engine_bal, "ledger": gl_bal,
                         "diff": diff, "ok": diff == 0, "is_trust": d.is_trust})
        eq = posting.accounting_equation(end=end)
        if request.GET.get("export") in ("csv", "xlsx"):
            from reports.exports import csv_response, xlsx_response
            from core.models import SiteConfig
            header = ["Fund", "Type", "Per fund report", "Per general ledger", "Difference"]
            data = [[r["fund"].name, "Trust" if r["is_trust"] else "Local",
                     r["engine"], r["ledger"], r["diff"]] for r in rows]
            name = "ledger_reconciliation" + (f"_{end}" if end else "")
            title = "General ledger reconciliation" + (f" as at {end:%d %b %Y}" if end else "")
            if request.GET.get("export") == "xlsx":
                return xlsx_response(name + ".xlsx", header, data, title=title,
                    church=SiteConfig.get().church_name)
            return csv_response(name + ".csv", header, data)
        return render(request, self.template_name, {
            "end": end, "rows": rows, "all_tie": diffs == 0, "eq": eq,
            "ready": posting.chart_ready()})


class FundVarianceView(ReadAccessMixin, View):
    """Drill-down: list the actual entries causing a fund's engine-vs-ledger
    variance, so the treasurer can fix the specific records."""
    template_name = "ledger/fund_variance.html"

    def get(self, request, pk):
        from decimal import Decimal
        from departments.models import Department
        from reports.services import balances
        try:
            end = _reconciliation_end(request)
        except ValueError:
            return HttpResponseBadRequest("Use a valid as-at date (YYYY-MM-DD).")
        dept = get_object_or_404(Department, pk=pk)
        eng = {r["department"].id: r
               for r in balances.department_summary(None, end, consolidated=False)}
        engine_bal = posting._stored_cents(eng.get(dept.id, {}).get("closing"))
        gl_bal = posting.fund_balance_from_ledger(dept, end=end)
        issues = posting.fund_variance_detail(dept, end=end)
        explained = sum((i["amount"] for i in issues), Decimal(0))
        return render(request, self.template_name, {
            "end": end, "dept": dept, "engine": engine_bal, "ledger": gl_bal,
            "diff": engine_bal - gl_bal, "issues": issues,
            "explained": explained,
            "unexplained": (engine_bal - gl_bal) - explained})


from django.views.generic import CreateView, UpdateView
from django.urls import reverse_lazy
from .forms import AccountForm


class AccountCreate(TreasurerRequiredMixin, CreateView):
    model = Account
    form_class = AccountForm
    template_name = "ledger/account_form.html"
    success_url = reverse_lazy("chart_of_accounts")

    def form_valid(self, form):
        messages.success(self.request, f"Account {form.instance.code} added.")
        return super().form_valid(form)


class AccountUpdate(TreasurerRequiredMixin, UpdateView):
    model = Account
    form_class = AccountForm
    template_name = "ledger/account_form.html"
    success_url = reverse_lazy("chart_of_accounts")

    def form_valid(self, form):
        messages.success(self.request, f"Account {form.instance.code} updated.")
        return super().form_valid(form)


class AccountDelete(TreasurerRequiredMixin, View):
    def post(self, request, pk):
        acct = get_object_or_404(Account, pk=pk)
        if acct.system_key:
            messages.error(request, f"{acct.code} {acct.name} is a built-in account and "
                                    "can't be deleted. You can deactivate it instead.")
            return redirect("chart_of_accounts")
        if acct.lines.exists():
            acct.active = False
            acct.save(update_fields=["active"])
            messages.info(request, f"{acct.code} {acct.name} has postings, so it was "
                                   "deactivated rather than deleted (keeps the ledger intact).")
            return redirect("chart_of_accounts")
        name = f"{acct.code} {acct.name}"
        acct.delete()
        messages.success(request, f"Account {name} deleted.")
        return redirect("chart_of_accounts")


class ManualJournalCreate(TreasurerRequiredMixin, View):
    """Post a manual, balanced correcting journal entry (audit adjustment, opening
    balance correction, reclassification). Manual entries survive a ledger rebuild."""
    template_name = "ledger/manual_journal.html"

    def _accounts(self):
        return Account.objects.order_by("code", "name")

    def get(self, request):
        from departments.models import Department
        return render(request, self.template_name, {
            "accounts": self._accounts(),
            "departments": Department.objects.filter(active=True).order_by("name"),
            "today": dt.date.today().isoformat()})

    def post(self, request):
        from departments.models import Department
        from core.models import period_locked
        date_s = request.POST.get("date")
        memo = (request.POST.get("memo") or "").strip()
        try:
            date = dt.date.fromisoformat(date_s)
        except (TypeError, ValueError):
            messages.error(request, "Enter a valid date.")
            return redirect("manual_journal")
        if period_locked(date):
            messages.error(request, "That period is locked. Unlock it before posting.")
            return redirect("manual_journal")
        if not memo:
            messages.error(request, "A narration is required for a manual entry.")
            return redirect("manual_journal")
        # gather lines
        accts = request.POST.getlist("account")
        depts = request.POST.getlist("dept")
        debits = request.POST.getlist("debit")
        credits = request.POST.getlist("credit")
        # These parallel arrays are the rows rendered by the form. Never
        # discard a malformed or incomplete row: that can post a different
        # journal than the one the treasurer intended.
        if not len(accts) == len(debits) == len(credits) or (
            depts and len(depts) != len(accts)
        ):
            messages.error(request, "Incomplete journal rows. Please enter the journal again.")
            return redirect("manual_journal")

        field = JournalLine._meta.get_field("debit")
        amount_field = forms.DecimalField(required=False, min_value=Decimal(0),
                                          max_digits=field.max_digits,
                                          decimal_places=field.decimal_places)
        account_field = forms.ModelChoiceField(queryset=self._accounts(), required=False)
        fund_field = forms.ModelChoiceField(queryset=Department.objects.filter(active=True),
                                           required=False)
        lines, tot_d, tot_c = [], Decimal(0), Decimal(0)
        for i, acc_id in enumerate(accts):
            try:
                d = amount_field.clean(debits[i]) or Decimal(0)
                c = amount_field.clean(credits[i]) or Decimal(0)
                acc = account_field.clean(acc_id)
                dep = fund_field.clean(depts[i] if depts else "")
            except ValidationError:
                messages.error(request, f"Invalid account, fund or amount on line {i + 1}.")
                return redirect("manual_journal")
            if d == 0 and c == 0:
                continue
            if acc is None:
                messages.error(request, f"Choose an account for line {i + 1}.")
                return redirect("manual_journal")
            lines.append((acc, d, c, dep))
            tot_d += d
            tot_c += c
        if len(lines) < 2:
            messages.error(request, "A journal entry needs at least two lines.")
            return redirect("manual_journal")
        if any(d and c for _, d, c, _ in lines):
            messages.error(request, "A line can't have both a debit and a credit "
                                    "— split it into two lines.")
            return redirect("manual_journal")
        if tot_d != tot_c:
            messages.error(request, f"Entry is not balanced: debits {tot_d:,.2f} ≠ "
                                    f"credits {tot_c:,.2f}.")
            return redirect("manual_journal")
        try:
            posting._entry(date, memo, "manual", None, lines)
        except posting.UnbalancedEntryError:
            messages.error(request, "The journal contains invalid amounts.")
            return redirect("manual_journal")
        messages.success(request, f"Manual journal entry posted ({tot_d:,.2f}).")
        return redirect("journal")
