"""Fixtures. If your app differs from the assumed contract, edit the ADAPT block only."""
import importlib
import os
import sys
import threading
from urllib.parse import parse_qs, urlsplit

import psycopg
import pytest
from psycopg import sql
from fastapi.testclient import TestClient

from fake_xero import CLIENT_ID, CLIENT_SECRET, FakeXero

# ---------------- ADAPT ----------------
APP_FACTORY = "app.main:create_app"
CONNECT, CALLBACK = "/xero/connect", "/xero/callback"
STATUS, DISCONNECT = "/xero/status", "/xero/disconnect"
CONTACTS = "/suppliers/contacts"             # GET ?page=N
SUPPLIER_IMPORT = "/suppliers/import"        # POST {"contact_ids": [...]}
SUPPLIER_REFRESH = "/suppliers/refresh"      # POST
SUPPLIERS = "/suppliers"                     # GET
ACCOUNT_IMPORT = "/accounts/import"          # POST
OPTIONS = "/custom-fields/12/options"        # GET
INVOICE_SEND = "/invoices/send"              # POST, body is the Precoro document
BASE_URL = "https://testserver"              # https, so Secure cookies are sent back
REDIRECT_URI = BASE_URL + CALLBACK


def app_env(xero_url, database_url):
    return {
        "XERO_CLIENT_ID": CLIENT_ID,
        "XERO_CLIENT_SECRET": CLIENT_SECRET,
        "XERO_REDIRECT_URI": REDIRECT_URI,
        "XERO_AUTHORIZE_URL": xero_url + "/identity/connect/authorize",
        "XERO_TOKEN_URL": xero_url + "/connect/token",
        "XERO_REVOKE_URL": xero_url + "/connect/revocation",
        "XERO_CONNECTIONS_URL": xero_url + "/connections",
        "XERO_API_URL": xero_url + "/api.xro/2.0",
        "DATABASE_URL": database_url,
        # Needed only if you encrypt tokens or sign cookies. A throwaway test value.
        "TOKEN_ENCRYPTION_KEY": "dGVzdC1vbmx5LWtleS10ZXN0LW9ubHkta2V5LTAwMDA=",
    }


def prepare_database(database_url):
    """Run migrations here if the app does not create its tables at startup."""
    from alembic import command
    from alembic.config import Config
    command.upgrade(Config("alembic.ini"), "head")


# Response shapes. Each helper returns what the tests read; map your fields here.
def contacts_page(client, page=1):
    """-> ([{contact_id, name, imported}], has_more)"""
    response = client.get(CONTACTS, params={"page": page})
    assert response.status_code == 200, response.text
    body = response.json()
    return body["contacts"], body["has_more"]


def import_suppliers(client, contact_ids):
    """-> [{contact_id, status}], status "imported" or "already_imported" (or other)"""
    response = client.post(SUPPLIER_IMPORT, json={"contact_ids": list(contact_ids)})
    assert response.status_code == 200, response.text
    return response.json()["results"]


def suppliers(client):
    """-> [{id, contact_id, name, email, tax_number, currency}], all of them"""
    response = client.get(SUPPLIERS)
    assert response.status_code == 200, response.text
    return response.json()


def options(client):
    """-> [{id, account_id, code, name}], all options of field 12"""
    response = client.get(OPTIONS)
    assert response.status_code == 200, response.text
    return response.json()


def send_invoice(client, document):
    """-> {bill_id, action: "created" | "updated", total, difference}
    total is Xero's; difference is Xero's total minus Precoro's sum. Both are exact strings."""
    response = client.post(INVOICE_SEND, json=document)
    assert response.status_code == 200, response.text
    return response.json()


def missing(response):
    """What a refused send names as not imported.
    Assumed body: {"missing": [{"type": "supplier", "supplier_id": 9},
                               {"type": "account", "item_id": 502, "option_id": 9}]}
    -> {("supplier", 9), ("account", 502, 9)}"""
    return {("supplier", m["supplier_id"]) if m["type"] == "supplier"
            else ("account", m["item_id"], m["option_id"])
            for m in response.json()["missing"]}
# ---------------------------------------


@pytest.fixture(scope="session")
def database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.exit("Set TEST_DATABASE_URL to a disposable Postgres database", 2)
    if "test" not in urlsplit(url).path:
        pytest.exit("Refusing to wipe a database without 'test' in its name", 2)
    return url


@pytest.fixture(scope="session")
def _xero_server():
    fake = FakeXero()
    threading.Thread(target=fake.server.serve_forever, daemon=True).start()
    yield fake
    fake.server.shutdown()


@pytest.fixture
def xero(_xero_server):
    _xero_server.reset()
    return _xero_server


@pytest.fixture
def make_client(monkeypatch, xero, database_url):
    """Each call starts a fresh app instance, like a process restart."""
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute("SET lock_timeout = '5s'")
        db.execute("DROP SCHEMA public CASCADE")
        db.execute("CREATE SCHEMA public")
    for key, value in app_env(xero.url, database_url).items():
        monkeypatch.setenv(key, value)
    prepare_database(database_url)
    opened = []

    def make():
        module_name, factory_name = APP_FACTORY.split(":")
        package = module_name.split(".")[0]
        for name in list(sys.modules):       # drop any in-memory state
            if name == package or name.startswith(package + "."):
                del sys.modules[name]
        app = getattr(importlib.import_module(module_name), factory_name)()
        client = TestClient(app, base_url=BASE_URL, follow_redirects=False)
        client.__enter__()
        opened.append(client)
        return client

    yield make
    for client in reversed(opened):
        client.__exit__(None, None, None)


@pytest.fixture
def client(make_client):
    return make_client()


def start(client):
    """Follow the connect link and return the authorize URL's parts."""
    response = client.get(CONNECT)
    assert response.status_code in (302, 303, 307)
    url = urlsplit(response.headers["location"])
    return url, {k: v[0] for k, v in parse_qs(url.query).items()}


def connect(client, xero):
    _, query = start(client)
    code = xero.new_code(query["redirect_uri"])
    response = client.get(CALLBACK, params={"code": code, "state": query["state"]})
    assert response.status_code in (200, 302, 303), response.text
    return code, query["state"]


def status(client):
    response = client.get(STATUS)
    assert response.status_code == 200, response.text
    return response.json()


def refresh_suppliers(client):
    response = client.post(SUPPLIER_REFRESH)
    assert response.status_code == 200, response.text


def import_accounts(client):
    response = client.post(ACCOUNT_IMPORT)
    assert response.status_code == 200, response.text


@pytest.fixture
def connected(client, xero):
    connect(client, xero)
    return client


def linked_in_postgres(database_url, own_id, xero_id):
    """True if some row, in any table, holds both IDs. Assumes nothing about the schema."""
    with psycopg.connect(database_url) as db:
        tables = db.execute("SELECT schemaname, tablename FROM pg_tables WHERE schemaname "
                            "NOT IN ('pg_catalog', 'information_schema')").fetchall()
        for schema, table in tables:
            query = sql.SQL("SELECT to_jsonb(t) FROM {} t").format(sql.Identifier(schema, table))
            for (row,) in db.execute(query):
                values = {str(v).lower() for v in row.values()}
                if {str(own_id).lower(), str(xero_id).lower()} <= values:
                    return True
    return False
