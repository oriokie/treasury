"""
Matching contributions to pledges.

Suggestions only by default — money is recognised by the existing giving flow;
this layer proposes which confirmed contributions could fulfil which pledge, and
the treasurer confirms. Nothing here creates or moves money.
"""
import datetime as dt
from decimal import Decimal
from difflib import SequenceMatcher

from django.db.models import Q

from members.services.matching import name_key
from giving.models import Transaction
from pledges.models import Pledge, PledgePayment


def applied_by_transaction():
    """How much of each contribution has already been applied to some pledge."""
    from django.db.models import Sum
    return {row["transaction_id"]: row["t"] or Decimal("0")
            for row in (PledgePayment.objects
                        .filter(transaction__isnull=False)
                        .values("transaction_id")
                        .annotate(t=Sum("amount")))}


def already_matched_txn_ids():
    """Contributions with nothing left to give — applied in FULL to some pledge.

    This used to be every contribution touched by any pledge at all, which
    stranded the remainder of a part-applied gift for good: a member who gave
    10,000 against a 4,000 pledge had 6,000 of their own money made permanently
    invisible to matching, and their pledge went on reading as unpaid however
    much they gave afterwards. A treasurer would then chase somebody who had
    already paid.

    That it was wrong is visible in the code it fed: `suggest_matches_for_pledge`
    computes how much of each candidate is still unapplied, and that
    subtraction could never once have found anything to subtract, because every
    such contribution had already been excluded here.
    """
    applied = applied_by_transaction()
    if not applied:
        return set()
    amounts = dict(Transaction.objects.filter(id__in=applied)
                   .values_list("id", "amount"))
    return {tid for tid, used in applied.items()
            if used >= amounts.get(tid, Decimal("0"))}


def campaign_fund_ids(campaign):
    """The funds a gift must land in to count toward this campaign: its target
    fund and every sub-account under it.

    The subtree is the whole point. A camp meeting appeal names CAMP MEETING as
    its fund, but no gift is ever recorded against it — the money lands in
    CAMP_1 … CAMP_30, the per-group sub-accounts. Comparing against the parent
    id alone therefore excluded every real contribution and let through the
    ones that were never meant for the appeal at all.

    Returns an empty set when the campaign names no fund, which the callers
    read as "this campaign cannot be scoped by fund" — not as "nothing
    matches".
    """
    from departments.models import subtree_ids
    # Memoised on the campaign instance. The bulk sweep asks this once per
    # pledge, and every pledge of one campaign resolves the same subtree — two
    # queries each, for the identical answer.
    cached = getattr(campaign, "_pledge_fund_ids", None)
    if cached is None:
        cached = subtree_ids([campaign.target_department_id])
        campaign._pledge_fund_ids = cached
    return cached


def _gift_is_for_campaign(txn, fund_ids):
    """Whether one contribution counts toward a campaign scoped to `fund_ids`.

    A gift with no fund on it does NOT count. It used to: the test read "if the
    campaign names a fund AND the gift names one, they must agree", so an
    unallocated credit skipped the check entirely and was applied to the
    pledge. Unallocated means nobody has yet said what the money was for, which
    is the opposite of evidence that it was for this appeal.
    """
    if not fund_ids:
        return True                  # campaign names no fund; nothing to scope by
    return txn.department_id in fund_ids


def _name_ratio(a, b):
    """Similarity of two names after the same keying the rest of matching uses."""
    ka, kb = name_key(a or ""), name_key(b or "")
    if not ka or not kb:
        return 0.0
    if ka == kb:
        return 1.0
    return SequenceMatcher(None, ka, kb).ratio()


def _fuzzy_threshold(cfg=None):
    """0 disables fuzzy suggestions; otherwise a ratio in (0, 1]."""
    from core.models import SiteConfig
    cfg = cfg or SiteConfig.get()
    raw = getattr(cfg, "pledge_match_fuzzy_threshold", None)
    if raw is None:
        return 0.84
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return val if val > 0 else 0.0


#: Cash and envelope receipts are typed by hand; bank credits usually arrive
#: with a member link or an exact payer name. Fuzzy name matching is therefore
#: only offered for these channels — the ones where a near-miss is common and
#: a treasurer still reviews before anything is linked.
_FUZZY_CHANNELS = (Transaction.Channel.CASH, Transaction.Channel.ENVELOPE)


def _pledge_phone_set(pledge):
    """Normalised phones this pledge may be paid from.

    Includes the member's primary and alternate numbers, the number recorded
    on the pledge itself (``submitted_contact``), and any extra phones /
    family-member phones on ``PledgeMatchAlias``.
    """
    return _pledge_identity(pledge)["phones"]


def _add_member_to_identity(member, phones, member_ids, name_keys, fuzzy_names):
    from members.models import normalize_phone
    if member is None:
        return
    member_ids.add(member.id)
    nk = name_key(member.name)
    if nk:
        name_keys.add(nk)
    fuzzy_names.append(member.name)
    n = normalize_phone(member.phone)
    if n:
        phones.add(n)
    for mp in member.phones.all():
        n = normalize_phone(mp.number)
        if n:
            phones.add(n)


def _pledge_identity(pledge):
    """Phones, member ids, and names that count as this pledgor for matching.

    Primary member + ``submitted_contact`` phone + ``MemberPhone`` rows, plus
    every ``PledgeMatchAlias`` (extra M-Pesa line or family member). Member ids
    also include anyone on the register who shares those phones (provisional
    bank-import duplicates).
    """
    from members.models import normalize_phone
    phones, member_ids, name_keys, fuzzy_names = set(), set(), set(), []

    _add_member_to_identity(
        getattr(pledge, "member", None),
        phones, member_ids, name_keys, fuzzy_names)

    sc = getattr(pledge, "submitted_contact", "") or ""
    if "/" in sc:
        n = normalize_phone(sc.rsplit("/", 1)[-1].strip())
        if n:
            phones.add(n)

    aliases = getattr(pledge, "match_aliases", None)
    if aliases is not None:
        for alias in aliases.all():
            if alias.phone:
                n = normalize_phone(alias.phone)
                if n:
                    phones.add(n)
            if alias.member_id:
                _add_member_to_identity(
                    alias.member, phones, member_ids, name_keys, fuzzy_names)

    member_ids |= _member_ids_sharing_phones(phones)
    return {
        "phones": phones,
        "member_ids": member_ids,
        "name_keys": name_keys,
        "fuzzy_names": fuzzy_names,
    }


