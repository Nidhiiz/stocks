"""
adverse_position_service.py
===========================
Identifies equity holdings and cash transactions that originated from adverse
derivative positions:
  • Short PE (Put Option) expired ITM / in loss -> investor took delivery (BUY equity).
  • Long FUT (Futures) held into expiry in loss -> investor took delivery (BUY equity).
  • Short CE (Call Option) expired ITM / in loss -> investor delivered shares (SELL equity).

Matches adverse trades in `fno_pnl` with corresponding equity `transactions`,
retrieves expiry day cash LTP from `historical_prices`, computes effective net
cost basis per share, and tracks subsequent sells / current holding status.
"""

import logging
from typing import Optional, Dict, Any, List
import pandas as pd
from datetime import datetime
from sqlalchemy import text
from sqlalchemy.orm import Session
from backend.database import SessionLocal

logger = logging.getLogger(__name__)


def get_financial_year(dt_str: str) -> str:
    """Returns Indian Financial Year format 'FY YYYY-YY' for a given YYYY-MM-DD date."""
    try:
        dt = pd.to_datetime(dt_str)
        y = dt.year
        m = dt.month
        if m >= 4:
            return f"FY {y}-{str(y + 1)[-2:]}"
        else:
            return f"FY {y - 1}-{str(y)[-2:]}"
    except Exception:
        return "Unknown FY"


