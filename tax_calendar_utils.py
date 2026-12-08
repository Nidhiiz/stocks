"""
tax_calendar_utils.py
=====================
Indian Income Tax Advance Tax calendar calculations & UI components.
Under Sections 208, 211, and 234C of the Income Tax Act:
  • Q1 (by 15th June)      -> 15% cumulative
  • Q2 (by 15th September) -> 45% cumulative
  • Q3 (by 15th December)  -> 75% cumulative
  • Q4 (by 15th March)     -> 100% cumulative
"""

from datetime import date, datetime
import streamlit as st


def get_advance_tax_schedule(target_date: date | None = None) -> dict:
    """
    Computes advance tax schedule and next upcoming deadline for a given date.
    Returns:
      {
        "fy_label": "FY 2026-27",
        "next_q": "Q3",
        "next_pct": 75,
        "next_due_date": date(2026, 12, 15),
        "days_left": int,
        "urgency": "normal" | "warning" | "critical",
        "button_label": str,
        "installments": [
            {"quarter": "Q1", "pct": 15, "due_date": date, "status": "PASSED"|"TODAY"|"NEXT"|"UPCOMING"},
            ...
        ]
      }
    """
    if target_date is None:
        target_date = date.today()

    y = target_date.year
    m = target_date.month

    # Indian Financial Year starts 1st April
    if m >= 4:
        fy_start_year = y
    else:
        fy_start_year = y - 1

    fy_label = f"FY {fy_start_year}-{str(fy_start_year + 1)[-2:]}"

    # Statutory deadlines
    q1 = date(fy_start_year, 6, 15)
    q2 = date(fy_start_year, 9, 15)
    q3 = date(fy_start_year, 12, 15)
    q4 = date(fy_start_year + 1, 3, 15)

    all_q = [
        {"quarter": "Q1", "pct": 15, "due_date": q1},
        {"quarter": "Q2", "pct": 45, "due_date": q2},
        {"quarter": "Q3", "pct": 75, "due_date": q3},
        {"quarter": "Q4", "pct": 100, "due_date": q4},
    ]

    # Find next deadline
    next_item = None
    for item in all_q:
        if target_date <= item["due_date"]:
            next_item = item
            break

    # If all passed for current FY (between March 16 and March 31)
    if next_item is None:
        next_item = {
            "quarter": "Q1 (Next FY)",
            "pct": 15,
            "due_date": date(fy_start_year + 1, 6, 15),
        }

    days_left = (next_item["due_date"] - target_date).days

    # Determine status for each installment
    installments = []
    for item in all_q:
        d = item["due_date"]
        if target_date > d:
            status = "PASSED"
        elif target_date == d:
            status = "TODAY"
        elif item["quarter"] == next_item["quarter"]:
            status = "NEXT"
        else:
            status = "UPCOMING"
        installments.append({
            "quarter": item["quarter"],
            "pct": item["pct"],
            "due_date": d,
            "status": status,
        })

    # Urgency & Label
    if days_left == 0:
        urgency = "critical"
        button_label = f"🚨 Advance Tax Due TODAY: {next_item['quarter']} ({next_item['pct']}%)"
    elif days_left <= 7:
        urgency = "critical"
        button_label = f"⚠️ Advance Tax: {next_item['quarter']} ({next_item['pct']}%) in {days_left}d"
    elif days_left <= 15:
        urgency = "warning"
        button_label = f"🟡 Advance Tax: {next_item['quarter']} ({next_item['pct']}%) in {days_left}d"
    else:
        urgency = "normal"
        due_str = next_item["due_date"].strftime("%d-%b")
        button_label = f"📅 Tax Due: {next_item['quarter']} ({next_item['pct']}%) by {due_str} ({days_left}d left)"

    return {
        "fy_label": fy_label,
        "next_q": next_item["quarter"],
        "next_pct": next_item["pct"],
        "next_due_date": next_item["due_date"],
        "days_left": days_left,
        "urgency": urgency,
        "button_label": button_label,
        "installments": installments,
    }


def render_advance_tax_badge(popover_key: str = "adv_tax_popover"):
    """
    Renders an advance tax reminder popover badge in the UI header.
    """
    data = get_advance_tax_schedule()

    # Container popover
    with st.popover(data["button_label"], help="Click to view Indian Advance Tax schedule and deadlines"):
        st.markdown(f"#### 🏛️ Advance Tax Schedule — **{data['fy_label']}**")
        st.caption(
            "Under Sec 208/211 of Indian Income Tax Act, advance tax is payable in 4 installments "
            "if net estimated annual tax exceeds ₹10,000."
        )

        st.markdown("---")

        cols = st.columns([1.2, 1.2, 1.8, 1.8])
        cols[0].markdown("**Installment**")
        cols[1].markdown("**Share**")
        cols[2].markdown("**Due Date**")
        cols[3].markdown("**Status**")

        for inst in data["installments"]:
            c0, c1, c2, c3 = st.columns([1.2, 1.2, 1.8, 1.8])
            c0.write(f"**{inst['quarter']}**")
            c1.write(f"{inst['pct']}%")
            c2.write(inst["due_date"].strftime("%d %b %Y"))

            if inst["status"] == "PASSED":
                c3.markdown("🟢 *Passed*")
            elif inst["status"] == "TODAY":
                c3.markdown("🚨 **DUE TODAY**")
            elif inst["status"] == "NEXT":
                c3.markdown(f"🟡 **In {data['days_left']} days**")
            else:
                c3.markdown("⚪ *Upcoming*")

        st.markdown("---")
        st.info(
            "💡 **Tip:** Shortfall or delay in payment incurs interest **@ 1% per month** under Section 234C. "
            "Review your year-to-date realized gains in the **Realized P&L** or **Tax Harvest** tabs to estimate tax."
        )
