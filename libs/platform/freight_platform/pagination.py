"""Descending keyset pagination over (created_at, primary key), LLD 2.4."""

import base64
import binascii
import json
from datetime import UTC, datetime

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils.timezone import is_aware

from freight_platform.errors import PlatformError


def _invalid_cursor():
    return PlatformError("INVALID_CURSOR", "Invalid pagination cursor", 400)


def encode_cursor(created_at: datetime, pk) -> str:
    if not is_aware(created_at):
        raise ValueError("Cursor timestamp must be timezone-aware")
    value = [
        created_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        pk if type(pk) is int else str(pk),
    ]
    return (
        base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode())
        .rstrip(b"=")
        .decode("ascii")
    )


def decode_cursor(cursor: str, pk_field):
    try:
        if not isinstance(cursor, str) or not 1 <= len(cursor) <= 512 or "=" in cursor:
            raise ValueError
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != cursor:
            raise ValueError
        value = json.loads(raw)
        if not isinstance(value, list) or len(value) != 2 or type(value[1]) not in (str, int):
            raise ValueError
        timestamp = datetime.fromisoformat(value[0].replace("Z", "+00:00"))
        if not is_aware(timestamp) or timestamp.utcoffset() != UTC.utcoffset(timestamp):
            raise ValueError
        pk = pk_field.to_python(value[1])
        if pk is None:
            raise ValueError
        return timestamp, pk
    except (ValueError, TypeError, AttributeError, binascii.Error, ValidationError):
        raise _invalid_cursor() from None


def paginate(queryset, *, limit=20, cursor=None, serialize=lambda obj: obj):
    """Apply to an already authorized and filtered queryset. No offset or count query."""
    try:
        if isinstance(limit, bool) or not isinstance(limit, str | int):
            raise ValueError
        limit = int(limit)
        if not 1 <= limit <= 100:
            raise ValueError
    except (ValueError, TypeError):
        raise PlatformError("VALIDATION_ERROR", "Limit must be between 1 and 100", 400) from None
    if cursor is not None:
        timestamp, pk = decode_cursor(cursor, queryset.model._meta.pk)
        queryset = queryset.filter(Q(created_at__lt=timestamp) | Q(created_at=timestamp, pk__lt=pk))
    rows = list(queryset.order_by("-created_at", "-pk")[: limit + 1])
    has_next = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": [serialize(row) for row in rows],
        "nextCursor": encode_cursor(rows[-1].created_at, rows[-1].pk) if has_next else None,
    }
