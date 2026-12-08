import streamlit as st
import plotly.graph_objects as go
from datetime import datetime, timedelta
import pandas as pd
import sys
import os

# ==================== PATH SETUP (CRITICAL FIX) ====================
# Get the absolute path of the current file (project/spot/spot_app2.py)
current_file_path = os.path.abspath(__file__)
current_dir = os.path.dirname(current_file_path)  # .../project/spot

# Get the parent directory (project root) where auth_manager and csv exist
PROJECT_ROOT = os.path.dirname(current_dir)  # .../project

# Add project root to sys.path to allow imports from parent directory
if PROJECT_ROOT not in sys.path:
    sys.path.append(PROJECT_ROOT)

# Construct absolute path for CSV
CSV_PATH = os.path.join(PROJECT_ROOT, "ScripMaster_all.csv")

# ==================== IMPORTS FROM PARENT ====================
try:
    from auth_manager import get_client
except ImportError:
    st.error("❌ Critical Error: 'auth_manager.py' not found in project root.")
    st.stop()

# Database imports
try:
    from db_helper import get_all_stocks, search_stocks as db_search_stocks

    DB_AVAILABLE = True
except ImportError:
    DB_AVAILABLE = False

# st.set_page_config(
#     page_title="5Paisa Stock Tracker",
#     page_icon="📈",
#     layout="wide"
# )


@st.cache_data(ttl=3600)
def load_scrip_master():
    """Load NSE stocks from backend API with automatic database fallback."""
    data = None
    try:
        import requests
        resp = requests.get("http://localhost:8001/api/v1/stock-master/all-scrips", timeout=3)
        if resp.status_code == 200:
            data = resp.json()
    except Exception:
        data = None

    if not data:
        # Resilient fast fallback directly to DB query so Stock 360 loads instantly
        try:
            from backend.database import SessionLocal
            from sqlalchemy import text
            db = SessionLocal()
            try:
                rows = db.execute(text("""
                    SELECT scrip_code, name, symbol_root, full_name, isin, exch, exch_type 
                    FROM scrip_master_cache 
                    WHERE series = 'EQ' AND exch_type = 'C'
                    ORDER BY CASE WHEN exch = 'N' THEN 0 ELSE 1 END, name
                """)).fetchall()
                data = []
                seen_keys = set()
                for r in rows:
                    sym = (
                        (r[2] or "").strip().upper()
                        or (str(r[1]).split()[0].strip().upper() if r[1] else "")
                    )
                    isin = (r[4] or "").strip().upper()
                    dedup_key = f"ISIN:{isin}" if isin else f"SYM:{sym}:{r[0]}"
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                    data.append({
                        "scrip_code": r[0],
                        "name": r[1],
                        "symbol": sym,
                        "full_name": r[3] or "",
                        "isin": isin,
                        "exch": r[5],
                        "exch_type": r[6],
                    })
            finally:
                db.close()
        except Exception as e:
            st.error(f"❌ ScripMaster data error: {e}")
            return {}, {}, pd.DataFrame()

    if data:
        # Sort NSE first; populate dicts with setdefault so NSE entries win over BSE
        data_sorted = sorted(data, key=lambda x: 0 if str(x.get("exch", "")).upper() == "N" else 1)
        scrip_dict_by_name = {}
        scrip_dict_by_symbol = {}
        for item in data_sorted:
            if item.get("name"):
                scrip_dict_by_name.setdefault(item["name"], item["scrip_code"])
            if item.get("symbol"):
                scrip_dict_by_symbol.setdefault(item["symbol"], item["scrip_code"])
        df_stocks = pd.DataFrame(data_sorted)
        if "exch" in df_stocks.columns:
            df_stocks["_is_nse"] = (df_stocks["exch"].astype(str).str.upper() == "N").astype(int)
            df_stocks = df_stocks.sort_values(by="_is_nse", ascending=False).drop(columns=["_is_nse"])
        df_stocks = df_stocks.rename(columns={
            "scrip_code": "ScripCode", 
            "name": "Name",
            "symbol": "Symbol",
            "exch": "Exch",
            "exch_type": "ExchType"
        })
        if "full_name" in df_stocks.columns:
            df_stocks["FullName"] = df_stocks["full_name"].fillna("")
        elif "FullName" not in df_stocks.columns:
            df_stocks["FullName"] = ""
            
        if "isin" in df_stocks.columns:
            df_stocks["ISIN"] = df_stocks["isin"].fillna("")
        elif "ISIN" not in df_stocks.columns:
            df_stocks["ISIN"] = ""

        df_stocks["Series"] = "EQ"
        return scrip_dict_by_name, scrip_dict_by_symbol, df_stocks
    else:
        st.error("❌ ScripMaster API returned empty data.")
        return {}, {}, pd.DataFrame()


@st.cache_data(ttl=300)
def load_database_symbols():
    """Load ONLY symbols from backend.database (no scrip_code)"""
    if not DB_AVAILABLE:
        return []

    try:
        stocks = get_all_stocks()
        # Only return symbols, ignore scrip_code from DB
        symbols = [
            str(stock.get("symbol", "")).strip().upper()
            for stock in stocks
            if stock.get("symbol")
        ]
        return sorted(list(set(symbols)))  # unique + sorted
    except Exception as e:
        st.error(f"❌ Database error: {str(e)}")
        return []


def get_scrip_code_from_csv(symbol_or_name, csv_by_name, csv_by_symbol, csv_df):
    """
    Smart lookup: Try to find scrip_code from CSV using symbol/name/isin
    Returns: (scrip_code, matched_name) or (None, None)
    """
    search_str = str(symbol_or_name).strip().upper()

    # Try 1: Direct symbol match
    if symbol_or_name in csv_by_symbol:
        return csv_by_symbol[symbol_or_name], symbol_or_name
    if search_str in csv_by_symbol:
        return csv_by_symbol[search_str], search_str

    # Try 2: Direct name match
    if symbol_or_name in csv_by_name:
        return csv_by_name[symbol_or_name], symbol_or_name
    if search_str in csv_by_name:
        return csv_by_name[search_str], search_str

    if not csv_df.empty:
        # Try 3: Direct ISIN match
        if "ISIN" in csv_df.columns:
            matched = csv_df[csv_df["ISIN"].astype(str).str.upper() == search_str]
            if not matched.empty:
                return int(matched.iloc[0]["ScripCode"]), matched.iloc[0]["Name"]

        # Try 4: Partial match in Name column (case-insensitive)
        if "Name" in csv_df.columns:
            matched = csv_df[csv_df["Name"].str.contains(symbol_or_name, case=False, na=False)]
            if not matched.empty:
                return int(matched.iloc[0]["ScripCode"]), matched.iloc[0]["Name"]

        # Try 5: Partial match in FullName column
        if "FullName" in csv_df.columns:
            matched = csv_df[csv_df["FullName"].str.contains(symbol_or_name, case=False, na=False)]
            if not matched.empty:
                return int(matched.iloc[0]["ScripCode"]), matched.iloc[0]["Name"]

        # Try 6: Check ScripName column (some CSVs have this)
        if "ScripName" in csv_df.columns:
            matched = csv_df[
                csv_df["ScripName"].str.contains(symbol_or_name, case=False, na=False)
            ]
            if not matched.empty:
                return int(matched.iloc[0]["ScripCode"]), matched.iloc[0]["Name"]

    return None, None



def _get_exchange(client, scrip_code):
    try:
        from sqlalchemy import text
        from backend.database import SessionLocal
        db = SessionLocal()
        try:
            row = db.execute(
                text("SELECT exch FROM historical_prices WHERE scrip_code = :code LIMIT 1"),
                {"code": str(scrip_code).strip()},
            ).fetchone()
            if row and row[0]:
                return row[0]
            row_sc = db.execute(
                text("""
                    SELECT exch FROM scrip_master_cache
                    WHERE scrip_code = :code AND exch_type = 'C'
                    ORDER BY CASE WHEN exch = 'N' THEN 0 ELSE 1 END
                    LIMIT 1
                """),
                {"code": str(scrip_code).strip()},
            ).fetchone()
            if row_sc and row_sc[0]:
                return row_sc[0]
        finally:
            db.close()
    except Exception:
        pass
    return "N"

