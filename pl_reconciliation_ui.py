"""
pl_reconciliation_ui.py
=======================
UI module for 3-Way Reconciliation:
  • Broker Reported P&L (Equity + F&O)
  • Project FIFO P&L
  • Financial Ledger (Settlements + Charges)
  • Scrip Verification & Mapping Overrides (like Dividend Check)
  • 1-Click Excel Export for Tax Filing / CA
"""

import io
import streamlit as st
import pandas as pd

try:
    from ui_utils import fmt_inr
    from api_client import upload_and_reconcile_broker_pl, save_recon_symbol_mappings, apply_pl_corrections
except ImportError:
    from frontend.ui_utils import fmt_inr
    from frontend.api_client import upload_and_reconcile_broker_pl, save_recon_symbol_mappings, apply_pl_corrections

try:
    from backend.services.pl_reconciliation_service import export_reconciliation_excel
except ImportError:
    export_reconciliation_excel = None


def _color_diff(val):
    try:
        s = str(val).replace("₹", "").replace(",", "").strip()
        v = float(s)
        if abs(v) <= 2.0:
            return "color: #6fcf97; font-weight: bold;"  # matched (green)
        elif v > 0:
            return "color: #64b5f6; font-weight: bold;"  # broker higher (blue)
        elif v < 0:
            return "color: #f48fb1; font-weight: bold;"  # project higher / variance (pink/red)
    except Exception:
        pass
    return ""


def _color_status(val):
    s = str(val)
    if "MATCHED" in s:
        return "color: #6fcf97; font-weight: bold;"
    elif "MISSING_IN_TRADEBOOK" in s:
        return "color: #ffb74d; font-weight: bold;"  # Amber / orange for missing closed trade in tradebook
    elif "DISCREPANCY" in s or "EXTRA" in s or "UNMAPPED" in s:
        return "color: #f48fb1; font-weight: bold;"
    return ""


