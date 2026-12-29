from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.db.models import Q

from .models import Contact, Conversation
from .services import mark_conversation_read


class ConversationConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        user = self.scope.get("user")
        self.conversation_id = self.scope["url_route"]["kwargs"]["conversation_id"]
        if not user or not user.is_authenticated:
            await self.close(code=4401)
            return
        allowed = await self._conversation_available(user.pk)
        if not allowed:
            await self.close(code=4403)
            return
        self.group_name = f"conversation_{self.conversation_id}"
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()
        await self._mark_read(user.pk)

    async def disconnect(self, close_code):
        if hasattr(self, "group_name"):
            await self.channel_layer.group_discard(
                self.group_name,
                self.channel_name,
            )

    async def receive_json(self, content, **kwargs):
        if content.get("type") == "mark_read":
            await self._mark_read(self.scope["user"].pk)

    async def message_created(self, event):
        await self.send_json(
            {
                "type": "message.created",
                "message": event["message"],
            }
        )

    async def messages_read(self, event):
        await self.send_json(
            {
                "type": "messages.read",
                "reader_id": event["reader_id"],
            }
        )

    async def financial_request_updated(self, event):
        await self.send_json(
            {
                "type": "financial_request.updated",
                "financial_request": event["financial_request"],
            }
        )

    @database_sync_to_async
    def _conversation_available(self, user_id):
        return Conversation.objects.filter(
            pk=self.conversation_id,
            contact__status=Contact.ACCEPTED,
        ).filter(
            Q(contact__user_a_id=user_id) | Q(contact__user_b_id=user_id)
        ).exists()

    @database_sync_to_async
    def _mark_read(self, user_id):
        from django.contrib.auth import get_user_model

        conversation = Conversation.objects.select_related("contact").filter(
            pk=self.conversation_id
        ).first()
        if conversation is None:
            return
        user = get_user_model().objects.filter(pk=user_id).first()
        if user is None:
            return
        mark_conversation_read(conversation=conversation, user=user)
