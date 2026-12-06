"""Owner-reported switching cases, replayed against the real engine.

Each test names the real case it locks down. The harness (scenario_harness.py)
scripts only the boundaries: a fake clock on Sat 2026-12-05 15:00 UTC-5, the
usage endpoint's answers, the billing cache, the gate probe and the chats'
models. Ranking, exits, holds and the list order are the production code.
"""

from __future__ import annotations

import logging

import pytest

from claude_swap.autoswitch import TickOutcome

from tests.scenario_harness import (
    DAY,
    HOUR,
    MIN,
    NOW,
    Account,
    Scenario,
    local,
    reading,
)

MON_7 = local(7, 7)      # Mon 07:00
MON_8 = local(7, 8)      # Mon 08:00
WED_15 = local(9, 15)    # Wed 15:00


@pytest.fixture
def world(temp_home):
    made: list[Scenario] = []

    def make(accounts, *, active, **settings) -> Scenario:
        s = Scenario(temp_home, accounts, active=active, **settings)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


# --- 1 ----------------------------------------------------------------------


class TestCase01DesktopThrash:
    def test_spent_twenty_x_accounts_lifted_to_99_5_by_the_gate_are_never_traded(self, world):
        """Case 1, desktop 2026-12-05: active A (20x, weekly 100%), B and C
        (20x) read 100% but the open gate lifts them to 99.5%. The old code went
        A->B->A->C every 20 s to 5 min. Expect: no switch, "exhausted" once."""
        spent = reading(five=None, week=100.0, week_reset=WED_15)
        s = world(
            [Account(n, tier="20x", server=spent) for n in ("1", "2", "3")],
            active="1",
        )
        s.gate.answers = {
            "1": ("rejected", 100.0),
            "2": ("allowed_warning", 99.0),
            "3": ("allowed_warning", 99.0),
        }
        s.run(30, every=20.0)
        s.run(12, every=5 * MIN)
        assert s.active == "1"
        assert s.moves() == [], s.trace()
        assert len(s.exhausted()) == 1, s.trace()


# --- 2 / 3 ------------------------------------------------------------------


def _desktop_stuck(world, *, e_f: dict) -> Scenario:
    """Active D: 20x, weekly 24%, resets Wed 15:00, no 5-hour window."""
    d = Account(
        "1", tier="20x",
        server=reading(five=None, week=24.0, week_reset=WED_15),
    )
    return world([d, Account("2", **e_f["2"]), Account("3", **e_f["3"])], active="1")


class TestCase02DesktopStuck:
    def test_five_x_accounts_in_429_backoff_rank_on_their_last_good_reading(self, world):
        """Case 2, desktop 2026-12-05: active D (20x, 24%, resets Wed 15:00);
        E and F (5x, 5h 0%, weekly 0%, reset Mon 07:00 / 08:00) answer 429 but
        have a good last reading. Auto prefers E/F over D."""
        def stale(reset):
            return dict(
                tier="5x", server="http-429", failures=3, last_error="http-429",
                last_good=reading(five=0.0, week=0.0, week_reset=reset),
                fetched_at=NOW - 6 * HOUR,
            )

        s = _desktop_stuck(world, e_f={"2": stale(MON_7), "3": stale(MON_8)})
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.active == "2"  # E: its weekly quota perishes first


class TestCase03ResubscribedAfterLapse:
    """Case 3: E and F went free -> 5x today after a lapse whose old weekly
    window has ended; no fresh read yet. They count as 0% and are preferred."""

    @staticmethod
    def _old(reset_passed: float) -> dict:
        # Last read before the lapse, on the old plan; that week is over.
        return reading(five=None, week=100.0, week_reset=reset_passed)

    def test_still_429_after_the_resubscribe(self, world):
        def acct(anchor):
            return dict(
                tier="5x", server="http-429", failures=2, last_error="http-429",
                last_good=self._old(local(3, 10)), fetched_at=local(2, 9), anchor=anchor,
            )

        s = _desktop_stuck(world, e_f={"2": acct(MON_7), "3": acct(MON_8)})
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.active in {"2", "3"}

    def test_backoff_cleared_and_not_read_yet(self, world):
        """The resubscribe clears the 403/429 streak (``_on_resubscribed``);
        until the planner reaches the slot it has no failure and no fresh
        read. Its old week is over, so it is 0% used, not unknown."""
        def acct(anchor):
            return dict(
                tier="5x", server=None, failures=0,
                last_good=self._old(local(3, 10)), fetched_at=local(2, 9), anchor=anchor,
            )

        s = _desktop_stuck(world, e_f={"2": acct(MON_7), "3": acct(MON_8)})
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.active in {"2", "3"}


