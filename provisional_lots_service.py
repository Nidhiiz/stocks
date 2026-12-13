"""
provisional_lots_service.py
===========================
Provisional opening lots for quantities that no tradebook, broker lot report or corporate action explains.
  • Residual only: every run deletes this broker's provisional lots and recomputes them.
  • Cost: broker holdings average cost, or broker P&L buy value.
  • Date: the latest date the evidence allows (upper bound) — never the run date.
  • Marked PROVISIONAL; replaced automatically when dated records arrive.
"""
from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from datetime import datetime, timedelta, date

from sqlalchemy import text as _sa_text, bindparam
from backend.database import SessionLocal
from backend.parsers.date_utils import to_iso_date

logger = logging.getLogger(__name__)
PROVISIONAL_SOURCE = "PL_Reconciliation_Provisional"


def _t(sql: str):
    stmt = _sa_text(sql)
    if "IN :cands" in sql:
        stmt = stmt.bindparams(bindparam("cands", expanding=True))
    return stmt


def _d(s) -> date:
    return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()


def _minus_one_year_one_day(d: date) -> date:
    try:
        y = d.replace(year=d.year - 1)
    except ValueError:  # 29 February
        y = d.replace(year=d.year - 1, day=28)
    return y - timedelta(days=1)


# ── Snapshot storage ─────────────────────────────────────────────────────────
def store_holding_snapshot(user_id: int, broker: str, file_bytes: bytes, source_file: str, rows: list[dict]) -> dict:
    """Persist every parsed broker holdings file with its statement date as provisional-lot evidence."""
    as_of = next((to_iso_date(r.get("as_of_date")) for r in rows or [] if r.get("as_of_date")), None)
    if not as_of:
        return {"stored": 0, "as_of_date": None, "message": "No statement date found; snapshot not stored."}
    fh = hashlib.md5(file_bytes or b"").hexdigest()
    db = SessionLocal()
    try:
        db.execute(_t("DELETE FROM broker_holding_snapshots WHERE user_id = :u AND file_hash = :h"), {"u": user_id, "h": fh})
        payload = []
        for i, r in enumerate(rows or []):
            q = float(r.get("quantity") or 0)
            if q <= 0:
                continue
            lt = r.get("qty_long_term")
            avg = float(r.get("avg_cost") or 0)
            payload.append({
                "u": user_id, "b": broker, "d": as_of, "src": (source_file or "")[:255], "h": fh, "n": i,
                "sym": str(r.get("symbol") or "")[:150], "isin": str(r.get("isin") or "")[:20], "q": q,
                "lt": float(lt) if lt not in (None, "") else None,
                "avg": avg if avg > 0 else None,
                "mp": float(r.get("market_price") or 0) or None,
            })
        if payload:
            db.execute(_t("""
                INSERT IGNORE INTO broker_holding_snapshots
                (user_id, broker, as_of_date, source_file, file_hash, row_no, symbol, isin, quantity, qty_long_term, avg_cost, market_price)
                VALUES (:u, :b, :d, :src, :h, :n, :sym, :isin, :q, :lt, :avg, :mp)
            """), payload)
        db.commit()
        return {"stored": len(payload), "as_of_date": as_of}
    except Exception as e:
        db.rollback()
        logger.warning(f"[Provisional] snapshot not stored: {e}")
        return {"stored": 0, "as_of_date": as_of, "message": str(e)}
    finally:
        db.close()


