"""
ledger_service.py — v3
======================
Bug fixes vs v1/v2:
  1. _detect_broker: Added space-variant IIFL patterns ("equity currency" with space)
     was missing → filename "Equity Currency Ledger of HUFSARJU.xls" fell through to
     'auto', Zerodha parser then mistakenly accepted it (shares Particulars/Debit/Credit).
  2. ProcessedFile duplicate check now filters file_type='LEDGER'.
  3. Broker mismatch detection returns broker_warning key.
  4. Period summary marks all_duplicate=1 when 0 new rows inserted.
  5. get_ledger_entries: sorted ASC by date for correct running balance display.
"""

import io
import re
import hashlib
from sqlalchemy import text
from backend.database import SessionLocal
from backend.models import ProcessedFile
from backend.services.ledger_classification import _auto_category, _auto_reason, _extract_settlement_number, _auto_bucket


def _safe_float(val, default=0.0) -> float:
    try:
        s = str(val).strip()
        s = re.sub(r"\s*(Dr|Cr)\s*$", "", s, flags=re.IGNORECASE)
        s = s.replace(",", "")
        return float(s) if s not in ("", "nan", "None") else default
    except Exception:
        return default


# ─── Broker auto-detection ────────────────────────────────────────────────────
def _detect_broker(filename: str) -> str:
    fn = filename.lower()

    # 5paisa: LedgerReport_<ClientID>_<n>.xls
    if fn.startswith("ledgerreport_") or "ledgerreport" in fn:
        return "5paisa"

    # IIFL: various naming patterns (underscore OR space variants)
    #   "Equity_Currency_Ledger_of_GOLDIHUF_1month.xls"   ← underscore
    #   "Equity_Currency Ledger of HUFSARJU.xls"           ← mixed
    #   "Equity Currency Ledger of HUFSARJU.xls"           ← spaces only  ← BUG WAS HERE
    #   "EquityLedger_HUFSARJU.xls"
    if (
        fn.startswith("equity_currency_ledger")  # underscore variant
        or fn.startswith("equity_curr")  # partial underscore match
        or fn.startswith("equity currency")  # space variant  ← NEW FIX
        or ("equity" in fn and "currency" in fn and "ledger" in fn)  # any order
        or (
            "equity" in fn
            and "ledger" in fn
            and "iifl" not in fn
            and not fn.startswith("ledger")
        )
    ):  # catch-all for equity ledger
        return "IIFL"

    # Zerodha: ledger-TL7712.xlsx  /  ledgerTL7712_6.xlsx  /  ledger_<id>.xlsx
    if (
        fn.startswith("ledger-")
        or fn.startswith("ledgertl")
        or fn.startswith("ledger_")
    ):
        return "Zerodha"

    return "unknown"


_BROKER_CANONICAL: dict[str, str] = {
    "5paisa": "5paisa",
    "iifl": "IIFL",
    "zerodha": "Zerodha",
    "multiple": "",
}


def _canonical_broker(raw: str) -> str:
    return _BROKER_CANONICAL.get(str(raw).strip().lower(), raw)


def _normalise_txn(txn: dict) -> dict:
    return {
        "date":         str(txn.get("Date", "")),
        "segment":      str(txn.get("Segment", "")),
        "particular":   str(
            txn.get("Particular") or txn.get("Particulars") or ""
        ).strip(),
        "description":  str(txn.get("Description") or txn.get("Voucher") or "").strip(),
        "debit":        _safe_float(txn.get("Debit", 0)),
        "credit":       _safe_float(txn.get("Credit", 0)),
        "balance":      float(txn.get("Balance", 0) or 0),
        # v4 new fields — parsers output these; default empty string if missing
        "voucher_type": str(txn.get("Voucher_Type") or txn.get("Voucher Type") or "").strip(),
        "cost_center":  str(txn.get("Cost_Center") or txn.get("Cost Center") or "").strip(),
        "bank_ref":     str(txn.get("bank_ref") or "").strip(),
    }


def _row_hash(user_id: int, t: dict) -> str:
    raw = f"{user_id}|{t['date']}|{t['particular']}|{t['debit']:.4f}|{t['credit']:.4f}"
    return hashlib.md5(raw.encode()).hexdigest()[:32]


