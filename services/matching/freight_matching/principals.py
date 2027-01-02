from dataclasses import dataclass
from uuid import UUID

from freight_platform.errors import PlatformError
from freight_platform.jwt import ROLES

USER_ROLES = ROLES - {"SERVICE"}


@dataclass(frozen=True)
class AuthenticatedUser:
    pk: UUID
    role: str

    @property
    def is_authenticated(self) -> bool:
        return True


def principal_from_claims(claims):
    """Map verified freight-api JWT claims to a stateless principal.

    Rejects SERVICE tokens (which belong only on internal listeners) and
    never reads gateway-supplied identity headers.
    """
    try:
        user_id = UUID(str(claims["sub"]))
        roles = claims["roles"]
        if not isinstance(roles, list) or len(roles) != 1 or roles[0] not in USER_ROLES:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise PlatformError("INVALID_TOKEN", "Invalid access token", 401) from None
    return AuthenticatedUser(pk=user_id, role=roles[0])
