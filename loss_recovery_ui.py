"""
loss_recovery_ui.py
Renders the Loss Recovery Tab (Multi-Stage P&L & Cost-Basis Repair).
"""
import streamlit as st
import pandas as pd
import frontend.api_client as api_client
import datetime
import frontend.engine_settings_ui as engine_settings_ui
import json
from tracking_ui import render_recommendation_tracker_panel, render_track_button
try:
    from recommendation_guides import render_pipeline_guide
except ImportError:
    from frontend.recommendation_guides import render_pipeline_guide

def _fmt_inr(v) -> str:
    try:
        return f"₹{float(v):,.2f}"
    except Exception:
        return "—"

def _color_pnl(val):
    try:
        v = float(str(val).replace('₹', '').replace(',', ''))
        if v < 0:
            return "color:#d50000;font-weight:bold"
    except:
        pass
    return ""
    
def _color_verdict(val: str) -> str:
    try:
        val = str(val)
        if "Uncovered" in val or "Naked" in val or "NAKED" in val: return "color:#ff5252;font-weight:800" # Bright Red Alert
        if "SELL_PE" in val: return "color:#00c853;font-weight:800" # Green
        if "SQUARE_OFF" in val: return "color:#d50000;font-weight:800" # Red
        if "SELL_CE" in val: return "color:#00c853;font-weight:800" if "Covered" in val else "color:#fbc02d;font-weight:800"
        if "BUYBACK" in val or "TENDER" in val: return "color:#00e5ff;font-weight:800" # Cyan
        if "PAUSE" in val or "FREEZE" in val: return "color:#ff9800;font-weight:800" # Amber
        if "HOLD" in val: return "color:#757575" # Grey
    except:
        pass
    return ""

