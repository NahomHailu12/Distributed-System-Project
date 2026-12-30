from io import BytesIO

from freight_platform.errors import PlatformError
from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser


class MatchingJSONParser(JSONParser):
    """Enforce the 64 KiB payload limit (LLD §2.4, §8.9)."""

    def parse(self, stream, media_type=None, parser_context=None):
        body = stream.read(65537)
        if len(body) > 65536:
            raise PlatformError("PAYLOAD_TOO_LARGE", "Request body exceeds 64 KiB", 413)
        try:
            return super().parse(BytesIO(body), media_type, parser_context)
        except (ParseError, LookupError, RecursionError):
            raise PlatformError("VALIDATION_ERROR", "Invalid JSON body", 400) from None
