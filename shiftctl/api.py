"""Traffic API client: rate limit, retries, pagination and conditional writes."""

import http.client
import json
import os
import random
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from .config import Config, InputError, is_int, weight_problems
from .observability import Metrics, log
from .planner import Weights

MAX_ATTEMPTS = 6
BACKOFF_BASE_SECONDS = 0.25
BACKOFF_CAP_SECONDS = 8.0
# The API allows about 5 requests/s across all clients. Stay below it to leave room for others.
REQUESTS_PER_SECOND = 4.0


class ApiError(Exception):
    """A request failed for good. `maybe_applied` is False if the API refused a write outright."""

    def __init__(self, message: str, maybe_applied: bool = True):
        super().__init__(message)
        self.maybe_applied = maybe_applied


class Stopped(Exception):
    """A signal arrived while waiting. `maybe_applied` is False if nothing had been sent yet."""

    def __init__(self, maybe_applied: bool):
        super().__init__("stopped by a signal")
        self.maybe_applied = maybe_applied


@dataclass(frozen=True)
class Record:
    weights: Weights
    version: int
    etag: str
    updated_by: str


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would send the token on to whatever host a redirect names."""

    def redirect_request(self, *args):
        return None


class _RateLimiter:
    """Spaces requests from all threads evenly."""

    def __init__(self, per_second: float):
        self._interval = 1 / per_second
        self._lock = threading.Lock()
        self._next = 0.0

    def try_acquire(self) -> float:
        """Take the slot and return 0, or return how long to wait before trying again."""
        with self._lock:
            now = time.monotonic()
            if now >= self._next:
                self._next = now + self._interval
                return 0.0
            return self._next - now

    def pause(self, seconds: float) -> None:
        """Hold back every thread, because a 429 applies to all of them."""
        with self._lock:
            self._next = max(self._next, time.monotonic() + seconds)


def read_token(config: Config) -> str:
    token = os.environ.get(config.token_env, "")
    # http.client puts an invalid header value, here the token, in its error message
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise InputError(f"environment variable {config.token_env} must hold the API token")
    return token


class Client:
    def __init__(
        self,
        config: Config,
        token: str,
        metrics: Metrics,
        stop: threading.Event,
    ):
        self._base_url = config.base_url
        self._timeout = config.timeout_seconds
        self._token = token
        self._metrics = metrics
        self._stop = stop
        self._limiter = _RateLimiter(REQUESTS_PER_SECOND)
        self._opener = urllib.request.build_opener(_NoRedirect)

    def list_records(self) -> dict[str, dict]:
        """Return every live record by hostname, or raise. Never returns a partial list."""
        records, cursor, seen = {}, None, set()
        while True:
            query = {"limit": 100} | ({} if cursor is None else {"cursor": cursor})
            _, page = self._request("GET", f"/v1/records?{urlencode(query)}")
            try:
                records |= {item["hostname"]: item for item in page["items"]}
                cursor = page["next_cursor"]
            except (KeyError, TypeError) as exc:
                raise ApiError(f"malformed page of records: {exc!r}") from exc
            if cursor is None:
                return records
            if cursor in seen:
                raise ApiError("the record list repeats a cursor, so it would never end")
            seen.add(cursor)

    def get_record(self, hostname: str, *, ignore_stop=False, context=None) -> Record:
        headers, body = self._request(
            "GET", f"/v1/records/{quote(hostname)}", ignore_stop=ignore_stop, context=context
        )
        return _parse_record(headers, body)

    def put_weights(
        self,
        hostname: str,
        weights: Weights,
        etag: str,
        change_id: str,
        *,
        ignore_stop=False,
        context=None,
    ) -> Record:
        """Write weights if the record still matches etag. After an ApiError, even a 412, the
        write may be live: an earlier attempt can be applied although its response failed."""
        headers, body = self._request(
            "PUT",
            f"/v1/records/{quote(hostname)}",
            body={"weights": weights, "change_id": change_id},
            headers={"If-Match": etag},
            ignore_stop=ignore_stop,
            context=context,
        )
        return _parse_record(headers, body)

    def get_health(self, hostname: str, *, context=None) -> dict:
        _, body = self._request("GET", f"/v1/health/{quote(hostname)}", context=context)
        if not isinstance(body, dict) or not isinstance(body.get("cdns"), dict):
            raise ApiError("malformed health response")
        return body["cdns"]

    def _wait(self, seconds: float, ignore_stop: bool, maybe_applied: bool) -> None:
        if ignore_stop:
            time.sleep(seconds)
        elif self._stop.wait(seconds):
            raise Stopped(maybe_applied)

    def _request(
        self, method, path, body=None, headers=None, ignore_stop=False, context=None
    ) -> tuple[http.client.HTTPMessage, object]:
        """Return (headers, JSON body) of a 2xx response, else raise ApiError."""
        headers = {"Authorization": f"Bearer {self._token}", **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self._base_url + path, data=data, headers=headers, method=method
        )
        target = f"{method} {path.partition('?')[0]}"
        maybe_applied = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self._wait(0, ignore_stop, maybe_applied)
            while delay := self._limiter.try_acquire():
                self._wait(delay, ignore_stop, maybe_applied)
            status, response_headers, payload = self._send(request)
            self._metrics.api_requests.labels(method, str(status)).inc()

            if isinstance(status, int) and 200 <= status < 300:
                try:
                    return response_headers, json.loads(payload)
                except ValueError:
                    reason = "invalid_json"
            elif status == 429:
                reason = "rate_limited"
            elif isinstance(status, str):
                reason = status
            elif status >= 500:
                reason = f"http_{status}"
            else:
                raise ApiError(f"{target}: HTTP {status}", maybe_applied)

            if status != 429:  # a rate-limited request was never processed
                maybe_applied = True
            cause = f" ({payload})" if isinstance(status, str) else ""
            if attempt == MAX_ATTEMPTS:
                raise ApiError(
                    f"{target}: {reason}{cause} after {MAX_ATTEMPTS} attempts", maybe_applied
                )
            backoff = random.uniform(0, min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * 2**attempt))
            if status == 429:
                pause = _retry_after(response_headers)
                self._limiter.pause(pause)
                # jitter on top, so clients that were limited together do not return together
                backoff = pause + random.uniform(0, BACKOFF_BASE_SECONDS)
            self._metrics.retries.labels(reason).inc()
            log(
                "warning",
                "api_retry",
                request=target,
                reason=reason + cause,
                attempt=attempt,
                delay_seconds=round(backoff, 3),
                **(context or {}),
            )
            self._wait(backoff, ignore_stop, maybe_applied)
        raise AssertionError("unreachable")

    def _send(self, request):
        """Send once. Without a complete response, return a word as status and the cause as body."""
        # shortcut: the timeout covers each socket read, not the whole response. Use an HTTP
        # library with a total deadline if a server can drip-feed bytes.
        try:
            try:
                with self._opener.open(request, timeout=self._timeout) as response:
                    return response.status, response.headers, response.read()
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, error.headers, error.read()
        except (OSError, UnicodeError, http.client.HTTPException) as exc:
            cause = getattr(exc, "reason", exc)
            timed_out = isinstance(cause, TimeoutError)
            return ("timeout" if timed_out else "connection_error"), None, str(cause)


def _retry_after(headers) -> float:
    try:
        return max(int(headers.get("Retry-After")), 0)
    except (TypeError, ValueError):  # missing, or the HTTP date form
        return 1.0


def _parse_record(headers, body) -> Record:
    etag = headers.get("ETag")
    if not isinstance(body, dict) or not etag or not is_int(body.get("version"), 0):
        raise ApiError("malformed record response")
    weights = body.get("weights")
    if weight_problems(weights, weights or ()):
        raise ApiError("malformed weights in record response")
    return Record(weights, body["version"], etag, str(body.get("updated_by")))
