"""
pnl_dashboard_ui.py
===================
Streamlit UI for Tab 4: P&L (Realized + Unrealized + Intraday).
Includes:
  1. 3-Way Broker P&L <-> FIFO P&L <-> Financial Ledger Charges Reconciliation
  2. Intraday Trades FY Snapshot & Detailed Day Trades
  3. FY Realized P&L Summary & Detailed Closed Positions
  4. Unrealized P&L & Statistical Positioning (1M Mean, Sigma Distance, Prev Close)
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
from datetime import date, datetime
from typing import Optional, Dict, Any, List

import streamlit as st
import pandas as pd

import api_client

from api_client import (
    get_fy_holdings,
    get_holding_lots,
    get_holdings,
    get_impact_quick_batch,
    get_stock_master_grid,
    get_upcoming_corporate_actions,
    fetch_prices_with_change,
)

from backend.services.engine import (
    get_fy_list,
    get_fy_intraday,
    get_fy_intraday_summary,
    get_realized_pnl_by_date,
    get_realized_pnl_summary_by_date,
)
import backend.services.market_status as market_status
from pl_reconciliation_ui import render_3way_pl_reconciliation
from ui_utils import _lazy, fmt_inr, fmt_qty, _ok

API_BASE = os.getenv("API_BASE", "http://127.0.0.1:8001/api/v1")


def render_pnl_dashboard_tab(selected_user: dict, uid: int | None = None):
    _uid = uid if uid is not None else selected_user["id"]
    with st.expander("⚖️ 3-Way Broker P&L ⟷ Project FIFO P&L ⟷ Financial Ledger Charges Reconciliation", expanded=False):
        from pl_reconciliation_ui import render_3way_pl_reconciliation
        render_3way_pl_reconciliation(user_id=selected_user["id"], user_broker=selected_user.get("broker", "5paisa"), key_prefix="tab4_")

    st.divider()
    # ══════════════════════════════════════════════════════════
    # SECTION 2 — INTRADAY TRADES  (day-trading summary)
    # ══════════════════════════════════════════════════════════
    st.subheader("⚡ Intraday Trades — FY Snapshot")
    
    # FY Selector
    fy_list = get_fy_list(current_year=date.today().year, years_back=10)
    fy_options = [fy["fy_label"] for fy in fy_list]
    sel_fy_intraday = st.selectbox(
        "Select FY (Intraday)", 
        fy_options, 
        key="fy_select_intraday"
    )
    
    # Get FY end date for selected FY
    sel_fy_data = next(fy for fy in fy_list if fy["fy_label"] == sel_fy_intraday)
    fy_end_intraday = sel_fy_data["end_date"]
    
    if st.button("🔄 Refresh Intraday", key="intraday_refresh_pnl"):
        st.session_state.pop(f"intraday_data_fy_{fy_end_intraday}", None)
    
    _intra_key = f"intraday_data_fy_{fy_end_intraday}_{selected_user['id']}"
    intra = _lazy(_intra_key, get_fy_intraday, selected_user["id"], fy_end_intraday)
    intra_summary = _lazy(f"intraday_summary_fy_{fy_end_intraday}_{selected_user['id']}", 
                         get_fy_intraday_summary, selected_user["id"], fy_end_intraday)
    
    if intra is not None and len(intra) > 0:
        idf = pd.DataFrame(intra)
        
        # ── Intraday summary metrics ──────────────────────────
        _total_intra = intra_summary.get("total_intraday_pnl", 0)
        _winning_trades = intra_summary.get("winning_intraday", 0)
        _losing_trades = intra_summary.get("losing_intraday", 0)
        _total_trades = intra_summary.get("num_intraday_trades", 0)
        _win_rate = intra_summary.get("intraday_win_rate", 0)
        _best_trade = intra_summary.get("best_intraday", 0)
        
        _ic1, _ic2, _ic3, _ic4 = st.columns(4)
        _isign = "+" if _total_intra >= 0 else ""
        _icolor = "#6fcf97" if _total_intra >= 0 else "#f48fb1"
        
        _ic1.markdown(
            f"<div style='background:#1a1a2e;padding:12px;border-radius:8px;"
            f"border-left:4px solid {_icolor};'>"
            f"<div style='color:#888;font-size:11px;'>Total Intraday P&L</div>"
            f"<div style='color:{_icolor};font-size:20px;font-weight:800;'>"
            f"{_isign}₹{abs(_total_intra):,.0f}</div></div>",
            unsafe_allow_html=True
        )
        _ic2.metric("Total Trades", _total_trades)
        _ic3.metric("Win Rate", f"{_win_rate}%", 
                   delta=f"W:{_winning_trades} L:{_losing_trades}")
        _ic4.metric("Best Trade", f"₹{_best_trade:,.0f}")
        
        st.markdown("")
        
        # ── Full intraday table ────────────────────────────────
        idf_disp = idf.copy()
        idf_disp.columns = ["Date", "Symbol", "Qty", "Buy (₹)", "Sell (₹)", "P&L (₹)"]
        idf_disp["Buy (₹)"] = pd.to_numeric(idf_disp["Buy (₹)"], errors="coerce").apply(
            lambda v: fmt_inr(v).lstrip("₹") if pd.notna(v) else "—")
        idf_disp["Sell (₹)"] = pd.to_numeric(idf_disp["Sell (₹)"], errors="coerce").apply(
            lambda v: fmt_inr(v).lstrip("₹") if pd.notna(v) else "—")
        
        _raw_pnl = pd.to_numeric(idf["P&L (₹)"], errors="coerce").fillna(0)
        idf_disp["P&L (₹)"] = _raw_pnl.apply(lambda v: f"₹{v:+,.2f}")
        
        def _color_intra_pnl(val):
            try:
                v = float(str(val).replace("₹","").replace(",",""))
                if v > 0: return "color:#6fcf97;font-weight:bold"
                if v < 0: return "color:#f48fb1;font-weight:bold"
            except Exception:
                pass
            return ""
        
        try:
            idf_styled = idf_disp.style.map(_color_intra_pnl, subset=["P&L (₹)"])
        except AttributeError:
            idf_styled = idf_disp.style.applymap(_color_intra_pnl, subset=["P&L (₹)"])
        
        st.dataframe(idf_styled, width="stretch", hide_index=True)
        st.caption(
            f"💡 Intraday trades in {sel_fy_intraday} (as of {fy_end_intraday}). "
            "P&L shown is gross (before brokerage & taxes)."
        )
    else:
        st.info(f"No intraday trades found in {sel_fy_intraday}.")
    
    st.divider()

    # ══════════════════════════════════════════════════════════
    # SECTION 3 — REALIZED P&L  (historical closed positions)
    # ══════════════════════════════════════════════════════════
   
    st.subheader("📈 Realized P&L")
    
    import datetime
    d1, d2 = st.columns(2)
    start_date_pnl = d1.date_input("Start Date", value=datetime.date(2020, 4, 4), key="pnl_start_date")
    end_date_pnl = d2.date_input("End Date", value=datetime.date.today(), key="pnl_end_date")
    
    if st.button("Refresh P&L", key="pnl_refresh_btn"):
        for prefix in ["pnl_data", "pnl_data_v2", "pnl_data_v3", "pnl_summary", "pnl_summary_v2", "pnl_summary_v3"]:
            st.session_state.pop(f"{prefix}_{start_date_pnl}_{end_date_pnl}_{selected_user['id']}", None)
        st.rerun()
    
    _pnl_key = f"pnl_data_v3_{start_date_pnl}_{end_date_pnl}_{selected_user['id']}"
    data = _lazy(_pnl_key, get_realized_pnl_by_date, selected_user["id"], str(start_date_pnl), str(end_date_pnl))
    pnl_summary = _lazy(f"pnl_summary_v3_{start_date_pnl}_{end_date_pnl}_{selected_user['id']}", 
                       get_realized_pnl_summary_by_date, selected_user["id"], str(start_date_pnl), str(end_date_pnl))
    
    if data is not None and len(data) > 0:
        df = pd.DataFrame(data)
        
        # ── Realized P&L summary metrics ──────────────────────
        _total_gross = pnl_summary.get("total_gross_pnl", 0)
        _total_net = pnl_summary.get("total_net_pnl", 0)
        _num_trades = pnl_summary.get("num_trades", 0)
        _winning = pnl_summary.get("winning_trades", 0)
        _losing = pnl_summary.get("losing_trades", 0)
        _avg_profit = pnl_summary.get("avg_profit", 0)
        _avg_loss = pnl_summary.get("avg_loss", 0)
        _st_net = pnl_summary.get("st_net_pnl", 0)
        _lt_net = pnl_summary.get("lt_net_pnl", 0)
        _st_trades = pnl_summary.get("st_trades", 0)
        _lt_trades = pnl_summary.get("lt_trades", 0)
        
        _rp1, _rp2, _rp3 = st.columns(3)
        _rsign = "+" if _total_gross >= 0 else ""
        _rcolor = "#6fcf97" if _total_gross >= 0 else "#f48fb1"
        
        _rp1.markdown(
            f"<div style='background:#1a1a2e;padding:12px;border-radius:8px;"
            f"border-left:4px solid {_rcolor};'>"
            f"<div style='color:#888;font-size:11px;'>Gross Realized P&L</div>"
            f"<div style='color:{_rcolor};font-size:20px;font-weight:800;'>"
            f"{_rsign}₹{abs(_total_gross):,.0f}</div></div>",
            unsafe_allow_html=True
        )
        _rp2.metric("Net P&L (after tax)", fmt_inr(_total_net))
        _rp3.metric("Closed Positions", _num_trades)
        
        st.markdown("")
        
        # Short Term & Long Term P&L row
        _rst1, _rst2 = st.columns(2)
        _rst1.metric("Short Term Net P&L (STCG)", fmt_inr(_st_net), delta=f"{_st_trades} closed trades", delta_color="off")
        _rst2.metric("Long Term Net P&L (LTCG)", fmt_inr(_lt_net), delta=f"{_lt_trades} closed trades", delta_color="off")
        
        st.markdown("")
        
        # Additional metrics row
        _rp4, _rp5, _rp6 = st.columns(3)
        _rp4.metric("Winning Trades", _winning)
        _rp5.metric("Losing Trades", _losing)
        _rp6.metric("Win Rate", f"{round(_winning/_num_trades*100) if _num_trades > 0 else 0}%")
        
        st.markdown("")
        
        df_r = df.copy()
        
        if not df_r.empty:
            if "Qty" in df_r.columns:
                df_r["Qty"] = df_r["Qty"].apply(lambda v: f"{int(float(v))}" if pd.notna(v) and float(v).is_integer() else (f"{float(v):.4f}".rstrip("0").rstrip(".") if pd.notna(v) else v))
            if "Buy Price" in df_r.columns:
                df_r["Buy Price"] = df_r["Buy Price"].apply(lambda v: f"{float(v):.4f}" if pd.notna(v) else v)
            if "Sell Price" in df_r.columns:
                df_r["Sell Price"] = df_r["Sell Price"].apply(lambda v: f"{float(v):.4f}" if pd.notna(v) else v)
            if "Gross P&L" in df_r.columns:
                df_r["Gross P&L"] = df_r["Gross P&L"].apply(lambda v: f"{float(v):.2f}" if pd.notna(v) else v)
            if "Tax" in df_r.columns:
                df_r["Tax"] = df_r["Tax"].apply(lambda v: f"{float(v):.2f}" if pd.notna(v) else v)
            if "Net P&L" in df_r.columns:
                df_r["Net P&L"] = df_r["Net P&L"].apply(lambda v: f"{float(v):.2f}" if pd.notna(v) else v)
            if "Short Term P&L" in df_r.columns:
                df_r["Short Term P&L"] = df_r["Short Term P&L"].apply(
                    lambda v: f"{float(v):.2f}" if pd.notna(v) and str(v) != "" and str(v) != "None" else "-"
                )
            if "Long Term P&L" in df_r.columns:
                df_r["Long Term P&L"] = df_r["Long Term P&L"].apply(
                    lambda v: f"{float(v):.2f}" if pd.notna(v) and str(v) != "" and str(v) != "None" else "-"
                )
        
        def _color_realized(val):
            try:
                v = float(str(val).replace(",",""))
                if v > 0: return "color:#6fcf97;font-weight:bold"
                if v < 0: return "color:#f48fb1;font-weight:bold"
            except Exception:
                pass
            return ""
        
        subset_cols = [c for c in ["Gross P&L", "Net P&L", "Short Term P&L", "Long Term P&L"] if c in df_r.columns]
        try:
            df_r_styled = df_r.style
            for c in subset_cols:
                df_r_styled = df_r_styled.map(_color_realized, subset=[c])
        except AttributeError:
            df_r_styled = df_r.style
            for c in subset_cols:
                df_r_styled = df_r_styled.applymap(_color_realized, subset=[c])
        
        st.dataframe(df_r_styled, width="stretch")
        st.caption(f"📊 Realized P&L data from {start_date_pnl} to {end_date_pnl}")
    else:
        st.info(f"No realized P&L found in this date range.")






    st.divider()

    # ══════════════════════════════════════════════════════════
    # SECTION 4 - HOLDINGS SNAPSHOT (Historical & Filtered)
    # ══════════════════════════════════════════════════════════
    st.subheader("📆 Holdings Snapshot")
    
    import datetime
    with st.expander("🔔 Upcoming Corporate Actions & Results Radar (Holdings & F&O Underlyings)", expanded=True):
        col_time, col_refresh = st.columns([4, 1])
        with col_time:
            radar_horizon = st.radio(
                "Time Horizon:",
                ["Next 10 Days (Focus)", "Next 30 Days (Full Month)"],
                horizontal=True,
                key=f"radar_horizon_{_uid}"
            )
        with col_refresh:
            if st.button("🔄 Refresh Radar", key=f"btn_refresh_radar_{_uid}"):
                st.session_state.pop(f"upcoming_ca_{_uid}", None)
                st.session_state[f"force_refresh_upcoming_ca_{_uid}"] = True
                st.rerun()

        days_filter = 10 if "10" in radar_horizon else 30
        _force_ref = st.session_state.pop(f"force_refresh_upcoming_ca_{_uid}", False)
        if _force_ref:
            with st.spinner("Fetching latest corporate actions, announcements & quarterly results from NSE..."):
                try:
                    _upcoming_events = get_upcoming_corporate_actions(selected_user["id"], 30, refresh=True)
                    st.session_state[f"upcoming_ca_{_uid}"] = _upcoming_events
                except Exception as _e:
                    st.error(f"Refresh error: {_e}")
                    _upcoming_events = []
        else:
            _upcoming_events = _lazy(f"upcoming_ca_{_uid}", get_upcoming_corporate_actions, selected_user["id"], 30) or []

        _filtered_events = [ev for ev in _upcoming_events if ev.get("days_left", 999) <= days_filter]

        if _filtered_events:
            m1, m2, m3 = st.columns(3)
            n_results = sum(1 for e in _filtered_events if e.get("event_type") == "RESULTS")
            n_div = sum(1 for e in _filtered_events if e.get("event_type") == "DIVIDEND")
            n_other = len(_filtered_events) - n_results - n_div

            m1.metric("🔔 Upcoming Events", len(_filtered_events))
            m2.metric("📊 Quarterly Results", n_results)
            m3.metric("💰 Dividends & Other CA", n_div + n_other)

            table_rows = []
            for ev in _filtered_events:
                d_left = ev.get("days_left", 0)
                if d_left == 0:
                    days_badge = "🔴 Today"
                elif d_left == 1:
                    days_badge = "🟠 Tomorrow"
                else:
                    days_badge = f"🟢 In {d_left} days"

                etype = ev.get("event_type", "OTHER")
                if etype == "RESULTS":
                    event_badge = "📊 Financial Results"
                elif etype == "DIVIDEND":
                    event_badge = "💰 Dividend"
                elif etype == "BONUS":
                    event_badge = "🎁 Bonus Issue"
                elif etype == "SPLIT":
                    event_badge = "✂️ Stock Split"
                elif etype == "MEETING":
                    event_badge = "📌 Board Meeting"
                elif etype == "ANNOUNCEMENT":
                    event_badge = "📢 Announcement"
                elif etype == "BUYBACK":
                    event_badge = "💼 Buyback"
                elif etype == "RIGHTS":
                    event_badge = "📝 Rights Issue"
                elif etype == "DEMERGER":
                    event_badge = "🏛️ Demerger"
                elif etype == "MERGER":
                    event_badge = "🤝 Merger"
                else:
                    event_badge = f"📌 {etype.title()}"

                try:
                    d_obj = datetime.datetime.strptime(ev["event_date"], "%Y-%m-%d").date()
                    date_fmt = d_obj.strftime("%d-%b-%Y")
                except Exception:
                    date_fmt = ev.get("event_date", "")

                table_rows.append({
                    "Date": date_fmt,
                    "Days Left": days_badge,
                    "Symbol": ev.get("symbol"),
                    "Company Name": ev.get("company_name"),
                    "Event Type": event_badge,
                    "Purpose / Announcement": ev.get("purpose") or ev.get("description", ""),
                    "Your Position": ev.get("position_desc", "—"),
                    "F&O / Portfolio Alert": ev.get("fno_alert", "—"),
                    "_sort": ev.get("event_date", "")
                })

            df_radar = pd.DataFrame(table_rows).sort_values(by="_sort").drop(columns=["_sort"])
            st.dataframe(
                df_radar,
                width="stretch",
                hide_index=True,
                column_config={
                    "Date": st.column_config.TextColumn("Date", help="Ex-Date or Board Meeting Date"),
                    "Days Left": st.column_config.TextColumn("Days Left", help="Countdown to corporate action or results release"),
                    "Your Position": st.column_config.TextColumn("Your Position", help="Active demat equity holding & open F&O derivatives positions"),
                    "F&O / Portfolio Alert": st.column_config.TextColumn("F&O / Portfolio Alert", help="Automated risk & exchange adjustment alert based on your position")
                }
            )
        else:
            st.info(f"✅ No upcoming corporate actions or quarterly results scheduled for your active holdings or F&O positions in the next {days_filter} days.")

        with st.expander("📖 Dropdown Alert Guide — F&O / Portfolio Alerts & Columns Explained", expanded=False):
            st.markdown("""
