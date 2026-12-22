"""Tests for aswap proxy add-key / remove-key (proxy_admin.py)."""
from __future__ import annotations

import hashlib
import json
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import pytest

from claude_swap import proxy_admin as pa

FAKE_ADMIN_KEY = "admin-key-for-testing-only"
FAKE_API_KEY = "sk-ant-test-" + "a" * 90


def _fp8(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:8]


@pytest.fixture(autouse=True)
def _mock_dpapi(monkeypatch):
    """All tests run with a mocked DPAPI that returns a fake admin key."""
    monkeypatch.setattr(pa, "_read_admin_key", lambda: FAKE_ADMIN_KEY)


class TestAddKey:
    def test_add_key_success(self, tmp_path, capsys):
        key_file = tmp_path / "key.txt"
        key_file.write_text(FAKE_API_KEY)
        expected_fp8 = _fp8(FAKE_API_KEY)

        resp_body = json.dumps({
            "fp8": expected_fp8, "created": True, "label": "test-label",
            "source": "store",
        }).encode()
        mock_resp = MagicMock()
        mock_resp.read.return_value = resp_body
        mock_resp.status = 200
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp) as mock_open:
            pa.proxy_command(["add-key", "--key-file", str(key_file), "--label", "test-label"])

        out = capsys.readouterr().out
        assert f"fp8={expected_fp8}" in out
        assert "created=True" in out
        assert "label=test-label" in out

        call_args = mock_open.call_args
        req = call_args[0][0]
        assert req.get_method() == "POST"
        assert "/api/admin/paid-keys" in req.full_url
        body = json.loads(req.data)
        assert body["key"] == FAKE_API_KEY
        assert body["label"] == "test-label"
        assert req.get_header("X-api-key") == FAKE_ADMIN_KEY
        # Cloudflare answers urllib's default "Python-urllib/x.y" with
        # 403 "error code: 1010" before the proxy sees the request.
        ua = req.get_header("User-agent") or ""
        assert ua and not ua.startswith("Python-urllib")

    def test_add_key_with_all_options(self, tmp_path, capsys):
        key_file = tmp_path / "key.txt"
        key_file.write_text(FAKE_API_KEY)

        resp_body = json.dumps({
            "fp8": _fp8(FAKE_API_KEY), "created": True, "label": "acme",
        }).encode()
        mock_resp = MagicMock()
        mock_resp.read.return_value = resp_body
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp) as mock_open:
            pa.proxy_command([
                "add-key", "--key-file", str(key_file),
                "--label", "acme", "--org", "e5cddd08",
                "--expires-at", "2027-01-06T16:47:00Z",
                "--grant-usd", "200", "--credit-usd", "199.99",
                "--proxy-url", "https://custom.proxy.test",
            ])

        req = mock_open.call_args[0][0]
        assert "custom.proxy.test" in req.full_url
        body = json.loads(req.data)
        assert body["org"] == "e5cddd08"
        assert body["expires_at"] == "2027-01-06T16:47:00Z"
        assert body["grant_usd"] == 200.0
        assert body["credit_usd"] == 199.99
        assert "expires_is_credit_end" not in body   # never vouched for unasked

    def test_a_key_stored_before_says_which_end_date_it_keeps(self, tmp_path, capsys):
        key_file = tmp_path / "key.txt"
        key_file.write_text(FAKE_API_KEY)
        with patch.object(pa, "_api", return_value={"fp8": _fp8(FAKE_API_KEY), "created": False,
                                                    "expires_at": "2027-01-07T08:22:00+00:00"}) as api:
            pa.proxy_command(["add-key", "--key-file", str(key_file), "--credit-ends-then",
                              "--expires-at", "2027-01-01T20:59:00Z"])
        assert api.call_args[0][3]["expires_is_credit_end"] is True
        out = capsys.readouterr().out
        assert "2027-01-07T08:22:00+00:00" in out and "set-end-date" in out

    def test_the_help_asks_for_the_credits_end(self, capsys):
        with pytest.raises(SystemExit):
            pa.proxy_command(["add-key", "--help"])
        assert "when the CREDIT ends" in " ".join(capsys.readouterr().out.split())

    def test_add_key_missing_file(self, tmp_path, capsys):
        with pytest.raises(SystemExit):
            pa.proxy_command(["add-key", "--key-file", str(tmp_path / "nope.txt")])
        err = capsys.readouterr().err
        assert "not found" in err

    def test_add_key_empty_file(self, tmp_path, capsys):
        key_file = tmp_path / "empty.txt"
        key_file.write_text("   \n")
        with pytest.raises(SystemExit):
            pa.proxy_command(["add-key", "--key-file", str(key_file)])
        err = capsys.readouterr().err
        assert "empty" in err

    def test_add_key_http_error(self, tmp_path, capsys):
        key_file = tmp_path / "key.txt"
        key_file.write_text(FAKE_API_KEY)

        err_body = json.dumps({"error": "Anthropic refused the key", "fp8": "abcd1234"}).encode()
        exc = HTTPError("url", 422, "Unprocessable", {}, BytesIO(err_body))

        with patch("urllib.request.urlopen", side_effect=exc):
            with pytest.raises(SystemExit):
                pa.proxy_command(["add-key", "--key-file", str(key_file)])
        err = capsys.readouterr().err
        assert "422" in err
        assert "refused" in err.lower()

    def test_key_never_in_stderr_on_http_error(self, tmp_path, capsys):
        key_file = tmp_path / "key.txt"
        key_file.write_text(FAKE_API_KEY)

        err_body = json.dumps({"error": f"bad key: {FAKE_API_KEY}"}).encode()
        exc = HTTPError("url", 422, "Unprocessable", {}, BytesIO(err_body))

        with patch("urllib.request.urlopen", side_effect=exc):
            with pytest.raises(SystemExit):
                pa.proxy_command(["add-key", "--key-file", str(key_file)])
        captured = capsys.readouterr()
        assert FAKE_API_KEY not in captured.err
        assert FAKE_API_KEY not in captured.out

    def test_key_value_never_in_output(self, tmp_path, capsys):
        key_file = tmp_path / "key.txt"
        key_file.write_text(FAKE_API_KEY)

        resp_body = json.dumps({"fp8": _fp8(FAKE_API_KEY), "created": True}).encode()
        mock_resp = MagicMock()
        mock_resp.read.return_value = resp_body
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp):
            pa.proxy_command(["add-key", "--key-file", str(key_file)])

        captured = capsys.readouterr()
        assert FAKE_API_KEY not in captured.out
        assert FAKE_API_KEY not in captured.err


