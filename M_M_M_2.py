import streamlit as st
import plotly.graph_objects as go
from datetime import datetime, timedelta
import pandas as pd
import numpy as np

# from scipy import stats
import sys
import os

current_dir = os.path.dirname(os.path.abspath(__file__))
backend_dir = os.path.dirname(current_dir)
root_dir = os.path.dirname(backend_dir)
for p in (root_dir, backend_dir):
    if p not in sys.path:
        sys.path.insert(0, p)

# other_modules/mmm.py
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
try:
    from auth_manager import get_client
except ImportError:
    try:
        from backend.auth_manager import get_client
    except ImportError:
        get_client = None


def get_adaptive_bucket(std_dev: float) -> float:
    """
    Computes an adaptive bucket width equal to approximately half a standard deviation (σ / 2),
    rounded to a clean increment depending on the stock's volatility.
    """
    if std_dev <= 0 or np.isnan(std_dev):
        return 1.0
    half_std = float(std_dev) / 2.0
    if half_std >= 50:
        return float(round(half_std / 10.0) * 10)
    elif half_std >= 20:
        return float(round(half_std / 5.0) * 5)
    elif half_std >= 5:
        return float(round(half_std))
    elif half_std >= 1:
        return float(round(half_std * 2) / 2)  # nearest 0.5 (1.0, 1.5, 2.0, 2.5...)
    else:
        return float(max(0.05, round(half_std, 2)))


def compute_mmm(symbol: str, scrip_code: int, days: int = 90) -> dict:
    """
    Compute Mean, Median, Mode (range-based with adaptive σ/2 bucket), Std Dev for a stock.
    Returns a dict with stats.
    """
    try:
        client = get_client()
        if not client:
            return {"error": "No client available"}

        end_date = datetime.now().strftime("%Y-%m-%d")
        start_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")

        df = None
        for exch in ("N", "B"):
            try:
                df = client.historical_data(exch, "C", int(scrip_code), "1d", start_date, end_date)
                if df is not None and not df.empty:
                    break
            except Exception:
                continue
        if df is None or df.empty:
            return {"error": "No data returned"}

        df["Datetime"] = pd.to_datetime(df["Datetime"])
        df = df.sort_values("Datetime")

        close_prices = df["Close"].values
        mean_price = np.mean(close_prices)
        median_price = np.median(close_prices)
        std_dev = np.std(close_prices, ddof=1)

        # Range-based Mode using adaptive σ/2 bucket
        mode_range_width = get_adaptive_bucket(std_dev)
        price_min = np.floor(close_prices.min() / mode_range_width) * mode_range_width
        price_max = np.ceil(close_prices.max() / mode_range_width) * mode_range_width
        if price_max == price_min:
            price_max = price_min + mode_range_width
        bins = np.arange(price_min, price_max + mode_range_width, mode_range_width)
        counts, edges = np.histogram(close_prices, bins=bins)
        best_idx = np.argmax(counts)
        mode_low = edges[best_idx]
        mode_high = edges[best_idx + 1]
        mode_count = int(counts[best_idx])

        return {
            "mean": round(mean_price, 4),
            "median": round(median_price, 4),
            "mode_low": round(mode_low, 4),
            "mode_high": round(mode_high, 4),
            "mode_count": mode_count,
            "mode_bucket": mode_range_width,
            "std_dev": round(std_dev, 4),
        }
    except Exception as e:
        return {"error": str(e)}


# ==================== PATH SETUP ====================
current_file_path = os.path.abspath(__file__)
current_dir = os.path.dirname(current_file_path)
PROJECT_ROOT = os.path.dirname(current_dir)

if PROJECT_ROOT not in sys.path:
    sys.path.append(PROJECT_ROOT)

CSV_PATH = os.path.join(PROJECT_ROOT, "ScripMaster_all.csv")

# ==================== IMPORTS FROM PARENT ====================
try:
    from auth_manager import get_client
except ImportError:
    pass

try:
    from db_helper import get_all_stocks, search_stocks as db_search_stocks

    DB_AVAILABLE = True
except ImportError:
    DB_AVAILABLE = False

