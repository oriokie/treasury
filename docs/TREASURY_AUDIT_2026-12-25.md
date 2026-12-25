# Treasury engineering audit — 25 December 2026

## Integrated follow-up

The seven original pull requests passed their separate CI runs. The integrated branch brings their changes together and adds the corrections described in [the release notes](AUDIT_RELEASE_NOTES.md). Use the integrated pull request's own current checks for the merge decision. Its release workflow requires successful CI on a main push and checks the tested commit against the current main branch. The initial phase register below records the earlier review.

The follow-up covers stale and fractional manual splits, whole-envelope review, rollback of failed batch posting, cash-neutral bank deposits and memos, debit reversals, depreciation journal links, date navigation and journal input feedback. It also covers portable recovery codes, account-wide authenticator limits, web restore permissions, health alerts, complete backup traversal, distinct safety snapshots and pre-release backups. The shadowed-test scan is now in CI. MariaDB and PostgreSQL both run a two-connection split test. Clean PostgreSQL installs now apply all three match-code migrations without duplicating indexes. The follow-up also covers failed church registrations, the new-giver reporting cutoff and native Excel date cells. A synthetic legacy workbook replaces the missing private bank sample.

The read-only `audit_financial_history` command identifies records requiring historical review. It does not reconcile them automatically. The original risks below describe the starting point. The remaining operational and historical checks are in the release notes.

## Scope and method

