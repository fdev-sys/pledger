import mimetypes
import re
import secrets
import string
from decimal import Decimal
from pathlib import Path

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import (
    Account,
    InvestmentAccount,
    InvestmentCashMovement,
    InvestmentInstrument,
    InvestmentTrade,
    InvestmentValuation,
    Project,
    ProjectAccount,
    ProjectEntry,
    ProjectFunding,
    Transaction,
    TransactionAttachment,
    Transfer,
    UserConnection,
    UserPreference,
)

ALLOWED_ATTACHMENT_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".txt", ".csv", ".rtf",
    ".odt", ".ods", ".ppt", ".pptx",
}


def ensure_user_setup(user):
    preference, _ = UserPreference.objects.get_or_create(user=user)
    Account.objects.get_or_create(
        user=user,
        account_code="CASH",
        defaults={
            "name": "Cash Account",
            "account_type": Account.ENTITY,
            "protected": True,
        },
    )
    return preference


def public_transaction_id(occurred_at):
    characters = string.ascii_uppercase + string.digits
    date_part = occurred_at.strftime("%Y%m%d")
    for _ in range(100):
        suffix = secrets.choice(string.ascii_uppercase) + secrets.choice(string.digits)
        suffix += "".join(secrets.choice(characters) for _ in range(6))
        candidate = f"{date_part}-{suffix}"
        if not Transaction.objects.filter(public_id=candidate).exists() and not Transfer.objects.filter(public_id=candidate).exists():
            return candidate
    raise RuntimeError("Could not generate a unique transaction ID")


@transaction.atomic
def create_transaction(*, user, kind, account, amount, narration, fee=0, label="general"):
    amount = Decimal(str(amount))
    fee = Decimal(str(fee or 0))
    occurred_at = timezone.now()
    entry = Transaction(
        user=user,
        public_id=public_transaction_id(occurred_at),
        kind=kind,
        occurred_at=occurred_at,
        amount=amount,
        fee=fee,
        narration=str(narration).strip(),
        label=label,
        account=account,
    )
    entry.full_clean()
    entry.save()
    return entry


def connected_user_ids(user):
    accepted = UserConnection.objects.filter(status=UserConnection.ACCEPTED).filter(
        Q(user_a=user) | Q(user_b=user)
    )
    ids = set()
    for connection in accepted:
        ids.add(connection.other_user(user).id)
    return ids


def public_accounts_for_connections(user):
    return Account.objects.filter(
        user_id__in=connected_user_ids(user), is_public=True, active=True
    ).select_related("user").exclude(user=user)


def send_connection_request(*, requester, username):
    from django.contrib.auth import get_user_model

    username = str(username or "").strip()
    if not username or username == requester.username:
        raise ValidationError("Enter another user's exact username.")
    try:
        recipient = get_user_model().objects.get(username=username)
    except get_user_model().DoesNotExist as error:
        raise ValidationError("No connection request was sent.") from error

    connection = UserConnection.between(requester, recipient)
    if connection and connection.status == UserConnection.BLOCKED:
        raise ValidationError("No connection request was sent.")
    if connection and connection.status == UserConnection.ACCEPTED:
        raise ValidationError("You are already connected.")
    if connection and connection.status == UserConnection.PENDING:
        raise ValidationError("A connection request is already pending.")
    if connection:
        connection.status = UserConnection.PENDING
        connection.requested_by = requester
        connection.blocked_by = None
        connection.save(update_fields=("status", "requested_by", "blocked_by", "updated_at"))
        return connection
    return UserConnection.objects.create(
        user_a=requester,
        user_b=recipient,
        requested_by=requester,
        status=UserConnection.PENDING,
    )


@transaction.atomic
def decide_connection(*, connection, user, accept):
    connection = UserConnection.objects.select_for_update().get(pk=connection.pk)
    if connection.requested_by_id == user.id or connection.status != UserConnection.PENDING:
        raise ValidationError("This connection request cannot be updated.")
    connection.status = UserConnection.ACCEPTED if accept else UserConnection.REJECTED
    connection.save(update_fields=("status", "updated_at"))
    return connection


