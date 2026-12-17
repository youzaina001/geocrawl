"""Direct loopback HTTP and the process alarm for active crawl work."""

import signal
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from types import FrameType

AGENT = "GeoCrawl"
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class DeadlineExpired(BaseException):
    """Escape parsers that catch Exception to ignore malformed directives."""


def _deadline_elapsed(signum: int, frame: FrameType | None) -> None:
    raise DeadlineExpired


@contextmanager
def crawl_alarm(deadline: float) -> Iterator[float | None]:
    """Bound slow streams and policy evaluation without interrupting database writes."""
    previous = signal.signal(signal.SIGALRM, _deadline_elapsed)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            yield None
            return
        signal.setitimer(signal.ITIMER_REAL, remaining)
        yield remaining
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@dataclass(frozen=True)
class Response:
    status: int | None
    outcome: str
    body: bytes = b""
    location: str = ""
    is_html: bool = False


def fetch(port: int, target: str, limit: int, timeout: float) -> Response:
    """Use a direct connection, with no ambient proxies or automatic redirects."""
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    status = None
    try:
        connection.request("GET", target, headers={"User-Agent": AGENT})
        with connection.getresponse() as response:
            status = response.status
            if 300 <= status < 400:
                location = response.getheader("Location") or ""
                if status in REDIRECT_STATUSES and not location.strip():
                    return Response(status, "missing_location")
                return Response(status, "redirect", location=location)
            if status != 200:
                return Response(status, "error")
            length = response.length
            if length is not None and length > limit:
                return Response(status, "too_large")
            body = response.read(limit + 1)
            if len(body) > limit:
                return Response(status, "too_large")
            if length is not None and len(body) != length:
                return Response(status, "incomplete")
            media_type = (response.getheader("Content-Type") or "").partition(";")[0]
            return Response(
                status,
                "complete",
                body,
                is_html=media_type.strip().lower() == "text/html",
            )
    except (TimeoutError, DeadlineExpired):
        return Response(status, "timeout")
    except (OSError, HTTPException):
        # An interrupted body has the same retry rules as a short read.
        return Response(status, "incomplete" if status is not None else "error")
    finally:
        connection.close()
