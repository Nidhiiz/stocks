"""
signal_generator_service.py
===========================
Tier 1: Services - The Central Brain
Runs the 4-conditions and 8-step Greeks screener.
Outputs a unified 50-field JSON "Analyst Report".
Replaces: ce_pe_service.py, covered_call_service.py, suggestion_engine.py, ce_pe_screener.py
"""

import math
from typing import List, Dict
import logging
from datetime import date, datetime
from collections import defaultdict
from backend.database import SessionLocal
from sqlalchemy import text

from backend.services.market_data_service import market_data
from backend.services.portfolio_service import portfolio_service

logger = logging.getLogger(__name__)

class SignalGeneratorService:
    @staticmethod
    def _safe(v) -> float:
        if v is None: return 0.0
        try:
            f = float(v)
            return 0.0 if (math.isnan(f) or math.isinf(f)) else f
        except:
            return 0.0

    @staticmethod
    def _pct(val, ref):
        val, ref = SignalGeneratorService._safe(val), SignalGeneratorService._safe(ref)
        if ref > 0 and val > 0:
            return round((val - ref) / ref * 100, 2)
        return None

    @staticmethod
    def _compute_iv_bs(spot: float, strike: float, premium: float, expiry_str: str, is_call: bool, r: float = 0.07) -> float:
        # Fallback Black-Scholes IV calculation
        try:
            if not all([spot>0, strike>0, premium>0]): return None
            exp_dt = None
            for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y"):
                try:
                    exp_dt = datetime.strptime(expiry_str[:10].strip(), fmt).date()
                    break
                except: pass
            if not exp_dt: return None
            days = max((exp_dt - date.today()).days, 1)
            T = days / 365.0
            
            # Simple binary search for IV
            low, high = 0.001, 3.0
            for _ in range(30):
                sigma = (low + high) / 2
                d1 = (math.log(spot/strike) + (r + 0.5 * sigma**2)*T) / (sigma * math.sqrt(T))
                d2 = d1 - sigma * math.sqrt(T)
                
                def _ncdf(x): return 0.5 * math.erfc(-x / math.sqrt(2))
                
                if is_call:
                    price = spot * _ncdf(d1) - strike * math.exp(-r*T) * _ncdf(d2)
                else:
                    price = strike * math.exp(-r*T) * _ncdf(-d2) - spot * _ncdf(-d1)
                    
                if price > premium:
                    high = sigma
                else:
                    low = sigma
            return round(sigma * 100, 2)
        except:
            return None

    @staticmethod
    def _check_profit(avg_buy: float, spot: float) -> dict:
        if avg_buy <= 0 or spot <= 0: return {"status": "⚠️ FAIL", "message": "Missing price", "pct": 0}
        pct = ((spot - avg_buy) / avg_buy) * 100
        if pct > 0: return {"status": "✅ PASS", "message": f"In profit (+{pct:.1f}%)", "pct": round(pct,2)}
        return {"status": "⚠️ FAIL", "message": f"In loss ({pct:.1f}%)", "pct": round(pct,2)}

    @staticmethod
    def _check_market(spot: float, highs: list) -> dict:
        valid_highs = [h for h in highs if h and h > 0]
        if spot <= 0 or not valid_highs: return {"status": "⚠️ FAIL", "message": "Missing data", "pct": 0}
        closest_pct = min(((h - spot)/h)*100 for h in valid_highs)
        if closest_pct <= 5: return {"status": "✅ PASS", "message": f"Near high ({100-closest_pct:.1f}%)", "pct": round(closest_pct,2)}
        return {"status": "⚠️ FAIL", "message": f"Below high ({closest_pct:.1f}%)", "pct": round(closest_pct,2)}

    @staticmethod
    def _check_seasonal(symbol: str, scrip_code: int) -> dict:
        if not scrip_code: return {"status": "✅ READY", "message": "No seasonal data"}
        try:
            seasonal = market_data.get_seasonal_pattern(scrip_code)
            rank = seasonal.get("current_month_rank", "neutral")
            if rank == "best": return {"status": "⏸️ WAIT", "message": "Best seasonal month. WAIT."}
            if rank == "worst": return {"status": "✅ READY", "message": "Worst seasonal month. READY."}
            return {"status": "✅ READY", "message": "Neutral seasonal month."}
        except:
            return {"status": "✅ READY", "message": "Seasonal check error"}

    @staticmethod
    def _check_lot_size(eq_qty: float, lot_size: int) -> dict:
        if not lot_size or lot_size <= 0:
            return {"status": "⚠️ FAIL", "message": "No F&O", "lots": 0}
        lots = int(eq_qty // lot_size)
        if lots >= 1: return {"status": "✅ PASS", "message": f"Have {lots} lots", "lots": lots}
        return {"status": "⚠️ FAIL", "message": f"Insufficient qty ({eq_qty} < {lot_size})", "lots": 0}

    @staticmethod
    def get_analyst_report(user_id: int) -> List[dict]:
        holdings = portfolio_service.get_fno_eligible_holdings(user_id)
        
        # Also fetch wishlist items
        import backend.services.wishlist_service as wishlist_service
        wishlist = wishlist_service.get_wishlist(user_id)
        
        holding_syms = {str(h.get("canonical_symbol", h.get("symbol", ""))).upper() for h in holdings}
        for w in wishlist:
            sym = str(w.get("canonical_symbol", w.get("symbol", ""))).upper()
            if sym and sym not in holding_syms:
                holdings.append({
                    "symbol": sym,
                    "canonical_symbol": sym,
                    "quantity": 0,
                    "avg_buy_price": 0,
                    "total_invested": 0,
                    "lot_size": 0
                })

        if not holdings: return []
        
        canonicals = [h["canonical_symbol"] for h in holdings if h.get("canonical_symbol")]
        spot_map = market_data.get_current_prices(canonicals)
        short_options = portfolio_service.get_existing_short_options(user_id)

        # Get scrip codes for seasonal data and lot sizes
        db = SessionLocal()
        scrip_map = {}
        lot_map = {}
        try:
            rows = db.execute(text("SELECT UPPER(symbol_root) as sym, MAX(scrip_code) as scrip_code FROM scrip_master_cache GROUP BY symbol_root")).fetchall()
            for r in rows:
                scrip_map[r.sym] = r.scrip_code
            from backend.services.scrip_master_db import get_lot_sizes_batch
            batch_lots = get_lot_sizes_batch(canonicals, min_dte_days=0)
            for sym_k, (lot_val, _) in batch_lots.items():
                if lot_val > 0:
                    lot_map[sym_k] = int(lot_val)
        except Exception as e:
            logger.error(f"DB error getting scrip codes: {e}")
        finally:
            db.close()
        
        cache_ohlc = {}
        cache_opt = {}
        token_map = {}

        for h in holdings:
            can = str(h.get("canonical_symbol", "")).upper()
            if not can: continue
            
            scrip = scrip_map.get(can)
            if can not in cache_ohlc and scrip:
                cache_ohlc[can] = market_data.get_price_levels(scrip)
            
            if can not in cache_opt:
                info = market_data.get_option_chain_info(can)
                cache_opt[can] = info or {}
                if info:
                    if info.get("ce_token"): token_map[f"og{info['ce_token']}"] = (can, "call")
                    if info.get("pe_token"): token_map[f"og{info['pe_token']}"] = (can, "put")

        iv_results = market_data.fetch_greeks_iv(token_map) if token_map else {}
        
        results = []
        for h in holdings:
            can = str(h.get("canonical_symbol", "")).upper()
            if not can: continue
            
            qty = float(h.get("quantity", 0))
            avg = SignalGeneratorService._safe(h.get("avg_buy_price"))
            lot = int(h.get("lot_size", 0))
            if lot == 0: lot = int(lot_map.get(can, 0))
            ohlc = cache_ohlc.get(can, {})
            spot = spot_map.get(can, 0)
            if spot <= 0: spot = SignalGeneratorService._safe(ohlc.get("ltp"))
            if spot <= 0: continue
            
            high_52w = SignalGeneratorService._safe(ohlc.get("high_52w"))
            high_6m = SignalGeneratorService._safe(ohlc.get("high_6m"))
            high_3m = SignalGeneratorService._safe(ohlc.get("high_3m"))
            high_1m = SignalGeneratorService._safe(ohlc.get("high_1m"))
            
            p_check = SignalGeneratorService._check_profit(avg, spot)
            m_check = SignalGeneratorService._check_market(spot, [high_52w, high_6m, high_3m, high_1m])
            s_check = SignalGeneratorService._check_seasonal(can, scrip_map.get(can))
            l_check = SignalGeneratorService._check_lot_size(qty, lot)
            
            pass_count = sum(1 for c in [p_check, m_check, s_check, l_check] if c["status"].startswith("✅"))
            wait_count = sum(1 for c in [p_check, m_check, s_check, l_check] if c["status"].startswith("⏸️"))
            
            has_fno = bool(cache_opt.get(can))
            
            if qty <= 0:
                if has_fno:
                    signal = "SELL_PE"
                    reason = "No holding — sell PE to enter at a discount."
                    confidence = "HIGH"
                else:
                    signal = "NEUTRAL"
                    reason = "No holding, and no F&O available."
                    confidence = "LOW"
            elif p_check["status"].startswith("⚠️"):
                if has_fno:
                    signal = "SELL_PE"
                    reason = "Holding in loss. Sell PE to generate income."
                    confidence = "MEDIUM"
                else:
                    signal = "NEUTRAL"
                    reason = "Holding in loss, but no F&O available."
                    confidence = "LOW"
            elif l_check["status"].startswith("⚠️"):
                signal = "NEUTRAL"
                reason = l_check["message"]
                confidence = "LOW"
            elif wait_count > 0:
                signal = "NEUTRAL"
                reason = s_check["message"]
                confidence = "MEDIUM"
            elif pass_count >= 3:
                signal = "SELL_CE"
                reason = "Favorable conditions. Write covered call."
                confidence = "HIGH"
            else:
                signal = "NEUTRAL"
                reason = "Conditions not fully met."
                confidence = "LOW"

            opt_info = cache_opt.get(can, {})
            iv_data = iv_results.get(can, {})
            
            call_strike = SignalGeneratorService._safe(opt_info.get("ce_strike"))
            call_premium = SignalGeneratorService._safe(opt_info.get("ce_premium"))
            expiry_raw = opt_info.get("expiry_readable", "—")
            call_iv = iv_data.get("call_iv")
            if call_iv is None and call_premium > 0 and call_strike > 0:
                call_iv = SignalGeneratorService._compute_iv_bs(spot, call_strike, call_premium, expiry_raw, True)

            put_strike = SignalGeneratorService._safe(opt_info.get("pe_strike"))
            put_premium = SignalGeneratorService._safe(opt_info.get("pe_premium"))
            put_iv = iv_data.get("put_iv")
            if put_iv is None and put_premium > 0 and put_strike > 0:
                put_iv = SignalGeneratorService._compute_iv_bs(spot, put_strike, put_premium, expiry_raw, False)

            def _fmt_pos(pos_dict):
                if not pos_dict: return "—"
                arr = pos_dict if isinstance(pos_dict, list) else [pos_dict]
                return " | ".join(f"{p.get('strike','')} (qty {p.get('qty','')})" for p in arr if p)

            pos = short_options.get(can, {})
            
            row = {
                "symbol": h.get("symbol", ""),
                "canonical_symbol": can,
                "spot_price": spot,
                "quantity": qty,
                "avg_buy_price": avg,
                "unrealized_pnl": round((spot - avg) * qty, 2),
                "lots_held": l_check.get("lots", 0),
                "lot_size": lot,
                
                "high_52w": high_52w,
                "pct_52w_high": SignalGeneratorService._pct(spot, high_52w),
                "high_6m": high_6m,
                "pct_6m_high": SignalGeneratorService._pct(spot, high_6m),
                "high_3m": high_3m,
                "pct_3m_high": SignalGeneratorService._pct(spot, high_3m),
                "high_1m": high_1m,
                "pct_1m_high": SignalGeneratorService._pct(spot, high_1m),
                
                "signal": signal,
                "reason": reason,
                "confidence": confidence,
                
                "nearest_expiry": expiry_raw,
                "ce_strike": call_strike,
                "ce_premium": call_premium,
                "ce_iv": call_iv,
                "pe_strike": put_strike,
                "pe_premium": put_premium,
                "pe_iv": put_iv,
                
                "existing_ce": _fmt_pos(pos.get("CE", [])),
                "existing_pe": _fmt_pos(pos.get("PE", [])),
                "ce_positions": pos.get("CE", []),
                "pe_positions": pos.get("PE", []),
                
                "condition_profit": p_check["message"],
                "condition_market": m_check["message"],
                "condition_seasonal": s_check["message"],
                "condition_lot": l_check["message"],
            }
            results.append(row)
        return results

signal_generator = SignalGeneratorService()
