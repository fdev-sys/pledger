"""
WSGI config for pledger_site project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pledger_site.settings")
django_app = get_wsgi_application()


def application(environ, start_response):
  def custom_start_response(status, response_headers, exc_info=None):
    cleaned_headers = [(k, v.lstrip()) for k, v in response_headers]
    return start_response(status, cleaned_headers, exc_info)

  return django_app(environ, custom_start_response)