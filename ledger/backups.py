import hashlib
import hmac
import io
import json
import secrets
import zipfile
from collections import OrderedDict

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import serializers
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.serializers.base import DeserializationError
from django.db import DatabaseError, transaction
from django.utils import timezone

from .models import (
    Account,
    AccountGroup,
    AccountOwner,
    FinancialSnapshot,
    FinancialSnapshotEntry,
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
    UserPreference,
)


BACKUP_FORMAT = "pledger-account-backup"
BACKUP_VERSION = 2
DEFAULT_MAX_BACKUP_BYTES = 250 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 500_000
ARCHIVE_FILES = {"manifest.json", "payload.json"}
ARCHIVE_OVERHEAD_BYTES = 1024 * 1024
REFERENCE_KEY = "__pledger_reference__"


def _backup_key():
    return str(
        getattr(settings, "ACCOUNT_BACKUP_SECRET", settings.SECRET_KEY)
    ).encode("utf-8")


def _signature_bytes(manifest, payload_bytes):
    metadata = {
        key: value
        for key, value in manifest.items()
        if key != "signature"
    }
    return (
        json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode("utf-8")
        + b"\0"
        + payload_bytes
    )


def _backup_model_querysets(user):
    transfers = Transfer.objects.filter(user=user)
    transactions = Transaction.objects.filter(user=user)

    return OrderedDict(
        [
            (AccountOwner, AccountOwner.objects.filter(user=user)),
            (AccountGroup, AccountGroup.objects.filter(user=user)),
            (Account, Account.objects.filter(user=user)),
            (Transfer, transfers),
            (Transaction, transactions),
            (
                TransactionBreakdown,
                TransactionBreakdown.objects.filter(transaction__in=transactions),
            ),
            (
                TransactionAttachment,
                TransactionAttachment.objects.filter(user=user),
            ),
            (Project, Project.objects.filter(user=user)),
            (ProjectAccount, ProjectAccount.objects.filter(project__user=user)),
            (ProjectFunding, ProjectFunding.objects.filter(project__user=user)),
            (ProjectEntry, ProjectEntry.objects.filter(project__user=user)),
            (InvestmentAccount, InvestmentAccount.objects.filter(user=user)),
            (
                InvestmentBalanceAccount,
                InvestmentBalanceAccount.objects.filter(investment__user=user),
            ),
            (
                InvestmentBalanceAdjustment,
                InvestmentBalanceAdjustment.objects.filter(
                    account__investment__user=user
                ),
            ),
            (
                InvestmentPayout,
                InvestmentPayout.objects.filter(account__investment__user=user),
            ),
            (FinancialSnapshot, FinancialSnapshot.objects.filter(user=user)),
            (
                FinancialSnapshotEntry,
                FinancialSnapshotEntry.objects.filter(snapshot__user=user),
            ),
            (
                FinancialSnapshotJustification,
                FinancialSnapshotJustification.objects.filter(snapshot__user=user),
            ),
            (
                FinancialSnapshotTemplate,
                FinancialSnapshotTemplate.objects.filter(user=user),
            ),
            (UserPreference, UserPreference.objects.filter(user=user)),
        ]
    )


def _serialize_rows(model, queryset, included_pks):
    instances = list(queryset.order_by("pk"))
    raw_rows = json.loads(serializers.serialize("json", instances))
    instances_by_pk = {instance.pk: instance for instance in instances}
    serialized = []
    for row in raw_rows:
        instance = instances_by_pk[row["pk"]]
        for field in model._meta.concrete_fields:
            if not field.is_relation or field.name not in row["fields"]:
                continue
            related_id = getattr(instance, field.attname)
            if related_id is None:
                continue
            related_model = field.remote_field.model
            related_label = related_model._meta.label_lower
            if related_model is get_user_model():
                row["fields"][field.name] = {
                    REFERENCE_KEY: "user",
                    "username": related_model.objects.only("username").get(
                        pk=related_id
                    ).username,
                }
            elif included_pks.get(related_label, set()) and related_id not in included_pks[
                related_label
            ]:
                if related_model is Account:
                    related = related_model.objects.only("user__username", "account_code").get(
                        pk=related_id
                    )
                    row["fields"][field.name] = {
                        REFERENCE_KEY: "account",
                        "username": related.user.username,
                        "account_code": related.account_code,
                    }
                else:
                    raise ValidationError(
                        f"The backup references excluded {related_model._meta.verbose_name} data."
                    )
        serialized.append(row)
    return serialized


