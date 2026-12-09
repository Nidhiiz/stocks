"""
screener_service.py
Tier 1: Backend screening engine
Unified Data Pipeline for Buy/Sell setups.
"""

import logging
from typing import List, Dict
import concurrent.futures
from sqlalchemy import text
from backend.database import SessionLocal
import backend.services.analysis_service as analysis_service
from backend.services.engine_price_fetch import fetch_current_prices

logger = logging.getLogger(__name__)

def _safe(v, default=0.0) -> float:
    try:
        f = float(v)
        return default if (str(f) == 'nan' or str(f) == 'inf' or str(f) == '-inf') else f
    except Exception:
        return default

class ScreenerService:

    async def stream_screened_stocks(self, user_id: int = 0, weights: dict = None, lookbacks: dict = None):
        import json
        import asyncio
        from concurrent.futures import ThreadPoolExecutor
        from datetime import datetime
        
        pool = self.get_screener_pool(user_id)
        symbols = [p["symbol"] for p in pool]
        current_prices = fetch_current_prices(symbols)
            
        yield json.dumps({
            "type": "init",
            "pool_size": len(pool),
            "generated_at": datetime.now().isoformat(timespec="seconds")
        }) + "\n"
        
        def process_item(item):
            try:
                sym = item.get("symbol")
                scrip_code = item.get("scrip_code")
                ltp = _safe(current_prices.get(sym, 0.0))
                if ltp <= 0:
                    prices = fetch_current_prices([sym])
                    ltp = _safe(prices.get(sym, 0.0))
                if ltp <= 0:
                    return {"type": "skipped"}
                res = self._analyze_symbol(sym, scrip_code, ltp, weights, lookbacks)
                if res:
                    return {"type": "row", "data": res}
                else:
                    return {"type": "skipped"}
            except Exception as e:
                logger.error(f"Screener worker error on {item.get('symbol')}: {e}")
                return {"type": "skipped"}

        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=20) as executor:
            tasks = [loop.run_in_executor(executor, process_item, item) for item in pool]
            for coro in asyncio.as_completed(tasks):
                result = await coro
                yield json.dumps(result, default=str) + "\n"

    @staticmethod
    def get_screener_pool(user_id: int) -> List[dict]:
        """Scans previously traded stocks + wishlist — NOT the full F&O universe."""
        if not user_id:
            return []
        db = SessionLocal()
        pool = []
        try:
            rows = db.execute(text("""
                SELECT UPPER(smc.symbol_root) as sym, MAX(smc.scrip_code) as scrip_code 
                FROM scrip_master_cache smc
                JOIN (
                    SELECT DISTINCT UPPER(COALESCE(smm.canonical_symbol, t.symbol)) as canonical
                    FROM (
                        SELECT symbol FROM holdings WHERE user_id = :uid AND quantity > 0
                        UNION
                        SELECT symbol FROM transactions WHERE user_id = :uid
                        UNION
                        SELECT underlying as symbol FROM fno_open_positions WHERE user_id = :uid AND ABS(open_qty) > 0.001
                        UNION
                        SELECT underlying as symbol FROM fno_transactions WHERE user_id = :uid
                        UNION
                        SELECT symbol FROM wishlists WHERE user_id = :uid
                    ) t
                    LEFT JOIN user_stock_symbol_mapping usm ON usm.user_id = :uid AND usm.symbol = t.symbol
                    LEFT JOIN stock_master_mapping smm ON smm.isin = usm.isin
                ) user_syms ON smc.symbol_root = user_syms.canonical
                WHERE smc.exch='N' AND smc.exch_type = 'C'
                GROUP BY smc.symbol_root
            """), {"uid": user_id}).fetchall()
            pool = [{"symbol": r.sym, "scrip_code": r.scrip_code} for r in rows if r.scrip_code]
        except Exception as e:
            logger.error(f"DB error getting screener pool: {e}")
        finally:
            db.close()
        return pool

    @staticmethod
    def _analyze_symbol(sym: str, scrip_code: int, ltp: float, weights: dict = None, lookbacks: dict = None) -> dict:
        weights = weights or {}
        lookbacks = lookbacks or {}
        try:
            rsi_period = lookbacks.get("rsi_period", 14) or 14
            momentum = analysis_service.get_momentum_score(sym, rsi_period, scrip_code=scrip_code) or {}
            levels = analysis_service.get_price_levels(scrip_code) or {}
            
            # Support/Resistance via pivot points
            sr = analysis_service.compute_support_resistance(scrip_code, 90) or {}
            supports = sr.get("supports") or [0, 0, 0]
            resistances = sr.get("resistances") or [0, 0, 0]
            pivot = sr.get("pivot") or 0
            
            avg_vol_20d = _safe(momentum.get("avg_vol_20d", 0))
                
            rsi = _safe(momentum.get("rsi", 50))
            macd_sig = momentum.get("macd_signal", "Neutral")
            
            high_52w = _safe(levels.get("high_52w", 0))
            low_52w = _safe(levels.get("low_52w", 0))
            
            vol_ratio = _safe(momentum.get("vol_ratio", 0.0))
            
            # Formatting volume for display
            vol_display = f"{avg_vol_20d/1000000:.1f}M" if avg_vol_20d >= 1000000 else f"{avg_vol_20d/1000:.0f}K"
            
            buy_score = 0
            sell_score = 0
            
            w_rsi = _safe(weights.get("rsi", 33)) / 100.0
            w_macd = _safe(weights.get("macd", 33)) / 100.0
            w_range = _safe(weights.get("range", 34)) / 100.0
            
            if rsi < 35:
                buy_score += w_rsi
            elif rsi > 75:
                sell_score += w_rsi
                
            if macd_sig in ("Bullish Crossover", "Bullish"):
                buy_score += w_macd
            elif macd_sig in ("Bearish Crossover", "Bearish"):
                sell_score += w_macd
                
            range_pct = 0.50
            if high_52w > 0 and low_52w > 0 and high_52w > low_52w:
                range_pct = (ltp - low_52w) / (high_52w - low_52w)
                
            range_score = ((range_pct - 0.50) * 2) * -1
            if range_score > 0:
                buy_score += (range_score * w_range)
            elif range_score < 0:
                sell_score += (abs(range_score) * w_range)
                
            # Final composite score (-100 to +100)
            final_score = round((buy_score - sell_score) * 100, 1)
            
            # Determine Signal (equity-focused)
            s1 = supports[0] if (supports and supports[0] > 0) else round(ltp * 0.95, 2)
            r1 = resistances[0] if (resistances and resistances[0] > 0) else round(ltp * 1.05, 2)
            p_val = pivot if pivot > 0 else round((s1 + r1 + ltp) / 3, 2)

            if final_score >= 60:
                signal = "STRONG BUY"
                action = f"Buy Equity @ ₹{ltp:,.2f}. Target ₹{r1:,.2f}. SL ₹{s1:,.2f}."
            elif final_score >= 25:
                signal = "BUY"
                action = f"Buy Equity @ ₹{ltp:,.2f}. Target ₹{r1:,.2f}. SL ₹{s1:,.2f}."
            elif final_score <= -60:
                signal = "STRONG SELL"
                action = f"Sell Equity. Support ₹{s1:,.2f}."
            elif final_score <= -25:
                signal = "SELL"
                action = f"Sell Equity. Support ₹{s1:,.2f}."
            else:
                signal = "NEUTRAL"
                action = "— (Monitor for breakout / consolidation)"

            range_pct_display = f"{round(range_pct * 100)}%"
                    
            res = {
                "symbol": sym,
                "ltp": ltp,
                "rsi": round(rsi, 1),
                "macd_signal": macd_sig,
                "avg_vol_20d": vol_display,
                "vol_ratio": f"{vol_ratio}x",
                "score": final_score,
                "confidence_score": abs(final_score),
                "confidence": abs(final_score),
                "signal": signal,
                "range_pct": range_pct_display,
                "action": action,
                "pivot": p_val,
                "support_1": s1,
                "resistance_1": r1,
            }
            return res
        except Exception as e:
            logger.error(f"Screener error for {sym}: {e}")
            return None

    @staticmethod
    def get_screened_stocks(user_id: int, weights: dict = None, lookbacks: dict = None, pool: list = None, **kwargs) -> List[dict]:
        weights = weights or {}
        lookbacks = lookbacks or {}
        if pool is None:
            pool = kwargs.get("mock_pool") or ScreenerService.get_screener_pool(user_id)
        symbols = [p["symbol"] for p in pool]
        
        # Batch fetch prices to speed things up
        current_prices = fetch_current_prices(symbols)
        
        results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=30) as executor:
            futures = {
                executor.submit(
                    ScreenerService._analyze_symbol, 
                    u["symbol"], 
                    u["scrip_code"],
                    _safe(current_prices.get(u["symbol"], 0)),
                    weights,
                    lookbacks
                ): u for u in pool if _safe(current_prices.get(u["symbol"], 0)) > 0
            }
            
            for future in concurrent.futures.as_completed(futures):
                res = future.result()
                if not res: continue
                results.append(res)
                    
        # Sort by absolute score descending so strongest signals are at the top (Buy or Sell)
        results.sort(key=lambda x: abs(x["score"]), reverse=True)
        return results[:50] # Return top 50 overall signals

screener_service = ScreenerService()
