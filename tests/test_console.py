"""aswap console: claude.ai credit link, Console reads, keys, sign-in wiring."""

from __future__ import annotations

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from claude_swap import billing_session as bs
from claude_swap import console as cs
from claude_swap import endpoints, inbox

CHAT_ORG = "chat-org-1"
API_ORG = "api-org-1"

# Shapes captured from the real pages on 2026-11-30 (ids and amounts kept,
# nothing secret in them).
LINKED = {
    "status": "linked",
    "link": {"console_org": {"id": API_ORG, "name": "amin's Individual Org"},
             "linked_at": "2026-11-27T14:05:57.965699Z"},
    "monthly_credit_usd": "200.00", "team_pool": None, "next_grant_at": "2026-12-08T04:20:22Z",
    "grant_due": False, "grants_held_reason": None, "granted_total_usd": "200.00", "grant_count": 1,
    "last_grant": {"period_start": "2026-11-06", "period_start_at": "2026-11-06T22:20:22Z",
                   "grant_kind": "cycle", "amount_usd": "200.00"},
    "can_change": False, "terms": None, "pending_link": None, "candidates": None,
}
INELIGIBLE = {"status": "ineligible", "reason": "tenure_pending", "eligible_from": "2026-12-07T12:41:50Z"}
ELIGIBLE = {
    "status": "eligible",
    "candidates": [{"id": API_ORG, "name": "New Org", "reason": None},
                   {"id": "api-org-2", "name": "Taken Org", "reason": "already_linked"}],
    "terms": {"version": "2026-10-01"},
}
CREDITS = {
    "amount": 20000, "currency": "USD", "tranches": [],
    "promo_tranches": [{
        "remaining_amount_minor_units": 19999, "currency": "USD",
        "expires_at": "2026-12-09T00:00:00Z", "shown_expires_at": "2026-12-06T22:20:22Z",
        "granted_amount_minor_units": 20000, "granted_at": "2026-11-27T14:06:02.504000Z",
        "program_id": "subscription_api_credit", "name": "API credit (Ultra)", "id": "t1",
    }],
}
KEYS = {"data": [{
    "id": "apikey_01", "type": "api_key", "name": "proxy-ai-credit", "workspace_id": "default",
    "created_at": "2026-11-27T14:09:12.383067Z", "partial_key_hint": "sk-ant-api03-AbC...cgAA",
    "status": "active",
}], "next_page": None}


class TestParsing:
    def test_a_linked_credit(self):
        c = cs.parse_credit_link(LINKED)
        assert c.status == "linked"
        assert (c.console_org_id, c.console_org_name) == (API_ORG, "amin's Individual Org")
        assert c.monthly_credit_usd == "200.00"
        assert c.next_grant_at == "2026-12-08T04:20:22Z"
        assert c.last_grant_usd == "200.00" and c.last_grant_at == "2026-11-06T22:20:22Z"

    def test_not_eligible_yet_says_why_and_until_when(self):
        c = cs.parse_credit_link(INELIGIBLE)
        assert (c.status, c.reason, c.eligible_from) == ("ineligible", "tenure_pending", "2026-12-07T12:41:50Z")
        assert "until 2026-12-07 12:41Z" in cs._credit_text(c, None)

    def test_eligible_keeps_candidates_and_terms(self):
        c = cs.parse_credit_link(ELIGIBLE)
        assert c.terms_version == "2026-10-01"
        assert [x["id"] for x in c.candidates] == [API_ORG, "api-org-2"]
        assert c.candidates[1]["reason"] == "already_linked"

    def test_held_grants_are_shown(self):
        c = cs.parse_credit_link(dict(LINKED, grants_held_reason="subscription_not_active",
                                      monthly_credit_usd=None, next_grant_at=None))
        assert "grants held: subscription_not_active" in cs._credit_text(c, None)

    def test_garbage_is_unknown(self):
        assert cs.parse_credit_link(["x"]).status == "unknown"
        assert cs.parse_credit_link({"no": "status"}).status == "unknown"

    def test_grants_use_the_expiry_the_console_shows(self):
        balance, grants = cs.parse_grants(CREDITS)
        assert balance == 200.0
        (g,) = grants
        assert g.name == "API credit (Ultra)" and g.kind == "promo"
        assert (g.remaining_usd, g.granted_usd) == (199.99, 200.0)
        assert g.expires_at == "2026-12-06T22:20:22Z"
        assert g.hard_expires_at == "2026-12-09T00:00:00Z"
        assert g.granted_at == "2026-11-27T14:06:02.504000Z"

    def test_no_credit(self):
        assert cs.parse_grants({"amount": 0, "tranches": [], "promo_tranches": []}) == (0.0, ())
        assert cs.parse_grants(None) == (None, ())

    def test_keys_keep_only_the_last_four(self):
        (k,) = cs.parse_keys(KEYS)
        assert (k.id, k.name, k.last4, k.status) == ("apikey_01", "proxy-ai-credit", "cgAA", "active")
        assert "AbC" not in json.dumps(cs.AccountConsole("1", "a@x", orgs=[cs.ConsoleOrg(
            "o", "n", 0.0, (), (), 0, None, (k,))]).to_dict())

    @pytest.mark.parametrize(("tier", "extra", "name"), [
        ("default_claude_max_20x", {}, "Ultra"),
        ("default_claude_max_5x", {}, "Max"),
        ("default_raven", {"raven_type": "team"}, "Team"),
        ("default_claude_pro", {}, "Pro"),
        ("default_claude_ai", {}, "Free"),
    ])
    def test_plan_names_follow_the_billing_page(self, tier, extra, name):
        assert cs.plan_name({"rate_limit_tier": tier, **extra}) == name

    def test_api_orgs_are_the_ones_with_the_api_capability(self):
        orgs = [{"uuid": "c", "capabilities": ["chat", "claude_max"]},
                {"uuid": API_ORG, "capabilities": ["api", "api_individual"]}]
        assert [o["uuid"] for o in cs.api_orgs(orgs)] == [API_ORG]


