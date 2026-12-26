# Setting the church up for the first time

The order below matters. Each step depends on the one before it, and two of them
(**founding balances** and **the first year-end close**) are effectively one-way
doors — so do them deliberately, not in passing.

---

## 1. The church itself

**Settings → General.** Church name, currency, financial year start.

---

## 2. The funds

**Funds → New fund.** Every account money can sit in. For most SDA churches:

* **Trust funds** — money held for the conference: Tithe, Combined Offering, the
  various mission offerings. *This money is not the church's.* It is collected,
  held, and remitted, and every report keeps it separate for exactly that reason.
* **Local funds** — the church's own money: Local Church Budget (LCB) and its
  subgroups, development groups, welfare, building, and so on.

**Set the parent** for anything that belongs to a family (an LCB subgroup's
parent is the LCB fund). Subgroups inherit their parent's treatment, so you do
not have to configure each one.

---

## 3. Founding balances — the one-way door

**Funds → each fund → Edit → Founding balance**. (The Budget page no longer shows founding balances: they are a one-time setup figure, not part of a year's budget.)

This is what each fund held **on the day you start using this system**. It is a
**one-time figure, not a yearly one**.

Every later year's opening balance is *calculated* — the founding balance plus
every receipt, payment and transfer before that year. Nothing is carried forward
by hand at year end, because nothing needs to be. Which means:

> **Changing a founding balance later does not adjust "the opening". It silently
> rewrites that fund's balance in every year the church has ever recorded,
> backwards.**

So: get them right now, from your last hand-kept books. Once you close a year
(step 9), they lock automatically and cannot be edited again — because by then
they underpin an audited history.

Before the first close, compare the founding amounts with the opening journal
in **Accounting → Ledger integrity**. A difference equal to a fund’s founding
amount can indicate that its opening was never posted. Verify the original
books and back up the database first. For a verified missing opening in a new
installation, a treasurer can use **Accounting → Chart of accounts → Rebuild
ledger**. This regenerates postings for open periods from current source
records. It keeps locked vouchers, their reference numbers and manual journals.
If the opening month is locked, investigate before any formal reopening. Check the trial balance and each fund again at 31 December. Get a
review before rebuilding where prior statements have already been issued.
See [Checking journal entries](JOURNAL_REVIEW.md) for the checks and their limits.

If you have nothing to bring forward (a brand-new church, or you are starting the
system at a genuine zero), leave them at zero. That is a perfectly good answer.

---

## 4. Members

**Members → Import** (CSV) or add them one at a time.

Names and phone numbers. The phone number matters more than it looks: it is what
matches an M-Pesa payment to the person who sent it, automatically, for the rest
of the church's life. A member who pays from two lines can have both recorded
(**Member → Other phones**) and either will match.

---

## 5. The bank

**Settings → Channels → Bank accounts.** Add the account(s).

**Settings → Channels → Local Church Budget (LCB) funds.** Tell the system which
funds are LCB. Do not rely on the name — a fund called "Budget Main" is LCB if
you say it is, and the system will not guess.

---

## 6. Allocation rules

**Rules.** How a bank narration becomes a fund: `tithe` → Tithe, `lcb` → Local
Church Budget, `grp12` → Development Group 12.

You do not have to get this complete on day one. Anything the system cannot place
goes to a review queue, and you can teach it a rule from there in one click —
which is usually a faster way to build the rules than guessing at them up front.

**Rules → Development-group patterns** if your church numbers its dev groups in
some way the built-in patterns do not already recognise.

---

## 7. Opening the books

You are now ready to record. Two ways in:

* **Statements → Import** — a bank statement file. Allocates what it can,
  queues what it cannot.
* **Envelopes**, **Cash entry** — what came in on a Sabbath.

**Expenses → New** for money going out. **Payments** for cheques.

---

## 8. Optional, when you need them

* **Benevolent** — the welfare/bereavement scheme. Has its own setup wizard;
  start at *Benevolent → Schemes → Which pattern fits your church?*
* **Pledges** — campaign pledges and their fulfilment.
* **Bank register** — an independent record of what the bank says, checked
  against your books. Import from January; it is safe to re-import.
* **Telegram** — a bot for asking the books questions from a phone.

---

## 9. Closing the first year

**Balances roll over automatically.** Each fund opens on 1 January with its
founding balance plus all receipts, payments, refunds and transfers through
31 December. Do not enter those opening amounts again. January work can start
while the treasurers finish the December review.

1. Enter every December item using its correct date. Review outstanding
   approvals, unallocated gifts, advances, trust remittances and transfers.
2. Complete **Banking → Bank reconciliation** for the statement dated
   **31 December**. Compare it with the actual bank statement, explain
   outstanding items and confirm a zero difference. If more December items
   arrive, check the revised cash book against the worksheet and recompute
   before locking. A balanced worksheet can still be out of date.
3. In **Administration → Period locks & controls**, select December's
   **Checklist** before locking the month. Follow **Check ledger at 31 Dec**
   to compare the fund report with the general ledger. Check for differences
   and resolve or document them before closing. Review the fixed asset register
   against the ledger, especially for construction costs added to existing
   assets. Treasury uses dated improvements only when the original cost plus
   those payments agrees with the register. Check imported assets, manual
   edits and previously posted depreciation separately.
4. Save the year’s statements, reconciliation and any supporting schedules.
   A treasurer with export permission can choose **Save dated copy** on
   supported statements. Check the dates, filters and figures first. Open
   **Reports → Report library → Snapshots** to print the saved figures later.
   If the live figures change during review, check them again before saving.
   An early copy marked **Provisional** stays provisional. Save a new copy
   after the period ends. Retain the original exports with your records.
   Pause data entry and imports while the last checks and the close are in progress.
   At **Year-end close & carry-forward**, check the year and each fund.
   Sub-accounts have their own lines. Compare a consolidated parent with the
   sum of the parent and all its sub-accounts.
5. Close only after the last entries for 31 December have been recorded.
   The close becomes available on that date and can be completed later.
   With dual approval, a different treasurer confirms the figures. If the
   proposed balances change or the proposal predates the per-fund review
   feature, the initiator or an administrator must cancel it and start again.
   Cancelling a proposal keeps existing monthly locks.
6. Confirm the year shows **Closed**. Check the saved closing balances against
   the next year's openings and retain the original exports with the records.

Closing protects the founding balances, locks the twelve months and blocks
backdating into earlier years. A date filter alone does not lock entries.
A correction to an open period can change a later report for that period.
For a genuine correction to a closed year, an administrator must re-open
affected years starting with the latest. Re-opening removes that year's
close record and all its monthly locks. Keep the original exports, document
the correction, reconcile again and close the affected years in date order.

---

## The two things worth being slow about

1. **Founding balances.** They are the foundation the whole history is computed
   from. Wrong here is wrong everywhere, silently.
2. **The first year-end close.** Correcting it later requires a formal reopening.

Everything else can be corrected as you go, and is designed to be.
