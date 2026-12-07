"""Tests for email verification in create-key (console.py + inbox.py)."""
from __future__ import annotations

import pytest

from claude_swap.inbox import extract_verification_code, message_code, wait_for_code


class TestExtractVerificationCode:
    def test_finds_six_digit_code(self):
        assert extract_verification_code("Your code is 482910. Use it now.") == "482910"

    def test_first_code_wins(self):
        assert extract_verification_code("Code: 123456 or 789012") == "123456"

    def test_no_code_returns_none(self):
        assert extract_verification_code("No code here.") is None

    def test_finds_seven_digit_code(self):
        assert extract_verification_code("Value is 1234567") == "1234567"

    def test_finds_eight_digit_code(self):
        assert extract_verification_code("Your code is 48291037. Use it now.") == "48291037"

    def test_five_digits_not_matched(self):
        assert extract_verification_code("Value is 12345 only") is None

    def test_nine_digits_not_matched(self):
        assert extract_verification_code("Value is 123456789") is None

    def test_embedded_in_html(self):
        html = '<td style="font-size: 32px;">482910</td>'
        assert extract_verification_code(html) == "482910"

    def test_eight_digit_in_html(self):
        html = '<td style="font-size: 32px;">48291037</td>'
        assert extract_verification_code(html) == "48291037"


class TestMessageCode:
    def _make_email(self, body_text: str) -> bytes:
        from email.mime.text import MIMEText
        msg = MIMEText(body_text)
        msg["From"] = "noreply@mail.anthropic.com"
        msg["Subject"] = "Verification code"
        return msg.as_bytes()

    def test_extracts_code_from_email(self):
        raw = self._make_email("Your verification code is 937281. It expires in 10 minutes.")
        assert message_code(raw) == "937281"

    def test_no_code_returns_none(self):
        raw = self._make_email("Welcome to the Console.")
        assert message_code(raw) is None


class TestWaitForCode:
    def test_returns_code_on_first_poll(self):
        source = _FakeSource("112233")
        code = wait_for_code([source], [set()], timeout_s=5, poll_s=0.01)
        assert code == "112233"

    def test_returns_none_on_timeout(self):
        source = _FakeSource(None)
        code = wait_for_code([source], [set()], timeout_s=0.05, poll_s=0.01,
                             clock=_clock(steps=5))
        assert code is None

    def test_stops_when_stop_is_set(self):
        source = _FakeSource(None)
        code = wait_for_code([source], [set()], timeout_s=60, poll_s=0.01,
                             stop=lambda: True)
        assert code is None


class TestCodeNeverPrinted:
    """The verification code must never appear in stdout, stderr or log output."""

    def test_wait_for_code_never_prints_the_code(self, capsys):
        import logging
        handler = logging.StreamHandler()
        log = logging.getLogger("claude_swap.console")
        log.addHandler(handler)
        try:
            secret = "948372"
            source = _FakeSource(secret)
            code = wait_for_code([source], [set()], timeout_s=5, poll_s=0.01)
            assert code == secret
            captured = capsys.readouterr()
            assert secret not in captured.out
            assert secret not in captured.err
        finally:
            log.removeHandler(handler)

    def test_extract_does_not_log_the_code(self, capsys):
        secret = "571839"
        result = extract_verification_code(f"Your code is {secret}.")
        assert result == secret
        captured = capsys.readouterr()
        assert secret not in captured.out
        assert secret not in captured.err

    def test_message_code_does_not_log_the_code(self, capsys):
        from email.mime.text import MIMEText
        secret = "204816"
        msg = MIMEText(f"Code: {secret}")
        msg["From"] = "noreply@anthropic.com"
        msg["Subject"] = "Verify"
        result = message_code(msg.as_bytes())
        assert result == secret
        captured = capsys.readouterr()
        assert secret not in captured.out
        assert secret not in captured.err


class _FakeSource:
    def __init__(self, code: str | None):
        self._code = code
        self.address = "test@test.com"

    def find_code(self, snap):
        return self._code

    def close(self):
        pass


def _clock(steps=0):
    """A clock that advances past the deadline after ``steps`` calls."""
    t = [0.0]
    def tick():
        t[0] += 100.0 if t[0] > 0 and steps == 0 else 0.01
        return t[0]
    return tick
