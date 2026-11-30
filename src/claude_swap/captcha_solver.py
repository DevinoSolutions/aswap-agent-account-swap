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
import struct
import urllib.error
import urllib.request
from typing import Any

_log = logging.getLogger("aswap.captcha")

CAPTCHA_MARKERS = ("arkoselabs", "funcaptcha", "data-arkose")

_VLM_URL = os.environ.get(
    "CAPTCHA_VLM_URL",
    "https://proxyai.devino.ca/v1/chat/completions",
)
_VLM_KEY = os.environ.get("CAPTCHA_VLM_KEY", os.environ.get("PROXY_API_KEY", ""))
_VLM_MODEL = os.environ.get(
    "CAPTCHA_VLM_MODEL",
    "kilo/nvidia/nemotron-3.5-super-vl:free",
)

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


def _build_prompt(instruction: str, w: int, h: int) -> str:
    """Build the VLM prompt for a FunCaptcha challenge (mirrors _captcha.py)."""
    size = f"Image is {w}x{h}px. " if w > 0 and h > 0 else ""
    if instruction and "arrow" in instruction.lower():
        return (
            f'FunCaptcha ROTATION. Instruction: "{instruction}"\n'
            f"Compare shadow to target. Match → action=submit, "
            f"no match → action=right_arrow.\n"
            f'Return JSON: {{"action": "submit" or "right_arrow", '
            f'"reasoning": "brief"}}'
        )
    if instruction:
        return (
            f'FunCaptcha challenge. Instruction: "{instruction}"\n'
            f"{size}Click the CENTER of the correct image.\n"
            f'Return JSON: {{"click_x": <int>, "click_y": <int>, '
            f'"reasoning": "brief"}}'
        )
    return (
        f"FunCaptcha CAPTCHA. {size}"
        f'Return JSON: {{"click_x": <int>, "click_y": <int>, '
        f'"reasoning": "brief"}}'
    )


def _call_vlm(image_b64: str, instruction: str, w: int, h: int) -> dict:
    """Call the proxy VLM with a FunCaptcha screenshot."""
    if not _VLM_KEY:
        raise RuntimeError("no VLM key (CAPTCHA_VLM_KEY or PROXY_API_KEY)")
    prompt = _build_prompt(instruction, w, h)
    payload = json.dumps({
        "model": _VLM_MODEL,
        "max_tokens": 100,
        "temperature": 0.0,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {
                    "url": f"data:image/png;base64,{image_b64}",
                }},
            ],
        }],
    }).encode()
    req = urllib.request.Request(
        _VLM_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_VLM_KEY}",
            "User-Agent": "aswap-captcha/1",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"VLM {e.code}: {err}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"VLM unreachable: {e.reason}") from None

    text = (body.get("choices", [{}])[0]
            .get("message", {}).get("content", "")).strip()
    if not text:
        raise RuntimeError("VLM returned empty response")
    # Extract JSON from the response
    import re
    m = re.search(r"\{[^{}]*\}", text)
    if not m:
        raise RuntimeError(f"VLM returned no JSON: {text[:100]}")
    return json.loads(m.group())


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

    ws_url = nd_tab.browser.connection.ws_url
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

        try:
            result = await asyncio.to_thread(_call_vlm, img_b64, instruction, w, h)
        except RuntimeError as e:
            _log.warning("captcha atom failed: %s", e)
            await pw_page.wait_for_timeout(2000)
            continue

        click_x = result.get("click_x")
        click_y = result.get("click_y")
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
            out(f"  captcha solved after {rounds_solved} round(s)")
            return True

        new_frame = await _find_challenge_frame(pw_page)
        if new_frame:
            new_instr = await _extract_instruction(new_frame)
            if new_instr and new_instr != instruction:
                rounds_solved += 1

        await pw_page.wait_for_timeout(1000)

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