# ── Rebuild ──────────────────────────────────────────────────────────────────
def rebuild_provisional_lots(user_id: int, broker: str) -> dict:
    """Recompute all residual provisional opening lots for (user_id, broker) from stored holdings & P&L."""
    from backend.services.engine import recalculate_derived
    from backend.services.holdings_reconciliation import compare_holdings
    from backend.services.pl_reconciliation_service import _resolve_eq_target, _event_trade_id

    db = SessionLocal()
    batch_id = f"P{datetime.now():%Y%m%d%H%M%S}-{hashlib.md5(f'{user_id}|{broker}'.encode()).hexdigest()[:6]}"
    created, skipped = [], []
    seq = [0]

    def _insert(sym: str, isin: str, d_iso: str, qty: float, price: float, basis: str):
        seq[0] += 1
        note = f"BATCH={batch_id}|PROVISIONAL|basis={basis}|date unverified (upper bound)"
        db.execute(_t("""
            INSERT INTO transactions
            (user_id, symbol, company_name, exchange, isin, segment, trade_date, quantity, price,
             trade_type, brokerage, tax_charges, broker, source_file, remarks, trade_id)
            VALUES (:u, :sym, :sym, 'NSE', :isin, 'EQ', :d, :q, :p, 'BUY', 0, 0, :b, :src, :rem, :tid)
        """), {
            "u": user_id, "sym": sym, "isin": isin or "", "d": d_iso, "q": round(qty, 6), "p": round(price, 4),
            "b": broker, "src": PROVISIONAL_SOURCE, "rem": note[:500],
            "tid": _event_trade_id("RECON-P", user_id, batch_id, sym, d_iso, qty, price, seq[0]),
        })
        db.execute(_t("""
            INSERT INTO position_events
            (user_id, batch_id, broker, segment, event_type, symbol, isin, event_date, quantity, price, evidence_summary, status)
            VALUES (:u, :bid, :b, 'EQ', 'PROVISIONAL_LOT', :sym, :isin, :d, :q, :p, :note, 'ACTIVE')
        """), {
            "u": user_id, "bid": batch_id, "b": broker, "sym": sym[:150], "isin": (isin or "")[:20],
            "d": d_iso, "q": float(qty), "p": float(price), "note": note[:500],
        })
        created.append({
            "Symbol": sym, "Buy date (upper bound)": d_iso, "Qty": round(qty, 4),
            "Cost (₹)": round(price, 4), "Basis": basis,
        })

    try:
        # 1. Remove this broker's provisional lots; rebuild without them
        db.execute(_t("DELETE FROM transactions WHERE user_id = :u AND source_file = :s AND broker = :b"),
                   {"u": user_id, "s": PROVISIONAL_SOURCE, "b": broker})
        db.execute(_t("""
            UPDATE position_events SET status = 'SUPERSEDED'
            WHERE user_id = :u AND broker = :b AND event_type = 'PROVISIONAL_LOT' AND status = 'ACTIVE'
        """), {"u": user_id, "b": broker})
        db.commit()
        recalculate_derived(user_id, db)

        # 2. Holdings statements, oldest first (latest upload per date)
        snaps = db.execute(_t("""
            SELECT as_of_date, MAX(id) AS last_id FROM broker_holding_snapshots
            WHERE user_id = :u AND broker = :b GROUP BY as_of_date ORDER BY as_of_date
        """), {"u": user_id, "b": broker}).fetchall()

        for s in snaps:
            as_of = str(s.as_of_date)[:10]
            fh = db.execute(_t("SELECT file_hash FROM broker_holding_snapshots WHERE id = :i"), {"i": s.last_id}).scalar()
            rows = db.execute(_t("""
                SELECT symbol, isin, quantity, qty_long_term, avg_cost, market_price
                FROM broker_holding_snapshots WHERE user_id = :u AND file_hash = :h
            """), {"u": user_id, "h": fh}).fetchall()

            bh, lt_by_sym = [], defaultdict(lambda: None)
            for r in rows:
                bh.append({
                    "symbol": r.symbol, "isin": r.isin or "", "quantity": float(r.quantity),
                    "avg_cost": float(r.avg_cost or 0), "market_price": float(r.market_price or 0),
                    "market_value": 0.0, "as_of_date": as_of,
                })
                if r.qty_long_term is not None:
                    k = str(r.symbol).strip().upper()
                    lt_by_sym[k] = (lt_by_sym[k] or 0.0) + float(r.qty_long_term)

            diff = compare_holdings(user_id, bh, as_of)
            cands = [dict(x, your_qty=0.0, your_invested=0.0, broker_symbol=x.get("symbol")) for x in diff.get("extra", [])]
            cands += [x for x in diff.get("quantity_mismatches", []) if float(x.get("difference") or 0) > 0]
            for x in diff.get("alias_mismatches", []):
                skipped.append({
                    "Symbol": x.get("broker_symbol"), "As of": as_of, "Qty": x.get("broker_qty"),
                    "Reason": "possible alias — link or map the symbol first",
                })

            D = _d(as_of)
            added = False
            for c in cands:
                S = float(c.get("difference") or 0)
                bsym = str(c.get("broker_symbol") or c.get("symbol") or "")
                if S <= 0.001:
                    continue
                avg = float(c.get("avg_cost") or 0)
                if avg <= 0:
                    skipped.append({"Symbol": bsym, "As of": as_of, "Qty": S, "Reason": "statement has no average cost"})
                    continue
                unit = (float(c.get("broker_qty") or 0) * avg - float(c.get("your_invested") or 0)) / S
                if unit <= 0:
                    skipped.append({
                        "Symbol": bsym, "As of": as_of, "Qty": S,
                        "Reason": "cost cannot be separated from the project's own lots",
                    })
                    continue
                t_sym, t_isin, _ = _resolve_eq_target(
                    db, user_id, c.get("symbol") or bsym, c.get("isin") or "", [bsym, c.get("symbol")]
                )
                lt = lt_by_sym.get(bsym.strip().upper())
                miss_lt = max(0.0, min(S, float(lt) - float(c.get("your_qty") or 0))) if lt is not None else 0.0
                trade_on_d = db.execute(_t("""
                    SELECT 1 FROM transactions WHERE user_id = :u AND symbol = :s AND trade_date = :d LIMIT 1
                """), {"u": user_id, "s": t_sym, "d": as_of}).first()
                st_date = D - timedelta(days=1) if trade_on_d else D
                if miss_lt > 0.001:
                    _insert(t_sym, t_isin, _minus_one_year_one_day(D).isoformat(), miss_lt, unit,
                            f"holdings {as_of}, long-term quantity")
                    added = True
                if S - miss_lt > 0.001:
                    _insert(t_sym, t_isin, st_date.isoformat(), S - miss_lt, unit, f"holdings {as_of}")
                    added = True

            db.commit()  # next snapshot's comparison must see these lots
            if added:
                recalculate_derived(user_id, db)

        # 3. Sales still without a buy lot: broker P&L statements, oldest period first
        periods = db.execute(_t("""
            SELECT DISTINCT statement_from, statement_to FROM broker_pnl_lots
            WHERE user_id = :u AND UPPER(broker) = UPPER(:b) AND segment = 'EQ' AND record_type = 'SCRIP'
              AND statement_from IS NOT NULL AND statement_to IS NOT NULL
            ORDER BY statement_from
        """), {"u": user_id, "b": broker}).fetchall()

        res_cache: dict = {}

        def _res(scrip: str, isin: str):
            k = (scrip, isin)
            if k not in res_cache:
                res_cache[k] = _resolve_eq_target(db, user_id, scrip, isin, [scrip])
            return res_cache[k]

        for pr in periods:
            f, t = str(pr.statement_from)[:10], str(pr.statement_to)[:10]
            unm = db.execute(_t("""
                SELECT symbol, MIN(sell_date) AS fs, SUM(quantity) AS q, SUM(sell_price * quantity) AS sv
                FROM pnl WHERE user_id = :u AND buy_date IS NULL AND sell_date >= :f AND sell_date <= :t
                GROUP BY symbol
            """), {"u": user_id, "f": f, "t": t}).fetchall()
            if not unm:
                continue

            by_sym = defaultdict(list)
            for sr in db.execute(_t("""
                SELECT scrip, isin, buy_value, buy_charges, st_pnl, lt_pnl FROM broker_pnl_lots
                WHERE user_id = :u AND UPPER(broker) = UPPER(:b) AND segment = 'EQ' AND record_type = 'SCRIP'
                  AND statement_from = :f AND statement_to = :t
            """), {"u": user_id, "b": broker, "f": f, "t": t}).fetchall():
                t_sym, _, cands = _res(str(sr.scrip or ""), str(sr.isin or ""))
                for k in {c.upper() for c in cands} | {t_sym.upper()}:
                    by_sym[k].append(sr)

            added = False
            for u in unm:
                sym, q = str(u.symbol or "").upper(), float(u.q or 0)
                if q <= 0.001:
                    continue
                rows_s = by_sym.get(sym, [])
                if not rows_s:
                    skipped.append({
                        "Symbol": sym, "As of": f"{f} to {t}", "Qty": q,
                        "Reason": "no broker P&L row for this scrip in this period",
                    })
                    continue
                t_sym, t_isin, cands = _resolve_eq_target(db, user_id, sym, "", [sym])
                cl = sorted({c.upper() for c in cands})
                p_buy = float(db.execute(_t("""
                    SELECT COALESCE(SUM(buy_price * quantity), 0) FROM pnl
                    WHERE user_id = :u AND buy_date IS NOT NULL AND sell_date >= :f AND sell_date <= :t
                      AND UPPER(symbol) IN :cands
                """), {"u": user_id, "f": f, "t": t, "cands": cl}).scalar() or 0)
                p_buy += float(db.execute(_t("""
                    SELECT COALESCE(SUM(buy_price * quantity), 0) FROM intraday
                    WHERE user_id = :u AND trade_date >= :f AND trade_date <= :t AND UPPER(symbol) IN :cands
                """), {"u": user_id, "f": f, "t": t, "cands": cl}).scalar() or 0)
                b_buy = sum(float(r.buy_value or 0) - float(r.buy_charges or 0) for r in rows_s)
                unit = (b_buy - p_buy) / q
                avg_sell = float(u.sv or 0) / q
                if not (0 < unit <= max(avg_sell, 1.0) * 20):
                    skipped.append({
                        "Symbol": sym, "As of": f"{f} to {t}", "Qty": q,
                        "Reason": f"derived cost ₹{unit:,.2f} is not plausible; check the row by hand",
                    })
                    continue
                st_sum = sum(abs(float(r.st_pnl or 0)) for r in rows_s)
                lt_sum = sum(abs(float(r.lt_pnl or 0)) for r in rows_s)
                fs = _d(u.fs)
                if lt_sum > 0.005 and st_sum <= 0.005:
                    bd, basis = _minus_one_year_one_day(fs), f"broker P&L {f} to {t}, long-term"
                else:
                    bd, basis = fs - timedelta(days=1), f"broker P&L {f} to {t}, short-term or term not stated"
                _insert(t_sym, t_isin, bd.isoformat(), q, unit, basis)
                added = True

            db.commit()
            if added:
                recalculate_derived(user_id, db)

        return {
            "status": "success",
            "batch_id": batch_id if created else "",
            "message": f"{len(created)} provisional lot(s) created; {len(skipped)} item(s) need records.",
            "created": created,
            "skipped": skipped,
        }
    except Exception as e:
        db.rollback()
        logger.error(f"[Provisional] rebuild failed for user {user_id}: {e}", exc_info=True)
        return {"status": "error", "message": f"Provisional lots not rebuilt: {e}", "created": created, "skipped": skipped}
    finally:
        db.close()


def refresh_if_active(user_id: int) -> None:
    """Rebuild provisional lots for every broker that has them, so dated records replace them."""
    db = SessionLocal()
    try:
        brokers = [r[0] for r in db.execute(_t("""
            SELECT DISTINCT broker FROM transactions WHERE user_id = :u AND source_file = :s
        """), {"u": user_id, "s": PROVISIONAL_SOURCE}).fetchall() if r[0]]
    finally:
        db.close()
    for b in brokers:
        rebuild_provisional_lots(user_id, b)
