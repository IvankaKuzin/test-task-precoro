"""The stored connection: connect, get a valid token, disconnect."""

from datetime import datetime, timedelta, timezone

from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db import XeroConnection
from app.xero import InvalidGrant, XeroAuth, XeroError


class NotConnected(Exception):
    pass


class Connection:
    # A session factory, not a session: new tokens are committed at once,
    # so a later error in the request can't lose them.
    def __init__(self, sessions: async_sessionmaker, xero: XeroAuth, key: str):
        self.sessions = sessions
        self.xero = xero
        self.fernet = Fernet(key)

    async def connect(self, code: str) -> None:
        tokens = await self.xero.token(
            grant_type="authorization_code",
            code=code,
            redirect_uri=self.xero.settings.xero_redirect_uri,
        )
        organisation = await self.xero.organisation(tokens["access_token"])
        row = XeroConnection(
            id=1,
            tenant_id=organisation["tenantId"],
            tenant_name=organisation["tenantName"],
        )
        self._set_tokens(row, tokens)
        async with self.sessions.begin() as session:
            await session.merge(row)

    async def get(self) -> XeroConnection | None:
        async with self.sessions() as session:
            row = await session.get(XeroConnection, 1)
        return row if row and row.refresh_token else None

    async def access_token(self) -> str:
        """A valid access token, refreshed if needed."""
        async with self.sessions.begin() as session:
            # The row lock makes parallel requests refresh only once.
            row = await session.get(XeroConnection, 1, with_for_update=True)
            if not row or not row.refresh_token:
                raise NotConnected
            if row.expires_at > datetime.now(timezone.utc) + timedelta(seconds=60):
                return self._decrypt(row.access_token)
            try:
                tokens = await self.xero.token(
                    grant_type="refresh_token",
                    refresh_token=self._decrypt(row.refresh_token),
                )
            except InvalidGrant:
                row.access_token = row.refresh_token = None
            else:
                self._set_tokens(row, tokens)
                return tokens["access_token"]
        raise NotConnected  # outside the block, so the cleared tokens are committed

    async def disconnect(self) -> None:
        async with self.sessions.begin() as session:
            row = await session.get(XeroConnection, 1, with_for_update=True)
            if not row or not row.refresh_token:
                return
            # If this raises, the tokens stay and the user can try again.
            await self.xero.revoke(self._decrypt(row.refresh_token))
            row.access_token = row.refresh_token = None

    def _set_tokens(self, row: XeroConnection, tokens: dict) -> None:
        row.access_token = self._encrypt(tokens["access_token"])
        row.refresh_token = self._encrypt(tokens["refresh_token"])
        row.expires_at = tokens["expires_at"]

    def _encrypt(self, value: str) -> str:
        return self.fernet.encrypt(value.encode()).decode()

    def _decrypt(self, value: str) -> str:
        return self.fernet.decrypt(value.encode()).decode()
