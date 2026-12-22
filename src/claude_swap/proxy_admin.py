"""Manage Anthropic paid keys on the proxy store via the admin API.

``aswap proxy add-key``, ``set-end-date`` and ``remove-key`` read secrets from
local files and DPAPI, call the proxy's admin endpoints, and print only
sha8 identifiers — no key value ever enters a transcript.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

_FP8_RE = re.compile(r"^[0-9a-f]{8}$")

DEFAULT_PROXY_URL = "https://proxyai.devino.ca"
USER_AGENT = "aswap-proxy-admin"
ADMIN_KEY_DPAPI_NAME = "free-tools-proxy-admin-key"


# The proxy refuses a date about 30 days away: that is what a new key carries by itself.
_ENDS_THEN = ("say that a date about 30 days away really is the credit's end; "
              "without it the proxy refuses such a date")


def _fp8(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def _read_admin_key() -> str:
    """Read the proxy ADMIN_API_KEY from its DPAPI secret. Never printed."""
    from claude_swap.console import dpapi_decrypt_key, _dpapi_supported
    if not _dpapi_supported():
        print("error: proxy admin key requires Windows DPAPI", file=sys.stderr)
        sys.exit(1)
    return dpapi_decrypt_key(ADMIN_KEY_DPAPI_NAME)


def _api(method: str, url: str, admin_key: str,
         body: dict | None = None, timeout: float = 30.0) -> dict:
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"x-api-key": admin_key, "content-type": "application/json",
                 # Cloudflare answers urllib's default User-Agent with 403
                 # "error code: 1010" before the proxy sees the request.
                 "user-agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            err = json.loads(exc.read())
        except Exception:
            err = {}
        msg = str(err.get("error", "unknown"))[:120]
        msg = re.sub(r"sk-ant-\S+", "<key>", msg)
        print(f"error: HTTP {exc.code}: {msg}", file=sys.stderr)
        fp8 = err.get("fp8", "")
        if fp8 and _FP8_RE.match(str(fp8)):
            print(f"  fp8={fp8}", file=sys.stderr)
        sys.exit(1)
    except (urllib.error.URLError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)


def _add_key(args: argparse.Namespace) -> None:
    key_file = Path(args.key_file)
    if not key_file.is_file():
        print(f"error: key file not found: {key_file}", file=sys.stderr)
        sys.exit(1)
    raw_key = key_file.read_text().strip()
    if not raw_key:
        print("error: key file is empty", file=sys.stderr)
        sys.exit(1)

    admin_key = _read_admin_key()
    url = f"{args.proxy_url.rstrip('/')}/api/admin/paid-keys"
    body: dict = {"key": raw_key, "by": "aswap proxy add-key"}
    if args.label:
        body["label"] = args.label
    if args.org:
        body["org"] = args.org
    if args.expires_at:
        body["expires_at"] = args.expires_at
    if args.credit_ends_then:
        body["expires_is_credit_end"] = True
    if args.grant_usd is not None:
        body["grant_usd"] = args.grant_usd
    if args.credit_usd is not None:
        body["credit_usd"] = args.credit_usd

    result = _api("POST", url, admin_key, body)
    fp8 = result.get("fp8", _fp8(raw_key))
    created = result.get("created", "?")
    label = result.get("label", args.label or "")
    print(f"added fp8={fp8} label={label} created={created}")
    if created is False and args.expires_at:
        print(f"  it was stored before; its end date stays {result.get('expires_at', 'as it was')} "
              f"(to correct it: aswap proxy set-end-date {fp8} <ISO>)")


def _set_end_date(args: argparse.Namespace) -> None:
    if not _FP8_RE.match(args.fp8):
        print(f"error: fp8 must be 8 lowercase hex chars, got {args.fp8!r}", file=sys.stderr)
        sys.exit(1)
    body: dict = {"expires_at": args.expires_at}
    if args.credit_ends_then:
        body["expires_is_credit_end"] = True
    url = f"{args.proxy_url.rstrip('/')}/api/admin/paid-keys/{args.fp8}"
    result = _api("PATCH", url, _read_admin_key(), body)
    print(f"end date fp8={args.fp8} was={result.get('expires_at_was')} now={result.get('expires_at')}")


def _remove_key(args: argparse.Namespace) -> None:
    if not _FP8_RE.match(args.fp8):
        print(f"error: fp8 must be 8 lowercase hex chars, got {args.fp8!r}", file=sys.stderr)
        sys.exit(1)
    admin_key = _read_admin_key()
    url = f"{args.proxy_url.rstrip('/')}/api/admin/paid-keys/{args.fp8}"
    result = _api("DELETE", url, admin_key)
    removed = result.get("removed", True)
    print(f"removed fp8={args.fp8} removed={removed}")


def proxy_command(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="aswap proxy",
        description="Manage paid keys on the AI proxy store.",
    )
    sub = parser.add_subparsers(dest="action")

    p_add = sub.add_parser("add-key",
                           help="add an Anthropic key to the proxy paid-key store")
    p_add.add_argument("--key-file", required=True, metavar="PATH",
                       help="file containing the raw API key (never printed)")
    p_add.add_argument("--label", help="human label for this key")
    p_add.add_argument("--org", help="Console org id (first 8 hex)")
    p_add.add_argument("--expires-at", metavar="ISO",
                       help="when the CREDIT ends (ISO 8601), as `aswap console status` shows it; "
                            "NOT the key's own 30-day expiry")
    p_add.add_argument("--credit-ends-then", action="store_true", help=_ENDS_THEN)
    p_add.add_argument("--grant-usd", type=float, metavar="N",
                       help="monthly grant amount")
    p_add.add_argument("--credit-usd", type=float, metavar="N",
                       help="current credit balance")
    p_add.add_argument("--proxy-url", default=DEFAULT_PROXY_URL,
                       help=f"proxy base URL (default: {DEFAULT_PROXY_URL})")

    p_date = sub.add_parser("set-end-date",
                            help="correct when a stored key's credit ends; the key is not touched")
    p_date.add_argument("fp8", help="the key's sha256 fingerprint (first 8 hex)")
    p_date.add_argument("expires_at", metavar="ISO", help="when the CREDIT ends (ISO 8601)")
    p_date.add_argument("--credit-ends-then", action="store_true", help=_ENDS_THEN)
    p_date.add_argument("--proxy-url", default=DEFAULT_PROXY_URL,
                        help=f"proxy base URL (default: {DEFAULT_PROXY_URL})")

    p_rm = sub.add_parser("remove-key",
                          help="remove an Anthropic key from the proxy paid-key store")
    p_rm.add_argument("fp8", help="the key's sha256 fingerprint (first 8 hex)")
    p_rm.add_argument("--proxy-url", default=DEFAULT_PROXY_URL,
                      help=f"proxy base URL (default: {DEFAULT_PROXY_URL})")

    args = parser.parse_args(argv)
    if args.action is None:
        parser.error("a subcommand is required: add-key | set-end-date | remove-key")

    if args.action == "add-key":
        _add_key(args)
    elif args.action == "set-end-date":
        _set_end_date(args)
    elif args.action == "remove-key":
        _remove_key(args)
