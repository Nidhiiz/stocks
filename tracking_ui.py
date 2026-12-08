"""
tracking_ui.py
==============
Streamlit UI for the Recommendation Tracking tab and inline tracking panels.

Features:
- "Now Date" editable date picker at top (time machine for backtest viewing)
- Toggle: Open | Closed / Expired | All
- Live unrealized P&L for open trades
- Per-row: [Close Trade] [To Transaction] [Delete]
- Manual "Add Trade" form (supports custom previous dates for backtesting)
- Strategy summary scorecard (win-rate per engine)
- Auto-expire F&O on page load
- Reusable render_recommendation_tracker_panel for any strategy tab
"""

import streamlit as st
import pandas as pd
import datetime
import json

try:
    import api_client
except ImportError:
    from frontend import api_client
try:
    import importlib
    importlib.reload(api_client)
except Exception:
    pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fmt_inr(v) -> str:
    try:
        val = float(v)
        return f"Rs {val:,.2f}"
    except Exception:
        return "--"


def _pnl_color(val: str) -> str:
    try:
        cleaned = str(val).replace("Rs", "").replace(",", "").strip()
        n = float(cleaned)
        if n > 0:
            return "color:#00c853;font-weight:700"
        if n < 0:
            return "color:#d50000;font-weight:700"
    except Exception:
        pass
    return ""


def _conf_color(val: str) -> str:
    try:
        s = str(val)
        target_part = s.split("→")[-1].strip() if "→" in s else (s.split("➔")[-1].strip() if "➔" in s else s.strip())
        import re
        m = re.search(r"(\d+(?:\.\d+)?)%", target_part)
        if m:
            pct = float(m.group(1))
            if pct >= 60.0:
                return "color:#00c853;font-weight:700"
            elif pct >= 50.0:
                return "color:#ffd740;font-weight:700"
            else:
                return "color:#d50000;font-weight:700"
        if "High" in target_part:
            return "color:#00c853;font-weight:700"
        elif "Fair" in target_part:
            return "color:#ffd740;font-weight:700"
        elif "Low" in target_part:
            return "color:#d50000;font-weight:700"
    except Exception:
        pass
    return ""


def _extract_confidence(r: dict) -> str:
    src = str(r.get("source_strategy") or "").lower().strip()
    mode = str(r.get("tracking_mode") or "").upper().strip()

    def _find_conf_in_dict(d: dict):
        if not isinstance(d, dict):
            return None
        for k in ("confidence_score", "confidence", "confidence_pct"):
            if k in d and d[k] is not None:
                v = d[k]
                if str(v).strip() not in ("", "None", "nan", "--", "—"):
                    return v
        if "recovery_score" in d and d["recovery_score"] is not None:
            v = d["recovery_score"]
            if str(v).strip() not in ("", "None", "nan", "--", "—"):
                return v
        if "votes" in d and d["votes"] is not None:
            v = d["votes"]
            if str(v).strip() not in ("", "None", "nan", "--", "—"):
                return v
        if "score" in d and d["score"] is not None:
            v = d["score"]
            if str(v).strip() not in ("", "None", "nan", "--", "—"):
                try:
                    return abs(float(v))
                except Exception:
                    pass
        if "pop_pct" in d and d["pop_pct"] is not None:
            v = d["pop_pct"]
            if str(v).strip() not in ("", "None", "nan", "--", "—"):
                return v
        return None

    conf_val = _find_conf_in_dict(r)

    if conf_val is None:
        snap_raw = r.get("recommendation_snapshot")
        if snap_raw:
            try:
                snap = json.loads(snap_raw) if isinstance(snap_raw, str) else snap_raw
                if isinstance(snap, dict):
                    inner = snap.get("snapshot")
                    conf_val = _find_conf_in_dict(inner) or _find_conf_in_dict(snap)
            except Exception:
                pass

    if conf_val is None:
        notes = str(r.get("notes") or "").strip()
        if notes:
            import re
            m = re.search(r'Confidence:\s*(\d+(?:\.\d+)?)%', notes, re.IGNORECASE)
            if m:
                conf_val = float(m.group(1))
            elif "CONFIDENCE: HIGH" in notes.upper():
                conf_val = "HIGH"
            elif "CONFIDENCE: MED" in notes.upper() or "CONFIDENCE: MEDIUM" in notes.upper():
                conf_val = "MED"
            elif "CONFIDENCE: LOW" in notes.upper():
                conf_val = "LOW"

    if conf_val is None and src == "manual":
        # Only show ✍️ Manual badge for truly manual entries with NO strategy set.
        # If the user picked an algorithmic strategy (wishlist, new_pe, etc.) in the
        # manual add form, fall through to compute the score from notes/snapshot/signals.
        return "✍️ Manual"

    if conf_val is None:
        raw_lbl = str(r.get("notes") or "")
        snap_raw = r.get("recommendation_snapshot")
        if snap_raw and isinstance(snap_raw, str):
            raw_lbl += " " + snap_raw
        raw_lbl_u = raw_lbl.upper()
        if "STRONG BUY" in raw_lbl_u or "STRONG SELL" in raw_lbl_u:
            conf_val = 75.0
        elif "BUY" in raw_lbl_u or "SELL" in raw_lbl_u:
            conf_val = 60.0
        elif "SQUARE_OFF" in raw_lbl_u:
            conf_val = 55.0
        elif "HOLD" in raw_lbl_u or "NEUTRAL" in raw_lbl_u or "WATCH" in raw_lbl_u:
            conf_val = 50.0
        elif src in ("covered_call", "new_pe", "5pct", "screener", "wishlist", "loss_recovery"):
            conf_val = 60.0

    if conf_val is None or str(conf_val).strip() in ("", "None", "nan", "--", "—"):
        return "—"

    s_val = str(conf_val).strip().upper()
    if s_val == "HIGH":
        return "80% High"
    elif s_val in ("MED", "MEDIUM"):
        return "60% Fair"
    elif s_val == "LOW":
        return "40% Low"

    try:
        v = float(conf_val)
        if 0 < v <= 5.0:
            v = v * 20.0
        v = abs(v)
        label = "High" if v >= 60.0 else ("Fair" if v >= 45.0 else "Low")
        return f"{v:.0f}% {label}"
    except Exception:
        return f"{conf_val}"


def _status_badge(status: str) -> str:
    badges = {
        "OPEN":         "Open",
        "CLOSED":       "Closed",
        "EXPIRED":      "Expired",
        "MOVED_TO_TXN": "In Txn",
    }
    return badges.get(status, status)


def _strategy_label(s: str) -> str:
    labels = {
        "covered_call":  "Covered Call",
        "new_pe":        "New PE",
        "loss_recovery": "Loss Recovery",
        "5pct":          "5% Intraday",
        "screener":      "Screener",
        "wishlist":      "Wishlist",
        "manual":        "Manual",
    }
    return labels.get(s, s or "Manual")


def _normalize_date_str(d) -> str | None:
    if not d or str(d).strip() in ("--", "-", "", "None", "nan"):
        return None
    d_str = str(d).strip()[:11].strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.datetime.strptime(d_str, fmt).strftime("%Y-%m-%d")
        except Exception:
            pass
    return None


