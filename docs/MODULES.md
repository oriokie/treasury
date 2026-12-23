# Modules

Settings → Modules (`/settings/modules/`, treasurers only) switches whole parts
of Treasury **on**, **read-only** or **off**. Core is always on. Every module
starts on, so an install that never opens the page behaves as before.

Nothing is deleted when a module goes off. Its records stay in the books,
in the financial statements and in every backup, and switching the module back
on restores it exactly as it was.

## Modules

| Module | Needs | Rights it owns |
| --- | --- | --- |
| Budget | — | `manage_budgets`, `view_fund_budget` |
| Departmental leaders | Budget | — (Leader role) |
| Pledges | — | — |
| Loans | — | loans and liabilities rights |
| Payables and suppliers | — | supplier and payment rights |
| Fixed assets | — | `manage_assets` |
| Benevolent | — | all benevolent rights |
| Member portal | Benevolent | — (Member role) |
| Report designer | — | — |
| Assistant | — | — |

The registry, with each module's URL prefixes, URL names, rights and report
categories, is `core/modules.py`.

## What "off" does

- Pages, form posts, downloads and APIs of the module answer a 404 page that
  says the module is switched off (`core.middleware.ModuleGateMiddleware`).
  Public pages (pledge forms) get a standalone page without the office menu.
  A page inside two modules (`/portal/pledges/`, `/leader/loans/`) needs
  both: the gate takes the most restrictive state of the two.
- Menu entries, pinned pages and starred reports of the module are hidden.
- Core pages stop offering the module's own actions: with Payables not on,
  the expense form no longer offers "Also open a payable" or "Issue payment
  now", and the server refuses both. (Trust remittance and recurring bills
  still record their payment instruments: that is Core bookkeeping.)
- Its rights stop working (they stay on profiles), superusers included.
- Its registry reports are refused by the report engine's access check, so
  the page, exports, report library and menus all agree. Reports built with
  the report designer belong to the Report designer module.
- Scheduled reports of the module pause (they stay due) instead of failing;
  a manual "Run now" is skipped, and new schedules can't pick its reports.
- Its background commands (`run_depreciation`, `pledge_auto_match`,
  `benevolent_automation`) do nothing, and pledge matching on new gifts stops.
  After switching Pledges back on, run `manage.py resync_pledge_payments` and
  `manage.py pledge_auto_match` to catch up.
- Its tables leave the Django admin index.

**Read-only** keeps pages and reports open; any change (a non-GET request) is
refused with a message, or a 403 for JSON/HTMX callers.

## Adding a page

Every named URL's module is recorded in `core/module_urls.txt`.
`core.test_modules` fails when a URL is added or moves module until you run:

    python manage.py module_map --write

and commit the diff, so each new page gets a deliberate module.

## Not yet covered (phase 1b)

Dashboard widgets, the “+ New” menu, buttons and links inside core pages that
point into a switched-off module (for example the supplier lookup on the
claimant page), hiding rights in the profile editor, Leader and Member role
grants, notifications and inbox items, a Messaging module, and the assistant's
data.
