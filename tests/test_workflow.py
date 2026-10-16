from pathlib import Path
import struct

from gansu_downloader.workflow import migrate_legacy_tiffs, parse_sources, source_files


def test_parse_sources_keeps_composite_source_stems():
    assert parse_sources("1,2,8-9,10-12") == {"1", "2", "8-9", "10", "11", "12"}


def test_source_files_filters_and_orders_numeric_shapefiles(tmp_path: Path):
    for stem in ("10", "1", "8-9", "Export_Output", "notes"):
        (tmp_path / f"{stem}.shp").write_bytes(b"")

    assert [path.stem for path in source_files(tmp_path)] == ["1", "8-9", "10"]
    assert [path.stem for path in source_files(tmp_path, {"8-9", "1"})] == ["1", "8-9"]


def test_migrate_legacy_tiff_uses_dbf_name_and_hyphen_alias(tmp_path: Path):
    boundary = tmp_path / "boundaries"
    boundary.mkdir()
    (boundary / "8-9.shp").write_bytes(b"")
    (boundary / "8-9.cpg").write_text("UTF-8", encoding="ascii")
    field = b"dt_name" + b"\x00" * 4 + b"C" + b"\x00" * 4 + bytes([40]) + b"\x00" * 15
    header_length = 32 + 32 + 1
    record_length = 1 + 40
    header = bytearray(32)
    header[0] = 3
    struct.pack_into("<I", header, 4, 1)
    struct.pack_into("<H", header, 8, header_length)
    struct.pack_into("<H", header, 10, record_length)
    dbf = bytes(header) + field + b"\x0d" + b" " + "独山子区".encode("utf-8") + b" " * 28 + b"\x1a"
    (boundary / "8-9.dbf").write_bytes(dbf)

    legacy = tmp_path / "xj_8_9_r000_5m_clipped.tif"
    legacy.write_bytes(b"tif")
    legacy.with_suffix(".tfw").write_text("tfw", encoding="ascii")

    renamed = migrate_legacy_tiffs(tmp_path, boundary)

    destination = tmp_path / "8-9_独山子区_5m_clipped.tif"
    assert [(old.name, new.name) for old, new in renamed] == [(legacy.name, destination.name)]
    assert destination.read_bytes() == b"tif"
    assert destination.with_suffix(".tfw").exists()
