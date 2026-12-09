"""
price_service.py — v4 (DB-only, no CSV)
=========================================
KEY CHANGES vs v3:
  ① SCRIP_MASTER_PATH and all CSV-related globals removed.
  ② _load_scrip_master(), _find_eq_scrip_code() (CSV), _symroot_index etc. removed.
  ③ fetch_current_prices() uses _find_scrip_code_from_db() only.
  ④ _get_scrip_data_for_code() queries DB only.
  scrip_master_cache table is the single source of truth.
"""

import time
import threading
import pandas as pd
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from backend.database import SessionLocal
from sqlalchemy import text
import logging

logger = logging.getLogger(__name__)
# Thread-safe lock for the period cache
_period_cache_lock = threading.Lock()

_client = None
# In-memory cache for period prices: key = scrip_code, value = dict
_period_cache = {}

__all__ = ["_get_client", "_find_scrip_code_from_db", "_get_scrip_data_for_code"]
# ─────────────────────────────────────────────────────────────────────────────
# DB-based ScripCode lookup
# ─────────────────────────────────────────────────────────────────────────────


def _find_scrip_code_from_db(symbol: str) -> tuple[str | None, str | None]:
    sym = str(symbol).strip().upper()
    if not sym:
        return None, None
    db = SessionLocal()
    try:
        row = db.execute(
            text("""
                SELECT scrip_code, scrip_data FROM scrip_master_cache
                WHERE (UPPER(symbol_root) = :sym OR UPPER(name) = :sym)
                  AND exch = 'N' AND exch_type = 'C'
                  AND scrip_code IS NOT NULL AND scrip_code != ''
                ORDER BY CASE WHEN UPPER(symbol_root) = :sym THEN 0 ELSE 1 END
                LIMIT 1
            """),
            {"sym": sym},
        ).first()
        if row and row.scrip_code:
            return str(row.scrip_code).strip(), str(row.scrip_data or "").strip()
        return None, None
    except Exception as e:
        logger.error(
            f"[PriceService] DB ScripCode lookup error for {symbol}: {e}", exc_info=True
        )
        return None, None
    finally:
        db.close()


def _get_scrip_data_for_code(scrip_code: str) -> str:
    """Look up scrip_data for a numeric code from DB."""
    db = SessionLocal()
    try:
        row = db.execute(
            text("""
                SELECT scrip_data FROM scrip_master_cache
                WHERE scrip_code = :code AND scrip_data IS NOT NULL AND scrip_data != ''
                LIMIT 1
            """),
            {"code": str(scrip_code).strip()},
        ).first()
        return (
            str(row.scrip_data).strip() if row and row.scrip_data else str(scrip_code)
        )
    except Exception:
        return str(scrip_code)
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# Canonical resolution
# ─────────────────────────────────────────────────────────────────────────────


def _resolve_canonical(symbol: str) -> str:
    sym = str(symbol).strip().upper()
    if not sym:
        return ""

    db = SessionLocal()
    try:
        row = db.execute(
            text("""
                SELECT sm.canonical_symbol
                FROM user_stock_symbol_mapping usm
                JOIN stock_master_mapping sm ON sm.isin = usm.isin
                WHERE UPPER(usm.symbol) = :sym
                  AND sm.canonical_symbol IS NOT NULL AND sm.canonical_symbol != ''
                LIMIT 1
            """),
            {"sym": sym},
        ).fetchone()
        if row and row.canonical_symbol:
            return row.canonical_symbol.strip().upper()

        row2 = db.execute(
            text("""
                SELECT canonical_symbol FROM stock_master_mapping
                WHERE UPPER(canonical_symbol) = :sym
                LIMIT 1
            """),
            {"sym": sym},
        ).fetchone()
        if row2 and row2.canonical_symbol:
            return row2.canonical_symbol.strip().upper()

        # NEW: safe fallback — match on standard_name for holdings whose broker
        # symbol is a full company name (e.g. "Aditya Birla Fashion") rather
        # than a ticker, but whose ISIN was already resolved into
        # stock_master_mapping via auto_populate. This is DB-exact, not fuzzy.
        row3 = db.execute(
            text("""
                SELECT canonical_symbol FROM stock_master_mapping
                WHERE UPPER(standard_name) = :sym
                  AND canonical_symbol IS NOT NULL AND canonical_symbol != ''
                LIMIT 1
            """),
            {"sym": sym},
        ).fetchone()
        if row3 and row3.canonical_symbol:
            return row3.canonical_symbol.strip().upper()
    except Exception as e:
        logger.error(
            f"[PriceService] _resolve_canonical DB error for {symbol}: {e}",
            exc_info=True,
        )
    finally:
        db.close()

    # REMOVED: the old isin_resolver.resolve_isin(sym) fuzzy fallback.
    # It fuzzy-matched raw broker strings (including full company names with
    # spaces) against a CSV with no ISIN/series guard, which is exactly how
    # "Aditya Birla Fashion" silently resolved to a different, unrelated
    # listed company and displayed that company's live price as ABFRL's.
    # Failing closed here is strictly safer than guessing.
    logger.warning(
        f"[PriceService] Could not resolve canonical symbol for '{symbol}' — "
        f"holding is likely unmapped (missing user_stock_symbol_mapping row). "
        f"Returning empty to avoid a wrong-stock price match."
    )
    return ""

