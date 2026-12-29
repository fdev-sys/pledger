from datetime import date
from decimal import Decimal
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.db.models import Sum
from django.db.models.functions import Lower


class AccountOwner(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    name = models.CharField(max_length=120)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "name"], name="unique_owner_name_per_user"
            )
        ]
        ordering = ("name",)

    def __str__(self):
        return self.name


class AccountGroup(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    owner = models.ForeignKey(AccountOwner, on_delete=models.PROTECT)
    name = models.CharField(max_length=120)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "owner", "name"],
                name="unique_group_name_per_owner_user",
            )
        ]
        ordering = ("owner__name", "name")

    def clean(self):
        super().clean()
        if self.owner_id and self.owner.user_id != self.user_id:
            from django.core.exceptions import ValidationError

            raise ValidationError("The group owner must belong to the same user.")

    def __str__(self):
        return self.name


class Account(models.Model):
    ENTITY = "Entity"
    LIABILITY = "Liability"
    PROXY = "Proxy"
    ACCOUNT_TYPES = (
        (ENTITY, "Entity"),
        (LIABILITY, "Liability"),
        (PROXY, "Proxy"),
    )

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    account_code = models.CharField(max_length=40)
    name = models.CharField(max_length=160)
    account_type = models.CharField(max_length=20, choices=ACCOUNT_TYPES, default=ENTITY)
    opening_deposit = models.DecimalField(
        max_digits=18, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    opening_withdrawal = models.DecimalField(
        max_digits=18, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    owner = models.ForeignKey(AccountOwner, null=True, blank=True, on_delete=models.PROTECT)
    group = models.ForeignKey(AccountGroup, null=True, blank=True, on_delete=models.PROTECT)
    active = models.BooleanField(default=True)
    closed_at = models.DateTimeField(null=True, blank=True, editable=False)
    protected = models.BooleanField(default=False)
    annual_reset = models.BooleanField(
        default=False, verbose_name="Reset balance at financial year-end"
    )
    next_year_end_closing = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower("account_code"), "user", name="unique_account_code_per_user"
            )
        ]
        ordering = ("account_code",)

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError

        if self.owner_id and self.owner.user_id != self.user_id:
            raise ValidationError("The account owner must belong to the same user.")
        if self.group_id:
            if self.group.user_id != self.user_id:
                raise ValidationError("The account group must belong to the same user.")
            if self.owner_id != self.group.owner_id:
                raise ValidationError("The account group must belong to the selected owner.")
        if self.closed_at and self.active:
            raise ValidationError("Closed accounts cannot be active.")

    def save(self, *args, **kwargs):
        from .year_end import next_year_end, recalculate_closings
        from django.utils import timezone

        with transaction.atomic():
            previous = None
            if self.pk:
                previous = Account.objects.select_for_update().filter(pk=self.pk).first()
                if (
                    previous
                    and previous.closed_at
                    and self.closed_at != previous.closed_at
                ):
                    raise ValidationError("Closed accounts cannot be reopened or altered.")
            was_enabled = previous.annual_reset if previous else False
            if self.annual_reset and not was_enabled:
                preference, _ = UserPreference.objects.get_or_create(user=self.user)
                self.next_year_end_closing = next_year_end(preference, timezone.now())
            elif not self.annual_reset:
                self.next_year_end_closing = None
            if kwargs.get("update_fields") and was_enabled != self.annual_reset:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {"next_year_end_closing"}
            self.account_code = self.account_code.strip().upper()
            self.full_clean()
            super().save(*args, **kwargs)
            if previous and (
                previous.opening_deposit != self.opening_deposit
                or previous.opening_withdrawal != self.opening_withdrawal
            ):
                recalculate_closings(self)

    @property
    def opening_balance(self):
        return self.opening_deposit - self.opening_withdrawal

    @property
    def current_balance(self):
        totals = self.transactions.aggregate(
            deposits=Sum("amount", filter=models.Q(kind=Transaction.DEPOSIT)),
            deposit_fees=Sum("fee", filter=models.Q(kind=Transaction.DEPOSIT)),
            withdrawals=Sum("amount", filter=models.Q(kind=Transaction.WITHDRAWAL)),
            withdrawal_fees=Sum("fee", filter=models.Q(kind=Transaction.WITHDRAWAL)),
        )
        deposits = (totals["deposits"] or Decimal("0")) - (
            totals["deposit_fees"] or Decimal("0")
        )
        withdrawals = (totals["withdrawals"] or Decimal("0")) + (
            totals["withdrawal_fees"] or Decimal("0")
        )
        return self.opening_balance + deposits - withdrawals

    def __str__(self):
        return f"{self.account_code} - {self.name}"

    @property
    def is_closed(self):
        return self.closed_at is not None

    @property
    def lifecycle_status(self):
        if self.is_closed:
            return "Closed"
        return "Active" if self.active else "Archived"

    @property
    def accepts_transactions(self):
        return self.active and not self.is_closed