@transaction.atomic
def block_user(*, user, other_user):
    if user.id == other_user.id:
        raise ValidationError("You cannot block yourself.")
    connection = UserConnection.between(user, other_user)
    if connection:
        connection.status = UserConnection.BLOCKED
        connection.blocked_by = user
        connection.save(update_fields=("status", "blocked_by", "updated_at"))
    else:
        connection = UserConnection.objects.create(
            user_a=user,
            user_b=other_user,
            requested_by=user,
            blocked_by=user,
            status=UserConnection.BLOCKED,
        )
    Transfer.objects.filter(
        user__in=(user, other_user),
        destination_account__user__in=(user, other_user),
        status=Transfer.PENDING,
        is_foreign=True,
    ).update(status=Transfer.CANCELLED, responded_at=timezone.now())
    return connection


@transaction.atomic
def unblock_user(*, connection, user):
    connection = UserConnection.objects.select_for_update().get(pk=connection.pk)
    if connection.status != UserConnection.BLOCKED or connection.blocked_by_id != user.id:
        raise ValidationError("Only the user who blocked this relationship can unblock it.")
    connection.delete()


def update_transaction(entry, *, kind, account, amount, narration, fee=0, label="general"):
    if entry.transfer_id:
        raise ValidationError("Transfer entries cannot be edited independently.")
    entry.kind = kind
    entry.account = account
    entry.amount = Decimal(str(amount))
    entry.fee = Decimal(str(fee or 0))
    entry.narration = str(narration).strip()
    entry.label = label
    entry.full_clean()
    entry.save()
    return entry


@transaction.atomic
def create_transfer(
    *, user, source_account, destination_account, amount, narration, fee=0,
    label="general",
):
    amount = Decimal(str(amount))
    fee = Decimal(str(fee or 0))
    occurred_at = timezone.now()
    transfer = Transfer(
        user=user,
        public_id=public_transaction_id(occurred_at),
        occurred_at=occurred_at,
        amount=amount,
        fee=fee,
        label=label,
        narration=str(narration).strip(),
        source_account=source_account,
        destination_account=destination_account,
    )
    transfer.full_clean()
    transfer.save()

    withdrawal = Transaction(
        user=user,
        public_id=transfer.public_id,
        kind=Transaction.WITHDRAWAL,
        occurred_at=occurred_at,
        amount=amount,
        fee=fee,
        narration=transfer.narration,
        label=label,
        account=source_account,
        transfer=transfer,
    )
    destination_entry = Transaction(
        user=user,
        public_id=public_transaction_id(occurred_at),
        kind=Transaction.DEPOSIT,
        occurred_at=occurred_at,
        amount=amount,
        fee=0,
        narration=transfer.narration,
        label=label,
        account=destination_account,
        transfer=transfer,
    )
    withdrawal.full_clean()
    destination_entry.full_clean()
    withdrawal.save()
    destination_entry.save()
    return transfer


@transaction.atomic
def create_foreign_transfer(
    *, user, source_account, destination_account, amount, narration, fee=0,
    label="general", idempotency_token="",
):
    if source_account.user_id != user.id:
        raise ValidationError("Choose one of your accounts as the source.")
    if not destination_account.active or not destination_account.is_public:
        raise ValidationError("The selected destination account is not available.")
    if not UserConnection.are_connected(user, destination_account.user):
        raise ValidationError("Connect with this user before sending a transfer.")
    token = str(idempotency_token or secrets.token_hex(24))[:64]
    existing = Transfer.objects.filter(user=user, idempotency_token=token).first()
    if existing:
        return existing
    occurred_at = timezone.now()
    transfer = Transfer(
        user=user,
        public_id=public_transaction_id(occurred_at),
        occurred_at=occurred_at,
        amount=Decimal(str(amount)),
        fee=Decimal(str(fee or 0)),
        label=label,
        narration=str(narration).strip(),
        source_account=source_account,
        destination_account=destination_account,
        status=Transfer.PENDING,
        is_foreign=True,
        idempotency_token=token,
    )
    transfer.full_clean()
    transfer.save()
    return transfer


