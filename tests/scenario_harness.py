"""A small world for driving the real auto-switch engine through owner cases.

Everything that decides is real: ``AutoSwitchEngine.tick`` (ranking, the
16 h weekly-only rule, the at-limit / last-point exits, the manual hold, the
exhausted verdict), ``priority_order`` / ``priority_ranked``, the weekly
anchor memory. Only the boundaries are scripted:

* time: one fake clock at a realistic instant (Sat 2026-12-05 15:00 UTC-5),
  shared by the engine, the usage store and the anchor memory;
* the usage endpoint: per account, what the server answers right now (a
  reading, ``http-429`` or ``http-403``), applied whenever the engine asks
  ``usage_entries_by_account`` to fetch that account;
* billing: which accounts are paid now (``paid_now_slots``) and each one's
  tier / plan end / remembered weekly reset (``perish_inputs``);
* the rate-limit gate probe (an HTTP request) and the chats' models.

No network: ``urllib.request.urlopen`` raises for the whole test.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from claude_swap import gate, live_usage
from claude_swap.autoswitch import (
    AllExhaustedEvent,
    NoSwitchEvent,
    SwitchEvent,
    TickOutcome,
)
from claude_swap.usage_store import UsageEntry

from tests.test_autoswitch import EngineHarness

LOCAL = timezone(timedelta(hours=-5))
NOW = datetime(2026, 12, 5, 15, 0, tzinfo=LOCAL).timestamp()  # Sat 15:00 local
MIN = 60.0
HOUR = 3600.0
DAY = 86400.0
TIERS = {"5x": "default_claude_max_5x", "20x": "default_claude_max_20x"}


def local(day: int, hour: int, minute: int = 0) -> float:
    """Epoch of 2026-12-<day> <hour>:<minute> in the owner's time zone."""
    return datetime(2026, 12, day, hour, minute, tzinfo=LOCAL).timestamp()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def reading(
    *,
    week: float = 0.0,
    week_reset: float | None = None,
    five: float | None = 0.0,
    five_reset: float | None = None,
    scoped: dict[str, tuple[float, float | None]] | None = None,
) -> dict:
    """A usage reading as the store keeps it. ``five=None``: a plan with no
    5-hour window (20x), which the endpoint reports as ``no_five_hour``."""
    out: dict = {}
    if five is None:
        out["no_five_hour"] = True
    else:
        w: dict = {"pct": float(five)}
        if five_reset is not None:
            w["resets_at"] = iso(five_reset)
        out["five_hour"] = w
    seven: dict = {"pct": float(week)}
    if week_reset is not None:
        seven["resets_at"] = iso(week_reset)
    out["seven_day"] = seven
    if scoped:
        out["scoped"] = [
            {"name": name, "pct": float(pct), **({"resets_at": iso(r)} if r else {})}
            for name, (pct, r) in scoped.items()
        ]
    return out


@dataclass
class Account:
    """One slot. ``server``: what the usage endpoint answers now (a reading
    dict, or ``"http-429"`` / ``"http-403"``; ``None``: not asked, e.g. the
    poll planner has not reached it). ``stored``: the store row before any
    fetch this scenario makes (``last_good`` + when it was read)."""

    num: str
    tier: str = "5x"
    paid: bool = True                   # what the cached billing says
    billing_read_at: float = NOW - HOUR  # when that cache was read
    ends_at: float | None = None        # paid period ends (cancel / renewal)
    server: dict | str | None = None
    last_good: dict | None = None
    fetched_at: float | None = None
    failures: int = 0
    last_error: str | None = None
    # The background poller keeps this row current (every engine read applies
    # ``server``); False: only the engine's own fetch nominations reach it.
    polled: bool = True
    # Next remembered weekly reset of the account's current tier (the anchor
    # memory); None: derived from the newest reading's ``resets_at``.
    anchor: float | None = None

    @property
    def email(self) -> str:
        return f"a{self.num}@example.com"


@dataclass
class Gate:
    """Scripted probe answers per account: ``(status, weekly pct)``."""

    answers: dict[str, tuple[str, float]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)