# --- 4 ----------------------------------------------------------------------


class TestCase04LapsedNeverACandidate:
    def test_a_lapsed_account_with_a_stale_good_reading_is_not_an_escape(self, world):
        """Case 4: G has no paid plan, answers 403, and its last good reading
        (5% used) is from a week that has ended. Even with the active account
        at its limit, G is never a target."""
        s = world(
            [
                Account("1", server=reading(five=0.0, week=100.0, week_reset=WED_15)),
                Account(
                    "2", paid=False, server="http-403", failures=6, last_error="http-403",
                    last_good=reading(five=5.0, week=5.0, week_reset=local(1, 10)),
                    fetched_at=local(1, 9),
                ),
            ],
            active="1",
        )
        s.run(5, every=MIN)
        assert s.moves() == [], s.trace()
        assert s.active == "1"


# --- 5 ----------------------------------------------------------------------


class TestCase05SixteenHourRule:
    def test_twenty_x_waits_at_twenty_hours_and_goes_first_at_fifteen(self, world):
        """Case 5: 20x account H (weekly resets in 20 h) waits behind 5x
        accounts with room; once 15 h are left it goes first."""
        h_reset = NOW + 20 * HOUR
        s = world(
            [
                Account("1", server=reading(five=10.0, week=30.0, week_reset=local(10, 12))),
                Account("2", tier="20x", server=reading(five=None, week=40.0, week_reset=h_reset)),
                Account("3", server=reading(five=0.0, week=20.0, week_reset=local(8, 9))),
            ],
            active="1",
        )
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.active == "3"  # the 5x with room, not H at 20 h
        s.clock.now = h_reset - 16.5 * HOUR  # still outside the 16 h window
        assert s.tick() is not TickOutcome.SWITCHED, s.trace()
        assert s.active == "3"
        s.clock.now = h_reset - 15 * HOUR    # inside it
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.active == "2"
        assert s.moves() == [("1", "3"), ("3", "2")]


# --- 8 ----------------------------------------------------------------------


def _hold_world(world, **settings) -> Scenario:
    s = world(
        [
            Account("1", server=reading(five=0.0, week=10.0, week_reset=NOW + 1 * DAY)),
            Account("2", server=reading(five=0.0, week=10.0, week_reset=NOW + 2 * DAY)),
            Account("3", server=reading(five=0.0, week=20.0, week_reset=NOW + 4 * DAY)),
        ],
        active="1",
        **settings,
    )
    assert s.tick() is TickOutcome.NO_ACTION, s.trace()  # 1 already perishes first
    s.switch_by_hand("3")
    return s


class TestCase08ManualHold:
    def test_no_optional_move_within_sixty_minutes(self, world):
        """Case 8: a manual switch to J holds it for 60 min: the consume-first
        move it would otherwise make is held."""
        s = _hold_world(world)
        for _ in range(6):
            assert s.tick() is TickOutcome.NO_ACTION, s.trace()
            s.advance(9 * MIN)
        assert s.active == "3"
        assert "manual-hold" in s.reasons()
        assert s.moves() == []

    def test_nearing_the_limit_still_moves(self, world):
        """Case 8: inside the hold, J reaching the threshold still moves."""
        s = _hold_world(world)
        s.tick()
        s.advance(5 * MIN)
        s.accounts["3"].server = reading(five=0.0, week=99.95, week_reset=NOW + 4 * DAY)
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.switches()[-1].trigger != "consume-first"
        assert s.active != "3"

    def test_normal_ranking_resumes_after_sixty_minutes(self, world):
        """Case 8: after 60 min the optional move happens."""
        s = _hold_world(world)
        assert s.tick() is TickOutcome.NO_ACTION
        s.advance(61 * MIN)
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.active == "1"
        assert s.switches()[-1].trigger == "consume-first"