##### 📌 Column Definitions
| Column | Meaning | Why it matters |
|:---|:---|:---|
| **Date** | Event Date | Ex-Date for Dividends, Splits, Bonus, or Meeting Date for Results & Announcements. |
| **Days Left** | Countdown | 🔴 Today, 🟠 Tomorrow, or remaining days to the scheduled corporate action. |
| **Symbol & Company** | Security Identifiers | Underlying stock held in your demat portfolio or F&O derivative contracts. |
| **Event Type** | Category | Financial Results, Dividend, Bonus Issue, Stock Split, Board Meeting, or Announcement. |
| **Purpose / Announcement** | Official Corporate Disclosure | Official details filed with the exchange (e.g. *Interim Dividend - Rs 1.50 Per Share*). |
| **Your Position** | Exposure in your Account | Active Demat equity shares (`Holding (X shares)`) and/or open derivatives (`PE Short`, `CE Long`, `FUT Long/Short`). |
| **F&O / Portfolio Alert** | Automated Risk & Action Flag | Evaluates exchange adjustment rules, volatility spikes, and dividend criteria based on your exact holdings and F&O contracts. |
""")
            st.markdown("---")
            st.markdown("##### 🔍 Select an Alert to Inspect Meaning, Exchange Rules & Trading Rationale:")
            
            _alert_choices = [
                "All Alerts Summary",
                "⚠️ High Volatility Expected (Earnings)",
                "💰 F&O Dividend Adjustment (if >= 2% of price)",
                "🔄 Contract Lot & Strike Recalibration",
                "💰 Cash Dividend Record Date",
                "📊 Earnings Announcement",
                "📢 Market Update / F&O Monitored",
            ]
            
            selected_alert_doc = st.selectbox(
                "Alert Explanation Dropdown:",
                _alert_choices,
                key=f"radar_alert_doc_dropdown_{_uid}",
                label_visibility="collapsed"
            )
            
            if selected_alert_doc in ("All Alerts Summary", "⚠️ High Volatility Expected (Earnings)"):
                st.info("""
