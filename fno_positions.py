"""
fno_positions.py  — modified to merge synthetic transactions into position compute.

Changes vs original:
  • _compute_from_transactions now also reads fno_synthetic_transactions
    and merges them before computing net quantities.
  • Endpoint logic unchanged.
  • FIXED: P&L calculation now handles None strike_price correctly
  • ADDED: live_price column alongside live_pnl for CMP display
  • NEW: endpoint runs in a background thread so it doesn't block other users
    while fetching live prices from 5paisa.
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy import text
from backend.database import SessionLocal
from datetime import date
import pandas as pd
from backend.services.engine_price_fetch import fetch_fno_prices
import datetime
import asyncio
import logging

logger = logging.getLogger(__name__)

router = APIRouter(tags=["F&O Positions"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# Compute net positions from fno_transactions + fno_synthetic_transactions
# ─────────────────────────────────────────────────────────────────────────────


_COMPUTED_TRANSACTIONS_CACHE: dict[int, tuple[float, list[dict]]] = {}
_COMPUTED_CACHE_TTL = 30.0

def _compute_from_transactions(user_id: int, db: Session) -> list[dict]:
    """
    Net BUY vs SELL quantities per contract, merging:
      • fno_transactions           (real uploaded broker trades)
      • fno_synthetic_transactions (dividend-adjustment bookkeeping)

    open_qty > 0 = long (bought)
    open_qty < 0 = short (sold)

    Only returns contracts:
      • with expiry >= today  (not expired)
      • with abs(net_qty) > 0.001  (not fully closed)
    """
    import time
    now_ts = time.time()
    if user_id in _COMPUTED_TRANSACTIONS_CACHE:
        cached_ts, cached_list = _COMPUTED_TRANSACTIONS_CACHE[user_id]
        if (now_ts - cached_ts) < _COMPUTED_CACHE_TTL:
            return [dict(p) for p in cached_list]

    today_str = date.today().strftime("%Y-%m-%d")  # MUST be defined before queries

    # ── Real transactions ──────────────────────────────────────────────────────
    real_rows = db.execute(
        text("""
            SELECT
                underlying,
                instrument_type,
                expiry_date,
                strike_price,
                broker,
                SUM(CASE WHEN trade_type = 'BUY'  THEN  quantity ELSE 0 END)        AS buy_qty,
                SUM(CASE WHEN trade_type = 'SELL' THEN  quantity ELSE 0 END)         AS sell_qty,
                SUM(CASE WHEN trade_type = 'BUY'  THEN quantity * price ELSE 0 END) AS buy_value,
                SUM(CASE WHEN trade_type = 'SELL' THEN quantity * price ELSE 0 END) AS sell_value
            FROM fno_transactions
            WHERE user_id = :uid
              AND (expiry_date IS NULL OR expiry_date >= :today)
            GROUP BY underlying, instrument_type, expiry_date, strike_price, broker
        """),
        {"uid": user_id, "today": today_str},
    ).fetchall()

    # ── Synthetic transactions (dividend adjustments) ─────────────────────────
    syn_rows = []
    try:
        syn_rows = db.execute(
            text("""
                SELECT
                    underlying,
                    instrument_type,
                    expiry_date,
                    strike_price,
                    'SYNTHETIC' AS broker,
                    SUM(CASE WHEN trade_type = 'BUY'  THEN  quantity ELSE 0 END)        AS buy_qty,
                    SUM(CASE WHEN trade_type = 'SELL' THEN  quantity ELSE 0 END)         AS sell_qty,
                    SUM(CASE WHEN trade_type = 'BUY'  THEN quantity * price ELSE 0 END) AS buy_value,
                    SUM(CASE WHEN trade_type = 'SELL' THEN quantity * price ELSE 0 END) AS sell_value
                FROM fno_synthetic_transactions
                WHERE user_id = :uid
                  AND (expiry_date IS NULL OR expiry_date >= :today)
                GROUP BY underlying, instrument_type, expiry_date, strike_price
            """),
            {"uid": user_id, "today": today_str},
        ).fetchall()
    except Exception as e:
        logger.debug(f"[FNO Positions] fno_synthetic_transactions not available: {e}")

    # ── Merge into dict keyed by (underlying, itype, expiry, strike) ──────────
    merged: dict[tuple, dict] = {}

    for r in list(real_rows) + list(syn_rows):
        key = (
            str(r.underlying or "").strip().upper(),
            str(r.instrument_type or "").strip().upper(),
            str(r.expiry_date or "")[:10],
            float(r.strike_price or 0),
        )
        if key not in merged:
            merged[key] = {
                "underlying": key[0],
                "instrument_type": key[1],
                "expiry_date": key[2],
                "strike_price": key[3],
                "buy_qty": 0.0,
                "sell_qty": 0.0,
                "buy_value": 0.0,
                "sell_value": 0.0,
                "broker": str(r.broker or ""),
            }
        m = merged[key]
        m["buy_qty"] += float(r.buy_qty or 0)
        m["sell_qty"] += float(r.sell_qty or 0)
        m["buy_value"] += float(r.buy_value or 0)
        m["sell_value"] += float(r.sell_value or 0)

    # ── Build result list ──────────────────────────────────────────────────────
    result: list[dict] = []

    for key, m in merged.items():
        buy_qty = m["buy_qty"]
        sell_qty = m["sell_qty"]
        net_qty = buy_qty - sell_qty

        if abs(net_qty) < 0.001:
            continue  # fully closed contract

        if net_qty > 0:
            avg_price = m["buy_value"] / buy_qty if buy_qty > 0 else 0.0
        else:
            avg_price = m["sell_value"] / sell_qty if sell_qty > 0 else 0.0

        expiry = m["expiry_date"]
        symbol = (
            f"{m['underlying']} {m['instrument_type']} "
            f"{expiry[:10] if expiry else ''} "
            f"{float(m['strike_price']):.0f}"
        ).strip()

        result.append(
            {
                "id": None,
                "user_id": user_id,
                "symbol": symbol,
                "underlying": m["underlying"],
                "exchange": "NSE",
                "instrument_type": m["instrument_type"],
                "expiry_date": expiry[:10] if expiry else None,
                "strike_price": m["strike_price"],
                "open_qty": round(net_qty, 4),
                "avg_price": round(avg_price, 4),
                "closing_price": 0.0,
                "unrealized_pnl": 0.0,
                "as_of_date": today_str,
                "trade_date": today_str,
                "broker": m["broker"],
                "source_file": "computed_from_transactions",
                "_source": "computed",
            }
        )

    result.sort(
        key=lambda x: (
            {"FUT": 0, "CE": 1, "PE": 2}.get(str(x.get("instrument_type") or ""), 9),
            str(x.get("underlying") or ""),
            str(x.get("expiry_date") or ""),
        )
    )
    import time
    _COMPUTED_TRANSACTIONS_CACHE[user_id] = (time.time(), [dict(p) for p in result])
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Sync worker — does the actual DB read + live-price enrichment
# ─────────────────────────────────────────────────────────────────────────────


def _get_fno_positions_sync(user_id: int) -> list[dict]:
    db = SessionLocal()
    try:
        today_str = date.today().strftime("%Y-%m-%d")

        # ── 1. Try uploaded snapshot ──────────────────────────────────────────
        rows = db.execute(
            text("""
                SELECT * FROM fno_open_positions
                WHERE user_id = :uid
                  AND (expiry_date IS NULL OR expiry_date >= :today)
                ORDER BY instrument_type, underlying, expiry_date
            """),
            {"uid": user_id, "today": today_str},
        ).fetchall()

        positions = [dict(row._mapping) for row in rows]
        positions = [
            p for p in positions if abs(float(p.get("open_qty", 0) or 0)) > 0.001
        ]

        for p in positions:
            p["_source"] = "file_upload"

        # ── 2. Fallback: compute from transactions ───────────────────────────
        if not positions:
            positions = _compute_from_transactions(user_id, db)

        # ── 3. Live prices, Volume & Bid-Ask Spread via 5paisa ───────────────
        if positions:
            from backend.services.engine_price_fetch import fetch_fno_quotes, _canonical

            try:
                from backend.services.market_status import get_market_status, get_last_closed_session
                is_mkt_open, _ = get_market_status()
                is_mkt_closed = not is_mkt_open
                mkt_session = get_last_closed_session()
                session_as_of = mkt_session.get("as_of", "LIVE" if is_mkt_open else "Market Closed")
                last_closed_date = mkt_session.get("formatted_date", date.today().strftime("%d-%b-%Y"))
            except Exception:
                is_mkt_open = True
                is_mkt_closed = False
                session_as_of = "LIVE"
                last_closed_date = date.today().strftime("%d-%b-%Y")

            fno_df = pd.DataFrame([{
                "underlying": p.get("underlying", ""),
                "instrument_type": p.get("instrument_type", ""),
                "expiry_date": str(p.get("expiry_date", "") or "")[:10],
                "strike_price": float(p.get("strike_price", 0) or 0),
                "exchange": p.get("exchange", "NSE"),
            } for p in positions])

            fno_quotes = {}
            try:
                fno_quotes = fetch_fno_quotes(fno_df)
            except Exception as e:
                logger.warning(f"[FNO Positions] fetch_fno_quotes error: {e}")

            client = None
            import re

            def _parse_expiry_ms(date_str):
                match = re.search(r'\d+', str(date_str))
                if match:
                    return int(match.group())
                return None

            for p in positions:
                underlying = p.get("underlying", "")
                itype = str(p.get("instrument_type", "")).upper()
                expiry = str(p.get("expiry_date", "") or "")[:10]
                strike = float(p.get("strike_price", 0.0) or 0.0)
                qty = float(p.get("open_qty", 0) or 0)
                avg = float(p.get("avg_price", 0) or 0)
                live_price = 0.0
                volume = 0
                bid = 0.0
                ask = 0.0
                spread = None

                p["is_market_closed"] = is_mkt_closed
                p["session_as_of"] = session_as_of
                p["last_closed_date"] = last_closed_date

                if not expiry:
                    p["live_pnl"] = None
                    p["live_price"] = None
                    p["volume"] = 0
                    p["bid_price"] = None
                    p["ask_price"] = None
                    p["bid_ask_spread"] = None
                    p["iv"] = None
                    continue

                can_und = _canonical(str(underlying).strip().upper())
                raw_und = str(underlying).strip().upper()

                quote = (
                    fno_quotes.get((can_und, itype, expiry, strike))
                    or fno_quotes.get((raw_und, itype, expiry, strike))
                )
                if quote:
                    lp = quote.get("ltp")
                    if lp is not None and float(lp) > 0:
                        live_price = float(lp)
                    volume = int(quote.get("volume", 0) or 0)
                    bid = float(quote.get("bid", 0.0) or 0.0)
                    ask = float(quote.get("ask", 0.0) or 0.0)
                    spread = quote.get("spread")
                    if quote.get("oi") is not None and not p.get("oi"):
                        p["oi"] = quote.get("oi")
                    if quote.get("oi_change") is not None and p.get("oi_change") is None:
                        p["oi_change"] = quote.get("oi_change")
                    if quote.get("close_date"):
                        p["last_closed_date"] = quote.get("close_date")
                    if not is_mkt_closed:
                        p["is_market_closed"] = False
                    elif quote.get("is_closed") is not None:
                        p["is_market_closed"] = bool(quote.get("is_closed"))

                # Fallback for FUT contracts if not found in batch feed
                if live_price <= 0 and itype == "FUT":
                    try:
                        from backend.services.engine_price_fetch import fetch_current_prices
                        spot_dict = fetch_current_prices([underlying])
                        spot_p = float(spot_dict.get(underlying, 0.0) or 0.0)
                        if spot_p > 0:
                            live_price = spot_p
                    except Exception as e:
                        logger.warning(f"FUT fallback failed for {underlying}: {e}")

                # Fallback for option contracts if not found in batch feed
                if live_price <= 0 and itype in ("CE", "PE"):
                    if client is None:
                        try:
                            from backend.auth_manager import get_client
                            client = get_client()
                        except Exception:
                            client = None
                    if client:
                        try:
                            exp_resp = client.get_expiry("N", underlying)
                            if exp_resp and exp_resp.get("Status") == 0:
                                try:
                                    target_dt = datetime.datetime.strptime(expiry, "%Y-%m-%d").date()
                                except ValueError:
                                    target_dt = None
                                if target_dt:
                                    target_ts = None
                                    for exp_entry in exp_resp.get("Expiry", []):
                                        ts = _parse_expiry_ms(str(exp_entry.get("ExpiryDate", "")))
                                        if ts is not None:
                                            exp_dt = datetime.datetime.fromtimestamp(ts / 1000).date()
                                            if exp_dt == target_dt:
                                                target_ts = int(ts)
                                                break
                                    if target_ts:
                                        chain = client.get_option_chain("N", underlying, target_ts)
                                        opts = (
                                            chain.get("Options") or chain.get("Data", [])
                                            if isinstance(chain, dict)
                                            else chain
                                        )
                                        if opts:
                                            for opt in opts:
                                                cp = opt.get("CPType") or opt.get("OptionType", "")
                                                if itype == "CE" and cp not in ("C", "CE"):
                                                    continue
                                                if itype == "PE" and cp not in ("P", "PE"):
                                                    continue
                                                if abs(float(opt.get("StrikeRate", 0) or 0) - strike) < 0.5:
                                                    live_price = float(
                                                        opt.get("CPLastRate")
                                                        or opt.get("LastRate")
                                                        or 0
                                                    )
                                                    if volume <= 0:
                                                        volume = int(
                                                            opt.get("TotalTradedQty")
                                                            or opt.get("Volume")
                                                            or opt.get("TotalQty")
                                                            or 0
                                                        )
                                                    if bid <= 0:
                                                        bid = float(
                                                            opt.get("BidRate")
                                                            or opt.get("BuyRate")
                                                            or opt.get("BidPrice")
                                                            or opt.get("Bid")
                                                            or 0.0
                                                        )
                                                    if ask <= 0:
                                                        ask = float(
                                                            opt.get("AskRate")
                                                            or opt.get("SellRate")
                                                            or opt.get("AskPrice")
                                                            or opt.get("Ask")
                                                            or 0.0
                                                        )
                                                    if spread is None and ask > 0 and bid > 0:
                                                        spread = round(ask - bid, 2)
                                                    break
                        except Exception as e:
                            logger.warning(f"Option fallback failed for {underlying} {itype}: {e}")

                # Keep real bid/ask/spread if positive, otherwise leave as None
                if bid > 0 and ask > 0 and spread is None:
                    spread = round(ask - bid, 2)
                elif bid <= 0 or ask <= 0:
                    spread = None

                if live_price > 0 and avg > 0:
                    if qty > 0:
                        pnl = (live_price - avg) * qty
                    else:
                        pnl = (avg - live_price) * abs(qty)
                    p["live_pnl"] = round(pnl, 4)
                    p["live_price"] = round(live_price, 4)
                else:
                    p["live_pnl"] = None
                    p["live_price"] = None

                p["volume"] = volume
                p["bid_price"] = round(bid, 2) if bid > 0 else None
                p["ask_price"] = round(ask, 2) if ask > 0 else None
                p["bid_ask_spread"] = round(spread, 2) if spread is not None else None

            # ── 4. Implied Volatility (IV) via NSE ──────────────────────────────
            try:
                from backend.services.nse_option_chain_service import enrich_positions_with_nse_iv
                enrich_positions_with_nse_iv(positions)
            except Exception as e:
                logger.warning(f"[FNO Positions] NSE IV enrichment error: {e}")

        return positions
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# Endpoint — runs the sync worker in a background thread
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/fno/positions/{user_id}")
async def get_fno_positions(user_id: int):
    return await asyncio.to_thread(_get_fno_positions_sync, user_id)


@router.get("/fno/adverse-holdings/{user_id}")
async def get_adverse_fno_positions_endpoint(user_id: int, fy: str | None = None):
    from backend.services.adverse_position_service import get_adverse_fno_holdings
    return await asyncio.to_thread(get_adverse_fno_holdings, user_id, fy)


@router.get("/fno/adverse-unresolved/{user_id}")
async def get_unresolved_adverse_positions_endpoint(user_id: int):
    from backend.services.adverse_position_service import check_unresolved_adverse_settlements
    return await asyncio.to_thread(check_unresolved_adverse_settlements, user_id)


@router.post("/fno/adverse-resolve")
async def resolve_adverse_position_endpoint(payload: dict):
    from backend.services.adverse_position_service import resolve_adverse_settlement
    user_id = int(payload.get("user_id", 0))
    if not user_id:
        raise HTTPException(status_code=400, detail="Missing user_id in request payload")
    res = await asyncio.to_thread(resolve_adverse_settlement, user_id, payload)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message", "Failed to resolve settlement"))
    return res


@router.get("/fno/rollover-analysis/{user_id}")
async def get_fno_rollover_analysis_endpoint(
    user_id: int,
    source_month: str | None = Query(None),
    target_month: str | None = Query(None),
):
    from backend.services.fno_rollover_service import get_rollover_analysis
    return await asyncio.to_thread(get_rollover_analysis, user_id, source_month, target_month)





@router.get("/fno/position-matrix/{user_id}")
async def get_fno_position_matrix_endpoint(
    user_id: int,
    fy_label: str | None = Query(None),
):
    """Return 12-month FY tracking matrix with row/col totals, roll analysis, and cell breakdowns."""
    from backend.services.fno_position_matrix_service import get_fno_tracking_matrix
    return await asyncio.to_thread(get_fno_tracking_matrix, user_id, fy_label)
