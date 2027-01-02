import os

from django.urls import path
from freight_platform.errors import PlatformError
from freight_platform.health import health_urlpatterns
from freight_platform.lifecycle import SharedShutdownState

from .views import AwardDetail, BidDetail, BidListCreate, LoadDetail, LoadListCreate


def _json_error(code, message, status):
    def handler(request, exception=None):
        return PlatformError(code, message, status).to_json_response()

    return handler


handler400 = _json_error("BAD_REQUEST", "Bad request", 400)
handler403 = _json_error("PERMISSION_DENIED", "Permission denied", 403)
handler404 = _json_error("NOT_FOUND", "Resource not found", 404)


def handler500(request):
    return PlatformError("INTERNAL_ERROR", "Internal server error", 500).to_json_response()


shutdown = SharedShutdownState(os.getenv("MATCHING_SHUTDOWN_FILE"))
urlpatterns = [
    *health_urlpatterns(shutdown),
    path("api/v1/loads", LoadListCreate.as_view(), name="loads"),
    path("api/v1/loads/<uuid:load_id>", LoadDetail.as_view(), name="load-detail"),
    path("api/v1/loads/<uuid:load_id>/bids", BidListCreate.as_view(), name="load-bids"),
    path("api/v1/bids/<uuid:bid_id>", BidDetail.as_view(), name="bid-detail"),
    path("api/v1/loads/<uuid:load_id>/award", AwardDetail.as_view(), name="load-award"),
]
