"""
intraday_5pct_ui.py
=====================
Streamlit renderer for the 5% Daily Intraday Dashboard.

Usage in app.py:

    from intraday_5pct_ui import render_5pct_dashboard_tab
    with tabX:
        render_5pct_dashboard_tab(user_id=selected_user["id"])

Requires api_client.get_5pct_dashboard() (added alongside this file).
"""

from __future__ import annotations

import streamlit as st
import pandas as pd
try:
    import api_client
except ImportError:
    from frontend import api_client
import importlib
try:
    importlib.reload(api_client)
except Exception:
    pass

try:
    from recommendation_guides import render_pipeline_guide
except ImportError:
    from frontend.recommendation_guides import render_pipeline_guide

try:
    import engine_settings_ui
except ImportError:
    import frontend.engine_settings_ui as engine_settings_ui

try:
    from tracking_ui import render_recommendation_tracker_panel, render_track_button
except ImportError:
    from frontend.tracking_ui import render_recommendation_tracker_panel, render_track_button

def _fmt_inr(v) -> str:
    try:
        return f"₹{float(v):,.2f}"
    except Exception:
        return "—"


def _color_direction(val: str) -> str:
    if val == "BULLISH":
        return "color:#00c853;font-weight:800"
    if val == "BEARISH":
        return "color:#d50000;font-weight:800"
    return ""


def _color_odds(val) -> str:
    try:
        v = float(val)
        if v >= 70:
            return "color:#00c853;font-weight:700"
        if v >= 50:
            return "color:#ffd740;font-weight:700"
        return "color:#ff6d00"
    except Exception:
        return ""


