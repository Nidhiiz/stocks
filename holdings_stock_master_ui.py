"""
holdings_stock_master_ui.py
===========================
Streamlit UI for Tab 2: Holdings / Stock Master.
Includes:
  1. CA-aware vs Transaction-only Holdings View
  2. Stock Master Grid with Inline Rename & Symbol Mapping
  3. Live Price Streaming & Unrealized P&L Calculations
  4. Corporate Actions History, Missing Buyback Prices, & Manual Entries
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
import threading
import concurrent.futures
from datetime import date
from typing import Optional, Dict, Any, List

import streamlit as st
import pandas as pd
import requests

import api_client

from api_client import (
    auto_populate_master,
    get_stock_master_grid,
    get_holdings,
    fetch_prices_with_change,
    rename_stock,
    seed_corp_actions,
    get_corp_actions,
    get_corp_actions_fy,
    sync_nse_corp_actions,
    add_manual_corp_action,
    update_corp_action_price,
    resolve_corp_action,
    get_ipos,
    add_manual_ipo,
    sync_ipos,
)

from backend.services.engine import get_fy_list
from holdings_reconciliation_ui import render_reconciliation_results
from ui_utils import _lazy, fmt_inr, fmt_qty, _ok, clear_user_data_cache, _guarded_button

API_BASE = os.getenv("API_BASE", "http://127.0.0.1:8001/api/v1")


def render_holdings_stock_master_tab(
    selected_user: dict, 
    uid: int | None = None, 
    last_dt_info: str = ""
):
    _uid = uid if uid is not None else selected_user["id"]

    # ── Top Toolbar: Source & Action Buttons ──────────────────
    tb_c1, tb_c2, tb_c3 = st.columns([3.8, 2.1, 2.1])
    with tb_c1:
        hold_mode = st.radio(
            "Holdings Source",
            ["🏛️ + Corporate Actions (CA‑aware)", "📄 Transactions only"],
            horizontal=True,
            key="hold_mode",
        )
        ca_mode = (hold_mode == "🏛️ + Corporate Actions (CA‑aware)")

    with tb_c2:
        st.markdown("<div style='height: 28px;'></div>", unsafe_allow_html=True)
        if st.button("🔄 Refresh Grid", key="sm_grid_refresh_btn", use_container_width=True):
            clear_user_data_cache(selected_user["id"])
            st.rerun()

    with tb_c3:
        st.markdown("<div style='height: 28px;'></div>", unsafe_allow_html=True)
        if _guarded_button("🔁 Re-run Auto Populate", selected_user["id"], "auto_populate", key="sm_auto_pop", use_container_width=True):
            with st.spinner("Auto-populating stock master…"):
                try:
                    res = auto_populate_master(selected_user["id"])
                    st.success(f"Done — added {res.get('added', 0)}, updated {res.get('updated', 0)}, unmatched {res.get('unmatched', 0)}")
                    clear_user_data_cache(selected_user["id"])
                    st.rerun()
                except Exception as e:
                    st.error(str(e))

    grid_data = _lazy("sm_grid_data", get_stock_master_grid, selected_user["id"]) or []

    holdings_lookup: dict = {}
    raw_holdings = _lazy(f"holdings_{_uid}", get_holdings, selected_user["id"]) or []
    for h in raw_holdings:
        sym = str(h.get("symbol", "")).upper()
        if sym:
            holdings_lookup[sym] = {
                "quantity":       h.get("quantity", 0),
                "avg_buy_price":  h.get("avg_buy_price", 0),
                "total_invested": h.get("total_invested", 0),
                "first_buy_date": h.get("first_buy_date", ""),
            }

    ca_lookup: dict = {}
    if ca_mode:
        _ca_key = f"ca_aware_{_uid}"
        if _ca_key not in st.session_state or st.session_state[_ca_key] is None:
            with st.spinner("Computing CA‑aware holdings…"):
                try:
                    _ca_resp = requests.get(
                        f"{API_BASE}/holdings/ca-aware/{selected_user['id']}",
                        headers={"Authorization": f"Bearer {st.session_state.token}"}
                    )
                    _ca_resp.raise_for_status()
                    st.session_state[_ca_key] = _ca_resp.json()
                except Exception as e:
                    st.error(f"CA holdings failed: {e}")
                    st.session_state[_ca_key] = []
        for row in (st.session_state.get(_ca_key) or []):
            qty = float(row.get("quantity", 0) or 0)
            if qty <= 0:
                continue
            _ca_isin = str(row.get("isin") or row.get("symbol", "")).upper()
            if _ca_isin:
                ca_lookup[_ca_isin] = {
                    "quantity":       qty,
                    "avg_buy_price":  row.get("avg_buy_price", 0),
                    "total_invested": row.get("total_invested", 0),
                    "first_buy_date": row.get("first_buy_date", ""),
                    "ca_summary":     row.get("ca_summary", "—"),
                }

    if not grid_data:
        st.info("No data yet — upload files first in the Upload & Manage tab.")
    else:
        sample = grid_data[0] if grid_data else {}
        broker_qty_cols  = sorted([k for k in sample if k.endswith("_qty")])
        broker_sym_cols  = sorted([k for k in sample if k.endswith("_symbol")])

        # --- Fetch Live Prices ---
        _all_syms = set()
        for g in grid_data:
            has_qty = any(float(g.get(c, 0) or 0) > 0 for c in broker_qty_cols)
            if not has_qty:
                has_qty = float(g.get("total_qty", 0) or 0) > 0
            if not has_qty:
                continue
            if g.get("canonical_symbol"):
                _all_syms.add(str(g.get("canonical_symbol")).strip().upper())
            if g.get("isin"):
                _all_syms.add(str(g.get("isin")).strip().upper())
            if g.get("standard_name"):
                _all_syms.add(str(g.get("standard_name")).strip().upper())
            for sc in broker_sym_cols:
                if g.get(sc):
                    _all_syms.add(str(g.get(sc)).strip().upper())
        
        if "holdings_prices_cache" not in st.session_state:
            st.session_state.holdings_prices_cache = {}
        
        _prices_data = st.session_state.holdings_prices_cache
        missing_syms = list(set(_all_syms) - set(_prices_data.keys()))
        
        # ── Sort, Order & Position Metric Row ─────────────────
        qty_col_name = "CA Adjusted Qty" if ca_mode else "Transaction Qty"
        date_col = "First Buy Date"
        
        sort_c1, sort_c2, sort_c3 = st.columns([3.2, 2.4, 2.4])
        with sort_c1:
            _sort_col = st.selectbox(
                "Sort by",
                ["Company", qty_col_name, "Avg Price (₹)", "Invested (₹)", "CMP", "% Change", "Unrealized P&L (₹)", date_col],
                key="hold_sort_col"
            )
        with sort_c2:
            _sort_asc = st.radio(
                "Order", ["▲ Ascending", "▼ Descending"],
                horizontal=True, key="hold_sort_order"
            ) == "▲ Ascending"
        with sort_c3:
            hold_metric_placeholder = st.empty()
        
        table_placeholder = st.empty()

        def render_holdings_grid(prices_cache):
            display_rows = []
            for g in grid_data:
                has_qty = any(float(g.get(c, 0) or 0) > 0 for c in broker_qty_cols)
                if not has_qty:
                    has_qty = float(g.get("total_qty", 0) or 0) > 0
                if not has_qty:
                    continue

                isin = str(g.get("isin", "") or "")
                std  = g.get("standard_name", "")

                price_data: dict = {}
                if ca_mode:
                    price_data = (
                        ca_lookup.get(isin.upper())
                        or ca_lookup.get(str(std).upper())
                        or {}
                    )
                if not price_data:
                    for sc in broker_sym_cols:
                        sym_val = str(g.get(sc, "") or "").upper()
                        if sym_val and sym_val in holdings_lookup:
                            price_data = holdings_lookup[sym_val]
                            break

                calc_qty   = price_data.get("quantity", "—")
                avg_price  = price_data.get("avg_buy_price",  "—")
                invested   = price_data.get("total_invested",  "—")
                first_buy  = price_data.get("first_buy_date",  "—")
                ca_summary = price_data.get("ca_summary", "—") if ca_mode else None

                row_out = {
                    "Company":     std,
                    "Custom Name": g.get("user_custom_name") or "—",
                }
                qty_col_name = "CA Adjusted Qty" if ca_mode else "Transaction Qty"
                
                try:
                    q_val = float(calc_qty)
                except:
                    q_val = 0.0
                
                # Strictly skip zero or negative quantity holdings
                if q_val <= 0:
                    continue
                    
                row_out[qty_col_name] = int(q_val) if calc_qty not in ("—", None, "") else None
                
                if ca_mode:
                    row_out["CA Notes"] = ca_summary if ca_summary and ca_summary != "—" else "—"
                    
                try:
                    avg_p = float(avg_price)
                except:
                    avg_p = 0.0
                    
                try:
                    inv_val = float(invested)
                except:
                    inv_val = 0.0
                    
                row_out["Avg Price (₹)"]  = avg_p if avg_price not in ("—", None, "") else None
                row_out["Invested (₹)"]   = inv_val if invested not in ("—", None, "") else None
                row_out["First Buy Date"]  = first_buy or "—"
                row_out["F&O"]            = "✅" if g.get("fno_available") else "—"
                lot_sz = int(g.get("lot_size") or 0)
                row_out["Lot Size"]       = lot_sz or None
                if g.get("fno_available") and lot_sz > 0 and q_val > 0:
                    rem = q_val % lot_sz
                    row_out["Pending Qty"] = int(lot_sz - rem) if rem > 0 else 0
                else:
                    row_out["Pending Qty"] = 0
                row_out["Resolved"]       = g.get("resolved", "—")
                
                # -- CMP logic using cache --
                canon = str(g.get("canonical_symbol") or "").strip().upper()
                _pd = prices_cache.get(canon) if canon else None
                if _pd is None and isin:
                    _pd = prices_cache.get(isin.strip().upper())
                if _pd is None:
                    _pd = prices_cache.get(std)
                if _pd is None:
                    _pd = prices_cache.get(str(std).strip().upper())
                if _pd is None:
                    for sc in broker_sym_cols:
                        _bs = str(g.get(sc) or "").strip().upper()
                        if _bs and _bs in prices_cache:
                            _pd = prices_cache[_bs]
                            break
                            
                if _pd is not None:
                    cmp_val = float(_pd.get("price", 0) or 0)
                    pct_change = float(_pd.get("pct_change", 0) or 0)
                    unreal = round((cmp_val - avg_p) * q_val, 4) if cmp_val > 0 else 0.0
                    row_out["CMP"] = cmp_val
                    row_out["% Change"] = pct_change
                    row_out["Unrealized P&L (₹)"] = unreal
                else:
                    row_out["CMP"] = "⏳ Fetching..."
                    row_out["% Change"] = "⏳"
                    row_out["Unrealized P&L (₹)"] = "⏳"
                
                display_rows.append(row_out)
            
            return display_rows

        def draw_table_in_placeholder(placeholder, display_rows):
            if not display_rows:
                hold_metric_placeholder.metric("Stocks held (qty > 0)", 0)
                placeholder.info("No holdings with quantity > 0.")
                return
            
            hold_metric_placeholder.metric(
                "Stocks held (qty > 0)",
                len(display_rows),
                help=f"Active equity positions with remaining quantity > 0{last_dt_info}"
            )
            with placeholder.container():
                df_disp = pd.DataFrame(display_rows)
                if not df_disp.empty and _sort_col in df_disp.columns:
                    # Temporarily treat ⏳ as 0 for sorting purposes
                    sort_df = df_disp.copy()
                    if _sort_col in ["CMP", "Unrealized P&L (₹)", "% Change"]:
                        sort_df[_sort_col] = sort_df[_sort_col].apply(lambda x: 0 if isinstance(x, str) and "⏳" in x else x)
                    sort_df = sort_df.sort_values(_sort_col, ascending=_sort_asc, na_position="last")
                    df_disp = df_disp.loc[sort_df.index]
                    
                df_disp = df_disp.reset_index(drop=True)
                df_disp.index = df_disp.index + 1
                df_disp = df_disp.loc[:, ~df_disp.columns.duplicated(keep="first")]
                
                def _color_pct(val):
                    try:
                        if isinstance(val, str):
                            if val == "—" or "⏳" in val: return ""
                            v = float(val.replace("%", "").replace("₹", "").replace(",", ""))
                        else:
                            v = float(val)
                        if v > 0: return "color:#6fcf97;font-weight:bold"
                        if v < 0: return "color:#f48fb1;font-weight:bold"
                    except Exception:
                        pass
                    return ""
                
                if not df_disp.empty:
                    def _fmt_qty(v):
                        if pd.isna(v) or v == "—" or v is None: return "—"
                        try:
                            fv = float(v)
                            return f"{int(fv)}" if fv.is_integer() else f"{fv:.4f}".rstrip("0").rstrip(".")
                        except:
                            return str(v)

                    df_disp[qty_col_name] = df_disp[qty_col_name].apply(_fmt_qty)
                    if "Lot Size" in df_disp.columns:
                        df_disp["Lot Size"] = df_disp["Lot Size"].apply(_fmt_qty)
                    df_disp["Avg Price (₹)"] = df_disp["Avg Price (₹)"].apply(lambda v: fmt_inr(v, 2).lstrip("₹") if pd.notna(v) and v != "—" else "—")
                    df_disp["Invested (₹)"] = df_disp["Invested (₹)"].apply(lambda v: fmt_inr(v, 2).lstrip("₹") if pd.notna(v) and v != "—" else "—")
                    df_disp["CMP"] = df_disp["CMP"].apply(lambda v: v if isinstance(v, str) and "⏳" in v else (fmt_inr(v, 2).lstrip("₹") if float(v) > 0 else "—"))
                    df_disp["% Change"] = df_disp["% Change"].apply(lambda v: v if isinstance(v, str) and "⏳" in v else (f"{float(v):+.2f}%" if float(v) != 0 else "—"))
                    df_disp["Unrealized P&L (₹)"] = df_disp["Unrealized P&L (₹)"].apply(lambda v: v if isinstance(v, str) and "⏳" in v else (f"₹{float(v):+,.2f}" if float(v) != 0 else "—"))

                try:
                    styled = df_disp.style \
                        .map(_color_pct, subset=["% Change", "Unrealized P&L (₹)"])
                except AttributeError:
                    styled = df_disp.style \
                        .applymap(_color_pct, subset=["% Change", "Unrealized P&L (₹)"])
                        
                st.dataframe(styled, width="stretch")

        # Initial render
        display_rows = render_holdings_grid(_prices_data)
        draw_table_in_placeholder(table_placeholder, display_rows)
                
        if display_rows and missing_syms:
            import concurrent.futures
            import threading
            try:
                from streamlit.runtime.scriptrunner import add_script_run_ctx
            except ImportError:
                from streamlit.scriptrunner import add_script_run_ctx

            chunk_size = 30
            sym_chunks = [missing_syms[i:i + chunk_size] for i in range(0, len(missing_syms), chunk_size)]
            
            def _fetch_prices_bg():
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(sym_chunks), 5)) as executor:
                    future_to_chunk = {executor.submit(fetch_prices_with_change, chunk): chunk for chunk in sym_chunks}
                    
                    for future in concurrent.futures.as_completed(future_to_chunk):
                        chunk = future_to_chunk[future]
                        try:
                            data = future.result()
                            st.session_state.holdings_prices_cache.update(data)
                        except Exception:
                            for sym in chunk:
                                st.session_state.holdings_prices_cache[sym] = {"price": 0, "pct_change": 0}
                        
                        # Update global unrealized P&L metric
                        try:
                            if hasattr(st.session_state, "_unreal_metric_placeholder"):
                                _raw = get_holdings(st.session_state._current_uid)
                                _missing = False
                                _unreal = 0.0
                                for h in _raw:
                                    _sym = h.get('symbol', '').upper()
                                    _qty = float(h.get('quantity', 0))
                                    _avg = float(h.get('avg_buy_price', 0))
                                    if _qty > 0:
                                        if _sym in st.session_state.holdings_prices_cache:
                                            _cmp = float(st.session_state.holdings_prices_cache[_sym].get('price', 0))
                                            if _cmp > 0: _unreal += (_cmp - _avg) * _qty
                                        else:
                                            _missing = True
                                if _missing:
                                    st.session_state._unreal_metric_placeholder.metric("Unrealized P&L (Live)", f"₹{_unreal:+,.4f} ⏳", help="Loading live prices...")
                                else:
                                    st.session_state._unreal_metric_placeholder.metric("Unrealized P&L (Live)", f"₹{_unreal:+,.4f}" if _unreal != 0 else "₹0.0000", help="Prices loaded.")
                        except Exception:
                            pass

                        # Re-render immediately
                        try:
                            updated_rows = render_holdings_grid(st.session_state.holdings_prices_cache)
                            draw_table_in_placeholder(table_placeholder, updated_rows)
                        except Exception:
                            pass
            
            bg_thread = threading.Thread(target=_fetch_prices_bg, daemon=True)
            add_script_run_ctx(bg_thread)
            bg_thread.start()

            if ca_mode:
                with st.expander("📋 CA Event Log"):
                    try:
                        resp = requests.get(
                            f"{API_BASE}/holdings/ca-events/{selected_user['id']}",
                            headers={"Authorization": f"Bearer {st.session_state.token}"}
                        )
                        resp.raise_for_status()
                        ev_log = pd.DataFrame(resp.json())
                        if not ev_log.empty:
                            st.dataframe(ev_log, width="stretch")
                        else:
                            st.info("No corporate actions applied yet.")
                    except Exception as e:
                        st.error(f"Failed to load event log: {e}")
    # 👈 NEW: Reconciliation Result UI (interactive diff tables)
   # ── Holdings Reconciliation Results ────────────────────────
    st.divider()
    if f"reconciliation_success_msg_{_uid}" in st.session_state:
        st.success(st.session_state.pop(f"reconciliation_success_msg_{_uid}"))
    elif "reconciliation_success_msg" in st.session_state:
        st.success(st.session_state.pop("reconciliation_success_msg"))
    _recon_diff = st.session_state.get(f"last_reconciliation_diff_{_uid}")
    if _recon_diff:
        render_reconciliation_results(
            user_id=_uid,
            token=st.session_state.token,
            diff=_recon_diff
        )
        st.markdown("---")
    else:
        st.info(
            "💡 **No holdings reconciliation yet.** "
            "Upload a broker holdings file in the **Upload & Manage** tab to compare."
        )
    
    st.divider()
    with st.expander("✏️ Rename a Stock (Custom Name)"):
        all_rows = st.session_state.get("sm_grid_data") or []
        if all_rows:
            name_options = {
                r["isin"]: f"{r.get('user_custom_name') or r['standard_name']} ({r['isin']})"
                for r in all_rows if r.get("isin")
            }
            if name_options:
                selected_label = st.selectbox("Select stock", list(name_options.values()), key="rename_select")
                selected_isin = [k for k, v in name_options.items() if v == selected_label][0]
                current_custom = next((r.get("user_custom_name", "") for r in all_rows if r["isin"] == selected_isin), "")
                new_name = st.text_input("Custom name", value=current_custom, key="rename_input")
                if st.button("💾 Save Name", key="save_name"):
                    try:
                        rename_stock(selected_isin, new_name)
                        st.session_state.pop("sm_grid_data", None)
                        st.success("Custom name updated")
                        st.rerun()
                    except Exception as e:
                        st.error(str(e))
                if st.button("✖ Clear Custom Name", key="clear_name"):
                    try:
                        rename_stock(selected_isin, "")
                        st.session_state.pop("sm_grid_data", None)
                        st.success("Custom name cleared")
                        st.rerun()
                    except Exception as e:
                        st.error(str(e))

    st.divider()
    with st.expander("Unresolved Symbols", expanded=False):
        _unres_key = f"unresolved_{_uid}"
        if st.button("🔄 Refresh Unresolved", key="unres_refresh_btn"):
            st.session_state.pop(_unres_key, None)
        if _unres_key not in st.session_state or st.session_state[_unres_key] is None:
            try:
                st.session_state[_unres_key] = requests.get(
                    f"{API_BASE}/stock-master/unresolved-holdings/{selected_user['id']}",
                    headers={"Authorization": f"Bearer {st.session_state.token}"}
                ).json()
            except Exception:
                st.session_state[_unres_key] = []
        unresolved = st.session_state.get(_unres_key) or []

        if not unresolved:
            st.success("All symbols resolved!")
        else:
            st.warning(f"{len(unresolved)} unresolved holding(s)")
            udf = pd.DataFrame(unresolved)
            st.dataframe(udf[["symbol", "company_name", "quantity"]], width="stretch")

            _nse_sym_key = f"nse_symbols_{_uid}"
            if _nse_sym_key not in st.session_state:
                try:
                    st.session_state[_nse_sym_key] = requests.get(
                        f"{API_BASE}/nse-equity-master/symbols",
                        headers={"Authorization": f"Bearer {st.session_state.token}"}
                    ).json()
                except Exception:
                    st.session_state[_nse_sym_key] = []
            nse_symbols = st.session_state.get(_nse_sym_key) or []
            if not isinstance(nse_symbols, list):
                nse_symbols = []
            nse_options = [f"{s.get('symbol', 'N/A')} - {s.get('company_name', 'N/A')} ({s.get('isin', 'N/A')})" for s in nse_symbols if isinstance(s, dict)]
            nse_options.insert(0, "Custom ISIN (Enter below)")

            with st.form("manual_link_form"):
                sel_sym = st.selectbox("Symbol to link", udf["symbol"].tolist())
                sel_broker = st.selectbox("Broker", ["5paisa", "Zerodha", "IIFL", "Manual"])
                sel_nse = st.selectbox("Search NSE DB (select to auto-fetch ISIN)", nse_options)
                isin_input = st.text_input("ISIN (e.g., INE001A01036, or leave blank if selected above)").strip().upper()
                submit = st.form_submit_button("🔗 Link")
                if submit:
                    final_isin = isin_input
                    if not final_isin and sel_nse != "Custom ISIN (Enter below)":
                        final_isin = sel_nse.split("(")[-1].replace(")", "").strip()
                    
                    if final_isin:
                        try:
                            res = requests.post(
                                f"{API_BASE}/stock-master/link",
                                params={"user_id": selected_user["id"], "raw_symbol": sel_sym,
                                        "broker": sel_broker, "isin": final_isin},
                                headers={"Authorization": f"Bearer {st.session_state.token}"}
                            )
                            res.raise_for_status()
                            st.success(f"Linked {sel_sym} to {final_isin}")
                            st.session_state.pop("sm_grid_data", None)
                            st.session_state.pop(f"unresolved_{_uid}", None)
                            st.session_state.pop(f"resolved_mappings_{_uid}", None)
                            st.rerun()
                        except Exception as e:
                            st.error(str(e))
                    else:
                        st.error("Please provide an ISIN or select from the NSE DB.")

    st.divider()
    with st.expander("Resolved Symbols / Mappings", expanded=False):
        _res_key = f"resolved_mappings_{_uid}"
        if st.button("🔄 Refresh Resolved", key="res_refresh_btn"):
            st.session_state.pop(_res_key, None)
        if _res_key not in st.session_state or st.session_state[_res_key] is None:
            try:
                st.session_state[_res_key] = requests.get(
                    f"{API_BASE}/stock-master/resolved-mappings/{selected_user['id']}",
                    headers={"Authorization": f"Bearer {st.session_state.token}"}
                ).json()
            except Exception:
                st.session_state[_res_key] = []
        resolved = st.session_state.get(_res_key) or []
        if resolved:
            rdf = pd.DataFrame(resolved)
            edited_rdf = st.data_editor(
                rdf,
                column_config={
                    "mapping_id": None, # hide
                    "broker": st.column_config.TextColumn("Broker", disabled=True),
                    "raw_symbol": st.column_config.TextColumn("Raw Symbol", disabled=True),
                    "isin": st.column_config.TextColumn("Mapped ISIN"),
                    "standard_name": st.column_config.TextColumn("Standard Name", disabled=True),
                    "canonical_symbol": st.column_config.TextColumn("Canonical"),
                },
                hide_index=True,
                key="editor_resolved",
                use_container_width=True
            )
            if st.button("💾 Save Mapping Changes", key="save_mappings_btn"):
                changed = 0
                for idx, row in edited_rdf.iterrows():
                    orig_isin = str(rdf.iloc[idx]["isin"] or "").strip().upper()
                    new_isin = str(row["isin"] or "").strip().upper()
                    orig_canon = str(rdf.iloc[idx]["canonical_symbol"] or "").strip().upper()
                    new_canon = str(row["canonical_symbol"] or "").strip().upper()
                    if new_isin and (orig_isin != new_isin or (new_canon and orig_canon != new_canon)):
                        try:
                            req_params = {
                                "user_id": selected_user["id"],
                                "raw_symbol": row["raw_symbol"],
                                "broker": row["broker"],
                                "isin": new_isin,
                            }
                            if new_canon and new_canon != orig_canon:
                                req_params["canonical_symbol"] = new_canon
                            res = requests.post(
                                f"{API_BASE}/stock-master/link",
                                params=req_params,
                                headers={"Authorization": f"Bearer {st.session_state.token}"}
                            )
                            res.raise_for_status()
                            changed += 1
                        except Exception as e:
                            st.error(f"Failed to update {row['raw_symbol']}: {str(e)}")
                if changed > 0:
                    st.success(f"Updated {changed} mappings.")
                    st.session_state.pop("sm_grid_data", None)
                    st.session_state.pop(_res_key, None)
                    st.session_state.pop(f"unresolved_{_uid}", None)
                    st.rerun()
        else:
            st.info("No resolved mappings yet.")

    st.divider()
    st.subheader("📋 Corporate Actions")

    with st.expander("📋 Full Corporate Actions Table & Manual Entry", expanded=False):
        _ca_actions_key = f"corp_actions_{_uid}"
        _ca_btn_col1, _ca_btn_col2, _ca_btn_col3 = st.columns(3)
        if _ca_btn_col1.button("🌱 Seed from Transactions", key="ca_seed"):
            with st.spinner("Seeding..."):
                try:
                    res = seed_corp_actions(selected_user["id"])
                    st.success(f"Inserted {res['inserted']}, skipped {res['skipped']}")
                    st.session_state.pop(_ca_actions_key, None)
                except Exception as e:
                    st.error(str(e))
        if _ca_btn_col2.button("📡 Sync from NSE", key="ca_nse"):
            with st.spinner("Fetching from NSE..."):
                try:
                    res = sync_nse_corp_actions(selected_user["id"])
                    db_c = res.get('db_copied', 0)
                    ins_c = res.get('inserted', 0)
                    fetch_c = res.get('fetched', 0)
                    st.success(f"Sync complete: {ins_c} new events inserted, {db_c} reused from DB, {fetch_c} stocks queried.")
                    st.session_state.pop(_ca_actions_key, None)
                except Exception as e:
                    st.error(str(e))
        if _ca_btn_col3.button("🔄 Refresh", key="ca_refresh"):
            st.session_state.pop(_ca_actions_key, None)

        ca_actions_data = _lazy(_ca_actions_key, get_corp_actions, selected_user["id"])
        if ca_actions_data:
            _ca_df = pd.DataFrame(ca_actions_data)
            disp_cols = ["ex_date", "symbol", "action_type", "company_name", "target_symbol", "target_isin", "cost_split_pct", "source", "notes"]
            available_cols = [c for c in disp_cols if c in _ca_df.columns]
            _ca_disp = _ca_df[available_cols].copy()
            col_rename = {
                "ex_date": "Ex-Date", "symbol": "Symbol", "action_type": "Type",
                "company_name": "Company", "target_symbol": "Target Sym",
                "target_isin": "Target ISIN", "cost_split_pct": "Cost Split %",
                "source": "Source", "notes": "Notes"
            }
            _ca_disp.rename(columns=col_rename, inplace=True)
            st.dataframe(_ca_disp, width="stretch")
        else:
            st.info("No corporate actions found.")

        # Section: Configure Demerger / Merger Allotments
        spinoff_actions = [
            a for a in (ca_actions_data or [])
            if a.get("action_type") in ("DEMERGER", "MERGER")
        ]
        if spinoff_actions:
            st.markdown("---")
            st.markdown("##### ⚙️ Configure Demerger / Merger Spinoff Allotment")
            st.caption(
                "Map the newly formed child stock (Symbol & ISIN) and cost split percentage. "
                "This automatically adjusts parent holding cost and credits the new spinoff shares."
            )
            with st.form("resolve_ca_form"):
                ca_options = {
                    f"{a.get('symbol')} - {a.get('action_type')} on {a.get('ex_date')} ({str(a.get('notes') or '')[:40]}) [ID:{a.get('id')}]": a
                    for a in spinoff_actions
                }
                sel_ca_label = st.selectbox("Select Action to Configure", list(ca_options.keys()))
                sel_action = ca_options[sel_ca_label]

                rc1, rc2, rc3 = st.columns(3)
                with rc1:
                    def_target_sym = sel_action.get("target_symbol") or ""
                    in_target_sym = st.text_input("Target Stock Symbol (e.g. ITCHOTELS)", value=def_target_sym).strip().upper()
                with rc2:
                    def_target_isin = sel_action.get("target_isin") or ""
                    in_target_isin = st.text_input("Target ISIN (e.g. INE073A01034)", value=def_target_isin).strip().upper()
                with rc3:
                    def_cost_pct = float(sel_action.get("cost_split_pct") or 0.0) * 100.0
                    in_cost_pct = st.number_input("Cost Split % to Child (e.g. 5.0 for 5%)", min_value=0.0, max_value=100.0, value=float(def_cost_pct), step=0.5)

                apply_all = st.checkbox("Apply to All Users on Server (Recommended for market-wide spinoffs)", value=True)

                if st.form_submit_button("🔗 Save Allotment Configuration", type="primary"):
                    if not in_target_sym or not in_target_isin:
                        st.error("Please provide both Target Symbol and Target ISIN.")
                    else:
                        try:
                            res_ca = resolve_corp_action(
                                user_id=selected_user["id"],
                                ca_id=sel_action["id"],
                                target_symbol=in_target_sym,
                                target_isin=in_target_isin,
                                cost_split_pct=in_cost_pct / 100.0,
                                apply_to_all_users=apply_all,
                            )
                            if res_ca.get("status") == "success":
                                st.success(res_ca.get("message", "Updated successfully!"))
                                st.session_state.pop(_ca_actions_key, None)
                                st.session_state.pop(f"ca_aware_{selected_user['id']}", None)
                                st.session_state.pop(f"corp_actions_{selected_user['id']}", None)
                                st.rerun()
                            else:
                                st.error(f"Failed to update: {res_ca.get('error')}")
                        except Exception as err:
                            st.error(f"Error: {err}")

        st.markdown("---")
        st.markdown("##### ➕ Add Corporate Action Manually")
        with st.form("ca_form"):
            fcol1, fcol2 = st.columns(2)
            with fcol1:
                ca_sym = st.text_input("Symbol").strip().upper()
                ca_type = st.selectbox("Type", ["BONUS", "SPLIT", "DIVIDEND", "DEMERGER", "MERGER", "BUYBACK", "TRANSFER", "OTHER"])
                ca_ex = st.date_input("Ex-Date")
            with fcol2:
                ca_detail = st.text_input("Details (e.g. ratio '1:1', dividend '15.0', or buyback price)")
                ca_comp = st.text_input("Company Name (Optional)")
                ca_notes = st.text_input("Notes (Optional)")
            if st.form_submit_button("➕ Save Corporate Action"):
                if not ca_sym:
                    st.error("Please enter a valid stock symbol.")
                else:
                    try:
                        action_details = {}
                        actual_price = None
                        if ca_type in ["BONUS", "SPLIT"]:
                            action_details = {"ratio": ca_detail} if ca_detail else {}
                        elif ca_type == "DIVIDEND":
                            try:
                                amt = float(ca_detail)
                                action_details = {"amount_per_share": amt}
                            except (ValueError, TypeError):
                                action_details = {"amount_notes": ca_detail} if ca_detail else {}
                        elif ca_type == "BUYBACK":
                            try:
                                actual_price = float(ca_detail)
                                action_details = {"buyback_price": actual_price}
                            except (ValueError, TypeError):
                                action_details = {"buyback_notes": ca_detail} if ca_detail else {}
                        else:
                            action_details = {"notes": ca_detail} if ca_detail else {}

                        payload = {
                            "symbol": ca_sym,
                            "action_type": ca_type,
                            "ex_date": str(ca_ex),
                            "action_details": action_details,
                            "company_name": ca_comp or ca_sym,
                            "notes": ca_notes or ""
                        }
                        if actual_price is not None:
                            payload["actual_tendered_price"] = actual_price

                        result = add_manual_corp_action(selected_user["id"], payload)
                        if "error" in result:
                            err_msg = str(result["error"])
                            if any(k in err_msg.lower() for k in ["duplicate", "already exists", "1062", "unique"]):
                                st.warning("⚠️ Entry already exists.")
                            else:
                                st.error(err_msg)
                        else:
                            st.success(f"Added {ca_type} for {ca_sym}!")
                            st.session_state.pop(_ca_actions_key, None)
                            st.rerun()
                    except Exception as e:
                        st.error(str(e))

    st.divider()
    st.subheader("🚀 IPO Master Directory")

    with st.expander("🚀 Full IPO Master Table & Manual Entry", expanded=False):
        _ipo_cache_key = "ipo_master_list"
        _ipo_btn_col1, _ipo_btn_col2 = st.columns([1, 1])
        if _ipo_btn_col1.button("📡 Sync / Seed IPOs", key="ipo_sync"):
            with st.spinner("Downloading recent NSE IPOs & seeding 10-year historical list..."):
                try:
                    sync_res = sync_ipos()
                    ins_c = sync_res.get("inserted", 0)
                    upd_c = sync_res.get("updated", 0)
                    tot_c = sync_res.get("total", 0)
                    st.success(f"IPO sync complete: {ins_c} inserted, {upd_c} updated, {tot_c} total processed.")
                    st.session_state.pop(_ipo_cache_key, None)
                except Exception as e:
                    st.error(str(e))
        if _ipo_btn_col2.button("🔄 Refresh", key="ipo_refresh"):
            st.session_state.pop(_ipo_cache_key, None)

        # Search filter
        ipo_search_q = st.text_input("🔍 Search IPO by Symbol, Company Name, or ISIN", key="ipo_search_filter").strip()

        # Fetch list
        try:
            if ipo_search_q:
                ipo_data_resp = get_ipos(query=ipo_search_q, limit=200)
            else:
                if _ipo_cache_key not in st.session_state or st.session_state[_ipo_cache_key] is None:
                    st.session_state[_ipo_cache_key] = get_ipos(limit=200)
                ipo_data_resp = st.session_state[_ipo_cache_key]
            ipos_list = ipo_data_resp.get("ipos", []) if isinstance(ipo_data_resp, dict) else []
            total_ipos = ipo_data_resp.get("total", len(ipos_list)) if isinstance(ipo_data_resp, dict) else len(ipos_list)

            if ipos_list:
                st.caption(f"Showing {len(ipos_list)} of {total_ipos} IPO listings in database.")
                _ipo_df = pd.DataFrame(ipos_list)
                _ipo_df = _ipo_df[["symbol", "company_name", "isin", "listing_date", "issue_price", "lot_size", "issue_type"]]
                _ipo_df.columns = ["Symbol", "Company Name", "ISIN", "Listing Date", "Issue Price (₹)", "Lot Size", "Type"]
                st.dataframe(_ipo_df, width="stretch", hide_index=True)
            else:
                st.info("No matching IPO listings found.")
        except Exception as e:
            st.error(f"Error fetching IPO list: {e}")

        st.markdown("---")
        st.markdown("##### ➕ Add / Update IPO Manually")
        with st.form("ipo_manual_form"):
            ip_col1, ip_col2 = st.columns(2)
            with ip_col1:
                ipo_sym = st.text_input("Symbol (e.g. SWIGGY, IRCTC)").strip().upper()
                ipo_ldate = st.date_input("Listing Date")
                ipo_price = st.number_input("Issue Price (₹)", min_value=0.0, step=1.0, value=100.0)
            with ip_col2:
                ipo_cname = st.text_input("Company Name").strip()
                ipo_isin = st.text_input("ISIN (e.g. INE00H001014, 12 chars)").strip().upper()
                ipo_lotsize = st.number_input("Lot Size", min_value=1, step=1, value=1)

            if st.form_submit_button("➕ Save IPO Listing"):
                if not ipo_sym:
                    st.error("Please enter a valid stock symbol.")
                else:
                    try:
                        payload = {
                            "symbol": ipo_sym,
                            "company_name": ipo_cname or ipo_sym,
                            "isin": ipo_isin,
                            "listing_date": str(ipo_ldate),
                            "issue_price": float(ipo_price),
                            "lot_size": int(ipo_lotsize),
                            "issue_type": "IPO",
                        }
                        res = add_manual_ipo(payload)
                        if res.get("status") == "success":
                            st.success(f"✅ Saved IPO for {ipo_sym} ({res.get('listing_date')}, ₹{res.get('issue_price'):.2f})!")
                            st.session_state.pop(_ipo_cache_key, None)
                            st.rerun()
                        else:
                            st.error(res.get("message", "Failed to save IPO listing."))
                    except Exception as e:
                        st.error(str(e))

    st.divider()
    st.subheader("🔁 Corporate Actions — FY Snapshot")
    
    fy_list_ca = get_fy_list(current_year=date.today().year, years_back=10)
    fy_options_ca = [fy["fy_label"] for fy in fy_list_ca]
    
    ca_fy_col1, ca_fy_col2, ca_fy_col3 = st.columns([1.1, 2.0, 1.4])
    with ca_fy_col1:
        sel_fy_ca = st.selectbox("Select FY (Corporate Actions)", fy_options_ca, index=1 if len(fy_options_ca) > 1 else 0)
    with ca_fy_col2:
        sel_ca_types = st.multiselect(
            "Filter by Type", 
            ["DIVIDEND", "BONUS", "SPLIT", "DEMERGER", "MERGER", "RIGHTS", "TRANSFER", "BUYBACK", "ANNOUNCEMENT", "OTHER"],
            default=["DIVIDEND", "BONUS"]
        )
    with ca_fy_col3:
        search_stock_ca = st.text_input("🔍 Filter by Stock / Symbol", placeholder="e.g. IDEA, INDIGRID…", key=f"ca_stock_search_{_uid}")
        
    # ── Column & Category Guide Dropdown ────────────────────────
    with st.expander("📖 Category & Column Guide — Corporate Actions & Announcements Explained", expanded=False):
        st.markdown(r"""
