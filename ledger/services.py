import mimetypes
import re
import secrets
import string
import zlib
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import (
    Account,
    AccountShare,
    ChatAttachment,
    Contact,
    Conversation,
    FinancialSnapshot,
    FinancialSnapshotEntry,
    InvestmentBalanceAccount,
    InvestmentBalanceAdjustment,
    InvestmentPayout,
    Project,
    ProjectAccount,
    ProjectEntry,
    ProjectFunding,
    ProjectTransactionAttachment,
    ProjectTransactionBreakdown,
    ProjectConversation,
    ProjectMessage,
    ProjectMembership,
    ProjectChatAttachment,
    ProjectRequest,
    Message,
    FinancialRequest,
    Transaction,
    TransactionBreakdown,
    TransactionAttachment,
    Transfer,
    UserPreference,
)

ALLOWED_ATTACHMENT_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".txt", ".csv", ".rtf",
    ".odt", ".ods", ".ppt", ".pptx",
}
ATTACHMENT_COMPRESSION_PREFIX = b"PLEDGER-ZLIB1\0"
ATTACHMENT_MIME_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".rtf": "application/rtf",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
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


@transaction.atomic
def request_contact(*, user, recipient):
    if user.pk == recipient.pk:
        raise ValidationError("You cannot add yourself as a contact.")
    user_a, user_b = Contact.user_pair(user, recipient)
    contact = (
        Contact.objects.select_for_update()
        .filter(user_a=user_a, user_b=user_b)
        .first()
    )
    if contact is None:
        return Contact.objects.create(
            requester=user,
            user_a=user_a,
            user_b=user_b,
            status=Contact.PENDING,
        )
    if contact.status == Contact.BLOCKED:
        raise ValidationError("A contact request cannot be sent to this user.")
    if contact.status == Contact.ACCEPTED:
        raise ValidationError("This user is already in your contacts.")
    if contact.status == Contact.PENDING:
        raise ValidationError("A contact request is already pending.")
    contact.requester = user
    contact.status = Contact.PENDING
    contact.blocked_by = None
    contact.requested_at = timezone.now()
    contact.responded_at = None
    contact.save(update_fields=(
        "requester",
        "status",
        "blocked_by",
        "requested_at",
        "responded_at",
        "updated_at",
    ))
    return contact


@transaction.atomic
def respond_to_contact(*, contact, user, accept):
    contact = Contact.objects.select_for_update().get(pk=contact.pk)
    if contact.requester_id == user.pk:
        raise ValidationError("You cannot respond to your own contact request.")
    if user.pk not in (contact.user_a_id, contact.user_b_id):
        raise ValidationError("This contact request is not available.")
    if contact.status != Contact.PENDING:
        raise ValidationError("This contact request is no longer pending.")
    contact.status = Contact.ACCEPTED if accept else Contact.REJECTED
    contact.responded_at = timezone.now()
    contact.save(update_fields=("status", "responded_at", "updated_at"))
    if accept:
        Conversation.objects.get_or_create(contact=contact)
    return contact


@transaction.atomic
def remove_contact(*, contact, user):
    contact = Contact.objects.select_for_update().get(pk=contact.pk)
    if user.pk not in (contact.user_a_id, contact.user_b_id):
        raise ValidationError("This contact is not available.")
    if contact.status != Contact.ACCEPTED:
        raise ValidationError("Only accepted contacts can be removed.")
    contact.status = Contact.REMOVED
    contact.responded_at = timezone.now()
    contact.save(update_fields=("status", "responded_at", "updated_at"))
    _revoke_contact_account_shares(contact)
    return contact


@transaction.atomic
def cancel_contact_request(*, contact, user):
    contact = Contact.objects.select_for_update().get(pk=contact.pk)
    if contact.requester_id != user.pk or contact.status != Contact.PENDING:
        raise ValidationError("Only your pending contact requests can be cancelled.")
    contact.status = Contact.REMOVED
    contact.responded_at = timezone.now()
    contact.save(update_fields=("status", "responded_at", "updated_at"))
    return contact


@transaction.atomic
def block_contact(*, contact, user):
    contact = Contact.objects.select_for_update().get(pk=contact.pk)
    if user.pk not in (contact.user_a_id, contact.user_b_id):
        raise ValidationError("This contact is not available.")
    if contact.status == Contact.BLOCKED:
        raise ValidationError("This contact is already blocked.")
    contact.status = Contact.BLOCKED
    contact.blocked_by = user
    contact.responded_at = timezone.now()
    contact.save(update_fields=("status", "blocked_by", "responded_at", "updated_at"))
    _revoke_contact_account_shares(contact)
    return contact


def _revoke_contact_account_shares(contact):
    now = timezone.now()
    AccountShare.objects.filter(
        Q(account__user=contact.user_a, user=contact.user_b)
        | Q(account__user=contact.user_b, user=contact.user_a),
        revoked_at__isnull=True,
    ).update(revoked_at=now)
    ProjectMembership.objects.filter(
        Q(project__user=contact.user_a, user=contact.user_b)
        | Q(project__user=contact.user_b, user=contact.user_a),
        revoked_at__isnull=True,
    ).update(revoked_at=now)


def active_shared_account_ids(user):
    accepted_contacts = Contact.objects.filter(
        status=Contact.ACCEPTED,
    ).filter(
        Q(user_a_id=user.pk, user_b_id=OuterRef("account__user_id"))
        | Q(user_b_id=user.pk, user_a_id=OuterRef("account__user_id"))
    )
    return AccountShare.objects.filter(
        user=user,
        revoked_at__isnull=True,
    ).annotate(
        contact_is_accepted=Exists(accepted_contacts)
    ).filter(
        contact_is_accepted=True
    ).values_list("account_id", flat=True)