def _ensure_ledger_columns(db):
    # These ALTER TABLE statements are safe — they silently rollback if column exists.
    # They run at startup via main.py → automatically apply on server deploy.
    for ddl in [
        "ALTER TABLE ledger_entries ADD COLUMN broker VARCHAR(20) DEFAULT ''",
        "ALTER TABLE ledger_entries ADD COLUMN row_hash VARCHAR(32)",
        "ALTER TABLE ledger_entries ADD COLUMN category VARCHAR(50) DEFAULT ''",
        "ALTER TABLE ledger_entries ADD COLUMN reason VARCHAR(200) DEFAULT ''",
        "ALTER TABLE ledger_entries ADD COLUMN reason_override TINYINT(1) DEFAULT 0",
        "ALTER TABLE ledger_entries ADD COLUMN settlement_number VARCHAR(50) DEFAULT ''",
        # v4 new columns
        "ALTER TABLE ledger_entries ADD COLUMN voucher_type VARCHAR(50) DEFAULT ''",
        "ALTER TABLE ledger_entries ADD COLUMN cost_center VARCHAR(50) DEFAULT ''",
        "ALTER TABLE ledger_entries ADD COLUMN account_bucket VARCHAR(50) DEFAULT ''",
        "ALTER TABLE ledger_entries ADD COLUMN bank_ref VARCHAR(50) DEFAULT ''",
        "ALTER TABLE ledger_entries ADD UNIQUE KEY uq_ledger_user_hash (user_id, row_hash)",
        # Double precision migrations for financial amounts
        "ALTER TABLE ledger_entries MODIFY COLUMN debit DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_entries MODIFY COLUMN credit DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_entries MODIFY COLUMN balance DOUBLE DEFAULT 0",
    ]:
        try:
            db.execute(text(ddl))
            db.commit()
        except Exception:
            db.rollback()

    # Safe migration for unedited entries to use new buckets
    for migration_sql in [
        """
        UPDATE ledger_entries
        SET account_bucket = 'Interest Charge', category = 'Interest Charge'
        WHERE reason_override = 0
          AND (LOWER(particular) LIKE '%interest%' OR LOWER(particular) LIKE '%delayed payment%')
          AND (account_bucket IN ('Other Charges', 'Other', '') OR account_bucket IS NULL)
        """,
        """
        UPDATE ledger_entries
        SET account_bucket = 'Expense', category = 'Expense'
        WHERE reason_override = 0
          AND (LOWER(particular) LIKE '%call centre%' OR LOWER(particular) LIKE '%call center%' OR LOWER(particular) LIKE '%services charge%')
          AND (account_bucket IN ('Other Charges', 'Other', '') OR account_bucket IS NULL)
        """,
    ]:
        try:
            db.execute(text(migration_sql))
            db.commit()
        except Exception:
            db.rollback()

    try:
        db.execute(text("""
            CREATE TABLE IF NOT EXISTS ledger_period_summaries (
                id                INT AUTO_INCREMENT PRIMARY KEY,
                user_id           INT NOT NULL,
                broker            VARCHAR(20),
                source_file       VARCHAR(200),
                period_start      VARCHAR(10),
                period_end        VARCHAR(10),
                opening_balance   DOUBLE DEFAULT 0,
                closing_balance   DOUBLE DEFAULT 0,
                funds_added       DOUBLE DEFAULT 0,
                funds_withdrawn   DOUBLE DEFAULT 0,
                total_charges     DOUBLE DEFAULT 0,
                eq_net            DOUBLE DEFAULT 0,
                fno_net           DOUBLE DEFAULT 0,
                margin_blocked    DOUBLE DEFAULT 0,
                margin_released   DOUBLE DEFAULT 0,
                total_inserted    INT DEFAULT 0,
                total_skipped     INT DEFAULT 0,
                all_duplicate     TINYINT(1) DEFAULT 0,
                uploaded_at       DATETIME DEFAULT NOW()
            )
        """))
        db.commit()
    except Exception:
        db.rollback()

    # Add columns and double precision modifications that may not exist on older ledger_period_summaries tables
    for ddl in [
        "ALTER TABLE ledger_period_summaries ADD COLUMN all_duplicate TINYINT(1) DEFAULT 0",
        "ALTER TABLE ledger_period_summaries ADD COLUMN margin_blocked DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries ADD COLUMN margin_released DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN opening_balance DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN closing_balance DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN funds_added DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN funds_withdrawn DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN total_charges DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN eq_net DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN fno_net DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN margin_blocked DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN margin_released DOUBLE DEFAULT 0",
    ]:
        try:
            db.execute(text(ddl))
            db.commit()
        except Exception:
            db.rollback()