class AccountViewGrant(models.Model):
    REVOKED_OWNER = "owner"
    REVOKED_SUSPICIOUS = "suspicious"
    REVOKED_ACCOUNT_CLOSED = "account_closed"
    REVOCATION_REASONS = (
        (REVOKED_OWNER, "Owner revoked"),
        (REVOKED_SUSPICIOUS, "Suspicious activity"),
        (REVOKED_ACCOUNT_CLOSED, "Account closed"),
    )

    account = models.ForeignKey(
        Account,
        related_name="view_grants",
        on_delete=models.CASCADE,
    )
    access_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    invite_hash = models.CharField(max_length=64, unique=True)
    access_hash = models.CharField(max_length=64, unique=True, null=True, blank=True)
    access_days = models.PositiveSmallIntegerField()
    invite_expires_at = models.DateTimeField()
    access_expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revocation_reason = models.CharField(
        max_length=20,
        choices=REVOCATION_REASONS,
        blank=True,
    )
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")

    def __str__(self):
        return f"View access for {self.account}"


class AccountShare(models.Model):
    VIEWER = "viewer"
    CONTRIBUTOR = "contributor"
    ROLES = (
        (VIEWER, "Viewer"),
        (CONTRIBUTOR, "Contributor"),
    )

    account = models.ForeignKey(
        Account,
        related_name="collaborator_shares",
        on_delete=models.CASCADE,
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="shared_accounts",
        on_delete=models.CASCADE,
    )
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="account_shares_granted",
        on_delete=models.CASCADE,
    )
    role = models.CharField(max_length=12, choices=ROLES, default=CONTRIBUTOR)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("account__account_code", "user__username")
        constraints = [
            models.UniqueConstraint(
                fields=("account", "user"),
                name="unique_account_share_user",
            )
        ]

    def clean(self):
        super().clean()
        if self.account_id and self.granted_by_id:
            if self.account.user_id != self.granted_by_id:
                raise ValidationError("Only the account owner can grant access.")
        if self.account_id and self.user_id and self.account.user_id == self.user_id:
            raise ValidationError("Account owners do not need a share.")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    @property
    def active(self):
        return self.revoked_at is None

    def __str__(self):
        return f"{self.account} shared with {self.user}"


class Contact(models.Model):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    REMOVED = "removed"
    BLOCKED = "blocked"
    STATUSES = (
        (PENDING, "Pending"),
        (ACCEPTED, "Accepted"),
        (REJECTED, "Rejected"),
        (REMOVED, "Removed"),
        (BLOCKED, "Blocked"),
    )

    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="contact_requests_sent",
        on_delete=models.CASCADE,
    )
    user_a = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="contacts_as_user_a",
        on_delete=models.CASCADE,
    )
    user_b = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="contacts_as_user_b",
        on_delete=models.CASCADE,
    )
    status = models.CharField(max_length=12, choices=STATUSES, default=PENDING)
    blocked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="contacts_blocked",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    requested_at = models.DateTimeField(auto_now_add=True)
    responded_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-updated_at", "-id")
        constraints = [
            models.UniqueConstraint(
                fields=("user_a", "user_b"),
                name="unique_contact_pair",
            ),
            models.CheckConstraint(
                condition=~models.Q(user_a=models.F("user_b")),
                name="prevent_contact_to_self",
            ),
        ]

    @staticmethod
    def user_pair(user, other):
        if user.pk < other.pk:
            return user, other
        return other, user

    def clean(self):
        super().clean()
        if self.user_a_id == self.user_b_id:
            raise ValidationError("A user cannot add themselves as a contact.")
        if self.requester_id not in (self.user_a_id, self.user_b_id):
            raise ValidationError("The requester must be part of the contact.")
        if self.blocked_by_id and self.blocked_by_id not in (
            self.user_a_id,
            self.user_b_id,
        ):
            raise ValidationError("Only a contact participant can block the contact.")
        if self.user_a_id and self.user_b_id and self.user_a_id > self.user_b_id:
            self.user_a_id, self.user_b_id = self.user_b_id, self.user_a_id

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def other_user(self, user):
        return self.user_b if self.user_a_id == user.pk else self.user_a

    def __str__(self):
        return f"{self.user_a} - {self.user_b}: {self.get_status_display()}"


class Conversation(models.Model):
    contact = models.OneToOneField(
        Contact,
        related_name="conversation",
        on_delete=models.CASCADE,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_message_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-last_message_at", "-id")

    def participants(self):
        return (self.contact.user_a, self.contact.user_b)

    def other_user(self, user):
        return self.contact.other_user(user)

    def includes(self, user):
        return user.pk in (self.contact.user_a_id, self.contact.user_b_id)

    def can_message(self):
        return self.contact.status == Contact.ACCEPTED

    def __str__(self):
        return f"Conversation: {self.contact.user_a} and {self.contact.user_b}"


class Message(models.Model):
    conversation = models.ForeignKey(
        Conversation,
        related_name="messages",
        on_delete=models.CASCADE,
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="sent_messages",
        on_delete=models.CASCADE,
    )
    body = models.TextField()
    client_id = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("sender", "client_id"),
                name="unique_message_client_id_per_sender",
            )
        ]

    def clean(self):
        super().clean()
        self.body = str(self.body or "").strip()
        if not self.body:
            raise ValidationError("Message text is required.")
        if self.conversation_id and self.sender_id:
            if not self.conversation.includes(self.sender):
                raise ValidationError("The sender must be a conversation participant.")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.sender}: {self.body[:80]}"


