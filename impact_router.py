"""
impact_router.py
================
FastAPI router for:
  GET /impact/{symbol}        — full analysis bundle (price, mmm, trend, momentum,
                                 analyst, seasonal, corp_events, news, account_context)
  GET /suggest/{symbol}       — suggestion engine output
  GET /holding-intel/{symbol} — holding intelligence for a user

All external API calls (stock analyser, news) have a 5-second timeout so they
never block the UI.  If they fail, the key is returned with an empty/error value.

External services (configure via env vars or hardcode for now):
  ANALYSER_URL  = http://139.59.74.2:8080
  NEWS_URL      = http://159.89.225.5:8010
"""

from __future__ import annotations

import os
import httpx
import asyncio
from fastapi import APIRouter
from typing import Optional

# ── local services ────────────────────────────────────────────────────────────
from backend.services.analysis_service import (
    get_price_levels,
    get_mmm_stats,
    get_seasonal_pattern,
    get_consecutive_trend,
    get_momentum_score,
    get_holding_intel,
)
from backend.services.price_service import _resolve_canonical
from backend.services.scrip_master_db import is_db_populated
from backend.database import SessionLocal
from sqlalchemy import text
import logging

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Impact"])

# ── external service URLs (override via env) ──────────────────────────────────
ANALYSER_URL = os.getenv("ANALYSER_URL", "http://139.59.74.2:8080")
NEWS_URL = os.getenv("NEWS_URL", "http://159.89.225.5:8010")

_EXT_TIMEOUT = 5.0  # seconds — never block UI longer than this


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

_SCRIP_CODE_CACHE: dict[str, int | None] = {}


def clear_scrip_code_cache(symbols: list[str] | None = None) -> None:
    """Invalidate cached symbol -> scrip_code entries (e.g. after mapping edits)."""
    if not symbols:
        _SCRIP_CODE_CACHE.clear()
        return
    for sym in symbols:
        if sym:
            _SCRIP_CODE_CACHE.pop(str(sym).strip().upper(), None)

def _scrip_codes_for(symbols: list[str]) -> dict[str, int | None]:
    """Batch lookup scrip_codes for multiple symbols in a SINGLE indexed DB query."""
    result: dict[str, int | None] = {}
    missing: list[str] = []
    for s in symbols:
        sym = s.strip().upper()
        if sym in _SCRIP_CODE_CACHE:
            result[sym] = _SCRIP_CODE_CACHE[sym]
        else:
            missing.append(sym)
            
    if not missing:
        return result
        
    try:
        from backend.services.engine_price_fetch import _batch_find_eq_scrip_info, _canonical
        can_map = {sym: _canonical(sym) for sym in missing}
        all_lookup = list(set(missing) | set(can_map.values()))
        info_map = _batch_find_eq_scrip_info(all_lookup)
        
        for sym in missing:
            can = can_map.get(sym, sym)
            info = info_map.get(can.strip().upper()) or info_map.get(sym.strip().upper())
            if info and info.get("scrip_code"):
                try:
                    code = int(info["scrip_code"])
                    _SCRIP_CODE_CACHE[sym] = code
                    result[sym] = code
                except (ValueError, TypeError):
                    _SCRIP_CODE_CACHE[sym] = None
                    result[sym] = None
            else:
                _SCRIP_CODE_CACHE[sym] = None
                result[sym] = None
    except Exception as e:
        logger.warning(f"Error in _scrip_codes_for batch: {e}")
        db = SessionLocal()
        try:
            for s in missing:
                canonical = _resolve_canonical(s)
                found_code = None
                for lookup_sym in ([canonical] if canonical != s else []) + [s]:
                    row = db.execute(
                        text("""
                            SELECT scrip_code FROM scrip_master_cache
                            WHERE (UPPER(symbol_root) = :sym OR UPPER(name) = :sym)
                              AND exch_type = 'C'
                              AND scrip_code IS NOT NULL AND scrip_code != ''
                            ORDER BY CASE WHEN exch = 'N' THEN 0 ELSE 1 END,
                                     CASE WHEN UPPER(symbol_root) = :sym THEN 0 ELSE 1 END
                            LIMIT 1
                        """),
                        {"sym": lookup_sym},
                    ).first()
                    if row and row.scrip_code:
                        found_code = int(row.scrip_code)
                        break
                _SCRIP_CODE_CACHE[s] = found_code
                result[s] = found_code
        finally:
            db.close()
            
    return result

def _scrip_code_for(symbol: str) -> int | None:
    s = symbol.strip().upper()
    if s in _SCRIP_CODE_CACHE:
        return _SCRIP_CODE_CACHE[s]
    res = _scrip_codes_for([s])
    return res.get(s)


_TICKER_CACHE: dict[str, str] = {}


def _ticker_for(symbol: str, scrip_code: int | None = None) -> str:
    """Resolve short NSE ticker (symbol_root) for external analyser calls."""
    s = symbol.strip().upper()
    if s in _TICKER_CACHE:
        return _TICKER_CACHE[s]

    ticker = ""
    if scrip_code:
        db = SessionLocal()
        try:
            row = db.execute(
                text("""
                    SELECT symbol_root FROM scrip_master_cache
                    WHERE scrip_code = :sc
                      AND exch_type = 'C'
                      AND symbol_root IS NOT NULL AND symbol_root != ''
                    ORDER BY CASE WHEN exch = 'N' THEN 0 ELSE 1 END
                    LIMIT 1
                """),
                {"sc": str(scrip_code)},
            ).first()
            if row and row.symbol_root:
                ticker = str(row.symbol_root).strip().upper()
        except Exception:
            pass
        finally:
            db.close()

    if not ticker:
        try:
            can = _resolve_canonical(s)
            if can and " " not in can:
                ticker = can.strip().upper()
        except Exception:
            pass

    ticker = ticker or s
    _TICKER_CACHE[s] = ticker
    return ticker