class Scenario:
    def __init__(
        self,
        temp_home: Path,
        accounts: list[Account],
        *,
        active: str,
        **settings,
    ):
        settings.setdefault("strategy", "consume-first")
        settings.setdefault("threshold", 99.9)
        self.h = EngineHarness(temp_home, **settings)
        self.h.clock.now = NOW
        self.clock = self.h.clock
        self.sw = self.h.switcher
        self.sw._anchors.clock = self.clock
        self.sw._billing.clock = self.clock
        self.accounts = {a.num: a for a in accounts}
        for a in accounts:
            if a.last_good is None and isinstance(a.server, dict):
                a.last_good, a.fetched_at = a.server, NOW - MIN  # read last pass
            self.h.seed(int(a.num), a.email)
        self.h.make_live(self.accounts[active].email, int(active))
        self._initial_active = active
        self.gate = Gate()
        self.chats: dict[str, float] = {}  # model family -> last response time
        self.fetches: list[set[str]] = []
        self._patches = [
            patch("urllib.request.urlopen", side_effect=OSError("no network in scenarios")),
            patch.object(self.sw, "usage_entries_by_account", side_effect=self._entries),
            patch.object(self.sw, "paid_now_slots", side_effect=self._paid),
            patch.object(self.sw, "lapsed_slots", side_effect=self._lapsed, create=True),
            patch.object(self.sw, "perish_inputs", side_effect=self._perish),
            patch("claude_swap.gate.request_gate", side_effect=self._probe),
            patch("claude_swap.autoswitch.live_usage.active_models", side_effect=self._chat_models),
        ]
        for p in self._patches:
            p.start()

    def close(self) -> None:
        for p in reversed(self._patches):
            p.stop()

    # -- the boundaries --------------------------------------------------------

    def _fetch(self, a: Account) -> None:
        if a.server is None:
            return
        now = self.clock()
        if isinstance(a.server, dict):
            a.last_good = a.server
            a.fetched_at = now
            a.failures = 0
            a.last_error = None
        else:
            a.failures += 1
            a.last_error = a.server

    def _entry(self, a: Account) -> UsageEntry:
        now = self.clock()
        age = None if a.fetched_at is None else now - a.fetched_at
        return UsageEntry(
            last_good=a.last_good,
            fetched_at=a.fetched_at,
            age_s=age,
            last_attempt_at=now,
            consecutive_failures=a.failures,
            last_error=a.last_error,
        )

    def _entries(self, fetch=None, **_kw) -> dict[str, UsageEntry]:
        asked = set(self.accounts) if fetch is None else set(fetch)
        asked |= {n for n, a in self.accounts.items() if a.polled}
        self.fetches.append(asked)
        for num in asked:
            if num in self.accounts:
                self._fetch(self.accounts[num])
        return {num: self._entry(a) for num, a in self.accounts.items()}

    def _paid(self) -> set[str]:
        now = self.clock()
        return {
            n for n, a in self.accounts.items()
            if a.paid and (a.ends_at is None or a.ends_at > now)
        }

    def _lapsed(self) -> dict[str, float]:
        """Slot -> since when the cached billing says it has no paid plan."""
        now = self.clock()
        out = {}
        for n, a in self.accounts.items():
            if not a.paid:
                out[n] = a.billing_read_at
            elif a.ends_at is not None and a.ends_at <= now:
                out[n] = a.ends_at
        return out

    def _perish(self, now: float | None = None) -> dict[str, dict]:
        now = self.clock() if now is None else now
        out = {}
        for n, a in self.accounts.items():
            anchor = a.anchor
            if anchor is None:
                good = a.last_good if isinstance(a.last_good, dict) else {}
                seven = good.get("seven_day") if isinstance(good.get("seven_day"), dict) else {}
                reset = seven.get("resets_at")
                if isinstance(reset, str):
                    anchor = datetime.fromisoformat(reset.replace("Z", "+00:00")).timestamp()
            # The memory keeps a weekday + time: its next occurrence.
            while anchor is not None and anchor <= now:
                anchor += 7 * DAY
            out[n] = {"endsAt": a.ends_at, "anchorNext": anchor, "tier": TIERS[a.tier]}
        return out

    def _probe(self, token: str, now: float) -> gate.GateOutcome:
        m = re.fullmatch(r"sk-(\d+)", token)
        num = m.group(1) if m else self._initial_active
        self.gate.calls.append(num)
        answer = self.gate.answers.get(num)
        if answer is None:
            return gate.GateOutcome(None, error="network")
        status, d7 = answer
        return gate.GateOutcome({
            "status": status,
            "probedAt": now,
            "five_hour": {"pct": 10.0, "status": "allowed"},
            "seven_day": {"pct": d7, "status": status},
        })

    def _chat_models(self, _root, now=None, within_s=live_usage.MODEL_ACTIVE_S) -> set[str]:
        now = self.clock() if now is None else now
        return {m for m, t in self.chats.items() if now - t <= within_s}

    # -- driving ---------------------------------------------------------------

    def tick(self) -> TickOutcome:
        return self.h.engine.tick()

    def advance(self, seconds: float) -> None:
        self.clock.advance(seconds)

    def run(self, ticks: int, every: float = 20.0) -> list[TickOutcome]:
        out = []
        for _ in range(ticks):
            out.append(self.tick())
            self.advance(every)
        return out

    def listed(self) -> list[tuple[str, str]]:
        """``aswap list`` / the dashboard's order: ``(slot, group)`` from the
        switcher's own ranking on the stored rows (no fetch), with the same
        settings the engine runs on."""
        entries = {num: self._entry(a) for num, a in self.accounts.items()}
        with patch("claude_swap.switcher.load_settings", return_value=self.h.engine.settings):
            return self.sw.switch_priority_ranked(self.sw._build_accounts_info(), entries)

    def next_up(self) -> list[str]:
        return [n for n, g in self.listed() if g == "next"]

    def switch_by_hand(self, num: str) -> None:
        """What ``aswap switch N`` / an in-app ``/login`` leaves behind."""
        self.h.make_live(self.accounts[num].email, int(num))

    @property
    def active(self) -> str | None:
        return self.sw.current_account_number()

    def switches(self) -> list[SwitchEvent]:
        return [e for e in self.h.events if isinstance(e, SwitchEvent)]

    def moves(self) -> list[tuple[str, str]]:
        return [
            (str(e.from_ref["number"]) if e.from_ref else "?", str(e.to_ref["number"]))
            for e in self.switches()
        ]

    def exhausted(self) -> list[AllExhaustedEvent]:
        return [e for e in self.h.events if isinstance(e, AllExhaustedEvent)]

    def reasons(self) -> list[str]:
        return [e.reason for e in self.h.events if isinstance(e, NoSwitchEvent)]

    def trace(self) -> list[tuple]:
        """The engine's events, for assertion messages."""
        return [
            (e.kind, getattr(e, "reason", None) or getattr(e, "trigger", None),
             getattr(e, "detail", None))
            for e in self.h.events if e.kind != "poll"
        ]
