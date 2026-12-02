"""Tests for billing-date estimation and the per-slot billing cache."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest

from claude_swap import billing, oauth

# Captured at import, before conftest's autouse stub replaces it per test.
_REAL_REFRESH = billing.BillingCache.refresh


@pytest.fixture(autouse=True)
def _real_refresh(monkeypatch):
    monkeypatch.setattr(billing.BillingCache, "refresh", _REAL_REFRESH)


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


class TestNextRenewal:
    def test_same_day_next_month(self):
        anchor = _dt("2026-07-15T06:18:03")
        assert billing.next_renewal(anchor, _dt("2026-09-23T12:00:00")) == _dt(
            "2026-10-15T06:18:03"
        )

    def test_later_this_month(self):
        anchor = _dt("2026-07-15T06:18:03")
        assert billing.next_renewal(anchor, _dt("2026-09-02T00:00:00")) == _dt(
            "2026-09-15T06:18:03"
        )

    def test_before_first_renewal(self):
        anchor = _dt("2026-09-20T10:00:00")
        assert billing.next_renewal(anchor, _dt("2026-09-23T00:00:00")) == _dt(
            "2026-10-20T10:00:00"
        )

    def test_on_the_renewal_instant_moves_to_next_period(self):
        anchor = _dt("2026-07-15T06:18:03")
        assert billing.next_renewal(anchor, _dt("2026-09-15T06:18:03")) == _dt(
            "2026-10-15T06:18:03"
        )

    def test_month_end_clamps_without_drift(self):
        anchor = _dt("2026-01-31T09:00:00")
        assert billing.next_renewal(anchor, _dt("2026-02-10T00:00:00")) == _dt(
            "2026-02-28T09:00:00"
        )
        # Computed from the anchor, not chained from Feb 28.
        assert billing.next_renewal(anchor, _dt("2026-03-01T00:00:00")) == _dt(
            "2026-03-31T09:00:00"
        )

    def test_year_rollover(self):
        anchor = _dt("2025-12-05T00:00:00")
        assert billing.next_renewal(anchor, _dt("2026-12-20T00:00:00")) == _dt(
            "2027-01-05T00:00:00"
        )


PROFILE = {
    "account": {"uuid": "acc-1", "email": "a@example.com"},
    "organization": {
        "uuid": "org-1",
        "organization_type": "claude_max",
        "subscription_status": "active",
        "subscription_created_at": "2026-07-15T06:18:03.003319Z",
    },
}


class TestParseAndView:
    def test_parse_profile(self):
        assert billing.parse_profile(PROFILE) == {
            "subscriptionCreatedAt": "2026-07-15T06:18:03.003319Z",
            "subscriptionStatus": "active",
            "plan": "claude_max",
            "rateLimitTier": PROFILE["organization"].get("rate_limit_tier"),
        }

    @pytest.mark.parametrize(
        "data",
        [
            None,
            {},
            {"organization": None},
            {"organization": {"subscription_created_at": None}},
            {"organization": {"subscription_created_at": "not a date"}},
        ],
    )
    def test_parse_profile_without_anchor(self, data):
        assert billing.parse_profile(data) is None

    def test_view_active(self):
        rec = billing.parse_profile(PROFILE)
        now = _dt("2026-09-23T12:00:00").timestamp()
        view = billing.billing_view(rec, now)
        assert view["nextBillingAt"] == "2026-10-15T06:18:03.003319+00:00"
        assert view["nextBillingEstimated"] is True
        assert view["plan"] == "claude_max"

    def test_view_lapsed_has_no_next_date(self):
        rec = {**billing.parse_profile(PROFILE), "subscriptionStatus": "past_due"}
        view = billing.billing_view(rec, time.time())
        assert view["nextBillingAt"] is None
        assert billing.billing_text(view) == "subscription past due"

    def test_view_none(self):
        assert billing.billing_view(None) is None
        assert billing.billing_view({"subscriptionCreatedAt": "junk"}) is None
        assert billing.billing_text(None) is None

    def test_text_active(self):
        view = billing.billing_view(billing.parse_profile(PROFILE))
        text = billing.billing_text(view)
        assert text.startswith("renews ")
        assert " in " in text

    def test_text_carries_date_and_local_time(self):
        view = {"nextBillingAt": "2099-10-15T06:18:03+00:00"}
        local = datetime.fromisoformat(view["nextBillingAt"]).astimezone()
        expected = local.strftime(f"%b {local.day} %H:%M")
        assert billing.billing_text(view).startswith(f"renews ~{expected}")


def _creds(token="tok", expires_in_s=3600, scopes=("user:inference", "user:profile")):
    oauth_blob = {
        "accessToken": token,
        "refreshToken": "rt",
        "expiresAt": int((time.time() + expires_in_s) * 1000),
    }
    if scopes is not None:
        oauth_blob["scopes"] = list(scopes)
    return json.dumps({"claudeAiOauth": oauth_blob})


def _info(num, email="a@example.com", org="org-1", creds=None):
    return (num, email, "Org", org, False, creds if creds is not None else _creds(), "")


class _Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def no_stagger(monkeypatch):
    monkeypatch.setattr(billing, "_LAUNCH_STAGGER_S", 0)


class TestBillingCache:
    def test_refresh_fetches_and_caches(self, tmp_path, monkeypatch, no_stagger):
        calls = []
        monkeypatch.setattr(
            oauth, "request_profile_data", lambda tok: calls.append(tok) or PROFILE
        )
        clock = _Clock()
        cache = billing.BillingCache(tmp_path, clock=clock)
        cache.refresh([_info(1, creds=_creds("t1")), _info(2, email="b@x", creds=_creds("t2"))])
        assert sorted(calls) == ["t1", "t2"]
        recs = cache.records({"1": ("a@example.com", "org-1"), "2": ("b@x", "org-1")})
        assert recs["1"]["subscriptionCreatedAt"] == "2026-07-15T06:18:03.003319Z"

        # Within the TTL: no network.
        calls.clear()
        cache.refresh([_info(1, creds=_creds("t1"))])
        assert calls == []

        # After the TTL: refetched.
        clock.t += billing.SUCCESS_TTL_S + 1
        cache.refresh([_info(1, creds=_creds("t1"))])
        assert calls == ["t1"]

    def test_identity_change_hides_and_refetches(self, tmp_path, monkeypatch, no_stagger):
        calls = []
        monkeypatch.setattr(
            oauth, "request_profile_data", lambda tok: calls.append(tok) or PROFILE
        )
        cache = billing.BillingCache(tmp_path, clock=_Clock())
        cache.refresh([_info(1)])
        assert cache.records({"1": ("other@x", "org-1")})["1"] is None
        calls.clear()
        cache.refresh([_info(1, email="other@x")])
        assert calls == ["tok"]

    @pytest.mark.parametrize(
        "creds",
        [
            _creds(expires_in_s=-60),  # expired: never refreshed here
            _creds(scopes=("user:inference",)),  # setup-token
            "",  # api-key / unreadable
            json.dumps({"claudeAiOauth": {}}),
        ],
        ids=["expired", "setup-token", "no-credentials", "no-access-token"],
    )
    def test_skips_unusable_tokens(self, tmp_path, monkeypatch, creds, no_stagger):
        def boom(tok):
            raise AssertionError("should not fetch")

        monkeypatch.setattr(oauth, "request_profile_data", boom)
        cache = billing.BillingCache(tmp_path, clock=_Clock())
        cache.refresh([_info(1, creds=creds)])
        assert cache.records({"1": ("a@example.com", "org-1")})["1"] is None

    def test_failure_keeps_last_good_and_backs_off(self, tmp_path, monkeypatch, no_stagger):
        monkeypatch.setattr(oauth, "request_profile_data", lambda tok: PROFILE)
        clock = _Clock()
        cache = billing.BillingCache(tmp_path, clock=clock)
        cache.refresh([_info(1)])

        calls = []

        def fail(tok):
            calls.append(tok)
            raise OSError("network down")

        monkeypatch.setattr(oauth, "request_profile_data", fail)
        clock.t += billing.SUCCESS_TTL_S + 1
        cache.refresh([_info(1)])
        assert calls == ["tok"]
        rec = cache.records({"1": ("a@example.com", "org-1")})["1"]
        assert rec["subscriptionCreatedAt"] == "2026-07-15T06:18:03.003319Z"

        # Backed off for FAILURE_RETRY_S, not retried every pass.
        calls.clear()
        clock.t += 60
        cache.refresh([_info(1)])
        assert calls == []
        clock.t += billing.FAILURE_RETRY_S
        cache.refresh([_info(1)])
        assert calls == ["tok"]

    def test_lapsed_row_is_rechecked_soon(self, tmp_path, monkeypatch, no_stagger):
        # A canceled account can be bought again any minute; holding the row
        # for SUCCESS_TTL_S kept "subscription canceled" up for a day after.
        canceled = json.loads(json.dumps(PROFILE))
        canceled["organization"]["subscription_status"] = "canceled"
        calls = []
        monkeypatch.setattr(
            oauth, "request_profile_data", lambda tok: calls.append(tok) or canceled
        )
        clock = _Clock()
        cache = billing.BillingCache(tmp_path, clock=clock)
        cache.refresh([_info(1)])
        calls.clear()
        clock.t += billing.LAPSED_TTL_S - 1
        cache.refresh([_info(1)])
        assert calls == []
        clock.t += 2
        cache.refresh([_info(1)])
        assert calls == ["tok"]

    def test_expire_refetches_that_identity_only(self, tmp_path, monkeypatch, no_stagger):
        calls = []
        monkeypatch.setattr(
            oauth, "request_profile_data", lambda tok: calls.append(tok) or PROFILE
        )
        cache = billing.BillingCache(tmp_path, clock=_Clock())
        accounts = [_info(1, creds=_creds("t1")), _info(2, email="b@x", creds=_creds("t2"))]
        cache.refresh(accounts)
        calls.clear()
        cache.expire(("a@example.com", "org-1"))
        cache.refresh(accounts)
        assert calls == ["t1"]

    def test_expire_without_a_row_is_a_no_op(self, tmp_path):
        cache = billing.BillingCache(tmp_path, clock=_Clock())
        cache.expire(("a@example.com", "org-1"))
        assert not (tmp_path / "billing.json").exists()

    def test_confirm_tier_asks_once_then_confirms_after_a_fetch(
        self, tmp_path, monkeypatch, no_stagger
    ):
        monkeypatch.setattr(oauth, "request_profile_data", lambda tok: PROFILE)
        clock = _Clock()
        cache = billing.BillingCache(tmp_path, clock=clock)
        cache.refresh([_info(1)])
        ident = ("a@example.com", "org-1")
        clock.t += 60
        assert cache.confirm_tier(ident) is False  # profile predates the reading
        row = cache._load()["1"]
        assert row["nextCheckAt"] == 0 and row["tierCheckAskedAt"] == clock.t
        clock.t += 60
        assert cache.confirm_tier(ident) is False  # still not re-read
        assert cache._load()["1"]["tierCheckAskedAt"] == clock.t - 60
        cache.refresh([_info(1)])
        assert cache.confirm_tier(ident) is True
        assert "tierCheckAskedAt" not in cache._load()["1"]

    def test_confirm_tier_without_a_row_has_nothing_to_wait_for(self, tmp_path):
        cache = billing.BillingCache(tmp_path, clock=_Clock())
        assert cache.confirm_tier(("a@example.com", "org-1")) is True

    def test_corrupt_cache_file_is_ignored(self, tmp_path, monkeypatch, no_stagger):
        (tmp_path / "billing.json").write_text("{not json", encoding="utf-8")
        monkeypatch.setattr(oauth, "request_profile_data", lambda tok: PROFILE)
        cache = billing.BillingCache(tmp_path, clock=_Clock())
        assert cache.records({"1": ("a@example.com", "org-1")})["1"] is None
        cache.refresh([_info(1)])
        assert cache.records({"1": ("a@example.com", "org-1")})["1"] is not None


class TestExact:
    NOW = _dt("2026-10-10T12:00:00").timestamp()

    def _rec(self, **kw):
        base = {
            "source": "exact",
            "subscriptionStatus": "active",
            "subscriptionCreatedAt": "2026-07-12T14:28:34Z",
            "currentPeriodEnd": "2026-10-20T09:00:00+00:00",
            "cancelAtPeriodEnd": False,
        }
        base.update(kw)
        return base

    def test_exact_renewal_is_not_estimated(self):
        view = billing.billing_view(self._rec(), self.NOW)
        assert view["source"] == "exact"
        assert view["nextBillingAt"] == "2026-10-20T09:00:00+00:00"
        assert view["nextBillingEstimated"] is False
        assert "~" not in billing.billing_text(view)

    def test_cancelling_shows_ends(self):
        view = billing.billing_view(self._rec(cancelAtPeriodEnd=True), self.NOW)
        assert view["endsAt"] == "2026-10-20T09:00:00+00:00"
        assert view["nextBillingAt"] is None
        assert billing.billing_text(view).startswith("ends ")
        assert billing.billing_text(view).endswith("(cancelling)")
        assert billing.ends_at_ts(view) == _dt("2026-10-20T09:00:00").timestamp()

    def test_past_exact_period_falls_back_to_estimate(self):
        view = billing.billing_view(self._rec(currentPeriodEnd="2026-10-01T00:00:00+00:00"), self.NOW)
        assert view["source"] == "estimate"
        assert view["nextBillingAt"] == "2026-10-12T14:28:34+00:00"

    def test_lapsed_exact_has_no_dates(self):
        view = billing.billing_view(self._rec(subscriptionStatus="canceled", currentPeriodEnd=None), self.NOW)
        assert view["nextBillingAt"] is None and view["endsAt"] is None
        assert billing.billing_text(view) == "subscription canceled"

    def test_cancelled_mark(self):
        assert billing.is_cancelled(billing.billing_view(self._rec(cancelAtPeriodEnd=True), self.NOW))
        lapsed = self._rec(subscriptionStatus="canceled", currentPeriodEnd=None)
        assert billing.is_cancelled(billing.billing_view(lapsed, self.NOW))
        assert not billing.is_cancelled(billing.billing_view(self._rec(), self.NOW))
        past_due = self._rec(subscriptionStatus="past_due", currentPeriodEnd=None)
        assert not billing.is_cancelled(billing.billing_view(past_due, self.NOW))
        assert not billing.is_cancelled(None)

    def test_marks(self):
        ending = billing.billing_view(self._rec(cancelAtPeriodEnd=True), self.NOW)
        assert billing.account_mark(ending, self.NOW) == billing.CANCELLING_MARK
        lapsed = billing.billing_view(self._rec(subscriptionStatus="canceled", currentPeriodEnd=None), self.NOW)
        assert billing.account_mark(lapsed, self.NOW) == billing.CANCELLED_MARK
        renewing = billing.billing_view(self._rec(), self.NOW)
        end = _dt("2026-10-20T09:00:00").timestamp()
        assert billing.account_mark(renewing, end - 2 * 86400) == billing.RENEWS_SOON_MARK
        assert billing.account_mark(renewing, end - 4 * 86400) is None
        assert billing.account_mark(None) is None

    def test_recorded_cancel_on_exact_record(self):
        rec = self._rec(fetchedAt=_dt("2026-10-08T00:00:00").timestamp())
        view = billing.billing_view(rec, self.NOW, cancelled_at="2026-10-09T00:00:00+00:00")
        assert view["endsAt"] == "2026-10-20T09:00:00+00:00" and view["nextBillingAt"] is None
        assert billing.billing_text(view).endswith("(cancel recorded)")
        # A claude.ai reading after the recorded cancel wins.
        rec["fetchedAt"] = _dt("2026-10-09T01:00:00").timestamp()
        view = billing.billing_view(rec, self.NOW, cancelled_at="2026-10-09T00:00:00+00:00")
        assert view["endsAt"] is None and view["nextBillingAt"]

    def test_recorded_cancel_on_estimate(self):
        rec = {"subscriptionStatus": "active", "subscriptionCreatedAt": "2026-07-12T14:28:34Z"}
        # Cancelled Oct 9 inside the Sep 12 -> Oct 12 period: ends Oct 12.
        view = billing.billing_view(rec, self.NOW, cancelled_at="2026-10-09T00:00:00+00:00")
        assert view["endsAt"] == "2026-10-12T14:28:34+00:00"
        assert billing.account_mark(view, self.NOW) == billing.CANCELLING_MARK
        # Past that end: ended.
        later = _dt("2026-10-13T00:00:00").timestamp()
        view = billing.billing_view(rec, later, cancelled_at="2026-10-09T00:00:00+00:00")
        assert view["endsAt"] is None and view["nextBillingAt"] is None
        assert billing.account_mark(view, later) == billing.CANCELLED_MARK
        assert billing.billing_text(view) == "cancelled (recorded)"
        # A purchase after the cancel voids it.
        view = billing.billing_view(
            rec, later, period_start=("2026-10-12T20:00:00+00:00", "paid"),
            cancelled_at="2026-10-09T00:00:00+00:00",
        )
        assert view["nextBillingAt"] and not billing.is_cancelled(view)

    def test_no_plan(self):
        none = billing.billing_view(self._rec(subscriptionStatus="none", currentPeriodEnd=None), self.NOW)
        assert billing.has_no_plan(none)
        assert billing.billing_text(none) == "no paid plan"
        assert billing.account_mark(none, self.NOW) == billing.CANCELLED_MARK
        lapsed = billing.billing_view(self._rec(subscriptionStatus="canceled", currentPeriodEnd=None), self.NOW)
        assert billing.has_no_plan(lapsed)
        assert not billing.has_no_plan(billing.billing_view(self._rec(cancelAtPeriodEnd=True), self.NOW))
        assert not billing.has_no_plan(billing.billing_view(self._rec(), self.NOW))
        assert not billing.has_no_plan(None)

    def test_expired_session_note(self):
        view = billing.billing_view(self._rec(), self.NOW, session_state="expired")
        assert "billing login" in billing.billing_text(view)


class FakeSessions:
    def __init__(self, rows):
        self.rows_ = rows
        self.marks = []

    def get(self, identity):
        return self.rows_.get(identity)

    def mark(self, identity, status, now=None):
        self.marks.append((identity, status))


class TestExactRefresh:
    INFO = [(3, "a@example.com", "Org", "org-1", False, "", "")]  # no OAuth token

    def test_session_fetch_writes_exact_row(self, tmp_path, monkeypatch):
        from claude_swap import billing_session as bs

        monkeypatch.setattr(
            bs,
            "fetch_subscription_details",
            lambda key, org: {"periodEnd": "2099-01-01T00:00:00+00:00", "cancelAtPeriodEnd": True, "status": "active", "interval": "monthly", "keys": ["x"]},
        )
        sessions = FakeSessions({("a@example.com", "org-1"): {"sessionKey": "sk", "status": "ok"}})
        cache = billing.BillingCache(tmp_path, sessions=sessions)
        cache.refresh(self.INFO)
        row = cache.records({"3": ("a@example.com", "org-1")})["3"]
        assert row["source"] == "exact"
        assert row["cancelAtPeriodEnd"] is True
        assert sessions.marks == [(("a@example.com", "org-1"), "ok")]
        assert row["nextCheckAt"] - row["fetchedAt"] == billing.EXACT_TTL_S

    def test_expired_session_is_marked(self, tmp_path, monkeypatch):
        from claude_swap import billing_session as bs

        def expired(key, org):
            raise bs.SessionExpired("x")

        monkeypatch.setattr(bs, "fetch_subscription_details", expired)
        sessions = FakeSessions({("a@example.com", "org-1"): {"sessionKey": "sk", "status": "ok"}})
        cache = billing.BillingCache(tmp_path, sessions=sessions)
        cache.refresh(self.INFO)
        assert sessions.marks == [(("a@example.com", "org-1"), "expired")]
        row = cache.records({"3": ("a@example.com", "org-1")})["3"]
        assert row["nextCheckAt"] - cache.clock() <= billing.FAILURE_RETRY_S + 1

    def test_a_stale_expired_mark_is_checked_again(self, tmp_path, monkeypatch):
        # 2026-11-15: sessions that worked sat at "expired" for days, because
        # a mark was never re-tried. One marked before retries existed is due.
        from claude_swap import billing_session as bs

        monkeypatch.setattr(
            bs, "fetch_subscription_details",
            lambda key, org: {"periodEnd": None, "cancelAtPeriodEnd": None, "status": "none", "interval": None, "keys": []},
        )
        sessions = FakeSessions({("a@example.com", "org-1"): {"sessionKey": "sk", "status": "expired"}})
        billing.BillingCache(tmp_path, sessions=sessions).refresh(self.INFO, force=True)
        assert sessions.marks == [(("a@example.com", "org-1"), "ok")]

    def test_an_expired_mark_waits_for_its_retry(self, tmp_path, monkeypatch):
        from claude_swap import billing_session as bs

        calls = []
        monkeypatch.setattr(bs, "fetch_subscription_details", lambda key, org: calls.append(key))
        row = {"sessionKey": "sk", "status": "expired", "retryAt": time.time() + 3600}
        sessions = FakeSessions({("a@example.com", "org-1"): row})
        billing.BillingCache(tmp_path, sessions=sessions).refresh(self.INFO, force=True)
        assert calls == [] and sessions.marks == []


_RESETS = [
    {"id": "w", "name": "Weekly", "left": 1, "total": 1,
     "expiresAt": "2026-12-10T22:00:00+00:00", "usableNow": True},
    {"id": "f", "name": "Fable", "left": 1, "total": 1,
     "expiresAt": "2027-03-09T07:59:00+00:00", "usableNow": True},
]
_ACTIVE = {"periodEnd": "2099-01-01T00:00:00+00:00", "cancelAtPeriodEnd": False,
           "status": "active", "interval": "monthly", "keys": []}


class TestLimitResets:
    INFO = [(3, "a@example.com", "Org", "org-1", False, "", "")]
    IDENT = {"3": ("a@example.com", "org-1")}

    def _cache(self, tmp_path, monkeypatch, resets):
        from claude_swap import billing_session as bs

        monkeypatch.setattr(bs, "fetch_subscription_details", lambda key, org: dict(_ACTIVE))
        monkeypatch.setattr(bs, "fetch_reset_state", lambda key, org: (resets(key, org), []))
        sessions = FakeSessions({("a@example.com", "org-1"): {"sessionKey": "sk", "status": "ok"}})
        return billing.BillingCache(tmp_path, sessions=sessions)

    def test_refresh_stores_the_resets(self, tmp_path, monkeypatch):
        cache = self._cache(tmp_path, monkeypatch, lambda key, org: list(_RESETS))
        cache.refresh(self.INFO)
        row = cache.records(self.IDENT)["3"]
        assert row["limitResets"] == _RESETS
        assert row["source"] == "exact"

    def test_a_failed_read_keeps_the_last_one(self, tmp_path, monkeypatch):
        cache = self._cache(tmp_path, monkeypatch, lambda key, org: list(_RESETS))
        cache.refresh(self.INFO)

        def boom(key, org):
            raise OSError("blocked")

        from claude_swap import billing_session as bs

        monkeypatch.setattr(bs, "fetch_reset_state", boom)
        cache.refresh(self.INFO, force=True)
        row = cache.records(self.IDENT)["3"]
        assert row["limitResets"] == _RESETS
        assert row["source"] == "exact"  # the subscription read still counts

    def test_spent_resets_clear_the_list(self, tmp_path, monkeypatch):
        cache = self._cache(tmp_path, monkeypatch, lambda key, org: list(_RESETS))
        cache.refresh(self.INFO)
        from claude_swap import billing_session as bs

        monkeypatch.setattr(bs, "fetch_reset_state", lambda key, org: ([], []))
        cache.refresh(self.INFO, force=True)
        assert cache.records(self.IDENT)["3"]["limitResets"] == []

    def test_refresh_remembers_spent_resets(self, tmp_path, monkeypatch):
        from claude_swap import billing_session as bs
        from claude_swap.weekly_anchor import WeeklyAnchorStore

        monkeypatch.setattr(bs, "fetch_subscription_details", lambda key, org: dict(_ACTIVE))
        spent = [{"id": "w", "name": "Weekly", "used": 1, "total": 1, "expiresAt": "2099-12-10T22:00:00+00:00"}]
        monkeypatch.setattr(bs, "fetch_reset_state", lambda key, org: (list(_RESETS[1:]), spent))
        sessions = FakeSessions({("a@example.com", "org-1"): {"sessionKey": "sk", "status": "ok"}})
        anchors = WeeklyAnchorStore(tmp_path)
        cache = billing.BillingCache(tmp_path, sessions=sessions, anchors=anchors)
        cache.refresh(self.INFO)
        [r] = anchors.get(("a@example.com", "org-1"))["resetsUsed"]
        assert (r["id"], r["used"]) == ("w", 1) and r["seenAt"] and "usedAt" not in r
        assert billing.resets_used_text(anchors.get(("a@example.com", "org-1"))).startswith("7d used by ")

    def test_refresh_keeps_the_last_paid_reading_after_lapse(self, tmp_path, monkeypatch):
        from claude_swap import billing_session as bs
        from claude_swap.weekly_anchor import WeeklyAnchorStore

        fable = [{"id": "f", "name": "Fable", "left": 3, "total": 3,
                  "expiresAt": "2099-03-09T07:59:00+00:00", "usableNow": True}]
        details = {"value": dict(_ACTIVE)}
        listed = {"value": fable}
        monkeypatch.setattr(bs, "fetch_subscription_details", lambda key, org: dict(details["value"]))
        monkeypatch.setattr(bs, "fetch_reset_state", lambda key, org: (list(listed["value"]), []))
        sessions = FakeSessions({("a@example.com", "org-1"): {"sessionKey": "sk", "status": "ok"}})
        anchors = WeeklyAnchorStore(tmp_path)
        clock = {"t": 1_800_000_000.0}
        cache = billing.BillingCache(tmp_path, sessions=sessions, anchors=anchors, clock=lambda: clock["t"])
        cache.refresh(self.INFO)
        ident = ("a@example.com", "org-1")
        assert anchors.get(ident)["resetsHeld"]["resets"][0]["left"] == 3
        # The plan lapses: claude.ai stops listing resets; the paid reading stays.
        details["value"] = {"periodEnd": "2020-01-01T00:00:00+00:00", "cancelAtPeriodEnd": True,
                            "status": "canceled", "interval": "monthly", "keys": []}
        listed["value"] = []
        clock["t"] += 10 * 86400
        cache.refresh(self.INFO, force=True)
        held, seen = billing.held_resets(anchors.get(ident))
        assert [(r["name"], r["left"]) for r in held] == [("Fable", 3)] and seen
        assert billing.held_resets_text(anchors.get(ident)).startswith("Fable ×3 until ")

    def test_paid_reading_with_none_left_clears_the_held_ones(self, tmp_path):
        from claude_swap.weekly_anchor import WeeklyAnchorStore

        anchors = WeeklyAnchorStore(tmp_path)
        ident = ("a@example.com", "org-1")
        anchors.note_resets_held(ident, [{"id": "f", "name": "Fable", "left": 1,
                                          "expiresAt": "2099-03-09T07:59:00+00:00"}])
        anchors.note_resets_held(ident, [])
        assert billing.held_resets(anchors.get(ident))[0] == []
        assert billing.held_resets_text(anchors.get(ident)) is None

    def test_held_resets_merge_keeps_the_latest_reading(self):
        from claude_swap.weekly_anchor import _merge_row

        old = {"email": "x", "tiers": {}, "resetsHeld": {"seenAt": "2026-11-20T00:00:00+00:00", "resets": [{"id": "a"}]}}
        new = {"email": "x", "tiers": {}, "resetsHeld": {"seenAt": "2026-11-27T00:00:00+00:00", "resets": []}}
        assert _merge_row(old, new)["resetsHeld"]["resets"] == []
        assert _merge_row(new, old)["resetsHeld"]["resets"] == []

    def test_view_drops_expired_resets(self):
        record = {"source": "exact", "currentPeriodEnd": "2099-01-01T00:00:00+00:00",
                  "subscriptionStatus": "active", "limitResets": _RESETS}
        now = _dt("2026-12-20T00:00:00").timestamp()  # weekly reset expired Dec 10
        view = billing.billing_view(record, now=now)
        assert [r["name"] for r in view["limitResets"]] == ["Fable"]
        later = _dt("2027-04-01T00:00:00").timestamp()
        assert "limitResets" not in billing.billing_view(record, now=later)

    def test_text(self, monkeypatch):
        monkeypatch.setenv("TZ", "UTC")
        if hasattr(time, "tzset"):
            time.tzset()
        now = _dt("2026-11-26T12:00:00").timestamp()
        view = {"limitResets": [
            dict(_RESETS[0], left=2),
            dict(_RESETS[1], usableNow=False),
        ]}
        text = billing.limit_resets_text(view, now=now)
        assert text.startswith("7d ×2 until Dec 10 ")
        assert " · Fable ×1 until Mar 9 2027 " in text and text.endswith("(not usable yet)")
        tenure = {"limitResets": [dict(_RESETS[1], id=i) for i in ("a", "b", "c")]}
        assert billing.limit_resets_text(tenure, now=now).startswith("Fable ×3 until Mar 9 2027 ")
        mixed = {"limitResets": [_RESETS[1], dict(_RESETS[1], id="b", usableNow=False)]}
        assert billing.limit_resets_text(mixed, now=now).endswith("(1 not usable yet)")
        assert billing.limit_resets_text({}, now=now) is None
        assert billing.limit_resets_text(None) is None


def _profile(tier, plan="claude_max", status="active", created="2026-07-15T06:18:03Z"):
    org = {
        "uuid": "org-1",
        "organization_type": plan,
        "subscription_status": status,
        "subscription_created_at": created,
        "rate_limit_tier": tier,
    }
    return {"account": {"uuid": "acc-1"}, "organization": org}


class TestCheckTiers:
    def test_reports_the_live_tier_and_the_change(self, tmp_path, monkeypatch, no_stagger):
        live = {"t1": _profile("default_claude_max_5x"), "t2": _profile("default_claude_max_5x")}
        monkeypatch.setattr(oauth, "request_profile_data", lambda tok: live[tok])
        cache = billing.BillingCache(tmp_path, clock=_Clock())
        accounts = [_info(1, creds=_creds("t1")), _info(2, email="b@x", creds=_creds("t2"))]
        cache.refresh(accounts)

        live["t2"] = _profile("default_claude_max_20x")  # upgraded on claude.ai
        out = cache.check_tiers(accounts)
        assert out["1"] == {"tier": "default_claude_max_5x", "previousTier": "default_claude_max_5x",
                            "plan": "claude_max", "status": "active", "error": None}
        assert out["2"]["tier"] == "default_claude_max_20x"
        assert out["2"]["previousTier"] == "default_claude_max_5x"
        rows = cache._load()
        assert rows["2"]["rateLimitTier"] == "default_claude_max_20x"
        assert rows["2"]["nextCheckAt"] == 0  # dates re-read on the next listing
        assert rows["1"]["nextCheckAt"] > 0

    def test_a_never_subscribed_account_still_reports_its_tier(
        self, tmp_path, monkeypatch, no_stagger
    ):
        free = _profile("default_claude_ai", plan="claude_free", status=None, created=None)
        monkeypatch.setattr(oauth, "request_profile_data", lambda tok: free)
        cache = billing.BillingCache(tmp_path, clock=_Clock())
        out = cache.check_tiers([_info(1)])
        assert out["1"]["tier"] == "default_claude_ai" and out["1"]["previousTier"] is None

    def test_unusable_token_and_fetch_failure_are_reported(
        self, tmp_path, monkeypatch, no_stagger
    ):
        def fail(tok):
            raise OSError("down")

        monkeypatch.setattr(oauth, "request_profile_data", fail)
        cache = billing.BillingCache(tmp_path, clock=_Clock())
        out = cache.check_tiers([_info(1), _info(2, email="b@x", creds=_creds(expires_in_s=-60))])
        assert out["1"]["error"].startswith("profile fetch failed")
        assert out["2"]["error"] == "no usable token"
        assert out["1"]["tier"] is None


class TestRefreshTierChange:
    def test_refresh_logs_a_tier_change(self, tmp_path, monkeypatch, no_stagger, caplog):
        live = {"p": _profile("default_claude_max_5x")}
        monkeypatch.setattr(oauth, "request_profile_data", lambda tok: live["p"])
        cache = billing.BillingCache(tmp_path, clock=_Clock())
        cache.refresh([_info(1)])
        live["p"] = _profile("default_claude_max_20x")
        with caplog.at_level("INFO", logger="claude-swap"):
            cache.refresh([_info(1)], force=True)
        assert "5x -> 20x" in caplog.text


class TestLapseVerdictFlip:
    """2026-10-27: a re-subscribed account kept showing "subscription
    canceled". The flip itself must be one INFO line, both ways."""

    def _cache_with(self, tmp_path, **row):
        cache = billing.BillingCache(tmp_path, clock=_Clock())
        cache._save({"1": {"email": "a@example.com", "organizationUuid": "org-1",
                           "nextCheckAt": 9e12, **row}})
        return cache

    def test_check_tiers_logs_a_revival(self, tmp_path, monkeypatch, no_stagger, caplog):
        monkeypatch.setattr(oauth, "request_profile_data", lambda tok: _profile("default_claude_max_5x"))
        cache = self._cache_with(tmp_path, subscriptionStatus="canceled",
                                 rateLimitTier="default_claude_ai")
        with caplog.at_level("INFO", logger="claude-swap"):
            cache.check_tiers([_info(1)])
        assert "Account 1 (a@example.com) is subscribed again: 5x" in caplog.text
        assert not billing.looks_lapsed(cache._load()["1"])

    def test_check_tiers_logs_a_lapse(self, tmp_path, monkeypatch, no_stagger, caplog):
        monkeypatch.setattr(
            oauth, "request_profile_data",
            lambda tok: _profile("default_claude_max_5x", status="canceled"),
        )
        cache = self._cache_with(tmp_path, subscriptionStatus="active",
                                 rateLimitTier="default_claude_max_5x")
        with caplog.at_level("INFO", logger="claude-swap"):
            cache.check_tiers([_info(1)])
        assert "Account 1 (a@example.com) subscription lapsed: canceled" in caplog.text

    def test_refresh_logs_a_revival(self, tmp_path, monkeypatch, no_stagger, caplog):
        monkeypatch.setattr(oauth, "request_profile_data", lambda tok: _profile("default_claude_max_20x"))
        cache = self._cache_with(tmp_path, subscriptionStatus="canceled",
                                 rateLimitTier="default_claude_max_20x")
        with caplog.at_level("INFO", logger="claude-swap"):
            cache.refresh([_info(1)], force=True)
        assert caplog.text.count("is subscribed again: 20x") == 1

    def test_no_flip_no_line(self, tmp_path, monkeypatch, no_stagger, caplog):
        monkeypatch.setattr(
            oauth, "request_profile_data",
            lambda tok: _profile("default_claude_max_5x", status="canceled"),
        )
        cache = self._cache_with(tmp_path, subscriptionStatus="canceled",
                                 rateLimitTier="default_claude_max_5x")
        with caplog.at_level("INFO", logger="claude-swap"):
            cache.check_tiers([_info(1)])
        assert "subscribed again" not in caplog.text and "lapsed" not in caplog.text


