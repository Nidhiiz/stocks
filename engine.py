"""
Portfolio Engine – MySQL version (identical logic to old SQLite project)
"""

from __future__ import annotations

import io
import math
from collections import defaultdict
from datetime import date, datetime
import pandas as pd
from sqlalchemy import text
from backend.database import SessionLocal, engine
import logging

logger = logging.getLogger(__name__)


# ---------- Broker detection (unchanged) ----------
def detect_broker(file_bytes: bytes, filename: str) -> str | None:
    fn = filename.lower()
    if "tradebook" in fn:
        return "Zerodha"
    if "trade_listing" in fn or "tradelisting" in fn:
        return "IIFL"
    if "equity_transaction" in fn:
        return "5paisa"
    for engine in ("openpyxl", "xlrd"):
        try:
            df = pd.read_excel(
                io.BytesIO(file_bytes),
                sheet_name=0,
                header=None,
                nrows=15,
                engine=engine,
            )
            text_content = " ".join(
                str(v) for row in df.values for v in row if str(v) != "nan"
            ).lower()
            if "5paisa" in text_content or "support@5paisa" in text_content:
                return "5paisa"
            if "iifl" in text_content or "iiflcapital" in text_content:
                return "IIFL"
            if "zerodha" in text_content:
                return "Zerodha"
            break
        except Exception:
            continue
    return None


# ---------- File processing ----------
def process_multiple_files(
    files_data: list[tuple[bytes, str]], user_id: int, broker: str, file_type: str = "EQ"
) -> dict:
    """
    Process one or more equity files with multi-threading:
    - Parses files concurrently in worker threads
    - Batch inserts transactions (chunks of 1000)
    - Records processed files with content
    - Runs recalculate_derived and auto_populate ONCE at the end
    """
    from backend.parsers.zerodha import parse as z_parse
    from backend.parsers.iifl import parse as i_parse
    from backend.parsers.fivepaisa import parse as f_parse
    from concurrent.futures import ThreadPoolExecutor

    db = SessionLocal()
    try:
        files_to_parse = []
        for file_bytes, filename in files_data:
            effective_broker = (
                broker
                if broker and broker != "Auto-detect"
                else detect_broker(file_bytes, filename)
            )
            if not effective_broker:
                logger.warning(f"Cannot detect broker for '{filename}'")
                continue
            if effective_broker != "IIFL":
                existing = db.execute(
                    text(
                        "SELECT id FROM processed_files WHERE user_id=:uid AND filename=:fn AND file_type=:ft"
                    ),
                    {"uid": user_id, "fn": filename, "ft": file_type},
                ).first()
                if existing:
                    logger.info(f"'{filename}' already processed as {file_type}")
                    continue
            files_to_parse.append((file_bytes, filename, effective_broker))

        if not files_to_parse:
            return {
                "status": "skipped",
                "message": "All file(s) were already processed or could not be detected.",
                "inserted": 0,
            }

        def _parse_single(item):
            fbytes, fname, brk = item
            buf = io.BytesIO(fbytes)
            buf.name = fname
            try:
                # Check if file is a holdings statement (e.g. holdings-*.xlsx)
                if "holding" in fname.lower() or "portfolio" in fname.lower():
                    # A holdings statement is not a trade history. Importing it as BUY
                    # trades doubled every position on top of the real tradebook.
                    logger.warning(
                        f"[Upload] '{fname}' looks like a holdings statement; not imported as trades. "
                        f"Upload it under Holdings Reconciliation."
                    )
                    return fname, fbytes, brk, None

                if brk == "Zerodha":
                    tx = z_parse(buf, brk)
                elif brk == "IIFL":
                    tx = i_parse(buf, brk)
                elif brk == "5paisa":
                    tx = f_parse(buf, brk)
                else:
                    tx = []
                return fname, fbytes, brk, tx
            except Exception as pe:
                logger.error(f"Error parsing file '{fname}': {pe}", exc_info=True)
                return fname, fbytes, brk, []

        max_workers = min(4, max(1, len(files_to_parse)))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            parse_results = list(executor.map(_parse_single, files_to_parse))

        all_insert_payloads = []
        file_stats = []
        skipped_holdings = []
        empty_or_failed = []
        for fname, fbytes, brk, txns in parse_results:
            if txns is None:
                skipped_holdings.append(fname)
                continue
            file_inserted = 0
            for t in txns:
                all_insert_payloads.append({
                    "uid": user_id,
                    "sym": t["symbol"],
                    "comp": t.get("company_name", t["symbol"]),
                    "exch": t.get("exchange", "NSE"),
                    "isin": t.get("isin", ""),
                    "seg": t.get("segment", "EQ"),
                    "tdate": t["trade_date"],
                    "qty": t["quantity"],
                    "price": t["price"],
                    "tt": t["trade_type"],
                    "brok": t.get("brokerage", 0),
                    "tax": t.get("tax_charges", 0),
                    "brk": t.get("broker", brk),
                    "src": fname,
                    "rem": t.get("remarks", ""),
                    "tid": t.get("trade_id", ""),
                })
                file_inserted += 1
            if file_inserted > 0:
                file_stats.append((fname, fbytes, file_inserted))
            else:
                empty_or_failed.append(fname)

        if not file_stats and skipped_holdings and not empty_or_failed:
            return {
                "status": "skipped",
                "message": "Holdings statements are not imported as trades: " + ", ".join(skipped_holdings),
                "inserted": 0,
            }

        if not file_stats and empty_or_failed:
            return {
                "status": "error",
                "message": (
                    "0 transactions imported from: "
                    + ", ".join(empty_or_failed)
                    + ". Check that the selected Broker matches these files."
                ),
                "inserted": 0,
            }

        if all_insert_payloads:
            stmt = text("""
                INSERT IGNORE INTO transactions
                (user_id, symbol, company_name, exchange, isin, segment,
                 trade_date, quantity, price, trade_type,
                 brokerage, tax_charges, broker, source_file, remarks, trade_id)
                VALUES (:uid, :sym, :comp, :exch, :isin, :seg,
                        :tdate, :qty, :price, :tt,
                        :brok, :tax, :brk, :src, :rem, :tid)
            """)
            for i in range(0, len(all_insert_payloads), 1000):
                db.execute(stmt, all_insert_payloads[i : i + 1000])

        for fname, fbytes, rec_count in file_stats:
            if rec_count <= 0:
                continue
            db.execute(
                text(
                    """INSERT INTO processed_files (user_id, filename, records_added, file_type, file_content)
                        VALUES (:uid, :fn, :rec, :ft, :content)
                        ON DUPLICATE KEY UPDATE records_added = :rec, file_content = :content"""
                ),
                {"uid": user_id, "fn": fname, "rec": rec_count, "ft": file_type, "content": fbytes},
            )
        db.commit()

        # Auto-populate stock master mapping (so symbol_isin_map is updated)
        try:
            from backend.services.stock_master_service import auto_populate
            auto_populate(user_id)
        except Exception as ape:
            logger.warning(f"[Upload] auto_populate warning: {ape}")

        # Rebuild holdings, P&L, intraday ONCE
        recalculate_derived(user_id, db)
        try:
            from backend.services.provisional_lots_service import refresh_if_active
            refresh_if_active(user_id)
        except Exception as pe:
            logger.warning(f"[Upload] provisional refresh: {pe}")

        total_txns = len(all_insert_payloads)
        msg = f"✅ {len(file_stats)} file(s) processed — {total_txns} transactions imported"
        if empty_or_failed:
            msg += f" (0 rows / skipped: {', '.join(empty_or_failed)})"
        return {
            "status": "success",
            "message": msg,
            "inserted": total_txns,
        }
    except Exception as e:
        db.rollback()
        logger.error(f"[Upload] error in process_multiple_files: {e}", exc_info=True)
        return {"status": "error", "message": f"DB error: {e}"}
    finally:
        db.close()