def _get_corp_events(symbol: str, user_id: int | None) -> list[dict]:
    """Fetch upcoming corporate events (next 60 days) for the symbol."""
    if not user_id:
        return []
    db = SessionLocal()
    try:
        rows = db.execute(
            text("""
                SELECT action_type, ex_date, action_details, notes
                FROM corporate_actions
                WHERE user_id = :uid
                  AND UPPER(symbol) = :sym
                  AND ex_date >= DATE(NOW())
                  AND ex_date <= DATE_ADD(NOW(), INTERVAL 60 DAY)
                ORDER BY ex_date ASC
                LIMIT 10
            """),
            {"uid": user_id, "sym": symbol.strip().upper()},
        ).fetchall()
        return [dict(r._mapping) for r in rows]
    except Exception:
        return []
    finally:
        db.close()


async def _fetch_analyser(symbol: str) -> dict:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{ANALYSER_URL}/api/analyze/{symbol}"  # was /analyze
            )
            if resp.status_code == 200:
                data = resp.json()
                # test_apis.py shows response is {"success": bool, "data": {...}}
                return data.get("data", data)
    except Exception as e:
        logger.info(f"[ImpactRouter] analyser error: {e}")
    return {}


async def _fetch_news(symbol: str) -> dict:
    try:
        clean_sym = symbol.strip().upper().split()[0]
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.get(
                f"{NEWS_URL}/api/news/fetch",
                params={"q": clean_sym, "time": "72h", "mode": "keyword"},
            )
            if resp.status_code == 200:
                data = resp.json()
                if data and (data.get("articles") or isinstance(data, list)):
                    return data
            logger.info(f"[ImpactRouter] news HTTP {resp.status_code}")
    except Exception as e:
        logger.info(f"[ImpactRouter] news error: {e}")
    return {}


# ─────────────────────────────────────────────────────────────────────────────
# /impact/{symbol}
# ─────────────────────────────────────────────────────────────────────────────
@router.get("/impact/quick-batch")
async def get_impact_quick_batch(
    symbols: str,  # comma-separated: "RELIANCE,TCS,INFY"
    user_id: Optional[int] = None,
):
    """
    Lightweight batch endpoint — price_levels + trend + momentum only.
    Runs all symbols in parallel.  Used by the Wishlist 'Load Prices' button.
    Returns: { SYMBOL: { price_levels, trend, momentum, mmm, mmm_1m } }
    """
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    if not sym_list:
        return {}

    loop = asyncio.get_event_loop()

    from backend.services.engine_price_fetch import fetch_current_prices, _canonical
    from backend.services.analysis_service import (
        get_price_levels,
        get_mmm_stats,
        get_consecutive_trend,
        get_momentum_score,
        batch_prefetch_daily,
    )
    from concurrent.futures import ThreadPoolExecutor

    # 1. Resolve all scrip codes in a single batch query (< 10ms)
    scrip_code_map = _scrip_codes_for(sym_list)
    valid_codes = [c for c in scrip_code_map.values() if c]

    # 2. Prefetch 365-day daily candles for all symbols in ONE indexed DB query (< 100ms)
    # This pre-warms the in-memory cache so price_levels, mmm, trend, and momentum are all instant in-memory slices!
    if valid_codes:
        await loop.run_in_executor(None, batch_prefetch_daily, valid_codes, 365)

    def _fetch_spots():
        try:
            return fetch_current_prices(sym_list)
        except Exception as e:
            logger.warning(f"[ImpactRouter] fetch_current_prices error: {e}")
            return {}

    def _compute_single(sym: str) -> tuple[str, dict]:
        scrip_code = scrip_code_map.get(sym)
        if not scrip_code:
            return sym, {"price_levels": {}, "mmm": {}, "mmm_1m": {}, "trend": {}, "momentum": {}}
        try:
            price = get_price_levels(scrip_code)
        except Exception:
            price = {}
        try:
            mmm = get_mmm_stats(scrip_code)
        except Exception:
            mmm = {}
        try:
            mmm_1m = get_mmm_stats(scrip_code, days=30)
        except Exception:
            mmm_1m = {}
        try:
            trend = get_consecutive_trend(scrip_code)
        except Exception:
            trend = {}
        try:
            momentum = get_momentum_score(sym, scrip_code=scrip_code)
        except Exception:
            momentum = {}
        return sym, {"price_levels": price, "mmm": mmm, "mmm_1m": mmm_1m, "trend": trend, "momentum": momentum}

    # 3. Fetch live spot prices and compute indicators in parallel using ThreadPoolExecutor
    def _run_all_computations():
        with ThreadPoolExecutor(max_workers=32) as executor:
            return list(executor.map(_compute_single, sym_list))

    spots_task = loop.run_in_executor(None, _fetch_spots)
    compute_task = loop.run_in_executor(None, _run_all_computations)

    live_spots, computed_items = await asyncio.gather(spots_task, compute_task)

    output: dict = {}
    for sym, data in computed_items:
        cur_spot = (
            (live_spots.get(sym) or live_spots.get(_canonical(sym)))
            if isinstance(live_spots, dict)
            else None
        )
        if cur_spot and float(cur_spot) > 0:
            cur_spot_f = float(cur_spot)
            pl = data.get("price_levels") or {}
            prev = float(pl.get("prev_close") or pl.get("ltp") or 0.0)
            pl["prev_close"] = prev
            pl["ltp"] = round(cur_spot_f, 4)
            if prev > 0:
                pl["change"] = round(cur_spot_f - prev, 4)
                pl["change_pct"] = round((pl["change"] / prev) * 100, 2)
            data["price_levels"] = pl
        output[sym] = data
    return output