@transaction.atomic
def respond_to_foreign_transfer(*, transfer, user, accept):
    transfer = Transfer.objects.select_for_update().select_related(
        "source_account", "destination_account"
    ).get(pk=transfer.pk)
    if not transfer.is_foreign or transfer.destination_account.user_id != user.id:
        raise ValidationError("This transfer request is not addressed to you.")
    if transfer.status != Transfer.PENDING:
        raise ValidationError("This transfer request has already been resolved.")
    if not UserConnection.are_connected(transfer.user, user):
        raise ValidationError("The connection is no longer active.")
    if accept:
        if not transfer.source_account.active or not transfer.destination_account.active:
            raise ValidationError("One of the transfer accounts is no longer active.")
        if not transfer.destination_account.is_public:
            raise ValidationError("The destination account is no longer public.")
        withdrawal = Transaction(
            user=transfer.user,
            public_id=transfer.public_id,
            kind=Transaction.WITHDRAWAL,
            occurred_at=transfer.occurred_at,
            amount=transfer.amount,
            fee=transfer.fee,
            narration=transfer.narration,
            label=transfer.label,
            account=transfer.source_account,
            transfer=transfer,
        )
        deposit = Transaction(
            user=user,
            public_id=public_transaction_id(transfer.occurred_at),
            kind=Transaction.DEPOSIT,
            occurred_at=transfer.occurred_at,
            amount=transfer.amount,
            fee=0,
            narration=transfer.narration,
            label=transfer.label,
            account=transfer.destination_account,
            transfer=transfer,
        )
        withdrawal.full_clean()
        deposit.full_clean()
        withdrawal.save()
        deposit.save()
        transfer.status = Transfer.ACCEPTED
    else:
        transfer.status = Transfer.REJECTED
    transfer.responded_at = timezone.now()
    transfer.save(update_fields=("status", "responded_at"))
    return transfer


@transaction.atomic
def cancel_foreign_transfer(*, transfer, user):
    transfer = Transfer.objects.select_for_update().get(pk=transfer.pk)
    if transfer.user_id != user.id or not transfer.is_foreign:
        raise ValidationError("You cannot cancel this transfer request.")
    if transfer.status != Transfer.PENDING:
        raise ValidationError("Only pending transfer requests can be cancelled.")
    transfer.status = Transfer.CANCELLED
    transfer.responded_at = timezone.now()
    transfer.save(update_fields=("status", "responded_at"))
    return transfer


@transaction.atomic
def fund_project(*, project, source_account, amount, narration, fee=0):
    project = Project.objects.select_for_update().get(pk=project.pk)
    source_account = Account.objects.select_for_update().get(pk=source_account.pk)
    amount = Decimal(str(amount))
    fee = Decimal(str(fee or 0))
    if not project.active:
        raise ValidationError("Archived projects cannot receive funding.")
    if source_account.user_id != project.user_id:
        raise ValidationError("Use one of your own normal accounts to fund this project.")
    if not source_account.active:
        raise ValidationError("Archived accounts cannot fund projects.")
    if source_account.account_type == Account.PROXY:
        raise ValidationError("Proxy accounts cannot fund projects.")
    if amount <= 0 or fee < 0:
        raise ValidationError("Funding amount must be positive and fee cannot be negative.")
    occurred_at = timezone.now()
    entry = Transaction(
        user=project.user,
        public_id=public_transaction_id(occurred_at),
        kind=Transaction.WITHDRAWAL,
        occurred_at=occurred_at,
        amount=amount,
        fee=fee,
        narration=str(narration).strip(),
        label="expense",
        account=source_account,
    )
    entry.full_clean()
    entry.save()
    funding = ProjectFunding(
        project=project,
        source_account=source_account,
        source_transaction=entry,
        amount=amount,
        fee=fee,
        narration=entry.narration,
        occurred_at=occurred_at,
    )
    funding.full_clean()
    funding.save()
    return funding


