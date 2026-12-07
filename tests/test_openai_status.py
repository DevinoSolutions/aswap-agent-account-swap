"""Tests for aswap openai status (src/claude_swap/openai_status.py)."""
from __future__ import annotations

import pytest

from claude_swap.openai_status import (
    _account_id_from_auth,
    _extract_plan_from_subscription,
    _safe_url,
    map_plan,
)


class TestPlanMapping:
    def test_prolite_maps_to_pro_100(self):
        display, eligible, note = map_plan("prolite")
        assert display == "Pro 100"
        assert eligible is True
        assert "$100" in note

    def test_pro_maps_to_pro_200(self):
        display, eligible, _ = map_plan("pro")
        assert display == "Pro 200"
        assert eligible is True

    def test_plus_is_not_eligible(self):
        _, eligible, _ = map_plan("plus")
        assert eligible is False

    def test_free_is_not_eligible(self):
        _, eligible, _ = map_plan("free")
        assert eligible is False

    def test_unknown_plan_is_unproven(self):
        display, eligible, _ = map_plan("some_new_tier")
        assert "unproven" in display.lower()
        assert "some_new_tier" in display
        assert eligible is None

    def test_empty_plan(self):
        display, eligible, _ = map_plan("")
        assert display == "unknown"
        assert eligible is None

    def test_none_plan(self):
        display, eligible, _ = map_plan(None)
        assert display == "unknown"
        assert eligible is None

    def test_case_insensitive(self):
        _, eligible, _ = map_plan("PROLITE")
        assert eligible is True
        _, eligible, _ = map_plan("Pro")
        assert eligible is True


class TestSubscriptionExtraction:
    def test_null_subscription_does_not_crash(self):
        sub = {"accounts": [{"subscription": None, "entitlement": {"plan_type": "prolite"}}]}
        assert _extract_plan_from_subscription(sub) == "prolite"

    def test_null_subscription_no_entitlement(self):
        sub = {"accounts": [{"subscription": None}]}
        assert _extract_plan_from_subscription(sub) is None

    def test_normal_subscription(self):
        sub = {"accounts": [{"subscription": {"plan_type": "pro"}}]}
        assert _extract_plan_from_subscription(sub) == "pro"

    def test_empty_accounts(self):
        assert _extract_plan_from_subscription({"accounts": []}) is None

    def test_dict_accounts(self):
        sub = {"accounts": {"ws1": {"subscription": {"plan_type": "prolite"}}}}
        assert _extract_plan_from_subscription(sub) == "prolite"

    def test_account_id_matching(self):
        sub = {"accounts": [
            {"account": {"account_id": "a1"}, "subscription": {"plan_type": "free"}},
            {"account": {"account_id": "a2"}, "subscription": {"plan_type": "prolite"}},
        ]}
        assert _extract_plan_from_subscription(sub, account_id="a2") == "prolite"

    def test_account_id_fallback(self):
        sub = {"accounts": [{"subscription": {"plan_type": "pro"}}]}
        assert _extract_plan_from_subscription(sub, account_id="missing") == "pro"


class TestUrls:
    def test_safe_url_adds_backend_api(self):
        url = _safe_url("https://chatgpt.com", "accounts/check")
        assert "backend-api" in url
        assert url.endswith("accounts/check")

    def test_safe_url_no_double_backend_api(self):
        url = _safe_url("https://chatgpt.com/backend-api", "accounts/check")
        assert url.count("backend-api") == 1


class TestErrorHandling:
    def test_html_response_raises(self):
        from unittest.mock import MagicMock, patch

        html = b"<html><head><title>Checking...</title></head></html>"
        mock_resp = MagicMock()
        mock_resp.read.return_value = html
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp):
            from claude_swap.codex_usage import CodexUsageError
            from claude_swap.openai_status import _fetch_json
            with pytest.raises(CodexUsageError, match="HTML"):
                _fetch_json("https://example.com/test", {})

    def test_401_raises_token_expired(self):
        import urllib.error
        from unittest.mock import patch

        def raise_401(*a, **kw):
            raise urllib.error.HTTPError("url", 401, "Unauthorized", {}, None)

        with patch("urllib.request.urlopen", side_effect=raise_401):
            from claude_swap.codex_usage import CodexUsageError
            from claude_swap.openai_status import _fetch_json
            with pytest.raises(CodexUsageError, match="expired"):
                _fetch_json("https://example.com/test", {})

    def test_api_credits_404_returns_none(self):
        import urllib.error
        from unittest.mock import patch

        def raise_404(*a, **kw):
            raise urllib.error.HTTPError("url", 404, "Not Found", {}, None)

        with patch("urllib.request.urlopen", side_effect=raise_404):
            from claude_swap.openai_status import fetch_api_credits_status
            assert fetch_api_credits_status({"token": "x"}) is None