def _member_ids_sharing_phones(phones):
    """Member ids whose primary or alternate number is in ``phones``."""
    if not phones:
        return set()
    from members.models import Member
    forms = _payer_phone_qs_values(phones)
    return set(Member.objects.filter(
        Q(phone__in=forms) | Q(phones__number__in=forms)
    ).values_list("id", flat=True).distinct())


def _payer_phone_qs_values(phones):
    """Forms of ``phones`` that may appear on Transaction.payer_phone.

    Member phones are normalised on save; bank CSV rows sometimes keep the
    local ``07…`` form. The candidate filter must see both.
    """
    out = set(phones)
    for ph in phones:
        if len(ph) == 12 and ph.startswith("254"):
            out.add("0" + ph[3:])
            out.add(ph[3:])
    return out


def _gift_is_from_pledgor(txn, identity, threshold):
    """Whether one gift was given by this pledgor (or an allowed alias), and how
    surely.

    ``"exact"`` for a register link (including a duplicate row sharing a
    recognised phone), the M-Pesa line, or the same name key; ``"fuzzy"`` for a
    hand-typed cash/envelope name that is only a near miss; ``None`` for
    somebody else's giving. Says nothing about fund or date — those are the
    caller's to apply, which is what lets the empty-preview diagnosis ask
    "was it excluded for being the wrong person, or the wrong fund?".
    """
    from members.models import normalize_phone
    phones = identity["phones"]
    member_ids = identity["member_ids"]
    name_keys = identity["name_keys"]
    fuzzy_names = identity["fuzzy_names"]

    if txn.member_id is not None and txn.member_id in member_ids:
        return "exact"
    if phones and normalize_phone(txn.payer_phone) in phones:
        return "exact"
    if name_keys and name_key(txn.payer_name or "") in name_keys:
        return "exact"
    if threshold > 0 and txn.channel in _FUZZY_CHANNELS:
        # Cash/envelope near-miss: unlinked, or linked to a provisional
        # duplicate under a mistyped name — not to a recognised pledgor id
        # (those already returned "exact" above).
        for name in fuzzy_names:
            if _name_ratio(name, txn.payer_name) >= threshold:
                return "fuzzy"
    return None


def candidate_contributions(pledge, window_days=None, allow_fuzzy=True, cfg=None):
    """Confirmed contributions that could be applied to this pledge.

    Includes gifts whose bank reference contains this pledge's ``match_code``
    (code first — even when the payer is someone else), plus gifts from the
    pledgor by FK / phone / name / fuzzy cash-envelope name, within the pledge
    window, in the campaign fund subtree, not already matched, not reversed.

    Returns a list of ``{"txn", "match"}`` where match is ``"code"``,
    ``"exact"``, or ``"fuzzy"``.
    """
    from core.models import SiteConfig
    from pledges.services.codes import _norm_code, codes_in_reference
    cfg = cfg or SiteConfig.get()
    if window_days is None:
        window_days = cfg.pledge_match_window_days or 400
    # From the pledge date, not a week before it. A gift given before the
    # promise was made cannot be payment of that promise — it was giving the
    # member had already done, and counting it toward the pledge credits them
    # twice while making the campaign look further along than it is. The grace
    # window that used to sit here was silently doing exactly that for anyone
    # who gave on the Sabbath and pledged the following week.
    start = pledge.start_date
    end = (pledge.end_date or dt.date.today()) + dt.timedelta(days=window_days)
    qs = (Transaction.objects.filter(direction=Transaction.Direction.CREDIT,
            confirmed=True, is_reversal=False, is_reversed=False,
            date__gte=start, date__lte=end)
          .exclude(id__in=already_matched_txn_ids()))
    # Match by FK, phone, or name. Bank import often links a gift to a
    # provisional member created from a truncated M-Pesa name — those rows
    # must still reach this pledge when the phone (or exact name) agrees.
    identity = _pledge_identity(pledge)
    phones = identity["phones"]
    member_ids = identity["member_ids"]
    q = (Q(member_id__in=member_ids)
         | Q(member__isnull=True, payer_name__isnull=False)
         | Q(member__isnull=True, payer_phone__gt=""))
    if phones:
        # Even when linked to an unrelated member id, the M-Pesa line is the
        # trusted signal — include those gifts so the loop can phone-match.
        q |= Q(payer_phone__in=list(_payer_phone_qs_values(phones)))
    threshold = _fuzzy_threshold(cfg) if allow_fuzzy else 0.0
    if threshold > 0:
        # Cash/envelope near-misses may be linked to a provisional duplicate;
        # pull them into the loop so fuzzy can still fire.
        q |= Q(channel__in=_FUZZY_CHANNELS, payer_name__gt="")
    code = _norm_code(getattr(pledge, "match_code", "") or "")
    member_code = _norm_code(getattr(getattr(pledge, "member", None), "match_code", "") or "")
    if len(code) >= 4:
        # Any gift whose reference contains this pledge's code — payer ignored.
        q |= Q(reference__icontains=pledge.match_code)
    if len(member_code) >= 4 and member_code != code:
        q |= Q(reference__icontains=pledge.member.match_code)
    qs = qs.filter(q)
    fund_ids = campaign_fund_ids(pledge.campaign)
    out = []
    for t in qs.select_related("department", "member"):
        ref_n = codes_in_reference(t.reference)
        if code and len(code) >= 4 and code in ref_n:
            match = "code"
        elif member_code and len(member_code) >= 4 and member_code in ref_n:
            match = "code"
        else:
            match = _gift_is_from_pledgor(t, identity, threshold)
        if not match:
            continue
        if not _gift_is_for_campaign(t, fund_ids):
            continue
        out.append({"txn": t, "match": match})
    # Code and exact before fuzzy so a clear link is preferred when both exist.
    rank = {"code": 0, "exact": 1, "fuzzy": 2}
    out.sort(key=lambda r: (rank.get(r["match"], 9), r["txn"].id))
    return out


def suggest_matches_for_pledge(pledge, allow_fuzzy=True, cfg=None):
    """Return candidate contributions with how much of each is still unapplied.

    The subtraction here is what makes a part-applied gift usable again, so it
    is also what stops one being applied twice: a gift already spent down to
    nothing yields `free` of zero and drops out.
    """
    cands = candidate_contributions(pledge, allow_fuzzy=allow_fuzzy, cfg=cfg)
    applied_by_txn = {}
    for pp in PledgePayment.objects.filter(
            transaction__in=[c["txn"].id for c in cands]):
        applied_by_txn[pp.transaction_id] = (
            applied_by_txn.get(pp.transaction_id, Decimal("0")) + pp.amount)
    rows = []
    for c in cands:
        t = c["txn"]
        free = t.amount - applied_by_txn.get(t.id, Decimal("0"))
        if free > 0:
            rows.append({"txn": t, "free": free, "match": c["match"]})
    return rows


