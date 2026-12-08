import streamlit as st
import sys
import os

# Add root directory to python path to allow importing from backend
current_dir = os.path.dirname(os.path.abspath(__file__))
frontend_dir = os.path.dirname(current_dir)
root_dir = os.path.dirname(frontend_dir)
if root_dir not in sys.path:
    sys.path.append(root_dir)

from backend.other_modules.spot_app_2 import load_scrip_master, render_spot_price_tab, fetch_latest_price
from backend.other_modules.M_M_M_2 import render_mmm_tab
from backend.other_modules.seasonal import render_seasonality_tab
from backend.other_modules.comparison import render_fundamentals_tab
from backend.other_modules.corp_actions_tab import render_corp_actions_tab
from backend.other_modules.option_chain_tab import render_option_chain_tab
from backend.other_modules.futures_tab import render_futures_tab

import importlib
import sys
if 'backend.other_modules.comparison' in sys.modules:
    importlib.reload(sys.modules['backend.other_modules.comparison'])
if 'backend.other_modules.corp_actions_tab' in sys.modules:
    importlib.reload(sys.modules['backend.other_modules.corp_actions_tab'])
if 'backend.other_modules.option_chain_tab' in sys.modules:
    importlib.reload(sys.modules['backend.other_modules.option_chain_tab'])
if 'backend.other_modules.futures_tab' in sys.modules:
    importlib.reload(sys.modules['backend.other_modules.futures_tab'])
if 'backend.other_modules.spot_app_2' in sys.modules:
    importlib.reload(sys.modules['backend.other_modules.spot_app_2'])
if 'backend.other_modules.M_M_M_2' in sys.modules:
    importlib.reload(sys.modules['backend.other_modules.M_M_M_2'])
if 'backend.other_modules.seasonal' in sys.modules:
    importlib.reload(sys.modules['backend.other_modules.seasonal'])

st.set_page_config(page_title="Stock 360", page_icon="🔍", layout="wide")

st.title("🔍 Stock 360 - Mega Dashboard")
st.markdown("Advanced Stock Research: Spot Price, Historical M.M.M, and Seasonality patterns.")

# Load data for autocomplete
with st.spinner("Loading ScripMaster Data..."):
    csv_by_name, csv_by_symbol, csv_df = load_scrip_master()

if not csv_by_name and (csv_df is None or csv_df.empty):
    st.error("❌ ScripMaster data not available.")
    st.stop()

# Build searchable list of scrip objects
@st.cache_data
def _build_search_catalog(df):
    records = []
    seen_keys = set()
    if df is not None and not df.empty:
        work_df = df.copy()
        if "Exch" in work_df.columns:
            work_df["_is_nse"] = (work_df["Exch"].astype(str).str.upper() == "N").astype(int)
            work_df = work_df.sort_values(by="_is_nse", ascending=False).drop(columns=["_is_nse"])

        for _, row in work_df.iterrows():
            scrip_code = str(row.get("ScripCode", "")).strip()
            sym = str(row.get("Symbol", "")).strip().upper()
            if not sym:
                sym = str(row.get("Name", "")).split()[0].strip().upper()
            name = str(row.get("Name", "")).strip()
            full_name = str(row.get("FullName", row.get("full_name", ""))).strip()
            isin = str(row.get("ISIN", row.get("isin", ""))).strip().upper()
            exch = str(row.get("Exch", row.get("exch", ""))).strip().upper()

            dedup_key = f"ISIN:{isin}" if isin else f"SYM:{sym}:{scrip_code}"
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            # Form display label (tag [BSE] only when NSE listing is absent)
            exch_tag = " [BSE]" if exch == "B" else ""
            desc = full_name if full_name and full_name.upper() != sym else name
            if desc and desc.upper() != sym:
                label = f"{sym} — {desc}" + (f" ({isin})" if isin else "") + exch_tag
            elif isin:
                label = f"{sym} ({isin}){exch_tag}"
            else:
                label = f"{sym}{exch_tag}"

            unique_key = f"{scrip_code}::{sym}::{label}"
            records.append({
                "scrip_code": scrip_code,
                "symbol": sym,
                "name": name,
                "full_name": full_name or name,
                "isin": isin,
                "exch": exch,
                "label": label,
                "key": unique_key,
            })
    return records

stock_catalog = _build_search_catalog(csv_df)
catalog_by_key = {r["key"]: r for r in stock_catalog}

# Header with refresh button
col_h1, col_h2 = st.columns([5, 1])
with col_h1:
    st.markdown("### 🔍 Search Stock")
with col_h2:
    if st.button("🔄 Refresh Data", help="Clear cache and reload ScripMaster list"):
        load_scrip_master.clear()
        _build_search_catalog.clear()
        st.cache_data.clear()
        st.rerun()

# Search Bar with Filter mode
col_s1, col_s2 = st.columns([4, 1.5])
with col_s1:
    search_term = st.text_input(
        "Search stock",
        value="",
        placeholder="Search by Symbol (e.g. TSFINV), ISIN (e.g. INE202Z01029), or Name (e.g. TSF Investments)...",
        label_visibility="collapsed"
    ).strip()

with col_s2:
    search_mode = st.selectbox(
        "Search Mode",
        ["All Fields (Smart Search)", "By ISIN Only", "By Symbol Only", "By Company Name Only"],
        label_visibility="collapsed"
    )

query = search_term.upper()

