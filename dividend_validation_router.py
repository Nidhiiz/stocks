import io
import json
import pandas as pd
from fastapi import APIRouter, UploadFile, File, Form, HTTPException

from backend.services.dividend_validation_service import (
    parse_bank, parse_ais, reconcile_dividends, get_broker_canonical_symbols,
)
from backend.database import SessionLocal
from backend.models import DividendMapping

router = APIRouter(prefix="/api/v1/dividend-validation", tags=["Dividend Validation"])


@router.get("/mappings/{user_id}")
def get_dividend_mappings(user_id: int):
    db = SessionLocal()
    try:
        # Return all system-wide learned mappings so recreated and future users benefit
        mappings = db.query(DividendMapping).all()
        res = {}
        for m in mappings:
            if m.user_id != user_id:
                res[m.orphan_name] = m.mapped_symbol
        for m in mappings:
            if m.user_id == user_id:
                res[m.orphan_name] = m.mapped_symbol
        return res
    finally:
        db.close()


@router.get("/canonical-symbols/{user_id}")
def get_canonical_symbols(user_id: int):
    """
    Symbols the broker (holdings) actually recognises for this user — the
    restricted list the mapping-override dropdown should offer, since the
    broker's own symbol set is treated as the source of truth.
    """
    return {"symbols": get_broker_canonical_symbols(user_id)}


@router.post("/mappings")
def save_dividend_mappings(user_id: int = Form(...), manual_mappings: str = Form("{}")):
    db = SessionLocal()
    try:
        mappings_dict = json.loads(manual_mappings)
        for orphan_name, mapped_symbol in mappings_dict.items():
            existing = db.query(DividendMapping).filter_by(user_id=user_id, orphan_name=orphan_name).first()
            if existing:
                existing.mapped_symbol = mapped_symbol
            else:
                db.add(DividendMapping(user_id=user_id, orphan_name=orphan_name, mapped_symbol=mapped_symbol))
        db.commit()
        return {"status": "success"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        db.close()


@router.post("/buyback-override")
def save_buyback_override(
    user_id: int = Form(...),
    overrides: str = Form("[]")
):
    from backend.models import CorporateAction, BuybackPriceMaster
    db = SessionLocal()
    try:
        overrides_list = json.loads(overrides)
        for ov in overrides_list:
            ca_id = ov.get("ca_id")
            if ca_id:
                ca = db.query(CorporateAction).filter_by(id=ca_id, user_id=user_id).first()
                if ca:
                    qty = ov.get("qty")
                    price = ov.get("price")
                    ca.actual_tendered_qty = float(qty) if qty is not None else None
                    if price is not None and str(price).strip() != "":
                        try:
                            flt_price = float(price)
                            if flt_price > 0:
                                ca.actual_tendered_price = flt_price

                                # 1. Upsert into system-wide BuybackPriceMaster
                                bb_master = db.query(BuybackPriceMaster).filter_by(
                                    symbol=ca.symbol, ex_date=ca.ex_date
                                ).first()
                                if bb_master:
                                    bb_master.buyback_price = flt_price
                                    if ca.isin:
                                        bb_master.isin = ca.isin
                                else:
                                    db.add(BuybackPriceMaster(
                                        symbol=ca.symbol,
                                        isin=ca.isin,
                                        ex_date=ca.ex_date,
                                        buyback_price=flt_price,
                                        source="user_override"
                                    ))

                                # 2. Sync action_details on this CA
                                try:
                                    det = json.loads(ca.action_details or "{}") if isinstance(ca.action_details, str) else (ca.action_details or {})
                                    det["buyback_price"] = flt_price
                                    det.pop("buyback_price_missing", None)
                                    ca.action_details = json.dumps(det)
                                except Exception:
                                    pass
                        except (ValueError, TypeError):
                            pass
        db.commit()
        return {"status": "success"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        db.close()


@router.post("/reconcile")
async def reconcile_dividends_endpoint(
    user_id: int = Form(...),
    fy_start: str = Form(...),
    fy_end: str = Form(...),
    tds_rate: float = Form(0.10),
    tds_threshold: float = Form(5000.0),
    use_custom_dates: bool = Form(False),
    manual_mappings: str = Form("{}"),
    bank_file: UploadFile = File(None),
    ais_file: UploadFile = File(None),
):
    try:
        mappings_dict = json.loads(manual_mappings)
    except json.JSONDecodeError:
        mappings_dict = {}

    # Merge system-wide learned dividend mappings as base so future/recreated users benefit
    db_map = SessionLocal()
    try:
        db_mappings = db_map.query(DividendMapping).all()
        base_mappings = {}
        for m in db_mappings:
            if m.user_id != user_id:
                base_mappings[m.orphan_name] = m.mapped_symbol
        for m in db_mappings:
            if m.user_id == user_id:
                base_mappings[m.orphan_name] = m.mapped_symbol
        base_mappings.update(mappings_dict)
        mappings_dict = base_mappings
    finally:
        db_map.close()

    b_df = pd.DataFrame()
    g_df = pd.DataFrame()

    # No files uploaded → broker-only mode (show what the broker expects, nothing to match against)
    has_bank = False
    has_ais = False

    if bank_file:
        content = await bank_file.read()
        try:
            if bank_file.filename.endswith('.csv'):
                raw_df = pd.read_csv(io.BytesIO(content), header=None)
            else:
                raw_df = pd.read_excel(io.BytesIO(content), header=None)
            b_df = parse_bank(raw_df)
            has_bank = True
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Error parsing bank file: {e}")

    if ais_file:
        content = await ais_file.read()
        try:
            if ais_file.filename.endswith('.csv'):
                raw_df = pd.read_csv(io.BytesIO(content), header=None)
            else:
                raw_df = pd.read_excel(io.BytesIO(content), header=None)
            g_df = parse_ais(raw_df)
            has_ais = True
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Error parsing AIS file: {e}")

    try:
        results = reconcile_dividends(
            user_id=user_id, fy_start=fy_start, fy_end=fy_end,
            b_df=b_df, g_df=g_df, manual_mappings=mappings_dict,
            tds_rate=tds_rate, tds_threshold=tds_threshold,
            use_custom_dates=use_custom_dates,
        )
        # Tell the frontend which files were actually uploaded so it can
        # show/hide relevant tabs and display the correct mode label.
        results["has_bank"] = has_bank
        results["has_ais"] = has_ais
        return {"status": "success", "data": results}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error during reconciliation: {e}")