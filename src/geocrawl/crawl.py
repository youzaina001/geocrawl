"""Bounded HTTP collection on an approved loopback site."""

import json
import re
import signal
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import duckdb
from protego import Protego

from geocrawl.fetch import AGENT, DeadlineExpired, Response, crawl_alarm, fetch
from geocrawl.frontier import (
    Discovery,
    Frontier,
    Request,
    Traversal,
    policy_allows,
    resolve_url,
)
from geocrawl.publish import resolve_commit

POLICY_BYTES = 512 * 1024
HOST_DELAY = 0.1


def _policy(
    response: Response, seed: str, origin: str
) -> tuple[str, float, Protego | None]:
    status, outcome, body = response.status, response.outcome, response.body
    if status == 404:
        return "missing", HOST_DELAY, None
    if outcome != "complete":
        return outcome, HOST_DELAY, None
    if status != 200:
        return "invalid", HOST_DELAY, None
    try:
        rules = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "invalid", HOST_DELAY, None
    if not re.search(r"^[ \t]*user-agent[ \t]*:[ \t]*[^#\s]", rules, re.I | re.M):
        return "invalid", HOST_DELAY, None
    policy = Protego.parse(rules)
    delay = max(HOST_DELAY, policy.crawl_delay(AGENT) or 0)
    if delay >= (datetime.max.replace(tzinfo=UTC) - datetime.now(UTC)).total_seconds():
        return "invalid", HOST_DELAY, None
    return (
        ("allowed" if policy_allows(policy, seed, origin) else "denied"),
        delay,
        policy,
    )


def _create_tables(db: duckdb.DuckDBPyConnection) -> None:
    db.execute("""
        CREATE TABLE run (
            run_id VARCHAR, revision VARCHAR, seed VARCHAR, origin VARCHAR,
            started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ, max_requests INTEGER,
            max_bytes INTEGER, policy_bytes INTEGER, timeout_seconds DOUBLE,
            host_delay_seconds DOUBLE, policy_status INTEGER,
            stop_reason VARCHAR, http_status INTEGER, follow_links BOOLEAN, max_redirects INTEGER,
            max_retries INTEGER, max_discoveries INTEGER, discovery_count INTEGER,
            discovery_truncated BOOLEAN, remaining_count INTEGER
        );
        CREATE TABLE attempts (
            number INTEGER PRIMARY KEY, kind VARCHAR, reserved_at TIMESTAMPTZ,
            next_eligible_at TIMESTAMPTZ, http_status INTEGER, outcome VARCHAR, url VARCHAR,
            retry INTEGER, wait_seconds DOUBLE
        );
        CREATE TABLE discoveries (
            number INTEGER, parent VARCHAR, target VARCHAR, discovered_at TIMESTAMPTZ,
            kind VARCHAR, decision VARCHAR, redirects INTEGER
        );
        CREATE TABLE pending (
            number INTEGER, url VARCHAR, kind VARCHAR, retry INTEGER, redirects INTEGER
        )
    """)


def _reserve(
    db: duckdb.DuckDBPyConnection,
    request: Request,
    number: int,
    delay: float,
    wait: float,
) -> None:
    # Each insert commits before any network activity for this attempt.
    now = datetime.now(UTC)
    db.execute(
        "INSERT INTO attempts VALUES (?, ?, ?, ?, NULL, 'reserved', ?, ?, ?)",
        [
            number,
            request.kind,
            now,
            now + timedelta(seconds=delay),
            request.url,
            request.retry,
            wait,
        ],
    )


def _save_attempt(
    db: duckdb.DuckDBPyConnection,
    number: int,
    status: int | None,
    outcome: str,
    delay: float,
    observations: list[Discovery],
) -> None:
    db.execute("BEGIN TRANSACTION")
    if observations:
        # Bind a single batch so large pages do not pay per-field conversion costs.
        db.execute(
            """INSERT INTO discoveries
               SELECT value->>0, value->>1, value->>2, value->>3,
                      value->>4, value->>5, value->>6
               FROM unnest(?::JSON::JSON[]) AS batch(value)""",
            [json.dumps(observations, default=str)],
        )
    db.execute(
        """UPDATE attempts SET http_status = ?, outcome = ?,
           next_eligible_at = now() + ? * INTERVAL 1 SECOND WHERE number = ?""",
        [status, outcome, delay, number],
    )
    db.execute("COMMIT")


def decide_stop(
    *,
    request_limit_reached: bool,
    kind: str,
    outcome: str,
    follow_links: bool,
    discovery_truncated: bool,
    remaining_count: int,
) -> tuple[str, bool, int]:
    """Classify the terminal loop state in the order its guards take precedence."""
    if request_limit_reached:
        reason = "request_limit"
    elif outcome == "not_dispatched":
        reason = "time_limit"
    elif kind == "policy" and outcome != "allowed":
        reason = (
            "policy_redirect" if outcome == "missing_location" else f"policy_{outcome}"
        )
    elif not follow_links and kind == "seed":
        reason = f"seed_{outcome}"
    elif outcome == "timeout":
        reason = "time_limit"
    elif discovery_truncated:
        reason = "discovery_limit"
    else:
        reason = "queue_empty"
    return reason, discovery_truncated, remaining_count


