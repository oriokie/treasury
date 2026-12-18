# Performance review: December 2026

A measured pass over the slow paths, done against a production-like stack:
**MariaDB 10.11 with PyMySQL** (the pure-Python driver a cPanel host uses) and a
mid-size church register. No financial calculation, matching rule or audit
behaviour was changed. Every change below either reads less, reads it once, or
lets the database answer from an index. Rendered pages and import results were
compared before and after and are identical.

## How it was measured

- **Data:** `seed_demo` plus a scratch generator, not committed: 1,511 members
  (400 aliases, 600 extra phones), 40,219 transactions over two years, 3,075
  expenses, 2,006 envelopes, with the ledger rebuilt from them. Statement: 2,000
  M-Pesa lines, of which 300 re-import receipts already on the books and 20 repeat
  inside the file.
- **Views:** Django test client, each view warmed once, then the median of 5 runs.
  Queries counted with `CaptureQueriesContext`. Every view was measured twice:
  - as a superuser;
  - as an **ordinary treasurer with a Profile**. Real office logins look like
    this, and it found the largest problem.
- **Import:** `run_import` timed end to end on a freshly restored database, both
  the way the upload page runs it and the way the background job runner does.
  Each created transaction (refs, amount, direction, status, fund, member,
  reversal flags) was fingerprinted and compared with the baseline.
- **Equivalence:** the rendered HTML of 19 views × 2 users, the board-report Excel
  file and a CSV export, captured with the old code on the old schema and the new
  code on the new schema. **All 38 identical.**

## What each slow path does (before)

| Path | What it queries |
|---|---|
| Dashboard (`core/views.py:15`) | The fund summary through `ReportContext` (receipts, expenses, transfers and refunds grouped by fund, opening and closing balances), trust summary, giving by group and channel, this Sabbath against the last, and about 8 COUNT badges. 69 queries; most of the time went on six all-time `SUM … GROUP BY department` reads over transactions. |
| Every office page (`core/context_processors.py`) | Nav badges: one aggregate over **the whole transactions table** (5 counts) and one over the whole expense register. |
| Statement import (`statements/services/importer.py`) | **~56 queries per line.** Duplicate checks (8), member match (1), allocation rule (1), the pledge code lookups (each of 6 functions loads every candidate row, 2–3 times per line: 14), identity pledge matching (3), scheme detection (3), `SiteConfig` (6, background job path only), and ledger posting (10). |
| Review queue (`giving/views.py:603`) | Paginated at 25, `select_related("member")`, plus fund, split-fund and group dropdowns. Fine. |
| Envelope ledger grid (`envelopes/views.py:694`) | Embeds every active member for the typeahead, calling `display_phone()` for each. **One rights query per member** for any office user who isn't a superuser. |
| Member list (`members/views.py`) | Paginated at 50 with giving totals annotated in SQL (good), but the sums read every member's transactions from the table, and the masked phones ran one rights query per row. |
| Expense / transaction lists | Paginated, with `select_related`/`prefetch_related` already. Fine. |
| Ledger health (`ledger/services/health.py`) | Integrity checks over the whole journal (lines grouped by entry and by account), orphan and missing-posting checks with large `IN` lists. Needs a full read by design. |
| Board, treasurer and monthly reports, exports | 100–130 queries, about 20–38 of them repeated: the same aggregate reached through different paths in `reports/services/balances.py` and `core/metrics.py`. Mostly the same fund-sum reads as the dashboard. |
| Autocompletes (`core/views.py` MemberSearch / FundSearch / GlobalSearch) | Already capped at 5–20 results. `icontains` can't use a B-tree index on any engine. Fast at this size. |

## Results (MariaDB, mid-size register)

### Statement import, 2,000 lines

| Path | Before | After | Change |
|---|---|---|---|
| Upload page (request) | 116.7 s, 85,370 queries | 62.8 s, 49,787 queries | **−46%** |
| Background job (`run_jobs`) | 132.1 s, 95,540 queries | 55.3 s, 49,787 queries | **−58%** |