@transaction.atomic
def create_project_entry(*, project, source_account, destination_account, amount, narration):
    project = Project.objects.select_for_update().get(pk=project.pk)
    amount = Decimal(str(amount))
    if not project.active:
        raise ValidationError("Archived projects cannot receive new entries.")
    if source_account and source_account.project_id != project.id:
        raise ValidationError("The source account belongs to a different project.")
    if destination_account and destination_account.project_id != project.id:
        raise ValidationError("The destination account belongs to a different project.")
    if source_account and not source_account.active:
        raise ValidationError("Archived project accounts cannot send funds.")
    if destination_account and not destination_account.active:
        raise ValidationError("Archived project accounts cannot receive funds.")
    if source_account_id := getattr(source_account, "id", None):
        if destination_account and destination_account.id == source_account_id:
            raise ValidationError("Choose two different project accounts.")
        available = ProjectAccount.objects.select_for_update().get(pk=source_account_id).balance
        if amount > available:
            raise ValidationError("The source project account has insufficient funds.")
    else:
        available = project.available_balance
        if amount > available:
            raise ValidationError("The project does not have enough available funds.")
    if not source_account and not destination_account:
        raise ValidationError("Choose a destination or source project account.")
    entry = ProjectEntry(
        project=project,
        source_account=source_account,
        destination_account=destination_account,
        amount=amount,
        narration=str(narration).strip(),
        occurred_at=timezone.now(),
    )
    entry.full_clean()
    entry.save()
    return entry


@transaction.atomic
def fund_investment(*, account, ledger_account, amount, narration, fee=0):
    account = InvestmentAccount.objects.select_for_update().get(pk=account.pk)
    ledger_account = Account.objects.select_for_update().get(pk=ledger_account.pk)
    amount = Decimal(str(amount))
    fee = Decimal(str(fee or 0))
    if not account.active:
        raise ValidationError("Archived investment accounts cannot receive funds.")
    if ledger_account.user_id != account.user_id:
        raise ValidationError("Choose a ledger account owned by the investment owner.")
    if not ledger_account.active:
        raise ValidationError("Archived ledger accounts cannot fund investments.")
    if ledger_account.account_type == Account.PROXY:
        raise ValidationError("Proxy accounts cannot fund investments.")
    if amount <= 0 or fee < 0:
        raise ValidationError("Funding amount must be positive and fee cannot be negative.")
    occurred_at = timezone.now()
    ledger_transaction = Transaction(
        user=account.user,
        public_id=public_transaction_id(occurred_at),
        kind=Transaction.WITHDRAWAL,
        occurred_at=occurred_at,
        amount=amount,
        fee=fee,
        narration=str(narration).strip(),
        label="general",
        account=ledger_account,
    )
    ledger_transaction.full_clean()
    ledger_transaction.save()
    movement = InvestmentCashMovement(
        account=account,
        ledger_account=ledger_account,
        ledger_transaction=ledger_transaction,
        kind=InvestmentCashMovement.FUNDING,
        amount=amount,
        fee=fee,
        narration=ledger_transaction.narration,
        occurred_at=occurred_at,
    )
    movement.full_clean()
    movement.save()
    return movement


@transaction.atomic
def withdraw_investment(*, account, ledger_account, amount, narration, fee=0):
    account = InvestmentAccount.objects.select_for_update().get(pk=account.pk)
    ledger_account = Account.objects.select_for_update().get(pk=ledger_account.pk)
    amount = Decimal(str(amount))
    fee = Decimal(str(fee or 0))
    if not account.active:
        raise ValidationError("Archived investment accounts cannot send funds.")
    if ledger_account.user_id != account.user_id:
        raise ValidationError("Choose a ledger account owned by the investment owner.")
    if not ledger_account.active:
        raise ValidationError("Archived ledger accounts cannot receive investment withdrawals.")
    if ledger_account.account_type == Account.PROXY:
        raise ValidationError("Proxy accounts cannot receive investment withdrawals.")
    if amount <= 0 or fee < 0:
        raise ValidationError("Withdrawal amount must be positive and fee cannot be negative.")
    if amount > account.available_cash:
        raise ValidationError("The investment account has insufficient available cash.")
    occurred_at = timezone.now()
    ledger_transaction = Transaction(
        user=account.user,
        public_id=public_transaction_id(occurred_at),
        kind=Transaction.DEPOSIT,
        occurred_at=occurred_at,
        amount=amount,
        fee=fee,
        narration=str(narration).strip(),
        label="general",
        account=ledger_account,
    )
    ledger_transaction.full_clean()
    ledger_transaction.save()
    movement = InvestmentCashMovement(
        account=account,
        ledger_account=ledger_account,
        ledger_transaction=ledger_transaction,
        kind=InvestmentCashMovement.WITHDRAWAL,
        amount=amount,
        fee=fee,
        narration=ledger_transaction.narration,
        occurred_at=occurred_at,
    )
    movement.full_clean()
    movement.save()
    return movement