if query:
    matches = []
    for r in stock_catalog:
        sym = r["symbol"]
        isin = r["isin"]
        fn = r["full_name"].upper()
        nm = r["name"].upper()
        code = r["scrip_code"]
        
        if search_mode == "By ISIN Only":
            matched = query in isin
        elif search_mode == "By Symbol Only":
            matched = query in sym
        elif search_mode == "By Company Name Only":
            matched = query in fn or query in nm
        else:  # Smart Search across all fields
            matched = (
                query in sym
                or query in isin
                or query in fn
                or query in nm
                or query == code
            )
        if matched:
            matches.append(r)
            
    # If no substring matches, try fuzzy matching for typos (e.g. 'tsfinsv' -> 'TSFINV')
    if not matches and len(query) >= 3 and search_mode in ["All Fields (Smart Search)", "By Symbol Only"]:
        import difflib
        sym_map = {r["symbol"]: r for r in stock_catalog}
        close_syms = difflib.get_close_matches(query, list(sym_map.keys()), n=10, cutoff=0.55)
        for cs in close_syms:
            matches.append(sym_map[cs])
            
    filtered_records = matches[:100]
else:
    # Top 50 default stocks
    filtered_records = sorted(stock_catalog, key=lambda r: r["symbol"])[:50]

if query and not filtered_records:
    st.warning(f"⚠️ No stocks found matching '{search_term}'. Try searching by ISIN (e.g. INE...) or ticker.")

selected_key = st.selectbox(
    "Select from results",
    options=[r["key"] for r in filtered_records],
    format_func=lambda k: catalog_by_key.get(k, {}).get("label", k),
    index=None,
    label_visibility="collapsed",
    placeholder="Select a stock to begin analysis..."
)

st.markdown("---")

if selected_key:
    selected_record = catalog_by_key.get(selected_key)
    scrip_code = selected_record["scrip_code"]
    matched_name = selected_record["symbol"]
    full_display_name = selected_record["full_name"] or matched_name
    isin_display = f" | ISIN: {selected_record['isin']}" if selected_record["isin"] else ""
    
    st.success(f"✅ Currently Analyzing: **{matched_name}** — {full_display_name} (Scrip Code: {scrip_code}{isin_display})")
    
    # 🔗 Unified Live Quote & Price Levels (Single Source of Truth across all tabs)
    with st.spinner(f"🔄 Loading data for {matched_name}..."):
        shared_quote = fetch_latest_price(scrip_code, matched_name)

    # ⚡ Lightweight 10s Live Spot Ticker (updates only this strip, never reloads heavy tabs)
    import ui_utils as _s360_ui_utils
    try:
        importlib.reload(_s360_ui_utils)
    except Exception:
        pass
    live_refresh_interval = _s360_ui_utils.live_refresh_interval
    import api_client as _s360_api
    _s360_col1, _s360_col2 = st.columns([4, 1.2])
    with _s360_col2:
        st.toggle("⚡ Live (10s)", value=True, key=f"_s360_live_{scrip_code}")
    _s360_spot_slot = _s360_col1.empty()
    _s360_interval = live_refresh_interval(f"_s360_live_{scrip_code}", default=True, seconds=10)

    @st.fragment(run_every=_s360_interval)
    def _s360_live_ticker():
        from datetime import datetime, timezone, timedelta
        ltp_val = float((shared_quote or {}).get("ltp") or (shared_quote or {}).get("price") or 0)
        chg_pct = float((shared_quote or {}).get("change_pct") or 0)
        if _s360_interval is not None:
            try:
                _res = _s360_api.fetch_prices_with_change([matched_name])
                _info = _res.get(matched_name) or _res.get(matched_name.upper()) if isinstance(_res, dict) else None
                if isinstance(_info, dict) and float(_info.get("price", 0) or 0) > 0:
                    ltp_val = float(_info["price"])
                    if _info.get("pct_change") is not None:
                        chg_pct = float(_info["pct_change"])
            except Exception:
                pass
        if ltp_val > 0:
            ist = timezone(timedelta(hours=5, minutes=30))
            ts_str = datetime.now(ist).strftime("%H:%M:%S IST")
            _s360_spot_slot.metric(
                f"Live Spot — {matched_name}",
                f"₹{ltp_val:,.2f}",
                delta=f"{chg_pct:+.2f}%",
                help=f"Updated {ts_str}",
            )

    _s360_live_ticker()

    # Render Tabs
    tab1, tab2, tab3, tab4, tab5, tab6, tab7 = st.tabs([
        "⚡ Spot Price & Momentum", 
        "📊 Historical M.M.M", 
        "🌡️ Seasonality",
        "⛓️ Option Chain",
        "🔮 Futures Chain",
        "📅 Corporate Actions",
        "🏢 Fundamentals & Peers",
    ])
    
    with tab1:
        render_spot_price_tab(scrip_code, matched_name, shared_data=shared_quote)
        
    with tab2:
        render_mmm_tab(scrip_code, matched_name, shared_data=shared_quote)
        
    with tab3:
        # Defaulting to 10 years for seasonality analysis as per seasonal.py default
        render_seasonality_tab(scrip_code, matched_name, years=10)
        
    with tab4:
        nse_symbol = matched_name.split()[0].strip().upper()
        render_option_chain_tab(scrip_code, nse_symbol, matched_name)
        
    with tab5:
        nse_symbol = matched_name.split()[0].strip().upper()
        render_futures_tab(scrip_code, nse_symbol, matched_name)
        
    with tab6:
        nse_symbol = matched_name.split()[0].strip().upper()
        render_corp_actions_tab(scrip_code, nse_symbol, matched_name)
        
    with tab7:
        # Pass the extracted NSE symbol (first word of the matched name)
        nse_symbol = matched_name.split()[0].strip().upper()
        render_fundamentals_tab(scrip_code, nse_symbol, matched_name)
