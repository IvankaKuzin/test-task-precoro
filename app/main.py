from fastapi import FastAPI

from app import xero


def create_app() -> FastAPI:
    app = FastAPI()
    app.include_router(xero.router)
    return app

app = create_app()