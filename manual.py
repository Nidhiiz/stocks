from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from sqlalchemy import text
from backend.database import SessionLocal
from pydantic import BaseModel
from typing import Optional
import asyncio

router = APIRouter(tags=["Manual Entries"])


class EquityTxn(BaseModel):
    symbol: str
    company_name: str = ""
    exchange: str = "NSE"
    isin: str = ""
    segment: str = "EQ"
    trade_date: str  # YYYY-MM-DD
    quantity: float
    price: float
    trade_type: str  # BUY, SELL, TRANSFER_IN, etc.
    brokerage: float = 0
    tax_charges: float = 0
    broker: str = "Manual"
    remarks: str = "Manual entry"


class FnoTxn(BaseModel):
    underlying: str
    instrument_type: str  # FUT, CE, PE
    exchange: str = "NSE"
    expiry_date: str
    strike_price: float = 0
    trade_date: str
    trade_type: str  # BUY, SELL
    quantity: float
    price: float
    brokerage: float = 0
    tax_charges: float = 0
    broker: str = "Manual"
    remarks: str = "Manual entry"


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@router.post("/manual/equity")
async def add_equity(txn: EquityTxn, user_id: int, db: Session = Depends(get_db)):
    def _do():
        try:
            # Check for existing duplicate transaction
            existing = db.execute(
                text("""
                    SELECT id FROM transactions
                    WHERE user_id = :uid AND symbol = :sym AND exchange = :exch
                      AND trade_date = :tdate AND quantity = :qty AND price = :px
                      AND trade_type = :tt AND (trade_id = '' OR trade_id IS NULL)
                    LIMIT 1
                """),
                {
                    "uid": user_id,
                    "sym": txn.symbol.upper(),
                    "exch": txn.exchange,
                    "tdate": txn.trade_date,
                    "qty": txn.quantity,
                    "px": txn.price,
                    "tt": txn.trade_type,
                }
            ).first()
            if existing:
                return {"status": "error", "message": "Entry already exists."}

            db.execute(
                text("""
                    INSERT INTO transactions (user_id, symbol, company_name, exchange, isin, segment,
                        trade_date, quantity, price, trade_type, brokerage, tax_charges, broker, source_file, remarks, trade_id)
                    VALUES (:uid, :sym, :comp, :exch, :isin, :seg, :tdate, :qty, :px, :tt,
                            :brok, :tax, :brk, '__manual__', :rem, '')
                """),
                {
                    "uid": user_id,
                    "sym": txn.symbol.upper(),
                    "comp": txn.company_name or txn.symbol,
                    "exch": txn.exchange,
                    "isin": txn.isin,
                    "seg": txn.segment,
                    "tdate": txn.trade_date,
                    "qty": txn.quantity,
                    "px": txn.price,
                    "tt": txn.trade_type,
                    "brok": txn.brokerage,
                    "tax": txn.tax_charges,
                    "brk": txn.broker,
                    "rem": txn.remarks,
                },
            )
            db.commit()
            from backend.services.engine import recalculate_derived

            recalculate_derived(user_id, db)
            return {
                "status": "success",
                "message": f"Added {txn.trade_type} {txn.symbol} qty {txn.quantity}",
            }
        except Exception as e:
            db.rollback()
            err_str = str(e).lower()
            if "duplicate" in err_str or "unique" in err_str or "1062" in err_str:
                return {"status": "error", "message": "Entry already exists."}
            return {"status": "error", "message": str(e)}

    return await asyncio.to_thread(_do)


@router.post("/manual/fno")
async def add_fno(txn: FnoTxn, user_id: int, db: Session = Depends(get_db)):
    def _do():
        try:
            sym = f"{txn.underlying}_{txn.instrument_type}_{int(txn.strike_price)}_{txn.expiry_date[:7]}"
            # Check for existing duplicate F&O transaction
            existing = db.execute(
                text("""
                    SELECT id FROM fno_transactions
                    WHERE user_id = :uid AND symbol = :sym AND trade_date = :tdate
                      AND trade_type = :tt AND quantity = :qty AND price = :px
                      AND (trade_id = '' OR trade_id IS NULL)
                    LIMIT 1
                """),
                {
                    "uid": user_id,
                    "sym": sym,
                    "tdate": txn.trade_date,
                    "tt": txn.trade_type,
                    "qty": txn.quantity,
                    "px": txn.price,
                }
            ).first()
            if existing:
                return {"status": "error", "message": "Entry already exists."}

            db.execute(
                text("""
                    INSERT INTO fno_transactions (user_id, symbol, underlying, exchange, instrument_type,
                        expiry_date, strike_price, trade_date, trade_type, quantity, price, brokerage,
                        tax_charges, broker, source_file, remarks, trade_id)
                    VALUES (:uid, :sym, :und, :exch, :itype, :exp, :strike, :tdate, :tt, :qty, :px,
                            :brok, :tax, :brk, '__manual__', :rem, '')
                """),
                {
                    "uid": user_id,
                    "sym": sym,
                    "und": txn.underlying,
                    "exch": txn.exchange,
                    "itype": txn.instrument_type,
                    "exp": txn.expiry_date,
                    "strike": txn.strike_price,
                    "tdate": txn.trade_date,
                    "tt": txn.trade_type,
                    "qty": txn.quantity,
                    "px": txn.price,
                    "brok": txn.brokerage,
                    "tax": txn.tax_charges,
                    "brk": txn.broker,
                    "rem": txn.remarks,
                },
            )
            db.commit()
            from backend.services.fno_engine import rebuild_fno_pnl

            rebuild_fno_pnl(user_id, db)
            return {"status": "success", "message": f"Added {txn.trade_type} {sym}"}
        except Exception as e:
            db.rollback()
            err_str = str(e).lower()
            if "duplicate" in err_str or "unique" in err_str or "1062" in err_str:
                return {"status": "error", "message": "Entry already exists."}
            return {"status": "error", "message": str(e)}

    return await asyncio.to_thread(_do)


@router.delete("/manual/equity/{txn_id}")
async def delete_equity(txn_id: int, user_id: int, db: Session = Depends(get_db)):
    def _do():
        try:
            res = db.execute(
                text(
                    "DELETE FROM transactions WHERE id=:id AND user_id=:uid"
                ),
                {"id": txn_id, "uid": user_id},
            )
            if res.rowcount == 0:
                return {"status": "error", "message": "Transaction not found or could not be deleted."}
            db.commit()
            from backend.services.engine import recalculate_derived

            recalculate_derived(user_id, db)
            return {"status": "deleted"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    return await asyncio.to_thread(_do)


@router.delete("/manual/fno/{txn_id}")
async def delete_fno(txn_id: int, user_id: int, db: Session = Depends(get_db)):
    def _do():
        try:
            res = db.execute(
                text(
                    "DELETE FROM fno_transactions WHERE id=:id AND user_id=:uid"
                ),
                {"id": txn_id, "uid": user_id},
            )
            if res.rowcount == 0:
                return {"status": "error", "message": "Transaction not found or could not be deleted."}
            db.commit()
            from backend.services.fno_engine import rebuild_fno_pnl

            rebuild_fno_pnl(user_id, db)
            return {"status": "deleted"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    return await asyncio.to_thread(_do)
