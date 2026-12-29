from django import forms
from django.forms import BaseInlineFormSet, inlineformset_factory
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User
from decimal import Decimal
from django.db.models import Q, Sum
from django.utils import timezone

from .services import safe_response_content_type

from .models import (
    Account,
    AccountShare,
    AccountGroup,
    Contact,
    FinancialSnapshotJustification,
    FinancialSnapshotTemplate,
    InvestmentAccount,
    InvestmentBalanceAccount,
    InvestmentBalanceAdjustment,
    InvestmentPayout,
    Project,
    ProjectAccount,
    ProjectFunding,
    ProjectTransactionBreakdown,
    ProjectConversation,
    ProjectMembership,
    ProjectRequest,
    AccountOwner,
    Transaction,
    TransactionBreakdown,
    Transfer,
    UserPreference,
)


class RegistrationForm(UserCreationForm):
    class Meta:
        model = User
        fields = ("username", "email")


class ContactRequestForm(forms.Form):
    username = forms.CharField(
        max_length=150,
        help_text="Enter the exact Pledger username.",
    )

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        self.recipient = None
        super().__init__(*args, **kwargs)

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        self.recipient = User.objects.filter(username=username).first()
        if self.recipient is None:
            raise forms.ValidationError("No Pledger user was found with that username.")
        if self.user is not None and self.recipient.pk == self.user.pk:
            raise forms.ValidationError("You cannot add yourself as a contact.")
        return username


class MessageForm(forms.Form):
    body = forms.CharField(
        label="Message",
        max_length=5000,
        strip=True,
        widget=forms.Textarea(
            attrs={
                "rows": 2,
                "placeholder": "Write a message…",
                "autofocus": True,
            }
        ),
    )
    client_id = forms.CharField(max_length=64, widget=forms.HiddenInput)


class AccountShareForm(forms.Form):
    contact = forms.ModelChoiceField(queryset=Contact.objects.none())

    def __init__(self, *args, user=None, account=None, **kwargs):
        super().__init__(*args, **kwargs)
        contacts = Contact.objects.filter(
            Q(user_a=user) | Q(user_b=user),
            status=Contact.ACCEPTED,
        ).select_related("user_a", "user_b")
        excluded_user_ids = AccountShare.objects.filter(
            account=account,
            revoked_at__isnull=True,
        ).values_list("user_id", flat=True)
        contact_ids = [
            contact.id
            for contact in contacts
            if contact.other_user(user).pk not in excluded_user_ids
        ]
        self.fields["contact"].queryset = Contact.objects.filter(
            pk__in=contact_ids
        ).select_related("user_a", "user_b")
        self.fields["contact"].label = "Connected contact"
        self.fields["contact"].choices = [
            ("", "Choose a contact")
        ] + [
            (contact.pk, contact.other_user(user).username)
            for contact in self.fields["contact"].queryset
        ]


