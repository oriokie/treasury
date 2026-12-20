# Report Migration Status & Legacy Retirement Plan (Phase 7)

*Status of migrating every report onto the Generic Report Engine, and the plan
for retiring the superseded legacy implementations.*

---

## 1. Migrated reports (on the Generic Report Engine)

Every report below is composed from registry metrics + reusable components +
(where useful) the Financial Narrative Engine, rendered through the common
Rendering Framework, and consumes figures **only** through the Semantic Reporting
Layer. Each has a URL under `/reports/r/<key>/`, all six export formats,
drill-down, filters, permissions and a dependency map.

| Report | Engine key | Equivalence to legacy |
|---|---|---|
| Income & Expenditure | `income_statement_v2` | recurrent/capital/operating/net-surplus proven identical (Phase 6 tests) |
| Trial Balance | `trial_balance_v2` | `trial_balance` metric (ledger); balances by construction |
| Financial Position (summary) | `financial_position_v2` | assets/liabilities/net from registry metrics |
| Board / Treasurer's Report | `board_report_v2` | rebuilt from components + narratives (Phase 6); reduced to the board's own statement set with a print-first template and editable per-section commentary — see [BOARD_PACK.md](BOARD_PACK.md) |
| **Cash Flow Statement** | `cash_flow_v2` | reconciles opening + net change == closing; classification mirrors legacy `StatementOfCashFlowsView` (Phase 7) |
| **Statement of Fund Balances** | `fund_balances_v2` | total == total closing cash; from `fund_summary` (Phase 7) |
| **Budget vs Actual** | `budget_vs_actual_v2` | totals equal the canonical `budget_vs_actual` service the legacy view uses (Phase 7) |
| **Reporting Consistency Audit** | `consistency_audit` | new cross-report reconciliation (Phase 7) |
| **Collections Summary** | `collections_summary_v2` | reads `collections_summary_monthly`, the same credit/expense basis as the legacy `/reports/collections-summary/`; totals proven equal in `reports/test_registry_collection_reports.py`. Legacy page retired (redirects here) |
| **Envelope Offering Summary** | `envelope_summary_v2` | reads the new `envelope_offering_summary` metric (`reports.services.envelope_reports.offering_summary_for_period`): a whole month uses the month's Saturdays, any other range every Sabbath its weeks touch — as the legacy `/reports/envelopes/summary/`. Legacy page retired (redirects here). The pending-remittance picker and the signed Excel workbook are on the registry version too, from the shared `reports/services/envelope_summary.py` (the Excel download is byte-for-byte the same cells as the legacy page's) |

Demonstrations: `fund_overview`, `board_pack_demo` (component-library demos).

### 1a. The remaining `reports/urls.py` reports (Dec 2026)

Every remaining report page in `reports/urls.py` now has a registry version
under `/reports/r/<key>/`. The legacy pages have since been **retired**: their
URLs redirect to these reports (section 3). Each registry version reads its figures only through
`ReportContext.metric(...)`, and every metric forwards to the **same service
function the legacy page calls**. Where a legacy view computed something
inline, that code was moved verbatim into a service, and the legacy view now
calls that service too (listed under *Moved* below). No financial calculation
was changed.

Equivalence is proven per report in a batch test module. Each test renders
the registry report and reads the service the legacy page called (before
retirement: the legacy page itself) for the same dates and filters, and
asserts the totals (and row counts where useful) are equal. Each test also
renders the HTML page and downloads the `.xlsx`, opening it with openpyxl to
check the sheet names, header row and bold total row.

