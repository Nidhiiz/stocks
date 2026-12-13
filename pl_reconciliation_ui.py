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
    from api_client import (
        upload_and_reconcile_broker_pl,
        save_recon_symbol_mappings,
        apply_pl_corrections,
        resolve_proven_recon_causes,
        undo_recon_batch,
        save_recon_acceptances,
    )
except ImportError:
    from frontend.ui_utils import fmt_inr
    from frontend.api_client import (
        upload_and_reconcile_broker_pl,
        save_recon_symbol_mappings,
        apply_pl_corrections,
        resolve_proven_recon_causes,
        undo_recon_batch,
        save_recon_acceptances,
    )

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
    if s == "ACCEPTED":
        return "color: #a5d6a7; font-weight: bold;"
    if "MATCHED" in s:
        return "color: #6fcf97; font-weight: bold;"
    elif "MISSING_IN_TRADEBOOK" in s:
        return "color: #ffb74d; font-weight: bold;"  # Amber / orange for missing closed trade in tradebook
    elif "DISCREPANCY" in s or "EXTRA" in s or "UNMAPPED" in s:
        return "color: #f48fb1; font-weight: bold;"
    return ""


_REASON_LABELS = {
    "Same-day lot order (reverses later)": "SAME_DAY_LOT_ORDER",
    "Broker pairs same-day trades first (reverses later)": "INTRADAY_FIRST_PAIRING",
    "Broker rate basis (charges / rounding)": "BROKER_RATE_BASIS",
    "Broker's own reports disagree": "BROKER_REPORTS_DISAGREE",
    "Other (write a note)": "OTHER",
}


