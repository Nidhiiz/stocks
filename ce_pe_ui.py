"""
ce_pe_ui.py
===========
Streamlit renderer for Covered Call and New Position PE tabs,
implementing the Unified Data Pipeline architecture.
"""
import streamlit as st
import pandas as pd
import frontend.api_client as api_client
import frontend.engine_settings_ui as engine_settings_ui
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

def _color_verdict(val: str) -> str:
    val_s = str(val)
    if "SELL_CE" in val_s or "SELL_PE" in val_s:
        return "color:#00c853;font-weight:800"
    if "AVOID" in val_s or "NEUTRAL" in val_s:
        return "color:#757575;font-weight:500"
    if "EARNINGS" in val_s or "FREEZE" in val_s or "WATCH" in val_s:
        return "color:#ff9800;font-weight:800"
    if "LOSS" in val_s or "DATA_ERROR" in val_s:
        return "color:#d50000;font-weight:800"
    return ""

def render_covered_call_tab(user_id: int):
    st.subheader("Covered Call Opportunities")
    covered_call_config = {
        "weights": [
            {"key": "profit_weight", "label": "Profit Weight", "default": 25, "help": "Rewards holdings with higher unrealized profit (≥5% gets max score), ensuring covered calls are sold on green positions."},
            {"key": "near_high_weight", "label": "Near-High Weight", "default": 20, "help": "Rewards stocks trading close (<5%) to multi-timeframe resistance peaks (52W, 6M, 3M, 1M Highs) where calls act as resistance ceilings."},
            {"key": "seasonality_weight", "label": "Seasonality Weight", "default": 15, "help": "Historical monthly seasonality track record for the current month."},
            {"key": "iv_weight", "label": "IV Weight", "default": 40, "help": "Rewards higher Implied Volatility (IV ≥ 45% gets max score) to collect fatter option premiums."}
        ],
        "lookbacks": [
            {"key": "min_profit", "label": "Minimum Target Profit (₹)", "min": 5000, "max": 50000, "step": 1000, "default": 10000, "help": "Filters out setups where expected absolute profit is less than this."},
            {"key": "proximity_pct", "label": "Proximity to High %", "min": 1, "max": 15, "step": 1, "default": 5, "help": "Max percentage away from near-high"}
        ]
    }
    current_weights, current_lookbacks = engine_settings_ui.render_engine_settings(
        user_id, "covered_call", covered_call_config, expander_title="⚙️ Covered Call Configuration"
    )

    # ── Risk Profile selector ────────────────────────────────────
    _RISK_MAP = {
        "🛡️ Conservative  (1σ OTM — safest strike, thinner premium)": "conservative",
        "⚖️ Moderate      (0.5σ OTM — balanced premium)":              "moderate",
        "🔥 Aggressive    (0.25σ OTM — near ATM, fattest premium)":    "aggressive",
    }
    risk_choice = st.radio(
        "**Strike Risk Profile** — how close to spot should the SELL CE strike be?",
        list(_RISK_MAP.keys()),
        index=1,
        horizontal=True,
        key=f"_ce_risk_{user_id}",
        help=(
            "Conservative: strike ~1σ above spot — safest strike, thinner premium. "
            "Moderate: ~0.5σ above spot — balanced premium income per lot. "
            "Aggressive: ~0.25σ above spot — near ATM, highest premium but higher call exercise risk."
        ),
    )
    current_lookbacks["risk_level"] = _RISK_MAP[risk_choice]
    
    # Pipeline Visualizer & Factor Dynamics Guide
    render_pipeline_guide("covered_call")
    
    cache_key_active = f"_ce_active_{user_id}"
    cache_key_ce = f"_ce_{user_id}"
    
    if st.button("🔄 Refresh Covered Calls", key="btn_refresh_ce"):
        st.session_state.pop(cache_key_active, None)
        st.session_state.pop(cache_key_ce, None)
        
    with st.expander("📊 Column Guide & Formulas"):
        st.markdown("""
        #### 💰 P&L Calculations:
        - **Underlying P&L:** `(Underlying LTP - Underlying Avg Buy Price) * Underlying Qty`
        - **CE P&L:** `(CE Avg Price - CE LTP) * abs(CE Qty)` *(Since you sold the CE, you profit when its price drops)*
        - **Combined P&L:** `Underlying P&L + CE P&L`
        
        ---

        #### 📋 Table Columns Explained:
        | Column | What it means | How to use it |
        | :--- | :--- | :--- |
        | **Symbol / Type** | Equity ticker or Futures contract | Identifies the holding you own. |
        | **Avg Buy / LTP** | Your average cost price vs current live market price | Basis for calculating unrealized gains/losses. |
        | **Profit %** | Unrealized gain on your holding | Covered calls are safest on profitable positions (≥5% profit). |
        | **Lot Size** | Required derivative lot size | You need to hold at least 1 lot to write a fully covered call. |
        | **₹ Income** | Total cash premium collected upfront (Premium × Lot Size) | Your immediate cashflow. ⚠️ indicates below your Minimum Target Profit. |
        | **Near High %** | Distance of current price to recent peaks (52W, 6M, 3M, 1M Highs) | Selling calls near peaks lets you sell at resistance ceilings. |
        | **IV %** | Implied Volatility of the options contract | Higher IV means option buyers are paying fat premiums. |
        | **Score (Votes)** | Weighted score out of 100 based on Profit + Near-High + Seasonality + IV | Score ≥ 65 qualifies as a prime SELL_CE setup. |
        | **Why** | Breakdown of points earned across the 4 scoring factors | Explains why the holding qualified or was avoided. |
        | **Actionable Output** | Exact strike and expiry to sell | Copy this contract into your broker terminal to execute. |

        ---

        #### ⚖️ Recommendation Weights (Scored out of 100 Points):
        1. **Loss Gate (Hard Filter):** Positions with loss worse than -5% are excluded (transferred to **Loss Recovery**).
        2. **Profit Weight (Default 25%):** Profit ≥ +5% gets full 100 points. Profit 0%–5% gets proportional points.
        3. **Near High Weight (Default 20%):** Trading within 5% of 52W, 6M, 3M, or 1M high gets full 100 points.
        4. **Seasonality Weight (Default 15%):** 'Best' month gets 100 points, 'Neutral' gets 50, 'Worst' gets 0.
        5. **IV Weight (Default 40%):** IV ≥ 45% awards full 100 points. Linear scaling down to 20% IV.

        ---

        #### 🏷️ Verdict Meanings:
        - **<span style="color:#00c853">SELL_CE</span>**: Passed -5% loss gate and scored ≥ 65 total points. Recommended prime covered call!
        - **<span style="color:#757575">AVOID</span>**: Passed loss gate but scored < 65 total points. Premium or technical position is sub-optimal.
        - **<span style="color:#d50000">LOSS</span>**: Failed the -5% loss gate. Never sell covered calls into severe losses. Handled in **Loss Recovery** instead.
        """, unsafe_allow_html=True)
        
    # --- Active Covered Calls ---
    if cache_key_active not in st.session_state:
        with st.spinner("Fetching Active Covered Calls..."):
            try:
                st.session_state[cache_key_active] = api_client.get_active_covered_calls(user_id)
            except Exception as e:
                st.error(f"Failed to fetch active covered calls: {e}")
                st.session_state[cache_key_active] = []
                
    active_data = st.session_state.get(cache_key_active, [])
    st.markdown("### 1️⃣ Active Covered Calls")
    st.caption("Existing holdings/futures that currently have an open Short CE against them.")
    if active_data:
        display_active = []
        for r in active_data:
            und_qty = int(r.get("underlying_qty", 0) or 0)
            ce_qty = int(abs(r.get("ce_qty", 0) or 0))
            lot_sz = int(r.get("lot_size", 0) or 0)
            cov_lots = r.get("covered_lots")
            if cov_lots is None or cov_lots == 0:
                cov_lots = round(ce_qty / lot_sz, 2) if lot_sz > 0 else "—"
            
            if isinstance(cov_lots, (int, float)):
                lots_str = f"{int(cov_lots)}" if float(cov_lots).is_integer() else f"{cov_lots:.1f}"
                lots_disp = f"{lots_str} lot(s)"
            else:
                lots_disp = str(cov_lots)

            display_active.append({
                "Symbol": r.get("symbol"),
                "Type": r.get("type"),
                "Underlying Qty": f"{und_qty:,}",
                "Underlying P&L": _fmt_inr(r.get("underlying_pnl")),
                "Short CE": f"{r.get('ce_strike')} {r.get('ce_expiry')}",
                "CE Qty": f"{ce_qty:,}",
                "Lots Covered": lots_disp,
                "CE Avg Price": _fmt_inr(r.get("ce_avg")),
                "CE LTP": _fmt_inr(r.get("ce_ltp")),
                "CE P&L": _fmt_inr(r.get("ce_pnl")),
                "Combined P&L": _fmt_inr(r.get("combined_pnl"))
            })
            
        df_active = pd.DataFrame(display_active)
        
        def _color_pnl(val):
            try:
                v = float(str(val).replace('₹', '').replace(',', ''))
                if v > 0: return "color:#00c853;font-weight:600"
                if v < 0: return "color:#d50000;font-weight:600"
            except: pass
            return ""
            
        try:
            styled_active = df_active.style.map(_color_pnl, subset=["Underlying P&L", "CE P&L", "Combined P&L"])
        except AttributeError:
            styled_active = df_active.style.applymap(_color_pnl, subset=["Underlying P&L", "CE P&L", "Combined P&L"])
            
        st.dataframe(styled_active, use_container_width=True, hide_index=True)
    else:
        st.info("No active covered calls found. Sell a CE against your holdings to see them here.")
        
    st.divider()
    
    # --- Potential Covered Calls ---
    st.markdown("### 2️⃣ Potential Covered Calls")
    st.caption("Uncovered Equity & Futures, scored by profit, market position, and seasonality.")
    
    if cache_key_ce not in st.session_state:
        st.session_state[cache_key_ce] = []
        progress_placeholder = st.empty()
        table_placeholder = st.empty()
        try:
            pool_size = 0
            for event in api_client.stream_covered_calls(user_id, current_weights, current_lookbacks):
                if event["type"] == "init":
                    pool_size = event.get("pool_size", 0)
                elif event["type"] == "row":
                    st.session_state[cache_key_ce].append(event["data"])
                    st.session_state[cache_key_ce].sort(key=lambda x: x.get("votes", 0), reverse=True)
                
                processed = len(st.session_state[cache_key_ce])
                with progress_placeholder.container():
                    st.info(f"⏳ Calculating Covered Calls... {processed} valid setups found so far")
                
                if st.session_state[cache_key_ce]:
                    df_disp = pd.DataFrame([{
                        "Symbol": r.get("symbol"),
                        "Type": r.get("type", "EQUITY"),
                        "LTP": _fmt_inr(r.get("ltp")),
                        "Profit/Loss %": f"{r.get('profit_pct', 0):.1f}%" if "profit_pct" in r else "-",
                        "Verdict": r.get("verdict"),
                        "Score (Votes)": f"{r.get('votes', 0):.1f}"
                    } for r in st.session_state[cache_key_ce]])
                    try:
                        styled_ce = df_disp.style.map(_color_verdict, subset=["Verdict"])
                    except AttributeError:
                        styled_ce = df_disp.style.applymap(_color_verdict, subset=["Verdict"])
                    table_placeholder.dataframe(styled_ce, use_container_width=True, hide_index=True)
            
            progress_placeholder.empty()
            table_placeholder.empty()
            st.rerun()
        except Exception as e:
            st.error(f"Failed: {e}")
            st.session_state[cache_key_ce] = []
                
    ce_data = st.session_state.get(cache_key_ce, [])
    if ce_data:
        display_ce = []
        min_profit = float(current_lookbacks.get("min_profit", 10000))
        for r in ce_data:
            income_val = r.get("total_income", 0) or 0
            below_target = income_val > 0 and income_val < min_profit
            income_str = (_fmt_inr(income_val) + " ⚠️") if below_target else (_fmt_inr(income_val) if income_val else "—")
            
            display_ce.append({
                "Symbol": r.get("symbol"),
                "Type": r.get("type", "EQUITY"),
                "Qty": int(r.get("quantity", 0)) if r.get("quantity") else "-",
                "Avg Buy": _fmt_inr(r.get("avg_buy")),
                "LTP": _fmt_inr(r.get("ltp")),
                "Unrealised P&L": _fmt_inr((r.get("ltp", 0) - r.get("avg_buy", 0)) * r.get("quantity", 0)),
                "Profit %": f"{r.get('profit_pct', 0):.1f}%" if "profit_pct" in r else "-",
                "Lot Size": int(r.get("lot_size", 0)) if r.get("lot_size") else "-",
                "₹ Income": income_str,
                "Expiry": r.get("expiry", "-"),
                "Near High %": r.get("near_high_pct", "-"),
                "IV %": f"{r.get('iv', 0):.1f}%",
                "Verdict": r.get("verdict"),
                "⚡ CA Alert": r.get("ca_alert", "—"),
                "Actionable Output": r.get("actionable_output", "-"),
                "Score": f"{r.get('votes', 0):.1f}",
                "Why": r.get("vote_details", "-"),
            })
            
        df_disp = pd.DataFrame(display_ce)
        try:
            styled_ce = df_disp.style.map(_color_verdict, subset=["Verdict"])
        except AttributeError:
            styled_ce = df_disp.style.applymap(_color_verdict, subset=["Verdict"])
            
        st.dataframe(styled_ce, use_container_width=True, hide_index=True)
        
        with st.expander("Why? (Deep Dive)", expanded=False):
            st.markdown("Details for all scored symbols:")
            for r in ce_data:
                st.markdown(f"**{r.get('symbol')} ({r.get('type', 'EQUITY')})** (Score: {r.get('votes')}): {r.get('vote_details')}")
                st.markdown(f"Action: `{r.get('actionable_output')}`")

        # ── Track This Panel ─────────────────────────────────────────────────
        render_recommendation_tracker_panel(
            user_id=user_id,
            recommendations=ce_data,
            source_strategy="covered_call",
            key_prefix=f"cc_track_{user_id}",
            title="📌 Add Covered Call to Tracking",
        )
    else:
        st.info("No uncovered holdings or futures available.")


