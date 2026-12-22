"""Proxy calls carry a User-Agent (Cloudflare answers urllib's default with
403 "error code: 1010"); a DPAPI read that does not decode cleanly is never
handed out as a key."""
from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

import pytest

from claude_swap import console


def test_correcting_a_date_on_the_proxy_sends_a_user_agent(monkeypatch):
    monkeypatch.setattr(console, "_proxy_admin_key", lambda: "admin-for-tests")
    resp = MagicMock(status=200)
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    with patch("urllib.request.urlopen", return_value=resp) as op:
        assert console._proxy_set_end_date("abcd1234", "2027-01-01T20:59:00Z") == 200
    req = op.call_args[0][0]
    ua = req.get_header("User-agent") or ""
    assert ua and not ua.startswith("Python-urllib")


def _ran(stdout: str, code: int = 0):
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=stdout, stderr="")


def test_a_mis_decoded_dpapi_read_is_refused_not_returned(monkeypatch, tmp_path):
    monkeypatch.setattr(console, "_DPAPI_DIR", tmp_path)
    (tmp_path / "x.dpapi").write_text("00")
    with patch("subprocess.run", return_value=_ran("sk-ant-api03-abc�def")):
        with pytest.raises(console.ConsoleError):
            console.dpapi_decrypt_key("x")


def test_a_clean_dpapi_read_is_returned(monkeypatch, tmp_path):
    monkeypatch.setattr(console, "_DPAPI_DIR", tmp_path)
    (tmp_path / "x.dpapi").write_text("00")
    with patch("subprocess.run", return_value=_ran("sk-ant-api03-abcdef\n")):
        assert console.dpapi_decrypt_key("x") == "sk-ant-api03-abcdef"