class FinancialRequestForm(forms.Form):
    REQUEST_CHOICES = (
        ("attachment", "Attach file"),
        ("subtransaction", "Propose subtransaction"),
        ("validation", "Request transaction validation"),
    )
    request_type = forms.ChoiceField(choices=REQUEST_CHOICES)
    account = forms.ModelChoiceField(queryset=Account.objects.none())
    transaction_id = forms.CharField(
        required=False,
        label="Transaction ID",
        max_length=32,
    )
    description = forms.CharField(
        required=False,
        max_length=500,
        label="Narration",
    )
    amount = forms.DecimalField(
        required=False,
        max_digits=18,
        decimal_places=2,
        help_text="Use the same sign as the original transaction.",
    )
    attachment = forms.FileField(required=False)
    client_id = forms.CharField(max_length=64, widget=forms.HiddenInput)

    def __init__(self, *args, user=None, conversation=None, **kwargs):
        self.user = user
        self.conversation = conversation
        self.target_transaction = None
        super().__init__(*args, **kwargs)
        self.fields["account"].queryset = Account.objects.filter(
            Q(
                user=user,
                collaborator_shares__revoked_at__isnull=True,
                collaborator_shares__user=conversation.contact.other_user(user),
            )
            | Q(
                collaborator_shares__user=user,
                collaborator_shares__revoked_at__isnull=True,
                collaborator_shares__role=AccountShare.CONTRIBUTOR,
            ),
            active=True,
        ).distinct()
        self.fields["account"].help_text = (
            "Choose an account shared between you and this contact."
        )
        self.fields["amount"].widget.attrs["step"] = "0.01"

    def clean(self):
        cleaned = super().clean()
        request_type = cleaned.get("request_type")
        account = cleaned.get("account")
        transaction_id = (cleaned.get("transaction_id") or "").strip()
        if request_type in ("attachment", "subtransaction", "validation"):
            if not transaction_id:
                self.add_error("transaction_id", "Enter the transaction ID.")
            elif account:
                self.target_transaction = Transaction.objects.filter(
                    account=account,
                ).filter(
                    Q(public_id__iexact=transaction_id)
                    | Q(transfer__public_id__iexact=transaction_id)
                ).first()
                if self.target_transaction is None:
                    self.add_error(
                        "transaction_id",
                        "That transaction is not on the selected shared account.",
                    )
        if request_type == "subtransaction":
            if not cleaned.get("description"):
                self.add_error("description", "Enter a narration.")
            amount = cleaned.get("amount")
            if amount is None:
                self.add_error("amount", "Enter an amount.")
            elif amount == 0:
                self.add_error("amount", "The amount cannot be zero.")
            elif self.target_transaction is not None:
                original_sign = (
                    Decimal("1")
                    if self.target_transaction.signed_amount > 0
                    else Decimal("-1")
                )
                if (amount > 0) != (original_sign > 0):
                    self.add_error(
                        "amount",
                        "Use the same sign as the original transaction.",
                    )
                elif abs(amount) > self.target_transaction.amount:
                    self.add_error(
                        "amount",
                        "The subtransaction cannot exceed the transaction amount.",
                    )
                else:
                    breakdown_entry = (
                        self.target_transaction.transfer.transactions.filter(
                            kind=Transaction.WITHDRAWAL
                        ).first()
                        if self.target_transaction.transfer_id
                        else self.target_transaction
                    )
                    if breakdown_entry is not None:
                        existing_total = (
                            breakdown_entry.breakdowns.aggregate(
                                total=Sum("amount")
                            )["total"]
                            or Decimal("0")
                        )
                        if existing_total + abs(amount) > breakdown_entry.amount:
                            self.add_error(
                                "amount",
                                "The requested amount exceeds the unallocated transaction balance.",
                            )
        if request_type == "attachment" and not cleaned.get("attachment"):
            self.add_error("attachment", "Choose a file to attach.")
        if request_type == "validation" and account and account.user_id != self.user.pk:
            self.add_error(
                "account",
                "Only the account owner can request transaction validation.",
            )
        if request_type in ("attachment", "subtransaction") and account:
            if account.user_id == self.user.pk:
                self.add_error(
                    "account",
                    "Attachment and subtransaction requests are submitted by the shared user.",
                )
        return cleaned


class AccountViewGrantForm(forms.Form):
    access_days = forms.ChoiceField(
        choices=(
            (1, "1 day"),
            (7, "7 days"),
            (30, "30 days"),
        ),
        initial=7,
        label="View-only access duration",
        help_text="The one-time invitation expires after 10 minutes.",
    )


class AccountBackupRestoreForm(forms.Form):
    backup = forms.FileField(
        label="Pledger account backup",
        help_text="Select a .pledger.zip file downloaded from Pledger.",
    )
    password = forms.CharField(
        label="Current password",
        widget=forms.PasswordInput,
        help_text="Required to confirm that your current account data should be replaced.",
    )
    confirm_replace = forms.BooleanField(
        label="I understand that all current account data will be permanently replaced",
    )

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_password(self):
        password = self.cleaned_data["password"]
        if self.user is None or not self.user.check_password(password):
            raise forms.ValidationError("Enter your current password.")
        return password


