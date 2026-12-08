"""
ledger_ui.py — Ledger Tab UI  v2
=================================
New in v2:
  • Step-before-upload broker selector: choose broker first → file uploader appears below
  • Reconciliation panel (_render_reconciliation_panel):
      - Bank Account Flow
      - Exchange Settlements (EQ + F&O)
      - Margin Block/Release (net-zero check)
      - Charges breakdown
      - Overall reconciliation formula with gap check
  • Entries table: new 'Account Bucket' editable selectbox column
  • Margin rows collapsed by default: summary row shown, expandable dropdown
  • Bank statement placeholder banner (future feature)
"""
import streamlit as st
import pandas as pd
from api_client import (
    get_ledger_periods, upload_ledger, update_ledger_reason,
    reprocess_ledger_reasons,
    get_ledger_reconciliation, update_ledger_bucket,
)

# Account bucket options — kept in sync with ledger_classification.ACCOUNT_BUCKETS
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



# ─── Formatting helpers ────────────────────────────────────────────────────────

def _fmt_bal(v) -> str:
    try:
        n = float(v)
    except Exception:
        return str(v)
    if n < 0:
        return f"₹{abs(n):,.2f} Dr"
    return f"₹{n:,.2f} Cr"


def _fmt_inr(v) -> str:
    try:
        n = float(v)
        return f"₹{n:,.2f}"
    except Exception:
        return "—"


def _color_balance(val):
    try:
        n = float(val)
        if n < 0:
            return "color:#f48fb1;font-weight:bold"
        if n > 0:
            return "color:#6fcf97"
    except Exception:
        pass
    return ""


def _color_pnl(val):
    try:
        n = float(val)
        if n > 0:
            return "color:#6fcf97"
        if n < 0:
            return "color:#f48fb1"
    except Exception:
        pass
    return ""


def _signed(v, prefix="") -> str:
    try:
        n = float(v)
        sign = "+" if n >= 0 else ""
        return f"{prefix}{sign}{n:,.2f}"
    except Exception:
        return "—"


# ─── Broker map + hints ────────────────────────────────────────────────────────

_BROKER_LEDGER_MAP = {
    '5paisa':   '5paisa',
    'iifl':     'IIFL',
    'zerodha':  'Zerodha',
    'multiple': None,
}

_ACCEPTED_EXTENSIONS = {
    '5paisa':  ['xls', 'xlsx'],
    'IIFL':    ['xls', 'xlsx'],
    'Zerodha': ['xls', 'xlsx'],
}

_DOWNLOAD_HINTS = {
    '5paisa':  "📌 Report → Ledger Report → Select FY date range → Download",
    'IIFL':    "📌 Backoffice → Account → Statement of Account (Equity/Currency Ledger)",
    'Zerodha': "📌 Console → Reports → Ledger → Select FY → Download",
}

_BROKER_EMOJI = {
    '5paisa':  "🟦",
    'IIFL':    "🟧",
    'Zerodha': "🟩",
}


# ─── Period summaries section ─────────────────────────────────────────────────

def _render_period_summaries(user_id: int):
    try:
        periods = get_ledger_periods(user_id)
    except Exception as e:
        st.warning(f"Could not load period summaries: {e}")
        return

    if not periods:
        st.info("No ledger files uploaded yet.")
        return

    total_inserted = sum(p.get('total_inserted', 0) for p in periods)
    total_files    = len(periods)
    unique_months  = set()
    for p in periods:
        if p.get('period_start') and p.get('period_end'):
            try:
                start = pd.to_datetime(p['period_start'])
                end   = pd.to_datetime(p['period_end'])
                for m in pd.date_range(start, end, freq='MS'):
                    unique_months.add(m.strftime('%Y-%m'))
            except Exception:
                pass

    c1, c2, c3 = st.columns(3)
    c1.metric("Uploaded Files", total_files)
    c2.metric("Total Rows in DB", total_inserted)
    c3.metric("Months Covered", len(unique_months))

    st.divider()

    rows = []
    for p in periods:
        ob = p.get('opening_balance', 0) or 0
        cb = p.get('closing_balance', 0) or 0
        is_dup = bool(p.get('all_duplicate', 0))
        rows.append({
            'Broker':          p.get('broker', '—'),
            'File':            p.get('source_file', '—'),
            'Period Start':    p.get('period_start', '—'),
            'Period End':      p.get('period_end', '—'),
            'Opening Balance': _fmt_bal(ob),
            'Closing Balance': _fmt_bal(cb),
            'Funds Added':     _fmt_inr(p.get('funds_added', 0) or 0),
            'Eq Net P&L':      _fmt_inr(p.get('eq_net', 0) or 0),
            'F&O Net P&L':     _fmt_inr(p.get('fno_net', 0) or 0),
            'Rows Inserted':   p.get('total_inserted', 0),
            'Rows Skipped':    p.get('total_skipped', 0),
            'Status':          '🔁 All Duplicate' if is_dup else '✅ New Rows',
            'Uploaded At':     str(p.get('uploaded_at', ''))[:16],
        })

    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

    dup_count = sum(1 for p in periods if p.get('all_duplicate'))
    if dup_count > 0:
        st.info(
            f"ℹ️ **{dup_count} file(s) marked '🔁 All Duplicate'** — every row already in DB. "
            "No data was duplicated. The period summary is recorded for reference."
        )