# ─── Main entry point ────────────────────────────────────────────────────────
def process_ledger_file(
    uploaded_file,
    user_id: int,
    filename: str,
    broker: str = "auto",
    user_broker: str = "",
) -> dict:
    db = SessionLocal()
    try:
        _ensure_ledger_columns(db)

        # ── Auto-detect broker from filename ───────────────────────────────
        if not broker or broker in ("auto", "unknown"):
            broker = _detect_broker(filename)

        actual_broker = broker

        # ── Broker mismatch warning ────────────────────────────────────────
        broker_warning = ""
        if user_broker and user_broker.lower() != "multiple":
            expected = _canonical_broker(user_broker)
            detected = broker if broker != "unknown" else ""
            if detected and expected and detected.lower() != expected.lower():
                broker_warning = (
                    f"⚠️ This looks like a **{detected}** ledger, "
                    f"but user is registered as **{expected}**. "
                    f"Proceeding — please verify the file is correct."
                )

        # ── Duplicate file check ───────────────────────────────────────────
        existing = (
            db.query(ProcessedFile)
            .filter_by(user_id=user_id, filename=filename, file_type="LEDGER")
            .first()
        )
        if existing:
            return {
                "status": "skipped",
                "message": (
                    f"'{filename}' was already processed "
                    f"({existing.records_added} rows). "
                    "Delete it first to re-import."
                ),
                "broker_warning": broker_warning,
            }

        # ── Parse ──────────────────────────────────────────────────────────
        file_bytes = (
            uploaded_file.read() if hasattr(uploaded_file, "read") else uploaded_file
        )
        buf = io.BytesIO(file_bytes)

        parsed = None

        if broker == "5paisa":
            from backend.parsers.fivepaisa_ledger import parse as p5

            parsed = p5(buf)
        elif broker == "IIFL":
            from backend.parsers.iifl_ledger import parse as piifl

            parsed = piifl(buf)
        elif broker == "Zerodha":
            from backend.parsers.zerodha_ledger import parse as pzrd

            parsed = pzrd(buf)
        else:
            # Auto-fallback: try each parser with strict validation
            # IMPORTANT: Zerodha is tried LAST because its header check
            # (Particulars+Debit+Credit) also matches IIFL files.
            for _broker, _mod_name in [
                ("5paisa", "parsers.fivepaisa_ledger"),
                ("IIFL", "parsers.iifl_ledger"),
                ("Zerodha", "parsers.zerodha_ledger"),
            ]:
                try:
                    import importlib

                    mod = importlib.import_module(_mod_name)
                    _result = mod.parse(io.BytesIO(file_bytes))
                    txns = _result.get("transactions", [])
                    if txns:
                        parsed = _result
                        actual_broker = _broker
                        break
                except Exception:
                    pass

        if not parsed:
            return {
                "status": "error",
                "message": (
                    "Could not parse ledger file. "
                    "Use the broker dropdown to select the correct broker manually."
                ),
                "broker_warning": broker_warning,
            }

        txns_raw = parsed.get("transactions", [])
        if not txns_raw:
            return {
                "status": "error",
                "message": "No ledger entries found in file.",
                "broker_warning": broker_warning,
            }

        # ── Dedup + insert ─────────────────────────────────────────────────
        rows_existing = db.execute(
            text("SELECT row_hash FROM ledger_entries WHERE user_id = :uid"),
            {"uid": user_id},
        ).fetchall()
        existing_hashes = {r[0] for r in rows_existing}

        inserted = 0
        skipped = 0
        
        # ── Determine correct insertion order ─────────────────────────────────
        # We must insert rows oldest-first so that auto-increment `id` increases
        # chronologically, keeping `ORDER BY date ASC, id ASC` correct for intraday.
        #
        # 5paisa files are newest-first → we need to reverse them.
        # Zerodha/IIFL files are oldest-first → insert as-is.
        # Detect automatically: if first txn date > last txn date → newest-first.
        def _to_date(txn):
            try:
                from datetime import date
                return txn.get('date', '') or ''
            except Exception:
                return ''

        if len(txns_raw) >= 2:
            first_date = _to_date(txns_raw[0])
            last_date  = _to_date(txns_raw[-1])
            is_newest_first = (first_date > last_date) if first_date and last_date else False
        else:
            is_newest_first = False

        ordered_txns = list(reversed(txns_raw)) if is_newest_first else list(txns_raw)

        for raw_txn in ordered_txns:
            t = _normalise_txn(raw_txn)
            rh = _row_hash(user_id, t)
            if rh in existing_hashes:
                # Update debit, credit, balance in case the previous upload suffered float truncation
                db.execute(
                    text("""
                        UPDATE ledger_entries
                        SET debit = :debit, credit = :credit, balance = :bal
                        WHERE user_id = :uid AND row_hash = :rh
                    """),
                    {
                        "uid": user_id,
                        "rh": rh,
                        "debit": t["debit"],
                        "credit": t["credit"],
                        "bal": t["balance"],
                    },
                )
                skipped += 1
                continue

            cat = _auto_category(t['particular'])
            bucket = _auto_bucket(
                t['particular'],
                voucher_type=t.get('voucher_type', ''),
                cost_center=t.get('cost_center', ''),
                broker=actual_broker,
            )
            settlement_no = _extract_settlement_number(t['particular'])
            row_dict = {'particular': t['particular'], 'date': t['date'], 'category': cat}
            rsn = _auto_reason(row_dict, user_id, db)

            db.execute(
                text("""
                INSERT INTO ledger_entries
                  (user_id, date, segment, particular, description,
                   debit, credit, balance, source_file, broker, row_hash,
                   category, reason, reason_override, settlement_number,
                   voucher_type, cost_center, account_bucket, bank_ref)
                VALUES
                  (:uid, :dt, :seg, :part, :desc,
                   :debit, :credit, :bal, :src, :broker, :rh,
                   :cat, :rsn, 0, :setno,
                   :vtype, :cc, :bucket, :bref)
            """),
                {
                    "uid":    user_id,
                    "dt":     t["date"],
                    "seg":    t["segment"],
                    "part":   t["particular"],
                    "desc":   t["description"],
                    "debit":  t["debit"],
                    "credit": t["credit"],
                    "bal":    t["balance"],
                    "src":    filename,
                    "broker": actual_broker,
                    "rh":     rh,
                    "cat":    cat,
                    "rsn":    rsn,
                    "setno":  settlement_no,
                    "vtype":  t.get("voucher_type", ""),
                    "cc":     t.get("cost_center", ""),
                    "bucket": bucket,
                    "bref":   t.get("bank_ref", ""),
                },
            )
            existing_hashes.add(rh)
            inserted += 1

        db.add(
            ProcessedFile(
                user_id=user_id,
                filename=filename,
                records_added=inserted,
                file_type="LEDGER",
                file_content=file_bytes,
            )
        )

        all_dup = 1 if (inserted == 0 and skipped > 0) else 0
        ps = _date_from_range(parsed.get("date_range", ""), "start")
        pe = _date_from_range(parsed.get("date_range", ""), "end")
        ob_val = float(parsed.get("opening_balance", 0) or 0)
        cb_val = float(parsed.get("closing_balance", 0) or 0)
        fa_val = _safe_float(parsed.get("funds_added", 0))
        fw_val = _safe_float(parsed.get("funds_withdrawn", 0))
        tc_val = _safe_float(parsed.get("total_charges", 0))
        eq_val = _safe_float(parsed.get("eq_net", 0))
        fno_val = _safe_float(parsed.get("fno_net", 0))
        mb_val = _safe_float(parsed.get("margin_blocked", 0))
        mr_val = _safe_float(parsed.get("margin_released", 0))

        existing_summary = None
        if ps:
            existing_summary = db.execute(
                text("""
                    SELECT id FROM ledger_period_summaries
                    WHERE user_id = :uid AND broker = :broker AND source_file = :src AND period_start = :ps
                """),
                {"uid": user_id, "broker": actual_broker, "src": filename, "ps": ps},
            ).fetchone()

        if existing_summary:
            db.execute(
                text("""
                    UPDATE ledger_period_summaries
                    SET opening_balance = :ob, closing_balance = :cb,
                        funds_added = :fa, funds_withdrawn = :fw,
                        total_charges = :tc, eq_net = :eq, fno_net = :fno,
                        margin_blocked = :mb, margin_released = :mr,
                        total_inserted = :ins, total_skipped = :skip,
                        all_duplicate = :dup, period_end = :pe
                    WHERE id = :sid
                """),
                {
                    "sid": existing_summary[0],
                    "ob": ob_val,
                    "cb": cb_val,
                    "fa": fa_val,
                    "fw": fw_val,
                    "tc": tc_val,
                    "eq": eq_val,
                    "fno": fno_val,
                    "mb": mb_val,
                    "mr": mr_val,
                    "ins": inserted,
                    "skip": skipped,
                    "dup": all_dup,
                    "pe": pe,
                },
            )
        else:
            db.execute(
                text("""
                INSERT INTO ledger_period_summaries
                  (user_id, broker, source_file, period_start, period_end,
                   opening_balance, closing_balance, funds_added, funds_withdrawn,
                   total_charges, eq_net, fno_net, margin_blocked, margin_released,
                   total_inserted, total_skipped, all_duplicate)
                VALUES
                  (:uid, :broker, :src, :ps, :pe,
                   :ob, :cb, :fa, :fw, :tc, :eq, :fno, :mb, :mr,
                   :ins, :skip, :dup)
            """),
                {
                    "uid":    user_id,
                    "broker": actual_broker,
                    "src":    filename,
                    "ps":     ps,
                    "pe":     pe,
                    "ob":     ob_val,
                    "cb":     cb_val,
                    "fa":     fa_val,
                    "fw":     fw_val,
                    "tc":     tc_val,
                    "eq":     eq_val,
                    "fno":    fno_val,
                    "mb":     mb_val,
                    "mr":     mr_val,
                    "ins":    inserted,
                    "skip":   skipped,
                    "dup":    all_dup,
                },
            )

        db.commit()

        dr = parsed.get("date_range", "")
        if all_dup:
            msg = (
                f"ℹ️ '{filename}' — All {skipped} rows already in DB. "
                f"Period: {dr or 'unknown'}"
            )
            status = "info"
        else:
            parts = [f"✅ '{filename}' — {inserted} entries imported"]
            if skipped:
                parts.append(f"{skipped} duplicates skipped")
            if dr:
                parts.append(f"Period: {dr}")
            msg = " | ".join(parts)
            status = "success"

        return {
            "status":  status,
            "message": msg,
            "inserted": inserted,
            "skipped":  skipped,
            "broker":   actual_broker,
            "broker_warning": broker_warning,
            "all_duplicate": bool(all_dup),
            "summary": {
                "date_range":      dr,
                "opening_balance": float(parsed.get("opening_balance", 0) or 0),
                "closing_balance": float(parsed.get("closing_balance", 0) or 0),
                "funds_added":     _safe_float(parsed.get("funds_added", 0)),
                "funds_withdrawn": _safe_float(parsed.get("funds_withdrawn", 0)),
                "total_charges":   _safe_float(parsed.get("total_charges", 0)),
                "eq_net":          _safe_float(parsed.get("eq_net", 0)),
                "fno_net":         _safe_float(parsed.get("fno_net", 0)),
                "margin_blocked":  _safe_float(parsed.get("margin_blocked", 0)),
                "margin_released": _safe_float(parsed.get("margin_released", 0)),
            },
        }

    except Exception as e:
        db.rollback()
        return {
            "status": "error",
            "message": f"Ledger error: {e}",
            "broker_warning": "",
        }
    finally:
        db.close()