def process_file(
    uploaded_file, user_id: int, broker: str, file_type: str = "EQ"
) -> dict:
    file_bytes = uploaded_file.read() if hasattr(uploaded_file, "read") else uploaded_file.getvalue()
    filename = getattr(uploaded_file, "name", "file.xlsx")
    return process_multiple_files([(file_bytes, filename)], user_id, broker, file_type)


# ---------- Core FIFO recalculation (exactly like old project) ----------
def recalculate_derived(user_id: int, db):
    """
    Full chronological FIFO recalculation engine.
    Deletes and rebuilds holdings, pnl, and intraday trades securely.
    """
    logger.info(f"[FIFO] Starting correct daily engine for user {user_id}")
    db.execute(text("DELETE FROM holdings WHERE user_id=:uid"), {"uid": user_id})
    db.execute(text("DELETE FROM pnl WHERE user_id=:uid"), {"uid": user_id})
    db.execute(text("DELETE FROM intraday WHERE user_id=:uid"), {"uid": user_id})
    db.commit()

    # 1. Load user symbol to ISIN mapping in one quick lookup
    import types
    mapping_rows = db.execute(
        text("SELECT symbol, isin FROM user_stock_symbol_mapping WHERE user_id = :uid AND isin IS NOT NULL AND isin != ''"),
        {"uid": user_id},
    ).fetchall()
    symbol_isin_map = {str(r.symbol).strip().upper(): str(r.isin).strip().upper() for r in mapping_rows}

    # Exact NSE symbol -> ISIN, used only when the symbol maps to exactly one ISIN
    # (covers IIFL/Zerodha symbols such as 'PNB', 'TIINDIA' that carry no ISIN).
    _canon_sets = defaultdict(set)
    for r in db.execute(text("""
        SELECT canonical_symbol, isin
        FROM stock_master_mapping
        WHERE canonical_symbol IS NOT NULL AND canonical_symbol != ''
          AND isin IS NOT NULL AND isin != ''
    """)).fetchall():
        _canon_sets[str(r.canonical_symbol).strip().upper()].add(str(r.isin).strip().upper())
    canonical_isin_map = {s: next(iter(v)) for s, v in _canon_sets.items() if len(v) == 1}

    # Load all transactions in absolute order of execution
    raw_txns = db.execute(
        text(
            """
            SELECT * FROM transactions
            WHERE user_id = :uid AND segment = 'EQ'
            ORDER BY trade_date ASC, id ASC
            """
        ),
        {"uid": user_id},
    ).fetchall()

    if not raw_txns:
        logger.warning("[FIFO] No transactions found to re-calculate.")
        return

    # 2. Group transactions strictly by date to ensure day-by-day processing
    from backend.services.holdings_engine import _canonical, _isin_or_sym_key, _split_multiplier, _bonus_multiplier
    import json

    # Current ISIN per NSE symbol (nse_equity_master, EQ preferred), then a unique stock_master_mapping ISIN
    current_isin_by_symbol: dict[str, str] = {}
    try:
        for r in db.execute(text("""
            SELECT symbol, isin, series FROM nse_equity_master
            WHERE symbol IS NOT NULL AND symbol != '' AND isin IS NOT NULL AND isin != ''
        """)).fetchall():
            s, i = str(r.symbol).strip().upper(), str(r.isin).strip().upper()
            if s not in current_isin_by_symbol or str(r.series or "").strip().upper() == "EQ":
                current_isin_by_symbol[s] = i
    except Exception as e:
        logger.warning(f"[FIFO] nse_equity_master unavailable: {e}")

    def _current_isin(sym_u: str) -> str:
        return current_isin_by_symbol.get(sym_u) or canonical_isin_map.get(sym_u, "")

    # 2.5 Corporate actions first: they reveal ISIN changes (GPIL, KOTAKBANK, NESTLEIND ...)
    ca_rows = db.execute(
        text("SELECT * FROM corporate_actions WHERE user_id=:uid AND action_type IN ('SPLIT', 'BONUS')"),
        {"uid": user_id},
    ).fetchall()
    isin_successor: dict[str, str] = {}
    for ca in ca_rows:
        old = str(getattr(ca, "isin", "") or "").strip().upper()
        cur = _current_isin(str(ca.symbol or "").strip().upper())
        if old and cur and old != cur:
            isin_successor[old] = cur
    ca_by_date = defaultdict(list)
    for ca in ca_rows:
        if ca.ex_date:
            ca_by_date[str(ca.ex_date)[:10]].append(ca)

    key_cache = {}
    transactions_by_date = defaultdict(lambda: defaultdict(list))
    for r in raw_txns:
        d = dict(r._mapping)
        sym_u = str(d.get("symbol", "") or "").strip().upper()
        # Priority: ISIN printed on the trade > user mapping > current NSE ISIN; old ISINs map to current
        resolved_isin = (
            str(d.get("isin") or "").strip().upper()
            or symbol_isin_map.get(sym_u, "")
            or _current_isin(sym_u)
        )
        resolved_isin = isin_successor.get(resolved_isin, resolved_isin)
        d["resolved_isin"] = resolved_isin
        row = types.SimpleNamespace(**d)
        transactions_by_date[str(row.trade_date)[:10]][_isin_or_sym_key(row.symbol, resolved_isin, key_cache)].append(row)

    all_dates = set(transactions_by_date.keys()) | set(ca_by_date.keys())
    sorted_dates = sorted(list(all_dates))

    # Dates of BONUS rows already present in trades, per FIFO key (to avoid double counting)
    bonus_txn_dates = defaultdict(list)
    for d_str, by_key in transactions_by_date.items():
        for k, rows in by_key.items():
            if any(getattr(t, "trade_type", "") == "BONUS" for t in rows):
                bonus_txn_dates[k].append(d_str)

    def _within_days(d1: str, d2: str, days: int = 15) -> bool:
        try:
            return abs((datetime.strptime(d1, "%Y-%m-%d") - datetime.strptime(d2, "%Y-%m-%d")).days) <= days
        except Exception:
            return False

    # Confirmed broker forward-pair evidence (sell_date < buy_date within 5 calendar days,
    # e.g. UPL short/expiry sale covered the next day) from broker_pnl_lots.
    forward_hints: dict[str, list[tuple[str, str, float]]] = defaultdict(list)
    try:
        fh_rows = db.execute(text("""
            SELECT scrip, isin, sell_date, buy_date, quantity
            FROM broker_pnl_lots
            WHERE user_id = :uid AND segment = 'EQ' AND record_type = 'LOT'
              AND sell_date IS NOT NULL AND buy_date IS NOT NULL AND buy_date > sell_date
        """), {"uid": user_id}).fetchall()
        for fr in fh_rows:
            s_d, b_d = str(fr.sell_date)[:10], str(fr.buy_date)[:10]
            try:
                gap = (datetime.strptime(b_d, "%Y-%m-%d") - datetime.strptime(s_d, "%Y-%m-%d")).days
            except Exception:
                gap = 99
            if 1 <= gap <= 5:
                fi = str(fr.isin or "").strip().upper()
                fk = _isin_or_sym_key(str(fr.scrip or ""), isin_successor.get(fi, fi), key_cache)
                forward_hints[fk].append((s_d, b_d, float(fr.quantity or 0.0)))
    except Exception:
        pass

    # Pre-build day-by-day buy/sell pools so confirmed forward-matches can deduct future buys cleanly.
    day_ops: dict[str, dict[str, dict]] = defaultdict(dict)
    for d_str in sorted(transactions_by_date.keys()):
        for sk, txns in transactions_by_date[d_str].items():
            buys, sells = [], []
            meta = {"symbol": "", "company_name": sk, "isin": "", "exchange": "NSE", "segment": "EQ", "broker": ""}
            for t in txns:
                meta["symbol"] = t.symbol
                meta["company_name"] = t.company_name or t.symbol
                meta["isin"] = getattr(t, "resolved_isin", t.isin) or ""
                meta["exchange"] = t.exchange or "NSE"
                meta["segment"] = t.segment or "EQ"
                meta["broker"] = t.broker or ""
                qty, price = float(t.quantity), float(t.price)
                if t.trade_type in ("BUY", "TRANSFER_IN", "BONUS", "DEMERGER_IN"):
                    bp = 0.0 if t.trade_type in ("BONUS", "DEMERGER_IN") else price
                    buys.append({"qty": qty, "price": bp, "type": t.trade_type, "meta": meta.copy()})
                elif t.trade_type in ("SELL", "TRANSFER_OUT", "MERGER_OUT"):
                    sells.append({"qty": qty, "price": price, "type": t.trade_type, "meta": meta.copy()})
            day_ops[d_str][sk] = {"buys": buys, "sells": sells, "meta": meta}

    buy_lots = defaultdict(list)  # Persistent chronological queue per symbol
    pnl_rows = []
    intraday_rows = []

    # 3. Process day-by-day chronologically
    for t_date in sorted_dates:
        # A. Apply Corporate Actions (SPLIT, BONUS) first for this date
        if t_date in ca_by_date:
            for ca in ca_by_date[t_date]:
                ca_sym = str(ca.symbol or "").strip().upper()
                raw_ca_isin = str(getattr(ca, "target_isin", None) or getattr(ca, "isin", "") or "").strip().upper()
                ca_isin = isin_successor.get(raw_ca_isin, raw_ca_isin) or _current_isin(ca_sym)
                symbol_key = _isin_or_sym_key(ca.symbol, ca_isin, key_cache)
                if not buy_lots.get(symbol_key):
                    # Fallback for old-vs-new ISIN changes on splits/bonuses (e.g. GPIL, HDFCBANK, KOTAKBANK)
                    cand_keys = []
                    for k_lot, lots_list in buy_lots.items():
                        if not lots_list or sum(l["remaining"] for l in lots_list) <= 0:
                            continue
                        sample_sym = str(lots_list[0].get("symbol", "") or "").strip().upper()
                        if sample_sym == ca_sym or _canonical(sample_sym) == ca_sym:
                            cand_keys.append(k_lot)
                    if len(cand_keys) == 1:
                        symbol_key = cand_keys[0]
                    else:
                        if cand_keys:
                            logger.warning(
                                f"[FIFO] {ca.action_type} {ca.symbol} {t_date}: multiple lot queues match canonical "
                                f"({cand_keys}) — corporate action skipped"
                            )
                        elif any(
                            l["remaining"] > 0
                            for lots in buy_lots.values()
                            for l in lots
                            if str(l.get("symbol", "")).strip().upper() == ca_sym
                        ):
                            logger.warning(
                                f"[FIFO] {ca.action_type} {ca.symbol} {t_date}: holding exists under a "
                                f"different key (missing ISIN mapping) — corporate action NOT applied"
                            )
                        continue
                try:
                    details = json.loads(str(ca.action_details or "{}"))
                except Exception:
                    details = {}
                ratio = str(details.get("ratio") or "1:1")

                if ca.action_type == "SPLIT":
                    mult = _split_multiplier(ratio, details)
                    if mult > 1.001:
                        for lot in buy_lots[symbol_key]:
                            lot["remaining"] = round(lot["remaining"] * mult, 6)
                            lot["price"] = lot["price"] / mult

                elif ca.action_type == "BONUS":
                    if any(_within_days(t_date, bd) for bd in bonus_txn_dates.get(symbol_key, [])):
                        logger.info(f"[FIFO] BONUS {ca.symbol} {t_date}: bonus already in trades — corporate action skipped")
                        continue
                    frac = _bonus_multiplier(ratio)
                    if frac > 0:
                        total_held = sum(lot["remaining"] for lot in buy_lots[symbol_key])
                        bonus_qty = float(math.floor(total_held * frac + 1e-6))  # fractions are paid in cash
                        if bonus_qty > 0:
                            buy_lots[symbol_key].append({
                                "date": t_date,
                                "price": 0.0,
                                "remaining": bonus_qty,
                                "symbol": ca.symbol,
                                "company_name": ca.company_name or ca.symbol,
                                "isin": ca_isin,
                                "exchange": "NSE",
                                "segment": "EQ",
                                "broker": "CORPORATE_ACTION",
                            })

        for symbol_key, op in day_ops.get(t_date, {}).items():
            buys = op["buys"]
            sells = op["sells"]
            meta = op["meta"]

            total_buy_qty = sum(b["qty"] for b in buys)
            total_sell_qty = sum(s["qty"] for s in sells)

            # A. Calculate Intraday Netting first (speculative volume matching)
            intraday_qty = min(total_buy_qty, total_sell_qty)
            if intraday_qty > 0:
                day_total_buy_val = sum(b["qty"] * b["price"] for b in buys)
                day_avg_buy_price = (
                    day_total_buy_val / total_buy_qty if total_buy_qty > 0 else 0.0
                )

                day_total_sell_val = sum(s["qty"] * s["price"] for s in sells)
                day_avg_sell_price = (
                    day_total_sell_val / total_sell_qty if total_sell_qty > 0 else 0.0
                )

                gross_pnl = (day_avg_sell_price - day_avg_buy_price) * intraday_qty

                intraday_rows.append(
                    {
                        "user_id": user_id,
                        "symbol": meta["symbol"],
                        "company_name": meta["company_name"],
                        "exchange": meta["exchange"],
                        "segment": meta["segment"],
                        "trade_date": t_date,
                        "buy_price": round(day_avg_buy_price, 4),
                        "sell_price": round(day_avg_sell_price, 4),
                        "quantity": round(intraday_qty, 4),
                        "gross_pnl": round(gross_pnl, 4),
                        "broker": meta["broker"],
                    }
                )

            # B. Handle Delivery Additions (New remaining lots added to FIFO queue)
            if total_buy_qty > total_sell_qty:
                rem_buy_qty = total_buy_qty - total_sell_qty
                for b in buys:
                    if rem_buy_qty <= 0:
                        break
                    allocated_qty = min(rem_buy_qty, b["qty"])
                    buy_lots[symbol_key].append(
                        {
                            "date": t_date,
                            "price": b["price"],
                            "remaining": allocated_qty,
                            "symbol": b["meta"]["symbol"],
                            "company_name": b["meta"]["company_name"],
                            "isin": b["meta"]["isin"],
                            "exchange": b["meta"]["exchange"],
                            "segment": b["meta"]["segment"],
                            "broker": b["meta"]["broker"],
                        }
                    )
                    rem_buy_qty -= allocated_qty

            # C. Handle Delivery Sales (Remaining sales consume past historical queue via FIFO)
            elif total_sell_qty > total_buy_qty:
                rem_sell_qty = total_sell_qty - total_buy_qty
                day_total_sell_val = sum(s["qty"] * s["price"] for s in sells)
                day_avg_sell_price = (
                    day_total_sell_val / total_sell_qty if total_sell_qty > 0 else 0.0
                )

                while rem_sell_qty > 0 and buy_lots[symbol_key]:
                    lot = buy_lots[symbol_key][0]
                    matched_qty = min(lot["remaining"], rem_sell_qty)

                    try:
                        days = (
                            datetime.strptime(t_date, "%Y-%m-%d")
                            - datetime.strptime(lot["date"], "%Y-%m-%d")
                        ).days
                    except Exception:
                        days = 0

                    term = "LONG" if days > 365 else "SHORT"
                    tax_rate = 0.125 if term == "LONG" else 0.20

                    pnl_rows.append(
                        _pnl_row(
                            user_id,
                            meta["symbol"],
                            meta,
                            lot["date"],
                            t_date,
                            lot["price"],
                            day_avg_sell_price,
                            matched_qty,
                            days,
                            term,
                            tax_rate,
                        )
                    )

                    lot["remaining"] -= matched_qty
                    rem_sell_qty -= matched_qty
                    if lot["remaining"] <= 1e-5:
                        buy_lots[symbol_key].pop(0)

                if rem_sell_qty > 0 and forward_hints.get(symbol_key):
                    # Broker-confirmed forward match (only when broker_pnl_lots pairs sell_date < buy_date within 5 cal days)
                    for h_sdate, h_bdate, _hq in forward_hints[symbol_key]:
                        if h_sdate != t_date or rem_sell_qty <= 0:
                            continue
                        fut_op = day_ops.get(h_bdate, {}).get(symbol_key)
                        if not fut_op:
                            continue
                        for fb in fut_op["buys"]:
                            if rem_sell_qty <= 0:
                                break
                            if fb["qty"] <= 1e-5:
                                continue
                            m_qty = min(fb["qty"], rem_sell_qty)
                            pnl_rows.append(
                                _pnl_row(
                                    user_id,
                                    meta["symbol"],
                                    meta,
                                    h_bdate,
                                    t_date,
                                    fb["price"],
                                    day_avg_sell_price,
                                    m_qty,
                                    0,
                                    "SHORT",
                                    0.20,
                                )
                            )
                            fb["qty"] -= m_qty
                            rem_sell_qty -= m_qty
                            logger.info(f"[FIFO] Forward-matched {meta['symbol']} sell {t_date} ({m_qty:g}) -> buy {h_bdate} @ {fb['price']:.4f}")

                if rem_sell_qty > 0:
                    # Sale with no matching buy in the uploaded tradebook (opening lot missing,
                    # IPO allotment, wrong date). Book NO profit: buy_date stays NULL as the
                    # marker, gross P&L = 0. The reconciliation flags it as "opening lot missing".
                    row = _pnl_row(
                        user_id,
                        meta["symbol"],
                        meta,
                        None,
                        t_date,
                        0.0,
                        day_avg_sell_price,
                        rem_sell_qty,
                        None,
                        "SHORT",
                        0.0,
                    )
                    row["gross_pnl"] = 0.0
                    row["tax_amount"] = 0.0
                    row["net_pnl"] = 0.0
                    pnl_rows.append(row)
                    logger.warning(f"[FIFO] {meta['symbol']} {t_date}: {rem_sell_qty:g} sold with no buy lot")

    # 4. Save clean processed states to your DB tables
    holdings_payloads = []
    for symbol_key, lots in buy_lots.items():
        active = [l for l in lots if l["remaining"] > 0]
        if not active:
            continue
        total_qty = sum(l["remaining"] for l in active)
        total_cost = sum(l["price"] * l["remaining"] for l in active)
        avg_price = total_cost / total_qty if total_qty else 0
        first_date = active[0]["date"]
        latest_symbol = active[-1].get("symbol", active[0].get("symbol", ""))

        holdings_payloads.append({
            "uid": user_id,
            "sym": latest_symbol,
            "comp": active[0]["company_name"],
            "exch": active[-1].get("exchange", "NSE"),
            "isin": active[0]["isin"],
            "seg": active[0]["segment"],
            "qty": round(total_qty, 4),
            "avg": round(avg_price, 4),
            "inv": round(total_cost, 4),
            "first": first_date,
        })

    if holdings_payloads:
        stmt_holdings = text("""
            INSERT INTO holdings
            (user_id, symbol, company_name, exchange, isin, segment,
             quantity, avg_buy_price, total_invested, first_buy_date)
            VALUES (:uid, :sym, :comp, :exch, :isin, :seg, :qty, :avg, :inv, :first)
        """)
        for i in range(0, len(holdings_payloads), 1000):
            db.execute(stmt_holdings, holdings_payloads[i : i + 1000])

    if pnl_rows:
        stmt_pnl = text("""
            INSERT INTO pnl
            (user_id, symbol, company_name, isin, exchange, segment,
             buy_date, sell_date, buy_price, sell_price, quantity, holding_days,
             term_type, gross_pnl, tax_rate, tax_amount, net_pnl, broker)
            VALUES (:user_id, :symbol, :company_name, :isin, :exchange, :segment,
                    :buy_date, :sell_date, :buy_price, :sell_price, :quantity, :holding_days,
                    :term_type, :gross_pnl, :tax_rate, :tax_amount, :net_pnl, :broker)
        """)
        for i in range(0, len(pnl_rows), 1000):
            db.execute(stmt_pnl, pnl_rows[i : i + 1000])

    if intraday_rows:
        stmt_intraday = text("""
            INSERT INTO intraday
            (user_id, symbol, company_name, exchange, segment,
             trade_date, buy_price, sell_price, quantity, gross_pnl, broker)
            VALUES (:user_id, :symbol, :company_name, :exchange, :segment,
                    :trade_date, :buy_price, :sell_price, :quantity, :gross_pnl, :broker)
        """)
        for i in range(0, len(intraday_rows), 1000):
            db.execute(stmt_intraday, intraday_rows[i : i + 1000])

    db.commit()
    logger.info(
        f"[FIFO] Complete: holdings={len(holdings_payloads)}, pnl={len(pnl_rows)}, intraday={len(intraday_rows)}"
    )