class ChatAttachment(models.Model):
    conversation = models.ForeignKey(
        Conversation,
        related_name="attachments",
        on_delete=models.CASCADE,
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="chat_attachments",
        on_delete=models.CASCADE,
    )
    original_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=120)
    file_size = models.PositiveIntegerField()
    file_data = models.BinaryField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "id")

    def __str__(self):
        return self.original_name


class FinancialRequest(models.Model):
    ATTACHMENT = "attachment"
    SUBTRANSACTION = "subtransaction"
    VALIDATION = "validation"
    REQUEST_TYPES = (
        (ATTACHMENT, "Transaction attachment"),
        (SUBTRANSACTION, "Subtransaction"),
        (VALIDATION, "Transaction validation"),
    )
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    FAILED = "failed"
    STATUSES = (
        (PENDING, "Pending"),
        (ACCEPTED, "Accepted"),
        (REJECTED, "Rejected"),
        (FAILED, "Failed"),
    )

    message = models.OneToOneField(
        Message,
        related_name="financial_request",
        on_delete=models.CASCADE,
    )
    request_type = models.CharField(max_length=20, choices=REQUEST_TYPES)
    account = models.ForeignKey(
        Account,
        related_name="financial_requests",
        on_delete=models.CASCADE,
    )
    transaction = models.ForeignKey(
        "Transaction",
        related_name="collaboration_requests",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    attachment = models.OneToOneField(
        ChatAttachment,
        related_name="financial_request",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=12, choices=STATUSES, default=PENDING)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="financial_requests_reviewed",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_reason = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "id")

    def clean(self):
        super().clean()
        if self.transaction_id and self.account_id:
            if self.transaction.account.user_id != self.account.user_id:
                raise ValidationError("The transaction must belong to the account owner.")
            if self.transaction.account_id != self.account_id:
                raise ValidationError("The transaction must belong to the selected account.")
        if self.request_type == self.ATTACHMENT and not self.attachment_id:
            raise ValidationError("An attachment request requires a file.")
        if self.request_type != self.ATTACHMENT and self.attachment_id:
            raise ValidationError("Only attachment requests can contain chat files.")
        if self.request_type == self.VALIDATION and not self.transaction_id:
            raise ValidationError("A validation request requires a transaction.")
        if self.request_type == self.SUBTRANSACTION and not self.transaction_id:
            raise ValidationError("A subtransaction request requires a transaction.")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.get_request_type_display()}: {self.get_status_display()}"


class Transfer(models.Model):
    LABEL_CHOICES = (
        ("general", "General"),
        ("expense", "Expense"),
        ("credit_give", "Credit given"),
        ("credit_take", "Credit taken"),
    )

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    public_id = models.CharField(max_length=32, unique=True)
    occurred_at = models.DateTimeField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    fee = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    label = models.CharField(max_length=20, choices=LABEL_CHOICES, default="general")
    narration = models.CharField(max_length=500)
    details = models.TextField(blank=True, default="")
    source_account = models.ForeignKey(
        Account, related_name="outgoing_transfers", on_delete=models.PROTECT
    )
    destination_account = models.ForeignKey(
        Account, related_name="incoming_transfers", on_delete=models.PROTECT
    )
    class Meta:
        ordering = ("-occurred_at", "-id")

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError

        if self.source_account_id == self.destination_account_id:
            raise ValidationError("Choose two different accounts.")
        if self.amount <= 0:
            raise ValidationError("Transfer amount must be greater than zero.")
        if self.fee < 0:
            raise ValidationError("Transfer fee cannot be negative.")
        if (
            self.source_account.user_id != self.user_id
            or self.destination_account.user_id != self.user_id
        ):
            raise ValidationError("Both accounts must belong to the same user.")
        if (
            not self.source_account.accepts_transactions
            or not self.destination_account.accepts_transactions
        ):
            raise ValidationError("Archived or closed accounts cannot be used in transfers.")

    def __str__(self):
        return f"{self.public_id}: {self.narration}"


