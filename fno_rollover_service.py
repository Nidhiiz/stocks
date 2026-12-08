"""
fno_rollover_service.py
=======================
Analyzes F&O monthly contracts across two consecutive or selected expiry months
(e.g., October vs November) to determine:
  1. Which positions were rolled over / carried forward into the next month.
  2. Which positions were NOT carried forward (closed/expired with their final P&L/Loss).
  3. Which positions were converted into physical demat delivery (adverse settlements).
"""

from __future__ import annotations

import logging
from datetime import datetime, date
from typing import Optional
from sqlalchemy import text
from backend.database import SessionLocal

logger = logging.getLogger(__name__)


def _next_month_str(ym_str: str) -> str:
    """Return next month in 'YYYY-MM' format from 'YYYY-MM'."""
    try:
        parts = ym_str.split("-")
        y = int(parts[0])
        m = int(parts[1])
        if m == 12:
            return f"{y + 1:04d}-01"
        return f"{y:04d}-{m + 1:02d}"
    except Exception:
        return ""


def get_available_fno_expiry_months(user_id: int) -> list[str]:
    """Retrieve distinct expiry months ('YYYY-MM') available in user's F&O records."""
    db = SessionLocal()
    try:
        rows = db.execute(
            text("""
                SELECT DISTINCT SUBSTR(expiry_date, 1, 7) AS ym
                FROM fno_transactions
                WHERE user_id = :uid AND expiry_date IS NOT NULL AND LENGTH(expiry_date) >= 7
                UNION
                SELECT DISTINCT SUBSTR(expiry_date, 1, 7) AS ym
                FROM fno_pnl
                WHERE user_id = :uid AND expiry_date IS NOT NULL AND LENGTH(expiry_date) >= 7
                UNION
                SELECT DISTINCT SUBSTR(expiry_date, 1, 7) AS ym
                FROM fno_open_positions
                WHERE user_id = :uid AND expiry_date IS NOT NULL AND LENGTH(expiry_date) >= 7
                ORDER BY ym DESC
            """),
            {"uid": user_id}
        ).fetchall()

        months = [r.ym for r in rows if r.ym and len(r.ym) == 7 and r.ym[:4].isdigit()]
        return months
    except Exception as e:
        logger.error(f"[RolloverService] get_available_fno_expiry_months error: {e}")
        return []
    finally:
        db.close()


