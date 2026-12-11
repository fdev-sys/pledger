# pledger
A simple and easy to use personal ledger (pledger for short). It is a small app developed using python and flet library designed to manage transactions inside a locally hosted db and synced online with various providers. 

For liability accounts, withdrawals are called increases and deposits are called
decreases. The database keeps the existing `withdrawals` and `deposits` tables
and exposes read-only `liability_increases` and `liability_decreases` SQLite
views. These views include transfer entries and retain the original amounts,
including the negative sign on withdrawals. They reflect the account's current
type and include archived accounts.

The interface adapts its filters and forms to narrow screens. Scroll the
transaction history or a settings page to reach additional entries and actions.

In Settings, set an accent color using a six-digit hex value such as `#426FC2`.
The color is saved in the current database, used in both light and dark modes,
and can be reset to the default. Text and icons may use a contrasting shade for
readability.
Account and transaction cards use a tint derived from the accent color. Transfer
cards show the amount on both account sides: withdrawals and liability increases
are red; deposits and liability decreases are green.
Tap a transaction card to see its account, action, amount, fee, label, date,
and ID. Transfer details show both accounts. Amounts and fees remain hidden
when balance privacy is enabled.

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
