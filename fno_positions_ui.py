"""
fno_positions_ui.py
===================
Streamlit UI for Tab 5: F&O (Positions & P&L).
Includes:
  1. Dividend Adjustment Notification Banner & Stale Detection
  2. Open F&O Positions Table (LTP, Greeks, OI views with Column Guide & Data Lineage)
  3. Monthly Rollover & Carry-Forward Analyzer
  4. Adverse Derivative Positions & Realized F&O P&L
"""
from __future__ import annotations

import os
import sys

_cur_dir = os.path.dirname(os.path.abspath(__file__))
if _cur_dir not in sys.path:
    sys.path.insert(0, _cur_dir)
_root_dir = os.path.abspath(os.path.join(_cur_dir, '..'))
if _root_dir not in sys.path:
    sys.path.insert(0, _root_dir)

import math
import re
import datetime
from datetime import date
from typing import Optional, Dict, Any, List

import streamlit as st
import pandas as pd
import requests

import api_client

from api_client import (
    get_pending_adjustments_stored,
    detect_pending_adjustments,
    apply_fno_adjustment,
    skip_fno_adjustment,
    get_fno_pnl,
    get_fno_transactions,
    get_adverse_fno_holdings,
    get_fno_rollover_analysis,
    resolve_adverse_position,
    get_impact_quick_batch,
)

from ui_utils import _lazy, fmt_inr, fmt_qty, _ok

API_BASE = os.getenv("API_BASE", "http://127.0.0.1:8001/api/v1")


