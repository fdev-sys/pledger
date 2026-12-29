# Pledger

Pledger is a Django-based personal accounting application that uses SQLite locally
and automatically switches to MySQL when hosted database variables are available.
It uses Django authentication, server-rendered HTML, exact decimal amounts, and a
responsive light/dark interface.

## Run Locally

```powershell
.venv\Scripts\python.exe manage.py migrate
.venv\Scripts\python.exe manage.py createsuperuser
.venv\Scripts\python.exe manage.py runserver
```

Open `http://127.0.0.1:8000/`. A normal account can also be created at `/signup/`.

## Features

- Per-user accounts, owners, groups, transactions, transfers, and attachments
- Username-based contacts with direct persistent messaging and per-message read state
- Session-authenticated WebSocket delivery with reconnect catch-up for direct messages
- Authenticated account sharing with attachment, subtransaction, and transaction-validation requests
- Set or edit a transaction or new transfer's date and time; leave it blank to use the current time
- View an account's deposits, withdrawals, and fees side by side and export its T-account as CSV
- Optionally reset an account at financial year-end with an automatic, recalculated closing entry
- Edit regular transactions and both sides of local transfers from transaction history
- Local transfers appear once in transaction history and exports while both account entries are retained
- Entity, liability, and representational Proxy accounts
- Active, archived, and all-record views
- Isolated project ledgers with opening funding, a project pool, dedicated sub-accounts, and internal transfers
- Subtransactions on regular deposits and withdrawals, with total allocation validation
- Simplified investment portfolios with balance accounts, signed adjustments, payouts, and return tracking
- Configurable frozen financial snapshots with previous-value comparisons and CSV export
- Profile icons, email/name settings, and secure password changes
- CSV exports

Ledger net adds the signed balances of Entity and Liability accounts; Proxy
accounts are excluded. Negative liability balances reduce the net value, while
positive balances increase it. Existing snapshots retain their original totals,
so comparisons across the liability calculation correction may include a
one-time difference.

## Legacy Data Import

Existing Flet/Pledger SQLite databases can be migrated without running the legacy
application:

```powershell
.venv\Scripts\python.exe manage.py import_legacy_sqlite "C:\path\to\accounts.db" username --clear
```

`--clear` replaces that Django user's current ledger. Omit it for an empty ledger.
The import validates SQLite integrity, runs atomically, and includes attachment
BLOBs. The source database remains unchanged.

## Tests

```powershell
.venv\Scripts\python.exe manage.py test ledger -v 2
```

## Financial Year-End Closing

Set the financial year-end month, day, and IANA timezone in Settings (defaults:
31 December, UTC). Enable the year-end reset on each account that needs it.
The first closing is at the next year-end; archived accounts continue to close.
Changing settings reschedules the next closing without changing earlier boundaries.
February 29 is not supported as a year-end date.

Each closing is a visible adjustment, including when the balance is already zero.
It is recalculated when earlier transactions or opening balances change. Closing
entries cannot be edited or deleted directly, and are included in deposit and
withdrawal totals. Existing financial snapshots remain frozen. The configured
timezone also applies to date/time input, display, filters, and CSV exports.

Due closings are caught up when the owner next uses the application. For timely
closings without user activity, configure the hosting scheduler to run regularly:

```sh
uv run python manage.py close_financial_years
```

## Account backup and restore

An authenticated user can download a flat-file ZIP archive from **Settings**.
The archive contains that user's profile preferences, owners/groups, accounts,
transactions, attachment data, projects, investments, snapshots and snapshot
templates. Passwords and API keys are not exported.

Restore requires the current password, replaces all current Pledger account data
atomically, and preserves the authenticated user's username, password, and API
keys. The archive can also be restored into another, newly created account: the
restored records become owned by the target account and the target credentials
remain unchanged. Archives are integrity-checked and signed.

## API reference

Base URL examples below use `https://pledger.example`; replace it with the
deployed Pledger origin. Use the API only over HTTPS.

### API-key management

Create and revoke API keys in **Settings**. Each key has a name and an expiry
time, and at most 20 keys can be active for an account. The complete key is shown
only once at creation time; Pledger stores only its SHA-256 hash. A key stops
authenticating after it expires or is revoked. Successful API requests update
the key's `last_used_at` value.

Send the key in every API request:

