"""Tests for the captcha solver module."""

import json
import pathlib


def test_solver_imports():
    """The captcha solver module loads without errors on a clean install."""
    from claude_swap.captcha_solver import (
        CAPTCHA_MARKERS,
        solve_funcaptcha_on_nd_tab,
        _call_atom,
        _save_evidence,
    )
    assert callable(solve_funcaptcha_on_nd_tab)
    assert callable(_call_atom)
    assert callable(_save_evidence)
    assert "arkoselabs" in CAPTCHA_MARKERS


def test_no_key_raises():
    """_call_atom raises when UPAPI_API_KEY is empty."""
    import os

    old = os.environ.get("UPAPI_API_KEY", "")
    os.environ["UPAPI_API_KEY"] = ""
    try:
        from claude_swap.captcha_solver import _call_atom
        try:
            _call_atom("aaa", "test", 10, 10)
            assert False, "should have raised"
        except RuntimeError as e:
            assert "UPAPI_API_KEY" in str(e)
    finally:
        if old:
            os.environ["UPAPI_API_KEY"] = old


def test_save_evidence(tmp_path, monkeypatch):
    """_save_evidence writes frame, atom response, and page screenshots."""
    from claude_swap import captcha_solver

    monkeypatch.setattr(captcha_solver, "_EVIDENCE_DIR", tmp_path / "evidence")

    frame = b"\x89PNG\r\n\x1a\nfake-frame"
    response = {"clickX": 150, "clickY": 200, "solveMs": 3100}
    page = b"\x89PNG\r\n\x1a\nfake-page"

    d = captcha_solver._save_evidence(
        "r1-test", frame_png=frame, atom_response=response, page_png=page,
    )
    assert d is not None
    assert (d / "frame-r1-test.png").read_bytes() == frame
    assert json.loads((d / "atom-r1-test.json").read_text()) == response
    assert (d / "page-r1-test.png").read_bytes() == page
