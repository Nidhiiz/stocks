"""
fno_tracking_matrix_ui.py
=========================
Streamlit UI for F&O 12-Month Position Tracking Matrix & Dedicated Rollover Ledger.

Features:
  1. FY Selector (defaults to Current FY).
  2. Search bar for instant filtering of specific underlyings (e.g. ITC, BAJAJ-AUTO, TRENT).
  3. View Mode Toggle:
     - 📊 12-Month Calendar Matrix (Full year calendar heatmap with row/col totals)
     - 📋 Dedicated Rollover Ledger (Combined clean list showing ONLY loss rolls, profit rolls, or exits)
  4. Status filter chips for both views.
  5. Interactive Drill-Down on Cell/Row Click:
     - "Why this value appeared" calculation breakdown & trade components.
  6. Interactive Position Dossier on Position Click:
     - "All about that position" complete FY lifecycle, rollover chain, and trade history.
  7. Column & Symbol Guide:
     - Detailed explanation of all 6 symbols, formulas, and rollover mechanics.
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

import streamlit as st
import pandas as pd
from typing import Optional, Dict, Any, List

import api_client

try:
    import importlib
    importlib.reload(api_client)
except Exception:
    pass

try:
    from ui_utils import fmt_inr
except ImportError:
    def fmt_inr(v, decimals=2):
        try:
            return f"₹{float(v):,.{decimals}f}"
        except Exception:
            return "₹0.00"


def _fmt_pnl_badge(val: Optional[float], status_code: str) -> str:
    """Format compact string with glyph for the matrix table."""
    if val is None or status_code == "NONE":
        return "—"

    sign = "+" if val > 0 else ""
    abs_v = abs(val)
    if abs_v >= 100000:
        val_str = f"{sign}₹{val/100000:.2f}L"
    elif abs_v >= 1000:
        val_str = f"{sign}₹{val/1000:.1f}k"
    else:
        val_str = f"{sign}₹{val:,.0f}"

    glyph_map = {
        "LOSS_CARRIED": " 🔄🔴",
        "PROFIT_CARRIED": " 🔄🟢",
        "NEW": " 🆕",
        "LOSS_EXITED": " 🏁🔴",
        "PROFIT_EXITED": " 🏁🟢",
        "OPEN": " ⏸️",
    }
    glyph = glyph_map.get(status_code, "")
    return f"{val_str}{glyph}"


def render_fno_tracking_matrix_tab(selected_user: dict, key_prefix: str = "fno_mat_") -> None:
    """Main entrypoint called from app.py to render the F&O Tracking Matrix Tab."""
    user_id = selected_user.get("id")
    if not user_id:
        st.warning("⚠️ No user selected.")
        return

    st.subheader("🎯 F&O Position Tracking — 12-Month Carry-Forward & P&L Matrix")
    st.caption(
        "Track month-wise P&L for all your F&O positions across the Financial Year. "
        "Instantly detect which losses or profits were rolled over (carried forward), which were fresh entries, "
        "and click any cell or position to inspect its exact mathematical derivation and lifecycle."
    )

    # -------------------------------------------------------------------------
    # 1. FY Selector & Control Toolbar
    # -------------------------------------------------------------------------
    cache_matrix_key = f"{key_prefix}data_{user_id}"
    cur_selected_fy = st.session_state.get(f"{key_prefix}selected_fy", None)

    # Fetch initial data if not loaded or force reload requested
    if cache_matrix_key not in st.session_state or st.session_state.get(f"{key_prefix}force_reload"):
        st.session_state.pop(f"{key_prefix}force_reload", None)
        try:
            with st.spinner("Loading F&O position tracking matrix & live open positions…"):
                data = api_client.get_fno_position_matrix(user_id, cur_selected_fy)
                st.session_state[cache_matrix_key] = data
        except Exception as e:
            st.error(f"Failed to load F&O tracking matrix: {e}")
            st.session_state[cache_matrix_key] = {}

    matrix_data = st.session_state.get(cache_matrix_key, {})
    if not matrix_data or matrix_data.get("error"):
        if matrix_data.get("error"):
            st.error(f"Error loading matrix: {matrix_data.get('error')}")
        else:
            st.info("No F&O trades or positions found. Upload F&O trade files in the Upload & Manage tab.")
        if st.button("🔄 Try Again", key=f"{key_prefix}retry_btn"):
            st.session_state[f"{key_prefix}force_reload"] = True
            st.rerun()
        return

    avail_fys = matrix_data.get("available_fys", [])
    active_fy_label = matrix_data.get("fy_label", "FY 2026-27")
    if active_fy_label not in avail_fys:
        avail_fys.insert(0, active_fy_label)

    # Top Toolbar Row: FY Selector | Quick Search | Refresh Button
    t_col1, t_col2, t_col3 = st.columns([2.5, 3.5, 1])

    with t_col1:
        chosen_fy = st.selectbox(
            "📅 Select Financial Year (FY)",
            options=avail_fys,
            index=avail_fys.index(active_fy_label) if active_fy_label in avail_fys else 0,
            key=f"{key_prefix}fy_picker"
        )
        if chosen_fy != active_fy_label:
            st.session_state[f"{key_prefix}selected_fy"] = chosen_fy
            st.session_state[f"{key_prefix}force_reload"] = True
            st.rerun()

    with t_col2:
        search_query = st.text_input(
            "🔍 Search Position / Underlying (e.g. TRENT, ITC, BAJAJ-AUTO, UPL)",
            value=st.session_state.get(f"{key_prefix}search_val", ""),
            placeholder="Type stock name to filter...",
            key=f"{key_prefix}search_input"
        ).strip().upper()

    with t_col3:
        st.write("")
        st.write("")
        if st.button("🔄 Refresh", key=f"{key_prefix}refresh_btn", help="Re-fetch latest F&O data & live quotes"):
            st.session_state[f"{key_prefix}force_reload"] = True
            st.rerun()

    # -------------------------------------------------------------------------
    # 2. Summary KPI Scorecards
    # -------------------------------------------------------------------------
    summary = matrix_data.get("summary", {})
    grand_total = float(summary.get("grand_total_pnl", 0.0) or 0.0)
    loss_cf = float(summary.get("total_loss_carried_forward", 0.0) or 0.0)
    profit_cf = float(summary.get("total_profit_carried_forward", 0.0) or 0.0)
    loss_count = summary.get("loss_carried_count", 0)
    profit_count = summary.get("profit_carried_count", 0)
    total_unds = summary.get("total_underlyings", 0)

    # Read live open MTM
    open_mtm = float(summary.get("active_unrealized_mtm") if summary.get("active_unrealized_mtm") is not None else (matrix_data.get("column_unrealized", {}).get(matrix_data.get("current_month_key", ""), 0.0) or 0.0))

    gt_color = "#00c853" if grand_total >= 0 else "#ff5252"
    gt_sign = "+" if grand_total >= 0 else ""

    k1, k2, k3, k4 = st.columns(4)

    k1.markdown(
        f"<div style='background:#161b22;padding:12px;border-radius:8px;border-left:4px solid {gt_color};'>"
        f"<div style='color:#8b949e;font-size:12px;'>🏆 {active_fy_label} Total Net P&L</div>"
        f"<div style='color:{gt_color};font-size:20px;font-weight:800;'>{gt_sign}{fmt_inr(grand_total)}</div>"
        f"<div style='color:#8b949e;font-size:11px;'>Across {total_unds} underlyings</div></div>",
        unsafe_allow_html=True
    )

    k2.markdown(
        f"<div style='background:#161b22;padding:12px;border-radius:8px;border-left:4px solid #ff5252;'>"
        f"<div style='color:#8b949e;font-size:12px;'>🔄🔴 Losses Carried Forward</div>"
        f"<div style='color:#ff5252;font-size:20px;font-weight:800;'>{fmt_inr(loss_cf)}</div>"
        f"<div style='color:#8b949e;font-size:11px;'>{loss_count} rolled loss month-legs</div></div>",
        unsafe_allow_html=True
    )

    k3.markdown(
        f"<div style='background:#161b22;padding:12px;border-radius:8px;border-left:4px solid #00c853;'>"
        f"<div style='color:#8b949e;font-size:12px;'>🔄🟢 Profits Carried Forward</div>"
        f"<div style='color:#00c853;font-size:20px;font-weight:800;'>+{fmt_inr(profit_cf)}</div>"
        f"<div style='color:#8b949e;font-size:11px;'>{profit_count} rolled profit month-legs</div></div>",
        unsafe_allow_html=True
    )

    mtm_color = "#00c853" if open_mtm >= 0 else "#ff5252"
    mtm_sign = "+" if open_mtm >= 0 else ""

    k4.markdown(
        f"<div style='background:#161b22;padding:12px;border-radius:8px;border-left:4px solid {mtm_color};'>"
        f"<div style='color:#8b949e;font-size:12px;'>⏸️ Active Unrealized MTM</div>"
        f"<div style='color:{mtm_color};font-size:20px;font-weight:800;'>{mtm_sign}{fmt_inr(open_mtm)}</div>"
        f"<div style='color:#8b949e;font-size:11px;'>Live Open F&O Portfolio</div></div>",
        unsafe_allow_html=True
    )

    # -------------------------------------------------------------------------
    # Column Guide & Symbol Legend Expander
    # -------------------------------------------------------------------------
    with st.expander("📖 Column Guide & Symbol Legend (Matrix Explained)", expanded=False):
        st.markdown("""
