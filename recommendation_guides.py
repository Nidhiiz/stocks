"""
recommendation_guides.py
========================
Centralized, interactive visual guides for each Recommendation Strategy tab.
Renders:
  1. Visual 5-Step Pipeline Flow (how symbols are filtered and paired)
  2. Confidence Factor Dynamics (what must increase/decrease to boost confidence)
"""

import streamlit as st

def render_pipeline_guide(strategy: str):
    """
    Renders a comprehensive, styled expander explaining the pipeline flow
    and the factors affecting confidence for the selected strategy.
    
    Strategies:
      - 'intraday': 5% Daily Intraday Dashboard
      - 'covered_call': Covered Call Opportunities
      - 'new_pe': New Position PE Opportunities
      - 'screener': Equity Market Screener
      - 'loss_recovery': Loss Recovery & Cost-Basis Repair
    """
    if strategy == "intraday":
        _render_intraday_guide()
    elif strategy == "covered_call":
        _render_covered_call_guide()
    elif strategy == "new_pe":
        _render_new_pe_guide()
    elif strategy == "screener":
        _render_screener_guide()
    elif strategy == "loss_recovery":
        _render_loss_recovery_guide()
    elif strategy == "ipo":
        _render_ipo_guide()
    elif strategy == "wishlist":
        _render_wishlist_guide()


def _render_intraday_guide():
    with st.expander("ℹ️ How are recommendations generated? (Pipeline Flow & Confidence Factors)"):
        st.markdown("""
        #### 🔄 5-Step Recommendation Pipeline
        ```text
        1️⃣ Screening Pool       ➔  2️⃣ Sanity Gate      ➔  3️⃣ Volatility Filter  ➔  4️⃣ Weighted Scoring  ➔  5️⃣ F&O Pairing
        (Holdings + Watchlist)     (Drop broken ISINs)     (Std Dev % ≥ 2.5%)       (Mom + Rng + Trd + Sea)    (Risk Profile σ-offset & Min Profit)
        ```
        1. **Screening Pool:** Gathers all symbols from your Holdings, Watchlist, open F&O underlyings, plus any custom tickers entered.
        2. **Sanity Gate:** Checks live price against the 1-month range. If price deviates wildly (>200%), the symbol is flagged as a broken ISIN mapping and excluded.
        3. **Volatility Filter:** Calculates 90-day daily standard deviation. The stock must have **Std Dev % ≥ 2.5%** or recent daily spikes ≥ 4.5% to prove it has the statistical muscle to move 5%.
        4. **Weighted Scoring Engine:** Calculates a composite score (-1.0 to +1.0) based on your custom weights for Momentum, Range, Trend, and Seasonality.
        5. **F&O Strike Pairing:** Pairs the setup with a **SELL PE** (if Bullish) or **SELL CE** (if Bearish) strike offset by your selected Risk Profile (Conservative 1σ, Moderate 0.5σ, Aggressive 0.25σ) and filters out setups yielding less than your Minimum Target Profit.

        ---

        #### 📊 What Factors Affect Confidence & How?
        *Confidence Score (0% – 100%) is `|Composite Score| × 100%`. Here is what must happen to maximize confidence:*

        | Factor | What it Measures | For BULLISH (SELL PE) Setup | For BEARISH (SELL CE) Setup |
        | :--- | :--- | :--- | :--- |
        | **RSI (14d)** | Momentum Exhaustion | 📉 **DECREASE below 30** (Oversold = max +1.0 score) | 📈 **INCREASE above 70** (Overbought = max -1.0 score) |
        | **Price vs 2σ Band** | Statistical Range Extremity | 📉 **DECREASE toward lower 2σ band** (Touches bottom band = max +1.0 score) | 📈 **INCREASE toward upper 2σ band** (Touches top band = max -1.0 score) |
        | **Consecutive Streak** | Mean-Reversion Exhaustion | 📈 **INCREASE consecutive DOWN days** (≥ 3 red days in a row increases bounce odds) | 📈 **INCREASE consecutive UP days** (≥ 3 green days in a row increases cooldown odds) |
        | **MACD Signal** | Trend Turn Confirmation | 📈 **Switch to Bullish / Bullish Crossover** (+0.2 bonus score) | 📉 **Switch to Bearish / Bearish Crossover** (-0.2 score boost) |
        | **Seasonality Rank** | Historical Track Record | 📈 **Must be in historically "Best" month** (+1.0 score) | 📉 **Must be in historically "Worst" month** (-1.0 score) |
        | **Std Dev %** | Daily Movement Muscle | 📈 **Must be ≥ 2.5%** (Stocks below this threshold are dropped automatically) | 📈 **Must be ≥ 2.5%** (Dropped if movement is too sluggish) |
        """)


