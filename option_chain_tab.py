import streamlit as st
import pandas as pd
from datetime import datetime, timedelta
import sys
import os
import re

# Ensure we can import from backend
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.append(parent_dir)

try:
    from backend.auth_manager import get_client
    from backend.database import engine
except ImportError:
    st.error("Backend modules not found")

def get_lot_size(nse_symbol, expiry_date=None):
    try:
        from backend.services.scrip_master_db import get_lot_size_for_expiry
        lot, _ = get_lot_size_for_expiry(nse_symbol, expiry_date=expiry_date, min_dte_days=0)
        if lot > 0:
            return lot
    except Exception:
        pass
    return 0

def render_option_chain_tab(scrip_code, nse_symbol, matched_name):
    st.markdown(f"### ⛓️ Option Chain: {matched_name}")
    
    client = get_client()
    if not client:
        st.error("Could not connect to 5paisa client.")
        return

    # 1. Try live 5paisa expiry first
    exp_resp = client.get_expiry("N", nse_symbol)
    
    if not exp_resp or exp_resp.get("Status") != 0 or not exp_resp.get("Expiry"):
        # 5paisa returned no data — check DB to distinguish "offline" from "not F&O"
        try:
            from sqlalchemy import text
            db_query = text("""
                SELECT DISTINCT expiry, lot_size
                FROM scrip_master_cache
                WHERE exch = 'N' AND exch_type = 'D'
                  AND symbol_root = :sym
                  AND expiry >= CURDATE()
                ORDER BY expiry ASC
                LIMIT 6
            """)
            df_fno = pd.read_sql(db_query, con=engine, params={"sym": nse_symbol})
            if df_fno.empty:
                st.info(f"Derivatives (F&O) are not available for {nse_symbol}.")
                return
            else:
                # F&O eligible but broker is offline
                lot_size_db = int(df_fno['lot_size'].iloc[0]) if 'lot_size' in df_fno.columns and not pd.isna(df_fno['lot_size'].iloc[0]) else 0
                lot_text = f" | Lot Size: **{lot_size_db}**" if lot_size_db > 0 else ""
                expiry_list = ", ".join([str(e)[:10] for e in df_fno['expiry'].tolist()])
                st.warning(
                    f"⚠️ **Live option chain unavailable** — 5paisa broker connection offline or token expired.\n\n"
                    f"**{nse_symbol}** IS F&O eligible{lot_text}.\n\n"
                    f"📅 Available expiries (from DB): `{expiry_list}`\n\n"
                    f"Reconnect to 5paisa to view live strikes and LTPs."
                )
                return
        except Exception as db_err:
            st.info(f"Derivatives (F&O) are not available for {nse_symbol}. (DB check failed: {db_err})")
            return
        
    banner_slot = st.empty()

    expiries_data = exp_resp.get("Expiry", [])
    
    def _parse_expiry_ms(date_str):
        match = re.search(r'\d+', str(date_str))
        return int(match.group()) if match else None

    # Map of readable date -> timestamp
    expiry_map = {}
    for exp in expiries_data:
        ts = _parse_expiry_ms(exp.get("ExpiryDate", ""))
        if ts:
            dt = datetime.fromtimestamp(ts / 1000)
            readable = dt.strftime("%d %b %Y")
            if readable not in expiry_map:
                expiry_map[readable] = ts

    expiry_options = list(expiry_map.keys())
    if not expiry_options:
        banner_slot.success(f"F&O Enabled for {nse_symbol}.")
        st.warning("No valid expiry dates found.")
        return
        
    selected_expiry_str = st.selectbox("Select Expiry Date", expiry_options)
    selected_ts = expiry_map[selected_expiry_str]
    selected_exp_ymd = datetime.fromtimestamp(selected_ts / 1000).strftime("%Y-%m-%d")

    lot_size = get_lot_size(nse_symbol, expiry_date=selected_exp_ymd)
    lot_size_text = f" | Lot Size: **{lot_size}** ({selected_expiry_str})" if lot_size > 0 else ""
    banner_slot.success(f"F&O Enabled for {nse_symbol}{lot_size_text}. Select an expiry date below to view the option chain.")
    
    if st.button("Fetch Option Chain", use_container_width=True, type="primary"):
        with st.spinner("Fetching strikes and live LTPs from 5paisa..."):
            try:
                chain = client.get_option_chain("N", nse_symbol, selected_ts)
                opts = chain.get("Options") or chain.get("Data", []) if isinstance(chain, dict) else chain
                
                if not opts:
                    st.warning("No strikes found for this expiry.")
                    return
                    
                # Organize options by strike
                strikes_map = {}
                for opt in opts:
                    strike = float(opt.get("StrikeRate", 0))
                    if strike not in strikes_map:
                        strikes_map[strike] = {"ce": 0.0, "pe": 0.0}
                        
                    cp = opt.get("CPType") or opt.get("OptionType", "")
                    rate = float(opt.get("LastRate") or opt.get("CPLastRate") or 0.0)
                    
                    if cp in ("C", "CE"):
                        strikes_map[strike]["ce"] = rate
                    elif cp in ("P", "PE"):
                        strikes_map[strike]["pe"] = rate

                chain_data = []
                for strike in sorted(strikes_map.keys()):
                    ce_ltp = strikes_map[strike]["ce"]
                    pe_ltp = strikes_map[strike]["pe"]
                    
                    chain_data.append({
                        "Call LTP": f"₹ {ce_ltp:.4f}" if ce_ltp > 0 else "-",
                        "Strike Price": strike,
                        "Put LTP": f"₹ {pe_ltp:.4f}" if pe_ltp > 0 else "-",
                        "_ce_ltp_raw": ce_ltp,
                        "_pe_ltp_raw": pe_ltp
                    })
                    
                # Filter out strikes that have both CE and PE as 0 to avoid massive empty tables
                active_chain = [row for row in chain_data if row["_ce_ltp_raw"] > 0 or row["_pe_ltp_raw"] > 0]
                
                # If everything is 0 (e.g. data issue), just show all
                if not active_chain:
                    active_chain = chain_data
                    
                # Remove the raw keys before passing to pandas
                for row in active_chain:
                    del row["_ce_ltp_raw"]
                    del row["_pe_ltp_raw"]
                    
                df_chain = pd.DataFrame(active_chain)
                
                # Render using st.dataframe for an interactive table
                st.dataframe(
                    df_chain, 
                    use_container_width=True, 
                    hide_index=True,
                    column_config={
                        "Call LTP": st.column_config.TextColumn("Call LTP (CE)"),
                        "Strike Price": st.column_config.NumberColumn("Strike Price", format="%.2f", alignment="center"),
                        "Put LTP": st.column_config.TextColumn("Put LTP (PE)")
                    }
                )
                
            except Exception as e:
                st.error(f"Error fetching live LTPs: {str(e)}")
