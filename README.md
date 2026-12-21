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

- Per-user accounts, owners, groups, transactions, transfers, attachments, and reports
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
templates. The authenticated password is not exported.
Restore requires the current password, replaces the account's current Pledger
data atomically, and preserves the authenticated user's credentials.
The archive can be restored into a different, newly created Pledger account:
its current username and password remain unchanged, while the backed-up data
and relationships become owned by that account.

The same operations are available over HTTP Basic authentication:

- `GET /api/account/backup/` downloads the archive.
- `POST /api/account/restore/` accepts a multipart field named `backup` and
  replaces the authenticated account's data.

API keys can be created, expired, listed, and revoked under **Settings**. Send a
key as `Authorization: Bearer <key>`. Keys are stored as hashes and the complete
secret is displayed only once. Existing backup and restore endpoints accept
either Bearer keys or HTTP Basic credentials.

Snapshot endpoints:

- `GET /api/snapshots/` lists the user's snapshots. Optional `name`,
  `confirmed=true`, and `limit` (1-100) filters are supported.
- `GET /api/snapshots/latest-confirmed/?name=Month%20end` returns the newest
  confirmed snapshot with that exact name (case-insensitive), including frozen
  entries and justifications.
- `GET /api/snapshots/<id>/` returns one snapshot with entries and
  justifications.

Amounts are JSON strings to preserve decimal precision. Snapshot names are
unique only as filters here; multiple snapshots with the same name are ordered
newest first. No API key is included in a backup, and restoring does not change
the current account's credentials or API keys.

Use these endpoints only over HTTPS. `ACCOUNT_BACKUP_MAX_BYTES` defaults to 250
MiB and can be raised for larger accounts. Archives are signed using
`ACCOUNT_BACKUP_SECRET` (the Django `SECRET_KEY` by default), so keep that stable
to restore previously downloaded backups. The archive signature prevents a user
from editing backup records before restore.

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
