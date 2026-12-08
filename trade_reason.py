from datetime import datetime, date
import calendar
from sqlalchemy import text

def _last_thursday(year: int, month: int) -> date:
    """Return the last Thursday of the given month (NSE monthly F&O expiry)."""
    last_day = calendar.monthrange(year, month)[1]
    for day in range(last_day, 0, -1):
        if date(year, month, day).weekday() == 3:   # 3 = Thursday
            return date(year, month, day)
    return date(year, month, last_day)

def _is_near_expiry(date_str: str, days_before: int = 7) -> bool:
    """True if date_str falls within `days_before` calendar days of the monthly F&O expiry."""
    try:
        dt = datetime.strptime(str(date_str)[:10], "%Y-%m-%d").date()
        expiry = _last_thursday(dt.year, dt.month)
        diff = (expiry - dt).days
        return 0 <= diff <= days_before
    except Exception:
        return False

def _get_lot_size(can: str, db) -> int:
    """Look up lot size from stock_master_mapping for a canonical symbol."""
    try:
        row = db.execute(
            text("SELECT lot_size, fno_available FROM stock_master_mapping WHERE canonical_symbol=:can LIMIT 1"),
            {"can": can}
        ).first()
        if row and row.fno_available:
            return int(row.lot_size or 0)
    except Exception:
        pass
    return 0

def _get_fno_available(can: str, db) -> bool:
    try:
        row = db.execute(
            text("SELECT fno_available FROM stock_master_mapping WHERE canonical_symbol=:can LIMIT 1"),
            {"can": can}
        ).first()
        return bool(row and row.fno_available)
    except Exception:
        return False

def _build_canon_map(db) -> dict:
    """Build a global symbol -> canonical mapping from user_stock_symbol_mapping."""
    rows = db.execute(
        text("""
            SELECT DISTINCT usm.symbol, sm.canonical_symbol
            FROM user_stock_symbol_mapping usm
            JOIN stock_master_mapping sm ON sm.isin = usm.isin
        """)
    ).fetchall()
    return {r.symbol.strip().upper(): (r.canonical_symbol or r.symbol) for r in rows}

def _smart_note(
    can: str,
    buy_qty: float,
    buy_dates: list,
    pre_holdings: dict,
    fno_pnl_map: dict,
    db,
) -> str:
    """
    Categorise an unmatched buy into one of:
      🔴 F&O loss coverage
      🔵 Month-end buy
      🔵 Lot completion
      🔵 Additional buy
      ⚪ Unmatched buy (fallback)
    """
    pre_qty = pre_holdings.get(can, 0)
    lot_size = _get_lot_size(can, db)
    first_buy = min(buy_dates) if buy_dates else ""
    last_buy  = max(buy_dates) if buy_dates else ""

    # ── 1. F&O loss coverage ─────────────────────────────────────────────────
    fno_pnl = fno_pnl_map.get(can.upper(), 0)
    if fno_pnl < -1000:          # material loss threshold (₹1,000)
        realized_equity = 0      # placeholder – full equity P&L calc is expensive here
        remaining = abs(fno_pnl) - realized_equity
        return (
            f"🔴 F&O loss coverage — legacy loss: ₹{abs(int(fno_pnl)):,}; "
            f"equity P&L: ₹{int(realized_equity):,}; "
            f"remaining to recover: ₹{int(remaining):,}"
        )

    # ── 2. Lot completion ────────────────────────────────────────────────────
    if lot_size > 0 and pre_qty > 0:
        rem_to_lot = lot_size - (int(pre_qty) % lot_size)
        if rem_to_lot == lot_size:
            rem_to_lot = 0
        if rem_to_lot > 0 and abs(buy_qty - rem_to_lot) <= max(1, lot_size * 0.05):
            return (
                f"🔵 Lot completion — had {int(pre_qty)} shares, "
                f"bought {int(buy_qty)} more to complete lot"
            )

    # ── 3. Month-end buy (near F&O expiry) ───────────────────────────────────
    if _is_near_expiry(last_buy):
        return "🔵 Month-end buy — purchased near F&O expiry; roll/position management"

    # ── 4. Additional buy (already had shares) ───────────────────────────────
    if pre_qty > 0:
        return "🔵 Additional buy — existing position averaged down or topped up"

    # ── 5. Fallback ──────────────────────────────────────────────────────────
    return "⚪ Unmatched buy"

