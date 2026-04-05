"""Database helpers for auth-service

Provides:
- engine: AsyncEngine
- async_session: async_sessionmaker() to yield AsyncSession
- Base: declarative base imported from models
"""
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy import MetaData, text
from typing import Optional

from config import settings

# Import the project's ORM Base so metadata.create_all() includes models
from models.user import Base as ModelsBase

# Normalize DATABASE_URL for async drivers
DATABASE_URL = settings.DATABASE_URL
# Support old 'postgres://' shorthand by converting to 'postgresql+asyncpg://'
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql+asyncpg://" + DATABASE_URL[len("postgres://") :]
elif DATABASE_URL.startswith("postgresql://") and "+asyncpg" not in DATABASE_URL:
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)

if DATABASE_URL.startswith("sqlite://") and "+aiosqlite" not in DATABASE_URL:
    # Convert 'sqlite://' to 'sqlite+aiosqlite:///' and use a file in project dir if unspecified
    if DATABASE_URL == "sqlite://":
        DATABASE_URL = "sqlite+aiosqlite:///./auth.db"
    else:
        DATABASE_URL = DATABASE_URL.replace("sqlite://", "sqlite+aiosqlite://", 1)

# Create async engine and session maker
import importlib

# Validate async DB drivers are available for the chosen URL
if DATABASE_URL.startswith("sqlite+"):
    try:
        importlib.import_module("aiosqlite")
    except ModuleNotFoundError as exc:
        raise ModuleNotFoundError(
            "aiosqlite is required for async sqlite support. Install it with:\n"
            "python -m pip install aiosqlite\n"
            "Or set DATABASE_URL to a PostgreSQL URL in your .env."
        ) from exc

if DATABASE_URL.startswith("postgresql+"):
    try:
        importlib.import_module("asyncpg")
    except ModuleNotFoundError as exc:
        raise ModuleNotFoundError(
            "asyncpg is required for async PostgreSQL support. Install it with:\n"
            "python -m pip install asyncpg\n"
            "Ensure your DATABASE_URL uses the 'postgresql+asyncpg://' scheme."
        ) from exc

engine = create_async_engine(DATABASE_URL, echo=False, future=True)
async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

# Export Base for create_all
Base = ModelsBase


def create_tables(sync_conn):
    """Create all tables for the ModelsBase metadata.

    For SQLite, some models use schema qualifiers (e.g., schema='auth') which
    SQLite does not support. To allow local development with sqlite, temporarily
    remove the schema attribute on tables when running create_all against SQLite.
    For Postgres, ensure the schema exists before creating tables.
    """
    dialect_name = sync_conn.dialect.name
    # If PostgreSQL, ensure schema(s) exist
    if dialect_name in ("postgresql", "postgres"):
        # Collect all schema names used in metadata
        schemas = {t.schema for t in ModelsBase.metadata.tables.values() if t.schema}
        for schema in schemas:
            if schema:
                sync_conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema}"))

    if dialect_name == "sqlite":
        # Temporarily unset schemas on Table objects
        modified = []
        for table in list(ModelsBase.metadata.tables.values()):
            if getattr(table, "schema", None):
                modified.append((table, table.schema))
                table.schema = None
        try:
            ModelsBase.metadata.create_all(bind=sync_conn)
        finally:
            # Restore original schema values
            for table, schema in modified:
                table.schema = schema
    else:
        ModelsBase.metadata.create_all(bind=sync_conn)
