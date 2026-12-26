# Checking journal entries

Open **Accounting → Ledger integrity** before signing statements and after
a large import. This page checks the records without modifying them.
It covers the full ledger. Use **Fund reconciliation** and **Trial balance**
with the intended closing date to check the figures for a particular period.

## What to review

1. Compare the first fund amounts with the opening journal. A deficit swaps
   the sides of the posting. Check the original bank balance separately.
2. Review the debit and credit totals, accounting equation, incomplete entries,
   duplicated vouchers, missing documents and unposted sources. Review shared
   bank references alongside the original bank statement and split instructions.
3. Inspect **Source differences**. The system compares receipt, expense,
   refund and transfer lines with the source date, amount, fund and expected
   account. A later change to a fund's mapping can explain a difference.
   Verify it against the signed documents before making any correction.
4. Compare each manual journal with its approval and supporting papers.
   Check asset cost, depreciation, disposals and transfers against the
   register. Verify loan principal and interest against lender statements.
   Review unsettled advances, unpaid bills and accruals on their schedules.
5. If a posting needs correction, retain the issued reports and take a backup.
   Review the source first. **Rebuild ledger** recreates open-period postings
   and preserves locked vouchers and manual journals. A locked error stays
   visible. Use the authorized correction process for a closed period.

## Expected entries

| Source | Debit | Credit |
| --- | --- | --- |
| Local receipt | Cash and bank | Mapped income |
| Trust receipt | Cash and bank | Trust payable |
| Confirmed unallocated bank credit | Cash and bank | Bank receipts pending allocation |
| Loan received | Cash and bank | Loans payable |
| Loan principal paid | Loans payable | Cash and bank |
| Loan interest expense | Applicable expense | Cash and bank |
| Approved operating expense | Applicable expense | Cash and bank |
| Trust remittance | Trust payable | Cash and bank |
| Expense refund | Cash and bank | Original voucher account |
| Transfer between local funds | Source equity | Destination equity |
| Capital purchase | Work in progress or linked asset | Cash and bank |
| Donated asset | Fixed assets | Applicable capital or designated fund |
| Depreciation | Depreciation expense | Accumulated depreciation |

A refund matched to a bank statement posts once. Banking cash already
receipted and recording a bank memo for an envelope do not create new
income. A pending bank credit awaiting confirmation can appear on the bank
schedule before journal recognition. Allocation of a confirmed receipt
replaces its temporary liability posting. A receipt reversal removes the
recognized amount. An inter-fund reversal adds an equal transfer back.

## Loans across December and January

When confirmation is required, check the held bank receipt against the
loan and its fund. Confirm it once. It then increases cash and principal
together. A reversal that would leave negative principal needs review.

For repayment and interest histories, the status filter uses the last
day of the selected period. Closing a loan in January leaves December's
active-loan history intact. Closed-year liability and maturity reports
read the recorded loan terms at final sign-off. A legacy loan with no
history at that time uses the available terms. Check it against the
signed agreement and keep the original schedule. Accrued interest is
indicative. Interest expense follows the posted payment.

## Upgrade checks

There is no automatic rewrite of prior journals. Review earlier unassigned
receipts credited to income and any stale memos, linked refunds or capital
costs. When needed the chart creates a pending receipts liability using
the first available liability code from 2500 to 2999. Existing codes stay
in place. Review historical trust disposal proceeds, refunded asset costs
and depreciation separately. Partial cash returns on staff advances follow
the existing settlement policy. Document the variance and approval.