class Transaction(models.Model):
    DEPOSIT = "deposit"
    WITHDRAWAL = "withdrawal"
    KINDS = ((DEPOSIT, "Deposit"), (WITHDRAWAL, "Withdrawal"))

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    public_id = models.CharField(max_length=32, unique=True)
    kind = models.CharField(max_length=12, choices=KINDS)
    occurred_at = models.DateTimeField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    fee = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    narration = models.CharField(max_length=500)
    details = models.TextField(blank=True, default="")
    label = models.CharField(max_length=20, choices=Transfer.LABEL_CHOICES, default="general")
    account = models.ForeignKey(Account, related_name="transactions", on_delete=models.PROTECT)
    transfer = models.ForeignKey(
        Transfer, related_name="transactions", null=True, blank=True, on_delete=models.CASCADE
    )
    closing_boundary = models.DateTimeField(null=True, blank=True, editable=False)
    validated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="validated_transactions",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    validated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-occurred_at", "-id")
        constraints = [
            models.UniqueConstraint(
                fields=("account", "closing_boundary"), name="unique_account_year_end_closing"
            )
        ]

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError

        if self.amount < 0 or (self.amount == 0 and not self.closing_boundary):
            raise ValidationError("Transaction amount must be greater than zero.")
        if self.fee < 0:
            raise ValidationError("Transaction fee cannot be negative.")
        if self.account.user_id != self.user_id:
            raise ValidationError("The account must belong to the same user.")
        if not self.account.accepts_transactions:
            raise ValidationError(
                f"{self.account.lifecycle_status} accounts cannot receive transactions."
            )
        if self.transfer_id and self.account_id not in (
            self.transfer.source_account_id,
            self.transfer.destination_account_id,
        ):
            raise ValidationError("The transaction account must belong to the transfer.")
        if self.pk:
            breakdown_total = self.breakdowns.aggregate(total=Sum("amount"))["total"] or Decimal("0")
            if breakdown_total and breakdown_total > self.amount:
                raise ValidationError("The transaction amount cannot be less than its subtransaction total.")
            if breakdown_total and self.closing_boundary:
                raise ValidationError("Subtransactions are not allowed on year-end closings.")

    def save(self, *args, **kwargs):
        from .year_end import recalculate_closings

        with transaction.atomic():
            account_ids = {self.account_id}
            previous = None
            if self.pk:
                previous = Transaction.objects.select_for_update().filter(
                    pk=self.pk
                ).first()
                previous_account_id = (
                    previous.account_id if previous is not None else None
                )
                if previous_account_id:
                    account_ids.add(previous_account_id)
                update_fields = kwargs.get("update_fields")
                updating_validation = (
                    update_fields is not None
                    and {"validated_by", "validated_at"} & set(update_fields)
                )
                tracked_fields = (
                    "kind",
                    "occurred_at",
                    "amount",
                    "fee",
                    "narration",
                    "details",
                    "label",
                    "account_id",
                    "transfer_id",
                )
                if (
                    previous is not None
                    and previous.validated_at is not None
                    and not updating_validation
                    and any(
                        getattr(previous, field) != getattr(self, field)
                        for field in tracked_fields
                    )
                ):
                    self.validated_at = None
                    if update_fields is not None:
                        kwargs["update_fields"] = set(update_fields) | {
                            "validated_at"
                        }
            accounts = list(Account.objects.select_for_update().filter(
                pk__in=account_ids
            ).order_by("pk"))
            super().save(*args, **kwargs)
            if not self.closing_boundary:
                for account in accounts:
                    recalculate_closings(account)

    @property
    def signed_amount(self):
        return self.amount if self.kind == self.DEPOSIT else -self.amount

    @property
    def balance_effect(self):
        if self.kind == self.DEPOSIT:
            return self.amount - self.fee
        return -(self.amount + self.fee)

    @property
    def display_kind(self):
        if self.account.account_type == Account.LIABILITY:
            return "Decrease" if self.kind == self.DEPOSIT else "Increase"
        return self.get_kind_display()

    @property
    def validation_status(self):
        if self.validated_at and self.validated_by_id:
            return f"Validated by {self.validated_by.username}"
        if self.validated_by_id:
            return f"Revalidation needed by {self.validated_by.username}"
        return "Not validated"

    def __str__(self):
        return f"{self.public_id}: {self.narration}"


