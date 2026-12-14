import logging
import os
from contextlib import asynccontextmanager

import httpx # Added for global client
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.exceptions import RequestValidationError

from app.config import settings
from app.database import Base, engine, SessionLocal
from app.utils.logger import setup_logging
from app.services.scheduler_service import scheduler_service

# Routes
from app.routes.admin_routes import router as admin_router
from app.routes.api_test_history_routes import router as history_router
from app.routes.auth_routes import router as auth_router
from app.routes.environment_routes import router as environment_router
from app.routes.flow_routes import router as flow_router
from app.routes.feature_routes import router as feature_router
from app.routes.product_routes import router as product_router
from app.routes.variable_routes import router as variable_router
from app.routes.schedule_routes import router as schedule_router
from app.routes.capture_routes import router as capture_router
from app.routes.analysis_routes import router as analysis_router
from app.routes.agent_routes import router as agent_router
from app.routes.execution_routes import router as execution_router
from app.routes.import_routes import router as import_router
from app.routes.cicd_routes import router as cicd_router
from app.routes.skill_routes import router as skill_router
from app.routes.company_routes import router as company_router
from app.routes.appium_inspector_routes import router as appium_inspector_router
from app.routes.web_inspector_routes import router as web_inspector_router
from app.routes.hitl_routes import router as hitl_router
from app.routes.audit_routes import router as audit_router
from app.routes.mock_routes import router as mock_router
from app.routes.team_routes import router as team_router
from app.routes.dast_routes import router as dast_router

# Ensure models are loaded for create_all
import app.models.hitl_models
import app.models.audit_models
import app.models.team_models
import app.models.mock_models
import app.models.dast_models

# ===== CONFIGURAÇÃO DE LOGGING =====
setup_logging()
logger = logging.getLogger(__name__)

# ===== LIFESPAN MANAGER =====
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: Create tables and start scheduler
    logger.info("=== INICIANDO API QA-WORKFLOW ===")
    
    # Retry logic for DB connection
    import time
    from sqlalchemy.exc import OperationalError
    
    max_retries = 30
    retry_interval = 2
    
    for i in range(max_retries):
        try:
            logger.info(f"Tentativa de conexão com DB ({i+1}/{max_retries})...")
            # Create missing tables via SQLAlchemy (schema evolutions are managed by Alembic)
            Base.metadata.create_all(bind=engine)
            from app.database import ensure_history_partitions, ensure_flow_edge_columns
            ensure_history_partitions(engine)
            ensure_flow_edge_columns(engine)
            logger.info("Tabelas verificadas/criadas via metadata sqlalchemy")

            # CRITICAL: Dispose engine to release connections before Alembic takes over
            # This prevents deadlocks in standard PostgreSQL/SQLAlchemy pooling.
            # Skip this if running with SQLite (tests) to preserve the in-memory database.
            if "sqlite" not in str(engine.url):
                engine.dispose()
                logger.debug("SQLAlchemy Engine disposed (migrations are now handled externally)")

            break
        except Exception as e:
            if i < max_retries - 1:
                logger.warning(f"DB ainda não disponível, aguardando {retry_interval}s... Erro: {e}")
                time.sleep(retry_interval)
            else:
                logger.error(f"Erro CRÍTICO ao conectar no DB após {max_retries} tentativas: {e}")
                raise e

    logger.info("Iniciando scheduler...")
    try:
        scheduler_service.start()
        db = SessionLocal()
        scheduler_service.sync_jobs(db)
        db.close()
    except Exception as e:
        logger.error(f"Erro ao iniciar scheduler: {e}")

    # Init Global HTTP Client (Persistent Connection Pool)
    # verify=False is often useful for local dev with self-signed certs, fitting the 'proxy' nature here
    app.state.http_client = httpx.AsyncClient(timeout=60.0, follow_redirects=True, verify=settings.VERIFY_SSL)
    logger.info("Global HTTP Client initialized")

    # License check
    if settings.LICENSE_MANAGER_URL and settings.QA_FLOW_LICENSE_KEY:
        logger.info("=== VERIFICANDO LICENÇA DO QA-FLOW ===")
        try:
            import httpx as sync_httpx
            with sync_httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    f"{settings.LICENSE_MANAGER_URL.rstrip('/')}/api/licenses/validate",
                    json={"license_key": settings.QA_FLOW_LICENSE_KEY}
                )
                if resp.status_code == 200:
                    lic_info = resp.json()
                    if lic_info.get("valid"):
                        logger.info(f"✅ Licença Válida! Registrada para: {lic_info.get('client_name')}. Expira em: {lic_info.get('expires_at')}")
                    else:
                        logger.warning(f"❌ Licença Inválida ou Expirada! Mensagem: {lic_info.get('message')}")
                else:
                    logger.warning(f"⚠️ Falha ao validar licença no servidor: HTTP {resp.status_code}")
        except Exception as e:
            logger.warning(f"⚠️ Não foi possível conectar ao Gerenciador de Licenças: {e}")

    
    

    yield
    
    # Shutdown
    logger.info("Desligando aplicação...")
    await app.state.http_client.aclose()
    logger.info("Global HTTP Client closed")

    if scheduler_service.scheduler.running:
        scheduler_service.scheduler.shutdown()

