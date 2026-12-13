from django import forms
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User

from .services import safe_response_content_type

from .models import (
    Account,
    AccountGroup,
    InvestmentAccount,
    InvestmentInstrument,
    InvestmentTrade,
    Project,
    ProjectAccount,
    AccountOwner,
    Transaction,
    Transfer,
    UserPreference,
)


class RegistrationForm(UserCreationForm):
    class Meta:
        model = User
        fields = ("username", "email")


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
            "opening_withdrawal", "owner", "group", "is_public",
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
        self.fields["name"].required = not self.instance.protected
        if self.instance.protected:
            self.fields["account_code"].disabled = True
            self.fields["name"].disabled = True
            self.fields["account_type"].disabled = True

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
    amount = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0.01)
    fee = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0, initial=0)
    label = forms.ChoiceField(choices=Transfer.LABEL_CHOICES)
    narration = forms.CharField(max_length=500, widget=forms.Textarea(attrs={"rows": 3}))

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["account"].queryset = Account.objects.filter(user=user, active=True)


class PublicAccountChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, account):
        return f"{account.user.username} / {account.account_code} - {account.name}"


class TransferForm(forms.Form):
    foreign_transaction = forms.BooleanField(required=False, label="Foreign transaction")
    source_account = forms.ModelChoiceField(queryset=Account.objects.none())
    destination_account = forms.ModelChoiceField(
        queryset=Account.objects.none(), required=False, label="Destination account"
    )
    foreign_destination = PublicAccountChoiceField(
        queryset=Account.objects.none(), required=False, label="Public account"
    )
    amount = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0.01)
    fee = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0, initial=0)
    label = forms.ChoiceField(choices=Transfer.LABEL_CHOICES)
    narration = forms.CharField(max_length=500, widget=forms.Textarea(attrs={"rows": 3}))
    idempotency_token = forms.CharField(required=False, widget=forms.HiddenInput())

    def __init__(self, *args, user=None, **kwargs):
        from .services import public_accounts_for_connections

        super().__init__(*args, **kwargs)
        accounts = Account.objects.filter(user=user, active=True)
        self.fields["source_account"].queryset = accounts
        self.fields["destination_account"].queryset = accounts
        self.fields["foreign_destination"].queryset = public_accounts_for_connections(user)

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("foreign_transaction"):
            if not cleaned.get("foreign_destination"):
                self.add_error("foreign_destination", "Choose a connected user's public account.")
        elif not cleaned.get("destination_account"):
            self.add_error("destination_account", "Choose a destination account.")
        elif cleaned.get("source_account") == cleaned.get("destination_account"):
            self.add_error("destination_account", "Choose two different accounts.")
        return cleaned


class ConnectionRequestForm(forms.Form):
    username = forms.CharField(max_length=150, label="Exact username")


class TransactionFilterForm(forms.Form):
    scope = forms.ChoiceField(
        choices=(
            ("all", "All transactions"),
            ("local", "Local transactions"),
            ("inter_user", "Inter-user transactions"),
        ),
        required=False,
        initial="all",
        widget=forms.HiddenInput(),
    )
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


class ProjectForm(forms.ModelForm):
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
    source_account = forms.ModelChoiceField(queryset=Account.objects.none())
    amount = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0.01)
    fee = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0, initial=0)
    narration = forms.CharField(max_length=500, widget=forms.Textarea(attrs={"rows": 3}))

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["source_account"].queryset = Account.objects.filter(
            user=user, active=True
        ).exclude(account_type=Account.PROXY)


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


class InvestmentInstrumentForm(forms.ModelForm):
    class Meta:
        model = InvestmentInstrument
        fields = ("symbol", "name", "instrument_type")

    def __init__(self, *args, account=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.account = account
        if account is not None:
            self.instance.account = account

    def clean_symbol(self):
        symbol = self.cleaned_data["symbol"].strip().upper()
        instruments = InvestmentInstrument.objects.filter(account=self.account)
        if self.instance.pk:
            instruments = instruments.exclude(pk=self.instance.pk)
        if instruments.filter(symbol__iexact=symbol).exists():
            raise forms.ValidationError("This instrument symbol already exists in the account.")
        return symbol


class InvestmentLedgerMovementForm(forms.Form):
    ledger_account = forms.ModelChoiceField(queryset=Account.objects.none())
    amount = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0.01)
    fee = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0, initial=0)
    narration = forms.CharField(max_length=500, widget=forms.Textarea(attrs={"rows": 3}))

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["ledger_account"].queryset = Account.objects.filter(
            user=user, active=True
        ).exclude(account_type=Account.PROXY)


class InvestmentIncomeForm(forms.Form):
    amount = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0.01)
    narration = forms.CharField(max_length=500, widget=forms.Textarea(attrs={"rows": 3}))


class InvestmentTradeForm(forms.Form):
    instrument = forms.ModelChoiceField(queryset=InvestmentInstrument.objects.none())
    kind = forms.ChoiceField(choices=InvestmentTrade.KINDS)
    quantity = forms.DecimalField(max_digits=24, decimal_places=8, min_value=0.00000001)
    unit_price = forms.DecimalField(max_digits=18, decimal_places=8, min_value=0.00000001)
    fee = forms.DecimalField(max_digits=18, decimal_places=2, min_value=0, initial=0)
    narration = forms.CharField(
        max_length=500, required=False, widget=forms.Textarea(attrs={"rows": 3})
    )

    def __init__(self, *args, account=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["instrument"].queryset = InvestmentInstrument.objects.filter(
            account=account
        )


class InvestmentValuationForm(forms.Form):
    instrument = forms.ModelChoiceField(queryset=InvestmentInstrument.objects.none())
    price = forms.DecimalField(max_digits=18, decimal_places=8, min_value=0)

    def __init__(self, *args, account=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["instrument"].queryset = InvestmentInstrument.objects.filter(
            account=account
        )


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
        fields = ("dark_theme", "hide_balances")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["attachment_limit_mb"].initial = (
                self.instance.attachment_limit_bytes / 1024 / 1024
            )

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.attachment_limit_bytes = int(
            self.cleaned_data["attachment_limit_mb"] * 1024 * 1024
        )
        if commit:
            instance.save()
        return instance
