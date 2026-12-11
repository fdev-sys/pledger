import asyncio
import gc
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import flet as ft
import main


class WebPage:
    def __init__(self):
        self.platform = ft.PagePlatform.LINUX
        self.web = True
        self.window = SimpleNamespace()
        self.services = []
        self.controls = []

    def add(self, *controls):
        self.controls.extend(controls)

    def update(self):
        pass


class WebStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.addCleanup(gc.collect)
        self.original_path = main.DB_PATH
        self.addCleanup(setattr, main, "DB_PATH", self.original_path)
        main.DB_PATH = Path(self.temp_dir.name) / "current.db"
        self.page = WebPage()
        main.main(self.page)
        self.startup = self.page.controls[0].controls[1].content.content.controls
        self.status = self.startup[1]
        self.path = self.startup[4]
        self.buttons = self.startup[5].controls

    def test_create_and_open_server_database_without_browser_picker(self):
        created = (Path(self.temp_dir.name) / "new.db").resolve()
        self.path.value = str(created)
        with patch.object(ft.FilePicker, "save_file", new_callable=AsyncMock) as save:
            asyncio.run(self.buttons[1].on_click(None))
            save.assert_not_called()
        self.assertEqual(main.DB_PATH, created)
        self.assertTrue(created.is_file())
        main.add_transaction("deposits", 25, "Server ledger")

        self.page.controls[0].controls[0].controls[2].content.controls[7].on_click(None)
        self.path.value = str(created)
        with patch.object(ft.FilePicker, "pick_files", new_callable=AsyncMock) as pick:
            asyncio.run(self.buttons[0].on_click(None))
            pick.assert_not_called()
        with sqlite3.connect(created) as conn:
            self.assertEqual(conn.execute("SELECT narration FROM deposits").fetchone()[0], "Server ledger")

    def test_errors_leave_current_selection_and_existing_files_untouched(self):
        current = main.DB_PATH
        existing = Path(self.temp_dir.name) / "existing.db"
        existing.write_bytes(b"existing content")
        for value, button, message in (
            ("relative.db", 0, "absolute path"),
            (str(Path(self.temp_dir.name) / "missing.db"), 0, "not found"),
            (str(existing), 0, "not a database"),
            (str(existing), 1, "Could not create database"),
        ):
            with self.subTest(value=value, button=button):
                self.path.value = value
                asyncio.run(self.buttons[button].on_click(None))
                self.assertIn(message, self.status.value)
                self.assertEqual(main.DB_PATH, current)
        self.assertEqual(existing.read_bytes(), b"existing content")

    def test_open_password_protected_database_requires_unlock(self):
        protected = Path(self.temp_dir.name) / "protected.db"
        main.initialize_database(protected)
        main.DB_PATH = protected
        main.set_app_setting("password_hash", main.hash_password("test-password"))
        main.DB_PATH = Path(self.temp_dir.name) / "current.db"
        self.path.value = str(protected)
        asyncio.run(self.buttons[0].on_click(None))
        self.assertTrue(self.startup[6].visible)
        self.assertTrue(self.startup[7].visible)
        self.assertFalse(self.path.visible)
        self.startup[6].value = "test-password"
        self.startup[7].on_click(None)
        self.assertFalse(self.page.controls[0].controls[1].visible)

    def test_failed_creation_removes_only_new_file(self):
        created = (Path(self.temp_dir.name) / "new.db").resolve()
        self.path.value = str(created)
        with patch.object(main, "initialize_database", side_effect=sqlite3.OperationalError("disk error")):
            asyncio.run(self.buttons[1].on_click(None))
        self.assertIn("disk error", self.status.value)
        self.assertFalse(created.exists())
        self.assertNotEqual(main.DB_PATH, created)

    def test_android_browser_uses_server_storage(self):
        page = WebPage()
        page.platform = ft.PagePlatform.ANDROID
        main.main(page)
        startup = page.controls[0].controls[1].content.content.controls
        self.assertTrue(startup[4].visible)
        created = (Path(self.temp_dir.name) / "mobile-browser.db").resolve()
        startup[4].value = str(created)
        asyncio.run(startup[5].controls[1].on_click(None))
        self.assertEqual(main.DB_PATH, created)
        self.assertTrue(created.is_file())


if __name__ == "__main__":
    unittest.main()