class TestResubscribedHook:
    """2026-11-30: super@ was paid again at 07:41 but auto ranked it last at
    07:52 (usage still backed off from the lapse). The flip must tell the
    owner of the usage backoff, once, after the rows are saved."""

    def _cache(self, tmp_path, hook, **row):
        cache = billing.BillingCache(tmp_path, clock=_Clock(), on_resubscribed=hook)
        cache._save({"1": {"email": "a@example.com", "organizationUuid": "org-1",
                           "nextCheckAt": 9e12, **row}})
        return cache

    def test_check_tiers_calls_hook_on_revival(self, tmp_path, monkeypatch, no_stagger):
        monkeypatch.setattr(oauth, "request_profile_data", lambda tok: _profile("default_claude_max_5x"))
        seen = []
        cache = self._cache(tmp_path, lambda *a: seen.append(a),
                            subscriptionStatus="canceled", rateLimitTier="default_claude_ai")
        cache.check_tiers([_info(1)])
        assert seen == [("1", "a@example.com", "org-1")]

    def test_refresh_calls_hook_on_revival(self, tmp_path, monkeypatch, no_stagger):
        monkeypatch.setattr(oauth, "request_profile_data", lambda tok: _profile("default_claude_max_20x"))
        seen = []
        cache = self._cache(tmp_path, lambda *a: seen.append(a),
                            subscriptionStatus="canceled", rateLimitTier="default_claude_max_20x")
        cache.refresh([_info(1)], force=True)
        assert seen == [("1", "a@example.com", "org-1")]

    def test_no_hook_without_a_revival(self, tmp_path, monkeypatch, no_stagger):
        monkeypatch.setattr(
            oauth, "request_profile_data",
            lambda tok: _profile("default_claude_max_5x", status="canceled"),
        )
        seen = []
        cache = self._cache(tmp_path, lambda *a: seen.append(a),
                            subscriptionStatus="active", rateLimitTier="default_claude_max_5x")
        cache.check_tiers([_info(1)])
        assert seen == []

    def test_a_failing_hook_never_breaks_the_read(self, tmp_path, monkeypatch, no_stagger):
        monkeypatch.setattr(oauth, "request_profile_data", lambda tok: _profile("default_claude_max_5x"))

        def boom(*_a):
            raise RuntimeError("hook")

        cache = self._cache(tmp_path, boom, subscriptionStatus="canceled",
                            rateLimitTier="default_claude_ai")
        cache.check_tiers([_info(1)])
        assert not billing.looks_lapsed(cache._load()["1"])

