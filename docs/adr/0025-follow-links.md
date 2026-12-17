# Follow links on one controlled site

The [single seed command](0024-controlled-seed.md) still stops after one
page by default. With `--follow-links`, the operator can trace which links
led to a request, which were skipped and where the budget ran out.

## Try a cycle

From the project root on Linux or macOS, serve the example locally.

```sh
python3 -m http.server 8765 --bind 127.0.0.1 --directory fixtures/controlled-site
```

In another terminal at the project root, run the following.

```sh
origin=http://127.0.0.1:8765
uv run geocrawl crawl "$origin/index.html" --allow-origin "$origin" --follow-links --max-requests 6
```

Expect three requests in order, for `/robots.txt`, `/index.html` and
`/next.html`. The policy denies `/private.html`. The return link to the seed
is a duplicate. The queue empties with three discoveries. Try
`--max-requests 2` to leave the next page pending, or `--max-discoveries 1`
to stop at the second link. Stop the server with Ctrl+C.

## Decisions and limits

Only the approved literal HTTP origin on 127.0.0.1 is eligible. GeoCrawl
fetches one fresh policy for this run. Every page, redirect target and
retry must pass the same origin and policy rules. Policy redirects stop
the run. No other site receives a policy lookup.

The crawler reads complete HTTP 200 `text/html` pages as UTF-8. Other 2xx
statuses, including 206 partial content, record `error` and yield no links or
retries. It follows HTML anchors in the document, including hidden links and
links for screen readers. Markup inside a script, template, or foreign `<svg>`
or `<math>` elements outside HTML integration points produces no links or base.
Relative links use the first preceding HTML base with an `href`, even when
hidden, or the page URL if there is no such base. An `href` without a value
counts as an empty reference. An anchor without `href` produces no discovery. An
absolute link still works when the page declares a malformed base.

The seed, links and redirects use the same path for requests, while
`robots.txt` checks apply to both the resolved request URL and any POSIX
file-server alias formed by decoding `%2F` separators and collapsing repeated
slashes and dot segments. GeoCrawl resolves literal and percent-encoded dot
segments such as `/a/../private` and `/a/%2e%2e/private` to `/private`. Once the
origin is known, repeated leading slashes in the path become one to match the
controlled server. Interior slashes and encoded `%2F` stay intact on the wire,
so `a//b` and `a/b` can lead to different allowed pages while
`SimpleHTTPRequestHandler` cannot serve denied files via `/a%2F..%2Fprivate` or
`/a//b`.

A query on the origin alone uses the root path `/`. GeoCrawl drops link
fragments before resolving or recording references, including invalid URLs, and
keeps an explicit empty query, so `/next?` and `/next` remain distinct. It
compares the resulting encoded URLs exactly.
Each observation keeps its parent and timestamp. The first
eligible discovery enters the queue. Later references to that URL remain
visible as duplicates. Pages run in discovery order.

| Option | Default | Limit with traversal enabled |
| --- | --- | --- |
| `--max-requests` | 2 | 1 to 10,000 reservations, including policy, retries and redirects |
| `--max-discoveries` | 1,000 | 0 to 10,000 observations, including redirects, repeats and skips |
| `--max-redirects` | 5 | 0 to 20 hops per chain for 301, 302, 303, 307 and 308 |
| `--max-retries` | 0 | 0 to 5 extra attempts per page after connection errors, incomplete bodies or HTTP 500, 502, 503 and 504 |
| `--max-bytes` | 1 MiB | 1 byte to 16 MiB per page. Policy has a separate 512 KiB limit |
| `--timeout` | 5 seconds | Above zero through 300 seconds for the run |

A truncated body or a connection reset during a successful response leaves
the HTTP status intact and records `incomplete`. A redirect status (`301`,
`302`, `303`, `307`, `308`) without a `Location` header records
`missing_location` on the attempt (including `/robots.txt` policy lookups,
whose run stop reason stays `policy_redirect`) and produces no discovery or
retry. Retries go
first and retain the redirect depth. Each request after the policy waits at
least 100 ms or the longer site delay. A single deadline covers waiting,
network activity, policy evaluation and link discovery. Observation count is
bounded by `--max-discoveries` and each response body is bounded by
`--max-bytes`, while aggregate storage for repeated expanded target URLs across
accepted discoveries stays bounded only by those limits and the run deadline; a
dedicated discovery-storage byte cap is deferred to larger-scale persistence
work. Saving results may finish later.

## Inspect the private record

Open `data/crawls/<run_id>/crawl.duckdb` using the printed run ID.
Keep it private. Even a skipped URL can include sensitive information.
The crawler discards response bodies.

```sql
SELECT stop_reason, discovery_count, discovery_truncated, remaining_count FROM run;
SELECT parent, target, discovered_at::VARCHAR, kind, decision FROM discoveries ORDER BY number;
SELECT url, retry, wait_seconds, outcome, http_status FROM attempts ORDER BY number;
SELECT url, retry, redirects FROM pending ORDER BY number;
```

`queue_empty` means all queued work finished, including failures.
`request_limit` and `time_limit` stop new requests. `discovery_limit`
stops the run at the first observation beyond the cap. The
`discovery_truncated` flag also covers a deadline interrupting enumeration.
The pending list contains only known unfinished requests. Unseen links
are never counted as queued. A skip has a decision and no HTTP result.
An expired reservation remains spent as `not_dispatched`. The pending
list describes a finished run and does not implement restart.
