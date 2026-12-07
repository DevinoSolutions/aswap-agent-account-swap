"""Read ChatGPT subscription and OpenAI API credit status per Codex account.

``aswap openai status`` reads each Codex account's ChatGPT plan type and
checks whether it includes OpenAI API credit (ChatGPT Pro/Business do;
Plus/Free do not).  Read-only: nothing is linked, spent or changed.

The plan type comes from the JWT claims the Codex CLI stores locally,
mapped to the marketing tier name (e.g. ``prolite`` → ``Pro 100``).
The subscription details come from the chatgpt.com backend-api.

Official source: help.openai.com/en/articles/20001626
Eligible tiers: Pro 100 ($100), Pro 200 ($200), Pro 500 ($500),
Business Standard ($20/seat, pooled to $500), Business Premium
($100/seat, pooled to $500).  Credit eligible after 7 days on the plan.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from claude_swap.codex import (
    CodexAccountSwitcher,
    _plan_type_from_auth,
)
from claude_swap.codex_usage import (
    DEFAULT_CHATGPT_BASE_URL,
    CodexUsageError,
    _headers,
)

# JWT plan_type → (marketing name, eligible for API credit, credit amount).
# Unknown plans show as "unproven" — never print "not eligible" for a plan
# we haven't verified.
PLAN_MAP: dict[str, tuple[str, bool, str]] = {
    "prolite": ("Pro 100", True, "$100/mo"),
    "pro": ("Pro 200", True, "$200/mo"),
    "pro500": ("Pro 500", True, "$500/mo"),
    "business": ("Business", True, "$20-$100/seat (pooled, cap $500)"),
    "team": ("Business", True, "$20-$100/seat (pooled, cap $500)"),
    "plus": ("Plus", False, ""),
    "free": ("Free", False, ""),
}


def map_plan(jwt_plan: str) -> tuple[str, bool | None, str]:
    """Map a JWT plan_type to (display name, eligible, credit note).

    Returns eligible=None for unknown plans (unproven).
    """
    if not jwt_plan:
        return ("unknown", None, "")
    entry = PLAN_MAP.get(jwt_plan.lower())
    if entry:
        return entry
    return (f"unproven ({jwt_plan})", None, "")


@dataclass
class OpenAIStatus:
    email: str
    number: str
    plan_raw: str
    plan_display: str
    eligible: bool | None  # None = unproven (unknown plan)
    credit_note: str
    credit_linked: bool | None  # None = could not check
    credit_usd: float | None
    credit_total_usd: float | None
    expires_at: str | None
    org_id: str | None
    org_name: str | None
    error: str | None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


def _safe_url(base_url: str, path: str) -> str:
    """Build a URL from base + path, using urlparse for safety."""
    parsed = urllib.parse.urlparse(base_url.rstrip("/"))
    base = parsed.geturl()
    if parsed.hostname == "chatgpt.com" and "/backend-api" not in parsed.path:
        base = f"{base}/backend-api"
    return f"{base}/{path.lstrip('/')}"


def _fetch_json(url: str, headers: dict, *, timeout: float = 10.0) -> dict[str, Any]:
    """GET a JSON endpoint. Raises CodexUsageError on auth/network/HTML errors."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if not body.strip().startswith(("{", "[")):
                raise CodexUsageError(
                    "got HTML instead of JSON (possible Cloudflare challenge)")
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise CodexUsageError(
                "ChatGPT token expired; run 'codex login' then 'aswap codex add'",
                status_code=exc.code,
            ) from exc
        raise CodexUsageError(
            f"request failed ({exc.code})", status_code=exc.code) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise CodexUsageError(f"request failed: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise CodexUsageError(f"invalid JSON: {exc}") from exc


def fetch_subscription(
    auth: dict[str, Any],
    *,
    base_url: str = DEFAULT_CHATGPT_BASE_URL,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Read the ChatGPT subscription from the backend-api."""
    url = _safe_url(base_url, "accounts/check")
    return _fetch_json(url, _headers(auth), timeout=timeout)


def _extract_plan_from_subscription(
    sub: dict[str, Any], account_id: str | None = None,
) -> str | None:
    """Extract the plan_type from an accounts/check response.

    Uses the workspace matching ``account_id`` when given, otherwise
    the first account.  Handles ``"subscription": null`` gracefully.
    """
    accounts = sub.get("accounts", sub.get("account_ordering", []))
    if isinstance(accounts, dict):
        accounts = list(accounts.values())
    if not isinstance(accounts, list):
        return None
    for acct in accounts:
        if not isinstance(acct, dict):
            continue
        if account_id and acct.get("account", {}).get("account_id") != account_id:
            continue
        subscription = acct.get("subscription")
        if subscription is None:
            entitlement = acct.get("entitlement", acct.get("account", {}))
            if isinstance(entitlement, dict):
                plan = entitlement.get("plan_type", "")
                if plan:
                    return plan
            continue
        if isinstance(subscription, dict):
            plan = subscription.get("plan_type", "")
            if plan:
                return plan
    if account_id and accounts:
        return _extract_plan_from_subscription(sub, account_id=None)
    return None


def fetch_api_credits_status(
    auth: dict[str, Any],
    *,
    base_url: str = DEFAULT_CHATGPT_BASE_URL,
    timeout: float = 10.0,
) -> dict[str, Any] | None:
    """Read the API credit link status.  Returns None when unavailable."""
    url = _safe_url(base_url, "payments/checkout/api_credits_status")
    try:
        return _fetch_json(url, _headers(auth), timeout=timeout)
    except CodexUsageError:
        return None


def _account_id_from_auth(auth: dict[str, Any]) -> str | None:
    """Extract the account_id from the JWT claims, if present."""
    import base64
    token = auth.get("token", auth.get("access_token", ""))
    if not token or "." not in token:
        return None
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return claims.get("account_id") or claims.get("https://api.openai.com/auth", {}).get("account_id")
    except (ValueError, KeyError, IndexError, json.JSONDecodeError):
        return None


def read_openai_status(
    auth: dict[str, Any],
    email: str,
    number: str,
    *,
    base_url: str = DEFAULT_CHATGPT_BASE_URL,
) -> OpenAIStatus:
    """Read the ChatGPT plan and API credit status for one account."""
    jwt_plan = _plan_type_from_auth(auth)
    display, eligible, credit_note = map_plan(jwt_plan)

    result = OpenAIStatus(
        email=email, number=number, plan_raw=jwt_plan or "unknown",
        plan_display=display, eligible=eligible, credit_note=credit_note,
        credit_linked=None, credit_usd=None, credit_total_usd=None,
        expires_at=None, org_id=None, org_name=None, error=None,
    )

    try:
        account_id = _account_id_from_auth(auth)
        sub = fetch_subscription(auth, base_url=base_url)
        sub_plan = _extract_plan_from_subscription(sub, account_id=account_id)
        if sub_plan:
            result.plan_raw = sub_plan
            display, eligible, credit_note = map_plan(sub_plan)
            result.plan_display = display
            result.eligible = eligible
            result.credit_note = credit_note
    except CodexUsageError as e:
        result.error = str(e)
        return result

    if result.eligible is False:
        result.credit_linked = False
        return result

    credits = fetch_api_credits_status(auth, base_url=base_url)
    if credits is None:
        return result

    linked = credits.get("linked", credits.get("is_linked", False))
    result.credit_linked = bool(linked)
    if linked:
        result.credit_usd = credits.get("balance_usd", credits.get("remaining_credits"))
        result.credit_total_usd = credits.get("total_usd", credits.get("total_credits"))
        result.expires_at = credits.get("expires_at", credits.get("expiry"))
        org = credits.get("organization", credits.get("org", {}))
        if isinstance(org, dict):
            result.org_id = org.get("id", org.get("org_id"))
            result.org_name = org.get("name", org.get("title"))

    return result


def print_status(status: OpenAIStatus) -> None:
    """Print one account's status in the same style as console status."""
    line = f"  {status.number}: {status.email}  plan: {status.plan_display}"
    if status.plan_raw != status.plan_display:
        line += f" (jwt: {status.plan_raw})"
    print(line)

    if status.error:
        print(f"     Error: {status.error}")
        return

    if status.eligible is None:
        print("     API credit: unproven plan — check chatgpt.com billing manually")
        print("     Credit eligible after 7 days on the plan (if the plan qualifies)")
        return

    if status.eligible is False:
        print(f"     API credit: not eligible ({status.plan_display} does not include API credits)")
        return

    if status.credit_linked is None:
        print(f"     API credit: eligible ({status.credit_note}), link status unknown")
        print("     Credit eligible after 7 days on the plan")
    elif status.credit_linked:
        usd = f"${status.credit_usd:.2f}" if status.credit_usd is not None else "unknown"
        total = f"${status.credit_total_usd:.2f}" if status.credit_total_usd is not None else "?"
        org = status.org_name or status.org_id or "unknown org"
        exp = status.expires_at or "unknown"
        print(f"     API credit: linked to {org}, {usd} of {total} left, expires {exp}")
    else:
        print(f"     API credit: eligible ({status.credit_note}) but NOT linked")
        print("     Link: chatgpt.com Settings > Billing > 'Link API organization'")
        print("     Credit eligible after 7 days on the plan")


def openai_command(argv: list[str]) -> None:
    """``aswap openai status [NUM|EMAIL ...]``."""
    parser = argparse.ArgumentParser(
        prog="aswap openai",
        description="ChatGPT plan and OpenAI API credit status per Codex account.",
    )
    sub = parser.add_subparsers(dest="action")
    p = sub.add_parser("status", help="plan, API credit eligibility and link status")
    p.add_argument("accounts", nargs="*", metavar="NUM|EMAIL",
                   help="default: every Codex account")
    p.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.action is None:
        parser.error("a subcommand is required: status")

    mgr = CodexAccountSwitcher()
    payload = mgr.list_payload()
    all_accounts = payload.get("accounts", [])
    if not all_accounts:
        print("No Codex accounts. Add one with: aswap codex add")
        return

    targets = all_accounts
    if args.accounts:
        wanted = set(args.accounts)
        targets = [a for a in all_accounts
                   if str(a["number"]) in wanted or a["email"] in wanted]
        if not targets:
            print(f"No Codex account matches {args.accounts}", file=sys.stderr)
            sys.exit(1)

    results = []
    for acct in targets:
        num = str(acct["number"])
        email = acct["email"]
        auth = mgr._read_account_auth(num)
        if auth is None:
            status = OpenAIStatus(
                email=email, number=num, plan_raw="unknown",
                plan_display="unknown", eligible=None, credit_note="",
                credit_linked=None, credit_usd=None, credit_total_usd=None,
                expires_at=None, org_id=None, org_name=None,
                error="no saved auth (run 'codex login' then 'aswap codex add')",
            )
        else:
            status = read_openai_status(
                auth, email, num, base_url=mgr._chatgpt_base_url(),
            )
        results.append(status)
        if not args.json:
            print_status(status)

    if args.json:
        print(json.dumps({"accounts": [r.to_dict() for r in results]}, indent=2))
