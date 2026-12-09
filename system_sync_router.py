"""
system_sync_router.py
=====================
FastAPI router for checking data source freshness and triggering on-demand updates.
"""

from fastapi import APIRouter, HTTPException, BackgroundTasks
import asyncio
from backend.services.system_sync_service import (
    get_all_sources_status,
    trigger_source_sync,
    CANONICAL_SOURCES,
)

router = APIRouter(prefix="/system", tags=["System Sync & Data Sources"])


@router.get("/sources-status")
def get_sources_status():
    """
    Returns today's sync status for all independent background data sources.
    Used by the frontend header warning banner and the Data Sources management page.
    """
    return get_all_sources_status()


@router.post("/sources/sync/{source_key}")
async def sync_single_source(source_key: str):
    """
    Trigger on-demand synchronization of an individual data source in the background.
    Returns immediately so the frontend does not block or blur.
    """
    from backend.services.system_sync_service import start_background_sync, CANONICAL_SOURCES
    valid_keys = [s["key"] for s in CANONICAL_SOURCES]
    if source_key not in valid_keys:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid source_key '{source_key}'. Valid options: {valid_keys}"
        )
    return start_background_sync(source_key)


@router.post("/sources/sync-all")
async def sync_all_sources():
    """
    Trigger morning sync for all sources in the background.
    Returns immediately so the frontend does not block or blur.
    """
    from backend.services.system_sync_service import start_background_sync
    return start_background_sync(None)

