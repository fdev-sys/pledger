import csv
import gc
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import flet as ft

import main


class FakePage:
    def __init__(self):
        self.window = SimpleNamespace()
        self.platform = ft.PagePlatform.WINDOWS
        self.web = False
        self.services = []
        self.controls = []
        self.dialog = None

    def add(self, *controls):
        self.controls.extend(controls)

    def update(self):
        pass

    def show_dialog(self, dialog):
        self.dialog = dialog

    def pop_dialog(self):
        self.dialog = None


class EnhancementTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.addCleanup(gc.collect)
        self.original_path = main.DB_PATH
        self.addCleanup(setattr, main, "DB_PATH", self.original_path)
        main.DB_PATH = Path(self.temp_dir.name) / "enhancements.db"
        main.initialize_database()

    def test_transaction_csv_respects_filters_and_includes_account_metadata(self):
        owner = main.create_account_owner("Amina")
        group = main.create_account_group(owner, "Operations")
        account = main.create_account(
            "OPS-01", "Operating Cash", owner_id=owner, group_id=group
        )
        salary_id = main.add_transaction(
            "deposits", 125.5, "Salary payment", account, 0.5, "general"
        )
        main.add_transaction(
            "withdrawals", 20, "Office supplies", account, 0, "expense"
        )

        filtered = main.query_transactions(
            account_id=account, label="general", search="amina", limit=None
        )
        rows = list(csv.DictReader(io.StringIO(
            main.create_transactions_csv_bytes(filtered).decode("utf-8-sig")
        )))

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Transaction ID"], salary_id)
        self.assertEqual(rows[0]["Account number"], "OPS-01")
        self.assertEqual(rows[0]["Account owner"], "Amina")
        self.assertEqual(rows[0]["Account group"], "Operations")
        self.assertEqual(rows[0]["Amount"], "125.50")
        self.assertEqual(rows[0]["Transaction type"], "Deposit")

    def test_empty_transaction_export_has_headers(self):
        content = main.create_transactions_csv_bytes([]).decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(content)))
        self.assertEqual(len(rows), 1)
        self.assertIn("Transaction ID", rows[0])

    def test_account_search_and_owner_group_assignment(self):
        alice = main.create_account_owner("Alice")
        bob = main.create_account_owner("Bob")
        savings = main.create_account_group(alice, "Savings")
        loans = main.create_account_group(bob, "Loans")
        account = main.create_account(
            "AC-100", "Emergency Fund", owner_id=alice, group_id=savings
        )

        for term in ("Emergency", "AC-100", "Alice", "Savings"):
            self.assertIn(account, [row[0] for row in main.search_accounts(term)])

        with self.assertRaisesRegex(ValueError, "does not belong"):
            main.create_account(
                "BAD-01", "Wrong owner", owner_id=bob, group_id=savings
            )
        with main.get_connection() as conn, self.assertRaises(sqlite3.IntegrityError):
            conn.execute("""
                INSERT INTO accounts (account_code, name, owner_id, group_id)
                VALUES ('DIRECT-01', 'Bypass attempt', ?, ?)
            """, (bob, savings))
        self.assertEqual(main.get_account_groups(bob)[0][0], loans)

    def test_balance_report_includes_zero_accounts_and_matches_transactions(self):
        account = main.create_account("BAL-01", "Balance account", 10, 2)
        main.create_account("ZERO-01", "Zero account")
        main.add_transaction("deposits", 30, "Deposit", account, fee=1)
        main.add_transaction("withdrawals", 5, "Withdrawal", account, fee=2)

        rows = {row["account_number"]: row for row in main.account_balance_rows()}
        self.assertEqual(rows["BAL-01"]["opening_balance"], 8)
        self.assertEqual(rows["BAL-01"]["total_deposits"], 29)
        self.assertEqual(rows["BAL-01"]["total_withdrawals"], 7)
        self.assertEqual(rows["BAL-01"]["current_balance"], 30)
        self.assertIn("ZERO-01", rows)
        self.assertEqual(rows["ZERO-01"]["current_balance"], 0)

        csv_rows = list(csv.DictReader(io.StringIO(
            main.create_account_balances_csv_bytes().decode("utf-8-sig")
        )))
        self.assertTrue(any(row["Account number"] == "ZERO-01" for row in csv_rows))

    def test_multiple_attachments_share_limit_and_can_be_read_and_removed(self):
        transaction_id = main.add_transaction("deposits", 10, "Documented")
        main.set_attachment_limit_mb(0.001)
        first_id = main.add_transaction_attachment(
            transaction_id, "receipt.txt", b"a" * 400, "text/plain"
        )
        second_id = main.add_transaction_attachment(
            transaction_id, "receipt.png", b"b" * 400, "image/png"
        )
        self.assertEqual(len(main.get_transaction_attachments(transaction_id)), 2)

        used, remaining, limit = main.attachment_usage(transaction_id)
        self.assertEqual(used, 800)
        self.assertEqual(remaining, limit - 800)
        with self.assertRaisesRegex(ValueError, "limit exceeded"):
            main.add_transaction_attachment(
                transaction_id, "large.pdf", b"c" * 600, "application/pdf"
            )
        with self.assertRaisesRegex(ValueError, "not allowed"):
            main.add_transaction_attachment(transaction_id, "unsafe.exe", b"bad")

        data, name, mime_type = main.read_transaction_attachment(second_id)
        self.assertEqual(data, b"b" * 400)
        self.assertEqual(name, "receipt.png")
        self.assertEqual(mime_type, "image/png")

        main.remove_transaction_attachment(first_id)
        self.assertEqual(len(main.get_transaction_attachments(transaction_id)), 1)
        main.delete_transaction("deposits", 1)
        self.assertEqual(main.get_transaction_attachments(transaction_id), [])
        with self.assertRaisesRegex(ValueError, "not found"):
            main.read_transaction_attachment(second_id)

    def test_database_export_contains_new_schema_and_preserves_rows(self):
        main.add_transaction("deposits", 15, "Persisted")
        export_path = Path(self.temp_dir.name) / "export.db"
        main.export_database(export_path)
        with sqlite3.connect(export_path) as conn:
            self.assertEqual(
                conn.execute("SELECT narration FROM deposits").fetchone()[0],
                "Persisted",
            )
            tables = {
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertIn("transaction_attachments", tables)
            self.assertIn("account_groups", tables)
            self.assertIn("file_data", {
                row[1] for row in conn.execute(
                    "PRAGMA table_info(transaction_attachments)"
                )
            })
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")

    def test_legacy_disk_attachment_is_migrated_into_database(self):
        transaction_id = main.add_transaction("deposits", 9, "Legacy file")
        legacy_directory = (
            Path(self.temp_dir.name)
            / ".pledger-attachments"
            / main.hashlib.sha256(
                str(main.DB_PATH.resolve()).encode("utf-8")
            ).hexdigest()[:16]
        )
        legacy_directory.mkdir(parents=True)
        stored_name = "legacy-receipt.txt"
        expected = b"legacy attachment bytes"
        (legacy_directory / stored_name).write_bytes(expected)
        with main.get_connection() as conn:
            attachment_id = conn.execute("""
                INSERT INTO transaction_attachments
                    (transaction_key, original_name, stored_name,
                     mime_type, file_size, created_at, file_data)
                VALUES (?, ?, ?, ?, ?, ?, NULL)
            """, (
                transaction_id, "receipt.txt", stored_name, "text/plain",
                len(expected), "2026-01-01T00:00:00+00:00",
            )).lastrowid

        main.initialize_database()
        with main.get_connection() as conn:
            stored_data = conn.execute(
                "SELECT file_data FROM transaction_attachments WHERE id = ?",
                (attachment_id,),
            ).fetchone()[0]
        self.assertEqual(bytes(stored_data), expected)
        self.assertEqual(main.read_transaction_attachment(attachment_id)[0], expected)

    def test_transaction_details_include_preview_and_attachment_actions(self):
        transaction_id = main.add_transaction("deposits", 5, "Image receipt")
        main.add_transaction_attachment(
            transaction_id, "receipt.png", b"\x89PNG\r\n\x1a\n", "image/png"
        )
        page = FakePage()
        main.main(page)
        app_stack = page.controls[0].controls[0]
        navigation = app_stack.controls[2].content.controls
        navigation[3].on_click(None)
        transactions_card = app_stack.controls[0].controls[5]
        cards = transactions_card.content.content.controls[-1].content.controls
        cards[0].content.on_click(None)

        details = page.dialog.content.content.controls

        def descendants(control):
            yield control
            content = getattr(control, "content", None)
            if content is not None and not isinstance(content, str):
                yield from descendants(content)
            for child in getattr(control, "controls", ()):
                yield from descendants(child)

        controls = [
            nested
            for control in details
            for nested in descendants(control)
        ]
        self.assertTrue(any(isinstance(control, ft.Image) for control in controls))
        self.assertTrue(any(
            isinstance(control, ft.OutlinedButton) and control.content == "Download"
            for control in controls
        ))


if __name__ == "__main__":
    unittest.main()
