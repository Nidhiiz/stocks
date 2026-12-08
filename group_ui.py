"""
group_ui.py
===========
UI module for Group Mode operations:
- Group creation, selection, deletion, and membership management in the sidebar.
- Group-level multi-user aggregated views across all 9 dashboard tabs.
"""
import threading as _th
from datetime import date
import streamlit as st
import pandas as pd
from ui_utils import _lazy, fmt_qty, fmt_inr
import api_client
from api_client import (
    create_group,
    list_groups,
    add_group_member,
    remove_group_member,
    get_group_members,
    delete_group,
    get_group_stock_master,
    get_merged_transactions,
    get_merged_pnl,
    get_merged_intraday,
    get_merged_fno_positions,
    get_merged_fno_pnl,
    get_merged_fno_transactions,
    run_harvest_multi,
    fetch_prices,
    list_users,
    stream_loss_recovery,
)
from ce_pe_ui import render_group_ce_pe_tab
from wishlist_ui import render_group_wishlist_tab
from tax_harvest_ui import render_harvest_ui
from be_graph_utils import extract_legs_from_op_df, build_be_figure
from ledger_ui import _color_balance, _fmt_bal, _color_pnl


def render_group_sidebar():
    """
    Renders the group controls in the sidebar:
    - Create Group expander
    - Group selection selectbox
    - Delete Group expander
    - Members list display
    - Manage Members expander (toggle user membership)

    Returns:
        (selected_group, selected_group_name)
    """
    selected_group = None
    selected_group_name = None

    st.sidebar.subheader("Groups")
    with st.sidebar.expander("➕ Create Group"):
        gname = st.text_input("Group Name")
        if st.button("Create Group"):
            if gname.strip():
                try:
                    create_group(gname.strip())
                    st.success(f"Group '{gname}' created")
                    st.rerun()
                except Exception as e:
                    st.error(str(e))

    groups = []
    try:
        groups = list_groups()
    except Exception:
        pass

    if groups:
        gnames = [g["name"] for g in groups]
        selected_group_name = st.sidebar.selectbox("Select group", gnames, help="Choose a group to view their portfolio data")
        selected_group = next((g for g in groups if g["name"] == selected_group_name), None)
        if selected_group:
            with st.sidebar.expander("🗑️ Delete Group"):
                st.warning("Type the group name to confirm deletion")
                del_grp_confirm = st.text_input("Confirm group name", key="del_grp_confirm")
                if st.button("Delete Group", type="primary", key="del_grp_btn"):
                    if del_grp_confirm == selected_group["name"]:
                        try:
                            delete_group(selected_group["id"])
                            st.sidebar.success("Group deleted")
                            st.rerun()
                        except Exception as e:
                            st.sidebar.error(str(e))
                    else:
                        st.sidebar.error("Group name does not match")
            st.session_state["selected_group_id"] = selected_group["id"]
            st.session_state["selected_group_name"] = selected_group["name"]
            members = []
            try:
                members = get_group_members(selected_group["id"])
            except Exception:
                pass
            if members:
                st.sidebar.write("**Members:**")
                for m in members:
                    st.sidebar.write(f"- {m['username']} ({m['broker']})")
            with st.sidebar.expander("Manage Members"):
                all_users = list_users()
                for u in all_users:
                    cols = st.columns([1, 2, 1])
                    is_in = any(m["id"] == u["id"] for m in members)
                    if cols[1].button(f"{'✅' if is_in else '➕'} {u['username']}", key=f"tog_{u['id']}"):
                        if is_in:
                            remove_group_member(selected_group["id"], u["id"])
                        else:
                            add_group_member(selected_group["id"], u["id"])

                        # Clear all group caches
                        for key in list(st.session_state.keys()):
                            if key.startswith("grp_"):
                                st.session_state[key] = None

                        st.rerun()
    else:
        st.sidebar.info("No groups yet.")

    return selected_group, selected_group_name


