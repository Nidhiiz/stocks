"""
loss_recovery_service.py
Tier 1: Backend screening engine
Unified Data Pipeline for Loss Recovery (Multi-Stage P&L & Cost-Basis Repair).
"""

import logging
from typing import List, Dict
from datetime import date
from sqlalchemy import text
from backend.database import SessionLocal
from backend.services.ce_pe_service import get_smart_option_info

logger = logging.getLogger(__name__)

_MASTER_DATA_CACHE = None
_MASTER_DATA_CACHE_TIME = 0.0

def _get_master_data():
    global _MASTER_DATA_CACHE, _MASTER_DATA_CACHE_TIME
    import time
    now = time.time()
    if _MASTER_DATA_CACHE and (now - _MASTER_DATA_CACHE_TIME < 600):
        return _MASTER_DATA_CACHE
    db = SessionLocal()
    master_data = {}
    try:
        rows = db.execute(text(
            "SELECT UPPER(symbol_root) as sym, MAX(scrip_code) as scrip_code "
            "FROM scrip_master_cache "
            "WHERE exch='N' AND exch_type = 'C' "
            "GROUP BY symbol_root"
        )).fetchall()
        for r in rows:
            if not r.sym:
                continue
            master_data[r.sym] = {"lot_size": 0, "scrip_code": r.scrip_code}

        fno_syms = db.execute(text(
            "SELECT DISTINCT UPPER(symbol_root) as sym "
            "FROM scrip_master_cache "
            "WHERE exch='N' AND exch_type='D' AND lot_size > 1 AND expiry >= CURDATE()"
        )).fetchall()
        from backend.services.scrip_master_db import get_lot_sizes_batch
        batch_lots = get_lot_sizes_batch([r.sym for r in fno_syms if r.sym], min_dte_days=7)
        for sym_k, (lot_val, _) in batch_lots.items():
            entry = master_data.setdefault(sym_k, {"lot_size": 0, "scrip_code": None})
            entry["lot_size"] = int(lot_val or 0)

        _MASTER_DATA_CACHE = master_data
        _MASTER_DATA_CACHE_TIME = now
    finally:
        db.close()
    return master_data