def _render_covered_call_guide():
    with st.expander("ℹ️ How are recommendations generated? (Pipeline Flow & Confidence Factors)"):
        st.markdown("""
        #### 🔄 5-Step Covered Call Pipeline
        ```text
        1️⃣ Holdings Scan         ➔  2️⃣ Loss Protection Gate ➔  3️⃣ Resistance Proximity ➔  4️⃣ Multi-Factor Scoring ➔  5️⃣ Strike Selection
        (Qty ≥ 1 F&O Lot Size)       (Exclude loss < -5%)        (Near 52W/6M/3M Highs)     (Profit + High + IV + Sea)   (SELL CE via σ-offset)
        ```
        1. **Holdings Scan:** Scans your equity portfolio and long futures. Rejects any stock where held quantity is less than 1 F&O lot.
        2. **Loss Protection Gate:** Excludes stocks where holding loss is worse than **-5%**. Selling a call on a severely underwater stock risks locking in permanent losses if assigned. Underwater stocks are rerouted to **Loss Recovery**.
        3. **Resistance Proximity:** Compares current price to key multi-timeframe peaks (52W High, 6M High, 3M High, 1M High).
        4. **Multi-Factor Scoring (0 to 100 Points):** Evaluates profit buffer, proximity to peak resistance, Implied Volatility (IV), and seasonal tailwinds.
        5. **Contract Selection:** Recommends an Out-of-the-Money **SELL CE** strike using your selected Risk Profile (1σ, 0.5σ, 0.25σ) and ensures expected income meets your Minimum Target Profit.

        ---

        #### 📊 What Factors Affect Confidence & How?
        *A total score of **≥ 65 points** qualifies a holding as a prime **SELL_CE** recommendation:*

        | Factor | Weight | Direction Needed to INCREASE Score | Scoring Rule |
        | :--- | :--- | :--- | :--- |
        | **Holding Profit %** | **25%** | 📈 **INCREASE above +5%** | Profit ≥ +5% gets full 100 points. Profit 0%–5% gets proportional points. Losses get 0 points. |
        | **Near-High Proximity** | **20%** | 📉 **DECREASE gap to High (< 5%)** | Stock trading within 5% of 52W, 6M, 3M, or 1M high gets full 100 points (selling at resistance ceiling). |
        | **Implied Volatility (IV)** | **40%** | 📈 **INCREASE towards 45%+** | IV ≥ 45% gets full 100 points (fat premiums). IV between 20% and 45% scales linearly. IV < 20% gets 0 points. |
        | **Seasonality Rank** | **15%** | 📈 **Rank must be "Best"** | "Best" month gets 100 points. "Neutral" month gets 50 points. "Worst" month gets 0 points. |
        | **Hard Gate: Loss Cutoff** | **Gate** | 🛡️ **Must NOT be < -5% loss** | Stocks down >5% fail all gates immediately and are tagged `LOSS` (handled in Loss Recovery tab). |
        """)


