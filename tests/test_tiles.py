from pathlib import Path

from PIL import Image

from gansu_downloader.tiles import (
    AdaptiveConcurrencyController,
    TileDownloadStats,
    build_mosaic_chunk,
    create_http_session,
    download_tile,
    normalize_proxy_url,
    resolve_proxy_url,
    tile_cache_path,
    USER_AGENT,
)


class ExplodingSession:
    def get(self, *args, **kwargs):  # pragma: no cover - should never be reached
        raise AssertionError("Network request should not happen when a cached tile exists.")


def test_tile_cache_path_shards_by_row(tmp_path: Path) -> None:
    assert tile_cache_path(tmp_path, "58924", 15, 123, 456) == tmp_path / "r00123" / "58924_z15_r123_c456.jpg"


def test_download_tile_reuses_sharded_cache_without_network(tmp_path: Path) -> None:
    tile_path = tile_cache_path(tmp_path, "58924", 15, 123, 456)
    tile_path.parent.mkdir(parents=True, exist_ok=True)
    tile_path.write_bytes(b"cached")

    result = download_tile(ExplodingSession(), "58924", 15, 123, 456, tmp_path)

    assert result == tile_path


def test_download_tile_reuses_legacy_flat_cache_without_network(tmp_path: Path) -> None:
    legacy_tile_path = tmp_path / "58924_z15_r123_c456.jpg"
    legacy_tile_path.write_bytes(b"cached")

    result = download_tile(ExplodingSession(), "58924", 15, 123, 456, tmp_path)

    assert result == legacy_tile_path


class StreamingResponse:
    status_code = 200
    headers = {"content-type": "image/jpeg"}
    closed = False

    def raise_for_status(self) -> None:
        pass

    def iter_content(self, chunk_size: int):
        assert chunk_size == 64 * 1024
        yield b"jpeg-data"

    def close(self) -> None:
        self.closed = True


class StreamingSession:
    def __init__(self) -> None:
        self.response = StreamingResponse()
        self.url = None
        self.kwargs = None

    def get(self, url: str, **kwargs):
        self.url = url
        self.kwargs = kwargs
        return self.response


def test_download_tile_streams_response_to_cache(tmp_path: Path) -> None:
    session = StreamingSession()

    result = download_tile(
        session,
        "58924",
        15,
        123,
        456,
        tmp_path,
        retries=2,
        timeout=(3.0, 7.0),
    )

    assert result.read_bytes() == b"jpeg-data"
    assert session.url.endswith("/tile/58924/15/123/456")
    assert session.kwargs == {"timeout": (3.0, 7.0), "stream": True}
    assert session.response.closed
    assert not list(tmp_path.rglob("*.part.*"))


class FallbackResponse(StreamingResponse):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class FallbackSession:
    def __init__(self) -> None:
        self.urls: list[str] = []
        self.responses = [FallbackResponse(403), FallbackResponse(403), FallbackResponse(200)]

    def get(self, url: str, **kwargs):
        self.urls.append(url)
        return self.responses.pop(0)


def test_download_tile_falls_back_after_wayback_403(tmp_path: Path, monkeypatch) -> None:
    import gansu_downloader.tiles as tiles

    monkeypatch.setattr(tiles, "_URL_VARIANT_PREFERENCE", {})
    session = FallbackSession()
    stats = TileDownloadStats()

    result = download_tile(session, "58924", 15, 123, 456, tmp_path, retries=1, stats=stats)

    assert result.read_bytes() == b"jpeg-data"
    assert session.urls == [
        "https://wayback.maptiles.arcgis.com/arcgis/rest/services/World_Imagery/MapServer/tile/58924/15/123/456",
        "https://wayback.maptiles.arcgis.com/arcgis/rest/services/World_Imagery/MapServer/tile/58924/15/123/456?m=58924&blankTile=true",
        "https://wayback.maptiles.arcgis.com/arcgis/rest/services/World_Imagery/MapServer/tile/15/123/456?m=58924&blankTile=false",
    ]
    snapshot = stats.snapshot()
    assert snapshot["requested_tiles"] == 1
    assert snapshot["downloaded_tiles"] == 1
    assert snapshot["http_403"] == 2


class RecoveringSession:
    def __init__(self) -> None:
        self.calls = 0

    def get(self, _url: str, **_kwargs):
        self.calls += 1
        return FallbackResponse(403 if self.calls <= 4 else 200)


def test_download_tile_retries_transient_403_after_url_fallbacks(tmp_path: Path, monkeypatch) -> None:
    import gansu_downloader.tiles as tiles

    session = RecoveringSession()
    sleeps: list[float] = []
    monkeypatch.setattr(tiles.time, "sleep", sleeps.append)

    result = download_tile(session, "58924", 15, 123, 456, tmp_path, retries=2)

    assert result.read_bytes() == b"jpeg-data"
    assert session.calls == 5
    assert sleeps == [0.5]


