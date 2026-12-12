import asyncio
import gc
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import flet as ft
import main


class AndroidPage:
    def __init__(self):
        self.platform = ft.PagePlatform.ANDROID
        self.window = SimpleNamespace()
        self.services = []
        self.controls = []

    def add(self, *controls):
        self.controls.extend(controls)

    def update(self):
        pass


class AndroidStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.addCleanup(gc.collect)
        original_path = main.DB_PATH
        self.addCleanup(setattr, main, "DB_PATH", original_path)
        environment = patch.dict(os.environ, {"FLET_APP_STORAGE_DATA": self.temp_dir.name})
        environment.start()
        self.addCleanup(environment.stop)

    def test_android_startup_create_and_reselect(self):
        page = AndroidPage()
        main.main(page)
        startup = page.controls[0].controls[1].content.content.controls
        selector, buttons = startup[3], startup[4]
        original_path = main.DB_PATH
        self.assertEqual(selector.value, original_path.name)
        main.set_app_setting("accent_color", "#A23C55")
        buttons.controls[2].on_click(None)
        self.assertEqual(page.controls[0].controls[0].controls[0].controls[0].bgcolor, "#A23C55")
        page.controls[0].controls[0].controls[2].content.controls[7].on_click(None)
        asyncio.run(buttons.controls[1].on_click(None))
        created_path = main.DB_PATH
        self.assertNotEqual(created_path, original_path)
        self.assertEqual(page.controls[0].controls[0].controls[0].controls[0].bgcolor, main.light_palette["blue"])
        page.controls[0].controls[0].controls[2].content.controls[7].on_click(None)
        self.assertEqual(len(selector.options), 2)
        selector.value = original_path.name
        buttons.controls[2].on_click(None)
        self.assertEqual(main.DB_PATH, original_path)
        self.assertEqual(main.android_current_database(), original_path)
        self.assertEqual(page.controls[0].controls[0].controls[0].controls[0].bgcolor, "#A23C55")

    def test_create_reopen_and_import_independent_ledgers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.dict(os.environ, {"FLET_APP_STORAGE_DATA": temp_dir}):
                first = main.android_select_database()
                with closing(sqlite3.connect(first)) as conn, conn:
                    conn.execute(
                        "INSERT INTO deposits "
                        "(datetime, amount, narration, account_id) VALUES (?, ?, ?, ?)",
                        ("2026-01-01T00:00:00", 12, "Saved", 1),
                    )
                self.assertEqual(main.android_current_database(), first)
                imported = main.android_select_database(first.read_bytes())
                self.assertNotEqual(first, imported)
                self.assertEqual(main.android_current_database(), imported)
                with closing(sqlite3.connect(imported)) as conn:
                    self.assertEqual(conn.execute(
                        "SELECT narration FROM deposits"
                    ).fetchone()[0], "Saved")
                main.android_save_selection(first)
                self.assertEqual(main.android_current_database(), first)

    def test_invalid_import_keeps_current_selection(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.dict(os.environ, {"FLET_APP_STORAGE_DATA": temp_dir}):
                first = main.android_select_database()
                with self.assertRaises((ValueError, sqlite3.Error)):
                    main.android_select_database(b"not a database")
                self.assertEqual(main.android_current_database(), first)
                self.assertEqual(list((Path(temp_dir) / "ledgers").glob("*.db")), [first])

    def test_missing_selected_database_is_not_silently_recreated(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.dict(os.environ, {"FLET_APP_STORAGE_DATA": temp_dir}):
                first = main.android_select_database()
                first.unlink()
                with self.assertRaises(FileNotFoundError):
                    main.android_current_database()


if __name__ == "__main__":
    unittest.main()