class TestClaimPlanChecks:
    """Which lapsed rows are due a cheap profile re-read, claimed across
    processes through the cache row itself (``planCheckedAt``)."""

    IDS = {"1": ("a@example.com", "org-1"), "2": ("b@x", "org-1")}

    def _cache(self, tmp_path, clock, status1="canceled", status2="active"):
        cache = billing.BillingCache(tmp_path, clock=clock)
        cache._save({
            "1": {"email": "a@example.com", "organizationUuid": "org-1",
                  "subscriptionStatus": status1, "fetchedAt": clock.t - 3600},
            "2": {"email": "b@x", "organizationUuid": "org-1",
                  "subscriptionStatus": status2, "fetchedAt": clock.t - 3600},
        })
        return cache

    def test_only_lapsed_rows_are_claimed_and_then_held_off(self, tmp_path):
        clock = _Clock()
        cache = self._cache(tmp_path, clock)
        assert cache.claim_plan_checks(self.IDS, min_age=60) == ["1"]
        # Claimed: a second surface asking right after gets nothing.
        assert cache.claim_plan_checks(self.IDS, min_age=60) == []
        clock.t += 61
        assert cache.claim_plan_checks(self.IDS, min_age=60) == ["1"]

    def test_every_row_is_claimed_when_not_only_lapsed(self, tmp_path):
        clock = _Clock()
        cache = self._cache(tmp_path, clock)
        assert cache.claim_plan_checks(self.IDS, min_age=60, lapsed_only=False) == ["1", "2"]
        assert cache.claim_plan_checks(self.IDS, min_age=60, lapsed_only=False) == []

    def test_a_recent_fetch_counts_as_a_check(self, tmp_path):
        clock = _Clock()
        cache = self._cache(tmp_path, clock)
        rows = cache._load()
        rows["1"]["fetchedAt"] = clock.t - 10
        cache._save(rows)
        assert cache.claim_plan_checks(self.IDS, min_age=60) == []

    def test_a_changed_identity_is_not_claimed(self, tmp_path):
        cache = self._cache(tmp_path, _Clock())
        assert cache.claim_plan_checks({"1": ("other@x", "org-1")}, min_age=60) == []

    def test_stagger_spreads_slots_but_stays_bounded(self, tmp_path):
        clock = _Clock()
        cache = self._cache(tmp_path, clock, status2="canceled")
        rows = cache._load()
        for row in rows.values():
            row["fetchedAt"] = clock.t
        cache._save(rows)
        clock.t += billing.LAPSED_RECHECK_S - 1
        assert cache.claim_plan_checks(
            self.IDS, min_age=billing.LAPSED_RECHECK_S, stagger=True
        ) == []
        clock.t += 1 + billing.LAPSED_STAGGER_S
        claimed = cache.claim_plan_checks(
            self.IDS, min_age=billing.LAPSED_RECHECK_S, stagger=True
        )
        assert sorted(claimed) == ["1", "2"]


