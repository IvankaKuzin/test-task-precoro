"""Pages and endpoints for connecting to Xero."""

import secrets
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from app.deps import Xero

router = APIRouter()


@router.get("/", response_class=FileResponse)
def home():
    return FileResponse(Path(__file__).with_name("ui.html"))


@router.get("/xero/connect")
def connect(xero: Xero):
    state = secrets.token_urlsafe(32)  # random value to check in the callback
    response = RedirectResponse(xero.authorize_url(state))
    response.set_cookie("state", state, max_age=600, httponly=True)
    return response


@router.get("/xero/status")
def xero_status(xero: Xero):
    organisation = xero.get_organisation()  # also checks with Xero
    return {"connected": organisation is not None, "organisation": organisation}


@router.get("/xero/callback")
def callback(request: Request, xero: Xero, code: str = "", state: str = ""):
    if not state or state != request.cookies.get("state"):
        return HTMLResponse("Wrong state. <a href='/'>Try again</a>", status_code=400)
    if not code:
        return RedirectResponse("/", status_code=303)  # the user pressed Cancel

    try:
        xero.connect(code)
    except httpx.HTTPError:
        raise HTTPException(502, "Could not connect to Xero. Please try again.")

    response = RedirectResponse("/", status_code=303)
    response.delete_cookie("state")  # each state works only once
    return response


@router.post("/xero/disconnect")
def disconnect(xero: Xero):
    try:
        xero.disconnect()
    except httpx.HTTPError:
        raise HTTPException(502, "Could not disconnect from Xero. Please try again.")
    return RedirectResponse("/", status_code=303)