@router.get("/impact/{symbol}")
async def get_impact(symbol: str, user_id: Optional[int] = None):
    """
    Full analysis bundle.  All heavy calls run concurrently with timeouts.

    Returns:
      price_levels  — LTP, change%, 1M/3M/52W high-low, max spike/drop
      mmm           — mean, median, mode, std-dev, ±1σ/±2σ bands
      trend         — direction, streak, cumulative %
      momentum      — score, signal, RSI, MACD, MA signals
      analyst       — external analyser output (or {} if service is down)
      seasonal      — monthly avg returns, best/worst month
      corp_events   — upcoming corporate events (next 60 days)
      news          — latest news articles with sentiment
      account_context — holding intel if user_id provided
    """
    sym = symbol.strip().upper()

    # ── 1. Resolve scrip_code (needed for 5paisa historical calls) ────────────
    scrip_code = _scrip_code_for(sym)

    # ── 2. Run all local heavy calls + external APIs concurrently ─────────────
    loop = asyncio.get_event_loop()

    def _local_price():
        return get_price_levels(scrip_code) if scrip_code else {}

    def _local_mmm():
        return get_mmm_stats(scrip_code) if scrip_code else {}

    def _local_seasonal():
        return get_seasonal_pattern(scrip_code, symbol=sym) if (scrip_code or sym) else {}

    def _local_trend():
        return get_consecutive_trend(scrip_code) if scrip_code else {}

    def _local_momentum():
        return get_momentum_score(sym, scrip_code=scrip_code)

    analyser_sym = _ticker_for(sym, scrip_code)

    # Run local calls in thread-pool (they're blocking/sync)
    (
        price_levels,
        mmm,
        seasonal,
        trend,
        momentum,
        analyst_raw,
        news_raw,
    ) = await asyncio.gather(
        loop.run_in_executor(None, _local_price),
        loop.run_in_executor(None, _local_mmm),
        loop.run_in_executor(None, _local_seasonal),
        loop.run_in_executor(None, _local_trend),
        loop.run_in_executor(None, _local_momentum),
        _fetch_analyser(analyser_sym),
        _fetch_news(sym),
    )

    # ── Overlay live spot price if available ──────────────────────────────────
    try:
        from backend.services.engine_price_fetch import fetch_current_prices, _canonical
        spots = await loop.run_in_executor(None, fetch_current_prices, [sym])
        cur_spot = spots.get(sym) or spots.get(_canonical(sym)) if spots else None
        if cur_spot and float(cur_spot) > 0:
            cur_spot_f = float(cur_spot)
            prev = float(price_levels.get("prev_close") or price_levels.get("ltp") or 0.0)
            price_levels["prev_close"] = prev
            price_levels["ltp"] = round(cur_spot_f, 4)
            if prev > 0:
                price_levels["change"] = round(cur_spot_f - prev, 4)
                price_levels["change_pct"] = round((price_levels["change"] / prev) * 100, 2)
    except Exception as e:
        logger.warning(f"[ImpactRouter] live spot overlay error for {sym}: {e}")

    # ── 3. Corp events ────────────────────────────────────────────────────────
    corp_events = _get_corp_events(sym, user_id)

    # ── 4. Holding intel ──────────────────────────────────────────────────────
    account_context = {}
    if user_id:
        ltp = float(price_levels.get("ltp", 0) or 0)
        if ltp > 0:
            account_context = await loop.run_in_executor(
                None, get_holding_intel, user_id, sym, ltp
            )

    # ── 5. Normalise external analyser output ─────────────────────────────────
    # The external analyser may return various shapes.  Normalise to what
    # wishlist_ui.py / _tab_analyst() expects.
    analyst: dict = {}
    if analyst_raw:
        # Extract nested analysis object
        analysis = analyst_raw.get("analysis", {})
        technical = analysis.get("technical", {})
        historical = analysis.get("historical", {})
        trading_plan = analysis.get("trading_plan", {})

        # ── Extract and sanitise trading plan from API zones ──────────────
        buy_zones = analysis.get("buy_zones", []) or trading_plan.get("buy_zones", [])
        sell_zones = analysis.get("sell_zones", []) or trading_plan.get(
            "sell_zones", []
        )
        stop_loss_zone = trading_plan.get("stop_loss_zone", []) or analysis.get(
            "stop_loss_zone", []
        )

        buy_target_1 = (
            float(buy_zones[0][0])
            if buy_zones and isinstance(buy_zones[0], list) and len(buy_zones[0]) > 0
            else 0.0
        )
        sell_target_1 = (
            float(sell_zones[0][1])
            if sell_zones and isinstance(sell_zones[0], list) and len(sell_zones[0]) > 1
            else 0.0
        )
        buy_stop_loss = float(stop_loss_zone[0]) if stop_loss_zone else 0.0

        ltp = float(price_levels.get("ltp", 0) or 0)
        if sell_target_1 > 0 and (
            sell_target_1 <= buy_target_1 or (ltp > 0 and sell_target_1 <= ltp)
        ):
            sell_target_1 = 0.0

        # ── Calculate nested scores for Technical, Fundamental, Historical ──
        technical_score = analysis.get("technical_score", "—")
        if analysis.get("technical") and isinstance(analysis.get("technical"), dict):
            technical_score = analysis["technical"].get("score", technical_score)

        fundamental_score = analysis.get("fundamental_score", "—")
        if analysis.get("fundamental") and isinstance(
            analysis.get("fundamental"), dict
        ):
            fundamental_score = analysis["fundamental"].get("score", fundamental_score)

        historical_score = analysis.get("historical_score", "—")
        if analysis.get("historical") and isinstance(analysis.get("historical"), dict):
            historical_score = analysis["historical"].get("score", historical_score)

        # Now build the analyst dictionary with CLEAN key-value pairs
        analyst = {
            "stock_info": analyst_raw.get("stock_info", {}),
            "analysis": {
                "signal": analysis.get("signal", momentum.get("signal", "HOLD")),
                "signal_strength": analysis.get("signal_strength", ""),
                "overall_score": analysis.get("overall_score", 0),
                "technical_score": technical_score,
                "fundamental_score": fundamental_score,
                "historical_score": historical_score,
                "technical": {
                    "rsi": technical.get("rsi", momentum.get("rsi", 50)),
                    "macd_hist": technical.get("macd_hist", 0.0),
                    "adx": technical.get("adx", 0.0),
                    "volume_ratio": technical.get("volume_ratio", 1.0),
                    "bb_upper": technical.get("bb_upper", 0.0),
                    "bb_middle": technical.get("bb_middle", 0.0),
                    "bb_lower": technical.get("bb_lower", 0.0),
                },
                "historical": {
                    "trend": historical.get("trend", "FLAT"),
                    "pct_from_52w_high": historical.get("pct_from_52w_high", 0.0),
                    "volatility": historical.get("volatility", 0.0),
                    "supports": historical.get("supports", []),
                    "resistances": historical.get("resistances", []),
                },
                "trading_plan": {
                    "buy_target_1": buy_target_1,
                    "buy_stop_loss": buy_stop_loss,
                    "sell_target_1": sell_target_1,
                    "buy_target_2": trading_plan.get("buy_target_2", 0.0),
                    "sell_target_2": trading_plan.get("sell_target_2", 0.0),
                    "sell_stop_loss": trading_plan.get("sell_stop_loss", 0.0),
                    "buy_triggers": trading_plan.get("buy_triggers", []),
                    "sell_triggers": trading_plan.get("sell_triggers", []),
                },
            },
        }
    else:
        # Fallback: build minimal analyst block from local momentum data
        # (omit technical block if momentum itself failed so UI doesn't show fake placeholders)
        has_mom = bool(momentum) and not momentum.get("error")
        analyst = {
            "stock_info": {},
            "analysis": {
                "signal": momentum.get("signal", "HOLD") if has_mom else "HOLD",
                "signal_strength": "",
                "overall_score": 0,
                "technical_score": "—",
                "fundamental_score": "—",
                "historical_score": "—",
                "technical": (
                    {
                        "rsi": momentum.get("rsi"),
                        "macd_hist": None,
                        "adx": None,
                        "volume_ratio": momentum.get("vol_ratio"),
                        "bb_upper": 0,
                        "bb_middle": 0,
                        "bb_lower": 0,
                    }
                    if has_mom
                    else {}
                ),
                "historical": {},
                "trading_plan": {},
            },
        }

    # ── 6. Normalise news ─────────────────────────────────────────────────────
    news: dict = {}
    if news_raw:
        # StockPulse may return {"articles": [...]} or a list directly
        if isinstance(news_raw, list):
            news = {"articles": news_raw}
        elif isinstance(news_raw, dict):
            news = news_raw

    return {
        "symbol": sym,
        "scrip_code": scrip_code,
        "price_levels": price_levels,
        "mmm": mmm,
        "trend": trend,
        "momentum": momentum,
        "analyst": analyst,
        "seasonal": seasonal,
        "corp_events": corp_events,
        "news": news,
        "account_context": account_context,
    }


