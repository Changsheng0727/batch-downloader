"""One-command download -> GeoTIFF -> 512x512 PNG workflow.

The generic downloader can process one boundary source at a time.  Xinjiang
uses one Shapefile per source area and multiple DBF records per file, so this
module provides the thin orchestration layer that gives every product one
stable name such as ``1_天山区`` while keeping each source's estimate/cache
state isolated and resumable.
"""

from __future__ import annotations

import argparse
import json
import re
import struct
import time
from pathlib import Path

from .batch import DownloadOptions, run_batch
from .crop import split_tiff_to_png
from .estimates import sanitize_output_stem
from .files import move_raster_family
from .settings import detect_arcgis_python


LEGACY_TIFF_RE = re.compile(r"^xj_(?P<source>.+)_r(?P<part>\d{3})_5m_clipped$", re.IGNORECASE)


def source_files(boundary_dir: Path, selected: set[str] | None = None) -> list[Path]:
    """Find numeric Shapefiles, optionally restricted to source stems."""
    candidates = [
        path
        for path in boundary_dir.glob("*.shp")
        if path.stem[:1].isdigit() and path.stem.lower() != "export_output"
    ]
    candidates.sort(key=lambda path: (int(re.match(r"\d+", path.stem).group()), path.stem))
    if selected is None:
        return candidates
    found = {path.stem for path in candidates}
    missing = sorted(selected - found)
    if missing:
        raise FileNotFoundError(f"Boundary source(s) not found: {', '.join(missing)}")
    return [path for path in candidates if path.stem in selected]


def parse_sources(value: str | None) -> set[str] | None:
    if not value or not value.strip():
        return None
    result: set[str] = set()
    for part in value.split(","):
        token = part.strip()
        if not token:
            continue
        if re.fullmatch(r"\d+", token):
            result.add(token)
            continue
        if re.fullmatch(r"\d+-\d+", token) and token not in {"8-9"}:
            start, end = (int(item) for item in token.split("-", 1))
            result.update(str(item) for item in range(start, end + 1))
        else:
            result.add(token)
    return result


def _decode_dbf(value: bytes, encoding: str) -> str:
    value = value.rstrip(b" \x00")
    for candidate in (encoding, "utf-8", "gb18030"):
        try:
            return value.decode(candidate).strip()
        except (LookupError, UnicodeDecodeError):
            continue
    return value.decode("utf-8", "replace").strip()


def read_dbf_records(dbf_path: Path) -> list[dict[str, str]]:
    """Read the small UTF-8 DBF attribute table without requiring ArcPy."""
    raw = dbf_path.read_bytes()
    header_length = struct.unpack_from("<H", raw, 8)[0]
    record_length = struct.unpack_from("<H", raw, 10)[0]
    record_count = struct.unpack_from("<I", raw, 4)[0]
    cpg_path = dbf_path.with_suffix(".cpg")
    encoding = cpg_path.read_text(encoding="ascii", errors="ignore").strip() if cpg_path.exists() else "utf-8"
    fields: list[tuple[str, int]] = []
    cursor = 32
    while cursor < header_length and raw[cursor] != 0x0D:
        descriptor = raw[cursor : cursor + 32]
        name = descriptor[:11].split(b"\x00", 1)[0].decode("ascii", "replace")
        fields.append((name, descriptor[16]))
        cursor += 32

    records: list[dict[str, str]] = []
    for index in range(record_count):
        record = raw[header_length + index * record_length : header_length + (index + 1) * record_length]
        if not record or record[:1] == b"*":
            continue
        values: dict[str, str] = {}
        offset = 1
        for name, width in fields:
            values[name] = _decode_dbf(record[offset : offset + width], encoding)
            offset += width
        records.append(values)
    return records


