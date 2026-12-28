import threading
from contextlib import asynccontextmanager

from cryptography.fernet import Fernet
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app import accounts, invoices, suppliers, xero_routes
from app.config import get_settings
from app.xero import CONCURRENT_CALLS


@asynccontextmanager
async def lifespan(app):
    settings = get_settings()
    engine = create_engine(settings.database_url)
    app.state.sessions = sessionmaker(engine, expire_on_commit=False)
    # locks have their own connections, so waiting sends don't empty the pool
    app.state.lock_engine = create_engine(settings.database_url, poolclass=NullPool)
    app.state.fernet = Fernet(settings.token_encryption_key.get_secret_value())
    app.state.xero_slots = threading.BoundedSemaphore(CONCURRENT_CALLS)
    yield
    engine.dispose()  # close database connections


def create_app() -> FastAPI:
    app = FastAPI(lifespan=lifespan)
    app.include_router(xero_routes.router)
    app.include_router(suppliers.router)
    app.include_router(accounts.router)
    app.include_router(invoices.router)
    return app


app = create_app()
