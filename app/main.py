import os
import secrets
from urllib.parse import urlencode

import httpx
from fastapi import Cookie, FastAPI, HTTPException
from fastapi.responses import RedirectResponse

CLIENT_ID = os.environ["XERO_CLIENT_ID"]
CLIENT_SECRET = os.environ["XERO_CLIENT_SECRET"]
REDIRECT_URI = os.environ["XERO_REDIRECT_URI"]
SCOPES = "offline_access accounting.contacts.read accounting.settings.read accounting.invoices"

app = FastAPI()
connection = {}  # memory only: lost on restart


@app.get("/")
def status():
    return {"connected": bool(connection), "organisation": connection.get("name")}


@app.get("/xero/connect")
def connect():
    state = secrets.token_urlsafe(32)
    url = "https://login.xero.com/identity/connect/authorize?" + urlencode({
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "state": state,
    })
    response = RedirectResponse(url)
    response.set_cookie("xero_state", state, max_age=600, httponly=True)
    return response


@app.get("/xero/callback")
def callback(state: str = "", code: str = "", xero_state: str = Cookie("")):
    if not xero_state or state != xero_state:
        raise HTTPException(400, "State mismatch")
    if not code:
        raise HTTPException(400, "Access was not granted")

    token = httpx.post(
        "https://identity.xero.com/connect/token",
        data={"grant_type": "authorization_code", "code": code,
              "redirect_uri": REDIRECT_URI},
        auth=(CLIENT_ID, CLIENT_SECRET),
    )
    if token.is_error:
        raise HTTPException(502, token.json())

    result = httpx.get(
        "https://api.xero.com/connections",
        headers={"Authorization": f"Bearer {token.json()['access_token']}"},
    )
    result.raise_for_status()
    connection["name"] = result.json()[0]["tenantName"]
    return RedirectResponse("/")