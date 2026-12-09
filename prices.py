from fastapi import APIRouter, Query
from typing import List
import asyncio
import time
import threading
from backend.services.engine_price_fetch import (
    fetch_current_prices,
    fetch_prices_with_change as _fetch_with_change,
)

router = APIRouter(tags=["Prices"])

_PRICE_TTL_SEC = 5.0
_CACHE_LOCK = threading.Lock()
_PLAIN_CACHE: dict[str, tuple[float, float]] = {}          # sym -> (ts, price)
_CHANGE_CACHE: dict[str, tuple[float, dict]] = {}          # sym -> (ts, {"price": ..., "pct_change": ...})


@router.get("/prices")
async def get_prices(symbols: List[str] = Query(...)):
    now = time.time()
    result: dict[str, float] = {}
    missing: list[str] = []
    with _CACHE_LOCK:
        for s in symbols:
            key = s.strip().upper()
            entry = _PLAIN_CACHE.get(key)
            if entry and (now - entry[0]) < _PRICE_TTL_SEC:
                result[s] = entry[1]
            else:
                missing.append(s)

    if missing:
        fetched = await asyncio.to_thread(fetch_current_prices, missing)
        ts = time.time()
        with _CACHE_LOCK:
            for s in missing:
                val = fetched.get(s) or fetched.get(s.strip().upper())
                if val is not None:
                    _PLAIN_CACHE[s.strip().upper()] = (ts, float(val))
                    result[s] = float(val)
        # Merge any extra keys returned by fetch_current_prices
        for k, v in (fetched or {}).items():
            if k not in result and v is not None:
                result[k] = float(v)
    return result


@router.get("/prices/with-change")
async def get_prices_with_change(symbols: List[str] = Query(...)):
    now = time.time()
    result: dict[str, dict] = {}
    missing: list[str] = []
    with _CACHE_LOCK:
        for s in symbols:
            key = s.strip().upper()
            entry = _CHANGE_CACHE.get(key)
            if entry and (now - entry[0]) < _PRICE_TTL_SEC:
                result[s] = entry[1]
            else:
                missing.append(s)

    if missing:
        fetched = await asyncio.to_thread(_fetch_with_change, missing)
        ts = time.time()
        with _CACHE_LOCK:
            for s in missing:
                val = fetched.get(s) or fetched.get(s.strip().upper())
                if isinstance(val, dict):
                    _CHANGE_CACHE[s.strip().upper()] = (ts, val)
                    result[s] = val
        for k, v in (fetched or {}).items():
            if k not in result and isinstance(v, dict):
                result[k] = v
    return result
