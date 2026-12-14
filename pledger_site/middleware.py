import re
from zoneinfo import ZoneInfo

from django.utils import timezone


VALID_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+\-.^_`|~]+$")


def sanitize_header_value(value):
    if value is None:
        return ""
    return "".join(
        character
        for character in str(value)
        if ord(character) >= 32
        and ord(character) != 127
        or ord(character) == 9
    ).strip(" \t").strip(" \n").strip(" \r")


class SafeResponseHeadersMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        for name, value in list(response.items()):
            if not VALID_HEADER_NAME.fullmatch(str(name)):
                del response[name]
                continue
            cleaned_value = sanitize_header_value(value)
            if cleaned_value != value:
                del response[name]
                response[name] = cleaned_value
        return response


class YearEndClosingMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated:
            from ledger.year_end import process_due_year_ends

            process_due_year_ends(user=request.user)
        return self.get_response(request)


class UserTimezoneMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated:
            from ledger.models import UserPreference

            zone = UserPreference.objects.filter(user=request.user).values_list(
                "year_end_timezone", flat=True
            ).first()
        else:
            zone = None
        with timezone.override(ZoneInfo(zone) if zone else None):
            return self.get_response(request)