def render_fno_positions_tab(selected_user: dict, uid: int | None = None):
    _uid = uid if uid is not None else selected_user["id"]
    # ── Dividend Adjustment Notification Banner ────────────────────────────
    _adj_cache_key = f"div_adj_pending_{_uid}"

    # Fast load from DB on first visit (no 5paisa API call)
    if _adj_cache_key not in st.session_state:
        try:
            st.session_state[_adj_cache_key] = get_pending_adjustments_stored(_uid)
        except Exception:
            st.session_state[_adj_cache_key] = []

    _pending_adjs = st.session_state.get(_adj_cache_key) or []

    # Refresh button re-runs full detection (with 5paisa spot prices)
    _adj_col1, _adj_col2 = st.columns([3, 1])
    with _adj_col2:
        if st.button("🔍 Detect Dividend Adjustments", key="div_adj_detect_btn",
                     help="Runs detection engine — checks 5paisa for current spot prices"):
            with st.spinner("Detecting dividend adjustments…"):
                try:
                    st.session_state[_adj_cache_key] = detect_pending_adjustments(_uid)
                    _pending_adjs = st.session_state[_adj_cache_key]
                    # Also refresh stale-check since new adjustments may have been found
                    st.session_state.pop(f"stale_fno_{_uid}", None)
                    st.rerun()
                except Exception as e:
                    st.error(f"Detection error: {e}")

    if _pending_adjs:
        st.warning(
            f"⚠️ **{len(_pending_adjs)} dividend adjustment(s) pending** — "
            f"your F&O strikes/quantities may need updating. Review below."
        )
        with st.expander(
            f"⚠️ Dividend Adjustments Pending ({len(_pending_adjs)})",
            expanded=True,
        ):
            st.caption(
                "SEBI mandates strike & lot-size adjustments when dividend > 10% of spot. "
                "**Apply (Auto)** inserts P&L-neutral synthetic trades. "
                "**I'll Upload** marks it skipped so you can upload the broker's adjusted file."
            )
            for _adj in _pending_adjs:
                _cols = st.columns([2, 1, 1, 1, 1, 1, 1, 1, 1, 1])
                _cols[0].markdown(f"**{_adj['underlying']}** {_adj['instrument_type']}")
                _cols[1].markdown(f"Ex: `{_adj['ex_date']}`")
                _cols[2].markdown(f"Div: ₹`{_adj['dividend_amount']:.4f}`")
                _cols[3].markdown(f"S_prev: ₹`{_adj['spot_prev']:.0f}`")
                _cols[4].markdown(f"Expiry: `{_adj.get('expiry_date','')}`")
                _cols[5].markdown(
                    f"Strike: `{_adj['old_strike']:.0f}` → **`{_adj['new_strike']:.0f}`**"
                )
                _cols[6].markdown(
                    f"Qty: `{_adj['old_qty']:.0f}` → **`{_adj['new_qty']:.0f}`**"
                )
                _cols[7].markdown(
                    f"Scenario: **{'A (future)' if _adj.get('scenario')=='A' else 'B (backfill)'}**"
                )
                _apply_key = f"apply_adj_{_adj['id']}"
                _skip_key  = f"skip_adj_{_adj['id']}"
                if _cols[8].button("✅ Apply", key=_apply_key,
                                   help="Insert P&L-neutral synthetic adjustment"):
                    with st.spinner("Applying adjustment…"):
                        try:
                            _res = apply_fno_adjustment(_adj["id"], _uid)
                            if _res.get("status") == "success":
                                st.success(f"✅ {_res['message']}")
                                for _ck in [_adj_cache_key, "fno_pos_data",
                                            "fno_pnl_data", "cc_analysis_data",
                                            "fno_txn_data", f"stale_fno_{_uid}"]:
                                    st.session_state.pop(_ck, None)
                                st.rerun()
                            else:
                                st.error(_res.get("message", "Unknown error"))
                        except Exception as _e:
                            st.error(str(_e))

                if _cols[9].button("📁 Upload", key=_skip_key,
                                   help="I'll upload adjusted trades from broker"):
                    try:
                        skip_fno_adjustment(_adj["id"], _uid)
                        st.info(
                            "Marked as SKIPPED. Upload your broker's adjusted F&O file "
                            "in the **Upload & Manage** tab."
                        )
                        st.session_state.pop(_adj_cache_key, None)
                        st.session_state.pop(f"stale_fno_{_uid}", None)
                        st.rerun()
                    except Exception as _e:
                        st.error(str(_e))

    # ─────────────────────────────────────────────────────────────────────
    # ── Stale / At-Risk Positions Panel (NEW) ────────────────────────────
    # Shows:
    #   • At-Risk   — open positions facing an upcoming adjustment (PENDING)
    #   • Stale Txns — post-ex-date trades still at the old wrong strike
    # ─────────────────────────────────────────────────────────────────────
    _stale_cache_key = f"stale_fno_{_uid}"

    # Auto-load once per session (pure DB query — very fast)
    if _stale_cache_key not in st.session_state:
        try:
            _sresp = requests.get(
                f"{API_BASE}/fno/stale-positions/{selected_user['id']}",
                headers={"Authorization": f"Bearer {st.session_state.token}"}
            )
            st.session_state[_stale_cache_key] = (
                _sresp.json() if _sresp.status_code == 200 else {}
            )
        except Exception:
            st.session_state[_stale_cache_key] = {}

    _stale_data    = st.session_state.get(_stale_cache_key) or {}
    _stale_summary = _stale_data.get("summary", {})
    _stale_txns    = _stale_data.get("stale_transactions", [])
    _at_risk       = _stale_data.get("at_risk_positions", [])
    _total_issues  = _stale_summary.get("total_issues", 0)

    # Dividend stale re-check (only rendered if issues detected to avoid confusing with F&O refresh)
    if _total_issues > 0:
        _sc1, _sc2 = st.columns([4, 1])
        with _sc2:
            if st.button("🔍 Re-check Stale Dividends", key="stale_refresh_btn",
                         help="Re-check for stale strikes in uploaded transactions"):
                st.session_state.pop(_stale_cache_key, None)
                st.rerun()

    if _total_issues > 0:
        # ── Top-level error banner ────────────────────────────────────────
        _banner_parts = []
        if _stale_summary.get("at_risk_count", 0):
            _banner_parts.append(
                f"**{_stale_summary['at_risk_count']} open position(s)** face an upcoming adjustment"
            )
        if _stale_summary.get("stale_count", 0):
            _banner_parts.append(
                f"**{_stale_summary['stale_count']} transaction row(s)** still use the wrong pre-dividend strike"
            )
        st.error("⚠️ Dividend adjustment issues: " + " | ".join(_banner_parts))

        # ── Panel A: At-Risk Open Positions ──────────────────────────────
        if _at_risk:
            with st.expander(
                f"🚨 At-Risk Open Positions ({len(_at_risk)}) — adjustment needed before ex-date",
                expanded=True,
            ):
                st.caption(
                    "These positions are currently open and face a SEBI-mandated "
                    "dividend strike / qty adjustment. Use **Apply** above or upload "
                    "adjusted trades from your broker."
                )
                _ar_df = pd.DataFrame(_at_risk)
                _col_map_ar = {
                    "underlying":      "Underlying",
                    "instrument_type": "Type",
                    "expiry_date":     "Expiry",
                    "strike_price":    "Current Strike",
                    "net_qty":         "Net Qty",
                    "avg_price":       "Avg Price (₹)",
                    "ex_date":         "Ex-Date",
                    "days_until_ex":   "Days to Ex",
                    "dividend_amount": "Dividend (₹)",
                    "new_strike":      "→ New Strike",
                    "new_qty":         "→ New Qty",
                    "urgency":         "Urgency",
                }
                _ar_cols = [c for c in _col_map_ar if c in _ar_df.columns]
                _ar_df = _ar_df[_ar_cols].rename(columns=_col_map_ar)

                def _urgency_color(val):
                    return {
                        "URGENT":   "color:#f44336;font-weight:bold",
                        "SOON":     "color:#ff9800;font-weight:bold",
                        "UPCOMING": "color:#ffeb3b",
                    }.get(str(val), "")

                if "Urgency" in _ar_df.columns:
                    try:
                        _ar_styled = _ar_df.style.map(_urgency_color, subset=["Urgency"])
                    except AttributeError:
                        _ar_styled = _ar_df.style.applymap(_urgency_color, subset=["Urgency"])
                    st.dataframe(_ar_styled, width="stretch")
                else:
                    st.dataframe(_ar_df, width="stretch")

                with st.expander("📋 Detailed issue descriptions", expanded=False):
                    for _ar in _at_risk:
                        st.markdown(
                            f"- **{_ar['underlying']} {_ar['instrument_type']} "
                            f"@ ₹{_ar['strike_price']:.0f}** — {_ar['issue']}"
                        )

        # ── Panel B: Stale Transactions ──────────────────────────────────
        if _stale_txns:
            with st.expander(
                f"⚠️ Stale Transactions in Uploaded File ({len(_stale_txns)}) — wrong strike after ex-date",
                expanded=False,
            ):
                st.caption(
                    "These rows were recorded **after** the dividend ex-date but still "
                    "use the **pre-dividend (wrong) strike price**. The broker should "
                    "have issued corrected contract notes with the adjusted strike."
                )
                st.warning(
                    "**What to do:** Contact your broker for corrected trade notes. "
                    "Delete these transactions via the manual-delete tool in "
                    "**Upload & Manage → Delete Manual Entry**, then re-upload with "
                    "the correct post-adjustment strike."
                )
                _st_df = pd.DataFrame(_stale_txns)
                _col_map_st = {
                    "txn_id":            "Txn ID",
                    "underlying":        "Underlying",
                    "instrument_type":   "Type",
                    "expiry_date":       "Expiry",
                    "trade_date":        "Trade Date",
                    "trade_type":        "B/S",
                    "quantity":          "Qty",
                    "price":             "Price (₹)",
                    "old_strike":        "Strike in File ⚠️",
                    "correct_strike":    "Correct Strike ✅",
                    "ex_date":           "Div Ex-Date",
                    "dividend_amount":   "Dividend (₹)",
                    "adjustment_status": "Adj Status",
                    "broker":            "Broker",
                }
                _st_cols = [c for c in _col_map_st if c in _st_df.columns]
                _st_df = _st_df[_st_cols].rename(columns=_col_map_st)

                def _wrong_strike_color(val):
                    return "color:#f48fb1;font-weight:bold"

                def _right_strike_color(val):
                    return "color:#6fcf97;font-weight:bold"

                try:
                    _st_styled = _st_df.style
                    if "Strike in File ⚠️" in _st_df.columns:
                        _st_styled = _st_styled.map(
                            _wrong_strike_color, subset=["Strike in File ⚠️"]
                        )
                    if "Correct Strike ✅" in _st_df.columns:
                        _st_styled = _st_styled.map(
                            _right_strike_color, subset=["Correct Strike ✅"]
                        )
                except AttributeError:
                    _st_styled = _st_df.style
                    if "Strike in File ⚠️" in _st_df.columns:
                        _st_styled = _st_styled.applymap(
                            _wrong_strike_color, subset=["Strike in File ⚠️"]
                        )
                    if "Correct Strike ✅" in _st_df.columns:
                        _st_styled = _st_styled.applymap(
                            _right_strike_color, subset=["Correct Strike ✅"]
                        )
                st.dataframe(_st_styled, width="stretch")

                with st.expander("📋 Detailed issue descriptions", expanded=False):
                    for _st in _stale_txns:
                        st.markdown(
                            f"- **Txn #{_st['txn_id']}** "
                            f"({_st['underlying']} {_st['instrument_type']} "
                            f"traded {_st['trade_date']}) — {_st['issue']}"
                        )
    else:
        st.success("✅ No stale dividend-adjusted positions found in your transaction file.")

    # ── Open F&O Positions ────────────────────────────────────────────────
    st.subheader("Open F&O Positions")

    # Dependency hint (only when nothing uploaded yet)
    has_fno_uploads = bool(st.session_state.get("fno_txn_data"))
    if not has_fno_uploads:
        st.info(
            "ℹ️ **Prerequisite:** Upload F&O trade files in the "
            "**Upload & Manage** tab. Positions are computed automatically "
            "from your transaction history."
        )

    st.caption("Only showing contracts with expiry ≥ today. "
               "Green Qty = Long (bought). Red Qty = Short (sold).")

    c_refresh, c_source = st.columns([1, 3])
    cache_key = "fno_pos_data"

    if c_refresh.button("🔄 Refresh Positions (~2-3 sec)", key="fno_pos_refresh_btn"):
        st.session_state.pop(cache_key, None)
        st.session_state.pop("fno_pos_last_loaded", None)
        st.rerun()

    if cache_key not in st.session_state or st.session_state[cache_key] is None:
        with st.spinner("Loading open F&O positions…"):
            try:
                resp = requests.get(
                    f"{API_BASE}/fno/positions/{selected_user['id']}",
                    headers={"Authorization": f"Bearer {st.session_state.token}"}
                )
                resp.raise_for_status()
                st.session_state[cache_key] = resp.json()
                from datetime import datetime as _dt
                st.session_state["fno_pos_last_loaded"] = _dt.now().strftime("%H:%M:%S")
            except Exception as e:
                st.error(f"Error loading positions: {e}")
                st.session_state[cache_key] = []

    last_loaded = st.session_state.get("fno_pos_last_loaded")
    data = st.session_state.get(cache_key, [])
    if last_loaded and data:
        first_p = data[0] if isinstance(data, list) and len(data) > 0 else {}
        as_of = first_p.get("session_as_of") or ("Market Closed" if first_p.get("is_market_closed") else "Live Feed")
        is_mkt_closed = first_p.get("is_market_closed", True)
        badge = "🔴" if is_mkt_closed else "🟢"
        c_source.markdown(
            f"{badge} **{as_of}** &nbsp;•&nbsp; ⏱ Refreshed: **{last_loaded}** &nbsp;•&nbsp; *(Active limit orders clear at 15:30 IST)*"
        )
    elif last_loaded:
        c_source.caption(f"⏱ Last loaded: **{last_loaded}** — click Refresh to update")

    if data:
        sources = set(d.get("_source", "") for d in data)
        if "computed" in sources:
            st.info("📊 Positions computed from transaction history (no broker snapshot uploaded)")
        else:
            st.success("📁 Positions from uploaded broker file")

        df = pd.DataFrame(data)
        if not df.empty:
            df = df.astype(object).where(pd.notna(df), None)

        col_view, col_filter = st.columns([1.8, 2.2])
        with col_view:
            fno_view_mode = st.radio(
                "View Mode",
                ["LTP", "Greeks", "OI"],
                horizontal=True,
                key=f"fno_view_mode_{_uid}",
            )
        with col_filter:
            all_types = sorted(df["instrument_type"].unique().tolist()) if "instrument_type" in df.columns else []
            type_filter = st.multiselect(
                "Filter by Type", options=all_types, default=all_types,
                key="fno_type_filter"
            )
            if type_filter:
                df = df[df["instrument_type"].isin(type_filter)]

        # ── Dropdown Column Guide & Data Lineage ───────────────────────
        with st.expander("📖 Column Guide & Data Lineage — Sources, Calculation Formulas & Purpose", expanded=False):
            sel_col = st.selectbox(
                "🔍 Select a Column to Inspect Origin, Calculation Formula & Purpose:",
                [
                    "📋 All Columns (Complete Overview Table)",
                    "Underlying (Stock / Index Symbol)",
                    "Type (FUT / CE / PE)",
                    "Expiry (Contract Settlement Date)",
                    "Strike (Option Strike Price)",
                    "Qty (Net Open Position Size)",
                    "Avg Price (Weighted Cost Basis)",
                    "Live Price / LTP (Real-time Market Quote)",
                    "P&L (Unrealized Marked-to-Market Profit/Loss)",
                    "IV (Implied Volatility)",
                    "CMP / Spot (Underlying Cash Price)",
                    "Delta (Δ) (Directional Price Sensitivity)",
                    "Gamma (Γ) (Delta Acceleration Rate)",
                    "Theta (θ) (Daily Time Decay)",
                    "Vega (ν) (Volatility Sensitivity)",
                    "PoP (%) (Statistical Probability of Profit)",
                    "Volume (Cumulative Contracts Traded Today)",
                    "Bid (Best Buyer Price at Top of Book)",
                    "Ask (Best Seller Price at Top of Book)",
                    "Spread (Bid-Ask Liquidity Gap)",
                    "OI & OI Change (Open Interest Outstanding)",
                    "Broker (Execution Source / Account)",
                ],
                key=f"fno_col_guide_sel_{_uid}",
            )

            if sel_col.startswith("📋 All Columns"):
                st.markdown(r"""
### 📊 1. Core Position & LTP View Columns
| Column | Origin (Fetched vs Calculated) | Source / How It Is Calculated | Purpose & Trading Decision |
|---|---|---|---|
| **Underlying** | **Fetched** | Read directly from user tradebook / broker position feed. | Identifies which stock or index contract is being traded. |
| **Type** | **Fetched** | Read from broker contract master (`FUT`, `CE`, `PE`). | Clarifies payoff profile: linear directional exposure (`FUT`) vs asymmetrical rights (`CE`/`PE`). |
| **Expiry** | **Fetched** | Sourced from exchange instrument master (`YYYY-MM-DD`). | Identifies expiration cutoff; drives time decay rate and roll-over decisions. |
| **Strike** | **Fetched** | Contract specification from broker. Blank (`—`) for Futures. | Exercise threshold determining whether an option is In-The-Money (ITM), At-The-Money (ATM), or Out-Of-The-Money (OTM). |
| **Qty** | **Calculated** | Net sum of trades: `∑(Buy Qty) - ∑(Sell Qty)`.<br>• Green (+): Long<br>• Red (-): Short (Sold) | Shows total current market exposure. Determines position scale and portfolio directional risk. |
| **Avg Price** | **Calculated** | Weighted average execution price of open inventory via FIFO matching. | Cost benchmark used to calculate breakeven point and marked-to-market performance. |
| **Live Price** | **Fetched** | Real-time Last Traded Price (LTP) from **5paisa live market feed**. | Instant valuation of the contract; tells you current exit or entry price. |
| **P&L** | **Calculated** | **Long:** `(Live Price - Avg Price) × Qty`<br>**Short:** `(Avg Price - Live Price) × \|Qty\|` | Marked-to-market profit or loss. Used to enforce stop-loss rules and profit booking. |
| **IV** | **Hybrid** | **Fetched** from NSE Option Chain. If missing/deep ITM, **Calculated** via Black-76 bisection solver using futures forward. | Annualized market volatility expectations. High IV = high premiums (favors sellers); Low IV = cheap premiums (favors buyers). Deep ITM options labeled `Deep ITM`. |
| **Broker** | **Fetched** | Sourced from user account configuration or tradebook source. | Distinguishes whether positions are executed on 5paisa, Zerodha, or computed from tradebook FIFO. |

### 📐 2. Option Greeks View Columns
| Column | Origin (Fetched vs Calculated) | Source / How It Is Calculated | Purpose & Trading Decision |
|---|---|---|---|
| **CMP / Spot** | **Fetched** | Real-time cash equity market price from **5paisa / NSE**. | Ground-truth reference for where the underlying stock trades relative to option strikes. |
| **Delta (Δ)** | **Calculated** | Black-Scholes analytical formula:<br>• Calls: `N(d₁)` ($0$ to $+1$)<br>• Puts: `N(d₁) - 1` ($-1$ to $0$)<br>• Futures: $+1.0$ (Long) / $-1.0$ (Short)<br>• Deep ITM: $+1.0$ (CE) / $-1.0$ (PE) | Measures directional exposure: expected ₹ change in option price for a ₹1 change in underlying stock. |
| **Gamma (Γ)** | **Calculated** | Formula: `N'(d₁) / (S × σ × √T)`. Zero for Futures and Deep ITM options. | Measures rate of change of Delta per ₹1 stock move. Highest for ATM strikes near expiry; flags explosive gamma risk. |
| **Theta (θ)** | **Calculated** | Formula: `[ -(S × N'(d₁) × σ)/(2√T) - r K e^(-rT) N(d₂) ] / 365`. In ₹/share per day. | Quantifies daily time decay. Measures how much value option sellers capture each day the stock stays flat. |
| **Vega (ν)** | **Calculated** | Formula: `S × N'(d₁) × √T / 100`. In ₹/share per 1% change in IV. | Measures sensitivity to implied volatility. Shows risk exposure to volatility spikes or crushes. |
| **PoP (%)** | **Calculated** | Normal cumulative distribution:<br>• Short options: `(1 - \|Δ\|) × 100%`<br>• Long options: `\|Δ\| × 100%`<br>• Deep ITM: `100%` (favorable) or `0%` | Statistical probability that the option settles favorably at expiry without adjustment. |

### 📈 3. Open Interest (OI) & Market Depth View Columns
| Column | Origin (Fetched vs Calculated) | Source / How It Is Calculated | Purpose & Trading Decision |
|---|---|---|---|
| **Volume** | **Fetched** | Sourced from **5paisa Derivative Market Feed** (`TotalTradedQty`). | Total contract units traded today across the exchange. Gauges immediate market activity and liquidity. |
| **Bid** | **Fetched** | **5paisa Market Depth Level-1** (`client.fetch_market_depth`) & NSE Option Chain (`bidprice`). | Highest price any active buyer is offering right now (Top of Book). True market exit price for sellers. |
| **Ask** | **Fetched** | **5paisa Market Depth Level-1** (`client.fetch_market_depth`) & NSE Option Chain (`askPrice`). | Lowest price any active seller is offering right now (Top of Book). True market entry price for buyers. |
| **Spread** | **Calculated** | Formula: `Ask - Bid`. Shows `—` if bid or ask is missing. | Direct measure of execution slippage. Narrow spread = high liquidity; wide spread = high transaction cost. |
| **OI (Lakhs)** | **Fetched** | Sourced from **5paisa Option Chain** & **NSE India Option Chain** (`OpenInterest`). Divided by 100,000 for Lakhs. | Outstanding unsettled contracts across the exchange. Identifies major institutional strike walls and support/resistance. |
| **OI Change** | **Fetched** | Sourced from **5paisa Option Chain** (`ChangeInOI`) & **NSE Option Chain**. | Daily net buildup (+) or unwinding (-) of contracts. Positive = fresh positions; Negative = position liquidation. |
""")
            elif "Underlying" in sel_col:
                st.info(r"""
### 📌 Column: Underlying
* **Data Origin:** **Fetched**
* **Where It Is Fetched From:** Sourced from your broker transaction history / open positions table (`fno_open_positions` / `transactions` database).
* **How It Is Calculated:** No calculation. Direct ticker symbol extraction (e.g. `ASTRAL`, `BIOCON`, `BAJAJ-AUTO`, `NIFTY`).
* **Purpose & Use:** Identifies which company or market index this contract is derived from.
""")
            elif "Type" in sel_col:
                st.info(r"""
### 📌 Column: Type
* **Data Origin:** **Fetched**
* **Where It Is Fetched From:** Sourced directly from your uploaded trade file or broker position master.
* **How It Is Calculated:** No calculation. Categorized into:
  * `FUT`: Futures contract (linear payoff, margin obligations, 1-to-1 delta).
  * `CE`: Call Option (right to buy the stock at the strike price).
  * `PE`: Put Option (right to sell the stock at the strike price).
* **Purpose & Use:** Immediately defines whether your position has linear exposure (`FUT`) or asymmetric derivative rights (`CE`/`PE`).
""")
            elif "Expiry" in sel_col:
                st.info(r"""
### 📌 Column: Expiry
* **Data Origin:** **Fetched**
* **Where It Is Fetched From:** Sourced from exchange instrument master and broker contract tradebook.
* **How It Is Calculated:** Normalized to `YYYY-MM-DD`. Contracts expiring on or after today are classified as open positions.
* **Purpose & Use:** Specifies the settlement date. Essential for monitoring theta decay acceleration and scheduling contract rollovers before physical settlement.
""")
            elif "Strike" in sel_col:
                st.info(r"""
### 📌 Column: Strike
* **Data Origin:** **Fetched**
* **Where It Is Fetched From:** Sourced from the broker contract specification.
* **How It Is Calculated:** Displayed in rupees for options (`CE`/`PE`). Displayed as `—` for Futures because futures contracts do not have strike prices.
* **Purpose & Use:** The agreed contract execution price. Comparing Strike to current spot (CMP) determines whether the option is In-The-Money (ITM), At-The-Money (ATM), or Out-Of-The-Money (OTM).
""")
            elif "Qty" in sel_col:
                st.info(r"""
### 📌 Column: Qty (Quantity)
* **Data Origin:** **Calculated**
* **Where It Is Fetched From:** Sourced from user transaction records.
* **How It Is Calculated:** Net inventory formula:
  $$\text{Net Qty} = \sum (\text{Buy Trades}) - \sum (\text{Sell Trades})$$
  * Positive numbers (+ / Green): Long position (bought).
  * Negative numbers (- / Red): Short position (sold / written).
* **Purpose & Use:** Quantifies your exact open market exposure. Tells you how many shares or contract units you currently own or owe.
""")
            elif "Avg Price" in sel_col:
                st.info(r"""
### 📌 Column: Avg Price
* **Data Origin:** **Calculated**
* **Where It Is Fetched From:** Computed from uploaded user transactions.
* **How It Is Calculated:** Weighted average cost of open inventory via First-In-First-Out (FIFO) trade matching:
  $$\text{Avg Price} = \frac{\text{Total Net Trade Cost}}{\text{Open Net Quantity}}$$
* **Purpose & Use:** Your cost benchmark. Used as the baseline for calculating unrealized P&L and breakeven exit targets.
""")
            elif "Live Price" in sel_col:
                st.info(r"""
### 📌 Column: Live Price / LTP
* **Data Origin:** **Fetched**
* **Where It Is Fetched From:** Real-time stream from **5paisa Live Market Feed API** (`_batch_market_feed`).
* **How It Is Calculated:** Direct exchange Last Traded Price (LTP). If the contract has had zero trades today (common in illiquid OTM options early morning), it falls back to the broker's previous closing price.
* **Purpose & Use:** Real-time contract valuation. Matches your broker terminal watchlist and informs current marked-to-market decisions.
""")
            elif "P&L" in sel_col:
                st.info(r"""
### 📌 Column: P&L (Unrealized)
* **Data Origin:** **Calculated**
* **Where It Is Fetched From:** Derived from Live Price and Avg Price.
* **How It Is Calculated:** Real-time marked-to-market formula:
  * **Long Position ($Qty > 0$):** $(\text{Live Price} - \text{Avg Price}) \times Qty$
  * **Short Position ($Qty < 0$):** $(\text{Avg Price} - \text{Live Price}) \times |Qty|$
* **Purpose & Use:** Instant financial score of the position. Informs stop-loss triggers, trailing profits, and risk capital management.
""")
            elif "IV" in sel_col:
                st.info(r"""
### 📌 Column: IV (Implied Volatility)
* **Data Origin:** **Hybrid (Fetched & Calculated)**
* **Where It Is Fetched From:** 
  1. Primary: Fetched from **NSE India Option Chain API** (`impliedVolatility`).
  2. Secondary / Fallback: Calculated in-house via **Black-76 model** with bisection search.
* **How It Is Calculated:**
  * When exchange IV is missing, solves for $\sigma$ such that:
    $$\text{Market Premium} = e^{-rT} \left[ F \cdot N(d_1) - K \cdot N(d_2) \right]$$
    using the futures price $F$ (or $S \cdot e^{rT}$) as forward.
  * If the premium is below discounted intrinsic value (deep in-the-money with no time value), it is cleanly labeled **`Deep ITM`**.
  * Futures contracts display **`—`** (IV only applies to options).
* **Purpose & Use:** Measures market-expected annual price swings. High IV indicates rich premiums (great for selling options); low IV indicates cheap premiums (great for buying options).
""")
            elif "Spot" in sel_col or "CMP" in sel_col:
                st.info(r"""
### 📌 Column: CMP / Spot
* **Data Origin:** **Fetched**
* **Where It Is Fetched From:** Real-time feed from **5paisa Equity Cash Feed** / **NSE Cash Quote**.
* **How It Is Calculated:** Direct Last Traded Price of the underlying equity stock on the cash exchange.
* **Purpose & Use:** Anchors all option pricing. Comparing Spot to Strike reveals immediate intrinsic value.
""")
            elif "Delta" in sel_col:
                st.info(r"""
### 📌 Column: Delta (Δ)
* **Data Origin:** **Calculated**
* **Where It Is Fetched From:** Computed via Black-Scholes / Black-76 analytical formulas.
* **How It Is Calculated:**
  * **Call Option:** $\Delta = N(d_1)$ (ranges from $0.0$ to $+1.0$).
  * **Put Option:** $\Delta = N(d_1) - 1.0$ (ranges from $-1.0$ to $0.0$).
  * **Futures:** $+1.0000$ for Long FUT, $-1.0000$ for Short FUT.
  * **Deep ITM:** $+1.0000$ for CE, $-1.0000$ for PE.
* **Purpose & Use:** Directional exposure. Tells you how much your option premium moves for every ₹1 change in the underlying stock price.
""")
            elif "Gamma" in sel_col:
                st.info(r"""
### 📌 Column: Gamma (Γ)
* **Data Origin:** **Calculated**
* **Where It Is Fetched From:** Computed via Black-Scholes analytical formulas.
* **How It Is Calculated:**
  $$\Gamma = \frac{N'(d_1)}{S \cdot \sigma \cdot \sqrt{T}}$$
  * Zero for Futures and Deep ITM options. Highest for At-The-Money (ATM) options approaching expiry.
* **Purpose & Use:** Acceleration rate of Delta. High Gamma warns that Delta can swing wildly with small stock moves, common in near-expiry ATM options.
""")
            elif "Theta" in sel_col:
                st.info(r"""
### 📌 Column: Theta (θ)
* **Data Origin:** **Calculated**
* **Where It Is Fetched From:** Computed via Black-Scholes analytical formulas.
* **How It Is Calculated:** Daily time decay in ₹ per share per day:
  $$\theta_{\text{daily}} = \frac{1}{365} \left[ -\frac{S \cdot N'(d_1) \cdot \sigma}{2\sqrt{T}} - r K e^{-rT} N(d_2) \right]$$
  * Zero for Futures and Deep ITM options.
* **Purpose & Use:** Time decay. For option sellers, positive Theta decay puts money into your pocket every calendar day the stock stays flat.
""")
            elif "Vega" in sel_col:
                st.info(r"""
### 📌 Column: Vega (ν)
* **Data Origin:** **Calculated**
* **Where It Is Fetched From:** Computed via Black-Scholes analytical formulas.
* **How It Is Calculated:** Change in ₹ per share for a 1% change in Implied Volatility:
  $$\nu = \frac{S \cdot N'(d_1) \cdot \sqrt{T}}{100}$$
  * Zero for Futures and Deep ITM options.
* **Purpose & Use:** Volatility risk. High Vega means the option is heavily exposed to changes in IV (e.g. earnings announcements or market sentiment shifts).
""")
            elif "PoP" in sel_col:
                st.info(r"""
### 📌 Column: PoP (%) (Probability of Profit)
* **Data Origin:** **Calculated**
* **Where It Is Fetched From:** Statistical calculation based on the normal distribution of log-returns.
* **How It Is Calculated:**
  * **Short Option (Sold):** $(1 - |\Delta|) \times 100\%$ (probability of expiring out-of-the-money).
  * **Long Option (Bought):** $|\Delta| \times 100\%$.
  * **Deep ITM:** $100\%$ if favorable to trade direction, $0\%$ if unfavorable.
* **Purpose & Use:** Quantifies statistical odds that the position settles profitably at expiry without requiring adjustment.
""")
            elif "Volume" in sel_col:
                st.info(r"""
### 📌 Column: Volume
* **Data Origin:** **Fetched**
* **Where It Is Fetched From:** Sourced from **5paisa Derivative Market Feed** (`TotalTradedQty`) / **NSE Option Chain**.
* **How It Is Calculated:** Direct cumulative total of contracts traded across the exchange today.
* **Purpose & Use:** Liquidity indicator. High volume ensures minimal slippage upon exit; low volume warns of illiquid exit traps.
""")
            elif "Bid" in sel_col:
                st.info(r"""
### 📌 Column: Bid
* **Data Origin:** **Fetched**
* **Where It Is Fetched From:** **5paisa Market Depth Level-1** (`client.fetch_market_depth`) & **NSE Option Chain** (`bidprice`).
* **How It Is Calculated:** The highest price any buyer is currently willing to pay in the exchange order book. Shows `—` if no active buy order exists.
* **Purpose & Use:** The immediate market exit price for option sellers or position liquidations.
""")
            elif "Ask" in sel_col:
                st.info(r"""
### 📌 Column: Ask
* **Data Origin:** **Fetched**
* **Where It Is Fetched From:** **5paisa Market Depth Level-1** (`client.fetch_market_depth`) & **NSE Option Chain** (`askPrice`).
* **How It Is Calculated:** The lowest price any seller is currently willing to accept in the exchange order book. Shows `—` if no active sell order exists.
* **Purpose & Use:** The immediate market entry price or buyback price for closing short positions.
""")
            elif "Spread" in sel_col:
                st.info(r"""
### 📌 Column: Spread
* **Data Origin:** **Calculated**
* **Where It Is Fetched From:** Derived from fetched Bid and Ask.
* **How It Is Calculated:**
  $$\text{Spread} = \text{Ask} - \text{Bid}$$
  * Displays `—` if either Bid or Ask is missing (no active book).
* **Purpose & Use:** Liquidity gap and round-trip execution penalty. A wide spread warns that exiting at Market will incur immediate slippage losses.
""")
            elif "OI" in sel_col:
                st.info(r"""
### 📌 Column: OI (Lakhs) & OI Change
* **Data Origin:** **Fetched**
* **Where It Is Fetched From:** **5paisa Option Chain** (`OpenInterest`, `ChangeInOI`) & **NSE Option Chain** (`openInterest`, `changeinOpenInterest`).
* **How It Is Calculated:**
  * **OI (Lakhs):** Outstanding contracts divided by 100,000 for clean readability (e.g. `1.50 L` = 150,000 shares).
  * **OI Change:** Net contracts added (+) or unwound (-) during today's trading session.
* **Purpose & Use:** Identifies institutional positioning. Heavy OI indicates major support/resistance barriers where market makers hold large inventory.
""")
            elif "Broker" in sel_col:
                st.info(r"""
### 📌 Column: Broker
* **Data Origin:** **Fetched**
* **Where It Is Fetched From:** Account profile settings and tradebook execution file metadata.
* **How It Is Calculated:** Shows the name of the broker (e.g. `5paisa`, `Zerodha`) or `computed` if derived from uploaded trade transaction history.
* **Purpose & Use:** Multi-account clarity. Lets you know which trading account holds the position.
""")

        def _fmt_qty(val, itype):
            try:
                v = float(val)
                if v == 0:
                    return "—"
                sign = "+" if v > 0 else ""
                return f"{sign}{int(v):,}"
            except Exception:
                return str(val)

        display_rows = []
        for _, row in df.iterrows():
            itype   = str(row.get("instrument_type", ""))
            qty_raw = row.get("open_qty", 0)
            try:
                qty_f = float(qty_raw or 0)
            except Exception:
                qty_f = 0.0

            if itype in ("CE", "PE"):
                if qty_f < 0:
                    qty_disp = f"{int(abs(qty_f)):,}  (Sold)"
                elif qty_f > 0:
                    qty_disp = f"{int(qty_f):,}  (Bought)"
                else:
                    qty_disp = "—"
            else:
                qty_disp = _fmt_qty(qty_f, itype)

            live_price_raw = row.get("live_price")
            live_price_disp = fmt_inr(live_price_raw) if live_price_raw is not None else "—"
            strike_disp = f"{float(row.get('strike_price', 0) or 0):,.0f}" if itype in ("CE", "PE") else "—"
            expiry_disp = str(row.get("expiry_date", "") or "")[:10]
            underlying_disp = row.get("underlying", "")

            iv_raw = row.get("iv")
            if str(iv_raw).strip() == "Deep ITM":
                iv_disp = "Deep ITM"
            elif _ok(iv_raw) and itype in ("CE", "PE"):
                try:
                    iv_disp = f"{float(iv_raw):.1f}%"
                except Exception:
                    iv_disp = f"{iv_raw}%"
            else:
                iv_disp = "—"

            if fno_view_mode == "LTP":
                live_pnl_raw = row.get("live_pnl")
                live_pnl_disp = fmt_inr(live_pnl_raw) if live_pnl_raw is not None else "—"

                display_rows.append({
                    "Underlying": underlying_disp,
                    "Type":       itype,
                    "Expiry":     expiry_disp,
                    "Strike":     strike_disp,
                    "Qty":        qty_disp,
                    "Avg Price":  fmt_inr(float(row.get("avg_price", 0) or 0)),
                    "Live Price": live_price_disp,
                    "P&L":        live_pnl_disp,
                    "IV":         iv_disp,
                    "Broker":     row.get("broker", ""),
                })

            elif fno_view_mode == "Greeks":
                spot_raw = row.get("spot_price") or row.get("live_price")
                spot_disp = fmt_inr(float(spot_raw)) if (_ok(spot_raw) and float(spot_raw or 0) > 0) else "—"

                delta_raw = row.get("delta")
                gamma_raw = row.get("gamma")
                theta_raw = row.get("theta")
                vega_raw = row.get("vega")
                pop_raw = row.get("pop")

                # Fallback Greeks computation if missing
                if not _ok(delta_raw) and itype in ("CE", "PE"):
                    if str(iv_raw).strip() == "Deep ITM":
                        delta_raw = 1.0 if itype == "CE" else -1.0
                        gamma_raw = 0.0
                        theta_raw = 0.0
                        vega_raw = 0.0
                        pop_raw = 100.0 if ((itype == "CE" and qty_f > 0) or (itype == "PE" and qty_f < 0)) else 0.0
                    elif _ok(iv_raw) and float(iv_raw or 0) > 0:
                        try:
                            from backend.services.analysis_service import compute_option_greeks
                            s_val = float(spot_raw or 0)
                            k_val = float(row.get("strike_price") or 0)
                            if s_val > 0 and k_val > 0 and expiry_disp:
                                import datetime as _dt_g
                                e_dt = _dt_g.datetime.strptime(expiry_disp, "%Y-%m-%d").date()
                                dte_val = max(1, (e_dt - _dt_g.date.today()).days)
                                gc = compute_option_greeks(s_val, k_val, dte_val / 365.0, 0.07, float(iv_raw) / 100.0, itype)
                                delta_raw = gc.get("delta")
                                gamma_raw = gc.get("gamma")
                                theta_raw = gc.get("theta_per_day")
                                vega_raw = gc.get("vega")
                                if delta_raw is not None:
                                    abs_d = abs(delta_raw)
                                    pop_raw = round((1 - abs_d) * 100, 1) if qty_f < 0 else round(abs_d * 100, 1)
                        except Exception:
                            pass

                if itype == "FUT" and not _ok(delta_raw):
                    delta_raw = 1.0 if qty_f > 0 else (-1.0 if qty_f < 0 else 0.0)
                    gamma_raw = 0.0
                    theta_raw = 0.0
                    vega_raw = 0.0

                def _fmt_delta_val(v):
                    if not _ok(v): return "—"
                    try: return f"{float(v):+.4f}"
                    except: return str(v)

                def _fmt_gamma_val(v):
                    if not _ok(v): return "—"
                    try: return f"{float(v):.4f}"
                    except: return str(v)

                def _fmt_theta_val(v):
                    if not _ok(v): return "—"
                    try: return f"₹{float(v):.2f}/d"
                    except: return str(v)

                def _fmt_vega_val(v):
                    if not _ok(v): return "—"
                    try: return f"₹{float(v):.2f}"
                    except: return str(v)

                def _fmt_pop_val(v):
                    if not _ok(v): return "—"
                    try: return f"{float(v):.1f}%"
                    except: return str(v)

                display_rows.append({
                    "Underlying": underlying_disp,
                    "Type":       itype,
                    "Expiry":     expiry_disp,
                    "Strike":     strike_disp,
                    "Qty":        qty_disp,
                    "CMP / Spot": spot_disp,
                    "Delta (Δ)":  _fmt_delta_val(delta_raw),
                    "Gamma (Γ)":  _fmt_gamma_val(gamma_raw),
                    "Theta (θ)":  _fmt_theta_val(theta_raw),
                    "Vega (ν)":   _fmt_vega_val(vega_raw),
                    "IV":         iv_disp,
                    "PoP (%)":    _fmt_pop_val(pop_raw),
                })

            else:  # OI View
                vol_raw = row.get("volume")
                if vol_raw is not None and float(vol_raw or 0) > 0:
                    try:
                        vol_disp = f"{int(float(vol_raw)):,}"
                    except Exception:
                        vol_disp = str(vol_raw)
                else:
                    vol_disp = "—"

                is_mkt_closed = bool(row.get("is_market_closed", True))
                last_close_dt = str(row.get("last_closed_date", "") or "")

                bid_raw = row.get("bid_price")
                if _ok(bid_raw) and float(bid_raw or 0) > 0:
                    try:
                        bid_val_str = fmt_inr(float(bid_raw))
                    except Exception:
                        bid_val_str = f"₹{float(bid_raw):,.2f}"
                    bid_disp = f"{bid_val_str} (Close)" if is_mkt_closed else bid_val_str
                else:
                    bid_disp = "—"

                ask_raw = row.get("ask_price")
                if _ok(ask_raw) and float(ask_raw or 0) > 0:
                    try:
                        ask_val_str = fmt_inr(float(ask_raw))
                    except Exception:
                        ask_val_str = f"₹{float(ask_raw):,.2f}"
                    ask_disp = f"{ask_val_str} (Close)" if is_mkt_closed else ask_val_str
                else:
                    ask_disp = "—"

                spread_raw = row.get("bid_ask_spread")
                if _ok(spread_raw) and float(spread_raw or 0) >= 0 and _ok(bid_raw) and _ok(ask_raw) and float(bid_raw or 0) > 0 and float(ask_raw or 0) > 0:
                    try:
                        spread_disp = fmt_inr(float(spread_raw))
                    except Exception:
                        spread_disp = f"₹{float(spread_raw):,.2f}"
                else:
                    spread_disp = "—"

                oi_raw = row.get("oi")
                def _fmt_oi_val(v):
                    if not _ok(v): return "—"
                    try:
                        f = float(v)
                        if f <= 0: return "—"
                        if f >= 100000:
                            return f"{f / 100000:.2f} L"
                        elif f >= 1000:
                            return f"{f / 1000:.1f} K"
                        return f"{int(f):,}"
                    except Exception:
                        return str(v)

                oi_disp = _fmt_oi_val(oi_raw)

                oi_chg_raw = row.get("oi_change")
                oi_pchg_raw = row.get("oi_pchange")
                def _fmt_oi_chg(v, pchg):
                    if not _ok(v): return "—"
                    try:
                        f = float(v)
                        if f == 0: return "0"
                        sign = "+" if f > 0 else ""
                        if abs(f) >= 100000:
                            s = f"{sign}{f / 100000:.2f} L"
                        elif abs(f) >= 1000:
                            s = f"{sign}{f / 1000:.1f} K"
                        else:
                            s = f"{sign}{int(f):,}"
                        if pchg is not None:
                            try:
                                s += f" ({sign}{float(pchg):.1f}%)"
                            except:
                                pass
                        return s
                    except Exception:
                        return str(v)

                oi_chg_disp = _fmt_oi_chg(oi_chg_raw, oi_pchg_raw)

                display_rows.append({
                    "Underlying": underlying_disp,
                    "Type":       itype,
                    "Expiry":     expiry_disp,
                    "Strike":     strike_disp,
                    "Qty":        qty_disp,
                    "Live Price": live_price_disp,
                    "OI (Lakhs)": oi_disp,
                    "OI Change":  oi_chg_disp,
                    "Volume":     vol_disp,
                    "Bid":        bid_disp,
                    "Ask":        ask_disp,
                    "Spread":     spread_disp,
                })

        disp = pd.DataFrame(display_rows)
        def _color_pnl(val):
            if val == "—":
                return ""
            try:
                # Strip "₹" and "," to parse the float
                n = float(str(val).replace("₹","").replace(",",""))
                if n > 0: return "color:#6fcf97;font-weight:bold"
                if n < 0: return "color:#f48fb1;font-weight:bold"
            except:
                pass
            return ""

        def _color_qty_disp(val):
            if val == "—":
                return "color:#888"
            if "Sold" in str(val) or str(val).startswith("-"):
                return "color:#f48fb1;font-weight:bold"
            if "Bought" in str(val) or str(val).startswith("+"):
                return "color:#6fcf97;font-weight:bold"
            return ""

        def _color_delta(val):
            if val == "—": return ""
            try:
                n = float(str(val).replace("+", ""))
                if n > 0: return "color:#6fcf97;font-weight:bold"
                if n < 0: return "color:#f48fb1;font-weight:bold"
            except:
                pass
            return ""

        def _color_oi_chg(val):
            if val == "—": return ""
            if str(val).startswith("+"): return "color:#6fcf97;font-weight:bold"
            if str(val).startswith("-"): return "color:#f48fb1;font-weight:bold"
            return ""

        try:
            styled = disp.style.map(_color_qty_disp, subset=["Qty"])
            if "P&L" in disp.columns:
                styled = styled.map(_color_pnl, subset=["P&L"])
            if "Delta (Δ)" in disp.columns:
                styled = styled.map(_color_delta, subset=["Delta (Δ)"])
            if "OI Change" in disp.columns:
                styled = styled.map(_color_oi_chg, subset=["OI Change"])
        except AttributeError:
            styled = disp.style.applymap(_color_qty_disp, subset=["Qty"])
            if "P&L" in disp.columns:
                styled = styled.applymap(_color_pnl, subset=["P&L"])
            if "Delta (Δ)" in disp.columns:
                styled = styled.applymap(_color_delta, subset=["Delta (Δ)"])
            if "OI Change" in disp.columns:
                styled = styled.applymap(_color_oi_chg, subset=["OI Change"])

        st.dataframe(styled, width="stretch")

        if "instrument_type" in df.columns and len(df) > 0:
            st.caption(f"**{len(df)} open position(s)**")
            type_counts = df.groupby("instrument_type").size().reset_index(name="count")
            metric_cols = st.columns(max(len(type_counts), 1))
            for i, tc_row in type_counts.iterrows():
                metric_cols[i % len(metric_cols)].metric(
                    tc_row["instrument_type"], tc_row["count"]
                )
    else:
        if has_fno_uploads:
            st.info("No open F&O positions found. All contracts may have expired.")
        else:
            st.info("Upload F&O transaction files to see open positions here.")

    # ── Section: Monthly Rollover & Carry-Forward Analyzer ─────────────────
    st.divider()
    st.subheader("🔄 Monthly Rollover & Carry-Forward Analyzer")
    st.caption("Check which monthly positions were carried forward / rolled into the next month vs which were closed or expired at a loss without rollover.")

    _roll_months_key = f"rollover_avail_months_{_uid}"
    if _roll_months_key not in st.session_state:
        try:
            _initial_roll = get_fno_rollover_analysis(_uid)
            st.session_state[_roll_months_key] = _initial_roll.get("available_months", [])
        except Exception:
            st.session_state[_roll_months_key] = []

    _avail_months = st.session_state.get(_roll_months_key) or []

    if not _avail_months:
        st.info("ℹ️ No monthly expiry data found. Upload F&O trade files in the Upload & Manage tab to analyze rollovers.")
    else:
        def _fmt_ym_label(ym_str: str) -> str:
            try:
                from datetime import datetime as _dt
                return _dt.strptime(ym_str, "%Y-%m").strftime("%B %Y")
            except Exception:
                return ym_str

        # Auto-pick October if available, else first available
        _default_src_idx = 0
        for idx, ym in enumerate(_avail_months):
            if ym.endswith("-10"):
                _default_src_idx = idx
                break

        _col_m1, _col_m2, _col_m3 = st.columns([3, 3, 1])
        with _col_m1:
            sel_source_ym = st.selectbox(
                "📅 Source Expiry Month (e.g. October)",
                options=_avail_months,
                index=_default_src_idx,
                format_func=_fmt_ym_label,
                key=f"fno_rollover_src_{_uid}"
            )

        def _get_next_ym(ym: str) -> str:
            try:
                parts = ym.split("-")
                y, m = int(parts[0]), int(parts[1])
                return f"{y+1:04d}-01" if m == 12 else f"{y:04d}-{m+1:02d}"
            except Exception:
                return ""

        _calc_next_ym = _get_next_ym(sel_source_ym)
        _target_opts = list(_avail_months)
        if _calc_next_ym and _calc_next_ym not in _target_opts:
            _target_opts.append(_calc_next_ym)
        _target_opts.sort(reverse=True)

        _default_tgt_idx = 0
        if _calc_next_ym in _target_opts:
            _default_tgt_idx = _target_opts.index(_calc_next_ym)

        with _col_m2:
            sel_target_ym = st.selectbox(
                "🎯 Target Rollover Month (e.g. November)",
                options=_target_opts,
                index=_default_tgt_idx,
                format_func=_fmt_ym_label,
                key=f"fno_rollover_tgt_{_uid}"
            )

        with _col_m3:
            st.write("")
            st.write("")
            _roll_refresh = st.button("🔄 Analyze", key=f"roll_refresh_{_uid}", help="Re-run rollover matching")

        _roll_cache_key = f"roll_data_{_uid}_{sel_source_ym}_{sel_target_ym}"
        if _roll_refresh or _roll_cache_key not in st.session_state:
            try:
                with st.spinner(f"Analyzing {sel_source_ym} vs {sel_target_ym} rollovers…"):
                    st.session_state[_roll_cache_key] = get_fno_rollover_analysis(
                        _uid, source_month=sel_source_ym, target_month=sel_target_ym
                    )
            except Exception as _re:
                st.error(f"Error analyzing rollovers: {_re}")
                st.session_state[_roll_cache_key] = {}

        _roll_resp = st.session_state.get(_roll_cache_key) or {}
        _roll_summary = _roll_resp.get("summary", {})
        _roll_rows = _roll_resp.get("rows", [])

        if _roll_summary:
            _src_lbl = _fmt_ym_label(sel_source_ym)
            _tgt_lbl = _fmt_ym_label(sel_target_ym)

            _k1, _k2, _k3, _k4 = st.columns(4)
            _k1.metric(f"Total {_src_lbl} Positions", _roll_summary.get("total_positions", 0))
            _k2.metric(f"✅ Rolled into {_tgt_lbl}", _roll_summary.get("rolled_count", 0))
            _k3.metric("❌ NOT Carried Forward", _roll_summary.get("not_rolled_count", 0))

            _loss_unrolled = float(_roll_summary.get("not_rolled_loss", 0.0) or 0.0)
            _net_unrolled = float(_roll_summary.get("not_rolled_net_pnl", 0.0) or 0.0)
            _k4.metric(
                "Loss on Unrolled Positions",
                fmt_inr(-_loss_unrolled) if _loss_unrolled > 0 else "₹0.00",
                delta=f"Net P&L: {fmt_inr(_net_unrolled)}",
                delta_color="inverse" if _loss_unrolled > 0 else "normal"
            )

        if not _roll_rows:
            st.info(f"No expired or closed F&O contracts found for {_fmt_ym_label(sel_source_ym)}.")
        else:
            _flt_col1, _flt_col2 = st.columns([3, 1])
            with _flt_col1:
                _roll_filter = st.radio(
                    "Filter View",
                    options=[
                        "All Positions",
                        "🔴 NOT Carried Forward (Losses Only)",
                        "❌ All NOT Carried Forward",
                        "✅ Carried Forward (Rolled to Next Month)"
                    ],
                    horizontal=True,
                    key=f"roll_filter_{_uid}"
                )

            _filtered_rows = _roll_rows
            if _roll_filter == "🔴 NOT Carried Forward (Losses Only)":
                _filtered_rows = [r for r in _roll_rows if not r.get("is_carried_forward") and r.get("is_loss")]
            elif _roll_filter == "❌ All NOT Carried Forward":
                _filtered_rows = [r for r in _roll_rows if not r.get("is_carried_forward")]
            elif _roll_filter == "✅ Carried Forward (Rolled to Next Month)":
                _filtered_rows = [r for r in _roll_rows if r.get("is_carried_forward")]

            if not _filtered_rows:
                st.info("No positions match the selected filter.")
            else:
                _disp_rows = []
                for r in _filtered_rows:
                    _pnl_val = float(r.get("oct_pnl", 0) or 0)
                    _pnl_str = fmt_inr(_pnl_val)
                    if _pnl_val > 0:
                        _pnl_str = f"+{_pnl_str}"

                    _spread_val = r.get("roll_spread")
                    _spread_str = "—"
                    if _spread_val is not None:
                        _spread_str = f"{'+' if _spread_val > 0 else ''}{fmt_inr(_spread_val)}"

                    _disp_rows.append({
                        "Underlying":           r.get("underlying", ""),
                        "Oct Contract":         r.get("oct_contract", ""),
                        "Oct Expiry":           r.get("oct_expiry", ""),
                        "Oct Qty":              r.get("oct_qty", "—"),
                        "Oct Buy Avg (₹)":      fmt_inr(r.get("oct_buy_avg", 0)),
                        "Oct Sell Avg (₹)":     fmt_inr(r.get("oct_sell_avg", 0)),
                        "Oct Realized P&L":     _pnl_str,
                        "Carry-Forward Status": r.get("status", ""),
                        "Matching Nov Contract": r.get("nov_contract", "—"),
                        "Nov Qty":              r.get("nov_qty", "—"),
                        "Nov Entry (₹)":        fmt_inr(r.get("nov_entry_price")) if r.get("nov_entry_price") else "—",
                        "Roll Spread (₹)":      _spread_str,
                        "Nov Status":           r.get("nov_status", "—"),
                    })

                _df_roll = pd.DataFrame(_disp_rows)

                def _color_roll_pnl(val):
                    try:
                        v = float(str(val).replace(",", "").replace("₹", "").replace("+", "").strip())
                        if v > 0: return "color:#6fcf97;font-weight:bold"
                        if v < 0: return "color:#f48fb1;font-weight:bold"
                    except Exception:
                        pass
                    return ""

                def _color_roll_status(val):
                    s = str(val)
                    if "NOT Carried" in s:
                        return "color:#ff5252;font-weight:bold"
                    if "Rolled" in s:
                        return "color:#6fcf97;font-weight:bold"
                    if "Delivery" in s:
                        return "color:#64b5f6;font-weight:bold"
                    return ""

                try:
                    _styled_roll = _df_roll.style \
                        .map(_color_roll_pnl, subset=["Oct Realized P&L"]) \
                        .map(_color_roll_status, subset=["Carry-Forward Status"])
                except AttributeError:
                    _styled_roll = _df_roll.style \
                        .applymap(_color_roll_pnl, subset=["Oct Realized P&L"]) \
                        .applymap(_color_roll_status, subset=["Carry-Forward Status"])

                st.dataframe(_styled_roll, width="stretch", hide_index=True)

    # ── Open Positions Prediction ─────────────────────────────────────────
    with st.expander("🔮 Prediction", expanded=False):
        st.caption("1-Month Mean, Std Deviation, and Sigma-based prediction targets for current open positions.")
        pos_data = st.session_state.get("fno_pos_data", [])
        type_filter_active = st.session_state.get("fno_type_filter")
        if type_filter_active and pos_data:
            filtered_pos = [p for p in pos_data if p.get("instrument_type") in type_filter_active]
        else:
            filtered_pos = pos_data or []

        if not filtered_pos:
            st.info("No open F&O positions found to generate predictions.")
        else:
            symbols = sorted(list(set(str(p.get("underlying", "")).strip().upper() for p in filtered_pos if p.get("underlying"))))
            symbols_key = ",".join(symbols)

            pred_c1, pred_c2 = st.columns([1, 4])
            _pred_refresh = pred_c1.button("🔄 Refresh Prediction", key="fno_pred_refresh_btn")
            _pred_cache_key = f"fno_pred_batch_{_uid}_{symbols_key}"
            if _pred_refresh:
                st.session_state.pop(_pred_cache_key, None)

            pred_batch = _lazy(_pred_cache_key, get_impact_quick_batch, symbols, force=_pred_refresh) or {}

            from backend.services.engine_price_fetch import fetch_next_month_fut_prices
            _fut_pos = [p for p in filtered_pos if str(p.get("instrument_type", "")).upper() == "FUT"]
            _next_fut_cache_key = f"fno_next_fut_batch_{_uid}_{symbols_key}"
            if _pred_refresh:
                st.session_state.pop(_next_fut_cache_key, None)
            next_futs = _lazy(_next_fut_cache_key, fetch_next_month_fut_prices, _fut_pos, force=_pred_refresh) or {}

            pred_rows = []
            for row in filtered_pos:
                underlying = str(row.get("underlying", "")).strip().upper()
                itype = str(row.get("instrument_type", ""))
                expiry = str(row.get("expiry_date", "") or "")[:10]

                qty_raw = row.get("open_qty", 0)
                try:
                    qty_f = float(qty_raw or 0)
                except Exception:
                    qty_f = 0.0

                if itype in ("CE", "PE"):
                    if qty_f < 0:
                        qty_disp = f"{int(abs(qty_f)):,}  (Sold)"
                    elif qty_f > 0:
                        qty_disp = f"{int(qty_f):,}  (Bought)"
                    else:
                        qty_disp = "—"
                else:
                    sign = "+" if qty_f > 0 else ""
                    qty_disp = f"{sign}{int(qty_f):,}" if qty_f != 0 else "—"

                strike_raw = row.get("strike_price", 0)
                try:
                    strike_val = float(strike_raw or 0)
                except Exception:
                    strike_val = 0.0
                strike_disp = f"{strike_val:,.0f}" if itype in ("CE", "PE") and strike_val > 0 else "—"

                try:
                    avg_price = float(row.get("avg_price", 0) or 0)
                except Exception:
                    avg_price = 0.0
                avg_price_disp = fmt_inr(avg_price)

                try:
                    opt_price = float(row.get("live_price", 0) or 0)
                except Exception:
                    opt_price = 0.0
                opt_price_disp = fmt_inr(opt_price) if opt_price > 0 else "—"

                sym_stat = pred_batch.get(underlying, {}) if pred_batch else {}
                price_levels = sym_stat.get("price_levels", {}) or {}
                mmm_1m = sym_stat.get("mmm_1m", {}) or {}

                try:
                    ltp = float(price_levels.get("ltp", 0) or 0)
                except Exception:
                    ltp = 0.0
                if ltp <= 0 and itype == "FUT" and opt_price > 0:
                    ltp = opt_price

                ltp_disp = fmt_inr(ltp) if ltp > 0 else "—"

                mean_1m = float(mmm_1m.get("mean", 0) or 0)
                std_dev_1m = float(mmm_1m.get("std_dev", 0) or 0)

                target_price = 0.0
                if std_dev_1m > 0 and mean_1m > 0 and ltp > 0:
                    sigma = (ltp - mean_1m) / std_dev_1m
                    mean_disp = fmt_inr(mean_1m)
                    std_disp = f"₹{std_dev_1m:,.2f} ({sigma:+.2f}σ)"

                    if sigma >= 0:
                        lower = math.floor(sigma)
                        mid_sigma = lower + 0.5
                    else:
                        upper = math.ceil(sigma)
                        mid_sigma = upper - 0.5

                    target_price = mean_1m + (mid_sigma * std_dev_1m)
                    pred_disp = f"{mid_sigma:+.1f}σ (₹{target_price:,.2f})"
                else:
                    mean_disp = fmt_inr(mean_1m) if mean_1m > 0 else "—"
                    std_disp = f"₹{std_dev_1m:,.2f}" if std_dev_1m > 0 else "—"
                    pred_disp = "—"

                # Calculate Expected P/L as per CE, PE, or FUT contract payoff
                exp_pnl = None
                abs_qty = abs(qty_f)
                if target_price > 0 and abs_qty > 0:
                    if itype == "CE":
                        intrinsic = max(0.0, target_price - strike_val)
                        if qty_f < 0:  # Sold Call (Short)
                            exp_pnl = abs_qty * (avg_price - intrinsic)
                        else:          # Bought Call (Long)
                            exp_pnl = abs_qty * (intrinsic - avg_price)
                    elif itype == "PE":
                        intrinsic = max(0.0, strike_val - target_price)
                        if qty_f < 0:  # Sold Put (Short)
                            exp_pnl = abs_qty * (avg_price - intrinsic)
                        else:          # Bought Put (Long)
                            exp_pnl = abs_qty * (intrinsic - avg_price)
                    elif itype == "FUT":
                        if qty_f > 0:  # Long Futures
                            exp_pnl = abs_qty * (target_price - avg_price)
                        else:          # Short Futures
                            exp_pnl = abs_qty * (avg_price - target_price)

                if exp_pnl is not None:
                    sign_pnl = "+" if exp_pnl > 0 else ("-" if exp_pnl < 0 else "")
                    pnl_disp = f"{sign_pnl}₹{abs(exp_pnl):,.2f}"
                else:
                    pnl_disp = "—"

                # ── Futures Rollover & Discount Strategy ─────────────────
                if itype == "FUT":
                    fut_cur = opt_price if opt_price > 0 else 0.0
                    spot_val = ltp if ltp > 0 else 0.0
                    next_info = next_futs.get(underlying, {}) if next_futs else {}
                    fut_next = float(next_info.get("next_ltp", 0.0) or 0.0)
                    fut_next_disp = fmt_inr(fut_next) if fut_next > 0 else "—"

                    if fut_cur > 0 and spot_val > 0:
                        cur_discount = (fut_cur < spot_val)
                        next_discount = (fut_next > 0 and fut_next < spot_val)

                        if cur_discount and next_discount:
                            fut_action_disp = "🚨 SELL NOW & 🔄 BUY NEXT"
                        elif cur_discount and not next_discount:
                            fut_action_disp = "🚨 SELL NOW"
                        elif not cur_discount and next_discount:
                            fut_action_disp = "✅ HOLD (Next Cheap)"
                        else:
                            fut_action_disp = "✅ HOLD"
                    else:
                        fut_action_disp = "—"
                else:
                    fut_next_disp = "—"
                    fut_action_disp = "—"

                pred_rows.append({
                    "Stock": underlying,
                    "Type": itype,
                    "Expiry": expiry,
                    "Strike": strike_disp,
                    "Qty": qty_disp,
                    "Avg Price": avg_price_disp,
                    "Spot Price": ltp_disp,
                    "Option / Fut Price": opt_price_disp,
                    "Next Fut LTP": fut_next_disp,
                    "1M Mean": mean_disp,
                    "1M Std Dev": std_disp,
                    "Prediction Point": pred_disp,
                    "Exp. P/L": pnl_disp,
                    "Fut Rollover Action": fut_action_disp,
                })

            pred_df = pd.DataFrame(pred_rows)

            def _color_pred_qty(val):
                if val == "—":
                    return "color:#888"
                if "Sold" in str(val) or str(val).startswith("-"):
                    return "color:#f48fb1;font-weight:bold"
                if "Bought" in str(val) or str(val).startswith("+"):
                    return "color:#6fcf97;font-weight:bold"
                return ""

            def _color_pred_sigma(val):
                if not val or val == "—":
                    return ""
                if "(+" in str(val):
                    return "color:#6fcf97"
                if "(-" in str(val):
                    return "color:#f48fb1"
                return ""

            def _color_pred_point(val):
                if not val or val == "—":
                    return ""
                if str(val).startswith("+"):
                    return "color:#6fcf97;font-weight:bold"
                if str(val).startswith("-"):
                    return "color:#f48fb1;font-weight:bold"
                return ""

            def _color_pnl_val(val):
                if not val or val == "—":
                    return ""
                if str(val).startswith("+"):
                    return "color:#6fcf97;font-weight:bold"
                if str(val).startswith("-"):
                    return "color:#f48fb1;font-weight:bold"
                return ""

            def _color_fut_action(val):
                if not val or val == "—":
                    return ""
                if "SELL NOW & 🔄 BUY NEXT" in str(val):
                    return "color:#ffa726;font-weight:bold"
                if "SELL NOW" in str(val):
                    return "color:#f48fb1;font-weight:bold"
                if "Next Cheap" in str(val):
                    return "color:#64b5f6;font-weight:bold"
                if "HOLD" in str(val):
                    return "color:#6fcf97;font-weight:bold"
                return ""

            try:
                styled_pred = pred_df.style.map(_color_pred_qty, subset=["Qty"])
                styled_pred = styled_pred.map(_color_pred_sigma, subset=["1M Std Dev"])
                styled_pred = styled_pred.map(_color_pred_point, subset=["Prediction Point"])
                styled_pred = styled_pred.map(_color_pnl_val, subset=["Exp. P/L"])
                styled_pred = styled_pred.map(_color_fut_action, subset=["Fut Rollover Action"])
            except AttributeError:
                styled_pred = pred_df.style.applymap(_color_pred_qty, subset=["Qty"])
                styled_pred = styled_pred.applymap(_color_pred_sigma, subset=["1M Std Dev"])
                styled_pred = styled_pred.applymap(_color_pred_point, subset=["Prediction Point"])
                styled_pred = styled_pred.applymap(_color_pnl_val, subset=["Exp. P/L"])
                styled_pred = styled_pred.applymap(_color_fut_action, subset=["Fut Rollover Action"])

            st.dataframe(styled_pred, width="stretch", hide_index=True)

            with st.expander("ℹ️ Table Guide & Payoff Calculation Notes", expanded=False):
                st.markdown(r"""
**How Columns Are Calculated:**
- **Spot Price**: Current live market price of the underlying equity share in the cash segment. The 1-Month Mean, Std Dev, and Sigma predictions are calculated on this cash spot series.
- **Option / Fut Price**: Live option premium (for CE/PE) or live contract price for the current month (for FUT) directly from your Open Positions.
- **Next Fut LTP**: Live market price of the next month's futures contract .
- **Avg Price**: The entry price / premium collected or paid when the position was opened.
- **Prediction Point**: The target price computed at the mid-point of the current $\sigma$ band:
  $$\sigma = \frac{\text{LTP} - \text{1M Mean}}{\text{1M Std Dev}}$$
  $$\text{Target Price } (S_{\text{pred}}) = \text{1M Mean} + (\text{Mid-}\sigma \times \text{1M Std Dev})$$
- **Exp. P/L (Expected Profit / Loss at Expiry)**:
  - **Sold Call (CE, Qty < 0)**:
    - If $S_{\text{pred}} \le \text{Strike}$: The option expires **Out-Of-The-Money (worthless)**. You keep the **100% full premium**!
      $$\text{Exp. P/L} = +|\text{Qty}| \times \text{Avg Price}$$
    - If $S_{\text{pred}} > \text{Strike}$: Option expires In-The-Money with intrinsic value $(S_{\text{pred}} - \text{Strike})$.
      $$\text{Exp. P/L} = |\text{Qty}| \times [\text{Avg Price} - (S_{\text{pred}} - \text{Strike})]$$
  - **Bought Call (CE, Qty > 0)**:
    $$\text{Exp. P/L} = \text{Qty} \times [\max(0, S_{\text{pred}} - \text{Strike}) - \text{Avg Price}]$$
  - **Sold Put (PE, Qty < 0)**:
    - If $S_{\text{pred}} \ge \text{Strike}$: The option expires **Out-Of-The-Money (worthless)**. You keep the **100% full premium**!
      $$\text{Exp. P/L} = +|\text{Qty}| \times \text{Avg Price}$$
    - If $S_{\text{pred}} < \text{Strike}$: Option expires In-The-Money with intrinsic value $(\text{Strike} - S_{\text{pred}})$.
      $$\text{Exp. P/L} = |\text{Qty}| \times [\text{Avg Price} - (\text{Strike} - S_{\text{pred}})]$$
  - **Bought Put (PE, Qty > 0)**:
    $$\text{Exp. P/L} = \text{Qty} \times [\max(0, \text{Strike} - S_{\text{pred}}) - \text{Avg Price}]$$
  - **Futures (FUT)**:
    - Long FUT: $\text{Exp. P/L} = \text{Qty} \times (S_{\text{pred}} - \text{Avg Price})$
    - Short FUT: $\text{Exp. P/L} = |\text{Qty}| \times (\text{Avg Price} - S_{\text{pred}})$
- **Fut Rollover Action (Discount Arbitrage Strategy)**:
  - **Step 1: The Exit Trigger (Current Month Fut vs Spot)**:
    - If `Fut Cur < Spot`: Current contract trades at a discount (bearish near-term / backwardation) &rarr; **SELL NOW** to cut loss.
    - Else (`Fut Cur >= Spot`): Current contract trades at normal contango/premium &rarr; **HOLD**.
  - **Step 2: The Extra Income Trigger (Next Month Fut vs Spot)**:
    - If `Fut Next < Spot`: Next month is also trading below cash spot &rarr; **BUY NEXT MONTH** (captures the convergence discount for extra income at next month's expiry).
    - Else (`Fut Next >= Spot`): Next month trades at normal premium &rarr; **Do nothing** (next month is too expensive).
  - **Combined Signals**:
    - `🚨 SELL NOW & 🔄 BUY NEXT`: Current is at discount (exit) AND next is at discount (re-enter to lock in convergence profit).
    - `🚨 SELL NOW`: Current is at discount (exit), but next month is expensive (no re-entry).
    - `✅ HOLD (Next Cheap)`: Current month is healthy; next month is also at a discount if rolling early.
    - `✅ HOLD`: Normal contango structure across expiries.

""")

    # ── Holdings from Adverse F&O Positions ───────────────────────────
    with st.expander("🛡️ Holdings from Adverse F&O Positions", expanded=False):
        st.caption(
            "Identify equity holdings and cash transactions originating from assigned/settled adverse derivative positions "
            "(Short PEs expired ITM, Long FUTs taken delivery, and Short CEs delivered)."
        )

        _adv_uid = selected_user["id"]

        # Fetch available FYs and data
        adv_c1, adv_c2, adv_c3 = st.columns([2, 1, 1])
        _adv_refresh = adv_c3.button("🔄 Refresh Adverse Holdings", key=f"adv_fno_refresh_btn_{_adv_uid}")
        if _adv_refresh:
            for k in list(st.session_state.keys()):
                if k.startswith(f"adverse_fno_holdings_{_adv_uid}") or k.startswith(f"adverse_fno_holdings_base_{_adv_uid}"):
                    st.session_state.pop(k, None)

        # Fetch base data to get available FY options
        base_data = _lazy(f"adverse_fno_holdings_base_{_adv_uid}", get_adverse_fno_holdings, _adv_uid) or {}
        available_fys = base_data.get("available_fys", ["All FYs"])

        selected_fy = adv_c1.selectbox(
            "Filter by Financial Year (FY)",
            options=available_fys,
            index=0,
            key=f"adv_fy_select_{_adv_uid}"
        )

        # Fetch filtered data for selected FY (reuse base_data if All FYs)
        if selected_fy in ("All FYs", None):
            adv_data = base_data
        else:
            adv_data = _lazy(f"adverse_fno_holdings_{_adv_uid}_{selected_fy}", get_adverse_fno_holdings, _adv_uid, selected_fy) or {}
        summary = adv_data.get("summary", {})
        rows = adv_data.get("rows", [])

        # Render Summary Metric Cards
        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric("Adverse Contracts", f"{summary.get('total_adverse_count', 0)}")

        tot_loss = summary.get('total_fno_loss', 0.0)
        m2.metric(
            "Total F&O Loss",
            fmt_inr(tot_loss),
            delta="Loss" if tot_loss < 0 else "Profit",
            delta_color="inverse" if tot_loss < 0 else "normal"
        )

        tot_cap = summary.get('total_equity_deployed', 0.0)
        m3.metric("Equity Deployed", fmt_inr(tot_cap))

        held_c = summary.get('still_held_count', 0)
        sold_c = summary.get('sold_count', 0)
        deliv_c = summary.get('delivered_count', 0)
        m4.metric(
            "Holding Status",
            f"🟢 {held_c} Held | 🔴 {sold_c} Sold" + (f" | ⚪ {deliv_c} Deliv" if deliv_c > 0 else "")
        )

        net_strat = summary.get('total_net_strategy_pnl', 0.0)
        m5.metric(
            "Net Strategy P&L",
            fmt_inr(net_strat),
            delta="Profit" if net_strat >= 0 else "Loss",
            delta_color="normal" if net_strat >= 0 else "inverse"
        )

        # ── Check Model: Unresolved Physical Settlements ─────────────
        unresolved_settlements = [r for r in rows if r.get("txn_match") == "no_txn"]
        if unresolved_settlements:
            st.warning(
                f"🚨 **{len(unresolved_settlements)} Adverse Contract(s) Missing Physical Delivery in Transactions!**  \n"
                f"Brokers exclude physical deliveries from regular tradebook downloads. "
                f"Review the contracts below and click **Add Trade** to automatically record them with the required remarks."
            )
            with st.expander(f"🛡️ Resolve Pending Physical Deliveries ({len(unresolved_settlements)})", expanded=True):
                for u_idx, u_row in enumerate(unresolved_settlements):
                    u_sym = u_row.get("symbol") or u_row.get("underlying") or ""
                    u_action = u_row.get("trade_type") or u_row.get("equity_action") or "BUY"
                    u_qty = float(u_row.get("quantity") or 0.0)
                    u_exp = u_row.get("expiry_date", "")
                    u_strike = float(u_row.get("strike_price") or 0.0)
                    u_ltp = float(u_row.get("actual_buy_price") or u_row.get("expiry_cash_ltp") or 0.0)
                    u_price = u_strike if u_strike > 0 else u_ltp
                    u_itype = u_row.get("instrument_type", "")
                    u_clean_itype = u_itype.split("(")[0].strip() if "(" in u_itype else u_itype
                    default_rem = (
                        f"From Position Adverse (Physical Settlement - {u_clean_itype} Strike {u_strike:.0f} Exp {u_exp})"
                        if u_strike > 0 else
                        f"From Position Adverse (Physical Settlement - {u_clean_itype} Exp {u_exp})"
                    )

                    u_col1, u_col2, u_col3, u_col4, u_col5 = st.columns([1.8, 1.2, 1.2, 3, 1.8], vertical_alignment="bottom")
                    u_col1.markdown(f"**{u_sym}** ({u_clean_itype})  \n*Exp: {u_exp}*")
                    res_action = u_col2.selectbox(
                        "Action",
                        ["BUY", "SELL"],
                        index=0 if u_action == "BUY" else 1,
                        key=f"res_act_{_adv_uid}_{u_idx}_{u_sym}"
                    )
                    res_px = u_col3.number_input(
                        "Price (₹)",
                        value=float(u_price),
                        step=1.0,
                        key=f"res_px_{_adv_uid}_{u_idx}_{u_sym}"
                    )
                    res_note = u_col4.text_input(
                        "Remarks Note",
                        value=default_rem,
                        key=f"res_rem_{_adv_uid}_{u_idx}_{u_sym}"
                    )
                    if u_col5.button(f"➕ Add Trade", key=f"res_btn_{_adv_uid}_{u_idx}_{u_sym}", type="primary"):
                        payload = {
                            "user_id": _adv_uid,
                            "symbol": u_sym,
                            "trade_date": u_exp,
                            "trade_type": res_action,
                            "quantity": u_qty,
                            "price": res_px,
                            "remarks": res_note,
                            "broker": u_row.get("broker") or selected_user.get("broker", "Manual"),
                        }
                        try:
                            resp = resolve_adverse_position(payload)
                            st.success(resp.get("message", "Physical delivery transaction created!"))
                            for k in list(st.session_state.keys()):
                                if k.startswith(f"adverse_fno_holdings_{_adv_uid}") or k.startswith(f"adverse_fno_holdings_base_{_adv_uid}"):
                                    st.session_state.pop(k, None)
                            st.rerun()
                        except Exception as rx_err:
                            st.error(f"Failed to record trade: {rx_err}")
                    st.markdown("---")

        if not rows:
            st.info(f"No adverse F&O positions matching equity transactions found for {selected_fy}.")
        else:
            df_adv = pd.DataFrame(rows)
            disp_cols = [
                "underlying", "instrument_type", "expiry_date", "strike_price",
                "premium_entry", "expiry_cash_ltp", "fno_settlement_price", "fno_loss",
                "equity_action", "equity_trade_date", "actual_buy_price", "quantity",
                "effective_cost_basis", "status", "exit_or_cmp", "sell_date", "equity_pnl", "net_strategy_pnl"
            ]
            col_rename = {
                "underlying": "Underlying",
                "instrument_type": "Derivative Contract",
                "expiry_date": "Expiry Date",
                "strike_price": "Strike",
                "premium_entry": "Premium / Entry",
                "expiry_cash_ltp": "Cash LTP on Expiry",
                "fno_settlement_price": "F&O Settle Price",
                "fno_loss": "F&O Loss (₹)",
                "equity_action": "Action",
                "equity_trade_date": "Equity Date",
                "actual_buy_price": "Actual Buy/Sell Price",
                "quantity": "Qty",
                "effective_cost_basis": "Effective Net Cost",
                "status": "Holding Status",
                "exit_or_cmp": "CMP / Exit Price",
                "sell_date": "Exit Date",
                "equity_pnl": "Equity P&L (₹)",
                "net_strategy_pnl": "Net Strategy P&L (₹)",
            }

            df_display = df_adv[[c for c in disp_cols if c in df_adv.columns]].rename(columns=col_rename)

            # Format numbers
            for c in ["Strike", "Qty"]:
                if c in df_display.columns:
                    df_display[c] = df_display[c].apply(
                        lambda v: f"{int(float(v)):,}" if pd.notna(v) and float(v).is_integer() else (f"{float(v):,.2f}" if pd.notna(v) and float(v) > 0 else "—")
                    )
            for c in ["Premium / Entry", "Cash LTP on Expiry", "F&O Settle Price", "Actual Buy/Sell Price", "Effective Net Cost", "CMP / Exit Price"]:
                if c in df_display.columns:
                    df_display[c] = df_display[c].apply(
                        lambda v: f"₹{float(v):,.2f}" if pd.notna(v) and float(v) > 0 else "—"
                    )
            for c in ["F&O Loss (₹)", "Equity P&L (₹)", "Net Strategy P&L (₹)"]:
                if c in df_display.columns:
                    df_display[c] = df_display[c].apply(
                        lambda v: f"{float(v):+,.2f}" if pd.notna(v) else "—"
                    )

            def _color_adv_pnl(val):
                try:
                    s = str(val).replace("₹", "").replace(",", "").strip()
                    v = float(s)
                    if v > 0: return "color:#6fcf97;font-weight:bold"
                    if v < 0: return "color:#f48fb1;font-weight:bold"
                except Exception:
                    pass
                return ""

            def _color_adv_status(val):
                s = str(val)
                if "STILL HELD" in s: return "color:#6fcf97;font-weight:bold"
                if "SOLD" in s: return "color:#f48fb1;font-weight:bold"
                if "DELIVERED" in s: return "color:#64b5f6;font-weight:bold"
                return ""

            try:
                df_styled = df_display.style\
                    .map(_color_adv_pnl, subset=[c for c in ["F&O Loss (₹)", "Equity P&L (₹)", "Net Strategy P&L (₹)"] if c in df_display.columns])\
                    .map(_color_adv_status, subset=["Holding Status"])
            except AttributeError:
                df_styled = df_display.style\
                    .applymap(_color_adv_pnl, subset=[c for c in ["F&O Loss (₹)", "Equity P&L (₹)", "Net Strategy P&L (₹)"] if c in df_display.columns])\
                    .applymap(_color_adv_status, subset=["Holding Status"])

            st.dataframe(df_styled, use_container_width=True, hide_index=True)

        # ── Detailed Column Guide Expander ───────────────────────
        with st.expander("ℹ️ Column Guide & Calculation Formula Notes", expanded=False):
            st.markdown(r"""
**How Each Column Is Derived & Calculated:**

1. **Underlying**: Equity ticker symbol from F&O trade contract (`fno_pnl.underlying`), matched with demat transaction ledger (`transactions.symbol`).
2. **Derivative Contract**: Contract type and position mechanism:
   - **PE (Short PE)**: Put option sold that expired In-The-Money (Cash Spot < Strike). Trader accepts physical delivery / buys stock in cash segment.
   - **FUT (Long FUT)**: Long futures contract held to expiry at a loss (Cash Spot < Entry Price). Trader takes delivery in cash segment rather than booking pure derivative loss.
   - **CE (Short CE)**: Call option sold that expired In-The-Money (Cash Spot > Strike). Trader delivers existing shares out of demat holdings.
3. **Expiry Date**: Official settlement / expiry date of the derivative contract (`fno_pnl.expiry_date`).
4. **Strike**: Contract strike price (`fno_pnl.strike_price`). Displayed as `—` for Futures.
5. **Premium / Entry**:
   - For Options: Initial premium collected per share when the short option was opened (`fno_pnl.sell_price`).
   - For Futures: Initial purchase price per share of the futures contract (`fno_pnl.buy_price`).
6. **Cash LTP on Expiry**: Closing price of the underlying equity on the contract's expiry date (sourced from `historical_prices.close_price`).
7. **F&O Settle Price**: Final settlement / intrinsic value of the derivative at expiry:
   - Put Option: $\max(0, \text{Strike} - \text{Expiry Cash Settlement Price})$.
   - Call Option: $\max(0, \text{Expiry Cash Settlement Price} - \text{Strike})$.
8. **F&O Loss (₹)**: Realized derivative loss booked in the F&O ledger (`fno_pnl.gross_pnl`):
   $$\text{F\&O Loss} = (\text{Sell Price} - \text{Buy Price}) \times \text{Quantity}$$
   *Example: BSE 3900 PE sold at ₹400.00, settled at ₹595.80 $\rightarrow (400.00 - 595.80) \times 200 = \mathbf{-₹39,160.00}$.*
9. **Action**:
   - `BUY`: Cash shares purchased / delivered into demat (for PE / FUT).
   - `SELL`: Cash shares sold / delivered out of demat (for CE).
10. **Equity Date**: Execution date of the matched equity trade from broker statements (`transactions.trade_date`).
11. **Actual Buy/Sell Price**: Exact execution price per share from your broker's equity transaction report (`transactions.price`).
12. **Qty**: Number of shares matched between the derivative contract and cash equity transaction.
13. **Effective Net Cost**: True economic acquisition cost per share, combining cash purchase price and derivative loss:
    $$\text{Effective Net Cost Basis} = \text{Actual Buy Price} + \frac{|\text{F\&O Loss}|}{\text{Quantity}}$$
    *Example: BSE cash buy price ₹3,300.00 + F&O loss ₹195.80/sh = $\mathbf{₹3,495.80}$ per share.*
    *(Notice: This directly corresponds to Strike ₹3,900 − Premium ₹400 = ₹3,500, with a ₹4.20 execution discount).*
14. **Holding Status**:
    - `🟢 STILL HELD`: Matched shares remain in your demat portfolio (`holdings`).
    - `🔴 SOLD`: Matched shares were subsequently sold in the cash market.
    - `⚪ DELIVERED`: Shares were delivered out of demat against Short Call assignment.
15. **CMP / Exit Price**: Latest Current Market Price (CMP) if still held, or weighted average exit price if sold.
16. **Exit Date**: Date(s) on which shares were subsequently sold in the cash market (`—` if still held).
17. **Equity P&L (₹)**:
    - If Still Held: $(\text{CMP} - \text{Actual Buy Price}) \times \text{Quantity}$.
    - If Sold: $(\text{Actual Sell Price} - \text{Actual Buy Price}) \times \text{Quantity}$.
18. **Net Strategy P&L (₹)**: Combined overall P&L of the entire strategy:
    $$\text{Net Strategy P\&L} = \text{F\&O Loss} + \text{Equity P\&L}$$
    *Evaluates whether holding the assigned stock recovered the options/futures loss over time!*
""")

    st.divider()
    st.subheader("F&O Realized P&L")
    d1, d2 = st.columns(2)
    start_date_fno = d1.date_input("Start Date", value=datetime.date(2020, 4, 4), key="fno_start_date")
    end_date_fno = d2.date_input("End Date", value=datetime.date.today(), key="fno_end_date")

    if st.button("Refresh F&O P&L", key="fno_pnl_refresh_btn"):
        st.session_state.pop(f"fno_pnl_data_{start_date_fno}_{end_date_fno}_{selected_user['id']}", None)
    fno_pnl_data = _lazy(f"fno_pnl_data_{start_date_fno}_{end_date_fno}_{selected_user['id']}", get_fno_pnl, selected_user["id"], str(start_date_fno), str(end_date_fno))
    if fno_pnl_data:
        df = pd.DataFrame(fno_pnl_data)
        df = df[["underlying", "instrument_type", "expiry_date", "strike_price", "buy_date", "sell_date", "quantity", "buy_price", "sell_price", "gross_pnl"]]
        df.columns = ["Underlying", "Type", "Expiry", "Strike", "Buy Date", "Sell Date", "Qty", "Buy Price", "Sell Price", "Gross P&L"]
        
        total_realized_pnl = df["Gross P&L"].sum()
        st.metric(
            "Total Realized P&L (Selected Duration)", 
            fmt_inr(total_realized_pnl),
            delta="Profit" if total_realized_pnl >= 0 else "Loss",
            delta_color="normal" if total_realized_pnl >= 0 else "inverse"
        )
        
        if not df.empty:
            if "Qty" in df.columns:
                df["Qty"] = df["Qty"].apply(lambda v: f"{int(float(v))}" if pd.notna(v) and float(v).is_integer() else (f"{float(v):.4f}".rstrip("0").rstrip(".") if pd.notna(v) else v))
            if "Strike" in df.columns:
                df["Strike"] = df["Strike"].apply(lambda v: f"{int(float(v))}" if pd.notna(v) and float(v).is_integer() else (f"{float(v):.4f}".rstrip("0").rstrip(".") if pd.notna(v) else v))
            if "Buy Price" in df.columns:
                df["Buy Price"] = df["Buy Price"].apply(lambda v: f"{float(v):.4f}" if pd.notna(v) else v)
            if "Sell Price" in df.columns:
                df["Sell Price"] = df["Sell Price"].apply(lambda v: f"{float(v):.4f}" if pd.notna(v) else v)
            if "Gross P&L" in df.columns:
                df["Gross P&L"] = df["Gross P&L"].apply(lambda v: f"{float(v):.2f}" if pd.notna(v) else v)
                
        def _color_fno_pnl(val):
            try:
                v = float(str(val).replace(",",""))
                if v > 0: return "color:#6fcf97;font-weight:bold"
                if v < 0: return "color:#f48fb1;font-weight:bold"
            except Exception:
                pass
            return ""
            
        try:
            df_styled = df.style.map(_color_fno_pnl, subset=["Gross P&L"])
        except AttributeError:
            df_styled = df.style.applymap(_color_fno_pnl, subset=["Gross P&L"])
            
        st.dataframe(df_styled, width="stretch")
    else:
        st.info("No data yet — upload files first in the Upload & Manage tab.")
