from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas.variable_schemas import VariableCreate, VariableResponse
from app.services.variable_service import VariableService

router = APIRouter(tags=["Variables"])

# --- Variable Endpoints ---


from app.auth import get_current_user, assert_project_company_access
from app.models.user_models import UserDB


@router.get("/variables", response_model=List[VariableResponse])
def get_variables(
    project_id: int,
    flow_id: Optional[int] = None,
    environment_id: Optional[int] = None,
    suite_id: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user)
):
    assert_project_company_access(db, project_id, current_user)
    vars = VariableService.get_all(db, project_id, environment_id, suite_id)
    return vars


@router.post("/variables", response_model=VariableResponse)
def create_variable(
    var: VariableCreate,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user)
):
    from app.services.audit_service import AuditService
    assert_project_company_access(db, var.project_id, current_user)
    res = VariableService.create(db, var)
    AuditService.log_action(
        db=db,
        company_id=current_user.company_id,
        user=current_user,
        action="CREATE_VARIABLE",
        resource_type="variable",
        resource_id=str(res.id),
        resource_name=res.name,
        details={"environment_id": res.environment_id, "project_id": res.project_id}
    )
    return res


@router.post("/variables/bulk", response_model=List[VariableResponse])
def bulk_create_variables(
    vars: List[VariableCreate],
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user)
):
    from app.services.audit_service import AuditService
    for v in vars:
        assert_project_company_access(db, v.project_id, current_user)
    res = VariableService.bulk_create(db, vars)
    AuditService.log_action(
        db=db,
        company_id=current_user.company_id,
        user=current_user,
        action="BULK_CREATE_VARIABLES",
        resource_type="variable",
        resource_name=f"{len(res)} Variáveis",
        details={"count": len(res)}
    )
    return res


@router.put("/variables/{var_id}", response_model=VariableResponse)
def update_variable(
    var_id: int,
    var: VariableCreate,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user)
):
    from app.services.audit_service import AuditService
    try:
        existing_var = VariableService.get_by_id(db, var_id)
        if not existing_var:
            raise HTTPException(status_code=404, detail="Variable not found")
        assert_project_company_access(db, existing_var.project_id, current_user)
        assert_project_company_access(db, var.project_id, current_user)

        updated_var = VariableService.update(db, var_id, var)
        AuditService.log_action(
            db=db,
            company_id=current_user.company_id,
            user=current_user,
            action="UPDATE_VARIABLE",
            resource_type="variable",
            resource_id=str(updated_var.id),
            resource_name=updated_var.name,
            details={"environment_id": updated_var.environment_id}
        )
        return updated_var
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Internal Error: {str(e)}")


@router.delete("/variables/{var_id}")
def delete_variable(
    var_id: int,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user)
):
    from app.services.audit_service import AuditService
    existing_var = VariableService.get_by_id(db, var_id)
    if not existing_var:
        raise HTTPException(status_code=404, detail="Variable not found")
    assert_project_company_access(db, existing_var.project_id, current_user)
    VariableService.delete(db, var_id)

    AuditService.log_action(
        db=db,
        company_id=current_user.company_id,
        user=current_user,
        action="DELETE_VARIABLE",
        resource_type="variable",
        resource_id=str(var_id),
        resource_name=f"Variável #{var_id}"
    )

    return {"message": "Deleted successfully"}


@router.delete("/variables/by-name/{name}")
def delete_variable_by_name(
    name: str,
    project_id: int,
    environment_id: Optional[int] = None,
    suite_id: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    assert_project_company_access(db, project_id, current_user)
    success = VariableService.delete_by_name(db, name, project_id, environment_id, suite_id)
    if not success:
        return {"message": "Variable not found (idempotent)"}

    return {"message": "Deleted successfully"}