class TestConfirmedEnd:
    """Auto drains a cancelled account only on a confirmed, current reading
    (owner rule 2026-11-01): claude.ai said plan_ending_at, recently."""

    NOW = _dt("2026-10-15T00:00:00").timestamp()

    def _rec(self, **kw):
        base = {
            "source": "exact",
            "subscriptionStatus": "active",
            "currentPeriodEnd": "2026-10-20T09:00:00+00:00",
            "cancelAtPeriodEnd": True,
            "fetchedAt": self.NOW - 600,
        }
        base.update(kw)
        return base

    def test_a_fresh_confirmed_cancellation_ends_at_the_period_end(self):
        assert billing.confirmed_end_ts(self._rec(), self.NOW) == _dt("2026-10-20T09:00:00").timestamp()

    def test_a_stale_reading_is_not_confirmation(self):
        stale = self._rec(fetchedAt=self.NOW - billing.CONFIRM_FRESH_S - 1)
        assert billing.confirmed_end_ts(stale, self.NOW) is None

    @pytest.mark.parametrize(
        "kw",
        [
            {"cancelAtPeriodEnd": False},
            {"source": "estimate"},
            {"currentPeriodEnd": "2026-10-01T00:00:00+00:00"},
            {"fetchedAt": None},
        ],
    )
    def test_anything_less_is_not_confirmation(self, kw):
        assert billing.confirmed_end_ts(self._rec(**kw), self.NOW) is None

    def test_none_is_none(self):
        assert billing.confirmed_end_ts(None, self.NOW) is None


