"""
fno_position_matrix_service.py
==============================
Backend service for F&O 12-Month Financial Year Position Tracking Matrix.

Provides:
  1. 12-Month FY Matrix of P&L per Underlying with Row Totals (FY Net) and Column Totals (Monthly Net) + Grand Total.
  2. Carry-Forward / Rollover attribution:
     - Loss Carried Forward (Rolled)
     - Profit Carried Forward (Rolled)
     - New Position (Fresh Entry)
     - Exited / Closed (Booked profit/loss without carry-forward)
     - Open / Active (Live MTM for current month)
  3. Cell-level drill-down: "Why this value appeared" mathematical & trade breakdown.
  4. Position-level lifecycle dossier: Complete FY story for an underlying (rollover chain, contracts, trade history).
"""

from __future__ import annotations

import logging
from datetime import datetime, date
from typing import Optional, Dict, Any, List
from sqlalchemy import text
from backend.database import SessionLocal

logger = logging.getLogger(__name__)


def _normalize_ym(val: Any) -> str:
    """Safely extract YYYY-MM from various date/string formats."""
    if not val:
        return ""
    s = str(val).strip()
    if len(s) >= 7 and s[:4].isdigit() and s[4] == "-":
        return s[:7]
    for fmt in ("%d-%b-%Y", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y", "%d-%b-%y", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(s[:11].strip(), fmt)
            return dt.strftime("%Y-%m")
        except Exception:
            pass
    return s[:7] if len(s) >= 7 else ""


def _month_abbr(ym_str: str) -> str:
    """Convert '2026-10' -> 'Oct 26'."""
    try:
        dt = datetime.strptime(ym_str, "%Y-%m")
        return dt.strftime("%b %y")
    except Exception:
        return ym_str


def get_current_fy_label() -> str:
    """Return current Indian FY label, e.g. 'FY 2026-27'."""
    today = date.today()
    if today.month >= 4:
        start_year = today.year
    else:
        start_year = today.year - 1
    return f"FY {start_year}-{str(start_year + 1)[-2:]}"


def parse_fy_bounds(fy_label: Optional[str]) -> tuple[str, str, str, list[dict]]:
    """
    Given 'FY 2026-27', return (fy_label, fy_start_date, fy_end_date, list_of_12_months).
    """
    today = date.today()
    if not fy_label or not fy_label.startswith("FY"):
        fy_label = get_current_fy_label()

    try:
        parts = fy_label.replace("FY", "").strip().split("-")
        start_year = int(parts[0].strip())
        end_year = start_year + 1
    except Exception:
        if today.month >= 4:
            start_year = today.year
        else:
            start_year = today.year - 1
        end_year = start_year + 1
        fy_label = f"FY {start_year}-{str(end_year)[-2:]}"

    fy_start = f"{start_year:04d}-04-01"
    fy_end = f"{end_year:04d}-03-31"

    months = []
    # Apr to Dec of start_year
    for m in range(4, 13):
        ym = f"{start_year:04d}-{m:02d}"
        months.append({
            "key": ym,
            "month_num": m,
            "label": _month_abbr(ym),
            "full_name": datetime.strptime(ym, "%Y-%m").strftime("%B %Y")
        })
    # Jan to Mar of end_year
    for m in range(1, 4):
        ym = f"{end_year:04d}-{m:02d}"
        months.append({
            "key": ym,
            "month_num": m,
            "label": _month_abbr(ym),
            "full_name": datetime.strptime(ym, "%Y-%m").strftime("%B %Y")
        })

    return fy_label, fy_start, fy_end, months


def get_fno_tracking_matrix(user_id: int, fy_label: Optional[str] = None) -> dict:
    """
    Build the full 12-month FY tracking matrix for user's F&O positions.
    """
    fy_label, fy_start, fy_end, months = parse_fy_bounds(fy_label)
    cur_ym = date.today().strftime("%Y-%m")

    # 1. Fetch live open positions (which calculates net open contracts from transactions + fetches live quotes & MTM P&L)
    open_positions: list[dict] = []
    try:
        from backend.routers.fno_positions import _get_fno_positions_sync
        open_positions = _get_fno_positions_sync(user_id) or []
    except Exception as e:
        logger.warning(f"[FnoMatrixService] _get_fno_positions_sync error: {e}")

    db = SessionLocal()
    try:
        # If live positions engine returned empty, fallback to fno_open_positions DB table
        if not open_positions:
            open_rows = db.execute(
                text("""
                    SELECT
                        id, symbol, underlying, instrument_type, expiry_date, strike_price,
                        open_qty, avg_price, closing_price, unrealized_pnl, as_of_date, trade_date, broker
                    FROM fno_open_positions
                    WHERE user_id = :uid
                      AND (
                          (expiry_date IS NOT NULL AND expiry_date >= :fstart AND expiry_date <= :fend)
                          OR (expiry_date IS NOT NULL AND expiry_date >= :cur_ym)
                          OR (open_qty IS NOT NULL AND ABS(open_qty) > 0.001)
                      )
                """),
                {"uid": user_id, "fstart": fy_start, "fend": fy_end, "cur_ym": f"{cur_ym}-01"}
            ).fetchall()
            open_positions = [dict(r._mapping) for r in open_rows]

        # 2. Closed Trades from fno_pnl
        pnl_rows = db.execute(
            text("""
                SELECT
                    id, symbol, underlying, instrument_type, expiry_date, strike_price,
                    buy_date, sell_date, buy_price, sell_price, quantity, gross_pnl, broker
                FROM fno_pnl
                WHERE user_id = :uid
                  AND (
                      (expiry_date IS NOT NULL AND expiry_date >= :fstart AND expiry_date <= :fend)
                      OR (sell_date IS NOT NULL AND sell_date >= :fstart AND sell_date <= :fend)
                  )
                ORDER BY sell_date ASC, id ASC
            """),
            {"uid": user_id, "fstart": fy_start, "fend": fy_end}
        ).fetchall()

        # 3. Transactions for trade timestamp & volume context
        txn_rows = db.execute(
            text("""
                SELECT
                    id, symbol, underlying, instrument_type, expiry_date, strike_price,
                    trade_date, trade_type, quantity, price, brokerage, tax_charges, broker, trade_id
                FROM fno_transactions
                WHERE user_id = :uid
                  AND (
                      (trade_date >= :fstart AND trade_date <= :fend)
                      OR (expiry_date >= :fstart AND expiry_date <= :fend)
                  )
                ORDER BY trade_date ASC, id ASC
            """),
            {"uid": user_id, "fstart": fy_start, "fend": fy_end}
        ).fetchall()

        # 4. Discover all distinct available FY labels for this user
        all_exp_rows = db.execute(
            text("""
                SELECT DISTINCT SUBSTR(expiry_date, 1, 7) AS ym
                FROM fno_transactions
                WHERE user_id = :uid AND expiry_date IS NOT NULL AND LENGTH(expiry_date) >= 7
                UNION
                SELECT DISTINCT SUBSTR(expiry_date, 1, 7) AS ym
                FROM fno_pnl
                WHERE user_id = :uid AND expiry_date IS NOT NULL AND LENGTH(expiry_date) >= 7
            """),
            {"uid": user_id}
        ).fetchall()

    except Exception as e:
        logger.error(f"[FnoMatrixService] DB query error for user {user_id}: {e}", exc_info=True)
        return {
            "fy_label": fy_label,
            "available_fys": [get_current_fy_label()],
            "months": months,
            "matrix": [],
            "column_totals": {},
            "summary": {},
            "error": str(e)
        }
    finally:
        db.close()

    # Determine available FY list from discovered months
    available_fys_set = {get_current_fy_label()}
    for r in all_exp_rows:
        ym = _normalize_ym(r.ym)
        if ym and len(ym) == 7 and ym[:4].isdigit():
            y = int(ym[:4])
            m = int(ym[5:7])
            fy_s = y if m >= 4 else (y - 1)
            available_fys_set.add(f"FY {fy_s}-{str(fy_s + 1)[-2:]}")
    available_fys = sorted(list(available_fys_set), reverse=True)

    month_keys = [m["key"] for m in months]
    month_key_set = set(month_keys)

    # -------------------------------------------------------------------------
    # Organize data by Underlying -> Month
    # -------------------------------------------------------------------------
    data_by_und: Dict[str, Dict[str, Dict[str, list]]] = {}

    def _ensure_und(und: str):
        if und not in data_by_und:
            data_by_und[und] = {m: {"closed": [], "open": [], "txns": []} for m in month_keys}

    # Group Closed Trades
    for r in pnl_rows:
        und = str(r.underlying or "").strip().upper()
        if not und:
            continue
        _ensure_und(und)
        ym = _normalize_ym(r.expiry_date) or _normalize_ym(r.sell_date)
        if ym in month_key_set:
            data_by_und[und][ym]["closed"].append(dict(r._mapping))

    # Group Live Open Positions
    total_active_unrealized_mtm = 0.0
    for o in open_positions:
        und = str(o.get("underlying") or "").strip().upper()
        if not und:
            continue
        _ensure_und(und)
        exp = str(o.get("expiry_date") or "").strip()
        ym = _normalize_ym(exp) if exp else cur_ym
        # If open position expiry is not directly in this FY, pin it to current active month
        if ym not in month_key_set:
            ym = cur_ym if cur_ym in month_key_set else month_keys[-1]
        data_by_und[und][ym]["open"].append(o)

        unr_val = float(o.get("live_pnl") if o.get("live_pnl") is not None else (o.get("unrealized_pnl") or 0.0))
        total_active_unrealized_mtm += unr_val

    # Group Transactions
    for r in txn_rows:
        und = str(r.underlying or "").strip().upper()
        if not und:
            continue
        _ensure_und(und)
        ym = _normalize_ym(r.expiry_date) or _normalize_ym(r.trade_date)
        if ym in month_key_set:
            data_by_und[und][ym]["txns"].append(dict(r._mapping))

    # -------------------------------------------------------------------------
    # Build Matrix Rows & Rollover Analysis
    # -------------------------------------------------------------------------
    matrix_rows = []
    col_totals = {m: 0.0 for m in month_keys}
    col_realized = {m: 0.0 for m in month_keys}
    col_unrealized = {m: 0.0 for m in month_keys}

    total_fy_loss_carried = 0.0
    total_fy_profit_carried = 0.0
    loss_carried_count = 0
    profit_carried_count = 0
    new_positions_count = 0
    exited_positions_count = 0

    for und in sorted(data_by_und.keys()):
        months_dict = {}
        und_total_pnl = 0.0
        und_loss_carried = 0.0
        und_profit_carried = 0.0
        active_months_count = 0

        # Pre-calculate each month's gross P&L and contract stats
        month_summaries = {}
        for m_idx, m_key in enumerate(month_keys):
            closed_trades = data_by_und[und][m_key]["closed"]
            open_pos = data_by_und[und][m_key]["open"]
            txns = data_by_und[und][m_key]["txns"]

            realized = sum(float(c.get("gross_pnl") or 0.0) for c in closed_trades)
            unrealized = sum(
                float(o.get("live_pnl") if o.get("live_pnl") is not None else (o.get("unrealized_pnl") or 0.0))
                for o in open_pos
            )
            has_activity = (len(closed_trades) > 0 or len(open_pos) > 0 or len(txns) > 0)
            month_pnl = realized + (unrealized if m_key >= cur_ym else 0.0)

            month_summaries[m_idx] = {
                "ym": m_key,
                "has_activity": has_activity,
                "closed": closed_trades,
                "open": open_pos,
                "txns": txns,
                "realized": round(realized, 2),
                "unrealized": round(unrealized, 2),
                "total_pnl": round(month_pnl, 2),
            }

        # Analyze carry-forward / rollover across consecutive months
        for m_idx, m_key in enumerate(month_keys):
            curr_data = month_summaries[m_idx]
            if not curr_data["has_activity"]:
                months_dict[m_key] = {
                    "pnl": None,
                    "realized_pnl": 0.0,
                    "unrealized_pnl": 0.0,
                    "status": "NONE",
                    "status_badge": "—",
                    "status_code": "EMPTY",
                    "contracts_count": 0,
                    "why_breakdown": None
                }
                continue

            active_months_count += 1
            m_pnl = curr_data["total_pnl"]
            und_total_pnl += m_pnl
            col_totals[m_key] += m_pnl
            col_realized[m_key] += curr_data["realized"]
            col_unrealized[m_key] += curr_data["unrealized"]

            # Check next month activity (Carry Forward)
            has_next = False
            next_contracts_disp = ""
            if m_idx < len(month_keys) - 1:
                next_summary = month_summaries[m_idx + 1]
                if next_summary["has_activity"]:
                    has_next = True
                    # Describe target contracts
                    next_open = next_summary["open"]
                    next_txns = next_summary["txns"]
                    if next_open:
                        next_contracts_disp = f"{next_open[0].get('instrument_type','')} {next_open[0].get('strike_price',0):.0f}"
                    elif next_txns:
                        next_contracts_disp = f"{next_txns[0].get('instrument_type','')} {next_txns[0].get('strike_price',0):.0f}"

            # Check prior month activity (Fresh Entry / New)
            has_prev = False
            if m_idx > 0:
                has_prev = month_summaries[m_idx - 1]["has_activity"]

            # Classify Status
            is_cur_active = (m_key == cur_ym and len(curr_data["open"]) > 0)
            if is_cur_active:
                status_code = "OPEN"
                status_badge = "⏸️ Live Open"
            elif has_next:
                if m_pnl < 0:
                    status_code = "LOSS_CARRIED"
                    status_badge = "🔄 Loss Rolled"
                    und_loss_carried += m_pnl
                    total_fy_loss_carried += m_pnl
                    loss_carried_count += 1
                else:
                    status_code = "PROFIT_CARRIED"
                    status_badge = "🔄 Profit Rolled"
                    und_profit_carried += m_pnl
                    total_fy_profit_carried += m_pnl
                    profit_carried_count += 1
            elif not has_prev:
                status_code = "NEW"
                status_badge = "🆕 Fresh Entry"
                new_positions_count += 1
            else:
                if m_pnl < 0:
                    status_code = "LOSS_EXITED"
                    status_badge = "🏁 Loss Closed"
                else:
                    status_code = "PROFIT_EXITED"
                    status_badge = "🏁 Profit Exited"
                exited_positions_count += 1

            # Build detailed "Why this value appeared" component breakdown
            components = []
            formula_parts = []

            for c in curr_data["closed"]:
                sym = c.get("symbol") or f"{und} {c.get('strike_price',0):.0f} {c.get('instrument_type','')}"
                qty = float(c.get("quantity") or 0.0)
                bp = float(c.get("buy_price") or 0.0)
                sp = float(c.get("sell_price") or 0.0)
                pnl = float(c.get("gross_pnl") or 0.0)
                bval = bp * qty
                sval = sp * qty

                # Rollover leg hint
                if has_next:
                    c_status = f"🔄 Rolled to next month ({next_contracts_disp or 'Rolled'})"
                else:
                    c_status = "🏁 Closed & Exited (Not Carried Forward)"

                components.append({
                    "contract": sym,
                    "instrument": c.get("instrument_type", ""),
                    "strike": float(c.get("strike_price") or 0.0),
                    "expiry": str(c.get("expiry_date") or "")[:10],
                    "quantity": int(qty) if qty.is_integer() else qty,
                    "buy_date": str(c.get("buy_date") or ""),
                    "buy_price": round(bp, 2),
                    "buy_value": round(bval, 2),
                    "sell_date": str(c.get("sell_date") or ""),
                    "sell_price": round(sp, 2),
                    "sell_value": round(sval, 2),
                    "realized_pnl": round(pnl, 2),
                    "unrealized_pnl": 0.0,
                    "action_status": c_status
                })
                sign = "+" if pnl >= 0 else ""
                formula_parts.append(f"{sym}: {sign}₹{pnl:,.2f}")

            for o in curr_data["open"]:
                sym = o.get("symbol") or f"{und} {o.get('strike_price',0):.0f} {o.get('instrument_type','')}"
                qty = float(o.get("open_qty") or 0.0)
                avg_p = float(o.get("avg_price") or 0.0)
                cl_p = float(o.get("live_price") or o.get("closing_price") or o.get("ltp") or 0.0)
                unr_pnl = float(o.get("live_pnl") if o.get("live_pnl") is not None else (o.get("unrealized_pnl") or 0.0))

                components.append({
                    "contract": sym,
                    "instrument": o.get("instrument_type", ""),
                    "strike": float(o.get("strike_price") or 0.0),
                    "expiry": str(o.get("expiry_date") or "")[:10],
                    "quantity": int(qty) if qty.is_integer() else qty,
                    "buy_date": str(o.get("trade_date") or o.get("as_of_date") or ""),
                    "buy_price": round(avg_p, 2),
                    "buy_value": round(avg_p * abs(qty), 2),
                    "sell_date": "— (LIVE OPEN)",
                    "sell_price": round(cl_p, 2),
                    "sell_value": round(cl_p * abs(qty), 2),
                    "realized_pnl": 0.0,
                    "unrealized_pnl": round(unr_pnl, 2),
                    "action_status": "⏸️ Live Open in Portfolio"
                })
                sign = "+" if unr_pnl >= 0 else ""
                formula_parts.append(f"{sym} [Live MTM]: {sign}₹{unr_pnl:,.2f}")

            why_formula = (
                f"Net Month P&L = Realized (₹{curr_data['realized']:,.2f}) + "
                f"Live Unrealized MTM (₹{curr_data['unrealized']:,.2f}) = ₹{m_pnl:,.2f}"
            )

            months_dict[m_key] = {
                "pnl": m_pnl,
                "realized_pnl": curr_data["realized"],
                "unrealized_pnl": curr_data["unrealized"],
                "status": status_code,
                "status_badge": status_badge,
                "contracts_count": len(components),
                "why_breakdown": {
                    "formula": why_formula,
                    "components_summary": " | ".join(formula_parts[:3]) + ("..." if len(formula_parts) > 3 else ""),
                    "components": components
                }
            }

        # Build Full Position Lifecycle Dossier for this Underlying
        rollover_chain = []
        for m_idx, m_key in enumerate(month_keys):
            m_cell = months_dict[m_key]
            if m_cell["status"] != "NONE":
                rollover_chain.append({
                    "month_key": m_key,
                    "month_label": _month_abbr(m_key),
                    "pnl": m_cell["pnl"],
                    "status_code": m_cell["status"],
                    "status_badge": m_cell["status_badge"],
                    "contracts_count": m_cell["contracts_count"],
                    "components": m_cell.get("why_breakdown", {}).get("components", [])
                })

        lifecycle = {
            "underlying": und,
            "fy_total_pnl": round(und_total_pnl, 2),
            "months_active": active_months_count,
            "loss_carried_forward": round(und_loss_carried, 2),
            "profit_carried_forward": round(und_profit_carried, 2),
            "rollover_chain": rollover_chain,
        }

        # Only include if underlying has at least one active month
        if active_months_count > 0:
            matrix_rows.append({
                "underlying": und,
                "months": months_dict,
                "fy_total_pnl": round(und_total_pnl, 2),
                "lifecycle": lifecycle
            })

    # Sort matrix rows by absolute FY Total P&L descending
    matrix_rows.sort(key=lambda x: abs(x["fy_total_pnl"]), reverse=True)

    # Grand Total across all rows
    grand_total_pnl = sum(r["fy_total_pnl"] for r in matrix_rows)

    # Build Dedicated Rollover, Exited, New, and Open Ledgers
    rollover_ledger = []
    exited_ledger = []
    new_positions_ledger = []
    open_positions_ledger = []

    for r in matrix_rows:
        und = r["underlying"]
        m_dict = r["months"]
        for m_idx, m_key in enumerate(month_keys):
            m_cell = m_dict.get(m_key, {})
            st_code = m_cell.get("status")
            if st_code in ("LOSS_CARRIED", "PROFIT_CARRIED"):
                next_m_idx = m_idx + 1
                if next_m_idx < len(month_keys):
                    next_m_key = month_keys[next_m_idx]
                    next_cell = m_dict.get(next_m_key, {})
                    next_pnl = next_cell.get("pnl")

                    if next_m_key == cur_ym and next_cell.get("status") == "OPEN":
                        n_sign = "+" if (next_pnl or 0) >= 0 else ""
                        outcome_text = f"⏸️ Live Open in {_month_abbr(next_m_key)} ({n_sign}₹{next_pnl:,.0f} MTM)"
                        outcome_type = "LIVE_OPEN"
                    elif next_pnl is not None:
                        if st_code == "LOSS_CARRIED":
                            if next_pnl > 0:
                                outcome_text = f"🟢 Recovered (+₹{next_pnl:,.0f} in {_month_abbr(next_m_key)})"
                                outcome_type = "RECOVERED"
                            else:
                                outcome_text = f"🔴 Compounded Loss (-₹{abs(next_pnl):,.0f} in {_month_abbr(next_m_key)})"
                                outcome_type = "COMPOUNDED"
                        else:  # PROFIT_CARRIED
                            if next_pnl >= 0:
                                outcome_text = f"🟢 Continued Profit (+₹{next_pnl:,.0f} in {_month_abbr(next_m_key)})"
                                outcome_type = "PROFIT_CONTINUED"
                            else:
                                outcome_text = f"🔴 Gave Back to Loss (-₹{abs(next_pnl):,.0f} in {_month_abbr(next_m_key)})"
                                outcome_type = "GAVE_BACK"
                    else:
                        outcome_text = f"Closed in {_month_abbr(next_m_key)}"
                        outcome_type = "CLOSED"

                    src_comps = m_cell.get("why_breakdown", {}).get("components", [])
                    tgt_comps = next_cell.get("why_breakdown", {}).get("components", [])

                    src_str = ", ".join([c.get("contract", "") for c in src_comps[:3]])
                    tgt_str = ", ".join([c.get("contract", "") for c in tgt_comps[:3]]) if tgt_comps else "—"

                    c_pnl = float(m_cell.get("pnl") or 0.0)
                    t_pnl = float(next_pnl or 0.0) if next_pnl is not None else 0.0
                    net_roll = round(c_pnl + t_pnl, 2)

                    rollover_ledger.append({
                        "underlying": und,
                        "from_month_key": m_key,
                        "from_month": _month_abbr(m_key),
                        "carried_pnl": c_pnl,
                        "status_code": st_code,
                        "status_badge": m_cell.get("status_badge"),
                        "to_month_key": next_m_key,
                        "to_month": _month_abbr(next_m_key),
                        "target_pnl": next_pnl,
                        "net_rollover_pnl": net_roll,
                        "outcome": outcome_text,
                        "outcome_type": outcome_type,
                        "source_contracts": src_str,
                        "target_contracts": tgt_str,
                        "contracts_count": len(src_comps)
                    })
            elif st_code in ("LOSS_EXITED", "PROFIT_EXITED"):
                src_comps = m_cell.get("why_breakdown", {}).get("components", [])
                src_str = ", ".join([c.get("contract", "") for c in src_comps[:3]])
                action_text = (
                    f"🏁 Profit Exited & Booked (Closed, did not roll into {_month_abbr(month_keys[m_idx+1]) if m_idx+1 < len(month_keys) else 'Next'})"
                    if st_code == "PROFIT_EXITED"
                    else f"🏁 Loss Realized & Exited (Closed, did not roll into {_month_abbr(month_keys[m_idx+1]) if m_idx+1 < len(month_keys) else 'Next'})"
                )
                exited_ledger.append({
                    "underlying": und,
                    "month_key": m_key,
                    "month": _month_abbr(m_key),
                    "pnl": m_cell.get("pnl"),
                    "status_code": st_code,
                    "status_badge": m_cell.get("status_badge"),
                    "action": action_text,
                    "contracts": src_str,
                    "contracts_count": len(src_comps)
                })
            elif st_code == "NEW":
                src_comps = m_cell.get("why_breakdown", {}).get("components", [])
                src_str = ", ".join([c.get("contract", "") for c in src_comps[:3]])
                new_positions_ledger.append({
                    "underlying": und,
                    "month_key": m_key,
                    "month": _month_abbr(m_key),
                    "pnl": m_cell.get("pnl"),
                    "status_code": "NEW",
                    "status_badge": m_cell.get("status_badge"),
                    "action": "🆕 Fresh entry initiated (no prior month open leg)",
                    "contracts": src_str,
                    "contracts_count": len(src_comps)
                })
            elif st_code == "OPEN":
                src_comps = m_cell.get("why_breakdown", {}).get("components", [])
                src_str = ", ".join([c.get("contract", "") for c in src_comps[:3]])
                open_positions_ledger.append({
                    "underlying": und,
                    "month_key": m_key,
                    "month": _month_abbr(m_key),
                    "pnl": m_cell.get("pnl"),
                    "status_code": "OPEN",
                    "status_badge": m_cell.get("status_badge"),
                    "action": "⏸️ Live open contract currently active in Demat/F&O portfolio",
                    "contracts": src_str,
                    "contracts_count": len(src_comps)
                })

    return {
        "fy_label": fy_label,
        "available_fys": available_fys,
        "months": months,
        "current_month_key": cur_ym,
        "summary": {
            "total_underlyings": len(matrix_rows),
            "grand_total_pnl": round(grand_total_pnl, 2),
            "total_loss_carried_forward": round(total_fy_loss_carried, 2),
            "total_profit_carried_forward": round(total_fy_profit_carried, 2),
            "active_unrealized_mtm": round(total_active_unrealized_mtm, 2),
            "loss_carried_count": loss_carried_count,
            "profit_carried_count": profit_carried_count,
            "new_positions_count": new_positions_count,
            "exited_positions_count": exited_positions_count,
        },
        "column_totals": {
            m: round(col_totals[m], 2) for m in month_keys
        },
        "column_realized": {
            m: round(col_realized[m], 2) for m in month_keys
        },
        "column_unrealized": {
            m: round(col_unrealized[m], 2) for m in month_keys
        },
        "grand_total": round(grand_total_pnl, 2),
        "matrix": matrix_rows,
        "rollover_ledger": rollover_ledger,
        "exited_ledger": exited_ledger,
        "new_positions_ledger": new_positions_ledger,
        "open_positions_ledger": open_positions_ledger
    }
