"""
ipo_ui.py
=========
Streamlit UI component for IPO Radar & Opportunity Tracker.
Displays live current and upcoming IPOs directly from exchange feeds,
subscription status, category breakdowns (QIB, NII, Retail), and recent listings.
"""

from __future__ import annotations

import streamlit as st
import pandas as pd
from datetime import datetime
try:
    import api_client
except ImportError:
    import frontend.api_client as api_client

try:
    from backend.services.ipo_service import (
        fetch_current_and_upcoming_ipos,
        fetch_ipo_bid_details,
        search_ipos,
    )
except ImportError:
    try:
        from services.ipo_service import (
            fetch_current_and_upcoming_ipos,
            fetch_ipo_bid_details,
            search_ipos,
        )
    except Exception:
        fetch_current_and_upcoming_ipos = None
        fetch_ipo_bid_details = None
        search_ipos = None

import logging

logger = logging.getLogger(__name__)


def _fetch_ipos_safe(refresh: bool = False) -> list[dict]:
    """Fetch from API client, falling back to direct service if backend is restarting/offline."""
    ipos = api_client.get_current_ipos(refresh=refresh)
    if not ipos:
        try:
            from backend.services.ipo_service import fetch_current_and_upcoming_ipos
            ipos = fetch_current_and_upcoming_ipos(force_refresh=refresh)
        except Exception as e:
            logger.debug(f"Direct IPO fallback error: {e}")
    return ipos or []


def _fetch_detail_safe(symbol: str) -> dict:
    """Fetch IPO bid details from API client, falling back to direct service."""
    detail = api_client.get_ipo_detail(symbol)
    if not detail:
        try:
            from backend.services.ipo_service import fetch_ipo_bid_details
            detail = fetch_ipo_bid_details(symbol)
        except Exception as e:
            logger.debug(f"Direct detail fallback error: {e}")
    return detail or {}