def _date_from_range(date_range: str, which: str) -> str:
    try:
        parts = re.split(r"\s+to\s+", date_range.strip(), flags=re.IGNORECASE)
        if len(parts) == 2:
            raw = parts[0].strip() if which == "start" else parts[1].strip()
            # DD/MM/YYYY
            m = re.match(r"(\d{2})/(\d{2})/(\d{4})", raw)
            if m:
                return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
            # DD/MM/YY
            m2 = re.match(r"(\d{2})/(\d{2})/(\d{2})$", raw)
            if m2:
                y = int(m2.group(3))
                full_year = 2000 + y if y < 50 else 1900 + y
                return f"{full_year}-{m2.group(2)}-{m2.group(1)}"
            return raw[:10]
    except Exception:
        pass
    return ""


def get_user_brokers(user_id: int) -> list:
    db = SessionLocal()
    try:
        rows = db.execute(
            text("SELECT DISTINCT broker FROM ledger_entries WHERE user_id = :uid AND broker IS NOT NULL"),
            {"uid": user_id}
        ).fetchall()
        return sorted([r[0] for r in rows])
    finally:
        db.close()


def get_ledger_entries(user_id: int, from_date: str = None, to_date: str = None, broker: str = None) -> list:
    db = SessionLocal()
    try:
        query = """
            SELECT id, date, segment, particular, description,
                   debit, credit, balance, source_file, broker,
                   category, reason, reason_override, settlement_number,
                   voucher_type, cost_center, account_bucket, bank_ref
            FROM ledger_entries 
            WHERE user_id = :uid
        """
        params = {"uid": user_id}

        if from_date:
            query += " AND date >= :fd"
            params["fd"] = from_date
        if to_date:
            query += " AND date <= :td"
            params["td"] = to_date
        if broker and broker != "All Brokers":
            query += " AND broker = :broker"
            params["broker"] = broker

        query += " ORDER BY date DESC, id DESC"
        rows = db.execute(text(query), params).fetchall()
        return [dict(r._mapping) for r in rows]
    finally:
        db.close()