# ==================== HELPER FUNCTIONS ====================
# (Kept outside app() so they are cached globally)


@st.cache_data
def load_scrip_master():
    try:
        df = pd.read_csv(CSV_PATH)
        df_stocks = df[df["Series"] == "EQ"].copy()
        scrip_dict_by_name = dict(zip(df_stocks["Name"], df_stocks["ScripCode"]))
        scrip_dict_by_symbol = {}
        for name, code in scrip_dict_by_name.items():
            symbol = name.split()[0].strip().upper()
            scrip_dict_by_symbol[symbol] = code
        return scrip_dict_by_name, scrip_dict_by_symbol, df_stocks
    except FileNotFoundError:
        st.error(f"❌ ScripMaster_all.csv not found at: {CSV_PATH}")
        return {}, {}, pd.DataFrame()


@st.cache_data(ttl=300)
def load_database_symbols():
    if not DB_AVAILABLE:
        return []
    try:
        stocks = get_all_stocks()
        symbols = [
            str(stock.get("symbol", "")).strip().upper()
            for stock in stocks
            if stock.get("symbol")
        ]
        return sorted(list(set(symbols)))
    except Exception as e:
        return []


def get_scrip_code_from_csv(symbol_or_name, csv_by_name, csv_by_symbol, csv_df):
    if symbol_or_name in csv_by_symbol:
        return csv_by_symbol[symbol_or_name], symbol_or_name
    if symbol_or_name in csv_by_name:
        return csv_by_name[symbol_or_name], symbol_or_name
    matched = csv_df[csv_df["Name"].str.contains(symbol_or_name, case=False, na=False)]
    if not matched.empty:
        return int(matched.iloc[0]["ScripCode"]), matched.iloc[0]["Name"]
    return None, None



def _get_exchange(client, scrip_code):
    try:
        from datetime import datetime, timedelta
        end_date = datetime.now().strftime("%Y-%m-%d")
        start_date = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
        df = client.historical_data("N", "C", int(scrip_code), "1d", start_date, end_date)
        if df is not None and not df.empty:
            return "N"
    except:
        pass
    return "B"

def get_5paisa_client():
    try:
        from auth_manager import get_client

        return get_client()
    except Exception as e:
        st.error(f"❌ Client error: {str(e)}")
        return None


def fetch_stock_data_with_ranges(scrip_code, scrip_name, days, shared_data=None):
    try:
        from backend.services.analysis_service import _fetch_daily, _fetch_daily_api
        
        # 1. Fetch up to 365 days (or requested days if larger)
        lookback = max(int(days), 365)
        df_full = _fetch_daily(int(scrip_code), lookback)
        if df_full is None or df_full.empty:
            df_full = _fetch_daily_api(int(scrip_code), lookback)

        if df_full is None or not isinstance(df_full, pd.DataFrame) or df_full.empty:
            return None, None

        df_full["Datetime"] = pd.to_datetime(df_full["Datetime"])
        df_full = df_full.sort_values("Datetime")

        now = datetime.now()
        df_main = df_full[df_full["Datetime"] >= (now - timedelta(days=days))]
        if df_main.empty:
            df_main = df_full

        df_1m = df_full[df_full["Datetime"] >= (now - timedelta(days=30))]
        df_3m = df_full[df_full["Datetime"] >= (now - timedelta(days=90))]
        df_52w = df_full[df_full["Datetime"] >= (now - timedelta(days=365))]

        ranges = {
            "month_1_high": (
                df_1m["High"].max() if not df_1m.empty else df_full["High"].max()
            ),
            "month_1_low": (
                df_1m["Low"].min() if not df_1m.empty else df_full["Low"].min()
            ),
            "month_3_high": (
                df_3m["High"].max() if not df_3m.empty else df_full["High"].max()
            ),
            "month_3_low": (
                df_3m["Low"].min() if not df_3m.empty else df_full["Low"].min()
            ),
            "week_52_high": (
                df_52w["High"].max() if not df_52w.empty else df_full["High"].max()
            ),
            "week_52_low": (
                df_52w["Low"].min() if not df_52w.empty else df_full["Low"].min()
            ),
            "current_price": df_main.iloc[-1]["Close"] if not df_main.empty else 0,
        }

        # 🔗 Sync with unified live quote & levels from Spot tab if available
        if shared_data and isinstance(shared_data, dict):
            if shared_data.get("ltp") and shared_data["ltp"] > 0:
                ranges["current_price"] = shared_data["ltp"]
            if shared_data.get("month_1_high") and shared_data["month_1_high"] > 0:
                ranges["month_1_high"] = shared_data["month_1_high"]
            if shared_data.get("month_1_low") and shared_data["month_1_low"] > 0:
                ranges["month_1_low"] = shared_data["month_1_low"]
            if shared_data.get("month_3_high") and shared_data["month_3_high"] > 0:
                ranges["month_3_high"] = shared_data["month_3_high"]
            if shared_data.get("month_3_low") and shared_data["month_3_low"] > 0:
                ranges["month_3_low"] = shared_data["month_3_low"]
            if shared_data.get("week_52_high") and shared_data["week_52_high"] > 0:
                ranges["week_52_high"] = shared_data["week_52_high"]
            if shared_data.get("week_52_low") and shared_data["week_52_low"] > 0:
                ranges["week_52_low"] = shared_data["week_52_low"]

        return df_main, ranges
    except Exception as e:
        st.error(f"❌ Error fetching data: {str(e)}")
        return None, None


