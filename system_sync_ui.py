"""
system_sync_ui.py
=================
UI components for Data Source status tracking and on-demand synchronization:
  - Header warning popover badge
  - Dedicated Data Sources & System Sync management page
"""

import streamlit as st
import requests
import time

API_BASE = "http://127.0.0.1:8001/api/v1"


def get_sources_status() -> dict:
    """Fetch status of all data sources from backend API."""
    try:
        resp = requests.get(f"{API_BASE}/system/sources-status", timeout=5)
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return {"status": "unavailable", "all_updated_today": True, "stale_count": 0, "sources": []}


def sync_single_source(source_key: str) -> dict:
    """Trigger sync for an individual data source."""
    try:
        resp = requests.post(f"{API_BASE}/system/sources/sync/{source_key}", timeout=120)
        if resp.status_code == 200:
            return resp.json()
        return {"status": "error", "message": f"HTTP {resp.status_code}: {resp.text}"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def sync_all_sources() -> dict:
    """Trigger full sync for all data sources."""
    try:
        resp = requests.post(f"{API_BASE}/system/sources/sync-all", timeout=300)
        if resp.status_code == 200:
            return resp.json()
        return {"status": "error", "message": f"HTTP {resp.status_code}: {resp.text}"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@st.fragment(run_every=3)
def render_header_sync_alert(popover_key: str = "hdr_sync_alert"):
    """
    Renders a compact warning/status badge in the top header:
      - If syncing in background: shows animated timer badge with live seconds & current task
      - If any data source is stale: shows warning badge with on-demand trigger & detailed diagnostic reason
    """
    now = time.time()
    last_checked = st.session_state.get("_sync_status_time", 0)
    data_cached = st.session_state.get("_sync_status_cache", {})
    # Cache status: 2s if syncing, 30s when idle
    cache_ttl = 2 if data_cached.get("is_syncing") else 30
    if (now - last_checked) > cache_ttl or "_sync_status_cache" not in st.session_state:
        st.session_state._sync_status_cache = get_sources_status()
        st.session_state._sync_status_time = now

    data = st.session_state.get("_sync_status_cache", {})
    is_syncing = data.get("is_syncing", False)
    current_step = data.get("current_sync_step") or "Running..."
    stale_count = data.get("stale_count", 0)
    sources = data.get("sources", [])

    if is_syncing:
        # Calculate elapsed seconds since background sync started
        start_ts = st.session_state.get("_sync_started_at_ts")
        if not start_ts:
            s_str = data.get("sync_started_at")
            if s_str:
                try:
                    from datetime import datetime
                    start_ts = datetime.strptime(str(s_str)[:19], "%Y-%m-%d %H:%M:%S").timestamp()
                except Exception:
                    start_ts = time.time()
            else:
                start_ts = time.time()
            st.session_state._sync_started_at_ts = start_ts

        elapsed = max(1, int(time.time() - start_ts))
        label = f"⏱️ Syncing ({elapsed}s)... [{current_step}]"

        with st.popover(label, help="Background synchronization is in progress. The site remains fully interactive."):
            st.markdown("#### ⏳ Background Sync in Progress")
            st.info(
                f"⏱️ **Running for:** `{elapsed}` seconds\n\n"
                f"🔄 **Current Step:** `{current_step}`\n\n"
                f"Synchronization is actively running in the background on the server. "
                f"You can continue using **Ledger**, **Positions**, **Transactions**, or any other tab freely without waiting."
            )
            st.caption("Started at: " + str(data.get("sync_started_at", "Just now")))
            c_btn1, c_btn2 = st.columns(2)
            with c_btn1:
                st.button("⏳ Sync In Progress", disabled=True, key=f"btn_sync_running_dis_{popover_key}")
            with c_btn2:
                if st.button("🔄 Refresh Live Status", key=f"btn_refresh_sync_status_{popover_key}"):
                    st.session_state.pop("_sync_status_cache", None)
                    st.rerun()

    elif stale_count > 0:
        # Clear any old timer state when idle
        st.session_state.pop("_sync_started_at_ts", None)
        label = f"⚠️ {stale_count} Source{'s' if stale_count > 1 else ''} Outdated"
        with st.popover(label, help="Click to view outdated data sources and sync manually"):
            st.markdown("#### ⚠️ Data Sources Notice")
            st.caption("The following background sources have not been updated today:")

            for src in sources:
                if not src.get("updated_today"):
                    st.markdown(f"• **{src['name']}**")
                    if src.get("error_message"):
                        st.caption(f"&nbsp;&nbsp;&nbsp;&nbsp;↳ ⚠️ *{src['error_message']}*")
                    elif src.get("last_attempt_at"):
                        st.caption(f"&nbsp;&nbsp;&nbsp;&nbsp;↳ Last attempted: `{src['last_attempt_at']}`")

            st.markdown("---")
            if st.button("🔄 Sync All Sources Now", type="primary", key=f"btn_popover_sync_{popover_key}"):
                st.session_state._sync_started_at_ts = time.time()
                res = sync_all_sources()
                st.session_state.pop("_sync_status_cache", None)
                st.toast("🚀 Background sync started! Timer running in header badge.", icon="⏱️")
                time.sleep(0.3)
                st.rerun()


CANONICAL_SOURCES_ORDER = [
    "5paisa Auth Token",
    "ScripMaster (5paisa)",
    "NSE Equity Master",
    "IPO Master Listings",
    "Corporate Actions",
    "Dividend Detection",
    "Historical Prices",
]


@st.fragment(run_every=2)
def render_sync_progress_banner():
    """
    Renders an animated, prominent progress bar and live timer banner directly
    at the top of the dashboard whenever background data sync is actively running.
    Auto-updates every 2 seconds and automatically disappears once sync completes.
    """
    data = get_sources_status()
    if not data.get("is_syncing"):
        return

    current_step = data.get("current_sync_step") or "Initializing..."
    start_ts = st.session_state.get("_sync_started_at_ts")
    if not start_ts:
        s_str = data.get("sync_started_at")
        if s_str:
            try:
                from datetime import datetime
                start_ts = datetime.strptime(str(s_str)[:19], "%Y-%m-%d %H:%M:%S").timestamp()
            except Exception:
                start_ts = time.time()
        else:
            start_ts = time.time()
        st.session_state._sync_started_at_ts = start_ts

    elapsed = max(1, int(time.time() - start_ts))

    # Calculate step index out of 7
    total_steps = len(CANONICAL_SOURCES_ORDER)
    step_idx = 1
    for idx, s_name in enumerate(CANONICAL_SOURCES_ORDER):
        if s_name.lower() in current_step.lower() or current_step.lower() in s_name.lower():
            step_idx = idx + 1
            break
    progress_val = min(1.0, max(0.1, step_idx / total_steps))

    with st.container(border=True):
        p_col1, p_col2 = st.columns([5, 1], vertical_alignment="center")
        with p_col1:
            st.markdown(
                f"🔄 **Background Data Sync in Progress:** Step `{step_idx}/{total_steps}` — **`{current_step}`**  \n"
                f"⏱️ **Running for:** `{elapsed}s` &nbsp;|&nbsp; 🚀 **Dashboard is fully usable** — feel free to browse Ledger, Positions, or P&L."
            )
            st.progress(progress_val)
        with p_col2:
            if st.button("🔄 Refresh", key="btn_sync_banner_refresh"):
                st.session_state.pop("_sync_status_cache", None)
                st.rerun()


def render_data_sources_page():
    """
    Dedicated management page for data sources & manual triggers.
    """
    st.header("⚙️ Data Sources & Background Sync Manager")
    st.caption(
        "Track the daily status of external data downloads (NSE, 5paisa, IPOs, corporate actions). "
        "Trigger immediate on-demand updates whenever an automated download failed."
    )

    data = get_sources_status()
    sources = data.get("sources", [])
    stale_count = data.get("stale_count", 0)
    today_str = data.get("today_date", "Today")
    is_syncing = data.get("is_syncing", False)
    current_step = data.get("current_sync_step") or "Running..."

    if is_syncing:
        start_ts = st.session_state.get("_sync_started_at_ts", time.time())
        elapsed = max(1, int(time.time() - start_ts))
        st.info(
            f"⏳ **Background Sync in Progress:** Running for **{elapsed}s** — currently executing `{current_step}`. "
            f"The dashboard is not frozen — you can navigate to other tabs anytime."
        )

    # Metrics
    c1, c2, c3 = st.columns(3)
    c1.metric("📅 Today's Date", today_str)
    c2.metric("🟢 Updated Today", len(sources) - stale_count)
    c3.metric("🔴 Needs Update", stale_count)

    st.markdown("---")

    col_btn, _ = st.columns([2, 4])
    btn_label = "⏳ Sync Running in Background..." if is_syncing else "🚀 Run Full Morning Sync (All Sources)"
    if col_btn.button(btn_label, type="primary", key="btn_run_full_sync", disabled=is_syncing):
        st.session_state._sync_started_at_ts = time.time()
        res = sync_all_sources()
        st.session_state.pop("_sync_status_cache", None)
        st.toast("🚀 Full background sync started! You can continue browsing freely.", icon="ℹ️")
        time.sleep(0.3)
        st.rerun()

    st.markdown("### Individual Data Sources")

    for idx, src in enumerate(sources):
        with st.container(border=True):
            cols = st.columns([3, 2, 2])
            with cols[0]:
                st.markdown(f"**{src['name']}**")
                st.caption(src.get("description", ""))

            with cols[1]:
                if src.get("updated_today"):
                    st.markdown("🟢 **Updated Today**")
                    if src.get("last_success_at"):
                        st.caption(f"Sync time: `{src['last_success_at']}`")
                else:
                    st.markdown("🔴 **Outdated / Stale**")
                    if src.get("last_success_at"):
                        st.caption(f"Last success: `{src['last_success_at']}`")
                    else:
                        st.caption("Never successfully synced")

                if src.get("error_message"):
                    st.error(f"Error: {src['error_message']}")

            with cols[2]:
                btn_key = f"sync_src_{src['key']}_{idx}"
                src_btn_label = "⏳ In Progress" if (is_syncing and current_step == src["name"]) else "🔄 Update Now"
                if st.button(src_btn_label, key=btn_key, disabled=is_syncing):
                    res = sync_single_source(src['key'])
                    st.session_state.pop("_sync_status_cache", None)
                    st.toast(f"🚀 Updating {src['name']} in background...", icon="ℹ️")
                    time.sleep(0.3)
                    st.rerun()