class ApiKeyForm(forms.Form):
    name = forms.CharField(
        max_length=100,
        help_text="A label to identify this key, such as 'Accounting app'.",
    )
    expires_at = forms.DateTimeField(
        label="Expires",
        widget=forms.DateTimeInput(
            attrs={"type": "datetime-local"},
            format="%Y-%m-%dT%H:%M",
        ),
        help_text="The key will stop working after this time.",
    )

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if not name:
            raise forms.ValidationError("Enter a key name.")
        from .models import UserApiKey

        if UserApiKey.objects.filter(user=self.user, name__iexact=name).exists():
            raise forms.ValidationError("An API key with this name already exists.")
        return name

    def clean_expires_at(self):
        expires_at = self.cleaned_data["expires_at"]
        if expires_at <= timezone.now():
            raise forms.ValidationError("Choose an expiry time in the future.")
        return expires_at


class OwnerForm(forms.ModelForm):
    class Meta:
        model = AccountOwner
        fields = ("name",)


class GroupForm(forms.ModelForm):
    class Meta:
        model = AccountGroup
        fields = ("owner", "name")

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None:
            self.instance.user = user
        self.fields["owner"].queryset = AccountOwner.objects.filter(user=user, active=True)


class AccountForm(forms.ModelForm):
    class Meta:
        model = Account
        fields = (
            "account_code", "name", "account_type", "opening_deposit",
            "opening_withdrawal", "owner", "group", "annual_reset",
        )
        widgets = {
            "opening_deposit": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "opening_withdrawal": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None:
            self.instance.user = user
        self.fields["owner"].queryset = AccountOwner.objects.filter(user=user, active=True)
        self.fields["group"].queryset = AccountGroup.objects.filter(user=user, active=True)
        self.fields["account_code"].required = not self.instance.protected
        self.fields["annual_reset"].help_text = (
            "Starts at the next year-end configured in Settings."
        )
        if self.instance.protected:
            for field_name in (
                "account_code",
                "account_type",
                "opening_deposit",
                "opening_withdrawal",
                "owner",
                "group",
                "annual_reset",
            ):
                self.fields[field_name].disabled = True

    def clean_account_code(self):
        account_code = self.cleaned_data["account_code"].strip().upper()
        accounts = Account.objects.filter(user=self.instance.user)
        if self.instance.pk:
            accounts = accounts.exclude(pk=self.instance.pk)
        if accounts.filter(account_code__iexact=account_code).exists():
            raise forms.ValidationError("An account with this code already exists.")
        return account_code


class TransactionForm(forms.Form):
    kind = forms.ChoiceField(choices=Transaction.KINDS)
    account = forms.ModelChoiceField(queryset=Account.objects.none())
    occurred_at = forms.DateTimeField(
        label="Date and time",
        required=False,
        widget=forms.DateTimeInput(
            format="%Y-%m-%dT%H:%M:%S", attrs={"type": "datetime-local", "step": "1"}
        ),
    )
    amount = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0.01)
    fee = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0, initial=0)
    label = forms.ChoiceField(choices=Transfer.LABEL_CHOICES)
    narration = forms.CharField(max_length=500, widget=forms.Textarea(attrs={"rows": 3}))
    details = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 5}),
        help_text="Optional extended description.",
    )

    def __init__(self, *args, user=None, current_account=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["account"].queryset = Account.objects.filter(user=user).filter(
            Q(active=True) | Q(pk=getattr(current_account, "pk", None))
        )
        self.fields["occurred_at"].help_text = (
            f"Time zone: {timezone.get_current_timezone_name()}. Leave blank to use the current time."
        )


class TransferForm(forms.Form):
    source_account = forms.ModelChoiceField(queryset=Account.objects.none())
    destination_account = forms.ModelChoiceField(
        queryset=Account.objects.none(), label="Destination account"
    )
    occurred_at = TransactionForm.base_fields["occurred_at"]
    amount = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0.01)
    fee = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0, initial=0)
    label = forms.ChoiceField(choices=Transfer.LABEL_CHOICES)
    narration = forms.CharField(max_length=500, widget=forms.Textarea(attrs={"rows": 3}))
    details = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 5}),
        help_text="Optional extended description.",
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        accounts = Account.objects.filter(user=user, active=True)
        self.fields["source_account"].queryset = accounts
        self.fields["destination_account"].queryset = accounts
        self.fields["occurred_at"].help_text = (
            f"Time zone: {timezone.get_current_timezone_name()}. Leave blank to use the current time."
        )

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("source_account") == cleaned.get("destination_account"):
            self.add_error("destination_account", "Choose two different accounts.")
        return cleaned


