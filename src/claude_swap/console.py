"""``aswap console``: API credits and keys, read and made without the Console UI.

Two sides, each read with the session aswap keeps for it:

- **claude.ai** (the stored claude.ai session, ``billing_sessions.json``):
  the plan's monthly API credit. A Max, Ultra or Team plan links one Claude
  Console organization (permanently) and the credit is granted there each
  billing cycle. Settings > Billing reads it from
  ``/api/quirky-lollipop/link-state`` (observed 2026-11-30): eligible or not
  and why, the linked org, the monthly amount and the next grant.
- **the Claude Console** (``platform.claude.com``, a Console session of its
  own, ``console_sessions.json``): what the org actually holds. A claude.ai
  session is refused on every Console org (403 ``permission_error``,
  measured 2026-11-30), so ``aswap login N -c`` (or ``--console-only``) signs
  in to the Console the way ``aswap login N --auto`` signs in to claude.ai: the email
  is entered, the magic link is read from the login mailboxes and opened in
  aswap's own browser, and the session is stored. Credit grants (name,
  remaining, granted, expiry), claimable offers, payment methods, auto-reload
  and API keys come from the endpoints the Console's own pages call.

Every endpoint here was taken from the real pages (their requests, or the
client code that builds them), never guessed. Nothing here buys, adds a
card, or turns auto-reload on: the only writes are creating an API key,
archiving (deleting) one, and linking the credit, each on request
(``claim-due`` does the link and the key for every plan that became
linkable, and hands the key to the AI proxy).

Session keys and API keys are never printed or logged: a new key goes only
to the ``--out`` file (readable by the user alone), and the terminal shows
its last four characters and a short hash.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from pathlib import Path

from claude_swap import billing_session as bs
from claude_swap import endpoints, inbox
from claude_swap.printer import accent, dimmed, error, muted, warning

log = logging.getLogger(__name__)

FILE_NAME = "console_sessions.json"
SITE_NAME = "Claude Console"
# A sign-in mail takes about a minute and the link page spins about another.
LOGIN_TIMEOUT_S = 300.0
# Between two hands-free sign-ins of one run: never a burst of sign-in mails.
LOGIN_PACE_S = 20.0

# Accounts excluded from batch console operations (status, create-key, etc.)
# when no specific accounts are named. #14 = Mythos/CVP — must never be touched.
_BATCH_EXCLUDE: set[int] = {14}

_LINK_STATE = "/api/quirky-lollipop/link-state?organization_uuid={org}&include_candidates={cand}"
_LINK = "/api/quirky-lollipop/link?organization_uuid={org}"
_KEYS = "/api/console/organizations/{org}/api_keys?limit=1000&order=desc&include_archived=false"
_KEY_UPDATE = "/api/console/organizations/{org}/workspaces/{ws}/api_keys/{key}"


class ConsoleError(bs.BillingSessionError):
    """A Console request or sign-in could not be done."""


class KeyRefused(ConsoleError):
    """The Console answered the key request with an error: no key was made."""


class KeyMayExist(ConsoleError):
    """The key request was sent but its answer was lost: a key may exist without its secret."""


def console_site() -> bs.Site:
    """The Console's sign-in, for ``billing_session.capture_session``."""
    return bs.Site(
        name="the Claude Console",
        base=endpoints.console_base,
        link_host=inbox.CONSOLE_HOST,
        cookie_domain="platform.claude.com",
        # The page has other (header) submit buttons before the form's.
        continue_button="button[data-testid=continue]",
        ready_selector="iframe[src*=hcaptcha]",
        profile_prefix="console-",
    )


def session_store(root: Path) -> bs.SessionStore:
    """Console sessions, one per account email (a Console login is per user)."""
    return bs.SessionStore(root, FILE_NAME)


def _identity(email: str) -> tuple[str, str]:
    return (email, "")


# --- models --------------------------------------------------------------------


@dataclass(frozen=True)
class CreditLink:
    """claude.ai's monthly API credit for one plan (Settings > Billing)."""

    status: str  # "linked" | "eligible" | "ineligible" | what claude.ai says
    reason: str | None = None  # why ineligible ("tenure_pending", "plan_not_eligible")
    eligible_from: str | None = None
    console_org_id: str | None = None
    console_org_name: str | None = None
    linked_at: str | None = None
    monthly_credit_usd: str | None = None
    next_grant_at: str | None = None
    grants_held_reason: str | None = None  # e.g. "subscription_not_active"
    granted_total_usd: str | None = None
    last_grant_usd: str | None = None
    last_grant_at: str | None = None
    terms_version: str | None = None
    candidates: tuple[dict, ...] = ()  # orgs it could link: {"id", "name", "reason"}


@dataclass(frozen=True)
class CreditGrant:
    """One credit tranche of a Console org (Billing > credit grants)."""

    name: str
    remaining_usd: float
    granted_usd: float
    expires_at: str | None  # the expiry the Console shows
    granted_at: str | None
    kind: str  # "promo" (a granted credit) | "paid" (bought)
    hard_expires_at: str | None = None  # when it is actually removed, if later


@dataclass(frozen=True)
class ApiKey:
    id: str
    name: str
    last4: str | None
    created_at: str | None
    status: str
    workspace_id: str | None


@dataclass(frozen=True)
class ConsoleOrg:
    uuid: str
    name: str
    balance_usd: float | None
    grants: tuple[CreditGrant, ...]
    offers: tuple[str, ...]  # claimable credit offers, by name
    payment_methods: int | None
    auto_reload: str | None  # "enabled" | "disabled" | ...
    keys: tuple[ApiKey, ...]
    # ``console credit`` only: "<fp8> live" | "off (<why>)" | "not on prod" | "prod unknown"
    on_prod: str | None = None


