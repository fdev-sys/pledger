from django.db.models.signals import post_delete
from django.dispatch import receiver

from .models import Account, Transaction
from .year_end import recalculate_closings


@receiver(post_delete, sender=Transaction)
def recalculate_after_transaction_delete(sender, instance, **kwargs):
    if instance.closing_boundary:
        return
    account = Account.objects.select_for_update().filter(pk=instance.account_id).first()
    if account:
        recalculate_closings(account)