def get_adverse_fno_holdings(
    user_id: int, fy: Optional[str] = None, db: Optional[Session] = None
) -> Dict[str, Any]:
    """
    Computes and returns adverse F&O positions mapped to cash equity deliveries.

    Returns:
      {
        "summary": {
            "total_adverse_count": int,
            "total_fno_loss": float,
            "total_equity_deployed": float,
            "still_held_count": int,
            "sold_count": int,
            "delivered_count": int,
            "total_equity_pnl": float,
            "total_net_strategy_pnl": float,
        },
        "available_fys": List[str],
        "selected_fy": str,
        "rows": List[Dict[str, Any]]
      }
    """
    close_db = False
    if db is None:
        db = SessionLocal()
        close_db = True

    try:
        # 1. Fetch adverse trades from fno_pnl WHERE position was held to expiry
        #    (physical delivery only occurs when the position expires, not when closed early)
        #    For Short PE/CE  : buy_date is the close/settlement date
        #    For Long FUT      : sell_date is the close/settlement date
        #    We only include rows where settlement happened ON expiry day (or 1 day before,
        #    to account for T+1 settlement reporting by some brokers).
        fno_rows = db.execute(
            text("""
                SELECT id, symbol, underlying, instrument_type, expiry_date, strike_price,
                       buy_date, sell_date, quantity, buy_price, sell_price, gross_pnl, broker
                FROM fno_pnl
                WHERE user_id = :uid AND gross_pnl < 0
                  AND (
                      -- Short PE or Short CE: closed by buying back on/near expiry
                      ( instrument_type IN ('PE','CE')
                        AND DATEDIFF(expiry_date, buy_date) <= 1 )
                      OR
                      -- Long FUT: closed by selling on/near expiry
                      ( instrument_type = 'FUT'
                        AND buy_date <= sell_date
                        AND DATEDIFF(expiry_date, sell_date) <= 1 )
                      OR
                      -- Short FUT (rare): closed by buying back on/near expiry
                      ( instrument_type = 'FUT'
                        AND buy_date > sell_date
                        AND DATEDIFF(expiry_date, buy_date) <= 1 )
                  )
                ORDER BY expiry_date DESC, id DESC
            """),
            {"uid": user_id},
        ).fetchall()


        if not fno_rows:
            return {
                "summary": {
                    "total_adverse_count": 0,
                    "total_fno_loss": 0.0,
                    "total_equity_deployed": 0.0,
                    "still_held_count": 0,
                    "sold_count": 0,
                    "delivered_count": 0,
                    "total_equity_pnl": 0.0,
                    "total_net_strategy_pnl": 0.0,
                },
                "available_fys": ["All FYs"],
                "selected_fy": fy or "All FYs",
                "rows": [],
            }

        # 2. Fetch all equity transactions for this user
        eq_rows = db.execute(
            text("""
                SELECT id, symbol, company_name, trade_date, quantity, price, trade_type, broker
                FROM transactions
                WHERE user_id = :uid
                ORDER BY trade_date ASC, id ASC
            """),
            {"uid": user_id},
        ).fetchall()

        # 3. Optimized Bulk Pre-fetch: fetch scrip_codes and historical prices ONLY for active underlyings
        distinct_underlyings = list({
            (f.underlying or "").strip().upper()
            for f in fno_rows
            if f.underlying
        })

        scrip_code_map: Dict[str, str] = {}
        prices_by_code: Dict[str, List[tuple]] = {}
        latest_prices: Dict[str, float] = {}

        if distinct_underlyings:
            try:
                # Query scrip_code for each underlying using index on (symbol_root, exch, exch_type)
                placeholders = ", ".join(f":s{i}" for i in range(len(distinct_underlyings)))
                params = {f"s{i}": s for i, s in enumerate(distinct_underlyings)}
                sm_res = db.execute(
                    text(f"""
                        SELECT symbol_root, scrip_code 
                        FROM scrip_master_cache 
                        WHERE symbol_root IN ({placeholders}) 
                          AND exch IN ('N', 'B') 
                          AND exch_type = 'C'
                    """),
                    params
                ).fetchall()
                for r in sm_res:
                    s_root = (r.symbol_root or "").strip().upper()
                    if s_root not in scrip_code_map:
                        scrip_code_map[s_root] = str(r.scrip_code)

                # Fetch historical prices for ONLY these mapped scrip codes
                if scrip_code_map:
                    codes = list(scrip_code_map.values())
                    c_placeholders = ", ".join(f":c{i}" for i in range(len(codes)))
                    c_params = {f"c{i}": c for i, c in enumerate(codes)}
                    hp_res = db.execute(
                        text(f"""
                            SELECT scrip_code, trade_date, close_price
                            FROM historical_prices
                            WHERE scrip_code IN ({c_placeholders})
                            ORDER BY scrip_code, trade_date DESC
                        """),
                        c_params
                    ).fetchall()
                    for r in hp_res:
                        c = str(r.scrip_code)
                        d_str = str(r.trade_date)[:10]
                        px = float(r.close_price or 0.0)
                        if c not in prices_by_code:
                            prices_by_code[c] = []
                        prices_by_code[c].append((d_str, px))

                    # Set CMP from latest available price
                    for sym, code in scrip_code_map.items():
                        if code in prices_by_code and prices_by_code[code]:
                            latest_prices[sym] = prices_by_code[code][0][1]
            except Exception as e:
                logger.warning(f"Failed in bulk historical price fetch: {e}")

        # Fast in-memory expiry LTP lookup
        expiry_price_cache: Dict[tuple, float] = {}

        def get_expiry_ltp(sym: str, exp_date_str: str) -> float:
            key = (sym, exp_date_str)
            if key in expiry_price_cache:
                return expiry_price_cache[key]
            code = scrip_code_map.get(sym)
            if code and code in prices_by_code:
                for d_str, px in prices_by_code[code]:
                    if d_str <= exp_date_str:
                        expiry_price_cache[key] = px
                        return px
            # Fallback if scrip not in cache
            expiry_price_cache[key] = 0.0
            return 0.0

        # 4. Current holdings
        current_holdings: Dict[str, float] = {}
        try:
            from backend.services.holdings_engine import get_ca_aware_holdings

            h_df = get_ca_aware_holdings(user_id)
            if not h_df.empty:
                for _, hr in h_df.iterrows():
                    sym_key = str(hr["symbol"]).strip().upper()
                    current_holdings[sym_key] = float(hr["quantity"])
        except Exception as e:
            logger.warning(f"Failed to fetch CA aware holdings: {e}")

        # Separate equity buys and sells with tracking quantity remaining
        eq_buys: List[Dict[str, Any]] = []
        eq_sells: List[Dict[str, Any]] = []
        for r in eq_rows:
            d = dict(r._mapping)
            d["rem_qty"] = float(d["quantity"])
            if d["trade_type"] == "BUY":
                eq_buys.append(d)
            else:
                eq_sells.append(d)

        matched_records: List[Dict[str, Any]] = []
        all_fys_set = set()

        for f in fno_rows:
            fd = dict(f._mapping)
            itype = (fd.get("instrument_type") or "").strip().upper()
            underlying = (fd.get("underlying") or "").strip().upper()
            exp_str = str(fd.get("expiry_date") or "")[:10]
            if not exp_str or not underlying:
                continue

            trade_fy = get_financial_year(exp_str)
            all_fys_set.add(trade_fy)

            try:
                exp_dt = pd.to_datetime(exp_str)
            except Exception:
                continue

            # Determine expected equity action
            if itype == "PE":
                expected_action = "BUY"
            elif itype == "CE":
                expected_action = "SELL"
            elif itype == "FUT":
                expected_action = (
                    "BUY"
                    if str(fd.get("buy_date", "")) <= str(fd.get("sell_date", ""))
                    else "SELL"
                )
            else:
                continue


            # Primary matching window: expiry - 10 days to expiry + 15 days
            win_start = (exp_dt - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
            win_end = (exp_dt + pd.Timedelta(days=15)).strftime("%Y-%m-%d")

            target_pool = eq_buys if expected_action == "BUY" else eq_sells
            candidates = [
                e
                for e in target_pool
                if win_start <= str(e["trade_date"]) <= win_end
                and (
                    underlying == e["symbol"].strip().upper()
                    or underlying in e["symbol"].strip().upper()
                    or e["symbol"].strip().upper() in underlying
                )
                and e["rem_qty"] > 0.001
            ]



            fno_qty = float(fd["quantity"])
            fno_loss = float(fd["gross_pnl"])
            loss_per_share = abs(fno_loss) / fno_qty if fno_qty > 0 else 0.0
            exp_ltp = get_expiry_ltp(underlying, exp_str)

            # Premium / settlement
            if itype in ("PE", "CE"):
                premium = float(fd.get("sell_price") or 0.0)
                settlement_px = float(fd.get("buy_price") or 0.0)
                inst_label = f"{itype} (Short {itype})"
            else:
                premium = float(fd.get("buy_price") or 0.0)
                settlement_px = float(fd.get("sell_price") or 0.0)
                inst_label = "FUT (Long Fut)"


            if candidates:
                # ── CASE A: Matched transaction found in window ──
                c = candidates[0]
                match_qty = min(fno_qty, c["rem_qty"])
                c["rem_qty"] -= match_qty

                eq_price = float(c["price"])
                eq_date = str(c["trade_date"])

                if expected_action == "BUY":

                    eff_cost_basis = eq_price + loss_per_share
                    # Track subsequent sells
                    subsequent_sells = [
                        s
                        for s in eq_sells
                        if str(s["trade_date"]) >= eq_date
                        and (
                            underlying == s["symbol"].strip().upper()
                            or underlying in s["symbol"].strip().upper()
                            or s["symbol"].strip().upper() in underlying
                        )
                        and s["rem_qty"] > 0.001
                    ]

                    sold_qty = 0.0
                    sold_value = 0.0
                    sell_dates = []
                    needed = match_qty

                    for s in subsequent_sells:
                        take = min(needed, s["rem_qty"])
                        s["rem_qty"] -= take
                        sold_qty += take
                        sold_value += take * float(s["price"])
                        sell_dates.append(str(s["trade_date"]))
                        needed -= take
                        if needed <= 0.001:
                            break

                    cmp = latest_prices.get(underlying, eq_price)

                    if sold_qty >= (match_qty - 0.001):
                        status = "🔴 SOLD"
                        avg_sell_price = sold_value / sold_qty if sold_qty > 0 else 0.0
                        exit_price = avg_sell_price
                        sell_date_str = ", ".join(sorted(set(sell_dates)))
                        eq_pnl = (avg_sell_price - eq_price) * match_qty
                    elif sold_qty > 0.001:
                        held_rem = match_qty - sold_qty
                        status = f"🟡 PARTIAL ({held_rem:.0f} held, {sold_qty:.0f} sold)"
                        avg_sell_price = sold_value / sold_qty
                        exit_price = cmp
                        sell_date_str = ", ".join(sorted(set(sell_dates)))
                        eq_pnl = ((avg_sell_price - eq_price) * sold_qty) + (
                            (cmp - eq_price) * held_rem
                        )
                    else:
                        status = "🟢 STILL HELD"
                        exit_price = cmp
                        sell_date_str = "—"
                        eq_pnl = (cmp - eq_price) * match_qty

                    net_strategy_pnl = fno_loss + eq_pnl
                else:  # SELL (Short CE assigned/delivered)
                    eff_cost_basis = eq_price - loss_per_share
                    status = "⚪ DELIVERED"
                    exit_price = eq_price
                    sell_date_str = eq_date
                    eq_pnl = 0.0
                    net_strategy_pnl = fno_loss

                matched_records.append(
                    {
                        "fy": trade_fy,
                        "underlying": underlying,
                        "instrument_type": inst_label,
                        "expiry_date": exp_str,
                        "strike_price": (
                            float(fd["strike_price"]) if fd.get("strike_price") else 0.0
                        ),
                        "premium_entry": round(premium, 2),
                        "expiry_cash_ltp": round(exp_ltp, 2),
                        "fno_settlement_price": round(settlement_px, 2),
                        "fno_loss": round(fno_loss, 2),
                        "equity_action": expected_action,
                        "equity_trade_date": eq_date,
                        "actual_buy_price": round(eq_price, 2),
                        "quantity": match_qty,
                        "effective_cost_basis": round(eff_cost_basis, 2),
                        "status": status,
                        "exit_or_cmp": round(exit_price, 2),
                        "sell_date": sell_date_str,
                        "equity_pnl": round(eq_pnl, 2),
                        "net_strategy_pnl": round(net_strategy_pnl, 2),
                        "broker": fd.get("broker") or c.get("broker") or "",
                        "txn_match": "matched",
                        "fno_pnl_id": fd.get("id"),
                    }
                )


            else:
                # ── CASE B+C: No delivery transaction found near expiry ──
                # After the expiry-only filter, this means the equity delivery
                # transaction is missing from the transaction ledger.
                # Estimate price from expiry-day LTP.
                est_price = exp_ltp if exp_ltp > 0 else 0.0
                match_qty = fno_qty
                cmp = latest_prices.get(underlying, est_price)
                eff_cost_basis = est_price + loss_per_share if expected_action == "BUY" else est_price - loss_per_share
                eq_pnl = (cmp - est_price) * match_qty if expected_action == "BUY" and est_price > 0 else 0.0
                net_strategy_pnl = fno_loss + eq_pnl

                matched_records.append(
                    {
                        "fy": trade_fy,
                        "underlying": underlying,
                        "instrument_type": inst_label,
                        "expiry_date": exp_str,
                        "strike_price": (
                            float(fd["strike_price"]) if fd.get("strike_price") else 0.0
                        ),
                        "premium_entry": round(premium, 2),
                        "expiry_cash_ltp": round(exp_ltp, 2),
                        "fno_settlement_price": round(settlement_px, 2),
                        "fno_loss": round(fno_loss, 2),
                        "equity_action": expected_action,
                        "equity_trade_date": "—",
                        "actual_buy_price": round(est_price, 2),
                        "quantity": match_qty,
                        "effective_cost_basis": round(eff_cost_basis, 2),
                        "status": "⚠️ UPLOAD DELIVERY TXN",
                        "exit_or_cmp": round(cmp, 2),
                        "sell_date": "—",
                        "equity_pnl": round(eq_pnl, 2),
                        "net_strategy_pnl": round(net_strategy_pnl, 2),
                        "broker": fd.get("broker") or "",
                        "txn_match": "no_txn",
                        "fno_pnl_id": fd.get("id"),
                    }
                )




        # Sort available FYs descending
        available_fys = ["All FYs"] + sorted(list(all_fys_set), reverse=True)

        # Apply FY filter if requested
        selected_fy = fy if fy and fy in available_fys else "All FYs"
        if selected_fy != "All FYs":
            filtered_records = [
                r for r in matched_records if r["fy"] == selected_fy
            ]
        else:
            filtered_records = matched_records

        # Compute summary metrics for filtered records
        total_adverse = len(filtered_records)
        total_fno_loss = sum(r["fno_loss"] for r in filtered_records)
        total_equity_deployed = sum(
            r["actual_buy_price"] * r["quantity"]
            for r in filtered_records
            if r["equity_action"] == "BUY"
        )
        still_held_cnt = sum(
            1 for r in filtered_records if "STILL HELD" in r["status"]
        )
        sold_cnt = sum(1 for r in filtered_records if "SOLD" in r["status"])
        delivered_cnt = sum(
            1 for r in filtered_records if "DELIVERED" in r["status"]
        )
        total_eq_pnl = sum(r["equity_pnl"] for r in filtered_records)
        total_net_pnl = sum(r["net_strategy_pnl"] for r in filtered_records)

        no_txn_cnt = sum(1 for r in filtered_records if r.get("txn_match") == "no_txn")
        mismatch_cnt = sum(1 for r in filtered_records if r.get("txn_match") == "mismatch")
        matched_cnt = sum(1 for r in filtered_records if r.get("txn_match") == "matched")

        summary = {
            "total_adverse_count": total_adverse,
            "total_fno_loss": round(total_fno_loss, 2),
            "total_equity_deployed": round(total_equity_deployed, 2),
            "still_held_count": still_held_cnt,
            "sold_count": sold_cnt,
            "delivered_count": delivered_cnt,
            "total_equity_pnl": round(total_eq_pnl, 2),
            "total_net_strategy_pnl": round(total_net_pnl, 2),
            "matched_txn_count": matched_cnt,
            "mismatch_txn_count": mismatch_cnt,
            "no_txn_count": no_txn_cnt,
        }


        return {
            "summary": summary,
            "available_fys": available_fys,
            "selected_fy": selected_fy,
            "rows": filtered_records,
        }

    finally:
        if close_db:
            db.close()


def check_unresolved_adverse_settlements(
    user_id: int, as_of_date: Optional[str] = None, db: Optional[Session] = None
) -> List[Dict[str, Any]]:
    """
    Returns all unresolved adverse F&O expiry positions where physical delivery shares
    have not yet been recorded in the transactions ledger.
    """
    adv_data = get_adverse_fno_holdings(user_id=user_id, fy="All FYs", db=db)
    rows = adv_data.get("rows", [])
    if as_of_date:
        rows = [r for r in rows if str(r.get("expiry_date", "")) <= str(as_of_date)]
    unresolved = []

    for r in rows:
        if r.get("txn_match") == "no_txn":
            strike = float(r.get("strike_price") or 0.0)
            ltp = float(r.get("actual_buy_price") or r.get("expiry_cash_ltp") or 0.0)
            rec_price = strike if strike > 0 else ltp

            action = r.get("equity_action", "BUY")
            itype = r.get("instrument_type", "")
            exp_date = r.get("expiry_date", "")
            sym = r.get("underlying", "")

            clean_itype = itype.split("(")[0].strip() if "(" in itype else itype
            if strike > 0:
                note = f"From Position Adverse (Physical Settlement - {clean_itype} Strike {strike:.0f} Exp {exp_date})"
            else:
                note = f"From Position Adverse (Physical Settlement - {clean_itype} Exp {exp_date})"

            unresolved.append({
                "fno_pnl_id": r.get("fno_pnl_id"),
                "symbol": sym,
                "expiry_date": exp_date,
                "instrument_type": itype,
                "trade_type": action,
                "quantity": float(r.get("quantity") or 0.0),
                "strike_price": strike,
                "expiry_cash_ltp": ltp,
                "suggested_price": rec_price,
                "fno_loss": float(r.get("fno_loss") or 0.0),
                "broker": r.get("broker") or "Manual",
                "default_note": note,
            })
    return unresolved


def resolve_adverse_settlement(
    user_id: int, payload: Dict[str, Any], db: Optional[Session] = None
) -> Dict[str, Any]:
    """
    Creates the physical delivery equity transaction (BUY or SELL) from an adverse F&O contract.
    Directly writes to `transactions` table with remarks indicating adverse position settlement.
    """
    close_db = False
    if db is None:
        db = SessionLocal()
        close_db = True

    try:
        sym = str(payload.get("symbol", "")).strip().upper()
        trade_date = str(payload.get("trade_date", "")).strip()
        trade_type = str(payload.get("trade_type", "BUY")).strip().upper()
        quantity = float(payload.get("quantity", 0.0))
        price = float(payload.get("price", 0.0))
        broker = str(payload.get("broker", "Manual")).strip() or "Manual"
        remarks = str(payload.get("remarks", "")).strip() or f"From Position Adverse (Physical Settlement - {sym})"

        if not sym or quantity <= 0 or price <= 0 or not trade_date:
            return {"status": "error", "message": "Invalid transaction details for physical settlement"}

        db.execute(
            text("""
                INSERT INTO transactions
                (user_id, symbol, company_name, exchange, isin, segment,
                 trade_date, quantity, price, trade_type,
                 brokerage, tax_charges, broker, source_file, remarks, trade_id)
                VALUES (:uid, :sym, :comp, 'NSE', '', 'EQ',
                        :tdate, :qty, :price, :tt,
                        0, 0, :broker, 'Adverse_Physical_Settlement', :rem, '')
            """),
            {
                "uid": user_id,
                "sym": sym,
                "comp": sym,
                "tdate": trade_date,
                "qty": quantity,
                "price": price,
                "tt": trade_type,
                "broker": broker,
                "rem": remarks,
            }
        )
        db.commit()

        return {
            "status": "success",
            "message": f"Successfully added {trade_type} {quantity:g} {sym} @ ₹{price:.2f} (Physical Settlement)",
            "details": {
                "symbol": sym,
                "trade_type": trade_type,
                "quantity": quantity,
                "price": price,
                "trade_date": trade_date,
                "remarks": remarks,
            }
        }
    except Exception as e:
        if db:
            db.rollback()
        logger.error(f"Failed to resolve adverse settlement: {e}", exc_info=True)
        return {"status": "error", "message": str(e)}
    finally:
        if close_db:
            db.close()