class TestAccountIdFromAuth:
    """_account_id_from_auth reads the real Codex auth.json shape."""

    def test_reads_tokens_account_id_first(self):
        auth = {"tokens": {"account_id": "acct_abc123", "access_token": "x.y.z"}}
        assert _account_id_from_auth(auth) == "acct_abc123"

    def test_reads_chatgpt_account_id_from_jwt(self):
        import base64
        claims = {"chatgpt_account_id": "acct_jwt999"}
        payload = base64.urlsafe_b64encode(
            __import__("json").dumps(claims).encode()
        ).rstrip(b"=").decode()
        token = f"hdr.{payload}.sig"
        auth = {"tokens": {"access_token": token}}
        assert _account_id_from_auth(auth) == "acct_jwt999"

    def test_falls_back_to_flat_token_key(self):
        import base64
        claims = {"chatgpt_account_id": "acct_flat"}
        payload = base64.urlsafe_b64encode(
            __import__("json").dumps(claims).encode()
        ).rstrip(b"=").decode()
        token = f"hdr.{payload}.sig"
        auth = {"token": token}
        assert _account_id_from_auth(auth) == "acct_flat"

    def test_returns_none_for_empty_auth(self):
        assert _account_id_from_auth({}) is None

    def test_returns_none_for_bad_jwt(self):
        auth = {"tokens": {"access_token": "not-a-jwt"}}
        assert _account_id_from_auth(auth) is None


class TestCreditLinkedUnknown:
    """When neither 'linked' nor 'is_linked' is present, credit_linked is None."""

    def test_unknown_shape_gives_none(self):
        from unittest.mock import MagicMock, patch
        import json as _json

        credits_resp = {"some_other_key": True}
        mock_resp = MagicMock()
        mock_resp.read.return_value = _json.dumps(credits_resp).encode()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        sub_resp = {"accounts": [{"subscription": {"plan_type": "prolite"}}]}
        mock_sub = MagicMock()
        mock_sub.read.return_value = _json.dumps(sub_resp).encode()
        mock_sub.__enter__ = lambda s: s
        mock_sub.__exit__ = MagicMock(return_value=False)

        responses = iter([mock_sub, mock_resp])

        with patch("urllib.request.urlopen", side_effect=lambda *a, **kw: next(responses)):
            from claude_swap.openai_status import read_openai_status
            status = read_openai_status(
                {"tokens": {"access_token": "x.y.z"}}, "test@test.com", "1",
            )
        assert status.credit_linked is None

    def test_linked_true_gives_true(self):
        from unittest.mock import MagicMock, patch
        import json as _json

        credits_resp = {"linked": True, "balance_usd": 42.0, "total_usd": 100.0}
        mock_resp = MagicMock()
        mock_resp.read.return_value = _json.dumps(credits_resp).encode()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        sub_resp = {"accounts": [{"subscription": {"plan_type": "prolite"}}]}
        mock_sub = MagicMock()
        mock_sub.read.return_value = _json.dumps(sub_resp).encode()
        mock_sub.__enter__ = lambda s: s
        mock_sub.__exit__ = MagicMock(return_value=False)

        responses = iter([mock_sub, mock_resp])

        with patch("urllib.request.urlopen", side_effect=lambda *a, **kw: next(responses)):
            from claude_swap.openai_status import read_openai_status
            status = read_openai_status(
                {"tokens": {"access_token": "x.y.z"}}, "test@test.com", "1",
            )
        assert status.credit_linked is True


class TestStringBalance:
    """A string balance like '42.00' must not crash the :.2f format."""

    def test_string_balance_does_not_crash(self, capsys):
        from claude_swap.openai_status import OpenAIStatus, print_status
        status = OpenAIStatus(
            email="t@t.com", number="1", plan_raw="prolite",
            plan_display="Pro 100", eligible=True, credit_note="$100/mo",
            credit_linked=True, credit_usd="42.00", credit_total_usd="100.00",
            expires_at="2027-01-11", org_id="org-x", org_name="Personal",
            error=None,
        )
        print_status(status)
        out = capsys.readouterr().out
        assert "$42.00" in out
        assert "$100.00" in out

    def test_non_numeric_balance_prints_unknown(self, capsys):
        from claude_swap.openai_status import OpenAIStatus, print_status
        status = OpenAIStatus(
            email="t@t.com", number="1", plan_raw="prolite",
            plan_display="Pro 100", eligible=True, credit_note="$100/mo",
            credit_linked=True, credit_usd="n/a", credit_total_usd="n/a",
            expires_at="2027-01-11", org_id="org-x", org_name="Personal",
            error=None,
        )
        print_status(status)
        out = capsys.readouterr().out
        assert "$n/a" not in out
        assert "unknown" in out


class TestNestedJwtClaim:
    """chatgpt_account_id inside the https://api.openai.com/auth nested claim."""

    def test_reads_chatgpt_account_id_from_nested_claim(self):
        import base64, json
        claims = {
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct_nested42"},
        }
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
        token = f"hdr.{payload}.sig"
        auth = {"tokens": {"access_token": token}}
        assert _account_id_from_auth(auth) == "acct_nested42"

    def test_top_level_beats_nested(self):
        import base64, json
        claims = {
            "chatgpt_account_id": "acct_top",
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct_nested"},
        }
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
        token = f"hdr.{payload}.sig"
        auth = {"tokens": {"access_token": token}}
        assert _account_id_from_auth(auth) == "acct_top"


class TestNullAccountGuard:
    """A workspace entry with 'account': null must not crash."""

    def test_null_account_does_not_crash_with_id(self):
        sub = {"accounts": [
            {"account": None, "subscription": {"plan_type": "prolite"}},
        ]}
        assert _extract_plan_from_subscription(sub, account_id="any") == "prolite"

    def test_null_account_skipped_for_id_match(self):
        sub = {"accounts": [
            {"account": None, "subscription": {"plan_type": "free"}},
            {"account": {"account_id": "a2"}, "subscription": {"plan_type": "prolite"}},
        ]}
        assert _extract_plan_from_subscription(sub, account_id="a2") == "prolite"
