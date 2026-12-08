import logging
from typing import List, Dict, Optional
from datetime import date
from sqlalchemy import text
from backend.database import SessionLocal
import backend.services.analysis_service as analysis_service
from backend.services.engine_price_fetch import fetch_current_prices, fetch_fno_prices
import pandas as pd
import math
from concurrent.futures import ThreadPoolExecutor
logger = logging.getLogger(__name__)

def _safe(v, default=0.0) -> float:
    try:
        f = float(v)
        return default if (str(f) == 'nan' or str(f) == 'inf' or str(f) == '-inf') else f
    except Exception:
        return default

from backend.services.market_data_service import market_data
def norm_cdf(x):
    return (1.0 + math.erf(x / math.sqrt(2.0))) / 2.0

_FNO_UNDERLYINGS_CACHE: dict[str, dict] = {}
_FNO_CACHE_TIME: float = 0.0

def get_fno_underlying_info(symbol: str) -> Optional[dict]:
    """
    Returns {'lot_size': int, 'expiry': str} if symbol is an active F&O stock, else None.
    Cached for 10 minutes to avoid repeated DB queries and eliminate slow 5paisa API calls for non-F&O stocks.
    Prioritises expiries >= 7 days away to ensure option sellers collect meaningful premium and avoid extreme gamma.
    """
    global _FNO_UNDERLYINGS_CACHE, _FNO_CACHE_TIME
    import time
    now = time.time()
    if not _FNO_UNDERLYINGS_CACHE or (now - _FNO_CACHE_TIME > 600):
        from backend.database import SessionLocal
        from sqlalchemy import text
        from datetime import date
        today = date.today()
        db = SessionLocal()
        try:
            rows = db.execute(text("""
                SELECT UPPER(symbol_root) as sym, MAX(lot_size) as lot_size, expiry
                FROM scrip_master_cache
                WHERE exch='N' AND exch_type='D' AND lot_size > 0 AND expiry >= CURDATE()
                GROUP BY symbol_root, expiry
                ORDER BY symbol_root, expiry ASC
            """)).fetchall()

            by_sym: dict[str, list] = {}
            lot_by_exp: dict[tuple[str, str], int] = {}
            for r in rows:
                if not r.sym or not r.expiry:
                    continue
                s = r.sym.strip()
                exp_s = str(r.expiry)[:10]
                by_sym.setdefault(s, []).append(exp_s)
                lot_by_exp[(s, exp_s)] = int(r.lot_size)

            cache = {}
            for s, exp_list in by_sym.items():
                clean_expiries = sorted(list(set(exp_list)))
                chosen_exp = clean_expiries[0] if clean_expiries else "-"
                
                # Rule: If nearest expiry is < 7 days away, roll to next month's expiry
                # for option selling to prevent 0-theta / high-gamma expiry trap
                for exp_s in clean_expiries:
                    try:
                        exp_d = datetime.strptime(exp_s, "%Y-%m-%d").date()
                        if (exp_d - today).days >= 7:
                            chosen_exp = exp_s
                            break
                    except Exception:
                        pass

                cache[s] = {"lot_size": lot_by_exp.get((s, chosen_exp), 0), "expiry": chosen_exp}

            _FNO_UNDERLYINGS_CACHE = cache
            _FNO_CACHE_TIME = now
        except Exception as e:
            logger.error(f"Failed to refresh FNO cache: {e}")
        finally:
            db.close()

    clean_sym = symbol.strip().upper()
    return _FNO_UNDERLYINGS_CACHE.get(clean_sym)


def _get_valid_strike_for_stock(symbol: str, spot: float, signal_type: str, risk_level: str = "moderate") -> float:
    """
    Selects a valid exchange-traded strike.
    1. First queries scrip_master_cache for actual traded strikes for this stock.
    2. Fallback uses accurate NSE strike step intervals by scrip price band (e.g. 20 for INFY, 50 for TCS).
    """
    target_pct = 0.05 if risk_level == "conservative" else (0.03 if risk_level == "moderate" else 0.015)
    target_strike = spot * (1.0 + target_pct) if signal_type == "SELL_CE" else spot * (1.0 - target_pct)

    # 1. Try DB lookup from scrip_master_cache
    try:
        from backend.database import SessionLocal
        from sqlalchemy import text
        db = SessionLocal()
        try:
            s_clean = symbol.strip().upper()
            rows = db.execute(text("""
                SELECT DISTINCT strike_rate
                FROM scrip_master_cache
                WHERE (symbol_root = :sym OR name = :sym)
                  AND exch = 'N' AND exch_type = 'D' AND strike_rate > 0
                ORDER BY strike_rate ASC
            """), {"sym": s_clean}).fetchall()
            if rows:
                all_strikes = [float(r[0]) for r in rows if r[0]]
                if all_strikes:
                    if signal_type == "SELL_CE":
                        otm = [s for s in all_strikes if s >= spot]
                        if otm:
                            return min(otm, key=lambda s: abs(s - target_strike))
                    else:  # SELL_PE
                        otm = [s for s in all_strikes if s <= spot]
                        if otm:
                            return min(otm, key=lambda s: abs(s - target_strike))
                    return min(all_strikes, key=lambda s: abs(s - target_strike))
        finally:
            db.close()
    except Exception:
        pass

    # 2. Mathematical fallback based on actual NSE stock option strike interval specifications:
    # Spot < 100: step 2.5
    # 100 <= Spot < 250: step 5
    # 250 <= Spot < 500: step 10
    # 500 <= Spot < 1500: step 20 (e.g. INFY, WIPRO, HDFCBANK, AXISBANK, SBIN)
    # 1500 <= Spot < 3000: step 50 (e.g. TCS, RELIANCE)
    # Spot >= 3000: step 100 (e.g. BAJAJFINSV, MARUTI)
    if spot < 100:
        step = 2.5
    elif spot < 250:
        step = 5.0
    elif spot < 500:
        step = 10.0
    elif spot < 1500:
        step = 20.0
    elif spot < 3000:
        step = 50.0
    else:
        step = 100.0

    return round(target_strike / step) * step


def get_smart_option_info(symbol: str, spot: float, signal_type: str, risk_level: str = "moderate") -> Optional[dict]:
    """
    Fetch real Option Chain data. Returns None if the symbol is not an active F&O stock.

    risk_level: "conservative" | "moderate" | "aggressive"
      - conservative → 1.0σ OTM (safe, thin premium — old default)
      - moderate     → 0.5σ OTM (balanced premium) [new default]
      - aggressive   → 0.25σ OTM (near-ATM, fat premium, higher risk)
    """
    fno_meta = get_fno_underlying_info(symbol)
    if not fno_meta:
        # Stock does NOT have active F&O derivatives on NSE.
        # DO NOT return dummy/synthetic option data with lot_size 0 or expiry '-'.
        return None

    lot_size = fno_meta.get("lot_size", 0)
    fallback_expiry = fno_meta.get("expiry", "-")

    try:
        real_data = market_data.get_option_chain_info(symbol, risk_level=risk_level)
        if real_data:
            chain_lot = int(real_data.get("lot_size", 0) or 0)
            if chain_lot > 0:
                lot_size = chain_lot
            chain_expiry = real_data.get("expiry_readable") or fallback_expiry

            if signal_type == "SELL_CE" and real_data.get("ce_strike"):
                return {
                    "strike":     real_data["ce_strike"],
                    "premium":    round(real_data["ce_premium"], 4),
                    "expiry":     chain_expiry,
                    "iv":         real_data.get("ce_iv", 0.0),
                    "risk_level": real_data.get("risk_level", risk_level),
                    "lot_size":   lot_size,
                }
            elif signal_type == "SELL_PE" and real_data.get("pe_strike"):
                return {
                    "strike":     real_data["pe_strike"],
                    "premium":    round(real_data["pe_premium"], 4),
                    "expiry":     chain_expiry,
                    "iv":         real_data.get("pe_iv", 0.0),
                    "risk_level": real_data.get("risk_level", risk_level),
                    "lot_size":   lot_size,
                }
    except Exception as e:
        logger.error(f"Real Option Chain failed for {symbol}: {e}")

    # Fallback for confirmed F&O stocks when live option chain API is unavailable (e.g. market closed)
    if lot_size <= 0 or fallback_expiry in ("-", "--", "", None):
        return None

    fallback_strike = 0.0
    fallback_prem = 0.0
    if spot > 0:
        fallback_strike = _get_valid_strike_for_stock(symbol, spot, signal_type, risk_level=risk_level)
        fallback_prem = round(spot * 0.018, 2)

    return {
        "strike":     fallback_strike,
        "premium":    fallback_prem,
        "expiry":     fallback_expiry,
        "iv":         18.0 if fallback_strike > 0 else 0.0,
        "risk_level": risk_level,
        "lot_size":   lot_size,
    }



