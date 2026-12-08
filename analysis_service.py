"""
analysis_service.py
===================
Pure calculation functions extracted from reference modules.
No Streamlit. No hardcoded paths. All functions return plain dicts.

Functions:
  get_price_levels(scrip_code)         → LTP, 1M/3M/52W high/low, max spike %
  get_mmm_stats(scrip_code, days=90)   → mean, median, mode, std_dev
  get_seasonal_pattern(scrip_code)     → monthly avg returns + best/worst month
  get_consecutive_trend(scrip_code)    → direction, streak, cumulative %
  get_momentum_score(symbol)           → score (-12 to +12), signal text
"""
from __future__ import annotations

import os
import sys
import math
import json
import numpy as np
import pandas as pd
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
logger = logging.getLogger(__name__)

def _clean_float(v):
    if v is None:
        return 0.0
    # Skip strings entirely (they are not numeric)
    if isinstance(v, str):
        return v
    try:
        f = float(v)
        if math.isnan(f) or math.isinf(f):
            return 0.0
        return f
    except (ValueError, TypeError):
        return 0.0

def _clean_dict(d):
    """Recursively replace NaN/Inf with 0.0 in dict values."""
    if not isinstance(d, dict):
        return d
    cleaned = {}
    for k, v in d.items():
        if isinstance(v, dict):
            cleaned[k] = _clean_dict(v)
        elif isinstance(v, list):
            cleaned[k] = [_clean_dict(item) if isinstance(item, dict) else _clean_float(item) for item in v]
        else:
            cleaned[k] = _clean_float(v)
    return cleaned

