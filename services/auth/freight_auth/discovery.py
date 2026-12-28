import json

from django.conf import settings
from django.http import JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_GET
from freight_platform.errors import PlatformError
from jwt.algorithms import RSAAlgorithm

from .keys import public_key
from .models import SigningKey


@require_GET
def jwks(request):
    records = SigningKey.objects.filter(status__in=["ACTIVE", "RETIRING"]).order_by("kid")
    keys = []
    try:
        for record in records:
            jwk = json.loads(RSAAlgorithm.to_jwk(public_key(record)))
            keys.append(
                {
                    "kid": record.kid,
                    "kty": "RSA",
                    "alg": "RS256",
                    "use": "sig",
                    "n": jwk["n"],
                    "e": jwk["e"],
                }
            )
        if not keys:
            raise PlatformError("AUTH_KEYS_UNAVAILABLE", "Verification key unavailable", 503)
    except PlatformError as error:
        return error.to_json_response()
    return JsonResponse({"keys": keys}, headers={"Cache-Control": "public, max-age=30"})


@require_GET
def discovery(request):
    origin = settings.AUTH_PUBLIC_ORIGIN
    return JsonResponse(
        {
            "issuer": "freight-auth",
            "token_endpoint": origin + reverse("token"),
            "refresh_endpoint": origin + reverse("refresh"),
            "jwks_uri": origin + reverse("jwks"),
            "grant_types_supported": ["password", "client_credentials"],
            "id_token_signing_alg_values_supported": ["RS256"],
        }
    )
