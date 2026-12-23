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
| Messaging | — | — (SMS, WhatsApp and the Telegram bot) |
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

## The edges (phase 1b)

With a module off, nothing that is still open points into it:

- **Links and buttons.** Core pages that offer a module's actions wrap them in
  `{% if mod.<key> %}` (seen) or `{% if mod_writable.<key> %}` (an action).
  `core.test_modules_links` crawls the demo data with every module off and
  fails on any link, form, or HTMX call that would land on a switched-off page.
  `MODULE_CRAWL=1` adds a slower sweep with each module off on its own.
- **Settings.** The Pledges, Assets, SMS, Telegram and Assistant tabs hide.
  Their fields stay in the form, hidden, so saving settings keeps them.
- **Dashboards.** "Needs attention" rows into an off module go; a figure stays
  but loses its link (the books are the books). A landing page in an off
  module falls back to the dashboard.
- **Rights and roles.** The profile editor and profile list hide the module's
  rights and report groups. Saving a profile keeps the hidden ones, so they
  work again when the module returns. Leader and Member cannot be granted
  while Departmental leaders or the Member portal is off (someone who holds
  the role keeps it). A leader or member whose module is off sees a short
  notice in the sidebar, and their pages say the module is switched off.
- **Notifications and inbox.** A notification whose link opens an off module
  is not raised, and older ones are hidden (not marked read) until it is back.
  Inbox queues of an off module are left out.
- **Messaging.** Off or read-only stops every SMS, WhatsApp message and
  Telegram reply (`SiteConfig.sms_active`, `whatsapp_active`,
  `telegram_active`). Sign-in and verification codes, password resets and
  error alerts to the administrator are always sent (`send_sms(..., system=True)`).
  The Telegram webhook still answers 200, so Telegram does not retry.
  A campaign SMS run that is under way pauses where it is and carries on when
  Messaging is back, instead of counting every remaining text as failed.
  Email is Core.
- **Assistant.** It is not given the data of Payables, Fixed assets or Pledges
  while they are off, refuses questions about Budget or Fixed assets, drops
  their suggested questions, and never links into an off module.
- **Django admin.** Related-field buttons ("add another", "change") and
  raw-id lookups into an off module's tables disappear.

The `manage_channels` right stays in Core: it opens the whole Settings page,
not only messaging.
