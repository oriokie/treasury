# Treasury audit candidate

This update is pending review. It adds no new schema migration and makes no automatic changes to historical financial records. Three existing match-code migrations now avoid creating duplicate PostgreSQL indexes during a fresh installation. The final schema is unchanged.

## For treasurers

- A split gift must add up to the original amount in whole cents. If another person has already changed the allocation, reload before trying again. Sending a multi-fund envelope back for review now keeps its full amount.
- Cash deposited after counting and bank entries marked as manually receipted no longer add a second receipt to daily or weekly income. Reversing a debit cancels the debit. Unconfirmed active gifts still follow the existing daily and weekly reporting policy.
- The journal keeps the selected dates when you open its archive. Excel downloads include the whole selected period. The manual form flags malformed amounts before posting.
- Legacy Excel bank statements now import dates stored as Excel date cells as well as dates written as text. Check older .xls imports against bank totals and dates before adding any missing transactions. Re-importing an entire statement without reconciliation can duplicate transactions.
- The executive dashboard excludes registrations after the reporting cutoff from the new-giver count.
- Existing loan, envelope, invoice, member merge and pledge checks may now refuse an operation on an outdated record. Refresh the record and check its latest state.
- Request a fresh text or email login code after the upgrade. Authenticator accounts have ten attempts across sign-in sessions per ten-minute window, then five attempts reserved for recovery. A session still ends after five incorrect codes. Keep unused recovery codes somewhere safe.

## For operators

Before the first upgrade, take and verify a separate backup of the control database and every installation to be migrated, including suspended churches. The previous updater runs before it downloads these changes. Keep the original encryption and offsite recovery keys separately. Backups made before the recovery-code correction may still require the original encryption key. Confirm that the backup can be restored in isolation.

The tenant web interface no longer accepts database restores on shared installations. Restore trusted backups offline with the platform operator. A single-site SQL restore requires a superuser who can access the treasury restore view. Single-site SQLite retains the treasurer check. See [backup procedures](../deploy/AUTOMATED_BACKUPS.md).

Install the updated Python requirements, check migrations, collect static files, then test in staging. Confirm tenant selection, simultaneous posting and reversal, representative report volumes, health alerts, recovery times, and restore permissions on the deployed database version. Keep workers and writers stopped during a SQLite replacement. A failed MySQL import can require recovery from the safety snapshot.

Test PostgreSQL restore capacity with the full schema. A constrained cluster with 15 connections exhausted the shared lock pool while restoring in one transaction. A separate PostgreSQL 16.2 test at the default 100 connections restored all 356 migration records, supporting files and financial totals. Check the available lock pool on the actual host before recovery.

An unsuccessful church registration now leaves a failed job and an audit entry even if the church insert was rolled back. Check the original error before retrying setup.

## Reviewing existing balances

Run these checks on an approved isolated copy. For a shared installation insert `church CODE` after `manage.py` for each site. Use the same reporting date before and after.

```sh
python manage.py books_check --save before.json
python manage.py audit_financial_history
python manage.py audit_financial_history --sample 20
python manage.py books_check --compare before.json
```

The first command runs before upgrading the copy. The remaining commands run after upgrading it. Protect the snapshot as financial data. The comparison accepts extra trailing zeros in older snapshots and flags any actual amount change without rounding. The history command reads only. By default it prints counts. The optional sample shows record IDs within that church.

- Review loan events with missing or mismatched source amounts or dates, or only one effective retirement leg. Resolve paired corrections together.
- Check any historical bank-only rows with journal postings and posted depreciation runs missing their journal links. Verify any proposed rebuild on a copy before approving a change to the books.
- Manual bank memos and pending recurring petty-cash rows are review populations. Confirm the envelope link or actual disbursement from source documents. A count alone cannot establish a discrepancy. Match split bank reversals in the debit review queue using bank evidence.

Keep automatic backfills off until the treasurer has verified these links. Confirm historical credential rotation, media access controls and off-host retention with the operator. Monitor the [Pillow advisory](https://osv.dev/vulnerability/GHSA-rr9w-vmjp-9cg9). No fixed release was listed in the dependency check.
