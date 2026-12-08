"""
intraday_5pct_service.py
=========================
5% Daily Intraday Dashboard — backend pipeline.

Implements the 4-phase design:
  Phase 1  Screening pool     — holdings + wishlist + open F&O underlyings + optional custom list
  Phase 2  Edge analysis      — volatility / range-position / trend / momentum / seasonal / corp-events
  Phase 3  Table construction — direction, 5% target, odds, reason, instrument, F&O strike/premium, stop-loss
  Phase 4  Sanity-check filter — rejects symbols whose live LTP is wildly inconsistent with recent
                                  history (the ABFRL-type "wrong ISIN mapping" bug class described
                                  in the app). Flagged rows are returned separately so the UI can
                                  prompt the user to fix the Stock Master mapping instead of quietly
                                  showing garbage numbers.

Pure functions, DB-only where needed — no Streamlit / FastAPI imports here so it can be unit tested
and reused from both a router and a background cron.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import date, datetime, timedelta
from typing import Optional
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import text

from backend.database import SessionLocal
from backend.services.ce_pe_service import get_smart_option_info
from backend.services.analysis_service import (
    get_price_levels,
    get_mmm_stats,
    get_seasonal_pattern,
    get_consecutive_trend,
    get_momentum_score,
)
from backend.services.engine_price_fetch import fetch_current_prices

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Tunables
# ─────────────────────────────────────────────────────────────────────────────

TARGET_PCT = 5.0                 # the "5% move" target
SANITY_DEVIATION_PCT = 200.0     # if LTP deviates > this % from 7-day avg -> flag as data error
MIN_VOL_FOR_5PCT = 1.5           # 90d std_dev as % of price; below this, 5% is statistically unlikely
STREAK_TREND_DAYS = 3            # consecutive-day streak considered "notable"
NEAR_BAND_TOLERANCE_PCT = 1.0    # how close to 1M high/low / 2-sigma band counts as "at the edge"
CORP_EVENT_LOOKAHEAD_DAYS = 7
OPTION_TARGET_MULTIPLIER_LOW = 2.0
OPTION_TARGET_MULTIPLIER_HIGH = 3.0


def _safe(v, default=0.0) -> float:
    try:
        f = float(v)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return default


def _clean_symbol(sym: str) -> str:
    """Extracts the underlying ticker if symbol is formatted as a derivative contract string."""
    if not sym:
        return ""
    s = str(sym).strip().upper()
    m = re.match(r'^([A-Z0-9_\-]+?)\d{2}[A-Z]{3}\d*(?:\.\d+)?(?:CE|PE|FUT)$', s)
    if m:
        return m.group(1).strip()
    return s


# ─────────────────────────────────────────────────────────────────────────────
# PHASE 1 — Screening pool
# ─────────────────────────────────────────────────────────────────────────────

def build_screening_pool(user_id: int, custom_symbols: Optional[list[str]] = None) -> list[str]:
    """
    Union of: current equity holdings, wishlist symbols, underlyings with open
    F&O positions, and an optional user-supplied comma list.
    Returns a de-duplicated, upper-cased list of canonical-ish symbols.
    """
    db = SessionLocal()
    pool: set[str] = set()
    try:
        # 1. Any stock the user has ever traded (from transactions table)
        rows = db.execute(
            text("""
                SELECT DISTINCT symbol FROM transactions
                WHERE user_id = :uid AND segment IN ('EQ', 'CASH', 'EQUITY')
            """),
            {"uid": user_id},
        ).fetchall()
        pool.update(_clean_symbol(r.symbol) for r in rows if r.symbol)

        # 2. Wishlist stocks
        rows = db.execute(
            text("SELECT DISTINCT symbol FROM wishlists WHERE user_id = :uid"),
            {"uid": user_id},
        ).fetchall()
        pool.update(_clean_symbol(r.symbol) for r in rows if r.symbol)

        # 3. Any underlying stock from F&O transactions (ever traded)
        rows = db.execute(
            text("""
                SELECT DISTINCT underlying FROM fno_transactions
                WHERE user_id = :uid
            """),
            {"uid": user_id},
        ).fetchall()
        pool.update(_clean_symbol(r.underlying) for r in rows if r.underlying)
        
        # 4. In case they have manual holdings uploaded with no transactions
        rows = db.execute(
            text("""
                SELECT DISTINCT symbol FROM holdings
                WHERE user_id = :uid AND segment = 'EQ'
            """),
            {"uid": user_id},
        ).fetchall()
        pool.update(_clean_symbol(r.symbol) for r in rows if r.symbol)
        
    except Exception as e:
        logger.error(f"[Intraday5pct] build_screening_pool DB error: {e}", exc_info=True)
    finally:
        db.close()

    if custom_symbols:
        pool.update(_clean_symbol(s) for s in custom_symbols if s.strip())

    pool.discard("")
    return sorted(pool)


def get_user_coverage_map(user_id: int) -> dict[str, dict]:
    """
    Returns a dict mapping UPPER canonical symbol -> {
        "equity_qty": float,
        "futures_qty": float,
    }
    Checks if the user holds the stock in equity or has an open long future.
    """
    if not user_id:
        return {}
    db = SessionLocal()
    coverage: dict[str, dict] = {}
    try:
        # 1. Equity holdings (including mapped canonical symbols)
        eq_rows = db.execute(text("""
            SELECT 
                UPPER(COALESCE(sm.canonical_symbol, h.symbol)) as sym,
                SUM(h.quantity) as qty
            FROM holdings h
            LEFT JOIN (
                SELECT user_id, UPPER(symbol) as symbol, MAX(isin) as isin
                FROM user_stock_symbol_mapping
                WHERE user_id = :uid
                GROUP BY user_id, UPPER(symbol)
            ) usm ON usm.user_id = h.user_id AND usm.symbol = UPPER(h.symbol)
            LEFT JOIN stock_master_mapping sm ON sm.isin = usm.isin
            WHERE h.user_id = :uid AND h.quantity > 0 AND (h.segment IN ('EQ', 'CASH', 'EQUITY') OR h.segment IS NULL)
            GROUP BY 1
        """), {"uid": user_id}).fetchall()
        for r in eq_rows:
            sym = str(r.sym or "").strip().upper()
            if sym:
                coverage[sym] = {"equity_qty": float(r.qty or 0), "futures_qty": 0.0}

        # 2. Long Futures positions
        fut_rows = db.execute(text("""
            SELECT UPPER(underlying) as sym, SUM(open_qty) as fut_qty
            FROM fno_open_positions
            WHERE user_id = :uid 
              AND instrument_type = 'FUT'
              AND open_qty > 0
              AND (expiry_date IS NULL OR expiry_date >= CURDATE())
            GROUP BY UPPER(underlying)
        """), {"uid": user_id}).fetchall()
        for r in fut_rows:
            sym = str(r.sym or "").strip().upper()
            if sym:
                if sym not in coverage:
                    coverage[sym] = {"equity_qty": 0.0, "futures_qty": float(r.fut_qty or 0)}
                else:
                    coverage[sym]["futures_qty"] += float(r.fut_qty or 0)
    except Exception as e:
        logger.error(f"[Intraday5pct] get_user_coverage_map error for user {user_id}: {e}")
    finally:
        db.close()
    return coverage


_SCRIP_CODE_CACHE: dict[str, Optional[int]] = {}

def _batch_warm_scrip_codes(symbols: list[str]) -> None:
    missing = [s.strip().upper() for s in symbols if s and s.strip().upper() not in _SCRIP_CODE_CACHE]
    if not missing:
        return
    db = SessionLocal()
    try:
        rows = db.execute(
            text("""
                SELECT symbol_root, scrip_code FROM scrip_master_cache
                WHERE symbol_root IN :syms
                  AND exch = 'N' AND exch_type = 'C'
                  AND scrip_code IS NOT NULL AND scrip_code != ''
            """),
            {"syms": tuple(missing)},
        ).fetchall()
        for r in rows:
            if r.symbol_root and r.scrip_code:
                _SCRIP_CODE_CACHE[r.symbol_root.strip().upper()] = int(r.scrip_code)
    except Exception:
        pass
    finally:
        db.close()


def _scrip_code_for(symbol: str) -> Optional[int]:
    """Resolve a canonical NSE scrip_code for historical-data calls."""
    sym_upper = symbol.strip().upper()
    if sym_upper in _SCRIP_CODE_CACHE:
        return _SCRIP_CODE_CACHE[sym_upper]

    db = SessionLocal()
    try:
        row = db.execute(
            text("""
                SELECT scrip_code FROM scrip_master_cache
                WHERE symbol_root = :sym
                AND exch = 'N' AND exch_type = 'C'
                AND scrip_code IS NOT NULL AND scrip_code != ''
                UNION
                SELECT scrip_code FROM scrip_master_cache
                WHERE name = :sym
                AND exch = 'N' AND exch_type = 'C'
                AND scrip_code IS NOT NULL AND scrip_code != ''
                LIMIT 1
            """),
            {"sym": sym_upper},
        ).first()
        res = int(row.scrip_code) if row and row.scrip_code else None
        _SCRIP_CODE_CACHE[sym_upper] = res
        return res
    except Exception:
        return None
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# PHASE 4 (run early, gates Phase 2/3) — Sanity check
# ─────────────────────────────────────────────────────────────────────────────

def _sanity_check(symbol: str, ltp: float, price_levels: dict) -> Optional[str]:
    """
    Returns None if the LTP looks consistent with recent range, else a
    human-readable reason the symbol should be excluded/flagged.
    Compares LTP against the 1M high/low band (a proxy for "recent avg price").
    A wrong ISIN/scrip mapping (e.g. ABFRL priced at HDFC's level) produces a
    LTP that is nowhere near the 1M high/low window fetched for that symbol —
    this cannot happen if the mapping is correct, since price_levels and the
    live LTP come from the SAME resolved instrument in a consistent system,
    but WILL happen if price_service / engine_price_fetch resolve to two
    different underlyings for the same nominal symbol.
    """
    if ltp <= 0:
        return "No live price available"

    high_1m = _safe(price_levels.get("high_1m"))
    low_1m = _safe(price_levels.get("low_1m"))
    if high_1m <= 0 or low_1m <= 0:
        # Not enough history to sanity check — allow through but caller may
        # want to treat this as lower-confidence.
        return None

    mid = (high_1m + low_1m) / 2.0
    if mid <= 0:
        return None

    deviation_pct = abs(ltp - mid) / mid * 100.0
    if deviation_pct > SANITY_DEVIATION_PCT:
        return (
            f"LTP ₹{ltp:,.2f} deviates {deviation_pct:.0f}% from recent 1M range "
            f"(₹{low_1m:,.4f}–₹{high_1m:,.4f}). Likely wrong ISIN/symbol mapping — "
            f"check Stock Master tab and re-link this symbol."
        )
    return None


# ─────────────────────────────────────────────────────────────────────────────
# PHASE 2 — Edge analysis for a single symbol
# ─────────────────────────────────────────────────────────────────────────────

def _fetch_raw_factors_for_symbol(symbol: str, user_id: int, lookbacks: dict = None, live_price: Optional[float] = None) -> Optional[dict]:
    scrip_code = _scrip_code_for(symbol)
    lookbacks = lookbacks or {}

    price_levels = get_price_levels(scrip_code) if scrip_code else {}
    mmm = get_mmm_stats(scrip_code, days=lookbacks.get("range", 90)) if scrip_code else {}
    seasonal = get_seasonal_pattern(scrip_code) if scrip_code else {}
    trend = get_consecutive_trend(scrip_code) if scrip_code else {}
    momentum = get_momentum_score(symbol, rsi_period=lookbacks.get("momentum", 14))

    # Prioritize live market price; only fallback to historical close if live quote is unavailable
    if live_price is not None:
        ltp = _safe(live_price)
    else:
        spot_map = fetch_current_prices([symbol])
        ltp = _safe(spot_map.get(symbol))
    if ltp <= 0:
        ltp = _safe(price_levels.get("ltp"))
    if ltp <= 0:
        return None

    # ── Phase 4 sanity gate ──────────────────────────────────────────────
    flag_reason = _sanity_check(symbol, ltp, price_levels)
    if flag_reason:
        return {
            "symbol": symbol,
            "flagged": True,
            "flag_reason": flag_reason,
            "ltp": round(ltp, 4),
        }

    # ── A. Volatility check ─────────────────────────────────────────────
    std_dev = _safe(mmm.get("std_dev"))
    std_dev_pct = round((std_dev / ltp) * 100, 2) if ltp else 0.0
    max_spike_pct = _safe(price_levels.get("max_spike_pct"))
    max_drop_pct = _safe(price_levels.get("max_drop_pct"))

    vol_capable = (std_dev_pct >= 2.5) or (
        abs(max_spike_pct) >= TARGET_PCT - 0.5 or abs(max_drop_pct) >= TARGET_PCT - 0.5
    )

    high_1m = _safe(price_levels.get("high_1m"))
    low_1m = _safe(price_levels.get("low_1m"))
    band_2s_low = _safe(mmm.get("band_2s_low"))
    band_2s_high = _safe(mmm.get("band_2s_high"))

    streak = int(trend.get("streak", 0) or 0)
    streak_dir = trend.get("direction", "FLAT")

    rsi = _safe(momentum.get("rsi"), 50.0)
    mac_sig = str(momentum.get("macd_signal", "") or "")
    mom_signal = str(momentum.get("signal", "HOLD") or "HOLD")

    season_rank = str(seasonal.get("current_month_rank", "neutral"))
    corp_note = _upcoming_corp_event(symbol, user_id)

    if not vol_capable:
        return None  # can't realistically hit 5% today — drop from the table

    return {
        "symbol": symbol,
        "user_id": user_id,
        "flagged": False,
        "ltp": round(ltp, 4),
        "mean": round(_safe(mmm.get("mean")), 4),   # needed for conviction label
        "std_dev": round(std_dev, 4),                # needed for conviction label
        "std_dev_pct": std_dev_pct,
        "max_spike_pct": max_spike_pct,
        "max_drop_pct": max_drop_pct,
        "high_1m": high_1m,
        "low_1m": low_1m,
        "band_2s_low": band_2s_low,
        "band_2s_high": band_2s_high,
        "streak": streak,
        "streak_direction": streak_dir,
        "rsi": rsi,
        "macd_signal": mac_sig,
        "momentum_signal": mom_signal,
        "season_rank": season_rank,
        "corp_event": corp_note or None
    }



def _upcoming_corp_event(symbol: str, user_id: int) -> str:
    db = SessionLocal()
    try:
        cutoff = (date.today() + timedelta(days=CORP_EVENT_LOOKAHEAD_DAYS)).isoformat()
        row = db.execute(
            text("""
                SELECT action_type, ex_date FROM corporate_actions
                WHERE user_id = :uid AND symbol = :sym
                  AND ex_date >= :today AND ex_date <= :cutoff
                ORDER BY ex_date ASC LIMIT 1
            """),
            {"uid": user_id, "sym": symbol.upper(), "today": date.today().isoformat(), "cutoff": cutoff},
        ).first()
        if row:
            return f"{row.action_type} upcoming (ex {str(row.ex_date)[:10]})"
        return ""
    except Exception:
        return ""
    finally:
        db.close()



# ─────────────────────────────────────────────────────────────────────────────
# PHASE 3 — Build the display table (targets, F&O contract, stop-loss)
# ─────────────────────────────────────────────────────────────────────────────

def _get_conviction_label(ltp: float, mean: float, std_dev: float) -> tuple[str, str]:
    """
    Compares current price against the 90-day mean ± std-dev bands.

    Returns (label, emoji) where label is one of:
      "🔥 DEEP OVERSOLD (>2σ below mean)"  → highest conviction SELL PE
      "✅ OVERSOLD (1–2σ below mean)"      → good SELL PE setup
      "⚖️ NEAR MEAN (±1σ)"               → neutral, ok to sell
      "⚠️ ABOVE MEAN (>1σ)"              → stock is elevated, caution on SELL PE
    """
    if mean <= 0 or std_dev <= 0 or ltp <= 0:
        return "—", "❓"

    deviation = (ltp - mean) / std_dev  # negative = below mean

    if deviation <= -2.0:
        return "DEEP OVERSOLD (>2σ)", "🔥"
    elif deviation <= -1.0:
        return "OVERSOLD (1–2σ)", "✅"
    elif deviation <= 1.0:
        return "NEAR MEAN (±1σ)", "⚖️"
    else:
        return "ABOVE MEAN (>1σ)", "⚠️"


def _build_row(edge: dict, user_coverage: Optional[dict] = None) -> dict:
    symbol = edge["symbol"]
    ltp = edge["ltp"]

    if edge.get("flagged"):
        return {
            "symbol": symbol,
            "status": "DATA_ERROR",
            "ltp": ltp,
            "message": edge["flag_reason"],
        }

    direction = edge["direction"]
    if direction == "BULLISH":
        target_price = round(ltp * (1 + TARGET_PCT / 100), 2)
        stop_loss = round(ltp * 0.985, 4)
    else:
        target_price = round(ltp * (1 - TARGET_PCT / 100), 2)
        stop_loss = round(ltp * 1.015, 4)

    # Conviction check: is price deep below 90d mean? (Fix B)
    mean_val = _safe(edge.get("mean", 0))
    std_val = _safe(edge.get("std_dev", 0))
    conviction_label, conviction_emoji = _get_conviction_label(ltp, mean_val, std_val)

    # Risk level flows from scoring weights/lookbacks set by the user in the UI
    risk_level = edge.get("risk_level", "moderate")

    # We only SELL options (SELL PE for BULLISH, SELL CE for BEARISH)
    signal_type = "SELL_PE" if direction == "BULLISH" else "SELL_CE"
    fno = {}
    try:
        fno_info = get_smart_option_info(symbol, ltp, signal_type, risk_level=risk_level)
        if (
            fno_info
            and fno_info.get("strike", 0) > 0
            and fno_info.get("lot_size", 0) > 0
            and fno_info.get("expiry") not in ("-", "--", "", None)
        ):
            fno = fno_info
            fno["instrument_type"] = "PE" if direction == "BULLISH" else "CE"
    except Exception as e:
        logger.error(f"[Intraday5pct] F&O lookup failed for {symbol}: {e}")

    suggested_instrument = "F&O" if fno else "Equity"

    row = {
        "symbol": symbol,
        "status": "OK",
        "current_ltp": ltp,
        "direction": direction,
        "target_price_5pct": target_price,
        "confidence_score": edge["confidence_pct"],
        "why": edge["why"],
        "suggested_instrument": suggested_instrument,
        "stop_loss": stop_loss,
        "rsi": round(edge["rsi"], 1),
        "streak": f"{edge['streak']}d {edge['streak_direction']}" if edge["streak"] else "—",
        "corp_event": edge.get("corp_event"),
        # Fix B: 2σ conviction label
        "conviction": f"{conviction_emoji} {conviction_label}",
        "risk_level": risk_level,
    }

    if fno:
        premium = fno.get("premium", 0.0)
        lot_size = fno.get("lot_size", 0)
        dte = fno.get("dte_days", 1)
        iv_pct = fno.get("iv", 0.0)
        opt_type = fno.get("instrument_type", "PE")

        # Target: Collect 50% of the premium and buy-to-close
        opt_target = round(premium * 0.5, 4)
        # Stop Loss: If premium rises 30%, buy-to-close to avoid huge losses
        opt_sl = round(premium * 1.3, 4)

        # Calculate full trade metrics
        from backend.services.analysis_service import compute_option_trade_metrics
        trade_metrics = compute_option_trade_metrics(
            spot=ltp, strike=fno.get("strike", 0), premium=premium,
            lot_size=lot_size, dte_days=dte, iv_pct=iv_pct, option_type=opt_type
        )

        total_income = trade_metrics.get("total_income", round(premium * lot_size, 2)) if lot_size > 0 else 0
        breakeven = trade_metrics.get("breakeven", 0)
        pop = trade_metrics.get("prob_of_profit", 0)

        # Coverage verification for SELL CE
        is_covered = True
        coverage_status = "—"
        coverage_badge = "—"
        coverage_warning = ""
        eq_qty = 0.0
        fut_qty = 0.0

        if opt_type == "CE":
            if user_coverage is not None:
                cov = user_coverage.get(symbol.strip().upper(), {})
                eq_qty = float(cov.get("equity_qty", 0.0))
                fut_qty = float(cov.get("futures_qty", 0.0))

                if fut_qty > 0:
                    is_covered = True
                    coverage_status = "COVERED_FUTURES"
                    coverage_badge = f"🛡️ Covered (Long Fut: {fut_qty:g} lot)"
                    fno_contract_label = (
                        f"🛡️ COVERED (Long Fut): SELL CE {fno['strike']:.0f} "
                        f"(Exp {fno['expiry']}) @ ≈₹{premium:.4f} (COLLECT CREDIT)"
                    )
                elif eq_qty >= lot_size and lot_size > 0:
                    is_covered = True
                    coverage_status = "COVERED_EQUITY"
                    coverage_badge = f"🛡️ Covered ({int(eq_qty)} shs)"
                    fno_contract_label = (
                        f"🛡️ COVERED (Stock): SELL CE {fno['strike']:.0f} "
                        f"(Exp {fno['expiry']}) @ ≈₹{premium:.4f} (COLLECT CREDIT)"
                    )
                elif eq_qty > 0:
                    is_covered = False
                    coverage_status = "PARTIAL_COVER"
                    coverage_badge = f"⚠️ Partial Cover ({int(eq_qty)}/{lot_size} shs)"
                    coverage_warning = (
                        f"⚠️ Partial Coverage Warning: You hold {int(eq_qty)} shares of {symbol}, "
                        f"but the F&O contract lot size is {lot_size}. The remaining {lot_size - int(eq_qty)} "
                        f"shares are UNCOVERED. Selling this CE carries naked call risk on the shortfall!"
                    )
                    fno_contract_label = (
                        f"⚠️ PARTIAL ({int(eq_qty)}/{lot_size} shs): SELL CE {fno['strike']:.0f} "
                        f"(Exp {fno['expiry']}) @ ≈₹{premium:.4f} (COLLECT CREDIT)"
                    )
                else:
                    is_covered = False
                    coverage_status = "NAKED"
                    coverage_badge = "⚠️ Naked CE (No Stock/Fut)"
                    coverage_warning = (
                        f"⚠️ NAKED CALL WARNING: You do NOT own {symbol} stock or a long future in your portfolio! "
                        f"Selling CE without holding the underlying stock or future carries UNLIMITED RISK and "
                        f"requires high margin. Only execute if you deliberately want an uncovered short call."
                    )
                    fno_contract_label = (
                        f"⚠️ NAKED CE (No Stock/Fut): SELL CE {fno['strike']:.0f} "
                        f"(Exp {fno['expiry']}) @ ≈₹{premium:.4f} (COLLECT CREDIT)"
                    )
            else:
                fno_contract_label = (
                    f"SELL CE {fno['strike']:.0f} "
                    f"(Exp {fno['expiry']}) @ ≈₹{premium:.4f} (COLLECT CREDIT)"
                )
        else:
            fno_contract_label = (
                f"SELL PE {fno['strike']:.0f} "
                f"(Exp {fno['expiry']}) @ ≈₹{premium:.4f} (COLLECT CREDIT)"
            )
            is_covered = True
            coverage_status = "CASH_SECURED"
            coverage_badge = "Cash-Secured Put"

        row.update({
            "fno_contract_label": fno_contract_label,
            "is_covered": is_covered,
            "coverage_status": coverage_status,
            "coverage_badge": coverage_badge,
            "coverage_warning": coverage_warning,
            "held_equity_qty": eq_qty,
            "held_futures_qty": fut_qty,
            "fno_take_profit_range": (
                f"Buy-to-Close Target: ₹0.00 – ₹{opt_target:.4f} "
                f"(Book profit when premium halves)"
            ),
            "fno_stop_loss_range": (
                f"Buy-to-Close SL: ₹{opt_sl:.4f} "
                f"(Cut loss if premium doubles)"
            ),
            "total_income": total_income,
            "breakeven": breakeven,
            "pop_pct": pop,
            "lot_size": lot_size,
            "expiry": fno.get("expiry", "-"),
            "fno_strike": fno.get("strike", 0),
            "fno_premium": premium,
            "fno_instrument_type": opt_type,
        })
    else:
        row.update({
            "fno_contract_label": "—",
            "is_covered": True,
            "coverage_status": "—",
            "coverage_badge": "—",
            "coverage_warning": "",
            "held_equity_qty": 0.0,
            "held_futures_qty": 0.0,
            "fno_take_profit_range": "—",
            "fno_stop_loss_range": "—",
            "total_income": 0,
            "breakeven": 0,
            "pop_pct": 0,
            "lot_size": 0,
            "expiry": "—",
            "fno_strike": 0,
            "fno_premium": 0,
        })

    return row




# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────

def get_5pct_raw_pool(user_id: int, custom_symbols: Optional[list[str]] = None, lookbacks: dict = None) -> dict:
    """
    Phase 1 & 2: Get unweighted raw factors for the screening pool.
    """
    pool = build_screening_pool(user_id, custom_symbols)
    raw_edges = []
    flagged = []
    skipped = 0
    lookbacks = lookbacks or {}

    # Batch fetch live prices and warm scrip codes upfront for all pool symbols
    current_prices = fetch_current_prices(pool) if pool else {}
    if pool:
        _batch_warm_scrip_codes(pool)

    def _analyze_sym(sym: str):
        try:
            live_p = current_prices.get(sym, 0.0)
            return _fetch_raw_factors_for_symbol(sym, user_id, lookbacks, live_price=live_p)
        except Exception as e:
            logger.error(f"[Intraday5pct] analyze error for {sym}: {e}", exc_info=True)
            return None

    with ThreadPoolExecutor(max_workers=10) as executor:
        analyzed_edges = list(executor.map(_analyze_sym, pool))

    for edge in analyzed_edges:
        if edge is None:
            skipped += 1
            continue
        if edge.get("flagged"):
            flagged.append(_build_row(edge))
            continue

        raw_edges.append(edge)

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "raw_edges": raw_edges,
        "flagged": flagged,
        "skipped_count": skipped,
        "pool_size": len(pool),
    }

def score_dashboard_pool(raw_edges: list[dict], weights: dict, lookbacks: dict = None, user_coverage: dict = None) -> list[dict]:
    """
    Phase 2B & 3: Score raw factors using the given weights and build the UI rows.
    """
    rows = []
    
    if user_coverage is None:
        uid = 0
        for e in raw_edges:
            if e.get("user_id"):
                uid = int(e["user_id"])
                break
        if uid > 0:
            user_coverage = get_user_coverage_map(uid)

    total_w = sum(weights.values()) if weights else 0
    if total_w == 0:
        w_mom = w_rng = w_trd = w_sea = 0.25
    else:
        w_mom = weights.get("momentum", 25) / total_w
        w_rng = weights.get("range", 25) / total_w
        w_trd = weights.get("trend", 25) / total_w
        w_sea = weights.get("seasonality", 25) / total_w
        
    lookbacks = lookbacks or {}
    dynamic_streak_target = lookbacks.get("trend", STREAK_TREND_DAYS)

    # Fix A: map UI risk profile string to sigma level
    risk_level = lookbacks.get("risk_level", "moderate")

    # Fix C: read min_profit threshold (default ₹10,000)
    min_profit = float(lookbacks.get("min_profit", 10000))

    for edge in raw_edges:
        if edge.get("flagged"):
            continue

        ltp = edge["ltp"]

        # 1. Momentum Score (-1 to 1)
        rsi = edge["rsi"]
        if rsi <= 30: mom_score = 1.0
        elif rsi >= 70: mom_score = -1.0
        else:
            mom_score = 1.0 - 0.05 * (rsi - 30.0)

        mac_sig = edge.get("macd_signal", "")
        if "BULLISH" in mac_sig and mom_score > 0: mom_score = min(1.0, mom_score + 0.2)
        if "BEARISH" in mac_sig and mom_score < 0: mom_score = max(-1.0, mom_score - 0.2)

        # 2. Range Score (-1 to 1)
        band_low = edge["band_2s_low"]
        band_high = edge["band_2s_high"]
        range_score = 0.0
        if band_low > 0 and band_high > band_low:
            pos = (ltp - band_low) / (band_high - band_low)
            range_score = max(-1.0, min(1.0, 1.0 - 2.0 * pos))

        # 3. Trend Score (-1 to 1)
        streak = edge["streak"]
        streak_dir = edge["streak_direction"]
        trend_score = 0.0
        if streak >= dynamic_streak_target:
            magnitude = min(1.0, streak * 0.2)
            if streak_dir == "DOWN": trend_score = magnitude
            elif streak_dir == "UP": trend_score = -magnitude

        # 4. Seasonality Score (-1 to 1)
        season_rank = edge["season_rank"]
        sea_score = 0.0
        if season_rank == "best": sea_score = 1.0
        elif season_rank == "worst": sea_score = -1.0

        # Weighted Composite
        composite = (w_mom * mom_score) + (w_rng * range_score) + (w_trd * trend_score) + (w_sea * sea_score)

        direction = "BULLISH" if composite > 0 else "BEARISH"
        confidence_pct = abs(composite) * 100.0

        if confidence_pct < 1.0:  # avoid purely neutral
            continue

        reasons = []
        if w_mom > 0: reasons.append(f"Momentum {mom_score:+.2f}")
        if w_rng > 0: reasons.append(f"Range {range_score:+.2f}")
        if w_trd > 0: reasons.append(f"Trend {trend_score:+.2f}")
        if w_sea > 0: reasons.append(f"Seasonality {sea_score:+.2f}")

        why = f"Score breakdown: {', '.join(reasons)}"
        if edge.get("corp_event"):
            why += f" | Catalyst: {edge['corp_event']}"

        scored_edge = dict(edge)
        scored_edge["direction"] = direction
        scored_edge["confidence_pct"] = round(confidence_pct, 1)
        scored_edge["why"] = why
        scored_edge["risk_level"] = risk_level   # Fix A: stamp risk level

        built_row = _build_row(scored_edge, user_coverage=user_coverage)

        # Fix C: enforce min_profit — only include rows where income meets the threshold
        row_income = built_row.get("total_income", 0) or 0
        if built_row.get("suggested_instrument") == "F&O" and row_income < min_profit:
            # Still include but flag it so UI can warn the user
            built_row["below_min_profit"] = True
            built_row["min_profit_required"] = min_profit
        else:
            built_row["below_min_profit"] = False

        rows.append(built_row)

    rows.sort(key=lambda r: r.get("confidence_score", 0), reverse=True)
    return rows



import asyncio
from concurrent.futures import ThreadPoolExecutor

async def stream_5pct_pool(user_id: int, custom_symbols: Optional[list[str]] = None, weights: dict = None, lookbacks: dict = None):
    pool = build_screening_pool(user_id, custom_symbols)
    lookbacks = lookbacks or {}
    weights = weights or {}
    
    import json
    
    yield json.dumps({
        "type": "init",
        "pool_size": len(pool),
        "generated_at": datetime.now().isoformat(timespec="seconds")
    }) + "\n"

    # Pre-fetch live prices in batch for all pool symbols, warm scrip codes, and fetch user coverage map
    loop = asyncio.get_running_loop()
    current_prices = await loop.run_in_executor(None, fetch_current_prices, pool) if pool else {}
    user_coverage = await loop.run_in_executor(None, get_user_coverage_map, user_id)
    if pool:
        await loop.run_in_executor(None, _batch_warm_scrip_codes, pool)

    def process_sym(sym):
        try:
            live_price = current_prices.get(sym, 0.0)
            edge = _fetch_raw_factors_for_symbol(sym, user_id, lookbacks, live_price=live_price)
            if not edge:
                return {"type": "skipped", "symbol": sym}
            
            if edge.get("flagged"):
                return {"type": "flagged", "edge": _build_row(edge, user_coverage=user_coverage)}
                
            # Score it
            scored = score_dashboard_pool([edge], weights, lookbacks, user_coverage=user_coverage)
            if scored:
                return {"type": "edge", "edge": scored[0]}
            else:
                return {"type": "skipped", "symbol": sym}
        except Exception as e:
            logger.error(f"[Intraday5pct] stream analyze error for {sym}: {e}", exc_info=True)
            return {"type": "skipped", "symbol": sym}

    with ThreadPoolExecutor(max_workers=15) as executor:
        tasks = [loop.run_in_executor(executor, process_sym, sym) for sym in pool]
        
        for coro in asyncio.as_completed(tasks):
            result = await coro
            yield json.dumps(result, default=str) + "\n"

import pandas as pd
import pandas_ta_classic as ta

def get_historical_feature_table(symbol: str, days_back: int = 30) -> list:
    """
    Fetches historical OHLC for the symbol, computes rolling features,
    and returns the tail `days_back` rows as a list of dicts.
    """
    scrip_code = _scrip_code_for(symbol)
    if not scrip_code:
        return []
        
    from backend.services.price_service import _get_client
    client = _get_client()
    if not client:
        return []
        
    start_date = (date.today() - timedelta(days=365)).strftime("%Y-%m-%d")
    end_date = date.today().strftime("%Y-%m-%d")
    
    try:
        df = client.historical_data("N", "C", scrip_code, "1d", start_date, end_date)
        # Fallback to BSE if NSE fails or returns empty
        if df is None or getattr(df, "empty", True) or "Datetime" not in df.columns:
            df = client.historical_data("B", "C", scrip_code, "1d", start_date, end_date)
    except Exception as e:
        logger.error(f"[Intraday5pct] historical_data error for {symbol}: {e}")
        return []
        
    if df is None or getattr(df, "empty", True) or "Datetime" not in df.columns:
        return []
        
    df["Datetime"] = pd.to_datetime(df["Datetime"])
    df = df.sort_values("Datetime").reset_index(drop=True)
    
    if len(df) < 20:
        return []
        
    # Calculate indicators
    df["rsi"] = ta.rsi(df["Close"], length=14)
    macd = ta.macd(df["Close"], fast=12, slow=26, signal=9)
    if macd is not None and not macd.empty:
        df["macd"] = macd.iloc[:, 0]
        df["macd_signal_line"] = macd.iloc[:, 2]
    else:
        df["macd"] = 0
        df["macd_signal_line"] = 0
        
    df["mean"] = df["Close"].rolling(window=90, min_periods=10).mean()
    df["std_dev"] = df["Close"].rolling(window=90, min_periods=10).std()
    df["volatility_pct"] = (df["std_dev"] / df["Close"]) * 100
    
    # Consecutive trend
    df["diff"] = df["Close"].diff()
    streaks = []
    dirs = []
    streak = 0
    streak_dir = "FLAT"
    
    for diff in df["diff"]:
        if pd.isna(diff):
            streaks.append(0)
            dirs.append("FLAT")
            continue
            
        if diff > 0:
            if streak_dir == "UP":
                streak += 1
            else:
                streak = 1
                streak_dir = "UP"
        elif diff < 0:
            if streak_dir == "DOWN":
                streak += 1
            else:
                streak = 1
                streak_dir = "DOWN"
        else:
            streak = 0
            streak_dir = "FLAT"
            
        streaks.append(streak)
        dirs.append(streak_dir)
        
    df["trend_streak"] = streaks
    df["trend_direction"] = dirs
    
    # Seasonality
    seasonal = get_seasonal_pattern(scrip_code)
    best_month = seasonal.get("best_month", "")
    worst_month = seasonal.get("worst_month", "")
    
    def get_season_rank(dt):
        m = dt.strftime("%b")
        if m == best_month: return "best"
        if m == worst_month: return "worst"
        return "neutral"
        
    df["seasonal_rank"] = df["Datetime"].apply(get_season_rank)
    df["Date"] = df["Datetime"].dt.strftime("%Y-%m-%d")
    
    df_tail = df.tail(days_back).copy()
    df_tail = df_tail.fillna(0)
    
    cols = ["Date", "Open", "High", "Low", "Close", "Volume", 
            "rsi", "macd", "macd_signal_line", 
            "mean", "std_dev", "volatility_pct", 
            "trend_streak", "trend_direction", "seasonal_rank"]
            
    # Filter available columns
    avail_cols = [c for c in cols if c in df_tail.columns]
    
    records = df_tail[avail_cols].to_dict(orient="records")
    for r in records:
        r["macd_signal"] = "BULLISH" if r.get("macd", 0) > r.get("macd_signal_line", 0) else "BEARISH"
        
    return records


# ─────────────────────────────────────────────────────────────────────────────
# UNIFIED ANALYSIS & HISTORICAL REPLAY API
# ─────────────────────────────────────────────────────────────────────────────

def get_5pct_analysis(user_id: int, custom_symbols: Optional[list[str]] = None, weights: dict = None, lookbacks: dict = None) -> list[dict]:
    """
    Unified analysis pipeline for 5% Daily Intraday strategy.
    Fetches raw pool features, scores the edges, and returns sorted recommendation rows.
    """
    lookbacks = lookbacks or {}
    weights = weights or {}
    pool_data = get_5pct_raw_pool(user_id, custom_symbols=custom_symbols, lookbacks=lookbacks)
    raw_edges = pool_data.get("raw_edges", [])
    if not raw_edges:
        return []
    user_coverage = get_user_coverage_map(user_id)
    scored = score_dashboard_pool(raw_edges, weights, lookbacks, user_coverage=user_coverage)
    return scored


def calculate_historical_5pct_confidence(symbol: str, target_date: str) -> Optional[float]:
    """
    Calculates what the 5% Intraday confidence would have been on target_date
    by replaying technical factors (RSI, streak, range, seasonality) on historical data.
    """
    scrip_code = _scrip_code_for(symbol)
    if not scrip_code:
        return None
    db = SessionLocal()
    try:
        # Fetch historical candles up to target_date
        rows = db.execute(text("""
            SELECT trade_date, open_price, high_price, low_price, close_price, volume
            FROM historical_prices
            WHERE scrip_code = :code AND trade_date <= :tdate
            ORDER BY trade_date ASC
        """), {"code": scrip_code, "tdate": target_date}).fetchall()
        if len(rows) < 15:
            return None
        import pandas as pd
        import pandas_ta_classic as ta
        df = pd.DataFrame([{
            "trade_date": r[0],
            "open": float(r[1] or 0),
            "high": float(r[2] or 0),
            "low": float(r[3] or 0),
            "close": float(r[4] or 0),
            "volume": float(r[5] or 0)
        } for r in rows])
        # Compute RSI
        rsi_series = ta.rsi(df["close"], length=14)
        rsi_val = float(rsi_series.iloc[-1]) if rsi_series is not None and not rsi_series.empty else 50.0
        mom_score = 0.0
        if rsi_val > 55:
            mom_score = min(1.0, (rsi_val - 50.0) / 30.0)
        elif rsi_val < 45:
            mom_score = max(-1.0, (rsi_val - 50.0) / 30.0)

        # Range score (20-day mean & std)
        tail_20 = df["close"].tail(20)
        mean_20 = float(tail_20.mean()) if len(tail_20) > 0 else float(df["close"].iloc[-1])
        std_20 = float(tail_20.std()) if len(tail_20) > 1 else 1.0
        latest_close = float(df["close"].iloc[-1])
        z_score = (latest_close - mean_20) / std_20 if std_20 > 0 else 0.0
        range_score = max(-1.0, min(1.0, z_score / 2.0))

        # Composite score
        composite = 0.5 * mom_score + 0.5 * range_score
        conf_pct = round(abs(composite) * 100.0, 1)
        return max(10.0, min(95.0, conf_pct))
    except Exception as e:
        logger.debug(f"calculate_historical_5pct_confidence error for {symbol} on {target_date}: {e}")
        return None
    finally:
        db.close()
