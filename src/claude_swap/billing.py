"""Next-billing-date estimates for Claude subscription accounts.

``/api/oauth/profile`` exposes no renewal date, but it does carry the
organization's ``subscription_created_at``. Stripe renews a monthly
subscription on that anchor's day of month (clamped to the month's last day,
so a Jan 31 anchor bills Feb 28, then Mar 31), which makes the next renewal
derivable. It is an ESTIMATE: an annual plan, or a plan change that reset
the billing anchor, would move the real date, and nothing in the profile
says which applies.

The anchor almost never changes, so it is cached per slot in
``cache/billing.json`` and re-read at most once per ``SUCCESS_TTL_S``. The
fetch uses the slot's stored access token only while it is still valid —
this module never refreshes a token (refresh is the usage path's job, under
its consume gate), so a slot with an expired token simply waits for the
next usage poll to rotate it. The cache is advisory: concurrent writers can
drop each other's update, which costs one extra fetch later.
"""

from __future__ import annotations

import calendar
import json
import logging
import os
import tempfile
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from claude_swap.endpoints import scaled  # test-only clock scale (1.0 outside tests)
from claude_swap import oauth
from claude_swap import statedb
from claude_swap.fsutil import replace_with_retry
from claude_swap.weekly_anchor import normalize_tier, tier_label

_logger = logging.getLogger("claude-swap")

SUCCESS_TTL_S = 24 * 3600
# A claude.ai session's exact reading is re-read hourly: it is what confirms
# a cancellation (and an undone one), and consume-first acts on it.
EXACT_TTL_S = scaled(3600)
# A confirmed cancellation older than this no longer steers auto: the
# owner may have resumed the plan since (owner rule 2026-11-01: drain a
# cancelled account only once the cancellation is confirmed).
CONFIRM_FRESH_S = 3 * EXACT_TTL_S
# How often `aswap auto` looks for session slots whose exact reading is due.
SESSION_BILLING_SCAN_S = scaled(5 * 60)
# A lapsed subscription can be bought again any minute, so its row is
# re-checked far sooner than an active one.
LAPSED_TTL_S = scaled(30 * 60)
# 2026-10-27: a re-subscribed account kept its cached "canceled" for the
# better part of an hour while its usage poll sat in 429 backoff. A row
# cached as lapsed is re-read from the profile alone (a different endpoint
# from usage, so its backoff does not apply) this often in the background,
# each slot pushed back by up to LAPSED_STAGGER_S so they never fire
# together; on becoming active, a re-read waits only PLAN_RECHECK_MIN_S,
# which merely folds the several surfaces that notice one switch into one
# request.
LAPSED_RECHECK_S = scaled(5 * 60)
LAPSED_STAGGER_S = scaled(60)
PLAN_RECHECK_MIN_S = scaled(60)
# Every plan is re-read (profile only) at least this often, lapsed or not.
# 2026-10-29: three accounts upgraded 5x -> 20x stayed 5x in aswap until
# `aswap billing tier` was run by hand; an active row is otherwise re-read
# once a day, and a 20x counted as 5x hides three quarters of its quota.
PLAN_REFRESH_S = scaled(3600)
FAILURE_RETRY_S = scaled(3600)
# A tier check asked for an off-schedule weekly reading stays open this long;
# an older one is asked again rather than answered by an unrelated fetch.
TIER_CHECK_MAX_AGE_S = 6 * 3600
_MAX_WORKERS = 8
_LAUNCH_STAGGER_S = 0.1
_CACHE_VERSION = 1

# Statuses that still renew on the anchor; anything else (past_due, canceled,
# unpaid, ...) is shown as the status itself.
_RENEWING_STATUSES = frozenset({"active", "trialing"})


def next_renewal(anchor: datetime, now: datetime) -> datetime:
    """First monthly renewal of ``anchor`` strictly after ``now``.

    Each period is computed from the anchor itself, not chained from the
    previous period, so month-end clamping never drifts (Jan 31 → Feb 28 →
    Mar 31).
    """
    months = (now.year - anchor.year) * 12 + (now.month - anchor.month)
    months = max(months, 1)
    while True:
        candidate = _add_months(anchor, months)
        if candidate > now:
            return candidate
        months += 1


def _add_months(anchor: datetime, months: int) -> datetime:
    index = anchor.month - 1 + months
    year, month = anchor.year + index // 12, index % 12 + 1
    day = min(anchor.day, calendar.monthrange(year, month)[1])
    return anchor.replace(year=year, month=month, day=day)


def parse_plan(data: object) -> dict | None:
    """Plan, tier and status of a profile payload — present even on a free account."""
    org = data.get("organization") if isinstance(data, dict) else None
    if not isinstance(org, dict):
        return None
    status = org.get("subscription_status")
    plan = org.get("organization_type")
    tier = org.get("rate_limit_tier")
    return {
        "subscriptionStatus": status if isinstance(status, str) else None,
        "plan": plan if isinstance(plan, str) else None,
        "rateLimitTier": tier if isinstance(tier, str) else None,
    }


def parse_profile(data: object) -> dict | None:
    """The billing fields of a profile payload, or None when it has none."""
    fields = parse_plan(data)
    if fields is None:
        return None
    created = data["organization"].get("subscription_created_at")
    if not isinstance(created, str) or _parse_iso(created) is None:
        return None
    return {"subscriptionCreatedAt": created, **fields}