def get_5paisa_client():
    try:
        return get_client()
    except Exception as e:
        st.error(f"❌ Client error: {str(e)}")
        return None


def fetch_latest_price(scrip_code, scrip_name):
    """Fetch real-time intraday or latest settled quote data with 5paisa -> yfinance -> DB fallback"""
    end_date = datetime.now().strftime("%Y-%m-%d")
    latest_ltp = None
    today_open = None
    today_high = None
    today_low = None
    today_volume = 0
    prev_close = None
    last_update = datetime.now()
    month_1_high = 0
    month_1_low = 0
    month_3_high = 0
    month_3_low = 0
    week_52_high = 0
    week_52_low = 0

    # 1. Try 5paisa Intraday
    try:
        client = get_5paisa_client()
        if client is not None:
            exch = _get_exchange(client, scrip_code)
            start_date = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
            df_intraday = client.historical_data(exch, "C", int(scrip_code), "1m", start_date, end_date)
            if df_intraday is not None and not df_intraday.empty:
                df_intraday["Datetime"] = pd.to_datetime(df_intraday["Datetime"])
                df_intraday = df_intraday.sort_values("Datetime")
                latest_ltp = float(df_intraday.iloc[-1]["Close"])
                today_open = float(df_intraday.iloc[0]["Open"])
                today_high = float(df_intraday["High"].max())
                today_low = float(df_intraday["Low"].min())
                today_volume = int(df_intraday["Volume"].sum())
                last_update = df_intraday.iloc[-1]["Datetime"]
    except Exception:
        pass

    # 2. Try yfinance fallback (Live/Settled NSE Quote)
    df_yf = None
    if latest_ltp is None or latest_ltp <= 0:
        try:
            if scrip_name:
                import yfinance as yf
                sym_clean = str(scrip_name).strip().upper().split()[0]
                ticker = f"{sym_clean}.NS"
                tk = yf.Ticker(ticker)
                df_yf = tk.history(period="1y", auto_adjust=False)
                if df_yf is not None and not df_yf.empty and len(df_yf) >= 1:
                    latest = df_yf.iloc[-1]
                    latest_ltp = float(latest["Close"])
                    today_open = float(latest["Open"])
                    today_high = float(latest["High"])
                    today_low = float(latest["Low"])
                    today_volume = int(latest.get("Volume", 0))
                    last_update = df_yf.index[-1]
                    if len(df_yf) >= 2:
                        prev_close = float(df_yf.iloc[-2]["Close"])
                    else:
                        prev_close = today_open
        except Exception:
            pass

    # 3. Fallback to local DB historical_prices for quote if still missing
    if latest_ltp is None or latest_ltp <= 0:
        try:
            from backend.services.analysis_service import _fetch_daily
            df_daily = _fetch_daily(int(scrip_code), 7)
            if df_daily is not None and not df_daily.empty:
                latest = df_daily.iloc[-1]
                latest_ltp = float(latest["Close"])
                today_open = float(latest["Open"])
                today_high = float(latest["High"])
                today_low = float(latest["Low"])
                today_volume = int(latest.get("Volume", 0))
                last_update = latest["Datetime"]
                if len(df_daily) >= 2:
                    prev_close = float(df_daily.iloc[-2]["Close"])
        except Exception:
            pass

    if latest_ltp is None or latest_ltp <= 0:
        st.error(f"❌ No live or historical data available for {scrip_name} (Code: {scrip_code})")
        return None

    # 4. Standardized Canonical Period Stats (1M, 3M, 52W High/Low) - Always DB first
    db_stats_loaded = False
    try:
        from backend.services.analysis_service import _fetch_daily
        df_52w = _fetch_daily(int(scrip_code), 365)
        if df_52w is not None and not df_52w.empty:
            now_dt = datetime.now()
            cutoff_30 = now_dt - timedelta(days=30)
            cutoff_90 = now_dt - timedelta(days=90)

            df_1m = df_52w[df_52w["Datetime"] >= cutoff_30]
            df_3m = df_52w[df_52w["Datetime"] >= cutoff_90]

            if not df_1m.empty:
                month_1_high = float(df_1m["High"].max())
                month_1_low = float(df_1m["Low"].min())
            if not df_3m.empty:
                month_3_high = float(df_3m["High"].max())
                month_3_low = float(df_3m["Low"].min())

            week_52_high = float(df_52w["High"].max())
            week_52_low = float(df_52w["Low"].min())
            db_stats_loaded = True

            if prev_close is None and len(df_52w) >= 2:
                prev_close = float(df_52w.iloc[-2]["Close"])
    except Exception:
        pass

    # If DB had no historical records, fallback to yfinance for period stats
    if not db_stats_loaded and df_yf is not None and not df_yf.empty:
        m1 = df_yf.tail(22)
        m3 = df_yf.tail(66)
        month_1_high = float(m1["High"].max())
        month_1_low = float(m1["Low"].min())
        month_3_high = float(m3["High"].max())
        month_3_low = float(m3["Low"].min())
        week_52_high = float(df_yf["High"].max())
        week_52_low = float(df_yf["Low"].min())

    # Include today's live high/low in period extremes if higher/lower
    if today_high is not None and today_high > 0:
        month_1_high = max(month_1_high, today_high) if month_1_high > 0 else today_high
        month_3_high = max(month_3_high, today_high) if month_3_high > 0 else today_high
        week_52_high = max(week_52_high, today_high) if week_52_high > 0 else today_high
    if today_low is not None and today_low > 0:
        month_1_low = min(month_1_low, today_low) if month_1_low > 0 else today_low
        month_3_low = min(month_3_low, today_low) if month_3_low > 0 else today_low
        week_52_low = min(week_52_low, today_low) if week_52_low > 0 else today_low

    if prev_close is None:
        prev_close = today_open if today_open else latest_ltp

    change = latest_ltp - (prev_close if prev_close else latest_ltp)
    change_pct = (change / prev_close) * 100 if prev_close and prev_close != 0 else 0.0

    return {
        "ltp": latest_ltp,
        "high": today_high,
        "low": today_low,
        "open": today_open,
        "prev_close": prev_close,
        "change": change,
        "change_pct": change_pct,
        "date": end_date,
        "volume": today_volume,
        "month_1_high": month_1_high,
        "month_1_low": month_1_low,
        "month_3_high": month_3_high,
        "month_3_low": month_3_low,
        "week_52_high": week_52_high,
        "week_52_low": week_52_low,
        "last_update": last_update,
    }


def _is_fresh_data(df, max_stale_days=5):
    """Checks if df has at least a few rows and its latest candle is fresh (within max_stale_days)."""
    if df is None or not isinstance(df, pd.DataFrame) or df.empty or len(df) < 2:
        return False
    if "Datetime" not in df.columns:
        return False
    try:
        last_dt = pd.to_datetime(df["Datetime"]).max()
        if last_dt.tzinfo is not None:
            last_dt = last_dt.tz_localize(None)
        return (datetime.now() - last_dt).days <= max_stale_days
    except Exception:
        return False


