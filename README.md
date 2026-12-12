# Pledger

Pledger is a Django-based personal accounting application backed by a centralized
SQLite database. It uses Django authentication, server-rendered HTML, exact decimal
amounts, and a responsive light/dark interface.

## Run Locally

```powershell
.venv\Scripts\python.exe manage.py migrate
.venv\Scripts\python.exe manage.py createsuperuser
.venv\Scripts\python.exe manage.py runserver
```

Open `http://127.0.0.1:8000/`. A normal account can also be created at `/signup/`.

## Features

- Per-user accounts, owners, groups, transactions, transfers, attachments, and reports
- Entity, liability, and representational Proxy accounts
- Active, archived, and all-record views
- User connections using exact usernames, with accept/reject/block workflows
- Public accounts visible only to accepted connections
- Pending inter-user transfers with recipient approval
- Project ledgers, dedicated vendor/sub-accounts, protected funding, and internal transfers
- Local, inter-user, and all transaction history scopes
- Profile icons, email/name settings, and secure password changes
- CSV exports and per-user balance privacy controls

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

## Hosting

Set `DJANGO_SECRET_KEY`, set `DJANGO_DEBUG=0`, and configure
`DJANGO_ALLOWED_HOSTS` as a comma-separated host list. Use HTTPS and persistent
storage for `db.sqlite3`.

## Archived Flet Implementation

The retired Flet source, generated Flutter/Flet build, and original Flet tests are
preserved under [legacy/flet](legacy/flet). They are no longer part of the active
Django dependency set or test workflow.