def active_project_ids(user):
    accepted_contacts = Contact.objects.filter(status=Contact.ACCEPTED).filter(
        Q(user_a_id=user.pk, user_b_id=OuterRef("project__user_id"))
        | Q(user_b_id=user.pk, user_a_id=OuterRef("project__user_id"))
    )
    return ProjectMembership.objects.filter(
        user=user,
        revoked_at__isnull=True,
    ).annotate(
        contact_is_accepted=Exists(accepted_contacts)
    ).filter(
        contact_is_accepted=True
    ).values_list("project_id", flat=True)


def can_access_project(project, user):
    return (
        project.user_id == user.pk
        or active_project_ids(user).filter(project_id=project.pk).exists()
    )


@transaction.atomic
def share_account(*, account, contact, owner):
    account = Account.objects.select_for_update().get(pk=account.pk)
    contact = Contact.objects.select_for_update().get(pk=contact.pk)
    if account.user_id != owner.pk:
        raise ValidationError("Only the account owner can share this account.")
    if contact.status != Contact.ACCEPTED or owner.pk not in (
        contact.user_a_id,
        contact.user_b_id,
    ):
        raise ValidationError("The account can be shared only with an accepted contact.")
    recipient = contact.other_user(owner)
    share = AccountShare.objects.filter(account=account, user=recipient).first()
    if share is None:
        return AccountShare.objects.create(
            account=account,
            user=recipient,
            granted_by=owner,
            role=AccountShare.CONTRIBUTOR,
        )
    if share.revoked_at:
        share.revoked_at = None
        share.role = AccountShare.CONTRIBUTOR
        share.granted_by = owner
        share.save(update_fields=("revoked_at", "role", "granted_by"))
    return share


@transaction.atomic
def revoke_account_share(*, share, owner):
    share = AccountShare.objects.select_for_update().select_related("account").get(
        pk=share.pk
    )
    if share.account.user_id != owner.pk:
        raise ValidationError("Only the account owner can revoke this share.")
    if share.revoked_at is None:
        share.revoked_at = timezone.now()
        share.save(update_fields=("revoked_at",))
    return share


@transaction.atomic
def get_or_create_conversation(*, contact, user):
    contact = (
        Contact.objects.select_for_update()
        .select_related("user_a", "user_b")
        .get(pk=contact.pk)
    )
    if user.pk not in (contact.user_a_id, contact.user_b_id):
        raise ValidationError("This conversation is not available.")
    if contact.status != Contact.ACCEPTED:
        raise ValidationError("Messages are available only to accepted contacts.")
    conversation, _ = Conversation.objects.get_or_create(contact=contact)
    return conversation


def serialize_message(message):
    payload = {
        "id": message.pk,
        "sender_id": message.sender_id,
        "body": message.body,
        "created_at": message.created_at.isoformat(),
        "read_at": message.read_at.isoformat() if message.read_at else None,
    }
    try:
        financial_request = message.financial_request
    except FinancialRequest.DoesNotExist:
        return payload
    payload["financial_request"] = {
        "id": financial_request.pk,
        "request_type": financial_request.get_request_type_display(),
        "status": financial_request.status,
        "account_code": financial_request.account.account_code,
        "account_owner_id": financial_request.account.user_id,
        "can_review_id": (
            financial_request.message.conversation.other_user(
                financial_request.message.sender
            ).pk
            if financial_request.request_type == FinancialRequest.VALIDATION
            else financial_request.account.user_id
        ),
        "transaction_id": (
            financial_request.transaction.public_id
            if financial_request.transaction_id
            else ""
        ),
        "payload": financial_request.payload,
        "attachment": (
            {
                "id": financial_request.attachment_id,
                "name": financial_request.attachment.original_name,
            }
            if financial_request.attachment_id
            else None
        ),
    }
    return payload


def broadcast_message_created(message):
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f"conversation_{message.conversation_id}",
        {
            "type": "message.created",
            "message": serialize_message(message),
        },
    )


def broadcast_messages_read(conversation_id, reader_id):
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f"conversation_{conversation_id}",
        {
            "type": "messages.read",
            "reader_id": reader_id,
        },
    )


def broadcast_financial_request_updated(financial_request):
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f"conversation_{financial_request.message.conversation_id}",
        {
            "type": "financial_request.updated",
            "financial_request": {
                "id": financial_request.pk,
                "message_id": financial_request.message_id,
                "status": financial_request.status,
            },
        },
    )


@transaction.atomic
def send_message(*, conversation, user, body, client_id):
    conversation = (
        Conversation.objects.select_for_update()
        .select_related("contact")
        .get(pk=conversation.pk)
    )
    if not conversation.includes(user):
        raise ValidationError("This conversation is not available.")
    if not conversation.can_message():
        raise ValidationError("This contact relationship is no longer active.")

    client_id = str(client_id).strip()
    if not client_id:
        raise ValidationError("The message client ID is required.")
    existing = Message.objects.filter(
        sender=user,
        client_id=client_id,
    ).first()
    if existing is not None:
        if existing.conversation_id != conversation.pk:
            raise ValidationError("This message ID has already been used.")
        return existing, False

    message = Message(
        conversation=conversation,
        sender=user,
        body=body,
        client_id=client_id,
    )
    message.full_clean()
    message.save()
    conversation.last_message_at = message.created_at
    conversation.save(update_fields=("last_message_at",))
    transaction.on_commit(lambda: broadcast_message_created(message))
    return message, True


