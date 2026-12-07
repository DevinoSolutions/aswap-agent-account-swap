"""Login browser guard, "needs login" list group, and switch refusal."""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import billing_session as bs
from claude_swap.autoswitch import priority_ranked
from claude_swap.exceptions import SwitchError


def _cmd(profile: Path, quoted: bool = True) -> str:
    arg = f'--user-data-dir="{profile}"' if quoted else f"--user-data-dir={profile}"
    return f'"C:/chrome.exe" {arg} --no-first-run'


class TestBrowsersOnProfile:
    def test_matches_only_the_exact_aswap_profile(self, tmp_path):
        mine = tmp_path / "browser" / "a_example.com"
        other = tmp_path / "browser" / "b_example.com"
        procs = [
            (10, _cmd(mine)),
            (11, _cmd(mine, quoted=False)),
            (12, _cmd(other)),
            (13, '"C:/chrome.exe" --profile-directory=Default'),  # the owner's Chrome
            (14, '"C:/chrome.exe" --user-data-dir=C:/Users/x/AppData/Local/Google/Chrome/User Data'),
        ]
        assert bs.browsers_on_profile(mine, procs) == [10, 11]


class TestFreeProfile:
    def test_closes_a_leftover_then_continues(self, tmp_path):
        profile = tmp_path / "browser" / "a"
        states = iter([[7], []])
        with patch.object(bs, "browsers_on_profile", side_effect=lambda p: next(states)), \
             patch.object(bs, "_kill_pids") as kill, patch.object(bs.time, "sleep"):
            bs.free_profile(profile, "a@example.com")
        kill.assert_called_once_with([7])

    def test_nothing_open_kills_nothing(self, tmp_path):
        with patch.object(bs, "browsers_on_profile", return_value=[]), \
             patch.object(bs, "_kill_pids") as kill:
            bs.free_profile(tmp_path, "a@example.com")
        kill.assert_not_called()

    def test_one_clear_line_when_it_cannot_be_closed(self, tmp_path):
        with patch.object(bs, "browsers_on_profile", return_value=[7]), \
             patch.object(bs, "_kill_pids"), patch.object(bs.time, "sleep"):
            with pytest.raises(bs.BrowserStartError) as e:
                bs.free_profile(tmp_path, "a@example.com")
        assert str(e.value) == "a browser for a@example.com is already open; close it and retry"


class TestStartBrowser:
    def test_a_start_failure_is_one_line_not_a_traceback(self, tmp_path):
        import types

        async def boom(**_kw):
            raise Exception("Failed to connect to browser")

        fake = types.SimpleNamespace(start=boom)
        with patch.dict(sys.modules, {"nodriver": fake}), \
             patch.object(bs, "browsers_on_profile", return_value=[]):
            with pytest.raises(bs.BrowserStartError) as e:
                asyncio.run(bs.start_browser(tmp_path, "chrome", "a@example.com"))
        assert "a@example.com" in str(e.value) and "\n" not in str(e.value)

    def test_every_launcher_goes_through_start_browser(self):
        import re

        src = "".join(
            (Path(bs.__file__).parent / f).read_text(encoding="utf-8")
            for f in ("billing_session.py", "console.py")
        )
        assert len(re.findall(r"nodriver\.start\(", src)) == 1


class TestNeedsLoginGroup:
    def test_own_label_never_next_above_no_plan(self):
        usage = {n: {"five_hour": {"pct": 0.0}, "seven_day": {"pct": 5.0}} for n in "1234"}
        out = priority_ranked(
            list("1234"), consume_first=True, usage=usage,
            headroom={"1": 95.0, "2": None, "3": 95.0, "4": None},
            perish={}, caps={}, priority=[], threshold=90.0, unusable=set(),
            now=1e6, active="1", lapsed={"4"}, relogin={"2"},
        )
        assert out == [("1", "active"), ("3", "next"), ("2", "relogin"), ("4", "lapsed")]


class TestSwitchRefusesDeadLogin:
    def _sw(self, temp_home):
        from tests.test_autoswitch import EngineHarness

        h = EngineHarness(temp_home)
        for i in (1, 2):
            h.seed(i, f"{chr(96 + i)}@example.com")
        h.make_live("a@example.com", 1)
        return h.switcher

    def test_refused_with_one_line_and_force_allows(self, temp_home):
        sw = self._sw(temp_home)
        with patch.object(sw, "_login_is_dead", return_value=True):
            with pytest.raises(SwitchError) as e:
                sw.switch_to("2")
            assert "aswap login 2" in str(e.value) and "\n" not in str(e.value)
            with patch.object(sw, "_perform_switch", side_effect=RuntimeError("reached")):
                with pytest.raises(RuntimeError, match="reached"):
                    sw.switch_to("2", force=True)

    def test_a_healthy_login_is_not_refused(self, temp_home):
        sw = self._sw(temp_home)
        assert sw._login_is_dead(sw._get_sequence_data(), "2") is False


class TestProcessCommandlinesNoneGuard:
    def test_none_stdout_returns_empty(self, monkeypatch):
        result = types.SimpleNamespace(stdout=None)
        monkeypatch.setattr(bs.subprocess, "run", lambda *a, **kw: result)
        assert bs._process_commandlines() == []