def get_pre_holdings_for_date(user_id: int, target_date: str, db) -> dict:
    """
    Returns {canonical: total_qty} held BEFORE the target date.
    Useful for point-in-time lookup (e.g. ledger classification).
    """
    canon_map = _build_canon_map(db)
    rows = db.execute(
        text(f"""
            SELECT symbol, SUM(CASE WHEN trade_type IN ('BUY','TRANSFER_IN','BONUS','DEMERGER_IN') THEN quantity
                                    WHEN trade_type IN ('SELL','TRANSFER_OUT','MERGER_OUT') THEN -quantity
                                    ELSE 0 END) AS net_qty
            FROM transactions
            WHERE user_id = :uid
              AND segment = 'EQ'
              AND trade_date < :dt
            GROUP BY symbol
            HAVING net_qty > 0
        """),
        {"uid": user_id, "dt": target_date}
    ).fetchall()
    result = {}
    for r in rows:
        can = canon_map.get(r.symbol.strip().upper(), r.symbol.strip().upper())
        result[can] = result.get(can, 0) + float(r.net_qty or 0)
    return result

def get_fno_pnl_map_for_date(user_id: int, target_date: str, db) -> dict:
    """Returns {canonical_underlying: total_gross_pnl} for F&O trades up to target_date."""
    rows = db.execute(
        text(f"""
            SELECT underlying, SUM(gross_pnl) AS total_pnl
            FROM fno_pnl
            WHERE user_id = :uid
              AND sell_date <= :dt
            GROUP BY underlying
        """),
        {"uid": user_id, "dt": target_date}
    ).fetchall()
    return {r.underlying.strip().upper(): float(r.total_pnl or 0) for r in rows}


