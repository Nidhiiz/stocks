"""
screener_ui.py
Renders the dedicated market screener tables for Buy and Sell signals using the Unified Pipeline.
"""
import streamlit as st
import datetime
import pandas as pd
import requests

import json
try:
    from tracking_ui import render_recommendation_tracker_panel
except ImportError:
    from frontend.tracking_ui import render_recommendation_tracker_panel
try:
    from recommendation_guides import render_pipeline_guide
except ImportError:
    from frontend.recommendation_guides import render_pipeline_guide

try:
    import engine_settings_ui
except ImportError:
    import frontend.engine_settings_ui as engine_settings_ui

API_BASE = "http://127.0.0.1:8001/api/v1"

def get_screener_data(user_id: int, current_weights: dict, current_lookbacks: dict):
    params = {
        "user_id": user_id,
        "weights_json": json.dumps(current_weights),
        "lookbacks_json": json.dumps(current_lookbacks)
    }
    url = f"{API_BASE}/screener/stream/all"
    with requests.get(url, params=params, stream=True) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line:
                yield json.loads(line.decode('utf-8'))

def _ss_get(key, default=None):
    return st.session_state.get(key, default)

def _ss_set(key, value):
    st.session_state[key] = value

def _fmt_inr(v) -> str:
    try:
        return f"₹{float(v):,.2f}"
    except Exception:
        return "—"

def _fmt_dec(v, default="—") -> str:
    if v is None or str(v).strip() in ("", "None", "nan", "—", "--"):
        return default
    try:
        return f"{float(v):.1f}"
    except Exception:
        return str(v)