def _serve(monkeypatch, routes: dict, seen: list):
    """Fake ``_http_get``: ``routes`` maps a path (no host) to (status, body)."""

    def fake(url, headers, timeout, body=None):
        seen.append({"url": url, "headers": headers, "body": json.loads(body) if body else None})
        for path, answer in routes.items():
            if url.endswith(path):
                status, payload = answer
                return status, payload if isinstance(payload, str) else json.dumps(payload)
        return 404, "{}"

    monkeypatch.setattr(bs, "_http_get", fake)


class TestConsoleHttp:
    def test_requests_go_to_the_console_with_its_session(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {"/api/organizations": (200, [{"uuid": API_ORG}])}, seen)
        assert cs.fetch_console_orgs("console-sk") == [{"uuid": API_ORG}]
        assert seen[0]["url"] == "https://platform.claude.com/api/organizations"
        assert seen[0]["headers"]["Cookie"] == "sessionKey=console-sk"

    def test_override_moves_the_console(self, monkeypatch):
        seen: list = []
        monkeypatch.setenv(endpoints.CONSOLE_BASE_ENV, "http://127.0.0.1:9")
        _serve(monkeypatch, {"/api/organizations": (200, [])}, seen)
        cs.fetch_console_orgs("sk")
        assert seen[0]["url"] == "http://127.0.0.1:9/api/organizations"

    def test_a_claude_ai_session_on_a_console_org_is_permission_denied(self, monkeypatch):
        _serve(monkeypatch, {"/api/organizations": (403, '{"error":{"type":"permission_error"}}')}, [])
        with pytest.raises(bs.PermissionDenied, match="Claude Console"):
            cs.fetch_console_orgs("sk")

    def test_a_login_page_is_an_expired_session(self, monkeypatch):
        _serve(monkeypatch, {"/api/organizations": (200, "<html>login</html>")}, [])
        with pytest.raises(bs.SessionExpired):
            cs.fetch_console_orgs("sk")

    def test_read_org_gathers_everything(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {
            f"/api/organizations/{API_ORG}/prepaid/credits": (200, CREDITS),
            f"/api/organizations/{API_ORG}/credit_offers?kind=api_credit_claim":
                (200, {"offers": [{"name": "Claim $5"}]}),
            f"/api/organizations/{API_ORG}/payment_methods": (200, {"payment_methods": []}),
            f"/api/organizations/{API_ORG}/prepaid/auto_recharge": (200, {"status": "disabled"}),
            "include_archived=false": (200, KEYS),
        }, seen)
        org = cs.read_org("sk", {"uuid": API_ORG, "name": "Org"})
        assert org.balance_usd == 200.0 and org.grants[0].remaining_usd == 199.99
        assert org.offers == ("Claim $5",)
        assert (org.payment_methods, org.auto_reload) == (0, "disabled")
        assert org.keys[0].last4 == "cgAA"
        assert all(s["body"] is None for s in seen), "status only reads"

    def test_a_created_key_must_carry_its_value(self):
        assert cs.parse_created_key({"id": "k", "raw_key": "sk-x"})["id"] == "k"
        for bad in ({"id": "k"}, {"raw_key": ""}, None):
            with pytest.raises(cs.ConsoleError, match="no raw_key"):
                cs.parse_created_key(bad)

    def test_only_the_key_create_request_is_watched(self):
        base = f"https://platform.claude.com/api/console/organizations/{API_ORG}"
        assert cs._is_create_request("POST", base + "/api_keys")
        assert cs._is_create_request("POST", base + "/workspaces/default/api_keys")
        assert not cs._is_create_request("GET", base + "/api_keys?limit=1000")
        assert not cs._is_create_request("POST", base + "/workspaces/default/api_keys/apikey_1")

    def test_a_direct_create_is_refused_without_attestation(self):
        body = json.dumps({"type": "error", "error": {"type": "invalid_request_error",
                           "details": {"error_code": "missing_client_attestation"}}})
        assert bs.error_code(body) == "missing_client_attestation"
        with pytest.raises(bs.BillingSessionError, match="missing_client_attestation"):
            bs.parse_response(400, body, "/x", site="Claude Console")

    def test_error_codes_never_carry_free_text(self):
        assert bs.error_code('{"error": {"type": "Some free text with spaces"}}') is None
        assert bs.error_code("<html>") is None

    def test_archive_key_is_the_pages_delete(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {"/workspaces/default/api_keys/apikey_9": (200, {"status": "archived"})}, seen)
        cs.archive_key("sk", API_ORG, "apikey_9")
        assert seen[0]["url"].endswith(f"/api/console/organizations/{API_ORG}/workspaces/default/api_keys/apikey_9")
        assert seen[0]["body"] == {"status": "archived"}


class TestClaudeAiSide:
    def test_credit_link_is_read_with_the_claude_ai_session(self, monkeypatch):
        seen: list = []
        _serve(monkeypatch, {"include_candidates=false": (200, LINKED)}, seen)
        assert cs.fetch_credit_link("web-sk", CHAT_ORG).status == "linked"
        assert seen[0]["url"] == (f"https://claude.ai/api/quirky-lollipop/link-state"
                                  f"?organization_uuid={CHAT_ORG}&include_candidates=false")

    def test_link_request_body(self):
        path, body = cs.link_request(CHAT_ORG, API_ORG, "2026-10-01")
        assert path == f"/api/quirky-lollipop/link?organization_uuid={CHAT_ORG}"
        assert body == {"console_org_id": API_ORG, "terms_version": "2026-10-01"}


class TestKeyFile:
    def test_written_once_user_only_and_never_overwritten(self, tmp_path, monkeypatch):
        restricted = []
        monkeypatch.setattr(cs, "_restrict_to_user", restricted.append)
        out = tmp_path / "k.txt"
        cs.write_key_file(out, "sk-ant-api03-SECRET-wxyz")
        assert out.read_text() == "sk-ant-api03-SECRET-wxyz"
        assert restricted == [out]
        with pytest.raises(cs.ConsoleError, match="never overwritten"):
            cs.write_key_file(out, "other")
        assert out.read_text() == "sk-ant-api03-SECRET-wxyz"

    @pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
    def test_posix_mode_is_0600(self, tmp_path):
        out = tmp_path / "k.txt"
        cs.write_key_file(out, "x")
        assert (out.stat().st_mode & 0o777) == 0o600

    def test_fingerprint_is_sha256_prefix(self):
        import hashlib

        assert cs.key_fingerprint("abc") == hashlib.sha256(b"abc").hexdigest()[:8]


