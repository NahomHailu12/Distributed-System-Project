from django.urls import path
from freight_platform.health import ShutdownState, health_urlpatterns

from .discovery import discovery, jwks
from .views import Logout, Profile, Refresh, Token

shutdown = ShutdownState()
urlpatterns = [
    *health_urlpatterns(shutdown),
    path("api/v1/auth/token", Token.as_view(), name="token"),
    path("api/v1/auth/refresh", Refresh.as_view(), name="refresh"),
    path(".well-known/jwks.json", jwks, name="jwks"),
    path(".well-known/openid-configuration", discovery),
    path("api/v1/auth/logout", Logout.as_view()),
    path("api/v1/users/me", Profile.as_view()),
]
