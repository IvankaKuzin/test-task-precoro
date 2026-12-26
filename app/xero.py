"""Everything about connecting to Xero."""

import html
import secrets
import threading
import time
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

# Xero's limits: 5 calls at a time, 60 a minute and a daily one, per organisation
CALL_SLOTS = threading.BoundedSemaphore(5)
RETRY_WAITS = (1, 2, 4)  # seconds, when Xero does not answer or fails for a moment
RATE_LIMIT_TRIES = 5
MAX_RATE_LIMIT_WAIT = 90  # the minute limit fits, the daily limit (hours) does not

router = APIRouter()


class XeroError(HTTPException):
    """A call to Xero that did not work.

    errors: Xero's own messages, or what happened if there are none.
    maybe_done: Xero may have saved the data all the same.
    xero_status: the status Xero answered with, None if it did not answer.
    """

    def __init__(self, status_code, message, errors, maybe_done=False, xero_status=None):
        super().__init__(status_code, {"message": message, "errors": errors})
        self.errors = errors
        self.maybe_done = maybe_done
        self.xero_status = xero_status


def encrypt(text):
    return fernet.encrypt(text.encode()).decode()


def decrypt(text):
    return fernet.decrypt(text.encode()).decode()


def retry_after(response):
    """Returns how many seconds Xero asks us to wait."""
    try:
        return max(int(response.headers.get("Retry-After", "60")), 1)
    except ValueError:
        return 60


def send(method, url, **kwargs):
    """Sends a request, waiting and retrying when that can help.

    Returns the last response, and whether an earlier try was left without a
    clear answer. Raises httpx.TransportError if Xero never answered.
    Only use it for requests that are safe to repeat.
    """
    # Xero keeps the answer to an Idempotency-Key, so repeating a 500 is useless
    retry_statuses = {502, 503, 504}
    if "Idempotency-Key" not in kwargs.get("headers", {}):
        retry_statuses.add(500)

    failures, limited, unsure = 0, 0, False
    while True:
        try:
            with CALL_SLOTS:
                response = httpx.request(method, url, timeout=30, **kwargs)
        except httpx.TransportError:
            if failures == len(RETRY_WAITS):
                raise
            wait, unsure = RETRY_WAITS[failures], True
            failures += 1
        else:
            if response.status_code == 429:  # too many requests, nothing was done
                limited += 1
                wait = retry_after(response)
                if limited == RATE_LIMIT_TRIES or wait > MAX_RATE_LIMIT_WAIT:
                    return response, unsure
            elif response.status_code in retry_statuses and failures < len(RETRY_WAITS):
                wait, unsure = RETRY_WAITS[failures], True
                failures += 1
            else:
                return response, unsure
        time.sleep(wait)  # outside CALL_SLOTS, so others are not blocked


def ask_for_tokens(data):
    # safe to repeat: Xero accepts a used refresh token for another 30 minutes
    response, _ = send("POST", TOKEN_URL, data=data, auth=(CLIENT_ID, CLIENT_SECRET))
    return response


def get_connections(access_token):
    headers = {"Authorization": f"Bearer {access_token}"}
    return httpx.request("GET", CONNECTIONS_URL, headers=headers, timeout=30)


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
    """Sends a request to the Xero API and returns the successful response.

    Raises XeroError for anything else.
    """
    rejected = None
    for _ in range(2):  # the second try is with a new token
        try:
            access_token = get_access_token(rejected=rejected)
        except httpx.HTTPError:
            raise XeroError(502, "Could not reach Xero. Please try again.",
                            ["Xero did not renew the access token."])
        if access_token is None:
            raise HTTPException(409, "Not connected to Xero.")
        all_headers = {
            "Authorization": f"Bearer {access_token}",
            "Xero-tenant-id": tenant_id,
            "Accept": "application/json",
            **(headers or {}),
        }
        try:
            response, unsure = send(method, url, params=params, json=json, headers=all_headers)
        except httpx.TransportError:
            raise XeroError(502, "Could not reach Xero. Please try again.",
                            ["Xero did not answer."], maybe_done=True)
        if response.status_code != 401:
            break
        rejected = access_token

    status = response.status_code
    if response.is_success:
        return response
    if status == 429:
        seconds = retry_after(response)
        message = f"Xero is busy. Please try again in {seconds} seconds."
        raise XeroError(503, message, [message], maybe_done=unsure, xero_status=status)
    if status >= 500:
        raise XeroError(502, "Xero has a problem. Please try again.", error_messages(response),
                        maybe_done=True, xero_status=status)
    raise XeroError(
        422 if status == 400 else 502,
        "Xero did not accept the data." if status == 400 else "Xero refused the request.",
        error_messages(response),
        maybe_done=unsure and status != 400,
        xero_status=status,
    )


def read_json(response, **options):
    try:
        return response.json(**options)
    except ValueError:
        raise XeroError(502, "Xero sent an unreadable answer. Please try again.",
                        ["Xero's answer was not JSON."], maybe_done=True)


def read_from_xero(url, tenant_id, params=None):
    """Sends a GET request to the Xero API and returns the JSON."""
    return read_json(request_xero("GET", url, tenant_id, params=params))


def error_messages(response):
    """Returns what Xero says is wrong."""
    fallback = response.text or f"Xero answered {response.status_code}."
    try:
        data = response.json()
        messages = [
            error["Message"]
            for element in data.get("Elements", [])
            for error in element.get("ValidationErrors", [])
        ]
        return messages or [data.get("Message") or data.get("Detail") or fallback]
    except (ValueError, AttributeError):  # not JSON, or not an object
        return [fallback]


def write_to_xero(url, tenant_id, body, idempotency_key, params=None):
    """Sends a POST request to the Xero API and returns the JSON, amounts as Decimal."""
    headers = {"Idempotency-Key": idempotency_key}
    response = request_xero("POST", url, tenant_id, params, body, headers)
    return read_json(response, parse_float=Decimal)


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
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        response, _ = send("GET", CONNECTIONS_URL, headers=headers)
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
            response, _ = send(
                "POST",
                REVOKE_URL,
                data={"token": decrypt(row.refresh_token)},
                auth=(CLIENT_ID, CLIENT_SECRET),
            )
            response.raise_for_status()
        except httpx.HTTPError:
            raise HTTPException(502, "Could not disconnect from Xero. Please try again.")
        delete_connection()
    return RedirectResponse("/", status_code=303)
