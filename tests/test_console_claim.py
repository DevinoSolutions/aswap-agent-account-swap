"""aswap console: linking through the Billing page, ``--org auto`` and ``claim-due``.

No real key or session is used anywhere here: every secret is a made-up
string, and the tests check that none of them reaches the terminal.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from claude_swap import billing_session as bs
from claude_swap import console as cs

CHAT_ORG = "chat-org-1"
API_ORG = "api-org-1"
FAKE_KEY = "sk-fake-not-a-real-key-TAIL"
FAKE_KEY_2 = "sk-fake-not-a-real-key-NEXT"
FAKE_ADMIN = "fake-admin-bearer"
FP8 = cs.key_fingerprint(FAKE_KEY)
# What the proxy's key store answers: "auto" stands for the fp8 of the key it was sent.
PROXY_OK = {"created": True, "fp8": "auto", "usable": True, "why": "", "source": "store"}
REAL_WIDGET, REAL_MAIL, REAL_RESOLVE = cs.send_widget_notice, cs.send_mail_notice, cs.resolve_widget_notice
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)

LINKED = {
    "status": "linked",
    "link": {"console_org": {"id": API_ORG, "name": "Own Org"}, "linked_at": "2026-12-07T18:00:00Z"},
    "monthly_credit_usd": "200.00", "next_grant_at": "2027-01-06T17:40:00Z",
}
PENDING = {"status": "ineligible", "reason": "tenure_pending", "eligible_from": "2026-12-07T17:40:57Z"}
NO_PLAN = {"status": "ineligible", "reason": "plan_not_eligible"}
ELIGIBLE = {
    "status": "eligible",
    "candidates": [{"id": API_ORG, "name": "Own Org", "reason": None}],
    "terms": {"version": "2026-10-01"},
}
OWN_ORGS = [{"uuid": API_ORG, "name": "Own Org", "capabilities": ["api", "api_individual"]}]
ATTESTATION_400 = json.dumps({"type": "error", "error": {
    "type": "invalid_request_error", "details": {"error_code": "missing_client_attestation"}}})


def _serve(monkeypatch, routes: dict, seen: list):
    """Fake ``_http_get``: the first route whose text is in the URL answers (status, body)."""

    def fake(url, headers, timeout, body=None):
        seen.append({"url": url, "headers": headers, "body": json.loads(body) if body else None})
        for part, answer in routes.items():
            if part in url:
                status, payload = answer() if callable(answer) else answer
                return status, payload if isinstance(payload, str) else json.dumps(payload)
        return 404, "{}"

    monkeypatch.setattr(bs, "_http_get", fake)


def _sw(tmp_path, accounts=(("7", "a@x.com", CHAT_ORG),)):
    sessions = bs.SessionStore(tmp_path)
    for _num, email, org in accounts:
        sessions.put((email, org), "web-sk")
    by_num = {num: (num, email, org) for num, email, org in accounts}
    return SimpleNamespace(backup_dir=tmp_path, _sessions=sessions,
                           resolve_account=lambda a: by_num[str(a)])


NOTICES: list = []  # every notice a test's run sent: (channel, kind, reason or subject, line)
MAIL = {"answer": "sent", "widget": "sent"}


@pytest.fixture(autouse=True)
def _no_real_notices(monkeypatch):
    """No test reaches the magent widget or the proxy: both senders are recorded fakes."""
    NOTICES.clear()
    MAIL.update(answer="sent", widget="sent")

    def widget(kind, reason, details):
        NOTICES.append(("widget", kind, reason, details))
        if MAIL["widget"] == "sent" and MAIL.get("ids", True):
            if MAIL["ids"] == "by reason":  # as the widget does: one open item per reason
                return f"sent {MAIL.setdefault('open', {}).setdefault(reason, 'wid-%d' % len(_sent('widget')))}"
            return f"sent wid-{len(_sent('widget'))}"
        return MAIL["widget"]

    def mail(subject, body, kind):
        NOTICES.append(("mail", kind, subject, body))
        return MAIL["answer"]

    def resolve(item_id):
        NOTICES.append(("resolve", item_id, "", ""))
        return MAIL.get("resolve", "sent")

    MAIL.pop("resolve", None)
    MAIL["ids"] = True
    MAIL.pop("open", None)
    monkeypatch.setattr(cs, "resolve_widget_notice", resolve)
    monkeypatch.setattr(cs, "send_widget_notice", widget)
    monkeypatch.setattr(cs, "send_mail_notice", mail)
    # A fixed clock and plan read: no test depends on the day it runs or reaches claude.ai.
    monkeypatch.setattr(cs, "_now", lambda: NOW)
    monkeypatch.setattr(bs, "fetch_organizations",
                        lambda key: [{"uuid": f"chat-{i}", "rate_limit_tier": "default_claude_max_20x"}
                                     for i in range(1, 9)])


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(cs.time, "sleep", lambda s: None)


class TestOrgAuto:
    def test_the_one_linkable_org_of_the_own_console_login_is_picked(self):
        pick = cs.pick_auto_org(ELIGIBLE["candidates"], OWN_ORGS)
        assert pick["id"] == API_ORG

    def test_an_org_of_another_console_login_is_never_picked(self):
        cands = [{"id": "other-org", "name": "Someone's Org", "reason": None}]
        with pytest.raises(cs.ConsoleError, match=r"no linkable org.*other-org Someone's Org \(not in this email"):
            cs.pick_auto_org(cands, OWN_ORGS)

    def test_a_candidate_that_cannot_be_linked_does_not_count(self):
        cands = [{"id": API_ORG, "name": "Own Org", "reason": "console_org_already_linked"}]
        with pytest.raises(cs.ConsoleError, match="no linkable org.*console_org_already_linked"):
            cs.pick_auto_org(cands, OWN_ORGS)

    def test_two_own_orgs_narrow_to_the_individual_one(self):
        cands = [{"id": API_ORG, "name": "Own Org", "reason": None},
                 {"id": "team-org", "name": "Team", "reason": None}]
        own = OWN_ORGS + [{"uuid": "team-org", "name": "Team", "capabilities": ["api"]}]
        assert cs.pick_auto_org(cands, own)["id"] == API_ORG

    def test_two_own_orgs_that_cannot_be_told_apart_are_refused_and_listed(self):
        cands = [{"id": "o1", "name": "One", "reason": None}, {"id": "o2", "name": "Two", "reason": None}]
        own = [{"uuid": "o1", "capabilities": ["api"]}, {"uuid": "o2", "capabilities": ["api"]}]
        with pytest.raises(cs.ConsoleError, match="2 linkable orgs.*o1 One.*o2 Two"):
            cs.pick_auto_org(cands, own)

    def test_no_candidates_at_all_says_none(self):
        with pytest.raises(cs.ConsoleError, match="candidates: none"):
            cs.pick_auto_org((), OWN_ORGS)

    def test_link_credit_org_auto_reads_the_own_console_login(self, tmp_path, monkeypatch, capsys):
        seen: list = []
        _serve(monkeypatch, {"include_candidates=true": (200, ELIGIBLE)}, seen)
        asked: list = []

        def console_orgs(root, email, *, auto_login, **kw):
            asked.append(auto_login)
            return "console-sk", OWN_ORGS

        monkeypatch.setattr(cs, "_console_orgs", console_orgs)
        cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org="auto", yes=False))
        assert asked == [False], "a dry run never signs in to the Console"
        out = capsys.readouterr().out
        assert f'"console_org_id": "{API_ORG}"' in out and "Own Org" in out
        assert all(s["body"] is None for s in seen), "a dry run never posts"

    def test_link_credit_org_auto_without_a_console_login_says_so(self, tmp_path, monkeypatch):
        _serve(monkeypatch, {"include_candidates=true": (200, ELIGIBLE)}, [])
        with pytest.raises(cs.ConsoleError, match="needs a@x.com's Console login: no session"):
            cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org="auto", yes=True, no_login=True))

    def test_the_excluded_account_is_never_linked(self, tmp_path, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {"include_candidates=true": (200, ELIGIBLE)}, seen)
        sw = _sw(tmp_path, accounts=(("14", "cvp@x.com", CHAT_ORG),))
        with pytest.raises(cs.ConsoleError, match="never linked"):
            cs._link_credit(sw, SimpleNamespace(account="14", org=API_ORG, yes=True))
        assert seen == []


class TestBrowserFallback:
    """The direct POST goes first; only the missing browser check opens the Billing page."""

    def _run(self, tmp_path, monkeypatch, post_answer, after_states, browser=None):
        seen: list = []
        states = iter(after_states)
        _serve(monkeypatch, {
            "include_candidates=true": (200, ELIGIBLE),
            "include_candidates=false": lambda: (200, next(states)),
            "/api/quirky-lollipop/link?": post_answer,
        }, seen)
        opened: list = []

        def fake_browser(root, email, key, chat_org, console_org_id, org_name, **kw):
            opened.append((email, chat_org, console_org_id, org_name))
            if browser:
                browser()
            return None

        monkeypatch.setattr(cs, "link_in_browser", fake_browser)
        return seen, opened

    def test_missing_attestation_drives_the_billing_page_and_confirms(self, tmp_path, monkeypatch, capsys):
        seen, opened = self._run(tmp_path, monkeypatch, (400, ATTESTATION_400), [ELIGIBLE, LINKED])
        cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))
        assert opened == [("a@x.com", CHAT_ORG, API_ORG, "Own Org")]
        out = capsys.readouterr().out
        assert "browser check" in out and "linked: linked to Own Org" in out
        assert "web-sk" not in out
        reads = [s for s in seen if "include_candidates=false" in s["url"]]
        assert len(reads) == 2, "claude.ai's state is re-read until it says linked"

    def test_a_direct_link_that_works_never_opens_the_browser(self, tmp_path, monkeypatch):
        _seen, opened = self._run(tmp_path, monkeypatch, (200, {"state": LINKED}), [LINKED])
        cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))
        assert opened == []

    @pytest.mark.parametrize("answer", [
        (400, json.dumps({"error": {"details": {"error_code": "console_org_already_linked"}}})),
        (500, "{}"),
        (429, "{}"),
    ])
    def test_any_other_refusal_is_an_answer_not_a_reason_to_open_the_browser(
            self, tmp_path, monkeypatch, answer):
        _seen, opened = self._run(tmp_path, monkeypatch, answer, [ELIGIBLE])
        with pytest.raises(cs.ConsoleError, match="refused"):
            cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))
        assert opened == []

    def test_a_link_claude_ai_does_not_confirm_is_a_failure(self, tmp_path, monkeypatch):
        self._run(tmp_path, monkeypatch, (400, ATTESTATION_400), [ELIGIBLE] * cs._CONFIRM_TRIES)
        with pytest.raises(cs.ConsoleError, match="still says: eligible"):
            cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))

    def test_a_page_that_failed_after_sending_still_counts_when_claude_ai_says_linked(
            self, tmp_path, monkeypatch):
        def lost():
            raise cs.ConsoleError("claude.ai did not answer the link within 120s")

        self._run(tmp_path, monkeypatch, (400, ATTESTATION_400), [LINKED], browser=lost)
        cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))

    def test_a_page_refusal_is_reported_as_is(self, tmp_path, monkeypatch):
        def refused():
            raise cs.LinkRefused("claude.ai refused the link (400, missing_client_attestation)")

        seen, _ = self._run(tmp_path, monkeypatch, (400, ATTESTATION_400), [ELIGIBLE], browser=refused)
        with pytest.raises(cs.ConsoleError, match=r"refused the link \(400, missing_client_attestation\)"):
            cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))
        assert len([s for s in seen if "include_candidates=false" in s["url"]]) == 1

    def test_linked_to_another_org_than_asked_is_an_error(self, tmp_path, monkeypatch):
        other = dict(LINKED, link={"console_org": {"id": "other", "name": "Other"}, "linked_at": "x"})
        self._run(tmp_path, monkeypatch, (200, {}), [other])
        with pytest.raises(cs.ConsoleError, match="linked to Other"):
            cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))

    def test_only_the_attestation_refusal_asks_for_the_browser(self):
        assert cs.needs_browser_check(bs.BillingSessionError("claude.ai HTTP 400 (missing_client_attestation)"))
        assert cs.needs_browser_check(bs.BillingSessionError("claude.ai HTTP 400 (invalid_client_attestation)"))
        assert not cs.needs_browser_check(bs.BillingSessionError("claude.ai HTTP 400 (chat_org_already_linked)"))
        assert not cs.needs_browser_check(bs.SessionBlocked("claude.ai refused (429); retry later"))


class TestLinkGuard:
    """The Billing page's own request is read before it leaves the browser."""

    URL = f"https://claude.ai/api/quirky-lollipop/link?organization_uuid={CHAT_ORG}"

    def _body(self, org=API_ORG):
        return json.dumps({"console_org_id": org, "terms_version": "2026-10-01", "client_attestation": "tok"})

    def test_the_asked_link_passes(self):
        assert cs.link_guard("POST", self.URL, self._body(), CHAT_ORG, API_ORG) is None

    def test_another_console_org_is_stopped(self):
        assert "another organization" in cs.link_guard("POST", self.URL, self._body("other"), CHAT_ORG, API_ORG)

    def test_another_plan_is_stopped(self):
        url = self.URL.replace(CHAT_ORG, "chat-org-2")
        assert "another plan" in cs.link_guard("POST", url, self._body(), CHAT_ORG, API_ORG)

    @pytest.mark.parametrize("body", [None, "", "not json", "[]"])
    def test_an_unreadable_request_is_stopped(self, body):
        assert cs.link_guard("POST", self.URL, body, CHAT_ORG, API_ORG)

    def test_only_the_link_request_is_held(self):
        assert cs._is_link_request(self.URL)
        assert not cs._is_link_request(self.URL.replace("/link?", "/link-state?"))
        assert not cs._is_link_request("https://claude.ai/api/billing/x/consumer_pricing")

    def test_a_held_body_is_read_inline_or_from_its_entries(self):
        import base64

        assert cs._posted_body(SimpleNamespace(post_data='{"a": 1}')) == '{"a": 1}'
        entry = SimpleNamespace(bytes_=base64.b64encode(b'{"a": 2}').decode())
        assert cs._posted_body(SimpleNamespace(post_data=None, post_data_entries=[entry])) == '{"a": 2}'
        assert cs._posted_body(SimpleNamespace(post_data=None, post_data_entries=None)) is None