def calculate_statistics(df, mode_range_width=None):
    close_prices = df["Close"].values
    mean_price = np.mean(close_prices)
    median_price = np.median(close_prices)
    std_dev = np.std(close_prices, ddof=1)

    # --- Range-based Mode (Adaptive σ / 2 bucket if None) ---
    if mode_range_width is None:
        mode_range_width = get_adaptive_bucket(std_dev)

    price_min = np.floor(close_prices.min() / mode_range_width) * mode_range_width
    price_max = np.ceil(close_prices.max() / mode_range_width) * mode_range_width
    if price_max == price_min:
        price_max = price_min + mode_range_width
    bins = np.arange(price_min, price_max + mode_range_width, mode_range_width)
    counts, edges = np.histogram(close_prices, bins=bins)

    best_idx = np.argmax(counts)
    mode_low = edges[best_idx]
    mode_high = edges[best_idx + 1]
    mode_count = int(counts[best_idx])

    # Actual close prices that fell inside the winning bucket
    mask = (close_prices >= mode_low) & (close_prices <= mode_high)
    mode_prices = np.sort(close_prices[mask])
    # Dates of those prices (aligned by position in df)
    mode_dates = df["Datetime"].values[mask]

    return {
        "mean": mean_price,
        "median": median_price,
        "mode_low": mode_low,
        "mode_high": mode_high,
        "mode_count": mode_count,
        "mode_bucket": mode_range_width,
        "mode_prices": mode_prices,
        "mode_dates": mode_dates,
        "std_dev": std_dev,
    }