# --- 10 ---------------------------------------------------------------------


class TestCase10AllExhaustedThenAReset:
    def test_stays_until_the_reset_then_switches_once(self, world):
        """Case 10: every account is spent; B's weekly resets at 17:00. Auto
        stays put (one "exhausted" line) until then, then moves once to B."""
        b_reset = NOW + 2 * HOUR
        s = world(
            [
                Account("1", tier="20x", server=reading(five=None, week=100.0, week_reset=WED_15)),
                Account("2", server=reading(five=0.0, week=100.0, week_reset=b_reset)),
                Account("3", tier="20x", server=reading(five=None, week=100.0, week_reset=local(8, 10))),
            ],
            active="1",
        )
        while s.clock() < b_reset - MIN:
            s.tick()
            s.advance(5 * MIN)
        assert s.moves() == [], s.trace()
        assert len(s.exhausted()) == 1
        s.clock.now = b_reset + MIN
        s.accounts["2"].server = reading(five=0.0, week=0.0, week_reset=b_reset + 7 * DAY)
        s.run(10, every=MIN)
        assert s.moves() == [("1", "2")], s.trace()
        assert s.active == "2"


# --- 12 ---------------------------------------------------------------------


class TestCase12FiveHourRoundTrip:
    def test_five_hour_limit_moves_through_5x_then_20x_and_back(self, world):
        """Case 12: the active 5x hits its 5-HOUR limit with weekly room left:
        auto moves to the next 5x with 5h room (soonest weekly first); with no
        5x left it uses the 20x; when a 5x's 5h window resets it goes back."""
        one_back = NOW + 2 * HOUR
        s = world(
            [
                Account("1", server=reading(five=100.0, five_reset=one_back, week=40.0, week_reset=local(10, 9))),
                Account("2", server=reading(five=0.0, week=30.0, week_reset=local(8, 9))),
                Account("3", server=reading(five=0.0, week=30.0, week_reset=local(9, 9))),
                Account("4", tier="20x", server=reading(five=None, week=10.0, week_reset=local(11, 9))),
            ],
            active="1",
        )
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.active == "2"
        s.advance(10 * MIN)
        s.accounts["2"].server = reading(five=100.0, five_reset=NOW + 4 * HOUR, week=31.0, week_reset=local(8, 9))
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.active == "3"
        s.advance(10 * MIN)
        s.accounts["3"].server = reading(five=100.0, five_reset=NOW + 4 * HOUR, week=31.0, week_reset=local(9, 9))
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.active == "4"
        # Until account 1's 5-hour window resets, the 20x keeps the work.
        while s.clock() < one_back:
            assert s.tick() is not TickOutcome.SWITCHED, s.trace()
            s.advance(10 * MIN)
        s.accounts["1"].server = reading(five=0.0, week=40.0, week_reset=local(10, 9))
        s.advance(MIN)
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.active == "1"
        assert s.moves() == [("1", "2"), ("2", "3"), ("3", "4"), ("4", "1")]


# --- 13 ---------------------------------------------------------------------


class TestCase13PerModelWeekly:
    def test_a_spent_model_week_binds_only_while_chats_use_it(self, world, caplog):
        """Case 13: account 2 has 7d 92% but its Opus weekly at 100%. While
        chats use Opus it is not a target; once no chat has used Opus for
        10 min it is a valid target again."""
        s = world(
            [
                Account("1", server=reading(five=0.0, week=50.0, week_reset=local(10, 9))),
                Account("2", server=reading(
                    five=0.0, week=92.0, week_reset=local(7, 9),
                    scoped={"Opus": (100.0, local(7, 9))},
                )),
                Account("3", server=reading(five=0.0, week=40.0, week_reset=local(9, 9))),
            ],
            active="1",
        )
        s.chats["Opus"] = NOW
        with caplog.at_level(logging.INFO, logger="claude-swap"):
            assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert "Chats are using Opus: its weekly limit now counts" in caplog.text
        assert s.active == "3"  # not 2, whose Opus week is spent
        s.advance(5 * MIN)
        s.tick()
        assert s.active == "3"
        s.advance(6 * MIN)  # 11 min since the last Opus response
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.active == "2"


