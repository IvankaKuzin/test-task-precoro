"""A small stateful stand-in for Xero, served over real HTTP on localhost.

Because it is a real server, the tests work whichever HTTP or OAuth library the app uses.
"""
import base64
import copy
import json
import secrets
import threading
import time
import uuid
import re
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

CLIENT_ID = "test-client-id"
CLIENT_SECRET = "test-client-secret-DO-NOT-LOG-7f3a9c"
ORG_NAME = "Demo Company (UA)"
TENANT_ID = "tenant-1"
API = "/api.xro/2.0/"


def guid(label):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, label))


def _where(rows, expression):
    """Only Field=="value" clauses joined by && or AND. Anything else is a 400."""
    for clause in re.split(r"\s*(?:&&|\bAND\b)\s*", expression):
        match = re.fullmatch(r'(\w+)\s*==\s*"([^"]*)"', clause.strip())
        if not match:
            return None
        rows = [r for r in rows if str(r.get(match[1])) == match[2]]
    return rows


class FakeXero:
    def __init__(self):
        self.lock = threading.RLock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.reset()

    def reset(self):
        with self.lock:
            self.codes = {}                  # code -> redirect_uri
            self.access_tokens = set()
            self.refresh_tokens = set()
            self.issued = []                 # every token ever issued
            self.connections = {}            # connection id -> dict
            self.requests = []               # (method, path, form)
            self.expires_in = 1800
            self.refresh_delay = 0.0
            self.fail = {}                   # "token" | "connections" | "revoke" |
                                             # "contacts" | "accounts" | "invoices" -> status
            self.bills = {}                  # InvoiceID -> stored invoice, amounts as Decimal
            self.writes = []                 # (method, resource) of every POST/PUT to the API
            self.idempotency = {}            # Idempotency-Key -> (request, status, body)
            self.currencies = {"USD", "EUR"}  # enabled in the organisation, first is base
            self.total_adjustment = Decimal("0")  # makes Xero's total differ from the lines
            self.lose_response = False       # next write is applied, but answered with a 500
            self.contacts = {}               # ContactID -> dict
            self.accounts = {}               # AccountID -> dict
            self.api_requests = []           # (resource, query)
            self.api_delay = 0.0

    # ---- controls used by tests ----
    def new_code(self, redirect_uri):
        code = "code-" + secrets.token_urlsafe(16)
        self.codes[code] = redirect_uri
        return code

    def expire_access_tokens(self):
        with self.lock:
            self.access_tokens.clear()

    def revoke_everything(self):
        """What happens when the user removes the app inside Xero, or the grant lapses."""
        with self.lock:
            self.access_tokens.clear()
            self.refresh_tokens.clear()
            self.connections.clear()

    def add_contact(self, name, **fields):
        contact_id = guid(f"contact-{len(self.contacts)}")
        self.contacts[contact_id] = {"ContactID": contact_id, "Name": name,
                                     "ContactStatus": "ACTIVE", "IsSupplier": False, **fields}
        return contact_id

    def add_account(self, code, name, cls="EXPENSE", status="ACTIVE", type_=None):
        account_id = guid(f"account-{len(self.accounts)}")
        self.accounts[account_id] = {"AccountID": account_id, "Code": code, "Name": name,
                                     "Class": cls, "Status": status, "Type": type_ or cls}
        return account_id

    def calls(self, method, prefix, grant=None):
        return [r for r in self.requests
                if r[0] == method and r[1].startswith(prefix)
                and (grant is None or r[2].get("grant_type") == grant)]

    # ---- server behaviour ----
    def _issue(self):
        access = "at-" + secrets.token_urlsafe(32)
        refresh = "rt-" + secrets.token_urlsafe(32)
        self.access_tokens.add(access)
        self.refresh_tokens.add(refresh)
        self.issued += [access, refresh]
        return {"access_token": access, "refresh_token": refresh, "token_type": "Bearer",
                "expires_in": self.expires_in,
                "scope": "offline_access accounting.settings.read accounting.contacts.read "
                         "accounting.invoices"}

    @staticmethod
    def _client_ok(headers, form):
        expected = "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
        return (headers.get("Authorization") == expected
                or (form.get("client_id") == CLIENT_ID
                    and form.get("client_secret") == CLIENT_SECRET))

    def _api(self, method, resource, query, headers, payload=None):
        """Invoices, plus GET Contacts and GET Accounts. Empty fields are left out of the response."""
        with self.lock:
            self.api_requests.append((resource, query))
            if method in ("POST", "PUT"):
                self.writes.append((method, resource))
        time.sleep(self.api_delay)
        with self.lock:
            key, _, item_id = resource.lower().partition("/")
            if key in self.fail:
                return self.fail[key], {"Title": "unavailable"}
            token = headers.get("Authorization", "").removeprefix("Bearer ")
            if token not in self.access_tokens:
                return 401, {"Title": "Unauthorized"}
            tenants = {c["tenantId"] for c in self.connections.values()}
            if headers.get("xero-tenant-id") not in tenants:
                return 403, {"Title": "Forbidden"}
            if key == "invoices":
                return self._invoices(method, item_id, query, headers, payload)
            if method != "GET" or item_id or key not in ("contacts", "accounts"):
                return 404, None
            rows = list((self.contacts if key == "contacts" else self.accounts).values())
            if key == "contacts":
                if "IDs" in query:
                    wanted = {i.strip().lower() for i in query["IDs"].split(",")}
                    rows = [r for r in rows if r["ContactID"] in wanted]
                if query.get("includeArchived", "").lower() != "true":
                    rows = [r for r in rows if r["ContactStatus"] != "ARCHIVED"]
            if "where" in query:
                rows = _where(rows, query["where"])
                if rows is None:
                    return 400, {"Title": "where clause not supported by the fake"}
            body = {}
            if key == "contacts" and "page" in query:
                page = int(query["page"])
                size = min(max(int(query.get("pageSize", 100)), 1), 1000)
                body["pagination"] = {"page": page, "pageSize": size, "itemCount": len(rows),
                                      "pageCount": -(-len(rows) // size)}
                rows = rows[(page - 1) * size:page * size]
            body["Contacts" if key == "contacts" else "Accounts"] = [
                {k: v for k, v in r.items() if v not in (None, "")} for r in rows]
            return 200, body

    # ---- invoices ----
    def _invoices(self, method, item_id, query, headers, payload):
        if method == "GET":
            rows = list(self.bills.values())
            if item_id:
                rows = [r for r in rows if r["InvoiceID"] == item_id]
                if not rows:
                    return 404, None
            for name, field in (("IDs", "InvoiceID"), ("InvoiceNumbers", "InvoiceNumber"),
                                ("Statuses", "Status")):
                if name in query:
                    wanted = set(query[name].split(","))
                    rows = [r for r in rows if r.get(field) in wanted]
            if "ContactIDs" in query:
                wanted = set(query["ContactIDs"].lower().split(","))
                rows = [r for r in rows if r["Contact"]["ContactID"] in wanted]
            if "where" in query:
                rows = _where(rows, query["where"])
                if rows is None:
                    return 400, {"Title": "where clause not supported by the fake"}
            return 200, {"Invoices": [self._view(r) for r in rows]}
        if method not in ("POST", "PUT"):
            return 404, None
        if payload is None:
            return 400, {"Title": "the fake accepts JSON bodies only"}
        docs = payload.get("Invoices", [payload]) if isinstance(payload, dict) else payload
        if len(docs) != 1:
            return 400, {"Title": "the fake accepts one invoice per request"}
        key = headers.get("Idempotency-Key")
        request = (method, item_id, repr(payload))
        if key in self.idempotency:
            first, status, body = self.idempotency[key]
            if first != request:
                return 400, {"Title": "Idempotency-Key reused for a different request"}
            return status, body
        bill, errors = self._build(method, item_id, docs[0], query)
        if errors:
            problems = [{"Message": message} for message in errors]
            if query.get("summarizeErrors", "").lower() == "false":
                return 200, {"Invoices": [{"HasErrors": True, "StatusAttributeString": "ERROR",
                                           "ValidationErrors": problems}]}
            return 400, {"ErrorNumber": 10, "Type": "ValidationException",
                         "Message": "A validation exception occurred",
                         "Elements": [{"ValidationErrors": problems}]}
        self.bills[bill["InvoiceID"]] = bill
        answer = 200, {"Invoices": [self._view(bill)]}
        if key:
            self.idempotency[key] = (request, *answer)
        if self.lose_response:
            self.lose_response = False
            return 500, {"Title": "response lost"}
        return answer

    def _build(self, method, item_id, doc, query):
        """The invoice as it would be stored, or a list of validation errors."""
        invoice_id = (item_id or doc.get("InvoiceID") or "").lower()
        if invoice_id and (method == "PUT" or invoice_id not in self.bills):
            return None, ["Invoice cannot be created or found with this InvoiceID"]
        bill = copy.deepcopy(self.bills.get(invoice_id, {}))
        if bill.get("Status") in ("PAID", "VOIDED", "DELETED"):
            return None, ["Invoice not of valid status for modification"]
        bill.update({k: v for k, v in doc.items() if k != "LineItems"})
        bill["InvoiceID"] = invoice_id or str(uuid.uuid4())
        bill.setdefault("Status", "DRAFT")
        bill.setdefault("LineAmountTypes", "Exclusive")   # Xero's default
        bill.setdefault("CurrencyCode", "USD")
        errors = []
        if bill.get("Type") not in ("ACCPAY", "ACCREC"):
            errors.append("Type is required")
        contact_id = str((bill.get("Contact") or {}).get("ContactID", "")).lower()
        contact = self.contacts.get(contact_id)
        if not contact or contact["ContactStatus"] != "ACTIVE":
            errors.append("An active contact with this ContactID is required")
        bill["Contact"] = {"ContactID": contact_id}
        if bill["CurrencyCode"] not in self.currencies:
            errors.append("Organisation is not subscribed to this currency")
        approved = bill["Status"] == "AUTHORISED"
        for field in ("Date", "DueDate"):
            if bill.get(field):
                bill[field] = str(bill[field])[:10]
            elif approved:
                errors.append(f"{field} is required")
        if "LineItems" in doc:                  # an update replaces the whole list
            places = Decimal("0.0001" if query.get("unitdp") == "4" else "0.01")
            lines = []
            for sent in doc["LineItems"]:
                line = dict(sent)
                line["Quantity"] = Decimal(str(line.get("Quantity", 1))).quantize(
                    Decimal("0.0001"), ROUND_HALF_UP)
                line["UnitAmount"] = Decimal(str(line.get("UnitAmount", 0))).quantize(
                    places, ROUND_HALF_UP)
                amount = (line["Quantity"] * line["UnitAmount"]).quantize(
                    Decimal("0.01"), ROUND_HALF_UP)
                if "LineAmount" in line and abs(Decimal(str(line["LineAmount"])) - amount) > \
                        Decimal("0.01"):
                    errors.append("The line total does not match the expected line total")
                line["LineAmount"] = amount
                account_id = str(line.get("AccountID") or line.get("AccountId") or "").lower()
                if not account_id and line.get("AccountCode"):
                    account_id = next((a["AccountID"] for a in self.accounts.values()
                                       if a["Code"] == line["AccountCode"]
                                       and a["Status"] == "ACTIVE"), "")
                account = self.accounts.get(account_id)
                if approved and (not account or account["Status"] != "ACTIVE"):
                    errors.append("An active account is required on every line")
                line["AccountID"] = account_id
                line.setdefault("LineItemID", str(uuid.uuid4()))
                lines.append(line)
            bill["LineItems"] = lines
        if approved and not bill.get("LineItems"):
            errors.append("At least one line item is required")
        kind = bill["LineAmountTypes"]
        subtotal = tax = Decimal("0.00")
        for line in bill.get("LineItems", []):
            # Accounts carry a 20% default tax rate, applied unless the request says otherwise.
            rate = Decimal("0") if kind == "NoTax" or line.get("TaxType") == "NONE" \
                else Decimal("0.2")
            line["TaxAmount"] = (line["LineAmount"] * rate / (1 + rate if kind == "Inclusive"
                                 else 1)).quantize(Decimal("0.01"), ROUND_HALF_UP)
            subtotal += line["LineAmount"]
            tax += line["TaxAmount"]
        total = subtotal + (0 if kind == "Inclusive" else tax) + self.total_adjustment
        bill.update(SubTotal=subtotal, TotalTax=tax, Total=total)
        return bill, errors

    @staticmethod
    def _view(bill):
        view = copy.deepcopy(bill)
        for field in ("Date", "DueDate"):
            if view.get(field):
                day = datetime.fromisoformat(view[field]).replace(tzinfo=timezone.utc)
                view[field + "String"] = view[field] + "T00:00:00"
                view[field] = f"/Date({int(day.timestamp() * 1000)}+0000)/"
        return view

    def handle(self, method, path, headers, form, query=None, payload=None):
        if path.startswith(API):
            with self.lock:
                self.requests.append((method, path, form))
            return self._api(method, path.removeprefix(API), query or {}, headers, payload)
        with self.lock:
            self.requests.append((method, path, form))
        if path == "/connect/token" and form.get("grant_type") == "refresh_token":
            time.sleep(self.refresh_delay)   # outside the lock, so refreshes can overlap
        with self.lock:
            if path == "/connect/token":
                return self._token(headers, form)
            if path == "/connect/revocation":
                if "revoke" in self.fail:
                    return self.fail["revoke"], {"error": "unavailable"}
                if not self._client_ok(headers, form):
                    return 401, {"error": "invalid_client"}
                if form.get("token") in self.refresh_tokens:
                    self.revoke_everything()
                return 200, None
            if path.startswith("/connections"):
                if "connections" in self.fail:
                    return self.fail["connections"], {"Title": "unavailable"}
                auth = headers.get("Authorization", "")
                if auth.removeprefix("Bearer ") not in self.access_tokens:
                    return 401, {"Title": "Unauthorized"}
                if method == "GET" and path == "/connections":
                    return 200, list(self.connections.values())
                if method == "DELETE":
                    found = self.connections.pop(path.rsplit("/", 1)[-1], None)
                    return (204, None) if found else (404, None)
            return 404, None

    def _token(self, headers, form):
        if "token" in self.fail:
            return self.fail["token"], {"error": "temporarily_unavailable"}
        if not self._client_ok(headers, form):
            return 401, {"error": "invalid_client"}
        if form.get("grant_type") == "authorization_code":
            redirect_uri = self.codes.pop(form.get("code"), None)   # single use
            if redirect_uri is None or redirect_uri != form.get("redirect_uri"):
                return 400, {"error": "invalid_grant"}
            self.connections["conn-1"] = {"id": "conn-1", "tenantId": TENANT_ID,
                                          "tenantType": "ORGANISATION", "tenantName": ORG_NAME}
            return 200, self._issue()
        if form.get("grant_type") == "refresh_token":
            # Deliberately stricter than Xero, which tolerates reuse for 30 minutes:
            # an app that fails to store the rotated token is caught immediately.
            if form.get("refresh_token") not in self.refresh_tokens:
                return 400, {"error": "invalid_grant"}
            self.refresh_tokens.remove(form["refresh_token"])
            return 200, self._issue()
        return 400, {"error": "unsupported_grant_type"}

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                payload, form = None, {}
                if "json" in (self.headers.get("Content-Type") or ""):
                    payload = json.loads(raw, parse_float=Decimal)
                else:
                    form = {k: v[0] for k, v in parse_qs(raw).items()}
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                status, body = fake.handle(self.command, url.path, self.headers, form, query,
                                           payload)
                data = b"" if body is None else json.dumps(body, default=float).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if status == 429:
                    self.send_header("Retry-After", "1")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = _serve

            def log_message(self, *args):    # keep the fake out of captured output
                pass

        return Handler
