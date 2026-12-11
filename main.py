import os
os.environ.pop("SSLKEYLOGFILE", None)
import argparse
import flet as ft
import sqlite3
import secrets
import string
import math
import csv
import io
import hashlib
import re
from contextlib import closing, contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path

DB_PATH = Path(__file__).parent / "accounts.db"


# ---------------- DATABASE ----------------

@contextmanager
def get_connection():
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        yield conn


def initialize_database(path=None):
    with closing(sqlite3.connect(path if path is not None else DB_PATH)) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS deposits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                transaction_id TEXT,
                datetime TEXT NOT NULL,
                amount REAL NOT NULL CHECK(amount > 0),
                narration TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS withdrawals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                transaction_id TEXT,
                datetime TEXT NOT NULL,
                amount REAL NOT NULL CHECK(amount < 0),
                narration TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS transaction_ids (
                transaction_id TEXT PRIMARY KEY
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ledger_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value REAL NOT NULL CHECK(setting_value >= 0)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS app_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS transfers (
                transfer_id TEXT PRIMARY KEY,
                datetime TEXT NOT NULL,
                amount REAL NOT NULL CHECK(amount > 0),
                fee REAL NOT NULL DEFAULT 0 CHECK(fee >= 0),
                label TEXT NOT NULL DEFAULT 'general'
                    CHECK(label IN ('general', 'expense', 'credit_give', 'credit_take')),
                narration TEXT NOT NULL,
                source_account_id INTEGER NOT NULL,
                destination_account_id INTEGER NOT NULL,
                CHECK(source_account_id != destination_account_id)
            )
        """)

        transfer_columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(transfers)")
        }
        if "fee" not in transfer_columns:
            conn.execute(
                "ALTER TABLE transfers ADD COLUMN fee REAL NOT NULL DEFAULT 0"
            )
        if "label" not in transfer_columns:
            conn.execute(
                "ALTER TABLE transfers ADD COLUMN label TEXT NOT NULL DEFAULT 'general'"
            )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_code TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                account_type TEXT NOT NULL DEFAULT 'Entity'
                    CHECK(account_type IN ('Entity', 'Liability')),
                opening_deposit REAL NOT NULL DEFAULT 0
                    CHECK(opening_deposit >= 0),
                opening_withdrawal REAL NOT NULL DEFAULT 0
                    CHECK(opening_withdrawal >= 0),
                active INTEGER NOT NULL DEFAULT 1
                    CHECK(active IN (0, 1))
            )
        """)
        conn.executemany(
            "INSERT OR IGNORE INTO ledger_settings (setting_key, setting_value) "
            "VALUES (?, ?)",
            (("starting_deposits", 0), ("starting_withdrawals", 0)),
        )

        account_columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(accounts)")
        }
        if "account_type" not in account_columns:
            conn.execute(
                "ALTER TABLE accounts ADD COLUMN account_type TEXT NOT NULL DEFAULT 'Entity'"
            )

        conn.execute("""
            INSERT OR IGNORE INTO accounts
                (id, account_code, name, account_type,
                 opening_deposit, opening_withdrawal)
            VALUES (1, 'CASH', 'Cash Account', 'Entity',
                (SELECT setting_value FROM ledger_settings
                 WHERE setting_key = 'starting_deposits'),
                (SELECT setting_value FROM ledger_settings
                 WHERE setting_key = 'starting_withdrawals'))
        """)

        conn.execute("""
            UPDATE accounts
            SET account_code = 'CASH', name = 'Cash Account', account_type = 'Entity'
            WHERE id = 1
        """)

        for table in ("deposits", "withdrawals"):
            columns = {
                row[1]
                for row in conn.execute(f"PRAGMA table_info({table})")
            }
            if "account_id" not in columns:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN account_id INTEGER"
                )
            if "transfer_id" not in columns:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN transfer_id TEXT"
                )
            if "fee" not in columns:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN fee REAL NOT NULL DEFAULT 0"
                )
            if "label" not in columns:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN label TEXT NOT NULL DEFAULT 'general'"
                )
            conn.execute(
                f"UPDATE {table} SET account_id = 1 WHERE account_id IS NULL"
            )
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{table}_account_id "
                f"ON {table}(account_id)"
            )

        for table, type_code in (("deposits", "D"), ("withdrawals", "W")):
            columns = {
                row[1]
                for row in conn.execute(f"PRAGMA table_info({table})")
            }
            if "transaction_id" not in columns:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN transaction_id TEXT"
                )

            rows = conn.execute(
                f"SELECT id, datetime FROM {table} "
                "WHERE transaction_id IS NULL"
            ).fetchall()
            for row_id, timestamp in rows:
                date_part = datetime.fromisoformat(timestamp).strftime("%Y%m%d")
                transaction_id = f"{date_part}-{type_code}{row_id}"
                conn.execute(
                    f"UPDATE {table} SET transaction_id = ? WHERE id = ?",
                    (transaction_id, row_id),
                )

            conn.execute(
                f"""
                INSERT OR IGNORE INTO transaction_ids (transaction_id)
                SELECT transaction_id FROM {table}
                WHERE transaction_id IS NOT NULL
                """
            )
            conn.execute(
                f"""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_transaction_id
                ON {table} (transaction_id)
                """
            )

        conn.execute("""
            CREATE VIEW IF NOT EXISTS liability_increases AS
            SELECT w.* FROM withdrawals w
            JOIN accounts a ON a.id = w.account_id
            WHERE a.account_type = 'Liability'
        """)
        conn.execute("""
            CREATE VIEW IF NOT EXISTS liability_decreases AS
            SELECT d.* FROM deposits d
            JOIN accounts a ON a.id = d.account_id
            WHERE a.account_type = 'Liability'
        """)


def android_storage_directory():
    storage = os.environ.get("FLET_APP_STORAGE_DATA")
    if not storage:
        raise RuntimeError("Android app storage is unavailable.")
    directory = Path(storage) / "ledgers"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def android_current_database():
    directory = android_storage_directory()
    marker = directory / "current"
    if not marker.exists():
        return directory / "accounts.db"
    name = marker.read_text(encoding="utf-8").strip()
    if not name or Path(name).name != name or not name.endswith(".db"):
        raise ValueError("Invalid saved database selection.")
    path = directory / name
    if not path.is_file():
        raise FileNotFoundError(f"Selected database not found: {name}")
    return path


def android_save_selection(path):
    directory = android_storage_directory()
    if path.parent != directory or not path.is_file():
        raise ValueError("Selected database is not in app storage.")
    marker_temp = directory / f".current-{secrets.token_hex(16)}"
    try:
        marker_temp.write_text(path.name, encoding="utf-8")
        os.replace(marker_temp, directory / "current")
    finally:
        marker_temp.unlink(missing_ok=True)


