"""The Xero client: OAuth tokens and API calls."""

import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
from fastapi import HTTPException

from app.config import Settings
from app.db import XeroConnection
from app.tokens import TokenStore

SCOPES = "offline_access accounting.invoices accounting.contacts.read accounting.settings.read"

# Xero's limits: 5 calls at a time, 60 a minute and a daily one, per organisation
CONCURRENT_CALLS = 5
RETRY_WAITS = (1, 2, 4)  # seconds, when Xero does not answer or fails for a moment
RATE_LIMIT_TRIES = 5
MAX_RATE_LIMIT_WAIT = 90  # the minute limit fits, the daily limit (hours) does not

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


def retry_after(response):
    """Returns how many seconds Xero asks us to wait."""
    try:
        return max(int(response.headers.get("Retry-After", "60")), 1)
    except ValueError:
        return 60


def expiry_time(tokens):
    return datetime.now(timezone.utc) + timedelta(seconds=tokens["expires_in"])


def read_json(response, **options):
    try:
        return response.json(**options)
    except ValueError:
        raise XeroError(502, "Xero sent an unreadable answer. Please try again.",
                        ["Xero's answer was not JSON."], maybe_done=True)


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


class XeroClient:
    def __init__(self, settings: Settings, tokens: TokenStore, slots):
        self.settings = settings
        self.tokens = tokens
        self.slots = slots  # shared by all requests, limits calls at a time

    def client_auth(self):
        return (self.settings.xero_client_id,
                self.settings.xero_client_secret.get_secret_value())

    def authorize_url(self, state):
        return str(httpx.URL(self.settings.xero_authorize_url, params={
            "response_type": "code",
            "client_id": self.settings.xero_client_id,
            "redirect_uri": self.settings.xero_redirect_uri,
            "scope": SCOPES,
            "state": state,
        }))

    def connect(self, code):
        """Exchanges the code for tokens and saves the connection."""
        response = self.ask_for_tokens({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.settings.xero_redirect_uri,
        })
        response.raise_for_status()
        tokens = response.json()

        # Find which organisation was connected (the newest one)
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        response, _ = self.send("GET", self.settings.xero_connections_url, headers=headers)
        response.raise_for_status()
        organisation = max(response.json(), key=lambda c: c.get("updatedDateUtc", ""))

        self.tokens.save(XeroConnection(
            id=1,
            tenant_id=organisation["tenantId"],
            tenant_name=organisation["tenantName"],
            access_token=self.tokens.encrypt(tokens["access_token"]),
            refresh_token=self.tokens.encrypt(tokens["refresh_token"]),
            expires_at=expiry_time(tokens),
        ))

    def disconnect(self):
        """Revoking the token also removes the connection on Xero's side."""
        row = self.tokens.connection()
        if row is None:
            return
        response, _ = self.send(
            "POST",
            self.settings.xero_revoke_url,
            data={"token": self.tokens.decrypt(row.refresh_token)},
            auth=self.client_auth(),
        )
        response.raise_for_status()
        self.tokens.delete()

    def send(self, method, url, **kwargs):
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
                with self.slots:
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
            time.sleep(wait)  # outside the slots, so others are not blocked

    def ask_for_tokens(self, data):
        # safe to repeat: Xero accepts a used refresh token for another 30 minutes
        response, _ = self.send("POST", self.settings.xero_token_url, data=data, auth=self.client_auth())
        return response


    def get_connections(self, access_token):
        headers = {"Authorization": f"Bearer {access_token}"}
        return httpx.request("GET", self.settings.xero_connections_url, headers=headers, timeout=30)

    def get_access_token(self, rejected=None):
        """Returns a working access token, or None if we are not connected.

        rejected: a token Xero answered 401 to, so it must be replaced.
        """
        with self.tokens.sessions.begin() as db:  # changes are saved at the end of this block
            # with_for_update: two requests can't refresh at the same time
            row = db.get(XeroConnection, 1, with_for_update=True)
            if row is None:
                return None

            current = self.tokens.decrypt(row.access_token)
            fresh = row.expires_at > datetime.now(timezone.utc) + timedelta(seconds=60)
            if fresh and current != rejected:
                return current

            # The access token is old or rejected, so get new tokens
            response = self.ask_for_tokens({
                "grant_type": "refresh_token",
                "refresh_token": self.tokens.decrypt(row.refresh_token),
            })
            if response.status_code == 400 and response.json().get("error") == "invalid_grant":
                db.delete(row)  # Xero does not accept us anymore
                return None
            response.raise_for_status()
            tokens = response.json()

            row.access_token = self.tokens.encrypt(tokens["access_token"])
            row.refresh_token = self.tokens.encrypt(tokens["refresh_token"])
            row.expires_at = expiry_time(tokens)
            return tokens["access_token"]

    def request_xero(self, method, url, tenant_id, params=None, json=None, headers=None):
        """Sends a request to the Xero API and returns the successful response.

        Raises XeroError for anything else.
        """
        rejected = None
        for _ in range(2):  # the second try is with a new token
            try:
                access_token = self.get_access_token(rejected=rejected)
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
                response, unsure = self.send(method, url, params=params, json=json, headers=all_headers)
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

    def read_from_xero(self, url, tenant_id, params=None):
        """Sends a GET request to the Xero API and returns the JSON."""
        return read_json(self.request_xero("GET", url, tenant_id, params=params))

    def write_to_xero(self, url, tenant_id, body, idempotency_key, params=None):
        """Sends a POST request to the Xero API and returns the JSON, amounts as Decimal."""
        headers = {"Idempotency-Key": idempotency_key}
        response = self.request_xero("POST", url, tenant_id, params, body, headers)
        return read_json(response, parse_float=Decimal)

    def get_organisation(self):
        """Returns the organisation name, or None if we are not connected."""
        row = self.tokens.connection()
        if row is None:
            return None

        try:
            access_token = self.get_access_token()
            if access_token is None:
                return None
            # Ask Xero: the user could have disconnected us on Xero's side
            response = self.get_connections(access_token)
            if response.status_code == 401:
                # The token may have stopped working early: refresh and try once more
                access_token = self.get_access_token(rejected=access_token)
                if access_token is None:
                    return None
                response = self.get_connections(access_token)
            if response.status_code != 401:
                response.raise_for_status()
                if any(c["tenantId"] == row.tenant_id for c in response.json()):
                    return row.tenant_name
        except httpx.HTTPError:
            return row.tenant_name  # Xero has a problem, but we are still connected

        self.tokens.delete()
        return None
