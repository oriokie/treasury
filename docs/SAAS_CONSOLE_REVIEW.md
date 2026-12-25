# Console release review · December 2026

Reviewed against v3.67.2, main revision `1b1ce65`. These are independent proposals. Review each change and verify the complete candidate on isolated staging before release. Nothing here establishes the state of a live church or its providers.

## Implementation and regression map

| Review area | Expected outcome | Local evidence |
|---|---|---|
| [Console #142](https://github.com/oriokie/treasury/pull/142) | A malformed announcement cannot reach all churches. Saved connection checks leave editing separate. The phone drawer works with a keyboard. | 38 desktop and mobile screen and record combinations. Django operator tests and JavaScript regressions. |
| [Onboarding #145](https://github.com/oriokie/treasury/pull/145) | An interrupted job can resume only against its own church. Setup mail stays with the intended first treasurer. Staff see the actual state of approval and delivery. | Three isolated church databases. Local handoff, first login, five setup destinations, one controlled interruption, public signup approval and rejection. |
| [Lifecycle #144](https://github.com/oriokie/treasury/pull/144) | Reject invalid actions before changing access or billing history. Separate issuing from mailing. Keep licence changes auditable and every billing page reachable. | Owner closed and reopened a synthetic church, cancelled a scheduled removal, tested contacts and checked page seven of 301 matching invoices. |
| [Operations #143](https://github.com/oriokie/treasury/pull/143) | Show incomplete coverage and failed updates. Attribute receipts to the correct local month. Distinguish missing files and mail failures. | One inaccessible database in three. Two measured. A failed upgrade held the affected tenant read-only until local recovery and retry. |
| Public signup readiness | Preserve unavailable plan selections on unrelated settings edits. Point staff to missing documents, draft versions and unavailable offers. | Chrome on desktop and mobile. The queues also retain signups, announcements and audit history beyond the old display limits. Eight Django regressions in `console.test_signup_readiness`. |

## Public plan selection rehearsal

Use only disposable local databases and disable outbound delivery. Enable signup with two active plans and select just one for the public page. Retire that plan. Verify that signup is unavailable. Change only the alert email in platform settings and save. The retired selection must remain checked and the public form must still be unavailable. Select the other plan and verify that only it appears. With no boxes selected, every active plan is offered by design.

Clear the synthetic public documents and set the version to draft. When signup is enabled, Settings should list each missing page and the draft version. Publish the test text and give it a version. The warning should disappear once a plan is available. This check does not validate policy content or block publication. Agree the publication rule with the owner before accepting real applications.

## Before enabling the service

- Review earlier failed jobs with no linked registration individually. Never associate one by matching a code alone. Use the scheduler to settle unfinished steps, then check both the access status and first sign-in.
- Refresh usage after updating. A failed first reading and an older zero reading can be indistinguishable. Unknown is safer until a successful check. Confirm the displayed month and measured count.
- Verify provider routing, tenant-specific health, mail handoff, public pages, billing notifications, scheduled work and alert delivery in a safe sandbox. Repeat interruption and concurrent changes on the intended database engine.
- Restore a control database and one church including files and keys into an isolated target. Reconcile identifiers and balances and record elapsed time. A recent backup indicator alone cannot demonstrate recovery.
- Agree support permissions, billing authority and retention before delegating irreversible operations. Archive and database deletion retain some billing and audit records. Record the disposition of training copies and backups separately.

These proposals require no schema migration. Review the repository's automatic release workflow before merging to main. Reverting a code change does not undo data edits or external notifications.
