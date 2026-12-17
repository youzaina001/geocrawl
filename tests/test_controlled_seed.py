"""Observable traffic and durable results from a controlled crawl."""

import json
import signal
import socket
import struct
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from collections.abc import Iterator
from functools import partial
from http.client import HTTPConnection
from http.server import (
    BaseHTTPRequestHandler,
    SimpleHTTPRequestHandler,
    ThreadingHTTPServer,
)
from pathlib import Path
from threading import Event, Thread, current_thread, main_thread
from unittest.mock import patch

import duckdb
import pytest
from protego import Protego

from geocrawl.cli import main
from geocrawl.fetch import DeadlineExpired
from tests.crawl_helpers import REPO, git


@dataclass
class Site:
    origin: str = ""
    paths: list[str] = field(default_factory=list)
    arrivals: list[float] = field(default_factory=list)
    policy: bytes = b"User-agent: *\nAllow: /\n"
    policy_status: int = 200
    page_status: int = 200
    pages: dict[str, bytes] = field(default_factory=dict)
    statuses: dict[str, int] = field(default_factory=dict)
    content_types: dict[str, str] = field(default_factory=dict)
    redirects: dict[str, str | None] = field(default_factory=dict)
    failures: dict[str, int] = field(default_factory=dict)
    interrupt_seed: str = ""
    delay: str = ""
    seed_seen: Event = field(default_factory=Event)
    release: Event = field(default_factory=Event)


@pytest.fixture
def site() -> Iterator[Site]:
    with controlled_site() as server:
        yield server


@contextmanager
def controlled_site() -> Iterator[Site]:
    controlled = Site()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            controlled.paths.append(self.path)
            controlled.arrivals.append(time.monotonic())
            policy = self.path == "/robots.txt"
            if not policy:
                controlled.seed_seen.set()
            body = (
                controlled.policy
                if policy
                else controlled.pages.get(self.path, b"Hello")
            )
            code = (
                controlled.policy_status
                if policy
                else controlled.statuses.get(self.path, controlled.page_status)
            )
            if self.path in controlled.redirects and not 300 <= code < 400:
                code = 302
            if controlled.failures.get(self.path, 0) > 0:
                controlled.failures[self.path] -= 1
                code = 503
            self.send_response(
                code if self.headers.get("User-Agent") == "GeoCrawl" else 403
            )
            if self.path == "/seed" and controlled.interrupt_seed:
                failure, controlled.interrupt_seed = controlled.interrupt_seed, ""
                if failure == "chunked":
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(b"5\r\nab")
                else:
                    self.send_header("Content-Length", "5")
                    self.end_headers()
                    self.wfile.write(b"ab")
                    # Reset the connection while the client is reading the body.
                    self.connection.setsockopt(
                        socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                    )
                    self.connection.close()
                return
            if 300 <= code < 400:
                location = controlled.redirects.get(self.path, "/unexpected")
                if location is not None:
                    self.send_header("Location", location)
            if code == 206 and body:
                self.send_header("Content-Range", f"bytes 0-{len(body) - 1}/200")
            self.send_header("Content-Length", str(len(body)))
            self.send_header(
                "Content-Type",
                "text/plain"
                if policy
                else controlled.content_types.get(self.path, "text/html"),
            )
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


def _run_crawl_url(
    url: str, origin: str, runs_dir: Path, *options: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "geocrawl.cli",
            "crawl",
            url,
            "--allow-origin",
            origin,
            *options,
            "--runs-dir",
            str(runs_dir),
        ],
        cwd=REPO,
        text=True,
        capture_output=True,
        timeout=15,
    )


def run_command(
    site: Site, tmp_path: Path, *options: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "geocrawl.cli", *crawl(site, tmp_path, *options)],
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


def test_follow_links_retains_all_parents_and_stops_at_cycles(
    site: Site, tmp_path: Path
) -> None:
    site.pages = {
        "/seed": b'<a href="left">L</a><a href="right">R</a><a href="left#intro">L</a>',
        "/left": b'<a class="sr-only" href="shared#first">S</a>',
        "/right": b'<a href="./shared#second">S</a>',
        "/shared": b'<a href="seed#top">back</a>',
    }
    result = run_command(site, tmp_path, "--follow-links", "--max-requests", "10")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert site.paths == ["/robots.txt", "/seed", "/left", "/right", "/shared"]
    assert report["stop_reason"] == "queue_empty"
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT parent, target, decision, discovered_at IS NOT NULL FROM discoveries ORDER BY number"
        ).fetchall() == [
            (site.origin + parent, site.origin + target, decision, True)
            for parent, target, decision in [
                ("/seed", "/left", "queued"),
                ("/seed", "/right", "queued"),
                ("/seed", "/left", "duplicate"),
                ("/left", "/shared", "queued"),
                ("/right", "/shared", "duplicate"),
                ("/shared", "/seed", "duplicate"),
            ]
        ]
        assert db.execute("SELECT url FROM attempts ORDER BY number").fetchall() == [
            (site.origin + path,) for path in site.paths
        ]


def test_links_use_hidden_base_and_ignore_inert_content(
    site: Site, tmp_path: Path
) -> None:
    site.pages["/seed"] = (
        b'<base hidden href="/sub/">'
        b'<a href="next">N</a>'
        b'<div aria-hidden="true"><a href="aria">A</a></div>'
        b'<div id="donato"><a href="donato">D</a></div>'
        b'<div hidden><a href="hidden">H</a></div>'
        b'<template><a href="template">T</a></template>'
        b'<script>"<a href=script>"</script>'
    )
    result = run_command(site, tmp_path, "--follow-links", "--max-requests", "10")
    assert result.returncode == 0, result.stderr
    assert site.paths == [
        "/robots.txt",
        "/seed",
        "/sub/next",
        "/sub/aria",
        "/sub/donato",
        "/sub/hidden",
    ]


