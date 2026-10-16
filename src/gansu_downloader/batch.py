from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .arcgis import (
    build_estimate_csv,
    clip_with_arcgis,
    ensure_web_mercator_prj,
    mosaic_to_whole,
    projected_geometry_wkt,
)
from .estimates import compose_output_stem, load_estimates, parse_areas, split_area
from .files import copy_raster_family, delete_raster_family
from .settings import default_generated_estimate_csv, default_tile_cache_dir
from .status import write_manifest_row
from .tiles import (
    TileDownloadStats,
    build_mosaic_chunk,
    describe_proxy,
    probe_wayback,
    resolve_proxy_url,
    target_zoom,
)
from . import rasterio_engine


@dataclass
class DownloadOptions:
    estimate_csv: Path | None
    out_dir: Path
    work_dir: Path
    boundary_source: Path | None
    id_field: str | None
    name_field: str | None
    ascii_field: str | None
    output_prefix: str | None
    reference_dir: Path | None
    arcgis_python: Path
    areas: str | None = None
    resolution: float = 5.0
    wayback_id: str = "58924"
    workers: int = 12
    max_in_flight: int | None = None
    tile_retries: int = 5
    connect_timeout: float = 10.0
    read_timeout: float = 60.0
    proxy_url: str | None = None
    adaptive_concurrency: bool = True
    max_tiles_per_chunk: int = 2000
    order: str = "largest-first"
    status_csv_name: str = "download_status.csv"
    redo: bool = False
    keep_parts: bool = False
    dry_run: bool = False
    refresh_estimates: bool = False
    raster_engine: str = "auto"


def log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {message}")
    sys.stdout.flush()


def resolve_estimate_csv(options: DownloadOptions) -> Path:
    if options.boundary_source is None:
        if options.estimate_csv is None:
            raise RuntimeError("No estimate CSV configured and no boundary source available.")
        return options.estimate_csv

    target = default_generated_estimate_csv(options.work_dir, options.estimate_csv)
    if options.refresh_estimates or not target.exists():
        log(f"Generating estimate CSV from boundary source -> {target}")
        result = build_estimate_csv(
            options.arcgis_python,
            options.boundary_source,
            target,
            options.id_field,
            options.name_field,
            options.ascii_field,
            options.resolution,
        )
        log(
            "Boundary fields: id={0}; name={1}; ascii={2}; regions={3}".format(
                result.id_field,
                result.name_field or "-",
                result.ascii_field or "-",
                result.row_count,
            )
        )
    return target