#: Statuses that still expect payment. LAPSED is included so an overdue promise
#: can still be filled; FULFILLED is not (surplus is handled separately).
_OPEN_FOR_FILL = (Pledge.Status.ACTIVE, Pledge.Status.LAPSED)


def _member_has_other_outstanding(pledge):
    """Whether this member still has another open pledge to fill.

    Surplus (giving beyond a completed promise) stays on that promise only when
    there is nowhere else for it to go. If another pledge is still open, the
    extra belongs there first. Fulfilled pledges do not count as owing.
    """
    for p in (Pledge.objects.filter(member_id=pledge.member_id,
                                    status__in=_OPEN_FOR_FILL)
              .exclude(pk=pledge.pk)):
        if p.outstanding > 0:
            return True
    return False


def _members_still_owing(plan):
    """Member ids who will still have an open balance after `plan` is applied."""
    planned = {}
    for row in plan:
        if row.get("surplus"):
            continue
        pid = row["pledge"].id
        planned[pid] = planned.get(pid, Decimal("0")) + row["amount"]
    owing = set()
    qs = Pledge.objects.filter(status__in=_OPEN_FOR_FILL).select_related(None)
    for p in qs.only("id", "member_id", "amount"):
        left = p.outstanding - planned.get(p.id, Decimal("0"))
        if left > 0:
            owing.add(p.member_id)
    return owing


def plan_auto_match_pledge(pledge, applied_by_txn=None, max_apply=None,
                           allow_fuzzy=True, cfg=None, allow_surplus=False,
                           surplus_only=False):
    """Propose matches for one pledge without writing. Returns
    [{pledge, txn, amount, match, surplus}, …].

    `applied_by_txn` is a mutable map of contribution_id → already-applied
    amount. Callers that walk several pledges (the bulk preview) pass one map
    so a gift's remainder stays visible to the next pledge — the same way a
    real sweep would consume it.

    Outstanding is filled first. Leftover of a gift is then kept on this
    pledge (`allow_surplus`) only when the member has no other open promise —
    otherwise the remainder is left for those pledges.
    """
    if pledge.status in (Pledge.Status.CANCELLED, Pledge.Status.DRAFT):
        return []
    outstanding = Decimal("0") if surplus_only else pledge.outstanding
    if outstanding <= 0 and not (allow_surplus or surplus_only):
        return []
    if applied_by_txn is None:
        applied_by_txn = applied_by_transaction()
    if allow_surplus and not surplus_only and outstanding <= 0:
        if _member_has_other_outstanding(pledge):
            return []
    rows = []
    applied_total = Decimal("0")

    def _take(t, apply_amt, match, surplus=False):
        nonlocal applied_total
        rows.append({"pledge": pledge, "txn": t, "amount": apply_amt,
                     "match": match, "surplus": surplus})
        applied_by_txn[t.id] = applied_by_txn.get(t.id, Decimal("0")) + apply_amt
        applied_total += apply_amt

    cands = candidate_contributions(pledge, allow_fuzzy=allow_fuzzy, cfg=cfg)
    if outstanding > 0:
        for c in cands:
            if outstanding <= 0:
                break
            t = c["txn"]
            free = t.amount - applied_by_txn.get(t.id, Decimal("0"))
            if free <= 0:
                continue
            apply_amt = min(free, outstanding)
            if max_apply is not None:
                apply_amt = min(apply_amt, max_apply - applied_total)
                if apply_amt <= 0:
                    break
            _take(t, apply_amt, c["match"], surplus=False)
            outstanding -= apply_amt

    do_surplus = surplus_only or (
        allow_surplus and not _member_has_other_outstanding(pledge))
    if do_surplus:
        for c in cands:
            t = c["txn"]
            free = t.amount - applied_by_txn.get(t.id, Decimal("0"))
            if free <= 0:
                continue
            apply_amt = free
            if max_apply is not None:
                apply_amt = min(apply_amt, max_apply - applied_total)
                if apply_amt <= 0:
                    break
            # Same (pledge, txn) already in this plan: top up that row rather
            # than emit a second, so the preview checkbox key stays unique.
            existing = next((r for r in rows if r["txn"].id == t.id), None)
            if existing is not None:
                existing["amount"] += apply_amt
                existing["surplus"] = True
                applied_by_txn[t.id] = applied_by_txn.get(t.id, Decimal("0")) + apply_amt
                applied_total += apply_amt
            else:
                _take(t, apply_amt, c["match"], surplus=True)
    return rows


def plan_auto_match_all(campaign=None, allow_fuzzy=True, cfg=None):
    """Dry-run of the bulk sweep: what auto-match would link, without writing.

    Outstanding pledges are filled first (newest first). Gift remainder then
    goes to any other open pledge of the same member; only when none remain is
    leftover kept on a completed pledge so it still shows on the tracker.
    Returns [{pledge, txn, amount, match, surplus}, …].
    """
    qs = (Pledge.objects.filter(status__in=_OPEN_FOR_FILL)
          .select_related("campaign", "member", "campaign__target_department")
          .prefetch_related("member__phones", "match_aliases__member__phones"))
    if campaign:
        qs = qs.filter(campaign=campaign)
    applied_by_txn = applied_by_transaction()
    shared = {}
    plan = []
    # Active before lapsed so current promises take gift remainder first.
    from django.db.models import Case, IntegerField, When
    for pledge in qs.order_by(
            Case(When(status=Pledge.Status.ACTIVE, then=0), default=1,
                 output_field=IntegerField()),
            "-start_date", "-id"):
        pledge.campaign = shared.setdefault(pledge.campaign_id, pledge.campaign)
        plan.extend(plan_auto_match_pledge(
            pledge, applied_by_txn=applied_by_txn,
            allow_fuzzy=allow_fuzzy, cfg=cfg, allow_surplus=False))

    owing = _members_still_owing(plan)
    surplus_qs = (Pledge.objects.filter(
                    status__in=(Pledge.Status.ACTIVE, Pledge.Status.FULFILLED))
                  .select_related("campaign", "member",
                                  "campaign__target_department")
                  .prefetch_related("member__phones", "match_aliases__member__phones"))
    if campaign:
        surplus_qs = surplus_qs.filter(campaign=campaign)
    for pledge in surplus_qs:
        if pledge.member_id in owing:
            continue
        pledge.campaign = shared.setdefault(pledge.campaign_id, pledge.campaign)
        plan.extend(plan_auto_match_pledge(
            pledge, applied_by_txn=applied_by_txn,
            allow_fuzzy=allow_fuzzy, cfg=cfg, surplus_only=True))
    merged = []
    index = {}
    for row in plan:
        key = (row["pledge"].id, row["txn"].id)
        if key in index:
            prev = merged[index[key]]
            prev["amount"] += row["amount"]
            prev["surplus"] = prev.get("surplus") or row.get("surplus")
        else:
            index[key] = len(merged)
            merged.append(row)
    return merged


