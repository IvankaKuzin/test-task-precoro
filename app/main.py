from fastapi import FastAPI

from app import xero

app = FastAPI()
app.include_router(xero.router)
