from django.core.management.base import BaseCommand

from ledger.year_end import process_due_year_ends


class Command(BaseCommand):
    help = "Create any due financial year-end closing transactions."

    def handle(self, *args, **options):
        process_due_year_ends()
        self.stdout.write(self.style.SUCCESS("Due financial year-end closings processed."))