### 📖 Guide: Columns, Symbols & Rollover Status Explained

#### 1. Status Badges & Glyphs Explained
* **🔄🔴 Loss Rolled (Carried Forward):** The contract closed in this month at a **loss**, and you continued the trade by rolling into a contract in the subsequent month.
  * *Example (TRENT in Apr):* Lost -₹48.3k in April, but you opened a May position to continue the trade. Tagged `🔄🔴`.
* **🔄🟢 Profit Rolled (Carried Forward):** The contract closed in this month at a **profit**, and you rolled into a contract in the subsequent month.
  * *Example (UPL in Apr–Jul):* Made continuous monthly profits and rolled into each subsequent month. Tagged `🔄🟢`.
* **🆕 Fresh Entry:** A brand new position opened in this month (no corresponding contract existed in the preceding month).
  * *Example (LICI in May):* First time traded in this FY with no April position. Tagged `🆕`.
* **🏁🔴 Loss Closed (No Roll):** The position was squared off or expired at a **loss** without rolling to the next month (loss finalized).
  * *Example (PIIND in Sep):* Lost -₹18.6k and no October trade was taken. Tagged `🏁🔴`.
* **🏁🟢 Profit Exited (No Roll):** The position was squared off in **profit** without rolling (profit locked in).
  * *Example (TRENT in May):* Made +₹21.5k profit in May and exited completely with no June trade. Tagged `🏁🟢`.