def create_statistics_chart(df, scrip_name, stats, ranges, time_range):
    fig = go.Figure()

    # Close price line
    fig.add_trace(
        go.Scatter(
            x=df["Datetime"],
            y=df["Close"],
            mode="lines",
            name="Close Price",
            line=dict(color="#1976d2", width=2.5),
            hovertemplate="<b>%{x}</b><br>Price: ₹%{y:,.4f}<extra></extra>",
        )
    )

    # Mean line
    fig.add_trace(
        go.Scatter(
            x=df["Datetime"],
            y=[stats["mean"]] * len(df),
            mode="lines",
            name=f'Mean: ₹{stats["mean"]:,.4f}',
            line=dict(color="#4CAF50", width=2, dash="dash"),
        )
    )

    # Median line
    fig.add_trace(
        go.Scatter(
            x=df["Datetime"],
            y=[stats["median"]] * len(df),
            mode="lines",
            name=f'Median: ₹{stats["median"]:,.4f}',
            line=dict(color="#2196F3", width=2, dash="dot"),
        )
    )

    # Mode band — highlighted horizontal range
    fig.add_shape(
        type="rect",
        xref="paper",
        yref="y",
        x0=0,
        x1=1,
        y0=stats["mode_low"],
        y1=stats["mode_high"],
        fillcolor="rgba(255,152,0,0.15)",
        line=dict(color="rgba(255,152,0,0.6)", width=1, dash="dot"),
        layer="below",
    )

    # Mode band border lines (top & bottom) in legend
    fig.add_trace(
        go.Scatter(
            x=df["Datetime"],
            y=[stats["mode_high"]] * len(df),
            mode="lines",
            name=f'Mode Zone: ₹{stats["mode_low"]:,.0f}–₹{stats["mode_high"]:,.0f} ({stats["mode_count"]} hits)',
            line=dict(color="#FF9800", width=1.5, dash="dashdot"),
            showlegend=True,
        )
    )
    fig.add_trace(
        go.Scatter(
            x=df["Datetime"],
            y=[stats["mode_low"]] * len(df),
            mode="lines",
            name="Mode Zone Lower",
            line=dict(color="#FF9800", width=1.5, dash="dashdot"),
            showlegend=False,
        )
    )

    # Mode scatter points — actual prices inside the bucket
    if len(stats["mode_dates"]) > 0:
        fig.add_trace(
            go.Scatter(
                x=stats["mode_dates"],
                y=stats["mode_prices"],
                mode="markers",
                name=f'Mode Hits ({stats["mode_count"]})',
                marker=dict(
                    color="#FF9800",
                    size=9,
                    symbol="circle",
                    line=dict(color="#fff", width=1.5),
                ),
                hovertemplate="<b>%{x}</b><br>Price: ₹%{y:,.4f}<br><i>Inside mode zone</i><extra></extra>",
            )
        )

    # Current Price
    fig.add_trace(
        go.Scatter(
            x=df["Datetime"],
            y=[ranges["current_price"]] * len(df),
            mode="lines",
            name=f'Current: ₹{ranges["current_price"]:,.4f}',
            line=dict(color="#FFEB3B", width=2, dash="solid"),
        )
    )

    # Ranges (1M, 3M, 52W)
    fig.add_trace(
        go.Scatter(
            x=df["Datetime"],
            y=[ranges["month_1_high"]] * len(df),
            mode="lines",
            name="1M High",
            line=dict(color="#00E676", width=1.5, dash="dash"),
        )
    )
    fig.add_trace(
        go.Scatter(
            x=df["Datetime"],
            y=[ranges["month_1_low"]] * len(df),
            mode="lines",
            name="1M Low",
            line=dict(color="#FF1744", width=1.5, dash="dash"),
        )
    )
    fig.add_trace(
        go.Scatter(
            x=df["Datetime"],
            y=[ranges["week_52_high"]] * len(df),
            mode="lines",
            name="52W High",
            line=dict(color="#00BFA5", width=1.5, dash="dashdot"),
        )
    )
    fig.add_trace(
        go.Scatter(
            x=df["Datetime"],
            y=[ranges["week_52_low"]] * len(df),
            mode="lines",
            name="52W Low",
            line=dict(color="#D500F9", width=1.5, dash="dashdot"),
        )
    )

    fig.update_layout(
        title=f"📊 {scrip_name} - Price Statistics & Ranges ({time_range})",
        xaxis_title="Date",
        yaxis_title="Price (₹)",
        hovermode="x unified",
        template="plotly_dark",
        height=700,
        legend=dict(orientation="v", yanchor="top", y=0.99, xanchor="right", x=1.15),
    )
    return fig


