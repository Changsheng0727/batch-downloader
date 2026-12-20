<a id="readme-top"></a>

# Batch Imagery Downloader

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![ArcGIS](https://img.shields.io/badge/ArcGIS-Desktop%2010.x-2C7AC3)](https://www.esri.com/)
[![Platform](https://img.shields.io/badge/Platform-Windows-0078D4?logo=windows&logoColor=white)](https://www.microsoft.com/windows/)
[![GitHub Issues](https://img.shields.io/github/issues/Changsheng0727/batch-downloader)](https://github.com/Changsheng0727/batch-downloader/issues)
[![GitHub Stars](https://img.shields.io/github/stars/Changsheng0727/batch-downloader?style=social)](https://github.com/Changsheng0727/batch-downloader/stargazers)

[English](README.md) | [简体中文](README.zh-CN.md)

Batch-download Esri Wayback World Imagery tiles, mosaic them into GeoTIFF rasters, and clip the finished outputs with ArcGIS/ArcPy.

This project started from a real Gansu county imagery workflow, then grew into a reusable downloader for province, city, county, and custom polygon batches. The current version can run from a minimal boundary dataset plus an output directory, auto-generate the estimate CSV, auto-detect common boundary fields, and reuse a shared tile cache across reruns.

**Links**

- Project: `https://github.com/Changsheng0727/batch-downloader`
- Issues: `https://github.com/Changsheng0727/batch-downloader/issues`

## Table of Contents

1. [About The Project](#about-the-project)
2. [Built With](#built-with)
3. [Getting Started](#getting-started)
4. [Configuration](#configuration)
5. [Usage](#usage)
6. [Output Layout](#output-layout)
7. [Project Structure](#project-structure)
8. [Operational Notes](#operational-notes)
9. [Roadmap](#roadmap)
10. [Contributing](#contributing)
11. [License](#license)
12. [Contact](#contact)
13. [Acknowledgments](#acknowledgments)

## About The Project

This repository is built for long-running remote-sensing download jobs where a small one-off script stops being enough.

For multi-record regional datasets such as Xinjiang, the repository also ships
`imagery-pipeline`, a resumable `Shapefile -> Wayback tiles -> GeoTIFF ->
512x512 PNG` workflow. Product names retain the source prefix and the DBF
administrative name, for example `1_天山区_5m_clipped.tif`.

What it already does well:

- Splits large regions into safer internal chunks.
- Reuses completed clipped chunks unless `--redo` is set.
- Reuses HTTP sessions per worker thread for better throughput.
- Worker threads decode JPEG tiles while the main thread places them by coordinate, avoiding a serial decode queue.
- Uses bounded tile-task submission and streamed responses to avoid a Future per tile and buffering full responses in memory.
- On Wayback 403 responses, tries compatible URL and blank-tile variants before backing off and retrying transient refusals.
- Probes Wayback connectivity before downloading and detects environment/Windows proxies; `--proxy` overrides detection.
- Adapts active request concurrency to recent 403, 429, 5xx, and connection failures, then recovers gradually after stable responses.
- Reports cache hits, downloaded bytes, HTTP status counts, retries, and average request latency.
- Persists a shared tile cache under `work_dir\tile_cache` so reruns and neighboring regions can reuse downloaded tiles.
- Replaces final GeoTIFF outputs only after a successful merge.
- Disables unnecessary ArcGIS raster pyramids and statistics during intermediate clipping work.
- Writes short-lived raw TIFF chunks without LZW; final clipped TIFFs remain LZW-compressed.
- Can run directly from one polygon boundary dataset and auto-build `region_estimate.generated.csv`.
- Auto-detects common fields such as `PAC`, `XZQDM`, `NAME`, and `ascii` when possible.
- Auto-detects ArcGIS Python from common Windows install paths.

Typical workflow:

```text
Boundary source or estimate CSV
  -> auto-build estimate CSV when needed
  -> select region IDs
  -> split large regions into internal chunks
  -> download tiles with cache + concurrency
  -> mosaic each chunk into a raw TIFF
  -> clip each chunk with ArcGIS
  -> merge chunk outputs into one final GeoTIFF
  -> write status CSV
```

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## Built With

- Python 3.10+
- ArcGIS Desktop 10.x / ArcPy
- Pillow
- Requests
- Windows

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## Getting Started

### Prerequisites

- Windows machine
- ArcGIS Desktop / ArcPy runtime available locally
- Python 3.10 or newer for the CLI package

If ArcGIS Python is installed in a standard location, the downloader usually finds it automatically.

### Installation

1. Clone the repository:

```powershell
git clone https://github.com/Changsheng0727/batch-downloader.git
cd batch-downloader
```

2. Install the package in editable mode:

```powershell
python -m pip install -e .
```

3. Create a local config:

```powershell
copy configs\gansu.example.json configs\gansu.local.json
notepad configs\gansu.local.json
```

### Minimum Input

In the common case, you only need:

- `boundary_source`
- `out_dir`

When you provide `boundary_source`, the downloader can usually infer:

- `id_field`
- `name_field`
- `ascii_field`
- `work_dir`
- `arcgis_python`

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## Configuration

Example config:

```json
{
  "boundary_source": "CHANGE_ME/path/to/county_boundaries.shp",
  "out_dir": "CHANGE_ME/path/to/final_geotiffs",
  "output_prefix": null,
  "resolution": 5.0,
  "wayback_id": "58924",
  "workers": 12,
  "max_in_flight": 24,
  "tile_retries": 5,
  "connect_timeout": 10.0,
  "read_timeout": 60.0,
  "proxy_url": null,
  "adaptive_concurrency": true,
  "max_tiles_per_chunk": 2000,
  "order": "largest-first",
  "status_csv_name": "download_status.csv",
  "refresh_estimates": false,
  "redo": false,
  "keep_parts": false,
  "dry_run": false
}
```

Important fields:

| Field | Required | Description |
| --- | --- | --- |
| `boundary_source` | Yes, unless `estimate_csv` is provided | Polygon feature class / shapefile used to auto-build the estimate CSV |
| `estimate_csv` | Yes, unless `boundary_source` is provided | Existing estimate CSV with region bounds, clip source, and output naming fields |
| `id_field` | No | Numeric unique ID field; auto-detected when omitted |
| `name_field` | No | Display name field; auto-detected when omitted |
| `ascii_field` | No | Output filename stem field; auto-detected when omitted and preserves Unicode names |
| `output_prefix` | No | Stable prefix placed before the name, for example `1` -> `1_天山区_5m_clipped.tif` |
| `out_dir` | Yes | Directory for final clipped GeoTIFF outputs |
| `work_dir` | No | Directory for raw mosaics, clipped parts, shared tile cache, and generated estimate CSV; defaults to `out_dir\_work` |
| `reference_dir` | No | Optional directory containing `web_mercator_aux_sphere.prj`; otherwise ArcPy writes it into the work directory |
| `arcgis_python` | No | ArcGIS Desktop / ArcPy Python executable; auto-detected when omitted |
| `resolution` | No | Target meters per pixel; default `5.0` |
| `wayback_id` | No | Esri Wayback imagery version; default `58924` |
| `workers` | No | Concurrent tile download workers; default `12` |
| `max_in_flight` | No | Maximum submitted tile tasks; defaults to `2 * workers` and should be at least `workers` |
| `tile_retries` | No | Maximum attempts per tile; default `5` |
| `connect_timeout` | No | Connection timeout in seconds; default `10` |
| `read_timeout` | No | Tile read timeout in seconds; default `60` |
| `proxy_url` | No | HTTP proxy URL; environment variables and the Windows system proxy are detected when omitted |
| `adaptive_concurrency` | No | Dynamically reduce active requests on failures and recover gradually; default `true` |
| `max_tiles_per_chunk` | No | Maximum tiles per internal chunk |
| `order` | No | Processing order: `id` or `largest-first` |
| `refresh_estimates` | No | Rebuild the generated estimate CSV before running |
| `redo` | No | Force rebuild even if outputs already exist |
| `keep_parts` | No | Keep intermediate clipped chunk files |
| `dry_run` | No | Print the plan without downloading |

If you use `boundary_source`, the generated estimate CSV is written to `work_dir\region_estimate.generated.csv` and reused on later runs unless `--refresh-estimates` is set.

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## Usage

Run the complete Xinjiang workflow:

```powershell
imagery-pipeline `
  --boundary-dir E:\postGraduationProject\xinjiang\新疆_下载 `
  --output-root E:\postGraduationProject\xinjiang\xinjiang_products `
  --sources 1,2,3,4,8-9,10-15 `
  --proxy http://127.0.0.1:7900 `
  --workers 12 --max-in-flight 24
```

Run only the PNG stage for existing TIFFs:

```powershell
imagery-pipeline --phase crop --output-root D:\imagery\products --tiff-dir D:\imagery\tiffs
```

Run all configured regions:

```powershell
python -m gansu_downloader.cli --config configs\gansu.local.json
```

Run from a boundary dataset without a hand-made estimate CSV:

```powershell
python -m gansu_downloader.cli --boundary-source D:\data\counties.shp --out-dir D:\imagery\out
```

Preview the full plan without downloading:

```powershell
python -m gansu_downloader.cli --config configs\gansu.local.json --dry-run
```

Run selected IDs:

```powershell
python -m gansu_downloader.cli --config configs\gansu.local.json --areas 1,11,18
```

Run an ID range:

```powershell
python -m gansu_downloader.cli --config configs\gansu.local.json --areas 1-10
```

Set the concurrency ceiling. The downloader starts with at most 8 active requests, reduces on failures, and cautiously recovers:

```powershell
python -m gansu_downloader.cli --config configs\gansu.local.json --workers 12 --max-in-flight 24
```

Specify a proxy explicitly:

```powershell
python -m gansu_downloader.cli --config configs\gansu.local.json --proxy http://127.0.0.1:7900
```

Pass `--no-adaptive-concurrency` to keep concurrency fixed.

Force a rebuild:

```powershell
python -m gansu_downloader.cli --config configs\gansu.local.json --areas 48 --redo
```

Refresh the generated estimate CSV before running:

```powershell
python -m gansu_downloader.cli --config configs\gansu.local.json --refresh-estimates
```

PowerShell helper script:

```powershell
scripts\run_gansu_example.ps1
```

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## Output Layout

Final outputs:

```text
path\to\final_geotiffs\
  region_001_5m_clipped.tif
  region_002_5m_clipped.tif
  download_status.csv
```

Working directory:

```text
path\to\work_dir\
  raw\
  tile_cache\
  region_001_part_0001_clipped.tif
  region_001_part_0002_clipped.tif
  region_estimate.generated.csv
```

Actual file prefixes depend on the `ascii` field in the estimate CSV. If that field is missing or unusable, the downloader falls back to `region_001`, `region_002`, and so on.

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## Project Structure

```text
batch-downloader/
  configs/
    gansu.example.json
  scripts/
    run_gansu_example.ps1
  src/gansu_downloader/
    arcgis.py      # ArcGIS clipping, mosaic, PRJ generation
    batch.py       # Batch orchestration
    cli.py         # CLI entry point
    estimates.py   # Estimate CSV parsing and chunk planning
    files.py       # Raster family copy/move/delete helpers
    settings.py    # Config defaults and ArcGIS Python detection
    status.py      # Status CSV writer
    tiles.py       # Tile math, HTTP download, chunk mosaic
    crop.py        # Bounded parallel PNG encoding and 512x512 crops
    workflow.py    # One-command download -> TIFF -> PNG orchestration
  tests/
    test_arcgis.py
    test_estimates.py
    test_files.py
    test_tiles.py
```

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## Operational Notes

- This tool is designed for Windows because ArcGIS Desktop / ArcPy is part of the workflow.
- Generated imagery, caches, ArcGIS workspaces, and logs can consume a lot of disk space.
- Do not commit downloaded rasters or temporary GIS outputs to Git.
- The shared tile cache under `work_dir\tile_cache` is intentionally persistent; delete it manually when you want to reclaim space or force a cold download.
- The package name still contains `gansu` for backward compatibility with earlier production scripts.

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## Roadmap

- [x] Boundary-driven auto estimate CSV generation
- [x] Auto-detection for common boundary fields
- [x] ArcGIS Python auto-detection
- [x] Persistent shared tile cache
- [x] Real ArcGIS dry-run verification
- [x] Real tiny end-to-end download and clip verification
- [ ] Lower-memory mosaicking for very large regions
- [ ] Reduce ArcGIS subprocess overhead for many chunks
- [ ] Optional cache pruning / cleanup policy

See the [open issues](https://github.com/Changsheng0727/batch-downloader/issues) for future changes and bug reports.

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## Contributing

Contributions are welcome.

1. Fork the repository
2. Create a feature branch: `git checkout -b feature/your-change`
3. Commit your changes: `git commit -m "Describe your change"`
4. Push the branch: `git push origin feature/your-change`
5. Open a Pull Request

If you are planning a bigger change, opening an issue first is a good move.

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## License

This repository does not currently include a standalone `LICENSE` file.

If you plan to distribute or open-source the project more broadly, adding an explicit license should be the next housekeeping step.

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## Contact

- Email: `2821452633@qq.com`
- Project Link: `https://github.com/Changsheng0727/batch-downloader`

<p align="right">(<a href="#readme-top">back to top</a>)</p>

## Acknowledgments

- [Best-README-Template](https://github.com/othneildrew/Best-README-Template)
- [Esri Wayback World Imagery](https://livingatlas.arcgis.com/wayback/)
- ArcGIS / ArcPy production workflows used in earlier Gansu county imagery processing

<p align="right">(<a href="#readme-top">back to top</a>)</p>


## License

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](https://github.com/the-shop/mitnc/blob/main/LICENSE)

This project is licensed under the MIT + NO CLAUDE License (MITNC-1.0). See [LICENSE](LICENSE) for details.

