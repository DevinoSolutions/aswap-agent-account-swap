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
archiving (deleting) one, and linking the credit, each on request.

Session keys and API keys are never printed or logged: a new key goes only
to the ``--out`` file (readable by the user alone), and the terminal shows
its last four characters and a short hash.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from claude_swap import billing_session as bs
from claude_swap import endpoints, inbox
from claude_swap.printer import accent, dimmed, error, muted, warning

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


async def _nd_create_key(root: Path, email: str, session_key: str, org_uuid: str, other_orgs: set[str],
                         name: str, chrome: str | None, timeout_s: float) -> dict:
    import base64
    import urllib.parse

    import nodriver
    from nodriver import cdp

    base = endpoints.console_base()
    profile = console_site().profile(root, email)
    profile.mkdir(parents=True, exist_ok=True)
    browser = await nodriver.start(
        user_data_dir=str(profile), browser_executable_path=str(bs.find_chrome(chrome)),
        browser_args=["--no-first-run", "--no-default-browser-check"],
    )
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
        await tab.get(base + "/settings/keys")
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
        await _nd_click(tab, "[role=dialog] button", "Continue with an API key", 15)
        await _nd_fill(tab, name_field, name)
        await _nd_click(tab, "[role=dialog] button[type=submit]", "Create key", 15)
        try:
            return await _await_created(tab, post, org_uuid, name, timeout_s)
        except (KeyRefused, KeyMayExist):
            raise
        except (bs.BillingSessionError, ValueError) as e:
            raise KeyMayExist(
                f"{e}; the key request was already sent, so a key named {name!r} may exist "
                f"without its secret: check aswap console status and delete it with "
                f"aswap console revoke-key"
            ) from e
    finally:
        await bs._nd_stop(browser)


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
        return "eligible, not linked: aswap console link-credit N --org ID"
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
        capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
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
        ["powershell", "-NoProfile", "-Command",
         "Add-Type -AssemblyName System.Security; "
         "$b = [System.Text.Encoding]::UTF8.GetBytes($input); "
         "$enc = [System.Security.Cryptography.ProtectedData]::"
         "Protect($b, $null, 'CurrentUser'); "
         f"[IO.File]::WriteAllBytes('{escaped_dest}', $enc)"],
        input=raw_key, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if done.returncode != 0 or not dest.exists():
        raise ConsoleError(f"DPAPI encrypt failed: {done.stderr.strip()}")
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


def _link_credit(sw, args) -> None:
    num, email, org = sw.resolve_account(args.account)
    key = _claude_session(sw, email, org)
    if not key or not org:
        raise ConsoleError(f"no claude.ai session for {email}: aswap login {num} --auto")
    try:
        state = fetch_credit_link(key, org, candidates=True)
    except bs.SessionExpired:
        raise ConsoleError(f"claude.ai session expired: aswap login {num} --auto") from None
    if state.status == "linked":
        raise ConsoleError(f"{email}'s credit is already linked to {state.console_org_name} (a link is permanent)")
    if state.status != "eligible":
        raise ConsoleError(f"{email} cannot link a credit: {_credit_text(state, None)}")
    pick = [c for c in state.candidates if c["id"] == args.org]
    if not pick:
        names = ", ".join(f"{c['id']} {c['name']}" + (f" ({c['reason']})" if c["reason"] else "")
                          for c in state.candidates) or "none"
        raise ConsoleError(f"{args.org} is not one of {email}'s linkable orgs: {names}")
    if pick[0]["reason"]:
        raise ConsoleError(f"{pick[0]['name']} cannot be linked: {pick[0]['reason']}")
    path, body = link_request(org, args.org, state.terms_version)
    print(f"  {num}: {email}  link the monthly API credit to {accent(pick[0]['name'] or args.org)} ({args.org})")
    print(dimmed("     PERMANENT: claude.ai never lets this plan link another org."))
    print(f"     POST {endpoints.claude_ai_base()}{path}")
    shown = bs.request_headers("<redacted>", posted=True)
    print("     headers: " + ", ".join(f"{k}: {v}" for k, v in shown.items()))
    print(f"     body: {json.dumps(body)}")
    if not args.yes:
        print(dimmed("     dry run: nothing sent; add --yes to link it"))
        return
    try:
        result = bs._request(path, key, post=body)
    except bs.SessionExpired:
        raise ConsoleError(f"claude.ai session expired: aswap login {num} --auto") from None
    except bs.BillingSessionError as e:
        raise ConsoleError(
            f"claude.ai refused the link ({e}); the Billing page adds a browser check "
            "(client_attestation): link it there if it keeps refusing"
        ) from None
    state = parse_credit_link(result.get("state") if isinstance(result, dict) else None)
    print(accent(f"     linked: {_credit_text(state, None)}"))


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
    p = sub.add_parser("revoke-key", help="delete an API key (by id or name)")
    p.add_argument("account", metavar="NUM|EMAIL")
    p.add_argument("key", metavar="KEY_ID|NAME")
    p.add_argument("--org", metavar="UUID")
    p.add_argument("--yes", action="store_true", help="delete it (without: say what would be deleted)")
    p.add_argument("--no-login", action="store_true")
    p.add_argument("--chrome", metavar="PATH")
    p = sub.add_parser("link-credit", help="link the plan's monthly API credit to a Console org (permanent)")
    p.add_argument("account", metavar="NUM|EMAIL")
    p.add_argument("--org", required=True, metavar="CONSOLE_ORG_ID")
    p.add_argument("--yes", action="store_true", help="send it (without: show the request only)")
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
        parser.error("a subcommand is required: credit, status, create-key, revoke-key, link-credit, extract-keys")
    if args.action == "login":
        error("Error: `aswap console login` is removed. Use: aswap login <NUM> -c")
        sys.exit(1)
    try:
        sw = _switcher(args.debug)
        {"status": _status, "credit": _credit_dashboard, "create-key": _create_key,
         "revoke-key": _revoke_key, "link-credit": _link_credit,
         "extract-keys": _extract_keys}[args.action](sw, args)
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