def _pnl_row(
    user_id,
    symbol,
    meta,
    buy_date,
    sell_date,
    buy_price,
    sell_price,
    qty,
    days,
    term,
    tax_rate,
):
    gross = (sell_price - buy_price) * qty
    tax = max(0.0, gross) * tax_rate
    return {
        "user_id": user_id,
        "symbol": symbol,
        "company_name": meta.get("company_name", symbol),
        "isin": meta.get("isin", ""),
        "exchange": meta.get("exchange", ""),
        "segment": meta.get("segment", "EQ"),
        "buy_date": buy_date,
        "sell_date": sell_date,
        "buy_price": buy_price,
        "sell_price": sell_price,
        "quantity": qty,
        "holding_days": days,
        "term_type": term,
        "gross_pnl": round(gross, 4),
        "tax_rate": tax_rate,
        "tax_amount": round(tax, 4),
        "net_pnl": round(gross - tax, 4),
        "broker": meta.get("broker", ""),
    }


# ---------- Query helpers (used by frontend) ----------
def get_holdings(user_id: int) -> pd.DataFrame:
    with engine.connect() as conn:
        df = pd.read_sql_query(
            text("SELECT * FROM holdings WHERE user_id=:uid AND segment='EQ' ORDER BY symbol"),
            conn,
            params={"uid": user_id},
        )
    return df


