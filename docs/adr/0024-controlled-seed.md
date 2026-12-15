# Fetch one approved seed on the local machine

[ADR 0016](0016-compare-archived-crawls.md) deferred network collection for the
archived comparison. A separate operator command now fetches one page from a
controlled HTTP site. It never changes the comparison or the public site.

## Try it

Use the project checkout on Linux or macOS after installing the dependencies.
From its root, serve only the bundled example in one terminal.

```sh
python3 -m http.server 8765 --bind 127.0.0.1 --directory fixtures/controlled-site
```

In a second terminal in the same directory, run the following.

```sh
origin=http://127.0.0.1:8765
uv run geocrawl crawl "$origin/index.html" --allow-origin "$origin"
```

The server logs one request for `/robots.txt`, then one for `/index.html`.
Expect `seed_complete` and HTTP 200. Repeat with `--max-requests 1` to see
only the policy lookup and `request_limit`. Try `$origin/other.html` to see
`policy_denied` without a page request. Stop the example server with Ctrl+C.

## Request rules

Only approve a site you control. Both the seed and the separately supplied
origin must use the literal address `http://127.0.0.1:PORT`. The client makes a
direct connection, identifies itself as GeoCrawl and follows no redirects.
The operator supplies an encoded URL without a fragment.

Each run spends its first attempt on a fresh policy lookup. A missing file,
failed lookup, redirect, oversized body, invalid UTF-8 or missing agent name
prevents a page request. Protego applies the site's rules to the seed.
The minimum wait after the lookup is 100 milliseconds or the applicable
longer crawl delay. GeoCrawl records that delay even when the policy denies
the seed. If the wait cannot fit in the remaining budget, the run stops.
There are no retries or link traversal.

The default budget is two attempts. The page limit is 1 MiB by default
(`--max-bytes`, 1 byte to 16 MiB). Policy has a separate 512 KiB ceiling.
Both requests, policy evaluation and waiting share one deadline (`--timeout`,
five seconds by default, at most 300 seconds). A POSIX interval timer stops
slow streams and rule processing. If time runs out while checking the rules,
GeoCrawl records `policy_timeout` and keeps the HTTP status from the lookup.
The command can finish saving the result after the deadline.
If the launching process blocks `SIGALRM`, the command exits with status 1
before creating a run or contacting the site.

## Inspect a run

[ADR 0018](0018-python-and-duckdb.md) uses DuckDB for comparison metrics.
For collection, a new private database also records the run and its attempts.
Use the printed run ID to open `data/crawls/<run_id>/crawl.duckdb` locally,
or set the parent directory with `--runs-dir`.

```sql
SELECT * FROM run;
SELECT * FROM attempts ORDER BY number;
```

The command prints the final run row as JSON. A recorded stop, including
denial or timeout, exits successfully. Inspect `stop_reason`, `policy_status`
and `http_status` for the outcome. Invalid inputs and storage errors exit
with a nonzero status. The revision identifies the checkout's HEAD.

Each attempt reserves capacity and records the next eligible host time on
disk before dispatch. If the deadline expires during this write, the run
stops with `time_limit`. The attempt has outcome `not_dispatched` and no
HTTP status. The reservation still counts against the request limit.

An interrupted attempt can remain reserved without
a known HTTP outcome. A missing finish time marks an unfinished run.
Recovery belongs to a later change. Responses are discarded. Keep the
database private because the seed may include a sensitive query.