### 🏷️ 1. Corporate Action Categories Explained

| Category | Full Meaning | What It Includes & Real-World Examples | How It Impacts You |
|---|---|---|---|
| **DIVIDEND** | Cash Dividend Distribution | Interim, Final, and Special dividends paid out in cash per share (e.g. `₹10.0 Per Share`). | Cash directly credited to your linked bank account. In F&O, dividends $\ge$ 2% of stock price trigger strike price adjustments. |
| **BONUS** | Bonus Share Issue | Free additional shares allotted to shareholders in a fixed ratio (e.g. `1:1`, `2:1`). | Increases your share quantity while reducing average acquisition price proportionally; total investment value stays same on ex-date. |
| **SPLIT** | Stock Split / Sub-division | Sub-division of existing face value into smaller units (e.g. from ₹10 to ₹2 or ₹1). | Increases total share count and liquidity without altering equity capital. Ex-date price adjusts by the split ratio. |
| **RIGHTS** | Rights Issue | An offer to existing shareholders to purchase extra shares at a discounted issue price in a set ratio (e.g. `19:295 @ Premium Rs 205/-`). | Gives you Rights Entitlements (RE) in demat which you can either apply to subscribe or sell/renounce in the secondary market. |
| **BUYBACK** | Share Repurchase | Company buying back its own shares from shareholders at a premium tender price (e.g. `Buyback @ ₹1,800`). | You can tender shares during the buyback window for tax-exempt or preferential capital return. |
| **DEMERGER** | Business Spin-off | Separation of a business division/subsidiary into an independent listed company (e.g. ITC Hotels demerger from ITC). | You receive new shares of the spun-off company based on the demerger ratio, and acquisition cost is split between both companies. |
| **MERGER** | Amalgamation / Absorption | Consolidation of two entities into one company (e.g. HDFC Ltd into HDFC Bank). | Shares of the absorbed company are swapped into shares of the surviving entity at the approved swap ratio. |
| **ANNOUNCEMENT** | Corporate Filings & Earnings | **📊 Financial / Quarterly Results:** Unaudited/audited quarterly balance sheets, net profits, and revenues.<br>**🗓️ Board Meetings:** Intimations of upcoming board meetings to consider dividends, fundraising, or results.<br>**👥 AGM / EGM:** Notices of Annual / Extra-ordinary General Meetings.<br>**📑 Investor Presentations / Concalls:** Post-earnings presentations and conference call transcripts.<br>**📰 Press Releases & Regulatory Disclosures:** Major contracts, regulatory approvals, or management changes. | Critical for tracking fundamental company performance, volatility events before earnings, and strategic direction. |
| **TRANSFER** | Depository Transfer | Shares transferred between demat accounts, off-market transfers, or broker ledger reallocations. | Moves shares into or out of your holdings without a market trade. |
| **OTHER** | Trust Distributions & Special Events | • **Trust Distributions (InvITs / REITs):** Cash distributions consisting of Interest payment, Return of Capital, and Dividend (e.g. IndiGrid Trust `₹4.12 per unit`).<br>• **Capital Reduction:** Restructuring or write-off of accumulated capital.<br>• **Warrant / Debenture Conversions:** Conversion of FCCBs or warrants into equity. | Informational tracking for tax filing (taxable interest vs non-taxable capital repayment) and trust cash flows. |

