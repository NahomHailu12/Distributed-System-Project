from django.contrib.auth.hashers import check_password, make_password
from django.utils import timezone
from freight_platform.audit import audit_action, audited, set_audit_resource
from freight_platform.authentication import BearerAuthentication
from freight_platform.errors import PlatformError
from freight_platform.idempotency import idempotent
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import RefreshToken, User
from .parsers import AuthJSONParser
from .tokens import issue, rotate, token_hash


def field(request, name, limit):
    value = request.data.get(name) if isinstance(request.data, dict) else None
    if not isinstance(value, str) or not value or len(value) > limit or not value.isprintable():
        raise PlatformError("VALIDATION_ERROR", "Invalid request body", 400)
    return value


def refresh_token(request):
    value = field(request, "refreshToken", 128)
    if not value.isascii():
        raise PlatformError("VALIDATION_ERROR", "Invalid request body", 400)
    return value


class AuthView(APIView):
    authentication_classes = [BearerAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = [AuthJSONParser]
    renderer_classes = [JSONRenderer]


class TokenResponse(AuthView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        response["Pragma"] = "no-cache"
        return response


@audit_action("AUTH_LOGIN", "user")
class Token(TokenResponse):
    @audited
    def post(self, request):
        if field(request, "grant_type", 64) != "password":
            raise PlatformError("UNSUPPORTED_GRANT_TYPE", "Unsupported grant type", 400)
        username = field(request, "username", 150)
        password = field(request, "password", 1024)
        user = User.objects.filter(username=username).first()
        # Django performs a dummy hash for an unusable password, including unknown users.
        digest = user.password_hash if user else make_password(None)
        if not check_password(password, digest) or not user.is_active:
            raise PlatformError("INVALID_CREDENTIALS", "Invalid credentials", 401)
        if (
            not User.objects.select_for_update()
            .filter(pk=user.pk, is_active=True, role=user.role, password_hash=user.password_hash)
            .exists()
        ):
            raise PlatformError("INVALID_CREDENTIALS", "Invalid credentials", 401)
        request.user = user
        set_audit_resource(request, user.pk)
        return Response(issue(user))


@audit_action("AUTH_REFRESH", "user")
class Refresh(TokenResponse):
    @audited
    def post(self, request):
        user, tokens = rotate(refresh_token(request))
        request.user = user
        set_audit_resource(request, user.pk)
        return Response(tokens)


def authorize_logout(request):
    raw = refresh_token(request)
    if raw == request.headers.get("Idempotency-Key"):
        raise PlatformError("INVALID_IDEMPOTENCY_KEY", "Use a separate idempotency key", 400)
    digest = token_hash(raw)
    owner = (
        User.objects.select_for_update()
        .filter(pk=request.user.pk, is_active=True, role=request.user.role)
        .first()
    )
    if owner is None:
        return False
    token = RefreshToken.objects.select_for_update().filter(user=owner, token_hash=digest).first()
    if token is None:
        return False
    request.session_id = token.session_id
    set_audit_resource(request, token.session_id)
    return True


@audit_action("AUTH_LOGOUT", "session")
class Logout(AuthView):
    @idempotent(authorize=authorize_logout)
    @audited
    def post(self, request):
        RefreshToken.objects.filter(
            user=request.user, session_id=request.session_id, revoked_at__isnull=True
        ).update(revoked_at=timezone.now())
        return Response(status=204)


class Profile(AuthView):
    def get(self, request):
        user = request.user
        return Response({"id": str(user.pk), "username": user.username, "role": user.role})