def migrate_legacy_tiffs(tiff_dir: Path, boundary_dir: Path) -> list[tuple[Path, Path]]:
    """Rename old ``xj_<source>_rNNN`` TIFF families to final product names.

    This is opt-in because it changes filenames, but it never overwrites an
    existing destination and moves sidecars together with the TIFF.
    """
    renamed: list[tuple[Path, Path]] = []
    for source in source_files(boundary_dir):
        records = read_dbf_records(source.with_suffix(".dbf"))
        names = [record.get("dt_name", "") for record in records]
        # Older scripts normalized source stems such as ``8-9`` to ``8_9``.
        legacy_stems = {source.stem, source.stem.replace("-", "_")}
        candidates = {
            tif
            for legacy_stem in legacy_stems
            for tif in tiff_dir.glob(f"xj_{legacy_stem}_r*_5m_clipped.tif")
        }
        for tif in sorted(candidates):
            match = LEGACY_TIFF_RE.match(tif.stem)
            if not match or match.group("source") not in legacy_stems:
                continue
            index = int(match.group("part"))
            if index >= len(names) or not names[index]:
                continue
            stem = f"{sanitize_output_stem(0, source.stem)}_{sanitize_output_stem(index, names[index])}"
            destination = tiff_dir / f"{stem}_5m_clipped.tif"
            if destination.exists():
                continue
            move_raster_family(tif, destination)
            renamed.append((tif, destination))
    return renamed


def _count_pngs(folder: Path) -> int:
    return sum(1 for _ in folder.glob("*.png")) if folder.exists() else 0


def _refresh_manifest_source(manifest: Path, tiff: Path) -> None:
    """Keep a crop manifest truthful after a legacy TIFF rename."""
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    source_name = str(tiff.resolve())
    if payload.get("source_tiff") == source_name:
        return
    payload["source_tiff"] = source_name
    manifest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def crop_products(
    tiff_dir: Path,
    crop_dir: Path,
    province_name: str,
    tile_size: int,
    png_workers: int,
    png_compress_level: int,
    gdal_num_threads: str | None,
    redo: bool,
) -> list[dict[str, object]]:
    """Crop all final TIFFs, skipping valid manifests for resumability."""
    crop_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, object]] = []
    for tif in sorted(tiff_dir.glob("*_5m_clipped.tif")):
        if LEGACY_TIFF_RE.match(tif.stem):
            # Do not create new technical-name PNG folders accidentally.
            # Call the workflow with --migrate-legacy first.
            continue
        product_stem = tif.stem[: -len("_5m_clipped")]
        output_dir = crop_dir / product_stem
        manifest = output_dir / "tiles_manifest.json"
        started = time.monotonic()
        status = "done"
        message = ""
        if manifest.exists() and _count_pngs(output_dir) > 0 and not redo:
            status = "skipped"
            _refresh_manifest_source(manifest, tif)
        else:
            try:
                split_tiff_to_png(
                    input_tiff=str(tif),
                    output_folder=str(output_dir),
                    province_name=province_name,
                    city_name=product_stem,
                    tile_size=tile_size,
                    clear_old_png=redo,
                    manifest_mode="compact",
                    progress_every=200,
                    verbose_tiles=False,
                    gdal_num_threads=gdal_num_threads,
                    png_compress_level=png_compress_level,
                    png_workers=png_workers,
                )
            except Exception as exc:  # keep the batch resumable
                status = "failed"
                message = repr(exc)
        row = {
            "tiff": str(tif),
            "output_folder": str(output_dir),
            "status": status,
            "png_count": _count_pngs(output_dir),
            "elapsed_sec": round(time.monotonic() - started, 3),
            "message": message,
        }
        results.append(row)
    return results


