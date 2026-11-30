"""Tests for the captcha solver module."""


def test_solver_imports():
    """The captcha solver module loads without errors on a clean install."""
    from claude_swap.captcha_solver import (
        CAPTCHA_MARKERS,
        solve_funcaptcha_on_nd_tab,
        _call_atom,
    )
    assert callable(solve_funcaptcha_on_nd_tab)
    assert callable(_call_atom)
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