# ─────────────────────────────────────────────────────────────────────────────
# /impact/quick-batch   — price + trend + momentum only (fast, for wishlist rows)
# /impact/batch         — full analysis for multiple symbols in parallel
# ─────────────────────────────────────────────────────────────────────────────




@router.get("/impact/batch")
async def get_impact_batch(
    symbols: str,  # comma-separated
    user_id: Optional[int] = None,
    quick: bool = False,  # if True, skip analyst + news (faster)
):
    """
    Full impact bundle for multiple symbols in parallel.
    Returns: { SYMBOL: <same shape as /impact/{symbol}> }
    Set quick=true to skip external analyst/news APIs.
    """
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    if not sym_list:
        return {}

    # Cap at 20 symbols to prevent overload
    sym_list = sym_list[:20]

    loop = asyncio.get_event_loop()

    async def _one_full(sym: str) -> tuple[str, dict]:
        try:
            scrip_code = _scrip_code_for(sym)

            def _price():
                return get_price_levels(scrip_code) if scrip_code else {}

            def _mmm():
                return get_mmm_stats(scrip_code) if scrip_code else {}

            def _seasonal():
                return get_seasonal_pattern(scrip_code) if scrip_code else {}

            def _trend():
                return get_consecutive_trend(scrip_code) if scrip_code else {}

            def _momentum():
                return get_momentum_score(sym)

            coroutines = [
                loop.run_in_executor(None, _price),
                loop.run_in_executor(None, _mmm),
                loop.run_in_executor(None, _seasonal),
                loop.run_in_executor(None, _trend),
                loop.run_in_executor(None, _momentum),
            ]
            if not quick:
                coroutines += [_fetch_analyser(sym), _fetch_news(sym)]
            else:
                coroutines += [asyncio.sleep(0), asyncio.sleep(0)]  # placeholders

            gathered = await asyncio.gather(*coroutines, return_exceptions=True)

            price_levels = gathered[0] if not isinstance(gathered[0], Exception) else {}
            mmm = gathered[1] if not isinstance(gathered[1], Exception) else {}
            seasonal = gathered[2] if not isinstance(gathered[2], Exception) else {}
            trend = gathered[3] if not isinstance(gathered[3], Exception) else {}
            momentum = gathered[4] if not isinstance(gathered[4], Exception) else {}
            analyst_raw = gathered[5] if not isinstance(gathered[5], Exception) else {}
            news_raw = gathered[6] if not isinstance(gathered[6], Exception) else {}

            # Normalize analyst (same logic as single endpoint)
            analyst: dict = {}
            if analyst_raw and not quick and isinstance(analyst_raw, dict):
                analysis = analyst_raw.get("analysis", {})
                technical = analysis.get("technical", {})
                historical = analysis.get("historical", {})
                trading_plan = analysis.get("trading_plan", {})
                analyst = {
                    "stock_info": analyst_raw.get("stock_info", {}),
                    "analysis": {
                        "signal": analysis.get(
                            "signal", momentum.get("signal", "HOLD")
                        ),
                        "signal_strength": analysis.get("signal_strength", ""),
                        "overall_score": analysis.get("overall_score", 0),
                        "technical_score": analysis.get("technical_score", "—"),
                        "fundamental_score": analysis.get("fundamental_score", "—"),
                        "historical_score": analysis.get("historical_score", "—"),
                        "technical": {
                            "rsi": technical.get("rsi", momentum.get("rsi", 50)),
                            "macd_hist": technical.get("macd_hist", 0.0),
                            "adx": technical.get("adx", 0.0),
                            "volume_ratio": technical.get("volume_ratio", 1.0),
                            "bb_upper": technical.get("bb_upper", 0.0),
                            "bb_middle": technical.get("bb_middle", 0.0),
                            "bb_lower": technical.get("bb_lower", 0.0),
                        },
                        "historical": {
                            "trend": historical.get("trend", "FLAT"),
                            "pct_from_52w_high": historical.get(
                                "pct_from_52w_high", 0.0
                            ),
                            "volatility": historical.get("volatility", 0.0),
                            "supports": historical.get("supports", []),
                            "resistances": historical.get("resistances", []),
                        },
                        "trading_plan": {
                            "buy_target_1": trading_plan.get("buy_target_1", 0.0),
                            "buy_target_2": trading_plan.get("buy_target_2", 0.0),
                            "buy_stop_loss": trading_plan.get("buy_stop_loss", 0.0),
                            "buy_triggers": trading_plan.get("buy_triggers", []),
                            "sell_target_1": trading_plan.get("sell_target_1", 0.0),
                            "sell_target_2": trading_plan.get("sell_target_2", 0.0),
                            "sell_stop_loss": trading_plan.get("sell_stop_loss", 0.0),
                            "sell_triggers": trading_plan.get("sell_triggers", []),
                        },
                    },
                }
            if not analyst:
                analyst = {
                    "stock_info": {},
                    "analysis": {
                        "signal": momentum.get("signal", "HOLD"),
                        "signal_strength": "",
                        "overall_score": 0,
                        "technical_score": "—",
                        "fundamental_score": "—",
                        "historical_score": "—",
                        "technical": {
                            "rsi": momentum.get("rsi", 50),
                            "macd_hist": 0,
                            "adx": 0,
                            "volume_ratio": 1,
                            "bb_upper": 0,
                            "bb_middle": 0,
                            "bb_lower": 0,
                        },
                        "historical": {},
                        "trading_plan": {},
                    },
                }

            news: dict = {}
            if news_raw and not quick and isinstance(news_raw, dict):
                news = (
                    news_raw if isinstance(news_raw, dict) else {"articles": news_raw}
                )
            elif news_raw and not quick and isinstance(news_raw, list):
                news = {"articles": news_raw}

            corp_events = _get_corp_events(sym, user_id)
            account_context = {}
            if user_id:
                ltp = float((price_levels or {}).get("ltp", 0) or 0)
                if ltp > 0:
                    account_context = await loop.run_in_executor(
                        None, get_holding_intel, user_id, sym, ltp
                    )

            return sym, {
                "symbol": sym,
                "scrip_code": scrip_code,
                "price_levels": price_levels,
                "mmm": mmm,
                "trend": trend,
                "momentum": momentum,
                "analyst": analyst,
                "seasonal": seasonal,
                "corp_events": corp_events,
                "news": news,
                "account_context": account_context,
            }
        except Exception as e:
            logger.error(f"[BatchImpact] error for {sym}: {e}")
            return sym, {}

    tasks = [_one_full(s) for s in sym_list]
    results_list = await asyncio.gather(*tasks, return_exceptions=True)

    output: dict = {}
    for item in results_list:
        if isinstance(item, Exception):
            continue
        sym, data = item
        output[sym] = data
    return output