def test_valueless_href_keeps_the_first_base_and_both_parents(
    site: Site, tmp_path: Path
) -> None:
    site.pages = {
        "/seed": b'<a href="left">L</a><a href="right">R</a>',
        "/left": b'<base href="/shared"><a>no link</a><a href>shared</a>',
        "/right": b'<base href><base href="/wrong/"><a href="shared">same</a>',
    }
    result = run_command(site, tmp_path, "--follow-links", "--max-requests", "8")
    assert result.returncode == 0, result.stderr
    assert site.paths == ["/robots.txt", "/seed", "/left", "/right", "/shared"]
    with duckdb.connect(
        tmp_path / json.loads(result.stdout)["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT parent, decision FROM discoveries WHERE target = ? ORDER BY number",
            [site.origin + "/shared"],
        ).fetchall() == [
            (site.origin + "/left", "queued"),
            (site.origin + "/right", "duplicate"),
        ]


def test_links_and_redirects_enforce_origin_policy_and_hop_limit(
    site: Site, tmp_path: Path
) -> None:
    site.policy = b"User-agent: *\nDisallow: /private\n"
    with controlled_site() as other:
        site.pages["/seed"] = (
            f'<a href="{other.origin}/direct">external</a><a href="/private">no</a>'
            '<a href="/out">out</a><a href="/deny">deny</a><a href="/go">go</a>'
        ).encode()
        site.redirects = {
            "/out": other.origin + "/redirect",
            "/deny": "/private/hidden",
            "/go": "next",
            "/next": "/too-far",
        }
        result = run_command(
            site,
            tmp_path,
            "--follow-links",
            "--max-requests",
            "12",
            "--max-redirects",
            "1",
        )
        assert result.returncode == 0, result.stderr
        assert other.paths == []
    assert site.paths == ["/robots.txt", "/seed", "/out", "/deny", "/go", "/next"]
    report = json.loads(result.stdout)
    assert report["max_redirects"] == 1
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT kind, decision FROM discoveries ORDER BY number"
        ).fetchall() == [
            ("link", "outside_origin"),
            ("link", "policy_denied"),
            ("link", "queued"),
            ("link", "queued"),
            ("link", "queued"),
            ("redirect", "outside_origin"),
            ("redirect", "policy_denied"),
            ("redirect", "queued"),
            ("redirect", "redirect_limit"),
        ]
        assert (
            db.execute(
                "SELECT outcome, http_status FROM attempts ORDER BY number"
            ).fetchall()
            == [("allowed", 200), ("complete", 200)] + [("redirect", 302)] * 4
        )


def test_absolute_targets_use_the_same_path_for_policy_and_fetch(
    site: Site, tmp_path: Path
) -> None:
    site.policy = b"User-agent: *\nDisallow: /private\n"
    site.pages["/seed"] = (
        f'<a href="{site.origin}/a/../private">denied</a>'
        '<a href="/a/..//private">same denied page</a>'
        '<a href="/jump">redirect</a><a href="/shared">shared</a>'
        f'<a href="{site.origin}/./shared#top">same</a>'
        f'<a href="{site.origin}//shared">same server path</a>'
        f'<a href="{site.origin}/a/../b//%2F?q=/../">encoded</a>'
    ).encode()
    site.redirects["/jump"] = site.origin + "/a/../..//private"
    result = run_command(site, tmp_path, "--follow-links", "--max-requests", "10")
    assert result.returncode == 0, result.stderr
    assert site.paths == ["/robots.txt", "/seed", "/jump", "/shared", "/b//%2F?q=/../"]
    with duckdb.connect(
        tmp_path / json.loads(result.stdout)["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT kind, target, decision FROM discoveries ORDER BY number"
        ).fetchall() == [
            ("link", site.origin + "/private", "policy_denied"),
            ("link", site.origin + "/private", "policy_denied"),
            ("link", site.origin + "/jump", "queued"),
            ("link", site.origin + "/shared", "queued"),
            ("link", site.origin + "/shared", "duplicate"),
            ("link", site.origin + "/shared", "duplicate"),
            ("link", site.origin + "/b//%2F?q=/../", "queued"),
            ("redirect", site.origin + "/private", "policy_denied"),
        ]


@pytest.mark.parametrize("path", ["/a/../private", "/a/..//private", "//private"])
def test_seed_policy_checks_the_resolved_path(
    site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str], path: str
) -> None:
    site.policy = b"User-agent: *\nDisallow: /private\n"
    args = crawl(site, tmp_path)
    args[1] = site.origin + path
    assert main(args) == 0
    assert site.paths == ["/robots.txt"]
    assert json.loads(capsys.readouterr().out)["stop_reason"] == "policy_denied"


