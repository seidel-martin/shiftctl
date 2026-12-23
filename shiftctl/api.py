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
from .planner import Weights, same_weights

MAX_ATTEMPTS = 6
BACKOFF_BASE_SECONDS = 0.25
BACKOFF_CAP_SECONDS = 8.0
RETRY_AFTER_CAP_SECONDS = 60.0
# The API allows about 5 requests/s across all clients. Stay below it to leave room for others.
REQUESTS_PER_SECOND = 4.0


class ApiError(Exception):
    """A request failed for good. A failed write may still have been applied."""


class Conflict(Exception):
    """Someone else changed the record. `current` is what is live now."""

    def __init__(self, current: "Record"):
        super().__init__(f"record is now version {current.version} by {current.updated_by!r}")
        self.current = current


class Stopped(Exception):
    """A signal arrived while waiting to send a request."""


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
        requests_per_second: float | None = None,
    ):
        self._base_url = config.base_url
        self._timeout = config.timeout_seconds
        self._token = token
        self._metrics = metrics
        self._stop = stop
        self._limiter = _RateLimiter(requests_per_second or REQUESTS_PER_SECOND)
        self._opener = urllib.request.build_opener(_NoRedirect)

    def list_records(self) -> dict[str, dict]:
        """Return every live record by hostname, or raise. Never returns a partial list."""
        records, cursor, seen = {}, None, set()
        while True:
            query = {"limit": 100} | ({} if cursor is None else {"cursor": cursor})
            _, _, page = self._request("GET", f"/v1/records?{urlencode(query)}")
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
        status, headers, body = self._request(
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
        """Write weights if the record still matches etag. Raises Conflict if it does not."""
        status, headers, body = self._request(
            "PUT",
            f"/v1/records/{quote(hostname)}",
            body={"weights": weights, "change_id": change_id},
            headers={"If-Match": etag},
            ignore_stop=ignore_stop,
            context=context,
        )
        if status != 412:
            return _parse_record(headers, body)
        # An earlier attempt may have been applied although its response was an error. Then
        # this 412 is caused by our own write, and change_id is unique to this run and step.
        current = self.get_record(hostname, ignore_stop=ignore_stop, context=context)
        if current.updated_by == change_id and same_weights(current.weights, weights):
            log("info", "write_confirmed_after_error", version=current.version, **(context or {}))
            return current
        raise Conflict(current)

    def get_health(self, hostname: str, *, context=None) -> dict:
        _, _, body = self._request("GET", f"/v1/health/{quote(hostname)}", context=context)
        if not isinstance(body, dict) or not isinstance(body.get("cdns"), dict):
            raise ApiError("malformed health response")
        return body["cdns"]

    def _wait(self, seconds: float, ignore_stop: bool) -> None:
        if ignore_stop:
            time.sleep(seconds)
        elif self._stop.wait(seconds):
            raise Stopped

    def _request(
        self, method, path, body=None, headers=None, ignore_stop=False, context=None
    ) -> tuple[int, http.client.HTTPMessage, object]:
        """Return (status, headers, JSON body) for a 2xx or 412, else raise ApiError."""
        headers = {"Authorization": f"Bearer {self._token}", **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self._base_url + path, data=data, headers=headers, method=method
        )
        target = f"{method} {path.partition('?')[0]}"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self._wait(0, ignore_stop)
            while delay := self._limiter.try_acquire():
                self._wait(delay, ignore_stop)
            status, response_headers, payload = self._send(request)
            self._metrics.api_requests.labels(method, str(status)).inc()

            if status == 412 or (isinstance(status, int) and 200 <= status < 300):
                try:
                    return status, response_headers, json.loads(payload)
                except ValueError:
                    reason = "invalid_json"
            elif status == 429:
                reason = "rate_limited"
            elif isinstance(status, str):
                reason = status
            elif status >= 500:
                reason = f"http_{status}"
            else:
                raise ApiError(f"{target}: HTTP {status}")

            if attempt == MAX_ATTEMPTS:
                raise ApiError(f"{target}: {reason} after {MAX_ATTEMPTS} attempts")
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
                reason=reason,
                attempt=attempt,
                delay_seconds=round(backoff, 3),
                **(context or {}),
            )
            self._wait(backoff, ignore_stop)
        raise AssertionError("unreachable")

    def _send(self, request):
        """Send once. The status is a word when no complete response arrived."""
        # shortcut: the timeout covers each socket read, not the whole response. Use an HTTP
        # library with a total deadline if a server can drip-feed bytes.
        try:
            try:
                with self._opener.open(request, timeout=self._timeout) as response:
                    return response.status, response.headers, response.read()
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, error.headers, error.read()
        except (OSError, http.client.HTTPException) as exc:
            cause = getattr(exc, "reason", exc)
            timed_out = isinstance(cause, TimeoutError)
            return ("timeout" if timed_out else "connection_error"), None, b""


def _retry_after(headers) -> float:
    try:
        return min(max(int(headers.get("Retry-After")), 0), RETRY_AFTER_CAP_SECONDS)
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