class TestPushProxy:
    ARGS = dict(label="cool", org=API_ORG, expires_at="2027-01-06T17:40:00Z", grant_usd=200.0)
    OK = {"created": True, "fp8": FP8, "usable": True, "why": ""}

    def test_no_admin_key_is_pending_and_sends_nothing(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {}, seen)
        for name in cs._ADMIN_KEY_ENVS:
            monkeypatch.delenv(name, raising=False)
        assert cs.push_paid_key(FAKE_KEY, **self.ARGS)[0] == "pending"
        assert seen == []

    def test_the_body_and_bearer_the_route_expects(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {"/api/admin/paid-keys": (201, self.OK)}, seen)
        monkeypatch.delenv("ORF_ADMIN_KEY", raising=False)
        monkeypatch.setenv("PROD_ADMIN_API_KEY", FAKE_ADMIN)
        got = cs.push_paid_key(FAKE_KEY, **self.ARGS, credit_usd=187.5)
        assert (got.result, got.usable) == ("pushed", True)
        (sent,) = seen
        assert sent["url"] == "https://proxyai.devino.ca/api/admin/paid-keys"
        assert sent["headers"]["Authorization"] == f"Bearer {FAKE_ADMIN}"
        assert sent["headers"]["x-api-key"] == FAKE_ADMIN
        assert sent["body"] == {"key": FAKE_KEY, "label": "cool", "org": API_ORG, "by": "aswap claim-due",
                                "expires_at": "2027-01-06T17:40:00Z", "expires_is_credit_end": True,
                                "grant_usd": 200.0, "credit_usd": 187.5}

    def test_an_unknown_end_date_is_not_vouched_for(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {"/api/admin/paid-keys": (201, self.OK)}, seen)
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        cs.push_paid_key(FAKE_KEY, **{**self.ARGS, "expires_at": None})
        assert "expires_is_credit_end" not in seen[0]["body"]

    @pytest.mark.parametrize("theirs, code, result, words", [
        ({"expires_at": "2027-01-11T08:22:00+00:00"}, 200, "pushed", "end date corrected from 2027-01-11"),
        ({"expires_at": None}, 200, "pushed", "end date corrected from none"),
        # Not corrected is never "pushed": a later run must try again, or a person look.
        ({"expires_at": "2027-01-11T08:22:00+00:00"}, 0, "retry", "WRONG END DATE: 2027-01-11"),
        ({"expires_at": "2027-01-11T08:22:00+00:00"}, 503, "retry", "WRONG END DATE: 2027-01-11"),
        ({"expires_at": "2027-01-11T08:22:00+00:00"}, 409, "failed", "WRONG END DATE: 2027-01-11"),
        ({"expires_at": "2027-01-06T17:40:09+00:00"}, None, "pushed", None),   # the same date
        ({}, None, "pushed", None)])   # an older proxy does not say
    def test_a_key_it_had_with_another_end_date_is_corrected_or_said(
            self, monkeypatch, theirs, code, result, words):
        _serve(monkeypatch, {"/api/admin/paid-keys": (200, {**self.OK, "created": False, **theirs})}, [])
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        sent = []
        monkeypatch.setattr(cs, "_proxy_set_end_date", lambda *a: (sent.append(a), code)[-1])
        got = cs.push_paid_key(FAKE_KEY, **self.ARGS)
        assert got.result == result
        assert sent == ([(FP8, "2027-01-06T17:40:00Z")] if words else [])
        assert words in got.why if words else "date" not in got.why.lower()

    def test_credit_usd_is_left_out_when_unknown_and_never_above_the_grant(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {"/api/admin/paid-keys": (200, self.OK)}, seen)
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        cs.push_paid_key(FAKE_KEY, **self.ARGS)
        cs.push_paid_key(FAKE_KEY, **self.ARGS, credit_usd=999.0)
        assert "credit_usd" not in seen[0]["body"] and seen[1]["body"]["credit_usd"] == 200.0

    def test_label_and_org_are_sent_in_the_shape_the_route_takes(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {"/api/admin/paid-keys": (200, self.OK)}, seen)
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        cs.push_paid_key(FAKE_KEY, **{**self.ARGS, "label": "first.last+x", "org": "amin\u2019s Individual Org"})
        body = seen[0]["body"]
        assert body["label"] == "first.last-x" and body["org"] == "amin-s-Individual-Org"
        assert cs.proxy_name("x" * 60) == "x" * 40 and cs.proxy_name("  ") == "unnamed"
        uuid = "0f0e0d0c-1111-2222-3333-444455556666"
        assert cs.proxy_name(uuid) == uuid

    def test_an_answer_that_does_not_name_this_key_is_not_a_push(self, monkeypatch):
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        for answer in ({"ok": True}, {"fp8": "00000000"}, "not json"):
            _serve(monkeypatch, {"/api/admin/paid-keys": (200, answer)}, [])
            assert cs.push_paid_key(FAKE_KEY, **self.ARGS).result == "retry"

    def test_a_stored_key_the_proxy_cannot_use_says_why(self, monkeypatch):
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        _serve(monkeypatch, {"/api/admin/paid-keys": (200, {**self.OK, "created": False, "usable": False,
                                                            "why": "out of credit"})}, [])
        got = cs.push_paid_key(FAKE_KEY, **self.ARGS)
        assert (got.result, got.usable, got.usable_why) == ("pushed", False, "out of credit")

    def test_a_refusal_says_what_the_proxy_said_without_any_key(self, monkeypatch):
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        said = f"Anthropic refused the key {FAKE_KEY} \x1b[31m<b>"
        _serve(monkeypatch, {"/api/admin/paid-keys": (422, {"error": said})}, [])
        got = cs.push_paid_key(FAKE_KEY, **self.ARGS)
        assert got.result == "failed" and "Anthropic refused the key" in got.why
        assert FAKE_KEY not in got.why and "\x1b" not in got.why and "<" not in got.why

    def test_orf_admin_key_wins_over_the_prod_name(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {"/api/admin/paid-keys": (200, self.OK)}, seen)
        monkeypatch.setenv("ORF_ADMIN_KEY", "first")
        monkeypatch.setenv("PROD_ADMIN_API_KEY", "second")
        cs.push_paid_key(FAKE_KEY, **self.ARGS)
        assert seen[0]["headers"]["Authorization"] == "Bearer first"

    def test_404_is_a_route_not_deployed_yet(self, monkeypatch):
        _serve(monkeypatch, {"/api/admin/paid-keys": (404, "<html>not found</html>")}, [])
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        result, why = cs.push_paid_key(FAKE_KEY, **self.ARGS)[:2]
        assert result == "pending" and "404" in why

    @pytest.mark.parametrize(("status", "body"), [(401, '{"error": {"code": "bad_admin_key"}}'), (500, "boom")])
    def test_other_errors_fail_or_wait_without_echoing_anything(self, monkeypatch, status, body):
        _serve(monkeypatch, {"/api/admin/paid-keys": (status, body)}, [])
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        result, why = cs.push_paid_key(FAKE_KEY, **self.ARGS)[:2]
        # A refusal is a failure; a proxy that could not tell (5xx) is tried again by the next run.
        assert result == ("retry" if status >= 500 else "failed") and str(status) in why
        assert FAKE_KEY not in why and FAKE_ADMIN not in why and "boom" not in why

    def test_a_plain_http_override_off_this_machine_is_refused(self, monkeypatch):
        from claude_swap import endpoints

        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        monkeypatch.setenv(cs.PROXY_BASE_ENV, "http://example.com")
        with pytest.raises(endpoints.EndpointOverrideError):
            cs.push_paid_key(FAKE_KEY, **self.ARGS)


GRANT = cs.CreditGrant(name="API credit (Ultra)", remaining_usd=200.0, granted_usd=200.0,
                       expires_at="2027-01-06T17:40:00Z", granted_at="2026-12-07T18:00:05Z", kind="promo")


class _World:
    """A fake claude.ai + Console + DPAPI + proxy for ``claim-due``."""

    def __init__(self, tmp_path, monkeypatch, states: dict, *, grants=(GRANT,), keys=(),
                 proxy=(201, PROXY_OK), console_session=True):
        self.tmp = tmp_path
        self.states = dict(states)  # email -> link-state payload
        self.accounts = [(str(i + 1), email, f"chat-{i + 1}") for i, email in enumerate(states)]
        self.linked: list = []
        self.created: list = []
        self.pushed: list = []
        self.logins: list = []
        self.dpapi: dict = {}
        self.grants = tuple(grants)
        self.keys = list(keys)
        self.proxy = proxy
        self.next_key = FAKE_KEY
        self.sw = _sw(tmp_path, accounts=self.accounts)
        by_org = {org: email for _n, email, org in self.accounts}
        dpapi_dir = tmp_path / "secrets"
        dpapi_dir.mkdir()
        monkeypatch.setattr(cs, "_DPAPI_DIR", dpapi_dir)
        monkeypatch.setattr(cs, "_dpapi_supported", lambda: True)
        monkeypatch.setattr(cs, "_accounts", lambda sw, wanted: list(self.accounts))
        monkeypatch.setattr(cs, "LOGIN_PACE_S", 0)
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        if console_session:
            for _n, email, _o in self.accounts:
                cs.session_store(tmp_path).put((email, ""), "console-sk")

        def fetch_credit_link(key, org, *, candidates=False):
            return cs.parse_credit_link(self.states[by_org[org]])

        def console_orgs(root, email, *, auto_login, chrome=None, out=print):
            if not bs.session_usable(cs.session_store(root).get((email, ""))):
                if not auto_login:
                    return None, f"no session (aswap login {email} -c)"
                self.logins.append(email)
                cs.session_store(root).put((email, ""), "console-sk")
            return "console-sk", OWN_ORGS

        def send_link(sw, num, email, org, key, state, pick, *, chrome=None, out=print):
            self.linked.append((email, pick["id"]))
            self.states[email] = LINKED
            return cs.parse_credit_link(LINKED)

        def read_org(ckey, org):
            return cs.ConsoleOrg(uuid=org["uuid"], name=org["name"], balance_usd=200.0, grants=self.grants,
                                 offers=(), payment_methods=0, auto_reload=None, keys=tuple(self.keys))

        def create_key(root, email, ckey, org_uuid, name, *, other_orgs=None, chrome=None):
            self.created.append((email, org_uuid, name))
            self.keys.append(cs.ApiKey(id="apikey_new", name=name, last4=self.next_key[-4:], created_at=None,
                                       status="active", workspace_id="default"))
            return {"id": "apikey_new", "raw_key": self.next_key}

        def dpapi_encrypt_key(raw, name):
            self.dpapi[name] = raw
            (dpapi_dir / f"{name}.dpapi").write_bytes(b"ciphertext")
            return dpapi_dir / f"{name}.dpapi"

        def http(url, headers, timeout, body=None):
            sent = json.loads(body)
            self.pushed.append(sent)
            status, payload = self.proxy
            if isinstance(payload, dict) and payload.get("fp8") == "auto":
                payload = {**payload, "fp8": cs.key_fingerprint(sent["key"])}
            return status, payload if isinstance(payload, str) else json.dumps(payload)

        monkeypatch.setattr(cs, "fetch_credit_link", fetch_credit_link)
        monkeypatch.setattr(cs, "_console_orgs", console_orgs)
        monkeypatch.setattr(cs, "send_link", send_link)
        monkeypatch.setattr(cs, "read_org", read_org)
        monkeypatch.setattr(cs, "create_key", create_key)
        monkeypatch.setattr(cs, "dpapi_encrypt_key", dpapi_encrypt_key)
        monkeypatch.setattr(cs, "dpapi_decrypt_key", lambda name: self.dpapi[name])
        monkeypatch.setattr(bs, "_http_get", http)
        monkeypatch.setattr(cs, "_verify_key_works", lambda _key: (True, "HTTP 200"))

    def run(self, **kw):
        base = dict(accounts=[], yes=True, dpapi=True, push_proxy=True, no_login=False, chrome=None)
        base.update(kw)
        cs._claim_due(self.sw, SimpleNamespace(**base))

    def claims(self) -> dict:
        return cs._claims_load(self.tmp)