@transaction.atomic
def create_account_backup(user):
    user = get_user_model().objects.select_for_update().get(pk=user.pk)
    querysets = _backup_model_querysets(user)
    for queryset in querysets.values():
        list(queryset.select_for_update().order_by("pk"))
    included_pks = {
        model._meta.label_lower: set(queryset.values_list("pk", flat=True))
        for model, queryset in querysets.items()
    }
    tables = OrderedDict()
    for model, queryset in querysets.items():
        tables[model._meta.label_lower] = _serialize_rows(
            model, queryset, included_pks
        )

    payload = {
        "profile": {
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
        },
        "tables": tables,
    }
    payload_bytes = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    manifest = {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "username": user.username,
        "created_at": timezone.now().isoformat(),
        "payload_sha256": hashlib.sha256(payload_bytes).hexdigest(),
        "record_count": sum(len(rows) for rows in tables.values()),
    }
    manifest["signature"] = hmac.new(
        _backup_key(), _signature_bytes(manifest, payload_bytes), hashlib.sha256
    ).hexdigest()
    if (
        len(payload_bytes)
        > int(getattr(settings, "ACCOUNT_BACKUP_MAX_BYTES", DEFAULT_MAX_BACKUP_BYTES))
    ):
        raise ValidationError(
            "The account backup is larger than the configured maximum backup size."
        )

    output = io.BytesIO()
    with zipfile.ZipFile(output, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "manifest.json",
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        )
        archive.writestr("payload.json", payload_bytes)
    return output.getvalue()


