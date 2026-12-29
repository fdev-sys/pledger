import csv
import io
import json
import os
import sqlite3
import tempfile
import zipfile
import base64
from channels.layers import get_channel_layer
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from datetime import timedelta
from contextlib import closing
from datetime import datetime, timezone as datetime_timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from pledger_site.middleware import SafeResponseHeadersMiddleware

with patch.dict(os.environ, {"DJANGO_RUN_MIGRATIONS_ON_STARTUP": "0"}):
    from pledger_site.asgi import sanitize_header_value

from .models import (
    Account,
    AccountGroup,
    AccountShare,
    AccountOwner,
    AccountViewGrant,
    ChatAttachment,
    Contact,
    Conversation,
    FinancialSnapshot,
    FinancialSnapshotEntry,
    FinancialSnapshotJustification,
    FinancialSnapshotTemplate,
    InvestmentAccount,
    InvestmentBalanceAccount,
    InvestmentBalanceAdjustment,
    InvestmentPayout,
    FinancialRequest,
    Message,
    Project,
    ProjectAccount,
    ProjectEntry,
    ProjectFunding,
    ProjectTransactionAttachment,
    ProjectTransactionBreakdown,
    ProjectMembership,
    ProjectConversation,
    ProjectMessage,
    ProjectRequest,
    Transaction,
    TransactionAttachment,
    TransactionBreakdown,
    Transfer,
    UserApiKey,
    UserPreference,
)
from .consumers import ConversationConsumer
from .backups import create_account_backup, restore_account_backup
from .context_processors import git_commit_label
from .forms import FinancialRequestForm
from .services import (
    add_attachment,
    block_contact,
    create_project_entry,
    delete_project_entry,
    create_transaction,
    create_transfer,
    ensure_user_setup,
    filtered_transactions,
    fund_project,
    capture_financial_snapshot,
    ledger_summary,
    record_investment_balance_adjustment,
    record_investment_payout,
    reverse_project_entry,
    safe_attachment_name,
    safe_response_content_type,
    compress_attachment_data,
    decompress_attachment_data,
    send_message,
    update_transaction,
)
from .year_end import process_due_year_ends
from .api_keys import create_api_key


class ContactTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            "alice",
            password="password",
        )
        self.other = get_user_model().objects.create_user(
            "bob",
            password="password",
        )
        self.client.force_login(self.user)

    def test_contact_request_is_stored_with_canonical_user_pair(self):
        response = self.client.post(
            reverse("contact_list"),
            {"username": self.other.username},
        )

        self.assertRedirects(response, reverse("contact_list"))
        contact = Contact.objects.get()
        self.assertLess(contact.user_a_id, contact.user_b_id)
        self.assertEqual(contact.requester, self.user)
        self.assertEqual(contact.status, Contact.PENDING)

    def test_contact_request_requires_an_existing_other_user(self):
        response = self.client.post(
            reverse("contact_list"),
            {"username": "missing-user"},
        )
        self.assertContains(response, "No Pledger user was found")

        response = self.client.post(
            reverse("contact_list"),
            {"username": self.user.username},
        )
        self.assertContains(response, "cannot add yourself")
        self.assertFalse(Contact.objects.exists())

    def test_duplicate_pending_contact_request_is_rejected(self):
        self.client.post(
            reverse("contact_list"),
            {"username": self.other.username},
        )
        response = self.client.post(
            reverse("contact_list"),
            {"username": self.other.username},
        )

        self.assertContains(response, "already pending")
        self.assertEqual(Contact.objects.count(), 1)

    def test_recipient_can_accept_contact_request(self):
        self.client.post(
            reverse("contact_list"),
            {"username": self.other.username},
        )
        contact = Contact.objects.get()
        self.client.force_login(self.other)

        response = self.client.post(
            reverse("contact_respond", args=(contact.id, "accept")),
            follow=True,
        )

        self.assertRedirects(response, reverse("contact_list"))
        self.assertContains(response, self.user.username)
        contact.refresh_from_db()
        self.assertEqual(contact.status, Contact.ACCEPTED)
        self.assertIsNotNone(contact.responded_at)

    def test_requester_cannot_accept_their_own_request(self):
        self.client.post(
            reverse("contact_list"),
            {"username": self.other.username},
        )
        contact = Contact.objects.get()

        self.client.post(
            reverse("contact_respond", args=(contact.id, "accept")),
            follow=True,
        )

        contact.refresh_from_db()
        self.assertEqual(contact.status, Contact.PENDING)

    def test_requester_can_cancel_pending_request(self):
        self.client.post(
            reverse("contact_list"),
            {"username": self.other.username},
        )
        contact = Contact.objects.get()

        response = self.client.post(
            reverse("contact_cancel", args=(contact.id,)),
            follow=True,
        )

        self.assertRedirects(response, reverse("contact_list"))
        contact.refresh_from_db()
        self.assertEqual(contact.status, Contact.REMOVED)

    def test_removed_contact_can_request_again_but_blocked_contact_cannot(self):
        self.client.post(
            reverse("contact_list"),
            {"username": self.other.username},
        )
        contact = Contact.objects.get()
        self.client.force_login(self.other)
        self.client.post(reverse("contact_respond", args=(contact.id, "accept")))
        self.client.post(reverse("contact_remove", args=(contact.id,)))
        self.client.post(
            reverse("contact_list"),
            {"username": self.user.username},
        )
        contact.refresh_from_db()
        self.assertEqual(contact.status, Contact.PENDING)
        self.assertEqual(contact.requester, self.other)

        self.client.force_login(self.user)
        self.client.post(reverse("contact_respond", args=(contact.id, "accept")))
        self.client.post(reverse("contact_block", args=(contact.id,)))
        self.client.post(reverse("contact_list"), {"username": self.other.username})
        contact.refresh_from_db()
        self.assertEqual(contact.status, Contact.BLOCKED)
        self.assertEqual(contact.blocked_by, self.user)

    def test_contact_detail_actions_require_participation(self):
        stranger = get_user_model().objects.create_user(
            "charlie",
            password="password",
        )
        contact = Contact.objects.create(
            requester=self.user,
            user_a=self.user,
            user_b=self.other,
            status=Contact.PENDING,
        )
        self.client.force_login(stranger)

        response = self.client.post(
            reverse("contact_respond", args=(contact.id, "accept"))
        )

        self.assertEqual(response.status_code, 404)
        contact.refresh_from_db()
        self.assertEqual(contact.status, Contact.PENDING)


class ConversationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            "alice-messages",
            password="password",
        )
        self.other = get_user_model().objects.create_user(
            "bob-messages",
            password="password",
        )
        self.stranger = get_user_model().objects.create_user(
            "charlie-messages",
            password="password",
        )
        self.user_a, self.user_b = Contact.user_pair(self.user, self.other)
        self.contact = Contact.objects.create(
            requester=self.user,
            user_a=self.user_a,
            user_b=self.user_b,
            status=Contact.ACCEPTED,
        )
        self.conversation = Conversation.objects.create(contact=self.contact)
        self.client.force_login(self.user)

    def test_participant_can_send_and_read_persisted_message(self):
        response = self.client.post(
            reverse("conversation_detail", args=(self.conversation.id,)),
            {"body": "Could you review this transaction?", "client_id": "client-1"},
        )

        self.assertRedirects(
            response,
            reverse("conversation_detail", args=(self.conversation.id,))
            + "#message-1",
            fetch_redirect_response=False,
        )
        message = Message.objects.get()
        self.assertEqual(message.sender, self.user)
        self.assertEqual(message.conversation, self.conversation)
        self.assertEqual(message.body, "Could you review this transaction?")

        self.client.force_login(self.other)
        response = self.client.get(
            reverse("conversation_detail", args=(self.conversation.id,))
        )
        self.assertContains(response, "Could you review this transaction?")
        message.refresh_from_db()
        self.assertIsNotNone(message.read_at)

    def test_message_client_id_is_idempotent(self):
        url = reverse("conversation_detail", args=(self.conversation.id,))
        self.client.post(
            url,
            {"body": "First delivery", "client_id": "same-client-id"},
        )
        self.client.post(
            url,
            {"body": "Accidental repeat", "client_id": "same-client-id"},
        )

        self.assertEqual(Message.objects.count(), 1)
        self.assertEqual(Message.objects.get().body, "First delivery")

    def test_non_participant_cannot_open_or_send_to_conversation(self):
        self.client.force_login(self.stranger)
        url = reverse("conversation_detail", args=(self.conversation.id,))

        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(
            self.client.post(
                url,
                {"body": "Unauthorized", "client_id": "unauthorized"},
            ).status_code,
            404,
        )
        self.assertFalse(Message.objects.exists())

    def test_removed_contact_cannot_continue_messaging(self):
        self.contact.status = Contact.REMOVED
        self.contact.save(update_fields=("status", "updated_at"))

        response = self.client.get(
            reverse("conversation_detail", args=(self.conversation.id,))
        )

        self.assertEqual(response.status_code, 404)
        self.assertNotContains(
            self.client.get(reverse("conversation_list")),
            self.other.username,
            status_code=200,
        )

    def test_accepting_contact_creates_conversation(self):
        pending = Contact.objects.create(
            requester=self.user,
            user_a=Contact.user_pair(self.user, self.stranger)[0],
            user_b=Contact.user_pair(self.user, self.stranger)[1],
            status=Contact.PENDING,
        )
        self.client.force_login(self.stranger)

        self.client.post(
            reverse("contact_respond", args=(pending.id, "accept"))
        )

        pending.refresh_from_db()
        self.assertEqual(pending.status, Contact.ACCEPTED)
        self.assertTrue(Conversation.objects.filter(contact=pending).exists())

    def test_empty_message_is_rejected_without_persistence(self):
        response = self.client.post(
            reverse("conversation_detail", args=(self.conversation.id,)),
            {"body": "   ", "client_id": "empty-message"},
        )

        self.assertContains(response, "This field is required")
        self.assertFalse(Message.objects.exists())


class ConversationRealtimeTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            "alice-live",
            password="password",
        )
        self.other = get_user_model().objects.create_user(
            "bob-live",
            password="password",
        )
        user_a, user_b = Contact.user_pair(self.user, self.other)
        self.contact = Contact.objects.create(
            requester=self.user,
            user_a=user_a,
            user_b=user_b,
            status=Contact.ACCEPTED,
        )
        self.conversation = Conversation.objects.create(contact=self.contact)

    def communicator_for(self, user):
        communicator = WebsocketCommunicator(
            ConversationConsumer.as_asgi(),
            f"/ws/messages/{self.conversation.id}/",
        )
        communicator.scope["user"] = user
        communicator.scope["url_route"] = {
            "kwargs": {"conversation_id": self.conversation.id}
        }
        return communicator

    async def test_authenticated_participant_connects_and_receives_messages(self):
        communicator = self.communicator_for(self.user)
        connected, _ = await communicator.connect()
        self.assertTrue(connected)

        await get_channel_layer().group_send(
            f"conversation_{self.conversation.id}",
            {
                "type": "message.created",
                "message": {
                    "id": 42,
                    "sender_id": self.other.pk,
                    "body": "Live message",
                    "created_at": timezone.now().isoformat(),
                    "read_at": None,
                },
            },
        )

        event = await communicator.receive_json_from(timeout=2)
        self.assertEqual(event["type"], "message.created")
        self.assertEqual(event["message"]["body"], "Live message")
        await communicator.disconnect()

    async def test_non_participant_websocket_is_rejected(self):
        stranger = await get_user_model().objects.acreate(
            username="charlie-live",
            password="password",
        )
        communicator = self.communicator_for(stranger)

        connected, close_code = await communicator.connect()

        self.assertFalse(connected)
        self.assertEqual(close_code, 4403)

    async def test_persisted_send_is_broadcast_to_participants(self):
        communicator = self.communicator_for(self.other)
        connected, _ = await communicator.connect()
        self.assertTrue(connected)

        message, created = await database_sync_to_async(send_message)(
            conversation=self.conversation,
            user=self.user,
            body="Delivered after persistence",
            client_id="broadcast-client",
        )

        self.assertTrue(created)
        event = await communicator.receive_json_from(timeout=2)
        self.assertEqual(event["type"], "message.created")
        self.assertEqual(event["message"]["id"], message.id)
        await communicator.disconnect()

    def test_ajax_send_and_catchup_endpoint_return_json(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("conversation_detail", args=(self.conversation.id,)),
            {"body": "Persist before broadcast", "client_id": "ajax-client"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(response.status_code, 201)
        message = Message.objects.get()
        self.assertEqual(response.json()["message"]["id"], message.id)

        self.client.force_login(self.other)
        response = self.client.get(
            reverse("conversation_messages_after", args=(self.conversation.id,)),
            {"after": 0},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["messages"][0]["body"], message.body)
        message.refresh_from_db()
        self.assertIsNotNone(message.read_at)


class FinancialRequestTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(
            "request-owner",
            password="password",
        )
        self.contributor = get_user_model().objects.create_user(
            "request-contributor",
            password="password",
        )
        self.stranger = get_user_model().objects.create_user(
            "request-stranger",
            password="password",
        )
        self.account = Account.objects.create(
            user=self.owner,
            account_code="SHARED",
            name="Shared account",
        )
        self.entry = create_transaction(
            user=self.owner,
            account=self.account,
            kind=Transaction.WITHDRAWAL,
            amount="100.00",
            narration="Shared receipt",
        )
        user_a, user_b = Contact.user_pair(self.owner, self.contributor)
        self.contact = Contact.objects.create(
            requester=self.owner,
            user_a=user_a,
            user_b=user_b,
            status=Contact.ACCEPTED,
        )
        self.conversation = Conversation.objects.create(contact=self.contact)
        self.share = AccountShare.objects.create(
            account=self.account,
            user=self.contributor,
            granted_by=self.owner,
            role=AccountShare.CONTRIBUTOR,
        )
        self.client.force_login(self.contributor)

    def submit_request(self, **overrides):
        payload = {
            "action": "financial_request",
            "request_type": FinancialRequest.SUBTRANSACTION,
            "account": self.account.id,
            "transaction_id": self.entry.public_id,
            "description": "Materials",
            "amount": "-35.00",
            "kind": "",
            "details": "Purchased for the shared work.",
            "client_id": f"financial-{FinancialRequest.objects.count()}",
        }
        payload.update(overrides)
        return self.client.post(
            reverse("conversation_detail", args=(self.conversation.id,)),
            payload,
        )

    def test_contributor_can_submit_and_owner_can_accept_subtransaction(self):
        self.assertEqual(self.submit_request().status_code, 302)
        financial_request = FinancialRequest.objects.get()
        self.assertEqual(financial_request.status, FinancialRequest.PENDING)
        self.assertTrue(Message.objects.filter(financial_request=financial_request).exists())
        self.assertFalse(self.entry.breakdowns.exists())

        self.client.force_login(self.owner)
        response = self.client.post(
            reverse(
                "financial_request_review",
                args=(financial_request.id, "accept"),
            )
        )

        self.assertEqual(response.status_code, 302)
        financial_request.refresh_from_db()
        self.assertEqual(financial_request.status, FinancialRequest.ACCEPTED)
        self.assertEqual(financial_request.reviewed_by, self.owner)
        self.assertEqual(self.entry.breakdowns.get().amount, Decimal("35.00"))

    def test_attachment_is_chat_scoped_until_owner_accepts(self):
        upload = SimpleUploadedFile(
            "invoice.pdf",
            b"invoice proof",
            content_type="application/pdf",
        )
        response = self.submit_request(
            request_type=FinancialRequest.ATTACHMENT,
            description="",
            amount="",
            attachment=upload,
        )

        self.assertEqual(response.status_code, 302)
        financial_request = FinancialRequest.objects.get()
        self.assertTrue(ChatAttachment.objects.filter(
            financial_request=financial_request
        ).exists())
        self.assertFalse(TransactionAttachment.objects.exists())

        self.client.force_login(self.owner)
        self.client.post(
            reverse(
                "financial_request_review",
                args=(financial_request.id, "accept"),
            )
        )

        transaction_attachment = TransactionAttachment.objects.get()
        self.assertEqual(transaction_attachment.user, self.owner)
        self.assertEqual(transaction_attachment.original_name, "invoice.pdf")
        self.assertEqual(
            decompress_attachment_data(transaction_attachment.file_data),
            b"invoice proof",
        )
        self.assertTrue(
            bytes(transaction_attachment.file_data).startswith(
                b"PLEDGER-ZLIB1\0"
            )
        )

    def test_attachment_storage_compression_is_lossless_for_all_file_types(self):
        samples = (
            b"%PDF-1.7\n" + (b"compressible pdf stream " * 100),
            b"\x89PNG\r\n\x1a\n" + (b"image-payload" * 100),
            bytes(range(256)) * 20,
        )

        for sample in samples:
            with self.subTest(size=len(sample)):
                stored = compress_attachment_data(sample)
                self.assertTrue(stored.startswith(b"PLEDGER-ZLIB1\0"))
                self.assertEqual(decompress_attachment_data(stored), sample)

        self.assertEqual(decompress_attachment_data(b"legacy raw data"), b"legacy raw data")

    def test_supported_attachments_open_inline_and_documents_download(self):
        from .services import add_attachment

        pdf = add_attachment(
            user=self.owner,
            transaction_key=self.entry.public_id,
            uploaded_file=SimpleUploadedFile(
                "inline.pdf",
                b"%PDF-1.7\nproof",
                content_type="application/pdf",
            ),
        )
        document = add_attachment(
            user=self.owner,
            transaction_key=self.entry.public_id,
            uploaded_file=SimpleUploadedFile(
                "document.docx",
                b"PK document",
                content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ),
        )

        pdf_response = self.client.get(
            reverse("attachment_download", args=(pdf.id,))
        )
        document_response = self.client.get(
            reverse("attachment_download", args=(document.id,))
        )

        self.assertIn("inline", pdf_response["Content-Disposition"])
        self.assertIn("attachment", document_response["Content-Disposition"])
        self.assertEqual(pdf_response["X-Content-Type-Options"], "nosniff")

    def test_attachment_mime_type_cannot_be_spoofed(self):
        from .services import add_attachment

        attachment = add_attachment(
            user=self.owner,
            transaction_key=self.entry.public_id,
            uploaded_file=SimpleUploadedFile(
                "spoof.png",
                b"<svg onload=alert(1)>",
                content_type="image/svg+xml",
            ),
        )

        response = self.client.get(
            reverse("attachment_download", args=(attachment.id,))
        )

        self.assertEqual(attachment.mime_type, "image/png")
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertIn("inline", response["Content-Disposition"])

    def test_blocking_contact_revokes_share_and_stale_chat_attachment(self):
        upload = SimpleUploadedFile(
            "private.pdf",
            b"%PDF private",
            content_type="application/pdf",
        )
        self.submit_request(
            request_type=FinancialRequest.ATTACHMENT,
            description="",
            amount="",
            attachment=upload,
        )
        chat_attachment = ChatAttachment.objects.get()

        self.client.force_login(self.owner)
        block_contact(contact=self.contact, user=self.owner)
        self.share.refresh_from_db()
        self.assertIsNotNone(self.share.revoked_at)

        self.client.force_login(self.contributor)
        self.assertEqual(
            self.client.get(
                reverse("account_detail", args=(self.account.id,))
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                reverse("chat_attachment_download", args=(chat_attachment.id,))
            ).status_code,
            404,
        )

    def test_shared_destination_does_not_expose_transfer_source_or_breakdowns(self):
        destination = Account.objects.create(
            user=self.owner,
            account_code="PRIVATE-DEST",
            name="Shared destination",
        )
        transfer = create_transfer(
            user=self.owner,
            source_account=self.account,
            destination_account=destination,
            amount="10.00",
            narration="Private transfer",
        )
        withdrawal = transfer.transactions.get(kind=Transaction.WITHDRAWAL)
        TransactionBreakdown.objects.create(
            transaction=withdrawal,
            description="Secret source detail",
            amount="10.00",
        )
        AccountShare.objects.create(
            account=destination,
            user=self.contributor,
            granted_by=self.owner,
            role=AccountShare.CONTRIBUTOR,
        )
        destination_entry = transfer.transactions.get(kind=Transaction.DEPOSIT)

        response = self.client.get(
            reverse("transaction_detail", args=(destination_entry.id,))
        )

        self.assertContains(response, destination.name)
        self.assertNotContains(response, self.account.name)
        self.assertNotContains(response, "Secret source detail")

    def test_owner_can_request_validation_and_collaborator_can_accept(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("conversation_detail", args=(self.conversation.id,)),
            {
                "action": "financial_request",
                "request_type": FinancialRequest.VALIDATION,
                "account": self.account.id,
                "transaction_id": self.entry.public_id,
                "description": "",
                "amount": "",
                "details": "",
                "client_id": "validation-request",
            },
        )
        self.assertEqual(response.status_code, 302)
        financial_request = FinancialRequest.objects.get()
        self.client.force_login(self.contributor)
        self.client.post(
            reverse(
                "financial_request_review",
                args=(financial_request.id, "accept"),
            )
        )

        self.entry.refresh_from_db()
        financial_request.refresh_from_db()
        self.assertEqual(financial_request.status, FinancialRequest.ACCEPTED)
        self.assertEqual(self.entry.validated_by, self.contributor)
        self.assertIsNotNone(self.entry.validated_at)

    def test_transaction_edit_requires_revalidation_from_same_user(self):
        self.entry.validated_by = self.contributor
        self.entry.validated_at = timezone.now()
        self.entry.save(update_fields=("validated_by", "validated_at"))

        update_transaction(
            self.entry,
            kind=self.entry.kind,
            account=self.account,
            amount="110.00",
            fee=self.entry.fee,
            narration="Changed after validation",
            details=self.entry.details,
            label=self.entry.label,
            occurred_at=self.entry.occurred_at,
        )

        self.entry.refresh_from_db()
        self.assertEqual(self.entry.validated_by, self.contributor)
        self.assertIsNone(self.entry.validated_at)
        self.assertEqual(
            self.entry.validation_status,
            "Revalidation needed by request-contributor",
        )

        third_user = get_user_model().objects.create_user(
            "other-validator",
            password="password",
        )
        user_a, user_b = Contact.user_pair(self.owner, third_user)
        other_contact = Contact.objects.create(
            requester=self.owner,
            user_a=user_a,
            user_b=user_b,
            status=Contact.ACCEPTED,
        )
        other_conversation = Conversation.objects.create(contact=other_contact)
        AccountShare.objects.create(
            account=self.account,
            user=third_user,
            granted_by=self.owner,
            role=AccountShare.CONTRIBUTOR,
        )
        self.client.force_login(self.owner)
        self.client.post(
            reverse("conversation_detail", args=(other_conversation.id,)),
            {
                "action": "financial_request",
                "request_type": FinancialRequest.VALIDATION,
                "account": self.account.id,
                "transaction_id": self.entry.public_id,
                "client_id": "wrong-validator-request",
            },
        )
        request = FinancialRequest.objects.get(
            message__client_id="wrong-validator-request"
        )
        self.client.force_login(third_user)
        response = self.client.post(
            reverse(
                "financial_request_review",
                args=(request.id, "accept"),
            ),
            follow=True,
        )
        self.assertContains(response, "must be revalidated by request-contributor")
        self.entry.refresh_from_db()
        self.assertIsNone(self.entry.validated_at)

    def test_subtransaction_change_invalidates_existing_validation(self):
        self.entry.validated_by = self.contributor
        self.entry.validated_at = timezone.now()
        self.entry.save(update_fields=("validated_by", "validated_at"))

        TransactionBreakdown.objects.create(
            transaction=self.entry,
            description="New supporting split",
            amount="5.00",
        )

        self.entry.refresh_from_db()
        self.assertEqual(self.entry.validated_by, self.contributor)
        self.assertIsNone(self.entry.validated_at)

    def test_non_owner_cannot_review_request(self):
        self.submit_request()
        financial_request = FinancialRequest.objects.get()
        self.client.force_login(self.stranger)

        response = self.client.post(
            reverse(
                "financial_request_review",
                args=(financial_request.id, "accept"),
            )
        )

        self.assertEqual(response.status_code, 404)
        financial_request.refresh_from_db()
        self.assertEqual(financial_request.status, FinancialRequest.PENDING)

    def test_revoked_share_blocks_submission_and_acceptance(self):
        self.submit_request()
        financial_request = FinancialRequest.objects.get()
        self.share.revoked_at = timezone.now()
        self.share.save(update_fields=("revoked_at",))

        response = self.submit_request(client_id="after-revoke")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(FinancialRequest.objects.count(), 1)

        self.client.force_login(self.owner)
        self.client.post(
            reverse(
                "financial_request_review",
                args=(financial_request.id, "accept"),
            ),
            follow=True,
        )
        financial_request.refresh_from_db()
        self.assertEqual(financial_request.status, FinancialRequest.PENDING)
        self.assertFalse(self.entry.breakdowns.exists())

    def test_owner_can_reject_request(self):
        self.submit_request()
        financial_request = FinancialRequest.objects.get()
        self.client.force_login(self.owner)

        self.client.post(
            reverse(
                "financial_request_review",
                args=(financial_request.id, "reject"),
            ),
            {"reason": "Please use the other account."},
        )

        financial_request.refresh_from_db()
        self.assertEqual(financial_request.status, FinancialRequest.REJECTED)
        self.assertEqual(
            financial_request.review_reason,
            "Please use the other account.",
        )
        self.assertFalse(self.entry.breakdowns.exists())

    def test_account_owner_can_share_and_revoke_with_contact(self):
        self.share.delete()
        self.client.force_login(self.owner)

        share_response = self.client.post(
            reverse("account_share_create", args=(self.account.id,)),
            {"contact": self.contact.id},
        )

        self.assertRedirects(
            share_response,
            reverse("account_edit", args=(self.account.id,)),
        )
        share = AccountShare.objects.get(
            account=self.account,
            user=self.contributor,
        )
        self.client.post(
            reverse(
                "account_share_revoke",
                args=(self.account.id, share.id),
            )
        )
        share.refresh_from_db()
        self.assertIsNotNone(share.revoked_at)

    def test_subtransaction_request_requires_matching_transaction_sign(self):
        form = FinancialRequestForm(
            data={
                "request_type": FinancialRequest.SUBTRANSACTION,
                "account": self.account.id,
                "transaction_id": self.entry.public_id,
                "description": "Wrong sign",
                "amount": "35.00",
                "client_id": "wrong-sign",
            },
            user=self.contributor,
            conversation=self.conversation,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("same sign", str(form.errors["amount"]))

    def test_subtransaction_request_rejects_amount_above_available_balance(self):
        form = FinancialRequestForm(
            data={
                "request_type": FinancialRequest.SUBTRANSACTION,
                "account": self.account.id,
                "transaction_id": self.entry.public_id,
                "description": "Too large",
                "amount": "-101.00",
                "client_id": "too-large",
            },
            user=self.contributor,
            conversation=self.conversation,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("exceed", str(form.errors["amount"]))

    def test_transfer_id_resolves_on_shared_destination_account(self):
        destination = Account.objects.create(
            user=self.owner,
            account_code="TRANSFER-DEST",
            name="Transfer destination",
        )
        transfer = create_transfer(
            user=self.owner,
            source_account=self.account,
            destination_account=destination,
            amount="10.00",
            narration="Transfer reference",
        )
        destination_share = AccountShare.objects.create(
            account=destination,
            user=self.contributor,
            granted_by=self.owner,
            role=AccountShare.CONTRIBUTOR,
        )

        form = FinancialRequestForm(
            data={
                "request_type": FinancialRequest.SUBTRANSACTION,
                "account": destination.id,
                "transaction_id": transfer.public_id,
                "description": "Shared transfer portion",
                "amount": "10.00",
                "client_id": "transfer-request",
            },
            user=self.contributor,
            conversation=self.conversation,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.target_transaction.account, destination)
        self.assertEqual(form.target_transaction.transfer, transfer)

    def test_shared_account_is_visible_and_read_only(self):
        response = self.client.get(reverse("account_list"))
        self.assertContains(response, "Shared with you")
        self.assertContains(response, self.account.name)

        detail = self.client.get(reverse("account_detail", args=(self.account.id,)))
        self.assertContains(detail, f"Shared by {self.owner.username}")
        self.assertNotContains(
            detail,
            reverse("account_edit", args=(self.account.id,)),
        )
        self.assertNotContains(
            detail,
            reverse("account_export", args=(self.account.id,)),
        )

        transaction_detail = self.client.get(
            reverse("transaction_detail", args=(self.entry.id,))
        )
        self.assertContains(transaction_detail, self.entry.public_id)
        self.assertNotContains(
            transaction_detail,
            reverse("transaction_edit", args=(self.entry.id,)),
        )
        self.assertEqual(
            self.client.post(
                reverse("transaction_detail", args=(self.entry.id,)),
                {"action": "add_breakdown", "description": "No", "amount": "1"},
            ).status_code,
            404,
        )

    def test_revoked_shared_account_disappears(self):
        self.share.revoked_at = timezone.now()
        self.share.save(update_fields=("revoked_at",))

        self.assertEqual(
            self.client.get(
                reverse("account_detail", args=(self.account.id,))
            ).status_code,
            404,
        )
        self.assertNotContains(
            self.client.get(reverse("account_list")),
            self.account.name,
        )


class LedgerServiceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("alice", password="password")
        self.cash = Account.objects.filter(user=self.user, account_code="CASH").first()
        if self.cash is None:
            self.cash = ensure_user_setup(self.user) and Account.objects.get(
                user=self.user, account_code="CASH"
            )
        self.bank = Account.objects.create(
            user=self.user, account_code="BANK", name="Bank Account"
        )

    def test_upload_header_values_are_sanitized(self):
        self.assertEqual(
            safe_attachment_name("receipt\r\nInjected.txt"),
            "receiptInjected.txt",
        )
        self.assertEqual(safe_response_content_type("text/plain\r\nX-Test: bad"), "application/octet-stream")
        self.assertEqual(safe_response_content_type("image/png"), "image/png")

    def test_response_middleware_sanitizes_headers(self):
        class HeaderResponse:
            def __init__(self):
                self.headers = {"X-Safe": "good\x00bad\r\nheader"}

            def items(self):
                return self.headers.items()

            def __delitem__(self, name):
                del self.headers[name]

            def __setitem__(self, name, value):
                self.headers[name] = value

            def __getitem__(self, name):
                return self.headers[name]

        def get_response(request):
            return HeaderResponse()

        response = SafeResponseHeadersMiddleware(get_response)(object())
        self.assertEqual(response["X-Safe"], "goodbadheader")

    def test_asgi_response_header_values_are_sanitized(self):
        self.assertEqual(
            sanitize_header_value(b"good\x00bad\r\nvalue"),
            b"goodbadvalue",
        )
        self.assertEqual(
            sanitize_header_value("plain text"),
            b"plain text",
        )
        self.assertEqual(
            sanitize_header_value(b" csrftoken=abc; Path=/; SameSite=Lax"),
            b"csrftoken=abc; Path=/; SameSite=Lax",
        )

    def test_transfer_is_atomic_and_changes_both_accounts(self):
        transfer = create_transfer(
            user=self.user,
            source_account=self.cash,
            destination_account=self.bank,
            amount=Decimal("100.25"),
            fee=Decimal("0.75"),
            narration="Move funds",
        )

        self.assertEqual(transfer.transactions.count(), 2)
        self.assertEqual(self.cash.current_balance, Decimal("-101.00"))
        self.assertEqual(self.bank.current_balance, Decimal("100.25"))
        self.assertEqual(transfer.transactions.get(kind="withdrawal").public_id, transfer.public_id)

    def test_proxy_account_is_documentary_and_excluded_from_totals(self):
        proxy = Account.objects.create(
            user=self.user,
            account_code="PROXY",
            name="Proxy account",
            account_type=Account.PROXY,
            opening_deposit=Decimal("20.00"),
        )
        proxy_entry = create_transaction(
            user=self.user,
            kind=Transaction.WITHDRAWAL,
            account=proxy,
            amount=Decimal("5.00"),
            narration="Proxy payment",
        )
        self.client.force_login(self.user)
        response = self.client.get(reverse("account_create"))
        summary = ledger_summary(self.user)

        self.assertContains(response, 'value="Proxy"')
        self.assertEqual(proxy.current_balance, Decimal("15.00"))
        self.assertEqual(summary["balance"], Decimal("0.00"))
        self.assertEqual(summary["withdrawals"], Decimal("0"))
        self.assertTrue(Transaction.objects.filter(id=proxy_entry.id).exists())

    def test_balance_uses_fees_on_both_transaction_types(self):
        create_transaction(
            user=self.user,
            kind=Transaction.DEPOSIT,
            account=self.cash,
            amount=200,
            fee=2,
            narration="Income",
        )
        create_transaction(
            user=self.user,
            kind=Transaction.WITHDRAWAL,
            account=self.cash,
            amount=50,
            fee=1,
            narration="Expense",
        )
        self.assertEqual(self.cash.current_balance, Decimal("147.00"))

    def test_dashboard_summary_separates_liabilities_and_transaction_count(self):
        liability = Account.objects.create(
            user=self.user,
            account_code="CARD",
            name="Credit card",
            account_type=Account.LIABILITY,
            opening_deposit=Decimal("300.00"),
        )
        create_transaction(
            user=self.user,
            kind=Transaction.DEPOSIT,
            account=self.cash,
            amount=Decimal("1000.00"),
            narration="Asset funding",
        )
        summary = ledger_summary(self.user)

        self.assertEqual(summary["transaction_count"], 1)
        self.assertEqual(summary["ledger_net"], Decimal("1300.00"))
        self.assertEqual(summary["net_liabilities"], Decimal("300.00"))
        self.assertEqual(liability.current_balance, Decimal("300.00"))

    def test_dashboard_net_adds_negative_liability_and_excludes_proxy(self):
        Account.objects.create(
            user=self.user, account_code="CARD", name="Credit card",
            account_type=Account.LIABILITY, opening_withdrawal=Decimal("300.00"),
        )
        Account.objects.create(
            user=self.user, account_code="PROXY", name="Proxy",
            account_type=Account.PROXY, opening_deposit=Decimal("500.00"),
        )
        self.cash.opening_deposit = Decimal("1000.00")
        self.cash.save()

        summary = ledger_summary(self.user)
        self.assertEqual(summary["ledger_net"], Decimal("700.00"))
        self.assertEqual(summary["net_liabilities"], Decimal("-300.00"))
        self.client.force_login(self.user)
        self.assertContains(
            self.client.get(reverse("dashboard")),
            '<span>Ledger net</span><strong>700.00</strong>',
            html=True,
        )

    def test_attachment_limit_is_per_transaction(self):
        entry = create_transaction(
            user=self.user,
            kind=Transaction.DEPOSIT,
            account=self.cash,
            amount=10,
            narration="Receipt",
        )
        preference = ensure_user_setup(self.user)
        preference.attachment_limit_bytes = 5
        preference.save()

        add_attachment(
            user=self.user,
            transaction_key=entry.public_id,
            uploaded_file=SimpleUploadedFile("one.txt", b"12345"),
        )
        with self.assertRaises(Exception):
            add_attachment(
                user=self.user,
                transaction_key=entry.public_id,
                uploaded_file=SimpleUploadedFile("two.txt", b"1"),
            )
        self.assertEqual(TransactionAttachment.objects.count(), 1)

    def test_group_and_account_forms_validate_with_logged_in_user(self):
        self.client.force_login(self.user)
        owner = AccountOwner.objects.create(user=self.user, name="Household")

        group_response = self.client.post(
            reverse("group_create"), {"owner": owner.id, "name": "Savings"}
        )
        self.assertRedirects(group_response, reverse("hierarchy"))
        group = AccountGroup.objects.get(user=self.user, name="Savings")

        account_response = self.client.post(
            reverse("account_create"),
            {
                "account_code": "SAVE",
                "name": "Savings account",
                "account_type": Account.ENTITY,
                "opening_deposit": "0.00",
                "opening_withdrawal": "0.00",
                "owner": owner.id,
                "group": group.id,
            },
        )
        self.assertRedirects(account_response, reverse("account_list"))
        self.assertTrue(
            Account.objects.filter(
                user=self.user, account_code="SAVE", owner=owner, group=group
            ).exists()
        )

    def test_duplicate_account_code_returns_a_form_error(self):
        Account.objects.create(
            user=self.user,
            account_code="ABL",
            name="Existing account",
        )
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("account_create"),
            {
                "account_code": "abl",
                "name": "ABL head office",
                "account_type": Account.PROXY,
                "opening_deposit": "0",
                "opening_withdrawal": "0",
                "owner": "",
                "group": "",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFormError(
            response.context["form"],
            "account_code",
            "An account with this code already exists.",
        )
        self.assertEqual(
            Account.objects.filter(user=self.user, account_code__iexact="abl").count(),
            1,
        )

    def test_account_archive_action_is_on_the_edit_page(self):
        self.client.force_login(self.user)

        list_response = self.client.get(reverse("account_list"))
        edit_response = self.client.get(reverse("account_edit", args=(self.bank.id,)))

        self.assertNotContains(list_response, reverse("account_archive", args=(self.bank.id,)))
        self.assertNotContains(list_response, reverse("account_close", args=(self.bank.id,)))
        self.assertContains(edit_response, "Archive account")
        self.assertContains(
            edit_response,
            reverse("account_archive", args=(self.bank.id,)),
        )

    def test_account_list_tints_rows_by_account_type(self):
        self.client.force_login(self.user)
        Account.objects.create(
            user=self.user,
            account_code="LOAN",
            name="Loan",
            account_type=Account.LIABILITY,
        )
        Account.objects.create(
            user=self.user,
            account_code="PROXY",
            name="Proxy",
            account_type=Account.PROXY,
        )
        response = self.client.get(reverse("account_list"))
        self.assertContains(response, 'class="account-type-entity"')
        self.assertContains(response, 'class="account-type-liability"')
        self.assertContains(response, 'class="account-type-proxy"')

    def test_account_list_orders_liability_then_entity_then_proxy(self):
        self.client.force_login(self.user)
        Account.objects.create(
            user=self.user,
            account_code="AAA-PROXY",
            name="Proxy alphabetically first",
            account_type=Account.PROXY,
        )
        Account.objects.create(
            user=self.user,
            account_code="ZZZ-LIABILITY",
            name="Liability alphabetically last",
            account_type=Account.LIABILITY,
        )

        response = self.client.get(reverse("account_list"))

        self.assertEqual(
            list(response.context["accounts"].values_list("account_type", flat=True)),
            [Account.LIABILITY, Account.ENTITY, Account.ENTITY, Account.PROXY],
        )

    def test_default_account_allows_only_name_to_be_changed(self):
        self.client.force_login(self.user)
        cash = Account.objects.get(user=self.user, account_code="CASH")
        edit_url = reverse("account_edit", args=(cash.id,))

        edit_page = self.client.get(edit_url)
        form = edit_page.context["form"]
        self.assertFalse(form.fields["name"].disabled)
        self.assertTrue(form.fields["account_code"].disabled)
        self.assertTrue(form.fields["account_type"].disabled)
        self.assertTrue(form.fields["opening_deposit"].disabled)
        self.assertTrue(form.fields["opening_withdrawal"].disabled)
        self.assertTrue(form.fields["owner"].disabled)
        self.assertTrue(form.fields["group"].disabled)
        self.assertTrue(form.fields["annual_reset"].disabled)

        response = self.client.post(edit_url, {
            "name": "Petty Cash",
            "account_code": "WALLET",
            "account_type": Account.LIABILITY,
            "opening_deposit": "999",
            "opening_withdrawal": "999",
            "annual_reset": "on",
        })
        self.assertRedirects(response, reverse("account_list"))
        cash.refresh_from_db()
        self.assertEqual(cash.name, "Petty Cash")
        self.assertEqual(cash.account_code, "CASH")
        self.assertEqual(cash.account_type, Account.ENTITY)
        self.assertEqual(cash.opening_deposit, Decimal("0"))
        self.assertEqual(cash.opening_withdrawal, Decimal("0"))
        self.assertFalse(cash.annual_reset)

    def test_accounts_can_be_archived_unarchived_and_closed_at_zero_balance(self):
        self.client.force_login(self.user)
        archive_url = reverse("account_archive", args=(self.bank.id,))
        close_url = reverse("account_close", args=(self.bank.id,))

        archived = self.client.post(archive_url)
        self.assertRedirects(archived, reverse("account_edit", args=(self.bank.id,)))
        self.bank.refresh_from_db()
        self.assertFalse(self.bank.active)
        self.assertEqual(self.bank.lifecycle_status, "Archived")
        edit_page = self.client.get(reverse("account_edit", args=(self.bank.id,)))
        self.assertContains(edit_page, "Unarchive account")
        self.assertNotContains(edit_page, "Close account")
        blocked_close = self.client.post(close_url, follow=True)
        self.assertContains(blocked_close, "Unarchive the account before closing it.")
        self.bank.refresh_from_db()
        self.assertIsNone(self.bank.closed_at)

        unarchived = self.client.post(archive_url)
        self.assertRedirects(unarchived, reverse("account_edit", args=(self.bank.id,)))
        self.bank.refresh_from_db()
        self.assertTrue(self.bank.active)
        self.assertContains(
            self.client.get(reverse("account_edit", args=(self.bank.id,))),
            "Close account",
        )

        closed = self.client.post(close_url)
        self.assertRedirects(closed, reverse("account_detail", args=(self.bank.id,)))
        self.bank.refresh_from_db()
        self.assertFalse(self.bank.active)
        self.assertIsNotNone(self.bank.closed_at)
        self.assertEqual(self.bank.lifecycle_status, "Closed")
        self.assertContains(
            self.client.get(reverse("account_list"), {"status": "closed"}),
            self.bank.name,
        )
        detail = self.client.get(reverse("account_detail", args=(self.bank.id,)))
        self.assertNotContains(detail, reverse("account_edit", args=(self.bank.id,)))
        self.assertNotContains(detail, reverse("account_archive", args=(self.bank.id,)))
        self.assertRedirects(
            self.client.get(reverse("account_edit", args=(self.bank.id,))),
            reverse("account_detail", args=(self.bank.id,)),
        )

        reopened = self.client.post(archive_url)
        self.assertRedirects(reopened, reverse("account_detail", args=(self.bank.id,)))
        self.bank.refresh_from_db()
        self.assertFalse(self.bank.active)
        self.assertIsNotNone(self.bank.closed_at)

    def test_account_with_nonzero_balance_cannot_be_closed(self):
        self.client.force_login(self.user)
        create_transaction(
            user=self.user,
            kind=Transaction.DEPOSIT,
            account=self.bank,
            amount=Decimal("25.00"),
            narration="Funds",
        )

        response = self.client.post(
            reverse("account_close", args=(self.bank.id,)),
            follow=True,
        )

        self.assertContains(
            response,
            "The account balance must be zero before it can be closed.",
        )
        self.bank.refresh_from_db()
        self.assertTrue(self.bank.active)
        self.assertIsNone(self.bank.closed_at)

    def test_archived_and_closed_accounts_reject_financial_interactions(self):
        self.bank.active = False
        self.bank.save(update_fields=("active",))
        with self.assertRaises(ValidationError):
            create_transaction(
                user=self.user,
                kind=Transaction.DEPOSIT,
                account=self.bank,
                amount=Decimal("10.00"),
                narration="Archived deposit",
            )
        with self.assertRaises(ValidationError):
            create_transfer(
                user=self.user,
                source_account=self.cash,
                destination_account=self.bank,
                amount=Decimal("10.00"),
                narration="Archived destination",
            )

        self.bank.active = True
        self.bank.save(update_fields=("active",))
        self.client.force_login(self.user)
        self.client.post(reverse("account_close", args=(self.bank.id,)))
        self.bank.refresh_from_db()
        with self.assertRaises(ValidationError):
            create_transfer(
                user=self.user,
                source_account=self.bank,
                destination_account=self.cash,
                amount=Decimal("10.00"),
                narration="Closed source",
            )

    def test_profile_updates_avatar_email_and_password(self):
        self.client.force_login(self.user)
        profile_response = self.client.post(
            reverse("profile_settings"),
            {
                "email": "new@example.com",
                "first_name": "Alice",
                "last_name": "Ledger",
                "avatar": SimpleUploadedFile(
                    "avatar.png", b"\x89PNG\r\n\x1a\nprofile-image", content_type="image/png"
                ),
            },
        )
        self.assertRedirects(profile_response, reverse("profile_settings"))
        self.user.refresh_from_db()
        preference = self.user.ledger_preference
        self.assertEqual(self.user.email, "new@example.com")
        self.assertEqual(self.user.get_full_name(), "Alice Ledger")
        self.assertEqual(bytes(preference.avatar_data), b"\x89PNG\r\n\x1a\nprofile-image")

        avatar_response = self.client.get(reverse("profile_avatar"))
        self.assertEqual(avatar_response.status_code, 200)
        self.assertEqual(avatar_response["Content-Type"], "image/png")

        password_response = self.client.post(
            reverse("password_change"),
            {
                "old_password": "password",
                "new_password1": "A-strong-new-password-123",
                "new_password2": "A-strong-new-password-123",
            },
        )
        self.assertRedirects(password_response, reverse("profile_settings"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("A-strong-new-password-123"))
        self.assertEqual(self.client.get(reverse("profile_settings")).status_code, 200)

    def test_profile_pages_require_authentication(self):
        for url_name in ("profile_settings", "profile_avatar", "password_change"):
            with self.subTest(url_name=url_name):
                response = self.client.get(reverse(url_name))
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse("login"), response.url)

    def test_archived_accounts_are_visible_in_archived_and_all_views(self):
        self.bank.active = False
        self.bank.save(update_fields=("active",))
        self.client.force_login(self.user)

        active = self.client.get(reverse("account_list"))
        archived = self.client.get(reverse("account_list"), {"status": "archived"})
        all_accounts = self.client.get(reverse("account_list"), {"status": "all"})

        self.assertNotContains(active, self.bank.name)
        self.assertContains(archived, self.bank.name)
        self.assertContains(all_accounts, self.bank.name)

    def test_authenticated_pages_render_and_are_user_scoped(self):
        other_user = get_user_model().objects.create_user("bob", password="password")
        other_account = Account.objects.create(
            user=other_user, account_code="SECRET", name="Bob Secret Vault"
        )
        self.client.force_login(self.user)

        for url_name in (
            "dashboard", "account_list", "hierarchy", "transaction_list",
            "preferences",
        ):
            with self.subTest(url_name=url_name):
                response = self.client.get(reverse(url_name))
                self.assertEqual(response.status_code, 200)
        dashboard = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard, "Total transactions")
        self.assertContains(dashboard, "Ledger net")
        self.assertContains(dashboard, "Net liabilities")
        self.assertNotContains(dashboard, "Total deposits")
        self.assertNotContains(dashboard, "Total withdrawals")
        response = self.client.get(reverse("account_list"))
        self.assertNotContains(response, other_account.name)


class TransactionDateTimeTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("historian", password="password")
        ensure_user_setup(self.user)
        self.cash = Account.objects.get(user=self.user, account_code="CASH")
        self.client.force_login(self.user)
        self.data = {
            "kind": Transaction.DEPOSIT,
            "account": self.cash.id,
            "amount": "10.00",
            "fee": "0",
            "label": "general",
            "narration": "Historical entry",
        }

    def test_create_historical_transaction_and_filter_history(self):
        page = self.client.get(reverse("transaction_create"))
        self.assertContains(page, 'type="datetime-local"')
        self.assertContains(page, "Time zone: UTC.")
        self.assertIsNone(page.context["form"]["occurred_at"].value())
        self.assertContains(page, "Leave blank to use the current time.")
        newer = create_transaction(
            user=self.user, kind=Transaction.DEPOSIT, account=self.cash,
            amount=1, narration="Newer",
        )

        response = self.client.post(
            reverse("transaction_create"),
            {**self.data, "occurred_at": "2020-05-04T13:27:12"},
        )
        entry = Transaction.objects.get(narration="Historical entry")
        self.assertRedirects(response, reverse("transaction_detail", args=(entry.id,)))
        self.assertEqual(
            entry.occurred_at, datetime(2020, 5, 4, 13, 27, 12, tzinfo=datetime_timezone.utc)
        )
        self.assertTrue(entry.public_id.startswith("20200504-"))
        history = self.client.get(reverse("transaction_list"))
        self.assertEqual(list(history.context["transactions"]), [newer, entry])
        self.assertContains(history, "2020-05-04 13:27")
        filtered = self.client.get(
            reverse("transaction_list"), {"start": "2020-05-04", "end": "2020-05-04"}
        )
        self.assertEqual(list(filtered.context["transactions"]), [entry])

    def test_start_only_filter_uses_user_timezone_boundaries(self):
        preference = ensure_user_setup(self.user)
        preference.year_end_timezone = "Asia/Karachi"
        preference.save(update_fields=("year_end_timezone",))
        before_local_start = create_transaction(
            user=self.user,
            kind=Transaction.DEPOSIT,
            account=self.cash,
            amount=1,
            narration="Before local start",
            occurred_at=datetime(
                2026, 12, 23, 18, 59, tzinfo=datetime_timezone.utc
            ),
        )
        at_local_start = create_transaction(
            user=self.user,
            kind=Transaction.DEPOSIT,
            account=self.cash,
            amount=1,
            narration="At local start",
            occurred_at=datetime(
                2026, 12, 23, 19, 0, tzinfo=datetime_timezone.utc
            ),
        )

        response = self.client.get(
            reverse("transaction_list"),
            {"start": "2026-12-24", "end": ""},
        )

        self.assertEqual(list(response.context["transactions"]), [at_local_start])
        self.assertNotIn(before_local_start, response.context["transactions"])

    def test_edit_date_and_preserve_unmodified_timestamp_precision(self):
        original_time = datetime(2021, 7, 8, 9, 10, 11, 123456, tzinfo=datetime_timezone.utc)
        entry = create_transaction(
            user=self.user, kind=Transaction.DEPOSIT, account=self.cash,
            amount=10, narration="Original", occurred_at=original_time,
        )
        edit_url = reverse("transaction_edit", args=(entry.id,))
        page = self.client.get(edit_url)
        self.assertContains(page, 'value="2021-07-08T09:10:11"')

        response = self.client.post(edit_url, {**self.data, "occurred_at": "2021-07-08T09:10:11"})
        self.assertRedirects(response, reverse("transaction_detail", args=(entry.id,)))
        entry.refresh_from_db()
        self.assertEqual(entry.occurred_at, original_time)
        public_id = entry.public_id

        response = self.client.post(edit_url, {**self.data, "occurred_at": "2019-01-02T03:04"})
        self.assertRedirects(response, reverse("transaction_detail", args=(entry.id,)))
        entry.refresh_from_db()
        self.assertEqual(
            entry.occurred_at, datetime(2019, 1, 2, 3, 4, tzinfo=datetime_timezone.utc)
        )
        self.assertEqual(entry.public_id, public_id)

    def test_blank_or_missing_date_uses_save_time(self):
        for date_data in ({}, {"occurred_at": ""}):
            with self.subTest(date_data=date_data):
                before = timezone.now()
                response = self.client.post(
                    reverse("transaction_create"), {**self.data, **date_data}
                )
                after = timezone.now()
                entry = Transaction.objects.latest("id")
                self.assertRedirects(response, reverse("transaction_detail", args=(entry.id,)))
                self.assertLessEqual(before, entry.occurred_at)
                self.assertLessEqual(entry.occurred_at, after)

        before = timezone.now()
        response = self.client.post(
            reverse("transaction_edit", args=(entry.id,)),
            {**self.data, "occurred_at": ""},
        )
        after = timezone.now()
        self.assertRedirects(response, reverse("transaction_detail", args=(entry.id,)))
        entry.refresh_from_db()
        self.assertLessEqual(before, entry.occurred_at)
        self.assertLessEqual(entry.occurred_at, after)

    def test_invalid_date_is_rejected(self):
        response = self.client.post(
            reverse("transaction_create"), {**self.data, "occurred_at": "not a date"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("occurred_at"))
        self.assertFalse(Transaction.objects.filter(user=self.user).exists())

    def test_timezone_applies_to_input_display_filter_edit_and_export(self):
        preference = ensure_user_setup(self.user)
        preference.year_end_timezone = "Asia/Karachi"
        preference.save()
        response = self.client.post(reverse("transaction_create"), {
            **self.data, "occurred_at": "2020-05-05T00:30:12",
        })
        entry = Transaction.objects.get(narration="Historical entry")
        self.assertRedirects(response, reverse("transaction_detail", args=(entry.id,)))
        self.assertEqual(entry.occurred_at, datetime(2020, 5, 4, 19, 30, 12, tzinfo=datetime_timezone.utc))
        page = self.client.get(reverse("transaction_list"), {"start": "2020-05-05", "end": "2020-05-05"})
        self.assertContains(page, "2020-05-05 00:30")
        self.assertEqual(list(page.context["transactions"]), [entry])
        self.assertContains(self.client.get(reverse("transaction_edit", args=(entry.id,))), 'value="2020-05-05T00:30:12"')
        export = self.client.get(reverse("transactions_export"), {"start": "2020-05-05"})
        self.assertContains(export, "2020-05-05T00:30:12+05:00")
        self.assertContains(
            self.client.get(reverse("account_detail", args=(self.cash.id,))), "2020-05-05 00:30"
        )
        self.assertEqual(timezone.get_current_timezone_name(), "UTC")

    def test_timezone_applies_to_project_and_snapshot_exports(self):
        preference = ensure_user_setup(self.user)
        preference.year_end_timezone = "Asia/Karachi"
        preference.save()
        project = Project.objects.create(user=self.user, code="P", name="Project")
        instant = datetime(2020, 5, 4, 19, 30, tzinfo=datetime_timezone.utc)
        with patch("django.utils.timezone.now", return_value=instant):
            fund_project(project=project, amount=10, narration="Funding")
            snapshot = capture_financial_snapshot(user=self.user, name="Snapshot", ledger_accounts=[self.cash])
        project_csv = self.client.get(reverse("project_export", args=(project.id,)))
        self.assertContains(project_csv, "2020-05-05 00:30:00+05:00")
        snapshot_csv = self.client.get(reverse("snapshot_export", args=(snapshot.id,)))
        self.assertContains(snapshot_csv, "2020-05-05 00:30:00+05:00")
        self.assertIn("snapshot-20200505-003000.csv", snapshot_csv["Content-Disposition"])

    def test_settings_no_longer_offer_balance_hiding(self):
        page = self.client.get(reverse("preferences"))
        self.assertNotContains(page, "hide_balances")
        self.assertContains(page, "Timezone")

    def test_ambiguous_and_nonexistent_local_times_are_rejected(self):
        preference = ensure_user_setup(self.user)
        preference.year_end_timezone = "America/New_York"
        preference.save()
        for value in ("2024-03-10T02:30", "2024-11-03T01:30"):
            with self.subTest(value=value):
                response = self.client.post(reverse("transaction_create"), {
                    **self.data, "occurred_at": value,
                })
                self.assertTrue(response.context["form"].has_error("occurred_at"))
        self.assertFalse(Transaction.objects.filter(user=self.user).exists())

    def test_new_local_transfer_uses_submitted_time_or_now(self):
        preference = ensure_user_setup(self.user)
        preference.year_end_timezone = "Asia/Karachi"
        preference.save()
        bank = Account.objects.create(user=self.user, account_code="BANK", name="Bank")
        data = {
            "source_account": self.cash.id, "destination_account": bank.id,
            "amount": "10", "fee": "1", "label": "general", "narration": "Transfer",
        }
        page = self.client.get(reverse("transfer_create"))
        self.assertContains(page, 'type="datetime-local"')
        self.assertContains(page, "Time zone: Asia/Karachi.")
        response = self.client.post(reverse("transfer_create"), {
            **data, "occurred_at": "2020-05-05T00:30",
        })
        transfer = Transfer.objects.get(narration="Transfer")
        self.assertEqual(response.status_code, 302)
        expected = datetime(2020, 5, 4, 19, 30, tzinfo=datetime_timezone.utc)
        self.assertEqual(transfer.occurred_at, expected)
        self.assertEqual(set(transfer.transactions.values_list("occurred_at", flat=True)), {expected})
        before = timezone.now()
        response = self.client.post(reverse("transfer_create"), {**data, "occurred_at": ""})
        after = timezone.now()
        self.assertEqual(response.status_code, 302)
        self.assertTrue(before <= Transfer.objects.latest("id").occurred_at <= after)
        response = self.client.post(reverse("transfer_create"), {**data, "occurred_at": "invalid"})
        self.assertTrue(response.context["form"].has_error("occurred_at"))
        self.assertEqual(Transfer.objects.count(), 2)


class AccountDetailTests(TestCase):
    def test_account_export_t_layout_timezone_totals_and_access(self):
        user = get_user_model().objects.create_user("export-owner")
        other = get_user_model().objects.create_user("export-other")
        preference = ensure_user_setup(user)
        preference.year_end_timezone = "Asia/Karachi"
        preference.save()
        cash = Account.objects.get(user=user, account_code="CASH")
        cash.name = "=Unsafe account"
        cash.opening_deposit = Decimal("100")
        cash.opening_withdrawal = Decimal("5")
        cash.save()
        instant = datetime(2020, 5, 4, 19, 30, tzinfo=datetime_timezone.utc)
        deposit = create_transaction(
            user=user, account=cash, kind=Transaction.DEPOSIT, amount=20, fee=2,
            narration="=Unsafe narration", occurred_at=instant,
        )
        create_transaction(
            user=user, account=cash, kind=Transaction.WITHDRAWAL, amount=30, fee=3,
            narration="Withdrawal", occurred_at=instant,
        )
        cash.active = False
        cash.save()
        self.client.force_login(user)
        url = reverse("account_export", args=(cash.id,))
        self.assertContains(self.client.get(reverse("account_detail", args=(cash.id,))), url)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
        self.assertEqual(rows[0], ["Account", "CASH", "'=Unsafe account"])
        self.assertEqual(rows[1], ["Timezone", "Asia/Karachi"])
        self.assertEqual(rows[2], ["Opening balance", "95.00", "Current balance", "80.00"])
        self.assertEqual(rows[4], ["Deposits", "", "", "", "Withdrawals and fees"])
        self.assertEqual(rows[6], ["", "", "Opening deposit", "100.00", "", "", "Opening withdrawal", "5.00"])
        self.assertIn(
            ["2020-05-05T00:30:00+05:00", deposit.public_id, "'=Unsafe narration", "20.00"],
            [row[:4] for row in rows[7:-1]],
        )
        self.assertEqual(
            [row[6] for row in rows[7:-1]],
            ["Withdrawal", "Fee: Withdrawal", "Fee: =Unsafe narration"],
        )
        self.assertEqual(rows[-1], ["", "", "Total deposits", "120.00", "", "", "Total withdrawals and fees", "40.00"])
        self.client.force_login(other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_empty_account_export_has_zero_totals(self):
        user = get_user_model().objects.create_user("empty-export-owner")
        ensure_user_setup(user)
        account = Account.objects.get(user=user, account_code="CASH")
        self.client.force_login(user)
        response = self.client.get(reverse("account_export", args=(account.id,)))
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 7)
        self.assertEqual(Decimal(rows[-1][3]), Decimal("0"))
        self.assertEqual(Decimal(rows[-1][7]), Decimal("0"))

    def test_account_ledger_includes_both_transfer_sides_opening_and_fees(self):
        user = get_user_model().objects.create_user("ledger-owner")
        other = get_user_model().objects.create_user("ledger-other")
        ensure_user_setup(user)
        cash = Account.objects.get(user=user, account_code="CASH")
        cash.opening_deposit = Decimal("100")
        cash.opening_withdrawal = Decimal("5")
        cash.save()
        bank = Account.objects.create(user=user, account_code="BANK", name="Bank")
        deposit = create_transaction(user=user, account=cash, kind=Transaction.DEPOSIT,
                                     amount=20, fee=2, narration="Deposit")
        transfer = create_transfer(user=user, source_account=cash, destination_account=bank,
                                   amount=30, fee=3, narration="To bank")
        self.client.force_login(user)
        url = reverse("account_detail", args=(cash.id,))
        self.assertContains(self.client.get(reverse("account_list")), url)
        page = self.client.get(url)
        self.assertContains(page, "Opening deposit")
        self.assertContains(page, "Opening withdrawal")
        self.assertContains(page, "Fee: Deposit")
        self.assertContains(page, "Fee: To bank")
        self.assertContains(page, "80.00")
        self.assertEqual([row["entry"] for row in page.context["deposits"]], [deposit])
        self.assertEqual(len(page.context["withdrawals"]), 3)
        bank_page = self.client.get(reverse("account_detail", args=(bank.id,)))
        self.assertEqual(bank_page.context["deposits"][0]["entry"], transfer.transactions.get(account=bank))
        bank_csv = self.client.get(reverse("account_export", args=(bank.id,)))
        bank_rows = list(csv.reader(io.StringIO(bank_csv.content.decode("utf-8-sig"))))
        self.assertIn(
            [transfer.public_id, "To bank", "30.00"],
            [row[1:4] for row in bank_rows[6:-1]],
        )
        cash_csv = self.client.get(reverse("account_export", args=(cash.id,)))
        cash_rows = list(csv.reader(io.StringIO(cash_csv.content.decode("utf-8-sig"))))
        self.assertIn(
            [transfer.public_id, "To bank", "30.00"],
            [row[5:8] for row in cash_rows[6:-1]],
        )
        cash.active = False
        cash.save()
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.force_login(other)
        self.assertEqual(self.client.get(url).status_code, 404)


class AccountViewGrantTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("share-owner", password="password")
        self.other = get_user_model().objects.create_user("share-other", password="password")
        ensure_user_setup(self.owner)
        ensure_user_setup(self.other)
        self.account = Account.objects.get(user=self.owner, account_code="CASH")
        self.entry = create_transaction(
            user=self.owner,
            account=self.account,
            kind=Transaction.DEPOSIT,
            amount=Decimal("42.00"),
            narration="Shared deposit",
            details="Read-only details",
        )
        self.other_account = Account.objects.get(user=self.other, account_code="CASH")
        self.other_entry = create_transaction(
            user=self.other,
            account=self.other_account,
            kind=Transaction.DEPOSIT,
            amount=Decimal("9.00"),
            narration="Other owner transaction",
        )
        self.attachment = add_attachment(
            user=self.owner,
            transaction_key=self.entry.public_id,
            uploaded_file=SimpleUploadedFile(
                "private-receipt.txt",
                b"private attachment contents",
                content_type="text/plain",
            ),
        )
        self.client.force_login(self.owner)

    def create_invite(self, access_days=7):
        response = self.client.post(
            reverse("account_view_grant_create", args=(self.account.id,)),
            {"access_days": str(access_days)},
        )
        self.assertEqual(response.status_code, 200)
        share_url = response.context["new_share_url"]
        grant = AccountViewGrant.objects.get(account=self.account)
        self.assertIsNone(grant.access_hash)
        return grant, share_url, urlsplit(share_url).path

    def assert_secured_shared_response(self, response):
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")

    def test_owner_can_generate_multiple_invites_but_other_user_cannot(self):
        first_grant, _, _ = self.create_invite(1)
        second_response = self.client.post(
            reverse("account_view_grant_create", args=(self.account.id,)),
            {"access_days": "30"},
        )
        self.assertEqual(second_response.status_code, 200)
        grants = AccountViewGrant.objects.filter(account=self.account)
        self.assertEqual(grants.count(), 2)
        self.assertIsNone(first_grant.access_hash)
        self.assertTrue(all(grant.access_hash is None for grant in grants))

        self.client.force_login(self.other)
        response = self.client.post(
            reverse("account_view_grant_create", args=(self.account.id,)),
            {"access_days": "7"},
        )
        self.assertEqual(response.status_code, 404)

    def test_invite_grants_one_browser_read_only_account_and_transaction_access(self):
        grant, _, invite_path = self.create_invite(7)
        viewer = Client()

        response = viewer.get(invite_path)
        self.assertEqual(response.status_code, 302)
        shared_url = reverse("account_view_detail", args=(grant.access_id,))
        self.assertEqual(response.url, shared_url)
        self.assertIn(f"pledger_view_{grant.access_id.hex}", viewer.cookies)
        grant.refresh_from_db()
        self.assertIsNotNone(grant.consumed_at)
        self.assertIsNotNone(grant.access_hash)
        self.assertAlmostEqual(
            (grant.access_expires_at - grant.consumed_at).total_seconds(),
            timedelta(days=7).total_seconds(),
            delta=1,
        )

        account_page = viewer.get(shared_url)
        self.assertContains(account_page, "Shared deposit")
        self.assertNotContains(account_page, "private-receipt.txt")
        self.assertNotContains(account_page, "Export")
        self.assertNotContains(account_page, "Edit")
        self.assert_secured_shared_response(account_page)

        transaction_url = reverse(
            "account_view_transaction",
            args=(grant.access_id, self.entry.id),
        )
        transaction_page = viewer.get(transaction_url)
        self.assertContains(transaction_page, "Read-only details")
        self.assertNotContains(transaction_page, self.attachment.original_name)
        self.assertNotContains(transaction_page, "attachment_download")
        self.assert_secured_shared_response(transaction_page)

        other_transaction = viewer.get(
            reverse(
                "account_view_transaction",
                args=(grant.access_id, self.other_entry.id),
            )
        )
        self.assertEqual(other_transaction.status_code, 410)
        self.assertContains(
            other_transaction,
            "System detected suspicious behaviour",
            status_code=410,
        )
        self.assertEqual(
            other_transaction.headers["Clear-Site-Data"],
            '"cache"',
        )
        cookie_name = f"pledger_view_{grant.access_id.hex}"
        self.assertEqual(other_transaction.cookies[cookie_name].value, "")
        grant.refresh_from_db()
        self.assertIsNotNone(grant.revoked_at)
        self.assertEqual(grant.revocation_reason, AccountViewGrant.REVOKED_SUSPICIOUS)
        self.assert_secured_shared_response(other_transaction)

        denied_again = viewer.get(shared_url)
        self.assertEqual(denied_again.status_code, 410)
        owner_page = self.client.get(reverse("account_edit", args=(self.account.id,)))
        self.assertContains(owner_page, "Revoked after suspicious activity")

        shared_again = Client().get(invite_path)
        self.assertEqual(shared_again.status_code, 410)
        self.assertContains(shared_again, "Contact the account owner", status_code=410)
        self.assert_secured_shared_response(shared_again)

        attachment_response = viewer.get(
            reverse("attachment_download", args=(self.attachment.id,))
        )
        self.assertEqual(attachment_response.status_code, 302)

    def test_shared_transfer_counterparty_does_not_see_source_subtransactions(self):
        destination = Account.objects.create(
            user=self.owner,
            account_code="TRANSFER-IN",
            name="Transfer destination",
        )
        transfer = create_transfer(
            user=self.owner,
            source_account=self.account,
            destination_account=destination,
            amount=Decimal("25.00"),
            narration="Shared transfer",
        )
        withdrawal = transfer.transactions.get(kind=Transaction.WITHDRAWAL)
        deposit = transfer.transactions.get(kind=Transaction.DEPOSIT)
        breakdown = TransactionBreakdown.objects.create(
            transaction=withdrawal,
            description="Shared allocation",
            amount=Decimal("25.00"),
        )
        destination.active = True
        destination.save(update_fields=("active",))
        self.account = destination
        grant, _, invite_path = self.create_invite()
        viewer = Client()
        viewer.get(invite_path)

        response = viewer.get(
            reverse("account_view_transaction", args=(grant.access_id, deposit.id))
        )

        self.assertNotContains(response, breakdown.description)
        self.assertEqual(withdrawal.breakdowns.count(), 1)
        self.assertEqual(deposit.breakdowns.count(), 0)

    def test_expired_revoked_and_missing_browser_access_are_unavailable(self):
        grant, _, invite_path = self.create_invite(1)
        second_browser = Client()
        second_browser.get(invite_path)
        detail_url = reverse("account_view_detail", args=(grant.access_id,))

        without_cookie = Client().get(detail_url)
        self.assertEqual(without_cookie.status_code, 410)
        self.assert_secured_shared_response(without_cookie)

        grant.refresh_from_db()
        grant.access_expires_at = timezone.now() - timedelta(seconds=1)
        grant.save(update_fields=("access_expires_at",))
        expired = second_browser.get(detail_url)
        self.assertEqual(expired.status_code, 410)
        self.assert_secured_shared_response(expired)

        grant.access_expires_at = timezone.now() + timedelta(days=1)
        grant.save(update_fields=("access_expires_at",))
        revoke_response = self.client.post(
            reverse("account_view_grant_revoke", args=(self.account.id, grant.id))
        )
        self.assertRedirects(
            revoke_response,
            reverse("account_edit", args=(self.account.id,)),
            fetch_redirect_response=False,
        )
        revoked = second_browser.get(detail_url)
        self.assertEqual(revoked.status_code, 410)
        self.assert_secured_shared_response(revoked)

    def test_unconsumed_invite_expires_after_ten_minutes(self):
        grant, _, invite_path = self.create_invite()
        grant.invite_expires_at = timezone.now() - timedelta(seconds=1)
        grant.save(update_fields=("invite_expires_at",))

        response = Client().get(invite_path)

        self.assertEqual(response.status_code, 410)
        self.assertIsNone(AccountViewGrant.objects.get(pk=grant.pk).consumed_at)
        self.assert_secured_shared_response(response)

    def test_closing_an_account_revokes_its_view_grants(self):
        closable = Account.objects.create(
            user=self.owner,
            account_code="SAVINGS",
            name="Savings",
        )
        grant = AccountViewGrant.objects.create(
            account=closable,
            invite_hash="a" * 64,
            access_days=7,
            invite_expires_at=timezone.now() + timedelta(minutes=10),
            access_expires_at=timezone.now() + timedelta(days=7),
        )

        response = self.client.post(reverse("account_close", args=(closable.id,)))

        self.assertRedirects(
            response,
            reverse("account_detail", args=(closable.id,)),
            fetch_redirect_response=False,
        )
        grant.refresh_from_db()
        self.assertIsNotNone(grant.revoked_at)


class TransactionEditingTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("editor", password="password")
        ensure_user_setup(self.user)
        self.cash = Account.objects.get(user=self.user, account_code="CASH")
        self.bank = Account.objects.create(user=self.user, account_code="BANK", name="Bank")
        self.client.force_login(self.user)

    def test_user_can_persist_and_render_fiori_theme(self):
        response = self.client.post(reverse("preferences"), {
            "theme": UserPreference.FIORI_THEME,
            "dark_theme": "on",
            "attachment_limit_mb": "10",
            "year_end_month": "12",
            "year_end_day": "31",
            "year_end_timezone": "UTC",
        })
        self.assertRedirects(response, reverse("preferences"), fetch_redirect_response=False)
        preference = UserPreference.objects.get(user=self.user)
        self.assertEqual(preference.theme, UserPreference.FIORI_THEME)
        self.assertTrue(preference.dark_theme)
        page = self.client.get(reverse("preferences"))
        self.assertContains(page, 'data-design-theme="fiori"', html=False)
        self.assertContains(page, 'data-theme="dark"', html=False)
        self.assertContains(page, "SAP Fiori")
        self.assertContains(page, git_commit_label())

    def test_user_can_persist_and_render_windows_98_theme(self):
        response = self.client.post(reverse("preferences"), {
            "theme": UserPreference.WIN98_THEME,
            "attachment_limit_mb": "10",
            "year_end_month": "12",
            "year_end_day": "31",
            "year_end_timezone": "UTC",
        })
        self.assertRedirects(response, reverse("preferences"), fetch_redirect_response=False)
        preference = UserPreference.objects.get(user=self.user)
        self.assertEqual(preference.theme, UserPreference.WIN98_THEME)
        page = self.client.get(reverse("preferences"))
        self.assertContains(page, 'data-design-theme="win98"', html=False)
        self.assertContains(page, "Windows 98")

    def test_account_links_are_not_underlined(self):
        page = self.client.get(reverse("account_list"))
        self.assertContains(page, 'class="account-link"')

    def test_transaction_tables_show_colored_account_chips_without_type_or_details(self):
        deposit = create_transaction(
            user=self.user,
            kind=Transaction.DEPOSIT,
            account=self.cash,
            amount=10,
            narration="Deposit narration",
            details="Deposit details should not be shown",
        )
        withdrawal = create_transaction(
            user=self.user,
            kind=Transaction.WITHDRAWAL,
            account=self.bank,
            amount=5,
            narration="Withdrawal narration",
            details="Withdrawal details should not be shown",
        )
        for url_name in ("transaction_list", "dashboard"):
            with self.subTest(url_name=url_name):
                response = self.client.get(reverse(url_name))
                self.assertContains(
                    response,
                    '<span class="transaction-account transaction-account-deposit">Cash Account</span>',
                    html=True,
                )
                self.assertContains(
                    response,
                    '<span class="transaction-account transaction-account-withdrawal">Bank</span>',
                    html=True,
                )
                self.assertNotContains(response, deposit.details)
                self.assertNotContains(response, withdrawal.details)
                self.assertNotContains(response, "<th>Type</th>", html=True)
                self.assertNotContains(response, "<th>Details</th>", html=True)

    def test_subtransactions_are_available_in_transaction_edit_menu(self):
        entry = create_transaction(
            user=self.user,
            kind=Transaction.WITHDRAWAL,
            account=self.cash,
            amount=100,
            label="expense",
            narration="Shopping",
        )
        breakdown = TransactionBreakdown.objects.create(
            transaction=entry,
            description="Existing item",
            amount=Decimal("40"),
        )
        edit_url = reverse("transaction_edit", args=(entry.id,))
        response = self.client.get(edit_url)
        self.assertContains(response, "Subtransactions")
        self.assertContains(response, "Existing item")
        self.assertNotContains(response, 'name="breakdowns-1-description"')
        self.assertNotContains(response, 'name="breakdowns-2-description"')
        self.assertNotContains(response, 'name="breakdowns-3-description"')

        response = self.client.post(edit_url, {
            "kind": Transaction.WITHDRAWAL,
            "account": self.cash.id,
            "amount": "100",
            "fee": "0",
            "label": "expense",
            "narration": "Shopping",
            "occurred_at": "",
            "breakdowns-TOTAL_FORMS": "2",
            "breakdowns-INITIAL_FORMS": "1",
            "breakdowns-MIN_NUM_FORMS": "0",
            "breakdowns-MAX_NUM_FORMS": "1000",
            "breakdowns-0-id": str(breakdown.id),
            "breakdowns-0-transaction": str(entry.id),
            "breakdowns-0-description": "Updated item",
            "breakdowns-0-amount": "50",
            "breakdowns-0-DELETE": "",
            "breakdowns-1-id": "",
            "breakdowns-1-transaction": str(entry.id),
            "breakdowns-1-description": "New item",
            "breakdowns-1-amount": "50",
            "breakdowns-1-DELETE": "",
        })
        self.assertRedirects(response, reverse("transaction_detail", args=(entry.id,)))
        breakdown.refresh_from_db()
        self.assertEqual(breakdown.description, "Updated item")
        self.assertEqual(breakdown.amount, Decimal("50"))
        self.assertTrue(entry.breakdowns.filter(description="New item", amount=Decimal("50")).exists())

    def test_expense_subtransactions_validate_total_and_support_crud(self):
        entry = create_transaction(
            user=self.user,
            kind=Transaction.WITHDRAWAL,
            account=self.cash,
            amount=100,
            fee=0,
            label="expense",
            narration="Shopping",
        )
        detail_url = reverse("transaction_detail", args=(entry.id,))
        edit_url = reverse("transaction_edit", args=(entry.id,))
        direct_add = self.client.post(detail_url, {
            "action": "add_breakdown",
            "description": "Groceries",
            "amount": "40",
        })
        self.assertRedirects(direct_add, detail_url)
        self.assertEqual(entry.breakdowns.count(), 1)

        response = self.client.post(edit_url, {
            "kind": Transaction.WITHDRAWAL,
            "account": self.cash.id,
            "amount": "100",
            "fee": "0",
            "label": "expense",
            "narration": "Shopping",
            "occurred_at": "",
            "breakdowns-TOTAL_FORMS": "1",
            "breakdowns-INITIAL_FORMS": "1",
            "breakdowns-MIN_NUM_FORMS": "0",
            "breakdowns-MAX_NUM_FORMS": "1000",
            "breakdowns-0-id": str(entry.breakdowns.get().id),
            "breakdowns-0-description": "Groceries",
            "breakdowns-0-amount": "40",
            "breakdowns-0-DELETE": "",
        })
        self.assertRedirects(response, detail_url)
        breakdown = entry.breakdowns.get()
        self.assertEqual(breakdown.description, "Groceries")
        self.assertEqual(breakdown.amount, Decimal("40"))

        response = self.client.post(edit_url, {
            "kind": Transaction.WITHDRAWAL,
            "account": self.cash.id,
            "amount": "100",
            "fee": "0",
            "label": "expense",
            "narration": "Shopping",
            "occurred_at": "",
            "breakdowns-TOTAL_FORMS": "2",
            "breakdowns-INITIAL_FORMS": "1",
            "breakdowns-MIN_NUM_FORMS": "0",
            "breakdowns-MAX_NUM_FORMS": "1000",
            "breakdowns-0-id": str(breakdown.id),
            "breakdowns-0-description": "Groceries",
            "breakdowns-0-amount": "40",
            "breakdowns-0-DELETE": "",
            "breakdowns-1-id": "",
            "breakdowns-1-description": "Too much",
            "breakdowns-1-amount": "61",
            "breakdowns-1-DELETE": "",
        })
        self.assertContains(response, "cannot exceed")
        self.assertEqual(entry.breakdowns.count(), 1)

        breakdown_edit_url = reverse(
            "transaction_breakdown_edit",
            args=(entry.id, breakdown.id),
        )
        response = self.client.post(breakdown_edit_url, {
            "description": "Food and groceries",
            "amount": "60",
        })
        self.assertRedirects(response, detail_url)
        breakdown.refresh_from_db()
        self.assertEqual(breakdown.description, "Food and groceries")

        response = self.client.post(
            reverse(
                "transaction_breakdown_delete",
                args=(entry.id, breakdown.id),
            )
        )
        self.assertRedirects(response, detail_url)
        self.assertFalse(TransactionBreakdown.objects.filter(id=breakdown.id).exists())

    def test_deposit_transactions_support_subtransactions(self):
        entry = create_transaction(
            user=self.user,
            kind=Transaction.DEPOSIT,
            account=self.cash,
            amount=Decimal("200.00"),
            narration="Client payment",
        )
        detail_url = reverse("transaction_detail", args=(entry.id,))
        response = self.client.get(detail_url)
        self.assertContains(response, "Add subtransaction")
        self.assertContains(response, "Narration")

        add_response = self.client.post(
            detail_url,
            {
                "action": "add_breakdown",
                "description": "Invoice A",
                "amount": "120.00",
            },
        )
        self.assertRedirects(add_response, detail_url)
        self.assertEqual(entry.breakdowns.get().amount, Decimal("120.00"))

        edit_response = self.client.post(
            reverse("transaction_edit", args=(entry.id,)),
            {
                "kind": Transaction.DEPOSIT,
                "account": self.cash.id,
                "amount": "200.00",
                "fee": "0",
                "label": "general",
                "narration": "Client payment",
                "occurred_at": "",
                "breakdowns-TOTAL_FORMS": "1",
                "breakdowns-INITIAL_FORMS": "1",
                "breakdowns-MIN_NUM_FORMS": "0",
                "breakdowns-MAX_NUM_FORMS": "1000",
                "breakdowns-0-id": str(entry.breakdowns.get().id),
                "breakdowns-0-transaction": str(entry.id),
                "breakdowns-0-description": "Invoice A and B",
                "breakdowns-0-amount": "200.00",
                "breakdowns-0-DELETE": "",
            },
        )
        self.assertRedirects(edit_response, detail_url)
        self.assertEqual(entry.breakdowns.get().description, "Invoice A and B")

    def test_local_transfers_support_subtransactions_from_both_sides(self):
        transfer = create_transfer(
            user=self.user,
            source_account=self.cash,
            destination_account=self.bank,
            amount=Decimal("100.00"),
            narration="Move and allocate funds",
        )
        withdrawal = transfer.transactions.get(kind=Transaction.WITHDRAWAL)
        deposit = transfer.transactions.get(kind=Transaction.DEPOSIT)
        detail_url = reverse("transaction_detail", args=(deposit.id,))
        for transfer_entry in (withdrawal, deposit):
            edit_page = self.client.get(
                reverse("transaction_edit", args=(transfer_entry.id,))
            )
            self.assertNotContains(edit_page, "Subtransactions")

        response = self.client.get(detail_url)
        self.assertContains(response, "Add subtransaction")
        add_response = self.client.post(detail_url, {
            "action": "add_breakdown",
            "description": "First invoice",
            "amount": "60.00",
        })
        self.assertRedirects(add_response, detail_url)
        breakdown = withdrawal.breakdowns.get()
        self.assertEqual(breakdown.amount, Decimal("60.00"))
        self.assertFalse(deposit.breakdowns.exists())
        self.assertContains(self.client.get(detail_url), "First invoice")
        self.assertContains(
            self.client.get(reverse("transaction_detail", args=(withdrawal.id,))),
            "First invoice",
        )

        edit_response = self.client.post(
            reverse("transaction_breakdown_edit", args=(deposit.id, breakdown.id)),
            {"description": "Updated invoice", "amount": "80.00"},
        )
        self.assertRedirects(edit_response, detail_url)
        breakdown.refresh_from_db()
        self.assertEqual(breakdown.description, "Updated invoice")
        self.assertEqual(breakdown.amount, Decimal("80.00"))

    def test_transfer_edit_cannot_reduce_amount_below_subtransaction_total(self):
        transfer = create_transfer(
            user=self.user,
            source_account=self.cash,
            destination_account=self.bank,
            amount=Decimal("100.00"),
            narration="Allocated transfer",
        )
        withdrawal = transfer.transactions.get(kind=Transaction.WITHDRAWAL)
        breakdown = TransactionBreakdown.objects.create(
            transaction=withdrawal,
            description="Allocated portion",
            amount=Decimal("80.00"),
        )
        edit_url = reverse("transaction_edit", args=(withdrawal.id,))
        response = self.client.post(edit_url, {
            "source_account": self.cash.id,
            "destination_account": self.bank.id,
            "amount": "50.00",
            "fee": "0",
            "label": "general",
            "narration": "Allocated transfer",
            "occurred_at": "",
        })
        self.assertContains(response, "cannot be less than its subtransaction total")
        transfer.refresh_from_db()
        withdrawal.refresh_from_db()
        self.assertEqual(transfer.amount, Decimal("100.00"))
        self.assertEqual(withdrawal.amount, Decimal("100.00"))

    def test_subtransactions_cannot_make_transaction_amount_too_small(self):
        entry = create_transaction(
            user=self.user,
            kind=Transaction.WITHDRAWAL,
            account=self.cash,
            amount=100,
            narration="Shopping",
        )
        TransactionBreakdown.objects.create(
            transaction=entry,
            description="Groceries",
            amount=Decimal("80"),
        )
        edit_url = reverse("transaction_edit", args=(entry.id,))
        response = self.client.post(edit_url, {
            "kind": Transaction.WITHDRAWAL,
            "account": self.cash.id,
            "amount": "50",
            "fee": "0",
            "label": "expense",
            "narration": "Shopping",
            "occurred_at": "",
            "breakdowns-TOTAL_FORMS": "1",
            "breakdowns-INITIAL_FORMS": "1",
            "breakdowns-MIN_NUM_FORMS": "0",
            "breakdowns-MAX_NUM_FORMS": "1000",
            "breakdowns-0-id": str(entry.breakdowns.get().id),
            "breakdowns-0-description": "Groceries",
            "breakdowns-0-amount": "80",
        })
        entry.refresh_from_db()
        self.assertEqual(entry.amount, Decimal("100"))
        self.assertContains(response, "cannot exceed")

    def test_account_detail_shows_account_context(self):
        self.cash.owner = AccountOwner.objects.create(user=self.user, name="Personal")
        self.cash.save()
        response = self.client.get(reverse("account_detail", args=(self.cash.id,)))
        self.assertContains(response, "CASH")
        self.assertContains(response, "Cash Account")
        self.assertContains(response, "Personal")
        self.assertContains(response, "Entity")
        self.assertNotContains(response, "Visibility")

    def test_regular_transaction_edit_is_visible_and_updates_balance(self):
        entry = create_transaction(
            user=self.user, kind=Transaction.DEPOSIT, account=self.cash,
            amount=10, narration="Original",
        )
        self.cash.active = False
        self.cash.save()
        edit_url = reverse("transaction_edit", args=(entry.id,))
        self.assertNotContains(self.client.get(reverse("transaction_list")), edit_url)
        self.assertNotContains(self.client.get(reverse("transaction_detail", args=(entry.id,))), edit_url)
        blocked = self.client.get(edit_url)
        self.assertRedirects(blocked, reverse("transaction_detail", args=(entry.id,)))
        self.cash.active = True
        self.cash.save(update_fields=("active",))
        response = self.client.post(edit_url, {
            "kind": Transaction.WITHDRAWAL, "account": self.cash.id, "amount": "25",
            "fee": "2", "label": "expense", "narration": "Corrected",
            "occurred_at": "2020-04-03T02:01",
        })
        self.assertRedirects(response, reverse("transaction_detail", args=(entry.id,)))
        entry.refresh_from_db()
        self.assertEqual(entry.narration, "Corrected")
        self.assertEqual(entry.kind, Transaction.WITHDRAWAL)
        self.assertEqual(entry.label, "expense")
        self.assertEqual(self.cash.current_balance, Decimal("-27"))

    def test_transaction_details_support_long_text_and_are_searchable_and_exported(self):
        long_details = "Invoice notes for " + ("a lengthy description " * 40)
        response = self.client.post(reverse("transaction_create"), {
            "kind": Transaction.DEPOSIT,
            "account": self.cash.id,
            "amount": "125.00",
            "fee": "0",
            "label": "general",
            "narration": "Client payment",
            "details": long_details,
            "occurred_at": "",
        })
        entry = Transaction.objects.get(narration="Client payment")
        self.assertRedirects(
            response,
            reverse("transaction_detail", args=(entry.id,)),
        )
        self.assertEqual(entry.details, long_details.strip())
        self.assertContains(self.client.get(
            reverse("transaction_detail", args=(entry.id,))
        ), "Invoice notes")

        search_response = self.client.get(
            reverse("transaction_list"),
            {"search": "lengthy description"},
        )
        self.assertEqual(list(search_response.context["transactions"]), [entry])

        export = self.client.get(reverse("transactions_export"))
        rows = list(csv.DictReader(io.StringIO(export.content.decode("utf-8-sig"))))
        self.assertEqual(rows[0]["Details"], long_details.strip())

        old_entry = create_transaction(
            user=self.user,
            kind=Transaction.WITHDRAWAL,
            account=self.cash,
            amount=10,
            narration="Old transaction",
        )
        self.assertEqual(old_entry.details, "")

    def test_transfer_details_are_kept_in_sync_when_edited(self):
        transfer = create_transfer(
            user=self.user,
            source_account=self.cash,
            destination_account=self.bank,
            amount=10,
            narration="Move funds",
            details="Original transfer details",
        )
        self.assertEqual(
            list(transfer.transactions.values_list("details", flat=True)),
            ["Original transfer details", "Original transfer details"],
        )
        withdrawal = transfer.transactions.get(kind=Transaction.WITHDRAWAL)
        response = self.client.post(
            reverse("transaction_edit", args=(withdrawal.id,)),
            {
                "source_account": self.cash.id,
                "destination_account": self.bank.id,
                "amount": "10",
                "fee": "0",
                "label": "general",
                "narration": "Move funds",
                "details": "Updated transfer details",
                "occurred_at": "",
            },
        )
        self.assertRedirects(
            response,
            reverse("transaction_detail", args=(withdrawal.id,)),
        )
        transfer.refresh_from_db()
        self.assertEqual(transfer.details, "Updated transfer details")
        self.assertEqual(
            set(transfer.transactions.values_list("details", flat=True)),
            {"Updated transfer details"},
        )

    def test_local_transfer_edit_updates_both_entries_and_preserves_ids(self):
        transfer = create_transfer(
            user=self.user, source_account=self.cash, destination_account=self.bank,
            amount=10, fee=1, narration="Original",
        )
        withdrawal = transfer.transactions.get(kind=Transaction.WITHDRAWAL)
        deposit = transfer.transactions.get(kind=Transaction.DEPOSIT)
        attachment = add_attachment(
            user=self.user, transaction_key=transfer.public_id,
            uploaded_file=SimpleUploadedFile("receipt.txt", b"receipt"),
        )
        original_ids = (transfer.public_id, withdrawal.public_id, deposit.public_id)
        self.bank.active = False
        self.bank.save()
        edit_url = reverse("transaction_edit", args=(deposit.id,))
        self.assertNotContains(
            self.client.get(reverse("transaction_list"), {"account": self.bank.id}), edit_url
        )
        self.assertNotContains(
            self.client.get(reverse("transaction_detail", args=(deposit.id,))), edit_url
        )
        self.bank.active = True
        self.bank.save(update_fields=("active",))
        response = self.client.post(edit_url, {
            "source_account": self.cash.id, "destination_account": self.bank.id,
            "amount": "30", "fee": "2", "label": "expense", "narration": "Corrected",
            "occurred_at": "2020-04-03T02:01",
        })
        self.assertRedirects(response, reverse("transaction_detail", args=(deposit.id,)))
        transfer.refresh_from_db()
        withdrawal.refresh_from_db()
        deposit.refresh_from_db()
        self.assertEqual((transfer.public_id, withdrawal.public_id, deposit.public_id), original_ids)
        attachment.refresh_from_db()
        self.assertEqual(attachment.transaction_key, transfer.public_id)
        self.assertEqual(transfer.occurred_at, datetime(2020, 4, 3, 2, 1, tzinfo=datetime_timezone.utc))
        for entry in (withdrawal, deposit):
            self.assertEqual(entry.occurred_at, transfer.occurred_at)
            self.assertEqual(entry.amount, Decimal("30"))
            self.assertEqual(entry.label, "expense")
            self.assertEqual(entry.narration, "Corrected")
        self.assertEqual(withdrawal.fee, Decimal("2"))
        self.assertEqual(deposit.fee, Decimal("0"))
        self.assertEqual(self.cash.current_balance, Decimal("-32"))
        self.assertEqual(self.bank.current_balance, Decimal("30"))

    def test_invalid_or_incomplete_transfer_edit_changes_nothing(self):
        transfer = create_transfer(
            user=self.user, source_account=self.cash, destination_account=self.bank,
            amount=10, narration="Original",
        )
        entry = transfer.transactions.get(kind=Transaction.WITHDRAWAL)
        edit_url = reverse("transaction_edit", args=(entry.id,))
        data = {
            "source_account": self.cash.id, "destination_account": self.cash.id,
            "amount": "50", "fee": "0", "label": "general", "narration": "Changed",
            "occurred_at": "2020-04-03T02:01",
        }
        response = self.client.post(edit_url, data)
        self.assertTrue(response.context["form"].has_error("destination_account"))
        transfer.refresh_from_db()
        self.assertEqual(transfer.amount, Decimal("10"))
        self.assertEqual(list(transfer.transactions.values_list("amount", flat=True)), [Decimal("10")] * 2)

        transfer.transactions.filter(kind=Transaction.DEPOSIT).delete()
        response = self.client.post(edit_url, {**data, "destination_account": self.bank.id})
        self.assertContains(response, "does not have exactly two matching entries")
        transfer.refresh_from_db()
        entry.refresh_from_db()
        self.assertEqual(transfer.amount, Decimal("10"))
        self.assertEqual(entry.amount, Decimal("10"))

    def test_edit_transfer_can_change_accounts(self):
        transfer = create_transfer(
            user=self.user, source_account=self.cash, destination_account=self.bank,
            amount=10, narration="Original",
        )
        entry = transfer.transactions.get(kind=Transaction.WITHDRAWAL)
        response = self.client.post(reverse("transaction_edit", args=(entry.id,)), {
            "source_account": self.bank.id, "destination_account": self.cash.id,
            "amount": "20", "fee": "3", "label": "general",
            "narration": "Reversed", "occurred_at": "",
        })
        self.assertRedirects(response, reverse("transaction_detail", args=(entry.id,)))
        transfer.refresh_from_db()
        self.assertEqual(transfer.source_account, self.bank)
        self.assertEqual(transfer.destination_account, self.cash)
        self.assertEqual(transfer.transactions.get(kind=Transaction.WITHDRAWAL).account, self.bank)
        self.assertEqual(transfer.transactions.get(kind=Transaction.DEPOSIT).account, self.cash)
        self.assertEqual(self.bank.current_balance, Decimal("-23"))
        self.assertEqual(self.cash.current_balance, Decimal("20"))

    def test_edit_is_owner_scoped(self):
        entry = create_transaction(
            user=self.user, kind=Transaction.DEPOSIT, account=self.cash,
            amount=10, narration="Original",
        )
        other = get_user_model().objects.create_user("other-editor", password="password")
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse("transaction_edit", args=(entry.id,))).status_code, 404)
        self.assertEqual(self.client.post(reverse("transaction_edit", args=(entry.id,)), {}).status_code, 404)


class LocalTransferHistoryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("history", password="password")
        ensure_user_setup(self.user)
        self.cash = Account.objects.get(user=self.user, account_code="CASH")
        self.bank = Account.objects.create(user=self.user, account_code="BANK", name="Bank")
        self.transfer = create_transfer(
            user=self.user, source_account=self.cash, destination_account=self.bank,
            amount=50, fee=2, narration="Transfer history",
        )
        self.withdrawal = self.transfer.transactions.get(kind=Transaction.WITHDRAWAL)
        self.deposit = self.transfer.transactions.get(kind=Transaction.DEPOSIT)
        self.client.force_login(self.user)

    def test_transfer_is_visible_once_in_history_dashboard_and_export(self):
        for name, context_name in (("transaction_list", "transactions"), ("dashboard", "recent")):
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertEqual(list(response.context[context_name]), [self.withdrawal])
                self.assertContains(response, self.transfer.public_id)
                self.assertContains(response, "Cash Account")
                self.assertContains(response, "Bank")
                self.assertContains(response, "transfer-account-source")
                self.assertContains(response, "transfer-account-destination")
                self.assertContains(
                    response,
                    '<span class="transfer-account transfer-account-source">Cash Account</span>',
                    html=True,
                )
                self.assertContains(
                    response,
                    '<span class="transfer-account transfer-account-destination">Bank</span>',
                    html=True,
                )
                self.assertNotContains(response, "&rarr;")
        response = self.client.get(reverse("transactions_export"))
        rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Transaction ID"], self.transfer.public_id)
        self.assertEqual(rows[0]["Type"], "Local transfer")
        self.assertEqual(rows[0]["Counterparty account"], "BANK - Bank")
        self.assertEqual(rows[0]["Fee"], "2.00")
        self.assertEqual(self.cash.current_balance, Decimal("-52"))
        self.assertEqual(self.bank.current_balance, Decimal("50"))
        self.assertEqual(self.transfer.transactions.count(), 2)

    def test_filtering_still_finds_each_account_and_kind(self):
        for filters, expected in (
            ({"account": self.cash.id}, self.withdrawal),
            ({"account": self.bank.id}, self.deposit),
            ({"kind": Transaction.WITHDRAWAL}, self.withdrawal),
            ({"kind": Transaction.DEPOSIT}, self.deposit),
            ({"search": self.deposit.public_id}, self.deposit),
        ):
            with self.subTest(filters=filters):
                response = self.client.get(reverse("transaction_list"), filters)
                self.assertEqual(list(response.context["transactions"]), [expected])
                self.assertContains(response, self.transfer.public_id)
        response = self.client.get(reverse("transactions_export"), {"account": self.bank.id})
        rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Account number"], "BANK")
        self.assertEqual(rows[0]["Counterparty account"], "CASH - Cash Account")
        self.assertEqual(rows[0]["Transaction ID"], self.transfer.public_id)
        detail = self.client.get(reverse("transaction_detail", args=(self.deposit.id,)))
        self.assertContains(detail, f"Transaction {self.transfer.public_id}")
        self.assertContains(detail, "<strong>Fee</strong><br>2.00", html=True)

    def test_unpaired_transfer_entry_remains_visible(self):
        self.withdrawal.delete()
        self.assertEqual(list(filtered_transactions(self.user, {})), [self.deposit])


class YearEndClosingTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("year-end", password="password")
        self.preference = ensure_user_setup(self.user)
        self.account = Account.objects.get(user=self.user, account_code="CASH")
        self.client.force_login(self.user)
        self.start = datetime(2026, 1, 1, tzinfo=datetime_timezone.utc)
        with patch("django.utils.timezone.now", return_value=self.start):
            self.account.annual_reset = True
            self.account.save()

    def add_entry(self, kind, amount, occurred_at, account=None, fee=0):
        return create_transaction(
            user=self.user, account=account or self.account, kind=kind,
            amount=amount, fee=fee, narration="Original", occurred_at=occurred_at,
        )

    def test_closing_catches_up_at_boundary_without_duplicates(self):
        self.add_entry(
            Transaction.DEPOSIT, 5000,
            datetime(2026, 12, 31, 23, 59, tzinfo=datetime_timezone.utc),
        )
        self.add_entry(
            Transaction.DEPOSIT, 300,
            datetime(2027, 1, 1, tzinfo=datetime_timezone.utc),
        )
        boundary = datetime(2027, 1, 1, tzinfo=datetime_timezone.utc)
        process_due_year_ends(user=self.user, now=boundary)
        process_due_year_ends(user=self.user, now=boundary)
        closing = Transaction.objects.get(account=self.account, closing_boundary=boundary)
        self.assertEqual(closing.narration, "YEAR END CLOSING")
        self.assertEqual(closing.kind, Transaction.WITHDRAWAL)
        self.assertEqual(closing.amount, Decimal("5000"))
        self.assertEqual(self.account.current_balance, Decimal("300"))
        self.assertEqual(Transaction.objects.filter(closing_boundary__isnull=False).count(), 1)

        process_due_year_ends(
            user=self.user, now=datetime(2029, 1, 1, tzinfo=datetime_timezone.utc)
        )
        closings = list(self.account.transactions.filter(
            closing_boundary__isnull=False
        ).order_by("closing_boundary"))
        self.assertEqual([entry.amount for entry in closings], [Decimal("5000"), Decimal("300"), Decimal("0")])
        self.assertEqual(self.account.current_balance, Decimal("0"))

    def test_recalculates_all_later_closings_after_backdated_changes(self):
        entry = self.add_entry(
            Transaction.WITHDRAWAL, 100,
            datetime(2026, 7, 1, tzinfo=datetime_timezone.utc), fee=5,
        )
        process_due_year_ends(
            user=self.user, now=datetime(2028, 1, 1, tzinfo=datetime_timezone.utc)
        )
        closings = self.account.transactions.filter(closing_boundary__isnull=False).order_by(
            "closing_boundary"
        )
        self.assertEqual(list(closings.values_list("amount", flat=True)), [Decimal("105"), Decimal("0")])
        self.assertEqual(closings.first().kind, Transaction.DEPOSIT)
        entry.amount = Decimal("200")
        entry.save()
        self.assertEqual(list(closings.values_list("amount", flat=True)), [Decimal("205"), Decimal("0")])
        entry.delete()
        self.assertEqual(list(closings.values_list("amount", flat=True)), [Decimal("0"), Decimal("0")])
        self.account.opening_deposit = Decimal("75")
        self.account.save()
        self.assertEqual(list(closings.values_list("amount", flat=True)), [Decimal("75"), Decimal("0")])
        self.assertEqual(self.account.current_balance, Decimal("0"))

    def test_moving_a_backdated_entry_recalculates_both_accounts(self):
        with patch("django.utils.timezone.now", return_value=self.start):
            other = Account.objects.create(
                user=self.user, account_code="OTHER", name="Other", annual_reset=True
            )
        entry = self.add_entry(
            Transaction.DEPOSIT, 100, datetime(2026, 3, 1, tzinfo=datetime_timezone.utc)
        )
        process_due_year_ends(
            user=self.user, now=datetime(2027, 1, 1, tzinfo=datetime_timezone.utc)
        )
        entry.account = other
        entry.save()
        self.assertEqual(self.account.current_balance, Decimal("0"))
        self.assertEqual(other.current_balance, Decimal("0"))
        self.assertEqual(
            self.account.transactions.get(closing_boundary__isnull=False).amount, Decimal("0")
        )
        self.assertEqual(
            other.transactions.get(closing_boundary__isnull=False).amount, Decimal("100")
        )

    def test_existing_snapshots_remain_frozen(self):
        self.add_entry(
            Transaction.DEPOSIT, 50, datetime(2026, 3, 1, tzinfo=datetime_timezone.utc)
        )
        snapshot = capture_financial_snapshot(
            user=self.user, name="Before close", ledger_accounts=[self.account]
        )
        process_due_year_ends(
            user=self.user, now=datetime(2027, 1, 1, tzinfo=datetime_timezone.utc)
        )
        snapshot.refresh_from_db()
        self.assertEqual(snapshot.ledger_net_value, Decimal("50"))
        self.assertEqual(self.account.current_balance, Decimal("0"))

    def test_settings_timezone_reschedules_future_closing(self):
        with patch("django.utils.timezone.now", return_value=self.start):
            response = self.client.post(reverse("preferences"), {
                "attachment_limit_mb": "10", "year_end_month": "6",
                "year_end_day": "30", "year_end_timezone": "Asia/Karachi",
            })
        self.assertRedirects(response, reverse("preferences"), fetch_redirect_response=False)
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.next_year_end_closing,
            datetime(2026, 6, 30, 19, 0, tzinfo=datetime_timezone.utc),
        )
        self.add_entry(
            Transaction.DEPOSIT, 50, datetime(2026, 6, 30, 18, 59, tzinfo=datetime_timezone.utc)
        )
        process_due_year_ends(
            user=self.user, now=datetime(2026, 6, 30, 18, 59, tzinfo=datetime_timezone.utc)
        )
        self.assertFalse(self.account.transactions.filter(closing_boundary__isnull=False).exists())
        process_due_year_ends(
            user=self.user, now=datetime(2026, 6, 30, 19, 0, tzinfo=datetime_timezone.utc)
        )
        self.assertEqual(self.account.current_balance, Decimal("0"))

    def test_bad_settings_are_rejected(self):
        for month, day, zone in (("2", "29", "UTC"), ("13", "1", "UTC"), ("6", "30", "Invalid/Zone")):
            with self.subTest(month=month, day=day, zone=zone):
                response = self.client.post(reverse("preferences"), {
                    "attachment_limit_mb": "10", "year_end_month": month,
                    "year_end_day": day, "year_end_timezone": zone,
                })
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["form"].errors)

    def test_generated_entries_are_protected_and_catch_up_on_request(self):
        self.add_entry(
            Transaction.DEPOSIT, 10, datetime(2026, 5, 1, tzinfo=datetime_timezone.utc)
        )
        with patch("django.utils.timezone.now", return_value=datetime(2027, 1, 1, tzinfo=datetime_timezone.utc)):
            self.client.force_login(self.user)
            self.client.get(reverse("transaction_list"))
        closing = self.account.transactions.get(closing_boundary__isnull=False)
        edit_url = reverse("transaction_edit", args=(closing.id,))
        delete_url = reverse("transaction_delete", args=(closing.id,))
        detail = self.client.get(reverse("transaction_detail", args=(closing.id,)))
        self.assertNotContains(detail, edit_url)
        self.assertNotContains(detail, delete_url)
        self.assertEqual(self.client.post(edit_url, {}).status_code, 302)
        self.assertEqual(self.client.post(delete_url).status_code, 302)
        self.assertTrue(Transaction.objects.filter(pk=closing.pk).exists())

    def test_command_processes_due_accounts(self):
        with patch("django.utils.timezone.now", return_value=datetime(2027, 1, 1, tzinfo=datetime_timezone.utc)):
            call_command("close_financial_years", stdout=io.StringIO())
        self.assertEqual(self.account.transactions.filter(closing_boundary__isnull=False).count(), 1)


class ProjectLedgerTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("project-owner", password="password")
        ensure_user_setup(self.user)
        self.cash = Account.objects.get(user=self.user, account_code="CASH")
        self.project = Project.objects.create(
            user=self.user, code="SOLAR", name="Solar installation"
        )
        self.vendor = ProjectAccount.objects.create(
            project=self.project, name="Panel vendor", category=ProjectAccount.VENDOR
        )
        self.other_project = Project.objects.create(
            user=self.user, code="OFFICE", name="Office renovation"
        )
        self.other_vendor = ProjectAccount.objects.create(
            project=self.other_project, name="Office vendor", category=ProjectAccount.VENDOR
        )

    def test_funding_adds_only_to_project_pool(self):
        funding = fund_project(
            project=self.project,
            amount=Decimal("1000.00"),
            narration="Fund solar project",
        )
        self.cash.refresh_from_db()
        self.project.refresh_from_db()

        self.assertEqual(self.cash.current_balance, Decimal("0.00"))
        self.assertEqual(self.project.funded_amount, Decimal("1000.00"))
        self.assertEqual(self.project.available_balance, Decimal("1000.00"))
        self.assertIsNone(funding.source_account_id)
        self.assertIsNone(funding.source_transaction_id)
        self.assertFalse(Transaction.objects.filter(user=self.user).exists())

    def test_pool_allocates_and_reallocates_inside_project(self):
        fund_project(
            project=self.project,
            amount=Decimal("600.00"),
            narration="Initial funding",
        )
        create_project_entry(
            project=self.project,
            source_account=None,
            destination_account=self.vendor,
            amount=Decimal("250.00"),
            narration="Vendor allocation",
        )
        installer = ProjectAccount.objects.create(
            project=self.project,
            name="Installer",
            category=ProjectAccount.CONTRACTOR,
        )
        create_project_entry(
            project=self.project,
            source_account=self.vendor,
            destination_account=installer,
            amount=Decimal("50.00"),
            narration="Move allocation",
        )

        self.assertEqual(self.project.available_balance, Decimal("350.00"))
        self.assertEqual(self.vendor.balance, Decimal("200.00"))
        self.assertEqual(installer.balance, Decimal("50.00"))
        self.assertEqual(self.cash.current_balance, Decimal("0.00"))

    def test_insufficient_and_cross_project_entries_are_rejected_atomically(self):
        fund_project(
            project=self.project,
            amount=Decimal("100.00"),
            narration="Funding",
        )
        with self.assertRaises(ValidationError):
            create_project_entry(
                project=self.project,
                source_account=None,
                destination_account=self.vendor,
                amount=Decimal("101.00"),
                narration="Over allocation",
            )
        with self.assertRaises(ValidationError):
            create_project_entry(
                project=self.project,
                source_account=None,
                destination_account=self.other_vendor,
                amount=Decimal("10.00"),
                narration="Cross project",
            )
        self.assertEqual(ProjectEntry.objects.filter(project=self.project).count(), 0)
        self.assertEqual(self.project.available_balance, Decimal("100.00"))

    def test_project_funding_is_not_exposed_as_main_ledger_transaction(self):
        funding = fund_project(
            project=self.project,
            amount=Decimal("75.00"),
            narration="Independent project funding",
        )
        self.client.force_login(self.user)

        transaction_list = self.client.get(reverse("transaction_list"))
        self.assertNotContains(transaction_list, "Independent project funding")
        self.assertFalse(
            Transaction.objects.filter(user=self.user, narration="Independent project funding").exists()
        )
        self.assertIsNone(funding.source_transaction_id)

    def test_project_entry_can_be_reversed_and_not_reversed_twice(self):
        fund_project(project=self.project, amount=Decimal("100.00"), narration="Funding")
        entry = create_project_entry(
            project=self.project,
            source_account=None,
            destination_account=self.vendor,
            amount=Decimal("40.00"),
            narration="Vendor allocation",
        )

        reversal = reverse_project_entry(project=self.project, entry=entry)
        self.assertEqual(reversal.reverses_id, entry.id)
        self.assertEqual(reversal.source_account, self.vendor)
        self.assertIsNone(reversal.destination_account)
        self.assertEqual(self.vendor.balance, Decimal("0.00"))
        self.assertEqual(self.project.available_balance, Decimal("100.00"))
        with self.assertRaises(ValidationError):
            reverse_project_entry(project=self.project, entry=entry)

    def test_project_entry_has_detail_page_with_attachment_and_subtransaction(self):
        fund_project(project=self.project, amount="100.00", narration="Funding")
        entry = create_project_entry(
            project=self.project,
            source_account=None,
            destination_account=self.vendor,
            amount="40.00",
            narration="Vendor allocation",
        )
        self.client.force_login(self.user)
        url = reverse("project_entry_detail", args=(self.project.id, entry.id))

        response = self.client.post(
            url,
            {
                "action": "add_breakdown",
                "description": "Materials",
                "amount": "15.00",
            },
        )
        self.assertRedirects(response, url)
        self.assertEqual(
            ProjectTransactionBreakdown.objects.get(entry=entry).amount,
            Decimal("15.00"),
        )

        response = self.client.post(
            url,
            {
                "action": "upload_attachment",
                "attachment": SimpleUploadedFile(
                    "project.pdf",
                    b"%PDF project proof",
                    content_type="application/pdf",
                ),
            },
        )
        self.assertRedirects(response, url)
        attachment = ProjectTransactionAttachment.objects.get(entry=entry)
        self.assertEqual(
            decompress_attachment_data(attachment.file_data),
            b"%PDF project proof",
        )
        detail = self.client.get(url)
        self.assertContains(detail, "Materials")
        self.assertContains(detail, "project.pdf")

    def test_project_subtransaction_cannot_exceed_transaction(self):
        fund_project(project=self.project, amount="100.00", narration="Funding")
        entry = create_project_entry(
            project=self.project,
            source_account=None,
            destination_account=self.vendor,
            amount="40.00",
            narration="Vendor allocation",
        )
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("project_entry_detail", args=(self.project.id, entry.id)),
            {
                "action": "add_breakdown",
                "description": "Too much",
                "amount": "41.00",
            },
        )

        self.assertContains(
            response,
            "cannot exceed the project transaction amount",
        )
        self.assertFalse(entry.breakdowns.exists())

    def test_project_membership_chat_and_entry_proposal(self):
        collaborator = get_user_model().objects.create_user(
            "project-collaborator",
            password="password",
        )
        user_a, user_b = Contact.user_pair(self.user, collaborator)
        Contact.objects.create(
            requester=self.user,
            user_a=user_a,
            user_b=user_b,
            status=Contact.ACCEPTED,
        )
        membership = ProjectMembership.objects.create(
            project=self.project,
            user=collaborator,
            granted_by=self.user,
        )
        conversation = ProjectConversation.objects.create(project=self.project)
        fund_project(project=self.project, amount="100.00", narration="Funding")
        self.client.force_login(collaborator)

        list_page = self.client.get(reverse("project_list"))
        self.assertContains(list_page, self.project.name)
        project_page = self.client.get(
            reverse("project_detail", args=(self.project.id,))
        )
        self.assertContains(project_page, "Project chat")
        self.assertNotContains(
            project_page,
            reverse("project_fund", args=(self.project.id,)),
        )

        response = self.client.post(
            reverse("project_chat", args=(self.project.id,)),
            {
                "action": "project_request",
                "request_type": ProjectRequest.ENTRY,
                "amount": "30.00",
                "narration": "Allocate to vendor",
                "destination_account": self.vendor.id,
                "client_id": "project-entry-proposal",
            },
        )
        self.assertRedirects(
            response,
            reverse("project_chat", args=(self.project.id,)) + "#project-message-1",
            fetch_redirect_response=False,
        )
        request_record = ProjectRequest.objects.get()
        self.assertEqual(request_record.status, ProjectRequest.PENDING)
        self.assertFalse(
            ProjectEntry.objects.filter(
                project=self.project,
                narration="Allocate to vendor",
            ).exists()
        )

        self.client.force_login(self.user)
        self.client.post(
            reverse(
                "project_request_review",
                args=(request_record.id, "accept"),
            )
        )
        request_record.refresh_from_db()
        self.assertEqual(request_record.status, ProjectRequest.ACCEPTED)
        self.assertTrue(
            ProjectEntry.objects.filter(
                project=self.project,
                narration="Allocate to vendor",
                amount=Decimal("30.00"),
            ).exists()
        )

        self.client.post(
            reverse(
                "project_member_revoke",
                args=(self.project.id, membership.id),
            )
        )
        self.client.force_login(collaborator)
        self.assertEqual(
            self.client.get(
                reverse("project_chat", args=(self.project.id,))
            ).status_code,
            404,
        )

    def test_project_entry_delete_rolls_back_if_balance_would_be_negative(self):
        fund_project(project=self.project, amount=Decimal("100.00"), narration="Funding")
        entry = create_project_entry(
            project=self.project,
            source_account=None,
            destination_account=self.vendor,
            amount=Decimal("60.00"),
            narration="Vendor allocation",
        )
        receiver = ProjectAccount.objects.create(
            project=self.project,
            name="Receiver",
            category=ProjectAccount.OTHER,
        )
        create_project_entry(
            project=self.project,
            source_account=self.vendor,
            destination_account=receiver,
            amount=Decimal("50.00"),
            narration="Move funds",
        )

        with self.assertRaises(ValidationError):
            delete_project_entry(project=self.project, entry=entry)
        self.assertTrue(ProjectEntry.objects.filter(pk=entry.pk).exists())
        self.assertEqual(self.vendor.balance, Decimal("10.00"))

        entry_to_pool = create_project_entry(
            project=self.project,
            source_account=self.vendor,
            destination_account=None,
            amount=Decimal("10.00"),
            narration="Return vendor balance",
        )
        delete_project_entry(project=self.project, entry=entry_to_pool)
        self.assertFalse(ProjectEntry.objects.filter(pk=entry_to_pool.pk).exists())
        self.assertEqual(self.vendor.balance, Decimal("10.00"))

    def test_project_detail_shows_all_internal_entries_and_controls(self):
        fund_project(project=self.project, amount=Decimal("100.00"), narration="Funding")
        first_entry = create_project_entry(
            project=self.project,
            source_account=None,
            destination_account=self.vendor,
            amount=Decimal("1.00"),
            narration="First allocation",
        )
        for index in range(31):
            create_project_entry(
                project=self.project,
                source_account=self.vendor,
                destination_account=None,
                amount=Decimal("0.01"),
                narration=f"Return {index}",
            )
        self.client.force_login(self.user)

        response = self.client.get(reverse("project_detail", args=(self.project.id,)))
        self.assertContains(response, "First allocation")
        self.assertContains(response, "Return 30")
        self.assertContains(
            response,
            reverse("project_entry_reverse", args=(self.project.id, first_entry.id)),
        )
        self.assertContains(
            response,
            reverse("project_entry_delete", args=(self.project.id, first_entry.id)),
        )

    def test_archived_projects_are_visible_in_archived_and_all_views(self):
        self.project.active = False
        self.project.save(update_fields=("active",))
        self.client.force_login(self.user)

        active = self.client.get(reverse("project_list"))
        archived = self.client.get(reverse("project_list"), {"status": "archived"})
        all_projects = self.client.get(reverse("project_list"), {"status": "all"})

        self.assertNotContains(active, self.project.name)
        self.assertContains(archived, self.project.name)
        self.assertContains(all_projects, self.project.name)

    def test_only_archived_owned_projects_can_be_deleted(self):
        funding = fund_project(
            project=self.project,
            amount=Decimal("100.00"),
            narration="Opening project funding",
        )
        entry = create_project_entry(
            project=self.project,
            source_account=None,
            destination_account=self.vendor,
            amount=Decimal("25.00"),
            narration="Initial allocation",
        )
        self.client.force_login(self.user)
        delete_url = reverse("project_delete", args=(self.project.id,))

        self.assertEqual(self.client.post(delete_url).status_code, 404)
        self.assertTrue(Project.objects.filter(pk=self.project.pk).exists())

        self.project.active = False
        self.project.save(update_fields=("active",))
        detail = self.client.get(reverse("project_detail", args=(self.project.id,)))
        self.assertContains(detail, delete_url)
        self.assertContains(detail, "Permanently delete this archived project")
        self.assertEqual(self.client.get(delete_url).status_code, 405)

        other = get_user_model().objects.create_user("other-project-owner")
        foreign_project = Project.objects.create(
            user=other,
            code="FOREIGN",
            name="Foreign project",
            active=False,
        )
        self.assertEqual(
            self.client.post(reverse("project_delete", args=(foreign_project.id,))).status_code,
            404,
        )

        response = self.client.post(delete_url)

        self.assertRedirects(
            response,
            f"{reverse('project_list')}?status=archived",
            fetch_redirect_response=False,
        )
        self.assertFalse(Project.objects.filter(pk=self.project.pk).exists())
        self.assertFalse(ProjectFunding.objects.filter(pk=funding.pk).exists())
        self.assertFalse(ProjectEntry.objects.filter(pk=entry.pk).exists())
        self.assertFalse(ProjectAccount.objects.filter(pk=self.vendor.pk).exists())

    def test_project_pages_are_owner_scoped_and_create_workflow(self):
        self.client.force_login(self.user)
        create_response = self.client.post(
            reverse("project_create"),
            {
                "code": "ROOF",
                "name": "Roof",
                "description": "Repair roof",
                "opening_funding": "25000.00",
                "opening_narration": "Initial roof budget",
            },
        )
        roof = Project.objects.get(user=self.user, code="ROOF")
        self.assertRedirects(create_response, reverse("project_detail", args=(roof.id,)))
        self.assertEqual(roof.available_balance, Decimal("25000.00"))
        self.assertEqual(self.cash.current_balance, Decimal("0.00"))
        self.assertEqual(self.client.get(reverse("project_detail", args=(roof.id,))).status_code, 200)

        account_response = self.client.post(
            reverse("project_account_create", args=(roof.id,)),
            {"name": "Roof vendor", "category": ProjectAccount.VENDOR},
        )
        self.assertRedirects(account_response, reverse("project_detail", args=(roof.id,)))

        other = get_user_model().objects.create_user("other-project-user", password="password")
        private_project = Project.objects.create(user=other, code="PRIVATE", name="Private")
        self.assertEqual(
            self.client.get(reverse("project_detail", args=(private_project.id,))).status_code,
            404,
        )


class InvestmentLedgerTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("investor", password="password")
        self.investment = InvestmentAccount.objects.create(
            user=self.user,
            name="PSX Portfolio",
            platform_type=InvestmentAccount.PSX,
            institution="Sample Broker",
            reference="PK-1001",
        )
        self.primary = InvestmentBalanceAccount.objects.create(
            investment=self.investment,
            name="Main account",
            opening_balance=Decimal("100000.00"),
        )
        self.fund = InvestmentBalanceAccount.objects.create(
            investment=self.investment,
            name="Managed fund",
            opening_balance=Decimal("25000.00"),
        )

    def test_balances_and_signed_adjustments_roll_up_to_investment_total(self):
        record_investment_balance_adjustment(
            account=self.primary,
            amount=Decimal("7500.00"),
            narration="Portfolio value increased",
        )
        record_investment_balance_adjustment(
            account=self.primary,
            amount=Decimal("-2500.00"),
            narration="Withdrawal reflected in broker balance",
        )
        record_investment_balance_adjustment(
            account=self.fund,
            amount=Decimal("1500.00"),
            narration="Monthly statement change",
        )

        self.primary.refresh_from_db()
        self.fund.refresh_from_db()
        self.assertEqual(self.primary.current_balance, Decimal("105000.00"))
        self.assertEqual(self.fund.current_balance, Decimal("26500.00"))
        self.assertEqual(self.investment.total_value, Decimal("131500.00"))
        self.assertEqual(self.investment.account_count, 2)

    def test_payout_reduces_balance_and_tracks_simple_return(self):
        payout = record_investment_payout(
            account=self.primary,
            kind=InvestmentPayout.DIVIDEND,
            amount=Decimal("5000.00"),
            narration="Quarterly dividend",
        )

        self.assertEqual(payout.kind, InvestmentPayout.DIVIDEND)
        self.assertEqual(self.primary.current_balance, Decimal("95000.00"))
        self.assertEqual(self.primary.total_payouts, Decimal("5000.00"))
        self.assertEqual(self.primary.total_return, Decimal("0.00"))

        record_investment_balance_adjustment(
            account=self.primary,
            amount=Decimal("8000.00"),
            narration="Market value increase",
        )
        self.assertEqual(self.primary.current_balance, Decimal("103000.00"))
        self.assertEqual(self.primary.total_return, Decimal("8000.00"))
        self.assertEqual(self.investment.total_payouts, Decimal("5000.00"))
        self.assertEqual(self.investment.total_return, Decimal("8000.00"))

    def test_non_positive_payout_is_rejected(self):
        with self.assertRaises(ValidationError):
            record_investment_payout(
                account=self.primary,
                kind=InvestmentPayout.INTEREST,
                amount=Decimal("0.00"),
                narration="Invalid payout",
            )
        self.assertFalse(InvestmentPayout.objects.exists())
        self.assertEqual(self.primary.current_balance, Decimal("100000.00"))

        with self.assertRaises(ValidationError):
            record_investment_payout(
                account=self.primary,
                kind=InvestmentPayout.WITHDRAWAL,
                amount=Decimal("100000.01"),
                narration="Overdraw",
            )
        self.assertFalse(InvestmentPayout.objects.exists())

    def test_zero_adjustment_is_rejected_without_changing_balance(self):
        with self.assertRaises(ValidationError):
            record_investment_balance_adjustment(
                account=self.primary,
                amount=Decimal("0.00"),
                narration="No change",
            )
        self.assertFalse(InvestmentBalanceAdjustment.objects.exists())
        self.assertEqual(self.primary.current_balance, Decimal("100000.00"))

    def test_adjustments_and_payouts_can_be_edited_and_deleted(self):
        adjustment = record_investment_balance_adjustment(
            account=self.primary,
            amount=Decimal("8000.00"),
            narration="Initial increase",
        )
        payout = record_investment_payout(
            account=self.primary,
            kind=InvestmentPayout.DIVIDEND,
            amount=Decimal("3000.00"),
            narration="Initial dividend",
        )
        self.client.force_login(self.user)

        adjustment_response = self.client.post(
            reverse(
                "investment_balance_adjustment_edit",
                args=(self.investment.id, adjustment.id),
            ),
            {"amount": "10000.00", "narration": "Corrected increase"},
        )
        self.assertRedirects(
            adjustment_response,
            reverse("investment_detail", args=(self.investment.id,)),
        )
        payout_response = self.client.post(
            reverse("investment_payout_edit", args=(self.investment.id, payout.id)),
            {
                "kind": InvestmentPayout.INTEREST,
                "amount": "4000.00",
                "narration": "Corrected interest",
            },
        )
        self.assertRedirects(
            payout_response,
            reverse("investment_detail", args=(self.investment.id,)),
        )
        adjustment.refresh_from_db()
        payout.refresh_from_db()
        self.assertEqual(adjustment.amount, Decimal("10000.00"))
        self.assertEqual(payout.kind, InvestmentPayout.INTEREST)
        self.assertEqual(payout.amount, Decimal("4000.00"))
        self.assertEqual(self.primary.current_balance, Decimal("106000.00"))
        self.assertEqual(self.primary.total_return, Decimal("10000.00"))

        delete_payout = self.client.post(
            reverse("investment_payout_delete", args=(self.investment.id, payout.id))
        )
        delete_adjustment = self.client.post(
            reverse(
                "investment_balance_adjustment_delete",
                args=(self.investment.id, adjustment.id),
            )
        )
        self.assertRedirects(
            delete_payout,
            reverse("investment_detail", args=(self.investment.id,)),
        )
        self.assertRedirects(
            delete_adjustment,
            reverse("investment_detail", args=(self.investment.id,)),
        )
        self.assertFalse(InvestmentPayout.objects.filter(pk=payout.id).exists())
        self.assertFalse(
            InvestmentBalanceAdjustment.objects.filter(pk=adjustment.id).exists()
        )
        self.assertEqual(self.primary.current_balance, Decimal("100000.00"))

    def test_history_edits_are_owner_scoped_and_deletes_require_post(self):
        adjustment = record_investment_balance_adjustment(
            account=self.primary,
            amount=Decimal("100.00"),
            narration="Owned record",
        )
        payout = record_investment_payout(
            account=self.primary,
            kind=InvestmentPayout.OTHER,
            amount=Decimal("50.00"),
            narration="Owned payout",
        )
        other = get_user_model().objects.create_user("history-intruder", password="password")
        self.client.force_login(other)

        self.assertEqual(
            self.client.get(
                reverse(
                    "investment_balance_adjustment_edit",
                    args=(self.investment.id, adjustment.id),
                )
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("investment_payout_delete", args=(self.investment.id, payout.id))
            ).status_code,
            404,
        )
        self.assertTrue(InvestmentBalanceAdjustment.objects.filter(pk=adjustment.id).exists())
        self.assertTrue(InvestmentPayout.objects.filter(pk=payout.id).exists())

        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get(
                reverse(
                    "investment_balance_adjustment_delete",
                    args=(self.investment.id, adjustment.id),
                )
            ).status_code,
            405,
        )

    def test_investment_pages_are_user_scoped_and_show_simplified_actions(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("investment_detail", args=(self.investment.id,)))
        self.assertNotContains(response, "PSX broker")
        self.assertContains(
            response,
            reverse("investment_balance_account_create", args=(self.investment.id,)),
        )
        self.assertContains(
            response,
            reverse(
                "investment_balance_adjustment_create",
                args=(self.investment.id, self.primary.id),
            ),
        )
        self.assertContains(
            response,
            reverse(
                "investment_payout_create",
                args=(self.investment.id, self.primary.id),
            ),
        )
        list_response = self.client.get(reverse("investment_list"))
        self.assertContains(list_response, "Total investments")
        self.assertContains(list_response, self.investment.total_value)
        self.assertNotContains(list_response, "PSX broker")
        self.assertNotContains(response, "Record trade")
        self.assertNotContains(response, "Update valuation")

        other = get_user_model().objects.create_user("other-investor", password="password")
        other_investment = InvestmentAccount.objects.create(
            user=other,
            name="Other portfolio",
            platform_type=InvestmentAccount.FUND_MANAGER,
            institution="Other manager",
        )
        self.assertEqual(
            self.client.get(reverse("investment_detail", args=(other_investment.id,))).status_code,
            404,
        )


class FinancialSnapshotTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("snapshot-user", password="password")
        ensure_user_setup(self.user)
        self.asset = Account.objects.get(user=self.user, account_code="CASH")
        self.asset.opening_deposit = Decimal("1000.00")
        self.asset.save()
        self.liability = Account.objects.create(
            user=self.user,
            account_code="CARD",
            name="Credit card",
            account_type=Account.LIABILITY,
            opening_deposit=Decimal("200.00"),
        )
        self.proxy = Account.objects.create(
            user=self.user,
            account_code="PROXY",
            name="Proxy account",
            account_type=Account.PROXY,
            opening_deposit=Decimal("900.00"),
        )
        self.investment = InvestmentAccount.objects.create(
            user=self.user,
            name="Portfolio",
            platform_type=InvestmentAccount.PSX,
            institution="Broker",
        )
        self.investment_account = InvestmentBalanceAccount.objects.create(
            investment=self.investment,
            name="Main account",
            opening_balance=Decimal("5000.00"),
        )
        self.project = Project.objects.create(
            user=self.user,
            code="BUILD",
            name="Build project",
        )
        fund_project(
            project=self.project,
            amount=Decimal("100.00"),
            narration="Project allocation",
        )

    def test_snapshot_freezes_selected_values_and_previous_differences(self):
        first = capture_financial_snapshot(
            user=self.user,
            name="Opening position",
            ledger_accounts=[self.asset, self.liability, self.proxy],
            investment_accounts=[self.investment_account],
            projects=[self.project],
        )
        self.assertEqual(first.ledger_net_value, Decimal("1200.00"))
        self.assertEqual(first.investment_value, Decimal("5000.00"))
        self.assertEqual(first.project_value, Decimal("100.00"))
        self.assertEqual(first.net_position, Decimal("6300.00"))
        self.assertEqual(first.entries.count(), 5)
        liability_entry = first.entries.get(category=FinancialSnapshotEntry.LEDGER, source_id=self.liability.id)
        self.assertEqual(liability_entry.net_contribution, Decimal("200.00"))
        proxy_entry = first.entries.get(category=FinancialSnapshotEntry.LEDGER, source_id=self.proxy.id)
        self.assertEqual(proxy_entry.current_value, Decimal("900.00"))
        self.assertEqual(proxy_entry.net_contribution, Decimal("0.00"))
        self.assertIsNone(proxy_entry.previous_value)
        self.assertIsNone(proxy_entry.difference)

        create_transaction(
            user=self.user,
            kind=Transaction.DEPOSIT,
            account=self.asset,
            amount=Decimal("300.00"),
            narration="Later deposit",
        )
        record_investment_balance_adjustment(
            account=self.investment_account,
            amount=Decimal("250.00"),
            narration="Market gain",
        )
        second = capture_financial_snapshot(
            user=self.user,
            name="Updated position",
            ledger_accounts=[self.asset],
            investment_accounts=[self.investment_account],
        )

        first.refresh_from_db()
        second_entry = second.entries.get(
            category=FinancialSnapshotEntry.LEDGER, source_id=self.asset.id
        )
        investment_entry = second.entries.get(
            category=FinancialSnapshotEntry.INVESTMENT,
            source_id=self.investment_account.id,
        )
        self.assertEqual(first.entries.get(source_id=self.asset.id, category=FinancialSnapshotEntry.LEDGER).current_value, Decimal("1000.00"))
        self.assertEqual(second_entry.previous_value, Decimal("1000.00"))
        self.assertEqual(second_entry.difference, Decimal("300.00"))
        self.assertEqual(investment_entry.previous_value, Decimal("5000.00"))
        self.assertEqual(investment_entry.difference, Decimal("250.00"))

        new_investment_account = InvestmentBalanceAccount.objects.create(
            investment=self.investment,
            name="New account",
            opening_balance=Decimal("700.00"),
        )
        third = capture_financial_snapshot(
            user=self.user,
            name="New account snapshot",
            investment_accounts=[self.investment_account, new_investment_account],
        )
        new_entry = third.entries.get(source_id=new_investment_account.id)
        self.assertIsNone(new_entry.previous_value)
        self.assertIsNone(new_entry.difference)

    def test_snapshot_adds_negative_liability_and_preserves_old_snapshot(self):
        self.liability.opening_deposit = Decimal("0.00")
        self.liability.opening_withdrawal = Decimal("200.00")
        self.liability.save()
        old = capture_financial_snapshot(
            user=self.user, name="Old formula", ledger_accounts=[self.asset, self.liability]
        )
        old.ledger_net_value = Decimal("1200.00")
        old.net_position = Decimal("1200.00")
        old.save(update_fields=["ledger_net_value", "net_position"])
        old.entries.filter(category=FinancialSnapshotEntry.LEDGER, source_id=self.liability.id).update(
            net_contribution=Decimal("200.00")
        )

        current = capture_financial_snapshot(
            user=self.user, name="Corrected formula",
            ledger_accounts=[self.asset, self.liability, self.proxy],
        )

        self.assertEqual(current.ledger_net_value, Decimal("800.00"))
        self.assertEqual(current.net_position, Decimal("800.00"))
        self.assertEqual(current.ledger_difference, Decimal("-400.00"))
        self.assertEqual(current.net_difference, Decimal("-400.00"))
        self.assertEqual(
            current.entries.get(category=FinancialSnapshotEntry.LEDGER, source_id=self.liability.id).net_contribution,
            Decimal("-200.00"),
        )
        old.refresh_from_db()
        self.assertEqual(old.ledger_net_value, Decimal("1200.00"))
        self.assertEqual(old.entries.get(category=FinancialSnapshotEntry.LEDGER, source_id=self.liability.id).net_contribution, Decimal("200.00"))
        self.client.force_login(self.user)
        self.assertContains(
            self.client.get(reverse("snapshot_detail", args=(current.id,))),
            "comparisons may include a one-time difference",
        )

    def test_snapshot_export_uses_frozen_rows(self):
        snapshot = capture_financial_snapshot(
            user=self.user,
            name="Export point",
            ledger_accounts=[self.asset],
            investment_accounts=[self.investment_account],
        )
        self.asset.opening_deposit = Decimal("999999.00")
        self.asset.save()
        self.client.force_login(self.user)

        response = self.client.get(reverse("snapshot_export", args=(snapshot.id,)))
        content = response.content.decode("utf-8-sig")
        self.assertContains(response, snapshot.name)
        self.assertIn("1000.00", content)
        self.assertNotIn("999999.00", content)
        self.assertIn("Previous value", content)
        self.assertIn("Ledger net value", content)
        self.assertIn("Net position", content)

        detail = self.client.get(reverse("snapshot_detail", args=(snapshot.id,)))
        self.assertContains(detail, "Frozen account values")
        self.assertContains(detail, "Download CSV")

    def test_snapshot_create_is_configurable_and_owner_scoped(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("snapshot_create"))
        self.assertContains(response, self.asset.account_code)
        self.assertContains(response, self.investment_account.name)
        self.assertContains(response, self.project.name)

        other = get_user_model().objects.create_user("other-snapshot-user", password="password")
        hidden = Account.objects.create(
            user=other,
            account_code="OTHER",
            name="Other account",
        )
        self.assertNotContains(response, hidden.name)

        invalid = self.client.post(reverse("snapshot_create"), {"name": "Empty"})
        self.assertEqual(invalid.status_code, 200)
        self.assertContains(invalid, "Select at least one account or project")
        self.assertFalse(FinancialSnapshot.objects.filter(user=self.user).exists())

    def test_ledger_and_investment_differences_are_justified_separately(self):
        first = capture_financial_snapshot(
            user=self.user,
            name="Before justification",
            ledger_accounts=[self.asset],
            investment_accounts=[self.investment_account],
        )
        create_transaction(
            user=self.user,
            kind=Transaction.DEPOSIT,
            account=self.asset,
            amount=Decimal("300.00"),
            narration="Ledger change",
        )
        record_investment_balance_adjustment(
            account=self.investment_account,
            amount=Decimal("-250.00"),
            narration="Investment decline",
        )
        current = capture_financial_snapshot(
            user=self.user,
            name="After justification",
            ledger_accounts=[self.asset],
            investment_accounts=[self.investment_account],
        )

        self.assertEqual(current.ledger_difference, Decimal("300.00"))
        self.assertEqual(current.investment_difference, Decimal("-250.00"))
        self.assertFalse(current.ledger_confirmed)
        self.assertFalse(current.investment_confirmed)

        self.client.force_login(self.user)
        ledger_response = self.client.post(
            reverse(
                "snapshot_justification_create",
                args=(current.id, FinancialSnapshotJustification.LEDGER),
            ),
            {"amount": "300.00", "narration": "Confirmed bank transfer"},
        )
        self.assertRedirects(
            ledger_response,
            reverse("snapshot_detail", args=(current.id,)),
        )
        self.assertTrue(current.ledger_confirmed)
        self.assertFalse(current.investment_confirmed)
        self.assertFalse(current.is_confirmed)
        detail = self.client.get(reverse("snapshot_detail", args=(current.id,)))
        self.assertContains(detail, "CONFIRMED", count=1)

        investment_response = self.client.post(
            reverse(
                "snapshot_justification_create",
                args=(current.id, FinancialSnapshotJustification.INVESTMENT),
            ),
            {"amount": "-250.00", "narration": "Market decline"},
        )
        self.assertRedirects(
            investment_response,
            reverse("snapshot_detail", args=(current.id,)),
        )
        self.assertTrue(current.investment_confirmed)
        self.assertTrue(current.is_confirmed)
        detail = self.client.get(reverse("snapshot_detail", args=(current.id,)))
        self.assertContains(detail, "CONFIRMED", count=3)
        self.assertContains(
            self.client.get(reverse("snapshot_list")),
            "CONFIRMED",
        )
        self.assertEqual(first.id, current.previous_snapshot_id)

    def test_snapshot_justification_rejects_overrun_or_wrong_direction(self):
        capture_financial_snapshot(
            user=self.user,
            name="Initial",
            ledger_accounts=[self.asset],
        )
        create_transaction(
            user=self.user,
            kind=Transaction.DEPOSIT,
            account=self.asset,
            amount=Decimal("100.00"),
            narration="Increase",
        )
        current = capture_financial_snapshot(
            user=self.user,
            name="Current",
            ledger_accounts=[self.asset],
        )
        self.client.force_login(self.user)

        response = self.client.post(
            reverse(
                "snapshot_justification_create",
                args=(current.id, FinancialSnapshotJustification.LEDGER),
            ),
            {"amount": "101.00", "narration": "Too much"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "cannot exceed or point away")
        self.assertFalse(FinancialSnapshotJustification.objects.exists())

        response = self.client.post(
            reverse(
                "snapshot_justification_create",
                args=(current.id, FinancialSnapshotJustification.LEDGER),
            ),
            {"amount": "-100.00", "narration": "Wrong direction"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(FinancialSnapshotJustification.objects.exists())

    def test_snapshot_justification_requires_previous_snapshot(self):
        current = capture_financial_snapshot(
            user=self.user,
            name="First snapshot",
            ledger_accounts=[self.asset],
        )
        self.client.force_login(self.user)
        response = self.client.post(
            reverse(
                "snapshot_justification_create",
                args=(current.id, FinancialSnapshotJustification.LEDGER),
            ),
            {"amount": "10.00", "narration": "No previous value"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "A previous snapshot is required")

    def test_snapshot_delete_is_owner_scoped_and_post_only(self):
        snapshot = capture_financial_snapshot(
            user=self.user,
            name="Delete me",
            ledger_accounts=[self.asset],
        )
        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get(reverse("snapshot_delete", args=(snapshot.id,))).status_code,
            405,
        )

        other = get_user_model().objects.create_user("snapshot-deleter", password="password")
        self.client.force_login(other)
        self.assertEqual(
            self.client.post(reverse("snapshot_delete", args=(snapshot.id,))).status_code,
            404,
        )
        self.assertTrue(FinancialSnapshot.objects.filter(pk=snapshot.id).exists())

        self.client.force_login(self.user)
        response = self.client.post(reverse("snapshot_delete", args=(snapshot.id,)))
        self.assertRedirects(response, reverse("snapshot_list"))
        self.assertFalse(FinancialSnapshot.objects.filter(pk=snapshot.id).exists())

    def test_snapshot_templates_can_be_applied_edited_and_deleted(self):
        template = FinancialSnapshotTemplate.objects.create(
            user=self.user,
            name="Core position",
            notes="Reusable selection",
        )
        template.ledger_accounts.add(self.asset, self.liability)
        template.investment_accounts.add(self.investment_account)
        template.projects.add(self.project)
        self.client.force_login(self.user)

        apply_response = self.client.get(
            reverse("snapshot_create"), {"template": template.id}
        )
        self.assertContains(apply_response, template.name)
        form = apply_response.context["form"]
        self.assertEqual(
            set(form.initial["ledger_accounts"].values_list("id", flat=True)),
            {self.asset.id, self.liability.id},
        )
        self.assertEqual(
            set(form.initial["investment_accounts"].values_list("id", flat=True)),
            {self.investment_account.id},
        )

        edit_response = self.client.post(
            reverse("snapshot_template_edit", args=(template.id,)),
            {
                "name": "Monthly core",
                "notes": "Updated selection",
                "ledger_accounts": [self.asset.id],
                "investment_accounts": [self.investment_account.id],
                "projects": [],
            },
        )
        self.assertRedirects(edit_response, reverse("snapshot_list"))
        template.refresh_from_db()
        self.assertEqual(template.name, "Monthly core")
        self.assertEqual(set(template.ledger_accounts.values_list("id", flat=True)), {self.asset.id})
        self.assertFalse(template.projects.exists())

        delete_response = self.client.post(
            reverse("snapshot_template_delete", args=(template.id,))
        )
        self.assertRedirects(delete_response, reverse("snapshot_list"))
        self.assertFalse(FinancialSnapshotTemplate.objects.filter(pk=template.id).exists())

    def test_snapshot_templates_filter_archived_sources_and_require_selection(self):
        self.asset.active = False
        self.asset.save(update_fields=("active",))
        self.investment_account.active = False
        self.investment_account.save(update_fields=("active",))
        self.project.active = False
        self.project.save(update_fields=("active",))
        self.client.force_login(self.user)

        response = self.client.get(reverse("snapshot_template_create"))
        self.assertNotContains(response, self.asset.name)
        self.assertNotContains(response, self.investment_account.name)
        self.assertNotContains(response, self.project.name)
        invalid = self.client.post(
            reverse("snapshot_template_create"),
            {"name": "Empty template", "notes": ""},
        )
        self.assertEqual(invalid.status_code, 200)
        self.assertContains(invalid, "Select at least one account or project")
        self.assertFalse(FinancialSnapshotTemplate.objects.filter(user=self.user).exists())

    def test_archived_sources_are_hidden_and_rejected_by_capture_service(self):
        self.asset.active = False
        self.asset.save(update_fields=("active",))
        self.investment_account.active = False
        self.investment_account.save(update_fields=("active",))
        self.project.active = False
        self.project.save(update_fields=("active",))
        self.client.force_login(self.user)

        response = self.client.get(reverse("snapshot_create"))
        self.assertNotContains(response, self.asset.name)
        self.assertNotContains(response, self.investment_account.name)
        self.assertNotContains(response, self.project.name)

        for sources in (
            {"ledger_accounts": [self.asset]},
            {"investment_accounts": [self.investment_account]},
            {"projects": [self.project]},
        ):
            with self.subTest(sources=sources):
                with self.assertRaises(ValidationError):
                    capture_financial_snapshot(
                        user=self.user,
                        name="Archived source",
                        **sources,
                    )
        self.assertFalse(FinancialSnapshot.objects.filter(user=self.user).exists())

        self.investment_account.active = True
        self.investment_account.save(update_fields=("active",))
        self.investment.active = False
        self.investment.save(update_fields=("active",))
        response = self.client.get(reverse("snapshot_create"))
        self.assertNotContains(response, self.investment_account.name)
        with self.assertRaises(ValidationError):
            capture_financial_snapshot(
                user=self.user,
                name="Archived parent",
                investment_accounts=[self.investment_account],
            )


class LegacyImportTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("importer", password="password")

    def test_import_preserves_accounts_transactions_transfers_and_attachments(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        legacy_path = Path(temporary.name) / "legacy.db"
        transaction_id = "20261212-A1BCDEF2"
        transfer_id = "20261212-B2CDEFG3"
        destination_transaction_id = "20261212-C3DEFGH4"
        with closing(sqlite3.connect(legacy_path)) as source, source:
            source.executescript("""
                CREATE TABLE account_owners (id INTEGER PRIMARY KEY, name TEXT, active INTEGER);
                CREATE TABLE account_groups (id INTEGER PRIMARY KEY, owner_id INTEGER, name TEXT, active INTEGER);
                CREATE TABLE accounts (
                    id INTEGER PRIMARY KEY, account_code TEXT, name TEXT, account_type TEXT,
                    opening_deposit REAL, opening_withdrawal REAL, owner_id INTEGER,
                    group_id INTEGER, active INTEGER
                );
                CREATE TABLE transfers (
                    transfer_id TEXT, datetime TEXT, amount REAL, fee REAL, label TEXT,
                    narration TEXT, source_account_id INTEGER, destination_account_id INTEGER
                );
                CREATE TABLE deposits (
                    id INTEGER PRIMARY KEY, transaction_id TEXT, datetime TEXT, amount REAL,
                    narration TEXT, account_id INTEGER, transfer_id TEXT, fee REAL, label TEXT
                );
                CREATE TABLE withdrawals (
                    id INTEGER PRIMARY KEY, transaction_id TEXT, datetime TEXT, amount REAL,
                    narration TEXT, account_id INTEGER, transfer_id TEXT, fee REAL, label TEXT
                );
                CREATE TABLE transaction_attachments (
                    id INTEGER PRIMARY KEY, transaction_key TEXT, original_name TEXT,
                    stored_name TEXT, mime_type TEXT, file_size INTEGER, created_at TEXT,
                    file_data BLOB
                );
                CREATE TABLE app_settings (setting_key TEXT PRIMARY KEY, setting_value TEXT);
            """)
            source.execute("INSERT INTO account_owners VALUES (1, 'Household', 1)")
            source.execute("INSERT INTO account_groups VALUES (1, 1, 'Savings', 1)")
            source.executemany(
                "INSERT INTO accounts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (1, "CASH", "Cash Account", "Entity", 0, 0, None, None, 1),
                    (2, "BANK", "Imported Bank", "Entity", 25, 0, 1, 1, 1),
                ],
            )
            source.execute(
                "INSERT INTO deposits VALUES (1, ?, '2026-12-12T10:00:00+00:00', 10, 'Imported income', 1, NULL, 0, 'general')",
                (transaction_id,),
            )
            source.execute(
                "INSERT INTO transfers VALUES (?, '2026-12-12T11:00:00+00:00', 3, 0, 'general', 'Imported transfer', 1, 2)",
                (transfer_id,),
            )
            source.execute(
                "INSERT INTO withdrawals VALUES (1, ?, '2026-12-12T11:00:00+00:00', -3, 'Imported transfer', 1, ?, 0, 'general')",
                (transfer_id, transfer_id),
            )
            source.execute(
                "INSERT INTO deposits VALUES (2, ?, '2026-12-12T11:00:00+00:00', 3, 'Imported transfer', 2, ?, 0, 'general')",
                (destination_transaction_id, transfer_id),
            )
            source.execute(
                "INSERT INTO transaction_attachments VALUES (1, ?, 'receipt.txt', 'receipt.txt', 'text/plain', 5, '2026-12-12T10:01:00+00:00', ?)",
                (transaction_id, sqlite3.Binary(b"proof")),
            )
            source.execute("INSERT INTO app_settings VALUES ('attachment_limit_bytes', '10485760')")

        call_command(
            "import_legacy_sqlite", str(legacy_path), self.user.username, clear=True
        )

        imported = Account.objects.get(user=self.user, account_code="BANK")
        self.assertEqual(imported.name, "Imported Bank")
        self.assertEqual(imported.owner.name, "Household")
        self.assertEqual(imported.group.name, "Savings")
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 3)
        self.assertTrue(Transaction.objects.filter(public_id=transaction_id).exists())
        self.assertTrue(Transaction.objects.filter(transfer__public_id=transfer_id).exists())
        attachment = TransactionAttachment.objects.get(user=self.user)
        self.assertEqual(decompress_attachment_data(attachment.file_data), b"proof")


class AccountBackupTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            "backup-user", password="correct-password", first_name="Before"
        )
        ensure_user_setup(self.user)
        self.cash = Account.objects.get(user=self.user, account_code="CASH")
        self.cash.opening_deposit = Decimal("250.00")
        self.cash.save()
        self.entry = create_transaction(
            user=self.user,
            kind=Transaction.DEPOSIT,
            account=self.cash,
            amount=Decimal("20.00"),
            narration="Backed-up receipt",
        )
        TransactionAttachment.objects.create(
            user=self.user,
            transaction_key=self.entry.public_id,
            original_name="receipt.txt",
            stored_name="backup-receipt.txt",
            mime_type="text/plain",
            file_size=5,
            file_data=b"proof",
        )
        self.preference = ensure_user_setup(self.user)
        self.preference.dark_theme = True
        self.preference.save()

    def upload(self, data, name="account.pledger.zip"):
        return SimpleUploadedFile(name, data, content_type="application/zip")

    def authorization(self, password="correct-password"):
        credentials = base64.b64encode(
            f"{self.user.username}:{password}".encode()
        ).decode()
        return f"Basic {credentials}"

    def test_backup_round_trip_replaces_current_data_and_attachment_bytes(self):
        archive = create_account_backup(self.user)
        with zipfile.ZipFile(io.BytesIO(archive)) as backup:
            self.assertEqual(
                set(backup.namelist()), {"manifest.json", "payload.json"}
            )

        self.cash.opening_deposit = Decimal("999.00")
        self.cash.save()
        Account.objects.create(
            user=self.user,
            account_code="NEW",
            name="Created after backup",
        )
        TransactionAttachment.objects.filter(user=self.user).delete()
        self.user.first_name = "After"
        self.user.save(update_fields=["first_name"])

        result = restore_account_backup(
            user=self.user, uploaded_file=self.upload(archive)
        )

        self.assertGreater(result["record_count"], 0)
        self.user.refresh_from_db()
        restored_cash = Account.objects.get(user=self.user, account_code="CASH")
        self.assertEqual(restored_cash.opening_deposit, Decimal("250.00"))
        self.assertFalse(Account.objects.filter(user=self.user, account_code="NEW").exists())
        self.assertEqual(self.user.first_name, "Before")
        self.assertTrue(self.user.check_password("correct-password"))
        attachment = TransactionAttachment.objects.get(user=self.user)
        self.assertEqual(bytes(attachment.file_data), b"proof")
        self.assertTrue(UserPreference.objects.get(user=self.user).dark_theme)

    def test_invalid_backup_does_not_wipe_current_data(self):
        current_count = Transaction.objects.filter(user=self.user).count()
        with self.assertRaises(ValidationError):
            restore_account_backup(
                user=self.user,
                uploaded_file=self.upload(b"not a zip"),
            )
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), current_count)

    def test_tampered_manifest_is_rejected(self):
        archive = create_account_backup(self.user)
        output = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(archive)) as source:
            manifest = json.loads(source.read("manifest.json"))
            manifest["username"] = "some-other-account"
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as target:
                target.writestr(
                    "manifest.json",
                    json.dumps(manifest, sort_keys=True, separators=(",", ":")),
                )
                target.writestr("payload.json", source.read("payload.json"))

        with self.assertRaisesMessage(
            ValidationError, "was not created by this Pledger installation"
        ):
            restore_account_backup(
                user=self.user,
                uploaded_file=self.upload(output.getvalue()),
            )
        self.assertTrue(Account.objects.filter(user=self.user, account_code="CASH").exists())

    def test_backup_can_restore_into_new_account_without_changing_password(self):
        archive = create_account_backup(self.user)
        target = get_user_model().objects.create_user(
            "new-backup-user", password="new-account-password", first_name="Target"
        )
        ensure_user_setup(target)
        target_cash = Account.objects.get(user=target, account_code="CASH")
        target_cash.opening_deposit = Decimal("700.00")
        target_cash.save()
        Account.objects.create(
            user=target, account_code="TARGET-ONLY", name="Old target account"
        )

        restore_account_backup(
            user=target, uploaded_file=self.upload(archive)
        )

        target.refresh_from_db()
        self.assertEqual(target.username, "new-backup-user")
        self.assertEqual(target.first_name, "Before")
        self.assertTrue(target.check_password("new-account-password"))
        restored_cash = Account.objects.get(user=target, account_code="CASH")
        self.assertEqual(restored_cash.opening_deposit, Decimal("250.00"))
        self.assertFalse(
            Account.objects.filter(user=target, account_code="TARGET-ONLY").exists()
        )
        restored_entry = Transaction.objects.get(
            user=target, narration="Backed-up receipt"
        )
        self.assertNotEqual(restored_entry.public_id, self.entry.public_id)
        self.assertTrue(Transaction.objects.filter(
            user=self.user, public_id=self.entry.public_id
        ).exists())
        restored_attachment = TransactionAttachment.objects.get(user=target)
        self.assertEqual(
            restored_attachment.transaction_key, restored_entry.public_id
        )
        self.assertNotEqual(
            restored_attachment.stored_name,
            TransactionAttachment.objects.get(user=self.user).stored_name,
        )

    def test_web_restore_requires_current_password(self):
        archive = create_account_backup(self.user)
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("account_backup_restore"),
            {
                "backup": self.upload(archive),
                "password": "wrong-password",
                "confirm_replace": "on",
            },
        )
        self.assertRedirects(
            response, reverse("preferences"), fetch_redirect_response=False
        )
        self.cash = Account.objects.get(user=self.user, account_code="CASH")
        self.assertEqual(self.cash.opening_deposit, Decimal("250.00"))
        messages = list(response.wsgi_request._messages)
        self.assertTrue(any("current password" in str(message) for message in messages))

    def test_api_download_and_restore_use_basic_credentials(self):
        response = self.client.get(
            reverse("account_backup_api"),
            HTTP_AUTHORIZATION=self.authorization(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        archive = response.content
        self.cash.opening_deposit = Decimal("800.00")
        self.cash.save()

        denied = self.client.post(
            reverse("account_restore_api"),
            {"backup": self.upload(archive)},
            HTTP_AUTHORIZATION=self.authorization("wrong-password"),
        )
        self.assertEqual(denied.status_code, 401)
        self.cash.refresh_from_db()
        self.assertEqual(self.cash.opening_deposit, Decimal("800.00"))

        restored = self.client.post(
            reverse("account_restore_api"),
            {"backup": self.upload(archive)},
            HTTP_AUTHORIZATION=self.authorization(),
        )
        self.assertEqual(restored.status_code, 200)
        self.assertTrue(restored.json()["restored"])
        self.cash = Account.objects.get(user=self.user, account_code="CASH")
        self.assertEqual(self.cash.opening_deposit, Decimal("250.00"))


class ApiAccessTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            "api-user", password="api-password"
        )
        ensure_user_setup(self.user)
        self.cash = Account.objects.get(user=self.user, account_code="CASH")
        self.cash.opening_deposit = Decimal("100.00")
        self.cash.save()
        self.token = create_api_key(
            user=self.user,
            name="Automation",
            expires_at=timezone.now() + timedelta(days=30),
        )
        self.authorization = f"Bearer {self.token}"

    def test_api_key_authenticates_and_updates_last_used(self):
        key = UserApiKey.objects.get(user=self.user)
        self.assertNotEqual(key.key_hash, self.token)
        self.assertIsNone(key.last_used_at)
        response = self.client.get(
            reverse("snapshot_list_api"),
            HTTP_AUTHORIZATION=self.authorization,
        )
        self.assertEqual(response.status_code, 200)
        key.refresh_from_db()
        self.assertIsNotNone(key.last_used_at)
        backup = self.client.get(
            reverse("account_backup_api"),
            HTTP_AUTHORIZATION=self.authorization,
        )
        self.assertEqual(backup.status_code, 200)
        self.assertEqual(backup["Content-Type"], "application/zip")

    def test_expired_and_revoked_keys_are_rejected(self):
        key = UserApiKey.objects.get(user=self.user)
        key.expires_at = timezone.now() - timedelta(seconds=1)
        key.save(update_fields=("expires_at",))
        expired = self.client.get(
            reverse("snapshot_list_api"),
            HTTP_AUTHORIZATION=self.authorization,
        )
        self.assertEqual(expired.status_code, 401)

        key.expires_at = timezone.now() + timedelta(days=1)
        key.revoked_at = timezone.now()
        key.save(update_fields=("expires_at", "revoked_at"))
        revoked = self.client.get(
            reverse("snapshot_list_api"),
            HTTP_AUTHORIZATION=self.authorization,
        )
        self.assertEqual(revoked.status_code, 401)

    def test_settings_create_shows_key_once_and_revoke_manages_it(self):
        self.client.force_login(self.user)
        expires_at = timezone.localtime(
            timezone.now() + timedelta(days=7)
        ).strftime("%Y-%m-%dT%H:%M")
        response = self.client.post(
            reverse("api_key_create"),
            {"name": "Browser app", "expires_at": expires_at},
        )
        self.assertRedirects(
            response, reverse("preferences"), fetch_redirect_response=False
        )
        page = self.client.get(reverse("preferences"))
        created = UserApiKey.objects.get(user=self.user, name="Browser app")
        self.assertContains(page, "New API key")
        self.assertContains(page, created.prefix)
        self.assertTrue(created.is_active)

        second_page = self.client.get(reverse("preferences"))
        self.assertNotContains(second_page, "New API key")
        revoked = self.client.post(
            reverse("api_key_revoke", args=(created.id,))
        )
        self.assertRedirects(revoked, reverse("preferences"))
        created.refresh_from_db()
        self.assertIsNotNone(created.revoked_at)

    def test_snapshot_api_returns_latest_confirmed_snapshot_by_name(self):
        first = capture_financial_snapshot(
            user=self.user, name="Month end", ledger_accounts=[self.cash]
        )
        confirmed = capture_financial_snapshot(
            user=self.user, name="Month end", ledger_accounts=[self.cash]
        )
        self.cash.opening_deposit = Decimal("150.00")
        self.cash.save()
        unconfirmed = capture_financial_snapshot(
            user=self.user, name="Month end", ledger_accounts=[self.cash]
        )
        other_name = capture_financial_snapshot(
            user=self.user, name="Year end", ledger_accounts=[self.cash]
        )

        response = self.client.get(
            reverse("snapshot_latest_confirmed_api"),
            {"name": "month END"},
            HTTP_AUTHORIZATION=self.authorization,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], confirmed.id)
        self.assertTrue(response.json()["confirmed"])
        self.assertEqual(response.json()["ledger_net_value"], "100.00")
        self.assertNotEqual(response.json()["id"], first.id)
        self.assertNotEqual(response.json()["id"], unconfirmed.id)
        self.assertNotEqual(response.json()["id"], other_name.id)
        self.assertTrue(response.json()["entries"])

    def test_snapshot_list_filters_name_and_confirmed_and_is_user_scoped(self):
        capture_financial_snapshot(
            user=self.user, name="Weekly", ledger_accounts=[self.cash]
        )
        confirmed = capture_financial_snapshot(
            user=self.user, name="Weekly", ledger_accounts=[self.cash]
        )
        other = get_user_model().objects.create_user(
            "other-api-user", password="password"
        )
        ensure_user_setup(other)
        other_cash = Account.objects.get(user=other, account_code="CASH")
        other_snapshot = capture_financial_snapshot(
            user=other, name="Weekly", ledger_accounts=[other_cash]
        )

        response = self.client.get(
            reverse("snapshot_list_api"),
            {"name": "weekly", "confirmed": "true"},
            HTTP_AUTHORIZATION=self.authorization,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["snapshots"][0]["id"], confirmed.id)
        self.assertNotEqual(response.json()["snapshots"][0]["id"], other_snapshot.id)

        detail = self.client.get(
            reverse("snapshot_detail_api", args=(other_snapshot.id,)),
            HTTP_AUTHORIZATION=self.authorization,
        )
        self.assertEqual(detail.status_code, 404)

    def test_snapshot_api_requires_authentication_and_name(self):
        self.assertEqual(
            self.client.get(reverse("snapshot_list_api")).status_code, 401
        )
        response = self.client.get(
            reverse("snapshot_latest_confirmed_api"),
            HTTP_AUTHORIZATION=self.authorization,
        )
        self.assertEqual(response.status_code, 400)