def test_links_and_redirects_preserve_empty_segments_and_queries(
    site: Site, tmp_path: Path
) -> None:
    site.policy = b"User-agent: *\nDisallow: /next?$\n"
    site.pages["/seed"] = (
        b'<base href="/index?old">'
        b'<a href="a//b">first</a><a href="/a//b">same</a>'
        b'<a href="bad path/../wrong">invalid</a>'
        b'<a href="/next?">denied</a><a href="/jump?q=1">jump</a>'
    )
    site.redirects["/jump?q=1"] = "?"
    result = run_command(site, tmp_path, "--follow-links", "--max-requests", "8")
    assert result.returncode == 0, result.stderr
    assert site.paths == ["/robots.txt", "/seed", "/a//b", "/jump?q=1", "/jump?"]
    with duckdb.connect(
        tmp_path / json.loads(result.stdout)["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT target, decision FROM discoveries ORDER BY number"
        ).fetchall() == [
            (site.origin + "/a//b", "queued"),
            (site.origin + "/a//b", "duplicate"),
            (site.origin + "/bad path/../wrong", "invalid_url"),
            (site.origin + "/next?", "policy_denied"),
            (site.origin + "/jump?q=1", "queued"),
            (site.origin + "/jump?", "queued"),
        ]


def test_absolute_link_ignores_malformed_base(site: Site, tmp_path: Path) -> None:
    site.pages["/seed"] = (
        f'<base href="http://[bad"><a href="{site.origin}/good">go</a>'
    ).encode()
    result = run_command(site, tmp_path, "--follow-links", "--max-requests", "3")
    assert result.returncode == 0, result.stderr
    assert site.paths == ["/robots.txt", "/seed", "/good"]


def test_root_query_seed_uses_the_approved_path(
    site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = crawl(site, tmp_path)
    args[1] = site.origin + "?q=1"
    assert main(args) == 0
    assert site.paths == ["/robots.txt", "/?q=1"]
    assert json.loads(capsys.readouterr().out)["seed"] == site.origin + "/?q=1"


@pytest.mark.parametrize("redirect", [False, True], ids=["link", "redirect"])
def test_root_query_on_approved_origin(
    site: Site, tmp_path: Path, redirect: bool
) -> None:
    target = site.origin + "?q=1"
    if redirect:
        site.redirects["/seed"] = target
    else:
        site.pages["/seed"] = f'<a href="{target}">query</a>'.encode()
    result = run_command(site, tmp_path, "--follow-links", "--max-requests", "4")
    assert result.returncode == 0, result.stderr
    assert site.paths == ["/robots.txt", "/seed", "/?q=1"]
    with duckdb.connect(
        tmp_path / json.loads(result.stdout)["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute("SELECT target, decision FROM discoveries").fetchall() == [
            (site.origin + "/?q=1", "queued")
        ]


@pytest.mark.parametrize("failure", ["chunked", "reset"])
def test_interrupted_body_retries_with_status_and_delay(
    site: Site, tmp_path: Path, failure: str
) -> None:
    site.interrupt_seed = failure
    result = run_command(
        site, tmp_path, "--follow-links", "--max-requests", "3", "--max-retries", "1"
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert site.paths == ["/robots.txt", "/seed", "/seed"]
    assert site.arrivals[2] - site.arrivals[1] >= 0.1
    assert report["stop_reason"] == "queue_empty"
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT retry, http_status, outcome FROM attempts WHERE kind='seed' ORDER BY number"
        ).fetchall() == [(0, 200, "incomplete"), (1, 200, "complete")]


@pytest.mark.parametrize(
    ("cap", "failures", "expected"),
    [(3, 1, [503]), (8, 2, [503, 503]), (8, 1, [503, 200])],
)
def test_retries_spend_requests_and_wait(
    site: Site, tmp_path: Path, cap: int, failures: int, expected: list[int]
) -> None:
    site.pages["/seed"] = b'<a href="/delay">busy</a>'
    site.failures["/delay"] = failures
    result = run_command(
        site,
        tmp_path,
        "--follow-links",
        "--max-requests",
        str(cap),
        "--max-retries",
        "1",
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert site.paths == ["/robots.txt", "/seed"] + ["/delay"] * len(expected)
    assert all(b - a >= 0.1 for a, b in zip(site.arrivals, site.arrivals[1:]))
    assert report["stop_reason"] == ("request_limit" if cap == 3 else "queue_empty")
    assert report["max_retries"] == 1
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT retry, http_status, wait_seconds >= 0.1 FROM attempts WHERE url = ? ORDER BY number",
            [site.origin + "/delay"],
        ).fetchall() == [(i, status, True) for i, status in enumerate(expected)]


@pytest.mark.parametrize(
    ("options", "reason", "count", "pending", "paths"),
    [
        (["--max-discoveries", "1"], "discovery_limit", 1, ["/a"], []),
        (["--max-discoveries", "2"], "queue_empty", 2, [], ["/a", "/b"]),
        (["--max-requests", "3"], "request_limit", 2, ["/b"], ["/a"]),
        (["--timeout", "0.5"], "time_limit", 2, ["/b"], ["/a"]),
    ],
)
def test_stop_explains_cutoff_and_pending_work(
    site: Site,
    tmp_path: Path,
    options: list[str],
    reason: str,
    count: int,
    pending: list[str],
    paths: list[str],
) -> None:
    site.pages["/seed"] = b'<a href="/a">A</a><a href="/b">B</a>'
    if reason == "time_limit":
        site.delay = "/a"
    result = run_command(
        site, tmp_path, "--follow-links", "--max-requests", "8", *options
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert site.paths == ["/robots.txt", "/seed", *paths]
    assert report["stop_reason"] == reason
    assert report["discovery_count"] == count
    assert report["discovery_truncated"] == (reason == "discovery_limit")
    assert report["remaining_count"] == len(pending)
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute("SELECT count(*) FROM discoveries").fetchone() == (count,)
        assert db.execute("SELECT url FROM pending ORDER BY number").fetchall() == [
            (site.origin + path,) for path in pending
        ]
        assert db.execute(
            "SELECT stop_reason, discovery_truncated, remaining_count, discovery_count, "
            "policy_status, http_status, follow_links FROM run"
        ).fetchone() == (
            reason,
            reason == "discovery_limit",
            len(pending),
            count,
            200,
            200,
            True,
        )
        assert db.execute(
            "SELECT number, kind, url, retry, http_status, outcome FROM attempts ORDER BY number"
        ).fetchall() == [
            (1, "policy", site.origin + "/robots.txt", 0, 200, "allowed"),
            (2, "seed", site.origin + "/seed", 0, 200, "complete"),
        ] + [
            (
                i,
                "page",
                site.origin + path,
                0,
                200,
                "timeout" if reason == "time_limit" else "complete",
            )
            for i, path in enumerate(paths, 3)
        ]
        assert db.execute(
            "SELECT number, parent, target, kind, decision, redirects, discovered_at IS NOT NULL "
            "FROM discoveries ORDER BY number"
        ).fetchall() == [
            (i, site.origin + "/seed", site.origin + path, "link", "queued", 0, True)
            for i, path in enumerate(["/a", "/b"][:count], 1)
        ]
        assert db.execute(
            "SELECT number, url, kind, retry, redirects FROM pending ORDER BY number"
        ).fetchall() == [
            (i, site.origin + path, "page", 0, 0) for i, path in enumerate(pending, 1)
        ]


def test_external_html_base_cannot_turn_relative_links_into_local_requests(
    site: Site, tmp_path: Path
) -> None:
    with controlled_site() as other:
        site.pages["/seed"] = (
            f'<base href="{other.origin}/docs/"><a href="relative">outside</a>'
            '<a href="café">outside</a>'
            f'<a href="{site.origin}/bad path#part">invalid</a>'
            f'<a href="http://[bad">invalid</a><a href="{site.origin}/ok">local</a>'
        ).encode()
        result = run_command(site, tmp_path, "--follow-links", "--max-requests", "8")
        assert result.returncode == 0, result.stderr
        assert other.paths == []
        assert site.paths == ["/robots.txt", "/seed", "/ok"]
        report = json.loads(result.stdout)
        with duckdb.connect(
            tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
        ) as db:
            assert db.execute(
                "SELECT target, decision FROM discoveries ORDER BY number"
            ).fetchall() == [
                (other.origin + "/docs/relative", "outside_origin"),
                (other.origin + "/docs/café", "outside_origin"),
                (site.origin + "/bad path", "invalid_url"),
                ("http://[bad", "invalid_url"),
                (site.origin + "/ok", "queued"),
            ]


def test_only_complete_html_produces_links(site: Site, tmp_path: Path) -> None:
    site.pages = {
        "/seed": b'<a href="/big">a</a><a href="/plain">b</a>',
        "/big": b'<a href="/oversize">skip</a>' + b"x" * 64,
        "/plain": b'<a href="/not-html">skip</a>',
    }
    site.content_types["/plain"] = "text/plain"
    result = run_command(
        site, tmp_path, "--follow-links", "--max-requests", "8", "--max-bytes", "64"
    )
    assert result.returncode == 0, result.stderr
    assert site.paths == ["/robots.txt", "/seed", "/big", "/plain"]
    report = json.loads(result.stdout)
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT outcome FROM attempts ORDER BY number"
        ).fetchall() == [("allowed",), ("complete",), ("too_large",), ("complete",)]


def test_traversal_requires_explicit_opt_in_and_finite_limits(
    site: Site, tmp_path: Path
) -> None:
    for options in [
        ["--max-requests", "3"],
        ["--max-redirects", "1"],
        ["--max-retries", "1"],
        ["--max-discoveries", "10"],
        ["--follow-links", "--max-discoveries", "-1"],
        ["--follow-links", "--max-requests", "10001"],
        ["--follow-links", "--max-redirects", "-1"],
        ["--follow-links", "--max-retries", "-1"],
    ]:
        assert main(crawl(site, tmp_path, *options)) == 1, options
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
    assert report["discovery_truncated"] is False
    assert report["discovery_count"] == report["remaining_count"] == 0
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT stop_reason, discovery_truncated, remaining_count, discovery_count, "
            "policy_status, http_status FROM run"
        ).fetchone() == (reason, False, 0, 0, status, None)
        assert db.execute(
            "SELECT number, kind, url, retry, http_status, outcome FROM attempts"
        ).fetchall() == [
            (
                1,
                "policy",
                site.origin + "/robots.txt",
                0,
                status,
                reason.removeprefix("policy_"),
            )
        ]
        assert db.execute("SELECT count(*) FROM discoveries").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM pending").fetchone() == (0,)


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
    assert report["discovery_truncated"] is False
    assert report["discovery_count"] == report["remaining_count"] == 0
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT stop_reason, discovery_truncated, remaining_count, discovery_count, "
            "policy_status, http_status, follow_links FROM run"
        ).fetchone() == (reason, False, 0, 0, 200, status, False)
        assert db.execute(
            "SELECT kind, http_status, outcome FROM attempts ORDER BY number"
        ).fetchall() == [
            ("policy", 200, "allowed"),
            ("seed", status, reason.removeprefix("seed_")),
        ]
        assert db.execute("SELECT count(*) FROM discoveries").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM pending").fetchone() == (0,)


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
    assert report["discovery_truncated"] is False
    assert report["discovery_count"] == report["remaining_count"] == 0
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT stop_reason, discovery_truncated, remaining_count, discovery_count, "
            "policy_status, http_status FROM run"
        ).fetchone() == (reason, False, 0, 0, 200, 200 if delayed == "/seed" else None)
        assert db.execute(
            "SELECT kind, http_status, outcome FROM attempts ORDER BY number"
        ).fetchall() == (
            [("policy", 200, "timeout")]
            if delayed == "/robots.txt"
            else [("policy", 200, "allowed"), ("seed", 200, "timeout")]
        )
        assert db.execute("SELECT count(*) FROM discoveries").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM pending").fetchone() == (0,)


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
    assert report["discovery_truncated"] is False
    assert report["discovery_count"] == 0
    assert report["remaining_count"] == (2 if kind == "policy" else 1)
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT stop_reason, discovery_truncated, remaining_count, discovery_count, "
            "policy_status, http_status FROM run"
        ).fetchone() == (
            "time_limit",
            False,
            2 if kind == "policy" else 1,
            0,
            None if kind == "policy" else 200,
            None,
        )
        assert db.execute(
            "SELECT outcome, http_status, next_eligible_at > reserved_at FROM attempts WHERE kind = ?",
            [kind],
        ).fetchall() == [("not_dispatched", None, True)]
        assert db.execute(
            "SELECT kind, url, retry, http_status, outcome FROM attempts ORDER BY number"
        ).fetchall() == (
            []
            if kind == "policy"
            else [("policy", site.origin + "/robots.txt", 0, 200, "allowed")]
        ) + [
            (
                kind,
                site.origin + ("/robots.txt" if kind == "policy" else "/seed"),
                0,
                None,
                "not_dispatched",
            )
        ]
        assert db.execute("SELECT count(*) FROM discoveries").fetchone() == (0,)
        assert db.execute(
            "SELECT number, url, kind, retry, redirects FROM pending ORDER BY number"
        ).fetchall() == (
            [
                (1, site.origin + "/robots.txt", "policy", 0, 0),
                (2, site.origin + "/seed", "seed", 0, 0),
            ]
            if kind == "policy"
            else [(1, site.origin + "/seed", "seed", 0, 0)]
        )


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
    assert report["discovery_truncated"] is False
    assert report["discovery_count"] == 0
    assert report["remaining_count"] == (1 if reason == "time_limit" else 0)
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute("SELECT host_delay_seconds FROM run").fetchone() == (60,)
        assert db.execute(
            "SELECT next_eligible_at >= reserved_at + INTERVAL 60 SECOND FROM attempts"
        ).fetchall() == [(True,)]
        assert db.execute(
            "SELECT stop_reason, discovery_truncated, remaining_count, discovery_count, "
            "policy_status, http_status FROM run"
        ).fetchone() == (
            reason,
            False,
            1 if reason == "time_limit" else 0,
            0,
            200,
            None,
        )
        assert db.execute(
            "SELECT kind, http_status, outcome FROM attempts"
        ).fetchall() == [
            ("policy", 200, "allowed" if reason == "time_limit" else "denied")
        ]
        assert db.execute("SELECT count(*) FROM discoveries").fetchone() == (0,)
        assert db.execute(
            "SELECT number, url, kind, retry, redirects FROM pending"
        ).fetchall() == (
            [(1, site.origin + "/seed", "seed", 0, 0)] if reason == "time_limit" else []
        )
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