class TestRemoveKey:
    def test_remove_key_success(self, capsys):
        resp_body = json.dumps({"fp8": "b60e02e3", "removed": True}).encode()
        mock_resp = MagicMock()
        mock_resp.read.return_value = resp_body
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp) as mock_open:
            pa.proxy_command(["remove-key", "b60e02e3"])

        out = capsys.readouterr().out
        assert "fp8=b60e02e3" in out
        assert "removed=True" in out

        req = mock_open.call_args[0][0]
        assert req.get_method() == "DELETE"
        assert "/api/admin/paid-keys/b60e02e3" in req.full_url
        assert req.get_header("X-api-key") == FAKE_ADMIN_KEY

    def test_remove_key_custom_url(self, capsys):
        resp_body = json.dumps({"fp8": "deadbeef", "removed": True}).encode()
        mock_resp = MagicMock()
        mock_resp.read.return_value = resp_body
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_resp) as mock_open:
            pa.proxy_command(["remove-key", "deadbeef", "--proxy-url", "https://other.test"])

        req = mock_open.call_args[0][0]
        assert "other.test" in req.full_url

    def test_remove_key_rejects_invalid_fp8(self, capsys):
        for bad in ["DEADBEEF", "short", "not-hex!", "12345678x", "../etc/passwd"]:
            with pytest.raises(SystemExit):
                pa.proxy_command(["remove-key", bad])
            err = capsys.readouterr().err
            assert "8 lowercase hex" in err

    def test_remove_key_http_error(self, capsys):
        err_body = json.dumps({"error": "key not found"}).encode()
        exc = HTTPError("url", 404, "Not Found", {}, BytesIO(err_body))

        with patch("urllib.request.urlopen", side_effect=exc):
            with pytest.raises(SystemExit):
                pa.proxy_command(["remove-key", "deadbeef"])
        err = capsys.readouterr().err
        assert "404" in err


class TestReadAdminKey:
    def test_non_windows_exits(self, monkeypatch, capsys):
        monkeypatch.undo()  # undo the autouse mock
        monkeypatch.setattr("claude_swap.proxy_admin._read_admin_key",
                            pa._read_admin_key.__wrapped__
                            if hasattr(pa._read_admin_key, "__wrapped__")
                            else pa._read_admin_key)
        from claude_swap.console import _dpapi_supported
        monkeypatch.setattr("claude_swap.console._dpapi_supported", lambda: False)
        with pytest.raises(SystemExit):
            pa._read_admin_key()


class TestFp8:
    def test_fp8_matches_hashlib(self):
        key = "sk-ant-test-hello"
        expected = hashlib.sha256(key.encode()).hexdigest()[:8]
        assert pa._fp8(key) == expected


class TestNoSubcommand:
    def test_no_action_errors(self, capsys):
        with pytest.raises(SystemExit):
            pa.proxy_command([])


class TestSetEndDate:
    def test_only_the_date_is_sent_and_both_dates_are_printed(self, capsys):
        with patch.object(pa, "_api", return_value={"expires_at_was": "old", "expires_at": "new"}) as api:
            pa.proxy_command(["set-end-date", "50ff1f1e", "2027-01-01T20:59:00Z"])
        method, url, _key, body = api.call_args[0]
        assert (method, body) == ("PATCH", {"expires_at": "2027-01-01T20:59:00Z"})
        assert url.endswith("/api/admin/paid-keys/50ff1f1e")
        assert "was=old now=new" in capsys.readouterr().out

    def test_a_bad_fingerprint_sends_nothing(self):
        with patch.object(pa, "_api") as api, pytest.raises(SystemExit):
            pa.proxy_command(["set-end-date", "../x", "2027-01-01T20:59:00Z"])
        api.assert_not_called()
