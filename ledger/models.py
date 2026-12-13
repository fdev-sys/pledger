from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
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
    protected = models.BooleanField(default=False)
    is_public = models.BooleanField(default=False)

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

    def save(self, *args, **kwargs):
        self.account_code = self.account_code.strip().upper()
        self.full_clean()
        super().save(*args, **kwargs)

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


class UserConnection(models.Model):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    BLOCKED = "blocked"
    STATUSES = (
        (PENDING, "Pending"),
        (ACCEPTED, "Accepted"),
        (REJECTED, "Rejected"),
        (BLOCKED, "Blocked"),
    )

    user_a = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="connections_as_a", on_delete=models.CASCADE
    )
    user_b = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="connections_as_b", on_delete=models.CASCADE
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="sent_connection_requests", on_delete=models.CASCADE
    )
    blocked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="blocks_created",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    status = models.CharField(max_length=12, choices=STATUSES, default=PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("user_a", "user_b"), name="unique_user_connection_pair"
            ),
            models.CheckConstraint(
                condition=~models.Q(user_a=models.F("user_b")),
                name="prevent_connection_to_self",
            ),
        ]

    @classmethod
    def between(cls, first_user, second_user):
        first_id, second_id = sorted((first_user.pk, second_user.pk))
        return cls.objects.filter(user_a_id=first_id, user_b_id=second_id).first()

    @classmethod
    def are_connected(cls, first_user, second_user):
        connection = cls.between(first_user, second_user)
        return bool(connection and connection.status == cls.ACCEPTED)

    def other_user(self, user):
        return self.user_b if self.user_a_id == user.id else self.user_a

    def save(self, *args, **kwargs):
        if self.user_a_id > self.user_b_id:
            self.user_a_id, self.user_b_id = self.user_b_id, self.user_a_id
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.user_a.username} / {self.user_b.username}: {self.status}"


