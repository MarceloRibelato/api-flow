from datetime import datetime, timedelta, timezone

from fastapi import Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy.orm import Session

from .config import settings
from .database import get_db
from .models.user_models import UserDB

import hashlib
from typing import Optional
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials, APIKeyHeader
from .models.service_token_models import ServiceTokenDB

SECRET_KEY = settings.SECRET_KEY
ALGORITHM = settings.ALGORITHM
import bcrypt

security = HTTPBearer(auto_error=False)
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
ACCESS_TOKEN_EXPIRE_MINUTES = settings.ACCESS_TOKEN_EXPIRE_MINUTES


def verify_password(plain: str, hashed: str) -> bool:
    try:
        if not plain or not hashed:
            return False
        pwd_bytes = plain.encode('utf-8')[:72]
        hash_bytes = hashed.encode('utf-8')
        return bcrypt.checkpw(pwd_bytes, hash_bytes)
    except Exception:
        return False


def get_password_hash(password: str) -> str:
    pwd_bytes = password.encode('utf-8')[:72]
    salt = bcrypt.gensalt(rounds=10)
    return bcrypt.hashpw(pwd_bytes, salt).decode('utf-8')


import uuid
from .models.auth_models import BlacklistedToken

def create_access_token(data: dict):
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    # Generate unique JTI
    to_encode.update({"exp": expire, "jti": str(uuid.uuid4())})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def create_password_reset_token(email: str):
    expire = datetime.now(timezone.utc) + timedelta(minutes=15)
    to_encode = {"exp": expire, "sub": email, "type": "password_reset"}
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def verify_password_reset_token(token: str) -> Optional[str]:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        if payload.get("type") != "password_reset":
            return None
        return payload.get("sub")
    except JWTError:
        return None


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    api_key: Optional[str] = Depends(api_key_header),
    db: Session = Depends(get_db)
):
    def _validate_service_token(raw_key: str):
        token_hash = hash_token(raw_key)
        service_token = db.query(ServiceTokenDB).filter(ServiceTokenDB.token_hash == token_hash).first()
        if service_token:
            service_token.last_used_at = datetime.now(timezone.utc)
            db.commit()
            user = db.query(UserDB).filter(UserDB.id == service_token.user_id).first()
            if user:
                if user.status and user.status not in ['active', 'approved']:
                    raise HTTPException(status_code=403, detail="Conta vinculada à API Key está inativa ou bloqueada")
                return user
        return None

    # 1. Try JWT or Bearer Service Token Authentication
    if credentials:
        token = credentials.credentials
        if token.startswith("flw_"):
            user = _validate_service_token(token)
            if user:
                return user
            raise HTTPException(status_code=401, detail="API Key inválida")

        try:
            payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
            username: str = payload.get("sub")
            jti: str = payload.get("jti")
            token_version = payload.get("version")

            if username is None:
                raise HTTPException(status_code=401, detail="Token inválido")
                
            # Check Blacklist
            if jti:
                blacklisted = db.query(BlacklistedToken).filter(BlacklistedToken.jti == jti).first()
                if blacklisted:
                    raise HTTPException(status_code=401, detail="Sessão encerrada (Token invalidado)")

            user = db.query(UserDB).filter(UserDB.username.ilike(username)).first()
            if user is None:
                raise HTTPException(status_code=401, detail="Usuário não encontrado")

            # Check User Status (Blocked / Pending)
            if user.status and user.status not in ['active', 'approved']:
                raise HTTPException(status_code=403, detail="Conta inativa ou bloqueada")

            # Check Token Version (Invalidate old tokens after password reset or logout)
            if token_version is not None and user.token_version is not None:
                if token_version != user.token_version:
                    raise HTTPException(status_code=401, detail="Sessão invalidada (senha alterada ou sessão revogada)")
                 
            return user
        except JWTError:
            user = _validate_service_token(token)
            if user:
                return user
            raise HTTPException(status_code=401, detail="Token inválido ou expirado")

    # 2. Try API Key Authentication (X-API-Key header)
    if api_key:
        user = _validate_service_token(api_key)
        if user:
            return user
        raise HTTPException(status_code=401, detail="API Key inválida")

    # No authentication provided
    raise HTTPException(status_code=401, detail="Autenticação requerida (JWT ou API Key)")

def get_current_user_optional(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    api_key: Optional[str] = Depends(api_key_header),
    db: Session = Depends(get_db)
) -> Optional[UserDB]:
    try:
        return get_current_user(credentials, api_key, db)
    except HTTPException:
        return None


def authenticate_ws_token(token: Optional[str]) -> Optional[int]:
    """
    Validates a JWT (or service token) presented to a WebSocket handshake.
    Returns authenticated user.id or None if missing/invalid/revoked/inactive.
    """
    if not token:
        return None

    from app.database import SessionLocal
    db = SessionLocal()
    try:
        if token.startswith("flw_"):
            service_token = db.query(ServiceTokenDB).filter(
                ServiceTokenDB.token_hash == hash_token(token)
            ).first()
            if not service_token:
                return None
            user = db.query(UserDB).filter(UserDB.id == service_token.user_id).first()
            if not user or (user.status and user.status not in ["active", "approved"]):
                return None
            return user.id

        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: Optional[str] = payload.get("sub")
        jti: Optional[str] = payload.get("jti")
        token_version = payload.get("version")
        if not username:
            return None

        if jti:
            if db.query(BlacklistedToken).filter(BlacklistedToken.jti == jti).first():
                return None

        user = db.query(UserDB).filter(UserDB.username.ilike(username)).first()
        if not user:
            return None
        if user.status and user.status not in ["active", "approved"]:
            return None
        if token_version is not None and user.token_version is not None:
            if token_version != user.token_version:
                return None
        return user.id
    except JWTError:
        return None
    except Exception:
        return None
    finally:
        db.close()


def assert_project_company_access(db: Session, project_id: Optional[int], current_user: UserDB) -> None:
    """
    Ensures that when `project_id` (a ProductModel.id or FeatureModel.id) belongs
    to a company, the authenticated caller belongs to the same company.
    """
    if project_id is None or not current_user.company_id:
        return
    from app.models.product_models import ProductModel
    from app.models.feature_models import FeatureModel

    product = db.query(ProductModel).filter(ProductModel.id == project_id).first()
    if product and product.company_id and product.company_id != current_user.company_id:
        raise HTTPException(status_code=403, detail="Acesso negado a projeto de outra empresa.")

    feature = db.query(FeatureModel).filter(FeatureModel.id == project_id).first()
    if feature and feature.product and feature.product.company_id and feature.product.company_id != current_user.company_id:
        raise HTTPException(status_code=403, detail="Acesso negado a feature de outra empresa.")
