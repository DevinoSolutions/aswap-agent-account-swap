"""``priority_order``: every account in auto's switch preference (``ui.listOrder priority``)."""

from __future__ import annotations

from claude_swap.autoswitch import priority_order

NOW = 1_000_000.0
DAY = 86400.0


def _order(headroom, *, consume_first=True, perish=None, priority=(), unusable=(), caps=None):
    nums = list(headroom)
    return priority_order(
        nums,
        consume_first=consume_first,
        usage={n: None for n in nums},
        headroom=headroom,
        perish=perish or {},
        caps=caps or {},
        priority=list(priority),
        threshold=90.0,
        unusable=set(unusable),
        now=NOW,
    )


class TestConsumeFirst:
    def test_soonest_lost_quota_first_and_a_cancellation_beats_its_reset(self):
        perish = {
            "1": {"anchorNext": NOW + 5 * DAY},
            "2": {"anchorNext": NOW + 2 * DAY},
            # Resets in 6 days, but its plan ends tomorrow: that quota goes first.
            "3": {"anchorNext": NOW + 6 * DAY, "endsAt": NOW + 1 * DAY},
        }
        assert _order({"1": 80.0, "2": 80.0, "3": 80.0}, perish=perish) == ["3", "2", "1"]

    def test_unknown_reset_sorts_after_known_and_headroom_breaks_ties(self):
        perish = {"1": {"anchorNext": NOW + DAY}, "2": {"anchorNext": NOW + DAY}}
        assert _order({"9": 90.0, "1": 30.0, "2": 70.0}, perish=perish) == ["2", "1", "9"]


class TestBest:
    def test_most_headroom_first_scaled_by_tier(self):
        # 40% of a 4x account is more work than 60% of a 1x one.
        assert _order({"1": 60.0, "2": 40.0, "3": 20.0}, consume_first=False,
                      caps={"2": 4.0}) == ["2", "1", "3"]


class TestTiers:
    def test_priority_first_then_healthy_then_over_threshold_limit_unknown_unusable(self):
        headroom = {
            "1": None,   # unreadable
            "2": 0.0,    # at its limit
            "3": 5.0,    # over the 90% threshold
            "4": 1.0,    # last point: an escape only
            "5": 50.0,
            "6": 60.0,   # priority
            "7": 90.0,   # disabled
        }
        # 4 perishes soonest, yet ranks below 5: a last point is not real room.
        # Within that tier the strategy still decides, so it leads 3.
        perish = {"4": {"endsAt": NOW + 3600}}
        order = _order(headroom, perish=perish, priority=["6"], unusable=["7"])
        assert order == ["6", "5", "4", "3", "2", "1", "7"]

    def test_priority_account_without_room_is_not_first(self):
        assert _order({"1": 0.0, "2": 40.0}, priority=["1"]) == ["2", "1"]

    def test_slot_order_breaks_full_ties(self):
        assert _order({"3": 50.0, "1": 50.0, "2": 50.0}) == ["3", "1", "2"]


class TestNoFiveHourAccountsWait:
    """Owner 2026-11-30: accounts with a 5-hour window are drained first; one
    with only a weekly limit waits until its quota perishes within 16 hours,
    then goes ahead of them all."""

    HOUR = 3600.0

    def _run(self, hours_20x):
        from claude_swap.autoswitch import priority_order

        usage = {
            "5a": {"five_hour": {"pct": 10.0}},
            "5b": {"five_hour": {"pct": 10.0}},
            "20": {"no_five_hour": True},
        }
        perish = {
            "5a": {"anchorNext": NOW + 3 * DAY},
            "5b": {"anchorNext": NOW + 2 * self.HOUR},
            "20": {"anchorNext": NOW + hours_20x * self.HOUR},
        }
        return priority_order(
            list(usage), consume_first=True, usage=usage,
            headroom={n: 80.0 for n in usage}, perish=perish, caps={}, priority=[],
            threshold=90.0, unusable=set(), now=NOW,
        )

    def test_it_waits_behind_every_five_hour_account_even_resetting_sooner(self):
        assert self._run(28) == ["5b", "5a", "20"]

    def test_inside_sixteen_hours_it_goes_first(self):
        assert self._run(16) == ["20", "5b", "5a"]
        assert self._run(16.1) == ["5b", "5a", "20"]

    def test_a_plan_ending_inside_the_window_counts(self):
        from claude_swap.autoswitch import _drain_order_ts, _perishable_ts

        perish = {"20": {"anchorNext": NOW + 3 * DAY, "endsAt": NOW + 5 * self.HOUR}}
        usage = {"no_five_hour": True}
        assert _drain_order_ts(perish, "20", usage, NOW) < NOW
        # The real time is untouched for everything that is not ordering.
        assert _perishable_ts(perish, "20", usage, NOW) == NOW + 5 * self.HOUR