def fetch_stock_data(scrip_code, scrip_name, days=30):
    """Fetch historical stock data with freshness validation: 5paisa -> yfinance -> DB fallback"""
    # 1. Try 5paisa API
    try:
        client = get_5paisa_client()
        if client is not None:
            exch = _get_exchange(client, scrip_code)
            end_date = datetime.now().strftime("%Y-%m-%d")
            start_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")

            df = client.historical_data(exch, "C", int(scrip_code), "1d", start_date, end_date)

            if df is not None and isinstance(df, pd.DataFrame) and not df.empty:
                df["Datetime"] = pd.to_datetime(df["Datetime"])
                df = df.sort_values("Datetime")
                if _is_fresh_data(df):
                    return df
    except Exception:
        pass

    # 2. Try yfinance fallback (Live & up-to-date candles for Indian equities)
    try:
        if scrip_name:
            import yfinance as yf
            sym_clean = str(scrip_name).strip().upper().split()[0]
            ticker = f"{sym_clean}.NS"
            tk = yf.Ticker(ticker)
            df_yf = tk.history(period=f"{days}d")
            if df_yf is None or df_yf.empty or len(df_yf) < 3:
                df_yf = tk.history(period="3mo" if days <= 90 else "1y")
            if df_yf is not None and not df_yf.empty:
                df_yf = df_yf.reset_index()
                if "Date" in df_yf.columns:
                    df_yf = df_yf.rename(columns={"Date": "Datetime"})
                df_yf["Datetime"] = pd.to_datetime(df_yf["Datetime"]).dt.tz_localize(None)
                df_yf = df_yf.sort_values("Datetime")
                df_yf = df_yf[["Datetime", "Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])
                if _is_fresh_data(df_yf):
                    return df_yf
    except Exception:
        pass

    # 3. Fallback to Local DB historical_prices (if online sources are unavailable)
    try:
        from backend.services.analysis_service import _fetch_daily
        df_db = _fetch_daily(int(scrip_code), days)
        if df_db is not None and not df_db.empty:
            df_db["Datetime"] = pd.to_datetime(df_db["Datetime"])
            return df_db.sort_values("Datetime")
    except Exception:
        pass

    return None


def create_dual_chart(
    df,
    scrip_name,
    days,
    month_1_high=None,
    month_1_low=None,
    month_3_high=None,
    month_3_low=None,
    week_52_high=None,
    week_52_low=None,
):
    """Creates candlestick chart with proper legends"""
    fig = go.Figure()

    fig.add_trace(
        go.Candlestick(
            x=df["Datetime"],
            open=df["Open"],
            high=df["High"],
            low=df["Low"],
            close=df["Close"],
            name="OHLC",
            increasing_line_color="#26a69a",
            decreasing_line_color="#ef5350",
            increasing_fillcolor="#26a69a",
            decreasing_fillcolor="#ef5350",
            opacity=0.8,
            showlegend=True,
        )
    )

    fig.add_trace(
        go.Scatter(
            x=df["Datetime"],
            y=df["Close"],
            mode="lines",
            name="Close Price",
            line=dict(color="#1976d2", width=2),
            showlegend=True,
        )
    )

    fig.add_trace(
        go.Bar(
            x=df["Datetime"],
            y=df["Volume"],
            name="Volume",
            marker_color="rgba(100, 100, 100, 0.3)",
            yaxis="y2",
            showlegend=True,
        )
    )

    def add_line(val, name, color, dash):
        if val and val > 0:
            fig.add_trace(
                go.Scatter(
                    x=[df["Datetime"].iloc[0], df["Datetime"].iloc[-1]],
                    y=[val, val],
                    mode="lines",
                    name=name,
                    line=dict(color=color, dash=dash, width=2),
                    showlegend=True,
                )
            )

    add_line(month_1_high, "1M High", "#ffa726", "dash")
    add_line(month_1_low, "1M Low", "#ef5350", "dash")
    add_line(month_3_high, "3M High", "#66bb6a", "dashdot")
    add_line(month_3_low, "3M Low", "#ff7043", "dashdot")
    add_line(week_52_high, "52W High", "#42a5f5", "longdash")
    add_line(week_52_low, "52W Low", "#ec407a", "longdash")

    fig.update_layout(
        title={
            "text": f"{scrip_name} - Last {days} Days",
            "x": 0.5,
            "xanchor": "center",
            "font": {"size": 20, "color": "white"},
        },
        xaxis_title="Date",
        yaxis_title="Price ₹",
        yaxis2=dict(title="Volume", overlaying="y", side="right", showgrid=False),
        template="plotly_dark",
        height=600,
        hovermode="x unified",
        paper_bgcolor="#1e1e1e",
        plot_bgcolor="#2d2d2d",
        font=dict(color="white"),
        showlegend=True,
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=-0.3,
            xanchor="center",
            x=0.5,
            bgcolor="rgba(30, 30, 30, 0.9)",
            bordercolor="#3a3a3a",
            borderwidth=1,
            font=dict(size=10),
        ),
        xaxis=dict(rangeslider=dict(visible=False), showgrid=True, gridcolor="#3a3a3a"),
        yaxis=dict(showgrid=True, gridcolor="#3a3a3a"),
        margin=dict(b=120),
    )

    return fig


# ==================== ENHANCED CALENDAR & OVERLAP SWING FUNCTIONS ====================

DURATION_STYLES = {
    "1M": {
        "color": "#ffa726",  # Amber / Warm Gold
        "dash": "dash",
        "bg": "rgba(255, 167, 38, 0.08)",
        "label": "1M (Current Month)",
    },
    "3M": {
        "color": "#26a69a",  # Teal / Emerald Green
        "dash": "dashdot",
        "bg": "rgba(38, 166, 154, 0.06)",
        "label": "3M (3 Calendar Months)",
    },
    "6M": {
        "color": "#29b6f6",  # Cyan / Sky Blue
        "dash": "longdash",
        "bg": "rgba(41, 182, 246, 0.05)",
        "label": "6M (6 Calendar Months)",
    },
    "52W": {
        "color": "#ab47bc",  # Orchid / Purple
        "dash": "dot",
        "bg": "rgba(171, 71, 188, 0.04)",
        "label": "52W (52 Calendar Weeks)",
    },
    "15D": {
        "color": "#ffd54f",
        "dash": "dash",
        "bg": "rgba(255, 213, 79, 0.06)",
        "label": "15 Days",
    },
    "7D": {
        "color": "#ef5350",
        "dash": "dot",
        "bg": "rgba(239, 83, 80, 0.06)",
        "label": "7 Days",
    },
}


def get_calendar_period_dates(period_key, now=None):
    """
    Returns (start_date, end_date, label) strictly aligned to calendar boundaries.
    1M starts on the 1st of the current month (strictly no days from prior months).
    3M starts on the 1st of the 3rd prior month (e.g. Sep -> July 1st).
    6M starts on the 1st of the 6th prior month (e.g. Sep -> April 1st).
    52W starts exactly 52 calendar weeks ago.
    """
    if now is None:
        now = datetime.now()
    today = now.date()

    if period_key == "1M":
        start_date = today.replace(day=1)
        label = f"1M ({start_date.strftime('%b')} MTD)"
    elif period_key == "3M":
        m = today.month - 2
        y = today.year
        if m <= 0:
            m += 12
            y -= 1
        start_date = datetime(y, m, 1).date()
        label = f"3M ({start_date.strftime('%b')} - {today.strftime('%b')})"
    elif period_key == "6M":
        m = today.month - 5
        y = today.year
        if m <= 0:
            m += 12
            y -= 1
        start_date = datetime(y, m, 1).date()
        label = f"6M ({start_date.strftime('%b')} - {today.strftime('%b')})"
    elif period_key == "52W":
        start_date = today - timedelta(weeks=52)
        label = "52W (52 Calendar Weeks)"
    elif period_key == "15D":
        start_date = today - timedelta(days=15)
        label = "15 Days"
    elif period_key == "7D":
        start_date = today - timedelta(days=7)
        label = "7 Days"
    else:
        start_date = today.replace(day=1)
        label = period_key

    return start_date, today, label


def calculate_period_swing_metrics(df, start_date, end_date=None):
    """
    Slices df between start_date and end_date and computes swing high, low, range, and position.
    """
    if df is None or df.empty:
        return None

    df_work = df.copy()
    if "Datetime" not in df_work.columns:
        return None

    if df_work["Datetime"].dt.tz is not None:
        df_work["Datetime"] = df_work["Datetime"].dt.tz_localize(None)

    start_ts = pd.to_datetime(start_date)
    sub_df = df_work[df_work["Datetime"] >= start_ts].copy()
    if end_date:
        end_ts = pd.to_datetime(end_date) + pd.Timedelta(days=1)
        sub_df = sub_df[sub_df["Datetime"] < end_ts]

    if sub_df.empty or len(sub_df) < 3:
        # If current month has fewer than 3 candles (e.g. month just started or sparse data),
        # fallback to rolling 30 days so the user always sees a meaningful chart
        rolling_start = pd.to_datetime(datetime.now() - timedelta(days=30))
        rolling_df = df_work[df_work["Datetime"] >= rolling_start].copy()
        if len(rolling_df) >= 3:
            sub_df = rolling_df
        elif sub_df.empty:
            sub_df = df_work.tail(max(len(df_work), 1)).copy()

    high = float(sub_df["High"].max())
    low = float(sub_df["Low"].min())
    first_close = float(sub_df["Close"].iloc[0])
    current_close = float(sub_df["Close"].iloc[-1])

    swing_range = high - low
    swing_pct = (swing_range / low * 100) if low > 0 else 0.0
    net_return_pct = (
        ((current_close - first_close) / first_close * 100) if first_close > 0 else 0.0
    )

    if swing_range > 0:
        position_in_swing = ((current_close - low) / swing_range) * 100
    else:
        position_in_swing = 50.0

    return {
        "df": sub_df,
        "high": high,
        "low": low,
        "first_close": first_close,
        "current_close": current_close,
        "swing_range": swing_range,
        "swing_pct": swing_pct,
        "net_return_pct": net_return_pct,
        "position_in_swing": min(max(position_in_swing, 0.0), 100.0),
        "start_date": sub_df["Datetime"].iloc[0],
        "end_date": sub_df["Datetime"].iloc[-1],
        "candles": len(sub_df),
    }


def create_calendar_single_chart(sub_df, scrip_name, period_key, metrics):
    """
    Renders clean Candlestick + Volume + High/Low lines for a single calendar duration.
    """
    fig = go.Figure()

    fig.add_trace(
        go.Candlestick(
            x=sub_df["Datetime"],
            open=sub_df["Open"],
            high=sub_df["High"],
            low=sub_df["Low"],
            close=sub_df["Close"],
            name="OHLC",
            increasing_line_color="#26a69a",
            decreasing_line_color="#ef5350",
            increasing_fillcolor="#26a69a",
            decreasing_fillcolor="#ef5350",
            opacity=0.85,
            showlegend=True,
        )
    )

    fig.add_trace(
        go.Scatter(
            x=sub_df["Datetime"],
            y=sub_df["Close"],
            mode="lines",
            name="Close Price",
            line=dict(color="#1976d2", width=2),
            showlegend=True,
        )
    )

    fig.add_trace(
        go.Bar(
            x=sub_df["Datetime"],
            y=sub_df["Volume"],
            name="Volume",
            marker_color="rgba(100, 100, 100, 0.3)",
            yaxis="y2",
            showlegend=True,
        )
    )

    style = DURATION_STYLES.get(period_key, {"color": "#ffa726", "dash": "dash"})

    # Period High & Low lines
    if metrics:
        fig.add_trace(
            go.Scatter(
                x=[sub_df["Datetime"].iloc[0], sub_df["Datetime"].iloc[-1]],
                y=[metrics["high"], metrics["high"]],
                mode="lines",
                name=f"{period_key} High (₹{metrics['high']:,.2f})",
                line=dict(color=style["color"], dash="dash", width=2),
                showlegend=True,
            )
        )
        fig.add_trace(
            go.Scatter(
                x=[sub_df["Datetime"].iloc[0], sub_df["Datetime"].iloc[-1]],
                y=[metrics["low"], metrics["low"]],
                mode="lines",
                name=f"{period_key} Low (₹{metrics['low']:,.2f})",
                line=dict(
                    color="#ef5350" if period_key == "1M" else style["color"],
                    dash="dash",
                    width=2,
                ),
                showlegend=True,
            )
        )

    date_start_str = sub_df["Datetime"].iloc[0].strftime("%d %b %Y")
    date_end_str = sub_df["Datetime"].iloc[-1].strftime("%d %b %Y")

    fig.update_layout(
        title={
            "text": f"{scrip_name} - {period_key} ({date_start_str} to {date_end_str})",
            "x": 0.5,
            "xanchor": "center",
            "font": {"size": 18, "color": "white"},
        },
        xaxis_title="Date",
        yaxis_title="Price ₹",
        yaxis2=dict(title="Volume", overlaying="y", side="right", showgrid=False),
        template="plotly_dark",
        height=580,
        hovermode="x unified",
        paper_bgcolor="#1e1e1e",
        plot_bgcolor="#2d2d2d",
        font=dict(color="white"),
        showlegend=True,
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=-0.28,
            xanchor="center",
            x=0.5,
            bgcolor="rgba(30, 30, 30, 0.9)",
            bordercolor="#3a3a3a",
            borderwidth=1,
            font=dict(size=10),
        ),
        xaxis=dict(rangeslider=dict(visible=False), showgrid=True, gridcolor="#3a3a3a"),
        yaxis=dict(showgrid=True, gridcolor="#3a3a3a"),
        margin=dict(b=110, t=60),
    )

    return fig