def test_build_mosaic_places_parallel_tiles_by_coordinates(tmp_path: Path, monkeypatch) -> None:
    cache_dir = tmp_path / "cache"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "web_mercator_aux_sphere.prj").write_text("projection", encoding="utf-8")

    def fake_download(_session, _wayback_id, _zoom, row, col, cache_dir, **kwargs):
        tile_path = tile_cache_path(cache_dir, "58924", 15, row, col)
        tile_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (256, 256), (row * 20, col * 20, 0)).save(tile_path, format="PNG")
        return tile_path

    monkeypatch.setattr("gansu_downloader.tiles.download_tile", fake_download)

    result = build_mosaic_chunk(
        wayback_id="58924",
        workers=2,
        work_dir=work_dir,
        reference_dir=None,
        zoom=15,
        col_min=1,
        col_max=2,
        row_min=3,
        row_max=4,
        output_base="test",
        cache_dir=cache_dir,
        log=lambda _message: None,
        max_in_flight=4,
    )

    with Image.open(result) as mosaic:
        assert mosaic.size == (512, 512)
        assert mosaic.getpixel((10, 10))[:2] == (60, 20)
        assert mosaic.getpixel((300, 10))[:2] == (60, 40)
        assert mosaic.getpixel((10, 300))[:2] == (80, 20)
        assert mosaic.getpixel((300, 300))[:2] == (80, 40)


def test_proxy_url_normalization_and_environment_detection(monkeypatch) -> None:
    assert normalize_proxy_url("127.0.0.1:7900") == "http://127.0.0.1:7900"
    monkeypatch.setattr(
        "gansu_downloader.tiles.requests.utils.get_environ_proxies",
        lambda _url: {"https": "http://127.0.0.1:7900"},
    )
    assert resolve_proxy_url() == "http://127.0.0.1:7900"
    assert resolve_proxy_url("http://127.0.0.1:7890") == "http://127.0.0.1:7890"


def test_http_session_uses_browser_user_agent() -> None:
    session = create_http_session()

    try:
        assert session.headers["User-Agent"] == USER_AGENT
        assert "Batch Downloader" not in session.headers["User-Agent"]
        assert "Mozilla/5.0 (Windows NT 10.0; Win64; x64)" in session.headers["User-Agent"]
    finally:
        session.close()


def test_adaptive_concurrency_counts_one_result_for_url_fallback() -> None:
    changes: list[str] = []
    controller = AdaptiveConcurrencyController(maximum=8, log=changes.append)

    for _ in range(16):
        controller.observe_tile_result(True)

    assert controller.current == 8
    assert not changes

    for _ in range(15):
        controller.observe_tile_result(True)
    controller.observe_tile_result(False)

    assert controller.current == 8
    assert not changes


def test_adaptive_concurrency_reduces_on_rejections_and_recovers() -> None:
    changes: list[str] = []
    controller = AdaptiveConcurrencyController(maximum=8, log=changes.append)
    assert controller.current == 8
    for index in range(16):
        controller.observe_response(403 if index < 2 else 200)
    assert controller.current == 4
    for _ in range(4 * 16):
        controller.observe_response(200)
    assert controller.current == 5
    assert any("reduced 8 -> 4" in message for message in changes)
    assert any("increased 4 -> 5" in message for message in changes)


def test_wayback_probe_retries_transient_http_failure(monkeypatch) -> None:
    import gansu_downloader.tiles as tiles

    class ProbeResponse:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code
            self.headers = {"content-type": "application/json"}
            self.closed = False

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def close(self) -> None:
            self.closed = True

    class ProbeSession:
        def __init__(self) -> None:
            self.responses = [ProbeResponse(503), ProbeResponse(200)]
            self.calls = 0
            self.closed = False

        def get(self, _url: str, **_kwargs):
            self.calls += 1
            return self.responses.pop(0)

        def close(self) -> None:
            self.closed = True

    session = ProbeSession()
    sleeps: list[float] = []
    monkeypatch.setattr(tiles, "create_http_session", lambda _proxy=None: session)
    monkeypatch.setattr(tiles.time, "sleep", sleeps.append)

    elapsed = tiles.probe_wayback(proxy_url="http://127.0.0.1:7900", retries=2)

    assert elapsed >= 0
    assert session.calls == 2
    assert sleeps == [0.5]
    assert session.closed


def test_wayback_probe_treats_final_http_rejection_as_reachable(monkeypatch) -> None:
    import gansu_downloader.tiles as tiles

    class RejectedResponse:
        status_code = 403
        headers = {"content-type": "text/html"}

        def close(self) -> None:
            pass

    class RejectedSession:
        def __init__(self) -> None:
            self.calls = 0

        def get(self, _url: str, **_kwargs):
            self.calls += 1
            return RejectedResponse()

        def close(self) -> None:
            pass

    session = RejectedSession()
    sleeps: list[float] = []
    logs: list[str] = []
    monkeypatch.setattr(tiles, "create_http_session", lambda _proxy=None: session)
    monkeypatch.setattr(tiles.time, "sleep", sleeps.append)

    elapsed = tiles.probe_wayback(retries=2, log=logs.append)

    assert elapsed >= 0
    assert session.calls == 2
    assert sleeps == [0.5]
    assert any("HTTP 403" in message and "continuing" in message for message in logs)


def test_successful_url_variant_is_tried_first() -> None:
    import gansu_downloader.tiles as tiles

    wayback_id = "test-wayback-id"
    urls = tiles.tile_request_urls(wayback_id, 15, 123, 456)
    tiles.remember_successful_tile_url(wayback_id, urls[2], 15, 123, 456)
    preferred_urls = tiles.preferred_tile_request_urls(wayback_id, 15, 123, 456)

    assert preferred_urls == urls[2:] + urls[:2]
