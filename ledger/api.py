import base64
import binascii

from django.conf import settings
from django.contrib.auth import authenticate
from django.core.exceptions import ValidationError
from django.http import HttpResponse, JsonResponse
from django.utils.http import content_disposition_header
from django.utils.text import slugify
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .backups import (
    ARCHIVE_OVERHEAD_BYTES,
    DEFAULT_MAX_BACKUP_BYTES,
    create_account_backup,
    restore_account_backup,
)


def _basic_authenticated_user(request):
    authorization = request.headers.get("Authorization", "")
    scheme, separator, credentials = authorization.partition(" ")
    if not separator or scheme.lower() != "basic":
        return None
    try:
        username, password = base64.b64decode(
            credentials.encode("ascii"), validate=True
        ).decode("utf-8").split(":", 1)
    except (UnicodeDecodeError, UnicodeEncodeError, ValueError, binascii.Error):
        return None
    return authenticate(request=request, username=username, password=password)


def _authentication_error():
    response = JsonResponse(
        {"error": "Valid Pledger username and password are required."},
        status=401,
    )
    response["WWW-Authenticate"] = 'Basic realm="Pledger account backup"'
    return response


@never_cache
@require_GET
def account_backup_download_api(request):
    user = _basic_authenticated_user(request)
    if user is None:
        return _authentication_error()
    try:
        data = create_account_backup(user)
    except ValidationError as error:
        return JsonResponse({"error": error.messages[0]}, status=400)
    filename = f"pledger-{slugify(user.username) or 'account'}.pledger.zip"
    response = HttpResponse(data, content_type="application/zip")
    response["Content-Disposition"] = content_disposition_header(True, filename)
    response["Cache-Control"] = "private, no-store"
    return response


@csrf_exempt
@never_cache
@require_POST
def account_backup_restore_api(request):
    user = _basic_authenticated_user(request)
    if user is None:
        return _authentication_error()
    uploaded_file = request.FILES.get("backup")
    max_bytes = int(
        getattr(settings, "ACCOUNT_BACKUP_MAX_BYTES", DEFAULT_MAX_BACKUP_BYTES)
    )
    if uploaded_file is not None and uploaded_file.size > max_bytes + ARCHIVE_OVERHEAD_BYTES:
        return JsonResponse({"error": "The backup archive is too large."}, status=400)
    try:
        result = restore_account_backup(user=user, uploaded_file=uploaded_file)
    except ValidationError as error:
        return JsonResponse({"error": error.messages[0]}, status=400)
    return JsonResponse({"restored": True, **result})
