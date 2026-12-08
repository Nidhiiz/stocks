"""
historical_price_service.py
===========================
Fetches and caches daily historical prices (up to 52 weeks) for all mapped
scrip codes. Designed to run as part of the daily_startup sequence.
"""

import time
from datetime import datetime, timedelta
import pandas as pd
from sqlalchemy import text
import logging

from backend.database import SessionLocal
from backend.auth_manager import get_client

logger = logging.getLogger(__name__)

def update_historical_prices_for_mapped_stocks() -> bool:
    """
    Downloads historical data for all unique scrips found in user holdings,
    transactions, or wishlists. Fetches missing data up to 365 days ago,
    inserts into `historical_prices`, and deletes older records.
    """
    logger.info("Starting historical price update for mapped stocks (52 weeks)…")
    
    db = SessionLocal()
    client = get_client()
    if not client:
        logger.error("     FAIL  Could not initialize 5paisa client")
        db.close()
        return False

    try:
        # Get all mapped scrip_codes relevant to active users.
        # We look at user_stock_symbol_mapping, holdings, and transactions.
        query = text("""
            SELECT DISTINCT c.scrip_code, c.exch
            FROM scrip_master_cache c
            WHERE c.exch_type = 'C' 
              AND c.scrip_code IS NOT NULL AND c.scrip_code != ''
              AND (
                  c.isin IN (SELECT isin FROM user_stock_symbol_mapping WHERE isin IS NOT NULL)
                  OR c.isin IN (SELECT isin FROM holdings WHERE isin IS NOT NULL)
                  OR c.isin IN (SELECT isin FROM transactions WHERE isin IS NOT NULL)
              )
        """)
        
        scrip_rows = db.execute(query).fetchall()
        if not scrip_rows:
            logger.info("     OK  No mapped stocks found to update")
            return True
            
        logger.info("     Found %d unique mapped stocks. Fetching data…", len(scrip_rows))
        
        today = datetime.now()
        start_default = (today - timedelta(days=365)).strftime("%Y-%m-%d")
        end_date = today.strftime("%Y-%m-%d")
        
        success_count = 0
        error_count = 0

        for i, (scrip_code, exch) in enumerate(scrip_rows, 1):
            scrip_code = str(scrip_code).strip()
            exch = str(exch).strip()
            
            # Find the latest trade_date for this scrip
            latest_row = db.execute(
                text("SELECT MAX(trade_date) FROM historical_prices WHERE scrip_code = :code AND exch = :exch"),
                {"code": scrip_code, "exch": exch}
            ).fetchone()
            
            latest_date_str = latest_row[0] if latest_row and latest_row[0] else None
            
            if latest_date_str:
                latest_date = datetime.strptime(latest_date_str, "%Y-%m-%d")
                fetch_start = latest_date.strftime("%Y-%m-%d")
            else:
                fetch_start = start_default
                
            if fetch_start == end_date:
                # Already up to date for today
                success_count += 1
                continue
                
            try:
                df = client.historical_data(exch, "C", int(scrip_code), "1d", fetch_start, end_date)
                if df is not None and not df.empty and "Datetime" in df.columns:
                    for _, row in df.iterrows():
                        trade_dt = pd.to_datetime(row["Datetime"])
                        trade_dt_str = trade_dt.strftime("%Y-%m-%d")
                        
                        db.execute(text("""
                            INSERT INTO historical_prices (scrip_code, exch, trade_date, open_price, high_price, low_price, close_price, volume)
                            VALUES (:code, :exch, :tdate, :o, :h, :l, :c, :v)
                            ON DUPLICATE KEY UPDATE 
                                open_price=VALUES(open_price), high_price=VALUES(high_price), 
                                low_price=VALUES(low_price), close_price=VALUES(close_price), 
                                volume=VALUES(volume)
                        """), {
                            "code": scrip_code, "exch": exch, "tdate": trade_dt_str,
                            "o": float(row.get("Open", 0)),
                            "h": float(row.get("High", 0)),
                            "l": float(row.get("Low", 0)),
                            "c": float(row.get("Close", 0)),
                            "v": int(row.get("Volume", 0))
                        })
                    db.commit()
                success_count += 1
            except Exception as e:
                logger.error("     WARN  Error fetching data for scrip %s: %s", scrip_code, e)
                db.rollback()
                error_count += 1
            
            if i % 50 == 0:
                logger.info("     … %d/%d stocks processed", i, len(scrip_rows))
            
            # Small delay to respect rate limits
            time.sleep(0.1)

        # Cleanup data older than 365 days
        logger.info("     Cleaning up data older than 52 weeks…")
        cutoff = start_default
        db.execute(
            text("DELETE FROM historical_prices WHERE trade_date < :cutoff"), 
            {"cutoff": cutoff}
        )
        db.commit()

        logger.info("     OK  Finished. Success: %d, Errors: %d", success_count, error_count)
        return True
        
    except Exception as e:
        logger.error("     FAIL  Exception in update_historical_prices_for_mapped_stocks: %s", e, exc_info=True)
        return False
    finally:
        db.close()
