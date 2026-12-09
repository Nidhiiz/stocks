"""
Zerodha Ledger Parser — v4
===========================
File: ledger-TL7712.xlsx  /  ledgerTL7712_6.xlsx

Unique Zerodha markers (used to distinguish from IIFL which shares
Particulars/Debit/Credit column names):
  - "Posting Date"   (IIFL uses plain "Date")
  - "Net Balance"    (IIFL uses "Balance")
  - "Voucher Type"   (IIFL uses "Voucher")
  - "Cost Center"

v4 changes:
  - voucher_type and cost_center now returned per transaction row
  - margin_blocked / margin_released added as summary keys
    (Delivery Voucher + "blocked"/"reversed" keyword)
  - bank_ref extracted from Particulars (masked last-4 account number)
  - funds_added now uses Voucher Type == "Bank Receipts" for higher accuracy
    (fallback: keyword match)
  - charges expanded: gateway, pledge, call&trade, OFS, buyback
"""
import io
import re
import pandas as pd


def _sf(val, default=0.0) -> float:
    try:
        v = str(val).strip().replace(",", "")
        return float(v) if v not in ("", "nan", "None") else default
    except Exception:
        return default


def _extract_bank_ref(text: str) -> str:
    """Extract masked bank account reference from Zerodha particulars.
    e.g. '...to HDFC BANK LTD A/C XXXXXXXX7574...' → 'XXXXXXXX7574'
    """
    m = re.search(r'A/C\s+([X\d]+\d{4})', text, re.IGNORECASE)
    if m:
        return m.group(1)
    # payment gateway ref
    m2 = re.search(r'UPI|NEFT|IMPS|RTGS', text, re.IGNORECASE)
    return m2.group(0).upper() if m2 else ""