def _render_new_pe_guide():
    with st.expander("ℹ️ How are recommendations generated? (Pipeline Flow & Confidence Factors)"):
        st.markdown("""
        #### 🔄 5-Step New Position PE Pipeline
        ```text
        1️⃣ F&O Universe Scan     ➔  2️⃣ Top Avoidance Gate   ➔  3️⃣ Deep Dip Detection  ➔  4️⃣ Premium Edge        ➔  5️⃣ Strike Selection
        (All liquid F&O stocks)     (Drop if near 52W High)     (RSI < 30 Oversold)         (High IV > 45% for credit)   (SELL PE via σ-offset)
        ```
        1. **F&O Universe Scan:** Scans the active NSE F&O universe for liquid derivative contracts.
        2. **Top Avoidance Gate:** Strictly filters out any stock trading within 5% of its 52-Week High. Never sell cash-secured puts into overextended market peaks.
        3. **Deep Dip Detection:** Identifies quality stocks experiencing healthy technical pullbacks (RSI below target, e.g. < 30).
        4. **Premium Edge:** Evaluates Implied Volatility (IV) to ensure option buyers are paying inflated premiums, granting you a fat margin of safety.
        5. **Strike Pairing:** Recommends an Out-of-the-Money **SELL PE** strike using your selected Risk Profile (1σ, 0.5σ, 0.25σ) and ensures expected income meets your Minimum Target Profit.

        ---

        #### 📊 What Factors Affect Confidence & How?
        *Ranked by total confidence score (up to 100 points) — top setups are shown at the top:*

        | Factor | Weight | Direction Needed to INCREASE Score | Scoring Rule |
        | :--- | :--- | :--- | :--- |
        | **RSI (14d)** | **45%** | 📉 **DECREASE below 30** | RSI falling below your oversold threshold awards full 45 points (buying the discount). |
        | **Implied Volatility (IV)** | **45%** | 📈 **INCREASE towards 45%+** | IV at 45%+ awards full 45 points. Linear scaling from 20% (0 pts) to 45% (45 pts). Fat IV gives wide margin of safety. |
        | **Seasonality Rank** | **10%** | 📈 **Rank must be "Best"** | If current month is historically a "Best" performance month, awards full 10 points. |
        | **Hard Gate: 52W High** | **Gate** | 🛡️ **Must be > 5% away from 52W High** | If stock is within 5% of its 52-week peak, it is strictly excluded from PE selling. |
        """)


def _render_screener_guide():
    with st.expander("ℹ️ How are recommendations generated? (Pipeline Flow & Confidence Factors)"):
        st.markdown("""
        #### 🔄 5-Step Market Screener Pipeline
        ```text
        1️⃣ Universe Pool         ➔  2️⃣ Multi-Indicator Engine ➔  3️⃣ Composite Scoring    ➔  4️⃣ Signal Generation   ➔  5️⃣ Targets & Stop-Loss
        (Holdings + Watchlist)       (RSI + MACD + Range % + S/R)   (-100 to +100 Score)        (STRONG BUY to SELL)        (Pivot Resistance & Support)
        ```
        1. **Universe Pool:** Scans all stocks across your Holdings, Wishlists, and previously traded transactions.
        2. **Multi-Indicator Engine:** Computes RSI (14-period), MACD signal & crossover, 52-week price position, and 90-day Pivot Support/Resistance levels.
        3. **Composite Scoring:** Combines indicators according to your custom weights into a single score ranging from **-100 (Strong Bearish)** to **+100 (Strong Bullish)**.
        4. **Signal Generation:** 
           * Score **> +75**: `STRONG BUY` | Score **> +50**: `BUY`
           * Score between **-50 and +50**: `NEUTRAL`
           * Score **< -50**: `SELL` | Score **< -75**: `STRONG SELL`
        5. **Execution Plan:** Provides exact entry level, target (R1 Resistance), and protective Stop-Loss (S1 Support).

        ---

        #### 📊 What Factors Affect Confidence & How?

        | Factor | Weight | To Boost BUY Confidence (+Score) | To Boost SELL Confidence (-Score) |
        | :--- | :--- | :--- | :--- |
        | **RSI (14d)** | **~33%** | 📉 **DECREASE below 35** (Oversold accumulation zone) | 📈 **INCREASE above 75** (Overbought distribution zone) |
        | **MACD Signal** | **~33%** | 📈 **Turn Bullish / Bullish Crossover** | 📉 **Turn Bearish / Bearish Crossover** |
        | **52-Week Range %** | **~34%** | 📉 **DECREASE toward 0%** (Stock trading close to 52-week low support) | 📈 **INCREASE toward 100%** (Stock trading close to 52-week high resistance) |
        """)