def diagnose_empty_plan(campaign=None, cfg=None, pledge_scan_limit=200):
    """Why the sweep proposed nothing — in terms of this church's own data.

    "Nothing to auto-match" has several very different causes, and the screen
    used to recite the matching rules instead of saying which one applies. A
    treasurer whose pledges are all still DRAFT (every public-form submission
    starts there, and a draft is never matched) was reading a page that implied
    the gifts were the problem.

    So each cause is counted rather than described: promises awaiting approval,
    nothing owing, or giving that WAS recognised as the pledgor's but was
    excluded for a stated reason — unconfirmed, wrong fund, dated before the
    promise, past the window, already applied.

    Returns ``{"reasons": [sentence, …], "counts": {…}}``. Read-only.
    """
    from core.models import SiteConfig
    from members.models import normalize_phone
    cfg = cfg or SiteConfig.get()

    scoped = Pledge.objects.all()
    if campaign:
        scoped = scoped.filter(campaign=campaign)
    drafts = scoped.filter(status=Pledge.Status.DRAFT).count()
    open_qs = (scoped.filter(status__in=_OPEN_FOR_FILL)
               .select_related("member", "campaign",
                               "campaign__target_department")
               .prefetch_related("member__phones", "match_aliases__member__phones"))
    owing = [p for p in open_qs if p.outstanding > 0]

    counts = {"draft_pledges": drafts, "open_pledges": len(open_qs),
              "owing_pledges": len(owing), "gifts_from_pledgors": 0,
              "unconfirmed": 0, "reversed": 0, "already_applied": 0,
              "before_pledge_start": 0, "past_window": 0,
              "unallocated_fund": 0, "wrong_fund": 0}
    reasons = []

    if drafts:
        reasons.append(
            f"{drafts} pledge(s) are still awaiting approval. A draft is never "
            "matched — approve them first and run this again.")
    if not open_qs:
        # A fulfilled promise has left the open set, so "no open pledges" and
        # "every pledge is paid" arrive here identically — and telling a
        # treasurer there are no pledges when the tracker plainly shows several
        # is how a working sweep gets reported as broken.
        done = scoped.filter(status=Pledge.Status.FULFILLED).count()
        counts["fulfilled_pledges"] = done
        if done:
            reasons.append(
                f"All {done} pledge(s) here are paid in full — there is "
                "nothing left to match.")
        elif not drafts:
            reasons.append(
                "There are no active or lapsed pledges to match against.")
        return {"reasons": reasons, "counts": counts}
    if not owing:
        reasons.append(
            f"All {len(open_qs)} open pledge(s) are already paid in full, so "
            "there is nothing left to fill.")
        return {"reasons": reasons, "counts": counts}

    # Which gifts the rules DID recognise as a pledgor's, so the exclusion that
    # removed them can be named. Date and fund are deliberately not filtered
    # here — being excluded by them is the answer we are looking for.
    window = cfg.pledge_match_window_days or 400
    threshold = _fuzzy_threshold(cfg)
    fully_matched = already_matched_txn_ids()
    credits = (Transaction.objects.filter(direction=Transaction.Direction.CREDIT)
               .select_related("member"))
    for pledge in owing[:pledge_scan_limit]:
        identity = _pledge_identity(pledge)
        fund_ids = campaign_fund_ids(pledge.campaign)
        end = (pledge.end_date or dt.date.today()) + dt.timedelta(days=window)
        for t in credits:
            if not _gift_is_from_pledgor(t, identity, threshold):
                continue
            counts["gifts_from_pledgors"] += 1
            if not t.confirmed:
                counts["unconfirmed"] += 1
            elif t.is_reversal or t.is_reversed:
                counts["reversed"] += 1
            elif t.id in fully_matched:
                counts["already_applied"] += 1
            elif t.date < pledge.start_date:
                counts["before_pledge_start"] += 1
            elif t.date > end:
                counts["past_window"] += 1
            elif fund_ids and not t.department_id:
                counts["unallocated_fund"] += 1
            elif fund_ids and t.department_id not in fund_ids:
                counts["wrong_fund"] += 1

    if not counts["gifts_from_pledgors"]:
        reasons.append(
            "No giving is on record for the members who pledged. A gift is "
            "recognised by their register link, M-Pesa number, or name as it "
            "was entered.")
        return {"reasons": reasons, "counts": counts}

    if counts["already_applied"]:
        reasons.append(
            f"{counts['already_applied']} gift(s) from these members are "
            "already applied to a pledge.")
    if counts["unconfirmed"]:
        # Allocated and confirmed are different states: the fund may already
        # be right while the confirmation hold keeps the gift out of the
        # ledger. "Review queue" was the wrong place — that screen is for
        # gifts the rules could not allocate.
        reasons.append(
            f"{counts['unconfirmed']} gift(s) are allocated but still held "
            "unconfirmed (Statements → gifts awaiting confirmation). "
            "Unconfirmed giving is never matched.")
    if counts["wrong_fund"]:
        reasons.append(
            f"{counts['wrong_fund']} gift(s) went to a fund outside the "
            "campaign's own fund and its sub-accounts. Only money given to the "
            "appeal fulfils the appeal"
            + (" (Settings → Pledges → same fund only)."
               if cfg.pledge_match_same_fund_only else "."))
    if counts["unallocated_fund"]:
        reasons.append(
            f"{counts['unallocated_fund']} gift(s) have no fund on them yet. "
            "Allocate them first — unallocated money is not yet evidence of "
            "what it was for.")
    if counts["before_pledge_start"]:
        reasons.append(
            f"{counts['before_pledge_start']} gift(s) were given before the "
            "pledge date, so they cannot be payment of that promise. Correct "
            "the pledge's start date if it was recorded late.")
    if counts["past_window"]:
        reasons.append(
            f"{counts['past_window']} gift(s) fall past the {window}-day "
            "matching window after the pledge's end date "
            "(Settings → Pledges → matching window).")
    return {"reasons": reasons, "counts": counts}


