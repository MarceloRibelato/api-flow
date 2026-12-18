from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, ConfigDict
from datetime import datetime

from app.database import get_db
from app.models.schedule_models import ScheduleModel
from app.services.scheduler_service import scheduler_service
from app.services.audit_service import AuditService
from app.auth import get_current_user
from app.models.user_models import UserDB

router = APIRouter(tags=["Schedules"])

# --- Pydantic Schemas ---
class ScheduleCreate(BaseModel):
    name: Optional[str] = None
    type: str # 'suite' or 'feature'
    flow_type: Optional[str] = 'api' # 'api', 'e2e', or 'performance'
    target_id: int
    environment_id: Optional[int] = None
    cron_expression: Optional[str] = None
    run_at: Optional[datetime] = None
    notification_urls: Optional[str] = None
    notifications_enabled: bool = True
    max_concurrency: Optional[int] = None
    
    # Performance testing parameters
    virtual_users: Optional[int] = None
    duration_seconds: Optional[int] = None
    ramp_up_seconds: Optional[int] = None
    dataset: Optional[List[Dict[str, Any]]] = None
    dast_enabled: Optional[bool] = False
    dast_mode: Optional[str] = 'passive'

class ScheduleOut(BaseModel):
    id: int
    name: Optional[str]
    type: str
    flow_type: Optional[str] = 'api'
    target_id: int
    environment_id: Optional[int]
    environment_name: Optional[str] = None
    cron_expression: Optional[str]
    run_at: Optional[datetime]
    notification_urls: Optional[str]
    notifications_enabled: bool
    max_concurrency: Optional[int] = None
    status: str
    last_run: Optional[datetime]
    last_run_status: Optional[str] = None
    next_run: Optional[datetime]
    created_at: datetime
    virtual_users: Optional[int] = None
    duration_seconds: Optional[int] = None
    ramp_up_seconds: Optional[int] = None
    dast_enabled: Optional[bool] = False
    dast_mode: Optional[str] = 'passive'
    dast_live_status: Optional[Dict[str, Any]] = None
    active_node_ids: Optional[List[str]] = None
    if_pause_state: Optional[Dict[str, Any]] = None
    
    model_config = ConfigDict(from_attributes=True)

# --- Routes ---

@router.post("/", response_model=ScheduleOut)
def create_schedule(schedule_in: ScheduleCreate, db: Session = Depends(get_db), current_user: UserDB = Depends(get_current_user)):
    # Basic validation
    if not schedule_in.cron_expression and not schedule_in.run_at:
        raise HTTPException(status_code=400, detail="Must provide cron_expression OR run_at")
        
    eff_flow_type = schedule_in.flow_type or 'api'
    eff_dast_enabled = bool(schedule_in.dast_enabled) and (eff_flow_type not in ('mobile', 'performance'))
    eff_dast_mode = 'active' if str(schedule_in.dast_mode or '').lower() == 'active' else 'passive'

    db_schedule = ScheduleModel(
        name=schedule_in.name,
        type=schedule_in.type,
        flow_type=eff_flow_type,
        target_id=schedule_in.target_id,
        environment_id=schedule_in.environment_id,
        cron_expression=schedule_in.cron_expression,
        run_at=schedule_in.run_at,
        notification_urls=schedule_in.notification_urls,
        notifications_enabled=schedule_in.notifications_enabled,
        max_concurrency=schedule_in.max_concurrency,
        status="active",
        user_id=current_user.id,
        company_id=current_user.company_id, # Assign Company
        virtual_users=schedule_in.virtual_users,
        duration_seconds=schedule_in.duration_seconds,
        ramp_up_seconds=schedule_in.ramp_up_seconds,
        dataset=schedule_in.dataset,
        dast_enabled=eff_dast_enabled,
        dast_mode=eff_dast_mode
    )
    db.add(db_schedule)
    db.commit()
    db.refresh(db_schedule)
    
    # Register in scheduler
    scheduler_service.add_job(db_schedule, db)

    sch_name = db_schedule.name or f"Agendamento #{db_schedule.id}"
    AuditService.log_action(
        db=db,
        company_id=current_user.company_id,
        user=current_user,
        action="CREATE_SCHEDULE",
        resource_type="schedule",
        resource_id=str(db_schedule.id),
        resource_name=sch_name,
        details={
            "schedule_id": db_schedule.id,
            "type": db_schedule.type,
            "flow_type": db_schedule.flow_type,
            "target_id": db_schedule.target_id,
            "project_id": db_schedule.target_id if db_schedule.type == 'feature' else None,
            "feature_id": db_schedule.target_id if db_schedule.type == 'feature' else None,
            "cron_expression": db_schedule.cron_expression,
            "dast_enabled": eff_dast_enabled,
            "dast_mode": eff_dast_mode
        }
    )
    
    return db_schedule

