"""Tests for aswap openai status (src/claude_swap/openai_status.py)."""
from __future__ import annotations

import pytest

from claude_swap.openai_status import (
    _extract_plan_from_subscription,
    _safe_url,
    map_plan,
)

# ---- plan mapping --------------------------------------------------------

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
        assert eligible is None  # not False — genuinely unknown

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


# ---- subscription extraction --------------------------------------------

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
        """When account_id doesn't match any, fall back to first."""
        sub = {"accounts": [{"subscription": {"plan_type": "pro"}}]}
        assert _extract_plan_from_subscription(sub, account_id="missing") == "pro"


# ---- URL building --------------------------------------------------------

class TestUrls:
    def test_safe_url_adds_backend_api(self):
        url = _safe_url("https://chatgpt.com", "accounts/check")
        assert "backend-api" in url
        assert url.endswith("accounts/check")

    def test_safe_url_no_double_backend_api(self):
        url = _safe_url("https://chatgpt.com/backend-api", "accounts/check")
        assert url.count("backend-api") == 1


# ---- error handling ------------------------------------------------------

class TestErrorHandling:
    def test_html_response_raises(self):
        """An HTML 200 (Cloudflare challenge) must not crash the JSON parser."""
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
        """A 404 from the credits endpoint means not eligible, not a crash."""
        import urllib.error
        from unittest.mock import patch

        def raise_404(*a, **kw):
            raise urllib.error.HTTPError("url", 404, "Not Found", {}, None)

        with patch("urllib.request.urlopen", side_effect=raise_404):
            from claude_swap.openai_status import fetch_api_credits_status
            assert fetch_api_credits_status({"token": "x"}) is None
