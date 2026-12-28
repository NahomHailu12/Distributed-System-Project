from .config import database_port, required, secret
from .keys import verifier
from .principals import user_from_claims

SECRET_KEY = secret("AUTH_DJANGO_SECRET_FILE")
DEBUG = False
ALLOWED_HOSTS = required("AUTH_ALLOWED_HOSTS").split(",")
ROOT_URLCONF = "freight_auth.urls"
INSTALLED_APPS = ["freight_platform.apps.FreightPlatformConfig", "freight_auth"]
MIDDLEWARE = [
    "freight_platform.correlation.CorrelationMiddleware",
    "freight_platform.audit.AuditMiddleware",
]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
TIME_ZONE = "UTC"
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "auth_db",
        "HOST": required("AUTH_DB_HOST"),
        "PORT": database_port(),
        "USER": required("AUTH_DB_USER"),
        "PASSWORD": secret("AUTH_DB_PASSWORD_FILE"),
    }
}
PASSWORD_HASHERS = ["django.contrib.auth.hashers.Argon2PasswordHasher"]
FREIGHT_TOKEN_VERIFIER = verifier
FREIGHT_TOKEN_PRINCIPAL_FACTORY = user_from_claims
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["freight_platform.authentication.BearerAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_PARSER_CLASSES": ["freight_auth.parsers.AuthJSONParser"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "UNAUTHENTICATED_USER": None,
    "EXCEPTION_HANDLER": "freight_platform.errors.drf_exception_handler",
}
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "json": {
            "()": "freight_platform.logging.JsonFormatter",
            "service": "auth",
            "instance": required("AUTH_INSTANCE"),
        }
    },
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "json"}},
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {"django": {"handlers": ["console"], "propagate": False}},
}
