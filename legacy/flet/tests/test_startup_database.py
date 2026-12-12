import gc
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import flet as ft
import main


class FakePage:
    def __init__(self, web=False):
        self.platform = ft.PagePlatform.WINDOWS
        self.web = web
        self.window = SimpleNamespace()
        self.services = []
        self.controls = []

    def add(self, *controls):
        self.controls.extend(controls)

    def update(self):
        pass


class StartupDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.addCleanup(gc.collect)
        self.addCleanup(setattr, main, "DB_PATH", main.DB_PATH)
        self.database = (Path(self.temp_dir.name) / "specified.db").resolve()
        main.initialize_database(self.database)
        main.DB_PATH = Path(self.temp_dir.name) / "unused.db"

    def test_explicit_database_opens_without_selection_on_desktop_and_web(self):
        for web in (False, True):
            with self.subTest(web=web):
                page = FakePage(web)
                main.main(page, startup_database=self.database)
                app, startup = page.controls[0].controls
                self.assertEqual(main.DB_PATH, self.database)
                self.assertTrue(app.visible)
                self.assertFalse(startup.visible)
                self.assertFalse((Path(self.temp_dir.name) / "unused.db").exists())

    def test_explicit_protected_database_requires_correct_password(self):
        main.DB_PATH = self.database
        main.set_app_setting("password_hash", main.hash_password("correct"))
        page = FakePage(web=True)
        main.main(page, startup_database=self.database)
        app, startup = page.controls[0].controls
        controls = startup.content.content.controls
        self.assertFalse(app.visible)
        self.assertTrue(startup.visible)
        self.assertFalse(controls[4].visible)
        self.assertFalse(controls[5].visible)
        self.assertTrue(controls[6].visible)
        controls[6].value = "wrong"
        controls[7].on_click(None)
        self.assertEqual(controls[1].value, "Incorrect password.")
        self.assertFalse(app.visible)
        controls[6].value = "correct"
        controls[7].on_click(None)
        self.assertTrue(app.visible)
        self.assertFalse(startup.visible)

    def test_command_line_passes_resolved_database_to_flet(self):
        with patch.object(sys, "argv", ["main.py", "--database", str(self.database)]), \
                patch.object(ft, "run") as flet_run:
            main.run()
        page = FakePage(web=True)
        flet_run.assert_called_once()
        flet_run.call_args.args[0](page)
        self.assertEqual(main.DB_PATH, self.database)
        self.assertTrue(page.controls[0].controls[0].visible)

    def test_missing_and_invalid_databases_fail_before_flet_starts(self):
        invalid = Path(self.temp_dir.name) / "invalid.db"
        invalid.write_bytes(b"not a database")
        for path in (Path(self.temp_dir.name) / "missing.db", invalid):
            with self.subTest(path=path), \
                    patch.object(sys, "argv", ["main.py", "--database", str(path)]), \
                    patch.object(ft, "run") as flet_run, \
                    patch("sys.stderr"):
                with self.assertRaises(SystemExit) as error:
                    main.run()
                self.assertEqual(error.exception.code, 2)
                flet_run.assert_not_called()
        self.assertEqual(invalid.read_bytes(), b"not a database")
        self.assertFalse((Path(self.temp_dir.name) / "missing.db").exists())

    def test_no_argument_keeps_selection_screen(self):
        with patch.object(sys, "argv", ["main.py"]), patch.object(ft, "run") as flet_run:
            main.run()
        flet_run.assert_called_once_with(main.main)
        page = FakePage()
        main.main(page)
        self.assertTrue(page.controls[0].controls[1].visible)
        self.assertFalse(page.controls[0].controls[0].visible)


if __name__ == "__main__":
    unittest.main()
