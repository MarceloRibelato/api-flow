from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.auth import assert_project_company_access, get_current_user
from app.database import get_db
from app.models.user_models import UserDB
from app.schemas.environment_schemas import EnvironmentCreate, EnvironmentResponse, EnvironmentUpdate
from app.services.environment_service import EnvironmentService

router = APIRouter(tags=["Environments"])

# --- Environment Endpoints ---


@router.get("/environments", response_model=List[EnvironmentResponse])
def get_environments(
    project_id: Optional[int] = None,
    suite_id: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    if project_id is None:
        return []
    assert_project_company_access(db, project_id, current_user)
    return EnvironmentService.get_by_project(db, project_id, suite_id)


@router.post("/environments", response_model=EnvironmentResponse)
def create_environment(
    env: EnvironmentCreate,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    assert_project_company_access(db, env.project_id, current_user)
    if env.clone_from_id:
        source_env = EnvironmentService.get_by_id(db, env.clone_from_id)
        if not source_env:
            raise HTTPException(status_code=404, detail="Source environment not found")
        assert_project_company_access(db, source_env.project_id, current_user)
    return EnvironmentService.create(db, env)


@router.delete("/environments/{env_id}")
def delete_environment(
    env_id: int,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    existing_env = EnvironmentService.get_by_id(db, env_id)
    if not existing_env:
        raise HTTPException(status_code=404, detail="Environment not found")
    assert_project_company_access(db, existing_env.project_id, current_user)
    EnvironmentService.delete(db, env_id)
    return {"message": "Deleted successfully"}


@router.put("/environments/{env_id}", response_model=EnvironmentResponse)
def update_environment(
    env_id: int,
    env_update: EnvironmentUpdate,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    existing_env = EnvironmentService.get_by_id(db, env_id)
    if not existing_env:
        raise HTTPException(status_code=404, detail="Environment not found")
    assert_project_company_access(db, existing_env.project_id, current_user)
    return EnvironmentService.update(db, env_id, env_update.model_dump(exclude_unset=True))