**⚠️ High Volatility Expected (Earnings)**
- **When it triggers:** You have active open F&O positions (`FUT`, `CE`, or `PE`) and the company is reporting quarterly or annual financial results.
- **Why it matters:** Earnings dates bring sharp price swings and heavy **Implied Volatility (IV) Crush** right after the announcement.
- **Risk Impact:** Option buyers risk substantial premium loss due to rapid IV deflation; option sellers face sudden delta / gamma exposure if the stock gaps beyond the breakeven strike.
""")

            if selected_alert_doc in ("All Alerts Summary", "💰 F&O Dividend Adjustment (if >= 2% of price)"):
                st.warning("""
**💰 F&O Dividend Adjustment (if >= 2% of price)**
- **When it triggers:** You have active open F&O positions and the company announces a dividend ex-date.
- **NSE Exchange Rule (SEBI / NSE Circular):**
  - **Dividends >= 2% of the market price (Extraordinary Dividend):** The exchange adjusts all open F&O contracts. Strike prices of all open options are reduced by the exact dividend amount, and the futures settlement price is marked down accordingly on the ex-date.
  - **Dividends < 2% of the market price (Ordinary Dividend):** **No adjustment** is made to strike prices or futures contracts. Futures prices will typically trade at a discount to cash spot reflecting the dividend, and deep ITM Call options face assignment friction before the ex-date.