```http
Authorization: Bearer plg_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

For compatibility, backup endpoints also accept HTTP Basic authentication:

```http
Authorization: Basic base64(username:password)
```

All endpoints support the same Bearer authentication. No session cookies are
required. Missing, malformed, expired, revoked, or otherwise invalid credentials
return:

```http
HTTP/1.1 401 Unauthorized
WWW-Authenticate: Bearer realm="Pledger API", Basic realm="Pledger API"
Content-Type: application/json

{"error":"A valid Pledger API key or username and password is required."}
```

### Snapshots

Monetary values are returned as JSON strings to preserve exact decimal
precision. Timestamps use ISO 8601. Snapshot and entry IDs are only meaningful
within the current database. Names may repeat, so name-based results are ordered
by capture time descending. A snapshot is confirmed when it has a previous
snapshot and each non-zero ledger/investment difference is exactly justified.

#### List snapshots

```http
GET /api/snapshots/
```

Query parameters:

| Parameter | Default | Description |
| --- | --- | --- |
| `name` | omitted | Exact snapshot name, matched case-insensitively |
| `confirmed` | `false` | When `true`, return only confirmed snapshots |
| `limit` | `50` | Number of results; clamped to 1-100 |

Example:

```bash
curl --fail-with-body \
  -H "Authorization: Bearer $PLEDGER_API_KEY" \
  "https://pledger.example/api/snapshots/?name=Month%20end&confirmed=true&limit=10"
```

Successful response:

```json
{
  "count": 1,
  "snapshots": [
    {
      "id": 42,
      "name": "Month end",
      "captured_at": "2026-12-21T12:00:00+00:00",
      "confirmed": true,
      "notes": "December close",
      "previous_snapshot_id": 39,
      "ledger_net_value": "125000.00",
      "investment_value": "50000.00",
      "project_value": "10000.00",
      "net_position": "185000.00",
      "ledger_difference": "5000.00",
      "investment_difference": "2500.00",
      "net_difference": "7500.00"
    }
  ]
}
```

The list endpoint returns snapshot summaries, without entries or
justifications. A malformed `limit` returns `400`.

#### Latest confirmed snapshot by name

```http
GET /api/snapshots/latest-confirmed/?name=Month%20end
```

`name` is required and matched case-insensitively. The newest confirmed snapshot
with that exact name is returned with full entries and justifications.

```bash
curl --fail-with-body \
  -H "Authorization: Bearer $PLEDGER_API_KEY" \
  "https://pledger.example/api/snapshots/latest-confirmed/?name=Month%20end"
```

```javascript
const url = new URL(
  "/api/snapshots/latest-confirmed/",
  "https://pledger.example"
);
url.searchParams.set("name", "Month end");

const response = await fetch(url, {
  headers: {
    Authorization: `Bearer ${PLEDGER_API_KEY}`,
    Accept: "application/json",
  },
});
const snapshot = await response.json();
if (!response.ok) throw new Error(snapshot.error || `HTTP ${response.status}`);
```

The response contains all summary fields above plus:

```json
{
  "entries": [
    {
      "id": 101,
      "category": "ledger",
      "source_id": 7,
      "parent_name": "Household",
      "name": "Main bank",
      "reference": "BANK",
      "account_type": "Entity",
      "status": "Active",
      "current_value": "125000.00",
      "previous_value": "120000.00",
      "difference": "5000.00",
      "net_contribution": "125000.00",
      "total_payouts": "0.00",
      "simple_return": "0.00"
    }
  ],
  "justifications": [
    {
      "id": 9,
      "category": "ledger",
      "amount": "5000.00",
      "narration": "Transfer from December income",
      "created_at": "2026-12-21T12:05:00+00:00"
    }
  ]
}
```

Responses:

- `200`: confirmed snapshot returned
- `400`: `name` missing
- `404`: no confirmed snapshot has the requested name

#### Snapshot details

```http
GET /api/snapshots/{id}/
```

Returns the snapshot summary, entries, and justifications for that authenticated
user. It returns `404` if the ID does not exist or belongs to another user.
Snapshot detail does not require the snapshot to be confirmed.

```bash
curl --fail-with-body \
  -H "Authorization: Bearer $PLEDGER_API_KEY" \
  https://pledger.example/api/snapshots/42/
