"""
Holdings Reconciliation UI Components
========================================
Separate UI module for Holdings Reconciliation (like ledger_ui, wishlist_ui).
Components:
  1. Upload UI (for Tab 1 - Upload & Manage)
  2. Result UI (for Tab 2 - Holdings / Stock Master)
"""
import streamlit as st
import pandas as pd
import json
import requests

API_BASE = "http://127.0.0.1:8001/api/v1"


def _clear_user_cache(uid: int):
    """Purges all cached data keys in Streamlit session state so holdings refresh immediately in one go."""
    uid_str = str(uid)
    keys_to_pop = []
    for k in list(st.session_state.keys()):
        if f"_{uid_str}" in k or k.endswith(f"_{uid_str}"):
            if any(x in k for x in [
                "stats_", "pfiles_", "holdings_", "ca_aware_", "unresolved_",
                "resolved_mappings_", "stale_fno_", "adj_hist_", "pending_adj_stored_",
                "corp_actions_fy_"
            ]):
                keys_to_pop.append(k)
        if any(x in k for x in ["txn_data_fy_", "pnl_data_fy_", "intraday_data_fy_"]):
            keys_to_pop.append(k)
            
    generic_keys = [
        "sm_grid_data", "fno_pos_data", "fno_pos_last_loaded", 
        "txn_data", "fno_txn_data", "_unreal_rows", "_total_unrealized", 
        "_unreal_last_fetch", "fno_pnl_data", "cc_analysis_data", 
        "be_positions", "_harvest_price_map"
    ]
    for k in generic_keys:
        if k in st.session_state:
            keys_to_pop.append(k)
            
    for k in set(keys_to_pop):
        st.session_state.pop(k, None)


def render_holdings_upload_section(user_id: int, token: str):
    """
    Renders the Holdings Upload section in Tab 1 (Upload & Manage).
    Parallel to Equity Upload and F&O Upload.
    
    Stores reconciliation diff in: st.session_state.last_reconciliation_diff
    """
    with st.expander("🏦 Holdings Upload (for Reconciliation)", expanded=False):
        st.caption(
            "Upload your broker's holdings/portfolio statement (CSV or Excel) "
            "to compare with your transaction-derived holdings."
        )
        
        # Broker selector
        broker = st.selectbox(
            "Select Broker (Holdings)",
            ["5paisa", "IIFL", "Zerodha"],
            key="holdings_broker_select",
            help="Choose the broker where these holdings are held"
        )
        
        # Info about file format
        if broker == "Zerodha":
            st.info("📌 **Download path:** Console → Portfolio → Positions (export as CSV)")
        elif broker == "IIFL":
            st.info("📌 **Download path:** Backoffice → Portfolio Summary (Excel) OR CDSL CAS Statement")
        elif broker == "5paisa":
            st.info("📌 **Download path:** Portfolio → Holdings Report (Excel)")
        
        # File uploader
        uploaded_file = st.file_uploader(
            "Choose holdings file (.csv / .xlsx / .xls)",
            type=["csv", "xlsx", "xls"],
            key="holdings_file_uploader",
            help="Upload your broker's holdings statement. Supported: Zerodha, IIFL, 5paisa"
        )
        
        # Upload button
        if st.button(
            "▶ Upload & Compare Holdings",
            type="primary",
            disabled=(uploaded_file is None),
            key="holdings_upload_btn",
            help="Upload and compare with your transaction-derived holdings"
        ):
            with st.spinner("📡 Uploading and analyzing holdings..."):
                try:
                    files = {"file": (uploaded_file.name, uploaded_file.getvalue())}
                    data = {"user_id": user_id, "broker": broker}
                    headers = {"Authorization": f"Bearer {token}"}

                    resp = requests.post(
                        f"{API_BASE}/holdings/reconcile/upload",
                        files=files,
                        data=data,
                        headers=headers,
                    )
                    resp.raise_for_status()
                    result = resp.json()

                    if result.get("status") == "success":
                        # Save diff to session state scoped by user_id for Tab 2 to display
                        st.session_state[f"last_reconciliation_diff_{user_id}"] = result.get("diff", {})
                        st.session_state[f"holdings_broker_detected_{user_id}"] = result.get("broker_detected", broker)
                        st.session_state[f"holdings_reconciliation_active_{user_id}"] = True
                        st.session_state.pop(f"corrections_extra_{user_id}", None)
                        st.session_state.pop(f"corrections_missing_{user_id}", None)
                        st.session_state.pop(f"corrections_qty_diff_{user_id}", None)

                        date_check = result.get("date_check") or result.get("diff", {}).get("date_check", {})
                        if date_check.get("status") == "NO_TRANSACTIONS":
                            st.warning(
                                f"⚠️ Holdings uploaded, but **no transactions** exist for this user yet!\n"
                                f"Broker: {result.get('broker_detected', 'Unknown')} | File: {result.get('file_name', '')}\n"
                                f"Please upload equity transaction files in the Equity Upload section."
                            )
                        elif date_check.get("status") == "DATE_GAP":
                            st.warning(
                                f"ℹ️ Holdings uploaded. Statement date is **{date_check.get('holding_date')}**, "
                                f"while latest trade is **{date_check.get('latest_txn_date')}** ({date_check.get('gap_days')} days gap)."
                            )
                        else:
                            st.success(
                                f"✅ Holdings uploaded successfully!\n"
                                f"Broker: {result.get('broker_detected', 'Unknown')}\n"
                                f"File: {result.get('file_name', '')}"
                            )
                        st.info("Go to the **Holdings / Stock Master** tab to review matching results.")
                        st.rerun()
                    else:
                        st.error(f"❌ Upload failed: {result.get('message', 'Unknown error')}")
                except Exception as e:
                    err_msg = str(e)
                    if hasattr(e, "response") and e.response is not None:
                        try:
                            err_msg = e.response.json().get("detail", err_msg)
                        except Exception:
                            pass
                    st.error(f"❌ Upload error: {err_msg}")


