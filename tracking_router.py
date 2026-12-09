"""
tracking_router.py
==================
CRUD + lifecycle endpoints for recommendation_tracking table.

Endpoints
---------
GET    /tracking/{user_id}                - list all entries (filter by status)
POST   /tracking/add                      - add a new tracked recommendation
PATCH  /tracking/{id}/close               - close a trade (supply close_price)
PATCH  /tracking/{id}/to-transaction      - copy to transactions/fno_transactions + mark MOVED_TO_TXN
DELETE /tracking/{id}                     - hard-delete a row
POST   /tracking/auto-expire/{user_id}    - scan OPEN rows; auto-close expired F&O contracts
GET    /tracking/{user_id}/summary        - win-rate & strategy stats
"""

import json
import logging
from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import text

from backend.database import SessionLocal
from backend.services.auto_tracker_service import (
    get_user_tracking_settings,
    save_user_tracking_settings,
    auto_sync_recommendations,
    run_scheduled_recommendation_scan,
    run_exit_rules_monitor,
    run_db_only_exit_sweep,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tracking", tags=["Tracking"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class TrackingAddRequest(BaseModel):
    user_id: int
    tracking_mode: str = "MANUAL"
    source_strategy: str = "manual"
    recommendation_snapshot: dict | None = None
    symbol: str
    instrument_type: str = "EQ"
    trade_type: str = "SELL"
    strike_price: float = 0.0
    expiry_date: str | None = None
    entry_date: str
    entry_time: str | None = None
    entry_price: float
    quantity: float
    lot_size: int = 0
    notes: str | None = None
    allow_duplicate: bool = False


class TrackingSettingsRequest(BaseModel):
    fno_target_profit: float = 10000.0
    fno_stop_loss: float = -5000.0
    equity_target_roi: float = 10.0
    equity_stop_loss_roi: float = -5.0


class AutoSyncRequest(BaseModel):
    items: list[dict]
    source_strategy: str = "general"
    tracking_mode: str = "AUTO"


class CloseRequest(BaseModel):
    close_price: float
    close_date: str | None = None

    notes: str | None = None


class ToTransactionRequest(BaseModel):
    close_price: float
    close_date: str | None = None
    broker: str | None = "Manual"


class TrackingPriceItem(BaseModel):
    id: int
    symbol: str
    instrument_type: str = "EQ"
    strike_price: float = 0.0
    expiry_date: str | None = None
    exchange: str = "NSE"
    entry_date: str | None = None
    trade_type: str = "BUY"
    entry_price: float = 0.0
    quantity: float = 0.0


class LivePricesRequest(BaseModel):
    items: list[TrackingPriceItem]
    as_of_date: str | None = None


def _calc_pnl(trade_type: str, entry_price: float, close_price: float, quantity: float) -> float:
    if trade_type.upper() == "SELL":
        return round((entry_price - close_price) * quantity, 2)
    return round((close_price - entry_price) * quantity, 2)


def _today_str() -> str:
    return date.today().isoformat()


def _batch_fetch_historical_prices(db: Session, symbols: list[str], target_date: str) -> dict[str, float]:
    """
    Fast batch query: fetches latest closing prices up to target_date
    for all symbols in a single query from indexed historical_prices.
    Takes ~0.15s for 60+ symbols instead of 60 seconds of sequential queries.
    """
    if not symbols:
        return {}
    clean_syms = list(set([str(s).strip().upper() for s in symbols if s]))
    if not clean_syms:
        return {}
    
    sym_tuples = tuple(clean_syms)
    try:
        code_rows = db.execute(text("""
            SELECT symbol_root, name, scrip_code FROM scrip_master_cache 
            WHERE (symbol_root IN :syms OR name IN :syms)
              AND exch = 'N' AND exch_type = 'C'
              AND scrip_code IS NOT NULL AND scrip_code != ''
        """), {"syms": sym_tuples}).fetchall()
        
        code_to_sym = {}
        for r in code_rows:
            s_root = str(r[0] or "").strip().upper()
            s_name = str(r[1] or "").strip().upper()
            c = str(r[2]).strip()
            if s_root in clean_syms:
                code_to_sym[c] = s_root
            elif s_name in clean_syms:
                code_to_sym[c] = s_name

        codes = tuple(code_to_sym.keys())
        price_map: dict[str, float] = {}
        if codes:
            hp_rows = db.execute(text("""
                SELECT hp.scrip_code, hp.close_price
                FROM historical_prices hp
                INNER JOIN (
                    SELECT scrip_code, MAX(trade_date) as max_date
                    FROM historical_prices
                    WHERE scrip_code IN :codes AND trade_date <= :tdate
                    GROUP BY scrip_code
                ) latest ON hp.scrip_code = latest.scrip_code AND hp.trade_date = latest.max_date
            """), {"codes": codes, "tdate": target_date[:10]}).fetchall()
            for r in hp_rows:
                c = str(r[0]).strip()
                px = float(r[1] or 0.0)
                sym = code_to_sym.get(c)
                if sym and px > 0:
                    price_map[sym] = px
        return price_map
    except Exception as e:
        logger.error(f"_batch_fetch_historical_prices error: {e}")
        return {}


def _fetch_historical_price_on_date(db: Session, symbol: str, target_date: str) -> float | None:
    try:
        from backend.services.price_service import _find_scrip_code_from_db
        scrip_code, _ = _find_scrip_code_from_db(symbol)
        if scrip_code:
            hp_row = db.execute(
                text("SELECT close_price FROM historical_prices WHERE scrip_code = :code AND trade_date <= :dt ORDER BY trade_date DESC LIMIT 1"),
                {"code": scrip_code, "dt": target_date}
            ).fetchone()
            if hp_row and hp_row[0] and hp_row[0] > 0:
                return float(hp_row[0])
    except Exception as e:
        logger.debug(f"historical_prices lookup failed for {symbol}: {e}")
    return None


@router.get("/{user_id}/summary")
def get_summary(user_id: int, db: Session = Depends(get_db)):
    try:
        rows = db.execute(text("""
            SELECT
                source_strategy,
                COUNT(*) AS total,
                SUM(CASE WHEN status='OPEN' THEN 1 ELSE 0 END) AS open_count,
                SUM(CASE WHEN strategy_correct=1 THEN 1 ELSE 0 END) AS wins,
                SUM(CASE WHEN strategy_correct=0 THEN 1 ELSE 0 END) AS losses,
                SUM(IFNULL(realized_pnl, 0)) AS total_pnl
            FROM recommendation_tracking
            WHERE user_id=:uid
            GROUP BY source_strategy
        """), {"uid": user_id}).fetchall()
        result = []
        for r in rows:
            d = dict(r._mapping)
            closed = (d["wins"] or 0) + (d["losses"] or 0)
            d["win_rate"] = round((d["wins"] / closed * 100), 1) if closed > 0 else None
            result.append(d)
        return {"status": "success", "data": result}
    except Exception as e:
        logger.error(f"get_summary error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{user_id}")
def get_tracking(user_id: int, status: str | None = None, db: Session = Depends(get_db)):
    try:
        if status and status.upper() != "ALL":
            rows = db.execute(
                text("SELECT * FROM recommendation_tracking WHERE user_id=:uid AND status=:st ORDER BY created_at DESC"),
                {"uid": user_id, "st": status.upper()}
            ).fetchall()
        else:
            rows = db.execute(
                text("SELECT * FROM recommendation_tracking WHERE user_id=:uid ORDER BY created_at DESC"),
                {"uid": user_id}
            ).fetchall()
        result = []
        for r in rows:
            d = dict(r._mapping)
            snap = d.get("recommendation_snapshot")
            if snap and isinstance(snap, str):
                try:
                    d["recommendation_snapshot"] = json.loads(snap)
                except Exception:
                    pass
            result.append(d)
        return {"status": "success", "data": result, "count": len(result)}
    except Exception as e:
        logger.error(f"get_tracking error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/add")
def add_tracking(req: TrackingAddRequest, db: Session = Depends(get_db)):
    try:
        itype = (req.instrument_type or "EQ").upper()
        if itype in ("CE", "PE", "FUT") and req.expiry_date:
            if req.expiry_date <= req.entry_date:
                raise HTTPException(
                    status_code=400,
                    detail=f"Expiry date ({req.expiry_date}) must be strictly after entry date ({req.entry_date})."
                )

        # De-duplication check for active OPEN trades
        if not req.allow_duplicate:
            existing = db.execute(text("""
                SELECT id FROM recommendation_tracking
                WHERE user_id = :uid
                  AND UPPER(symbol) = :sym
                  AND UPPER(source_strategy) = :src
                  AND UPPER(instrument_type) = :itype
                  AND ABS(strike_price - :strike) < 0.01
                  AND status = 'OPEN'
                LIMIT 1
            """), {
                "uid": req.user_id,
                "sym": req.symbol.upper().strip(),
                "src": req.source_strategy.upper().strip(),
                "itype": itype,
                "strike": float(req.strike_price or 0.0),
            }).fetchone()
            if existing:
                return {
                    "status": "already_tracked",
                    "message": f"{req.symbol} {itype} is already being tracked in your Open trades (ID #{existing.id}).",
                    "id": existing.id
                }

        snapshot_json = json.dumps(req.recommendation_snapshot) if req.recommendation_snapshot else None
        res = db.execute(text("""
            INSERT INTO recommendation_tracking
                (user_id, tracking_mode, source_strategy, recommendation_snapshot,
                 symbol, instrument_type, trade_type, strike_price, expiry_date,
                 entry_date, entry_time, entry_price, quantity, lot_size, notes, status)
            VALUES
                (:uid, :mode, :src, :snap,
                 :sym, :itype, :ttype, :strike, :expiry,
                 :edate, :etime, :eprice, :qty, :lot, :notes, 'OPEN')
        """), {
            "uid": req.user_id, "mode": req.tracking_mode or "MANUAL", "src": req.source_strategy, "snap": snapshot_json,
            "sym": req.symbol, "itype": req.instrument_type, "ttype": req.trade_type,
            "strike": req.strike_price, "expiry": req.expiry_date,
            "edate": req.entry_date, "etime": req.entry_time, "eprice": req.entry_price,
            "qty": req.quantity, "lot": req.lot_size, "notes": req.notes,
        })
        db.commit()
        new_id = getattr(res, "lastrowid", None)

        # Immediately run the DB-only sweep so that if this was a past-dated
        # backtest entry (expired or below confidence), it is closed right away.
        try:
            run_db_only_exit_sweep()
        except Exception as sweep_err:
            logger.warning(f"[add_tracking] Post-insert DB sweep error (non-fatal): {sweep_err}")

        return {"status": "success", "message": f"Tracking added for {req.symbol}", "id": new_id}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"add_tracking error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def _norm_cdf(x: float) -> float:
    import math
    return (1.0 + math.erf(x / math.sqrt(2.0))) / 2.0


def _black_scholes_opt(spot: float, strike: float, dte: int, opt_type: str, sigma: float = 0.24, r: float = 0.07) -> float:
    import math
    if dte <= 0:
        return max(0.0, spot - strike if opt_type.upper() == "CE" else strike - spot)
    T = max(dte, 0.5) / 365.0
    sigma = max(0.05, sigma)
    try:
        d1 = (math.log(spot / strike) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
        d2 = d1 - sigma * math.sqrt(T)
        if opt_type.upper() == "CE":
            p = spot * _norm_cdf(d1) - strike * math.exp(-r * T) * _norm_cdf(d2)
        else:
            p = strike * math.exp(-r * T) * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
        return max(0.05, round(p, 2))
    except Exception:
        return max(0.0, spot - strike if opt_type.upper() == "CE" else strike - spot)


def _calibrate_iv(spot: float, strike: float, dte: int, opt_type: str, target_price: float, r: float = 0.07) -> float:
    if target_price <= 0 or spot <= 0 or strike <= 0 or dte <= 0:
        return 0.24
    low, high = 0.05, 1.80
    for _ in range(10):
        mid = (low + high) / 2.0
        p = _black_scholes_opt(spot, strike, dte, opt_type, mid, r)
        if p < target_price:
            low = mid
        else:
            high = mid
    return mid


@router.post("/live-prices")
def get_live_prices(req: LivePricesRequest, db: Session = Depends(get_db)):
    """
    Fetch current or recent closing prices for a list of tracked items (EQ and F&O).
    Returns a dict mapping item_id (str) -> price (float).
    When market is closed (at night, weekends, holidays), uses recent closing prices
    and Black-Scholes mark-to-market option valuations so unrealized P&L is accurately shown.
    """
    as_of = req.as_of_date or _today_str()
    is_today = (as_of >= _today_str())
    prices_map = {}

    from backend.services.engine_price_fetch import _canonical, fetch_current_prices, fetch_fno_prices
    import datetime

    eq_items = []
    fno_items = []

    for it in req.items:
        itype = (it.instrument_type or "EQ").strip().upper()
        sym = str(it.symbol or "").strip().upper()

        # Check if an EQ item is actually a misclassified F&O contract string
        # e.g. "WIPRO FUT 2026-09-29 0" or "DABUR PE 2026-09-29 400"
        parts = sym.split()
        if itype == "EQ" and len(parts) >= 3 and any(p in ("FUT", "CE", "PE") for p in parts):
            real_inst = next(p for p in parts if p in ("FUT", "CE", "PE"))
            it.instrument_type = real_inst
            it.symbol = parts[0]
            if len(parts) >= 3 and not it.expiry_date:
                it.expiry_date = parts[2] if len(parts) > 2 else None
            if len(parts) >= 4 and it.strike_price == 0:
                try:
                    it.strike_price = float(parts[3])
                except ValueError:
                    pass
            fno_items.append(it)
        elif itype in ("CE", "PE", "FUT"):
            fno_items.append(it)
        else:
            eq_items.append(it)

    # Pre-collect all unique underlying symbols across both EQ and F&O items
    all_underlyings = list(set([it.symbol.strip().upper() for it in req.items if it.symbol]))
    spot_cache = {}

    if all_underlyings:
        if is_today:
            try:
                # Batch fetch current live prices for all underlyings during today's market
                spot_cache = fetch_current_prices(all_underlyings)
            except Exception as e:
                logger.error(f"Error in batch fetch_current_prices: {e}")

        # For historical dates OR any symbols not in live spot cache:
        # Fast single batch query against local historical_prices table (< 0.15s)
        missing = [s for s in all_underlyings if s not in spot_cache and _canonical(s) not in spot_cache]
        if missing:
            hist_spots = _batch_fetch_historical_prices(db, missing, as_of)
            for sym, px in hist_spots.items():
                spot_cache[sym] = px
                spot_cache[_canonical(sym)] = px

    # 1. Handle Equity items
    for it in eq_items:
        raw_sym = it.symbol.strip().upper()
        can_sym = _canonical(raw_sym)
        val = spot_cache.get(can_sym) or spot_cache.get(raw_sym)
        if val is not None and val > 0:
            prices_map[str(it.id)] = float(val)
        else:
            hp = _fetch_historical_price_on_date(db, can_sym, as_of) or _fetch_historical_price_on_date(db, raw_sym, as_of)
            if hp is not None and hp > 0:
                prices_map[str(it.id)] = float(hp)
            elif it.entry_price > 0:
                prices_map[str(it.id)] = float(it.entry_price)

    # 2. Handle F&O items
    if fno_items:
        active_fno = []
        for it in fno_items:
            exp = (it.expiry_date or "")[:10]
            if exp and exp < as_of:
                # Expired contract: evaluate terminal payoff
                spot = spot_cache.get(_canonical(it.symbol.upper())) or spot_cache.get(it.symbol.upper()) or 0.0
                if spot <= 0:
                    spot = _fetch_historical_price_on_date(db, it.symbol.upper(), exp) or 0.0
                if it.instrument_type.upper() == "CE":
                    prices_map[str(it.id)] = max(0.0, spot - it.strike_price) if spot > 0 else 0.0
                elif it.instrument_type.upper() == "PE":
                    prices_map[str(it.id)] = max(0.0, it.strike_price - spot) if spot > 0 else 0.0
                else:
                    prices_map[str(it.id)] = spot
            else:
                active_fno.append(it)

        if active_fno:
            fno_results = {}
            if is_today:
                try:
                    import pandas as pd
                    fno_df = pd.DataFrame([{
                        "underlying": it.symbol.upper(),
                        "instrument_type": it.instrument_type.upper(),
                        "expiry_date": (it.expiry_date or "")[:10],
                        "strike_price": float(it.strike_price or 0),
                        "exchange": it.exchange or "NSE",
                    } for it in active_fno])
                    fno_results = fetch_fno_prices(fno_df)
                except Exception as e:
                    logger.error(f"Error fetching live F&O prices: {e}")

            for it in active_fno:
                raw_sym = it.symbol.strip().upper()
                can_sym = _canonical(raw_sym)
                can_key = (can_sym, it.instrument_type.upper(), (it.expiry_date or "")[:10], float(it.strike_price or 0))
                raw_key = (raw_sym, it.instrument_type.upper(), (it.expiry_date or "")[:10], float(it.strike_price or 0))
                val = fno_results.get(can_key) or fno_results.get(raw_key)

                if val is not None and val > 0:
                    prices_map[str(it.id)] = float(val)
                else:
                    # Off-market / market closed / broker feed unavailable:
                    # Fallback to recent closing valuation so unrealized P&L can be computed accurately at night!
                    spot = spot_cache.get(can_sym) or spot_cache.get(raw_sym) or 0.0
                    if spot <= 0:
                        spot = _fetch_historical_price_on_date(db, can_sym, as_of) or _fetch_historical_price_on_date(db, raw_sym, as_of) or 0.0

                    if it.instrument_type.upper() == "FUT":
                        if spot > 0:
                            prices_map[str(it.id)] = float(spot)
                        elif it.entry_price > 0:
                            prices_map[str(it.id)] = float(it.entry_price)
                    elif it.instrument_type.upper() in ("CE", "PE"):
                        strike = float(it.strike_price or 0)
                        exp_str = (it.expiry_date or "")[:10]
                        dte = 14
                        if exp_str:
                            try:
                                exp_d = datetime.date.fromisoformat(exp_str)
                                now_d = datetime.date.fromisoformat(as_of[:10])
                                dte = max(0, (exp_d - now_d).days)
                            except Exception:
                                dte = 14

                        if spot > 0 and strike > 0:
                            if dte <= 0:
                                if it.instrument_type.upper() == "CE":
                                    prices_map[str(it.id)] = max(0.0, spot - strike)
                                else:
                                    prices_map[str(it.id)] = max(0.0, strike - spot)
                            else:
                                # Calibrate IV from entry_price if available, else default to 24%
                                entry_dte = dte + 3
                                if it.entry_date:
                                    try:
                                        ent_d = datetime.date.fromisoformat(it.entry_date[:10])
                                        exp_d = datetime.date.fromisoformat(exp_str)
                                        entry_dte = max(1, (exp_d - ent_d).days)
                                    except Exception:
                                        pass
                                iv = _calibrate_iv(spot, strike, entry_dte, it.instrument_type, it.entry_price)
                                bs_price = _black_scholes_opt(spot, strike, dte, it.instrument_type, iv)
                                prices_map[str(it.id)] = float(bs_price)
                        elif it.entry_price > 0:
                            prices_map[str(it.id)] = float(it.entry_price)

    # 3. Compute Live Confidence scores for tracked items (Fast lookup)
    for it in req.items:
        item_id_str = str(it.id)
        # Extract stored confidence from item snapshot or attributes as safe default
        live_conf = getattr(it, 'confidence_score', None) or getattr(it, 'confidence', None)
        if live_conf is None and hasattr(it, 'recommendation_snapshot') and it.recommendation_snapshot:
            snap_raw = it.recommendation_snapshot
            try:
                import json
                snap = json.loads(snap_raw) if isinstance(snap_raw, str) else snap_raw
                inner = snap.get("snapshot") or snap if isinstance(snap, dict) else {}
                live_conf = inner.get("confidence_score") or inner.get("confidence") or inner.get("pop_pct")
            except Exception:
                pass

        if live_conf is not None:
            prices_map[f"{item_id_str}_conf"] = live_conf

    return {"status": "success", "prices": prices_map}


@router.patch("/{tracking_id}/close")
def close_tracking(tracking_id: int, req: CloseRequest, db: Session = Depends(get_db)):
    try:
        row = db.execute(
            text("SELECT * FROM recommendation_tracking WHERE id=:id"), {"id": tracking_id}
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Tracking row not found")
        d = dict(row._mapping)
        pnl = _calc_pnl(d["trade_type"], d["entry_price"], req.close_price, d["quantity"])
        correct = 1 if pnl > 0 else 0
        close_dt = req.close_date or _today_str()
        notes_val = req.notes or d.get("notes")
        db.execute(text("""
            UPDATE recommendation_tracking
            SET status='CLOSED', close_date=:cd, close_price=:cp,
                realized_pnl=:pnl, strategy_correct=:sc, notes=:notes
            WHERE id=:id
        """), {"cd": close_dt, "cp": req.close_price, "pnl": pnl, "sc": correct, "notes": notes_val, "id": tracking_id})
        db.commit()
        return {"status": "success", "realized_pnl": pnl, "strategy_correct": correct}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"close_tracking error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/{tracking_id}/to-transaction")
def move_to_transaction(tracking_id: int, req: ToTransactionRequest, db: Session = Depends(get_db)):
    try:
        row = db.execute(
            text("SELECT * FROM recommendation_tracking WHERE id=:id"), {"id": tracking_id}
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Tracking row not found")
        d = dict(row._mapping)
        close_dt = req.close_date or _today_str()
        pnl = _calc_pnl(d["trade_type"], d["entry_price"], req.close_price, d["quantity"])
        correct = 1 if pnl > 0 else 0
        itype = (d.get("instrument_type") or "EQ").upper()
        trade_type = (d.get("trade_type") or "BUY").upper()
        broker_name = (req.broker or "Manual").strip() or "Manual"

        if itype in ("CE", "PE", "FUT"):
            db.execute(text("""
                INSERT INTO fno_transactions
                    (user_id, symbol, underlying, exchange, instrument_type,
                     expiry_date, strike_price, trade_date, trade_type,
                     quantity, price, broker, remarks, trade_id)
                VALUES
                    (:uid, :sym, :sym, 'NSE', :itype,
                     :expiry, :strike, :tdate, :ttype,
                     :qty, :price, :broker, :remarks, '')
                ON DUPLICATE KEY UPDATE price=VALUES(price), broker=VALUES(broker)
            """), {
                "uid": d["user_id"], "sym": d["symbol"], "itype": itype,
                "expiry": d.get("expiry_date"), "strike": d.get("strike_price", 0),
                "tdate": close_dt, "ttype": trade_type,
                "qty": d["quantity"], "price": req.close_price,
                "broker": broker_name,
                "remarks": "From Recommendation Tracking",
            })
        else:
            db.execute(text("""
                INSERT INTO transactions
                    (user_id, symbol, exchange, segment, trade_date,
                     quantity, price, trade_type, broker, remarks, trade_id)
                VALUES
                    (:uid, :sym, 'NSE', 'EQ', :tdate,
                     :qty, :price, :ttype, :broker, :remarks, '')
                ON DUPLICATE KEY UPDATE price=VALUES(price), broker=VALUES(broker)
            """), {
                "uid": d["user_id"], "sym": d["symbol"], "tdate": close_dt,
                "qty": d["quantity"], "price": req.close_price, "ttype": trade_type,
                "broker": broker_name,
                "remarks": "From Recommendation Tracking",
            })

        db.execute(text("""
            UPDATE recommendation_tracking
            SET status='MOVED_TO_TXN', close_date=:cd, close_price=:cp,
                realized_pnl=:pnl, strategy_correct=:sc
            WHERE id=:id
        """), {"cd": close_dt, "cp": req.close_price, "pnl": pnl, "sc": correct, "id": tracking_id})
        db.commit()
        return {"status": "success", "message": "Moved to transaction table", "realized_pnl": pnl}
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error(f"move_to_transaction error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{tracking_id}")
def delete_tracking(tracking_id: int, db: Session = Depends(get_db)):
    try:
        db.execute(text("DELETE FROM recommendation_tracking WHERE id=:id"), {"id": tracking_id})
        db.commit()
        return {"status": "success", "message": "Deleted"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/auto-expire/{user_id}")
def auto_expire(user_id: int, db: Session = Depends(get_db)):
    today = _today_str()
    expired_count = 0
    try:
        rows = db.execute(text("""
            SELECT * FROM recommendation_tracking
            WHERE user_id=:uid AND status='OPEN'
              AND expiry_date IS NOT NULL AND expiry_date < :today
        """), {"uid": user_id, "today": today}).fetchall()

        for row in rows:
            d = dict(row._mapping)
            itype = (d.get("instrument_type") or "EQ").upper()
            if itype not in ("CE", "PE", "FUT"):
                continue
            if itype == "FUT":
                spot = _fetch_historical_price_on_date(db, d["symbol"], d["expiry_date"]) or d["entry_price"]
                pnl = _calc_pnl(d["trade_type"], d["entry_price"], spot, d["quantity"])
                close_px = spot
            else:
                close_px = 0.0
                if d["trade_type"].upper() == "SELL":
                    pnl = round(d["entry_price"] * d["quantity"], 2)
                else:
                    pnl = round(-d["entry_price"] * d["quantity"], 2)
            correct = 1 if pnl > 0 else 0
            db.execute(text("""
                UPDATE recommendation_tracking
                SET status='EXPIRED', close_date=:cd, close_price=:cp,
                    realized_pnl=:pnl, strategy_correct=:sc,
                    notes=CONCAT(IFNULL(notes,''), ' [Auto-expired on expiry date]')
                WHERE id=:id
            """), {"cd": d["expiry_date"], "cp": close_px, "pnl": pnl, "sc": correct, "id": d["id"]})
            expired_count += 1

        db.commit()
        return {"status": "success", "expired": expired_count}
    except Exception as e:
        db.rollback()
        logger.error(f"auto_expire error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class TrackingSettingsRequest(BaseModel):
    fno_target_profit: float = 10000.0
    fno_stop_loss: float = -5000.0
    equity_target_roi: float = 10.0
    equity_stop_loss_roi: float = -5.0
    min_confidence_cutoff: float = 50.0


@router.get("/scan-status")
def get_scan_status_endpoint():
    """Fetch the last background recommendation scan time and status."""
    from backend.services.auto_tracker_service import get_last_scan_info
    return get_last_scan_info()


@router.get("/settings/{user_id}")
def get_settings_endpoint(user_id: int, db: Session = Depends(get_db)):
    """Fetch per-user auto-exit rules and thresholds."""
    try:
        data = get_user_tracking_settings(user_id, db)
        return {"status": "success", "data": data}
    except Exception as e:
        logger.error(f"get_settings_endpoint error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/settings/{user_id}")
def save_settings_endpoint(user_id: int, req: TrackingSettingsRequest, db: Session = Depends(get_db)):
    """Save per-user auto-exit rules and thresholds."""
    try:
        updated = save_user_tracking_settings(user_id, req.dict(), db)
        return {"status": "success", "data": updated, "message": "Tracking settings saved"}
    except Exception as e:
        logger.error(f"save_settings_endpoint error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/auto-sync/{user_id}")
def auto_sync_endpoint(user_id: int, req: AutoSyncRequest, db: Session = Depends(get_db)):
    """
    Called on page load / refresh of strategy tabs.
    Automatically captures fresh recommendations into the tracking table without duplicates.
    """
    try:
        added, skipped = auto_sync_recommendations(
            user_id=user_id,
            recommendations=req.items,
            source_strategy=req.source_strategy,
            db=db,
            tracking_mode=req.tracking_mode or "AUTO"
        )
        return {
            "status": "success",
            "added": added,
            "skipped": skipped,
            "message": f"Auto-synced {added} new recommendations ({skipped} duplicates skipped)"
        }
    except Exception as e:
        logger.error(f"auto_sync_endpoint error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/trigger-scheduled-scan")
def trigger_scheduled_scan_endpoint():
    """Manually trigger the hourly scan across all users."""
    try:
        result = run_scheduled_recommendation_scan()
        return result
    except Exception as e:
        logger.error(f"trigger_scheduled_scan_endpoint error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/trigger-exit-monitor")
def trigger_exit_monitor_endpoint():
    """Manually trigger the profit/stoploss/expiry exit rules monitor."""
    try:
        result = run_exit_rules_monitor()
        return result
    except Exception as e:
        logger.error(f"trigger_exit_monitor_endpoint error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/trigger-db-sweep")
def trigger_db_sweep_endpoint():
    """
    Trigger the 24x7 DB-only exit sweep:
    - Expires any F&O with expiry_date < today (works offline, no live prices).
    - Closes any trade whose stored P&L breaches target/stop-loss.
    - Closes any trade whose stored confidence is below the user's cutoff.
    Safe to call any time — no broker API used.
    """
    try:
        result = run_db_only_exit_sweep()
        return result
    except Exception as e:
        logger.error(f"trigger_db_sweep_endpoint error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# Live Confidence Endpoint
# ---------------------------------------------------------------------------

class LiveConfidenceItem(BaseModel):
    id: int
    symbol: str
    source_strategy: str = "manual"
    user_id: int


class LiveConfidenceRequest(BaseModel):
    items: list[LiveConfidenceItem]


def _get_label_to_numeric(label_or_val) -> float | None:
    """Convert HIGH/MED/LOW labels or numeric strings to float confidence."""
    if label_or_val is None:
        return None
    s = str(label_or_val).strip().upper()
    if s in ("", "NONE", "NAN", "--", "—"):
        return None
    if s == "HIGH":
        return 80.0
    if s in ("MED", "MEDIUM"):
        return 60.0
    if s == "LOW":
        return 40.0
    try:
        v = float(s)
        # Scale 1-5 range to 0-100
        if 0 < v <= 5.0:
            return round(v * 20.0, 1)
        return round(v, 1)
    except Exception:
        return None


@router.post("/live-confidence")
def get_live_confidence_endpoint(req: LiveConfidenceRequest):
    """
    Recalculate confidence for a list of tracked trades using the live signal engine.

    For each trade, calls the same signal engine that generated the original
    recommendation (wishlist, 5pct, covered_call/new_pe, screener) with the
    current market prices. All trades are processed in parallel for speed.

    Returns: {"confidence": {"<trade_id>": <float_pct>}}
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    conf_map: dict = {}

    # Group items by (user_id, source_strategy) to batch calls per strategy
    # But since each strategy call already fetches all symbols for a user,
    # run one call per (user_id, strategy_group) and then look up each symbol.
    # We process each trade independently in a thread to allow mixed strategies.

    def _score_one(item: LiveConfidenceItem) -> tuple[int, float | None]:
        try:
            src = (item.source_strategy or "").lower().strip()
            sym = item.symbol.upper().strip()
            uid = item.user_id

            if src == "manual":
                return item.id, None

            elif src == "wishlist":
                from backend.services.wishlist_service import get_wishlist_analysis
                results = get_wishlist_analysis(uid)
                for row in results:
                    if row.get("symbol", "").upper() == sym:
                        raw = row.get("confidence_score") or row.get("confidence")
                        return item.id, _get_label_to_numeric(raw)
                return item.id, None

            elif src == "5pct":
                from backend.services.intraday_5pct_service import (
                    get_5pct_raw_pool, score_dashboard_pool
                )
                pool_data = get_5pct_raw_pool(uid, custom_symbols=[sym])
                raw_edges = pool_data.get("raw_edges", [])
                if not raw_edges:
                    return item.id, None
                scored = score_dashboard_pool(raw_edges, {})
                for row in scored:
                    if row.get("symbol", "").upper() == sym:
                        raw = row.get("confidence_score")
                        return item.id, _get_label_to_numeric(raw)
                return item.id, None

            elif src in ("covered_call", "new_pe"):
                from backend.services.signal_generator_service import signal_generator
                report = signal_generator.get_analyst_report(uid)
                for row in report:
                    if row.get("symbol", "").upper() == sym:
                        raw = row.get("confidence_score") or row.get("confidence") or row.get("votes")
                        return item.id, _get_label_to_numeric(raw)
                return item.id, None

            elif src == "loss_recovery":
                from backend.services.loss_recovery_service import LossRecoveryService
                results = LossRecoveryService.process_loss_recovery(uid)
                for row in results:
                    if row.get("symbol", "").upper() == sym:
                        raw = row.get("confidence_score") or row.get("confidence") or row.get("recovery_score")
                        return item.id, _get_label_to_numeric(raw)
                return item.id, None

            elif src == "screener":
                from backend.services.screener_service import ScreenerService
                results = ScreenerService.get_screened_stocks(uid)
                for row in results:
                    if row.get("symbol", "").upper() == sym:
                        raw = row.get("confidence_score") or row.get("confidence") or (abs(float(row.get("score"))) if row.get("score") is not None else None)
                        return item.id, _get_label_to_numeric(raw)
                return item.id, None

            else:
                return item.id, None

        except Exception as e:
            logger.warning(f"[LiveConfidence] Failed for trade {item.id} ({item.symbol}): {e}")
            return item.id, None

    max_workers = min(len(req.items), 8) if req.items else 1
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_score_one, it): it for it in req.items}
        for future in as_completed(futures):
            try:
                tid, conf = future.result()
                if conf is not None:
                    conf_map[str(tid)] = conf
            except Exception as e:
                logger.warning(f"[LiveConfidence] Future error: {e}")

    return {"status": "success", "confidence": conf_map}


# ---------------------------------------------------------------------------
# Historical Confidence Replay Endpoint
# ---------------------------------------------------------------------------

class HistoricalConfidenceItem(BaseModel):
    id: int
    symbol: str
    source_strategy: str = "manual"
    instrument_type: str = "EQ"
    trade_type: str = "BUY"
    strike_price: float = 0.0
    entry_price: float = 0.0
    user_id: int


class HistoricalConfidenceRequest(BaseModel):
    items: list[HistoricalConfidenceItem]
    as_of_date: str


@router.post("/historical-confidence")
def get_historical_confidence_endpoint(req: HistoricalConfidenceRequest, db: Session = Depends(get_db)):
    """
    Computes historical confidence for a list of trades on a past date (as_of_date).
    Uses local indexed historical_prices table — fast, deterministic, and offline capable (< 50ms).
    """
    conf_map: dict = {}
    target_date = req.as_of_date[:10]

    # Pre-fetch historical spot prices for all symbols in ONE batch query (< 0.15s)
    all_syms = list(set([it.symbol.strip().upper() for it in req.items if it.symbol]))
    spot_cache = _batch_fetch_historical_prices(db, all_syms, target_date)

    from backend.services.intraday_5pct_service import calculate_historical_5pct_confidence
    cached_5pct: dict[str, float | None] = {}

    for it in req.items:
        src = (it.source_strategy or "").lower().strip()
        sym = it.symbol.upper().strip()
        strike = float(it.strike_price or 0.0)
        itype = (it.instrument_type or "EQ").upper().strip()
        tid_str = str(it.id)
        spot = spot_cache.get(sym) or _fetch_historical_price_on_date(db, sym, target_date)

        try:
            if src == "5pct":
                if sym not in cached_5pct:
                    cached_5pct[sym] = calculate_historical_5pct_confidence(sym, target_date)
                conf = cached_5pct[sym]
                if conf is not None:
                    conf_map[tid_str] = round(conf, 1)
                    continue

            # For F&O options (PE / CE shorting): evaluate probability from strike cushion
            if itype in ("PE", "CE") and strike > 0 and spot and spot > 0:
                if itype == "PE":
                    # Selling PE: safety buffer when spot > strike
                    if spot >= strike:
                        cushion = ((spot - strike) / spot) * 100.0
                        calc_conf = min(92.0, 50.0 + (cushion * 3.5))
                    else:
                        danger = ((strike - spot) / strike) * 100.0
                        calc_conf = max(15.0, 50.0 - (danger * 4.5))
                else: # CE
                    # Selling CE: safety buffer when spot < strike
                    if spot <= strike:
                        cushion = ((strike - spot) / strike) * 100.0
                        calc_conf = min(92.0, 50.0 + (cushion * 3.5))
                    else:
                        danger = ((spot - strike) / spot) * 100.0
                        calc_conf = max(15.0, 50.0 - (danger * 4.5))

                conf_map[tid_str] = round(calc_conf, 1)
                continue

            # For equity / swing setups: evaluate trend vs entry
            if spot and spot > 0 and it.entry_price > 0:
                gain_pct = ((spot - it.entry_price) / it.entry_price) * 100.0
                base_conf = 55.0 + (gain_pct * 1.5)
                conf_map[tid_str] = round(max(20.0, min(90.0, base_conf)), 1)

        except Exception as e:
            logger.debug(f"Historical confidence error for trade {it.id} ({sym}): {e}")

    return {"status": "success", "confidence": conf_map}