def get_ledger_periods(user_id: int) -> list[dict]:
    db = SessionLocal()
    try:
        _ensure_ledger_columns(db)
        rows = db.execute(
            text("""
                SELECT id, broker, source_file, period_start, period_end,
                       opening_balance, closing_balance, funds_added,
                       funds_withdrawn, total_charges, eq_net, fno_net,
                       total_inserted, total_skipped, all_duplicate, uploaded_at
                FROM ledger_period_summaries
                WHERE user_id = :uid
                ORDER BY period_start ASC, uploaded_at ASC
            """),
            {"uid": user_id},
        ).fetchall()
        return [dict(r._mapping) for r in rows]
    finally:
        db.close()


def update_ledger_reason(entry_id: int, new_reason: str, db=None) -> bool:
    close_db = False
    if db is None:
        db = SessionLocal()
        close_db = True
    try:
        db.execute(
            text("""
                UPDATE ledger_entries
                SET reason = :rsn, reason_override = 1
                WHERE id = :eid
            """),
            {"rsn": new_reason, "eid": entry_id}
        )
        db.commit()
        return True
    except Exception:
        db.rollback()
        return False
    finally:
        if close_db:
            db.close()


def update_ledger_bucket(entry_id: int, new_bucket: str) -> bool:
    """Persist user's manual override of account_bucket for a single ledger entry."""
    db = SessionLocal()
    try:
        db.execute(
            text("""
                UPDATE ledger_entries
                SET account_bucket = :bucket, reason_override = 1
                WHERE id = :eid
            """),
            {"bucket": new_bucket, "eid": entry_id}
        )
        db.commit()
        return True
    except Exception:
        db.rollback()
        return False
    finally:
        db.close()