# ─── Reconciliation Panel ─────────────────────────────────────────────────────

def _render_reconciliation_panel(user_id: int, selected_broker: str = None, from_date: str = None, to_date: str = None):
    broker_label = selected_broker if (selected_broker and selected_broker != "All Brokers") else "All Brokers"
    st.subheader(f"🔢 Account Reconciliation — {broker_label}")
    if from_date and to_date:
        st.caption(f"Zero-sum validation for period: **{from_date}** to **{to_date}**")
    else:
        st.caption("Zero-sum validation across all uploaded ledger entries.")

    with st.expander("ℹ️ How to read this reconciliation panel"):
        st.markdown("""
        The goal of this panel is to act as a mathematical proof that **every single Rupee is accounted for** and no data is missing.
        
        * **Cr (Credit):** Positive balance (cash sitting in your account that belongs to you).
        * **Dr (Debit):** Negative balance (you owe money to the broker).
        
        **Sections:**
        * **Bank Account Flow:** Cash moving in and out of the broker platform (Deposits vs Withdrawals).
        * **Exchange Settlements:** Your actual trading activity. Did you make money (Gain) or lose money (Loss) across Equity and F&O?
        * **Margin Blocks:** Checks that the broker isn't holding onto your money permanently. "Total Blocked" should roughly equal "Total Released". If "Outstanding" is ₹0, it means all held funds were returned.
        * **Charges Paid:** Shows exactly how much the broker and depository took in fees.
        * **Overall Reconciliation:** The final mathematical proof. It takes your starting cash, adds deposits, adds trading gains, subtracts fees, and calculates what your final balance *should* be (**Expected Closing**). It compares this to what the broker says your balance actually is (**Actual Closing**). If the **Gap** is zero, your ledger is 100% perfectly categorized!
        """)

    cache_key = f"recon_{user_id}_{selected_broker}_{from_date}_{to_date}"
    if st.button("🔄 Refresh Reconciliation", key=f"recon_refresh_{user_id}"):
        st.session_state.pop(cache_key, None)

    if cache_key not in st.session_state:
        try:
            st.session_state[cache_key] = get_ledger_reconciliation(
                user_id, selected_broker, from_date=from_date, to_date=to_date
            )
        except Exception as e:
            st.warning(f"Could not compute reconciliation: {e}")
            return

    r = st.session_state.get(cache_key, {})
    if not r or r.get("status") == "empty":
        if from_date and to_date:
            st.info(f"No ledger entries found between {from_date} and {to_date}.")
        else:
            st.info("Upload a ledger file to see the reconciliation summary.")
        return

    # ── Bank Account Flow ─────────────────────────────────────────────────────
    with st.container(border=True):
        st.markdown("#### 🏦 Bank Account Flow")
        bc1, bc2, bc3 = st.columns(3)
        bc1.metric("Funds Added (Credits)", _fmt_inr(r.get("bank_inflow", 0)))
        bc2.metric("Payouts/Withdrawals (Debits)", _fmt_inr(r.get("bank_outflow", 0)))
        net = r.get("net_bank", 0)
        bc3.metric("Net Bank Flow", _fmt_inr(net), delta=f"{'↑' if net >= 0 else '↓'} net")

    # ── Exchange Settlements ──────────────────────────────────────────────────
    with st.container(border=True):
        st.markdown("#### 📈 Exchange Settlements")
        eq_net  = r.get("eq_net", 0)
        fno_net = r.get("fno_net", 0)

        ec1, ec2, ec3 = st.columns(3)
        ec1.metric("Equity Cr",  _fmt_inr(r.get("eq_credit", 0)))
        ec2.metric("Equity Dr",  _fmt_inr(r.get("eq_debit", 0)))
        ec3.metric("Equity Net",  _fmt_inr(eq_net),
                   delta=("🟢 Gain" if eq_net > 0 else "🔴 Loss") if eq_net != 0 else None)

        st.divider()

        fc1, fc2, fc3 = st.columns(3)
        fc1.metric("F&O Cr",  _fmt_inr(r.get("fno_credit", 0)))
        fc2.metric("F&O Dr",  _fmt_inr(r.get("fno_debit", 0)))
        fc3.metric("F&O Net", _fmt_inr(fno_net),
                   delta=("🟢 Gain" if fno_net > 0 else "🔴 Loss") if fno_net != 0 else None)

    # ── Margin (should net ≈ 0) ────────────────────────────────────────────────
    with st.container(border=True):
        st.markdown("#### ⚖️ Margin Blocks (Internal — should net ≈ ₹0)")
        mc1, mc2, mc3 = st.columns(3)
        blocked  = r.get("margin_blocked", 0)
        released = r.get("margin_released", 0)
        mrg_gap  = abs(released - blocked)
        mc1.metric("Total Blocked",  _fmt_inr(blocked))
        mc2.metric("Total Released", _fmt_inr(released))
        if mrg_gap < 1.0:
            mc3.metric("Outstanding", "₹0", delta="✅ Balanced")
        else:
            mc3.metric("Outstanding", _fmt_inr(mrg_gap), delta="⚠️ Open position or error")

    # ── Charges Paid ──────────────────────────────────────────────────────────
    with st.container(border=True):
        st.markdown("#### 💸 Charges Paid")
        cc1, cc2, cc3, cc4, cc5, cc6 = st.columns(6)
        cc1.metric("DP Charges",       _fmt_inr(r.get("dp_charges", 0)))
        cc2.metric("Brokerage/Fees",   _fmt_inr(r.get("brokerage_charges", 0)))
        cc3.metric("Expense",          _fmt_inr(r.get("expense", 0)))
        cc4.metric("Interest Charge",  _fmt_inr(r.get("interest_charges", 0)))
        cc5.metric("Other Charges",    _fmt_inr(r.get("other_charges", 0)))
        cc6.metric("Total Charges",    _fmt_inr(r.get("total_charges", 0)))

    # ── Overall Reconciliation ────────────────────────────────────────────────
    with st.container(border=True):
        st.markdown("#### 🔍 Overall Reconciliation")
        ob   = r.get("opening_balance", 0)
        cb   = r.get("closing_balance", 0)
        exp  = r.get("expected_closing", 0)
        gap  = r.get("reconciliation_gap", 0)
        is_ok = r.get("is_balanced", False)

        formula_md = f"""
| Component | Amount |
|---|---|
| **Opening Balance** | {_fmt_bal(ob)} |
| + Net Bank Inflow | {_fmt_inr(r.get('net_bank', 0))} |
| + Equity Settlement Net | {_fmt_inr(r.get('eq_net', 0))} |
| + F&O Settlement Net | {_fmt_inr(r.get('fno_net', 0))} |
| + Margin Net (≈0) | {_fmt_inr(r.get('margin_net', 0))} |
| − Total Charges | {_fmt_inr(r.get('total_charges', 0))} |
| **= Expected Closing** | **{_fmt_bal(exp)}** |
| **Actual Closing** | **{_fmt_bal(cb)}** |
| **Gap** | **{_fmt_inr(gap)}** {"✅" if is_ok else "⚠️ Unclassified entries may exist"} |
"""
        st.markdown(formula_md)

        if not is_ok:
            st.warning(
                f"⚠️ Gap of **{_fmt_inr(abs(gap))}** — some entries may be in the 'Other' bucket. "
                "Use the Account Bucket column in the entries table below to reclassify them."
            )
        else:
            st.success("✅ Ledger is fully reconciled — no unexplained gap.")

    # ── Bank Statement Placeholder ─────────────────────────────────────────────
    st.info(
        "🔜 **Coming Soon: Bank Statement Cross-Match** — Upload your bank statement CSV "
        "to validate each Funds Added / Payout entry against actual bank transactions. "
        "Mismatches will be flagged in red."
    )