def get_transactions(
    user_id: int, symbol: str = None, trade_type: str = None
) -> pd.DataFrame:
    db = SessionLocal()
    sql = "SELECT * FROM transactions WHERE user_id=:uid"
    params = {"uid": user_id}
    if symbol:
        sql += " AND symbol LIKE :sym"
        params["sym"] = f"%{symbol}%"
    if trade_type and trade_type != "All":
        sql += " AND trade_type=:tt"
        params["tt"] = trade_type
    sql += " ORDER BY trade_date DESC, id DESC"
    df = pd.read_sql_query(text(sql), db, params=params)
    db.close()
    return df


def get_pnl(user_id: int, term: str = None) -> pd.DataFrame:
    db = SessionLocal()
    sql = "SELECT * FROM pnl WHERE user_id=:uid"
    params = {"uid": user_id}
    if term and term != "All":
        sql += " AND term_type=:term"
        params["term"] = term
    sql += " ORDER BY sell_date DESC"
    df = pd.read_sql_query(text(sql), db, params=params)
    db.close()
    return df


def get_intraday(user_id: int) -> pd.DataFrame:
    db = SessionLocal()
    df = pd.read_sql_query(
        text("SELECT * FROM intraday WHERE user_id=:uid ORDER BY trade_date DESC"),
        db,
        params={"uid": user_id},
    )
    db.close()
    return df