Baseline: [`6deed2f`](https://github.com/oriokie/treasury/commit/6deed2faa9ce5ee9f309377c25e3abcbab38f518), v3.67.1. The review is a risk-based engineering audit of the Django application, including multi-church routing, platform billing/support, accounting and giving workflows, the reporting/export layer and deployment/backup/worker operations. It combines source inspection, defect reproduction, focused regression tests, dependency-advisory scanning, CI and an isolated combined checkout. It is **not** a certification that every possible defect is absent; no live church, production database, secrets, backup destination or external messaging provider was accessed.

Review the integrated candidate as one change. Do not merge the phase branches separately. The earlier release workflow could publish a partial set of changes.

## Phase register

| Phase | Pull request | Confirmed fixes | Verification |
| --- | --- | --- | --- |
| 1 — Baseline/CI | [#134](https://github.com/oriokie/treasury/pull/134) | Pinned browser dependencies and Node version, discover all JS tests, MariaDB smoke tests and an aggregate CI gate. | Django/migration checks, dependency consistency, 55 ledger tests, 4 shard tests, 16 JS assertions; hosted MariaDB schema plus 13 ledger tests passed; all seven full SQLite CI shards and CI summary passed. |
| 2 — Security | [#138](https://github.com/oriokie/treasury/pull/138) | Second-factor authentication lifecycle, single-use codes and throttling, safe reset responses and logging, tenant file boundaries, role/configuration cleanup and dependency advisory remediation. | 22 new tests passed on migrated SQLite; 157 broader hermetic targeted tests passed with upgraded dependencies. |
| 3 — Financial integrity | [#136](https://github.com/oriokie/treasury/pull/136) | Exact-cent journal validation and atomic posting; stale-safe receipt/fund-transfer reversals; voucher archival; historical and closed-fund reconciliation; tenant-scoped financial caches; eliminates redundant nested posting savepoints without weakening rollback. | 210 targeted tests passed; 29 new regressions; Django/migration checks passed, including the unchanged queue query ceiling. |
| 4 — Business workflows | [#139](https://github.com/oriokie/treasury/pull/139) | Invoice/credit note/payment concurrency, loan-linked source safeguards and expense workflow correctness, depreciation atomicity, cent-conserving giving splits and safe unconfigured split callers, pledge imports/quantities, benevolent contributions, envelope review state and member merging. | 220 targeted tests passed, including loan source and bulk expense safeguards; additional 51 hermetic, normally migrated split, ingest, importer and envelope tests passed. |
| 5 — Reports and interfaces | [#137](https://github.com/oriokie/treasury/pull/137) | Closed trust-fund liabilities; dev-group report period and financing reconciliation; complete journal exports and journal/archive pagination; spreadsheet output and chart JSON safety; validation of report filters; reversed original credits excluded from daily and weekly summaries while preserving active unconfirmed credits. | 793 report/ledger tests passed on current-model SQLite (migration-free, fast-hasher settings); 8 earlier focused tests passed on normally migrated SQLite; 45 later focused tests passed after the reversed-receipt fix. |
| 6 — Operational resilience | [#135](https://github.com/oriokie/treasury/pull/135) | Encrypted atomic backups; isolated installation paths, retention and cleanup; incomplete/corrupt restore safeguards; truthful PostgreSQL/MySQL failure handling; offsite copy guards; background worker cancellation and recovery. | 121 tests passed on normally migrated SQLite, one intentional skip; additional targeted smoke tests and Django checks passed. |
| 7 — Combined verification | [#140](https://github.com/oriokie/treasury/pull/140) | Static test-shadowing checker and consolidated audit record. | All six phase branches cherry-picked without conflicts into an isolated combined checkout. 113 targeted tests passed on current-model SQLite with fast hashers; Django checks, migration drift, dependency check, diff check and the test-shadowing scan passed. The final expanded run, after all three follow-up fixes, completed: 161 tests passed on normally migrated SQLite (control database uses the project’s ordinary test setup), with fast test hashers and local-memory email. |

Test counts are per run, with overlap. Do not add them to infer a unique coverage count.

## Combined checkout

All six fixes were combined from the verified PR trees, without merge conflicts. The checkout passed Django system checks, migration drift checks, dependency consistency, `git diff --check`, and the shadowed-test scan. The final 161-test migrated run exercised selected authentication, tenant storage, ledger, reconciliation, exports, billing, loan/expense, asset, pledge, member, envelope, split-allocation and local backup/recovery regressions. These were explicitly selected to avoid contacting external providers.

## CI-driven follow-up and additional review

- Phase 3's first full CI run identified a real query-count regression (267 extra queries for 27 extra queue rows against an existing ceiling of 216). The fix preserves atomic posting and eliminates redundant nested savepoints inside an already-atomic posting operation. The original assertion is unchanged and measured query growth is 213; the additional rollback regression and the 210-test phase suite passed.
- Phase 4's first CI run identified an existing intentional `SplitFund.split()` preview contract: unconfigured split returns an empty list. The follow-up preserves that utility behavior, introduces a strict financial allocation path, refuses empty manual postings, and retains the entire original bank credit in review when a rule is unconfigured. It does not silently discard or round away giving. The final combined run includes the original contract and the new manual-cash/review safeguards; 51 independent migrated tests also passed, including live and file ingestion into disposable test data with external network blocked.
- Phase 5's initial CI passed, then additional review reproduced daily/weekly reversed-original income inflation. Active unconfirmed receipts remain included; reversed originals and contra rows are excluded. Service, HTTP summary and both XLSX totals/net regressions passed.
- The seven independent runs succeeded. See the [phase 7 record](https://github.com/oriokie/treasury/pull/140) for their commit and run identifiers.

## Test reliability

The original code contained four silently shadowed Python test definitions (two duplicate methods in asset coverage, and two repeated test classes in benevolent and background job tests). Python imports the last definition, so the original suite could report success while omitting distinct tests. Phases 4 and 6 restore distinct hidden tests and remove exact duplicates; this phase introduces an explicit, import-free scan with its own regression tests:

```sh
python -m core.audit_test_discovery
python manage.py test core.test_audit_test_discovery core.test_ci_coverage
```

The original baseline produced four findings. The combined tree is clean, and CI runs this check.

Phase 1's hosted [verification run](https://github.com/oriokie/treasury/actions/runs/51767358479) exercises the real MariaDB schema and selected financial workflows; SQLite does not substitute for dedicated production-backend concurrency or load testing. Local full-suite verification was stopped because an existing legacy test could contact an external SMS service. No live provider requests are authorized by this audit. Select explicitly hermetic suites; Phase 2 fixes identified provider-mocking gaps. The Phase 1 hosted full workflow passed all jobs; independent PR workflows are tracked separately, not represented as local test success.

## Original decisions and checks before integration

These are not silently written off as fixed. They must be resolved with an authorized owner or staging environment, separately from source-level fixes:

| Priority | Remaining item | Next safe action |
| --- | --- | --- |
| High | Historically exposed credentials and sensitive tracked records, documented in [recommendations #138](recommendations.md#138-residuals-from-the-full-application-audit-remediation). Current rotation/removal status is not verified. | Confirm credential rotation and stable encryption-key continuity; assess approved history remediation and copies. Never print or recover secret values for this audit. |
| High | Raw SQL uploaded restore has an unresolved trust-boundary question. Backup hardening does not make arbitrary uploaded SQL trustworthy. | Decide whether online tenant uploads should be disabled/restricted to operators, or use application-generated authenticated backups and a restricted restore worker. Test on disposable infrastructure, not production. |
| High | Existing bank memo/envelope counterpart linkage (#138) can cause historical pending-receipt double counting. | Design explicit verified links, handling split/multiple receipts and imported history. Do not infer counterpart rows from amounts/names/dates alone. |
| High | Historical loan source-document snapshots and corrections may diverge. | Run read-only reconciliation and resolve ambiguous historical links/paired conversion or writeoff rules before any financial restatement. |
| Medium | Historical recurring petty-cash PENDING rows may reflect disbursed money (#138). | Review actual evidence before adjusting individual rows; no automatic blanket migration. |
| Medium | Durable TOTP cross-session throttling and production media object authorization need further design. | Assess a persistent cross-session limit with recovery safeguards; verify production media delivery boundaries in staging. |
| Medium | Actual multiwriter locking, recovery-time objective, load/performance, production-only cron and off-host backup/recovery-key retention. | Test in a separate MariaDB/PostgreSQL staging environment with synthetic data, exercise simultaneous reversals/postings and restore drills, then confirm cron and destinations with operator. |
| Medium | Transitive Pillow 13.0.0 advisory CVE-2026-137940 with no available fix at review time. No ImageMath use identified in Treasury. | Monitor upstream for a compatible safe release; confirm the affected API is not called by Treasury and update/test when available. |

The broader feature/refactor backlog in `docs/recommendations.md` remains distinct from proven defects. Examples include mobile/usability sweeps, structural view decomposition, future report-engine migration, and production query profiling. Do not undertake policy-changing financial migrations or feature rewrites under a generic bug-fix request.

## Release gate

- Review the integrated change and verify required CI on its latest commit before merging.
- Build fresh migrated staging databases on the production database engines and run the accounting equation, ledger/source, closed-fund, balance, billing, tenant-isolation and backup/restore checks against synthetic or properly authorized data.
- Configure a rollback/backup plan with a tested restore and stable encryption key. Confirm live/test deployment isolation before any release.
- Resolve or accept each parked risk explicitly. No code was merged, deployed or applied to production as part of this audit.