@router.get("/", response_model=List[ScheduleOut])
def list_schedules(type: Optional[str] = None, target_id: Optional[int] = None, db: Session = Depends(get_db), current_user: UserDB = Depends(get_current_user)):
    from sqlalchemy.orm import joinedload
    from app.models.environment_model import Environment
    
    query = db.query(ScheduleModel).options(joinedload(ScheduleModel.environment)).filter(ScheduleModel.company_id == current_user.company_id).filter(ScheduleModel.is_manual == False) # Filter by Company and hide manual executions
    if type:
        query = query.filter(ScheduleModel.type == type)
    if target_id:
        query = query.filter(ScheduleModel.target_id == target_id)
        
    import logging
    logger = logging.getLogger(__name__)
    logger.error('list_schedules reached!')
    from sqlalchemy import desc
    results = query.order_by(desc(ScheduleModel.id)).limit(500).all()
    logger.error('query.all() finished!')
    
    # Manually map environment_name for Pydantic
    for schedule in results:
        if schedule.environment:
            schedule.environment_name = schedule.environment.name
            
    return results

@router.get("/{schedule_id}", response_model=ScheduleOut)
def get_schedule(schedule_id: int, db: Session = Depends(get_db), current_user: UserDB = Depends(get_current_user)):
    schedule = db.query(ScheduleModel).filter(ScheduleModel.id == schedule_id, ScheduleModel.company_id == current_user.company_id).first()
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")
    
    # Manually map environment_name
    if schedule.environment:
        schedule.environment_name = schedule.environment.name
    if getattr(schedule, 'status', None) not in ('completed', 'failure', 'cancelled'):
        try:
            from app.services.dast_service import DastService
            schedule.dast_live_status = DastService.get_live_status(schedule_id)
        except Exception:
            schedule.dast_live_status = None
        if schedule.dast_live_status and schedule.dast_live_status.get("phase"):
            schedule.active_node_ids = []
        else:
            try:
                from app.services.flow_executor_service import FlowExecutorService
                schedule.active_node_ids = FlowExecutorService.get_active_nodes(schedule_id)
            except Exception:
                schedule.active_node_ids = []
        try:
            from app.services.flow_executor_service import FlowExecutorService
            schedule.if_pause_state = FlowExecutorService.get_if_pause_state(schedule_id)
        except Exception:
            schedule.if_pause_state = None
    else:
        schedule.dast_live_status = None
        schedule.active_node_ids = []
        schedule.if_pause_state = None
    return schedule

@router.delete("/{schedule_id}")
def delete_schedule(schedule_id: int, db: Session = Depends(get_db), current_user: UserDB = Depends(get_current_user)):
    schedule = db.query(ScheduleModel).filter(ScheduleModel.id == schedule_id, ScheduleModel.company_id == current_user.company_id).first()
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")

    sch_name = schedule.name or f"Agendamento #{schedule.id}"
    sch_type = schedule.type
    target_id = schedule.target_id
    flow_type = schedule.flow_type
        
    scheduler_service.remove_job(schedule_id)
    db.delete(schedule)
    db.commit()

    AuditService.log_action(
        db=db,
        company_id=current_user.company_id,
        user=current_user,
        action="DELETE_SCHEDULE",
        resource_type="schedule",
        resource_id=str(schedule_id),
        resource_name=sch_name,
        details={
            "schedule_id": schedule_id,
            "type": sch_type,
            "flow_type": flow_type,
            "target_id": target_id,
            "project_id": target_id if sch_type == 'feature' else None,
            "feature_id": target_id if sch_type == 'feature' else None
        }
    )
    return {"message": "Schedule deleted"}

@router.post("/{schedule_id}/pause")
def pause_schedule(schedule_id: int, db: Session = Depends(get_db), current_user: UserDB = Depends(get_current_user)):
    schedule = db.query(ScheduleModel).filter(ScheduleModel.id == schedule_id, ScheduleModel.company_id == current_user.company_id).first()
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")
    
    schedule.status = "paused"
    scheduler_service.remove_job(schedule_id) # Remove from active jobs
    db.commit()

    sch_name = schedule.name or f"Agendamento #{schedule.id}"
    AuditService.log_action(
        db=db,
        company_id=current_user.company_id,
        user=current_user,
        action="PAUSE_SCHEDULE",
        resource_type="schedule",
        resource_id=str(schedule_id),
        resource_name=sch_name,
        details={
            "schedule_id": schedule_id,
            "type": schedule.type,
            "status": "paused",
            "project_id": schedule.target_id if schedule.type == 'feature' else None,
            "feature_id": schedule.target_id if schedule.type == 'feature' else None
        }
    )
    return {"message": "Schedule paused"}

@router.post("/{schedule_id}/resume")
def resume_schedule(schedule_id: int, db: Session = Depends(get_db), current_user: UserDB = Depends(get_current_user)):
    schedule = db.query(ScheduleModel).filter(ScheduleModel.id == schedule_id, ScheduleModel.company_id == current_user.company_id).first()
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")
        
    schedule.status = "active"
    scheduler_service.add_job(schedule, db) # Add back to scheduler
    db.commit()

    sch_name = schedule.name or f"Agendamento #{schedule.id}"
    AuditService.log_action(
        db=db,
        company_id=current_user.company_id,
        user=current_user,
        action="RESUME_SCHEDULE",
        resource_type="schedule",
        resource_id=str(schedule_id),
        resource_name=sch_name,
        details={
            "schedule_id": schedule_id,
            "type": schedule.type,
            "status": "active",
            "project_id": schedule.target_id if schedule.type == 'feature' else None,
            "feature_id": schedule.target_id if schedule.type == 'feature' else None
        }
    )
    return {"message": "Schedule resumed"}