def annotate_lots_possible_reason(user_id: int, lots_df):
    """
    Annotate each open FIFO lot in `lots_df` with a `Possible Reason` column
    using the priority waterfall:
      1. Previous Transfer (TRANSFER_IN) / Corp Action Inflow (BONUS, DEMERGER_IN, MERGER_IN)
      2. F&O Reversal (closed PE or FUT trade in fno_pnl with gross_pnl < 0 within 30 days prior)
      3. Upcoming Corporate Action (ex_date or record_date within 10 days after Buy Date)
      4. Manual Buy (fallback)
    """
    if lots_df is None or lots_df.empty:
        return lots_df

    from datetime import timedelta
    from backend.database import engine

    df = lots_df.copy()

    def _parse_date(val):
        if not val:
            return None
        s = str(val).strip()[:10]
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d"):
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                continue
        return None

    with engine.connect() as conn:
        # 1. Build symbol -> (canonical_symbol, isin) map
        sym_to_canon = {}
        sym_to_isin = {}
        try:
            rows = conn.execute(
                text("""
                    SELECT usm.symbol, sm.canonical_symbol, sm.isin
                    FROM user_stock_symbol_mapping usm
                    JOIN stock_master_mapping sm ON sm.isin = usm.isin
                    WHERE usm.user_id = :uid
                """),
                {"uid": user_id},
            ).fetchall()
            for r in rows:
                s_key = str(r.symbol or "").strip().upper()
                can = str(r.canonical_symbol or r.symbol or "").strip().upper()
                isin = str(r.isin or "").strip().upper()
                if s_key:
                    sym_to_canon[s_key] = can
                    sym_to_isin[s_key] = isin
        except Exception:
            pass

        try:
            sm_rows = conn.execute(
                text("SELECT isin, canonical_symbol, standard_name FROM stock_master_mapping")
            ).fetchall()
            for r in sm_rows:
                can = str(r.canonical_symbol or "").strip().upper()
                std = str(r.standard_name or "").strip().upper()
                isin = str(r.isin or "").strip().upper()
                if can:
                    sym_to_canon.setdefault(can, can)
                    if isin:
                        sym_to_isin.setdefault(can, isin)
                if std and can:
                    sym_to_canon.setdefault(std, can)
                    if isin:
                        sym_to_isin.setdefault(std, isin)
        except Exception:
            pass

        # 2. Load losing PE / FUT trades from fno_pnl (CE explicitly excluded)
        fno_losses_by_key = {}
        try:
            fno_rows = conn.execute(
                text("""
                    SELECT symbol, underlying, instrument_type, expiry_date, strike_price,
                           buy_date, sell_date, buy_price, sell_price, quantity, gross_pnl
                    FROM fno_pnl
                    WHERE user_id = :uid
                      AND gross_pnl < 0
                      AND UPPER(instrument_type) IN ('PE', 'FUT')
                """),
                {"uid": user_id},
            ).fetchall()
            for r in fno_rows:
                und = str(r.underlying or "").strip().upper()
                can = sym_to_canon.get(und, und)
                s_dt = _parse_date(r.sell_date)
                if not s_dt:
                    continue
                entry = {
                    "sell_dt": s_dt,
                    "inst": str(r.instrument_type or "").strip().upper(),
                    "symbol": str(r.symbol or "").strip(),
                    "expiry": str(r.expiry_date or "").strip()[:10],
                    "strike": float(r.strike_price or 0),
                    "buy_price": float(r.buy_price or 0),
                    "sell_price": float(r.sell_price or 0),
                    "qty": float(r.quantity or 0),
                    "gross_pnl": float(r.gross_pnl or 0),
                }
                for k in {und, can}:
                    if k:
                        fno_losses_by_key.setdefault(k, []).append(entry)
        except Exception:
            pass

        # 3. Load corporate actions (user corporate_actions + upcoming_corporate_events)
        ca_by_key = {}
        try:
            ca_rows = conn.execute(
                text("""
                    SELECT symbol, isin, action_type, ex_date, record_date, notes
                    FROM corporate_actions
                    WHERE user_id = :uid
                """),
                {"uid": user_id},
            ).fetchall()
            for r in ca_rows:
                sym_k = str(r.symbol or "").strip().upper()
                isin_k = str(r.isin or "").strip().upper()
                can_k = sym_to_canon.get(sym_k, sym_k)
                ex_dt = _parse_date(r.ex_date)
                rec_dt = _parse_date(r.record_date)
                ca_dt = ex_dt or rec_dt
                if not ca_dt:
                    continue
                entry = {
                    "ca_dt": ca_dt,
                    "date_label": "Ex-Date" if ex_dt else "Record Date",
                    "record_date": rec_dt.isoformat() if rec_dt and ex_dt and rec_dt != ex_dt else "",
                    "act_type": str(r.action_type or "CORP ACTION").strip().upper(),
                    "detail": str(r.notes or "").strip(),
                }
                for k in {sym_k, can_k, isin_k}:
                    if k:
                        ca_by_key.setdefault(k, []).append(entry)
        except Exception:
            pass

        try:
            up_rows = conn.execute(
                text("""
                    SELECT symbol, event_type, event_date, purpose
                    FROM upcoming_corporate_events
                    WHERE UPPER(event_type) IN ('DIVIDEND', 'BONUS', 'SPLIT', 'BUYBACK', 'RIGHTS', 'DEMERGER', 'MERGER')
                """)
            ).fetchall()
            for r in up_rows:
                sym_k = str(r.symbol or "").strip().upper()
                can_k = sym_to_canon.get(sym_k, sym_k)
                ev_dt = _parse_date(r.event_date)
                if not ev_dt:
                    continue
                entry = {
                    "ca_dt": ev_dt,
                    "date_label": "Event Date",
                    "record_date": "",
                    "act_type": str(r.event_type or "EVENT").strip().upper(),
                    "detail": str(r.purpose or "").strip(),
                }
                for k in {sym_k, can_k}:
                    if k:
                        ca_by_key.setdefault(k, []).append(entry)
        except Exception:
            pass

    def _fmt_num(v):
        return f"{int(v)}" if float(v).is_integer() else f"{v:,.2f}".rstrip("0").rstrip(".")

    reasons = []
    for _, row in df.iterrows():
        lot_type = str(row.get("Lot Type", "") or "").strip().upper()
        sym = str(row.get("Symbol", "") or "").strip().upper()
        can = sym_to_canon.get(sym, sym)
        isin = sym_to_isin.get(sym, "") or sym_to_isin.get(can, "")
        qty_val = float(row.get("Qty", 0) or 0)
        qty_str = f"{int(qty_val)}" if qty_val.is_integer() else f"{qty_val:.4f}".rstrip("0").rstrip(".")
        buy_date_raw = str(row.get("Buy Date") or "").strip()[:10]

        # Priority 1: Previous Transfer / Corporate Action Inflow
        if lot_type == "TRANSFER_IN":
            dt_note = f" on {buy_date_raw}" if buy_date_raw else ""
            reasons.append(f"🔄 Transferred In: Qty {qty_str} received via demat/broker transfer{dt_note}")
            continue
        if lot_type in ("BONUS", "DEMERGER_IN", "MERGER_IN"):
            dt_note = f" on {buy_date_raw}" if buy_date_raw else ""
            reasons.append(f"🎁 Corp Action Inflow: {lot_type} (Qty {qty_str} credited{dt_note})")
            continue

        buy_dt = _parse_date(row.get("Buy Date"))
        if not buy_dt:
            reasons.append("🛒 Manual Buy")
            continue

        # Priority 2: F&O Reversal (PE or FUT loss within ~30 days prior)
        fno_matches = []
        for k in {sym, can}:
            for e in fno_losses_by_key.get(k, []):
                diff = (buy_dt - e["sell_dt"]).days
                if 0 <= diff <= 30:
                    fno_matches.append((diff, e))
        if fno_matches:
            # Pick the most recent losing PE/FUT trade prior to buy_dt (tie-break: largest loss)
            fno_matches.sort(key=lambda x: (x[0], x[1]["gross_pnl"]))
            _, e = fno_matches[0]
            inst = e["inst"]
            strike_part = f" {_fmt_num(e['strike'])}" if inst == "PE" and e["strike"] > 0 else ""
            exp_part = f" (Exp {e['expiry']})" if e["expiry"] else ""
            contract_label = e["symbol"] or f"{can}{strike_part} {inst}{exp_part}"
            price_part = f"Bought @₹{_fmt_num(e['buy_price'])} → Sold @₹{_fmt_num(e['sell_price'])}"
            qty_part = f", Qty {_fmt_num(e['qty'])}" if e["qty"] > 0 else ""
            reasons.append(
                f"📉 F&O Reversal: {inst} {contract_label}{exp_part if e['symbol'] and e['expiry'] and e['expiry'] not in e['symbol'] else ''} "
                f"[{price_part}{qty_part}, Loss ₹{abs(int(round(e['gross_pnl']))):,} on {e['sell_dt'].isoformat()}]"
            )
            continue

        # Priority 3: Upcoming Corporate Action within next 10 days
        ca_matches = []
        for k in {sym, can, isin}:
            if not k:
                continue
            for e in ca_by_key.get(k, []):
                diff = (e["ca_dt"] - buy_dt).days
                if 0 <= diff <= 10:
                    ca_matches.append((diff, e))
        if ca_matches:
            ca_matches.sort(key=lambda x: x[0])
            _, e = ca_matches[0]
            rec_part = f", Record: {e['record_date']}" if e["record_date"] else ""
            det_part = f" — {e['detail'][:80]}" if e["detail"] else ""
            reasons.append(
                f"🏢 Corp Action: {e['act_type']} ({e['date_label']}: {e['ca_dt'].isoformat()}{rec_part}){det_part}"
            )
            continue

        # Priority 4: Fallback
        reasons.append("🛒 Manual Buy")

    df["Possible Reason"] = reasons
    return df
