import streamlit as st
import pandas as pd
from datetime import datetime

st.set_page_config(page_title="Dividend Validation", layout="wide")

import frontend.api_client as api_client
import requests


def init_state(user_id):
    if 'div_manual_mappings' not in st.session_state:
        try:
            res = requests.get(f"{api_client.API_BASE}/dividend-validation/mappings/{user_id}")
            st.session_state.div_manual_mappings = res.json() if res.status_code == 200 else {}
        except Exception:
            st.session_state.div_manual_mappings = {}
    if 'div_results' not in st.session_state:
        st.session_state.div_results = None
    if 'div_canonical_symbols' not in st.session_state:
        try:
            res = requests.get(f"{api_client.API_BASE}/dividend-validation/canonical-symbols/{user_id}")
            st.session_state.div_canonical_symbols = res.json().get("symbols", []) if res.status_code == 200 else []
        except Exception:
            st.session_state.div_canonical_symbols = []


def run():
    st.title("📊 Validate Bank & AIS Dividends")
    st.markdown(
        "Reconciles broker-derived expected dividends (holdings × corporate actions) against "
        "your Bank statement (net credited) and AIS (gross reported). Buyback proceeds — computed "
        "from your holdings + buyback corporate actions — are subtracted from AIS's gross figure "
        "first, since AIS reports dividend and buyback amounts together."
    )

    query_params = st.query_params
    user_id_str = query_params.get("user_id", None)
    if not user_id_str:
        st.error("No user selected. Please launch this tool from the main application sidebar.")
        return
    user_id = int(user_id_str)

    _user_check = api_client.check_user_exists(user_id)
    if _user_check is not None and _user_check.get("exists") is False:
        st.error(f"User ID {user_id} does not exist or has been deleted. Please launch this tool for a valid user from the main application sidebar.")
        return

    init_state(user_id)

    current_year = datetime.now().year
    fy_options = [f"{y}-{y+1}" for y in range(current_year - 3, current_year + 2)]
    default_fy = f"{current_year-1}-{current_year}" if datetime.now().month < 4 else f"{current_year}-{current_year+1}"

    col1, col2, col3 = st.columns(3)
    with col1:
        st.subheader("1. Setup")
        selected_fy = st.selectbox("Financial Year", fy_options, index=fy_options.index(default_fy) if default_fy in fy_options else 0)
        fy_start_year = int(selected_fy.split('-')[0])
        fy_start = f"{fy_start_year}-04-01"
        fy_end = f"{fy_start_year+1}-03-31"
        
        use_custom_dates = st.checkbox("Use Custom Date Range")
        if use_custom_dates:
            cdates = st.date_input("Select Date Range", value=(datetime.strptime(fy_start, "%Y-%m-%d").date(), datetime.strptime(fy_end, "%Y-%m-%d").date()))
            if len(cdates) == 2:
                fy_start = cdates[0].strftime("%Y-%m-%d")
                fy_end = cdates[1].strftime("%Y-%m-%d")
            else:
                st.warning("Please select both start and end dates.")
            st.caption("⚠️ AIS files do not contain dates. If you use a custom range, the AIS totals will be the sum of the entire uploaded file. Please ensure your AIS file only includes data for your selected range, or the comparison will be incorrect.")

        st.markdown("**TDS Settings**")
        tds_rate = st.number_input("TDS Rate (%)", min_value=0.0, max_value=100.0, value=10.0, step=1.0) / 100.0
        tds_threshold = st.number_input("TDS Threshold (Rs)", min_value=0, value=5000, step=100)

    with col2:
        st.subheader("2. Upload Bank File")
        bank_file = st.file_uploader("Upload Bank Statement (CSV/Excel)", type=['csv', 'xlsx', 'xls'], key="bank_file")

    with col3:
        st.subheader("3. Upload AIS File")
        ais_file = st.file_uploader("Upload AIS Document (CSV/Excel)", type=['csv', 'xlsx', 'xls'], key="ais_file")
        st.caption("⚠️ AIS gross = dividend + buyback combined. We subtract buyback (computed from your holdings + buyback corporate actions) before comparing.")

    st.markdown("---")

    if st.button("🚀 Run Validation", type="primary"):
        with st.spinner("Validating against system holdings..."):
            try:
                results = api_client.validate_dividends(
                    user_id=user_id, fy_start=fy_start, fy_end=fy_end,
                    tds_rate=tds_rate, tds_threshold=tds_threshold,
                    manual_mappings=st.session_state.div_manual_mappings,
                    use_custom_dates=use_custom_dates,
                    bank_file=bank_file, ais_file=ais_file,
                )
                if results.get("status") == "success":
                    st.session_state.div_results = results.get("data")
                    st.success("Validation completed!")
                else:
                    st.error(f"Error: {results}")
            except Exception as e:
                st.error(f"An error occurred: {e}")

    if st.session_state.div_results:
        res = st.session_state.div_results

        # ── Determine which files were used ──────────────────────────────────
        has_bank = res.get("has_bank", False)
        has_ais  = res.get("has_ais",  False)

        if has_bank and has_ais:
            mode_label = "🔀 **Full 3-Way Mode** — Broker data matched against both Bank statement and AIS file."
            mode_color = "info"
        elif has_bank and not has_ais:
            mode_label = "🏦 **Bank-Only Mode** — Broker data matched against Bank statement only. Upload AIS for full reconciliation."
            mode_color = "warning"
        elif not has_bank and has_ais:
            mode_label = "🏛️ **AIS-Only Mode** — Broker data matched against AIS file only. Upload Bank statement for full reconciliation."
            mode_color = "warning"
        else:
            mode_label = "📑 **Broker-Only Mode** — Showing what your broker expects. No Bank or AIS file uploaded — nothing to match against."
            mode_color = "warning"

        if mode_color == "info":
            st.info(mode_label)
        else:
            st.warning(mode_label)

        st.markdown("### 📈 Financial Summary")
        m1, m2, m3, m4, m5, m6 = st.columns(6)
        m1.metric("Total Expected Dividend Gross", f"₹{res.get('total_expected_gross', 0):,.4f}")
        m2.metric("Total Bank Net", f"₹{res.get('total_bank_net', 0):,.4f}")
        m3.metric("Total Bank Gross (+ 10%)", f"₹{(res.get('total_bank_net', 0) * 1.1):,.4f}")
        m4.metric("Total AIS Gross (Raw, incl. buyback)", f"₹{res.get('total_gov_gross_raw', 0):,.4f}")
        ais_gross_minus_buyback = res.get('total_gov_gross_raw', 0) - res.get('total_buyback_deducted', 0)
        m5.metric("Total AIS Gross (Raw, - buyback)", f"₹{ais_gross_minus_buyback:,.4f}")
        m6.metric("Total Buyback Deducted from AIS", f"₹{res.get('total_buyback_deducted', 0):,.4f}")

        st.markdown("### 🔍 Reconciliation Details")

        # ── Build tab list dynamically based on mode ─────────────────────────
        # Each entry: (label, needs_bank, needs_ais)
        ALL_TABS = [
            ("matched_all", "✅ Matched All (Broker+Bank+AIS)", True, True),
            ("matched_bank_only", "⚠️ Broker+Bank (AIS missing)", True, False),
            ("matched_gov_only", "⚠️ Broker+AIS (Bank missing)", False, True),
            ("matched_none_z", "❌ Broker Only (nothing arrived)", False, False),
            ("bank_gov_no_broker", "🆕 Bank+AIS, No Broker CA", True, True),
            ("symbol_mapping", "🗂️ Symbol Mapping & Verification", False, False),
            ("all_broker", "📑 All Broker Entries", False, False),
            ("all_bank", "🏦 All Bank Entries", True, False),
            ("all_gov", "🏛️ All Gov Entries", False, True),
            ("buyback", "💰 Buyback Entries", False, False),
            ("date_wise_bank", "📅 Date-Wise Bank Reconciliation", True, False),
            ("ais_vs_broker_totals", "📊 AIS Gross vs Broker Totals", False, True),
        ]

        def _tab_visible(needs_bank, needs_ais):
            """A tab is shown only if the files it needs were actually uploaded."""
            if needs_bank and not has_bank:
                return False
            if needs_ais and not has_ais:
                return False
            return True

        visible_tabs = [t for t in ALL_TABS if _tab_visible(t[2], t[3])]
        tabs = st.tabs([t[1] for t in visible_tabs])
        tab_map = {t[0]: ui_tab for t, ui_tab in zip(visible_tabs, tabs)}

        if "matched_all" in tab_map:
            with tab_map["matched_all"]:
                df = pd.DataFrame(res.get('matched_all', []))
                if not df.empty:
                    st.dataframe(df.style.apply(lambda x: ['color: #ff4b4b' if x.get('Mismatch Flag') else '' for _ in x], axis=1).format(precision=2), use_container_width=True)
                else:
                    st.info("No perfect matches / no 3-way records yet.")

        if "matched_bank_only" in tab_map:
            with tab_map["matched_bank_only"]:
                df = pd.DataFrame(res.get('matched_bank_only', []))
                if not df.empty:
                    st.dataframe(df.style.format(precision=2), use_container_width=True)
                else:
                    st.info("None.")

        if "matched_gov_only" in tab_map:
            with tab_map["matched_gov_only"]:
                df = pd.DataFrame(res.get('matched_gov_only', []))
                if not df.empty:
                    st.dataframe(df.style.format(precision=2), use_container_width=True)
                else:
                    st.info("None.")

        if "matched_none_z" in tab_map:
            with tab_map["matched_none_z"]:
                df = pd.DataFrame(res.get('matched_none_z', []))
                if not df.empty:
                    st.warning("Broker expects these dividends but neither Bank nor AIS shows them — check for a pending credit or a wrong DPS in the corporate action.")
                    st.dataframe(df.style.format(precision=2), use_container_width=True)
                else:
                    st.info("None — everything the broker expects has arrived somewhere.")

        if "bank_gov_no_broker" in tab_map:
            with tab_map["bank_gov_no_broker"]:
                df = pd.DataFrame(res.get('bank_gov_no_broker', []))
                if not df.empty:
                    st.error("Money confirmed by both Bank and AIS, but no matching corporate action exists in your broker records. Likely a missing/unseeded corporate action — go seed or manually add it in the Corporate Actions tab.")
                    st.dataframe(df.style.format(precision=2), use_container_width=True)
                else:
                    st.info("None — no orphan confirmed credits.")

        if "symbol_mapping" in tab_map:
            with tab_map["symbol_mapping"]:
                st.markdown("#### All Bank + AIS Symbol Resolutions & Overrides")
                st.caption(
                    "Every distinct name seen in this run's Bank/AIS files, how it resolved, and where "
                    "it came from. Unresolved narrations appear at the top. You can assign or override "
                    "any symbol, or choose `<Unmap>` to ignore a narration."
                )
                mdf = pd.DataFrame(res.get('mapping_table', []))
                if not mdf.empty:
                    canonical = st.session_state.get("div_canonical_symbols") or []
                    fallback_active = res.get('active_symbols', [])
                    options_source = canonical if canonical else fallback_active
                    options = ["", "<Unmap>"] + sorted(options_source) if options_source else ["", "<Unmap>"]

                    unresolved_count = len(mdf[mdf["Resolution"] == "unresolved"])
                    if unresolved_count > 0:
                        st.warning(f"⚠️ {unresolved_count} unresolved narration(s) found. Choose a symbol under 'Override To' and click Save.")

                    editable_df = mdf.copy()
                    editable_df["Override To"] = editable_df.apply(
                        lambda r: st.session_state.div_manual_mappings.get(r["Raw Name"], r["Resolved Symbol"]),
                        axis=1
                    )

                    col_config = {
                        "Source": st.column_config.TextColumn("Source", disabled=True),
                        "Raw Name": st.column_config.TextColumn("Raw Name", disabled=True),
                        "Resolved Symbol": st.column_config.TextColumn("Resolved Symbol", disabled=True),
                        "Resolution": st.column_config.TextColumn("Resolution", disabled=True),
                        "Manually Mapped": st.column_config.CheckboxColumn("Manually Mapped", disabled=True),
                        "Override To": st.column_config.SelectboxColumn("Override To", options=options, required=False),
                    }

                    edited_df = st.data_editor(
                        editable_df, hide_index=True, key="mapping_verify_editor",
                        use_container_width=True, column_config=col_config
                    )

                    if st.button("💾 Save Overrides & Rerun", key="save_verify_overrides"):
                        new_mappings = st.session_state.div_manual_mappings.copy()
                        changed = 0
                        for _, row in edited_df.iterrows():
                            override = str(row.get("Override To", "") or "").strip()
                            current = str(row.get("Resolved Symbol", "") or "").strip()
                            existing_override = str(st.session_state.div_manual_mappings.get(row["Raw Name"], "") or "").strip()
                            if override and (override != current or override != existing_override):
                                new_mappings[row["Raw Name"]] = override
                                changed += 1
                        st.session_state.div_manual_mappings = new_mappings
                        if changed == 0:
                            st.info("No overrides changed — pick a different value in 'Override To' first.")
                        else:
                            try:
                                import json
                                requests.post(
                                    f"{api_client.API_BASE}/dividend-validation/mappings",
                                    data={"user_id": user_id, "manual_mappings": json.dumps(new_mappings)},
                                )
                                st.success(f"Saved {changed} override(s)! Click 'Run Validation' again to apply.")
                            except Exception as e:
                                st.error(f"Failed to save overrides: {e}")
                else:
                    st.info("No Bank/AIS files uploaded — nothing to map.")

        if "all_broker" in tab_map:
            with tab_map["all_broker"]:
                broker_dfs = []
                for k in ['matched_all', 'matched_bank_only', 'matched_gov_only', 'matched_none_z']:
                    df_part = pd.DataFrame(res.get(k, []))
                    if not df_part.empty:
                        broker_dfs.append(df_part)
                if broker_dfs:
                    b_df_all = pd.concat(broker_dfs, ignore_index=True)
                    cols_to_show = [c for c in ['Company', 'Ex-Dates', 'Quantity', 'Corp Action DPS', 'Expected Dividend Net'] if c in b_df_all.columns]
                    st.dataframe(b_df_all[cols_to_show].style.format(precision=2), use_container_width=True)
                else:
                    broker_only_df = pd.DataFrame(res.get('matched_none_z', []))
                    if not broker_only_df.empty:
                        cols_to_show = [c for c in ['Company', 'Ex-Dates', 'Quantity', 'Corp Action DPS', 'Expected Dividend Gross', 'Expected Dividend Net'] if c in broker_only_df.columns]
                        st.dataframe(broker_only_df[cols_to_show].style.format(precision=2), use_container_width=True)
                    else:
                        st.info("No broker entries found for this period.")

        if "all_bank" in tab_map:
            with tab_map["all_bank"]:
                bank_dfs = []
                for k in ['matched_all', 'matched_bank_only', 'bank_gov_no_broker', 'unmatched_bank']:
                    df_part = pd.DataFrame(res.get(k, []))
                    if not df_part.empty:
                        if k == 'unmatched_bank':
                            df_part = df_part.rename(columns={
                                'company': 'Company', 'raw_description': 'Bank Narration',
                                'net_amount': 'Bank Net', 'txn_date': 'Bank Date',
                                'row_count': 'Bank Row Count',
                            })
                        bank_dfs.append(df_part)
                if bank_dfs:
                    bank_df_all = pd.concat(bank_dfs, ignore_index=True).fillna("")
                    if 'Bank Row Count' in bank_df_all.columns:
                        merged_rows = bank_df_all[bank_df_all['Bank Row Count'].apply(lambda v: isinstance(v, (int, float)) and v > 1)]
                        if not merged_rows.empty:
                            st.warning(
                                f"⚠️ {len(merged_rows)} compan(ies) show combined amounts from multiple bank rows — "
                                f"check the 'Bank Narration' column (separated by ' | ') to verify each is correct."
                            )
                    if 'Bank Row Count' in bank_df_all.columns:
                        bank_df_all['Bank Row Count'] = pd.to_numeric(bank_df_all['Bank Row Count'], errors='coerce').astype('Int64')
                    cols_to_show = [c for c in ['Company', 'Bank Date', 'Bank Net', 'Bank Row Count', 'Bank Narration'] if c in bank_df_all.columns]
                    st.dataframe(bank_df_all[cols_to_show], use_container_width=True)
                else:
                    st.info("No bank entries.")

        if "all_gov" in tab_map:
            with tab_map["all_gov"]:
                gov_dfs = []
                for k in ['matched_all', 'matched_gov_only', 'bank_gov_no_broker', 'unmatched_gov']:
                    df_part = pd.DataFrame(res.get(k, []))
                    if not df_part.empty:
                        if k == 'unmatched_gov':
                            df_part = df_part.rename(columns={
                                'company': 'Company', 'raw_description': 'AIS Narration',
                                'gross_amount': 'AIS Gross (Raw)',
                                'gross_dividend_only': 'AIS Gross (Dividend-only)',
                                'net_dividend_only': 'AIS Net (Dividend-only)',
                                'buyback_deducted': 'Buyback Deducted',
                            })
                        gov_dfs.append(df_part)
                if gov_dfs:
                    gov_df_all = pd.concat(gov_dfs, ignore_index=True).fillna("")
                    cols_to_show = [c for c in ['Company', 'AIS Gross (Raw)', 'AIS Gross (Dividend-only)', 'AIS Net (Dividend-only)', 'Buyback Deducted', 'AIS Narration'] if c in gov_df_all.columns]
                    st.dataframe(gov_df_all[cols_to_show].style.format(precision=2), use_container_width=True)
                else:
                    st.info("No AIS entries.")

        if "buyback" in tab_map:
            with tab_map["buyback"]:
                st.markdown("#### Buyback Overrides")
                st.caption("For voluntary buybacks, enter the actual quantity you tendered and the effective price you received (if different from announced price).")
                bb = pd.DataFrame(res.get('buyback_details', []))
                if not bb.empty:
                    editable_bb = bb.copy()
                    col_config = {
                        "CA ID": st.column_config.TextColumn("CA ID", disabled=True),
                        "Symbol": st.column_config.TextColumn("Symbol", disabled=True),
                        "Company": st.column_config.TextColumn("Company", disabled=True),
                        "Date": st.column_config.TextColumn("Date", disabled=True),
                        "Qty": st.column_config.NumberColumn("Qty", disabled=True),
                        "Announced Price/Share": st.column_config.NumberColumn("Announced Price/Share", disabled=True, format="%.2f"),
                        "Effective Price/Share (used)": st.column_config.NumberColumn("Effective Price/Share (used)", disabled=True, format="%.2f"),
                        "Value": st.column_config.NumberColumn("Value", disabled=True, format="%.2f"),
                        "Match Type": st.column_config.TextColumn("Match Type", disabled=True),
                        "Tendered Qty (Actual)": st.column_config.NumberColumn("Tendered Qty (Actual)", min_value=0),
                        "Effective Price (Actual)": st.column_config.NumberColumn("Effective Price (Actual)", min_value=0, format="%.2f"),
                    }
                    edited_bb = st.data_editor(
                        editable_bb,
                        hide_index=True,
                        key="buyback_editor",
                        use_container_width=True,
                        column_config=col_config
                    )
                    if st.button("💾 Save Buyback Overrides & Rerun"):
                        overrides = []
                        for idx, row in edited_bb.iterrows():
                            ca_id = row.get("CA ID")
                            t_qty = row.get("Tendered Qty (Actual)")
                            t_price = row.get("Effective Price (Actual)")
                            if ca_id and pd.notnull(t_qty):
                                overrides.append({
                                    "ca_id": ca_id,
                                    "qty": float(t_qty),
                                    "price": float(t_price) if pd.notnull(t_price) else None
                                })
                        if overrides:
                            try:
                                import json
                                requests.post(
                                    f"{api_client.API_BASE}/dividend-validation/buyback-override",
                                    data={"user_id": user_id, "overrides": json.dumps(overrides)},
                                )
                                st.success("Overrides saved! Click 'Run Validation' again to apply.")
                            except Exception as e:
                                st.error(f"Failed to save overrides: {e}")
                        else:
                            st.info("No tender quantities entered.")
                    st.metric("Total Buyback Value (sum of table)", f"₹{bb['Value'].sum():,.4f}")
                    st.caption("Compare this total against 'Total Buyback Deducted from AIS' in the Financial Summary above — they should match.")
                else:
                    st.info("No buyback events detected for this FY.")

        if "date_wise_bank" in tab_map:
            with tab_map["date_wise_bank"]:
                st.markdown("#### Date-Wise Bank Reconciliation")
                if res.get('date_wise_bank'):
                    df = pd.DataFrame(res['date_wise_bank'])
                    if not df.empty:
                        st.dataframe(df.style.apply(lambda x: ['color: #ff4b4b' if x.get('Mismatch Flag') else '' for _ in x], axis=1).format(precision=2), use_container_width=True)
                    else:
                        st.info("No records.")
                else:
                    st.info("No date-wise bank records found for this period.")

        if "ais_vs_broker_totals" in tab_map:
            with tab_map["ais_vs_broker_totals"]:
                st.markdown("#### AIS Gross vs Broker Totals")
                if res.get('ais_vs_broker_totals'):
                    df = pd.DataFrame(res['ais_vs_broker_totals'])
                    if not df.empty:
                        st.dataframe(df.style.format(precision=2), use_container_width=True)
                    else:
                        st.info("No records.")
                else:
                    st.info("No AIS records found for this period.")

if __name__ == "__main__":
    run()