# ─────────────────────────────────────────────────────────────────────────────
# 5paisa client (lazy init)
# ─────────────────────────────────────────────────────────────────────────────


def _get_client(force_refresh=False):
    global _client
    if force_refresh:
        _client = None
    if _client is not None:
        return _client
    try:
        from backend.auth_manager import get_client
    except ImportError:
        from auth_manager import get_client

    _client = get_client()
    logger.info("[PriceService] 5paisa client created")
    return _client


# ─────────────────────────────────────────────────────────────────────────────
# PERIOD HIGH/LOW FETCHING
# ─────────────────────────────────────────────────────────────────────────────


def fetch_period_high_low(
    scrip_code: str, days: int, exchange: str = "N"
) -> tuple[float, float]:
    """
    Fetch (High, Low) for given scrip_code over last `days` calendar days from local DB.
    """
    db = SessionLocal()
    try:
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        
        row = db.execute(
            text("""
                SELECT MAX(high_price), MIN(low_price) 
                FROM historical_prices 
                WHERE scrip_code = :code AND exch = :exch AND trade_date >= :cutoff
            """),
            {"code": str(scrip_code).strip(), "exch": exchange, "cutoff": cutoff}
        ).fetchone()
        
        high = float(row[0]) if row and row[0] is not None else 0.0
        low = float(row[1]) if row and row[1] is not None else 0.0
        
        if high > 0:
            return high, low
            
        alt_exch = "B" if exchange == "N" else "N"
        row_alt = db.execute(
            text("""
                SELECT MAX(high_price), MIN(low_price) 
                FROM historical_prices 
                WHERE scrip_code = :code AND exch = :exch AND trade_date >= :cutoff
            """),
            {"code": str(scrip_code).strip(), "exch": alt_exch, "cutoff": cutoff}
        ).fetchone()
        
        high = float(row_alt[0]) if row_alt and row_alt[0] is not None else 0.0
        low = float(row_alt[1]) if row_alt and row_alt[1] is not None else 0.0
        
        return high, low
    except Exception as e:
        logger.error(f"[PriceService] DB Period fetch error for scrip {scrip_code}, {days}d, exch={exchange}: {e}", exc_info=True)
        return 0.0, 0.0
    finally:
        db.close()


