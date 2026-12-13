import os

from django.conf import settings
from django.core.management import call_command


def run_startup_migrations():
    configured = os.environ.get("DJANGO_RUN_MIGRATIONS_ON_STARTUP")
    if configured is None:
        should_run = not settings.DEBUG
    else:
        should_run = configured == "1"
    if should_run:
        call_command("migrate", interactive=False)