class LocalTransferEditForm(TransferForm):
    def __init__(self, *args, user=None, transfer, **kwargs):
        super().__init__(*args, user=user, **kwargs)
        accounts = Account.objects.filter(user=user)
        self.fields["source_account"].queryset = accounts.filter(
            Q(active=True) | Q(pk=transfer.source_account_id)
        )
        self.fields["destination_account"].queryset = accounts.filter(
            Q(active=True) | Q(pk=transfer.destination_account_id)
        )
        self.fields["destination_account"].required = True


class TransactionFilterForm(forms.Form):
    start = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    end = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    account = forms.ModelChoiceField(queryset=Account.objects.none(), required=False)
    kind = forms.ChoiceField(choices=(("", "All"),) + Transaction.KINDS, required=False)
    label = forms.ChoiceField(
        choices=(("", "All"),) + Transfer.LABEL_CHOICES, required=False
    )
    search = forms.CharField(required=False)

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["account"].queryset = Account.objects.filter(user=user)


class AttachmentForm(forms.Form):
    attachment = forms.FileField()


class TransactionBreakdownForm(forms.ModelForm):
    class Meta:
        model = TransactionBreakdown
        fields = ("description", "amount")
        widgets = {
            "description": forms.TextInput(attrs={"placeholder": "What is this portion for?"}),
            "amount": forms.NumberInput(attrs={"step": "0.01", "min": "0.01"}),
        }
        labels = {"description": "Narration"}

    def __init__(self, *args, transaction=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.transaction = transaction
        if transaction is not None:
            existing_total = (
                transaction.breakdowns.exclude(pk=getattr(self.instance, "pk", None))
                .aggregate(total=Sum("amount"))["total"]
                or Decimal("0")
            )
            self.fields["amount"].widget.attrs["max"] = str(
                max(Decimal("0.01"), transaction.amount - existing_total)
            )

    def clean(self):
        cleaned_data = super().clean()
        amount = cleaned_data.get("amount")
        if amount is not None and self.transaction is not None:
            existing_total = (
                self.transaction.breakdowns.exclude(pk=getattr(self.instance, "pk", None))
                .aggregate(total=Sum("amount"))["total"]
                or Decimal("0")
            )
            if existing_total + amount > self.transaction.amount:
                self.add_error(
                    "amount",
                    "Subtransactions cannot exceed the transaction amount.",
                )
        return cleaned_data


class TransactionBreakdownInlineFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        total = Decimal("0")
        for form in self.forms:
            if not hasattr(form, "cleaned_data"):
                continue
            cleaned_data = form.cleaned_data
            if cleaned_data.get("DELETE"):
                continue
            amount = cleaned_data.get("amount")
            if amount is not None:
                total += amount
        if self.instance.amount is not None and total > self.instance.amount:
            raise forms.ValidationError(
                "Subtransactions cannot exceed the transaction amount."
            )


TransactionBreakdownInlineFormSetFactory = inlineformset_factory(
    Transaction,
    TransactionBreakdown,
    form=TransactionBreakdownForm,
    formset=TransactionBreakdownInlineFormSet,
    fields=("description", "amount"),
    extra=0,
    can_delete=True,
)


class ProjectForm(forms.ModelForm):
    opening_funding = forms.DecimalField(
        max_digits=18,
        decimal_places=2,
        min_value=0.01,
        label="Opening project funding",
        help_text="This value is added directly to the project pool and does not affect main accounts.",
    )
    opening_narration = forms.CharField(
        max_length=500,
        required=False,
        initial="Opening project funding",
        label="Opening funding note",
    )

    class Meta:
        model = Project
        fields = ("code", "name", "description")
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None:
            self.instance.user = user


class ProjectAccountForm(forms.ModelForm):
    class Meta:
        model = ProjectAccount
        fields = ("name", "category")


class ProjectFundingForm(forms.Form):
    amount = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0.01)
    narration = forms.CharField(max_length=500, widget=forms.Textarea(attrs={"rows": 3}))