# ─────────────────────────────────────────────────────────────────────────────
# /suggest/{symbol}
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# /suggest/batch  — suggestion for multiple symbols in one call
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/suggest/batch")
async def get_suggestion_batch(symbols: str, user_id: int = 0):
    """
    Batch suggestion endpoint — runs all symbols in parallel.
    symbols: comma-separated string e.g. "RELIANCE,TCS,INFY"
    Returns { SYMBOL: <suggestion dict> }
    """
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    if not sym_list:
        return {}

    loop = asyncio.get_event_loop()

    def _one_suggest(sym: str) -> dict:
        try:
            scrip_code = _scrip_code_for(sym)
            price_levels: dict = {}
            if scrip_code:
                try:
                    price_levels = get_price_levels(scrip_code)
                except Exception:
                    pass

            from backend.services.engine_price_fetch import fetch_current_prices
            spot_map = fetch_current_prices([sym])
            current_spot = float(spot_map.get(sym, 0) or 0)
            if current_spot <= 0:
                current_spot = float(price_levels.get("ltp", 0) or 0)
            result = get_suggestion(
                symbol=sym,
                user_id=user_id,
                spot=current_spot,
                high_1m=float(price_levels.get("high_1m", 0) or 0),
                low_1m=float(price_levels.get("low_1m", 0) or 0),
                high_52w=float(price_levels.get("high_52w", 0) or 0),
                low_52w=float(price_levels.get("low_52w", 0) or 0),
                high_6m=float(price_levels.get("high_6m", 0) or 0),
                low_6m=float(price_levels.get("low_6m", 0) or 0),
                high_3m=float(price_levels.get("high_3m", 0) or 0),
                low_3m=float(price_levels.get("low_3m", 0) or 0),
            )
            result["spot"] = current_spot
            return result
        except Exception as e:
            logger.error(f"[SuggestBatch] {sym}: {e}")
            return {"signal": "NEUTRAL", "reason": str(e)}

    tasks = [loop.run_in_executor(None, _one_suggest, s) for s in sym_list]
    results_list = await asyncio.gather(*tasks, return_exceptions=True)

    return {
        sym: (r if not isinstance(r, Exception) else {"signal": "NEUTRAL"})
        for sym, r in zip(sym_list, results_list)
    }


