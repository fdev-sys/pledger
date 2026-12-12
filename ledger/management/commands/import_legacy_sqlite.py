import sqlite3
from decimal import Decimal
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from ...models import (
    Account,
    AccountGroup,
    AccountOwner,
    Transaction,
    TransactionAttachment,
    Transfer,
    UserPreference,
)
from ...services import ensure_user_setup


def parse_datetime(value):
    parsed = timezone.datetime.fromisoformat(str(value))
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


def decimal(value):
    return Decimal(str(value or 0))


class Command(BaseCommand):
    help = "Import a legacy Pledger SQLite database into one Django user"

    def add_arguments(self, parser):
        parser.add_argument("database", type=Path)
        parser.add_argument("username")
        parser.add_argument(
            "--clear",
            action="store_true",
            help="Replace this user's existing ledger records before importing",
        )

    def handle(self, *args, **options):
        database_path = options["database"].resolve()
        if not database_path.is_file():
            raise CommandError(f"Database file not found: {database_path}")

        User = get_user_model()
        try:
            user = User.objects.get(username=options["username"])
        except User.DoesNotExist as error:
            raise CommandError(f"Django user not found: {options['username']}") from error

        source = sqlite3.connect(database_path)
        source.row_factory = sqlite3.Row
        try:
            check = source.execute("PRAGMA quick_check").fetchone()[0]
            if check != "ok":
                raise CommandError(f"SQLite integrity check failed: {check}")
            tables = {
                row[0]
                for row in source.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            required = {"accounts", "deposits", "withdrawals"}
            if not required.issubset(tables):
                raise CommandError("The file is not a compatible Pledger database")

            with transaction.atomic():
                if options["clear"]:
                    TransactionAttachment.objects.filter(user=user).delete()
                    Transaction.objects.filter(user=user).delete()
                    Transfer.objects.filter(user=user).delete()
                    Account.objects.filter(user=user).delete()
                    AccountGroup.objects.filter(user=user).delete()
                    AccountOwner.objects.filter(user=user).delete()
                else:
                    existing = (
                        AccountOwner.objects.filter(user=user).exists()
                        or AccountGroup.objects.filter(user=user).exists()
                        or Account.objects.filter(user=user).exclude(protected=True).exists()
                        or Transaction.objects.filter(user=user).exists()
                    )
                    if existing:
                        raise CommandError(
                            "This user already has ledger data. Re-run with --clear to replace it."
                        )
                    Account.objects.filter(user=user, protected=True).delete()

                preference = ensure_user_setup(user)
                Account.objects.filter(user=user).delete()

                owner_map = {}
                if "account_owners" in tables:
                    for row in source.execute("SELECT * FROM account_owners ORDER BY id"):
                        owner = AccountOwner(
                            user=user, name=row["name"], active=bool(row["active"])
                        )
                        owner.full_clean()
                        owner.save()
                        owner_map[row["id"]] = owner

                group_map = {}
                if "account_groups" in tables:
                    for row in source.execute("SELECT * FROM account_groups ORDER BY id"):
                        group = AccountGroup(
                            user=user,
                            owner=owner_map[row["owner_id"]],
                            name=row["name"],
                            active=bool(row["active"]),
                        )
                        group.full_clean()
                        group.save()
                        group_map[row["id"]] = group

                account_map = {}
                account_rows = source.execute("SELECT * FROM accounts ORDER BY id")
                for row in account_rows:
                    account = Account(
                        user=user,
                        account_code=row["account_code"],
                        name=row["name"],
                        account_type=row["account_type"],
                        opening_deposit=decimal(row["opening_deposit"]),
                        opening_withdrawal=decimal(row["opening_withdrawal"]),
                        owner=owner_map.get(row["owner_id"]),
                        group=group_map.get(row["group_id"]),
                        active=bool(row["active"]),
                        protected=row["id"] == 1,
                    )
                    account.full_clean()
                    account.save()
                    account_map[row["id"]] = account

                transfer_map = {}
                if "transfers" in tables:
                    for row in source.execute("SELECT * FROM transfers ORDER BY datetime"):
                        transfer = Transfer(
                            user=user,
                            public_id=row["transfer_id"],
                            occurred_at=parse_datetime(row["datetime"]),
                            amount=decimal(row["amount"]),
                            fee=decimal(row["fee"]),
                            label=row["label"],
                            narration=row["narration"],
                            source_account=account_map[row["source_account_id"]],
                            destination_account=account_map[row["destination_account_id"]],
                        )
                        transfer.full_clean()
                        transfer.save()
                        transfer_map[row["transfer_id"]] = transfer

                transaction_count = 0
                for table, kind in (
                    ("deposits", Transaction.DEPOSIT),
                    ("withdrawals", Transaction.WITHDRAWAL),
                ):
                    for row in source.execute(f"SELECT * FROM {table} ORDER BY id"):
                        entry = Transaction(
                            user=user,
                            public_id=row["transaction_id"],
                            kind=kind,
                            occurred_at=parse_datetime(row["datetime"]),
                            amount=abs(decimal(row["amount"])),
                            fee=decimal(row["fee"]),
                            narration=row["narration"],
                            label=row["label"],
                            account=account_map[row["account_id"]],
                            transfer=transfer_map.get(row["transfer_id"]),
                        )
                        entry.full_clean()
                        entry.save()
                        transaction_count += 1

                attachment_count = 0
                if "transaction_attachments" in tables:
                    columns = {
                        row[1]
                        for row in source.execute("PRAGMA table_info(transaction_attachments)")
                    }
                    data_expression = "file_data" if "file_data" in columns else "NULL"
                    for row in source.execute(
                        f"SELECT *, {data_expression} AS imported_data "
                        "FROM transaction_attachments ORDER BY id"
                    ):
                        if row["imported_data"] is None:
                            raise CommandError(
                                f"Attachment data is missing: {row['original_name']}"
                            )
                        TransactionAttachment.objects.create(
                            user=user,
                            transaction_key=row["transaction_key"],
                            original_name=row["original_name"],
                            stored_name=row["stored_name"],
                            mime_type=row["mime_type"],
                            file_size=row["file_size"],
                            file_data=bytes(row["imported_data"]),
                        )
                        attachment_count += 1

                settings = {}
                if "app_settings" in tables:
                    settings = {
                        row["setting_key"]: row["setting_value"]
                        for row in source.execute("SELECT * FROM app_settings")
                    }
                preference.dark_theme = settings.get("dark_theme") == "1"
                preference.hide_balances = settings.get("hide_balances") == "1"
                try:
                    limit = int(settings.get("attachment_limit_bytes", 10 * 1024 * 1024))
                    if limit > 0:
                        preference.attachment_limit_bytes = limit
                except (TypeError, ValueError):
                    pass
                preference.save()
        finally:
            source.close()

        self.stdout.write(
            self.style.SUCCESS(
                f"Imported {len(account_map)} accounts, {transaction_count} transactions, "
                f"{len(transfer_map)} transfers, and {attachment_count} attachments."
            )
        )