| Legacy page | Engine key | Metric(s) | Equivalence proven in |
|---|---|---|---|
| Monthly report `/reports/monthly/` | `monthly_v2` | `fund_summary` (receipts by type via the shared `balances.receipts_by_type`) | `test_registry_collections_batch` (fund totals, receipts by type) |
| Offering summary `/reports/offering-summary/` | `offering_summary_v2` | `offering_summary` | `test_registry_collections_batch` |
| Giving by group `/reports/by-group/` | `giving_by_group_v2` | `giving_by_group` (rows via the shared `balances.group_giving_rows`) | `test_registry_collections_batch` |
| Trust monthly `/reports/trust-monthly/` | `trust_monthly_v2` | `trust_collections_monthly` | `test_registry_collections_batch`: grand total, and per-account totals for accounts with money (the registry version leaves out all-zero trust accounts) |
| Collections detail `/reports/collections-detail/` | `collections_detail_v2` | `collections_detail` | `test_registry_collections_batch` (TOTAL COLLECTIONS, by fund) |
| Envelope Sabbath `/reports/envelopes/sabbath/` | `envelope_sabbath_v2` | `envelope_sabbath_statement` | `test_registry_collections_batch` (same Sabbath, same totals) |
| Pastor's report `/reports/pastor/` | `pastor_v2` | `tithe`, `active_member_count`, `giver_count`, `giving_by_group`, `income_by_channel` | `test_registry_collections_batch` |
| Trust fund `/reports/trust/` | `trust_v2` | `trust_summary`, `remittance_batches_recent` | `test_registry_trust_batch` |
| Remittance `/reports/remittance/` | `remittance_v2` | `trust_summary` | `test_registry_trust_batch` |
| Conference submission `/reports/conference/` | `conference_v2` | `trust_summary` (all trust columns) | `test_registry_trust_batch` (also compares against the legacy .xlsx TOTAL row) |
| Remittance dashboard `/reports/trust/remittance/` | `remittance_dashboard_v2` | `remittance_dashboard` | `test_registry_trust_batch` (all time, and the `?month=` picker) |
| Fund ledger `/reports/fund/<pk>/` | `fund_ledger_v2` (`?fund=`) | `fund_ledger` | `test_registry_funds_batch`: opening, closing, combined closing and sub-account total; compared with the legacy .xlsx closing balance |
| Fund members `/reports/fund/<pk>/members/` | `fund_members_v2` (`?fund=`) | `fund_giving_by_member` | `test_registry_funds_batch` |
| Development groups `/reports/dev-groups/` (+ `/excel/`) | `dev_groups_v2` | `dev_group_progress`, `dev_unassigned` | `test_registry_funds_batch`; the *Detailed workbook* export matches the legacy `/reports/dev-groups/excel/` cell for cell |
| Dev group members `/reports/dev-groups/<pk>/members/` | `dev_group_members_v2` (`?group=`) | `dev_group_members` | `test_registry_funds_batch` |
| Expenses `/reports/expenses/` | `expenses_v2` | `expense_analysis` | `test_registry_cash_batch` |
| Income & expenditure `/reports/income-expenditure/` | `income_expenditure_cash_v2` | `cash_income_expenditure` | `test_registry_cash_batch` |
| Cash book `/reports/cashbook/` | `cash_book_v2` | `cash_book` | `test_registry_cash_batch` |
| Daily summary `/reports/daily/` | `daily_v2` | `income_expense_by_fund` | `test_registry_cash_batch` |
| Weekly summary `/reports/weekly/` | `weekly_v2` | `income_expense_by_fund` (Sabbath week via `cash_reports.sabbath_week`) | `test_registry_cash_batch` |
| Cash flow by month `/reports/cash-flow/` | `cash_flow_monthly_v2` | `cash_flow_by_month` | `test_registry_cash_batch` |
| Reconciliation `/reports/reconciliation/` | `reconciliation_v2` | `bank_reconciliation_summary` | `test_registry_cash_batch` |
| Bank position `/reports/bank-position/` | `bank_position_v2` | `bank_position_report` | `test_registry_cash_batch` |
| Annual summary `/reports/annual/` | `annual_v2` | `annual_income_expenditure` | `test_registry_cash_batch` |
| Cash forecast `/reports/forecast/` | `forecast_v2` | `cash_forecast` | `test_registry_cash_batch` |
| Board budget `/reports/budget-board/` | `budget_board_v2` | `board_budget` | `test_registry_budget_batch` |
| Budget document `/reports/budget-document/` | `budget_document_v2` | `budget_document` | `test_registry_budget_batch`: totals, quarters and month-end cash; the .xlsx matches the legacy download cell for cell |
| Budget review `/reports/budget-review/` | `budget_review_v2` (`?year=&as_of=&fund=`) | `budget_review` | `test_registry_budget_batch`: totals and closing; the .xlsx matches the legacy download cell for cell |
| Budget estimates `/reports/budget-estimates/` | `budget_estimates_v2` (`?year=&as_of=`) | `budget_estimates` | `test_registry_budget_batch`: totals; the .xlsx matches the legacy download cell for cell |
| Loan liability `/reports/loans/liability/` | `loan_liability_v2` | `loan_report` (kind `liability`) | `test_registry_loans_batch`: totals and row counts for four filter sets (none, fund, loan-date range, lender) |
| Outstanding loans `/reports/loans/outstanding/` | `loans_outstanding_v2` | `loan_report` (`outstanding`) | same |
| Loan ageing `/reports/loans/ageing/` | `loan_ageing_v2` | `loan_report` (`ageing`) | same, plus every bucket |
| Loan maturity `/reports/loans/maturity/` | `loan_maturity_v2` | `loan_report` (`maturity`) | overdue, current and long-term totals |
| Loans by fund / by lender | `loans_by_fund_v2`, `loans_by_lender_v2` | `loan_report` (`by_fund`, `by_lender`) | totals and row counts for four filter sets |
| Loan repayments / interest | `loan_repayments_v2`, `loan_interest_v2` | `loan_report` (`repayments`, `interest`) | same |
| Loans converted `/reports/loans/converted/` | `loans_converted_v2` | `loan_report` (`conversions`) | converted and written-off totals |
| Financing activities `/reports/loans/financing/` | `financing_v2` | `financing_activity` | net cash from financing; .xlsx total |
| Member statement `/reports/member/<pk>/` | `member_statement_v2` (`?member=`) | `member_statement` | `test_registry_statements_batch` |
| Audit log `/reports/audit/` | `audit_log_v2` | `audit_trail` | `test_registry_statements_batch`: row count equals the legacy count for five filter sets (none, record type, change type, search, user) |
| Changes in net assets `/reports/changes-in-net-assets/` | `changes_net_assets_v2` | `changes_in_net_assets` | `test_registry_statements_batch`: opening, surplus and closing per column; .xlsx closing |

