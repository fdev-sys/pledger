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
from .api_keys import authenticate_api_key
from .models import FinancialSnapshot


def _authenticated_user(request):
    authorization = request.headers.get("Authorization", "")
    scheme, separator, credentials = authorization.partition(" ")
    if not separator:
        return None
    if scheme.lower() == "bearer":
        return authenticate_api_key(credentials.strip())
    if scheme.lower() != "basic":
        return None
    try:
        username, password = (
            base64.b64decode(credentials.encode("ascii"), validate=True)
            .decode("utf-8")
            .split(":", 1)
        )
    except (UnicodeDecodeError, UnicodeEncodeError, ValueError, binascii.Error):
        return None
    return authenticate(request=request, username=username, password=password)


def _authentication_error():
    response = JsonResponse(
        {"error": "A valid Pledger API key or username and password is required."},
        status=401,
    )
    response["WWW-Authenticate"] = 'Bearer realm="Pledger API", Basic realm="Pledger API"'
    return response


@never_cache
@require_GET
def account_backup_download_api(request):
    user = _authenticated_user(request)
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
    user = _authenticated_user(request)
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


def _decimal(value):
    return None if value is None else str(value)


def _snapshot_payload(snapshot, *, include_details=False):
    payload = {
        "id": snapshot.pk,
        "name": snapshot.name,
        "captured_at": snapshot.captured_at.isoformat(),
        "confirmed": snapshot.is_confirmed,
        "notes": snapshot.notes,
        "previous_snapshot_id": snapshot.previous_snapshot_id,
        "ledger_net_value": _decimal(snapshot.ledger_net_value),
        "investment_value": _decimal(snapshot.investment_value),
        "project_value": _decimal(snapshot.project_value),
        "net_position": _decimal(snapshot.net_position),
        "ledger_difference": _decimal(snapshot.ledger_difference),
        "investment_difference": _decimal(snapshot.investment_difference),
        "net_difference": _decimal(snapshot.net_difference),
    }
    if include_details:
        payload["entries"] = [
            {
                "id": entry.pk,
                "category": entry.category,
                "source_id": entry.source_id,
                "parent_name": entry.parent_name,
                "name": entry.name,
                "reference": entry.reference,
                "account_type": entry.account_type,
                "status": entry.status,
                "current_value": _decimal(entry.current_value),
                "previous_value": _decimal(entry.previous_value),
                "difference": _decimal(entry.difference),
                "net_contribution": _decimal(entry.net_contribution),
                "total_payouts": _decimal(entry.total_payouts),
                "simple_return": _decimal(entry.simple_return),
            }
            for entry in snapshot.entries.all()
        ]
        payload["justifications"] = [
            {
                "id": justification.pk,
                "category": justification.category,
                "amount": _decimal(justification.amount),
                "narration": justification.narration,
                "created_at": justification.created_at.isoformat(),
            }
            for justification in snapshot.justifications.all()
        ]
    return payload


def _snapshot_queryset(user):
    return FinancialSnapshot.objects.filter(user=user).select_related(
        "previous_snapshot"
    ).prefetch_related("entries", "justifications")


@never_cache
@require_GET
def snapshot_list_api(request):
    user = _authenticated_user(request)
    if user is None:
        return _authentication_error()
    try:
        limit = min(max(int(request.GET.get("limit", "50")), 1), 100)
    except ValueError:
        return JsonResponse({"error": "limit must be an integer."}, status=400)
    snapshots = _snapshot_queryset(user)
    name = request.GET.get("name", "").strip()
    if name:
        snapshots = snapshots.filter(name__iexact=name)
    confirmed_only = request.GET.get("confirmed", "").lower() == "true"
    if confirmed_only:
        snapshots = [
            snapshot for snapshot in snapshots.order_by("-captured_at", "-id")
            if snapshot.is_confirmed
        ][:limit]
    else:
        snapshots = snapshots.order_by("-captured_at", "-id")[:limit]
    return JsonResponse(
        {
            "count": len(snapshots),
            "snapshots": [
                _snapshot_payload(snapshot) for snapshot in snapshots
            ],
        }
    )


@never_cache
@require_GET
def snapshot_latest_confirmed_api(request):
    user = _authenticated_user(request)
    if user is None:
        return _authentication_error()
    name = request.GET.get("name", "").strip()
    if not name:
        return JsonResponse({"error": "The snapshot name is required."}, status=400)
    snapshots = _snapshot_queryset(user).filter(name__iexact=name).order_by(
        "-captured_at", "-id"
    )
    snapshot = next(
        (candidate for candidate in snapshots if candidate.is_confirmed),
        None,
    )
    if snapshot is None:
        return JsonResponse(
            {"error": "No confirmed snapshot was found with that name."},
            status=404,
        )
    return JsonResponse(_snapshot_payload(snapshot, include_details=True))


@never_cache
@require_GET
def snapshot_detail_api(request, snapshot_id):
    user = _authenticated_user(request)
    if user is None:
        return _authentication_error()
    snapshot = _snapshot_queryset(user).filter(pk=snapshot_id).first()
    if snapshot is None:
        return JsonResponse({"error": "Snapshot not found."}, status=404)
    return JsonResponse(_snapshot_payload(snapshot, include_details=True))
