import csv
from datetime import timedelta
from decimal import Decimal
import hashlib
import hmac
from itertools import zip_longest
import secrets
import uuid

from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import PasswordChangeView
from django.urls import reverse, reverse_lazy
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Sum
from django.http import Http404, HttpResponse, HttpResponseBase, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.cache import patch_cache_control
from django.utils.http import content_disposition_header
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from .backups import create_account_backup, restore_account_backup
from .api_keys import create_api_key
from .forms import (
    AccountForm,
    AccountBackupRestoreForm,
    AccountViewGrantForm,
    AccountShareForm,
    ApiKeyForm,
    AttachmentForm,
    ContactRequestForm,
    MessageForm,
    FinancialRequestForm,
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
    ProjectTransactionBreakdownForm,
    ProjectMembershipForm,
    ProjectMessageForm,
    ProjectRequestForm,
    RegistrationForm,
    TransactionBreakdownForm,
    TransactionBreakdownInlineFormSetFactory,
    TransactionFilterForm,
    TransactionForm,
    TransferForm,
)
from .models import (
    Account,
    AccountShare,
    AccountGroup,
    AccountOwner,
    AccountViewGrant,
    Contact,
    ChatAttachment,
    Conversation,
    FinancialRequest,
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
    ProjectTransactionAttachment,
    ProjectTransactionBreakdown,
    ProjectMembership,
    ProjectConversation,
    ProjectChatAttachment,
    ProjectMessage,
    ProjectRequest,
    Transaction,
    TransactionAttachment,
    TransactionBreakdown,
    Transfer,
    UserApiKey,
)
from .services import (
    add_attachment,
    active_shared_account_ids,
    attachment_content_type,
    capture_financial_snapshot,
    add_project_attachment,
    create_transaction,
    create_transfer,
    decompress_attachment_data,
    attachment_disposition_is_inline,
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
    reverse_project_entry,
    safe_response_content_type,
    update_transaction,
    update_local_transfer,
    close_account,
    block_contact,
    cancel_contact_request,
    remove_contact,
    request_contact,
    respond_to_contact,
    get_or_create_conversation,
    mark_conversation_read,
    send_message,
    serialize_message,
    share_account,
    revoke_account_share,
    create_financial_request,
    review_financial_request,
    active_project_ids,
    can_access_project,
    add_project_member,
    revoke_project_member,
    send_project_message,
    create_project_request,
    review_project_request,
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
    return render(
        request,
        "ledger/dashboard.html",
        {
            "summary": ledger_summary(request.user),
            "recent": recent,
            "preference": preference,
        },
    )


@login_required
def contact_list(request):
    form = ContactRequestForm(request.POST or None, user=request.user)
    if request.method == "POST":
        if form.is_valid():
            try:
                request_contact(user=request.user, recipient=form.recipient)
            except ValidationError as error:
                form.add_error("username", error)
            else:
                messages.success(
                    request,
                    f"Contact request sent to {form.recipient.username}.",
                )
                return redirect("contact_list")

    contacts = Contact.objects.filter(
        models.Q(user_a=request.user) | models.Q(user_b=request.user)
    ).select_related("requester", "user_a", "user_b", "blocked_by")
    accepted = []
    incoming = []
    outgoing = []
    blocked = []
    for contact in contacts:
        if contact.status == Contact.ACCEPTED:
            accepted.append(contact)
        elif contact.status == Contact.PENDING:
            if contact.requester_id == request.user.pk:
                outgoing.append(contact)
            else:
                incoming.append(contact)
        elif contact.status == Contact.BLOCKED:
            blocked.append(contact)
    return render(
        request,
        "ledger/contact_list.html",
        {
            "form": form,
            "accepted_contacts": accepted,
            "incoming_requests": incoming,
            "outgoing_requests": outgoing,
            "blocked_contacts": blocked,
        },
    )


@login_required
@require_POST
def contact_respond(request, contact_id, action):
    if action not in ("accept", "reject"):
        raise Http404
    contact = get_object_or_404(
        Contact.objects.filter(
            models.Q(user_a=request.user) | models.Q(user_b=request.user)
        ),
        pk=contact_id,
    )
    try:
        respond_to_contact(contact=contact, user=request.user, accept=action == "accept")
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(
            request,
            "Contact request accepted."
            if action == "accept"
            else "Contact request rejected.",
        )
    return redirect("contact_list")


@login_required
@require_POST
def contact_remove(request, contact_id):
    contact = get_object_or_404(
        Contact.objects.filter(
            models.Q(user_a=request.user) | models.Q(user_b=request.user)
        ),
        pk=contact_id,
    )
    try:
        remove_contact(contact=contact, user=request.user)
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(request, "Contact removed.")
    return redirect("contact_list")


@login_required
@require_POST
def contact_cancel(request, contact_id):
    contact = get_object_or_404(
        Contact.objects.filter(requester=request.user),
        pk=contact_id,
    )
    try:
        cancel_contact_request(contact=contact, user=request.user)
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(request, "Contact request cancelled.")
    return redirect("contact_list")


@login_required
@require_POST
def contact_block(request, contact_id):
    contact = get_object_or_404(
        Contact.objects.filter(
            models.Q(user_a=request.user) | models.Q(user_b=request.user)
        ),
        pk=contact_id,
    )
    try:
        block_contact(contact=contact, user=request.user)
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(request, "Contact blocked.")
    return redirect("contact_list")


@login_required
def conversation_list(request):
    conversations = (
        Conversation.objects.filter(
            models.Q(contact__user_a=request.user)
            | models.Q(contact__user_b=request.user),
            contact__status=Contact.ACCEPTED,
        )
        .select_related("contact__user_a", "contact__user_b")
        .order_by("-last_message_at", "-id")
    )
    rows = []
    for conversation in conversations:
        latest = conversation.messages.select_related("sender").last()
        unread_count = conversation.messages.filter(read_at__isnull=True).exclude(
            sender=request.user
        ).count()
        rows.append(
            {
                "conversation": conversation,
                "other_user": conversation.other_user(request.user),
                "latest": latest,
                "unread_count": unread_count,
            }
        )
    return render(
        request,
        "ledger/conversation_list.html",
        {"conversation_rows": rows},
    )


@login_required
def conversation_start(request, contact_id):
    contact = get_object_or_404(
        Contact.objects.filter(
            models.Q(user_a=request.user) | models.Q(user_b=request.user)
        ),
        pk=contact_id,
        status=Contact.ACCEPTED,
    )
    try:
        conversation = get_or_create_conversation(contact=contact, user=request.user)
    except ValidationError as error:
        messages.error(request, error.messages[0])
        return redirect("contact_list")
    return redirect("conversation_detail", conversation_id=conversation.id)


@login_required
def conversation_detail(request, conversation_id):
    conversation = get_object_or_404(
        Conversation.objects.select_related("contact__user_a", "contact__user_b").filter(
            models.Q(contact__user_a=request.user)
            | models.Q(contact__user_b=request.user)
        ),
        pk=conversation_id,
    )
    if conversation.contact.status != Contact.ACCEPTED:
        raise Http404

    is_financial_request = (
        request.method == "POST"
        and request.POST.get("action") == "financial_request"
    )
    form = MessageForm(
        request.POST if request.method == "POST" and not is_financial_request else None,
        initial={"client_id": uuid.uuid4().hex},
    )
    financial_request_form = FinancialRequestForm(
        request.POST if is_financial_request else None,
        request.FILES if is_financial_request else None,
        user=request.user,
        conversation=conversation,
        initial={"client_id": uuid.uuid4().hex},
    )
    if request.method == "POST" and is_financial_request:
        if financial_request_form.is_valid():
            try:
                financial_request = create_financial_request(
                    conversation=conversation,
                    sender=request.user,
                    request_type=financial_request_form.cleaned_data["request_type"],
                    account=financial_request_form.cleaned_data["account"],
                    target_transaction=financial_request_form.target_transaction,
                    description=financial_request_form.cleaned_data["description"],
                    amount=financial_request_form.cleaned_data["amount"],
                    uploaded_file=financial_request_form.cleaned_data["attachment"],
                    client_id=financial_request_form.cleaned_data["client_id"],
                )
            except ValidationError as error:
                financial_request_form.add_error(None, error)
            else:
                messages.success(request, "Financial request sent for owner review.")
                return redirect(
                    f"{reverse('conversation_detail', args=(conversation.id,))}"
                    f"#message-{financial_request.message_id}"
                )
    elif request.method == "POST":
        if form.is_valid():
            try:
                message, created = send_message(
                    conversation=conversation,
                    user=request.user,
                    body=form.cleaned_data["body"],
                    client_id=form.cleaned_data["client_id"],
                )
            except ValidationError as error:
                form.add_error("body", error)
            else:
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return JsonResponse(
                        {
                            "created": created,
                            "message": serialize_message(message),
                        },
                        status=201 if created else 200,
                    )
                if not created:
                    messages.info(request, "That message was already sent.")
                return redirect(
                    f"{reverse('conversation_detail', args=(conversation.id,))}"
                    f"#message-{message.id}"
                )
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({"errors": form.errors.get_json_data()}, status=400)

    messages_qs = (
        conversation.messages.select_related(
            "sender",
            "financial_request__account",
            "financial_request__transaction",
            "financial_request__attachment",
            "financial_request__reviewed_by",
        )
        .order_by("-created_at", "-id")[:100]
    )
    history = list(reversed(messages_qs))
    mark_conversation_read(conversation=conversation, user=request.user)
    return render(
        request,
        "ledger/conversation_detail.html",
        {
            "conversation": conversation,
            "other_user": conversation.other_user(request.user),
            "chat_messages": history,
            "form": form,
            "financial_request_form": financial_request_form,
        },
    )


@login_required
@require_POST
def financial_request_review(request, financial_request_id, action):
    if action not in ("accept", "reject"):
        raise Http404
    financial_request = get_object_or_404(
        FinancialRequest.objects.select_related(
            "account",
            "message__conversation__contact",
        ).filter(
            models.Q(account__user=request.user)
            | models.Q(
                request_type=FinancialRequest.VALIDATION,
                account__collaborator_shares__user=request.user,
                account__collaborator_shares__revoked_at__isnull=True,
            )
        ).distinct(),
        pk=financial_request_id,
    )
    try:
        review_financial_request(
            financial_request=financial_request,
            owner=request.user,
            accept=action == "accept",
            reason=request.POST.get("reason", ""),
        )
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(
            request,
            "Financial request accepted."
            if action == "accept"
            else "Financial request rejected.",
        )
    return redirect(
        f"{reverse('conversation_detail', args=(financial_request.message.conversation_id,))}"
        f"#message-{financial_request.message_id}"
    )


@login_required
def chat_attachment_download(request, attachment_id):
    attachment = get_object_or_404(
        ChatAttachment.objects.select_related(
            "conversation__contact"
        ).filter(
            models.Q(conversation__contact__user_a=request.user)
            | models.Q(conversation__contact__user_b=request.user),
            conversation__contact__status=Contact.ACCEPTED,
        ),
        pk=attachment_id,
    )
    content_type = attachment_content_type(attachment.original_name)
    response = HttpResponse(
        decompress_attachment_data(attachment.file_data),
        content_type=content_type,
    )
    response["Content-Disposition"] = content_disposition_header(
        not attachment_disposition_is_inline(content_type),
        attachment.original_name,
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
def conversation_messages_after(request, conversation_id):
    conversation = get_object_or_404(
        Conversation.objects.select_related("contact").filter(
            models.Q(contact__user_a=request.user)
            | models.Q(contact__user_b=request.user),
            contact__status=Contact.ACCEPTED,
        ),
        pk=conversation_id,
    )
    try:
        after_id = int(request.GET.get("after", "0"))
    except ValueError:
        return JsonResponse({"error": "after must be an integer."}, status=400)
    if after_id < 0:
        return JsonResponse({"error": "after must be non-negative."}, status=400)
    message_rows = (
        conversation.messages.filter(pk__gt=after_id)
        .order_by("id")[:100]
    )
    mark_conversation_read(conversation=conversation, user=request.user)
    return JsonResponse(
        {
            "messages": [serialize_message(message) for message in message_rows],
        }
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
    shared_projects = Project.objects.filter(
        pk__in=active_project_ids(request.user)
    )
    if status == "archived":
        shared_projects = shared_projects.filter(active=False)
    elif status == "active":
        shared_projects = shared_projects.filter(active=True)
    return render(
        request,
        "ledger/project_list.html",
        {
            "projects": projects,
            "shared_projects": shared_projects.select_related("user"),
            "active_status": status,
        },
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
    project = get_object_or_404(
        Project.objects.filter(
            models.Q(user=request.user)
            | models.Q(pk__in=active_project_ids(request.user))
        ),
        id=project_id,
    )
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
            "is_shared_project": project.user_id != request.user.id,
            "membership_form": (
                ProjectMembershipForm(project=project, user=request.user)
                if project.user_id == request.user.id
                else None
            ),
            "project_memberships": project.memberships.select_related("user"),
        },
    )


@login_required
@require_POST
def project_member_add(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    form = ProjectMembershipForm(
        request.POST,
        project=project,
        user=request.user,
    )
    if form.is_valid():
        try:
            add_project_member(
                project=project,
                contact=form.cleaned_data["contact"],
                owner=request.user,
            )
        except ValidationError as error:
            messages.error(request, error.messages[0])
        else:
            messages.success(request, "Project member added.")
    return redirect("project_detail", project_id=project.id)


@login_required
@require_POST
def project_member_revoke(request, project_id, membership_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    membership = get_object_or_404(
        ProjectMembership,
        id=membership_id,
        project=project,
    )
    revoke_project_member(
        project=project,
        membership=membership,
        owner=request.user,
    )
    messages.success(request, "Project membership revoked.")
    return redirect("project_detail", project_id=project.id)


@login_required
def project_chat(request, project_id):
    project = get_object_or_404(
        Project,
        id=project_id,
    )
    if not can_access_project(project, request.user):
        raise Http404
    conversation, _ = ProjectConversation.objects.get_or_create(project=project)
    request_submission = (
        request.method == "POST"
        and request.POST.get("action") == "project_request"
    )
    message_form = ProjectMessageForm(
        request.POST if request.method == "POST" and not request_submission else None,
        initial={"client_id": uuid.uuid4().hex},
    )
    proposal_form = ProjectRequestForm(
        request.POST if request_submission else None,
        request.FILES if request_submission else None,
        project=project,
        initial={"client_id": uuid.uuid4().hex},
    )
    if request_submission and proposal_form.is_valid():
        try:
            project_request = create_project_request(
                conversation=conversation,
                sender=request.user,
                request_type=proposal_form.cleaned_data["request_type"],
                client_id=proposal_form.cleaned_data["client_id"],
                target=proposal_form.target,
                amount=proposal_form.cleaned_data["amount"],
                narration=proposal_form.cleaned_data["narration"],
                source_account=proposal_form.cleaned_data["source_account"],
                destination_account=proposal_form.cleaned_data["destination_account"],
                uploaded_file=proposal_form.cleaned_data["attachment"],
            )
        except ValidationError as error:
            proposal_form.add_error(None, error)
        else:
            return redirect(
                f"{reverse('project_chat', args=(project.id,))}"
                f"#project-message-{project_request.message_id}"
            )
    elif request.method == "POST" and message_form.is_valid():
        try:
            message, _ = send_project_message(
                conversation=conversation,
                sender=request.user,
                body=message_form.cleaned_data["body"],
                client_id=message_form.cleaned_data["client_id"],
            )
        except ValidationError as error:
            message_form.add_error("body", error)
        else:
            return redirect(
                f"{reverse('project_chat', args=(project.id,))}"
                f"#project-message-{message.id}"
            )
    chat_messages = conversation.messages.select_related(
        "sender",
        "project_request__reviewed_by",
        "project_request__funding",
        "project_request__entry",
        "project_request__attachment",
    ).order_by("-id")[:100]
    return render(
        request,
        "ledger/project_chat.html",
        {
            "project": project,
            "conversation": conversation,
            "chat_messages": list(reversed(chat_messages)),
            "message_form": message_form,
            "proposal_form": proposal_form,
            "project_transactions": list(project.entries.all())
            + list(project.fundings.all()),
            "members": project.memberships.filter(
                revoked_at__isnull=True
            ).select_related("user"),
        },
    )


@login_required
@require_POST
def project_request_review(request, request_id, action):
    if action not in ("accept", "reject"):
        raise Http404
    project_request = get_object_or_404(
        ProjectRequest.objects.select_related(
            "message__conversation__project"
        ),
        id=request_id,
        message__conversation__project__user=request.user,
    )
    try:
        review_project_request(
            project_request=project_request,
            owner=request.user,
            accept=action == "accept",
            reason=request.POST.get("reason", ""),
        )
    except ValidationError as error:
        messages.error(request, error.messages[0])
    return redirect(
        "project_chat",
        project_id=project_request.message.conversation.project_id,
    )


@login_required
def project_chat_attachment_download(request, project_id, attachment_id):
    attachment = get_object_or_404(
        ProjectChatAttachment.objects.select_related("conversation__project"),
        id=attachment_id,
        conversation__project_id=project_id,
    )
    if not can_access_project(attachment.conversation.project, request.user):
        raise Http404
    content_type = attachment_content_type(attachment.original_name)
    response = HttpResponse(
        decompress_attachment_data(attachment.file_data),
        content_type=content_type,
    )
    response["Content-Disposition"] = content_disposition_header(
        not attachment_disposition_is_inline(content_type),
        attachment.original_name,
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
@require_POST
def project_breakdown_delete(
    request, project_id, transaction_kind, transaction_id, breakdown_id
):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    filter_kwargs = (
        {"funding_id": transaction_id}
        if transaction_kind == "funding"
        else {"entry_id": transaction_id}
    )
    breakdown = get_object_or_404(
        ProjectTransactionBreakdown,
        id=breakdown_id,
        **filter_kwargs,
    )
    target = breakdown.funding or breakdown.entry
    if target.project_id != project.id:
        raise Http404
    breakdown.delete()
    messages.success(request, "Project subtransaction deleted.")
    if transaction_kind == "funding":
        return redirect(
            "project_funding_detail",
            project_id=project.id,
            funding_id=transaction_id,
        )
    return redirect(
        "project_entry_detail",
        project_id=project.id,
        entry_id=transaction_id,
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


def _project_transaction_context(request, project, transaction, transaction_kind):
    breakdowns = transaction.breakdowns.all()
    breakdown_total = (
        breakdowns.aggregate(total=Sum("amount"))["total"] or Decimal("0")
    )
    attachment_form = AttachmentForm(
        request.POST if request.POST.get("action") == "upload_attachment" else None,
        request.FILES if request.POST.get("action") == "upload_attachment" else None,
    )
    breakdown_form = ProjectTransactionBreakdownForm(
        request.POST if request.POST.get("action") == "add_breakdown" else None,
        transaction=transaction,
    )
    if request.method == "POST":
        if request.POST.get("action") == "upload_attachment":
            if attachment_form.is_valid():
                try:
                    add_project_attachment(
                        project=project,
                        user=request.user,
                        uploaded_file=attachment_form.cleaned_data["attachment"],
                        funding=transaction if transaction_kind == "funding" else None,
                        entry=transaction if transaction_kind == "entry" else None,
                    )
                except ValidationError as error:
                    attachment_form.add_error("attachment", error)
                else:
                    messages.success(request, "Attachment uploaded.")
                    if transaction_kind == "funding":
                        return redirect(
                            "project_funding_detail",
                            project_id=project.id,
                            funding_id=transaction.id,
                        )
                    return redirect(
                        "project_entry_detail",
                        project_id=project.id,
                        entry_id=transaction.id,
                    )
        elif request.POST.get("action") == "add_breakdown":
            if breakdown_total >= transaction.amount:
                breakdown_form.add_error(
                    None,
                    "The full project transaction amount is already allocated.",
                )
            elif breakdown_form.is_valid():
                breakdown = breakdown_form.save(commit=False)
                if transaction_kind == "funding":
                    breakdown.funding = transaction
                else:
                    breakdown.entry = transaction
                breakdown.save()
                messages.success(request, "Subtransaction added.")
                if transaction_kind == "funding":
                    return redirect(
                        "project_funding_detail",
                        project_id=project.id,
                        funding_id=transaction.id,
                    )
                return redirect(
                    "project_entry_detail",
                    project_id=project.id,
                    entry_id=transaction.id,
                )
    return {
        "project": project,
        "transaction": transaction,
        "transaction_kind": transaction_kind,
        "breakdowns": breakdowns,
        "breakdown_total": breakdown_total,
        "breakdown_remaining": transaction.amount - breakdown_total,
        "breakdown_form": breakdown_form,
        "attachment_form": attachment_form,
        "attachments": transaction.attachments.all(),
        "is_shared_project": project.user_id != request.user.id,
    }


@login_required
def project_funding_detail(request, project_id, funding_id):
    project = get_object_or_404(Project, id=project_id)
    if not can_access_project(project, request.user):
        raise Http404
    if project.user_id != request.user.id and request.method != "GET":
        raise Http404
    funding = get_object_or_404(ProjectFunding, id=funding_id, project=project)
    context = _project_transaction_context(request, project, funding, "funding")
    if isinstance(context, HttpResponseBase):
        return context
    return render(request, "ledger/project_transaction_detail.html", context)


@login_required
def project_entry_detail(request, project_id, entry_id):
    project = get_object_or_404(Project, id=project_id)
    if not can_access_project(project, request.user):
        raise Http404
    if project.user_id != request.user.id and request.method != "GET":
        raise Http404
    entry = get_object_or_404(ProjectEntry, id=entry_id, project=project)
    context = _project_transaction_context(request, project, entry, "entry")
    if isinstance(context, HttpResponseBase):
        return context
    return render(request, "ledger/project_transaction_detail.html", context)


@login_required
def project_attachment_download(request, project_id, attachment_id):
    attachment = get_object_or_404(
        ProjectTransactionAttachment.objects.select_related("project"),
        id=attachment_id,
        project_id=project_id,
    )
    if not can_access_project(attachment.project, request.user):
        raise Http404
    content_type = attachment_content_type(attachment.original_name)
    response = HttpResponse(
        decompress_attachment_data(attachment.file_data),
        content_type=content_type,
    )
    response["Content-Disposition"] = content_disposition_header(
        not attachment_disposition_is_inline(content_type),
        attachment.original_name,
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_POST
def project_attachment_delete(request, project_id, attachment_id):
    attachment = get_object_or_404(
        ProjectTransactionAttachment,
        id=attachment_id,
        project_id=project_id,
        project__user=request.user,
    )
    attachment.delete()
    messages.success(request, "Project attachment deleted.")
    return redirect("project_detail", project_id=project_id)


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
@require_POST
def project_delete(request, project_id):
    project = get_object_or_404(
        Project,
        id=project_id,
        user=request.user,
        active=False,
    )
    with transaction.atomic():
        ProjectEntry.objects.filter(project=project).delete()
        ProjectFunding.objects.filter(project=project).delete()
        project.delete()
    messages.success(request, "Archived project deleted.")
    return redirect(f"{reverse('project_list')}?status=archived")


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
    shared_accounts = Account.objects.filter(
        pk__in=active_shared_account_ids(request.user)
    ).select_related("owner", "group", "user")
    if status == "archived":
        accounts = accounts.filter(active=False, closed_at__isnull=True)
    elif status == "closed":
        accounts = accounts.filter(closed_at__isnull=False)
        shared_accounts = shared_accounts.filter(closed_at__isnull=False)
    elif status != "all":
        status = "active"
        accounts = accounts.filter(active=True, closed_at__isnull=True)
        shared_accounts = shared_accounts.filter(active=True, closed_at__isnull=True)
    if status == "archived":
        shared_accounts = shared_accounts.filter(active=False, closed_at__isnull=True)
    search = request.GET.get("search", "").strip()
    if search:
        accounts = accounts.filter(
            models.Q(account_code__icontains=search)
            | models.Q(name__icontains=search)
            | models.Q(owner__name__icontains=search)
            | models.Q(group__name__icontains=search)
        )
        shared_accounts = shared_accounts.filter(
            models.Q(account_code__icontains=search)
            | models.Q(name__icontains=search)
            | models.Q(owner__name__icontains=search)
            | models.Q(group__name__icontains=search)
        )
    accounts = accounts.order_by(
        models.Case(
            models.When(account_type=Account.LIABILITY, then=0),
            models.When(account_type=Account.ENTITY, then=1),
            models.When(account_type=Account.PROXY, then=2),
            default=3,
            output_field=models.IntegerField(),
        ),
        "account_code",
    )
    return render(
        request,
        "ledger/account_list.html",
        {
            "accounts": accounts,
            "shared_accounts": shared_accounts.order_by("user__username", "account_code"),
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
    account = get_object_or_404(
        Account.objects.filter(
            models.Q(user=request.user)
            | models.Q(pk__in=active_shared_account_ids(request.user))
        ),
        id=account_id,
    )
    deposits, withdrawals = account_ledger_rows(account)
    return render(request, "ledger/account_detail.html", {
        "account": account,
        "deposits": deposits,
        "withdrawals": withdrawals,
        "is_shared_account": account.user_id != request.user.id,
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
                csv_text(entry.transfer.public_id if entry.transfer_id else entry.public_id),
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
    if account.is_closed:
        messages.error(request, "Closed accounts are read-only.")
        return redirect("account_detail", account_id=account.id)
    form = AccountForm(request.POST or None, instance=account, user=request.user)
    if request.method == "POST" and not account.active:
        messages.error(request, "Unarchive the account before editing it.")
        return redirect("account_edit", account_id=account.id)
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
        {
            "form": form,
            "title": "Edit account",
            "account": account,
            "share_form": AccountViewGrantForm(),
            "view_grants": account.view_grants.all(),
            "account_share_form": AccountShareForm(user=request.user, account=account),
            "account_shares": account.collaborator_shares.select_related("user"),
        },
    )


def view_token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def view_cookie_name(access_id):
    return f"pledger_view_{access_id.hex}"


def secure_shared_response(response):
    patch_cache_control(response, private=True, no_store=True, must_revalidate=True)
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


def shared_view_unavailable(request, *, suspicious=False, grant=None):
    response = render(
        request,
        "ledger/shared_unavailable.html",
        {"suspicious": suspicious},
        status=410,
    )
    if suspicious and grant is not None:
        response.delete_cookie(
            view_cookie_name(grant.access_id),
            path=reverse("account_view_detail", args=(grant.access_id,)),
            samesite="Strict",
        )
        response.headers["Clear-Site-Data"] = '"cache"'
    return secure_shared_response(response)


def shared_access_restricted(request):
    return shared_view_unavailable(request, suspicious=True)


@login_required
@require_POST
def account_view_grant_create(request, account_id):
    account = get_object_or_404(
        Account,
        id=account_id,
        user=request.user,
        closed_at__isnull=True,
    )
    form = AccountViewGrantForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Choose a valid view access duration.")
        return redirect("account_edit", account_id=account.id)

    now = timezone.now()
    invite_token = secrets.token_urlsafe(32)
    access_days = int(form.cleaned_data["access_days"])
    grant = AccountViewGrant.objects.create(
        account=account,
        invite_hash=view_token_hash(invite_token),
        access_days=access_days,
        invite_expires_at=now + timedelta(minutes=10),
        access_expires_at=now + timedelta(days=access_days, minutes=10),
    )
    share_url = request.build_absolute_uri(
        reverse("account_view_invite", args=(invite_token,))
    )
    account_form = AccountForm(instance=account, user=request.user)
    response = render(
        request,
        "ledger/form.html",
        {
            "form": account_form,
            "title": "Edit account",
            "account": account,
            "share_form": form,
            "view_grants": account.view_grants.all(),
            "new_share_url": share_url,
            "new_share_access_days": grant.access_days,
            "account_share_form": AccountShareForm(user=request.user, account=account),
            "account_shares": account.collaborator_shares.select_related("user"),
        },
    )
    return secure_shared_response(response)


@login_required
@require_POST
def account_view_grant_revoke(request, account_id, grant_id):
    grant = get_object_or_404(
        AccountViewGrant,
        id=grant_id,
        account_id=account_id,
        account__user=request.user,
    )
    if not grant.revoked_at:
        grant.revoked_at = timezone.now()
        grant.revocation_reason = AccountViewGrant.REVOKED_OWNER
        grant.save(update_fields=("revoked_at", "revocation_reason"))
        messages.success(request, "View-only access revoked.")
    return redirect("account_edit", account_id=account_id)


@login_required
@require_POST
def account_share_create(request, account_id):
    account = get_object_or_404(Account, id=account_id, user=request.user)
    form = AccountShareForm(
        request.POST,
        user=request.user,
        account=account,
    )
    if form.is_valid():
        try:
            share_account(
                account=account,
                contact=form.cleaned_data["contact"],
                owner=request.user,
            )
        except ValidationError as error:
            messages.error(request, "; ".join(error.messages))
        else:
            messages.success(request, "Account shared with your contact.")
    else:
        messages.error(request, "Choose a connected contact.")
    return redirect("account_edit", account_id=account.id)


@login_required
@require_POST
def account_share_revoke(request, account_id, share_id):
    share = get_object_or_404(
        AccountShare,
        id=share_id,
        account_id=account_id,
        account__user=request.user,
    )
    try:
        revoke_account_share(share=share, owner=request.user)
    except ValidationError as error:
        messages.error(request, "; ".join(error.messages))
    else:
        messages.success(request, "Account collaboration access revoked.")
    return redirect("account_edit", account_id=account_id)


def account_view_invite(request, token):
    now = timezone.now()
    grant_hash = view_token_hash(token)
    with transaction.atomic():
        grant = (
            AccountViewGrant.objects.select_for_update()
            .select_related("account")
            .filter(invite_hash=grant_hash)
            .first()
        )
        if (
            grant is None
            or grant.revoked_at
            or grant.consumed_at
            or grant.invite_expires_at <= now
        ):
            return shared_view_unavailable(request)

        access_token = secrets.token_urlsafe(32)
        grant.consumed_at = now
        grant.access_hash = view_token_hash(access_token)
        grant.access_expires_at = now + timedelta(days=grant.access_days)
        grant.last_used_at = now
        grant.save(
            update_fields=(
                "consumed_at",
                "access_hash",
                "access_expires_at",
                "last_used_at",
            )
        )

    response = redirect("account_view_detail", access_id=grant.access_id)
    response.set_cookie(
        view_cookie_name(grant.access_id),
        access_token,
        expires=grant.access_expires_at,
        secure=request.is_secure(),
        httponly=True,
        samesite="Strict",
        path=reverse("account_view_detail", args=(grant.access_id,)),
    )
    return secure_shared_response(response)


def authorized_account_view(request, access_id):
    now = timezone.now()
    grant = (
        AccountViewGrant.objects.select_related("account")
        .filter(access_id=access_id)
        .first()
    )
    if grant is None:
        return None
    access_token = request.COOKIES.get(view_cookie_name(grant.access_id), "")
    if (
        grant.revoked_at
        or grant.consumed_at is None
        or grant.access_expires_at <= now
        or not grant.access_hash
        or not hmac.compare_digest(grant.access_hash, view_token_hash(access_token))
    ):
        return None
    AccountViewGrant.objects.filter(pk=grant.pk).update(last_used_at=now)
    return grant


def account_view_detail(request, access_id):
    grant = authorized_account_view(request, access_id)
    if grant is None:
        return shared_view_unavailable(request)
    deposits, withdrawals = account_ledger_rows(grant.account)
    response = render(
        request,
        "ledger/shared_account_detail.html",
        {
            "account": grant.account,
            "grant": grant,
            "access_id": grant.access_id,
            "deposits": deposits,
            "withdrawals": withdrawals,
        },
    )
    return secure_shared_response(response)


def account_view_transaction(request, access_id, entry_id):
    grant = authorized_account_view(request, access_id)
    if grant is None:
        return shared_view_unavailable(request)
    entry = (
        Transaction.objects.select_related("account", "transfer")
        .prefetch_related("breakdowns")
        .filter(
            id=entry_id,
            account=grant.account,
            user=grant.account.user,
        )
        .first()
    )
    if entry is None:
        if not grant.revoked_at:
            grant.revoked_at = timezone.now()
            grant.revocation_reason = AccountViewGrant.REVOKED_SUSPICIOUS
            grant.save(update_fields=("revoked_at", "revocation_reason"))
        return shared_view_unavailable(request, suspicious=True, grant=grant)
    breakdown_entry = (
        entry.transfer.transactions.filter(kind=Transaction.WITHDRAWAL).first()
        if entry.transfer_id and entry.transfer.source_account_id == grant.account_id
        else entry if not entry.transfer_id else None
    )
    breakdowns = list(breakdown_entry.breakdowns.all()) if breakdown_entry else []
    breakdown_total = sum((item.amount for item in breakdowns), Decimal("0"))
    response = render(
        request,
        "ledger/shared_transaction_detail.html",
        {
            "account": grant.account,
            "grant": grant,
            "access_id": grant.access_id,
            "entry": entry,
            "breakdowns": breakdowns,
            "breakdown_total": breakdown_total,
            "breakdown_remaining": entry.amount - breakdown_total,
        },
    )
    return secure_shared_response(response)


@login_required
@require_POST
def account_archive(request, account_id):
    account = get_object_or_404(Account, id=account_id, user=request.user)
    if account.is_closed:
        messages.error(request, "Closed accounts cannot be archived or unarchived.")
        return redirect("account_detail", account_id=account.id)
    elif account.protected and account.active:
        messages.error(request, "The Cash Account cannot be archived.")
    else:
        account.active = not account.active
        account.save(update_fields=("active",))
        messages.success(
            request, "Account unarchived." if account.active else "Account archived."
        )
    return redirect("account_edit", account_id=account.id)


@login_required
@require_POST
def account_close(request, account_id):
    account = get_object_or_404(Account, id=account_id, user=request.user)
    try:
        close_account(account)
    except ValidationError as error:
        messages.error(request, error.messages[0])
    else:
        account.view_grants.filter(revoked_at__isnull=True).update(
            revoked_at=timezone.now(),
            revocation_reason=AccountViewGrant.REVOKED_ACCOUNT_CLOSED,
        )
        messages.success(request, "Account closed permanently.")
    return redirect("account_detail", account_id=account.id)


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
    form = TransferForm(request.POST or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            transfer = create_transfer(user=request.user, **form.cleaned_data)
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


def _subtransaction_entry(entry):
    if not entry.transfer_id:
        return entry
    return entry.transfer.transactions.filter(kind=Transaction.WITHDRAWAL).first()


def _transaction_accounts_accept(entry):
    if entry.transfer_id:
        return (
            entry.transfer.source_account.accepts_transactions
            and entry.transfer.destination_account.accepts_transactions
        )
    return entry.account.accepts_transactions


@login_required
def transaction_edit(request, entry_id):
    entry = get_object_or_404(Transaction, id=entry_id, user=request.user)
    if entry.closing_boundary:
        messages.error(request, "Year-end closing transactions are calculated automatically.")
        return redirect("transaction_detail", entry_id=entry.id)
    if entry.transfer_id:
        transfer = entry.transfer
        if not _transaction_accounts_accept(entry):
            messages.error(request, "Archived or closed transfer accounts cannot be changed.")
            return redirect("transaction_detail", entry_id=entry.id)
        if transfer.user_id != request.user.id:
            messages.error(request, "This transfer cannot be edited.")
            return redirect("transaction_detail", entry_id=entry.id)
        initial = {
            "source_account": transfer.source_account,
            "destination_account": transfer.destination_account,
            "occurred_at": transfer.occurred_at,
            "amount": transfer.amount,
            "fee": transfer.fee,
            "label": transfer.label,
            "narration": transfer.narration,
            "details": transfer.details,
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
    if not _transaction_accounts_accept(entry):
        messages.error(request, f"{entry.account.lifecycle_status} accounts cannot be changed.")
        return redirect("transaction_detail", entry_id=entry.id)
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
        "details": entry.details,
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
        Transaction.objects.select_related(
            "account",
            "account__owner",
            "account__group",
            "transfer",
        ).filter(
            models.Q(user=request.user)
            | models.Q(account_id__in=active_shared_account_ids(request.user))
        ),
        id=entry_id,
    )
    is_shared_transaction = entry.user_id != request.user.id
    if is_shared_transaction and request.method != "GET":
        raise Http404
    key = entry.transfer.public_id if entry.transfer_id else entry.public_id
    project_funding = ProjectFunding.objects.filter(source_transaction=entry).select_related("project").first()
    attachments = TransactionAttachment.objects.filter(user=entry.user, transaction_key=key)
    attachment_form = AttachmentForm(
        request.POST if request.POST.get("action") == "upload_attachment" else None,
        request.FILES if request.POST.get("action") == "upload_attachment" else None,
    )
    breakdown_entry = (
        _subtransaction_entry(entry)
        if not is_shared_transaction
        or entry.transfer_id is None
        or entry.transfer.source_account_id == entry.account_id
        else None
    )
    breakdowns = breakdown_entry.breakdowns.all() if breakdown_entry else []
    breakdown_total = (
        breakdown_entry.breakdowns.aggregate(total=Sum("amount"))["total"] or Decimal("0")
        if breakdown_entry
        else Decimal("0")
    )
    breakdown_remaining = entry.amount - breakdown_total
    can_add_breakdowns = (
        not is_shared_transaction
        and
        breakdown_entry is not None
        and _transaction_accounts_accept(entry)
        and not entry.closing_boundary
        and not project_funding
    )
    breakdown_form = TransactionBreakdownForm(
        request.POST if request.POST.get("action") == "add_breakdown" else None,
        transaction=breakdown_entry,
    )
    if request.method == "POST" and request.POST.get("action") == "add_breakdown":
        if not can_add_breakdowns:
            messages.error(
                request,
                "Subtransactions are not available for this transaction.",
            )
            return redirect("transaction_detail", entry_id=entry.id)
        if breakdown_remaining <= 0:
            breakdown_form.add_error(None, "The full transaction amount is already allocated.")
        elif breakdown_form.is_valid():
            breakdown = breakdown_form.save(commit=False)
            breakdown.transaction = breakdown_entry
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
            "can_modify_transaction": _transaction_accounts_accept(entry),
            "is_shared_transaction": is_shared_transaction,
            "preference": preference,
        },
    )


@login_required
def transaction_breakdown_edit(request, entry_id, breakdown_id):
    entry = get_object_or_404(Transaction, id=entry_id, user=request.user)
    breakdown_entry = _subtransaction_entry(entry)
    breakdown = get_object_or_404(
        TransactionBreakdown,
        id=breakdown_id,
        transaction=breakdown_entry,
    )
    if not _transaction_accounts_accept(entry):
        messages.error(request, "Archived or closed accounts cannot be changed.")
        return redirect("transaction_detail", entry_id=entry.id)
    if (
        entry.closing_boundary
        or ProjectFunding.objects.filter(source_transaction=entry).exists()
    ):
        messages.error(
            request,
            "Subtransactions are not available for this transaction.",
        )
        return redirect("transaction_detail", entry_id=entry.id)
    form = TransactionBreakdownForm(
        request.POST or None,
        instance=breakdown,
        transaction=breakdown_entry,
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
    breakdown_entry = _subtransaction_entry(entry)
    breakdown = get_object_or_404(
        TransactionBreakdown,
        id=breakdown_id,
        transaction=breakdown_entry,
    )
    if not _transaction_accounts_accept(entry):
        messages.error(request, "Archived or closed accounts cannot be changed.")
        return redirect("transaction_detail", entry_id=entry.id)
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
    if ProjectFunding.objects.filter(source_transaction=entry).exists():
        messages.error(request, "Project funding transactions cannot be deleted independently.")
        return redirect("transaction_detail", entry_id=entry.id)
    if not _transaction_accounts_accept(entry):
        messages.error(request, "Archived or closed accounts cannot be changed.")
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
    attachment = get_object_or_404(TransactionAttachment, id=attachment_id)
    matching_entries = Transaction.objects.filter(user=attachment.user).filter(
        models.Q(public_id=attachment.transaction_key)
        | models.Q(transfer__public_id=attachment.transaction_key)
    )
    has_access = attachment.user_id == request.user.id or matching_entries.filter(
        account_id__in=active_shared_account_ids(request.user)
    ).exists()
    if not has_access:
        raise Http404
    content_type = attachment_content_type(attachment.original_name)
    response = HttpResponse(
        decompress_attachment_data(attachment.file_data),
        content_type=content_type,
    )
    response["Content-Disposition"] = content_disposition_header(
        not attachment_disposition_is_inline(content_type),
        attachment.original_name,
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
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
    validation_entries = Transaction.objects.filter(
        user=request.user,
        validated_at__isnull=False,
    ).filter(
        models.Q(public_id=attachment.transaction_key)
        | models.Q(transfer__public_id=attachment.transaction_key)
    )
    validation_entries.update(validated_at=None)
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
        "Details", "Label", "Account", "Account number", "Owner", "Group",
        "Counterparty account", "Transfer ID",
    ))
    for entry in rows:
        counterparty_account = ""
        if entry.transfer:
            counterparty = (
                entry.transfer.destination_account
                if entry.account_id == entry.transfer.source_account_id
                else entry.transfer.source_account
            )
            counterparty_account = f"{counterparty.account_code} - {counterparty.name}"
        writer.writerow((
            entry.transfer.public_id if entry.transfer_id else entry.public_id,
            timezone.localtime(entry.occurred_at).isoformat(timespec="seconds"),
            "Year-end closing" if entry.closing_boundary else ("Local transfer" if entry.transfer else entry.display_kind),
            entry.amount,
            entry.transfer.fee if entry.transfer_id else entry.fee,
            entry.narration,
            entry.details,
            entry.label,
            entry.account.name,
            entry.account.account_code,
            entry.account.owner.name if entry.account.owner else "",
            entry.account.group.name if entry.account.group else "",
            counterparty_account,
            entry.transfer.public_id if entry.transfer_id else "",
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
    api_key_form = ApiKeyForm(user=request.user)
    plaintext_api_key = request.session.pop("new_api_key", "")
    return render(
        request,
        "ledger/settings.html",
        {
            "form": form,
            "restore_form": restore_form,
            "api_key_form": api_key_form,
            "api_keys": UserApiKey.objects.filter(user=request.user),
            "plaintext_api_key": plaintext_api_key,
        },
    )


@login_required
@require_POST
def api_key_create(request):
    form = ApiKeyForm(request.POST, user=request.user)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect("preferences")
    active_count = UserApiKey.objects.filter(
        user=request.user, revoked_at__isnull=True, expires_at__gt=timezone.now()
    ).count()
    if active_count >= 20:
        messages.error(request, "Revoke an existing active API key before creating another.")
        return redirect("preferences")
    token = create_api_key(
        user=request.user,
        name=form.cleaned_data["name"],
        expires_at=form.cleaned_data["expires_at"],
    )
    request.session["new_api_key"] = token
    messages.success(request, "API key created. Copy it now; it will not be shown again.")
    return redirect("preferences")


@login_required
@require_POST
def api_key_revoke(request, key_id):
    key = get_object_or_404(UserApiKey, id=key_id, user=request.user)
    if key.revoked_at is None:
        key.revoked_at = timezone.now()
        key.save(update_fields=("revoked_at",))
        messages.success(request, f"API key '{key.name}' revoked.")
    else:
        messages.info(request, f"API key '{key.name}' is already revoked.")
    return redirect("preferences")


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