def create_overlap_swing_chart(
    master_df, scrip_name, selected_durations, metrics_by_dur
):
    """
    Renders master Candlestick + Volume with multi-duration Swing High/Low lines
    and shaded calendar zones for each selected duration.
    """
    fig = go.Figure()

    fig.add_trace(
        go.Candlestick(
            x=master_df["Datetime"],
            open=master_df["Open"],
            high=master_df["High"],
            low=master_df["Low"],
            close=master_df["Close"],
            name="OHLC",
            increasing_line_color="#26a69a",
            decreasing_line_color="#ef5350",
            increasing_fillcolor="#26a69a",
            decreasing_fillcolor="#ef5350",
            opacity=0.8,
            showlegend=True,
        )
    )

    fig.add_trace(
        go.Scatter(
            x=master_df["Datetime"],
            y=master_df["Close"],
            mode="lines",
            name="Close Price",
            line=dict(color="#1976d2", width=2),
            showlegend=True,
        )
    )

    fig.add_trace(
        go.Bar(
            x=master_df["Datetime"],
            y=master_df["Volume"],
            name="Volume",
            marker_color="rgba(100, 100, 100, 0.3)",
            yaxis="y2",
            showlegend=True,
        )
    )

    # Sort durations from longest to shortest to layer boxes cleanly
    order = {"52W": 4, "6M": 3, "3M": 2, "1M": 1, "15D": 0, "7D": -1}
    sorted_durs = sorted(
        selected_durations, key=lambda d: order.get(d, 0), reverse=True
    )
    longest_dur = sorted_durs[0] if sorted_durs else None

    for dur in sorted_durs:
        m = metrics_by_dur.get(dur)
        if not m:
            continue
        style = DURATION_STYLES.get(
            dur,
            {
                "color": "#ffa726",
                "dash": "dash",
                "bg": "rgba(255, 167, 38, 0.08)",
            },
        )
        sub_dates = m["df"]["Datetime"]
        x_start = sub_dates.iloc[0]
        x_end = sub_dates.iloc[-1]

        # Draw Swing High line for this duration's active window
        fig.add_trace(
            go.Scatter(
                x=[x_start, x_end],
                y=[m["high"], m["high"]],
                mode="lines",
                name=f"{dur} High (₹{m['high']:,.2f})",
                line=dict(color=style["color"], dash=style["dash"], width=2.5),
                showlegend=True,
            )
        )

        # Draw Swing Low line for this duration's active window
        fig.add_trace(
            go.Scatter(
                x=[x_start, x_end],
                y=[m["low"], m["low"]],
                mode="lines",
                name=f"{dur} Low (₹{m['low']:,.2f})",
                line=dict(color=style["color"], dash="dot", width=2),
                showlegend=True,
            )
        )

        # Add vertical shaded region for shorter periods
        if dur != longest_dur:
            fig.add_vrect(
                x0=x_start,
                x1=x_end,
                fillcolor=style["bg"],
                layer="below",
                line_width=1,
                line_dash="dot",
                line_color=style["color"],
                annotation_text=f"{dur} Window",
                annotation_position="top left",
                annotation_font=dict(color=style["color"], size=10),
            )

    dur_str = " + ".join(selected_durations)
    fig.update_layout(
        title={
            "text": f"{scrip_name} - Overlapping Swing Analysis ({dur_str})",
            "x": 0.5,
            "xanchor": "center",
            "font": {"size": 18, "color": "white"},
        },
        xaxis_title="Date",
        yaxis_title="Price ₹",
        yaxis2=dict(title="Volume", overlaying="y", side="right", showgrid=False),
        template="plotly_dark",
        height=620,
        hovermode="x unified",
        paper_bgcolor="#1e1e1e",
        plot_bgcolor="#2d2d2d",
        font=dict(color="white"),
        showlegend=True,
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=-0.32,
            xanchor="center",
            x=0.5,
            bgcolor="rgba(30, 30, 30, 0.9)",
            bordercolor="#3a3a3a",
            borderwidth=1,
            font=dict(size=10),
        ),
        xaxis=dict(rangeslider=dict(visible=False), showgrid=True, gridcolor="#3a3a3a"),
        yaxis=dict(showgrid=True, gridcolor="#3a3a3a"),
        margin=dict(b=130, t=60),
    )

    return fig