def run_workflow(args: argparse.Namespace) -> dict[str, object]:
    tiff_dir = args.tiff_dir or (args.output_root / "tiffs")
    crop_dir = args.crop_dir or (args.output_root / "tiles_512")
    work_root = args.work_dir or (args.output_root / "work")
    tiff_dir.mkdir(parents=True, exist_ok=True)
    work_root.mkdir(parents=True, exist_ok=True)
    summary: dict[str, object] = {"started_at": time.strftime("%Y-%m-%d %H:%M:%S"), "sources": []}
    source_failures: list[str] = []

    if args.phase in {"download", "all"} and not args.migrate_only:
        if args.boundary_dir is None:
            raise ValueError("--boundary-dir is required for download/all")
        arcgis_python = detect_arcgis_python(args.arcgis_python)
        if arcgis_python is None:
            raise RuntimeError("ArcGIS Python was not found; pass --arcgis-python explicitly.")
        sources = source_files(args.boundary_dir, parse_sources(args.sources))
        if not sources:
            raise RuntimeError("No numeric Shapefiles were found.")
        for source in sources:
            options = DownloadOptions(
                estimate_csv=None,
                out_dir=tiff_dir,
                work_dir=work_root / source.stem,
                boundary_source=source,
                id_field=args.id_field,
                name_field=args.name_field,
                ascii_field=args.ascii_field,
                output_prefix=source.stem,
                reference_dir=args.reference_dir,
                arcgis_python=arcgis_python,
                resolution=args.resolution,
                wayback_id=args.wayback_id,
                workers=args.workers,
                max_in_flight=args.max_in_flight,
                tile_retries=args.tile_retries,
                connect_timeout=args.connect_timeout,
                read_timeout=args.read_timeout,
                proxy_url=args.proxy,
                adaptive_concurrency=args.adaptive_concurrency,
                max_tiles_per_chunk=args.max_tiles_per_chunk,
                order=args.order,
                status_csv_name=f"download_status_{source.stem}.csv",
                redo=args.redo,
                keep_parts=args.keep_parts,
                dry_run=args.dry_run,
                refresh_estimates=args.refresh_estimates,
                raster_engine=args.raster_engine,
            )
            try:
                run_batch(options)
                summary["sources"].append({"source": source.stem, "status": "done"})
            except SystemExit as exc:
                source_failures.append(source.stem)
                summary["sources"].append({"source": source.stem, "status": "failed", "exit_code": exc.code})
            except Exception as exc:
                source_failures.append(source.stem)
                summary["sources"].append({"source": source.stem, "status": "failed", "message": repr(exc)})

    if args.migrate_legacy or args.migrate_only:
        if args.boundary_dir is None:
            raise ValueError("--boundary-dir is required for --migrate-legacy")
        renamed = migrate_legacy_tiffs(tiff_dir, args.boundary_dir)
        summary["migrated_tiffs"] = len(renamed)

    if args.phase in {"crop", "all"} and not args.dry_run and not args.migrate_only:
        summary["crop_results"] = crop_products(
            tiff_dir=tiff_dir,
            crop_dir=crop_dir,
            province_name=args.province_name,
            tile_size=args.tile_size,
            png_workers=args.png_workers,
            png_compress_level=args.png_compress_level,
            gdal_num_threads=args.gdal_num_threads,
            redo=args.redo,
        )
    summary["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    summary_path = args.output_root / "pipeline_summary.json"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Pipeline summary: {summary_path}")
    if source_failures:
        raise SystemExit(f"Source failures: {', '.join(source_failures)}")
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run download -> GeoTIFF -> 512x512 PNG as one resumable workflow.")
    parser.add_argument("--phase", choices=["download", "crop", "all"], default="all")
    parser.add_argument("--boundary-dir", type=Path)
    parser.add_argument("--sources", help="Source stems, e.g. 1,2,3,4,8-9,10-15")
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--tiff-dir", type=Path)
    parser.add_argument("--crop-dir", type=Path)
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--arcgis-python", type=Path)
    parser.add_argument("--reference-dir", type=Path)
    parser.add_argument("--id-field", default="dt_adcode")
    parser.add_argument("--name-field", default="dt_name")
    parser.add_argument("--ascii-field", default="dt_name")
    parser.add_argument("--resolution", type=float, default=5.0)
    parser.add_argument("--wayback-id", default="58924")
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--max-in-flight", type=int, default=None)
    parser.add_argument("--tile-retries", type=int, default=5)
    parser.add_argument("--connect-timeout", type=float, default=10.0)
    parser.add_argument("--read-timeout", type=float, default=60.0)
    parser.add_argument("--proxy")
    parser.add_argument("--adaptive-concurrency", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--max-tiles-per-chunk", type=int, default=2000)
    parser.add_argument("--order", choices=["id", "largest-first"], default="largest-first")
    parser.add_argument("--raster-engine", choices=["auto", "arcgis", "rasterio"], default="auto")
    parser.add_argument("--keep-parts", action="store_true")
    parser.add_argument("--refresh-estimates", action="store_true")
    parser.add_argument("--redo", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--migrate-legacy", action="store_true")
    parser.add_argument("--migrate-only", action="store_true", help="Only rename legacy TIFFs; do not download or crop.")
    parser.add_argument("--province-name", default="XJ")
    parser.add_argument("--tile-size", type=int, default=512)
    parser.add_argument("--png-workers", type=int, default=8)
    parser.add_argument("--png-compress-level", type=int, default=1, choices=range(10), metavar="0-9")
    parser.add_argument("--gdal-num-threads", default="ALL_CPUS")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    run_workflow(args)


if __name__ == "__main__":
    main()
