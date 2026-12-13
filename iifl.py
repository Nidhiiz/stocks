"""
IIFL Trade Listing Parser — equity rows, v3

v3 changes:
  • price = Buy/Sell Net Rate when IIFL_USE_NET_RATE is True. IIFL's own P&L
    is computed on net rates (market rate ± brokerage), e.g. PNB 109.02 / 113.98.
    The market rate is kept in remarks as MKT=...
  • brokerage stored as the total for the trade (IIFL shows it per share).
  • dates via date_utils; deterministic trade_id.
"""
import hashlib
import io
from collections import Counter

import pandas as pd

from backend.parsers.date_utils import to_iso_date

IIFL_USE_NET_RATE = True


def _sf(val, default=0.0) -> float:
    try:
        v = str(val).replace(",", "").strip()
        return float(v) if v not in ("", "nan", "None") else default
    except Exception:
        return default


def _trade_id(prefix: str, parts: tuple, occurrence: int) -> str:
    raw = "|".join(str(p) for p in parts) + f"|{occurrence}"
    return f"{prefix}-{hashlib.md5(raw.encode()).hexdigest()[:20]}"


def parse(file, broker: str = "IIFL") -> list[dict]:
    file_bytes = file.read() if hasattr(file, "read") else file
    fname = getattr(file, "name", "iifl_file.xls")

    df_raw = None
    for engine in ("xlrd", "openpyxl"):
        try:
            df_raw = pd.read_excel(io.BytesIO(file_bytes), sheet_name=0, header=None, engine=engine)
            break
        except Exception:
            continue
    if df_raw is None:
        raise ValueError("Could not open IIFL file")

    hdr = None
    for i, row in df_raw.iterrows():
        vals = [str(v).strip() for v in row]
        if "Exchange" in vals and "Trade Date" in vals and "Buy Qty" in vals:
            hdr = i
            break
    if hdr is None:
        raise ValueError("Header row not found in IIFL file")

    df = df_raw.iloc[hdr:].reset_index(drop=True)
    seen, cols = {}, []
    for c in list(df.iloc[0]):
        label = str(c).strip() if str(c) not in ("nan", "None") else "_blank_"
        seen[label] = seen.get(label, -1) + 1
        cols.append(f"{label}_{seen[label]}" if seen[label] > 0 else label)
    df.columns = cols
    df = df.iloc[1:].reset_index(drop=True).dropna(how="all")

    occurrences: Counter = Counter()
    results = []
    for _, row in df.iterrows():
        exch_raw = str(row.get("Exchange", "")).strip()
        if not exch_raw or exch_raw.lower() in ("nan", "exchange"):
            continue
        exup = exch_raw.upper()
        if "FNO" in exup or "FO" in exup:
            continue  # F&O rows → iifl_fno.py

        clean_exch = "NSE" if "NSE" in exup else ("BSE" if "BSE" in exup else exch_raw)
        trade_date = to_iso_date(row.get("Trade Date"))
        if not trade_date:
            continue

        name = str(row.get("Name", "")).strip()
        code = str(row.get("Code", "")).strip()
        symbol = name if name and name.lower() != "nan" else code

        buy_qty, sell_qty = _sf(row.get("Buy Qty", 0)), _sf(row.get("Sell Qty", 0))
        if buy_qty <= 0 and sell_qty <= 0:
            continue

        buy_mkt, buy_net = _sf(row.get("Buy Market Rate", 0)), _sf(row.get("Buy Net Rate", 0))
        sell_mkt, sell_net = _sf(row.get("Sell Market Rate", 0)), _sf(row.get("Sell Net Rate", 0))
        buy_brok_unit, sell_brok_unit = _sf(row.get("Buy Brokerage", 0)), _sf(row.get("Sell Brokerage", 0))

        buy_price = buy_net if (IIFL_USE_NET_RATE and buy_net > 0) else buy_mkt
        sell_price = sell_net if (IIFL_USE_NET_RATE and sell_net > 0) else sell_mkt

        base = dict(symbol=symbol, company_name=symbol, exchange=clean_exch, isin="", segment="EQ", trade_date=trade_date, broker=broker, source_file=fname, tax_charges=0.0)

        if buy_qty > 0 and buy_price > 0:
            key = (trade_date, symbol.upper(), "BUY", buy_qty, buy_price)
            occurrences[key] += 1
            results.append({**base, "quantity": buy_qty, "price": buy_price, "trade_type": "BUY", "brokerage": round(buy_brok_unit * buy_qty, 4), "remarks": f"MKT={buy_mkt:g}", "trade_id": _trade_id("IIE", key, occurrences[key])})

        if sell_qty > 0 and sell_price > 0:
            key = (trade_date, symbol.upper(), "SELL", sell_qty, sell_price)
            occurrences[key] += 1
            results.append({**base, "quantity": sell_qty, "price": sell_price, "trade_type": "SELL", "brokerage": round(sell_brok_unit * sell_qty, 4), "remarks": f"MKT={sell_mkt:g}", "trade_id": _trade_id("IIE", key, occurrences[key])})

    return results
