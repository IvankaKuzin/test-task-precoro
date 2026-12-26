from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import accounts, invoices, suppliers, xero
from app.db import engine


@asynccontextmanager
async def lifespan(app):
    yield
    engine.dispose()  # close database connections


def create_app() -> FastAPI:
    app = FastAPI(lifespan=lifespan)
    app.include_router(xero.router)
    app.include_router(suppliers.router)
    app.include_router(accounts.router)
    app.include_router(invoices.router)
    return app


app = create_app()