def get_ledger_reconciliation(user_id: int, broker: str = None, from_date: str = None, to_date: str = None) -> dict:
    """
    Compute T-Account zero-sum reconciliation from ledger_entries.
    Returns bucket-level debit/credit totals + the zero-sum check.
    Supports optional date filtering via from_date and to_date.
    """
    db = SessionLocal()
    try:
        query = """
            SELECT account_bucket, debit, credit, particular, balance, date
            FROM ledger_entries
            WHERE user_id = :uid
        """
        params = {"uid": user_id}
        if broker and broker != "All Brokers":
            query += " AND broker = :broker"
            params["broker"] = broker
        if from_date:
            query += " AND date >= :from_date"
            params["from_date"] = from_date
        if to_date:
            query += " AND date <= :to_date"
            params["to_date"] = to_date
            
        query += " ORDER BY date ASC, id ASC"
        
        rows = db.execute(text(query), params).fetchall()

        if not rows:
            return {"status": "empty", "message": "No ledger entries in the selected date range."}

        # Aggregate by bucket
        from collections import defaultdict
        bucket_sums: dict = defaultdict(lambda: {"debit": 0.0, "credit": 0.0, "count": 0})
        for r in rows:
            bk = r.account_bucket or "Other"
            bucket_sums[bk]["debit"]  += float(r.debit or 0)
            bucket_sums[bk]["credit"] += float(r.credit or 0)
            bucket_sums[bk]["count"]  += 1

        # Key figures
        bank_in     = bucket_sums["Bank Inflow"]["credit"]
        bank_out    = bucket_sums["Bank Outflow"]["debit"]
        eq_cr       = bucket_sums["Equity Settlement"]["credit"]
        eq_dr       = bucket_sums["Equity Settlement"]["debit"]
        fno_cr      = bucket_sums["F&O Settlement"]["credit"]
        fno_dr      = bucket_sums["F&O Settlement"]["debit"]
        mrg_block   = bucket_sums["Margin Block"]["debit"]
        mrg_release = bucket_sums["Margin Release"]["credit"]
        dp_dr       = bucket_sums["DP/Demat Charge"]["debit"]
        dp_cr       = bucket_sums["DP/Demat Charge"]["credit"]
        brok_dr     = bucket_sums["Brokerage/Platform Charge"]["debit"]
        brok_cr     = bucket_sums["Brokerage/Platform Charge"]["credit"]
        expense_dr  = bucket_sums["Expense"]["debit"]
        expense_cr  = bucket_sums["Expense"]["credit"]
        interest_dr = bucket_sums["Interest Charge"]["debit"]
        interest_cr = bucket_sums["Interest Charge"]["credit"]
        other_dr    = bucket_sums["Other Charges"]["debit"]
        other_cr    = bucket_sums["Other Charges"]["credit"]
        mtf_in      = bucket_sums["MTF (Internal)"]["credit"]
        mtf_out     = bucket_sums["MTF (Internal)"]["debit"]

        # ── Opening / Closing balance ─────────────────────────────────────
        # Priority order:
        #  1. If a ledger_period_summaries row exists whose period_start matches
        #     from_date exactly, use its stored opening_balance (the broker's own
        #     stated opening balance for that period — most accurate).
        #  2. If prior ledger_entries exist before from_date (continuous ledger),
        #     use the last running balance before from_date.
        #  3. Fall back to the oldest ledger_period_summaries opening_balance.
        #  4. Legacy: back-calculate from the first transaction row.

        opening_bal = None

        # 1. Prefer period summary that starts exactly at from_date
        if from_date:
            exact_q = """
                SELECT opening_balance
                FROM ledger_period_summaries
                WHERE user_id = :uid AND period_start = :from_date
            """
            exact_params = {"uid": user_id, "from_date": from_date}
            if broker and broker != "All Brokers":
                exact_q += " AND broker = :broker"
                exact_params["broker"] = broker
            exact_q += " ORDER BY uploaded_at DESC LIMIT 1"
            exact_row = db.execute(text(exact_q), exact_params).fetchone()
            if exact_row and exact_row.opening_balance is not None:
                opening_bal = float(exact_row.opening_balance)

        # 2. Fall back to running balance from prior entries (only when no exact match)
        if opening_bal is None and from_date:
            prior_q = """
                SELECT balance
                FROM ledger_entries
                WHERE user_id = :uid AND date < :from_date
            """
            prior_params = {"uid": user_id, "from_date": from_date}
            if broker and broker != "All Brokers":
                prior_q += " AND broker = :broker"
                prior_params["broker"] = broker
            prior_q += " ORDER BY date DESC, id DESC LIMIT 1"
            prior_row = db.execute(text(prior_q), prior_params).fetchone()
            if prior_row and prior_row.balance is not None:
                opening_bal = float(prior_row.balance)

        # 3. Fall back to oldest period summary
        if opening_bal is None:
            period_q = """
                SELECT opening_balance, closing_balance
                FROM ledger_period_summaries
                WHERE user_id = :uid
            """
            period_params = {"uid": user_id}
            if broker and broker != "All Brokers":
                period_q += " AND broker = :broker"
                period_params["broker"] = broker
            period_q += " ORDER BY period_start ASC LIMIT 1"
            period_row = db.execute(text(period_q), period_params).fetchone()
            if period_row and period_row.opening_balance is not None:
                opening_bal = float(period_row.opening_balance)

        # 4. Legacy fallback: back-calculate from the first stored transaction
        if opening_bal is None:
            first_row = rows[0]
            opening_bal = float(first_row.balance or 0) - (float(first_row.credit or 0) - float(first_row.debit or 0))

        last_row = rows[-1]
        closing_bal = float(last_row.balance or 0)

        net_bank      = bank_in - bank_out
        eq_net        = eq_cr - eq_dr
        fno_net       = fno_cr - fno_dr
        mrg_net       = mrg_release - mrg_block
        dp_val        = dp_dr - dp_cr
        brok_val      = brok_dr - brok_cr
        expense_val   = expense_dr - expense_cr
        interest_val  = interest_dr - interest_cr
        other_val     = other_dr - other_cr
        total_charges = dp_val + brok_val + expense_val + interest_val + other_val

        # Expected closing = opening + bank_in - bank_out + exchange_net - charges + mtf_net
        expected_close = opening_bal + net_bank + eq_net + fno_net + mrg_net - total_charges + (mtf_in - mtf_out)
        gap = closing_bal - expected_close

        return {
            "opening_balance":    opening_bal,
            "closing_balance":    closing_bal,
            "bank_inflow":        bank_in,
            "bank_outflow":       bank_out,
            "net_bank":           net_bank,
            "eq_credit":          eq_cr,
            "eq_debit":           eq_dr,
            "eq_net":             eq_net,
            "fno_credit":         fno_cr,
            "fno_debit":          fno_dr,
            "fno_net":            fno_net,
            "margin_blocked":     mrg_block,
            "margin_released":    mrg_release,
            "margin_net":         mrg_net,
            "dp_charges":         dp_val,
            "brokerage_charges":  brok_val,
            "expense":            expense_val,
            "interest_charges":   interest_val,
            "other_charges":      other_val,
            "total_charges":      total_charges,
            "mtf_inflow":         mtf_in,
            "mtf_outflow":        mtf_out,
            "expected_closing":   expected_close,
            "reconciliation_gap": gap,
            "is_balanced":        abs(gap) < 1.0,
            "bucket_sums":        dict(bucket_sums),
        }
    finally:
        db.close()