class TestCancelLog:
    INFO = [(3, "a@example.com", "Org", "org-1", False, "", "")]

    def _refresh(self, tmp_path, monkeypatch, cache, cancelling):
        from claude_swap import billing_session as bs

        monkeypatch.setattr(
            bs,
            "fetch_subscription_details",
            lambda key, org: {
                "periodEnd": "2099-01-01T12:00:00+00:00",
                "cancelAtPeriodEnd": cancelling,
                "status": "active", "interval": "monthly", "keys": [],
            },
        )
        cache.refresh(self.INFO, force=True)

    def test_confirmation_and_undo_are_logged_once(self, tmp_path, monkeypatch, caplog):
        sessions = FakeSessions({("a@example.com", "org-1"): {"sessionKey": "sk", "status": "ok"}})
        cache = billing.BillingCache(tmp_path, sessions=sessions)
        caplog.set_level("INFO", logger="claude-swap")
        self._refresh(tmp_path, monkeypatch, cache, False)
        self._refresh(tmp_path, monkeypatch, cache, True)
        self._refresh(tmp_path, monkeypatch, cache, True)
        self._refresh(tmp_path, monkeypatch, cache, False)
        lines = [r.getMessage() for r in caplog.records if "📅" in r.getMessage()]
        assert len(lines) == 2
        # Stored in UTC, logged in local time.
        local = datetime.fromisoformat("2099-01-01T12:00:00+00:00").astimezone()
        assert "cancellation confirmed" in lines[0]
        assert f"plan ends {local:%a %b} {local.day} {local:%H:%M};" in lines[0]
        assert "no longer cancelling" in lines[1]


