import os

from freight_platform.jwt import JwksCache, TokenVerifier

from .config import (
    cache_enabled,
    database_port,
    optional_port,
    optional_positive_int,
    required,
    secret,
)
from .principals import principal_from_claims

SECRET_KEY = secret("MATCHING_DJANGO_SECRET_FILE")
DEBUG = False
ALLOWED_HOSTS = required("MATCHING_ALLOWED_HOSTS").split(",")
ROOT_URLCONF = "freight_matching.urls"
INSTALLED_APPS = ["freight_platform.apps.FreightPlatformConfig", "freight_matching"]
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
        "NAME": "matching_db",
        "HOST": required("MATCHING_DB_HOST"),
        "PORT": database_port(),
        "USER": required("MATCHING_DB_USER"),
        "PASSWORD": secret("MATCHING_DB_PASSWORD_FILE"),
    }
}
FREIGHT_TOKEN_VERIFIER = TokenVerifier(
    JwksCache(os.getenv("MATCHING_JWKS_URL", "http://auth-service:8000/.well-known/jwks.json")),
    audience="freight-api",
)
FREIGHT_TOKEN_PRINCIPAL_FACTORY = principal_from_claims
MATCHING_CACHE_ENABLED = cache_enabled()
MATCHING_REDIS_HOST = os.getenv("INFRA_REDIS_HOST", "redis").strip()
MATCHING_REDIS_PORT = optional_port("INFRA_REDIS_PORT", 6379)
MATCHING_CACHE_TTL_SECONDS = optional_positive_int("MATCHING_CACHE_TTL_SECONDS", 5)
REST_FRAMEWORK = {
    "UNAUTHENTICATED_USER": None,
    "EXCEPTION_HANDLER": "freight_platform.errors.drf_exception_handler",
}
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "json": {
            "()": "freight_platform.logging.JsonFormatter",
            "service": "matching",
            "instance": required("MATCHING_INSTANCE"),
        }
    },
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "json"}},
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {"django": {"handlers": ["console"], "propagate": False}},
}
