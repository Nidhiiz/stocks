import streamlit as st
import pandas as pd
import importlib
import frontend.api_client as api_client
import tracking_ui
try:
    importlib.reload(api_client)
    importlib.reload(tracking_ui)
except Exception:
    pass
from intraday_5pct_ui import render_5pct_dashboard_tab
from ce_pe_ui import render_covered_call_tab, render_new_position_pe_tab
from wishlist_ui import render_wishlist_tab
from screener_ui import render_screener_tab
from loss_recovery_ui import render_loss_recovery_tab
from tracking_ui import render_tracking_tab
from ipo_ui import render_ipo_tab
import screener_ui
import wishlist_ui
import ipo_ui
import ce_pe_ui
try:
    importlib.reload(screener_ui)
    importlib.reload(wishlist_ui)
    importlib.reload(ipo_ui)
    importlib.reload(ce_pe_ui)
except Exception:
    pass

st.set_page_config(page_title="Recommendations Dashboard", page_icon="💡", layout="wide")

st.title("💡 Recommendations & Strategies")

# ── Last Background Scan Banner ──────────────────────────────────────────
try:
    scan_info = api_client.get_tracking_scan_status()
    last_ts = scan_info.get("scanned_at")
    if last_ts:
        st.caption(f"🤖 **Automated Engine Active:** Backend scans market hourly (9 AM – 3 PM IST). Last background scan completed: **{last_ts}** ({scan_info.get('added', 0)} new trade(s) tracked).")
    else:
        st.caption("🤖 **Automated Engine Active:** Backend scans market hourly (9 AM – 3 PM IST) on trading days.")
except Exception:
    pass

# NOTE: Do NOT handle _flash_track_msg here.

# It is consumed inside render_tracking_tab() and render_recommendation_tracker_panel()
# so they can display it in the correct tab context.

query_params = st.query_params
user_id_str = query_params.get("user_id", None)
if not user_id_str:
    st.error("No user selected. Please go back to the main app and select a user.")
    st.stop()

try:
    user_id = int(user_id_str)
except ValueError:
    st.error("Invalid user ID.")
    st.stop()

_user_check = api_client.check_user_exists(user_id)
if _user_check is not None and _user_check.get("exists") is False:
    st.error(f"User ID {user_id} does not exist or has been deleted. Please go back to the main app and select a valid user.")
    st.stop()



_tab_labels = [
    "🔥 Daily 5% Interest", 
    "🛡️ Covered Call", 
    "📈 New Position PE", 
    "🛒 Market Screener", 
    "🚀 IPO Radar",
    "💸 Loss Recovery", 
    "⭐ Wishlist",
    "📊 Tracking",
]

if st.session_state.pop("_goto_tracking_tab", False):
    st.session_state["rec_selected_tab"] = "📊 Tracking"

if "rec_selected_tab" not in st.session_state or st.session_state["rec_selected_tab"] not in _tab_labels:
    st.session_state["rec_selected_tab"] = _tab_labels[0]

_tracking_idx = _tab_labels.index(st.session_state["rec_selected_tab"]) if st.session_state.get("rec_selected_tab") in _tab_labels else 0
selected_tab = st.sidebar.radio("Select Strategy", _tab_labels, index=_tracking_idx, key="rec_selected_tab")

if selected_tab == "🔥 Daily 5% Interest":
    render_5pct_dashboard_tab(user_id=user_id)
elif selected_tab == "🛡️ Covered Call":
    render_covered_call_tab(user_id=user_id)
elif selected_tab == "📈 New Position PE":
    render_new_position_pe_tab(user_id=user_id)
elif selected_tab == "🛒 Market Screener":
    render_screener_tab(user_id=user_id)
elif selected_tab == "🚀 IPO Radar":
    render_ipo_tab(user_id=user_id)
elif selected_tab == "💸 Loss Recovery":
    render_loss_recovery_tab(user_id=user_id)
elif selected_tab == "⭐ Wishlist":
    render_wishlist_tab(user_id=user_id)
elif selected_tab == "📊 Tracking":
    render_tracking_tab(user_id=user_id)


# Force Streamlit reload 8