# ===== APP INIT =====
_is_prod = (os.getenv("ENVIRONMENT") or "").strip().lower() == "production"

app = FastAPI(
    title="QA WorkFlow API",
    description="API para gerenciamento de fluxos de trabalho de QA",
    version="1.0.0",
    docs_url=None if _is_prod else "/docs",
    redoc_url=None if _is_prod else "/redoc",
    root_path="/api" if "db" in settings.DATABASE_URL or os.path.exists("/.dockerenv") else "",
    lifespan=lifespan
)

# Configuração Middlewares
allowed_origins = settings.ALLOWED_ORIGINS.split(",") if settings.ALLOWED_ORIGINS else ["*"]
for extra in [
    "http://localhost", "http://localhost:80", "http://localhost:5173", "http://localhost:3000", "http://localhost:8080",
    "http://127.0.0.1", "http://127.0.0.1:80", "http://127.0.0.1:5173", "http://127.0.0.1:3000", "http://127.0.0.1:8080"
]:
    if extra not in allowed_origins:
        allowed_origins.append(extra)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1|0\.0\.0\.0|172\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
class MediaSafeGZipMiddleware(GZipMiddleware):
    """Skip GZip compression for video/screenshot streams and HTTP Range requests."""
    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            if path.startswith(("/videos/", "/api/videos/", "/screenshots/", "/api/screenshots/")):
                await self.app(scope, receive, send)
                return
            for header_name, _ in scope.get("headers", ()):
                if header_name == b"range":
                    await self.app(scope, receive, send)
                    return
        await super().__call__(scope, receive, send)

app.add_middleware(MediaSafeGZipMiddleware, minimum_size=1000)

@app.middleware("http")
async def log_exceptions_middleware(request: Request, call_next):
    try:
        return await call_next(request)
    except Exception as e:
        import traceback
        logger.error(f"❌ Unhandled Exception: {str(e)}\n{traceback.format_exc()}")
        raise e

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    from starlette.exceptions import HTTPException as StarletteHTTPException
    if isinstance(exc, StarletteHTTPException):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
        )
    # This catches any unhandled exceptions and returns a clean 500 JSON response
    # instead of crashing the server or returning raw HTML errors.
    return JSONResponse(
        status_code=500,
        content={"detail": "Ocorreu um erro interno no servidor."},
    )

_SENSITIVE_QUERY_KEYS = {"token", "api_key", "apikey", "password", "secret", "access_token", "refresh_token"}