def get_quick_stats(user_id: int) -> dict:
    db = SessionLocal()
    h = db.execute(
        text(
            "SELECT COUNT(*), COALESCE(SUM(total_invested),0) FROM holdings WHERE user_id=:uid AND segment='EQ'"
        ),
        {"uid": user_id},
    ).first()
    p = db.execute(
        text(
            "SELECT COALESCE(SUM(gross_pnl),0), COALESCE(SUM(tax_amount),0) FROM pnl WHERE user_id=:uid"
        ),
        {"uid": user_id},
    ).first()
    i = db.execute(
        text(
            "SELECT COUNT(*), COALESCE(SUM(gross_pnl),0) FROM intraday WHERE user_id=:uid"
        ),
        {"uid": user_id},
    ).first()
    t = db.execute(
        text("SELECT COUNT(*) FROM transactions WHERE user_id=:uid"), {"uid": user_id}
    ).first()
    db.close()
    return {
        "stocks_held": h[0] or 0,
        "total_invested": h[1] or 0,
        "realized_pnl": p[0] or 0,
        "tax_due": p[1] or 0,
        "intraday_trades": i[0] or 0,
        "intraday_pnl": i[1] or 0,
        "total_txns": t[0] or 0,
    }


def get_holding_lots(user_id: int) -> pd.DataFrame:
    with engine.connect() as conn:
        txns = pd.read_sql_query(
            text("""
                SELECT symbol, isin, company_name, exchange, segment, trade_date,
                       quantity, price, trade_type
                FROM transactions
                WHERE user_id = :uid AND segment = 'EQ'
                ORDER BY trade_date ASC, id ASC
            """),
            conn,
            params={"uid": user_id},
        )

    if txns.empty:
        return pd.DataFrame()

    # ... keep the rest of the existing logic ...
    from backend.services.holdings_engine import _isin_or_sym_key

    buy_lots = defaultdict(list)
    for _, t in txns.iterrows():
        sym = _isin_or_sym_key(t["symbol"], t.get("isin", ""))
        qty = float(t["quantity"])
        price = float(t["price"])
        ttype = t["trade_type"]
        if ttype in ("BUY", "TRANSFER_IN", "BONUS", "DEMERGER_IN"):
            lot_price = 0.0 if ttype in ("BONUS", "DEMERGER_IN") else price
            buy_lots[sym].append(
                {
                    "buy_date": t["trade_date"],
                    "price": lot_price,
                    "remaining": qty,
                    "trade_type": ttype,
                    "company": t["company_name"],
                    "exchange": t["exchange"] or "NSE",
                    "segment": t["segment"] or "EQ",
                    "symbol": t["symbol"],
                }
            )
        elif ttype in ("SELL", "TRANSFER_OUT", "MERGER_OUT"):
            rem = qty
            while rem > 0 and buy_lots[sym]:
                lot = buy_lots[sym][0]
                take = min(lot["remaining"], rem)
                lot["remaining"] -= take
                rem -= take
                if lot["remaining"] <= 0:
                    buy_lots[sym].pop(0)

    today = date.today()
    rows = []
    for sym, lots in buy_lots.items():
        for lot in lots:
            if lot["remaining"] <= 0:
                continue
            try:
                buy_dt = datetime.strptime(lot["buy_date"], "%Y-%m-%d").date()
                days = (today - buy_dt).days
            except Exception:
                days = 0
            term = "LONG (>1yr)" if days > 365 else "SHORT (≤1yr)"
            tax_rate = 0.125 if days > 365 else 0.20
            rows.append(
                {
                    "Symbol": lot["symbol"],
                    "Company": lot["company"],
                    "Exchange": lot["exchange"],
                    "Segment": lot["segment"],
                    "Lot Type": lot["trade_type"],
                    "Buy Date": lot["buy_date"],
                    "Days Held": days,
                    "Term": term,
                    "Qty": round(lot["remaining"], 4),
                    "Avg Cost (₹)": round(lot["price"], 4),
                    "Invested (₹)": round(lot["price"] * lot["remaining"], 4),
                    "Tax Rate": f"{tax_rate*100:.1f}%",
                }
            )
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).sort_values(["Symbol", "Buy Date"])