def render_loss_recovery_tab(user_id: int):
    st.header("Loss Recovery & Cost-Basis Repair")
    
    loss_recovery_config = {
        "weights": [
            {"key": "loss_cutoff_pct", "label": "Critical Loss Cutoff (%)", "min": 15, "max": 50, "step": 5, "default": 25, "help": "Drawdown % threshold beyond which a position is considered in critical loss requiring repair."},
            {"key": "repair_iv", "label": "Min IV for PE Repair (%)", "min": 20, "max": 60, "step": 5, "default": 40, "help": "Minimum Implied Volatility required to ensure selling repair options yields sufficient premium income."}
        ],
        "lookbacks": [
            {"key": "min_profit", "label": "Minimum Target Profit (₹)", "min": 1000, "max": 50000, "step": 1000, "default": 5000, "help": "Filters out recovery setups where expected premium income is less than this."},
            {"key": "min_loss", "label": "Minimum Loss Threshold (₹)", "min": 1000, "max": 50000, "step": 1000, "default": 5000, "help": "Minimum unrealized loss before recommending a recovery trade."},
            {"key": "min_days", "label": "Minimum Holding Days", "min": 0, "max": 180, "step": 15, "default": 0, "help": "Minimum number of days the stock has been held."}
        ]
    }
    current_weights, current_lookbacks = engine_settings_ui.render_engine_settings(
        user_id, "loss_recovery", loss_recovery_config, expander_title="⚙️ Loss Recovery Configuration"
    )

    # ── Risk Profile selector ────────────────────────────────────
    _RISK_MAP = {
        "🛡️ Conservative  (1σ OTM — safest strike, thinner premium)": "conservative",
        "⚖️ Moderate      (0.5σ OTM — balanced premium)":              "moderate",
        "🔥 Aggressive    (0.25σ OTM — near ATM, fattest premium)":    "aggressive",
    }
    risk_choice = st.radio(
        "**Strike Risk Profile** — how close to spot should the repair strike be?",
        list(_RISK_MAP.keys()),
        index=1,
        horizontal=True,
        key=f"_lr_risk_{user_id}",
        help=(
            "Conservative: strike ~1σ OTM — safest strike, thinner premium. "
            "Moderate: ~0.5σ OTM — balanced premium income per lot. "
            "Aggressive: ~0.25σ OTM — near ATM, highest premium collected to repair loss faster."
        ),
    )
    current_lookbacks["risk_level"] = _RISK_MAP[risk_choice]
    
    # Pipeline Visualizer & Strategy Rules Guide
    render_pipeline_guide("loss_recovery")

    with st.expander("📖 Column & Repair Decision Guide (CA Impact & Rules Explained)", expanded=False):
        st.markdown(r"""
        #### 🎯 How Does Loss Recovery Work for Held Positions?
        This module scans your active underwater equity holdings and open F&O positions to recommend repair strategies based on statistical deviation, IV, and **Upcoming Corporate Actions**:

        | Strategy / Verdict | Trigger Condition & Rationale | Recommended Action |
        | :--- | :--- | :--- |
        | **🎯 TENDER IN BUYBACK** | Company announced a tender offer buyback at a premium above CMP. | **Do NOT cut loss in market.** Tender shares in the corporate buyback to exit at the higher offer price. |
        | **⏸️ FREEZE (RESULTS SOON)** | Quarterly Results / Earnings are due within $\le 7$ days. High IV is binary event risk. | **Do NOT write repair options.** Postpone selling PEs or CEs until after earnings to avoid getting caught in a gap-down trap. |
        | **✅ COST-BASIS REPAIR (SELL PE)** | Stock is deeply oversold ($\text{RSI} < 30$) with elevated IV ($\ge 40\%$) and no imminent earnings. | Sell an OTM cash-secured Put to collect upfront cash premium (`₹ Income`), directly lowering your effective cost basis. If a dividend is approaching, the strike is automatically calculated below the ex-dividend spot. |
        | **⚠️ SELL CE (Covered Call)** | Small loss with neutral/low IV on an equity holding you own $\ge 1$ lot of. | Sell an OTM Covered Call to generate immediate income while waiting for price recovery. |
        | **🔴 SQUARE OFF (CUT LOSS)** | Severe loss exceeds your Critical Cutoff threshold (default -25%) with no technical repair setup, or F&O derivative has $\le 5$ DTE. | Exit the position in your broker terminal to prevent catastrophic capital erosion. |

        ---

        #### 📋 Table Columns Explained:
        | Column | What it means | How to use it |
        | :--- | :--- | :--- |
        | **Symbol / Type** | Equity ticker or F&O contract | Identifies the losing position. |
        | **Unrealized P&L** | Current net loss amount | Total paper loss in ₹. |
        | **Loss %** | Signed drawdown % | Percentage decline against your original cost basis. |
        | **Days Held** | Holding duration | Days since acquisition or trade entry. |
        | **RSI / IV %** | Technical momentum & Implied Volatility | Key criteria for selecting between Call writing, Put repair, or freezing. |
        | **₹ Income** | Immediate cash collected upfront | Cash premium (`Premium × Lot Size`) credited on repair trades. |
        | **⚡ CA & Impact** | Upcoming Corporate Action | Warns of imminent Results (volatility freeze), Cash Dividends (direct bank recovery credit), or Buyback offers. |
        | **Recommended Strategy** | Primary repair verdict | Personalized recovery action. |
        | **Actionable Output** | Exact contract/order instructions | Copy this strike/expiry into your broker terminal. |
        """)
    
    st.caption("Identifies loss positions (>₹5k) and suggests F&O repair or square-off strategies.")
    
    cache_key = f"_lr_{user_id}"
    time_key = f"_lr_ts_{user_id}"
    
    col_btn, col_time = st.columns([2, 3])
    with col_btn:
        if st.button("🔄 Check Positions", type="primary", key="btn_refresh_lr"):
            st.session_state.pop(cache_key, None)
    with col_time:
        if time_key in st.session_state:
            st.caption(f"⏱ Last checked: **{st.session_state[time_key]}**")
            
    # Always fetch if not cached (on-demand / TTL=60s can be handled by just caching it)
    if cache_key not in st.session_state:
        progress_placeholder = st.empty()
        accumulated_rows = []
        try:
            pool_size = 0
            for event in api_client.stream_loss_recovery(user_id, current_weights, current_lookbacks):
                if event["type"] == "init":
                    pool_size = max(1, event.get("pool_size", 1))
                elif event["type"] == "row":
                    accumulated_rows.append(event["data"])
                    accumulated_rows.sort(key=lambda x: x.get("recovery_score", 0), reverse=True)
                
                processed = len(accumulated_rows)
                progress_placeholder.info(f"⏳ Analyzing portfolio for losses... {processed} valid recovery setups found so far")
            
            st.session_state[cache_key] = accumulated_rows
            st.session_state[time_key] = datetime.datetime.now().strftime("%H:%M:%S")
            progress_placeholder.empty()
            st.rerun()
        except Exception as e:
            st.error(f"Failed to analyze loss recovery: {e}")
            st.session_state.pop(cache_key, None)
        finally:
            progress_placeholder.empty()
                
    data = st.session_state.get(cache_key, [])
    
    if not data:
        st.success("🎉 No deep loss positions requiring repair found!")
        return
        
    display_data = []
    min_profit = float(current_lookbacks.get("min_profit", 10000))
    
    for r in data:
        verdict_str = r.get("verdict")
        if verdict_str == "SELL_PE": verdict_str = "✅ COST-BASIS REPAIR (SELL PE)"
        elif verdict_str == "SQUARE_OFF": verdict_str = "🔴 SQUARE OFF (CUT LOSS)"
        elif verdict_str == "SELL_CE":
            act_s = str(r.get("actionable_output") or "")
            if r.get("is_covered") is False or "NAKED" in act_s or "Partial" in act_s:
                verdict_str = "⚠️ SELL CE (Uncovered / Naked Warning)"
            else:
                verdict_str = "🛡️ SELL CE (Covered Call)"
        elif verdict_str == "TENDER_BUYBACK": verdict_str = "🎯 TENDER IN BUYBACK"
        elif verdict_str == "PAUSE_REPAIR": verdict_str = "⏸️ FREEZE (RESULTS SOON)"
        elif verdict_str == "HOLD": verdict_str = "⏸️ HOLD (DO NOTHING)"
        
        income_val = r.get("total_income", 0) or 0
        below_target = income_val > 0 and income_val < min_profit
        is_fno_repair = r.get("verdict") in ("SELL_PE", "SELL_CE")
        
        income_str = (
            (_fmt_inr(income_val) + " ⚠️") if (is_fno_repair and below_target)
            else _fmt_inr(income_val)       if (is_fno_repair and income_val)
            else "—"
        )
        
        display_data.append({
            "Symbol": r.get("symbol"),
            "Type": str(r.get("type", "EQUITY")).replace("FNO_", ""),
            "Unrealized P&L": _fmt_inr(r.get("pnl")),
            "Loss %": r.get("loss_pct"),
            "Days Held": r.get("holding_days"),
            "RSI": r.get("rsi"),
            "IV %": r.get("iv"),
            "Lot Size": int(r.get("lot_size", 0)) if r.get("lot_size") else "-",
            "₹ Income": income_str,
            "⚡ CA & Impact": r.get("ca_alert", "—"),
            "Recommended Strategy": verdict_str,
            "Why?": r.get("repair_math"),
            "Actionable Output": r.get("actionable_output")
        })
        
    df = pd.DataFrame(display_data)
    
    try:
        styled = df.style \
            .map(_color_verdict, subset=["Recommended Strategy"]) \
            .map(_color_pnl, subset=["Unrealized P&L"])
    except AttributeError:
        styled = df.style \
            .applymap(_color_verdict, subset=["Recommended Strategy"]) \
            .applymap(_color_pnl, subset=["Unrealized P&L"])
        
    st.dataframe(styled, use_container_width=True, hide_index=True)
    
    with st.expander("Why? (Deep Dive)", expanded=False):
        st.markdown("Detailed reasoning for repair strategies:")
        for r in data:
            st.markdown(f"**{r.get('symbol')}** (Loss: {r.get('loss_pct')}): {r.get('repair_math')}")

    # ── Track Repair Recommendations ──────────────────────────────────────────
    render_recommendation_tracker_panel(
        user_id=user_id,
        recommendations=data,
        source_strategy="loss_recovery",
        key_prefix=f"lr_track_{user_id}",
        title="📌 Add Loss Recovery Setup to Tracking",
    )