def _redact_url_for_log(url_str: str) -> str:
    """Masks sensitive query parameter values before writing URLs to application logs."""
    try:
        from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
        parts = urlsplit(str(url_str))
        if not parts.query:
            return str(url_str)
        filtered = [
            (k, "***MASKED***" if k.lower() in _SENSITIVE_QUERY_KEYS else v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        ]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(filtered), parts.fragment))
    except Exception:
        return str(url_str).split("?", 1)[0]


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    from fastapi.encoders import jsonable_encoder
    logger.error(f"❌ Validation Error for request {request.method} {_redact_url_for_log(request.url)}: {exc.errors()}")
    return JSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(exc.errors())},
    )

# Incluir rotas (com suporte para prefixo normal e /api para evitar 404 via proxy/direto)
app.include_router(admin_router)
app.include_router(admin_router, prefix="/api")
app.include_router(auth_router)
app.include_router(auth_router, prefix="/api")
app.include_router(product_router)
app.include_router(product_router, prefix="/api")
app.include_router(flow_router)
app.include_router(flow_router, prefix="/api")
app.include_router(feature_router)
app.include_router(feature_router, prefix="/api")
app.include_router(history_router)
app.include_router(history_router, prefix="/api")
app.include_router(environment_router)
app.include_router(environment_router, prefix="/api")
app.include_router(variable_router)
app.include_router(variable_router, prefix="/api")
app.include_router(schedule_router, prefix="/agendamentos")
app.include_router(schedule_router, prefix="/api/agendamentos")
app.include_router(capture_router)
app.include_router(capture_router, prefix="/api")
app.include_router(analysis_router)
app.include_router(analysis_router, prefix="/api")
app.include_router(agent_router)
app.include_router(agent_router, prefix="/api")
app.include_router(execution_router)
app.include_router(execution_router, prefix="/api")
app.include_router(import_router)
app.include_router(import_router, prefix="/api")
app.include_router(cicd_router)
app.include_router(cicd_router, prefix="/api")
app.include_router(skill_router)
app.include_router(skill_router, prefix="/api")
app.include_router(appium_inspector_router, prefix="/mobile-inspector", tags=["Mobile Inspector"])
app.include_router(appium_inspector_router, prefix="/api/mobile-inspector", tags=["Mobile Inspector"])
app.include_router(web_inspector_router, prefix="/web-inspector", tags=["Web Studio"])
app.include_router(web_inspector_router, prefix="/api/web-inspector", tags=["Web Studio"])
app.include_router(hitl_router)
app.include_router(hitl_router, prefix="/api")
app.include_router(company_router)
app.include_router(company_router, prefix="/api")
app.include_router(audit_router)
app.include_router(audit_router, prefix="/api")
app.include_router(mock_router)
app.include_router(mock_router, prefix="/api")
app.include_router(team_router)
app.include_router(team_router, prefix="/api")
app.include_router(dast_router)
app.include_router(dast_router, prefix="/api")

# Dashboard Router
from app.routes.dashboard_routes import router as dashboard_router
app.include_router(dashboard_router)
app.include_router(dashboard_router, prefix="/api")

# Proxy Router for bypassing CORS
from app.routes.proxy_routes import router as proxy_router
app.include_router(proxy_router)
app.include_router(proxy_router, prefix="/api")

# Front Recording Router
from app.routes.front_recording_routes import router as front_recording_router
app.include_router(front_recording_router)
app.include_router(front_recording_router, prefix="/api")

# Performance Testing Router
from app.routes.performance_routes import router as performance_router
app.include_router(performance_router)
app.include_router(performance_router, prefix="/api")

# Integration Router
from app.routes.integration_routes import router as integration_router
app.include_router(integration_router)
app.include_router(integration_router, prefix="/api")

# Landing Routes
from app.routes.landing_routes import router as landing_router
app.include_router(landing_router, tags=["Landing Page"])
app.include_router(landing_router, prefix="/api", tags=["Landing Page"])