def explain_pledge_gifts(pledge, cfg=None, limit=60):
    """Every gift the rules recognise as this pledgor's, and its verdict.

    ``diagnose_empty_plan`` answers "why did the sweep propose nothing" in
    totals across a campaign. It cannot answer the question a treasurer
    actually arrives with, which is about one line on one member's page: this
    gift is right here, from this member, to this appeal — why is it not on the
    pledge? Counting it among "3 gifts went to another fund" leaves them to
    guess which three, and a sweep that is working as designed then reads as a
    sweep that is broken.

    So the verdict is given per gift, naming the fund and the dates involved.
    Date and fund are deliberately not filtered out of the scan — being
    excluded by them is the answer being looked for.

    Returns ``[{"txn", "match", "ok", "verdict", "detail"}, …]``, newest first.
    Read-only.
    """
    from core.models import SiteConfig
    cfg = cfg or SiteConfig.get()
    member = pledge.member
    if member is None:
        return []
    window = cfg.pledge_match_window_days or 400
    threshold = _fuzzy_threshold(cfg)
    identity = _pledge_identity(pledge)
    phones = identity["phones"]
    siblings = identity["member_ids"]
    fund_ids = campaign_fund_ids(pledge.campaign)
    end = (pledge.end_date or dt.date.today()) + dt.timedelta(days=window)
    applied = applied_by_transaction()

    q = (Q(member_id__in=siblings)
         | Q(member__isnull=True, payer_name__gt="")
         | Q(member__isnull=True, payer_phone__gt=""))
    if phones:
        q |= Q(payer_phone__in=list(_payer_phone_qs_values(phones)))
    if threshold > 0:
        q |= Q(channel__in=_FUZZY_CHANNELS, payer_name__gt="")
    qs = (Transaction.objects.filter(direction=Transaction.Direction.CREDIT)
          .filter(q).select_related("department", "member")
          .order_by("-date", "-id"))

    fund_name = getattr(pledge.campaign.target_department, "name", None)
    out = []
    for t in qs[:limit * 4]:
        match = _gift_is_from_pledgor(t, identity, threshold)
        if not match:
            continue
        free = t.amount - applied.get(t.id, Decimal("0"))
        gift_fund = getattr(t.department, "name", None) or "no fund"
        if not t.confirmed:
            # "Allocated" and "confirmed" are two different states, and saying
            # only "unconfirmed" invites the fair objection that the gift has
            # plainly been allocated. It has: the fund is right, and the money
            # is still held out of the ledger.
            verdict, detail = "Not matched", (
                f"Allocated to {gift_fund}, but still held unconfirmed, so it "
                "is not in the ledger or any balance yet and no pledge can be "
                "matched to it. Confirm it under Statements → gifts awaiting "
                "confirmation.")
        elif t.is_reversal or t.is_reversed:
            verdict, detail = "Not matched", "The gift was reversed."
        elif free <= 0:
            verdict, detail = "Already applied", (
                "The whole gift is already applied to a pledge.")
        elif t.date < pledge.start_date:
            verdict, detail = "Not matched", (
                f"Given {t.date:%d/%m/%y}, before this pledge's start date of "
                f"{pledge.start_date:%d/%m/%y} — a gift cannot pay a promise "
                "that was not yet made. Correct the start date if the pledge "
                "was recorded late.")
        elif t.date > end:
            verdict, detail = "Not matched", (
                f"Given {t.date:%d/%m/%y}, past the {window}-day matching "
                "window (Settings → Pledges → matching window).")
        elif fund_ids and not t.department_id:
            verdict, detail = "Not matched", (
                "The gift has no fund on it yet. Allocate it first.")
        elif fund_ids and t.department_id not in fund_ids:
            verdict, detail = "Not matched", (
                f"Given to {gift_fund}, which is not "
                f"{fund_name or 'this campaign’s fund'} nor one of its "
                "sub-accounts. Only money given to the appeal fulfils it — "
                "move the gift's fund, or point the campaign at the fund the "
                "money actually lands in.")
        else:
            verdict, detail = "Will match", (
                f"KES {free:,.0f} of this gift is free and in {gift_fund}. "
                "Run auto-match, or add it by hand.")
        out.append({"txn": t, "match": match, "ok": verdict == "Will match",
                    "verdict": verdict, "detail": detail})
        if len(out) >= limit:
            break
    return out


def apply_planned_matches(rows, user=None):
    """Write PledgePayment links for a plan from `plan_auto_match_*`.

    Re-caps each row against current gift free balance so a stale preview
    cannot over-apply a contribution. Fill rows are also capped at outstanding;
    surplus rows (giving beyond a completed promise, with no other open pledge)
    are not. Returns (pledges_touched, total_applied). Creates links only —
    never money.
    """
    touched = set()
    total = Decimal("0")
    # Outstanding can shrink as we write earlier rows of the same pledge.
    outstanding_left = {}
    free_left = dict(applied_by_transaction())  # tid → already applied in DB
    for row in rows:
        pledge, txn, want = row["pledge"], row["txn"], row["amount"]
        surplus = bool(row.get("surplus"))
        if want <= 0:
            continue
        if pledge.id not in outstanding_left:
            outstanding_left[pledge.id] = pledge.outstanding
        out = outstanding_left[pledge.id]
        already = free_left.get(txn.id, Decimal("0"))
        free = txn.amount - already
        if surplus:
            apply_amt = min(want, free)
        else:
            if out <= 0:
                continue
            apply_amt = min(want, free, out)
        if apply_amt <= 0:
            continue
        # One row per (pledge, contribution) — the model enforces it. So a
        # pledge drawing MORE from a gift it has already partly used tops up
        # the existing row rather than adding a second.
        existing = PledgePayment.objects.filter(
            pledge=pledge, transaction=txn).first()
        if existing is not None:
            existing.amount += apply_amt
            existing.save(update_fields=["amount"])
        else:
            PledgePayment.objects.create(
                pledge=pledge, transaction=txn, amount=apply_amt,
                date=txn.date, source=PledgePayment.Source.AUTO,
                matched_by=user, note="Auto-matched")
        free_left[txn.id] = already + apply_amt
        if not surplus:
            outstanding_left[pledge.id] = out - apply_amt
        touched.add(pledge.id)
        total += apply_amt
    return len(touched), total