def android_select_database(data=None):
    directory = android_storage_directory()
    path = directory / f"ledger-{secrets.token_hex(16)}.db"
    try:
        if data is not None:
            if not data:
                raise ValueError("The selected database is empty.")
            path.write_bytes(data)
            with closing(sqlite3.connect(path)) as conn:
                tables = {
                    row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
                if not {"deposits", "withdrawals"}.issubset(tables):
                    raise ValueError("The selected file is not a Pledger database.")
                if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("The selected database failed its integrity check.")
        initialize_database(path)
        android_save_selection(path)
    except (OSError, sqlite3.Error, ValueError):
        path.unlink(missing_ok=True)
        raise
    return path


def select_server_database(raw_path, create=False):
    if not raw_path or not raw_path.strip():
        raise ValueError("Enter an absolute path on the server.")
    path = Path(raw_path.strip()).expanduser()
    if not path.is_absolute():
        raise ValueError("Enter an absolute path on the server.")
    path = path.resolve()
    if create:
        with path.open("xb"):
            pass
        try:
            initialize_database(path)
        except (OSError, sqlite3.Error, ValueError):
            path.unlink(missing_ok=True)
            raise
    else:
        if not path.is_file():
            raise FileNotFoundError(f"Database file not found: {path}")
        initialize_database(path)
    return path


def transaction_type_name(transaction_type, account_type):
    if account_type == "Liability":
        return "Decrease" if transaction_type == "deposit" else "Increase"
    return "Deposit" if transaction_type == "deposit" else "Withdrawal"


def get_accounts():
    with get_connection() as conn:
        return conn.execute("""
            SELECT id, account_code, name, account_type,
                   opening_deposit, opening_withdrawal, active
            FROM accounts
            WHERE active = 1
            ORDER BY id
        """).fetchall()


def get_account(account_id):
    with get_connection() as conn:
        return conn.execute("""
            SELECT id, account_code, name, account_type,
                   opening_deposit, opening_withdrawal, active
            FROM accounts
            WHERE id = ?
        """, (account_id,)).fetchone()


def create_account(account_code, name, opening_deposit=0, opening_withdrawal=0, account_type="Entity"):
    if account_type not in ("Entity", "Liability"):
        raise ValueError("Account type must be Entity or Liability")
    account_code = str(account_code or "").strip().upper()
    name = str(name or "").strip()
    opening_deposit = float(opening_deposit or 0)
    opening_withdrawal = float(opening_withdrawal or 0)
    if not account_code or not name:
        raise ValueError("Account code and name are required")
    if (
        not math.isfinite(opening_deposit)
        or not math.isfinite(opening_withdrawal)
        or opening_deposit < 0
        or opening_withdrawal < 0
    ):
        raise ValueError("Opening balances must be finite and zero or greater")

    with get_connection() as conn:
        cursor = conn.execute("""
            INSERT INTO accounts
                (account_code, name, account_type, opening_deposit, opening_withdrawal)
            VALUES (?, ?, ?, ?, ?)
        """, (account_code, name, account_type, opening_deposit, opening_withdrawal))
        return cursor.lastrowid


def update_account(account_id, account_code, name, opening_deposit, opening_withdrawal, account_type="Entity"):
    if account_id == 1:
        account_type = "Entity"
        account_code = "CASH"
        name = "Cash Account"
    if account_type not in ("Entity", "Liability"):
        raise ValueError("Account type must be Entity or Liability")
    account_code = str(account_code or "").strip().upper()
    name = str(name or "").strip()
    opening_deposit = float(opening_deposit or 0)
    opening_withdrawal = float(opening_withdrawal or 0)
    if not account_code or not name:
        raise ValueError("Account code and name are required")
    if (
        not math.isfinite(opening_deposit)
        or not math.isfinite(opening_withdrawal)
        or opening_deposit < 0
        or opening_withdrawal < 0
    ):
        raise ValueError("Opening balances must be finite and zero or greater")

    with get_connection() as conn:
        cursor = conn.execute("""
            UPDATE accounts
            SET account_code = ?, name = ?, account_type = ?,
                opening_deposit = ?, opening_withdrawal = ?
            WHERE id = ? AND active = 1
        """, (
            account_code,
            name,
            account_type,
            opening_deposit,
            opening_withdrawal,
            account_id,
        ))
        if cursor.rowcount == 0:
            raise ValueError("Account not found")


def archive_account(account_id):
    if account_id == 1:
        raise ValueError("The Cash Account cannot be archived")

    with get_connection() as conn:
        cursor = conn.execute("""
            UPDATE accounts
            SET active = 0
            WHERE id = ? AND active = 1
        """, (account_id,))
        if cursor.rowcount == 0:
            raise ValueError("Account not found")


def create_transaction_id(timestamp):
    date_part = datetime.fromisoformat(timestamp).strftime("%Y%m%d")
    characters = string.ascii_uppercase + string.digits
    unique_part = (
        secrets.choice(string.ascii_uppercase)
        + secrets.choice(string.digits)
        + "".join(secrets.choice(characters) for _ in range(6))
    )
    return f"{date_part}-{unique_part}"


def add_transaction(table, amount, narration, account_id=1, fee=0, label="general"):
    if table not in ("deposits", "withdrawals"):
        raise ValueError("Invalid transaction type")

    amount = abs(float(amount))
    if label not in ("general", "expense", "credit_give", "credit_take"):
        raise ValueError("Invalid transaction label")
    fee = float(fee or 0)
    if not math.isfinite(fee) or fee < 0:
        raise ValueError("Fee must be finite and zero or greater")

    if table == "withdrawals":
        amount = -amount

    timestamp = datetime.now().astimezone().isoformat(
        timespec="seconds"
    )

    with get_connection() as conn:
        transaction_id = None
        for _ in range(100):
            candidate = create_transaction_id(timestamp)
            inserted = conn.execute(
                "INSERT OR IGNORE INTO transaction_ids (transaction_id) "
                "VALUES (?)",
                (candidate,),
            ).rowcount
            if inserted:
                transaction_id = candidate
                break

        if transaction_id is None:
            raise RuntimeError("Could not generate a unique transaction ID")

        conn.execute(
            f"""
            INSERT INTO {table}
                (account_id, transaction_id, datetime, amount, narration, fee, label)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (account_id, transaction_id, timestamp, amount, narration, fee, label)
        )

    return transaction_id


def get_transactions(table, account_id=None):
    if table not in ("deposits", "withdrawals"):
        raise ValueError("Invalid transaction type")

    with get_connection() as conn:
        if account_id is None:
            return conn.execute(
                f"""
                SELECT id, transaction_id, datetime, amount, narration, fee, transfer_id
                FROM {table}
                ORDER BY datetime DESC, id DESC
                """
            ).fetchall()
        return conn.execute(
            f"""
            SELECT id, transaction_id, datetime, amount, narration, fee, transfer_id
            FROM {table}
            WHERE account_id = ?
            ORDER BY datetime DESC, id DESC
            """,
            (account_id,),
        ).fetchall()


def get_all_transactions(account_id=None):
    with get_connection() as conn:
        if account_id is None:
            return conn.execute(
                """
                     SELECT id, transaction_id, datetime, amount, narration, fee,
                         transfer_id, 'deposit' AS transaction_type
                FROM deposits
                UNION ALL
                     SELECT id, transaction_id, datetime, amount, narration, fee,
                         transfer_id, 'withdrawal' AS transaction_type
                FROM withdrawals
                ORDER BY datetime DESC, id DESC
                """
            ).fetchall()
        return conn.execute(
            """
                 SELECT id, transaction_id, datetime, amount, narration, fee,
                     transfer_id, 'deposit' AS transaction_type
                FROM deposits
                WHERE account_id = ?
            UNION ALL
                 SELECT id, transaction_id, datetime, amount, narration, fee,
                     transfer_id, 'withdrawal' AS transaction_type
                FROM withdrawals
                WHERE account_id = ?
            ORDER BY datetime DESC, id DESC
            """,
            (account_id, account_id),
        ).fetchall()


def get_history(account_id=None):
    with get_connection() as conn:
        if account_id is None:
            transfers = conn.execute("""
                SELECT t.transfer_id, t.datetime, t.amount, t.fee,
                       t.narration, t.label,
                       w.id, w.transaction_id,
                       sa.name, sa.account_type,
                       da.name, da.account_type
                FROM transfers t
                JOIN accounts sa ON sa.id = t.source_account_id
                JOIN accounts da ON da.id = t.destination_account_id
                JOIN withdrawals w ON w.transfer_id = t.transfer_id
                ORDER BY t.datetime DESC
            """).fetchall()
            normal_deposits = conn.execute("""
                SELECT d.id, d.transaction_id, d.datetime, d.amount,
                       d.narration, d.fee, d.label, d.account_id,
                       a.account_type, a.name
                FROM deposits d
                JOIN accounts a ON a.id = d.account_id
                WHERE d.transfer_id IS NULL
            """).fetchall()
            normal_withdrawals = conn.execute("""
                SELECT w.id, w.transaction_id, w.datetime, w.amount,
                       w.narration, w.fee, w.label, w.account_id,
                       a.account_type, a.name
                FROM withdrawals w
                JOIN accounts a ON a.id = w.account_id
                WHERE w.transfer_id IS NULL
            """).fetchall()
        else:
            transfers = conn.execute("""
                SELECT t.transfer_id, t.datetime, t.amount, t.fee,
                       t.narration, t.label,
                       w.id, w.transaction_id,
                       sa.name, sa.account_type,
                       da.name, da.account_type
                FROM transfers t
                JOIN accounts sa ON sa.id = t.source_account_id
                JOIN accounts da ON da.id = t.destination_account_id
                JOIN withdrawals w ON w.transfer_id = t.transfer_id
                WHERE t.source_account_id = ? OR t.destination_account_id = ?
                ORDER BY t.datetime DESC
            """, (account_id, account_id)).fetchall()
            normal_deposits = conn.execute("""
                SELECT d.id, d.transaction_id, d.datetime, d.amount,
                       d.narration, d.fee, d.label, d.account_id,
                       a.account_type, a.name
                FROM deposits d
                JOIN accounts a ON a.id = d.account_id
                WHERE d.account_id = ? AND d.transfer_id IS NULL
            """, (account_id,)).fetchall()
            normal_withdrawals = conn.execute("""
                SELECT w.id, w.transaction_id, w.datetime, w.amount,
                       w.narration, w.fee, w.label, w.account_id,
                       a.account_type, a.name
                FROM withdrawals w
                JOIN accounts a ON a.id = w.account_id
                WHERE w.account_id = ? AND w.transfer_id IS NULL
            """, (account_id,)).fetchall()

        history = []
        for row in transfers:
            history.append((
                "transfer", row[1], row[2], row[3], row[4], row[0],
                row[6], "withdrawals", row[7], row[8], row[10],
                row[5], None, row[9], row[11],
            ))
        for row in normal_deposits:
            history.append((
                "deposit", row[2], abs(row[3]), row[5], row[4], None,
                row[0], "deposits", row[1], row[9], None,
                row[6], row[7], row[8], row[8],
            ))
        for row in normal_withdrawals:
            history.append((
                "withdrawal", row[2], abs(row[3]), row[5], row[4], None,
                row[0], "withdrawals", row[1], row[9], None,
                row[6], row[7], row[8], row[8],
            ))

        history.sort(key=lambda row: (row[1], row[6]), reverse=True)
        return history


def query_transactions(
    start_datetime="",
    end_datetime="",
    account_id=None,
    limit=100,
    account_type="",
    label="",
):
    rows = get_history(account_id)

    def in_range(timestamp):
        try:
            parsed = datetime.fromisoformat(timestamp).astimezone()
        except (TypeError, ValueError):
            return False

        if start_datetime:
            try:
                start = datetime.fromisoformat(start_datetime).astimezone()
            except ValueError:
                raise ValueError("Invalid start date/time")
            if parsed < start:
                return False

        if end_datetime:
            try:
                end = datetime.fromisoformat(end_datetime).astimezone()
            except ValueError:
                raise ValueError("Invalid end date/time")
            if parsed > end:
                return False

        return True

    filtered = [row for row in rows if in_range(row[1])]

    if account_type:
        filtered = [
            row for row in filtered
            if account_type in (row[13], row[14])
        ]
    if label:
        filtered = [row for row in filtered if row[11] == label]
    try:
        limit = max(1, int(limit))
    except (TypeError, ValueError):
        limit = 100
    return filtered[:limit]


def create_unique_public_transaction_id(timestamp, conn):
    for _ in range(100):
        candidate = create_transaction_id(timestamp)
        inserted = conn.execute(
            "INSERT OR IGNORE INTO transaction_ids (transaction_id) VALUES (?)",
            (candidate,),
        ).rowcount
        if inserted:
            return candidate
    raise RuntimeError("Could not generate a unique transaction ID")


def create_transfer(
    amount,
    narration,
    source_account_id,
    destination_account_id,
    fee=0,
    label="general",
):
    amount = float(amount)
    fee = float(fee or 0)
    if label not in ("general", "expense", "credit_give", "credit_take"):
        raise ValueError("Invalid transaction label")
    narration = str(narration or "").strip()
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("Amount must be finite and greater than zero")
    if not narration:
        raise ValueError("Narration is required")
    if source_account_id == destination_account_id:
        raise ValueError("Choose two different accounts")

    timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
    with get_connection() as conn:
        if conn.execute(
            "SELECT COUNT(*) FROM accounts WHERE id IN (?, ?) AND active = 1",
            (source_account_id, destination_account_id),
        ).fetchone()[0] != 2:
            raise ValueError("One or both accounts could not be found")

        transfer_id = create_unique_public_transaction_id(timestamp, conn)
        destination_transaction_id = create_unique_public_transaction_id(timestamp, conn)
        conn.execute("""
            INSERT INTO transfers
                (transfer_id, datetime, amount, fee, label, narration,
                 source_account_id, destination_account_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            transfer_id,
            timestamp,
            amount,
            fee,
            label,
            narration,
            source_account_id,
            destination_account_id,
        ))
        conn.execute("""
            INSERT INTO withdrawals
                (account_id, transaction_id, datetime, amount, narration, transfer_id, fee, label)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            source_account_id,
            transfer_id,
            timestamp,
            -amount,
            narration,
            transfer_id,
            fee,
            label,
        ))
        conn.execute("""
            INSERT INTO deposits
                (account_id, transaction_id, datetime, amount, narration, transfer_id, fee, label)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            destination_account_id,
            destination_transaction_id,
            timestamp,
            amount,
            narration,
            transfer_id,
            0,
            label,
        ))

    return transfer_id


def delete_transaction(table, transaction_id):
    if table not in ("deposits", "withdrawals"):
        raise ValueError("Invalid transaction type")

    with get_connection() as conn:
        row = conn.execute(
            f"SELECT transfer_id FROM {table} WHERE id = ?",
            (transaction_id,),
        ).fetchone()
        transfer_id = row[0] if row else None
        if transfer_id:
            conn.execute("DELETE FROM deposits WHERE transfer_id = ?", (transfer_id,))
            conn.execute("DELETE FROM withdrawals WHERE transfer_id = ?", (transfer_id,))
            conn.execute("DELETE FROM transfers WHERE transfer_id = ?", (transfer_id,))
        else:
            conn.execute(
                f"DELETE FROM {table} WHERE id = ?",
                (transaction_id,),
            )


def update_transaction(table, transaction_id, amount, narration, fee=0, label="general"):
    if table not in ("deposits", "withdrawals"):
        raise ValueError("Invalid transaction type")

    transfer_amount = abs(float(amount))
    amount = transfer_amount
    if table == "withdrawals":
        amount = -transfer_amount

    fee = float(fee or 0)
    if label not in ("general", "expense", "credit_give", "credit_take"):
        raise ValueError("Invalid transaction label")
    narration = str(narration or "").strip()
    if not narration:
        raise ValueError("Narration is required")
    if not math.isfinite(fee) or fee < 0:
        raise ValueError("Fee must be finite and zero or greater")

    with get_connection() as conn:
        row = conn.execute(
            f"SELECT transfer_id FROM {table} WHERE id = ?",
            (transaction_id,),
        ).fetchone()
        transfer_id = row[0] if row else None

        if transfer_id:
            conn.execute("""
                UPDATE deposits
                SET amount = ?, narration = ?, fee = 0, label = ?
                WHERE transfer_id = ?
            """, (transfer_amount, narration, label, transfer_id))
            conn.execute("""
                UPDATE withdrawals
                SET amount = ?, narration = ?, fee = ?, label = ?
                WHERE transfer_id = ?
            """, (-transfer_amount, narration, fee, label, transfer_id))
            conn.execute("""
                UPDATE transfers
                SET amount = ?, fee = ?, label = ?, narration = ?
                WHERE transfer_id = ?
            """, (transfer_amount, fee, label, narration, transfer_id))
            return

        cursor = conn.execute(
            f"UPDATE {table} SET amount = ?, narration = ?, fee = ?, label = ? WHERE id = ?",
            (amount, narration, fee, label, transaction_id),
        )
        if cursor.rowcount == 0:
            raise ValueError("Transaction not found")


def get_app_setting(key, default=""):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT setting_value FROM app_settings WHERE setting_key = ?",
            (key,),
        ).fetchone()
    return row[0] if row else default


