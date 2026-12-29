"""
ASGI config for pledger_site project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/asgi/
"""

import os
import re

from channels.routing import ProtocolTypeRouter, URLRouter
from channels.auth import AuthMiddlewareStack
from channels.security.websocket import AllowedHostsOriginValidator
from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'pledger_site.settings')

django_application = get_asgi_application()

from ledger.routing import websocket_urlpatterns

from .startup import run_startup_migrations

run_startup_migrations()

VALID_HEADER_NAME = re.compile(rb"^[A-Za-z0-9!#$%&'*+\-.^_`|~]+$")


def sanitize_header_value(value):
    if isinstance(value, str):
        value = value.encode("latin-1", "replace")
    cleaned = bytes(
        byte
        for byte in value
        if byte == 9 or 32 <= byte <= 126
    )
    return cleaned.strip(b" \t")


channel_application = ProtocolTypeRouter(
    {
        "http": django_application,
        "websocket": AllowedHostsOriginValidator(
            AuthMiddlewareStack(URLRouter(websocket_urlpatterns))
        ),
    }
)


async def application(scope, receive, send):
    if scope["type"] != "http":
        await channel_application(scope, receive, send)
        return

    async def safe_send(message):
        if message["type"] == "http.response.start":
            cleaned_headers = []
            for name, value in message.get("headers", []):
                if VALID_HEADER_NAME.fullmatch(name):
                    cleaned_headers.append((name, sanitize_header_value(value)))
            message = {**message, "headers": cleaned_headers}
        await send(message)

    await channel_application(scope, receive, safe_send)


# Some Wasmer/Docker/Uvicorn configurations load "asgi:app" rather than
# "asgi:application".
app = application