def auto_match_pledge(pledge, user=None, max_apply=None, allow_fuzzy=True,
                      allow_surplus=None):
    """Apply candidate contributions to a pledge.

    Fills outstanding first. Leftover is kept on this pledge when the member
    has no other open promise (so extra giving still shows on the tracker).
    Returns the total newly applied. Creates PledgePayment links only — never
    money."""
    if allow_surplus is None:
        allow_surplus = not _member_has_other_outstanding(pledge)
    plan = plan_auto_match_pledge(pledge, max_apply=max_apply,
                                  allow_fuzzy=allow_fuzzy,
                                  allow_surplus=allow_surplus)
    _touched, total = apply_planned_matches(plan, user=user)
    return total


def auto_match_all(user=None, campaign=None, allow_fuzzy=True):
    """Sweep all active, unpaid pledges and auto-match available contributions.
    Returns (pledges_touched, total_applied)."""
    return apply_planned_matches(
        plan_auto_match_all(campaign=campaign, allow_fuzzy=allow_fuzzy),
        user=user)


def _pledges_for_campaign_by_identity(txn, campaign, *, cfg, include_fulfilled,
                                      extra_statuses, preferred_item=None,
                                      credited_member_only=False):
    """Open pledges on ``campaign`` that belong to the gift's person.

    Used when the narration carries a campaign ``PC…`` code or an item name
    instead of a personal ``PG…`` code. Identity is the credited member, else
    the M-Pesa phone / name. When ``preferred_item`` is set (narration named
    that item), those pledges are listed first so matching fills them before
    the member's other promises on the same appeal.
    """
    allowed = list(_OPEN_FOR_FILL)
    if include_fulfilled:
        allowed.append(Pledge.Status.FULFILLED)
    allowed.extend(extra_statuses)

    qs = (Pledge.objects.filter(campaign=campaign, status__in=allowed)
          .select_related("member", "campaign", "item"))
    member = txn.member
    # When a treasurer has already credited a register member, only that
    # member's pledges qualify — payer phone must not pull in someone else.
    out = []
    window = cfg.pledge_match_window_days or 400
    same_fund_only = cfg.pledge_match_same_fund_only
    fund_ids = campaign_fund_ids(campaign) if same_fund_only else None
    for p in qs:
        if p.outstanding <= 0 and not include_fulfilled:
            continue
        start = p.start_date - dt.timedelta(days=7)
        end = (p.end_date or dt.date.today()) + dt.timedelta(days=window)
        if not (start <= txn.date <= end):
            continue
        if same_fund_only and not _gift_is_for_campaign(txn, fund_ids):
            continue
        identity = _pledge_identity(p)
        if credited_member_only:
            if member is not None and member.pk in identity["member_ids"]:
                out.append(p)
            continue
        if member is not None and member.pk in identity["member_ids"]:
            out.append(p)
            continue
        # Exact identity only (phone / name) — fuzzy stays on the general path.
        if _gift_is_from_pledgor(txn, identity, threshold=0.0) == "exact":
            out.append(p)
    if preferred_item is not None and out:
        pref = [p for p in out if p.item_id == preferred_item.pk]
        rest = [p for p in out if p.item_id != preferred_item.pk]
        out = pref + rest
    return out