# --- 14 ---------------------------------------------------------------------


class TestCase14PlanEndAsPerishTime:
    def test_a_twenty_x_plan_ending_in_ten_hours_goes_first(self, world):
        """Case 14: a cancelling 20x whose plan ends in 10 h (weekly reset is
        later) is inside the 16 h window by its plan end, so it goes first."""
        s = world(
            [
                Account("1", server=reading(five=10.0, week=20.0, week_reset=local(10, 9))),
                Account("2", tier="20x", ends_at=NOW + 10 * HOUR,
                        server=reading(five=None, week=30.0, week_reset=WED_15)),
                Account("3", server=reading(five=0.0, week=30.0, week_reset=local(8, 9))),
            ],
            active="1",
        )
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.active == "2"

    def test_after_the_plan_end_it_is_never_a_target(self, world):
        """Case 14: once the plan has ended the account is lapsed: even with a
        reading taken minutes before the end, it is not where auto goes."""
        end = NOW + 10 * HOUR
        s = world(
            [
                Account("1", server=reading(five=0.0, week=100.0, week_reset=local(10, 9))),
                Account("2", tier="20x", ends_at=end,
                        server=reading(five=None, week=30.0, week_reset=WED_15)),
                Account("3", server=reading(five=0.0, week=100.0, week_reset=local(8, 9))),
            ],
            active="1",
        )
        s.clock.now = end - 2 * MIN
        s.sw.usage_entries_by_account(fetch={"2"})   # its last good reading
        s.accounts["2"].server = "http-403"
        s.clock.now = end + MIN
        s.run(5, every=MIN)
        assert s.moves() == [], s.trace()
        assert s.active == "1"


# --- 15 ---------------------------------------------------------------------


class TestCase15HeldResetIsNotRoom:
    def test_a_spent_week_with_a_reset_on_hand_stays_no_room(self, world):
        """Case 15: account 2 is at 100% weekly with an unused 7d reset held.
        aswap never spends a reset on its own, so 2 is no room: auto stays."""
        s = world(
            [
                Account("1", server=reading(five=0.0, week=100.0, week_reset=local(10, 9))),
                Account("2", server=reading(five=0.0, week=100.0, week_reset=local(8, 9))),
            ],
            active="1",
        )
        s.run(5, every=MIN)
        assert s.moves() == []
        assert len(s.exhausted()) == 1


# --- 16 ---------------------------------------------------------------------


class TestCase16FreshPurchaseBeforeBillingCatchesUp:
    def test_a_fresh_successful_read_makes_it_a_candidate(self, world):
        """Case 16: cached billing (read an hour ago) says lapsed, but the
        account was just bought: a fresh usage read succeeds on a paid tier.
        It becomes a candidate on this tick or the next, not an hour later."""
        s = world(
            [
                Account("1", server=reading(five=0.0, week=100.0, week_reset=local(10, 9))),
                Account("2", paid=False, billing_read_at=NOW - HOUR,
                        server=reading(five=0.0, week=0.0, week_reset=NOW + 7 * DAY)),
            ],
            active="1",
        )
        s.tick()
        s.advance(MIN)
        s.tick()
        assert s.moves() == [("1", "2")], s.trace()


# --- 17 ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "limit",
    ["5h", "weekly", "model"],
)
def test_case17_no_return_trip_while_the_left_account_is_at_its_limit(world, limit):
    """Case 17: after an at-limit switch A->B, auto never goes back to A
    while A is still at its limit, whatever the limit (5h, weekly, model
    weekly). B burning down, and the cooldown passing, change nothing."""
    a_reset = local(8, 9)
    a = {
        "5h": reading(five=100.0, five_reset=NOW + 4 * HOUR, week=40.0, week_reset=a_reset),
        "weekly": reading(five=0.0, week=100.0, week_reset=a_reset),
        "model": reading(five=0.0, week=60.0, week_reset=a_reset,
                         scoped={"Opus": (100.0, a_reset)}),
    }[limit]
    s = world(
        [
            Account("1", server=a),
            Account("2", server=reading(five=10.0, week=50.0, week_reset=local(10, 9))),
        ],
        active="1",
    )
    s.chats["Opus"] = NOW
    assert s.tick() is TickOutcome.SWITCHED, s.trace()
    assert s.active == "2"
    for pct in (60, 70, 80, 90, 95, 98):
        s.chats["Opus"] = s.clock()
        s.accounts["2"].server = reading(five=pct, week=pct, week_reset=local(10, 9))
        s.advance(6 * MIN)
        s.tick()
    assert s.moves() == [("1", "2")], s.trace()


