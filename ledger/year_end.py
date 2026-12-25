from datetime import datetime, time, timedelta, timezone as datetime_timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from .models import Account, Transaction, UserPreference


def next_year_end(preference, after):
    zone = ZoneInfo(preference.year_end_timezone)
    local_after = after.astimezone(zone)
    for year in (local_after.year, local_after.year + 1):
        end_date = datetime(year, preference.year_end_month, preference.year_end_day).date()
        boundary = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=zone)
        boundary = boundary.astimezone(datetime_timezone.utc)
        if boundary > after:
            return boundary
    raise ValueError("Could not determine the next financial year-end.")


def recalculate_closings(account):
    closings = account.transactions.filter(closing_boundary__isnull=False).order_by(
        "closing_boundary"
    )
    previous_adjustments = Decimal("0")
    for closing in closings:
        totals = account.transactions.filter(
            closing_boundary__isnull=True, occurred_at__lt=closing.closing_boundary
        ).aggregate(
            deposits=Sum("amount", filter=Q(kind=Transaction.DEPOSIT)),
            withdrawals=Sum("amount", filter=Q(kind=Transaction.WITHDRAWAL)),
            fees=Sum("fee"),
        )
        balance = (
            account.opening_balance
            + (totals["deposits"] or Decimal("0"))
            - (totals["withdrawals"] or Decimal("0"))
            - (totals["fees"] or Decimal("0"))
            + previous_adjustments
        )
        kind = Transaction.WITHDRAWAL if balance >= 0 else Transaction.DEPOSIT
        Transaction.objects.filter(pk=closing.pk).update(kind=kind, amount=abs(balance))
        previous_adjustments -= balance


@transaction.atomic
def process_account_year_ends(account_id, now=None):
    from .services import public_transaction_id

    now = now or timezone.now()
    account = Account.objects.select_for_update().get(pk=account_id)
    if not account.annual_reset or not account.next_year_end_closing:
        return
    preference = UserPreference.objects.get(user_id=account.user_id)
    while account.next_year_end_closing <= now:
        boundary = account.next_year_end_closing
        occurred_at = boundary - timedelta(microseconds=1)
        closing = Transaction(
            user_id=account.user_id,
            account=account,
            public_id=public_transaction_id(occurred_at),
            kind=Transaction.WITHDRAWAL,
            amount=0,
            fee=0,
            label="general",
            narration="YEAR END CLOSING",
            occurred_at=occurred_at,
            closing_boundary=boundary,
        )
        closing.full_clean()
        closing.save()
        recalculate_closings(account)
        account.next_year_end_closing = next_year_end(preference, boundary)
        Account.objects.filter(pk=account.pk).update(
            next_year_end_closing=account.next_year_end_closing
        )


def process_due_year_ends(user=None, now=None):
    now = now or timezone.now()
    accounts = Account.objects.filter(
        annual_reset=True,
        active=True,
        closed_at__isnull=True,
        next_year_end_closing__lte=now,
    )
    if user is not None:
        accounts = accounts.filter(user=user)
    for account_id in accounts.order_by("pk").values_list("pk", flat=True):
        process_account_year_ends(account_id, now=now)


@transaction.atomic
def reschedule_year_ends(preference, now=None):
    now = now or timezone.now()
    accounts = Account.objects.select_for_update().filter(
        user=preference.user, annual_reset=True
    ).order_by("pk")
    boundary = next_year_end(preference, now)
    for account in accounts:
        account.next_year_end_closing = boundary
        account.save(update_fields=("next_year_end_closing",))