# ── resolve project root so auth_manager is importable ───────────────────────
_THIS_DIR    = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.dirname(_THIS_DIR)          # backend/
_PROJECT_ROOT = os.path.dirname(_BACKEND_DIR)       # v4/
for _p in (_BACKEND_DIR, _PROJECT_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

def norm_cdf(x):
    return (1.0 + math.erf(x / math.sqrt(2.0))) / 2.0

def norm_pdf(x):
    return math.exp(-x**2 / 2.0) / math.sqrt(2.0 * math.pi)

def bs_premium(S, K, T, r, sigma, option_type="CE"):
    if T <= 0: return max(S - K, 0) if option_type == "CE" else max(K - S, 0)
    if sigma <= 0: sigma = 1e-5
    d1 = (math.log(S / K) + (r + 0.5 * sigma**2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if option_type == "CE":
        return S * norm_cdf(d1) - K * math.exp(-r * T) * norm_cdf(d2)
    else:
        return K * math.exp(-r * T) * norm_cdf(-d2) - S * norm_cdf(-d1)

def bs_vega(S, K, T, r, sigma):
    if T <= 0: return 0.0
    if sigma <= 0: sigma = 1e-5
    d1 = (math.log(S / K) + (r + 0.5 * sigma**2) * T) / (sigma * math.sqrt(T))
    return S * norm_pdf(d1) * math.sqrt(T)

def _b76(F: float, K: float, T: float, r: float, sig: float, call: bool) -> float:
    df = math.exp(-r * T)
    if T <= 0 or sig <= 0:
        return df * max(F - K, 0.0) if call else df * max(K - F, 0.0)
    d1 = (math.log(F / K) + 0.5 * sig * sig * T) / (sig * math.sqrt(T))
    d2 = d1 - sig * math.sqrt(T)
    return df * (F * norm_cdf(d1) - K * norm_cdf(d2)) if call else df * (K * norm_cdf(-d2) - F * norm_cdf(-d1))

def implied_vol_b76(F: float, K: float, T: float, r: float, price: float, call: bool) -> float | None:
    """
    Bisection solver for Black-76 Implied Volatility using Futures forward.
    Returns IV percentage (e.g. 27.5 for 27.5%), or None for deep ITM with no time value.
    """
    if F <= 0 or K <= 0 or T <= 0 or price <= 0:
        return None
    df = math.exp(-r * T)
    intrinsic = df * (max(F - K, 0.0) if call else max(K - F, 0.0))
    if price <= intrinsic + 1e-4:
        return None  # Deep ITM / no time value -> caller shows 'Deep ITM'
    lo, hi = 1e-4, 5.0
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if _b76(F, K, T, r, mid, call) > price:
            hi = mid
        else:
            lo = mid
    return round(mid * 100.0, 2)

def compute_implied_volatility(spot, strike, premium, dte_days, is_call=True, risk_free_rate=0.07, futures_price=None):
    """
    Computes IV using Black-76 forward model with robust bisection search.
    Returns IV as a percentage (e.g. 45.5 for 45.5%), or 0.0 if unable to converge / deep ITM.
    """
    if premium <= 0 or spot <= 0 or strike <= 0 or dte_days <= 0:
        return 0.0
    T = dte_days / 365.0
    F = float(futures_price) if (futures_price and float(futures_price) > 0) else spot * math.exp(risk_free_rate * T)
    res = implied_vol_b76(F, float(strike), T, risk_free_rate, float(premium), is_call)
    return res if res is not None else 0.0


# ── lazy client (auth_manager lives in project root or backend/) ─────────────
_client = None

def _get_client():
    global _client
    if _client is not None:
        return _client
    try:
        try:
            from backend.auth_manager import get_client
        except ImportError:
            from auth_manager import get_client
        _client = get_client()
    except Exception as e:
        logger.info(f"[AnalysisService] auth_manager error: {e}")
        _client = None
    return _client


_DAILY_OHLCV_CACHE: dict[tuple[str, int], pd.DataFrame | None] = {}


def _save_daily_to_db(scrip_code: int | str, df: pd.DataFrame, exch: str = "N") -> None:
    """Best-effort persistence of daily candles into historical_prices table."""
    if df is None or df.empty:
        return
    try:
        from sqlalchemy import text
        from backend.database import SessionLocal
        
        db = SessionLocal()
        try:
            records = []
            for _, row in df.iterrows():
                dt_val = row.get("Datetime")
                if hasattr(dt_val, "strftime"):
                    tdate = dt_val.strftime("%Y-%m-%d")
                else:
                    tdate = str(dt_val)[:10]
                records.append({
                    "code": str(scrip_code).strip(),
                    "exch": exch,
                    "tdate": tdate,
                    "o": float(row.get("Open", 0.0)),
                    "h": float(row.get("High", 0.0)),
                    "l": float(row.get("Low", 0.0)),
                    "c": float(row.get("Close", 0.0)),
                    "v": int(row.get("Volume", 0) or 0)
                })
            
            insert_sql = text("""
                INSERT IGNORE INTO historical_prices 
                (scrip_code, exch, trade_date, open_price, high_price, low_price, close_price, volume, created_at)
                VALUES (:code, :exch, :tdate, :o, :h, :l, :c, :v, NOW())
            """)
            db.execute(insert_sql, records)
            db.commit()
        finally:
            db.close()
    except Exception as ex:
        logger.debug(f"[AnalysisService] _save_daily_to_db error: {ex}")


def clear_daily_ohlcv_cache():
    """Clear in-memory OHLCV daily cache."""
    _DAILY_OHLCV_CACHE.clear()


def _fetch_daily(scrip_code: int, days: int) -> pd.DataFrame | None:
    """Fetch N calendar days of daily OHLCV from local DB, falling back to 5paisa API if DB has no data. Returns sorted DataFrame or None."""
    code_str = str(scrip_code).strip()
    cache_key = (code_str, days)
    if cache_key in _DAILY_OHLCV_CACHE:
        cached = _DAILY_OHLCV_CACHE[cache_key]
        if cached is not None and not cached.empty:
            return cached.copy()

    # 🚀 In-memory slice: if any cached DataFrame for this scrip_code has >= days, slice it instantly with 0 DB queries!
    cutoff_dt = datetime.now() - timedelta(days=days)
    for (c, cached_days), c_df in list(_DAILY_OHLCV_CACHE.items()):
        if c == code_str and cached_days >= days and c_df is not None and not c_df.empty:
            sliced = c_df[c_df["Datetime"] >= cutoff_dt].copy()
            _DAILY_OHLCV_CACHE[cache_key] = sliced
            return sliced.copy()

    try:
        from sqlalchemy import text
        from backend.database import SessionLocal
        
        db = SessionLocal()
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        try:
            # Query the database for historical_prices
            df = pd.read_sql_query(
                text("""
                    SELECT trade_date as Datetime, open_price as Open, 
                           high_price as High, low_price as Low, 
                           close_price as Close, volume as Volume
                    FROM historical_prices
                    WHERE scrip_code = :code AND trade_date >= :cutoff
                    ORDER BY trade_date ASC
                """),
                db.connection(),
                params={"code": code_str, "cutoff": cutoff}
            )
            if df is not None and not df.empty:
                df["Datetime"] = pd.to_datetime(df["Datetime"])
                _DAILY_OHLCV_CACHE[cache_key] = df
                return df.copy()
        finally:
            db.close()
            
    except Exception as e:
        logger.error(f"[AnalysisService] DB _fetch_daily error: {e}")

    # Fallback: DB had no data (e.g. newly searched stock), fetch from 5paisa API
    try:
        df_api = _fetch_daily_api(int(scrip_code), days)
        if df_api is not None and not df_api.empty:
            df_api["Datetime"] = pd.to_datetime(df_api["Datetime"])
            df_api = df_api.sort_values("Datetime")
            _DAILY_OHLCV_CACHE[cache_key] = df_api
            _save_daily_to_db(scrip_code, df_api)
            return df_api.copy()
    except Exception as e:
        logger.error(f"[AnalysisService] API fallback _fetch_daily error: {e}")

    return None


def batch_prefetch_daily(scrip_codes: list[int | str], days: int = 365) -> None:
    """
    Prefetch daily candles for multiple scrip codes in a SINGLE indexed DB query.
    Populates _DAILY_OHLCV_CACHE[(code, days)] so subsequent indicator calls are 100% in-memory cache hits.
    """
    if not scrip_codes:
        return
    clean_codes = list({str(c).strip() for c in scrip_codes if c and str(c).strip()})
    missing_codes = [c for c in clean_codes if (c, days) not in _DAILY_OHLCV_CACHE]
    if not missing_codes:
        return

    try:
        from sqlalchemy import text
        from backend.database import SessionLocal
        
        db = SessionLocal()
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        try:
            chunk_size = 300
            for i in range(0, len(missing_codes), chunk_size):
                chunk = missing_codes[i:i + chunk_size]
                df = pd.read_sql_query(
                    text("""
                        SELECT scrip_code, trade_date as Datetime, open_price as Open, 
                               high_price as High, low_price as Low, 
                               close_price as Close, volume as Volume
                        FROM historical_prices
                        WHERE scrip_code IN :codes AND trade_date >= :cutoff
                        ORDER BY scrip_code, trade_date ASC
                    """),
                    db.connection(),
                    params={"codes": tuple(chunk), "cutoff": cutoff}
                )
                if df is not None and not df.empty:
                    df["Datetime"] = pd.to_datetime(df["Datetime"])
                    for code_val, group in df.groupby("scrip_code"):
                        c_str = str(code_val).strip()
                        _DAILY_OHLCV_CACHE[(c_str, days)] = group.drop(columns=["scrip_code"]).copy()
                
                # Mark any codes without rows as empty to prevent repeated DB attempts
                for c_str in chunk:
                    if (c_str, days) not in _DAILY_OHLCV_CACHE:
                        _DAILY_OHLCV_CACHE[(c_str, days)] = pd.DataFrame()
        finally:
            db.close()
    except Exception as e:
        logger.error(f"[AnalysisService] batch_prefetch_daily error: {e}")


def _fetch_daily_api(scrip_code: int, days: int) -> pd.DataFrame | None:
    """Fetch N calendar days of daily OHLCV directly from 5paisa API.
    
    Use this instead of _fetch_daily when you need more than ~365 days
    of history (e.g. seasonality needs 7+ years). The local DB only
    stores ~1 year of data, so _fetch_daily cannot satisfy long lookbacks.
    """
    try:
        client = _get_client()
        if client is None:
            logger.info("[AnalysisService] _fetch_daily_api: no 5paisa client")
            return None

        end_date   = datetime.now().strftime("%Y-%m-%d")
        start_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")

        # Try NSE Cash first, then BSE Cash as fallback
        df = None
        for exch in ("N", "B"):
            try:
                df = client.historical_data(exch, "C", int(scrip_code), "1d",
                                            start_date, end_date)
                if df is not None and not df.empty:
                    break
            except Exception:
                continue

        if df is None or df.empty:
            return None

        df["Datetime"] = pd.to_datetime(df["Datetime"])
        df = df.sort_values("Datetime")
        return df

    except Exception as e:
        logger.error(f"[AnalysisService] _fetch_daily_api error: {e}")
        return None


# ─────────────────────────────────────────────────────────────────────────────
# 1. PRICE LEVELS  (ref: spot_app_2.py)
# ─────────────────────────────────────────────────────────────────────────────

def get_price_levels(scrip_code: int) -> dict:
    result: dict = {
        "ltp": 0.0, "prev_close": 0.0, "change": 0.0, "change_pct": 0.0,
        "price_1m_ago": 0.0, "change_1m_pct": 0.0,
        "high_1m": 0.0, "low_1m": 0.0,
        "high_3m": 0.0, "low_3m": 0.0,
        "high_6m": 0.0, "low_6m": 0.0,
        "high_52w": 0.0, "low_52w": 0.0,
        "max_spike_pct": 0.0, "max_spike_date": "",
        "max_drop_pct": 0.0,  "max_drop_date": "",
    }

    try:
        df365 = _fetch_daily(scrip_code, 365)
        if df365 is None or df365.empty:
            return _clean_dict(result)

        # 🛡️ Drop NaN rows to avoid JSON serialization errors
        df365 = df365.dropna(subset=['Close', 'High', 'Low'])
        if df365.empty:
            return _clean_dict(result)

        # Slice sub-windows in-memory (zero extra DB queries)
        now_dt = datetime.now()
        cutoff_30 = now_dt - timedelta(days=30)
        cutoff_90 = now_dt - timedelta(days=90)
        cutoff_180 = now_dt - timedelta(days=180)

        df30 = df365[df365["Datetime"] >= cutoff_30]
        df90 = df365[df365["Datetime"] >= cutoff_90]
        df180 = df365[df365["Datetime"] >= cutoff_180]

        ltp        = float(df365.iloc[-1]["Close"])
        prev_close = float(df365.iloc[-2]["Close"]) if len(df365) > 1 else ltp
        change     = round(ltp - prev_close, 4)
        change_pct = round((change / prev_close) * 100, 2) if prev_close else 0.0

        result.update({
            "ltp":        round(ltp, 4),
            "prev_close": round(prev_close, 4),
            "change":     change,
            "change_pct": change_pct,
            "high_52w":   round(float(np.nanmax(df365["High"].values)), 4),
            "low_52w":    round(float(np.nanmin(df365["Low"].values)), 4),
        })

        if df180 is not None and not df180.empty:
            df180 = df180.dropna(subset=['High', 'Low'])
            if not df180.empty:
                result["high_6m"] = round(float(np.nanmax(df180["High"].values)), 4)
                result["low_6m"]  = round(float(np.nanmin(df180["Low"].values)), 4)
        if df90 is not None and not df90.empty:
            df90 = df90.dropna(subset=['High', 'Low'])
            if not df90.empty:
                result["high_3m"] = round(float(np.nanmax(df90["High"].values)), 4)
                result["low_3m"]  = round(float(np.nanmin(df90["Low"].values)), 4)
        if df30 is not None and not df30.empty:
            df30 = df30.dropna(subset=['High', 'Low', 'Close'])
            if not df30.empty:
                result["high_1m"] = round(float(np.nanmax(df30["High"].values)), 4)
                result["low_1m"]  = round(float(np.nanmin(df30["Low"].values)), 4)
                first_close_1m = float(df30.iloc[0]["Close"])
                result["price_1m_ago"] = round(first_close_1m, 2)
                if first_close_1m > 0 and ltp > 0:
                    result["change_1m_pct"] = round(((ltp - first_close_1m) / first_close_1m) * 100, 2)

        # max single-day spike / drop
        df365["prev_c"]  = df365["Close"].shift(1)
        df365["day_pct"] = (df365["Close"] - df365["prev_c"]) / df365["prev_c"] * 100
        df365.dropna(subset=["day_pct"], inplace=True)

        if not df365.empty:
            spike_idx = df365["day_pct"].idxmax()
            drop_idx  = df365["day_pct"].idxmin()
            result["max_spike_pct"]  = round(float(df365.loc[spike_idx, "day_pct"]), 2)
            result["max_spike_date"] = str(df365.loc[spike_idx, "Datetime"].date())
            result["max_drop_pct"]   = round(float(df365.loc[drop_idx, "day_pct"]), 2)
            result["max_drop_date"]  = str(df365.loc[drop_idx, "Datetime"].date())

    except Exception as e:
        logger.info(f"[AnalysisService] get_price_levels error: {e}")

    return _clean_dict(result)

# ─────────────────────────────────────────────────────────────────────────────
# 2. MMM STATS  (ref: M_M_M_2.py)
# ─────────────────────────────────────────────────────────────────────────────

def get_mmm_stats(scrip_code: int, days: int = 90) -> dict:
    result: dict = {
        "mean": 0.0, "median": 0.0,
        "mode_low": 0.0, "mode_high": 0.0, "mode_count": 0,
        "std_dev": 0.0,
        "band_1s_low": 0.0, "band_1s_high": 0.0,
        "band_2s_low": 0.0, "band_2s_high": 0.0,
        "days_used": 0,
    }
    try:
        df = _fetch_daily(scrip_code, days)
        df = df.dropna(subset=['Close'])            # 🛡️ Remove NaN rows
        if df.empty or len(df) < 5:   # 🛡️ Guard against insufficient data
            return _clean_dict(result)

        closes = df["Close"].values.astype(float)

        # 🛡️ Use NaN-safe numpy functions
        mean   = float(np.nanmean(closes))
        median = float(np.nanmedian(closes))
        std    = float(np.nanstd(closes, ddof=1))

        # range-based mode (adaptive σ/2 bucket)
        std_val = float(std)
        if std_val > 0 and not np.isnan(std_val):
            half_std = std_val / 2.0
            if half_std >= 50:
                bucket = float(round(half_std / 10.0) * 10)
            elif half_std >= 20:
                bucket = float(round(half_std / 5.0) * 5)
            elif half_std >= 5:
                bucket = float(round(half_std))
            elif half_std >= 1:
                bucket = float(round(half_std * 2) / 2)
            else:
                bucket = float(max(0.05, round(half_std, 2)))
        else:
            bucket = 1.0

        p_min  = np.nanmin(closes)
        p_max  = np.nanmax(closes)
        if np.isnan(p_min) or np.isnan(p_max) or p_min == p_max:
            return _clean_dict(result)
        
        p_min = np.floor(p_min / bucket) * bucket
        p_max = np.ceil(p_max / bucket) * bucket
        if p_max == p_min:
            p_max = p_min + bucket
        bins   = np.arange(p_min, p_max + bucket, bucket)
        counts, edges = np.histogram(closes, bins=bins)
        best   = int(np.argmax(counts))

        result.update({
            "mean":        round(mean, 4),
            "median":      round(median, 4),
            "mode_low":    round(float(edges[best]), 4),
            "mode_high":   round(float(edges[best + 1]), 4),
            "mode_count":  int(counts[best]),
            "mode_bucket": bucket,
            "std_dev":     round(std, 4),
            "band_1s_low":  round(mean - std, 4),
            "band_1s_high": round(mean + std, 4),
            "band_2s_low":  round(mean - 2 * std, 4),
            "band_2s_high": round(mean + 2 * std, 4),
            "days_used":   len(closes),
        })
    except Exception as e:
        logger.info(f"[AnalysisService] get_mmm_stats error: {e}")

    return _clean_dict(result)
# ─────────────────────────────────────────────────────────────────────────────
# 3. SEASONAL PATTERN  (ref: seasonal.py)
# ─────────────────────────────────────────────────────────────────────────────

_MONTH_NAMES = ["Jan","Feb","Mar","Apr","May","Jun",
                "Jul","Aug","Sep","Oct","Nov","Dec"]

# to change seasonal data points
def get_seasonal_pattern(scrip_code: int = None, years: int = 7, symbol: str = None) -> dict:
    result: dict = {
        "months": [],
        "best_month": "",
        "worst_month": "",
        "current_month_rank": "neutral",
    }
    try:
        df = _fetch_daily_api(int(scrip_code), years * 365 + 30) if scrip_code else None
        
        # Fallback to yfinance if 5paisa returned nothing
        if df is None or df.empty:
            lookup_sym = symbol
            if not lookup_sym and scrip_code:
                try:
                    from backend.database import SessionLocal
                    from sqlalchemy import text
                    db_temp = SessionLocal()
                    try:
                        row = db_temp.execute(text("SELECT symbol_root FROM scrip_master_cache WHERE scrip_code = :c LIMIT 1"), {"c": str(scrip_code)}).first()
                        if row and row.symbol_root:
                            lookup_sym = row.symbol_root.strip().upper()
                    finally:
                        db_temp.close()
                except Exception:
                    pass

            if lookup_sym:
                try:
                    import yfinance as yf
                    clean_sym = str(lookup_sym).strip().upper().split()[0]
                    ticker = f"{clean_sym}.NS"
                    tk = yf.Ticker(ticker)
                    df_yf = tk.history(period=f"{years}y")
                    if df_yf is not None and not df_yf.empty:
                        df_yf = df_yf.reset_index()
                        if "Date" in df_yf.columns:
                            df_yf = df_yf.rename(columns={"Date": "Datetime"})
                        df_yf['Datetime'] = pd.to_datetime(df_yf['Datetime']).dt.tz_localize(None)
                        df = df_yf[['Datetime', 'Close']].dropna()
                except Exception as yf_err:
                    logger.debug(f"[AnalysisService] get_seasonal_pattern yfinance fallback error: {yf_err}")

        if df is None or df.empty:
            return _clean_dict(result)

        df = df.set_index("Datetime")
        monthly = df["Close"].resample("ME").agg(["first", "last"])
        monthly.columns = ["open_m", "close_m"]
        monthly["ret"] = (monthly["close_m"] - monthly["open_m"]) / monthly["open_m"] * 100
        monthly["month"] = monthly.index.month

        rows = []
        for m in range(1, 13):
            grp = monthly[monthly["month"] == m]
            if grp.empty:
                continue
            green = int((grp["ret"] > 0).sum())
            total = len(grp)
            rows.append({
                "month_num": m,
                "name":      _MONTH_NAMES[m - 1],
                "avg_ret":   round(float(grp["ret"].mean()), 4),
                "win_rate":  round((green / total) * 100, 1),
                "green":     green,
                "red":       total - green,
                "total":     total,
            })

        if rows:
            # Calculate strict Best and Worst months
            best_months = [r for r in rows if r["avg_ret"] > 3.0 and r["win_rate"] > 70.0]
            worst_months = [r for r in rows if r["avg_ret"] < -3.0 and r["win_rate"] < 30.0]
            
            cur_m = datetime.now().month
            
            rank = "neutral"
            if any(r["month_num"] == cur_m for r in best_months):
                rank = "best"
            elif any(r["month_num"] == cur_m for r in worst_months):
                rank = "worst"
                
            best_month_names = ", ".join(r["name"] for r in best_months)
            worst_month_names = ", ".join(r["name"] for r in worst_months)
            
            result.update({
                "months":              rows,
                "best_month":          best_month_names if best_month_names else "None",
                "worst_month":         worst_month_names if worst_month_names else "None",
                "current_month_rank":  rank,
            })
    except Exception as e:
        logger.info(f"[AnalysisService] get_seasonal_pattern error: {e}")

    return _clean_dict(result)

# ─────────────────────────────────────────────────────────────────────────────
# 4. CONSECUTIVE TREND  (ref: movement.py — mirrors check_trend_pattern() exactly
#    so the wishlist badge and the backend alert cron always agree on what
#    counts as a "trend". Same thresholds as movement.py:
#      TREND_CONSECUTIVE_DAYS = 7   (N consecutive same-direction closes)
#      TREND_CUMULATIVE_PCT   = 15.0 (cumulative % move over TREND_WINDOW_DAYS)
#      TREND_WINDOW_DAYS      = 7
# ─────────────────────────────────────────────────────────────────────────────

TREND_CONSECUTIVE_DAYS = 7
TREND_CUMULATIVE_PCT   = 15.0
TREND_WINDOW_DAYS      = 7


def get_consecutive_trend(scrip_code: int, window: int = 30, streak_target: int = None) -> dict:
    """
    Returns the SAME trend classification movement.py's backend cron uses to
    fire alerts, so the wishlist UI and the email alerts never disagree.

    Two independent checks (either can trigger):
      A) Last TREND_CONSECUTIVE_DAYS candles all closed in the same direction.
      B) Cumulative % move over the last TREND_WINDOW_DAYS trading days
         exceeds ±TREND_CUMULATIVE_PCT.

    Returns:
    """
    result: dict = {
        "direction": "FLAT",
        "streak": 0,
        "cumulative_pct": 0.0,
        "last_close": 0.0,
        "consecutive_triggered": False,
        "cumulative_triggered": False,
    }
    try:
        df = _fetch_daily(scrip_code, max(window, TREND_WINDOW_DAYS) + 10)
        if df is None or len(df) < 3:
            return _clean_dict(result)

        closes = df["Close"].values.astype(float)
        result["last_close"] = round(float(closes[-1]), 4)

        # ── Raw streak (uncapped) — used for the UI badge ──────────────────
        streak    = 0
        direction = "FLAT"
        for i in range(len(closes) - 1, 0, -1):
            diff = closes[i] - closes[i - 1]
            cur_dir = "UP" if diff > 0 else ("DOWN" if diff < 0 else "FLAT")
            if streak == 0:
                direction = cur_dir
                streak    = 1
            elif cur_dir == direction:
                streak += 1
            else:
                break

        cum_pct_streak = 0.0
        if streak >= 2 and direction != "FLAT":
            base = closes[-(streak + 1)] if len(closes) > streak else closes[0]
            cum_pct_streak = round((closes[-1] - base) / base * 100, 2) if base else 0.0

        result.update({
            "direction": direction,
            "streak": streak,
            "cumulative_pct": cum_pct_streak,
        })

        # ── Rule A: exact TREND_CONSECUTIVE_DAYS same-direction check ──────
        target_streak = streak_target if streak_target is not None else TREND_CONSECUTIVE_DAYS
        if len(closes) >= target_streak + 1:
            wnd = closes[-(target_streak + 1):]
            day_moves = [wnd[i + 1] - wnd[i] for i in range(len(wnd) - 1)]
            all_down = all(m < 0 for m in day_moves)
            all_up   = all(m > 0 for m in day_moves)
            if all_down or all_up:
                result["consecutive_triggered"] = True

        # ── Rule B: cumulative % over TREND_WINDOW_DAYS ────────────────────
        if len(closes) >= TREND_WINDOW_DAYS + 1:
            base_price = closes[-(TREND_WINDOW_DAYS + 1)]
            cum_pct_window = ((closes[-1] - base_price) / base_price * 100) if base_price else 0.0
            if abs(cum_pct_window) >= TREND_CUMULATIVE_PCT:
                result["cumulative_triggered"] = True
                # Prefer the window-based % when this rule is the one that fired
                result["cumulative_pct"] = round(cum_pct_window, 2)
                result["direction"] = "UP" if cum_pct_window > 0 else "DOWN"

    except Exception as e:
        logger.info(f"[AnalysisService] get_consecutive_trend error: {e}")

    return _clean_dict(result)
# ─────────────────────────────────────────────────────────────────────────────
# 5. MOMENTUM SCORE  (ref: analyst.py / stock_signal_pro)
# ─────────────────────────────────────────────────────────────────────────────

def get_momentum_score(symbol: str, rsi_period: int = 14, scrip_code: int = None) -> dict:
    result: dict = {
        "score": 0.0, "signal": "HOLD",
        "rsi": 50.0, "rsi_signal": "Neutral",
        "macd_signal": "Neutral", "ma_signal": "Neutral",
        "vol_ratio": 0.0, "avg_vol_20d": 0,
        "error": "",
    }
    try:
        if not scrip_code:
            from sqlalchemy import text
            from backend.database import SessionLocal
            
            db = SessionLocal()
            try:
                row = db.execute(
                    text("""
                        SELECT scrip_code FROM scrip_master_cache
                        WHERE (UPPER(symbol_root) = :sym OR UPPER(name) = :sym)
                        AND exch = 'N' AND exch_type = 'C'
                        AND scrip_code IS NOT NULL AND scrip_code != ''
                        LIMIT 1
                    """),
                    {"sym": symbol.upper()}
                ).first()
                if row and row.scrip_code:
                    scrip_code = int(row.scrip_code)
            finally:
                db.close()
                
            if not scrip_code:
                result["error"] = "Symbol scrip_code not found"
                return _clean_dict(result)

        df = _fetch_daily(scrip_code, 120)  # Need enough days for 50 EMA and RSI
        if df is None or df.empty or len(df) < 50:
            result["error"] = "Not enough historical data from 5paisa"
            return _clean_dict(result)

        # RSI
        delta = df["Close"].diff()
        gain  = delta.where(delta > 0, 0).rolling(rsi_period).mean()
        loss  = (-delta.where(delta < 0, 0)).rolling(rsi_period).mean()
        rsi   = float((100 - 100 / (1 + gain / loss)).iloc[-1])

        # MACD
        ema12 = df["Close"].ewm(span=12, adjust=False).mean()
        ema26 = df["Close"].ewm(span=26, adjust=False).mean()
        macd  = ema12 - ema26
        sig   = macd.ewm(span=9, adjust=False).mean()

        # MAs
        sma20 = df["Close"].rolling(20).mean()
        sma50 = df["Close"].rolling(50).mean()

        # Bollinger
        std_b  = df["Close"].rolling(20).std()
        bb_up  = sma20 + 2 * std_b
        bb_lo  = sma20 - 2 * std_b

        price      = float(df["Close"].iloc[-1])
        prev_price = float(df["Close"].iloc[-2])

        score = 0.0

        # 1 RSI
        if rsi < 30:   score += 2; rsi_sig = "OVERSOLD ↑"
        elif rsi < 40: score += 1; rsi_sig = "Mildly Oversold"
        elif rsi > 70: score -= 2; rsi_sig = "OVERBOUGHT ↓"
        elif rsi > 60: score -= 1; rsi_sig = "Mildly Overbought"
        else:                       rsi_sig = "Neutral"

        # 2 MACD
        m_cur  = float(macd.iloc[-1]); m_prv = float(macd.iloc[-2])
        s_cur  = float(sig.iloc[-1]);  s_prv = float(sig.iloc[-2])
        if m_cur > s_cur and m_prv <= s_prv: score += 2; mac_sig = "BULLISH CROSS ↑"
        elif m_cur > s_cur:                  score += 1; mac_sig = "Bullish"
        elif m_cur < s_cur and m_prv >= s_prv: score -= 2; mac_sig = "BEARISH CROSS ↓"
        elif m_cur < s_cur:                  score -= 1; mac_sig = "Bearish"
        else:                                             mac_sig = "Neutral"

        # 3 MA trend
        s20 = float(sma20.iloc[-1]); s50 = float(sma50.iloc[-1])
        if price > s20 > s50:   score += 2; ma_sig = "STRONG UPTREND ↑"
        elif s20 > s50:         score += 1; ma_sig = "Uptrend"
        elif price < s20 < s50: score -= 2; ma_sig = "STRONG DOWNTREND ↓"
        elif s20 < s50:         score -= 1; ma_sig = "Downtrend"
        else:                               ma_sig = "Neutral"

        # 4 Bollinger
        bb_lo_v = float(bb_lo.iloc[-1]); bb_up_v = float(bb_up.iloc[-1])
        if price < bb_lo_v:   score += 1.5
        elif price > bb_up_v: score -= 1.5

        # 5 volume
        if result["avg_vol_20d"] > 0 and result.get("vol_ratio", 1) > 1.5:
            score += 0.5 if score > 0 else -0.5

        # Signal label
        if   score >= 6:  sig_label = "STRONG BUY"
        elif score >= 3:  sig_label = "BUY"
        elif score <= -6: sig_label = "STRONG SELL"
        elif score <= -3: sig_label = "SELL"
        else:             sig_label = "HOLD"

        result.update({
            "score":       round(score, 1),
            "signal":      sig_label,
            "rsi":         round(rsi, 1),
            "rsi_signal":  rsi_sig,
            "macd_signal": mac_sig,
            "ma_signal":   ma_sig,
        })
    except Exception as e:
        result["error"] = str(e)

    return _clean_dict(result)

# ─────────────────────────────────────────────────────────────────────────────
# 6. HOLDING INTELLIGENCE  (ref: combined_PL2.py, score.py)
# ─────────────────────────────────────────────────────────────────────────────

def get_holding_intel(user_id: int, symbol: str, current_price: float, ca_portfolio: dict = None, holding_row = None) -> dict:
    result: dict = {
        "held": False,
        "qty": 0.0, "avg_buy_price": 0.0,
        "buy_date": "", "holding_days": 0,
        "term": "SHORT",
        "pnl": 0.0, "pnl_pct": 0.0, "xirr_approx": 0.0,
        "signal": "MONITOR", "signal_reason": "Stock not held",
        "confidence_add": 0,
    }
    try:
        row = holding_row
        resolved_isin = ""
        if row is None and user_id:
            from backend.database import SessionLocal
            from sqlalchemy import text
            db = SessionLocal()
            try:
                sym_up = symbol.strip().upper()
                row = db.execute(text("""
                    SELECT quantity, avg_buy_price, first_buy_date, COALESCE(isin, '') AS isin
                    FROM holdings
                    WHERE user_id = :uid
                      AND UPPER(symbol) = :sym
                      AND quantity > 0
                    LIMIT 1
                """), {"uid": user_id, "sym": sym_up}).first()

                if row is None:
                    # Fallback: match holding by ISIN (supports stocks synced/added to wishlist by ISIN)
                    isin_row = db.execute(text("""
                        SELECT COALESCE(
                            NULLIF((SELECT isin FROM wishlists WHERE user_id = :uid AND UPPER(symbol) = :sym AND isin IS NOT NULL AND isin != '' LIMIT 1), ''),
                            NULLIF((SELECT isin FROM user_stock_symbol_mapping WHERE user_id = :uid AND UPPER(symbol) = :sym AND isin IS NOT NULL AND isin != '' LIMIT 1), ''),
                            NULLIF((SELECT isin FROM stock_master_mapping WHERE UPPER(canonical_symbol) = :sym AND isin IS NOT NULL AND isin != '' LIMIT 1), ''),
                            ''
                        ) AS isin
                    """), {"uid": user_id, "sym": sym_up}).first()
                    resolved_isin = (isin_row.isin or "").strip().upper() if isin_row else ""
                    if resolved_isin:
                        row = db.execute(text("""
                            SELECT quantity, avg_buy_price, first_buy_date, COALESCE(isin, '') AS isin
                            FROM holdings
                            WHERE user_id = :uid
                              AND UPPER(isin) = :isin
                              AND quantity > 0
                            LIMIT 1
                        """), {"uid": user_id, "isin": resolved_isin}).first()
            finally:
                db.close()

        if row is None:
            return _clean_dict(result)

        qty        = float(row.quantity)
        avg_price  = float(row.avg_buy_price)
        buy_date_s = str(row.first_buy_date or "")

        # ── Corporate-action correction ─────────────────────────────────
        # `holdings` is built by the plain FIFO engine (engine.py), which
        # does NOT apply splits/bonus/merger/demerger adjustments. A
        # separate CA-aware engine (holdings_engine.py) does, but was
        # previously only wired into the "Holdings / Stock Master" tab —
        # not here — so any stock with a corporate action showed the
        # wrong qty/avg cost (and therefore wrong P&L, XIRR, and signal)
        # everywhere else in the app (wishlist Decision Matrix, My
        # Holdings tab, suggestion engine, etc). If CA-aware data is
        # available and differs, prefer it.
        try:
            if ca_portfolio is None and user_id:
                from backend.services.holdings_engine import compute_ca_aware_holdings
                ca_portfolio = compute_ca_aware_holdings(user_id)
            if ca_portfolio:
                row_isin = (getattr(row, "isin", "") or resolved_isin or "").strip().upper()
                for _isin_key, _state in ca_portfolio.items():
                    _state_sym = str(_state.get("symbol", "")).strip().upper()
                    _isin_match = bool(row_isin and str(_isin_key).strip().upper() == row_isin)
                    if _state_sym == symbol.strip().upper() or _isin_match:
                        ca_qty = round(float(_state.get("qty", 0) or 0), 4)
                        if ca_qty >= 0.01:
                            ca_invested = float(_state.get("invested_value", 0) or 0)
                            ca_avg = round(ca_invested / ca_qty, 4) if ca_qty > 0 else 0.0
                            ca_first_buy = str(_state.get("first_buy_date", "") or "")
                            if ca_qty != qty or abs(ca_avg - avg_price) > 0.005:
                                logger.info(
                                    f"[AnalysisService] CA-adjusted holding for {symbol} "
                                    f"(user {user_id}): qty {qty}→{ca_qty}, "
                                    f"avg ₹{avg_price:.4f}→₹{ca_avg:.4f}"
                                )
                            qty = ca_qty
                            avg_price = ca_avg
                            if ca_first_buy:
                                buy_date_s = ca_first_buy
                        break
        except Exception as e:
            logger.info(f"[AnalysisService] CA-aware holdings lookup skipped: {e}")

        holding_days = 0
        if buy_date_s:
            try:
                buy_dt       = datetime.strptime(buy_date_s[:10], "%Y-%m-%d")
                holding_days = (datetime.now() - buy_dt).days
            except Exception:
                pass

        pnl     = round((current_price - avg_price) * qty, 2)
        pnl_pct = round((current_price - avg_price) / avg_price * 100, 2) if avg_price else 0.0
        term    = "LONG" if holding_days > 365 else "SHORT"

        # XIRR approximation = annualised return
        xirr_approx = 0.0
        if holding_days > 0 and avg_price > 0:
            xirr_approx = round(
                ((current_price / avg_price) ** (365.0 / holding_days) - 1) * 100, 1
            )

        # signal logic
        # NOTE: This used to independently decide SELL/HOLD using its own
        # thresholds (5% short-term profit, 50% XIRR, -10% loss). That
        # duplicated — and frequently contradicted — the Decision Matrix
        # verdict rendered in wishlist_ui.py, which is the single source
        # of truth for "what should I do" on the wishlist row. This
        # function now only reports MONITOR as a neutral status; the
        # actionable verdict lives in _render_decision_matrix().
        signal         = "MONITOR"
        signal_reason  = "Continue holding"
        confidence_add = 0

        # 🛡️ Safeguard NaN values for JSON
        import math
        pnl = 0.0 if math.isnan(pnl) else pnl
        pnl_pct = 0.0 if math.isnan(pnl_pct) else pnl_pct
        xirr_approx = 0.0 if math.isnan(xirr_approx) else xirr_approx
        current_price = 0.0 if math.isnan(current_price) else current_price

        result.update({
            "held":           True,
            "qty":            qty,
            "avg_buy_price":  round(avg_price, 4),
            "buy_date":       buy_date_s[:10],
            "holding_days":   holding_days,
            "term":           term,
            "pnl":            pnl,
            "pnl_pct":        pnl_pct,
            "xirr_approx":    xirr_approx,
            "signal":         signal,
            "signal_reason":  signal_reason,
            "confidence_add": confidence_add,
        })
    except Exception as e:
        logger.info(f"[AnalysisService] get_holding_intel error: {e}")

    return _clean_dict(result)

# ─────────────────────────────────────────────────────────────────────────────
# 7. OPTIONS MATH HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def get_iv_std_dev_bands(spot: float, iv_pct: float, dte: int) -> dict:
    """
    Calculates 1 standard deviation price bands based on implied volatility.
    1σ move = spot * (IV / 100) * sqrt(DTE / 365)
    Returns { "1_sd_move": float, "1_sd_up": float, "1_sd_down": float }
    """
    try:
        if not spot or not iv_pct or dte < 0:
            return {"1_sd_move": 0.0, "1_sd_up": 0.0, "1_sd_down": 0.0}
        
        move = spot * (iv_pct / 100.0) * math.sqrt(max(dte, 1) / 365.0)
        return {
            "1_sd_move": round(move, 4),
            "1_sd_up": round(spot + move, 4),
            "1_sd_down": round(spot - move, 4)
        }
    except Exception as e:
        logger.info(f"[AnalysisService] get_iv_std_dev_bands error: {e}")
        return {"1_sd_move": 0.0, "1_sd_up": 0.0, "1_sd_down": 0.0}

def compute_option_greeks(S: float, K: float, T: float, r: float, sigma: float, option_type: str = "CE") -> dict:
    """
    Returns Delta, Gamma, Theta, Vega for a European option using Black-Scholes.
    """
    try:
        if S <= 0 or K <= 0 or T <= 0 or sigma <= 0:
            return {"delta": 0.0, "gamma": 0.0, "theta_per_day": 0.0, "vega": 0.0}
        
        d1 = (math.log(S/K) + (r + 0.5*sigma**2)*T) / (sigma*math.sqrt(T))
        d2 = d1 - sigma*math.sqrt(T)
        
        delta = norm_cdf(d1) if option_type == "CE" else norm_cdf(d1) - 1.0
        gamma = norm_pdf(d1) / (S * sigma * math.sqrt(T))
        theta = (-(S * norm_pdf(d1) * sigma) / (2*math.sqrt(T)) - r*K*math.exp(-r*T)*norm_cdf(d2 if option_type=="CE" else -d2)) / 365.0
        vega = S * norm_pdf(d1) * math.sqrt(T) / 100.0
        
        return {"delta": round(delta, 4), "gamma": round(gamma, 6), "theta_per_day": round(theta, 4), "vega": round(vega, 4)}
    except Exception as e:
        logger.info(f"[AnalysisService] compute_option_greeks error: {e}")
        return {"delta": 0.0, "gamma": 0.0, "theta_per_day": 0.0, "vega": 0.0}

def compute_option_trade_metrics(spot: float, strike: float, premium: float, lot_size: int, dte_days: int, iv_pct: float = 0, option_type: str = "PE", risk_free: float = 0.07) -> dict:
    """
    Complete trade metrics for a short option position.
    """
    try:
        total_income = round(premium * lot_size, 2)
        ann_yield = round((premium / spot) * (365 / max(dte_days, 1)) * 100, 2) if spot > 0 else 0.0
        
        breakeven = round(strike - premium, 2) if option_type == "PE" else round(strike + premium, 2)
        
        T = max(dte_days, 1) / 365.0
        sigma = (iv_pct / 100.0) if iv_pct > 0 else 0.25
        greeks = compute_option_greeks(spot, strike, T, risk_free, sigma, option_type)
        prob_of_profit = round((1 - abs(greeks["delta"])) * 100, 1) if greeks["delta"] != 0 else 0.0
        
        sd_bands = get_iv_std_dev_bands(spot, iv_pct, dte_days)
        max_risk = round(breakeven * lot_size, 2) if option_type == "PE" else None
        
        return {
            "total_income": total_income,
            "annualized_yield_pct": ann_yield,
            "breakeven": breakeven,
            "prob_of_profit": prob_of_profit,
            "max_risk": max_risk,
            "greeks": greeks,
            "sd_bands": sd_bands,
        }
    except Exception as e:
        logger.info(f"[AnalysisService] compute_option_trade_metrics error: {e}")
        return {}

def compute_support_resistance(scrip_code: int, days: int = 90) -> dict:
    """
    Computes support/resistance levels using pivot points based on recent timeframe.
    """
    try:
        if not scrip_code: return {}
        df = _fetch_daily(scrip_code, days)
        if df.empty: return {}
        
        H = float(df["High"].max())
        L = float(df["Low"].min())
        C = float(df["Close"].iloc[-1])
        
        pivot = (H + L + C) / 3.0
        R1 = 2*pivot - L
        S1 = 2*pivot - H
        R2 = pivot + (H-L)
        S2 = pivot - (H-L)
        R3 = H + 2*(pivot-L)
        S3 = L - 2*(H-pivot)
        
        return {
            "pivot": round(pivot, 2),
            "supports": [round(S1, 2), round(S2, 2), round(S3, 2)],
            "resistances": [round(R1, 2), round(R2, 2), round(R3, 2)]
        }
    except Exception as e:
        logger.info(f"[AnalysisService] compute_support_resistance error: {e}")
        return {}