# --- 18 ---------------------------------------------------------------------


class TestCase18ThresholdSemantics:
    def test_an_optional_move_goes_to_a_sooner_perishing_account_with_room(self, world):
        """Case 18: consume-first below the threshold moves (optional) to an
        account whose quota perishes sooner, and only to one with room."""
        s = world(
            [
                Account("1", server=reading(five=0.0, week=50.0, week_reset=local(10, 9))),
                # Sooner, but spent: a move there would be left at once.
                Account("2", server=reading(five=0.0, week=99.5, week_reset=local(7, 9))),
                # Sooner, but its 5-hour window is at the limit.
                Account("3", server=reading(five=100.0, five_reset=NOW + 3 * HOUR, week=10.0, week_reset=local(8, 9))),
                Account("4", server=reading(five=0.0, week=40.0, week_reset=local(9, 9))),
            ],
            active="1",
        )
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.switches()[-1].trigger == "consume-first"
        assert s.active == "4"

    def test_no_optional_move_when_nothing_perishes_sooner(self, world):
        s = world(
            [
                Account("1", server=reading(five=0.0, week=50.0, week_reset=local(7, 9))),
                Account("2", server=reading(five=0.0, week=10.0, week_reset=local(9, 9))),
            ],
            active="1",
        )
        s.run(3, every=10 * MIN)
        assert s.moves() == []

    def test_the_forced_move_fires_at_the_threshold_and_not_before(self, world):
        """Case 18: with the active account perishing first, nothing moves at
        99.8%; at 99.9% (the threshold) the forced move fires."""
        s = world(
            [
                Account("1", server=reading(five=0.0, week=99.8, week_reset=local(7, 9))),
                Account("2", server=reading(five=0.0, week=10.0, week_reset=local(9, 9))),
            ],
            active="1",
        )
        s.tick()
        assert s.moves() == [], s.trace()
        s.advance(MIN)
        s.accounts["1"].server = reading(five=0.0, week=99.9, week_reset=local(7, 9))
        assert s.tick() is TickOutcome.SWITCHED, s.trace()
        assert s.switches()[-1].trigger in ("proactive", "at-limit")
        assert s.active == "2"


# --- 6 / 7: plan changes and resets in the weekly memory --------------------


class _Memory:
    """The switcher's usage hook (``_observe_usage``) on the real billing
    cache and weekly-anchor memory, on the scenario clock."""

    IDENT = ("a7@example.com", "")
    WEEK = local(10, 9)

    def __init__(self, temp_home, tier: str):
        from tests.test_autoswitch import EngineHarness

        h = EngineHarness(temp_home)
        h.clock.now = NOW
        h.seed(7, self.IDENT[0])
        self.clock = h.clock
        self.sw = h.switcher
        self.sw._anchors.clock = self.clock
        self.sw._billing.clock = self.clock
        self.sw._billing._save({"7": {
            "email": self.IDENT[0], "organizationUuid": "", "subscriptionStatus": "active",
            "rateLimitTier": tier, "fetchedAt": NOW - HOUR, "nextCheckAt": 9e12,
        }})

    def poll(self, pct: float) -> None:
        self.sw._observe_usage(
            "7", self.IDENT, {"seven_day": {"pct": pct, "resets_at": _iso(self.WEEK)}}
        )
        self.clock.advance(MIN)

    def profile_reads(self, tier: str) -> None:
        rows = self.sw._billing._load()
        rows["7"].update(rateLimitTier=tier, fetchedAt=self.clock())
        self.sw._billing._save(rows)
        self.clock.advance(MIN)

    def row(self) -> dict:
        return self.sw._anchors.get(self.IDENT)


