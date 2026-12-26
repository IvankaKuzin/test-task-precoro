"""Everything about connecting to Xero."""

import html
import secrets
from datetime import datetime, timedelta, timezone

import httpx
from cryptography.fernet import Fernet
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import get_settings
from app.db import delete_connection, get_connection, save_connection, Session, XeroConnection

# Settings come from config.py, which reads the .env file
settings = get_settings()
CLIENT_ID = settings.xero_client_id
CLIENT_SECRET = settings.xero_client_secret.get_secret_value()
REDIRECT_URI = settings.xero_redirect_uri
fernet = Fernet(settings.token_encryption_key.get_secret_value())  # encrypts tokens

AUTHORIZE_URL = "https://login.xero.com/identity/connect/authorize"
TOKEN_URL = "https://identity.xero.com/connect/token"
REVOKE_URL = "https://identity.xero.com/connect/revocation"
CONNECTIONS_URL = "https://api.xero.com/connections"
SCOPES = "offline_access accounting.invoices accounting.contacts.read accounting.settings.read"

router = APIRouter()


def encrypt(text):
    return fernet.encrypt(text.encode()).decode()


def decrypt(text):
    return fernet.decrypt(text.encode()).decode()


def ask_for_tokens(data):
    return httpx.post(TOKEN_URL, data=data, auth=(CLIENT_ID, CLIENT_SECRET))


def get_connections(access_token):
    headers = {"Authorization": f"Bearer {access_token}"}
    return httpx.get(CONNECTIONS_URL, headers=headers)


def expiry_time(tokens):
    return datetime.now(timezone.utc) + timedelta(seconds=tokens["expires_in"])


def get_access_token():
    """Returns a working access token, or None if we are not connected."""
    with Session.begin() as db:  # changes are saved at the end of this block
        # with_for_update: two requests can't refresh at the same time
        row = db.get(XeroConnection, 1, with_for_update=True)
        if row is None:
            return None

        if row.expires_at > datetime.now(timezone.utc) + timedelta(seconds=60):
            return decrypt(row.access_token)

        # The access token is old, so get new tokens
        response = ask_for_tokens({
            "grant_type": "refresh_token",
            "refresh_token": decrypt(row.refresh_token),
        })
        if response.status_code == 400 and response.json().get("error") == "invalid_grant":
            db.delete(row)  # Xero does not accept us anymore
            return None
        response.raise_for_status()
        tokens = response.json()

        row.access_token = encrypt(tokens["access_token"])
        row.refresh_token = encrypt(tokens["refresh_token"])
        row.expires_at = expiry_time(tokens)
        return tokens["access_token"]


def get_organisation():
    """Returns the organisation name, or None if we are not connected."""
    row = get_connection()
    if row is None:
        return None

    try:
        access_token = get_access_token()
        if access_token is None:
            return None
        # Ask Xero: the user could have disconnected us on Xero's side
        response = get_connections(access_token)
        if response.status_code != 401:
            response.raise_for_status()
            if any(c["tenantId"] == row.tenant_id for c in response.json()):
                return row.tenant_name
    except httpx.HTTPError:
        return row.tenant_name  # Xero has a problem, but we are still connected

    delete_connection()
    return None


@router.get("/", response_class=HTMLResponse)
def home():
    organisation = get_organisation()
    if organisation is None:
        return '<p>Not connected</p> <a href="/connect">Connect to Xero</a>'
    return f"""
        <p>Connected to {html.escape(organisation)}</p>
        <form method="post" action="/disconnect"><button>Disconnect</button></form>
    """


@router.get("/connect")
def connect():
    state = secrets.token_urlsafe(32)  # random value to check in the callback
    url = httpx.URL(AUTHORIZE_URL, params={
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "state": state,
    })
    response = RedirectResponse(str(url))
    response.set_cookie("state", state, max_age=600, httponly=True)
    return response


@router.get("/xero/callback")
def callback(request: Request, code: str = "", state: str = ""):
    if not state or state != request.cookies.get("state"):
        return HTMLResponse("Wrong state. <a href='/'>Try again</a>", status_code=400)
    if not code:
        return RedirectResponse("/")  # the user pressed Cancel

    # Exchange the code for tokens
    response = ask_for_tokens({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
    })
    response.raise_for_status()
    tokens = response.json()

    # Find which organisation was connected (the newest one)
    response = get_connections(tokens["access_token"])
    response.raise_for_status()
    organisation = max(response.json(), key=lambda c: c["updatedDateUtc"])

    save_connection(XeroConnection(
        id=1,
        tenant_id=organisation["tenantId"],
        tenant_name=organisation["tenantName"],
        access_token=encrypt(tokens["access_token"]),
        refresh_token=encrypt(tokens["refresh_token"]),
        expires_at=expiry_time(tokens),
    ))
    return RedirectResponse("/")


@router.post("/disconnect")
def disconnect():
    row = get_connection()
    if row:
        # Revoking the token also removes the connection on Xero's side
        response = httpx.post(
            REVOKE_URL,
            data={"token": decrypt(row.refresh_token)},
            auth=(CLIENT_ID, CLIENT_SECRET),
        )
        response.raise_for_status()
        delete_connection()
    return RedirectResponse("/", status_code=303)
