from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.models.dast_models import DastScanModel
from app.models.user_models import UserDB
from app.services.audit_service import AuditService
from app.services.dast_service import DastService, _normalize_origin
from app.services.url_utils import is_blocked_domain, is_internal_protected_url

router = APIRouter(prefix="/dast", tags=["DAST Security"])


class StandaloneDastScanRequest(BaseModel):
    target_url: str
    mode: Optional[str] = "passive"
    product_id: Optional[int] = None
    feature_id: Optional[int] = None
    environment_id: Optional[int] = None


def _serialize_scan(scan: DastScanModel) -> dict:
    return {
        "id": scan.id,
        "schedule_id": scan.schedule_id,
        "company_id": scan.company_id,
        "product_id": scan.product_id,
        "feature_id": scan.feature_id,
        "environment_id": scan.environment_id,
        "user_id": scan.user_id,
        "mode": scan.mode,
        "status": scan.status,
        "target_urls": scan.target_urls or [],
        "high_count": scan.high_count or 0,
        "medium_count": scan.medium_count or 0,
        "low_count": scan.low_count or 0,
        "info_count": scan.info_count or 0,
        "total_alerts": scan.total_alerts or 0,
        "alerts": scan.alerts or [],
        "scan_metrics": getattr(scan, "scan_metrics", None) or {},
        "error_message": scan.error_message,
        "started_at": scan.started_at.isoformat() if scan.started_at else None,
        "completed_at": scan.completed_at.isoformat() if scan.completed_at else None,
        "created_at": scan.created_at.isoformat() if scan.created_at else None,
    }


@router.get("/status")
def get_dast_status(current_user: UserDB = Depends(get_current_user)):
    return DastService.check_health()


@router.get("/schedule/{schedule_id}")
def get_dast_scan_by_schedule(
    schedule_id: int,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    query = db.query(DastScanModel).filter(DastScanModel.schedule_id == schedule_id)
    if getattr(current_user, "company_id", None):
        query = query.filter(
            (DastScanModel.company_id == current_user.company_id) | (DastScanModel.company_id.is_(None))
        )
    scan = query.order_by(desc(DastScanModel.id)).first()
    if not scan:
        return {"scan": None}
    return {"scan": _serialize_scan(scan)}


@router.get("/scans")
def list_dast_scans(
    product_id: Optional[int] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    query = db.query(DastScanModel)
    if getattr(current_user, "company_id", None):
        query = query.filter(DastScanModel.company_id == current_user.company_id)
    if product_id is not None:
        query = query.filter(DastScanModel.product_id == product_id)
    rows = query.order_by(desc(DastScanModel.id)).limit(limit).all()
    return {"items": [_serialize_scan(r) for r in rows]}


@router.post("/scan")
def run_standalone_dast_scan(
    req: StandaloneDastScanRequest,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    raw_url = (req.target_url or "").strip()
    if not raw_url:
        raise HTTPException(status_code=400, detail="target_url is required")

    candidate = raw_url if "://" in raw_url else f"http://{raw_url}"
    if is_internal_protected_url(candidate) or is_blocked_domain(candidate):
        raise HTTPException(status_code=400, detail="Target URL is blocked by SSRF security policy")

    origin = _normalize_origin(candidate)
    if not origin:
        raise HTTPException(status_code=400, detail="Invalid target_url")

    normalized_mode = "active" if str(req.mode).lower() == "active" else "passive"
    health = DastService.check_health()
    if not health.get("available"):
        raise HTTPException(
            status_code=503,
            detail=f"OWASP ZAP daemon unavailable: {health.get('error') or 'connection failed'}",
        )

    scan_row = DastScanModel(
        company_id=current_user.company_id,
        product_id=req.product_id,
        feature_id=req.feature_id,
        environment_id=req.environment_id,
        user_id=current_user.id,
        mode=normalized_mode,
        status="running",
        target_urls=[origin],
        started_at=datetime.utcnow(),
    )
    db.add(scan_row)
    db.commit()
    db.refresh(scan_row)

    try:
        DastService.access_url(candidate, timeout=15.0)
        DastService.wait_passive_scan()
        if normalized_mode == "active":
            DastService.run_active_scan(origin)
            DastService.wait_passive_scan(max_wait_seconds=15)

        alerts = DastService.fetch_alerts([origin])
        summary = DastService.summarize_alerts(alerts)

        scan_row.high_count = summary["high_count"]
        scan_row.medium_count = summary["medium_count"]
        scan_row.low_count = summary["low_count"]
        scan_row.info_count = summary["info_count"]
        scan_row.total_alerts = summary["total_alerts"]
        scan_row.alerts = alerts
        scan_row.status = "completed"
        scan_row.completed_at = datetime.utcnow()
        db.commit()
        db.refresh(scan_row)

        AuditService.log_action(
            db=db,
            company_id=current_user.company_id,
            user=current_user,
            action="DAST_STANDALONE_SCAN",
            resource_type="dast_scan",
            resource_id=str(scan_row.id),
            resource_name=origin,
            details={
                "mode": normalized_mode,
                "target_url": candidate,
                **summary,
            },
        )
        return {"scan": _serialize_scan(scan_row)}
    except HTTPException:
        raise
    except Exception as err:
        scan_row.status = "failed"
        scan_row.error_message = str(err)
        scan_row.completed_at = datetime.utcnow()
        db.commit()
        raise HTTPException(status_code=500, detail=f"DAST scan failed: {err}")
