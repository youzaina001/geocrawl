"""Observable traffic and durable results from a controlled crawl."""

import json
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread, current_thread, main_thread
from unittest.mock import patch

import duckdb
import pytest
from protego import Protego

from geocrawl.cli import main
from tests.crawl_helpers import REPO, git


@dataclass
class Site:
    origin: str = ""
    paths: list[str] = field(default_factory=list)
    arrivals: list[float] = field(default_factory=list)
    policy: bytes = b"User-agent: *\nAllow: /\n"
    policy_status: int = 200
    page_status: int = 200
    delay: str = ""
    seed_seen: Event = field(default_factory=Event)
    release: Event = field(default_factory=Event)


@pytest.fixture
def site() -> Iterator[Site]:
    controlled = Site()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            controlled.paths.append(self.path)
            controlled.arrivals.append(time.monotonic())
            policy = self.path == "/robots.txt"
            if not policy:
                controlled.seed_seen.set()
            body = controlled.policy if policy else b"Hello"
            code = controlled.policy_status if policy else controlled.page_status
            self.send_response(
                code if self.headers.get("User-Agent") == "GeoCrawl" else 403
            )
            if 300 <= code < 400:
                self.send_header("Location", "/unexpected")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                for i in range(0, len(body), 1024):
                    if self.path == controlled.delay:
                        controlled.release.wait(timeout=10)
                    self.wfile.write(body[i : i + 1024])
            except (BrokenPipeError, ConnectionResetError):
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            controlled.origin = f"http://127.0.0.1:{server.server_port}"
            yield controlled
        finally:
            controlled.release.set()
            server.shutdown()
            thread.join()


def run_command(site: Site, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "geocrawl.cli", *crawl(site, tmp_path)],
        cwd=REPO,
        text=True,
        capture_output=True,
        timeout=15,
    )


def test_controlled_seed_survives_exit(site: Site, tmp_path: Path) -> None:
    seed = site.origin + "/seed"
    result = run_command(site, tmp_path)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert site.paths == ["/robots.txt", "/seed"]
    assert report["revision"] == git(REPO, "rev-parse", "HEAD")
    assert report["seed"] == seed
    assert report["started_at"] <= report["finished_at"]
    assert report["max_requests"] == 2
    assert report["stop_reason"] == "seed_complete"
    assert report["http_status"] == 200
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute("SELECT seed, stop_reason FROM run").fetchall() == [
            (seed, "seed_complete")
        ]
        assert db.execute(
            "SELECT kind, http_status FROM attempts ORDER BY number"
        ).fetchall() == [("policy", 200), ("seed", 200)]


def crawl(site: Site, folder: Path, *options: str) -> list[str]:
    return [
        "crawl",
        site.origin + "/seed",
        "--allow-origin",
        site.origin,
        "--runs-dir",
        str(folder),
        *options,
    ]


def test_blocked_alarm_refuses_crawl_before_traffic(site: Site, tmp_path: Path) -> None:
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
    try:
        result = run_command(site, tmp_path)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    assert result.returncode == 1
    assert "SIGALRM" in result.stderr
    assert site.paths == []
    assert not list(tmp_path.iterdir())


def test_one_request_only_buys_policy(
    site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(crawl(site, tmp_path, "--max-requests", "1")) == 0
    report = json.loads(capsys.readouterr().out)
    assert site.paths == ["/robots.txt"]
    assert report["stop_reason"] == "request_limit"
    assert report["http_status"] is None


@pytest.mark.parametrize(
    ("status", "rules", "reason"),
    [
        (200, b"User-agent: GeoCrawl\nAllow: /\nDisallow: /se*\n", "policy_denied"),
        (200, b"\xff", "policy_invalid"),
        (200, b"User-agent: # missing name\nDisallow: /", "policy_invalid"),
        (200, b"<html>unavailable</html>", "policy_invalid"),
        pytest.param(200, b"#" * (512 * 1024 + 1), "policy_too_large", id="oversized"),
        (302, b"", "policy_redirect"),
        (404, b"", "policy_missing"),
        (503, b"", "policy_error"),
    ],
)
def test_policy_stops_before_seed(
    site: Site,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: int,
    rules: bytes,
    reason: str,
) -> None:
    site.policy_status, site.policy = status, rules
    assert main(crawl(site, tmp_path)) == 0
    report = json.loads(capsys.readouterr().out)
    assert site.paths == ["/robots.txt"]
    assert report["stop_reason"] == reason
    assert report["http_status"] is None
    assert report["policy_status"] == status


def test_unapproved_origin_gets_no_traffic(site: Site, tmp_path: Path) -> None:
    args = crawl(site, tmp_path)
    args[3] = "http://127.0.0.1:1"
    assert main(args) == 1
    assert (
        main(
            [
                "crawl",
                "http://example.invalid/seed",
                "--allow-origin",
                "http://example.invalid",
            ]
        )
        == 1
    )
    assert site.paths == []
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("status", "limit", "reason"),
    [
        (200, 4, "seed_too_large"),
        (200, 5, "seed_complete"),
        (302, 32, "seed_redirect"),
        (503, 32, "seed_error"),
    ],
)
def test_seed_limit_and_status(
    site: Site,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: int,
    limit: int,
    reason: str,
) -> None:
    site.page_status = status
    assert main(crawl(site, tmp_path, "--max-bytes", str(limit))) == 0
    report = json.loads(capsys.readouterr().out)
    assert site.paths == ["/robots.txt", "/seed"]
    assert report["stop_reason"] == reason
    assert report["http_status"] == status
    assert report["max_bytes"] == limit
    assert site.arrivals[1] - site.arrivals[0] >= 0.1


