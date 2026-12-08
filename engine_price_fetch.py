"""
engine_price_fetch.py  — v7  (DB-only, no CSV path)
=====================================================
KEY CHANGES vs v6:
  ① SCRIP_MASTER_PATH completely removed.
  ② _load_scrip_master(), _build_indexes(), reload_scrip_master() removed.
  ③ All CSV index globals (_eq_name_index, _eq_data_index, etc.) removed.
  ④ _find_eq_scrip_code() is now DB-only.
  ⑤ _get_scrip_data_for_code() is now DB-only.
  ⑥ get_fno_info() is now DB-only (no CSV fallback step).
  ⑦ debug_lookup() queries scrip_master_cache directly.
  scrip_master_cache table (populated via Upload & Manage) is the single source.
"""

from __future__ import annotations

import re
import time
import pandas as pd
import json
from datetime import datetime, date
from concurrent.futures import ThreadPoolExecutor
import yfinance as yfinance
import sys
import os
# Add the backend folder to the path so it can find auth_manager.py
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
import logging

logger = logging.getLogger(__name__)

_MONTHS = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}


def _normalise(symbol: str) -> str:
    s = str(symbol).strip().upper()
    for suffix in ("_EQ", "_NSE", "_BSE"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
    return s


def reload_scrip_master() -> bool:
    """No-op — DB (scrip_master_cache) is always the source."""
    return True


# ─────────────────────────────────────────────────────────────────────────────
# AUTH
# ─────────────────────────────────────────────────────────────────────────────


def _get_client():
    """
    Always create a fresh FivePaisaClient from the current token_data.json.
    We do NOT cache the client object permanently because:
      - daily_startup.py refreshes the token every morning at ~2 AM
      - if we cached the client, uvicorn would keep using yesterday's EXPIRED token
        until manually restarted — causing all market-feed calls to silently fail
    Creating a client is cheap (just sets headers); actual network calls happen in
    fetch_market_feed_scrip() which is called in _batch_market_feed().
    """
    try:
        from auth_manager import get_client
        return get_client()
    except Exception as e:
        logger.error(f"[5paisa auth error] {e}", exc_info=True)
        return None


# ─────────────────────────────────────────────────────────────────────────────
# F&O AVAILABILITY + LOT SIZE  — DB-only
# ─────────────────────────────────────────────────────────────────────────────


def get_fno_info(symbol: str) -> tuple[bool, int]:
    """
    Returns (has_fno, lot_size).
    DB-only: queries scrip_master_cache.
    Returns (False, 0) if not found — user should upload ScripMaster.
    """
    s = _normalise(symbol)
    try:
        from backend.services.scrip_master_db import is_db_populated, query_fno_info

        if is_db_populated():
            fno, lot = query_fno_info(s)
            if fno and lot > 1:
                return True, lot
    except Exception as e:
        logger.warning
    (
        f"[ScripMaster] WARNING: cannot determine F&O info for '{symbol}'. "
        f"Upload ScripMaster via Upload & Manage tab. Returning (False, 0)."
    )
    return False, 0


# ─────────────────────────────────────────────────────────────────────────────
# SCRIP CODE LOOKUP — EQUITY  (DB-only)
# ─────────────────────────────────────────────────────────────────────────────


def _find_eq_scrip_code(symbol: str) -> str | None:
    sym = symbol.strip().upper()
    try:
        from backend.services.scrip_master_db import is_db_populated
        from backend.database import SessionLocal
        from sqlalchemy import text

        if is_db_populated():
            db = SessionLocal()
            try:
                row = db.execute(
                    text("""
                        SELECT scrip_code FROM scrip_master_cache
                        WHERE symbol_root = :sym
                        AND exch='N' AND exch_type='C'
                        AND scrip_code IS NOT NULL AND scrip_code != ''
                        UNION
                        SELECT scrip_code FROM scrip_master_cache
                        WHERE name = :sym
                        AND exch='N' AND exch_type='C'
                        AND scrip_code IS NOT NULL AND scrip_code != ''
                        UNION
                        SELECT scrip_code FROM scrip_master_cache
                        WHERE scrip_code = :sym
                        AND exch='N' AND exch_type='C'
                        AND scrip_code IS NOT NULL AND scrip_code != ''
                        LIMIT 1
                    """),
                    {"sym": sym},
                ).first()
                if row and row.scrip_code:
                    return str(row.scrip_code).strip()
            finally:
                db.close()
    except Exception as e:
        logger.error(f"[_find_eq_scrip_code] DB error: {e}", exc_info=True)

    return None


def _batch_find_eq_scrip_info(symbols: list[str]) -> dict[str, dict]:
    """
    Batch lookup for multiple symbols in a SINGLE indexed query.
    Returns: { sym_upper: {"scrip_code": code, "scrip_data": data, "exch": exch} }
    Prioritizes NSE (exch='N'), falls back to BSE (exch='B') if stock is BSE-only.
    """
    if not symbols:
        return {}
    clean_syms = list({s.strip().upper() for s in symbols if s and s.strip()})
    if not clean_syms:
        return {}

    from backend.database import SessionLocal
    from sqlalchemy import text

    db = SessionLocal()
    mapping = {}
    try:
        rows = db.execute(
            text("""
                SELECT symbol_root, name, scrip_code, scrip_data, isin, exch
                FROM scrip_master_cache
                WHERE (symbol_root IN :syms OR name IN :syms OR scrip_code IN :syms OR isin IN :syms)
                  AND exch IN ('N', 'B') AND exch_type = 'C'
                  AND scrip_code IS NOT NULL AND scrip_code != ''
                ORDER BY CASE WHEN exch = 'N' THEN 0 ELSE 1 END
            """),
            {"syms": tuple(clean_syms)},
        ).fetchall()
        for r in rows:
            sym_root = str(r.symbol_root).strip().upper() if r.symbol_root else ""
            r_name = str(r.name).strip().upper() if r.name else ""
            code_str = str(r.scrip_code).strip()
            isin_str = str(r.isin).strip().upper() if r.isin else ""
            exch_str = str(r.exch).strip().upper() if r.exch else "N"

            info = {
                "scrip_code": code_str,
                "scrip_data": str(r.scrip_data).strip() if r.scrip_data else code_str,
                "symbol_root": sym_root,
                "isin": isin_str,
                "exch": exch_str,
            }
            if sym_root and sym_root not in mapping:
                mapping[sym_root] = info
            if r_name and r_name not in mapping:
                mapping[r_name] = info
            if code_str and code_str not in mapping:
                mapping[code_str] = info
            if isin_str and isin_str not in mapping:
                mapping[isin_str] = info
    except Exception as e:
        logger.error(f"[_batch_find_eq_scrip_info] DB error: {e}")
    finally:
        db.close()
    return mapping


# ─────────────────────────────────────────────────────────────────────────────
# SCRIP CODE LOOKUP — F&O  (DB-only)
# ─────────────────────────────────────────────────────────────────────────────

_MONTH_NUM_TO_ABBR = {
    1: "JAN",
    2: "FEB",
    3: "MAR",
    4: "APR",
    5: "MAY",
    6: "JUN",
    7: "JUL",
    8: "AUG",
    9: "SEP",
    10: "OCT",
    11: "NOV",
    12: "DEC",
}


_FNO_SCRIP_CODE_DB_CACHE: dict[tuple, str | None] = {}

def _find_fno_scrip_code_db(
    underlying: str,
    instrument_type: str,
    expiry_date: str,
    strike: float = 0,
    exchange: str = "N",
) -> str | None:
    cache_key = (
        underlying.strip().upper(),
        instrument_type.strip().upper(),
        (expiry_date or "")[:10],
        float(strike or 0),
        exchange.strip().upper(),
    )
    if cache_key in _FNO_SCRIP_CODE_DB_CACHE:
        return _FNO_SCRIP_CODE_DB_CACHE[cache_key]

    from sqlalchemy import text
    from backend.database import SessionLocal

    db = SessionLocal()
    try:
        itype = {"FUT": "XX", "CE": "CE", "PE": "PE"}.get(
            instrument_type.upper(), instrument_type.upper()
        )
        exp_dt = datetime.strptime(expiry_date[:10], "%Y-%m-%d")
        exch_code = "N" if exchange.upper() in ("NSE", "N") else "B"
        yr_str = str(exp_dt.year)
        mon_abbr = _MONTH_NUM_TO_ABBR[exp_dt.month]
        mon_2d = f"{exp_dt.month:02d}"

        row = db.execute(
            text("""
            SELECT scrip_code, scrip_data FROM scrip_master_cache
            WHERE exch=:exch AND exch_type='D' AND scrip_type=:stype
              AND (UPPER(symbol_root)=:sym OR UPPER(name)=:sym)
              AND ABS(strike_rate - :strike) < 1
              AND expiry LIKE :yr_pat
              AND (UPPER(expiry) LIKE :mon_abbr_pat OR expiry LIKE :mon_2d_pat)
              AND (expiry LIKE :day_pat OR expiry LIKE :day_pat2)
              AND scrip_code IS NOT NULL AND scrip_code != ''
            ORDER BY expiry DESC LIMIT 1
        """),
            {
                "exch": exch_code,
                "stype": itype,
                "sym": underlying.upper(),
                "strike": float(strike),
                "yr_pat": f"%{yr_str}%",
                "mon_abbr_pat": f"%{mon_abbr}%",
                "mon_2d_pat": f"%-{mon_2d}-%",
                "day_pat": f"%{exp_dt.day:02d}%",
                "day_pat2": f"%{exp_dt.day}%",
            },
        ).first()

        if not row:
            row = db.execute(
                text("""
                SELECT scrip_code, scrip_data FROM scrip_master_cache
                WHERE exch=:exch AND exch_type='D' AND scrip_type=:stype
                  AND (UPPER(symbol_root)=:sym OR UPPER(name)=:sym)
                  AND ABS(strike_rate - :strike) < 1
                  AND expiry LIKE :yr_pat
                  AND (UPPER(expiry) LIKE :mon_abbr_pat OR expiry LIKE :mon_2d_pat)
                  AND scrip_code IS NOT NULL AND scrip_code != ''
                ORDER BY expiry DESC LIMIT 1
            """),
                {
                    "exch": exch_code,
                    "stype": itype,
                    "sym": underlying.upper(),
                    "strike": float(strike),
                    "yr_pat": f"%{yr_str}%",
                    "mon_abbr_pat": f"%{mon_abbr}%",
                    "mon_2d_pat": f"%-{mon_2d}-%",
                },
            ).first()

        res_code = str(row.scrip_code).strip() if row and row.scrip_code else None
        _FNO_SCRIP_CODE_DB_CACHE[cache_key] = res_code
        return res_code
    except Exception as e:
        logger.error(
            f"[FNO ScripDB] lookup error {underlying} {instrument_type} {expiry_date}: {e}",
            exc_info=True,
        )
        return None
    finally:
        db.close()


def find_next_fno_expiry(
    underlying: str,
    current_expiry: str,
    exchange: str = "N",
) -> str | None:
    """
    Returns the next chronological futures expiry date string (YYYY-MM-DD)
    strictly after current_expiry (YYYY-MM-DD).
    """
    cur_exp = str(current_expiry or "")[:10]
    if not cur_exp:
        return None

    from sqlalchemy import text
    from backend.database import SessionLocal

    db = SessionLocal()
    try:
        exch_code = "N" if exchange.upper() in ("NSE", "N") else "B"
        can_und = _canonical(underlying)
        row = db.execute(
            text("""
            SELECT expiry FROM scrip_master_cache
            WHERE exch=:exch AND exch_type='D' AND scrip_type='XX'
              AND (UPPER(symbol_root)=:sym OR UPPER(name)=:sym OR UPPER(symbol_root)=:can OR UPPER(name)=:can)
              AND expiry > :cur_exp
              AND scrip_code IS NOT NULL AND scrip_code != ''
            ORDER BY expiry ASC LIMIT 1
        """),
            {
                "exch": exch_code,
                "sym": underlying.strip().upper(),
                "can": can_und.strip().upper(),
                "cur_exp": cur_exp,
            },
        ).first()

        return str(row.expiry)[:10] if row and row.expiry else None
    except Exception as e:
        logger.error(f"[find_next_fno_expiry] error for {underlying} > {current_expiry}: {e}")
        return None
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# SCRIP DATA helper  (DB-only)
# ─────────────────────────────────────────────────────────────────────────────


def _get_scrip_data_for_code(scrip_code: str) -> str:
    code = str(scrip_code).strip()
    try:
        from sqlalchemy import text
        from backend.database import SessionLocal

        db = SessionLocal()
        try:
            row = db.execute(
                text("""
                SELECT scrip_data FROM scrip_master_cache
                WHERE scrip_code=:code AND scrip_data IS NOT NULL
                  AND scrip_data != '' LIMIT 1
            """),
                {"code": code},
            ).first()
            if row and row.scrip_data:
                return str(row.scrip_data).strip()
        finally:
            db.close()
    except Exception:
        pass
    return code


# ─────────────────────────────────────────────────────────────────────────────
# MARKET FEED
# ─────────────────────────────────────────────────────────────────────────────


def _batch_market_feed(req_list: list[dict]) -> dict[str, dict]:
    client = _get_client()
    if client is None:
        logger.warning("[5paisa] No client — check auth_manager / token")
        return {}

    results: dict[str, dict] = {}
    BATCH = 50
    for i in range(0, len(req_list), BATCH):
        batch = req_list[i : i + BATCH]
        try:
            resp = client.fetch_market_feed_scrip(batch)
            items: list = []
            if isinstance(resp, list):
                items = resp
            elif isinstance(resp, dict):
                items = resp.get("Data", resp.get("data", []))
            elif hasattr(resp, "status_code") and resp.status_code == 200:
                try:
                    data = resp.json()
                    items = (
                        data.get("Data", data.get("data", []))
                        if isinstance(data, dict)
                        else data
                    )
                except Exception:
                    pass

            if items and isinstance(items[0], dict):
                logger.info(f"[5paisa Raw Item Sample] {items[0]}")
            for item in items:
                if not isinstance(item, dict):
                    continue
                sd = str(item.get("ScripData", item.get("Scripdata", "")))
                sc = str(item.get("ScripCode", item.get("Token", "")))
                ltp = float(item.get("LastRate", item.get("LTP", 0)) or 0)
                prev = float(
                    item.get(
                        "PreviousClose", item.get("PrevClose", item.get("CloseRate", item.get("PClose", 0)))
                    )
                    or 0
                )
                volume = int(
                    item.get("TotalQty")
                    or item.get("Volume")
                    or item.get("TotalTradedQty")
                    or item.get("TotTrdQty")
                    or item.get("TradedQty")
                    or 0
                )
                bid = float(
                    item.get("BidRate")
                    or item.get("BuyRate")
                    or item.get("BidPrice")
                    or item.get("Bid")
                    or 0.0
                )
                ask = float(
                    item.get("AskRate")
                    or item.get("SellRate")
                    or item.get("AskPrice")
                    or item.get("Ask")
                    or 0.0
                )
                spread = round(ask - bid, 2) if (ask > 0 and bid > 0) else None
                oi = int(float(item.get("OpenInterest") or item.get("OI") or 0))
                oi_change = int(float(item.get("ChgOI") or item.get("ChangeInOI") or item.get("OIChange") or 0))

                entry = {
                    "ltp": ltp,
                    "prev": prev,
                    "volume": volume,
                    "bid": bid,
                    "ask": ask,
                    "spread": spread,
                    "oi": oi if oi > 0 else None,
                    "oi_change": oi_change if oi_change != 0 else None,
                }
                sym = str(item.get("Symbol", "")).strip().upper()
                if sd:
                    results[sd] = entry
                if sc:
                    results[sc] = entry
                if sym:
                    results[sym] = entry
        except Exception as e:
            logger.error(
                f"[5paisa market feed] batch {i//BATCH} error: {e}", exc_info=True
            )

        if i + BATCH < len(req_list):
            time.sleep(0.05)
    return results


# ─────────────────────────────────────────────────────────────────────────────
# SYMBOL CANONICALISER
# ─────────────────────────────────────────────────────────────────────────────


def _canonical(sym: str) -> str:
    try:
        from backend.services.symbol_resolver import get_canonical

        return get_canonical(sym)
    except Exception:
        return _normalise(sym)


# ─────────────────────────────────────────────────────────────────────────────
# PUBLIC API
# ─────────────────────────────────────────────────────────────────────────────


def fetch_current_prices(symbols: list[str]) -> dict[str, float]:
    result: dict[str, float] = {}
    req_list: list[dict] = []
    sd_to_sym: dict[str, str] = {}

    can_map = {sym: _canonical(sym) for sym in symbols}
    all_syms = list(set(symbols) | set(can_map.values()))
    info_map = _batch_find_eq_scrip_info(all_syms)

    for sym in symbols:
        can = can_map.get(sym, sym)
        info = info_map.get(can.strip().upper()) or info_map.get(sym.strip().upper())
        if info:
            sd = info["scrip_data"]
            code = info["scrip_code"]
            exch = info.get("exch", "N")
            sd_to_sym[sd] = sym
            sd_to_sym[code] = sym
            sd_to_sym[sym.strip().upper()] = sym
            if can:
                sd_to_sym[can.strip().upper()] = sym
            req_list.append({"Exch": exch, "ExchType": "C", "ScripData": sd})
        else:
            logger.info(f"[ScripMaster EQ] Not found: {sym} (can={can})")

    if req_list:
        feed = _batch_market_feed(req_list)
        for key, data in feed.items():
            orig = sd_to_sym.get(key) or sd_to_sym.get(key.split("_")[0], key)
            ltp = data.get("ltp", 0)
            if ltp <= 0:
                ltp = data.get("prev", 0)
            if ltp > 0:
                if orig:
                    result[orig] = ltp
                if key in symbols:
                    result[key] = ltp
                key_upper = str(key).strip().upper()
                for s in symbols:
                    if s.strip().upper() == key_upper:
                        result[s] = ltp

    missing = [s for s in symbols if s not in result and str(s).strip().upper() not in [k.upper() for k in result.keys()]]
    if missing:
        result.update(_yfinance_fallback(missing))
    return result


def fetch_prices_with_change(symbols: list[str]) -> dict[str, dict]:
    result: dict[str, dict] = {}
    req_list: list[dict] = []
    sd_to_sym: dict[str, str] = {}

    can_map = {sym: _canonical(sym) for sym in symbols}
    all_syms = list(set(symbols) | set(can_map.values()))
    info_map = _batch_find_eq_scrip_info(all_syms)

    for sym in symbols:
        can = can_map.get(sym, sym)
        info = info_map.get(can.strip().upper()) or info_map.get(sym.strip().upper())
        if info:
            sd = info["scrip_data"]
            code = info["scrip_code"]
            exch = info.get("exch", "N")
            sd_to_sym[sd] = sym
            sd_to_sym[code] = sym
            sd_to_sym[sym.strip().upper()] = sym
            if can:
                sd_to_sym[can.strip().upper()] = sym
            req_list.append({"Exch": exch, "ExchType": "C", "ScripData": sd})
        else:
            logger.info(f"[ScripMaster EQ] Not found for %change: {sym}")

    if req_list:
        feed = _batch_market_feed(req_list)
        for key, data in feed.items():
            orig = sd_to_sym.get(key) or sd_to_sym.get(key.split("_")[0], key)
            ltp = data.get("ltp", 0)
            prev = data.get("prev", 0)
            # Weekend / market-closed fallback: if LTP is 0, use previous close
            if ltp <= 0 and prev > 0:
                ltp = prev
            if ltp > 0:
                pct = round((ltp - prev) / prev * 100, 2) if prev > 0 else 0.0
                p_dict = {"price": ltp, "pct_change": pct}
                if orig:
                    result[orig] = p_dict
                    result[str(orig).strip().upper()] = p_dict
                if key in symbols:
                    result[key] = p_dict
                key_upper = str(key).strip().upper()
                for s in symbols:
                    if s.strip().upper() == key_upper:
                        result[s] = p_dict
                can = can_map.get(orig)
                if can:
                    result[str(can).strip().upper()] = p_dict

    missing = [s for s in symbols if s not in result and str(s).strip().upper() not in result]
    if missing:
        yf_res = _yfinance_fallback_with_change(missing)
        result.update(yf_res)
        for k, v in yf_res.items():
            result[str(k).strip().upper()] = v
    return result



_CACHE_FILE = os.path.join(os.path.dirname(__file__), "..", "data", "fno_last_quotes_cache.json")


def _load_fno_quotes_cache() -> dict:
    try:
        if os.path.exists(_CACHE_FILE):
            with open(_CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        logger.debug(f"[FNO Quotes Cache] load error: {e}")
    return {}


def _save_fno_quotes_cache(cache: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
        with open(_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2)
    except Exception as e:
        logger.debug(f"[FNO Quotes Cache] save error: {e}")


def fetch_fno_quotes(op_df: pd.DataFrame) -> dict[tuple, dict]:
    result: dict[tuple, dict] = {}
    req_list: list[dict] = []
    sd_to_keys: dict[str, list[tuple]] = {}

    for _, row in op_df.iterrows():
        und = str(row["underlying"])
        itype = str(row["instrument_type"]).upper()
        expiry = str(row.get("expiry_date", "") or "")[:10]
        strike = float(row.get("strike_price", 0) or 0)

        can_und = _canonical(und)
        can_key = (can_und, itype, expiry, strike)
        raw_key = (und.strip().upper(), itype, expiry, strike)

        raw_exch = str(row.get("exchange", "") or "").strip().upper()
        feed_exch_code = "B" if raw_exch in ("BSE", "B") else "N"

        code = _find_fno_scrip_code_db(
            can_und, itype, expiry, strike, exchange=feed_exch_code
        )
        if code:
            sd = _get_scrip_data_for_code(code)
            for lookup in (sd, code):
                entry = sd_to_keys.setdefault(lookup, [])
                if can_key not in entry:
                    entry.append(can_key)
                if raw_key != can_key and raw_key not in entry:
                    entry.append(raw_key)
            req_list.append({"Exch": feed_exch_code, "ExchType": "D", "ScripData": sd})
        else:
            logger.info(f"[ScripMaster FNO] Not found: {und} {itype} {strike} {expiry}")

    code_req_list = []
    for _, row in op_df.iterrows():
        und = str(row["underlying"])
        itype = str(row["instrument_type"]).upper()
        expiry = str(row.get("expiry_date", "") or "")[:10]
        strike = float(row.get("strike_price", 0) or 0)
        can_und = _canonical(und)
        raw_exch = str(row.get("exchange", "") or "").strip().upper()
        feed_exch_code = "B" if raw_exch in ("BSE", "B") else "N"
        code = _find_fno_scrip_code_db(can_und, itype, expiry, strike, exchange=feed_exch_code)
        if code:
            try:
                code_req_list.append({"Exch": feed_exch_code, "ExchType": "D", "ScripCode": int(code)})
            except (ValueError, TypeError):
                pass

    if req_list:
        feed = _batch_market_feed(req_list)
        for sd, data in feed.items():
            ltp = data.get("ltp", 0)
            if ltp <= 0:
                ltp = data.get("prev", 0)
            quote_dict = {
                "ltp": ltp,
                "prev": data.get("prev", 0),
                "volume": data.get("volume", 0),
                "bid": data.get("bid", 0.0),
                "ask": data.get("ask", 0.0),
                "spread": data.get("spread"),
                "oi": data.get("oi"),
                "oi_change": data.get("oi_change"),
            }
            keys = sd_to_keys.get(sd) or sd_to_keys.get(sd.split("_")[0]) or []
            for key in keys:
                result[key] = quote_dict

        # If bid/ask missing from feed, query 5paisa market depth via fetch_market_depth_by_scrip in parallel
        if code_req_list:
            client = _get_client()
            if client:
                try:
                    from concurrent.futures import ThreadPoolExecutor

                    def _fetch_depth_scrip(item: dict) -> tuple[str, float, float]:
                        sc = str(item.get("ScripCode", ""))
                        try:
                            exch = str(item.get("Exch", "N"))
                            exch_type = str(item.get("ExchType", "D"))
                            md_resp = client.fetch_market_depth_by_scrip(
                                Exchange=exch,
                                ExchangeType=exch_type,
                                ScripCode=int(sc)
                            )
                            if isinstance(md_resp, dict) and md_resp.get("Status") == 9:
                                from auth_manager import get_client
                                client_re = get_client(force_refresh=True)
                                if client_re:
                                    md_resp = client_re.fetch_market_depth_by_scrip(
                                        Exchange=exch,
                                        ExchangeType=exch_type,
                                        ScripCode=int(sc)
                                    )
                            rows = (
                                md_resp.get("MarketDepthData")
                                or md_resp.get("Data")
                                or []
                            ) if isinstance(md_resp, dict) else []
                            bids = [
                                r for r in rows
                                if isinstance(r, dict)
                                and (r.get("BbBuySellFlag") in (66, "66", "B") or str(r.get("BuySell", "")).upper() == "B")
                                and float(r.get("Price", r.get("Rate", 0)) or 0) > 0
                            ]
                            asks = [
                                r for r in rows
                                if isinstance(r, dict)
                                and (r.get("BbBuySellFlag") in (83, "83", "S") or str(r.get("BuySell", "")).upper() == "S")
                                and float(r.get("Price", r.get("Rate", 0)) or 0) > 0
                            ]
                            b_val = float(bids[0].get("Price", bids[0].get("Rate", 0))) if bids else 0.0
                            a_val = float(asks[0].get("Price", asks[0].get("Rate", 0))) if asks else 0.0
                            return sc, b_val, a_val
                        except Exception as ex:
                            logger.debug(f"[5paisa MarketDepth] scrip {sc} error: {ex}")
                            return sc, 0.0, 0.0

                    workers = max(1, min(len(code_req_list), 6))
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        for sc, d_bid, d_ask in pool.map(_fetch_depth_scrip, code_req_list):
                            if d_bid > 0 or d_ask > 0:
                                for key in (sd_to_keys.get(sc, []) + sd_to_keys.get(str(sc), [])):
                                    if key in result:
                                        if d_bid > 0:
                                            result[key]["bid"] = d_bid
                                        if d_ask > 0:
                                            result[key]["ask"] = d_ask
                                        if d_bid > 0 and d_ask > 0:
                                            result[key]["spread"] = round(d_ask - d_bid, 2)
                except Exception as e:
                    logger.warning(f"[5paisa MarketDepth] batch error: {e}", exc_info=True)

    for _, row in op_df.iterrows():
        und = str(row["underlying"])
        itype = str(row["instrument_type"]).upper()
        expiry = str(row.get("expiry_date", ""))[:10]
        strike = float(row.get("strike_price", 0) or 0)
        can_key = (_canonical(und), itype, expiry, strike)
        raw_key = (und.strip().upper(), itype, expiry, strike)
        if can_key not in result and raw_key not in result and itype == "FUT":
            spot = fetch_current_prices([und])
            if und in spot:
                spot_price = spot[und]
                spot_dict = {
                    "ltp": spot_price,
                    "prev": 0,
                    "volume": 0,
                    "bid": 0.0,
                    "ask": 0.0,
                    "spread": None,
                }
                result[can_key] = spot_dict
                result[raw_key] = spot_dict
    # ── Persistent quotes cache for Market Closed fallback ──────────────
    cache = _load_fno_quotes_cache()
    today_str = date.today().strftime("%Y-%m-%d")
    cache_dirty = False

    try:
        from backend.services.market_status import get_market_status, get_last_closed_session
        is_mkt_open, _ = get_market_status()
        session_info = get_last_closed_session()
        last_close_date = session_info.get("last_closed_date", today_str)
    except Exception:
        is_mkt_open = True
        last_close_date = today_str

    for key, quote in result.items():
        bid = float(quote.get("bid", 0.0) or 0.0)
        ask = float(quote.get("ask", 0.0) or 0.0)
        ltp = float(quote.get("ltp", 0.0) or 0.0)
        k_str = f"{key[0]}_{key[1]}_{key[2]}_{float(key[3] or 0):.2f}"

        if is_mkt_open:
            # ── LIVE TRADING HOURS: strictly marked open, never load stale historical cache ──
            quote["is_closed"] = False
            quote["close_date"] = today_str
            quote["bid"] = round(bid, 2) if bid > 0 else None
            quote["ask"] = round(ask, 2) if ask > 0 else None
            quote["spread"] = round(ask - bid, 2) if (ask > 0 and bid > 0) else None

            # Keep cache primed with today's live quotes so when market closes at 3:30 PM, today's prices are stored
            if ltp > 0:
                cache[k_str] = {
                    "bid": quote["bid"],
                    "ask": quote["ask"],
                    "spread": quote["spread"],
                    "ltp": ltp,
                    "volume": quote.get("volume", 0),
                    "close_date": today_str,
                    "timestamp": datetime.now().isoformat(),
                }
                cache_dirty = True
        else:
            # ── POST-MARKET CLOSED: mark closed and provide closing reference price ──
            quote["is_closed"] = True
            quote["close_date"] = last_close_date

            if bid > 0 or ask > 0:
                quote["bid"] = round(bid, 2) if bid > 0 else None
                quote["ask"] = round(ask, 2) if ask > 0 else None
                quote["spread"] = round(ask - bid, 2) if (ask > 0 and bid > 0) else None
                cache[k_str] = {
                    "bid": quote["bid"],
                    "ask": quote["ask"],
                    "spread": quote["spread"],
                    "ltp": ltp,
                    "volume": quote.get("volume", 0),
                    "close_date": today_str,
                    "timestamp": datetime.now().isoformat(),
                }
                cache_dirty = True
            elif k_str in cache:
                c_entry = cache[k_str]
                c_bid = float(c_entry.get("bid", 0) or 0)
                c_ask = float(c_entry.get("ask", 0) or 0)
                quote["bid"] = round(c_bid, 2) if c_bid > 0 else None
                quote["ask"] = round(c_ask, 2) if c_ask > 0 else None
                quote["spread"] = c_entry.get("spread") if (quote["bid"] and quote["ask"]) else None
                quote["close_date"] = c_entry.get("close_date", last_close_date)
            else:
                quote["bid"] = None
                quote["ask"] = None
                quote["spread"] = None

    if cache_dirty:
        _save_fno_quotes_cache(cache)

    return result


def fetch_fno_prices(op_df: pd.DataFrame) -> dict[tuple, float]:
    quotes = fetch_fno_quotes(op_df)
    res: dict[tuple, float] = {}
    for k, v in quotes.items():
        ltp = float(v.get("ltp", 0.0) or 0.0)
        if ltp > 0:
            res[k] = ltp
    return res


def fetch_next_month_fut_prices(fut_positions: list[dict]) -> dict[str, dict]:
    """
    Given a list of FUT position dicts (with 'underlying' and 'expiry_date'),
    resolves the next month's expiry and batch-fetches live LTPs via fetch_fno_prices.
    Returns:
      {
        underlying: {
          "current_expiry": "2026-09-29",
          "next_expiry": "2026-10-27",
          "next_ltp": 125.20
        }
      }
    """
    if not fut_positions:
        return {}

    req_list = []
    und_to_info: dict[str, dict] = {}
    for pos in fut_positions:
        und = str(pos.get("underlying", "")).strip().upper()
        if not und or und in und_to_info:
            continue
        cur_exp = str(pos.get("expiry_date", "") or "")[:10]
        exch = str(pos.get("exchange", "NSE") or "NSE")
        next_exp = find_next_fno_expiry(und, cur_exp, exch)
        if next_exp:
            und_to_info[und] = {
                "current_expiry": cur_exp,
                "next_expiry": next_exp,
                "next_ltp": 0.0,
            }
            req_list.append({
                "underlying": und,
                "instrument_type": "FUT",
                "expiry_date": next_exp,
                "strike_price": 0,
                "exchange": exch,
            })

    if req_list:
        df = pd.DataFrame(req_list)
        prices = fetch_fno_prices(df)
        for und, info in und_to_info.items():
            exp = info["next_expiry"]
            can = _canonical(und)
            ltp = prices.get((can, "FUT", exp, 0.0)) or prices.get((und, "FUT", exp, 0.0)) or 0.0
            info["next_ltp"] = float(ltp)

    return und_to_info


# ─────────────────────────────────────────────────────────────────────────────
# YFINANCE FALLBACKS
# ─────────────────────────────────────────────────────────────────────────────


_FAILED_YF_SYMBOLS: set[str] = set()

def _yfinance_fallback(symbols: list[str]) -> dict[str, float]:
    result: dict[str, float] = {}
    try:
        import yfinance as yf
    except ImportError:
        return result
        
    index_map = {
        "NIFTY": "^NSEI",
        "BANKNIFTY": "^NSEBANK",
        "FINNIFTY": "^CNXFIN",
        "MIDCPNIFTY": "^CRSMID",
        "NIFTYNXT50": "^NSMIDCP"
    }
    
    valid_candidates = []
    for s in symbols:
        s_clean = str(s).strip().upper()
        if not s_clean or s_clean in _FAILED_YF_SYMBOLS:
            continue
        # Skip strings containing spaces (company names/F&O contracts) or F&O keywords
        if " " in s_clean or any(k in s_clean for k in ("FUT", "CE", "PE")):
            _FAILED_YF_SYMBOLS.add(s_clean)
            continue
        valid_candidates.append(s)

    to_query = valid_candidates
    if not to_query:
        return result


    def _fetch_one(sym: str) -> tuple[str, float]:
        sym_upper = sym.upper()
        if sym_upper in index_map:
            tickers = [index_map[sym_upper]]
        else:
            tickers = [sym_upper + ".NS", sym_upper + ".BO", sym_upper]
            
        for ticker in tickers:
            try:
                t = yf.Ticker(ticker)
                ltp = float(getattr(t.fast_info, "last_price", 0) or 0)
                if ltp <= 0:
                    ltp = float(getattr(t.fast_info, "previous_close", 0) or 0)
                if ltp <= 0:
                    hist = t.history(period="5d")
                    if not hist.empty:
                        ltp = float(hist["Close"].dropna().iloc[-1])
                if ltp > 0:
                    return sym, ltp
            except Exception:
                continue
        _FAILED_YF_SYMBOLS.add(sym_upper)
        return sym, 0.0

    if len(to_query) == 1:
        s, p = _fetch_one(to_query[0])
        if p > 0:
            result[s] = p
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(to_query))) as executor:
            for s, p in executor.map(_fetch_one, to_query):
                if p > 0:
                    result[s] = p

    return result


def _yfinance_fallback_with_change(symbols: list[str]) -> dict[str, dict]:
    result: dict[str, dict] = {}
    try:
        import yfinance as yf
    except ImportError:
        return result
        
    index_map = {
        "NIFTY": "^NSEI",
        "BANKNIFTY": "^NSEBANK",
        "FINNIFTY": "^CNXFIN",
        "MIDCPNIFTY": "^CRSMID",
        "NIFTYNXT50": "^NSMIDCP"
    }
    
    valid_change_candidates = []
    sym_query_map: dict[str, str] = {}
    for s in symbols:
        s_clean = str(s).strip().upper()
        if not s_clean:
            continue
        if " " in s_clean:
            can = _canonical(s_clean)
            if can and " " not in can and can not in _FAILED_YF_SYMBOLS:
                sym_query_map[can] = s
                valid_change_candidates.append(can)
            else:
                _FAILED_YF_SYMBOLS.add(s_clean)
            continue
        if any(k in s_clean for k in ("FUT", "CE", "PE")):
            _FAILED_YF_SYMBOLS.add(s_clean)
            continue
        if s_clean not in _FAILED_YF_SYMBOLS:
            sym_query_map[s_clean] = s
            valid_change_candidates.append(s_clean)

    to_query = list(set(valid_change_candidates))
    if not to_query:
        return result

    def _fetch_one_change(sym: str) -> tuple[str, Optional[dict]]:
        sym_upper = sym.upper()
        ticker = index_map.get(sym_upper, sym_upper + ".NS")
        try:
            t = yf.Ticker(ticker)
            info = t.fast_info
            ltp = float(getattr(info, "last_price", 0) or 0)
            prev = float(getattr(info, "previous_close", 0) or 0)
            if ltp <= 0 and prev > 0:
                ltp = prev
            if ltp <= 0:
                hist = t.history(period="5d")
                if not hist.empty:
                    ltp = float(hist["Close"].dropna().iloc[-1])
                    if len(hist) >= 2:
                        prev = float(hist["Close"].dropna().iloc[-2])
            if ltp > 0:
                pct = round((ltp - prev) / prev * 100, 2) if prev > 0 else 0.0
                return sym, {"price": ltp, "pct_change": pct}
        except Exception:
            pass
        _FAILED_YF_SYMBOLS.add(sym_upper)
        return sym, None

    if len(to_query) == 1:
        s, d = _fetch_one_change(to_query[0])
        if d:
            result[s] = d
            orig = sym_query_map.get(s, s)
            result[orig] = d
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(to_query))) as executor:
            for s, d in executor.map(_fetch_one_change, to_query):
                if d:
                    result[s] = d
                    orig = sym_query_map.get(s, s)
                    result[orig] = d

    return result


# ─────────────────────────────────────────────────────────────────────────────
# DEBUG HELPER  (DB-only)
# ─────────────────────────────────────────────────────────────────────────────


def debug_lookup(symbol: str) -> None:
    from backend.database import SessionLocal
    from sqlalchemy import text

    sym = symbol.strip().upper()
    db = SessionLocal()
    try:
        rows = db.execute(
            text("""
            SELECT exch, exch_type, scrip_code, name, symbol_root,
                   scrip_type, strike_rate, expiry, scrip_data, series
            FROM scrip_master_cache
            WHERE UPPER(name) LIKE :sym OR UPPER(symbol_root) LIKE :sym
            LIMIT 20
        """),
            {"sym": f"%{sym}%"},
        ).fetchall()
        logger.info(f"\n=== scrip_master_cache rows matching '{symbol}' ===")
        for r in rows:
            logger.info(dict(r._mapping))
    finally:
        db.close()


# Alias for backward compatibility
fetch_latest_prices = fetch_current_prices