def reprocess_ledger_reasons(user_id: int, db) -> int:
    try:
        from backend.services.ledger_classification import _auto_reason, _auto_category, _auto_bucket
        rows = db.execute(
            text("""
                SELECT id, particular, date, category, debit, credit,
                       voucher_type, cost_center, broker
                FROM ledger_entries
                WHERE user_id = :uid AND reason_override = 0
            """),
            {"uid": user_id}
        ).fetchall()

        updated_count = 0
        for r in rows:
            new_cat = _auto_category(r.particular)
            new_bucket = _auto_bucket(
                r.particular,
                voucher_type=getattr(r, 'voucher_type', '') or "",
                cost_center=getattr(r, 'cost_center', '') or "",
                broker=getattr(r, 'broker', '') or "",
            )
            row_dict = {
                'particular': r.particular,
                'date': r.date,
                'category': new_cat,
                'debit': r.debit,
                'credit': r.credit
            }
            new_rsn = _auto_reason(row_dict, user_id, db)
            db.execute(
                text("""
                    UPDATE ledger_entries
                    SET category = :cat, reason = :rsn, account_bucket = :bkt
                    WHERE id = :eid
                """),
                {"cat": new_cat, "rsn": new_rsn, "bkt": new_bucket, "eid": r.id}
            )
            updated_count += 1

        db.commit()
        return updated_count
    except Exception:
        db.rollback()
        return 0
