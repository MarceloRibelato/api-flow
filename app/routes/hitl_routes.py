from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import List, Optional, Set
from datetime import datetime, timezone
import os
import redis
from app.auth import get_current_user
from app.database import get_db
from app.models.feature_models import FeatureModel
from app.models.hitl_models import HitlSessionDB
from app.models.product_models import ProductModel
from app.models.schedule_models import ScheduleModel
from app.models.user_models import UserDB

router = APIRouter(
    prefix="/hitl",
    tags=["HITL API"]
)


def _get_allowed_project_ids(db: Session, company_id: int) -> Set[int]:
    product_ids = {
        row[0] for row in db.query(ProductModel.id).filter(ProductModel.company_id == company_id).all()
    }
    feature_ids = {
        row[0]
        for row in db.query(FeatureModel.id)
        .join(ProductModel, FeatureModel.product_id == ProductModel.id)
        .filter(ProductModel.company_id == company_id)
        .all()
    }
    return product_ids | feature_ids


@router.get("/debug_logs")
def debug_logs(
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Acesso restrito a administradores.")
    try:
        from app.models.schedule_models import ScheduleLogModel
        logs = db.query(ScheduleLogModel).order_by(ScheduleLogModel.id.desc()).limit(5).all()
        return [{"id": l.id, "schedule_id": l.schedule_id, "status": l.status, "error": l.error, "log_messages": l.log_messages} for l in logs]
    except Exception as e:
        return {"error": str(e)}


class HitlResolveRequest(BaseModel):
    selected_index: Optional[int] = None
    custom_selector: Optional[str] = None


@router.get("/pending")
def get_pending_hitl_sessions(
    execution_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    query = db.query(HitlSessionDB).filter(HitlSessionDB.status == "pending")
    if execution_id:
        query = query.filter(HitlSessionDB.execution_id == execution_id)

    sessions = query.all()
    allowed_project_ids = (
        _get_allowed_project_ids(db, current_user.company_id)
        if current_user.company_id
        else None
    )

    valid_sessions = []
    now = datetime.now(timezone.utc)
    for s in sessions:
        if allowed_project_ids is not None and s.project_id is not None:
            if s.project_id not in allowed_project_ids:
                continue
        # Check if expired (older than 5 minutes)
        if s.created_at:
            created = s.created_at.replace(tzinfo=timezone.utc) if s.created_at.tzinfo is None else s.created_at
            if (now - created).total_seconds() > 300:
                s.status = "timeout"
                db.commit()
                continue
        valid_sessions.append(s)

    return [{
        "id": s.id,
        "execution_id": s.execution_id,
        "project_id": s.project_id,
        "node_id": s.node_id,
        "step_id": s.step_id,
        "original_selector": s.original_selector,
        "candidates": s.candidates,
        "created_at": s.created_at
    } for s in valid_sessions]


@router.post("/{session_id}/resolve")
def resolve_hitl_session(
    session_id: int,
    req: HitlResolveRequest,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    session = db.query(HitlSessionDB).filter(HitlSessionDB.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    if current_user.company_id and session.project_id is not None:
        allowed_project_ids = _get_allowed_project_ids(db, current_user.company_id)
        if session.project_id not in allowed_project_ids:
            raise HTTPException(status_code=403, detail="Acesso negado à sessão HITL de outra empresa.")

    if session.status != "pending":
        raise HTTPException(status_code=400, detail="Session already resolved")

    session.selected_index = req.selected_index
    session.custom_selector = req.custom_selector
    session.status = "resolved"
    session.resolved_at = datetime.utcnow()

    db.commit()

    try:
        redis_url = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
        r = redis.Redis.from_url(redis_url)
        r.publish(f"hitl_resolve_{session_id}", "resolved")
    except Exception as e:
        print(f"Failed to publish to redis: {e}")

    return {"message": "Session resolved successfully", "status": "resolved"}