def _iso(ts: float) -> str:
    from tests.scenario_harness import iso

    return iso(ts)


class TestCase06UpgradeKeepsEachTiersCount:
    def test_a_first_poll_after_an_upgrade_does_not_overwrite_the_old_tier(self, temp_home, caplog):
        """Case 6, 2026-12-01: 5x at 94% weekly upgrades to 20x. The first poll
        still has tier 5x cached but reads 1%: the 1% must not overwrite the 5x
        94%, is not a reset, and lands under 20x once the profile confirms."""
        m = _Memory(temp_home, TIERS_5X)
        m.poll(94.0)
        with caplog.at_level(logging.INFO, logger="claude-swap"):
            m.poll(1.0)  # profile not re-read yet: still says 5x
            assert m.row()["tiers"]["max_5x"]["usage"]["pct"] == 94.0
            assert "max_20x" not in m.row()["tiers"]
            m.profile_reads(TIERS_20X)
            m.poll(1.0)
        row = m.row()
        assert row["tier"] == "max_20x"
        assert row["tiers"]["max_5x"]["usage"]["pct"] == 94.0
        assert row["tiers"]["max_20x"]["usage"]["pct"] == 1.0
        assert not row.get("resetDrops")
        assert "a limit reset was used" not in caplog.text


class TestCase07ResetDetection:
    def test_a_fall_on_the_same_plan_is_a_reset_used_at_detection_time(self, temp_home, caplog):
        """Case 7: same plan, same window, weekly 99% -> 1%: a reset was used
        on claude.ai; it is dated with the time aswap detected it, and the
        billing read that later lists the spend takes that time ("detected")."""
        from datetime import datetime, timezone

        m = _Memory(temp_home, TIERS_5X)
        m.poll(99.0)
        m.poll(1.0)              # held: the profile must confirm the plan first
        m.profile_reads(TIERS_5X)
        detected = m.clock()
        with caplog.at_level(logging.INFO, logger="claude-swap"):
            m.poll(1.0)
        at = datetime.fromtimestamp(detected, timezone.utc).isoformat()
        assert [d["at"] for d in m.row()["resetDrops"]] == [at]
        assert "7d 99% -> 1% on the same plan: a limit reset was used" in caplog.text
        m.sw._anchors.note_resets_used(
            m.IDENT, [{"id": "grant-1", "name": "Weekly", "used": 1, "total": 1}]
        )
        [used] = m.row()["resetsUsed"]
        assert (used["usedAt"], used["via"]) == (at, "detected")

    def test_a_fall_at_a_plan_change_is_not_a_reset(self, temp_home):
        """Case 7: 5x -> 20x with 99% -> 3% is a plan change, not a reset."""
        m = _Memory(temp_home, TIERS_5X)
        m.poll(99.0)
        m.poll(3.0)
        m.profile_reads(TIERS_20X)
        m.poll(3.0)
        row = m.row()
        assert not row.get("resetDrops")
        assert row["tiers"]["max_5x"]["usage"]["pct"] == 99.0
        assert row["tiers"]["max_20x"]["usage"]["pct"] == 3.0


TIERS_5X = "default_claude_max_5x"
TIERS_20X = "default_claude_max_20x"


# --- 9 ----------------------------------------------------------------------


def _hold_lock_then_die(path: str, ready) -> None:
    import os

    from claude_swap.locking import acquire_single_instance

    if acquire_single_instance(__import__("pathlib").Path(path)) is not None:
        ready.set()
    os._exit(0)  # a crash: no release