@transaction.atomic
def create_financial_request(
    *,
    conversation,
    sender,
    request_type,
    account,
    client_id,
    target_transaction=None,
    description="",
    amount=None,
    uploaded_file=None,
):
    conversation = Conversation.objects.select_for_update().select_related(
        "contact"
    ).get(pk=conversation.pk)
    account = Account.objects.select_for_update().get(pk=account.pk)
    if not conversation.includes(sender) or not conversation.can_message():
        raise ValidationError("This conversation is not available.")
    if account.user_id not in (
        conversation.contact.user_a_id,
        conversation.contact.user_b_id,
    ):
        raise ValidationError("The selected account owner is not in this conversation.")
    if request_type == FinancialRequest.VALIDATION:
        if account.user_id != sender.pk:
            raise ValidationError("Only the account owner can request validation.")
        if not AccountShare.objects.filter(
            account=account,
            user=conversation.other_user(sender),
            role=AccountShare.CONTRIBUTOR,
            revoked_at__isnull=True,
        ).exists():
            raise ValidationError("The account must be shared with this contact.")
    else:
        share = AccountShare.objects.filter(
            account=account,
            user=sender,
            role=AccountShare.CONTRIBUTOR,
            revoked_at__isnull=True,
        ).first()
        if share is None:
            raise ValidationError("The account must be shared with you as a contributor.")
    if target_transaction is not None and (
        target_transaction.account_id != account.pk
        or target_transaction.user_id != account.user_id
    ):
        raise ValidationError("The transaction does not belong to this shared account.")

    summary = {
        FinancialRequest.ATTACHMENT: "Transaction attachment requested",
        FinancialRequest.SUBTRANSACTION: "Subtransaction requested",
        FinancialRequest.VALIDATION: "Transaction validation requested",
    }[request_type]
    if description:
        summary = f"{summary}: {description.strip()}"
    message, created = send_message(
        conversation=conversation,
        user=sender,
        body=summary,
        client_id=client_id,
    )
    if not created:
        existing = getattr(message, "financial_request", None)
        if existing is None:
            raise ValidationError("This message ID has already been used.")
        return existing

    chat_attachment = None
    if uploaded_file is not None:
        original_name = safe_attachment_name(uploaded_file.name)
        data = uploaded_file.read()
        if not data:
            raise ValidationError("The attachment is empty.")
        max_bytes = getattr(settings, "CHAT_ATTACHMENT_MAX_BYTES", 10 * 1024 * 1024)
        if len(data) > max_bytes:
            raise ValidationError("The chat attachment exceeds the maximum file size.")
        chat_attachment = ChatAttachment.objects.create(
            conversation=conversation,
            uploaded_by=sender,
            original_name=original_name,
            mime_type=attachment_content_type(original_name),
            file_size=len(data),
            file_data=compress_attachment_data(data),
        )

    payload = {
        "description": str(description or "").strip(),
        "amount": str(abs(amount)) if amount is not None else "",
    }
    return FinancialRequest.objects.create(
        message=message,
        request_type=request_type,
        account=account,
        transaction=target_transaction,
        attachment=chat_attachment,
        payload=payload,
    )


@transaction.atomic
def review_financial_request(*, financial_request, owner, accept, reason=""):
    financial_request = (
        FinancialRequest.objects.select_for_update()
        .select_related(
            "account",
            "transaction",
            "attachment",
            "message__conversation__contact",
        )
        .get(pk=financial_request.pk)
    )
    is_validation = financial_request.request_type == FinancialRequest.VALIDATION
    if is_validation:
        if financial_request.message.sender_id == owner.pk:
            raise ValidationError("The account owner cannot validate their own request.")
        if financial_request.transaction.user_id != owner.pk:
            expected_reviewer = AccountShare.objects.filter(
                account=financial_request.account,
                user=owner,
                role=AccountShare.CONTRIBUTOR,
                revoked_at__isnull=True,
            )
            if not expected_reviewer.exists():
                raise ValidationError("Only an active account collaborator can validate.")
    elif financial_request.account.user_id != owner.pk:
        raise ValidationError("Only the account owner can review this request.")
    if financial_request.status != FinancialRequest.PENDING:
        raise ValidationError("This request has already been reviewed.")
    conversation = financial_request.message.conversation
    if not conversation.includes(owner) or not conversation.can_message():
        raise ValidationError("This request is not available.")
    if not accept:
        financial_request.status = FinancialRequest.REJECTED
        financial_request.reviewed_by = owner
        financial_request.reviewed_at = timezone.now()
        financial_request.review_reason = str(reason or "").strip()[:500]
        financial_request.save(
            update_fields=(
                "status",
                "reviewed_by",
                "reviewed_at",
                "review_reason",
            )
        )
        transaction.on_commit(
            lambda: broadcast_financial_request_updated(financial_request)
        )
        return financial_request

    if is_validation:
        validator_share = AccountShare.objects.filter(
            account=financial_request.account,
            user=owner,
            role=AccountShare.CONTRIBUTOR,
            revoked_at__isnull=True,
        )
        if not validator_share.exists():
            raise ValidationError("Sharing was revoked, so this request cannot be accepted.")
    elif not AccountShare.objects.filter(
        account=financial_request.account,
        user=financial_request.message.sender,
        role=AccountShare.CONTRIBUTOR,
        revoked_at__isnull=True,
    ).exists():
        raise ValidationError("Sharing was revoked, so this request cannot be accepted.")

    payload = financial_request.payload
    if financial_request.request_type == FinancialRequest.ATTACHMENT:
        entry = financial_request.transaction
        transaction_key = entry.transfer.public_id if entry.transfer_id else entry.public_id
        uploaded_file = SimpleUploadedFile(
            financial_request.attachment.original_name,
            decompress_attachment_data(financial_request.attachment.file_data),
            content_type=financial_request.attachment.mime_type,
        )
        add_attachment(
            user=owner,
            transaction_key=transaction_key,
            uploaded_file=uploaded_file,
        )
    elif financial_request.request_type == FinancialRequest.SUBTRANSACTION:
        entry = (
            Transaction.objects.select_for_update()
            .select_related("transfer")
            .get(pk=financial_request.transaction_id)
        )
        breakdown_entry = (
            entry.transfer.transactions.filter(kind=Transaction.WITHDRAWAL).first()
            if entry.transfer_id
            else entry
        )
        if breakdown_entry is None:
            raise ValidationError("The transfer source transaction was not found.")
        current_total = breakdown_entry.breakdowns.aggregate(
            total=Coalesce(Sum("amount"), Decimal("0"))
        )["total"]
        amount = abs(Decimal(payload["amount"]))
        if current_total + amount > breakdown_entry.amount:
            raise ValidationError("Subtransactions cannot exceed the transaction amount.")
        breakdown = TransactionBreakdown(
            transaction=breakdown_entry,
            description=payload["description"],
            amount=amount,
        )
        breakdown.full_clean()
        breakdown.save()
    elif financial_request.request_type == FinancialRequest.VALIDATION:
        entry = (
            Transaction.objects.select_for_update()
            .get(pk=financial_request.transaction_id)
        )
        if entry.validated_by_id not in (None, owner.pk):
            raise ValidationError(
                f"This transaction must be revalidated by {entry.validated_by.username}."
            )
        entry.validated_by = owner
        entry.validated_at = timezone.now()
        entry.save(update_fields=("validated_by", "validated_at"))

    financial_request.status = FinancialRequest.ACCEPTED
    financial_request.reviewed_by = owner
    financial_request.reviewed_at = timezone.now()
    financial_request.review_reason = ""
    financial_request.save(
        update_fields=(
            "transaction",
            "status",
            "reviewed_by",
            "reviewed_at",
            "review_reason",
        )
    )
    transaction.on_commit(
        lambda: broadcast_financial_request_updated(financial_request)
    )
    return financial_request


