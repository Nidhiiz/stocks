"""
market_data_service.py
======================
Tier 1: Services (Stateless Business Logic) - The Data Fetcher
Wraps all calls to 5paisa, NSE API, and Yahoo Finance.
Returns clean Python dictionaries (no UI formatting).
Aggregates logic from:
- nse_data_service.py
- price_service.py
- corp_actions_service.py
- analysis_service.py
- ce_pe_service.py
"""

from typing import Dict, List, Optional
import pandas as pd
from datetime import date, datetime
import logging

# We import the exact logic from the old files for now to maintain absolute compatibility, 
# as this acts as the new unified Facade.

from backend.services.price_service import fetch_current_prices, get_period_prices
from backend.services.analysis_service import (
    get_price_levels, 
    get_mmm_stats, 
    get_seasonal_pattern, 
    get_consecutive_trend, 
    get_momentum_score,
    get_iv_std_dev_bands,
    compute_implied_volatility
)
import re
from backend.auth_manager import get_client

def _get_5paisa_client(*args, **kwargs):
    try:
        return get_client()
    except Exception as e:
        logger.error(f"Error getting 5paisa client: {e}")
        return None

def get_atm_option_info(client, symbol, risk_level: str = "moderate"):
    """
    Fetch the nearest expiry and appropriate CE/PE strikes (OTM) for a symbol.

    risk_level controls how far OTM the suggested strike is:
      "conservative"  → 1.0σ below spot  (safe, thin premium)
      "moderate"      → 0.5σ below spot  (balanced premium) [default]
      "aggressive"    → 0.25σ below spot (near-ATM, fat premium, higher risk)
    """
    if not client:
        return None

    # Sigma multiplier per risk level
    _SIGMA_MAP = {"conservative": 1.0, "moderate": 0.5, "aggressive": 0.25}
    sigma_mult = _SIGMA_MAP.get(risk_level, 0.5)

    try:
        # Get spot price
        spot_prices = fetch_current_prices([symbol])
        spot = spot_prices.get(symbol)
        if not spot:
            return None
            
        # Get expiry
        exp_resp = client.get_expiry("N", symbol)
        if not exp_resp or exp_resp.get("Status") != 0:
            return None
            
        expiries = exp_resp.get("Expiry", [])
        if not expiries:
            return None
            
        # Parse the nearest expiry
        def _parse_expiry_ms(date_str):
            match = re.search(r'\d+', str(date_str))
            return int(match.group()) if match else None

        nearest_ts = None
        now_ts = datetime.now().timestamp() * 1000
        for exp_entry in expiries:
            ts = _parse_expiry_ms(exp_entry.get("ExpiryDate", ""))
            if ts:
                days_away = (ts - now_ts) / (1000 * 60 * 60 * 24)
                if days_away >= 7:
                    nearest_ts = ts
                    break
                    
        # Fallback if all expiries are < 7 days
        if not nearest_ts and expiries:
            nearest_ts = _parse_expiry_ms(expiries[-1].get("ExpiryDate", ""))
                
        if not nearest_ts:
            return None
            
        # Get Option Chain
        chain = client.get_option_chain("N", symbol, nearest_ts)
        opts = chain.get("Options") or chain.get("Data", []) if isinstance(chain, dict) else chain
        if not opts:
            return None
            
        # Filter for CE and PE, sort by strike
        ce_opts = []
        pe_opts = []
        for opt in opts:
            cp = opt.get("CPType") or opt.get("OptionType", "")
            if cp in ("C", "CE"):
                ce_opts.append(opt)
            elif cp in ("P", "PE"):
                pe_opts.append(opt)
                
        ce_opts.sort(key=lambda x: float(x.get("StrikeRate", 0)))
        pe_opts.sort(key=lambda x: float(x.get("StrikeRate", 0)))
        
        # Calculate DTE early for IV calculation
        exp_dt_obj = datetime.fromtimestamp(nearest_ts / 1000)
        exp_dt = exp_dt_obj.strftime("%Y-%m-%d")
        dte_days = max(1, (exp_dt_obj.date() - date.today()).days)
        
        # Default fallback: 3% OTM
        target_ce_strike = spot * 1.03
        target_pe_strike = spot * 0.97
        
        # Smart Strike Selection:
        # 1. Find ATM option → compute IV → get 1σ move
        # 2. Scale by sigma_mult (risk_level) so moderate/aggressive picks
        #    a strike closer to spot → fatter premium → higher income per lot
        atm_ce = min(ce_opts, key=lambda x: abs(float(x.get("StrikeRate", 0)) - spot), default=None)
        if atm_ce:
            atm_strike = float(atm_ce.get("StrikeRate", 0))
            atm_premium = float(atm_ce.get("CPLastRate") or atm_ce.get("LastRate") or 0)
            atm_iv = compute_implied_volatility(spot, atm_strike, atm_premium, dte_days, is_call=True)
            
            if atm_iv > 0:
                sd_bands = get_iv_std_dev_bands(spot, atm_iv, dte_days)
                one_sigma_move = sd_bands.get("1_sd_move", 0)
                if one_sigma_move > spot * 0.01:  # Only use if move > 1%
                    scaled_move = one_sigma_move * sigma_mult
                    target_ce_strike = spot + scaled_move
                    target_pe_strike = spot - scaled_move
        best_ce = None
        min_ce_diff = float("inf")
        for opt in ce_opts:
            strike = float(opt.get("StrikeRate", 0))
            if strike >= spot: # ensure it's OTM
                diff = abs(strike - target_ce_strike)
                if diff < min_ce_diff:
                    min_ce_diff = diff
                    best_ce = opt
                    
        best_pe = None
        min_pe_diff = float("inf")
        for opt in pe_opts:
            strike = float(opt.get("StrikeRate", 0))
            if strike <= spot: # ensure it's OTM
                diff = abs(strike - target_pe_strike)
                if diff < min_pe_diff:
                    min_pe_diff = diff
                    best_pe = opt
                    
        if not best_ce and ce_opts: best_ce = ce_opts[0]
        if not best_pe and pe_opts: best_pe = pe_opts[0]

        ce_premium = float(best_ce.get("CPLastRate") or best_ce.get("LastRate") or 0) if best_ce else 0
        ce_strike = float(best_ce.get("StrikeRate", 0)) if best_ce else 0
        ce_iv = compute_implied_volatility(spot, ce_strike, ce_premium, dte_days, is_call=True) if ce_premium > 0 else 0.0

        pe_premium = float(best_pe.get("CPLastRate") or best_pe.get("LastRate") or 0) if best_pe else 0
        pe_strike = float(best_pe.get("StrikeRate", 0)) if best_pe else 0
        pe_iv = compute_implied_volatility(spot, pe_strike, pe_premium, dte_days, is_call=False) if pe_premium > 0 else 0.0

        # Extract lot size — 5paisa uses "BoardLotQuantity"; fallback to other common field names
        def _lot(opt):
            if not opt:
                return 0
            for key in ("BoardLotQuantity", "LotSize", "lot_size", "Lotsize", "LOTSZ"):
                v = opt.get(key)
                if v:
                    try:
                        return int(float(v))
                    except Exception:
                        pass
            return 0

        lot_size = _lot(best_pe) or _lot(best_ce)
        if lot_size <= 0:
            try:
                from backend.services.scrip_master_db import get_lot_size_for_expiry
                lot_size, _ = get_lot_size_for_expiry(symbol, expiry_date=exp_dt)
            except Exception:
                lot_size = 0

        res = {
            "expiry_readable": exp_dt,
            "ce_strike": ce_strike,
            "ce_premium": ce_premium,
            "ce_token": best_ce.get("ScripCode", 0) if best_ce else 0,
            "ce_iv": ce_iv,
            "pe_strike": pe_strike,
            "pe_premium": pe_premium,
            "pe_token": best_pe.get("ScripCode", 0) if best_pe else 0,
            "pe_iv": pe_iv,
            "lot_size": lot_size,
            "risk_level": risk_level,

            "sigma_used": sigma_mult,
        }
        return res
    except Exception as e:
        logger.error(f"Error fetching option chain for {symbol}: {e}")
        return None

