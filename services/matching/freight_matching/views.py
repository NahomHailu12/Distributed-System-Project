"""Matching service endpoints M1-M3, M5-M7, and M9 (LLD v0.2 §5.2–5.3).

M8 (award) awaits Escrow I1 (T08) and ServiceClient (T24).
M4 (cancel) and hold-expiry consumer are Tier 2.
M2 public open-loads list uses the Redis cache (PR 4).
"""

from django.db import IntegrityError, connection, transaction
from freight_platform.audit import audit_action, audited, set_audit_resource
from freight_platform.authentication import BearerAuthentication
from freight_platform.errors import PlatformError
from freight_platform.idempotency import idempotent
from freight_platform.pagination import paginate
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .cache import (
    get_open_loads_cache,
    invalidate_open_loads_cache,
    validate_pagination_params,
)
from .models import LOAD_STATUSES, Award, Bid, Load
from .parsers import MatchingJSONParser
from .serializers import (
    parse_create_bid,
    parse_create_load,
    serialize_award,
    serialize_bid,
    serialize_load,
)

LOAD_READ_ROLES = frozenset({"SHIPPER", "TRUCK_OWNER", "BROKER", "FINANCE_OFFICER"})
BID_CREATE_ROLES = frozenset({"TRUCK_OWNER", "BROKER"})


def _require_role(user, allowed):
    if user.role not in allowed:
        raise PlatformError("PERMISSION_DENIED", "Permission denied", 403)


def authorize_create_load(request):
    return request.user.role == "SHIPPER"


def authorize_place_bid(request, load_id):
    return request.user.role in BID_CREATE_ROLES


