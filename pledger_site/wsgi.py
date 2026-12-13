"""
WSGI config for pledger_site project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os
import re

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pledger_site.settings")
app = get_wsgi_application()

from .startup import run_startup_migrations

run_startup_migrations()

VALID_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+\-.^_`|~]+$")


def application(environ, start_response):
  def custom_start_response(status, response_headers, exc_info=None):
    cleaned_headers = []
    for name, value in response_headers:
      cleaned_value = "".join(
        character
        for character in str(value)
        if ord(character) >= 32 and ord(character) != 127 or ord(character) == 9
      ).strip(" \t")
      if VALID_HEADER_NAME.fullmatch(str(name)):
        cleaned_headers.append((name, cleaned_value))
    return start_response(status, cleaned_headers, exc_info)

  return app(environ, custom_start_response)