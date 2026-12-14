from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import declarative_base, sessionmaker

from app.config import settings

def normalize_database_url(url: str) -> str:
    if not url:
        return url
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)

    has_psycopg = False
    try:
        import psycopg  # noqa: F401
        has_psycopg = True
    except ImportError:
        pass

    has_psycopg2 = False
    try:
        import psycopg2  # noqa: F401
        has_psycopg2 = True
    except ImportError:
        pass

    if not has_psycopg and has_psycopg2:
        if url.startswith("postgresql+psycopg://"):
            url = url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
        elif url.startswith("postgresql://") and not url.startswith("postgresql+"):
            url = url.replace("postgresql://", "postgresql+psycopg2://", 1)
    elif has_psycopg and not has_psycopg2:
        if url.startswith("postgresql+psycopg2://"):
            url = url.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
        elif url.startswith("postgresql://") and not url.startswith("postgresql+"):
            url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    elif not has_psycopg and not has_psycopg2:
        if url.startswith("postgresql+psycopg://"):
            url = url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
        elif url.startswith("postgresql://") and not url.startswith("postgresql+"):
            url = url.replace("postgresql://", "postgresql+psycopg2://", 1)

    return url


DATABASE_URL = normalize_database_url(settings.DATABASE_URL)

if not DATABASE_URL:
    raise ValueError("A variável DATABASE_URL não foi encontrada no arquivo .env")

if "sqlite" in DATABASE_URL:
    engine = create_engine(
        DATABASE_URL,
        connect_args={"check_same_thread": False},
        pool_pre_ping=True
    )
else:
    engine = create_engine(
        DATABASE_URL,
        pool_size=10,
        max_overflow=20,
        pool_recycle=1800,
        pool_pre_ping=True
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


PARTITIONED_HISTORY_TABLES = (
    "api_execution_history",
    "web_execution_history",
    "mobile_execution_history",
    "performance_test_results",
)


def ensure_history_partitions(target_engine=None) -> None:
    """
    Ensures every partitioned history table on PostgreSQL has a DEFAULT partition
    so inserts never fail with CheckViolation when pg_partman hasn't created
    the current month's partition yet.
    """
    eng = target_engine or engine
    if not eng or eng.dialect.name != "postgresql":
        return

    with eng.begin() as conn:
        for tbl in PARTITIONED_HISTORY_TABLES:
            is_partitioned = conn.execute(
                text(
                    "SELECT 1 FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relname = :tbl AND c.relkind = 'p'"
                ),
                {"tbl": tbl},
            ).scalar()
            if is_partitioned:
                conn.execute(text(f"CREATE TABLE IF NOT EXISTS {tbl}_default PARTITION OF {tbl} DEFAULT;"))


def ensure_flow_edge_columns(target_engine=None) -> None:
    """
    Ensures the flow_edges table has the source_handle column on both
    PostgreSQL and SQLite databases without requiring manual intervention.
    """
    eng = target_engine or engine
    if not eng:
        return

    with eng.begin() as conn:
        inspector = inspect(conn)
        if not inspector.has_table("flow_edges"):
            return
        existing_cols = {col["name"] for col in inspector.get_columns("flow_edges")}
        if "source_handle" not in existing_cols:
            conn.execute(text("ALTER TABLE flow_edges ADD COLUMN source_handle VARCHAR(50)"))