@dataclass
class AccountConsole:
    number: str
    email: str
    plan: str | None = None
    credit: CreditLink | None = None
    credit_error: str | None = None
    console: str = "not read"  # "ok" | "no session" | "no console org" | "not read" | error text
    orgs: list[ConsoleOrg] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# --- parsing -------------------------------------------------------------------


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _cents(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(value / 100, 2)


def parse_credit_link(payload: object) -> CreditLink:
    """``link-state``: linked, eligible (with candidates and terms) or not."""
    if not isinstance(payload, dict) or not isinstance(payload.get("status"), str):
        return CreditLink(status="unknown")
    link = payload.get("link") if isinstance(payload.get("link"), dict) else {}
    org = link.get("console_org") if isinstance(link.get("console_org"), dict) else {}
    last = payload.get("last_grant") if isinstance(payload.get("last_grant"), dict) else {}
    terms = payload.get("terms") if isinstance(payload.get("terms"), dict) else {}
    candidates = tuple(
        {"id": c["id"], "name": _str(c.get("name")), "reason": _str(c.get("reason"))}
        for c in payload.get("candidates") or []
        if isinstance(c, dict) and isinstance(c.get("id"), str)
    )
    return CreditLink(
        status=payload["status"],
        reason=_str(payload.get("reason")),
        eligible_from=_str(payload.get("eligible_from")),
        console_org_id=_str(org.get("id")),
        console_org_name=_str(org.get("name")),
        linked_at=_str(link.get("linked_at")),
        monthly_credit_usd=_str(payload.get("monthly_credit_usd")),
        next_grant_at=_str(payload.get("next_grant_at")),
        grants_held_reason=_str(payload.get("grants_held_reason")),
        granted_total_usd=_str(payload.get("granted_total_usd")),
        last_grant_usd=_str(last.get("amount_usd")),
        last_grant_at=_str(last.get("period_start_at")),
        terms_version=_str(terms.get("version")),
        candidates=candidates,
    )


def parse_grants(payload: object) -> tuple[float | None, tuple[CreditGrant, ...]]:
    """``prepaid/credits``: the balance and every tranche, soonest expiry first.

    Granted credits are ``promo_tranches`` (e.g. "API credit (Ultra)"); bought
    ones ``tranches``. A promo tranche's ``shown_expires_at`` is the expiry
    the Console prints (the plan's bill time); ``expires_at`` can be later.
    """
    if not isinstance(payload, dict):
        return None, ()
    out = []
    for kind, key in (("promo", "promo_tranches"), ("paid", "tranches")):
        for t in payload.get(key) or []:
            if not isinstance(t, dict):
                continue
            remaining = _cents(t.get("remaining_amount_minor_units"))
            granted = _cents(t.get("granted_amount_minor_units"))
            shown = _str(t.get("shown_expires_at")) or _str(t.get("expires_at"))
            hard = _str(t.get("expires_at"))
            out.append(CreditGrant(
                name=_str(t.get("name")) or ("API credit" if kind == "promo" else "Purchased credit"),
                remaining_usd=remaining if remaining is not None else 0.0,
                granted_usd=granted if granted is not None else (remaining or 0.0),
                expires_at=shown,
                granted_at=_str(t.get("granted_at")),
                kind=kind,
                hard_expires_at=hard if hard != shown else None,
            ))
    out.sort(key=lambda g: g.expires_at or "9999")
    return _cents(payload.get("amount")), tuple(out)


def key_last4(hint: object) -> str | None:
    """``sk-ant-api03-AbC...wxYZ`` → ``wxYZ`` (the Console only keeps a hint)."""
    if not isinstance(hint, str) or len(hint) < 4:
        return None
    return hint[-4:]


def parse_keys(payload: object) -> tuple[ApiKey, ...]:
    rows = payload.get("data") if isinstance(payload, dict) else payload
    out = []
    for k in rows if isinstance(rows, list) else []:
        if not isinstance(k, dict) or not isinstance(k.get("id"), str):
            continue
        out.append(ApiKey(
            id=k["id"],
            name=_str(k.get("name")) or "",
            last4=key_last4(k.get("partial_key_hint")),
            created_at=_str(k.get("created_at")),
            status=_str(k.get("status")) or "unknown",
            workspace_id=_str(k.get("workspace_id")),
        ))
    return tuple(out)


def plan_name(org: dict | None) -> str | None:
    """The plan as claude.ai's Billing page names it, from the org's tier.

    Max 20x is called "Ultra" now (Billing page of a ``max_20x`` org,
    2026-11-30); a ``max_5x`` org shows "Max plan".
    """
    if not isinstance(org, dict):
        return None
    tier = str(org.get("rate_limit_tier") or "")
    if org.get("raven_type") or "raven" in tier:
        return "Team"
    if "max_20x" in tier:
        return "Ultra"
    if "max_5x" in tier:
        return "Max"
    if "pro" in tier:
        return "Pro"
    if tier == "default_claude_ai":
        return "Free"
    return tier or None


# --- Console HTTP ----------------------------------------------------------------


def _request(path: str, session_key: str, timeout: float = 40.0, *, post: dict | None = None) -> object:
    """GET ``path`` on the Console with its session, or POST ``post`` as JSON."""
    base = endpoints.console_base()
    headers = {
        "Cookie": f"sessionKey={session_key}",
        "User-Agent": bs._UA,
        "Accept": "application/json",
        "Origin": base,
        "Referer": base + "/settings/keys",
    }
    body = None
    if post is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(post)
    status, text = bs._http_get(base + path, headers, timeout, body)
    return bs.parse_response(status, text, path, posted=post is not None, site=SITE_NAME)


def fetch_console_orgs(session_key: str) -> list[dict]:
    data = _request("/api/organizations", session_key)
    return [o for o in data if isinstance(o, dict)] if isinstance(data, list) else []


def fetch_console_email(session_key: str) -> str:
    """The signed-in Console account's email; "" when it cannot be read.

    Never ``None``: the sign-in treats ``None`` as "no way to tell" and accepts
    the session, and the Console has no org id to check instead, so an unread
    email must keep the sign-in waiting rather than store another account.
    """
    try:
        data = _request("/api/account", session_key)
    except (bs.BillingSessionError, FileNotFoundError):
        return ""
    return (_str(data.get("email_address")) or "") if isinstance(data, dict) else ""


def api_orgs(orgs: list[dict]) -> list[dict]:
    """The Console (API) organizations: those with the ``api`` capability."""
    return [o for o in orgs if "api" in (o.get("capabilities") or []) and isinstance(o.get("uuid"), str)]


def _optional(path: str, session_key: str) -> object:
    """A read whose absence is an answer (404), not a failure."""
    try:
        return _request(path, session_key)
    except FileNotFoundError:
        return None


def read_org(session_key: str, org: dict) -> ConsoleOrg:
    """Everything ``console status`` shows for one Console org."""
    uuid = org["uuid"]
    base = f"/api/organizations/{uuid}"
    balance, grants = parse_grants(_optional(base + "/prepaid/credits", session_key))
    offers_raw = _optional(base + "/credit_offers?kind=api_credit_claim", session_key)
    offers = tuple(
        _str(o.get("name")) or _str(o.get("display_name")) or _str(o.get("id")) or "offer"
        for o in (offers_raw or {}).get("offers") or []
        if isinstance(o, dict)
    ) if isinstance(offers_raw, dict) else ()
    methods_raw = _optional(base + "/payment_methods", session_key)
    methods = methods_raw.get("payment_methods") if isinstance(methods_raw, dict) else None
    reload_raw = _optional(base + "/prepaid/auto_recharge", session_key)
    keys = parse_keys(_optional(_KEYS.format(org=uuid), session_key))
    return ConsoleOrg(
        uuid=uuid,
        name=_str(org.get("name")) or uuid,
        balance_usd=balance,
        grants=grants,
        offers=offers,
        payment_methods=len(methods) if isinstance(methods, list) else None,
        auto_reload=_str(reload_raw.get("status")) if isinstance(reload_raw, dict) else None,
        keys=keys,
    )


def parse_created_key(payload: object) -> dict:
    """The Console's answer to "Create key": the key record with ``raw_key``."""
    if not isinstance(payload, dict) or not isinstance(payload.get("raw_key"), str) or not payload["raw_key"]:
        raise ConsoleError("the Console created no key (no raw_key in its answer)")
    return payload


# "Create key" is accepted only with a client attestation the page mints
# from its own browser check: a direct POST answers 400
# ``missing_client_attestation`` (2026-11-30). So a key is made through the
# page itself, in aswap's Console browser profile: the dialog is filled and
# submitted, and the key is read from the answer to the page's own request.
_CLICK_TARGET_JS = (
    "(([sel, text]) => { const els = [...document.querySelectorAll(sel)]"
    ".filter(e => (e.textContent || '').includes(text));"
    " for (const e of els) { const r = e.getBoundingClientRect();"
    "   if (r.width > 0 && r.height > 0 && !e.disabled) return [r.x + r.width / 2, r.y + r.height / 2]; }"
    " return null; })"
)
# hCaptcha's challenge frame is always on the page, hidden: like the sign-in's
# check, only a frame of real size whose every parent is shown counts.
_CHALLENGE_JS = (
    "(() => { const shown = f => { const r = f.getBoundingClientRect();"
    " if (r.width < 100 || r.height < 100) return false;"
    " for (let e = f; e; e = e.parentElement) { const s = getComputedStyle(e);"
    "   if (s.visibility === 'hidden' || s.display === 'none' || s.opacity === '0') return false; }"
    " return true; };"
    " return [...document.querySelectorAll('iframe')]"
    ".filter(f => /hcaptcha\\.com.*frame=challenge/i.test(f.src || '')).some(shown); })()"
)
_ORG_IN_PATH = re.compile(r"/organizations/([0-9a-f-]{36})/")
# Every visible, enabled element of ``sel`` whose trimmed text IS ``text``
# (not contains): a click that makes something permanent must hit one target.
_EXACT_TARGETS_JS = (
    "(([sel, text]) => [...document.querySelectorAll(sel)]"
    ".filter(e => (e.textContent || '').replace(/\\s+/g, ' ').trim() === text)"
    ".map(e => [e, e.getBoundingClientRect()])"
    ".filter(([e, r]) => r.width > 0 && r.height > 0 && !e.disabled && e.getAttribute('aria-disabled') !== 'true')"
    ".map(([e, r]) => [r.x + r.width / 2, r.y + r.height / 2]))"
)


def _require_org_list(orgs: object) -> list[dict]:
    """The Console's org list, trusted only when it is one: every account has
    at least its claude.ai chat org, so an empty or non-list answer is a read
    that failed, never "no orgs" (an org made on a bad read cannot be undone)."""
    if not isinstance(orgs, list) or not orgs:
        raise ConsoleError("the Console's organization list came back empty or unreadable; "
                           "nothing was created (run it again)")
    return orgs


async def _nd_click(tab, selector: str, text: str, timeout_s: float) -> None:
    """A real mouse click on the first visible, enabled ``selector`` holding ``text``.

    The target must sit still for two polls in a row: a dialog that is still animating
    in reports a moving box, and a click aimed at it lands on the backdrop (which closes it).
    """
    import asyncio

    from nodriver import cdp

    deadline = time.monotonic() + timeout_s
    last = None
    while True:
        found = await tab.evaluate(f"JSON.stringify({_CLICK_TARGET_JS}({json.dumps([selector, text])}))")
        spot = json.loads(found) if isinstance(found, str) else None
        if isinstance(spot, list) and len(spot) == 2:
            if spot == last:
                break
            last = spot
        else:
            last = None
        if time.monotonic() > deadline:
            raise ConsoleError(f"the Console page showed no '{text}' to press")
        await asyncio.sleep(0.4)
    for kind in ("mousePressed", "mouseReleased"):
        await tab.send(cdp.input_.dispatch_mouse_event(
            type_=kind, x=spot[0], y=spot[1], button=cdp.input_.MouseButton.LEFT, click_count=1,
        ))


async def _nd_spot(tab, selector: str, timeout_s: float) -> list[float] | None:
    """The centre of the first visible ``selector``, waiting up to ``timeout_s``."""
    import asyncio

    js = (
        "JSON.stringify((() => { for (const e of document.querySelectorAll(" + json.dumps(selector) + ")) {"
        " const r = e.getBoundingClientRect();"
        " if (r.width > 0 && r.height > 0) return [r.x + r.width / 2, r.y + r.height / 2]; }"
        " return null; })())"
    )
    deadline = time.monotonic() + timeout_s
    last = None
    while True:
        found = await tab.evaluate(js)
        spot = json.loads(found) if isinstance(found, str) else None
        if isinstance(spot, list) and len(spot) == 2 and spot == last:
            return spot
        last = spot
        if time.monotonic() > deadline:
            return None
        await asyncio.sleep(0.4)


async def _nd_fill(tab, selector: str, text: str) -> None:
    """Type ``text`` into the first visible ``selector`` the way a person would.

    A mouse click focuses the field and ``insertText`` types into it. If the page did not
    take it (focus moved elsewhere), the value goes in through the native setter plus an
    ``input`` event, which React-controlled fields accept as typing.
    """
    import asyncio

    from nodriver import cdp

    spot = await _nd_spot(tab, selector, 15)
    if not spot:
        raise ConsoleError("the Console's Create key dialog showed no name field")
    for kind in ("mousePressed", "mouseReleased"):
        await tab.send(cdp.input_.dispatch_mouse_event(
            type_=kind, x=spot[0], y=spot[1], button=cdp.input_.MouseButton.LEFT, click_count=1,
        ))
    await asyncio.sleep(0.3)
    await tab.send(cdp.input_.insert_text(text))
    value_js = (
        "JSON.stringify((() => { const e = document.querySelector(" + json.dumps(selector) + ");"
        " return e ? e.value : null; })())"
    )
    got = await tab.evaluate(value_js)
    if isinstance(got, str) and json.loads(got) == text:
        return
    await tab.evaluate(
        "(() => { const e = document.querySelector(" + json.dumps(selector) + "); if (!e) return;"
        " Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(e, " + json.dumps(text) + ");"
        " e.dispatchEvent(new Event('input', { bubbles: true })); })()"
    )
    got = await tab.evaluate(value_js)
    if not (isinstance(got, str) and json.loads(got) == text):
        raise ConsoleError("the Console's Create key dialog did not take the key name")


def _is_create_request(method: str, url: str) -> bool:
    return method == "POST" and "/api/console/organizations/" in url and url.split("?")[0].endswith("/api_keys")


async def _nd_click_exact(tab, selector: str, text: str, timeout_s: float) -> None:
    """A real mouse click on the ONE visible ``selector`` whose text is exactly
    ``text``; none or several (after it sits still) is an error, never a guess."""
    import asyncio

    from nodriver import cdp

    deadline = time.monotonic() + timeout_s
    last = None
    while True:
        found = await tab.evaluate(f"JSON.stringify({_EXACT_TARGETS_JS}({json.dumps([selector, text])}))")
        spots = json.loads(found) if isinstance(found, str) else None
        if isinstance(spots, list) and spots:
            if spots == last:
                break
            last = spots
        else:
            last = None
        if time.monotonic() > deadline:
            raise ConsoleError(f"the Console page showed no '{text}' to press")
        await asyncio.sleep(0.4)
    if len(last) != 1:
        raise ConsoleError(f"the Console page showed {len(last)} '{text}' controls; nothing was pressed")
    x, y = last[0]
    for kind in ("mousePressed", "mouseReleased"):
        await tab.send(cdp.input_.dispatch_mouse_event(
            type_=kind, x=x, y=y, button=cdp.input_.MouseButton.LEFT, click_count=1,
        ))


async def _nd_ensure_hcaptcha_token(tab, timeout_s: float = 15.0) -> None:
    """Generate an hCaptcha token if the page has an invisible hCaptcha widget.

    The Console uses hCaptcha invisible mode: the widget renders hidden and
    generates a token via ``hcaptcha.execute(widgetId, {async: true})``.
    In headless or automated browsers the page's own callback chain sometimes
    does not fire, so this ensures a token is in the hidden textarea before
    the form is submitted.
    """
    import asyncio

    js = (
        "(async () => {"
        "  const el = document.querySelector('[data-hcaptcha-widget-id]');"
        "  if (!el) return 'no_widget';"
        "  const id = el.getAttribute('data-hcaptcha-widget-id');"
        "  if (!id || typeof hcaptcha === 'undefined') return 'no_hcaptcha';"
        "  try {"
        "    const r = await hcaptcha.execute(id, {async: true});"
        "    return r && r.response ? String(r.response.length) : '0';"
        "  } catch (e) { return 'err:' + e.message; }"
        "})()"
    )
    for attempt in range(3):
        try:
            result = await tab.evaluate(f"JSON.stringify(await {js})")
        except Exception:  # noqa: BLE001
            result = None
        text = str(result).strip('"') if isinstance(result, str) else ""
        if text.isdigit() and int(text) > 100:
            return
        await asyncio.sleep(2)
    # Not fatal: the page may handle it on its own during submit.


async def _nd_create_key(root: Path, email: str, session_key: str, org_uuid: str, other_orgs: set[str],
                         name: str, chrome: str | None, timeout_s: float) -> dict:
    import asyncio
    import base64
    import urllib.parse

    import nodriver
    from nodriver import cdp

    base = endpoints.console_base()
    profile = console_site().profile(root, email)
    profile.mkdir(parents=True, exist_ok=True)
    browser = await bs.start_browser(profile, bs.find_chrome(chrome), email)
    try:
        await browser.cookies.set_all([cdp.network.CookieParam(
            name="sessionKey", value=session_key, domain=urllib.parse.urlsplit(base).hostname or "",
            path="/", secure=base.startswith("https"), http_only=True,
            same_site=cdp.network.CookieSameSite.LAX,
            expires=cdp.network.TimeSinceEpoch(time.time() + 30 * 86400),
        )])
        tab = await browser.get("about:blank")
        seen_orgs: set[str] = set()
        post: dict = {}

        async def on_request(ev) -> None:
            url = ev.request.url
            if not url.startswith(base):
                return
            hit = _ORG_IN_PATH.search(url)
            if hit and ev.request.method == "GET":
                seen_orgs.add(hit.group(1))

        async def on_paused(ev) -> None:
            # Fetch holds each matching response until we continue it, so the one-time key
            # in the create answer can always be read (Network.getResponseBody may have
            # already dropped it by the time the request finishes).
            try:
                if _is_create_request(ev.request.method, ev.request.url) and not post.get("done"):
                    entry = {"url": ev.request.url, "status": ev.response_status_code or 0}
                    try:
                        raw, encoded = await tab.send(cdp.fetch.get_response_body(request_id=ev.request_id))
                        entry["body"] = base64.b64decode(raw).decode("utf-8") if encoded else raw
                    except Exception:  # noqa: BLE001 - reported below as an unreadable answer
                        entry["body"] = None
                    post.update(entry, done=True)
            finally:
                with contextlib.suppress(Exception):
                    await tab.send(cdp.fetch.continue_request(request_id=ev.request_id))

        tab.add_handler(cdp.network.RequestWillBeSent, on_request)
        tab.add_handler(cdp.fetch.RequestPaused, on_paused)
        await tab.send(cdp.network.enable())
        await tab.get(base + "/settings/keys?organization=" + org_uuid)
        # A page in a background window lays its buttons out zero-sized.
        await tab.send(cdp.page.bring_to_front())
        await tab.send(cdp.emulation.set_focus_emulation_enabled(enabled=True))
        try:
            await tab.send(cdp.page.set_web_lifecycle_state(state="active"))
        except Exception:  # noqa: BLE001 - older Chrome: the two calls above suffice
            pass
        # Hold only the key-create answer (enabled after the page load, which Fetch does
        # not survive across the cross-site navigation).
        await tab.send(cdp.fetch.enable(patterns=[cdp.fetch.RequestPattern(
            url_pattern="*/api/console/organizations/*/api_keys*",
            request_stage=cdp.fetch.RequestStage.RESPONSE,
        )]))
        await _nd_click(tab, "button", "Create key", 45)
        if org_uuid not in seen_orgs or seen_orgs & other_orgs:
            raise ConsoleError(
                f"the Console page opened on another organization than {org_uuid}; nothing was "
                "created (pick that org once in the Console in aswap's Console browser profile, "
                f"{profile}, then run this again)"
            )
        # The name input is the dialog's only field with a placeholder ("my-dev-key"); it has
        # no type attribute, and the other inputs are the pickers' 1px hidden combobox inputs.
        name_field = "[role=dialog] input[placeholder]"
        for gate_label in ("Somewhere else", "Continue with an API key"):
            try:
                await _nd_click(tab, "[role=dialog] button, [role=dialog] h2, [role=dialog] [role=button]",
                                gate_label, 5)
                await asyncio.sleep(1)
                break
            except ConsoleError:
                continue
        await _nd_fill(tab, name_field, name)
        await _nd_ensure_hcaptcha_token(tab)
        await _nd_click(tab, "[role=dialog] button[type=submit]", "Create key", 15)
        try:
            result = await _await_created(tab, post, org_uuid, name, timeout_s)
        except KeyRefused as e:
            if "action_verification_required" not in str(e):
                raise
            result = await _handle_email_verification(
                tab, post, root, email, org_uuid, name, name_field, timeout_s,
            )
        except KeyMayExist:
            raise
        except (bs.BillingSessionError, ValueError) as e:
            raise KeyMayExist(
                f"{e}; the key request was already sent, so a key named {name!r} may exist "
                f"without its secret: check aswap console status and delete it with "
                f"aswap console revoke-key"
            ) from e
        return result
    finally:
        await bs._nd_stop(browser)


async def _handle_email_verification(
    tab, post: dict, root: Path, email: str, org_uuid: str, name: str,
    name_field: str, timeout_s: float,
) -> dict:
    """Complete the Console's email verification step, then retry key creation.

    When the Console answers the create-key submit with 403
    ``action_verification_required``, it shows a "Confirm it's you" dialog
    that sends a 6-digit code to the account's email. This handler clicks
    "Send code", reads the code from the forwarded inbox, types it in, and
    lets the key creation proceed.
    """
    import asyncio

    from claude_swap import inbox

    print(accent(f"     Console asked for email verification; reading code from inbox"))
    # 1. Snapshot the inboxes BEFORE clicking "Send code" so we only see new mail
    sources = inbox.open_sources(root, lambda m: print(dimmed(f"     {m}")))
    if not sources:
        raise ConsoleError(
            "the Console asked for email verification but no inbox is connected "
            "(aswap inbox add google|outlook)")
    snapshots = [s.snapshot() for s in sources]

    # 2. Click "Send code"
    await asyncio.sleep(1)
    await _nd_click(tab, "button", "Send code", 15)
    print(dimmed("     clicked Send code; waiting for the email"))

    # 3. Wait for the code input field to appear (placeholder is bullet chars)
    for _ in range(15):
        has_input = await tab.evaluate(
            "JSON.stringify(!!document.querySelector("
            "'[role=dialog] input[inputmode=numeric], [role=dialog] input[autocomplete=one-time-code],"
            " [role=dialog] input[placeholder*=\"•\"]'))"
        )
        if has_input == "true":
            break
        await asyncio.sleep(1)

    # 4. Read the verification code from email
    code = inbox.wait_for_code(sources, snapshots, timeout_s=90.0,
                               out=lambda m: print(dimmed(f"     {m}")))
    for s in sources:
        s.close()
    if not code:
        raise ConsoleError(
            "the Console's email verification code did not arrive within 90 s; "
            "check that mail from mail.anthropic.com reaches the connected inbox"
        )
    print(accent("     verification code received"))

    # 5. Type the code
    code_sel = (
        "[role=dialog] input[inputmode=numeric],"
        "[role=dialog] input[autocomplete=one-time-code],"
        "[role=dialog] input[placeholder*='•']"
    )
    await _nd_fill(tab, code_sel, code)

    # 6. Click the submit/verify button
    for label in ("Verify", "Submit", "Confirm", "Continue"):
        spot = await tab.evaluate(
            f"JSON.stringify({_CLICK_TARGET_JS}(['[role=dialog] button', {json.dumps(label)}]))"
        )
        if spot and spot != "null":
            await _nd_click(tab, "[role=dialog] button", label, 15)
            break

    # 7. Wait for the page to process, then retry the key creation
    await asyncio.sleep(3)
    post.clear()

    # The dialog may have closed; re-open and fill it
    try:
        await _nd_click(tab, "button", "Create key", 30)
    except ConsoleError:
        pass  # the dialog may still be open
    for gate_label in ("Somewhere else", "Continue with an API key"):
        try:
            await _nd_click(tab, "[role=dialog] button, [role=dialog] h2, [role=dialog] [role=button]",
                            gate_label, 5)
            break
        except ConsoleError:
            continue
    try:
        await _nd_fill(tab, name_field, name)
    except ConsoleError:
        pass
    try:
        await _nd_ensure_hcaptcha_token(tab)
    except ConsoleError:
        pass
    try:
        await _nd_click(tab, "[role=dialog] button[type=submit]", "Create key", 15)
    except ConsoleError:
        pass

    return await _await_created(tab, post, org_uuid, name, timeout_s)


async def _await_created(tab, post: dict, org_uuid: str, name: str, timeout_s: float) -> dict:
    """Wait for the Console's answer to the submitted Create key dialog."""
    import asyncio

    deadline = time.monotonic() + timeout_s
    challenge = 0
    while not post.get("done"):
        if time.monotonic() > deadline:
            raise ConsoleError(f"the Console did not answer the key request within {int(timeout_s)}s")
        shown = await tab.evaluate(f"JSON.stringify({_CHALLENGE_JS})")
        challenge = challenge + 1 if shown == "true" else 0
        if challenge >= 6:
            raise ConsoleError("the Console asked for a human check (captcha) on the key request")
        await asyncio.sleep(0.5)
    status = post.get("status") or 0
    body = post.get("body")
    if body is None:
        raise KeyMayExist(
            f"the Console answered the key request (HTTP {status or '?'}) but its answer could "
            f"not be read; a key named {name!r} may exist without its secret: delete it with "
            f"aswap console revoke-key"
        )
    if status >= 400:
        code = bs.error_code(body)
        raise KeyRefused(f"the Console refused the key ({status}{', ' + code if code else ''})")
    try:
        answer = json.loads(body)
    except ValueError:
        raise ConsoleError(f"the Console's key answer was not JSON (HTTP {status})") from None
    made = parse_created_key(answer)
    if org_uuid not in post.get("url", ""):
        made["wrongOrg"] = True
    return made


def create_key(root: Path, email: str, session_key: str, org_uuid: str, name: str, *,
               other_orgs: set[str] | None = None, chrome: str | None = None,
               timeout_s: float = 90.0) -> dict:
    """Create an API key ``name`` in ``org_uuid`` through the Console's own
    "Create key" dialog. The answer holds ``raw_key``: never print it."""
    return bs._nd_run(_nd_create_key(
        root, email, session_key, org_uuid, set(other_orgs or ()), name, chrome, timeout_s,
    ))


_ORG_CREATE_PATTERN = "*/api/accounts/*/organizations/create*"


async def _nd_create_org(root: Path, email: str, session_key: str, chrome: str | None,
                         timeout_s: float) -> dict:
    """The Console's own onboarding: platform.claude.com/create, "Individual".

    An account whose only org is its claude.ai chat org lands on
    /org-discovery ("Join your team"), and claude.ai then offers no org to link
    the plan's API credit to. Choosing "Individual" on /create sends
    ``POST /api/accounts/<account>/organizations/create`` with
    ``{name, is_individual, client_attestation}`` at once (the attestation is
    the page's own, so this stays a browser step). Returns the answer's org.
    """
    import asyncio
    import base64
    import urllib.parse

    from nodriver import cdp

    base = endpoints.console_base()
    profile = console_site().profile(root, email)
    profile.mkdir(parents=True, exist_ok=True)
    browser = await bs.start_browser(profile, bs.find_chrome(chrome), email)
    try:
        await browser.cookies.set_all([cdp.network.CookieParam(
            name="sessionKey", value=session_key, domain=urllib.parse.urlsplit(base).hostname or "",
            path="/", secure=base.startswith("https"), http_only=True,
            same_site=cdp.network.CookieSameSite.LAX,
            expires=cdp.network.TimeSinceEpoch(time.time() + 30 * 86400),
        )])
        tab = await browser.get("about:blank")
        post: dict = {}

        async def on_paused(ev) -> None:
            try:
                if ev.request.method == "POST" and "/organizations/create" in ev.request.url:
                    post["count"] = post.get("count", 0) + 1
                if (ev.request.method == "POST" and "/organizations/create" in ev.request.url
                        and not post.get("done")):
                    entry = {"status": ev.response_status_code or 0}
                    try:
                        raw, encoded = await tab.send(cdp.fetch.get_response_body(request_id=ev.request_id))
                        entry["body"] = base64.b64decode(raw).decode("utf-8") if encoded else raw
                    except Exception:  # noqa: BLE001 - reported below as an unreadable answer
                        entry["body"] = None
                    post.update(entry, done=True)
            finally:
                with contextlib.suppress(Exception):
                    await tab.send(cdp.fetch.continue_request(request_id=ev.request_id))

        tab.add_handler(cdp.fetch.RequestPaused, on_paused)
        await tab.get(base + "/create")
        await tab.send(cdp.page.bring_to_front())
        await tab.send(cdp.emulation.set_focus_emulation_enabled(enabled=True))
        with contextlib.suppress(Exception):
            await tab.send(cdp.page.set_web_lifecycle_state(state="active"))
        await tab.send(cdp.fetch.enable(patterns=[cdp.fetch.RequestPattern(
            url_pattern=_ORG_CREATE_PATTERN, request_stage=cdp.fetch.RequestStage.RESPONSE,
        )]))
        await _nd_ensure_hcaptcha_token(tab)
        # Read again right before the click: an org made meanwhile (another run,
        # a person) must stop this one, since a second org cannot be undone.
        if api_orgs(_require_org_list(fetch_console_orgs(session_key))):
            raise ConsoleError("the account has an API org now; nothing was created")
        await _nd_click_exact(tab, "button,[role=button],[role=radio]", "Individual", 45)
        deadline = time.monotonic() + timeout_s
        while not post.get("done"):
            if time.monotonic() > deadline:
                raise ConsoleError(
                    "the Console sent no organization-create request after 'Individual' was "
                    "pressed; check aswap console status before running this again"
                )
            await asyncio.sleep(0.5)
        await asyncio.sleep(2)  # a page-level retry would show up here
        if post.get("count", 0) > 1:
            raise ConsoleError(f"the Console sent {post['count']} organization-create requests; "
                               "check aswap console status for a second org")
        status, body = post.get("status", 0), post.get("body")
        if not 200 <= status < 300:
            raise ConsoleError(f"the Console refused to create the org (HTTP {status}): "
                               f"{(body or '')[:200]}")
        try:
            made = json.loads(body or "{}")
        except ValueError:
            made = {}
        return made if isinstance(made, dict) else {}
    finally:
        await bs._nd_stop(browser)


def create_org(root: Path, email: str, session_key: str, *, chrome: str | None = None,
               timeout_s: float = 60.0) -> dict:
    """Create the account's Individual API org through the Console's onboarding."""
    return bs._nd_run(_nd_create_org(root, email, session_key, chrome, timeout_s))


def archive_key(session_key: str, org_uuid: str, key_id: str, workspace: str = "default") -> object:
    """The Console's "Delete key": the key's status set to ``archived``."""
    return _request(
        _KEY_UPDATE.format(org=org_uuid, ws=workspace or "default", key=key_id),
        session_key, post={"status": "archived"},
    )


# --- claude.ai side ----------------------------------------------------------------


def fetch_credit_link(session_key: str, org_uuid: str, *, candidates: bool = False) -> CreditLink:
    """The plan's monthly API credit, read with the claude.ai session."""
    path = _LINK_STATE.format(org=org_uuid, cand="true" if candidates else "false")
    return parse_credit_link(bs._request(path, session_key))


def link_request(org_uuid: str, console_org_id: str, terms_version: str | None) -> tuple[str, dict]:
    """The request Settings > Billing > "Link organization" sends (without
    the ``client_attestation`` the page adds from its browser check)."""
    body: dict = {"console_org_id": console_org_id}
    if terms_version:
        body["terms_version"] = terms_version
    return _LINK.format(org=org_uuid), body


class LinkRefused(ConsoleError):
    """claude.ai answered the link request with an error: nothing was linked."""


def needs_browser_check(err: Exception) -> bool:
    """Whether a refused direct link asks for the page's browser check.

    The Billing page adds a ``client_attestation`` it mints in the browser;
    without one the answer is 400 ``missing_client_attestation`` (the same
    refusal the Console gives a direct "Create key"). Only that refusal
    sends the link through the page: any other one is an answer.
    """
    return "client_attestation" in str(err)


def pick_auto_org(candidates: tuple[dict, ...] | list[dict], own_orgs: list[dict]) -> dict:
    """``--org auto``: the one linkable org of the account's own Console login.

    ``candidates`` is what claude.ai offers to link (``reason`` set = cannot
    be linked); ``own_orgs`` the API orgs the same email's Console session
    lists. More than one match is narrowed to the Individual org; anything
    but exactly one is refused, with the candidates named.
    """
    own = {o["uuid"]: o for o in own_orgs if isinstance(o.get("uuid"), str)}
    hits = [c for c in candidates if not c.get("reason") and c.get("id") in own]
    if len(hits) > 1:
        individual = [c for c in hits if "api_individual" in (own[c["id"]].get("capabilities") or [])]
        if len(individual) == 1:
            hits = individual
    if len(hits) == 1:
        return hits[0]
    listed = ", ".join(
        f"{c.get('id')} {c.get('name')}"
        + (f" ({c['reason']})" if c.get("reason") else "")
        + ("" if c.get("id") in own else " (not in this email's Console login)")
        for c in candidates
    ) or "none"
    why = "no linkable org" if not hits else f"{len(hits)} linkable orgs"
    raise ConsoleError(f"--org auto found {why} in this email's own Console login; candidates: {listed}")


def link_guard(method: str, url: str, body: str | None, chat_org: str, console_org_id: str) -> str | None:
    """Why the Billing page's link request must not leave the browser, or ``None``.

    A link is permanent, so the page's own request is held and read before
    it is sent: it must link exactly the plan and the org that were asked.
    """
    import urllib.parse

    if method != "POST":
        return f"a {method} request"
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    if query.get("organization_uuid") != [chat_org]:
        return "another plan than the one asked"
    try:
        data = json.loads(body or "")
    except ValueError:
        return "a request that could not be read"
    if not isinstance(data, dict) or data.get("console_org_id") != console_org_id:
        return "another organization than the one asked"
    return None


def _is_link_request(url: str) -> bool:
    return url.split("?")[0].endswith("/api/quirky-lollipop/link")


def link_hold(method: str, url: str, body: str | None, chat_org: str,
              console_org_id: str | None) -> tuple[bool, str | None]:
    """What to do with a request the Billing page sends to the credit-link API.

    ``(is the link itself, why it must be stopped or None)``. Reads pass.
    Every write is stopped unless it is exactly the link that was asked
    (``link_guard``): a moved or renamed endpoint, a trailing slash, or any
    other write would otherwise leave with whatever org the dialog showed.
    While only reading the page (``console_org_id`` ``None``) no write passes.
    """
    if method.upper() in ("GET", "HEAD", "OPTIONS"):
        return False, None
    if console_org_id is None:
        return False, "a write to the credit link while only reading the page"
    if not _is_link_request(url):
        return False, "through a request aswap does not know"
    return True, link_guard(method, url, body, chat_org, console_org_id)


def link_button(section: object) -> dict | None:
    """The API credits section's Link button, or ``None`` when it has no such single button.

    The section's one button is pressed only when its label starts with
    "Link": if claude.ai ever puts another button there (buy credits,
    upgrade), nothing is pressed.
    """
    buttons = section.get("buttons") if isinstance(section, dict) else None
    if not isinstance(buttons, list) or len(buttons) != 1 or not isinstance(buttons[0], dict):
        return None
    label = buttons[0].get("text")
    if not isinstance(label, str) or not re.match(r"link", label.strip(), re.IGNORECASE):
        return None
    return buttons[0]


def picker_shows(dialog: object, org_name: str | None) -> bool:
    """Whether the Link dialog's organization picker shows the asked org."""
    picked = dialog.get("picked") if isinstance(dialog, dict) else None
    return bool(org_name) and isinstance(picked, str) and org_name in picked


# Settings > Billing, as claude.ai rendered it on 2026-12-02 (read from the
# page and its own code): a ``section`` titled "API credits". Linked, it has
# no button (org name, "Linked" badge, monthly credit, next credit). Eligible
# with an org to link, its one button opens a dialog: a form with the
# "Organization" picker (the only linkable org is preselected), a line saying
# that linking accepts the Supplemental Credit Terms (no checkbox: the request
# carries their ``terms_version``), Cancel and the submit button. With no org
# to link the section holds a link to the Console instead of a button.
_SECTION_TITLE = "API credits"
_TERMS_DOC = "api-credits-for-subscribers"
_SECTION_FIND_JS = (
    "const sec = [...document.querySelectorAll('section')].find(s => {"
    " const h = s.querySelector('h1,h2,h3,h4');"
    f" return h && (h.textContent || '').trim() === {json.dumps(_SECTION_TITLE)}; }});"
    " const box = e => { const r = e.getBoundingClientRect();"
    "  return r.width > 0 && r.height > 0 ? [r.x + r.width / 2, r.y + r.height / 2] : null; };"
)
_SECTION_JS = (
    "JSON.stringify((() => {" + _SECTION_FIND_JS +
    " if (!sec) return null;"
    " const buttons = [...sec.querySelectorAll('button')].filter(b => !b.disabled);"
    " if (buttons.length === 1) buttons[0].scrollIntoView({block: 'center'});"
    " return {text: (sec.innerText || '').slice(0, 400),"
    "  buttons: buttons.map(b => ({text: (b.innerText || '').trim().slice(0, 80), spot: box(b)})),"
    "  links: [...sec.querySelectorAll('a[href]')].map(a => a.href.split('?')[0])}; })())"
)
# The link dialog: the last dialog on screen that is not the Settings pane
# holding the section itself.
_DIALOG_JS = (
    "JSON.stringify((() => {" + _SECTION_FIND_JS +
    " const all = [...document.querySelectorAll('[role=dialog]')]"
    ".filter(d => !(sec && d.contains(sec)) && box(d));"
    " const d = all[all.length - 1];"
    " if (!d) return {open: false};"
    " const submit = d.querySelector('button[type=submit]');"
    " const combo = d.querySelector('[role=combobox]');"
    " const alert = d.querySelector('[role=alert]');"
    " return {open: true, text: (d.innerText || '').slice(0, 600),"
    # The Link dialog is the one whose terms line links the credit programme's page.
    f"  ours: !!d.querySelector('a[href*=\"{_TERMS_DOC}\"]'),"
    "  submit: submit && !submit.disabled ? box(submit) : null,"
    "  combo: combo ? box(combo) : null,"
    "  picked: combo ? (combo.value || combo.innerText || '').trim() : null,"
    "  alert: alert ? (alert.innerText || '').trim().slice(0, 200) : null}; })())"
)
# The element each click is meant for, to check the click point really lands on it.
_SECTION_BUTTON_EL = (
    "(() => {" + _SECTION_FIND_JS +
    " if (!sec) return null; const b = [...sec.querySelectorAll('button')].filter(b => !b.disabled);"
    " return b.length === 1 && /^link/i.test((b[0].innerText || '').trim()) ? b[0] : null; })()"
)
_DIALOG_EL = (
    "(() => {" + _SECTION_FIND_JS +
    " const all = [...document.querySelectorAll('[role=dialog]')]"
    ".filter(d => !(sec && d.contains(sec)) && box(d));"
    " const d = all[all.length - 1]; return d ? d.querySelector(%s) : null; })()"
)
_OPTION_EL = (
    "(name => [...document.querySelectorAll('[role=option]')]"
    ".find(o => (o.innerText || '').includes(name)) || null)(%s)"
)
_OPTION_JS = (
    "JSON.stringify((name => { for (const o of document.querySelectorAll('[role=option]')) {"
    " const r = o.getBoundingClientRect();"
    " if (r.width > 0 && r.height > 0 && (o.innerText || '').includes(name)"
    "  && o.getAttribute('aria-disabled') !== 'true') return [r.x + r.width / 2, r.y + r.height / 2]; }"
    " return null; })(%s))"
)


async def _nd_json(tab, js: str) -> object:
    found = await tab.evaluate(js)
    try:
        return json.loads(found) if isinstance(found, str) else None
    except ValueError:
        return None


async def _nd_press(tab, spot: list[float]) -> None:
    """A real mouse click at ``spot``."""
    from nodriver import cdp

    for kind in ("mousePressed", "mouseReleased"):
        await tab.send(cdp.input_.dispatch_mouse_event(
            type_=kind, x=spot[0], y=spot[1], button=cdp.input_.MouseButton.LEFT, click_count=1,
        ))


async def _nd_press_on(tab, spot: list[float], element_js: str, what: str) -> None:
    """Click ``spot`` only if the page's topmost element there is (inside) ``element_js``.

    The click is a real mouse click at coordinates: if an overlay or another
    dialog covers the button, or it moved, the click would land on something
    else. On a billing page that must never happen, so nothing is pressed.
    """
    hit = await tab.evaluate(
        "(() => { const t = " + element_js + ";"
        f" const e = document.elementFromPoint({float(spot[0])}, {float(spot[1])});"
        " return !!(t && e && (t === e || t.contains(e))); })()"
    )
    if hit is not True:
        raise ConsoleError(f"{what} was covered or moved: nothing was pressed")
    await _nd_press(tab, spot)


async def _nd_still(tab, js: str, pick, what: str, timeout_s: float) -> tuple[object, list[float]]:
    """Poll ``js`` until ``pick(answer)`` names the same spot twice in a row.

    A dialog still animating in reports a moving box, and a click aimed at
    it lands on the backdrop. Returns the answer and the spot.
    """
    import asyncio

    deadline = time.monotonic() + timeout_s
    last = None
    while True:
        answer = await _nd_json(tab, js)
        spot = pick(answer)
        if isinstance(spot, list) and len(spot) == 2:
            if spot == last:
                return answer, spot
            last = spot
        else:
            last = None
        if time.monotonic() > deadline:
            raise ConsoleError(what)
        await asyncio.sleep(0.4)


def _posted_body(request) -> str | None:
    """The body of a held request (small JSON bodies come inline)."""
    import base64

    if isinstance(getattr(request, "post_data", None), str):
        return request.post_data
    parts = []
    for entry in getattr(request, "post_data_entries", None) or []:
        raw = getattr(entry, "bytes_", None)
        if not isinstance(raw, str):
            return None
        parts.append(base64.b64decode(raw).decode("utf-8", errors="replace"))
    return "".join(parts) if parts else None


async def _nd_billing_page(root: Path, email: str, session_key: str, chat_org: str,
                           console_org_id: str | None, org_name: str | None,
                           chrome: str | None, timeout_s: float) -> dict:
    """Open Settings > Billing signed in as ``email`` and read its API credits section.

    With ``console_org_id`` the section's "Link organization" flow is driven
    and the page's own link request (with the browser check it mints) is the
    one that links; without it nothing is pressed. Only the section's single
    button and the dialog it opens are ever clicked: never a plan, payment
    or purchase control.
    """
    import asyncio
    import base64

    from nodriver import cdp

    base = endpoints.claude_ai_base()
    opened = await bs._nd_open_signed_in(root, email, session_key, chrome)
    browser = opened._browser
    try:
        tab = await browser.get("about:blank")
        post: dict = {}

        async def on_paused(ev) -> None:
            # Request stage: the link is read before it is sent, and stopped unless it is
            # exactly the one asked. Response stage: the answer is kept before it can be dropped.
            stopped = False
            try:
                is_link, why = link_hold(ev.request.method, ev.request.url, _posted_body(ev.request),
                                         chat_org, console_org_id)
                if ev.response_status_code is None and ev.response_error_reason is None:
                    if why:
                        post["blocked"] = why
                        stopped = True
                        await tab.send(cdp.fetch.fail_request(
                            request_id=ev.request_id, error_reason=cdp.network.ErrorReason.ABORTED))
                    elif is_link:
                        post["sent"] = True
                    return
                if not is_link or why:
                    return
                entry = {"status": ev.response_status_code or 0}
                try:
                    raw, encoded = await tab.send(cdp.fetch.get_response_body(request_id=ev.request_id))
                    entry["body"] = base64.b64decode(raw).decode("utf-8") if encoded else raw
                except Exception:  # noqa: BLE001 - reported below as an unreadable answer
                    entry["body"] = None
                post.update(entry, done=True)
            finally:
                if not stopped:
                    with contextlib.suppress(Exception):
                        await tab.send(cdp.fetch.continue_request(request_id=ev.request_id))

        tab.add_handler(cdp.fetch.RequestPaused, on_paused)
        await tab.get(base + "/settings/billing")
        # A page in a background window lays its buttons out zero-sized.
        await tab.send(cdp.page.bring_to_front())
        await tab.send(cdp.emulation.set_focus_emulation_enabled(enabled=True))
        with contextlib.suppress(Exception):  # older Chrome: the two calls above suffice
            await tab.send(cdp.page.set_web_lifecycle_state(state="active"))
        # Enabled after the page load, which Fetch does not survive across a navigation.
        await tab.send(cdp.fetch.enable(patterns=[
            # The whole credit-link API, not just the link's own URL: the handler lets reads
            # through and stops every write but the exact link asked (``link_hold``).
            cdp.fetch.RequestPattern(url_pattern="*quirky-lollipop*", request_stage=stage)
            for stage in (cdp.fetch.RequestStage.REQUEST, cdp.fetch.RequestStage.RESPONSE)
        ]))
        deadline = time.monotonic() + 60
        section = None
        while section is None:
            section = await _nd_json(tab, _SECTION_JS)
            if section is None:
                if time.monotonic() > deadline:
                    raise ConsoleError("claude.ai's Billing page showed no API credits section")
                await asyncio.sleep(0.5)
        section = section if isinstance(section, dict) else {}
        if console_org_id is None:
            return {"section": section}
        if not org_name:
            raise ConsoleError("the org to link has no name to pick it by in the Link dialog: nothing was pressed")
        if link_button(section) is None:
            raise ConsoleError(
                "claude.ai's Billing page offers no single Link button in API credits: nothing was pressed "
                f"({' / '.join((section.get('text') or '').split(chr(10)))[:200]})"
            )
        before = await _nd_json(tab, _DIALOG_JS)
        if isinstance(before, dict) and before.get("open"):
            raise ConsoleError("claude.ai's Billing page has another dialog open: nothing was pressed")
        _, spot = await _nd_still(
            tab, _SECTION_JS,
            lambda s: (link_button(s) or {}).get("spot"),
            "claude.ai's Billing page showed no Link button to press", 20,
        )
        await _nd_press_on(tab, spot, _SECTION_BUTTON_EL, "the API credits Link button")

        def ready(d) -> list[float] | None:
            # Only the Link dialog itself (its terms line), with its submit button enabled.
            return d.get("submit") if isinstance(d, dict) and d.get("ours") else None

        dialog, _ = await _nd_still(tab, _DIALOG_JS, ready, "the Link dialog offered no organization to link", 45)
        if not dialog.get("combo"):
            raise ConsoleError("the Link dialog showed no organization picker to check: nothing was linked")
        if not picker_shows(dialog, org_name):
            # Several linkable orgs: none is preselected. Pick ours by name; the held
            # request is still checked against its id before it leaves.
            await _nd_press_on(tab, dialog["combo"], _DIALOG_EL % json.dumps("[role=combobox]"),
                               "the Link dialog's organization picker")
            _, option = await _nd_still(
                tab, _OPTION_JS % json.dumps(org_name), lambda s: s,
                f"the Link dialog's picker did not list {org_name}", 15,
            )
            await _nd_press_on(tab, option, _OPTION_EL % json.dumps(org_name), f"the picker's {org_name}")
        await asyncio.sleep(1.0)  # the dialog arms its submit button a moment after opening
        dialog, submit = await _nd_still(tab, _DIALOG_JS, ready, "the Link dialog lost its Link button", 15)
        if not picker_shows(dialog, org_name):
            raise ConsoleError(f"the Link dialog's picker does not show {org_name}: nothing was linked")
        await _nd_press_on(tab, submit, _DIALOG_EL % json.dumps("button[type=submit]"),
                           "the Link dialog's Link button")
        deadline = time.monotonic() + timeout_s
        challenge = 0
        while not post.get("done"):
            if post.get("blocked"):
                raise ConsoleError(
                    f"the Billing page was about to link {post['blocked']}: stopped before it was sent"
                )
            if time.monotonic() > deadline:
                raise ConsoleError(f"claude.ai did not answer the link within {int(timeout_s)}s")
            shown = await tab.evaluate(f"JSON.stringify({_CHALLENGE_JS})")
            challenge = challenge + 1 if shown == "true" else 0
            if challenge >= 6:
                raise ConsoleError("claude.ai asked for a human check (captcha) on the link")
            if not post.get("sent"):
                now = await _nd_json(tab, _DIALOG_JS)
                if isinstance(now, dict) and now.get("alert"):
                    raise LinkRefused(f"the Link dialog said: {now['alert']}")
            await asyncio.sleep(0.5)
        status = post.get("status") or 0
        body = post.get("body")
        if status >= 400:
            code = bs.error_code(body or "")
            raise LinkRefused(f"claude.ai refused the link ({status}{', ' + code if code else ''})")
        try:
            answer = json.loads(body or "")
        except ValueError:
            answer = None
        return {"section": section, "state": answer.get("state") if isinstance(answer, dict) else None}
    finally:
        await bs._nd_stop(browser)


def read_billing_page(root: Path, email: str, session_key: str, chat_org: str, *,
                      chrome: str | None = None) -> dict:
    """What Settings > Billing shows in API credits: ``text``, ``buttons``, ``links``. Presses nothing."""
    return bs._nd_run(_nd_billing_page(root, email, session_key, chat_org, None, None, chrome, 0))["section"]


def link_in_browser(root: Path, email: str, session_key: str, chat_org: str, console_org_id: str,
                    org_name: str | None, *, chrome: str | None = None, timeout_s: float = 120.0) -> object:
    """Link through the Billing page's own dialog; returns the ``state`` it answered (or ``None``)."""
    return bs._nd_run(_nd_billing_page(
        root, email, session_key, chat_org, console_org_id, org_name, chrome, timeout_s,
    )).get("state")


# --- sessions --------------------------------------------------------------------


def login(root: Path, email: str, *, chrome: str | None = None,
          timeout_s: float = LOGIN_TIMEOUT_S, out=print) -> str:
    """Sign ``email`` in to the Console hands-free and store the session.

    The same path as ``aswap login --auto``: aswap's own browser (a profile
    of its own, so the claude.ai one is untouched), the login mailboxes, and
    the first wall (no mail, a captcha, phone check) raises ``LoginWall``.
    """
    key = bs.capture_session(
        _identity(email), root, chrome=chrome, timeout_s=timeout_s, out=out, strict=True,
        site=console_site(), orgs_fetch=fetch_console_orgs, email_fetch=fetch_console_email,
    )
    session_store(root).put(_identity(email), key)
    return key


def _console_orgs(root: Path, email: str, *, auto_login: bool, chrome=None, out=print):
    """``(session_key, orgs)`` with a live Console session, signing in when
    allowed; ``(None, reason)`` when there is none."""
    store = session_store(root)
    row = store.get(_identity(email))
    key = row["sessionKey"] if bs.session_usable(row) else None
    if key:
        try:
            orgs = fetch_console_orgs(key)
            store.mark(_identity(email), "ok")
            return key, orgs
        except bs.SessionBlocked:
            raise
        except bs.SessionExpired:
            store.mark(_identity(email), "expired")
            key = None
    if not auto_login:
        why = "no session" if row is None else "session expired"
        return None, f"{why} (aswap login {email} -c)"
    key = login(root, email, chrome=chrome, out=out)
    return key, fetch_console_orgs(key)


# --- CLI ---------------------------------------------------------------------------


def _switcher(debug: bool):
    from claude_swap.switcher import ClaudeAccountSwitcher

    return ClaudeAccountSwitcher(debug=debug)


def _claude_session(sw, email: str, org: str) -> str | None:
    row = sw._sessions.get((email, org or ""))
    return row["sessionKey"] if bs.session_usable(row) else None


def _read_account(sw, num: str, email: str, org: str, *, console: bool, auto_login: bool,
                  chrome=None, out=print, walls: list[str] | None = None) -> AccountConsole:
    """One account's claude.ai credit link and, with ``console``, its Console orgs.

    A sign-in wall's kind is added to ``walls`` so a run over many accounts
    can stop signing in after one that says something about this machine.
    """
    acct = AccountConsole(number=str(num), email=email)
    key = _claude_session(sw, email, org)
    if key and org:
        try:
            mine = [o for o in bs.fetch_organizations(key) if o.get("uuid") == org]
            acct.plan = plan_name(mine[0] if mine else None)
            acct.credit = fetch_credit_link(key, org)
        except bs.SessionExpired:
            acct.credit_error = f"claude.ai session expired (aswap login {num} --auto)"
        except (bs.BillingSessionError, FileNotFoundError) as e:
            acct.credit_error = str(e) if not isinstance(e, FileNotFoundError) else "not found"
    else:
        acct.credit_error = f"no claude.ai session (aswap login {num} --auto)"
    if not console:
        return acct
    try:
        ckey, orgs = _console_orgs(sw.backup_dir, email, auto_login=auto_login, chrome=chrome, out=out)
    except bs.LoginWall as e:
        if walls is not None:
            walls.append(e.kind)
        acct.console = f"sign-in stopped: {e.kind}: {e}"
        return acct
    except bs.SessionExpired:
        acct.console = f"Console session expired (aswap login {num} -c)"
        return acct
    except (bs.BillingSessionError, FileNotFoundError) as e:
        acct.console = str(e) if not isinstance(e, FileNotFoundError) else "not found"
        return acct
    if ckey is None:
        acct.console = orgs
        return acct
    found = api_orgs(orgs)
    if not found:
        acct.console = "no console org / onboarding not done"
        return acct
    try:
        acct.orgs = [read_org(ckey, o) for o in found]
    except bs.SessionExpired:
        session_store(sw.backup_dir).mark(_identity(email), "expired")
        acct.console = f"Console session expired (aswap login {num} -c)"
        return acct
    except (bs.BillingSessionError, FileNotFoundError) as e:
        acct.console = str(e) if not isinstance(e, FileNotFoundError) else "not found"
        return acct
    acct.console = "ok"
    return acct


def _utc(iso: str | None) -> str:
    from datetime import datetime, timezone

    if not iso:
        return "?"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return iso
    return dt.strftime("%Y-%m-%d %H:%MZ")


def expiry_hours(iso: str | None) -> float | None:
    """Hours until ``iso`` expires (negative = already expired); ``None`` when unparseable."""
    from datetime import datetime, timezone

    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None
    return (dt - datetime.now(timezone.utc)).total_seconds() / 3600


def expiry_warning(grant: CreditGrant) -> str | None:
    """A warning tag when a grant's credit expires soon or is already gone."""
    h = expiry_hours(grant.expires_at)
    if h is None:
        return None
    if h <= 0:
        return "EXPIRED"
    if h <= 8:
        return f"CRITICAL: {h:.0f}h left"
    if h <= 24:
        return f"WARNING: {h:.0f}h left"
    return None


def _credit_text(c: CreditLink | None, err: str | None) -> str:
    if c is None:
        return f"unknown ({err})" if err else "unknown"
    if c.status == "linked":
        text = f"linked to {c.console_org_name or c.console_org_id}"
        if c.monthly_credit_usd:
            text += f", ${c.monthly_credit_usd}/month"
        if c.next_grant_at:
            text += f", next {_utc(c.next_grant_at)}"
        if c.grants_held_reason:
            text += f" (grants held: {c.grants_held_reason})"
        return text
    if c.status == "ineligible":
        text = f"not eligible ({c.reason or '?'})"
        if c.eligible_from:
            text += f" until {_utc(c.eligible_from)}"
        return text
    if c.status == "eligible":
        return "eligible, not linked: aswap console link-credit N --org auto"
    return c.status


def _print_account(a: AccountConsole) -> None:
    print(f"  {a.number}: {accent(a.email)}  {muted('plan: ' + (a.plan or 'unknown'))}")
    print(f"     Credit: {_credit_text(a.credit, a.credit_error)}")
    if a.console != "ok":
        print(dimmed(f"     Console: {a.console}"))
        return
    for org in a.orgs:
        pay = "none" if not org.payment_methods else str(org.payment_methods)
        bal = "?" if org.balance_usd is None else f"${org.balance_usd:.2f}"
        print(f"     Console org {org.name} ({org.uuid[:8]}): balance {bal}, payment methods {pay}, "
              f"auto-reload {org.auto_reload or 'not set'}")
        for g in org.grants:
            warn = expiry_warning(g)
            line = (f"       {g.name}: ${g.remaining_usd:.2f} of ${g.granted_usd:.2f}, "
                    f"expires {_utc(g.expires_at)}, granted {_utc(g.granted_at)}")
            if warn:
                line += f"  ** {warn} **"
                if warn.startswith(("EXPIRED", "CRITICAL")):
                    error(line)
                else:
                    warning(line)
            else:
                print(line)
        if not org.grants:
            print(dimmed("       no credit"))
        for name in org.offers:
            print(accent(f"       claimable offer: {name}"))
        for k in org.keys:
            print(dimmed(f"       key {k.name} …{k.last4 or '????'}  {k.status}  created {_utc(k.created_at)}"))


def _time_left(hours: float | None) -> str:
    if hours is None:
        return "?"
    if hours <= 0:
        return "expired"
    if hours < 1:
        return f"{hours * 60:.0f}m"
    if hours < 48:
        return f"{hours:.0f}h"
    return f"{hours / 24:.0f}d"


def _credit_dashboard(sw, args) -> None:
    """Focused credit-and-key view: only accounts with credit or keys, with expiry flags."""
    rows: list[AccountConsole] = []
    named = bool(args.accounts)
    logins = 0
    walls: list[str] = []
    no_login = args.no_login
    for num, email, org in _accounts(sw, args.accounts):
        has_console = session_store(sw.backup_dir).get(_identity(email)) is not None
        acct = _read_account(sw, num, email, org, console=False, auto_login=False)
        read_console = named or has_console or (acct.credit is not None and acct.credit.status == "linked")
        if read_console:
            if logins and not has_console and not no_login:
                time.sleep(LOGIN_PACE_S)
            acct = _read_account(sw, num, email, org, console=True,
                                 auto_login=not no_login, chrome=args.chrome,
                                 out=(lambda m: None) if args.json else print, walls=walls)
            logins += 0 if has_console else 1
            if not no_login and bs.WALL_STOPS_RUN.intersection(walls):
                no_login = True
                if not args.json:
                    error("  Console sign-ins stopped for this run (a human check appeared)")
        has_credit = acct.console == "ok" and any(g for o in acct.orgs for g in o.grants)
        has_keys = acct.console == "ok" and any(k for o in acct.orgs for k in o.keys)
        if named or has_credit or has_keys:
            rows.append(acct)
    with_credit = [a for a in rows if a.console == "ok" and any(o.grants for o in a.orgs)]
    if with_credit:
        # One read of the proxy and of the DPAPI keys' hashes, only when some org holds credit.
        prod = fetch_prod_paid_keys()
        prints = local_key_prints() if prod else []
        for a in with_credit:
            a.orgs = [replace(o, on_prod=prod_state(o, a.email, prod, prints)) if o.grants else o
                      for o in a.orgs]
    if args.json:
        print(json.dumps({"accounts": [r.to_dict() for r in rows]}, indent=2))
        return
    if not rows:
        print(dimmed("  No accounts with credit or keys."))
        return
    warnings_list: list[str] = []
    total_credit = 0.0
    total_keys = 0
    for a in rows:
        print(f"  #{a.number}  {accent(a.email)}  {muted(a.plan or 'no plan')}")
        if a.console != "ok":
            print(dimmed(f"      Console: {a.console}"))
            continue
        for org in a.orgs:
            if not org.grants and not org.keys:
                continue
            for g in org.grants:
                total_credit += g.remaining_usd
                h = expiry_hours(g.expires_at)
                left = _time_left(h)
                warn = expiry_warning(g)
                line = f"      ${g.remaining_usd:.2f} {g.name}  expires {_utc(g.expires_at)} ({left})"
                if warn:
                    line += f"  ** {warn} **"
                    warnings_list.append(f"#{a.number} {a.email}: {warn} — ${g.remaining_usd:.2f} {g.name}")
                    if warn.startswith(("EXPIRED", "CRITICAL")):
                        error(line)
                    else:
                        warning(line)
                else:
                    print(line)
            for name in org.offers:
                print(accent(f"      claimable: {name}"))
            if org.keys:
                keys_line = "      keys: " + ", ".join(
                    f"{k.name} …{k.last4 or '????'}" for k in org.keys
                )
                total_keys += len(org.keys)
                print(dimmed(keys_line))
            if org.on_prod:
                (print if org.on_prod.endswith(" live") else warning)(f"      {org.on_prod}")
    print()
    print(f"  Total: ${total_credit:.2f} across {len(rows)} accounts, {total_keys} keys")
    if warnings_list:
        print()
        for w in warnings_list:
            error(f"  {w}")


def _accounts(sw, wanted: list[str]) -> list[tuple[str, str, str]]:
    if wanted:
        out = []
        for a in wanted:
            num, email, org = sw.resolve_account(a)
            out.append((str(num), email, org or ""))
        return out
    return [(str(n), e, o or "") for n, e, _on, o, _a, _c, _al in sw._build_accounts_info()
            if n not in _BATCH_EXCLUDE]


def _status(sw, args) -> None:
    rows = []
    named = bool(args.accounts)
    logins = 0
    walls: list[str] = []
    no_login = args.no_login
    for num, email, org in _accounts(sw, args.accounts):
        has_console = session_store(sw.backup_dir).get(_identity(email)) is not None
        acct = _read_account(sw, num, email, org, console=False, auto_login=False)
        # The Console is read for accounts that were named, already have a
        # Console session, or hold a linked credit: a run over every account
        # never mails a sign-in link to an account with nothing to read.
        read_console = named or has_console or (acct.credit is not None and acct.credit.status == "linked")
        if read_console:
            if logins and not has_console and not no_login:
                time.sleep(LOGIN_PACE_S)
            acct = _read_account(sw, num, email, org, console=True,
                                 auto_login=not no_login, chrome=args.chrome,
                                 out=(lambda m: None) if args.json else print, walls=walls)
            logins += 0 if has_console else 1
            if not no_login and bs.WALL_STOPS_RUN.intersection(walls):
                # A captcha or browser check is about this machine, not the
                # account: the next sign-ins would only walk into it again.
                no_login = True
                if not args.json:
                    error("  Console sign-ins stopped for this run (a human check appeared)")
        rows.append(acct)
        if not args.json:
            _print_account(acct)
    if args.json:
        print(json.dumps({"accounts": [r.to_dict() for r in rows]}, indent=2))


def _pick_org(orgs: list[dict], wanted: str | None, credit: CreditLink | None) -> dict:
    found = api_orgs(orgs)
    if wanted:
        hit = [o for o in found if o["uuid"] == wanted or o["uuid"].startswith(wanted)]
        if len(hit) != 1:
            raise ConsoleError(f"no single Console org matches {wanted}")
        return hit[0]
    if credit is not None and credit.console_org_id:
        hit = [o for o in found if o["uuid"] == credit.console_org_id]
        if hit:
            return hit[0]
    if len(found) == 1:
        return found[0]
    if not found:
        raise ConsoleError("no console org / onboarding not done")
    names = ", ".join(f"{o['uuid'][:8]} {o.get('name')}" for o in found)
    raise ConsoleError(f"several Console orgs ({names}): pick one with --org")


def _restrict_to_user(path: Path) -> None:
    """Owner-only access: 0600 off Windows, an ACL with only the user on it."""
    if os.name != "nt":
        os.chmod(path, 0o600)
        return
    sid = _user_sid()
    done = subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:F"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if done.returncode != 0:
        raise ConsoleError(f"cannot restrict the key file (icacls exit {done.returncode})")


def _user_sid() -> str:
    """The current Windows user's SID (an ACL by SID, not by a name from the environment)."""
    done = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    sid = done.stdout.strip().rsplit(",", 1)[-1].strip().strip('"') if done.returncode == 0 else ""
    if not re.fullmatch(r"S-1-[0-9-]+", sid):
        raise ConsoleError("cannot restrict the key file: the user's SID could not be read")
    return sid


def reserve_key_file(path: Path) -> int:
    """Create ``path`` empty (never overwrite) with user-only access; returns its descriptor.

    Done before the key exists, so a path that cannot be written fails while
    there is still nothing to lose.
    """
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise ConsoleError(f"{path} exists; give a new --out file (a key file is never overwritten)") from None
    except OSError as e:
        raise ConsoleError(f"cannot create {path}: {e.strerror or e}") from None
    try:
        _restrict_to_user(Path(path))
    except BaseException:
        os.close(fd)
        Path(path).unlink(missing_ok=True)
        raise
    return fd


def fill_key_file(fd: int, raw_key: str) -> None:
    """Write the key into a reserved file and close it."""
    try:
        data = raw_key.encode("utf-8")
        while data:
            data = data[os.write(fd, data):]
    finally:
        os.close(fd)


def write_key_file(path: Path, raw_key: str) -> None:
    """Create ``path`` (never overwrite), user-only, holding the key alone."""
    fill_key_file(reserve_key_file(path), raw_key)


def key_fingerprint(raw_key: str) -> str:
    """The first 8 hex of the key's sha256 (safe to print and compare)."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:8]


_DPAPI_DIR = Path(r"C:\devino-creds\secrets")


def dpapi_encrypt_key(raw_key: str, name: str) -> Path:
    """Encrypt ``raw_key`` with Windows DPAPI and write to ``C:\\devino-creds\\secrets\\<name>.dpapi``.

    The file is user-only (DPAPI is per-user already, the ACL prevents other
    users from even reading the ciphertext). Never overwrites an existing file.
    """
    dest = _DPAPI_DIR / f"{name}.dpapi"
    if dest.exists():
        raise ConsoleError(f"{dest} exists; pick a different --dpapi name")
    if os.name != "nt":
        raise ConsoleError("DPAPI encryption is only available on Windows")
    _DPAPI_DIR.mkdir(parents=True, exist_ok=True)
    escaped_dest = str(dest).replace("'", "''")
    done = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference = 'Stop'; "
         "$env:PSModulePath = \"$env:USERPROFILE\\Documents\\WindowsPowerShell\\Modules;"
         "$env:ProgramFiles\\WindowsPowerShell\\Modules;$PSHOME\\Modules\"; "
         "$plain = [Console]::In.ReadToEnd(); "
         "$ss = ConvertTo-SecureString $plain -AsPlainText -Force; "
         "$hex = ConvertFrom-SecureString $ss; "
         f"Set-Content -Path '{escaped_dest}' -Value $hex -NoNewline -Encoding UTF8"],
        input=raw_key, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if done.returncode != 0 or not dest.exists():
        dest.unlink(missing_ok=True)
        raise ConsoleError(f"DPAPI encrypt failed: {done.stderr.strip()}")
    try:
        got = dpapi_decrypt_key(dest.stem)
        if hashlib.sha256(got.encode()).digest() != hashlib.sha256(raw_key.encode()).digest():
            raise ConsoleError("DPAPI round-trip: decrypted key does not match")
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    _restrict_to_user(dest)
    return dest


def _session_for(sw, email: str, args) -> tuple[str, list[dict]]:
    key, orgs = _console_orgs(sw.backup_dir, email, auto_login=not args.no_login,
                              chrome=getattr(args, "chrome", None))
    if key is None:
        raise ConsoleError(f"{email}: {orgs}")
    return key, orgs


def _create_key(sw, args) -> None:
    num, email, org = sw.resolve_account(args.account)
    use_dpapi = bool(getattr(args, "dpapi", None))
    out = Path(args.out) if not use_dpapi else None
    if out is not None and out.exists():
        raise ConsoleError(f"{out} exists; give a new --out file (a key file is never overwritten)")
    if use_dpapi:
        dest = _DPAPI_DIR / f"{args.dpapi}.dpapi"
        if dest.exists():
            raise ConsoleError(f"{dest} exists; pick a different --dpapi name")
    key, orgs = _session_for(sw, email, args)
    credit = None
    if not args.org:
        cl_key = _claude_session(sw, email, org)
        if cl_key and org:
            with contextlib.suppress(bs.BillingSessionError, FileNotFoundError):
                credit = fetch_credit_link(cl_key, org)
    target = _pick_org(orgs, args.org, credit)
    others = {o["uuid"] for o in api_orgs(orgs)} - {target["uuid"]}
    fd = reserve_key_file(out) if out is not None else None
    try:
        made = create_key(sw.backup_dir, email, key, target["uuid"], args.name,
                          other_orgs=others, chrome=args.chrome)
    except BaseException:
        if fd is not None:
            os.close(fd)
            out.unlink(missing_ok=True)
        raise
    raw = made.pop("raw_key")
    try:
        if use_dpapi:
            saved = dpapi_encrypt_key(raw, args.dpapi)
            storage_msg = f"dpapi {saved}"
        else:
            fill_key_file(fd, raw)
            saved = out
            storage_msg = str(out)
    except BaseException:
        error(f"Error: key {made.get('id')} was created but could not be saved; "
              f"delete it: aswap console revoke-key {num} {made.get('id')} --yes")
        raise
    print(accent(f"  {num}: {email}  created key {args.name} in {target.get('name')} ({target['uuid'][:8]})"))
    expires = _utc(_str(made.get("expires_at"))) if made.get("expires_at") else "never"
    print(f"     id {made.get('id')}  last4 {raw[-4:]}  sha8 {key_fingerprint(raw)}  expires {expires}  -> {storage_msg}")
    if use_dpapi:
        print(dimmed(f"     read it: powershell -NoProfile -File C:\\devino-creds\\secrets\\copy-secret.ps1 {args.dpapi}"))
    if made.get("wrongOrg"):
        error(f"Error: the Console put it in another org than {target['uuid']}: check it, or revoke it")
        sys.exit(1)


def _revoke_key(sw, args) -> None:
    num, email, _org = sw.resolve_account(args.account)
    key, orgs = _session_for(sw, email, args)
    hits = [
        (o, k)
        for o in api_orgs(orgs) if not args.org or o["uuid"].startswith(args.org)
        for k in parse_keys(_request(_KEYS.format(org=o["uuid"]), key))
        if args.key in (k.id, k.name)
    ]
    if not hits:
        raise ConsoleError(f"no active key {args.key} in {email}'s Console orgs")
    if len(hits) > 1:
        ids = ", ".join(f"{k.id} (…{k.last4}, {o.get('name')})" for o, k in hits)
        raise ConsoleError(f"several keys are named {args.key}: {ids}; give the key id instead")
    o, k = hits[0]
    if not args.yes:
        print(f"  {num}: {email}  would delete key {k.name} …{k.last4} ({k.id}) "
              f"in {o.get('name')}; add --yes to delete it")
        return
    archive_key(key, o["uuid"], k.id, k.workspace_id or "default")
    print(accent(f"  {num}: {email}  deleted key {k.name} …{k.last4} ({k.id})"))


# After a link is sent, claude.ai's own state is read until it says "linked".
_CONFIRM_TRIES = 5
_CONFIRM_WAIT_S = 3.0


def _wait_for_api_org(session_key: str, timeout_s: float = 30.0) -> list[dict]:
    """The account's API orgs once the Console lists the new one (it can lag)."""
    deadline = time.monotonic() + timeout_s
    while True:
        with contextlib.suppress(bs.BillingSessionError, ValueError):
            found = api_orgs(fetch_console_orgs(session_key))
            if found:
                return found
        if time.monotonic() > deadline:
            return []
        time.sleep(2)


def _create_org(sw, args) -> None:
    """``aswap console create-org``: the Individual API org a plan's credit links to."""
    num, email, _org = sw.resolve_account(args.account)
    if _excluded(num):
        raise ConsoleError(f"account {num} is excluded from Console automation")
    key, orgs = _session_for(sw, email, args)
    have = api_orgs(_require_org_list(orgs))
    if have:
        names = ", ".join(f"{o.get('name')} ({str(o.get('uuid', ''))[:8]})" for o in have)
        print(f"  {num}: {email}  already has an API org: {names}; nothing to create")
        return
    print(f"  {num}: {email}  has no Console API org (claude.ai offers nothing to link its credit to)")
    print("     create: an Individual org through platform.claude.com/create ('Individual')")
    if not args.yes:
        print(dimmed("     dry run: nothing sent; add --yes to create it"))
        return
    with _claim_lock(sw.backup_dir):  # never beside a claim-due that could make one too
        made = create_org(sw.backup_dir, email, key, chrome=args.chrome)
    after = _wait_for_api_org(key)
    if not after:
        raise ConsoleError("the Console answered the create, but lists no API org yet; "
                           "run aswap console status in a minute")
    names = ", ".join(f"{o.get('name')} ({str(o.get('uuid', ''))[:8]})" for o in after)
    print(f"     created: {names}" + (f" [{made.get('uuid', '')[:8]}]" if made.get("uuid") else ""))
    print(dimmed(f"     next: aswap console link-credit {num} --org auto --yes"))


def _excluded(num: object) -> bool:
    return str(num) in {str(n) for n in _BATCH_EXCLUDE}


def _candidates_text(state: CreditLink) -> str:
    return ", ".join(f"{c['id']} {c['name']}" + (f" ({c['reason']})" if c["reason"] else "")
                     for c in state.candidates) or "none"


def _confirm_linked(key: str, org: str, tries: int) -> CreditLink | None:
    """claude.ai's credit link, re-read until it is ``linked`` (the last answer either way)."""
    state = None
    for attempt in range(max(1, tries)):
        if attempt:
            time.sleep(_CONFIRM_WAIT_S)
        with contextlib.suppress(bs.SessionBlocked, FileNotFoundError):
            state = fetch_credit_link(key, org)
            if state.status == "linked":
                break
    return state


def send_link(sw, num: str, email: str, org: str, key: str, state: CreditLink, pick: dict, *,
              chrome: str | None = None, out=print) -> CreditLink:
    """Link the plan's credit to ``pick`` and return claude.ai's confirmed ``linked`` state.

    The direct request goes first. When claude.ai refuses it for the missing
    browser check, the Billing page's own "Link organization" dialog is
    driven in aswap's browser with the account's stored claude.ai session.
    Either way the link counts only once ``link-state`` says ``linked`` to
    that org.
    """
    path, body = link_request(org, pick["id"], state.terms_version)
    failure: Exception | None = None
    try:
        bs._request(path, key, post=body)
    except bs.SessionExpired:
        raise ConsoleError(f"claude.ai session expired: aswap login {num} --auto") from None
    except FileNotFoundError:
        raise ConsoleError("claude.ai has no credit link to send (404)") from None
    except bs.BillingSessionError as e:
        if not needs_browser_check(e):
            # Not proof that nothing was linked (the request is retried once on a lost
            # answer, and the first try may have landed): claude.ai's state decides.
            failure = LinkRefused(f"claude.ai refused the link ({e})")
        else:
            out(dimmed("     claude.ai wants its browser check: linking through Settings > Billing "
                       "in aswap's browser"))
            try:
                link_in_browser(sw.backup_dir, email, key, org, pick["id"], pick.get("name"), chrome=chrome)
            except Exception as page_error:  # noqa: BLE001 - a browser error after the click is not "not linked"
                # The page's request may still have been sent: claude.ai's state decides.
                failure = page_error
    after = _confirm_linked(key, org, 1 if isinstance(failure, LinkRefused) else _CONFIRM_TRIES)
    if after is not None and after.status == "linked":
        if after.console_org_id != pick["id"]:
            raise ConsoleError(
                f"claude.ai says the credit is linked to {after.console_org_name} "
                f"({after.console_org_id}), not {pick['id']}"
            )
        return after
    if isinstance(failure, bs.BillingSessionError):
        raise ConsoleError(str(failure))
    if failure is not None:
        raise ConsoleError(f"the Billing page could not be driven ({type(failure).__name__})")
    raise ConsoleError(f"the link was sent but claude.ai still says: {_credit_text(after, None)}")


def _pick_link_org(sw, email: str, state: CreditLink, wanted: str, *, auto_login: bool,
                   chrome: str | None = None, out=print) -> dict:
    """The candidate ``--org`` names: an id, or ``auto`` (``pick_auto_org``)."""
    if wanted == "auto":
        ckey, orgs = _console_orgs(sw.backup_dir, email, auto_login=auto_login, chrome=chrome, out=out)
        if ckey is None:
            raise ConsoleError(f"--org auto needs {email}'s Console login: {orgs}")
        return pick_auto_org(state.candidates, api_orgs(orgs))
    pick = [c for c in state.candidates if c["id"] == wanted]
    if not pick:
        raise ConsoleError(f"{wanted} is not one of {email}'s linkable orgs: {_candidates_text(state)}")
    if pick[0]["reason"]:
        raise ConsoleError(f"{pick[0]['name']} cannot be linked: {pick[0]['reason']}")
    return pick[0]


def _link_credit(sw, args) -> None:
    num, email, org = sw.resolve_account(args.account)
    if _excluded(num):
        raise ConsoleError(f"account {num} is never linked by aswap")
    key = _claude_session(sw, email, org)
    if not key or not org:
        raise ConsoleError(f"no claude.ai session for {email}: aswap login {num} --auto")
    chrome = getattr(args, "chrome", None)
    try:
        state = fetch_credit_link(key, org, candidates=True)
    except bs.SessionExpired:
        raise ConsoleError(f"claude.ai session expired: aswap login {num} --auto") from None
    if getattr(args, "page_check", False):
        section = read_billing_page(sw.backup_dir, email, key, org, chrome=chrome)
        print(f"  {num}: {email}  link-state: {_credit_text(state, None)}")
        print("     Billing page, API credits: " + " / ".join((section.get("text") or "").split("\n")))
        buttons = ", ".join(b.get("text") or "?" for b in section.get("buttons") or []) or "none"
        print(dimmed(f"     buttons: {buttons}; links: {', '.join(section.get('links') or []) or 'none'}"))
        print(dimmed("     nothing was pressed"))
        return
    if not args.org:
        raise ConsoleError("--org is required: a Console org id, or auto")
    if state.status == "linked":
        raise ConsoleError(f"{email}'s credit is already linked to {state.console_org_name} (a link is permanent)")
    if state.status != "eligible":
        raise ConsoleError(f"{email} cannot link a credit: {_credit_text(state, None)}")
    # A dry run never signs in: --org auto then needs the Console session to exist already.
    pick = _pick_link_org(sw, email, state, args.org,
                          auto_login=bool(args.yes) and not getattr(args, "no_login", False), chrome=chrome)
    path, body = link_request(org, pick["id"], state.terms_version)
    print(f"  {num}: {email}  link the monthly API credit to {accent(pick['name'] or pick['id'])} ({pick['id']})")
    print(dimmed("     PERMANENT: claude.ai never lets this plan link another org."))
    print(f"     POST {endpoints.claude_ai_base()}{path}")
    shown = bs.request_headers("<redacted>", posted=True)
    print("     headers: " + ", ".join(f"{k}: {v}" for k, v in shown.items()))
    print(f"     body: {json.dumps(body)}")
    if not args.yes:
        print(dimmed("     dry run: nothing sent; add --yes to link it (through the Billing page "
                     "in aswap's browser if claude.ai asks for its browser check)"))
        return
    after = send_link(sw, str(num), email, org, key, state, pick, chrome=chrome)
    print(accent(f"     linked: {_credit_text(after, None)}"))


# --- claim-due ---------------------------------------------------------------------
#
# ``aswap console claim-due`` is meant to run every hour: it links each plan
# whose credit became linkable, makes its key and hands it to the AI proxy.
# What it did is kept in ``console_claims.json`` (ids, names, the key's last 4
# and hash: no secret), so a run that stopped halfway (credit not granted
# yet, proxy route not live) is finished by a later one and nothing is done
# twice. A credit linked before this command existed is followed from its
# next monthly grant on; its present key is left alone. Every month's new
# credit gets its own key the same way, and each event a person should know
# of (claimable tomorrow, claimed, failed) is sent once as a notice.

CLAIMS_FILE = "console_claims.json"
PROXY_BASE_ENV = "ASWAP_PROXY_BASE_URL"
DEFAULT_PROXY_BASE = "https://proxyai.devino.ca"
_PROXY_PAID_KEYS = "/api/admin/paid-keys"
_PROXY_PAID_STATUS = "/api/admin/paid-fallback/status"
_ADMIN_KEY_ENVS = ("ORF_ADMIN_KEY", "PROD_ADMIN_API_KEY")


def _claims_load(root: Path) -> dict:
    path = Path(root) / CLAIMS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        # Read as empty, every link made here would look "linked by hand" and never get its key.
        raise ConsoleError(f"{path} cannot be read: fix or restore it before claiming") from None
    if not isinstance(data, dict):
        raise ConsoleError(f"{path} is not a claims file: fix or restore it before claiming")
    return {k: v for k, v in data.items() if isinstance(v, dict)}


_CLAIM_LOCK = "console_claims.lock"
# Under the hour between two scheduled runs: the task kills a run at 55 minutes without
# letting it remove its lock, and the next run must not be refused for that.
_CLAIM_LOCK_STALE_S = 57 * 60.0
# A lock whose run is still alive is kept this long (a run by hand may outlast the hour);
# past it the process id must be another program's, reusing the number.
_CLAIM_LOCK_DEAD_S = 6 * 3600.0


def _pid_alive(pid: int) -> bool:
    """A process with this id is running. (Never ``os.kill(pid, 0)`` on Windows: it ends the process.)"""
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True  # it exists, and is not ours to signal
        return True
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 5  # access denied: it exists
    try:
        code = wintypes.DWORD()
        return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        kernel.CloseHandle(handle)


def _lock_is_stale(path: Path) -> bool:
    age = time.time() - path.stat().st_mtime
    if age <= _CLAIM_LOCK_STALE_S:
        return False
    if age > _CLAIM_LOCK_DEAD_S:
        return True
    try:
        pid = int(path.read_text(encoding="ascii").strip() or 0)
    except (OSError, ValueError):
        return True
    return not _pid_alive(pid)


@contextlib.contextmanager
def _claim_lock(root: Path):
    """One ``claim-due --yes`` at a time: two would each see "no key yet" and make one."""
    path = Path(root) / _CLAIM_LOCK
    with contextlib.suppress(OSError):
        if _lock_is_stale(path):
            path.unlink()  # left by a run that was killed
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    except FileExistsError:
        raise ConsoleError("another aswap console claim-due is running (or was killed under an hour "
                           f"ago: {path})") from None
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        with contextlib.suppress(OSError):
            path.unlink()


def _claims_save(root: Path, claims: dict) -> None:
    path = Path(root) / CLAIMS_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(claims, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _dpapi_supported() -> bool:
    return os.name == "nt"


def dpapi_decrypt_key(name: str) -> str:
    """The key ``dpapi_encrypt_key`` stored under ``name``. Never print it.

    Reads the ConvertFrom-SecureString hex format first (the current format).
    Falls back to raw ProtectedData.Unprotect for old files written before
    the hex-format fix (PR #79).
    """
    dest = _DPAPI_DIR / f"{name}.dpapi"
    escaped = str(dest).replace("'", "''")
    done = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference = 'Stop'; "
         "$env:PSModulePath = \"$env:USERPROFILE\\Documents\\WindowsPowerShell\\Modules;"
         "$env:ProgramFiles\\WindowsPowerShell\\Modules;$PSHOME\\Modules\"; "
         f"$ss = (Get-Content '{escaped}' -Raw).Trim() | ConvertTo-SecureString; "
         "$p = [Runtime.InteropServices.Marshal]::PtrToStringBSTR("
         "[Runtime.InteropServices.Marshal]::SecureStringToBSTR($ss)); "
         "[Console]::Out.Write($p)"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    raw = done.stdout.strip()
    if not raw.isascii():
        raw = ""  # a mis-decoded read (U+FFFD) is never handed out as a key
    if done.returncode == 0 and raw:
        return raw
    raw = _dpapi_decrypt_raw_protecteddata(dest)
    if raw:
        return raw
    raise ConsoleError(f"cannot read {dest} (DPAPI)")


def _dpapi_decrypt_raw_protecteddata(dest: Path) -> str | None:
    """Fall back to raw ProtectedData.Unprotect for old-format DPAPI files."""
    if not dest.exists():
        return None
    escaped = str(dest).replace("'", "''")
    done = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference = 'Stop'; "
         "Add-Type -AssemblyName System.Security; "
         f"$raw = [IO.File]::ReadAllBytes('{escaped}'); "
         "$plain = [Security.Cryptography.ProtectedData]::Unprotect("
         "$raw, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser); "
         "[Console]::Out.Write([Text.Encoding]::UTF8.GetString($plain))"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    raw = done.stdout.strip()
    if not raw.isascii():
        raw = ""  # a mis-decoded read (U+FFFD) is never handed out as a key
    return raw if done.returncode == 0 and raw else None


def dpapi_migrate_old_files() -> list[tuple[str, str]]:
    """Re-encrypt old raw-ProtectedData DPAPI files to the hex format.

    Returns ``[(name, status)]`` for each file, where status is one of:
    ``"ok"`` (already hex format), ``"migrated"`` (re-encrypted),
    ``"failed"`` (could not read or re-encrypt).

    Touches ``anthropic-credit-*.dpapi`` and ``orf-*.dpapi`` under the
    secrets directory.  The write is atomic: a ``.dpapi.migrating`` temp
    is written and verified, then ``os.replace()`` overwrites the original,
    so the original always exists at every point.  An interrupted run may
    leave ``.dpapi.migrating`` files; these are cleaned up at the start
    of the next run and never match the key globs.
    """
    if not _dpapi_supported() or not _DPAPI_DIR.is_dir():
        return []
    for leftover in _DPAPI_DIR.glob("*.dpapi.migrating"):
        leftover.unlink(missing_ok=True)
    for leftover in _DPAPI_DIR.glob("*-migrate-tmp.dpapi"):
        leftover.unlink(missing_ok=True)
    results: list[tuple[str, str]] = []
    globs = ["anthropic-credit-*.dpapi", "orf-*.dpapi"]
    seen: set[str] = set()
    for pattern in globs:
        for path in sorted(_DPAPI_DIR.glob(pattern)):
            name = path.stem
            if name in seen or "-migrate-tmp" in name:
                continue
            seen.add(name)
            done = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "$ErrorActionPreference = 'Stop'; "
                 "$env:PSModulePath = \"$env:USERPROFILE\\Documents\\WindowsPowerShell\\Modules;"
                 "$env:ProgramFiles\\WindowsPowerShell\\Modules;$PSHOME\\Modules\"; "
                 f"$ss = (Get-Content '{str(path).replace(chr(39), chr(39) * 2)}' -Raw).Trim() "
                 "| ConvertTo-SecureString"],
                capture_output=True, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if done.returncode == 0:
                results.append((name, "ok"))
                continue
            raw = _dpapi_decrypt_raw_protecteddata(path)
            if not raw:
                results.append((name, "failed"))
                continue
            tmp_path = path.with_suffix(".dpapi.migrating")
            tmp_path.unlink(missing_ok=True)
            try:
                escaped_tmp = str(tmp_path).replace("'", "''")
                enc = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     "$ErrorActionPreference = 'Stop'; "
                     "$env:PSModulePath = \"$env:USERPROFILE\\Documents\\WindowsPowerShell\\Modules;"
                     "$env:ProgramFiles\\WindowsPowerShell\\Modules;$PSHOME\\Modules\"; "
                     "$plain = [Console]::In.ReadToEnd(); "
                     "$ss = ConvertTo-SecureString $plain -AsPlainText -Force; "
                     "$hex = ConvertFrom-SecureString $ss; "
                     f"Set-Content -Path '{escaped_tmp}' -Value $hex -NoNewline -Encoding UTF8"],
                    input=raw, capture_output=True, text=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if enc.returncode != 0 or not tmp_path.exists():
                    raise ConsoleError(f"re-encrypt failed: {enc.stderr.strip()}")
                dec = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     "$ErrorActionPreference = 'Stop'; "
                     "$env:PSModulePath = \"$env:USERPROFILE\\Documents\\WindowsPowerShell\\Modules;"
                     "$env:ProgramFiles\\WindowsPowerShell\\Modules;$PSHOME\\Modules\"; "
                     f"$ss = (Get-Content '{escaped_tmp}' -Raw).Trim() | ConvertTo-SecureString; "
                     "$p = [Runtime.InteropServices.Marshal]::PtrToStringBSTR("
                     "[Runtime.InteropServices.Marshal]::SecureStringToBSTR($ss)); "
                     "[Console]::Out.Write($p)"],
                    capture_output=True, text=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                got = dec.stdout.strip()
                if dec.returncode != 0 or got != raw:
                    raise ConsoleError("migration round-trip mismatch")
                os.replace(tmp_path, path)
                results.append((name, "migrated"))
            except Exception:
                tmp_path.unlink(missing_ok=True)
                results.append((name, "failed"))
    return results