def create_normalized_trajectory_chart(scrip_name, selected_durations, metrics_by_dur):
    """
    Renders normalized % Return curves for each selected duration starting at Day 0.
    Allows direct trajectory and velocity comparison of swings across different time horizons.
    """
    fig = go.Figure()

    # Zero baseline
    max_days = (
        max([len(m["df"]) for m in metrics_by_dur.values()])
        if metrics_by_dur
        else 30
    )
    fig.add_trace(
        go.Scatter(
            x=[0, max(max_days - 1, 1)],
            y=[0, 0],
            mode="lines",
            name="Baseline (0%)",
            line=dict(color="rgba(255, 255, 255, 0.3)", dash="dash", width=1),
            showlegend=False,
        )
    )

    for dur in selected_durations:
        m = metrics_by_dur.get(dur)
        if not m:
            continue
        sub_df = m["df"]
        first_c = m["first_close"]
        if first_c <= 0:
            continue
        pct_series = ((sub_df["Close"] - first_c) / first_c) * 100
        style = DURATION_STYLES.get(dur, {"color": "#ffa726"})

        day_indices = list(range(len(sub_df)))
        custom_info = [
            [dt.strftime("%d %b %Y"), p]
            for dt, p in zip(sub_df["Datetime"], sub_df["Close"])
        ]

        fig.add_trace(
            go.Scatter(
                x=day_indices,
                y=pct_series,
                mode="lines+markers",
                name=f"{dur} ({m['net_return_pct']:+.2f}%)",
                line=dict(color=style["color"], width=2.5),
                marker=dict(size=3),
                customdata=custom_info,
                hovertemplate=(
                    f"<b>{dur}</b><br>"
                    "Trading Day: %{x}<br>"
                    "Date: %{customdata[0]}<br>"
                    "Close: ₹%{customdata[1]:,.2f}<br>"
                    "Swing Move: %{y:+.2f}%<extra></extra>"
                ),
                showlegend=True,
            )
        )

    fig.update_layout(
        title={
            "text": f"{scrip_name} - % Swing Trajectory Comparison (Normalized from Day 0)",
            "x": 0.5,
            "xanchor": "center",
            "font": {"size": 18, "color": "white"},
        },
        xaxis_title="Trading Days into Duration (Day 0 = Start of Period)",
        yaxis_title="Price Change (%)",
        template="plotly_dark",
        height=550,
        hovermode="x unified",
        paper_bgcolor="#1e1e1e",
        plot_bgcolor="#2d2d2d",
        font=dict(color="white"),
        showlegend=True,
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=-0.28,
            xanchor="center",
            x=0.5,
            bgcolor="rgba(30, 30, 30, 0.9)",
            bordercolor="#3a3a3a",
            borderwidth=1,
            font=dict(size=11),
        ),
        xaxis=dict(showgrid=True, gridcolor="#3a3a3a"),
        yaxis=dict(showgrid=True, gridcolor="#3a3a3a", ticksuffix="%"),
        margin=dict(b=110, t=60),
    )

    return fig


def calculate_monthly_momentum(scrip_code, scrip_name="Unknown"):
    """
    Calculates:
    1. Max single-day % gain (and value) in last 30 days (Green days only)
    2. Date of that max gain
    3. Average % gain on 'Green' days
    4. Max single-day % drop / low spike (and value) in last 30 days (Red days only)
    5. Date of that max drop
    6. Average % move on 'Red' days
    """
    try:
        # Fetch 40 days to ensure enough previous closes for the 30-day window
        df = fetch_stock_data(scrip_code, scrip_name, days=40)

        if df is None or df.empty or len(df) < 3:
            return None

        # Calculate daily changes
        df["Prev_Close"] = df["Close"].shift(1)
        df["Change_Val"] = df["Close"] - df["Prev_Close"]
        df["Change_Pct"] = (df["Change_Val"] / df["Prev_Close"]) * 100

        # Filter for the last 30 days only
        cutoff_date = pd.to_datetime(datetime.now() - timedelta(days=30)).tz_localize(
            None
        )

        # Ensure Datetime is timezone-naive for comparison
        if df["Datetime"].dt.tz is not None:
            df["Datetime"] = df["Datetime"].dt.tz_localize(None)

        df_30 = df[df["Datetime"] >= cutoff_date].copy()

        if df_30.empty or len(df_30) < 3:
            return None

        # 1. Up Spike: Must be calculated from positive/green days
        positive_days = df_30[df_30["Change_Pct"] > 0]
        if not positive_days.empty:
            max_gain_row = positive_days.loc[positive_days["Change_Pct"].idxmax()]
            max_gain_pct = float(max_gain_row["Change_Pct"])
            max_gain_val = float(max_gain_row["Change_Val"])
            max_gain_date = max_gain_row["Datetime"]
            max_close_price = float(max_gain_row["Close"])
            avg_up_move = float(positive_days["Change_Pct"].mean())
            max_price_jump = float(max_gain_row["Change_Val"])
        else:
            max_gain_pct = 0.0
            max_gain_val = 0.0
            max_gain_date = None
            max_close_price = float(df_30["Close"].iloc[-1])
            avg_up_move = 0.0
            max_price_jump = 0.0

        # 2. Low Spike: Must be calculated from negative/red days
        negative_days = df_30[df_30["Change_Pct"] < 0]
        if not negative_days.empty:
            max_drop_row = negative_days.loc[negative_days["Change_Pct"].idxmin()]
            max_drop_pct = float(max_drop_row["Change_Pct"])
            max_drop_val = float(max_drop_row["Change_Val"])
            max_drop_date = max_drop_row["Datetime"]
            max_drop_close_price = float(max_drop_row["Close"])
            avg_down_move = float(negative_days["Change_Pct"].mean())
            max_price_drop = float(max_drop_row["Change_Val"])
        else:
            max_drop_pct = 0.0
            max_drop_val = 0.0
            max_drop_date = None
            max_drop_close_price = float(df_30["Close"].iloc[-1])
            avg_down_move = 0.0
            max_price_drop = 0.0

        return {
            "max_gain_pct": max_gain_pct,
            "max_gain_val": max_gain_val,
            "max_gain_date": max_gain_date,
            "max_close_price": max_close_price,
            "avg_up_move": avg_up_move,
            "max_price_jump": max_price_jump,

            "max_drop_pct": max_drop_pct,
            "max_drop_val": max_drop_val,
            "max_drop_date": max_drop_date,
            "max_drop_close_price": max_drop_close_price,
            "avg_down_move": avg_down_move,
            "max_price_drop": max_price_drop,
        }

    except Exception as e:
        return None