class TestCase09SingleInstance:
    class _Loop:
        started: list = []

        def __init__(self, *a, **kw):
            type(self).started.append(self)

        def run_loop(self):
            return 0

        def stop(self):
            pass

    def _auto(self) -> list:
        import sys
        from unittest.mock import patch

        from claude_swap import cli

        self._Loop.started = []
        with patch("claude_swap.autoswitch.AutoSwitchEngine", self._Loop), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "auto"]):
            try:
                cli.main()
            except SystemExit:
                pass
        return self._Loop.started

    def test_a_second_loop_exits_and_a_new_one_starts_after_the_holder_dies(self, temp_home, capsys):
        """Case 9, desktop 2026-12-02..05: two `aswap auto` loops ran side by
        side. A second loop exits while the first holds the lock; once the
        holder is gone (even by a crash) a new loop starts."""
        import multiprocessing

        from claude_swap.locking import AUTO_LOCK_FILENAME
        from claude_swap.paths import get_backup_root

        backup = get_backup_root()
        backup.mkdir(parents=True, exist_ok=True)
        path = backup / AUTO_LOCK_FILENAME
        from claude_swap.locking import acquire_single_instance

        first = acquire_single_instance(path)
        assert first is not None
        try:
            assert self._auto() == []
            assert "already running" in capsys.readouterr().out
        finally:
            first.release()

        ctx = multiprocessing.get_context("spawn")
        ready = ctx.Event()
        holder = ctx.Process(target=_hold_lock_then_die, args=(str(path), ready))
        holder.start()
        assert ready.wait(timeout=30)
        holder.join(timeout=30)
        assert len(self._auto()) == 1


# --- 11 and the list side of 4 / 12 / 14 / 15 / 16 --------------------------


def _mixed(world) -> Scenario:
    """Active 5x; 5x accounts with room; a 20x far from losing its week; a
    20x 10 h from losing it; a paid account with no room; a lapsed one."""
    return world(
        [
            Account("1", server=reading(five=0.0, week=50.0, week_reset=local(10, 9))),
            Account("2", server=reading(five=0.0, week=30.0, week_reset=local(8, 9))),
            Account("3", server=reading(five=0.0, week=20.0, week_reset=local(9, 9))),
            Account("4", tier="20x", server=reading(five=None, week=10.0, week_reset=local(11, 9))),
            Account("5", tier="20x", server=reading(five=None, week=40.0, week_reset=NOW + 10 * HOUR)),
            Account("6", server=reading(five=0.0, week=100.0, week_reset=local(8, 12))),
            Account(
                "7", paid=False, server="http-403", failures=9, last_error="http-403",
                last_good=reading(five=0.0, week=3.0, week_reset=local(1, 9)),
                fetched_at=local(1, 8),
            ),
        ],
        active="1",
    )


class TestCase11ListOrderIsAutoOrder:
    def test_the_lists_next_is_where_the_engine_goes_tick_by_tick(self, world):
        """Case 11: for active / 5x with room / 20x far from loss / 20x near
        loss / spent / lapsed, the list's first "next" is, at every step,
        the account the engine moves to as accounts run out one by one."""
        s = _mixed(world)
        first = s.listed()
        assert first[0] == ("1", "active")
        assert [n for n, g in first if g == "next"] == ["5", "2", "3", "4"]
        assert first[-1] == ("7", "lapsed")

        picks = []
        for _ in range(8):
            shown = s.next_up()
            if not shown:
                break
            assert s.tick() is TickOutcome.SWITCHED, s.trace()
            assert s.active == shown[0], (shown, s.trace())
            picks.append(s.active)
            spent = s.accounts[s.active]
            week = spent.server["seven_day"]
            spent.server = reading(
                five=None if spent.tier == "20x" else 0.0,
                week=100.0, week_reset=_ts(week["resets_at"]),
            )
            s.advance(10 * MIN)
        # The original active comes back after the sooner-perishing accounts.
        assert picks == ["5", "2", "3", "1", "4"]
        s.tick()
        assert s.moves()[-1] == ("1", "4")
        last = s.listed()
        assert last[0][1] == "active"
        assert [g for _, g in last[1:]] == ["spent"] * 5 + ["lapsed"]
        assert last[-1][0] == "7"