# ==================== MAIN UI FOR TABS ====================
def render_mmm_tab(scrip_code, scrip_name, default_time_range='90 Days', mode_range_width=None, shared_data=None):
    col1, col2 = st.columns([3, 1])
    with col1:
        st.markdown("<h3 style='margin-top:0;'>📊 Historical Statistics (M.M.M)</h3>", unsafe_allow_html=True)
    with col2:
        time_range = st.selectbox("Select Duration", ['30 Days', '90 Days', '180 Days', '365 Days'], index=['30 Days', '90 Days', '180 Days', '365 Days'].index(default_time_range))

    days_map = {'30 Days': 30, '90 Days': 90, '180 Days': 180, '365 Days': 365}
    days = days_map.get(time_range, 90)

    with st.spinner(f'Fetching {time_range} data for {scrip_name}...'):
        df, ranges = fetch_stock_data_with_ranges(scrip_code, scrip_name, days, shared_data=shared_data)

    if df is not None and not df.empty and ranges is not None:
        stats_data = calculate_statistics(df, mode_range_width)
        used_bucket = stats_data.get('mode_bucket', mode_range_width or 100)
        bucket_label = f"₹{used_bucket:,.0f}" if float(used_bucket).is_integer() else f"₹{used_bucket:,.2f}"

        st.markdown("#### 📈 Statistical Summary")
        col1, col2, col3, col4 = st.columns(4)

        with col1:
            st.markdown(f"""
            <div style='background-color: #1e1e1e; padding: 12px; border-radius: 8px; text-align: center;'>
                <p style='color: #888; margin: 0; font-size: 12px;'>Mean (Average)</p>
                <h3 style='color: #4CAF50; margin: 5px 0;'>₹{stats_data['mean']:,.2f}</h3>
            </div>
            """, unsafe_allow_html=True)

        with col2:
            st.markdown(f"""
            <div style='background-color: #1e1e1e; padding: 12px; border-radius: 8px; text-align: center;'>
                <p style='color: #888; margin: 0; font-size: 12px;'>Median (Middle)</p>
                <h3 style='color: #2196F3; margin: 5px 0;'>₹{stats_data['median']:,.2f}</h3>
            </div>
            """, unsafe_allow_html=True)

        with col3:
            st.markdown(f"""
            <div style='background-color: #1e1e1e; padding: 12px; border-radius: 8px; text-align: center;'>
                <p style='color: #888; margin: 0; font-size: 12px;'>Mode Zone (±{bucket_label} bucket [σ/2])</p>
                <h3 style='color: #FF9800; margin: 5px 0;'>₹{stats_data['mode_low']:,.0f} – ₹{stats_data['mode_high']:,.0f}</h3>
                <p style='color: #4CAF50; margin: 0; font-size: 10px;'>{stats_data['mode_count']} strikes in this range</p>
            </div>
            """, unsafe_allow_html=True)

        with col4:
            st.markdown(f"""
            <div style='background-color: #1e1e1e; padding: 12px; border-radius: 8px; text-align: center;'>
                <p style='color: #888; margin: 0; font-size: 12px;'>Std Deviation</p>
                <h3 style='color: #9C27B0; margin: 5px 0;'>₹{stats_data['std_dev']:,.2f}</h3>
            </div>
            """, unsafe_allow_html=True)

        st.markdown("<br>", unsafe_allow_html=True)

        with st.expander(f"🎯 Mode Zone Detail — ₹{stats_data['mode_low']:,.0f} to ₹{stats_data['mode_high']:,.0f}  ({stats_data['mode_count']} strikes)", expanded=False):
            st.markdown(
                f"<p style='color:#FF9800; font-size:14px;'>The <b>most frequent price zone</b> using an adaptive <b>{bucket_label} (σ/2)</b> bucket width. "
                f"<b>{stats_data['mode_count']}</b> closing prices occurred between "
                f"<b>₹{stats_data['mode_low']:,.0f}</b> and <b>₹{stats_data['mode_high']:,.0f}</b>.</p>",
                unsafe_allow_html=True
            )
            if len(stats_data['mode_prices']) > 0:
                strike_df = pd.DataFrame({
                    'Date': pd.to_datetime(stats_data['mode_dates']).strftime('%Y-%m-%d'),
                    'Close Price (₹)': [f"₹{p:,.4f}" for p in stats_data['mode_prices']]
                })
                st.dataframe(strike_df, use_container_width=True, hide_index=True)
            else:
                st.info("No prices found in this bucket.")

        with st.expander("📐 Standard Deviation Ranges (±1, 2, 3 Sigma)", expanded=False):
            mean_val = stats_data['mean']
            std_val = stats_data['std_dev']
            
            sigma1_plus = mean_val + std_val
            sigma1_minus = mean_val - std_val
            sigma2_plus = mean_val + 2 * std_val
            sigma2_minus = mean_val - 2 * std_val
            sigma3_plus = mean_val + 3 * std_val
            sigma3_minus = mean_val - 3 * std_val
            
            st.markdown(f"""
            <div style='background-color: #1e1e1e; padding: 15px; border-radius: 8px;'>
                <p style='color: #bbb; font-size: 14px; margin-bottom: 10px;'>
                    <b>Mean:</b> ₹{mean_val:,.2f} &nbsp;&nbsp;|&nbsp;&nbsp; <b>Std Deviation (σ):</b> ₹{std_val:,.2f}
                </p>
                <table style='width: 100%; text-align: left; color: #eee; font-size: 14px; border-collapse: collapse;'>
                    <tr style='border-bottom: 1px solid #444;'>
                        <th style='padding: 8px;'>Sigma Level</th>
                        <th style='padding: 8px;'>Addition (Mean + Sigma)</th>
                        <th style='padding: 8px;'>Subtraction (Mean - Sigma)</th>
                    </tr>
                    <tr style='border-bottom: 1px solid #333;'>
                        <td style='padding: 8px;'><b>1 Sigma</b> (±1σ)</td>
                        <td style='padding: 8px; color: #4CAF50;'>₹{sigma1_plus:,.2f}</td>
                        <td style='padding: 8px; color: #FF5252;'>₹{sigma1_minus:,.2f}</td>
                    </tr>
                    <tr style='border-bottom: 1px solid #333;'>
                        <td style='padding: 8px;'><b>2 Sigma</b> (±2σ)</td>
                        <td style='padding: 8px; color: #4CAF50;'>₹{sigma2_plus:,.2f}</td>
                        <td style='padding: 8px; color: #FF5252;'>₹{sigma2_minus:,.2f}</td>
                    </tr>
                    <tr>
                        <td style='padding: 8px;'><b>3 Sigma</b> (±3σ)</td>
                        <td style='padding: 8px; color: #4CAF50;'>₹{sigma3_plus:,.2f}</td>
                        <td style='padding: 8px; color: #FF5252;'>₹{sigma3_minus:,.2f}</td>
                    </tr>
                </table>
            </div>
            """, unsafe_allow_html=True)

        with st.expander("📊 Price Levels", expanded=True):
            st.markdown("""
                <style>
                [data-testid="stMetricValue"] { font-size: 20px !important; }
                [data-testid="stMetricLabel"] { font-size: 12px !important; }
                </style>
            """, unsafe_allow_html=True)

            col1, col2, col3 = st.columns(3)
            col1.metric("Current Price", f"₹{ranges['current_price']:,.4f}")
            col2.metric("1M High", f"₹{ranges['month_1_high']:,.4f}")
            col3.metric("1M Low", f"₹{ranges['month_1_low']:,.4f}")

            col4, col5, col6, col7 = st.columns(4)
            col4.metric("3M High", f"₹{ranges['month_3_high']:,.4f}")
            col5.metric("3M Low", f"₹{ranges['month_3_low']:,.4f}")
            col6.metric("52W High", f"₹{ranges['week_52_high']:,.4f}")
            col7.metric("52W Low", f"₹{ranges['week_52_low']:,.4f}")

        st.markdown("---")

        st.markdown("#### 📉 Price Chart with Statistics & Ranges")
        fig = create_statistics_chart(df, scrip_name, stats_data, ranges, time_range)
        st.plotly_chart(fig, use_container_width=True)

        with st.expander("📋 View Raw Data"):
            display_df = df[['Datetime', 'Open', 'High', 'Low', 'Close', 'Volume']].copy()
            display_df['Datetime'] = display_df['Datetime'].dt.strftime('%Y-%m-%d')
            st.dataframe(display_df, use_container_width=True, height=400)

    else:
        st.error(f"❌ Unable to fetch data for {scrip_name}")
