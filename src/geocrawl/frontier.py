"""Single origin queue and the observations that explain it."""

from collections import deque
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import re
from typing import NamedTuple
from urllib.parse import urlsplit

from protego import Protego

from geocrawl.extract import page_links
from geocrawl.fetch import AGENT, REDIRECT_STATUSES, Response


_SINGLE_DOT = frozenset({".", "%2e"})
_DOUBLE_DOT = frozenset({"..", ".%2e", "%2e.", "%2e%2e"})


def _collapse_dots(raw_path: str, *, keep_empty: bool) -> tuple[list[str], bool]:
    """Fold literal and percent-encoded dot segments while preserving empty state."""
    resolved: list[str] = []
    last_dot = False
    for segment in raw_path.split("/"):
        if not segment and not keep_empty:
            continue
        folded = segment.lower() if len(segment) <= 6 else ""
        if folded in _DOUBLE_DOT:
            if resolved:
                resolved.pop()
            last_dot = True
        elif folded in _SINGLE_DOT:
            last_dot = True
        else:
            resolved.append(segment)
            last_dot = False
    return resolved, last_dot


def resolve_url(url: str, origin: str) -> str:
    """Keep the approved path identical for policy, deduplication and dispatch."""
    if url == origin or url.startswith(origin + "?"):
        url = origin + "/" + url[len(origin) :]
    elif not url.startswith(origin + "/"):
        return url
    if not url.isascii() or not url.isprintable() or " " in url or "\\" in url:
        raise ValueError("Use a URL encoded address")
    path, marker, query = url[len(origin) :].partition("?")
    if "/." in path or "/%2e" in path or "/%2E" in path:
        # Literal and %2e dot segments resolve; other escapes, empty segments and queries stay intact.
        resolved, last_dot = _collapse_dots(path[1:], keep_empty=True)
        if last_dot:
            resolved.append("")
        path = "/".join(resolved)
    # The controlled server treats multiple leading slashes as one.
    return origin + "/" + path.lstrip("/") + marker + query


def _policy_aliases(url: str, origin: str) -> tuple[str, ...]:
    """Return the exact URL plus any POSIX-normalized path alias for policy checks."""
    if not url.startswith(origin + "/"):
        return (url,)
    path, marker, query = url[len(origin) :].partition("?")
    if "//" not in path and "%2f" not in path.lower():
        return (url,)
    raw_slash = path.endswith("/")
    encoded_slash = path.lower().endswith("%2f")
    collapsed = re.sub(r"%2f", "/", path, flags=re.IGNORECASE)
    resolved, last_dot = _collapse_dots(collapsed, keep_empty=False)
    base_path = "/" + "/".join(resolved)
    candidates = [url]
    if raw_slash:
        alias = (
            origin
            + (base_path if base_path == "/" else base_path + "/")
            + marker
            + query
        )
        if alias not in candidates:
            candidates.append(alias)
    else:
        file_alias = origin + base_path + marker + query
        if file_alias not in candidates:
            candidates.append(file_alias)
        if (last_dot or encoded_slash) and base_path != "/":
            dir_alias = origin + base_path + "/" + marker + query
            if dir_alias not in candidates:
                candidates.append(dir_alias)
    return tuple(candidates)


def policy_allows(policy: Protego, url: str, origin: str) -> bool:
    """Allow a URL only when policy permits both its exact path and file-server alias."""
    return all(
        policy.can_fetch(candidate, AGENT) for candidate in _policy_aliases(url, origin)
    )


def _combine(base: str, reference: str) -> str:
    """Keep empty segments and explicit empty queries that urljoin would drop."""
    reference = reference.partition("#")[0]
    if not reference:
        return base
    scheme = urlsplit(reference).scheme
    if scheme:
        return scheme + ":" + reference.partition(":")[2]

    parent = urlsplit(base)
    if reference.startswith("//"):
        return parent.scheme + ":" + reference
    if not parent.netloc:
        raise ValueError("Expected a base URL with a host")
    if reference.startswith("?"):
        return base.partition("?")[0] + reference
    if not reference.startswith("/"):
        directory = parent.path.rpartition("/")[0]
        reference = directory + "/" + reference
    return f"{parent.scheme}://{parent.netloc}{reference}"


@dataclass(frozen=True)
class Traversal:
    max_redirects: int
    max_retries: int
    max_discoveries: int

    def __post_init__(self) -> None:
        if not 0 <= self.max_discoveries <= 10000:
            raise ValueError("Expected 0 to 10000 discoveries")
        if not 0 <= self.max_retries <= 5:
            raise ValueError("Expected 0 to 5 retries")
        if not 0 <= self.max_redirects <= 20:
            raise ValueError("Expected 0 to 20 redirect hops")


@dataclass(frozen=True)
class Request:
    kind: str
    url: str
    redirects: int = 0
    retry: int = 0


class Discovery(NamedTuple):
    number: int
    parent: str
    target: str
    discovered_at: datetime
    kind: str
    decision: str
    redirects: int


class Frontier:
    def __init__(self, origin: str, seed: str, limits: Traversal) -> None:
        self.origin = origin
        self.limits = limits
        self.truncated = False
        self.pending = deque(
            [Request("policy", origin + "/robots.txt"), Request("seed", seed)]
        )
        self.seen = {seed}
        self.observations: list[Discovery] = []
        self.count = 0

    def follow(self, request: Request, response: Response, policy: Protego) -> None:
        transient = (
            response.status in (500, 502, 503, 504)
            or response.outcome == "incomplete"
            or (response.outcome == "error" and response.status is None)
        )
        if transient and request.retry < self.limits.max_retries:
            if request.url.startswith(self.origin + "/") and policy_allows(
                policy, request.url, self.origin
            ):
                self.pending.appendleft(replace(request, retry=request.retry + 1))
        elif (
            response.status in REDIRECT_STATUSES
            and response.outcome == "redirect"
            and response.location.strip()
        ):
            self._discover(request, response.location, policy, redirect=True)
        elif response.is_html:
            for base, href in page_links(
                response.body.decode("utf-8", errors="replace")
            ):
                self._discover(request, href, policy, base=base)
                if self.truncated:
                    break

    def take_discoveries(self) -> list[Discovery]:
        # Only complete observations survive an alarm during enumeration.
        batch, self.observations = self.observations, []
        self.count += len(batch)
        self.pending.extend(
            Request("page", item.target, item.redirects)
            for item in batch
            if item.decision == "queued"
        )
        return batch

    def _discover(
        self,
        parent: Request,
        href: str,
        policy: Protego,
        *,
        redirect: bool = False,
        base: str = "",
    ) -> None:
        number = self.count + len(self.observations) + 1
        if number > self.limits.max_discoveries:
            self.truncated = True
            return
        hops = parent.redirects + 1 if redirect else 0
        href = href.partition("#")[0]
        target = href
        try:
            start = parent.url
            if base and not urlsplit(href).scheme:
                start = resolve_url(_combine(start, base), self.origin)
            target = _combine(start, href)
            target = resolve_url(target, self.origin)
        except ValueError:
            decision = "invalid_url"
        else:
            if not target.startswith(self.origin + "/"):
                decision = "outside_origin"
            elif target in self.seen:
                decision = "duplicate"
            elif hops > self.limits.max_redirects:
                decision = "redirect_limit"
            elif not policy_allows(policy, target, self.origin):
                decision = "policy_denied"
            else:
                decision = "queued"
                self.seen.add(target)
        kind = "redirect" if redirect else "link"
        self.observations.append(
            Discovery(
                number, parent.url, target, datetime.now(UTC), kind, decision, hops
            )
        )