def set_app_setting(key, value):
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES (?, ?)
            ON CONFLICT(setting_key) DO UPDATE
            SET setting_value = excluded.setting_value
            """,
            (key, str(value)),
        )


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        200_000,
    ).hex()
    return f"{salt}${digest}"


def verify_password(password, stored_value):
    if not stored_value or "$" not in stored_value:
        return False
    salt, _ = stored_value.split("$", 1)
    return secrets.compare_digest(hash_password(password, salt), stored_value)


def get_starting_balances():
    with get_connection() as conn:
        settings = dict(conn.execute(
            "SELECT setting_key, setting_value FROM ledger_settings"
        ).fetchall())
    return (
        settings.get("starting_deposits", 0),
        settings.get("starting_withdrawals", 0),
    )


def set_starting_balances(deposits, withdrawals):
    deposits = float(deposits)
    withdrawals = float(withdrawals)
    if (
        not math.isfinite(deposits)
        or not math.isfinite(withdrawals)
        or deposits < 0
        or withdrawals < 0
    ):
        raise ValueError("Starting balances must be finite and zero or greater")

    with get_connection() as conn:
        conn.executemany(
            """
            INSERT INTO ledger_settings (setting_key, setting_value)
            VALUES (?, ?)
            ON CONFLICT(setting_key) DO UPDATE
            SET setting_value = excluded.setting_value
            """,
            (
                ("starting_deposits", deposits),
                ("starting_withdrawals", withdrawals),
            ),
        )
        conn.execute("""
            UPDATE accounts
            SET opening_deposit = ?, opening_withdrawal = ?
            WHERE id = 1
        """, (deposits, withdrawals))


def calculate_account_balance(opening_deposit, opening_withdrawal, deposits, withdrawals, account_type):
    opening_net = opening_deposit - opening_withdrawal
    transaction_net = deposits - withdrawals

    if account_type == "Liability":
        return opening_net + transaction_net
    return opening_net + transaction_net


def get_summary(account_id=None):
    with get_connection() as conn:
        if account_id is None:
            total_deposits = 0
            total_withdrawals = 0
            total_balance = 0
            for account_id_value, _, _, account_type, opening_deposit, opening_withdrawal, _ in get_accounts():
                deposits = conn.execute(
                    "SELECT COALESCE(SUM(amount - fee), 0) FROM deposits WHERE account_id = ?",
                    (account_id_value,),
                ).fetchone()[0]
                withdrawals = conn.execute(
                    "SELECT COALESCE(SUM(ABS(amount) + fee), 0) FROM withdrawals WHERE account_id = ?",
                    (account_id_value,),
                ).fetchone()[0]
                total_deposits += deposits + (0 if account_type == "Liability" else opening_deposit)
                total_withdrawals += withdrawals + (0 if account_type == "Liability" else opening_withdrawal)
                total_balance += calculate_account_balance(
                    opening_deposit,
                    opening_withdrawal,
                    deposits,
                    withdrawals,
                    account_type,
                )
            return total_deposits, total_withdrawals, total_balance

        account = conn.execute("""
            SELECT opening_deposit, opening_withdrawal, account_type
            FROM accounts WHERE id = ?
        """, (account_id,)).fetchone()
        if not account:
            raise ValueError("Account not found")

        deposits = conn.execute(
            "SELECT COALESCE(SUM(amount - fee), 0) FROM deposits WHERE account_id = ?",
            (account_id,),
        ).fetchone()[0]
        withdrawals = conn.execute(
            "SELECT COALESCE(SUM(ABS(amount) + fee), 0) FROM withdrawals WHERE account_id = ?",
            (account_id,),
        ).fetchone()[0]

        opening_deposit, opening_withdrawal, account_type = account
        balance = calculate_account_balance(
            opening_deposit,
            opening_withdrawal,
            deposits,
            withdrawals,
            account_type,
        )
        return deposits, withdrawals, balance


def create_database_export_bytes():
    source = sqlite3.connect(DB_PATH)
    snapshot = sqlite3.connect(":memory:")
    try:
        source.backup(snapshot)
        return snapshot.serialize()
    finally:
        snapshot.close()
        source.close()


def export_database(destination_path):
    destination_path = Path(destination_path).resolve()
    if destination_path == DB_PATH.resolve():
        raise ValueError("Choose a different file from the active database")
    destination_path.write_bytes(create_database_export_bytes())


def create_ledger_csv_bytes():
    starting_deposits, starting_withdrawals = get_starting_balances()
    transactions = get_all_transactions()

    csv_content = io.StringIO(newline="")
    writer = csv.writer(csv_content)
    writer.writerow((
        "transaction_id",
        "datetime",
        "type",
        "amount",
        "fee",
        "narration",
    ))
    if starting_deposits:
        writer.writerow((
            "",
            "",
            "opening_deposit",
            starting_deposits,
            0,
            "Starting deposit balance",
        ))
    if starting_withdrawals:
        writer.writerow((
            "",
            "",
            "opening_withdrawal",
            -starting_withdrawals,
            0,
            "Starting withdrawal balance",
        ))
    for row in transactions:
        transaction_id = row[1]
        timestamp = row[2]
        amount = row[3]
        narration = row[4]
        fee = row[5]
        transaction_type = row[7]
        writer.writerow((
            transaction_id,
            timestamp,
            transaction_type,
            amount,
            fee,
            narration,
        ))
    return csv_content.getvalue().encode("utf-8-sig")


def export_ledger_csv(destination_path):
    destination_path = Path(destination_path).resolve()
    if destination_path == DB_PATH.resolve():
        raise ValueError("Choose a different file from the active database")
    destination_path.write_bytes(create_ledger_csv_bytes())


# ---------------- APPLICATION ----------------
global light_palette, dark_palette

light_palette = {
        "blue": "#426FC2",
        "blue_light": "#D0E2FF",
        "canvas": "#F4F4F4",
        "white": "#FFFFFF",
        "ink": "#161616",
        "muted": "#525252",
        "line": "#E0E0E0",
        "transaction_card": "#F4F7FC",
        "transaction_border": "#C6D1E0",
        "positive": "#198038",
        "negative": "#DA1E28",
    }
dark_palette = {
        "blue": "#426FC2",
        "blue_light": "#393939",
        "canvas": "#161616",
        "white": "#262626",
        "ink": "#F4F4F4",
        "muted": "#C6C6C6",
        "line": "#525252",
        "transaction_card": "#343C49",
        "transaction_border": "#69788E",
        "positive": "#42BE65",
        "negative": "#FA4D56",
    }


def normalize_accent_color(value):
    color = str(value or "").strip().upper()
    if not re.fullmatch(r"#[0-9A-F]{6}", color):
        raise ValueError("Enter a color in #RRGGBB format.")
    return color


def color_luminance(color):
    channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [
        channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
        for channel in channels
    ]
    return sum(channel * weight for channel, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


def contrast_ratio(first, second):
    lighter, darker = sorted((color_luminance(first), color_luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def accent_foreground(color):
    return "#FFFFFF" if contrast_ratio(color, "#FFFFFF") >= contrast_ratio(color, "#000000") else "#000000"


def readable_accent(color, background):
    if contrast_ratio(color, background) >= 4.5:
        return color
    target = "#000000" if color_luminance(background) > 0.5 else "#FFFFFF"
    original = [int(color[i:i + 2], 16) for i in (1, 3, 5)]
    destination = [int(target[i:i + 2], 16) for i in (1, 3, 5)]
    for step in range(1, 101):
        candidate = "#" + "".join(
            f"{round(start + (end - start) * step / 100):02X}"
            for start, end in zip(original, destination)
        )
        if contrast_ratio(candidate, background) >= 4.5:
            return candidate
    return target


def mix_colors(base, accent, fraction):
    return "#" + "".join(
        f"{round(int(base[i:i + 2], 16) * (1 - fraction) + int(accent[i:i + 2], 16) * fraction):02X}"
        for i in (1, 3, 5)
    )


def build_palette(dark, accent):
    base = dark_palette if dark else light_palette
    result = base.copy()
    result["blue"] = accent
    result["accent_ink"] = readable_accent(accent, result["white"])
    result["accent_foreground"] = accent_foreground(accent)
    if accent != light_palette["blue"]:
        tint = readable_accent(accent, result["white"])
        result["transaction_card"] = mix_colors(result["white"], tint, 0.12 if dark else 0.08)
        result["transaction_border"] = mix_colors(result["white"], tint, 0.40 if dark else 0.30)
    result["card_positive"] = readable_accent(result["positive"], result["transaction_card"])
    result["card_negative"] = readable_accent(result["negative"], result["transaction_card"])
    result["card_accent"] = readable_accent(result["blue"], result["transaction_card"])
    return result


def main(page: ft.Page, startup_database=None):
    global DB_PATH
    is_web = getattr(page, "web", False)
    is_android = page.platform == ft.PagePlatform.ANDROID and not is_web
    if startup_database is not None:
        DB_PATH = select_server_database(str(Path(startup_database).resolve()))
    elif is_android:
        DB_PATH = android_current_database()
    if startup_database is None:
        initialize_database()
    appearance_state = {
        "dark": get_app_setting("dark_theme", "0") == "1",
        "accent": light_palette["blue"],
    }
    saved_accent = get_app_setting("accent_color", "")
    accent_load_error = ""
    if saved_accent:
        try:
            appearance_state["accent"] = normalize_accent_color(saved_accent)
        except ValueError as ex:
            accent_load_error = f"Saved accent color is invalid: {ex}"
    palette = build_palette(appearance_state["dark"], appearance_state["accent"])

    def create_field_border():
        global light_palette, dark_palette
        return {
            ft.ControlState.DEFAULT: ft.OutlineInputBorder(
                border_radius=0,
                side=ft.BorderSide(color=palette["line"]),
            ),
            ft.ControlState.FOCUSED: ft.OutlineInputBorder(
                border_radius=0,
                side=ft.BorderSide(color=palette["accent_ink"], width=2),
            ),
        }

    field_border = create_field_border()

    page.title = "Pledger"
    page.window.width = 1050
    page.window.height = 750
    page.padding = 8
    page.bgcolor = palette["canvas"]
    page.theme_mode = (
        ft.ThemeMode.DARK
        if appearance_state["dark"]
        else ft.ThemeMode.LIGHT
    )
    page.theme = ft.Theme(color_scheme_seed=palette["blue"])
    file_picker = ft.FilePicker()
    page.services.append(file_picker)

    view_state = {"value": "dashboard", "limit": 10, "account_id": 1}
    privacy_state = {
        "value": get_app_setting("hide_balances", "1") == "1",
    }

    amount_input = ft.TextField(
        label="Amount (PKR)",
        hint_text="0.00",
        keyboard_type=ft.KeyboardType.NUMBER,
        col={"xs": 12, "sm": 4},
        dense=True,
        bgcolor=palette["white"],
        border=field_border,  # type: ignore
    )

    narration_input = ft.TextField(
        label="Narration",
        hint_text="Enter transaction description",
        col={"xs": 12, "sm": 8},
        dense=True,
        bgcolor=palette["white"],
        border=field_border,  # type: ignore
    )

    page_title = ft.Text(
        "",
        size=20,
        weight=ft.FontWeight.BOLD,
        color=palette["accent_foreground"],
        expand=True,
        max_lines=1,
        overflow=ft.TextOverflow.ELLIPSIS,
    )
    balance_text = ft.Text(size=26, weight=ft.FontWeight.BOLD)
    deposits_text = ft.Text(size=16, weight=ft.FontWeight.BOLD)
    withdrawals_text = ft.Text(size=16, weight=ft.FontWeight.BOLD)
    transaction_list = ft.Column(spacing=5, scroll=ft.ScrollMode.AUTO, expand=True)
    transaction_query_list = ft.Column(spacing=5)

    def money(value):
        return f"Rs. {value:,.2f}"

    def masked(value):
        return "••••••" if privacy_state["value"] else money(value)

    def item_card_shape():
        return ft.RoundedRectangleBorder(
            radius=6,
            side=ft.BorderSide(color=palette["transaction_border"], width=1),
        )

    # ---------------- SUMMARY ----------------

    def refresh_summary():
        account_id = (
            view_state["account_id"]
            if view_state["value"] in ("account", "deposits", "withdrawals")
            else None
        )
        deposits, withdrawals, balance = get_summary(account_id)
        account = get_account(account_id) if account_id is not None else None
        account_type = account[3] if account else "Entity"
        deposits_label.value = f"Total {transaction_type_name('deposit', account_type)}s"
        withdrawals_label.value = f"Total {transaction_type_name('withdrawal', account_type)}s"

        balance_text.value = masked(balance)
        balance_text.color = (
            palette["positive"] if balance >= 0 else palette["negative"]
        )
        if privacy_state["value"]:
            balance_text.color = palette["ink"]

        deposits_text.value = masked(deposits)
        withdrawals_text.value = masked(withdrawals)

    # ---------------- TRANSACTION HISTORY ----------------

    transaction_start_input = ft.TextField(
        label="Start date/time",
        hint_text="YYYY-MM-DD or ISO datetime",
        col={"xs": 12, "sm": 6},
        dense=True,
        bgcolor=palette["white"],
        border=field_border,
    )
    transaction_end_input = ft.TextField(
        label="End date/time",
        hint_text="YYYY-MM-DD or ISO datetime",
        col={"xs": 12, "sm": 6},
        dense=True,
        bgcolor=palette["white"],
        border=field_border,
    )
    transaction_limit_input = ft.TextField(
        label="Top results",
        value="100",
        col={"xs": 6, "sm": 3},
        dense=True,
        keyboard_type=ft.KeyboardType.NUMBER,
        bgcolor=palette["white"],
        border=field_border,
    )
    transaction_account_dropdown = ft.Dropdown(
        label="Account",
        value="all",
        options=[ft.DropdownOption(key="all", text="All accounts")],
        col={"xs": 12, "sm": 3},
        dense=True,
        border_radius=0,
    )
    transaction_type_dropdown = ft.Dropdown(
        label="Account type",
        value="all",
        options=[
            ft.DropdownOption(key="all", text="All types"),
            ft.DropdownOption(key="Entity", text="Entity"),
            ft.DropdownOption(key="Liability", text="Liability"),
        ],
        col={"xs": 6, "sm": 3},
        dense=True,
        border_radius=0,
    )
    transaction_label_dropdown = ft.Dropdown(
        label="Transaction label",
        value="all",
        options=[
            ft.DropdownOption(key="all", text="All labels"),
            ft.DropdownOption(key="general", text="General"),
            ft.DropdownOption(key="expense", text="Expense"),
            ft.DropdownOption(key="credit_give", text="Credit give"),
            ft.DropdownOption(key="credit_take", text="Credit take"),
        ],
        col={"xs": 6, "sm": 3},
        dense=True,
        border_radius=0,
    )
    transaction_status = ft.Text(
        "Showing the latest transactions",
        color=palette["muted"],
        expand=True,
    )

    show_more_button = ft.OutlinedButton(
        "Show additional transactions",
        icon=ft.Icons.EXPAND_MORE,
        visible=False,
    )

    def show_transaction_details(transaction):
        (
            transaction_type, timestamp, amount, fee, narration, transfer_id,
            tid, table, transaction_id, source_name, destination_name,
            transaction_label, account_id, source_type, destination_type,
        ) = transaction
        date_display = datetime.fromisoformat(timestamp).astimezone().strftime(
            "%d %b %Y, %I:%M %p"
        )
        details = [
            ft.Text(f"Description: {narration}"),
            ft.Text(f"Date: {date_display}"),
            ft.Text(f"ID: {transaction_id}"),
            ft.Text(f"Label: {transaction_label}"),
            ft.Text(f"Amount: {masked(amount)}"),
            ft.Text(f"Fee: {masked(fee)}"),
        ]
        if transaction_type == "transfer":
            details.extend([
                ft.Text(f"Transfer ID: {transfer_id}"),
                ft.Text(f"From: {source_name} ({source_type}) - {transaction_type_name('withdrawal', source_type)}"),
                ft.Text(f"To: {destination_name} ({destination_type}) - {transaction_type_name('deposit', destination_type)}"),
            ])
        else:
            details.extend([
                ft.Text(f"Account: {source_name} ({source_type})"),
                ft.Text(f"Action: {transaction_type_name(transaction_type, source_type)}"),
            ])
        page.show_dialog(ft.AlertDialog(
            title=ft.Text("Transaction details"),
            scrollable=True,
            content=ft.Container(width=420, content=ft.Column(details, tight=True, spacing=8)),
            actions=[ft.TextButton("Close", on_click=lambda e: page.pop_dialog())],
        ))

    def render_transaction_rows(transactions, target_list):
        target_list.controls.clear()
        if not transactions:
            target_list.controls.append(
                ft.Container(
                    content=ft.Text(
                        "No transactions found.",
                        color=palette["muted"],
                    ),
                    padding=12,
                    alignment=ft.Alignment.CENTER,
                )
            )
            return

        for transaction in transactions:
            (
            transaction_type,
            timestamp,
            amount,
            fee,
            narration,
            transfer_id,
            tid,
            table,
            transaction_id,
            source_name,
            destination_name,
            transaction_label,
            account_id,
            source_type,
            destination_type,
            ) = transaction
            date_display = datetime.fromisoformat(timestamp).astimezone().strftime(
                "%d %b %Y, %I:%M %p"
            )
            is_deposit = transaction_type == "deposit"
            amount_text = "••••••" if privacy_state["value"] else (
                f"{'+' if is_deposit else ''}{money(amount)}"
            )

            if transaction_type == "transfer":
                target_list.controls.append(ft.Card(
                    bgcolor=palette["transaction_card"],
                    elevation=0,
                    variant=ft.CardVariant.OUTLINED,
                    shape=item_card_shape(),
                    content=ft.Container(
                        padding=10,
                        ink=True,
                        on_click=lambda e, row=transaction: show_transaction_details(row),
                        content=ft.Column([
                            ft.Row([
                                ft.Column([
                                    ft.Text("Account transfer", weight=ft.FontWeight.BOLD),
                                    ft.Text(narration, color=palette["muted"]),
                                    ft.Text(date_display, size=11, color=palette["muted"]),
                                ], expand=True, spacing=4),
                                ft.Column([
                                    ft.Text(
                                        "••••••" if privacy_state["value"] else f"Fee: {money(fee)}",
                                        size=11,
                                        color=palette["muted"],
                                    ),
                                ], horizontal_alignment=ft.CrossAxisAlignment.END, spacing=4),
                            ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                            ft.Divider(color=palette["line"]),
                            ft.Row([
                                ft.Column([
                                    ft.Text(source_name, weight=ft.FontWeight.BOLD),
                                    ft.Text(transaction_type_name("withdrawal", source_type), size=11, color=palette["card_negative"]),
                                    ft.Text(
                                        "••••••" if privacy_state["value"] else money(amount),
                                        weight=ft.FontWeight.BOLD,
                                        color=palette["card_negative"],
                                    ),
                                ], expand=True),
                                ft.Icon(ft.Icons.ARROW_FORWARD, color=palette["muted"]),
                                ft.Column([
                                    ft.Text(destination_name, weight=ft.FontWeight.BOLD),
                                    ft.Text(transaction_type_name("deposit", destination_type), size=11, color=palette["card_positive"]),
                                    ft.Text(
                                        "••••••" if privacy_state["value"] else money(amount),
                                        weight=ft.FontWeight.BOLD,
                                        color=palette["card_positive"],
                                    ),
                                ], expand=True, horizontal_alignment=ft.CrossAxisAlignment.END),
                            ], vertical_alignment=ft.CrossAxisAlignment.CENTER),
                            ft.Text(f"ID: {transaction_id}", size=11, color=palette["muted"]),
                            ft.Row([
                                ft.IconButton(
                                    icon=ft.Icons.EDIT,
                                    icon_color=palette["card_accent"],
                                    tooltip="Edit transfer",
                                    on_click=lambda e, i=tid, a=amount, n=narration,
                                        f=fee, l=transaction_label:
                                        open_edit_transaction("withdrawals", i, a, n, f, l),
                                ),
                                ft.IconButton(
                                    icon=ft.Icons.DELETE_OUTLINE,
                                    icon_color=palette["card_negative"],
                                    tooltip="Delete transfer",
                                    on_click=lambda e, i=tid:
                                        confirm_delete("withdrawals", i),
                                ),
                            ], spacing=0, tight=True),
                        ], spacing=6),
                    ),
                ))
                continue

            target_list.controls.append(ft.Card(
                bgcolor=palette["transaction_card"],
                elevation=0,
                variant=ft.CardVariant.OUTLINED,
                shape=item_card_shape(),
                content=ft.Container(
                    padding=10,
                    ink=True,
                    on_click=lambda e, row=transaction: show_transaction_details(row),
                    content=ft.Row(
                        controls=[
                            ft.Column([
                                ft.Text(narration, weight=ft.FontWeight.BOLD),
                                ft.Text(
                                    f"{transaction_type_name(transaction_type, source_type)} - {source_name}",
                                    size=11,
                                    color=palette["muted"],
                                ),
                                ft.Text(f"Label: {transaction_label}", size=11, color=palette["muted"]),
                                ft.Text(f"ID: {transaction_id}", size=11, color=palette["muted"]),
                                ft.Text(
                                    ("Fee: ••••••" if privacy_state["value"] else f"Fee: {money(fee)}") if fee else "No fee",
                                    size=11,
                                    color=palette["muted"],
                                ),
                                ft.Text(date_display, size=11, color=palette["muted"]),
                            ], expand=True, spacing=4),
                            ft.Column([
                                ft.Text(
                                    amount_text,
                                    color=palette["card_positive"] if is_deposit else palette["card_negative"],
                                    weight=ft.FontWeight.BOLD,
                                ),
                                ft.Row([
                                    ft.IconButton(
                                        icon=ft.Icons.EDIT,
                                        icon_color=palette["card_accent"],
                                        tooltip="Edit transaction",
                                        on_click=lambda e, t=table, i=tid,
                                            a=amount, n=narration, f=fee, l=transaction_label:
                                            open_edit_transaction(t, i, a, n, f, l),
                                    ),
                                    ft.IconButton(
                                        icon=ft.Icons.DELETE_OUTLINE,
                                        icon_color=palette["card_negative"],
                                        tooltip="Delete transaction",
                                        on_click=lambda e, t=table, i=tid:
                                            confirm_delete(t, i),
                                    ),
                                ], spacing=0, tight=True),
                            ], spacing=0, horizontal_alignment=ft.CrossAxisAlignment.END),
                        ],
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    ),
                ),
            ))

    def refresh_transactions():
        transaction_list.controls.clear()

        if view_state["value"] == "dashboard":
            transactions = get_history()
        elif view_state["value"] == "account":
            transactions = get_history(view_state["account_id"])
        elif view_state["value"] == "transactions":
            transactions = []
        else:
            transactions = get_history(view_state["account_id"])
            wanted_type = (
                "deposit" if view_state["value"] == "deposits" else "withdrawal"
            )
            transactions = [row for row in transactions if row[0] == wanted_type]

        visible_transactions = transactions[:view_state["limit"]]
        render_transaction_rows(visible_transactions, transaction_list)
        show_more_button.visible = len(transactions) > view_state["limit"]

    def update_transaction_account_options():
        options = [ft.DropdownOption(key="all", text="All accounts")]
        options.extend(
            ft.DropdownOption(key=str(account_id), text=f"{code} - {name}")
            for account_id, code, name, _, _, _, _ in get_accounts()
        )
        transaction_account_dropdown.options = options

    def apply_transaction_query(e=None):
        try:
            account_value = transaction_account_dropdown.value or "all"
            account_id = None if account_value == "all" else int(account_value)
            start_value = str(transaction_start_input.value or "").strip()
            end_value = str(transaction_end_input.value or "").strip()
            if start_value and "T" not in start_value:
                start_value = f"{start_value}T00:00:00"
            if end_value and "T" not in end_value:
                end_value = f"{end_value}T23:59:59"

            results = query_transactions(
                start_value,
                end_value,
                account_id,
                transaction_limit_input.value,
                "" if transaction_type_dropdown.value == "all" else (transaction_type_dropdown.value or ""),
                "" if transaction_label_dropdown.value == "all" else (transaction_label_dropdown.value or ""),
            )
            transaction_query_list.controls.clear()
            render_transaction_rows(results, transaction_query_list)
            transaction_status.value = f"{len(results)} transaction result(s)"
            transaction_status.color = palette["muted"]
            page.update()
        except (ValueError, sqlite3.Error) as ex:
            transaction_status.value = str(ex)
            transaction_status.color = palette["negative"]
            page.update()

    def _old_unused_history_loop_removed():
        for (
            transaction_type,
            timestamp,
            amount,
            fee,
            narration,
            transfer_id,
            tid,
            table,
            transaction_id,
            source_name,
            destination_name,
        ) in []:
            date_display = datetime.fromisoformat(timestamp).astimezone().strftime(
                "%d %b %Y, %I:%M %p"
            )

            is_deposit = transaction_type == "deposit"
            amount_text = "••••••" if privacy_state["value"] else (
                f"{'+' if is_deposit else ''}{money(amount)}"
            )

            if transaction_type == "transfer":
                transaction_list.controls.append(
                    ft.Card(
                        bgcolor=palette["white"],
                        elevation=0,
                        variant=ft.CardVariant.OUTLINED,
                        shape=ft.RoundedRectangleBorder(radius=0),
                        content=ft.Container(
                            padding=12,
                            content=ft.Column(
                                [
                                    ft.Row(
                                        [
                                            ft.Column(
                                                [
                                                    ft.Text("Account transfer", weight=ft.FontWeight.BOLD),
                                                    ft.Text(narration, color=palette["muted"]),
                                                    ft.Text(f"Label: {transaction_label}", size=11, color=palette["muted"]),
                                                    ft.Text(date_display, size=11, color=palette["muted"]),
                                                ],
                                                expand=True,
                                                spacing=4,
                                            ),
                                            ft.Column(
                                                [
                                                    ft.Text(
                                                        "••••••" if privacy_state["value"] else money(amount),
                                                        weight=ft.FontWeight.BOLD,
                                                        color=palette["blue"],
                                                    ),
                                                    ft.Text(
                                                        "••••••" if privacy_state["value"] else f"Fee: {money(fee)}",
                                                        size=11,
                                                        color=palette["muted"],
                                                    ),
                                                ],
                                                horizontal_alignment=ft.CrossAxisAlignment.END,
                                                spacing=4,
                                            ),
                                        ],
                                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                    ),
                                    ft.Divider(color=palette["line"]),
                                    ft.Row(
                                        [
                                            ft.Column(
                                                [
                                                    ft.Text(source_name, weight=ft.FontWeight.BOLD),
                                                    ft.Text("Withdrawal", size=11, color=palette["negative"]),
                                                ],
                                                expand=True,
                                            ),
                                            ft.Icon(ft.Icons.ARROW_FORWARD, color=palette["muted"]),
                                            ft.Column(
                                                [
                                                    ft.Text(destination_name, weight=ft.FontWeight.BOLD),
                                                    ft.Text("Deposit", size=11, color=palette["positive"]),
                                                ],
                                                expand=True,
                                                horizontal_alignment=ft.CrossAxisAlignment.END,
                                            ),
                                        ],
                                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                    ),
                                    ft.Text(f"ID: {transaction_id}", size=11, color=palette["muted"]),
                                    ft.Row(
                                        [
                                            ft.IconButton(
                                                icon=ft.Icons.EDIT,
                                                icon_color=palette["blue"],
                                                tooltip="Edit transfer",
                                                on_click=lambda e, i=tid:
                                                    open_edit_transaction("withdrawals", i, amount, narration, fee, transaction_label),
                                            ),
                                            ft.IconButton(
                                                icon=ft.Icons.DELETE_OUTLINE,
                                                icon_color=palette["negative"],
                                                tooltip="Delete transfer",
                                                on_click=lambda e, i=tid:
                                                    confirm_delete("withdrawals", i),
                                            ),
                                        ],
                                        spacing=0,
                                        tight=True,
                                    ),
                                ],
                                spacing=10,
                            ),
                        ),
                    )
                )
                continue

            transaction_list.controls.append(
                ft.Card(
                    bgcolor=palette["white"],
                    elevation=0,
                    variant=ft.CardVariant.OUTLINED,
                    shape=ft.RoundedRectangleBorder(radius=0),
                    content=ft.Container(
                        padding=12,
                        content=ft.Row(
                            controls=[
                                ft.Column(
                                    [
                                        ft.Text(
                                            narration,
                                            weight=ft.FontWeight.BOLD,
                                        ),
                                        ft.Text(
                                            f"ID: {transaction_id}",
                                            size=11,
                                            color=palette["muted"],
                                        ),
                                        ft.Text(
                                            f"Fee: {money(fee)}" if fee else "No fee",
                                            size=11,
                                            color=palette["muted"],
                                        ),
                                        ft.Text(
                                            date_display,
                                            size=11,
                                            color=palette["muted"],
                                        ),
                                    ],
                                    expand=True,
                                    spacing=4,
                                ),
                                ft.Text(
                                    amount_text,
                                    color=(
                                        palette["card_positive"]
                                        if is_deposit
                                        else palette["card_negative"]
                                    ),
                                    weight=ft.FontWeight.BOLD,
                                ),
                                ft.Row(
                                    controls=[
                                        ft.IconButton(
                                            icon=ft.Icons.EDIT, # type: ignore
                                            icon_color=palette["blue"],
                                            tooltip="Edit transaction",
                                            on_click=lambda e, t=table, i=tid,
                                                a=amount, n=narration, f=fee:
                                                open_edit_transaction(t, i, a, n, f),
                                        ),
                                        ft.IconButton(
                                            icon=ft.Icons.DELETE_OUTLINE,
                                            icon_color=palette["negative"],
                                            tooltip="Delete transaction",
                                            on_click=lambda e, t=table, i=tid:
                                                confirm_delete(t, i),
                                        ),
                                    ],
                                    spacing=0,
                                    tight=True,
                                ),
                            ],
                            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        ),
                    )
                )
            )

        show_more_button.visible = len(transactions) > view_state["limit"]
        page.update()

    def update_transaction_account_options():
        options = [ft.DropdownOption(key="all", text="All accounts")]
        options.extend(
            ft.DropdownOption(key=str(account_id), text=f"{code} - {name}")
            for account_id, code, name, _, _, _, _ in get_accounts()
        )
        transaction_account_dropdown.options = options

    def apply_transaction_query(e=None):
        try:
            account_value = transaction_account_dropdown.value or "all"
            account_id = None if account_value == "all" else int(account_value)
            start_value = str(transaction_start_input.value or "").strip()
            end_value = str(transaction_end_input.value or "").strip()
            if start_value and "T" not in start_value:
                start_value = f"{start_value}T00:00:00"
            if end_value and "T" not in end_value:
                end_value = f"{end_value}T23:59:59"

            results = query_transactions(
                start_value,
                end_value,
                account_id,
                transaction_limit_input.value,
                "" if transaction_type_dropdown.value == "all" else (transaction_type_dropdown.value or ""),
                "" if transaction_label_dropdown.value == "all" else (transaction_label_dropdown.value or ""),
            )
            transaction_query_list.controls.clear()
            render_transaction_rows(results, transaction_query_list)
            transaction_status.value = f"{len(results)} transaction result(s)"
            transaction_status.color = palette["muted"]
            page.update()
        except (ValueError, sqlite3.Error) as ex:
            transaction_status.value = str(ex)
            transaction_status.color = palette["negative"]
            page.update()

    transaction_search_button = ft.FilledButton(
        "Search",
        icon=ft.Icons.SEARCH,
        bgcolor=palette["blue"],
        color=palette["accent_foreground"],
        elevation=0,
        on_click=apply_transaction_query,
    )

    transactions_card = ft.Card(
        visible=False,
        expand=True,
        bgcolor=palette["white"],
        elevation=0,
        variant=ft.CardVariant.OUTLINED,
        shape=ft.RoundedRectangleBorder(radius=0),
        content=ft.Container(
            expand=True,
            padding=12,
            content=ft.Column(
                [
                    ft.Text("Transactions", size=18, weight=ft.FontWeight.BOLD),
                    ft.ResponsiveRow(
                        [
                            transaction_start_input,
                            transaction_end_input,
                        ],
                        spacing=8, run_spacing=8,
                        vertical_alignment=ft.CrossAxisAlignment.START,
                    ),
                    ft.ResponsiveRow(
                        [
                            transaction_account_dropdown,
                            transaction_type_dropdown,
                            transaction_label_dropdown,
                            transaction_limit_input,
                        ],
                        spacing=8, run_spacing=8,
                        vertical_alignment=ft.CrossAxisAlignment.START,
                    ),
                    ft.Row(
                        [transaction_status, ft.Container(width=0), transaction_search_button],
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Divider(color=palette["line"]),
                    ft.Container(content=transaction_query_list),
                ],
                expand=True,
                spacing=8,
                scroll=ft.ScrollMode.AUTO,
            ),
        ),
    )

    def show_additional(e):
        view_state["limit"] += 10
        refresh_transactions()
        page.update()

    show_more_button.on_click = show_additional

    # ---------------- CHART OF ACCOUNTS ----------------

    account_list = ft.Column(spacing=5, scroll=ft.ScrollMode.AUTO, expand=True)

    def configure_opening_labels(account_type_field, deposit_field, withdrawal_field):
        def update_opening_labels(e=None):
            account_type = account_type_field.value
            deposit_field.label = f"Opening {transaction_type_name('deposit', account_type).lower()}s (PKR)"
            withdrawal_field.label = f"Opening {transaction_type_name('withdrawal', account_type).lower()}s (PKR)"
            if e is not None:
                page.update()

        account_type_field.on_change = update_opening_labels
        update_opening_labels()

    def open_create_account_dialog(e=None):
        code_field = ft.TextField(
            label="Account code",
            hint_text="BANK",
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )
        name_field = ft.TextField(
            label="Account name",
            hint_text="Bank Account",
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )
        opening_deposit_field = ft.TextField(
            label="Opening deposits (PKR)",
            value="0.00",
            keyboard_type=ft.KeyboardType.NUMBER,
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )
        opening_withdrawal_field = ft.TextField(
            label="Opening withdrawals (PKR)",
            value="0.00",
            keyboard_type=ft.KeyboardType.NUMBER,
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )

        account_type_field = ft.Dropdown(
            label="Account type",
            value="Entity",
            options=[
                ft.DropdownOption(key="Entity", text="Entity"),
                ft.DropdownOption(key="Liability", text="Liability"),
            ],
            border_radius=0,
        )

        configure_opening_labels(
            account_type_field, opening_deposit_field, opening_withdrawal_field
        )

        def cancel_create(e):
            page.pop_dialog()

        def save_create(e):
            try:
                account_id = create_account(
                    code_field.value,
                    name_field.value,
                    opening_deposit_field.value,
                    opening_withdrawal_field.value,
                    account_type_field.value or "Entity",
                )
                page.pop_dialog()
                refresh_accounts()
                refresh_all()
                page.show_dialog(ft.AlertDialog(
                    title=ft.Text("Account created"),
                    content=ft.Text(f"Account {account_id} is ready for transactions."),
                ))
            except (ValueError, sqlite3.IntegrityError) as ex:
                page.show_dialog(ft.AlertDialog(
                    title=ft.Text("Could not create account"),
                    content=ft.Text(str(ex)),
                ))

        page.show_dialog(ft.AlertDialog(
            modal=True,
            scrollable=True,
            title=ft.Text("Create account"),
            content=ft.Container(
                width=520,
                content=ft.Column(
                    [
                        account_type_field,
                        code_field,
                        name_field,
                        opening_deposit_field,
                        opening_withdrawal_field,
                    ],
                    spacing=8,
                    tight=True,
                ),
            ),
            actions=[
                ft.TextButton("Cancel", on_click=cancel_create),
                ft.FilledButton("Create", on_click=save_create),
            ],
        ))

    def open_account_config(account_id):
        account = get_account(account_id)
        if not account:
            return

        code_field = ft.TextField(
            label="Account code",
            value="CASH" if account_id == 1 else account[1],
            read_only=account_id == 1,
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )
        name_field = ft.TextField(
            label="Account name",
            value="Cash Account" if account_id == 1 else account[2],
            read_only=account_id == 1,
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )
        opening_deposit_field = ft.TextField(
            label="Opening deposits (PKR)",
            value=f"{account[4]:.2f}",
            keyboard_type=ft.KeyboardType.NUMBER,
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )
        opening_withdrawal_field = ft.TextField(
            label="Opening withdrawals (PKR)",
            value=f"{account[5]:.2f}",
            keyboard_type=ft.KeyboardType.NUMBER,
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )

        account_type_field = ft.Dropdown(
            label="Account type",
            value=("Entity" if account_id == 1 else account[3]),
            disabled=account_id == 1,
            options=[
                ft.DropdownOption(key="Entity", text="Entity"),
                ft.DropdownOption(key="Liability", text="Liability"),
            ],
            border_radius=0,
        )

        configure_opening_labels(
            account_type_field, opening_deposit_field, opening_withdrawal_field
        )

        def cancel_config(e):
            page.pop_dialog()

        def archive_config(e):
            try:
                archive_account(account_id)
                page.pop_dialog()
                refresh_accounts()
                refresh_all()
                page.show_dialog(ft.AlertDialog(
                    title=ft.Text("Account archived"),
                    content=ft.Text("The account is now tucked away. Its history is preserved."),
                ))
            except ValueError as ex:
                page.show_dialog(ft.AlertDialog(
                    title=ft.Text("Could not archive account"),
                    content=ft.Text(str(ex)),
                ))

        def save_config(e):
            try:
                update_account(
                    account_id,
                    code_field.value,
                    name_field.value,
                    opening_deposit_field.value,
                    opening_withdrawal_field.value,
                    account_type_field.value or "Entity",
                )
                page.pop_dialog()
                refresh_accounts()
                refresh_all()
                page.show_dialog(ft.AlertDialog(
                    title=ft.Text("Account updated"),
                    content=ft.Text("Account configuration has been saved."),
                ))
            except (ValueError, sqlite3.IntegrityError) as ex:
                page.show_dialog(ft.AlertDialog(
                    title=ft.Text("Could not update account"),
                    content=ft.Text(str(ex)),
                ))

        page.show_dialog(ft.AlertDialog(
            modal=True,
            scrollable=True,
            title=ft.Text("Configure account"),
            content=ft.Container(
                width=520,
                content=ft.Column(
                    [
                        account_type_field,
                        code_field,
                        name_field,
                        opening_deposit_field,
                        opening_withdrawal_field,
                    ],
                    spacing=8,
                    tight=True,
                ),
            ),
            actions=[
                ft.TextButton(
                    "Archive",
                    on_click=archive_config,
                    visible=account_id != 1,
                ),
                ft.TextButton("Cancel", on_click=cancel_config),
                ft.FilledButton("Save", on_click=save_config),
            ],
        ))

    def refresh_accounts():
        account_list.controls.clear()
        for account_id, code, name, account_type, opening_deposit, opening_withdrawal, _ in get_accounts():
            deposits, withdrawals, balance = get_summary(account_id)
            account_list.controls.append(
                ft.Card(
                    bgcolor=palette["transaction_card"],
                    elevation=0,
                    variant=ft.CardVariant.OUTLINED,
                    shape=item_card_shape(),
                    content=ft.Container(
                        padding=10,
                        content=ft.Column(
                            [
                                ft.Row(
                                    [
                                        ft.Column(
                                            [
                                                ft.Text(name, weight=ft.FontWeight.BOLD),
                                                ft.Text(
                                                    f"{code}  -  {account_type}",
                                                    size=11,
                                                    color=palette["muted"],
                                                ),
                                            ],
                                            expand=True,
                                            spacing=4,
                                        ),
                                        ft.Text(
                                            "••••••" if privacy_state["value"] else money(balance),
                                            weight=ft.FontWeight.BOLD,
                                            color=(
                                                palette["positive"]
                                                if balance >= 0
                                                else palette["negative"]
                                            ),
                                        ),
                                    ],
                                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                ),
                                ft.Row(
                                    [
                                        ft.OutlinedButton(
                                            "Configure",
                                            icon=ft.Icons.SETTINGS_OUTLINED,
                                            on_click=lambda e, aid=account_id:
                                                open_account_config(aid),
                                        ),
                                        ft.OutlinedButton(
                                            "Open account",
                                            icon=ft.Icons.ACCOUNT_BALANCE_WALLET,
                                            on_click=lambda e, aid=account_id:
                                                change_view("account", aid),
                                        ),
                                        ft.FilledButton(
                                            "Add transaction",
                                            icon=ft.Icons.ADD,
                                            bgcolor=palette["blue"],
                                            color=palette["accent_foreground"],
                                            on_click=lambda e, aid=account_id:
                                                open_transaction_dialog(aid),
                                        ),
                                    ],
                                    wrap=True,
                                    spacing=6,
                                    run_spacing=4,
                                ),
                            ],
                            spacing=8,
                        ),
                    ),
                )
            )
        if hasattr(page, "update"):
            page.update()

    add_account_button = ft.FilledButton(
        "Create account",
        icon=ft.Icons.ADD,
        bgcolor=palette["blue"],
        color=palette["accent_foreground"],
        elevation=0,
        on_click=open_create_account_dialog,
    )

    accounts_card = ft.Card(
        visible=False,
        expand=True,
        bgcolor=palette["white"],
        elevation=0,
        variant=ft.CardVariant.OUTLINED,
        shape=ft.RoundedRectangleBorder(radius=0),
        content=ft.Container(
            expand=True,
            padding=12,
            content=ft.Column(
                [
                    account_list,
                    ft.Row(
                        [add_account_button],
                        alignment=ft.MainAxisAlignment.END,
                    ),
                ],
                expand=True,
                spacing=8,
            ),
        ),
    )

    # ---------------- EDIT AND DELETE ----------------

    def open_transaction_dialog(account_id, default_type="deposit"):
        account = get_account(account_id)
        if not account:
            page.show_dialog(ft.AlertDialog(
                title=ft.Text("Account not found"),
                content=ft.Text("Choose a valid account."),
            ))
            return

        type_field = ft.Dropdown(
            label="Transaction type",
            value=default_type,
            options=[
                ft.DropdownOption(key="deposit", text=transaction_type_name("deposit", account[3])),
                ft.DropdownOption(key="withdrawal", text=transaction_type_name("withdrawal", account[3])),
            ],
            border_radius=0,
            border=ft.OutlineInputBorder(
                border_radius=0,
                side=ft.BorderSide(color=palette["line"]),
            ),
        )
        amount_field = ft.TextField(
            label="Amount (PKR)",
            hint_text="0.00",
            keyboard_type=ft.KeyboardType.NUMBER,
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )
        narration_field = ft.TextField(
            label="Description",
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )
        label_field = ft.Dropdown(
            label="Transaction label",
            value="general",
            options=[
                ft.DropdownOption(key="general", text="General"),
                ft.DropdownOption(key="expense", text="Expense - General expenses"),
                ft.DropdownOption(key="credit_give", text="Credit give - Loan given"),
                ft.DropdownOption(key="credit_take", text="Credit take - Loan received"),
            ],
            border_radius=0,
        )
        fee_field = ft.TextField(
            label="Fee (PKR)",
            value="0.00",
            keyboard_type=ft.KeyboardType.NUMBER,
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )
        related_options = [
            ft.DropdownOption(key="", text="No related account")
        ] + [
            ft.DropdownOption(key=str(other_id), text=f"{other_code} - {other_name}")
            for other_id, other_code, other_name, _, _, _, _ in get_accounts()
            if other_id != account_id
        ]
        related_field = ft.Dropdown(
            label="Other account (optional transfer)",
            value="",
            options=related_options,
            border_radius=0,
            border=ft.OutlineInputBorder(
                border_radius=0,
                side=ft.BorderSide(color=palette["line"]),
            ),
        )

        def cancel_transaction(e):
            page.pop_dialog()
            page.update()

        def save_transaction(e):
            try:
                amount = float(amount_field.value)
                if not math.isfinite(amount) or amount <= 0:
                    raise ValueError("Amount must be finite and greater than zero")
                narration = str(narration_field.value or "").strip()
                transaction_label = label_field.value or "general"
                fee = float(fee_field.value or 0)
                if not narration:
                    raise ValueError("Please enter a transaction description")

                transaction_type = type_field.value or "deposit"
                related_value = related_field.value or ""

                if related_value:
                    related_account_id = int(related_value)
                    if transaction_type == "deposit":
                        create_transfer(
                            amount,
                            narration,
                            related_account_id,
                            account_id,
                            fee,
                            transaction_label,
                        )
                    else:
                        create_transfer(
                            amount,
                            narration,
                            account_id,
                            related_account_id,
                            fee,
                            transaction_label,
                        )
                else:
                    add_transaction(
                        "deposits" if transaction_type == "deposit" else "withdrawals",
                        amount,
                        narration,
                        account_id,
                        fee,
                        transaction_label,
                    )

                page.pop_dialog()
                refresh_all()
                refresh_accounts()
                page.show_dialog(ft.AlertDialog(
                    title=ft.Text("Transaction saved"),
                    content=ft.Text("The account transaction has been recorded."),
                ))
            except (ValueError, sqlite3.Error) as ex:
                page.show_dialog(ft.AlertDialog(
                    title=ft.Text("Could not save transaction"),
                    content=ft.Text(str(ex)),
                ))

        page.show_dialog(ft.AlertDialog(
            modal=True,
            scrollable=True,
            title=ft.Text(f"Transaction - {account[2]}"),
            content=ft.Container(
                width=520,
                content=ft.Column(
                    controls=[
                        type_field,
                        amount_field,
                        narration_field,
                        fee_field,
                        label_field,
                        related_field,
                    ],
                    spacing=8,
                    tight=True,
                ),
            ),
            actions=[
                ft.TextButton("Cancel", on_click=cancel_transaction),
                ft.FilledButton("Save", on_click=save_transaction),
            ],
        ))

    def open_edit_transaction(table, transaction_id, amount, narration, fee=0, label="general"):
        edit_amount = ft.TextField(
            label="Amount",
            value=f"{abs(amount):.2f}",
            keyboard_type=ft.KeyboardType.NUMBER,
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )
        edit_narration = ft.TextField(
            label="Description",
            value=narration,
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )
        edit_label = ft.Dropdown(
            label="Transaction label",
            value=label if label in ("general", "expense", "credit_give", "credit_take") else "general",
            options=[
                ft.DropdownOption(key="general", text="General"),
                ft.DropdownOption(key="expense", text="Expense - General expenses"),
                ft.DropdownOption(key="credit_give", text="Credit give - Loan given"),
                ft.DropdownOption(key="credit_take", text="Credit take - Loan received"),
            ],
            border_radius=0,
        )
        edit_fee = ft.TextField(
            label="Fee (PKR)",
            value=f"{float(fee or 0):.2f}",
            keyboard_type=ft.KeyboardType.NUMBER,
            border_radius=0,
            border_color=palette["line"],
            focused_border_color=palette["blue"],
        )

        def cancel_edit(e):
            page.pop_dialog()
            page.update()

        def save_edit(e):
            try:
                edited_amount = float(edit_amount.value)
                if edited_amount <= 0:
                    raise ValueError("Amount must be greater than zero")

                edited_fee = float(edit_fee.value or 0)
                if not math.isfinite(edited_fee) or edited_fee < 0:
                    raise ValueError("Fee must be finite and zero or greater")

                update_transaction(
                    table,
                    transaction_id,
                    edited_amount,
                    edit_narration.value,
                    edited_fee,
                    edit_label.value or "general",
                )
                page.pop_dialog()
                refresh_all()
                page.show_dialog(
                    ft.AlertDialog(
                        title=ft.Text("Transaction updated"),
                        content=ft.Text("The transaction has been updated."),
                    )
                )
            except (ValueError, sqlite3.Error) as ex:
                page.show_dialog(
                    ft.AlertDialog(
                        title=ft.Text("Could not update transaction"),
                        content=ft.Text(str(ex)),
                    )
                )

        page.show_dialog(
            ft.AlertDialog(
                modal=True,
                scrollable=True,
                title=ft.Text("Edit transaction"),
                content=ft.Container(
                    width=420,
                    content=ft.Column(
                        controls=[
                            edit_amount,
                            edit_narration,
                            edit_fee,
                            edit_label,
                        ],
                        spacing=8,
                        tight=True,
                        alignment=ft.MainAxisAlignment.START,
                    ),
                ),
                actions=[
                    ft.TextButton("Cancel", on_click=cancel_edit),
                    ft.FilledButton("Save", on_click=save_edit),
                ],
            )
        )

    def confirm_delete(table, transaction_id):

        def delete_confirmed(e):
            delete_transaction(table, transaction_id)
            page.pop_dialog()
            refresh_all()

        def cancel(e):
            page.pop_dialog()
            page.update()

        page.show_dialog(
            ft.AlertDialog(
                modal=True,
                title=ft.Text("Delete transaction?"),
                content=ft.Text(
                    "This transaction will be permanently deleted."
                ),
                actions=[
                    ft.TextButton("Cancel", on_click=cancel),
                    ft.TextButton(
                        "Delete",
                        on_click=delete_confirmed
                    )
                ]
            )
        )

    # ---------------- ADD TRANSACTION ----------------

    def add_record(e):

        try:
            amount = float(amount_input.value)
            if amount <= 0:
                raise ValueError
            narration = narration_input.value.strip()

            if not narration:
                page.show_dialog(
                    ft.AlertDialog(
                        title=ft.Text("Missing narration"),
                        content=ft.Text(
                            "Please enter a transaction description."
                        )
                    )
                )
                return

            table = (
                "deposits"
                if view_state["value"] == "deposits"
                else "withdrawals"
            )

            add_transaction(
                table,
                amount,
                narration,
                view_state["account_id"],
            )

            amount_input.value = ""
            narration_input.value = ""

            refresh_all()

            page.show_dialog(
                ft.AlertDialog(
                    title=ft.Text("Success"),
                    content=ft.Text("Transaction recorded successfully.")
                )
            )

        except ValueError:
            page.show_dialog(
                ft.AlertDialog(
                    title=ft.Text("Invalid amount"),
                    content=ft.Text(
                        "Please enter a valid amount greater than zero."
                    )
                )
            )

        except Exception as ex:
            page.show_dialog(
                ft.AlertDialog(
                    title=ft.Text("Database error"),
                    content=ft.Text(str(ex))
                )
            )

    async def export_database_clicked(e):
        try:
            database_bytes = create_database_export_bytes()
            export_date = datetime.now().astimezone().strftime("%Y-%m-%d")
            destination = await file_picker.save_file(
                dialog_title="Export database",
                file_name=f"accounts-{export_date}.db",
                file_type=ft.FilePickerFileType.CUSTOM,
                allowed_extensions=["db"],
                src_bytes=database_bytes,
            )
            if destination is None and not page.web:
                return
            message = (
                f"Saved to {destination}"
                if destination
                else "The database download has started."
            )
            page.show_dialog(
                ft.AlertDialog(
                    title=ft.Text("Database exported"),
                    content=ft.Text(message),
                )
            )
        except Exception as ex:
            page.show_dialog(
                ft.AlertDialog(
                    title=ft.Text("Database export failed"),
                    content=ft.Text(str(ex)),
                )
            )

    async def export_csv_clicked(e):
        try:
            csv_bytes = create_ledger_csv_bytes()
            export_date = datetime.now().astimezone().strftime("%Y-%m-%d")
            destination = await file_picker.save_file(
                dialog_title="Export ledger CSV",
                file_name=f"pledger-ledger-{export_date}.csv",
                file_type=ft.FilePickerFileType.CUSTOM,
                allowed_extensions=["csv"],
                src_bytes=csv_bytes,
            )
            if destination is None and not page.web:
                return
            message = (
                f"Saved to {destination}"
                if destination
                else "The ledger download has started."
            )
            page.show_dialog(
                ft.AlertDialog(
                    title=ft.Text("Ledger exported"),
                    content=ft.Text(message),
                )
            )
        except Exception as ex:
            page.show_dialog(
                ft.AlertDialog(
                    title=ft.Text("Ledger export failed"),
                    content=ft.Text(str(ex)),
                )
            )

    # ---------------- TABS ----------------

    def change_view(view_name, account_id=None):
        view_state["value"] = view_name
        view_state["limit"] = 10
        if account_id is not None:
            view_state["account_id"] = account_id

        if view_state["value"] == "dashboard":
            page_title.value = ""
        elif view_state["value"] == "transactions":
            page_title.value = "Transactions"
            update_transaction_account_options()
            apply_transaction_query()
        elif view_state["value"] == "accounts":
            page_title.value = "Chart of Accounts"
            refresh_accounts()
        elif view_state["value"] == "account":
            account = get_account(view_state["account_id"])
            page_title.value = account[2] if account else "Account"
        elif view_state["value"] == "deposits":
            account = get_account(view_state["account_id"])
            account_type = account[3] if account else "Entity"
            page_title.value = f"{transaction_type_name('deposit', account_type)} - {account[2] if account else 'Account'}"
        elif view_state["value"] == "withdrawals":
            account = get_account(view_state["account_id"])
            account_type = account[3] if account else "Entity"
            action = "Increase" if account_type == "Liability" else "Withdraw"
            page_title.value = f"{action} - {account[2] if account else 'Account'}"
        else:
            page_title.value = "Settings"

        summary.visible = view_state["value"] in ("dashboard", "account")
        account_transaction_button.visible = view_state["value"] == "account"
        entry_card.visible = view_state["value"] in ("deposits", "withdrawals")
        settings_card.visible = view_state["value"] == "settings"
        accounts_card.visible = view_state["value"] == "accounts"
        transactions_card.visible = view_state["value"] == "transactions"
        history_title.visible = view_state["value"] in ("dashboard", "account", "deposits", "withdrawals")
        history_container.visible = view_state["value"] in ("dashboard", "account", "deposits", "withdrawals")
        show_more_row.visible = view_state["value"] in ("dashboard", "account", "deposits", "withdrawals")
        update_navigation_selection()
        menu_scrim.visible = False
        menu_panel.visible = False
        refresh_all()

    def open_drawer(e):
        menu_scrim.visible = True
        menu_panel.visible = True
        page.update()

    def close_menu(e=None):
        menu_scrim.visible = False
        menu_panel.visible = False
        page.update()

    def make_menu_destination(view_name, label, icon):
        selected = view_state["value"] == view_name
        return ft.Container(
            height=48,
            padding=ft.Padding.symmetric(horizontal=16),
            border_radius=0,
            bgcolor=palette["blue_light"] if selected else palette["white"],
            ink=True,
            on_click=lambda e, selected_view=view_name:
                change_view(selected_view),
            content=ft.Row(
                [
                    ft.Icon(
                        icon,
                        color=palette["accent_ink"] if selected else palette["muted"],
                        size=20,
                    ),
                    ft.Text(
                        label,
                        color=palette["ink"],
                        weight=(
                            ft.FontWeight.BOLD
                            if selected
                            else ft.FontWeight.NORMAL
                        ),
                    ),
                ],
                spacing=12,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
        )

    nav_buttons = {
        "dashboard": make_menu_destination(
            "dashboard", "Dashboard", ft.Icons.DASHBOARD_OUTLINED
        ),
        "transactions": make_menu_destination(
            "transactions", "Transactions", ft.Icons.RECEIPT_LONG
        ),
        "accounts": make_menu_destination(
            "accounts", "Accounts", ft.Icons.ACCOUNT_BALANCE
        ),
    }
    settings_button = make_menu_destination(
        "settings", "Settings", ft.Icons.SETTINGS_OUTLINED
    )

    def update_navigation_selection():
        for view_name, button in nav_buttons.items():
            selected = view_state["value"] == view_name
            button.bgcolor = (
                palette["blue_light"] if selected else palette["white"]
            )
            icon, label = button.content.controls  # type: ignore
            icon.color = palette["accent_ink"] if selected else palette["muted"]
            label.color = palette["ink"]
            label.weight = (
                ft.FontWeight.BOLD if selected else ft.FontWeight.NORMAL
            )

        selected = view_state["value"] == "settings"
        settings_button.bgcolor = (
            palette["blue_light"] if selected else palette["white"]
        )
        icon, label = settings_button.content.controls  # type: ignore
        icon.color = palette["accent_ink"] if selected else palette["muted"]
        label.color = palette["ink"]
        label.weight = (
            ft.FontWeight.BOLD if selected else ft.FontWeight.NORMAL
        )

    menu_close_button = ft.IconButton(
        icon=ft.Icons.CLOSE,
        tooltip="Close menu",
        style=ft.ButtonStyle(
            shape=ft.RoundedRectangleBorder(radius=0),
        ),
        on_click=close_menu,
    )
    menu_title = ft.Text(
        "Pledger",
        size=20,
        weight=ft.FontWeight.BOLD,
        color=palette["ink"],
    )
    main_screen_button = ft.Container(
        height=48,
        padding=ft.Padding.symmetric(horizontal=16),
        border_radius=0,
        bgcolor=palette["white"],
        ink=True,
        on_click=lambda e: return_to_database_startup(e),
        content=ft.Row(
            [
                ft.Icon(
                    ft.Icons.STORAGE,
                    color=palette["muted"],
                    size=20,
                ),
                ft.Text(
                    "Main screen",
                    color=palette["ink"],
                ),
            ],
            spacing=12,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        ),
    )
    menu_panel = ft.Container(
        visible=False,
        left=0,
        top=0,
        bottom=0,
        width=300,
        bgcolor=palette["white"],
        border_radius=0,
        content=ft.Column(
            [
                ft.Container(
                    height=64,
                    padding=ft.Padding.symmetric(horizontal=16),
                    content=ft.Row(
                        [
                            menu_title,
                            ft.Container(expand=True),
                            menu_close_button,
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                ),
                ft.Divider(color=palette["line"], height=1),
                nav_buttons["dashboard"],
                nav_buttons["transactions"],
                nav_buttons["accounts"],
                ft.Container(expand=True),
                ft.Divider(color=palette["line"], height=1),
                main_screen_button,
                settings_button,
                ft.Container(height=16),
            ],
            expand=True,
            spacing=0,
        ),
    )
    menu_scrim = ft.Container(
        visible=False,
        left=0,
        top=0,
        right=0,
        bottom=0,
        bgcolor="#66000000",
        on_click=close_menu,
    )
    update_navigation_selection()

    def privacy_changed(e):
        privacy_state["value"] = e.control.value
        set_app_setting("hide_balances", "1" if e.control.value else "0")
        refresh_all()

    privacy_switch = ft.Switch(
        label="Hide balances",
        value=privacy_state["value"],
        active_color=palette["accent_ink"],
        on_change=privacy_changed,
    )

    def appearance_changed(e):
        set_app_setting("dark_theme", "1" if e.control.value else "0")
        apply_appearance(e.control.value)

    appearance_switch = ft.Switch(
        label="Dark mode",
        value=appearance_state["dark"],
        active_color=palette["accent_ink"],
        on_change=appearance_changed,
    )
    accent_input = ft.TextField(
        label="Accent color",
        hint_text="#426FC2",
        value=appearance_state["accent"],
        dense=True,
        expand=True,
        max_width=150,
        max_length=7,
    )
    accent_status = ft.Text(accent_load_error, color=palette["negative"], size=12)

    def save_accent(e):
        try:
            color = normalize_accent_color(accent_input.value)
            set_app_setting("accent_color", color)
        except (ValueError, sqlite3.Error) as ex:
            accent_status.value = str(ex)
            accent_status.color = palette["negative"]
            page.update()
            return
        appearance_state["accent"] = color
        accent_input.value = color
        accent_status.value = "Accent saved for this database."
        accent_status.color = palette["muted"]
        apply_appearance(appearance_state["dark"])

    def reset_accent(e):
        accent_input.value = light_palette["blue"]
        save_accent(e)

    accent_save_button = ft.FilledButton("Save color", on_click=save_accent)
    accent_reset_button = ft.OutlinedButton("Reset", on_click=reset_accent)
    settings_heading = ft.Text(
        "Appearance",
        size=18,
        weight=ft.FontWeight.BOLD,
    )
    settings_description = ft.Text(
        "Choose a light or dark color theme.",
        color=palette["muted"],
    )
    settings_divider = ft.Divider(color=palette["line"])
    settings_privacy_heading = ft.Text(
        "Privacy",
        size=18,
        weight=ft.FontWeight.BOLD,
    )
    settings_privacy_description = ft.Text(
        "Hide balances and transaction amounts from view.",
        color=palette["muted"],
    )
    privacy_divider = ft.Divider(color=palette["line"])
    data_divider = ft.Divider(color=palette["line"])

    new_password_input = ft.TextField(
        label="New database password",
        password=True,
        can_reveal_password=True,
        border=create_field_border(),  # type: ignore
        col={"xs": 12, "sm": 6},
        dense=True,
    )
    confirm_password_input = ft.TextField(
        label="Confirm password",
        password=True,
        can_reveal_password=True,
        border=create_field_border(),  # type: ignore
        col={"xs": 12, "sm": 6},
        dense=True,
    )

    def save_database_password(e):
        password = new_password_input.value or ""
        confirmation = confirm_password_input.value or ""
        if len(password) < 4:
            page.show_dialog(ft.AlertDialog(
                title=ft.Text("Password too short"),
                content=ft.Text("Use at least 4 characters."),
            ))
            return
        if password != confirmation:
            page.show_dialog(ft.AlertDialog(
                title=ft.Text("Passwords do not match"),
                content=ft.Text("Enter the same password in both fields."),
            ))
            return

        set_app_setting("password_hash", hash_password(password))
        new_password_input.value = ""
        confirm_password_input.value = ""
        page.show_dialog(ft.AlertDialog(
            title=ft.Text("Database password saved"),
            content=ft.Text("This database will require the password next time."),
        ))

    save_password_button = ft.FilledButton(
        "Save database password",
        icon=ft.Icons.LOCK_OUTLINE,
        bgcolor=palette["blue"],
        color=palette["accent_foreground"],
        elevation=0,
        on_click=save_database_password,
    )
    choose_database_button = ft.OutlinedButton(
        "Choose database",
        icon=ft.Icons.STORAGE,
        on_click=lambda e: return_to_database_startup(),
    )
    export_database_button = ft.OutlinedButton(
        "Export database",
        icon=ft.Icons.DOWNLOAD,
        on_click=export_database_clicked,
    )
    export_csv_button = ft.OutlinedButton(
        "Export ledger CSV",
        icon=ft.Icons.DOWNLOAD,
        on_click=export_csv_clicked,
    )
    settings_card = ft.Card(
        visible=False,
        expand=True,
        bgcolor=palette["white"],
        elevation=0,
        variant=ft.CardVariant.OUTLINED,
        shape=ft.RoundedRectangleBorder(radius=0),
        content=ft.Container(
            expand=True,
            padding=12,
            content=ft.Column(
                [
                    settings_heading,
                    settings_description,
                    privacy_divider,
                    ft.Row(
                        [appearance_switch, accent_input],
                        spacing=8,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Row(
                        [accent_save_button, accent_reset_button],
                        wrap=True,
                        spacing=8,
                        run_spacing=4,
                    ),
                    accent_status,
                    settings_privacy_heading,
                    settings_privacy_description,
                    privacy_switch,
                    settings_divider,
                    ft.Text(
                        "Database password",
                        size=18,
                        weight=ft.FontWeight.BOLD,
                    ),
                    ft.Text(
                        "Set or change the password required when opening this database.",
                        color=palette["muted"],
                    ),
                    ft.ResponsiveRow(
                        [new_password_input, confirm_password_input],
                        spacing=8, run_spacing=8,
                        vertical_alignment=ft.CrossAxisAlignment.START,
                    ),
                    ft.Row(
                        [save_password_button],
                        alignment=ft.MainAxisAlignment.END,
                    ),
                    data_divider,
                    ft.Text(
                        "Data management",
                        size=18,
                        weight=ft.FontWeight.BOLD,
                    ),
                    ft.Row(
                        [
                            choose_database_button,
                            export_database_button,
                            export_csv_button,
                        ],
                        wrap=True,
                    ),
                ],
                expand=True,
                spacing=8,
                scroll=ft.ScrollMode.AUTO,
            ),
        ),
    )

    # ---------------- UI ----------------

    def refresh_all():
        refresh_summary()
        refresh_transactions()
        if view_state["value"] == "transactions":
            apply_transaction_query()
        page.update()

    summary_heading = ft.Text(
        "NET BALANCE",
        color=palette["muted"],
        size=12,
    )
    summary_divider = ft.Divider(color=palette["line"])
    deposits_label = ft.Text("Total Deposits", color=palette["muted"])
    withdrawals_label = ft.Text("Total Withdrawals", color=palette["muted"])
    account_transaction_button = ft.FilledButton(
        "Add transaction",
        icon=ft.Icons.ADD,
        bgcolor=palette["blue"],
        color=palette["accent_foreground"],
        visible=False,
        on_click=lambda e: open_transaction_dialog(view_state["account_id"]),
    )

    summary = ft.Card(
        visible=True,
        bgcolor=palette["white"],
        elevation=0,
        variant=ft.CardVariant.OUTLINED,
        shape=ft.RoundedRectangleBorder(radius=0),
        content=ft.Container(
            padding=12,
            content=ft.Column(
                [
                    summary_heading,
                    balance_text,
                    summary_divider,
                    ft.Row(
                        [
                            ft.Column([
                                deposits_label,
                                deposits_text,
                            ], expand=True),
                            ft.Column([
                                withdrawals_label,
                                withdrawals_text,
                            ], expand=True),
                        ]
                    ),
                    account_transaction_button,
                ],
                spacing=8,
            ),
        ),
    )

    save_button = ft.FilledButton(
        "Save Transaction",
        icon=ft.Icons.SAVE,
        bgcolor=palette["blue"],
        color=palette["accent_foreground"],
        elevation=0,
        on_click=add_record,
    )

    entry_card_heading = ft.Text(
        "New Transaction",
        size=18,
        weight=ft.FontWeight.BOLD,
        color=palette["ink"],
    )
    entry_card = ft.Card(
        visible=False,
        bgcolor=palette["white"],
        elevation=0,
        variant=ft.CardVariant.OUTLINED,
        shape=ft.RoundedRectangleBorder(radius=0),
        content=ft.Container(
            padding=12,
            content=ft.Column(
                [
                    entry_card_heading,
                    ft.ResponsiveRow(
                        [amount_input, narration_input],
                        spacing=8, run_spacing=8,
                        vertical_alignment=ft.CrossAxisAlignment.START
                    ),
                    ft.Row(
                        [
                            save_button,
                        ],
                        alignment=ft.MainAxisAlignment.END
                    )
                ]
            )
        )
    )

    header = ft.Container(
        bgcolor=palette["blue"],
        height=52,
        padding=ft.Padding.symmetric(horizontal=8),
        content=ft.Row(
            [
                ft.IconButton(
                    icon=ft.Icons.MENU,
                    icon_color=palette["accent_foreground"],
                    tooltip="Open menu",
                    style=ft.ButtonStyle(
                        shape=ft.RoundedRectangleBorder(radius=0),
                    ),
                    on_click=open_drawer,
                ),
                page_title,
            ],
            alignment=ft.MainAxisAlignment.START,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        ),
    )

    history_title = ft.Text(
        "Recent Transactions",
        size=18,
        weight=ft.FontWeight.BOLD,
    )
    history_container = ft.Container(
        content=transaction_list,
        expand=True,
    )
    show_more_row = ft.Row(
        [show_more_button],
        alignment=ft.MainAxisAlignment.CENTER,
    )

    def apply_appearance(dark):
        appearance_state["dark"] = dark
        palette.clear()
        palette.update(build_palette(dark, appearance_state["accent"]))
        page.theme_mode = ft.ThemeMode.DARK if dark else ft.ThemeMode.LIGHT
        page.theme = ft.Theme(color_scheme_seed=palette["blue"])
        page.dark_theme = ft.Theme(color_scheme_seed=palette["blue"])
        page.bgcolor = palette["canvas"]

        amount_input.bgcolor = palette["white"]
        amount_input.border = create_field_border() # type: ignore
        narration_input.bgcolor = palette["white"]
        narration_input.border = create_field_border() # type: ignore
        new_password_input.bgcolor = palette["white"]
        new_password_input.border = create_field_border() # type: ignore
        confirm_password_input.bgcolor = palette["white"]
        confirm_password_input.border = create_field_border() # type: ignore
        startup_password.border = create_field_border() # type: ignore
        startup_screen.bgcolor = palette["canvas"]
        startup_screen.content.bgcolor = palette["white"] # type: ignore
        startup_screen.content.border = ft.Border.all(1, palette["line"]) # type: ignore
        startup_title.color = palette["ink"]
        startup_status.color = (
            palette["negative"]
            if startup_status.value.startswith(("Incorrect", "Could not"))
            else palette["muted"]
        )
        header.bgcolor = palette["blue"]
        header.content.controls[0].icon_color = palette["accent_foreground"] # type: ignore
        summary.bgcolor = palette["white"]
        entry_card.bgcolor = palette["white"]
        settings_card.bgcolor = palette["white"]
        menu_panel.bgcolor = palette["white"]
        menu_title.color = palette["ink"]
        main_screen_button.bgcolor = palette["white"]
        main_screen_button.content.controls[0].color = palette["muted"] # type: ignore
        main_screen_button.content.controls[1].color = palette["ink"] # type: ignore
        update_navigation_selection()
        save_button.bgcolor = palette["blue"]
        save_button.color = palette["accent_foreground"]
        transaction_search_button.bgcolor = palette["blue"]
        transaction_search_button.color = palette["accent_foreground"]
        save_password_button.bgcolor = palette["blue"]
        save_password_button.color = palette["accent_foreground"]
        account_transaction_button.bgcolor = palette["blue"]
        account_transaction_button.color = palette["accent_foreground"]
        unlock_button.bgcolor = palette["blue"]
        unlock_button.color = palette["accent_foreground"]
        privacy_switch.active_color = palette["accent_ink"]
        appearance_switch.active_color = palette["accent_ink"]
        summary_heading.color = palette["muted"]
        deposits_label.color = palette["muted"]
        withdrawals_label.color = palette["muted"]
        summary_divider.color = palette["line"]
        settings_heading.color = palette["ink"]
        settings_description.color = palette["muted"]
        settings_divider.color = palette["line"]
        settings_privacy_heading.color = palette["ink"]
        entry_card_heading.color = palette["ink"]
        settings_privacy_description.color = palette["muted"]
        privacy_divider.color = palette["line"]
        data_divider.color = palette["line"]
        accounts_card.bgcolor = palette["white"]
        transactions_card.bgcolor = palette["white"]
        transaction_start_input.bgcolor = palette["white"]
        transaction_start_input.border = create_field_border() # type: ignore
        transaction_end_input.bgcolor = palette["white"]
        transaction_end_input.border = create_field_border() # type: ignore
        transaction_limit_input.bgcolor = palette["white"]
        transaction_limit_input.border = create_field_border() # type: ignore
        history_title.color = palette["ink"]
        page_title.color = palette["accent_foreground"]
        add_account_button.bgcolor = palette["blue"]
        add_account_button.color = palette["accent_foreground"]
        refresh_accounts()
        refresh_all()

    app_stack = ft.Stack(
        controls=[
            ft.Column(
                [
                    header,
                    summary,
                    entry_card,
                    settings_card,
                    accounts_card,
                    transactions_card,
                    history_title,
                    history_container,
                    show_more_row,
                ],
                expand=True,
                spacing=8,
            ),
            menu_scrim,
            menu_panel,
        ],
        fit=ft.StackFit.EXPAND,
        expand=True,
        visible=False,
    )

    startup_password = ft.TextField(
        label="Database password",
        password=True,
        can_reveal_password=True,
        border_radius=0,
        visible=False,
    )
    startup_title = ft.Text(
        "Pledger",
        size=28,
        weight=ft.FontWeight.BOLD,
        color=palette["ink"],
    )
    startup_status = ft.Text(
        "Choose a database or create a new one.",
        color=palette["muted"],
        text_align=ft.TextAlign.CENTER,
    )
    unlock_button = ft.FilledButton(
        "Unlock",
        icon=ft.Icons.LOCK_OPEN,
        bgcolor=palette["blue"],
        color=palette["accent_foreground"],
        elevation=0,
        visible=False,
    )

    startup_buttons = ft.Row(wrap=True, alignment=ft.MainAxisAlignment.CENTER)
    local_database_selector = ft.Dropdown(
        label="Local database",
        visible=is_android,
        width=280,
    )
    server_database_path = ft.TextField(
        label="Database path on server",
        hint_text="Enter an absolute server file path",
        visible=is_web,
        width=460,
    )

    def update_local_database_options():
        if is_android:
            local_database_selector.options = [
                ft.DropdownOption(key=path.name, text=path.name)
                for path in sorted(android_storage_directory().glob("*.db"))
            ]
            local_database_selector.value = DB_PATH.name

    update_local_database_options()

    def return_to_database_startup(e=None):
        close_menu()
        update_local_database_options()
        startup_status.value = "Choose a database or create a new one."
        startup_status.color = palette["muted"]
        startup_password.value = ""
        startup_password.visible = False
        unlock_button.visible = False
        startup_buttons.visible = True
        server_database_path.visible = is_web
        app_stack.visible = False
        startup_screen.visible = True
        page.update()

    def show_app():
        saved = get_app_setting("accent_color", "")
        try:
            appearance_state["accent"] = normalize_accent_color(saved) if saved else light_palette["blue"]
            accent_status.value = ""
        except ValueError as ex:
            appearance_state["accent"] = light_palette["blue"]
            accent_status.value = f"Saved accent color is invalid: {ex}"
            accent_status.color = palette["negative"]
        accent_input.value = appearance_state["accent"]
        startup_screen.visible = False
        app_stack.visible = True
        apply_appearance(appearance_state["dark"])
        refresh_all()

    def unlock_app(e=None):
        password = startup_password.value or ""
        stored_hash = get_app_setting("password_hash")
        if stored_hash and not verify_password(password, stored_hash):
            startup_status.value = "Incorrect password."
            startup_status.color = palette["negative"]
            page.update()
            return
        show_app()

    unlock_button.on_click = unlock_app

    async def open_database_clicked(e):
        global DB_PATH
        if is_web:
            try:
                DB_PATH = select_server_database(server_database_path.value)
            except (OSError, sqlite3.Error, ValueError) as ex:
                startup_status.value = f"Could not open database: {ex}"
                startup_status.color = palette["negative"]
                page.update()
                return
            finish_open_database()
            return

        selected = await file_picker.pick_files(
            dialog_title="Open Pledger database",
            file_type=ft.FilePickerFileType.CUSTOM,
            allowed_extensions=["db", "sqlite", "sqlite3"],
            allow_multiple=False,
            with_data=is_android,
        )
        if not selected:
            return

        if is_android:
            try:
                if selected[0].bytes is None:
                    raise ValueError("Could not read the selected database.")
                DB_PATH = android_select_database(selected[0].bytes)
            except (OSError, sqlite3.Error, ValueError) as ex:
                startup_status.value = f"Could not open database: {ex}"
                startup_status.color = palette["negative"]
                page.update()
                return
        else:
            path = selected[0].path
            if not path:
                startup_status.value = "Could not read the selected database path."
                startup_status.color = palette["negative"]
                page.update()
                return
            DB_PATH = Path(path).resolve()
            initialize_database()

        finish_open_database()

    def finish_open_database():
        appearance_state["dark"] = get_app_setting("dark_theme", "0") == "1"
        privacy_state["value"] = get_app_setting("hide_balances", "1") == "1"
        appearance_switch.value = appearance_state["dark"]
        privacy_switch.value = privacy_state["value"]

        stored_hash = get_app_setting("password_hash")
        if stored_hash:
            startup_status.value = "Enter the password for this database."
            startup_status.color = palette["muted"]
            startup_password.value = ""
            startup_password.visible = True
            unlock_button.visible = True
            startup_buttons.visible = False
            server_database_path.visible = False
        else:
            unlock_app()
        page.update()

    async def create_database_clicked(e):
        global DB_PATH
        if is_web:
            try:
                DB_PATH = select_server_database(server_database_path.value, create=True)
                finish_open_database()
            except (OSError, sqlite3.Error, ValueError) as ex:
                startup_status.value = f"Could not create database: {ex}"
                startup_status.color = palette["negative"]
                page.update()
            return
        if is_android:
            try:
                DB_PATH = android_select_database()
                appearance_state["dark"] = get_app_setting("dark_theme", "0") == "1"
                privacy_state["value"] = get_app_setting("hide_balances", "1") == "1"
                appearance_switch.value = appearance_state["dark"]
                privacy_switch.value = privacy_state["value"]
                unlock_app()
            except (OSError, sqlite3.Error, ValueError) as ex:
                startup_status.value = f"Could not create database: {ex}"
                startup_status.color = palette["negative"]
                page.update()
            return

        destination = await file_picker.save_file(
            dialog_title="Create Pledger database",
            file_name="pledger.db",
            file_type=ft.FilePickerFileType.CUSTOM,
            allowed_extensions=["db"],
        )
        if not destination:
            return

        DB_PATH = Path(destination).resolve()
        initialize_database()
        unlock_app()

    def use_current_database(e=None):
        global DB_PATH
        if is_android:
            try:
                name = local_database_selector.value
                if not name or Path(name).name != name or not name.endswith(".db"):
                    raise ValueError("Choose a local database.")
                selected_path = android_storage_directory() / name
                if not selected_path.is_file():
                    raise FileNotFoundError("Selected database was not found.")
                initialize_database(selected_path)
                android_save_selection(selected_path)
                DB_PATH = selected_path
                appearance_state["dark"] = get_app_setting("dark_theme", "0") == "1"
                privacy_state["value"] = get_app_setting("hide_balances", "1") == "1"
                appearance_switch.value = appearance_state["dark"]
                privacy_switch.value = privacy_state["value"]
            except (OSError, sqlite3.Error, ValueError) as ex:
                startup_status.value = f"Could not open database: {ex}"
                startup_status.color = palette["negative"]
                page.update()
                return
        else:
            initialize_database()
        stored_hash = get_app_setting("password_hash")
        if stored_hash:
            startup_status.value = "Enter the password for this database."
            startup_status.color = palette["muted"]
            startup_password.visible = True
            unlock_button.visible = True
            startup_buttons.visible = False
            server_database_path.visible = False
            page.update()
        else:
            unlock_app()

    open_database_button = ft.OutlinedButton(
        "Import database" if is_android else "Open database",
        icon=ft.Icons.FOLDER_OPEN,
        on_click=open_database_clicked,
    )
    create_database_button = ft.OutlinedButton(
        "Create new database",
        icon=ft.Icons.CREATE_NEW_FOLDER,
        on_click=create_database_clicked,
    )
    current_database_button = ft.OutlinedButton(
        "Use current database",
        icon=ft.Icons.STORAGE,
        on_click=use_current_database,
    )
    startup_buttons.controls = [
        open_database_button,
        create_database_button,
        current_database_button,
    ]

    startup_screen = ft.Container(
        expand=True,
        bgcolor=palette["canvas"],
        alignment=ft.Alignment.CENTER,
        content=ft.Container(
            width=520,
            padding=16,
            bgcolor=palette["white"],
            border=ft.Border.all(1, palette["line"]),
            border_radius=0,
            content=ft.Column(
                [
                    startup_title,
                    startup_status,
                    ft.Container(height=8),
                    local_database_selector,
                    *([server_database_path] if is_web else []),
                    startup_buttons,
                    startup_password,
                    unlock_button,
                ],
                spacing=12,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                tight=True,
            ),
        ),
    )

    startup_screen.bgcolor = palette["canvas"]
    startup_screen.content.bgcolor = palette["white"]
    startup_screen.content.border = ft.Border.all(1, palette["line"])

    page.add(
        ft.Stack(
            controls=[app_stack, startup_screen],
            fit=ft.StackFit.EXPAND,
            expand=True,
        ),
    )

    if startup_database is not None:
        finish_open_database()
    else:
        refresh_all()


# ---------------- START ----------------

def run():
    parser = argparse.ArgumentParser(description="Run the Pledger application.")
    parser.add_argument(
        "--database",
        type=Path,
        metavar="PATH",
        help="Open an existing database at startup.",
    )
    args = parser.parse_args()
    if args.database is None:
        ft.run(main)
        return
    try:
        database = select_server_database(str(args.database.resolve()))
    except (OSError, sqlite3.Error, ValueError) as ex:
        parser.error(f"Could not open database: {ex}")
    ft.run(partial(main, startup_database=database))


if __name__ == "__main__":
    run()