class TestSessions:
    def test_console_sessions_live_in_their_own_file(self, tmp_path):
        store = cs.session_store(tmp_path)
        store.put(("a@x.com", ""), "console-sk")
        assert store.path.name == "console_sessions.json"
        assert bs.SessionStore(tmp_path).get(("a@x.com", "")) is None
        assert store.get(("a@x.com", ""))["sessionKey"] == "console-sk"

    def test_an_expired_session_is_marked_and_reported_without_login(self, tmp_path, monkeypatch):
        cs.session_store(tmp_path).put(("a@x.com", ""), "dead")
        monkeypatch.setattr(cs, "fetch_console_orgs", lambda k: (_ for _ in ()).throw(bs.SessionExpired("x")))
        assert cs._console_orgs(tmp_path, "a@x.com", auto_login=False) == (None, "session expired (aswap login a@x.com -c)")
        assert cs.session_store(tmp_path).get(("a@x.com", ""))["status"] == "expired"

    def test_a_missing_session_signs_in_when_allowed(self, tmp_path, monkeypatch):
        calls = []

        def fake_login(root, email, **kw):
            calls.append(email)
            cs.session_store(root).put(("a@x.com", ""), "fresh")
            return "fresh"

        monkeypatch.setattr(cs, "login", fake_login)
        monkeypatch.setattr(cs, "fetch_console_orgs", lambda k: [{"uuid": API_ORG, "capabilities": ["api"]}])
        assert cs._console_orgs(tmp_path, "a@x.com", auto_login=False) == (None, "no session (aswap login a@x.com -c)")
        key, orgs = cs._console_orgs(tmp_path, "a@x.com", auto_login=True)
        assert (key, calls) == ("fresh", ["a@x.com"])

    def test_login_uses_the_hands_free_path_with_the_console_site(self, tmp_path, monkeypatch):
        seen = {}

        def fake_capture(identity, root, **kw):
            seen.update(identity=identity, **kw)
            return "console-sk"

        monkeypatch.setattr(bs, "capture_session", fake_capture)
        assert cs.login(tmp_path, "a@x.com") == "console-sk"
        site = seen["site"]
        assert seen["strict"] is True and seen["identity"] == ("a@x.com", "")
        assert site.link_host == inbox.CONSOLE_HOST and site.cookie_domain == "platform.claude.com"
        assert site.continue_button == "button[data-testid=continue]"
        assert site.profile(tmp_path, "a@x.com") != bs.profile_dir(tmp_path, "a@x.com")
        assert cs.session_store(tmp_path).get(("a@x.com", ""))["sessionKey"] == "console-sk"

    def test_the_session_cookie_is_read_for_its_own_site(self):
        cookies = [{"name": "sessionKey", "value": "web", "domain": ".claude.ai"},
                   {"name": "sessionKey", "value": "console", "domain": ".platform.claude.com"}]
        assert bs._session_cookie(cookies) == "web"
        assert bs._session_cookie(cookies, "platform.claude.com") == "console"


def _sw(tmp_path, web_key: str | None = "web-sk"):
    sessions = bs.SessionStore(tmp_path)
    if web_key:
        sessions.put(("a@x.com", CHAT_ORG), web_key)
    return SimpleNamespace(
        backup_dir=tmp_path, _sessions=sessions,
        resolve_account=lambda a: ("7", "a@x.com", CHAT_ORG),
    )


class TestLinkCredit:
    def _args(self, **kw):
        return SimpleNamespace(account="7", org=API_ORG, yes=False, **kw)

    def test_dry_run_shows_the_request_and_sends_nothing(self, tmp_path, monkeypatch, capsys):
        seen: list = []
        _serve(monkeypatch, {"include_candidates=true": (200, ELIGIBLE)}, seen)
        cs._link_credit(_sw(tmp_path), self._args())
        out = capsys.readouterr().out
        assert "New Org" in out and "PERMANENT" in out
        assert f"POST https://claude.ai/api/quirky-lollipop/link?organization_uuid={CHAT_ORG}" in out
        assert '"terms_version": "2026-10-01"' in out
        assert "web-sk" not in out and "<redacted>" in out
        assert all(s["body"] is None for s in seen), "a dry run never posts"

    def test_yes_posts_the_same_body(self, tmp_path, monkeypatch, capsys):
        seen: list = []
        _serve(monkeypatch, {
            "include_candidates=true": (200, ELIGIBLE),
            "include_candidates=false": (200, LINKED),  # the read that confirms the link
            f"/api/quirky-lollipop/link?organization_uuid={CHAT_ORG}": (200, {"state": LINKED}),
        }, seen)
        cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))
        posts = [s for s in seen if s["body"] is not None]
        assert [p["body"] for p in posts] == [{"console_org_id": API_ORG, "terms_version": "2026-10-01"}]
        assert "linked: linked to amin's Individual Org" in capsys.readouterr().out

    def test_an_org_that_is_not_a_free_candidate_is_refused(self, tmp_path, monkeypatch):
        _serve(monkeypatch, {"include_candidates=true": (200, ELIGIBLE)}, [])
        with pytest.raises(cs.ConsoleError, match="already_linked"):
            cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org="api-org-2", yes=True))
        with pytest.raises(cs.ConsoleError, match="not one of"):
            cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org="nope", yes=True))

    @pytest.mark.parametrize(("state", "match"), [(LINKED, "already linked"), (INELIGIBLE, "tenure_pending")])
    def test_linked_or_ineligible_is_refused(self, tmp_path, monkeypatch, state, match):
        seen: list = []
        _serve(monkeypatch, {"include_candidates=true": (200, state)}, seen)
        with pytest.raises(cs.ConsoleError, match=match):
            cs._link_credit(_sw(tmp_path), SimpleNamespace(account="7", org=API_ORG, yes=True))
        assert all(s["body"] is None for s in seen)

    def test_no_claude_ai_session_names_the_next_step(self, tmp_path):
        with pytest.raises(cs.ConsoleError, match="aswap login 7 --auto"):
            cs._link_credit(_sw(tmp_path, web_key=None), self._args())