# ---------------------------------------------------------------------------
# Inline matching hook (Phase 2) — called when a new contribution is created.
# Behaviour is parameterised by SiteConfig.pledge_match_mode:
#   OFF      -> do nothing
#   SUGGEST  -> create a pending PledgeMatchSuggestion for a treasurer to confirm
#   AUTO     -> apply the match immediately (capped at the pledge's outstanding)
# It NEVER moves money — money already moved via the contribution itself.
# ---------------------------------------------------------------------------
def active_pledges_for_contribution(txn, cfg=None, include_fulfilled=False,
                                    credited_member_only=False,
                                    extra_statuses=()):
    """Pledges this contribution could plausibly fulfil.

    **Match code first.** If the bank/M-Pesa reference contains a recognised
    pledge ``match_code``, only that pledge is returned — even when the payer
    is a different pledged member. That is how one pledgor contributes toward
    another's promise.

    Otherwise: same member (FK, phone, name key, or fuzzy cash/envelope name),
    contribution dated within the pledge window, and — when the setting
    requires it — the contribution's fund matching the campaign's target fund.

    Open pledges only, unless ``include_fulfilled`` so leftover giving can
    still land on a completed promise when the member has nothing else owing.
    """
    from core.models import SiteConfig
    from members.models import normalize_phone
    from pledges.services.codes import find_pledge_by_code
    cfg = cfg or SiteConfig.get()
    if txn.direction != Transaction.Direction.CREDIT or not txn.confirmed:
        return []
    if txn.is_reversal or txn.is_reversed:
        return []

    # --- Code wins over identity -------------------------------------------
    from pledges.services.codes import (
        find_campaign_item_by_reference, find_member_by_code,
        find_pledge_by_code, find_pledge_campaign_by_code,
    )
    coded = find_pledge_by_code(txn.reference or "")
    if coded is None:
        # Member-level code: any recognised open pledge of that member.
        coded_member = find_member_by_code(txn.reference or "")
        if coded_member is not None:
            allowed = list(_OPEN_FOR_FILL)
            if include_fulfilled:
                allowed.append(Pledge.Status.FULFILLED)
            allowed.extend(extra_statuses)
            # MB… never references a closed/draft pledge campaign — only
            # ACTIVE campaigns can be matched this way (PG… can still target
            # a specific pledge even on a closed campaign).
            from pledges.models import PledgeCampaign
            qs = (Pledge.objects.filter(
                    member=coded_member, status__in=allowed,
                    campaign__status=PledgeCampaign.Status.ACTIVE)
                  .select_related("member", "campaign"))
            out = []
            window = cfg.pledge_match_window_days or 400
            same_fund_only = cfg.pledge_match_same_fund_only
            fund_cache = {}
            for p in qs:
                if p.outstanding <= 0 and not include_fulfilled:
                    continue
                start = p.start_date - dt.timedelta(days=7)
                end = (p.end_date or dt.date.today()) + dt.timedelta(days=window)
                if not (start <= txn.date <= end):
                    continue
                if same_fund_only:
                    camp_id = p.campaign_id
                    if camp_id not in fund_cache:
                        fund_cache[camp_id] = campaign_fund_ids(p.campaign)
                    if not _gift_is_for_campaign(txn, fund_cache[camp_id]):
                        continue
                out.append(p)
            return out

        # Campaign PC… code, or an item name in the narration: fill this
        # member's open pledges on that campaign (phone / credited member).
        # Several item pledges for the same person are filled largest-first
        # by handle_new_contribution.
        pcamp = find_pledge_campaign_by_code(txn.reference or "")
        item_hit = None
        if pcamp is None:
            item_hit = find_campaign_item_by_reference(txn.reference or "")
            if item_hit is not None:
                pcamp = item_hit.campaign
        if pcamp is not None:
            return _pledges_for_campaign_by_identity(
                txn, pcamp, cfg=cfg,
                include_fulfilled=include_fulfilled,
                extra_statuses=extra_statuses,
                preferred_item=item_hit,
                credited_member_only=credited_member_only)

    if coded is not None:
        allowed = list(_OPEN_FOR_FILL)
        if include_fulfilled:
            allowed.append(Pledge.Status.FULFILLED)
        allowed.extend(extra_statuses)
        if coded.status not in allowed:
            return []
        if coded.outstanding <= 0 and not include_fulfilled:
            return []
        window = cfg.pledge_match_window_days or 400
        start = coded.start_date - dt.timedelta(days=7)
        end = (coded.end_date or dt.date.today()) + dt.timedelta(days=window)
        if not (start <= txn.date <= end):
            return []
        if cfg.pledge_match_same_fund_only:
            fund_ids = campaign_fund_ids(coded.campaign)
            if not _gift_is_for_campaign(txn, fund_ids):
                return []
        return [coded]

    member = txn.member
    nk = name_key(txn.payer_name or "")
    txn_phone = normalize_phone(txn.payer_phone)
    # After a treasurer credits the gift to a specific register member, that
    # member is who the gift is *for*. Payer phone/name must not keep or
    # rematch a different pledgor's promise — that is how "/pledges/<id>/"
    # went on counting a gift that had been reassigned.
    if credited_member_only and member is not None:
        nk = ""
        txn_phone = None
    if not member and not nk and not txn_phone:
        return []
    statuses = list(_OPEN_FOR_FILL)
    if include_fulfilled:
        statuses.append(Pledge.Status.FULFILLED)
    statuses.extend(extra_statuses)
    qs = (Pledge.objects.filter(status__in=statuses)
          .select_related("member", "campaign")
          .prefetch_related("member__phones", "match_aliases__member__phones"))
    out = []
    fund_cache = {}
    same_fund_only = cfg.pledge_match_same_fund_only
    window = cfg.pledge_match_window_days or 400
    threshold = _fuzzy_threshold(cfg)
    for p in qs:
        identity = _pledge_identity(p)
        # member / phone / name / fuzzy — same rules as the bulk matcher
        if member and member.id in identity["member_ids"]:
            ok = True
        elif txn_phone and txn_phone in identity["phones"]:
            ok = True
        elif nk and nk in identity["name_keys"]:
            ok = True
        elif (threshold > 0
              and txn.channel in _FUZZY_CHANNELS
              and (not member or member.id not in identity["member_ids"])
              and any(_name_ratio(n, txn.payer_name) >= threshold
                      for n in identity["fuzzy_names"])):
            ok = True
        else:
            ok = False
        if not ok:
            continue
        if p.outstanding <= 0 and not include_fulfilled:
            continue
        # date window
        start = p.start_date - dt.timedelta(days=7)
        end = (p.end_date or dt.date.today()) + dt.timedelta(days=window)
        if not (start <= txn.date <= end):
            continue
        # fund match (optional) — the campaign's fund OR any of its
        # sub-accounts, and an unallocated gift is not evidence of intent.
        # Cached per campaign: the sweep runs this for every active pledge, and
        # the pledges of one campaign all resolve the same subtree.
        if same_fund_only:
            camp_id = p.campaign_id
            if camp_id not in fund_cache:
                fund_cache[camp_id] = campaign_fund_ids(p.campaign)
            if not _gift_is_for_campaign(txn, fund_cache[camp_id]):
                continue
        out.append(p)
    return out


def handle_new_contribution(txn, user=None, cfg=None,
                            credited_member_only=False):
    """Entry point called after a contribution is created. Returns a short string
    describing what happened (or None). Safe to call from any create path; never
    raises in a way that would break the contribution itself."""
    from core.models import SiteConfig
    from core.modules import is_writable
    if not is_writable("pledges"):
        # Pledges is read-only or off (Settings -> Modules): its records are
        # frozen. `manage.py resync_pledge_payments` catches up once it is on.
        return None
    try:
        cfg = cfg or SiteConfig.get()
        mode = cfg.pledge_match_mode
        if mode == SiteConfig.PledgeMatchMode.OFF:
            return None
        pledges = active_pledges_for_contribution(
            txn, cfg, credited_member_only=credited_member_only)
        fulfilled = active_pledges_for_contribution(
            txn, cfg, include_fulfilled=True,
            credited_member_only=credited_member_only)
        owing = [p for p in pledges if p.outstanding > 0]
        owing.sort(key=lambda p: (-p.outstanding, -p.id))
        if not owing and not fulfilled:
            return None
        if mode == SiteConfig.PledgeMatchMode.AUTO:
            remaining = txn.amount
            applied_total = Decimal("0")
            last = None
            for pledge in owing:
                if remaining <= 0:
                    break
                applied = auto_match_pledge(
                    pledge, user=user, max_apply=remaining, allow_surplus=False)
                remaining -= applied
                applied_total += applied
                last = pledge
            if remaining > 0:
                target = last
                if target is None or _member_has_other_outstanding(target):
                    target = None
                    for p in fulfilled:
                        if p.outstanding <= 0 and not _member_has_other_outstanding(p):
                            target = p
                            break
                if target is not None:
                    applied = auto_match_pledge(
                        target, user=user, max_apply=remaining,
                        allow_surplus=True)
                    applied_total += applied
                    last = target
            if applied_total > 0 and last is not None:
                return (f"auto-applied KES {applied_total:,.0f} to "
                        f"{last.member.name}'s pledge")
            return None
        # SUGGEST: record pending suggestions (deduped), split across open
        # pledges so one gift can fill more than one promise.
        from pledges.models import PledgeMatchSuggestion
        already_applied = (PledgePayment.objects.filter(transaction=txn)
                           .exists())
        if already_applied:
            return None
        remaining = txn.amount
        created_any = False
        last = None
        for pledge in owing:
            if remaining <= 0:
                break
            take = min(remaining, pledge.outstanding)
            if take <= 0:
                continue
            _sug, created = PledgeMatchSuggestion.objects.get_or_create(
                transaction=txn, pledge=pledge, defaults={"amount": take})
            remaining -= take
            created_any = created_any or created
            last = pledge
        if remaining > 0:
            target = last
            if target is None:
                for p in fulfilled:
                    if p.outstanding <= 0 and not _member_has_other_outstanding(p):
                        target = p
                        break
            elif _member_has_other_outstanding(target):
                target = None
            if target is not None:
                sug, created = PledgeMatchSuggestion.objects.get_or_create(
                    transaction=txn, pledge=target,
                    defaults={"amount": remaining})
                if not created:
                    sug.amount += remaining
                    sug.save(update_fields=["amount"])
                created_any = True
                last = target
        if created_any and last is not None:
            return f"flagged a possible match to {last.member.name}'s pledge"
        return None
    except Exception:
        from core.utils import log_exception as _lx; _lx('pledges/services/matching.py')
        # matching is best-effort; never let it break contribution creation
        return None