def render_reconciliation_results(user_id: int, token: str, diff: dict):
    """
    Renders the Holdings Reconciliation Results in Tab 2 (Holdings / Stock Master).
    Called after holdings file is uploaded.
    
    Shows:
      - Matched holdings (no action needed)
      - Extra holdings (in broker, not in transactions) → user picks source
      - Missing holdings (in transactions, not in broker) → user confirms action
    """
    if diff is None:
        return False  # No diff to display
        
    try:
        res = requests.get(f"{API_BASE}/holdings/canonical-symbols")
        st.session_state.all_canonical_symbols = res.json().get("symbols", []) if res.status_code == 200 else []
    except:
        st.session_state.all_canonical_symbols = []
            
    extra_symbols_list = []
    extra_isin_map = {}
    if diff.get("extra"):
        extra_symbols_list = sorted(list(set([item["symbol"] for item in diff["extra"]])))
        extra_isin_map = {item["symbol"]: item.get("isin", "") for item in diff["extra"]}

    missing_symbols_list = []
    if diff.get("missing"):
        missing_symbols_list = sorted(list(set([item["symbol"] for item in diff["missing"]])))

    comparison_date_str = diff.get("comparison_date", "")
    default_action_date = None
    if comparison_date_str:
        try:
            from datetime import datetime as dt
            default_action_date = dt.strptime(comparison_date_str, "%Y-%m-%d").date()
        except Exception:
            default_action_date = None
    
    st.markdown("---")
    # Date validation notice
    date_check = diff.get("date_check", {})
    if date_check:
        dc_status = date_check.get("status")
        if dc_status == "NO_TRANSACTIONS":
            st.warning(
                "⚠️ **No Transactions Uploaded**: This user has no equity transactions in the database. "
                "All broker holdings will appear as 'Extra in Broker'. Please upload your trade reports in Tab 1 (Upload & Manage)."
            )
        elif dc_status == "HISTORICAL_BEFORE_TRADES":
            st.info(
                f"💡 **Opening Holdings / Historical Notice**: Your holdings statement is dated **{date_check.get('holding_date')}**, "
                f"while your earliest recorded trade is **{date_check.get('earliest_txn_date')}**. "
                f"The extra items below represent **opening holdings or IPO allotments acquired prior to your tradebook start date**. "
                f"Confirming them will record their initial buy/IPO transactions into your portfolio."
            )
        elif dc_status == "DATE_GAP":
            summary_preview = diff.get("summary", {})
            has_discrepancy = (summary_preview.get("total_extra", 0) > 0 or summary_preview.get("total_missing", 0) > 0)
            if has_discrepancy:
                st.info(
                    f"ℹ️ **Date Notice**: Broker statement is dated **{date_check.get('holding_date')}**, "
                    f"while your latest uploaded trade is **{date_check.get('latest_txn_date')}** "
                    f"(**{date_check.get('gap_days')} days gap**). "
                    f"If you executed any trades between these dates, upload your latest trade report to resolve discrepancies. "
                    f"If you made no trades during these days, you can review the items below."
                )

    # Summary metrics
    summary = diff.get("summary", {})
    tot_matched = summary.get("total_matched", 0)
    tot_aliases = summary.get("total_aliases", len(diff.get("alias_mismatches", [])))
    tot_qty_diff = summary.get("total_qty_mismatches", len(diff.get("quantity_mismatches", [])))
    tot_extra = summary.get("total_extra", 0)
    tot_missing = summary.get("total_missing", 0)

    num_cols = 6 if (tot_aliases > 0 or tot_qty_diff > 0) else 4
    cols = st.columns(num_cols)
    c_idx = 0
    cols[c_idx].metric("✅ Matched", tot_matched, help="Holdings match broker statement")
    c_idx += 1
    if tot_aliases > 0 or tot_qty_diff > 0:
        cols[c_idx].metric("🔗 Symbol Aliases", tot_aliases, help="Same stock under different name/ticker")
        c_idx += 1
        cols[c_idx].metric("⚠️ Qty Variance", tot_qty_diff, help="Recognized stock with quantity difference")
        c_idx += 1
    cols[c_idx].metric("❌ Extra in Broker", tot_extra, help="Broker has these, you don't record")
    c_idx += 1
    cols[c_idx].metric("❌ Missing from Broker", tot_missing, help="You record these, broker doesn't show")
    c_idx += 1
    cols[c_idx].metric("📅 As of", diff.get("comparison_date", "—"))

    with st.container(border=True):
        st.markdown("**📌 Shares with no dated record — provisional lots**")
        st.caption(
            "Creates buy lots only for quantity nothing else explains, using the broker's average cost and the latest "
            "date the statements allow (never today). Each lot is marked 'date unverified' and is replaced "
            "automatically when a tradebook, broker lot report or demat record arrives. Upload older holdings "
            "statements first: the oldest statement showing a stock sets its date."
        )
        if st.button("⚡ Create / refresh provisional lots", key=f"prov_lots_btn_{user_id}"):
            with st.spinner("Rebuilding provisional lots..."):
                try:
                    r = requests.post(
                        f"{API_BASE}/reconciliation/provisional-lots",
                        data={
                            "user_id": user_id,
                            "broker": st.session_state.get(f"holdings_broker_detected_{user_id}", "Zerodha"),
                        },
                        headers={"Authorization": f"Bearer {token}"}, timeout=600,
                    )
                    r.raise_for_status()
                    res = r.json()
                    (st.success if res.get("status") == "success" else st.error)(res.get("message", ""))
                    if res.get("created"):
                        st.dataframe(pd.DataFrame(res["created"]), hide_index=True, width="stretch")
                    if res.get("skipped"):
                        st.caption("Not created — a record is needed:")
                        st.dataframe(pd.DataFrame(res["skipped"]), hide_index=True, width="stretch")
                    _clear_user_cache(user_id)
                    st.info("Re-upload this holdings statement to see the refreshed comparison.")
                except Exception as e:
                    st.error(f"Provisional lots failed: {e}")

    st.divider()
    
    # ── MATCHED HOLDINGS (collapsible, read-only) ──
    matched = diff.get("matched", [])
    with st.expander(f"✅ Matched Holdings ({len(matched)}) — No action needed"):
        if matched:
            matched_df = pd.DataFrame(matched)
            matched_df = matched_df[["symbol", "isin", "broker_qty", "your_qty", "status"]].copy()
            matched_df.columns = ["Symbol", "ISIN", "Broker Qty", "Your Qty", "Status"]
            st.dataframe(matched_df, width="stretch", hide_index=True)
        else:
            st.info("No matched holdings.")
    
    st.divider()

    # ── ALIAS MISMATCHES (One-Click Link) ──
    aliases = diff.get("alias_mismatches", [])
    corrections_aliases = []
    if aliases:
        st.subheader(f"🔗 Detected Symbol Aliases ({len(aliases)}) — Review & Link")
        st.caption(
            "These stocks were found in both your broker statement and your tradebook under slightly different symbols or company names. "
            "Confirm the link to automatically align them."
        )
        for i, al in enumerate(aliases):
            b_sym = al.get("broker_symbol", "")
            y_sym = al.get("your_symbol", "")
            b_isin = al.get("broker_isin", "")
            qty = al.get("broker_qty", 0)
            avg_cost = al.get("avg_cost", 0)
            canon = al.get("canonical_symbol", b_sym)
            isin = al.get("isin", b_isin)

            with st.container(border=True):
                col_a, col_b, col_c = st.columns([3, 2, 2])
                col_a.markdown(f"**Broker:** `{b_sym}` ({b_isin or 'No ISIN'}) ↔ **Books:** `{y_sym}`")
                col_b.caption(f"Quantity: **{qty:.0f} shares** @ ₹{avg_cost:.2f}")

                link_checked = col_c.checkbox(
                    f"Link {y_sym} ➔ {canon}",
                    value=bool(al.get("match_score", 0) >= 1.0),
                    key=f"alias_chk_{user_id}_{i}",
                )
                if link_checked:
                    corrections_aliases.append({
                        "symbol": canon,
                        "broker_symbol": b_sym,
                        "your_symbol": y_sym,
                        "canonical_symbol": canon,
                        "isin": isin,
                        "quantity": qty,
                        "source": "LINK_ALIAS",
                        "price": avg_cost,
                        "broker": st.session_state.get(f"holdings_broker_detected_{user_id}", "Broker"),
                    })
        st.divider()

    # Always reset per-user staged corrections before rendering so empty buckets never carry stale rows
    st.session_state[f"corrections_qty_diff_{user_id}"] = []
    st.session_state[f"corrections_extra_{user_id}"] = []
    st.session_state[f"corrections_missing_{user_id}"] = []

    # ── QUANTITY DIFFERENCES ON RECOGNIZED STOCKS ──
    qty_mismatches = diff.get("quantity_mismatches", [])
    corrections_qty_diff = []
    if qty_mismatches:
        st.subheader(f"⚠️ Quantity Differences on Recognized Stocks ({len(qty_mismatches)})")
        st.caption(
            "These stocks match your records, but your tradebook quantity differs from the broker statement. "
            "Check if an intermediate buy, sell, or corporate action is unrecorded."
        )
        qty_df_rows = []
        for q in qty_mismatches:
            diff_qty = q.get("difference", 0)
            diff_label = f"+{diff_qty:.0f}" if diff_qty > 0 else f"{diff_qty:.0f}"
            qty_df_rows.append({
                "Symbol": q.get("symbol"),
                "ISIN": q.get("isin"),
                "Your Books Qty": q.get("your_qty"),
                "Broker Qty": q.get("broker_qty"),
                "Difference": diff_label,
                "Broker Avg Cost": f"₹{q.get('avg_cost', 0):.2f}",
                "Status": "Broker has more (Check Buy)" if diff_qty > 0 else "Broker has less (Check Sell)"
            })
        st.dataframe(pd.DataFrame(qty_df_rows), width="stretch", hide_index=True)

        st.caption("⚙️ **Resolve Quantity Differences**: Select what happened to align your books with the broker:")
        for i, q in enumerate(qty_mismatches):
            diff_qty = q.get("difference", 0)
            abs_diff = abs(diff_qty)
            is_broker_less = diff_qty < 0
            sym = q.get("symbol", "")
            isin_val = q.get("isin", "")

            badge = f"🔻 Broker has {abs_diff:.0f} FEWER shares" if is_broker_less else f"🔺 Broker has {abs_diff:.0f} MORE shares"
            with st.expander(
                f"**{sym}** ({isin_val or '—'}) — {badge} (Books: {q.get('your_qty', 0):.0f} vs Broker: {q.get('broker_qty', 0):.0f})",
                expanded=True
            ):
                if is_broker_less:
                    # Books has MORE, Broker has LESS -> need to reduce books (Sell / Transfer Out / Ignore)
                    col1, col2 = st.columns(2)
                    action = col1.selectbox(
                        "What happened to these shares?",
                        [
                            "Sell (unrecorded sale)",
                            "Transfer Out (inter-demat)",
                            "Ignore (settlement / timing difference)"
                        ],
                        index=2,
                        key=f"qty_diff_act_{user_id}_{i}",
                        help="Defaults to Ignore so unconfirmed reductions are never auto-sold; choose Sell or Transfer Out explicitly if shares actually left."
                    )
                    default_px = float(q.get("market_price", 0)) or float(q.get("avg_cost", 0)) or 0.0
                    col1b, col2b = st.columns(2)
                    price_input = col1b.number_input(
                        "Exit Price (₹) if sold",
                        value=default_px,
                        step=1.0,
                        key=f"qty_diff_px_{user_id}_{i}",
                        help="Sale price per share (defaults to broker's market/avg price)"
                    )
                    date_input = col2b.date_input(
                        "Sell Date",
                        value=None,
                        key=f"qty_diff_dt_{user_id}_{i}",
                        help="Real date of sale/transfer",
                    )
                    note_input = st.text_input(
                        "Note (Optional)",
                        value=f"Quantity reconciliation adjustment (-{abs_diff:.0f} shares)",
                        key=f"qty_diff_note_{user_id}_{i}"
                    )
                    action_code = "SELL" if "Sell" in action else ("TRANSFER_OUT" if "Transfer" in action else "IGNORE")

                else:
                    # Books has LESS, Broker has MORE -> need to increase books (Buy / Bonus / Split / Transfer In / Ignore)
                    col1, col2 = st.columns(2)
                    action = col1.selectbox(
                        "How were these extra shares acquired?",
                        [
                            "Manual Buy (unrecorded purchase)",
                            "Bonus (free shares)",
                            "Split (stock split)",
                            "Transfer In (inter-demat)",
                            "Ignore (settlement / timing difference)"
                        ],
                        index=4,
                        key=f"qty_diff_act_{user_id}_{i}",
                        help="Select how these shares were acquired"
                    )
                    default_px = float(q.get("avg_cost", 0)) or float(q.get("market_price", 0)) or 0.0
                    col1b, col2b = st.columns(2)
                    price_input = col1b.number_input(
                        "Entry Price (₹) if bought",
                        value=default_px,
                        step=1.0,
                        key=f"qty_diff_px_{user_id}_{i}",
                        help="Purchase price per share"
                    )
                    date_input = col2b.date_input(
                        "Buy Date",
                        value=None,
                        key=f"qty_diff_dt_{user_id}_{i}",
                        help="Real date of purchase/corporate action",
                    )
                    note_input = st.text_input(
                        "Note (Optional)",
                        value=f"Quantity reconciliation adjustment (+{abs_diff:.0f} shares)",
                        key=f"qty_diff_note_{user_id}_{i}"
                    )
                    if "Buy" in action:
                        action_code = "MANUAL_BUY"
                    elif "Bonus" in action:
                        action_code = "BONUS"
                    elif "Split" in action:
                        action_code = "SPLIT"
                    elif "Transfer" in action:
                        action_code = "TRANSFER"
                    else:
                        action_code = "IGNORE"

                corrections_qty_diff.append({
                    "symbol": sym,
                    "isin": isin_val,
                    "quantity": abs_diff,
                    "source": action_code,
                    "price": price_input,
                    "date": str(date_input),
                    "note": note_input,
                    "type": "qty_diff",
                })
        st.session_state[f"corrections_qty_diff_{user_id}"] = corrections_qty_diff
        st.divider()
    
    # ── EXTRA IN BROKER (Action Required) ──
    extra = diff.get("extra", [])
    corrections_extra = []
    
    if extra:
        st.subheader(f"❌ Extra in Broker ({len(extra)}) — Confirm Source")
        st.caption(
            "These holdings exist in your broker account but not in your transaction history. "
            "Select where these came from:"
        )
        
        for i, item in enumerate(extra):
            is_ipo = item.get("is_ipo", False)
            ipo_details = item.get("ipo_details", {})
            is_adverse = item.get("is_adverse_fno", False)
            adverse_details = item.get("adverse_fno_details", {})

            badge = ""
            if is_adverse:
                badge = " 🛡️ [Adverse F&O Settlement Detected]"
            elif is_ipo:
                badge = " 💡 [IPO Detected]"

            with st.expander(
                f"**{item['symbol']}** ({item['isin'] or '—'}) — {item['difference']:.0f} shares @ ₹{item.get('avg_cost', 0):.4f}{badge}",
                expanded=(i == 0 or is_ipo or is_adverse)
            ):
                if is_adverse and adverse_details:
                    st.warning(
                        f"🛡️ **Adverse F&O Physical Settlement Detected**: **{item['symbol']}**\n\n"
                        f"• **Contract**: `{adverse_details.get('instrument_type')} (Expiry: {adverse_details.get('expiry_date')})`  \n"
                        f"• **Strike Price / Settlement**: `₹{adverse_details.get('suggested_price', 0):.2f}`  \n"
                        f"• **Action Required**: `{adverse_details.get('trade_type', 'BUY')} {adverse_details.get('quantity', item['difference']):.0f} shares`  \n"
                        f"• **F&O Loss Booked**: `₹{abs(adverse_details.get('fno_loss', 0)):,.2f}`  \n\n"
                        f"*Broker tradebook CSV omitted this physical delivery. "
                        f"Values and note are pre-filled below. Click 'Confirm Corrections' to automatically record this delivery trade.*"
                    )
                elif is_ipo and ipo_details:
                    st.info(
                        f"💡 **Detected as IPO Allotment**: **{ipo_details.get('company_name', item['symbol'])}**\n\n"
                        f"• **Listing Date**: `{ipo_details.get('listing_date')}`  \n"
                        f"• **Issue Price**: `₹{ipo_details.get('issue_price', 0):.2f}`  \n"
                        f"• **Lot Size**: `{ipo_details.get('lot_size', 1)}`  \n\n"
                        f"*Values are pre-filled below. Click 'Confirm Corrections' to automatically record this IPO transaction.*"
                    )

                col1, col2 = st.columns(2)
                
                source_options = [
                    "Adverse F&O (Physical Settlement)",
                    "IPO (Initial Public Offering)",
                    "Bonus (Free shares)",
                    "Split (Stock split)",
                    "Merger",
                    "Demerger",
                    "Transfer (Inter-demat)",
                    "Manual Buy (Unrecorded purchase)",
                    "Other",
                    "Ignore (No action)"
                ]
                if is_adverse:
                    default_idx = 0
                elif is_ipo:
                    default_idx = 1
                else:
                    default_idx = 7
                source = col1.selectbox(
                    "How did you get this holding?",
                    source_options,
                    index=default_idx,
                    key=f"extra_source_{user_id}_{i}",
                    help="Select the source of this holding"
                )
                
                broker_cost = float(item.get("avg_cost", 0)) or 0.0
                if is_adverse and adverse_details.get("suggested_price"):
                    default_price = float(adverse_details["suggested_price"])
                elif is_ipo:
                    default_price = broker_cost if broker_cost > 0 else float(ipo_details.get("issue_price", 0.0))
                else:
                    default_price = broker_cost

                col1b, col2b = st.columns(2)
                price_input = col1b.number_input(
                    "Entry Price (₹)",
                    value=default_price,
                    step=1.0,
                    key=f"extra_price_{user_id}_{i}",
                    help="Price at which you acquired this (if applicable)"
                )

                ipo_dt = None
                if is_ipo and ipo_details.get("listing_date"):
                    try:
                        from datetime import datetime as _dt
                        ipo_dt = _dt.strptime(str(ipo_details["listing_date"])[:10], "%Y-%m-%d").date()
                    except Exception:
                        pass

                adv_dt = None
                if is_adverse and adverse_details.get("expiry_date"):
                    try:
                        from datetime import datetime as _dt
                        adv_dt = _dt.strptime(str(adverse_details["expiry_date"])[:10], "%Y-%m-%d").date()
                    except Exception:
                        pass

                act_date = adv_dt or ipo_dt
                date_input = col2b.date_input(
                    "Buy Date",
                    value=act_date,
                    key=f"extra_date_{user_id}_{i}",
                    help="Actual acquisition date, e.g. from your CAS/2018 statement, IPO listing date, or F&O expiry",
                )
                
                default_note = ""
                if is_adverse and adverse_details.get("default_note"):
                    default_note = adverse_details["default_note"]

                note_input = st.text_input(
                    "Note (Optional)",
                    value=default_note,
                    key=f"extra_note_{user_id}_{i}",
                    help="Enter date or any important details you want to remember"
                )
                
                # --- SYMBOL MAPPING UI ---
                st.markdown("---")
                st.caption("Or map this symbol if it's the same as an existing holding:")
                col_map1, col_map2 = st.columns([3, 1])
                # Provide missing symbols first, then all canonical symbols
                canon_pool = [s for s in st.session_state.all_canonical_symbols if s not in missing_symbols_list]
                combined_options = [""] + missing_symbols_list + canon_pool
                link_canonical = col_map1.selectbox("Link to Missing or Canonical Ticker", options=combined_options, key=f"extra_link_{user_id}_{i}")
                if col_map2.button("Save Mapping", key=f"extra_map_btn_{user_id}_{i}", use_container_width=True):
                    if link_canonical:
                        with st.spinner("Saving mapping..."):
                            current_broker = st.session_state.get(f"holdings_broker_detected_{user_id}", "Zerodha")
                            try:
                                res = requests.post(
                                    f"{API_BASE}/holdings/map_symbol",
                                    data={
                                        "user_id": user_id,
                                        "broker": current_broker,
                                        "broker_symbol": item["symbol"],
                                        "canonical_symbol": link_canonical,
                                        "isin": item.get("isin", "")
                                    },
                                    headers={"Authorization": f"Bearer {token}"}
                                )
                                res.raise_for_status()
                                st.success(res.json().get("message", "Mapped! Re-upload file to refresh."))
                                _clear_user_cache(user_id)
                            except Exception as e:
                                err_msg = str(e)
                                if hasattr(e, "response") and e.response is not None:
                                    try:
                                        err_msg = e.response.json().get("detail", err_msg)
                                    except Exception: pass
                                st.error(f"Failed to map symbol: {err_msg}")
                    else:
                        st.error("Please enter a canonical symbol.")
                # -------------------------
                
                # Map display name to API name
                source_map = {
                    "Adverse F&O (Physical Settlement)": "ADVERSE_FNO",
                    "IPO (Initial Public Offering)": "IPO",
                    "Bonus (Free shares)": "BONUS",
                    "Split (Stock split)": "SPLIT",
                    "Merger": "MERGER",
                    "Demerger": "DEMERGER",
                    "Transfer (Inter-demat)": "TRANSFER",
                    "Manual Buy (Unrecorded purchase)": "MANUAL_BUY",
                    "Other": "OTHER",
                    "Ignore (No action)": "IGNORE"
                }
                
                corrections_extra.append({
                    "symbol": item["symbol"],
                    "isin": item["isin"],
                    "quantity": item["difference"],
                    "source": source_map.get(source, source),
                    "price": price_input,
                    "date": str(date_input),
                    "note": note_input,
                    "type": "extra",
                })
        
        st.session_state[f"corrections_extra_{user_id}"] = corrections_extra
    else:
        st.session_state[f"corrections_extra_{user_id}"] = []
        st.success("✅ No extra holdings found.")
    
    st.divider()
    
    # ── MISSING FROM BROKER (Action Required) ──
    missing = diff.get("missing", [])
    corrections_missing = []
    
    if missing:
        st.subheader(f"❌ Missing from Broker ({len(missing)}) — Confirm Ownership")
        st.caption(
            "These holdings are in your transaction history but not in your broker statement. "
            "Defaults to Ignore so unconfirmed items are never auto-sold."
        )
        
        for i, item in enumerate(missing):
            with st.expander(
                f"**{item['symbol']}** ({item['isin'] or '—'}) — {item['difference']:.0f} shares",
                expanded=(i == 0)
            ):
                col1, col2 = st.columns(2)
                
                action = col1.selectbox(
                    "What happened?",
                    [
                        "Sell (unrecorded sale)",
                        "Transfer Out (inter-demat)",
                        "Broker Error (stale statement)",
                        "Rights Entitlement (-RE)",
                        "Other",
                        "Ignore (skip / future tradebook)"
                    ],
                    index=5,
                    key=f"missing_action_{user_id}_{i}",
                    help="Defaults to Ignore so missing holdings are not sold at placeholder prices unless explicitly confirmed."
                )
                
                col1b, col2b = st.columns(2)
                price_input = col1b.number_input(
                    "Exit Price (₹) if sold",
                    value=0.0,
                    step=1.0,
                    key=f"missing_price_{user_id}_{i}",
                    help="Price at which you sold (if applicable)"
                )
                
                date_input = col2b.date_input(
                    "Sell Date",
                    value=None,
                    key=f"missing_date_{user_id}_{i}",
                    help="Actual sale date",
                )
                
                note_input = st.text_input(
                    "Note (Optional)",
                    value="",
                    key=f"missing_note_{user_id}_{i}",
                    help="Enter any important details you want to remember"
                )
                
                # --- SYMBOL MAPPING UI ---
                st.markdown("---")
                st.caption("Or map this if your broker uses a different name:")
                col_map1, col_map2 = st.columns([3, 1])
                link_broker = col_map1.selectbox("Broker's Symbol", options=[""] + extra_symbols_list, key=f"missing_link_{user_id}_{i}")
                if col_map2.button("Save Mapping", key=f"missing_map_btn_{user_id}_{i}", use_container_width=True):
                    if link_broker:
                        with st.spinner("Saving mapping..."):
                            current_broker = st.session_state.get(f"holdings_broker_detected_{user_id}", "Zerodha")
                            b_isin = extra_isin_map.get(link_broker, "") or item.get("isin", "")
                            try:
                                res = requests.post(
                                    f"{API_BASE}/holdings/map_symbol",
                                    data={
                                        "user_id": user_id,
                                        "broker": current_broker,
                                        "broker_symbol": link_broker,
                                        "canonical_symbol": item["symbol"],
                                        "isin": b_isin
                                    },
                                    headers={"Authorization": f"Bearer {token}"}
                                )
                                res.raise_for_status()
                                st.success(res.json().get("message", "Mapped! Re-upload file to refresh."))
                                _clear_user_cache(user_id)
                            except Exception as e:
                                err_msg = str(e)
                                if hasattr(e, "response") and e.response is not None:
                                    try:
                                        err_msg = e.response.json().get("detail", err_msg)
                                    except Exception: pass
                                st.error(f"Failed to map symbol: {err_msg}")
                    else:
                        st.error("Please enter the broker's symbol.")
                # -------------------------
                
                action_map = {
                    "Sell (unrecorded sale)": "SELL",
                    "Transfer Out (inter-demat)": "TRANSFER",
                    "Broker Error (stale statement)": "IGNORE",
                    "Rights Entitlement (-RE)": "RIGHTS",
                    "Other": "OTHER",
                    "Ignore (skip / future tradebook)": "IGNORE"
                }
                
                corrections_missing.append({
                    "symbol": item["symbol"],
                    "isin": item["isin"],
                    "quantity": item["difference"],
                    "source": action_map.get(action, action),
                    "price": price_input,
                    "date": str(date_input),
                    "note": note_input,
                    "type": "missing",
                })
        
        st.session_state[f"corrections_missing_{user_id}"] = corrections_missing
    else:
        st.session_state[f"corrections_missing_{user_id}"] = []
        st.success("✅ No missing holdings found.")
    
    st.divider()
    
    # ── APPLY CORRECTIONS BUTTON ──
    if extra or missing or corrections_aliases or qty_mismatches:
        if st.button(
            "✅ Apply Corrections & Rebuild Holdings",
            type="primary",
            key=f"apply_reconciliation_btn_{user_id}",
            help="Submit corrections and rebuild holdings/P&L"
        ):
            # Merge corrections
            all_corrections = (
                corrections_aliases +
                st.session_state.get(f"corrections_extra_{user_id}", []) +
                st.session_state.get(f"corrections_missing_{user_id}", []) +
                st.session_state.get(f"corrections_qty_diff_{user_id}", [])
            )
            
            # Filter out ignored actions
            corrections_to_apply = [
                {
                    "symbol": c["symbol"],
                    "isin": c.get("isin", ""),
                    "quantity": c["quantity"],
                    "source": c["source"],
                    "price": c.get("price", 0),
                    "date": c.get("date", ""),
                    "note": c.get("note", ""),
                    "broker": c.get("broker", ""),
                    "broker_symbol": c.get("broker_symbol", ""),
                    "your_symbol": c.get("your_symbol", ""),
                    "canonical_symbol": c.get("canonical_symbol", ""),
                }
                for c in all_corrections
                if c["source"] not in ("IGNORE", "OTHER")
            ]
            
            if corrections_to_apply:
                with st.spinner("⚙️ Applying corrections and rebuilding holdings..."):
                    try:
                        resp = requests.post(
                            f"{API_BASE}/holdings/reconcile/apply",
                            data={
                                "user_id": user_id,
                                "corrections": json.dumps(corrections_to_apply),
                            },
                            headers={"Authorization": f"Bearer {token}"},
                        )
                        resp.raise_for_status()
                        result = resp.json()
                        
                        if result.get("status") in ("success", "partial"):
                            st.success(f"✅ {result.get('message', 'Corrections applied!')}")
                            
                            # Show actions taken
                            actions = result.get("actions_taken", [])
                            if actions:
                                with st.expander("📋 Actions Applied", expanded=True):
                                    action_df = pd.DataFrame(actions)
                                    st.dataframe(action_df, width="stretch", hide_index=True)
                            
                            # Show errors if any
                            errors = result.get("errors", [])
                            if errors:
                                st.warning("⚠️ Some errors occurred:")
                                for err in errors:
                                    st.caption(f"• {err}")
                            
                            # Purge all stale holdings & grid caches so the page immediately reflects the new IPO stocks in one go
                            _clear_user_cache(user_id)

                            # Clear session and show next steps
                            for _k in [
                                f"last_reconciliation_diff_{user_id}",
                                f"holdings_reconciliation_active_{user_id}",
                                f"corrections_extra_{user_id}",
                                f"corrections_missing_{user_id}",
                                f"corrections_qty_diff_{user_id}",
                                "last_reconciliation_diff",
                                "holdings_reconciliation_active",
                                "corrections_extra",
                                "corrections_missing",
                                "corrections_qty_diff",
                            ]:
                                st.session_state.pop(_k, None)
                            st.session_state[f"reconciliation_success_msg_{user_id}"] = (
                                f"✅ {result.get('message', 'Corrections applied!')} "
                                "Holdings and Stock Master rebuilt in one go."
                            )
                            st.rerun()
                        else:
                            st.error(result.get("message", "Failed to apply corrections."))
                    except Exception as e:
                        st.error(f"❌ Error: {e}")
            else:
                st.warning("⚠️ No corrections to apply (all marked as 'Ignore' or 'Other').")
    
    st.markdown("---")
    return True  # Diff was displayed