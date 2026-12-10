"""A switch killed between its credential and config writes is repaired.

A switch writes the live credential (Step 3) and then ~/.claude.json's
oauthAccount (Step 4) separately. The rollback lives in memory, so a SIGKILL
between the two left the live login on the target while ~/.claude.json still
named the old account, and nothing repaired it (macOS e2e runs 47945551167,
48016973396, 48019493930, 48344882072: there the Keychain write is a
`security` child that finishes after its parent dies). The switch now writes a
small intent first; the next switch or `aswap auto` tick finishes or drops it.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import oauth
from claude_swap.credentials import ActiveCredentials
from claude_swap.exceptions import LockError, SwitchError
from claude_swap.models import Platform
from claude_swap.switcher import SWITCH_INTENT_FILENAME, ClaudeAccountSwitcher

from tests.test_autoswitch import EngineHarness, _usage


class _Killed(BaseException):
    """Stands in for SIGKILL: no ``except Exception`` (so no rollback) runs."""


@pytest.fixture(autouse=True)
def _no_profile_network():
    """The live-token owner lookup answers "unresolvable" unless a test says
    otherwise; the suite never reaches the profile endpoint."""
    with patch("claude_swap.oauth.fetch_oauth_profile", return_value=None) as fetch:
        yield fetch


def _creds(num: int, suffix: str = "") -> str:
    return json.dumps({"claudeAiOauth": {
        "accessToken": f"sk-{num}{suffix}", "refreshToken": f"rt-{num}{suffix}",
    }})


def _seed(s: ClaudeAccountSwitcher) -> None:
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
        if num not in data["sequence"]:
            data["sequence"].append(num)
        if data["activeAccountNumber"] is None:
            data["activeAccountNumber"] = num
        s._write_json(s.sequence_file, data)


def _make_live_1(temp_home: Path) -> None:
    # Account 1 is live, byte-identical to its backup (no profile lookup).
    (temp_home / ".claude" / ".credentials.json").write_text(_creds(1))
    (temp_home / ".claude.json").write_text(json.dumps({
        "oauthAccount": {"emailAddress": "a@example.com", "accountUuid": "uuid-1"},
        "projects": {"keep": True},
    }))


def _setup(temp_home: Path) -> ClaudeAccountSwitcher:
    s = _switcher()
    s._setup_directories()
    s._init_sequence_file()
    _seed(s)
    _make_live_1(temp_home)
    return s


def _switcher() -> ClaudeAccountSwitcher:
    """A fresh switcher: what the next aswap process starts with."""
    s = ClaudeAccountSwitcher()
    s.platform = Platform.LINUX
    return s


def _config(temp_home: Path) -> dict:
    return json.loads((temp_home / ".claude.json").read_text(encoding="utf-8"))


def _config_email(temp_home: Path) -> str:
    return _config(temp_home)["oauthAccount"]["emailAddress"]


def _live_path(temp_home: Path) -> Path:
    return temp_home / ".claude" / ".credentials.json"


def _live_refresh(temp_home: Path) -> str:
    live = _live_path(temp_home).read_text(encoding="utf-8")
    return json.loads(live)["claudeAiOauth"]["refreshToken"]


def _intent_path(s: ClaudeAccountSwitcher) -> Path:
    return s.backup_dir / SWITCH_INTENT_FILENAME


def _active(s: ClaudeAccountSwitcher) -> int:
    return s._get_sequence_data()["activeAccountNumber"]


def _kill_switch(s: ClaudeAccountSwitcher, *, after_write: bool) -> None:
    """Run ``switch_to("2")`` and kill it at the live credential write."""
    real_write = s._write_credentials

    def write_then_die(creds):
        if after_write:
            real_write(creds)
        raise _Killed()

    with patch.object(s, "_write_credentials", side_effect=write_then_die):
        with pytest.raises(_Killed):
            s.switch_to("2", json_output=True)


def _fail_after_config(s: ClaudeAccountSwitcher, exc: BaseException):
    """A ``_write_json`` double that raises ``exc`` at Step 5 (the roster
    write that follows Step 4's ~/.claude.json write)."""
    real = s._write_json
    config_path = s._get_claude_config_path()
    seen = {"config": False}

    def write(path, data):
        if Path(path) == config_path:
            real(path, data)
            seen["config"] = True
            return
        if Path(path) == s.sequence_file and seen["config"]:
            raise exc
        real(path, data)

    return patch.object(s, "_write_json", side_effect=write)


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

    def test_written_and_cleared_on_the_force_activation_path(self, temp_home):
        s = _setup(temp_home)
        seen = []
        real_write = s._write_credentials

        def spy(creds):
            seen.append(_intent_path(s).exists())
            real_write(creds)

        with patch.object(s, "_write_credentials", side_effect=spy):
            s.switch_to("2", json_output=True, force=True)

        assert seen == [True]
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
            with pytest.raises(SwitchError, match="rolled back"):
                s.switch_to("2", json_output=True)

        assert not _intent_path(s).exists()
        assert _live_refresh(temp_home) == "rt-1"
        assert _config_email(temp_home) == "a@example.com"

    def test_kept_after_a_step_3_exception_then_dropped(self, temp_home):
        """A credential write that raises may or may not have landed (a
        Keychain timeout can land the item), so the intent stays and the
        next recovery decides from what is live."""
        s = _setup(temp_home)
        with patch.object(s, "_write_credentials", side_effect=OSError("timed out")):
            with pytest.raises(OSError):
                s.switch_to("2", json_output=True)
        assert _intent_path(s).exists()

        assert _switcher().recover_interrupted_switch() == "not-landed"
        assert not _intent_path(s).exists()
        assert _config_email(temp_home) == "a@example.com"

    def test_failed_config_rollback_keeps_the_intent_and_recovery_restores(
        self, temp_home
    ):
        """Step 4 lands, Step 5 fails, the rollback restores the credential
        but not ~/.claude.json: live = previous account, config = target.
        Recovery must put the config back, not call it "nothing to undo"."""
        s = _setup(temp_home)
        config_path = s._get_claude_config_path()
        real_write_text = Path.write_text

        def write_text(self_, *args, **kwargs):
            if self_ == config_path:
                raise OSError("config locked by a reader")
            return real_write_text(self_, *args, **kwargs)

        with _fail_after_config(s, OSError("disk full")), patch.object(
            Path, "write_text", write_text
        ):
            with pytest.raises(SwitchError, match="rollback also failed"):
                s.switch_to("2", json_output=True)

        assert _intent_path(s).exists(), "a failed rollback keeps the intent"
        assert _live_refresh(temp_home) == "rt-1"
        assert _config_email(temp_home) == "b@example.com"

        nxt = _switcher()
        assert nxt.recover_interrupted_switch() == "not-landed"
        assert _config_email(temp_home) == "a@example.com"
        assert _config(temp_home)["projects"] == {"keep": True}
        assert _active(nxt) == 1
        assert not _intent_path(nxt).exists()

    def test_crash_during_rollback_after_config_restore_rolls_forward(
        self, temp_home
    ):
        """Step 5 fails; the rollback restores ~/.claude.json, then dies
        before restoring the credential: target live, previous config."""
        s = _setup(temp_home)
        real_write = s._write_credentials
        calls = []

        def write(creds):
            calls.append(creds)
            if len(calls) == 2:  # the rollback's credential restore
                raise _Killed()
            real_write(creds)

        with _fail_after_config(s, OSError("disk full")), patch.object(
            s, "_write_credentials", side_effect=write
        ):
            with pytest.raises(_Killed):
                s.switch_to("2", json_output=True)

        assert _live_refresh(temp_home) == "rt-2"
        assert _config_email(temp_home) == "a@example.com"

        nxt = _switcher()
        assert nxt.recover_interrupted_switch() == "rolled-forward"
        assert _config_email(temp_home) == "b@example.com"
        assert _active(nxt) == 2


class TestRecovery:
    def test_no_intent_costs_one_stat_and_no_lock(self, temp_home):
        s = _setup(temp_home)
        with patch(
            "claude_swap.switcher.FileLock", side_effect=AssertionError("locked")
        ), patch.object(
            s, "_read_credentials", side_effect=AssertionError("read")
        ), patch.object(
            s, "_read_switch_intent", side_effect=AssertionError("parsed")
        ):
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
        assert _config(temp_home)["projects"] == {"keep": True}
        assert _active(nxt) == 2
        assert _live_refresh(temp_home) == "rt-2", "recovery never writes credentials"
        assert not _intent_path(nxt).exists()

    def test_crash_after_step_4_before_step_5_rolls_forward(self, temp_home):
        s = _setup(temp_home)
        with _fail_after_config(s, _Killed()):
            with pytest.raises(_Killed):
                s.switch_to("2", json_output=True)
        assert _config_email(temp_home) == "b@example.com"
        assert _active(s) == 1

        nxt = _switcher()
        assert nxt.recover_interrupted_switch() == "rolled-forward"
        assert _active(nxt) == 2
        assert not _intent_path(nxt).exists()

    def test_roll_forward_writes_only_the_stored_identity_block(self, temp_home):
        """What lands in ~/.claude.json is the target's stored oauthAccount
        (the block Step 4 writes), with nothing taken from a credential."""
        s = _setup(temp_home)
        _kill_switch(s, after_write=True)

        nxt = _switcher()
        assert nxt.recover_interrupted_switch() == "rolled-forward"

        cfg_text = (temp_home / ".claude.json").read_text(encoding="utf-8")
        cfg = json.loads(cfg_text)
        stored = json.loads(nxt._read_account_config("2", "b@example.com"))
        assert cfg["oauthAccount"] == stored["oauthAccount"]
        assert set(cfg) == {"oauthAccount", "projects"}
        for secret in ("rt-1", "rt-2", "sk-1", "sk-2", "sha256:"):
            assert secret not in cfg_text

    @pytest.mark.parametrize(
        "stored", ["{torn", "[]", json.dumps({"no": "oauthAccount"})]
    )
    def test_unusable_target_config_backup_changes_nothing(self, temp_home, stored):
        s = _setup(temp_home)
        _kill_switch(s, after_write=True)
        s._write_account_config("2", "b@example.com", stored)

        nxt = _switcher()
        assert nxt.recover_interrupted_switch() == "unknown"
        assert _config_email(temp_home) == "a@example.com"
        assert _active(nxt) == 1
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

    def test_in_lock_recovery_runs_when_the_intent_appears_after_entry(
        self, temp_home
    ):
        """An intent left after switch_to's pre-lock check (another process
        killed in between) is still repaired under the lock, before the
        backup step: otherwise the live target credential is backed up into
        the slot ~/.claude.json still names, overwriting its only token."""
        s = _setup(temp_home)
        _kill_switch(s, after_write=True)

        nxt = _switcher()
        with patch.object(nxt, "recover_interrupted_switch", return_value=None):
            nxt.switch_to("2", json_output=True)

        assert nxt._read_account_credentials("1", "a@example.com") == _creds(1)
        assert _config_email(temp_home) == "b@example.com"
        assert _active(nxt) == 2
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
        assert _active(nxt) == 1

    def test_no_live_credential_outside_the_keychain_is_not_landed(self, temp_home):
        """Fresh machine: killed before the credential write, nothing live.
        On the file store an absent credential is final, not "pending"."""
        s = _setup(temp_home)
        _kill_switch(s, after_write=False)
        _live_path(temp_home).unlink()

        nxt = _switcher()
        assert nxt.recover_interrupted_switch() == "not-landed"
        assert not _intent_path(nxt).exists()

    _UNREADABLE = [
        ActiveCredentials("", True, True),            # Keychain unreadable
        ActiveCredentials(_creds(2), False, True),    # file covered a failed read
        ActiveCredentials(None, False, False),        # file read error
    ]

    @staticmethod
    def _age_intent(s: ClaudeAccountSwitcher, seconds: float) -> Path:
        path = _intent_path(s)
        intent = json.loads(path.read_text(encoding="utf-8"))
        intent["createdAt"] = time.time() - seconds
        path.write_text(json.dumps(intent), encoding="utf-8")
        return path

    @pytest.mark.parametrize("read", _UNREADABLE)
    def test_unreadable_live_store_waits_under_the_cap(self, temp_home, read):
        """A live store that could not be READ waits while the intent is
        young: the bytes (or their absence) may not be what landed."""
        s = _setup(temp_home)
        _kill_switch(s, after_write=True)
        path = self._age_intent(s, 5)

        nxt = _switcher()
        with patch.object(nxt, "_use_keychain", return_value=True), patch.object(
            nxt, "_read_active_credentials", return_value=read
        ):
            assert nxt.recover_interrupted_switch() == "pending"
        assert path.exists()
        assert _config_email(temp_home) == "a@example.com"

    def test_degraded_read_is_decided_on_its_bytes_past_the_cap(self, temp_home):
        """A Keychain unreadable for good (SSH session, locked keychain)
        degrades every read to the file: past the cap those bytes decide."""
        s = _setup(temp_home)
        _kill_switch(s, after_write=True)
        path = self._age_intent(s, 86400)

        nxt = _switcher()
        with patch.object(nxt, "_use_keychain", return_value=True), patch.object(
            nxt, "_read_active_credentials",
            return_value=ActiveCredentials(_creds(2), False, True),
        ), patch.object(nxt, "_keychain_write_may_be_in_flight", return_value=True):
            assert nxt.recover_interrupted_switch() == "rolled-forward"
        assert not path.exists()
        assert _config_email(temp_home) == "b@example.com"
        assert _active(nxt) == 2

    @pytest.mark.parametrize("read", [_UNREADABLE[0], _UNREADABLE[2]])
    def test_unreadable_live_store_is_dropped_past_the_cap(self, temp_home, read):
        s = _setup(temp_home)
        _kill_switch(s, after_write=True)
        path = self._age_intent(s, 86400)

        nxt = _switcher()
        with patch.object(nxt, "_use_keychain", return_value=True), patch.object(
            nxt, "_read_active_credentials", return_value=read
        ), patch.object(nxt._logger, "warning", wraps=nxt._logger.warning) as warn:
            assert nxt.recover_interrupted_switch() == "unknown"
        assert not path.exists()
        assert warn.call_count == 1
        assert "unreadable for" in warn.call_args.args[0]
        assert _config_email(temp_home) == "a@example.com"
        assert _active(nxt) == 1

    @pytest.mark.parametrize(("age", "orphan"), [(86400, True), (1, False)])
    def test_absent_keychain_credential_is_not_landed(self, temp_home, age, orphan):
        """A real absence on the Keychain (fresh macOS machine, direct
        activation killed before the `security` write) goes through the
        bounded rule: old, or no orphaned writer left -> settled at once."""
        s = _setup(temp_home)
        _kill_switch(s, after_write=False)
        path = _intent_path(s)
        intent = json.loads(path.read_text(encoding="utf-8"))
        intent["createdAt"] = time.time() - age
        path.write_text(json.dumps(intent), encoding="utf-8")

        nxt = _switcher()
        with patch.object(nxt, "_use_keychain", return_value=True), patch.object(
            nxt, "_read_active_credentials",
            return_value=ActiveCredentials("", False, False),
        ), patch.object(nxt, "_keychain_write_may_be_in_flight", return_value=orphan):
            assert nxt.recover_interrupted_switch() == "not-landed"
        assert not path.exists()
        assert _config_email(temp_home) == "a@example.com"

    def test_absent_credential_never_moves_the_config_back(self, temp_home):
        """Crash after Step 4, then the live credential is gone: ~/.claude.json
        names the target, but nothing proves the previous account is live
        either, so the config is left alone (with a warning)."""
        s = _setup(temp_home)
        with _fail_after_config(s, _Killed()):
            with pytest.raises(_Killed):
                s.switch_to("2", json_output=True)
        _live_path(temp_home).unlink()

        nxt = _switcher()
        with patch.object(nxt._logger, "warning", wraps=nxt._logger.warning) as warn:
            assert nxt.recover_interrupted_switch() == "not-landed"
        assert warn.call_count == 1
        assert "no live credential" in warn.call_args.args[0]
        assert _config_email(temp_home) == "b@example.com"
        assert not _intent_path(nxt).exists()

    def test_a_held_lock_is_a_switch_in_progress_not_an_error(self, temp_home):
        s = _setup(temp_home)
        _kill_switch(s, after_write=True)

        nxt = _switcher()
        with patch(
            "claude_swap.switcher.FileLock",
            side_effect=LockError("Failed to acquire lock"),
        ), patch.object(nxt._logger, "error") as error, patch.object(
            nxt._logger, "info", wraps=nxt._logger.info
        ) as info:
            assert nxt.recover_interrupted_switch() == "busy"
        error.assert_not_called()
        assert any("will retry next tick" in c.args[0] for c in info.call_args_list)
        assert _intent_path(nxt).exists()
        assert _config_email(temp_home) == "a@example.com"

    def test_keychain_waits_while_a_security_write_may_land(self, temp_home):
        """On the Keychain a not-yet-landed target may still land (the killed
        aswap's `security` child), so a fresh intent is kept, untouched."""
        s = _setup(temp_home)
        _kill_switch(s, after_write=False)

        nxt = _switcher()
        with patch.object(nxt, "_use_keychain", return_value=True), patch.object(
            nxt, "_keychain_write_may_be_in_flight", return_value=True
        ):
            assert nxt.recover_interrupted_switch() == "pending"
            assert _intent_path(nxt).exists()
            assert _config_email(temp_home) == "a@example.com"

            # The child finishes: now the target is live, and it rolls forward.
            _live_path(temp_home).write_text(_creds(2))
            assert nxt.recover_interrupted_switch() == "rolled-forward"
        assert _config_email(temp_home) == "b@example.com"

    def test_keychain_settles_at_once_when_no_security_process_runs(self, temp_home):
        s = _setup(temp_home)
        _kill_switch(s, after_write=False)

        nxt = _switcher()
        with patch.object(nxt, "_use_keychain", return_value=True), patch.object(
            nxt, "_keychain_write_may_be_in_flight", return_value=False
        ):
            assert nxt.recover_interrupted_switch() == "not-landed"
        assert not _intent_path(nxt).exists()

    def test_keychain_drops_a_stale_not_landed_intent(self, temp_home):
        s = _setup(temp_home)
        _kill_switch(s, after_write=False)
        path = _intent_path(s)
        intent = json.loads(path.read_text(encoding="utf-8"))
        intent["createdAt"] = time.time() - 3600
        path.write_text(json.dumps(intent), encoding="utf-8")

        nxt = _switcher()
        with patch.object(nxt, "_use_keychain", return_value=True), patch.object(
            nxt, "_keychain_write_may_be_in_flight", return_value=True
        ):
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


class TestRotatedLiveCredential:
    """Claude Code refreshed the live token after the kill, so its refresh
    token matches neither side; the owner is looked up over the network
    (pre-lock call sites only) and decides."""

    def _rotated(self, temp_home, num: int) -> ClaudeAccountSwitcher:
        s = _setup(temp_home)
        _kill_switch(s, after_write=num == 2)
        _live_path(temp_home).write_text(_creds(num, "-rotated"))
        return _switcher()

    @staticmethod
    def _profile(num: int) -> dict:
        return {
            "uuid": f"uuid-{num}",
            "email": "a@example.com" if num == 1 else "b@example.com",
            "organizationUuid": "",
        }

    def test_resolved_to_the_target_rolls_forward(self, temp_home, _no_profile_network):
        nxt = self._rotated(temp_home, 2)
        _no_profile_network.return_value = self._profile(2)

        assert nxt.recover_interrupted_switch() == "rolled-forward"
        assert _no_profile_network.call_count == 1
        assert _config_email(temp_home) == "b@example.com"
        assert _active(nxt) == 2
        assert _live_refresh(temp_home) == "rt-2-rotated"
        assert not _intent_path(nxt).exists()

    def test_resolved_to_the_previous_account_drops(self, temp_home, _no_profile_network):
        nxt = self._rotated(temp_home, 1)
        _no_profile_network.return_value = self._profile(1)

        assert nxt.recover_interrupted_switch() == "not-landed"
        assert _config_email(temp_home) == "a@example.com"
        assert _active(nxt) == 1
        assert not _intent_path(nxt).exists()

    def test_lookup_failure_changes_nothing_and_warns(self, temp_home, _no_profile_network):
        nxt = self._rotated(temp_home, 2)  # offline: the fixture answers None

        with patch.object(nxt._logger, "warning", wraps=nxt._logger.warning) as warn:
            assert nxt.recover_interrupted_switch() == "unknown"

        assert _no_profile_network.call_count == 1
        assert warn.call_count == 1
        assert "without changes" in warn.call_args.args[0]
        assert _config_email(temp_home) == "a@example.com"
        assert _active(nxt) == 1
        assert _live_refresh(temp_home) == "rt-2-rotated"
        assert not _intent_path(nxt).exists()

    def test_in_lock_recovery_never_looks_up(self, temp_home, _no_profile_network):
        nxt = self._rotated(temp_home, 2)
        _no_profile_network.return_value = self._profile(2)

        assert nxt.recover_interrupted_switch(resolve_owner=False) == "unknown"
        _no_profile_network.assert_not_called()
        assert _config_email(temp_home) == "a@example.com"

    def test_answer_ignored_when_the_credential_moved_since(self, temp_home):
        nxt = self._rotated(temp_home, 2)
        assert nxt._run_locked_recovery(
            live_owner=("target", _creds(2, "-something-else"))
        ) == "unknown"
        assert _config_email(temp_home) == "a@example.com"


class TestAutoTick:
    def _half_done(self, temp_home) -> EngineHarness:
        h = EngineHarness(temp_home)
        _seed(h.switcher)
        _make_live_1(temp_home)
        _kill_switch(h.switcher, after_write=True)
        assert _config_email(temp_home) == "a@example.com"
        return h

    def test_a_tick_repairs_a_half_done_switch(self, temp_home):
        h = self._half_done(temp_home)

        h.tick_with_usage({"1": _usage(10.0), "2": _usage(10.0)})

        assert _config_email(temp_home) == "b@example.com"
        assert _active(h.switcher) == 2
        assert not _intent_path(h.switcher).exists()

    def test_run_loop_repairs_before_its_first_evaluation(self, temp_home):
        h = self._half_done(temp_home)
        seen = []

        def inner():
            seen.append(_config_email(temp_home))
            h.engine.stop()
            from claude_swap.autoswitch import TickOutcome
            return TickOutcome.NO_ACTION

        with patch.object(h.engine, "_tick_inner", side_effect=inner), patch.object(
            h.engine, "_sleep"
        ):
            assert h.engine.run_loop() == 0
        assert seen == ["b@example.com"]

    def test_a_tick_without_an_intent_only_stats(self, temp_home):
        h = EngineHarness(temp_home)
        _seed(h.switcher)
        _make_live_1(temp_home)
        with patch.object(
            h.switcher, "_run_locked_recovery", side_effect=AssertionError("locked")
        ), patch.object(
            h.switcher, "_read_switch_intent", side_effect=AssertionError("read")
        ), patch.object(
            h.switcher, "recover_interrupted_switch",
            wraps=h.switcher.recover_interrupted_switch,
        ) as recover:
            h.tick_with_usage({"1": _usage(10.0), "2": _usage(10.0)})
        assert recover.call_count == 1

    def test_a_dry_run_tick_does_not_recover(self, temp_home):
        h = self._half_done(temp_home)
        h.engine.dry_run = True
        h.tick_with_usage({"1": _usage(10.0), "2": _usage(10.0)})
        assert _config_email(temp_home) == "a@example.com"
        assert _intent_path(h.switcher).exists()


class TestOrphanedSecurityProbe:
    """``pgrep -P 1 -x security``: only a ``security`` launchd adopted (its
    aswap parent died) counts; an unanswerable probe counts as running."""

    @pytest.mark.parametrize(("rc", "running"), [(0, True), (1, False), (2, True)])
    def test_exit_codes(self, rc, running):
        from claude_swap import macos_keychain

        done = type("Done", (), {"returncode": rc})()
        with patch.object(macos_keychain.subprocess, "run", return_value=done) as run:
            assert macos_keychain.orphaned_security_running() is running
        assert run.call_args.args[0] == ["pgrep", "-P", "1", "-x", "security"]

    def test_probe_failure_counts_as_running(self):
        from claude_swap import macos_keychain

        with patch.object(macos_keychain.subprocess, "run", side_effect=OSError("no pgrep")):
            assert macos_keychain.orphaned_security_running() is True
