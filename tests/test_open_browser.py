"""Tests for the ``aswap open`` command."""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch


def test_open_browser_imports():
    from claude_swap.open_browser import open_command, _open_profile_dir, _copy_session_cookie
    assert callable(open_command)
    assert callable(_open_profile_dir)
    assert callable(_copy_session_cookie)


def test_open_profile_dir_creates_isolated_dir(tmp_path):
    from claude_swap.open_browser import _open_profile_dir
    d = _open_profile_dir(tmp_path, "hello@devino.ca")
    assert d.is_dir()
    assert "open" in str(d)
    assert "hello_devino.ca" in d.name


def test_open_profile_dir_stable(tmp_path):
    from claude_swap.open_browser import _open_profile_dir
    d1 = _open_profile_dir(tmp_path, "hello@devino.ca")
    d2 = _open_profile_dir(tmp_path, "hello@devino.ca")
    assert d1 == d2


def test_copy_session_cookie(tmp_path):
    from claude_swap.open_browser import _copy_session_cookie
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    (src / "Default" / "Network").mkdir(parents=True)
    (src / "Default" / "Network" / "Cookies").write_bytes(b"fake-cookie-db")
    result = _copy_session_cookie(src, dst)
    assert result is True
    assert (dst / "Default" / "Network" / "Cookies").read_bytes() == b"fake-cookie-db"


def test_copy_session_cookie_missing_src(tmp_path):
    from claude_swap.open_browser import _copy_session_cookie
    result = _copy_session_cookie(tmp_path / "nope", tmp_path / "dst")
    assert result is False


def test_refuses_cvp_account():
    from claude_swap.open_browser import open_command
    with patch("claude_swap.switcher.ClaudeAccountSwitcher") as mock_sw_cls:
        sw = mock_sw_cls.return_value
        sw.resolve_account.return_value = ("14", "amin.devino@outlook.com", "org")
        with _catch_exit() as caught:
            open_command(["14"])
        assert caught["code"] == 1


def test_refuses_disabled_account():
    from claude_swap.open_browser import open_command
    with patch("claude_swap.switcher.ClaudeAccountSwitcher") as mock_sw_cls:
        sw = mock_sw_cls.return_value
        sw.resolve_account.return_value = ("5", "test@test.com", "org")
        sw._get_sequence_data.return_value = {"accounts": {"5": {"disabled": True}}}
        sw._disabled_from_data = lambda data, num: data.get("accounts", {}).get(num, {}).get("disabled", False)
        with _catch_exit() as caught:
            open_command(["5"])
        assert caught["code"] == 1


class _catch_exit:
    def __init__(self):
        self.result = {"code": None}

    def __enter__(self):
        return self.result

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is SystemExit:
            self.result["code"] = exc_val.code
            return True
        return False