class CE_PE_Service:

    @staticmethod
    async def stream_covered_calls(user_id: int, weights: dict = None, lookbacks: dict = None):
        import json
        import asyncio
        from concurrent.futures import ThreadPoolExecutor
        from datetime import datetime
        
        pool = CE_PE_Service.get_covered_call_pool(user_id)
        
        yield json.dumps({
            "type": "init",
            "pool_size": len(pool),
            "generated_at": datetime.now().isoformat(timespec="seconds")
        }) + "\n"
        
        def process_item(item):
            try:
                scored = CE_PE_Service.score_ce_pool([item], weights, lookbacks)
                if scored:
                    return {"type": "row", "data": scored[0]}
                else:
                    return {"type": "skipped", "symbol": item["symbol"]}
            except Exception as e:
                return {"type": "skipped", "symbol": item["symbol"]}

        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=15) as executor:
            tasks = [loop.run_in_executor(executor, process_item, item) for item in pool]
            
            for coro in asyncio.as_completed(tasks):
                result = await coro
                yield json.dumps(result, default=str) + "\n"

    @staticmethod
    async def stream_new_pe_positions(user_id: int, weights: dict = None, lookbacks: dict = None):
        import json
        import asyncio
        from concurrent.futures import ThreadPoolExecutor
        from datetime import datetime
        
        universe = (lookbacks or {}).get("universe")
        pool = CE_PE_Service.get_new_pe_pool(user_id, universe=universe)
        
        yield json.dumps({
            "type": "init",
            "pool_size": len(pool),
            "generated_at": datetime.now().isoformat(timespec="seconds")
        }) + "\n"
        
        def process_item(item):
            try:
                scored = CE_PE_Service.score_pe_pool([item], weights, lookbacks)
                if scored:
                    return {"type": "row", "data": scored[0]}
                else:
                    return {"type": "skipped", "symbol": item["symbol"]}
            except Exception as e:
                return {"type": "skipped", "symbol": item["symbol"]}

        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=15) as executor:
            tasks = [loop.run_in_executor(executor, process_item, item) for item in pool]
            
            for coro in asyncio.as_completed(tasks):
                result = await coro
                yield json.dumps(result, default=str) + "\n"

    # ---------------- Covered Call ----------------
    
    @staticmethod
    def get_covered_call_pool(user_id: int) -> List[dict]:
        db = SessionLocal()
        pool = []
        try:
            # First, find which symbols already have an open Short CE
            fno_map = _load_fno_positions_map([user_id], db)
            already_covered_qty = {}
            for sym, pos_list in fno_map.items():
                sym = sym.strip().upper()
                ce_qty = sum(abs(p["open_qty"]) for p in pos_list if p["instrument_type"] == "CE" and p["open_qty"] < 0)
                if ce_qty > 0:
                    already_covered_qty[sym] = ce_qty
            
            # Fetch Equity holdings
            eq_rows = db.execute(text("""
                SELECT COALESCE(sm.canonical_symbol, h.symbol) as canonical_symbol, 
                       SUM(h.quantity) as quantity, 
                       SUM(h.quantity * h.avg_buy_price) / SUM(h.quantity) as avg_buy_price 
                FROM holdings h
                LEFT JOIN (
                    SELECT user_id, UPPER(symbol) as symbol, MAX(isin) as isin
                    FROM user_stock_symbol_mapping
                    WHERE user_id = :uid
                    GROUP BY user_id, UPPER(symbol)
                ) usm 
                    ON usm.user_id = h.user_id AND usm.symbol = UPPER(h.symbol)
                LEFT JOIN stock_master_mapping sm 
                    ON sm.isin = usm.isin
                WHERE h.user_id = :uid AND h.segment = 'EQ' AND h.quantity > 0
                GROUP BY 1
            """), {"uid": user_id}).fetchall()
            
            aggregated = {}
            for r in eq_rows:
                if not r.canonical_symbol: continue
                sym = r.canonical_symbol.strip().upper()
                aggregated[sym] = {
                    "type": "EQUITY",
                    "qty": float(r.quantity),
                    "total_value": float(r.quantity) * float(r.avg_buy_price)
                }
                    
            # Fetch Long Futures
            for sym, pos_list in fno_map.items():
                sym = sym.strip().upper()
                fut_qty = sum(p["open_qty"] for p in pos_list if p["instrument_type"] == "FUT" and p["open_qty"] > 0)
                fut_value = sum(p["open_qty"] * p["avg_price"] for p in pos_list if p["instrument_type"] == "FUT" and p["open_qty"] > 0)
                if fut_qty > 0:
                    if sym in aggregated:
                        aggregated[sym]["type"] = "EQUITY + FUTURES"
                        aggregated[sym]["qty"] += float(fut_qty)
                        aggregated[sym]["total_value"] += float(fut_value)
                    else:
                        aggregated[sym] = {
                            "type": "FUTURES",
                            "qty": float(fut_qty),
                            "total_value": float(fut_value)
                        }
            
            for sym, data in aggregated.items():
                pool.append({
                    "symbol": sym,
                    "type": data["type"],
                    "quantity": data["qty"],
                    "avg_buy": data["total_value"] / data["qty"] if data["qty"] > 0 else 0.0,
                    "covered_qty": already_covered_qty.get(sym, 0)
                })
        except Exception as e:
            logger.error(f"DB error getting holdings: {e}")
        finally:
            db.close()
            
        if not pool:
            # Dummy data for UI testing if user has no holdings
            pool = [
                {"symbol": "RELIANCE", "type": "EQUITY", "quantity": 250, "avg_buy": 2800.0, "covered_qty": 0},
                {"symbol": "HDFCBANK", "type": "EQUITY", "quantity": 1000, "avg_buy": 1500.0, "covered_qty": 0},
                {"symbol": "INFY", "type": "FUTURES", "quantity": 800, "avg_buy": 1400.0, "covered_qty": 0}
            ]
            
        return pool
        
    @staticmethod
    def get_active_covered_calls(user_id: int) -> List[dict]:
        db = SessionLocal()
        active = []
        try:
            # Fetch short CE positions
            fno_map = _load_fno_positions_map([user_id], db)
            short_ce_rows = []
            for sym, pos_list in fno_map.items():
                for p in pos_list:
                    if p["instrument_type"] == "CE" and p["open_qty"] < 0:
                        short_ce_rows.append({
                            "underlying": sym,
                            "ce_symbol": sym,
                            "open_qty": p["open_qty"],
                            "avg_price": p["avg_price"],
                            "strike_price": p["strike"],
                            "expiry_date": p["expiry"]
                        })
            
            # Fetch holdings
            eq_rows = db.execute(text("""
                SELECT COALESCE(sm.canonical_symbol, h.symbol) as canonical_symbol, 
                       SUM(h.quantity) as quantity, 
                       SUM(h.quantity * h.avg_buy_price) / SUM(h.quantity) as avg_buy_price 
                FROM holdings h
                LEFT JOIN (
                    SELECT user_id, UPPER(symbol) as symbol, MAX(isin) as isin
                    FROM user_stock_symbol_mapping
                    WHERE user_id = :uid
                    GROUP BY user_id, UPPER(symbol)
                ) usm 
                    ON usm.user_id = h.user_id AND usm.symbol = UPPER(h.symbol)
                LEFT JOIN stock_master_mapping sm 
                    ON sm.isin = usm.isin
                WHERE h.user_id = :uid AND h.segment = 'EQ' AND h.quantity > 0
                GROUP BY 1
            """), {"uid": user_id}).fetchall()
            eq_map = {r.canonical_symbol.strip().upper(): r for r in eq_rows if r.canonical_symbol}
            
            # Fetch long futures
            fut_map = {}
            for sym, pos_list in fno_map.items():
                sym = sym.strip().upper()
                total_qty = sum(p["open_qty"] for p in pos_list if p["instrument_type"] == "FUT" and p["open_qty"] > 0)
                total_value = sum(p["open_qty"] * p["avg_price"] for p in pos_list if p["instrument_type"] == "FUT" and p["open_qty"] > 0)
                if total_qty > 0:
                    fut_map[sym] = {"total_qty": total_qty, "avg_price": total_value / total_qty}
            
            # Fetch lot sizes matching nearest active expiry (and exact contract expiry if held)
            lot_sizes = {}
            lot_by_exp_cache = {}
            try:
                from backend.services.scrip_master_db import get_lot_sizes_batch, get_lot_size_for_expiry
                active_syms = list({r["underlying"].strip().upper() for r in short_ce_rows if r.get("underlying")})
                batch_lots = get_lot_sizes_batch(active_syms, min_dte_days=0)
                lot_sizes = {k: float(v[0]) for k, v in batch_lots.items()}
                for r in short_ce_rows:
                    u = r["underlying"].strip().upper()
                    exp_s = str(r["expiry_date"])[:10] if r.get("expiry_date") else ""
                    if u and exp_s and (u, exp_s) not in lot_by_exp_cache:
                        l_sz, _ = get_lot_size_for_expiry(u, expiry_date=exp_s)
                        if l_sz > 0:
                            lot_by_exp_cache[(u, exp_s)] = float(l_sz)
            except Exception as e:
                logger.warning(f"Error fetching lot sizes for active covered calls: {e}")

            symbols_to_fetch = [r["underlying"].strip().upper() for r in short_ce_rows]
            
            current_prices = fetch_current_prices(list(set(symbols_to_fetch)))
            
            fno_data = []
            for r in short_ce_rows:
                fno_data.append({
                    "underlying": r["underlying"].strip().upper(),
                    "instrument_type": "CE",
                    "expiry_date": r["expiry_date"],
                    "strike_price": float(r["strike_price"]) if r["strike_price"] else 0.0
                })
            fno_df = pd.DataFrame(fno_data)
            fno_prices = fetch_fno_prices(fno_df) if not fno_df.empty else {}
            
            for ce in short_ce_rows:
                sym = ce["underlying"].strip().upper()
                ce_sym = ce["ce_symbol"].strip().upper()
                ce_qty = float(ce["open_qty"])
                ce_avg = float(ce["avg_price"])
                
                fno_key = (sym, "CE", str(ce["expiry_date"])[:10] if ce["expiry_date"] else "", float(ce["strike_price"]) if ce["strike_price"] else 0.0)
                ce_ltp = _safe(fno_prices.get(fno_key, 0))
                
                ce_pnl = (ce_avg - ce_ltp) * abs(ce_qty) # Short position P&L
                
                pos_type = None
                underlying_qty = 0
                underlying_avg = 0
                
                if sym in eq_map:
                    pos_type = "EQUITY"
                    underlying_qty = float(eq_map[sym].quantity)
                    underlying_avg = float(eq_map[sym].avg_buy_price)
                elif sym in fut_map:
                    pos_type = "FUTURES"
                    underlying_qty = float(fut_map[sym]["total_qty"])
                    underlying_avg = float(fut_map[sym]["avg_price"])
                    
                if pos_type:
                    underlying_ltp = _safe(current_prices.get(sym, 0))
                    underlying_pnl = (underlying_ltp - underlying_avg) * underlying_qty
                    
                    ce_exp_s = str(ce["expiry_date"])[:10] if ce["expiry_date"] else ""
                    lot_sz = lot_by_exp_cache.get((sym, ce_exp_s)) or lot_sizes.get(sym, 0)
                    ce_abs_qty = abs(ce_qty)
                    covered_lots = round(ce_abs_qty / lot_sz, 2) if lot_sz > 0 else (1 if pos_type == "FUTURES" else 0)
                    
                    active.append({
                        "symbol": sym,
                        "type": pos_type,
                        "underlying_qty": underlying_qty,
                        "underlying_avg": underlying_avg,
                        "underlying_ltp": underlying_ltp,
                        "underlying_pnl": underlying_pnl,
                        "ce_symbol": ce_sym,
                        "ce_strike": float(ce["strike_price"]),
                        "ce_expiry": str(ce["expiry_date"])[:10] if ce["expiry_date"] else "",
                        "ce_qty": ce_qty,
                        "lot_size": int(lot_sz) if lot_sz else 0,
                        "covered_lots": covered_lots,
                        "ce_avg": ce_avg,
                        "ce_ltp": ce_ltp,
                        "ce_pnl": ce_pnl,
                        "combined_pnl": underlying_pnl + ce_pnl
                    })
        except Exception as e:
            logger.error(f"DB error getting active covered calls: {e}")
        finally:
            db.close()
            
        return active
        
    @staticmethod
    def score_ce_pool(pool: List[dict], weights: dict = None, lookbacks: dict = None) -> List[dict]:
        weights = weights or {}
        lookbacks = lookbacks or {}
        
        symbols = [p["symbol"].strip().upper() for p in pool if p.get("symbol")]
        if not symbols:
            return []

        # Batch fetch lot sizes, equity scrip codes, and target expiries upfront (fast indexed seeks)
        db = SessionLocal()
        lot_sizes = {}
        eq_scrip_codes = {}
        fallback_expiries = {}
        try:
            from backend.services.scrip_master_db import get_lot_sizes_batch
            batch_lots = get_lot_sizes_batch(symbols, min_dte_days=7)
            for sym_k, (lot_val, exp_val) in batch_lots.items():
                lot_sizes[sym_k] = float(lot_val or 0)
                if exp_val:
                    fallback_expiries[sym_k] = exp_val

            c_rows = db.execute(text(
                "SELECT symbol_root, scrip_code "
                "FROM scrip_master_cache "
                "WHERE symbol_root IN :syms AND exch='N' AND exch_type='C'"
            ), {"syms": tuple(symbols)}).fetchall()
            for r in c_rows:
                if r.symbol_root and r.scrip_code:
                    eq_scrip_codes[r.symbol_root.strip().upper()] = int(r.scrip_code)
        finally:
            db.close()

        current_prices = fetch_current_prices(symbols)
        try:
            from backend.services.corp_actions_service import get_upcoming_events_map_for_symbols
            ca_events_map = get_upcoming_events_map_for_symbols(symbols, days=30)
        except Exception:
            ca_events_map = {}
        
        def _score_item(item):
            sym = item["symbol"]
            pos_type = item.get("type", "EQUITY")
            qty = item["quantity"]
            avg_buy = item["avg_buy"]
            ltp = _safe(current_prices.get(sym, 0))
            
            lot_size = lot_sizes.get(sym, 0)
            
            # Check for upcoming corporate actions
            sym_events = ca_events_map.get(sym, [])
            ca_alert = "—"
            has_earnings_soon = False
            for ev in sym_events:
                etype = ev.get("event_type", "").upper()
                d_left = ev.get("days_left", 999)
                if etype == "RESULTS" and d_left <= 7:
                    has_earnings_soon = True
                    ca_alert = ev.get("badge") or f"⚠️ Results in {d_left}d"
                elif etype == "DIVIDEND" and ca_alert == "—":
                    ca_alert = ev.get("badge") or f"💰 Div ({ev.get('event_date')})"
                elif etype == "BUYBACK" and ca_alert == "—":
                    ca_alert = ev.get("badge") or "🎯 Buyback"
            
            # Sanity Gate 1 (Lot Size & F&O Eligibility)
            if lot_size == 0:
                # Not an F&O stock, hide it completely
                return None
                
            if ltp == 0:
                return {
                    "symbol": sym,
                    "type": pos_type,
                    "ltp": 0.0,
                    "quantity": qty,
                    "avg_buy": avg_buy,
                    "lot_size": lot_size,
                    "profit_pct": 0.0,
                    "near_high_pct": "-",
                    "iv": 0.0,
                    "votes": 0.0,
                    "vote_details": "Live price not available from 5paisa",
                    "verdict": "DATA_ERROR",
                    "actionable_output": "Check 5paisa connection",
                    "strike": 0,
                    "premium": 0,
                    "ce_strike": 0,
                    "ce_premium": 0,
                    "total_income": 0,
                    "breakeven": 0,
                    "pop_pct": 0,
                    "expiry": fallback_expiries.get(sym, "-"),
                }
                
            if (qty // lot_size) < 1:
                return {
                    "symbol": sym,
                    "type": pos_type,
                    "ltp": ltp,
                    "quantity": qty,
                    "avg_buy": avg_buy,
                    "lot_size": lot_size,
                    "profit_pct": (ltp - avg_buy) / avg_buy * 100 if avg_buy else 0.0,
                    "near_high_pct": "-",
                    "iv": 0.0,
                    "votes": 0.0,
                    "vote_details": f"⚠️ Not enough quantity for F&O lot (Hold {int(qty)} shs, Lot size {lot_size})",
                    "verdict": "NEUTRAL",
                    "actionable_output": f"⚠️ Hold {int(qty)} < Lot {lot_size} (Need {lot_size - int(qty)} more to sell covered CE)",
                    "strike": 0,
                    "premium": 0,
                    "ce_strike": 0,
                    "ce_premium": 0,
                    "total_income": 0,
                    "breakeven": 0,
                    "pop_pct": 0,
                    "expiry": fallback_expiries.get(sym, "-"),
                }
                
            # Fetch levels & seasonality for Scoring using pre-fetched scrip_code
            scrip_code = eq_scrip_codes.get(sym)
            levels = analysis_service.get_price_levels(scrip_code) if scrip_code else {}
            seasonal = analysis_service.get_seasonal_pattern(scrip_code) if scrip_code else {}
            
            # Scoring / Gates
            reasons = []
            confidence_score = 0.0
            passed_all_gates = True
            
            w_profit = float(weights.get("profit_weight", 25)) / 100.0
            w_high = float(weights.get("near_high_weight", 20)) / 100.0
            w_season = float(weights.get("seasonality_weight", 15)) / 100.0
            w_iv = float(weights.get("iv_weight", 40)) / 100.0

            # 1. Profit Check
            profit_pct = (ltp - avg_buy) / avg_buy * 100
            if profit_pct >= 5:
                profit_score = 100
                reasons.append("Profit >5%")
            elif profit_pct >= 0:
                profit_score = 100 * (profit_pct / 5.0)
                reasons.append(f"Profit {profit_pct:.1f}%")
            else:
                profit_score = 0
                if profit_pct < -5.0:
                    passed_all_gates = False
                    reasons.append(f"Loss {profit_pct:.1f}%")
                else:
                    reasons.append(f"Slight Loss {profit_pct:.1f}%")
                    
            confidence_score += profit_score * w_profit
            
            # 2. Near High Priority
            highs_priority = [levels.get("high_52w"), levels.get("high_6m"), levels.get("high_3m"), levels.get("high_1m")]
            near_high_score = 0
            near_high_name = ""
            actual_near_high_pct = "-"
            labels = ["52W", "6M", "3M", "1M"]
            
            threshold = float(lookbacks.get("proximity_pct", 5.0)) / 100.0
            for h_val, label in zip(highs_priority, labels):
                h_val = float(h_val) if h_val else 0.0
                if h_val > 0:
                    gap_pct = (h_val - ltp) / h_val
                    if gap_pct <= threshold:
                        near_high_score = 100
                        near_high_name = label
                        actual_near_high_pct = f"{gap_pct*100:.1f}%"
                        break
                    
            if near_high_score > 0:
                reasons.append(f"Near {near_high_name} High")
            confidence_score += near_high_score * w_high
            
            # 3. Seasonality Check
            season_rank = seasonal.get("current_month_rank", "neutral")
            if season_rank == "best":
                season_score = 100
                reasons.append("Best Month")
            elif season_rank == "neutral":
                season_score = 50
                reasons.append("Neutral Month")
            else:
                season_score = 0
                reasons.append("Worst Month")
            confidence_score += season_score * w_season
            
            # 4. IV Score
            risk_level = lookbacks.get("risk_level", "moderate")
            opt = get_smart_option_info(sym, ltp, "SELL_CE", risk_level=risk_level)
            
            opt_lot_size = opt.get("lot_size") if opt else 0
            if opt_lot_size and opt_lot_size > 0:
                lot_size = opt_lot_size
                
            iv = opt.get("iv", 0.0) if opt else 0.0
            if iv >= 45.0:
                iv_score = 100
                reasons.append(f"High IV ({iv}%)")
            elif iv >= 20.0:
                iv_score = 100 * ((iv - 20.0) / 25.0)
                reasons.append(f"Med IV ({iv}%)")
            else:
                iv_score = 0
                if iv > 0:
                    reasons.append(f"Low IV ({iv}%)")
                else:
                    reasons.append("IV Data Unavailable")
                    
            confidence_score += iv_score * w_iv
            
            # Calculate trade metrics for the option
            from backend.services.analysis_service import compute_option_trade_metrics
            trade_metrics = {}
            if opt and opt.get("strike") and opt.get("premium", 0) > 0:
                trade_metrics = compute_option_trade_metrics(
                    spot=ltp, strike=opt["strike"], premium=opt["premium"],
                    lot_size=lot_size, dte_days=opt.get("dte_days", 30),
                    iv_pct=iv, option_type="CE"
                )
            
            ce_strike = opt.get("strike", 0) if opt else 0
            ce_premium = opt.get("premium", 0.0) if opt else 0.0
            ce_expiry = opt.get("expiry", "-") if opt else "-"

            # Fallback if premium is 0 but total_income exists
            if (not ce_premium or ce_premium == 0.0) and trade_metrics.get("total_income", 0) > 0 and lot_size > 0:
                ce_premium = round(trade_metrics["total_income"] / lot_size, 2)

            # Fallback if expiry is missing/invalid
            if not ce_expiry or ce_expiry in ("-", "--", "None"):
                ce_expiry = fallback_expiries.get(sym, "-")

            # Gating: If not a valid tradable option contract, exclude from Covered Call
            if lot_size <= 0 or not ce_expiry or ce_expiry in ("-", "--", "None"):
                return None

            if has_earnings_soon:
                reasons.append("⚠️ Results in ≤7d (Earnings Risk)")

            res_item = {
                "symbol": sym,
                "type": pos_type,
                "ltp": ltp,
                "quantity": qty,
                "avg_buy": avg_buy,
                "lot_size": lot_size,
                "profit_pct": profit_pct,
                "near_high_pct": actual_near_high_pct,
                "ca_alert": ca_alert,
                "iv": iv,
                "votes": round(confidence_score, 1),
                "confidence_score": round(confidence_score, 1),
                "confidence": round(confidence_score, 1),
                "vote_details": ", ".join(reasons),
                "strike": ce_strike,
                "premium": ce_premium,
                "ce_strike": ce_strike,
                "ce_premium": ce_premium,
                "total_income": trade_metrics.get("total_income", 0),
                "breakeven": trade_metrics.get("breakeven", 0),
                "pop_pct": trade_metrics.get("prob_of_profit", 0),
                "expiry": ce_expiry,
            }
            
            if passed_all_gates:
                if confidence_score >= 65 and ce_strike > 0:
                    res_item["verdict"] = "SELL_CE"
                    res_item["actionable_output"] = f"🛡️ Covered: Sell CE {ce_strike} ({ce_expiry}) @ ₹{ce_premium}"
                else:
                    res_item["verdict"] = "AVOID"
                    if ce_strike > 0:
                        res_item["actionable_output"] = f"⚠️ Low score, but if willing - Sell CE {ce_strike} ({ce_expiry}) @ ₹{ce_premium}"
                    else:
                        res_item["actionable_output"] = "Low composite score (Option data unavailable)"
            else:
                res_item["verdict"] = "LOSS"
                res_item["actionable_output"] = "❌ Not recommended. View Loss Recovery tab for repair strategies."
                
            return res_item

        with ThreadPoolExecutor(max_workers=8) as executor:
            scored_items = list(executor.map(_score_item, pool))

        results = [it for it in scored_items if it is not None]
        return sorted(results, key=lambda x: x.get("votes", 0), reverse=True)

    # ---------------- New Position PE ----------------
    
    @staticmethod
    def get_new_pe_pool(user_id: int, universe: str = None) -> List[dict]:
        if not user_id:
            return []
        db = SessionLocal()
        pool = []
        try:
            if universe == "holdings":
                inner_sql = """
                    SELECT symbol FROM holdings WHERE user_id = :uid AND quantity > 0
                    UNION
                    SELECT underlying as symbol FROM fno_open_positions WHERE user_id = :uid AND ABS(open_qty) > 0.001
                """
            else:
                inner_sql = """
                    SELECT symbol FROM holdings WHERE user_id = :uid AND quantity > 0
                    UNION
                    SELECT symbol FROM transactions WHERE user_id = :uid
                    UNION
                    SELECT underlying as symbol FROM fno_open_positions WHERE user_id = :uid AND ABS(open_qty) > 0.001
                    UNION
                    SELECT underlying as symbol FROM fno_transactions WHERE user_id = :uid
                    UNION
                    SELECT symbol FROM wishlists WHERE user_id = :uid
                """
            query = f"""
                SELECT UPPER(smc.symbol_root) as sym, MAX(smc.scrip_code) as scrip_code 
                FROM scrip_master_cache smc
                JOIN (
                    SELECT DISTINCT UPPER(COALESCE(smm.canonical_symbol, t.symbol)) as canonical
                    FROM ({inner_sql}) t
                    LEFT JOIN user_stock_symbol_mapping usm ON usm.user_id = :uid AND UPPER(usm.symbol) = UPPER(t.symbol)
                    LEFT JOIN stock_master_mapping smm ON smm.isin = usm.isin
                ) user_syms ON UPPER(smc.symbol_root) = user_syms.canonical
                WHERE smc.exch='N' AND smc.exch_type='D' AND scrip_type='XX' AND smc.lot_size > 0 AND smc.expiry >= CURDATE()
                GROUP BY smc.symbol_root
            """
            rows = db.execute(text(query), {"uid": user_id}).fetchall()
            
            for r in rows:
                if r.scrip_code:
                    pool.append({"symbol": r.sym, "scrip_code": r.scrip_code})
        finally:
            db.close()
        return pool

    @staticmethod
    def score_pe_pool(pool: List[dict], weights: dict = None, lookbacks: dict = None) -> List[dict]:
        weights = weights or {}
        lookbacks = lookbacks or {}
        symbols = [p["symbol"] for p in pool]
        if not symbols:
            return []
        
        # Batch fetching prices handles internal batching
        current_prices = fetch_current_prices(symbols)
        try:
            from backend.services.corp_actions_service import get_upcoming_events_map_for_symbols
            ca_events_map = get_upcoming_events_map_for_symbols(symbols, days=30)
        except Exception:
            ca_events_map = {}
        
        def _score_pe_item(item):
            sym = item["symbol"]
            scrip_code = item["scrip_code"]
            ltp = _safe(current_prices.get(sym, 0))
            if ltp == 0:
                return None
            
            # Check for upcoming corporate actions
            sym_events = ca_events_map.get(sym, [])
            ca_alert = "—"
            has_earnings_soon = False
            div_deduction = 0.0
            
            for ev in sym_events:
                etype = ev.get("event_type", "").upper()
                d_left = ev.get("days_left", 999)
                if etype == "RESULTS" and d_left <= 7:
                    has_earnings_soon = True
                    ca_alert = ev.get("badge") or f"⚠️ Results in {d_left}d"
                elif etype == "DIVIDEND" and ev.get("dividend_amount", 0) > 0 and d_left <= 30:
                    div_deduction = max(div_deduction, float(ev.get("dividend_amount", 0)))
                    if ca_alert == "—":
                        ca_alert = ev.get("badge") or f"💰 Div ₹{div_deduction:.2f}"
                elif etype == "BUYBACK" and ca_alert == "—":
                    ca_alert = ev.get("badge") or "🎯 Buyback"

            calc_ltp = max(1.0, ltp - div_deduction) if div_deduction > 0 else ltp

            risk_level = lookbacks.get("risk_level", "moderate")
            opt = get_smart_option_info(sym, calc_ltp, "SELL_PE", risk_level=risk_level)
            if not opt:
                return None

            pe_premium = float(opt.get("premium") or 0.0)
            pe_strike = float(opt.get("strike") or 0.0)
            pe_lot_size = int(opt.get("lot_size") or 0)
            pe_expiry = opt.get("expiry", "-")

            # Must be a valid tradable option contract
            if not pe_premium or not pe_strike or pe_lot_size <= 0 or not pe_expiry or pe_expiry in ("-", "--", "None"):
                return None

            iv = opt.get("iv", 0.0)
            
            momentum = analysis_service.get_momentum_score(sym, lookbacks.get("rsi_period", 14))
            seasonal = analysis_service.get_seasonal_pattern(scrip_code)
            levels = analysis_service.get_price_levels(scrip_code)
            
            score = 0.0
            why_parts = []
            
            # 1. RSI Check
            rsi = _safe(momentum.get("rsi", 50))
            high_52w = _safe(levels.get("high_52w", 0))
            is_at_high = high_52w > 0 and ltp >= high_52w * 0.95
            
            is_holdings_mode = (lookbacks.get("universe") == "holdings")
            rsi_target = lookbacks.get("rsi_target", 30)
            if rsi < rsi_target and not is_at_high:
                w_rsi = float(weights.get("rsi_weight", 45))
                score += w_rsi
                why_parts.append(f"Oversold (RSI {rsi:.1f}) [{w_rsi:.1f}]")
            elif is_holdings_mode and not is_at_high:
                w_rsi = float(weights.get("rsi_weight", 45)) * max(0.2, (70.0 - rsi) / 40.0)
                score += w_rsi
                why_parts.append(f"Held Stock (RSI {rsi:.1f}) [{w_rsi:.1f}]")
                
            # 2. IV Check (Linear from 20 to 45)
            if iv > 0:
                raw_iv_score = min(1.0, max(0.0, (iv - 20.0) / (45.0 - 20.0)))
                w_iv = float(weights.get("iv_weight", 45))
                iv_score = raw_iv_score * w_iv
                if iv_score > 0:
                    score += iv_score
                    if iv >= 45:
                        why_parts.append(f"High IV ({iv}%) [{iv_score:.1f}]")
                    else:
                        why_parts.append(f"Mid IV ({iv}%) [{iv_score:.1f}]")
            else:
                why_parts.append("IV: Data Unavailable [0.0]")
                
            # 3. Seasonality Check
            if seasonal.get("current_month_rank") == "best":
                w_season = float(weights.get("seasonality_weight", 10))
                score += w_season
                why_parts.append(f"Best Month [{w_season:.1f}]")
                
            if score > 0 or is_holdings_mode:
                if score <= 0:
                    score = 25.0
                    why_parts.append("Portfolio Holding [25.0]")

                if div_deduction > 0:
                    why_parts.append(f"Div ₹{div_deduction:.2f} Strike Adjusted")

                if has_earnings_soon:
                    verdict = "AVOID"
                    why_parts.append("Earnings in ≤7d (High Volatility)")
                elif iv <= 0 and not is_holdings_mode:
                    verdict = "AVOID"
                else:
                    verdict = "SELL_PE"
                
                # Calculate trade metrics
                from backend.services.analysis_service import compute_option_trade_metrics
                trade_metrics = compute_option_trade_metrics(
                    spot=ltp, strike=pe_strike, premium=pe_premium,
                    lot_size=pe_lot_size, dte_days=opt.get("dte_days", 30),
                    iv_pct=iv, option_type="PE"
                )
                
                calculated_income = trade_metrics.get("total_income") or round(pe_premium * pe_lot_size, 2)
                return {
                    "symbol": sym,
                    "ltp": ltp,
                    "ca_alert": ca_alert,
                    "rsi": rsi,
                    "expiry": pe_expiry,
                    "strike": pe_strike,
                    "premium": pe_premium,
                    "pe_strike": pe_strike,
                    "pe_premium": pe_premium,
                    "votes": round(score, 1),
                    "confidence_score": round(score, 1),
                    "confidence": round(score, 1),
                    "vote_details": " + ".join(why_parts),
                    "iv": iv,
                    "verdict": verdict,
                    "actionable_output": f"SELL PE {pe_strike} ({pe_expiry}) @ Rs {pe_premium}",
                    "total_income": calculated_income,
                    "breakeven": trade_metrics.get("breakeven", 0) or round(pe_strike - pe_premium, 2),
                    "pop_pct": trade_metrics.get("prob_of_profit", 0),
                    "lot_size": pe_lot_size,
                }
            return None

        with ThreadPoolExecutor(max_workers=8) as executor:
            scored_items = list(executor.map(_score_pe_item, pool))

        results = [r for r in scored_items if r is not None]
        return sorted(results, key=lambda x: x["votes"], reverse=True)[:20]

ce_pe_service = CE_PE_Service()


# --- Ported Master Reference Helpers ---
from collections import defaultdict

def _get_user_ids_for_account(account_id: int, db) -> List[int]:
    rows = db.execute(
        text("SELECT id FROM users WHERE account_id = :aid"), {"aid": account_id}
    ).fetchall()
    return [r.id for r in rows]



def _load_holdings_map(user_ids: List[int], db) -> Dict[str, dict]:
    """
    Returns { canonical_upper: {qty, avg_buy_price, total_invested} }
    Aggregated across all user_ids (for group/account aggregation).
    """
    if not user_ids:
        return {}
    uid_list = ",".join(str(u) for u in user_ids)
    rows = db.execute(text(f"""
            SELECT h.user_id, h.symbol, h.quantity, h.avg_buy_price, h.total_invested,
                   sm.canonical_symbol
            FROM holdings h
            LEFT JOIN (
                SELECT user_id, UPPER(symbol) as symbol, MAX(isin) as isin
                FROM user_stock_symbol_mapping
                WHERE user_id IN ({uid_list})
                GROUP BY user_id, UPPER(symbol)
            ) usm
                ON usm.user_id = h.user_id AND usm.symbol = UPPER(h.symbol)
            LEFT JOIN stock_master_mapping sm ON sm.isin = usm.isin
            WHERE h.user_id IN ({uid_list})
              AND h.quantity > 0
              AND h.segment = 'EQ'
              AND sm.fno_available = 1
        """)).fetchall()

    result: Dict[str, dict] = defaultdict(
        lambda: {"qty": 0.0, "avg_buy_price": 0.0, "total_invested": 0.0, "symbol": "", "user_ids": set()}
    )
    for r in rows:
        can = str(r.canonical_symbol or r.symbol or "").strip().upper()
        if not can:
            continue
        result[can]["qty"] += _safe(r.quantity)
        result[can]["total_invested"] += _safe(r.total_invested)
        if hasattr(r, 'user_id') and r.user_id:
            result[can]["user_ids"].add(r.user_id)
        result[can]["symbol"] = r.symbol
        # Recalculate weighted avg
        total_qty = result[can]["qty"]
        if total_qty > 0:
            result[can]["avg_buy_price"] = result[can]["total_invested"] / total_qty

    return dict(result)



def _load_fno_positions_map(user_ids: List[int], db) -> Dict[str, List[dict]]:
    """
    Returns { canonical_upper: [ {instrument_type, strike, expiry, open_qty, avg_price}, ... ] }
    Snapshot table first; falls back to computed from transactions.
    Only non-expired contracts.
    """
    if not user_ids:
        return {}
    uid_list = ",".join(str(u) for u in user_ids)
    today_str = date.today().isoformat()

    rows = db.execute(
        text(f"""
            SELECT user_id, underlying, instrument_type, strike_price, expiry_date,
                   open_qty, avg_price, unrealized_pnl, closing_price
            FROM fno_open_positions
            WHERE user_id IN ({uid_list})
              AND ABS(open_qty) > 0.001
              AND (expiry_date IS NULL OR expiry_date >= :today)
        """),
        {"today": today_str},
    ).fetchall()

    if not rows:
        # Fallback: compute net from transactions
        rows_txn = db.execute(
            text(f"""
                SELECT user_id, underlying, instrument_type, expiry_date, strike_price,
                       SUM(CASE WHEN trade_type='BUY' THEN quantity ELSE 0 END) AS buy_qty,
                       SUM(CASE WHEN trade_type='SELL' THEN quantity ELSE 0 END) AS sell_qty,
                       SUM(CASE WHEN trade_type='BUY' THEN quantity*price ELSE 0 END) AS buy_val,
                       SUM(CASE WHEN trade_type='SELL' THEN quantity*price ELSE 0 END) AS sell_val
                FROM fno_transactions
                WHERE user_id IN ({uid_list})
                  AND (expiry_date IS NULL OR expiry_date >= :today)
                GROUP BY user_id, underlying, instrument_type, expiry_date, strike_price
                HAVING ABS(SUM(CASE WHEN trade_type='BUY' THEN quantity ELSE -quantity END)) > 0.001
            """),
            {"today": today_str},
        ).fetchall()

        result: Dict[str, List[dict]] = defaultdict(list)
        for r in rows_txn:
            bq = _safe(r.buy_qty)
            sq = _safe(r.sell_qty)
            net = bq - sq
            if abs(net) < 0.001:
                continue
            avg = (
                (_safe(r.buy_val) / bq)
                if net > 0 and bq > 0
                else ((_safe(r.sell_val) / sq) if sq > 0 else 0.0)
            )
            can = str(r.underlying or "").strip().upper()
            result[can].append(
                {
                    "user_id": getattr(r, "user_id", None),
                    "instrument_type": str(r.instrument_type or "").upper(),
                    "strike": _safe(r.strike_price),
                    "expiry": str(r.expiry_date or "")[:10],
                    "open_qty": net,
                    "avg_price": avg,
                    "unrealized_pnl": 0.0,
                    "closing_price": 0.0,
                }
            )
        return dict(result)

    result: Dict[str, List[dict]] = defaultdict(list)
    for r in rows:
        can = str(r.underlying or "").strip().upper()
        result[can].append(
            {
                "user_id": getattr(r, "user_id", None),
                "instrument_type": str(r.instrument_type or "").upper(),
                "strike": _safe(r.strike_price),
                "expiry": str(r.expiry_date or "")[:10],
                "open_qty": _safe(r.open_qty),
                "avg_price": _safe(r.avg_price),
                "unrealized_pnl": _safe(r.unrealized_pnl),
                "closing_price": _safe(r.closing_price),
            }
        )
    return dict(result)



def _get_master_account_id(db) -> int | None:
    """Return the account_id marked as 'master', falling back to id=1."""
    try:
        row = db.execute(
            text("SELECT id FROM accounts WHERE role='master' ORDER BY id LIMIT 1")
        ).first()
        if row:
            return row.id
    except Exception:
        pass
    # Fallback: lowest account id
    try:
        row = db.execute(text("SELECT MIN(id) as mid FROM accounts")).first()
        if row and row.mid:
            return int(row.mid)
    except Exception:
        pass
    return None



def get_master_reference_positions(requesting_account_id: int) -> dict:
    """
    Called by child accounts (account_id > 1 / not master).

    Returns master positions that are NOT covered calls there, minus any signal
    the child account has ALREADY acted on (same symbol + instrument_type +
    approx strike is already open in the child's own positions).

    Signals:
      SOLD PE in master          → child can mirror (sell same PE)
      SHORT FUT in master        → child can mirror or sell CE on that underlying
      SOLD CE uncovered in master → child can mirror or take opposite view
      HOLDING/LONG FUT uncovered → fresh covered-call opportunity for child
      BOUGHT CE/PE in master     → informational only

    Status column per row:
      "NEW"         — child has no matching position yet → act on it
      "TAKEN"       — child already has the same/similar position open
      "PARTIAL"     — child has a position on same symbol but different strike/type
    """
    db = SessionLocal()
    try:
        # ── Find master account ────────────────────────────────────────────────
        master_account_id = _get_master_account_id(db)
        if master_account_id is None:
            return {
                "error": "No master account found",
                "reference_positions": [],
                "master_account_id": None,
            }

        if requesting_account_id == master_account_id:
            return {
                "error": "This IS the master account — reference tab not applicable",
                "reference_positions": [],
                "master_account_id": master_account_id,
            }

        # ── Get master's user IDs ──────────────────────────────────────────────
        master_user_ids = _get_user_ids_for_account(master_account_id, db)
        if not master_user_ids:
            return {
                "reference_positions": [],
                "master_account_id": master_account_id,
                "note": "Master account has no portfolio users",
            }

        # ── Load master's holdings + positions ────────────────────────────────
        master_holdings = _load_holdings_map(master_user_ids, db)
        master_fno = _load_fno_positions_map(master_user_ids, db)

        # ── Load child's own open positions (to detect already-taken signals) ──
        child_user_ids = _get_user_ids_for_account(requesting_account_id, db)
        child_fno = (
            _load_fno_positions_map(child_user_ids, db) if child_user_ids else {}
        )
        child_holdings = (
            _load_holdings_map(child_user_ids, db) if child_user_ids else {}
        )

        def _child_status(can: str, itype: str, strike: float) -> str:
            """
            Check if the child account already has an open position matching
            the master signal:
              TAKEN   — same symbol, same instrument type, same approximate strike (±5%)
              PARTIAL — same symbol + type but different strike
              NEW     — no position on this symbol+type
            """
            child_pos_list = child_fno.get(can, [])
            same_type = [
                p
                for p in child_pos_list
                if p["instrument_type"] == itype and p["open_qty"] != 0
            ]
            if not same_type:
                # For HOLDING/LONG FUT check equity holdings too
                if itype in ("EQ", "EQ/FUT"):
                    if child_holdings.get(can, {}).get("qty", 0) > 0:
                        return "TAKEN"
                return "NEW"
            # Check strike proximity (within 5% or zero for FUT)
            for p in same_type:
                p_strike = _safe(p.get("strike", 0))
                ref_strike = _safe(strike)
                if ref_strike == 0 or p_strike == 0:
                    return "TAKEN"  # FUT or equity — strike irrelevant
                if abs(p_strike - ref_strike) / ref_strike <= 0.05:
                    return "TAKEN"
            return "PARTIAL"

        def _fmt_strike(s: float) -> str:
            """Format strike as integer if whole number, else 2dp — no trailing zeros."""
            if s == 0:
                return "—"
            return str(int(s)) if s == int(s) else f"{s:.2f}"

        # ── Fetch live prices ─────────────────────────────────────────────────
        all_symbols = sorted(
            set(list(master_holdings.keys()) + list(master_fno.keys()))
        )
        spot_map: Dict[str, float] = {}
        if all_symbols:
            try:
                from backend.services.engine_price_fetch import fetch_current_prices

                spot_map = fetch_current_prices(all_symbols)
            except Exception:
                pass

        # ── Classify each underlying in master ────────────────────────────────
        reference_positions: List[dict] = []

        all_master_underlyings = set(master_holdings.keys()) | set(master_fno.keys())

        for can in sorted(all_master_underlyings):
            h_info = master_holdings.get(can, {})
            pos_list = master_fno.get(can, [])
            spot = _safe(spot_map.get(can, 0))

            eq_qty = _safe(h_info.get("qty", 0))
            avg_price = _safe(h_info.get("avg_buy_price", 0))

            sold_ce_list = [p for p in pos_list if p["instrument_type"] == "CE" and p["open_qty"] < 0]
            long_fut_list = [p for p in pos_list if p["instrument_type"] == "FUT" and p["open_qty"] > 0]
            short_fut_list = [p for p in pos_list if p["instrument_type"] == "FUT" and p["open_qty"] < 0]
            sold_pe_list = [p for p in pos_list if p["instrument_type"] == "PE" and p["open_qty"] < 0]
            bought_ce_list = [p for p in pos_list if p["instrument_type"] == "CE" and p["open_qty"] > 0]
            bought_pe_list = [p for p in pos_list if p["instrument_type"] == "PE" and p["open_qty"] > 0]

            has_holding = eq_qty > 0
            has_long_fut = bool(long_fut_list)
            has_sold_ce = bool(sold_ce_list)

            # EXCLUDE: sold CE that IS covered in master
            is_covered_in_master = has_sold_ce and (has_holding or has_long_fut)
            if is_covered_in_master:
                continue

            # ⭐ NEW: Fetch the 52-week high for this underlying
            try:
                stock_ohlc = get_price_ohlc(can)
                high_52w = _safe(stock_ohlc.get("high_52w", 0))
                high_1m = _safe(stock_ohlc.get("high_1m", 0))
            except Exception:
                high_52w = 0.0
                high_1m = 0.0

           
            # ── 1. Sold PE ────────────────────────────────────────────────────
            for pe in sold_pe_list:
                pnl_pe = _safe(pe.get("unrealized_pnl", 0))
                strike = _safe(pe["strike"])
                status = _child_status(can, "PE", strike)

                # Check child's holding to see if they are in loss
                child_holding = child_holdings.get(can, {})
                child_avg = _safe(child_holding.get("avg_buy_price", 0))
                child_qty = _safe(child_holding.get("qty", 0))

                # ── Moneyness check: a short PE is ITM when spot < strike.
                # Mirroring an already-ITM PE is much riskier than mirroring
                # an OTM one (near-certain assignment vs. pure premium play).
                moneyness_pct = (
                    round((spot - strike) / strike * 100, 1) if strike > 0 else 0.0
                )
                is_itm = strike > 0 and spot < strike

                if is_itm:
                    suggestion_text = (
                        f"⚠️ ITM WARNING: Spot ₹{spot:,.4f} is BELOW the PE strike ₹{strike:,.0f} "
                        f"({moneyness_pct:+.1f}% moneyness). This PE is in-the-money — mirroring "
                        f"risks assignment at ₹{strike:,.0f}. Only mirror if you're comfortable "
                        f"buying the stock at that price."
                    )
                else:
                    # Dynamically adjust text based on distance from Highs
                    reference_high = high_1m if high_1m > 0 else high_52w
                    ref_name = "1-month high" if high_1m > 0 else "52-week high"
                    
                    if reference_high > 0 and spot > 0:
                        dist_from_high_pct = (reference_high - spot) / reference_high * 100
                        if dist_from_high_pct <= 5.0:
                            suggestion_text = f"🟢 SELL CE. Spot is approaching resistance at ₹{reference_high:,.0f} ({ref_name}). Play the ceiling."
                        elif dist_from_high_pct > 15.0:
                            suggestion_text = f"🔵 MIRROR SELL PE same strike (OTM by {abs(moneyness_pct):.1f}%). Plenty of room before resistance."
                        else:
                            suggestion_text = (
                                f"Mirror: SELL PE same strike (OTM by {abs(moneyness_pct):.1f}%). "
                                f"Alternatively, SELL CE if spot approaches resistance at ₹{reference_high:,.0f} ({ref_name})."
                            )
                    else:
                        suggestion_text = (
                            f"Mirror: SELL PE same strike (OTM by {abs(moneyness_pct):.1f}%)."
                        )

                if child_qty > 0 and child_avg > 0 and spot < child_avg:
                    loss_pct = round((spot - child_avg) / child_avg * 100, 1)
                    if loss_pct < -5:
                        suggestion_text = f"⚠️ AVOID MIRROR: You are currently in an unrealized loss of {loss_pct}% on {can}. Wait for price to recover above ₹{child_avg:,.0f} before mirroring the PE."

                reference_positions.append({
                    "symbol": can,
                    "position_type": "SOLD PE",
                    "instrument": "PE",
                    "strike": _fmt_strike(strike),
                    "expiry": pe["expiry"][:10] if pe["expiry"] else "—",
                    "master_qty": int(pe["open_qty"]),
                    "master_avg": round(pe["avg_price"], 4),
                    "spot": round(spot, 4) if spot else None,
                    "master_pnl": round(pnl_pe, 4),
                    "child_status": status,
                    "suggestion": suggestion_text,
                })

            # ── 2. Short FUT ──────────────────────────────────────────────────
            for fut in short_fut_list:
                pnl_fut = _safe(fut.get("unrealized_pnl", 0))
                status = _child_status(can, "FUT", 0)
                reference_positions.append(
                    {
                        "symbol": can,
                        "position_type": "SHORT FUT",
                        "instrument": "FUT",
                        "strike": "—",
                        "expiry": fut["expiry"][:10] if fut["expiry"] else "—",
                        "master_qty": int(fut["open_qty"]),
                        "master_avg": round(fut["avg_price"], 4),
                        "spot": round(spot, 4) if spot else None,
                        "master_pnl": round(pnl_fut, 4),
                        "child_status": status,
                        "suggestion": "Mirror: SELL FUT or SELL CE on this underlying.",
                    }
                )

            # ── 3. Sold CE uncovered ──────────────────────────────────────────
            if has_sold_ce and not (has_holding or has_long_fut):
                for ce in sold_ce_list:
                    pnl_ce = _safe(ce.get("unrealized_pnl", 0))
                    strike = _safe(ce["strike"])
                    status = _child_status(can, "CE", strike)
                    reference_positions.append(
                        {
                            "symbol": can,
                            "position_type": "SOLD CE (uncovered)",
                            "instrument": "CE",
                            "strike": _fmt_strike(strike),
                            "expiry": ce["expiry"][:10] if ce["expiry"] else "—",
                            "master_qty": int(ce["open_qty"]),
                            "master_avg": round(ce["avg_price"], 4),
                            "spot": round(spot, 4) if spot else None,
                            "master_pnl": round(pnl_ce, 4),
                            "child_status": status,
                            "suggestion": "⚠️ **Uncovered Short Call (High Risk).** Mirror only if you own the underlying stock. If not, avoid the naked short. Consider BUY PE as a hedge if you are bearish.",
                        }
                    )

            # ── 4. Holding / long FUT uncovered ───────────────────────────────
            if (has_holding or has_long_fut) and not has_sold_ce:
                unreal_h = round((spot - avg_price) * eq_qty, 2) if (spot and avg_price and eq_qty) else 0
                fut_qty  = int(sum(p["open_qty"] for p in long_fut_list))
                status   = _child_status(can, "EQ/FUT", 0)
                reference_positions.append({
                    "symbol":         can,
                    "position_type":  "HOLDING / LONG FUT",
                    "instrument":     "EQ/FUT",
                    "strike":         "—",
                    "expiry":         "—",
                    "master_qty":     int(eq_qty) + fut_qty,
                    "master_avg":     round(avg_price, 4),
                    "spot":           round(spot, 4) if spot else None,
                    "master_pnl":     unreal_h,
                    "child_status":   status,
                    "suggestion":     "Fresh opportunity: SELL CE above spot to collect premium.",
                })

            # ── 5. Bought CE/PE (informational) ───────────────────────────────
            for pos_list_bce in [bought_ce_list, bought_pe_list]:
                for pos in pos_list_bce:
                    pnl_b = _safe(pos.get("unrealized_pnl", 0))
                    strike = _safe(pos["strike"])
                    itype = pos["instrument_type"]
                    status = _child_status(can, itype, strike)
                    reference_positions.append(
                        {
                            "symbol": can,
                            "position_type": f"BOUGHT {itype}",
                            "instrument": itype,
                            "strike": _fmt_strike(strike),
                            "expiry": pos["expiry"][:10] if pos["expiry"] else "—",
                            "master_qty": int(pos["open_qty"]),
                            "master_avg": round(pos["avg_price"], 4),
                            "spot": round(spot, 4) if spot else None,
                            "master_pnl": round(pnl_b, 4),
                            "child_status": status,
                            "suggestion": f"Info: Master is long {itype} here — speculative / hedge.",
                        }
                    )

        # Sort: NEW first (action needed), then PARTIAL, then TAKEN
        status_order = {"NEW": 0, "PARTIAL": 1, "TAKEN": 2}
        reference_positions.sort(
            key=lambda x: status_order.get(x.get("child_status", "NEW"), 0)
        )

        return {
            "reference_positions": reference_positions,
            "master_account_id": master_account_id,
            "master_user_count": len(master_user_ids),
            "total_reference_signals": len(reference_positions),
            "new_signals": sum(
                1 for r in reference_positions if r["child_status"] == "NEW"
            ),
        }

    except Exception as e:
        import traceback

        traceback.logger.info_exc()
        return {"error": str(e), "reference_positions": []}
    finally:
        db.close()



def get_group_master_reference_positions(group_id: str, requesting_account_id: int) -> dict:
    from backend.services.group_service import get_group_members
    db = SessionLocal()
    try:
        master_account_id = _get_master_account_id(db)
        if master_account_id is None:
            return {
                "error": "No master account found",
                "reference_positions": [],
                "master_account_id": None,
            }

        master_user_ids = _get_user_ids_for_account(master_account_id, db)
        if not master_user_ids:
            return {
                "reference_positions": [],
                "master_account_id": master_account_id,
                "note": "Master account has no portfolio users",
            }

        master_holdings = _load_holdings_map(master_user_ids, db)
        master_fno = _load_fno_positions_map(master_user_ids, db)

        group_members = get_group_members(group_id, requesting_account_id)
        if not group_members:
            return {
                "error": "Group not found or has no members",
                "reference_positions": [],
                "master_account_id": master_account_id,
            }

        uid_to_name = {m["id"]: m["username"] for m in group_members}

        child_user_ids = [m["id"] for m in group_members if m["id"] not in master_user_ids]
        
        child_fno = _load_fno_positions_map(child_user_ids, db) if child_user_ids else {}
        child_holdings = _load_holdings_map(child_user_ids, db) if child_user_ids else {}

        def _child_status(can: str, itype: str, strike: float) -> tuple:
            # Returns (status_str, list_of_user_ids)
            child_pos_list = child_fno.get(can, [])
            same_type = [p for p in child_pos_list if p["instrument_type"] == itype and p["open_qty"] != 0]
            
            taken_users = set()
            partial_users = set()
            
            if itype in ("EQ", "EQ/FUT"):
                h_info = child_holdings.get(can, {})
                if h_info.get("qty", 0) > 0:
                    taken_users.update(h_info.get("user_ids", set()))
            
            for p in same_type:
                p_strike = p.get("strike", 0)
                u_id = p.get("user_id")
                if strike == 0 or p_strike == 0:
                    if u_id: taken_users.add(u_id)
                elif abs(p_strike - strike) / strike <= 0.05:
                    if u_id: taken_users.add(u_id)
                else:
                    if u_id: partial_users.add(u_id)
                    
            if taken_users:
                return "TAKEN", list(taken_users)
            elif partial_users:
                return "PARTIAL", list(partial_users)
            return "NEW", []

        def _fmt_strike(s: float) -> str:
            if s == 0: return "—"
            return str(int(s)) if s == int(s) else f"{s:.2f}"

        all_symbols = sorted(set(list(master_holdings.keys()) + list(master_fno.keys())))
        spot_map = {}
        if all_symbols:
            try:
                from backend.services.engine_price_fetch import fetch_current_prices
                spot_map = fetch_current_prices(all_symbols)
            except Exception:
                pass

        reference_positions = []
        all_master_underlyings = set(master_holdings.keys()) | set(master_fno.keys())

        for can in sorted(all_master_underlyings):
            h_info = master_holdings.get(can, {})
            pos_list = master_fno.get(can, [])
            spot = spot_map.get(can, 0)
            if spot is None: spot = 0

            eq_qty = h_info.get("qty", 0)
            sold_ce_list = [p for p in pos_list if p["instrument_type"] == "CE" and p["open_qty"] < 0]
            long_fut_list = [p for p in pos_list if p["instrument_type"] == "FUT" and p["open_qty"] > 0]
            short_fut_list = [p for p in pos_list if p["instrument_type"] == "FUT" and p["open_qty"] < 0]
            sold_pe_list = [p for p in pos_list if p["instrument_type"] == "PE" and p["open_qty"] < 0]
            bought_ce_list = [p for p in pos_list if p["instrument_type"] == "CE" and p["open_qty"] > 0]
            bought_pe_list = [p for p in pos_list if p["instrument_type"] == "PE" and p["open_qty"] > 0]

            has_holding = eq_qty > 0
            has_long_fut = bool(long_fut_list)
            has_sold_ce = bool(sold_ce_list)

            is_covered_in_master = has_sold_ce and (has_holding or has_long_fut)
            if is_covered_in_master:
                continue

            try:
                from backend.services.price_service import get_price_ohlc
                stock_ohlc = get_price_ohlc(can)
                high_52w = stock_ohlc.get("high_52w", 0)
                if high_52w is None: high_52w = 0.0
            except Exception:
                high_52w = 0.0

            for pe in sold_pe_list:
                pnl_pe = pe.get("unrealized_pnl", 0)
                strike = pe.get("strike", 0)
                status, t_uids = _child_status(can, "PE", strike)
                taken_by_str = ", ".join([uid_to_name.get(u, str(u)) for u in t_uids])
                child_holding = child_holdings.get(can, {})
                child_qty = child_holding.get("qty", 0)
                moneyness_pct = round((spot - strike) / strike * 100, 1) if strike > 0 and spot > 0 else 0.0
                is_itm = strike > 0 and spot > 0 and spot < strike
                sug = f"Master SOLD PE (Strike {strike}). "
                if is_itm: sug += f"⚠️ ITM by {abs(moneyness_pct)}%. High risk of assignment."
                elif child_qty > 0: sug += f"You already hold {child_qty} shares. Selling PE increases exposure."
                else: sug += f"OTM by {moneyness_pct}%. Good entry point if you want to accumulate."

                reference_positions.append({
                    "symbol": can,
                    "position_type": "SOLD PE",
                    "instrument": "PE",
                    "strike": _fmt_strike(strike),
                    "expiry": pe.get("expiry", "")[:10] if pe.get("expiry") else "—",
                    "master_qty": int(pe.get("open_qty", 0)),
                    "master_avg": round(pe.get("avg_price", 0), 2),
                    "spot": round(spot, 4) if spot > 0 else None,
                    "master_pnl": round(pnl_pe, 4),
                    "child_status": status,
                    "taken_by": taken_by_str,
                    "suggestion": sug,
                })

            for fut in short_fut_list:
                pnl_fut = fut.get("unrealized_pnl", 0)
                status, t_uids = _child_status(can, "FUT", 0)
                taken_by_str = ", ".join([uid_to_name.get(u, str(u)) for u in t_uids])
                reference_positions.append({
                    "symbol": can,
                    "position_type": "SHORT FUT",
                    "instrument": "FUT",
                    "strike": "—",
                    "expiry": fut.get("expiry", "")[:10] if fut.get("expiry") else "—",
                    "master_qty": int(fut.get("open_qty", 0)),
                    "master_avg": round(fut.get("avg_price", 0), 2),
                    "spot": round(spot, 4) if spot > 0 else None,
                    "master_pnl": round(pnl_fut, 4),
                    "child_status": status,
                    "taken_by": taken_by_str,
                    "suggestion": "Master is SHORT FUT. You can mirror (Short FUT) or sell CE (less risky).",
                })

            for ce in sold_ce_list:
                pnl_ce = ce.get("unrealized_pnl", 0)
                strike = ce.get("strike", 0)
                status, t_uids = _child_status(can, "CE", strike)
                taken_by_str = ", ".join([uid_to_name.get(u, str(u)) for u in t_uids])
                reference_positions.append({
                    "symbol": can,
                    "position_type": "UNCOVERED CE",
                    "instrument": "CE",
                    "strike": _fmt_strike(strike),
                    "expiry": ce.get("expiry", "")[:10] if ce.get("expiry") else "—",
                    "master_qty": int(ce.get("open_qty", 0)),
                    "master_avg": round(ce.get("avg_price", 0), 2),
                    "spot": round(spot, 4) if spot > 0 else None,
                    "master_pnl": round(pnl_ce, 4),
                    "child_status": status,
                    "taken_by": taken_by_str,
                    "suggestion": "Master sold naked CE (bearish). High risk if stock rallies.",
                })

            if has_holding or has_long_fut:
                if not has_sold_ce:
                    status, t_uids = _child_status(can, "EQ/FUT", 0)
                    taken_by_str = ", ".join([uid_to_name.get(u, str(u)) for u in t_uids])
                    if status != "TAKEN":
                        sug = "Master is LONG. You can buy equity or Long FUT to participate."
                    else:
                        sug = "Master is LONG and hasn't sold CE yet. (You also have a long position)."
                    ptype = "LONG FUT" if has_long_fut else "HOLDING"
                    reference_positions.append({
                        "symbol": can,
                        "position_type": ptype,
                        "instrument": "EQ" if has_holding else "FUT",
                        "strike": "—",
                        "expiry": "—",
                        "master_qty": int(eq_qty) if has_holding else int(long_fut_list[0].get("open_qty", 0)),
                        "master_avg": round(h_info.get("avg_buy_price", 0), 2) if has_holding else round(long_fut_list[0].get("avg_price", 0), 2),
                        "spot": round(spot, 4) if spot > 0 else None,
                        "master_pnl": 0.0,
                        "child_status": status,
                        "taken_by": taken_by_str,
                        "suggestion": sug,
                    })

            for pos_list_bce in [bought_ce_list, bought_pe_list]:
                for pos in pos_list_bce:
                    pnl_b = pos.get("unrealized_pnl", 0)
                    strike = pos.get("strike", 0)
                    itype = pos.get("instrument_type", "")
                    status, t_uids = _child_status(can, itype, strike)
                    taken_by_str = ", ".join([uid_to_name.get(u, str(u)) for u in t_uids])
                    reference_positions.append({
                        "symbol": can,
                        "position_type": f"BOUGHT {itype}",
                        "instrument": itype,
                        "strike": _fmt_strike(strike),
                        "expiry": pos.get("expiry", "")[:10] if pos.get("expiry") else "—",
                        "master_qty": int(pos.get("open_qty", 0)),
                        "master_avg": round(pos.get("avg_price", 0), 2),
                        "spot": round(spot, 4) if spot > 0 else None,
                        "master_pnl": round(pnl_b, 4),
                        "child_status": status,
                        "taken_by": taken_by_str,
                        "suggestion": f"Info: Master is long {itype} here — speculative / hedge.",
                    })

        status_order = {"NEW": 0, "PARTIAL": 1, "TAKEN": 2}
        reference_positions.sort(key=lambda x: status_order.get(x.get("child_status", "NEW"), 0))

        return {
            "reference_positions": reference_positions,
            "master_account_id": master_account_id,
            "master_user_count": len(master_user_ids),
            "total_reference_signals": len(reference_positions),
            "new_signals": sum(1 for r in reference_positions if r["child_status"] == "NEW"),
        }
    except Exception as e:
        import traceback
        return {"error": str(e) + "\n" + traceback.format_exc(), "reference_positions": []}
    finally:
        db.close()