def test_partial_206_html_does_not_produce_links_or_retry(
    site: Site, tmp_path: Path
) -> None:
    seed_dir = tmp_path / "seed-206"
    site.pages = {"/seed": b'<a href="/next">partial</a>'}
    site.statuses = {"/seed": 206}
    result = run_command(
        site, seed_dir, "--follow-links", "--max-requests", "4", "--max-retries", "1"
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert site.paths == ["/robots.txt", "/seed"]
    assert report["stop_reason"] == "queue_empty"
    assert report["discovery_count"] == 0
    with duckdb.connect(
        seed_dir / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT retry, http_status, outcome FROM attempts WHERE kind='seed' ORDER BY number"
        ).fetchall() == [(0, 206, "error")]
        assert db.execute("SELECT count(*) FROM discoveries").fetchone() == (0,)

    page_dir = tmp_path / "page-206"
    site.paths.clear()
    site.pages = {
        "/seed": b'<a href="/partial">partial</a>',
        "/partial": b'<a href="/after">skip</a>',
    }
    site.statuses = {"/partial": 206}
    result = run_command(
        site, page_dir, "--follow-links", "--max-requests", "6", "--max-retries", "1"
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert site.paths == ["/robots.txt", "/seed", "/partial"]
    with duckdb.connect(
        page_dir / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT retry, http_status, outcome FROM attempts WHERE url = ? ORDER BY number",
            [site.origin + "/partial"],
        ).fetchall() == [(0, 206, "error")]

    policy_dir = tmp_path / "policy-206"
    site.paths.clear()
    site.statuses.clear()
    site.policy_status = 206
    result = run_command(site, policy_dir)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert site.paths == ["/robots.txt"]
    assert report["stop_reason"] == "policy_error"
    assert report["policy_status"] == 206


@pytest.mark.parametrize(
    ("html", "expected_paths"),
    [
        pytest.param(
            (
                b'<svg><base href="/wrong/"/></svg>'
                b'<math><base href="/math-wrong/"/></math>'
                b'<svg><a href="/svg-only">S</a></svg>'
                b'<math><a href="/math-only">M</a></math>'
                b'<a href="next">N</a>'
            ),
            ["/robots.txt", "/seed", "/next"],
            id="ignore-foreign-base-and-links",
        ),
        pytest.param(
            b'<svg><base href="/wrong/"/></svg><base href="/right/"/><a href="next">N</a>',
            ["/robots.txt", "/seed", "/right/next"],
            id="first-html-base-after-svg",
        ),
        pytest.param(
            (
                b'<svg><foreignObject><base href="/fo/"/><a href="inside">I</a>'
                b'</foreignObject></svg><a href="after">A</a>'
            ),
            ["/robots.txt", "/seed", "/fo/inside", "/fo/after"],
            id="svg-foreignobject-html-integration",
        ),
        pytest.param(
            b'<svg><foreignObject><svg><base href="/nested/"/></svg></foreignObject></svg><a href="next">N</a>',
            ["/robots.txt", "/seed", "/next"],
            id="nested-svg-inside-foreignobject",
        ),
        pytest.param(
            (
                b'<math><annotation-xml><base href="/noenc/"/></annotation-xml>'
                b'<annotation-xml encoding="text/html"><base href="/ann/"/></annotation-xml>'
                b'</math><a href="next">N</a>'
            ),
            ["/robots.txt", "/seed", "/ann/next"],
            id="math-annotation-xml-encoding",
        ),
        pytest.param(
            (
                b'<math><mtext><mglyph><base href="/mglyph/"/></mglyph>'
                b'<base href="/mtext/"/></mtext></math><a href="next">N</a>'
            ),
            ["/robots.txt", "/seed", "/mtext/next"],
            id="math-mtext-integration-vs-mglyph",
        ),
    ],
)
def test_foreign_svg_and_math_elements_respect_html_namespace(
    site: Site, tmp_path: Path, html: bytes, expected_paths: list[str]
) -> None:
    site.pages = {"/seed": html}
    result = run_command(site, tmp_path, "--follow-links", "--max-requests", "10")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert site.paths == expected_paths
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT target, decision FROM discoveries ORDER BY number"
        ).fetchall() == [(site.origin + path, "queued") for path in expected_paths[2:]]


def test_encoded_dot_segments_respect_policy_on_file_server(tmp_path: Path) -> None:
    docroot = tmp_path / "site"
    (docroot / "sub").mkdir(parents=True)
    (docroot / "robots.txt").write_text(
        "User-agent: *\nDisallow: /private.html\n", encoding="utf-8"
    )
    (docroot / "index.html").write_text(
        '<a href="/a/%2e%2e/private.html">enc1</a>'
        '<a href="/a/.%2e/private.html">enc2</a>'
        '<a href="/a/%2e./private.html">enc3</a>'
        '<a href="/a/%2E%2E/private.html">enc4</a>'
        '<a href="/%2e/private.html">enc5</a>'
        '<a href="/sub/page.html">sub</a>'
        '<a href="/next.html">next</a>',
        encoding="utf-8",
    )
    (docroot / "sub" / "page.html").write_text(
        '<a href="%2e%2e/private.html">rel</a>', encoding="utf-8"
    )
    (docroot / "next.html").write_text("<p>ok</p>", encoding="utf-8")
    (docroot / "private.html").write_text("<p>secret</p>", encoding="utf-8")

    served: list[tuple[str, int]] = []

    class RecordingHandler(SimpleHTTPRequestHandler):
        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            served.append((self.path, int(code)))

        def log_message(self, format: str, *args: object) -> None:
            return

    handler = partial(RecordingHandler, directory=str(docroot))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            link_runs = tmp_path / "link-runs"
            result = _run_crawl_url(
                origin + "/index.html",
                origin,
                link_runs,
                "--follow-links",
                "--max-requests",
                "10",
            )
            assert result.returncode == 0, result.stderr
            report = json.loads(result.stdout)
            assert served == [
                ("/robots.txt", 200),
                ("/index.html", 200),
                ("/sub/page.html", 200),
                ("/next.html", 200),
            ]
            with duckdb.connect(
                link_runs / report["run_id"] / "crawl.duckdb", read_only=True
            ) as db:
                assert db.execute(
                    "SELECT target, decision FROM discoveries ORDER BY number"
                ).fetchall() == [
                    (origin + "/private.html", "policy_denied"),
                    (origin + "/private.html", "policy_denied"),
                    (origin + "/private.html", "policy_denied"),
                    (origin + "/private.html", "policy_denied"),
                    (origin + "/private.html", "policy_denied"),
                    (origin + "/sub/page.html", "queued"),
                    (origin + "/next.html", "queued"),
                    (origin + "/private.html", "policy_denied"),
                ]

            served.clear()
            seed_runs = tmp_path / "seed-runs"
            seed_result = _run_crawl_url(
                origin + "/a/%2e%2e/private.html",
                origin,
                seed_runs,
                "--follow-links",
                "--max-requests",
                "4",
            )
            assert seed_result.returncode == 0, seed_result.stderr
            assert json.loads(seed_result.stdout)["stop_reason"] == "policy_denied"
            assert served == [("/robots.txt", 200)]
        finally:
            server.shutdown()
            thread.join()


def test_encoded_dot_segments_preserve_trailing_slash_redirects_and_other_escapes(
    site: Site, tmp_path: Path
) -> None:
    site.policy = b"User-agent: *\nDisallow: /private\n"
    site.pages["/seed"] = (
        b'<a href="/jump">jump</a>'
        b'<a href="/a/b/%2e%2e">up2</a>'
        b'<a href="/a/%2e">dot1</a>'
        b'<a href="/a/%2e%2e?q=1">rootq</a>'
        b'<a href="/a/b/..%2e">literal</a>'
        b'<a href="/b//%2F?q=/../">slash</a>'
        b'<a href="/a//b">empty</a>'
    )
    site.redirects["/jump"] = "/a/%2e%2e/private"
    result = run_command(site, tmp_path, "--follow-links", "--max-requests", "12")
    assert result.returncode == 0, result.stderr
    assert site.paths == [
        "/robots.txt",
        "/seed",
        "/jump",
        "/a/",
        "/?q=1",
        "/a/b/..%2e",
        "/b//%2F?q=/../",
        "/a//b",
    ]
    report = json.loads(result.stdout)
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT kind, target, decision FROM discoveries ORDER BY number"
        ).fetchall() == [
            ("link", site.origin + "/jump", "queued"),
            ("link", site.origin + "/a/", "queued"),
            ("link", site.origin + "/a/", "duplicate"),
            ("link", site.origin + "/?q=1", "queued"),
            ("link", site.origin + "/a/b/..%2e", "queued"),
            ("link", site.origin + "/b//%2F?q=/../", "queued"),
            ("link", site.origin + "/a//b", "queued"),
            ("redirect", site.origin + "/private", "policy_denied"),
        ]


