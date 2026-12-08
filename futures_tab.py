import streamlit as st
import pandas as pd
from datetime import datetime
import sys
import os

current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.append(parent_dir)

try:
    from backend.auth_manager import get_client
    from backend.database import engine
    from backend.services.corp_actions_service import fetch_nse_corp_actions
    import re
    from datetime import timedelta
except ImportError:
    pass

def get_ltp(client, exch, exch_type, scrip_code):
    try:
        req = [{"Exch": exch, "ExchType": exch_type, "ScripCode": int(scrip_code)}]
        resp = client.fetch_market_feed(req)
        if resp and isinstance(resp.get('Data'), list) and len(resp['Data']) > 0:
            data = resp['Data'][0]
            ltp = float(data.get('LastRate', 0) or data.get('LTP', 0))
            if ltp > 0:
                return ltp
    except Exception:
        pass
        
    # Fallback to historical data
    try:
        end_date = datetime.now().strftime("%Y-%m-%d")
        start_date = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")
        df = client.historical_data(exch, exch_type, int(scrip_code), "1d", start_date, end_date)
        if df is not None and not df.empty:
            df.columns = [str(c).strip() for c in df.columns]
            if 'Close' in df.columns:
                return float(df.iloc[-1]['Close'])
    except Exception:
        pass
        
    return 0.0

def render_futures_tab(scrip_code, nse_symbol, matched_name):
    st.markdown(f"### 🔮 Futures Chain: {matched_name}")
    
    client = get_client()
    if not client:
        st.error("Could not connect to 5paisa client.")
        return
        
    with st.spinner("Fetching Futures data..."):
        try:
            # 1. Load Futures DF from DB
            from sqlalchemy import text
            query = text("""
                SELECT scrip_code as ScripCode, 
                       exch as Exch, 
                       exch_type as ExchType, 
                       expiry as Expiry,
                       symbol_root as SymbolRoot,
                       scrip_type as ScripType
                FROM scrip_master_cache 
                WHERE (exch_type = 'D' OR exch_type = 'N') 
                  AND scrip_type = 'XX' 
                  AND symbol_root = :sym
            """)
            sym_futures = pd.read_sql(query, con=engine, params={"sym": nse_symbol})
            
            if sym_futures.empty:
                st.info(f"No futures contracts found for {nse_symbol}.")
                return
                
            # Filter valid expiries
            sym_futures = sym_futures[sym_futures["Exch"] == "N"] # NSE only
            sym_futures["ExpiryDate"] = pd.to_datetime(sym_futures["Expiry"])
            sym_futures = sym_futures[sym_futures["ExpiryDate"] >= pd.to_datetime("today").normalize()]
            sym_futures = sym_futures.sort_values("ExpiryDate")
            
            # 3. Get Spot Price (5paisa first, then yfinance fallback)
            spot_price = get_ltp(client, "N", "C", scrip_code)
                
            if spot_price == 0.0:
                # Try yfinance fallback
                try:
                    import yfinance as yf
                    ticker_sym = nse_symbol.strip().upper() + ".NS"
                    tkr = yf.Ticker(ticker_sym)
                    hist = tkr.history(period="2d")
                    if not hist.empty:
                        spot_price = float(hist["Close"].iloc[-1])
                except Exception:
                    pass
                    
            if spot_price == 0.0:
                st.warning("Could not fetch valid Spot Price (5paisa offline and yfinance fallback failed).")
                return
                
            st.write(f"**Spot Price:** ₹ {spot_price:.4f}")
            
            # 4. Fetch Corp Actions (for dividends)
            corp_actions = fetch_nse_corp_actions(nse_symbol)
            upcoming_dividends = []
            if corp_actions:
                for ca in corp_actions:
                    subject = str(ca.get('subject', '')).lower()
                    if 'dividend' in subject:
                        ex_date = ca.get('exDate', '')
                        if ex_date and ex_date != '-':
                            try:
                                ex_date_obj = datetime.strptime(ex_date, "%d-%b-%Y")
                                if ex_date_obj >= datetime.today():
                                    upcoming_dividends.append(ex_date_obj)
                            except:
                                pass
                                
            # 5. Fetch Future Prices
            price_map = {}
            for _, row in sym_futures.iterrows():
                scrip = int(row["ScripCode"])
                ltp = get_ltp(client, row["Exch"], row["ExchType"], scrip)
                price_map[scrip] = ltp
                    
            # 6. Build Table
            table_data = []
            for _, row in sym_futures.iterrows():
                f_price = price_map.get(int(row["ScripCode"]), 0.0)
                if f_price == 0.0:
                    continue
                    
                expiry_obj = row["ExpiryDate"]
                expiry_str = expiry_obj.strftime("%d %b %Y")
                
                remark = ""
                if f_price < spot_price:
                    # Discount / Backwardation
                    # Check if dividend ex-date is before this expiry
                    div_before_expiry = any(d <= expiry_obj for d in upcoming_dividends)
                    if div_before_expiry:
                        remark = "Discount: Upcoming Dividend expected."
                    else:
                        remark = "Discount: Check news (Corporate action or bearish sentiment)."
                else:
                    remark = "Trading at Premium (Contango)"
                    
                basis = f_price - spot_price
                pct_diff = (basis / spot_price) * 100 if spot_price > 0 else 0
                
                table_data.append({
                    "Expiry Day": expiry_str,
                    "Future Price": f"₹ {f_price:.4f}",
                    "Basis(F-S)": f"₹ {basis:.4f}",
                    "% Diff": f"{pct_diff:.2f}%",
                    "Analysis / Reason": remark
                })
                
            if table_data:
                st.dataframe(pd.DataFrame(table_data), use_container_width=True, hide_index=True)
            else:
                st.info("No live futures data available.")
                
        except Exception as e:
            st.error(f"Error loading futures data: {str(e)}")