- **Risk Impact:** Watch out for early option exercise on deep ITM Call options or sudden basis shifts between cash and futures.
""")

            if selected_alert_doc in ("All Alerts Summary", "🔄 Contract Lot & Strike Recalibration"):
                st.success("""
**🔄 Contract Lot & Strike Recalibration**
- **When it triggers:** You have active open F&O positions and the company has a Bonus Issue, Stock Split, or Demerger.
- **Why it matters:** On the ex-date, the exchange modifies the market lot size, number of contracts, and strike prices proportionally according to the adjustment ratio (e.g., a 1:1 bonus doubles the contract quantity and halves the strike prices).
- **Risk Impact:** Check your broker terminal on the morning of the ex-date to confirm your recalibrated position quantities and updated margin requirements.
""")

            if selected_alert_doc in ("All Alerts Summary", "💰 Cash Dividend Record Date"):
                st.info("""
**💰 Cash Dividend Record Date**
- **When it triggers:** You hold delivery shares in demat (equity holding $> 0$) and have no F&O positions.
- **Why it matters:** Holding the shares in your demat account as of the Record Date qualifies you to receive the dividend payout directly credited to your linked bank account.
""")

            if selected_alert_doc in ("All Alerts Summary", "📊 Earnings Announcement"):
                st.info("""
**📊 Earnings Announcement**
- **When it triggers:** You hold delivery shares in demat and the company is reporting quarterly financial results.
- **Why it matters:** Alerts equity investors to review revenue growth, EBITDA, PAT, and guidance from management.
""")

            if selected_alert_doc in ("All Alerts Summary", "📢 Market Update / F&O Monitored"):
                st.info("""
**📢 Market Update / F&O Monitored**
- **When it triggers:** A board meeting or material announcement filed with the exchange for a company where you have F&O positions.
- **Why it matters:** Corporate actions like fundraising, acquisitions, debt restructuring, or capex can trigger intraday trend shifts and circuit limits.
""")
            
    snapshot_mode = st.radio(
        "Snapshot View", 
        ["FY wise", "Purchase Date", "📊 Statistical Analysis"],
        horizontal=True,
        key="holdings_snapshot_mode"
    )
    
    if snapshot_mode == "FY wise":
        with st.expander("📐 Column Guide"):
            st.markdown("""
