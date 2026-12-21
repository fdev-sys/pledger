import hashlib
import secrets

from django.db import transaction
from django.utils import timezone

from .models import UserApiKey


TOKEN_PREFIX = "plg"
VISIBLE_PREFIX_LENGTH = 8
SECRET_LENGTH = 32


@transaction.atomic
def create_api_key(*, user, name, expires_at):
    secret = secrets.token_hex(SECRET_LENGTH)
    visible_prefix = secret[:VISIBLE_PREFIX_LENGTH]
    token = f"{TOKEN_PREFIX}_{visible_prefix}_{secret}"
    while UserApiKey.objects.filter(
        key_hash=hashlib.sha256(token.encode("utf-8")).hexdigest()
    ).exists():
        secret = secrets.token_hex(SECRET_LENGTH)
        visible_prefix = secret[:VISIBLE_PREFIX_LENGTH]
        token = f"{TOKEN_PREFIX}_{visible_prefix}_{secret}"
    UserApiKey.objects.create(
        user=user,
        name=name,
        prefix=f"{TOKEN_PREFIX}_{visible_prefix}",
        key_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
        expires_at=expires_at,
    )
    return token


def authenticate_api_key(token):
    if not isinstance(token, str):
        return None
    prefix_length = len(TOKEN_PREFIX) + 1 + VISIBLE_PREFIX_LENGTH
    if (
        len(token) <= prefix_length + 1
        or not token.startswith(f"{TOKEN_PREFIX}_")
        or token[prefix_length] != "_"
    ):
        return None
    prefix = token[:prefix_length]
    key_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    api_key = (
        UserApiKey.objects.select_related("user")
        .filter(
            prefix=prefix,
            key_hash=key_hash,
            revoked_at__isnull=True,
            expires_at__gt=timezone.now(),
            user__is_active=True,
        )
        .first()
    )
    if api_key is None:
        return None
    api_key.last_used_at = timezone.now()
    UserApiKey.objects.filter(pk=api_key.pk).update(
        last_used_at=api_key.last_used_at
    )
    return api_key.user
