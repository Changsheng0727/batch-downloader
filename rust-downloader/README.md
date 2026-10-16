# Wayback Downloader (Rust)

This crate is the high-throughput tile-fetching side of the batch downloader.
It keeps the Python project's cache layout, so the existing Python/ArcGIS
pipeline can consume tiles downloaded by this binary without conversion.

## Build

```powershell
cd rust-downloader
cargo build --release
```

## Run from an estimate CSV

The `--work-dir` form derives the compatible cache path:

```powershell
.\target\release\wayback-downloader.exe `
  --estimate-csv E:\postGraduationProject\xinjiang\work_xj_last15\region_estimate.generated.csv `
  --work-dir E:\postGraduationProject\xinjiang\work_xj_last15 `
  --areas 91 `
  --concurrency 192 `
  --retries 2 `
  --connect-timeout-seconds 3 `
  --read-timeout-seconds 5 `
  --proxy http://127.0.0.1:7900
```

To use an existing cache directly, pass `--cache-dir` ending in `z15`.
`--workers` is accepted as an alias for `--concurrency`.

## Small benchmark

The coordinate form avoids reading the estimate CSV and is useful for a cold
cache benchmark:

```powershell
.\target\release\wayback-downloader.exe `
  --cache-dir $env:TEMP\wayback-rust-bench\z15 `
  --column-min 24352 --column-max 24367 `
  --row-min 11937 --row-max 11944 `
  --concurrency 192 `
  --retries 2 `
  --connect-timeout-seconds 3 `
  --read-timeout-seconds 5 `
  --proxy http://127.0.0.1:7900 `
  --json
```

The high-throughput settings above were measured with a cold cache on the
Xinjiang `1.shp` task: 2,892 unique tiles downloaded successfully at
177.29 tiles/sec through `http://127.0.0.1:7900`. They are a starting point
for this proxy path, not a universal safe default. Reduce concurrency and
increase timeouts on slower or rate-limited networks.

The downloader uses one shared `reqwest` connection pool, bounded async
concurrency, streaming response writes, atomic temporary files, cache short
circuiting, Wayback URL fallbacks, and exponential backoff for 403/429/5xx
responses. It automatically detects `HTTP(S)_PROXY` and the Windows Internet
Settings proxy; use `--proxy http://127.0.0.1:7900` to override detection. It
uses the same browser-style User-Agent and HTTP/1.1 behavior as the Python
downloader for better compatibility with Wayback. It drains the selected range
and reports every failed tile instead of silently treating a partial run as
complete.
