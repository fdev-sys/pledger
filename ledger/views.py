import csv
import secrets
from decimal import Decimal
from itertools import zip_longest

from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import PasswordChangeView
from django.urls import reverse_lazy
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Sum
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import content_disposition_header
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from .backups import create_account_backup, restore_account_backup
from .forms import (
    AccountForm,
    AccountBackupRestoreForm,
    AttachmentForm,
    ConnectionRequestForm,
    FinancialSnapshotForm,
    FinancialSnapshotJustificationForm,
    FinancialSnapshotTemplateForm,
    GroupForm,
    InvestmentAccountForm,
    InvestmentBalanceAccountForm,
    InvestmentBalanceAdjustmentForm,
    InvestmentPayoutForm,
    LocalTransferEditForm,
    OwnerForm,
    PreferenceForm,
    ProfileForm,
    ProjectAccountForm,
    ProjectEntryForm,
    ProjectForm,
    ProjectFundingForm,
    RegistrationForm,
    TransactionBreakdownForm,
    TransactionBreakdownInlineFormSetFactory,
    TransactionFilterForm,
    TransactionForm,
    TransferForm,
)
from .models import (
    Account,
    AccountGroup,
    AccountOwner,
    FinancialSnapshot,
    FinancialSnapshotJustification,
    FinancialSnapshotTemplate,
    InvestmentAccount,
    InvestmentBalanceAccount,
    InvestmentBalanceAdjustment,
    InvestmentPayout,
    Project,
    ProjectAccount,
    ProjectEntry,
    ProjectFunding,
    Transaction,
    TransactionAttachment,
    TransactionBreakdown,
    Transfer,
    UserConnection,
)
from .services import (
    add_attachment,
    block_user,
    cancel_foreign_transfer,
    capture_financial_snapshot,
    create_foreign_transfer,
    create_transaction,
    create_transfer,
    decide_connection,
    delete_project_entry,
    create_project_entry,
    ensure_user_setup,
    filtered_transactions,
    fund_project,
    ledger_summary,
    record_investment_balance_adjustment,
    record_investment_payout,
    delete_investment_balance_adjustment,
    update_investment_balance_adjustment,
    update_investment_payout,
    respond_to_foreign_transfer,
    reverse_project_entry,
    safe_response_content_type,
    send_connection_request,
    unblock_user,
    update_transaction,
    update_local_transfer,
)
from .year_end import reschedule_year_ends


def signup(request):
    if request.method == "POST":
        form = RegistrationForm(request.POST)
        if form.is_valid():
            user = form.save()
            ensure_user_setup(user)
            login(request, user)
            return redirect("dashboard")
    else:
        form = RegistrationForm()
    return render(request, "registration/signup.html", {"form": form})


@login_required
def dashboard(request):
    preference = ensure_user_setup(request.user)
    recent = filtered_transactions(request.user, {})[:12]
    connection_request_count = UserConnection.objects.filter(
        status=UserConnection.PENDING
    ).filter(models.Q(user_a=request.user) | models.Q(user_b=request.user)).exclude(
        requested_by=request.user
    ).count()
    transfer_request_count = Transfer.objects.filter(
        is_foreign=True,
        status=Transfer.PENDING,
        destination_account__user=request.user,
    ).count()
    return render(
        request,
        "ledger/dashboard.html",
        {
            "summary": ledger_summary(request.user),
            "recent": recent,
            "preference": preference,
            "connection_request_count": connection_request_count,
            "transfer_request_count": transfer_request_count,
        },
    )


@login_required
def project_list(request):
    status = request.GET.get("status", "active")
    projects = Project.objects.filter(user=request.user)
    if status == "archived":
        projects = projects.filter(active=False)
    elif status != "all":
        status = "active"
        projects = projects.filter(active=True)
    return render(
        request,
        "ledger/project_list.html",
        {"projects": projects, "active_status": status},
    )


