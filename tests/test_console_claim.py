"""aswap console: linking through the Billing page, ``--org auto`` and ``claim-due``.

No real key or session is used anywhere here: every secret is a made-up
string, and the tests check that none of them reaches the terminal.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from claude_swap import billing_session as bs
from claude_swap import console as cs

CHAT_ORG = "chat-org-1"
API_ORG = "api-org-1"
FAKE_KEY = "sk-fake-not-a-real-key-TAIL"
FAKE_ADMIN = "fake-admin-bearer"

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
    ARGS = dict(label="cool", org="Own Org", expires_at="2027-01-06T17:40:00Z", grant_usd=200.0)

    def test_no_admin_key_is_pending_and_sends_nothing(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {}, seen)
        for name in cs._ADMIN_KEY_ENVS:
            monkeypatch.delenv(name, raising=False)
        assert cs.push_paid_key(FAKE_KEY, **self.ARGS)[0] == "pending"
        assert seen == []

    def test_the_body_and_bearer_the_route_expects(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {"/api/admin/paid-keys": (201, {"ok": True})}, seen)
        monkeypatch.delenv("ORF_ADMIN_KEY", raising=False)
        monkeypatch.setenv("PROD_ADMIN_API_KEY", FAKE_ADMIN)
        assert cs.push_paid_key(FAKE_KEY, **self.ARGS)[0] == "pushed"
        (sent,) = seen
        assert sent["url"] == "https://proxyai.devino.ca/api/admin/paid-keys"
        assert sent["headers"]["Authorization"] == f"Bearer {FAKE_ADMIN}"
        assert sent["body"] == {"key": FAKE_KEY, "label": "cool", "org": "Own Org",
                                "expires_at": "2027-01-06T17:40:00Z", "grant_usd": 200.0}

    def test_orf_admin_key_wins_over_the_prod_name(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {"/api/admin/paid-keys": (200, {})}, seen)
        monkeypatch.setenv("ORF_ADMIN_KEY", "first")
        monkeypatch.setenv("PROD_ADMIN_API_KEY", "second")
        cs.push_paid_key(FAKE_KEY, **self.ARGS)
        assert seen[0]["headers"]["Authorization"] == "Bearer first"

    def test_404_is_a_route_not_deployed_yet(self, monkeypatch):
        _serve(monkeypatch, {"/api/admin/paid-keys": (404, "<html>not found</html>")}, [])
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        result, why = cs.push_paid_key(FAKE_KEY, **self.ARGS)
        assert result == "pending" and "404" in why

    @pytest.mark.parametrize(("status", "body"), [(401, '{"error": {"code": "bad_admin_key"}}'), (500, "boom")])
    def test_other_errors_fail_without_echoing_anything(self, monkeypatch, status, body):
        _serve(monkeypatch, {"/api/admin/paid-keys": (status, body)}, [])
        monkeypatch.setenv("ORF_ADMIN_KEY", FAKE_ADMIN)
        result, why = cs.push_paid_key(FAKE_KEY, **self.ARGS)
        assert result == "failed" and str(status) in why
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
                 proxy=(201, {"ok": True}), console_session=True):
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
            self.keys.append(cs.ApiKey(id="apikey_new", name=name, last4=FAKE_KEY[-4:], created_at=None,
                                       status="active", workspace_id="default"))
            return {"id": "apikey_new", "raw_key": FAKE_KEY}

        def dpapi_encrypt_key(raw, name):
            self.dpapi[name] = raw
            (dpapi_dir / f"{name}.dpapi").write_bytes(b"ciphertext")
            return dpapi_dir / f"{name}.dpapi"

        def http(url, headers, timeout, body=None):
            self.pushed.append(json.loads(body))
            status, payload = self.proxy
            return status, payload if isinstance(payload, str) else json.dumps(payload)

        monkeypatch.setattr(cs, "fetch_credit_link", fetch_credit_link)
        monkeypatch.setattr(cs, "_console_orgs", console_orgs)
        monkeypatch.setattr(cs, "send_link", send_link)
        monkeypatch.setattr(cs, "read_org", read_org)
        monkeypatch.setattr(cs, "create_key", create_key)
        monkeypatch.setattr(cs, "dpapi_encrypt_key", dpapi_encrypt_key)
        monkeypatch.setattr(cs, "dpapi_decrypt_key", lambda name: self.dpapi[name])
        monkeypatch.setattr(bs, "_http_get", http)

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
        assert w.pushed == [{"key": FAKE_KEY, "label": "cool", "org": "Own Org",
                             "expires_at": "2027-01-06T17:40:00Z", "grant_usd": 200.0}]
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
        w.proxy = (200, {"ok": True})
        w.run()
        assert (len(w.linked), len(w.created), len(w.pushed)) == (1, 1, 2)
        assert w.claims()["cool@x.com"]["pushed"] is True
        assert "proxy: pushed" in capsys.readouterr().out.splitlines()[-1]

    def test_a_refused_push_fails_the_run_but_keeps_the_key_for_the_next(self, tmp_path, monkeypatch, capsys):
        w = _World(tmp_path, monkeypatch, {"cool@x.com": ELIGIBLE}, proxy=(500, "boom"))
        with pytest.raises(SystemExit):
            w.run()
        assert "FAILED: proxy: push failed, proxy HTTP 500" in capsys.readouterr().err
        assert w.claims()["cool@x.com"]["keySha8"] and not w.claims()["cool@x.com"].get("pushed")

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

    def test_a_lock_left_by_a_killed_run_expires(self, tmp_path):
        import os

        lock = tmp_path / cs._CLAIM_LOCK
        lock.write_text("1")
        old = lock.stat().st_mtime - cs._CLAIM_LOCK_STALE_S - 60
        os.utime(lock, (old, old))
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