class TestResetsInListing:
    def test_list_tree_shows_resets_before_weekly_and_bills(self):
        import re
        import time as _time

        from claude_swap.switcher import _usage_entry_lines
        from claude_swap.usage_store import UsageEntry

        entry = UsageEntry(
            last_good={"seven_day": {"pct": 100.0}}, fetched_at=_time.time(), age_s=0.0
        )
        lines = _usage_entry_lines(entry, "renews Dec 25", "Wed 16:00", "2 available: Weekly")
        plain = [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in lines]
        labels = [line.split()[1] for line in plain[1:]]
        assert labels == ["Resets:", "Weekly:", "Bills:"]
        assert plain[-1].startswith("└")


class TestNoPlanListing:
    def test_list_tree_hides_usage_when_the_plan_is_over(self):
        import re
        import time as _time

        from claude_swap.billing import NO_PLAN_USAGE_NOTE
        from claude_swap.switcher import _usage_entry_lines
        from claude_swap.usage_store import UsageEntry

        entry = UsageEntry(
            last_good={"seven_day": {"pct": 12.0}}, fetched_at=_time.time(), age_s=0.0
        )
        lines = _usage_entry_lines(entry, "subscription canceled", "Wed 16:00", None, True)
        plain = [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in lines]
        assert plain[0] == NO_PLAN_USAGE_NOTE
        assert not any("12%" in line for line in plain)
        assert [line.split()[1] for line in plain[1:]] == ["Weekly:", "Bills:"]


