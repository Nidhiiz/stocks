"""
5paisa F&O Transaction Report Parser — v2

Contract format:
  SYMBOL~O:DD-MMM-YY:TYPE:STRIKE   → option (CE/PE)
  SYMBOL~F:DD-MMM-YY               → future

v2 changes:
  • Transaction Date via date_utils.to_iso_date (Excel serials were read as 01.01.1970).
  • Zero-price rows kept (settlement legs such as 'NSE-Sett-2026-11-23').
  • Deterministic trade_id per fill.
"""
import hashlib
import io
from collections import Counter
from datetime import datetime

import pandas as pd

from backend.parsers.date_utils import to_iso_date


def _sf(val, default=0.0) -> float:
    try:
        v = str(val).replace(",", "").strip()
        return float(v) if v not in ("", "nan", "None") else default
    except Exception:
        return default


def _parse_expiry(date_str: str) -> str:
    for fmt in ("%d-%b-%y", "%d/%b/%y", "%d-%b-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(str(date_str).strip(), fmt).strftime("%Y-%m-%d")
        except Exception:
            continue
    return str(date_str).strip()


def _parse_contract(contract: str) -> dict:
    parts = str(contract).strip().split("~")
    underlying = parts[0].strip()
    if len(parts) < 2:
        return {"underlying": underlying, "instrument_type": "FUT", "expiry_date": "", "strike_price": 0}
    right = parts[1]
    if right.startswith("F:"):
        return {"underlying": underlying, "instrument_type": "FUT", "expiry_date": _parse_expiry(right[2:]), "strike_price": 0}
    if right.startswith("O:"):
        seg = right[2:].split(":")
        return {
            "underlying": underlying,
            "instrument_type": seg[1].upper().strip() if len(seg) > 1 else "CE",
            "expiry_date": _parse_expiry(seg[0] if seg else ""),
            "strike_price": _sf(seg[2]) if len(seg) > 2 else 0,
        }
    return {"underlying": underlying, "instrument_type": "FUT", "expiry_date": "", "strike_price": 0}


def _trade_id(prefix: str, parts: tuple, occurrence: int) -> str:
    raw = "|".join(str(p) for p in parts) + f"|{occurrence}"
    return f"{prefix}-{hashlib.md5(raw.encode()).hexdigest()[:20]}"


def parse(file, broker: str = "5paisa") -> list[dict]:
    file_bytes = file.read() if hasattr(file, "read") else file
    fname = getattr(file, "name", "5paisa_fno.xls")

    df_raw = None
    for engine in ("openpyxl", "xlrd"):
        try:
            df_raw = pd.read_excel(io.BytesIO(file_bytes), sheet_name=0, header=None, engine=engine)
            break
        except Exception:
            continue
    if df_raw is None:
        raise ValueError("Cannot open 5paisa F&O file")

    hdr = None
    for i, row in df_raw.iterrows():
        vals = [str(v).strip() for v in row]
        if "Transaction Date" in vals and "Contract" in vals:
            hdr = i
            break
    if hdr is None:
        raise ValueError("Header row not found in 5paisa F&O file")

    df = df_raw.iloc[hdr + 1:].reset_index(drop=True)
    df.columns = [str(v).strip() for v in df_raw.iloc[hdr]]
    df = df.rename(columns={
        "Transaction Date": "trade_date",
        "Contract": "contract",
        "Type": "trade_type_raw",
        "Quantity": "quantity",
        "Price": "price",
        "Tax/Charges": "tax_charges",
        "Brokerage": "brokerage",
        "Remarks": "remarks",
    })

    df["trade_date"] = df["trade_date"].apply(to_iso_date)
    df = df.dropna(subset=["trade_date"])

    occurrences: Counter = Counter()
    results = []
    for _, row in df.iterrows():
        contract = str(row.get("contract", "")).strip()
        if not contract or contract.lower() in ("nan", "contract"):
            continue

        parsed = _parse_contract(contract)
        qty = _sf(row.get("quantity", 0))
        price = _sf(row.get("price", 0))  # 0 is valid (expiry / settlement legs)
        if qty <= 0:
            continue

        trade_type = "BUY" if str(row.get("trade_type_raw", "")).strip().lower() == "buy" else "SELL"
        trade_date = row["trade_date"]
        key = (trade_date, contract.upper(), trade_type, qty, price)
        occurrences[key] += 1

        results.append({
            "symbol": contract,
            "underlying": parsed["underlying"],
            "exchange": "NSE",
            "instrument_type": parsed["instrument_type"],
            "expiry_date": parsed["expiry_date"],
            "strike_price": parsed["strike_price"],
            "trade_date": trade_date,
            "trade_type": trade_type,
            "quantity": qty,
            "price": price,
            "brokerage": _sf(row.get("brokerage", 0)),
            "tax_charges": _sf(row.get("tax_charges", 0)),
            "broker": broker,
            "source_file": fname,
            "remarks": str(row.get("remarks", "")).strip(),
            "trade_id": _trade_id("5PF", key, occurrences[key]),
        })

    return results