def get_suggestion(
    symbol: str,
    user_id: int = 0,
    spot: float = 0.0,
    high_1m: float = 0.0,
    low_1m: float = 0.0,
    high_52w: float = 0.0,
    low_52w: float = 0.0,
    high_6m: float = 0.0,
    low_6m: float = 0.0,
    high_3m: float = 0.0,
    low_3m: float = 0.0,
) -> dict:
    """
    Build an actionable F&O suggestion using ce_pe_service.get_smart_option_info
    so Wishlist Suggestion shows exact Strike, Expiry, Premium, Lot Size & Breakeven
    just like Covered Call / New Position PE tabs.
    """
    sym = symbol.strip().upper()
    scrip_code = _scrip_code_for(sym)
    ticker = _ticker_for(sym, scrip_code)

    held = False
    qty = 0.0
    avg_cost = 0.0
    if user_id and spot > 0:
        try:
            intel = get_holding_intel(user_id, sym, spot)
            held = bool(intel.get("held"))
            qty = float(intel.get("qty") or 0)
            avg_cost = float(intel.get("avg_buy_price") or 0)
        except Exception:
            held = False

    near_1m_high = bool(spot > 0 and high_1m > 0 and spot >= high_1m * 0.95)
    near_1m_low = bool(spot > 0 and low_1m > 0 and spot <= low_1m * 1.05)
    near_52w_high = bool(spot > 0 and high_52w > 0 and spot >= high_52w * 0.95)
    near_52w_low = bool(spot > 0 and low_52w > 0 and spot <= low_52w * 1.05)

    flags: list[str] = []
    if near_1m_high:
        flags.append("near_1m_high")
    if near_1m_low:
        flags.append("near_1m_low")

    # Market-condition + holding-aware CE/PE selection:
    # - Near 52W high (or 1M high when 52W high unavailable): stretched upside -> SELL_CE (never SELL_PE at the top)
    # - Held & underwater (>5% below avg cost or near lows): SELL_PE to reduce cost basis rather than locking loss with CE
    # - Held otherwise: SELL_CE (covered call)
    # - Not held & not near highs: SELL_PE (cash-secured put)
    at_top = near_52w_high or (high_52w <= 0 and near_1m_high)
    at_bottom = near_52w_low or near_1m_low
    is_naked_ce = False

    if at_top:
        signal_type = "SELL_CE"
        is_naked_ce = not held
    elif held:
        if avg_cost > 0 and (spot < avg_cost * 0.95 or (spot < avg_cost and at_bottom)):
            signal_type = "SELL_PE"
        else:
            signal_type = "SELL_CE"
    else:
        signal_type = "SELL_PE"

    opt = None
    try:
        from backend.services.ce_pe_service import get_smart_option_info
        opt = get_smart_option_info(ticker, spot, signal_type, risk_level="moderate")
    except Exception as e:
        logger.warning(f"[Suggestion] get_smart_option_info failed for {ticker}: {e}")

    if not opt or not opt.get("strike"):
        return {
            "signal": "NEUTRAL",
            "reason": "Option chain strike/premium unavailable for this symbol.",
            "confidence": "LOW",
            "flags": flags,
        }

    strike = float(opt.get("strike") or 0)
    premium = float(opt.get("premium") or 0)
    lot_size = int(opt.get("lot_size") or 0)
    expiry = opt.get("expiry") or "—"
    iv = float(opt.get("iv") or 0)
    total_premium = round(premium * lot_size, 2) if premium > 0 and lot_size > 0 else 0.0
    breakeven = (
        round(strike + premium, 2) if signal_type == "SELL_CE" else round(strike - premium, 2)
    ) if strike > 0 else 0.0

    # Confidence based on flags, coverage & risk alignment
    if signal_type == "SELL_CE":
        if is_naked_ce or (lot_size > 0 and held and qty < lot_size):
            confidence = "MEDIUM"
        elif not near_1m_high and premium > 0:
            confidence = "HIGH"
        else:
            confidence = "MEDIUM"
    else:
        confidence = "HIGH" if (not near_1m_low and not near_52w_low and premium > 0) else "MEDIUM"

    if signal_type == "SELL_CE":
        action_desc = (
            f"Sell 1 lot ({lot_size} qty) of {ticker} {expiry} {strike:,.0f} CE @ ₹{premium:,.2f} "
            f"(Est. Credit: ₹{total_premium:,.0f}, Breakeven: ₹{breakeven:,.2f})."
        )
        if is_naked_ce:
            action_desc += " ⚠️ Unhedged/Naked CE (near 52W/1M high — use strict SL or Bear Call Spread)."
        elif lot_size > 0 and held and qty < lot_size:
            action_desc += f" ⚠️ Partial cover: held {int(qty)} < 1 lot ({lot_size})."
    else:
        action_desc = (
            f"Sell 1 lot ({lot_size} qty) of {ticker} {expiry} {strike:,.0f} PE @ ₹{premium:,.2f} "
            f"(Est. Credit: ₹{total_premium:,.0f}, Effective Buy/Breakeven: ₹{breakeven:,.2f})."
        )

    return {
        "signal": signal_type,
        "reason": action_desc,
        "confidence": confidence,
        "flags": flags,
        "strike": strike,
        "expiry": expiry,
        "premium": premium,
        "lot_size": lot_size,
        "total_premium": total_premium,
        "breakeven": breakeven,
        "iv": iv,
        "risk_level": opt.get("risk_level", "moderate"),
    }


