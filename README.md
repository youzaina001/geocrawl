# geocrawl

**How much new text did a second crawl actually add?** [Explore the comparison](https://youzaina.fr/projects/geocrawl/) or [see how the pipeline works](https://youzaina.fr/#run-geopipeline).

I compared 13 pages of Cloudflare’s AI Crawl Control documentation in the October 2025 and April 2026 web archives. The later crawl added **1,694 words** after deduplication. Start with the changelog, which has **1,222** new words, and open the two dated captures.

## Why 1,697 becomes 1,694

The page counts add up to **1,697**. The changelog and the guide to managing AI crawlers share a new passage of three words. Each page counts those words. DuckDB counts the passage once across the crawl, giving **1,694**. The [metric](GLOSSARY.md#crawl-freshness) also checks the entire earlier archive for moved text.

After installation, run `uv run --extra dev pytest -q tests/test_crawl_pipeline.py::test_cloudflare_repeated_passage`. This [offline test](tests/test_crawl_pipeline.py) checks the source URLs and the counts using the bundled HTML. No credentials or live crawl are needed.

## Try it

You need Python 3.12 or newer, [uv](https://docs.astral.sh/uv/) and Make.

```bash
git clone https://github.com/youzaina001/geocrawl.git
cd geocrawl
make install   # pinned dependencies and dev tools
make demo      # compare the bundled samples
make preview   # promote the Cloudflare sample to data/site/ and serve locally
make check     # pytest, Ruff, mypy and explorer JS unit tests
```

`make demo` writes `comparison.json` and a private `run-summary.json` under
`data/demo/<sample>/runs/<run>/`. Check `summary.distinct_new_words` for 1,694
in the Cloudflare comparison. Both handwritten pages have one new word, counted once
across the crawl. Run `make test-browser` with Node 22 or newer and Google Chrome.

## Reproduce the archived comparison

In a fresh clone, run `git switch --detach c3fa393a76e65cb8a2b9854a2d56580262ad1867`
before `make install`, then run `UV_OFFLINE=1 make demo`. The bundled captures
produce the counts above. Future releases must preserve both links at the top of
this page and the comparison data at `/projects/geocrawl/comparison.json`.

## How it works

1. **Load a manifest** of archived captures, with checksums and an archive
   host allowlist ([ADR 0016](docs/adr/0016-compare-archived-crawls.md),
   [ADR 0019](docs/adr/0019-manifest-and-comparison-contracts.md)).
2. **Extract visible prose** with a browser-grade HTML parser, skipping
   navigation, controls and hidden text.
3. **Match three-word runs** so moved, copied and lightly edited text is not
   counted twice, then **aggregate and check** the figures in DuckDB
   ([ADR 0018](docs/adr/0018-python-and-duckdb.md)).
4. **Build, promote and publish.** `geocrawl build` writes a candidate and never
   publishes. `geocrawl promote <run> --publish-dir <site> --yes` bundles the
   committed `explorer/` with `comparison.json` in `<site>/releases/<commit>/`,
   then replaces each active file in turn, ending with `comparison.json`
   ([ADR 0017](docs/adr/0017-serve-precomputed-comparisons.md),
   [ADR 0023](docs/adr/0023-static-explorer-and-release-bundle.md)). For
   Cloudflare Pages, copy the active files in `<site>/` excluding `releases/`
   to a staging directory and run `wrangler pages deploy`.

## What's next

The static explorer is live under `explorer/` (`make preview` serves it locally).
The Cloudflare AI Crawl Control sample now bundles all 13 archived page pairs,
so the first comparison released with the explorer is complete. Open work is
tracked in [GitHub Issues](https://github.com/youzaina001/geocrawl/issues).

Try [one controlled seed](docs/adr/0024-controlled-seed.md) or [follow links locally](docs/adr/0025-follow-links.md).

## Repository map

| Path | What it holds |
| --- | --- |
| `src/geocrawl/` | The pipeline and the `geocrawl` CLI |
| `explorer/` | Zero-build static comparison explorer (HTML, CSS, ES modules) |
| `fixtures/` | Bundled archive samples and manifests |
| `tests/` | Python, Node (`node --test`) and Chrome browser checks |
| `GLOSSARY.md`, `docs/adr/` | Domain terms and design decisions |
| `archive/` | Earlier projects, kept for the record and not supported |

This repository began as a satellite NDVI pipeline. That example now lives in
[`archive/v1-satellite/`](archive/v1-satellite/), and its Kubernetes
predecessor in [`archive/v0/`](archive/v0/)
([ADR 0021](docs/adr/0021-archive-the-satellite-example.md)).