Same 1,695 transactions created and 305 duplicates skipped, identical line for line.

### Pages: ordinary treasurer with a Profile (the realistic user)

| View | Queries before → after | ms before → after | Change |
|---|---|---|---|
| dashboard | 72 → 70 | 629 → 310 | -51% |
| review queue | 25 → 25 | 128 → 105 | -18% |
| envelope ledger grid | 1464 → 24 | 1861 → 65 | -97% |
| envelope list | 25 → 25 | 89 → 78 | -12% |
| member list | 48 → 23 | 239 → 121 | -49% |
| member search (HTMX) | 22 → 18 | 30 → 24 | -20% |
| fund search (HTMX) | 13 → 13 | 14 → 15 | +13% |
| expense list | 25 → 25 | 84 → 70 | -16% |
| transaction list | 27 → 27 | 92 → 79 | -14% |
| statement list | 19 → 19 | 58 → 47 | -19% |
| ledger reconciliation | 37 → 37 | 219 → 200 | -9% |
| ledger health | 53 → 53 | 1217 → 1120 | -8% |
| trial balance | 21 → 21 | 60 → 46 | -24% |
| fund ledger report | 39 → 39 | 207 → 122 | -41% |
| member statement | 20 → 20 | 59 → 47 | -20% |
| monthly report | 31 → 31 | 145 → 100 | -31% |
| board report | 121 → 121 | 806 → 388 | -52% |
| board report excel | 113 → 113 | 847 → 417 | -51% |
| board report word | 121 → 121 | 916 → 507 | -45% |
| income & expenditure | 29 → 29 | 79 → 52 | -34% |
| executive | 102 → 102 | 704 → 364 | -48% |
| engine treasurer_report | 129 → 129 | 683 → 368 | -46% |
| engine treasurer_report PDF | 121 → 121 | 1177 → 857 | -27% |
| engine fund_balances_v2 | 36 → 36 | 176 → 116 | -34% |
| engine fund_balances_v2 PDF | 28 → 28 | 135 → 91 | -32% |
| engine financial_statements_pack | 58 → 58 | 246 → 170 | -31% |
| engine financial_statements_pack PDF | 50 → 50 | 186 → 132 | -29% |

<details><summary>Same pages as a superuser</summary>

| View | Queries before → after | ms before → after | Change |
|---|---|---|---|
| dashboard | 69 → 67 | 589 → 295 | -50% |
| review queue | 22 → 22 | 113 → 98 | -13% |
| envelope ledger grid | 21 → 21 | 83 → 58 | -30% |
| envelope list | 22 → 22 | 85 → 74 | -13% |
| member list | 20 → 20 | 208 → 106 | -49% |
| member search (HTMX) | 16 → 16 | 21 → 16 | -23% |
| fund search (HTMX) | 12 → 12 | 16 → 17 | +12% |
| expense list | 22 → 22 | 82 → 59 | -28% |
| transaction list | 24 → 24 | 96 → 79 | -18% |
| statement list | 16 → 16 | 54 → 36 | -33% |
| ledger reconciliation | 34 → 34 | 242 → 194 | -20% |
| ledger health | 50 → 50 | 1082 → 976 | -10% |
| trial balance | 18 → 18 | 54 → 58 | +9% |
| fund ledger report | 36 → 36 | 218 → 117 | -46% |
| member statement | 17 → 17 | 53 → 42 | -19% |
| monthly report | 28 → 28 | 154 → 81 | -47% |
| board report | 118 → 118 | 774 → 403 | -48% |
| board report excel | 112 → 112 | 817 → 419 | -49% |
| board report word | 118 → 118 | 863 → 492 | -43% |
| income & expenditure | 26 → 26 | 66 → 53 | -20% |
| executive | 99 → 99 | 702 → 344 | -51% |
| engine treasurer_report | 126 → 126 | 590 → 348 | -41% |
| engine treasurer_report PDF | 120 → 120 | 1101 → 867 | -21% |
| engine fund_balances_v2 | 33 → 33 | 160 → 107 | -33% |
| engine fund_balances_v2 PDF | 27 → 27 | 118 → 83 | -29% |
| engine financial_statements_pack | 55 → 55 | 206 → 159 | -23% |
| engine financial_statements_pack PDF | 49 → 49 | 177 → 138 | -22% |