# ---------------------------------------------------------------------------
# Keeping the tracker honest after a contribution CHANGES (Phase 3).
#
# A PledgePayment is created when the gift arrives, but the gift can change
# afterwards — it can be reversed, reallocated to another fund, or credited to
# a different member. Nothing used to revisit the links when that happened, so
# a pledge went on counting money that had been reversed, or a gift that had
# been moved to somebody else's fund entirely. This is the other half of
# `handle_new_contribution`: when the gift moves, the promise it was matched to
# has to be told. It still never moves money — only the informational links.
# ---------------------------------------------------------------------------
def resync_contribution_pledges(txn, user=None, cfg=None, rematch=True):
    """Re-evaluate a contribution's pledge links after the gift has changed.

    Removes any ``PledgePayment`` whose pledge the gift no longer qualifies for
    — because it was reversed, un-confirmed, reallocated to a fund outside the
    campaign, or credited to a different member — recomputes the affected
    pledges, and (``rematch``) re-runs matching so a gift now belonging to a
    different member's promise is picked up. Pending suggestions for a link
    that no longer holds are cleared the same way.

    Deliberately conservative about *fund* removal: a gift sitting with no fund
    at all (a transient "sent back to review" state, or a bank memo) is left
    alone rather than unlinked, because unallocated is not the same as
    reallocated-away. A reversed or un-confirmed gift, by contrast, is a hard
    disqualifier and its links always go.

    Never raises in a way that would break the surrounding save. Returns a
    summary dict ``{"removed", "touched", "rematched"}``.
    """
    from core.modules import is_writable
    if not is_writable("pledges"):
        # frozen while Pledges is read-only or off; resync_pledge_payments
        # catches up once it is back on
        return {"removed": 0, "touched": 0, "rematched": None}
    from core.models import SiteConfig
    from pledges.models import PledgePayment, PledgeMatchSuggestion
    try:
        cfg = cfg or SiteConfig.get()
        payments = list(txn.pledge_payments.select_related("pledge").all())
        suggestions = list(
            txn.pledge_suggestions.filter(
                status=PledgeMatchSuggestion.Status.PENDING)
            .select_related("pledge"))
        if not payments and not suggestions and not rematch:
            return {"removed": 0, "touched": 0, "rematched": None}

        hard_invalid = (
            txn.direction != Transaction.Direction.CREDIT
            or not txn.confirmed
            or txn.is_reversal or txn.is_reversed)

        if hard_invalid:
            keep_ids = set()
        else:
            # The set of pledges the gift qualifies for AS IT STANDS NOW —
            # identity / match-code / fund / date, independent of how much is
            # still owing (include_fulfilled keeps a completed promise in view
            # so surplus links are not wrongly cut).
            keep_ids = {
                p.id for p in active_pledges_for_contribution(
                    txn, cfg, include_fulfilled=True,
                    credited_member_only=True,
                    # Cancelled/draft links are the record of what was
                    # matched. Drop them only when the *gift* moved, not
                    # when the promise was let go (opening the pledge page
                    # after cancel used to wipe the 30,000).
                    extra_statuses=(Pledge.Status.CANCELLED,
                                    Pledge.Status.DRAFT))}

        def _should_drop(pledge_id):
            if pledge_id in keep_ids:
                return False
            # Hard disqualifier: always drop. Otherwise only drop when the gift
            # is actually allocated to a fund (so a transient unallocated / memo
            # state does not wipe a real match).
            return hard_invalid or txn.department_id is not None

        touched = set()
        removed = 0
        for pp in payments:
            if _should_drop(pp.pledge_id):
                pledge = pp.pledge
                pp.delete()
                removed += 1
                touched.add(pledge)
        for sug in suggestions:
            if _should_drop(sug.pledge_id):
                sug.delete()

        for pledge in touched:
            pledge.recompute_status()

        rematched = None
        if rematch and not hard_invalid:
            rematched = handle_new_contribution(
                txn, user=user, cfg=cfg, credited_member_only=True)

        return {"removed": removed, "touched": len(touched),
                "rematched": rematched}
    except Exception:
        from core.utils import log_exception as _lx; _lx('pledges/services/matching.py')
        return {"removed": 0, "touched": 0, "rematched": None}


def resync_all_pledge_payments(campaign=None, rematch=False):
    """Sweep every existing PledgePayment and drop links that no longer hold.

    The one-time repair for links that went stale before `resync_...` ran on
    every change — money left on a pledge after its gift was reversed or moved.
    Read the same rule as the per-gift resync. Returns a summary dict.

    ``rematch`` is off by default here: the sweep's job is to *clean* stale
    links, and a bulk re-match is a separate, louder action (the auto-match
    sweep) a treasurer runs deliberately.
    """
    from pledges.models import PledgePayment
    qs = (PledgePayment.objects.filter(transaction__isnull=False)
          .select_related("transaction", "pledge"))
    if campaign is not None:
        qs = qs.filter(pledge__campaign=campaign)
    seen_txn = set()
    removed = 0
    touched = set()
    for pp in qs:
        tid = pp.transaction_id
        if tid in seen_txn:
            continue
        seen_txn.add(tid)
        res = resync_contribution_pledges(pp.transaction, rematch=rematch)
        removed += res["removed"]
    return {"transactions_checked": len(seen_txn), "removed": removed}
