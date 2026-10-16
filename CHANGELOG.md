# Changelog

## 0.2.0

- Added the resumable `imagery-pipeline` command for boundary -> Wayback -> GeoTIFF -> 512x512 PNG jobs.
- Preserved Unicode administrative names in output stems and added stable source prefixes.
- Added DBF-based migration from `xj_<source>_rNNN` TIFF names to `编号_县区名_5m_clipped.tif`.
- Bundled the bounded, multi-threaded PNG crop implementation in the package.
- Added workflow documentation and regression tests for composite source names and DBF migration.

## 0.1.0

- Initial reusable regional downloader and ArcGIS clipping workflow.