class ProjectTransactionBreakdownForm(forms.ModelForm):
    class Meta:
        model = ProjectTransactionBreakdown
        fields = ("description", "amount")
        widgets = {
            "description": forms.TextInput(
                attrs={"placeholder": "What is this portion for?"}
            ),
            "amount": forms.NumberInput(
                attrs={"step": "0.01", "min": "0.01"}
            ),
        }
        labels = {"description": "Narration"}

    def __init__(self, *args, transaction=None, **kwargs):
        self.project_transaction = transaction
        super().__init__(*args, **kwargs)
        if transaction is not None:
            if isinstance(transaction, ProjectFunding):
                self.instance.funding = transaction
            else:
                self.instance.entry = transaction
            used = (
                transaction.breakdowns.aggregate(total=Sum("amount"))["total"]
                or Decimal("0")
            )
            self.fields["amount"].widget.attrs["max"] = str(
                max(Decimal("0.01"), transaction.amount - used)
            )

    def clean(self):
        cleaned = super().clean()
        amount = cleaned.get("amount")
        if amount is not None and self.project_transaction is not None:
            used = (
                self.project_transaction.breakdowns.exclude(
                    pk=getattr(self.instance, "pk", None)
                ).aggregate(total=Sum("amount"))["total"]
                or Decimal("0")
            )
            if used + amount > self.project_transaction.amount:
                self.add_error(
                    "amount",
                    "Subtransactions cannot exceed the project transaction amount.",
                )
        return cleaned


class ProjectMembershipForm(forms.Form):
    contact = forms.ModelChoiceField(queryset=Contact.objects.none())

    def __init__(self, *args, project=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        contacts = Contact.objects.filter(
            Q(user_a=user) | Q(user_b=user),
            status=Contact.ACCEPTED,
        ).select_related("user_a", "user_b")
        existing_ids = ProjectMembership.objects.filter(
            project=project,
            revoked_at__isnull=True,
        ).values_list("user_id", flat=True)
        choices = [
            contact
            for contact in contacts
            if contact.other_user(user).pk not in existing_ids
        ]
        self.fields["contact"].queryset = Contact.objects.filter(
            pk__in=[contact.pk for contact in choices]
        )
        self.fields["contact"].label_from_instance = (
            lambda contact: contact.other_user(user).username
        )


class ProjectMessageForm(forms.Form):
    body = forms.CharField(
        max_length=5000,
        widget=forms.Textarea(
            attrs={"rows": 2, "placeholder": "Message the project…"}
        ),
    )
    client_id = forms.CharField(max_length=64, widget=forms.HiddenInput)


class ProjectRequestForm(forms.Form):
    request_type = forms.ChoiceField(choices=ProjectRequest.TYPES)
    target_type = forms.ChoiceField(
        choices=(("entry", "Internal transaction"), ("funding", "Funding")),
        required=False,
    )
    target_id = forms.IntegerField(required=False, min_value=1)
    amount = forms.DecimalField(
        max_digits=18,
        decimal_places=2,
        min_value=0.01,
        required=False,
    )
    narration = forms.CharField(max_length=500, required=False)
    source_account = forms.ModelChoiceField(
        queryset=ProjectAccount.objects.none(),
        required=False,
    )
    destination_account = forms.ModelChoiceField(
        queryset=ProjectAccount.objects.none(),
        required=False,
    )
    attachment = forms.FileField(required=False)
    client_id = forms.CharField(max_length=64, widget=forms.HiddenInput)

    def __init__(self, *args, project=None, **kwargs):
        self.project = project
        self.target = None
        super().__init__(*args, **kwargs)
        accounts = ProjectAccount.objects.filter(project=project, active=True)
        self.fields["source_account"].queryset = accounts
        self.fields["destination_account"].queryset = accounts
        self.fields["source_account"].help_text = "Blank means project pool."
        self.fields["destination_account"].help_text = "Blank means project pool."

    def clean(self):
        cleaned = super().clean()
        request_type = cleaned.get("request_type")
        if request_type in (ProjectRequest.ATTACHMENT, ProjectRequest.SUBTRANSACTION):
            if not cleaned.get("target_type") or not cleaned.get("target_id"):
                self.add_error("target_id", "Choose a project transaction.")
            elif cleaned["target_type"] == "funding":
                self.target = ProjectFunding.objects.filter(
                    project=self.project,
                    pk=cleaned["target_id"],
                ).first()
            else:
                self.target = ProjectEntry.objects.filter(
                    project=self.project,
                    pk=cleaned["target_id"],
                ).first()
            if self.target is None:
                self.add_error("target_id", "The project transaction was not found.")
        if request_type == ProjectRequest.ATTACHMENT and not cleaned.get("attachment"):
            self.add_error("attachment", "Choose an attachment.")
        if request_type == ProjectRequest.SUBTRANSACTION:
            if not cleaned.get("amount") or not cleaned.get("narration"):
                self.add_error(None, "Enter an amount and narration.")
        if request_type == ProjectRequest.ENTRY:
            if not cleaned.get("amount") or not cleaned.get("narration"):
                self.add_error(None, "Enter an amount and narration.")
            if not cleaned.get("source_account") and not cleaned.get("destination_account"):
                self.add_error(None, "Choose a source or destination account.")
            if (
                cleaned.get("source_account")
                and cleaned.get("source_account") == cleaned.get("destination_account")
            ):
                self.add_error(
                    "destination_account",
                    "Choose two different project accounts.",
                )
        return cleaned


class ProjectEntryForm(forms.Form):
    source_account = forms.ModelChoiceField(
        queryset=ProjectAccount.objects.none(),
        required=False,
        label="Source project account",
        help_text="Leave blank to allocate from the project pool.",
    )
    destination_account = forms.ModelChoiceField(
        queryset=ProjectAccount.objects.none(),
        required=False,
        label="Destination project account",
        help_text="Leave blank to return funds to the project pool.",
    )
    amount = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0.01)
    narration = forms.CharField(max_length=500, widget=forms.Textarea(attrs={"rows": 3}))

    def __init__(self, *args, project=None, **kwargs):
        super().__init__(*args, **kwargs)
        accounts = ProjectAccount.objects.filter(project=project, active=True)
        self.fields["source_account"].queryset = accounts
        self.fields["destination_account"].queryset = accounts

    def clean(self):
        cleaned = super().clean()
        source = cleaned.get("source_account")
        destination = cleaned.get("destination_account")
        if not source and not destination:
            raise forms.ValidationError("Choose a source or destination project account.")
        if source and source == destination:
            self.add_error("destination_account", "Choose two different project accounts.")
        return cleaned