</details>

The pages with no change of their own gain 10–20% from the cheaper nav-badge
query that every page runs. The few small increases (+1 to +4 ms on 15–60 ms
pages) are run-to-run noise.

## Findings, ranked by gain ÷ effort

| # | Finding | Where | Gain | Effort | Done |
|---|---|---|---|---|---|
| 1 | `user_rights()` re-read the user's profiles on every call. `display_phone`/`display_giver` call it once per row, so the envelope grid made 1,464 queries (1.9 s) for a treasurer. Every existing perf test used a superuser, which skips the check. | `core/rights.py:164` | Very high | Small | ✅ |
| 2 | Import: pledge-code lookups load every candidate (pledges, campaigns, items, members with codes, campaign members, groups) 2–3 times per line; scheme rules, closed Sabbaths and the chart-ready check once per line; `SiteConfig` 6 times per line in the background job. | `pledges/services/codes.py:55-160`, `benevolent/services/allocation.py:345`, `core/models.py:971`, `ledger/services/posting.py:138` | High | Medium | ✅ |
| 3 | Fund sums (dashboard, reports, fund ledger, executive) read every matching transaction row from the table. A covering index answers them from the index. | `giving/models.py:784` | High | Small | ✅ |
| 4 | Nav badges counted over the whole transactions table on every office page; this cost grows with every import. | `core/context_processors.py:198` | Medium, and grows with data | Small | ✅ |
| 5 | Member giving totals read every member's transactions. Covering index on member. | `giving/models.py:792` | Medium | Small | ✅ |
| 6 | Duplicate indexes made every insert slower: `Transaction.allocation_status`, `Transaction.core_ref`, `Member.name_key`, `Member.phone`, each indexed twice. | migrations `giving/0035`, `members/0010` | Low (writes) | Small | ✅ |
| 7 | `PossibleDuplicate.resolved` is filtered on every dashboard and member list but wasn't indexed. | `members/models.py` | Low | Small | ✅ |
| 8 | Dashboard ran separate COUNTs for the review and debit queues, and separate count and sum for missing receipts. | `core/views.py:138` | Low | Small | ✅ |
| 9 | Health checks sorted the ids they put into sets. | `ledger/services/health.py` | Low | Small | ✅ |
| 10 | MySQL persistent connections (`CONN_MAX_AGE=60`) with no health check: a connection dropped by cPanel's short `wait_timeout` failed the next request. | `config/settings.py:220,250` | Reliability | Small | ✅ |

### How the import memo stays exact
`run_import` (`statements/services/importer.py:335`) opens three batch scopes:
- `SiteConfig`: the same memo the middleware opens for a page.
- `ledger.posting.account_cache()`: already existed for bulk reposting.
- A new **lookup memo**, `core.perfcache.lookup_scope` and `scoped_lookup` (`core/perfcache.py:160`).

Any save or delete of a model it reads clears the lookup memo; the list is in `core/perf_signals.py`, `LOOKUP_MODELS`. Pledges, campaigns, items, members, campaign members, funds, groups, scheme rules, schemes, Sabbath closes and accounts all clear it. So a giver created on line 10 is seen by line 11 exactly as the database would show it. `Pledge.paid` is still computed live.

The importer also clears the memo when a line's transaction rolls back (`importer.py:792`), so it can never hold a row that wasn't committed. If the invalidation receivers ever failed to connect, the memo switches itself off rather than going stale (`LOOKUP_INVALIDATION_WIRED`).

