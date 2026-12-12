import gc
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
        self.services = []
        self.controls = []

    def add(self, *controls):
        self.controls.extend(controls)

    def update(self):
        pass

    def show_dialog(self, dialog):
        self.dialog = dialog

    def pop_dialog(self):
        self.dialog = None


class TransactionViewTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.addCleanup(gc.collect)
        previous_db = main.DB_PATH
        self.addCleanup(setattr, main, "DB_PATH", previous_db)
        main.DB_PATH = Path(self.temp_dir.name) / "test.db"
        main.initialize_database()
        self.page = FakePage()

    def open_app(self):
        main.main(self.page)
        app_stack = self.page.controls[0].controls[0]
        app_column = app_stack.controls[0]
        navigation = app_stack.controls[2].content.controls
        return app_column, navigation

    def detail_text_values(self):
        def descendants(control):
            yield control
            content = getattr(control, "content", None)
            if content is not None and not isinstance(content, str):
                yield from descendants(content)
            for child in getattr(control, "controls", ()):
                yield from descendants(child)

        return [
            control.value
            for root in self.page.dialog.content.content.controls
            for control in descendants(root)
            if isinstance(control, ft.Text)
        ]

    def test_transactions_view_shows_and_filters_rows_in_bounded_card(self):
        main.add_transaction("deposits", 25, "Salary", label="general")
        main.add_transaction("withdrawals", 10, "Groceries", label="expense")
        app_column, navigation = self.open_app()
        navigation[3].on_click(None)

        card = app_column.controls[5]
        column = card.content.content
        results = column.controls[5].content
        self.assertTrue(card.visible)
        self.assertTrue(card.expand)
        self.assertEqual(column.scroll, ft.ScrollMode.AUTO)
        self.assertIsInstance(column.controls[1], ft.ResponsiveRow)
        self.assertEqual(column.controls[1].controls[0].col["xs"], 12)
        self.assertEqual(column.controls[2].controls[0].col["xs"], 12)
        self.assertEqual(column.controls[2].controls[1].col["xs"], 6)
        self.assertEqual(len(results.controls), 2)
        self.assertEqual(column.controls[3].controls[0].value, "2 transaction result(s)")

        column.controls[2].controls[2].value = "expense"
        column.controls[3].controls[2].on_click(None)
        self.assertEqual(len(results.controls), 1)
        self.assertEqual(column.controls[3].controls[0].value, "1 transaction result(s)")

    def test_transaction_cards_are_distinct_in_both_themes(self):
        destination = main.create_account("BANK", "Bank")
        main.add_transaction("deposits", 25, "Salary")
        main.create_transfer(10, "Transfer", 1, destination)
        for dark, palette in ((False, main.light_palette), (True, main.dark_palette)):
            with self.subTest(dark=dark):
                main.set_app_setting("dark_theme", "1" if dark else "0")
                self.page = FakePage()
                app_column, navigation = self.open_app()
                navigation[3].on_click(None)
                section = app_column.controls[5]
                cards = section.content.content.controls[5].content.controls
                self.assertEqual(len(cards), 2)
                for card in cards:
                    self.assertNotEqual(card.bgcolor, section.bgcolor)
                    self.assertEqual(card.bgcolor, palette["transaction_card"])
                    self.assertEqual(card.shape.side.color, palette["transaction_border"])
                    self.assertEqual(card.shape.side.width, 1)

    def test_responsive_shell_switches_between_sidebar_and_mobile_navigation(self):
        app_column, _ = self.open_app()
        root = self.page.controls[0].controls[0]
        sidebar = root.controls[2]
        mobile_navigation = root.controls[3]

        self.assertTrue(sidebar.visible)
        self.assertFalse(mobile_navigation.visible)
        self.assertFalse(app_column.controls[0].content.controls[0].visible)

        self.page.on_resize(SimpleNamespace(width=390, height=844))
        self.assertFalse(sidebar.visible)
        self.assertTrue(mobile_navigation.visible)
        self.assertTrue(app_column.controls[0].content.controls[0].visible)
        self.assertEqual(app_column.margin.left, 8)
        self.assertEqual(app_column.margin.bottom, 76)

        appearance_switch = app_column.controls[3].content.content.controls[2].controls[0]
        appearance_switch.on_change(SimpleNamespace(control=SimpleNamespace(value=True)))
        self.assertEqual(mobile_navigation.bgcolor, main.dark_palette["white"])
        self.assertEqual(mobile_navigation.indicator_color, main.dark_palette["blue_light"])

        mobile_navigation.selected_index = 2
        mobile_navigation.on_change(SimpleNamespace(control=mobile_navigation))
        self.assertTrue(app_column.controls[4].visible)
        self.assertEqual(mobile_navigation.selected_index, 2)

        mobile_navigation.selected_index = 3
        mobile_navigation.on_change(SimpleNamespace(control=mobile_navigation))
        reports_card = app_column.controls[9]
        report_items = reports_card.content.content.controls[5].controls
        self.assertTrue(report_items)
        report_layout = report_items[0].content.content.controls[2]
        self.assertIsInstance(report_layout, ft.ResponsiveRow)
        self.assertEqual(report_layout.controls[0].col["xs"], 12)
        for metric in report_layout.controls:
            self.assertEqual(metric.col["xs"], 12)

    def test_history_show_more_loads_additional_rows(self):
        for i in range(12):
            main.add_transaction("deposits", 1, f"Transaction {i}")
        app_column, _ = self.open_app()
        history = app_column.controls[7].content
        self.assertEqual(history.scroll, ft.ScrollMode.AUTO)
        button = app_column.controls[8].controls[0]
        self.assertEqual(len(history.controls), 10)
        self.assertTrue(button.visible)
        button.on_click(None)
        self.assertEqual(len(history.controls), 12)
        self.assertFalse(button.visible)

    def test_mobile_controls_keep_primary_actions_and_dialogs_accessible(self):
        app_column, navigation = self.open_app()
        self.assertLessEqual(self.page.padding, 8)
        navigation[4].on_click(None)
        accounts = app_column.controls[4].content.content.controls
        accounts[1].controls[0].on_click(None)
        self.assertTrue(self.page.dialog.scrollable)
        self.assertIsInstance(self.page.dialog.actions[-1], ft.FilledButton)
        account = accounts[0].controls[0]
        self.assertIsInstance(account.content.content.controls[1].controls[2], ft.FilledButton)
        account.content.content.controls[1].controls[2].on_click(None)
        self.assertTrue(self.page.dialog.scrollable)
        self.assertIsInstance(self.page.dialog.actions[-1], ft.FilledButton)
        navigation[8].on_click(None)
        settings = app_column.controls[3].content.content.controls
        self.assertEqual(settings[2].controls[0].label, "Dark mode")
        self.assertEqual(settings[2].controls[1].label, "Accent color")
        self.assertEqual(settings[8].label, "Hide balances")
        self.assertEqual(settings[12].controls[0].label,
                         "Maximum total attachments per transaction (MB)")
        self.assertEqual(settings[17].controls[0].label, "New database password")
        self.assertEqual(settings[17].controls[1].label, "Confirm password")
        self.assertEqual(settings[20].controls[1].content, "Export database")

    def test_account_cards_and_fixed_create_action_in_both_themes(self):
        main.create_account("BANK", "Bank")
        for dark, palette in ((False, main.light_palette), (True, main.dark_palette)):
            with self.subTest(dark=dark):
                main.set_app_setting("dark_theme", "1" if dark else "0")
                self.page = FakePage()
                app_column, navigation = self.open_app()
                navigation[4].on_click(None)
                section = app_column.controls[4]
                contents = section.content.content.controls
                self.assertEqual(len(contents), 2)
                account_list, action_row = contents
                self.assertEqual(account_list.scroll, ft.ScrollMode.AUTO)
                self.assertTrue(account_list.expand)
                self.assertIsNone(section.content.content.scroll)
                self.assertEqual(action_row.controls[0].content, "Create account")
                self.assertEqual(len(account_list.controls), 2)
                for card in account_list.controls:
                    self.assertNotEqual(card.bgcolor, section.bgcolor)
                    self.assertEqual(card.bgcolor, palette["transaction_card"])
                    self.assertEqual(card.shape.side.color, palette["transaction_border"])

    def test_settings_restore_preferences_and_save_attachment_limit(self):
        app_column, navigation = self.open_app()
        navigation[8].on_click(None)
        settings = app_column.controls[3].content.content.controls
        self.assertEqual(settings[2].controls[0].label, "Dark mode")
        self.assertEqual(settings[2].controls[1].label, "Accent color")
        self.assertEqual(settings[8].label, "Hide balances")
        limit_input, save_button = settings[12].controls
        self.assertEqual(limit_input.label,
                         "Maximum total attachments per transaction (MB)")
        limit_input.value = "12"
        save_button.on_click(None)
        self.assertEqual(main.get_attachment_limit_bytes(), 12 * 1024 * 1024)
        self.assertEqual(settings[17].controls[0].label, "New database password")
        self.assertEqual(settings[20].controls[1].content, "Export database")

    def test_accent_contrast_for_extremes(self):
        for color in ("#FFFFFF", "#000000", "#FF0000", "#426FC2"):
            self.assertGreaterEqual(
                main.contrast_ratio(color, main.accent_foreground(color)), 4.5
            )
            for background in ("#FFFFFF", "#262626"):
                self.assertGreaterEqual(
                    main.contrast_ratio(main.readable_accent(color, background), background), 4.5
                )

    def test_account_and_transaction_tints_follow_saved_accent_and_theme(self):
        main.add_transaction("deposits", 10, "Deposit")
        main.set_app_setting("accent_color", "#CC2244")
        for dark in (False, True):
            main.set_app_setting("dark_theme", "1" if dark else "0")
            self.page = FakePage()
            app_column, navigation = self.open_app()
            expected = main.build_palette(dark, "#CC2244")
            navigation[4].on_click(None)
            account_card = app_column.controls[4].content.content.controls[0].controls[0]
            navigation[3].on_click(None)
            transaction_card = app_column.controls[5].content.content.controls[5].content.controls[0]
            for card in (account_card, transaction_card):
                self.assertEqual(card.bgcolor, expected["transaction_card"])
                self.assertEqual(card.shape.side.color, expected["transaction_border"])
                self.assertNotEqual(card.bgcolor, expected["white"])
        self.assertNotEqual(
            main.build_palette(False, "#CC2244")["transaction_card"],
            main.build_palette(False, "#2288CC")["transaction_card"],
        )

    def test_transfer_amounts_reflect_both_sides_and_privacy(self):
        liability = main.create_account("LOAN", "Loan", account_type="Liability")
        main.create_transfer(50, "Borrow", liability, 1)
        main.create_transfer(20, "Repay", 1, liability)
        main.set_app_setting("hide_balances", "0")
        app_column, navigation = self.open_app()
        navigation[3].on_click(None)
        cards = app_column.controls[5].content.content.controls[5].content.controls
        for card in cards:
            content = card.content.content.controls
            description = content[0].controls[0].controls[1].value
            sides = content[2].controls
            source, destination = sides[0].controls, sides[2].controls
            palette = main.build_palette(False, main.light_palette["blue"])
            self.assertEqual(source[2].color, palette["card_negative"])
            self.assertEqual(destination[2].color, palette["card_positive"])
            self.assertEqual(source[2].value, destination[2].value)
            if description == "Borrow":
                self.assertEqual(source[1].value, "Increase")
                self.assertEqual(destination[1].value, "Deposit")
            else:
                self.assertEqual(source[1].value, "Withdrawal")
                self.assertEqual(destination[1].value, "Decrease")
        main.set_app_setting("hide_balances", "1")
        self.page = FakePage()
        app_column, navigation = self.open_app()
        navigation[3].on_click(None)
        cards = app_column.controls[5].content.content.controls[5].content.controls
        for card in cards:
            sides = card.content.content.controls[2].controls
            self.assertEqual(sides[0].controls[2].value, "••••••")
            self.assertEqual(sides[2].controls[2].value, "••••••")

    def test_accent_tints_remain_visible_and_readable(self):
        for dark in (False, True):
            for accent in ("#FFFFFF", "#000000", "#FF0000", "#00FF00", "#0000FF"):
                with self.subTest(dark=dark, accent=accent):
                    palette = main.build_palette(dark, accent)
                    self.assertNotEqual(palette["white"], palette["transaction_card"])
                    for color in ("ink", "muted", "card_positive", "card_negative", "card_accent"):
                        self.assertGreaterEqual(
                            main.contrast_ratio(palette[color], palette["transaction_card"]), 4.5
                        )

    def test_transfer_edit_uses_selected_transfer_values(self):
        destination = main.create_account("BANK", "Bank")
        main.create_transfer(25, "First transfer", 1, destination, 2, "expense")
        main.add_transaction("deposits", 90, "Other transaction")
        app_column, navigation = self.open_app()
        navigation[3].on_click(None)
        results = app_column.controls[5].content.content.controls[5].content
        transfer = next(
            card for card in results.controls
            if isinstance(card.content.content, ft.Column)
        )
        transfer.content.content.controls[4].controls[0].on_click(None)
        fields = self.page.dialog.content.content.controls
        self.assertEqual([field.value for field in fields], [
            "25.00", "First transfer", "2.00", "expense",
        ])

    def test_direct_liability_decrease_shows_account_and_details(self):
        liability = main.create_account("LOAN", "Loan", account_type="Liability")
        transaction_id = main.add_transaction(
            "deposits", 20, "Repayment", liability, fee=2, label="expense"
        )
        main.add_transaction("withdrawals", 30, "Cash withdrawal")
        main.set_app_setting("hide_balances", "0")
        app_column, navigation = self.open_app()
        history = app_column.controls[7].content.controls
        card = next(card for card in history if card.content.content.controls[0].controls[0].value == "Repayment")
        self.assertEqual(card.content.content.controls[0].controls[1].value, "Decrease - Loan")
        card.content.on_click(None)
        details = self.detail_text_values()
        self.assertIn("Description: Repayment", details)
        self.assertIn(f"Transaction ID: {transaction_id}", details)
        self.assertIn("Account: LOAN - Loan", details)
        self.assertIn("Direction: Decrease", details)
        self.assertIn("Transaction amount: Rs. 20.00", details)
        self.assertIn("Fee: Rs. 2.00", details)
        self.assertIn("Label: expense", details)
        self.assertTrue(self.page.dialog.scrollable)

        navigation[3].on_click(None)
        cards = app_column.controls[5].content.content.controls[5].content.controls
        cash = next(card for card in cards if card.content.content.controls[0].controls[0].value == "Cash withdrawal")
        cash.content.on_click(None)
        details = self.detail_text_values()
        self.assertIn("Account: CASH - Cash Account", details)
        self.assertIn("Direction: Withdrawal", details)

    def test_transfer_details_and_private_amounts(self):
        liability = main.create_account("LOAN", "Loan", account_type="Liability")
        transfer_id = main.create_transfer(15, "Payment", 1, liability, fee=2, label="expense")
        app_column, navigation = self.open_app()
        navigation[3].on_click(None)
        card = app_column.controls[5].content.content.controls[5].content.controls[0]
        card.content.on_click(None)
        details = self.detail_text_values()
        self.assertIn(f"Transaction ID: {transfer_id}", details)
        self.assertIn("From account: CASH - Cash Account", details)
        self.assertIn("To account: LOAN - Loan", details)
        self.assertIn("Label: expense", details)
        self.assertIn("Transaction amount: ••••••", details)
        self.assertIn("Fee: ••••••", details)

    def test_account_forms_put_type_first_and_update_opening_names(self):
        liability = main.create_account("LOAN", "Loan", account_type="Liability")
        app_column, navigation = self.open_app()
        navigation[4].on_click(None)
        accounts = app_column.controls[4].content.content.controls
        accounts[1].controls[0].on_click(None)
        fields = self.page.dialog.content.content.controls
        self.assertEqual(fields[0].label, "Account type")
        self.assertEqual(fields[3].label, "Opening deposits (PKR)")
        fields[0].value = "Liability"
        fields[0].on_change(SimpleNamespace(control=fields[0]))
        self.assertEqual(fields[3].label, "Opening decreases (PKR)")
        self.assertEqual(fields[4].label, "Opening increases (PKR)")

        liability_card = accounts[0].controls[1]
        liability_card.content.content.controls[1].controls[0].on_click(None)
        fields = self.page.dialog.content.content.controls
        self.assertEqual(fields[0].value, "Liability")
        self.assertEqual(fields[3].label, "Opening decreases (PKR)")
        self.assertEqual(fields[4].label, "Opening increases (PKR)")
        self.assertEqual(main.get_account(liability)[3], "Liability")

    def test_liability_views_ui_and_transfer_names(self):
        liability = main.create_account("LOAN", "Loan", account_type="Liability")
        main.add_transaction("withdrawals", 30, "Borrowed", liability)
        main.add_transaction("deposits", 10, "Repaid", liability)
        main.add_transaction("withdrawals", 5, "Entity withdrawal")
        main.create_transfer(7, "To cash", liability, 1)
        main.create_transfer(3, "From cash", 1, liability)
        main.initialize_database()
        with main.get_connection() as conn:
            increases = conn.execute(
                "SELECT narration, amount FROM liability_increases ORDER BY amount"
            ).fetchall()
            decreases = conn.execute(
                "SELECT narration, amount FROM liability_decreases ORDER BY amount"
            ).fetchall()
        self.assertEqual(increases, [("Borrowed", -30), ("To cash", -7)])
        self.assertEqual(decreases, [("From cash", 3), ("Repaid", 10)])

        app_column, navigation = self.open_app()
        navigation[4].on_click(None)
        account_cards = app_column.controls[4].content.content.controls[0].controls
        account_cards[1].content.content.controls[1].controls[2].on_click(None)
        options = self.page.dialog.content.content.controls[0].options
        self.assertEqual([(o.key, o.text) for o in options], [
            ("deposit", "Decrease"), ("withdrawal", "Increase"),
        ])
        account_cards[1].content.content.controls[1].controls[1].on_click(None)
        summary = app_column.controls[1].content.content.controls[3].controls
        self.assertEqual(summary[0].controls[0].value, "Total Decreases")
        self.assertEqual(summary[1].controls[0].value, "Total Increases")
        history = app_column.controls[7].content.controls
        transfers = [card for card in history if isinstance(card.content.content, ft.Column)]
        labels = [
            (card.content.content.controls[2].controls[0].controls[1].value,
             card.content.content.controls[2].controls[2].controls[1].value)
            for card in transfers
        ]
        self.assertIn(("Increase", "Deposit"), labels)
        self.assertIn(("Withdrawal", "Decrease"), labels)

    def test_liability_dialog_saves_increase_and_decrease_in_correct_views(self):
        liability = main.create_account("LOAN", "Loan", account_type="Liability")
        app_column, navigation = self.open_app()
        navigation[4].on_click(None)
        cards = app_column.controls[4].content.content.controls[0].controls
        add_button = cards[1].content.content.controls[1].controls[2]
        for selected_type, narration in (("withdrawal", "Borrowed"), ("deposit", "Repaid")):
            add_button.on_click(None)
            fields = self.page.dialog.content.content.controls
            fields[0].value = selected_type
            fields[1].value = "15"
            fields[2].value = narration
            self.page.dialog.actions[1].on_click(None)
        with main.get_connection() as conn:
            self.assertEqual(conn.execute(
                "SELECT narration FROM liability_increases WHERE account_id = ?",
                (liability,),
            ).fetchall(), [("Borrowed",)])
            self.assertEqual(conn.execute(
                "SELECT narration FROM liability_decreases WHERE account_id = ?",
                (liability,),
            ).fetchall(), [("Repaid",)])
        main.archive_account(liability)
        with main.get_connection() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM liability_increases WHERE account_id = ?",
                (liability,),
            ).fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
