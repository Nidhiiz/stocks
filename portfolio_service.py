"""
portfolio_service.py
====================
Tier 1: Services (Stateless Business Logic) - The Account & Position Manager
Queries the database for user holdings, transactions, and available capital.
Aggregates logic from:
- holdings_engine.py
- engine.py (Holdings and P&L read operations)
- analysis_service.py (Holding intel)
- ce_pe_service.py (F&O eligible holdings and short positions)
"""

from typing import List, Dict
import pandas as pd
import logging
from collections import defaultdict
from sqlalchemy import text
from backend.database import SessionLocal

# Import the legacy functions as a Facade for now.
from backend.services.engine import (
    get_holdings,
    get_transactions,
    get_pnl,
    get_intraday,
    get_quick_stats,
    get_holding_lots,
    get_fy_holdings,
    get_fy_realized_pnl
)
from backend.services.analysis_service import get_holding_intel
def get_fno_eligible_holdings(user_id: int) -> List[dict]:
    """
    Get holdings joined with scrip_master_cache to filter for F&O availability.
    F&O availability is determined by the presence of a derivatives (exch_type='D') 
    Futures (scrip_type='XX') row with a lot_size > 0.
    """
    db = SessionLocal()
    try:
        sql = """
            SELECT 
                h.symbol,
                UPPER(h.symbol) as canonical_symbol,
                h.company_name,
                h.quantity,
                h.avg_buy_price,
                h.total_invested
            FROM holdings h
            WHERE h.user_id = :uid
              AND h.segment = 'EQ'
        """
        rows = db.execute(text(sql), {"uid": user_id}).fetchall()
        if not rows:
            return []
        from backend.services.scrip_master_db import get_lot_sizes_batch
        batch_lots = get_lot_sizes_batch([r.canonical_symbol for r in rows if r.canonical_symbol], min_dte_days=0)
        result = []
        for row in rows:
            lot_info = batch_lots.get(row.canonical_symbol)
            if not lot_info or lot_info[0] <= 0:
                continue
            d = dict(row._mapping)
            d["lot_size"] = int(lot_info[0])
            result.append(d)
        return result
    except Exception as e:
        logger.error(f"Error fetching FNO eligible holdings: {e}", exc_info=True)
        return []
    finally:
        db.close()

def get_existing_short_options(user_id: int) -> Dict[str, dict]:
    """
    Query fno_open_positions for open CE/PE per underlying.
    Returns: { "HDFCBANK": { "CE": [...], "PE": [...] }, ... }
    """
    db = SessionLocal()
    try:
        sql = """
            SELECT 
                underlying,
                instrument_type,
                strike_price,
                expiry_date,
                open_qty,
                avg_price,
                unrealized_pnl
            FROM fno_open_positions
            WHERE user_id = :uid
              AND open_qty < 0
        """
        rows = db.execute(text(sql), {"uid": user_id}).fetchall()
        
        result = defaultdict(lambda: {"CE": [], "PE": []})
        for row in rows:
            underlying = (row.underlying or "").upper().strip()
            if not underlying:
                continue
            
            itype = (row.instrument_type or "").upper()
            opt_type = "CE" if "CE" in itype else ("PE" if "PE" in itype else "")
            
            if opt_type:
                result[underlying][opt_type].append({
                    "strike": float(row.strike_price or 0),
                    "qty": float(row.open_qty or 0),
                    "avg_price": float(row.avg_price or 0),
                    "unrealized_pnl": float(row.unrealized_pnl or 0),
                    "expiry": str(row.expiry_date or "")
                })
        
        return {k: dict(v) for k, v in result.items()}
    except Exception as e:
        logger.error(f"Error fetching short options: {e}", exc_info=True)
        return {}
    finally:
        db.close()

logger = logging.getLogger(__name__)

class PortfolioService:
    """Unified service for all user portfolio read operations."""

    @staticmethod
    def get_holdings(user_id: int) -> pd.DataFrame:
        """Get current equity holdings for a user."""
        return get_holdings(user_id)

    @staticmethod
    def get_fno_eligible_holdings(user_id: int) -> List[dict]:
        """Get holdings that are eligible for F&O (e.g. Covered Calls)."""
        return get_fno_eligible_holdings(user_id)

    @staticmethod
    def get_existing_short_options(user_id: int) -> Dict[str, dict]:
        """Get all open short options for a user (used for hedging checks)."""
        return get_existing_short_options(user_id)

    @staticmethod
    def get_holding_intel(user_id: int, symbol: str, current_price: float) -> dict:
        """Get deep intelligence on a specific holding (pnl, xirr, holding_days, etc)."""
        return get_holding_intel(user_id, symbol, current_price)

    @staticmethod
    def get_quick_stats(user_id: int) -> dict:
        """Get high-level portfolio stats (Total Invested, Realized PNL, Tax Due)."""
        return get_quick_stats(user_id)

    @staticmethod
    def get_fy_realized_pnl(user_id: int, fy_end_date: str) -> pd.DataFrame:
        """Get realized P&L for a specific financial year."""
        return get_fy_realized_pnl(user_id, fy_end_date)
        
    @staticmethod
    def get_pnl(user_id: int, term: str = None) -> pd.DataFrame:
        """Get realized PNL across all time."""
        return get_pnl(user_id, term)

# Singleton instance
portfolio_service = PortfolioService()