The report modules are `reports/collection_reports.py`,
`trust_reports.py`, `fund_reports.py`, `cash_bank_reports.py`,
`budget_reports.py`, `loan_registry_reports.py` and `statement_reports.py`.
They share filters, period helpers, column shorthands and one generic
parameterised section (`MetricTable`, registered as component
`metric_table`), all in `reports/registry_common.py`.

**Moved: inline calculations now in a shared service** (the legacy view and
the registry report both call these):

* `reports/services/balances.py`: `sum_columns`, `receipts_by_type`,
  `group_giving_rows`
* `reports/services/member_giving.py`: `active_member_count`, `giver_count`
* `reports/services/remittance.py`: `recent_batches`
* `reports/services/fund_ledger.py`: the fund ledger and fund members pages
* `reports/services/devgroup_reports.py`: unassigned contributions and the
  detailed development-groups workbook
* `reports/services/cash_reports.py`: expenses, cash I&E, cash book,
  reconciliation, daily/weekly by fund, Sabbath week, cash flow by month,
  annual summary, bank position
* `reports/services/budget_documents.py`: the budget document context and the
  budget document, review and estimates workbooks, from `views/budget_docs.py`
* `loans/services/reporting.py`: `loan_report(kind, ...)`, the per-report loan
  filtering and totals from `reports/loan_reports.py`
* `reports/services/net_assets.py`: `changes_in_net_assets`, from
  `ChangesInNetAssetsView`
* `reports/services/audit_trail.py`: `audit_trail`, `audit_models`,
  `_audit_trace`, from `AuditLogView`

**Flagged for review (behaviour kept unchanged):** the daily and weekly
summaries (legacy and registry) count **unconfirmed** credits in income, which
is the legacy basis. Most other reports count confirmed credits only. This was
left as it is on purpose, and the treasurer should decide whether it is wanted.

