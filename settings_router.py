from fastapi import APIRouter
import json
from pydantic import BaseModel
from typing import Dict, Optional
from sqlalchemy import text
from backend.database import SessionLocal

router = APIRouter(tags=["Engine Factor Settings"])

class FactorSettings(BaseModel):
    weights: Dict
    lookbacks: Dict

@router.get("/settings/{engine}/{user_id}")
def get_engine_settings(engine: str, user_id: int):
    db = SessionLocal()
    try:
        row = db.execute(
            text("SELECT weights_json, lookbacks_json FROM user_factor_settings WHERE user_id = :uid AND engine = :engine"),
            {"uid": user_id, "engine": engine}
        ).fetchone()
        if row:
            return {
                "weights": json.loads(row.weights_json) if row.weights_json else {},
                "lookbacks": json.loads(row.lookbacks_json) if row.lookbacks_json else {}
            }
        return {"weights": {}, "lookbacks": {}}
    finally:
        db.close()

@router.post("/settings/{engine}/{user_id}")
def save_engine_settings(engine: str, user_id: int, settings: FactorSettings):
    db = SessionLocal()
    try:
        db.execute(
            text("""
                INSERT INTO user_factor_settings (user_id, engine, weights_json, lookbacks_json)
                VALUES (:uid, :engine, :wj, :lj)
                ON DUPLICATE KEY UPDATE weights_json=VALUES(weights_json), lookbacks_json=VALUES(lookbacks_json)
            """),
            {
                "uid": user_id,
                "engine": engine,
                "wj": json.dumps(settings.weights),
                "lj": json.dumps(settings.lookbacks)
            }
        )
        db.commit()
        return {"status": "success"}
    finally:
        db.close()
