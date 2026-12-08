"""
ui_utils.py
===========
Shared UI and formatting utilities for Streamlit frontend.
"""
import math
import streamlit as st


def _lazy(key: str, fn, *args, force: bool = False, **kwargs):
    """
    If session_state[key] is None (or key missing), call fn(*args, **kwargs)
    and store the result.  Shows a spinner while loading.
    Pass force=True to re-fetch even if cached.
    Returns the cached value.

    If the background preload already populated the key, the function
    returns instantly with no API call.
    """
    if not force and key in st.session_state and st.session_state[key] is not None:
        # Already in cache (possibly from background preload) — instant return
        return st.session_state[key]

    if force or key not in st.session_state or st.session_state[key] is None:
        with st.spinner("Loading…"):
            try:
                st.session_state[key] = fn(*args, **kwargs)
            except Exception as e:
                st.error(f"Load error: {e}")
                st.session_state[key] = []
    return st.session_state.get(key, [])


def fmt_qty(v):
    try:
        return int(float(v))
    except (ValueError, TypeError):
        return v


def fmt_inr(v, decimals: int = 2) -> str:
    """
    Format a number in Indian number system (lakhs/crores).
      1234        -> Rs 1,234.00
      123456      -> Rs 1,23,456.00
      12345678    -> Rs 1,23,45,678.00
    """
    try:
        n = float(v)
    except (TypeError, ValueError):
        return "—"
    
    if math.isnan(n) or math.isinf(n):
        return "—"
    sign = "-" if n < 0 else ""
    abs_n = abs(n)
    int_part = int(abs_n)
    s = str(int_part)
    if len(s) > 3:
        result = s[-3:]
        s = s[:-3]
        while s:
            result = s[-2:] + "," + result
            s = s[:-2]
    else:
        result = s
    if decimals > 0:
        frac = round(abs_n - int_part, decimals)
        dec_str = f"{frac:.{decimals}f}"[1:]  # ".50"
        return f"₹{sign}{result}{dec_str}"
    return f"₹{sign}{result}"


def _ok(v) -> bool:
    """
    Check if a numeric or string value is valid, non-null, and non-NaN.
    """
    try:
        if v is None:
            return False
        if isinstance(v, float) and math.isnan(v):
            return False
        s = str(v).strip().lower()
        if s in ("nan", "none", "null", ""):
            return False
        return True
    except Exception:
        return False


def clear_user_data_cache(uid: int):
    """
    Clears all session state cache keys that are derived from transaction data
    (holdings, P&L, stats, grid data, etc.) for a specific user.
    """
    uid_str = str(uid)
    keys_to_pop = []
    
    for k in list(st.session_state.keys()):
        if f"_{uid_str}" in k or k.endswith(f"_{uid_str}"):
            if any(x in k for x in [
                "stats_", "pfiles_", "holdings_", "ca_aware_", "unresolved_",
                "resolved_mappings_", "stale_fno_", "adj_hist_", "pending_adj_stored_",
                "corp_actions_fy_"
            ]):
                keys_to_pop.append(k)
        if any(x in k for x in ["txn_data_fy_", "pnl_data_fy_", "intraday_data_fy_"]):
            keys_to_pop.append(k)
            
    generic_keys = [
        "sm_grid_data", "fno_pos_data", "fno_pos_last_loaded", 
        "txn_data", "fno_txn_data", "_unreal_rows", "_total_unrealized", 
        "_unreal_last_fetch", "fno_pnl_data", "cc_analysis_data", 
        "be_positions", "_harvest_price_map"
    ]
    
    for k in generic_keys:
        if k in st.session_state:
            keys_to_pop.append(k)
            
    for k in set(keys_to_pop):
        st.session_state.pop(k, None)


def _guarded_button(label: str, user_id: int, task_name: str, key: str, help_text: str = "", **kwargs):
    """
    Shows a button, but first checks if this task is already running for
    the user. If so, shows a spinner-style badge instead of the button
    and returns False so the caller doesn't fire a duplicate request.
    """
    try:
        import api_client
        status = api_client.get_task_status(user_id, task_name)
        if status.get("status") == "running":
            st.info(f"⏳ {status.get('message', 'Processing in background…')}")
            st.caption("This button is disabled until the current job finishes. Refresh to check progress.")
            return False
        if status.get("status") == "error":
            st.error(f"⚠️ Last run failed: {status.get('error', 'unknown error')}")
    except Exception:
        pass
    return st.button(label, key=key, help=help_text, **kwargs)


def is_market_open_ist() -> bool:
    """Return True during NSE regular market hours (Mon-Fri, 09:15-15:30 IST)."""
    from datetime import datetime, timezone, timedelta
    ist = timezone(timedelta(hours=5, minutes=30))
    now = datetime.now(ist)
    if now.weekday() >= 5:  # Sat=5, Sun=6
        return False
    mins = now.hour * 60 + now.minute
    return (9 * 60 + 15) <= mins <= (15 * 60 + 30)


def live_refresh_interval(toggle_key: str, default: bool = True, seconds: int = 10, paused: bool = False) -> int | None:
    """Return `seconds` when live toggle is ON, not paused, and market is open; else None."""
    if paused or not st.session_state.get(toggle_key, default):
        return None
    return seconds if is_market_open_ist() else None