def _render_loss_recovery_guide():
    with st.expander("ℹ️ How are recommendations generated? (Pipeline Flow & Strategy Rules)"):
        st.markdown("""
        #### 🔄 5-Step Loss Recovery Pipeline
        ```text
        1️⃣ Loss Position Filter  ➔  2️⃣ Severity Audit        ➔  3️⃣ F&O Qualification   ➔  4️⃣ Strategy Engine     ➔  5️⃣ Contract Pairing
        (Open positions > ₹5k loss)  (Moderate vs Critical >25%)   (Check F&O lot & IV >40%)   (SELL PE / SELL CE / Exit)  (Breakeven-reduction strike)
        ```
        1. **Loss Position Filter:** Audits your open Equity holdings and F&O positions. Isolates trades with unrealized losses exceeding your threshold (default > ₹5,000).
        2. **Severity Audit:** Classifies loss severity:
           * **Moderate Loss (< 25%):** Recoverable via cost-basis reduction or premium harvesting.
           * **Critical Loss (> 25%):** High-risk capital bleed requiring strict damage control.
        3. **F&O Qualification:** Checks if the underlying stock has active F&O contracts and if Implied Volatility (IV) is high enough (≥ 40%) to make option selling profitable.
        4. **Strategy Assignment:**
           * 🟢 **SELL_PE (Cost-Basis Reduction):** For quality stocks with high IV trading near support. Selling OTM Puts collects upfront cash, lowering your effective break-even price.
           * 🟡 **SELL_CE (Covered Call Repair):** For stocks consolidating near resistance. Collects monthly call premium to chip away at existing equity loss.
           * 🔴 **SQUARE_OFF (Capital Preservation):** For catastrophic loss positions (> 25% down) with low liquidity, broken fundamentals, or no F&O options. Protects remaining capital.
        5. **Contract Pairing:** Recommends optimal repair strikes and calculates the exact premium collected to reduce your time-to-breakeven.

        ---

        #### 📊 Strategy Selection Rules & Factors

        | Condition | Recommended Strategy | Purpose & Expected Action |
        | :--- | :--- | :--- |
        | **Stock in F&O + IV ≥ 40% + Down on dip** | 🟢 **SELL_PE (Cost-Basis Repair)** | Collect rich put credit to reduce average purchase cost or acquire shares at a deep discount. |
        | **Holding ≥ 1 Lot + Price near resistance** | 🟡 **SELL_CE (Covered Repair)** | Sell call option above current price to harvest monthly theta decay against underwater holding. |
        | **Loss > 25% + Non-F&O or Dead Momentum** | 🔴 **SQUARE_OFF (Exit)** | Stop capital bleed immediately. Reallocate capital to high-conviction setups instead of waiting on dead money. |
        """)