def render_group_monthly_pnl_matrix(members: list[dict], pnl_data: list[dict], fno_pnl_data: list[dict]):
    """
    Renders a Monthly P&L Matrix Table:
      - Rows: Months (e.g. Apr 2025, May 2025...) sorted chronologically
      - Columns: Group Member Names (GOLDIHUF, SARJU...) + Total Group P&L
      - Cells: Monthly Realized Net P&L for that member
      - Summary Row: Total (All Months)
    """
    with st.expander("📅 Monthly Group P&L Matrix (Members × Months)", expanded=True):
        st.caption(
            "Consolidated monthly breakdown of realized profits and losses across all accounts in this group. "
            "Rows represent months in chronological order; columns represent individual members."
        )

        # 1. Collect all records from Equity and F&O P&L
        records = []
        if pnl_data:
            for r in pnl_data:
                s_date = str(r.get("sell_date") or r.get("date") or r.get("buy_date") or "").strip()
                uname = str(r.get("user_name") or "").strip()
                val = float(r.get("net_pnl") if r.get("net_pnl") is not None else (r.get("gross_pnl") or 0.0))
                if s_date and uname and s_date.lower() != "none":
                    records.append({"user_name": uname, "date": s_date, "pnl": val, "segment": "Equity"})

        if fno_pnl_data:
            for r in fno_pnl_data:
                s_date = str(r.get("sell_date") or r.get("buy_date") or r.get("date") or "").strip()
                uname = str(r.get("user_name") or "").strip()
                val = float(r.get("gross_pnl") or 0.0)
                if s_date and uname and s_date.lower() != "none":
                    records.append({"user_name": uname, "date": s_date, "pnl": val, "segment": "F&O"})

        if not records:
            st.info("No realized P&L data available to generate monthly matrix.")
            return

        raw_df = pd.DataFrame(records)
        raw_df["dt"] = pd.to_datetime(raw_df["date"], errors="coerce")
        raw_df = raw_df.dropna(subset=["dt"])

        if raw_df.empty:
            st.info("No valid dated transactions found.")
            return

        # 2. Compute Financial Year (FY) for every transaction date
        # FY start year: if month >= 4 (April), start_yr = year; else start_yr = year - 1
        def _get_fy_info(dt):
            y = int(dt.year)
            m = int(dt.month)
            start_yr = y if m >= 4 else y - 1
            label = f"FY {str(start_yr)[-2:]}-{str(start_yr + 1)[-2:]}"
            return start_yr, label

        fy_tuples = [_get_fy_info(dt) for dt in raw_df["dt"]]
        raw_df["fy_start"] = [t[0] for t in fy_tuples]
        raw_df["fy"] = [t[1] for t in fy_tuples]

        # Dynamically extract all available FYs sorted by start year (newest first)
        fy_map = raw_df[["fy_start", "fy"]].drop_duplicates().sort_values("fy_start", ascending=False)
        available_fys = fy_map["fy"].tolist()
        fy_options = ["All FYs"] + available_fys

        # 3. Render Filter Controls
        col_mode, col_fy = st.columns([3, 2], vertical_alignment="bottom")
        with col_mode:
            view_mode = st.radio(
                "P&L Segment View",
                ["Combined (Equity + F&O)", "Equity Realized P&L", "F&O Realized P&L"],
                horizontal=True,
                key="grp_monthly_matrix_view"
            )
        with col_fy:
            selected_fy = st.selectbox(
                "Filter Financial Year (FY)",
                options=fy_options,
                index=0,
                key="grp_monthly_matrix_fy"
            )

        # 4. Apply Segment View & FY Filters
        df_filtered = raw_df.copy()
        if view_mode == "Equity Realized P&L":
            df_filtered = df_filtered[df_filtered["segment"] == "Equity"]
        elif view_mode == "F&O Realized P&L":
            df_filtered = df_filtered[df_filtered["segment"] == "F&O"]

        if selected_fy and selected_fy != "All FYs":
            df_filtered = df_filtered[df_filtered["fy"] == selected_fy]

        if df_filtered.empty:
            st.info(f"No transactions found for selection '{view_mode}' in '{selected_fy}'.")
            return

        df_filtered["month_key"] = df_filtered["dt"].dt.strftime("%Y-%m")
        df_filtered["month_name"] = df_filtered["dt"].dt.strftime("%b %Y")

        # Pivot: Months as rows, Members as columns
        pivot = df_filtered.pivot_table(
            index=["month_key", "month_name"],
            columns="user_name",
            values="pnl",
            aggfunc="sum",
            fill_value=0.0
        ).reset_index()

        # Sort chronologically by month_key
        pivot = pivot.sort_values("month_key")
        month_labels = pivot["month_name"].tolist()
        pivot = pivot.drop(columns=["month_key", "month_name"])
        pivot.index = month_labels

        # Ensure all group members appear as columns, even if 0 trades
        for m in members:
            m_name = m.get("username", "")
            if m_name and m_name not in pivot.columns:
                pivot[m_name] = 0.0

        # Sort member columns alphabetically, and add horizontal Group Total
        member_cols = [c for c in sorted(pivot.columns) if c != "Total Group P&L"]
        pivot = pivot[member_cols]
        pivot["Total Group P&L"] = pivot.sum(axis=1)

        # Summary Row at bottom
        summary_row = pivot.sum(axis=0).to_frame().T
        summary_row.index = ["Total (All Months)"]
        full_matrix = pd.concat([pivot, summary_row])

        # Summary Metrics Row
        tot_pnl = float(summary_row["Total Group P&L"].iloc[0])
        c1, c2, c3 = st.columns(3)
        fy_suffix = f" ({selected_fy})" if selected_fy and selected_fy != "All FYs" else ""
        c1.metric(
            f"Total {view_mode.split()[0]} P&L{fy_suffix}",
            fmt_inr(tot_pnl),
            delta="Profit" if tot_pnl >= 0 else "Loss",
            delta_color="normal" if tot_pnl >= 0 else "inverse"
        )
        # Find most profitable member
        best_member = None
        best_member_val = -float("inf")
        for mc in member_cols:
            val = float(summary_row[mc].iloc[0])
            if val > best_member_val:
                best_member_val = val
                best_member = mc
        if best_member:
            c2.metric("Top Performing Member", f"{best_member}", fmt_inr(best_member_val))

        # Find best month
        best_month = pivot["Total Group P&L"].idxmax() if not pivot.empty else "—"
        best_month_val = pivot["Total Group P&L"].max() if not pivot.empty else 0.0
        c3.metric("Most Profitable Month", f"{best_month}", fmt_inr(best_month_val))

        # Format cells for display with currency and styling
        def _color_matrix_cell(val):
            try:
                v = float(val)
                if v > 0:
                    return "color: #6fcf97; font-weight: bold;"
                elif v < 0:
                    return "color: #f48fb1; font-weight: bold;"
            except Exception:
                pass
            return ""

        format_dict = {col: lambda v: fmt_inr(v) for col in full_matrix.columns}

        try:
            styled_matrix = full_matrix.style.map(_color_matrix_cell).format(format_dict)
        except AttributeError:
            styled_matrix = full_matrix.style.applymap(_color_matrix_cell).format(format_dict)

        st.dataframe(styled_matrix, width="stretch")


