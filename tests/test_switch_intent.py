"""A switch killed between its credential and config writes is repaired.

A switch writes the live credential (Step 3) and then ~/.claude.json's
oauthAccount (Step 4) separately. The rollback lives in memory, so a SIGKILL
between the two left the live login on the target while ~/.claude.json still
named the old account, and nothing repaired it (macOS e2e runs 47945551167,
48016973396, 48019493930, 48344882072: there the Keychain write is a
`security` child that finishes after its parent dies). The switch now writes a
small intent first; the next switch or `aswap auto` start finishes or drops it.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import patch

from claude_swap import oauth
from claude_swap.autoswitch import TickOutcome
from claude_swap.models import Platform
from claude_swap.switcher import SWITCH_INTENT_FILENAME, ClaudeAccountSwitcher

from tests.test_autoswitch import EngineHarness


class _Killed(BaseException):
    """Stands in for SIGKILL: no ``except Exception`` (so no rollback) runs."""


def _creds(num: int, suffix: str = "") -> str:
    return json.dumps({"claudeAiOauth": {
        "accessToken": f"sk-{num}{suffix}", "refreshToken": f"rt-{num}{suffix}",
    }})


def _setup(temp_home: Path) -> ClaudeAccountSwitcher:
    s = _switcher()
    s._setup_directories()
    s._init_sequence_file()
    for num, email in ((1, "a@example.com"), (2, "b@example.com")):
        s._write_account_credentials(str(num), email, _creds(num))
        s._write_account_config(str(num), email, json.dumps({
            "oauthAccount": {"emailAddress": email, "accountUuid": f"uuid-{num}"},
        }))
        data = s._get_sequence_data()
        data["accounts"][str(num)] = {
            "email": email, "uuid": f"uuid-{num}",
            "organizationUuid": "", "organizationName": "",
            "added": "2024-01-01T00:00:00Z",
        }
        data["sequence"].append(num)
        if data["activeAccountNumber"] is None:
            data["activeAccountNumber"] = num
        s._write_json(s.sequence_file, data)
    # Account 1 is live, byte-identical to its backup (no profile lookup).
    (temp_home / ".claude" / ".credentials.json").write_text(_creds(1))
    (temp_home / ".claude.json").write_text(json.dumps({
        "oauthAccount": {"emailAddress": "a@example.com", "accountUuid": "uuid-1"},
        "projects": {"keep": True},
    }))
    return s


def _switcher() -> ClaudeAccountSwitcher:
    """A fresh switcher: what the next aswap process starts with."""
    s = ClaudeAccountSwitcher()
    s.platform = Platform.LINUX
    return s


def _config_email(temp_home: Path) -> str:
    cfg = json.loads((temp_home / ".claude.json").read_text(encoding="utf-8"))
    return cfg["oauthAccount"]["emailAddress"]


def _live_refresh(temp_home: Path) -> str:
    live = (temp_home / ".claude" / ".credentials.json").read_text(encoding="utf-8")
    return json.loads(live)["claudeAiOauth"]["refreshToken"]


def _intent_path(s: ClaudeAccountSwitcher) -> Path:
    return s.backup_dir / SWITCH_INTENT_FILENAME


def _kill_switch(s: ClaudeAccountSwitcher, *, after_write: bool) -> None:
    """Run ``switch_to("2")`` and kill it at the live credential write."""
    real_write = s._write_credentials

    def write_then_die(creds):
        if after_write:
            real_write(creds)
        raise _Killed()

    with patch.object(s, "_write_credentials", side_effect=write_then_die):
        try:
            s.switch_to("2", json_output=True)
        except _Killed:
            pass
        else:  # pragma: no cover - the write is always reached
            raise AssertionError("the switch never reached Step 3")


class TestIntentLifecycle:
    def test_written_before_the_credential_write_and_cleared_after(self, temp_home):
        s = _setup(temp_home)
        seen = []
        real_write = s._write_credentials

        def spy(creds):
            path = _intent_path(s)
            seen.append(path.read_text(encoding="utf-8") if path.exists() else None)
            real_write(creds)

        with patch.object(s, "_write_credentials", side_effect=spy):
            result = s.switch_to("2", json_output=True)

        assert result["switched"] is True
        assert seen and seen[0] is not None, "no intent when the credential was written"
        intent = json.loads(seen[0])
        assert intent["to"]["number"] == "2"
        assert intent["to"]["email"] == "b@example.com"
        assert intent["to"]["fingerprint"] == oauth.credential_fingerprint(_creds(2))
        assert intent["from"]["number"] == "1"
        assert intent["from"]["fingerprint"] == oauth.credential_fingerprint(_creds(1))
        # Fingerprints only, never a token.
        assert "rt-1" not in seen[0] and "rt-2" not in seen[0]
        assert "sk-1" not in seen[0] and "sk-2" not in seen[0]

        assert not _intent_path(s).exists()
        assert _config_email(temp_home) == "b@example.com"
        assert _live_refresh(temp_home) == "rt-2"

    def test_cleared_when_the_in_memory_rollback_completes(self, temp_home):
        s = _setup(temp_home)
        real_write_json = s._write_json
        config_path = s._get_claude_config_path()

        def fail_config(path, data):
            if Path(path) == config_path:
                raise OSError("disk full")
            return real_write_json(path, data)

        with patch.object(s, "_write_json", side_effect=fail_config):
            try:
                s.switch_to("2", json_output=True)
            except Exception as e:
                assert "rolled back" in str(e)
            else:  # pragma: no cover
                raise AssertionError("the switch should have failed")

        assert not _intent_path(s).exists()
        assert _live_refresh(temp_home) == "rt-1"
        assert _config_email(temp_home) == "a@example.com"


class TestRecovery:
    def test_no_intent_is_a_no_op(self, temp_home):
        s = _setup(temp_home)
        assert s.recover_interrupted_switch() is None

    def test_crash_after_the_credential_write_rolls_forward(self, temp_home):
        s = _setup(temp_home)
        _kill_switch(s, after_write=True)
        # The half-done state the e2e run caught: target live, old config.
        assert _live_refresh(temp_home) == "rt-2"
        assert _config_email(temp_home) == "a@example.com"
        assert _intent_path(s).exists()

        nxt = _switcher()
        assert nxt.recover_interrupted_switch() == "rolled-forward"

        assert _config_email(temp_home) == "b@example.com"
        cfg = json.loads((temp_home / ".claude.json").read_text(encoding="utf-8"))
        assert cfg["projects"] == {"keep": True}, "the rest of ~/.claude.json survives"
        assert nxt._get_sequence_data()["activeAccountNumber"] == 2
        assert _live_refresh(temp_home) == "rt-2", "recovery never writes credentials"
        assert not _intent_path(nxt).exists()

    def test_the_next_switch_recovers_first(self, temp_home):
        s = _setup(temp_home)
        _kill_switch(s, after_write=True)

        nxt = _switcher()
        result = nxt.switch_to("2", json_output=True)

        # Rolled forward, so switching to 2 is now a no-op.
        assert result["switched"] is False
        assert _config_email(temp_home) == "b@example.com"
        assert not _intent_path(nxt).exists()

    def test_crash_before_the_credential_write_changes_nothing(self, temp_home):
        s = _setup(temp_home)
        before_cfg = (temp_home / ".claude.json").read_text(encoding="utf-8")
        _kill_switch(s, after_write=False)
        assert _intent_path(s).exists()

        nxt = _switcher()
        assert nxt.recover_interrupted_switch() == "not-landed"

        assert not _intent_path(nxt).exists()
        assert (temp_home / ".claude.json").read_text(encoding="utf-8") == before_cfg
        assert _live_refresh(temp_home) == "rt-1"
        assert nxt._get_sequence_data()["activeAccountNumber"] == 1

    def test_keychain_waits_out_a_late_security_write(self, temp_home):
        """On the Keychain a not-yet-landed target may still land (the killed
        aswap's `security` child), so a fresh intent is kept, untouched."""
        s = _setup(temp_home)
        _kill_switch(s, after_write=False)

        nxt = _switcher()
        with patch.object(nxt, "_use_keychain", return_value=True):
            assert nxt.recover_interrupted_switch() == "pending"
            assert _intent_path(nxt).exists()
            assert _config_email(temp_home) == "a@example.com"

            # The child finishes: now the target is live, and it rolls forward.
            (temp_home / ".claude" / ".credentials.json").write_text(_creds(2))
            assert nxt.recover_interrupted_switch() == "rolled-forward"
        assert _config_email(temp_home) == "b@example.com"

    def test_keychain_drops_a_stale_not_landed_intent(self, temp_home):
        s = _setup(temp_home)
        _kill_switch(s, after_write=False)
        path = _intent_path(s)
        intent = json.loads(path.read_text(encoding="utf-8"))
        intent["createdAt"] = time.time() - 3600
        path.write_text(json.dumps(intent), encoding="utf-8")

        nxt = _switcher()
        with patch.object(nxt, "_use_keychain", return_value=True):
            assert nxt.recover_interrupted_switch() == "not-landed"
        assert not path.exists()

    def test_corrupt_intent_is_deleted_without_crashing(self, temp_home):
        s = _setup(temp_home)
        before_cfg = (temp_home / ".claude.json").read_text(encoding="utf-8")
        for body in ("{not json", "[]", json.dumps({"to": {"number": "x"}}), ""):
            _intent_path(s).write_text(body, encoding="utf-8")
            assert s.recover_interrupted_switch() == "corrupt", body
            assert not _intent_path(s).exists()
        assert (temp_home / ".claude.json").read_text(encoding="utf-8") == before_cfg

        # And a corrupt intent never stops a switch.
        _intent_path(s).write_text("{not json", encoding="utf-8")
        assert s.switch_to("2", json_output=True)["switched"] is True
        assert not _intent_path(s).exists()

    def test_rotated_live_credential_changes_nothing_and_warns(self, temp_home):
        s = _setup(temp_home)
        _kill_switch(s, after_write=True)
        # Claude Code refreshed the live token after the kill: its refresh
        # token matches neither side any more.
        (temp_home / ".claude" / ".credentials.json").write_text(_creds(2, "-rotated"))

        nxt = _switcher()
        with patch.object(nxt._logger, "warning", wraps=nxt._logger.warning) as warn:
            assert nxt.recover_interrupted_switch() == "unknown"

        assert warn.call_count == 1
        assert "without changes" in warn.call_args.args[0]
        assert _config_email(temp_home) == "a@example.com"
        assert nxt._get_sequence_data()["activeAccountNumber"] == 1
        assert _live_refresh(temp_home) == "rt-2-rotated"
        assert not _intent_path(nxt).exists()


class TestAutoStartup:
    def test_run_loop_recovers_before_the_first_tick(self, temp_home):
        h = EngineHarness(temp_home)
        order = []

        def fake_tick():
            order.append("tick")
            h.engine.stop()
            return TickOutcome.NO_ACTION

        with patch.object(
            h.switcher, "recover_interrupted_switch",
            side_effect=lambda: order.append("recover"),
        ), patch.object(h.engine, "tick", side_effect=fake_tick), patch.object(
            h.engine, "_sleep"
        ):
            assert h.engine.run_loop() == 0
        assert order == ["recover", "tick"]
