import re
from sqlalchemy import text
from backend.utils.trade_reason import _smart_note, get_pre_holdings_for_date, get_fno_pnl_map_for_date, _build_canon_map
from collections import Counter

# ─── Account Bucket options (shown in UI editable dropdown) ─────────────────
ACCOUNT_BUCKETS = [
    "Bank Inflow",
    "Bank Outflow",
    "Equity Settlement",
    "F&O Settlement",
    "Margin Block",
    "Margin Release",
    "DP/Demat Charge",
    "MTF (Internal)",
    "Brokerage/Platform Charge",
    "Expense",
    "Interest Charge",
    "Other Charges",
    "Other",
]

_MARGIN_KEYWORDS = re.compile(
    r'margin.*(blocked|reversed|block|release)|'
    r'span margin|exposure margin|physical delivery margin|short delivery margin|'
    r'To FO Curr\.\s*Mrgn|By FO Curr\.\s*Mrgn',
    re.IGNORECASE
)


def _auto_bucket(
    particular: str,
    voucher_type: str = "",
    cost_center: str = "",
    broker: str = "",
) -> str:
    """
    Assign an Account Bucket to a ledger entry.
    Returns one of ACCOUNT_BUCKETS.
    """
    p  = particular.lower().strip()
    vt = voucher_type.lower().strip()
    cc = cost_center.lower().strip()

    # 1. Zerodha: Voucher Type is authoritative
    if vt == "bank receipts":
        return "Bank Inflow"
    if vt == "bank payments":
        return "Bank Outflow"

    # 2. 5paisa: Particular is exact category name
    if particular.strip() == "Funds Added":
        return "Bank Inflow"
    if particular.strip() == "Funds Withdrawn":
        return "Bank Outflow"
    if particular.strip() == "Bill - Cash":
        return "Equity Settlement"
    if particular.strip() == "Bill - FNO":
        return "F&O Settlement"
    if particular.strip() in ("MTF Funding", "MTF Funding Repayment"):
        return "MTF (Internal)"
    if particular.strip() in ("Net Banking Charges", "Being payment gateway charges debited", "Brokerage Reversal"):
        return "Brokerage/Platform Charge"

    # 3. Margin entries (all brokers)
    if _MARGIN_KEYWORDS.search(particular):
        if re.search(r'blocked|To FO Curr', particular, re.IGNORECASE):
            return "Margin Block"
        if re.search(r'reversed|By FO Curr', particular, re.IGNORECASE):
            return "Margin Release"

    # 4. F&O Settlement
    if re.search(r'fo bill for|net obligation for equity f.o|bill - fno', p):
        return "F&O Settlement"
    if vt == "book voucher" and "f&o" in cc:
        return "F&O Settlement"

    # 5. Equity Settlement
    if re.search(r'net settlement for equity|bill for nm|nsecas|bsecas|bill - cash', p):
        return "Equity Settlement"
    if vt == "book voucher":
        return "Equity Settlement"

    # 6. Bank flows (keyword fallback for IIFL)
    if re.search(r'funds added|net transfer|deposit|pay in|payin', p):
        return "Bank Inflow"
    if re.search(r'payout|withdrawal|funds withdrawn|transferred back', p):
        return "Bank Outflow"

    # 7. DP / Demat charges
    if re.search(r'dp charges|cdsl dp|dp bill|dp txn|dp amc|amc for demat|\bamc\b', p):
        return "DP/Demat Charge"

    # 8. Platform / brokerage charges
    if re.search(
        r'brokerage|call and trade|ofs order|buyback order|'
        r'pledge charges|net banking charges|gateway|collateral',
        p
    ):
        return "Brokerage/Platform Charge"

    # 9. Interest charges (interest, delayed payment charges, margin interest, mtf interest)
    if re.search(r'delayed payment|interest|margin interest|margin plus|mtf interest', p):
        return "Interest Charge"

    # 10. Expenses (operational/service debits, call centre charges, etc.)
    if re.search(r'call centre|call center|services charge|handling charge|expense', p):
        return "Expense"

    # 11. Other charges
    if re.search(r'clearing charges|exchange txn charges|penalty', p):
        return "Other Charges"

    return "Other"


def _auto_category(particular: str) -> str:
    p = particular.lower()
    if 'funds added' in p or 'payment gateway' in p or 'net transfer' in p: return 'Funds Added'
    if 'payout' in p or 'transferred back' in p or 'funds withdrawn' in p: return 'Funds Withdrawn'

    if 'margin' in p and 'blocked' in p: return 'Margin Block'
    if 'margin' in p and 'reversed' in p: return 'Margin Release'
    if 'curr. mrgn' in p:
        if 'by fo' in p: return 'Margin Release'
        if 'to fo' in p: return 'Margin Block'

    if 'fo bill for' in p or 'net obligation for equity f&o' in p: return 'F&O Settlement'
    if 'bill for nm' in p or 'bill - fno' in p: return 'F&O Settlement'
    if 'bill - cash' in p or 'bill for' in p or 'net settlement for equity' in p: return 'Equity Settlement'

    if 'dp charges' in p or 'dp txn' in p: return 'DP Charges'
    if 'amc for demat' in p or 'dp amc' in p or 'cdsl' in p: return 'AMC Charge'
    if 'delayed payment' in p or 'interest' in p: return 'Interest Charge'
    if 'call centre' in p or 'call center' in p or 'services charge' in p or 'expense' in p: return 'Expense'
    if 'brokerage' in p: return 'Brokerage'
    if 'net banking charges' in p or 'gateway charges' in p: return 'Brokerage'
    if 'clearing charges' in p or 'exchange txn charges' in p: return 'Charges'
    if 'mtf funding' in p: return 'MTF'
    return 'Other'