def _proxy_admin_key() -> str | None:
    return next((os.environ[n].strip() for n in _ADMIN_KEY_ENVS if os.environ.get(n, "").strip()), None)


def _proxy_base() -> str:
    """The AI proxy's base URL: https, or http to this machine only (it is sent the admin key)."""
    url = (os.environ.get(PROXY_BASE_ENV) or "").strip().rstrip("/") or DEFAULT_PROXY_BASE
    endpoints._parse(PROXY_BASE_ENV, url)
    return url


def fetch_prod_paid_keys() -> list[dict] | None:
    """The paid keys the AI proxy holds on prod (``paid_keys.keys``); ``None`` when it cannot be read.

    Each row has ``label``, ``fp8`` (the first 8 hex of the key's sha256),
    ``org``, ``credit_left_usd``, ``expires_at``, ``usable`` and ``why``:
    never a key.
    """
    admin = _proxy_admin_key()
    if not admin:
        return None
    headers = {"Authorization": f"Bearer {admin}", "x-api-key": admin,
               "Accept": "application/json",
               "User-Agent": "aswap-console-credit"}
    try:
        status, text = bs._http_get(_proxy_base() + _PROXY_PAID_STATUS, headers, 30.0)
        data = json.loads(text) if status == 200 else None
    except (bs.BillingSessionError, endpoints.EndpointOverrideError, ValueError):
        return None
    paid = data.get("paid_keys") if isinstance(data, dict) else None
    rows = paid.get("keys") if isinstance(paid, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else None


def local_key_prints() -> list[tuple[str, str]]:
    """``(sha8, last4)`` of every credit key kept in DPAPI (``anthropic-credit-*``, ``orf-*``).

    Each is decrypted in this process only to be hashed: nothing of it but
    those two is kept, and a file that cannot be read (or holds something
    other than one key) is skipped.
    """
    if not _dpapi_supported() or not _DPAPI_DIR.is_dir():
        return []
    out = []
    for pattern in ("anthropic-credit-*.dpapi", "orf-*.dpapi"):
        for path in sorted(_DPAPI_DIR.glob(pattern)):
            if "-migrate-tmp" in path.stem:
                continue
            try:
                raw = dpapi_decrypt_key(path.stem)
            except (ConsoleError, OSError):
                continue
            if raw.startswith("sk-ant-") and len(raw.split()) == 1:
                out.append((key_fingerprint(raw), raw[-4:]))
    return out


def prod_state(org: ConsoleOrg, email: str, prod: list[dict] | None,
               prints: list[tuple[str, str]]) -> str:
    """Whether ``org``'s key is live on the proxy: by the key's hash, else by org or label name."""
    if prod is None:
        return "prod unknown"
    tails = {k.last4 for k in org.keys if k.status == "active" and k.last4}
    mine = {sha for sha, last4 in prints if last4 in tails}
    hit = [r for r in prod if r.get("fp8") in mine]
    if not hit:
        names = {org.name, _credit_user(email)} | {k.name for k in org.keys if k.status == "active"}
        hit = [r for r in prod if r.get("org") in (org.name, org.uuid) or r.get("label") in names]
    if not hit:
        return "not on prod"
    row = next((r for r in hit if r.get("usable") is True), hit[0])
    fp8 = row.get("fp8")
    fp8 = fp8 if isinstance(fp8, str) and re.fullmatch(r"[0-9a-f]{8}", fp8) else "?"
    if row.get("usable") is True:
        return f"on prod: {fp8} live"
    why = row.get("why") if isinstance(row.get("why"), str) else ""
    return f"on prod: off ({re.sub(r'[^A-Za-z0-9 _.,:$%/-]', '', why)[:80] or 'not usable'})"


class PushResult(NamedTuple):
    result: str  # "pushed" | "pending" | "failed" | "retry"
    why: str
    usable: bool | None = None  # what the proxy says of the key once stored
    usable_why: str = ""


_KEY_LIKE = re.compile(r"sk-[A-Za-z0-9_-]{8,}", re.IGNORECASE)
_PROXY_NAME = re.compile(r"[^A-Za-z0-9._@-]")


def _safe_text(text: object, cap: int = 160) -> str:
    """Words from another service, safe to print and mail: plain characters, no key, capped."""
    if not isinstance(text, str):
        return ""
    # Odd characters go first: taken out after the key check, they could join a key back together.
    text = re.sub(r"[^A-Za-z0-9 _.,:;()$%/@'+=#\[\]\\-]", "", text)
    return _KEY_LIKE.sub("[key]", text)[:cap].strip()


def proxy_name(value: str) -> str:
    """``value`` as the proxy takes a label or an org: 1-40 of letters, digits, ``. _ @ -``."""
    name = _PROXY_NAME.sub("-", value).lstrip("._@-")[:40]
    return name or "unnamed"


def push_paid_key(raw_key: str, *, label: str, org: str, expires_at: str | None,
                  grant_usd: float | None, credit_usd: float | None = None) -> PushResult:
    """Hand a credit key to the AI proxy's key store (``POST /api/admin/paid-keys``).

    ``org`` is the Console org's id: the proxy counts one balance per org,
    so every key of one org must name it the same way. ``credit_usd`` is
    what the grant still holds (left out: the whole grant).

    ``pushed`` only when the proxy answers with this key's own fp8.
    ``pending``: nothing is wrong with the key, the route is not deployed
    (404) or this run has no admin key. ``retry``: the proxy could not be
    reached or could not tell (5xx). ``failed``: it refused (bad field, or
    Anthropic refused the key). The admin key is read from the environment,
    and what the proxy said is cleaned of anything key-shaped before it is
    reported.
    """
    admin = _proxy_admin_key()
    if not admin:
        return PushResult("pending", f"no admin key in {' or '.join(_ADMIN_KEY_ENVS)}")
    url = _proxy_base() + _PROXY_PAID_KEYS
    fields: dict = {"key": raw_key, "label": proxy_name(label), "org": proxy_name(org),
                    "expires_at": expires_at, "grant_usd": grant_usd, "by": "aswap claim-due"}
    if expires_at:
        # The date comes from the claim (the credit's own end). The proxy refuses
        # a date about 30 days away unless told so: that is a new key's own end.
        fields["expires_is_credit_end"] = True
    if credit_usd is not None and grant_usd is not None:
        fields["credit_usd"] = max(0.0, min(float(credit_usd), float(grant_usd)))
    headers = {"Authorization": f"Bearer {admin}", "x-api-key": admin,
               "Content-Type": "application/json",
               "Accept": "application/json", "User-Agent": "aswap-claim-due"}
    try:
        status, text = bs._http_get(url, headers, 60.0, json.dumps(fields))
    except bs.BillingSessionError:
        return PushResult("retry", "the proxy could not be reached")
    try:
        answer = json.loads(text)
    except ValueError:
        answer = None
    answer = answer if isinstance(answer, dict) else {}
    if status == 404:
        return PushResult("pending", "the proxy has no paid-keys route yet (404)")
    said = _safe_text(answer.get("error")) or _safe_text(answer.get("note"))
    if 200 <= status < 300:
        if answer.get("fp8") != key_fingerprint(raw_key):
            return PushResult("retry", f"proxy HTTP {status} did not confirm this key")
        usable = answer.get("usable") if isinstance(answer.get("usable"), bool) else None
        dated = ""
        if "expires_at" in answer and _other_date(answer["expires_at"], expires_at):
            # It had this key already, with another end date (one typed by hand) or none:
            # the claim's is the credit's own. Only the date changes, never the key.
            was = _safe_text(answer["expires_at"]) or "none"
            code = _proxy_set_end_date(key_fingerprint(raw_key), expires_at)
            if not 200 <= code < 300:
                # Not "pushed": that would end the retries and hide the wrong date.
                return PushResult("failed" if 400 <= code < 500 and code != 429 else "retry",
                                  f"it has the key with a WRONG END DATE: {was}, the credit ends "
                                  f"{expires_at}; correcting it failed ({f'HTTP {code}' if code else 'no answer'})")
            dated = f", end date corrected from {was} to {expires_at}"
        return PushResult("pushed", f"HTTP {status}" + (f", {said}" if said else "") + dated, usable,
                          _safe_text(answer.get("why")))
    if status == 409:
        # "Already there" counts only when the proxy lists this very key.
        rows = fetch_prod_paid_keys()
        row = next((r for r in rows or [] if r.get("fp8") == key_fingerprint(raw_key)), None)
        if row is not None:
            usable = row.get("usable") if isinstance(row.get("usable"), bool) else None
            return PushResult("pushed", "already on the proxy (409)", usable, _safe_text(row.get("why")))
        return PushResult("failed", "proxy HTTP 409 and it does not list this key")
    why = f"proxy HTTP {status}" + (f": {said}" if said else "")
    return PushResult("retry" if status >= 500 or status == 429 else "failed", why)


def _verify_key_works(raw_key: str) -> tuple[bool | None, str]:
    """One minimal Anthropic API call: ``(works, reason)``, ``None`` when it could not
    tell (no answer, 429, 5xx). Never prints the key."""
    try:
        body = json.dumps({"model": "claude-haiku-5-5", "max_tokens": 1,
                           "messages": [{"role": "user", "content": "hi"}]}).encode()
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body,
                                     headers={"x-api-key": raw_key, "anthropic-version": "2023-06-01",
                                              "content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return (None if e.code >= 500 or e.code == 429 else False), f"HTTP {e.code}"
    except Exception as e:
        return None, str(e)[:80]


def _other_date(theirs: object, ours: str | None) -> bool:
    """Ours is known, and theirs is none or more than an hour from it."""
    try:
        b = datetime.fromisoformat(str(ours).replace("Z", "+00:00"))
        if theirs is None:
            return True
        a = datetime.fromisoformat(str(theirs).replace("Z", "+00:00"))
        return abs((a - b).total_seconds()) > 3600
    except (TypeError, ValueError):
        return False


def _proxy_set_end_date(fp8: str, expires_at: str | None) -> int:
    """Correct a stored key's end date, the credit's own, and nothing else.
    The HTTP status, 0 when there was no answer."""
    admin = _proxy_admin_key()
    if not admin:
        return 0
    url = _proxy_base() + _PROXY_PAID_KEYS + f"/{fp8}"
    body = json.dumps({"expires_at": expires_at, "expires_is_credit_end": True}).encode()
    req = urllib.request.Request(url, method="PATCH", data=body,
                                 headers={"x-api-key": admin, "Accept": "application/json",
                                          "Content-Type": "application/json",
                                          # urllib's default UA gets Cloudflare 1010
                                          "User-Agent": "aswap-proxy-date"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError):
        return 0


def _credit_user(email: str) -> str:
    return email.split("@")[0]


# What one credit cycle adds to a claim: archived to ``history`` when the next cycle starts.
_CYCLE_FIELDS = ("cycle", "keyName", "keyId", "keyLast4", "keySha8", "dpapi", "pushed", "pushedSha8",
                 "pushedAt", "prodUsable", "prodWhy", "grantUsd", "creditUsd", "expiresAt", "grantedAt",
                 "lastGrantAt", "cycleStartedAt", "cycleDueAt", "cycleSince")


def _cycle_grant(c_org: ConsoleOrg, claim: dict) -> CreditGrant | None:
    """The granted credit this cycle's key is for: the newest one with money left
    that no earlier cycle of the claim already used."""
    spent_at = set(claim.get("spentGrants") or [])
    spent_exp = set(claim.get("spentExpiries") or [])
    live = [g for g in c_org.grants if g.kind == "promo" and g.remaining_usd > 0
            and not (g.granted_at and g.granted_at in spent_at)
            and not (g.expires_at and g.expires_at in spent_exp)]
    since = _ts(claim.get("cycleSince"))
    if since is not None:
        # A renewal's key is for the new credit: a grant from before it is last month's. (The
        # Console dates a grant at or after its period's start: #8, read 2026-12-02.)
        live = [g for g in live if _ts(g.granted_at) is None or _ts(g.granted_at) >= since]
    live.sort(key=lambda g: g.granted_at or "")
    return live[-1] if live else None


_GRANT_WAIT_H = 72.0


def _grant_wait(claim: dict) -> str:
    """Said while the Console shows no credit yet; a failure once that has lasted three days."""
    since = _ts(claim.get("cycleStartedAt") or claim.get("linkedAt"))
    # Counted from the link, not from the next date claude.ai names: a linked plan gets its
    # first credit at once (#8: linked and granted 2026-11-27, next credit 2026-12-08), so one
    # still missing after three days is worth a look even with a date ahead.
    if since is not None and (_now() - since).total_seconds() > _GRANT_WAIT_H * 3600:
        # The same words every hour: one notice, not one per run.
        raise ConsoleError(
            f"no credit granted since {_utc(since.isoformat())} (over {_GRANT_WAIT_H:.0f} h): "
            "check the org's Billing page in the Console"
        )
    return "credit not granted yet"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ts(iso: object) -> datetime | None:
    if not isinstance(iso, str) or not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _cycle_names(email: str, claim: dict) -> tuple[str, str, str]:
    """``(Console key name, DPAPI name, proxy label)`` of the claim's current cycle.

    The first credit keeps the plain names; a renewal adds the day its
    credit was granted, since a key file is never overwritten and the proxy
    stores each key once.
    """
    user = _credit_user(email)
    tail = f"-{claim['cycle']}" if claim.get("cycle") else ""
    return f"orf-{user}{tail}", f"anthropic-credit-{user}{tail}", proxy_name(f"{user}{tail}")


def _claim_key(sw, num: str, email: str, claim: dict, args, ctx: dict) -> tuple[bool, str]:
    """Make (or find) the claimed credit's key in DPAPI: ``(ready, what happened)``."""
    name, dpapi_name, _label = _cycle_names(email, claim)
    dest = _DPAPI_DIR / f"{dpapi_name}.dpapi"
    if claim.get("wrongOrgKeyId"):
        raise ConsoleError(
            f"the Console put key {claim['wrongOrgKeyId']} in another org than {claim.get('consoleOrgId')}: "
            f"revoke it, delete {dest} and remove wrongOrgKeyId from {CLAIMS_FILE}"
        )
    if claim.get("keySha8") and claim.get("expiresAt") and dest.exists():
        return True, f"key {name} …{claim.get('keyLast4')} in dpapi"
    ckey, orgs = _console_orgs(sw.backup_dir, email, auto_login=not ctx["no_login"],
                               chrome=args.chrome, out=ctx["out"])
    if ckey is None:
        raise ConsoleError(f"Console: {orgs}")
    target = [o for o in api_orgs(orgs) if o["uuid"] == claim.get("consoleOrgId")]
    if not target:
        raise ConsoleError(f"{email}'s Console login does not list the linked org {claim.get('consoleOrgId')}")
    c_org = read_org(ckey, target[0])
    grant = _cycle_grant(c_org, claim)
    if grant is not None:
        claim.update(grantUsd=grant.granted_usd, creditUsd=grant.remaining_usd,
                     expiresAt=grant.expires_at, grantedAt=grant.granted_at)
    named = [k for k in c_org.keys if k.status == "active" and k.name == name]
    if dest.exists():
        # A run that stopped between saving the key and noting it: adopt the key if it is this org's.
        raw = dpapi_decrypt_key(dpapi_name)
        if not any(k.last4 == raw[-4:] for k in c_org.keys if k.status == "active"):
            raise ConsoleError(f"{dest} exists but is not an active key of {c_org.name}: not overwritten")
        claim.update(keyName=name, keyLast4=raw[-4:], keySha8=key_fingerprint(raw), dpapi=dpapi_name)
        if grant is None and not claim.get("expiresAt"):
            return False, f"key {name} …{raw[-4:]} in dpapi; {_grant_wait(claim)}: sent on a later run"
        return True, f"key {name} …{raw[-4:]} in dpapi"
    if named:
        raise ConsoleError(
            f"key {name} …{named[0].last4} exists in {c_org.name} but its secret was never saved: "
            f"aswap console revoke-key {num} {named[0].id} --yes, then run this again"
        )
    if grant is None:
        return False, f"{_grant_wait(claim)}: the key is made on a later run"
    others = {o["uuid"] for o in api_orgs(orgs)} - {c_org.uuid}
    made = create_key(sw.backup_dir, email, ckey, c_org.uuid, name, other_orgs=others, chrome=args.chrome)
    raw = made.pop("raw_key")
    try:
        dpapi_encrypt_key(raw, dpapi_name)
    except BaseException:
        error(f"Error: key {made.get('id')} was created but DPAPI encrypt failed; "
              f"delete it: aswap console revoke-key {num} {made.get('id')} --yes")
        raise
    if made.get("wrongOrg"):
        # Never noted as the claim's key: a later run must not hand it to the proxy.
        claim["wrongOrgKeyId"] = made.get("id")
        raise ConsoleError(f"the Console put key {made.get('id')} in another org than {c_org.uuid}: check it")
    claim.update(keyName=name, keyId=made.get("id"), keyLast4=raw[-4:], keySha8=key_fingerprint(raw),
                 dpapi=dpapi_name)
    return True, f"created key {name} …{raw[-4:]} sha8 {claim['keySha8']} -> dpapi {dest}"


def _claim_pushed(claim: dict) -> bool:
    """The proxy holds the claim's current key (not one it replaced)."""
    return bool(claim.get("keySha8")) and claim.get("pushedSha8") == claim.get("keySha8")


class ClaimRetry(ConsoleError):
    """This run could not finish a step that a later run will: nobody is needed."""


def _claim_push(email: str, claim: dict) -> tuple[bool, str]:
    """Send the claimed key to the proxy: ``(the proxy has it, what happened)``."""
    if _claim_pushed(claim):
        return True, "proxy: already has it"
    raw = dpapi_decrypt_key(claim["dpapi"])
    if key_fingerprint(raw) != claim.get("keySha8"):
        raise ConsoleError(f"the key in dpapi {claim['dpapi']} is not the one made for {email}")
    pushed = push_paid_key(
        raw, label=_cycle_names(email, claim)[2], org=claim.get("consoleOrgId") or "",
        expires_at=claim.get("expiresAt"), grant_usd=claim.get("grantUsd"),
        credit_usd=claim.get("creditUsd"),
    )
    if pushed.result == "pushed":
        # Whatever this says, the key stays on the proxy: no key is ever deleted without a
        # person's yes. The proxy tested it before storing it and skips one that is refused.
        ok, verify_why = _verify_key_works(raw)
        if ok is None:
            raise ClaimRetry(f"proxy: has the key, but Anthropic did not answer the test call "
                             f"({verify_why}); the next run tests it again")
        if not ok:
            raise ConsoleError(
                f"the proxy has the key but Anthropic refused it ({verify_why}): it may be revoked "
                "or the org has no credit. It was not deleted")
        claim.update(pushed=True, pushedSha8=claim["keySha8"], pushedAt=bs._now_iso(),
                     prodUsable=pushed.usable, prodWhy=pushed.usable_why)
        claim.pop("pushPending", None)
        return True, f"proxy: pushed ({pushed.why})"
    if pushed.result == "pending":
        claim["pushPending"] = pushed.why
        return False, f"proxy: PENDING, {pushed.why}; the key stays in dpapi and a later run sends it"
    if pushed.result == "retry":
        raise ClaimRetry(f"proxy: push not done, {pushed.why}; the key stays in dpapi for the next run")
    raise ConsoleError(f"proxy: push failed, {pushed.why}; the key stays in dpapi")


def _cycle_done(claim: dict, push: bool) -> bool:
    """Nothing is left to do for the claim's current credit."""
    if claim.get("adopted") and not claim.get("cycle"):
        return True  # linked before claim-due existed: its first key is not this command's
    return bool(claim.get("keySha8") and claim.get("expiresAt") and (_claim_pushed(claim) or not push))


def _new_grant(claim: dict, state: CreditLink) -> datetime | None:
    """When the credit after the one the claim's key is for began, or ``None`` (there is none yet).

    claude.ai says it twice: the last grant's period start moves on, and
    the date of the next credit, once passed, is replaced by a later one.
    Either is enough; the second covers a ``link-state`` that is slow to
    name the new grant. The two dates of one renewal lie hours apart, in
    either order, so a date counts as another credit only when it is weeks
    past the renewal already under way.
    """
    if not _cycle_done(claim, False):
        return None
    new, old = _ts(state.last_grant_at), _ts(claim.get("lastGrantAt"))
    # The renewal under way, by its date and by the grant its key was really made for: a cycle
    # whose key was made late is for a later grant than its date says.
    current = _ts(claim.get("cycleDueAt"))
    granted = _ts(claim.get("grantedAt"))

    def later(when: datetime) -> bool:
        # Weeks past the renewal under way, and not a date of the present key's own grant
        # (a grant's dates are never more than two days after it).
        return ((current is None or when - current > _CYCLE_APART)
                and (granted is None or when - granted > timedelta(days=2)))

    # Without a noted last grant the period start says nothing (it may be the present key's own).
    # For a credit followed from a later day on, a period start from before that day is the
    # credit it already had, catching up.
    adopted = _ts(claim.get("adoptedAt")) if current is None else None
    if ("lastGrantAt" in claim and new is not None and (old is None or new > old) and later(new)
            and not (adopted is not None and old is not None and new <= adopted)):
        return new
    due, nxt = _ts(claim.get("nextGrantAt")), _ts(state.next_grant_at)
    if due is not None and nxt is not None and due <= _now() and nxt > due and later(due):
        return due
    return None


_CYCLE_APART = timedelta(days=20)  # credits are monthly


def _start_cycle(claim: dict, state: CreditLink, stamp: datetime) -> None:
    """Close the claim's credit and open the next: the old key's fields go to ``history``."""
    done = {k: claim.pop(k) for k in _CYCLE_FIELDS if k in claim}
    if done.get("keySha8"):
        claim.setdefault("history", []).append(done)
    for name, bucket in (("grantedAt", "spentGrants"), ("expiresAt", "spentExpiries")):
        if done.get(name):
            claim.setdefault(bucket, []).append(done[name])
    claim.pop("pushPending", None)
    claim.update(cycle=stamp.strftime("%Y%m%d"), cycleDueAt=stamp.isoformat(),
                 cycleSince=(stamp - timedelta(days=2)).isoformat(), cycleStartedAt=_now().isoformat(),
                 lastGrantAt=state.last_grant_at or done.get("lastGrantAt") or "")


# --- notices ---------------------------------------------------------------------------
#
# A notice is one line for a person: a credit can be claimed tomorrow, a credit
# was claimed, a claim failed and needs someone. It goes to the magent widget
# (needs-you.ps1) and to the AI proxy's alert emails (POST /api/admin/notice).
# Each is recorded under ``_notices`` in console_claims.json by account and
# event, with what each channel did, so no run sends one a second time; a
# channel that could not take it is tried again by later runs for three days.
# A line holds an email, amounts, dates and a key's 8-hex fingerprint: never a
# key, a session or an admin key.

NOTICES_KEY = "_notices"
NOTICE_SCRIPT_ENV = "ASWAP_NOTICE_SCRIPT"
NOTICE_NAME_ENV = "ASWAP_NOTICE_NAME"
DEFAULT_NOTICE_NAME = "openrouterfree-misc"
_PROXY_NOTICE = "/api/admin/notice"
_NOTICE_RETRY_S = 3 * 86400.0
_NOTICE_KEEP_S = 120 * 86400.0
_NOTICE_QUIET_S = 86400.0  # the same failure, fixed and back within a day, is not sent again
_REMIND_AHEAD = timedelta(hours=24)
_PLAN_CREDIT_USD = {"Ultra": "200"}  # Team's credit depends on the seats: only the Billing read knows it
_WIDGET_REASON = {"reminder": "Credit claimable tomorrow", "success": "Credit claimed",
                  "warning": "Credit key needs a look", "failure": "Credit claim failed"}
_SIGNED_OUT = "signed-out accounts"  # the one account-less notice: every account a sign-in keeps from its credit


def _usd(value: object) -> str:
    """``$200`` or ``$133.23``; ``unknown`` rather than a guess."""
    try:
        amount = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "unknown"
    return f"${amount:.0f}" if amount == int(amount) else f"${amount:.2f}"


def _note(key: str, kind: str, line: str, need: int = 1) -> dict:
    return {"key": key, "kind": kind, "line": _safe_text(line, 300), "need": need}


def _remind_note(email: str, when_iso: str | None, amount: str, *, renewal: bool) -> list[dict]:
    """The one reminder of a credit that can be claimed within a day."""
    when = _ts(when_iso)
    now = _now()
    if when is None or not now < when <= now + _REMIND_AHEAD:
        return []
    day = "tomorrow" if when.date() != now.date() else "today"
    what = "next credit" if renewal else "credit"
    about = f"about {amount}" if amount != "unknown" else "amount unknown"
    return [_note(f"remind:{when.strftime('%Y%m%dT%H%M')}", "reminder",
                  f"{email} {what} claimable {day} at {when.strftime('%H:%MZ')}, {about}")]


def _plan_credit(key: str, org: str, state: CreditLink) -> str:
    """What the plan's credit is worth: what Billing says, else the plan's fixed amount, else unknown."""
    if state.monthly_credit_usd:
        return _usd(state.monthly_credit_usd)
    try:
        mine = [o for o in bs.fetch_organizations(key) if o.get("uuid") == org]
    except bs.BillingSessionError:
        return "unknown"
    return _usd(_PLAN_CREDIT_USD.get(plan_name(mine[0] if mine else None) or ""))


def _claimed_notes(email: str, claim: dict, push: bool) -> list[dict]:
    """The notice of a credit whose key exists: live on prod, or why it is not there yet."""
    fp8 = claim.get("keySha8")
    if not (fp8 and claim.get("expiresAt")):
        return []
    head = f"{email} claimed {_usd(claim.get('grantUsd'))}, key"
    until = f"expires {_utc(claim.get('expiresAt'))[:10]}"
    if _claim_pushed(claim):
        if claim.get("prodUsable") is False:
            why = claim.get("prodWhy") or "no reason given"
            return [_note(f"claimed:{fp8}", "warning", f"{head} stored on prod ({fp8}) but not usable: {why}; {until}")]
        live = "live on prod" if claim.get("prodUsable") else "on prod"
        return [_note(f"claimed:{fp8}", "success", f"{head} {live} ({fp8}), {until}")]
    if not push:
        return [_note(f"saved:{fp8}", "success", f"{head} saved ({fp8}), not sent to prod (no --push-proxy), {until}")]
    why = claim.get("pushPending") or "not sent yet"
    return [_note(f"waiting:{fp8}", "warning", f"{head} saved ({fp8}), waiting for prod: {why}; {until}")]


def _needed(text: str, num: str) -> str:
    """What a person has to do about a failure, when the failure does not already say."""
    if "aswap login" in text or "aswap console" in text or "check it" in text or "check the" in text:
        return ""
    if "no linkable org" in text:
        return f"no Console org: run aswap login {num} -c, then the next run links it"
    if "sign-in stopped" in text:
        return f"sign in to the Console by hand: aswap login {num} -c"
    return f"run aswap console claim-due {num} (a dry run) and read what it says"


def _fail_note(email: str, num: str, text: str, need: int) -> dict:
    reason = _safe_text(text, 200)
    todo = _needed(text, num)
    line = f"{email} (#{num}) credit claim failed: {reason}" + (f". Needed: {todo}" if todo else "")
    return _note("fail:" + hashlib.sha256(reason.encode()).hexdigest()[:8], "failure", line, need)


def _widget_supported() -> bool:
    return os.name == "nt"


def send_widget_notice(kind: str, reason: str, details: str) -> str:
    """One alert in the magent widget: ``"sent"`` (``"sent <id>"`` when the widget names the
    item it filed), ``"pending"`` (try again) or ``"off"`` (no widget here).

    ``attention`` for a reminder or a claim, ``blocker`` for a failure that
    needs a person. Never ``-Force`` or ``-Blink``. The texts are passed as
    arguments of ``-File``, which PowerShell takes as they are (``$200``
    stays ``$200``).
    """
    status, out = _widget_run("-Kind", "blocker" if kind == "failure" else "attention",
                              "-Reason", reason, "-Details", details)
    filed = _WIDGET_FILED.search(out) if status == "sent" else None
    return f"sent {filed.group(1)}" if filed else status


def resolve_widget_notice(item_id: str) -> str:
    """Clear ONE item in the magent widget (``needs-you.ps1 -Name <name> -Resolve -Id <id>``):
    ``"sent"``, ``"pending"`` (it did not take it) or ``"off"`` (no widget here).

    Always by id: without one the script clears everything the session has
    open, other accounts' notices and other tools' blockers included.
    """
    if not _WIDGET_ID.fullmatch(item_id or ""):
        return "pending"
    return _widget_run("-Resolve", "-Id", item_id)[0]


# "needs-you: blocker <id> recorded for ..." / "needs-you: blocker <id> for '<name>' already open, refreshed"
_WIDGET_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{4}")
_WIDGET_FILED = re.compile(rf"needs-you: (?:blocker|attention|review) ({_WIDGET_ID.pattern}) (?:recorded|for )")


def _widget_run(*args: str) -> tuple[str, str]:
    script = Path(os.environ.get(NOTICE_SCRIPT_ENV) or Path.home() / ".claude" / "scripts" / "needs-you.ps1")
    if not _widget_supported() or not script.is_file():
        return "off", ""
    cmd = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
           "-Name", os.environ.get(NOTICE_NAME_ENV) or DEFAULT_NOTICE_NAME, *args]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=45, stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError):
        return "pending", ""
    out = done.stdout if isinstance(getattr(done, "stdout", None), (bytes, str)) else ""
    out = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
    return ("sent" if done.returncode == 0 else "pending"), out


def send_mail_notice(subject: str, body: str, kind: str) -> str:
    """One alert email through the AI proxy: ``"sent"``, ``"pending"`` (try again) or ``"refused"``."""
    admin = _proxy_admin_key()
    if not admin:
        return "pending"
    headers = {"Authorization": f"Bearer {admin}", "x-api-key": admin,
               "Content-Type": "application/json",
               "Accept": "application/json", "User-Agent": "aswap-claim-due"}
    payload = json.dumps({"subject": subject[:150], "body": body[:4000], "kind": kind})
    try:
        status, _text = bs._http_get(_proxy_base() + _PROXY_NOTICE, headers, 30.0, payload)
    except (bs.BillingSessionError, endpoints.EndpointOverrideError):
        return "pending"
    if status == 200:
        return "sent"  # sent now, or the proxy had already sent this very subject
    return "refused" if status == 400 else "pending"


def _notice_record(notices: dict, email: str, note: dict) -> dict | None:
    """The record a note is delivered from, or ``None`` when it must not go out (yet, or again)."""
    name = f"{email}|{note['key']}"
    now = time.time()
    rec = notices.get(name)
    if rec is not None and rec.get("clearedAt"):
        if now - float(rec.get("ts") or 0) < _NOTICE_QUIET_S:
            rec.pop("clearedAt")  # the same trouble is back within a day: the mail is not sent again
            if rec.pop("resolved", None) is not None and rec.get("widget") == "sent":
                rec["widget"] = "again"  # but its badge was taken off the widget: put it back
                rec.pop("widgetId", None)  # under whatever id the widget gives it this time
        else:
            rec = None
    if rec is None:
        rec = notices[name] = {"at": bs._now_iso(), "ts": now, "kind": note["kind"], "line": note["line"], "seen": 0}
    if int(rec.get("seen") or 0) < note["need"]:
        rec["seen"] = int(rec.get("seen") or 0) + 1  # counted up to the run that sends it, no further
    return rec if rec["seen"] >= note["need"] else None


def _deliver(rec: dict, email: str, num: str) -> str:
    """Send what a notice still owes on each channel; returns what was done now ("" = nothing)."""
    owed = [c for c, final in (("widget", ("sent", "off")), ("mail", ("sent", "refused"))) if rec.get(c) not in final]
    if not owed:
        return ""
    if time.time() - float(rec.get("ts") or 0) > _NOTICE_RETRY_S:
        if rec.get("gaveUp"):
            return ""
        rec["gaveUp"] = True
        return f"given up after three days: {', '.join(owed)} never took it"
    did = []
    if rec.get("widget") not in ("sent", "off"):
        # "again": the same failure back within a day of being resolved; the retry window is its first day.
        answer = send_widget_notice(rec["kind"], f"{_WIDGET_REASON[rec['kind']]}: {_credit_user(email)}",
                                    rec["line"])
        rec["widget"], _, item = str(answer).partition(" ")
        if item:
            rec["widgetId"] = item  # what a later -Resolve names
        did.append(f"widget {rec['widget']}")
    if rec.get("mail") not in ("sent", "refused"):
        body = f"{rec['line']}\n\nAccount #{num}. Sent by aswap console claim-due."
        rec["mail"] = send_mail_notice(rec["line"], body, rec["kind"])
        did.append(f"mail {rec['mail']}")
    return ", ".join(did)


def _claim_notices(sw, claims: dict, args, num: str, email: str, notes: list[dict], *, clean: bool,
                   signed_out: bool = False) -> None:
    """Record and send one account's notices of this run.

    A signed-out run is over with the account's old sign-in failures (the
    shared notice speaks for them now) and says nothing about its others.
    """
    if getattr(args, "no_notify", False):
        return
    if not args.yes:
        known = claims.get(NOTICES_KEY) or {}
        for note in notes:
            if note["need"] == 1 and f"{email}|{note['key']}" not in known:
                print(dimmed(f"     notice (dry run, not sent): {note['line']}"))
        return
    notices = claims.setdefault(NOTICES_KEY, {})
    before = json.dumps(notices, sort_keys=True)
    now = time.time()
    live = {f"{email}|{note['key']}" for note in notes}
    mine = [n for n in notices if n.startswith(f"{email}|fail:") and n not in live
            and (not signed_out or "claude.ai session" in str(notices[n].get("line")))]
    for name in mine if clean else ():
        rec = notices[name]
        if "widget" not in rec and "mail" not in rec:
            # Counted but never told: a clean run starts "runs in a row" over, so a proxy that
            # fails three times, works, and fails three times is never told. (Only a clean run:
            # a failure whose words change from run to run is still one that goes on.)
            del notices[name]
        elif not rec.get("clearedAt"):
            rec["clearedAt"] = bs._now_iso()
    for name in mine if clean else ():
        if name in notices:
            _resolve_blocker(notices[name], notices)
    # Old records go, but never one whose notice this run still names: it would be sent again.
    for name in [n for n, r in notices.items() if n.startswith(f"{email}|") and n not in live
                 and now - float(r.get("ts") or 0) > _NOTICE_KEEP_S]:
        del notices[name]
    for note in notes:
        rec = _notice_record(notices, email, note)
        did = _deliver(rec, email, num) if rec is not None else ""
        if did:
            print(dimmed(f"     notice: {rec['line']} ({did})"))
    if json.dumps(notices, sort_keys=True) != before:
        _claims_save(sw.backup_dir, claims)


def _resolve_blocker(rec: dict, notices: dict) -> None:
    """Take a failure's own "Credit claim failed" badge off the widget, now that it is over.

    Once, by the id the widget gave when it was filed, and noted on the
    record (``resolved``) whatever the widget answered. A badge with no
    known id is left: clearing by session name would take other notices
    with it. The widget keeps one item per reason, so two failures can
    share an id (two reasons of one account, two accounts with the same
    user name): the item goes only when every one of them is over.
    """
    if "resolved" in rec or rec.get("widget") not in ("sent", "again"):
        return
    item = rec.get("widgetId")
    if not item:
        rec["resolved"] = "no id"
        return
    shared = [r for r in notices.values() if isinstance(r, dict) and r.get("widgetId") == item
              and r.get("widget") in ("sent", "again") and "resolved" not in r]
    if any(not r.get("clearedAt") for r in shared):
        return
    answer = resolve_widget_notice(item)
    for other in shared:
        other["resolved"] = answer
    print(dimmed(f"     notice: the failure is over, widget blocker {item} resolve {answer}"))


def _claim_finish(sw, num: str, email: str, claims: dict, args, ctx: dict) -> str:
    """The steps after the link: the key, then the proxy. Saves what was done as it goes."""
    claim = claims[email]
    if not args.dpapi:
        return "no key made (pass --dpapi)"
    try:
        ready, text = _claim_key(sw, num, email, claim, args, ctx)
        if ready and args.push_proxy:
            try:
                text += "; " + _claim_push(email, claim)[1]
            except ClaimRetry as e:
                raise ClaimRetry(f"{text}; {e}") from None  # the line still says what was made
    finally:
        _claims_save(sw.backup_dir, claims)
    ctx["notes"] += _claimed_notes(email, claim, args.push_proxy)
    return text


def _claim_linked(sw, num: str, email: str, state: CreditLink, args, claims: dict, ctx: dict) -> str:
    """An account whose credit is linked: nothing, the rest of its claim, or its monthly renewal."""
    claim = claims.get(email)
    ours = claim is not None and state.console_org_id in (claim.get("consoleOrgId"), claim.get("intendedOrgId"))
    if claim is not None and not ours:
        raise ConsoleError(
            f"the credit is linked to {state.console_org_name} ({state.console_org_id}), not the org "
            f"this run meant to link ({claim.get('consoleOrgId') or claim.get('intendedOrgId')}): "
            "a link is permanent, check it by hand"
        )
    held = bool(state.grants_held_reason)
    if not held:
        ctx["notes"] += _remind_note(email, state.next_grant_at, _usd(state.monthly_credit_usd), renewal=True)
    if claim is None:
        # Linked before claim-due existed: followed from here on, so its next monthly credit gets
        # a key and reaches the proxy with no hands. Its present key is not this command's.
        if args.yes and args.dpapi:
            claims[email] = {"number": num, "adopted": True, "consoleOrgId": state.console_org_id,
                             "consoleOrgName": state.console_org_name, "linkedAt": state.linked_at,
                             "monthlyCreditUsd": state.monthly_credit_usd,
                             "lastGrantAt": state.last_grant_at or "", "adoptedAt": _now().isoformat(),
                             # A date already passed belongs to the credit its present key serves.
                             "nextGrantAt": state.next_grant_at
                             if (_ts(state.next_grant_at) or _now()) > _now() else None}
            _claims_save(sw.backup_dir, claims)
        return f"skipped: already {_credit_text(state, None)}"
    fresh = {}
    if not claim.get("consoleOrgId"):
        # Linked by a run here that stopped before it could note the result.
        fresh.update(consoleOrgId=state.console_org_id, consoleOrgName=state.console_org_name,
                     linkedAt=state.linked_at, monthlyCreditUsd=state.monthly_credit_usd)
    # The dates a renewal is read from are only moved on by a run that looked for one: a run
    # with no --dpapi, or while the credit is held, must not use up the sign of a new credit.
    looked = bool(args.dpapi) and not held
    renewed = _new_grant(claim, state) if looked else None
    if renewed is not None:
        if not args.yes:
            return (f"linked to {state.console_org_name}; new credit granted {_utc(renewed.isoformat())}: would "
                    "make its key" + (" and push it to the proxy" if args.push_proxy else ""))
        _start_cycle(claim, state, renewed)
    elif looked and state.last_grant_at and claim.get("keySha8") and (
            "lastGrantAt" not in claim or (_ts(state.last_grant_at) or _now()) > (_ts(claim["lastGrantAt"]) or _now())):
        fresh["lastGrantAt"] = state.last_grant_at  # the grant the present key is for
    # Only a date still ahead is noted: one already passed is the sign being waited for, or
    # belongs to the credit the present key serves.
    if (looked and claim.get("nextGrantAt") != state.next_grant_at
            and (_ts(state.next_grant_at) or _now()) > _now()):
        fresh["nextGrantAt"] = state.next_grant_at
    if args.yes and (fresh or renewed is not None):
        claim.update(fresh)
        _claims_save(sw.backup_dir, claims)
    if not args.dpapi or _cycle_done(claim, args.push_proxy):
        ctx["notes"] += _claimed_notes(email, claim, args.push_proxy)
        return f"skipped: already {_credit_text(state, None)}"
    name = _cycle_names(email, claim)[0]
    if not args.yes:
        return (f"linked to {state.console_org_name} by an earlier run; would finish: key {name}"
                + (" and the proxy push" if args.push_proxy else ""))
    return f"linked to {state.console_org_name} earlier; " + _claim_finish(sw, num, email, claims, args, ctx)


class _SignedOut(ConsoleError):
    """claude.ai cannot be read for this account: a sign-in is missing, no claim was refused."""


def _signed_out_due(sw, num: str, claim: dict | None, push: bool) -> tuple[bool, str]:
    """Whether a signed-out account has a credit to claim within a day, and why (local data only).

    12 widget items were filed in one evening (2026-12-21) for accounts that
    had no plan, or whose credit was already claimed and weeks from its next.
    A claim this command began and has not finished comes first: its credit
    is live now, whatever the next date says, and outlives a cancelled plan.
    """
    if claim and not _cycle_done(claim, push):
        began = _ts(claim.get("cycleDueAt") or claim.get("linkedAt") or claim.get("linkStartedAt"))
        ends = _ts(claim.get("expiresAt")) or (began and began + timedelta(days=31))
        if ends is None or ends > _now():
            return True, "claimed, but its key is not made or not in the proxy yet"
    lapsed = getattr(sw, "lapsed_slots", None)
    if callable(lapsed) and str(num) in lapsed():
        return False, "no paid plan"
    when = _ts((claim or {}).get("nextGrantAt"))
    if when is None:
        return True, "credit date unknown"
    text = f"next credit {when.strftime('%Y-%m-%d %H:%MZ')}"
    return when <= _now() + _REMIND_AHEAD, text


def _signed_out_notes(due: list[tuple[str, str, str]]) -> list[dict]:
    """The one notice for every signed-out account whose credit is due."""
    if not due:
        return []
    who = "; ".join(f"#{num} {email} ({why})" for num, email, why in due)
    key = hashlib.sha256(",".join(sorted(email for _n, email, _w in due)).encode()).hexdigest()[:8]
    logins = ", ".join(f"aswap login {num} --auto" for num, _e, _w in due)
    note = _note(f"fail:{key}", "failure", "")
    # Longer than one account's line on purpose: it is the only notice for all of them.
    note["line"] = _safe_text(f"{len(due)} account(s) need a sign-in to claim their credit: {who}. Run: {logins}", 1500)
    return [note]


def _claim_one(sw, num: str, email: str, org: str, args, claims: dict, ctx: dict) -> str:
    """One account of ``claim-due``; returns its summary (raises on a failure)."""
    # With --yes the run checks a signed-out account's local dates: its credit must not go unclaimed unseen.
    key = _claude_session(sw, email, org)
    if not key or not org:
        if args.yes:
            raise _SignedOut(f"no claude.ai session (aswap login {num} --auto)")
        return f"skipped: no claude.ai session (aswap login {num} --auto)"
    try:
        state = fetch_credit_link(key, org, candidates=True)
    except bs.SessionExpired:
        if args.yes:
            raise _SignedOut(f"claude.ai session expired (aswap login {num} --auto)") from None
        return f"skipped: claude.ai session expired (aswap login {num} --auto)"
    if state.status == "linked":
        return _claim_linked(sw, num, email, state, args, claims, ctx)
    if state.status != "eligible":
        if state.reason == "tenure_pending":
            when = _ts(state.eligible_from)
            if when is not None and _now() < when <= _now() + _REMIND_AHEAD:
                ctx["notes"] += _remind_note(email, state.eligible_from, _plan_credit(key, org, state), renewal=False)
        return f"skipped: {_credit_text(state, None)}"
    store = session_store(sw.backup_dir)
    has_console = bs.session_usable(store.get(_identity(email)))
    plan = f"create key orf-{_credit_user(email)} (dpapi)" if args.dpapi else "no key (no --dpapi)"
    if args.push_proxy:
        plan += ", push it to the proxy"
    if not args.yes:
        if not has_console:
            return f"ELIGIBLE: would sign in to the Console, link its own org (--org auto), {plan}"
        ckey, corgs = _console_orgs(sw.backup_dir, email, auto_login=False)
        if ckey is not None and not api_orgs(corgs):
            return (f"ELIGIBLE: would create its Individual Console org (none yet), link it, {plan}")
        pick = _pick_link_org(sw, email, state, "auto", auto_login=False)
        return f"ELIGIBLE: would link {pick['name']} ({pick['id']}), {plan}"
    if not has_console:
        if ctx["no_login"]:
            raise ConsoleError("eligible, but Console sign-ins are stopped for this run")
        if ctx["logins"]:
            time.sleep(LOGIN_PACE_S)
        ctx["logins"] += 1
    ckey, corgs = _console_orgs(sw.backup_dir, email, auto_login=not ctx["no_login"],
                                chrome=args.chrome, out=ctx["out"])
    if ckey is not None and not api_orgs(_require_org_list(corgs)):
        # No API org yet (the Console onboarding was never done): claude.ai has
        # nothing to link the credit to, so make the Individual org first.
        # (claim-due --yes already holds _claim_lock.)
        ctx["out"](dimmed("     no Console API org; creating its Individual org"))
        create_org(sw.backup_dir, email, ckey, chrome=args.chrome)
        new_ids = {o["uuid"] for o in _wait_for_api_org(ckey)}
        for _ in range(15):  # claude.ai can list the new org a little after the Console
            state = fetch_credit_link(key, org, candidates=True)
            if any(c.get("id") in new_ids for c in state.candidates):
                break
            time.sleep(2)
    pick = _pick_link_org(sw, email, state, "auto", auto_login=not ctx["no_login"],
                          chrome=args.chrome, out=ctx["out"])
    # Noted before the link is sent: if this run dies mid-link, the next one knows the link is ours.
    claims[email] = {"number": num, "intendedOrgId": pick["id"], "linkStartedAt": bs._now_iso()}
    _claims_save(sw.backup_dir, claims)
    after = send_link(sw, num, email, org, key, state, pick, chrome=args.chrome, out=ctx["out"])
    claims[email].update(consoleOrgId=after.console_org_id, consoleOrgName=after.console_org_name,
                         linkedAt=after.linked_at, monthlyCreditUsd=after.monthly_credit_usd,
                         nextGrantAt=after.next_grant_at)
    _claims_save(sw.backup_dir, claims)
    return f"LINKED to {after.console_org_name}; " + _claim_finish(sw, num, email, claims, args, ctx)


def _claim_due(sw, args) -> None:
    """Link every plan whose credit is linkable now, make each credit's key, hand it to the proxy."""
    if args.dpapi and not _dpapi_supported():
        raise ConsoleError("DPAPI encryption is only available on Windows")
    if args.push_proxy:
        _proxy_base()  # a bad override stops the run here, not after a key was made
    if not args.yes:
        print(dimmed("  dry run: nothing is linked, created or sent; add --yes to do it"))
        failed = _claim_run(sw, args)
    else:
        with _claim_lock(sw.backup_dir):
            failed = _claim_run(sw, args)
    if failed:
        sys.exit(1)


# How many runs in a row must fail the same way before a person is told: at once when
# it needs one, later for what a later run usually gets past by itself.
_NEED_NOW, _NEED_ODD, _NEED_RETRY = 1, 3, 6


def _claim_run(sw, args) -> int:
    claims = _claims_load(sw.backup_dir)
    ctx = {"no_login": args.no_login, "logins": 0, "out": print, "notes": []}
    failed = 0
    signed_out: list[tuple[str, str, str]] = []
    for num, email, org in _accounts(sw, args.accounts):
        if _excluded(num):
            print(f"  #{num} {email}: skipped: never touched by batch operations")
            continue
        ctx["notes"] = []
        trouble: tuple[str, int] | None = None
        out = False
        try:
            text = _claim_one(sw, num, email, org, args, claims, ctx)
        except ClaimRetry as e:
            trouble = (str(e), _NEED_RETRY)
            text = f"waiting: {e}"
        except _SignedOut as e:
            is_due, why = _signed_out_due(sw, num, claims.get(email), args.push_proxy)
            out = True
            text = f"{'FAILED' if is_due else 'skipped'}: {e}; {why}"
            if is_due:
                failed += 1
                signed_out.append((num, email, why))
        except bs.LoginWall as e:
            if e.kind in bs.WALL_STOPS_RUN:
                ctx["no_login"] = True  # about this machine, not the account
            failed += 1
            text = f"FAILED: Console sign-in stopped ({e.kind}): {e}"
            trouble = (text[8:], _NEED_NOW)
        except (bs.BillingSessionError, FileNotFoundError) as e:
            failed += 1
            text = "FAILED: " + (str(e) if not isinstance(e, FileNotFoundError) else f"not found: {e}")
            trouble = (text[8:], _NEED_NOW if isinstance(e, (ConsoleError, FileNotFoundError)) else _NEED_ODD)
        except Exception as e:  # noqa: BLE001 - one account's surprise must not cost the others their claim
            failed += 1
            text = f"FAILED: unexpected {type(e).__name__} (run with --debug on this account to see it)"
            trouble = (f"unexpected {type(e).__name__}", _NEED_ODD)
            if getattr(args, "debug", False):
                raise
        line = f"  #{num} {email}: {text}"
        if text.startswith("FAILED"):
            error(line)
        elif text.startswith("skipped"):
            print(dimmed(line))
        else:
            print(accent(line))
        notes = list(ctx["notes"])
        if trouble is not None:
            notes.append(_fail_note(email, num, *trouble))
        try:
            _claim_notices(sw, claims, args, num, email, notes, clean=trouble is None, signed_out=out)
        except Exception as e:  # noqa: BLE001 - a notice that cannot go out never costs a claim
            warning(f"     notice not sent ({type(e).__name__})")
        sys.stdout.flush()
    if not args.accounts:  # a run on named accounts does not know about the others
        try:
            _claim_notices(sw, claims, args, ", #".join(n for n, _e, _w in signed_out), _SIGNED_OUT,
                           _signed_out_notes(signed_out), clean=True)
        except Exception as e:  # noqa: BLE001 - a notice that cannot go out never costs a claim
            warning(f"     notice not sent ({type(e).__name__})")
    return failed


def _login(sw, args) -> None:
    num, email, _org = sw.resolve_account(args.account)
    if not args.auto:
        raise ConsoleError("the Console sign-in is hands-free only: aswap login N -c")
    if not inbox.load_sources(sw.backup_dir):
        raise ConsoleError("no login mailbox is connected (aswap inbox add ...)")
    print(f"Account-{num}: {accent(email)}")
    key = login(sw.backup_dir, email, chrome=args.chrome, timeout_s=args.timeout)
    found = api_orgs(fetch_console_orgs(key))
    note = ", ".join(o.get("name") or o["uuid"] for o in found) or "no console org / onboarding not done"
    print(accent(f"  Console session stored ({note})"))


def _migrate_dpapi(_sw, _args) -> None:
    results = dpapi_migrate_old_files()
    if not results:
        print("No DPAPI key files found.")
        return
    for name, status in results:
        print(f"  {name}: {status}")
    migrated = sum(1 for _, s in results if s == "migrated")
    if migrated:
        print(f"\n{migrated} file(s) re-encrypted to hex format.")


def _extract_keys(sw, args) -> None:
    """Read every account's credit and keys, flag expiring credit, create
    missing keys, and write them to ``--dir`` or DPAPI without printing."""
    use_dpapi = getattr(args, "dpapi", False)
    out_dir = Path(args.dir) if args.dir else None
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
    can_create = out_dir is not None or use_dpapi
    prefix = args.prefix
    rows = []
    named = bool(args.accounts)
    walls: list[str] = []
    no_login = args.no_login
    created = 0
    skipped = 0
    for num, email, org in _accounts(sw, args.accounts):
        has_console = session_store(sw.backup_dir).get(_identity(email)) is not None
        acct = _read_account(sw, num, email, org, console=False, auto_login=False)
        read_console = named or has_console or (acct.credit is not None and acct.credit.status == "linked")
        if read_console:
            acct = _read_account(sw, num, email, org, console=True,
                                 auto_login=not no_login, chrome=args.chrome,
                                 out=(lambda m: None) if args.json else print, walls=walls)
            if not no_login and bs.WALL_STOPS_RUN.intersection(walls):
                no_login = True
                if not args.json:
                    error("  Console sign-ins stopped for this run (a human check appeared)")
        rows.append(acct)
        if not args.json:
            _print_account(acct)
        if acct.console != "ok":
            continue
        for c_org in acct.orgs:
            live_grants = [g for g in c_org.grants if g.remaining_usd > 0]
            if not live_grants:
                continue
            active_keys = [k for k in c_org.keys if k.status == "active"]
            if active_keys and not args.force:
                if not args.json:
                    for k in active_keys:
                        print(dimmed(f"       -> already has key {k.name} …{k.last4 or '????'}"))
                skipped += 1
                continue
            if not can_create:
                if not args.json:
                    print(accent(f"       -> needs a key (has ${c_org.balance_usd:.2f} credit); "
                                 "pass --dir or --dpapi to create"))
                continue
            name = f"{prefix}{email.split('@')[0]}"
            if use_dpapi:
                dpapi_name = f"anthropic-credit-{email.split('@')[0]}"
                dpapi_dest = _DPAPI_DIR / f"{dpapi_name}.dpapi"
                if dpapi_dest.exists():
                    if not args.json:
                        print(dimmed(f"       -> {dpapi_dest} exists; skipping"))
                    skipped += 1
                    continue
            else:
                out_file = out_dir / f"{name}.key"
                if out_file.exists():
                    if not args.json:
                        print(dimmed(f"       -> {out_file} exists; skipping"))
                    skipped += 1
                    continue
            if not args.json:
                print(accent(f"       -> creating key {name} in {c_org.name} ..."))
            ckey, orgs = _session_for(sw, email, args)
            others = {o["uuid"] for o in api_orgs(orgs)} - {c_org.uuid}
            if use_dpapi:
                made = create_key(sw.backup_dir, email, ckey, c_org.uuid, name,
                                  other_orgs=others, chrome=args.chrome)
                raw = made.pop("raw_key")
                try:
                    saved = dpapi_encrypt_key(raw, dpapi_name)
                except BaseException:
                    error(f"Error: key {made.get('id')} was created but DPAPI encrypt failed; "
                          f"delete it: aswap console revoke-key {num} {made.get('id')} --yes")
                    raise
                sha = key_fingerprint(raw)
                if not args.json:
                    print(accent(f"       -> key …{raw[-4:]}  sha8 {sha}  -> dpapi {saved}"))
            else:
                fd = reserve_key_file(out_file)
                try:
                    made = create_key(sw.backup_dir, email, ckey, c_org.uuid, name,
                                      other_orgs=others, chrome=args.chrome)
                except BaseException:
                    os.close(fd)
                    out_file.unlink(missing_ok=True)
                    raise
                raw = made.pop("raw_key")
                try:
                    fill_key_file(fd, raw)
                except BaseException:
                    error(f"Error: key {made.get('id')} was created but {out_file} could not be written; "
                          f"delete it: aswap console revoke-key {num} {made.get('id')} --yes")
                    raise
                sha = key_fingerprint(raw)
                if not args.json:
                    print(accent(f"       -> key …{raw[-4:]}  sha8 {sha}  -> {out_file}"))
            created += 1
    if args.json:
        print(json.dumps({"accounts": [r.to_dict() for r in rows]}, indent=2))
    else:
        print()
        # Summary: expiring credit
        expiring = []
        for a in rows:
            for c_org in a.orgs:
                for g in c_org.grants:
                    w = expiry_warning(g)
                    if w:
                        expiring.append((a.number, a.email, c_org.name, g.remaining_usd, w))
        if expiring:
            error("Credit expiry alerts:")
            for num, email, org_name, usd, w in expiring:
                error(f"  {num} {email}  {org_name}: ${usd:.2f}  {w}")
        print(f"Keys created: {created}, skipped (key exists): {skipped}")


def console_command(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="aswap console",
        description="API credits and keys from claude.ai and the Claude Console, per account.",
    )
    parser.add_argument("--debug", action="store_true")
    sub = parser.add_subparsers(dest="action")
    p = sub.add_parser("status", help="plan credit, Console credit grants, offers, payment and keys")
    p.add_argument("accounts", nargs="*", metavar="NUM|EMAIL", help="default: every account")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-login", action="store_true",
                   help="never sign in to the Console; accounts without a session say so")
    p.add_argument("--chrome", metavar="PATH")
    p = sub.add_parser("login", help="(removed) use: aswap login <NUM> -c")
    p.add_argument("account", nargs="?", metavar="NUM|EMAIL")
    p.add_argument("--auto", action="store_true")
    p.add_argument("--chrome", metavar="PATH")
    p.add_argument("--timeout", type=float, default=LOGIN_TIMEOUT_S)
    p = sub.add_parser("credit", help="focused credit dashboard: balance, expiry warnings, keys")
    p.add_argument("accounts", nargs="*", metavar="NUM|EMAIL", help="default: every account")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-login", action="store_true")
    p.add_argument("--chrome", metavar="PATH")
    p = sub.add_parser("create-key", help="create an API key; it goes to --out or --dpapi")
    p.add_argument("account", metavar="NUM|EMAIL")
    p.add_argument("--name", required=True)
    grp = p.add_mutually_exclusive_group(required=True)
    grp.add_argument("--out", metavar="FILE", help="new file for the key (user-only access)")
    grp.add_argument("--dpapi", metavar="NAME",
                     help="encrypt with DPAPI to C:\\devino-creds\\secrets\\NAME.dpapi")
    p.add_argument("--org", metavar="UUID", help="Console org (default: the credit-linked or only one)")
    p.add_argument("--no-login", action="store_true")
    p.add_argument("--chrome", metavar="PATH")
    p = sub.add_parser("create-org", help="create the account's Individual API org (the Console "
                       "onboarding), so the plan's credit has an org to link to")
    p.add_argument("account", metavar="NUM|EMAIL")
    p.add_argument("--yes", action="store_true", help="create it (without: say what would be done)")
    p.add_argument("--no-login", action="store_true")
    p.add_argument("--chrome", metavar="PATH")
    p = sub.add_parser("revoke-key", help="delete an API key (by id or name)")
    p.add_argument("account", metavar="NUM|EMAIL")
    p.add_argument("key", metavar="KEY_ID|NAME")
    p.add_argument("--org", metavar="UUID")
    p.add_argument("--yes", action="store_true", help="delete it (without: say what would be deleted)")
    p.add_argument("--no-login", action="store_true")
    p.add_argument("--chrome", metavar="PATH")
    p = sub.add_parser("link-credit", help="link the plan's monthly API credit to a Console org (permanent)")
    p.add_argument("account", metavar="NUM|EMAIL")
    p.add_argument("--org", metavar="CONSOLE_ORG_ID|auto",
                   help="the Console org to link; auto = the one linkable org of this email's own Console login")
    p.add_argument("--yes", action="store_true", help="send it (without: show the request only)")
    p.add_argument("--page-check", action="store_true",
                   help="open Settings > Billing in aswap's browser and print its API credits section; presses nothing")
    p.add_argument("--no-login", action="store_true", help="--org auto: never sign in to the Console")
    p.add_argument("--chrome", metavar="PATH")
    p = sub.add_parser("claim-due",
                       help="link every credit that is linkable now, make each credit's key (the first and every "
                            "monthly renewal), hand it to the proxy, send the notices (hourly-safe)")
    p.add_argument("accounts", nargs="*", metavar="NUM|EMAIL", help="default: every account")
    p.add_argument("--yes", action="store_true", help="do it (without: say what would be done)")
    p.add_argument("--dpapi", action="store_true",
                   help="create key orf-<user> and encrypt it to C:\\devino-creds\\secrets\\anthropic-credit-<user>.dpapi")
    p.add_argument("--push-proxy", action="store_true",
                   help="POST the new key to the AI proxy's paid-keys admin route (needs --dpapi; "
                        "admin key from ORF_ADMIN_KEY or PROD_ADMIN_API_KEY)")
    p.add_argument("--no-login", action="store_true", help="never sign in to the Console")
    p.add_argument("--no-notify", action="store_true",
                   help="send no notice (widget alert, proxy alert email) for reminders, claims and failures")
    p.add_argument("--chrome", metavar="PATH")
    sub.add_parser("migrate-dpapi",
                   help="re-encrypt old raw-ProtectedData DPAPI files to the hex format")
    p = sub.add_parser("extract-keys",
                        help="show credit and keys for every account; create missing keys into --dir or --dpapi")
    p.add_argument("accounts", nargs="*", metavar="NUM|EMAIL", help="default: every account")
    ekgrp = p.add_mutually_exclusive_group()
    ekgrp.add_argument("--dir", metavar="DIR",
                       help="directory for new key files (one per account, user-only access)")
    ekgrp.add_argument("--dpapi", action="store_true",
                       help="encrypt keys with DPAPI to C:\\devino-creds\\secrets\\<prefix><user>.dpapi")
    p.add_argument("--prefix", default="orf-", metavar="STR",
                   help="key name prefix (default: orf-)")
    p.add_argument("--force", action="store_true",
                   help="create a key even when the org already has active keys")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-login", action="store_true")
    p.add_argument("--chrome", metavar="PATH")
    args = parser.parse_args(argv)
    if args.action is None:
        parser.error("a subcommand is required: credit, status, create-key, revoke-key, link-credit, "
                     "extract-keys, claim-due, migrate-dpapi")
    if args.action == "claim-due" and args.push_proxy and not args.dpapi:
        parser.error("--push-proxy needs --dpapi (the key must be kept before it is sent)")
    if args.action == "login":
        error("Error: `aswap console login` is removed. Use: aswap login <NUM> -c")
        sys.exit(1)
    try:
        sw = _switcher(args.debug)
        {"status": _status, "credit": _credit_dashboard, "create-key": _create_key,
         "revoke-key": _revoke_key, "link-credit": _link_credit, "create-org": _create_org,
         "extract-keys": _extract_keys, "claim-due": _claim_due,
         "migrate-dpapi": _migrate_dpapi}[args.action](sw, args)
    except bs.LoginWall as e:
        error(f"Error: Console sign-in stopped ({e.kind}): {e}")
        sys.exit(1)
    except bs.SessionExpired as e:
        error(f"Error: {e}: aswap login N --auto -c (claude.ai + Console) or aswap login N --auto (claude.ai only)")
        sys.exit(1)
    except bs.BillingSessionError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except FileNotFoundError as e:
        error(f"Error: not found: {e}")
        sys.exit(1)
    except Exception as e:  # noqa: BLE001 - CLI boundary
        from claude_swap.exceptions import ClaudeSwitchError

        if isinstance(e, ClaudeSwitchError):
            error(f"Error: {e}")
            sys.exit(1)
        raise
