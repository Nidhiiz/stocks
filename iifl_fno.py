"""
IIFL F&O Trade Listing Parser — v4

v4 changes:
  1. Zero-price legs are KEPT (options expiring worthless / settlement legs on
     expiry day). v3 dropped them, so expired shorts stayed open and IIFL's
     premium was never booked.
  2. price = Net Rate when IIFL_USE_NET_RATE (IIFL's P&L convention).
  3. brokerage stored as the total for the trade (IIFL shows it per unit).
  4. dates via date_utils; deterministic trade_id.
"""
import hashlib
import io
from collections import Counter
from datetime import date, datetime

import pandas as pd

from backend.parsers.date_utils import to_iso_date

IIFL_USE_NET_RATE = True


def _sf(val, default=0.0) -> float:
    try:
        v = str(val).replace(",", "").strip()
        return float(v) if v not in ("", "nan", "None") else default
    except Exception:
        return default


def _parse_expiry(val) -> str:
    if val is None or str(val).strip() in ("", "nan", "None", "0"):
        return ""
    s = str(val).strip()
    if s.endswith(".0"):
        s = s[:-2]
    for fmt in ("%Y%m%d", "%d/%m/%Y", "%Y-%m-%d", "%d-%b-%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except Exception:
            continue
    return s


def _instrument_type(option_type_raw: str) -> str:
    ot = str(option_type_raw).strip().upper()
    return ot if ot in ("CE", "PE") else "FUT"


def _trade_id(prefix: str, parts: tuple, occurrence: int) -> str:
    raw = "|".join(str(p) for p in parts) + f"|{occurrence}"
    return f"{prefix}-{hashlib.md5(raw.encode()).hexdigest()[:20]}"


def parse(file, broker: str = "IIFL") -> tuple[list[dict], list[dict]]:
    file_bytes = file.read() if hasattr(file, "read") else file
    fname = getattr(file, "name", "iifl_fno.xls")

    df_raw = None
    for engine in ("xlrd", "openpyxl"):
        try:
            df_raw = pd.read_excel(io.BytesIO(file_bytes), sheet_name=0, header=None, engine=engine)
            break
        except Exception:
            continue
    if df_raw is None:
        raise ValueError("Cannot open IIFL file")

    hdr = None
    for i, row in df_raw.iterrows():
        vals = [str(v).strip() for v in row]
        if "Exchange" in vals and "Trade Date" in vals and "Buy Qty" in vals:
            hdr = i
            break
    if hdr is None:
        raise ValueError("Header row not found in IIFL F&O file")

    df = df_raw.iloc[hdr:].reset_index(drop=True)
    seen, cols = {}, []
    for c in list(df.iloc[0]):
        label = str(c).strip() if str(c) not in ("nan", "None") else "_blank_"
        seen[label] = seen.get(label, -1) + 1
        cols.append(f"{label}_{seen[label]}" if seen[label] > 0 else label)
    df.columns = cols
    df = df.iloc[1:].reset_index(drop=True).dropna(how="all")

    today = date.today()
    transactions: list[dict] = []
    contract_acc: dict[str, dict] = {}
    occurrences: Counter = Counter()

    for _, row in df.iterrows():
        exch_raw = str(row.get("Exchange", "")).strip()
        if not exch_raw or exch_raw.lower() in ("nan", "exchange"):
            continue
        exup = exch_raw.upper()
        if "FNO" not in exup and "FO" not in exup:
            continue
        clean_exch = "NSE" if "NSE" in exup else ("BSE" if "BSE" in exup else exup)

        trade_date = to_iso_date(row.get("Trade Date"))
        if not trade_date:
            continue

        code = str(row.get("Code", "")).strip()
        name = str(row.get("Name", "")).strip()
        underlying = code if code and code.lower() != "nan" else name

        expiry_raw = row.get("Expiry Date", "")
        inst_type = _instrument_type(row.get("Option Type", ""))
        expiry_date = _parse_expiry(expiry_raw) if str(expiry_raw).strip() not in ("nan", "0", "") else ""
        strike = _sf(row.get("Strike Price", 0))

        buy_qty, sell_qty = _sf(row.get("Buy Qty", 0)), _sf(row.get("Sell Qty", 0))
        buy_mkt, buy_net = _sf(row.get("Buy Market Rate", 0)), _sf(row.get("Buy Net Rate", 0))
        sell_mkt, sell_net = _sf(row.get("Sell Market Rate", 0)), _sf(row.get("Sell Net Rate", 0))
        buy_brok_unit, sell_brok_unit = _sf(row.get("Buy Brokerage", 0)), _sf(row.get("Sell Brokerage", 0))

        buy_rate = buy_net if (IIFL_USE_NET_RATE and buy_net > 0) else buy_mkt
        sell_rate = sell_net if (IIFL_USE_NET_RATE and sell_net > 0) else sell_mkt
        trade_net_qty = buy_qty - sell_qty

        closing_price = 0.0
        for k in list(row.index):
            if "Closing Price" in str(k):
                closing_price = _sf(row[k])
                break

        symbol_str = (f"{underlying}_{inst_type}_{int(strike)}_{expiry_date[:7]}" if inst_type in ("CE", "PE") else f"{underlying}_FUT_{expiry_date[:7]}")
        is_expiry_leg = bool(expiry_date) and trade_date == expiry_date

        base = dict(symbol=symbol_str, underlying=underlying, exchange=clean_exch, instrument_type=inst_type, expiry_date=expiry_date, strike_price=strike, trade_date=trade_date, broker=broker, source_file=fname)

        if buy_qty > 0:  # price 0 allowed
            key = (trade_date, symbol_str, "BUY", buy_qty, buy_rate)
            occurrences[key] += 1
            transactions.append({**base, "trade_type": "BUY", "quantity": buy_qty, "price": buy_rate, "brokerage": round(buy_brok_unit * buy_qty, 4), "tax_charges": 0.0, "remarks": "EXPIRY_SETTLEMENT" if (is_expiry_leg and buy_rate == 0) else f"MKT={buy_mkt:g}", "trade_id": _trade_id("IIF", key, occurrences[key])})

        if sell_qty > 0:  # price 0 allowed
            key = (trade_date, symbol_str, "SELL", sell_qty, sell_rate)
            occurrences[key] += 1
            transactions.append({**base, "trade_type": "SELL", "quantity": sell_qty, "price": sell_rate, "brokerage": round(sell_brok_unit * sell_qty, 4), "tax_charges": 0.0, "remarks": "EXPIRY_SETTLEMENT" if (is_expiry_leg and sell_rate == 0) else f"MKT={sell_mkt:g}", "trade_id": _trade_id("IIF", key, occurrences[key])})

        acc = contract_acc.setdefault(symbol_str, {
            "underlying": underlying, "exchange": clean_exch, "instrument_type": inst_type, "expiry_date": expiry_date, "strike_price": strike,
            "latest_date": trade_date, "net_qty_sum": 0.0, "closing_price": closing_price,
            "total_buy_value": 0.0, "total_buy_qty": 0.0, "total_sell_value": 0.0, "total_sell_qty": 0.0,
        })
        acc["net_qty_sum"] += trade_net_qty
        if trade_date >= acc["latest_date"]:
            acc["latest_date"] = trade_date
            if closing_price > 0:
                acc["closing_price"] = closing_price
        if buy_qty > 0:
            acc["total_buy_value"] += buy_qty * buy_rate
            acc["total_buy_qty"] += buy_qty
        if sell_qty > 0:
            acc["total_sell_value"] += sell_qty * sell_rate
            acc["total_sell_qty"] += sell_qty

    open_positions: list[dict] = []
    for symbol_str, acc in contract_acc.items():
        net_qty = round(acc["net_qty_sum"], 4)
        if abs(net_qty) < 0.001:
            continue
        exp_str = acc.get("expiry_date", "")
        if exp_str:
            try:
                if datetime.strptime(exp_str[:10], "%Y-%m-%d").date() < today:
                    continue
            except Exception:
                pass
        if net_qty > 0:
            q, v = acc["total_buy_qty"], acc["total_buy_value"]
        else:
            q, v = acc["total_sell_qty"], acc["total_sell_value"]
        avg_price = round(v / q, 4) if q > 0 else 0.0
        cp = acc.get("closing_price", 0.0)
        open_positions.append({
            "symbol": symbol_str, "underlying": acc["underlying"], "exchange": acc["exchange"], "instrument_type": acc["instrument_type"],
            "expiry_date": acc["expiry_date"], "strike_price": acc["strike_price"], "open_qty": net_qty, "avg_price": avg_price,
            "closing_price": cp, "unrealized_pnl": round((cp - avg_price) * net_qty, 2) if avg_price else 0,
            "trade_date": acc["latest_date"], "broker": broker, "source_file": fname, "as_of_date": acc["latest_date"],
        })

    return transactions, open_positions