| Column | What it means |
|---|---|
| **Symbol** | Ticker symbol |
| **Company** | Company name |
| **Exchange** | NSE or BSE |
| **Segment** | EQ = Equity |
| **Qty** | Shares held as of the FY end date |
| **Avg Price (₹)** | Average buy price at that point in time |
| **Invested (₹)** | Total investment value at that FY end |
""")
        import datetime
        fy_list = [f"FY {y}-{str(y+1)[-2:]}" for y in range(datetime.date.today().year, 2015, -1)]
        sel_fy = st.selectbox("Select FY", fy_list, key="fy_select_holdings_snapshot")
        as_of = f"{int(sel_fy.split('-')[0].split()[-1])+1}-03-31"
        _fy_key = f"fy_holdings_{_uid}_{as_of}"
        show_snap_key = f"show_snap_{_uid}_{sel_fy}"
        if st.button("▶ Show Holdings Snapshot", key="show_fy_holdings_snapshot_btn", type="primary"):
            st.session_state[show_snap_key] = True

        if st.session_state.get(show_snap_key):
            fy_df = _lazy(_fy_key, get_fy_holdings, selected_user["id"], as_of)
            if not fy_df:
                st.info(f"No holdings as of {as_of}.")
            else:
                st.dataframe(pd.DataFrame(fy_df), width="stretch")
        else:
            st.info("Select FY and click **▶ Show Holdings Snapshot** to view historical holdings as of FY end.")

    elif snapshot_mode == "Purchase Date":
        import datetime
        _stock_search_q = st.text_input(
            "🔍 Search Stock (Name, Symbol, or ISIN)",
            value="",
            placeholder="Type Stock Name, Symbol, or ISIN (e.g. BSE, UPL, INE118H01025) and press Enter...",
            key=f"snap_stock_search_{_uid}",
        ).strip()

        d1, d2 = st.columns(2)
        start_date_snap = d1.date_input("Start Date", value=datetime.date(2020, 4, 4), key="snap_start_date")
        end_date_snap = d2.date_input("End Date", value=datetime.date.today(), key="snap_end_date")

        show_lots_key = f"show_lots_{_uid}"
        if st.button("▶ Show Purchase Date Lots", key="show_date_snap_btn", type="primary"):
            st.session_state[show_lots_key] = True
        if _stock_search_q:
            st.session_state[show_lots_key] = True

        if not st.session_state.get(show_lots_key):
            st.info("Select date range and click **▶ Show Purchase Date Lots** (or type a stock above) to load lots.")
            lots = []
            grid_data = []
        else:
            lots = _lazy(f"lots_{_uid}", get_holding_lots, selected_user["id"]) or []
            grid_data = _lazy("sm_grid_data", get_stock_master_grid, selected_user["id"]) or []
        
        broker_qty_cols = []
        broker_sym_cols = []
        if grid_data:
            sample = grid_data[0]
            broker_qty_cols  = sorted([k for k in sample if k.endswith("_qty")])
            broker_sym_cols  = sorted([k for k in sample if k.endswith("_symbol")])

        grid_lookup = {}
        for g in grid_data:
            std = g.get("standard_name", "")
            for sc in broker_sym_cols:
                if g.get(sc):
                    grid_lookup[g[sc].upper()] = g
            if std:
                grid_lookup[std.upper()] = g

        # Pre-fetch live CMP prices for all lot symbols
        if "holdings_prices_cache" not in st.session_state:
            st.session_state.holdings_prices_cache = {}
        prices_cache = st.session_state.holdings_prices_cache

        if lots:
            _needed_syms = set()
            for lot in lots:
                _s = str(lot.get("Symbol", "")).strip().upper()
                if _s:
                    _needed_syms.add(_s)
                _g = grid_lookup.get(_s) or {}
                _can = str(_g.get("canonical_symbol") or "").strip().upper()
                if _can:
                    _needed_syms.add(_can)

            _missing_syms = [s for s in _needed_syms if s not in prices_cache or not prices_cache[s].get("price")]
            if _missing_syms:
                try:
                    _fetched = fetch_prices_with_change(_missing_syms)
                    if _fetched and isinstance(_fetched, dict):
                        prices_cache.update(_fetched)
                except Exception:
                    pass
        
        _filtered_rows = []
        for lot in lots:
            q_val = float(lot.get("Qty", 0))
            if q_val <= 0: continue
            
            p_date_str = lot.get("Buy Date") or "—"
            if p_date_str != "—":
                p_date_str = str(p_date_str).split("T")[0]
                try:
                    p_date_obj = datetime.datetime.strptime(p_date_str, "%Y-%m-%d").date()
                    if not (start_date_snap <= p_date_obj <= end_date_snap):
                        continue
                except ValueError:
                    pass
            else:
                continue # Skip lots without a valid date in this filtered view
                
            sym = str(lot.get("Symbol", "")).upper()
            g = grid_lookup.get(sym) or {}
            std = g.get("standard_name") or lot.get("Company") or sym
            
            avg_p = 0.0
            for k, v in lot.items():
                if k.startswith("Avg Cost"):
                    avg_p = float(v or 0)
                    break
                    
            inv_val = avg_p * q_val

            # Look up CMP & calculate P&L
            canon = str(g.get("canonical_symbol") or "").strip().upper()
            isin = str(g.get("isin", "") or "").strip().upper()
            _pd = None
            if canon and canon in prices_cache:
                _pd = prices_cache[canon]
            elif sym in prices_cache:
                _pd = prices_cache[sym]
            elif isin and isin in prices_cache:
                _pd = prices_cache[isin]
            elif std and std in prices_cache:
                _pd = prices_cache[std]
            elif std and str(std).upper() in prices_cache:
                _pd = prices_cache[str(std).upper()]

            cmp_val = float(_pd.get("price", 0) or 0) if _pd else 0.0
            if cmp_val > 0:
                curr_val = round(cmp_val * q_val, 2)
                pnl_val = round(curr_val - inv_val, 2)
                pnl_pct = round((pnl_val / inv_val * 100), 2) if inv_val > 0 else 0.0
            else:
                cmp_val = None
                curr_val = None
                pnl_val = None
                pnl_pct = None
            
            row_out = {
                "Company":          std,
                "Custom Name":      g.get("user_custom_name") or "—",
                "Transaction Qty":  int(q_val),
                "Avg Price (₹)":    avg_p,
                "Invested (₹)":     inv_val,
                "CMP (₹)":          cmp_val,
                "Current Value (₹)": curr_val,
                "P&L (₹)":          pnl_val,
                "P&L (%)":          pnl_pct,
                "Purchase Date":    p_date_str,
                "Possible Reason":  lot.get("Possible Reason") or "🛒 Manual Buy",
                "F&O":              "✅" if g.get("fno_available") else "—",
                "Lot Size":         int(g.get("lot_size") or 0) if g.get("lot_size") else None,
                "Pending Qty":      int(float(g.get("pending_qty") or 0)) if g else None,
                "Resolved":         g.get("resolved", "—") if g else "—",
                "_search_blob":     f"{std} {sym} {canon} {isin} {g.get('user_custom_name') or ''}".upper(),
            }
            
            _filtered_rows.append(row_out)

        if _stock_search_q and _filtered_rows:
            _sq_upper = _stock_search_q.upper()
            _filtered_rows = [r for r in _filtered_rows if _sq_upper in r.get("_search_blob", "")]
            if _filtered_rows:
                _matched_companies = sorted({r["Company"] for r in _filtered_rows})
                if len(_matched_companies) > 1:
                    _sel_comp = st.selectbox(
                        "Select matching stock",
                        ["All Matching"] + _matched_companies,
                        key=f"snap_stock_pick_{_uid}",
                    )
                    if _sel_comp != "All Matching":
                        _filtered_rows = [r for r in _filtered_rows if r["Company"] == _sel_comp]

        for _r in _filtered_rows:
            _r.pop("_search_blob", None)

        if not _filtered_rows:
            st.info("No holdings match the selected date range / search.")
        else:
            # Summary Cards
            tot_invested = sum(r["Invested (₹)"] for r in _filtered_rows if r.get("Invested (₹)") is not None)
            tot_curr_val = sum(r["Current Value (₹)"] for r in _filtered_rows if r.get("Current Value (₹)") is not None)
            tot_pnl = sum(r["P&L (₹)"] for r in _filtered_rows if r.get("P&L (₹)") is not None)
            tot_pnl_pct = (tot_pnl / tot_invested * 100) if tot_invested > 0 else 0.0

            m_c1, m_c2, m_c3, m_c4 = st.columns(4)
            m_c1.metric("Stocks held (lots)", len(_filtered_rows))
            m_c2.metric("Total Invested", f"₹{tot_invested:,.2f}")
            m_c3.metric("Current Value", f"₹{tot_curr_val:,.2f}" if tot_curr_val > 0 else "—")
            pnl_sign = "+" if tot_pnl > 0 else ""
            m_c4.metric(
                "Unrealized P&L", 
                f"{pnl_sign}₹{tot_pnl:,.2f}" if tot_curr_val > 0 else "—",
                delta=f"{tot_pnl_pct:+.2f}%" if tot_curr_val > 0 else None
            )
            
            _sort_col = st.selectbox(
                "Sort by",
                [
                    "Company", "Transaction Qty", "Avg Price (₹)", "Invested (₹)", 
                    "CMP (₹)", "Current Value (₹)", "P&L (₹)", "P&L (%)", "Purchase Date", "Possible Reason"
                ],
                key="hold_sort_col_snapshot"
            )
            _sort_asc = st.radio(
                "Order", ["▲ Ascending", "▼ Descending"],
                horizontal=True, key="hold_sort_order_snapshot"
            ) == "▲ Ascending"

            df_disp = pd.DataFrame(_filtered_rows)
            if not df_disp.empty and _sort_col in df_disp.columns:
                df_disp = df_disp.sort_values(_sort_col, ascending=_sort_asc, na_position="last")
                
            df_disp = df_disp.reset_index(drop=True)
            df_disp.index = df_disp.index + 1
            df_disp = df_disp.loc[:, ~df_disp.columns.duplicated(keep="first")]
            
            if not df_disp.empty:
                def _fmt_qty(v):
                    if pd.isna(v) or v == "—" or v is None: return "—"
                    try:
                        fv = float(v)
                        return f"{int(fv)}" if fv.is_integer() else f"{fv:.4f}".rstrip("0").rstrip(".")
                    except:
                        return str(v)

                def _fmt_money(v):
                    if pd.isna(v) or v == "—" or v is None: return "—"
                    try:
                        return fmt_inr(float(v), 2).lstrip("₹")
                    except:
                        return str(v)

                def _fmt_pnl(v):
                    if pd.isna(v) or v == "—" or v is None: return "—"
                    try:
                        fv = float(v)
                        sign = "+" if fv > 0 else ""
                        return f"{sign}{fmt_inr(fv, 2).lstrip('₹')}"
                    except:
                        return str(v)

                def _fmt_pct(v):
                    if pd.isna(v) or v == "—" or v is None: return "—"
                    try:
                        return f"{float(v):+.2f}%"
                    except:
                        return str(v)

                df_disp["Transaction Qty"] = df_disp["Transaction Qty"].apply(_fmt_qty)
                if "Lot Size" in df_disp.columns:
                    df_disp["Lot Size"] = df_disp["Lot Size"].apply(_fmt_qty)
                df_disp["Avg Price (₹)"] = df_disp["Avg Price (₹)"].apply(_fmt_money)
                df_disp["Invested (₹)"] = df_disp["Invested (₹)"].apply(_fmt_money)
                df_disp["CMP (₹)"] = df_disp["CMP (₹)"].apply(_fmt_money)
                df_disp["Current Value (₹)"] = df_disp["Current Value (₹)"].apply(_fmt_money)
                df_disp["P&L (₹)"] = df_disp["P&L (₹)"].apply(_fmt_pnl)
                df_disp["P&L (%)"] = df_disp["P&L (%)"].apply(_fmt_pct)

                def _color_pnl(val):
                    try:
                        v = float(str(val).replace(',', '').replace('%', '').replace('+', '').strip())
                        if v > 0: return "color:#00c853;font-weight:600"
                        if v < 0: return "color:#ff5252;font-weight:600"
                    except: pass
                    return ""

                try:
                    styled_df = df_disp.style.map(_color_pnl, subset=[c for c in ["P&L (₹)", "P&L (%)"] if c in df_disp.columns])
                except AttributeError:
                    styled_df = df_disp.style.applymap(_color_pnl, subset=[c for c in ["P&L (₹)", "P&L (%)"] if c in df_disp.columns])

                st.dataframe(styled_df, width="stretch")

                with st.expander("ℹ️ Column Guide — Why 'Possible Reason' is assigned", expanded=False):
                    st.markdown(
                        """