class InvestmentAccountForm(forms.ModelForm):
    class Meta:
        model = InvestmentAccount
        fields = ("name", "platform_type", "institution", "reference")

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None:
            self.instance.user = user

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        accounts = InvestmentAccount.objects.filter(user=self.instance.user)
        if self.instance.pk:
            accounts = accounts.exclude(pk=self.instance.pk)
        if accounts.filter(name__iexact=name).exists():
            raise forms.ValidationError("An investment account with this name already exists.")
        return name


class InvestmentBalanceAccountForm(forms.ModelForm):
    class Meta:
        model = InvestmentBalanceAccount
        fields = ("name", "reference", "opening_balance")
        widgets = {
            "opening_balance": forms.NumberInput(attrs={"step": "0.01"}),
        }

    def __init__(self, *args, investment=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.investment = investment
        if investment is not None:
            self.instance.investment = investment

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        accounts = InvestmentBalanceAccount.objects.filter(investment=self.investment)
        if self.instance.pk:
            accounts = accounts.exclude(pk=self.instance.pk)
        if accounts.filter(name__iexact=name).exists():
            raise forms.ValidationError("An account with this name already exists here.")
        return name


class InvestmentBalanceAdjustmentForm(forms.ModelForm):
    class Meta:
        model = InvestmentBalanceAdjustment
        fields = ("amount", "narration")
        widgets = {
            "amount": forms.NumberInput(attrs={"step": "0.01"}),
            "narration": forms.Textarea(attrs={"rows": 3}),
        }
        help_texts = {
            "amount": "Use a positive amount to increase the balance or a negative amount to decrease it.",
        }

    def __init__(self, *args, account=None, **kwargs):
        super().__init__(*args, **kwargs)
        if account is not None:
            self.instance.account = account


class InvestmentPayoutForm(forms.ModelForm):
    class Meta:
        model = InvestmentPayout
        fields = ("kind", "amount", "narration")
        widgets = {
            "amount": forms.NumberInput(attrs={"step": "0.01", "min": "0.01"}),
            "narration": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, account=None, **kwargs):
        super().__init__(*args, **kwargs)
        if account is not None:
            self.instance.account = account


class FinancialSnapshotJustificationForm(forms.ModelForm):
    class Meta:
        model = FinancialSnapshotJustification
        fields = ("amount", "narration")
        widgets = {
            "amount": forms.NumberInput(attrs={"step": "0.01"}),
            "narration": forms.TextInput(attrs={"placeholder": "Explain this portion of the change"}),
        }

    def __init__(self, *args, snapshot=None, category=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.snapshot = snapshot
        self.category = category
        if snapshot is not None and category is not None:
            difference = (
                snapshot.ledger_difference
                if category == FinancialSnapshotJustification.LEDGER
                else snapshot.investment_difference
            )
            already_justified = snapshot.justified_amount(category)
            if difference is not None:
                remaining = difference - already_justified
                self.fields["amount"].initial = remaining
                help_text = f"Remaining difference to justify: {remaining}"
                self.fields["amount"].help_text = help_text

    def clean(self):
        cleaned = super().clean()
        amount = cleaned.get("amount")
        if self.snapshot is None or self.category is None or amount is None:
            return cleaned
        difference = (
            self.snapshot.ledger_difference
            if self.category == FinancialSnapshotJustification.LEDGER
            else self.snapshot.investment_difference
        )
        if difference is None:
            raise forms.ValidationError("A previous snapshot is required to justify a difference.")
        justified = self.snapshot.justified_amount(self.category)
        projected = justified + amount
        if abs(projected) > abs(difference) or (difference and projected * difference < 0):
            self.add_error("amount", "Justifications cannot exceed or point away from the difference.")
        return cleaned


class FinancialSnapshotSelectionMixin:
    ledger_accounts_field = "ledger_accounts"
    investment_accounts_field = "investment_accounts"
    projects_field = "projects"

    def configure_snapshot_selection_fields(self, user):
        self.fields[self.ledger_accounts_field].queryset = Account.objects.filter(
            user=user, active=True
        ).select_related("owner", "group")
        self.fields[self.investment_accounts_field].queryset = InvestmentBalanceAccount.objects.filter(
            investment__user=user, active=True, investment__active=True
        ).select_related("investment")
        self.fields[self.projects_field].queryset = Project.objects.filter(user=user, active=True)
        self.fields[self.ledger_accounts_field].label_from_instance = (
            lambda account: f"{account.account_code} - {account.name} ({account.account_type})"
        )
        self.fields[self.investment_accounts_field].label_from_instance = (
            lambda account: f"{account.investment.name} / {account.name}"
        )
        self.fields[self.projects_field].label_from_instance = (
            lambda project: f"{project.code} - {project.name}"
        )

    def validate_snapshot_selection(self, cleaned):
        if not any(
            cleaned.get(field)
            for field in (
                self.ledger_accounts_field,
                self.investment_accounts_field,
                self.projects_field,
            )
        ):
            raise forms.ValidationError("Select at least one account or project to snapshot.")


class FinancialSnapshotForm(FinancialSnapshotSelectionMixin, forms.Form):
    name = forms.CharField(max_length=160)
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))
    ledger_accounts = forms.ModelMultipleChoiceField(
        queryset=Account.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Ledger accounts",
    )
    investment_accounts = forms.ModelMultipleChoiceField(
        queryset=InvestmentBalanceAccount.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Investment accounts",
    )
    projects = forms.ModelMultipleChoiceField(
        queryset=Project.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Projects",
    )

    def __init__(self, *args, user=None, template=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.configure_snapshot_selection_fields(user)
        if template is not None and not self.is_bound:
            self.initial.update(
                name=template.name,
                notes=template.notes,
                ledger_accounts=template.ledger_accounts.filter(active=True),
                investment_accounts=template.investment_accounts.filter(
                    active=True, investment__active=True
                ),
                projects=template.projects.filter(active=True),
            )

    def clean(self):
        cleaned = super().clean()
        self.validate_snapshot_selection(cleaned)
        return cleaned


class FinancialSnapshotTemplateForm(FinancialSnapshotSelectionMixin, forms.ModelForm):
    class Meta:
        model = FinancialSnapshotTemplate
        fields = ("name", "notes", "ledger_accounts", "investment_accounts", "projects")
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 3}),
            "ledger_accounts": forms.CheckboxSelectMultiple,
            "investment_accounts": forms.CheckboxSelectMultiple,
            "projects": forms.CheckboxSelectMultiple,
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None:
            self.instance.user = user
        self.configure_snapshot_selection_fields(user)

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        templates = FinancialSnapshotTemplate.objects.filter(user=self.instance.user)
        if self.instance.pk:
            templates = templates.exclude(pk=self.instance.pk)
        if templates.filter(name__iexact=name).exists():
            raise forms.ValidationError("A snapshot template with this name already exists.")
        return name

    def clean(self):
        cleaned = super().clean()
        self.validate_snapshot_selection(cleaned)
        return cleaned