def fetch_iv_greeks_ws(*args, **kwargs):
    return {}

def _get_access_token(*args, **kwargs):
    return None

from backend.services.corp_actions_service import (
    fetch_nse_corp_actions,
    fetch_nse_buyback_price
)
from backend.services.nse_data_service import (
    _nse_get, 
    _get_session
)

logger = logging.getLogger(__name__)

class MarketDataService:
    """Unified service for all market data fetching operations."""

    @staticmethod
    def get_current_prices(symbols: List[str]) -> Dict[str, float]:
        """Fetch current spot prices for a list of symbols."""
        return fetch_current_prices(symbols)
        
    @staticmethod
    def get_period_prices(scrip_code: int, symbol: str) -> dict:
        """Fetch historical high/lows (1M, 3M, 6M, 52W)."""
        return get_period_prices(scrip_code, symbol)

    @staticmethod
    def get_price_levels(scrip_code: int) -> dict:
        """LTP, 1M/3M/52W high/low, max spike %."""
        return get_price_levels(scrip_code)
        
    @staticmethod
    def get_mmm_stats(scrip_code: int, days: int = 90) -> dict:
        """Mean, median, mode, std_dev."""
        return get_mmm_stats(scrip_code, days)
        
    @staticmethod
    def get_seasonal_pattern(scrip_code: int) -> dict:
        """Monthly avg returns + best/worst month."""
        return get_seasonal_pattern(scrip_code)
        
    @staticmethod
    def get_consecutive_trend(scrip_code: int, window: int = 30) -> dict:
        """Direction, streak, cumulative %."""
        return get_consecutive_trend(scrip_code, window)
        
    @staticmethod
    def get_momentum_score(symbol: str) -> dict:
        """Momentum score and technical signals (RSI, MACD, MA)."""
        return get_momentum_score(symbol)

    @staticmethod
    def get_iv_bands(spot: float, iv_pct: float, dte: int) -> dict:
        """Calculates 1 standard deviation price bands based on IV."""
        return get_iv_std_dev_bands(spot, iv_pct, dte)

    @staticmethod
    def get_option_chain_info(symbol: str, risk_level: str = "moderate") -> Optional[dict]:
        """
        Calls 5paisa to get:
        - nearest expiry
        - underlying LTP
        - OTM CE/PE tokens, strikes, premiums

        risk_level: "conservative" | "moderate" | "aggressive"
          Controls how far OTM the suggested strike is.
          moderate (default) picks ~0.5σ OTM — fatter premium than the old 1σ default.
        """
        client = _get_5paisa_client()
        if not client:
            return None
        return get_atm_option_info(client, symbol, risk_level=risk_level)

    @staticmethod
    def fetch_greeks_iv(token_map: dict) -> dict:
        """
        Single WebSocket connection to 5paisa Greeks feed.
        token_map: { "og<int>": (symbol_str, "call"|"put") }
        Returns:   { symbol_str: { "call_iv": float|None, "put_iv": float|None } }
        """
        token = _get_access_token()
        if not token:
            return {}
        return fetch_iv_greeks_ws(token, token_map)

    @staticmethod
    def get_corporate_actions(symbol: str) -> list[dict]:
        """Fetch corporate actions from NSE API."""
        return fetch_nse_corp_actions(symbol)
        
    @staticmethod
    def get_buyback_info(symbol: str) -> dict:
        """Fetch specific buyback price/details from NSE."""
        return fetch_nse_buyback_price(symbol)
        
    @staticmethod
    def nse_quote(symbol: str) -> dict:
        """Direct call to NSE quote API."""
        return _nse_get(f"https://www.nseindia.com/api/quote-equity?symbol={symbol}")

# Singleton instance
market_data = MarketDataService()