# ==================== MAIN UI ====================
def app():
    st.markdown(
        '<h3 style="text-align:center; margin-bottom:10px;">📈 5Paisa Stock Tracker - Live Data</h3>',
        unsafe_allow_html=True,
    )

    # Load data
    csv_by_name, csv_by_symbol, csv_df = load_scrip_master()
    db_symbols = load_database_symbols()

    if not csv_by_name:
        st.error("❌ ScripMaster CSV not available.")
        st.stop()

    # Session state
    if "graphs" not in st.session_state:
        st.session_state.graphs = []
    if "current_stock_data" not in st.session_state:
        st.session_state.current_stock_data = None

    # ==================== SIDEBAR ====================
    with st.sidebar:
        st.header("🔍 Search Stock")

        search_mode = st.radio(
            "Select Mode",
            options=["Database Stocks", "All NSE Stocks"],
            label_visibility="collapsed",
        )

        st.markdown("---")

        selected_symbol = None
        scrip_code = None
        matched_name = None

        if search_mode == "Database Stocks":
            if DB_AVAILABLE and db_symbols:
                selected_symbol = st.selectbox(
                    "Choose from backend.database", options=db_symbols, index=0
                )

                # ✅ RUNTIME LOOKUP: CSV se scrip_code nikalo
                scrip_code, matched_name = get_scrip_code_from_csv(
                    selected_symbol, csv_by_name, csv_by_symbol, csv_df
                )

                if not scrip_code:
                    st.warning(f"⚠️ '{selected_symbol}' not found in ScripMaster CSV")
                else:
                    st.info(f"✅ Matched: {matched_name[:40]}... → Code: {scrip_code}")

            else:
                st.warning("⚠️ Database not available. Switch to 'All NSE Stocks'")
                search_mode = "All NSE Stocks"

        if search_mode == "All NSE Stocks":
            search_term = st.text_input(
                "Type to search", "", placeholder="e.g., RELIANCE, TCS"
            )

            if search_term:
                # Search in CSV names
                filtered = [
                    k for k in csv_by_name.keys() if search_term.upper() in k.upper()
                ][:100]
            else:
                filtered = sorted(list(csv_by_name.keys()))[:50]

            selected_symbol = st.selectbox(
                "Select from results",
                options=filtered,
                index=0,
                label_visibility="collapsed",
            )
            scrip_code = csv_by_name.get(selected_symbol)
            matched_name = selected_symbol

        # Buttons
        fetch_btn = st.button("📊 Fetch Live Data", use_container_width=True)

        if st.session_state.current_stock_data:
            refresh_btn = st.button(
                "🔄 Refresh Data", use_container_width=True, type="primary"
            )
        else:
            refresh_btn = False

        st.markdown("---")
        st.header("📈 Add Graphs")
        duration = st.number_input(
            "Duration (days)", min_value=1, max_value=365, value=30, step=1
        )
        add_graph_btn = st.button("➕ Add Graph", use_container_width=True)

    # ==================== FETCH DATA ====================
    if fetch_btn and selected_symbol and scrip_code:
        with st.spinner(f"🔄 Fetching live data for {selected_symbol}..."):
            stock_data = fetch_latest_price(scrip_code, matched_name or selected_symbol)
            if stock_data:
                st.session_state.current_stock_data = {
                    "company": selected_symbol,
                    "display_name": matched_name or selected_symbol,
                    "scripcode": scrip_code,
                    "data": stock_data,
                }
                st.success(f"✅ Data fetched for {selected_symbol}")
                st.rerun()
            else:
                st.error("❌ Could not fetch data")

    # Refresh
    if refresh_btn and st.session_state.current_stock_data:
        data = st.session_state.current_stock_data
        with st.spinner(f'🔄 Refreshing data for {data["company"]}...'):
            stock_data = fetch_latest_price(data["scripcode"], data["display_name"])
            if stock_data:
                st.session_state.current_stock_data["data"] = stock_data
                st.success(
                    f"✅ Data refreshed at {datetime.now().strftime('%H:%M:%S')}"
                )
                st.rerun()
            else:
                st.error("❌ Could not refresh data")

    # Add graph
    if add_graph_btn and st.session_state.current_stock_data:
        data = st.session_state.current_stock_data
        st.session_state.graphs.append(
            {
                "company": data["company"],
                "display_name": data["display_name"],
                "scripcode": data["scripcode"],
                "days": int(duration),
            }
        )
        st.rerun()

    # ==================== DISPLAY STOCK DETAILS ====================
    if st.session_state.current_stock_data:
        data = st.session_state.current_stock_data["data"]
        company = st.session_state.current_stock_data["company"]
        display_name = st.session_state.current_stock_data["display_name"]

        with st.expander(f"📊 {company} - Stock Details", expanded=True):
            st.markdown(
                """
                <style>
                div[data-testid="stMetricValue"] {font-size: 20px !important;}
                div[data-testid="stMetricLabel"] {font-size: 12px !important;}
                div[data-testid="stMetricDelta"] {font-size: 13px !important;}
                </style>
            """,
                unsafe_allow_html=True,
            )

            st.caption(f"📌 {display_name}")

            # Row 1
            col1, col2, col3, col4, col5, col6 = st.columns(6)
            with col1:
                st.metric(
                    "LTP",
                    f"₹{data['ltp']:,.4f}",
                    delta=f"₹{data['change']:,.2f} ({data['change_pct']:.2f}%)",
                )
            with col2:
                st.metric("Open", f"₹{data['open']:,.4f}")
            with col3:
                st.metric("High", f"₹{data['high']:,.4f}")
            with col4:
                st.metric("Low", f"₹{data['low']:,.4f}")
            with col5:
                vol = data.get("volume", 0) or 0
                st.metric(
                    "Volume", f"{vol:,.0f}" if vol < 1000000 else f"{vol/1000000:.2f}M"
                )
            with col6:
                st.metric("Prev Close", f"₹{data['prev_close']:,.4f}")

            # Row 2
            col7, col8, col9, col10, col11, col12 = st.columns(6)
            with col7:
                st.metric("1M High", f"₹{data['month_1_high']:,.4f}")
            with col8:
                st.metric("1M Low", f"₹{data['month_1_low']:,.4f}")
            with col9:
                st.metric("3M High", f"₹{data['month_3_high']:,.4f}")
            with col10:
                st.metric("3M Low", f"₹{data['month_3_low']:,.4f}")
            with col11:
                st.metric("52W High", f"₹{data['week_52_high']:,.4f}")
            with col12:
                st.metric("52W Low", f"₹{data['week_52_low']:,.4f}")
            # === INSERT THIS NEW BLOCK HERE ===
            st.markdown("---")
            st.markdown("**🚀 30-Day Momentum Analysis**")

            mom_stats = calculate_monthly_momentum(
                st.session_state.current_stock_data["scripcode"],
                st.session_state.current_stock_data.get("display_name", "Unknown")
            )

            if mom_stats:
                m1, m2, m3, m4 = st.columns(4)  # ✅ CHANGED: 3 → 4 columns

                # Format the date nicely (e.g., "28 Jan")
                date_str = mom_stats["max_gain_date"].strftime("%d %b") if mom_stats.get("max_gain_date") is not None else "—"

                # ✅ NEW: Calculate projection
                current_ltp = data["ltp"]
                max_price_jump = mom_stats["max_price_jump"]
                projected_price = current_ltp + max_price_jump

                with m1:
                    st.metric(
                        "Max 1-Day Spike",
                        f"{mom_stats['max_gain_pct']:.2f}%",
                        delta=f"₹{mom_stats['max_gain_val']:.4f} Gain",
                    )
                    st.caption(f"Happened on: {date_str}")

                with m2:
                    st.metric(
                        "Avg. Up Move",
                        f"{mom_stats['avg_up_move']:.2f}%",
                        help="Average percentage increase on green days only",
                    )
                with m3:
                    st.metric(
                        "Price on Spike Day", f"₹{mom_stats['max_close_price']:.4f}"
                    )

                # ✅ NEW COLUMN
                with m4:
                    st.metric(
                        "If Today Spikes Same",
                        f"₹{projected_price:.4f}",
                        delta=f"+₹{max_price_jump:.4f}",
                        help=f"Projection: Current LTP (₹{current_ltp:.4f}) + Max spike amount (₹{max_price_jump:.4f})",
                    )

                # --- 1-Day Low Spike Row ---
                d1, d2, d3, d4 = st.columns(4)

                drop_date_str = mom_stats["max_drop_date"].strftime("%d %b") if mom_stats.get("max_drop_date") is not None else "—"
                max_price_drop = mom_stats["max_price_drop"]
                projected_drop_price = current_ltp + max_price_drop
                drop_val = mom_stats["max_drop_val"]
                drop_delta_str = f"-₹{abs(drop_val):.4f} Drop" if drop_val < 0 else f"₹{drop_val:.4f}"
                proj_drop_delta_str = f"-₹{abs(max_price_drop):.4f}" if max_price_drop < 0 else f"+₹{max_price_drop:.4f}"

                with d1:
                    st.metric(
                        "Max 1-Day Low Spike",
                        f"{mom_stats['max_drop_pct']:.2f}%",
                        delta=drop_delta_str,
                    )
                    st.caption(f"Happened on: {drop_date_str}")

                with d2:
                    st.metric(
                        "Avg. Down Move",
                        f"{mom_stats['avg_down_move']:.2f}%",
                        help="Average percentage decrease on red days only",
                    )
                with d3:
                    st.metric(
                        "Price on Low Spike Day", f"₹{mom_stats['max_drop_close_price']:.4f}"
                    )

                with d4:
                    st.metric(
                        "If Today Spikes Low Same",
                        f"₹{projected_drop_price:.4f}",
                        delta=proj_drop_delta_str,
                        help=f"Projection: Current LTP (₹{current_ltp:.4f}) - Max drop amount (₹{abs(max_price_drop):.4f})",
                    )
            else:
                st.info("Not enough historical data for momentum analysis")
            # ==================================
            lu = data.get("last_update")
            st.caption(
                f"📅 {data['date']} | Last Update: {lu.strftime('%H:%M:%S') if hasattr(lu, 'strftime') else lu}"
            )

    # ==================== DISPLAY GRAPHS ====================
    if st.session_state.graphs:
        st.header("📊 Your Graphs")
        for idx, graph in enumerate(st.session_state.graphs):
            with st.container():
                col1, col2 = st.columns([10, 1])

                with col1:
                    hist_df = fetch_stock_data(
                        graph["scripcode"], graph["display_name"], graph["days"]
                    )
                    if hist_df is not None and not hist_df.empty:
                        stockinfo = (
                            st.session_state.current_stock_data["data"]
                            if st.session_state.current_stock_data
                            else {}
                        )
                        fig = create_dual_chart(
                            hist_df,
                            graph["company"],
                            graph["days"],
                            stockinfo.get("month_1_high"),
                            stockinfo.get("month_1_low"),
                            stockinfo.get("month_3_high"),
                            stockinfo.get("month_3_low"),
                            stockinfo.get("week_52_high"),
                            stockinfo.get("week_52_low"),
                        )
                        st.plotly_chart(
                            fig, use_container_width=True, key=f"chart_{idx}"
                        )
                    else:
                        st.warning(f"⚠️ No data for {graph['company']}")

                with col2:
                    if st.button("❌", key=f"del_{idx}"):
                        st.session_state.graphs.pop(idx)
                        st.rerun()

        if st.button("🗑️ Clear All Graphs"):
            st.session_state.graphs = []
            st.rerun()

    if not st.session_state.current_stock_data:
        st.info("👈 Select a stock and click Fetch Live Data to begin")

    st.markdown("---")
    st.caption(
        f"⚡ Powered by 5paisa API | {'Database Symbols + CSV Codes' if DB_AVAILABLE else 'CSV only'}"
    )