def looks_lapsed(record: dict | None) -> bool:
    """Whether a cached record says the plan stopped renewing or is free."""
    if not record:
        return False
    status = record.get("subscriptionStatus")
    if status is not None and status not in _RENEWING_STATUSES:
        return True
    return normalize_tier(record.get("rateLimitTier")) == "ai"


def _tier_name(tier: object) -> str:
    return tier_label(normalize_tier(tier))


def _parse_iso(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def billing_view(
    record: dict | None,
    now: float | None = None,
    session_state: str | None = None,
    period_start: tuple[str, str] | None = None,
    cancelled_at: str | None = None,
) -> dict | None:
    """``_plan_view`` plus ``limitResets``: the unspent, unexpired limit
    resets claude.ai last listed (``billing_session.parse_limit_resets``)."""
    view = _plan_view(record, now, session_state, period_start, cancelled_at)
    if view is not None:
        resets = live_limit_resets(record, time.time() if now is None else now)
        if resets:
            view["limitResets"] = resets
    return view


def live_limit_resets(record: dict | None, now: float) -> list[dict]:
    """The record's limit resets that have not expired by ``now``."""
    rows = (record or {}).get("limitResets") if isinstance(record, dict) else None
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or not isinstance(r.get("left"), int) or r["left"] <= 0:
            continue
        ends = _parse_iso(r.get("expiresAt") or "") if isinstance(r.get("expiresAt"), str) else None
        if ends is not None and ends.timestamp() <= now:
            continue
        out.append(r)
    return out


def limit_reset_kinds(view: dict | None) -> list[tuple[str, int, str | None, int]]:
    """``(label, count, earliest expiry ISO, not-usable count)`` per kind:
    the weekly reset first (labelled "7d", like its usage row), then each
    model's ("Fable"). Separate grants of one kind (launch + tenure Fable
    resets) add up."""
    kinds: dict[str, list] = {}
    for r in (view or {}).get("limitResets") or []:
        name = r.get("name") or "Reset"
        label = "7d" if name == "Weekly" else name
        left = r.get("left", 1)
        k = kinds.setdefault(label, [0, None, 0])
        k[0] += left
        expires = r.get("expiresAt")
        if isinstance(expires, str) and (k[1] is None or expires < k[1]):
            k[1] = expires
        if r.get("usableNow") is False:
            k[2] += left
    order = sorted(kinds, key=lambda label: (label != "7d", label.lower()))
    return [(label, *kinds[label]) for label in order]


def live_resets_used(anchor_row: dict | None, now: float | None = None) -> list[dict]:
    """The remembered spent resets (``WeeklyAnchorStore.note_resets_used``)
    whose grant has not expired: what a brought-back account won't have."""
    now = time.time() if now is None else now
    out = []
    for r in (anchor_row or {}).get("resetsUsed") or []:
        if not isinstance(r, dict):
            continue
        ends = _parse_iso(r["expiresAt"]) if isinstance(r.get("expiresAt"), str) else None
        if ends is None or ends.timestamp() > now:
            out.append(r)
    return out


def _used_when(r: dict) -> str | None:
    """``Nov 26 16:05 (aswap reset)`` when the spend's time is known (made by
    aswap, or detected from the usage fall), else ``by Nov 26`` (the day
    aswap first saw it), else None."""
    exact = _parse_iso(r["usedAt"]) if isinstance(r.get("usedAt"), str) else None
    seen = _parse_iso(r["seenAt"]) if isinstance(r.get("seenAt"), str) else None
    if exact is not None:
        local = exact.astimezone()
        when = f"{local.strftime('%b')} {local.day} {local.strftime('%H:%M')}"
        return f"{when} ({r['via']})" if r.get("via") else when
    if seen is not None:
        local = seen.astimezone()
        return f"by {local.strftime('%b')} {local.day}"
    return None


def _kind_label(name: object) -> str:
    return "7d" if name == "Weekly" else (name or "Reset")


def resets_used_text(anchor_row: dict | None, now: float | None = None) -> str | None:
    """``7d used Nov 26 16:05 (aswap reset) · Fable ×2 used by Nov 26``.

    "used by" when aswap only saw the spend (before it tracked spends); the
    exact time when aswap spent it or caught the usage fall that came with it
    (``(detected)``, a spend made on the claude.ai page).
    """
    parts = []
    for r in live_resets_used(anchor_row, now):
        label = _kind_label(r.get("name"))
        if (r.get("used") or 1) > 1:
            label += f" ×{r['used']}"
        when = _used_when(r)
        parts.append(f"{label} used {when}" if when else f"{label} used")
    return " · ".join(parts) or None


def resets_overview(view: dict | None, anchor_row: dict | None, record: dict | None = None, now: float | None = None) -> dict:
    """What one account's limit resets look like, lapsed or not.

    ``kinds``: ``{label: (left, earliest expiry ISO or None)}`` with "7d" and
    "Fable" always present once the counts are known; ``state``: ``listed``
    (claude.ai listed them), ``held`` (last paid reading of a lapsed plan,
    ``seenAt``) or ``unknown`` (never read while paid). ``used``:
    ``{label: [spend text, ...]}`` from the remembered spends.
    """
    state, seen, rows = "unknown", None, []
    if view and view.get("limitResets"):
        state, rows = "listed", view["limitResets"]
    elif view is None or has_no_plan(view):
        rows, seen = held_resets(anchor_row, now)
        if isinstance((anchor_row or {}).get("resetsHeld"), dict):
            state = "held"
    elif view and isinstance(record, dict) and record.get("limitResetsAt"):
        state = "listed"  # read while paid, nothing listed: none left
    kinds: dict[str, tuple[int, str | None]] = {}
    if state != "unknown":
        kinds = {"7d": (0, None), "Fable": (0, None)}
        kinds.update({label: (count, expires) for label, count, expires, _ in limit_reset_kinds({"limitResets": rows})})
    used: dict[str, list[str]] = {}
    for r in live_resets_used(anchor_row, now):
        label = _kind_label(r.get("name"))
        text = ("" if (r.get("used") or 1) <= 1 else f"×{r['used']} ") + (_used_when(r) or "")
        used.setdefault(label, []).append(text.strip() or "used")
    return {"state": state, "seenAt": seen, "kinds": kinds, "used": used}


def resets_overview_lines(ov: dict, now: float | None = None) -> list[str]:
    """``7d:    ×1 until Dec 10 17:00`` / ``Fable: none left · used Nov 30 19:30
    (detected)`` — one line per kind, 7d first, aligned."""
    this_year = datetime.fromtimestamp(time.time() if now is None else now).astimezone().year
    labels = sorted({*ov["kinds"], *ov["used"]}, key=lambda k: (k != "7d", k != "Fable", k.lower()))
    if not labels:
        labels = ["7d", "Fable"]
    width = max(len(label) for label in labels) + 1
    lines = []
    for label in labels:
        if ov["state"] == "unknown":
            left = "unknown (never read while paid)"
        else:
            count, expires = ov["kinds"].get(label, (0, None))
            if count <= 0:
                left = "none left"
            else:
                left = f"×{count}"
                ends = _parse_iso(expires) if expires else None
                if ends is not None:
                    local = ends.astimezone()
                    year = f" {local.year}" if local.year != this_year else ""
                    left += f" until {local.strftime('%b')} {local.day}{year} {local.strftime('%H:%M')}"
                if ov["state"] == "held" and ov.get("seenAt"):
                    when = _parse_iso(ov["seenAt"])
                    if when is not None:
                        left += f" (held: last seen {when.astimezone().strftime('%b')} {when.astimezone().day} while paid)"
        if ov["used"].get(label):
            left += " · used " + ", ".join(ov["used"][label])
        lines.append(f"{label + ':':<{width}} {left}")
    return lines


def limit_resets_text(view: dict | None, now: float | None = None) -> str | None:
    """``7d ×1 until Dec 10 17:00 · Fable ×3 until Mar 9 2027 02:59``.

    One part per kind with its count and earliest expiry, local time, the
    year only when it is not this one; "(N not usable yet)" when claude.ai
    says some can't be used now.
    """
    kinds = limit_reset_kinds(view)
    if not kinds:
        return None
    this_year = datetime.fromtimestamp(time.time() if now is None else now).astimezone().year
    parts = []
    for label, count, expires, not_usable in kinds:
        part = f"{label} ×{count}"
        ends = _parse_iso(expires) if expires else None
        if ends is not None:
            local = ends.astimezone()
            year = f" {local.year}" if local.year != this_year else ""
            part += f" until {local.strftime('%b')} {local.day}{year} {local.strftime('%H:%M')}"
        if not_usable:
            part += f" ({not_usable} not usable yet)" if not_usable < count else " (not usable yet)"
        parts.append(part)
    return " · ".join(parts)


def _plan_view(
    record: dict | None,
    now: float | None = None,
    session_state: str | None = None,
    period_start: tuple[str, str] | None = None,
    cancelled_at: str | None = None,
) -> dict | None:
    """Display/JSON view of a cached record.

    ``source == "exact"`` records come from claude.ai ``subscription_details``:
    the real period end, and whether the subscription is set to end there
    (``endsAt``). Estimate records derive ``nextBillingAt`` monthly from the
    subscription anchor. A lapsed subscription has no next charge.

    The anchor is the LATER of the profile's ``subscriptionCreatedAt`` (the
    first purchase, kept across resubscribing) and ``period_start`` -- the
    remembered start of the current period (``weekly_anchor.period_start``:
    a detected resubscribe, or one set with ``aswap billing paid``).
    ``basis`` says which one the estimate used.

    ``cancelled_at`` is a cancel the owner recorded by hand (``aswap billing
    cancelled``) for accounts aswap cannot read claude.ai billing for. It
    turns the next renewal into ``endsAt`` and sets ``cancelRecorded``; a
    purchase after it voids it.
    """
    if not isinstance(record, dict):
        return None
    now_ts = now if now is not None else time.time()
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    status = record.get("subscriptionStatus")
    view: dict = {
        "source": "estimate",
        "subscriptionCreatedAt": record.get("subscriptionCreatedAt"),
        "subscriptionStatus": status,
        "plan": record.get("plan"),
        "rateLimitTier": record.get("rateLimitTier"),
        "nextBillingAt": None,
        "nextBillingEstimated": True,
        "endsAt": None,
        "sessionState": session_state,
    }
    renewing = status is None or status in _RENEWING_STATUSES
    cancelled = _parse_iso(cancelled_at) if isinstance(cancelled_at, str) else None
    if record.get("source") == "exact":
        period_end = _parse_iso(record.get("currentPeriodEnd") or "")
        if period_end is not None and period_end > now_dt:
            view["source"] = "exact"
            view["nextBillingEstimated"] = False
            fetched = record.get("fetchedAt")
            recorded = cancelled is not None and (
                not isinstance(fetched, (int, float)) or cancelled.timestamp() > fetched
            )
            if record.get("cancelAtPeriodEnd"):
                view["endsAt"] = period_end.isoformat()
            elif recorded and renewing:
                # Cancelled since the last claude.ai reading: trust the owner
                # until the next reading says otherwise.
                view["endsAt"] = period_end.isoformat()
                view["cancelRecorded"] = cancelled_at
            elif renewing:
                view["nextBillingAt"] = period_end.isoformat()
            return view
        if status is not None and not renewing:
            view["source"] = "exact"
            return view
        # Exact period already passed (not refreshed yet): fall back below.
    anchor = _parse_iso(record.get("subscriptionCreatedAt") or "")
    basis = ("subscription-created", record.get("subscriptionCreatedAt"))
    if period_start is not None:
        remembered = _parse_iso(period_start[0] or "")
        if remembered is not None and (anchor is None or remembered > anchor):
            anchor, basis = remembered, (period_start[1], period_start[0])
    if anchor is None:
        if cancelled is not None and renewing:
            view["cancelRecorded"] = cancelled_at
            return view
        return view if view["source"] == "exact" or status else None
    view["basis"] = {"source": basis[0], "at": basis[1]}
    if renewing and cancelled is not None and cancelled > anchor:
        # Recorded cancel in this period (a later purchase voids it): the
        # plan runs to the first renewal after the cancel, then stops.
        view["cancelRecorded"] = cancelled_at
        end = next_renewal(anchor, cancelled)
        if end > now_dt:
            view["endsAt"] = end.isoformat()
        return view
    if renewing:
        view["nextBillingAt"] = next_renewal(anchor, now_dt).isoformat()
    return view


def confirmed_end_ts(record: dict | None, now: float) -> float | None:
    """When a CONFIRMED cancellation ends the plan, or None.

    Confirmed: an exact claude.ai reading (``plan_ending_at``, see
    billing_session) taken within ``CONFIRM_FRESH_S``, ending in the future.
    Estimates never confirm anything.
    """
    if not isinstance(record, dict) or record.get("source") != "exact":
        return None
    if record.get("cancelAtPeriodEnd") is not True:
        return None
    fetched = record.get("fetchedAt")
    if not isinstance(fetched, (int, float)) or now - fetched > CONFIRM_FRESH_S:
        return None
    end = _parse_iso(record.get("currentPeriodEnd") or "")
    if end is None or end.timestamp() <= now:
        return None
    return end.timestamp()


def ends_at_ts(view: dict | None) -> float | None:
    """Epoch of a scheduled subscription end, or None."""
    value = (view or {}).get("endsAt")
    parsed = _parse_iso(value) if isinstance(value, str) else None
    return parsed.timestamp() if parsed else None


def period_end_ts(view: dict | None, now: float) -> float | None:
    """Epoch the current paid period ends (renewal or scheduled end), or None.

    consume-first treats it as when weekly quota perishes: accounts are
    cancelled before they renew, so quota unused by then is lost.
    """
    value = (view or {}).get("endsAt") or (view or {}).get("nextBillingAt")
    parsed = _parse_iso(value) if isinstance(value, str) else None
    if parsed is None or parsed.timestamp() <= now:
        return None
    return parsed.timestamp()


# Fully ended (no plan). Was ❌, which read as "error / limit hit" (owner
# 2026-11-26); a limit hit has no mark, its 100% bars say it.
CANCELLED_MARK = "🚫"
CANCELLING_MARK = "⏳"  # cancelled, paid time still left
# "none": claude.ai has no subscription for the organization (lapsed to free).
_CANCELLED_STATUSES = frozenset({"canceled", "cancelled", "none"})


def _paid_now(row: dict, now: float) -> bool:
    """The billing row shows a plan that is paid up right now (claude.ai only
    lists limit resets then)."""
    if row.get("subscriptionStatus") in _CANCELLED_STATUSES or row.get("subscriptionStatus") is None:
        return False
    end = _parse_iso(row["currentPeriodEnd"]) if isinstance(row.get("currentPeriodEnd"), str) else None
    return end is None or end.timestamp() > now


def held_resets(anchor_row: dict | None, now: float | None = None) -> tuple[list[dict], str | None]:
    """The unspent resets of the account's last paid reading
    (``WeeklyAnchorStore.note_resets_held``) that have not expired, and when
    that reading was made."""
    held = (anchor_row or {}).get("resetsHeld")
    if not isinstance(held, dict):
        return [], None
    rows = live_limit_resets({"limitResets": held.get("resets")}, time.time() if now is None else now)
    return rows, held.get("seenAt") if isinstance(held.get("seenAt"), str) else None


def held_resets_text(anchor_row: dict | None, now: float | None = None) -> str | None:
    """``Fable ×3 until Mar 9 2027 02:59 (last seen Nov 27 while paid)``: what a
    lapsed account may get back when it is paid for again."""
    rows, seen = held_resets(anchor_row, now)
    text = limit_resets_text({"limitResets": rows}, now) if rows else None
    if not text:
        return None
    when = _parse_iso(seen) if seen else None
    inferred = ((anchor_row or {}).get("resetsHeld") or {}).get("source") == "usage-history"
    if when is not None:
        local = when.astimezone()
        day = f"{local.strftime('%b')} {local.day}"
        text += (f" (inferred: unused per aswap's usage history until the plan ended {day})" if inferred
                 else f" (last seen {day} while paid)")
    return text


def is_cancelled(view: dict | None) -> bool:
    """A cancelled plan: still running to its end, or already lapsed.

    Marked in the list and the dashboard so these accounts stand out (owner
    ask 2026-11-09): ``CANCELLING_MARK`` while time is left, else
    ``CANCELLED_MARK`` (see ``account_mark``). Past due, unpaid or free are
    not cancellations and stay unmarked.
    """
    if not view:
        return False
    return (
        bool(view.get("endsAt"))
        or bool(view.get("cancelRecorded"))
        or view.get("subscriptionStatus") in _CANCELLED_STATUSES
    )


RENEWS_SOON_MARK = "⏰"
# How close a renewal has to be to get ``RENEWS_SOON_MARK``: long enough to
# act on (cancel before it charges), short enough to stay rare.
RENEWS_SOON_S = 3 * 86400


def renews_soon(view: dict | None, now: float | None = None) -> bool:
    """Still renewing, and the next charge is within ``RENEWS_SOON_S``.

    Owner ask 2026-11-10: flag the accounts about to be charged so they get
    cancelled in time. Cancelled ones get their own marks instead.
    """
    if not view or is_cancelled(view):
        return False
    value = view.get("nextBillingAt")
    nxt = _parse_iso(value) if isinstance(value, str) else None
    if nxt is None:
        return False
    left = nxt.timestamp() - (time.time() if now is None else now)
    return 0 < left <= RENEWS_SOON_S


def account_mark(view: dict | None, now: float | None = None) -> str | None:
    """The emoji before an account's email, or None.

    ``CANCELLING_MARK`` cancelled with time left, ``CANCELLED_MARK`` ended,
    ``RENEWS_SOON_MARK`` charging within ``RENEWS_SOON_S`` (owner asks
    2026-11-09/10).
    """
    if view and view.get("endsAt"):
        return CANCELLING_MARK
    if is_cancelled(view):
        return CANCELLED_MARK
    if renews_soon(view, now):
        return RENEWS_SOON_MARK
    return None


def _when(iso: str) -> str:
    countdown, _clock = oauth.format_reset(iso)
    local = datetime.fromisoformat(iso).astimezone()
    return f"{local.strftime(f'%b {local.day} %H:%M'):<12}  in {countdown}"


def billing_text(view: dict | None) -> str | None:
    """One-line summary.

    ``renews Oct 15 02:18  in 21d 20h`` (exact) · ``renews ~Oct 15 …``
    (estimated) · ``ends Oct 12 14:28  in 4d (cancelling)`` · the status.
    Local time, always with the date: a renewal is a calendar event.
    """
    if not view:
        return None
    note = ""
    if view.get("sessionState") == "expired":
        note = "  · session expired: aswap billing login"
    recorded = " (cancel recorded)" if view.get("cancelRecorded") else " (cancelling)"
    if view.get("endsAt"):
        return f"ends {_when(view['endsAt'])}{recorded}{note}"
    if view.get("cancelRecorded"):
        return f"cancelled (recorded){note}"
    next_at = view.get("nextBillingAt")
    if next_at:
        mark = "~" if view.get("nextBillingEstimated", True) else ""
        return f"renews {mark}{_when(next_at)}{note}"
    status = view.get("subscriptionStatus") or "unknown"
    if status == "none":
        return f"no paid plan{note}"
    return f"subscription {status.replace('_', ' ')}{note}"


# What the listings show instead of usage bars once the plan is over (owner
# 2026-11-26: bars on a lapsed account read as "still usable"). The usage
# itself stays measured and stored, and ``--json`` still carries it.
NO_PLAN_USAGE_NOTE = "usage hidden: no paid plan"


def has_no_plan(view: dict | None) -> bool:
    """claude.ai says the plan is over (cancelled and lapsed, or none at all).

    Such an account cannot connect Claude Code, so ``aswap login`` saves the
    claude.ai session and skips minting a token.
    """
    if not view or view.get("endsAt") or view.get("nextBillingAt"):
        return False
    return view.get("subscriptionStatus") in _CANCELLED_STATUSES


class BillingCache:
    """Per-slot billing snapshots in ``<cache_dir>/billing.json``.

    Rows are bound to the slot's (email, organization uuid) so a slot that
    changes hands never shows the previous owner's billing date. With a
    claude.ai session (``sessions``) a row is exact; otherwise it carries the
    OAuth-profile anchor estimate. Results are also copied into the
    weekly-anchor memory (``anchors``) so a removed account keeps them.
    """

    def __init__(
        self, cache_dir: Path, clock=time.time, sessions=None, anchors=None, on_resubscribed=None
    ) -> None:
        self.path = Path(cache_dir) / "billing.json"
        self.clock = clock
        self.sessions = sessions
        self.anchors = anchors
        # Called as on_resubscribed(num, email, org) after a read flips a
        # slot from lapsed to paid, once the rows are saved (never raises).
        self.on_resubscribed = on_resubscribed

    def _notify_resubscribed(self, slots: list[tuple[str, str, str]]) -> None:
        if self.on_resubscribed is None:
            return
        for num, email, org in slots:
            try:
                self.on_resubscribed(num, email, org)
            except Exception:
                _logger.debug("resubscribe hook failed for account %s", num, exc_info=True)

    def _load(self) -> dict[str, dict]:
        try:
            raw = json.loads(statedb.read_text(self.path))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return {}
        accounts = raw.get("accounts") if isinstance(raw, dict) else None
        return accounts if isinstance(accounts, dict) else {}

    def _save(self, accounts: dict[str, dict]) -> None:
        payload = {"version": _CACHE_VERSION, "accounts": accounts}
        if statedb.try_write(self.path, json.dumps(payload)):
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".billing-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            replace_with_retry(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @staticmethod
    def _matches(row: object, email: str, org_uuid: str) -> bool:
        return (
            isinstance(row, dict)
            and row.get("email") == email
            and (row.get("organizationUuid") or "") == (org_uuid or "")
        )

    def rekey(self, moves: dict[str, tuple[str, tuple[str, str]]]) -> None:
        """Carry rows to the accounts' new slot numbers after a move/renumber
        (``moves``: old -> (new, identity)); see ``renumber.rekey_rows``."""
        from claude_swap.renumber import rekey_rows

        rows, changed = rekey_rows(self._load(), moves)
        if changed:
            self._save(rows)

    def records(self, identities: dict[str, tuple[str, str]]) -> dict[str, dict | None]:
        """The cached record for each slot whose identity still matches."""
        rows = self._load()
        out: dict[str, dict | None] = {}
        for num, (email, org) in identities.items():
            row = rows.get(num)
            out[num] = row if self._matches(row, email, org) else None
        return out

    def expire(self, identity: tuple[str, str]) -> None:
        """Make the identity's row due now: its subscription just changed."""
        rows = self._load()
        hits = [r for r in rows.values() if self._matches(r, identity[0], identity[1])]
        if not any(r.get("nextCheckAt") for r in hits):
            return
        for row in hits:
            row["nextCheckAt"] = 0
        self._save(rows)

    def store_limit_resets(self, identity: tuple[str, str], resets: list[dict]) -> None:
        """Replace the identity's limit resets with a fresh reading (after
        ``aswap reset`` spent one), so every surface shows it at once."""
        rows = self._load()
        hits = [r for r in rows.values() if self._matches(r, identity[0], identity[1])]
        if not hits:
            return
        for row in hits:
            row["limitResets"] = resets
            row["limitResetsAt"] = self.clock()
        self._save(rows)

    def session_state(self, identity: tuple[str, str]) -> str | None:
        if self.sessions is None:
            return None
        row = self.sessions.get(identity)
        return row.get("status") if row else None

    def refresh(self, accounts_info: list[tuple], force: bool = False) -> None:
        """Fetch due slots: exact via a claude.ai session, plus the profile.

        ``accounts_info`` rows are ``_build_accounts_info`` tuples. Network
        runs in parallel and must not be called under a credential lock.
        """
        rows = self._load()
        now = self.clock()
        due: dict[str, tuple[str, str, str | None, str | None]] = {}
        for num, email, _org_name, org_uuid, _active, creds, _alias in accounts_info:
            key = str(num)
            row = rows.get(key)
            if (
                not force
                and self._matches(row, email, org_uuid)
                and now < row.get("nextCheckAt", 0)
            ):
                continue
            session = self.sessions.get((email, org_uuid or "")) if self.sessions else None
            from claude_swap.billing_session import session_usable

            session_key = session["sessionKey"] if session_usable(session, now) else None
            token = _usable_access_token(creds)
            if token or session_key:
                due[key] = (email, org_uuid or "", token, session_key)
        if not due:
            return

        def fetch(item):
            num, (_email, org, token, session_key) = item
            result: dict = {"exact": None, "profile": None, "session": None, "resets": None, "used": None}
            if session_key:
                from claude_swap import billing_session as bs

                try:
                    result["exact"] = bs.fetch_subscription_details(session_key, org)
                    result["session"] = "ok"
                    try:
                        result["resets"], result["used"] = bs.fetch_reset_state(session_key, org)
                    except Exception as e:  # advisory: keep the last reading
                        _logger.debug("limit resets failed for %s: %r", num, e)
                except bs.SessionExpired:
                    result["session"] = "expired"
                except Exception as e:  # blocked / network: retry later
                    _logger.debug("subscription_details failed for %s: %r", num, e)
                    result["session"] = "error"
            if token:
                try:
                    result["profile"] = parse_profile(oauth.request_profile_data(token))
                except Exception as e:  # advisory: never break the caller
                    _logger.debug("Billing profile fetch failed for account %s: %r", num, e)
            return num, result

        results = dict(_run_parallel(fetch, list(due.items())))

        rows = self._load()  # re-read: keep other writers' rows for other slots
        now = self.clock()
        resubscribed: list[tuple[str, str, str]] = []
        for num, result in results.items():
            email, org, _token, _session_key = due[num]
            identity = (email, org)
            previous = rows.get(num)
            row = {"email": email, "organizationUuid": org}
            if self._matches(previous, email, org):
                row = {**previous, **row}  # keep last-good data on failure
            before = dict(row) if self._matches(previous, email, org) else None
            if result["profile"] is not None:
                _log_tier_change(num, email, row.get("rateLimitTier"), result["profile"]["rateLimitTier"])
                row.update(result["profile"])
            exact = result["exact"]
            if exact is not None:
                row.update(
                    source="exact",
                    currentPeriodEnd=exact.get("periodEnd"),
                    cancelAtPeriodEnd=exact.get("cancelAtPeriodEnd"),
                    interval=exact.get("interval"),
                    detailKeys=exact.get("keys"),
                )
                if exact.get("status"):
                    row["subscriptionStatus"] = exact["status"]
            if result["resets"] is not None:
                row["limitResets"] = result["resets"]
                row["limitResetsAt"] = now
            elif result["session"] == "expired" or row.get("source") is None:
                row["source"] = "estimate"
            ok = exact is not None or result["profile"] is not None
            if ok:
                if _log_lapse_change(num, email, before, row):
                    resubscribed.append((num, email, org))
                _log_cancel_change(num, email, before, row)
                ttl = EXACT_TTL_S if exact is not None else SUCCESS_TTL_S
                status = row.get("subscriptionStatus")
                if status is not None and status not in _RENEWING_STATUSES:
                    ttl = min(ttl, LAPSED_TTL_S)
                row["fetchedAt"] = now
                row["nextCheckAt"] = now + ttl
            else:
                row["nextCheckAt"] = now + FAILURE_RETRY_S
            rows[num] = row
            if self.sessions is not None and result["session"] in ("ok", "expired"):
                try:
                    self.sessions.mark(identity, result["session"], now=now)
                except Exception:
                    _logger.debug("session mark failed", exc_info=True)
            if self.anchors is not None and ok:
                try:
                    self.anchors.note_subscription(
                        identity,
                        row.get("subscriptionStatus"),
                        row.get("currentPeriodEnd") if row.get("source") == "exact" else None,
                        int(num) if num.isdigit() else None,
                        plan=row.get("plan"),
                        created_at=row.get("subscriptionCreatedAt"),
                    )
                except Exception:
                    _logger.debug("anchor subscription note failed", exc_info=True)
            if self.anchors is not None and result["used"]:
                try:
                    self.anchors.note_resets_used(identity, result["used"])
                except Exception:
                    _logger.debug("anchor resets-used note failed", exc_info=True)
            if self.anchors is not None and result["resets"] is not None and _paid_now(row, now):
                try:
                    self.anchors.note_resets_held(identity, result["resets"])
                except Exception:
                    _logger.debug("anchor resets-held note failed", exc_info=True)
        try:
            self._save(rows)
        except OSError as e:
            _logger.debug("Billing cache write failed: %r", e)
        self._notify_resubscribed(resubscribed)

    def check_tiers(self, accounts_info: list[tuple]) -> dict[str, dict]:
        """Each slot's plan tier, read live from the profile now (no TTL).

        Profile only — one quick request per slot, no claude.ai session — so it
        answers "still 5x or 20x?" right after an upgrade. The cached plan
        fields are updated; a slot whose tier or status changed is made due so
        the next listing re-reads its billing dates as well.
        """
        slots = {str(i[0]): (i[1], i[3] or "", _usable_access_token(i[5])) for i in accounts_info}

        def fetch(item):
            num, (_email, _org, token) = item
            if not token:
                return num, None, "no usable token"
            try:
                fields = parse_plan(oauth.request_profile_data(token))
            except Exception as e:  # advisory: report it, never raise
                return num, None, f"profile fetch failed: {e.__class__.__name__}"
            return num, fields, None if fields else "no organization in profile"

        results = _run_parallel(fetch, list(slots.items())) if slots else []
        rows = self._load()
        out: dict[str, dict] = {}
        resubscribed: list[tuple[str, str, str]] = []
        for num, fields, err in results:
            email, org, _token = slots[num]
            previous = rows.get(num) if self._matches(rows.get(num), email, org) else None
            before = (previous or {}).get("rateLimitTier")
            entry = {"tier": None, "previousTier": before, "plan": None, "status": None, "error": err}
            if fields is not None:
                entry.update(tier=fields["rateLimitTier"], plan=fields["plan"], status=fields["subscriptionStatus"])
                row = dict(previous) if previous else {"email": email, "organizationUuid": org, "nextCheckAt": 0}
                _log_tier_change(num, email, before, fields["rateLimitTier"])
                if previous and (
                    fields["rateLimitTier"] != before
                    or fields["subscriptionStatus"] != previous.get("subscriptionStatus")
                ):
                    row["nextCheckAt"] = 0
                row.update(fields)
                if _log_lapse_change(num, email, previous, row):
                    resubscribed.append((num, email, org))
                rows[num] = row
            out[num] = entry
        try:
            self._save(rows)
        except OSError as e:
            _logger.debug("Billing cache write failed: %r", e)
        self._notify_resubscribed(resubscribed)
        return out

    def claim_plan_checks(
        self,
        identities: dict[str, tuple[str, str]],
        min_age: float,
        stagger: bool = False,
        lapsed_only: bool = True,
    ) -> list[str]:
        """Slots cached as lapsed (any slot with ``lapsed_only=False``) whose
        plan was last read ``min_age`` ago or more, stamped as checked now
        (``planCheckedAt``).

        The stamp is the claim: every surface (``auto``, the TUI, a switch)
        asks in its own process, and the second one to ask inside the window
        gets nothing. A profile read by ``refresh`` (``fetchedAt``) counts as a
        check. ``stagger`` adds a fixed per-slot offset of up to
        ``LAPSED_STAGGER_S``, so lapsed slots spread out instead of firing in
        one burst every period. Advisory like the rest of the cache.
        """
        rows = self._load()
        now = self.clock()
        due: list[str] = []
        for num, (email, org) in identities.items():
            row = rows.get(num)
            if not self._matches(row, email, org) or (
                lapsed_only and not looks_lapsed(row)
            ):
                continue
            last = max(row.get("fetchedAt") or 0, row.get("planCheckedAt") or 0)
            offset = zlib.crc32(num.encode()) % (LAPSED_STAGGER_S + 1) if stagger else 0
            if now - last < min_age + offset:
                continue
            row["planCheckedAt"] = now
            due.append(num)
        if due:
            try:
                self._save(rows)
            except OSError as e:
                _logger.debug("Billing cache write failed: %r", e)
        return due

    def confirm_tier(self, identity: tuple[str, str]) -> bool:
        """Whether the cached tier was read after an off-schedule weekly reading.

        The first call stamps ``tierCheckAskedAt`` and makes the row due; once
        a fetch lands after that stamp the tier is confirmed (and the stamp
        cleared). No row: there is nothing to wait for.
        """
        rows = self._load()
        hits = [r for r in rows.values() if self._matches(r, identity[0], identity[1])]
        if not hits:
            return True
        now = self.clock()
        asked = hits[0].get("tierCheckAskedAt")
        if isinstance(asked, (int, float)) and now - asked < TIER_CHECK_MAX_AGE_S:
            if (hits[0].get("fetchedAt") or 0) < asked:
                return False
            for row in hits:
                row.pop("tierCheckAskedAt", None)
            self._save(rows)
            return True
        for row in hits:
            row.update(tierCheckAskedAt=now, nextCheckAt=0)
        self._save(rows)
        return False


def _run_parallel(fn, items: list) -> list:
    with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(items))) as pool:
        futures = []
        for i, item in enumerate(items):
            if i:
                time.sleep(_LAUNCH_STAGGER_S)  # same request hygiene as usage
            futures.append(pool.submit(fn, item))
        return [f.result() for f in futures]