class TestClaimDue:
    STATES = {"cool@x.com": ELIGIBLE, "wait@x.com": PENDING, "done@x.com": LINKED, "free@x.com": NO_PLAN}

    def test_only_the_eligible_account_is_claimed_and_each_gets_one_line(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, self.STATES)
        w.run()
        assert w.linked == [("cool@x.com", API_ORG)]
        assert w.created == [("cool@x.com", API_ORG, "orf-cool")]
        assert w.pushed == [{"key": FAKE_KEY, "label": "cool", "org": API_ORG, "by": "aswap claim-due",
                             "expires_at": "2027-01-06T17:40:00Z", "expires_is_credit_end": True,
                             "grant_usd": 200.0, "credit_usd": 200.0}]
        out = capsys.readouterr().out
        lines = {line.split(":")[0].strip(): line for line in out.splitlines() if line.strip().startswith("#")}
        assert len(lines) == 4
        assert "LINKED to Own Org" in lines["#1 cool@x.com"] and "proxy: pushed" in lines["#1 cool@x.com"]
        assert "skipped: not eligible (tenure_pending) until 2026-12-07 17:40Z" in lines["#2 wait@x.com"]
        assert "skipped: already linked to Own Org" in lines["#3 done@x.com"]
        assert "skipped: not eligible (plan_not_eligible)" in lines["#4 free@x.com"]

    def test_the_key_is_never_printed_only_its_tail_and_hash(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.run()
        printed = capsys.readouterr()
        text = printed.out + printed.err
        assert FAKE_KEY not in text and FAKE_ADMIN not in text
        assert f"…{FAKE_KEY[-4:]}" in text and cs.key_fingerprint(FAKE_KEY) in text
        saved = json.dumps(w.claims())
        assert FAKE_KEY not in saved and "console-sk" not in saved and "web-sk" not in saved

    def test_without_yes_nothing_is_linked_created_or_sent(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, self.STATES)
        w.run(yes=False)
        assert (w.linked, w.created, w.pushed, w.logins) == ([], [], [], [])
        assert w.claims() == {}
        out = capsys.readouterr().out
        assert "dry run" in out
        assert f"would link Own Org ({API_ORG}), create key orf-cool (dpapi), push it to the proxy" in out

    def test_a_dry_run_never_signs_in_to_the_console(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, console_session=False)
        w.run(yes=False)
        assert w.logins == [] and "would sign in to the Console" in capsys.readouterr().out

    def test_an_eligible_account_without_a_console_session_signs_in_first(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, console_session=False)
        w.run()
        assert w.logins == ["cool@x.com"] and w.linked == [("cool@x.com", API_ORG)]

    def test_a_second_run_does_nothing_more(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.run()
        w.run()
        assert (len(w.linked), len(w.created), len(w.pushed)) == (1, 1, 1)
        assert "skipped: already linked to Own Org" in capsys.readouterr().out.splitlines()[-1]

    def test_a_404_from_the_proxy_keeps_the_key_and_says_the_prod_step_is_pending(
            self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, proxy=(404, "not found"))
        w.run()  # must not exit non-zero: nothing is wrong with the key
        out = capsys.readouterr().out
        assert "proxy: PENDING" in out and "404" in out and "stays in dpapi" in out
        claim = w.claims()["cool@x.com"]
        assert claim["keySha8"] == cs.key_fingerprint(FAKE_KEY) and not claim.get("pushed")
        assert (tmp_path / "secrets" / "anthropic-credit-cool.dpapi").exists()

    def test_a_later_run_sends_the_pending_key_without_making_another(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, proxy=(404, "not found"))
        w.run()
        w.proxy = (200, PROXY_OK)
        w.run()
        assert (len(w.linked), len(w.created), len(w.pushed)) == (1, 1, 2)
        assert w.claims()["cool@x.com"]["pushed"] is True
        last = [ln for ln in capsys.readouterr().out.splitlines() if ln.lstrip().startswith("#")][-1]
        assert "proxy: pushed" in last

    def test_a_refused_push_fails_the_run_but_keeps_the_key_for_the_next(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE},
                   proxy=(422, {"error": "Anthropic refused the key"}))
        with pytest.raises(SystemExit):
            w.run()
        assert "FAILED: proxy: push failed, proxy HTTP 422: Anthropic refused the key" in capsys.readouterr().err
        assert w.claims()["cool@x.com"]["keySha8"] and not w.claims()["cool@x.com"].get("pushed")

    def test_a_proxy_that_could_not_tell_is_waited_for_not_failed(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, proxy=(503, {"error": "store trouble"}))
        w.run()  # exit 0: the next run sends it
        out = capsys.readouterr().out
        assert "waiting: created key orf-cool" in out and "proxy: push not done, proxy HTTP 503" in out
        w.proxy = (200, PROXY_OK)
        w.run()
        assert len(w.created) == 1 and w.claims()["cool@x.com"]["pushed"] is True

    def test_a_credit_not_granted_yet_waits_for_a_later_run(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, grants=())
        w.run()
        assert w.created == [] and "credit not granted yet" in capsys.readouterr().out
        w.grants = (GRANT,)
        w.run()
        assert w.created == [("cool@x.com", API_ORG, "orf-cool")] and len(w.pushed) == 1

    def test_a_credit_linked_by_hand_is_left_alone(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"done@x.com": LINKED})
        w.run()
        assert (w.linked, w.created, w.pushed) == ([], [], [])

    def test_a_key_whose_secret_was_lost_is_not_made_twice(self, tmp_path, monkeypatch, capsys):
        lost = cs.ApiKey(id="apikey_old", name="orf-cool", last4="zzzz", created_at=None, status="active",
                         workspace_id="default")
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, keys=[lost])
        with pytest.raises(SystemExit):
            w.run()
        assert w.created == [] and "revoke-key 1 apikey_old" in capsys.readouterr().err

    def test_a_key_saved_but_not_noted_is_adopted(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.keys.append(cs.ApiKey(id="apikey_new", name="orf-cool", last4=FAKE_KEY[-4:], created_at=None,
                                status="active", workspace_id="default"))
        w.dpapi["anthropic-credit-cool"] = FAKE_KEY
        (tmp_path / "secrets" / "anthropic-credit-cool.dpapi").write_bytes(b"ciphertext")
        w.run()
        assert w.created == [] and len(w.pushed) == 1
        assert w.claims()["cool@x.com"]["keySha8"] == cs.key_fingerprint(FAKE_KEY)

    def test_without_dpapi_it_links_and_makes_no_key(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.run(dpapi=False, push_proxy=False)
        assert w.linked and not w.created and "no key made (pass --dpapi)" in capsys.readouterr().out

    def test_an_org_that_is_not_the_accounts_own_is_refused_and_listed(self, tmp_path, monkeypatch, capsys):
        foreign = dict(ELIGIBLE, candidates=[{"id": "other-org", "name": "Someone's Org", "reason": None}])
        w = _World(tmp_path, monkeypatch, {"cool@x.com": foreign, "next@x.com": ELIGIBLE})
        with pytest.raises(SystemExit):
            w.run()
        err = capsys.readouterr().err
        assert "FAILED: --org auto found no linkable org" in err and "other-org Someone's Org" in err
        assert w.linked == [("next@x.com", API_ORG)], "one account's failure does not stop the others"

    def test_the_excluded_account_is_skipped_even_when_named(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cvp@x.com": ELIGIBLE})
        w.accounts[:] = [("14", "cvp@x.com", "chat-1")]
        w.run(accounts=["14"])
        assert (w.linked, w.created, w.pushed) == ([], [], [])
        assert "#14 cvp@x.com: skipped: never touched" in capsys.readouterr().out

    def test_the_batch_never_lists_the_excluded_account(self):
        info = [(n, f"{n}@x.com", "", f"org-{n}", None, None, None) for n in (13, 14, 15)]
        sw = SimpleNamespace(_build_accounts_info=lambda: info)
        assert [n for n, _e, _o in cs._accounts(sw, [])] == ["13", "15"]

    def test_a_human_check_stops_later_console_sign_ins(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"a@x.com": ELIGIBLE, "b@x.com": ELIGIBLE}, console_session=False)

        def walled(root, email, *, auto_login, chrome=None, out=print):
            if not auto_login:
                return None, "no session"
            w.logins.append(email)
            raise bs.LoginWall(bs.WALL_CAPTCHA, "claude.ai is asking for a human check (captcha)")

        monkeypatch.setattr(cs, "_console_orgs", walled)
        with pytest.raises(SystemExit):
            w.run()
        assert w.logins == ["a@x.com"]
        assert "Console sign-ins are stopped for this run" in capsys.readouterr().err

    def test_dpapi_off_windows_is_refused_before_anything_is_linked(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        monkeypatch.setattr(cs, "_dpapi_supported", lambda: False)
        with pytest.raises(cs.ConsoleError, match="only available on Windows"):
            w.run()
        assert w.linked == []


class TestParser:
    def test_push_proxy_needs_dpapi(self, capsys):
        with pytest.raises(SystemExit):
            cs.console_command(["claim-due", "--yes", "--push-proxy"])
        assert "--push-proxy needs --dpapi" in capsys.readouterr().err

    def test_link_credit_needs_an_org_unless_it_only_reads_the_page(self, tmp_path, monkeypatch, capsys):
        seen: list = []
        _serve(monkeypatch, {"include_candidates=true": (200, LINKED)}, seen)
        monkeypatch.setattr(cs, "_switcher", lambda debug: _sw(tmp_path))
        read = {"text": "API credits\nOwn Org\nLinked Nov 27, 2026\nLinked", "buttons": [], "links": []}
        monkeypatch.setattr(cs, "read_billing_page", lambda root, email, key, org, chrome=None: read)
        cs.console_command(["link-credit", "7", "--page-check"])
        out = capsys.readouterr().out
        assert "API credits / Own Org / Linked Nov 27, 2026 / Linked" in out and "nothing was pressed" in out
        with pytest.raises(SystemExit):
            cs.console_command(["link-credit", "7"])
        assert "--org is required" in capsys.readouterr().err
        assert all(s["body"] is None for s in seen)


PROD_ROW = {"label": "cool", "fp8": cs.key_fingerprint(FAKE_KEY), "org": "Own Org", "credit_left_usd": 181.8,
            "expires_at": "2027-01-06T17:40:00Z", "usable": True, "why": "ok"}


def _org(name="Own Org", last4=FAKE_KEY[-4:], key_name="orf-cool"):
    key = cs.ApiKey(id="apikey_1", name=key_name, last4=last4, created_at=None, status="active",
                    workspace_id="default")
    return cs.ConsoleOrg(uuid=API_ORG, name=name, balance_usd=200.0, grants=(GRANT,), offers=(),
                         payment_methods=0, auto_reload=None, keys=(key,))


class TestOnProd:
    """``console credit``: is the org's key live on the AI proxy."""

    PRINTS = [(cs.key_fingerprint(FAKE_KEY), FAKE_KEY[-4:])]

    def test_a_key_matched_by_its_hash_is_live(self):
        row = dict(PROD_ROW, org="renamed", label="other")
        assert cs.prod_state(_org(), "cool@x.com", [row], self.PRINTS) == f"on prod: {PROD_ROW['fp8']} live"

    def test_an_unusable_key_says_why(self):
        row = dict(PROD_ROW, usable=False, why="credit exhausted")
        assert cs.prod_state(_org(), "cool@x.com", [row], self.PRINTS) == "on prod: off (credit exhausted)"

    def test_the_reason_is_never_free_markup(self):
        row = dict(PROD_ROW, usable=False, why="<b>x</b>\x1b[31m" + "y" * 200)
        text = cs.prod_state(_org(), "cool@x.com", [row], self.PRINTS)
        assert "<" not in text and "\x1b" not in text and len(text) < 110

    @pytest.mark.parametrize("row", [
        dict(PROD_ROW, fp8="00000000", label="x"),           # same org name
        dict(PROD_ROW, fp8="00000000", org="x"),             # label = the email's user
        dict(PROD_ROW, fp8="00000000", org="x", label="orf-cool"),  # label = the key's name
    ])
    def test_without_a_local_key_the_names_match(self, row):
        assert cs.prod_state(_org(), "cool@x.com", [row], []) == "on prod: 00000000 live"

    def test_a_key_the_proxy_does_not_hold(self):
        row = dict(PROD_ROW, fp8="00000000", org="x", label="y")
        assert cs.prod_state(_org(), "cool@x.com", [row], self.PRINTS) == "not on prod"
        assert cs.prod_state(_org(), "cool@x.com", [], self.PRINTS) == "not on prod"

    def test_a_local_key_of_another_org_is_not_this_orgs(self):
        row = dict(PROD_ROW, org="x", label="y")
        assert cs.prod_state(_org(last4="zzzz", key_name="k"), "cool@x.com", [row], self.PRINTS) == "not on prod"

    def test_an_unread_proxy_is_unknown(self):
        assert cs.prod_state(_org(), "cool@x.com", None, self.PRINTS) == "prod unknown"

    def test_the_status_route_is_read_with_the_admin_bearer(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {"/api/admin/paid-fallback/status": (200, {"paid_keys": {"keys": [PROD_ROW, "x"]}})}, seen)
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        assert cs.fetch_prod_paid_keys() == [PROD_ROW]
        assert seen[0]["url"] == "https://proxyai.devino.ca/api/admin/paid-fallback/status"
        assert seen[0]["headers"]["Authorization"] == f"Bearer {FAKE_ADMIN}" and seen[0]["body"] is None

    @pytest.mark.parametrize("answer", [(404, "{}"), (401, "{}"), (200, "<html>"), (200, {"paid_keys": None})])
    def test_any_unreadable_answer_is_unknown(self, monkeypatch, answer):
        _serve(monkeypatch, {"/api/admin/paid-fallback/status": answer}, [])
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        assert cs.fetch_prod_paid_keys() is None

    def test_no_admin_key_is_unknown_and_asks_nothing(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {}, seen)
        for name in cs._ADMIN_KEY_ENVS:
            monkeypatch.delenv(name, raising=False)
        assert cs.fetch_prod_paid_keys() is None and seen == []

    def test_local_keys_are_only_hashed_and_other_secrets_skipped(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cs, "_DPAPI_DIR", tmp_path)
        monkeypatch.setattr(cs, "_dpapi_supported", lambda: True)
        stored = {"anthropic-credit-cool": "sk-ant-fake-TAIL", "orf-api-env-backup": "A=1\nB=2",
                  "orf-broken": None, "google-login": "sk-ant-never-read"}
        for name in stored:
            (tmp_path / f"{name}.dpapi").write_bytes(b"x")
        read: list = []

        def decrypt(name):
            read.append(name)
            if stored[name] is None:
                raise cs.ConsoleError("cannot read")
            return stored[name]

        monkeypatch.setattr(cs, "dpapi_decrypt_key", decrypt)
        assert cs.local_key_prints() == [(cs.key_fingerprint("sk-ant-fake-TAIL"), "TAIL")]
        assert "google-login" not in read

    def _dashboard(self, tmp_path, monkeypatch, capsys, prod, **args):
        acct = cs.AccountConsole(number="1", email="cool@x.com", plan="Ultra", console="ok", orgs=[_org()])
        skipped = cs.AccountConsole(number="14", email="cvp@x.com", console="ok", orgs=[_org()])
        monkeypatch.setattr(cs, "_read_account", lambda sw, num, email, org, **kw: acct if num == "1" else skipped)
        info = [(1, "cool@x.com", "", "chat-1", None, None, None), (14, "cvp@x.com", "", "chat-14", None, None, None)]
        sw = SimpleNamespace(backup_dir=tmp_path, _build_accounts_info=lambda: info)
        monkeypatch.setattr(cs, "fetch_prod_paid_keys", lambda: prod)
        monkeypatch.setattr(cs, "local_key_prints", lambda: self.PRINTS)
        base = dict(accounts=[], json=False, no_login=True, chrome=None)
        base.update(args)
        cs._credit_dashboard(sw, SimpleNamespace(**base))
        return capsys.readouterr()

    def test_the_dashboard_shows_the_column_and_never_the_excluded_account(self, tmp_path, monkeypatch, capsys):
        printed = self._dashboard(tmp_path, monkeypatch, capsys, [PROD_ROW])
        assert f"on prod: {PROD_ROW['fp8']} live" in printed.out
        assert "cvp@x.com" not in printed.out + printed.err and "#14" not in printed.out
        assert FAKE_KEY not in printed.out + printed.err

    def test_an_unread_proxy_still_prints_the_rest(self, tmp_path, monkeypatch, capsys):
        printed = self._dashboard(tmp_path, monkeypatch, capsys, None)
        assert "prod unknown" in printed.out + printed.err
        assert "API credit (Ultra)" in printed.out and "Total: $200.00" in printed.out

    def test_json_carries_it_per_org(self, tmp_path, monkeypatch, capsys):
        printed = self._dashboard(tmp_path, monkeypatch, capsys, [], json=True)
        assert json.loads(printed.out)["accounts"][0]["orgs"][0]["on_prod"] == "not on prod"


class TestReviewFindings:
    """Each pins one finding of the independent review of the claim-due change (2026-12-02)."""

    def test_a_link_that_went_through_but_was_never_noted_is_finished_by_the_next_run(
            self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})

        def dies_after_linking(sw, num, email, org, key, state, pick, **kw):
            w.states[email] = LINKED
            raise RuntimeError("browser went away")

        monkeypatch.setattr(cs, "send_link", dies_after_linking)
        with pytest.raises(SystemExit):
            w.run()
        assert "FAILED: unexpected RuntimeError" in capsys.readouterr().err
        assert w.claims()["cool@x.com"]["intendedOrgId"] == API_ORG
        w.run()
        out = capsys.readouterr().out
        assert "linked to Own Org earlier" in out and "proxy: pushed" in out
        assert w.created == [("cool@x.com", API_ORG, "orf-cool")] and len(w.pushed) == 1
        assert w.claims()["cool@x.com"]["consoleOrgId"] == API_ORG

    def test_a_credit_linked_to_another_org_than_intended_is_a_failure(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": LINKED})
        cs._claims_save(tmp_path, {"cool@x.com": {"number": "1", "intendedOrgId": "some-other-org"}})
        with pytest.raises(SystemExit):
            w.run()
        err = capsys.readouterr().err
        assert f"FAILED: the credit is linked to Own Org ({API_ORG}), not the org" in err
        assert "some-other-org" in err
        assert (w.created, w.pushed) == ([], [])

    def test_one_accounts_surprise_does_not_cost_the_others_their_claim(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"a@x.com": ELIGIBLE, "b@x.com": ELIGIBLE})
        real = cs._pick_link_org

        def flaky(sw, email, state, wanted, **kw):
            if email == "a@x.com":
                raise KeyError("sk-should-never-be-echoed")
            return real(sw, email, state, wanted, **kw)

        monkeypatch.setattr(cs, "_pick_link_org", flaky)
        with pytest.raises(SystemExit):
            w.run()
        printed = capsys.readouterr()
        assert w.linked == [("b@x.com", API_ORG)]
        assert "unexpected KeyError" in printed.err and "sk-should-never" not in printed.out + printed.err

    def test_a_browser_error_after_the_click_is_settled_by_claude_ais_state(self, tmp_path, monkeypatch):
        seen: list = []
        states = iter([LINKED])
        _serve(monkeypatch, {
            "include_candidates=true": (200, ELIGIBLE),
            "include_candidates=false": lambda: (200, next(states)),
            "/api/quirky-lollipop/link?": (400, ATTESTATION_400),
        }, seen)

        def crashed(*a, **kw):
            raise RuntimeError("websocket closed")

        monkeypatch.setattr(cs, "link_in_browser", crashed)
        cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))

    def test_a_browser_error_with_no_link_names_only_its_type(self, tmp_path, monkeypatch):
        _serve(monkeypatch, {
            "include_candidates=true": (200, ELIGIBLE),
            "include_candidates=false": (200, ELIGIBLE),
            "/api/quirky-lollipop/link?": (400, ATTESTATION_400),
        }, [])

        def crashed(*a, **kw):
            raise RuntimeError("detail that is not shown")

        monkeypatch.setattr(cs, "link_in_browser", crashed)
        with pytest.raises(cs.ConsoleError, match=r"could not be driven \(RuntimeError\)"):
            cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))

    def test_a_key_put_in_the_wrong_org_is_never_pushed(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        monkeypatch.setattr(cs, "create_key", lambda *a, **k: {"id": "apikey_x", "raw_key": FAKE_KEY,
                                                                "wrongOrg": True})
        with pytest.raises(SystemExit):
            w.run()
        assert not w.claims()["cool@x.com"].get("keySha8")
        with pytest.raises(SystemExit):
            w.run()
        assert w.pushed == [] and "apikey_x in another org" in capsys.readouterr().err

    def test_a_replaced_key_is_pushed_again(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.run()
        claims = w.claims()
        claims["cool@x.com"]["keySha8"] = "0badc0de"  # as after a revoke and a new key
        assert not cs._claim_pushed(claims["cool@x.com"])
        assert cs._claim_pushed(w.claims()["cool@x.com"])

    def test_a_409_counts_only_when_the_proxy_lists_this_key(self, monkeypatch):
        _serve(monkeypatch, {"/api/admin/paid-keys": (409, "{}")}, [])
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        monkeypatch.setattr(cs, "fetch_prod_paid_keys", lambda: [{"fp8": "00000000"}])
        assert cs.push_paid_key(FAKE_KEY, **TestPushProxy.ARGS)[0] == "failed"
        monkeypatch.setattr(cs, "fetch_prod_paid_keys", lambda: [{"fp8": cs.key_fingerprint(FAKE_KEY)}])
        assert cs.push_paid_key(FAKE_KEY, **TestPushProxy.ARGS)[0] == "pushed"

    def test_two_runs_at_once_are_refused(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        with cs._claim_lock(tmp_path):
            with pytest.raises(cs.ConsoleError, match="another aswap console claim-due is running"):
                w.run()
            w.run(yes=False)  # a dry run reads only
        assert w.linked == []
        w.run()
        assert w.linked == [("cool@x.com", API_ORG)] and not (tmp_path / cs._CLAIM_LOCK).exists()

    def test_a_lock_left_by_a_killed_run_expires(self, tmp_path, monkeypatch):
        import os

        lock = tmp_path / cs._CLAIM_LOCK
        lock.write_text("999999")
        old = lock.stat().st_mtime - cs._CLAIM_LOCK_STALE_S - 60
        os.utime(lock, (old, old))
        monkeypatch.setattr(cs, "_pid_alive", lambda pid: False)
        with cs._claim_lock(tmp_path):
            pass

    def test_a_lock_whose_run_is_still_alive_is_kept_past_the_hour(self, tmp_path, monkeypatch):
        import os

        lock = tmp_path / cs._CLAIM_LOCK
        lock.write_text(str(os.getpid()))
        old = lock.stat().st_mtime - cs._CLAIM_LOCK_STALE_S - 60
        os.utime(lock, (old, old))
        assert cs._pid_alive(os.getpid()) and not cs._pid_alive(0)
        with pytest.raises(cs.ConsoleError, match="another aswap console claim-due"), cs._claim_lock(tmp_path):
            pass
        older = lock.stat().st_mtime - cs._CLAIM_LOCK_DEAD_S  # a reused process id cannot hold it for ever
        os.utime(lock, (older, older))
        with cs._claim_lock(tmp_path):
            pass

    def test_a_corrupt_claims_file_stops_the_run(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        (tmp_path / cs.CLAIMS_FILE).write_text("{not json")
        with pytest.raises(cs.ConsoleError, match="cannot be read"):
            w.run()
        assert w.linked == []

    def test_with_yes_a_missing_claude_ai_session_is_a_failure(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.sw._sessions.forget(("cool@x.com", "chat-1"))
        w.run(yes=False)
        assert "skipped: no claude.ai session" in capsys.readouterr().out
        with pytest.raises(SystemExit):
            w.run()
        assert "FAILED: no claude.ai session" in capsys.readouterr().err

    def test_a_bad_proxy_override_stops_before_anything_is_made(self, tmp_path, monkeypatch):
        from claude_swap import endpoints

        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        monkeypatch.setenv(cs.PROXY_BASE_ENV, "http://example.com")
        with pytest.raises(endpoints.EndpointOverrideError):
            w.run()
        assert (w.linked, w.created) == ([], [])

    def test_an_adopted_key_waits_for_the_grant_before_it_is_sent(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, grants=())
        w.keys.append(cs.ApiKey(id="apikey_new", name="orf-cool", last4=FAKE_KEY[-4:], created_at=None,
                                status="active", workspace_id="default"))
        w.dpapi["anthropic-credit-cool"] = FAKE_KEY
        (tmp_path / "secrets" / "anthropic-credit-cool.dpapi").write_bytes(b"ciphertext")
        w.run()
        assert w.pushed == [] and "credit not granted yet" in capsys.readouterr().out
        w.grants = (GRANT,)
        w.run()
        assert [p["grant_usd"] for p in w.pushed] == [200.0]

    def test_the_dialog_script_looks_for_the_terms_line_and_reads_the_picker(self):
        assert 'a[href*="api-credits-for-subscribers"]' in cs._DIALOG_JS
        assert "ours:" in cs._DIALOG_JS and "picked:" in cs._DIALOG_JS


class TestSecondReview:
    """Each pins one finding of the second independent review (2026-12-02)."""

    @pytest.mark.parametrize("label", ["Link organization", "link", "  Link org  ", "LINK"])
    def test_the_sections_button_is_pressed_only_when_it_says_link(self, label):
        section = {"buttons": [{"text": label, "spot": [1.0, 2.0]}]}
        assert cs.link_button(section)["spot"] == [1.0, 2.0]

    @pytest.mark.parametrize("label", ["Buy credits", "Upgrade", "Add payment method", "Unlink", "", None,
                                       "Get linked"])
    def test_any_other_only_button_is_never_pressed(self, label):
        assert cs.link_button({"buttons": [{"text": label, "spot": [1.0, 2.0]}]}) is None

    def test_two_buttons_or_none_are_never_pressed(self):
        link = {"text": "Link organization", "spot": [1.0, 2.0]}
        assert cs.link_button({"buttons": [link, {"text": "Buy credits", "spot": [3.0, 4.0]}]}) is None
        assert cs.link_button({"buttons": []}) is None and cs.link_button(None) is None

    def test_the_click_target_script_checks_the_label_too(self):
        assert "/^link/i.test" in cs._SECTION_BUTTON_EL

    URL = f"https://claude.ai/api/quirky-lollipop/link?organization_uuid={CHAT_ORG}"
    BODY = json.dumps({"console_org_id": API_ORG, "terms_version": "t", "client_attestation": "tok"})

    def test_the_asked_link_is_the_only_write_that_passes(self):
        assert cs.link_hold("POST", self.URL, self.BODY, CHAT_ORG, API_ORG) == (True, None)

    @pytest.mark.parametrize("url", [
        f"https://claude.ai/api/quirky-lollipop/link/?organization_uuid={CHAT_ORG}",
        f"https://claude.ai/api/quirky-lollipop/v2/link-org?organization_uuid={CHAT_ORG}",
        f"https://claude.ai/api/quirky-lollipop/link-state?organization_uuid={CHAT_ORG}",
    ])
    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_any_other_write_to_the_credit_link_api_is_stopped(self, url, method):
        is_link, why = cs.link_hold(method, url, self.BODY, CHAT_ORG, API_ORG)
        assert not is_link and "does not know" in why

    def test_the_link_with_another_org_is_stopped(self):
        body = json.dumps({"console_org_id": "preselected-other"})
        is_link, why = cs.link_hold("POST", self.URL, body, CHAT_ORG, API_ORG)
        assert is_link and "another organization" in why

    def test_reads_pass(self):
        url = self.URL.replace("/link?", "/link-state?")
        assert cs.link_hold("GET", url, None, CHAT_ORG, API_ORG) == (False, None)
        assert cs.link_hold("GET", url, None, CHAT_ORG, None) == (False, None)

    def test_while_only_reading_the_page_no_write_passes(self):
        is_link, why = cs.link_hold("POST", self.URL, self.BODY, CHAT_ORG, None)
        assert not is_link and "only reading" in why

    def test_the_picker_must_show_the_asked_org(self):
        assert cs.picker_shows({"picked": "Own Org"}, "Own Org")
        assert cs.picker_shows({"picked": "Own Org\nPrimary owner \u00b7 1 member"}, "Own Org")
        assert not cs.picker_shows({"picked": "Other Org"}, "Own Org")
        assert not cs.picker_shows({"picked": None}, "Own Org")
        assert not cs.picker_shows({"picked": "Own Org"}, None)
        assert not cs.picker_shows({"picked": "anything"}, "")

    def test_an_org_without_a_name_is_refused_before_any_browser_work(self, tmp_path, monkeypatch):
        from claude_swap import endpoints

        class Stop(Exception):
            pass

        started: list = []

        class Tab:
            def add_handler(self, *a):
                pass

            async def get(self, url):
                return None

            async def send(self, *a, **k):
                return None

            async def evaluate(self, js, **k):
                started.append(js)
                return json.dumps({"text": "API credits", "links": [],
                                   "buttons": [{"text": "Link organization", "spot": [1.0, 2.0]}]})

        class Browser:
            async def get(self, url):
                return Tab()

        async def opened(root, email, key, chrome):
            return SimpleNamespace(_browser=Browser())

        async def stop(browser):
            return None

        pytest.importorskip("nodriver")
        monkeypatch.setattr(bs, "_nd_open_signed_in", opened)
        monkeypatch.setattr(bs, "_nd_stop", stop)
        monkeypatch.setattr(cs, "_nd_press", lambda *a, **k: pytest.fail("nothing may be pressed"))
        assert endpoints.claude_ai_base()
        with pytest.raises(cs.ConsoleError, match="no name to pick it by"):
            cs.link_in_browser(tmp_path, "a@x.com", "web-sk", CHAT_ORG, API_ORG, None)

    def _direct(self, tmp_path, monkeypatch, answer, states):
        seen: list = []
        it = iter(states)
        _serve(monkeypatch, {
            "include_candidates=true": (200, ELIGIBLE),
            "include_candidates=false": lambda: (200, next(it)),
            "/api/quirky-lollipop/link?": answer,
        }, seen)
        monkeypatch.setattr(cs, "link_in_browser", lambda *a, **k: pytest.fail("no browser for this refusal"))
        return seen

    def test_a_direct_post_error_that_still_linked_counts_as_linked(self, tmp_path, monkeypatch, capsys):
        self._direct(tmp_path, monkeypatch, (500, "{}"), [LINKED])
        cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))
        assert "linked: linked to Own Org" in capsys.readouterr().out

    def test_a_direct_post_error_re_reads_the_state_before_saying_refused(self, tmp_path, monkeypatch):
        seen = self._direct(tmp_path, monkeypatch, (500, "{}"), [ELIGIBLE])
        with pytest.raises(cs.ConsoleError, match="refused the link"):
            cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))
        assert len([s for s in seen if "include_candidates=false" in s["url"]]) == 1

    def test_a_direct_post_error_that_linked_another_org_says_so(self, tmp_path, monkeypatch):
        other = dict(LINKED, link={"console_org": {"id": "other", "name": "Other"}, "linked_at": "x"})
        self._direct(tmp_path, monkeypatch, (500, "{}"), [other])
        with pytest.raises(cs.ConsoleError, match="linked to Other"):
            cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))


