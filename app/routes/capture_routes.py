from fastapi import APIRouter, HTTPException, Body, Depends
from sqlalchemy.orm import Session
from typing import List, Dict, Any, Optional
from app.auth import get_current_user
from app.database import get_db
from app.models.feature_models import FeatureModel
from app.models.user_models import UserDB
from app.services.capture_service import CaptureService

router = APIRouter(prefix="/capture", tags=["Capture"])


@router.post("/ingest")
def ingest_capture(
    requests: List[Dict[str, Any]] = Body(...),
    project_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    """
    Ingest captured network requests from Chrome Extension
    """
    if project_id is not None:
        feature = db.query(FeatureModel).filter(FeatureModel.id == project_id).first()
        if not feature:
            raise HTTPException(status_code=404, detail="Feature não encontrada.")
        if (
            current_user.company_id
            and feature.product
            and feature.product.company_id
            and feature.product.company_id != current_user.company_id
        ):
            raise HTTPException(status_code=403, detail="Acesso negado a feature de outra empresa.")

    result = CaptureService.ingest_captured_requests(
        db,
        requests,
        project_id,
        company_id=current_user.company_id,
    )

    if "error" in result:
        raise HTTPException(status_code=500, detail=result["error"])

    return result


@router.get("/structure")
def get_structure(
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    """
    Returns Products and Features hierarchy for Extension UI
    """
    return CaptureService.get_hierarchy(db, company_id=current_user.company_id)