def get_fy_holdings(user_id: int, fy_end_date: str) -> pd.DataFrame:
    """Holdings as of a given date (e.g. '2025-03-31')."""
    end_year = int(fy_end_date.split('-')[0])
    fy_start = f"{end_year - 1}-04-01"
    query = """
        SELECT * FROM transactions
        WHERE user_id = :uid AND trade_date <= :fy_end AND segment = 'EQ'
        ORDER BY trade_date ASC, id ASC
    """
    with engine.connect() as conn:
        df = pd.read_sql_query(
            text(query),
            conn,
            params={"uid": user_id, "fy_end": fy_end_date},
        )

    if df.empty:
        return pd.DataFrame()

    from backend.services.holdings_engine import _isin_or_sym_key
    buy_lots = defaultdict(list)
    for _, t in df.iterrows():
        sym = _isin_or_sym_key(t["symbol"], t.get("isin", ""))
        qty = float(t["quantity"])
        price = float(t["price"])
        ttype = t["trade_type"]
        if ttype in ("BUY", "TRANSFER_IN", "BONUS", "DEMERGER_IN"):
            lot_price = 0.0 if ttype in ("BONUS", "DEMERGER_IN") else price
            buy_lots[sym].append(
                {
                    "price": lot_price,
                    "remaining": qty,
                    "company": t["company_name"] or t["symbol"],
                    "exchange": t["exchange"] or "NSE",
                    "segment": t["segment"] or "EQ",
                    "symbol": t["symbol"],
                }
            )
        elif ttype in ("SELL", "TRANSFER_OUT", "MERGER_OUT"):
            rem = qty
            while rem > 0 and buy_lots[sym]:
                lot = buy_lots[sym][0]
                take = min(lot["remaining"], rem)
                lot["remaining"] -= take
                rem -= take
                if lot["remaining"] <= 0:
                    buy_lots[sym].pop(0)

    rows = []
    for sym, lots in buy_lots.items():
        active = [l for l in lots if l["remaining"] > 0]
        if not active:
            continue
        total_qty = sum(l["remaining"] for l in active)
        total_cost = sum(l["price"] * l["remaining"] for l in active)
        rows.append(
            {
                "Symbol": active[-1]["symbol"],
                "Company": active[0]["company"],
                "Exchange": active[0]["exchange"],
                "Segment": active[0]["segment"],
                "Qty": total_qty,
                "Avg Price (₹)": round(total_cost / total_qty, 2) if total_qty else 0,
                "Invested (₹)": round(total_cost, 4),
            }
        )
    return pd.DataFrame(rows).sort_values("Symbol") if rows else pd.DataFrame()


# ---------- Price fetch (keep using your existing engine_price_fetch) ----------
def fetch_current_prices(symbols: list[str]) -> dict[str, float]:
    from engine_price_fetch import fetch_current_prices as _fetch

    return _fetch(symbols)


def fetch_prices_with_change(symbols: list[str]) -> dict[str, dict]:
    from engine_price_fetch import fetch_prices_with_change as _fetch

    return _fetch(symbols)


def fetch_fno_prices(op_df) -> dict[tuple, float]:
    from engine_price_fetch import fetch_fno_prices as _fetch

    return _fetch(op_df)


# Also keep F&O helpers (get_fno_* etc.) if you need them – they are not shown here but you already have them.


# ========== HELPER: Generate FY list and date ranges ==========
def get_fy_list(current_year: int = None, years_back: int = 10) -> list[dict]:
    """
    Generate list of financial years with their date ranges.
    Returns list like:
    [
        {"fy_label": "FY 2026-27", "start_date": "2026-04-01", "end_date": "2027-03-31"},
        {"fy_label": "FY 2025-26", "start_date": "2025-04-01", "end_date": "2026-03-31"},
        ...
    ]
    """
    if current_year is None:
        current_year = date.today().year

    fy_list = []
    for i in range(years_back):
        fy_year = current_year - i
        fy_start = f"{fy_year}-04-01"
        fy_end = f"{fy_year + 1}-03-31"
        fy_label = f"FY {fy_year}-{str(fy_year+1)[-2:]}"
        fy_list.append(
            {"fy_label": fy_label, "start_date": fy_start, "end_date": fy_end}
        )

    return fy_list


# ========== REALIZED P&L - FY WISE ==========
def get_fy_realized_pnl(user_id: int, fy_end_date: str) -> pd.DataFrame:
    """
    Get realized P&L for a financial year (all trades closed by fy_end_date).
    fy_end_date format: 'YYYY-03-31' (e.g., '2025-03-31')
    """
    end_year = int(fy_end_date.split('-')[0])
    fy_start = f"{end_year - 1}-04-01"
    with engine.connect() as conn:
        df = pd.read_sql_query(
            text("""
                SELECT * FROM pnl 
                WHERE user_id = :uid AND sell_date >= :fy_start AND sell_date <= :fy_end 
                ORDER BY sell_date DESC
            """),
            conn,
            params={"uid": user_id, "fy_start": fy_start, "fy_end": fy_end_date},
        )

    if df.empty:
        return pd.DataFrame()

    # Format the dataframe for display
    df_display = df[
        [
            "sell_date",
            "symbol",
            "quantity",
            "buy_price",
            "sell_price",
            "gross_pnl",
            "tax_amount",
            "net_pnl",
        ]
    ].copy()
    df_display.columns = [
        "Sell Date",
        "Symbol",
        "Qty",
        "Buy Price",
        "Sell Price",
        "Gross P&L",
        "Tax",
        "Net P&L",
    ]

    return df_display.sort_values("Sell Date", ascending=False).reset_index(drop=True)


def get_fy_realized_pnl_summary(user_id: int, fy_end_date: str) -> dict:
    """
    Get summary statistics for realized P&L for a FY.
    Returns dict with total_gross, total_net, num_trades, winning_trades, etc.
    """
    end_year = int(fy_end_date.split('-')[0])
    fy_start = f"{end_year - 1}-04-01"
    with engine.connect() as conn:
        df = pd.read_sql_query(
            text("""
                SELECT gross_pnl, net_pnl FROM pnl 
                WHERE user_id = :uid AND sell_date >= :fy_start AND sell_date <= :fy_end
            """),
            conn,
            params={"uid": user_id, "fy_start": fy_start, "fy_end": fy_end_date},
        )

    if df.empty:
        return {
            "total_gross_pnl": 0,
            "total_net_pnl": 0,
            "num_trades": 0,
            "winning_trades": 0,
            "losing_trades": 0,
            "avg_profit": 0,
            "avg_loss": 0,
        }

    df["gross_pnl"] = pd.to_numeric(df["gross_pnl"], errors="coerce").fillna(0)
    df["net_pnl"] = pd.to_numeric(df["net_pnl"], errors="coerce").fillna(0)

    winning = df[df["gross_pnl"] > 0]
    losing = df[df["gross_pnl"] < 0]

    return {
        "total_gross_pnl": round(df["gross_pnl"].sum(), 4),
        "total_net_pnl": round(df["net_pnl"].sum(), 4),
        "num_trades": len(df),
        "winning_trades": len(winning),
        "losing_trades": len(losing),
        "avg_profit": round(winning["gross_pnl"].mean(), 4) if len(winning) > 0 else 0,
        "avg_loss": round(losing["gross_pnl"].mean(), 4) if len(losing) > 0 else 0,
    }