@pytest.mark.parametrize("location", [None, ""])
@pytest.mark.parametrize("cap", [0, 5])
def test_redirect_without_location_does_not_truncate_or_invent_target(
    site: Site, tmp_path: Path, location: str | None, cap: int
) -> None:
    site.redirects["/seed"] = location
    result = run_command(
        site,
        tmp_path,
        "--follow-links",
        "--max-requests",
        "4",
        "--max-discoveries",
        str(cap),
        "--max-retries",
        "1",
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert site.paths == ["/robots.txt", "/seed"]
    assert report["stop_reason"] == "queue_empty"
    assert report["discovery_count"] == 0
    assert report["discovery_truncated"] is False
    assert report["remaining_count"] == 0
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT retry, http_status, outcome FROM attempts WHERE kind='seed' ORDER BY number"
        ).fetchall() == [(0, 302, "missing_location")]
        assert db.execute("SELECT count(*) FROM discoveries").fetchone() == (0,)


@pytest.mark.parametrize(
    ("location", "expected_outcome"),
    [
        (None, "missing_location"),
        ("", "missing_location"),
        ("/other", "redirect"),
    ],
)
def test_policy_redirect_without_location_keeps_policy_redirect_stop(
    site: Site, tmp_path: Path, location: str | None, expected_outcome: str
) -> None:
    site.policy_status = 302
    site.redirects["/robots.txt"] = location
    result = run_command(site, tmp_path)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert site.paths == ["/robots.txt"]
    assert report["stop_reason"] == "policy_redirect"
    assert report["policy_status"] == 302
    assert report["discovery_truncated"] is False
    assert report["discovery_count"] == report["remaining_count"] == 0
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT kind, http_status, outcome FROM attempts ORDER BY number"
        ).fetchall() == [("policy", 302, expected_outcome)]
        assert db.execute(
            "SELECT stop_reason, discovery_truncated, remaining_count, discovery_count FROM run"
        ).fetchone() == ("policy_redirect", False, 0, 0)
        assert db.execute("SELECT count(*) FROM discoveries").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM pending").fetchone() == (0,)