def render_spot_price_tab(scrip_code, scrip_name, days=30, shared_data=None):
    """
    Renders the Spot Price UI for a specific stock.
    Can be imported and called inside a Streamlit tab.
    Accepts pre-fetched shared_data for instant zero-duplicate loading across tabs.
    """
    if shared_data is not None:
        data = shared_data
    else:
        with st.spinner(f"🔄 Fetching live data for {scrip_name}..."):
            data = fetch_latest_price(scrip_code, scrip_name)
        
    if not data:
        st.error(f"❌ Could not fetch data for {scrip_name}")
        return

    st.markdown(
        """
        <style>
        div[data-testid="stMetricValue"] {font-size: 20px !important;}
        div[data-testid="stMetricLabel"] {font-size: 12px !important;}
        div[data-testid="stMetricDelta"] {font-size: 13px !important;}
        </style>
        """,
        unsafe_allow_html=True,
    )

    st.caption(f"📌 {scrip_name}")

    # Row 1
    col1, col2, col3, col4, col5, col6 = st.columns(6)
    with col1:
        st.metric(
            "LTP",
            f"₹{data['ltp']:,.4f}",
            delta=f"₹{data['change']:,.2f} ({data['change_pct']:.2f}%)",
        )
    with col2:
        st.metric("Open", f"₹{data['open']:,.4f}")
    with col3:
        st.metric("High", f"₹{data['high']:,.4f}")
    with col4:
        st.metric("Low", f"₹{data['low']:,.4f}")
    with col5:
        vol = data.get("volume", 0) or 0
        st.metric(
            "Volume", f"{vol:,.0f}" if vol < 1000000 else f"{vol/1000000:.2f}M"
        )
    with col6:
        st.metric("Prev Close", f"₹{data['prev_close']:,.4f}")

    # Row 2
    col7, col8, col9, col10, col11, col12 = st.columns(6)
    with col7:
        st.metric("1M High", f"₹{data['month_1_high']:,.4f}")
    with col8:
        st.metric("1M Low", f"₹{data['month_1_low']:,.4f}")
    with col9:
        st.metric("3M High", f"₹{data['month_3_high']:,.4f}")
    with col10:
        st.metric("3M Low", f"₹{data['month_3_low']:,.4f}")
    with col11:
        st.metric("52W High", f"₹{data['week_52_high']:,.4f}")
    with col12:
        st.metric("52W Low", f"₹{data['week_52_low']:,.4f}")

    st.markdown("---")
    st.markdown("**🚀 30-Day Momentum Analysis**")

    mom_stats = calculate_monthly_momentum(scrip_code, scrip_name)

    if mom_stats:
        m1, m2, m3, m4 = st.columns(4)

        date_str = mom_stats["max_gain_date"].strftime("%d %b") if mom_stats.get("max_gain_date") is not None else "—"
        current_ltp = data["ltp"]
        max_price_jump = mom_stats["max_price_jump"]
        projected_price = current_ltp + max_price_jump

        with m1:
            st.metric(
                "Max 1-Day Spike",
                f"{mom_stats['max_gain_pct']:.2f}%",
                delta=f"₹{mom_stats['max_gain_val']:.4f} Gain",
            )
            st.caption(f"Happened on: {date_str}")

        with m2:
            st.metric(
                "Avg. Up Move",
                f"{mom_stats['avg_up_move']:.2f}%",
                help="Average percentage increase on green days only",
            )
        with m3:
            st.metric(
                "Price on Spike Day", f"₹{mom_stats['max_close_price']:.4f}"
            )

        with m4:
            st.metric(
                "If Today Spikes Same",
                f"₹{projected_price:.4f}",
                delta=f"+₹{max_price_jump:.4f}",
                help=f"Projection: Current LTP (₹{current_ltp:.4f}) + Max spike amount (₹{max_price_jump:.4f})",
            )

        # --- 1-Day Low Spike Row ---
        d1, d2, d3, d4 = st.columns(4)

        drop_date_str = mom_stats["max_drop_date"].strftime("%d %b") if mom_stats.get("max_drop_date") is not None else "—"
        max_price_drop = mom_stats["max_price_drop"]
        projected_drop_price = current_ltp + max_price_drop
        drop_val = mom_stats["max_drop_val"]
        drop_delta_str = f"-₹{abs(drop_val):.4f} Drop" if drop_val < 0 else f"₹{drop_val:.4f}"
        proj_drop_delta_str = f"-₹{abs(max_price_drop):.4f}" if max_price_drop < 0 else f"+₹{max_price_drop:.4f}"

        with d1:
            st.metric(
                "Max 1-Day Low Spike",
                f"{mom_stats['max_drop_pct']:.2f}%",
                delta=drop_delta_str,
            )
            st.caption(f"Happened on: {drop_date_str}")

        with d2:
            st.metric(
                "Avg. Down Move",
                f"{mom_stats['avg_down_move']:.2f}%",
                help="Average percentage decrease on red days only",
            )
        with d3:
            st.metric(
                "Price on Low Spike Day", f"₹{mom_stats['max_drop_close_price']:.4f}"
            )

        with d4:
            st.metric(
                "If Today Spikes Low Same",
                f"₹{projected_drop_price:.4f}",
                delta=proj_drop_delta_str,
                help=f"Projection: Current LTP (₹{current_ltp:.4f}) - Max drop amount (₹{abs(max_price_drop):.4f})",
            )
    else:
        st.info("Not enough historical data for momentum analysis")

    lu = data.get("last_update")
    st.caption(
        f"📅 {data['date']} | Last Update: {lu.strftime('%H:%M:%S') if hasattr(lu, 'strftime') else lu}"
    )

    # Chart Section with Single vs Overlap Mode
    st.markdown("---")

    col_chart_header, col_mode_radio = st.columns([1.5, 2.5])
    with col_chart_header:
        st.subheader("📊 Historical & Swing Chart")
    with col_mode_radio:
        chart_mode = st.radio(
            "Chart View Mode",
            options=["Single Graph", "Overlap Graphs"],
            horizontal=True,
            key=f"chart_mode_{scrip_code}",
            help="Choose 'Single Graph' to view one calendar period (e.g. 1M strictly within current month), or 'Overlap Graphs' to overlay multiple timeframes and compare swings.",
        )

    if chart_mode == "Single Graph":
        col_sel, _ = st.columns([2.5, 1.5])
        with col_sel:
            single_period = st.selectbox(
                "Calendar Duration",
                options=["1M", "3M", "6M", "52W", "15D", "7D"],
                format_func=lambda x: {
                    "1M": "1M (Current Month / MTD)",
                    "3M": "3M (3 Calendar Months)",
                    "6M": "6M (6 Calendar Months)",
                    "52W": "52W (52 Calendar Weeks / 1 Year)",
                    "15D": "15 Days",
                    "7D": "7 Days",
                }.get(x, x),
                index=0,
                key=f"single_period_{scrip_code}",
            )

        fetch_days_map = {
            "1M": 45,
            "3M": 120,
            "6M": 220,
            "52W": 400,
            "15D": 25,
            "7D": 15,
        }
        days_to_fetch = fetch_days_map.get(single_period, 45)

        hist_df = fetch_stock_data(scrip_code, scrip_name, days_to_fetch)
        if hist_df is not None and not hist_df.empty:
            start_dt, end_dt, label = get_calendar_period_dates(single_period)
            metrics = calculate_period_swing_metrics(hist_df, start_dt, end_dt)
            if metrics:
                sub_df = metrics["df"]
                c1, c2, c3, c4 = st.columns(4)
                c1.metric(f"{single_period} High", f"₹{metrics['high']:,.2f}")
                c2.metric(f"{single_period} Low", f"₹{metrics['low']:,.2f}")
                c3.metric(
                    "Swing Range",
                    f"₹{metrics['swing_range']:,.2f}",
                    delta=f"+{metrics['swing_pct']:.2f}% Amplitude",
                )
                c4.metric(
                    "Period Return",
                    f"{metrics['net_return_pct']:+.2f}%",
                    help="Net return from calendar period start to current close",
                )

                fig = create_calendar_single_chart(
                    sub_df, scrip_name, single_period, metrics
                )
                st.plotly_chart(fig, use_container_width=True)
            else:
                st.warning(
                    f"⚠️ No data available for calendar period {single_period}"
                )
        else:
            st.warning(f"⚠️ No historical data available for {scrip_name}")

    else:  # Overlap Graphs
        col_multisel, col_substyle = st.columns([2.5, 1.5])
        with col_multisel:
            overlap_durations = st.multiselect(
                "Select Durations to Overlap (Pick 2 or more)",
                options=["1M", "3M", "6M", "52W"],
                default=["1M", "3M"],
                format_func=lambda x: {
                    "1M": "1M (Current Month)",
                    "3M": "3M (3 Calendar Months)",
                    "6M": "6M (6 Calendar Months)",
                    "52W": "52W (52 Calendar Weeks)",
                }.get(x, x),
                key=f"overlap_durations_{scrip_code}",
                help="Pick 2 or more durations to compare their swings and overlay their boundaries.",
            )
        with col_substyle:
            overlap_view_type = st.radio(
                "Visualization Style",
                options=["📊 Price & Swing Bands", "📈 % Swing Trajectory"],
                horizontal=True,
                key=f"overlap_style_{scrip_code}",
                help="Price & Swing Bands: Candlestick chart with overlaid high/low swing bands and highlighted windows. % Swing Trajectory: Normalized line chart starting at Day 0.",
            )

        if not overlap_durations:
            st.info("👈 Please select at least one duration to compare.")
        else:
            fetch_days_map = {"1M": 45, "3M": 120, "6M": 220, "52W": 400}
            max_days_to_fetch = max(
                [fetch_days_map.get(d, 45) for d in overlap_durations]
            )

            hist_df = fetch_stock_data(
                scrip_code, scrip_name, max_days_to_fetch
            )
            if hist_df is not None and not hist_df.empty:
                metrics_by_dur = {}
                for dur in overlap_durations:
                    s_dt, e_dt, _ = get_calendar_period_dates(dur)
                    m = calculate_period_swing_metrics(hist_df, s_dt, e_dt)
                    if m:
                        metrics_by_dur[dur] = m

                if metrics_by_dur:
                    # Multi-Duration Swing Summary Cards
                    st.markdown("##### 🎯 Multi-Duration Swing Comparison")
                    col_cards = st.columns(len(overlap_durations))
                    for idx, dur in enumerate(overlap_durations):
                        m = metrics_by_dur.get(dur)
                        if not m:
                            continue
                        style = DURATION_STYLES.get(dur, {"color": "#ffa726"})
                        color = style["color"]
                        with col_cards[idx]:
                            with st.container(border=True):
                                st.markdown(
                                    f"<div style='display:flex; justify-content:space-between; align-items:center;'>"
                                    f"<span style='font-size:16px; font-weight:bold; color:{color};'>● {dur} Swing</span>"
                                    f"<span style='font-size:12px; color:#aaa;'>{m['candles']} trading days</span>"
                                    f"</div>",
                                    unsafe_allow_html=True,
                                )
                                c_h, c_l = st.columns(2)
                                c_h.metric("High", f"₹{m['high']:,.2f}")
                                c_l.metric("Low", f"₹{m['low']:,.2f}")

                                net_clr = (
                                    "#00e676"
                                    if m["net_return_pct"] >= 0
                                    else "#ef5350"
                                )
                                st.markdown(
                                    f"<div style='font-size:12.5px; line-height:1.6; margin-top:4px;'>"
                                    f"<b>Swing Range:</b> <span style='color:{color}; font-weight:bold;'>₹{m['swing_range']:,.2f} (+{m['swing_pct']:.2f}%)</span><br/>"
                                    f"<b>Net Move:</b> <span style='color:{net_clr}; font-weight:bold;'>{m['net_return_pct']:+.2f}%</span>"
                                    f"</div>",
                                    unsafe_allow_html=True,
                                )
                                st.progress(
                                    min(
                                        max(
                                            m["position_in_swing"] / 100.0, 0.0
                                        ),
                                        1.0,
                                    ),
                                    text=f"LTP at {m['position_in_swing']:.0f}% of {dur} range",
                                )

                    # Render selected chart view
                    if overlap_view_type == "📊 Price & Swing Bands":
                        order = {"52W": 4, "6M": 3, "3M": 2, "1M": 1}
                        sorted_durs = sorted(
                            overlap_durations,
                            key=lambda d: order.get(d, 0),
                            reverse=True,
                        )
                        longest = sorted_durs[0]
                        master_df = metrics_by_dur[longest]["df"]
                        fig = create_overlap_swing_chart(
                            master_df,
                            scrip_name,
                            overlap_durations,
                            metrics_by_dur,
                        )
                        st.plotly_chart(fig, use_container_width=True)
                    else:
                        fig = create_normalized_trajectory_chart(
                            scrip_name, overlap_durations, metrics_by_dur
                        )
                        st.plotly_chart(fig, use_container_width=True)
                else:
                    st.warning(
                        "⚠️ Could not calculate swing metrics for the selected durations."
                    )
            else:
                st.warning(f"⚠️ No historical data available for {scrip_name}")

if __name__ == "__main__":
    st.set_page_config(page_title="5Paisa Stock Tracker", page_icon="📈", layout="wide")
    app()
