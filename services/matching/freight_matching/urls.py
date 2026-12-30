import os

from django.urls import path
from freight_platform.health import health_urlpatterns
from freight_platform.lifecycle import SharedShutdownState

from .views import AwardDetail, BidDetail, BidListCreate, LoadDetail, LoadListCreate

shutdown = SharedShutdownState(os.getenv("MATCHING_SHUTDOWN_FILE"))
urlpatterns = [
    *health_urlpatterns(shutdown),
    path("api/v1/loads", LoadListCreate.as_view(), name="loads"),
    path("api/v1/loads/<uuid:load_id>", LoadDetail.as_view(), name="load-detail"),
    path("api/v1/loads/<uuid:load_id>/bids", BidListCreate.as_view(), name="load-bids"),
    path("api/v1/bids/<uuid:bid_id>", BidDetail.as_view(), name="bid-detail"),
    path("api/v1/loads/<uuid:load_id>/award", AwardDetail.as_view(), name="load-award"),
]