def test_malformed_links_and_redirects_drop_fragments(
    site: Site, tmp_path: Path
) -> None:
    site.pages["/seed"] = (
        b'<a href="http://[bad#part">bad_scheme</a>'
        b'<a href="/rel-bad-base">bad_base</a>'
        b'<a href="sub\\bad#frag2">bad_backslash</a>'
        b'<a href="/jump">jump</a>'
    )
    site.pages["/rel-bad-base"] = (
        b'<base href="http://[bad#bfrag"><a href="rel#rfrag">rel</a>'
    )
    site.redirects["/jump"] = "http://[bad#secret"
    result = run_command(site, tmp_path, "--follow-links", "--max-requests", "8")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert site.paths == ["/robots.txt", "/seed", "/rel-bad-base", "/jump"]
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        rows = db.execute(
            "SELECT kind, target, decision FROM discoveries ORDER BY number"
        ).fetchall()
    assert all("#" not in target for _, target, _ in rows), rows
    assert rows == [
        ("link", "http://[bad", "invalid_url"),
        ("link", site.origin + "/rel-bad-base", "queued"),
        ("link", site.origin + "/sub\\bad", "invalid_url"),
        ("link", site.origin + "/jump", "queued"),
        ("link", "rel", "invalid_url"),
        ("redirect", "http://[bad", "invalid_url"),
    ]


