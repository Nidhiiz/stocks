"""
5paisa Equity Transaction Report Parser — v4

v4 changes:
  • Transaction Date read via date_utils.to_iso_date. 5paisa stores Excel
    serials (46346 = 20.11.2026); pd.to_datetime turned these into 01.01.1970.
  • Columns taken from the file's header row (no fixed 9-column list).
  • Deterministic trade_id per fill, so identical fills on one day are not
    collapsed by INSERT IGNORE and re-uploads stay idempotent.

Remarks mapping (unchanged):
  Buy Trade / Auction → BUY        | Sell Trade   → SELL
  OffMarket-In        → TRANSFER_IN| OffMarket-Out→ TRANSFER_OUT
  Demerger-In         → DEMERGER_IN| Merger-Out   → MERGER_OUT
  Bonus / BI-Manual   → skipped (handled by corporate actions)
"""
import hashlib
import io
from collections import Counter

import pandas as pd

from backend.parsers.date_utils import to_iso_date

_REQUIRED = ["Transaction Date", "Company Name", "Exchange", "Type", "Quantity", "Price", "Remarks"]


def _classify(remark: str) -> str:
    r = str(remark).strip().lower()
    if "offmarket-out" in r:
        return "TRANSFER_OUT"
    if "offmarket-in" in r or r == "offmarket":
        return "TRANSFER_IN"
    if "auction" in r:
        return "AUCTION"
    if "bonus" in r or "bi-manual" in r:
        return "BONUS"
    if "demerger-in" in r:
        return "DEMERGER_IN"
    if "merger-out" in r:
        return "MERGER_OUT"
    if "buy" in r:
        return "BUY"
    if "sell" in r:
        return "SELL"
    return "UNKNOWN"


def _sf(val, default=0.0) -> float:
    try:
        v = str(val).replace(",", "").strip()
        return float(v) if v not in ("", "nan", "None") else default
    except Exception:
        return default


def _trade_id(prefix: str, parts: tuple, occurrence: int) -> str:
    raw = "|".join(str(p) for p in parts) + f"|{occurrence}"
    return f"{prefix}-{hashlib.md5(raw.encode()).hexdigest()[:20]}"


def parse(file, broker: str = "5paisa") -> list[dict]:
    file_bytes = file.read() if hasattr(file, "read") else file
    fname = getattr(file, "name", "5paisa_file.xls")

    df_raw = None
    for engine in ("openpyxl", "xlrd"):
        try:
            df_raw = pd.read_excel(io.BytesIO(file_bytes), sheet_name=0, header=None, engine=engine)
            break
        except Exception:
            continue
    if df_raw is None:
        raise ValueError("Could not open 5paisa file")

    hdr = None
    for i, row in df_raw.iterrows():
        vals = [str(v).strip() for v in row]
        if "Transaction Date" in vals and "Company Name" in vals:
            hdr = i
            break
    if hdr is None:
        raise ValueError("Header row not found in 5paisa file")

    df = df_raw.iloc[hdr + 1:].reset_index(drop=True)
    df.columns = [str(v).strip() for v in df_raw.iloc[hdr]]
    missing = [c for c in _REQUIRED if c not in df.columns]
    if missing:
        raise ValueError(f"5paisa file is missing columns: {missing}")

    df["Transaction Date"] = df["Transaction Date"].apply(to_iso_date)
    df = df.dropna(subset=["Transaction Date"])  # also drops footer rows
    df["Remarks"] = df["Remarks"].fillna("").astype(str).str.strip()

    occurrences: Counter = Counter()
    results = []
    for _, row in df.iterrows():
        exch_raw = str(row.get("Exchange", "")).strip()
        if not exch_raw or exch_raw.lower() in ("nan", "exchange"):
            continue
        exup = exch_raw.upper()
        if "FNO" in exup or "FO" in exup:
            continue

        clean_exch = "NSE" if "NSE" in exup else ("BSE" if "BSE" in exup else exup)
        company = str(row["Company Name"]).strip()
        if not company or company.lower() in ("nan", "company name"):
            continue

        trade_date = row["Transaction Date"]
        remark = row["Remarks"]
        txn_class = _classify(remark)
        qty = _sf(row["Quantity"])
        price = _sf(row["Price"])
        brokerage = _sf(row.get("Brokerage", 0))
        tax = _sf(row.get("Tax/Charges", 0))

        if qty <= 0:
            continue
        if txn_class == "AUCTION":
            txn_class = "BUY"
        if txn_class in ("BUY", "SELL") and price <= 0:
            continue
        if txn_class in ("UNKNOWN", "BONUS"):
            continue

        key = (trade_date, company.upper(), txn_class, qty, price)
        occurrences[key] += 1
        results.append({
            "symbol": company,
            "company_name": company,
            "exchange": clean_exch,
            "isin": "",
            "segment": "EQ",
            "trade_date": trade_date,
            "quantity": qty,
            "price": price,
            "trade_type": txn_class,
            "brokerage": brokerage,  # total for the trade
            "tax_charges": tax,
            "broker": broker,
            "source_file": fname,
            "remarks": remark,
            "trade_id": _trade_id("5PE", key, occurrences[key]),
        })

    return results