def render_ipo_tab(user_id: int | None = None) -> None:
    """
    Main renderer for the IPO Radar tab in Recommendations & Strategies page.
    """
    st.subheader("🚀 IPO Radar — Current & Upcoming Issues")
    st.caption(
        "Live primary market issues open for bidding, upcoming offerings, and real-time subscription metrics direct from exchange feeds."
    )

    try:
        from frontend.recommendation_guides import render_pipeline_guide
        render_pipeline_guide("ipo")
    except Exception as e:
        logger.debug(f"Guide render error: {e}")

    # ── Action controls bar ──────────────────────────────────────────────────
    c_search, c_type, c_status, c_ref = st.columns([2.5, 1.4, 1.4, 1.2], vertical_alignment="bottom")

    with c_search:
        search_query = st.text_input("🔍 Search Company / Symbol", placeholder="e.g. MONEYVIEW, A-One...", key="ipo_search_q")

    with c_type:
        type_filter = st.selectbox("Segment", ["All", "Mainboard", "SME"], key="ipo_type_filter")

    with c_status:
        status_filter = st.selectbox("Status", ["All", "Open Now", "Upcoming"], key="ipo_status_filter")

    force_refresh = False
    with c_ref:
        if st.button("🔄 Refresh", use_container_width=True, help="Force refresh live IPO data from exchange"):
            force_refresh = True
            st.session_state.pop("cached_ipo_list", None)

    # ── Fetch Data ───────────────────────────────────────────────────────────
    if force_refresh or "cached_ipo_list" not in st.session_state:
        with st.spinner("Fetching latest IPO issue feeds from exchange..."):
            ipos = _fetch_ipos_safe(refresh=force_refresh)
            st.session_state["cached_ipo_list"] = ipos
    else:
        ipos = st.session_state.get("cached_ipo_list", [])

    if not ipos:
        st.info("ℹ️ No active or announced IPO issues found right now. Check back during market bidding hours or explore recent listings below.")
        _render_recent_listings_section()
        return

    # ── Apply Filters ────────────────────────────────────────────────────────
    filtered = []
    q_clean = search_query.strip().lower()

    for item in ipos:
        sym = item.get("symbol", "").lower()
        cname = item.get("company_name", "").lower()
        series = item.get("series", "")
        status_k = item.get("status_key", "")

        # Text search
        if q_clean and (q_clean not in sym and q_clean not in cname):
            continue

        # Type filter
        if type_filter != "All" and series != type_filter:
            continue

        # Status filter
        if status_filter == "Open Now" and status_k != "OPEN":
            continue
        if status_filter == "Upcoming" and status_k != "UPCOMING":
            continue

        filtered.append(item)

    # ── Metric KPI Cards ─────────────────────────────────────────────────────
    total_open = sum(1 for x in ipos if x.get("status_key") == "OPEN")
    total_upcoming = sum(1 for x in ipos if x.get("status_key") == "UPCOMING")
    total_mainboard = sum(1 for x in ipos if x.get("series") == "Mainboard")
    total_sme = sum(1 for x in ipos if x.get("series") == "SME")
    high_demand = sum(1 for x in ipos if float(x.get("subscription_times") or 0.0) >= 3.0)

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("🟢 Open Issues", total_open)
    m2.metric("⏳ Upcoming", total_upcoming)
    m3.metric("🏢 Mainboard", total_mainboard)
    m4.metric("🏭 SME Issues", total_sme)
    m5.metric("🔥 High Demand (≥3x)", high_demand)

    st.markdown("---")

    # ── Primary Table ────────────────────────────────────────────────────────
    if not filtered:
        st.warning("No IPOs match your selected filters.")
    else:
        table_rows = []
        for it in filtered:
            sub_times = float(it.get("subscription_times") or 0.0)
            sub_str = f"{sub_times:.2f}x" if sub_times > 0 else "—"

            sh_offered = it.get("shares_offered", 0)
            sh_bid = it.get("shares_bid", 0)

            def _fmt_shares(n):
                if not n:
                    return "—"
                if n >= 10000000:
                    return f"{n / 10000000:.2f} Cr"
                if n >= 100000:
                    return f"{n / 100000:.2f} Lakh"
                return f"{n:,}"

            table_rows.append({
                "Symbol": it.get("symbol", ""),
                "Company Name": it.get("company_name", ""),
                "Segment": it.get("series", "Mainboard"),
                "Exchange": it.get("exchange", "NSE"),
                "Price Band": it.get("price_range", "—"),
                "Timeline": it.get("days_info", ""),
                "Start Date": it.get("issue_start_date", ""),
                "End Date": it.get("issue_end_date", ""),
                "Subscription": sub_str,
                "Shares Offered": _fmt_shares(sh_offered),
                "Shares Bid": _fmt_shares(sh_bid),
            })

        df_display = pd.DataFrame(table_rows)

        st.dataframe(
            df_display,
            column_config={
                "Symbol": st.column_config.TextColumn("Symbol", help="Exchange trading symbol"),
                "Company Name": st.column_config.TextColumn("Company Name", width="large"),
                "Segment": st.column_config.TextColumn("Segment", width="small"),
                "Exchange": st.column_config.TextColumn("Exchange", width="small"),
                "Price Band": st.column_config.TextColumn("Price Band", width="medium"),
                "Timeline": st.column_config.TextColumn("Status & Timeline", width="medium"),
                "Start Date": st.column_config.TextColumn("Open Date", width="small"),
                "End Date": st.column_config.TextColumn("Close Date", width="small"),
                "Subscription": st.column_config.TextColumn("Total Subscribed", width="small"),
                "Shares Offered": st.column_config.TextColumn("Shares Offered", width="small"),
                "Shares Bid": st.column_config.TextColumn("Shares Bid", width="small"),
            },
            hide_index=True,
            use_container_width=True,
        )

    # ── IPO Deep-Dive Section ────────────────────────────────────────────────
    st.markdown("### 🔍 IPO Bidding Breakdown & Investor Demand")
    with st.expander("💡 Investor Category Guide — What do QIB, NII/HNI, and Retail mean?"):
        st.markdown("""
        * **Qualified Institutional Buyers (QIBs):** Institutional giants (Mutual Funds, Foreign Portfolio Investors, Banks, Insurance companies). They perform deep financial diligence. Heavy QIB bidding (>5x), especially on Day 3, is the gold standard of IPO strength.
        * **Foreign Institutional Investors (FIIs):** Global institutional funds investing in India (subset of QIB quota).
        * **Domestic Financial Institutions (DFIs) / MFs:** Indian Mutual Funds and domestic banks (subset of QIB quota).
        * **Non-Institutional Investors (NII / HNI):** High Net-worth Individuals and corporate bodies investing **over ₹2 Lakhs** (split into sNII: ₹2L–₹10L and bNII: >₹10L). High NII oversubscription signals aggressive listing-gain interest.
        * **Retail Individual Investors (RII):** Everyday individual retail public applying for **up to ₹2 Lakhs**. Allotment is decided by a SEBI computerized lottery when oversubscribed.
        * **Shares Offered:** The specific volume of shares reserved for that category.
        * **Shares Bid:** Cumulative number of shares demanded by that category.
        * **Subscription Times:** Category oversubscription multiple (`Shares Bid ÷ Shares Offered`).
        """)

    available_symbols = [x.get("symbol") for x in filtered if x.get("symbol")]
    if available_symbols:
        selected_sym = st.selectbox(
            "Select an IPO to inspect institutional (QIB), HNI (NII), and retail demand:",
            available_symbols,
            key="ipo_breakdown_select",
        )

        selected_item = next((x for x in ipos if x.get("symbol") == selected_sym), None)

        if selected_sym and selected_item:
            with st.container(border=True):
                c_info1, c_info2, c_info3, c_info4 = st.columns(4)
                c_info1.markdown(f"**Company:** {selected_item.get('company_name')}")
                c_info2.markdown(f"**Price Band:** `{selected_item.get('price_range')}`")
                c_info3.markdown(f"**Issue Window:** {selected_item.get('issue_start_date')} → {selected_item.get('issue_end_date')}")
                c_info4.markdown(f"**Total Subscribed:** `{selected_item.get('subscription_display', '—')}`")

                # Fetch detailed bidding
                with st.spinner(f"Loading category bidding details for {selected_sym}..."):
                    detail_resp = _fetch_detail_safe(selected_sym)

                bids = detail_resp.get("bidDetails", []) if isinstance(detail_resp, dict) else []

                if bids:
                    bid_rows = []
                    for b in bids:
                        cat = str(b.get("category") or "").strip()
                        offered_raw = b.get("noOfSharesOffered")
                        bid_raw = b.get("noOfsharesBid")
                        times_raw = b.get("noOfTime")

                        try:
                            times_f = f"{float(times_raw):.2f}x" if times_raw else "—"
                        except Exception:
                            times_f = "—"

                        try:
                            off_int = f"{int(float(offered_raw)):,}" if offered_raw else "—"
                        except Exception:
                            off_int = "—"

                        try:
                            bid_int = f"{int(float(bid_raw)):,}" if bid_raw else "—"
                        except Exception:
                            bid_int = "—"

                        bid_rows.append({
                            "Category": cat,
                            "Shares Offered": off_int,
                            "Shares Bid": bid_int,
                            "Subscription Times": times_f,
                        })

                    if bid_rows:
                        st.markdown("**Live Category-wise Subscription Breakdown:**")
                        st.dataframe(pd.DataFrame(bid_rows), hide_index=True, use_container_width=True)
                else:
                    st.caption("Detailed category subscription breakdown will become available as bidding progresses.")

    # ── Secondary Section: Recently Listed IPOs ──────────────────────────────
    st.markdown("---")
    _render_recent_listings_section()