**Kept as pages** (actions and forms, not reports; several are also linked
from the registry report's action panel, see section 3): the
remit-trust action form, remittance batches and the remittance calendar, the
deadline countdown on the remittance dashboard, the bank opening-balance form,
the development-group builder, the email-all and thank-you SMS actions, the
unassigned-contributions assignment page (its totals are on `dev_groups_v2`),
historical-year management and board report settings.

**Not migrated:**

* *Board report (classic)* `/reports/board-classic/`: superseded by
  `board_report_v2` and `treasurer_report`, so it is left for retirement
  rather than migrated.
* *Pages outside `reports/urls.py`* (out of scope for this pass, still to do):
  the pledge report, the campaign report, the member pledge statement, the
  members' giving summaries, the ledger GL and journal, the liability register
  and the payment register.
* *Signed envelope summary, development-groups workbook, budget workbooks*:
  these special workbooks are not rebuilt by the generic Excel renderer. The
  registry versions serve the **same** workbook from the shared service, so
  the output is identical (proven cell for cell).

### 1b. One Excel engine for every report

`reports/exports.py::build_workbook` produces every Excel download:
`RenderedReport.to_xlsx` (through the `xlsx` renderer in
`core/reporting/renderers.py`) and every legacy `xlsx_response(...)` caller.
Each workbook has:

* the church name, title, period and the chosen filters at the top;
* each section with a styled title and its own header row;
* money stored as numbers with `#,##0.00`, negatives in brackets, and real
  dates;
* bold subtotal and total rows, auto-fitted widths and a frozen header;
* A4 print setup that fits to one page wide, turns landscape when the table is
  wide, and repeats the header row on every page;
* a sheet per section when there are several large tables (`Report.xlsx_sheets`:
  `auto` | `single` | `per_section`).

Legacy `xlsx_response` calls keep their signature and layout (church in A1,
title in A2, header on row 4, frozen below it) and now get the same number
formats, bold totals and print setup (`reports/test_xlsx_engine.py`).

New metrics this phase (registry now 26): `financing_activity`,
`loan_retirement_income`, `remittances_total` — canonical implementations in
`loans.services.reporting` / `reports.services.balances`, so the Cash Flow
statement reads every figure from the registry.

---

## 2. Reporting consistency audit

`reports/consistency_reports.py` + report `consistency_audit`. For a period it
checks the identities that must hold across every statement, all from one
`ReportContext`:

* Trial balance balances (debits == credits).
* Accounting equation holds (A == L + NA).
* I&E surplus == income − operating − capital.
* Cash flow reconciles (opening + net change == closing fund cash).
* Fund balances total == total closing cash.
* Tithe / total income consistent across reports & dashboard.

On the seeded data all checks pass. Because every figure is a registry metric
read through one context, a failure would indicate a genuine accounting
inconsistency, not a definitional drift.

---

## 3. Legacy retirement (done, Dec 2026)

Every migrated legacy report page has been **retired**: its view and template
are deleted and its URL redirects to the registry report.

**How a retired URL behaves.** `reports/legacy_redirects.py::retired(key, …)`
keeps each old path *and its URL name*, and answers with a 302 to
`/reports/r/<key>/`. It keeps the query string, so bookmarks, emailed links and
scripted exports carry on working. On the way it turns a path id into the
registry filter (`/reports/fund/7/` → `?fund=7`), renames old query names, and
maps old `?export=` values. `/reports/loans/` (the old loan hub) redirects to
the Loans group on `/reports/#loans`.

**Links inside the app skip the hop.** `report_url(name, *args, **query)` (and
the `{% report_url %}` template tag) turns a retired URL name straight into its
engine URL. It is used by the sidebar, the dashboard, fund and member links,
global search, the assistant's answers, drilldown links in registry tables, and
the redirects after a form is posted. A name that was never retired reverses as
usual.

**Pages kept, and why.** These are working documents or forms rather than
reports, so they stay pages:

| Page | Why it stays |
|---|---|
| Budget document (`budget_document`) | the board's formal budget, with introduction, approval block, charts and Word export |
| Budget review (`budget_review`) | review notes and recommendations, with Word export |
| Remittance dashboard | the remitting workflow (batches, payments, deadlines) |
| Board report classic + board settings | the editable board pack and its settings |
| Development-group builder, unassigned queue, e-mail all | data entry for groups |
| Historical year manager | importing pre-system yearly figures |

The registry reports `budget_document_v2`, `budget_review_v2` and
`trial_balance_v2` are left off the menu because those pages (or the General
ledger's trial balance) are the fuller version (`reports/catalogue.py::NOT_LISTED`).

**What the old pages did that the registry now does too.** Retirement waited on
these, so no reader loses anything:

* **Action panels.** A report can carry an `actions_template`: a panel of the
  page's buttons and forms rendered above the figures
  (`templates/reports/actions/*.html`, context from `reports/report_actions.py`).
  These cover remittance payment, trust remittance, development-group
  SMS/e-mail and member assignment, fund budget/thank-you SMS/giving by member,
  budget estimates "start next year", the annual-report historical import, and
  the bank position's opening-balance prompt.
* **Accounting presentation.** `Report(accounting=True)` shows negatives in
  brackets (`money_acct`) as the statements did.
* **The full Statement of Financial Position.** `financial_position_v2` is now
  the statement itself: assets with property at net book value, trust payable
  split into receipted and not yet receipted, loans split current/long-term,
  payables and accruals, and the "Financed by" funds section. `?as_of=` still
  works. The note explains each part and says whether the statement balances.
* **Income statement memo and bridge.** After net assets carried forward,
  `IncomeExpenditureStatementSection` lists the non-cash items (depreciation,
  assets donated, disposal gains/losses), then bridges to total net assets per
  the Statement of Financial Position. A difference is shown as "Not accounted
  for — investigate".
* **Drilldowns.** Key-value statement lines can link to the entries behind
  them (`MetricTable(links=…)`). The cash income & expenditure lines and the
  monthly summary's receipts and expenses open the drilldown, as before.
* **Bank position.** The bank figure is labelled with where it came from (live
  feed, register or statement), and the page says plainly when there is no bank
  balance to compare against.
* **Forecast chart.** The cash forecast keeps its projected-position chart.
* **Period shortcuts.** The engine filter bar has This month / This quarter /
  This year.
* **Downloads need the right.** `?export=` on an engine report requires the
  `export_reports` right, and the download links are hidden without it.

### Retired reports

Every report in section 1a is retired in the way described above. Removed
earlier:

| Report | Legacy view | Retired in | Replaced by |
|---|---|---|---|
| Monthly Treasurer's Report (`/reports/board/`, Excel + Word exports) | `MonthlyTreasurerReportView`, `MonthlyReportExcelView`, `MonthlyReportWordView`, `reports/services/treasurer.py` | Dec 2026 | `treasurer_report` (Treasurer's Report) |
| Tithe report (`/reports/tithe/`) | `TitheReportView` | Dec 2026 | the `tithe` metric; Collections detail by fund |
| Accounts by month (`/reports/accounts-monthly/`) | `MonthlyAccountsView`, `monthly.collections_by_account` / `expenses_by_account` | Dec 2026 | — (removed at the church's request) |

Tests that read a retired page's context now read the same figures from the
service it called, or from the registry report through
`reports/registry_test_utils.py` (`position()`, `income_statement()`,
`cash_flows()`, `report_lines()`).

### The reports menu

`reports/catalogue.py` is the single list behind `/reports/` and the sidebar's
Reports group. Groups: Treasurer's cycle, Giving & members, Trust &
remittance, Financial statements, Budget, Cash & bank, Loans, General ledger,
Oversight & audit, Benevolent, Tools. Each entry says what it is for. An entry
shows only when the reader may open it: its `need` (treasurer, the
development-groups setting, or a right) and the registry report's own
permission check both have to pass. The sidebar shows the twelve reports in
`SIDEBAR`, then "All reports" and the library. `/reports/` has a search box
(press "/"), group chips and starred reports.

---

## 4. Remaining legacy reports (not yet migrated)

All report pages in `reports/urls.py` are now on the engine (see 1a). Still
to migrate, all from other apps: the pledge report, the campaign report, the
member pledge statement, the members' giving summaries, the ledger GL and
journal, the liability register, the payment register, and the other
operational registers (instrument/cheque, staff advances, petty cash, asset
register, depreciation). The machinery is the same: move any inline figures
into a service, register a forwarding metric, and compose `MetricTable`
sections, proving equivalence first.

---

## 5. Snapshot foundation

`reports/models.py::ReportSnapshot` + `reports/services/snapshots.py`. Captures a
rendered engine report as an immutable, versioned record: period, generation
timestamp + user, app/template/schema versions, structured payload, a
deterministic **payload checksum** (the integrity anchor) plus optional
per-format checksums, and provenance (filters, metrics used, component keys,
services). Finalised snapshots are immutable (save raises). `verify_snapshot`
detects drift by re-rendering and comparing checksums. No scheduling; no change
to current report behaviour. See `docs/SNAPSHOT_FOUNDATION.md`.