# --- notices, monthly renewals (the follow-up to T-23566) ---------------------------------------

GRANT_2 = cs.CreditGrant(name="API credit (Ultra)", remaining_usd=200.0, granted_usd=200.0,
                         expires_at="2027-02-06T17:40:00Z", granted_at="2027-01-06T17:41:00Z", kind="promo")
FP8_2 = cs.key_fingerprint(FAKE_KEY_2)


def _linked(last="2026-12-07T17:40:00Z", nxt="2027-01-06T17:40:00Z", **over):
    return {**LINKED, "next_grant_at": nxt, "last_grant": {"amount_usd": "200.00", "period_start_at": last}, **over}


def _at(monkeypatch, iso: str):
    when = datetime.fromisoformat(iso).replace(tzinfo=timezone.utc)
    monkeypatch.setattr(cs, "_now", lambda: when)


def _sent(channel: str) -> list:
    return [n for n in NOTICES if n[0] == channel]


def _age_notices(w, seconds: float):
    """Make every recorded notice ``seconds`` older."""
    claims = w.claims()
    for rec in claims[cs.NOTICES_KEY].values():
        rec["ts"] -= seconds
    cs._claims_save(w.tmp, claims)


class TestReminder:
    LINE = "wait@x.com credit claimable tomorrow at 17:40Z, about $200"

    def test_the_day_before_one_reminder_goes_to_both_channels_once(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"wait@x.com": PENDING})
        _at(monkeypatch, "2026-12-06T18:00:00")
        w.run()
        w.run()
        w.run()
        assert NOTICES == [
            ("widget", "reminder", "Credit claimable tomorrow: wait", self.LINE),
            ("mail", "reminder", self.LINE, self.LINE + "\n\nAccount #1. Sent by aswap console claim-due."),
        ]
        rec = w.claims()[cs.NOTICES_KEY]["wait@x.com|remind:20261207T1740"]
        assert (rec["widget"], rec["mail"], rec["line"]) == ("sent", "sent", self.LINE)

    @pytest.mark.parametrize("now", ["2026-12-05T12:00:00", "2026-12-06T17:00:00", "2026-12-07T17:41:00"])
    def test_no_reminder_more_than_a_day_ahead_or_after(self, tmp_path, monkeypatch, now):
        w = _World(tmp_path, monkeypatch, {"wait@x.com": PENDING})
        _at(monkeypatch, now)
        w.run()
        assert NOTICES == []

    def test_on_the_day_itself_it_says_today(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"wait@x.com": PENDING})
        _at(monkeypatch, "2026-12-07T01:00:00")
        w.run()
        assert _sent("widget")[0][3] == "wait@x.com credit claimable today at 17:40Z, about $200"

    def test_a_plan_whose_credit_is_not_known_says_so_instead_of_guessing(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"team@x.com": PENDING})
        monkeypatch.setattr(bs, "fetch_organizations", lambda key: [{"uuid": "chat-1", "raven_type": "team"}])
        _at(monkeypatch, "2026-12-06T18:00:00")
        w.run()
        assert _sent("mail")[0][2] == "team@x.com credit claimable tomorrow at 17:40Z, amount unknown"

    def test_the_amount_billing_states_wins_over_the_plans(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"team@x.com": {**PENDING, "monthly_credit_usd": "133.23"}})
        monkeypatch.setattr(bs, "fetch_organizations", lambda key: pytest.fail("the plan is not read"))
        _at(monkeypatch, "2026-12-06T18:00:00")
        w.run()
        assert _sent("mail")[0][2].endswith("about $133.23")

    def test_a_plan_that_cannot_be_read_is_unknown(self, tmp_path, monkeypatch):
        def down(key):
            raise bs.BillingSessionError("claude.ai is down")

        w = _World(tmp_path, monkeypatch, {"wait@x.com": PENDING})
        monkeypatch.setattr(bs, "fetch_organizations", down)
        _at(monkeypatch, "2026-12-06T18:00:00")
        w.run()
        assert _sent("mail")[0][2].endswith("amount unknown")

    def test_a_dry_run_sends_nothing_and_says_what_it_would(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"wait@x.com": PENDING})
        _at(monkeypatch, "2026-12-06T18:00:00")
        w.run(yes=False)
        assert NOTICES == [] and w.claims() == {}
        assert f"notice (dry run, not sent): {self.LINE}" in capsys.readouterr().out

    def test_no_notify_sends_and_records_nothing(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"wait@x.com": PENDING})
        _at(monkeypatch, "2026-12-06T18:00:00")
        w.run(no_notify=True)
        assert NOTICES == [] and cs.NOTICES_KEY not in w.claims()

    def test_a_linked_plans_next_credit_is_reminded_the_day_before(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"done@x.com": _linked()})
        _at(monkeypatch, "2027-01-05T18:00:00")
        w.run()
        w.run()
        line = "done@x.com next credit claimable tomorrow at 17:40Z, about $200"
        assert [n[:2] for n in NOTICES] == [("widget", "reminder"), ("mail", "reminder")]
        assert _sent("mail")[0][2] == line

    def test_a_held_credit_is_not_reminded(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"done@x.com": _linked(grants_held_reason="subscription_not_active")})
        _at(monkeypatch, "2027-01-05T18:00:00")
        w.run()
        assert NOTICES == []