def render_new_position_pe_tab(user_id: int):
    st.subheader("New Position PE Opportunities")
    new_pe_config = {
        "weights": [
            {"key": "seasonality_weight", "label": "Seasonality Weight", "default": 10, "help": "Historical monthly win-rate and seasonal performance for the current calendar month."},
            {"key": "rsi_weight", "label": "RSI Weight", "default": 45, "help": "Rewards oversold RSI levels (e.g. RSI ≤ 30) for entering cash-secured puts on dips."},
            {"key": "iv_weight", "label": "IV Weight", "default": 45, "help": "Rewards elevated Implied Volatility (IV) to collect richer premiums when selling puts."}
        ],
        "lookbacks": [
            {"key": "min_profit", "label": "Minimum Target Profit (₹)", "min": 5000, "max": 50000, "step": 1000, "default": 10000, "help": "Filters out setups where expected absolute profit is less than this."},
            {"key": "rsi_target", "label": "RSI Target", "min": 20, "max": 80, "step": 5, "default": 30, "help": "Oversold RSI target for entry"}
        ]
    }
    current_weights, current_lookbacks = engine_settings_ui.render_engine_settings(
        user_id, "new_position_pe", new_pe_config, expander_title="⚙️ New Position PE Configuration"
    )

    # ── Risk Profile selector ────────────────────────────────────
    _RISK_MAP = {
        "🛡️ Conservative  (1σ OTM — safest strike, thinner premium)": "conservative",
        "⚖️ Moderate      (0.5σ OTM — balanced premium)":              "moderate",
        "🔥 Aggressive    (0.25σ OTM — near ATM, fattest premium)":    "aggressive",
    }
    risk_choice = st.radio(
        "**Strike Risk Profile** — how close to spot should the SELL PE strike be?",
        list(_RISK_MAP.keys()),
        index=1,
        horizontal=True,
        key=f"_pe_risk_{user_id}",
        help=(
            "Conservative: strike ~1σ below spot — safest strike, thinner premium. "
            "Moderate: ~0.5σ below spot — balanced premium income per lot. "
            "Aggressive: ~0.25σ below spot — near ATM, highest premium but highest assignment risk."
        ),
    )
    current_lookbacks["risk_level"] = _RISK_MAP[risk_choice]

    # ── Screener Universe selector ───────────────────────────────
    pe_universe_choice = st.radio(
        "**Screener Universe** — which stocks to evaluate for selling PEs?",
        ["🌐 Broad F&O Market (Wishlist & Traded Before)", "🔴 My Possessed Stocks (Currently Held Only)"],
        index=0,
        horizontal=True,
        key=f"_pe_univ_{user_id}",
        help=(
            "Broad F&O Market: scans only stocks from your Wishlist or previously traded stocks (F&O eligible). No other stocks are included. "
            "My Possessed Stocks: evaluates only stocks you currently hold in equity or active F&O contracts for cash-secured Put repair/income. If you currently hold none, shows null."
        ),
    )
    is_possessed_mode = ("Possessed" in pe_universe_choice)
    univ_val = "holdings" if is_possessed_mode else "all"
    current_lookbacks["universe"] = univ_val

    # Auto-invalidate cache when switching universe to ensure clean, non-stale results
    univ_tracker_key = f"_pe_last_univ_{user_id}"
    if st.session_state.get(univ_tracker_key) != univ_val:
        st.session_state[univ_tracker_key] = univ_val
        st.session_state.pop(f"_pe_{user_id}_{univ_val}", None)

    cache_key_pe = f"_pe_{user_id}_{univ_val}"

    # Pipeline Visualizer & Factor Dynamics Guide
    render_pipeline_guide("new_pe")

    with st.expander("📖 Column & Strategy Guide — Selling PEs Explained", expanded=False):
        st.markdown(r"""
        #### 💰 Selling PEs (Cash-Secured / Covered PEs) Overview:
        Selling a Put option (**SELL_PE**) means you agree to buy shares at the **Strike Price** if the stock drops below that strike before expiry. In exchange, you collect the **₹ Income (Premium × Lot Size)** cash immediately upfront into your account.

        ---

        #### 📋 Table Columns Explained:
        | Column | What it means | How to use it |
        | :--- | :--- | :--- |
        | **Rank** | Priority order | Ranked by overall setup score (0–100). |
        | **Symbol** | Underlying F&O stock | Equity ticker. |
        | **LTP** | Last Traded Price | Live current market price. |
        | **RSI** | 14-period Relative Strength Index | Values ≤ 30 indicate oversold dip conditions where downward momentum often exhausts. |
        | **True IV %** | Implied Volatility | Elevated IV indicates high option premiums. Higher IV = fatter income collected per lot. |
        | **Safe Expiry** | Recommended monthly expiry | Expiry chosen to maximize Theta (time-decay) while avoiding immediate expiration volatility. |
        | **Strike** | Recommended OTM Put strike | Out-of-the-money strike selected based on your chosen Risk Profile ($\approx 1\sigma, 0.5\sigma, \text{ or } 0.25\sigma$ OTM). |
        | **Premium** | Option premium per share | Upfront price per share received for writing the Put contract. |
        | **Lot Size** | Contract lot size | Number of underlying shares per 1 derivative contract. |
        | **₹ Income** | Total cash premium collected | Calculated as `Premium × Lot Size`. ⚠️ indicates amount is below your Minimum Target Profit. |
        | **Score** | Weighted composite score (0–100) | Blends RSI dip + IV rich premium + Seasonality performance. |
        | **⚡ CA Alert** | Upcoming Corporate Action | Warns of imminent Quarterly Results (gap risk) or upcoming Dividend ex-dates. |
        | **Why?** | Factor scoring breakdown | Shows exact points awarded per criterion. |
        | **Verdict** | Actionable signal | **SELL_PE** when setup meets entry gates; **NEUTRAL** / **AVOID** otherwise. |

        ---

        #### 🎯 Strategy for Stocks You Possess (Repair / Cost-Reduction):
        - **Why Sell PE on stocks you already possess?** If a stock you own has dipped or is consolidating, selling an OTM Put generates immediate cash flow (`₹ Income`), effectively reducing your average holding cost.
        - **Scenario A (Stock stays above strike):** The Put expires worthless. You keep 100% of the cash premium as pure profit.
        - **Scenario B (Stock dips below strike):** You take delivery / buy additional shares at the discounted strike price, effectively averaging down at an attractive pre-planned price while keeping the premium!
        """)

    if is_possessed_mode:
        st.caption("Evaluating only your currently possessed stocks & active open F&O underlyings for cash-secured Put repair / income opportunities.")
    else:
        st.caption("Scans F&O eligible stocks from your Wishlist and previously traded / held stocks (no more, no less).")
    
    cache_key_pe = f"_pe_{user_id}_{current_lookbacks['universe']}"
    
    if st.button("🔄 Refresh PE Screener", key="btn_refresh_pe"):
        st.session_state.pop(cache_key_pe, None)
        st.session_state.pop(f"_pe_{user_id}_all", None)
        st.session_state.pop(f"_pe_{user_id}_holdings", None)
        st.session_state.pop(f"_pe_{user_id}", None)
        
    if cache_key_pe not in st.session_state:
        st.session_state[cache_key_pe] = []
        progress_placeholder = st.empty()
        table_placeholder = st.empty()
        try:
            pool_size = 0
            for event in api_client.stream_new_positions(user_id, current_weights, current_lookbacks):
                if event["type"] == "init":
                    pool_size = event.get("pool_size", 0)
                elif event["type"] == "row":
                    st.session_state[cache_key_pe].append(event["data"])
                    st.session_state[cache_key_pe].sort(key=lambda x: x.get("votes", 0), reverse=True)
                
                processed = len(st.session_state[cache_key_pe])
                with progress_placeholder.container():
                    st.info(f"⏳ Calculating New PE Positions... {processed} valid setups found so far")
                
                if st.session_state[cache_key_pe]:
                    df_pe = pd.DataFrame([{
                        "Symbol": r.get("symbol"),
                        "LTP": _fmt_inr(r.get("ltp")),
                        "RSI": f"{r.get('rsi', 0):.1f}",
                        "Suggested Strike": f"PE {r.get('strike')}" if str(r.get("strike")) != "-" else "-",
                        "Verdict": r.get("verdict", "NEUTRAL"),
                        "Score": f"{r.get('votes', 0):.1f}"
                    } for r in st.session_state[cache_key_pe]])
                    try:
                        styled_pe = df_pe.style.map(_color_verdict, subset=["Verdict"])
                    except AttributeError:
                        styled_pe = df_pe.style.applymap(_color_verdict, subset=["Verdict"])
                    table_placeholder.dataframe(styled_pe, use_container_width=True, hide_index=True)
            
            progress_placeholder.empty()
            table_placeholder.empty()
            st.rerun()
        except Exception as e:
            st.error(f"Failed: {e}")
            st.session_state[cache_key_pe] = []
                
    pe_data = st.session_state.get(cache_key_pe, [])
    if pe_data:
        display_pe = []
        min_profit = float(current_lookbacks.get("min_profit", 10000))
        for i, r in enumerate(pe_data):
            income_val = r.get("total_income", 0) or 0
            below_target = income_val > 0 and income_val < min_profit
            income_str = (_fmt_inr(income_val) + " ⚠️") if below_target else (_fmt_inr(income_val) if income_val else "—")
            
            display_pe.append({
                "Rank": i + 1,
                "Symbol": r.get("symbol"),
                "LTP": _fmt_inr(r.get("ltp")),
                "RSI": f"{r.get('rsi', 0):.1f}",
                "True IV %": f"{r.get('iv', 0):.1f}%",
                "Safe Expiry": r.get("expiry", "-"),
                "Strike": f"PE {r.get('strike')}" if str(r.get("strike")) != "-" else "-",
                "Premium": _fmt_inr(r.get("premium")) if str(r.get("premium")) != "-" else "-",
                "Lot Size": int(r.get("lot_size", 0)) if r.get("lot_size") else "-",
                "₹ Income": income_str,
                "Score": f"{r.get('votes', 0):.1f}",
                "⚡ CA Alert": r.get("ca_alert", "—"),
                "Why?": r.get("vote_details", "-"),
                "Verdict": r.get("verdict", "NEUTRAL") # Kept for styling
            })
            
        df_pe = pd.DataFrame(display_pe)
        try:
            styled_pe = df_pe.style.map(_color_verdict, subset=["Verdict"])
        except AttributeError:
            styled_pe = df_pe.style.applymap(_color_verdict, subset=["Verdict"])
            
        st.dataframe(styled_pe, use_container_width=True, hide_index=True)
        
        with st.expander("Why? (Deep Dive)", expanded=False):
            for r in pe_data:
                st.markdown(f"**{r.get('symbol')}** (Score: {r.get('votes')}): {r.get('vote_details')}")
                st.markdown(f"Suggested Strike: PE {r.get('strike')} @ ₹{r.get('premium')}")

        # ── Track This Panel ─────────────────────────────────────────────────
        render_recommendation_tracker_panel(
            user_id=user_id,
            recommendations=pe_data,
            source_strategy="new_pe",
            key_prefix=f"npe_track_{user_id}",
            title="📌 Add New PE Recommendation to Tracking",
        )
    else:
        if is_possessed_mode:
            st.info("ℹ️ **No possessed stocks found (Null).** You currently have no active equity holdings or open F&O positions in this account.")
        else:
            st.info("ℹ️ **No matching setups found (Null).** No actionable F&O setups found among your wishlist or previously traded stocks.")