class LossRecoveryService:

    async def stream_loss_recovery(self, user_id: int, weights: dict = None, lookbacks: dict = None):
        import json
        import asyncio
        from concurrent.futures import ThreadPoolExecutor
        from datetime import datetime
        
        pool = self.get_loss_recovery_pool(user_id)
        
        yield json.dumps({
            "type": "init",
            "pool_size": len(pool),
            "generated_at": datetime.now().isoformat(timespec="seconds")
        }) + "\n"
        
        def process_item(item):
            try:
                res = self.process_loss_recovery(user_id, weights, lookbacks, mock_pool=[item])
                if res:
                    return {"type": "row", "data": res[0]}
                else:
                    return {"type": "skipped", "symbol": item["symbol"]}
            except Exception as e:
                logger.error(f"Loss recovery worker error on {item.get('symbol')}: {e}")
                return {"type": "skipped", "symbol": item.get("symbol")}

        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=15) as executor:
            tasks = [loop.run_in_executor(executor, process_item, item) for item in pool]
            for coro in asyncio.as_completed(tasks):
                result = await coro
                yield json.dumps(result, default=str) + "\n"

    @staticmethod
    def get_loss_recovery_pool(user_id: int) -> List[dict]:
        db = SessionLocal()
        pool = []
        try:
            # Equity Holdings
            eq_rows = db.execute(text(
                "SELECT symbol, quantity, avg_buy_price, first_buy_date "
                "FROM holdings "
                "WHERE user_id = :uid AND segment = 'EQ' AND quantity > 0"
            ), {"uid": user_id}).fetchall()
            
            for r in eq_rows:
                pool.append({
                    "symbol": r.symbol.strip().upper(),
                    "type": "EQUITY",
                    "quantity": float(r.quantity) if r.quantity else 0.0,
                    "avg_buy": float(r.avg_buy_price) if r.avg_buy_price else 0.0,
                    "first_buy_date": str(r.first_buy_date)[:10] if r.first_buy_date else None
                })
                
            # F&O Open Positions
            fno_rows = db.execute(text(
                "SELECT underlying, symbol, instrument_type, open_qty, avg_price, expiry_date, strike_price "
                "FROM fno_open_positions "
                "WHERE user_id = :uid AND ABS(open_qty) > 0"
            ), {"uid": user_id}).fetchall()
            
            if fno_rows:
                for r in fno_rows:
                    pool.append({
                        "symbol": r.underlying.strip().upper(),
                        "fno_symbol": r.symbol.strip().upper(),
                        "strike_price": float(r.strike_price) if r.strike_price else 0.0,
                        "type": f"FNO_{r.instrument_type}",
                        "quantity": float(r.open_qty) if r.open_qty else 0.0,
                        "avg_buy": float(r.avg_price) if r.avg_price else 0.0,
                        "expiry_date": str(r.expiry_date) if r.expiry_date else None
                    })
            else:
                from backend.routers.fno_positions import _compute_from_transactions
                computed = _compute_from_transactions(user_id, db)
                for p in computed:
                    if abs(float(p.get("open_qty", 0))) > 0.001:
                        pool.append({
                            "symbol": p.get("underlying", "").strip().upper(),
                            "fno_symbol": p.get("symbol", "").strip().upper(),
                            "strike_price": float(p.get("strike_price", 0.0)),
                            "type": f"FNO_{p.get('instrument_type', '')}",
                            "quantity": float(p.get("open_qty", 0.0)),
                            "avg_buy": float(p.get("avg_price", 0.0)),
                            "expiry_date": str(p.get("expiry_date")) if p.get("expiry_date") else None
                        })
                        
            return pool
        finally:
            db.close()
            
        return pool

    @staticmethod
    def process_loss_recovery(user_id: int, weights: dict = None, lookbacks: dict = None, mock_pool: List[dict] = None) -> List[dict]:
        weights = weights or {}
        lookbacks = lookbacks or {}
        from backend.services.engine_price_fetch import fetch_current_prices, fetch_fno_prices
        import pandas as pd
        
        if mock_pool is not None:
            pool = mock_pool
        else:
            pool = LossRecoveryService.get_loss_recovery_pool(user_id)
            
        if not pool: return []
        
        eq_symbols_to_fetch = set()
        fno_rows = []
        for p in pool:
            if p["type"] == "EQUITY":
                eq_symbols_to_fetch.add(p["symbol"])
            else:
                eq_symbols_to_fetch.add(p["symbol"])
                fno_rows.append({
                    "underlying": p["symbol"],
                    "instrument_type": p["type"].replace("FNO_", ""),
                    "expiry_date": p["expiry_date"],
                    "strike_price": p.get("strike_price", 0)
                })
                
        current_prices = fetch_current_prices(list(eq_symbols_to_fetch))
        
        fno_prices = {}
        if fno_rows:
            op_df = pd.DataFrame(fno_rows)
            fno_prices = fetch_fno_prices(op_df)
        from backend.services.analysis_service import get_momentum_score
        from backend.services.ce_pe_service import get_smart_option_info
        
        master_data = _get_master_data()
        
        pool_symbols = [p["symbol"] for p in pool]
        try:
            from backend.services.corp_actions_service import get_upcoming_events_map_for_symbols
            ca_events_map = get_upcoming_events_map_for_symbols(pool_symbols, days=30)
        except Exception:
            ca_events_map = {}
            
        results = []
        
        for item in pool:
            sym = item["symbol"]
            qty = item["quantity"]
            avg_buy = item["avg_buy"]
            pos_type = item["type"]
            
            underlying_ltp = current_prices.get(sym, 0)
            if underlying_ltp == 0: continue
            
            if pos_type == "EQUITY":
                ltp = underlying_ltp
                unrealized_pnl = (ltp - avg_buy) * qty
            else:
                itype = pos_type.replace("FNO_", "")
                expiry = item.get("expiry_date", "")
                strike = float(item.get("strike_price", 0))
                fno_key = (sym.strip().upper(), itype, str(expiry)[:10], strike)
                ltp = fno_prices.get(fno_key, 0)
                if ltp == 0:
                    ltp = underlying_ltp
                if ltp == 0: continue
                multiplier = 1 if qty > 0 else -1
                unrealized_pnl = (ltp - avg_buy) * abs(qty) * multiplier
                
            # True signed percentage that works for both longs and shorts
            if avg_buy != 0 and qty != 0:
                loss_pct = (unrealized_pnl / (avg_buy * abs(qty))) * 100
            else:
                loss_pct = 0.0
                
            # Sanity Gate 1 (Loss Gate): unrealized P&L < min_loss INR
            loss_threshold = -1 * abs(float(lookbacks.get("min_loss", 5000.0)))
            if unrealized_pnl >= loss_threshold:
                continue
                
            # Calculate holding days or days to expiry
            holding_days = 0
            days_to_expiry = 0
            if pos_type == "EQUITY" and item.get("first_buy_date"):
                try:
                    buy_date = date.fromisoformat(item["first_buy_date"])
                    holding_days = (date.today() - buy_date).days
                except:
                    pass
            elif pos_type != "EQUITY":
                if item.get("expiry_date"):
                    try:
                        exp_date = date.fromisoformat(item["expiry_date"][:10])
                        days_to_expiry = (exp_date - date.today()).days
                    except:
                        pass
                
                # F&O Holding days query
                try:
                    db_holding = SessionLocal()
                    try:
                        expiry = item.get("expiry_date")
                        itype = pos_type.replace("FNO_", "")
                        
                        # Ensure strike matches exactly using ABS < 0.1 for float comparison
                        result = db_holding.execute(text("""
                            SELECT MIN(trade_date) as first_trade_date
                            FROM fno_transactions
                            WHERE user_id = :uid
                              AND underlying = :und
                              AND instrument_type = :itype
                              AND expiry_date = :exp
                              AND ABS(strike_price - :strike) < 0.1
                        """), {
                            "uid": user_id,
                            "und": sym,
                            "itype": itype,
                            "exp": expiry,
                            "strike": item.get("strike_price", 0)
                        }).first()
                        
                        if result and result.first_trade_date:
                            buy_date = date.fromisoformat(str(result.first_trade_date)[:10])
                            holding_days = (date.today() - buy_date).days
                    finally:
                        db_holding.close()
                except Exception as e:
                    logger.debug(f"Could not fetch F&O holding days for {sym}: {e}")
                    
            # Skip equity if holding days is less than the configured minimum
            min_days = int(lookbacks.get("min_days", 30))
            if holding_days < min_days and pos_type == "EQUITY":
                continue
                
            # Fetch technicals & options data using the underlying symbol
            sym_meta = master_data.get(sym, {})
            has_fno = sym_meta.get("lot_size", 0) > 0
            lot_size = sym_meta.get("lot_size", 0)
            scrip_code = sym_meta.get("scrip_code")
            
            momentum = get_momentum_score(sym, 14, scrip_code=scrip_code) if scrip_code else {}
            rsi = momentum.get("rsi", 50.0)
            
            iv = 0.0
            opt_pe = {}
            opt_ce = {}
            risk_level = lookbacks.get("risk_level", "moderate")
            if has_fno:
                try:
                    opt_pe = get_smart_option_info(sym, underlying_ltp, "SELL_PE", risk_level=risk_level) or {}
                    opt_ce = get_smart_option_info(sym, underlying_ltp, "SELL_CE", risk_level=risk_level) or {}
                    
                    # Update lot size if found in option chain
                    if opt_pe.get("lot_size"): lot_size = opt_pe["lot_size"]
                    elif opt_ce.get("lot_size"): lot_size = opt_ce["lot_size"]
                    
                    # Use PE IV if available, else CE IV
                    iv = opt_pe.get("iv", opt_ce.get("iv", 0.0))
                except Exception as e:
                    logger.error(f"Option fetch error for {sym}: {e}")
                
            # Strategic Decision Matrix Configs
            cutoff_pct = -1 * abs(float(weights.get("loss_cutoff_pct", 25.0)))
            repair_iv = float(weights.get("repair_iv", 40.0))

            # Check for upcoming corporate actions
            sym_events = ca_events_map.get(sym, [])
            ca_alert = "—"
            has_earnings_soon = False
            earnings_days_left = 999
            buyback_price = 0.0
            div_per_share = 0.0
            div_cash_recovery = 0.0

            for ev in sym_events:
                etype = str(ev.get("event_type", "")).upper()
                d_left = ev.get("days_left", 999)
                if etype == "RESULTS" and d_left <= 7:
                    has_earnings_soon = True
                    earnings_days_left = min(earnings_days_left, d_left)
                    ca_alert = ev.get("badge") or f"⚠️ Results in {d_left}d"
                elif etype == "BUYBACK":
                    bb_p = float(ev.get("buyback_price", 0) or 0)
                    if bb_p > underlying_ltp:
                        buyback_price = bb_p
                        ca_alert = ev.get("badge") or f"🎯 Buyback @ ₹{bb_p:,.2f}"
                elif etype == "DIVIDEND" and ev.get("dividend_amount", 0) > 0 and d_left <= 30:
                    div_per_share = float(ev.get("dividend_amount", 0))
                    if pos_type == "EQUITY" and qty > 0:
                        div_cash_recovery = div_per_share * qty
                    if ca_alert == "—":
                        ca_alert = ev.get("badge") or f"💰 Div ₹{div_per_share:.2f}"
            
            verdict = "HOLD"
            action = "No action today."
            why = "Moderate loss, neutral conditions."
            is_covered = True
            
            if pos_type == "EQUITY":
                if buyback_price > 0:
                    verdict = "TENDER_BUYBACK"
                    action = f"Tender in Buyback @ ₹{buyback_price:,.2f}"
                    why = f"Company buyback offer @ ₹{buyback_price:,.2f} is higher than CMP ₹{ltp:,.2f}. Tender to recover capital without taking market loss."
                elif has_earnings_soon:
                    verdict = "PAUSE_REPAIR"
                    action = f"Freeze repair — Results in {earnings_days_left}d"
                    why = f"Results due in {earnings_days_left}d. Elevated IV is event-driven; do not sell options before earnings. Re-evaluate post-results."
                elif loss_pct <= cutoff_pct and holding_days > min_days:
                    verdict = "SQUARE_OFF"
                    action = f"Sell shares @ {round(ltp, 4)}"
                    why = f"Loss >{abs(cutoff_pct)}% & held >{min_days} days. Exit now."
                elif (
                    loss_pct > -15.0
                    and has_fno
                    and opt_ce.get("premium", 0) > 0
                    and opt_ce.get("lot_size", 0) > 0
                    and opt_ce.get("expiry") not in ("-", "--", "", None)
                ):
                    verdict = "SELL_CE"
                    holding_qty = float(item.get("quantity", 0) or 0)
                    lot_sz = opt_ce.get("lot_size", 0)
                    if holding_qty >= lot_sz and lot_sz > 0:
                        action = f"🛡️ Covered: Sell CE {opt_ce['strike']} ({opt_ce['expiry']}) @ ₹{opt_ce['premium']}"
                        why = f"Small loss, low IV – write a covered call against your {int(holding_qty)} shares."
                        is_covered = True
                    elif holding_qty > 0:
                        action = f"⚠️ Partial Cover ({int(holding_qty)}/{lot_sz} shs): Sell CE {opt_ce['strike']} ({opt_ce['expiry']}) @ ₹{opt_ce['premium']}"
                        why = f"Small loss, low IV. ⚠️ Warning: You only hold {int(holding_qty)} shares (lot size is {lot_sz}). The remaining {lot_sz - int(holding_qty)} shares are naked!"
                        is_covered = False
                    else:
                        action = f"⚠️ NAKED CE: Sell CE {opt_ce['strike']} ({opt_ce['expiry']}) @ ₹{opt_ce['premium']}"
                        why = f"Small loss, low IV. ⚠️ Warning: You do NOT hold {sym} stock or future to cover this call (Naked CE)!"
                        is_covered = False
                elif (
                    rsi < 30
                    and iv >= repair_iv
                    and has_fno
                    and opt_pe.get("premium", 0) > 0
                    and opt_pe.get("lot_size", 0) > 0
                    and opt_pe.get("expiry") not in ("-", "--", "", None)
                ):
                    verdict = "SELL_PE"
                    action = f"Sell PE {opt_pe['strike']} ({opt_pe['expiry']}) @ ₹{opt_pe['premium']}"
                    why = f"Deeply oversold (RSI {round(rsi)}) + High IV ({iv}%)."
                elif not has_fno and loss_pct <= cutoff_pct:
                    verdict = "SQUARE_OFF"
                    action = f"Sell shares @ {round(ltp, 4)}"
                    why = f"Deep loss >{abs(cutoff_pct)}%. No F&O to repair. Cut."
            else:
                if days_to_expiry <= 5:
                    verdict = "SQUARE_OFF"
                    action = f"Close F&O @ {round(ltp, 4)}"
                    why = f"Expiring in {days_to_expiry} days. Don't risk a losing position to expiry."
                elif has_earnings_soon:
                    verdict = "PAUSE_REPAIR"
                    action = f"Freeze repair — Results in {earnings_days_left}d"
                    why = f"Results due in {earnings_days_left}d. Binary gap risk on losing derivative. Re-evaluate post-results."
                elif (
                    rsi < 30
                    and iv >= repair_iv
                    and opt_pe.get("premium", 0) > 0
                    and opt_pe.get("lot_size", 0) > 0
                    and opt_pe.get("expiry") not in ("-", "--", "", None)
                ):
                    verdict = "SELL_PE"
                    action = f"Sell PE {opt_pe['strike']} ({opt_pe['expiry']}) @ ₹{opt_pe['premium']}"
                    why = f"Deeply oversold (RSI {round(rsi)}) + High IV ({iv}%). Create a strangle."
                elif (
                    rsi > 70
                    and iv >= repair_iv
                    and opt_ce.get("premium", 0) > 0
                    and opt_ce.get("lot_size", 0) > 0
                    and opt_ce.get("expiry") not in ("-", "--", "", None)
                ):
                    verdict = "SELL_CE"
                    lot_sz = opt_ce.get("lot_size", 0)
                    cov_eq = 0.0
                    cov_fut = 0.0
                    try:
                        db_cov = SessionLocal()
                        cov_eq = float(db_cov.execute(text("SELECT COALESCE(SUM(quantity), 0) FROM holdings WHERE user_id = :uid AND UPPER(symbol) = :sym AND quantity > 0"), {"uid": user_id, "sym": sym}).scalar() or 0.0)
                        cov_fut = float(db_cov.execute(text("SELECT COALESCE(SUM(open_qty), 0) FROM fno_open_positions WHERE user_id = :uid AND UPPER(underlying) = :sym AND instrument_type = 'FUT' AND open_qty > 0 AND (expiry_date IS NULL OR expiry_date >= CURDATE())"), {"uid": user_id, "sym": sym}).scalar() or 0.0)
                        db_cov.close()
                    except Exception:
                        pass
                    
                    if cov_fut > 0:
                        action = f"🛡️ Covered (Long Fut): Sell CE {opt_ce['strike']} ({opt_ce['expiry']}) @ ₹{opt_ce['premium']}"
                        why = f"Deeply overbought (RSI {round(rsi)}) + High IV ({iv}%). Covered by long future."
                        is_covered = True
                    elif cov_eq >= lot_sz and lot_sz > 0:
                        action = f"🛡️ Covered (Stock): Sell CE {opt_ce['strike']} ({opt_ce['expiry']}) @ ₹{opt_ce['premium']}"
                        why = f"Deeply overbought (RSI {round(rsi)}) + High IV ({iv}%). Covered by {int(cov_eq)} equity shares."
                        is_covered = True
                    elif cov_eq > 0:
                        action = f"⚠️ Partial Cover ({int(cov_eq)}/{lot_sz} shs): Sell CE {opt_ce['strike']} ({opt_ce['expiry']}) @ ₹{opt_ce['premium']}"
                        why = f"Deeply overbought + High IV. ⚠️ Warning: You only hold {int(cov_eq)} shares vs {lot_sz} lot size. Naked call risk on shortfall!"
                        is_covered = False
                    else:
                        action = f"⚠️ NAKED CE: Sell CE {opt_ce['strike']} ({opt_ce['expiry']}) @ ₹{opt_ce['premium']}"
                        why = f"Deeply overbought (RSI {round(rsi)}) + High IV ({iv}%). ⚠️ Warning: You do NOT own {sym} stock or a long future! This is an UNCOVERED / NAKED CALL with unlimited risk."
                        is_covered = False
                else:
                    verdict = "SQUARE_OFF"
                    action = f"Close F&O @ {round(ltp, 4)}"
                    why = f"Losing F&O position with no clear repair setup. Cut losses."

            if div_cash_recovery > 0 and pos_type == "EQUITY":
                why += f" (💰 Expected Div: ₹{div_per_share}/sh · +₹{div_cash_recovery:,.2f} bank credit)"
            
            # Formatting outputs
            loss_pct_str = f"{round(loss_pct, 1)}%"
            iv_str = f"{iv}%" if has_fno and iv > 0 else "—"
            rsi_str = round(rsi) if scrip_code else "—"
            
            # For FNO, prefer showing the specific contract symbol
            display_symbol = item["fno_symbol"] if pos_type != "EQUITY" else sym
            
            recovery_score = 0.0
            total_income = 0
            if verdict == "SELL_PE":
                if opt_pe.get("lot_size"):
                    lot_size = int(opt_pe["lot_size"])
                if opt_pe.get("premium", 0) > 0 and lot_size > 0:
                    total_income = opt_pe["premium"] * lot_size
                    recovery_score = min(100.0, (total_income / abs(unrealized_pnl)) * 100) if unrealized_pnl != 0 else 0
            elif verdict == "SELL_CE":
                if opt_ce.get("lot_size"):
                    lot_size = int(opt_ce["lot_size"])
                if opt_ce.get("premium", 0) > 0 and lot_size > 0:
                    total_income = opt_ce["premium"] * lot_size
                    recovery_score = min(100.0, (total_income / abs(unrealized_pnl)) * 100) if unrealized_pnl != 0 else 0
            
            strike_val = opt_ce.get("strike") if verdict == "SELL_CE" else (opt_pe.get("strike") if verdict == "SELL_PE" else 0.0)
            premium_val = opt_ce.get("premium") if verdict == "SELL_CE" else (opt_pe.get("premium") if verdict == "SELL_PE" else 0.0)
            expiry_val = opt_ce.get("expiry") if verdict == "SELL_CE" else (opt_pe.get("expiry") if verdict == "SELL_PE" else None)

            conf_val = recovery_score if recovery_score > 0 else (60.0 if verdict in ("SELL_PE", "SELL_CE", "SQUARE_OFF") else 40.0)

            results.append({
                "symbol": display_symbol,
                "type": pos_type,
                "ltp": round(ltp, 4),
                "avg_buy": round(avg_buy, 4),
                "pnl": round(unrealized_pnl, 4),
                "loss_pct": loss_pct_str,
                "holding_days": holding_days,
                "rsi": rsi_str,
                "iv": iv_str,
                "verdict": verdict,
                "strike": strike_val,
                "premium": premium_val,
                "expiry": expiry_val,
                "actionable_output": action,
                "repair_math": why,
                "ca_alert": ca_alert,
                "recovery_score": round(recovery_score, 1),
                "confidence_score": round(conf_val, 1),
                "confidence": round(conf_val, 1),
                "total_income": total_income,
                "lot_size": lot_size,
                "is_covered": is_covered if verdict == "SELL_CE" else True
            })
                    
        # Sort by worst loss first
        return sorted(results, key=lambda x: x["pnl"])

loss_recovery_service = LossRecoveryService()