@transaction.atomic
def record_investment_income(*, account, amount, narration):
    account = InvestmentAccount.objects.select_for_update().get(pk=account.pk)
    amount = Decimal(str(amount))
    if not account.active:
        raise ValidationError("Archived investment accounts cannot receive income.")
    movement = InvestmentCashMovement(
        account=account,
        kind=InvestmentCashMovement.INCOME,
        amount=amount,
        narration=str(narration).strip(),
        occurred_at=timezone.now(),
    )
    movement.full_clean()
    movement.save()
    return movement


@transaction.atomic
def record_investment_trade(
    *, account, instrument, kind, quantity, unit_price, narration="", fee=0
):
    account = InvestmentAccount.objects.select_for_update().get(pk=account.pk)
    instrument = InvestmentInstrument.objects.select_for_update().get(pk=instrument.pk)
    quantity = Decimal(str(quantity))
    unit_price = Decimal(str(unit_price))
    fee = Decimal(str(fee or 0))
    if not account.active:
        raise ValidationError("Archived investment accounts cannot record trades.")
    if instrument.account_id != account.id:
        raise ValidationError("The instrument belongs to a different investment account.")
    trade = InvestmentTrade(
        account=account,
        instrument=instrument,
        kind=kind,
        quantity=quantity,
        unit_price=unit_price,
        fee=fee,
        narration=str(narration).strip(),
        occurred_at=timezone.now(),
    )
    trade.full_clean()
    if kind == InvestmentTrade.BUY and trade.gross_amount > account.available_cash:
        raise ValidationError("The investment account has insufficient available cash.")
    if kind == InvestmentTrade.SELL and quantity > instrument.quantity:
        raise ValidationError("The investment account does not hold enough units to sell.")
    trade.save()
    return trade


@transaction.atomic
def record_investment_valuation(*, instrument, price):
    instrument = InvestmentInstrument.objects.select_for_update().get(pk=instrument.pk)
    if not instrument.account.active:
        raise ValidationError("Archived investment accounts cannot be valued.")
    valuation = InvestmentValuation(
        instrument=instrument,
        price=Decimal(str(price)),
        occurred_at=timezone.now(),
    )
    valuation.full_clean()
    valuation.save()
    return valuation


def filtered_transactions(user, filters):
    queryset = Transaction.objects.filter(user=user).select_related(
        "account",
        "account__owner",
        "account__group",
        "transfer",
        "transfer__source_account__user",
        "transfer__destination_account__user",
    )
    account_id = filters.get("account")
    scope = filters.get("scope") or "all"
    kind = filters.get("kind")
    label = filters.get("label")
    start = filters.get("start")
    end = filters.get("end")
    search = str(filters.get("search") or "").strip()
    if account_id:
        queryset = queryset.filter(account_id=account_id)
    if scope == "local":
        queryset = queryset.filter(Q(transfer__isnull=True) | Q(transfer__is_foreign=False))
    elif scope == "inter_user":
        queryset = queryset.filter(transfer__is_foreign=True)
    if kind:
        queryset = queryset.filter(kind=kind)
    if label:
        queryset = queryset.filter(label=label)
    if start:
        queryset = queryset.filter(occurred_at__date__gte=start)
    if end:
        queryset = queryset.filter(occurred_at__date__lte=end)
    if search:
        queryset = queryset.filter(
            Q(public_id__icontains=search)
            | Q(narration__icontains=search)
            | Q(account__name__icontains=search)
            | Q(account__account_code__icontains=search)
            | Q(account__owner__name__icontains=search)
            | Q(account__group__name__icontains=search)
            | Q(transfer__source_account__account_code__icontains=search)
            | Q(transfer__source_account__name__icontains=search)
            | Q(transfer__source_account__user__username__icontains=search)
            | Q(transfer__destination_account__account_code__icontains=search)
            | Q(transfer__destination_account__name__icontains=search)
            | Q(transfer__destination_account__user__username__icontains=search)
        )
    return queryset