def _render_ipo_guide():
    with st.expander("ℹ️ IPO Radar Guide — Metrics, Terminology & Investor Categories"):
        st.markdown(r"""
        #### 📌 1. KPI Cards & Issue Segments Guide
        
        | Metric / Badge | Meaning | Investor Action & Key Rules |
        | :--- | :--- | :--- |
        | **🟢 Open Issues** | IPOs currently live for public bidding on NSE/BSE. | You can submit applications via UPI/ASBA right now (10:00 AM – 5:00 PM on trading days). |
        | **⏳ Upcoming** | Companies with confirmed RHP / issue dates, but bidding has not opened yet. | Research financial statements, promoter background, and note opening date. |
        | **🏢 Mainboard** | Large, mature companies listing on primary NSE/BSE boards. | **Min Investment:** ~₹14,000–₹15,000 (1 lot). High liquidity, strict SEBI profitability & net worth norms. |
        | **🏭 SME Issues** | Small & Medium Enterprises listing on NSE Emerge / BSE SME platform. | **Min Investment:** Mandated at **₹1,00,000 to ₹1,50,000** per lot. Trades in lot sizes post-listing. High volatility, high risk/reward. |
        | **🔥 High Demand (≥3x)** | IPOs with **Total Subscribed ratio $\ge$ 3.0x**. | Means total shares bid is $\ge$ 300% of available shares. Indicates strong institutional backing, high Grey Market Premium (GMP), and high probability of listing gains. |
        | **Missing Price Band (`—`)** | Why do some show `—`? | **1. Fixed Price Issue:** Many SME IPOs offer shares at a single fixed price (e.g. ₹54/share) rather than a range.<br>**2. Pending Announcement:** Price band awaiting final book-runner confirmation. |

        ---

        #### 📋 2. Main Issue Table Columns

        * **Symbol:** Official stock exchange ticker code (e.g., `VARMORA`, `ADROITIND`).
        * **Company Name:** Registered legal corporate identity.
        * **Segment:** `Mainboard` (large cap, ~₹15k min) vs `SME` (small enterprise, ~₹1L–1.5L min).
        * **Exchange:** Primary exchange hosting the offering (`NSE` or `BSE`).
        * **Price Band:** Floor Price to Cap Price range. *Tip: Always bid at the "Cut-off Price" (cap price) to ensure your bid isn't rejected if the issue prices at the top!*
        * **Status & Timeline:** Urgency countdown showing remaining bidding days (e.g., *Last day to bid!*, *Closes in 1 day(s)*).
        * **Open / Close Date:** Exact calendar dates when the bidding window is open.
        * **Total Subscribed:** Ratio of Total Shares Bid divided by Total Shares Offered:
          * `< 1.0x`: Under-subscribed (subdued demand, higher risk of listing discount).
          * `1.0x – 3.0x`: Fair / healthy demand.
          * `> 3.0x`: **High Demand** (solid listing momentum).
          * `> 10.0x`: **Blockbuster Demand** (massive oversubscription).
        * **Shares Offered & Bid:** Total shares issued vs cumulative shares requested by all buyers.

        ---

        #### 👥 3. IPO Bidding Breakdown & Investor Categories (Who's Bidding?)

        *When inspecting the Category-wise Subscription Breakdown, here is what each investor class represents:*

        | Category Name | Who They Are | Quota Allocation | Significance for Investors |
        | :--- | :--- | :--- | :--- |
        | **Qualified Institutional Buyers (QIBs)** | Mutual Funds, FIIs, Banks, Insurance companies, Pension Funds. | **Up to 50%** (Mainboard) | **The Most Critical Anchor:** QIBs have teams of analysts and forensic accountants. High QIB bidding (>5x–10x), especially on Day 3, is the strongest vote of fundamental confidence. |
        | **Foreign Institutional Investors (FIIs)** | Global hedge funds, sovereign wealth funds, and overseas asset managers. | Part of QIB quota | Indicates international investor sentiment towards the company. |
        | **Domestic Financial Institutions (DFIs) / MFs** | Indian Mutual Funds (HDFC, SBI, ICICI) and Domestic Financial Institutions. | Part of QIB quota | Strong domestic institutional backing often supports post-listing price stability. |
        | **Non-Institutional Investors (NII) / HNIs** | High Net-worth Individuals, corporate bodies, and trusts bidding **> ₹2 Lakhs**. | **15%** | **Subdivided into:**<br>• **sNII (Small NII):** ₹2L to ₹10L bids.<br>• **bNII (Big NII):** > ₹10L bids.<br>NIIs frequently use IPO financing; high NII subscription (>20x) signals aggressive listing-gain optimism. |
        | **Retail Individual Investors (RII)** | General public retail investors bidding **up to ₹2 Lakhs**. | **35%** | Allotment is done via a fair computerized lottery if oversubscribed. Bidding at cut-off price is mandatory for retail allotment eligibility. |
        | **Employees / Shareholders** | Reserved quota for company employees or parent company shareholders. | Variable (~5%) | Often offered with a cash discount per share (e.g., ₹5 to ₹15 discount). |
        """)