@pytest.mark.parametrize(
    ("delayed", "reason"),
    [
        ("/robots.txt", "policy_timeout"),
        ("/seed", "seed_timeout"),
    ],
)
def test_deadline(
    site: Site,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    delayed: str,
    reason: str,
) -> None:
    site.delay = delayed
    assert main(crawl(site, tmp_path, "--timeout", "0.3")) == 0
    report = json.loads(capsys.readouterr().out)
    assert site.paths[-1] == delayed
    assert report["stop_reason"] == reason
    assert report["timeout_seconds"] == 0.3


@pytest.mark.parametrize("kind", ["policy", "seed"])
def test_deadline_expires_during_reservation(
    site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    monotonic = time.monotonic

    def clock() -> float:
        # Advance the command clock once a separate reader can see the reservation.
        if current_thread() is main_thread():
            for path in tmp_path.glob("*/crawl.duckdb"):
                with duckdb.connect(path) as reader:
                    if reader.execute(
                        "SELECT 1 FROM attempts WHERE kind = ?", [kind]
                    ).fetchone():
                        return monotonic() + 10
        return monotonic()

    with patch.object(time, "monotonic", clock):
        assert main(crawl(site, tmp_path)) == 0
    report = json.loads(capsys.readouterr().out)
    assert site.paths == ([] if kind == "policy" else ["/robots.txt"])
    assert report["stop_reason"] == "time_limit"
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute("SELECT stop_reason FROM run").fetchone() == ("time_limit",)
        assert db.execute(
            "SELECT outcome, http_status, next_eligible_at > reserved_at FROM attempts WHERE kind = ?",
            [kind],
        ).fetchall() == [("not_dispatched", None, True)]


def test_deadline_interrupts_policy_evaluation(
    site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def slow_parse(rules: str) -> None:
        # Protego ignores ordinary exceptions while parsing some directives.
        try:
            time.sleep(1)
        except Exception:
            pass
        pytest.fail("Policy evaluation continued past the crawl deadline")

    with patch.object(Protego, "parse", slow_parse):
        assert main(crawl(site, tmp_path, "--timeout", "0.3")) == 0
    report = json.loads(capsys.readouterr().out)
    assert site.paths == ["/robots.txt"]
    assert report["stop_reason"] == "policy_timeout"
    assert report["policy_status"] == 200
    assert report["http_status"] is None
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute("SELECT stop_reason FROM run").fetchone() == (
            "policy_timeout",
        )
        assert db.execute(
            "SELECT kind, http_status, outcome FROM attempts"
        ).fetchall() == [("policy", 200, "timeout")]


@pytest.mark.parametrize(
    ("rule", "reason"),
    [(b"Allow: /", "time_limit"), (b"Disallow: /seed", "policy_denied")],
)
def test_site_delay_persists_when_seed_is_skipped(
    site: Site,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    rule: bytes,
    reason: str,
) -> None:
    site.policy = b"User-agent: GeoCrawl\nCrawl-delay: 60\n" + rule
    assert main(crawl(site, tmp_path)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["stop_reason"] == reason
    assert report["host_delay_seconds"] == 60
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute("SELECT host_delay_seconds FROM run").fetchone() == (60,)
        assert db.execute(
            "SELECT next_eligible_at >= reserved_at + INTERVAL 60 SECOND FROM attempts"
        ).fetchall() == [(True,)]
    assert site.paths == ["/robots.txt"]


def test_interruption_preserves_attempt_and_host_reservations(
    site: Site, tmp_path: Path
) -> None:
    site.delay = "/seed"
    with subprocess.Popen(
        [sys.executable, "-m", "geocrawl.cli", *crawl(site, tmp_path)], cwd=REPO
    ) as child:
        try:
            assert site.seed_seen.wait(timeout=10)
        finally:
            child.terminate()
    assert site.paths == ["/robots.txt", "/seed"]
    with duckdb.connect(next(tmp_path.glob("*/crawl.duckdb"))) as db:
        assert db.execute(
            "SELECT kind, outcome, next_eligible_at > reserved_at FROM attempts ORDER BY number"
        ).fetchall() == [("policy", "allowed", True), ("seed", "reserved", True)]
        assert db.execute("SELECT finished_at FROM run").fetchone() == (None,)