def render_3way_pl_reconciliation(user_id: int, user_broker: str = "5paisa", key_prefix: str = ""):
    """
    Renders the 3-Way P&L Reconciliation module:
    Allows user to upload their broker P&L report Excel sheet,
    presents a comprehensive mathematical audit, interactive scrip verification editor,
    and 1-click Excel export.
    """
    st.caption(
        "Upload your broker's official P&L report (e.g. 5paisa's `Taxation_Report_FY_...xls` / `BookedP&LReport.xls`) "
        "to cross-audit reported trading profits against internal FIFO P&L and all clearing ledger charges."
    )

    col_sel1, col_sel2 = st.columns([1, 2], vertical_alignment="center")
    with col_sel1:
        broker_opts = ["5paisa", "Zerodha", "IIFL", "Generic Broker"]
        def_idx = 0
        if user_broker and user_broker.lower() in [b.lower() for b in broker_opts]:
            for i, b in enumerate(broker_opts):
                if b.lower() == user_broker.lower():
                    def_idx = i
                    break
        sel_broker = st.selectbox(
            "Select Broker",
            broker_opts,
            index=def_idx,
            key=f"{key_prefix}pl_recon_broker_select_{user_id}"
        )
    with col_sel2:
        sel_seg_label = st.radio(
            "Select Segment / File Type",
            ["Combined (Equity + F&O)", "Equity Only", "F&O Only"],
            horizontal=True,
            key=f"{key_prefix}pl_recon_seg_radio_{user_id}"
        )

    seg_map = {
        "Combined (Equity + F&O)": "ALL",
        "Equity Only": "EQ",
        "F&O Only": "FNO",
    }
    sel_segment = seg_map.get(sel_seg_label, "ALL")

    cache_key = f"recon_3way_data_{user_id}"
    map_state_key = f"recon_user_overrides_{user_id}"
    if map_state_key not in st.session_state:
        st.session_state[map_state_key] = {}

    col_up1, col_up2 = st.columns([3, 1], vertical_alignment="bottom")
    with col_up1:
        pl_file = st.file_uploader(
            "Upload Broker P&L Report (.xls / .xlsx / .csv)",
            type=["xls", "xlsx", "csv"],
            key=f"{key_prefix}pl_recon_file_{user_id}",
            help="Upload the official P&L Excel/CSV report downloaded directly from your broker."
        )
    with col_up2:
        if st.button("🔄 Clear / Reset", key=f"{key_prefix}pl_recon_clear_{user_id}"):
            st.session_state.pop(cache_key, None)
            st.session_state.pop(f"last_recon_file_{user_id}", None)
            st.session_state.pop(map_state_key, None)
            st.session_state.pop(f"recon_just_applied_{user_id}", None)
            st.rerun()

    file_signature = f"{pl_file.name}_{sel_broker}_{sel_segment}" if pl_file is not None else ""

    if pl_file is not None and st.session_state.get(f"last_recon_file_{user_id}") != file_signature:
        with st.spinner("Parsing broker report and running 3-Way Reconciliation..."):
            try:
                res = upload_and_reconcile_broker_pl(
                    user_id=user_id,
                    file_bytes=pl_file.getvalue(),
                    filename=pl_file.name,
                    broker=sel_broker,
                    segment=sel_segment,
                    manual_mappings=st.session_state.get(map_state_key, {}),
                )
                if res.get("status") == "error":
                    st.error(f"Failed to reconcile broker P&L: {res.get('message')}")
                    return
                st.session_state[cache_key] = res
                st.session_state[f"last_recon_file_{user_id}"] = file_signature
                st.success("Reconciliation successfully computed!")
            except Exception as e:
                st.error(f"Failed to reconcile broker P&L: {e}")
                return

    data = st.session_state.get(cache_key)
    if not data or data.get("status") != "success":
        st.info("💡 Upload your broker P&L report above to generate the 3-Way Reconciliation audit.")
        return

    summary = data.get("summary", {})
    eq_comp = data.get("equity_comparison", [])
    fno_comp = data.get("fno_comparison", [])
    mapping_list = data.get("mapping_table", [])
    fno_mapping_list = data.get("fno_mapping_table", [])
    date_range = data.get("date_range", "")
    user_reminder = data.get("user_reminder")

    st.divider()

    # ── User Advisory / Health Check Banner ─────────────────────────────────
    coverage_health = data.get("coverage_health", {})
    if coverage_health.get("is_txn_range_mismatch"):
        st.warning(
            f"📅 **Tradebook Date Coverage Gap:** Broker statement covers **`{date_range}`**, "
            f"but your uploaded tradebook transactions cover **`{coverage_health.get('txn_min_date')}` to `{coverage_health.get('txn_max_date')}`** "
            f"({coverage_health.get('txn_total_count', 0):,} transactions). "
            f"{coverage_health.get('mismatch_message', '')} "
            f"Sales closed after `{coverage_health.get('txn_max_date')}` cannot be verified until the latest tradebook is uploaded."
        )
    elif user_reminder:
        st.warning(user_reminder)

    # ── Header & Executive Summary with 1-Click Excel Export ────────────────
    col_hdr1, col_hdr2 = st.columns([3, 1], vertical_alignment="center")
    with col_hdr1:
        st.markdown(f"### 📋 Audit Statement Period: `{date_range}`")
    with col_hdr2:
        if export_reconciliation_excel is not None:
            try:
                excel_bytes = export_reconciliation_excel(data)
                clean_dt = date_range.replace(" ", "_").replace("/", "-")
                st.download_button(
                    label="📥 Export Audit (.xlsx)",
                    data=excel_bytes,
                    file_name=f"3way_recon_{sel_broker}_{clean_dt}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    key=f"{key_prefix}btn_excel_export_{user_id}",
                    use_container_width=True,
                    help="Download full audit report with summary, equity, F&O, ledger charges, and mappings."
                )
            except Exception as ex_err:
                pass

    m1, m2, m3, m4, m5 = st.columns(5)
    b_tot = summary.get("broker_total_pnl", 0.0)
    p_tot = summary.get("project_total_pnl", 0.0)
    variance = summary.get("pnl_variance", 0.0)
    tot_charges = summary.get("total_ledger_charges", 0.0)
    net_cash = summary.get("true_net_cash_gain", 0.0)

    b_eq = summary.get("broker_equity_pnl", 0.0)
    b_fno = summary.get("broker_fno_pnl", 0.0)
    p_eq = summary.get("project_equity_pnl", 0.0)
    p_fno = summary.get("project_fno_pnl", 0.0)
    v_eq = round(b_eq - p_eq, 2)
    v_fno = round(b_fno - p_fno, 2)

    m1.metric("Broker Total P&L", fmt_inr(b_tot), help="Equity + F&O P&L reported by broker")
    m1.caption(f"📊 Eq: **`{fmt_inr(b_eq)}`**  |  📈 F&O: **`{fmt_inr(b_fno)}`**")

    m2.metric("Project FIFO P&L", fmt_inr(p_tot), help="FIFO Realized P&L calculated by project engine")
    m2.caption(f"📊 Eq: **`{fmt_inr(p_eq)}`**  |  📈 F&O: **`{fmt_inr(p_fno)}`**")

    net_variance_after_charges = round(variance + tot_charges, 2)
    m3.metric(
        "P&L Variance (Δ)",
        fmt_inr(variance),
        delta="Match" if abs(variance) <= 2.0 else (f"After Tax: {fmt_inr(net_variance_after_charges)}" if tot_charges > 0 else f"{variance:+.2f}"),
        delta_color="normal" if (abs(variance) <= 2.0 or (tot_charges > 0 and abs(net_variance_after_charges) <= max(2500.0, tot_charges * 0.05))) else "inverse",
        help="Broker P&L minus Project P&L (raw gross-vs-net difference before ledger charges)"
    )
    m3.caption(
        f"Eq Δ: **`{fmt_inr(v_eq)}`**  |  F&O Δ: **`{fmt_inr(v_fno)}`**"
        + (f"  |  Net Δ: **`{fmt_inr(net_variance_after_charges)}`**" if tot_charges > 0 else "")
    )

    m4.metric("Total Ledger Charges", fmt_inr(tot_charges), help="STT, GST, Turnover, Stamp duty, DP, Brokerage fees debited in ledger")
    m5.metric(
        "True Net Cash Gain",
        fmt_inr(net_cash),
        delta="Profit" if net_cash >= 0 else "Loss",
        delta_color="normal" if net_cash >= 0 else "inverse",
        help="Reported Gross P&L minus Total Charges"
    )

    # ── Banner Proof ─────────────────────────────────────────────────────────
    if abs(variance) <= 2.0 and summary.get("discrepancy_stocks_count", 0) == 0:
        st.success("✅ **Perfect 100% Match!** Broker P&L matches Project FIFO P&L with zero variance across all stocks.")
    elif tot_charges > 0 and abs(net_variance_after_charges) <= max(2500.0, tot_charges * 0.05):
        st.success(
            f"✅ **Reconciled After Ledger Charges!** Raw P&L Variance (**`{fmt_inr(variance)}`**) is explained by "
            f"Ledger Charges (**`{fmt_inr(tot_charges)}`**), leaving a Net Unexplained Variance of **`{fmt_inr(net_variance_after_charges)}`**."
        )
    else:
        st.warning(
            f"⚖️ **Audit Variance Detected**: Found **{summary.get('discrepancy_stocks_count', 0)}** stock(s) with variances. "
            f"Common causes: Unmapped scrip aliases, corporate actions, or date boundary differences."
        )

    # ── Mathematical Proof Card ──────────────────────────────────────────────
    with st.expander("🔍 3-Way Mathematical Proof & Balance Explanation", expanded=False):
        buy_t = summary.get("buy_turnover", 0.0)
        sell_t = summary.get("sell_turnover", 0.0)
        net_cap = summary.get("net_trade_cash_movement", 0.0)
        exch_net = summary.get("exchange_settlements_net", 0.0)

        st.markdown(f"""
| Reconciliation Component | Amount (₹) | Formula / Derivation |
|:---|:---|:---|
| **Broker Equity Realized P&L** | `{fmt_inr(summary.get('broker_equity_pnl', 0.0))}` | Official Broker Equity sheet |
| **Broker F&O Realized P&L** | `{fmt_inr(summary.get('broker_fno_pnl', 0.0))}` | Official Broker F&O sheet |
| **Total Broker Gross P&L (A)** | `₹{b_tot:,.2f}` | Equity + F&O Gross |
| **Project FIFO Gross P&L (B)** | `₹{p_tot:,.2f}` | Transaction-engine matched trades |
| **P&L Variance (A − B)** | `₹{variance:,.2f}` | Discrepancy between Tradebook and Broker |
| **Total Charges in Financial Ledger (C)** | `₹{tot_charges:,.2f}` | STT + Turnover + GST + Stamp + DP + Brokerage |
| **True Realized Cash Take-Home (A − C)** | `₹{net_cash:,.2f}` | Gross Trading P&L minus all fees |
| **Total Exchange Settlements in Ledger** | `{fmt_inr(exch_net)}` | Clearing corporation Net Credits/Debits |
""")

        st.markdown("---")
        st.markdown("#### 🌊 Visual Cash Flow Waterfall: How Trading P&L Reconciles with Ledger Settlements")
        st.caption("A financial ledger records daily net cash settlement bills across all stocks (buys + sells), while P&L only measures closed sales:")

        wf_col1, wf_col2 = st.columns(2)
        with wf_col1:
            st.info(f"""
**Step 1: Realized Profit & Take-Home**
* **Gross Realized Trading P&L:** `₹{b_tot:,.2f}`
* **Less Total Ledger Charges & Taxes:** `−₹{tot_charges:,.2f}`
* **= True Net Realized Cash Gain:** **`₹{net_cash:,.2f}`**
*(Your actual take-home profit after all DP, STT, GST, and brokerage fees)*
""")
        with wf_col2:
            st.info(f"""
**Step 2: Period Capital Movements**
* **Total Buys (Cash Outflow):** `−₹{buy_t:,.2f}` *(New stock purchases)*
* **Total Sells (Cash Inflow):** `+₹{sell_t:,.2f}` *(Principal recovered + profits)*
* **Net Trade Cash Flow:** **`{'+' if net_cap >= 0 else ''}₹{net_cap:,.2f}`**
* **Exchange Settlement Net:** **`{fmt_inr(exch_net)}`** *(Total credited/debited to bank/ledger)*
""")

    # ── Persistent Action Flash Message (Top-level) ───────────────────────────
    flash_key = f"recon_flash_success_{user_id}"
    flash_actions_key = f"recon_flash_actions_{user_id}"
    flash_err_key = f"recon_flash_error_{user_id}"

    # Clear legacy un-scoped flash keys to prevent stale banners when switching accounts
    st.session_state.pop("recon_flash_success", None)
    st.session_state.pop("recon_flash_actions", None)
    st.session_state.pop("recon_flash_error", None)

    if flash_key in st.session_state:
        st.success(f"✅ {st.session_state.pop(flash_key)}")
        actions = st.session_state.pop(flash_actions_key, [])
        if actions:
            with st.expander("📋 Details of Actions Applied", expanded=True):
                for a in actions:
                    st.markdown(f"• **{a.get('symbol')}**: {a.get('message', a.get('result'))}")

    if flash_err_key in st.session_state:
        st.error(f"❌ {st.session_state.pop(flash_err_key)}")

    # ── Audit Drilldown Tabs ──────────────────────────────────────────────────
    tot_map_count = len(mapping_list) + len(fno_mapping_list)
    t_eq, t_fno, t_charges, t_mapping = st.tabs([
        f"📊 Equity Stock Audit ({len(eq_comp)})",
        f"📈 F&O Contracts Audit ({len(fno_comp)})",
        "💸 Ledger Charges & Taxes Breakdown",
        f"🔍 Scrip Mapping & Verification ({tot_map_count})",
    ])

    # ── Tab 1: Equity Stock-by-Stock Audit ─────────────────────────────────────
    with t_eq:

        if not eq_comp:
            st.info("No equity transactions reported in this period.")
        else:
            filter_mode = st.radio(
                "Filter Stocks",
                ["Show All", "Discrepancies Only", "Matched Only"],
                horizontal=True,
                key=f"{key_prefix}pl_recon_filter_{user_id}"
            )

            df_eq = pd.DataFrame(eq_comp)
            if filter_mode == "Discrepancies Only":
                df_eq = df_eq[~df_eq["status"].isin(["MATCHED", "MATCHED_WITH_TAX"])]
            elif filter_mode == "Matched Only":
                df_eq = df_eq[df_eq["status"].isin(["MATCHED", "MATCHED_WITH_TAX"])]

            if df_eq.empty:
                st.info(f"No records matching filter '{filter_mode}'.")
            else:
                if "term" not in df_eq.columns:
                    df_eq["term"] = "Combined"
                for col_name in ["project_buy_val", "project_sell_val"]:
                    if col_name not in df_eq.columns:
                        df_eq[col_name] = 0.0
                if "net_variance" not in df_eq.columns:
                    df_eq["net_variance"] = df_eq["difference"].astype(float) + df_eq["allocated_tax"].astype(float)

                disp_df = df_eq[[
                    "symbol", "term", "broker_qty", "project_qty",
                    "broker_buy_val", "project_buy_val",
                    "broker_sell_val", "project_sell_val",
                    "broker_pnl", "delivery_pnl", "intraday_pnl", "project_pnl",
                    "difference", "allocated_tax", "net_variance", "status", "diagnosis"
                ]].copy()

                disp_df.columns = [
                    "Symbol", "Holding Term", "Broker Qty", "Project Qty",
                    "Broker Buy Val", "System Buy Val",
                    "Broker Sell Val", "System Sell Val",
                    "Broker P&L", "Delivery P&L", "Intraday P&L", "Total System P&L",
                    "Difference", "Allocated Taxes", "Net Variance (After Tax)", "Status", "Audit Notes"
                ]

                # Format quantities and currencies
                for qcol in ["Broker Qty", "Project Qty"]:
                    disp_df[qcol] = disp_df[qcol].apply(lambda v: f"{int(float(v)):,}" if pd.notna(v) and float(v).is_integer() else f"{float(v):,.2f}")
                for ccol in ["Broker Buy Val", "System Buy Val", "Broker Sell Val", "System Sell Val", "Broker P&L", "Delivery P&L", "Intraday P&L", "Total System P&L", "Difference", "Allocated Taxes", "Net Variance (After Tax)"]:
                    disp_df[ccol] = disp_df[ccol].apply(lambda v: f"₹{float(v):,.2f}" if pd.notna(v) else "—")

                try:
                    styled_eq = disp_df.style                         .map(_color_diff, subset=["Difference", "Net Variance (After Tax)"])                         .map(_color_status, subset=["Status"])
                except AttributeError:
                    styled_eq = disp_df.style                         .applymap(_color_diff, subset=["Difference", "Net Variance (After Tax)"])                         .applymap(_color_status, subset=["Status"])

                st.dataframe(styled_eq, use_container_width=True, hide_index=True)

                # ── 1-Click P&L Auto-Align & Smart Corrections ─────────────
                discrepancies = [r for r in eq_comp if r.get("status") not in ("MATCHED", "MATCHED_WITH_TAX")]
                if discrepancies:
                    st.markdown("<br>", unsafe_allow_html=True)
                    with st.expander(
                        f"⚡ 1-Click P&L Auto-Align & Corrections ({len(discrepancies)} actionable stocks)",
                        expanded=True
                    ):
                        st.markdown(
                            "**Quick-Align your Tradebook with Broker P&L:** Rather than editing transactions manually, "
                            "the system has pre-calculated the exact adjustments (cost basis sync, missing trades, alias linking) "
                            "needed to align your system FIFO P&L with your official broker statement. "
                            "Review the proposed corrections below and click **'Apply Selected P&L Corrections'**."
                        )

                        corr_items = []
                        for idx, item in enumerate(discrepancies):
                            sym = str(item.get("symbol", "") or "").strip().upper()
                            comp = str(item.get("company_name", sym) or "").strip()
                            status = str(item.get("status", "") or "").strip()
                            b_qty = float(item.get("broker_qty", 0.0) or 0.0)
                            p_qty = float(item.get("project_qty", 0.0) or 0.0)
                            b_buy = float(item.get("broker_buy_val", 0.0) or 0.0)
                            p_buy = float(item.get("project_buy_val", 0.0) or 0.0)
                            b_sell = float(item.get("broker_sell_val", 0.0) or 0.0)
                            p_sell = float(item.get("project_sell_val", 0.0) or 0.0)
                            b_pnl = float(item.get("broker_pnl", 0.0) or 0.0)
                            p_pnl = float(item.get("project_pnl", 0.0) or 0.0)
                            diff = float(item.get("difference", 0.0) or 0.0)
                            isin_code = str(item.get("broker_isin") or item.get("isin", "") or "").strip()

                            unit_b_price = round(b_buy / b_qty, 2) if b_qty > 0 and b_buy > 0 else 0.0
                            unit_p_price = round(p_buy / p_qty, 2) if p_qty > 0 and p_buy > 0 else 0.0

                            # Sensible defaults to prevent UnboundLocalError
                            def_action = "Keep As Is (Other Broker / Trade)"
                            def_apply = False
                            target_p = unit_b_price if unit_b_price > 0 else unit_p_price
                            issue_desc = item.get("diagnosis") or f"P&L variance detected (Diff: ₹{diff:,.2f})"

                            if status == "DISCREPANCY" and b_qty > 0:
                                if (b_qty - p_qty) > 0.01:
                                    def_action = "Auto-Create Missing Trades"
                                    def_apply = True
                                    issue_desc = f"Missing {b_qty - p_qty:g} shares in tradebook (e.g. Buyback/Off-market)"
                                    target_p = unit_b_price
                                elif abs(b_buy - p_buy) > 5.0 or abs(unit_b_price - unit_p_price) > 0.05:
                                    if abs(unit_b_price - unit_p_price) < 0.01:
                                        if abs(b_sell - p_sell) > 5.0:
                                            def_action = "Keep As Is (Other Broker / Trade)"
                                            def_apply = False
                                            issue_desc = f"Sell Value Variance (System: ₹{p_sell:,.2f} vs Broker: ₹{b_sell:,.2f})"
                                        else:
                                            def_action = "Sync Buy Cost to Broker"
                                            def_apply = False
                                            issue_desc = f"Cost Basis Variance (System: ₹{unit_p_price:,.2f} vs Broker: ₹{unit_b_price:,.2f}) — Synced within 2-decimal rounding"
                                    else:
                                        def_action = "Sync Buy Cost to Broker"
                                        just_applied = st.session_state.get(f"recon_just_applied_{user_id}", set())
                                        if sym in just_applied:
                                            def_apply = False
                                            issue_desc = f"Cost Basis Variance (System: ₹{unit_p_price:,.2f} vs Broker: ₹{unit_b_price:,.2f}) — Already applied; verify Transactions / Corporate Actions"
                                        else:
                                            def_apply = True
                                            issue_desc = f"Cost Basis Variance (System: ₹{unit_p_price:,.2f} vs Broker: ₹{unit_b_price:,.2f})"
                                    target_p = unit_b_price
                                elif abs(b_sell - p_sell) > 5.0:
                                    def_action = "Keep As Is (Other Broker / Trade)"
                                    def_apply = False
                                    issue_desc = f"Sell Value Variance (System: ₹{p_sell:,.2f} vs Broker: ₹{b_sell:,.2f})"
                                    target_p = unit_b_price
                                else:
                                    def_action = "Keep As Is (Other Broker / Trade)"
                                    def_apply = False
                                    issue_desc = item.get("diagnosis") or f"P&L Discrepancy (Diff: ₹{diff:,.2f})"
                                    target_p = unit_b_price
                            elif status == "MISSING_IN_TRADEBOOK":
                                def_action = "Auto-Create Missing Trades"
                                def_apply = True
                                issue_desc = "Broker reported trade missing in tradebook"
                                target_p = unit_b_price
                            elif status == "EXTRA_IN_PROJECT":
                                if item.get("has_synthetic"):
                                    def_action = "Remove Synthetic Reconciliation Trade"
                                    def_apply = (not item.get("has_real_trades", True))
                                    issue_desc = item.get("diagnosis") or "Synthetic reconciliation entry not in broker statement"
                                else:
                                    def_action = "Keep As Is (Other Broker / Trade)"
                                    def_apply = False
                                    issue_desc = "Recorded in tradebook but not in this statement"
                                target_p = unit_p_price
                            else:
                                def_action = "Keep As Is (Other Broker / Trade)"
                                def_apply = False
                                issue_desc = item.get("diagnosis") or f"Discrepancy (Diff: ₹{diff:,.2f})"
                                target_p = unit_b_price or unit_p_price

                            corr_items.append({
                                "idx": idx,
                                "apply": def_apply,
                                "symbol": sym,
                                "company": comp,
                                "issue": issue_desc,
                                "action": def_action,
                                "broker_qty": b_qty,
                                "project_qty": p_qty,
                                "p_qty": p_qty,
                                "p_buy": p_buy,
                                "p_sell": p_sell,
                                "target_price": target_p,
                                "b_buy": b_buy,
                                "b_sell": b_sell,
                                "b_pnl": b_pnl,
                                "diff": diff,
                                "isin": isin_code,
                                "status": status,
                                "holding_term": item.get("term", item.get("holding_term", "Combined")),
                                "trade_date": str(data.get("from_date") or "2025-04-01").strip(),
                                "from_date": str(data.get("from_date") or "").strip(),
                                "to_date": str(data.get("to_date") or "").strip(),
                            })

                        df_corr = pd.DataFrame(corr_items)

                        col_cfg = {
                            "apply": st.column_config.CheckboxColumn("Apply?", default=True, help="Check to include this correction"),
                            "symbol": st.column_config.TextColumn("Symbol", disabled=True),
                            "issue": st.column_config.TextColumn("Issue Detected", disabled=True),
                            "action": st.column_config.SelectboxColumn(
                                "Correction Action",
                                options=[
                                    "Sync Buy Cost to Broker",
                                    "Auto-Create Missing Trades",
                                    "Remove Synthetic Reconciliation Trade",
                                    "Keep As Is (Other Broker / Trade)",
                                    "Skip / Ignore",
                                ],
                                required=True,
                            ),
                            "target_price": st.column_config.NumberColumn(
                                "Target Price (₹)",
                                min_value=0.0,
                                format="₹%.2f",
                                help="Unit purchase price to sync or create trade with"
                            ),
                            "broker_qty": st.column_config.NumberColumn(
                                "Quantity",
                                format="%g",
                                disabled=True
                            ),
                            "diff": st.column_config.NumberColumn(
                                "Variance (₹)",
                                format="₹%.2f",
                                disabled=True
                            ),
                        }

                        col_cfg["trade_date"] = st.column_config.TextColumn(
                            "Effective Buy Date",
                            help="Opening date for missing buy lot (defaults to start of FY to ensure sales are matched)",
                        )
                        disp_corr_df = df_corr[["apply", "symbol", "issue", "action", "target_price", "broker_qty", "trade_date", "diff"]].copy()

                        edited_corr = st.data_editor(
                            disp_corr_df,
                            key=f"{key_prefix}pl_corrections_editor_{user_id}",
                            use_container_width=True,
                            hide_index=True,
                            column_config=col_cfg,
                        )

                        btn_col1, btn_col2 = st.columns([1, 2], vertical_alignment="center")
                        with btn_col1:
                            apply_btn = st.button(
                                "⚡ Apply Selected P&L Corrections & Rebuild (1-Click)",
                                key=f"{key_prefix}btn_apply_pl_corrections_{user_id}",
                                type="primary",
                                help="Applies checked adjustments to your tradebook and recalculates FIFO P&L instantly."
                            )

                        if apply_btn:
                            corrections_payload = []
                            eq_meta_by_sym = {item["symbol"]: item for item in corr_items}
                            for idx, row in edited_corr.iterrows():
                                if not row.get("apply"):
                                    continue
                                act_choice = str(row.get("action", ""))
                                sym_val = str(row.get("symbol", "")).strip().upper()
                                orig_meta = eq_meta_by_sym.get(sym_val, corr_items[idx] if idx < len(corr_items) else {})

                                act_code = "IGNORE"
                                if "Sync Buy Cost" in act_choice:
                                    act_code = "SYNC_BUY_PRICE"
                                elif "Create Missing" in act_choice:
                                    act_code = "CREATE_MISSING_TRADE"
                                elif "Remove Synthetic" in act_choice:
                                    act_code = "REMOVE_SYNTHETIC_EQ_TRADE"
                                elif "Keep As Is" in act_choice or "Skip" in act_choice:
                                    act_code = "IGNORE"

                                def _clean_num(v, default=0.0):
                                    try:
                                        import math
                                        val = float(v)
                                        return default if (math.isnan(val) or math.isinf(val)) else val
                                    except Exception:
                                        return default

                                if act_code != "IGNORE":
                                    corrections_payload.append({
                                        "action": act_code,
                                        "symbol": sym_val,
                                        "target_price": _clean_num(row.get("target_price", 0.0)),
                                        "quantity": _clean_num(orig_meta.get("broker_qty", 0.0)),
                                        "project_qty": _clean_num(orig_meta.get("p_qty", 0.0)),
                                        "buy_val": _clean_num(orig_meta.get("b_buy", 0.0)),
                                        "sell_val": _clean_num(orig_meta.get("b_sell", 0.0)),
                                        "project_buy_val": _clean_num(orig_meta.get("p_buy", 0.0)),
                                        "project_sell_val": _clean_num(orig_meta.get("p_sell", 0.0)),
                                        "diff": _clean_num(orig_meta.get("diff", 0.0)),
                                        "isin": str(orig_meta.get("isin", "") or ""),
                                        "holding_term": str(orig_meta.get("holding_term", "") or ""),
                                        "trade_date": str(row.get("trade_date") or orig_meta.get("trade_date") or data.get("from_date") or "2025-04-01").strip(),
                                        "from_date": str(orig_meta.get("from_date") or data.get("from_date") or "").strip(),
                                        "to_date": str(orig_meta.get("to_date") or data.get("to_date") or "").strip(),
                                    })

                            if not corrections_payload:
                                st.info("No actionable corrections selected. Check at least one stock to apply.")
                            else:
                                with st.spinner("⚡ Applying corrections and rebuilding FIFO P&L..."):
                                    try:
                                        res_corr = apply_pl_corrections(
                                            user_id=user_id,
                                            broker=sel_broker,
                                            corrections=corrections_payload
                                        )
                                        if res_corr.get("status") in ("success", "partial"):
                                            st.session_state[f"recon_flash_success_{user_id}"] = res_corr.get("message", "Corrections applied successfully!")
                                            st.session_state[f"recon_flash_actions_{user_id}"] = res_corr.get("actions_taken", [])
                                            st.session_state[f"recon_just_applied_{user_id}"] = {c["symbol"] for c in corrections_payload}
                                            st.session_state.pop(cache_key, None)
                                            st.session_state[f"last_recon_file_{user_id}"] = None
                                            st.rerun()
                                        else:
                                            st.session_state[f"recon_flash_error_{user_id}"] = f"Failed to apply corrections: {res_corr.get('message')}"
                                            st.rerun()
                                    except Exception as err:
                                        st.session_state[f"recon_flash_error_{user_id}"] = f"Error applying corrections: {err}"
                                        st.rerun()

    # ── Tab 2: F&O Contracts Audit ────────────────────────────────────────────
    with t_fno:
        if not fno_comp:
            st.info("No F&O contracts reported in this period.")
        else:
            fno_filter_mode = st.radio(
                "Filter F&O Contracts",
                ["Show All", "Discrepancies Only", "Matched Only"],
                horizontal=True,
                key=f"{key_prefix}pl_recon_fno_filter_{user_id}"
            )
            df_fno = pd.DataFrame(fno_comp)
            if fno_filter_mode == "Discrepancies Only":
                df_fno = df_fno[df_fno["status"] != "MATCHED"]
            elif fno_filter_mode == "Matched Only":
                df_fno = df_fno[df_fno["status"] == "MATCHED"]

            if df_fno.empty:
                st.info(f"No F&O contracts matching filter '{fno_filter_mode}'.")
            else:
                disp_fno = df_fno[["underlying", "contract", "broker_qty", "broker_pnl", "project_pnl", "difference", "status"]].copy()
                disp_fno.columns = ["Underlying", "Contract Name", "Qty", "Broker P&L", "Project P&L", "Difference", "Status"]

                for qcol in ["Qty"]:
                    disp_fno[qcol] = disp_fno[qcol].apply(lambda v: f"{int(float(v)):,}" if pd.notna(v) and float(v).is_integer() else f"{float(v):,.2f}")
                for ccol in ["Broker P&L", "Project P&L", "Difference"]:
                    disp_fno[ccol] = disp_fno[ccol].apply(lambda v: f"₹{float(v):,.2f}" if pd.notna(v) else "—")

                try:
                    styled_fno = disp_fno.style                         .map(_color_diff, subset=["Difference"])                         .map(_color_status, subset=["Status"])
                except AttributeError:
                    styled_fno = disp_fno.style                         .applymap(_color_diff, subset=["Difference"])                         .applymap(_color_status, subset=["Status"])

                st.dataframe(styled_fno, use_container_width=True, hide_index=True)

                # ── 1-Click F&O P&L Auto-Align & Corrections ──────────────────
                fno_discrepancies = [r for r in fno_comp if r.get("status") != "MATCHED"]
                if fno_discrepancies:
                    st.markdown("<br>", unsafe_allow_html=True)
                    with st.expander(
                        f"⚡ 1-Click F&O P&L Auto-Align & Corrections ({len(fno_discrepancies)} actionable contracts)",
                        expanded=True
                    ):
                        st.markdown(
                            "**Quick-Align F&O Tradebook with Broker P&L:** "
                            "The system can auto-create missing F&O transaction entries directly from your broker statement, "
                            "rebuilding your FIFO F&O P&L so variance becomes ₹0.00. "
                            "Review proposed adjustments below and click **'Apply Selected F&O Corrections'**."
                        )

                        fno_corr_items = []
                        for idx, item in enumerate(fno_discrepancies):
                            c_name = str(item.get("contract", "")).strip()
                            c_und = str(item.get("underlying", "")).strip()
                            status = str(item.get("status", "")).strip()
                            b_qty = float(item.get("broker_qty", 0.0) or 0.0)
                            b_buy = float(item.get("broker_buy_val", 0.0) or 0.0)
                            b_sell = float(item.get("broker_sell_val", 0.0) or 0.0)
                            b_pnl = float(item.get("broker_pnl", 0.0) or 0.0)
                            diff = float(item.get("difference", 0.0) or 0.0)

                            if status == "EXTRA_IN_BROKER":
                                def_act = "Auto-Create Missing F&O Trade"
                                def_app = True
                                issue_desc = f"Traded at broker but missing in project (P&L: ₹{b_pnl:,.2f})"
                            elif status == "DISCREPANCY":
                                def_act = "Calibrate Existing F&O Trade Price"
                                def_app = True
                                per_sh = (diff / b_qty) if b_qty > 0 else 0.0
                                issue_desc = f"P&L variance of ₹{diff:,.2f} ({per_sh:+,.2f}/sh - Corporate Action/Price Diff)"
                            else:
                                def_act = "Keep As Is (Other Broker / Trade)"
                                def_app = False
                                issue_desc = "Recorded in tradebook but not in this statement"

                            fno_corr_items.append({
                                "idx": idx,
                                "apply": def_app,
                                "symbol": c_name,
                                "underlying": c_und,
                                "issue": issue_desc,
                                "action": def_act,
                                "broker_qty": b_qty,
                                "broker_buy_val": b_buy,
                                "broker_sell_val": b_sell,
                                "broker_pnl": b_pnl,
                                "diff": diff,
                                "expiry": item.get("expiry", ""),
                                "instrument_type": item.get("instrument_type", ""),
                                "strike": item.get("strike", 0.0),
                                "from_date": str(data.get("from_date") or "").strip(),
                                "to_date": str(data.get("to_date") or "").strip(),
                            })

                        df_fno_corr = pd.DataFrame(fno_corr_items)
                        fno_col_cfg = {
                            "apply": st.column_config.CheckboxColumn("Apply?", default=True),
                            "symbol": st.column_config.TextColumn("Contract Name", disabled=True),
                            "underlying": st.column_config.TextColumn("Underlying", disabled=True),
                            "issue": st.column_config.TextColumn("Issue Detected", disabled=True),
                            "action": st.column_config.SelectboxColumn(
                                "Action",
                                options=[
                                    "Auto-Create Missing F&O Trade",
                                    "Calibrate Existing F&O Trade Price",
                                    "Remove Duplicate Auto-Align Trade",
                                    "Keep As Is (Other Broker / Trade)",
                                    "Skip / Ignore",
                                ],
                                required=True,
                            ),
                            "broker_qty": st.column_config.NumberColumn("Quantity", format="%g", disabled=True),
                            "broker_pnl": st.column_config.NumberColumn("Broker P&L (₹)", format="₹%.2f", disabled=True),
                            "diff": st.column_config.NumberColumn("Variance (₹)", format="₹%.2f", disabled=True),
                        }
                        disp_fno_corr_df = df_fno_corr[["apply", "symbol", "underlying", "issue", "action", "broker_qty", "broker_pnl", "diff"]].copy()
                        edited_fno_corr = st.data_editor(
                            disp_fno_corr_df,
                            key=f"{key_prefix}pl_fno_corrections_editor_{user_id}",
                            use_container_width=True,
                            hide_index=True,
                            column_config=fno_col_cfg,
                        )

                        btn_fno1, _ = st.columns([1, 2], vertical_alignment="center")
                        with btn_fno1:
                            fno_apply_btn = st.button(
                                "⚡ Apply Selected F&O Corrections & Rebuild (1-Click)",
                                key=f"{key_prefix}btn_apply_fno_corrections_{user_id}",
                                type="primary",
                                help="Applies checked adjustments to your tradebook and recalculates FIFO F&O P&L instantly."
                            )

                        if fno_apply_btn:
                            corrections_payload = []
                            fno_meta_by_sym = {str(item["symbol"]).strip(): item for item in fno_corr_items}
                            for idx, row in edited_fno_corr.iterrows():
                                if not row.get("apply"):
                                    continue
                                act_choice = str(row.get("action", ""))
                                sym_name = str(row.get("symbol", "")).strip()
                                orig_meta = fno_meta_by_sym.get(sym_name, fno_corr_items[idx] if idx < len(fno_corr_items) else {})
                                act_code = "IGNORE"
                                if "Calibrate" in act_choice:
                                    act_code = "CALIBRATE_FNO_TRADE"
                                elif "Create Missing" in act_choice:
                                    act_code = "CREATE_MISSING_FNO_TRADE"
                                elif "Remove Duplicate" in act_choice:
                                    act_code = "REMOVE_SYNTHETIC_FNO_TRADE"
                                elif "Keep As Is" in act_choice or "Skip" in act_choice:
                                    act_code = "IGNORE"

                                if act_code != "IGNORE":
                                    corrections_payload.append({
                                        "action": act_code,
                                        "symbol": orig_meta["symbol"],
                                        "underlying": orig_meta["underlying"],
                                        "broker_qty": orig_meta["broker_qty"],
                                        "broker_buy_val": orig_meta["broker_buy_val"],
                                        "broker_sell_val": orig_meta["broker_sell_val"],
                                        "broker_pnl": orig_meta["broker_pnl"],
                                        "diff": orig_meta["diff"],
                                        "expiry": orig_meta["expiry"],
                                        "instrument_type": orig_meta["instrument_type"],
                                        "strike": orig_meta["strike"],
                                        "from_date": orig_meta["from_date"],
                                        "to_date": orig_meta["to_date"],
                                    })

                            if not corrections_payload:
                                st.info("No actionable F&O corrections selected. Check at least one contract to apply.")
                            else:
                                with st.spinner("⚡ Applying F&O corrections and rebuilding FIFO P&L..."):
                                    try:
                                        res_corr = apply_pl_corrections(
                                            user_id=user_id,
                                            broker=sel_broker,
                                            corrections=corrections_payload
                                        )
                                        if res_corr.get("status") in ("success", "partial"):
                                            st.session_state[f"recon_flash_success_{user_id}"] = res_corr.get("message", "F&O corrections applied successfully!")
                                            st.session_state[f"recon_flash_actions_{user_id}"] = res_corr.get("actions_taken", [])
                                            st.session_state.pop(cache_key, None)
                                            st.session_state[f"last_recon_file_{user_id}"] = None
                                            st.rerun()
                                        else:
                                            st.session_state[f"recon_flash_error_{user_id}"] = f"Failed to apply F&O corrections: {res_corr.get('message')}"
                                            st.rerun()
                                    except Exception as err:
                                        st.session_state[f"recon_flash_error_{user_id}"] = f"Error applying F&O corrections: {err}"
                                        st.rerun()

    # ── Tab 3: Ledger Charges & Taxes Breakdown ───────────────────────────────
    with t_charges:
        st.markdown("#### 💸 Financial Ledger Charges Incurred in Statement Period")
        st.caption("Charges debited directly by the broker and depository, sourced from your financial ledger:")

        c_dp = summary.get("dp_charges", 0.0)
        c_brok = summary.get("brokerage_charges", 0.0)
        c_int = summary.get("interest_charges", 0.0)
        c_oth = summary.get("other_charges", 0.0)
        c_tot = summary.get("total_ledger_charges", 0.0)

        lc1, lc2, lc3, lc4, lc5 = st.columns(5)
        lc1.metric("DP Charges", fmt_inr(c_dp))
        lc2.metric("Brokerage & Fees", fmt_inr(c_brok))
        lc3.metric("Interest Charges", fmt_inr(c_int))
        lc4.metric("Statutory / Taxes", fmt_inr(c_oth), help="STT, GST, Stamp Duty, Exchange Turnover, SEBI Charges")
        lc5.metric("Total Charges", fmt_inr(c_tot))

        charges_table = pd.DataFrame([
            {"Charge Category": "DP / Demat Charges", "Amount (₹)": f"₹{c_dp:,.2f}", "Description": "Depository charges debited on equity delivery sales"},
            {"Charge Category": "Brokerage & Platform Fees", "Amount (₹)": f"₹{c_brok:,.2f}", "Description": "Commission per order or flat fees"},
            {"Charge Category": "Interest Charges (MTF / Delayed)", "Amount (₹)": f"₹{c_int:,.2f}", "Description": "Interest on margin funded positions or debit balances"},
            {"Charge Category": "Statutory Taxes & Other Fees", "Amount (₹)": f"₹{c_oth:,.2f}", "Description": "STT, Exchange Turnover Fees, Stamp Duty, SEBI Fees, and GST"},
            {"Charge Category": "Total Charges Deducted", "Amount (₹)": f"₹{c_tot:,.2f}", "Description": "Total non-trading overhead debited from ledger balance"},
        ])
        st.dataframe(charges_table, use_container_width=True, hide_index=True)

        # Raw Daily Ledger Settlement Bills Drilldown Table
        raw_entries = data.get("raw_ledger_entries", [])
        if raw_entries:
            st.markdown("<br>", unsafe_allow_html=True)
            with st.expander(f"📑 View Raw Daily Ledger Bills & Transactions ({len(raw_entries)} entries)", expanded=False):
                st.caption(
                    "Raw entries debited/credited by the broker in your financial ledger statement for this date period. "
                    "💡 **Note on Settlement #:** Values like `2026015` represent the official Exchange Clearing Cycle ID (Year 2026, Cycle #15) from NSE/BSE used to cross-reference with broker contract notes."
                )
                df_raw_l = pd.DataFrame(raw_entries)
                disp_l = df_raw_l[["date", "particular", "category", "voucher_type", "debit", "credit", "balance", "settlement_no"]].copy()
                disp_l.columns = ["Date", "Particulars / Bill Description", "Category", "Voucher Type", "Debit (₹)", "Credit (₹)", "Running Balance (₹)", "Settlement #"]
                for c in ["Debit (₹)", "Credit (₹)", "Running Balance (₹)"]:
                    disp_l[c] = disp_l[c].apply(lambda v: f"₹{float(v):,.2f}" if pd.notna(v) and v is not None else "—")
                st.dataframe(disp_l, use_container_width=True, hide_index=True)
        else:
            st.info("No raw financial ledger entries found for this statement period.")

    # ── Tab 4: Scrip Mapping & Verification (like Dividend Check) ─────────────
    with t_mapping:
        st.markdown("#### 🔍 Broker Scrip ⟷ System Stock Resolutions & Overrides")
        st.caption(
            "Every distinct scrip and contract from the broker statement, how it was matched, and confidence. "
            "Unresolved or mistakenly matched scrips can be verified, overridden, or ignored. "
            "Click **'Save Overrides & Recalculate'** to update."
        )

        has_eq_map = bool(mapping_list)
        has_fno_map = bool(fno_mapping_list)

        if not has_eq_map and not has_fno_map:
            st.info("No scrips or contracts parsed to map.")
        else:
            if has_fno_map and has_eq_map:
                map_tab_fno, map_tab_eq = st.tabs([
                    f"⚡ F&O Contracts Mapping ({len(fno_mapping_list)})",
                    f"📊 Equity Scrips Mapping ({len(mapping_list)})",
                ])
            elif has_fno_map:
                map_tab_fno = st.container()
                map_tab_eq = None
            else:
                map_tab_eq = st.container()
                map_tab_fno = None

            if map_tab_fno is not None:
                with map_tab_fno:
                    st.markdown("##### ⚡ F&O Contract Verification & Resolutions")
                    df_fno_m = pd.DataFrame(fno_mapping_list)
                    disp_fm = df_fno_m[["broker_contract", "underlying", "expiry", "instrument_type", "strike", "broker_qty", "broker_pnl", "project_pnl", "status", "confidence"]].copy()
                    disp_fm.columns = ["Broker Contract", "Underlying", "Expiry", "Type", "Strike", "Qty", "Broker P&L", "Project P&L", "Status", "Confidence"]
                    for ccol in ["Broker P&L", "Project P&L"]:
                        disp_fm[ccol] = disp_fm[ccol].apply(lambda v: f"₹{float(v):,.2f}" if pd.notna(v) else "—")
                    try:
                        styled_fm = disp_fm.style.map(_color_status, subset=["Status"])
                    except AttributeError:
                        styled_fm = disp_fm.style.applymap(_color_status, subset=["Status"])
                    st.dataframe(styled_fm, use_container_width=True, hide_index=True)

            if map_tab_eq is not None:
                with map_tab_eq:
                    mdf = pd.DataFrame(mapping_list)

                    # Gather clean master stock tickers for dropdown (strictly exclude broker scrip names & ISIN codes)
                    broker_scrips_set = set(str(r.get("broker_scrip", "")).strip().upper() for r in mapping_list)
                    master_stocks = data.get("master_stock_list", [])

                    # Fallback if master_stock_list is empty: use resolved symbols only, NEVER raw broker scrips!
                    if not master_stocks:
                        master_stocks = sorted(list(set(
                            str(r.get("resolved_symbol", "")).strip().upper() for r in mapping_list if r.get("resolved_symbol")
                        )))

                    import re
                    clean_dropdown_options = [
                        s for s in master_stocks
                        if s
                        and not re.match(r"^IN[A-Z0-9]{10}$", s)
                        and not s.startswith("<")
                    ]
                    for key_sym in ["INFY", "INFOSYS", "HCLTECH", "TCS", "WIPRO", "RELIANCE", "BAJAJ-AUTO", "BAJAJHFL", "DIVISLAB"]:
                        if key_sym not in clean_dropdown_options:
                            clean_dropdown_options.append(key_sym)
                    clean_dropdown_options = sorted(list(set(clean_dropdown_options)))

                    override_options = ["", "<Unmap>", "<Ignore>"] + clean_dropdown_options

                    unres_count = len(mdf[mdf["is_unresolved"] == True])
                    if unres_count > 0:
                        st.warning(f"⚠️ **{unres_count} unmapped broker scrip(s) detected.** Please select the matching stock under 'Override To' and click Save.")

                    def _clean_override_val(val, resolved):
                        v = str(val or "").strip().upper()
                        res = str(resolved or "").strip().upper()
                        if v and v in override_options:
                            return v
                        if res and res in override_options:
                            return res
                        return ""

                    editable_mdf = mdf.copy()
                    editable_mdf["Override To"] = editable_mdf.apply(
                        lambda r: _clean_override_val(
                            st.session_state[map_state_key].get(r["broker_scrip"]),
                            r.get("resolved_symbol")
                        ),
                        axis=1
                    )

                    col_config = {
                        "broker_scrip": st.column_config.TextColumn("Broker Scrip Name", disabled=True),
                        "broker_isin": st.column_config.TextColumn("Broker ISIN", disabled=True),
                        "resolved_symbol": st.column_config.TextColumn("System Matched Stock", disabled=True),
                        "resolution_type": st.column_config.TextColumn("Match Method", disabled=True),
                        "confidence": st.column_config.TextColumn("Confidence", disabled=True),
                        "is_unresolved": st.column_config.CheckboxColumn("Unresolved", disabled=True),
                        "Override To": st.column_config.SelectboxColumn("Override To", options=override_options, required=False),
                    }

                    edited_mdf = st.data_editor(
                        editable_mdf,
                        hide_index=True,
                        key=f"{key_prefix}recon_mapping_editor_{user_id}",
                        use_container_width=True,
                        column_config=col_config
                    )

                    col_save1, col_save2 = st.columns([1, 2], vertical_alignment="center")
                    with col_save1:
                        btn_save = st.button("💾 Save Overrides & Recalculate", key=f"{key_prefix}save_recon_overrides_{user_id}", type="primary")
                    with col_save2:
                        apply_globally = st.checkbox(
                            "🌐 Apply Server-Wide (Remember for all users & future accounts)",
                            value=True,
                            key=f"{key_prefix}recon_apply_globally_{user_id}",
                            help="Saves mappings globally into the server's master normalisation table so that they persist permanently even if this user is deleted and recreated."
                        )

                    if btn_save:
                        new_overrides = st.session_state[map_state_key].copy()
                        changed = 0
                        for _, row in edited_mdf.iterrows():
                            b_scrip = str(row.get("broker_scrip", "")).strip().upper()
                            ov = str(row.get("Override To", "") or "").strip().upper()
                            cur = str(row.get("resolved_symbol", "") or "").strip().upper()
                            if ov and (ov != cur or ov != new_overrides.get(b_scrip)):
                                new_overrides[b_scrip] = ov
                                changed += 1

                        if changed == 0:
                            st.info("No override changes detected. Select a different stock under 'Override To' first.")
                        else:
                            st.session_state[map_state_key] = new_overrides
                            try:
                                save_recon_symbol_mappings(
                                    user_id=user_id,
                                    broker=sel_broker,
                                    mappings=new_overrides,
                                    apply_globally=apply_globally
                                )
                                scope_str = "server-wide permanently for all users" if apply_globally else "for this user"
                                st.success(f"Saved {changed} mapping override(s) {scope_str}!")

                                # Immediately re-run reconciliation with new overrides
                                if pl_file is not None:
                                    with st.spinner("Recalculating reconciliation with updated mappings..."):
                                        re_res = upload_and_reconcile_broker_pl(
                                            user_id=user_id,
                                            file_bytes=pl_file.getvalue(),
                                            filename=pl_file.name,
                                            broker=sel_broker,
                                            segment=sel_segment,
                                            manual_mappings=new_overrides
                                        )
                                        if re_res.get("status") == "success":
                                            st.session_state[cache_key] = re_res
                                            st.rerun()
                                        else:
                                            st.error(f"Recalculation error: {re_res.get('message')}")
                            except Exception as se:
                                st.error(f"Error saving mappings: {se}")


            # ── Interactive Column Guide Expander ─────────────────────────────────────
    st.divider()
    with st.expander("📖 3-Way Reconciliation Column & Metric Guide", expanded=False):
        st.markdown("""
### 📘 Column & Metric Field Guide

#### 1. Header Metrics & Mathematical Proof
* **Broker Total P&L**: Total realized gross trading profit/loss reported in the broker's official statement (Equity + F&O).
* **Project FIFO P&L**: Internal gross profit/loss calculated by the FIFO matching engine from your uploaded tradebook.
* **P&L Variance (Δ)**: Difference between Broker P&L and Project FIFO P&L (`Broker − Project`). An exact match is ₹0.00.
* **Total Ledger Charges**: Sum of non-trading operational costs debited in the broker ledger (DP charges, Brokerage, GST, STT, Stamp duty, Turnover fees).
* **True Net Cash Gain**: Real money pocketed into your account (`Broker Gross P&L − Total Ledger Charges`).
* **Total Exchange Settlements**: Net cash transferred to/from the exchange clearing corporation across all trade days.

#### 2. Equity Stock Audit Table (Tab 1)
* **Symbol**: The canonical stock ticker recognized in your system (e.g. `RELIANCE`, `TCS`).
* **Holding Term**:
  * `STCG`: Short-Term Capital Gains (shares held < 1 year).
  * `LTCG`: Long-Term Capital Gains (shares held ≥ 1 year).
  * `Intraday`: Bought and squared off on the same calendar day.
  * `Combined`: Aggregated row covering multiple tax categories.
* **Broker Qty / Project Qty**: Total shares sold as reported by the broker vs. recorded in your internal tradebook.
* **Broker Buy Val / Sell Val**: Total purchase cost vs. gross sale proceeds for the closed trades.
* **Broker P&L**: Gross realized profit/loss calculated by the broker.
* **Delivery P&L / Intraday P&L**: Breakdown of delivery trades vs. same-day intraday trades in internal engine.
* **Total System P&L**: Project FIFO gross P&L (`Delivery P&L + Intraday P&L`).
* **Difference**: Variance between Broker P&L and Project FIFO P&L for this specific stock.
* **Allocated Taxes**: Estimated proportion of total ledger charges and statutory taxes attributable to this stock based on turnover.
* **Status**:
  * `MATCHED`: Exact tradebook match with zero variance.
  * `MATCHED_WITH_TAX`: P&L matches after accounting for allocated clearing charges/taxes.
  * `MISSING_IN_TRADEBOOK`: The stock is recognized in your system, but no closed sell order was executed in the tradebook during this date period.
  * `UNMAPPED_SCRIP`: The broker abbreviation is unknown and requires mapping in Tab 4.
  * `DISCREPANCY`: Variance exists (often due to corporate action cost adjustments or tradebook omissions).

#### 3. Raw Daily Ledger Settlement Bills Table (Tab 3)
* **Date**: Posting date of the debit/credit entry in the broker's accounting ledger.
* **Particulars / Bill Description**: The narrative written on the bill (e.g., *'Net settlement for Equity with settlement number: 2026015'*).
* **Category**: Standardized classification (`Equity Settlement`, `F&O Settlement`, `DP Charges`, `Brokerage`, `Margin Block/Release`).
* **Voucher Type**: Accounting document type (`Delivery Voucher`, `Book Voucher`, `Journal Voucher`).
* **Debit (₹)**: Money deducted from your account (e.g. stock purchases, statutory charges, losses).
* **Credit (₹)**: Money added to your account (e.g. stock sales, deposit receipts, profits).
* **Running Balance (₹)**: Cumulative account cash balance with the broker after this entry was posted.
* **Settlement # (e.g. 2026015)**: The official Exchange Clearing Cycle ID issued by NSE/BSE Clearing Corporation.
  * `2026` = Year 2026.
  * `015` = 15th settlement cycle of the year.
  * Used to cross-verify the ledger bill against exchange contract notes and CA audit trails.

#### 4. Scrip Mapping & Verification (Tab 4)
* **Broker Scrip Name**: Raw text scrip description downloaded directly from the broker's file (e.g., `ALACRIHS`).
* **Broker ISIN**: 12-character International Securities Identification Number (e.g., `INE123A01019`).
* **System Matched Stock**: Target system stock ticker mapped to this broker scrip.
* **Match Method**: Tier used to resolve the stock (`ISIN_MATCH`, `SAVED_ALIAS`, `GLOBAL_ALIAS`, `EXACT_MATCH`, `NORMALIZED_MATCH`, `TOKEN_MATCH`).
* **Confidence**: Algorithmic match certainty (`100%`, `95%`, `85%`, etc.).
* **Unresolved**: Checkmark indicating whether the scrip needs user manual verification.
* **Override To**: Dropdown allowing you to manually map or re-route the broker scrip to any stock ticker in the master list.
""")