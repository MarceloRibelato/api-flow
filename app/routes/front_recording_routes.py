from fastapi import APIRouter, HTTPException, Query, Depends
from sqlalchemy.orm import Session
from typing import List, Optional
from app.database import get_db
from app.models.feature_models import FeatureModel
from app.models.front_recording_models import FrontRecordingDB
from app.schemas.front_recording_schemas import FrontRecordingInbound, FrontRecordingResponse
from app.services.front_recording_service import FrontRecordingService
from app.auth import get_current_user, get_current_user_optional
from app.models.user_models import UserDB

router = APIRouter(prefix="/front-recording", tags=["Front Recording"])


def _assert_feature_access(db: Session, feature_id: int, current_user: UserDB) -> FeatureModel:
    feature = db.query(FeatureModel).filter(FeatureModel.id == feature_id).first()
    if not feature:
        raise HTTPException(status_code=404, detail="Feature não encontrada.")
    if (
        current_user.company_id
        and feature.product
        and feature.product.company_id
        and feature.product.company_id != current_user.company_id
    ):
        raise HTTPException(status_code=403, detail="Acesso negado a feature de outra empresa.")
    return feature


@router.get("/test-auth")
async def test_auth_optional(current_user: Optional[UserDB] = Depends(get_current_user_optional)):
    return {
        "authenticated": current_user is not None,
        "user_id": current_user.id if current_user else None,
        "username": current_user.username if current_user else "anonymous"
    }


@router.post("/save")
def save_front_recording(
    payload: FrontRecordingInbound,
    project_id: int = Query(..., description="Feature ID"),
    name: str = Query("Gravação Front", description="Nome da etapa/venda"),
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    """
    Save front-end recordings (requests + interactions) to a separate structure
    """
    _assert_feature_access(db, project_id, current_user)
    user_id = current_user.id

    result = FrontRecordingService.save_recording(
        db=db,
        feature_id=project_id,
        name=name,
        requests=payload.requests,
        interactions=payload.interactions,
        user_id=user_id
    )

    if "error" in result:
        raise HTTPException(status_code=500, detail=result["error"])

    return result


@router.get("/list/{feature_id}", response_model=List[FrontRecordingResponse])
def list_front_recordings(
    feature_id: int,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    """
    List recordings for a specific feature
    """
    _assert_feature_access(db, feature_id, current_user)
    return FrontRecordingService.list_recordings(db, feature_id)


@router.get("/{recording_id}/script")
def get_front_recording_script(
    recording_id: int,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    """
    Generate and return a Playwright Python script for the recording
    """
    recording = db.query(FrontRecordingDB).filter(FrontRecordingDB.id == recording_id).first()
    if not recording:
        raise HTTPException(status_code=404, detail="Gravação não encontrada.")
    _assert_feature_access(db, recording.feature_id, current_user)
    script = FrontRecordingService.generate_playwright_script(db, recording_id)
    return {"script": script}
