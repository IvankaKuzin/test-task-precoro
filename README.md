# Precoro → Xero integration

A FastAPI service that connects to a Xero organisation, imports suppliers and expense accounts, and sends Precoro invoices to Xero as bills.

**Stack:** Python 3.13, FastAPI, SQLAlchemy, Alembic, PostgreSQL 18, httpx.

## Features

- OAuth 2.0 connection with automatic token refresh. Tokens are encrypted in the database.
- Import of active Xero contacts as suppliers, and refresh of their details.
- Import of active expense accounts as options of the Chart of accounts field (ID 12).
- Sending invoices as `AUTHORISED` bills without tax. Sending again updates the same bill.
- Integration status and attempt history for every invoice.

## Setup

1. Create a web app in the [Xero developer portal](https://developer.xero.com/) with the redirect URI `http://localhost:8000/xero/callback`.
2. Generate an encryption key:

   ```bash
   python -c "import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
   ```

3. Create `.env` in the project root. Never commit it.

   ```ini
   XERO_CLIENT_ID=your-client-id
   XERO_CLIENT_SECRET=your-client-secret
   XERO_REDIRECT_URI=http://localhost:8000/xero/callback
   XERO_AUTHORIZE_URL=https://login.xero.com/identity/connect/authorize
   XERO_TOKEN_URL=https://identity.xero.com/connect/token
   XERO_REVOKE_URL=https://identity.xero.com/connect/revocation
   XERO_CONNECTIONS_URL=https://api.xero.com/connections
   TOKEN_ENCRYPTION_KEY=the-generated-key

   POSTGRES_USER=app
   POSTGRES_PASSWORD=change-me
   POSTGRES_DB=app
   DATABASE_URL=postgresql+psycopg://app:change-me@localhost:5432/app
   ```

4. Start the app. Migrations run automatically.

   ```bash
   docker compose up --build
   ```

Open http://localhost:8000 and connect to Xero. API docs are at http://localhost:8000/docs.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Home page |
| GET | `/xero/connect` | Start connecting |
| GET | `/xero/callback` | OAuth callback |
| GET | `/xero/status` | Connection status |
| POST | `/xero/disconnect` | Disconnect |
| GET | `/suppliers/contacts?page=1` | Xero contacts, paged |
| POST | `/suppliers/import` | Import `{"contact_ids": [...]}` |
| POST | `/suppliers/refresh` | Update imported suppliers |
| GET | `/suppliers` | Imported suppliers |
| POST | `/accounts/import` | Import expense accounts |
| GET | `/custom-fields/12/options` | Account options |
| GET | `/invoices` | Page for sending an invoice |
| POST | `/invoices/send` | Send an invoice |
| GET | `/invoices/{id}/status` | Status and history |

## Invoice example

`supplier_id` and `option_id` are the app's own IDs, taken from the endpoints above.

```json
{
  "entity_type": "invoice",
  "id": 73015,
  "idn": "INV-2026-0042",
  "supplier_id": 1,
  "invoice_number": "PD-88213",
  "currency": "USD",
  "issue_date": "2026-12-01",
  "due_date": "2026-12-31",
  "url": "https://precoro.example/invoices/73015",
  "note": "Office refurbishment, December",
  "net_sum": "1287.50",
  "tax_sum": "0.00",
  "sum": "1287.50",
  "items": [
    {
      "id": 501,
      "name": "Ergonomic office chair",
      "description": "Model K2, black",
      "quantity": "5",
      "price": "189.90",
      "net_sum": "949.50",
      "custom_fields": [
        {
          "custom_field_id": 12,
          "option_id": 1
        }
      ]
    },
    {
      "id": 502,
      "name": "Printer paper A4",
      "description": "Box of 5 reams",
      "quantity": "8",
      "price": "32.25",
      "net_sum": "258.00",
      "custom_fields": [
        {
          "custom_field_id": 12,
          "option_id": 2
        }
      ]
    },
    {
      "id": 503,
      "name": "Delivery and assembly",
      "description": null,
      "quantity": "2.5",
      "price": "32.00",
      "net_sum": "80.00",
      "custom_fields": [
        {
          "custom_field_id": 12,
          "option_id": 1
        }
      ]
    }
  ]
}
```

The response has the action (`created` or `updated`), the Xero bill ID, and Xero's total compared with `sum`.

## Behaviour

**Status** is `integrated`, `failed` or `not_integrated`. The bill ID is kept after a later failure.

**Checks before sending:** if the supplier or an account is not imported, nothing is sent and every missing item is listed.

**Errors and retries:**

- On `429` the app waits as Xero asks (up to 90 seconds, 5 tries).
- Temporary server and network errors are retried.
- Validation errors are not retried. Xero's messages are returned and saved.
- Idempotency keys and a bill lookup protect against duplicates.

**Voided or deleted bills:** Xero cannot update them. The app refuses to send, so that a bill someone cancelled on purpose is not silently recreated. To create a new one, send with `?replace_voided=true`.

## Tests

The tests use a fake Xero server and need no Xero account.

**They erase the test database.** Its name must contain `test`.

```bash
pip install -r requirements.txt pytest
docker compose up -d db
docker compose exec db createdb -U app app_test
export TEST_DATABASE_URL=postgresql://app:change-me@localhost:5432/app_test
python -m pytest tests
```

## Project structure

```
app/
  main.py       application factory, shared objects
  deps.py       what endpoints get through Depends
  tokens.py     saved connection and token encryption
  xero_routes.py  connect and disconnect endpoints
  config.py     settings from environment
  db.py         models
  xero.py       OAuth and the Xero API client
  suppliers.py  contact import
  accounts.py   account import
  invoices.py   sending and status
alembic/        migrations
tests/          tests and fake Xero
```

## Known limitations

- One connected organisation at a time, and the app has no user authentication.
- An invoice without a `url` can overwrite another bill with the same number and supplier after an unclear failure.
- While a send is running, its status reads `failed`.

## Decisions

- Tokens are encrypted with Fernet. The key comes from the environment.
- A row lock makes sure only one request refreshes the tokens.
- Links are stored per Xero organisation, so changing organisation can't mix records.
- A session factory is injected, not one session, because a request uses several short transactions.
- A voided bill is recreated only with `replace_voided=true`.

## Questions I would have asked

- Should a voided bill be recreated automatically?
- What should happen to an imported account that is later archived in Xero?
- Should a total mismatch mark the invoice as failed?

## With more time

- User authentication.
- Sending in the background, with a "sending" status.
- A job that checks unfinished attempts.

## If the app crashes right after Xero creates the bill

The attempt is saved before the call, marked "maybe created", with the contact, number and URL. The next send looks for that bill in Xero and updates it instead of creating another. If the number or URL was changed in Xero in the meantime, the app may miss it.