```

### Account backup

```http
GET /api/account/backup/
```

Downloads a signed ZIP archive as `application/zip`, with a
`Content-Disposition` attachment filename and `Cache-Control: private, no-store`.

```bash
curl --fail-with-body \
  -H "Authorization: Bearer $PLEDGER_API_KEY" \
  -OJ https://pledger.example/api/account/backup/
```

`ACCOUNT_BACKUP_MAX_BYTES` defaults to 250 MiB. Archives are signed using
`ACCOUNT_BACKUP_SECRET` (the Django `SECRET_KEY` by default). Keep that secret
stable to retain compatibility with existing backups.

### Account restore

```http
POST /api/account/restore/
Content-Type: multipart/form-data
```

Send one multipart field named `backup`:

```bash
curl --fail-with-body \
  -X POST \
  -H "Authorization: Bearer $PLEDGER_API_KEY" \
  -F "backup=@pledger-account.pledger.zip" \
  https://pledger.example/api/account/restore/
```

Successful response:

```json
{
  "restored": true,
  "record_count": 154,
  "captured_at": "2026-12-21T12:00:00+00:00"
}
```

Restore is destructive but atomic: the currently authenticated account's
Pledger data is replaced only after the archive validates. Invalid, tampered,
oversized, unsupported, or incorrectly signed archives return `400` and leave the
current data unchanged. The target account's username, password, and API keys
remain unchanged.

### Error responses and method handling

API validation errors use a JSON object:

```json
{"error": "Description of the validation failure."}
```

Common statuses:

| Status | Meaning |
| --- | --- |
| `200` | Request completed |
| `400` | Invalid request or invalid backup archive |
| `401` | Missing, expired, revoked, or invalid credentials |
| `404` | Snapshot not found or not visible to this account |
| `405` | Incorrect HTTP method |

## Hosting

Set `DJANGO_SECRET_KEY`, set `DJANGO_DEBUG=0`, and configure
`DJANGO_ALLOWED_HOSTS` as a comma-separated host list. Set
`DJANGO_CSRF_TRUSTED_ORIGINS` to the comma-separated HTTPS origins that may
submit forms, for example `https://pledger.wasmer.app`.

When `DB_HOST`, `DB_NAME`, and `DB_USERNAME` are available, Pledger automatically
uses Django's MySQL backend with UTF-8 (utf8mb4), persistent connections, and the
following injected values:

- `DB_HOST`
- `DB_PORT` (defaults to `3306`)
- `DB_NAME`
- `DB_USERNAME`
- `DB_PASSWORD`

The `MYSQL_*` equivalents (`MYSQL_HOST`, `MYSQL_PORT`, `MYSQL_DATABASE`,
`MYSQL_USER`, `MYSQL_PASSWORD`) are also accepted. If the required values are not
available, the application falls back to local `db.sqlite3`.

Direct messages use an in-memory Channels layer for local development and
single-process production. Set `CHANNEL_REDIS_URL` to a Redis connection URL
when multi-process production is available. Without Redis, keep production to
one application process; the browser also polls for missed messages every few
seconds when a WebSocket disconnects or a request reaches a different worker.

Use these deployment commands on a POSIX/Linux host:

```sh
# Build command
uv sync --frozen && uv run python manage.py collectstatic --noinput

# Start command
uv run python manage.py migrate && uv run uvicorn pledger_site.asgi:application --interface asgi3 --no-date-header --host 0.0.0.0 --port ${PORT:-8000}
```

The explicit ASGI interface avoids Uvicorn's WSGI compatibility adapter, while
`--no-date-header` avoids malformed generated date headers on Wasmer/WASI.
Pledger's production ASGI and WSGI entry points also run pending migrations during
startup, so a deployment cannot serve new routes against an old schema. Set
`DJANGO_RUN_MIGRATIONS_ON_STARTUP=0` only when migrations are handled by a separate
release job. For local Windows usage, replace the start command with
`.venv\Scripts\python.exe manage.py runserver`.

Use HTTPS and keep `DB_*` values in the hosting platform's secret environment
settings. They are never read from browser-side code.


## Archived Flet Implementation [Now removed]

The retired Flet source, generated Flutter/Flet build, and original Flet tests are
preserved under [legacy/flet](legacy/flet). They are no longer part of the active
Django dependency set or test workflow.