def ledger_summary(user):
    financial_transactions = Transaction.objects.filter(user=user).exclude(
        account__account_type=Account.PROXY
    )
    totals = financial_transactions.aggregate(
        deposits=Coalesce(Sum("amount", filter=Q(kind=Transaction.DEPOSIT)), Decimal("0")),
        deposit_fees=Coalesce(Sum("fee", filter=Q(kind=Transaction.DEPOSIT)), Decimal("0")),
        withdrawals=Coalesce(
            Sum("amount", filter=Q(kind=Transaction.WITHDRAWAL)), Decimal("0")
        ),
        withdrawal_fees=Coalesce(
            Sum("fee", filter=Q(kind=Transaction.WITHDRAWAL)), Decimal("0")
        ),
    )
    accounts = Account.objects.filter(user=user)
    opening = accounts.exclude(account_type=Account.PROXY).aggregate(
        deposits=Coalesce(Sum("opening_deposit"), Decimal("0")),
        withdrawals=Coalesce(Sum("opening_withdrawal"), Decimal("0")),
    )
    net_deposits = totals["deposits"] - totals["deposit_fees"]
    net_withdrawals = totals["withdrawals"] + totals["withdrawal_fees"]
    return {
        "deposits": totals["deposits"],
        "withdrawals": totals["withdrawals"],
        "balance": opening["deposits"] - opening["withdrawals"] + net_deposits - net_withdrawals,
        "account_count": accounts.filter(active=True).count(),
    }


def safe_attachment_name(filename):
    name = Path(str(filename or "")).name.strip()
    name = "".join(character for character in name if character.isprintable())
    for character in '<>:"/\\|?*':
        name = name.replace(character, "_")
    name = name.strip(" ._")
    if not name:
        raise ValidationError("Attachment name is required.")
    if Path(name).suffix.lower() not in ALLOWED_ATTACHMENT_EXTENSIONS:
        raise ValidationError("This file type is not allowed.")
    return name


def safe_response_content_type(value):
    value = "".join(character for character in str(value or "") if character.isprintable()).strip()
    if re.fullmatch(
        r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+(?:\s*;[^;\r\n]+)*",
        value,
    ):
        return value
    return "application/octet-stream"


@transaction.atomic
def add_attachment(*, user, transaction_key, uploaded_file):
    original_name = safe_attachment_name(uploaded_file.name)
    data = uploaded_file.read()
    if not data:
        raise ValidationError("The attachment is empty.")
    preference = ensure_user_setup(user)
    used = TransactionAttachment.objects.filter(
        user=user, transaction_key=transaction_key
    ).aggregate(total=Coalesce(Sum("file_size"), 0))["total"]
    if used + len(data) > preference.attachment_limit_bytes:
        remaining = max(0, preference.attachment_limit_bytes - used)
        raise ValidationError(
            f"Attachment limit exceeded. Only {remaining / 1024 / 1024:.2f} MB remains."
        )
    mime_type = safe_response_content_type(
        uploaded_file.content_type or mimetypes.guess_type(original_name)[0]
    )
    return TransactionAttachment.objects.create(
        user=user,
        transaction_key=transaction_key,
        original_name=original_name,
        stored_name=f"{secrets.token_hex(16)}{Path(original_name).suffix.lower()}",
        mime_type=mime_type or "application/octet-stream",
        file_size=len(data),
        file_data=data,
    )