# ========== INTRADAY TRADES - FY WISE ==========
def get_fy_intraday(user_id: int, fy_end_date: str) -> pd.DataFrame:
    """
    Get intraday trades for a financial year.
    fy_end_date format: 'YYYY-03-31' (e.g., '2025-03-31')
    """
    end_year = int(fy_end_date.split('-')[0])
    fy_start = f"{end_year - 1}-04-01"
    with engine.connect() as conn:
        df = pd.read_sql_query(
            text("""
                SELECT * FROM intraday 
                WHERE user_id = :uid AND trade_date >= :fy_start AND trade_date <= :fy_end 
                ORDER BY trade_date DESC
            """),
            conn,
            params={"uid": user_id, "fy_start": fy_start, "fy_end": fy_end_date},
        )

    if df.empty:
        return pd.DataFrame()

    # Format the dataframe for display
    df_display = df[
        ["trade_date", "symbol", "quantity", "buy_price", "sell_price", "gross_pnl"]
    ].copy()
    df_display.columns = ["Date", "Symbol", "Qty", "Buy (₹)", "Sell (₹)", "P&L (₹)"]

    return df_display.sort_values("Date", ascending=False).reset_index(drop=True)


def get_fy_intraday_summary(user_id: int, fy_end_date: str) -> dict:
    """
    Get summary statistics for intraday trades for a FY.
    """
    end_year = int(fy_end_date.split('-')[0])
    fy_start = f"{end_year - 1}-04-01"
    with engine.connect() as conn:
        df = pd.read_sql_query(
            text("""
                SELECT gross_pnl FROM intraday 
                WHERE user_id = :uid AND trade_date >= :fy_start AND trade_date <= :fy_end
            """),
            conn,
            params={"uid": user_id, "fy_start": fy_start, "fy_end": fy_end_date},
        )

    if df.empty:
        return {
            "total_intraday_pnl": 0,
            "num_intraday_trades": 0,
            "winning_intraday": 0,
            "losing_intraday": 0,
            "intraday_win_rate": 0,
            "best_intraday": 0,
        }

    df["gross_pnl"] = pd.to_numeric(df["gross_pnl"], errors="coerce").fillna(0)

    winning = len(df[df["gross_pnl"] > 0])
    losing = len(df[df["gross_pnl"] < 0])
    total = len(df)
    win_rate = round((winning / total * 100), 1) if total > 0 else 0

    return {
        "total_intraday_pnl": round(df["gross_pnl"].sum(), 4),
        "num_intraday_trades": total,
        "winning_intraday": winning,
        "losing_intraday": losing,
        "intraday_win_rate": win_rate,
        "best_intraday": round(df["gross_pnl"].max(), 4),
    }


# ========== TRANSACTIONS - FY WISE ==========
def get_fy_transactions(
    user_id: int, fy_end_date: str, segment: str = None
) -> pd.DataFrame:
    """
    Get transactions for a financial year.
    fy_end_date format: 'YYYY-03-31' (e.g., '2025-03-31')
    segment: optional filter ('EQ', 'FNO', 'All', or None)
    """
    end_year = int(fy_end_date.split('-')[0])
    fy_start = f"{end_year - 1}-04-01"

    if segment == 'FNO':
        with engine.connect() as conn:
            query = """
                SELECT * FROM fno_transactions 
                WHERE user_id = :uid AND trade_date >= :fy_start AND trade_date <= :fy_end
                ORDER BY trade_date ASC, id ASC
            """
            df = pd.read_sql_query(
                text(query), conn, params={"uid": user_id, "fy_start": fy_start, "fy_end": fy_end_date}
            )
        if df.empty:
            return pd.DataFrame()
        df['segment'] = 'FNO'
        return df.sort_values(by=['trade_date', 'id'], ascending=[False, False]).reset_index(drop=True)

    elif segment == 'All':
        eq_df = get_fy_transactions(user_id, fy_end_date, segment='EQ')
        fno_df = get_fy_transactions(user_id, fy_end_date, segment='FNO')
        if eq_df.empty and fno_df.empty:
            return pd.DataFrame()
        if eq_df.empty:
            return fno_df
        if fno_df.empty:
            return eq_df
        eq_df['segment'] = 'EQ'
        fno_df['segment'] = 'FNO'
        combined = pd.concat([eq_df, fno_df], ignore_index=True)
        return combined.sort_values(by=['trade_date', 'id'], ascending=[False, False]).reset_index(drop=True)

    else:
        with engine.connect() as conn:
            query = """
                SELECT * FROM transactions 
                WHERE user_id = :uid AND trade_date >= :fy_start AND trade_date <= :fy_end
                  AND (segment = 'EQ' OR segment IS NULL OR segment = '')
                ORDER BY trade_date ASC, id ASC
            """
            df = pd.read_sql_query(
                text(query), conn, params={"uid": user_id, "fy_start": fy_start, "fy_end": fy_end_date}
            )

        if df.empty:
            return pd.DataFrame()

        dicts = df.to_dict('records')
        from backend.services.fifo_calculator import enrich_transactions_with_fifo
        dicts = enrich_transactions_with_fifo(dicts)
        
        enriched_df = pd.DataFrame(dicts)
        if 'segment' not in enriched_df.columns:
            enriched_df['segment'] = 'EQ'
        return enriched_df.sort_values(by=['trade_date', 'id'], ascending=[False, False]).reset_index(drop=True)