# ─── Ledger entries table ─────────────────────────────────────────────────────

_MARGIN_BUCKETS = {"Margin Block", "Margin Release"}


def _render_entries(user_id: int, df: pd.DataFrame, sel_start=None, sel_end=None):
    if df is None or df.empty:
        if sel_start and sel_end:
            st.info(f"No ledger entries found between {sel_start} and {sel_end}.")
        else:
            st.info("No ledger entries found. Upload a ledger file above.")
        return

    # ── Search Filter ─────────────────────────────────────────────────────────
    search = st.text_input("🔍 Search particulars", key=f"ledger_search_{user_id}")
    if search.strip():
        df = df[df['particular'].str.contains(search.strip(), case=False, na=False)]

    # ── Margin collapse controls ───────────────────────────────────────────────
    col_ctrl1, col_ctrl2, col_ctrl3 = st.columns([2, 2, 3])

    hide_margin = col_ctrl1.checkbox(
        "🔽 Hide Margin entries (Block/Release)",
        value=True,
        key=f"ledger_hide_margin_{user_id}",
        help="Margin entries should net to zero — hide to reduce noise. "
             "Uncheck to see individual margin rows."
    )

    if hide_margin and 'account_bucket' in df.columns:
        margin_df   = df[df['account_bucket'].isin(_MARGIN_BUCKETS)]
        non_margin  = df[~df['account_bucket'].isin(_MARGIN_BUCKETS)]

        # Show a compact summary of the hidden margin rows
        if not margin_df.empty:
            margin_df['debit']  = pd.to_numeric(margin_df['debit'],  errors='coerce').fillna(0)
            margin_df['credit'] = pd.to_numeric(margin_df['credit'], errors='coerce').fillna(0)
            total_blocked  = margin_df[margin_df['account_bucket'] == 'Margin Block']['debit'].sum()
            total_released = margin_df[margin_df['account_bucket'] == 'Margin Release']['credit'].sum()
            mrg_gap = abs(total_blocked - total_released)

            with st.expander(
                f"⚖️ **{len(margin_df)} hidden margin entries** — "
                f"Blocked: {_fmt_inr(total_blocked)} | "
                f"Released: {_fmt_inr(total_released)} | "
                f"{'✅ Balanced' if mrg_gap < 1 else f'⚠️ Gap ₹{mrg_gap:,.2f}'}",
                expanded=False
            ):
                margin_disp = margin_df[['date', 'account_bucket', 'particular', 'debit', 'credit', 'balance']].copy()
                margin_disp.columns = ['Date', 'Bucket', 'Particulars', 'Debit (₹)', 'Credit (₹)', 'Balance']
                st.dataframe(margin_disp, use_container_width=True, hide_index=True)

        df = non_margin

    unclassified_only = col_ctrl2.checkbox("Show only Unclassified", value=False,
                                           key=f"ledger_unclassified_{user_id}")
    if unclassified_only:
        df = df[df['reason'].str.lower() == 'unclassified']
        st.caption(f"Filtered to **{len(df)}** unclassified entries")

    date_label = f" for **{sel_start}** → **{sel_end}**" if (sel_start and sel_end) else ""
    st.caption(f"Showing **{len(df)}** entries{date_label}")

    # ── Action row ────────────────────────────────────────────────────────────
    st.divider()
    if col_ctrl3.button("🤖 Refresh Auto-Reasons", key=f"ledger_reprocess_{user_id}"):
        res = reprocess_ledger_reasons(user_id)
        if res.get("status") in ("success", "processing"):
            st.toast("Reprocessing started in the background. Please refresh entries in a moment.", icon="⏳")
            st.session_state.pop(f'ledger_entries_{user_id}', None)
        else:
            st.error("Failed to start reprocessing.")

    st.caption("Edit the **Account Bucket** or **Reason** columns directly in the table below.")

    with st.expander("ℹ️ Help: What do the Account Buckets mean?"):
        st.markdown("""
        These buckets group similar transactions together so the reconciliation math works.
        
        * **Bank Inflow:** Money you transferred from your bank into your trading account.
        * **Bank Outflow:** Money you withdrew from your trading account back to your bank.
        * **Equity Settlement:** The net cash credited/debited from your stock market trades (Cash/Delivery/Intraday). 
        * **F&O Settlement:** The net profit, loss, or premium paid/received from Futures and Options.
        * **Margin Block:** A temporary hold the broker places on your cash for open F&O positions or pending orders.
        * **Margin Release:** The temporary hold being released back to your available balance.
        * **DP/Demat Charge:** Fees charged by CDSL/NSDL and the broker for holding or transferring shares.
        * **MTF (Internal):** Margin Trading Facility flows (if you borrowed money from the broker to buy stocks).
        * **Brokerage/Platform Charge:** Direct fees paid to the broker (Brokerage, Call & Trade, Gateway charges).
        * **Expense:** Operational or service expenses (Call Centre charges, handling charges, GST on services).
        * **Interest Charge:** Interest charged on delayed payments, negative balance interest, or margin interest.
        * **Other Charges:** Miscellaneous penalties, exchange transaction fees, or clearing charges.
        * **Other:** Unrecognized entries. *(Note: Entries left in "Other" will likely cause a gap in your reconciliation).*
        """)

    # ── Build display DataFrame ────────────────────────────────────────────────
    has_bucket = 'account_bucket' in df.columns

    cols_needed = ['id', 'date', 'account_bucket', 'category', 'particular',
                   'debit', 'credit', 'balance', 'broker', 'reason', 'reason_override']
    if not has_bucket:
        cols_needed = [c for c in cols_needed if c != 'account_bucket']

    disp = df[[c for c in cols_needed if c in df.columns]].copy()

    disp['debit']  = pd.to_numeric(disp['debit'],  errors='coerce').fillna(0)
    disp['credit'] = pd.to_numeric(disp['credit'], errors='coerce').fillna(0)
    disp['balance'] = pd.to_numeric(disp['balance'], errors='coerce').fillna(0)

    disp['Debit (₹)']   = disp['debit'].apply(lambda x: f"{x:,.4f}" if x else "—")
    disp['Credit (₹)']  = disp['credit'].apply(lambda x: f"{x:,.4f}" if x else "—")
    disp['Balance_fmt'] = disp['balance'].apply(_fmt_bal)

    REASONS_LIST = [
        "Deposit", "Withdrawal", "Tax Harvesting / Profit Booking", "Lot Completion",
        "F&O Loss Coverage", "New Positions / Buying", "Average Down", "Speculative",
        "Dividend Capture", "Margin Requirement", "Margin Released", "Demat AMC",
        "DP Charges", "Interest Charge", "Expense", "Brokerage", "Other Charges", "Unclassified",
        "Equity Settlement (No trades matched)", "F&O Profit Realized", "Mixed Trades (Buy & Sell)"
    ]

    def _format_reason(row):
        r = str(row.get('reason') or '')
        if not row.get('reason_override') and r:
            if not r.startswith("🤖"):
                return f"🤖 {r}"
        return r

    disp['Reason_fmt'] = disp.apply(_format_reason, axis=1)
    if has_bucket:
        disp['Bucket_edit'] = disp['account_bucket'].fillna('Other')

    edit_cols = ['id', 'date', 'category', 'particular', 'Debit (₹)', 'Credit (₹)',
                 'Balance_fmt', 'reason_override', 'Reason_fmt']
    if has_bucket:
        edit_cols.append('Bucket_edit')

    edit_df = disp[[c for c in edit_cols if c in disp.columns]].copy()
    edit_df = edit_df.rename(columns={'Reason_fmt': 'Reason', 'Bucket_edit': 'Account Bucket'})

    column_config = {
        "id":           st.column_config.NumberColumn("ID", disabled=True),
        "date":         st.column_config.TextColumn("Date", disabled=True),
        "category":     st.column_config.TextColumn("Category", disabled=True),
        "particular":   st.column_config.TextColumn("Particulars", disabled=True),
        "Debit (₹)":    st.column_config.TextColumn("Debit", disabled=True),
        "Credit (₹)":   st.column_config.TextColumn("Credit", disabled=True),
        "Balance_fmt":  st.column_config.TextColumn("Balance", disabled=True),
        "reason_override": None,  # hidden
        "Reason": st.column_config.SelectboxColumn(
            "Reason (Edit)",
            help="Select to override the auto-assigned reason.",
            width="medium",
            options=REASONS_LIST + [r for r in edit_df['Reason'].unique()
                                    if r and r not in REASONS_LIST],
        ),
    }
    if has_bucket:
        column_config["Account Bucket"] = st.column_config.SelectboxColumn(
            "Account Bucket (Edit)",
            help="Classify this entry into an account bucket. Auto-assigned, user can override.",
            width="medium",
            options=ACCOUNT_BUCKETS,
        )

    disabled_cols = ["id", "date", "category", "particular", "Debit (₹)", "Credit (₹)",
                     "Balance_fmt", "reason_override"]

    edited_df = st.data_editor(
        edit_df,
        column_config=column_config,
        disabled=disabled_cols,
        hide_index=True,
        use_container_width=True,
        key=f"ledger_editor_{user_id}",
    )

    # ── Detect and persist edits ───────────────────────────────────────────────
    changes_made = False
    for i, row in edit_df.iterrows():
        entry_id = int(row['id'])

        # Reason change
        old_reason = str(row.get('Reason') or '').replace("🤖 ", "")
        new_reason = str(edited_df.at[i, 'Reason'] or '').replace("🤖 ", "")
        if old_reason != new_reason:
            update_ledger_reason(entry_id, new_reason)
            changes_made = True

        # Bucket change
        if has_bucket and 'Account Bucket' in edit_df.columns:
            old_bucket = str(row.get('Account Bucket') or 'Other')
            new_bucket = str(edited_df.at[i, 'Account Bucket'] or 'Other')
            if old_bucket != new_bucket:
                update_ledger_bucket(entry_id, new_bucket)
                changes_made = True
                # Also invalidate reconciliation cache so it updates
                for k in list(st.session_state.keys()):
                    if k.startswith(f"recon_{user_id}"):
                        st.session_state.pop(k, None)

    if changes_made:
        st.session_state.pop(f'ledger_entries_{user_id}', None)
        for k in list(st.session_state.keys()):
            if k.startswith(f"recon_{user_id}"):
                st.session_state.pop(k, None)
        st.rerun()

    # ── Summary metrics ────────────────────────────────────────────────────────
    st.divider()
    raw_df = df.copy()
    raw_df['debit']  = pd.to_numeric(raw_df['debit'],  errors='coerce').fillna(0)
    raw_df['credit'] = pd.to_numeric(raw_df['credit'], errors='coerce').fillna(0)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Total Debit",  f"₹{raw_df['debit'].sum():,.2f}")
    c2.metric("Total Credit", f"₹{raw_df['credit'].sum():,.2f}")
    c3.metric("Net",          f"₹{(raw_df['credit'].sum() - raw_df['debit'].sum()):,.2f}")
    if 'balance' in df.columns and len(df):
        last_bal = float(df.iloc[-1].get('balance', 0) or 0)
        c4.metric("Last Balance", _fmt_bal(last_bal))