class TestOwnerOrder:
    """Owner 2026-12-05: active first, then the next-up accounts in auto's
    order, then paid accounts with no room (soonest back first), then the
    lapsed at the very bottom."""

    def _ranked(self, usage, headroom, **kw):
        from claude_swap.autoswitch import priority_ranked

        return priority_ranked(
            list(usage), consume_first=True, usage=usage, headroom=headroom,
            perish=kw.pop("perish", {}), caps={}, priority=[], threshold=90.0,
            unusable=kw.pop("unusable", set()), now=NOW, **kw,
        )

    def test_groups_in_order(self):
        soon, later = NOW + 2 * DAY, NOW + 4 * DAY
        usage = {
            "1": {"no_five_hour": True, "seven_day": {"pct": 24.0}},
            "2": {"five_hour": {"pct": 0.0}, "seven_day": {"pct": 10.0}},
            "3": {"five_hour": {"pct": 0.0}, "seven_day": {"pct": 30.0}},
            "4": {"five_hour": {"pct": 0.0}, "seven_day": {"pct": 100.0}},
            "5": {"five_hour": {"pct": 0.0}, "seven_day": {"pct": 99.5}},
            "6": {"five_hour": {"pct": 0.0}, "seven_day": {"pct": 0.0}},
        }
        headroom = {"1": 76.0, "2": 90.0, "3": 70.0, "4": 0.0, "5": 0.5, "6": 100.0}
        perish = {
            "2": {"anchorNext": NOW + DAY}, "3": {"anchorNext": NOW + 3 * DAY},
            "4": {"anchorNext": later}, "5": {"anchorNext": soon},
        }
        usage["4"]["seven_day"]["resets_at"] = "1970-01-06T00:00:00+00:00"
        out = self._ranked(usage, headroom, active="1", lapsed={"6"}, perish=perish)
        assert [n for n, _ in out][:3] == ["1", "2", "3"]
        assert [g for _, g in out] == [
            "active", "next", "next", "spent", "spent", "lapsed",
        ]
        assert [n for n, _ in out][-1] == "6"
        assert {n for n, g in out if g == "spent"} == {"4", "5"}

    def test_a_weekly_spent_account_is_never_next_even_with_headroom_credit(self):
        usage = {
            "1": {"five_hour": {"pct": 0.0}, "seven_day": {"pct": 10.0}},
            "2": {"five_hour": {"pct": 10.0}, "seven_day": {"pct": 100.0}},
        }
        out = self._ranked(usage, {"1": 90.0, "2": 0.5})
        assert out == [("1", "next"), ("2", "spent")]

    def test_the_active_account_stays_first_even_when_spent(self):
        usage = {n: {"seven_day": {"pct": 100.0}} for n in "12"}
        usage["2"] = {"five_hour": {"pct": 0.0}, "seven_day": {"pct": 5.0}}
        out = self._ranked(usage, {"1": 0.0, "2": 95.0}, active="1")
        assert out == [("1", "active"), ("2", "next")]

    def test_the_first_next_is_where_auto_goes(self, temp_home):
        from tests.test_autoswitch import EngineHarness, _usage
        from claude_swap.autoswitch import SwitchEvent, priority_order

        h = EngineHarness(temp_home, threshold=90.0, strategy="consume-first")
        for i in range(1, 5):
            h.seed(i, f"{chr(96 + i)}@example.com")
        h.make_live("a@example.com", 1)
        usage = {"1": _usage(100), "2": _usage(97), "3": _usage(40), "4": _usage(20)}
        from claude_swap import oauth

        headroom = {n: oauth.account_headroom(v) for n, v in usage.items()}
        shown = priority_order(
            list(usage), consume_first=True, usage=usage, headroom=headroom,
            perish={}, caps={}, priority=[], threshold=90.0, unusable=set(),
            now=h.clock.now, active="1",
        )
        h.tick_with_usage(usage)
        moved = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert str(moved.to_ref["number"]) == shown[1]


def test_list_never_shows_a_lapsed_account_as_next(temp_home):
    from unittest.mock import patch
    from tests.test_autoswitch import EngineHarness

    h = EngineHarness(temp_home)
    for i in (1, 2, 3):
        h.seed(i, f"{chr(96 + i)}@example.com")
    h.make_live("a@example.com", 1)
    info = h.switcher._build_accounts_info()
    from claude_swap.models import UsageEntry

    stale = {"five_hour": {"pct": 90.0, "resets_at": "1970-01-02T00:00:00+00:00"},
             "seven_day": {"pct": 90.0, "resets_at": "1970-01-02T00:00:00+00:00"}}
    entries = {str(i[0]): UsageEntry(last_good=stale, fetched_at=1.0, age_s=9e5) for i in info}
    with patch.object(h.switcher, "paid_now_slots", return_value={"1", "2"}):
        out = dict(h.switcher.switch_priority_ranked(info, entries, {"3": {"subscriptionStatus": "canceled"}}))
    assert out["3"] == "lapsed"
    entries["2"] = UsageEntry(last_good=None, last_error="http-403")
    with patch.object(h.switcher, "paid_now_slots", return_value={"1"}):
        out2 = dict(h.switcher.switch_priority_ranked(info, entries, {}))
    assert out2["2"] == "lapsed"
    assert out["2"] == "next" and out["1"] == "active"
