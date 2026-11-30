"""``aswap open``: open claude.ai (or the Console) signed in as an account.

Uses a **separate view profile** per account (``<root>/view/<email>``) and
injects the stored ``sessionKey`` cookie via CDP, so the login/relogin
profiles are never touched and a "Log out" in the browser only kills the
view session.
"""

from __future__ import annotations

import argparse
import http.client
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from claude_swap.billing_session import (
    CaptureError,
    SessionStore,
    find_chrome,
    session_usable,
)

_CLAUDE_AI = "https://claude.ai"
_CVP_ACCOUNT = 14


def _view_profile_dir(root: Path, email: str) -> Path:
    slug = re.sub(r"[^a-z0-9._-]", "_", email.lower())
    d = root / "view" / slug
    d.mkdir(parents=True, exist_ok=True)
    return d


def _profile_locked(profile: Path) -> bool:
    lock = profile / "SingletonLock"
    port = profile / "DevToolsActivePort"
    return lock.exists() or port.exists()


def _read_cdp_port(profile: Path, timeout: float = 10.0) -> int:
    port_file = profile / "DevToolsActivePort"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if port_file.exists():
            try:
                return int(port_file.read_text().splitlines()[0])
            except (ValueError, IndexError, OSError):
                pass
        time.sleep(0.3)
    raise CaptureError("Chrome did not write DevToolsActivePort")


def _cdp_set_cookie(
    port: int,
    name: str,
    value: str,
    domain: str,
    *,
    path: str = "/",
    secure: bool = True,
    http_only: bool = True,
    same_site: str = "Lax",
) -> None:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", "/json")
    tabs = json.loads(conn.getresponse().read())
    ws_url = tabs[0]["webSocketDebuggerUrl"] if tabs else None
    if not ws_url:
        raise CaptureError("no tab found for CDP cookie injection")
    conn.close()

    import websocket

    ws = websocket.create_connection(ws_url, timeout=10)
    ws.send(json.dumps({"id": 0, "method": "Network.enable", "params": {}}))
    ws.recv()
    msg = {
        "id": 1,
        "method": "Network.setCookie",
        "params": {
            "name": name,
            "value": value,
            "domain": domain,
            "path": path,
            "secure": secure,
            "httpOnly": http_only,
            "sameSite": same_site,
            "expires": time.time() + 30 * 86400,
        },
    }
    ws.send(json.dumps(msg))
    resp = json.loads(ws.recv())
    ws.close()
    conn.close()
    if not resp.get("result", {}).get("success", False):
        raise CaptureError(f"CDP Network.setCookie failed: {resp}")


def _cdp_navigate(port: int, url: str) -> None:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", "/json")
    tabs = json.loads(conn.getresponse().read())
    if not tabs:
        return
    ws_url = tabs[0]["webSocketDebuggerUrl"]

    import websocket

    ws = websocket.create_connection(ws_url, timeout=10)
    ws.send(json.dumps({"id": 1, "method": "Page.navigate", "params": {"url": url}}))
    ws.recv()
    ws.close()
    conn.close()


def _weekly_pct(sw: Any, account_num: str, email: str, org_uuid: str) -> float | None:
    """Read the 7-day usage percentage from the cached usage store."""
    try:
        store = sw._usage_store
        rows = store._read_rows()
        row = rows.get(account_num)
        if not isinstance(row, dict):
            return None
        identity = row.get("identity")
        if identity != [email, org_uuid]:
            return None
        last_good = row.get("lastGood")
        if not isinstance(last_good, dict):
            return None
        seven_day = last_good.get("seven_day")
        if not isinstance(seven_day, dict):
            return None
        pct = seven_day.get("pct")
        return float(pct) if isinstance(pct, (int, float)) and not isinstance(pct, bool) else None
    except Exception:  # noqa: BLE001
        return None


def open_command(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="aswap open",
        description="Open claude.ai in a browser, signed in as the chosen account.",
    )
    parser.add_argument("account", metavar="NUM|EMAIL")
    parser.add_argument("--url", metavar="PATH", default=None,
                        help="path on claude.ai (e.g. /design, /chat)")
    parser.add_argument("-c", "--console", action="store_true",
                        help="also open the Claude Console in a second tab")
    parser.add_argument("--chrome", metavar="PATH", default=None)
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)

    from claude_swap.switcher import AccountNotFoundError, ClaudeAccountSwitcher

    try:
        sw = ClaudeAccountSwitcher(debug=args.debug)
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

    pct = _weekly_pct(sw, account_num, email, org_uuid)
    if pct is not None and pct >= 100:
        print(f"Warning: Account-{account_num} ({email}) is at {pct:.0f}% weekly usage.", file=sys.stderr)

    root = sw.backup_dir
    store = SessionStore(root)
    identity = (email, org_uuid)
    row = store.get(identity)

    if not row or not session_usable(row):
        answer = input(f"Session for {email} is dead or missing. Re-login now? [y/N] ")
        if answer.strip().lower() != "y":
            print("Aborted.", file=sys.stderr)
            sys.exit(1)
        from claude_swap import relogin
        relogin.login_auto(sw, account_num, timeout_s=300)
        row = store.get(identity)
        if not row or not session_usable(row):
            print(f"Error: re-login failed for {email}.", file=sys.stderr)
            sys.exit(1)

    session_key = row["sessionKey"]

    console_session_key = None
    if args.console:
        from claude_swap.console import session_store as console_session_store
        console_store = console_session_store(root)
        console_row = console_store.get((email, ""))
        if not console_row or not session_usable(console_row):
            print(f"Warning: no Console session for {email}. Run: aswap login {account_num} -c", file=sys.stderr)
        else:
            console_session_key = console_row["sessionKey"]

    view_profile = _view_profile_dir(root, email)
    if _profile_locked(view_profile):
        print(f"Error: view profile for {email} is already in use (another Chrome has it open).", file=sys.stderr)
        sys.exit(1)

    try:
        chrome = find_chrome(args.chrome)
    except (CaptureError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    proc = subprocess.Popen(
        [str(chrome), f"--user-data-dir={view_profile}",
         "--remote-debugging-port=0", "--no-first-run", "--no-default-browser-check",
         "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    try:
        port = _read_cdp_port(view_profile)
        _cdp_set_cookie(port, "sessionKey", session_key, ".claude.ai")

        if console_session_key:
            _cdp_set_cookie(port, "sessionKey", console_session_key, ".platform.claude.com")

        target_url = _CLAUDE_AI
        if args.url:
            path = args.url if args.url.startswith("/") else f"/{args.url}"
            target_url = f"{_CLAUDE_AI}{path}"
        _cdp_navigate(port, target_url)

        if console_session_key:
            from claude_swap import endpoints
            console_base = endpoints.console_base()
            import websocket
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/json/version")
            info = json.loads(conn.getresponse().read())
            ws = websocket.create_connection(info["webSocketDebuggerUrl"], timeout=10)
            ws.send(json.dumps({"id": 1, "method": "Target.createTarget",
                                "params": {"url": console_base}}))
            ws.recv()
            ws.close()
            conn.close()

    except (CaptureError, OSError, ConnectionRefusedError) as e:
        print(f"Error launching browser: {e}", file=sys.stderr)
        proc.terminate()
        sys.exit(1)

    print(f"Opened Account-{account_num} ({email})")
    print(f"  Profile: {view_profile}")
    if args.url:
        print(f"  URL: {target_url}")
    if args.console and console_session_key:
        print(f"  Console: yes")
    print(f"  PID: {proc.pid}")