* **⏸️ Live Open / Active:** The position is currently **active and open** in your Demat / F&O portfolio. Its value reflects the live Mark-to-Market (MTM) P&L based on current market quotes.
  * *Example (BAJAJ-AUTO, BIOCON, ITC in Nov):* Active positions held right now. Tagged `⏸️`.

#### 2. Table Structure & Columns
* **Underlying:** The NSE F&O underlying stock or index (e.g. `BAJAJ-AUTO`, `BIOCON`, `ITC`, `NIFTY`).
* **Apr 26 … Mar 27:** Monthly net P&L for that underlying in that specific month:
  * For past closed months: **Realized P&L** from completed trades.
  * For the current active month (e.g. Nov 26): **Realized P&L + Live Unrealized MTM**.
* **FY TOTAL (Row Total):** Total cumulative P&L generated by that underlying across the entire Financial Year.
* **🏆 TOTAL (MONTH) (Bottom Row):** Total net P&L of all F&O positions combined for that month.
* **Grand Total (Bottom-Right Cell):** Grand total net P&L for your entire F&O trading across the whole FY.
""")

    st.markdown("<br>", unsafe_allow_html=True)

    # -------------------------------------------------------------------------
    # 3. View Mode: Matrix Tab & Dedicated Carry-Forward Ledger Tab
    # -------------------------------------------------------------------------
    raw_matrix = matrix_data.get("matrix", [])
    rollover_ledger = matrix_data.get("rollover_ledger", [])
    exited_ledger = matrix_data.get("exited_ledger", [])
    new_positions_ledger = matrix_data.get("new_positions_ledger", [])
    open_positions_ledger = matrix_data.get("open_positions_ledger", [])
    months_meta = matrix_data.get("months", [])
    col_totals = matrix_data.get("column_totals", {})

    month_keys = [m["key"] for m in months_meta]
    month_labels = [m["label"] for m in months_meta]

    sel_und = None
    sel_col_label = None

    tab_matrix, tab_ledger = st.tabs([
        "📊 12-Month Calendar Matrix",
        "📋 Dedicated Carry-Forward & Rollover Ledger (Combined Clean List)"
    ])

    # =========================================================================
    # TAB 1: 12-MONTH CALENDAR MATRIX
    # =========================================================================
    with tab_matrix:
        f_col1, f_col2 = st.columns([5, 1])
        with f_col1:
            filter_opt = st.radio(
                "Filter Matrix Rows by Stock Activity:",
                options=[
                    "All Positions",
                    "🔄🔴 Loss Carried Forward",
                    "🔄🟢 Profit Carried Forward",
                    "🆕 New Positions",
                    "🏁 Exited / Closed (No Roll)",
                    "⏸️ Open / Active Positions"
                ],
                horizontal=True,
                key=f"{key_prefix}matrix_filter_opt"
            )

        st.caption(
            "💡 **Note on Matrix View:** Filtering here displays the entire 12-month calendar row for any stock matching that activity. "
            "To view **only** the isolated rollover legs without other months, click the **'📋 Dedicated Carry-Forward & Rollover Ledger'** tab above."
        )

        filtered_rows = raw_matrix
        if search_query:
            filtered_rows = [r for r in filtered_rows if search_query in str(r.get("underlying", "")).upper()]

        if filter_opt == "🔄🔴 Loss Carried Forward":
            filtered_rows = [
                r for r in filtered_rows
                if any(m.get("status") == "LOSS_CARRIED" for m in r.get("months", {}).values())
            ]
        elif filter_opt == "🔄🟢 Profit Carried Forward":
            filtered_rows = [
                r for r in filtered_rows
                if any(m.get("status") == "PROFIT_CARRIED" for m in r.get("months", {}).values())
            ]
        elif filter_opt == "🆕 New Positions":
            filtered_rows = [
                r for r in filtered_rows
                if any(m.get("status") == "NEW" for m in r.get("months", {}).values())
            ]
        elif filter_opt == "🏁 Exited / Closed (No Roll)":
            filtered_rows = [
                r for r in filtered_rows
                if any(m.get("status") in ("LOSS_EXITED", "PROFIT_EXITED") for m in r.get("months", {}).values())
            ]
        elif filter_opt == "⏸️ Open / Active Positions":
            filtered_rows = [
                r for r in filtered_rows
                if any(m.get("status") == "OPEN" for m in r.get("months", {}).values())
            ]

        if not filtered_rows:
            st.info("No positions match the current search or filter.")
        else:
            table_data = []
            underlying_index_map = {}

            for row_idx, r in enumerate(filtered_rows):
                und = r.get("underlying", "")
                underlying_index_map[und] = r
                m_dict = r.get("months", {})
                row_cells = {"Underlying": und}

                for m_meta in months_meta:
                    m_key = m_meta["key"]
                    lbl = m_meta["label"]
                    m_cell = m_dict.get(m_key, {})
                    pnl_val = m_cell.get("pnl")
                    st_code = m_cell.get("status", "NONE")
                    row_cells[lbl] = _fmt_pnl_badge(pnl_val, st_code)

                # Last Column: Row Total (FY Total for this underlying)
                row_tot = float(r.get("fy_total_pnl", 0.0) or 0.0)
                tot_sign = "+" if row_tot > 0 else ""
                row_cells["FY TOTAL"] = f"{tot_sign}₹{row_tot:,.0f}"
                table_data.append(row_cells)

            # Append Last Row: Column Totals
            total_row = {"Underlying": "🏆 TOTAL (MONTH)"}
            for m_meta in months_meta:
                m_key = m_meta["key"]
                lbl = m_meta["label"]
                col_v = float(col_totals.get(m_key, 0.0) or 0.0)
                c_sign = "+" if col_v > 0 else ""
                total_row[lbl] = f"{c_sign}₹{col_v:,.0f}" if col_v != 0 else "—"

            # Bottom-right cell: Grand Total
            gt_s = "+" if grand_total > 0 else ""
            total_row["FY TOTAL"] = f"{gt_s}₹{grand_total:,.0f}"
            table_data.append(total_row)

            df_display = pd.DataFrame(table_data)

            st.markdown("#### 📊 12-Month Position Matrix")
            st.caption("💡 **Legend:** 🔄🔴 = Loss Carried Forward | 🔄🟢 = Profit Carried Forward | 🆕 = New Entry | 🏁 = Exited / Closed | ⏸️ = Live Open | Click any cell or position below to inspect")

            grid_response = st.dataframe(
                df_display,
                use_container_width=True,
                hide_index=True,
                selection_mode=["single-cell", "single-row"],
                on_select="rerun",
                key=f"{key_prefix}matrix_grid"
            )

            # Safe extraction of cell/row selection
            selected_cells = []
            selected_rows = []
            if hasattr(grid_response, "selection") and grid_response.selection:
                raw_cells = grid_response.selection.get("cells", [])
                raw_rows = grid_response.selection.get("rows", [])
                if raw_cells:
                    selected_cells = raw_cells
                if raw_rows:
                    selected_rows = raw_rows

            if selected_cells and len(selected_cells) > 0:
                cell_info = selected_cells[0]
                c_row_idx = None
                c_col_name = None

                if isinstance(cell_info, (tuple, list)):
                    c_row_idx = cell_info[0] if len(cell_info) > 0 else None
                    c_col_raw = cell_info[1] if len(cell_info) > 1 else None
                    if isinstance(c_col_raw, int) and c_col_raw < len(df_display.columns):
                        c_col_name = df_display.columns[c_col_raw]
                    else:
                        c_col_name = str(c_col_raw) if c_col_raw is not None else None
                elif isinstance(cell_info, dict):
                    c_row_idx = cell_info.get("row")
                    c_col_name = cell_info.get("column")

                if c_row_idx is not None and c_row_idx < len(filtered_rows):
                    sel_und = filtered_rows[c_row_idx].get("underlying")
                    sel_col_label = c_col_name

            elif selected_rows and len(selected_rows) > 0:
                r_info = selected_rows[0]
                if isinstance(r_info, int):
                    r_idx = r_info
                elif isinstance(r_info, dict):
                    r_idx = r_info.get("row")
                else:
                    r_idx = None

                if r_idx is not None and r_idx < len(filtered_rows):
                    sel_und = filtered_rows[r_idx].get("underlying")

    # =========================================================================
    # TAB 2: DEDICATED CARRY-FORWARD & ROLLOVER LEDGER (COMBINED CLEAN LIST)
    # =========================================================================
    with tab_ledger:
        l_col1, l_col2 = st.columns([5, 1])
        with l_col1:
            ledger_filter = st.radio(
                "Show Only Specific Activity Category:",
                options=[
                    "🔴 Only Losses Carried Forward",
                    "🟢 Only Profits Carried Forward",
                    "🆕 Only Fresh New Positions",
                    "🏁 Only Exited Positions (No Roll)",
                    "⏸️ Only Active Live Open Positions",
                    "🌐 All Rollover Legs Combined"
                ],
                horizontal=True,
                key=f"{key_prefix}ledger_filter_opt"
            )

        st.caption("📋 **Pure Carry-Forward View:** Every row here is an isolated event. When you select 'Only Losses Carried Forward', you see ONLY loss rollover legs without any other months or unrelated profits.")

        # Determine target items & table shape
        target_items = []
        view_category = "ROLLOVER"  # or EXITED, NEW, OPEN

        if ledger_filter == "🔴 Only Losses Carried Forward":
            target_items = [x for x in rollover_ledger if x.get("status_code") == "LOSS_CARRIED"]
            view_category = "ROLLOVER"
        elif ledger_filter == "🟢 Only Profits Carried Forward":
            target_items = [x for x in rollover_ledger if x.get("status_code") == "PROFIT_CARRIED"]
            view_category = "ROLLOVER"
        elif ledger_filter == "🆕 Only Fresh New Positions":
            target_items = list(new_positions_ledger)
            view_category = "NEW"
        elif ledger_filter == "🏁 Only Exited Positions (No Roll)":
            target_items = list(exited_ledger)
            view_category = "EXITED"
        elif ledger_filter == "⏸️ Only Active Live Open Positions":
            target_items = list(open_positions_ledger)
            view_category = "OPEN"
        else:
            target_items = list(rollover_ledger)
            view_category = "ROLLOVER"

        if search_query:
            target_items = [x for x in target_items if search_query in str(x.get("underlying", "")).upper()]

        if not target_items:
            st.info("No records found matching the selected category.")
        else:
            disp_ledger = []
            if view_category == "ROLLOVER":
                for item in target_items:
                    c_pnl = float(item.get("carried_pnl", 0.0) or 0.0)
                    t_pnl = item.get("target_pnl")
                    net_pnl = float(item.get("net_rollover_pnl", c_pnl + (t_pnl or 0.0)))

                    c_sign = "+" if c_pnl > 0 else ""
                    t_sign = "+" if (t_pnl or 0) > 0 else ""
                    t_str = f"{t_sign}{fmt_inr(t_pnl)}" if t_pnl is not None else "— (Open)"
                    net_sign = "+" if net_pnl > 0 else ""

                    disp_ledger.append({
                        "Underlying": item.get("underlying"),
                        "Rolled From": item.get("from_month"),
                        "P&L Carried": f"{c_sign}{fmt_inr(c_pnl)}",
                        "Rolled Into": item.get("to_month"),
                        "Target Month P&L": t_str,
                        "Net Rollover Impact": f"{net_sign}{fmt_inr(net_pnl)}",
                        "Outcome / Rollover Story": item.get("outcome"),
                        "Source Month Contracts": item.get("source_contracts"),
                        "Target Month Contracts": item.get("target_contracts"),
                    })
            elif view_category == "EXITED":
                for item in target_items:
                    pnl_v = float(item.get("pnl", 0.0) or 0.0)
                    sign = "+" if pnl_v > 0 else ""
                    disp_ledger.append({
                        "Underlying": item.get("underlying"),
                        "Exit Month": item.get("month"),
                        "Final Booked P&L": f"{sign}{fmt_inr(pnl_v)}",
                        "Status": item.get("status_badge"),
                        "Action / Reason": item.get("action"),
                        "Contracts Traded": item.get("contracts")
                    })
            elif view_category == "NEW":
                for item in target_items:
                    pnl_v = float(item.get("pnl", 0.0) or 0.0)
                    sign = "+" if pnl_v > 0 else ""
                    disp_ledger.append({
                        "Underlying": item.get("underlying"),
                        "Entry Month": item.get("month"),
                        "Initial Month P&L": f"{sign}{fmt_inr(pnl_v)}",
                        "Status": item.get("status_badge"),
                        "Trade Action": item.get("action"),
                        "Contracts Traded": item.get("contracts")
                    })
            elif view_category == "OPEN":
                for item in target_items:
                    pnl_v = float(item.get("pnl", 0.0) or 0.0)
                    sign = "+" if pnl_v > 0 else ""
                    disp_ledger.append({
                        "Underlying": item.get("underlying"),
                        "Active Month": item.get("month"),
                        "Live Unrealized MTM": f"{sign}{fmt_inr(pnl_v)}",
                        "Status": item.get("status_badge"),
                        "Portfolio State": item.get("action"),
                        "Open Contracts": item.get("contracts")
                    })

            df_ledger = pd.DataFrame(disp_ledger)

            st.markdown(f"##### 📋 Showing {len(df_ledger)} Records ({ledger_filter})")
            st.caption("💡 Click any row to inspect its exact calculation breakdown and complete lifecycle below.")

            ledger_grid = st.dataframe(
                df_ledger,
                use_container_width=True,
                hide_index=True,
                selection_mode=["single-row"],
                on_select="rerun",
                key=f"{key_prefix}ledger_grid_{hash(ledger_filter) % 10000}"
            )

            # Row click selection in ledger
            if hasattr(ledger_grid, "selection") and ledger_grid.selection:
                l_rows = ledger_grid.selection.get("rows", [])
                if l_rows and len(l_rows) > 0:
                    l_idx = l_rows[0]
                    if isinstance(l_idx, int) and l_idx < len(target_items):
                        sel_und = target_items[l_idx].get("underlying")
                        sel_col_label = target_items[l_idx].get("from_month") or target_items[l_idx].get("month")

    # -------------------------------------------------------------------------
    # 5. Interactive Cell & Position Inspector
    # -------------------------------------------------------------------------
    available_und_names = [r.get("underlying") for r in raw_matrix]

    st.markdown("---")
    st.subheader("🔍 Deep-Dive Inspection: Cell Breakdown & Position Dossier")

    underlying_index_map = {r.get("underlying"): r for r in raw_matrix}

    month_options = ["(All Months / Full FY)"] + month_labels

    if sel_und and sel_und in available_und_names:
        st.session_state[f"{key_prefix}inspect_und_picker"] = sel_und
    if sel_col_label and sel_col_label in month_options:
        st.session_state[f"{key_prefix}inspect_col_picker"] = sel_col_label

    d_col1, d_col2 = st.columns([3, 2])
    with d_col1:
        cur_und_val = st.session_state.get(f"{key_prefix}inspect_und_picker", available_und_names[0] if available_und_names else None)
        und_idx = available_und_names.index(cur_und_val) if cur_und_val in available_und_names else 0

        inspected_und = st.selectbox(
            "📌 Inspect Position (Underlying):",
            options=available_und_names,
            index=und_idx,
            key=f"{key_prefix}inspect_und_picker"
        )

    with d_col2:
        cur_col_val = st.session_state.get(f"{key_prefix}inspect_col_picker", month_options[0])
        col_idx = month_options.index(cur_col_val) if cur_col_val in month_options else 0

        inspected_col = st.selectbox(
            "📅 Inspect Specific Month Cell:",
            options=month_options,
            index=col_idx,
            key=f"{key_prefix}inspect_col_picker"
        )

    # -------------------------------------------------------------------------
    # 6. Render "Why this value appeared" (Cell Mathematical Breakdown)
    # -------------------------------------------------------------------------
    active_und_data = underlying_index_map.get(inspected_und)
    if not active_und_data:
        st.info("Select a position to inspect.")
        return

    # Check if a specific month cell is selected
    if inspected_col != "(All Months / Full FY)" and inspected_col in month_labels:
        target_m_idx = month_labels.index(inspected_col)
        target_m_meta = months_meta[target_m_idx]
        target_m_key = target_m_meta["key"]
        target_m_fullname = target_m_meta["full_name"]

        m_cell = active_und_data.get("months", {}).get(target_m_key, {})
        cell_pnl = m_cell.get("pnl")
        why = m_cell.get("why_breakdown")

        st.markdown(
            f"### 🧮 Calculation Breakdown: Why `{inspected_und}` P&L is "
            f"**{fmt_inr(cell_pnl) if cell_pnl is not None else '₹0.00'}** in {target_m_fullname}"
        )

        if not why or not why.get("components"):
            st.info(f"No trading activity recorded for {inspected_und} in {target_m_fullname}.")
        else:
            pnl_c = "#00c853" if (cell_pnl or 0) >= 0 else "#ff5252"

            st.markdown(
                f"<div style='background:#1a1e24;padding:16px;border-radius:8px;border-left:5px solid {pnl_c};margin-bottom:15px;'>"
                f"<div style='color:#8b949e;font-size:12px;text-transform:uppercase;font-weight:700;'>Mathematical Derivation Formula</div>"
                f"<div style='color:#e6edf3;font-size:16px;font-weight:700;margin-top:4px;'>{why.get('formula')}</div>"
                f"<div style='color:#8b949e;font-size:12px;margin-top:6px;'>Status: <b>{m_cell.get('status_badge')}</b> | Realized: <b>{fmt_inr(m_cell.get('realized_pnl',0))}</b> | Live Unrealized MTM: <b>{fmt_inr(m_cell.get('unrealized_pnl',0))}</b></div>"
                f"</div>",
                unsafe_allow_html=True
            )

            # Trade Components Table
            st.markdown("##### 📋 Trade-by-Trade Contract Breakdown for this Month:")
            comp_rows = []
            for c in why.get("components", []):
                p_val = c.get("realized_pnl", 0.0) + c.get("unrealized_pnl", 0.0)
                p_str = fmt_inr(p_val)
                if p_val > 0:
                    p_str = f"+{p_str}"

                comp_rows.append({
                    "Contract Symbol": c.get("contract"),
                    "Type": c.get("instrument"),
                    "Strike": f"{c.get('strike'):.0f}" if c.get("strike", 0) > 0 else "—",
                    "Expiry": c.get("expiry"),
                    "Qty": c.get("quantity"),
                    "Buy Price / Avg": fmt_inr(c.get("buy_price")),
                    "Buy Value": fmt_inr(c.get("buy_value")),
                    "Buy Date": c.get("buy_date") or "—",
                    "Sell / Live Price": fmt_inr(c.get("sell_price")),
                    "Sell / MTM Value": fmt_inr(c.get("sell_value")),
                    "Sell Date": c.get("sell_date") or "—",
                    "Net P&L": p_str,
                    "Carry-Forward Action": c.get("action_status")
                })

            df_comp = pd.DataFrame(comp_rows)
            st.dataframe(df_comp, use_container_width=True, hide_index=True)

    # -------------------------------------------------------------------------
    # 7. Render "All About That Position" (Full FY Lifecycle Dossier)
    # -------------------------------------------------------------------------
    st.markdown("<br>", unsafe_allow_html=True)
    lifecycle = active_und_data.get("lifecycle", {})

    st.markdown(f"### 📖 Complete Position Dossier: `{inspected_und}` ({active_fy_label})")

    l_pnl = float(lifecycle.get("fy_total_pnl", 0.0) or 0.0)
    l_loss_cf = float(lifecycle.get("loss_carried_forward", 0.0) or 0.0)
    l_profit_cf = float(lifecycle.get("profit_carried_forward", 0.0) or 0.0)
    l_months = lifecycle.get("months_active", 0)

    lp_col = "#00c853" if l_pnl >= 0 else "#ff5252"
    lp_sign = "+" if l_pnl >= 0 else ""

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Overall FY Net P&L", f"{lp_sign}{fmt_inr(l_pnl)}")
    c2.metric("Months Active", f"{l_months} / 12 months")
    c3.metric("Loss Carried Forward", fmt_inr(l_loss_cf), delta="Rolled Loss" if l_loss_cf < 0 else "None", delta_color="inverse")
    c4.metric("Profit Carried Forward", f"+{fmt_inr(l_profit_cf)}" if l_profit_cf > 0 else "₹0.00")

    # Chronological Rollover Journey
    st.markdown("##### 🔗 Rollover Chain & Month-by-Month Evolution:")
    chain = lifecycle.get("rollover_chain", [])
    if not chain:
        st.info("No rollover history for this underlying.")
    else:
        chain_display = []
        for step in chain:
            step_pnl = float(step.get("pnl", 0.0) or 0.0)
            step_sign = "+" if step_pnl >= 0 else ""
            chain_display.append({
                "Month": step.get("month_label"),
                "Net P&L": f"{step_sign}{fmt_inr(step_pnl)}",
                "Carry Status": step.get("status_badge"),
                "Active Contracts": step.get("contracts_count"),
            })
        st.dataframe(pd.DataFrame(chain_display), use_container_width=True, hide_index=True)

    # Detailed Full Year Trades for this Position
    with st.expander(f"📜 View All FY Transactions & Orders for {inspected_und}", expanded=False):
        all_contracts_list = []
        for step in chain:
            for c in step.get("components", []):
                p_val = c.get("realized_pnl", 0.0) + c.get("unrealized_pnl", 0.0)
                all_contracts_list.append({
                    "Month": step.get("month_label"),
                    "Contract Symbol": c.get("contract"),
                    "Type": c.get("instrument"),
                    "Strike": c.get("strike"),
                    "Expiry": c.get("expiry"),
                    "Qty": c.get("quantity"),
                    "Buy Avg": fmt_inr(c.get("buy_price")),
                    "Sell Avg": fmt_inr(c.get("sell_price")),
                    "Buy Date": c.get("buy_date"),
                    "Sell Date": c.get("sell_date"),
                    "Net P&L": fmt_inr(p_val),
                    "Carry Status": c.get("action_status")
                })

        if all_contracts_list:
            st.dataframe(pd.DataFrame(all_contracts_list), use_container_width=True, hide_index=True)
        else:
            st.info("No individual contract logs recorded.")
