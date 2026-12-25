"""
SQLAlchemy Engine and Session Factory for Research Intelligence Assistant V2.
Supports PostgreSQL production pooling with explicit, safe SQLite fallback
only for local development and testing environments.
"""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.logging import logger
from app.core.exceptions import DatabaseError, ConfigurationError
from app.db.models import Base

settings = get_settings()
settings.ensure_directories()


def create_db_engine():
    """
    Creates SQLAlchemy engine with connection pooling.
    In production: strictly enforces PostgreSQL connectivity and forbids silent SQLite downgrades.
    In development: gracefully falls back to local SQLite only when explicitly enabled.
    """
    curr_settings = get_settings()
    db_url = curr_settings.DATABASE_URL
    is_prod = curr_settings.is_production()

    # 1. PostgreSQL Database Dialect
    if db_url.lower().startswith(("postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://")):
        try:
            engine = create_engine(
                db_url,
                pool_size=curr_settings.DATABASE_POOL_SIZE,
                max_overflow=curr_settings.DATABASE_MAX_OVERFLOW,
                pool_pre_ping=True,
                pool_recycle=240,
                pool_timeout=10,
                connect_args={"connect_timeout": 10}
            )
            # Verify connectivity immediately
            with engine.connect() as conn:
                logger.info("Successfully connected to primary PostgreSQL database cluster.")
            return engine
        except Exception as err:
            if is_prod:
                logger.critical("Production PostgreSQL connection failed (%s). Check DATABASE_URL and database availability.", type(err).__name__)
                raise DatabaseError(
                    "Production PostgreSQL connection failed. SQLite fallback is forbidden in production."
                ) from None
            if curr_settings.DATABASE_FALLBACK_SQLITE:
                sqlite_fallback_path = curr_settings.DATA_DIR / "research_prod.db"
                fallback_url = f"sqlite:///{sqlite_fallback_path}"
                logger.warning(
                    "[DEV FALLBACK ONLY] PostgreSQL connection failed. "
                    f"Falling back to local SQLite storage at: {fallback_url}"
                )
                return create_engine(
                    fallback_url,
                    connect_args={"check_same_thread": False}
                )
            logger.error("PostgreSQL connection failed and fallback is disabled (%s).", type(err).__name__)
            raise DatabaseError("PostgreSQL connection failed.") from None

    # 2. SQLite Database Dialect
    if db_url.lower().startswith("sqlite:"):
        if is_prod:
            raise ConfigurationError(
                "SQLite is strictly forbidden as production database. "
                "Configure a valid PostgreSQL DATABASE_URL."
            )
        logger.warning("[DEV ONLY] Initializing SQLAlchemy engine with SQLite.")
        return create_engine(
            db_url,
            connect_args={"check_same_thread": False}
        )

    # 3. Unsupported Dialect
    raise ConfigurationError("Unsupported database scheme in DATABASE_URL.")


engine = create_db_engine()
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
get_engine = create_db_engine


def init_db():
    """Initializes tables idempotently."""
    Base.metadata.create_all(bind=engine)
