"""
5paisa Ledger Report Parser — v2
==================================
File: LedgerReport_<ClientID>_<n>.xls  (XLSX internally)
Sheet: LedgerReport

Header rows (0-10):
  Row 4:  Report Name / date range
  Row 7:  Total Debit
  Row 8:  Total Credit
  Row 9:  Closing Balance
  Row 10: Opening Balance

Data starts at Row 12 (column headers), Row 13 onwards = transactions
Columns: Date | Segment | Particular | Description | Debit | Credit | Balance

Particular types:
  Funds Added             → deposit from bank
  Funds Withdrawn         → withdrawal to bank
  Bill - Cash             → equity settlement bill
  Bill - FNO              → F&O settlement bill
  Charges - Margin Plus   → margin interest
  MTF Interest            → MTF loan interest
  MTF Funding             → MTF loan disbursed
  MTF Funding Repayment   → MTF loan repaid
  DP AMC Charges          → DP annual charges
  DP txn Charges          → DP transaction charges
  Net Banking Charges     → net banking fee (₹10 per Funds Added txn)
  Charges - Delayed Payment → delayed payment charge
  Brokerage Reversal      → brokerage refund

v2 changes:
  - segment column now returned per transaction (NSEEQ / NSEFO / BSEEQ)
  - gateway_linked_funds: links each Net Banking Charges ₹10 debit to its
    same-day Funds Added credit (for clean bank reconciliation)
  - mtf_net summary key added
  - bank_ref extracted from Description field (masked account number)
"""
import io
import re
import pandas as pd
from collections import defaultdict
from backend.parsers.date_utils import to_iso_date


def _sf(val, default=0.0) -> float:
    try:
        v = str(val).strip()
        return float(v) if v not in ("", "nan", "None") else default
    except Exception:
        return default


def _extract_bank_ref(desc: str) -> str:
    """Extract masked bank account reference from 5paisa Description.
    e.g. 'XXXXXXXXXX7574' or 'from HDFC BANK A/C XXXX1234'
    """
    m = re.search(r'([X\d]{6,})', desc)
    return m.group(1) if m else ""


