"""Everything about connecting to Xero."""

import html
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
from cryptography.fernet import Fernet
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import get_settings
from app.db import delete_connection, get_connection, save_connection, Session, XeroConnection

# Settings come from config.py, which reads the .env file
settings = get_settings()
CLIENT_ID = settings.xero_client_id
CLIENT_SECRET = settings.xero_client_secret.get_secret_value()
REDIRECT_URI = settings.xero_redirect_uri
AUTHORIZE_URL = settings.xero_authorize_url
TOKEN_URL = settings.xero_token_url
REVOKE_URL = settings.xero_revoke_url
CONNECTIONS_URL = settings.xero_connections_url
fernet = Fernet(settings.token_encryption_key.get_secret_value())  # encrypts tokens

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


def get_access_token(rejected=None):
    """Returns a working access token, or None if we are not connected.

    rejected: a token Xero answered 401 to, so it must be replaced.
    """
    with Session.begin() as db:  # changes are saved at the end of this block
        # with_for_update: two requests can't refresh at the same time
        row = db.get(XeroConnection, 1, with_for_update=True)
        if row is None:
            return None

        current = decrypt(row.access_token)
        fresh = row.expires_at > datetime.now(timezone.utc) + timedelta(seconds=60)
        if fresh and current != rejected:
            return current

        # The access token is old or rejected, so get new tokens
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


def get_tenant_id():
    """Returns the ID of the connected organisation."""
    row = get_connection()
    if row is None:
        raise HTTPException(409, "Not connected to Xero.")
    return row.tenant_id


def request_xero(method, url, tenant_id, params=None, json=None, headers=None):
    """Sends a request to the Xero API and returns the response."""
    rejected = None
    for _ in range(2):  # the second try is with a new token
        access_token = get_access_token(rejected=rejected)
        if access_token is None:
            raise HTTPException(409, "Not connected to Xero.")
        all_headers = {
            "Authorization": f"Bearer {access_token}",
            "Xero-tenant-id": tenant_id,
            "Accept": "application/json",
            **(headers or {}),
        }
        response = httpx.request(
            method, url, params=params, json=json, headers=all_headers, timeout=30
        )
        if response.status_code != 401:
            break
        rejected = access_token

    if response.status_code == 429:  # too many requests
        seconds = response.headers.get("Retry-After", "60")
        raise HTTPException(503, f"Xero is busy. Please try again in {seconds} seconds.")
    return response


def read_from_xero(url, tenant_id, params=None):
    """Sends a GET request to the Xero API and returns the JSON."""
    try:
        response = request_xero("GET", url, tenant_id, params=params)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPError:
        raise HTTPException(502, "Could not read from Xero. Please try again.")


def error_messages(response):
    """Returns what Xero says is wrong."""
    try:
        data = response.json()
        messages = [
            error["Message"]
            for element in data.get("Elements", [])
            for error in element.get("ValidationErrors", [])
        ]
        return messages or [data.get("Message") or data.get("Detail") or response.text]
    except ValueError:  # the answer is not JSON
        return [response.text]


def write_to_xero(url, tenant_id, body, params=None, idempotency_key=None):
    """Sends a POST request to the Xero API and returns the JSON, amounts as Decimal."""
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
    try:
        response = request_xero("POST", url, tenant_id, params, body, headers)
        if response.status_code == 400:
            raise HTTPException(422, {
                "message": "Xero did not accept the data.",
                "errors": error_messages(response),
            })
        response.raise_for_status()
        return response.json(parse_float=Decimal)
    except httpx.HTTPError:
        raise HTTPException(502, "Could not send to Xero. Please try again.")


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
        if response.status_code == 401:
            # The token may have stopped working early: refresh and try once more
            access_token = get_access_token(rejected=access_token)
            if access_token is None:
                return None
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
        return '<p>Not connected</p> <a href="/xero/connect">Connect to Xero</a>'
    return f"""
        <p>Connected to {html.escape(organisation)}</p>
        <p><a href="/docs">Suppliers and accounts (API)</a></p>
        <p><a href="/invoices">Invoices</a></p>
        <form method="post" action="/xero/disconnect"><button>Disconnect</button></form>
    """


@router.get("/xero/connect")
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


@router.get("/xero/status")
def xero_status():
    organisation = get_organisation()  # also checks with Xero
    return {"connected": organisation is not None, "organisation": organisation}


@router.get("/xero/callback")
def callback(request: Request, code: str = "", state: str = ""):
    if not state or state != request.cookies.get("state"):
        return HTMLResponse("Wrong state. <a href='/'>Try again</a>", status_code=400)
    if not code:
        return RedirectResponse("/", status_code=303)  # the user pressed Cancel

    try:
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
        organisation = max(response.json(), key=lambda c: c.get("updatedDateUtc", ""))
    except httpx.HTTPError:
        raise HTTPException(502, "Could not connect to Xero. Please try again.")

    save_connection(XeroConnection(
        id=1,
        tenant_id=organisation["tenantId"],
        tenant_name=organisation["tenantName"],
        access_token=encrypt(tokens["access_token"]),
        refresh_token=encrypt(tokens["refresh_token"]),
        expires_at=expiry_time(tokens),
    ))
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie("state")  # each state works only once
    return response


@router.post("/xero/disconnect")
def disconnect():
    row = get_connection()
    if row:
        # Revoking the token also removes the connection on Xero's side
        try:
            response = httpx.post(
                REVOKE_URL,
                data={"token": decrypt(row.refresh_token)},
                auth=(CLIENT_ID, CLIENT_SECRET),
            )
            response.raise_for_status()
        except httpx.HTTPError:
            raise HTTPException(502, "Could not disconnect from Xero. Please try again.")
        delete_connection()
    return RedirectResponse("/", status_code=303)