class TestClaimNotices:
    WON = f"cool@x.com claimed $200, key live on prod ({FP8}), expires 2027-01-06"

    def test_a_claim_says_what_was_claimed_and_that_the_key_is_live_once(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.run()
        w.run()
        w.run()
        assert NOTICES == [
            ("widget", "success", "Credit claimed: cool", self.WON),
            ("mail", "success", self.WON, self.WON + "\n\nAccount #1. Sent by aswap console claim-due."),
        ]
        assert w.claims()[cs.NOTICES_KEY][f"cool@x.com|claimed:{FP8}"]["mail"] == "sent"

    def test_no_notice_and_no_record_holds_a_key(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.run()
        text = json.dumps(NOTICES) + (tmp_path / cs.CLAIMS_FILE).read_text(encoding="utf-8")
        assert FAKE_KEY not in text and FAKE_ADMIN not in text and "sk-" not in text
        assert FAKE_KEY not in capsys.readouterr().out

    def test_a_key_shaped_text_never_gets_into_a_notice(self):
        note = cs._fail_note("a@x.com", "7", f"the proxy said {FAKE_KEY} was bad \x1b[31m", 1)
        assert FAKE_KEY not in note["line"] and "sk-" not in note["line"] and "\x1b" not in note["line"]
        assert len(cs._note("k", "failure", "x" * 900)["line"]) == 300

    def test_a_channel_that_could_not_take_it_is_tried_again_and_the_other_is_not(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        MAIL["answer"] = "pending"
        w.run()
        w.run()
        assert (len(_sent("widget")), len(_sent("mail"))) == (1, 2)
        MAIL["answer"] = "sent"
        w.run()
        w.run()
        assert (len(_sent("widget")), len(_sent("mail"))) == (1, 3)

    def test_a_channel_is_given_up_after_three_days_and_says_so_once(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        MAIL.update(answer="pending", widget="pending")
        w.run()
        _age_notices(w, 3 * 86400 + 60)
        w.run()
        w.run()
        assert (len(_sent("widget")), len(_sent("mail"))) == (1, 1)
        assert capsys.readouterr().out.count("given up after three days: widget, mail never took it") == 1

    def test_a_finished_claims_notice_is_not_sent_again_when_its_record_is_old(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.run()
        _age_notices(w, 121 * 86400)
        w.run()
        w.run()
        assert (len(_sent("widget")), len(_sent("mail"))) == (1, 1)

    def test_a_run_with_nothing_new_does_not_rewrite_the_state_file(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.run()
        w.run()
        before = (tmp_path / cs.CLAIMS_FILE).read_bytes()
        monkeypatch.setattr(cs, "_claims_save", lambda *a: pytest.fail("nothing changed: nothing to save"))
        w.run()
        assert (tmp_path / cs.CLAIMS_FILE).read_bytes() == before

    def test_safe_text_cannot_join_a_key_back_together(self):
        assert "sk-" not in cs._safe_text("sk-fake\u00a0-not-a-real-key-TAIL said the proxy")

    def test_a_machine_with_no_widget_and_a_refused_mail_are_final(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        MAIL.update(answer="refused", widget="off")
        w.run()
        w.run()
        assert (len(_sent("widget")), len(_sent("mail"))) == (1, 1)

    def test_a_key_waiting_for_the_proxy_says_why_then_says_live(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, proxy=(404, "not found"))
        w.run()
        w.run()
        (mail,) = _sent("mail")
        assert mail[1] == "warning"
        assert mail[2] == (f"cool@x.com claimed $200, key saved ({FP8}), waiting for prod: the proxy has no "
                           "paid-keys route yet (404); expires 2027-01-06")
        w.proxy = (200, PROXY_OK)
        w.run()
        assert _sent("mail")[-1][1:3] == ("success", self.WON)

    def test_a_key_the_proxy_stores_but_cannot_use_is_a_warning(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE},
                   proxy=(200, {**PROXY_OK, "created": False, "usable": False, "why": "out of credit"}))
        w.run()
        (mail,) = _sent("mail")
        assert mail[1] == "warning" and f"stored on prod ({FP8}) but not usable: out of credit" in mail[2]

    def test_without_push_proxy_it_says_the_key_was_saved_only(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.run(push_proxy=False)
        assert _sent("mail")[0][2] == (f"cool@x.com claimed $200, key saved ({FP8}), not sent to prod "
                                       "(no --push-proxy), expires 2027-01-06")


class TestFailureNotices:
    NO_ORG = {"status": "eligible", "candidates": [], "terms": {"version": "2026-10-01"}}

    def test_a_failure_says_the_reason_and_what_a_person_must_do_once(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": self.NO_ORG})
        for _ in range(3):
            with pytest.raises(SystemExit):
                w.run()
        (widget,), (mail,) = _sent("widget"), _sent("mail")
        assert widget[1:3] == ("failure", "Credit claim failed: cool")
        assert mail[2].startswith("cool@x.com (#1) credit claim failed: --org auto found no linkable org")
        assert mail[2].endswith("Needed: no Console org: run aswap login 1 -c, then the next run links it")

    def test_a_failure_that_names_its_own_fix_gets_no_second_instruction(self):
        assert cs._needed("no claude.ai session (aswap login 1 --auto)", "1") == ""

    def test_signed_out_accounts_share_one_notice_and_only_when_a_credit_is_due(
            self, tmp_path, monkeypatch, capsys):
        """2026-12-21: 12 widget items in one evening, for accounts with nothing to claim."""
        names = ["noplan@x.com", "later@x.com", "due@x.com", "unknown@x.com"]
        w = _World(tmp_path, monkeypatch, dict.fromkeys(names, ELIGIBLE))
        signed_in, w.sw._sessions = w.sw._sessions, bs.SessionStore(tmp_path / "none")
        w.sw.lapsed_slots = lambda: {"1": 0.0}
        soon = (cs._now() + timedelta(hours=5)).isoformat()
        later = (cs._now() + timedelta(days=12)).isoformat()
        cs._claims_save(tmp_path, {"later@x.com": {"number": "2", "adopted": True, "nextGrantAt": later},
                                   "due@x.com": {"number": "3", "adopted": True, "nextGrantAt": soon}})
        for _ in range(2):
            with pytest.raises(SystemExit):
                w.run()
        (widget,), (mail,) = _sent("widget"), _sent("mail")
        assert widget[2] == "Credit claim failed: signed-out accounts"
        assert mail[2].startswith("2 account(s) need a sign-in to claim their credit: #3 due@x.com (next credit ")
        assert mail[2].endswith("Run: aswap login 3 --auto, aswap login 4 --auto")
        assert "noplan" not in mail[2] and "later" not in mail[2]
        out = capsys.readouterr().out
        assert "#1 noplan@x.com: skipped: no claude.ai session (aswap login 1 --auto); no paid plan" in out

        w.sw._sessions = signed_in
        w.states = dict.fromkeys(names, NO_PLAN)
        w.run()  # signed in again: the one item is cleared
        rec = w.claims()[cs.NOTICES_KEY]
        assert [r["clearedAt"] is not None for n, r in rec.items() if n.startswith(cs._SIGNED_OUT)] == [True]

    @pytest.mark.parametrize("claim, due", [
        ({"linkedAt": "-3"}, True),                                # linked, no key yet
        ({"linkedAt": "-3", "keySha8": FP8, "expiresAt": "20"}, True),   # key made, not in the proxy
        ({"adopted": True, "cycle": "x", "cycleDueAt": "-2"}, True),     # a renewal begun, no key yet
        ({"linkedAt": "-40"}, False),                              # that credit is over
        ({"linkedAt": "-3", "keySha8": FP8, "expiresAt": "20", "pushed": True}, False),
        ({"adopted": True}, False)])
    def test_an_unfinished_claim_is_due_even_with_no_plan_and_a_far_next_date(
            self, tmp_path, monkeypatch, claim, due):
        def at(days):
            return (cs._now() + timedelta(days=int(days))).isoformat()

        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        dates = {k: at(v) if k in ("linkedAt", "expiresAt", "cycleDueAt") else v for k, v in claim.items()}
        monkeypatch.setattr(cs, "_claim_pushed", lambda c: bool(c.get("pushed")))
        for lapsed in ({}, {"1": 0.0}):
            w.sw.lapsed_slots = lambda lapsed=lapsed: lapsed
            assert cs._signed_out_due(w.sw, "1", {**dates, "nextGrantAt": at(25)}, True)[0] is due

    def test_signing_out_clears_the_old_sign_in_item_and_no_other_failure(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": self.NO_ORG})
        with pytest.raises(SystemExit):
            w.run()
        claims = w.claims()
        old = cs._fail_note("cool@x.com", "1", "no claude.ai session (aswap login 1 --auto)", 1)
        claims[cs.NOTICES_KEY][f"cool@x.com|{old['key']}"] = {
            "at": bs._now_iso(), "ts": cs.time.time(), "kind": "failure", "line": old["line"], "seen": 1,
            "widget": "sent", "widgetId": "20261221-210003-7ed9", "mail": "sent"}
        cs._claims_save(tmp_path, claims)
        w.sw._sessions = bs.SessionStore(tmp_path / "none")
        w.sw.lapsed_slots = lambda: {"1": 0.0}
        w.run()
        cleared = {("session" in r["line"]): bool(r.get("clearedAt")) for r in w.claims()[cs.NOTICES_KEY].values()}
        assert cleared == {True: True, False: False}

    def test_nothing_due_sends_nothing_and_is_not_a_failed_run(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"noplan@x.com": ELIGIBLE})
        w.sw._sessions = bs.SessionStore(tmp_path / "none")
        w.sw.lapsed_slots = lambda: {"1": 0.0}
        w.run()
        assert NOTICES == []

    def test_a_sign_in_wall_asks_for_a_sign_in_by_hand(self, tmp_path, monkeypatch):
        assert cs._needed("Console sign-in stopped (captcha): a puzzle", "9") == \
            "sign in to the Console by hand: aswap login 9 -c"
        assert "aswap console claim-due 9" in cs._needed("something else", "9")

    def test_a_fixed_failure_that_comes_back_within_a_day_is_not_sent_again(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": self.NO_ORG})
        with pytest.raises(SystemExit):
            w.run()
        w.states["cool@x.com"] = NO_PLAN
        w.run()  # a clean run: the failure is over
        assert next(iter(w.claims()[cs.NOTICES_KEY].values()))["clearedAt"]
        w.states["cool@x.com"] = self.NO_ORG
        with pytest.raises(SystemExit):
            w.run()
        assert len(_sent("mail")) == 1

    def test_the_same_failure_a_day_after_it_was_fixed_is_a_new_one(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": self.NO_ORG})
        with pytest.raises(SystemExit):
            w.run()
        w.states["cool@x.com"] = NO_PLAN
        w.run()
        _age_notices(w, 86400 + 60)
        w.states["cool@x.com"] = self.NO_ORG
        with pytest.raises(SystemExit):
            w.run()
        assert len(_sent("mail")) == 2 and len(_sent("widget")) == 2

    def test_a_step_a_later_run_finishes_is_told_only_after_six_hours_of_it(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, proxy=(503, {"error": "store trouble"}))
        for _ in range(5):
            w.run()
        assert NOTICES == []
        w.run()
        w.run()
        (mail,) = _sent("mail")
        assert mail[1] == "failure" and "proxy: push not done, proxy HTTP 503" in mail[2]

    def test_a_surprise_is_told_on_its_third_run(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})

        def boom(*a, **k):
            raise RuntimeError(f"oops {FAKE_KEY}")

        monkeypatch.setattr(cs, "_pick_link_org", boom)
        for n in range(3):
            with pytest.raises(SystemExit):
                w.run()
            assert len(_sent("mail")) == (1 if n == 2 else 0)
        assert _sent("mail")[0][2].startswith("cool@x.com (#1) credit claim failed: unexpected RuntimeError")
        assert FAKE_KEY not in json.dumps(NOTICES)

    def test_a_notice_that_cannot_go_out_never_costs_the_claim(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})

        def broken(*a, **k):
            raise OSError("no powershell")

        monkeypatch.setattr(cs, "send_widget_notice", broken)
        w.run()
        assert w.claims()["cool@x.com"]["pushed"] is True
        assert "notice not sent (OSError)" in capsys.readouterr().out

    def test_a_credit_never_granted_is_a_failure_after_three_days(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, grants=())
        w.run()
        assert "credit not granted yet" in capsys.readouterr().out and NOTICES == []
        _at(monkeypatch, "2026-12-10T19:00:00")  # 73 h after the link
        with pytest.raises(SystemExit):
            w.run()
        assert "no credit granted since 2026-12-07 18:00Z (over 72 h)" in capsys.readouterr().err
        assert "check the org's Billing page" in _sent("mail")[0][2]
        for hour in ("20", "21", "22"):  # the hours after: the same failure, not a new mail each
            _at(monkeypatch, f"2026-12-10T{hour}:00:00")
            with pytest.raises(SystemExit):
                w.run()
        assert (len(_sent("mail")), len(_sent("widget"))) == (1, 1)


class TestRenewal:
    def _claimed(self, tmp_path, monkeypatch):
        """A credit claimed in December, its grant date noted by the run after."""
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.run()
        w.states["cool@x.com"] = _linked()
        w.run()
        assert w.claims()["cool@x.com"]["lastGrantAt"] == "2026-12-07T17:40:00Z"
        NOTICES.clear()
        return w

    def _january(self, w, monkeypatch, grants=(GRANT, GRANT_2)):
        _at(monkeypatch, "2027-01-06T18:00:00")
        w.states["cool@x.com"] = _linked(last="2027-01-06T17:40:00Z", nxt="2027-02-06T17:40:00Z")
        w.grants = tuple(grants)
        w.next_key = FAKE_KEY_2

    def test_the_next_months_credit_gets_its_own_key_on_the_proxy_with_no_hands(self, tmp_path, monkeypatch):
        w = self._claimed(tmp_path, monkeypatch)
        self._january(w, monkeypatch)
        w.run()
        assert w.linked == [("cool@x.com", API_ORG)]  # the link itself is never sent again
        assert w.created == [("cool@x.com", API_ORG, "orf-cool"), ("cool@x.com", API_ORG, "orf-cool-20270106")]
        assert w.pushed[-1] == {"key": FAKE_KEY_2, "label": "cool-20270106", "org": API_ORG,
                                "expires_at": "2027-02-06T17:40:00Z", "expires_is_credit_end": True,
                                "grant_usd": 200.0, "credit_usd": 200.0, "by": "aswap claim-due"}
        assert w.dpapi == {"anthropic-credit-cool": FAKE_KEY, "anthropic-credit-cool-20270106": FAKE_KEY_2}
        claim = w.claims()["cool@x.com"]
        assert (claim["keySha8"], claim["cycle"], claim["pushed"]) == (FP8_2, "20270106", True)
        assert claim["history"][0]["keySha8"] == FP8 and claim["nextGrantAt"] == "2027-02-06T17:40:00Z"
        assert _sent("mail")[0][2] == f"cool@x.com claimed $200, key live on prod ({FP8_2}), expires 2027-02-06"

    def test_the_runs_after_a_renewal_do_nothing_more(self, tmp_path, monkeypatch, capsys):
        w = self._claimed(tmp_path, monkeypatch)
        self._january(w, monkeypatch)
        w.run()
        w.run()
        w.run()
        assert len(w.created) == 2 and len(w.pushed) == 2 and len(_sent("mail")) == 1
        assert "skipped: already linked to Own Org" in capsys.readouterr().out.splitlines()[-1]

    def test_what_is_left_of_the_credit_is_sent_as_credit_usd(self, tmp_path, monkeypatch):
        w = self._claimed(tmp_path, monkeypatch)
        self._january(w, monkeypatch, grants=(GRANT, cs.CreditGrant(
            name="API credit (Ultra)", remaining_usd=187.5, granted_usd=200.0,
            expires_at="2027-02-06T17:40:00Z", granted_at="2027-01-06T17:41:00Z", kind="promo")))
        w.run()
        assert (w.pushed[-1]["grant_usd"], w.pushed[-1]["credit_usd"]) == (200.0, 187.5)

    def test_last_months_grant_is_never_taken_for_the_new_one(self, tmp_path, monkeypatch, capsys):
        w = self._claimed(tmp_path, monkeypatch)
        self._january(w, monkeypatch, grants=(GRANT,))  # the Console does not show January's credit yet
        w.run()
        assert len(w.created) == 1 and "credit not granted yet" in capsys.readouterr().out
        w.grants = (GRANT, GRANT_2)
        w.run()
        assert w.created[-1] == ("cool@x.com", API_ORG, "orf-cool-20270106")

    def test_a_dry_run_says_a_new_credit_would_get_its_key(self, tmp_path, monkeypatch, capsys):
        w = self._claimed(tmp_path, monkeypatch)
        self._january(w, monkeypatch)
        before = w.claims()
        w.run(yes=False)
        assert "new credit granted 2027-01-06 17:40Z: would make its key and push it to the proxy" in \
            capsys.readouterr().out
        assert len(w.created) == 1 and w.claims() == before

    def test_a_held_credit_starts_no_renewal(self, tmp_path, monkeypatch):
        w = self._claimed(tmp_path, monkeypatch)
        self._january(w, monkeypatch)
        w.states["cool@x.com"]["grants_held_reason"] = "subscription_not_active"
        w.run()
        assert len(w.created) == 1 and "cycle" not in w.claims()["cool@x.com"]

    def test_the_same_grant_seen_again_starts_nothing(self, tmp_path, monkeypatch):
        w = self._claimed(tmp_path, monkeypatch)
        _at(monkeypatch, "2026-12-20T12:00:00")
        w.run()
        assert len(w.created) == 1 and len(w.pushed) == 1 and NOTICES == []

    def test_a_credit_linked_before_claim_due_is_followed_from_its_next_grant(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"done@x.com": _linked()})
        w.run(yes=False)
        assert w.claims() == {}  # a dry run notes nothing
        w.run()
        claim = w.claims()["done@x.com"]
        assert claim["adopted"] is True and claim["consoleOrgId"] == API_ORG and "keySha8" not in claim
        assert (w.created, w.pushed, NOTICES) == ([], [], [])  # its present key is left alone
        assert "skipped: already linked to Own Org" in capsys.readouterr().out
        _at(monkeypatch, "2027-01-06T18:00:00")
        w.states["done@x.com"] = _linked(last="2027-01-06T17:40:00Z", nxt="2027-02-06T17:40:00Z")
        w.run()  # the Console still shows only December's grant: it is not taken for January's
        assert w.created == []
        w.grants = (GRANT, GRANT_2)
        w.run()
        assert w.created == [("done@x.com", API_ORG, "orf-done-20270106")]
        assert w.pushed[-1]["label"] == "done-20270106" and w.pushed[-1]["expires_at"] == "2027-02-06T17:40:00Z"

    def test_a_credit_linked_by_hand_with_no_grant_yet_is_followed_from_its_first(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"done@x.com": LINKED}, grants=())
        w.run()
        assert w.claims()["done@x.com"]["lastGrantAt"] == ""
        w.states["done@x.com"] = _linked(last="2026-12-08T09:00:00Z")
        w.grants = (cs.CreditGrant(name="API credit", remaining_usd=200.0, granted_usd=200.0,
                                   expires_at="2027-01-08T09:00:00Z", granted_at="2026-12-08T09:00:10Z",
                                   kind="promo"),)
        w.run()
        assert w.created == [("done@x.com", API_ORG, "orf-done-20261208")]

    def test_without_dpapi_nothing_is_followed(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"done@x.com": _linked()})
        w.run(dpapi=False, push_proxy=False)
        assert "done@x.com" not in w.claims()


class TestSenders:
    def _script(self, tmp_path, monkeypatch, returncode=0, raises=None):
        script = tmp_path / "needs-you.ps1"
        script.write_text("# stand-in", encoding="utf-8")
        monkeypatch.setenv(cs.NOTICE_SCRIPT_ENV, str(script))
        monkeypatch.delenv(cs.NOTICE_NAME_ENV, raising=False)
        monkeypatch.setattr(cs, "_widget_supported", lambda: True)
        calls: list = []

        def run(cmd, **kw):
            calls.append((cmd, kw))
            if raises:
                raise raises
            return SimpleNamespace(returncode=returncode)

        monkeypatch.setattr(cs.subprocess, "run", run)
        return script, calls

    def test_the_widget_command_is_the_owners_line_with_no_force_or_blink(self, tmp_path, monkeypatch):
        script, calls = self._script(tmp_path, monkeypatch)
        line = "cool@x.com claimed $200, key live on prod (1a2b3c4d), expires 2027-01-06"
        assert REAL_WIDGET("success", "Credit claimed: cool", line) == "sent"
        (cmd, kw), = calls
        assert cmd == ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
                       "-Name", "openrouterfree-misc", "-Kind", "attention",
                       "-Reason", "Credit claimed: cool", "-Details", line]
        assert "-Force" not in cmd and "-Blink" not in cmd and kw.get("shell") is not True

    def test_only_a_failure_is_a_blocker(self, tmp_path, monkeypatch):
        _script, calls = self._script(tmp_path, monkeypatch)
        for kind in ("reminder", "success", "warning", "failure"):
            REAL_WIDGET(kind, "r", "d")
        assert [c[0][c[0].index("-Kind") + 1] for c in calls] == ["attention"] * 3 + ["blocker"]

    def test_the_session_name_can_be_set(self, tmp_path, monkeypatch):
        _script, calls = self._script(tmp_path, monkeypatch)
        monkeypatch.setenv(cs.NOTICE_NAME_ENV, "aswap-claims")
        REAL_WIDGET("success", "r", "d")
        assert calls[0][0][calls[0][0].index("-Name") + 1] == "aswap-claims"

    def test_a_widget_that_did_not_take_it_is_pending(self, tmp_path, monkeypatch):
        self._script(tmp_path, monkeypatch, returncode=1)
        assert REAL_WIDGET("success", "r", "d") == "pending"
        self._script(tmp_path, monkeypatch, raises=subprocess.TimeoutExpired("powershell.exe", 45))
        assert REAL_WIDGET("success", "r", "d") == "pending"

    def test_no_widget_on_this_machine_is_off_and_runs_nothing(self, tmp_path, monkeypatch):
        _script, calls = self._script(tmp_path, monkeypatch)
        monkeypatch.setenv(cs.NOTICE_SCRIPT_ENV, str(tmp_path / "missing.ps1"))
        assert REAL_WIDGET("success", "r", "d") == "off"
        monkeypatch.setattr(cs, "_widget_supported", lambda: False)
        assert REAL_WIDGET("success", "r", "d") == "off" and calls == []

    def test_the_mail_goes_to_the_proxys_notice_route_with_the_admin_key(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {"/api/admin/notice": (200, {"sent": True})}, seen)
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        assert REAL_MAIL("s" * 200, "b" * 5000, "success") == "sent"
        (sent,) = seen
        assert sent["url"] == "https://proxyai.devino.ca/api/admin/notice"
        assert sent["headers"]["Authorization"] == f"Bearer {FAKE_ADMIN}"
        assert sent["body"] == {"subject": "s" * 150, "body": "b" * 4000, "kind": "success"}

    @pytest.mark.parametrize(("status", "answer"), [(200, "sent"), (404, "pending"), (503, "pending"),
                                                    (401, "pending"), (400, "refused")])
    def test_what_each_answer_of_the_route_means(self, monkeypatch, status, answer):
        _serve(monkeypatch, {"/api/admin/notice": (status, {"sent": False, "deduped": True})}, [])
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        assert REAL_MAIL("s", "b", "reminder") == answer

    def test_no_admin_key_or_no_proxy_is_pending(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {}, seen)
        for name in cs._ADMIN_KEY_ENVS:
            monkeypatch.delenv(name, raising=False)
        assert REAL_MAIL("s", "b", "reminder") == "pending" and seen == []

        def down(*a, **k):
            raise bs.BillingSessionError("unreachable")

        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        monkeypatch.setattr(bs, "_http_get", down)
        assert REAL_MAIL("s", "b", "reminder") == "pending"


class TestOnProdByOrgId:
    def test_a_key_the_proxy_files_under_the_console_org_id_is_found(self):
        prod = [{"fp8": "deadbeef", "org": API_ORG, "label": "cool-20270106", "usable": True}]
        assert cs.prod_state(_org(key_name="other"), "zzz@x.com", prod, []) == "on prod: deadbeef live"


def test_amounts_are_plain_and_never_guessed():
    assert (cs._usd("200.00"), cs._usd(133.23), cs._usd(None), cs._usd("?")) == ("$200", "$133.23", "unknown", "unknown")


def test_old_notice_records_are_dropped(tmp_path, monkeypatch):
    w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
    w.run()
    _age_notices(w, 121 * 86400)
    w.states["cool@x.com"] = NO_PLAN
    w.run()
    assert w.claims()[cs.NOTICES_KEY] == {}


class TestRenewalByTheNextDate:
    """``link-state`` slow to name the new grant: the date of the next credit moving on is enough."""

    def _january_by_date_only(self, tmp_path, monkeypatch):
        w = TestRenewal()._claimed(tmp_path, monkeypatch)
        assert w.claims()["cool@x.com"]["nextGrantAt"] == "2027-01-06T17:40:00Z"
        _at(monkeypatch, "2027-01-06T18:00:00")
        w.states["cool@x.com"] = _linked(last="2026-12-07T17:40:00Z", nxt="2027-02-06T17:40:00Z")
        w.grants = (GRANT, GRANT_2)
        w.next_key = FAKE_KEY_2
        return w

    def test_a_passed_next_date_replaced_by_a_later_one_is_a_renewal(self, tmp_path, monkeypatch):
        w = self._january_by_date_only(tmp_path, monkeypatch)
        w.run()
        assert w.created[-1] == ("cool@x.com", API_ORG, "orf-cool-20270106")
        assert w.pushed[-1]["expires_at"] == "2027-02-06T17:40:00Z"

    @pytest.mark.parametrize("start", ["2027-01-05T11:40:00Z", "2027-01-06T17:39:00Z", "2027-01-06T17:41:00Z",
                                       "2027-01-07T23:40:00Z"])
    def test_the_period_start_catching_up_later_is_not_a_second_renewal(self, tmp_path, monkeypatch, start):
        w = self._january_by_date_only(tmp_path, monkeypatch)
        w.run()
        january = w.claims()["cool@x.com"]["keySha8"]
        _at(monkeypatch, "2027-01-08T00:00:00")
        w.states["cool@x.com"] = _linked(last=start, nxt="2027-02-06T17:40:00Z")
        w.run()
        w.run()
        claim = w.claims()["cool@x.com"]
        assert len(w.created) == 2 and len(w.pushed) == 2
        assert (claim["keySha8"], claim["pushed"], claim["lastGrantAt"]) == (january, True, start)
        assert len(claim["history"]) == 1

    def test_the_next_date_moving_after_a_renewal_read_from_the_period_start_is_not_another(
            self, tmp_path, monkeypatch):
        w = TestRenewal()._claimed(tmp_path, monkeypatch)
        _at(monkeypatch, "2027-01-06T18:00:00")
        # The period start moved on first; the next date still names the one just passed.
        w.states["cool@x.com"] = _linked(last="2027-01-05T11:40:00Z", nxt="2027-01-06T17:40:00Z")
        w.grants, w.next_key = (GRANT, GRANT_2), FAKE_KEY_2
        w.run()
        assert len(w.created) == 2
        w.states["cool@x.com"] = _linked(last="2027-01-05T11:40:00Z", nxt="2027-02-06T17:40:00Z")
        w.run()
        w.run()
        assert len(w.created) == 2 and len(w.claims()["cool@x.com"]["history"]) == 1

    def test_the_month_after_is_a_renewal_again(self, tmp_path, monkeypatch):
        w = self._january_by_date_only(tmp_path, monkeypatch)
        w.run()
        w.run()
        _at(monkeypatch, "2027-02-06T18:00:00")
        w.states["cool@x.com"] = _linked(last="2027-02-06T17:40:00Z", nxt="2027-03-06T17:40:00Z")
        march = cs.CreditGrant(name="API credit (Ultra)", remaining_usd=200.0, granted_usd=200.0,
                               expires_at="2027-03-06T17:40:00Z", granted_at="2027-02-06T17:41:00Z", kind="promo")
        w.grants = (GRANT_2, march)
        w.next_key = "sk-fake-not-a-real-key-FEB2"
        w.run()
        assert w.created[-1] == ("cool@x.com", API_ORG, "orf-cool-20270206")
        assert w.pushed[-1]["expires_at"] == "2027-03-06T17:40:00Z" and len(w.created) == 3

    def test_a_run_without_dpapi_does_not_use_up_the_sign_of_a_new_credit(self, tmp_path, monkeypatch):
        w = self._january_by_date_only(tmp_path, monkeypatch)
        w.states["cool@x.com"] = _linked(last="2027-01-06T17:40:00Z", nxt="2027-02-06T17:40:00Z")
        w.run(dpapi=False, push_proxy=False)  # by hand, to look
        assert len(w.created) == 1
        w.run()
        assert w.created[-1] == ("cool@x.com", API_ORG, "orf-cool-20270106")

    def test_a_credit_released_from_a_hold_is_still_renewed(self, tmp_path, monkeypatch):
        w = self._january_by_date_only(tmp_path, monkeypatch)
        w.states["cool@x.com"] = _linked(last="2027-01-06T17:40:00Z", nxt="2027-02-06T17:40:00Z",
                                         grants_held_reason="subscription_not_active")
        w.run()
        assert len(w.created) == 1
        w.states["cool@x.com"] = _linked(last="2027-01-06T17:40:00Z", nxt="2027-02-06T17:40:00Z")
        w.run()
        assert w.created[-1] == ("cool@x.com", API_ORG, "orf-cool-20270106")

    def test_a_next_date_not_yet_passed_is_no_renewal(self, tmp_path, monkeypatch):
        w = TestRenewal()._claimed(tmp_path, monkeypatch)
        _at(monkeypatch, "2027-01-06T17:00:00")
        w.states["cool@x.com"] = _linked(last="2026-12-07T17:40:00Z", nxt="2027-02-06T17:40:00Z")
        w.run()
        assert len(w.created) == 1


class TestRenewalEdges:
    """From the second review: renewals read late, or from one sign only."""

    def test_a_renewal_whose_key_is_made_a_month_late_does_not_shift_the_months_after(self, tmp_path, monkeypatch):
        w = TestRenewal()._claimed(tmp_path, monkeypatch)
        _at(monkeypatch, "2027-01-06T18:00:00")
        w.states["cool@x.com"] = _linked(last="2027-01-06T17:40:00Z", nxt="2027-02-06T17:40:00Z")
        w.grants = (GRANT,)  # January's credit never shows before the PC goes off
        w.run()
        assert w.claims()["cool@x.com"]["cycle"] == "20270106" and len(w.created) == 1
        # Back in February: February's credit is there, its period start already moved on.
        _at(monkeypatch, "2027-02-06T18:00:00")
        february = cs.CreditGrant(name="API credit (Ultra)", remaining_usd=200.0, granted_usd=200.0,
                                  expires_at="2027-03-06T17:40:00Z", granted_at="2027-02-06T17:41:00Z", kind="promo")
        w.states["cool@x.com"] = _linked(last="2027-02-06T17:40:00Z", nxt="2027-03-06T17:40:00Z")
        w.grants, w.next_key = (february,), FAKE_KEY_2
        w.run()  # the waiting cycle takes the credit that is there
        w.run()  # and the period start, now a month on, is not read as yet another credit
        w.run()
        claim = w.claims()["cool@x.com"]
        assert len(w.created) == 2 and claim["keySha8"] == FP8_2 and claim["pushed"] is True
        assert claim["expiresAt"] == "2027-03-06T17:40:00Z" and len(claim["history"]) == 1
        # March is a renewal again, with its own key.
        _at(monkeypatch, "2027-03-06T18:00:00")
        march = cs.CreditGrant(name="API credit (Ultra)", remaining_usd=200.0, granted_usd=200.0,
                               expires_at="2027-04-06T17:40:00Z", granted_at="2027-03-06T17:41:00Z", kind="promo")
        w.states["cool@x.com"] = _linked(last="2027-03-06T17:40:00Z", nxt="2027-04-06T17:40:00Z")
        w.grants, w.next_key = (february, march), "sk-fake-not-a-real-key-MARC"
        w.run()
        assert w.created[-1] == ("cool@x.com", API_ORG, "orf-cool-20270306") and len(w.created) == 3

    def test_the_first_renewal_is_found_with_no_run_between_the_claim_and_it(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.run()  # linked, key made; the fake link names the next credit: 2027-01-06
        claim = w.claims()["cool@x.com"]
        assert "lastGrantAt" not in claim and claim["nextGrantAt"] == "2027-01-06T17:40:00Z"
        _at(monkeypatch, "2027-01-10T12:00:00")
        w.states["cool@x.com"] = _linked(last="2027-01-06T17:40:00Z", nxt="2027-02-06T17:40:00Z")
        w.grants, w.next_key = (GRANT, GRANT_2), FAKE_KEY_2
        w.run()
        assert w.created[-1] == ("cool@x.com", API_ORG, "orf-cool-20270106") and len(w.created) == 2

    def test_an_account_adopted_between_the_two_signs_gets_no_second_key_for_its_credit(
            self, tmp_path, monkeypatch):
        _at(monkeypatch, "2027-01-06T18:00:00")
        # The period start has moved on; the next date still names the one just passed.
        w = _World(tmp_path, monkeypatch, {"done@x.com": _linked(last="2027-01-06T17:40:00Z",
                                                                 nxt="2027-01-06T17:40:00Z")},
                   grants=(GRANT, GRANT_2))
        w.run()
        _at(monkeypatch, "2027-01-06T19:00:00")
        w.run()  # the next hour, the date still the passed one: it is not noted now either
        assert w.claims()["done@x.com"]["nextGrantAt"] is None
        _at(monkeypatch, "2027-01-06T20:00:00")
        w.states["done@x.com"] = _linked(last="2027-01-06T17:40:00Z", nxt="2027-02-06T17:40:00Z")
        w.run()
        w.run()
        assert w.created == []

    def test_an_account_adopted_before_its_period_start_catches_up_gets_no_second_key(self, tmp_path, monkeypatch):
        _at(monkeypatch, "2027-01-08T06:00:00")
        # The next date already names February; the period start is still December's.
        w = _World(tmp_path, monkeypatch, {"done@x.com": _linked(last="2026-12-07T17:40:00Z",
                                                                 nxt="2027-02-06T17:40:00Z")},
                   grants=(GRANT, GRANT_2))
        w.run()
        _at(monkeypatch, "2027-01-08T08:00:00")
        w.states["done@x.com"] = _linked(last="2027-01-06T17:40:00Z", nxt="2027-02-06T17:40:00Z")
        w.run()
        w.run()
        assert w.created == []
        # February's credit is a renewal as usual.
        _at(monkeypatch, "2027-02-06T18:00:00")
        february = cs.CreditGrant(name="API credit (Ultra)", remaining_usd=200.0, granted_usd=200.0,
                                  expires_at="2027-03-06T17:40:00Z", granted_at="2027-02-06T17:41:00Z", kind="promo")
        w.states["done@x.com"] = _linked(last="2027-02-06T17:40:00Z", nxt="2027-03-06T17:40:00Z")
        w.grants = (GRANT_2, february)
        w.run()
        assert w.created == [("done@x.com", API_ORG, "orf-done-20270206")]

    def test_the_month_after_a_grant_dated_mid_period_is_not_skipped(self, tmp_path, monkeypatch):
        # Linked by hand with no grant yet; its first grant is dated the 30th, in a period begun the 6th.
        _at(monkeypatch, "2026-11-21T12:00:00")
        w = _World(tmp_path, monkeypatch, {"done@x.com": {**LINKED, "next_grant_at": None}}, grants=())
        w.run()
        late = cs.CreditGrant(name="API credit (Ultra)", remaining_usd=200.0, granted_usd=200.0,
                              expires_at="2026-12-06T17:40:00Z", granted_at="2026-11-30T09:00:00Z", kind="promo")
        _at(monkeypatch, "2026-11-30T10:00:00")
        w.states["done@x.com"] = _linked(last="2026-11-06T17:40:00Z", nxt="2026-12-08T04:20:00Z")
        w.grants = (late,)
        w.run()
        w.run()
        assert w.created == [("done@x.com", API_ORG, "orf-done-20261106")]
        december = cs.CreditGrant(name="API credit (Ultra)", remaining_usd=200.0, granted_usd=200.0,
                                  expires_at="2027-01-06T17:40:00Z", granted_at="2026-12-08T04:21:00Z", kind="promo")
        _at(monkeypatch, "2026-12-08T05:00:00")
        w.states["done@x.com"] = _linked(last="2026-12-06T17:40:00Z", nxt="2027-01-08T04:20:00Z")
        w.grants, w.next_key = (late, december), FAKE_KEY_2
        w.run()
        w.run()
        assert w.created[-1] == ("done@x.com", API_ORG, "orf-done-20261206") and len(w.created) == 2

    def test_a_first_key_made_for_the_grant_of_the_awaited_date_is_not_renewed_by_that_date(
            self, tmp_path, monkeypatch):
        # Linked with no credit yet; the first one comes on the date claude.ai named.
        first = cs.CreditGrant(name="API credit (Ultra)", remaining_usd=200.0, granted_usd=200.0,
                               expires_at="2027-02-06T17:40:00Z", granted_at="2027-01-06T17:41:00Z", kind="promo")
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, grants=())
        w.run()
        _at(monkeypatch, "2026-12-09T12:00:00")
        w.run()
        assert w.created == [] and w.claims()["cool@x.com"]["nextGrantAt"] == "2027-01-06T17:40:00Z"
        cs._claims_save(tmp_path, {**w.claims(), "cool@x.com": {**w.claims()["cool@x.com"],
                                                               "linkedAt": "2027-01-05T00:00:00Z"}})
        _at(monkeypatch, "2027-01-06T18:00:00")
        w.states["cool@x.com"] = _linked(last="2027-01-06T17:40:00Z", nxt="2027-02-06T17:40:00Z")
        w.grants = (first,)
        w.run()
        w.run()
        w.run()
        assert w.created == [("cool@x.com", API_ORG, "orf-cool")] and "cycle" not in w.claims()["cool@x.com"]

class TestFlappingAndResolve:
    NO_ORG = TestFailureNotices.NO_ORG

    @staticmethod
    def _boom(kind=RuntimeError, text="flap"):
        def raiser(*a, **k):
            raise kind(text)
        return raiser

    def test_a_clean_run_resets_the_count_so_a_flapping_proxy_is_never_told(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        monkeypatch.setattr(cs, "_pick_link_org", self._boom())
        for _ in range(4):  # unexpected failures are told on their third run in a row
            for _ in range(2):
                with pytest.raises(SystemExit):
                    w.run()
            w.states["cool@x.com"] = NO_PLAN  # a clean run in between
            w.run()
            w.states["cool@x.com"] = ELIGIBLE
        assert NOTICES == [] and w.claims()[cs.NOTICES_KEY] == {}
        for _ in range(3):  # three in a row are still told
            with pytest.raises(SystemExit):
                w.run()
        assert len(_sent("mail")) == 1

    def test_a_flapping_push_six_run_count_starts_over_after_a_good_run(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, proxy=(503, {"error": "store trouble"}))
        for _ in range(5):
            w.run()
        w.proxy = (200, PROXY_OK)
        w.run()  # pushed: the waiting is over
        claim = w.claims()
        claim["cool@x.com"].update(pushed=False, pushedSha8=None)  # as if the key had to go again
        cs._claims_save(tmp_path, claim)
        w.proxy = (503, {"error": "store trouble"})
        for _ in range(5):
            w.run()
        assert [n for n in NOTICES if n[1] == "failure"] == []

    def test_a_failure_that_goes_on_under_changing_words_is_still_told(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        for n in range(6):  # never a clean run: each kind reaches its third run
            monkeypatch.setattr(cs, "_pick_link_org", self._boom(RuntimeError if n % 2 == 0 else KeyError))
            with pytest.raises(SystemExit):
                w.run()
        assert len(_sent("mail")) == 2

    def test_a_cleared_failure_resolves_its_own_widget_blocker_once_and_notes_it(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": self.NO_ORG})
        with pytest.raises(SystemExit):
            w.run()
        assert [n[0] for n in NOTICES] == ["widget", "mail"]
        w.states["cool@x.com"] = NO_PLAN
        w.run()
        w.run()
        w.run()
        assert [n[:2] for n in NOTICES] == [("widget", "failure"), ("mail", "failure"), ("resolve", "wid-1")]
        (rec,) = w.claims()[cs.NOTICES_KEY].values()
        assert (rec["resolved"], rec["widgetId"]) == ("sent", "wid-1") and rec["clearedAt"]
        assert capsys.readouterr().out.count("widget blocker wid-1 resolve sent") == 1

    def test_a_resolve_the_widget_did_not_take_is_still_done_once(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": self.NO_ORG})
        with pytest.raises(SystemExit):
            w.run()
        MAIL["resolve"] = "pending"
        w.states["cool@x.com"] = NO_PLAN
        w.run()
        w.run()
        assert len(_sent("resolve")) == 1
        assert next(iter(w.claims()[cs.NOTICES_KEY].values()))["resolved"] == "pending"

    @pytest.mark.parametrize("widget", ["off", "pending"])
    def test_nothing_is_resolved_when_no_blocker_was_filed(self, tmp_path, monkeypatch, widget):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": self.NO_ORG})
        MAIL["widget"] = widget
        with pytest.raises(SystemExit):
            w.run()
        w.states["cool@x.com"] = NO_PLAN
        w.run()
        assert _sent("resolve") == []

    def test_a_blocker_with_no_known_id_is_never_cleared_by_session_name(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": self.NO_ORG})
        MAIL["ids"] = False  # the widget filed it but named no id
        with pytest.raises(SystemExit):
            w.run()
        w.states["cool@x.com"] = NO_PLAN
        w.run()
        w.run()
        assert _sent("resolve") == []
        assert next(iter(w.claims()[cs.NOTICES_KEY].values()))["resolved"] == "no id"

    def test_a_cleared_failure_leaves_every_other_notice_in_the_widget_alone(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"a@x.com": self.NO_ORG, "b@x.com": self.NO_ORG, "c@x.com": ELIGIBLE})
        with pytest.raises(SystemExit):
            w.run()  # a and b fail (wid-1, wid-2); c is claimed (wid-3, an attention notice)
        w.states["a@x.com"] = NO_PLAN  # a is fine again; b still fails
        with pytest.raises(SystemExit):
            w.run()
        assert [n[1] for n in _sent("resolve")] == ["wid-1"]  # at once, and only a's own
        w.states["b@x.com"] = NO_PLAN
        w.run()
        w.run()
        assert [n[1] for n in _sent("resolve")] == ["wid-1", "wid-2"]

    def test_a_failure_back_within_a_day_of_being_resolved_gets_its_badge_back_but_no_second_mail(
            self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": self.NO_ORG})
        with pytest.raises(SystemExit):
            w.run()
        w.states["cool@x.com"] = NO_PLAN
        w.run()
        w.states["cool@x.com"] = self.NO_ORG
        with pytest.raises(SystemExit):
            w.run()
        with pytest.raises(SystemExit):
            w.run()
        assert [n[0] for n in NOTICES] == ["widget", "mail", "resolve", "widget"]
        w.states["cool@x.com"] = NO_PLAN
        w.run()
        assert [n[:2] for n in NOTICES][-1] == ("resolve", "wid-2") and len(_sent("resolve")) == 2

    def test_a_dry_run_and_no_notify_resolve_nothing(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": self.NO_ORG})
        with pytest.raises(SystemExit):
            w.run()
        before = (tmp_path / cs.CLAIMS_FILE).read_bytes()
        w.states["cool@x.com"] = NO_PLAN
        w.run(yes=False)
        w.run(no_notify=True)
        assert _sent("resolve") == [] and (tmp_path / cs.CLAIMS_FILE).read_bytes() == before

    def test_the_widget_id_is_read_from_what_the_script_prints(self, tmp_path, monkeypatch):
        script, calls = TestSenders()._script(tmp_path, monkeypatch)

        def run(out):
            def fake(cmd, **kw):
                calls.append((cmd, kw))
                return SimpleNamespace(returncode=0, stdout=out)
            monkeypatch.setattr(cs.subprocess, "run", fake)

        run(b"needs-you: blocker 20261202-041500-7f3a recorded for 'openrouterfree-misc' (shows in the magent widget)\r\n")
        assert REAL_WIDGET("failure", "r", "d") == "sent 20261202-041500-7f3a"
        run("needs-you: blocker 20261202-041500-7f3a for 'openrouterfree-misc' already open, refreshed\n")
        assert REAL_WIDGET("failure", "r", "d") == "sent 20261202-041500-7f3a"
        for other in (b"needs-you: alerted for 'openrouterfree-misc'\n", b"needs-you: blink started for 'x'\n",
                      b"needs-you: resolved 2 blocker(s) for 'x'\n", b""):
            run(other)
            assert REAL_WIDGET("failure", "r", "d") == "sent"

    def test_the_resolve_command_always_names_one_item(self, tmp_path, monkeypatch):
        script, calls = TestSenders()._script(tmp_path, monkeypatch)
        assert REAL_RESOLVE("20261202-041500-7f3a") == "sent"
        assert calls[0][0] == ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
                               "-Name", "openrouterfree-misc", "-Resolve", "-Id", "20261202-041500-7f3a"]
        for bad in ("", "two words", "-Force", "x" * 80, "b-7f3a", "20261202-041500-7f3a\n", "started"):
            assert REAL_RESOLVE(bad) == "pending"
        assert len(calls) == 1
        monkeypatch.setattr(cs, "_widget_supported", lambda: False)
        assert REAL_RESOLVE("20261202-041500-7f3a") == "off"

    def test_an_item_two_accounts_share_stays_until_both_failures_are_over(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"amin@x.com": self.NO_ORG, "amin@y.com": self.NO_ORG})
        MAIL["ids"] = "by reason"  # the reason names the user, and both are "amin"
        with pytest.raises(SystemExit):
            w.run()
        recs = w.claims()[cs.NOTICES_KEY]
        assert len({r["widgetId"] for r in recs.values()}) == 1 and len(recs) == 2
        w.states["amin@x.com"] = NO_PLAN
        with pytest.raises(SystemExit):
            w.run()
        assert _sent("resolve") == []  # amin@y.com still fails under the same item
        w.states["amin@y.com"] = NO_PLAN
        w.run()
        w.run()
        assert len(_sent("resolve")) == 1
        assert {r["resolved"] for r in w.claims()[cs.NOTICES_KEY].values()} == {"sent"}

    def test_a_badge_put_back_without_an_id_is_not_resolved_under_its_old_one(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": self.NO_ORG})
        with pytest.raises(SystemExit):
            w.run()
        w.states["cool@x.com"] = NO_PLAN
        w.run()
        MAIL["ids"] = False
        w.states["cool@x.com"] = self.NO_ORG
        with pytest.raises(SystemExit):
            w.run()
        w.states["cool@x.com"] = NO_PLAN
        w.run()
        assert [n[1] for n in _sent("resolve")] == ["wid-1"]
        (rec,) = w.claims()[cs.NOTICES_KEY].values()
        assert rec["resolved"] == "no id" and "widgetId" not in rec


class TestVerifyKeyWorks:
    def test_a_401_returns_false(self, monkeypatch):
        from io import BytesIO
        import urllib.error

        def raise_401(*a, **kw):
            raise urllib.error.HTTPError("url", 401, "Unauthorized", {}, BytesIO(b""))

        monkeypatch.setattr(cs.urllib.request, "urlopen", raise_401)
        ok, reason = cs._verify_key_works("sk-ant-fake-test-key")
        assert ok is False
        assert "401" in reason

    def test_a_200_returns_true(self, monkeypatch):
        from unittest.mock import MagicMock

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"content":[{"text":"hi"}]}'
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr(cs.urllib.request, "urlopen", lambda *a, **kw: mock_resp)
        ok, reason = cs._verify_key_works("sk-ant-fake-test-key")
        assert ok is True
        assert "200" in reason

    def test_key_is_never_in_the_reason(self, monkeypatch):
        from io import BytesIO
        import urllib.error
        key = "sk-ant-secret-do-not-leak-this-" + "x" * 60

        def raise_422(*a, **kw):
            raise urllib.error.HTTPError("url", 422, "Bad", {}, BytesIO(key.encode()))

        monkeypatch.setattr(cs.urllib.request, "urlopen", raise_422)
        ok, reason = cs._verify_key_works(key)
        assert ok is False
        assert key not in reason


class TestClaimPushVerifiesKey:
    @pytest.mark.parametrize("error, kind, words", [
        (401, cs.ConsoleError, "Anthropic refused"), (400, cs.ConsoleError, "Anthropic refused"),
        (429, cs.ClaimRetry, "did not answer"), (529, cs.ClaimRetry, "did not answer"),
        (None, cs.ClaimRetry, "did not answer")])
    def test_a_test_call_that_fails_never_takes_the_key_off_the_proxy(self, monkeypatch, error, kind, words):
        # It used to be deleted there, even a working one when the test call only timed out.
        import urllib.error
        monkeypatch.setattr(cs, "dpapi_decrypt_key", lambda _name: FAKE_KEY)
        monkeypatch.setattr(cs, "push_paid_key", lambda *a, **kw: cs.PushResult("pushed", "HTTP 201", True, ""))
        asked: list = []

        def urlopen(req, **_kw):
            asked.append((req.get_method(), req.full_url))
            raise urllib.error.HTTPError("url", error, "no", {}, None) if error else TimeoutError("timed out")
        monkeypatch.setattr(cs.urllib.request, "urlopen", urlopen)
        claim = {"dpapi": "test-dpapi", "keySha8": FP8}
        with pytest.raises(cs.ConsoleError, match=words) as e:
            cs._claim_push("test@test.com", claim)
        assert type(e.value) is kind and "pushed" not in claim
        assert asked == [("POST", "https://api.anthropic.com/v1/messages")]   # nothing sent to the proxy


CHAT_ONLY = [{"uuid": "chat-1", "name": "a@x.com's Organization", "capabilities": ["chat", "claude_max"]}]


class TestCreateOrg:
    """An account whose Console onboarding was never done has no API org, so
    claude.ai offers nothing to link its credit to (#16 melodymix_ost,
    2026-12-08). ``create-org`` and ``claim-due`` make the Individual org."""

    def _no_org_world(self, tmp_path, monkeypatch, states):
        w = _World(tmp_path, monkeypatch, states)
        w.orgs_made = []
        made = {"done": False}

        def console_orgs(root, email, *, auto_login, chrome=None, out=print):
            return "console-sk", (OWN_ORGS if made["done"] else CHAT_ONLY)

        def create_org(root, email, ckey, *, chrome=None, timeout_s=60.0):
            w.orgs_made.append(email)
            made["done"] = True
            return {"uuid": API_ORG}

        monkeypatch.setattr(cs, "_console_orgs", console_orgs)
        monkeypatch.setattr(cs, "create_org", create_org)
        monkeypatch.setattr(cs, "fetch_console_orgs", lambda key: OWN_ORGS if made["done"] else CHAT_ONLY)
        return w

    def test_claim_due_creates_the_missing_org_then_links_and_keys_it(self, tmp_path, monkeypatch):
        w = self._no_org_world(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.run()
        assert w.orgs_made == ["cool@x.com"]
        assert w.linked == [("cool@x.com", API_ORG)]
        assert w.created == [("cool@x.com", API_ORG, "orf-cool")]

    def test_a_dry_run_says_it_would_create_the_org_and_creates_nothing(self, tmp_path, monkeypatch, capsys):
        w = self._no_org_world(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        w.run(yes=False)
        assert (w.orgs_made, w.linked, w.created) == ([], [], [])
        assert "would create its Individual Console org" in capsys.readouterr().out

    def test_an_account_that_has_an_org_gets_none_made(self, tmp_path, monkeypatch):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        made = []
        monkeypatch.setattr(cs, "create_org", lambda *a, **k: made.append(1) or {})
        w.run()
        assert made == [] and w.linked == [("cool@x.com", API_ORG)]

    def test_the_command_is_a_dry_run_without_yes(self, tmp_path, monkeypatch, capsys):
        w = self._no_org_world(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        cs._create_org(w.sw, SimpleNamespace(account="1", yes=False, no_login=False, chrome=None))
        assert w.orgs_made == [] and "dry run" in capsys.readouterr().out

    def test_the_command_creates_it_with_yes_and_names_the_next_step(self, tmp_path, monkeypatch, capsys):
        w = self._no_org_world(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        cs._create_org(w.sw, SimpleNamespace(account="1", yes=True, no_login=False, chrome=None))
        out = capsys.readouterr().out
        assert w.orgs_made == ["cool@x.com"]
        assert "created: Own Org" in out and "link-credit 1 --org auto --yes" in out

    def test_the_command_leaves_an_account_with_an_org_alone(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        made = []
        monkeypatch.setattr(cs, "create_org", lambda *a, **k: made.append(1) or {})
        cs._create_org(w.sw, SimpleNamespace(account="1", yes=True, no_login=False, chrome=None))
        assert made == [] and "already has an API org" in capsys.readouterr().out

    def test_an_empty_or_unreadable_org_list_creates_nothing(self, tmp_path, monkeypatch):
        # Every account has at least its claude.ai chat org, so [] is a failed read,
        # never "no API org": an org made on a bad read cannot be undone.
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        made = []
        monkeypatch.setattr(cs, "create_org", lambda *a, **k: made.append(1) or {})
        for bad in ([], {"error": "x"}):
            monkeypatch.setattr(cs, "_console_orgs", lambda *a, bad=bad, **k: ("console-sk", bad))
            with pytest.raises(cs.ConsoleError, match="empty or unreadable"):
                cs._create_org(w.sw, SimpleNamespace(account="1", yes=True, no_login=False, chrome=None))
        assert made == []

    def test_claim_due_never_creates_an_org_on_an_empty_read(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        made = []
        monkeypatch.setattr(cs, "create_org", lambda *a, **k: made.append(1) or {})
        monkeypatch.setattr(cs, "_console_orgs", lambda *a, **k: ("console-sk", []))
        with pytest.raises(SystemExit):
            w.run()
        assert made == [] and w.linked == []
        got = capsys.readouterr()
        assert "empty or unreadable" in got.out + got.err

    def test_the_command_will_not_run_beside_a_claim_due(self, tmp_path, monkeypatch):
        w = self._no_org_world(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE})
        (tmp_path / cs._CLAIM_LOCK).write_text("12345")
        monkeypatch.setattr(cs, "_lock_is_stale", lambda path: False)
        with pytest.raises(cs.ConsoleError, match="claim-due is running"):
            cs._create_org(w.sw, SimpleNamespace(account="1", yes=True, no_login=False, chrome=None))
        assert w.orgs_made == []

    def test_the_click_target_matches_the_whole_label_only(self):
        # "Individual" must not hit e.g. "Individual or team? Learn more".
        assert "=== text" in cs._EXACT_TARGETS_JS and "includes" not in cs._EXACT_TARGETS_JS