# ─── Main render function ─────────────────────────────────────────────────────

def render_ledger_tab(
    user_id: int,
    upload_ledger_fn,
    get_ledger_fn,
    user_broker: str = '',
):
    st.subheader("📒 Ledger")

    canonical_user_broker = _BROKER_LEDGER_MAP.get(user_broker.lower(), user_broker) if user_broker else ''

    # ── STEP 1: Broker selector ──────────────────────────────────────────────
    st.markdown("### Step 1 — Select Broker")

    # Pre-select user's registered broker if known
    broker_options = ['5paisa', 'IIFL', 'Zerodha', 'Auto-detect']
    default_idx = 3  # Auto-detect
    if canonical_user_broker and canonical_user_broker in broker_options:
        default_idx = broker_options.index(canonical_user_broker)

    selected_broker = st.radio(
        "Which broker's ledger are you uploading?",
        options=broker_options,
        index=default_idx,
        horizontal=True,
        key='ledger_broker_step1',
    )

    # Map Auto-detect → 'auto' for the API
    broker_api_val = 'auto' if selected_broker == 'Auto-detect' else selected_broker

    # Show hint for selected broker
    hint = _DOWNLOAD_HINTS.get(selected_broker, "")
    emoji = _BROKER_EMOJI.get(selected_broker, "📋")
    if hint:
        st.info(f"{emoji} **{selected_broker}** — {hint}")
    elif selected_broker == 'Auto-detect':
        st.info("🔍 Broker will be auto-detected from the uploaded filename.")

    # Broker mismatch warning
    if canonical_user_broker and canonical_user_broker != selected_broker and selected_broker != 'Auto-detect':
        st.warning(
            f"⚠️ User is registered as **{canonical_user_broker}** "
            f"but you selected **{selected_broker}**. Please verify."
        )

    st.divider()

    # ── STEP 2: File upload (appears after broker chosen) ────────────────────
    st.markdown("### Step 2 — Upload Ledger File")

    if upload_ledger_fn is not None:
        with st.expander("📤 Upload Ledger File", expanded=True):
            uploaded = st.file_uploader(
                f"Choose {selected_broker} ledger file (.xls / .xlsx)",
                type=['xls', 'xlsx'],
                key='ledger_uploader',
            )

            if st.button("▶ Upload & Process", type="primary",
                         disabled=(uploaded is None), key="ledger_upload_btn"):
                with st.spinner("Processing ledger file…"):
                    try:
                        result = upload_ledger_fn(uploaded, user_id, broker=broker_api_val)
                    except Exception as e:
                        st.error(f"Upload error: {e}")
                        result = None

                if result:
                    if result.get('broker_warning'):
                        st.warning(result['broker_warning'])

                    status = result.get('status', 'error')
                    msg    = result.get('message', '')

                    if status == 'success':
                        st.success(msg)
                        summary = result.get('summary', {})
                        if summary:
                            # Highlight card: period + balances
                            st.markdown("---")
                            hc1, hc2, hc3 = st.columns(3)
                            hc1.metric("📅 Period", summary.get('date_range', '—'))
                            hc2.metric("🏦 Opening Balance",
                                       _fmt_bal(summary.get('opening_balance', 0)))
                            hc3.metric("🏦 Closing Balance",
                                       _fmt_bal(summary.get('closing_balance', 0)))

                            hd1, hd2, hd3, hd4 = st.columns(4)
                            hd1.metric("💰 Funds Added",   _fmt_inr(summary.get('funds_added', 0)))
                            hd2.metric("📈 Eq Net P&L",    _fmt_inr(summary.get('eq_net', 0)))
                            hd3.metric("📊 F&O Net P&L",   _fmt_inr(summary.get('fno_net', 0)))
                            hd4.metric("💸 Total Charges", _fmt_inr(summary.get('total_charges', 0)))

                            if summary.get('margin_blocked', 0):
                                he1, he2 = st.columns(2)
                                he1.metric("⚖️ Margin Blocked",  _fmt_inr(summary.get('margin_blocked', 0)))
                                he2.metric("⚖️ Margin Released", _fmt_inr(summary.get('margin_released', 0)))

                        for k in [f'ledger_entries_{user_id}', f'ledger_periods_{user_id}']:
                            st.session_state.pop(k, None)
                        for k in list(st.session_state.keys()):
                            if k.startswith(f'recon_{user_id}') or k.startswith('ledger_date_'):
                                st.session_state.pop(k, None)
                        st.rerun()

                    elif status == 'info':
                        st.info(msg)
                        if result.get('all_duplicate'):
                            st.caption(
                                "The file's rows already existed in the database from a previous upload. "
                                "Your ledger data is complete — no action needed."
                            )
                        for k in [f'ledger_entries_{user_id}', f'ledger_periods_{user_id}']:
                            st.session_state.pop(k, None)

                    elif status == 'skipped':
                        st.warning(msg)

                    else:
                        st.error(msg)
    else:
        st.info("📖 Read-only view — upload disabled in group context.")

    st.divider()

    # ── How multi-upload works ─────────────────────────────────────────────────
    with st.expander("ℹ️ How multiple ledger uploads work", expanded=False):
        st.markdown("""
**You can safely upload ledgers multiple times without creating duplicate entries.**

| Upload sequence | What happens |
|---|---|
| April ledger | 100 rows inserted, period Apr recorded |
| May ledger | 95 new rows inserted, period May recorded |
| April+May combined file | 0 new rows (all already in DB), period Apr–May recorded as *All Duplicate* |
| July ledger | 110 rows inserted, period Jul recorded |

The **Uploaded Files** section shows one row per file uploaded.
Files marked **🔁 All Duplicate** are fully covered by prior uploads — no data is lost.
""")

    # ── Uploaded Files / Period Summaries ──────────────────────────────────────
    st.subheader("📁 Uploaded Files")
    if st.button("🔄 Refresh", key="ledger_periods_refresh"):
        st.session_state.pop(f'ledger_periods_{user_id}', None)
    _render_period_summaries(user_id)

    st.divider()

    # ── Broker Filter (placed prominently before reconciliation) ──────────────
    from api_client import get_user_brokers
    try:
        user_brokers = get_user_brokers(user_id)
    except Exception:
        user_brokers = []

    selected_broker = "All Brokers"
    if user_brokers:
        if len(user_brokers) == 1:
            selected_broker = user_brokers[0]
            st.info(f"📊 Viewing ledger for broker: **{selected_broker}**")
        else:
            broker_col1, broker_col2 = st.columns([2, 3])
            with broker_col1:
                selected_broker = st.selectbox(
                    "📊 View Reconciliation & Entries for Broker:",
                    options=["All Brokers"] + user_brokers,
                    index=1,  # default to first real broker, not "All Brokers"
                    help="Select a specific broker to isolate its reconciliation math. 'All Brokers' will mix multiple files and may show incorrect opening balance."
                )
            with broker_col2:
                if selected_broker == "All Brokers":
                    st.warning("⚠️ **All Brokers selected** — numbers below combine ALL uploaded files. Choose a specific broker for accurate reconciliation.")
                else:
                    st.success(f"✅ Showing **{selected_broker}** data only — Opening Balance and Gap are accurate.")
    else:
        st.info("No ledger data uploaded yet.")

    # ── Load entries for selected broker to determine available dates ─────────
    entries = []
    try:
        entries = get_ledger_fn(user_id, broker=selected_broker)
    except TypeError:
        try:
            entries = get_ledger_fn(user_id)
            if selected_broker and selected_broker != "All Brokers":
                entries = [e for e in entries if e.get("broker") == selected_broker]
        except Exception as e:
            st.error(f"Could not load ledger entries: {e}")
            entries = []
    except Exception as e:
        st.error(f"Could not load ledger entries: {e}")
        entries = []

    if not entries:
        st.info("No ledger entries found. Upload a ledger file above.")
        return

    df = pd.DataFrame(entries)
    all_dates = pd.to_datetime(df['date'], errors='coerce').dropna()
    if not all_dates.empty:
        min_dt = all_dates.min().date()
        max_dt = all_dates.max().date()
    else:
        import datetime
        min_dt = datetime.date.today().replace(day=1)
        max_dt = datetime.date.today()

    st.divider()

    # ── Date Range Selector (placed on top of Account Reconciliation) ─────────
    st.markdown("### 📅 Date Range Filter")
    d_col1, d_col2, d_col3 = st.columns([2, 2, 3])
    with d_col1:
        sel_start = st.date_input(
            "From",
            value=min_dt,
            key=f"ledger_date_from_{user_id}_{selected_broker}",
        )
    with d_col2:
        sel_end = st.date_input(
            "To",
            value=max_dt,
            key=f"ledger_date_to_{user_id}_{selected_broker}",
        )
    with d_col3:
        st.write("")
        st.caption(f"Filtering Account Reconciliation & Entries: **{sel_start}** → **{sel_end}**")

    if sel_start > sel_end:
        st.error("⚠️ 'From' date cannot be after 'To' date. Please select a valid date range.")
        return

    from_date_str = str(sel_start)
    to_date_str = str(sel_end)

    # Filter dataframe for the date range
    mask = (pd.to_datetime(df['date'], errors='coerce').dt.date >= sel_start) & \
           (pd.to_datetime(df['date'], errors='coerce').dt.date <= sel_end)
    filtered_df = df[mask].copy()

    st.divider()

    # ── Reconciliation Panel ────────────────────────────────────────────────────
    _render_reconciliation_panel(user_id, selected_broker, from_date=from_date_str, to_date=to_date_str)

    st.divider()

    # ── All Ledger Entries ─────────────────────────────────────────────────────
    st.subheader("📋 All Ledger Entries")
    if st.button("🔄 Refresh Entries", key="ledger_entries_refresh"):
        for k in list(st.session_state.keys()):
            if k.startswith(f"recon_{user_id}"):
                st.session_state.pop(k, None)
        st.rerun()

    _render_entries(user_id, filtered_df, sel_start=sel_start, sel_end=sel_end)


# ─── Group ledger tab ─────────────────────────────────────────────────────────
def render_group_ledger_tab(group_id: int, members: list, get_ledger_fn):
    st.subheader("📒 Group Ledger")
    if not members:
        st.info("No members in this group.")
        return
    member_names = [m['username'] for m in members]
    chosen_name = st.selectbox("Select member", member_names, key="grp_ledger_member")
    chosen = next(m for m in members if m['username'] == chosen_name)
    render_ledger_tab(
        user_id=chosen['id'],
        upload_ledger_fn=None,   # read-only in group context
        get_ledger_fn=get_ledger_fn,
        user_broker=chosen.get('broker', ''),
    )