def run_batch(options: DownloadOptions) -> dict[str, int]:
    options.out_dir.mkdir(parents=True, exist_ok=True)
    options.work_dir.mkdir(parents=True, exist_ok=True)
    ensure_web_mercator_prj(options.arcgis_python, options.work_dir, options.reference_dir)
    zoom = target_zoom(options.resolution)

    estimate_csv = resolve_estimate_csv(options)
    rows = load_estimates(estimate_csv, parse_areas(options.areas))
    if options.order == "largest-first":
        rows.sort(key=lambda row: int(row["tile_count"]), reverse=True)
    else:
        rows.sort(key=lambda row: int(row["id"]))
    if not rows:
        raise RuntimeError("No regions selected.")
    if options.workers < 1:
        raise ValueError("workers must be at least 1")
    if options.max_in_flight is not None and options.max_in_flight < options.workers:
        raise ValueError("max_in_flight must be greater than or equal to workers")
    if options.tile_retries < 1:
        raise ValueError("tile_retries must be at least 1")
    if options.connect_timeout <= 0 or options.read_timeout <= 0:
        raise ValueError("tile timeouts must be greater than zero")
    if options.raster_engine not in {"auto", "arcgis", "rasterio"}:
        raise ValueError("raster_engine must be auto, arcgis, or rasterio")
    use_rasterio = options.raster_engine == "rasterio" or (
        options.raster_engine == "auto" and rasterio_engine.is_available()
    )
    if options.raster_engine == "rasterio" and not use_rasterio:
        raise RuntimeError("rasterio engine requested but rasterio/shapely are unavailable")

    tile_cache_dir = default_tile_cache_dir(options.work_dir) / f"wayback_{options.wayback_id}" / f"z{zoom}"
    log(f"Estimate CSV: {estimate_csv}")
    log(f"Output directory: {options.out_dir}")
    log(f"Work directory: {options.work_dir}")
    log(f"Shared tile cache: {tile_cache_dir}")
    log("Selected regions: " + ",".join(str(row["id"]) for row in rows))
    log(f"Target resolution: {options.resolution} m/px -> Esri tile zoom {zoom}")
    log(f"Raster engine: {'rasterio' if use_rasterio else 'arcgis'}")
    max_in_flight = options.max_in_flight or options.workers * 2
    log(
        f"Max tiles per internal chunk: {options.max_tiles_per_chunk}; "
        f"workers: {options.workers}; in-flight window: {max_in_flight}"
    )

    planned = []
    total_parts = 0
    for row in rows:
        chunks = split_area(row, options.max_tiles_per_chunk)
        planned.append((row, chunks))
        total_parts += len(chunks)
        log(
            "Region {0:03d} {1}: {2} tiles -> {3} internal chunk(s)".format(
                int(row["id"]), row.get("county", ""), row["tile_count"], len(chunks)
            )
        )

    if options.dry_run:
        log(f"Dry run only. Planned internal chunks: {total_parts}")
        return {"completed": 0, "failed": 0, "planned": len(planned), "parts": total_parts}

    proxy_url = resolve_proxy_url(options.proxy_url)
    log(f"HTTP proxy: {describe_proxy(proxy_url)}")
    probe_seconds = probe_wayback(
        proxy_url=proxy_url,
        timeout=(options.connect_timeout, min(options.read_timeout, 15.0)),
        log=log,
    )
    log(f"Wayback connectivity probe completed in {probe_seconds:.2f}s")
    download_stats = TileDownloadStats()

    status_csv = options.out_dir / options.status_csv_name
    completed = 0
    failed = 0
    for row, chunks in planned:
        area_id = int(row["id"])
        output_stem = compose_output_stem(
            area_id,
            row.get("ascii") or row.get("county"),
            options.output_prefix,
        )
        manifest_row = dict(row)
        manifest_row["ascii"] = output_stem
        final_name = f"{output_stem}_5m_clipped.tif"
        final_tif = options.out_dir / final_name
        if final_tif.exists() and not options.redo:
            log(f"Region {area_id:03d}: already exists, skipped -> {final_tif}")
            write_manifest_row(status_csv, manifest_row, "skipped", final_tif, "already exists")
            completed += 1
            continue

        clipped_parts: list[Path] = []
        try:
            log(f"Region {area_id:03d} {row.get('county', '')}: start.")
            clip_feature = str(row.get("feature_class") or options.boundary_source or "")
            if not clip_feature:
                raise RuntimeError("Missing feature_class in estimate CSV and no boundary source was configured.")
            geometry_wkt = None
            if use_rasterio:
                geometry_wkt = projected_geometry_wkt(
                    options.arcgis_python,
                    Path(clip_feature),
                    str(row.get("clip_where", "") or ""),
                )
            for index, chunk in enumerate(chunks, 1):
                cmin, cmax, rmin, rmax = chunk
                part_base = f"{output_stem}_part_{index:04d}"
                clipped_part = options.work_dir / f"{part_base}_clipped.tif"
                if clipped_part.exists() and not options.redo:
                    log(f"Region {area_id:03d} chunk {index}/{len(chunks)}: clipped part exists, reuse.")
                    clipped_parts.append(clipped_part)
                    continue

                raw_tif = build_mosaic_chunk(
                    wayback_id=options.wayback_id,
                    workers=options.workers,
                    work_dir=options.work_dir,
                    reference_dir=options.reference_dir,
                    zoom=zoom,
                    col_min=cmin,
                    col_max=cmax,
                    row_min=rmin,
                    row_max=rmax,
                    output_base=part_base,
                    cache_dir=tile_cache_dir,
                    log=log,
                    tile_retries=options.tile_retries,
                    tile_timeout=(options.connect_timeout, options.read_timeout),
                    max_in_flight=max_in_flight,
                    proxy_url=proxy_url,
                    stats=download_stats,
                    adaptive_concurrency=options.adaptive_concurrency,
                )
                clip_feature = str(row.get("feature_class") or options.boundary_source or "")
                if not clip_feature:
                    raise RuntimeError("Missing feature_class in estimate CSV and no boundary source was configured.")
                if use_rasterio:
                    clipped = rasterio_engine.clip_with_rasterio(
                        raw_tif,
                        options.work_dir,
                        part_base,
                        geometry_wkt,
                    )
                else:
                    clipped = clip_with_arcgis(
                        options.arcgis_python,
                        options.work_dir,
                        raw_tif,
                        part_base,
                        clip_feature,
                        str(row.get("clip_where", "") or ""),
                    )
                clipped_parts.append(clipped)
                delete_raster_family(raw_tif)
                log(f"Region {area_id:03d} chunk {index}/{len(chunks)}: done.")

            if len(clipped_parts) == 1:
                copy_raster_family(clipped_parts[0], final_tif)
            else:
                log(f"Region {area_id:03d}: merging {len(clipped_parts)} internal chunk(s) into whole raster.")
                if use_rasterio:
                    rasterio_engine.mosaic_to_whole_rasterio(clipped_parts, options.out_dir, final_name)
                else:
                    mosaic_to_whole(options.arcgis_python, clipped_parts, options.out_dir, final_name)

            if not options.keep_parts:
                for part in clipped_parts:
                    delete_raster_family(part)

            log(f"Region {area_id:03d}: finished -> {final_tif}")
            write_manifest_row(status_csv, manifest_row, "done", final_tif, "")
            completed += 1
        except Exception as exc:
            failed += 1
            message = repr(exc)
            log(f"Region {area_id:03d}: FAILED: {message}")
            write_manifest_row(status_csv, manifest_row, "failed", final_tif, message)

    stats_snapshot = download_stats.snapshot()
    average_latency_ms = (
        stats_snapshot["total_request_milliseconds"] / stats_snapshot["network_requests"]
        if stats_snapshot["network_requests"]
        else 0.0
    )
    elapsed_download_seconds = max(
        0.001,
        stats_snapshot["tile_phase_milliseconds"] / 1000.0,
    )
    log(
        "Tile totals: requested={requested_tiles} cache_hits={cache_hits} downloaded={downloaded_tiles} "
        "bytes={downloaded_bytes} retries={retries} 403={http_403} 429={http_429} 5xx={http_5xx} "
        "connection_errors={connection_errors} failed={failed_tiles} avg_http_latency={average_latency_ms:.0f}ms "
        "network_request_rate={network_request_rate:.1f} req/sec".format(
            **stats_snapshot,
            average_latency_ms=average_latency_ms,
            network_request_rate=stats_snapshot["network_requests"] / elapsed_download_seconds,
        )
    )
    log(f"Batch finished. Completed/skipped regions: {completed}; failed regions: {failed}")
    if failed:
        raise SystemExit(1)
    return {"completed": completed, "failed": failed, "planned": len(planned), "parts": total_parts}