def parse(file) -> dict:
    file_bytes = file.read() if hasattr(file, "read") else file

    df_raw = None
    for engine in ("openpyxl", "xlrd"):
        try:
            df_raw = pd.read_excel(io.BytesIO(file_bytes), sheet_name=0,
                                   header=None, engine=engine)
            break
        except Exception:
            continue
    if df_raw is None:
        raise ValueError("Cannot open Zerodha ledger file")

    # ── Date range ────────────────────────────────────────────────────────────
    date_range = ""
    for i in range(15):
        for v in df_raw.iloc[i]:
            s = str(v)
            m = re.search(r'(\d{4}-\d{2}-\d{2})\s+to\s+(\d{4}-\d{2}-\d{2})', s)
            if m:
                date_range = f"{m.group(1)} to {m.group(2)}"

    # ── Find header row — MUST contain "Posting Date" (unique to Zerodha) ────
    hdr = None
    for i, row in df_raw.iterrows():
        vals = [str(v).strip() for v in row if str(v).strip() not in ("nan", "")]
        if "Particulars" in vals and "Debit" in vals and "Credit" in vals:
            if "Posting Date" in vals:   # ← Zerodha-unique check
                hdr = i
                break
    if hdr is None:
        raise ValueError(
            "Header row not found or file is not a Zerodha ledger "
            "(missing 'Posting Date' column — IIFL/5paisa files are not accepted here)"
        )

    df_raw.columns = list(df_raw.iloc[hdr])
    df = df_raw.iloc[hdr + 1:].reset_index(drop=True)

    # ── Rename Zerodha-specific column names to standard names ────────────────
    df = df.rename(columns={
        "Posting Date": "Date",
        "Net Balance":  "Balance",
    })

    # ── Opening balance ───────────────────────────────────────────────────────
    opening_bal = 0.0
    ob = df[df["Particulars"].astype(str).str.lower().str.contains("opening", na=False)]
    if not ob.empty:
        row0 = ob.iloc[0]
        # Prefer Net Balance (renamed to "Balance"); it holds the signed running balance.
        # Fall back to Debit column (some ledger variants put a positive debit amount there),
        # then Credit, then 0.
        bal_val  = _sf(row0.get("Balance", float("nan")))
        deb_val  = _sf(row0.get("Debit",   float("nan")))
        cred_val = _sf(row0.get("Credit",  float("nan")))

        if bal_val != 0.0:
            opening_bal = bal_val          # signed: negative = Dr balance
        elif deb_val != 0.0:
            opening_bal = -abs(deb_val)    # debit → Dr → negative convention
        elif cred_val != 0.0:
            opening_bal = abs(cred_val)    # credit → Cr → positive
        # else: stays 0.0

        df = df[~df["Particulars"].astype(str).str.lower().str.contains("opening", na=False)]

    # ── Clean footer rows ─────────────────────────────────────────────────────
    df = df[df["Particulars"].notna()]
    df = df[~df["Particulars"].astype(str).str.strip().isin(["nan", "", "Particulars"])]
    df = df[~df["Particulars"].astype(str).str.lower().str.startswith(
        ("sebi", "copyright", "cin", "email")
    )]

    # ── Safe-float conversions ────────────────────────────────────────────────
    df["Debit"]   = df["Debit"].apply(_sf)
    df["Credit"]  = df["Credit"].apply(_sf)
    df["Balance"] = df["Balance"].apply(_sf)
    df["Date"]    = pd.to_datetime(df["Date"], errors="coerce")
    df            = df.dropna(subset=["Date"])
    df["Month"]   = df["Date"].dt.to_period("M").astype(str)

    # ── Voucher Type and Cost Center (kept throughout now) ────────────────────
    if "Voucher Type" not in df.columns:
        df["Voucher Type"] = ""
    if "Cost Center" not in df.columns:
        df["Cost Center"] = ""
    df["Voucher Type"] = df["Voucher Type"].astype(str).str.strip().replace("nan", "")
    df["Cost Center"]  = df["Cost Center"].astype(str).str.strip().replace("nan", "")

    part = df["Particulars"].astype(str).str.strip()
    vtype = df["Voucher Type"].str.strip()

    # ── Fund movements — prefer Voucher Type, fallback to keyword ─────────────
    bank_receipts_mask = vtype.str.lower() == "bank receipts"
    bank_payments_mask = vtype.str.lower() == "bank payments"

    # Fallback keyword masks (for files where Voucher Type is blank)
    kw_in_mask  = part.str.contains(
        r"Payin|pay in|fund credit|funds added|payment gateway", case=False, na=False
    ) & (df["Credit"] > 0)
    kw_out_mask = part.str.contains(
        r"Payout of|withdrawal|transferred back", case=False, na=False
    )

    funds_added_mask     = bank_receipts_mask | (kw_in_mask & ~bank_receipts_mask.any())
    funds_withdrawn_mask = bank_payments_mask | (kw_out_mask & ~bank_payments_mask.any())

    funds_added     = df[funds_added_mask]["Credit"].sum()
    funds_withdrawn = df[funds_withdrawn_mask]["Debit"].sum()

    # ── Equity Settlement ─────────────────────────────────────────────────────
    eq_mask = (
        part.str.contains(
            r"Net settlement for Equity|settlement.*equity|nseeq|bseeq",
            case=False, na=False
        )
    )
    eq_cr = df[eq_mask]["Credit"].sum()
    eq_dr = df[eq_mask]["Debit"].sum()

    # ── F&O Settlement ────────────────────────────────────────────────────────
    fno_mask = part.str.contains(
        r"Net obligation for Equity F&O|fno|nsefno|bsefno",
        case=False, na=False
    )
    fno_cr = df[fno_mask]["Credit"].sum()
    fno_dr = df[fno_mask]["Debit"].sum()

    # ── Margin (Delivery Voucher type + keyword) ──────────────────────────────
    margin_block_mask = (
        part.str.contains(r"blocked", case=False, na=False)
    )
    margin_release_mask = (
        part.str.contains(r"reversed", case=False, na=False)
    )
    margin_blocked  = df[margin_block_mask]["Debit"].sum()
    margin_released = df[margin_release_mask]["Credit"].sum()

    # ── Charges ───────────────────────────────────────────────────────────────
    dp_txn    = df[part.str.contains("DP Charges",        case=False, na=False)]["Debit"].sum()
    dp_amc    = df[part.str.contains("AMC for Demat",     case=False, na=False)]["Debit"].sum()
    delayed   = df[part.str.contains("Delayed payment",   case=False, na=False)]["Debit"].sum()
    gateway   = df[part.str.contains(
        r"Being payment gateway|gateway charges", case=False, na=False
    )]["Debit"].sum()
    pledge    = df[part.str.contains(r"pledge charges",   case=False, na=False)]["Debit"].sum()
    call_trd  = df[part.str.contains(r"Call and Trade|OFS order|Buyback Order",
                                     case=False, na=False)]["Debit"].sum()
    total_chg = dp_txn + dp_amc + delayed + gateway + pledge + call_trd

    closing_bal = df["Balance"].iloc[-1] if not df.empty else 0.0

    # ── Monthly summary ───────────────────────────────────────────────────────
    monthly = df.groupby("Month").agg(
        total_credit=("Credit", "sum"),
        total_debit=("Debit", "sum"),
        txn_count=("Particulars", "count"),
    ).reset_index()
    top_credit_months = monthly.nlargest(3, "total_credit")[["Month", "total_credit"]].to_dict("records")

    # ── Build transactions list — now includes voucher_type, cost_center, bank_ref ──
    txns_df = df[["Date", "Particulars", "Debit", "Credit", "Balance",
                  "Voucher Type", "Cost Center"]].copy()
    txns_df["Date"] = txns_df["Date"].dt.strftime("%Y-%m-%d")
    txns_df = txns_df.rename(columns={
        "Voucher Type": "Voucher_Type",
        "Cost Center":  "Cost_Center",
    })

    # Extract bank_ref for bank inflow/outflow rows
    def _get_bank_ref(row):
        if row.get("Voucher_Type", "").lower() in ("bank receipts", "bank payments"):
            return _extract_bank_ref(str(row.get("Particulars", "")))
        return ""

    txns = txns_df.to_dict("records")
    for t in txns:
        t["bank_ref"] = _get_bank_ref(t)

    return {
        "broker":           "Zerodha",
        "date_range":       date_range,
        "opening_balance":  opening_bal,
        "closing_balance":  closing_bal,
        "total_debit":      df["Debit"].sum(),
        "total_credit":     df["Credit"].sum(),
        "funds_added":      funds_added,
        "funds_withdrawn":  funds_withdrawn,
        "net_invested":     funds_added - funds_withdrawn,
        "bank_sources":     {},
        "eq_debit":         eq_dr,
        "eq_credit":        eq_cr,
        "fno_debit":        fno_dr,
        "fno_credit":       fno_cr,
        "eq_net":           eq_cr - eq_dr,
        "fno_net":          fno_cr - fno_dr,
        "margin_blocked":   margin_blocked,
        "margin_released":  margin_released,
        "margin_net":       margin_released - margin_blocked,
        "dp_amc":           dp_amc,
        "dp_txn":           dp_txn,
        "margin_interest":  0.0,
        "mtf_interest":     0.0,
        "net_banking":      gateway,
        "delayed_payment":  delayed,
        "pledge_charges":   pledge,
        "call_trade":       call_trd,
        "brokerage_reversal": 0.0,
        "mtf_funding":      0.0,
        "mtf_repayment":    0.0,
        "total_charges":    total_chg,
        "monthly":          monthly.to_dict("records"),
        "top_credit_months": top_credit_months,
        "top_txn_months":   [],
        "transactions":     txns,
        "total_rows":       len(txns),
    }