class TestStatus:
    def test_an_account_without_a_console_org_says_onboarding(self, tmp_path, monkeypatch):
        cs.session_store(tmp_path).put(("a@x.com", ""), "console-sk")
        _serve(monkeypatch, {
            "include_candidates=false": (200, INELIGIBLE),
            "/api/organizations": (200, [{"uuid": "c", "capabilities": ["chat"],
                                          "rate_limit_tier": "default_claude_max_5x"}]),
        }, [])
        a = cs._read_account(_sw(tmp_path), "7", "a@x.com", CHAT_ORG, console=True, auto_login=False)
        assert a.console == "no console org / onboarding not done"
        assert a.credit.reason == "tenure_pending"

    def test_create_key_refuses_an_existing_out_file(self, tmp_path):
        out = tmp_path / "exists"
        out.write_text("keep")
        args = SimpleNamespace(account="7", out=str(out), name="n", org=None, no_login=True, chrome=None)
        with pytest.raises(cs.ConsoleError, match="never overwritten"):
            cs._create_key(_sw(tmp_path), args)
        assert out.read_text() == "keep"


API_ORGS = [{"uuid": API_ORG, "name": "amin's Individual Org", "capabilities": ["api"]}]


class TestReviewFixes:
    """Each pins one finding of the independent review (2026-11-30)."""

    def _create_args(self, out, **kw):
        base = dict(account="7", out=str(out), name="orf-test", org=API_ORG, no_login=True, chrome=None)
        base.update(kw)
        return SimpleNamespace(**base)

    def test_an_unwritable_out_path_fails_before_any_key_is_made(self, tmp_path, monkeypatch):
        made = []
        monkeypatch.setattr(cs, "_session_for", lambda sw, email, args: ("console-sk", API_ORGS))
        monkeypatch.setattr(cs, "create_key", lambda *a, **k: made.append(1))
        with pytest.raises(cs.ConsoleError, match="cannot create"):
            cs._create_key(_sw(tmp_path), self._create_args(tmp_path / "missing" / "k.txt"))
        assert made == [], "no key may exist when its file cannot be written"

    def test_a_failed_create_removes_the_reserved_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cs, "_restrict_to_user", lambda path: None)
        monkeypatch.setattr(cs, "_session_for", lambda sw, email, args: ("console-sk", API_ORGS))

        def refuse(*a, **k):
            raise cs.KeyRefused("the Console refused the key (400)")

        monkeypatch.setattr(cs, "create_key", refuse)
        out = tmp_path / "k.txt"
        with pytest.raises(cs.KeyRefused):
            cs._create_key(_sw(tmp_path), self._create_args(out))
        assert not out.exists()

    def test_create_with_org_needs_no_claude_ai_session_and_never_shows_the_key(
            self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(cs, "_restrict_to_user", lambda path: None)
        monkeypatch.setattr(cs, "_session_for", lambda sw, email, args: ("console-sk", API_ORGS))
        monkeypatch.setattr(cs, "create_key", lambda *a, **k: {
            "id": "apikey_9", "raw_key": "sk-ant-api03-SECRET-wxyz", "expires_at": None})
        monkeypatch.setattr(cs, "fetch_credit_link", lambda *a, **k: pytest.fail("not needed with --org"))
        out = tmp_path / "k.txt"
        cs._create_key(_sw(tmp_path, web_key=None), self._create_args(out))
        printed = capsys.readouterr()
        assert "wxyz" in printed.out and "SECRET" not in printed.out + printed.err
        assert out.read_text() == "sk-ant-api03-SECRET-wxyz"

    def test_revoke_refuses_a_name_two_keys_share(self, tmp_path, monkeypatch):
        seen: list = []
        dup = dict(KEYS["data"][0], name="dup")
        _serve(monkeypatch, {"include_archived=false": (200, {"data": [
            dict(dup, id="apikey_a"), dict(dup, id="apikey_b", partial_key_hint="sk-ant-api03-x...zzAA")]})}, seen)
        monkeypatch.setattr(cs, "_session_for", lambda sw, email, args: ("console-sk", API_ORGS))
        args = SimpleNamespace(account="7", key="dup", org=None, yes=True, no_login=True, chrome=None)
        with pytest.raises(cs.ConsoleError, match="several keys.*apikey_a.*apikey_b"):
            cs._revoke_key(_sw(tmp_path), args)
        assert all(s["body"] is None for s in seen), "nothing may be deleted"

    def test_revoke_without_yes_only_says_what_it_would_delete(self, tmp_path, monkeypatch, capsys):
        seen: list = []
        _serve(monkeypatch, {"include_archived=false": (200, KEYS)}, seen)
        monkeypatch.setattr(cs, "_session_for", lambda sw, email, args: ("console-sk", API_ORGS))
        args = SimpleNamespace(account="7", key="proxy-ai-credit", org=None, yes=False, no_login=True, chrome=None)
        cs._revoke_key(_sw(tmp_path), args)
        assert "would delete key proxy-ai-credit" in capsys.readouterr().out
        assert all(s["body"] is None for s in seen)

    def test_status_stops_signing_in_after_a_human_check(self, tmp_path, monkeypatch):
        calls = []

        def fake_read(sw, num, email, org, *, console, auto_login, chrome=None, out=print, walls=None):
            if console:
                calls.append(auto_login)
                if walls is not None and len(calls) == 1:
                    walls.append(bs.WALL_CAPTCHA)
            return cs.AccountConsole(number=num, email=email)

        monkeypatch.setattr(cs, "_read_account", fake_read)
        monkeypatch.setattr(cs, "_accounts", lambda sw, wanted: [(n, f"{n}@x.com", "o") for n in ("1", "2", "3")])
        monkeypatch.setattr(cs.time, "sleep", lambda s: None)
        args = SimpleNamespace(accounts=["1", "2", "3"], no_login=False, json=True, chrome=None)
        cs._status(_sw(tmp_path), args)
        assert calls == [True, False, False]

    @pytest.mark.parametrize("answer", [(500, "{}"), (404, "{}"), (200, "[]")])
    def test_an_unread_console_email_never_passes_as_the_right_account(self, monkeypatch, answer):
        _serve(monkeypatch, {"/api/account": answer}, [])
        assert cs.fetch_console_email("console-sk") == ""

    def test_a_404_at_the_cli_is_an_error_line_not_a_traceback(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(cs, "_switcher", lambda debug: _sw(tmp_path))

        def gone(sw, args):
            raise FileNotFoundError("/api/console/organizations/x/api_keys")

        monkeypatch.setattr(cs, "_status", gone)
        with pytest.raises(SystemExit):
            cs.console_command(["status"])
        assert "not found" in capsys.readouterr().err


class TestExpiryWarning:
    def _grant(self, iso: str | None, remaining: float = 199.0) -> cs.CreditGrant:
        return cs.CreditGrant(
            name="API credit (Ultra)", remaining_usd=remaining, granted_usd=200.0,
            expires_at=iso, granted_at="2026-11-01T00:00:00Z", kind="promo",
        )

    def test_no_warning_when_distant(self):
        assert cs.expiry_warning(self._grant("2099-12-31T23:59:59Z")) is None

    def test_warning_within_24h(self, monkeypatch):
        from datetime import datetime, timedelta, timezone

        future = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()
        w = cs.expiry_warning(self._grant(future))
        assert w is not None and w.startswith("WARNING:")

    def test_critical_within_8h(self, monkeypatch):
        from datetime import datetime, timedelta, timezone

        future = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
        w = cs.expiry_warning(self._grant(future))
        assert w is not None and w.startswith("CRITICAL:")

    def test_expired_is_flagged(self):
        assert cs.expiry_warning(self._grant("2020-01-01T00:00:00Z")) == "EXPIRED"

    def test_none_expiry_is_no_warning(self):
        assert cs.expiry_warning(self._grant(None)) is None

    def test_expiry_hours_returns_negative_for_past(self):
        h = cs.expiry_hours("2020-01-01T00:00:00Z")
        assert h is not None and h < 0

    def test_expiry_hours_none_on_bad_input(self):
        assert cs.expiry_hours(None) is None
        assert cs.expiry_hours("") is None


class TestExtractKeys:
    def _args(self, tmp_path, **kw):
        base = dict(accounts=[], dir=None, prefix="orf-", force=False,
                    json=False, no_login=True, chrome=None)
        base.update(kw)
        return SimpleNamespace(**base)

    def _make_org(self, with_key=True, balance=199.0):
        keys = (cs.ApiKey(id="k1", name="orf-test", last4="wxyz",
                          created_at="2026-11-30T00:00:00Z", status="active",
                          workspace_id="default"),) if with_key else ()
        grants = (cs.CreditGrant(
            name="API credit (Ultra)", remaining_usd=balance, granted_usd=200.0,
            expires_at="2099-12-31T00:00:00Z", granted_at="2026-11-01T00:00:00Z",
            kind="promo"),) if balance > 0 else ()
        return cs.ConsoleOrg(
            uuid=API_ORG, name="Org", balance_usd=balance,
            grants=grants, offers=(), payment_methods=0, auto_reload="disabled",
            keys=keys)

    def test_shows_existing_keys_without_creating(self, tmp_path, monkeypatch, capsys):
        org = self._make_org(with_key=True)
        acct = cs.AccountConsole(number="7", email="a@x.com", plan="Ultra",
                                 console="ok", orgs=[org])
        monkeypatch.setattr(cs, "_accounts", lambda sw, wanted: [("7", "a@x.com", CHAT_ORG)])
        monkeypatch.setattr(cs, "_read_account", lambda *a, **k: acct)
        created = []
        monkeypatch.setattr(cs, "create_key", lambda *a, **k: created.append(1))
        cs._extract_keys(_sw(tmp_path), self._args(tmp_path))
        assert created == []
        assert "already has key" in capsys.readouterr().out

    def test_says_needs_key_without_dir(self, tmp_path, monkeypatch, capsys):
        org = self._make_org(with_key=False)
        acct = cs.AccountConsole(number="7", email="a@x.com", plan="Ultra",
                                 console="ok", orgs=[org])
        monkeypatch.setattr(cs, "_accounts", lambda sw, wanted: [("7", "a@x.com", CHAT_ORG)])
        monkeypatch.setattr(cs, "_read_account", lambda *a, **k: acct)
        cs._extract_keys(_sw(tmp_path), self._args(tmp_path))
        out = capsys.readouterr().out
        assert "needs a key" in out and "--dir" in out

    def test_creates_key_with_dir(self, tmp_path, monkeypatch, capsys):
        org = self._make_org(with_key=False)
        acct = cs.AccountConsole(number="7", email="a@x.com", plan="Ultra",
                                 console="ok", orgs=[org])
        monkeypatch.setattr(cs, "_accounts", lambda sw, wanted: [("7", "a@x.com", CHAT_ORG)])
        monkeypatch.setattr(cs, "_read_account", lambda *a, **k: acct)
        monkeypatch.setattr(cs, "_session_for", lambda sw, email, args: ("console-sk", API_ORGS))
        monkeypatch.setattr(cs, "_restrict_to_user", lambda path: None)
        monkeypatch.setattr(cs, "create_key", lambda *a, **k: {
            "id": "k_new", "raw_key": "sk-ant-api03-TEST-abcd"})
        key_dir = tmp_path / "keys"
        cs._extract_keys(_sw(tmp_path), self._args(tmp_path, dir=str(key_dir)))
        out = capsys.readouterr().out
        assert "creating key" in out
        key_file = key_dir / "orf-a.key"
        assert key_file.exists()
        assert key_file.read_text() == "sk-ant-api03-TEST-abcd"
        assert "TEST" not in out and "abcd" in out

    def test_skips_zero_balance_orgs(self, tmp_path, monkeypatch, capsys):
        org = self._make_org(with_key=False, balance=0)
        acct = cs.AccountConsole(number="7", email="a@x.com", plan="Ultra",
                                 console="ok", orgs=[org])
        monkeypatch.setattr(cs, "_accounts", lambda sw, wanted: [("7", "a@x.com", CHAT_ORG)])
        monkeypatch.setattr(cs, "_read_account", lambda *a, **k: acct)
        created = []
        monkeypatch.setattr(cs, "create_key", lambda *a, **k: created.append(1))
        cs._extract_keys(_sw(tmp_path), self._args(tmp_path, dir=str(tmp_path / "keys")))
        assert created == []

    def test_expiry_alert_summary(self, tmp_path, monkeypatch, capsys):
        grant = cs.CreditGrant(
            name="Ultra", remaining_usd=50.0, granted_usd=200.0,
            expires_at="2020-01-01T00:00:00Z", granted_at="2026-11-01T00:00:00Z",
            kind="promo")
        org = cs.ConsoleOrg(
            uuid=API_ORG, name="Org", balance_usd=50.0,
            grants=(grant,), offers=(), payment_methods=0, auto_reload="disabled",
            keys=(cs.ApiKey(id="k1", name="k", last4="xxxx",
                            created_at="2026-01-01T00:00:00Z", status="active",
                            workspace_id="default"),))
        acct = cs.AccountConsole(number="7", email="a@x.com", plan="Ultra",
                                 console="ok", orgs=[org])
        monkeypatch.setattr(cs, "_accounts", lambda sw, wanted: [("7", "a@x.com", CHAT_ORG)])
        monkeypatch.setattr(cs, "_read_account", lambda *a, **k: acct)
        cs._extract_keys(_sw(tmp_path), self._args(tmp_path))
        out = capsys.readouterr()
        assert "EXPIRED" in out.err
        assert "$50.00" in out.err

    def test_json_mode_outputs_structured(self, tmp_path, monkeypatch, capsys):
        acct = cs.AccountConsole(number="7", email="a@x.com", console="not read")
        monkeypatch.setattr(cs, "_accounts", lambda sw, wanted: [("7", "a@x.com", CHAT_ORG)])
        monkeypatch.setattr(cs, "_read_account", lambda *a, **k: acct)
        cs._extract_keys(_sw(tmp_path), self._args(tmp_path, json=True))
        data = json.loads(capsys.readouterr().out)
        assert data["accounts"][0]["email"] == "a@x.com"


class TestExpiryWarnings:
    def test_expiry_hours_future(self):
        from datetime import datetime, timedelta, timezone

        future = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
        h = cs.expiry_hours(future)
        assert h is not None
        assert 4.9 < h < 5.1

    def test_expiry_hours_past(self):
        from datetime import datetime, timedelta, timezone

        past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        h = cs.expiry_hours(past)
        assert h is not None
        assert h < 0

    def test_expiry_hours_none_on_bad_input(self):
        assert cs.expiry_hours(None) is None
        assert cs.expiry_hours("not-a-date") is None
        assert cs.expiry_hours("") is None

    def test_expiry_warning_expired(self):
        g = cs.CreditGrant(name="x", remaining_usd=50, granted_usd=200,
                           expires_at="2020-01-01T00:00:00Z", granted_at=None, kind="promo")
        assert cs.expiry_warning(g) == "EXPIRED"

    def test_expiry_warning_critical(self):
        from datetime import datetime, timedelta, timezone

        soon = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
        g = cs.CreditGrant(name="x", remaining_usd=50, granted_usd=200,
                           expires_at=soon, granted_at=None, kind="promo")
        w = cs.expiry_warning(g)
        assert w is not None and w.startswith("CRITICAL")

    def test_expiry_warning_warn_24h(self):
        from datetime import datetime, timedelta, timezone

        later = (datetime.now(timezone.utc) + timedelta(hours=16)).isoformat()
        g = cs.CreditGrant(name="x", remaining_usd=50, granted_usd=200,
                           expires_at=later, granted_at=None, kind="promo")
        w = cs.expiry_warning(g)
        assert w is not None and w.startswith("WARNING")

    def test_expiry_warning_none_when_far(self):
        from datetime import datetime, timedelta, timezone

        far = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
        g = cs.CreditGrant(name="x", remaining_usd=50, granted_usd=200,
                           expires_at=far, granted_at=None, kind="promo")
        assert cs.expiry_warning(g) is None


class TestTimeLeft:
    def test_expired(self):
        assert cs._time_left(-1) == "expired"

    def test_minutes(self):
        assert cs._time_left(0.5) == "30m"

    def test_hours(self):
        assert cs._time_left(12) == "12h"

    def test_days(self):
        assert cs._time_left(72) == "3d"

    def test_none(self):
        assert cs._time_left(None) == "?"


class TestCreditDashboard:
    def test_shows_only_accounts_with_credit(self, tmp_path, monkeypatch, capsys):
        grant = cs.CreditGrant(
            name="Ultra", remaining_usd=199.0, granted_usd=200.0,
            expires_at="2027-01-01T00:00:00Z", granted_at="2026-12-01T00:00:00Z",
            kind="promo")
        org_with = cs.ConsoleOrg(
            uuid=API_ORG, name="Org", balance_usd=199.0,
            grants=(grant,), offers=(), payment_methods=0, auto_reload="disabled",
            keys=(cs.ApiKey(id="k1", name="orf-a", last4="abcd",
                            created_at="2026-01-01T00:00:00Z", status="active",
                            workspace_id="default"),))
        acct_with = cs.AccountConsole(number="3", email="a@x.com", plan="Ultra",
                                       console="ok", orgs=[org_with])
        acct_without = cs.AccountConsole(number="5", email="b@x.com", plan=None,
                                          console="ok", orgs=[])
        accounts = [("3", "a@x.com", CHAT_ORG), ("5", "b@x.com", "org2")]
        monkeypatch.setattr(cs, "_accounts", lambda sw, wanted: accounts)
        call_count = [0]
        def mock_read(sw, num, email, org, **kwargs):
            call_count[0] += 1
            return acct_with if email == "a@x.com" else acct_without
        monkeypatch.setattr(cs, "_read_account", mock_read)
        monkeypatch.setattr(cs, "session_store", lambda root: SimpleNamespace(get=lambda k: None))

        args = SimpleNamespace(accounts=[], json=False, no_login=True, chrome=None)
        cs._credit_dashboard(_sw(tmp_path), args)
        out = capsys.readouterr().out
        assert "a@x.com" in out
        assert "$199.00" in out
        assert "b@x.com" not in out

    def test_json_mode(self, tmp_path, monkeypatch, capsys):
        acct = cs.AccountConsole(number="3", email="a@x.com", console="not read")
        monkeypatch.setattr(cs, "_accounts", lambda sw, wanted: [("3", "a@x.com", CHAT_ORG)])
        monkeypatch.setattr(cs, "_read_account", lambda *a, **k: acct)
        monkeypatch.setattr(cs, "session_store", lambda root: SimpleNamespace(get=lambda k: None))

        args = SimpleNamespace(accounts=["3"], json=True, no_login=True, chrome=None)
        cs._credit_dashboard(_sw(tmp_path), args)
        data = json.loads(capsys.readouterr().out)
        assert "accounts" in data


class TestConsoleCommandCredit:
    def test_console_login_stub_still_exits_1(self):
        with pytest.raises(SystemExit) as exc:
            cs.console_command(["login", "1"])
        assert exc.value.code == 1

    def test_credit_subcommand_registered(self):
        with pytest.raises(SystemExit):
            cs.console_command(["credit", "--help"])


class TestDpapiEncrypt:
    @pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
    def test_dpapi_roundtrip(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cs, "_DPAPI_DIR", tmp_path)
        dest = cs.dpapi_encrypt_key("sk-ant-api03-TEST", "test-key")
        assert dest.exists()
        assert dest.suffix == ".dpapi"
        assert dest.read_bytes() != b"sk-ant-api03-TEST"
        got = cs.dpapi_decrypt_key("test-key")
        assert got == "sk-ant-api03-TEST"

    @pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
    def test_dpapi_file_is_convertto_securestring_compatible(self, tmp_path, monkeypatch):
        """Mirrors copy-secret.ps1 lines 13-15: Get-Content | ConvertTo-SecureString,
        then PtrToStringBSTR to recover the plaintext."""
        monkeypatch.setattr(cs, "_DPAPI_DIR", tmp_path)
        cs.dpapi_encrypt_key("roundtrip-test-value", "compat-key")
        path = str(tmp_path / "compat-key.dpapi").replace("'", "''")
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "$ErrorActionPreference = 'Stop'; "
             "$env:PSModulePath = \"$env:USERPROFILE\\Documents\\WindowsPowerShell\\Modules;"
             "$env:ProgramFiles\\WindowsPowerShell\\Modules;$PSHOME\\Modules\"; "
             f"$ss = (Get-Content '{path}' -Raw).Trim() | ConvertTo-SecureString; "
             "$p = [Runtime.InteropServices.Marshal]::PtrToStringBSTR("
             "[Runtime.InteropServices.Marshal]::SecureStringToBSTR($ss)); "
             "[Console]::Out.Write($p)"],
            capture_output=True, text=True, timeout=10)
        assert r.returncode == 0, f"ConvertTo-SecureString failed: {r.stderr}"
        assert r.stdout == "roundtrip-test-value"

    @pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
    def test_failed_encrypt_raises_and_leaves_no_file(self, tmp_path, monkeypatch):
        """A broken encryption must raise and clean up the partial file."""
        monkeypatch.setattr(cs, "_DPAPI_DIR", tmp_path)
        original_run = subprocess.run

        call_count = [0]
        def sabotaged_run(cmd, **kw):
            call_count[0] += 1
            if call_count[0] == 1:
                r = original_run(cmd, **kw)
                (tmp_path / "bad.dpapi").write_bytes(b"\xff\xfe\x00")
                return r
            return original_run(cmd, **kw)

        monkeypatch.setattr(subprocess, "run", sabotaged_run)
        with pytest.raises(Exception):
            cs.dpapi_encrypt_key("sk-ant-api03-TEST", "bad")
        assert not (tmp_path / "bad.dpapi").exists(), "partial file must be cleaned up"

    @pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
    def test_old_raw_protecteddata_format_readable(self, tmp_path, monkeypatch):
        """Old files written with ProtectedData.Protect (raw bytes) are still readable."""
        monkeypatch.setattr(cs, "_DPAPI_DIR", tmp_path)
        secret = "sk-ant-api03-OLD-FORMAT-TEST"
        escaped = str(tmp_path / "old-key.dpapi").replace("'", "''")
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "$ErrorActionPreference = 'Stop'; "
             "Add-Type -AssemblyName System.Security; "
             "$bytes = [Text.Encoding]::UTF8.GetBytes($input); "
             "$enc = [Security.Cryptography.ProtectedData]::Protect("
             "$bytes, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser); "
             f"[IO.File]::WriteAllBytes('{escaped}', $enc)"],
            input=secret, capture_output=True, text=True, timeout=10)
        assert r.returncode == 0, f"old-format write failed: {r.stderr}"
        got = cs.dpapi_decrypt_key("old-key")
        assert got == secret

    @pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
    def test_key_never_in_subprocess_argv_or_env(self, tmp_path, monkeypatch):
        """The raw key must never appear in the command line or env of a subprocess."""
        monkeypatch.setattr(cs, "_DPAPI_DIR", tmp_path)
        secret = "sk-ant-api03-NEVER-IN-ARGV"
        calls = []
        original_run = subprocess.run

        def recording_run(cmd, **kw):
            calls.append((list(cmd) if isinstance(cmd, (list, tuple)) else [cmd],
                          kw.get("env", {})))
            return original_run(cmd, **kw)

        monkeypatch.setattr(subprocess, "run", recording_run)
        cs.dpapi_encrypt_key(secret, "argv-test")
        for cmd_args, env in calls:
            for arg in cmd_args:
                assert secret not in arg, f"key leaked into argv: {arg[:20]}..."
            for k, v in env.items():
                assert secret not in str(v), f"key leaked into env {k}"

    @pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
    def test_empty_key_raises_and_leaves_no_file(self, tmp_path, monkeypatch):
        """An empty key fails encryption and leaves no partial file."""
        monkeypatch.setattr(cs, "_DPAPI_DIR", tmp_path)
        with pytest.raises(cs.ConsoleError):
            cs.dpapi_encrypt_key("", "empty-key")
        assert not (tmp_path / "empty-key.dpapi").exists()

    @pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
    def test_empty_key_caught_by_stop_alone(self, tmp_path, monkeypatch):
        """$ErrorActionPreference='Stop' in the PowerShell script catches an
        empty input before the post-write verification runs.  Monkeypatches
        dpapi_decrypt_key so the verify path is unreachable."""
        monkeypatch.setattr(cs, "_DPAPI_DIR", tmp_path)
        def _boom(_name):
            raise RuntimeError("verify-after-write should not run for an empty key")
        monkeypatch.setattr(cs, "dpapi_decrypt_key", _boom)
        with pytest.raises(cs.ConsoleError):
            cs.dpapi_encrypt_key("", "stop-alone")
        assert not (tmp_path / "stop-alone.dpapi").exists()

    @pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
    def test_migrate_rewrites_old_format_atomically(self, tmp_path, monkeypatch):
        """Migration writes a .dpapi.migrating temp, verifies it, then
        os.replace() overwrites the original — the original always exists."""
        monkeypatch.setattr(cs, "_DPAPI_DIR", tmp_path)
        secret = "sk-ant-api03-MIGRATE-TEST"
        escaped = str(tmp_path / "anthropic-credit-migrate.dpapi").replace("'", "''")
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "$ErrorActionPreference = 'Stop'; "
             "Add-Type -AssemblyName System.Security; "
             "$bytes = [Text.Encoding]::UTF8.GetBytes($input); "
             "$enc = [Security.Cryptography.ProtectedData]::Protect("
             "$bytes, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser); "
             f"[IO.File]::WriteAllBytes('{escaped}', $enc)"],
            input=secret, capture_output=True, text=True, timeout=10)
        assert r.returncode == 0
        results = cs.dpapi_migrate_old_files()
        migrated = [(n, s) for n, s in results if n == "anthropic-credit-migrate"]
        assert migrated == [("anthropic-credit-migrate", "migrated")]
        got = cs.dpapi_decrypt_key("anthropic-credit-migrate")
        assert got == secret
        assert not (tmp_path / "anthropic-credit-migrate.dpapi.migrating").exists()

    @pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
    def test_migrate_reports_ok_for_hex_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cs, "_DPAPI_DIR", tmp_path)
        cs.dpapi_encrypt_key("sk-ant-api03-HEX", "anthropic-credit-already-hex")
        results = cs.dpapi_migrate_old_files()
        assert ("anthropic-credit-already-hex", "ok") in results

    def test_leftover_migrating_cleaned_on_rerun(self, tmp_path, monkeypatch):
        """An interrupted migration leaves .dpapi.migrating; next run cleans it."""
        monkeypatch.setattr(cs, "_DPAPI_DIR", tmp_path)
        monkeypatch.setattr(cs, "_dpapi_supported", lambda: True)
        leftover = tmp_path / "anthropic-credit-stale.dpapi.migrating"
        leftover.write_text("orphan")
        old_tmp = tmp_path / "orf-old-migrate-tmp.dpapi"
        old_tmp.write_text("legacy orphan")
        cs.dpapi_migrate_old_files()
        assert not leftover.exists(), ".dpapi.migrating leftover not cleaned"
        assert not old_tmp.exists(), "-migrate-tmp.dpapi leftover not cleaned"

    def test_migrating_temp_ignored_when_replace_fails(self, tmp_path, monkeypatch):
        """os.replace fails mid-migrate: original unchanged, temp cleaned,
        result is 'failed', and the temp never matches key globs."""
        from unittest.mock import MagicMock
        monkeypatch.setattr(cs, "_DPAPI_DIR", tmp_path)
        monkeypatch.setattr(cs, "_dpapi_supported", lambda: True)
        original_content = b"original-raw-protecteddata"
        real_key = tmp_path / "anthropic-credit-broken.dpapi"
        real_key.write_bytes(original_content)

        call_count = [0]
        def fake_subprocess_run(cmd, **kw):
            call_count[0] += 1
            m = MagicMock()
            if call_count[0] == 1:
                m.returncode = 1
            elif call_count[0] == 2:
                m.returncode = 0
                m.stdout = "decrypted-secret"
                m.stderr = ""
            elif call_count[0] == 3:
                (tmp_path / "anthropic-credit-broken.dpapi.migrating").write_text("hex")
                m.returncode = 0
                m.stdout = ""
                m.stderr = ""
            elif call_count[0] == 4:
                m.returncode = 0
                m.stdout = "decrypted-secret"
                m.stderr = ""
            else:
                m.returncode = 1
            return m

        monkeypatch.setattr(cs, "_dpapi_decrypt_raw_protecteddata",
                            lambda p: "decrypted-secret")
        monkeypatch.setattr("subprocess.run", fake_subprocess_run)

        real_replace = os.replace
        def failing_replace(src, dst):
            raise OSError("disk full")
        monkeypatch.setattr("os.replace", failing_replace)

        results = cs.dpapi_migrate_old_files()
        assert ("anthropic-credit-broken", "failed") in results
        assert real_key.read_bytes() == original_content, "original must be unchanged"
        migrating = tmp_path / "anthropic-credit-broken.dpapi.migrating"
        assert not migrating.exists(), "temp cleaned by except block"

    def test_refuses_overwrite(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cs, "_DPAPI_DIR", tmp_path)
        (tmp_path / "existing.dpapi").write_text("x")
        with pytest.raises(cs.ConsoleError, match="exists"):
            cs.dpapi_encrypt_key("key", "existing")

    @pytest.mark.skipif(os.name == "nt", reason="non-Windows only")
    def test_refuses_on_non_windows(self):
        with pytest.raises(cs.ConsoleError, match="Windows"):
            cs.dpapi_encrypt_key("key", "test")
