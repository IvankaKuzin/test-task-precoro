"""What the endpoints get through Depends."""

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import sessionmaker

from app.config import get_settings, Settings
from app.tokens import TokenStore
from app.xero import XeroClient


def get_sessions(request: Request) -> sessionmaker:
    # a factory, not one session: a request uses several short transactions
    return request.app.state.sessions


Config = Annotated[Settings, Depends(get_settings)]
Sessions = Annotated[sessionmaker, Depends(get_sessions)]


def get_token_store(request: Request, sessions: Sessions) -> TokenStore:
    return TokenStore(sessions, request.app.state.fernet)


Tokens = Annotated[TokenStore, Depends(get_token_store)]


def get_xero(request: Request, settings: Config, tokens: Tokens) -> XeroClient:
    return XeroClient(settings, tokens, request.app.state.xero_slots)


Xero = Annotated[XeroClient, Depends(get_xero)]
