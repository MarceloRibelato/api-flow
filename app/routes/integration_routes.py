from fastapi import APIRouter, Depends, HTTPException, Body
from sqlalchemy.orm import Session
from typing import Dict, Any

from app.auth import get_current_user
from app.database import get_db
from app.models.product_models import ProductModel
from app.models.user_models import UserDB
from app.routes.proxy_routes import validate_safe_proxy_url
from app.services.integration_service import IntegrationService

router = APIRouter(prefix="/integrations", tags=["Integrations"])


def _assert_product_access(db: Session, product_id: int, current_user: UserDB) -> ProductModel:
    product = db.query(ProductModel).filter(ProductModel.id == product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Projeto não encontrado.")
    if current_user.company_id and product.company_id and product.company_id != current_user.company_id:
        raise HTTPException(status_code=403, detail="Acesso negado a integração de outra empresa.")
    return product


@router.get("/project/{product_id}/{provider}/config")
def get_project_integration_config(
    product_id: int,
    provider: str,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    _assert_product_access(db, product_id, current_user)
    config = IntegrationService.get_project_integration(db, product_id, provider)
    if not config:
        # Return empty config instead of 404 to let frontend know it's not set
        return {"configured": False, "config": {}}

    # Hide token for security when returning
    safe_config = config.copy()
    if "token" in safe_config:
        safe_config["token"] = "********"

    return {"configured": True, "config": safe_config}


@router.post("/project/{product_id}/{provider}/config")
def save_project_integration_config(
    product_id: int,
    provider: str,
    config: Dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    _assert_product_access(db, product_id, current_user)
    if config.get("url"):
        validate_safe_proxy_url(config["url"])

    # If token is masked, only preserve it when the base URL is unchanged (prevent token exfiltration)
    if config.get("token") == "********":
        existing = IntegrationService.get_project_integration(db, product_id, provider)
        if existing and "token" in existing:
            new_url = (config.get("url") or "").rstrip("/")
            old_url = (existing.get("url") or "").rstrip("/")
            if new_url != old_url:
                raise HTTPException(
                    status_code=400,
                    detail="Informe um novo token ao alterar a URL da integração.",
                )
            config["token"] = existing["token"]

    IntegrationService.save_project_integration(db, product_id, provider, config)
    return {"message": "Configuração salva com sucesso", "provider": provider}


@router.delete("/project/{product_id}/{provider}/config")
def delete_project_integration_config(
    product_id: int,
    provider: str,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    _assert_product_access(db, product_id, current_user)
    IntegrationService.delete_project_integration(db, product_id, provider)
    return {"message": "Configuração removida com sucesso"}


@router.post("/project/{product_id}/{provider}/issue")
async def create_issue(
    product_id: int,
    provider: str,
    payload: Dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    _assert_product_access(db, product_id, current_user)
    try:
        result = await IntegrationService.create_issue(db, product_id, provider, payload)
        return {"message": "Bug criado com sucesso", "data": result}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