def test_encoded_separators_and_collapsed_slashes_respect_policy_on_file_server(
    tmp_path: Path,
) -> None:
    docroot = tmp_path / "site"
    (docroot / "dir").mkdir(parents=True)
    (docroot / "secret").mkdir(parents=True)
    (docroot / "robots.txt").write_text(
        "User-agent: *\n"
        "Disallow: /private.html\n"
        "Disallow: /dir/secret.html\n"
        "Disallow: /secret/\n"
        "Disallow: /exact$\n",
        encoding="utf-8",
    )
    denied_links = [
        "/a%2F..%2Fprivate.html",
        "/a%2f..%2fprivate.html",
        "/a%2F%2e%2e%2Fprivate.html",
        "/%2Fprivate.html",
        "/a/b//..%2f..%2fprivate.html",
        "/dir%2Fsecret.html",
        "/dir//secret.html",
        "/secret/sub%2F..",
        "/exact/sub%2F..",
        "/exact%2F",
    ]
    (docroot / "index.html").write_text(
        "".join(f'<a href="{href}">{i}</a>' for i, href in enumerate(denied_links))
        + '<a href="/ok.html">ok</a>',
        encoding="utf-8",
    )
    (docroot / "private.html").write_text("<p>secret</p>", encoding="utf-8")
    (docroot / "dir" / "secret.html").write_text("<p>dirsecret</p>", encoding="utf-8")
    (docroot / "secret" / "index.html").write_text("<p>secidx</p>", encoding="utf-8")
    (docroot / "exact").write_text("<p>exact</p>", encoding="utf-8")
    (docroot / "ok.html").write_text("<p>ok</p>", encoding="utf-8")

    served: list[tuple[str, int]] = []

    class RecordingHandler(SimpleHTTPRequestHandler):
        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            served.append((self.path, int(code)))

        def log_message(self, format: str, *args: object) -> None:
            return

    handler = partial(RecordingHandler, directory=str(docroot))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            link_runs = tmp_path / "link-runs"
            result = _run_crawl_url(
                origin + "/index.html",
                origin,
                link_runs,
                "--follow-links",
                "--max-requests",
                "16",
            )
            assert result.returncode == 0, result.stderr
            report = json.loads(result.stdout)
            assert served == [
                ("/robots.txt", 200),
                ("/index.html", 200),
                ("/ok.html", 200),
            ]
            with duckdb.connect(
                link_runs / report["run_id"] / "crawl.duckdb", read_only=True
            ) as db:
                assert db.execute(
                    "SELECT target, decision FROM discoveries ORDER BY number"
                ).fetchall() == [
                    (origin + href, "policy_denied") for href in denied_links
                ] + [(origin + "/ok.html", "queued")]

            for i, seed_path in enumerate(
                ("/a%2F..%2Fprivate.html", "/%2Fprivate.html", "/dir//secret.html")
            ):
                served.clear()
                seed_result = _run_crawl_url(
                    origin + seed_path,
                    origin,
                    tmp_path / f"seed-runs-{i}",
                    "--follow-links",
                    "--max-requests",
                    "4",
                )
                assert seed_result.returncode == 0, seed_result.stderr
                assert json.loads(seed_result.stdout)["stop_reason"] == "policy_denied"
                assert served == [("/robots.txt", 200)]
        finally:
            server.shutdown()
            thread.join()


def test_encoded_separator_redirect_is_policy_denied(
    site: Site, tmp_path: Path
) -> None:
    site.policy = b"User-agent: *\nDisallow: /private.html\n"
    site.pages["/seed"] = b'<a href="/jump">jump</a>'
    site.redirects["/jump"] = "/a%2F..%2Fprivate.html"
    result = run_command(site, tmp_path, "--follow-links", "--max-requests", "6")
    assert result.returncode == 0, result.stderr
    assert site.paths == ["/robots.txt", "/seed", "/jump"]
    report = json.loads(result.stdout)
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT kind, target, decision FROM discoveries ORDER BY number"
        ).fetchall() == [
            ("link", site.origin + "/jump", "queued"),
            ("redirect", site.origin + "/a%2F..%2Fprivate.html", "policy_denied"),
        ]


def test_deadline_interrupts_link_enumeration(
    site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The stub stands in for the crawl_alarm timer: a real deadline during
    # enumeration raises this same DeadlineExpired, so the patch targets the
    # DeadlineExpired handler in crawl_seed, not the link parser.
    def interrupted_links(html: str) -> Iterator[tuple[str, str]]:
        yield "", "/known"
        raise DeadlineExpired

    with patch("geocrawl.frontier.page_links", interrupted_links):
        assert main(crawl(site, tmp_path, "--follow-links", "--max-requests", "6")) == 0
    report = json.loads(capsys.readouterr().out)
    assert site.paths == ["/robots.txt", "/seed"]
    assert report["stop_reason"] == "time_limit"
    assert report["discovery_truncated"] is True
    assert report["discovery_count"] == report["remaining_count"] == 1
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT discovery_truncated, stop_reason, remaining_count, discovery_count FROM run"
        ).fetchone() == (True, "time_limit", 1, 1)
        assert db.execute("SELECT target FROM discoveries").fetchall() == [
            (site.origin + "/known",)
        ]
        assert db.execute("SELECT url FROM pending").fetchall() == [
            (site.origin + "/known",)
        ]
        # Pins the DeadlineExpired handler in crawl_seed: the seed body arrived
        # complete, but interrupted enumeration overwrites the attempt outcome
        # to "timeout".
        assert db.execute(
            "SELECT http_status, outcome FROM attempts WHERE kind='seed'"
        ).fetchone() == (200, "timeout")


@pytest.mark.parametrize("cap", [5, 6, 7])
def test_retry_precedes_queue_and_retains_redirect_depth(
    site: Site, tmp_path: Path, cap: int
) -> None:
    site.pages = {
        "/seed": b'<a href="/go">go</a><a href="/other">other</a>',
        "/other": b'<a href="/tail">tail</a>',
    }
    site.redirects = {"/go": "/busy", "/busy": "/beyond"}
    site.failures["/busy"] = 1
    result = run_command(
        site,
        tmp_path,
        "--follow-links",
        "--max-requests",
        str(cap),
        "--max-retries",
        "1",
        "--max-redirects",
        "1",
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert (
        site.paths
        == ["/robots.txt", "/seed", "/go", "/other", "/busy", "/busy", "/tail"][:cap]
    )
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT target, redirects, decision FROM discoveries WHERE kind='redirect' ORDER BY number"
        ).fetchall() == [(site.origin + "/busy", 1, "queued")] + (
            [(site.origin + "/beyond", 2, "redirect_limit")] if cap >= 6 else []
        )
        assert db.execute(
            "SELECT url, retry, redirects FROM pending ORDER BY number"
        ).fetchall() == (
            ([(site.origin + "/busy", 1, 1)] if cap == 5 else [])
            + ([(site.origin + "/tail", 0, 0)] if cap < 7 else [])
        )
        assert db.execute(
            "SELECT retry, http_status FROM attempts WHERE url=? ORDER BY number",
            [site.origin + "/busy"],
        ).fetchall() == [(0, 503)] + ([(1, 302)] if cap >= 6 else [])


def test_cli_default_traversal_limits(site: Site, tmp_path: Path) -> None:
    result = run_command(site, tmp_path, "--follow-links")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["max_discoveries"] == 1000
    assert report["max_redirects"] == 5
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT max_discoveries, max_redirects FROM run"
        ).fetchone() == (1000, 5)


