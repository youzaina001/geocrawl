# Architecture Decision Records

Design decisions for `geocrawl` ([`README.md`](../../README.md), [`GLOSSARY.md`](../../GLOSSARY.md)).

The current crawl freshness pipeline is defined in `0016` to `0023` below (`0020` was later archived alongside the satellite retirement, and the original portfolio-scope boundary in `0001` still applies per ADR 0021). Earlier v1 satellite and v0 Kubernetes records (`0001` to `0015`) stay in this directory so existing ADR numbers and URLs keep working.

## Active `geocrawl` ADRs (`0016` to `0023`)

| ADR | Status | Summary |
| --- | --- | --- |
| [0016: Compare two archived crawls of one documentation site](0016-compare-archived-crawls.md) | Active | Pilot on October 2025 and April 2026 Wayback captures of Cloudflare AI Crawl Control docs, with offline fixtures and CC BY 4.0 attribution. |
| [0017: Serve precomputed comparisons to portfolio visitors](0017-serve-precomputed-comparisons.md) | Active | Split two-step publication (`geocrawl build` candidates vs `geocrawl promote --yes`), atomic replacement, commit stamping, and release rollbacks. |
| [0018: Compare prose in Python and calculate metrics in DuckDB](0018-python-and-duckdb.md) | Active | Browser-grade HTML visible-prose extraction via `selectolax` (Lexbor), three-word-run novelty matching in Python, and DuckDB SQL aggregation and consistency checks. |
| [0019: Shared input manifest and split comparison contracts](0019-manifest-and-comparison-contracts.md) | Active | SHA-256-verified `manifest.json` input, minimal public `comparison.json` vs maintainer `run-summary.json`, strict archive host allowlist, and atomic writes. |
| [0020: ADR 0008 applies to the satellite pipeline only](0020-crawl-json-is-not-a-satellite-report.md) | Archived (ADR 0021) | Transition note clarifying that ADR 0008's local Parquet rule did not apply to `comparison.json`; archived once the satellite example moved out. |
| [0021: Archive the satellite example](0021-archive-the-satellite-example.md) | Active | Moves the v1 satellite pipeline to `archive/v1-satellite/`, drops raster and Airflow dependencies, and keeps historical ADRs in place marked archived. |
| [0022: Name the project geocrawl](0022-name-the-project-geocrawl.md) | Active | Renames the package, distribution, and CLI from `geopipeline` to `geocrawl` with top-level `build`, `promote`, and `demo` commands. |
| [0023: Static explorer and unified release bundle](0023-static-explorer-and-release-bundle.md) | Active | Zero-build static explorer under `explorer/` bundled and rolled back atomically with `comparison.json`, plus Node unit and headless Chrome checks. |

## Historical v1 satellite and v0 Kubernetes ADRs (`0001` to `0015`)

These records document the earlier satellite NDVI lakehouse ([`archive/v1-satellite/`](../../archive/v1-satellite/)) and Kubernetes prior art ([`archive/v0/`](../../archive/v0/)). They remain in `docs/adr/` so existing links do not break. `0002` to `0015` are archived (not part of the supported build); `0001` still applies to portfolio scope per ADR 0021.

| ADR | Status | Summary |
| --- | --- | --- |
| [0001: This is a GitHub portfolio, not an operational pipeline](0001-portfolio-not-operations.md) | Active (portfolio scope) | Optimizes for a cloneable local story and low-cost demos rather than 24/7 operations; still applies per ADR 0021. |
| [0002: The data product is a Field-day table](0002-field-day-is-the-product.md) | Archived (v1 satellite) | Defines the v1 queryable Field-day grain (one row per Field per date) with stable Field identities. |
| [0003: Local MinIO and Databricks Free Edition are not one lake](0003-split-sandboxes.md) | Archived (v1 satellite) | Separates the $0 local Airflow and MinIO sandbox from the standalone Databricks Free Edition SQL load. |
| [0004: The Field master is a checked-in fixture](0004-field-master-is-a-fixture.md) | Archived (v1 satellite) | Uses a versioned GeoJSON/JSON fixture for stable Field IDs, geometry, crop, and planting date instead of seed regeneration. |
| [0005: Name two layers, Landing and Product, not bronze/silver/gold](0005-two-layers-not-medallion.md) | Archived (v1 satellite) | Keeps two v1 data layers (Landing for rasters and master, Product for Field-days) rather than an artificial silver layer. |
| [0006: Local Airflow and the Databricks notebook are not one DAG](0006-airflow-and-databricks-are-separate.md) | Archived (v1 satellite) | Keeps local Airflow/CLI runs independent from the Databricks Free Edition demo notebook. |
| [0007: Scenes stay synthetic but some dates are absent or cloudy](0007-scenes-can-fail.md) | Archived (v1 satellite) | Uses a deterministic date-keyed synthetic scene catalog with present, cloudy, and missing dates instead of live Sentinel calls. |
| [0008: The Product is local Parquet; Databricks SQL is a demo load of the same grain](0008-local-parquet-is-the-product.md) | Archived (v1 satellite) | Standardizes v1 Product output on local Parquet queried via DuckDB and retires the earlier JSON-report tile path. |
| [0009: Field-days are keyed by (field_id, date) and a rerun overwrites that date](0009-idempotent-field-days.md) | Archived (v1 satellite) | Enforces idempotent date overwrites keyed by `(field_id, date)` without SCD2 history. |
| [0010: The unit of work is a Python pipeline; Airflow only wraps it](0010-python-pipeline-airflow-wraps.md) | Archived (v1 satellite) | Keeps v1 logic in a testable Python CLI/module wrapped by a single Airflow DAG rather than multi-DAG sensors. |
| [0011: The paid S3-to-Databricks path is not in this refactor](0011-paid-glue-is-not-v1.md) | Archived (v1 satellite) | Limits v1 to the $0 local Parquet plus Free Edition upload path and defers paid AWS/Databricks glue. |
| [0012: Local Landing and Product live on a filesystem with S3-shaped keys](0012-filesystem-landing-and-product.md) | Archived (v1 satellite) | Stores v1 Landing and Product on a local filesystem using S3-style partitioned paths without requiring MinIO or Minikube. |
| [0013: A season of Field-days is produced by one CLI backfill](0013-cli-backfill-is-the-season.md) | Archived (v1 satellite) | Populates a season of v1 Field-days via one idempotent CLI backfill over the fixture calendar. |
| [0014: Kubernetes is prior art, not a v1 demo](0014-kubernetes-is-prior-art.md) | Archived (v0 Kubernetes) | Treats the earlier Airflow-on-Minikube Kubernetes setup as prior art rather than a supported v1 run. |
| [0015: Remove live Kubernetes IaC; Airflow ships as a DAG that wraps the CLI](0015-no-live-k8s-dag-as-code.md) | Archived (v0 Kubernetes) | Moves `infra/`, Helm values, and Minikube scripts out of the live tree into `archive/v0/` so clones cannot apply a stale cluster stack. |