class MatchingView(APIView):
    authentication_classes = [BearerAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = [MatchingJSONParser]


class LoadListCreate(MatchingView):
    def get(self, request):
        _require_role(request.user, LOAD_READ_ROLES)
        mine_raw = request.query_params.get("mine", "")
        mine = mine_raw.lower() == "true"
        if mine_raw and mine_raw.lower() not in {"true", "false"}:
            raise PlatformError("VALIDATION_ERROR", "mine must be true or false", 400)
        queryset = Load.objects.all()
        if mine:
            _require_role(request.user, {"SHIPPER"})
            queryset = queryset.filter(shipper_id=request.user.pk)
        status_param = request.query_params.get("status")
        if status_param is not None:
            if status_param not in LOAD_STATUSES:
                raise PlatformError("VALIDATION_ERROR", "Invalid load status filter", 400)
            queryset = queryset.filter(status=status_param)
        elif not mine:
            queryset = queryset.filter(status="OPEN")
        limit = request.query_params.get("limit", 20)
        cursor = request.query_params.get("cursor")
        limit, cursor = validate_pagination_params(limit, cursor, Load._meta.pk)
        use_cache = not mine and (status_param is None or status_param == "OPEN")

        def load_page():
            return paginate(
                queryset,
                limit=limit,
                cursor=cursor,
                serialize=lambda load: serialize_load(load, include_private=mine),
            )

        result = (
            get_open_loads_cache().get_or_build(limit=limit, cursor=cursor, loader=load_page)
            if use_cache
            else load_page()
        )
        return Response(result, status=200)

    @audit_action("LOAD_CREATE", "load")
    @idempotent(authorize=authorize_create_load)
    @audited
    def post(self, request):
        _require_role(request.user, {"SHIPPER"})
        fields = parse_create_load(request.data)
        load = Load.objects.create(shipper_id=request.user.pk, status="OPEN", **fields)
        set_audit_resource(request, load.id)
        transaction.on_commit(invalidate_open_loads_cache)
        return Response(serialize_load(load, include_private=True), status=201)


class LoadDetail(MatchingView):
    def get(self, request, load_id):
        _require_role(request.user, LOAD_READ_ROLES)
        load = Load.objects.filter(pk=load_id).first()
        if load is None:
            raise PlatformError("NOT_FOUND", "Load not found", 404)
        is_owner = request.user.role == "SHIPPER" and load.shipper_id == request.user.pk
        return Response(serialize_load(load, include_private=is_owner), status=200)


class BidListCreate(MatchingView):
    def get(self, request, load_id):
        role = request.user.role
        load = Load.objects.filter(pk=load_id).first()
        if load is None:
            raise PlatformError("NOT_FOUND", "Load not found", 404)
        if role == "SHIPPER":
            if load.shipper_id != request.user.pk:
                raise PlatformError("PERMISSION_DENIED", "Permission denied", 403)
            queryset = Bid.objects.filter(load_id=load_id)
        elif role in BID_CREATE_ROLES:
            # Row-level filter in SQL, never in Python after fetching (LLD §5.3).
            queryset = Bid.objects.filter(load_id=load_id, bidder_id=request.user.pk)
        else:
            raise PlatformError("PERMISSION_DENIED", "Permission denied", 403)
        result = paginate(
            queryset,
            limit=request.query_params.get("limit", 20),
            cursor=request.query_params.get("cursor"),
            serialize=serialize_bid,
        )
        return Response(result, status=200)

    # Platform AuditMiddleware captures resource_kwarg before view execution, so
    # pre-creation failures record resource_type="bid" with the target load_id;
    # successful bids overwrite it with bid.id via set_audit_resource below.
    @audit_action("BID_PLACE", "bid", resource_kwarg="load_id")
    @idempotent(authorize=authorize_place_bid)
    @audited
    def post(self, request, load_id):
        _require_role(request.user, BID_CREATE_ROLES)
        parsed = parse_create_bid(request.data, request.user.role, request.user.pk)
        # FOR SHARE blocks concurrent award/cancel without serializing concurrent bids (LLD §5.3).
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT status, price_min_minor, price_max_minor FROM loads "
                "WHERE id = %s FOR SHARE",
                [str(load_id)],
            )
            row = cursor.fetchone()
        if row is None:
            raise PlatformError("NOT_FOUND", "Load not found", 404)
        status, price_min, price_max = row
        if status != "OPEN":
            raise PlatformError("LOAD_NOT_OPEN", "Load is not open for bidding", 409)
        if not price_min <= parsed["amount_minor"] <= price_max:
            raise PlatformError(
                "VALIDATION_ERROR",
                "amountMinor must be within the load price range",
                422,
            )
        try:
            bid = Bid.objects.create(
                load_id=load_id,
                bidder_id=request.user.pk,
                bidder_role=request.user.role,
                truck_owner_id=parsed["truck_owner_id"],
                amount_minor=parsed["amount_minor"],
                status="PLACED",
            )
        except IntegrityError as exc:
            cause = exc.__cause__
            diag = getattr(cause, "diag", None)
            constraint = getattr(diag, "constraint_name", None)
            pgcode = getattr(cause, "pgcode", None)
            if constraint == "bids_load_bidder_unique" and pgcode in (None, "23505"):
                raise PlatformError(
                    "BID_EXISTS", "Bidder has already bid on this load", 409
                ) from None
            raise
        set_audit_resource(
            request,
            bid.id,
            on_behalf_of=parsed["truck_owner_id"] if request.user.role == "BROKER" else None,
        )
        return Response(serialize_bid(bid), status=201)


class BidDetail(MatchingView):
    def get(self, request, bid_id):
        role = request.user.role
        _require_role(request.user, BID_CREATE_ROLES | {"SHIPPER"})
        if role == "SHIPPER":
            queryset = Bid.objects.filter(pk=bid_id, load__shipper_id=request.user.pk)
        else:
            # Row-level filter in SQL, never in Python after fetching (LLD §5.3).
            queryset = Bid.objects.filter(pk=bid_id, bidder_id=request.user.pk)
        bid = queryset.first()
        if bid is None:
            if Bid.objects.filter(pk=bid_id).exists():
                raise PlatformError("PERMISSION_DENIED", "Permission denied", 403)
            raise PlatformError("NOT_FOUND", "Bid not found", 404)
        return Response(serialize_bid(bid), status=200)


class AwardDetail(MatchingView):
    def get(self, request, load_id):
        award = Award.objects.filter(load_id=load_id).first()
        if award is None:
            raise PlatformError("NOT_FOUND", "Award not found", 404)
        user_id = request.user.pk
        role = request.user.role
        allowed = (
            role == "FINANCE_OFFICER"
            or (role == "SHIPPER" and award.shipper_id == user_id)
            or (role == "TRUCK_OWNER" and award.truck_owner_id == user_id)
            or (role == "BROKER" and award.broker_id == user_id)
        )
        if not allowed:
            raise PlatformError("PERMISSION_DENIED", "Permission denied", 403)
        return Response(serialize_award(award), status=200)
