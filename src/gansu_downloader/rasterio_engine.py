from __future__ import annotations

from pathlib import Path

from .files import move_raster_family


def is_available() -> bool:
    try:
        import rasterio  # noqa: F401
        import shapely  # noqa: F401
    except ImportError:
        return False
    return True


def _imports():
    try:
        import rasterio
        from rasterio.mask import mask
        from rasterio.merge import merge
        from shapely import wkt
        from shapely.geometry import mapping
    except ImportError as exc:
        raise RuntimeError(
            "Rasterio engine requires rasterio and shapely; install the 'raster' extras."
        ) from exc
    return rasterio, mask, merge, wkt, mapping


def _sidecars_from_dataset(output: Path, transform, crs) -> None:
    pixel_width = transform.a
    pixel_height = transform.e
    left = transform.c
    top = transform.f
    output.with_suffix(".tfw").write_text(
        "\n".join(
            [
                f"{pixel_width:.12f}",
                "0.0",
                "0.0",
                f"{pixel_height:.12f}",
                f"{left + pixel_width / 2.0:.12f}",
                f"{top + pixel_height / 2.0:.12f}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    if crs:
        output.with_suffix(".prj").write_text(crs.to_wkt(), encoding="utf-8")


def clip_with_rasterio(raw_tif: Path, out_dir: Path, output_base: str, geometry_wkt: str) -> Path:
    rasterio, mask, _merge, wkt, mapping = _imports()
    out_dir.mkdir(parents=True, exist_ok=True)
    final_tif = out_dir / f"{output_base}_clipped.tif"
    temp_tif = out_dir / f"{output_base}_clipped.rio_tmp.tif"
    geometry = wkt.loads(geometry_wkt)
    if not geometry.is_valid:
        geometry = geometry.buffer(0)
    if geometry.is_empty:
        raise ValueError(f"Clip geometry is empty for {output_base}")

    with rasterio.open(raw_tif) as source:
        image, transform = mask(source, [mapping(geometry)], crop=True, filled=True, nodata=0)
        profile = source.profile.copy()
        crs = source.crs or rasterio.crs.CRS.from_epsg(3857)
        profile.update(
            driver="GTiff",
            height=image.shape[1],
            width=image.shape[2],
            transform=transform,
            crs=crs,
            compress="lzw",
            BIGTIFF="IF_SAFER",
            nodata=0,
            interleave="pixel",
        )
        if image.shape[1] >= 256 and image.shape[2] >= 256:
            profile.update(tiled=True, blockxsize=256, blockysize=256)
        else:
            profile.update(tiled=False)
        if temp_tif.exists():
            temp_tif.unlink()
        with rasterio.open(temp_tif, "w", **profile) as target:
            target.write(image)
    _sidecars_from_dataset(temp_tif, transform, crs)
    move_raster_family(temp_tif, final_tif)
    return final_tif


def mosaic_to_whole_rasterio(parts: list[Path], out_dir: Path, out_name: str) -> Path:
    rasterio, _mask, merge, _wkt, _mapping = _imports()
    if not parts:
        raise ValueError("At least one raster part is required")
    out_dir.mkdir(parents=True, exist_ok=True)
    final_tif = out_dir / out_name
    temp_tif = out_dir / f"{Path(out_name).stem}.rio_tmp.tif"
    datasets = []
    try:
        datasets = [rasterio.open(path) for path in parts]
        first = datasets[0]
        profile = first.profile.copy()
        profile.update(
            driver="GTiff",
            compress="lzw",
            BIGTIFF="IF_SAFER",
            nodata=0,
            interleave="pixel",
        )
        merge(
            datasets,
            method="first",
            mem_limit=256,
            dst_path=temp_tif,
            dst_kwds=profile,
        )
        with rasterio.open(temp_tif) as merged:
            _sidecars_from_dataset(temp_tif, merged.transform, merged.crs)
    finally:
        for dataset in datasets:
            dataset.close()
    move_raster_family(temp_tif, final_tif)
    return final_tif