def render_group_main(selected_group_name: str | None = None):
    """
    Renders the main area dashboard for Group Mode with 9 tabs:
    1. Group Stock Master
    2. Transactions & F&O Transactions
    3. Realized P&L, Intraday, F&O Realized P&L
    4. F&O Open Positions, CE/PE Screener, Group Loss Recovery
    5. Tax Harvesting (Cross-Account)
    6. BE Graphs (Group Aggregated)
    7. Merged Ledger
    8. Master Reference Positions (Group)
    9. Group Wishlist
    """
    group_id = st.session_state.get("selected_group_id")
    if not group_id:
        st.info("Select a group from the sidebar.")
        return

    if not selected_group_name:
        selected_group_name = st.session_state.get("selected_group_name", "")

    members = []
    try:
        members = get_group_members(group_id)
    except Exception:
        st.warning("Could not load group members")
        members = []

    g_col1, g_col2, g_col3 = st.columns([2.8, 1.6, 1.6], vertical_alignment="center")
    with g_col1:
        st.header(f"👥 {selected_group_name}")
    with g_col2:
        from tax_calendar_utils import render_advance_tax_badge
        render_advance_tax_badge(popover_key=f"adv_tax_grp_{group_id}")
    with g_col3:
        import system_sync_ui
        if not hasattr(system_sync_ui, "render_sync_progress_banner"):
            import importlib
            importlib.reload(system_sync_ui)
        system_sync_ui.render_header_sync_alert(popover_key=f"sync_alert_grp_{group_id}")

    system_sync_ui.render_sync_progress_banner()

    if "active_group_id" not in st.session_state:
        st.session_state.active_group_id = None
    if group_id != st.session_state.active_group_id:
        for key in list(st.session_state.keys()):
            if key.startswith("grp_"):
                del st.session_state[key]
        st.session_state.active_group_id = group_id

    # ── Group background preload (stock master + merged F&O positions) ──
    if not st.session_state.get(f"_grp_preload_done_{group_id}"):
        def _grp_preload(gid: int, member_ids: list):
            try:
                if "grp_sm_data" not in st.session_state or st.session_state.get("grp_sm_data") is None:
                    st.session_state["grp_sm_data"] = get_group_stock_master(gid)
            except Exception:
                pass
            try:
                if "grp_fno_pos_data" not in st.session_state or st.session_state.get("grp_fno_pos_data") is None:
                    st.session_state["grp_fno_pos_data"] = get_merged_fno_positions(member_ids)
            except Exception:
                pass
        _ids = [m["id"] for m in members]
        _th.Thread(target=_grp_preload, args=(group_id, _ids), daemon=True).start()
        st.session_state[f"_grp_preload_done_{group_id}"] = True

    if not members:
        st.info("No members in this group. Add them in the sidebar.")
        return

    tab_g1, tab_g2, tab_g3, tab_g4, tab_g7, tab_g8, tab_g9, tab_g11, tab_g12 = st.tabs([
        "📊 Group Stock Master", "🔁 Transactions", "📈 Realized P&L", "📈 F&O",
        "🌾 Tax Harvest", "📉 BE Graphs", "📒 Ledger",
        "📡 Master Reference", "⭐ Group Wishlist"
    ])

    with tab_g1:
        st.subheader("📊 Group Stock Master")
        if st.button("🔄 Refresh Group Master", key="grp_sm_refresh"):
            st.session_state.grp_sm_data = None
        data = _lazy("grp_sm_data", get_group_stock_master, group_id)
        if data:
            df = pd.DataFrame(data)
            static_keys = ["ISIN", "Name", "Custom Name", "Canonical", "F&O", "Lot Size"]
            user_prefixes = sorted(list(set([c.rsplit('_', 1)[0] for c in df.columns if c.endswith("_symbol")])))
            dynamic_keys = []
            for pfx in user_prefixes:
                if f"{pfx}_symbol" in df.columns: dynamic_keys.append(f"{pfx}_symbol")
                if f"{pfx}_qty" in df.columns: dynamic_keys.append(f"{pfx}_qty")
                if f"{pfx}_avg price" in df.columns: dynamic_keys.append(f"{pfx}_avg price")
            other_keys = ["Total Qty", "Total Avg Price", "Pending Qty"]
            all_ordered = []
            seen = set()
            for col in static_keys + dynamic_keys + other_keys:
                if col in df.columns and col not in seen:
                    all_ordered.append(col)
                    seen.add(col)
            for col in df.columns:
                if col not in seen:
                    all_ordered.append(col)
                    seen.add(col)
            df_disp = df[all_ordered].copy()
            df_disp = df_disp.loc[:, ~df_disp.columns.duplicated(keep='first')]
            st.dataframe(df_disp, width="stretch")
        else:
            st.info("No holdings found for this group.")

    with tab_g2:
        st.subheader("🔁 All Group Transactions")
        if st.button("Refresh Transactions", key="grp_txn_refresh"):
            st.session_state.grp_txn_data = None
            st.session_state.pop("grp_fno_txn_data", None)
        ids = [m["id"] for m in members]
        txn = _lazy("grp_txn_data", get_merged_transactions, ids)
        if txn:
            df = pd.DataFrame(txn)
            base_cols = ["trade_date", "user_name", "symbol", "trade_type", "quantity", "price"]
            disp_cols = ["Date", "User", "Symbol", "Type", "Qty", "Price"]
            for col, disp in [("left_qty", "Left Qty"), ("avg_price", "Avg Price"), ("realised_pl", "Realised P&L")]:
                if col in df.columns:
                    base_cols.append(col)
                    disp_cols.append(disp)
            df = df[base_cols]
            df.columns = disp_cols
            st.dataframe(df, width="stretch", hide_index=True)
        else:
            st.info("No transactions yet.")

        st.divider()
        st.subheader("📊 F&O Transactions")
        if st.button("Refresh F&O Transactions", key="grp_fno_txn_refresh_btn"):
            st.session_state.pop("grp_fno_txn_data", None)
        fno_txn_data = _lazy("grp_fno_txn_data", get_merged_fno_transactions, ids)
        if fno_txn_data:
            fdf = pd.DataFrame(fno_txn_data)
            fdf = fdf[["id", "trade_date", "user_name", "underlying", "instrument_type", "expiry_date",
                       "strike_price", "trade_type", "quantity", "price", "broker"]]
            fdf.columns = ["Txn ID", "Date", "User", "Underlying", "Type", "Expiry", "Strike", "B/S", "Qty", "Price", "Broker"]
            st.dataframe(fdf, width="stretch", hide_index=True)
        else:
            st.info("No F&O transactions.")

    with tab_g3:
        ids = [m["id"] for m in members]
        pnl = _lazy("grp_pnl_data", get_merged_pnl, ids)
        fpnl = _lazy("grp_fno_pnl_data", get_merged_fno_pnl, ids)

        # 📅 Monthly Group P&L Matrix (Members x Months)
        render_group_monthly_pnl_matrix(members, pnl or [], fpnl or [])
        st.divider()

        st.subheader("📈 Realized P&L (All Members)")
        if st.button("Refresh Realized P&L", key="grp_pnl_refresh"):
            st.session_state.grp_pnl_data = None
            st.session_state.pop("grp_fno_pnl_data", None)
            st.rerun()
        if pnl:
            df = pd.DataFrame(pnl)
            df = df[["sell_date", "user_name", "symbol", "quantity", "buy_price", "sell_price", "gross_pnl", "net_pnl"]]
            df.columns = ["Sell Date", "User", "Symbol", "Qty", "Buy Price", "Sell Price", "Gross P&L", "Net P&L"]
            if not df.empty:
                if "Qty" in df.columns:
                    df["Qty"] = df["Qty"].apply(lambda v: f"{int(float(v))}" if pd.notna(v) and float(v).is_integer() else (f"{float(v):.4f}".rstrip("0").rstrip(".") if pd.notna(v) else v))
                if "Buy Price" in df.columns:
                    df["Buy Price"] = df["Buy Price"].apply(lambda v: f"{float(v):.4f}" if pd.notna(v) else v)
                if "Sell Price" in df.columns:
                    df["Sell Price"] = df["Sell Price"].apply(lambda v: f"{float(v):.4f}" if pd.notna(v) else v)
                if "Gross P&L" in df.columns:
                    df["Gross P&L"] = df["Gross P&L"].apply(lambda v: f"{float(v):.2f}" if pd.notna(v) else v)
                if "Net P&L" in df.columns:
                    df["Net P&L"] = df["Net P&L"].apply(lambda v: f"{float(v):.2f}" if pd.notna(v) else v)

            def _color_grp_realized(val):
                try:
                    v = float(str(val).replace(",",""))
                    if v > 0: return "color:#6fcf97;font-weight:bold"
                    if v < 0: return "color:#f48fb1;font-weight:bold"
                except Exception:
                    pass
                return ""

            try:
                df_styled = df.style \
                    .map(_color_grp_realized, subset=["Gross P&L"]) \
                    .map(_color_grp_realized, subset=["Net P&L"])
            except AttributeError:
                df_styled = df.style \
                    .applymap(_color_grp_realized, subset=["Gross P&L"]) \
                    .applymap(_color_grp_realized, subset=["Net P&L"])

            st.dataframe(df_styled, width="stretch")
        else:
            st.info("No realized P&L yet.")

        st.divider()
        st.subheader("⚡ Intraday Trades (All Members)")
        if st.button("Refresh Intraday", key="grp_intra_refresh"):
            st.session_state.grp_intraday_data = None
        ids = [m["id"] for m in members]
        intra = _lazy("grp_intraday_data", get_merged_intraday, ids)
        if intra:
            df = pd.DataFrame(intra)
            df = df[["trade_date", "user_name", "symbol", "quantity", "buy_price", "sell_price", "gross_pnl"]]
            df.columns = ["Date", "User", "Symbol", "Qty", "Buy", "Sell", "P&L"]
            st.dataframe(df, width="stretch")
        else:
            st.info("No intraday trades.")

        st.divider()
        st.subheader("💰 F&O Realized P&L (All Members)")
        if st.button("Refresh F&O P&L", key="grp_fno_pnl_refresh"):
            st.session_state.grp_fno_pnl_data = None
        ids = [m["id"] for m in members]
        fpnl = _lazy("grp_fno_pnl_data", get_merged_fno_pnl, ids)
        if fpnl:
            df = pd.DataFrame(fpnl)
            df = df[["underlying", "instrument_type", "expiry_date", "strike_price", "buy_date", "sell_date", "quantity", "buy_price", "sell_price", "gross_pnl", "user_name"]]
            df.columns = ["Underlying", "Type", "Expiry", "Strike", "Buy Date", "Sell Date", "Qty", "Buy", "Sell", "Gross P&L", "User"]

            total_fno_pnl = df["Gross P&L"].sum()
            st.metric(
                "Total Realized P&L (All Members)",
                fmt_inr(total_fno_pnl),
                delta="Profit" if total_fno_pnl >= 0 else "Loss",
                delta_color="normal" if total_fno_pnl >= 0 else "inverse"
            )

            if not df.empty:
                if "Qty" in df.columns:
                    df["Qty"] = df["Qty"].apply(lambda v: f"{int(float(v))}" if pd.notna(v) and float(v).is_integer() else (f"{float(v):.4f}".rstrip("0").rstrip(".") if pd.notna(v) else v))
                if "Strike" in df.columns:
                    df["Strike"] = df["Strike"].apply(lambda v: f"{int(float(v))}" if pd.notna(v) and float(v).is_integer() else (f"{float(v):.4f}".rstrip("0").rstrip(".") if pd.notna(v) else v))
                if "Buy" in df.columns:
                    df["Buy"] = df["Buy"].apply(lambda v: f"{float(v):.4f}" if pd.notna(v) else v)
                if "Sell" in df.columns:
                    df["Sell"] = df["Sell"].apply(lambda v: f"{float(v):.4f}" if pd.notna(v) else v)
                if "Gross P&L" in df.columns:
                    df["Gross P&L"] = df["Gross P&L"].apply(lambda v: f"{float(v):.2f}" if pd.notna(v) else v)

            def _color_grp_fno(val):
                try:
                    v = float(str(val).replace(",",""))
                    if v > 0: return "color:#6fcf97;font-weight:bold"
                    if v < 0: return "color:#f48fb1;font-weight:bold"
                except Exception:
                    pass
                return ""

            try:
                df_styled = df.style.map(_color_grp_fno, subset=["Gross P&L"])
            except AttributeError:
                df_styled = df.style.applymap(_color_grp_fno, subset=["Gross P&L"])

            st.dataframe(df_styled, width="stretch")
        else:
            st.info("No realized F&O P&L.")

    with tab_g4:
        st.subheader("📈 F&O Open Positions (All Members)")
        if st.button("Refresh F&O Positions", key="grp_fno_pos_refresh"):
            st.session_state.grp_fno_pos_data = None
        ids = [m["id"] for m in members]
        pos = _lazy("grp_fno_pos_data", get_merged_fno_positions, ids)
        if pos:
            df_pos_raw = pd.DataFrame(pos)

            def _grp_fmt_qty(val, itype):
                try:
                    v = float(val)
                    if v == 0: return "—"
                    if itype in ("CE", "PE"):
                        return f"{int(abs(v)):,} ({'Sold' if v < 0 else 'Bought'})"
                    sign = "+" if v > 0 else ""
                    return f"{sign}{int(v):,}"
                except Exception:
                    return str(val)

            grp_pos_rows = []
            for _, row in df_pos_raw.iterrows():
                itype = str(row.get("instrument_type", ""))
                qty_f = float(row.get("open_qty", 0) or 0)
                live_pnl_raw   = row.get("live_pnl")
                live_price_raw = row.get("live_price")
                grp_pos_rows.append({
                    "Underlying":      row.get("underlying", ""),
                    "Type":            itype,
                    "Expiry":          str(row.get("expiry_date", "") or "")[:10],
                    "Strike":          f"{float(row.get('strike_price', 0) or 0):,.0f}" if itype in ("CE", "PE") else "—",
                    "Qty":             _grp_fmt_qty(qty_f, itype),
                    "Avg Price":       fmt_inr(float(row.get("avg_price", 0) or 0)),
                    "LTP":             fmt_inr(live_price_raw) if live_price_raw is not None else "—",
                    "Unrealized P&L":  fmt_inr(live_pnl_raw)  if live_pnl_raw  is not None else "—",
                    "User":            row.get("user_name", ""),
                })

            df_pos_disp = pd.DataFrame(grp_pos_rows)

            def _grp_color_pnl(val):
                if val == "—": return ""
                try:
                    n = float(str(val).replace("₹", "").replace(",", ""))
                    if n > 0: return "color:#6fcf97;font-weight:bold"
                    if n < 0: return "color:#f48fb1;font-weight:bold"
                except Exception:
                    pass
                return ""

            def _grp_color_qty(val):
                if val == "—": return "color:#888"
                if "Sold" in str(val) or str(val).startswith("-"): return "color:#f48fb1;font-weight:bold"
                if "Bought" in str(val) or str(val).startswith("+"): return "color:#6fcf97;font-weight:bold"
                return ""

            try:
                styled_pos = df_pos_disp.style \
                    .map(_grp_color_qty, subset=["Qty"]) \
                    .map(_grp_color_pnl, subset=["Unrealized P&L"])
            except AttributeError:
                styled_pos = df_pos_disp.style \
                    .applymap(_grp_color_qty, subset=["Qty"]) \
                    .applymap(_grp_color_pnl, subset=["Unrealized P&L"])

            st.dataframe(styled_pos, width="stretch", hide_index=True)
            st.caption(f"**{len(df_pos_raw)} open position(s)** across {len(members)} member(s)")
        else:
            st.info("No open F&O positions.")

        st.divider()
        render_group_ce_pe_tab(group_id=group_id, members=members)

        # ── Group Loss Recovery ──────────────────────────────────────────
        st.divider()
        st.markdown("### 🔴 F&O Deep Loss Positions (< –₹10,000 P&L)")
        st.caption("Quick pre-filter snapshot of open F&O derivative contracts across all group members with Unrealized P&L < –₹10,000.")

        # --- Pass 1: instant pre-filter from already-cached positions ---
        loss_positions = []
        if pos:
            for p in pos:
                lpnl = p.get("live_pnl")
                if lpnl is not None:
                    try:
                        if float(lpnl) < -10000:
                            loss_positions.append(p)
                    except Exception:
                        pass

        if not loss_positions:
            st.success("🎉 No F&O positions with loss > ₹10,000 found across any group member.")
        else:
            # Show quick pre-filter snapshot
            pre_rows = []
            for p in loss_positions:
                itype = str(p.get("instrument_type", ""))
                pre_rows.append({
                    "User":           p.get("user_name", "—"),
                    "Underlying":     p.get("underlying", ""),
                    "Type":           itype,
                    "Expiry":         str(p.get("expiry_date", "") or "")[:10],
                    "Qty":            int(float(p.get("open_qty", 0) or 0)),
                    "Avg Price":      fmt_inr(float(p.get("avg_price", 0) or 0)),
                    "LTP":            fmt_inr(p.get("live_price")) if p.get("live_price") is not None else "—",
                    "Unrealized P&L": fmt_inr(p.get("live_pnl")),
                })

            df_pre = pd.DataFrame(pre_rows)

            def _grp_lr_color_pnl(val):
                if val == "—": return ""
                try:
                    n = float(str(val).replace("₹", "").replace(",", ""))
                    if n < 0: return "color:#f48fb1;font-weight:bold"
                    if n > 0: return "color:#6fcf97;font-weight:bold"
                except Exception:
                    pass
                return ""

            try:
                styled_pre = df_pre.style.map(_grp_lr_color_pnl, subset=["Unrealized P&L"])
            except AttributeError:
                styled_pre = df_pre.style.applymap(_grp_lr_color_pnl, subset=["Unrealized P&L"])

            st.dataframe(styled_pre, width="stretch", hide_index=True)
            st.caption(f"**{len(loss_positions)} F&O position(s)** in deep loss. Click below to analyze full portfolio recovery (Holdings + F&O).")

            # --- Pass 2: streamed repair strategy per member (on demand) ---
            st.markdown("#### 🛠️ Comprehensive Loss Recovery Analysis (Holdings + F&O)")
            st.caption("Deep analysis across both Equity Delivery Holdings and F&O positions (loss > ₹10,000) proposing specific repair actions.")

            _lr_cache_key = f"_grp_lr_{group_id}"
            if st.button("🔄 Analyze Loss Recovery", type="primary", key=f"grp_lr_run_{group_id}"):
                st.session_state.pop(_lr_cache_key, None)

            if _lr_cache_key not in st.session_state:
                all_lr = []
                _lr_lookbacks = {"min_loss": 10000, "min_days": 0, "risk_level": "moderate"}
                for m in members:
                    uid   = m["id"]
                    uname = m.get("username", f"User {uid}")
                    with st.spinner(f"Analyzing loss recovery for **{uname}**…"):
                        try:
                            for event in stream_loss_recovery(uid, weights=None, lookbacks=_lr_lookbacks):
                                if event["type"] == "row":
                                    row = event["data"]
                                    row["_user"] = uname
                                    all_lr.append(row)
                        except Exception as e:
                            st.warning(f"Could not analyze {uname}: {e}")
                all_lr.sort(key=lambda x: x.get("recovery_score", 0), reverse=True)
                st.session_state[_lr_cache_key] = all_lr

            lr_data = st.session_state.get(_lr_cache_key)
            if lr_data is not None:
                if not lr_data:
                    st.success("🎉 No repair strategies needed — all losses are within acceptable range.")
                else:
                    def _lr_verdict_label(v):
                        if v == "SELL_PE":    return "✅ COST-BASIS REPAIR (SELL PE)"
                        if v == "SQUARE_OFF": return "🔴 SQUARE OFF (CUT LOSS)"
                        if v == "SELL_CE":    return "⚠️ SELL CE (Covered Call)"
                        if v == "HOLD":       return "⏸️ HOLD (DO NOTHING)"
                        return str(v)

                    def _lr_color_verdict(val):
                        val = str(val)
                        if "SELL_PE"    in val: return "color:#00c853;font-weight:800"
                        if "SQUARE OFF" in val: return "color:#d50000;font-weight:800"
                        if "SELL CE"    in val: return "color:#fbc02d;font-weight:800"
                        if "HOLD"       in val: return "color:#757575"
                        return ""

                    lr_display = []
                    for r in lr_data:
                        income_val = r.get("total_income", 0) or 0
                        is_repair  = r.get("verdict") in ("SELL_PE", "SELL_CE")
                        income_str = fmt_inr(income_val) if (is_repair and income_val) else "—"
                        lr_display.append({
                            "User":                 r.get("_user", "—"),
                            "Symbol":               r.get("symbol"),
                            "Type":                 str(r.get("type", "EQUITY")).replace("FNO_", ""),
                            "Unrealized P&L":       fmt_inr(r.get("pnl")),
                            "Loss %":               r.get("loss_pct"),
                            "Days Held":            r.get("holding_days"),
                            "RSI":                  r.get("rsi"),
                            "IV %":                 r.get("iv"),
                            "Lot Size":             int(r.get("lot_size", 0)) if r.get("lot_size") else "-",
                            "₹ Income":             income_str,
                            "Recommended Strategy": _lr_verdict_label(r.get("verdict")),
                            "Why?":                 r.get("repair_math"),
                        })
                    df_lr = pd.DataFrame(lr_display)
                    try:
                        styled_lr = df_lr.style \
                            .map(_lr_color_verdict, subset=["Recommended Strategy"]) \
                            .map(_grp_lr_color_pnl, subset=["Unrealized P&L"])
                    except AttributeError:
                        styled_lr = df_lr.style \
                            .applymap(_lr_color_verdict, subset=["Recommended Strategy"]) \
                            .applymap(_grp_lr_color_pnl, subset=["Unrealized P&L"])
                    st.dataframe(styled_lr, use_container_width=True, hide_index=True)

                    with st.expander("Why? (Deep Dive)", expanded=False):
                        for r in lr_data:
                            st.markdown(
                                f"**{r.get('_user', '—')} — {r.get('symbol')}** "
                                f"({str(r.get('type', 'EQUITY')).replace('FNO_', '')}, Loss: {r.get('loss_pct')}): {r.get('repair_math')}"
                            )

    with tab_g7:
        st.subheader("🌾 Tax Harvesting (Cross‑Account)")
        col1, col2 = st.columns(2)
        start = col1.date_input("From", value=date.today().replace(month=3, day=1), key="grp_th_start")
        end   = col2.date_input("To",   value=date.today().replace(month=3, day=31), key="grp_th_end")

        if "grp_th_result" not in st.session_state:
            st.session_state.grp_th_result = None

        if st.session_state.grp_th_result is None:
            with st.spinner("Analysing…"):
                try:
                    ids = [m["id"] for m in members]
                    st.session_state.grp_th_result = run_harvest_multi(ids, str(start), str(end))
                except Exception as e:
                    st.session_state.grp_th_result = {"error": str(e)}

        if st.button("▶ Run Harvest Analysis", type="primary", key="grp_th_run"):
            with st.spinner("Analysing…"):
                try:
                    ids = [m["id"] for m in members]
                    st.session_state.grp_th_result = run_harvest_multi(ids, str(start), str(end))
                    st.session_state.pop("_harvest_price_map", None)
                    st.rerun()
                except Exception as e:
                    st.session_state.grp_th_result = {"error": str(e)}

        render_harvest_ui(result=st.session_state.grp_th_result, fetch_prices_fn=fetch_prices)

    with tab_g8:
        st.subheader("📉 BE Graphs (Group Aggregated)")
        cache_key = f"grp_be_pos_agg_{group_id}"
        if st.button("🔄 Refresh Positions", key=f"be_refresh_grp_{group_id}"):
            st.session_state[cache_key] = None

        ids = [m["id"] for m in members]
        positions = _lazy(cache_key, get_merged_fno_positions, ids)
        if positions:
            pos_df = pd.DataFrame(positions)
            stock_legs = extract_legs_from_op_df(pos_df)
            if stock_legs:
                chosen_stock = st.selectbox("Select underlying", sorted(stock_legs.keys()), key="be_stock_grp")
                if chosen_stock:
                    legs = stock_legs[chosen_stock]
                    cmp_val = st.number_input("Current Market Price (₹)", min_value=0.0, value=0.0, step=1.0, key="be_cmp_grp")
                    fig = build_be_figure(legs, chosen_stock, cmp=cmp_val)
                    st.plotly_chart(fig, width="stretch")
            else:
                st.info("No valid F&O legs found.")
        else:
            st.info("No open positions found.")

    with tab_g9:
        st.subheader("📓 Merged Ledger")
        if st.button("🔄 Refresh Ledger", key="grp_ledger_refresh"):
            st.session_state.grp_ledger_data = None

        ids = [m["id"] for m in members]
        ledger_data = _lazy("grp_ledger_data", api_client.get_merged_ledger, ids)
        if ledger_data:
            df = pd.DataFrame(ledger_data)
            df = df[["date", "user_name", "voucher_type", "amount", "balance", "narration"]]
            df.columns = ["Date", "User", "Type", "Amount", "Balance", "Narration"]

            st.dataframe(
                df.style.map(_color_balance, subset=["Amount", "Balance"])
                        .format({"Amount": _fmt_bal, "Balance": _fmt_bal}),
                width="stretch",
                height=500
            )
        else:
            st.info("No ledger entries found for this group.")

    with tab_g11:
        st.header("📡 Master Reference Positions (Group)")
        st.caption(
            "Shows master account positions compared against the entire group's combined positions."
        )

        _ref_data = None
        if st.button("🔄 Refresh Group Reference", key="grp_master_ref_refresh"):
            st.session_state.pop("grp_master_ref_data", None)

        if "grp_master_ref_data" not in st.session_state or st.session_state.grp_master_ref_data is None:
            with st.spinner("Fetching group master reference positions…"):
                try:
                    ref_resp = api_client.get_group_master_reference_positions(group_id)
                    st.session_state.grp_master_ref_data = ref_resp
                except Exception as e:
                    st.session_state.grp_master_ref_data = {"status": "error", "message": str(e)}

        _ref_resp = st.session_state.get("grp_master_ref_data") or {}

        if _ref_resp.get("status") == "error" or "error" in _ref_resp:
            err_msg = _ref_resp.get("message", _ref_resp.get("error", "Unknown error"))
            st.error(f"Could not load reference positions: {err_msg}")
        else:
            _ref_data = _ref_resp.get("reference_positions", [])
            _master_acct  = _ref_resp.get("master_account_id")
            _total        = _ref_resp.get("total_reference_signals", 0)
            _new_count    = _ref_resp.get("new_signals", 0)

            if _master_acct:
                st.success(
                    f"Master Account (ID: {_master_acct}) — "
                    f"{_total} signal(s) found, **{_new_count} new** (not yet taken by group)"
                )

            if not _ref_data:
                st.info("No reference signals available.")
            else:
                _status_filter = st.multiselect(
                    "Filter by Group Status",
                    options=["NEW", "PARTIAL", "TAKEN"],
                    default=["NEW", "PARTIAL"],
                    key="grp_ref_status_filter"
                )
                filtered = [r for r in _ref_data if r.get("child_status", "NEW") in _status_filter]

                if not filtered:
                    st.info("No signals match the selected status filter.")
                else:
                    ref_df = pd.DataFrame(filtered)

                    col_map_ref = {
                        "symbol":        "Symbol",
                        "position_type": "Position Type",
                        "instrument":    "Inst.",
                        "strike":        "Strike",
                        "expiry":        "Expiry",
                        "spot":          "Spot (₹)",
                        "child_status":  "Group Status",
                        "taken_by":      "Taken By",
                        "suggestion":    "Suggestion",
                    }
                    existing_ref_cols = [c for c in col_map_ref if c in ref_df.columns]
                    ref_df_disp = ref_df[existing_ref_cols].rename(columns=col_map_ref)

                    def _status_color(val):
                        return {
                            "NEW":     "color:#6fcf97;font-weight:bold",
                            "PARTIAL": "color:#ff9800;font-weight:bold",
                            "TAKEN":   "color:#888",
                        }.get(str(val), "")

                    st.dataframe(
                        ref_df_disp.style.map(_status_color, subset=["Group Status"]),
                        width="stretch"
                    )

    with tab_g12:
        render_group_wishlist_tab(
            group_id=st.session_state.get("selected_group_id")
        )