@transaction.atomic
def mark_conversation_read(*, conversation, user):
    if not conversation.includes(user):
        raise ValidationError("This conversation is not available.")
    now = timezone.now()
    count = Message.objects.filter(
        conversation=conversation,
        read_at__isnull=True,
    ).exclude(sender=user).update(read_at=now)
    if count:
        transaction.on_commit(
            lambda: broadcast_messages_read(conversation.pk, user.pk)
        )
    return count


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
def create_transaction(
    *, user, kind, account, amount, narration, details="", fee=0, label="general",
    occurred_at=None
):
    account = Account.objects.select_for_update().get(pk=account.pk)
    amount = Decimal(str(amount))
    fee = Decimal(str(fee or 0))
    if occurred_at is None:
        occurred_at = timezone.now()
    entry = Transaction(
        user=user,
        public_id=public_transaction_id(occurred_at),
        kind=kind,
        occurred_at=occurred_at,
        amount=amount,
        fee=fee,
        narration=str(narration).strip(),
        details=str(details).strip(),
        label=label,
        account=account,
    )
    entry.full_clean()
    entry.save()
    return entry


def update_transaction(
    entry, *, kind, account, amount, narration, occurred_at, details="", fee=0,
    label="general"
):
    if entry.transfer_id:
        raise ValidationError("Transfer entries cannot be edited independently.")
    account = Account.objects.select_for_update().get(pk=account.pk)
    entry.kind = kind
    entry.account = account
    entry.amount = Decimal(str(amount))
    entry.fee = Decimal(str(fee or 0))
    entry.narration = str(narration).strip()
    entry.details = str(details).strip()
    entry.label = label
    entry.occurred_at = occurred_at if occurred_at is not None else timezone.now()
    entry.full_clean()
    entry.save()
    return entry