### Considered and not done
- **Preloading the duplicate checks into dicts** (planned). The profile on MySQL showed them at about 1 s of a 24 s, 200-line import: `iexact`/`istartswith` compile to `LIKE`, which MySQL can serve from the index. That gain didn't justify touching the duplicate rules, so they are unchanged. On SQLite those lookups are full scans and the trade-off would be different.
- **Covering indexes on journal lines** for the health check: tested, only about 10% faster, not worth the extra writes.

## Tests added
- `core/test_perf_rights.py`: the rights memo and its invalidation (profile edited, holder removed, profile deleted, role changed, all seen at once), plus query-growth checks for the envelope grid, member list and member search **as a non-superuser treasurer**. Fails on the old code: 73 vs 33 queries with 40 extra members.
- `core/test_performance.py`: every ceiling re-runs as an office user, with a new ceiling for the envelope grid. Dashboard ceiling tightened 90 → 80, executive 320 → 120. Also fixes a fixture phone number one digit too long for MySQL's 12-character column.
- `core/test_nav_badge_counts.py`: badge counts equal the original whole-table aggregate over rows in every badge, several at once, and none.
- `statements/test_import_lookup_memo.py`: the memo sees rows created, changed or deleted mid-scope; stays off unless wired; `next_open_sabbath` unchanged. A 25-line import with pledge codes, a pledge filled part-way, givers created mid-file and duplicates gives **the same result with and without the memo**, with at most a third of the pledge-code reads.

Full suite: **5,910 tests, OK** (SQLite, as CI runs it). The new tests and the related performance and importer tests also pass on MariaDB (80 tests).

## For you to decide (not done)

1. **Switch on the aggregate cache that already exists:** `DJANGO_DASH_CACHE_TTL=60` in `.env`. Any financial write clears it; it uses the per-process LocMem cache, which is right for 1 worker. Pure config, and the biggest remaining win for the dashboard, executive and controls pages.
2. **De-duplicate the report metric reads.** The board and treasurer reports repeat 20–38 identical aggregates through `reports/services/balances.py` and `core/metrics.py`. `docs/recommendations.md` already asks for this to be done deliberately, with figure-by-figure accuracy tests. Expect roughly another 15–25% on those reports.
3. **Run the ledger health check nightly** (a management command under cron) and show the stored result, instead of reading the whole journal on each visit (about 1 s now, growing with the ledger).
4. **Background imports by default**: Settings → background jobs with `manage.py run_jobs` under cron, and move envelope-sheet imports onto the same queue (recommendations #5). A 2,000-line statement still takes about a minute.
5. **Identity-based pledge matching** still loads every open pledge twice per imported line (`pledges/services/matching.py:891`). That is about 20% of the remaining import time. Memoising it means also invalidating on pledge payments, aliases and phones; worth doing with its own tests.
6. **More Gunicorn workers**: only with a shared cache (Redis or file-based) and the Telegram poller moved to its own process.
7. **PostgreSQL**: real trigram indexes for the `icontains` searches. Only matters if the member count reaches tens of thousands.
8. **SQLite installs only:** WAL plus persistent connections would help a lot, but **first** change backup and restore (`core/services/backup.py:67-73, 771-773`) to use `sqlite3.Connection.backup()`. A raw file copy under WAL misses committed data.
9. **Brotli** (`pip install Brotli`): WhiteNoise would serve smaller CSS/JS. Hashed files already get far-future cache headers.

## Bug found along the way (MySQL only, not fixed here)
`Notification.kind` is `max_length=12` (`core/models.py:1073`), but the benevolent module sends kinds like `BENEVOLENT_CASE_SUBMITTED` (25 characters) through `notify()` (`benevolent/services/cases.py:1032`). SQLite ignores the length. MySQL in strict mode, which `config/settings.py` turns on, raises `DataError`, and that breaks the surrounding transaction. **Submitting a benevolent case on MySQL most likely fails.** `seed_demo` hits it. The fix is a wider column (for example 40) plus a migration.