@login_required
def project_create(request):
    form = ProjectForm(request.POST or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                project = form.save()
                fund_project(
                    project=project,
                    amount=form.cleaned_data["opening_funding"],
                    narration=form.cleaned_data["opening_narration"] or "Opening project funding",
                )
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Project created with opening funding.")
            return redirect("project_detail", project_id=project.id)
    return render(request, "ledger/form.html", {"form": form, "title": "Create project"})


@login_required
def project_detail(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    accounts = ProjectAccount.objects.filter(project=project)
    entries = ProjectEntry.objects.filter(project=project).select_related(
        "source_account", "destination_account", "reverses"
    ).prefetch_related("reversal_entries")
    fundings = ProjectFunding.objects.filter(project=project)[:20]
    return render(
        request,
        "ledger/project_detail.html",
        {
            "project": project,
            "accounts": accounts,
            "entries": entries,
            "fundings": fundings,
        },
    )


@login_required
def project_account_create(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user, active=True)
    form = ProjectAccountForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        account = form.save(commit=False)
        account.project = project
        try:
            account.full_clean()
            account.save()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Project account created.")
            return redirect("project_detail", project_id=project.id)
    return render(
        request,
        "ledger/form.html",
        {"form": form, "title": f"Add account to {project.name}"},
    )


@login_required
def project_fund(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user, active=True)
    form = ProjectFundingForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            fund_project(project=project, **form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Project funded.")
            return redirect("project_detail", project_id=project.id)
    return render(request, "ledger/form.html", {"form": form, "title": "Fund project"})


@login_required
def project_entry_create(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user, active=True)
    form = ProjectEntryForm(request.POST or None, project=project)
    if request.method == "POST" and form.is_valid():
        try:
            create_project_entry(project=project, **form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Project transfer completed.")
            return redirect("project_detail", project_id=project.id)
    return render(
        request,
        "ledger/form.html",
        {"form": form, "title": "Internal project transfer"},
    )


@login_required
@require_POST
def project_entry_reverse(request, project_id, entry_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    entry = get_object_or_404(ProjectEntry, id=entry_id, project=project)
    try:
        reverse_project_entry(project=project, entry=entry)
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(request, "Project entry reversed.")
    return redirect("project_detail", project_id=project.id)


@login_required
@require_POST
def project_entry_delete(request, project_id, entry_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    entry = get_object_or_404(ProjectEntry, id=entry_id, project=project)
    try:
        delete_project_entry(project=project, entry=entry)
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(request, "Project entry deleted.")
    return redirect("project_detail", project_id=project.id)


@login_required
@require_POST
def project_account_archive(request, project_id, account_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    account = get_object_or_404(ProjectAccount, id=account_id, project=project)
    if account.balance != Decimal("0"):
        messages.error(request, "Return the project account balance before archiving it.")
    else:
        account.active = False
        account.save(update_fields=("active",))
        messages.success(request, "Project account archived.")
    return redirect("project_detail", project_id=project.id)


@login_required
@require_POST
def project_archive(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    project.active = False
    project.save(update_fields=("active",))
    messages.success(request, "Project archived.")
    return redirect("project_list")


@login_required
def project_export(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = content_disposition_header(
        "attachment", f"project-{project.code}.csv"
    )
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow(("Date", "Kind", "From", "To", "Amount", "Fee", "Narration"))
    rows = []
    for funding in ProjectFunding.objects.filter(project=project):
        rows.append((funding.occurred_at, "Funding", "Independent", "Project pool", funding.amount, 0, funding.narration))
    for entry in ProjectEntry.objects.filter(project=project).select_related("source_account", "destination_account"):
        rows.append((entry.occurred_at, "Internal", entry.source_account.name if entry.source_account else "Project pool", entry.destination_account.name if entry.destination_account else "Project pool", entry.amount, 0, entry.narration))
    for row in sorted(rows, key=lambda item: item[0], reverse=True):
        writer.writerow((timezone.localtime(row[0]), *row[1:]))
    return response


@login_required
def investment_list(request):
    status = request.GET.get("status", "active")
    accounts = InvestmentAccount.objects.filter(user=request.user).prefetch_related(
        "balance_accounts__adjustments",
        "balance_accounts__payouts",
    )
    if status == "archived":
        accounts = accounts.filter(active=False)
    elif status != "all":
        status = "active"
        accounts = accounts.filter(active=True)
    accounts = list(accounts)
    return render(
        request,
        "ledger/investment_list.html",
        {
            "investment_accounts": accounts,
            "active_status": status,
            "total_investments": sum(
                (account.total_value for account in accounts), Decimal("0")
            ),
            "total_payouts": sum(
                (account.total_payouts for account in accounts), Decimal("0")
            ),
            "total_return": sum(
                (account.total_return for account in accounts), Decimal("0")
            ),
        },
    )


@login_required
def investment_create(request):
    form = InvestmentAccountForm(request.POST or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            form.save()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Investment account created.")
            return redirect("investment_list")
    return render(
        request,
        "ledger/form.html",
        {"form": form, "title": "Create investment account"},
    )


@login_required
def investment_edit(request, investment_id):
    account = get_object_or_404(
        InvestmentAccount, id=investment_id, user=request.user
    )
    form = InvestmentAccountForm(request.POST or None, instance=account, user=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            form.save()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Investment account updated.")
            return redirect("investment_detail", investment_id=account.id)
    return render(
        request,
        "ledger/form.html",
        {"form": form, "title": "Edit investment account"},
    )


@login_required
def investment_detail(request, investment_id):
    investment = get_object_or_404(
        InvestmentAccount, id=investment_id, user=request.user
    )
    balance_accounts = investment.balance_accounts.prefetch_related("adjustments", "payouts")
    adjustments = InvestmentBalanceAdjustment.objects.filter(
        account__investment=investment
    ).select_related("account")[:40]
    payouts = InvestmentPayout.objects.filter(
        account__investment=investment
    ).select_related("account")[:40]
    return render(
        request,
        "ledger/investment_detail.html",
        {
            "investment": investment,
            "balance_accounts": balance_accounts,
            "adjustments": adjustments,
            "payouts": payouts,
        },
    )


@login_required
def investment_balance_account_create(request, investment_id):
    investment = get_object_or_404(
        InvestmentAccount, id=investment_id, user=request.user, active=True
    )
    form = InvestmentBalanceAccountForm(request.POST or None, investment=investment)
    if request.method == "POST" and form.is_valid():
        try:
            form.save()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Investment account added.")
            return redirect("investment_detail", investment_id=investment.id)
    return render(
        request,
        "ledger/form.html",
        {"form": form, "title": f"Add account to {investment.name}"},
    )


@login_required
def investment_balance_account_edit(request, investment_id, account_id):
    investment = get_object_or_404(
        InvestmentAccount, id=investment_id, user=request.user
    )
    account = get_object_or_404(
        InvestmentBalanceAccount, id=account_id, investment=investment
    )
    form = InvestmentBalanceAccountForm(
        request.POST or None, instance=account, investment=investment
    )
    if request.method == "POST" and form.is_valid():
        try:
            form.save()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Investment account updated.")
            return redirect("investment_detail", investment_id=investment.id)
    return render(
        request,
        "ledger/form.html",
        {
            "form": form,
            "title": f"Edit {account.name}",
            "balance_account": account,
            "archive_balance_account": True,
        },
    )


@login_required
def investment_balance_adjustment_create(request, investment_id, account_id):
    investment = get_object_or_404(
        InvestmentAccount, id=investment_id, user=request.user, active=True
    )
    account = get_object_or_404(
        InvestmentBalanceAccount, id=account_id, investment=investment, active=True
    )
    form = InvestmentBalanceAdjustmentForm(request.POST or None, account=account)
    if request.method == "POST" and form.is_valid():
        try:
            record_investment_balance_adjustment(
                account=account,
                **form.cleaned_data,
            )
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Balance adjusted.")
            return redirect("investment_detail", investment_id=investment.id)
    return render(
        request,
        "ledger/form.html",
        {"form": form, "title": f"Adjust {account.name}"},
    )


@login_required
def investment_balance_adjustment_edit(request, investment_id, adjustment_id):
    investment = get_object_or_404(
        InvestmentAccount, id=investment_id, user=request.user
    )
    adjustment = get_object_or_404(
        InvestmentBalanceAdjustment,
        id=adjustment_id,
        account__investment=investment,
    )
    form = InvestmentBalanceAdjustmentForm(
        request.POST or None,
        instance=adjustment,
        account=adjustment.account,
    )
    if request.method == "POST" and form.is_valid():
        try:
            update_investment_balance_adjustment(
                adjustment=adjustment,
                **form.cleaned_data,
            )
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Balance adjustment updated.")
            return redirect("investment_detail", investment_id=investment.id)
    return render(
        request,
        "ledger/form.html",
        {"form": form, "title": f"Edit adjustment for {adjustment.account.name}"},
    )


@login_required
@require_POST
def investment_balance_adjustment_delete(request, investment_id, adjustment_id):
    investment = get_object_or_404(
        InvestmentAccount, id=investment_id, user=request.user
    )
    adjustment = get_object_or_404(
        InvestmentBalanceAdjustment,
        id=adjustment_id,
        account__investment=investment,
    )
    try:
        delete_investment_balance_adjustment(adjustment=adjustment)
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(request, "Balance adjustment deleted.")
    return redirect("investment_detail", investment_id=investment.id)


@login_required
def investment_payout_create(request, investment_id, account_id):
    investment = get_object_or_404(
        InvestmentAccount, id=investment_id, user=request.user, active=True
    )
    account = get_object_or_404(
        InvestmentBalanceAccount, id=account_id, investment=investment, active=True
    )
    form = InvestmentPayoutForm(request.POST or None, account=account)
    if request.method == "POST" and form.is_valid():
        try:
            record_investment_payout(account=account, **form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Investment payout recorded.")
            return redirect("investment_detail", investment_id=investment.id)
    return render(
        request,
        "ledger/form.html",
        {"form": form, "title": f"Record payout for {account.name}"},
    )


@login_required
def investment_payout_edit(request, investment_id, payout_id):
    investment = get_object_or_404(
        InvestmentAccount, id=investment_id, user=request.user
    )
    payout = get_object_or_404(
        InvestmentPayout,
        id=payout_id,
        account__investment=investment,
    )
    form = InvestmentPayoutForm(
        request.POST or None,
        instance=payout,
        account=payout.account,
    )
    if request.method == "POST" and form.is_valid():
        try:
            update_investment_payout(payout=payout, **form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Investment payout updated.")
            return redirect("investment_detail", investment_id=investment.id)
    return render(
        request,
        "ledger/form.html",
        {"form": form, "title": f"Edit payout for {payout.account.name}"},
    )


@login_required
@require_POST
def investment_payout_delete(request, investment_id, payout_id):
    investment = get_object_or_404(
        InvestmentAccount, id=investment_id, user=request.user
    )
    payout = get_object_or_404(
        InvestmentPayout,
        id=payout_id,
        account__investment=investment,
    )
    payout.delete()
    messages.success(request, "Investment payout deleted.")
    return redirect("investment_detail", investment_id=investment.id)


@login_required
@require_POST
def investment_balance_account_archive(request, investment_id, account_id):
    investment = get_object_or_404(
        InvestmentAccount, id=investment_id, user=request.user
    )
    account = get_object_or_404(
        InvestmentBalanceAccount, id=account_id, investment=investment
    )
    account.active = False
    account.save(update_fields=("active",))
    messages.success(request, "Investment account archived.")
    return redirect("investment_detail", investment_id=investment.id)


@login_required
@require_POST
def investment_archive(request, investment_id):
    investment = get_object_or_404(
        InvestmentAccount, id=investment_id, user=request.user
    )
    investment.active = False
    investment.save(update_fields=("active",))
    messages.success(request, "Investment archived.")
    return redirect("investment_list")


@login_required
def account_list(request):
    preference = ensure_user_setup(request.user)
    status = request.GET.get("status", "active")
    accounts = Account.objects.filter(user=request.user).select_related("owner", "group")
    if status == "archived":
        accounts = accounts.filter(active=False)
    elif status != "all":
        status = "active"
        accounts = accounts.filter(active=True)
    search = request.GET.get("search", "").strip()
    if search:
        accounts = accounts.filter(
            models.Q(account_code__icontains=search)
            | models.Q(name__icontains=search)
            | models.Q(owner__name__icontains=search)
            | models.Q(group__name__icontains=search)
        )
    return render(
        request,
        "ledger/account_list.html",
        {
            "accounts": accounts,
            "search": search,
            "active_status": status,
            "preference": preference,
        },
    )


@login_required
def account_create(request):
    ensure_user_setup(request.user)
    form = AccountForm(request.POST or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        account = form.save(commit=False)
        account.user = request.user
        try:
            account.save()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Account created.")
            return redirect("account_list")
    return render(request, "ledger/form.html", {"form": form, "title": "Create account"})


def account_ledger_rows(account):
    entries = account.transactions.filter(user=account.user).select_related("transfer")
    deposits = []
    withdrawals = []
    for entry in entries:
        row = {"entry": entry, "amount": entry.amount, "description": entry.narration}
        (deposits if entry.kind == Transaction.DEPOSIT else withdrawals).append(row)
        if entry.fee:
            withdrawals.append({
                "entry": entry, "amount": entry.fee, "description": f"Fee: {entry.narration}"
            })
    return deposits, withdrawals


@login_required
def account_detail(request, account_id):
    account = get_object_or_404(Account, id=account_id, user=request.user)
    deposits, withdrawals = account_ledger_rows(account)
    return render(request, "ledger/account_detail.html", {
        "account": account, "deposits": deposits, "withdrawals": withdrawals,
    })


def csv_text(value):
    text = str(value)
    stripped = text.lstrip()
    prefix = text[:len(text) - len(stripped)]
    if any(character in prefix for character in "\t\r\n") or stripped.startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


@login_required
def account_export(request, account_id):
    account = get_object_or_404(Account, id=account_id, user=request.user)
    deposits, withdrawals = account_ledger_rows(account)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = content_disposition_header(
        "attachment", f"account-{account.id}-ledger.csv"
    )
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow(("Account", csv_text(account.account_code), csv_text(account.name)))
    writer.writerow(("Timezone", timezone.get_current_timezone_name()))
    writer.writerow(("Opening balance", account.opening_balance, "Current balance", account.current_balance))
    writer.writerow(())
    writer.writerow(("Deposits", "", "", "", "Withdrawals and fees"))
    writer.writerow(("Date", "Transaction ID", "Description", "Amount") * 2)

    def report_rows(rows, opening, description):
        if opening:
            yield ("", "", description, opening)
        for row in rows:
            entry = row["entry"]
            yield (
                timezone.localtime(entry.occurred_at).isoformat(timespec="seconds"),
                csv_text(entry.transfer.public_id if entry.transfer_id and not entry.transfer.is_foreign else entry.public_id),
                csv_text(row["description"]),
                row["amount"],
            )

    left = report_rows(deposits, account.opening_deposit, "Opening deposit")
    right = report_rows(withdrawals, account.opening_withdrawal, "Opening withdrawal")
    for deposit, withdrawal in zip_longest(left, right, fillvalue=("", "", "", "")):
        writer.writerow((*deposit, *withdrawal))
    writer.writerow((
        "", "", "Total deposits",
        account.opening_deposit + sum((row["amount"] for row in deposits), Decimal("0")),
        "", "", "Total withdrawals and fees",
        account.opening_withdrawal + sum((row["amount"] for row in withdrawals), Decimal("0")),
    ))
    return response


@login_required
def account_edit(request, account_id):
    account = get_object_or_404(Account, id=account_id, user=request.user)
    form = AccountForm(request.POST or None, instance=account, user=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            form.save()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Account updated.")
            return redirect("account_list")
    return render(
        request,
        "ledger/form.html",
        {"form": form, "title": "Edit account", "account": account},
    )


@login_required
@require_POST
def account_archive(request, account_id):
    account = get_object_or_404(Account, id=account_id, user=request.user)
    if account.protected:
        messages.error(request, "The Cash Account cannot be archived.")
    else:
        account.active = False
        account.save(update_fields=("active",))
        messages.success(request, "Account archived.")
    return redirect("account_list")


@login_required
def hierarchy(request):
    ensure_user_setup(request.user)
    owners = AccountOwner.objects.filter(user=request.user).order_by("name")
    groups = AccountGroup.objects.filter(user=request.user).select_related("owner")
    return render(
        request,
        "ledger/hierarchy.html",
        {"owners": owners, "groups": groups},
    )


@login_required
def owner_create(request):
    form = OwnerForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        owner = form.save(commit=False)
        owner.user = request.user
        try:
            owner.full_clean()
            owner.save()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            return redirect("hierarchy")
    return render(request, "ledger/form.html", {"form": form, "title": "Create owner"})


@login_required
def owner_edit(request, owner_id):
    owner = get_object_or_404(AccountOwner, id=owner_id, user=request.user)
    form = OwnerForm(request.POST or None, instance=owner)
    if request.method == "POST" and form.is_valid():
        try:
            owner = form.save(commit=False)
            owner.full_clean()
            owner.save()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            return redirect("hierarchy")
    return render(request, "ledger/form.html", {"form": form, "title": "Edit owner"})


@login_required
def group_create(request):
    form = GroupForm(request.POST or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        group = form.save(commit=False)
        group.user = request.user
        try:
            group.full_clean()
            group.save()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            return redirect("hierarchy")
    return render(request, "ledger/form.html", {"form": form, "title": "Create group"})


@login_required
def group_edit(request, group_id):
    group = get_object_or_404(AccountGroup, id=group_id, user=request.user)
    form = GroupForm(request.POST or None, instance=group, user=request.user)
    if request.method == "POST" and form.is_valid():
        updated = form.save(commit=False)
        updated.user = request.user
        try:
            updated.full_clean()
            updated.save()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            return redirect("hierarchy")
    return render(request, "ledger/form.html", {"form": form, "title": "Edit group"})


@login_required
def transaction_list(request):
    preference = ensure_user_setup(request.user)
    filters = TransactionFilterForm(request.GET or None, user=request.user)
    if filters.is_valid():
        filter_values = filters.cleaned_data
    else:
        filter_values = {}
    transactions = filtered_transactions(request.user, filter_values)
    return render(
        request,
        "ledger/transaction_list.html",
        {
            "filters": filters,
            "transactions": transactions,
            "active_scope": filter_values.get("scope") or "all",
            "preference": preference,
        },
    )


@login_required
def transaction_create(request):
    ensure_user_setup(request.user)
    form = TransactionForm(request.POST or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        entry = create_transaction(user=request.user, **form.cleaned_data)
        messages.success(request, "Transaction created.")
        return redirect("transaction_detail", entry_id=entry.id)
    return render(request, "ledger/form.html", {"form": form, "title": "New transaction"})


@login_required
def transfer_create(request):
    ensure_user_setup(request.user)
    initial = {"idempotency_token": secrets.token_hex(24)}
    form = TransferForm(request.POST or None, user=request.user, initial=initial)
    if request.method == "POST" and form.is_valid():
        values = form.cleaned_data.copy()
        try:
            if values.pop("foreign_transaction"):
                values["destination_account"] = values.pop("foreign_destination")
                create_foreign_transfer(user=request.user, **values)
                messages.success(request, "Foreign transfer request sent.")
                return redirect("transfer_requests")
            values.pop("foreign_destination")
            values.pop("idempotency_token")
            transfer = create_transfer(user=request.user, **values)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            entry = transfer.transactions.filter(kind=Transaction.WITHDRAWAL).first()
            messages.success(request, "Transfer created.")
            return redirect("transaction_detail", entry_id=entry.id)
    return render(
        request,
        "ledger/transfer_form.html",
        {"form": form, "title": "New transfer"},
    )


@login_required
def connections(request):
    connection_form = ConnectionRequestForm(request.POST or None)
    if request.method == "POST" and connection_form.is_valid():
        try:
            send_connection_request(
                requester=request.user,
                username=connection_form.cleaned_data["username"],
            )
        except ValidationError as error:
            connection_form.add_error("username", error)
        else:
            messages.success(request, "Connection request sent.")
            return redirect("connections")
    all_connections = UserConnection.objects.filter(
        models.Q(user_a=request.user) | models.Q(user_b=request.user)
    ).select_related("user_a", "user_b", "requested_by", "blocked_by").order_by("-updated_at")
    return render(
        request,
        "ledger/connections.html",
        {"connections": all_connections, "form": connection_form},
    )


@login_required
@require_POST
def connection_decide(request, connection_id):
    connection = get_object_or_404(
        UserConnection.objects.filter(models.Q(user_a=request.user) | models.Q(user_b=request.user)),
        id=connection_id,
    )
    try:
        decide_connection(
            connection=connection,
            user=request.user,
            accept=request.POST.get("decision") == "accept",
        )
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(request, "Connection request updated.")
    return redirect("connections")


@login_required
@require_POST
def connection_block(request, user_id):
    other_user = get_object_or_404(get_user_model(), id=user_id)
    try:
        block_user(user=request.user, other_user=other_user)
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(request, "User blocked.")
    return redirect("connections")


@login_required
@require_POST
def connection_unblock(request, connection_id):
    connection = get_object_or_404(
        UserConnection.objects.filter(models.Q(user_a=request.user) | models.Q(user_b=request.user)),
        id=connection_id,
    )
    try:
        unblock_user(connection=connection, user=request.user)
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(request, "User unblocked.")
    return redirect("connections")


@login_required
def transfer_requests(request):
    incoming = Transfer.objects.filter(
        is_foreign=True,
        destination_account__user=request.user,
    ).select_related("user", "source_account", "destination_account").order_by("-occurred_at")
    outgoing = Transfer.objects.filter(
        is_foreign=True,
        user=request.user,
    ).select_related("destination_account__user", "source_account").order_by("-occurred_at")
    return render(
        request,
        "ledger/transfer_requests.html",
        {"incoming": incoming, "outgoing": outgoing},
    )


@login_required
@require_POST
def transfer_request_decide(request, transfer_id):
    transfer = get_object_or_404(
        Transfer,
        id=transfer_id,
        is_foreign=True,
        destination_account__user=request.user,
    )
    try:
        respond_to_foreign_transfer(
            transfer=transfer,
            user=request.user,
            accept=request.POST.get("decision") == "accept",
        )
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(request, "Transfer request updated.")
    return redirect("transfer_requests")


@login_required
@require_POST
def transfer_request_cancel(request, transfer_id):
    transfer = get_object_or_404(
        Transfer, id=transfer_id, is_foreign=True, user=request.user
    )
    try:
        cancel_foreign_transfer(transfer=transfer, user=request.user)
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(request, "Transfer request cancelled.")
    return redirect("transfer_requests")


@login_required
def transaction_edit(request, entry_id):
    entry = get_object_or_404(Transaction, id=entry_id, user=request.user)
    if entry.closing_boundary:
        messages.error(request, "Year-end closing transactions are calculated automatically.")
        return redirect("transaction_detail", entry_id=entry.id)
    if entry.transfer_id:
        transfer = entry.transfer
        if transfer.is_foreign or transfer.user_id != request.user.id:
            messages.error(request, "Inter-user transfers cannot be edited.")
            return redirect("transaction_detail", entry_id=entry.id)
        initial = {
            "source_account": transfer.source_account,
            "destination_account": transfer.destination_account,
            "occurred_at": transfer.occurred_at,
            "amount": transfer.amount,
            "fee": transfer.fee,
            "label": transfer.label,
            "narration": transfer.narration,
        }
        form = LocalTransferEditForm(
            request.POST or None, user=request.user, transfer=transfer, initial=initial
        )
        if request.method == "POST" and form.is_valid():
            if form.cleaned_data["occurred_at"] == transfer.occurred_at.replace(microsecond=0):
                form.cleaned_data["occurred_at"] = transfer.occurred_at
            try:
                update_local_transfer(transfer, **form.cleaned_data)
            except ValidationError as error:
                form.add_error(None, error)
            else:
                messages.success(request, "Transfer updated.")
                return redirect("transaction_detail", entry_id=entry.id)
        return render(request, "ledger/form.html", {"form": form, "title": "Edit transfer"})
    if ProjectFunding.objects.filter(source_transaction=entry).exists():
        messages.error(request, "Project funding transactions are managed from the project ledger.")
        return redirect("transaction_detail", entry_id=entry.id)
    initial = {
        "kind": entry.kind,
        "account": entry.account,
        "occurred_at": entry.occurred_at,
        "amount": entry.amount,
        "fee": entry.fee,
        "label": entry.label,
        "narration": entry.narration,
    }
    form = TransactionForm(
        request.POST or None, user=request.user, current_account=entry.account, initial=initial
    )
    eligible_for_breakdowns = (
        not entry.transfer_id
        and not entry.closing_boundary
        and not ProjectFunding.objects.filter(source_transaction=entry).exists()
    )
    if (
        request.method == "POST"
        and "breakdowns-TOTAL_FORMS" not in request.POST
        and not entry.breakdowns.exists()
    ):
        eligible_for_breakdowns = False
    breakdown_formset = None
    if eligible_for_breakdowns:
        breakdown_formset = TransactionBreakdownInlineFormSetFactory(
            request.POST or None,
            instance=entry,
        )
    if request.method == "POST" and form.is_valid():
        if form.cleaned_data["occurred_at"] == entry.occurred_at.replace(microsecond=0):
            form.cleaned_data["occurred_at"] = entry.occurred_at
        if breakdown_formset is not None:
            entry.kind = form.cleaned_data["kind"]
            entry.amount = form.cleaned_data["amount"]
            breakdown_formset = TransactionBreakdownInlineFormSetFactory(
                request.POST,
                instance=entry,
            )
            if not breakdown_formset.is_valid():
                form.add_error(None, "Please correct the subtransactions below.")
            else:
                try:
                    with transaction.atomic():
                        for breakdown_form in breakdown_formset.forms:
                            cleaned_data = getattr(breakdown_form, "cleaned_data", {})
                            if cleaned_data.get("DELETE") and breakdown_form.instance.pk:
                                breakdown_form.instance.delete()
                        update_transaction(entry, **form.cleaned_data)
                        for breakdown in breakdown_formset.save(commit=False):
                            breakdown.transaction = entry
                            breakdown.save()
                except ValidationError as error:
                    form.add_error(None, error)
                else:
                    messages.success(request, "Transaction updated.")
                    return redirect("transaction_detail", entry_id=entry.id)
        else:
            try:
                update_transaction(entry, **form.cleaned_data)
            except ValidationError as error:
                form.add_error(None, error)
            else:
                messages.success(request, "Transaction updated.")
                return redirect("transaction_detail", entry_id=entry.id)
    if breakdown_formset is not None:
        context = {
            "form": form,
            "title": "Edit transaction",
            "breakdown_formset": breakdown_formset,
        }
    else:
        context = {"form": form, "title": "Edit transaction"}
    return render(request, "ledger/form.html", context)


@login_required
def transaction_detail(request, entry_id):
    preference = ensure_user_setup(request.user)
    entry = get_object_or_404(
        Transaction.objects.select_related("account", "account__owner", "account__group", "transfer"),
        id=entry_id,
        user=request.user,
    )
    key = entry.transfer.public_id if entry.transfer_id else entry.public_id
    project_funding = ProjectFunding.objects.filter(source_transaction=entry).select_related("project").first()
    attachments = TransactionAttachment.objects.filter(user=request.user, transaction_key=key)
    attachment_form = AttachmentForm(
        request.POST if request.POST.get("action") == "upload_attachment" else None,
        request.FILES if request.POST.get("action") == "upload_attachment" else None,
    )
    breakdowns = entry.breakdowns.all()
    breakdown_total = breakdowns.aggregate(total=Sum("amount"))["total"] or Decimal("0")
    breakdown_remaining = entry.amount - breakdown_total
    can_add_breakdowns = (
        not entry.transfer_id
        and not entry.closing_boundary
        and not project_funding
    )
    breakdown_form = TransactionBreakdownForm(
        request.POST if request.POST.get("action") == "add_breakdown" else None,
        transaction=entry,
    )
    if request.method == "POST" and request.POST.get("action") == "add_breakdown":
        if not can_add_breakdowns:
            messages.error(request, "Subtransactions are not allowed on transfers or year-end closings.")
            return redirect("transaction_detail", entry_id=entry.id)
        if breakdown_remaining <= 0:
            breakdown_form.add_error(None, "The full transaction amount is already allocated.")
        elif breakdown_form.is_valid():
            breakdown = breakdown_form.save(commit=False)
            breakdown.transaction = entry
            try:
                breakdown.save()
            except ValidationError as error:
                breakdown_form.add_error(None, error)
            else:
                messages.success(request, "Subtransaction added.")
                return redirect("transaction_detail", entry_id=entry.id)
    elif (
        request.method == "POST"
        and request.POST.get("action") == "upload_attachment"
        and attachment_form.is_valid()
    ):
        try:
            add_attachment(
                user=request.user,
                transaction_key=key,
                uploaded_file=attachment_form.cleaned_data["attachment"],
            )
        except ValidationError as error:
            attachment_form.add_error("attachment", error)
        else:
            messages.success(request, "Attachment uploaded.")
            return redirect("transaction_detail", entry_id=entry.id)
    return render(
        request,
        "ledger/transaction_detail.html",
        {
            "entry": entry,
            "project_funding": project_funding,
            "attachments": attachments,
            "attachment_form": attachment_form,
            "breakdowns": breakdowns,
            "breakdown_total": breakdown_total,
            "breakdown_remaining": breakdown_remaining,
            "breakdown_form": breakdown_form,
            "can_add_breakdowns": can_add_breakdowns,
            "preference": preference,
        },
    )


@login_required
def transaction_breakdown_edit(request, entry_id, breakdown_id):
    entry = get_object_or_404(Transaction, id=entry_id, user=request.user)
    breakdown = get_object_or_404(
        TransactionBreakdown,
        id=breakdown_id,
        transaction=entry,
    )
    if (
        entry.transfer_id
        or entry.closing_boundary
        or ProjectFunding.objects.filter(source_transaction=entry).exists()
    ):
        messages.error(request, "Subtransactions are not allowed on transfers or year-end closings.")
        return redirect("transaction_detail", entry_id=entry.id)
    form = TransactionBreakdownForm(
        request.POST or None,
        instance=breakdown,
        transaction=entry,
    )
    if request.method == "POST" and form.is_valid():
        try:
            form.save()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Subtransaction updated.")
            return redirect("transaction_detail", entry_id=entry.id)
    return render(
        request,
        "ledger/form.html",
        {"form": form, "title": f"Edit subtransaction for {entry.public_id}"},
    )


@login_required
@require_POST
def transaction_breakdown_delete(request, entry_id, breakdown_id):
    entry = get_object_or_404(Transaction, id=entry_id, user=request.user)
    breakdown = get_object_or_404(
        TransactionBreakdown,
        id=breakdown_id,
        transaction=entry,
    )
    breakdown.delete()
    messages.success(request, "Subtransaction deleted.")
    return redirect("transaction_detail", entry_id=entry.id)


@login_required
@require_POST
def transaction_delete(request, entry_id):
    entry = get_object_or_404(Transaction, id=entry_id, user=request.user)
    if entry.closing_boundary:
        messages.error(request, "Year-end closing transactions cannot be deleted.")
        return redirect("transaction_detail", entry_id=entry.id)
    if entry.transfer_id and entry.transfer.is_foreign:
        messages.error(request, "Accepted foreign transfers cannot be deleted.")
        return redirect("transaction_detail", entry_id=entry.id)
    if ProjectFunding.objects.filter(source_transaction=entry).exists():
        messages.error(request, "Project funding transactions cannot be deleted independently.")
        return redirect("transaction_detail", entry_id=entry.id)
    key = entry.transfer.public_id if entry.transfer_id else entry.public_id
    TransactionAttachment.objects.filter(user=request.user, transaction_key=key).delete()
    if entry.transfer_id:
        entry.transfer.delete()
    else:
        entry.delete()
    messages.success(request, "Transaction deleted.")
    return redirect("transaction_list")


@login_required
def attachment_download(request, attachment_id):
    attachment = get_object_or_404(
        TransactionAttachment, id=attachment_id, user=request.user
    )
    response = HttpResponse(
        bytes(attachment.file_data),
        content_type=safe_response_content_type(attachment.mime_type),
    )
    response["Content-Disposition"] = content_disposition_header(
        "attachment", attachment.original_name
    )
    return response


@login_required
@require_POST
def attachment_delete(request, attachment_id):
    attachment = get_object_or_404(
        TransactionAttachment, id=attachment_id, user=request.user
    )
    entry = Transaction.objects.filter(
        user=request.user
    ).filter(
        models.Q(public_id=attachment.transaction_key)
        | models.Q(transfer__public_id=attachment.transaction_key)
    ).first()
    attachment.delete()
    messages.success(request, "Attachment deleted.")
    if entry:
        return redirect("transaction_detail", entry_id=entry.id)
    return redirect("transaction_list")


@login_required
def snapshot_list(request):
    snapshots = FinancialSnapshot.objects.filter(user=request.user).select_related(
        "previous_snapshot"
    )
    templates = FinancialSnapshotTemplate.objects.filter(user=request.user)
    return render(
        request,
        "ledger/snapshot_list.html",
        {"snapshots": snapshots, "templates": templates},
    )


@login_required
def snapshot_create(request):
    template = None
    template_id = request.GET.get("template")
    if template_id:
        template = get_object_or_404(
            FinancialSnapshotTemplate,
            id=template_id,
            user=request.user,
        )
    form = FinancialSnapshotForm(
        request.POST or None,
        user=request.user,
        template=template,
    )
    if request.method == "POST" and form.is_valid():
        try:
            snapshot = capture_financial_snapshot(
                user=request.user,
                name=form.cleaned_data["name"],
                notes=form.cleaned_data["notes"],
                ledger_accounts=form.cleaned_data["ledger_accounts"],
                investment_accounts=form.cleaned_data["investment_accounts"],
                projects=form.cleaned_data["projects"],
            )
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Financial snapshot captured.")
            return redirect("snapshot_detail", snapshot_id=snapshot.id)
    return render(
        request,
        "ledger/snapshot_form.html",
        {"form": form, "title": "Take financial snapshot"},
    )


@login_required
def snapshot_template_create(request):
    form = FinancialSnapshotTemplateForm(request.POST or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Snapshot template created.")
        return redirect("snapshot_list")
    return render(
        request,
        "ledger/snapshot_template_form.html",
        {"form": form, "title": "Create snapshot template"},
    )


@login_required
def snapshot_template_edit(request, template_id):
    template = get_object_or_404(
        FinancialSnapshotTemplate,
        id=template_id,
        user=request.user,
    )
    form = FinancialSnapshotTemplateForm(
        request.POST or None,
        instance=template,
        user=request.user,
    )
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Snapshot template updated.")
        return redirect("snapshot_list")
    return render(
        request,
        "ledger/snapshot_template_form.html",
        {"form": form, "title": "Edit snapshot template", "template": template},
    )


@login_required
@require_POST
def snapshot_template_delete(request, template_id):
    template = get_object_or_404(
        FinancialSnapshotTemplate,
        id=template_id,
        user=request.user,
    )
    template.delete()
    messages.success(request, "Snapshot template deleted.")
    return redirect("snapshot_list")


@login_required
@require_POST
def snapshot_delete(request, snapshot_id):
    snapshot = get_object_or_404(FinancialSnapshot, id=snapshot_id, user=request.user)
    snapshot.delete()
    messages.success(request, "Financial snapshot deleted.")
    return redirect("snapshot_list")


@login_required
def snapshot_detail(request, snapshot_id):
    snapshot = get_object_or_404(
        FinancialSnapshot.objects.select_related("previous_snapshot"),
        id=snapshot_id,
        user=request.user,
    )
    entries = snapshot.entries.all()
    ledger_form = FinancialSnapshotJustificationForm(
        snapshot=snapshot,
        category=FinancialSnapshotJustification.LEDGER,
    )
    investment_form = FinancialSnapshotJustificationForm(
        snapshot=snapshot,
        category=FinancialSnapshotJustification.INVESTMENT,
    )
    return render(
        request,
        "ledger/snapshot_detail.html",
        {
            "snapshot": snapshot,
            "entries": entries,
            "ledger_justifications": snapshot.justifications.filter(
                category=FinancialSnapshotJustification.LEDGER
            ),
            "investment_justifications": snapshot.justifications.filter(
                category=FinancialSnapshotJustification.INVESTMENT
            ),
            "ledger_justification_form": ledger_form,
            "investment_justification_form": investment_form,
        },
    )


@login_required
@require_POST
def snapshot_justification_create(request, snapshot_id, category):
    snapshot = get_object_or_404(
        FinancialSnapshot,
        id=snapshot_id,
        user=request.user,
    )
    if category not in dict(FinancialSnapshotJustification.CATEGORIES):
        raise Http404
    form = FinancialSnapshotJustificationForm(
        request.POST,
        snapshot=snapshot,
        category=category,
    )
    if form.is_valid():
        justification = form.save(commit=False)
        justification.snapshot = snapshot
        justification.category = category
        justification.full_clean()
        justification.save()
        messages.success(request, "Snapshot difference justified.")
        return redirect("snapshot_detail", snapshot_id=snapshot.id)
    if not snapshot.previous_snapshot:
        messages.error(request, "A previous snapshot is required to justify a difference.")
    entries = snapshot.entries.all()
    ledger_form = form if category == FinancialSnapshotJustification.LEDGER else FinancialSnapshotJustificationForm(
        snapshot=snapshot, category=FinancialSnapshotJustification.LEDGER
    )
    investment_form = form if category == FinancialSnapshotJustification.INVESTMENT else FinancialSnapshotJustificationForm(
        snapshot=snapshot, category=FinancialSnapshotJustification.INVESTMENT
    )
    return render(
        request,
        "ledger/snapshot_detail.html",
        {
            "snapshot": snapshot,
            "entries": entries,
            "ledger_justifications": snapshot.justifications.filter(
                category=FinancialSnapshotJustification.LEDGER
            ),
            "investment_justifications": snapshot.justifications.filter(
                category=FinancialSnapshotJustification.INVESTMENT
            ),
            "ledger_justification_form": ledger_form,
            "investment_justification_form": investment_form,
        },
    )


@login_required
def snapshot_export(request, snapshot_id):
    snapshot = get_object_or_404(
        FinancialSnapshot,
        id=snapshot_id,
        user=request.user,
    )
    captured_at = timezone.localtime(snapshot.captured_at)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = content_disposition_header(
        "attachment", f"snapshot-{captured_at:%Y%m%d-%H%M%S}.csv"
    )
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow(
        (
            "Snapshot",
            "Captured at",
            "Category",
            "Parent",
            "Name",
            "Reference",
            "Account type",
            "Status",
            "Current value",
            "Previous value",
            "Difference",
            "Net contribution",
            "Total payouts",
            "Simple return",
        )
    )
    for entry in snapshot.entries.all():
        writer.writerow(
            (
                snapshot.name,
                captured_at,
                entry.get_category_display(),
                entry.parent_name,
                entry.name,
                entry.reference,
                entry.account_type,
                entry.status,
                entry.current_value,
                entry.previous_value if entry.previous_value is not None else "",
                entry.difference if entry.difference is not None else "",
                entry.net_contribution,
                entry.total_payouts,
                entry.simple_return,
            )
        )
    summary_values = (
        ("Ledger net value", snapshot.ledger_net_value, snapshot.previous_snapshot.ledger_net_value if snapshot.previous_snapshot else None),
        ("Investment value", snapshot.investment_value, snapshot.previous_snapshot.investment_value if snapshot.previous_snapshot else None),
        ("Project value", snapshot.project_value, snapshot.previous_snapshot.project_value if snapshot.previous_snapshot else None),
        ("Net position", snapshot.net_position, snapshot.previous_snapshot.net_position if snapshot.previous_snapshot else None),
    )
    for name, current_value, previous_value in summary_values:
        writer.writerow(
            (
                snapshot.name,
                captured_at,
                "Summary",
                "",
                name,
                "",
                "",
                "",
                current_value,
                previous_value if previous_value is not None else "",
                current_value - previous_value if previous_value is not None else "",
                current_value,
                "",
                "",
            )
        )
    return response


@login_required
def reports(request):
    preference = ensure_user_setup(request.user)
    accounts = Account.objects.filter(user=request.user).select_related("owner", "group")
    return render(
        request,
        "ledger/reports.html",
        {"accounts": accounts, "summary": ledger_summary(request.user), "preference": preference},
    )


@login_required
def transactions_export(request):
    filters = TransactionFilterForm(request.GET or None, user=request.user)
    values = filters.cleaned_data if filters.is_valid() else {}
    rows = filtered_transactions(request.user, values)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="transactions.csv"'
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow((
        "Transaction ID", "Date and time", "Type", "Amount", "Fee", "Narration",
        "Label", "Account", "Account number", "Owner", "Group", "Counterparty user", "Counterparty account", "Transfer ID",
    ))
    for entry in rows:
        counterparty_user = ""
        counterparty_account = ""
        if entry.transfer:
            counterparty = (
                entry.transfer.destination_account
                if entry.account_id == entry.transfer.source_account_id
                else entry.transfer.source_account
            )
            if entry.transfer.is_foreign:
                counterparty_user = counterparty.user.username
            counterparty_account = f"{counterparty.account_code} - {counterparty.name}"
        writer.writerow((
            entry.transfer.public_id if entry.transfer_id and not entry.transfer.is_foreign else entry.public_id,
            timezone.localtime(entry.occurred_at).isoformat(timespec="seconds"),
            "Year-end closing" if entry.closing_boundary else (("Inter-user transfer" if entry.transfer.is_foreign else "Local transfer") if entry.transfer else entry.display_kind),
            entry.amount,
            entry.transfer.fee if entry.transfer_id and not entry.transfer.is_foreign else entry.fee,
            entry.narration,
            entry.label,
            entry.account.name,
            entry.account.account_code,
            entry.account.owner.name if entry.account.owner else "",
            entry.account.group.name if entry.account.group else "",
            counterparty_user,
            counterparty_account,
            entry.transfer.public_id if entry.transfer_id else "",
        ))
    return response


@login_required
def balances_export(request):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="account-balances.csv"'
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow((
        "Account number", "Account name", "Account type", "Owner", "Group",
        "Opening balance", "Current balance", "Status",
    ))
    for account in Account.objects.filter(user=request.user).select_related("owner", "group"):
        writer.writerow((
            account.account_code,
            account.name,
            account.account_type,
            account.owner.name if account.owner else "",
            account.group.name if account.group else "",
            account.opening_balance,
            account.current_balance,
            "Active" if account.active else "Archived",
        ))
    return response


@login_required
def profile_settings(request):
    preference = ensure_user_setup(request.user)
    form = ProfileForm(
        request.POST or None,
        request.FILES or None,
        user=request.user,
        preference=preference,
    )
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Profile updated.")
        return redirect("profile_settings")
    return render(
        request,
        "ledger/profile.html",
        {"form": form, "preference": preference},
    )


@login_required
def profile_avatar(request):
    preference = ensure_user_setup(request.user)
    if not preference.avatar_data:
        return HttpResponse(status=404)
    return HttpResponse(
        bytes(preference.avatar_data),
        content_type=safe_response_content_type(preference.avatar_mime_type),
        headers={"Cache-Control": "private, max-age=3600"},
    )


class ProfilePasswordChangeView(LoginRequiredMixin, PasswordChangeView):
    template_name = "registration/password_change.html"
    success_url = reverse_lazy("profile_settings")

    def form_valid(self, form):
        messages.success(self.request, "Password changed.")
        return super().form_valid(form)


@login_required
def preferences(request):
    preference = ensure_user_setup(request.user)
    old_settings = (
        preference.year_end_month, preference.year_end_day, preference.year_end_timezone
    )
    form = PreferenceForm(request.POST or None, instance=preference)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            updated = form.save()
            new_settings = (
                updated.year_end_month, updated.year_end_day, updated.year_end_timezone
            )
            if old_settings != new_settings:
                reschedule_year_ends(updated)
        messages.success(request, "Settings saved.")
        return redirect("preferences")
    restore_form = AccountBackupRestoreForm(user=request.user)
    return render(
        request,
        "ledger/settings.html",
        {"form": form, "restore_form": restore_form},
    )


@login_required
def account_backup_download(request):
    try:
        data = create_account_backup(request.user)
    except ValidationError as error:
        for message in error.messages:
            messages.error(request, message)
        return redirect("preferences")
    filename = f"pledger-{slugify(request.user.username) or 'account'}.pledger.zip"
    response = HttpResponse(data, content_type="application/zip")
    response["Content-Disposition"] = content_disposition_header(
        True, filename
    )
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_POST
def account_backup_restore(request):
    form = AccountBackupRestoreForm(
        request.POST, request.FILES, user=request.user
    )
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect("preferences")
    try:
        result = restore_account_backup(
            user=request.user,
            uploaded_file=form.cleaned_data["backup"],
        )
    except ValidationError as error:
        for message in error.messages:
            messages.error(request, message)
        return redirect("preferences")
    messages.success(
        request,
        f"Account restored successfully ({result['record_count']} records).",
    )
    return redirect("preferences")