def _render_recent_listings_section() -> None:
    """Renders recent IPO listings stored in ipo_master database for allotment checking."""
    with st.expander("📜 Recent IPO Listings & Historical Allotment Master (Last 50 Listings)", expanded=False):
        st.caption(
            "Use this reference table to check issue prices and listing dates for newly allotted stocks in your portfolio."
        )

        c_q, c_sync = st.columns([4, 1.2], vertical_alignment="bottom")
        with c_q:
            past_q = st.text_input("Filter historical listings by symbol or company", key="past_ipo_search_q")
        with c_sync:
            if st.button("🔄 Sync Master", use_container_width=True, help="Sync IPO master list from exchange archive"):
                try:
                    resp = api_client._post("/ipo/sync")
                    st.success(f"Synced {resp.get('total', 0)} IPO records!")
                except Exception as e:
                    st.error(f"Sync failed: {e}")

        past_ipos = api_client.get_past_ipos(query=past_q, limit=50)
        if not past_ipos:
            try:
                from backend.services.ipo_service import search_ipos
                past_ipos = search_ipos(query=past_q, limit=50)
            except Exception:
                pass

        if past_ipos:
            rows = []
            for p in past_ipos:
                rows.append({
                    "Symbol": p.get("symbol", ""),
                    "Company Name": p.get("company_name", ""),
                    "ISIN": p.get("isin", ""),
                    "Listing Date": p.get("listing_date", ""),
                    "Issue Price (₹)": f"₹{p.get('issue_price', 0):,.2f}",
                    "Lot Size": p.get("lot_size", 1),
                    "Type": p.get("issue_type", "IPO"),
                })
            st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
        else:
            st.info("No historical IPO records found matching query.")