def _render_wishlist_guide():
    with st.expander("ℹ️ How are recommendations generated? (Pipeline Flow & Decision Rules)"):
        st.markdown(r"""
        #### 🔄 5-Step Wishlist Aggregator Pipeline
        ```text
        1️⃣ Watchlist / Portfolio ➔ 2️⃣ 5-Pillar Scoring  ➔ 3️⃣ Composite Confidence ➔ 4️⃣ Cost-Basis Alignment ➔ 5️⃣ Actionable Matrix
        (Aggregates all tracked)    (Trend+Mom+Val+Sea+Risk)  (Weighted 0% to 100%)       (Compares LTP to Avg Cost) (BOOK PROFIT / SELL PE / BUY)
        ```
        1. **Watchlist & Portfolio Aggregation:** Collects all symbols from your custom Wishlists, synchronized portfolio holdings, and automated engine suggestions.
        2. **5-Pillar Scoring Engine:** Runs every symbol through 5 independent quantitative analytical dimensions (customizable via **⚙️ Wishlist Configuration**):
           * **Momentum (30% weight):** Evaluates RSI (14-period) and MACD momentum signals.
           * **Trend (20% weight):** Evaluates multi-day price direction and consecutive green/red day streaks.
           * **Valuation (20% weight):** Measures statistical standard deviation ($\sigma$) from the 90-day mean price.
           * **Seasonality (15% weight):** Cross-references 10-year historical month-by-month win-rates and average returns.
           * **Risk Buffer (15% weight):** Checks safety margin between current LTP and your protective stop-loss level.
        3. **Composite Confidence Score:** Combines the weighted scores into a **0% – 100% Confidence Rating** (`High` $\ge 60\%$, `Fair` $40\%-59\%$, `Low` $<40\%$).
        4. **Cost-Basis & Portfolio Alignment:** Connects the technical setup to your personal holdings: whether you own the stock, your average buy price, current P&L %, and F&O contract availability.
        5. **Actionable Decision Verdict:** Automatically determines the exact next step:
           * 📈 **BOOK PROFIT:** Holding profit exceeds your Lock-in Profit Target (e.g. $\ge 10\%$).
           * 📉 **SELL PE:** Stock is in loss/dip and has F&O contracts — sell OTM cash-secured Put to collect upfront credit and lower your break-even cost basis.
           * 💰 **BUY MORE:** Stock is deeply undervalued ($<-1.5\sigma$ dip) with strong turnaround odds.
           * 🚀 **HOLD / 👀 MONITOR:** Profitable holding with ongoing trend momentum.
           * ⏳ **WAIT / BUY TRIGGER:** Stock not yet held; awaiting technical entry confirmation.

        ---

        #### 📊 What Factors Affect Confidence & How?

        | Pillar / Factor | Default Weight | Direction Needed to INCREASE Score | Scoring Rule |
        | :--- | :--- | :--- | :--- |
        | **Momentum (RSI & MACD)** | **30%** | 📈 **Signal turns BUY / RSI < 70** | RSI < 70 with active Buy signal gets full 100 points. Overbought (RSI > 75) gets 0 points. |
        | **Trend & Streak** | **20%** | 📈 **Direction = UP + Streak $\ge$ 3 days** | 3+ consecutive green days confirms upward momentum (full 100 points). Downward trend gets 0 points. |
        | **Valuation (Deviation from Mean)** | **20%** | 📉 **Price drops to $<-0.5\sigma$ discount** | Trading below 90-day mean gets full 100 points (buying value). Overextended above $+1.5\sigma$ gets 0 points. |
        | **Seasonality Rank** | **15%** | 📈 **Current month must be "Best"** | Historically high win-rate month gets 100 points. Neutral month gets 50 points. "Worst" month gets 0 points. |
        | **Risk Buffer** | **15%** | 📈 **Safety gap to Stop-Loss > 5%** | Profit cushion $> 5\%$ above stop-loss gets full 100 points. Position near or touching SL gets 0 points. |
        """)


