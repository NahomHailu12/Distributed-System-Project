"""Request correlation and request-local logging context for Django."""

import asyncio
import logging
import re
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass
from functools import cache
from time import monotonic
from typing import Any
from uuid import uuid4

CORRELATION_HEADER = "X-Correlation-Id"
_VALID_ID = re.compile(r"[\x21-\x7e]{1,128}\Z")
_correlation_id: ContextVar[str | None] = ContextVar("correlation_id", default=None)


@dataclass(frozen=True)
class RequestContext:
    request: Any
    started: float


_request_context: ContextVar[RequestContext | None] = ContextVar("request_context", default=None)
_logger = logging.getLogger("freight_platform.request")


def get_correlation_id() -> str | None:
    """Return the current request's ID, or None outside a request."""
    return _correlation_id.get()


def correlation_headers() -> dict[str, str]:
    """Return headers to forward the current ID on an outbound request."""
    return {CORRELATION_HEADER: get_correlation_id() or str(uuid4())}


def create_detached_task(coroutine, *, name: str | None = None) -> asyncio.Task:
    """Start a task with a fresh context. The caller owns its lifetime."""
    return asyncio.create_task(coroutine, name=name, context=Context())


def get_request_context() -> RequestContext | None:
    """Return request metadata for the JSON formatter."""
    return _request_context.get()


@contextmanager
def _activate_context(correlation_id: str, context: RequestContext):
    id_token = _correlation_id.set(correlation_id)
    context_token = _request_context.set(context)
    try:
        yield
    finally:
        _request_context.reset(context_token)
        _correlation_id.reset(id_token)


def _log_finished(context: RequestContext, status: int) -> None:
    _logger.info(
        "Request completed",
        extra={"status": status, "duration_ms": (monotonic() - context.started) * 1000},
    )


def _log_failed(context: RequestContext) -> None:
    _logger.exception(
        "Request failed",
        extra={"status": 500, "duration_ms": (monotonic() - context.started) * 1000},
    )


class _AsyncResponseMixin:
    async def __aiter__(self):
        # Django's nested async generators do not forward aclose on disconnect.
        iterator = self._iterator
        try:
            async for chunk in iterator:
                yield self.make_bytes(chunk)
        finally:
            await self.aclose()

    async def aclose(self):
        """Close the stream from an async caller, waiting for resource cleanup."""
        await self._close_platform_stream()


@cache
def _async_response_type(response_type):
    return type(f"Correlated{response_type.__name__}", (_AsyncResponseMixin, response_type), {})


def _wrap_stream(response: Any, correlation_id: str, context: RequestContext) -> None:
    # Django's public streaming_content wraps the original iterator. Retain the
    # original for deterministic close/aclose when the stream is interrupted.
    original = response._iterator
    content = response.streaming_content
    original_close = getattr(original, "close", None)
    closed = False

    def close_original():
        nonlocal closed
        if original_close is not None and not closed:
            closed = True
            with _activate_context(correlation_id, context):
                original_close()

    # Django also closes the original iterator when the response is closed.
    # Keep its cleanup in the request context and avoid closing it twice.
    if original_close is not None:
        response._resource_closers = [
            close_original if closer == original_close else closer
            for closer in response._resource_closers
        ]

    if response.is_async:
        async_closed = False
        original_close_lock = asyncio.Lock()
        stream_close_lock = asyncio.Lock()

        async def close_original_async():
            nonlocal async_closed
            async with original_close_lock:
                if not async_closed:
                    close = getattr(original, "aclose", None)
                    if close is not None:
                        with _activate_context(correlation_id, context):
                            await close()
                    async_closed = True

        async def close_stream():
            async with stream_close_lock:
                await response._iterator.aclose()
                await close_original_async()

        def close_stream_sync():
            if async_closed:
                return
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                asyncio.run(close_stream())
            else:
                response._platform_close_task = loop.create_task(close_stream())

        async def async_stream():
            iterator = aiter(content)
            try:
                while True:
                    with _activate_context(correlation_id, context):
                        try:
                            chunk = await anext(iterator)
                        except StopAsyncIteration:
                            _log_finished(context, response.status_code)
                            return
                        except Exception:
                            _log_failed(context)
                            raise
                    yield chunk
            finally:
                await close_original_async()

        response.streaming_content = async_stream()
        response._close_platform_stream = close_stream
        response.__class__ = _async_response_type(type(response))
        response._resource_closers.append(close_stream_sync)
    else:

        def sync_stream():
            iterator = iter(content)
            try:
                while True:
                    with _activate_context(correlation_id, context):
                        try:
                            chunk = next(iterator)
                        except StopIteration:
                            _log_finished(context, response.status_code)
                            return
                        except Exception:
                            _log_failed(context)
                            raise
                    yield chunk
            finally:
                close_original()

        response.streaming_content = sync_stream()


class CorrelationMiddleware:
    """Synchronous Django middleware, adaptable by Django under ASGI."""

    def __init__(self, get_response: Any) -> None:
        # Install before downstream code creates records, even with queue listeners.
        from freight_platform.logging import install_log_record_context

        install_log_record_context()
        self.get_response = get_response

    def __call__(self, request: Any) -> Any:
        supplied = request.META.get("HTTP_X_CORRELATION_ID", "")
        # Reject malformed or oversized values before reflecting them in headers or logs.
        correlation_id = supplied if _VALID_ID.fullmatch(supplied) else str(uuid4())
        context = RequestContext(request, monotonic())
        request.correlation_id = correlation_id
        with _activate_context(correlation_id, context):
            try:
                response = self.get_response(request)
                response[CORRELATION_HEADER] = correlation_id
                if getattr(response, "file_to_stream", None) is not None and request.META.get(
                    "wsgi.file_wrapper"
                ):
                    # WSGI will serve the file directly through its native wrapper.
                    _log_finished(context, response.status_code)
                elif getattr(response, "streaming", False):
                    _wrap_stream(response, correlation_id, context)
                else:
                    _log_finished(context, response.status_code)
                return response
            except Exception:
                _log_failed(context)
                raise