@pytest.mark.parametrize(
    ("failure", "status", "outcome"),
    [
        ("partial", 206, "error"),
        ("redirect", 302, "missing_location"),
        ("reset", 200, "incomplete"),
    ],
)
def test_seed_only_failure_stop_reasons(
    site: Site, tmp_path: Path, failure: str, status: int, outcome: str
) -> None:
    if failure == "partial":
        site.statuses["/seed"] = 206
    elif failure == "redirect":
        site.redirects["/seed"] = None
    else:
        site.interrupt_seed = "reset"
    result = run_command(site, tmp_path)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["stop_reason"] == "seed_" + outcome
    assert report["http_status"] == status
    assert report["discovery_truncated"] is False
    assert report["discovery_count"] == report["remaining_count"] == 0
    assert site.paths == ["/robots.txt", "/seed"]
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT stop_reason, discovery_truncated, remaining_count, discovery_count FROM run"
        ).fetchone() == (
            "seed_" + outcome,
            False,
            0,
            0,
        )
        assert db.execute(
            "SELECT retry, http_status, outcome FROM attempts WHERE kind='seed'"
        ).fetchall() == [(0, status, outcome)]
        assert db.execute("SELECT count(*) FROM discoveries").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM pending").fetchone() == (0,)


def test_adr0025_walkthrough_matches_golden(site: Site, tmp_path: Path) -> None:
    """Golden test for the ADR-0025 worked example (ADR-0025 lines 22-26).

    If the ADR example changes, re-derive tests/fixtures/adr0025-walkthrough.json
    from the ADR text, not from running the crawler.
    """
    fixture = REPO / "fixtures" / "controlled-site"
    site.policy = (fixture / "robots.txt").read_bytes()
    site.pages = {
        "/" + name: (fixture / name).read_bytes()
        for name in ("index.html", "next.html")
    }
    result = _run_crawl_url(
        site.origin + "/index.html",
        site.origin,
        tmp_path,
        "--follow-links",
        "--max-requests",
        "6",
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        actual = {
            "paths": site.paths,
            "run": db.execute(
                "SELECT stop_reason, discovery_count, discovery_truncated, remaining_count FROM run"
            ).fetchall(),
            "attempts": db.execute(
                "SELECT url, retry, outcome, http_status FROM attempts ORDER BY number"
            ).fetchall(),
            "discoveries": db.execute(
                "SELECT parent, target, kind, decision, redirects FROM discoveries ORDER BY number"
            ).fetchall(),
            "pending": db.execute(
                "SELECT url, retry, redirects FROM pending ORDER BY number"
            ).fetchall(),
        }
    def norm(value: object) -> object:
        # Normalize only the ephemeral origin inside URL strings; timestamps,
        # waits and run ids are not golden values.
        if isinstance(value, str):
            return value.replace(site.origin, "{origin}")
        if isinstance(value, dict):
            return {key: norm(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [norm(item) for item in value]
        return value

    assert norm(actual) == json.loads(
        (REPO / "tests" / "fixtures" / "adr0025-walkthrough.json").read_text()
    )


def test_connection_error_before_status_retries(
    site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    original_request = HTTPConnection.request
    failed = False

    def request(
        connection: HTTPConnection,
        method: str,
        url: str,
        body: bytes | str | None = None,
        headers: dict[str, str] | None = None,
        *,
        encode_chunked: bool = False,
    ) -> None:
        nonlocal failed
        if url == "/seed" and not failed:
            failed = True
            raise ConnectionRefusedError("controlled connection failure before status")
        original_request(
            connection, method, url, body, headers or {}, encode_chunked=encode_chunked
        )

    with patch("geocrawl.fetch.HTTPConnection.request", request):
        assert (
            main(
                crawl(
                    site,
                    tmp_path,
                    "--follow-links",
                    "--max-requests",
                    "3",
                    "--max-retries",
                    "1",
                )
            )
            == 0
        )
    report = json.loads(capsys.readouterr().out)
    assert failed
    assert site.paths == ["/robots.txt", "/seed"]
    assert report["stop_reason"] == "queue_empty"
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT retry, http_status, outcome, wait_seconds >= 0.1 FROM attempts WHERE kind='seed' ORDER BY number"
        ).fetchall() == [(0, None, "error", True), (1, 200, "complete", True)]
        assert db.execute("SELECT count(*) FROM pending").fetchone() == (0,)


@pytest.mark.parametrize("kind", ["policy", "seed"])
def test_deadline_expires_before_reservation(
    site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    monotonic, sleep = time.monotonic, time.sleep
    expired = False

    def clock() -> float:
        nonlocal expired
        now = monotonic()
        if current_thread() is main_thread():
            if expired:
                return now + 10
            # For policy, expire after the initial deadline was computed.
            if kind == "policy":
                expired = True
        return now

    def oversleep(seconds: float) -> None:
        nonlocal expired
        sleep(seconds)
        if current_thread() is main_thread():
            expired = True

    with patch.object(time, "monotonic", clock), patch.object(time, "sleep", oversleep):
        assert main(crawl(site, tmp_path, "--follow-links")) == 0
    report = json.loads(capsys.readouterr().out)
    assert site.paths == ([] if kind == "policy" else ["/robots.txt"])
    assert report["stop_reason"] == "time_limit"
    assert report["discovery_truncated"] is False
    assert report["discovery_count"] == 0
    assert report["remaining_count"] == (2 if kind == "policy" else 1)
    with duckdb.connect(
        tmp_path / report["run_id"] / "crawl.duckdb", read_only=True
    ) as db:
        assert db.execute(
            "SELECT stop_reason, discovery_truncated, remaining_count, discovery_count, "
            "policy_status, http_status FROM run"
        ).fetchone() == (
            "time_limit",
            False,
            2 if kind == "policy" else 1,
            0,
            None if kind == "policy" else 200,
            None,
        )
        assert db.execute(
            "SELECT number, kind, url, retry, http_status, outcome FROM attempts"
        ).fetchall() == (
            []
            if kind == "policy"
            else [(1, "policy", site.origin + "/robots.txt", 0, 200, "allowed")]
        )
        assert db.execute("SELECT count(*) FROM discoveries").fetchone() == (0,)
        assert db.execute(
            "SELECT number, url, kind, retry, redirects FROM pending ORDER BY number"
        ).fetchall() == (
            [
                (1, site.origin + "/robots.txt", "policy", 0, 0),
                (2, site.origin + "/seed", "seed", 0, 0),
            ]
            if kind == "policy"
            else [(1, site.origin + "/seed", "seed", 0, 0)]
        )