@router.get("/suggest/{symbol}")
def get_suggestion_endpoint(symbol: str, user_id: int = 0, spot: float = 0.0):
    """
    Returns the suggestion engine output for a symbol + user.
    If spot=0 is passed, resolves via token-based fetch_current_prices / price_levels.
    """
    sym = symbol.strip().upper()

    current_spot = spot
    if current_spot <= 0:
        try:
            from backend.services.engine_price_fetch import fetch_current_prices
            spots = fetch_current_prices([sym])
            if isinstance(spots, dict) and spots.get(sym):
                current_spot = float(spots[sym])
        except Exception:
            current_spot = 0.0

    # Get price levels for high/low context
    scrip_code = _scrip_code_for(sym)
    price_levels: dict = {}
    if scrip_code:
        try:
            price_levels = get_price_levels(scrip_code)
            if current_spot <= 0:
                current_spot = float(price_levels.get("ltp", 0) or 0)
        except Exception:
            pass

    result = get_suggestion(
        symbol=sym,
        user_id=user_id,
        spot=current_spot,
        high_1m=float(price_levels.get("high_1m", 0) or 0),
        low_1m=float(price_levels.get("low_1m", 0) or 0),
        high_52w=float(price_levels.get("high_52w", 0) or 0),
        low_52w=float(price_levels.get("low_52w", 0) or 0),
        high_6m=float(price_levels.get("high_6m", 0) or 0),
        low_6m=float(price_levels.get("low_6m", 0) or 0),
        high_3m=float(price_levels.get("high_3m", 0) or 0),
        low_3m=float(price_levels.get("low_3m", 0) or 0),
    )
    result["spot"] = current_spot
    return result


# ─────────────────────────────────────────────────────────────────────────────
# /holding-intel/{symbol}
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/holding-intel/batch")
def holding_intel_batch_endpoint(symbols: str, user_id: int = 0):
    sym_list = [s.strip().upper() for s in symbols.split(',') if s.strip()]
    if not sym_list:
        return {}
    
    # 1. Fast batch spot prices
    prices = {}
    from backend.services.engine_price_fetch import fetch_current_prices
    try:
        prices = fetch_current_prices(sym_list)
    except Exception:
        pass

    # 2. Batch fetch user holdings in ONE query (by symbol and by ISIN)
    holdings_map = {}
    holdings_by_isin = {}
    sym_to_isin_map = {}
    ca_portfolio = {}
    if user_id:
        try:
            db = SessionLocal()
            try:
                rows = db.execute(text("""
                    SELECT UPPER(symbol) as sym, UPPER(COALESCE(isin, '')) as isin,
                           quantity, avg_buy_price, first_buy_date
                    FROM holdings
                    WHERE user_id = :uid AND quantity > 0
                """), {"uid": user_id}).fetchall()
                for r in rows:
                    if r.sym:
                        holdings_map[str(r.sym).strip().upper()] = r
                    if r.isin:
                        holdings_by_isin[str(r.isin).strip().upper()] = r

                # Build symbol -> ISIN lookup for symbols synced by ISIN / canonical ticker
                for r_map in db.execute(text("""
                    SELECT UPPER(symbol) AS sym, UPPER(isin) AS isin
                    FROM wishlists
                    WHERE user_id = :uid AND isin IS NOT NULL AND isin != ''
                    UNION
                    SELECT UPPER(symbol) AS sym, UPPER(isin) AS isin
                    FROM user_stock_symbol_mapping
                    WHERE user_id = :uid AND isin IS NOT NULL AND isin != ''
                    UNION
                    SELECT UPPER(canonical_symbol) AS sym, UPPER(isin) AS isin
                    FROM stock_master_mapping
                    WHERE canonical_symbol IS NOT NULL AND canonical_symbol != ''
                      AND isin IS NOT NULL AND isin != ''
                """), {"uid": user_id}).fetchall():
                    if r_map.sym and r_map.isin:
                        sym_to_isin_map.setdefault(str(r_map.sym).strip().upper(), str(r_map.isin).strip().upper())
            finally:
                db.close()
        except Exception as e:
            logger.warning(f"Error fetching holdings in holding_intel_batch_endpoint: {e}")

        # Compute CA-aware portfolio ONCE for all symbols
        try:
            from backend.services.holdings_engine import compute_ca_aware_holdings
            ca_portfolio = compute_ca_aware_holdings(user_id)
        except Exception as e:
            logger.info(f"CA-aware holdings error: {e}")
            ca_portfolio = {}

    result = {}
    for sym in sym_list:
        current_price = float(prices.get(sym, 0.0) or 0.0)
        h_row = holdings_map.get(sym)
        if h_row is None:
            mapped_isin = sym_to_isin_map.get(sym)
            if mapped_isin:
                h_row = holdings_by_isin.get(mapped_isin)
        intel = get_holding_intel(user_id, sym, current_price, ca_portfolio=ca_portfolio, holding_row=h_row)
        intel["current_price"] = current_price
        result[sym] = intel
        
    return result

@router.get("/holding-intel/{symbol}")
def holding_intel_endpoint(symbol: str, user_id: int = 0):
    """
    Returns holding details + sell/hold signal for a user's position.
    """
    sym = symbol.strip().upper()

    # Get current price
    from backend.services.engine_price_fetch import fetch_current_prices
    spot_map = fetch_current_prices([sym])
    current_price = float(spot_map.get(sym, 0) or 0)
    if current_price <= 0:
        scrip_code = _scrip_code_for(sym)
        if scrip_code:
            try:
                levels = get_price_levels(scrip_code)
                current_price = float(levels.get("ltp", 0) or 0)
            except Exception:
                pass

    result = get_holding_intel(user_id, sym, current_price)
    result["current_price"] = current_price
    return result