def _read_archive(uploaded_file, *, max_bytes):
    max_archive_bytes = max_bytes + ARCHIVE_OVERHEAD_BYTES
    if uploaded_file is None:
        raise ValidationError("Choose a backup archive to restore.")
    if uploaded_file.size > max_archive_bytes:
        raise ValidationError("The backup archive is too large.")
    uploaded_file.seek(0)
    data = uploaded_file.read(max_archive_bytes + 1)
    if len(data) > max_archive_bytes:
        raise ValidationError("The backup archive is too large.")

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            files = [item for item in archive.infolist() if not item.is_dir()]
            if len(files) != len(ARCHIVE_FILES) or {
                item.filename for item in files
            } != ARCHIVE_FILES:
                raise ValidationError("This is not a valid Pledger account backup.")
            total_uncompressed = sum(item.file_size for item in files)
            if total_uncompressed > max_bytes:
                raise ValidationError("The backup archive expands beyond the allowed size.")
            manifest = json.loads(archive.read("manifest.json"))
            payload_bytes = archive.read("payload.json")
    except ValidationError:
        raise
    except (OSError, ValueError, zipfile.BadZipFile, json.JSONDecodeError) as error:
        raise ValidationError("The backup archive is damaged or invalid.") from error

    if (
        not isinstance(manifest, dict)
        or set(manifest)
        != {
            "format",
            "version",
            "username",
            "created_at",
            "payload_sha256",
            "record_count",
            "signature",
        }
    ):
        raise ValidationError("The backup manifest is invalid.")
    if (
        manifest.get("format") != BACKUP_FORMAT
        or manifest.get("version") != BACKUP_VERSION
    ):
        raise ValidationError("This backup format or version is not supported.")
    if hashlib.sha256(payload_bytes).hexdigest() != manifest.get("payload_sha256"):
        raise ValidationError("The backup archive failed its integrity check.")
    expected_signature = hmac.new(
        _backup_key(), _signature_bytes(manifest, payload_bytes), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(manifest.get("signature", "")), expected_signature):
        raise ValidationError("The backup archive was not created by this Pledger installation.")
    try:
        payload = json.loads(payload_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValidationError("The backup payload is invalid.") from error
    if not isinstance(payload, dict):
        raise ValidationError("The backup payload is invalid.")
    return manifest, payload


def _validated_payload(manifest, payload, user):
    source_username = manifest.get("username")
    if not isinstance(source_username, str) or not source_username:
        raise ValidationError("The backup account identity is invalid.")
    profile = payload.get("profile")
    tables = payload.get("tables")
    expected_models = {
        model._meta.label_lower for model in _backup_model_querysets(user)
    }
    if (
        not isinstance(profile, dict)
        or not isinstance(tables, dict)
        or set(tables) != expected_models
    ):
        raise ValidationError("The backup payload does not contain the expected account data.")
    for key in ("first_name", "last_name", "email"):
        if not isinstance(profile.get(key, ""), str):
            raise ValidationError("The backed-up profile is invalid.")

    models_by_label = {
        model._meta.label_lower: model
        for model in _backup_model_querysets(user)
    }
    included_pks = {}
    record_count = 0
    for label, rows in tables.items():
        if not isinstance(rows, list):
            raise ValidationError("The backup table data is invalid.")
        record_count += len(rows)
        pks = set()
        model = models_by_label[label]
        expected_fields = {
            field.name for field in model._meta.concrete_fields if not field.primary_key
        } | {field.name for field in model._meta.many_to_many}
        for row in rows:
            if (
                not isinstance(row, dict)
                or row.get("model") != label
                or not isinstance(row.get("pk"), int)
                or not isinstance(row.get("fields"), dict)
            ):
                raise ValidationError(f"The {label} backup rows are invalid.")
            if set(row["fields"]) != expected_fields:
                raise ValidationError(f"The {label} backup fields are invalid.")
            if row["pk"] in pks:
                raise ValidationError(f"The {label} backup contains duplicate records.")
            pks.add(row["pk"])
        included_pks[label] = pks
    if record_count > MAX_ARCHIVE_ENTRIES:
        raise ValidationError("The backup contains too many records.")
    if manifest.get("record_count") != record_count:
        raise ValidationError("The backup record count does not match its manifest.")

    external_accounts = set()
    external_users = set()
    for label, rows in tables.items():
        model = models_by_label[label]
        relation_fields = {
            field.name: field for field in model._meta.concrete_fields if field.is_relation
        }
        many_to_many_fields = {
            field.name: field for field in model._meta.many_to_many
        }
        for row in rows:
            fields = row["fields"]
            for name in fields:
                if name not in relation_fields and name not in many_to_many_fields:
                    continue
                field = relation_fields.get(name) or many_to_many_fields[name]
                value = fields[name]
                values = value if field.many_to_many else [value]
                for reference in values:
                    if reference is None:
                        continue
                    if isinstance(reference, dict):
                        if set(reference) != {REFERENCE_KEY, "username"} and set(reference) != {
                            REFERENCE_KEY,
                            "username",
                            "account_code",
                        }:
                            raise ValidationError("The backup contains an invalid reference.")
                        kind = reference.get(REFERENCE_KEY)
                        if kind == "user" and isinstance(reference.get("username"), str):
                            external_users.add(reference["username"])
                        elif (
                            kind == "account"
                            and isinstance(reference.get("username"), str)
                            and isinstance(reference.get("account_code"), str)
                        ):
                            external_accounts.add(
                                (reference["username"], reference["account_code"])
                            )
                        else:
                            raise ValidationError("The backup contains an invalid reference.")
                    elif (
                        field.remote_field.model is not get_user_model()
                        and not isinstance(reference, int)
                    ):
                        raise ValidationError("The backup contains an invalid record reference.")
                    elif isinstance(reference, int):
                        related_label = field.remote_field.model._meta.label_lower
                        if (
                            field.remote_field.model is not get_user_model()
                            and reference not in included_pks.get(related_label, set())
                        ):
                            raise ValidationError(
                                "The backup references a record that is not included."
                            )

    user_model = get_user_model()
    for username in external_users:
        if username == source_username:
            continue
        if not user_model.objects.filter(username=username).exists():
            raise ValidationError(
                f"The connected user '{username}' no longer exists; restore cannot continue."
            )
    for username, account_code in external_accounts:
        if username == source_username:
            own_account_codes = {
                row["fields"].get("account_code")
                for row in tables[Account._meta.label_lower]
            }
            if account_code in own_account_codes:
                continue
        if not Account.objects.filter(
            user__username=username, account_code=account_code
        ).exists():
            raise ValidationError(
                "A connected account used by this backup no longer exists; restore cannot continue."
            )

    return profile, tables, models_by_label, included_pks, source_username


def _delete_account_data(user):
    querysets = _backup_model_querysets(user)
    deletion_order = (
        FinancialSnapshotTemplate,
        FinancialSnapshot,
        UserPreference,
        ProjectFunding,
        ProjectEntry,
        ProjectAccount,
        Project,
        InvestmentAccount,
        TransactionAttachment,
        TransactionBreakdown,
        Transaction,
        Transfer,
        Account,
        AccountGroup,
        AccountOwner,
    )
    for model in deletion_order:
        querysets[model].delete()


def _available_unique_value(model, field_name, original):
    candidate = original
    while (
        model.objects.filter(**{field_name: candidate}).exists()
        or (
            field_name == "public_id"
            and (
                Transaction.objects.filter(public_id=candidate).exists()
                or Transfer.objects.filter(public_id=candidate).exists()
            )
        )
    ):
        candidate = secrets.token_hex(16)
    return candidate


def _restore_table(model, rows, pk_maps, *, source_username, target_user, unique_maps):
    many_to_many = []
    for row in rows:
        restored = dict(row)
        restored["pk"] = None
        m2m_fields = {field.name: field for field in model._meta.many_to_many}
        relation_fields = {
            field.name: field for field in model._meta.concrete_fields if field.is_relation
        }
        for field_name, value in restored["fields"].items():
            field = relation_fields.get(field_name) or m2m_fields.get(field_name)
            if field is None or value is None:
                continue
            if field.many_to_many:
                continue
            if isinstance(value, dict):
                if value[REFERENCE_KEY] == "user":
                    username = value["username"]
                    restored["fields"][field_name] = get_user_model().objects.only(
                        "pk"
                    ).get(
                        username=(
                            target_user.username
                            if username == source_username
                            else username
                        )
                    ).pk
                elif value[REFERENCE_KEY] == "account":
                    username = value["username"]
                    restored["fields"][field_name] = (
                        Account.objects.only("pk")
                        .get(
                            user__username=(
                                target_user.username
                                if username == source_username
                                else username
                            ),
                            account_code=value["account_code"],
                        )
                        .pk
                    )
            elif field.remote_field.model is not get_user_model():
                related_label = field.remote_field.model._meta.label_lower
                restored["fields"][field_name] = pk_maps[related_label][value]

        for field in ("public_id", "stored_name"):
            if field not in restored["fields"]:
                continue
            original = restored["fields"][field]
            key = (model._meta.label_lower, field, original)
            if field == "public_id":
                key = ("public_id", original)
            restored["fields"][field] = unique_maps.setdefault(
                key,
                _available_unique_value(model, field, original),
            )
        if (
            model is TransactionAttachment
            and restored["fields"].get("transaction_key")
        ):
            transaction_key = restored["fields"]["transaction_key"]
            restored["fields"]["transaction_key"] = unique_maps.get(
                ("public_id", transaction_key), transaction_key
            )

        restored["fields"] = {
            name: value
            for name, value in restored["fields"].items()
            if name not in m2m_fields
        }
        try:
            deserialized = next(
                serializers.deserialize("json", json.dumps([restored]))
            )
            deserialized.object.clean_fields()
            deserialized.object.validate_constraints()
            deserialized.save()
        except (
            DatabaseError,
            DeserializationError,
            ObjectDoesNotExist,
            TypeError,
            ValueError,
            ValidationError,
        ) as error:
            raise ValidationError(
                f"The backed-up {model._meta.verbose_name} records could not be restored."
            ) from error
        pk_maps[model._meta.label_lower][row["pk"]] = deserialized.object.pk
        many_to_many.append((deserialized.object, row))

    for instance, row in many_to_many:
        for field in model._meta.many_to_many:
            values = row["fields"].get(field.name, [])
            related_map = pk_maps[field.remote_field.model._meta.label_lower]
            getattr(instance, field.name).set(related_map[value] for value in values)


@transaction.atomic
def restore_account_backup(*, user, uploaded_file):
    max_bytes = int(
        getattr(settings, "ACCOUNT_BACKUP_MAX_BYTES", DEFAULT_MAX_BACKUP_BYTES)
    )
    manifest, payload = _read_archive(uploaded_file, max_bytes=max_bytes)
    profile, tables, _, included_pks, source_username = _validated_payload(
        manifest, payload, user
    )

    locked_user = get_user_model().objects.select_for_update().get(pk=user.pk)
    querysets = _backup_model_querysets(locked_user)
    for queryset in querysets.values():
        list(queryset.select_for_update().order_by("pk"))
    _delete_account_data(locked_user)

    pk_maps = {label: {} for label in included_pks}
    unique_maps = {}
    restore_order = tuple(model for model in _backup_model_querysets(locked_user))
    for model in restore_order:
        label = model._meta.label_lower
        _restore_table(
            model,
            tables[label],
            pk_maps,
            source_username=source_username,
            target_user=locked_user,
            unique_maps=unique_maps,
        )

    for field in ("first_name", "last_name", "email"):
        max_length = locked_user._meta.get_field(field).max_length
        setattr(locked_user, field, profile[field][:max_length])
    locked_user.save(update_fields=("first_name", "last_name", "email"))
    return {
        "record_count": manifest["record_count"],
        "captured_at": manifest.get("created_at"),
    }
