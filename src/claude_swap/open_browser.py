"""``aswap open``: open claude.ai (or the Console) signed in as an account."""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

from claude_swap.billing_session import (
    SessionStore,
    find_chrome,
    profile_dir,
    session_usable,
)
from claude_swap.paths import get_backup_root

_CLAUDE_AI = "https://claude.ai"
_CONSOLE = "https://console.anthropic.com"
_CVP_ACCOUNT = 14


def _open_profile_dir(root: Path, email: str) -> Path:
    """Dedicated per-account profile for ``aswap open`` (not the login profile)."""
    import re

    slug = re.sub(r"[^a-z0-9._-]", "_", email.lower())
    d = root / "open" / slug
    d.mkdir(parents=True, exist_ok=True)
    return d


def _copy_session_cookie(src_profile: Path, dst_profile: Path) -> bool:
    """Copy Cookies DB from the login profile to the open profile.

    Chrome stores cookies in ``<profile>/Default/Cookies`` (SQLite).
    Copying the file while Chrome is NOT running on either profile is safe.
    """
    src = src_profile / "Default" / "Cookies"
    if not src.is_file():
        src = src_profile / "Default" / "Network" / "Cookies"
    if not src.is_file():
        return False
    dst_dir = dst_profile / "Default" / "Network"
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / "Cookies"
    import shutil

    shutil.copy2(src, dst)
    dst_dir2 = dst_profile / "Default"
    dst2 = dst_dir2 / "Cookies"
    if not dst2.exists():
        shutil.copy2(src, dst2)
    return True


def _launch_chrome(
    chrome: Path,
    profile: Path,
    urls: list[str],
) -> subprocess.Popen:
    cmd = [
        str(chrome),
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        *urls,
    ]
    return subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def open_command(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="aswap open",
        description="Open claude.ai in a browser, signed in as the chosen account.",
    )
    parser.add_argument(
        "account",
        metavar="NUM|EMAIL",
        help="account number or email",
    )
    parser.add_argument(
        "--url",
        metavar="PATH",
        default=None,
        help="path after claude.ai (e.g. /design, /chat, /settings)",
    )
    parser.add_argument(
        "-c",
        "--console",
        action="store_true",
        help="also open the Claude Console in a second tab",
    )
    parser.add_argument("--chrome", metavar="PATH", default=None)
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)

    from claude_swap.switcher import AccountNotFoundError, ClaudeAccountSwitcher

    sw = ClaudeAccountSwitcher(debug=args.debug)
    try:
        account_num, email, org_uuid = sw.resolve_account(args.account)
    except AccountNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    num = int(account_num)
    if num == _CVP_ACCOUNT:
        print(f"Error: account #{_CVP_ACCOUNT} is reserved and cannot be opened.", file=sys.stderr)
        sys.exit(1)

    seq_data = sw._get_sequence_data() or {}
    if sw._disabled_from_data(seq_data, account_num):
        print(f"Error: Account-{account_num} ({email}) is disabled.", file=sys.stderr)
        sys.exit(1)

    try:
        identities = {account_num: (email, org_uuid)}
        usage_row = sw._usage_store.get(account_num, identities) if hasattr(sw, "_usage_store") else None
        if usage_row:
            seven_day = usage_row.get("seven_day") or {}
            pct = seven_day.get("percentUsed", 0) if isinstance(seven_day, dict) else 0
            if pct >= 100:
                print(f"Warning: Account-{account_num} ({email}) is at {pct}% weekly usage.", file=sys.stderr)
    except Exception:  # noqa: BLE001, S110
        pass

    root = sw.backup_dir
    store = SessionStore(root)
    identity = (email, org_uuid)
    row = store.get(identity)

    if not row or not session_usable(row):
        print(f"Session for {email} is dead or missing — re-logging in...")
        from claude_swap import relogin

        relogin.login_auto(sw, account_num, timeout_s=300)
        row = store.get(identity)
        if not row or not session_usable(row):
            print(f"Error: re-login failed for {email}.", file=sys.stderr)
            sys.exit(1)

    login_profile = profile_dir(root, email)
    if not login_profile.is_dir():
        print(f"Error: no browser profile for {email}. Run: aswap login {account_num} --auto", file=sys.stderr)
        sys.exit(1)
    open_prof = login_profile

    target_url = _CLAUDE_AI
    if args.url:
        path = args.url if args.url.startswith("/") else f"/{args.url}"
        target_url = f"{_CLAUDE_AI}{path}"

    urls = [target_url]
    if args.console:
        urls.append(_CONSOLE)

    chrome = find_chrome(args.chrome)
    proc = _launch_chrome(chrome, open_prof, urls)

    print(f"Opened Account-{account_num} ({email})")
    print(f"  Profile: {open_prof}")
    print(f"  URLs: {', '.join(urls)}")
    print(f"  PID: {proc.pid}")