# Mount Videos Static Directory (support both /videos and /api/videos for proxy flexibility)
from fastapi.staticfiles import StaticFiles
import os
# Video storage path (Cross-platform)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VIDEO_DIR = os.path.join(BASE_DIR, "..", "data", "videos")
os.makedirs(VIDEO_DIR, exist_ok=True)
app.mount("/videos", StaticFiles(directory=VIDEO_DIR), name="videos")
app.mount("/api/videos", StaticFiles(directory=VIDEO_DIR), name="api_videos")

# Mount Screenshots directory (support both /screenshots and /api/screenshots)
SCREENSHOT_DIR = os.path.join(os.path.dirname(VIDEO_DIR), "screenshots")
os.makedirs(SCREENSHOT_DIR, exist_ok=True)
app.mount("/screenshots", StaticFiles(directory=SCREENSHOT_DIR), name="screenshots")
app.mount("/api/screenshots", StaticFiles(directory=SCREENSHOT_DIR), name="api_screenshots")

# Middleware para log de requests
SKIP_LOG_PATHS = {"/", "/status", "/health/ready", "/api/health/ready", "/favicon.ico"}

@app.middleware("http")
async def log_requests(request, call_next):
    # Skip log for health check and static paths to reduce noise
    if request.url.path in SKIP_LOG_PATHS or request.url.path.startswith(("/videos/", "/screenshots/", "/api/videos/", "/api/screenshots/")):
        return await call_next(request)

    safe_url = _redact_url_for_log(request.url)
    logger.debug(f"REQUEST: {request.method} {safe_url}")

    try:
        response = await call_next(request)
        if response.status_code == 404:
            logger.warning(f"🔍 [404 Diagnostic] Path: {request.url.path} | Method: {request.method} | Params: {_redact_url_for_log(request.url)}")
        
        if response.status_code >= 400:
            logger.warning(f"RESPONSE: {request.method} {safe_url} - Status: {response.status_code}")
        else:
            logger.debug(f"RESPONSE: {request.method} {safe_url} - Status: {response.status_code}")
        return response
    except Exception as e:
        logger.error(f"ERROR in {request.method} {safe_url}: {str(e)}")
        raise

# Rotas Utilitárias
@app.get("/", tags=["System"])
def read_root():
    return {
        "status": "online",
        "message": "API de Fluxo rodando corretamente",
        "version": "1.0.0",
    }

@app.get("/status", tags=["System"])
def api_status():
    routes = [{"path": getattr(route, "path", str(route)), "name": getattr(route, "name", "unknown")} for route in app.routes]
    return {"status": "online", "total_routes": len(routes)}


@app.get("/health/ready", tags=["System"])
@app.get("/api/health/ready", tags=["System"])
def readiness_check():
    from sqlalchemy import text
    from app.database import SessionLocal
    import redis as redis_lib

    checks = {"db": "error", "redis": "error"}
    db = SessionLocal()
    try:
        db.execute(text("SELECT 1"))
        checks["db"] = "ok"
    except Exception as exc:
        logger.error(f"Readiness DB check failed: {exc}")
    finally:
        db.close()

    try:
        redis_url = os.getenv("REDIS_URL") or os.getenv("CELERY_BROKER_URL") or "redis://localhost:6379/0"
        r = redis_lib.Redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
        if r.ping():
            checks["redis"] = "ok"
    except Exception as exc:
        logger.error(f"Readiness Redis check failed: {exc}")

    if checks["db"] == "ok" and checks["redis"] == "ok":
        return {"status": "ready", **checks}
    return JSONResponse(status_code=503, content={"status": "degraded", **checks})

@app.get("/api-validation", include_in_schema=False)
@app.get("/api/api-validation", include_in_schema=False)
def redirect_api_validation():
    return RedirectResponse(url="/products/1/api-validation", status_code=307)

if __name__ == "__main__":
    import uvicorn
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", 8000))
    uvicorn.run("app.main:app", host=host, port=port, reload=True, log_level="info")