def _log_tier_change(num: str, email: str, before: object, after: object) -> None:
    if before and after and before != after:
        _logger.info(
            "💳 Account %s (%s) plan tier changed: %s -> %s",
            num, email, _tier_name(before), _tier_name(after),
        )


def _log_cancel_change(num: str, email: str, before: dict | None, after: dict) -> None:
    """One INFO line when claude.ai confirms a cancellation, or it is undone."""
    if after.get("source") != "exact":
        return
    was = bool(before and before.get("source") == "exact" and before.get("cancelAtPeriodEnd") is True)
    now = after.get("cancelAtPeriodEnd") is True
    if was == now:
        return
    if now:
        parsed = _parse_iso(after.get("currentPeriodEnd") or "")
        end = f"{parsed.astimezone():%a %b {parsed.astimezone().day} %H:%M}" if parsed else "?"
        _logger.info(
            "📅 Account %s (%s): cancellation confirmed by claude.ai, plan ends %s; "
            "consume-first treats that as its reset",
            num, email, end,
        )
    else:
        _logger.info("📅 Account %s (%s): no longer cancelling", num, email)


def _log_lapse_change(num: str, email: str, before: dict | None, after: dict) -> bool:
    """One INFO line when a fetch flips the lapsed verdict, either way.
    True when the slot is paid again (lapsed before, not now)."""
    if not before or looks_lapsed(before) == looks_lapsed(after):
        return False
    if looks_lapsed(after):
        status = after.get("subscriptionStatus")
        if status is None or status in _RENEWING_STATUSES:
            status = "free plan"
        _logger.info("Account %s (%s) subscription lapsed: %s", num, email, status.replace("_", " "))
        return False
    _logger.info(
        "Account %s (%s) is subscribed again: %s",
        num, email, _tier_name(after.get("rateLimitTier")),
    )
    return True


def _usable_access_token(credentials: str) -> str | None:
    """The stored access token if it is unexpired and allowed to read the profile."""
    data = oauth.extract_oauth_data(credentials or "")
    if not data:
        return None
    token = data.get("accessToken")
    if not isinstance(token, str) or not token:
        return None
    if oauth.is_oauth_token_expired(data.get("expiresAt")):
        return None
    scopes = data.get("scopes")
    if isinstance(scopes, list) and "user:profile" not in scopes:
        return None  # setup-token credentials carry inference scope only
    return token
