from fastapi import APIRouter, File, UploadFile, Form, Depends
from sqlalchemy.orm import Session
from sqlalchemy import text
from backend.database import SessionLocal
from backend.services.fno_engine import process_fno_file
from backend.services.task_status import start_task, finish_task
from io import BytesIO
import asyncio
import logging

logger = logging.getLogger(__name__)

router = APIRouter(tags=["F&O Upload"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


from typing import List

@router.post("/upload/fno")
async def upload_fno(
    files: List[UploadFile] = File(...),
    user_id: int = Form(...),
    broker: str = Form(...),
    file_type: str = Form("FNO"),
    db: Session = Depends(get_db),
):
    if not start_task(
        user_id, "upload_fno", f"Processing {len(files)} F&O file(s)..."
    ):
        return {
            "status": "busy",
            "message": "An F&O upload is already processing for this user. Please wait.",
        }

    try:
        processed_count = 0
        for file in files:
            file_bytes = await file.read()
            buf = BytesIO(file_bytes)
            buf.name = file.filename

            result = await asyncio.to_thread(
                process_fno_file, buf, user_id, broker, file.filename
            )

            try:
                db.execute(
                    text(
                        "UPDATE processed_files SET file_content = :content WHERE user_id = :uid AND filename = :fn"
                    ),
                    {"content": file_bytes, "uid": user_id, "fn": file.filename},
                )
                db.commit()
            except Exception as e:
                logger.error(f"Could not save F&O file content: {e}", exc_info=True)
                
            processed_count += 1

        finish_task(user_id, "upload_fno")
        return {"status": "success", "message": f"{processed_count} F&O file(s) processed successfully."}

    except Exception as e:
        logger.error(f"[UploadFNO] failed for user {user_id}: {e}", exc_info=True)
        finish_task(user_id, "upload_fno", error=str(e))
        return {"status": "error", "message": f"F&O upload failed: {e}"}
