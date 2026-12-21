"""Solve FunCaptcha (Arkose) on claude.ai login pages via the upAPI captcha atom.

aswap's login browser is nodriver. When a FunCaptcha challenge appears,
this module connects Playwright to the same Chrome instance (via its CDP
endpoint), screenshots the challenge iframe, sends the image + instruction
to the upAPI ``captcha-solve.post`` atom (type=funcaptcha_vlm), and clicks
the VLM's answer with ``page.mouse.click()`` — which works across
cross-origin iframes (CDP's Input.dispatchMouseEvent does NOT).

The atom runs the VLM chain (Gemini or OpenRouter proxy) and returns
click coordinates or a button action. This module never copies the solver
logic: it is a pure atom client.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import pathlib
import struct
import time
import urllib.error
import urllib.request
from typing import Any

_log = logging.getLogger("aswap.captcha")

CAPTCHA_MARKERS = ("arkoselabs", "funcaptcha", "data-arkose")

_UPAPI_BASE = os.environ.get("UPAPI_API_BASE", "https://api.upapi.io")
_UPAPI_KEY = os.environ.get("UPAPI_API_KEY", "")

_EVIDENCE_DIR = pathlib.Path.home() / ".aswap" / "captcha-evidence"


def _save_evidence(
    tag: str,
    *,
    frame_png: bytes | None = None,
    atom_response: dict | None = None,
    page_png: bytes | None = None,
) -> pathlib.Path | None:
    """Save captcha evidence to ~/.aswap/captcha-evidence/<ts>/."""
    try:
        ts = time.strftime("%Y%m%dT%H%M%S")
        d = _EVIDENCE_DIR / ts
        d.mkdir(parents=True, exist_ok=True)
        if frame_png:
            (d / f"frame-{tag}.png").write_bytes(frame_png)
        if atom_response:
            (d / f"atom-{tag}.json").write_text(
                json.dumps(atom_response, indent=2), encoding="utf-8",
            )
        if page_png:
            (d / f"page-{tag}.png").write_bytes(page_png)
        return d
    except OSError:
        _log.debug("evidence save failed", exc_info=True)
        return None


_IFRAME_SELECTORS = [
    'iframe[src*="arkoselabs"]',
    'iframe[src*="funcaptcha"]',
    '#arkoselab-container iframe',
    '#fc-iframe-wrap iframe',
    'iframe[id*="arkose"]',
    'iframe[id*="fc-"]',
]

_INSTRUCTION_JS = """
(() => {
  const sels = [
    '#game-header .game-header__title',
    '.game-header .bold',
    '[data-theme="home.instructions"] .bold',
    '.instructions .bold',
    '#game_children_text h2',
    'h2',
  ];
  for (const sel of sels) {
    const el = document.querySelector(sel);
    if (el && el.textContent.trim().length > 3) return el.textContent.trim();
  }
  return '';
})()
"""


def _png_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) > 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        return w, h
    return 0, 0


def _call_atom(image_b64: str, instruction: str, w: int, h: int) -> dict:
    """Call captcha-solve.post via the upAPI public gateway.

    Same pattern as lead-gen's upapi.ts callUpapi(): POST to
    api.upapi.io/<slug> with x-api-key. The atom runs the VLM
    chain in upAPI _captcha.py — aswap never duplicates it.
    """
    if not _UPAPI_KEY:
        raise RuntimeError("UPAPI_API_KEY not set")
    url = f"{_UPAPI_BASE.rstrip('/')}/captcha-solve.post"
    payload = json.dumps({
        "type": "funcaptcha_vlm",
        "imageBase64": image_b64,
        "instruction": instruction,
        "imgWidth": w,
        "imgHeight": h,
    }).encode()
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": _UPAPI_KEY,
            "User-Agent": "aswap-captcha/1",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"captcha atom {e.code}: {body}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"captcha atom unreachable: {e.reason}") from None


async def solve_funcaptcha_on_nd_tab(
    nd_tab: Any,
    *,
    max_rounds: int = 18,
    out=print,
) -> bool:
    """Solve FunCaptcha on a nodriver tab by connecting Playwright for clicks.

    Playwright connects to the same Chrome via CDP as nodriver. Two CDP clients
    share the page, so this function does ONLY screenshots and mouse clicks —
    never navigation, evaluate(), or state changes that could race with
    nodriver's own polling loop. The caller (_WallWatch) pauses its poll while
    this runs, so the two clients are not interleaved in practice.

    Returns True if solved, False if the atom can't solve it.
    """
    from playwright.async_api import async_playwright

    # nodriver keeps the browser-level CDP URL on Browser.websocket_url;
    # Browser.connection can be None (12-21 crash: 'NoneType' has no attribute 'ws_url').
    browser = nd_tab.browser
    conn = getattr(browser, "connection", None)
    ws_url = getattr(browser, "websocket_url", None) or getattr(conn, "ws_url", None)
    if not ws_url:
        _log.warning("no CDP endpoint on nodriver browser")
        return False

    async with async_playwright() as pw:
        pw_browser = await pw.chromium.connect_over_cdp(ws_url)
        try:
            contexts = pw_browser.contexts
            if not contexts or not contexts[0].pages:
                _log.warning("no page found via CDP")
                return False
            pw_page = contexts[0].pages[-1]
            return await _solve_loop(pw_page, max_rounds=max_rounds, out=out)
        finally:
            await pw_browser.close()


async def _has_captcha(pw_page: Any) -> bool:
    html = (await pw_page.content()).lower()
    return any(m in html for m in CAPTCHA_MARKERS)


async def _find_iframe_element(pw_page: Any) -> Any | None:
    for sel in _IFRAME_SELECTORS:
        try:
            el = pw_page.locator(sel).first
            if await el.count() > 0 and await el.is_visible():
                return el
        except Exception:  # noqa: BLE001, S110 -- best-effort selector walk
            pass
    return None


async def _find_challenge_frame(pw_page: Any) -> Any | None:
    for frame in pw_page.frames:
        url = frame.url or ""
        if "fc/assets/ec-game" in url or "fc/gc" in url:
            return frame
    for frame in pw_page.frames:
        url = frame.url or ""
        if "arkoselabs" in url or "funcaptcha" in url:
            return frame
    return None


async def _extract_instruction(fc_frame: Any) -> str:
    try:
        return await fc_frame.evaluate(_INSTRUCTION_JS)
    except Exception:  # noqa: BLE001 -- frame may not be ready or navigating
        return ""


async def _solve_loop(
    pw_page: Any,
    *,
    max_rounds: int = 18,
    out=print,
) -> bool:
    rounds_solved = 0

    for attempt in range(1, max_rounds + 1):
        if not await _has_captcha(pw_page):
            out(f"  captcha cleared after {rounds_solved} round(s)")
            return True

        iframe_el = await _find_iframe_element(pw_page)
        fc_frame = await _find_challenge_frame(pw_page)

        instruction = ""
        if fc_frame:
            instruction = await _extract_instruction(fc_frame)

        if iframe_el:
            screenshot = await iframe_el.screenshot()
        else:
            screenshot = await pw_page.screenshot()

        img_b64 = base64.b64encode(screenshot).decode()
        w, h = _png_dimensions(screenshot)

        out(
            f"  captcha round {attempt}/{max_rounds}"
            f" instruction={instruction[:50]!r}"
        )

        _save_evidence(f"r{attempt}-before", frame_png=screenshot)

        try:
            result = await asyncio.to_thread(_call_atom, img_b64, instruction, w, h)
        except RuntimeError as e:
            _log.warning("captcha atom failed: %s", e)
            _save_evidence(f"r{attempt}-error", atom_response={"error": str(e)})
            await pw_page.wait_for_timeout(2000)
            continue

        _save_evidence(f"r{attempt}-response", atom_response=result)

        click_x = result.get("clickX")
        click_y = result.get("clickY")
        action = result.get("action")

        if action in ("submit", "right_arrow", "left_arrow"):
            clicked = await _click_button(pw_page, fc_frame, action)
            if clicked:
                out(f"  action={action}")
            elif click_x is not None and click_y is not None:
                off_x, off_y = await _get_iframe_offset(pw_page)
                await pw_page.mouse.click(
                    float(click_x) + off_x, float(click_y) + off_y,
                )
                out(f"  click=({click_x},{click_y})+offset")
            else:
                out(f"  action={action} but button not found")
                await pw_page.wait_for_timeout(2000)
                continue
        elif click_x is not None and click_y is not None:
            off_x, off_y = await _get_iframe_offset(pw_page)
            await pw_page.mouse.click(
                float(click_x) + off_x, float(click_y) + off_y,
            )
            out(f"  click=({click_x},{click_y})+offset")
        else:
            out("  no actionable response from VLM")
            await pw_page.wait_for_timeout(2000)
            continue

        await pw_page.wait_for_timeout(3000)

        if not await _has_captcha(pw_page):
            rounds_solved += 1
            page_shot = await pw_page.screenshot()
            ev = _save_evidence(f"r{attempt}-solved", page_png=page_shot)
            if ev:
                _log.info("captcha evidence saved to %s", ev)
            out(f"  captcha solved after {rounds_solved} round(s)")
            return True

        new_frame = await _find_challenge_frame(pw_page)
        if new_frame:
            new_instr = await _extract_instruction(new_frame)
            if new_instr and new_instr != instruction:
                rounds_solved += 1

        await pw_page.wait_for_timeout(1000)

    page_shot = await pw_page.screenshot()
    _save_evidence("unsolved", page_png=page_shot)
    out(f"  captcha not solved after {max_rounds} attempts")
    return False


async def _get_iframe_offset(pw_page: Any) -> tuple[float, float]:
    for sel in _IFRAME_SELECTORS:
        try:
            el = pw_page.locator(sel).first
            if await el.count() > 0 and await el.is_visible():
                box = await el.bounding_box()
                if box:
                    return box["x"], box["y"]
        except Exception:  # noqa: BLE001, S110
            pass
    return 0.0, 0.0


async def _click_button(pw_page: Any, fc_frame: Any | None, action: str) -> bool:
    target = fc_frame or pw_page
    selectors: dict[str, list[str]] = {
        "left_arrow": [
            "a.left-arrow",
            "a[aria-label*='previous' i]",
        ],
        "right_arrow": [
            "a.right-arrow",
            "a[aria-label*='next' i]",
        ],
        "submit": [
            "button:has-text('Submit')",
            "button.button-submit",
            "button:has-text('Verify')",
        ],
    }
    for sel in selectors.get(action, []):
        try:
            el = target.locator(sel).first
            if await el.count() > 0 and await el.is_visible():
                await el.click()
                return True
        except Exception:  # noqa: BLE001, S110
            pass
    return False
