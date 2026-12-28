"""DRF adapter for a service-configured TokenVerifier."""

from django.conf import settings
from rest_framework.authentication import BaseAuthentication

from freight_platform.errors import PlatformError


class BearerAuthentication(BaseAuthentication):
    """Map verified claims to the service's authenticated principal."""

    def authenticate(self, request):
        header = request.headers.get("Authorization", "").split()
        if not header or header[0].lower() != "bearer":
            return None
        try:
            if len(header) != 2:
                raise PlatformError("INVALID_TOKEN", "Invalid access token", 401)
            claims = settings.FREIGHT_TOKEN_VERIFIER.verify(header[1])
            principal = settings.FREIGHT_TOKEN_PRINCIPAL_FACTORY(claims)
        except Exception:
            # DRF only resets the principal automatically for APIException.
            # Do not attribute a rejected bearer request to an existing session.
            request.user = None
            raise
        return principal, claims

    def authenticate_header(self, request):
        return "Bearer"