---

### 📋 2. Table Columns Explained

| Column | Meaning & How to Read |
|---|---|
| **Ex-Date** | **The Cutoff Date:** The date on or after which the stock trades without the benefit of the corporate action. You must buy before this date to be eligible. |
| **Symbol** | Official **NSE Trading Symbol** (e.g. `IDEA`, `ITC`, `INDIGRID`). |
| **Type** | Normalized category (`DIVIDEND`, `BONUS`, `SPLIT`, `ANNOUNCEMENT`, etc.). |
| **Company** | Full corporate entity name as registered on the stock exchange. |
| **Amount (Notes)** | **Detailed action particulars:**<br>• For **Dividends:** Exact cash amount per share (e.g. `₹2.5 Per Share`).<br>• For **Bonus / Splits / Rights:** Allotment ratio and issue details (e.g. `Ratio: 1:1`, `Price: ₹205`).<br>• For **Announcements:** Specific subtype (e.g. `📊 Financial / Quarterly Results — Q2 Results approved`).<br>• For **InvIT / REITs:** Breakdown of Interest, Dividend, and Capital Repayment components. |
| **Source** | Origin of the data record (`nse_api`, `nse_announcements`, or `transaction_file`). |
        """)

    if st.button("🔄 Refresh FY Corporate Actions", key="ca_fy_refresh"):
        st.session_state.pop(f"corp_actions_fy_{_uid}_{sel_fy_ca}_{'-'.join(sel_ca_types)}", None)
        
    fy_map_ca = {fy["fy_label"]: fy for fy in fy_list_ca}
    ca_start_date = fy_map_ca[sel_fy_ca]["start_date"]
    ca_end_date = fy_map_ca[sel_fy_ca]["end_date"]
    
    _ca_fy_key = f"corp_actions_fy_{_uid}_{sel_fy_ca}_{'-'.join(sel_ca_types)}"
    
    if sel_ca_types:
        ca_fy_data = _lazy(_ca_fy_key, get_corp_actions_fy, selected_user["id"], ca_start_date, ca_end_date, sel_ca_types)
        if ca_fy_data:
            _ca_fy_df = pd.DataFrame(ca_fy_data)
            
            def _fmt_details(x):
                if isinstance(x, dict):
                    sub = x.get("announcement_type") or x.get("other_type")
                    raw = str(x.get("raw") or x.get("description") or "").strip()
                    parts = []
                    if "amount_per_share" in x:
                        parts.append(f"₹{x['amount_per_share']} Per Share")
                    if "ratio" in x:
                        parts.append(f"Ratio: {x['ratio']}")
                    if "buyback_price" in x:
                        parts.append(f"Buyback @ ₹{x['buyback_price']}")
                    if "rights_price" in x:
                        parts.append(f"Price: ₹{x['rights_price']}")

                    if sub and raw:
                        if parts:
                            return f"{sub} ({', '.join(parts)}) — {raw}"
                        return f"{sub} — {raw}"
                    elif sub:
                        if parts:
                            return f"{sub} ({', '.join(parts)})"
                        return sub
                    elif parts:
                        if raw and raw not in parts[0]:
                            return f"{', '.join(parts)} — {raw}"
                        return ", ".join(parts)
                    elif raw:
                        return raw
                    return str(x)
                return str(x)
                
            _ca_fy_df["Amount (Notes)"] = _ca_fy_df["action_details"].apply(_fmt_details)
            _ca_fy_df = _ca_fy_df[["ex_date", "symbol", "action_type", "company_name", "Amount (Notes)", "source"]]
            _ca_fy_df.columns = ["Ex-Date", "Symbol", "Type", "Company", "Amount (Notes)", "Source"]

            # Filter by Stock / Symbol if specified
            if search_stock_ca:
                q = search_stock_ca.strip().lower()
                _ca_fy_df = _ca_fy_df[
                    _ca_fy_df["Symbol"].astype(str).str.lower().str.contains(q, na=False) |
                    _ca_fy_df["Company"].astype(str).str.lower().str.contains(q, na=False)
                ]

            if not _ca_fy_df.empty:
                st.dataframe(_ca_fy_df, width="stretch")
            else:
                st.info(f"No corporate actions found matching '{search_stock_ca}'.")
            
            missing_bb = [ca for ca in ca_fy_data if ca.get("action_type") == "BUYBACK" and ca.get("action_details", {}).get("buyback_price_missing", False)]
            if missing_bb:
                st.markdown("### ⚠️ Fix Missing Buyback Prices")
                st.caption("Some buybacks are missing their price (NSE didn't provide it). Please enter them below so validation can work accurately.")
                bb_options = {f"{ca['symbol']} (Ex: {ca['ex_date']})": ca for ca in missing_bb}
                sel_bb_key = st.selectbox("Select Corporate Action", list(bb_options.keys()))
                sel_bb = bb_options[sel_bb_key]
                new_price = st.number_input("Enter Buyback Price (₹ per share)", min_value=0.01, step=1.0)
                if st.button("Save Price"):
                    try:
                        update_corp_action_price(selected_user["id"], sel_bb["id"], new_price)
                        st.success(f"Saved price ₹{new_price} for {sel_bb['symbol']}!")
                        st.session_state.pop(_ca_fy_key, None)
                        st.rerun()
                    except Exception as e:
                        st.error(f"Failed to update: {e}")
        else:
            st.info("No corporate actions found for the selected criteria.")
    else:
        st.warning("Please select at least one action type.")