def test_inferred_held_resets_say_so():
    row = {"resetsHeld": {"seenAt": "2026-11-25T23:00:00+00:00", "source": "usage-history",
                          "resets": [{"id": "full-reset-2611", "name": "Weekly", "left": 1,
                                      "expiresAt": "2099-12-10T22:00:00+00:00"}]}}
    text = billing.held_resets_text(row)
    assert text.startswith("7d ×1 until ") and "inferred: unused per aswap's usage history until the plan ended Nov 25" in text


class TestResetsOverview:
    """One view of every account's 7d and Fable resets, lapsed ones included."""

    NOW = 1_800_000_000.0

    def _held(self, **kw):
        return {"resetsHeld": {"seenAt": "2026-11-30T12:00:00+00:00", "resets": [
            {"id": "w", "name": "Weekly", "left": 1, "expiresAt": "2099-12-10T22:00:00+00:00"},
            {"id": "f", "name": "Fable", "left": 1, "expiresAt": "2099-03-09T07:59:00+00:00"}]}, **kw}

    def test_lapsed_account_shows_held_counts_for_both_kinds(self):
        ov = billing.resets_overview(None, self._held(), None, self.NOW)
        assert ov["state"] == "held" and ov["kinds"]["7d"][0] == 1 and ov["kinds"]["Fable"][0] == 1
        text = "\n".join(billing.resets_overview_lines(ov, self.NOW))
        assert "7d:" in text and "Fable:" in text and "held: last seen Nov 30 while paid" in text

    def test_never_read_account_is_unknown_not_blank(self):
        ov = billing.resets_overview(None, {}, None, self.NOW)
        lines = billing.resets_overview_lines(ov, self.NOW)
        assert [line.split(":")[0] for line in lines] == ["7d", "Fable"]
        assert all("unknown" in line for line in lines)

    def test_spent_reset_shows_its_detected_time_and_none_left(self):
        row = self._held(resetsUsed=[{
            "id": "w", "name": "Weekly", "used": 1, "expiresAt": "2099-12-10T22:00:00+00:00",
            "usedAt": "2026-12-01T00:30:23+00:00", "via": "detected", "seenAt": "2026-12-01T00:30:25+00:00"}])
        row["resetsHeld"]["resets"] = row["resetsHeld"]["resets"][1:]  # only Fable left
        lines = billing.resets_overview_lines(billing.resets_overview(None, row, None, self.NOW), self.NOW)
        seven = next(line for line in lines if line.startswith("7d:"))
        assert "none left" in seven and "used " in seven and "(detected)" in seven and "by " not in seven
        assert next(line for line in lines if line.startswith("Fable:")).count("used") == 0

    def test_a_spend_without_a_time_says_by_day(self):
        row = {"resetsUsed": [{"id": "w", "name": "Weekly", "used": 1, "expiresAt": "2099-12-10T22:00:00+00:00",
                               "seenAt": "2026-11-30T12:00:00+00:00"}]}
        ov = billing.resets_overview(None, row, None, self.NOW)
        assert ov["used"]["7d"][0].startswith("by Nov 30")