def render_ce_pe_tab(user_id: int):
    st.header("Covered Call & New Position PE")
    
    tab1, tab2 = st.tabs(["Covered Call (Holdings)", "New Position PE (Screener)"])
    with tab1:
        render_covered_call_tab(user_id)
    with tab2:
        render_new_position_pe_tab(user_id)

def render_group_ce_pe_tab(group_id: int, members: list):
    """
    Renders Active Covered Calls + Potential Covered Calls for all members in a group.
    Each table includes a 'User' column so the group manager knows which account to trade in.
    """

    # ── Risk Profile selector (shared across all members) ────────────────────
    _RISK_MAP = {
        "🛡️ Conservative  (1σ OTM — safest strike, thinner premium)": "conservative",
        "⚖️ Moderate      (0.5σ OTM — balanced premium)":              "moderate",
        "🔥 Aggressive    (0.25σ OTM — near ATM, fattest premium)":    "aggressive",
    }
    risk_choice = st.radio(
        "**Strike Risk Profile** — how close to spot should the SELL CE strike be?",
        list(_RISK_MAP.keys()),
        index=1,
        horizontal=True,
        key=f"_grp_ce_risk_{group_id}",
    )
    risk_level = _RISK_MAP[risk_choice]

    cache_key_active = f"_grp_ce_active_{group_id}"
    cache_key_potential = f"_grp_ce_potential_{group_id}"

    if st.button("🔄 Refresh All Covered Calls", key=f"btn_grp_refresh_ce_{group_id}"):
        st.session_state.pop(cache_key_active, None)
        st.session_state.pop(cache_key_potential, None)

    # ── Section 1: Active Covered Calls ──────────────────────────────────────
    st.markdown("### 1️⃣ Active Covered Calls (All Members)")
    st.caption("Existing holdings/futures across the group that currently have an open Short CE against them.")

    if cache_key_active not in st.session_state:
        all_active = []
        with st.spinner("Fetching Active Covered Calls for all members…"):
            for m in members:
                uid = m["id"]
                uname = m.get("username", f"User {uid}")
                try:
                    rows = api_client.get_active_covered_calls(uid)
                    for r in rows:
                        r["_user"] = uname
                    all_active.extend(rows)
                except Exception as e:
                    st.warning(f"Could not fetch active covered calls for {uname}: {e}")
        st.session_state[cache_key_active] = all_active

    active_data = st.session_state.get(cache_key_active, [])

    if active_data:
        display_active = []
        for r in active_data:
            und_qty = int(r.get("underlying_qty", 0) or 0)
            ce_qty = int(abs(r.get("ce_qty", 0) or 0))
            lot_sz = int(r.get("lot_size", 0) or 0)
            cov_lots = r.get("covered_lots")
            if cov_lots is None or cov_lots == 0:
                cov_lots = round(ce_qty / lot_sz, 2) if lot_sz > 0 else "—"
            
            if isinstance(cov_lots, (int, float)):
                lots_str = f"{int(cov_lots)}" if float(cov_lots).is_integer() else f"{cov_lots:.1f}"
                lots_disp = f"{lots_str} lot(s)"
            else:
                lots_disp = str(cov_lots)

            display_active.append({
                "User": r.get("_user", "—"),
                "Symbol": r.get("symbol"),
                "Type": r.get("type"),
                "Underlying Qty": f"{und_qty:,}",
                "Underlying P&L": _fmt_inr(r.get("underlying_pnl")),
                "Short CE": f"{r.get('ce_strike')} {r.get('ce_expiry')}",
                "CE Qty": f"{ce_qty:,}",
                "Lots Covered": lots_disp,
                "CE Avg Price": _fmt_inr(r.get("ce_avg")),
                "CE LTP": _fmt_inr(r.get("ce_ltp")),
                "CE P&L": _fmt_inr(r.get("ce_pnl")),
                "Combined P&L": _fmt_inr(r.get("combined_pnl")),
            })
        df_active = pd.DataFrame(display_active)

        def _color_pnl_grp(val):
            try:
                v = float(str(val).replace("₹", "").replace(",", ""))
                if v > 0: return "color:#00c853;font-weight:600"
                if v < 0: return "color:#d50000;font-weight:600"
            except Exception:
                pass
            return ""

        try:
            styled_active = df_active.style.map(_color_pnl_grp, subset=["Underlying P&L", "CE P&L", "Combined P&L"])
        except AttributeError:
            styled_active = df_active.style.applymap(_color_pnl_grp, subset=["Underlying P&L", "CE P&L", "Combined P&L"])

        st.dataframe(styled_active, use_container_width=True, hide_index=True)
    else:
        st.info("No active covered calls found across any group member.")

    st.divider()

    # ── Section 2: Potential Covered Calls ───────────────────────────────────
    st.markdown("### 2️⃣ Potential Covered Calls (All Members)")
    st.caption("Uncovered Equity & Futures across the group, scored by profit, market position, and seasonality.")

    if cache_key_potential not in st.session_state:
        all_potential = []
        lookbacks = {"risk_level": risk_level}
        for m in members:
            uid = m["id"]
            uname = m.get("username", f"User {uid}")
            with st.spinner(f"Calculating covered calls for **{uname}**…"):
                try:
                    for event in api_client.stream_covered_calls(uid, weights=None, lookbacks=lookbacks):
                        if event["type"] == "row":
                            row = event["data"]
                            row["_user"] = uname
                            all_potential.append(row)
                except Exception as e:
                    st.warning(f"Could not stream covered calls for {uname}: {e}")
        # Sort combined results by score descending
        all_potential.sort(key=lambda x: x.get("votes", 0), reverse=True)
        st.session_state[cache_key_potential] = all_potential

    ce_data = st.session_state.get(cache_key_potential, [])

    if ce_data:
        display_ce = []
        for r in ce_data:
            income_val = r.get("total_income", 0) or 0
            below_target = income_val > 0 and income_val < 10000
            income_str = (_fmt_inr(income_val) + " ⚠️") if below_target else (_fmt_inr(income_val) if income_val else "—")

            display_ce.append({
                "User": r.get("_user", "—"),
                "Symbol": r.get("symbol"),
                "Type": r.get("type", "EQUITY"),
                "Qty": int(r.get("quantity", 0)) if r.get("quantity") else "-",
                "Avg Buy": _fmt_inr(r.get("avg_buy")),
                "LTP": _fmt_inr(r.get("ltp")),
                "Profit %": f"{r.get('profit_pct', 0):.1f}%" if "profit_pct" in r else "-",
                "Lot Size": int(r.get("lot_size", 0)) if r.get("lot_size") else "-",
                "₹ Income": income_str,
                "Expiry": r.get("expiry", "-"),
                "IV %": f"{r.get('iv', 0):.1f}%",
                "Verdict": r.get("verdict"),
                "⚡ CA Alert": r.get("ca_alert", "—"),
                "Actionable Output": r.get("actionable_output", "-"),
                "Score": f"{r.get('votes', 0):.1f}",
            })

        df_ce = pd.DataFrame(display_ce)
        try:
            styled_ce = df_ce.style.map(_color_verdict, subset=["Verdict"])
        except AttributeError:
            styled_ce = df_ce.style.applymap(_color_verdict, subset=["Verdict"])

        st.dataframe(styled_ce, use_container_width=True, hide_index=True)

        with st.expander("Why? (Deep Dive)", expanded=False):
            for r in ce_data:
                st.markdown(
                    f"**{r.get('_user', '—')} — {r.get('symbol')} ({r.get('type', 'EQUITY')})** "
                    f"(Score: {r.get('votes')}): {r.get('vote_details')}"
                )
                st.markdown(f"Action: `{r.get('actionable_output')}`")
    else:
        st.info("No uncovered holdings or futures found across any group member.")