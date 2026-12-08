from fastapi import FastAPI
from backend.database import engine, Base
from backend.routers import (
    users,
    upload,
    holdings,
    transactions,
    pnl,
    intraday,
    fno_upload,
    fno_positions,
    fno_pnl,
    stock_master,
    tax_harvest,
    ledger,
    corp_actions,
    manual,
    groups,
    group_stock_master,
    merged,
)
from backend.models import (
    User,
    Transaction,
    Holding,
    ProcessedFile,
    Pnl,
    Intraday,
    FnoTransaction,
    FnoOpenPosition,
    FnoPnl,
    StockMasterMapping,
    UnmatchedSymbol,
    LedgerEntry,
    CorporateAction,
    Group,
    GroupMember,
    Account,
    PasswordReset,
    SymbolNormalisation,
    ScripMasterCache,
    FnoDividendAdjustment,
    FnoSyntheticTransaction,
    HistoricalPrice,
    RecommendationTracking,
    UserTrackingSettings,
    BuybackPriceMaster,
    IpoMaster,
    DataSourceSyncStatus,
    UpcomingCorporateEvent,
)
from backend.routers import holdings_reconciliation_router, dividend_validation_router
from backend.routers import (
    prices,
    stats,
    fno_transactions,
    auth,
    recommendations_router,
    scrip_master_upload,
    wishlist_router as wishlist,
)
from backend.routers.impact_router import router as impact_router
from backend.routers import (fno_adjustments, fno_stale_positions, task_status_router, 
                             nse_equity_master
)
from backend.routers.ce_pe_router import router as ce_pe_router
from backend.routers.loss_recovery_router import router as loss_recovery_router
from backend.routers.intraday_5pct_router import router as intraday_5pct
from backend.routers.screener_router import router as screener_router
from backend.routers.settings_router import router as settings_router
from backend.routers.tracking_router import router as tracking_router
# Create all tables (including new ones)
from backend.logging_config import setup_logging

setup_logging()


app = FastAPI(title="Portfolio Tracker v2")


from backend.services.auto_tracker_service import start_background_tracker_loop, run_db_only_exit_sweep

@app.on_event("startup")
async def startup_event():
    # This runs ONLY ONCE when the app starts, not on every reload
    Base.metadata.create_all(bind=engine)
    from backend.database import run_all_migrations
    run_all_migrations()
    print("Database tables ensured.")

    # Run DB-only exit sweep immediately on startup to close any stale OPEN trades
    # (past-dated expiries, backtest entries, low-confidence rows) before serving requests.
    import asyncio
    try:
        result = await asyncio.to_thread(run_db_only_exit_sweep)
        print(f"[DB-Sweep] Startup sweep done: {result.get('expired', 0)} expired, {result.get('closed', 0)} closed.")
    except Exception as e:
        print(f"[DB-Sweep] Startup sweep error (non-fatal): {e}")

    asyncio.create_task(start_background_tracker_loop())
    print("[AutoTracker] Background scheduler loop launched.")



app.include_router(users.router, prefix="/api/v1")
app.include_router(upload.router, prefix="/api/v1")
app.include_router(holdings.router, prefix="/api/v1")
app.include_router(transactions.router, prefix="/api/v1")
app.include_router(ce_pe_router, prefix="/api/v1")
app.include_router(loss_recovery_router, prefix="/api/v1")
app.include_router(pnl.router, prefix="/api/v1")
app.include_router(intraday.router, prefix="/api/v1")
app.include_router(fno_upload.router, prefix="/api/v1")
app.include_router(fno_positions.router, prefix="/api/v1")
app.include_router(fno_pnl.router, prefix="/api/v1")
app.include_router(stock_master.router, prefix="/api/v1")
app.include_router(tax_harvest.router, prefix="/api/v1")
app.include_router(ledger.router, prefix="/api/v1")
app.include_router(corp_actions.router, prefix="/api/v1")
app.include_router(manual.router, prefix="/api/v1")
app.include_router(groups.router, prefix="/api/v1")
app.include_router(group_stock_master.router, prefix="/api/v1")
app.include_router(merged.router, prefix="/api/v1")
app.include_router(prices.router, prefix="/api/v1")
app.include_router(stats.router, prefix="/api/v1")
app.include_router(fno_transactions.router, prefix="/api/v1")
app.include_router(auth.router, prefix="/api/v1")
app.include_router(recommendations_router.router, prefix="/api/v1")
app.include_router(scrip_master_upload.router, prefix="/api/v1")  # ← NEW
app.include_router(wishlist.router, prefix="/api/v1")
app.include_router(impact_router, prefix="/api/v1")
app.include_router(fno_adjustments.router, prefix="/api/v1")
app.include_router(fno_stale_positions.router, prefix="/api/v1")
app.include_router(task_status_router.router, prefix="/api/v1")
app.include_router(holdings_reconciliation_router.router, prefix="/api/v1")
app.include_router(nse_equity_master.router, prefix="/api/v1")
app.include_router(intraday_5pct, prefix="/api/v1")
app.include_router(screener_router, prefix="/api/v1")
app.include_router(settings_router, prefix="/api/v1")
app.include_router(tracking_router, prefix="/api/v1")
app.include_router(dividend_validation_router.router)  # It already has /api/v1/dividend-validation in its prefix
from backend.routers import system_sync_router
app.include_router(system_sync_router.router, prefix="/api/v1")
from backend.routers import pl_reconciliation_router
app.include_router(pl_reconciliation_router.router, prefix="/api/v1")
from backend.routers import ipo_router
app.include_router(ipo_router.router, prefix="/api/v1")

@app.get("/")
def root():
    return {"status": "running"}

# Force reload v3