def render_5pct_dashboard_tab(user_id: int) -> None:
    st.header("🎯 5% Daily Intraday Dashboard")
    st.caption(
        "Direction, target, and exact instrument to trade for a 5% intraday move — "
        "built from your Holdings + Wishlist + open F&O positions."
    )

    cache_key_raw = f"_5pct_raw_{user_id}"
    
    intraday_config = {
        "weights": [
            {
                "key": "momentum",
                "label": "Weight % (Momentum)",
                "default": 25,
                "help": "RSI (14d) & MACD momentum. Oversold (RSI ≤ 30) boosts Bullish score; Overbought (RSI ≥ 70) boosts Bearish score."
            },
            {
                "key": "range",
                "label": "Weight % (Range)",
                "default": 25,
                "help": "Statistical 2σ price range (Price vs 90d Bollinger Band). Price near the lower band indicates oversold bounce potential (Bullish); near the upper band indicates overbought exhaustion (Bearish)."
            },
            {
                "key": "trend",
                "label": "Weight % (Trend)",
                "default": 25,
                "help": "Consecutive daily move streak. Multiple consecutive DOWN days boost Bullish bounce odds; consecutive UP days boost Bearish pullback odds."
            },
            {
                "key": "seasonality",
                "label": "Weight % (Seasonal)",
                "default": 25,
                "help": "Historical monthly track record. Being in historically 'Best' performance months boosts Bullish score; historically 'Worst' months boost Bearish score."
            }
        ],
        "lookbacks": [
            {"key": "min_profit", "label": "Minimum Target Profit (₹)", "min": 5000, "max": 50000, "step": 1000, "default": 10000, "help": "Rows where expected premium income is below this threshold will be flagged in yellow."},
            {"key": "momentum",   "label": "RSI Period",      "min": 5,  "max": 30,  "default": 14, "help": "Days used for RSI calculation"},
            {"key": "range",      "label": "Std Dev Days",    "min": 30, "max": 180, "step": 30, "default": 90, "help": "Window for calculating standard deviation and mean"},
            {"key": "trend",      "label": "Streak Target",   "min": 2,  "max": 10,  "default": 3,  "help": "Days of consecutive moves to score maximum points"}
        ]
    }
    current_weights, current_lookbacks = engine_settings_ui.render_engine_settings(
        user_id, "intraday", intraday_config, expander_title="⚙️ Configuration (Weights & Time Durations)"
    )

    # ── Risk Profile selector (Fix D) ────────────────────────────────────
    _RISK_MAP = {
        "🛡️ Conservative  (1σ OTM — safest strike, thinner premium)": "conservative",
        "⚖️ Moderate      (0.5σ OTM — balanced premium)":              "moderate",
        "🔥 Aggressive    (0.25σ OTM — near ATM, fattest premium)":    "aggressive",
    }
    risk_choice = st.radio(
        "**Strike Risk Profile** — how close to spot should the SELL PE / SELL CE strike be?",
        list(_RISK_MAP.keys()),
        index=1,   # default = Moderate
        horizontal=True,
        key=f"_5pct_risk_{user_id}",
        help=(
            "Conservative: strike ~1σ below spot (old behaviour). "
            "Moderate: ~0.5σ below spot — fatter premium, more income per lot. "
            "Aggressive: ~0.25σ below spot — near ATM, highest premium but also highest assignment risk."
        ),
    )
    current_lookbacks["risk_level"] = _RISK_MAP[risk_choice]

    # Pipeline Visualizer & Factor Dynamics Guide
    render_pipeline_guide("intraday")


    top1, top2, top3 = st.columns([3, 2, 1])
    with top1:
        custom_syms = st.text_input(
            "Add custom symbols (comma-separated, optional)",
            key=f"_5pct_custom_{user_id}",
            placeholder="e.g. RELIANCE, TCS, INFY",
        )
    with top2:
        st.caption("")  # spacer
        st.caption("Auto-loads on open · refresh anytime below")
    with top3:
        st.write("")
        if st.button("🔄 Refresh Data", key=f"_5pct_refresh_{user_id}", type="primary", help="Re-fetch raw prices and indicators from broker APIs"):
            st.session_state.pop(cache_key_raw, None)
            st.rerun()

    if cache_key_raw not in st.session_state or st.session_state[cache_key_raw] is None:
        progress_placeholder = st.empty()
        
        collected_data = {
            "rows": [],
            "flagged": [],
            "skipped_count": 0,
            "pool_size": 0,
            "generated_at": ""
        }
        
        try:
            for event in api_client.stream_5pct_pool(user_id, symbols=custom_syms.strip(), weights=current_weights, lookbacks=current_lookbacks):
                ev_type = event.get("type")
                if ev_type == "init":
                    collected_data["pool_size"] = event.get("pool_size", 0)
                    collected_data["generated_at"] = event.get("generated_at", "")
                elif ev_type == "skipped":
                    collected_data["skipped_count"] += 1
                elif ev_type == "flagged":
                    collected_data["flagged"].append(event["edge"])
                elif ev_type == "edge":
                    collected_data["rows"].append(event["edge"])
                
                processed = len(collected_data["rows"]) + len(collected_data["flagged"]) + collected_data["skipped_count"]
                total = max(collected_data["pool_size"], 1)
                frac = min(1.0, processed / total)
                setups_n = len(collected_data["rows"])
                progress_placeholder.progress(
                    frac,
                    text=f"⏳ Scanning pool... {processed}/{total} processed ({setups_n} setup{'s' if setups_n != 1 else ''} found)"
                )

            collected_data["rows"].sort(key=lambda r: r.get("confidence_score", 0), reverse=True)
            st.session_state[cache_key_raw] = collected_data
            progress_placeholder.empty()
            st.rerun()
        except Exception as e:
            st.session_state.pop(cache_key_raw, None)
            progress_placeholder.empty()
            st.error(f"Could not load 5% setups: {e}")

    raw_data = st.session_state.get(cache_key_raw) or {}
    rows = raw_data.get("rows", [])
    flagged = raw_data.get("flagged", [])
    pool_size = raw_data.get("pool_size", 0)
    skipped = raw_data.get("skipped_count", 0)
    generated_at = raw_data.get("generated_at", "—")

    m1, m2, m3 = st.columns(3)
    m1.metric("Pool Scanned", pool_size)
    m2.metric("Setups Found", len(rows))
    m3.metric("⚠️ Data Errors", len(flagged))
    st.caption(f"⏱ Data fetched at {generated_at} (Scoring is live)")

    # ── Data-error banner ────────────────────────────────────────────────
    if flagged:
        with st.expander(f"⚠️ {len(flagged)} symbol(s) excluded — check Stock Master mapping", expanded=True):
            st.warning(
                "These symbols have a live price that doesn't match their own recent trading "
                "range. This almost always means the symbol is linked to the wrong ISIN in "
                "**Stock Master**. Fix the mapping there, then refresh this dashboard."
            )
            fdf = pd.DataFrame(flagged)
            fdf = fdf.rename(columns={"symbol": "Symbol", "ltp": "LTP", "message": "Issue"})
            st.dataframe(fdf[["Symbol", "LTP", "Issue"]], use_container_width=True, hide_index=True)

    st.divider()

    if not rows:
        st.info(
            "No high-confidence 5% setups found right now. This can mean the pool is empty "
            "(add holdings / wishlist symbols) or that nothing in it has enough volatility "
            "or a directional edge today."
        )
        return

    # ── Filters ──────────────────────────────────────────────────────────
    f1, f2, f3 = st.columns(3)
    dir_filter = f1.multiselect(
        "Direction", ["BULLISH", "BEARISH"], default=["BULLISH", "BEARISH"],
        key=f"_5pct_dirf_{user_id}",
    )
    inst_filter = f2.multiselect(
        "Instrument", ["F&O", "Equity"], default=["F&O", "Equity"],
        key=f"_5pct_instf_{user_id}",
    )
    min_odds = f3.slider("Min. Confidence", 0, 90, 30, step=5, key=f"_5pct_minodds_{user_id}")

    filtered = [
        r for r in rows
        if r.get("direction") in dir_filter
        and r.get("suggested_instrument") in inst_filter
        and r.get("confidence_score", 0) >= min_odds
    ]

    st.caption(
        f"📊 Displaying **{len(filtered)}** of **{len(rows)}** setups matching filters "
        f"(Min. Confidence ≥ {min_odds}% · **{pool_size - len(rows)}** stocks excluded by 5% volatility gate)"
    )

    if not filtered:
        st.info("No rows match the current filters.")
        return

    # ── Column Guide ─────────────────────────────────────────────────────
    with st.expander("📖 Column Guide — What does each column mean?", expanded=False):
        st.markdown("""
| Column | What it means | How to use it |
|--------|--------------|---------------|
| **Symbol** | Stock ticker (NSE) | — |
| **LTP** | Last Traded Price — live market price | Your entry reference |
| **Direction** | 🟢 **BULLISH** = upward momentum detected · 🔴 **BEARISH** = downward momentum | Confirms which option to SELL |
| **5% Target** | Where the stock is expected to move (±5% from LTP) | Equity trade target |
| **Conviction** | How far the current price is from its 90-day statistical average (mean) | Higher conviction = safer SELL PE/CE |
| **₹ Income** | **Premium × Lot Size** = total cash collected upfront when you SELL the option. ⚠️ = below your Min Profit target | Your instant profit if option expires worthless |
| **Confidence Score** | Weighted score 0–100 combining Momentum + Range + Trend + Seasonality | Higher = stronger setup |
| **Why** | Breakdown of the 4 scoring factors: **Momentum** (RSI/MACD), **Range** (2σ Bollinger position), **Trend** (daily streak), and **Seasonality** (monthly win-rate) | Explains exact points contributed to the direction call |
| **Instrument** | **F&O** = option contract available · **Equity** = no F&O, trade stock directly | |
| **F&O Trade** | Exact contract to execute: SELL PE (bullish) or SELL CE (bearish), strike & expiry. ⚠️ **NAKED CE** = you do NOT own the stock or future. 🛡️ **COVERED** = verified against your equity holdings or long futures. | Copy this to your broker |
| **Lot Size** | Number of shares in one F&O contract | Required to calculate premium income |
| **Option TP Range** | Buy-to-Close target — exit when premium drops to this level (half the collected premium) | Your profit-booking trigger |
| **Stop Loss** | Equity stop: exit if stock falls/rises to this level | Risk management |
| **RSI** | Relative Strength Index (0–100). **< 30** = oversold (bounce likely) · **> 70** = overbought (drop likely) | Momentum context |
| **Streak** | How many consecutive days the stock moved in the same direction | Trend persistence |
| **Corp Event** | Upcoming dividend, bonus, split within 7 days | Avoid selling options around these dates |

---

### ⚖️ The 4 Scoring Weights Explained (In "Why" & Configuration)

| Factor | What it Measures | For BULLISH (SELL PE) Setup | For BEARISH (SELL CE) Setup |
| :--- | :--- | :--- | :--- |
| **Momentum** | RSI (14d) & MACD signal | 📉 **RSI ≤ 30** (oversold bounce) + Bullish MACD | 📈 **RSI ≥ 70** (overbought pullback) + Bearish MACD |
| **Range** | Price vs 2σ Bollinger Band | 📉 **Price near Lower 2σ band** (mean-reversion bounce) | 📈 **Price near Upper 2σ band** (exhaustion cooldown) |
| **Trend** | Consecutive move streaks | 📈 **≥ 3 consecutive DOWN days** (downside exhaustion) | 📈 **≥ 3 consecutive UP days** (upside exhaustion) |
| **Seasonality** | Historical monthly win-rate | 📈 Stock is in its historically **"Best"** calendar month | 📉 Stock is in its historically **"Worst"** calendar month |

---

### 🔍 Conviction Labels Explained

| Label | What it means | What to do |
|-------|--------------|-----------|
| 🔥 **DEEP OVERSOLD (>2σ)** | Price is **more than 2 standard deviations below** the 90-day mean. Statistically rare — stock is extremely cheap vs its own history. | **Highest conviction** to SELL PE. Very low probability of further drop. |
| ✅ **OVERSOLD (1–2σ)** | Price is **1 to 2 std devs below** the mean. Below average but not extreme. | **Good setup** for SELL PE. Stock is likely to recover toward the mean. |
| ⚖️ **NEAR MEAN (±1σ)** | Price is close to the 90-day average — fair value zone. | Neutral. SELL PE is okay but premium will be moderate. |
| ⚠️ **ABOVE MEAN (>1σ)** | Price is **above average** — stock is relatively expensive vs its own history. | **Caution for SELL PE.** Higher risk of a pullback toward the mean. Better for SELL CE (bearish). |

---

### 💡 Why does ₹ Income sometimes show ₹0.00 or —?
- **—** for Equity rows: no option contract available, income not applicable.
- **₹0.00**: The broker API returned `lot_size = 0` for this symbol (scrip master gap). The premium is correct — multiply it manually: `Premium × Lot Size`.
- **⚠️**: Income is real but below your **Minimum Target Profit** slider. Switch to **Aggressive** risk profile to get a nearer strike with higher premium.
""")

    # ── Main table ───────────────────────────────────────────────────────
    display_rows = []
    for r in filtered:
        income_val = r.get("total_income", 0) or 0
        below_target = r.get("below_min_profit", False)
        is_fno = r.get("suggested_instrument") == "F&O"
        # ₹ Income only meaningful for F&O (SELL PE/CE collects premium)
        income_str = (
            (_fmt_inr(income_val) + " ⚠️") if (is_fno and below_target and income_val)
            else _fmt_inr(income_val)       if (is_fno and income_val)
            else "—"
        )
        display_rows.append({
            "Symbol":           r["symbol"],
            "LTP":              _fmt_inr(r["current_ltp"]),
            "Direction":        r["direction"],
            "5% Target":        _fmt_inr(r["target_price_5pct"]),
            "Conviction":       r.get("conviction", "—"),
            "₹ Income":         income_str,
            # Fix: format confidence as 1-decimal string to avoid pandas float zeros
            "Score":            f"{float(r.get('confidence_score', 0)):.1f}",
            "Why":              r["why"],
            "Instrument":       r["suggested_instrument"],
            "F&O Trade":        r.get("fno_contract_label", "—") if is_fno else "—",
            "Lot Size":         r.get("lot_size", "—") if is_fno else "—",
            "Option TP Range":  r.get("fno_take_profit_range", "—") if is_fno else "—",
            "Stop Loss":        _fmt_inr(r["stop_loss"]),
            "RSI":              f"{float(r.get('rsi', 0)):.1f}",
            "Streak":           r["streak"],
            "Corp Event":       r.get("corp_event") or "—",
        })


    disp = pd.DataFrame(display_rows)

    def _color_conviction(val: str) -> str:
        if "DEEP OVERSOLD" in val:  return "color:#00c853;font-weight:800"
        if "OVERSOLD" in val:       return "color:#69f0ae;font-weight:700"
        if "ABOVE MEAN" in val:     return "color:#ff6d00;font-weight:700"
        return ""

    def _color_income_warn(val: str) -> str:
        return "color:#ffd740;font-weight:700" if "⚠️" in str(val) else ""

    def _color_fno_trade(val: str) -> str:
        s = str(val)
        if "NAKED CE" in s:
            return "color:#ff5252;font-weight:700"
        if "PARTIAL" in s:
            return "color:#ffa726;font-weight:700"
        if "COVERED" in s:
            return "color:#00c853;font-weight:700"
        return ""

    def _color_score(val: str) -> str:
        try:
            v = float(val)
            if v >= 70: return "color:#00c853;font-weight:700"
            if v >= 50: return "color:#ffd740;font-weight:700"
            return "color:#ff6d00"
        except Exception:
            return ""

    try:
        styled = disp.style
        styled = styled.map(_color_direction,   subset=["Direction"])
        styled = styled.map(_color_score,       subset=["Score"])
        styled = styled.map(_color_conviction,  subset=["Conviction"])
        styled = styled.map(_color_income_warn, subset=["₹ Income"])
        styled = styled.map(_color_fno_trade,   subset=["F&O Trade"])
    except AttributeError:
        styled = disp.style
        styled = styled.applymap(_color_direction,   subset=["Direction"])
        styled = styled.applymap(_color_score,       subset=["Score"])
        styled = styled.applymap(_color_conviction,  subset=["Conviction"])
        styled = styled.applymap(_color_income_warn, subset=["₹ Income"])
        styled = styled.applymap(_color_fno_trade,   subset=["F&O Trade"])

    st.dataframe(styled, use_container_width=True, hide_index=True)

    # Legend
    st.caption(
        "💡 **Equity:** buy at LTP, sell at 5% Target, stop at Stop Loss.  "
        "**F&O:** SELL the listed PE/CE to collect credit premium — "
        "buy-to-close when premium halves (take-profit) or doubles (stop-loss). "
        "⚠️ in ₹ Income = below your Min Profit target. "
        "⚠️ **NAKED CE** = you do not hold the stock or future. 🛡️ **COVERED** = backed by stock or long future."
    )

    # ── Track This Panel ─────────────────────────────────────────────────
    render_recommendation_tracker_panel(
        user_id=user_id,
        recommendations=filtered,
        source_strategy="5pct",
        key_prefix=f"5pct_track_{user_id}",
        title="📌 Add 5% Intraday Setup to Tracking",
    )

    # ── Per-row detail expanders ─────────────────────────────────────────
    st.markdown("#### 📋 Trade Cards")
    with st.expander("📈 Trade Card", expanded=True):
        for r in filtered:
            icon = "🟢" if r["direction"] == "BULLISH" else "🔴"
            income_val = r.get("total_income", 0) or 0
            below_target = r.get("below_min_profit", False)
            with st.expander(f"{icon} {r['symbol']} — {r['direction']} — Score {float(r.get('confidence_score',0)):.1f}"):
                c1, c2, c3 = st.columns(3)
                c1.metric("Current LTP", _fmt_inr(r["current_ltp"]))
                c2.metric("5% Target", _fmt_inr(r["target_price_5pct"]))
                c3.metric("Stop Loss", _fmt_inr(r["stop_loss"]))

                # Conviction + Income row
                d1, d2, d3 = st.columns(3)
                d1.metric("Conviction", r.get("conviction", "—"))
                d2.metric("Expected Income", _fmt_inr(income_val) if income_val else "—")
                d3.metric("Risk Profile", r.get("risk_level", "moderate").capitalize())

                if below_target:
                    min_req = r.get("min_profit_required", 10000)
                    st.warning(
                        f"⚠️ Income ₹{income_val:,.0f} is below your minimum profit target of ₹{min_req:,.0f}. "
                        "Consider switching to **Aggressive** risk profile to get a nearer strike with fatter premium."
                    )

                st.markdown(f"**Why:** {r['why']}")
                if r.get("corp_event"):
                    st.markdown(f"📅 **Catalyst:** {r['corp_event']}")
                if r["suggested_instrument"] == "F&O":
                    if r.get("direction") == "BEARISH":
                        cov_warn = r.get("coverage_warning")
                        if cov_warn:
                            if "PARTIAL" in r.get("coverage_status", ""):
                                st.warning(cov_warn)
                            else:
                                st.error(cov_warn)
                        elif r.get("coverage_badge") and r.get("coverage_badge") != "—":
                            st.info(f"{r.get('coverage_badge')} verified against your portfolio.")
                    st.success(
                        f"**F&O Trade:** {r.get('fno_contract_label','—')}  \n"
                        f"**Take-profit range:** {r.get('fno_take_profit_range','—')}"
                    )
                    # ── Track button ──────────────────────────────────────────
                    direction = r.get("direction", "BULLISH")
                    itype = "PE" if direction == "BULLISH" else "CE"
                    trade_type = "SELL"
                    expiry_raw = r.get("fno_expiry") or r.get("expiry") or None
                    expiry_iso = None
                    if expiry_raw and expiry_raw != "—":
                        import datetime as _dt
                        for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y"):
                            try:
                                expiry_iso = _dt.datetime.strptime(str(expiry_raw)[:11].strip(), fmt).strftime("%Y-%m-%d")
                                break
                            except Exception:
                                pass
                    render_track_button(
                        user_id=user_id,
                        source_strategy="5pct",
                        symbol=r.get("symbol", ""),
                        instrument_type=itype,
                        trade_type=trade_type,
                        entry_price=float(r.get("fno_premium") or r.get("total_income") or 0),
                        quantity=float(r.get("lot_size") or 1),
                        lot_size=int(r.get("lot_size") or 0),
                        strike_price=float(r.get("fno_strike") or 0),
                        expiry_date=expiry_iso,
                        snapshot=r,
                        button_key=f"_track_5pct_{user_id}_{r.get('symbol')}_{itype}",
                    )

                else:
                    direction = r.get("direction", "BULLISH")
                    trade_type = "BUY" if direction == "BULLISH" else "SELL"
                    st.info(
                        f"📊 **Equity Trade:** {trade_type} shares @ {_fmt_inr(r['current_ltp'])}  \n"
                        f"**Target (±5%):** {_fmt_inr(r['target_price_5pct'])} | **Stop Loss:** {_fmt_inr(r['stop_loss'])}"
                    )
                    render_track_button(
                        user_id=user_id,
                        source_strategy="5pct",
                        symbol=r.get("symbol", ""),
                        instrument_type="EQ",
                        trade_type=trade_type,
                        entry_price=float(r.get("current_ltp") or 0),
                        quantity=1,
                        lot_size=1,
                        strike_price=0.0,
                        expiry_date=None,
                        snapshot=r,
                        button_key=f"_track_5pct_eq_{user_id}_{r.get('symbol')}",
                    )


    # ── Historical Features Expander ─────────────────────────────────────────
    st.markdown("#### 🕒 Historical Features & Rolling Data")
    with st.expander("📈 Historical Data", expanded=False):
        st.caption("View day-wise rolling features for a specific symbol.")
        
        with st.expander("📖 Column Guide (Detailed Formulas & Factors)", expanded=False):
            st.markdown("""
### I. Technical & Statistical Indicators (Calculated from Past Price Action)

**Raw Data**
- **Open, High, Low, Close**: Fetched directly from the 5Paisa historical data API.

**Technical Indicators**
- **rsi (Relative Strength Index)**: 
  - *Formula*: `100 - [100 / (1 + (Average Gain / Average Loss))]` over a 14-day lookback.
  - *Favorable*: <30 implies oversold (potential bounce), >70 implies overbought (potential pullback).
- **macd**: 
  - *Formula*: `12-Period EMA - 26-Period EMA`
  - *Favorable*: Crossover above signal line (BULLISH) or below (BEARISH).
- **macd_signal_line**: 
  - *Formula*: `9-day EMA of the MACD`.
- **macd_signal**: 
  - *Logic*: `IF (MACD > Signal Line) THEN "BULLISH" ELSE "BEARISH"`.

**Statistical Features**
- **mean**: 
  - *Formula*: `(Sum of Close prices over last 90 periods) / 90`.
- **std_dev (Standard Deviation)**: 
  - *Formula*: `√[ Σ(Close - Mean)² / (N - 1) ]` over a 90-day window.
- **volatility_pct**: 
  - *Formula*: `(std_dev / Close) * 100`. 
  - *Favorable*: Higher percentages (>2-3%) mean the stock is capable of making a 5% intraday move.

**Trend & Seasonality**
- **trend_streak / trend_direction**: 
  - *Logic*: `IF(Close > Previous Close) THEN "UP" ELSE "DOWN"`. Counts consecutive days of the same direction.
- **seasonal_rank**: 
  - *Logic*: Ranks 12 calendar months from historically highest performing (1) to lowest (12) over 10 years. `best` means top tier, `worst` means bottom tier.

---

### II. Real-World Catalysts (The True Drivers of a 5% Move)
*Note: Technicals screen setups, but these real-world events drive the actual price movement. They can be integrated as data points:*

- **Breaking News / Earnings (Fetched)**: 
  - *Data Point*: `has_earnings_today` (Boolean) or `news_sentiment` (-1.0 to 1.0). Fetched via financial news APIs.
- **Macroeconomic Events (Fetched)**: 
  - *Data Point*: `is_fed_meeting` or `is_cpi_day`. Fetched via economic calendar APIs.
- **Institutional Buying/Selling (Fetched/Calculated)**: 

            """)
        
        avail_symbols = [r["symbol"] for r in filtered]
        if not avail_symbols:
            st.info("No symbols available in current filter to show history.")
        else:
            c1, c2 = st.columns(2)
            sel_symbol = c1.selectbox("Select Symbol", options=avail_symbols, key=f"_5pct_hist_sym_{user_id}")
            days_back = c2.selectbox("Days Back", options=[30, 60, 90], index=0, key=f"_5pct_hist_days_{user_id}")
            
            if st.button("Fetch History", key=f"_5pct_hist_btn_{user_id}"):
                with st.spinner(f"Fetching history for {sel_symbol}..."):
                    try:
                        hist_data = api_client.get_intraday_5pct_history(sel_symbol, days_back=days_back)
                        if hist_data:
                            hdf = pd.DataFrame(hist_data)
                            st.dataframe(hdf, use_container_width=True, hide_index=True)
                            
                            st.markdown("##### Close & RSI Trend")
                            chart_df = hdf.set_index("Date")[["Close", "rsi"]]
                            st.line_chart(chart_df)
                        else:
                            st.warning(f"No historical data available for {sel_symbol}.")
                    except Exception as e:
                        st.error(f"Error fetching history: {e}")