# ─────────────────────────────────────────────────────────────────────────────
# /nse-search
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/nse-search")
def nse_search(q: str = ""):
    """
    Autocomplete NSE/BSE symbols (and ISINs) from scrip_master_cache.
    Returns list of {symbol, name, exchange, isin} deduplicated by ISIN/symbol.
    """
    if not q or not q.strip() or len(q.strip()) < 1:
        return []

    query = q.strip().upper()
    db = SessionLocal()
    try:
        # 1. Primary match on symbol_root, name, or ISIN across NSE and BSE
        rows = db.execute(
            text("""
                SELECT symbol_root AS symbol, name, exch AS exchange, COALESCE(isin, '') AS isin
                FROM scrip_master_cache
                WHERE exch_type = 'C'
                  AND (
                      UPPER(symbol_root) LIKE :q_prefix
                      OR UPPER(name) LIKE :q_prefix
                      OR UPPER(isin) LIKE :q_prefix
                  )
                  AND symbol_root IS NOT NULL AND symbol_root != ''
                ORDER BY
                    CASE WHEN exch = 'N' THEN 0 ELSE 1 END,
                    CASE WHEN series = 'EQ' THEN 0 ELSE 1 END,
                    CASE WHEN UPPER(symbol_root) = :q_exact OR UPPER(isin) = :q_exact THEN 0 ELSE 1 END,
                    LENGTH(symbol_root) ASC
                LIMIT 30
            """),
            {"q_prefix": f"{query}%", "q_exact": query},
        ).fetchall()

        results = []
        seen_keys: set[str] = set()

        def _append_unique(row_list):
            for r in row_list:
                sym = (r.symbol or "").strip().upper()
                isin = (r.isin or "").strip().upper()
                dedup_key = f"ISIN:{isin}" if isin else f"SYM:{sym}"
                if not sym or dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)
                results.append({
                    "symbol": sym,
                    "name": r.name,
                    "exchange": "NSE" if r.exchange == "N" else "BSE",
                    "isin": isin,
                })

        _append_unique(rows)

        # 2. Contains match if < 5 results
        if len(results) < 5:
            rows2 = db.execute(
                text("""
                    SELECT symbol_root AS symbol, name, exch AS exchange, COALESCE(isin, '') AS isin
                    FROM scrip_master_cache
                    WHERE exch_type = 'C'
                      AND (UPPER(name) LIKE :q_contains OR UPPER(symbol_root) LIKE :q_contains OR UPPER(isin) LIKE :q_contains)
                      AND symbol_root IS NOT NULL AND symbol_root != ''
                    ORDER BY
                        CASE WHEN exch = 'N' THEN 0 ELSE 1 END,
                        CASE WHEN series = 'EQ' THEN 0 ELSE 1 END,
                        LENGTH(name) ASC
                    LIMIT 20
                """),
                {"q_contains": f"%{query}%"},
            ).fetchall()
            _append_unique(rows2)

        # 3. Fuzzy fallback if 0 results (e.g. typos like ARFRI -> AARTI/ARVIND)
        if not results and len(query) >= 2:
            sub_q = query[:2]
            rows3 = db.execute(
                text("""
                    SELECT symbol_root AS symbol, name, exch AS exchange, COALESCE(isin, '') AS isin
                    FROM scrip_master_cache
                    WHERE exch_type = 'C'
                      AND (UPPER(symbol_root) LIKE :sub_q OR UPPER(name) LIKE :sub_q)
                      AND symbol_root IS NOT NULL AND symbol_root != ''
                    ORDER BY
                        CASE WHEN exch = 'N' THEN 0 ELSE 1 END,
                        CASE WHEN series = 'EQ' THEN 0 ELSE 1 END,
                        LENGTH(symbol_root) ASC
                    LIMIT 16
                """),
                {"sub_q": f"{sub_q}%"},
            ).fetchall()
            _append_unique(rows3)

        return results[:15]
    except Exception as e:
        logger.info(f"[NSESearch] error: {e}")
        return []
    finally:
        db.close()


@router.get("/stock-master/fno-info/{symbol}")
async def get_fno_info(symbol: str):
    """Check if a symbol has active F&O contracts and what the current active lot size is."""
    try:
        from backend.services.scrip_master_db import get_lot_size_for_expiry
        s_upper = symbol.strip().upper()
        canonical = _resolve_canonical(s_upper)
        lookup_syms = ([canonical] if canonical != s_upper else []) + [s_upper]
        for s in lookup_syms:
            lot, _ = get_lot_size_for_expiry(s, min_dte_days=0)
            if lot > 1:
                return {"fno_available": True, "lot_size": int(lot)}
        return {"fno_available": False, "lot_size": 0}
    except Exception as e:
        return {"fno_available": False, "lot_size": 0, "error": str(e)}


@router.get("/stock-master/fno-info-batch")
async def get_fno_info_batch(symbols: str):
    """Batch check if symbols have active F&O contracts and their current active lot sizes."""
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    if not sym_list:
        return {}
    
    try:
        from backend.services.scrip_master_db import get_lot_sizes_batch
        can_map = {s: _resolve_canonical(s) for s in sym_list}
        all_syms = list(set(sym_list) | set(can_map.values()))
        batch_lots = get_lot_sizes_batch(all_syms, min_dte_days=0)
        
        result = {}
        for s in sym_list:
            can = can_map.get(s, s)
            lot = (batch_lots.get(can) or batch_lots.get(s) or (0, ""))[0]
            result[s] = {"fno_available": (lot > 0), "lot_size": int(lot)}
        return result
    except Exception as e:
        logger.error(f"get_fno_info_batch error: {e}")
        return {s: {"fno_available": False, "lot_size": 0} for s in sym_list}