def _finish_run(
    db: duckdb.DuckDBPyConnection,
    frontier: Frontier,
    stop: tuple[str, bool, int],
    policy_status: int | None,
    seed_status: int | None,
    delay: float,
) -> str:
    reason, discovery_truncated, remaining_count = stop
    db.execute("BEGIN TRANSACTION")
    if frontier.pending:
        pending = [
            (i, item.url, item.kind, item.retry, item.redirects)
            for i, item in enumerate(frontier.pending, 1)
        ]
        db.execute(
            """INSERT INTO pending SELECT value->>0, value->>1, value->>2,
               value->>3, value->>4 FROM unnest(?::JSON::JSON[]) AS batch(value)""",
            [json.dumps(pending)],
        )
    db.execute(
        """UPDATE run SET finished_at = now(), stop_reason = ?, policy_status = ?,
           http_status = ?, host_delay_seconds = ?, discovery_count = ?,
           discovery_truncated = ?, remaining_count = ?""",
        [
            reason,
            policy_status,
            seed_status,
            delay,
            frontier.count,
            discovery_truncated,
            remaining_count,
        ],
    )
    db.execute("COMMIT")
    return str(db.execute("SELECT to_json(run) FROM run").fetchall()[0][0])


def crawl_seed(
    seed: str,
    origin: str,
    runs_dir: Path,
    max_requests: int,
    max_bytes: int,
    timeout: float,
    traversal: Traversal | None = None,
) -> str:
    follow_links = traversal is not None
    limits = traversal or Traversal(0, 0, 0)
    if not 1 <= max_requests <= (10000 if follow_links else 2):
        raise ValueError("Expected 1 or 2 requests, or up to 10000 with --follow-links")
    port = urlsplit(seed).port
    if (
        not port
        or origin != f"http://127.0.0.1:{port}"
        or not seed.startswith((origin + "/", origin + "?"))
    ):
        raise ValueError(
            "Expected a seed under the approved http://127.0.0.1:PORT origin"
        )
    if "#" in seed:
        raise ValueError("Use a URL encoded seed without a fragment")
    seed = resolve_url(seed, origin)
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
        _create_tables(db)
        deadline = time.monotonic() + timeout
        db.execute(
            """INSERT INTO run (run_id, revision, seed, origin, started_at, max_requests,
               max_bytes, policy_bytes, timeout_seconds, host_delay_seconds, follow_links,
               max_redirects, max_retries, max_discoveries)
               VALUES (?, ?, ?, ?, now(), ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
                follow_links,
                limits.max_redirects,
                limits.max_retries,
                limits.max_discoveries,
            ],
        )
        policy_status = seed_status = None
        delay = HOST_DELAY
        frontier = Frontier(origin, seed, limits)
        policy = None
        number = 0
        # Frontier always seeds policy + seed, so the loop body runs at least
        # once; this init keeps decide_stop total (queue_empty on a zero-
        # iteration loop) if that ever changes, matching the original
        # pre-loop reason = "queue_empty".
        kind = outcome = ""
        while frontier.pending:
            request = frontier.pending[0]
            kind = request.kind
            outcome = "not_dispatched"
            target = request.url[len(origin) :]
            limit = POLICY_BYTES if kind == "policy" else max_bytes
            number += 1
            if number > max_requests:
                break
            wait = 0.0
            if kind != "policy":
                before = time.monotonic()
                if delay >= deadline - before:
                    break
                time.sleep(delay)
                wait = time.monotonic() - before
            if time.monotonic() >= deadline:
                break
            _reserve(db, request, number, delay, wait)
            status = None
            try:
                with crawl_alarm(deadline) as remaining:
                    if remaining is not None:
                        frontier.pending.popleft()
                        response = fetch(port, target, limit, remaining)
                        status, outcome = response.status, response.outcome
                        if kind == "policy":
                            outcome, delay, policy = _policy(response, seed, origin)
                        elif follow_links and policy is not None:
                            frontier.follow(request, response, policy)
            except DeadlineExpired:
                if (
                    kind != "policy"
                    and follow_links
                    and outcome in ("complete", "redirect")
                ):
                    frontier.truncated = True
                outcome = "timeout"
            if kind == "policy":
                policy_status = status
            elif kind == "seed":
                seed_status = status
            _save_attempt(
                db, number, status, outcome, delay, frontier.take_discoveries()
            )
            if outcome == "not_dispatched":
                break
            if kind == "policy" and outcome != "allowed":
                frontier.pending.clear()
                break
            if not follow_links and kind == "seed":
                break
            if outcome == "timeout" or frontier.truncated:
                break
        stop = decide_stop(
            request_limit_reached=number > max_requests,
            kind=kind,
            outcome=outcome,
            follow_links=follow_links,
            discovery_truncated=frontier.truncated,
            remaining_count=len(frontier.pending),
        )
        return _finish_run(db, frontier, stop, policy_status, seed_status, delay)