class ProfileForm(forms.Form):
    email = forms.EmailField(required=False)
    first_name = forms.CharField(max_length=150, required=False)
    last_name = forms.CharField(max_length=150, required=False)
    avatar = forms.FileField(required=False, help_text="PNG, JPEG, GIF, or WebP; maximum 2 MB.")
    remove_avatar = forms.BooleanField(required=False, label="Remove current profile icon")

    def __init__(self, *args, user=None, preference=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.preference = preference
        if user and not self.is_bound:
            self.initial.update(
                email=user.email,
                first_name=user.first_name,
                last_name=user.last_name,
            )

    def clean_avatar(self):
        avatar = self.cleaned_data.get("avatar")
        if not avatar:
            return avatar
        if avatar.content_type not in {"image/png", "image/jpeg", "image/gif", "image/webp"}:
            raise forms.ValidationError("Use a PNG, JPEG, GIF, or WebP image.")
        if avatar.size > 2 * 1024 * 1024:
            raise forms.ValidationError("Profile icon must be 2 MB or smaller.")
        return avatar

    def save(self):
        self.user.email = self.cleaned_data["email"].strip()
        self.user.first_name = self.cleaned_data["first_name"].strip()
        self.user.last_name = self.cleaned_data["last_name"].strip()
        self.user.save(update_fields=("email", "first_name", "last_name"))

        if self.cleaned_data.get("remove_avatar"):
            self.preference.avatar_data = None
            self.preference.avatar_mime_type = ""
            self.preference.avatar_name = ""
        elif self.cleaned_data.get("avatar"):
            avatar = self.cleaned_data["avatar"]
            self.preference.avatar_data = avatar.read()
            self.preference.avatar_mime_type = safe_response_content_type(avatar.content_type)
            self.preference.avatar_name = avatar.name[:255]
        self.preference.save()
        return self.user


class PreferenceForm(forms.ModelForm):
    attachment_limit_mb = forms.DecimalField(
        label="Maximum attachment size per transaction (MB)", min_value=0.01, decimal_places=2
    )

    class Meta:
        model = UserPreference
        fields = (
            "theme", "dark_theme", "year_end_month", "year_end_day",
            "year_end_timezone",
        )
        labels = {
            "theme": "Appearance",
            "dark_theme": "Use dark colors",
            "year_end_month": "Financial year-end month",
            "year_end_day": "Financial year-end day",
            "year_end_timezone": "Timezone",
        }
        help_texts = {
            "year_end_day": "February 29 is not supported. Changes apply to the next year-end.",
            "year_end_timezone": "IANA timezone used for dates, times and financial year-end, for example UTC or Asia/Karachi.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["theme"].required = False
        if self.instance.pk:
            self.fields["attachment_limit_mb"].initial = (
                self.instance.attachment_limit_bytes / 1024 / 1024
            )

    def clean_theme(self):
        return self.cleaned_data.get("theme") or self.instance.theme

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.attachment_limit_bytes = int(
            self.cleaned_data["attachment_limit_mb"] * 1024 * 1024
        )
        if commit:
            instance.save()
        return instance