def _render_accept_editor(rows, segment, user_id, sel_broker, data, key_prefix, cache_key):
    elig = [r for r in rows if r.get("accept_eligible")]
    if not elig:
        return
    label_by_code = {v: k for k, v in _REASON_LABELS.items()}
    with st.expander(f"✅ Accept explained differences — no data is changed ({len(elig)} eligible)", expanded=False):
        st.caption(
            "Only rows where quantities agree and no lot is missing are listed. Accepting records the reason; "
            "it does not add or change any trade. An acceptance lapses automatically if the figures change."
        )
        items = [{
            "accept": r.get("status") == "ACCEPTED",
            "row": r.get("symbol") if segment == "EQ" else r.get("contract"),
            "difference": float(r.get("difference") or 0),
            "next_step": r.get("next_step") or r.get("diagnosis", ""),
            "reason": label_by_code.get(r.get("accept_reason", ""), ""),
            "note": r.get("accept_note", ""),
            "_key": r.get("row_key", ""),
        } for r in elig]
        edited = st.data_editor(
            pd.DataFrame(items)[["accept", "row", "difference", "next_step", "reason", "note"]],
            key=f"{key_prefix}accept_editor_{segment}_{user_id}",
            hide_index=True, use_container_width=True,
            column_config={
                "accept": st.column_config.CheckboxColumn("Accept?", default=False),
                "row": st.column_config.TextColumn("Row", disabled=True),
                "difference": st.column_config.NumberColumn("Difference (₹)", format="%.2f", disabled=True),
                "next_step": st.column_config.TextColumn("Why / next step", disabled=True),
                "reason": st.column_config.SelectboxColumn("Reason", options=[""] + list(_REASON_LABELS.keys())),
                "note": st.column_config.TextColumn("Note"),
            },
        )
        if st.button("💾 Save Acceptances", key=f"{key_prefix}btn_accept_{segment}_{user_id}"):
            payload = []
            for i, row in edited.iterrows():
                was, now = items[i]["accept"], bool(row.get("accept"))
                if not was and not now:
                    continue
                payload.append({
                    "segment": segment, "row_key": items[i]["_key"], "accept": now,
                    "difference": items[i]["difference"],
                    "reason_code": _REASON_LABELS.get(str(row.get("reason") or ""), ""),
                    "note": str(row.get("note") or ""),
                })
            if not payload:
                st.info("Nothing ticked or unticked.")
                return
            res = save_recon_acceptances(
                user_id, sel_broker, str(data.get("from_date") or ""),
                str(data.get("to_date") or ""), payload,
            )
            if res.get("status") == "success":
                st.session_state[f"recon_flash_success_{user_id}"] = res.get("message", "Saved.")
                st.session_state.pop(cache_key, None)
                st.session_state[f"last_recon_file_{user_id}"] = None
            else:
                st.session_state[f"recon_flash_error_{user_id}"] = (
                    res.get("message", "Failed.") + "\n\n" + "\n".join(f"• {e}" for e in res.get("errors", []))
                )
            st.rerun()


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

    with st.expander("📅 Statement period — set only if the report header is read wrongly", expanded=False):
        pc1, pc2 = st.columns(2)
        ovr_from = pc1.text_input("From (YYYY-MM-DD or DD.MM.YYYY)", value="", placeholder="auto", key=f"{key_prefix}pl_recon_ovr_from_{user_id}")
        ovr_to = pc2.text_input("To (YYYY-MM-DD or DD.MM.YYYY)", value="", placeholder="auto", key=f"{key_prefix}pl_recon_ovr_to_{user_id}")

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

    file_signature = (f"{pl_file.name}_{sel_broker}_{sel_segment}_{ovr_from.strip()}_{ovr_to.strip()}" if pl_file is not None else "")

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
                    period_from=ovr_from.strip(),
                    period_to=ovr_to.strip(),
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

    m3.metric(
        "P&L Variance (Δ)",
        fmt_inr(variance),
        delta="Match" if abs(variance) <= 2.0 else f"{variance:+,.2f}",
        delta_color="normal" if abs(variance) <= 2.0 else "inverse",
        help="Broker P&L (charges added back where the broker deducts them) minus Project FIFO P&L",
    )
    m3.caption(f"Eq Δ: **`{fmt_inr(v_eq)}`**  |  F&O Δ: **`{fmt_inr(v_fno)}`**")
    m3.caption(
        f"Unexplained: **`{fmt_inr(summary.get('unexplained_variance', variance))}`** | "
        f"Accepted: `{fmt_inr(summary.get('accepted_amount', 0.0))}` ({summary.get('accepted_rows', 0)} rows)"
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
    if abs(summary.get("unexplained_variance", variance)) <= 2.0 and summary.get("discrepancy_stocks_count", 0) == 0:
        st.success("✅ **Exact match.** Broker P&L equals Project FIFO P&L for every scrip and contract.")
    else:
        st.warning(
            f"⚖️ **Variance found** in **{summary.get('discrepancy_stocks_count', 0)}** row(s). "
            f"Read the Audit Notes column: the usual causes are missing opening lots, missing trades, "
            f"corporate actions, or scrip mapping."
        )
    _added_back = summary.get("broker_charges_added_back", 0.0)
    if _added_back:
        st.caption(
            f"ℹ️ This broker deducts charges inside its P&L. ₹{_added_back:,.2f} has been added back, "
            f"so both sides are compared before charges."
        )
    if data.get("period_overridden"):
        st.caption(
            f"📅 Period set manually: **{data.get('from_date')} to {data.get('to_date')}** "
            f"(header was read as {data.get('parsed_period')})."
        )
    ev = data.get("evidence_summary") or {}
    if ev.get("total"):
        st.caption(
            f"🧾 Broker evidence saved from this file: **{ev.get('lots', 0)}** lot rows "
            f"(**{ev.get('starred', 0)}** marked * — not from the tradebook), "
            f"**{ev.get('opening', 0)}** opening-position lots, **{ev.get('scrip', 0)}** scrip/contract totals."
        )
    prev = data.get("evidence_preview") or []
    if prev:
        with st.expander(f"📋 Lots not from the tradebook (*) and opening positions ({len(prev)})", expanded=False):
            st.dataframe(pd.DataFrame(prev), use_container_width=True, hide_index=True)

    # ── Step 3: 1-Click Proven-Cause Resolver & Batch Undo ───────────────────
    ps = data.get("proven_summary") or {}
    active_bid = str(data.get("active_batch_id") or "").strip()
    n_tot = int(ps.get("total_discrepancies") or 0)
    n_auto = int(ps.get("auto_resolvable_count") or 0)
    n_manual = int(ps.get("needs_review_count") or 0)

    if n_tot > 0 or active_bid:
        r_col1, r_col2, r_col3 = st.columns([3, 1.4, 1.1], vertical_alignment="center")
        with r_col1:
            if n_tot > 0:
                st.info(
                    f"⚡ **{n_tot} discrepancy row(s)** — **{n_auto}** resolvable automatically from broker evidence "
                    f"(`*` / opening lots / F&O adjustments), **{n_manual}** need older tradebooks or manual review."
                )
            elif active_bid:
                st.caption(f"Last applied batch: `{active_bid}`")
        with r_col2:
            if n_auto > 0 and st.button(
                f"⚡ Resolve All Proven ({n_auto})",
                key=f"{key_prefix}btn_resolve_proven_{user_id}",
                type="primary",
                use_container_width=True,
            ):
                with st.spinner("Resolving proven causes from broker evidence & rebuilding P&L..."):
                    try:
                        res_p = resolve_proven_recon_causes(
                            user_id=user_id,
                            broker=sel_broker,
                            file_hash=str(ev.get("file_hash") or ""),
                            from_date=str(data.get("from_date") or ""),
                            to_date=str(data.get("to_date") or ""),
                        )
                        if res_p.get("status") in ("success", "partial"):
                            st.session_state[f"recon_flash_success_{user_id}"] = res_p.get("message", "Resolved.")
                            st.session_state[f"recon_flash_actions_{user_id}"] = res_p.get("actions_taken", [])
                            st.session_state.pop(cache_key, None)
                            st.session_state[f"last_recon_file_{user_id}"] = None
                        else:
                            st.session_state[f"recon_flash_error_{user_id}"] = res_p.get("message", "Failed.")
                    except Exception as err:
                        st.session_state[f"recon_flash_error_{user_id}"] = f"Resolve failed: {err}"
                    st.rerun()
        with r_col3:
            if active_bid and st.button(
                "↩️ Undo Last Batch",
                key=f"{key_prefix}btn_undo_batch_{user_id}",
                use_container_width=True,
                help=f"Reverts reconciliation batch {active_bid}",
            ):
                with st.spinner(f"Undoing batch {active_bid} and rebuilding P&L..."):
                    try:
                        res_u = undo_recon_batch(user_id=user_id, batch_id=active_bid)
                        if res_u.get("status") == "success":
                            st.session_state[f"recon_flash_success_{user_id}"] = res_u.get("message", "Batch undone.")
                            st.session_state[f"recon_flash_actions_{user_id}"] = []
                            st.session_state.pop(cache_key, None)
                            st.session_state[f"last_recon_file_{user_id}"] = None
                        else:
                            st.session_state[f"recon_flash_error_{user_id}"] = res_u.get("message", "Undo failed.")
                    except Exception as err:
                        st.session_state[f"recon_flash_error_{user_id}"] = f"Undo failed: {err}"
                    st.rerun()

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
                df_eq = df_eq[~df_eq["status"].isin(["MATCHED", "MATCHED_WITH_TAX", "ACCEPTED"])]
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
                if "next_step" not in df_eq.columns:
                    df_eq["next_step"] = ""
                df_eq["next_step"] = df_eq["next_step"].fillna("")

                disp_df = df_eq[[
                    "symbol", "term", "broker_qty", "project_qty",
                    "broker_buy_val", "project_buy_val",
                    "broker_sell_val", "project_sell_val",
                    "broker_pnl", "delivery_pnl", "intraday_pnl", "project_pnl",
                    "difference", "allocated_tax", "net_variance", "status", "diagnosis", "next_step"
                ]].copy()

                disp_df.columns = [
                    "Symbol", "Holding Term", "Broker Qty", "Project Qty",
                    "Broker Buy Val", "System Buy Val",
                    "Broker Sell Val", "System Sell Val",
                    "Broker P&L", "Delivery P&L", "Intraday P&L", "Total System P&L",
                    "Difference", "Allocated Taxes", "Net Variance (After Tax)", "Status", "Audit Notes", "Next Step"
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
                _render_accept_editor(eq_comp, "EQ", user_id, sel_broker, data, key_prefix, cache_key)

                # ── Record missing events (replaces the old 1-Click Auto-Align) ───────
                discrepancies = [
                    r for r in eq_comp
                    if r.get("status") not in ("MATCHED", "MATCHED_WITH_TAX", "ACCEPTED")
                    and not r.get("accept_eligible")
                ]
                if discrepancies:
                    st.markdown("<br>", unsafe_allow_html=True)
                    with st.expander(f"📝 Record Missing Events ({len(discrepancies)} rows to review)", expanded=False):
                        st.markdown(
                            "Imported trades are **never edited** here. An action adds one dated event that you confirm: "
                            "an **opening lot** bought before your uploaded history, or a **sale missing** from the "
                            "tradebook (buyback, off-market sale). Enter the **real** dates from contract notes or the "
                            "broker's lot report (`YYYY-MM-DD` or `DD.MM.YYYY`). Every row starts unticked. "
                            "If any ticked row is invalid, nothing is saved."
                        )

                        ACT_KEEP = "Keep As Is"
                        ACT_LOT = "Add Opening Lot (BUY)"
                        ACT_SALE = "Add Missing Sale (SELL)"
                        ACT_BOTH = "Add Opening Lot + Sale"
                        ACT_RM = "Remove Synthetic Reconciliation Trade"
                        ACT_CODES = {
                            ACT_LOT: "ADD_OPENING_LOT",
                            ACT_SALE: "ADD_MISSING_SALE",
                            ACT_BOTH: "ADD_OPENING_LOT_AND_SALE",
                            ACT_RM: "REMOVE_SYNTHETIC_EQ_TRADE",
                        }

                        def _n(v):
                            try:
                                x = float(v)
                                return 0.0 if x != x else x
                            except (TypeError, ValueError):
                                return 0.0

                        def _t(v):
                            if v is None or (isinstance(v, float) and v != v):
                                return ""
                            return str(v).strip()

                        corr_items = []
                        for item in discrepancies:
                            status = str(item.get("status", ""))
                            b_qty, p_qty = _n(item.get("broker_qty")), _n(item.get("project_qty"))
                            b_buy, p_buy = _n(item.get("broker_buy_val")), _n(item.get("project_buy_val"))
                            b_sell, p_sell = _n(item.get("broker_sell_val")), _n(item.get("project_sell_val"))
                            uq = _n(item.get("unmatched_qty"))

                            action, qty, bp, sp = ACT_KEEP, 0.0, 0.0, 0.0
                            if uq > 0:
                                action, qty = ACT_LOT, uq
                                bp = round(max(0.0, b_buy - p_buy) / uq, 4)
                            elif status == "DISCREPANCY" and b_qty - p_qty > 0.01:
                                action, qty = ACT_SALE, round(b_qty - p_qty, 4)
                                sp = round(max(0.0, b_sell - p_sell) / qty, 4)
                                bp = round(max(0.0, b_buy - p_buy) / qty, 4)
                            elif status == "MISSING_IN_TRADEBOOK" and b_qty > 0:
                                action, qty = ACT_SALE, b_qty
                                sp, bp = round(b_sell / b_qty, 4), round(b_buy / b_qty, 4)
                            elif status == "EXTRA_IN_PROJECT" and item.get("has_synthetic"):
                                action = ACT_RM

                            sug_date = _t(item.get("suggested_buy_date"))
                            sug_price = item.get("suggested_buy_price")
                            corr_items.append({
                                "apply": False,
                                "symbol": str(item.get("symbol", "")).strip().upper(),
                                "issue": item.get("diagnosis") or status,
                                "action": action,
                                "quantity": qty,
                                "buy_price": float(sug_price) if (sug_price is not None and action == ACT_LOT) else bp,
                                "buy_date": sug_date if action == ACT_LOT else "",
                                "sell_price": sp,
                                "sell_date": "",
                                "diff": _n(item.get("difference")),
                                "_isin": str(item.get("broker_isin") or ""),
                                "_project_symbols": list(item.get("project_symbols") or []),
                            })

                        show_cols = ["apply", "symbol", "issue", "action", "quantity", "buy_price", "buy_date", "sell_price", "sell_date", "diff"]
                        edited_corr = st.data_editor(
                            pd.DataFrame(corr_items)[show_cols],
                            key=f"{key_prefix}pl_events_editor_{user_id}",
                            use_container_width=True,
                            hide_index=True,
                            column_config={
                                "apply": st.column_config.CheckboxColumn("Apply?", default=False),
                                "symbol": st.column_config.TextColumn("Symbol", disabled=True),
                                "issue": st.column_config.TextColumn("Issue Detected", disabled=True),
                                "action": st.column_config.SelectboxColumn(
                                    "Action", options=[ACT_KEEP, ACT_LOT, ACT_SALE, ACT_BOTH, ACT_RM], required=True
                                ),
                                "quantity": st.column_config.NumberColumn("Quantity", min_value=0.0, format="%g"),
                                "buy_price": st.column_config.NumberColumn("Buy Price (₹)", min_value=0.0, format="%.4f", help="Suggested from broker values — verify"),
                                "buy_date": st.column_config.TextColumn("Real Buy Date", help="Required for opening lots"),
                                "sell_price": st.column_config.NumberColumn("Sale Price (₹)", min_value=0.0, format="%.4f"),
                                "sell_date": st.column_config.TextColumn("Real Sale Date", help="Required for missing sales"),
                                "diff": st.column_config.NumberColumn("Variance (₹)", format="%.2f", disabled=True),
                            },
                        )

                        if st.button("💾 Save Selected Events & Rebuild", key=f"{key_prefix}btn_apply_pl_events_{user_id}", type="primary"):
                            payload = []
                            for i, row in edited_corr.iterrows():
                                if not bool(row.get("apply")):
                                    continue
                                code = ACT_CODES.get(str(row.get("action", "")))
                                if not code:
                                    continue
                                meta = corr_items[i]
                                payload.append({
                                    "action": code,
                                    "symbol": meta["symbol"],
                                    "isin": meta["_isin"],
                                    "project_symbols": meta["_project_symbols"],
                                    "quantity": _n(row.get("quantity")),
                                    "buy_price": _n(row.get("buy_price")),
                                    "buy_date": _t(row.get("buy_date")),
                                    "sell_price": _n(row.get("sell_price")),
                                    "sell_date": _t(row.get("sell_date")),
                                    "from_date": str(data.get("from_date") or ""),
                                    "to_date": str(data.get("to_date") or ""),
                                })

                            if not payload:
                                st.info("No rows ticked with an action other than 'Keep As Is'.")
                            else:
                                with st.spinner("Saving events and rebuilding FIFO P&L..."):
                                    try:
                                        res_corr = apply_pl_corrections(user_id=user_id, broker=sel_broker, corrections=payload)
                                        if res_corr.get("status") in ("success", "partial"):
                                            st.session_state[f"recon_flash_success_{user_id}"] = res_corr.get("message", "Saved.")
                                            st.session_state[f"recon_flash_actions_{user_id}"] = res_corr.get("actions_taken", [])
                                            st.session_state.pop(cache_key, None)
                                            st.session_state[f"last_recon_file_{user_id}"] = None
                                        else:
                                            st.session_state[f"recon_flash_error_{user_id}"] = (
                                                res_corr.get("message", "Failed.")
                                                + "\n\n"
                                                + "\n".join(f"• {e}" for e in res_corr.get("errors", []))
                                            )
                                    except Exception as err:
                                        st.session_state[f"recon_flash_error_{user_id}"] = f"Error saving events: {err}"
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
                df_fno = df_fno[~df_fno["status"].isin(["MATCHED", "ACCEPTED"])]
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
                _render_accept_editor(fno_comp, "FNO", user_id, sel_broker, data, key_prefix, cache_key)

                fno_discrepancies = [r for r in fno_comp if r.get("status") not in ("MATCHED", "ACCEPTED")]
                if fno_discrepancies:
                    st.markdown("<br>", unsafe_allow_html=True)
                    with st.expander(f"📝 F&O: Record Missing Expiry Legs ({len(fno_discrepancies)} rows to review)", expanded=False):
                        st.markdown(
                            "**Close at Expiry** adds the expiry/settlement leg for a contract that is still open in the "
                            "project, at the closing value in the broker statement, dated on the contract's expiry. "
                            "It is refused when the opening trade is missing, the contract is partly closed, or the "
                            "quantities or opening values differ — in those cases upload the missing tradebook. "
                            "Imported F&O prices are never changed. Every row starts unticked."
                        )

                        F_KEEP, F_CLOSE, F_RM = (
                            "Keep As Is",
                            "Close at Expiry (broker settlement)",
                            "Remove Reconciliation-Created F&O Rows",
                        )
                        F_CODES = {F_CLOSE: "CLOSE_AT_EXPIRY", F_RM: "REMOVE_SYNTHETIC_FNO_TRADE"}

                        fno_items = []
                        for item in fno_discrepancies:
                            fno_items.append({
                                "apply": False,
                                "symbol": str(item.get("contract", "")).strip(),
                                "underlying": str(item.get("underlying", "")).strip(),
                                "issue": item.get("diagnosis", ""),
                                "action": F_KEEP,
                                "broker_qty": float(item.get("broker_qty", 0.0) or 0.0),
                                "broker_pnl": float(item.get("broker_pnl", 0.0) or 0.0),
                                "diff": float(item.get("difference", 0.0) or 0.0),
                                "_buy": float(item.get("broker_buy_val", 0.0) or 0.0),
                                "_sell": float(item.get("broker_sell_val", 0.0) or 0.0),
                                "_expiry": str(item.get("expiry", "") or ""),
                                "_itype": str(item.get("instrument_type", "") or ""),
                                "_strike": float(item.get("strike", 0.0) or 0.0),
                            })

                        f_cols = ["apply", "symbol", "underlying", "issue", "action", "broker_qty", "broker_pnl", "diff"]
                        edited_fno = st.data_editor(
                            pd.DataFrame(fno_items)[f_cols],
                            key=f"{key_prefix}pl_fno_events_editor_{user_id}",
                            use_container_width=True,
                            hide_index=True,
                            column_config={
                                "apply": st.column_config.CheckboxColumn("Apply?", default=False),
                                "symbol": st.column_config.TextColumn("Contract", disabled=True),
                                "underlying": st.column_config.TextColumn("Underlying", disabled=True),
                                "issue": st.column_config.TextColumn("Issue Detected", disabled=True),
                                "action": st.column_config.SelectboxColumn("Action", options=[F_KEEP, F_CLOSE, F_RM], required=True),
                                "broker_qty": st.column_config.NumberColumn("Qty", format="%g", disabled=True),
                                "broker_pnl": st.column_config.NumberColumn("Broker P&L (₹)", format="%.2f", disabled=True),
                                "diff": st.column_config.NumberColumn("Variance (₹)", format="%.2f", disabled=True),
                            },
                        )

                        if st.button("💾 Save Selected F&O Events & Rebuild", key=f"{key_prefix}btn_apply_fno_events_{user_id}", type="primary"):
                            payload = []
                            for i, row in edited_fno.iterrows():
                                if not bool(row.get("apply")):
                                    continue
                                code = F_CODES.get(str(row.get("action", "")))
                                if not code:
                                    continue
                                m = fno_items[i]
                                payload.append({
                                    "action": code,
                                    "symbol": m["symbol"],
                                    "underlying": m["underlying"],
                                    "broker_qty": m["broker_qty"],
                                    "broker_buy_val": m["_buy"],
                                    "broker_sell_val": m["_sell"],
                                    "expiry": m["_expiry"],
                                    "instrument_type": m["_itype"],
                                    "strike": m["_strike"],
                                    "from_date": str(data.get("from_date") or ""),
                                    "to_date": str(data.get("to_date") or ""),
                                })

                            if not payload:
                                st.info("No rows ticked with an action other than 'Keep As Is'.")
                            else:
                                with st.spinner("Saving F&O events and rebuilding F&O P&L..."):
                                    try:
                                        res_corr = apply_pl_corrections(user_id=user_id, broker=sel_broker, corrections=payload)
                                        if res_corr.get("status") in ("success", "partial"):
                                            st.session_state[f"recon_flash_success_{user_id}"] = res_corr.get("message", "Saved.")
                                            st.session_state[f"recon_flash_actions_{user_id}"] = res_corr.get("actions_taken", [])
                                            st.session_state.pop(cache_key, None)
                                            st.session_state[f"last_recon_file_{user_id}"] = None
                                        else:
                                            st.session_state[f"recon_flash_error_{user_id}"] = (
                                                res_corr.get("message", "Failed.")
                                                + "\n\n"
                                                + "\n".join(f"• {e}" for e in res_corr.get("errors", []))
                                            )
                                    except Exception as err:
                                        st.session_state[f"recon_flash_error_{user_id}"] = f"Error saving F&O events: {err}"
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
                    for b_s in broker_scrips_set:
                        if b_s and not re.match(r"^IN[A-Z0-9]{10}$", b_s) and re.match(r"^[A-Z0-9&_-]{2,25}$", b_s):
                            clean_dropdown_options.append(b_s)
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
                            value=False,
                            key=f"{key_prefix}recon_apply_globally_{user_id}",
                            help="Saves mappings globally into the server's master normalisation table so that they persist permanently even if this user is deleted and recreated."
                        )

                    if btn_save:
                        new_overrides = st.session_state[map_state_key].copy()
                        changed_overrides = {}
                        broker_isins = {}
                        for _, row in edited_mdf.iterrows():
                            b_scrip = str(row.get("broker_scrip", "")).strip().upper()
                            b_isin = str(row.get("broker_isin", "") or "").strip().upper()
                            ov = str(row.get("Override To", "") or "").strip().upper()
                            cur = str(row.get("resolved_symbol", "") or "").strip().upper()
                            prev_ov = str(st.session_state[map_state_key].get(b_scrip, "") or "").strip().upper()
                            baseline = _clean_override_val(prev_ov, cur)
                            if ov != baseline:
                                if ov:
                                    new_overrides[b_scrip] = ov
                                    changed_overrides[b_scrip] = ov
                                    if b_isin:
                                        broker_isins[b_scrip] = b_isin
                                elif b_scrip in new_overrides:
                                    new_overrides.pop(b_scrip, None)

                        changed = len(changed_overrides)
                        if changed == 0 and new_overrides == st.session_state[map_state_key]:
                            st.info("No override changes detected. Select a different stock under 'Override To' first.")
                        else:
                            st.session_state[map_state_key] = new_overrides
                            try:
                                if changed_overrides:
                                    save_recon_symbol_mappings(
                                        user_id=user_id,
                                        broker=sel_broker,
                                        mappings=changed_overrides,
                                        apply_globally=apply_globally,
                                        broker_isins=broker_isins,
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
                                            manual_mappings=new_overrides,
                                            period_from=ovr_from.strip(),
                                            period_to=ovr_to.strip(),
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