**How each lot's `Possible Reason` is determined (checked in priority order):**

1. **🔄 Transferred In** — *Why?* This lot entered your account as a `TRANSFER_IN` (demat/broker transfer) rather than a fresh market purchase, so no buy-side F&O or corporate-action trigger applies. Shows the transferred quantity and date.
2. **🎁 Corp Action Inflow** — *Why?* These shares were credited directly from a corporate action (`BONUS`, `DEMERGER_IN`, or `MERGER_IN`) at zero or adjusted cost rather than a cash buy.
3. **📉 F&O Reversal** — *Why?* You closed a losing **PE** or **FUT** position on this underlying within **~30 days before** this stock purchase—suggesting you shifted from a failed derivative trade into holding the stock (`CE` losses are excluded since a CE loss implies selling stock, not buying). Shows the exact contract, buy/sell price, quantity, loss amount, and close date.
4. **🏢 Corp Action** — *Why?* A corporate action (`DIVIDEND`, `BONUS`, `SPLIT`, `BUYBACK`, `RIGHTS`, `DEMERGER`, `MERGER`) was scheduled within **10 days after** your purchase date—suggesting the buy may have been timed around that event. Shows the action type, Ex/Record/Event date, and details.
5. **🛒 Manual Buy** — *Why?* No prior transfer, recent losing PE/FUT trade, or upcoming corporate action within 10 days was found, so this appears to be a regular discretionary buy.
                        """.strip()
                    )

    elif snapshot_mode == "📊 Statistical Analysis":
        st.caption("📈 1-Month statistical profile for your currently held stocks.")
        import datetime

        # ── Gather current holdings ──────────────────────────────────────
        raw_holdings = _lazy(f"holdings_{_uid}", get_holdings, selected_user["id"]) or []
        hold_syms = []
        hold_map = {}
        for _h in raw_holdings:
            _sym = str(_h.get("symbol", "")).strip().upper()
            _qty = float(_h.get("quantity", 0) or 0)
            if _sym and _qty > 0:
                if _sym not in hold_map:
                    hold_syms.append(_sym)
                hold_map[_sym] = _h

        if not hold_syms:
            st.info("No current holdings found.")
        else:
            stat_cache_key = f"_stat_analysis_{_uid}"

            _s_col1, _s_col2 = st.columns([3, 1])
            with _s_col1:
                if st.button(
                    f"🔄 Fetch Statistical Data ({len(hold_syms)} holdings)",
                    key="stat_analysis_fetch_btn",
                    type="primary",
                    help="Fetches 1-month stats (mean, std dev, high/low) for all current holdings"
                ):
                    with st.spinner(f"Fetching 1-month statistics for {len(hold_syms)} holdings…"):
                        try:
                            _batch = get_impact_quick_batch(hold_syms)
                            st.session_state[stat_cache_key] = _batch
                        except Exception as _e:
                            st.error(f"Failed to fetch data: {_e}")
            with _s_col2:
                if stat_cache_key in st.session_state:
                    if st.button("🗑 Clear Cache", key="stat_analysis_clear_btn"):
                        st.session_state.pop(stat_cache_key, None)
                        st.rerun()

            batch_data = st.session_state.get(stat_cache_key)

            if not batch_data:
                st.info("Click **🔄 Fetch Statistical Data** to load 1-month statistics for your current holdings.")
            else:
                prices_cache = st.session_state.get("holdings_prices_cache", {})

                stat_rows = []
                for _sym in hold_syms:
                    _h = hold_map[_sym]
                    _sym_data = batch_data.get(_sym, {})
                    _pl = _sym_data.get("price_levels", {}) or {}
                    _mmm1m = _sym_data.get("mmm_1m", {}) or {}

                    avg_buy = float(_h.get("avg_buy_price", 0) or 0)
                    qty = float(_h.get("quantity", 0) or 0)

                    # ── CMP: live cache → LTP → prev_close (market closed fallback) ──
                    cmp_val = 0.0
                    cmp_source = "—"
                    is_mkt_open = market_status.get_market_status()[0] if hasattr(market_status, "get_market_status") else True
                    _pc = prices_cache.get(_sym, {})
                    live_price = float(_pc.get("price", 0) or 0) if _pc else 0.0
                    if live_price > 0:
                        cmp_val = live_price
                        cmp_source = "Live" if is_mkt_open else "Last Close (Cached)"
                    elif float(_pl.get("ltp", 0) or 0) > 0:
                        cmp_val = float(_pl.get("ltp", 0))
                        cmp_source = "Last Close"
                    elif float(_pl.get("prev_close", 0) or 0) > 0:
                        cmp_val = float(_pl.get("prev_close", 0))
                        cmp_source = "Prev Close"

                    mean_1m   = float(_mmm1m.get("mean", 0) or 0)
                    std_1m    = float(_mmm1m.get("std_dev", 0) or 0)
                    high_1m   = float(_pl.get("high_1m", 0) or 0)
                    low_1m    = float(_pl.get("low_1m", 0) or 0)
                    price_1m_ago = float(_pl.get("price_1m_ago", 0) or 0)

                    # Sigma position: where CMP sits in 1M channel
                    sigma_pos = (
                        round((cmp_val - mean_1m) / std_1m, 2)
                        if (std_1m > 0 and cmp_val > 0 and mean_1m > 0) else None
                    )
                    pct_from_mean = (
                        round((cmp_val - mean_1m) / mean_1m * 100, 2)
                        if (mean_1m > 0 and cmp_val > 0) else None
                    )
                    pct_from_buy = (
                        round((cmp_val - avg_buy) / avg_buy * 100, 2)
                        if (avg_buy > 0 and cmp_val > 0) else None
                    )
                    pct_from_1m_ago = (
                        round((cmp_val - price_1m_ago) / price_1m_ago * 100, 2)
                        if (price_1m_ago > 0 and cmp_val > 0) else None
                    )
                    unrealised = (
                        round((cmp_val - avg_buy) * qty, 2)
                        if (cmp_val > 0 and avg_buy > 0) else None
                    )

                    stat_rows.append({
                        "Company":            _h.get("symbol", _sym),
                        "Qty":                int(qty),
                        "Avg Buy (₹)":        round(avg_buy, 2) if avg_buy > 0 else None,
                        "CMP (₹)":            round(cmp_val, 2) if cmp_val > 0 else None,
                        "Price Source":       cmp_source,
                        "% vs Avg Buy":       pct_from_buy,
                        "Unrealised P&L (₹)": unrealised,
                        "Price 1M Ago (₹)":   round(price_1m_ago, 2) if price_1m_ago > 0 else None,
                        "% vs 1M Ago":        pct_from_1m_ago,
                        "1M High (₹)":        round(high_1m, 2) if high_1m > 0 else None,
                        "1M Low (₹)":         round(low_1m, 2) if low_1m > 0 else None,
                        "1M Mean (₹)":        round(mean_1m, 2) if mean_1m > 0 else None,
                        "1M Std Dev (₹)":     round(std_1m, 2) if std_1m > 0 else None,
                        "Sigma Position":     sigma_pos,
                        "% vs 1M Mean":       pct_from_mean,
                    })

                if not stat_rows:
                    st.info("No statistical data could be built for your holdings.")
                else:
                    df_stat = pd.DataFrame(stat_rows)

                    def _color_sigma_stat(val):
                        try:
                            v = float(val)
                            if v <= -1.5:
                                return "color:#00c853;font-weight:700"  # oversold green
                            if v >= 1.5:
                                return "color:#ff5252;font-weight:700"  # overbought red
                        except Exception:
                            pass
                        return ""

                    def _color_pnl_stat(val):
                        try:
                            v = float(val)
                            if v > 0:
                                return "color:#6fcf97;font-weight:600"
                            if v < 0:
                                return "color:#f48fb1;font-weight:600"
                        except Exception:
                            pass
                        return ""

                    _style_cols_pnl   = [c for c in ["Unrealised P&L (₹)", "% vs Avg Buy", "% vs 1M Mean", "% vs 1M Ago"] if c in df_stat.columns]
                    _style_cols_sigma = [c for c in ["Sigma Position"] if c in df_stat.columns]

                    format_dict = {
                        "Avg Buy (₹)": lambda v: f"₹{v:,.2f}" if pd.notna(v) and v is not None else "—",
                        "CMP (₹)": lambda v: f"₹{v:,.2f}" if pd.notna(v) and v is not None else "—",
                        "% vs Avg Buy": lambda v: f"{v:+.2f}%" if pd.notna(v) and v is not None else "—",
                        "Unrealised P&L (₹)": lambda v: f"₹{v:+,.2f}" if pd.notna(v) and v is not None else "—",
                        "Price 1M Ago (₹)": lambda v: f"₹{v:,.2f}" if pd.notna(v) and v is not None else "—",
                        "% vs 1M Ago": lambda v: f"{v:+.2f}%" if pd.notna(v) and v is not None else "—",
                        "1M High (₹)": lambda v: f"₹{v:,.2f}" if pd.notna(v) and v is not None else "—",
                        "1M Low (₹)": lambda v: f"₹{v:,.2f}" if pd.notna(v) and v is not None else "—",
                        "1M Mean (₹)": lambda v: f"₹{v:,.2f}" if pd.notna(v) and v is not None else "—",
                        "1M Std Dev (₹)": lambda v: f"₹{v:,.2f}" if pd.notna(v) and v is not None else "—",
                        "Sigma Position": lambda v: f"{v:+.2f}σ" if pd.notna(v) and v is not None else "—",
                        "% vs 1M Mean": lambda v: f"{v:+.2f}%" if pd.notna(v) and v is not None else "—",
                    }

                    try:
                        styled_stat = df_stat.style\
                            .format(format_dict)\
                            .map(_color_sigma_stat, subset=_style_cols_sigma)\
                            .map(_color_pnl_stat, subset=_style_cols_pnl)
                    except AttributeError:
                        styled_stat = df_stat.style\
                            .format(format_dict)\
                            .applymap(_color_sigma_stat, subset=_style_cols_sigma)\
                            .applymap(_color_pnl_stat, subset=_style_cols_pnl)

                    st.dataframe(styled_stat, use_container_width=True, hide_index=True)

                    with st.expander("📖 Column Guide"):
                        st.markdown("""
