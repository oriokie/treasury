# Licences

Phase 4 of the multi-church plan. A church's licence says which plan it is on,
which modules it may use, how many office users it may have and when it ends.
Platform staff manage licences with `manage.py licence`; a church's own users
only see them, on **Administration → Plan and billing** (treasurers).

## Who has what

| Install | Licence |
|---|---|
| Single-church mode (KWS today) | Every module, no end date. The control database is never read. |
| A church registered before phase 4, or with `church_add` | Every module, no end date (plan Complete). |
| `church_add ... --trial standard` | A trial of that plan for the trial length. |
| A training copy | Its parent church's licence. |
| A church on its own server | A signed licence file (below). |

## States

| State | When | What the church sees |
|---|---|---|
| Trial | During a trial | Everything in the plan; office users see a countdown |
| Active | Inside a paid term | Normal use |
| Ending soon | Last 30 days of the term | The treasurer sees a notice |
| Grace | Days 1 to 14 after the end | Full use; every office user sees a notice |
| Read-only | Days 15 to 90 | Every page and report opens; nothing can be added or changed. Signing in, passwords, two-factor, backups, exports and Plan and billing still work |
| Suspended | After day 90 | Only renewal and *Download all our data* (treasurer); scheduled work waits, off-site backups continue |
| Archived | 12 months suspended | As suspended; due to be taken offline (a platform step, later) |

Plan and billing shows these dates as one line, from full use to closed, with
today marked, next to what is due and how to pay it. When there is more than
one notice for the top of the page, only the most pressing shows, with a
button for the rest.

The lengths are settings (`licence settings`), and grace and read-only can be
changed for one church (`licence update --grace-days`). Nothing is ever
deleted and no user is ever removed.

A module that leaves a licence (a downgrade, or `licence modules --remove`)
becomes read-only rather than hidden, so its history stays visible. A module
the licence never had is off.

The office-user limit counts active treasurers, assistants, auditors, leaders
and elders. Member portal logins and platform superusers don't count. Adding
a user, copying one or giving someone an office role stops at the limit;
existing users are never touched. The member limit only warns.

## Commands

    manage.py licence plans
    manage.py licence plan standard --monthly-price 2500 --annual-price 25000 \
        --modules portal,messaging,budget,leaders,pledges,payables --staff-limit 8
    manage.py licence settings --grace-days 14 --readonly-days 90 \
        --support-contact "billing@example.org, 0700 000 000"

    manage.py licence show <church>
    manage.py licence history <church>
    manage.py licence trial <church> <plan> --reason "..."
    manage.py licence set-plan <church> <plan> --term annual --reason "..."
    manage.py licence renew <church> --term annual --reason "Paid INV-0042"
    manage.py licence extend <church> --until 2027-02-15 --reason "Board meets 10 Feb"
    manage.py licence modules <church> --add loans --remove assets --reason "..."
    manage.py licence update <church> --staff-limit 10 --reason "..."
    manage.py licence unlimited <church> --reason "..."

Every change to a church's licence needs `--reason` and is kept forever with
who made it and the licence before and after. Changes reach running web
workers within a minute.

Renewal adds a term from the old end date, so paying early loses nothing.
Paying during a hand extension or the grace period also runs on from the old
end date; paying later starts the new term on the day of payment.

Plan prices start at 0 because they are not decided yet. Changing a plan does
not change licences already on it until they are moved with `set-plan`.

## A church on its own server

    manage.py licence keygen --out /root/treasury-licence-key     # once, on the platform
    manage.py licence file <church> --key /root/treasury-licence-key/private.pem \
        --out church.licence

On the church's server set `TREASURY_LICENCE_FILE` to the file's path and
`TREASURY_LICENCE_PUBLIC_KEY` to `public.pem` (its path or its contents). The
signature is checked offline. A file that is missing, altered or signed by
another key leaves that install read-only, never locked out. Issue a new file
at each renewal.
