"""One operator approved HTTP seed on a controlled loopback site."""

import re
import signal
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from types import FrameType
from urllib.parse import urlsplit
from uuid import uuid4

import duckdb
from protego import Protego

from geocrawl.publish import resolve_commit

AGENT = "GeoCrawl"
POLICY_BYTES = 512 * 1024
HOST_DELAY = 0.1


class _DeadlineExpired(BaseException):
    """Escape parsers that catch Exception to ignore malformed directives."""


def _deadline_elapsed(signum: int, frame: FrameType | None) -> None:
    raise _DeadlineExpired


@contextmanager
def _crawl_alarm(deadline: float) -> Iterator[float | None]:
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


def _fetch(
    port: int, target: str, limit: int, timeout: float
) -> tuple[int | None, str, bytes]:
    """Use a direct connection, with no ambient proxies or automatic redirects."""
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    status = None
    try:
        connection.request("GET", target, headers={"User-Agent": AGENT})
        with connection.getresponse() as response:
            status = response.status
            if 300 <= status < 400:
                return status, "redirect", b""
            if not 200 <= status < 300:
                return status, "error", b""
            length = response.length
            if length is not None and length > limit:
                return status, "too_large", b""
            body = response.read(limit + 1)
            if len(body) > limit:
                return status, "too_large", b""
            if length is not None and len(body) != length:
                return status, "incomplete", b""
            return status, "complete", body
    except (TimeoutError, _DeadlineExpired):
        return status, "timeout", b""
    except (OSError, HTTPException):
        return status, "error", b""
    finally:
        connection.close()


def _policy(
    status: int | None, outcome: str, body: bytes, seed: str
) -> tuple[str, float]:
    if status == 404:
        return "missing", HOST_DELAY
    if outcome != "complete":
        return outcome, HOST_DELAY
    if status != 200:
        return "invalid", HOST_DELAY
    try:
        rules = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "invalid", HOST_DELAY
    if not re.search(r"^[ \t]*user-agent[ \t]*:[ \t]*[^#\s]", rules, re.I | re.M):
        return "invalid", HOST_DELAY
    policy = Protego.parse(rules)
    delay = max(HOST_DELAY, policy.crawl_delay(AGENT) or 0)
    if delay >= (datetime.max.replace(tzinfo=UTC) - datetime.now(UTC)).total_seconds():
        return "invalid", HOST_DELAY
    return ("allowed" if policy.can_fetch(seed, AGENT) else "denied"), delay


def crawl_seed(
    seed: str,
    origin: str,
    runs_dir: Path,
    max_requests: int,
    max_bytes: int,
    timeout: float,
) -> str:
    port = urlsplit(seed).port
    if (
        not port
        or origin != f"http://127.0.0.1:{port}"
        or not seed.startswith(origin + "/")
    ):
        raise ValueError(
            "Expected a seed under the approved http://127.0.0.1:PORT origin"
        )
    if not seed.isascii() or not seed.isprintable() or " " in seed or "#" in seed:
        raise ValueError("Use a URL encoded seed without a fragment")
    if not 1 <= max_bytes <= 16 * 1024 * 1024 or not 0 < timeout <= 300:
        raise ValueError(
            "Expected 1 to 16777216 bytes and a timeout above 0 up to 300 seconds"
        )
    if not hasattr(signal, "setitimer") or not hasattr(signal, "pthread_sigmask"):
        raise ValueError("The controlled crawl requires a POSIX interval timer")
    if signal.SIGALRM in signal.pthread_sigmask(signal.SIG_BLOCK, set()):
        raise ValueError("The controlled crawl requires an unblocked SIGALRM")

    revision = resolve_commit(Path(__file__).parent)
    run_id = uuid4().hex
    folder = runs_dir.absolute() / run_id
    folder.mkdir(mode=0o700, parents=True)
    with duckdb.connect(folder / "crawl.duckdb") as db:
        db.execute("""
            CREATE TABLE run (
                run_id VARCHAR, revision VARCHAR, seed VARCHAR, origin VARCHAR,
                started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ, max_requests INTEGER,
                max_bytes INTEGER, policy_bytes INTEGER, timeout_seconds DOUBLE,
                host_delay_seconds DOUBLE, policy_status INTEGER,
                stop_reason VARCHAR, http_status INTEGER
            );
            CREATE TABLE attempts (
                number INTEGER PRIMARY KEY, kind VARCHAR, reserved_at TIMESTAMPTZ,
                next_eligible_at TIMESTAMPTZ, http_status INTEGER, outcome VARCHAR
            )
        """)
        deadline = time.monotonic() + timeout
        db.execute(
            "INSERT INTO run VALUES (?, ?, ?, ?, now(), NULL, ?, ?, ?, ?, ?, NULL, NULL, NULL)",
            [
                run_id,
                revision,
                seed,
                origin,
                max_requests,
                max_bytes,
                POLICY_BYTES,
                timeout,
                HOST_DELAY,
            ],
        )
        policy_status = seed_status = None
        delay = HOST_DELAY
        for number, kind, target, limit in (
            (1, "policy", "/robots.txt", POLICY_BYTES),
            (2, "seed", seed[len(origin) :], max_bytes),
        ):
            if number > max_requests:
                reason = "request_limit"
                break
            if kind == "seed":
                if delay >= deadline - time.monotonic():
                    reason = "time_limit"
                    break
                time.sleep(delay)
            if time.monotonic() >= deadline:
                reason = "time_limit"
                break
            # Each insert commits before any network activity for this attempt.
            now = datetime.now(UTC)
            db.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, NULL, 'reserved')",
                [number, kind, now, now + timedelta(seconds=delay)],
            )
            status = None
            try:
                with _crawl_alarm(deadline) as remaining:
                    if remaining is None:
                        outcome = "not_dispatched"
                    else:
                        status, outcome, body = _fetch(port, target, limit, remaining)
                        if kind == "policy":
                            outcome, delay = _policy(status, outcome, body, seed)
            except _DeadlineExpired:
                outcome = "timeout"
            if kind == "policy":
                policy_status = status
            else:
                seed_status = status
            db.execute(
                """UPDATE attempts SET http_status = ?, outcome = ?,
                   next_eligible_at = now() + ? * INTERVAL 1 SECOND WHERE number = ?""",
                [status, outcome, delay, number],
            )
            reason = (
                "time_limit" if outcome == "not_dispatched" else f"{kind}_{outcome}"
            )
            if outcome != "allowed":
                break
        db.execute(
            "UPDATE run SET finished_at = now(), stop_reason = ?, policy_status = ?, http_status = ?, host_delay_seconds = ?",
            [reason, policy_status, seed_status, delay],
        )
        return str(db.execute("SELECT to_json(run) FROM run").fetchall()[0][0])
