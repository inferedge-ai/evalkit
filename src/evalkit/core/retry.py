import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from random import uniform

import anyio
import httpx2

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Retry:
    total: int = 0
    allowed_methods: tuple[str, ...] = ("GET", "HEAD")
    status_forcelist: tuple[int, ...] = ()
    retry_on_exceptions: tuple[type[Exception], ...] = ()
    backoff_factor: float = 0.0
    max_backoff_wait: float = 120.0
    jitter: Callable[[float, float], float] = uniform

    def is_retryable_method(self, method: str) -> bool:
        return method.upper() in self.allowed_methods

    def backoff(self, attempt: int) -> float:
        return min(
            self.max_backoff_wait, self.backoff_factor * 2 ** (attempt + 1) * self.jitter(0, 1)
        )

    def wait(self, response: httpx2.Response | None, attempt: int) -> float:
        if response is not None:
            retry_after = parse_retry_after(response.headers.get("Retry-After", ""))
            if retry_after is not None and retry_after > 0:
                return min(retry_after, self.max_backoff_wait)
        return self.backoff(attempt)


def parse_retry_after(value: str) -> float | None:
    value = value.strip()
    if not value:
        return None
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())


def is_replayable(request: httpx2.Request) -> bool:
    return isinstance(request.stream, httpx2.SyncByteStream) and isinstance(
        request.stream, httpx2.AsyncByteStream
    )


def _log_retry(request: httpx2.Request, reason: str, attempt: int, policy: Retry) -> None:
    LOGGER.warning(
        "retrying %s %s after %s (attempt %s/%s)",
        request.method,
        request.url,
        reason,
        attempt + 1,
        policy.total + 1,
    )


class RetryTransport(httpx2.BaseTransport, httpx2.AsyncBaseTransport):
    def __init__(
        self,
        transport: httpx2.BaseTransport | httpx2.AsyncBaseTransport,
        retry: Retry,
    ):
        if not isinstance(transport, httpx2.BaseTransport | httpx2.AsyncBaseTransport):
            raise TypeError(
                "RetryTransport wraps an httpx2.BaseTransport or httpx2.AsyncBaseTransport, "
                f"got {type(transport).__name__}"
            )
        self.transport = transport
        self.retry = retry

    def _sync_transport(self) -> httpx2.BaseTransport:
        if not isinstance(self.transport, httpx2.BaseTransport):
            raise TypeError(
                f"{type(self.transport).__name__} is not an httpx2.BaseTransport, "
                "so it cannot serve a sync client"
            )
        return self.transport

    def _async_transport(self) -> httpx2.AsyncBaseTransport:
        if not isinstance(self.transport, httpx2.AsyncBaseTransport):
            raise TypeError(
                f"{type(self.transport).__name__} is not an httpx2.AsyncBaseTransport, "
                "so it cannot serve an async client"
            )
        return self.transport

    def _policy(self, request: httpx2.Request) -> Retry:
        return request.extensions.get("retry", self.retry)

    def _is_last(self, policy: Retry, request: httpx2.Request, attempt: int) -> bool:
        return (
            attempt >= policy.total
            or not policy.is_retryable_method(request.method)
            or not is_replayable(request)
        )

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        transport = self._sync_transport()
        policy = self._policy(request)
        attempt = 0
        while True:
            last = self._is_last(policy, request, attempt)
            try:
                response = transport.handle_request(request)
            except policy.retry_on_exceptions as exc:
                if last:
                    raise
                _log_retry(request, type(exc).__name__, attempt, policy)
                time.sleep(policy.wait(None, attempt))
                attempt += 1
                continue
            if last or response.status_code not in policy.status_forcelist:
                return response
            response.close()
            _log_retry(request, str(response.status_code), attempt, policy)
            time.sleep(policy.wait(response, attempt))
            attempt += 1

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        transport = self._async_transport()
        policy = self._policy(request)
        attempt = 0
        while True:
            last = self._is_last(policy, request, attempt)
            try:
                response = await transport.handle_async_request(request)
            except policy.retry_on_exceptions as exc:
                if last:
                    raise
                _log_retry(request, type(exc).__name__, attempt, policy)
                await anyio.sleep(policy.wait(None, attempt))
                attempt += 1
                continue
            if last or response.status_code not in policy.status_forcelist:
                return response
            await response.aclose()
            _log_retry(request, str(response.status_code), attempt, policy)
            await anyio.sleep(policy.wait(response, attempt))
            attempt += 1

    def close(self) -> None:
        self._sync_transport().close()

    async def aclose(self) -> None:
        await self._async_transport().aclose()