def _default_upcoming_expiry() -> str:
    """Returns the nearest valid monthly expiry date (last Thursday of current or next month)."""
    import calendar
    today = datetime.date.today()
    for m_offset in (0, 1):
        month = (today.month - 1 + m_offset) % 12 + 1
        year = today.year + ((today.month - 1 + m_offset) // 12)
        _, num_days = calendar.monthrange(year, month)
        for day in range(num_days, num_days - 7, -1):
            cand = datetime.date(year, month, day)
            if cand.weekday() == 3 and cand > today:
                return cand.isoformat()
    return (today + datetime.timedelta(days=28)).isoformat()


def _ensure_valid_expiry(expiry_val, entry_date_str: str) -> str:
    """
    Ensures that for F&O contracts, expiry is a valid YYYY-MM-DD string
    strictly after entry_date_str. If missing or invalid or <= entry_date,
    automatically computes the next valid monthly expiry date (last Thursday).
    """
    import calendar
    try:
        if isinstance(entry_date_str, (datetime.date, datetime.datetime)):
            e_dt = entry_date_str if isinstance(entry_date_str, datetime.date) else entry_date_str.date()
        else:
            e_dt = datetime.datetime.strptime(str(entry_date_str)[:10], "%Y-%m-%d").date()
    except Exception:
        e_dt = datetime.date.today()

    norm_exp = _normalize_date_str(expiry_val)
    if norm_exp:
        try:
            x_dt = datetime.datetime.strptime(norm_exp, "%Y-%m-%d").date()
            if x_dt > e_dt:
                return norm_exp
        except Exception:
            pass

    # Find the nearest monthly expiry (last Thursday) strictly after e_dt
    for m_offset in (0, 1, 2):
        month = (e_dt.month - 1 + m_offset) % 12 + 1
        year = e_dt.year + ((e_dt.month - 1 + m_offset) // 12)
        _, num_days = calendar.monthrange(year, month)
        for day in range(num_days, num_days - 7, -1):
            cand = datetime.date(year, month, day)
            if cand.weekday() == 3 and cand > e_dt:
                return cand.isoformat()
    return (e_dt + datetime.timedelta(days=28)).isoformat()


def _calc_pnl(trade_type: str, entry_price: float, current_price: float, quantity: float) -> float:
    if trade_type.upper() == "SELL":
        return round((entry_price - current_price) * quantity, 2)
    return round((current_price - entry_price) * quantity, 2)


def _safe_json(obj):
    """Convert a dict to fully JSON-serializable form (handles numpy/pandas types)."""
    try:
        return json.loads(json.dumps(obj, default=str))
    except Exception:
        return {}


def _fetch_tracked_prices(items: list, as_of_date: str = None) -> dict:
    if not items:
        return {}
    try:
        return api_client.get_tracking_live_prices(items, as_of_date=as_of_date)
    except Exception:
        return {}



# ---------------------------------------------------------------------------
# Main Tracking Tab
# ---------------------------------------------------------------------------

def render_tracking_tab(user_id: int):
    st.header("Recommendation Tracking")
    st.caption("Track every recommendation -- system-generated or manual. Monitor live P&L, close trades, or move them to your transaction ledger.")

    # Show flash message if redirected from an "Add to Tracking" action
    if "_flash_track_msg" in st.session_state:
        f_msg = st.session_state.pop("_flash_track_msg")
        if f_msg.get("type") == "success":
            st.success(f_msg.get("text"))
        elif f_msg.get("type") == "warning":
            st.warning(f_msg.get("text"))
        elif f_msg.get("type") == "error":
            st.error(f_msg.get("text"))

    # Run the DB-only exit sweep every time the Tracking tab loads.
    # This is fast (no live API) and ensures past-dated F&O entries,
    # trades with stored P&L breaching thresholds, and low-confidence
    # rows are closed/expired immediately — even outside market hours.
    _sweep_key = f"_rt_db_sweep_ts_{user_id}"
    import time as _time
    _last_sweep = st.session_state.get(_sweep_key, 0)
    if (_time.time() - _last_sweep) > 60:  # at most once per 60 s per browser session
        try:
            sweep_res = api_client.trigger_db_sweep()
            st.session_state[_sweep_key] = _time.time()
            _exp_n = sweep_res.get("expired", 0)
            _cls_n = sweep_res.get("closed", 0)
            if _exp_n > 0 or _cls_n > 0:
                st.info(
                    f"🧹 Auto-cleanup on load: **{_exp_n}** past-expiry F&O contract(s) expired, "
                    f"**{_cls_n}** trade(s) auto-closed (P&L threshold / confidence cutoff)."
                )
        except Exception:
            pass

    # price_cache_key and price_map are computed below (date-aware, after now_date is resolved)

    # Top controls
    col_date, col_refresh, col_live, col_toggle = st.columns([2.2, 1.2, 1.6, 2.8])
    with col_date:
        now_date = st.date_input(
            "'Now' Date (editable for backtesting)",
            value=datetime.date.today(),
            key=f"_rt_now_date_{user_id}",
            help="Change this date to see recommendations up to a historical date."
        )
    with col_refresh:
        st.write("")
        st.write("")
        if st.button("🔄 Refresh DB", key=f"_rt_refresh_{user_id}", help="Reload tracking records from database"):
            try:
                res = api_client.trigger_db_sweep()
                exp_n = res.get("expired", 0)
                cls_n = res.get("closed", 0)
                if exp_n > 0 or cls_n > 0:
                    st.session_state["_flash_track_msg"] = {
                        "type": "info",
                        "text": f"🔄 DB Refreshed & Cleaned: {exp_n} past F&O expired, {cls_n} trade(s) closed!"
                    }
            except Exception:
                pass
            st.session_state.pop(f"_rt_data_{user_id}", None)
            st.session_state.pop(f"_rt_summary_{user_id}", None)
            st.session_state.pop(f"_rt_settings_{user_id}", None)
            st.session_state.pop(f"_rt_live_conf_{user_id}", None)
            st.session_state.pop(f"_rt_live_conf_ts_{user_id}", None)
            # Reset sweep timestamp so the DB sweep fires again on next render
            st.session_state.pop(f"_rt_db_sweep_ts_{user_id}", None)
            st.session_state[f"_rt_db_refreshed_{user_id}"] = True  # flag: skip auto price-fetch this run
            st.rerun()
    with col_live:
        st.write("")
        st.write("")
        fetch_live_clicked = st.button(
            "⚡ Live P&L",
            key=f"_rt_live_{user_id}",
            help="Fetch live market prices from broker API to calculate unrealized P&L"
        )
    with col_toggle:
        view_mode = st.radio(
            "View Filter",
            ["Open", "Closed / Expired", "All"],
            horizontal=True,
            key=f"_rt_view_{user_id}",
        )

    status_filter = {
        "Open":             "OPEN",
        "Closed / Expired": "CLOSED",
        "All":              "ALL",
    }.get(view_mode, "ALL")

    # Strategy Scorecard - cached in session_state
    with st.expander("Strategy Scorecard (Win-Rate by Engine)", expanded=False):
        try:
            sum_key = f"_rt_summary_{user_id}"
            if sum_key not in st.session_state:
                st.session_state[sum_key] = api_client.get_tracking_summary(user_id)
            summary = st.session_state.get(sum_key, [])
            if summary:
                df_sum = pd.DataFrame([{
                    "Strategy":  _strategy_label(r.get("source_strategy", "")),
                    "Total":     r.get("total", 0),
                    "Open":      r.get("open_count", 0),
                    "Wins":      r.get("wins", 0),
                    "Losses":    r.get("losses", 0),
                    "Win Rate":  f"{r.get('win_rate')}%" if r.get("win_rate") is not None else "--",
                    "Total P&L": _fmt_inr(r.get("total_pnl", 0)),
                } for r in summary])
                st.dataframe(df_sum, use_container_width=True, hide_index=True)
            else:
                st.info("No closed trades yet. Close trades to see win-rate stats.")
        except Exception as e:
            st.warning(f"Could not load scorecard: {e}")

    with st.expander("⚙️ Auto-Exit Rules Configuration (Profit Targets & Stop-Losses)", expanded=False):
        _render_settings_config(user_id)

    with st.expander("➕ Add Manual Trade (for backtesting or custom entries)", expanded=False):
        _render_manual_add(user_id)
        
    st.divider()

    # Load tracking data directly from DB (cached with 15s TTL or immediate on Live P&L click)
    data_cache_key = f"_rt_data_{user_id}"
    data_ts_key = f"_rt_data_ts_{user_id}"
    import time
    now_ts = time.time()
    last_db_ts = st.session_state.get(data_ts_key, 0)

    if (
        data_cache_key not in st.session_state
        or (now_ts - last_db_ts > 15)
        or fetch_live_clicked
    ):
        try:
            st.session_state[data_cache_key] = api_client.get_tracking(user_id, status="ALL")
            st.session_state[data_ts_key] = now_ts
        except Exception as e:
            if not st.session_state.get(data_cache_key):
                st.warning(f"Could not reach backend to refresh tracking records ({e}). Retrying...")
                st.session_state[data_cache_key] = []
            else:
                # Keep using cached data smoothly without disrupting user experience
                pass

    all_data = st.session_state.get(data_cache_key, [])

    # Filter by status and now_date
    now_str = now_date.isoformat()
    today_str = datetime.date.today().isoformat()
    # When now_date is today or later, show all entries without date restrictions
    if now_str >= today_str:
        if status_filter == "OPEN":
            data = [r for r in all_data if r.get("status") == "OPEN"]
        elif status_filter == "CLOSED":
            data = [r for r in all_data if r.get("status") in ("CLOSED", "EXPIRED", "MOVED_TO_TXN")]
        else:
            data = all_data
    else:
        # Historical backtesting view: filter trades up to chosen historical date
        if status_filter == "OPEN":
            data = [r for r in all_data if r.get("status") == "OPEN" and (r.get("entry_date") or "9999") <= now_str]
        elif status_filter == "CLOSED":
            data = [r for r in all_data if r.get("status") in ("CLOSED", "EXPIRED", "MOVED_TO_TXN")]
        else:
            data = [r for r in all_data if (r.get("entry_date") or "9999") <= now_str]

    open_items = [r for r in data if r.get("status") == "OPEN"]

    # Smart Live Price Resolution:
    # Price cache is keyed per user AND as_of_date so that switching to a historical date
    # fetches the correct historical prices rather than reusing today's cached prices.
    # After a plain "🔄 Refresh DB" (not ⚡ Live P&L), skip auto-fetch to avoid the
    # stuck-spinner issue — prices are still valid from the last fetch.
    import time
    # Date-aware price cache key
    price_cache_key = f"_rt_prices_{user_id}_{now_str}"
    price_ts_key = f"_rt_prices_ts_{user_id}_{now_str}"
    live_conf_cache_key = f"_rt_live_conf_{user_id}"
    live_conf_ts_key = f"_rt_live_conf_ts_{user_id}"
    cache_age = time.time() - st.session_state.get(price_ts_key, 0)
    live_conf_age = time.time() - st.session_state.get(live_conf_ts_key, 0)

    # Consume the "just did a DB refresh" flag — skip auto price-fetch this run
    db_just_refreshed = st.session_state.pop(f"_rt_db_refreshed_{user_id}", False)

    should_fetch = False
    if open_items and not db_just_refreshed:
        if fetch_live_clicked:
            should_fetch = True
        elif price_cache_key not in st.session_state or not st.session_state[price_cache_key]:
            should_fetch = True
        elif cache_age > 120:  # Refresh after 2 minutes
            should_fetch = True

    if should_fetch and open_items:
        with st.spinner("Fetching market prices & computing P&L..."):
            price_map = _fetch_tracked_prices(open_items, as_of_date=now_str)
            st.session_state[price_cache_key] = price_map
            st.session_state[price_ts_key] = time.time()
            if fetch_live_clicked:
                if price_map:
                    st.success(f"Market prices & P&L updated for {len(price_map)} item(s) (including recent closing prices)!")
                else:
                    st.warning("Could not fetch market prices. Displaying database entry prices.")

                # On-demand exit rules check with the fresh prices
                try:
                    exit_res = api_client.trigger_exit_monitor()
                    c_n = exit_res.get("closed", 0)
                    e_n = exit_res.get("expired", 0)
                    if c_n > 0 or e_n > 0:
                        st.info(f"⚡ **Auto-Exit Rules Executed:** {c_n} trade(s) hit profit target / stop loss / cutoff and closed, {e_n} F&O expired!")
                        # Invalidate cached DB data so the closed trades reflect immediately
                        st.session_state.pop(data_cache_key, None)
                        st.session_state.pop(f"_rt_summary_{user_id}", None)
                except Exception:
                    pass
    else:
        price_map = st.session_state.get(price_cache_key, {})

    # Live vs Historical Confidence Resolution
    is_historical = (now_str < today_str)

    if is_historical and open_items:
        st.info(f"📅 **Historical Backtesting Mode (As of {now_str}):** Showing historical closing prices from local database. P&L and market values are calculated against end-of-day market settlement prices. Live broker feed is disabled for historical backtesting.")
        hist_conf_cache_key = f"_rt_hist_conf_{user_id}_{now_str}"
        if hist_conf_cache_key not in st.session_state:
            hist_items = [
                {
                    "id": r["id"],
                    "symbol": r.get("symbol", ""),
                    "source_strategy": (r.get("source_strategy") or "manual").lower(),
                    "instrument_type": r.get("instrument_type") or "EQ",
                    "trade_type": r.get("trade_type") or "BUY",
                    "strike_price": float(r.get("strike_price") or 0.0),
                    "entry_price": float(r.get("entry_price") or 0.0),
                    "user_id": user_id,
                }
                for r in open_items
            ]
            hist_map = api_client.get_historical_confidence(hist_items, as_of_date=now_str)
            st.session_state[hist_conf_cache_key] = hist_map
        live_conf_map = st.session_state.get(hist_conf_cache_key, {})
    elif fetch_live_clicked and open_items:
        # Build payload for all open trades (including manual trades tagged with a strategy)
        conf_items = [
            {
                "id": r["id"],
                "symbol": r.get("symbol", ""),
                "source_strategy": (r.get("source_strategy") or "manual").lower(),
                "user_id": user_id,
            }
            for r in open_items
            if (r.get("source_strategy") or "manual").lower() != "manual"
        ]
        if conf_items:
            with st.spinner(f"🔍 Recalculating live confidence for {len(conf_items)} trade(s) using today's market data..."):
                live_conf_map = api_client.get_live_confidence(conf_items)
                st.session_state[live_conf_cache_key] = live_conf_map
                st.session_state[live_conf_ts_key] = time.time()
                if live_conf_map:
                    st.info(f"📊 Live confidence recalculated for {len(live_conf_map)} trade(s) using today's prices.")
    elif live_conf_age > 900:
        # Expire after 15 minutes
        st.session_state.pop(live_conf_cache_key, None)
        st.session_state.pop(live_conf_ts_key, None)

    if not is_historical:
        live_conf_map = st.session_state.get(live_conf_cache_key, {})

    # Live prices status banner
    if price_map and open_items:
        st.caption(f"🟢 **Market Prices Active** ({len(price_map)} quotes loaded) · Live & Recent Close prices applied · Click **'⚡ Live P&L'** to refresh.")
    elif open_items:
        st.caption("ℹ️ *Market data currently loading or off-market. Click **'⚡ Live P&L'** above to refresh.*")

    st.markdown(f"**{len(data)} trade(s)** displayed")

    if not data:
        if status_filter == "OPEN":
            st.info("No open tracking entries yet. Click **'Add to Tracking'** on any recommendation in the other tabs to start tracking!")
        else:
            st.info("No entries found matching this filter.")
    else:
        _render_tracking_table(data, price_map, user_id, now_str, live_conf_map=live_conf_map)

    st.divider()




# ---------------------------------------------------------------------------
# Auto-Exit Settings Config Form
# ---------------------------------------------------------------------------

def _render_settings_config(user_id: int):
    st.markdown("#### ⚙️ Auto-Exit Rules Configuration")
    st.caption("Configure profit targets and stop-losses for this user. The background engine auto-closes trades during market hours whenever these conditions are met.")

    set_key = f"_rt_settings_{user_id}"
    if set_key not in st.session_state:
        st.session_state[set_key] = api_client.get_tracking_settings(user_id)
    settings = st.session_state.get(set_key, {})

    c1, c2 = st.columns(2)
    with c1:
        st.markdown("**Futures & Options (F&O)**")
        fno_tp = st.number_input(
            "F&O Profit Target (Rs)",
            value=float(settings.get("fno_target_profit", 10000.0)),
            step=500.0,
            key=f"_fno_tp_{user_id}",
            help="Auto-close trade when unrealized profit reaches or exceeds this amount."
        )
        fno_sl = st.number_input(
            "F&O Stop-Loss (Rs)",
            value=float(settings.get("fno_stop_loss", -5000.0)),
            step=500.0,
            key=f"_fno_sl_{user_id}",
            help="Auto-close trade when unrealized loss reaches or exceeds this negative amount (e.g. -5000)."
        )
    with c2:
        st.markdown("**Equity (Cash Stocks) & Risk Rules**")
        eq_tp = st.number_input(
            "Equity Target ROI (%)",
            value=float(settings.get("equity_target_roi", 10.0)),
            step=0.5,
            key=f"_eq_tp_{user_id}",
            help="Auto-close stock trade when % gain from entry price reaches this percentage (e.g. 10.0%)."
        )
        eq_sl = st.number_input(
            "Equity Stop-Loss ROI (%)",
            value=float(settings.get("equity_stop_loss_roi", -5.0)),
            step=0.5,
            key=f"_eq_sl_{user_id}",
            help="Auto-close stock trade when % loss from entry price reaches this negative percentage (e.g. -5.0%)."
        )
        min_conf = st.number_input(
            "Min Confidence Cutoff (%)",
            value=float(settings.get("min_confidence_cutoff", 45.0)),
            step=5.0,
            min_value=0.0,
            max_value=100.0,
            key=f"_min_conf_{user_id}",
            help="Auto-close trade when recommendation confidence drops below this cutoff % (default 45%). Also used as Entry Gatekeeper."
        )

    st.info("💡 **Contract Expiry Rule:** All remaining open F&O option trades automatically expire at 3:30 PM on their expiry date (settling worthless if OTM or at intrinsic value if ITM).")

    if st.button("💾 Save Auto-Exit Rules", key=f"_save_rules_{user_id}", type="primary"):
        try:
            api_client.save_tracking_settings(user_id, {
                "fno_target_profit": fno_tp,
                "fno_stop_loss": fno_sl,
                "equity_target_roi": eq_tp,
                "equity_stop_loss_roi": eq_sl,
                "min_confidence_cutoff": min_conf,
            })
            st.session_state.pop(set_key, None)
            st.success("✅ Auto-exit rules successfully saved for this user!")
        except Exception as e:
            st.error(f"Failed to save settings: {e}")


# ---------------------------------------------------------------------------
# Tracking Table with P&L and Action Cards
# ---------------------------------------------------------------------------

def _render_tracking_table(data: list, price_map: dict, user_id: int, now_str: str, live_conf_map: dict = None):
    import re
    if live_conf_map is None:
        live_conf_map = {}
    display_rows = []
    for r in data:
        sym = r.get("symbol", "")
        itype = r.get("instrument_type", "EQ")
        ttype = r.get("trade_type", "--")
        entry_price = float(r.get("entry_price", 0) or 0)
        qty = float(r.get("quantity", 0) or 0)
        status = r.get("status", "OPEN")
        strike = r.get("strike_price") or 0

        mode_val = r.get("tracking_mode") or "AUTO"
        mode_badge = "🤖 Auto" if mode_val.upper() == "AUTO" else "✍️ Manual"
        entry_time_str = r.get("entry_time") or ""
        entry_date_str = r.get("entry_date", "")
        full_entry_dt = f"{entry_date_str} {entry_time_str}".strip() if entry_time_str else entry_date_str
        exit_reason_str = r.get("exit_reason") or r.get("notes") or ""
        entry_conf_str = _extract_confidence(r)
        if status == "OPEN":
            curr_price = float(price_map.get(str(r.get("id")), price_map.get(sym, 0)) or 0)
            if curr_price <= 0 and entry_price > 0:
                # Graceful fallback: If broker live feed has not returned a quote yet,
                # use entry price so trade displays entry value with Rs 0.00 P&L instead of blank '--'
                curr_price = entry_price
            if curr_price > 0:
                unreal_pnl = _calc_pnl(ttype, entry_price, curr_price, qty)
                pnl_str = _fmt_inr(unreal_pnl)
                curr_str = _fmt_inr(curr_price)
            else:
                unreal_pnl = None
                pnl_str = "--"
                curr_str = "--"

            # Live Confidence: use signal-engine recalculated value from live_conf_map
            # live_conf_map keys are str(trade_id) → float (e.g. "42" → 48.5)
            live_conf_float = live_conf_map.get(str(r.get("id")))
            if live_conf_float is not None:
                try:
                    lv = float(live_conf_float)
                    live_label = "High" if lv >= 60.0 else ("Fair" if lv >= 40.0 else "Low")
                    live_conf_str = f"{lv:.0f}% {live_label}"
                    # Compare entry vs live to determine trend icon
                    icon = "➖"
                    e_m = re.search(r"(\d+(?:\.\d+)?)%", entry_conf_str)
                    if e_m:
                        e_val = float(e_m.group(1))
                        if lv > e_val + 1:
                            icon = "📈"
                        elif lv < e_val - 1:
                            icon = "📉"
                    target_time_lbl = f"On {now_str}" if (now_str < datetime.date.today().isoformat()) else "Today"
                    conf_str = f"Entry: {entry_conf_str} → {target_time_lbl}: {live_conf_str} {icon}"
                except Exception:
                    conf_str = entry_conf_str
            else:
                conf_str = entry_conf_str
        else:
            curr_price = float(r.get("close_price") or 0)
            unreal_pnl = r.get("realized_pnl")
            pnl_str = _fmt_inr(unreal_pnl) if unreal_pnl is not None else "--"
            curr_str = _fmt_inr(curr_price) if curr_price > 0 else "--"
            conf_str = entry_conf_str

        display_rows.append({
            "_id":          r["id"],
            "_status":      status,
            "_entry_price": entry_price,
            "_curr_price":  curr_price,
            "_qty":         qty,
            "_trade_type":  ttype,
            "_pnl_val":     unreal_pnl,
            "Status":       _status_badge(status),
            "Mode":         mode_badge,
            "Strategy":     _strategy_label(r.get("source_strategy", "manual")),
            "Symbol":       sym,
            "Type":         itype,
            "Trade":        ttype,
            "Strike":       int(strike) if strike else "--",
            "Expiry":       r.get("expiry_date") or "--",
            "Entry Date/Time": full_entry_dt,
            "Qty":          int(qty) if qty else "--",
            "Entry Price":  _fmt_inr(entry_price),
            "Current/Close": curr_str,
            "P&L":          pnl_str,
            "Confidence":   conf_str,
            "Exit Reason / Notes": exit_reason_str,
        })

    display_cols = [
        "Status", "Mode", "Strategy", "Symbol", "Type", "Trade",
        "Strike", "Expiry", "Entry Date/Time", "Qty",
        "Entry Price", "Current/Close", "P&L", "Confidence", "Exit Reason / Notes"
    ]
    df = pd.DataFrame(display_rows)[display_cols]

    try:
        styled = df.style.map(_pnl_color, subset=["P&L"]).map(_conf_color, subset=["Confidence"])
    except AttributeError:
        styled = df.style.applymap(_pnl_color, subset=["P&L"]).applymap(_conf_color, subset=["Confidence"])

    st.dataframe(styled, use_container_width=True, hide_index=True)

    open_rows = [r for r in display_rows if r["_status"] == "OPEN"]
    closed_rows = [r for r in display_rows if r["_status"] != "OPEN"]

    st.markdown("---")
    c_act1, c_act2 = st.columns([1, 1])

    with c_act1:
        with st.expander(f"⚡ Action on Open Trade ({len(open_rows)} active)", expanded=(len(open_rows) > 0)):
            if open_rows:
                trade_opts = {
                    r["_id"]: f"#{r['_id']} | {r['Symbol']} {r['Type']} {r['Trade']} | Entry: {r['Entry Price']} | P&L: {r['P&L']} | {r['Strategy']}"
                    for r in open_rows
                }
                sel_tid = st.selectbox(
                    "Select Open Trade:",
                    options=list(trade_opts.keys()),
                    format_func=lambda tid: trade_opts[tid],
                    key=f"_rt_sel_trade_{user_id}"
                )
                sel_r = next((r for r in open_rows if r["_id"] == sel_tid), open_rows[0])
                rid = sel_r["_id"]

                c_p1, c_p2 = st.columns(2)
                with c_p1:
                    sugg_px = float(sel_r.get("_curr_price") or 0)
                    def_px = sugg_px if sugg_px > 0 else float(sel_r["_entry_price"])
                    close_px = st.number_input("Close Price (Rs)", min_value=0.0, value=def_px, step=0.05, key="_rt_cp_act")
                with c_p2:
                    close_dt = st.date_input("Close Date", value=datetime.date.today(), key="_rt_cd_act")

                c_b1, c_b2 = st.columns(2)
                with c_b1:
                    broker_val = st.text_input("Broker", value="Manual", key="_rt_brk_act")
                with c_b2:
                    close_note = st.text_input("Note (optional)", key="_rt_cn_act")

                pnl_prev = _calc_pnl(sel_r["_trade_type"], sel_r["_entry_price"], close_px, sel_r["_qty"])
                clr = "#00c853" if pnl_prev >= 0 else "#d50000"
                st.markdown(
                    f"**Preview Realized P&L:** <span style='color:{clr};font-weight:700'>{_fmt_inr(pnl_prev)}</span>",
                    unsafe_allow_html=True
                )

                b_col1, b_col2, b_col3 = st.columns(3)
                with b_col1:
                    if st.button("Close Trade", key="_rt_btn_close", type="primary", use_container_width=True):
                        try:
                            res = api_client.close_tracking(rid, close_px, close_dt.isoformat(), close_note or None)
                            st.success(f"Closed! Realized P&L = {_fmt_inr(res.get('realized_pnl'))}")
                            st.session_state.pop(f"_rt_data_{user_id}", None)
                            st.session_state.pop(f"_rt_summary_{user_id}", None)
                            st.rerun()
                        except Exception as e:
                            st.error(f"Failed: {e}")
                with b_col2:
                    if st.button("To Ledger", key="_rt_btn_totxn", use_container_width=True):
                        try:
                            res = api_client.tracking_to_transaction(rid, close_px, close_dt.isoformat(), broker=broker_val or "Manual")
                            st.success(f"Moved! P&L = {_fmt_inr(res.get('realized_pnl'))}")
                            st.session_state.pop(f"_rt_data_{user_id}", None)
                            st.session_state.pop(f"_rt_summary_{user_id}", None)
                            st.rerun()
                        except Exception as e:
                            st.error(f"Failed: {e}")
                with b_col3:
                    if st.button("Delete Trade", key="_rt_btn_del", use_container_width=True):
                        try:
                            api_client.delete_tracking(rid)
                            st.success("Deleted.")
                            st.session_state.pop(f"_rt_data_{user_id}", None)
                            st.session_state.pop(f"_rt_summary_{user_id}", None)
                            st.rerun()
                        except Exception as e:
                            st.error(f"Failed: {e}")
            else:
                st.info("No open trades available.")

    with c_act2:
        with st.expander(f"🗑️ Manage Closed & Expired Trades ({len(closed_rows)} rows)", expanded=False):
            if closed_rows:
                closed_opts = {
                    r["_id"]: f"#{r['_id']} | {r['Symbol']} {r['Type']} | {r['Status']} | P&L: {r['P&L']} | {r['Strategy']}"
                    for r in closed_rows
                }
                c_del_tid = st.selectbox(
                    "Select Closed/Expired Trade:",
                    options=list(closed_opts.keys()),
                    format_func=lambda tid: closed_opts[tid],
                    key=f"_rt_closed_del_sel_{user_id}"
                )
                if st.button("Delete Selected Record", key="_rt_btn_del_closed", type="secondary", use_container_width=True):
                    try:
                        api_client.delete_tracking(c_del_tid)
                        st.success("Record deleted.")
                        st.session_state.pop(f"_rt_data_{user_id}", None)
                        st.session_state.pop(f"_rt_summary_{user_id}", None)
                        st.rerun()
                    except Exception as e:
                        st.error(f"Failed: {e}")
            else:
                st.info("No closed or expired trades yet.")


# ---------------------------------------------------------------------------
# Manual Add Form
# ---------------------------------------------------------------------------

def _render_manual_add(user_id: int):
    st.markdown("#### Enter a manual trade or backtest previous date recommendations")

    col1, col2, col3 = st.columns(3)
    with col1:
        m_symbol = st.text_input("Symbol (NSE)", key="_rt_m_sym", placeholder="e.g. RELIANCE")
        m_itype = st.selectbox("Instrument Type", ["EQ", "CE", "PE", "FUT"], key="_rt_m_itype")
        m_ttype = st.selectbox("Trade Type", ["SELL", "BUY"], key="_rt_m_ttype")
    with col2:
        m_entry_date = st.date_input("Trade / Entry Date (can be past date)", value=datetime.date.today(), key="_rt_m_edate")
        m_entry_price = st.number_input("Entry Price (Rs)", min_value=0.0, step=0.05, key="_rt_m_eprice")
        m_qty = st.number_input("Quantity", min_value=0.0, step=1.0, key="_rt_m_qty")
    with col3:
        m_strike = st.number_input("Strike Price (0 if EQ/FUT)", min_value=0.0, step=50.0, key="_rt_m_strike")
        m_expiry = st.text_input("Expiry Date (YYYY-MM-DD, optional)", key="_rt_m_expiry", placeholder="2026-10-30")
        m_lot_size = st.number_input("Lot Size (0 if EQ)", min_value=0, step=1, key="_rt_m_lot")

    m_strat_choice = st.selectbox(
        "Strategy Category (optional - unlocks algorithmic live & historical confidence)",
        ["General Manual", "New PE", "Covered Call", "5% Intraday", "Wishlist", "Loss Recovery", "Market Screener"],
        key="_rt_m_strat_sel",
        help="Select which algorithmic model governs this trade to unlock automated confidence scoring."
    )
    strat_code_map = {
        "General Manual": "manual",
        "New PE": "new_pe",
        "Covered Call": "covered_call",
        "5% Intraday": "5pct",
        "Wishlist": "wishlist",
        "Loss Recovery": "loss_recovery",
        "Market Screener": "screener",
    }
    source_strat = strat_code_map.get(m_strat_choice, "manual")

    m_notes = st.text_area(
        "Notes (optional)",
        key="_rt_m_notes",
        height=60,
        placeholder="e.g. Backtesting May 2026 performance"
    )

    if st.button("Save Manual Trade to Tracking", key="_rt_m_submit", type="primary"):
        if not m_symbol:
            st.error("Symbol is required.")
            return
        if not m_entry_price or m_entry_price <= 0:
            st.error("Entry Price must be > 0.")
            return
        if not m_qty or m_qty <= 0:
            st.error("Quantity must be > 0.")
            return

        # Validate Expiry for F&O
        exp_clean = m_expiry.strip() if m_expiry else None
        if m_itype in ("CE", "PE", "FUT") and exp_clean:
            norm_exp = _normalize_date_str(exp_clean)
            if not norm_exp:
                st.error("Expiry Date format not recognized. Use YYYY-MM-DD (e.g. 2026-10-30).")
                return
            if norm_exp <= m_entry_date.isoformat():
                st.error(f"Expiry date ({norm_exp}) must be strictly after trade entry date ({m_entry_date.isoformat()}).")
                return
            exp_clean = norm_exp

        # If an algorithmic strategy is selected, try to fetch its current confidence score
        # and embed it in notes so it shows immediately in the Confidence column.
        conf_note_prefix = ""
        if source_strat != "manual":
            try:
                conf_items = [{
                    "id": 0,
                    "symbol": m_symbol.strip().upper(),
                    "source_strategy": source_strat,
                    "user_id": user_id,
                }]
                conf_map = api_client.get_live_confidence(conf_items)
                fetched_conf = conf_map.get("0") or conf_map.get(0)
                if fetched_conf is not None:
                    try:
                        cv = float(fetched_conf)
                        lbl = "High" if cv >= 60.0 else ("Fair" if cv >= 45.0 else "Low")
                        conf_note_prefix = f"[{m_strat_choice}] Confidence: {cv:.0f}% {lbl} | "
                    except Exception:
                        pass
            except Exception:
                pass  # Non-fatal: notes will be stored without confidence prefix

        final_notes = (conf_note_prefix + (m_notes.strip() or "")).strip() or None

        payload = {
            "user_id":         user_id,
            "source_strategy": source_strat,
            "tracking_mode":   "MANUAL",
            "symbol":          m_symbol.strip().upper(),
            "instrument_type": m_itype,
            "trade_type":      m_ttype,
            "strike_price":    float(m_strike) if m_strike else 0.0,
            "expiry_date":     exp_clean,
            "entry_date":      m_entry_date.isoformat(),
            "entry_price":     float(m_entry_price),
            "quantity":        float(m_qty),
            "lot_size":        int(m_lot_size) if m_lot_size else 0,
            "notes":           final_notes,
        }
        try:
            api_client.add_tracking(payload)
            conf_msg = f" (Confidence: {conf_note_prefix.split('Confidence:')[1].split('|')[0].strip()})" if conf_note_prefix else ""
            
            # Check if this trade was past-dated (expired immediately)
            is_past_expiry = bool(exp_clean and exp_clean < datetime.date.today().isoformat())
            if is_past_expiry:
                st.session_state["_flash_track_msg"] = {
                    "type": "info",
                    "text": f"✅ **{m_symbol.upper()} {m_itype}** saved! Note: Because its expiry date (`{exp_clean}`) is in the past, it was automatically settled/expired. Switched View Filter to **'Closed / Expired'** so you can see it below."
                }
                # Automatically switch the radio view filter so the user sees it immediately
                st.session_state[f"_rt_view_{user_id}"] = "Closed / Expired"
            else:
                st.session_state["_flash_track_msg"] = {
                    "type": "success",
                    "text": f"✅ **{m_symbol.upper()} {m_itype}** successfully added to Open Tracking!{conf_msg}"
                }
                st.session_state[f"_rt_view_{user_id}"] = "Open"

            st.session_state.pop(f"_rt_data_{user_id}", None)
            st.session_state.pop(f"_rt_summary_{user_id}", None)
            # Reset sweep so the new entry is immediately checked on next render
            st.session_state.pop(f"_rt_db_sweep_ts_{user_id}", None)
            st.rerun()
        except Exception as e:
            st.error(f"Failed to add: {e}")


# ---------------------------------------------------------------------------
# Recommendation Tracker Panel (embedded in strategy tabs)
# ---------------------------------------------------------------------------

def _safe_num(v, default: float = 0.0) -> float:
    if v in (None, "", "-", "--"):
        return default
    try:
        cleaned = str(v).replace(",", "").replace("₹", "").replace("Rs", "").strip()
        return float(cleaned)
    except Exception:
        import re
        m = re.search(r'[-+]?\d*\.?\d+', str(v))
        if m:
            try:
                return float(m.group(0))
            except Exception:
                pass
        return default

def _safe_lot(v, default: int = 1) -> int:
    if v in (None, "", "-", "--"):
        return default
    try:
        return int(float(str(v).replace(",", "").strip()))
    except Exception:
        return default


def _norm_strat(s: str) -> str:
    s = str(s or "").lower().strip()
    if s in ("new_pe", "pe_position"):
        return "new_pe"
    if s in ("covered_call", "covered_calls"):
        return "covered_call"
    return s


def render_recommendation_tracker_panel(
    user_id: int,
    recommendations: list,
    source_strategy: str,
    key_prefix: str,
    title: str = "Add to Tracking",
):
    """
    Renders a compact but always-visible tracking action panel below any
    recommendation table. The user picks from a dropdown and clicks a button.
    Data is immediately saved and the Tracking tab will show it on next visit.
    """
    if not recommendations:
        return

    # Display flash message if a trade was just tracked
    if "_flash_track_msg" in st.session_state:
        f_msg = st.session_state.pop("_flash_track_msg")
        if f_msg.get("type") == "success":
            st.success(f_msg.get("text"))
        elif f_msg.get("type") == "warning":
            st.warning(f_msg.get("text"))
        elif f_msg.get("type") == "error":
            st.error(f_msg.get("text"))

    # Always fetch active open tracked trades fresh from DB (< 15ms) to prevent stale cache issues
    open_tracked = []
    try:
        open_tracked = api_client.get_tracking(user_id, status="OPEN") or []
    except Exception:
        open_tracked = []

    tracked_sig_map = {}
    for tr in open_tracked:
        st_norm = _norm_strat(tr.get("source_strategy"))
        sym_norm = str(tr.get("symbol") or "").upper().strip()
        itype_norm = str(tr.get("instrument_type") or "EQ").upper().strip()
        strike_norm = round(float(tr.get("strike_price") or 0.0), 2)
        # Store exact 4-tuple and generic 3-tuple
        tracked_sig_map[(st_norm, sym_norm, itype_norm, strike_norm)] = tr
        tracked_sig_map[(sym_norm, itype_norm, strike_norm)] = tr
        # Fallback keys for robust cross-tab / repair matching
        tracked_sig_map[(st_norm, sym_norm)] = tr
        tracked_sig_map[(sym_norm, itype_norm)] = tr
        tracked_sig_map[sym_norm] = tr

    # Build items list safely
    items = []
    for idx, r in enumerate(recommendations):
        try:
            sym = str(r.get("symbol") or "").strip().upper()
            if not sym:
                continue

            if source_strategy == "covered_call":
                verdict = str(r.get("verdict") or "").upper()
                vote_det = str(r.get("vote_details") or "").upper()
                # Never track NEUTRAL (ineligible quantity) or LOSS (explicitly not recommended)
                if "NEUTRAL" in verdict or "NOT ENOUGH" in vote_det or "LOSS" in verdict:
                    continue
                lots_h = _safe_num(r.get("lots_available") or r.get("lots_held"), default=0.0)
                if lots_h <= 0:
                    continue

                itype, ttype = "CE", "SELL"
                strike = _safe_num(r.get("ce_strike") or r.get("strike"))
                prem   = _safe_num(r.get("ce_premium") or r.get("premium"))
                lot    = _safe_lot(r.get("lot_size"), default=1)
                qty    = lots_h * lot
                expiry = _normalize_date_str(r.get("expiry") or r.get("nearest_expiry"))
                income = _safe_num(r.get("total_income")) or (prem * qty)
                if prem == 0 and income > 0 and qty > 0:
                    prem = round(income / qty, 2)
                if strike == 0 and r.get("actionable_output"):
                    import re
                    m = re.search(r'CE\s+(\d+(?:\.\d+)?)', str(r.get("actionable_output")))
                    if m:
                        strike = _safe_num(m.group(1))
                if strike <= 0 or prem <= 0:
                    continue
                if not expiry:
                    expiry = _default_upcoming_expiry()
                label  = f"{sym} -- SELL CE {int(strike) if strike else '--'} | Prem Rs{prem:.2f} | Lot {lot} | Est Income Rs{income:,.0f}"

            elif source_strategy in ("new_pe", "pe_position"):
                itype, ttype = "PE", "SELL"
                ltp    = _safe_num(r.get("ltp") or r.get("current_price"))
                strike = _safe_num(r.get("pe_strike") or r.get("strike"))
                prem   = _safe_num(r.get("pe_premium") or r.get("premium"))
                lot    = _safe_lot(r.get("lot_size"), default=0)

                if strike == 0 and r.get("actionable_output"):
                    import re
                    m = re.search(r'PE\s+(\d+(?:\.\d+)?)', str(r.get("actionable_output")))
                    if m:
                        strike = _safe_num(m.group(1))
                if strike == 0 and ltp > 0:
                    strike = round(ltp * 0.95, -1) if ltp > 100 else round(ltp * 0.95, 1)

                if lot <= 0:
                    lot = 100 if ltp < 500 else 25
                qty = float(lot)

                if prem == 0 and ltp > 0:
                    prem = round(ltp * 0.015, 2)

                if strike <= 0 or prem <= 0:
                    continue

                expiry = _normalize_date_str(r.get("expiry"))
                income = _safe_num(r.get("total_income")) or (prem * qty)
                if not expiry:
                    expiry = _default_upcoming_expiry()
                label  = f"{sym} -- SELL PE {int(strike) if strike else '--'} | Prem Rs{prem:.2f} | Lot {lot} | Est Income Rs{income:,.0f}"

            elif source_strategy == "5pct":
                if r.get("below_min_profit") is True:
                    continue
                direction = str(r.get("direction") or "BULLISH")
                instr     = str(r.get("suggested_instrument") or "F&O")
                if instr == "Equity":
                    itype, ttype = "EQ", "BUY"
                    strike = 0.0
                    prem   = _safe_num(r.get("current_ltp") or r.get("ltp"))
                    lot    = 1
                    qty    = _safe_num(r.get("lot_size"), default=100.0)
                    expiry = None
                    target = _safe_num(r.get("target_price_5pct"))
                    if prem <= 0:
                        continue
                    label  = f"{sym} -- BUY EQ @ Rs{prem:.2f} | Target Rs{target:.2f} | {direction}"
                else:
                    raw_lbl = str(r.get("fno_contract_label") or "")
                    if "SELL CE" in raw_lbl:
                        itype = "CE"
                    elif "SELL PE" in raw_lbl:
                        itype = "PE"
                    else:
                        itype = str(r.get("fno_instrument_type") or r.get("instrument_type") or ("PE" if direction == "BULLISH" else "CE")).upper()
                    ttype  = "SELL"
                    strike = _safe_num(r.get("fno_strike") or r.get("strike"))
                    prem   = _safe_num(r.get("fno_premium") or r.get("premium"))
                    lot    = _safe_lot(r.get("lot_size"), default=1)
                    qty    = float(lot)
                    expiry = _normalize_date_str(r.get("fno_expiry") or r.get("expiry"))
                    income = _safe_num(r.get("total_income")) or (prem * qty)
                    if prem == 0 and income > 0 and qty > 0:
                        prem = round(income / qty, 2)
                    if strike <= 0 or prem <= 0:
                        continue
                    if not expiry:
                        expiry = _default_upcoming_expiry()
                    cov_pfx = ("⚠️ NAKED CE: " if not r.get("is_covered", True) else "🛡️ COVERED: ") if itype == "CE" else ""
                    label  = f"{cov_pfx}{sym} -- SELL {itype} {int(strike) if strike else '--'} ({direction}) | Prem Rs{prem:.2f} | Est Rs{income:,.0f}"

            elif source_strategy == "loss_recovery":
                verdict = str(r.get("verdict") or "")
                if "SELL_PE" in verdict:
                    itype, ttype = "PE", "SELL"
                elif "SELL_CE" in verdict:
                    itype, ttype = "CE", "SELL"
                else:
                    itype, ttype = "EQ", "SELL"

                strike = _safe_num(r.get("strike") or r.get("ce_strike") or r.get("pe_strike"))
                prem   = _safe_num(r.get("premium") or r.get("ce_premium") or r.get("pe_premium"))
                lot    = _safe_lot(r.get("lot_size"), default=1)
                qty    = _safe_num(r.get("quantity"), default=float(lot))
                expiry = _normalize_date_str(r.get("expiry"))

                # Robust extraction from actionable_output (e.g. "Sell CE 391.0 (2026-09-29) @ ₹5.9")
                act_str = str(r.get("actionable_output") or "")
                if act_str:
                    import re
                    m_st = re.search(r'(?:CE|PE)\s+(\d+(?:\.\d+)?)', act_str, re.I)
                    if m_st and strike == 0:
                        strike = _safe_num(m_st.group(1))
                    m_exp = re.search(r'\((\d{4}-\d{2}-\d{2})\)', act_str)
                    if m_exp and not expiry:
                        expiry = _normalize_date_str(m_exp.group(1))
                    m_pr = re.search(r'@\s*₹?\s*(\d+(?:\.\d+)?)', act_str)
                    if m_pr and prem == 0:
                        prem = _safe_num(m_pr.group(1))

                income = _safe_num(r.get("total_income"))
                if prem == 0 and income > 0 and qty > 0:
                    prem = round(income / qty, 2)
                if not income:
                    income = prem * qty
                if itype in ("CE", "PE", "FUT") and not expiry:
                    expiry = _default_upcoming_expiry()
                if itype == "EQ" and prem == 0:
                    prem = _safe_num(r.get("ltp"))

                cov_pfx = ("⚠️ NAKED CE: " if not r.get("is_covered", True) else "🛡️ ") if itype == "CE" else ""
                label  = f"{cov_pfx}{sym} -- {verdict} {itype} {int(strike) if strike else '--'} | Prem Rs{prem:.2f} | Est Rs{income:,.0f} | Loss {r.get('loss_pct', '--')}"

            elif source_strategy == "screener":
                signal = str(r.get("signal") or "BUY")
                itype  = "EQ"
                ttype  = "BUY" if "BUY" in signal else "SELL"
                strike = 0.0
                prem   = _safe_num(r.get("ltp"))
                lot    = 1
                qty    = 100.0
                expiry = None
                label  = f"{sym} -- {ttype} EQ @ Rs{prem:.2f} | Signal: {signal}"

            elif source_strategy == "wishlist":
                itype, ttype = "EQ", "BUY"
                strike = 0.0
                prem   = _safe_num(r.get("ltp") or r.get("current_price"))
                lot    = 1
                qty    = 1.0
                expiry = None
                verdict = str(r.get("verdict") or r.get("suggestion") or "WATCH")
                label  = f"{sym} -- {verdict} | LTP Rs{prem:.2f}"

            else:
                continue

            sig = (
                _norm_strat(source_strategy),
                sym,
                itype,
                round(strike, 2),
            )
            gen_key = (sym, itype, round(strike, 2))
            strat_sym_key = (_norm_strat(source_strategy), sym)
            sym_itype_key = (sym, itype)

            open_rec = (
                tracked_sig_map.get(sig)
                or tracked_sig_map.get(gen_key)
                or tracked_sig_map.get(strat_sym_key)
                or (tracked_sig_map.get(sym_itype_key) if itype != "EQ" else None)
                or (tracked_sig_map.get(sym) if source_strategy == "loss_recovery" else None)
            )
            is_already_tracked = bool(open_rec)
            display_label = f"✅ [TRACKED] {label}" if is_already_tracked else label

            # Quality Gate: Never track items with zero entry price or invalid F&O strikes/expiries
            if prem <= 0:
                continue
            if itype in ("CE", "PE") and strike <= 0:
                continue
            if itype in ("CE", "PE", "FUT") and not expiry:
                continue

            # Quality Gate: Confidence Cutoff Check (default 45%, or user-configured)
            r_conf = (
                r.get("confidence_score")
                or r.get("confidence")
                or r.get("confidence_pct")
                or r.get("recovery_score")
                or r.get("votes")
                or (abs(float(r.get("score"))) if r.get("score") is not None else None)
                or r.get("pop_pct")
            )
            numeric_conf = None
            if r_conf is not None:
                try:
                    import re
                    m_c = re.search(r'(\d+(?:\.\d+)?)', str(r_conf))
                    if m_c:
                        c_val = float(m_c.group(1))
                        if 0 < c_val <= 5.0: c_val = c_val * 20.0
                        numeric_conf = round(abs(c_val), 1)
                        user_cutoff = float(st.session_state.get(f"_rt_settings_{user_id}", {}).get("min_confidence_cutoff", 45.0))
                        if c_val < user_cutoff:
                            continue
                except Exception:
                    pass

            item_notes = (
                f"[{_strategy_label(source_strategy)}] Confidence: {numeric_conf:.0f}%"
                if numeric_conf is not None
                else f"[{_strategy_label(source_strategy)}]"
            )

            items.append({
                "idx":              idx,
                "label":            display_label,
                "raw_label":        label,
                "symbol":           sym,
                "instrument_type":  itype,
                "trade_type":       ttype,
                "strike_price":     strike,
                "entry_price":      prem,
                "quantity":         qty,
                "lot_size":         lot,
                "expiry_date":      expiry,
                "confidence_score": numeric_conf,
                "confidence":       numeric_conf,
                "notes":            item_notes,
                "snapshot":         _safe_json(r),
                "is_tracked":       is_already_tracked,
                "tracked_id":       open_rec.get("id") if open_rec else None,
            })
        except Exception as item_err:
            # Skip only genuinely broken items and log
            continue

    if not items:
        return

    # Automatically sync fresh recommendations to the tracking table for this user
    sync_key = f"_auto_synced_{source_strategy}_{user_id}_{len(items)}"
    if sync_key not in st.session_state:
        try:
            api_client.auto_sync_tracking(user_id, items, source_strategy)
            st.session_state[sync_key] = True
            # Invalidate cached tracking data so the tracking tab reflects new additions immediately
            st.session_state.pop(f"_rt_data_{user_id}", None)
            st.session_state.pop(f"_rt_prices_{user_id}", None)
            st.session_state.pop(f"_rt_prices_ts_{user_id}", None)
        except Exception:
            pass

    st.markdown("---")
    col_info, col_btn = st.columns([4, 1.3])
    with col_info:
        st.info(
            f"🤖 **Auto-Tracking Active:** All {len(items)} eligible recommendation(s) for **{_strategy_label(source_strategy)}** "
            f"are automatically monitored and tracked in your database. Contracts with identical symbols and expiry dates are safely deduplicated to preserve your original entry prices."
        )
    with col_btn:
        st.write("")
        if st.button("📊 Open Tracking Tab", key=f"_goto_tr_{key_prefix}_{user_id}", type="primary", use_container_width=True):
            st.session_state["_goto_tracking_tab"] = True
            st.rerun()




# ---------------------------------------------------------------------------
# Compact 1-click Track button (legacy, kept for compatibility)
# ---------------------------------------------------------------------------

def render_track_button(
    user_id: int,
    source_strategy: str,
    symbol: str,
    instrument_type: str,
    trade_type: str,
    entry_price: float,
    quantity: float,
    lot_size: int = 0,
    strike_price: float = 0.0,
    expiry_date: str = None,
    snapshot: dict = None,
    button_key: str = None,
):
    key = button_key or f"_track_{source_strategy}_{symbol}_{strike_price}_{expiry_date}"
    if st.button("Track", key=key, help=f"Track {symbol} {instrument_type} {trade_type}"):
        today_iso = datetime.date.today().isoformat()
        if instrument_type in ("CE", "PE", "FUT") and expiry_date:
            if expiry_date <= today_iso:
                st.error(f"Contract {symbol} {instrument_type} expired on {expiry_date}.")
                return

        strategy_note = f"[{_strategy_label(source_strategy)}]"
        snap_dict = snapshot or {}
        c_val = None
        for k in ("confidence_score", "confidence", "confidence_pct", "recovery_score", "votes"):
            if k in snap_dict and snap_dict[k] is not None:
                c_val = snap_dict[k]
                break
        if c_val is None and "score" in snap_dict and snap_dict["score"] is not None:
            try:
                c_val = abs(float(snap_dict["score"]))
            except Exception:
                pass
        if c_val is not None:
            try:
                c_num = float(c_val)
                if 0 < c_num <= 5.0: c_num *= 20.0
                strategy_note += f" Confidence: {c_num:.0f}%"
            except Exception:
                strategy_note += f" Confidence: {c_val}"

        payload = {
            "user_id":                user_id,
            "source_strategy":        source_strategy,
            "recommendation_snapshot": _safe_json(snapshot or {}),
            "symbol":                 symbol,
            "instrument_type":        instrument_type,
            "trade_type":             trade_type,
            "strike_price":           strike_price,
            "expiry_date":            expiry_date,
            "entry_date":             datetime.date.today().isoformat(),
            "entry_price":            float(entry_price or 0),
            "quantity":               float(quantity or 0),
            "lot_size":               lot_size,
            "notes":                  strategy_note,
        }
        try:
            result = api_client.add_tracking(payload)
            if result.get("status") == "success" or "message" in result:
                msg_txt = f"✅ Added {symbol} {instrument_type} to Tracking!"
                st.toast(msg_txt, icon="✅")
                st.session_state["_flash_track_msg"] = {
                    "type": "success",
                    "text": msg_txt
                }
                st.session_state.pop(f"_rt_data_{user_id}", None)
                st.session_state.pop(f"_rt_prices_{user_id}", None)
                st.session_state.pop(f"_rt_open_tracked_{user_id}", None)
                st.session_state["_goto_tracking_tab"] = True
                st.rerun()
            else:
                st.error(f"Unexpected response: {result}")
        except Exception as e:
            st.error(f"Failed: {e}")