def get_fy_transactions_summary(
    user_id: int, fy_end_date: str, segment: str = None
) -> dict:
    """
    Get summary statistics for transactions for a FY.
    """
    end_year = int(fy_end_date.split('-')[0])
    fy_start = f"{end_year - 1}-04-01"

    if segment == 'FNO':
        with engine.connect() as conn:
            df = pd.read_sql_query(
                text("""
                    SELECT trade_type, quantity, price FROM fno_transactions 
                    WHERE user_id = :uid AND trade_date >= :fy_start AND trade_date <= :fy_end
                """),
                conn,
                params={"uid": user_id, "fy_start": fy_start, "fy_end": fy_end_date},
            )

        if df.empty:
            return {
                "total_transactions": 0,
                "total_buys": 0,
                "total_sells": 0,
                "total_buy_value": 0,
                "total_sell_value": 0,
            }

        buys = df[df["trade_type"] == "BUY"]
        sells = df[df["trade_type"] == "SELL"]

        buy_value = (
            pd.to_numeric(buys["quantity"], errors="coerce")
            * pd.to_numeric(buys["price"], errors="coerce")
        ).sum()
        sell_value = (
            pd.to_numeric(sells["quantity"], errors="coerce")
            * pd.to_numeric(sells["price"], errors="coerce")
        ).sum()

        return {
            "total_transactions": len(df),
            "total_buys": len(buys),
            "total_sells": len(sells),
            "total_buy_value": round(float(buy_value), 4),
            "total_sell_value": round(float(sell_value), 4),
        }

    elif segment == 'All':
        eq_sum = get_fy_transactions_summary(user_id, fy_end_date, segment='EQ')
        fno_sum = get_fy_transactions_summary(user_id, fy_end_date, segment='FNO')
        return {
            "total_transactions": eq_sum["total_transactions"] + fno_sum["total_transactions"],
            "total_buys": eq_sum["total_buys"] + fno_sum["total_buys"],
            "total_sells": eq_sum["total_sells"] + fno_sum["total_sells"],
            "total_buy_value": round(float(eq_sum["total_buy_value"] + fno_sum["total_buy_value"]), 4),
            "total_sell_value": round(float(eq_sum["total_sell_value"] + fno_sum["total_sell_value"]), 4),
        }

    else:
        with engine.connect() as conn:
            df = pd.read_sql_query(
                text("""
                    SELECT trade_type, quantity, price FROM transactions 
                    WHERE user_id = :uid AND trade_date >= :fy_start AND trade_date <= :fy_end
                      AND (segment = 'EQ' OR segment IS NULL OR segment = '')
                """),
                conn,
                params={"uid": user_id, "fy_start": fy_start, "fy_end": fy_end_date},
            )

        if df.empty:
            return {
                "total_transactions": 0,
                "total_buys": 0,
                "total_sells": 0,
                "total_buy_value": 0,
                "total_sell_value": 0,
            }

        buys = df[df["trade_type"] == "BUY"]
        sells = df[df["trade_type"] == "SELL"]

        buy_value = (
            pd.to_numeric(buys["quantity"], errors="coerce")
            * pd.to_numeric(buys["price"], errors="coerce")
        ).sum()
        sell_value = (
            pd.to_numeric(sells["quantity"], errors="coerce")
            * pd.to_numeric(sells["price"], errors="coerce")
        ).sum()

        return {
            "total_transactions": len(df),
            "total_buys": len(buys),
            "total_sells": len(sells),
            "total_buy_value": round(float(buy_value), 4),
            "total_sell_value": round(float(sell_value), 4),
        }


# ========== COMBINED FY SUMMARY ==========
def get_fy_summary(user_id: int, fy_end_date: str) -> dict:
    """
    Get combined summary for all sections (Holdings, PNL, Intraday, Transactions) for a FY.
    """
    return {
        "realized_pnl": get_fy_realized_pnl_summary(user_id, fy_end_date),
        "intraday": get_fy_intraday_summary(user_id, fy_end_date),
        "transactions": get_fy_transactions_summary(user_id, fy_end_date),
        "fy_end_date": fy_end_date,
    }
def get_realized_pnl_by_date(user_id: int, start_date: str, end_date: str) -> pd.DataFrame:
    with engine.connect() as conn:
        df = pd.read_sql_query(
            text("SELECT * FROM pnl WHERE user_id = :uid AND sell_date >= :start_date AND sell_date <= :end_date ORDER BY sell_date DESC"),
            conn,
            params={"uid": user_id, "start_date": start_date, "end_date": end_date},
        )
    if df.empty:
        return pd.DataFrame()
        
    term_clean = df["term_type"].fillna("SHORT").astype(str).str.upper()
    df["Term"] = term_clean.map(lambda t: "Long Term" if "LONG" in t else "Short Term")
    df["Short Term P&L"] = df.apply(
        lambda r: r["net_pnl"] if "SHORT" in str(r.get("term_type", "")).upper() else None, axis=1
    )
    df["Long Term P&L"] = df.apply(
        lambda r: r["net_pnl"] if "LONG" in str(r.get("term_type", "")).upper() else None, axis=1
    )

    df_display = df[
        [
            "sell_date",
            "symbol",
            "Term",
            "quantity",
            "buy_price",
            "sell_price",
            "gross_pnl",
            "tax_amount",
            "net_pnl",
            "Short Term P&L",
            "Long Term P&L",
        ]
    ].copy()
    df_display.columns = [
        "Sell Date",
        "Symbol",
        "Term",
        "Qty",
        "Buy Price",
        "Sell Price",
        "Gross P&L",
        "Tax",
        "Net P&L",
        "Short Term P&L",
        "Long Term P&L",
    ]
    return df_display.sort_values("Sell Date", ascending=False).reset_index(drop=True)

def get_realized_pnl_summary_by_date(user_id: int, start_date: str, end_date: str) -> dict:
    with engine.connect() as conn:
        df = pd.read_sql_query(
            text("SELECT gross_pnl, net_pnl, term_type FROM pnl WHERE user_id = :uid AND sell_date >= :start_date AND sell_date <= :end_date"),
            conn,
            params={"uid": user_id, "start_date": start_date, "end_date": end_date},
        )
    if df.empty:
        return {
            "total_gross_pnl": 0,
            "total_net_pnl": 0,
            "num_trades": 0,
            "winning_trades": 0,
            "losing_trades": 0,
            "avg_profit": 0,
            "avg_loss": 0,
            "st_net_pnl": 0,
            "lt_net_pnl": 0,
            "st_gross_pnl": 0,
            "lt_gross_pnl": 0,
            "st_trades": 0,
            "lt_trades": 0,
        }
    df["gross_pnl"] = pd.to_numeric(df["gross_pnl"], errors="coerce").fillna(0)
    df["net_pnl"] = pd.to_numeric(df["net_pnl"], errors="coerce").fillna(0)
    df["term_type"] = df["term_type"].fillna("SHORT").astype(str).str.upper()
    
    total_gross = float(df["gross_pnl"].sum())
    total_net = float(df["net_pnl"].sum())
    num_trades = len(df)

    st_df = df[df["term_type"].str.contains("SHORT")]
    lt_df = df[df["term_type"].str.contains("LONG")]
    
    st_net = float(st_df["net_pnl"].sum()) if not st_df.empty else 0.0
    lt_net = float(lt_df["net_pnl"].sum()) if not lt_df.empty else 0.0
    st_gross = float(st_df["gross_pnl"].sum()) if not st_df.empty else 0.0
    lt_gross = float(lt_df["gross_pnl"].sum()) if not lt_df.empty else 0.0
    
    winners = df[df["gross_pnl"] > 0]
    losers = df[df["gross_pnl"] <= 0]
    
    return {
        "total_gross_pnl": total_gross,
        "total_net_pnl": total_net,
        "num_trades": num_trades,
        "winning_trades": len(winners),
        "losing_trades": len(losers),
        "avg_profit": float(winners["gross_pnl"].mean()) if not winners.empty else 0,
        "avg_loss": float(losers["gross_pnl"].mean()) if not losers.empty else 0,
        "st_net_pnl": st_net,
        "lt_net_pnl": lt_net,
        "st_gross_pnl": st_gross,
        "lt_gross_pnl": lt_gross,
        "st_trades": len(st_df),
        "lt_trades": len(lt_df),
    }