def get_fallback_reason(category: str) -> str:
    if category == 'Funds Added': return 'Deposit'
    if category == 'Funds Withdrawn': return 'Withdrawal'
    if category == 'Margin Block': return 'Margin Requirement'
    if category == 'Margin Release': return 'Margin Released'
    if category == 'AMC Charge': return 'Demat AMC'
    if category == 'DP Charges': return 'DP Charges'
    if category in ('Delayed Payment Charge', 'Interest Charge', 'Interest'): return 'Interest Charge'
    if category == 'Expense': return 'Expense'
    if category == 'Brokerage': return 'Brokerage'
    if category == 'Charges': return 'Other Charges'
    return 'Unclassified'

def _extract_settlement_number(particular: str) -> str:
    m = re.search(r"settlement number:\s*(\w+)", particular, re.IGNORECASE)
    if m:
        return m.group(1)
    return ""

def _auto_reason(row: dict, user_id: int, db) -> str:
    particular = row.get('particular') or row.get('Particulars') or ""
    date_str = row.get('date') or row.get('Date') or ""
    category = row.get('category') or _auto_category(particular)
    
    if category not in ('Equity Settlement', 'F&O Settlement'):
        return get_fallback_reason(category)
        
    # We attempt to find trades on this date to give a smart reason
    if not date_str:
        return get_fallback_reason(category)
        
    if category == 'Equity Settlement':
        ledger_credit = float(row.get('credit') or 0)
        ledger_debit = float(row.get('debit') or 0)
        ledger_net = ledger_credit - ledger_debit
        
        # Fetch equity transactions around this date
        rows_db = db.execute(
            text("""
                SELECT symbol, trade_type, quantity, price, trade_date
                FROM transactions
                WHERE user_id = :uid
                  AND segment = 'EQ'
                  AND trade_date <= :dt
                  AND trade_date >= DATE_SUB(:dt, INTERVAL 4 DAY)
            """),
            {"uid": user_id, "dt": date_str}
        ).fetchall()
        
        if not rows_db:
            return 'Equity Settlement (No trades matched)'
            
        # Group by trade_date
        from collections import defaultdict
        daily_trades = defaultdict(list)
        for r in rows_db:
            daily_trades[str(r.trade_date)].append(r)
            
        matched_trades = []
        # Find the day that matches the ledger net amount
        for t_date, trades in daily_trades.items():
            net_tx = sum(
                (float(t.quantity) * float(t.price)) if t.trade_type == 'SELL' 
                else -(float(t.quantity) * float(t.price))
                for t in trades
            )
            if abs(net_tx - ledger_net) <= 50:
                matched_trades = trades
                break
                
        # Fallback to all trades if exact day match fails
        if not matched_trades:
            matched_trades = rows_db
            
        canon_map = _build_canon_map(db)
        pre_holdings = get_pre_holdings_for_date(user_id, date_str, db)
        fno_pnl_map = get_fno_pnl_map_for_date(user_id, date_str, db)
        
        reasons_counter = Counter()
        
        for r in matched_trades:
            can = canon_map.get(r.symbol.strip().upper(), r.symbol.strip().upper())
            if r.trade_type == 'BUY':
                note = _smart_note(can, float(r.quantity), [str(r.trade_date)], pre_holdings, fno_pnl_map, db)
                # Clean up the emoji prefix for the aggregate string
                clean_note = re.sub(r'^[🔴🔵⚪]\s*', '', note).split('—')[0].strip()
                reasons_counter[clean_note] += 1
            elif r.trade_type == 'SELL':
                reasons_counter['Profit Booking / Tax Harvesting'] += 1
                
        if not reasons_counter:
            return 'Equity Settlement (Trades found but unclassified)'
            
        # Format the aggregate string: "2 New buys, 1 Lot completion, 1 Profit Booking / Tax Harvesting"
        parts = []
        for reason, count in reasons_counter.items():
            parts.append(f"{count} {reason}")
            
        return ", ".join(parts)

    if category == 'F&O Settlement':
        # Fetch F&O PNL or trades
        rows = db.execute(
            text("""
                SELECT SUM(gross_pnl) as daily_pnl
                FROM fno_pnl
                WHERE user_id = :uid
                  AND sell_date = :dt
            """),
            {"uid": user_id, "dt": date_str}
        ).fetchone()
        
        daily_pnl = float(rows.daily_pnl or 0) if rows.daily_pnl else 0
        if daily_pnl < -1000:
            return 'F&O Loss Coverage'
        elif daily_pnl > 0:
            return 'F&O Profit Realized'
        else:
            return 'F&O Settlement'
            
    return get_fallback_reason(category)