class TransactionBreakdown(models.Model):
    transaction = models.ForeignKey(
        Transaction, related_name="breakdowns", on_delete=models.CASCADE
    )
    description = models.CharField(max_length=500)
    amount = models.DecimalField(
        max_digits=18,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "id")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name="transaction_breakdown_amount_positive",
            )
        ]

    def clean(self):
        super().clean()
        if self.description is not None:
            self.description = self.description.strip()
        if not self.description:
            raise ValidationError("Subtransaction description is required.")
        if self.amount is not None and self.amount <= 0:
            raise ValidationError("Subtransaction amount must be greater than zero.")
        if self.amount is None:
            return
        if not self.transaction_id:
            return
        if not self.transaction.account.accepts_transactions:
            raise ValidationError(
                f"{self.transaction.account.lifecycle_status} accounts cannot be changed."
            )
        if self.transaction.closing_boundary:
            raise ValidationError("Subtransactions are not allowed on year-end closings.")
        if (
            self.transaction.transfer_id
            and self.transaction.kind != Transaction.WITHDRAWAL
        ):
            raise ValidationError(
                "Transfer subtransactions must belong to the source-side withdrawal."
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        with transaction.atomic():
            self.transaction = Transaction.objects.select_for_update().get(
                pk=self.transaction_id
            )
            if self.transaction.validated_at is not None:
                self.transaction.validated_at = None
                self.transaction.save(update_fields=("validated_at",))
            super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        with transaction.atomic():
            transaction_record = Transaction.objects.select_for_update().get(
                pk=self.transaction_id
            )
            if transaction_record.validated_at is not None:
                transaction_record.validated_at = None
                transaction_record.save(update_fields=("validated_at",))
            return super().delete(*args, **kwargs)

    def __str__(self):
        return f"{self.description}: {self.amount}"


class TransactionAttachment(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    transaction_key = models.CharField(max_length=32, db_index=True)
    original_name = models.CharField(max_length=255)
    stored_name = models.CharField(max_length=255, unique=True)
    mime_type = models.CharField(max_length=120)
    file_size = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    file_data = models.BinaryField()

    class Meta:
        ordering = ("created_at", "id")

    def __str__(self):
        return self.original_name


class Project(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    code = models.CharField(max_length=40)
    name = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("code",)
        constraints = [
            models.UniqueConstraint(
                Lower("code"), "user", name="unique_project_code_per_user"
            )
        ]

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)

    @property
    def funded_amount(self):
        return self.fundings.aggregate(total=Sum("amount"))["total"] or Decimal("0")

    @property
    def available_balance(self):
        outgoing = self.entries.filter(source_account__isnull=True).aggregate(
            total=Sum("amount")
        )["total"] or Decimal("0")
        incoming = self.entries.filter(destination_account__isnull=True).aggregate(
            total=Sum("amount")
        )["total"] or Decimal("0")
        return self.funded_amount - outgoing + incoming

    @property
    def allocated_amount(self):
        return self.funded_amount - self.available_balance

    def __str__(self):
        return f"{self.code} - {self.name}"


class ProjectAccount(models.Model):
    VENDOR = "vendor"
    CONTRACTOR = "contractor"
    MATERIAL = "material"
    EXPENSE = "expense"
    OTHER = "other"
    CATEGORIES = (
        (VENDOR, "Vendor"),
        (CONTRACTOR, "Contractor"),
        (MATERIAL, "Material"),
        (EXPENSE, "Expense"),
        (OTHER, "Other"),
    )

    project = models.ForeignKey(Project, related_name="accounts", on_delete=models.CASCADE)
    name = models.CharField(max_length=160)
    category = models.CharField(max_length=20, choices=CATEGORIES, default=VENDOR)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("category", "name")
        constraints = [
            models.UniqueConstraint(
                Lower("name"), "project", name="unique_project_account_name"
            )
        ]

    @property
    def balance(self):
        incoming = self.incoming_entries.aggregate(total=Sum("amount"))["total"] or Decimal("0")
        outgoing = self.outgoing_entries.aggregate(total=Sum("amount"))["total"] or Decimal("0")
        return incoming - outgoing

    def __str__(self):
        return self.name


class ProjectFunding(models.Model):
    project = models.ForeignKey(Project, related_name="fundings", on_delete=models.PROTECT)
    source_account = models.ForeignKey(
        Account, null=True, blank=True, on_delete=models.PROTECT
    )
    source_transaction = models.OneToOneField(
        Transaction,
        related_name="project_funding",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    fee = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    narration = models.CharField(max_length=500)
    occurred_at = models.DateTimeField()

    class Meta:
        ordering = ("-occurred_at", "-id")

    def clean(self):
        super().clean()
        if self.amount <= 0 or self.fee < 0:
            from django.core.exceptions import ValidationError
            raise ValidationError("Funding amount must be positive and fee cannot be negative.")
        if self.source_account_id and self.source_account.user_id != self.project.user_id:
            from django.core.exceptions import ValidationError
            raise ValidationError("The legacy funding source must belong to the project owner.")
        if self.source_transaction_id and self.source_transaction.user_id != self.project.user_id:
            from django.core.exceptions import ValidationError
            raise ValidationError("The legacy funding transaction must belong to the project owner.")


class ProjectEntry(models.Model):
    project = models.ForeignKey(Project, related_name="entries", on_delete=models.CASCADE)
    source_account = models.ForeignKey(
        ProjectAccount,
        related_name="outgoing_entries",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    destination_account = models.ForeignKey(
        ProjectAccount,
        related_name="incoming_entries",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    narration = models.CharField(max_length=500)
    occurred_at = models.DateTimeField()
    reverses = models.ForeignKey(
        "self",
        related_name="reversal_entries",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        ordering = ("-occurred_at", "-id")
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(source_account=models.F("destination_account")),
                name="prevent_same_project_account_entry",
            )
        ]

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError
        if self.amount <= 0:
            raise ValidationError("Project entry amount must be positive.")
        if self.source_account_id is None and self.destination_account_id is None:
            raise ValidationError("A project entry must move funds between two locations.")
        if self.source_account_id and self.source_account.project_id != self.project_id:
            raise ValidationError("Source account must belong to this project.")
        if self.destination_account_id and self.destination_account.project_id != self.project_id:
            raise ValidationError("Destination account must belong to this project.")


class ProjectTransactionAttachment(models.Model):
    project = models.ForeignKey(
        Project,
        related_name="attachments",
        on_delete=models.CASCADE,
    )
    funding = models.ForeignKey(
        ProjectFunding,
        related_name="attachments",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    entry = models.ForeignKey(
        ProjectEntry,
        related_name="attachments",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    original_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=120)
    file_size = models.PositiveIntegerField()
    file_data = models.BinaryField()
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="project_transaction_attachments",
        on_delete=models.CASCADE,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "id")

    def clean(self):
        super().clean()
        if bool(self.funding_id) == bool(self.entry_id):
            raise ValidationError("Choose exactly one project funding or entry.")
        target = self.funding or self.entry
        if target and target.project_id != self.project_id:
            raise ValidationError("The attachment target must belong to this project.")
        if self.uploaded_by_id and self.project_id:
            if self.project.user_id != self.uploaded_by_id:
                raise ValidationError("Only the project owner can upload directly.")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return self.original_name


class ProjectTransactionBreakdown(models.Model):
    funding = models.ForeignKey(
        ProjectFunding,
        related_name="breakdowns",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    entry = models.ForeignKey(
        ProjectEntry,
        related_name="breakdowns",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    description = models.CharField(max_length=500)
    amount = models.DecimalField(
        max_digits=18,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "id")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name="project_transaction_breakdown_positive",
            )
        ]

    def clean(self):
        super().clean()
        self.description = str(self.description or "").strip()
        if not self.description:
            raise ValidationError("Subtransaction narration is required.")
        if bool(self.funding_id) == bool(self.entry_id):
            raise ValidationError("Choose exactly one project funding or entry.")
        if self.amount is not None and self.amount <= 0:
            raise ValidationError("Subtransaction amount must be greater than zero.")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.description}: {self.amount}"


class ProjectMembership(models.Model):
    VIEWER = "viewer"
    CONTRIBUTOR = "contributor"
    ROLES = ((VIEWER, "Viewer"), (CONTRIBUTOR, "Contributor"))

    project = models.ForeignKey(
        Project,
        related_name="memberships",
        on_delete=models.CASCADE,
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="project_memberships",
        on_delete=models.CASCADE,
    )
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="project_memberships_granted",
        on_delete=models.CASCADE,
    )
    role = models.CharField(max_length=12, choices=ROLES, default=CONTRIBUTOR)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("project", "user"),
                name="unique_project_member",
            )
        ]
        ordering = ("user__username",)

    def clean(self):
        super().clean()
        if self.project_id and self.granted_by_id:
            if self.project.user_id != self.granted_by_id:
                raise ValidationError("Only the project owner can add members.")
        if self.project_id and self.user_id and self.project.user_id == self.user_id:
            raise ValidationError("The project owner does not need membership.")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class ProjectConversation(models.Model):
    project = models.OneToOneField(
        Project,
        related_name="conversation",
        on_delete=models.CASCADE,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_message_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Chat: {self.project}"


class ProjectMessage(models.Model):
    conversation = models.ForeignKey(
        ProjectConversation,
        related_name="messages",
        on_delete=models.CASCADE,
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="project_messages",
        on_delete=models.CASCADE,
    )
    body = models.TextField()
    client_id = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("sender", "client_id"),
                name="unique_project_message_client_id",
            )
        ]

    def clean(self):
        super().clean()
        self.body = str(self.body or "").strip()
        if not self.body:
            raise ValidationError("Message text is required.")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class ProjectChatAttachment(models.Model):
    conversation = models.ForeignKey(
        ProjectConversation,
        related_name="chat_attachments",
        on_delete=models.CASCADE,
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="project_chat_attachments",
        on_delete=models.CASCADE,
    )
    original_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=120)
    file_size = models.PositiveIntegerField()
    file_data = models.BinaryField()
    created_at = models.DateTimeField(auto_now_add=True)