def render_screener_tab(user_id: int):
    """
    Renders the market screener for both BUY and SELL.
    """
    st.header(f"Equity Screener (Buy & Sell)")
    
    screener_config = {
        "weights": [
            {"key": "rsi", "label": "RSI Weight", "default": 33, "help": "RSI momentum indicator weight (oversold entry vs overbought exit)."},
            {"key": "macd", "label": "MACD Weight", "default": 33, "help": "MACD trend confirmation and bullish/bearish crossover weight."},
            {"key": "range", "label": "Range Weight", "default": 34, "help": "Statistical 2σ price range weight (mean-reversion bounce from extreme bands)."}
        ],
        "lookbacks": [
            {"key": "min_profit", "label": "Minimum Target Profit (₹)", "min": 5000, "max": 50000, "step": 1000, "default": 10000, "help": "Filters out setups where expected absolute profit is less than this."},
            {"key": "rsi_period", "label": "RSI Period", "min": 5, "max": 30, "default": 14, "help": "Days used for RSI calculation."}
        ]
    }
    current_weights, current_lookbacks = engine_settings_ui.render_engine_settings(
        user_id, "screener", screener_config, expander_title="⚙️ Screener Configuration"
    )
    
    # Pipeline Visualizer & Factor Dynamics Guide
    render_pipeline_guide("screener")
    
    st.caption("Scans previously traded stocks + wishlist for optimal equity setups.")
    
    buy_data_key = f"screener_data_ALL_{user_id}"
    time_key = f"screener_ts_{user_id}"
    
    cached_data = _ss_get(buy_data_key)
    last_loaded = _ss_get(time_key)
    
    col_btn, col_time = st.columns([2, 3])
    with col_btn:
        run_clicked = st.button("🔄 Run Equity Scan", type="primary", key="run_screener")
    with col_time:
        if last_loaded:
            st.caption(f"⏱ Last scanned: **{last_loaded}**")
            
    if run_clicked:
        _ss_set(buy_data_key, [])
        progress_placeholder = st.empty()
        table_placeholder = st.empty()
        try:
            pool_size = 0
            for event in get_screener_data(user_id, current_weights, current_lookbacks):
                if event.get("type") == "init":
                    pool_size = event.get("pool_size", 0)
                elif event.get("type") == "row":
                    _ss_get(buy_data_key).append(event["data"])
                    _ss_get(buy_data_key).sort(key=lambda x: x.get("score", 0), reverse=True)
                
                processed = len(_ss_get(buy_data_key))
                with progress_placeholder.container():
                    st.info(f"⏳ Scanning equity setups... {processed} valid setups found so far")
                
                if _ss_get(buy_data_key):
                    df_disp = pd.DataFrame([{
                        "Symbol": r.get("symbol"),
                        "LTP": _fmt_inr(r.get("ltp")),
                        "Score": _fmt_dec(r.get("score"), default="0.0"),
                        "Signal": r.get("signal")
                    } for r in _ss_get(buy_data_key)])
                    table_placeholder.dataframe(df_disp, use_container_width=True, hide_index=True)
                    
            progress_placeholder.empty()
            table_placeholder.empty()
            _ss_set(time_key, datetime.datetime.now().strftime("%H:%M:%S"))
            st.rerun()
        except Exception as e:
            st.error(f"Failed: {e}")
                
    if cached_data is None:
        st.info("Click **Run Equity Scan** to discover setups.")
        return
        
    def _color_signal(val):
        if "STRONG BUY" in val: return "color:#00c853;font-weight:bold"
        if val == "BUY": return "color:#4caf50;font-weight:bold"
        if "STRONG SELL" in val: return "color:#d50000;font-weight:bold"
        if val == "SELL": return "color:#ff5252;font-weight:bold"
        if "NEUTRAL" in val: return "color:#9e9e9e"
        return ""

    def render_unified_screener_table(data):
        if not data:
            st.warning(f"No setups found. Click '🔄 Run Equity Scan' above to scan your pool.")
            return

        c_filt1, c_filt2, c_filt3 = st.columns([2, 1.5, 2])
        with c_filt1:
            sym_search = st.text_input("🔍 Filter Symbol", "", key="screener_sym_search", placeholder="e.g. BAYERCROP, TCS")
        with c_filt2:
            signal_choice = st.selectbox("Signal", ["All", "BUY (Inc. Strong)", "SELL (Inc. Strong)", "NEUTRAL"], key="screener_sig_filter")
        with c_filt3:
            min_score = st.slider("Min Absolute Score (|Score|)", min_value=0, max_value=80, value=0, step=5, key="screener_min_score", help="Filters by signal conviction magnitude |Score|. 0 shows all setups (including BUY with +score and SELL with -score). To view only BUY setups, select Signal = 'BUY (Inc. Strong)'.")

        filtered_data = []
        for r in data:
            sym = str(r.get("symbol", "")).upper()
            sig = str(r.get("signal", "")).upper()
            score_val = abs(float(r.get("score", 0) or 0))

            if sym_search and sym_search.strip().upper() not in sym:
                continue
            if signal_choice == "BUY (Inc. Strong)" and "BUY" not in sig:
                continue
            if signal_choice == "SELL (Inc. Strong)" and "SELL" not in sig:
                continue
            if signal_choice == "NEUTRAL" and "NEUTRAL" not in sig:
                continue
            if score_val < min_score:
                continue
            filtered_data.append(r)

        st.caption(f"Displaying {len(filtered_data)} of {len(data)} equity setups matching filters (Min Absolute Score ≥ {min_score}).")

        if not filtered_data:
            st.warning("No setups match the selected filter criteria. Try lowering the Min Absolute Score slider.")
            return

        display_data = []
        for i, r in enumerate(filtered_data):
            signal_text = r.get("signal")
            if signal_text == "STRONG BUY": signal_text = "🟢 STRONG BUY"
            elif signal_text == "BUY": signal_text = "🟢 BUY"
            elif signal_text == "STRONG SELL": signal_text = "🔴 STRONG SELL"
            elif signal_text == "SELL": signal_text = "🔴 SELL"
            elif signal_text == "NEUTRAL": signal_text = "⚪ NEUTRAL"
            
            display_data.append({
                "Rank": i + 1,
                "Symbol": r.get("symbol"),
                "LTP": _fmt_inr(r.get("ltp")),
                "RSI": _fmt_dec(r.get("rsi"), default="—"),
                "MACD": r.get("macd_signal"),
                "52W Range %": r.get("range_pct"),
                "Pivot": _fmt_inr(r.get("pivot")) if r.get("pivot") else "—",
                "Support": _fmt_inr(r.get("support_1")) if r.get("support_1") else "—",
                "Resistance": _fmt_inr(r.get("resistance_1")) if r.get("resistance_1") else "—",
                "Score": _fmt_dec(r.get("score"), default="0.0"),
                "Signal": signal_text,
                "Actionable Trade": r.get("action")
            })
            
        df = pd.DataFrame(display_data)
        
        try:
            styled_df = df.style.map(_color_signal, subset=["Signal"])
        except AttributeError:
            styled_df = df.style.applymap(_color_signal, subset=["Signal"])
            
        st.dataframe(styled_df, use_container_width=True, hide_index=True)

    st.subheader("Top Setups 🎯")
    render_unified_screener_table(cached_data)

    # ── Track This Panel ─────────────────────────────────────────────────
    render_recommendation_tracker_panel(
        user_id=user_id,
        recommendations=cached_data,
        source_strategy="screener",
        key_prefix=f"scr_track_{user_id}",
        title="📌 Add Screener Setup to Tracking",
    )