def get_rollover_analysis(
    user_id: int,
    source_month: Optional[str] = None,
    target_month: Optional[str] = None
) -> dict:
    """
    Analyzes positions with expiry in source_month (e.g. '2026-10') and checks whether
    a corresponding rollover position exists in target_month (e.g. '2026-11').
    """
    avail_months = get_available_fno_expiry_months(user_id)
    if not avail_months:
        return {
            "available_months": [],
            "source_month": source_month or "",
            "target_month": target_month or "",
            "summary": {
                "total_positions": 0,
                "rolled_count": 0,
                "not_rolled_count": 0,
                "not_rolled_loss": 0.0,
                "not_rolled_net_pnl": 0.0,
                "total_source_pnl": 0.0
            },
            "rows": []
        }

    # Default source month: user selection -> or latest month with data
    if not source_month or source_month not in avail_months:
        # Check if '2026-10' (or current year-10) is present
        cur_year = date.today().year
        preferred_oct = f"{cur_year}-10"
        if preferred_oct in avail_months:
            source_month = preferred_oct
        else:
            source_month = avail_months[0]

    # Default target month: next calendar month
    if not target_month:
        target_month = _next_month_str(source_month)

    db = SessionLocal()
    try:
        # 1. Fetch Source Month Closed Positions from fno_pnl
        pnl_rows = db.execute(
            text("""
                SELECT
                    underlying,
                    instrument_type,
                    expiry_date,
                    strike_price,
                    SUM(quantity) AS total_qty,
                    SUM(buy_price * quantity) / NULLIF(SUM(quantity), 0) AS avg_buy_price,
                    SUM(sell_price * quantity) / NULLIF(SUM(quantity), 0) AS avg_sell_price,
                    SUM(gross_pnl) AS total_pnl,
                    MIN(buy_date) AS first_buy,
                    MAX(sell_date) AS last_sell
                FROM fno_pnl
                WHERE user_id = :uid
                  AND expiry_date LIKE :src_pat
                GROUP BY underlying, instrument_type, expiry_date, strike_price
            """),
            {"uid": user_id, "src_pat": f"{source_month}%"}
        ).fetchall()

        # 2. Fetch Source Month Transactions (for any trade not fully closed in fno_pnl)
        src_txn_rows = db.execute(
            text("""
                SELECT
                    underlying,
                    instrument_type,
                    expiry_date,
                    strike_price,
                    SUM(CASE WHEN trade_type = 'BUY' THEN quantity ELSE 0 END) AS buy_qty,
                    SUM(CASE WHEN trade_type = 'SELL' THEN quantity ELSE 0 END) AS sell_qty,
                    SUM(CASE WHEN trade_type = 'BUY' THEN quantity * price ELSE 0 END) AS buy_val,
                    SUM(CASE WHEN trade_type = 'SELL' THEN quantity * price ELSE 0 END) AS sell_val
                FROM fno_transactions
                WHERE user_id = :uid
                  AND expiry_date LIKE :src_pat
                GROUP BY underlying, instrument_type, expiry_date, strike_price
            """),
            {"uid": user_id, "src_pat": f"{source_month}%"}
        ).fetchall()

        # 3. Fetch Target Month Candidates from:
        #    a) fno_transactions (trades executed in target month)
        tgt_txn_rows = db.execute(
            text("""
                SELECT
                    underlying,
                    instrument_type,
                    expiry_date,
                    strike_price,
                    trade_type,
                    SUM(quantity) AS qty,
                    SUM(quantity * price) / NULLIF(SUM(quantity), 0) AS avg_price,
                    MIN(trade_date) AS first_trade,
                    MAX(trade_date) AS last_trade
                FROM fno_transactions
                WHERE user_id = :uid
                  AND expiry_date LIKE :tgt_pat
                GROUP BY underlying, instrument_type, expiry_date, strike_price, trade_type
            """),
            {"uid": user_id, "tgt_pat": f"{target_month}%"}
        ).fetchall()

        #    b) fno_open_positions (positions currently held in target month)
        tgt_open_rows = db.execute(
            text("""
                SELECT
                    underlying,
                    instrument_type,
                    expiry_date,
                    strike_price,
                    quantity,
                    buy_price,
                    sell_price,
                    net_price
                FROM fno_open_positions
                WHERE user_id = :uid
                  AND expiry_date LIKE :tgt_pat
            """),
            {"uid": user_id, "tgt_pat": f"{target_month}%"}
        ).fetchall()

        # 4. Check Adverse Physical Settlements (converted into demat cash shares)
        adverse_unds = set()
        try:
            from backend.services.adverse_position_service import get_adverse_fno_holdings
            adverse_list = get_adverse_fno_holdings(user_id) or []
            for adv in adverse_list:
                adv_und = str(adv.get("underlying", "")).strip().upper()
                adv_exp = str(adv.get("expiry_date", ""))
                if adv_und and adv_exp.startswith(source_month):
                    adverse_unds.add((adv_und, str(adv.get("instrument_type", "")).upper()))
        except Exception as adv_e:
            logger.debug(f"[RolloverService] adverse holdings check: {adv_e}")

    finally:
        db.close()

    # Index target month candidates by (underlying_clean, instrument_type)
    tgt_map: dict[tuple[str, str], list[dict]] = {}

    for r in tgt_open_rows:
        und = str(r.underlying or "").strip().upper()
        itype = str(r.instrument_type or "").strip().upper()
        key = (und, itype)
        tgt_map.setdefault(key, []).append({
            "expiry_date": str(r.expiry_date or "")[:10],
            "strike_price": float(r.strike_price or 0.0),
            "qty": float(r.quantity or 0.0),
            "entry_price": float(r.net_price or r.buy_price or r.sell_price or 0.0),
            "source": "Open Position",
        })

    for r in tgt_txn_rows:
        und = str(r.underlying or "").strip().upper()
        itype = str(r.instrument_type or "").strip().upper()
        key = (und, itype)
        # Avoid duplicate if already in open positions
        already = any(
            x["expiry_date"] == str(r.expiry_date or "")[:10]
            and abs(x["strike_price"] - float(r.strike_price or 0.0)) < 0.01
            for x in tgt_map.get(key, [])
        )
        if not already:
            tgt_map.setdefault(key, []).append({
                "expiry_date": str(r.expiry_date or "")[:10],
                "strike_price": float(r.strike_price or 0.0),
                "qty": float(r.qty or 0.0),
                "entry_price": float(r.avg_price or 0.0),
                "source": "Executed Trade",
            })

    # Build Source month contracts map
    src_contracts: dict[tuple, dict] = {}

    for r in pnl_rows:
        und = str(r.underlying or "").strip().upper()
        itype = str(r.instrument_type or "").strip().upper()
        strike = float(r.strike_price or 0.0)
        exp = str(r.expiry_date or "")[:10]
        key = (und, itype, strike, exp)
        src_contracts[key] = {
            "underlying": und,
            "instrument_type": itype,
            "strike_price": strike,
            "expiry_date": exp,
            "quantity": float(r.total_qty or 0.0),
            "avg_buy_price": float(r.avg_buy_price or 0.0),
            "avg_sell_price": float(r.avg_sell_price or 0.0),
            "gross_pnl": float(r.total_pnl or 0.0),
        }

    # Overlay any source transactions not yet in pnl
    for r in src_txn_rows:
        und = str(r.underlying or "").strip().upper()
        itype = str(r.instrument_type or "").strip().upper()
        strike = float(r.strike_price or 0.0)
        exp = str(r.expiry_date or "")[:10]
        key = (und, itype, strike, exp)
        if key not in src_contracts:
            buy_q = float(r.buy_qty or 0.0)
            sell_q = float(r.sell_qty or 0.0)
            buy_v = float(r.buy_val or 0.0)
            sell_v = float(r.sell_val or 0.0)
            qty = max(buy_q, sell_q)
            avg_b = (buy_v / buy_q) if buy_q > 0 else 0.0
            avg_s = (sell_v / sell_q) if sell_q > 0 else 0.0
            pnl = sell_v - buy_v if (buy_q > 0 and sell_q > 0) else 0.0
            src_contracts[key] = {
                "underlying": und,
                "instrument_type": itype,
                "strike_price": strike,
                "expiry_date": exp,
                "quantity": qty,
                "avg_buy_price": avg_b,
                "avg_sell_price": avg_s,
                "gross_pnl": pnl,
            }

    # Process and Match with Target Month
    result_rows = []
    total_rolled = 0
    total_not_rolled = 0
    not_rolled_losses = 0.0
    not_rolled_net_pnl = 0.0
    total_source_pnl = 0.0

    for key, src in sorted(src_contracts.items(), key=lambda x: (x[0][0], x[0][1])):
        und = src["underlying"]
        itype = src["instrument_type"]
        strike = src["strike_price"]
        src_exp = src["expiry_date"]
        src_pnl = round(src["gross_pnl"], 2)
        total_source_pnl += src_pnl

        # Contract display string
        if itype == "FUT":
            src_contract_disp = "FUT"
        else:
            src_contract_disp = f"{int(strike) if strike.is_integer() else strike:.1f} {itype}"

        # Match in target month
        candidates = tgt_map.get((und, itype), [])

        is_carried = False
        match_info = None

        if candidates:
            # For Options: prefer exact strike match, otherwise closest strike
            if itype in ("CE", "PE"):
                exact = [c for c in candidates if abs(c["strike_price"] - strike) < 0.01]
                if exact:
                    match_info = exact[0]
                    match_info["type_match"] = "Exact Strike Rollover"
                else:
                    # Pick closest strike
                    closest = min(candidates, key=lambda c: abs(c["strike_price"] - strike))
                    match_info = closest
                    match_info["type_match"] = f"Strike Shift ({closest['strike_price']:.0f})"
            else:
                # Futures: any target FUT for this underlying
                match_info = candidates[0]
                match_info["type_match"] = "FUT Rollover"

            is_carried = True

        # Check physical settlement
        is_physical = (und, itype) in adverse_unds

        if is_carried:
            total_rolled += 1
            status_badge = "✅ Rolled Over"
            tgt_disp = (
                f"{match_info['strike_price']:.0f} {itype}"
                if itype in ("CE", "PE") else "FUT"
            )
            tgt_exp = match_info.get("expiry_date", "")
            tgt_qty = match_info.get("qty", 0.0)
            tgt_price = match_info.get("entry_price", 0.0)

            # Roll spread / cost: difference in premium/price
            if itype == "FUT":
                # For long FUT: Nov Buy - Oct Sell (positive = roll debit/cost)
                roll_cost = round(tgt_price - src["avg_sell_price"], 2) if (tgt_price and src["avg_sell_price"]) else None
            else:
                # For options: Nov Entry - Oct Exit
                roll_cost = round(tgt_price - src["avg_sell_price"], 2) if (tgt_price and src["avg_sell_price"]) else None

            row_data = {
                "underlying": und,
                "instrument_type": itype,
                "oct_contract": src_contract_disp,
                "oct_expiry": src_exp,
                "oct_qty": int(src["quantity"]) if src["quantity"].is_integer() else src["quantity"],
                "oct_buy_avg": round(src["avg_buy_price"], 2),
                "oct_sell_avg": round(src["avg_sell_price"], 2),
                "oct_pnl": src_pnl,
                "is_loss": (src_pnl < 0),
                "status": status_badge,
                "is_carried_forward": True,
                "is_physical_delivery": False,
                "match_type": match_info.get("type_match", "Rolled"),
                "nov_contract": f"{tgt_disp} ({tgt_exp})",
                "nov_qty": int(tgt_qty) if float(tgt_qty).is_integer() else tgt_qty,
                "nov_entry_price": round(tgt_price, 2) if tgt_price else None,
                "roll_spread": roll_cost,
                "nov_status": match_info.get("source", "Traded"),
            }
        elif is_physical:
            total_not_rolled += 1
            not_rolled_net_pnl += src_pnl
            if src_pnl < 0:
                not_rolled_losses += abs(src_pnl)

            status_badge = "📦 Physical Delivery Taken"
            row_data = {
                "underlying": und,
                "instrument_type": itype,
                "oct_contract": src_contract_disp,
                "oct_expiry": src_exp,
                "oct_qty": int(src["quantity"]) if src["quantity"].is_integer() else src["quantity"],
                "oct_buy_avg": round(src["avg_buy_price"], 2),
                "oct_sell_avg": round(src["avg_sell_price"], 2),
                "oct_pnl": src_pnl,
                "is_loss": (src_pnl < 0),
                "status": status_badge,
                "is_carried_forward": False,
                "is_physical_delivery": True,
                "match_type": "Demat Delivery",
                "nov_contract": "— (Converted to Demat Shares)",
                "nov_qty": "—",
                "nov_entry_price": None,
                "roll_spread": None,
                "nov_status": "Assigned in Equity",
            }
        else:
            total_not_rolled += 1
            not_rolled_net_pnl += src_pnl
            if src_pnl < 0:
                not_rolled_losses += abs(src_pnl)

            status_badge = "❌ NOT Carried Forward"
            row_data = {
                "underlying": und,
                "instrument_type": itype,
                "oct_contract": src_contract_disp,
                "oct_expiry": src_exp,
                "oct_qty": int(src["quantity"]) if src["quantity"].is_integer() else src["quantity"],
                "oct_buy_avg": round(src["avg_buy_price"], 2),
                "oct_sell_avg": round(src["avg_sell_price"], 2),
                "oct_pnl": src_pnl,
                "is_loss": (src_pnl < 0),
                "status": status_badge,
                "is_carried_forward": False,
                "is_physical_delivery": False,
                "match_type": "None",
                "nov_contract": "—",
                "nov_qty": "—",
                "nov_entry_price": None,
                "roll_spread": None,
                "nov_status": "No Nov Position",
            }

        result_rows.append(row_data)

    return {
        "available_months": avail_months,
        "source_month": source_month,
        "target_month": target_month,
        "summary": {
            "total_positions": len(result_rows),
            "rolled_count": total_rolled,
            "not_rolled_count": total_not_rolled,
            "not_rolled_loss": round(not_rolled_losses, 2),
            "not_rolled_net_pnl": round(not_rolled_net_pnl, 2),
            "total_source_pnl": round(total_source_pnl, 2),
        },
        "rows": result_rows,
    }