class ProjectRequest(models.Model):
    ATTACHMENT = "attachment"
    SUBTRANSACTION = "subtransaction"
    ENTRY = "entry"
    TYPES = (
        (ATTACHMENT, "Project attachment"),
        (SUBTRANSACTION, "Project subtransaction"),
        (ENTRY, "Internal project transaction"),
    )
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    STATUSES = (
        (PENDING, "Pending"),
        (ACCEPTED, "Accepted"),
        (REJECTED, "Rejected"),
    )

    message = models.OneToOneField(
        ProjectMessage,
        related_name="project_request",
        on_delete=models.CASCADE,
    )
    request_type = models.CharField(max_length=20, choices=TYPES)
    funding = models.ForeignKey(
        ProjectFunding,
        related_name="collaboration_requests",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    entry = models.ForeignKey(
        ProjectEntry,
        related_name="collaboration_requests",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    attachment = models.OneToOneField(
        ProjectChatAttachment,
        related_name="project_request",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=12, choices=STATUSES, default=PENDING)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="project_requests_reviewed",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_reason = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class InvestmentAccount(models.Model):
    FUND_MANAGER = "fund_manager"
    PSX = "psx"
    PMEX = "pmex"
    OTHER = "other"
    PLATFORM_TYPES = (
        (FUND_MANAGER, "Fund management company"),
        (PSX, "PSX broker"),
        (PMEX, "PMEX broker"),
        (OTHER, "Other investment platform"),
    )

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    name = models.CharField(max_length=160)
    platform_type = models.CharField(max_length=20, choices=PLATFORM_TYPES)
    institution = models.CharField(max_length=160)
    reference = models.CharField(max_length=100, blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("name",)
        constraints = [
            models.UniqueConstraint(
                Lower("name"), "user", name="unique_investment_account_name_per_user"
            )
        ]

    @property
    def total_value(self):
        return sum((account.current_balance for account in self.balance_accounts.all()), Decimal("0"))

    @property
    def total_payouts(self):
        return sum((account.total_payouts for account in self.balance_accounts.all()), Decimal("0"))

    @property
    def total_return(self):
        return sum((account.total_return for account in self.balance_accounts.all()), Decimal("0"))

    @property
    def account_count(self):
        return self.balance_accounts.count()

    def __str__(self):
        return f"{self.institution} - {self.name}"


class InvestmentBalanceAccount(models.Model):
    investment = models.ForeignKey(
        InvestmentAccount, related_name="balance_accounts", on_delete=models.CASCADE
    )
    name = models.CharField(max_length=160)
    reference = models.CharField(max_length=100, blank=True)
    opening_balance = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("name",)
        constraints = [
            models.UniqueConstraint(
                Lower("name"), "investment", name="unique_balance_account_name_per_investment"
            )
        ]

    @property
    def total_payouts(self):
        return sum((payout.amount for payout in self.payouts.all()), Decimal("0"))

    @property
    def current_balance(self):
        adjustments = sum(
            (adjustment.amount for adjustment in self.adjustments.all()), Decimal("0")
        )
        return self.opening_balance + adjustments - self.total_payouts

    @property
    def total_return(self):
        return self.current_balance + self.total_payouts - self.opening_balance

    def __str__(self):
        return self.name


class InvestmentBalanceAdjustment(models.Model):
    account = models.ForeignKey(
        InvestmentBalanceAccount, related_name="adjustments", on_delete=models.CASCADE
    )
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    narration = models.CharField(max_length=500)
    occurred_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-occurred_at", "-id")

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError

        if self.amount == 0:
            raise ValidationError("Adjustment amount cannot be zero.")


class InvestmentPayout(models.Model):
    DIVIDEND = "dividend"
    INTEREST = "interest"
    PROFIT = "profit"
    WITHDRAWAL = "withdrawal"
    OTHER = "other"
    KINDS = (
        (DIVIDEND, "Dividend"),
        (INTEREST, "Interest"),
        (PROFIT, "Profit or capital gain"),
        (WITHDRAWAL, "Principal withdrawal"),
        (OTHER, "Other payout"),
    )

    account = models.ForeignKey(
        InvestmentBalanceAccount, related_name="payouts", on_delete=models.CASCADE
    )
    kind = models.CharField(max_length=12, choices=KINDS, default=PROFIT)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    narration = models.CharField(max_length=500, blank=True)
    occurred_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-occurred_at", "-id")

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError

        if self.amount <= 0:
            raise ValidationError("Payout amount must be greater than zero.")


class FinancialSnapshotTemplate(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    name = models.CharField(max_length=160)
    notes = models.TextField(blank=True)
    ledger_accounts = models.ManyToManyField(Account, related_name="snapshot_templates", blank=True)
    investment_accounts = models.ManyToManyField(
        InvestmentBalanceAccount, related_name="snapshot_templates", blank=True
    )
    projects = models.ManyToManyField(Project, related_name="snapshot_templates", blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("name",)
        constraints = [
            models.UniqueConstraint(
                Lower("name"), "user", name="unique_snapshot_template_name_per_user"
            )
        ]

    def __str__(self):
        return self.name


class FinancialSnapshot(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    name = models.CharField(max_length=160)
    notes = models.TextField(blank=True)
    previous_snapshot = models.ForeignKey(
        "self",
        related_name="next_snapshots",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    captured_at = models.DateTimeField(auto_now_add=True)
    ledger_net_value = models.DecimalField(max_digits=18, decimal_places=2)
    investment_value = models.DecimalField(max_digits=18, decimal_places=2)
    project_value = models.DecimalField(max_digits=18, decimal_places=2)
    net_position = models.DecimalField(max_digits=18, decimal_places=2)

    class Meta:
        ordering = ("-captured_at", "-id")

    @property
    def ledger_difference(self):
        if not self.previous_snapshot:
            return None
        return self.ledger_net_value - self.previous_snapshot.ledger_net_value

    @property
    def investment_difference(self):
        if not self.previous_snapshot:
            return None
        return self.investment_value - self.previous_snapshot.investment_value

    @property
    def net_difference(self):
        if not self.previous_snapshot:
            return None
        return self.net_position - self.previous_snapshot.net_position

    def justified_amount(self, category):
        return self.justifications.filter(category=category).aggregate(
            total=Sum("amount")
        )["total"] or Decimal("0")

    def justification_confirmed(self, category):
        difference = (
            self.ledger_difference
            if category == FinancialSnapshotJustification.LEDGER
            else self.investment_difference
        )
        return difference is not None and self.justified_amount(category) == difference

    @property
    def ledger_justified_amount(self):
        return self.justified_amount(FinancialSnapshotJustification.LEDGER)

    @property
    def investment_justified_amount(self):
        return self.justified_amount(FinancialSnapshotJustification.INVESTMENT)

    @property
    def ledger_confirmed(self):
        return self.justification_confirmed(FinancialSnapshotJustification.LEDGER)

    @property
    def investment_confirmed(self):
        return self.justification_confirmed(FinancialSnapshotJustification.INVESTMENT)

    @property
    def is_confirmed(self):
        if not self.previous_snapshot:
            return False
        ledger_matches = self.ledger_difference == 0 or self.ledger_confirmed
        investment_matches = self.investment_difference == 0 or self.investment_confirmed
        return ledger_matches and investment_matches

    def __str__(self):
        return self.name


class FinancialSnapshotJustification(models.Model):
    LEDGER = "ledger"
    INVESTMENT = "investment"
    CATEGORIES = ((LEDGER, "Ledger"), (INVESTMENT, "Investment"))

    snapshot = models.ForeignKey(
        FinancialSnapshot, related_name="justifications", on_delete=models.CASCADE
    )
    category = models.CharField(max_length=12, choices=CATEGORIES)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    narration = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "id")

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError

        if self.amount == 0:
            raise ValidationError("Justification amount cannot be zero.")
        if not self.narration or not self.narration.strip():
            raise ValidationError("Justification narration is required.")


class FinancialSnapshotEntry(models.Model):
    LEDGER = "ledger"
    INVESTMENT = "investment"
    PROJECT = "project"
    CATEGORIES = (
        (LEDGER, "Ledger account"),
        (INVESTMENT, "Investment account"),
        (PROJECT, "Project"),
    )

    snapshot = models.ForeignKey(
        FinancialSnapshot, related_name="entries", on_delete=models.CASCADE
    )
    category = models.CharField(max_length=12, choices=CATEGORIES)
    source_id = models.PositiveBigIntegerField()
    parent_name = models.CharField(max_length=160, blank=True)
    name = models.CharField(max_length=160)
    reference = models.CharField(max_length=100, blank=True)
    account_type = models.CharField(max_length=40, blank=True)
    status = models.CharField(max_length=20)
    current_value = models.DecimalField(max_digits=18, decimal_places=2)
    previous_value = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True
    )
    difference = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    net_contribution = models.DecimalField(max_digits=18, decimal_places=2)
    total_payouts = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    simple_return = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    class Meta:
        ordering = ("category", "parent_name", "name")
        constraints = [
            models.UniqueConstraint(
                fields=("snapshot", "category", "source_id"),
                name="unique_snapshot_source_entry",
            )
        ]

    def __str__(self):
        return f"{self.snapshot.name}: {self.name}"


class UserPreference(models.Model):
    DEFAULT_THEME = "default"
    FIORI_THEME = "fiori"
    WIN98_THEME = "win98"
    THEME_CHOICES = (
        (DEFAULT_THEME, "Default"),
        (FIORI_THEME, "SAP Fiori"),
        (WIN98_THEME, "Windows 98"),
    )

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, related_name="ledger_preference", on_delete=models.CASCADE
    )
    theme = models.CharField(max_length=10, choices=THEME_CHOICES, default=DEFAULT_THEME)
    dark_theme = models.BooleanField(default=False)
    attachment_limit_bytes = models.PositiveIntegerField(default=10 * 1024 * 1024)
    avatar_data = models.BinaryField(null=True, blank=True)
    avatar_mime_type = models.CharField(max_length=50, blank=True)
    avatar_name = models.CharField(max_length=255, blank=True)
    year_end_month = models.PositiveSmallIntegerField(default=12)
    year_end_day = models.PositiveSmallIntegerField(default=31)
    year_end_timezone = models.CharField(max_length=64, default="UTC")

    def clean(self):
        super().clean()
        errors = {}
        if self.year_end_month is not None and self.year_end_day is not None:
            try:
                date(2001, self.year_end_month, self.year_end_day)
            except ValueError:
                errors["year_end_day"] = "Enter a valid year-end month and day."
        if self.year_end_timezone:
            try:
                ZoneInfo(self.year_end_timezone)
            except (ZoneInfoNotFoundError, ValueError):
                errors["year_end_timezone"] = "Enter a valid IANA timezone."
        if errors:
            raise ValidationError(errors)


class UserApiKey(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="api_keys", on_delete=models.CASCADE
    )
    name = models.CharField(max_length=100)
    prefix = models.CharField(max_length=16, db_index=True)
    key_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-id")
        constraints = [
            models.UniqueConstraint(
                fields=("user", "name"), name="unique_api_key_name_per_user"
            )
        ]

    @property
    def is_active(self):
        from django.utils import timezone

        return self.revoked_at is None and self.expires_at > timezone.now()

    def __str__(self):
        return f"{self.name} ({self.prefix})"
