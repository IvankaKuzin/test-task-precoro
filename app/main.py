from fastapi import FastAPI

from app import accounts, suppliers, xero


def create_app() -> FastAPI:
    app = FastAPI()
    app.include_router(xero.router)
    app.include_router(suppliers.router)
    app.include_router(accounts.router)
    return app

app = create_app()