@transaction.atomic
def create_transfer(
    *, user, source_account, destination_account, amount, narration, details="", fee=0,
    label="general", occurred_at=None,
):
    source_account = Account.objects.select_for_update().get(pk=source_account.pk)
    destination_account = Account.objects.select_for_update().get(pk=destination_account.pk)
    amount = Decimal(str(amount))
    fee = Decimal(str(fee or 0))
    if occurred_at is None:
        occurred_at = timezone.now()
    transfer = Transfer(
        user=user,
        public_id=public_transaction_id(occurred_at),
        occurred_at=occurred_at,
        amount=amount,
        fee=fee,
        label=label,
        narration=str(narration).strip(),
        details=str(details).strip(),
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
        details=transfer.details,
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
        details=transfer.details,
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
def update_local_transfer(
    transfer, *, source_account, destination_account, amount, fee, label, narration,
    occurred_at, details=""
):
    transfer = Transfer.objects.select_for_update().get(pk=transfer.pk)
    source_account = Account.objects.select_for_update().get(pk=source_account.pk)
    destination_account = Account.objects.select_for_update().get(pk=destination_account.pk)
    entries = list(transfer.transactions.select_for_update())
    withdrawals = [entry for entry in entries if entry.kind == Transaction.WITHDRAWAL]
    deposits = [entry for entry in entries if entry.kind == Transaction.DEPOSIT]
    if len(entries) != 2 or len(withdrawals) != 1 or len(deposits) != 1:
        raise ValidationError("This transfer does not have exactly two matching entries.")

    transfer.source_account = source_account
    transfer.destination_account = destination_account
    transfer.amount = Decimal(str(amount))
    transfer.fee = Decimal(str(fee))
    transfer.label = label
    transfer.narration = str(narration).strip()
    transfer.details = str(details).strip()
    transfer.occurred_at = occurred_at if occurred_at is not None else timezone.now()
    transfer.full_clean()
    for entry, account, entry_fee in (
        (withdrawals[0], source_account, transfer.fee),
        (deposits[0], destination_account, Decimal("0")),
    ):
        entry.transfer = transfer
        entry.account = account
        entry.amount = transfer.amount
        entry.fee = entry_fee
        entry.label = transfer.label
        entry.narration = transfer.narration
        entry.details = transfer.details
        entry.occurred_at = transfer.occurred_at
        entry.full_clean()
    transfer.save()
    for entry in entries:
        entry.save()
    return transfer


@transaction.atomic
def close_account(account):
    account = Account.objects.select_for_update().get(pk=account.pk)
    if account.is_closed:
        raise ValidationError("This account is already closed.")
    if account.protected:
        raise ValidationError("Protected accounts cannot be closed.")
    if not account.active:
        raise ValidationError("Unarchive the account before closing it.")
    balance = account.current_balance
    if balance != 0:
        raise ValidationError(
            f"The account balance must be zero before it can be closed. Current balance: {balance:.2f}."
        )
    account.active = False
    account.closed_at = timezone.now()
    account.annual_reset = False
    account.next_year_end_closing = None
    account.save(
        update_fields=(
            "active",
            "closed_at",
            "annual_reset",
            "next_year_end_closing",
        )
    )
    return account


@transaction.atomic
def fund_project(*, project, amount, narration, fee=0):
    project = Project.objects.select_for_update().get(pk=project.pk)
    amount = Decimal(str(amount))
    fee = Decimal(str(fee or 0))
    if not project.active:
        raise ValidationError("Archived projects cannot receive funding.")
    if amount <= 0 or fee != 0:
        raise ValidationError("Funding amount must be positive and project funding has no fee.")
    occurred_at = timezone.now()
    funding = ProjectFunding(
        project=project,
        amount=amount,
        narration=str(narration).strip(),
        occurred_at=occurred_at,
    )
    funding.full_clean()
    funding.save()
    return funding


@transaction.atomic
def add_project_attachment(
    *, project, user, uploaded_file, funding=None, entry=None
):
    project = Project.objects.select_for_update().get(pk=project.pk)
    if project.user_id != user.pk:
        raise ValidationError("Only the project owner can upload attachments.")
    if bool(funding) == bool(entry):
        raise ValidationError("Choose exactly one project transaction.")
    target = funding or entry
    if target.project_id != project.pk:
        raise ValidationError("The transaction belongs to another project.")
    original_name = safe_attachment_name(uploaded_file.name)
    data = uploaded_file.read()
    if not data:
        raise ValidationError("The attachment is empty.")
    max_bytes = getattr(settings, "CHAT_ATTACHMENT_MAX_BYTES", 10 * 1024 * 1024)
    if len(data) > max_bytes:
        raise ValidationError("The project attachment exceeds the maximum file size.")
    return ProjectTransactionAttachment.objects.create(
        project=project,
        funding=funding,
        entry=entry,
        uploaded_by=user,
        original_name=original_name,
        mime_type=attachment_content_type(original_name),
        file_size=len(data),
        file_data=compress_attachment_data(data),
    )


@transaction.atomic
def add_project_member(*, project, contact, owner):
    if project.user_id != owner.pk:
        raise ValidationError("Only the project owner can add members.")
    contact = Contact.objects.select_for_update().get(pk=contact.pk)
    if contact.status != Contact.ACCEPTED or owner.pk not in (
        contact.user_a_id,
        contact.user_b_id,
    ):
        raise ValidationError("Choose an accepted contact.")
    member_user = contact.other_user(owner)
    membership = ProjectMembership.objects.filter(
        project=project,
        user=member_user,
    ).first()
    if membership is None:
        membership = ProjectMembership.objects.create(
            project=project,
            user=member_user,
            granted_by=owner,
        )
    elif membership.revoked_at:
        membership.revoked_at = None
        membership.granted_by = owner
        membership.save(update_fields=("revoked_at", "granted_by"))
    ProjectConversation.objects.get_or_create(project=project)
    return membership


@transaction.atomic
def revoke_project_member(*, project, membership, owner):
    if project.user_id != owner.pk:
        raise ValidationError("Only the project owner can revoke members.")
    membership = ProjectMembership.objects.select_for_update().get(
        pk=membership.pk,
        project=project,
    )
    if membership.revoked_at is None:
        membership.revoked_at = timezone.now()
        membership.save(update_fields=("revoked_at",))
    return membership


@transaction.atomic
def send_project_message(*, conversation, sender, body, client_id):
    conversation = ProjectConversation.objects.select_for_update().select_related(
        "project"
    ).get(pk=conversation.pk)
    if not can_access_project(conversation.project, sender):
        raise ValidationError("This project chat is not available.")
    client_id = str(client_id).strip()
    existing = ProjectMessage.objects.filter(
        sender=sender,
        client_id=client_id,
    ).first()
    if existing:
        if existing.conversation_id != conversation.pk:
            raise ValidationError("This message ID has already been used.")
        return existing, False
    message = ProjectMessage.objects.create(
        conversation=conversation,
        sender=sender,
        body=body,
        client_id=client_id,
    )
    conversation.last_message_at = message.created_at
    conversation.save(update_fields=("last_message_at",))
    return message, True


@transaction.atomic
def create_project_request(
    *, conversation, sender, request_type, client_id, target=None,
    amount=None, narration="", source_account=None, destination_account=None,
    uploaded_file=None
):
    conversation = ProjectConversation.objects.select_for_update().select_related(
        "project"
    ).get(pk=conversation.pk)
    if not can_access_project(conversation.project, sender):
        raise ValidationError("This project chat is not available.")
    if sender.pk == conversation.project.user_id:
        raise ValidationError("Use the project forms for owner-created records.")
    if not ProjectMembership.objects.filter(
        project=conversation.project,
        user=sender,
        role=ProjectMembership.CONTRIBUTOR,
        revoked_at__isnull=True,
    ).exists():
        raise ValidationError("Contributor access is required.")
    label = dict(ProjectRequest.TYPES)[request_type]
    message, created = send_project_message(
        conversation=conversation,
        sender=sender,
        body=f"{label}: {narration or getattr(target, 'narration', '')}".strip(),
        client_id=client_id,
    )
    if not created:
        return message.project_request
    chat_attachment = None
    if uploaded_file:
        name = safe_attachment_name(uploaded_file.name)
        data = uploaded_file.read()
        if not data:
            raise ValidationError("The attachment is empty.")
        chat_attachment = ProjectChatAttachment.objects.create(
            conversation=conversation,
            uploaded_by=sender,
            original_name=name,
            mime_type=attachment_content_type(name),
            file_size=len(data),
            file_data=compress_attachment_data(data),
        )
    return ProjectRequest.objects.create(
        message=message,
        request_type=request_type,
        funding=target if isinstance(target, ProjectFunding) else None,
        entry=target if isinstance(target, ProjectEntry) else None,
        attachment=chat_attachment,
        payload={
            "amount": str(amount) if amount is not None else "",
            "narration": str(narration or "").strip(),
            "source_account_id": source_account.pk if source_account else None,
            "destination_account_id": (
                destination_account.pk if destination_account else None
            ),
        },
    )


@transaction.atomic
def review_project_request(*, project_request, owner, accept, reason=""):
    project_request = (
        ProjectRequest.objects.select_for_update()
        .select_related(
            "message__conversation__project",
            "attachment",
            "funding",
            "entry",
        )
        .get(pk=project_request.pk)
    )
    project = project_request.message.conversation.project
    if project.user_id != owner.pk:
        raise ValidationError("Only the project owner can review requests.")
    if project_request.status != ProjectRequest.PENDING:
        raise ValidationError("This request has already been reviewed.")
    if not accept:
        project_request.status = ProjectRequest.REJECTED
    elif project_request.request_type == ProjectRequest.ATTACHMENT:
        target = project_request.funding or project_request.entry
        uploaded_file = SimpleUploadedFile(
            project_request.attachment.original_name,
            decompress_attachment_data(project_request.attachment.file_data),
            content_type=project_request.attachment.mime_type,
        )
        add_project_attachment(
            project=project,
            user=owner,
            uploaded_file=uploaded_file,
            funding=project_request.funding,
            entry=project_request.entry,
        )
        project_request.status = ProjectRequest.ACCEPTED
    elif project_request.request_type == ProjectRequest.SUBTRANSACTION:
        target = project_request.funding or project_request.entry
        amount = Decimal(project_request.payload["amount"])
        existing = (
            target.breakdowns.aggregate(total=Sum("amount"))["total"]
            or Decimal("0")
        )
        if existing + amount > target.amount:
            raise ValidationError("The subtransaction exceeds the transaction amount.")
        ProjectTransactionBreakdown.objects.create(
            funding=project_request.funding,
            entry=project_request.entry,
            amount=amount,
            description=project_request.payload["narration"],
        )
        project_request.status = ProjectRequest.ACCEPTED
    else:
        payload = project_request.payload
        source_account = (
            ProjectAccount.objects.get(pk=payload["source_account_id"])
            if payload.get("source_account_id")
            else None
        )
        destination_account = (
            ProjectAccount.objects.get(pk=payload["destination_account_id"])
            if payload.get("destination_account_id")
            else None
        )
        create_project_entry(
            project=project,
            source_account=source_account,
            destination_account=destination_account,
            amount=payload["amount"],
            narration=payload["narration"],
        )
        project_request.status = ProjectRequest.ACCEPTED
    project_request.reviewed_by = owner
    project_request.reviewed_at = timezone.now()
    project_request.review_reason = str(reason or "").strip()[:500]
    project_request.save(
        update_fields=(
            "status",
            "reviewed_by",
            "reviewed_at",
            "review_reason",
        )
    )
    return project_request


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
def reverse_project_entry(*, project, entry):
    project = Project.objects.select_for_update().get(pk=project.pk)
    entry = ProjectEntry.objects.select_for_update().select_related(
        "source_account", "destination_account"
    ).get(pk=entry.pk)
    if entry.project_id != project.id:
        raise ValidationError("The project entry belongs to a different project.")
    if not project.active:
        raise ValidationError("Archived projects cannot reverse internal entries.")
    if ProjectEntry.objects.filter(reverses=entry).exists():
        raise ValidationError("This project entry has already been reversed.")
    reversal = create_project_entry(
        project=project,
        source_account=entry.destination_account,
        destination_account=entry.source_account,
        amount=entry.amount,
        narration=f"Reversal of entry #{entry.id}: {entry.narration}"[:500],
    )
    reversal.reverses = entry
    reversal.save(update_fields=("reverses",))
    return reversal


@transaction.atomic
def delete_project_entry(*, project, entry):
    project = Project.objects.select_for_update().get(pk=project.pk)
    entry = ProjectEntry.objects.select_for_update().get(pk=entry.pk)
    if entry.project_id != project.id:
        raise ValidationError("The project entry belongs to a different project.")
    if not project.active:
        raise ValidationError("Archived projects cannot delete internal entries.")
    entry.delete()
    if project.available_balance < 0:
        raise ValidationError("This entry cannot be deleted because it would overdraw the project pool.")
    negative_account = next(
        (
            account
            for account in ProjectAccount.objects.filter(project=project)
            if account.balance < 0
        ),
        None,
    )
    if negative_account:
        raise ValidationError(
            f"This entry cannot be deleted because {negative_account.name} would become negative."
        )


@transaction.atomic
def record_investment_balance_adjustment(*, account, amount, narration):
    account = InvestmentBalanceAccount.objects.select_for_update().get(pk=account.pk)
    if not account.active or not account.investment.active:
        raise ValidationError("Archived investment accounts cannot receive adjustments.")
    adjustment = InvestmentBalanceAdjustment(
        account=account,
        amount=Decimal(str(amount)),
        narration=str(narration).strip(),
        occurred_at=timezone.now(),
    )
    adjustment.full_clean()
    adjustment.save()
    return adjustment


@transaction.atomic
def record_investment_payout(*, account, kind, amount, narration=""):
    account = InvestmentBalanceAccount.objects.select_for_update().get(pk=account.pk)
    if not account.active or not account.investment.active:
        raise ValidationError("Archived investment accounts cannot receive payouts.")
    amount = Decimal(str(amount))
    if amount > account.current_balance:
        raise ValidationError("The payout cannot exceed the account's current balance.")
    payout = InvestmentPayout(
        account=account,
        kind=kind,
        amount=amount,
        narration=str(narration).strip(),
        occurred_at=timezone.now(),
    )
    payout.full_clean()
    payout.save()
    return payout


@transaction.atomic
def update_investment_balance_adjustment(*, adjustment, amount, narration):
    adjustment = InvestmentBalanceAdjustment.objects.select_for_update().get(pk=adjustment.pk)
    account = InvestmentBalanceAccount.objects.select_for_update().get(pk=adjustment.account_id)
    amount = Decimal(str(amount))
    if account.current_balance - adjustment.amount + amount < 0:
        raise ValidationError("This adjustment would make the balance lower than recorded payouts.")
    adjustment.amount = amount
    adjustment.narration = str(narration).strip()
    adjustment.full_clean()
    adjustment.save(update_fields=("amount", "narration"))
    return adjustment


@transaction.atomic
def delete_investment_balance_adjustment(*, adjustment):
    adjustment = InvestmentBalanceAdjustment.objects.select_for_update().get(pk=adjustment.pk)
    account = InvestmentBalanceAccount.objects.select_for_update().get(pk=adjustment.account_id)
    if account.current_balance - adjustment.amount < 0:
        raise ValidationError("This adjustment cannot be deleted because payouts already use its balance.")
    adjustment.delete()


@transaction.atomic
def update_investment_payout(*, payout, kind, amount, narration=""):
    payout = InvestmentPayout.objects.select_for_update().get(pk=payout.pk)
    account = InvestmentBalanceAccount.objects.select_for_update().get(pk=payout.account_id)
    amount = Decimal(str(amount))
    available_balance = account.current_balance + payout.amount
    if amount > available_balance:
        raise ValidationError("The payout cannot exceed the account's current balance.")
    payout.kind = kind
    payout.amount = amount
    payout.narration = str(narration).strip()
    payout.full_clean()
    payout.save(update_fields=("kind", "amount", "narration"))
    return payout


@transaction.atomic
def capture_financial_snapshot(
    *, user, name, notes="", ledger_accounts=(), investment_accounts=(), projects=()
):
    ledger_ids = list(ledger_accounts.values_list("id", flat=True)) if hasattr(ledger_accounts, "values_list") else [account.id for account in ledger_accounts]
    investment_ids = list(investment_accounts.values_list("id", flat=True)) if hasattr(investment_accounts, "values_list") else [account.id for account in investment_accounts]
    project_ids = list(projects.values_list("id", flat=True)) if hasattr(projects, "values_list") else [project.id for project in projects]
    if not ledger_ids and not investment_ids and not project_ids:
        raise ValidationError("Select at least one account or project to snapshot.")

    ledger_accounts = list(
        Account.objects.select_for_update()
        .filter(user=user, active=True, id__in=ledger_ids)
        .select_related("owner", "group")
    )
    investment_accounts = list(
        InvestmentBalanceAccount.objects.select_for_update()
        .filter(
            investment__user=user,
            active=True,
            investment__active=True,
            id__in=investment_ids,
        )
        .select_related("investment")
        .prefetch_related("adjustments", "payouts")
    )
    projects = list(
        Project.objects.select_for_update().filter(user=user, active=True, id__in=project_ids)
    )
    if {account.id for account in ledger_accounts} != set(ledger_ids):
        raise ValidationError("One or more selected ledger accounts are unavailable.")
    if {account.id for account in investment_accounts} != set(investment_ids):
        raise ValidationError("One or more selected investment accounts are unavailable.")
    if {project.id for project in projects} != set(project_ids):
        raise ValidationError("One or more selected projects are unavailable.")

    previous_snapshot = FinancialSnapshot.objects.filter(user=user).order_by(
        "-captured_at", "-id"
    ).first()
    previous_entries = {}
    if previous_snapshot:
        previous_entries = {
            (entry.category, entry.source_id): entry.current_value
            for entry in previous_snapshot.entries.all()
        }

    entries = []
    ledger_net_value = Decimal("0")
    investment_value = Decimal("0")
    project_value = Decimal("0")

    def add_entry(**values):
        previous_value = previous_entries.get((values["category"], values["source_id"]))
        values["previous_value"] = previous_value
        values["difference"] = (
            values["current_value"] - previous_value if previous_value is not None else None
        )
        entries.append(values)

    for account in ledger_accounts:
        current_value = account.current_balance
        contribution = Decimal("0") if account.account_type == Account.PROXY else current_value
        ledger_net_value += contribution
        add_entry(
            category=FinancialSnapshotEntry.LEDGER,
            source_id=account.id,
            parent_name=account.owner.name if account.owner_id else "",
            name=account.name,
            reference=account.account_code,
            account_type=account.account_type,
            status="Active" if account.active else "Archived",
            current_value=current_value,
            net_contribution=contribution,
        )

    for account in investment_accounts:
        current_value = account.current_balance
        investment_value += current_value
        add_entry(
            category=FinancialSnapshotEntry.INVESTMENT,
            source_id=account.id,
            parent_name=account.investment.name,
            name=account.name,
            reference=account.reference,
            account_type=account.investment.get_platform_type_display(),
            status="Active" if account.active and account.investment.active else "Archived",
            current_value=current_value,
            net_contribution=current_value,
            total_payouts=account.total_payouts,
            simple_return=account.total_return,
        )

    for project in projects:
        current_value = project.funded_amount
        project_value += current_value
        add_entry(
            category=FinancialSnapshotEntry.PROJECT,
            source_id=project.id,
            name=project.name,
            reference=project.code,
            account_type="Project",
            status="Active" if project.active else "Archived",
            current_value=current_value,
            net_contribution=current_value,
        )

    snapshot = FinancialSnapshot.objects.create(
        user=user,
        name=str(name).strip(),
        notes=str(notes or "").strip(),
        previous_snapshot=previous_snapshot,
        ledger_net_value=ledger_net_value,
        investment_value=investment_value,
        project_value=project_value,
        net_position=ledger_net_value + investment_value + project_value,
    )
    FinancialSnapshotEntry.objects.bulk_create(
        [FinancialSnapshotEntry(snapshot=snapshot, **entry) for entry in entries]
    )
    return snapshot


def filtered_transactions(user, filters):
    queryset = Transaction.objects.filter(user=user).select_related(
        "account",
        "account__owner",
        "account__group",
        "transfer",
        "project_funding",
        "transfer__source_account__user",
        "transfer__destination_account__user",
    )
    account_id = filters.get("account")
    kind = filters.get("kind")
    label = filters.get("label")
    start = filters.get("start")
    end = filters.get("end")
    search = str(filters.get("search") or "").strip()
    if account_id:
        queryset = queryset.filter(account_id=account_id)
    if kind:
        queryset = queryset.filter(kind=kind)
    if label:
        queryset = queryset.filter(label=label)
    if start:
        start_at = timezone.make_aware(
            datetime.combine(start, time.min), timezone.get_current_timezone()
        )
        queryset = queryset.filter(occurred_at__gte=start_at)
    if end:
        end_exclusive = timezone.make_aware(
            datetime.combine(end + timedelta(days=1), time.min),
            timezone.get_current_timezone(),
        )
        queryset = queryset.filter(occurred_at__lt=end_exclusive)
    if search:
        queryset = queryset.filter(
            Q(public_id__icontains=search)
            | Q(narration__icontains=search)
            | Q(details__icontains=search)
            | Q(account__name__icontains=search)
            | Q(account__account_code__icontains=search)
            | Q(account__owner__name__icontains=search)
            | Q(account__group__name__icontains=search)
            | Q(transfer__source_account__account_code__icontains=search)
            | Q(transfer__source_account__name__icontains=search)
            | Q(transfer__destination_account__account_code__icontains=search)
            | Q(transfer__destination_account__name__icontains=search)
        )
    matching_withdrawal = queryset.filter(
        transfer_id=OuterRef("transfer_id"), kind=Transaction.WITHDRAWAL
    ).order_by()
    return queryset.annotate(
        matching_transfer_withdrawal=Exists(matching_withdrawal)
    ).exclude(
        transfer__isnull=False,
        kind=Transaction.DEPOSIT,
        matching_transfer_withdrawal=True,
    )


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
    financial_accounts = accounts.exclude(account_type=Account.PROXY)
    asset_balance = sum(
        (account.current_balance for account in financial_accounts.exclude(account_type=Account.LIABILITY)),
        Decimal("0"),
    )
    liability_balance = sum(
        (account.current_balance for account in financial_accounts.filter(account_type=Account.LIABILITY)),
        Decimal("0"),
    )
    return {
        "deposits": totals["deposits"],
        "withdrawals": totals["withdrawals"],
        "balance": opening["deposits"] - opening["withdrawals"] + net_deposits - net_withdrawals,
        "transaction_count": Transaction.objects.filter(user=user).count(),
        "ledger_net": asset_balance + liability_balance,
        "net_liabilities": liability_balance,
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


def compress_attachment_data(data):
    return ATTACHMENT_COMPRESSION_PREFIX + zlib.compress(bytes(data), level=9)


def decompress_attachment_data(data):
    stored = bytes(data)
    if not stored.startswith(ATTACHMENT_COMPRESSION_PREFIX):
        return stored
    try:
        return zlib.decompress(stored[len(ATTACHMENT_COMPRESSION_PREFIX):])
    except zlib.error as error:
        raise ValidationError("The stored attachment is corrupted.") from error


def safe_response_content_type(value):
    value = "".join(character for character in str(value or "") if character.isprintable()).strip()
    if re.fullmatch(
        r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+(?:\s*;[^;\r\n]+)*",
        value,
    ):
        return value
    return "application/octet-stream"


def attachment_content_type(filename):
    return ATTACHMENT_MIME_TYPES.get(
        Path(str(filename)).suffix.lower(),
        "application/octet-stream",
    )


def attachment_disposition_is_inline(mime_type):
    content_type = safe_response_content_type(mime_type).split(";", 1)[0].lower()
    return content_type in {
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
        "image/bmp",
        "image/tiff",
        "application/pdf",
        "text/plain",
        "text/csv",
    }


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
    mime_type = attachment_content_type(original_name)
    attachment = TransactionAttachment.objects.create(
        user=user,
        transaction_key=transaction_key,
        original_name=original_name,
        stored_name=f"{secrets.token_hex(16)}{Path(original_name).suffix.lower()}",
        mime_type=mime_type or "application/octet-stream",
        file_size=len(data),
        file_data=compress_attachment_data(data),
    )
    entries = Transaction.objects.filter(
        user=user,
        validated_at__isnull=False,
    ).filter(
        Q(public_id=transaction_key) | Q(transfer__public_id=transaction_key)
    )
    entries.update(validated_at=None)
    return attachment
