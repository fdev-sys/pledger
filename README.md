# pledger
A simple and easy to use personal ledger (pledger for short). It is a small app developed using python and flet library designed to manage transactions inside a locally hosted db and synced online with various providers. 

For liability accounts, withdrawals are called increases and deposits are called
decreases. The database keeps the existing `withdrawals` and `deposits` tables
and exposes read-only `liability_increases` and `liability_decreases` SQLite
views. These views include transfer entries and retain the original amounts,
including the negative sign on withdrawals. They reflect the account's current
type and include archived accounts.

The interface uses a responsive, screen-size-aware shell. Desktop screens use
a persistent navigation sidebar and a wider workspace; screens below 900px use
a compact header with a bottom navigation bar, stacked filters, and touch-sized
controls. The visual language follows a restrained shadcn-style system with
neutral surfaces, subtle borders, 8px radii, readable contrast, and accent-only
primary actions. The Chart of Accounts supports live search by account name,
number, owner, or group. Owners
contain account groups, and groups contain accounts. Database triggers and the
application helpers both prevent an account group from being assigned to the
wrong owner. Account numbers are shown beside account names in account lists,
selectors, transaction cards, and transaction details.

The Transactions page can filter and search transaction rows and export the
matching records as UTF-8 CSV. Transaction details include financial, account,
hierarchy, and attachment sections. Image attachments are previewed in the
details dialog; all supported files can be downloaded or removed. Reports can
generate and export a current balance CSV for every account, including
zero-balance and archived accounts.

Settings intentionally contains only the transaction attachment capacity and
Database Export. The attachment limit is a combined limit for all files on one
transaction and defaults to 10 MB. Images, PDF, Office documents, text, and
other common document formats are allowed. Executable and unlisted extensions
are rejected, and names are sanitized before metadata is stored.

Attachment content is stored as bytes in the SQLite `transaction_attachments`
table together with the original name, MIME type, size, storage name, and
transaction key. Removing an attachment does not remove its transaction.
Deleting a transaction removes all attachment rows for that transaction.
Database Export is a complete portable backup because it includes attachment
BLOBs as well as metadata.

Opening or migrating a database adds `account_owners`, `account_groups`,
`transaction_attachments`, `transaction_attachments.file_data`,
`accounts.owner_id`, `accounts.group_id`, related indexes, integrity triggers,
and the `attachment_limit_bytes` app setting. Any attachments previously stored
under `.pledger-attachments` are imported into `file_data` during initialization;
the old files remain as a recoverable copy. The migration is additive and
preserves existing account and transaction records.

Run the automated coverage with:

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Manual checks should cover filtered transaction export, account search,
owner/group assignment, zero-balance reports, attachment upload/download/
removal, attachment-limit errors, image previews, and database export.

## Open a database at startup

Pass `--database` with the path to an existing database to skip database
selection. Relative paths are resolved from the application's working directory;
Flet may set that directory to its app-data directory, so an absolute path is
recommended. If the database has a password, the unlock screen appears;
otherwise the ledger opens immediately. An invalid or missing file stops
startup with an error.

```powershell
python main.py --database "C:\ledgers\accounts.db"
flet run --web main.py -- --database "C:\ledgers\accounts.db"
```

In web mode, the path refers to the server's filesystem. The Settings option
to choose a different database remains available.

## Web

On the startup screen, enter an absolute path on the server and select
**Open database** or **Create new database**. The server process must have
access to the file and its directory. Creation requires a new file name and
does not overwrite an existing file. These actions use the server's filesystem,
not the browser's file picker. Exports in Settings download to the browser.

Run the web app only in a trusted environment: the path field can access files
available to the server process, and the active database selection is shared
by sessions in the same process. The database password is an unlock screen,
not authentication for the web server or database encryption.

## Android (local only)

The Android app stores ledgers in Flet's private persistent app-data directory,
not in the application package. Choose a local database on the start screen,
or create another one. **Import database** copies a Pledger SQLite database
into private storage; subsequent changes do not modify the original file.
Use **Export database** in Settings to create a portable backup, especially
before uninstalling the app or clearing its data. A standalone `.db` import
should be a complete SQLite backup, not a database with uncheckpointed WAL files.
The app's database password is an unlock screen, not database encryption.

To build an Android APK, install the Android SDK and configure Flutter as
described in the [Flet Android build guide](https://flet.dev/docs/publish/android/).
Build from a clean staging directory containing only `main.py`, `pyproject.toml`
and this `README.md`: Flet packages project files, and building directly from a
working directory can accidentally include personal `.db` files. For example,
from PowerShell in this repository:

```powershell
New-Item -ItemType Directory -Path "$env:TEMP\pledger-android-build" -ErrorAction Stop
Copy-Item main.py, pyproject.toml, README.md "$env:TEMP\pledger-android-build"
flet build apk "$env:TEMP\pledger-android-build"
```

Inspect the generated APK and test it on an Android device before distribution.
Remote PostgreSQL and synchronization are not implemented.