def _ts(iso_z: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(iso_z.replace("Z", "+00:00")).timestamp()


class TestListSideOfTheCases:
    def test_case04_lapsed_is_last_and_the_active_paid_account_first(self, world):
        """Case 4: the lapsed account sits at the very bottom of the list."""
        listed = _mixed(world).listed()
        assert listed[0] == ("1", "active")
        assert listed[-1] == ("7", "lapsed")
        assert [n for n, g in listed if g == "lapsed"] == ["7"]

    def test_case12_a_five_hour_block_is_no_room_until_its_reset(self, world):
        """Case 12: a 5h-blocked account is "no room", back at its 5h reset
        (ahead of a week-spent one), never lapsed or spent-for-the-week."""
        from claude_swap.switcher import rank_label

        s = world(
            [
                Account("1", server=reading(five=10.0, week=30.0, week_reset=local(10, 9))),
                Account("2", server=reading(five=0.0, week=100.0, week_reset=local(8, 9))),
                Account("3", server=reading(five=100.0, five_reset=NOW + 2 * HOUR,
                                            week=40.0, week_reset=local(9, 9))),
            ],
            active="1",
        )
        listed = s.listed()
        assert listed == [("1", "active"), ("3", "spent"), ("2", "spent")]
        assert rank_label("spent", "3", None) == "no room: acc #3"

    def test_case14_after_the_plan_end_it_drops_to_the_bottom(self, world):
        """Case 14: first while the plan runs (10 h left: inside the 16 h
        window), lapsed at the bottom once it has ended."""
        end = NOW + 10 * HOUR
        s = world(
            [
                Account("1", server=reading(five=10.0, week=20.0, week_reset=local(10, 9))),
                Account("2", tier="20x", ends_at=end,
                        server=reading(five=None, week=30.0, week_reset=WED_15)),
                Account("3", server=reading(five=0.0, week=30.0, week_reset=local(8, 9))),
            ],
            active="1",
        )
        assert s.next_up() == ["2", "3"]
        s.clock.now = end + MIN
        assert s.listed()[-1] == ("2", "lapsed")
        assert s.next_up() == ["3"]

    def test_case15_a_held_reset_does_not_make_a_spent_week_room(self, world):
        """Case 15: a 7d reset on hand is not room (aswap never spends one)."""
        s = world(
            [
                Account("1", server=reading(five=0.0, week=40.0, week_reset=local(10, 9))),
                Account("2", server=reading(five=0.0, week=100.0, week_reset=local(8, 9))),
            ],
            active="1",
        )
        s.sw._billing._save({"2": {
            "email": "a2@example.com", "organizationUuid": "", "subscriptionStatus": "active",
            "limitResets": [{"id": "g1", "name": "Weekly", "left": 1,
                             "expiresAt": "2027-01-01T00:00:00+00:00"}],
        }})
        assert s.listed() == [("1", "active"), ("2", "spent")]

    def test_case16_a_fresh_read_lifts_a_stale_lapsed_cache(self, world):
        """Case 16: billing cached as lapsed an hour ago, but a usage read
        succeeds now: the list shows it as next, like auto, not at the bottom."""
        s = world(
            [
                Account("1", server=reading(five=0.0, week=100.0, week_reset=local(10, 9))),
                Account("2", paid=False, billing_read_at=NOW - HOUR,
                        server=reading(five=0.0, week=0.0, week_reset=NOW + 7 * DAY)),
            ],
            active="1",
        )
        assert s.listed() == [("1", "active"), ("2", "next")]


class TestCase14RealBillingCache:
    def test_a_confirmed_cancellation_past_its_end_is_not_paid(self, temp_home):
        """Case 14 on the real billing cache: an exact "cancel at period end"
        reading whose end has passed must not read as paid (the view falls
        back to a monthly estimate and calls it renewing until the profile is
        re-read), else its stale reading is projected forward as room."""
        from tests.test_autoswitch import EngineHarness

        h = EngineHarness(temp_home)
        h.clock.now = NOW
        h.switcher._billing.clock = h.clock
        h.seed(2, "a2@example.com")
        end = NOW + 10 * HOUR
        h.switcher._billing._save({"2": {
            "email": "a2@example.com", "organizationUuid": "", "source": "exact",
            "subscriptionStatus": "active", "subscriptionCreatedAt": "2026-07-16T03:31:28Z",
            "currentPeriodEnd": _iso(end), "cancelAtPeriodEnd": True,
            "fetchedAt": NOW - HOUR,
        }})
        assert h.switcher.paid_now_slots() == {"2"}
        assert h.switcher.lapsed_slots() == {}
        h.clock.now = end + MIN
        assert h.switcher.paid_now_slots() == set()
        assert h.switcher.lapsed_slots() == {"2": end}
