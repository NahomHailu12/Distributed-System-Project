from uuid import UUID

from freight_platform.errors import PlatformError


def user_from_claims(claims):
    from .models import User

    try:
        user_id = UUID(claims["sub"])
    except ValueError:
        raise PlatformError("INVALID_TOKEN", "Invalid access token", 401) from None
    user = User.objects.filter(pk=user_id, is_active=True, role=claims["roles"][0]).first()
    if user is None:
        raise PlatformError("INVALID_TOKEN", "Invalid access token", 401)
    return user