class Transfer(models.Model):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    STATUSES = (
        (PENDING, "Pending"),
        (ACCEPTED, "Accepted"),
        (REJECTED, "Rejected"),
        (CANCELLED, "Cancelled"),
    )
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
    source_account = models.ForeignKey(
        Account, related_name="outgoing_transfers", on_delete=models.PROTECT
    )
    destination_account = models.ForeignKey(
        Account, related_name="incoming_transfers", on_delete=models.PROTECT
    )
    status = models.CharField(max_length=12, choices=STATUSES, default=ACCEPTED)
    is_foreign = models.BooleanField(default=False)
    idempotency_token = models.CharField(max_length=64, blank=True, db_index=True)
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-occurred_at", "-id")
        constraints = [
            models.UniqueConstraint(
                fields=("user", "idempotency_token"),
                condition=~models.Q(idempotency_token=""),
                name="unique_transfer_request_token_per_user",
            )
        ]

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError

        if self.source_account_id == self.destination_account_id:
            raise ValidationError("Choose two different accounts.")
        if self.amount <= 0:
            raise ValidationError("Transfer amount must be greater than zero.")
        if self.fee < 0:
            raise ValidationError("Transfer fee cannot be negative.")
        if not self.is_foreign and (
            self.source_account.user_id != self.user_id
            or self.destination_account.user_id != self.user_id
        ):
            raise ValidationError("Both accounts must belong to the same user.")
        if self.is_foreign:
            if self.source_account.user_id != self.user_id:
                raise ValidationError("The source account must belong to the requesting user.")
            if self.source_account.user_id == self.destination_account.user_id:
                raise ValidationError("Foreign transfers require accounts from different users.")
            if not self.destination_account.is_public:
                raise ValidationError("The destination account is no longer public.")

    @property
    def recipient_user_id(self):
        return self.destination_account.user_id if self.is_foreign else None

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
    label = models.CharField(max_length=20, choices=Transfer.LABEL_CHOICES, default="general")
    account = models.ForeignKey(Account, related_name="transactions", on_delete=models.PROTECT)
    transfer = models.ForeignKey(
        Transfer, related_name="transactions", null=True, blank=True, on_delete=models.CASCADE
    )

    class Meta:
        ordering = ("-occurred_at", "-id")

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError

        if self.amount <= 0:
            raise ValidationError("Transaction amount must be greater than zero.")
        if self.fee < 0:
            raise ValidationError("Transaction fee cannot be negative.")
        if self.account.user_id != self.user_id:
            raise ValidationError("The account must belong to the same user.")
        if self.transfer_id and self.account_id not in (
            self.transfer.source_account_id,
            self.transfer.destination_account_id,
        ):
            raise ValidationError("The transaction account must belong to the transfer.")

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

    def __str__(self):
        return f"{self.public_id}: {self.narration}"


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
    source_account = models.ForeignKey(Account, on_delete=models.PROTECT)
    source_transaction = models.OneToOneField(
        Transaction,
        related_name="project_funding",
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
        if self.source_account.user_id != self.project.user_id:
            from django.core.exceptions import ValidationError
            raise ValidationError("The funding source must belong to the project owner.")
        if self.source_account.account_type == Account.PROXY:
            from django.core.exceptions import ValidationError
            raise ValidationError("Proxy accounts cannot fund projects.")
        if self.source_transaction.user_id != self.project.user_id:
            from django.core.exceptions import ValidationError
            raise ValidationError("The funding transaction must belong to the project owner.")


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
    def available_cash(self):
        movement_total = Decimal("0")
        for movement in self.cash_movements.all():
            if movement.kind == InvestmentCashMovement.WITHDRAWAL:
                movement_total -= movement.amount
            else:
                movement_total += movement.amount
        trade_total = Decimal("0")
        for trade in self.trades.all():
            if trade.kind == InvestmentTrade.BUY:
                trade_total -= trade.gross_amount
            else:
                trade_total += trade.net_amount
        return movement_total + trade_total

    @property
    def funded_amount(self):
        return self.cash_movements.filter(
            kind=InvestmentCashMovement.FUNDING
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0")

    @property
    def market_value(self):
        value = Decimal("0")
        for instrument in self.instruments.all():
            if instrument.latest_price is not None:
                value += instrument.quantity * instrument.latest_price
        return value

    @property
    def total_value(self):
        return self.available_cash + self.market_value

    def __str__(self):
        return f"{self.institution} - {self.name}"


class InvestmentInstrument(models.Model):
    STOCK = "stock"
    FUND = "fund"
    COMMODITY = "commodity"
    ETF = "etf"
    OTHER = "other"
    INSTRUMENT_TYPES = (
        (STOCK, "Stock"),
        (FUND, "Mutual fund"),
        (COMMODITY, "Commodity"),
        (ETF, "ETF"),
        (OTHER, "Other"),
    )

    account = models.ForeignKey(
        InvestmentAccount, related_name="instruments", on_delete=models.CASCADE
    )
    symbol = models.CharField(max_length=40)
    name = models.CharField(max_length=160)
    instrument_type = models.CharField(max_length=20, choices=INSTRUMENT_TYPES)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("symbol",)
        constraints = [
            models.UniqueConstraint(
                Lower("symbol"), "account", name="unique_instrument_symbol_per_account"
            )
        ]

    @property
    def quantity(self):
        buy_quantity = self.trades.filter(kind=InvestmentTrade.BUY).aggregate(
            total=Sum("quantity")
        )["total"] or Decimal("0")
        sell_quantity = self.trades.filter(kind=InvestmentTrade.SELL).aggregate(
            total=Sum("quantity")
        )["total"] or Decimal("0")
        return buy_quantity - sell_quantity

    @property
    def latest_price(self):
        valuation = self.valuations.first()
        return valuation.price if valuation else None

    def __str__(self):
        return f"{self.symbol} - {self.name}"


class InvestmentTrade(models.Model):
    BUY = "buy"
    SELL = "sell"
    KINDS = ((BUY, "Buy"), (SELL, "Sell"))

    account = models.ForeignKey(
        InvestmentAccount, related_name="trades", on_delete=models.PROTECT
    )
    instrument = models.ForeignKey(
        InvestmentInstrument, related_name="trades", on_delete=models.PROTECT
    )
    kind = models.CharField(max_length=4, choices=KINDS)
    quantity = models.DecimalField(max_digits=24, decimal_places=8)
    unit_price = models.DecimalField(max_digits=18, decimal_places=8)
    fee = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    narration = models.CharField(max_length=500, blank=True)
    occurred_at = models.DateTimeField()

    class Meta:
        ordering = ("-occurred_at", "-id")

    @property
    def gross_amount(self):
        return (self.quantity * self.unit_price).quantize(Decimal("0.01")) + self.fee

    @property
    def net_amount(self):
        return (self.quantity * self.unit_price).quantize(Decimal("0.01")) - self.fee

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError

        if self.instrument_id and self.instrument.account_id != self.account_id:
            raise ValidationError("The instrument must belong to this investment account.")
        if self.quantity <= 0:
            raise ValidationError("Trade quantity must be greater than zero.")
        if self.unit_price <= 0:
            raise ValidationError("Trade price must be greater than zero.")
        if self.fee < 0:
            raise ValidationError("Trade fee cannot be negative.")


class InvestmentCashMovement(models.Model):
    FUNDING = "funding"
    WITHDRAWAL = "withdrawal"
    INCOME = "income"
    KINDS = (
        (FUNDING, "Funding from ledger"),
        (WITHDRAWAL, "Withdrawal to ledger"),
        (INCOME, "Dividend or profit"),
    )

    account = models.ForeignKey(
        InvestmentAccount, related_name="cash_movements", on_delete=models.PROTECT
    )
    ledger_account = models.ForeignKey(
        Account, null=True, blank=True, on_delete=models.PROTECT
    )
    ledger_transaction = models.OneToOneField(
        Transaction,
        related_name="investment_cash_movement",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    kind = models.CharField(max_length=12, choices=KINDS)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    fee = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    narration = models.CharField(max_length=500)
    occurred_at = models.DateTimeField()

    class Meta:
        ordering = ("-occurred_at", "-id")

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError

        if self.amount <= 0:
            raise ValidationError("Investment amount must be greater than zero.")
        if self.fee < 0:
            raise ValidationError("Investment fee cannot be negative.")
        if self.kind in (self.FUNDING, self.WITHDRAWAL) and not self.ledger_account_id:
            raise ValidationError("Choose a ledger account for this investment movement.")
        if self.ledger_account_id:
            if self.ledger_account.user_id != self.account.user_id:
                raise ValidationError("The ledger account must belong to the investment owner.")
            if self.ledger_account.account_type == Account.PROXY:
                raise ValidationError("Proxy accounts cannot fund or receive investments.")
        if self.ledger_transaction_id:
            if self.ledger_transaction.user_id != self.account.user_id:
                raise ValidationError("The ledger transaction must belong to the investment owner.")
            if self.ledger_transaction.account_id != self.ledger_account_id:
                raise ValidationError("The ledger transaction must use the selected account.")


class InvestmentValuation(models.Model):
    instrument = models.ForeignKey(
        InvestmentInstrument, related_name="valuations", on_delete=models.CASCADE
    )
    price = models.DecimalField(max_digits=18, decimal_places=8)
    occurred_at = models.DateTimeField()

    class Meta:
        ordering = ("-occurred_at", "-id")

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError

        if self.price < 0:
            raise ValidationError("Valuation price cannot be negative.")


class UserPreference(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, related_name="ledger_preference", on_delete=models.CASCADE
    )
    dark_theme = models.BooleanField(default=False)
    hide_balances = models.BooleanField(default=False)
    attachment_limit_bytes = models.PositiveIntegerField(default=10 * 1024 * 1024)
    avatar_data = models.BinaryField(null=True, blank=True)
    avatar_mime_type = models.CharField(max_length=50, blank=True)
    avatar_name = models.CharField(max_length=255, blank=True)
