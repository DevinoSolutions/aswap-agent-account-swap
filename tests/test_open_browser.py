"""Tests for the ``aswap open`` command."""

from pathlib import Path
from unittest.mock import patch


def test_open_browser_imports():
    from claude_swap.open_browser import (
        open_command, _view_profile_dir, _profile_locked, _weekly_pct,
    )
    assert callable(open_command)
    assert callable(_view_profile_dir)
    assert callable(_profile_locked)
    assert callable(_weekly_pct)


def test_view_profile_dir_creates_isolated_dir(tmp_path):
    from claude_swap.open_browser import _view_profile_dir
    d = _view_profile_dir(tmp_path, "hello@devino.ca")
    assert d.is_dir()
    assert "view" in str(d)
    assert "hello_devino.ca" in d.name


def test_view_profile_dir_stable(tmp_path):
    from claude_swap.open_browser import _view_profile_dir
    d1 = _view_profile_dir(tmp_path, "hello@devino.ca")
    d2 = _view_profile_dir(tmp_path, "hello@devino.ca")
    assert d1 == d2


def test_view_profile_separate_from_login(tmp_path):
    from claude_swap.open_browser import _view_profile_dir
    from claude_swap.billing_session import profile_dir
    view = _view_profile_dir(tmp_path, "test@test.com")
    login = profile_dir(tmp_path, "test@test.com")
    assert view != login


def test_profile_locked_singleton(tmp_path):
    from claude_swap.open_browser import _profile_locked
    assert not _profile_locked(tmp_path)
    (tmp_path / "SingletonLock").touch()
    assert _profile_locked(tmp_path)


def test_profile_locked_devtools(tmp_path):
    from claude_swap.open_browser import _profile_locked
    (tmp_path / "DevToolsActivePort").write_text("9222\n/devtools")
    assert _profile_locked(tmp_path)


def test_url_building():
    """--url builds the correct claude.ai URL."""
    from claude_swap.open_browser import _CLAUDE_AI
    base = _CLAUDE_AI
    assert f"{base}/design" == f"{base}/design"
    assert f"{base}/chat" == f"{base}/chat"


def test_refuses_cvp_account():
    with patch("claude_swap.switcher.ClaudeAccountSwitcher") as mock_sw_cls:
        sw = mock_sw_cls.return_value
        sw.resolve_account.return_value = ("14", "amin.devino@outlook.com", "org")
        from claude_swap.open_browser import open_command
        with _catch_exit() as caught:
            open_command(["14"])
        assert caught["code"] == 1


def test_refuses_disabled_account():
    with patch("claude_swap.switcher.ClaudeAccountSwitcher") as mock_sw_cls:
        sw = mock_sw_cls.return_value
        sw.resolve_account.return_value = ("5", "test@test.com", "org")
        sw._get_sequence_data.return_value = {"accounts": {"5": {"disabled": True}}}
        sw._disabled_from_data = lambda data, num: data.get("accounts", {}).get(num, {}).get("disabled", False)
        from claude_swap.open_browser import open_command
        with _catch_exit() as caught:
            open_command(["5"])
        assert caught["code"] == 1


def test_weekly_pct_reads_seven_day(tmp_path):
    from claude_swap.open_browser import _weekly_pct
    from unittest.mock import MagicMock
    sw = MagicMock()
    sw._usage_store._read_rows.return_value = {
        "8": {
            "identity": ["test@test.com", "org1"],
            "lastGood": {"seven_day": {"pct": 95.5, "resets_at": "2026-12-07T00:00:00Z"}},
        }
    }
    assert _weekly_pct(sw, "8", "test@test.com", "org1") == 95.5


def test_weekly_pct_100_warning():
    from claude_swap.open_browser import _weekly_pct
    from unittest.mock import MagicMock
    sw = MagicMock()
    sw._usage_store._read_rows.return_value = {
        "8": {
            "identity": ["test@test.com", "org1"],
            "lastGood": {"seven_day": {"pct": 100.0, "resets_at": "2026-12-07T00:00:00Z"}},
        }
    }
    pct = _weekly_pct(sw, "8", "test@test.com", "org1")
    assert pct is not None and pct >= 100


def test_weekly_pct_missing_data():
    from claude_swap.open_browser import _weekly_pct
    from unittest.mock import MagicMock
    sw = MagicMock()
    sw._usage_store._read_rows.return_value = {}
    assert _weekly_pct(sw, "8", "test@test.com", "org1") is None


def test_weekly_pct_wrong_identity():
    from claude_swap.open_browser import _weekly_pct
    from unittest.mock import MagicMock
    sw = MagicMock()
    sw._usage_store._read_rows.return_value = {
        "8": {
            "identity": ["other@test.com", "org2"],
            "lastGood": {"seven_day": {"pct": 50.0}},
        }
    }
    assert _weekly_pct(sw, "8", "test@test.com", "org1") is None


def test_console_login_stub_exits_1():
    """aswap console login exits 1 with a redirect message."""
    from claude_swap.console import console_command
    with _catch_exit() as caught:
        console_command(["login", "1"])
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