| Column | What it means |
|---|---|
| **Company** | Ticker / stock symbol |
| **Qty** | Current quantity held |
| **Avg Buy (₹)** | Your average purchase price |
| **CMP (₹)** | Current Market Price (or last available close) |
| **Price Source** | `Live` = market is open (real-time) · `Last Close (Cached)` = cached tick from today · `Last Close` = latest close recorded · `Prev Close` = yesterday's close |
| **% vs Avg Buy** | How much CMP has moved vs your buy price (+ = profit, − = loss) |
| **Unrealised P&L (₹)** | (CMP − Avg Buy) × Qty |
| **Price 1M Ago (₹)** | Closing price 30 calendar days ago (oldest session in the 30-day window) |
| **% vs 1M Ago** | Percentage change from 1-month ago price to CMP (+ = 1M gain, − = 1M decline) |
| **1M High / 1M Low (₹)** | Highest and lowest close over the last 30 calendar days (~20–22 trading sessions) |
| **1M Mean (₹)** | Arithmetic average of closing prices over the last 30 calendar days |
| **1M Std Dev (₹)** | Standard deviation of closes over the last 30 calendar days — measures monthly volatility |
| **Sigma Position (σ)** | Where CMP sits relative to the 1M mean in units of std dev. `0` = at mean · `−1.5` = 1.5σ below mean (statistically oversold 🟢) · `+1.5` = overbought 🔴 |
| **% vs 1M Mean** | Percentage above/below the 30-day mean closing price |
""")
                    st.caption(
                        "💡 **Sigma Position ≤ −1.5σ** 🟢 = statistically oversold (possible buy zone).  "
                        "**≥ +1.5σ** 🔴 = overbought (price stretched above mean).  "
                        "**Price Source `Prev Close`** means market was closed when data was fetched."
                    )