def get_period_prices(scrip_code: str, symbol_name: str = "") -> dict:
    """
    Returns dict with 1M, 3M, 6M, 52W high/low.
    Fetches directly from DB in a single query.
    """
    with _period_cache_lock:
        if scrip_code in _period_cache:
            return _period_cache[scrip_code]

    logger.info(f"[PriceService] Fetching period prices from DB for scrip {scrip_code} ({symbol_name})…")
    
    db = SessionLocal()
    try:
        now = datetime.now()
        date_1m = (now - timedelta(days=30)).strftime("%Y-%m-%d")
        date_3m = (now - timedelta(days=90)).strftime("%Y-%m-%d")
        date_6m = (now - timedelta(days=180)).strftime("%Y-%m-%d")
        date_52w = (now - timedelta(days=365)).strftime("%Y-%m-%d")
        
        row = db.execute(
            text("""
                SELECT 
                    MAX(CASE WHEN trade_date >= :d1m THEN high_price ELSE NULL END) as h1m,
                    MIN(CASE WHEN trade_date >= :d1m THEN low_price ELSE NULL END) as l1m,
                    MAX(CASE WHEN trade_date >= :d3m THEN high_price ELSE NULL END) as h3m,
                    MIN(CASE WHEN trade_date >= :d3m THEN low_price ELSE NULL END) as l3m,
                    MAX(CASE WHEN trade_date >= :d6m THEN high_price ELSE NULL END) as h6m,
                    MIN(CASE WHEN trade_date >= :d6m THEN low_price ELSE NULL END) as l6m,
                    MAX(CASE WHEN trade_date >= :d52w THEN high_price ELSE NULL END) as h52w,
                    MIN(CASE WHEN trade_date >= :d52w THEN low_price ELSE NULL END) as l52w
                FROM historical_prices
                WHERE scrip_code = :code
            """),
            {
                "code": str(scrip_code).strip(), 
                "d1m": date_1m, 
                "d3m": date_3m, 
                "d6m": date_6m, 
                "d52w": date_52w
            }
        ).fetchone()
        
        result = {
            "1m_high": float(row[0]) if row and row[0] is not None else 0.0,
            "1m_low": float(row[1]) if row and row[1] is not None else 0.0,
            "3m_high": float(row[2]) if row and row[2] is not None else 0.0,
            "3m_low": float(row[3]) if row and row[3] is not None else 0.0,
            "6m_high": float(row[4]) if row and row[4] is not None else 0.0,
            "6m_low": float(row[5]) if row and row[5] is not None else 0.0,
            "52w_high": float(row[6]) if row and row[6] is not None else 0.0,
            "52w_low": float(row[7]) if row and row[7] is not None else 0.0,
        }
        
        # Smart fallback if DB fetch returns exactly zeros (e.g. brand new stock added during the day)
        # We can just return the zeros, and let tomorrow's daily_startup populate it.
        # This keeps the UI lightning fast always.
        
        with _period_cache_lock:
            _period_cache[scrip_code] = result
            
        return result
    except Exception as e:
        logger.error(f"[PriceService] DB period fetch failed for scrip {scrip_code}: {e}", exc_info=True)
        return {
            "1m_high": 0.0, "1m_low": 0.0,
            "3m_high": 0.0, "3m_low": 0.0,
            "6m_high": 0.0, "6m_low": 0.0,
            "52w_high": 0.0, "52w_low": 0.0,
        }
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# Live market feed
# ─────────────────────────────────────────────────────────────────────────────


def _batch_market_feed(req_list: list, original_symbols: set) -> dict[str, float]:
    client = _get_client()
    results = {}
    BATCH = 50
    for i in range(0, len(req_list), BATCH):
        batch = req_list[i : i + BATCH]
        try:
            resp = client.fetch_market_feed_scrip(batch)
            items = []
            if isinstance(resp, list):
                items = resp
            elif isinstance(resp, dict):
                items = resp.get("Data", resp.get("data", []))
            logger.info(
                f"[PriceService] batch {i // BATCH}: {len(items)} items received"
            )
            for item in items:
                if not isinstance(item, dict):
                    continue
                ltp = float(item.get("LastRate", 0))
                if ltp <= 0:
                    continue
                sd = str(item.get("ScripData", "")).strip()
                if sd and sd in original_symbols:
                    results[sd] = ltp
                    continue
                sym = str(item.get("Symbol", "")).strip()
                if sym and sym in original_symbols:
                    results[sym] = ltp
        except Exception as e:
            logger.error(f"[PriceService] market feed error: {e}", exc_info=True)
        time.sleep(0.35)
    return results


# ─────────────────────────────────────────────────────────────────────────────
# MAIN PUBLIC FUNCTION — fetch live spot prices
# ─────────────────────────────────────────────────────────────────────────────


def fetch_current_prices(symbols: list[str]) -> dict[str, float]:
    """
    Delegates to backend.services.engine_price_fetch for multi-segment scrip resolution,
    correct NSE/BSE exchange mapping, symbol-keyed responses, and reliable 5paisa market feed.
    """
    try:
        from backend.services.engine_price_fetch import fetch_current_prices as _epf_fetch
        return _epf_fetch(symbols)
    except Exception as e:
        logger.error(f"[PriceService] Error delegating to engine_price_fetch: {e}", exc_info=True)
        return {}
