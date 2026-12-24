# Billing

Phase 5 of the multi-church plan. The platform raises a church's renewal
invoice before its licence ends, sends it, chases it, and renews the licence
when it is paid. Invoices, payments and reminders live in the control
database (the `billing` app), never in a church's own books. Platform staff
use `manage.py billing`; a church's treasurer sees its invoices on
**Administration → Plan and billing**.

KWS is never invoiced: its licence has no end date.

## Prices and tax: all settings

| What | Where |
|---|---|
| Plan price per month and per year | `manage.py licence plan standard --monthly-price 2500 --annual-price 25000` |
| A negotiated price for one church (kept at each renewal of the same term; a change of term, or set-plan without `--price`, goes back to the plan's price) | `manage.py licence set-plan <church> standard --term annual --price 20000 --reason ...` |
| Add-on modules (a module the plan doesn't include) | `billing settings --module-price loans:annual:6000 --module-price loans:monthly:600` |
| Each office user above the plan's limit | `billing settings --extra-staff annual:3000 --extra-staff monthly:300` |
| A training copy the plan doesn't include | `billing settings --training annual:10000` |
| VAT on or off, its rate and label | `billing settings --vat on --vat-rate 16 --vat-label VAT` |
| Whether your prices already include VAT | `billing settings --prices-include-vat yes` (VAT is worked out of the price) or `no` (added on top) |
| Term for trials and open licences | `billing settings --default-term annual` |

All prices start at 0. **No invoice is raised while a church's total is 0**,
so nothing goes out until prices are set.

An issued invoice keeps the VAT rate and prices it was issued with.
Changing a price or the VAT setting affects only later invoices.

## Your details on the invoice

    manage.py billing settings --business-name "..." --business-address "Line 1\nLine 2" \
        --business-pin P051234567X --business-email billing@example.org --business-phone 0700... \
        --bank-name "..." --bank-branch "..." --bank-account-name "..." --bank-account-number "..." \
        --paybill 123456 --invoice-footer "Thank you"

A church's billing contact (who receives invoices with the treasurers):

    manage.py billing contact <church> --name "..." --email billing@church.org --phone 0712... \
        --address "..." --pin P0...

## Invoices

- **Numbering:** `INV-2027-0001`, one sequence a year, never reused. Credit
  notes are `CN-…` and receipts `RCT-…`. The prefixes are settings.
- **Renewal:** raised by the daily run 30 days before the end date (a
  setting). It covers the next term from the day after the old end, with
  lines for the plan, each add-on module, extra office users and the training
  copy. It is due on the end date.
- **Changes mid-term:** `licence modules <church> --add loans --invoice ...`
  or `billing change <church> --module loans --staff 2` invoices the rest of
  the term, worked out to the day. A removal waits for the renewal:
  `licence modules <church> --remove loans --at-renewal`.
- **Statuses:** Draft, Sent, Part paid, Paid, Overdue (sent, past due, not
  paid) and Void.
- **Corrections:** a sent invoice is never edited. Use
  `billing credit INV-… --amount 500 --reason ...`, or
  `billing void INV-… --reason ...` for one nobody has paid. Voiding credits
  the full amount.
- The invoice PDF opens with the amount due and its date in a coloured box
  (green, red once it is overdue), then your details, the church's, the lines
  and VAT. A box at the end says how to pay: the M-Pesa Pay Bill number with
  the invoice number as account number, your bank details, and cash if you
  take it.
- Emails to churches (invoices, receipts, reminders, sign-in links, signup and
  case replies) share one design, in `tenants/letter.py`. Each goes with a
  plain-text copy, and has at most one button, for the next step.

## Payments

| Method | How it is matched |
|---|---|
| M-Pesa Pay Bill | The church pays with the invoice number as the account number (dashes and case don't matter). Safaricom confirms it to the platform and it is matched at once |
| M-Pesa Pay now | The treasurer presses *Pay now with M-Pesa* on Plan and billing and gets a prompt on their phone |
| Bank | Recorded by staff on the invoice in the console, or `billing pay INV-… --amount 25000 --reference FT… --date 2027-01-05` |
| Cash | Recorded by staff on the invoice in the console (*How: Cash*, who took it, and the day it was banked), or `billing pay INV-… --method cash --amount 25000 --received-by "Edwin" [--banked-on 2027-01-06]`. No reference is needed, and a receipt is issued |

### Cash instead of M-Pesa

You can run billing without Daraja. Turn on *Take cash* in the console's
billing settings (or `billing settings --cash on --cash-instructions "At our
office in Nairobi, Monday to Friday"`), and the invoice PDF and each church's
Plan and billing page show where to pay cash. With *Match M-Pesa payments
automatically* off, there is no *Pay now* button and nothing is matched by
itself; a paybill number, if you set one, still prints, and you record those
payments on the invoice like bank transfers. A payment recorded by hand is
refused once the invoice is paid in full, so the same money can't be recorded
twice, and cash above the balance is refused.

When an invoice is paid in full, the licence renews by one term from the old
end date, a receipt is emailed, and the banners go within a minute. Part
payments are recorded and the balance stays due. A payment Safaricom sends
twice, or that arrives through both callbacks, is counted once. A payment
with an unknown account number is kept: see it with `billing unmatched`, then
`billing match <id> INV-…`.

### Setting up M-Pesa (Daraja)

1. On the Daraja portal, create an app for the paybill and get its consumer key, consumer secret and passkey.
2. Give the platform its own address (for example `billing.oriokie.com`):
   - create the subdomain with `deploy/add_church_site.sh`, as for a church
   - set `TREASURY_PLATFORM_HOSTS=billing.oriokie.com` in `.env`
3. Enter the details:

       manage.py billing settings --paybill 123456 --mpesa-consumer-key ... \
           --mpesa-consumer-secret ... --mpesa-passkey ... \
           --public-base-url https://billing.oriokie.com --mpesa-environment production --mpesa on
       manage.py billing register-urls

The callback addresses are
`https://billing…/platform/pay/<secret token>/confirm|validate|prompt/`. Only
Safaricom knows the token, from `register-urls`. `--new-callback-token`
changes it, after which you run `register-urls` again.

## Reminders

`manage.py billing daily` (cron, once a day) raises renewal invoices and
sends reminders on the days in the schedule, counted from the end date:

    billing settings --reminder-days=-14,-7,-1,0,7,14,30,60,90 --sms on --email-reminders on

Reminders before the end go to the billing contact and the treasurers. From
the end date on, every office user is told: the licence has ended, then
read-only is coming, then it is read-only, then it is suspended (with the
data download address). The first day of suspension always gets a reminder
of its own, even when it is not in the schedule, so the suspended notice is
never skipped.

Each reminder is logged once per person, so a re-run never repeats one. On a
missed day, only the latest reminder due is sent, worded for the day it goes
out. Nothing goes to a training copy or to a paid invoice.

`billing daily --dry-run` only counts what a real run would raise and send:
no invoice is raised, no number is used, nothing is logged or sent.

The daily run also finishes any paid invoice whose licence renewal did not
complete (a database error in the middle of a payment callback), and numbers
and sends any receipt that was missed. A repeated M-Pesa callback does the
same at once. The database keeps one payment per M-Pesa code, whichever of
the two callbacks (paybill or prompt) brings it. SMS uses the platform's own SMS account
(`--sms-api-key`, `--sms-partner-id`, `--sms-shortcode`).

To pause one church, for example when a payment has been promised:

    billing pause <church> --until 2027-02-15 --reason "Promised by the board"

## Reports

`billing report --out billing.xlsx` writes one sheet per report:
- income by month
- invoices outstanding and overdue
- licences ending in 30, 60 and 90 days
- churches in grace or read-only
- churches per plan and per module

Phase 6 puts these on screen in the platform console.

## Not yet

- KRA eTIMS e-invoicing, once you are registered.
- Card payments (Paystack or Pesapal).
- Editing settings on screen (phase 6 console).