def parse(file) -> dict:
    file_bytes = file.read() if hasattr(file, "read") else file
    df_raw = pd.read_excel(io.BytesIO(file_bytes), sheet_name=0,
                           engine="openpyxl", header=None)

    # ── Extract summary rows ──────────────────────────────────────────────────
    total_debit    = 0.0
    total_credit   = 0.0
    closing_bal    = 0.0
    opening_bal    = 0.0
    date_range     = ""

    for i in range(12):
        row = df_raw.iloc[i]
        vals = [str(v).strip() for v in row if str(v).strip() not in ("nan", "None", "")]
        if not vals:
            continue
        label = vals[0].lower()
        if "report name" in label or "ledger report" in label:
            m = re.search(r'(\d{4}-\d{2}-\d{2})\s+to\s+(\d{4}-\d{2}-\d{2})', vals[0])
            if m:
                date_range = f"{m.group(1)} to {m.group(2)}"
        if "total debit"     in label and len(vals) > 1: total_debit  = _sf(vals[1])
        if "total credit"    in label and len(vals) > 1: total_credit = _sf(vals[1])
        if "closing balance" in label and len(vals) > 1: closing_bal  = _sf(vals[1])
        if "opening balance" in label and len(vals) > 1: opening_bal  = _sf(vals[1])

    # ── Read transaction data ─────────────────────────────────────────────────
    df = pd.read_excel(io.BytesIO(file_bytes), sheet_name=0,
                       engine="openpyxl", header=None, skiprows=12)
    df = df.iloc[:, :7]   # keep only first 7 columns
    df.columns = ["Date", "Segment", "Particular", "Description", "Debit", "Credit", "Balance"]
    df = df[df["Particular"].notna()]
    df = df[df["Particular"].astype(str).str.strip() != "Particular"]

    # Remove footer rows
    for kw in ("sebi", "copyright", "cin", "email", "statement"):
        df = df[~df["Particular"].astype(str).str.lower().str.startswith(kw)]

    df["Debit"]   = df["Debit"].apply(_sf)
    df["Credit"]  = df["Credit"].apply(_sf)
    df["Balance"] = df["Balance"].apply(_sf)
    # Serial numbers handled; text dates keep the previous month-first reading
    df["Date"]    = pd.to_datetime(df["Date"].apply(lambda v: to_iso_date(v, dayfirst=False)), errors="coerce")
    df = df.dropna(subset=["Date"])
    df["Month"]   = df["Date"].dt.to_period("M").astype(str)

    # Clean segment column
    df["Segment"] = df["Segment"].astype(str).str.strip().replace("nan", "")

    part = df["Particular"].astype(str).str.strip()

    # ── Fund movements ────────────────────────────────────────────────────────
    funds_added     = df[part == "Funds Added"]["Credit"].sum()
    funds_withdrawn = df[part == "Funds Withdrawn"]["Debit"].sum()
    net_invested    = funds_added - funds_withdrawn

    # ── Trading activity ──────────────────────────────────────────────────────
    eq_bills  = df[part == "Bill - Cash"]
    fno_bills = df[part == "Bill - FNO"]

    eq_debit   = eq_bills["Debit"].sum()
    eq_credit  = eq_bills["Credit"].sum()
    fno_debit  = fno_bills["Debit"].sum()
    fno_credit = fno_bills["Credit"].sum()

    # ── Charges breakdown ─────────────────────────────────────────────────────
    margin_interest  = df[part == "Charges - Margin Plus"]["Debit"].sum()
    mtf_interest     = df[part == "MTF Interest"]["Debit"].sum()
    dp_amc           = df[part == "DP AMC Charges"]["Debit"].sum()
    dp_txn           = df[part == "DP txn Charges"]["Debit"].sum()
    net_banking      = df[part == "Net Banking Charges"]["Debit"].sum()
    delayed_payment  = df[part == "Charges - Delayed Payment"]["Debit"].sum()
    brok_reversal    = df[part == "Brokerage Reversal"]["Credit"].sum()
    mtf_funding      = df[part == "MTF Funding"]["Credit"].sum()
    mtf_repayment    = df[part == "MTF Funding Repayment"]["Debit"].sum()

    total_charges = (margin_interest + mtf_interest + dp_amc +
                     dp_txn + net_banking + delayed_payment - brok_reversal)

    # ── Gateway-linked funds: link ₹10 Net Banking Charges to same-day Funds Added ──
    funds_dates = set(
        df[part == "Funds Added"]["Date"].dt.strftime("%Y-%m-%d").tolist()
    )
    gateway_df = df[part == "Net Banking Charges"].copy()
    gateway_df["date_str"] = gateway_df["Date"].dt.strftime("%Y-%m-%d")
    funds_added_df = df[part == "Funds Added"].copy()
    funds_added_df["date_str"] = funds_added_df["Date"].dt.strftime("%Y-%m-%d")

    gateway_linked_funds: dict = {}
    for date_str in funds_dates:
        fa_amt  = funds_added_df[funds_added_df["date_str"] == date_str]["Credit"].sum()
        gw_fee  = gateway_df[gateway_df["date_str"] == date_str]["Debit"].sum()
        if fa_amt > 0:
            gateway_linked_funds[date_str] = {
                "funds_added": fa_amt,
                "gateway_fee": gw_fee,
                "net_received": fa_amt - gw_fee,
            }

    # ── Monthly activity ──────────────────────────────────────────────────────
    monthly = df.groupby("Month").agg(
        total_credit=("Credit", "sum"),
        total_debit=("Debit", "sum"),
        txn_count=("Particular", "count"),
    ).reset_index()

    top_credit_months = monthly.nlargest(3, "total_credit")[["Month", "total_credit"]].to_dict("records")
    top_txn_months    = monthly.nlargest(3, "txn_count")[["Month", "txn_count"]].to_dict("records")

    # ── Funds Added sources (bank name from description) ──────────────────────
    funds_df = df[part == "Funds Added"].copy()
    bank_totals = defaultdict(float)
    for _, row in funds_df.iterrows():
        desc = str(row["Description"])
        m = re.search(r'from\s+([A-Z ]+BANK[A-Z ]*)', desc, re.IGNORECASE)
        bank = m.group(1).strip().title() if m else "Unknown"
        bank_totals[bank] += row["Credit"]

    # ── All transactions (Segment column now included) ────────────────────────
    txns_df = df[["Date", "Segment", "Particular", "Description",
                  "Debit", "Credit", "Balance"]].copy()
    txns_df["Date"] = txns_df["Date"].dt.strftime("%Y-%m-%d")

    # Add voucher_type (mapped from Particular for API consistency)
    def _voucher_type(particular: str) -> str:
        p = particular.strip()
        if p in ("Funds Added",):
            return "Bank Receipts"
        if p in ("Funds Withdrawn",):
            return "Bank Payments"
        if p in ("Bill - Cash", "Bill - FNO"):
            return "Book Voucher"
        if p in ("MTF Funding", "MTF Funding Repayment"):
            return "Journal Entry"
        return "Journal Entry"

    # Add bank_ref for bank flow rows
    def _get_bank_ref(row) -> str:
        if row["Particular"] in ("Funds Added", "Funds Withdrawn"):
            return _extract_bank_ref(str(row["Description"]))
        return ""

    txns = txns_df.to_dict("records")
    for t in txns:
        t["Voucher_Type"] = _voucher_type(str(t.get("Particular", "")))
        t["Cost_Center"]  = str(t.get("Segment", ""))  # Segment acts as cost_center
        t["bank_ref"]     = _get_bank_ref(t)

    return {
        "broker":           "5paisa",
        "date_range":       date_range,
        "opening_balance":  opening_bal,
        "closing_balance":  closing_bal,
        "total_debit":      total_debit,
        "total_credit":     total_credit,

        # Fund movements
        "funds_added":      funds_added,
        "funds_withdrawn":  funds_withdrawn,
        "net_invested":     net_invested,
        "bank_sources":     dict(bank_totals),
        "gateway_linked_funds": gateway_linked_funds,

        # Trading
        "eq_debit":         eq_debit,
        "eq_credit":        eq_credit,
        "fno_debit":        fno_debit,
        "fno_credit":       fno_credit,
        "eq_net":           eq_credit - eq_debit,
        "fno_net":          fno_credit - fno_debit,

        # Margin (5paisa doesn't show margin blocks in ledger typically)
        "margin_blocked":   0.0,
        "margin_released":  0.0,
        "margin_net":       0.0,

        # Charges
        "margin_interest":  margin_interest,
        "mtf_interest":     mtf_interest,
        "dp_amc":           dp_amc,
        "dp_txn":           dp_txn,
        "net_banking":      net_banking,
        "delayed_payment":  delayed_payment,
        "brokerage_reversal": brok_reversal,
        "mtf_funding":      mtf_funding,
        "mtf_repayment":    mtf_repayment,
        "mtf_net":          mtf_funding - mtf_repayment,
        "total_charges":    total_charges,
        "pledge_charges":   0.0,
        "call_trade":       0.0,

        # Monthly
        "monthly":          monthly.to_dict("records"),
        "top_credit_months": top_credit_months,
        "top_txn_months":   top_txn_months,

        # Raw (Segment / Voucher_Type / Cost_Center / bank_ref now included)
        "transactions":     txns,
        "total_rows":       len(txns),
    }